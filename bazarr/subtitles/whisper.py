# coding=utf-8
"""WhisperAI per-item fallback resolution and on-demand transcription."""

import base64
import hashlib
import logging
import math
import os
import sys
import threading

from subzero.language import Language
from subliminal_patch.core import save_subtitles
from subliminal_patch.extensions import provider_registry
from subliminal_patch.score import DEFAULT_SCORES, MAX_SCORES, compute_score
from subliminal_patch.subtitle import Subtitle

from app import activity
from app.config import settings
from app.database import (
    TableEpisodes,
    TableMovies,
    TableShows,
    TableSportsEvents,
    database,
    get_audio_profile_languages,
    get_profiles_list,
    select,
)
from app.event_handler import event_stream
from app.get_providers import (
    _ensure_provider_hub_registered,
    _provider_detached,
    _runtime_blocked_provider_ids,
    get_providers_auth,
    provider_is_throttled,
)
from app.jobs_queue import JobCancelled, JobFailed, jobs_queue
from app.notifier import (
    send_notifications,
    send_notifications_movie,
    send_notifications_sports,
)
from arr_instances.resolution import scoped
from languages.get_languages import alpha3_from_alpha2, language_from_alpha3
from media_servers.events import publication_callback
from radarr.history import history_log_movie
from sonarr.history import history_log
from subtitles.download import _get_lang_obj
from subtitles.indexer.movies import store_subtitles_movie
from subtitles.indexer.series import store_subtitles
from subtitles.indexer.sports import store_subtitles_sports
from subtitles.manual import _JobStop, clear_mismatch_after_manual_save
from subtitles.pool import _init_pool
from subtitles.processing import (
    _trigger_auto_translation,
    _trigger_combine,
    process_subtitle,
)
from subtitles.tools.mods import get_subzero_mods
from subtitles.tools.subsync_engines import subtitle_write_locks, write_subtitle_file
from subtitles.utils import _get_scores, get_video
from utilities.helper import force_unicode, get_target_folder
from utilities.path_mappings import path_mappings

WHISPER_PROVIDER = "whisperai"
WHISPER_PROGRESS_MAX = 100
_TRANSCRIBE_START_PCT = 3
_TRANSCRIBE_END_PCT = 92
_DOWNLOAD_END_PCT = 12
_STAGE_WRITE_SRT_PCT = 93
_STAGE_POSTPROCESS_PCT = 96
_STAGE_TRANSLATE_HANDOFF_PCT = 98
_TRUTHY = frozenset({"true", "1", "yes", "on"})
_FALSY = frozenset({"false", "0", "no", "off"})
_NULLY = frozenset({"", "none", "null", "inherit"})


class WhisperUnavailableError(Exception):
    """Raised when WhisperAI is not installed, enabled, or configured."""

    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def resolve_whisper_fallback(
    media_type,
    *,
    series_override=None,
    item_override=None,
    default_global=None,
    settings_obj=None,
) -> bool:
    """Resolve effective WhisperAI automatic fallback permission for an item.

    Precedence:
      1. ``item_override`` (episode / movie / sports event) when not None
      2. ``series_override`` (when ``media_type == 'series'`` and not None)
      3. ``default_global`` when caller specifies its pre-existing global default
      4. Global settings on ``settings_obj`` (or ``app.config.settings``)
    """
    if item_override is not None:
        return bool(item_override)
    if media_type == "series" and series_override is not None:
        return bool(series_override)
    if default_global is not None:
        return bool(default_global)

    active_settings = settings_obj if settings_obj is not None else settings
    general = getattr(active_settings, "general", None)
    use_whisper = bool(getattr(general, "use_whisper_fallback", False))
    if media_type == "series":
        return bool(
            use_whisper and getattr(general, "use_whisper_fallback_series", False)
        )
    return use_whisper


def whisper_fallback_available_for(
    media_type,
    *,
    series_override=None,
    item_override=None,
    default_global=None,
    settings_obj=None,
) -> bool:
    """True when automatic Whisper fallback is allowed for this item and a runtime is available."""
    if not resolve_whisper_fallback(
        media_type,
        series_override=series_override,
        item_override=item_override,
        default_global=default_global,
        settings_obj=settings_obj,
    ):
        return False
    from . import whisper_runtime

    return bool(whisper_runtime.whisper_availability().get("available"))


def parse_whisper_fallback_value(value):
    """Parse tri-state whisper_fallback value into True, False, or None."""
    if value is None:
        return None
    if type(value) is bool:
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _NULLY:
            return None
        if normalized in _TRUTHY:
            return True
        if normalized in _FALSY:
            return False
    raise ValueError("whisper_fallback must be true, false, or null")


def _whisper_hub_installation():
    try:
        from provider_hub import state as hub_state

        raw_state = hub_state.load_state()
        installations = raw_state.get("installations") or {}
        installation = installations.get(WHISPER_PROVIDER)
        return installation if isinstance(installation, dict) else None
    except Exception:
        return None


class WhisperSubtitle(Subtitle):
    """Subtitle produced by the WhisperAI Plugin Hub transcriber plugin."""

    provider_name = WHISPER_PROVIDER
    hash_verifiable = False
    hearing_impaired_verifiable = False

    def __init__(self, language, content, subtitle_id=None, page_link=None, score=0):
        super().__init__(
            language,
            hearing_impaired=bool(getattr(language, "hi", False)),
            page_link=page_link,
        )
        self.content = content
        self.format = "srt"
        self.encoding = "utf-8"
        digest = hashlib.sha256(content or b"").hexdigest()[:16]
        self._id = subtitle_id or f"whisperai-{digest}"
        self.release_info = "WhisperAI"
        self.arr_instance_id = None
        self.source_context: object | None = None
        self.score = score
        self.matches = {"hash"}

    @property
    def id(self):
        return self._id

    def get_matches(self, video):
        return {"hash"}


