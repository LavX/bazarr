# coding=utf-8
"""What a plugin can ask the host for, and what the host hands it.

A plugin names the capabilities it needs in ``requires``. The older catalog flags
``flaresolverr`` and ``anti_captcha`` still count as the same declarations. Each
capability the host knows is delivered one of two ways:

* ``url``: the host reserves the plugin's configuration key its kind names in
  ``capability_delivery`` (FlareSolverr) and fills it for the length of each call, with
  the address of a lease (``CallLeases``, ``leases``). The address is never stored in the
  configuration a pool holds.
* ``call``: the plugin asks the host over the worker's own pipes while it serves a
  request, and the host does the work (the captcha solver). The credentials stay with
  the host and the worker needs no network path back to Bazarr+. See ``worker.py``.

Nothing here raises into a caller. A capability that cannot be bound is reported as
not ready, with a reason, and the search goes on without it.
"""

from __future__ import annotations

import base64
import contextlib
import contextvars
import logging
import math
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from . import endpoints, leases, service_health
from .kinds import EGRESS_PROXY, SUBTITLE_PROVIDER, get_kind, kind_of
from .plugin_manifest import PluginManifest
from .sdk_dist.bazarr_plugin_sdk import spillover as _sdk_spillover

logger = logging.getLogger(__name__)

FLARESOLVERR = endpoints.FLARESOLVERR_CAPABILITY
AI_HARNESS = endpoints.AI_HARNESS_CAPABILITY
HOST_CAPTCHA = "host.captcha.v1"
HOST_TRANSLATION = "host.translation.v1"
HOST_AI_TRANSFORM = "host.ai_transform.v1"
HOST_MEDIA = "host.media.v1"
HOST_SUBTITLES = "host.subtitles.v1"
HOST_PLUGINS = "host.plugins.v1"
HOST_JOBS = "host.jobs.v1"
HOST_EVENTS = "host.events.v1"
HOST_EGRESS = "host.egress.v1"
HOST_MANAGED_SERVICE = "host.managed_service.v1"
AI_TRANSFORM_BACKEND_CAPABILITY = "ai_translator.backend.v1"

_SPILLOVER_INLINE_LIMIT = _sdk_spillover.SPILLOVER_INLINE_LIMIT
_SPILLOVER_MAX_BYTES = _sdk_spillover.SPILLOVER_MAX_BYTES

DELIVERY_URL = "url"
DELIVERY_CALL = "call"

SOURCE_SETTING = "setting"
SOURCE_ENV = "env"
SOURCE_HOST = "host"
SOURCE_MANAGED = leases.SOURCE_MANAGED
SOURCE_NONE = "none"

_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*$")

# Capability id to how it is delivered. A capability a plugin requires that is not here is
# someone else's to provide (another plugin) and is not bound by the host.
CAPABILITIES: Mapping[str, str] = {
    FLARESOLVERR: DELIVERY_URL,
    AI_HARNESS: DELIVERY_URL,
    HOST_CAPTCHA: DELIVERY_CALL,
    HOST_TRANSLATION: DELIVERY_CALL,
    HOST_AI_TRANSFORM: DELIVERY_CALL,
    HOST_MEDIA: DELIVERY_CALL,
    HOST_SUBTITLES: DELIVERY_CALL,
    HOST_PLUGINS: DELIVERY_CALL,
    HOST_JOBS: DELIVERY_CALL,
    HOST_EVENTS: DELIVERY_CALL,
    HOST_EGRESS: DELIVERY_CALL,
    HOST_MANAGED_SERVICE: DELIVERY_CALL,
}

# Catalog manifests that predate ``requires`` say the same thing with a flag.
_LEGACY_FLAGS = {
    "flaresolverr": FLARESOLVERR,
    "anti_captcha": HOST_CAPTCHA,
    "host_translation": HOST_TRANSLATION,
    "host_workflow": HOST_PLUGINS,
}


@dataclass(frozen=True)
class Binding:
    capability: str
    # Where the answer came from: "setting" or "env" (a service the user pointed Bazarr+ at), "managed" (one Bazarr+
    # runs), "host" or "none".
    source: str
    ready: bool
    # A short, fixed sentence for the card when the capability is not ready.
    reason: str = ""
    # A service someone else runs: the card says so, and shows the last health result.
    external: bool = False
    health: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        found = {
            "capability": self.capability,
            "source": self.source,
            "ready": self.ready,
            "reason": self.reason,
        }
        if self.external:
            found["external"] = True
        if self.health is not None:
            found["health"] = dict(self.health)
        return found


def _manifest_of(installation) -> dict:
    manifest = (
        installation.get("manifest")
        if isinstance(installation, dict)
        else getattr(installation, "manifest", None)
    )
    return manifest if isinstance(manifest, dict) else {}


def declared_capabilities_of(manifest: Mapping[str, Any] | None) -> frozenset[str]:
    """Return all declared capabilities from ``requires`` and legacy schema-1 flags."""
    if not isinstance(manifest, Mapping):
        return frozenset()
    found: set[str] = set()
    requires = manifest.get("requires")
    if isinstance(requires, (list, tuple)):
        for item in requires:
            if isinstance(item, str) and _CAPABILITY_RE.match(item):
                found.add(item)
    for flag, capability in _LEGACY_FLAGS.items():
        if manifest.get(flag) is True:
            found.add(capability)
    return frozenset(found)


_RESERVED_OPTION_SLOT_KEYS = frozenset({"constructor", "__proto__", "prototype"})


def required_option_slot(manifest: Mapping[str, Any] | None) -> str | None:
    """Return the profile option slot required by ``manifest``, or None."""
    if not isinstance(manifest, Mapping):
        return None
    raw_slot = manifest.get("requires_option_slot")
    if isinstance(raw_slot, str) and raw_slot.strip():
        cleaned = raw_slot.strip()
        if cleaned in _RESERVED_OPTION_SLOT_KEYS:
            return None
        return cleaned
    # Legacy schema-1 compatibility mapping; remove when schema-1 host_workflow support ends.
    if manifest.get("host_workflow") is True:
        return "fallback_workflow"
    return None


def required_provided_capabilities(
    manifest: Mapping[str, Any] | None,
) -> frozenset[str]:
    """Return plugin-provided capabilities required by ``manifest``."""
    if not isinstance(manifest, Mapping):
        return frozenset()
    found: set[str] = set()
    req_provides = manifest.get("requires_provides")
    if isinstance(req_provides, (list, tuple)):
        for item in req_provides:
            if isinstance(item, str) and item.strip():
                found.add(item.strip())
    # Legacy schema-1 compatibility mapping; remove when schema-1 host_workflow support ends.
    if manifest.get("host_workflow") is True:
        found.add("workflow.v1")
    return frozenset(found)


def declared_capabilities(manifest) -> tuple[str, ...]:
    """The capabilities the host binds that a manifest declares, in a fixed order."""
    return tuple(sorted(declared_capabilities_of(manifest) & CAPABILITIES.keys()))