def _video_audio_languages(video, extra_languages=None):
    found = []
    for item in extra_languages or []:
        if isinstance(item, dict):
            code = item.get("code3") or item.get("code2") or item.get("name")
            if code:
                found.append(str(code))
        elif item:
            found.append(str(item))
    for attr in ("audio_languages",):
        raw = getattr(video, attr, None)
        if raw:
            for item in raw:
                if item and str(item) not in found:
                    found.append(str(item))
    return found


def _coerce_finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


_PROGRESS_RATIO_PAIRS = (
    ("done", "total"),
    ("current", "total"),
    ("downloaded_bytes", "total_bytes"),
)


def _ratio_from_pairs(mapping):
    if not isinstance(mapping, dict):
        return None
    for num_key, den_key in _PROGRESS_RATIO_PAIRS:
        num = _coerce_finite_number(mapping.get(num_key))
        den = _coerce_finite_number(mapping.get(den_key))
        if num is not None and den is not None and den > 0.0:
            return max(0.0, min(1.0, num / den))
    return None


def _extract_progress_fraction(event):
    """Extract a normalized 0.0..1.0 progress fraction from a plugin progress frame."""
    if not isinstance(event, dict):
        return None
    raw_fraction = _coerce_finite_number(event.get("fraction"))
    if raw_fraction is not None:
        scaled = raw_fraction / 100.0 if 1.0 < raw_fraction <= 100.0 else raw_fraction
        return max(0.0, min(1.0, scaled))
    data_ratio = _ratio_from_pairs(event.get("data"))
    if data_ratio is not None:
        return data_ratio
    raw_percent = _coerce_finite_number(event.get("percent"))
    if raw_percent is not None:
        return max(0.0, min(1.0, raw_percent / 100.0))
    raw_progress = _coerce_finite_number(event.get("progress"))
    if raw_progress is not None:
        is_unit = (
            isinstance(event.get("progress"), float) and 0.0 <= raw_progress <= 1.0
        )
        scaled = raw_progress if is_unit else raw_progress / 100.0
        return max(0.0, min(1.0, scaled))
    return _ratio_from_pairs(event)


def _is_model_download_message(message):
    lower = message.lower()
    if lower.startswith("downloading "):
        return True
    if "model ready" in lower:
        return True
    return lower.startswith(
        ("model ", "custom model ", "silero vad")
    ) and lower.endswith(" ready")


class _CombinedCancel:
    """Combine an existing cancel signal with a threading.Event triggered by progress updates."""

    def __init__(self, primary, flag):
        self._primary = primary
        self._flag = flag
        self.job_id = getattr(primary, "job_id", None)

    def __call__(self):
        if self._primary is not None:
            if callable(self._primary) and self._primary():
                return True
            is_set = getattr(self._primary, "is_set", None)
            if callable(is_set) and is_set():
                return True
        return bool(self._flag is not None and self._flag.is_set())

    def is_set(self):
        return self()


def _update_whisper_stage(job_id, value, message, *, allow_cancelled=False):
    if not job_id:
        return
    jobs_queue.update_job_progress(
        job_id=job_id,
        progress_value=value,
        progress_max=WHISPER_PROGRESS_MAX,
        progress_message=message,
        allow_cancelled=allow_cancelled,
    )


def _make_whisper_job_progress(job_id, title, *, cancelled_event=None):
    """Build a thread-safe worker progress callback forwarding stage updates to Jobs Manager."""
    if not job_id:
        return None
    lock = threading.Lock()
    state = {"last_value": 2, "saw_download": False, "in_transcription": False}
    default_message = f"Transcribing {title} with WhisperAI"

    def _on_progress(event):
        if not isinstance(event, dict):
            return
        message = str(event.get("message") or event.get("status") or "").strip()
        fraction = _extract_progress_fraction(event)
        if fraction is None and not message:
            return
        with lock:
            if message and _is_model_download_message(message):
                if not state["in_transcription"]:
                    state["saw_download"] = True
                    if fraction is not None:
                        raw = 2 + round(fraction * (_DOWNLOAD_END_PCT - 2))
                        mapped = max(state["last_value"], min(_DOWNLOAD_END_PCT, raw))
                    else:
                        mapped = state["last_value"]
                else:
                    # Mid-flow model/VAD download (e.g. after audio extraction) keeps
                    # the current job percentage so a 2/2 download-ready frame never
                    # jumps the overall transcription bar to 92%.
                    mapped = state["last_value"]
            else:
                state["in_transcription"] = True
                low = (
                    _DOWNLOAD_END_PCT
                    if state["saw_download"]
                    else _TRANSCRIBE_START_PCT
                )
                if fraction is not None:
                    raw = low + round(fraction * (_TRANSCRIBE_END_PCT - low))
                    mapped = max(state["last_value"], min(_TRANSCRIBE_END_PCT, raw))
                else:
                    mapped = state["last_value"]
            state["last_value"] = mapped
        try:
            jobs_queue.update_job_progress(
                job_id=job_id,
                progress_value=mapped,
                progress_max=WHISPER_PROGRESS_MAX,
                progress_message=message or default_message,
            )
        except JobCancelled:
            if cancelled_event is not None:
                cancelled_event.set()

    return _on_progress


def _make_fallback_job_progress(job_id, *, cancelled_event=None):
    """Forward WhisperAI fallback stage text to an outer search job without altering its progress count."""
    if not job_id:
        return None

    def _on_progress(event):
        if not isinstance(event, dict):
            return
        message = str(event.get("message") or event.get("status") or "").strip()
        if not message:
            return
        lower = message.lower()
        display = (
            message
            if any(
                token in lower
                for token in ("whisper", "parakeet", "silero", "ffmpeg", "transcrib")
            )
            else f"WhisperAI: {message}"
        )
        try:
            jobs_queue.update_job_progress(
                job_id=job_id,
                progress_message=display,
            )
        except JobCancelled:
            if cancelled_event is not None:
                cancelled_event.set()

    return _on_progress


def transcribe_via_plugin(
    video,
    target_language,
    *,
    audio_languages=None,
    cancel=None,
    on_progress=None,
):
    """Run WhisperAI transcription via the Plugin Hub transcriber worker."""
    from . import whisper_runtime

    video_path = getattr(video, "original_path", None) or getattr(video, "name", None)
    if not video_path:
        raise JobFailed("Video path is unavailable for WhisperAI transcription.")

    cancelled_exc = []
    cancel_check = None
    if cancel is not None:
        from subliminal_patch.core import ListingStopped

        def _check_cancel():
            try:
                if callable(cancel):
                    return bool(cancel())
                if hasattr(cancel, "is_set"):
                    return bool(cancel.is_set())
            except JobCancelled as exc:
                cancelled_exc.append(exc)
                return True
            except ListingStopped as exc:
                orig = getattr(exc, "original", None)
                if isinstance(orig, JobCancelled):
                    cancelled_exc.append(orig)
                return True
            return False

        cancel_check = _check_cancel

    extra_kwargs = {"on_progress": on_progress} if on_progress is not None else {}
    try:
        result = whisper_runtime.transcribe_video(
            str(video_path),
            str(getattr(target_language, "alpha3", target_language)),
            audio_languages=_video_audio_languages(video, audio_languages),
            cancel_check=cancel_check,
            **extra_kwargs,
        )
    except whisper_runtime.WhisperRuntimeError as exc:
        if exc.code == "cancelled":
            if cancelled_exc:
                raise cancelled_exc[0] from exc
            raise JobCancelled(
                "WhisperAI transcription cancelled.",
                job_id=getattr(cancel, "job_id", None),
            ) from exc
        raise JobFailed(exc.message) from exc

    if not isinstance(result, dict):
        return []
    raw_b64 = result.get("content_b64") or ""
    if not raw_b64 or result.get("empty"):
        return []
    content = base64.b64decode(raw_b64)
    if not content.strip():
        return []
    sha = result.get("content_sha256") or hashlib.sha256(content).hexdigest()
    subtitle = WhisperSubtitle(
        language=target_language,
        content=content,
        subtitle_id=f"whisperai-{sha[:16]}",
    )
    try:
        computed = compute_score(subtitle.get_matches(video), subtitle, video)
        subtitle.score = computed[0] if isinstance(computed, tuple) else int(computed)
    except Exception:
        is_episode = hasattr(video, "season") and hasattr(video, "episode")
        subtitle.score = DEFAULT_SCORES["episode" if is_episode else "movie"]["hash"]
    return [subtitle]


def whisper_fallback_subtitle(
    video,
    target_language,
    *,
    audio_languages=None,
    cancel=None,
    raise_on_error=False,
    on_progress=None,
):
    """Automatic WhisperAI fallback using the Plugin Hub transcriber plugin."""
    if getattr(target_language, "forced", False):
        return []
    from . import whisper_runtime

    availability = whisper_runtime.whisper_availability()
    if not availability.get("available"):
        return []
    effective_cancel = cancel
    effective_progress = on_progress
    if effective_progress is None:
        fallback_job_id = getattr(cancel, "job_id", None)
        if fallback_job_id:
            progress_cancel = threading.Event()
            effective_progress = _make_fallback_job_progress(
                fallback_job_id, cancelled_event=progress_cancel
            )
            effective_cancel = _CombinedCancel(cancel, progress_cancel)
    extra_kwargs = (
        {"on_progress": effective_progress} if effective_progress is not None else {}
    )
    try:
        return transcribe_via_plugin(
            video,
            target_language,
            audio_languages=audio_languages,
            cancel=effective_cancel,
            **extra_kwargs,
        )
    except JobCancelled:
        raise
    except Exception:
        logging.exception(
            "BAZARR WhisperAI plugin fallback failed for %s",
            getattr(video, "original_path", getattr(video, "name", "unknown")),
        )
        if raise_on_error:
            raise
        return []


def ensure_whisper_available():
    """Verify WhisperAI is installed, enabled, unblocked, and configured."""
    from . import whisper_runtime

    if whisper_runtime.whisper_plugin_installed():
        availability = whisper_runtime.whisper_availability()
        if not availability["available"]:
            status_code = 503 if not availability["active"] else 409
            raise WhisperUnavailableError(
                availability["reason"], status_code=status_code
            )
        return

    _ensure_provider_hub_registered()
    if WHISPER_PROVIDER not in provider_registry.names():
        raise WhisperUnavailableError(
            "WhisperAI plugin is not installed. Install it from Plugin Hub.",
            status_code=503,
        )

    enabled = list(getattr(settings.general, "enabled_providers", None) or [])
    disabled = set(getattr(settings.general, "disabled_providers", None) or ())
    if WHISPER_PROVIDER not in enabled or WHISPER_PROVIDER in disabled:
        raise WhisperUnavailableError(
            "WhisperAI provider is not enabled.", status_code=409
        )

    if WHISPER_PROVIDER in _runtime_blocked_provider_ids() or _provider_detached(
        WHISPER_PROVIDER
    ):
        raise WhisperUnavailableError(
            "WhisperAI provider is currently unavailable.", status_code=503
        )

    if provider_is_throttled(WHISPER_PROVIDER):
        raise WhisperUnavailableError(
            "WhisperAI provider is currently throttled.", status_code=503
        )

    installation = _whisper_hub_installation()
    if installation is not None and installation.get("active_version"):
        try:
            from provider_hub.service import missing_required_fields

            missing = missing_required_fields(installation)
        except Exception:
            missing = []
        if missing:
            raise WhisperUnavailableError(
                f"WhisperAI provider is not configured (missing: {', '.join(missing)}).",
                status_code=409,
            )

    configs = get_providers_auth()
    whisper_cfg = configs.get(WHISPER_PROVIDER) or {}
    if not str(whisper_cfg.get("endpoint") or "").strip():
        raise WhisperUnavailableError(
            "WhisperAI endpoint is not configured.", status_code=409
        )