def _eligible(capability: str, installation) -> bool:
    """Whether the host may hand this capability to the plugin at all.

    FlareSolverr fetches any address it is given and a captcha service spends the user's
    balance, so neither goes to a plugin that merely has a field of the right name. Any
    installed plugin may use a host capability it explicitly declares in its manifest.
    """
    if capability == FLARESOLVERR:
        return endpoints.may_receive_flaresolverr(installation)
    if capability in (HOST_EGRESS, HOST_MANAGED_SERVICE):
        return kind_of(
            installation
        ) == EGRESS_PROXY and capability in declared_capabilities(
            _manifest_of(installation)
        )
    if capability in (
        AI_HARNESS,
        HOST_CAPTCHA,
        HOST_TRANSLATION,
        HOST_AI_TRANSFORM,
        HOST_MEDIA,
        HOST_SUBTITLES,
        HOST_PLUGINS,
        HOST_JOBS,
        HOST_EVENTS,
    ):
        return capability in declared_capabilities(_manifest_of(installation))
    return False


def resolve(capability: str, installation, settings=None) -> Binding:
    """Whether and how the host can supply ``capability`` to this plugin. Never raises."""
    try:
        if not _eligible(capability, installation):
            reason = (
                "This capability is not supported by the host."
                if capability not in CAPABILITIES
                else "This plugin does not declare this capability."
            )
            return Binding(
                capability,
                SOURCE_NONE,
                False,
                reason,
            )
        if capability == FLARESOLVERR:
            # An address the user typed wins over a service Bazarr+ runs: detection and installs suggest, they never
            # take over.
            url, source = endpoints.flaresolverr_url_source(settings)
            if url:
                return Binding(
                    capability,
                    source,
                    True,
                    external=True,
                    health=service_health.last(capability, url),
                )
            managed = leases.managed_service_for(capability)
            if managed is not None:
                if managed.ready():
                    return Binding(capability, SOURCE_MANAGED, True)
                return Binding(
                    capability,
                    SOURCE_MANAGED,
                    False,
                    "The managed FlareSolverr is not running yet.",
                )
            return Binding(
                capability, SOURCE_NONE, False, "No FlareSolverr address is set."
            )
        if capability == AI_HARNESS:
            url, source = endpoints.ai_harness_url_source(settings)
            if url:
                return Binding(capability, source, True, external=True)
            managed = leases.managed_service_for(capability)
            if managed is not None:
                if managed.ready():
                    return Binding(capability, SOURCE_MANAGED, True)
                return Binding(
                    capability,
                    SOURCE_MANAGED,
                    False,
                    "The managed AI Harness is not running yet.",
                )
            return Binding(
                capability, SOURCE_NONE, False, "No AI Harness service is configured."
            )
        if capability == HOST_CAPTCHA:
            from . import captcha

            if captcha.configured_vendor(settings) is None:
                return Binding(
                    capability, SOURCE_NONE, False, "No captcha service is set up."
                )
            return Binding(capability, SOURCE_HOST, True)
        if capability == HOST_TRANSLATION:
            from subtitles.tools.translate.availability import translation_available

            availability = translation_available()
            if not availability.available:
                return Binding(
                    capability,
                    SOURCE_NONE,
                    False,
                    str(availability.reason or "No translator is configured."),
                )
            return Binding(capability, SOURCE_HOST, True)
        if capability == HOST_AI_TRANSFORM:
            manifest = _manifest_of(installation)
            extends = manifest.get("extends")
            if isinstance(extends, Mapping) and extends.get("id"):
                parent_id = str(extends["id"])
                parent_row = live_row(parent_id)
                from .traits import is_installation_active_and_enabled

                if not is_installation_active_and_enabled(parent_id, parent_row):
                    return Binding(
                        capability,
                        SOURCE_NONE,
                        False,
                        f"Required parent plugin '{parent_id}' is not installed and enabled.",
                    )
            from app.database import database
            from subtitles.tools.translate.runtime.store import TranslatorStore

            store = TranslatorStore(database)
            has_ai_conn = any(
                bool(getattr(conn, "enabled", False))
                and connection_supports_ai_transform(instance, conn)
                for instance in store.list_instances()
                if getattr(instance, "enabled", True)
                for conn in store.list_connections(instance.id)
            )
            if not has_ai_conn:
                return Binding(
                    capability,
                    SOURCE_NONE,
                    False,
                    "No enabled AI Subtitle Translator connection is configured.",
                )
            return Binding(capability, SOURCE_HOST, True)
        if capability in (
            HOST_MEDIA,
            HOST_SUBTITLES,
            HOST_JOBS,
            HOST_EVENTS,
            HOST_EGRESS,
            HOST_MANAGED_SERVICE,
        ):
            return Binding(capability, SOURCE_HOST, True)
        if capability == HOST_PLUGINS:
            manifest = _manifest_of(installation)
            req_provides = sorted(required_provided_capabilities(manifest))
            if req_provides:
                from . import host_ops

                active_plugins = host_ops._build_catalog()["plugins"]
                for needed in req_provides:
                    if not any(needed in p["provides"] for p in active_plugins):
                        return Binding(
                            capability,
                            SOURCE_NONE,
                            False,
                            f"Install and enable a plugin providing '{needed}'.",
                        )
            req_slot = required_option_slot(manifest)
            if req_slot:
                from .contributions import has_selectable_option

                ok, reason = has_selectable_option(req_slot)
                if not ok:
                    return Binding(
                        capability,
                        SOURCE_NONE,
                        False,
                        reason
                        or f"Enable at least one plugin option for '{req_slot}'.",
                    )
            return Binding(capability, SOURCE_HOST, True)
    except Exception:
        logger.exception("Could not resolve %s", capability)
    return Binding(capability, SOURCE_NONE, False, "This capability is not available.")


def binding_report(installation, settings=None) -> list[dict[str, Any]]:
    """One entry per declared capability, for the plugin's card."""
    declared = declared_capabilities(_manifest_of(installation))
    return [
        resolve(capability, installation, settings).as_dict() for capability in declared
    ]


def ready_url_fields(installation, fields: set[str], settings=None) -> set[str]:
    """Which of these configuration fields can be filled by a service lease."""
    delivery = get_kind(kind_of(installation)).capability_delivery
    return {
        key
        for capability, (key, shape) in delivery.items()
        if shape == DELIVERY_URL
        and key in fields
        and resolve(capability, installation, settings).ready
    }