def resolve_target_language(language, *, hi=False, forced=False):
    """Build a Subzero Language object from an alpha2/alpha3 language code."""
    if not isinstance(language, str) or not language.strip():
        raise ValueError("language is required")
    raw = language.strip()
    if len(raw) == 2:
        code3 = alpha3_from_alpha2(raw)
        if not code3:
            raise ValueError(f"Unknown subtitle language: {language}")
    elif len(raw) == 3:
        code3 = raw.lower()
    else:
        raise ValueError(f"Unknown subtitle language: {language}")

    try:
        lang_obj = _get_lang_obj(code3)
    except Exception as exc:
        raise ValueError(f"Unknown subtitle language: {language}") from exc

    if forced:
        lang_obj = Language.rebuild(lang_obj, forced=True)
    if hi:
        lang_obj = Language.rebuild(lang_obj, hi=True)
    return lang_obj


def _whisper_history_message(result, subtitle):
    try:
        code3 = subtitle.language.alpha3
        lang_name = language_from_alpha3(code3) or code3
    except Exception:
        lang_name = result.language_code
    if subtitle.language.hi:
        modifier = " HI"
    elif subtitle.language.forced:
        modifier = " forced"
    else:
        modifier = ""
    return f"{lang_name}{modifier} subtitles transcribed on demand with WhisperAI."


def _lookup_episode(series_id, episode_id, arr_instance_id=None):
    query = (
        select(
            TableEpisodes.id,
            TableEpisodes.arr_instance_id,
            TableEpisodes.sonarrSeriesId,
            TableEpisodes.sonarrEpisodeId,
            TableEpisodes.path,
            TableEpisodes.sceneName,
            TableEpisodes.audio_language,
            TableEpisodes.season,
            TableEpisodes.episode,
            TableEpisodes.title.label("episodeTitle"),
            TableShows.profileId,
            TableShows.title,
        )
        .select_from(TableEpisodes)
        .join(TableShows, TableShows.id == TableEpisodes.series_id)
        .where(TableEpisodes.sonarrEpisodeId == episode_id)
    )
    if series_id is not None:
        query = query.where(TableEpisodes.sonarrSeriesId == series_id)
    rows = database.execute(
        scoped(query, TableEpisodes.arr_instance_id, arr_instance_id).limit(2)
    ).all()
    if not rows:
        return None, ("Episode not found", 404)
    if len(rows) > 1:
        return None, (
            "This episode exists in more than one instance; specify arr_instance_id",
            409,
        )
    return rows[0], None


def _lookup_movie(radarr_id, arr_instance_id=None):
    query = select(
        TableMovies.id,
        TableMovies.arr_instance_id,
        TableMovies.radarrId,
        TableMovies.path,
        TableMovies.sceneName,
        TableMovies.audio_language,
        TableMovies.profileId,
        TableMovies.title,
        TableMovies.year,
    ).where(TableMovies.radarrId == radarr_id)
    rows = database.execute(
        scoped(query, TableMovies.arr_instance_id, arr_instance_id).limit(2)
    ).all()
    if not rows:
        return None, ("Movie not found", 404)
    if len(rows) > 1:
        return None, (
            "This movie exists in more than one instance; specify arr_instance_id",
            409,
        )
    return rows[0], None


def _resolve_whisper_queue_target(
    media_type, *, arr_instance_id, series_id, episode_id, radarr_id, event_id, item_id
):
    if media_type == "episode":
        row, error = _lookup_episode(
            series_id, episode_id, arr_instance_id=arr_instance_id
        )
        if error or row is None:
            return None, None, error or ("Episode not found", 404)
        label = (
            f"{row.title} - S{row.season:02d}E{row.episode:02d} - {row.episodeTitle}"
        )
        return label, row.arr_instance_id, None

    if media_type == "movie":
        row, error = _lookup_movie(radarr_id, arr_instance_id=arr_instance_id)
        if error or row is None:
            return None, None, error or ("Movie not found", 404)
        label = f"{row.title} ({row.year})" if row.year else row.title
        return label, row.arr_instance_id, None

    if media_type == "sports":
        from sportarr.identity import resolve_event_in_session
        from sportarr.workflows import require_sports_enabled

        require_sports_enabled()
        context = resolve_event_in_session(database, event_id, arr_instance_id)
        row = database.get(TableSportsEvents, event_id)
        label = getattr(row, "title", None) or f"sports event {event_id}"
        return label, context.arr_instance_id, None

    if media_type == "source":
        from media_sources.context import (
            SourceItemGone,
            resolve_item,
            source_item_title,
        )
        from media_sources.manual import current_manual_source

        try:
            source = current_manual_source(resolve_item(item_id))
        except SourceItemGone:
            return None, None, ("Source item not found", 404)
        except JobFailed as exc:
            return None, None, (str(exc), 409)
        return source_item_title(source), None, None

    raise ValueError(f"Unsupported media_type for WhisperAI: {media_type}")


def queue_whisper_transcription(
    media_type,
    *,
    language,
    hi=False,
    forced=False,
    translate=False,
    arr_instance_id=None,
    series_id=None,
    episode_id=None,
    radarr_id=None,
    event_id=None,
    item_id=None,
):
    """Validate WhisperAI readiness and queue an on-demand transcription job."""
    resolve_target_language(language, hi=bool(hi), forced=bool(forced))
    ensure_whisper_available()

    label, resolved_instance_id, error = _resolve_whisper_queue_target(
        media_type,
        arr_instance_id=arr_instance_id,
        series_id=series_id,
        episode_id=episode_id,
        radarr_id=radarr_id,
        event_id=event_id,
        item_id=item_id,
    )
    if error:
        return None, error

    job_id = jobs_queue.feed_jobs_pending_queue(
        job_name=f"Transcribing subtitles with WhisperAI for {label}",
        module=__name__,
        func="transcribe_item_with_whisper",
        kwargs={
            "media_type": media_type,
            "language": language,
            "hi": bool(hi),
            "forced": bool(forced),
            "translate": bool(translate),
            "arr_instance_id": resolved_instance_id,
            "series_id": series_id,
            "episode_id": episode_id,
            "radarr_id": radarr_id,
            "event_id": event_id,
            "item_id": item_id,
        },
        is_progress=True,
        progress_max=WHISPER_PROGRESS_MAX,
        return_existing=True,
    )
    return job_id, None


def _run_whisper_pool(
    video,
    target_language,
    media_type,
    profile_id,
    use_original_format,
    *,
    audio_languages=None,
    context=None,
    cancel=None,
    on_progress=None,
):
    from . import whisper_runtime

    if whisper_runtime.whisper_plugin_installed():
        extra_kwargs = {"on_progress": on_progress} if on_progress is not None else {}
        return transcribe_via_plugin(
            video,
            target_language,
            audio_languages=audio_languages,
            cancel=cancel,
            **extra_kwargs,
        )

    pool = _init_pool(
        media_type,
        profile_id=profile_id,
        providers=[WHISPER_PROVIDER],
        context=context,
    )
    try:
        if (
            not getattr(pool, "providers", None)
            or WHISPER_PROVIDER not in pool.providers
        ):
            raise JobFailed("WhisperAI provider is unavailable in the provider pool.")

        list_kwargs = {"provider_order": [WHISPER_PROVIDER], "exhaustive": False}
        if cancel is not None:
            from subtitles.manual import _stop_check

            stop = _stop_check(cancel)
            if stop is not None:
                list_kwargs["cancel"] = stop

        listed = pool.list_subtitles_prioritized(
            video, {target_language}, **list_kwargs
        )
        downloaded = pool.download_fallback_subtitles(
            listed,
            video,
            {target_language},
            hearing_impaired="don't prefer",
            use_original_format=use_original_format,
        )
        return downloaded
    finally:
        pool.terminate()


def _save_to_disk(
    video,
    subtitle,
    video_path,
    media_type,
    arr_instance_id,
    *,
    publication_guard=None,
    validate_destination=None,
    on_publish=None,
):
    chmod = (
        int(settings.general.chmod, 8)
        if not sys.platform.startswith("win") and settings.general.chmod_enabled
        else None
    )
    written_paths = []

    def write(destination, content):
        if validate_destination is not None:
            validate_destination(destination)
        guard = (
            (lambda: publication_guard(output_path=destination))
            if publication_guard is not None
            else None
        )
        return write_subtitle_file(
            video_path,
            destination,
            content,
            written_paths=written_paths,
            on_publish=on_publish,
            **({"publication_guard": guard} if guard is not None else {}),
        )

    saved = save_subtitles(
        video.original_path,
        [subtitle],
        single=settings.general.single_language,
        tags=None,
        m49_language_tag=bool(getattr(settings.general, "use_m49_language_tag", False)),
        directory=get_target_folder(video_path),
        chmod=chmod,
        formats=(subtitle.format,),
        path_decoder=force_unicode,
        write_subtitle=write,
    )
    return [
        item
        for item in saved
        if item.storage_path in written_paths and os.path.isfile(item.storage_path)
    ]


def _audio_language_name(raw_audio):
    items = get_audio_profile_languages(raw_audio)
    return items[0]["name"] if items else "None"