def _provider_url_fields(raw: dict) -> list[tuple[str, str]]:
    schema = raw.get("config_schema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return []
    delivery = get_kind(SUBTITLE_PROVIDER).capability_delivery
    return [
        (capability, key)
        for capability, (key, shape) in delivery.items()
        if shape == DELIVERY_URL and key in properties
    ]


def has_external_binding(plugin: PluginManifest, capability: str) -> bool:
    """Whether a configured external address can supply this provider's requirement."""
    if (
        plugin.kind != SUBTITLE_PROVIDER
        or capability != FLARESOLVERR
        or capability not in plugin.requires
    ):
        return False
    try:
        return any(
            needed == capability for needed, _ in _provider_url_fields(plugin.raw)
        ) and bool(endpoints.flaresolverr_url_source()[0])
    except Exception as error:
        logger.warning(
            "Could not read the external binding for %s (%s)",
            capability,
            type(error).__name__,
        )
        return False


def deliver(config: dict, properties: dict, installation, settings) -> None:
    """Reserve the key of each ``url`` capability in the plugin's configuration.

    Runs after the stored config, the schema defaults and the plugin's own settings
    section are merged, so a value the user set for the provider is never replaced. The
    host does not write an address here: it is filled for each call from a lease
    (``CallLeases``), so one that is leased cannot outlive its call and one that was
    changed applies at once. The key is set to an empty string, so that a pool holding an
    address from before drops it. A plugin whose schema has no such key, or that may not
    receive the capability, is left as it is.
    """
    try:
        delivery = get_kind(kind_of(installation)).capability_delivery
    except Exception:
        return
    for capability, (key, shape) in delivery.items():
        if shape != DELIVERY_URL or key not in properties:
            continue
        if config.get(key) not in (None, "", [], {}):
            continue
        if not _eligible(capability, installation):
            continue
        # Assigned even though there is nothing to put here: a persistent pool merges the new config over the one
        # it holds, so an absent key would keep an old address.
        config[key] = ""


def _read_installations() -> dict[str, Any]:
    try:
        from . import state

        installations = state.load_state().get("installations")
        return installations if isinstance(installations, dict) else {}
    except Exception as error:
        logger.warning(
            "Could not read the plugin installations (%s)", type(error).__name__
        )
        return {}


def live_row(
    provider_id, *, installations: Mapping[str, Any] | None = None
) -> dict | None:
    """The installation in force, from a fresh read or the snapshot held by one provider call."""
    try:
        if installations is None:
            installations = _read_installations()
        row = installations.get(str(provider_id))
    except Exception:
        logger.exception("Could not read the record of %s", provider_id)
        return None
    if not isinstance(row, dict):
        return None
    # A release that was detached (removed, revoked or held back) is in force no longer, though its row still
    # says what it said: a worker that is finishing its calls gets nothing more from the host.
    if row.get("revoked") or row.get("blocked") or row.get("state") == "removed":
        return None
    return row


def live_trust(provider_id) -> bool:
    """Whether the installation is trusted right now, read from the stored record. An unreadable record, or none,
    is not trust."""
    row = live_row(provider_id)
    return row is not None and row.get("trusted") is True


def live_active(provider_id) -> bool:
    """Whether the installation is active and enabled right now, read from the stored record.

    An unreadable, missing, revoked, blocked, removed, or disabled record returns False.
    """
    if not provider_id:
        return False
    row = live_row(provider_id)
    if row is None:
        return False
    if row.get("state") is None and row.get("active_version") is None:
        # Minimal in-memory installation record without slot fields.
        return (
            bool(row.get("enabled", True))
            and not row.get("revoked")
            and not row.get("blocked")
        )
    from .traits import is_installation_active_and_enabled

    return is_installation_active_and_enabled(str(provider_id), row)


_VALID_SOURCE_PRIORITIES = frozenset(
    {
        "external_first",
        "embedded_first",
        "external_only",
        "embedded_only",
    }
)


class HostTranslationCallError(Exception):
    """A refusal or validation error from ``host.translation.v1`` safe to return to the plugin."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _validate_existing_file(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise HostTranslationCallError(
            "invalid", f"{field_name} must be a non-empty file path."
        )
    if not os.path.isfile(value):
        raise HostTranslationCallError(
            "invalid", f"{field_name} must point to an existing file."
        )
    return value


def _optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise HostTranslationCallError("invalid", f"{field_name} must be a string.")
    return value


def _parse_bool(value: Any, field_name: str, *, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise HostTranslationCallError(
            "invalid", f"{field_name} must be true or false."
        )
    return value


def _parse_str_list(value: Any, field_name: str) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise HostTranslationCallError(
                    "invalid", f"{field_name} entries must be strings."
                )
            cleaned = item.strip()
            if cleaned:
                items.append(cleaned)
        return items
    raise HostTranslationCallError(
        "invalid", f"{field_name} must be a list of strings."
    )


def _parse_target_language(target_language: Any):
    if not isinstance(target_language, dict):
        raise HostTranslationCallError("invalid", "target_language must be an object.")
    alpha3 = target_language.get("alpha3")
    if not isinstance(alpha3, str) or not alpha3.strip():
        raise HostTranslationCallError("invalid", "target_language.alpha3 is required.")
    hi = target_language.get("hi")
    if hi is not None and not isinstance(hi, bool):
        raise HostTranslationCallError(
            "invalid", "target_language.hi must be true or false."
        )
    forced = target_language.get("forced")
    if forced is not None and not isinstance(forced, bool):
        raise HostTranslationCallError(
            "invalid", "target_language.forced must be true or false."
        )
    country = target_language.get("country_alpha2")
    if country is not None and (not isinstance(country, str) or not country.strip()):
        raise HostTranslationCallError(
            "invalid", "target_language.country_alpha2 must be a string."
        )

    from .protocol import language_from_payload

    try:
        return language_from_payload(target_language)
    except (ValueError, KeyError, TypeError) as exc:
        raise HostTranslationCallError(
            "invalid", "target_language is invalid."
        ) from exc


def _reconstruct_candidate(raw_candidate: Any):
    from subtitles.tools.translate.provider_support import LocalSourceCandidate

    if not isinstance(raw_candidate, dict):
        raise HostTranslationCallError("invalid", "candidate must be an object.")
    kind = raw_candidate.get("kind")
    if kind not in ("external", "embedded"):
        raise HostTranslationCallError(
            "invalid", "candidate.kind must be 'external' or 'embedded'."
        )
    video_path = _validate_existing_file(
        raw_candidate.get("video_path"), "candidate.video_path"
    )
    if kind == "external":
        source_path: str | None = _validate_existing_file(
            raw_candidate.get("source_path"), "candidate.source_path"
        )
        stream_index: int | None = None
    else:
        source_path = None
        stream_index = raw_candidate.get("stream_index")
        if type(stream_index) is not int or stream_index < 0:
            raise HostTranslationCallError(
                "invalid", "candidate.stream_index must be a non-negative integer."
            )
    codec = _optional_str(raw_candidate.get("codec"), "candidate.codec")
    declared_lang = _optional_str(
        raw_candidate.get("declared_lang"), "candidate.declared_lang"
    )
    detected_lang = _optional_str(
        raw_candidate.get("detected_lang"), "candidate.detected_lang"
    )
    effective_lang = _optional_str(
        raw_candidate.get("effective_lang"), "candidate.effective_lang"
    )
    hi = _parse_bool(raw_candidate.get("hi"), "candidate.hi", default=False)
    ext_or_codec = (
        _optional_str(raw_candidate.get("ext_or_codec"), "candidate.ext_or_codec") or ""
    )
    display_name = _optional_str(
        raw_candidate.get("display_name"), "candidate.display_name"
    ) or os.path.basename(video_path)
    return LocalSourceCandidate(
        kind=kind,
        video_path=video_path,
        source_path=source_path,
        stream_index=stream_index,
        codec=codec,
        declared_lang=declared_lang,
        detected_lang=detected_lang,
        effective_lang=effective_lang,
        hi=hi,
        ext_or_codec=ext_or_codec,
        display_name=display_name,
    )


_HOST_VIDEO_OWNERSHIP: contextvars.ContextVar[Mapping[str, Any] | None] = (
    contextvars.ContextVar("provider_hub_host_video_ownership", default=None)
)


def extract_video_ownership(video: Any) -> dict[str, Any] | None:
    """Capture host-verified media ownership identifiers from a Bazarr Video."""
    original_path = getattr(video, "original_path", None) or getattr(
        video, "name", None
    )
    if not isinstance(original_path, str) or not original_path.strip():
        return None
    return {
        "original_path": os.path.realpath(original_path),
        "sonarrEpisodeId": getattr(video, "sonarrEpisodeId", None),
        "sonarrSeriesId": getattr(video, "sonarrSeriesId", None),
        "radarrId": getattr(video, "radarrId", None),
        "arr_instance_id": getattr(video, "arr_instance_id", None),
    }


@contextlib.contextmanager
def host_video_ownership(ownership: Mapping[str, Any] | None):
    """Bind host-verified video ownership for host calls during one worker request."""
    token = _HOST_VIDEO_OWNERSHIP.set(ownership)
    try:
        yield
    finally:
        _HOST_VIDEO_OWNERSHIP.reset(token)


_HOST_SEARCH_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = (
    contextvars.ContextVar("provider_hub_host_search_context", default=None)
)


@contextlib.contextmanager
def host_search_context(
    *,
    is_upgrade: bool = False,
    job_id: int | None = None,
    cancel_event: threading.Event | None = None,
    attempted_transcriber_keys: set[tuple[str, str]] | None = None,
    profile_id: int | None = None,
    profile_options: Mapping[str, str] | None = None,
    profile_anime_prefs: Mapping[str, bool] | None = None,
    target_language: Any = None,
):
    """Bind per-search state without changing provider method signatures."""
    eff_cancel = cancel_event
    if job_id is not None:
        eff_cancel = _combine_cancel_events(eff_cancel, cancel_event_for(job_id=job_id))
    ctx: dict[str, Any] = {
        "is_upgrade": bool(is_upgrade),
        "job_id": job_id,
        "cancel_event": eff_cancel,
        "attempted_transcriber_keys": (
            attempted_transcriber_keys
            if attempted_transcriber_keys is not None
            else set()
        ),
        "profile_id": profile_id,
        "profile_options": dict(profile_options) if profile_options else {},
        "profile_anime_prefs": (
            dict(profile_anime_prefs) if profile_anime_prefs else {}
        ),
        "target_language": target_language,
    }
    token = _HOST_SEARCH_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _HOST_SEARCH_CONTEXT.reset(token)


def current_search_context() -> dict[str, Any] | None:
    return _HOST_SEARCH_CONTEXT.get()


def transcriber_attempt_key(video_path: str | None, language: Any) -> tuple[str, str]:
    """Canonical deduplication key shared by workflow transcriber steps and whisper fallback."""
    real_path = os.path.realpath(str(video_path or ""))
    if hasattr(language, "alpha3") and getattr(language, "alpha3", None):
        code = str(language.alpha3).strip().lower()
    else:
        code = str(language or "").split(":", 1)[0].strip().lower()
        if len(code) == 2:
            mapped = None
            try:
                from languages.get_languages import alpha3_from_alpha2

                mapped = alpha3_from_alpha2(code)
            except Exception:
                mapped = None
            if not mapped:
                try:
                    from babelfish import Language as _BabelfishLanguage

                    mapped = _BabelfishLanguage.fromalpha2(code).alpha3
                except Exception:
                    mapped = None
            if mapped:
                code = str(mapped).strip().lower()
    return (real_path, code)


def was_transcriber_attempted(
    attempted: set[tuple[str, str]], video_path: str | None, language: Any
) -> bool:
    """True when ``video_path`` was already transcribed for ``language`` or with ``auto``."""
    key = transcriber_attempt_key(video_path, language)
    return key in attempted or (key[0], "auto") in attempted


class _CallbackCancelEvent(threading.Event):
    """Event wrapper that polls a boolean or raising cancellation callback."""

    def __init__(self, check: Callable[[], bool]):
        super().__init__()
        self._check = check

    def is_set(self) -> bool:
        if super().is_set():
            return True
        try:
            if self._check():
                super().set()
                return True
        except Exception:
            super().set()
            return True
        return False

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        deadline = (
            None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        )
        while not self.is_set():
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return self.is_set()
                step = min(0.05, rem)
            else:
                step = 0.05
            super().wait(step)
        return True


def cancel_event_for(
    *,
    job_id: int | None = None,
    check: Callable[[], Any] | None = None,
) -> threading.Event | None:
    """Adapt a ``job_id`` and/or raising/boolean cancel callable into a ``threading.Event``."""
    if job_id is None and check is None:
        return None
    if isinstance(check, threading.Event) and job_id is None:
        return check

    def _poll() -> bool:
        if check is not None:
            is_set_fn = getattr(check, "is_set", None)
            if callable(is_set_fn):
                if is_set_fn():
                    return True
            elif callable(check) and check():
                return True
        if job_id is not None:
            from app.jobs_queue import JobCancelled, jobs_queue

            try:
                jobs_queue.raise_if_cancelled(job_id)
            except JobCancelled:
                return True
        return False

    return _CallbackCancelEvent(_poll)


class _CombinedCancelEvent(threading.Event):
    """Event set when either parent or child cancellation event fires."""

    def __init__(self, first: threading.Event, second: threading.Event):
        super().__init__()
        self._first = first
        self._second = second

    def is_set(self) -> bool:
        return super().is_set() or self._first.is_set() or self._second.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        deadline = (
            None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        )
        while not self.is_set():
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return self.is_set()
                step = min(0.05, rem)
            else:
                step = 0.05
            self._first.wait(step)
            if self.is_set():
                return True
        return True


def _combine_cancel_events(
    first: threading.Event | None, second: threading.Event | None
) -> threading.Event | None:
    if first is None:
        return second
    if second is None or second is first:
        return first
    return _CombinedCancelEvent(first, second)


def _reconstruct_video(
    raw_video: Any,
    fallback_video_path: str,
    *,
    ownership: Mapping[str, Any] | None = None,
):
    from subliminal_patch.core import Episode, Movie

    if raw_video is None:
        raw_video = {}
    if not isinstance(raw_video, dict):
        raise HostTranslationCallError("invalid", "video must be an object.")
    original_path = raw_video.get("original_path") or fallback_video_path
    _validate_existing_file(original_path, "video.original_path")
    kind = raw_video.get("kind")
    if kind not in (None, "", "movie", "episode"):
        raise HostTranslationCallError(
            "invalid", "video.kind must be 'movie' or 'episode'."
        )
    is_episode = kind == "episode" or (
        not kind
        and any(
            raw_video.get(field) is not None
            for field in ("series", "season", "episode")
        )
    )
    if is_episode:
        video = Episode(
            name=original_path,
            series=raw_video.get("series") or "",
            season=raw_video.get("season"),
            episode=raw_video.get("episode"),
            title=raw_video.get("title"),
            year=raw_video.get("year"),
            imdb_id=raw_video.get("imdb_id"),
            series_imdb_id=raw_video.get("series_imdb_id"),
            tmdb_id=raw_video.get("tmdb_id"),
            tvdb_id=raw_video.get("tvdb_id"),
        )
    else:
        video = Movie(
            name=original_path,
            title=raw_video.get("title")
            or os.path.splitext(os.path.basename(original_path))[0],
            year=raw_video.get("year"),
            imdb_id=raw_video.get("imdb_id"),
            tmdb_id=raw_video.get("tmdb_id"),
        )
    video.original_path = original_path
    if isinstance(ownership, Mapping):
        expected_path = ownership.get("original_path")
        if (
            isinstance(expected_path, str)
            and expected_path
            and os.path.realpath(original_path) == expected_path
            and os.path.realpath(fallback_video_path) == expected_path
        ):
            if is_episode:
                if ownership.get("sonarrEpisodeId") is not None:
                    setattr(video, "sonarrEpisodeId", ownership["sonarrEpisodeId"])
                if ownership.get("sonarrSeriesId") is not None:
                    setattr(video, "sonarrSeriesId", ownership["sonarrSeriesId"])
            else:
                if ownership.get("radarrId") is not None:
                    setattr(video, "radarrId", ownership["radarrId"])
            if ownership.get("arr_instance_id") is not None:
                setattr(video, "arr_instance_id", ownership["arr_instance_id"])
    return video


def _parse_requested_timeout(value: Any) -> float:
    if value is None:
        return 600.0
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        raise HostTranslationCallError("invalid", "timeout must be a positive number.")
    return float(min(value, 86400))


def host_translation_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    video_ownership: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Answer one ``host.translation.v1`` call from an active plugin worker."""
    if allowed is not None and not allowed():
        raise HostTranslationCallError(
            "denied", "This plugin may not use the translation service."
        )
    if cancelled is not None and cancelled.is_set():
        raise HostTranslationCallError("timeout", "The request ran out of time.")
    remaining = float(timeout)
    if remaining <= 0:
        raise HostTranslationCallError("timeout", "The request ran out of time.")
    if not isinstance(payload, dict):
        raise HostTranslationCallError(
            "invalid", "Translation call payload must be an object."
        )

    op = payload.get("op")
    if op == "availability":
        from subtitles.tools.translate.availability import translation_available

        availability = translation_available()
        return {
            "available": bool(availability.available),
            "reason": str(availability.reason) if availability.reason else None,
        }

    if op == "discover_sources":
        from subtitles.tools.translate.provider_support import (
            discover_translation_sources,
        )

        video_path = _validate_existing_file(payload.get("video_path"), "video_path")
        target_language = _parse_target_language(payload.get("target_language"))
        raw_priority = payload.get("source_priority")
        source_priority = (
            "external_first" if raw_priority in (None, "") else raw_priority
        )
        if (
            not isinstance(source_priority, str)
            or source_priority not in _VALID_SOURCE_PRIORITIES
        ):
            raise HostTranslationCallError("invalid", "source_priority is invalid.")
        preferred_source_languages = _parse_str_list(
            payload.get("preferred_source_languages"), "preferred_source_languages"
        )
        allow_any_source_language = _parse_bool(
            payload.get("allow_any_source_language"),
            "allow_any_source_language",
            default=True,
        )
        verify_source_language = _parse_bool(
            payload.get("verify_source_language"),
            "verify_source_language",
            default=True,
        )
        hi_fallback = _parse_bool(
            payload.get("hi_fallback"), "hi_fallback", default=True
        )
        included_codecs = _parse_str_list(
            payload.get("included_codecs"), "included_codecs"
        )
        # Never accept worker-supplied executable paths in the unsandboxed host;
        # always resolve ffprobe from host-managed binaries.
        candidates = discover_translation_sources(
            video_path,
            target_language,
            source_priority=source_priority,
            preferred_source_languages=preferred_source_languages,
            allow_any_source_language=allow_any_source_language,
            verify_source_language=verify_source_language,
            hi_fallback=hi_fallback,
            included_codecs=included_codecs,
            ffprobe_path=None,
        )
        return {
            "candidates": [
                {
                    "kind": item.kind,
                    "video_path": item.video_path,
                    "source_path": item.source_path,
                    "stream_index": item.stream_index,
                    "codec": item.codec,
                    "declared_lang": item.declared_lang,
                    "detected_lang": item.detected_lang,
                    "effective_lang": item.effective_lang,
                    "hi": bool(item.hi),
                    "ext_or_codec": item.ext_or_codec,
                    "display_name": item.display_name,
                }
                for item in candidates
            ]
        }

    if op == "translate_candidate":
        from subtitles.tools.translate.provider_support import (
            translate_candidate_to_bytes,
        )

        candidate = _reconstruct_candidate(payload.get("candidate"))
        effective_ownership = (
            video_ownership
            if video_ownership is not None
            else _HOST_VIDEO_OWNERSHIP.get()
        )
        video = _reconstruct_video(
            payload.get("video"),
            candidate.video_path,
            ownership=effective_ownership,
        )
        target_language = _parse_target_language(payload.get("target_language"))
        preferred_source_languages = _parse_str_list(
            payload.get("preferred_source_languages"), "preferred_source_languages"
        )
        allow_any_source_language = _parse_bool(
            payload.get("allow_any_source_language"),
            "allow_any_source_language",
            default=True,
        )
        verify_source_language = _parse_bool(
            payload.get("verify_source_language"),
            "verify_source_language",
            default=True,
        )
        # Never accept worker-supplied executable paths in the unsandboxed host;
        # always resolve ffmpeg from host-managed binaries.
        requested_timeout = _parse_requested_timeout(payload.get("timeout"))
        effective_timeout = min(requested_timeout, remaining)

        outcome = translate_candidate_to_bytes(
            candidate,
            video,
            target_language,
            preferred_source_languages=preferred_source_languages,
            allow_any_source_language=allow_any_source_language,
            verify_source_language=verify_source_language,
            ffmpeg_path=None,
            timeout=effective_timeout,
        )
        if outcome is None:
            return {"empty": True}
        srt_bytes, engine_name = outcome
        if not srt_bytes:
            return {"empty": True}
        return {
            "srt_b64": base64.b64encode(srt_bytes).decode("ascii"),
            "engine_name": str(engine_name or ""),
        }

    raise HostTranslationCallError("unsupported", "Unsupported translation operation.")


def _validate_spillover_filename(name: Any, field: str) -> str:
    try:
        return _sdk_spillover.validate_filename(name, field)
    except _sdk_spillover.SpilloverError as exc:
        raise HostTranslationCallError(exc.code, str(exc)) from None


def _read_spillover_json(call_temp_dir: Any, filename: str) -> Any:
    try:
        return _sdk_spillover.read_json(call_temp_dir, filename, field="filename")
    except _sdk_spillover.SpilloverError as exc:
        raise HostTranslationCallError(exc.code, str(exc)) from None


def _write_spillover_json(call_temp_dir: Any, filename: str, data: Any) -> str:
    try:
        return _sdk_spillover.write_json(
            call_temp_dir, filename, data, field="filename"
        )
    except _sdk_spillover.SpilloverError as exc:
        raise HostTranslationCallError(exc.code, str(exc)) from None


def plugin_supports_ai_transform(plugin_id: str | None) -> bool:
    """True when ``plugin_id`` is live and declares ``ai_translator.backend.v1``."""
    pid = str(plugin_id or "").strip()
    if not pid:
        return False
    row = live_row(pid)
    if row is None:
        return False
    provides = _manifest_of(row).get("provides")
    return (
        isinstance(provides, (list, tuple))
        and AI_TRANSFORM_BACKEND_CAPABILITY in provides
    )


def connection_supports_ai_transform(instance: Any, connection: Any = None) -> bool:
    """True when the effective plugin serving ``connection`` (or ``instance``) supports AI transform."""
    from subtitles.tools.translate.runtime.settings_service import serving_plugin_id

    return plugin_supports_ai_transform(serving_plugin_id(instance, connection))


def instance_supports_ai_transform(instance: Any) -> bool:
    """True when the translator instance's active plugin declares ``ai_translator.backend.v1``."""
    return connection_supports_ai_transform(instance)


def host_ai_transform_call(
    payload: Any,
    timeout: float,
    cancelled: threading.Event | None = None,
    *,
    allowed: Callable[[], bool] | None = None,
    call_temp_dir: Any = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    job_id: int | None = None,
) -> dict[str, Any]:
    """Answer one ``host.ai_transform.v1`` call without exposing raw translator credentials."""
    import json
    import uuid
    from secret_store.scrub import scrub_text

    if allowed is not None and not allowed():
        raise HostTranslationCallError(
            "denied", "This plugin may not use the AI transform capability."
        )
    if cancelled is not None and cancelled.is_set():
        raise HostTranslationCallError("cancelled", "The request was cancelled.")
    if float(timeout) <= 0:
        raise HostTranslationCallError("timeout", "The request ran out of time.")
    if not isinstance(payload, dict):
        raise HostTranslationCallError(
            "invalid", "AI transform payload must be an object."
        )

    op = payload.get("op")
    if op == "list_connections":
        from app.database import database
        from subtitles.tools.translate.runtime.store import TranslatorStore

        store = TranslatorStore(database)
        items: list[dict[str, Any]] = []
        for instance in store.list_instances():
            if not getattr(instance, "enabled", True):
                continue
            items.extend(
                {
                    "id": str(conn.id),
                    "label": str(
                        getattr(conn, "label", None)
                        or getattr(conn, "name", None)
                        or f"{conn.backend_type} ({conn.model})"
                    ),
                    "backend_type": str(conn.backend_type or ""),
                    "model": str(conn.model or ""),
                    "enabled": bool(conn.enabled),
                }
                for conn in store.list_connections(instance.id)
                if connection_supports_ai_transform(instance, conn)
            )
        return {"connections": items}

    if op == "list_models":
        raw_conn_id = payload.get("connection_id")
        if raw_conn_id in (None, ""):
            return {"models": []}
        try:
            conn_id = int(raw_conn_id)
        except (TypeError, ValueError):
            raise HostTranslationCallError(
                "invalid", "connection_id must be an integer."
            ) from None
        from app.database import database
        from subtitles.tools.translate.runtime.probe import worker_options
        from subtitles.tools.translate.runtime.settings_service import (
            TranslatorSettingsService,
        )
        from subtitles.tools.translate.runtime.store import TranslatorStore

        store = TranslatorStore(database)
        conn = store.get_connection(conn_id)
        if conn is None:
            return {"models": []}
        instance = store.get_instance(conn.instance_id)
        if instance is None or not connection_supports_ai_transform(instance, conn):
            return {"models": []}
        svc = TranslatorSettingsService(store, options_source=worker_options)
        serving = svc._serving_plugin(instance, conn)
        if getattr(conn, "plugin_id", None) and serving is None:
            return {"models": []}
        saved = store.settings_of(conn)
        try:
            res = svc.options(
                conn.instance_id, conn.backend_type, "model", saved, plugin=serving
            )
        except Exception:
            return {"models": []}
        models = [
            {"value": item["id"], "label": item.get("name") or item["id"]}
            for item in (res.get("items") or [])
            if isinstance(item, Mapping) and item.get("id")
        ]
        return {"models": models}

    if op == "transform_lines":
        from app.jobs_queue import JobCancelled, jobs_queue
        from subtitles.tools.translate.runtime.dispatch import (
            DispatchFailed,
            Dispatcher,
            GateClosed,
            JobSpec,
        )

        lines = payload.get("lines")
        if payload.get("payload_file") is not None:
            fname = _validate_spillover_filename(
                payload.get("payload_file"), "payload_file"
            )
            lines = _read_spillover_json(call_temp_dir, fname)
            if isinstance(lines, dict) and "lines" in lines:
                lines = lines["lines"]
        if not isinstance(lines, list) or not all(isinstance(x, str) for x in lines):
            raise HostTranslationCallError(
                "invalid", "lines must be a list of strings."
            )
        system_prompt = payload.get("system_prompt")
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise HostTranslationCallError("invalid", "system_prompt is required.")
        language = str(payload.get("language") or "auto").strip() or "auto"
        task_tag = str(payload.get("task_tag") or "repair").strip()
        if not re.fullmatch(r"[a-z0-9_-]{1,32}", task_tag):
            task_tag = "repair"
        raw_conn_id = payload.get("connection_id")
        pinned_conn_id = None
        if raw_conn_id not in (None, ""):
            try:
                pinned_conn_id = int(raw_conn_id)
            except (TypeError, ValueError):
                raise HostTranslationCallError(
                    "invalid", "connection_id must be an integer."
                ) from None
        model_override = _optional_str(payload.get("model_override"), "model_override")
        chunk_size = payload.get("chunk_size")
        if chunk_size is not None and (
            isinstance(chunk_size, bool)
            or not isinstance(chunk_size, int)
            or chunk_size <= 0
        ):
            raise HostTranslationCallError(
                "invalid", "chunk_size must be a positive integer."
            )
        overlap_context = payload.get("overlap_context")
        if overlap_context is not None and (
            isinstance(overlap_context, bool)
            or not isinstance(overlap_context, int)
            or overlap_context < 0
        ):
            raise HostTranslationCallError(
                "invalid", "overlap_context must be a non-negative integer."
            )
        raw_media = payload.get("media")
        media: Mapping[str, Any] = raw_media if isinstance(raw_media, Mapping) else {}
        run_key = str(job_id) if job_id is not None else uuid.uuid4().hex[:12]
        source_key = (
            f"repair:{run_key}"
            if task_tag == "repair"
            else f"transform:{task_tag}:{run_key}"
        )
        target_key = f"{task_tag}:{language}"

        def _check_cancel() -> None:
            if cancelled is not None and cancelled.is_set():
                raise JobCancelled("Cancelled", job_id=job_id)
            if job_id is not None:
                jobs_queue.raise_if_cancelled(job_id)

        def _progress(done: int, total: int, message: str) -> None:
            if on_progress is not None:
                try:
                    on_progress(
                        {"message": message, "data": {"done": done, "total": total}}
                    )
                except Exception:
                    pass
            if job_id is not None:
                try:
                    jobs_queue.update_job_progress(
                        job_id=job_id,
                        progress_value=done,
                        progress_max=total,
                        progress_message=message,
                    )
                except Exception:
                    pass

        spec = JobSpec(
            source_key=source_key,
            target_key=target_key,
            lines=list(lines),
            source_language=language,
            target_language=language,
            media=dict(media),
            history_media={
                "media_type": str(media.get("type") or task_tag),
                "media_title": media.get("title"),
            },
            pinned_connection_id=pinned_conn_id,
            queue_job_id=job_id,
            check_cancel=_check_cancel,
            progress=_progress,
            transform_mode=True,
            system_prompt=system_prompt,
            chunk_size=chunk_size,
            overlap_context=overlap_context,
            model_override=model_override,
        )

        def _resolve_model_pricing(
            connection: Any, override_model: str
        ) -> tuple[float, float] | None:
            try:
                from app.database import database
                from subtitles.tools.translate.runtime.probe import (
                    worker_options,
                    worker_resolve_model_pricing,
                )
                from subtitles.tools.translate.runtime.settings_service import (
                    TranslatorSettingsService,
                    serving_plugin_id,
                )
                from subtitles.tools.translate.runtime.store import TranslatorStore

                store = TranslatorStore(database)
                saved = store.settings_of(connection)
                instance: Any = None
                try:
                    instance = store.get_instance(connection.instance_id, fresh=True)
                except Exception:
                    instance = None
                target_plugin_id = serving_plugin_id(instance, connection) or None
                default_in = float(
                    getattr(connection, "price_input_per_million", 0.0) or 0.0
                )
                default_out = float(
                    getattr(connection, "price_output_per_million", 0.0) or 0.0
                )
                if not math.isfinite(default_in) or default_in < 0:
                    default_in = 0.0
                if not math.isfinite(default_out) or default_out < 0:
                    default_out = 0.0
                svc = TranslatorSettingsService(
                    store,
                    options_source=worker_options,
                    pricing_source=worker_resolve_model_pricing,
                )
                return svc.resolve_model_pricing(
                    connection.instance_id,
                    connection.backend_type,
                    override_model,
                    saved or {},
                    default_input_price=default_in,
                    default_output_price=default_out,
                    plugin_id=target_plugin_id,
                )
            except Exception:
                return None

        try:
            outcome = Dispatcher(resolve_model_pricing=_resolve_model_pricing).run(spec)
        except JobCancelled as exc:
            raise HostTranslationCallError(
                "cancelled", "The transform was cancelled."
            ) from exc
        except (DispatchFailed, GateClosed) as exc:
            err_reason = str(getattr(exc, "reason", "") or "").lower()
            err_cause = str(getattr(exc, "cause", "") or "").lower()
            err_class = str(getattr(exc, "error_class", "") or "").lower()
            if err_reason == "unknown_model_pricing":
                code = "unknown_model_pricing"
            elif "cap" in err_class or "cap" in err_reason:
                code = "budget_exceeded"
            elif err_cause in ("not_configured", "engine_missing"):
                code = "unavailable"
            else:
                code = "failed"
            raise HostTranslationCallError(code, scrub_text(str(exc))) from exc
        if outcome.kind == "skipped" or outcome.lines is None:
            raise HostTranslationCallError(
                "failed", "The transform did not produce output lines."
            )
        if outcome.complete is not None:
            outcome.complete()
        out_lines = list(outcome.lines)
        reply: dict[str, Any] = {
            "model": str(getattr(outcome, "model", "") or model_override or ""),
            "partial_error": outcome.partial_error,
        }
        encoded = json.dumps({"lines": out_lines}, separators=(",", ":")).encode(
            "utf-8"
        )
        if len(encoded) > _SPILLOVER_INLINE_LIMIT:
            reply["result_file"] = _write_spillover_json(
                call_temp_dir, "transform_out.json", {"lines": out_lines}
            )
        else:
            reply["lines"] = out_lines
        return reply

    raise HostTranslationCallError("unsupported", "Unsupported AI transform operation.")


def host_call_handlers(
    installation,
    *,
    call_temp_dir: Any = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    job_id: int | None = None,
) -> dict[str, Callable[[dict, float, threading.Event], dict]]:
    """The functions that answer a worker's calls, for the ``call`` capabilities it may use.

    Built when a worker is made, for a plugin that declares the capability. Each call asks again,
    against the stored record, and is refused once the plugin is disabled, removed, blocked, or
    revoked; the solver re-reads the settings as well, so a key the user changes applies to the next call.
    """
    handlers: dict[str, Callable[[dict, float, threading.Event], dict]] = {}
    provider_id = (
        installation.get("provider_id")
        if isinstance(installation, dict)
        else getattr(installation, "provider_id", None)
    )

    def active_now() -> bool:
        return live_active(provider_id)

    if _eligible(HOST_CAPTCHA, installation):
        from . import captcha

        def solve(payload, timeout, cancelled):
            return captcha.solve_call(payload, timeout, cancelled, allowed=active_now)

        handlers[HOST_CAPTCHA] = solve
    if _eligible(HOST_TRANSLATION, installation):

        def translate(payload, timeout, cancelled):
            return host_translation_call(
                payload, timeout, cancelled, allowed=active_now
            )

        handlers[HOST_TRANSLATION] = translate
    if _eligible(HOST_AI_TRANSFORM, installation):

        def ai_transform(payload, timeout, cancelled):
            return host_ai_transform_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                call_temp_dir=call_temp_dir,
                on_progress=on_progress,
                job_id=job_id,
            )

        handlers[HOST_AI_TRANSFORM] = ai_transform
    if _eligible(HOST_MEDIA, installation):
        from . import host_ops

        handlers[HOST_MEDIA] = lambda payload, timeout, cancelled: (
            host_ops.host_media_call(payload, timeout, cancelled, allowed=active_now)
        )
    if _eligible(HOST_SUBTITLES, installation):
        from . import host_ops

        def _live_caller_permissions() -> frozenset[str]:
            row = live_row(provider_id) if provider_id else None
            manifest = (
                row.get("manifest")
                if isinstance(row, Mapping) and isinstance(row.get("manifest"), Mapping)
                else (
                    installation.get("manifest")
                    if isinstance(installation, Mapping)
                    else getattr(installation, "manifest", None)
                )
            )
            perms = (
                manifest.get("permissions") if isinstance(manifest, Mapping) else None
            )
            if isinstance(perms, (list, tuple)):
                return frozenset(p for p in perms if isinstance(p, str))
            return frozenset()

        handlers[HOST_SUBTITLES] = lambda payload, timeout, cancelled: (
            host_ops.host_subtitles_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                caller_id=str(provider_id or "plugin"),
                caller_permissions=_live_caller_permissions(),
                call_temp_dir=call_temp_dir,
                on_progress=on_progress,
                job_id=job_id,
            )
        )
    if _eligible(HOST_PLUGINS, installation):
        from . import host_ops

        handlers[HOST_PLUGINS] = lambda payload, timeout, cancelled: (
            host_ops.host_plugins_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                caller_id=str(provider_id or "plugin"),
                call_temp_dir=call_temp_dir,
                job_id=job_id,
            )
        )
    if _eligible(HOST_JOBS, installation):
        from . import host_ops

        handlers[HOST_JOBS] = lambda payload, timeout, cancelled: (
            host_ops.host_jobs_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                caller_id=str(provider_id or "plugin"),
            )
        )
    if _eligible(HOST_EVENTS, installation):
        from . import host_ops

        handlers[HOST_EVENTS] = lambda payload, timeout, cancelled: (
            host_ops.host_events_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                caller_id=str(provider_id or "plugin"),
            )
        )
    if _eligible(HOST_EGRESS, installation):
        from . import host_ops

        handlers[HOST_EGRESS] = lambda payload, timeout, cancelled: (
            host_ops.host_egress_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                caller_id=str(provider_id or "plugin"),
            )
        )
    if _eligible(HOST_MANAGED_SERVICE, installation):
        from . import host_ops

        handlers[HOST_MANAGED_SERVICE] = lambda payload, timeout, cancelled: (
            host_ops.host_managed_service_call(
                payload,
                timeout,
                cancelled,
                allowed=active_now,
                caller_id=str(provider_id or "plugin"),
            )
        )
    return handlers


def open_lease(
    capability: str,
    installation,
    settings=None,
    *,
    owner: str,
    installations: Mapping[str, Any] | None = None,
) -> leases.Lease | None:
    """A lease on the service that provides ``capability``, for one holder, or None. Never raises.

    The same rules as ``resolve``: the plugin must be one the host may hand the capability to, an address the user
    typed wins, and a service Bazarr+ runs comes next. None means the call goes on without the service, as it did
    before there was one. Only the kind of a failure is logged, because an address or a token may be in its text.
    """
    try:
        if capability not in CAPABILITIES or CAPABILITIES[capability] != DELIVERY_URL:
            return None
        if not _eligible(capability, installation):
            return None
        if capability == FLARESOLVERR:
            url, source = endpoints.flaresolverr_url_source(settings)
            if url:
                service_health.note_use(capability, url)
                return leases.DirectLease(capability, owner, url, source)
            return leases.open_managed(capability, owner, installations=installations)
    except Exception as error:
        logger.warning("Could not lease %s (%s)", capability, type(error).__name__)
    return None


def _offered(capability: str, settings=None) -> bool:
    """Whether there is any service to lease for ``capability`` right now, judged without reading the state."""
    try:
        if (
            capability == FLARESOLVERR
            and endpoints.flaresolverr_url_source(settings)[0]
        ):
            return True
        return leases.has_managed(capability)
    except Exception:
        return False