def _transcribe_sports(
    *,
    event_id,
    arr_instance_id,
    target_language,
    translate,
    job_id,
):
    from sportarr.artifacts import capture_artifact, validate_artifact_stat
    from sportarr.output import validate_output_path
    from sportarr.profile_hooks import capture_profile_operation
    from sportarr.subtitles import (
        _publish_after_release,
        candidate_signature,
        sports_history,
        sports_manual_operation,
    )
    from sportarr.workflows import SportsJobSignal

    cancel = SportsJobSignal(arr_instance_id, job_id) if job_id else None
    with sports_manual_operation(event_id, arr_instance_id, cancel=cancel) as (
        context,
        validate,
        publication_guard,
        video_path,
    ):
        row = database.get(TableSportsEvents, context.event_id, populate_existing=True)
        if not row:
            raise JobFailed("Sports event not found in database.")
        if not os.path.exists(video_path):
            raise JobFailed(f"Sports video file not found: {video_path}")

        if job_id:
            activity.register(
                activity.activity_id_for_job(job_id),
                operation="manual_download",
                scope_kind="media",
                media_type="sports",
                title=row.title,
                arr_instance_id=context.arr_instance_id,
            )
            _update_whisper_stage(job_id, 2, f"Transcribing {row.title} with WhisperAI")

        profile = (
            get_profiles_list(profile_id=context.profile_id)
            if context.profile_id
            else None
        )
        use_original_format = bool(
            profile and profile.get("originalFormat") in (1, "1", True, "True")
        )
        audio_languages = get_audio_profile_languages(row.audio_language)
        audio_language = audio_languages[0]["name"] if audio_languages else "None"

        video = get_video(
            force_unicode(video_path),
            row.title,
            row.sceneName or "None",
            providers={WHISPER_PROVIDER},
            media_type="sports",
            context=context,
            cancel=cancel,
        )
        if not video:
            raise JobFailed(f"Could not analyze sports video: {video_path}")

        progress_cancel = threading.Event() if job_id else None
        on_progress = (
            _make_whisper_job_progress(
                job_id, row.title, cancelled_event=progress_cancel
            )
            if job_id
            else None
        )
        effective_cancel = (
            _CombinedCancel(cancel, progress_cancel)
            if progress_cancel is not None
            else cancel
        )
        downloaded = _run_whisper_pool(
            video,
            target_language,
            "sports",
            context.profile_id,
            use_original_format,
            audio_languages=audio_languages,
            context=context,
            cancel=effective_cancel,
            on_progress=on_progress,
        )
        if not downloaded:
            raise JobFailed(
                "WhisperAI did not produce a subtitle for this sports event."
            )

        subtitle = downloaded[0]
        if not subtitle.content:
            raise JobFailed("WhisperAI returned empty subtitle content.")
        subtitle.mods = get_subzero_mods(context.arr_instance_id)

        _update_whisper_stage(
            job_id, _STAGE_WRITE_SRT_PCT, "Writing transcribed SRT subtitle"
        )

        _, max_score, _ = _get_scores("sports")
        destination = os.path.join(
            get_target_folder(video_path) or os.path.dirname(video_path), ".destination"
        )

        from subtitles.sync import auto_sync_slot

        with (
            auto_sync_slot(context.arr_instance_id, job_id=job_id, cancel=cancel),
            _publish_after_release(video_path, context.arr_instance_id) as changes,
            subtitle_write_locks(video_path, destination, cancel=cancel),
        ):
            validate()
            saved_subtitles = _save_to_disk(
                video,
                subtitle,
                video_path,
                "sports",
                context.arr_instance_id,
                publication_guard=publication_guard,
                validate_destination=lambda dest: validate_output_path(context, dest),
                on_publish=lambda written: changes.append(("download", written)),
            )
            if not saved_subtitles:
                raise JobFailed("Unable to save transcribed subtitle file to disk.")

            saved_sub = saved_subtitles[0]
            clear_mismatch_after_manual_save(
                video, "sports", saved_subtitles, context.arr_instance_id
            )

            _update_whisper_stage(
                job_id,
                _STAGE_POSTPROCESS_PCT,
                "Post-processing transcribed subtitle",
                allow_cancelled=True,
            )

            result = process_subtitle(
                subtitle=saved_sub,
                media_type="sports",
                audio_language=audio_language,
                path=video_path,
                max_score=max_score,
                is_upgrade=False,
                is_manual=True,
                job_id=job_id,
                context=context,
                validate=validate,
                cancel=cancel,
                publication_guard=publication_guard,
                auto_translate=bool(translate),
            )
            if not result or not os.path.isfile(saved_sub.storage_path):
                raise JobFailed("Transcribed subtitle could not be processed.")

            result.provider = WHISPER_PROVIDER
            result.message = _whisper_history_message(result, saved_sub)

            signature = candidate_signature(context)
            artifact = capture_artifact(
                context, saved_sub.storage_path, signature, cancel
            )
            with publication_guard(output_path=saved_sub.storage_path) as (
                session,
                _check,
            ):
                validate_artifact_stat(artifact, saved_sub.storage_path)
                sports_history(session, context, result, action=2, artifact=artifact)

            store_subtitles_sports(
                context.event_id, context.arr_instance_id, cancel=cancel
            )
            profile_operation = capture_profile_operation(
                context,
                signature,
                saved_sub.storage_path,
                artifact,
                cancel,
            )

        if not settings.general.dont_notify_manual_actions:
            try:
                send_notifications_sports(
                    context.event_id,
                    result.message,
                    arr_instance_id=context.arr_instance_id,
                )
            except Exception:
                logging.exception(
                    "BAZARR could not send a sports WhisperAI notification"
                )

        if translate:
            _update_whisper_stage(
                job_id,
                _STAGE_TRANSLATE_HANDOFF_PCT,
                "Handing off transcribed subtitle for translation",
                allow_cancelled=True,
            )
            _trigger_auto_translation(
                result.language_code.split(":")[0],
                saved_sub.storage_path,
                video_path,
                "sports",
                source_score_percent=result.score * 100 / MAX_SCORES["movie"],
                forced=bool(saved_sub.language.forced),
                sports_operation=profile_operation,
                cancel=cancel,
            )
        _trigger_combine(
            video_path,
            "sports",
            None,
            None,
            None,
            sports_operation=profile_operation,
            cancel=cancel,
        )

        event_stream(type="sports", action="update", payload=context.event_id)
        event_stream(type="badges")
        if job_id:
            jobs_queue.update_job_progress(
                job_id=job_id,
                progress_value="max",
                progress_message="WhisperAI transcription complete",
                allow_cancelled=True,
            )
        return result


def _prepare_source_whisper_video(source):
    from media_sources.manual import source_search_title

    profile = (
        get_profiles_list(profile_id=source.profile_id) if source.profile_id else None
    )
    use_original_format = bool(
        profile and profile.get("originalFormat") in (1, "1", True, "True")
    )
    try:
        video = get_video(
            force_unicode(source.path),
            source_search_title(source),
            str(source.scene_name or "None"),
            providers={WHISPER_PROVIDER},
            media_type=source.media_type,
            source=source,
        )
    except ValueError as exc:
        raise JobFailed(f"Could not read video file: {exc}") from exc
    if not video:
        raise JobFailed(f"Could not read video file: {source.path}")
    return video, use_original_format


def _save_and_process_source_whisper(
    source, video, subtitle, audio_language, *, translate, job_id, cancel
):
    from subtitles.manual import _save_downloaded_subtitles

    video_path = source.path
    pool_media_type = source.media_type
    destination = os.path.join(
        get_target_folder(video_path) or os.path.dirname(video_path), ".destination"
    )
    publish = publication_callback(
        pool_media_type, video_path, "download", None, source=source
    )
    _update_whisper_stage(
        job_id, _STAGE_WRITE_SRT_PCT, "Writing transcribed SRT subtitle"
    )
    published_versions = {}
    with subtitle_write_locks(video_path, destination, cancel=cancel):
        saved_subtitles = _save_downloaded_subtitles(
            video,
            subtitle,
            video_path,
            on_publish=publish,
            source=source,
            published_versions=published_versions,
        )
    if not saved_subtitles:
        raise JobFailed("Unable to save transcribed subtitle file to disk.")

    saved_sub = saved_subtitles[0]
    _update_whisper_stage(
        job_id,
        _STAGE_POSTPROCESS_PCT,
        (
            "Post-processing transcribed subtitle and queueing translation"
            if translate
            else "Post-processing transcribed subtitle"
        ),
        allow_cancelled=True,
    )

    _, max_score, _ = _get_scores(pool_media_type)
    result = process_subtitle(
        subtitle=saved_sub,
        media_type=pool_media_type,
        audio_language=audio_language,
        is_upgrade=False,
        is_manual=True,
        path=video_path,
        max_score=max_score,
        job_id=job_id,
        source=source,
        auto_translate=bool(translate),
        published_file_version=published_versions.get(saved_sub.storage_path),
    )
    if not result:
        raise JobFailed(
            "The transcribed subtitle was saved but could not be processed."
        )
    if translate:
        _update_whisper_stage(
            job_id,
            _STAGE_TRANSLATE_HANDOFF_PCT,
            "Handing off transcribed subtitle for translation",
            allow_cancelled=True,
        )
    result.provider = WHISPER_PROVIDER
    result.message = _whisper_history_message(result, saved_sub)
    return result


def _finalize_source_whisper(source, result, *, observed, job_id):
    from app.notifier import send_notifications_source
    from media_sources.context import resolve_same_item
    from media_sources.db import source_transaction
    from media_sources.history import history_log_source
    from media_sources.indexer import index_and_notify_item

    if observed is not None:
        activity.note_publication(
            observed,
            outcome="success",
            language=getattr(result, "language_code", None),
            provider=WHISPER_PROVIDER,
        )

    with source_transaction() as connection:
        history_log_source(2, source, result, target=connection)

    current = resolve_same_item(source)
    if current is not None:
        if getattr(result, "source_indexed", False) is not True:
            index_and_notify_item(current)
        if current.kind == "sports_event":
            try:
                event_stream(type="source-sports", payload=current.source_id)
            except Exception:
                logging.exception(
                    "BAZARR could not refresh Sports activity for source item %s",
                    current.item_id,
                )
        if not settings.general.dont_notify_manual_actions:
            try:
                send_notifications_source(current, result.message)
            except Exception:
                logging.exception(
                    "BAZARR could not send a WhisperAI notification for source item %s",
                    current.item_id,
                )

    event_stream(type="badges")
    if job_id:
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value="max",
            progress_message="WhisperAI transcription complete",
            allow_cancelled=True,
        )


def _transcribe_source(*, item_id, target_language, translate, job_id):
    from media_sources.context import SourceItemGone, resolve_item, source_item_title
    from media_sources.manual import current_manual_source

    try:
        source = resolve_item(item_id)
    except SourceItemGone as exc:
        raise JobFailed("Source item not found in database.") from exc
    source = current_manual_source(source)

    cancel = _JobStop(job_id) if job_id else None
    title = source_item_title(source)
    audio_languages = get_audio_profile_languages(source.audio_language)
    audio_language = audio_languages[0]["name"] if audio_languages else "None"

    observed = (
        activity.register(
            activity.activity_id_for_job(job_id),
            operation="manual_download",
            scope_kind="media",
            media_type=source.publication_type,
            title=title,
        )
        if job_id
        else None
    )
    _update_whisper_stage(job_id, 2, f"Transcribing {title} with WhisperAI")

    video, use_original_format = _prepare_source_whisper_video(source)
    progress_cancel = threading.Event() if job_id else None
    on_progress = (
        _make_whisper_job_progress(job_id, title, cancelled_event=progress_cancel)
        if job_id
        else None
    )
    effective_cancel = (
        _CombinedCancel(cancel, progress_cancel)
        if progress_cancel is not None
        else cancel
    )
    downloaded = _run_whisper_pool(
        video,
        target_language,
        source.media_type,
        source.profile_id,
        use_original_format,
        audio_languages=audio_languages,
        cancel=effective_cancel,
        on_progress=on_progress,
    )
    if not downloaded:
        raise JobFailed("WhisperAI did not produce a subtitle.")

    subtitle = downloaded[0]
    if not subtitle.content:
        raise JobFailed("WhisperAI returned empty subtitle content.")
    subtitle.mods = get_subzero_mods(None)
    subtitle.source_context = source
    subtitle.arr_instance_id = None

    result = _save_and_process_source_whisper(
        source,
        video,
        subtitle,
        audio_language,
        translate=translate,
        job_id=job_id,
        cancel=cancel,
    )
    _finalize_source_whisper(source, result, observed=observed, job_id=job_id)
    return result