class CallLeases:
    """The leases one provider call holds. The call asks for its configuration through ``config`` and ends with ``close``.

    A lease is opened the first time a request needs the address, and shared by the requests of the same call (a
    download is a request and then a selection inside the archive). ``close`` gives them all back, and runs whatever
    way the call ended. A provider with nothing to lease pays for nothing: no state is read and no lease is made.
    """

    def __init__(
        self,
        provider_id: str,
        manifest: dict,
        wanted: "list[tuple[str, str]]",
        owner: str,
        settings=None,
    ):
        self._provider_id = provider_id
        self._manifest = manifest
        self._wanted = wanted
        self._owner = owner
        self._settings = settings
        self._leases: dict[str, leases.Lease | None] = {}
        self._lock = threading.Lock()
        self._closed = False
        self._installations: dict[str, Any] | None = None

    @classmethod
    def for_provider(
        cls, provider_id: str, manifest, owner: str, settings=None
    ) -> "CallLeases":
        """The scope for a call of a provider running ``manifest`` (the validated manifest of its release), held by
        ``owner``. A manifest that names no key to fill, or none at all, gives a scope that does nothing."""
        raw = getattr(manifest, "raw", None)
        if not isinstance(raw, dict):
            return cls(provider_id, {}, [], owner, settings)
        try:
            wanted = _provider_url_fields(raw)
        except Exception:
            return cls(provider_id, raw, [], owner, settings)
        return cls(provider_id, raw, wanted, owner, settings)

    def _lease_for(self, capability: str) -> leases.Lease | None:
        with self._lock:
            if self._closed:
                return None
            if capability in self._leases:
                return self._leases[capability]
            if not _offered(capability, self._settings):
                # No typed address or registered service: no lease and no state read.
                self._leases[capability] = None
                return None
            if self._installations is None:
                # Read once for both the provider and the managed service it may lease.
                self._installations = _read_installations()
            installations = self._installations
        row = live_row(self._provider_id, installations=installations)
        # Use the declarations of the release being run and the trust from the current snapshot.
        lease = None
        if row is not None:
            installation = {
                "provider_id": self._provider_id,
                "manifest": self._manifest,
                "trusted": row.get("trusted") is True,
            }
            lease = open_lease(
                capability,
                installation,
                self._settings,
                owner=self._owner,
                installations=installations,
            )
        with self._lock:
            if self._closed or capability in self._leases:
                if lease is not None:
                    lease.close()
                return self._leases.get(capability)
            self._leases[capability] = lease
        return lease

    def config(self, config: dict) -> dict:
        """The configuration of a request: ``config`` with each key the host fills set to the address of a lease.

        A key the user gave a value is left as it is. With no lease to give, the key is left empty and the provider
        works without the service."""
        if not self._wanted or self._closed:
            return config
        filled = None
        for capability, key in self._wanted:
            if config.get(key) not in (None, "", [], {}):
                continue
            lease = self._lease_for(capability)
            if lease is None:
                continue
            try:
                address = lease.url()
            except Exception as error:
                logger.warning(
                    "The %s lease of %s could not give an address (%s)",
                    capability,
                    self._provider_id,
                    type(error).__name__,
                )
                continue
            if filled is None:
                filled = dict(config)
            filled[key] = address
        return config if filled is None else filled

    def close(self) -> None:
        """Give every lease back. Safe to call twice, and after the leases were closed from elsewhere."""
        with self._lock:
            self._closed = True
            held = [lease for lease in self._leases.values() if lease is not None]
            self._leases = {}
            self._installations = None
        for lease in held:
            lease.close()