def transcribe_item_with_whisper(
    media_type,
    language,
    hi=False,
    forced=False,
    translate=False,
    arr_instance_id=None,
    series_id=None,
    episode_id=None,
    radarr_id=None,
    event_id=None,
    item_id=None,
    job_id=None,
):
    """Execute on-demand WhisperAI transcription for an episode, movie, sports event, or source item."""
    if settings.general.utf8_encode:
        os.environ["SZ_KEEP_ENCODING"] = ""
    else:
        os.environ["SZ_KEEP_ENCODING"] = "True"

    try:
        ensure_whisper_available()
    except WhisperUnavailableError as exc:
        raise JobFailed(exc.message) from exc

    target_language = resolve_target_language(
        language, hi=bool(hi), forced=bool(forced)
    )

    if media_type == "sports":
        try:
            return _transcribe_sports(
                event_id=event_id,
                arr_instance_id=arr_instance_id,
                target_language=target_language,
                translate=bool(translate),
                job_id=job_id,
            )
        except (JobCancelled, JobFailed):
            raise
        except Exception as exc:
            raise JobFailed(
                str(exc) or "WhisperAI transcription failed for sports event."
            ) from exc

    if media_type == "source":
        try:
            return _transcribe_source(
                item_id=item_id,
                target_language=target_language,
                translate=bool(translate),
                job_id=job_id,
            )
        except (JobCancelled, JobFailed):
            raise
        except Exception as exc:
            raise JobFailed(
                str(exc) or "WhisperAI transcription failed for source item."
            ) from exc

    cancel = _JobStop(job_id) if job_id else None

    if media_type == "episode":
        row, error = _lookup_episode(
            series_id, episode_id, arr_instance_id=arr_instance_id
        )
        if error or not row:
            raise JobFailed(error[0] if error else "Episode not found in database.")
        arr_instance_id = row.arr_instance_id
        series_id = row.sonarrSeriesId
        episode_id = row.sonarrEpisodeId
        video_path = path_mappings.path_replace_instance(
            row.path, arr_instance_id, "series"
        )
        pool_media_type = "series"
        score_media_type = "series"
        title = row.title
        scene_name = row.sceneName or "None"
        profile_id = row.profileId
        audio_languages = get_audio_profile_languages(row.audio_language)
        audio_language = audio_languages[0]["name"] if audio_languages else "None"
        activity_kwargs = dict(
            media_type="episode",
            title=title,
            episode_title=row.episodeTitle,
            season=row.season,
            episode=row.episode,
            arr_instance_id=arr_instance_id,
            upstream_series_id=series_id,
            upstream_episode_id=episode_id,
        )
    elif media_type == "movie":
        row, error = _lookup_movie(radarr_id, arr_instance_id=arr_instance_id)
        if error or not row:
            raise JobFailed(error[0] if error else "Movie not found in database.")
        arr_instance_id = row.arr_instance_id
        radarr_id = row.radarrId
        video_path = path_mappings.path_replace_instance(
            row.path, arr_instance_id, "movie"
        )
        pool_media_type = "movie"
        score_media_type = "movie"
        title = row.title
        scene_name = row.sceneName or "None"
        profile_id = row.profileId
        audio_languages = get_audio_profile_languages(row.audio_language)
        audio_language = audio_languages[0]["name"] if audio_languages else "None"
        activity_kwargs = dict(
            media_type="movie",
            title=title,
            arr_instance_id=arr_instance_id,
            upstream_movie_id=radarr_id,
        )
    else:
        raise JobFailed(f"Unsupported media type: {media_type}")

    if not os.path.exists(video_path):
        raise JobFailed(f"Media file not found: {video_path}")

    observed = (
        activity.register(
            activity.activity_id_for_job(job_id),
            operation="manual_download",
            scope_kind="media",
            **activity_kwargs,
        )
        if job_id
        else None
    )
    _update_whisper_stage(job_id, 2, f"Transcribing {title} with WhisperAI")

    profile = get_profiles_list(profile_id=profile_id) if profile_id else None
    use_original_format = bool(
        profile and profile.get("originalFormat") in (1, "1", True, "True")
    )

    try:
        video = get_video(
            force_unicode(video_path),
            title,
            scene_name,
            providers={WHISPER_PROVIDER},
            media_type=pool_media_type,
        )
    except ValueError as exc:
        raise JobFailed(f"Could not read video file: {exc}") from exc
    if not video:
        raise JobFailed(f"Could not read video file: {video_path}")
    if arr_instance_id is not None:
        video.arr_instance_id = arr_instance_id

    progress_cancel = threading.Event() if job_id else None
    on_progress = (
        _make_whisper_job_progress(job_id, title, cancelled_event=progress_cancel)
        if job_id
        else None
    )
    effective_cancel = (
        _CombinedCancel(cancel, progress_cancel)
        if progress_cancel is not None
        else cancel
    )
    downloaded = _run_whisper_pool(
        video,
        target_language,
        pool_media_type,
        profile_id,
        use_original_format,
        audio_languages=audio_languages,
        cancel=effective_cancel,
        on_progress=on_progress,
    )
    if not downloaded:
        raise JobFailed("WhisperAI did not produce a subtitle.")

    subtitle = downloaded[0]
    if not subtitle.content:
        raise JobFailed("WhisperAI returned empty subtitle content.")
    subtitle.mods = get_subzero_mods(arr_instance_id)
    if arr_instance_id is not None:
        subtitle.arr_instance_id = arr_instance_id

    _update_whisper_stage(
        job_id, _STAGE_WRITE_SRT_PCT, "Writing transcribed SRT subtitle"
    )

    destination = os.path.join(
        get_target_folder(video_path) or os.path.dirname(video_path), ".destination"
    )
    publish = publication_callback(
        pool_media_type, video_path, "download", arr_instance_id
    )

    with subtitle_write_locks(video_path, destination, cancel=cancel):
        saved_subtitles = _save_to_disk(
            video,
            subtitle,
            video_path,
            pool_media_type,
            arr_instance_id,
            on_publish=publish,
        )

    if not saved_subtitles:
        raise JobFailed("Unable to save transcribed subtitle file to disk.")

    saved_sub = saved_subtitles[0]
    clear_mismatch_after_manual_save(
        video, pool_media_type, saved_subtitles, arr_instance_id
    )

    _update_whisper_stage(
        job_id,
        _STAGE_POSTPROCESS_PCT,
        (
            "Post-processing transcribed subtitle and queueing translation"
            if translate
            else "Post-processing transcribed subtitle"
        ),
        allow_cancelled=True,
    )

    _, max_score, _ = _get_scores(score_media_type)
    result = process_subtitle(
        subtitle=saved_sub,
        media_type=pool_media_type,
        audio_language=audio_language,
        is_upgrade=False,
        is_manual=True,
        path=video_path,
        max_score=max_score,
        job_id=job_id,
        arr_instance_id=arr_instance_id,
        auto_translate=bool(translate),
    )
    if not result:
        raise JobFailed(
            "The transcribed subtitle was saved but could not be processed."
        )
    if translate:
        _update_whisper_stage(
            job_id,
            _STAGE_TRANSLATE_HANDOFF_PCT,
            "Handing off transcribed subtitle for translation",
            allow_cancelled=True,
        )

    result.provider = WHISPER_PROVIDER
    result.message = _whisper_history_message(result, saved_sub)
    if observed is not None:
        activity.note_publication(
            observed,
            outcome="success",
            language=getattr(result, "language_code", None),
            provider=WHISPER_PROVIDER,
        )

    if media_type == "episode":
        history_log(2, series_id, episode_id, result, arr_instance_id=arr_instance_id)
        if not settings.general.dont_notify_manual_actions:
            send_notifications(
                series_id, episode_id, result.message, arr_instance_id=arr_instance_id
            )
        store_subtitles(result.path, video_path, arr_instance_id=arr_instance_id)
        event_stream(type="series", action="update", payload=series_id)
        event_stream(type="episode", action="update", payload=row.id)
    else:
        history_log_movie(2, radarr_id, result, arr_instance_id=arr_instance_id)
        if not settings.general.dont_notify_manual_actions:
            send_notifications_movie(
                radarr_id, result.message, arr_instance_id=arr_instance_id
            )
        store_subtitles_movie(result.path, video_path, arr_instance_id=arr_instance_id)
        event_stream(type="movie", action="update", payload=radarr_id)

    if job_id:
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value="max",
            progress_message="WhisperAI transcription complete",
            allow_cancelled=True,
        )

    return result
