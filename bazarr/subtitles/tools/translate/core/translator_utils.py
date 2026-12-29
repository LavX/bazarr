# coding=utf-8

import logging
import os
import srt
import pysubs2
import datetime
from contextlib import contextmanager
from io import StringIO

from typing import Union
from types import SimpleNamespace

from app.config import settings
from app.jobs_queue import JobCancelled, JobFailed
from subzero.language import Language
from subliminal_patch.core import get_subtitle_path
from subliminal_patch.score import MAX_SCORES
from languages.custom_lang import CustomLanguage
from languages.get_languages import (
    alpha3_from_alpha2,
    language_from_alpha2,  # noqa: F401
    language_from_alpha3,  # noqa: F401
)
from subtitles.processing import ProcessSubtitlesResult
from subtitles.encoding import decode_subtitle_bytes
from subtitles.indexer.utils import get_subtitle_destination_path
from utilities.path_mappings import path_mappings

from app.database import TableShows, TableEpisodes, TableMovies, database, select

logger = logging.getLogger(__name__)


def validate_translation_params(video_path, source_srt_file, from_lang, to_lang):
    """Validate translation parameters."""
    if not os.path.exists(source_srt_file):
        raise FileNotFoundError(f"Source subtitle file not found: {source_srt_file}")

    if not from_lang or not to_lang:
        raise ValueError("Source and target languages must be specified")

    if str(from_lang).strip().lower() == str(to_lang).strip().lower():
        raise ValueError("Source and target languages must differ")

    return True


def convert_language_codes(to_lang, forced=False, hi=False):
    """Convert and validate language codes."""
    orig_to_lang = to_lang
    to_lang = alpha3_from_alpha2(to_lang)

    # Check custom languages first: babelfish accepts some of their codes (e.g. 'spl')
    # as-is, which would bypass the mapping to the official language and region and
    # produce wrong subtitle filenames.
    custom_lang_obj = CustomLanguage.from_value(to_lang, "alpha3")
    if custom_lang_obj:
        lang_obj = CustomLanguage.subzero_language(custom_lang_obj)
    else:
        try:
            lang_obj = Language(to_lang)
        except ValueError:
            raise ValueError(f"Unable to translate to {to_lang}")

    if forced:
        lang_obj = Language.rebuild(lang_obj, forced=True)
    if hi:
        lang_obj = Language.rebuild(lang_obj, hi=True)

    return lang_obj, orig_to_lang


def translated_destination_path(video_path, to_lang, forced, hi):
    """The folder-resolved path a translation targeting ``to_lang`` writes to.

    One resolution names the file everywhere it is named: the translate write
    path computes its destination here, and the sports profile operation binds
    its expected destination here too, because the sports write guard compares
    the two and refuses a translation whose names disagree.

    The name carries the regional tag when the target is a custom language
    that has one (es-419 for Spanish Latino), never the language's internal
    code, with the forced and HI tags in their usual place behind it.
    """
    lang_obj, _ = convert_language_codes(to_lang, forced, hi)
    naming_language = (
        lang_obj if isinstance(lang_obj, Language) else lang_obj.subzero_language()
    )
    custom_lang_obj = CustomLanguage.from_value(alpha3_from_alpha2(to_lang), "alpha3")
    if custom_lang_obj is not None and custom_lang_obj.regional_tag is not None:
        naming_language = SimpleNamespace(basename=custom_lang_obj.regional_tag)

    dest_srt_file_if_alongside_video = get_subtitle_path(
        video_path,
        language=naming_language,
        extension=".srt",
        forced_tag=forced,
        hi_tag=hi,
        m49_language_tag=bool(getattr(settings.general, "use_m49_language_tag", False)),
    )

    # Resolved as a write target, not a lookup: the file does not exist yet on a
    # first translation, and the lookup helper answered None for custom folders.
    return get_subtitle_destination_path(
        file=video_path, subtitle=os.path.basename(dest_srt_file_if_alongside_video)
    )


def validate_source_translation_input(translator):
    """Recheck captured source cues immediately before an external submission."""
    source = getattr(translator, "source", None)
    if source is None:
        return
    from media_sources.indexer import (
        SourcePublicationOwnerIndex,
        source_subtitle_directories,
    )
    from media_sources.translation import automatic_translation_is_current, live_source
    from utilities.helper import get_subtitle_destination_folder
    from subtitles.tools.subsync_engines import (
        SubtitleSourceChanged,
        sync_output_owner_is_unique,
        validate_subtitle_versions,
    )

    path = translator.source_srt_file
    if path != getattr(translator, "_translation_input_path", path):
        raise SourceTranslationChanged("The selected source subtitle changed")
    current = live_source(source)
    if current is None or current.path != translator.video_path:
        raise SourceTranslationChanged(
            "The source item moved, was removed, or was disabled"
        )
    folder_policy = settings.general.subfolder, get_subtitle_destination_folder()
    directory = os.path.normcase(os.path.realpath(os.path.dirname(path)))
    current_directories = {
        os.path.normcase(os.path.realpath(folder))
        for folder in source_subtitle_directories(current.path)
    }
    if directory not in current_directories:
        raise SourceTranslationChanged("The configured source subtitle folder changed")
    owners = SourcePublicationOwnerIndex()
    if not sync_output_owner_is_unique(current.path, path, ownership_index=owners):
        raise SourceTranslationInputAmbiguous(
            "The translation input does not have one media owner"
        )
    captured = getattr(translator, "expected_destination_versions", ())
    if captured and not automatic_translation_is_current(
        current,
        path,
        translator.from_lang,
        translator.orig_to_lang,
        translator.forced,
        translator.hi,
    ):
        raise SourceTranslationChanged(
            "The source profile or translation eligibility changed"
        )
    snapshots = (
        getattr(translator, "expected_runtime_versions", ())
        or getattr(translator, "_versions", ())
        or getattr(translator, "_translation_input_versions", ())
    )
    try:
        if snapshots:
            if os.path.realpath(path) != snapshots[0].path:
                raise SourceTranslationChanged(
                    "The source subtitle now resolves to a different file"
                )
            validate_subtitle_versions(snapshots[:1])
        validate_subtitle_versions(captured)
        source_tool = getattr(translator, "source_tool", None)
        if source_tool is not None:
            selected = source_tool.source
            if (
                not selected.same_item(source)
                or selected.source_id != source.source_id
                or selected.library_id != source.library_id
                or selected.path != source.path
                or selected.kind != source.kind
                or source_tool.sidecar.path != path
            ):
                raise SourceTranslationChanged(
                    "The captured source item or subtitle changed"
                )
            source_tool.check_current(current)
    except (OSError, SubtitleSourceChanged) as error:
        raise SourceTranslationChanged(
            "The source subtitle changed before translation"
        ) from error
    if folder_policy != (settings.general.subfolder, get_subtitle_destination_folder()):
        raise SourceTranslationChanged("The configured source subtitle folder changed")


def load_translation_input(translator, loader):
    """Read the captured physical input after checking its current ownership."""
    from subtitles.tools.subsync_engines import (
        SubtitleSourceChanged,
        capture_subtitle_versions,
        read_regular_subtitle,
        validate_subtitle_versions,
    )

    path = translator.source_srt_file
    source = getattr(translator, "source", None)
    runtime_versions = getattr(translator, "expected_runtime_versions", ())
    if source is not None:
        if not hasattr(translator, "_translation_input_path"):
            translator._translation_input_path = path
        runtime_versions = (
            runtime_versions
            or getattr(translator, "_versions", ())
            or getattr(translator, "_translation_input_versions", ())
        )
        if not runtime_versions:
            runtime_versions = capture_subtitle_versions(
                translator.video_path, (os.path.realpath(path),)
            )
            translator._translation_input_versions = runtime_versions
        validate_source_translation_input(translator)

    if runtime_versions:
        captured_input = runtime_versions[0].path
        if os.path.realpath(path) != captured_input:
            raise SourceTranslationChanged(
                "The source subtitle now resolves to a different file"
            )
        path = captured_input
    source_tool = getattr(translator, "source_tool", None)
    automatic_source = source is not None and bool(
        getattr(translator, "expected_destination_versions", ())
    )
    from_lang = getattr(translator, "from_lang", None)
    if source_tool is None and not automatic_source:
        try:
            return loader(path, encoding="utf-8")
        except (UnicodeDecodeError, pysubs2.exceptions.FormatAutodetectionError):
            with open(path, "rb") as handle:
                raw = handle.read()
            content, _ = decode_subtitle_bytes(raw, language=from_lang)
            return pysubs2.SSAFile.from_file(StringIO(content, newline=None))
    try:
        if source_tool is not None:
            raw = source_tool.sidecar.read()
        else:
            raw = read_regular_subtitle(
                path, runtime_versions[0].version, strict_metadata=True
            )
            validate_subtitle_versions(runtime_versions[:1], strict_metadata=True)
        content, _ = decode_subtitle_bytes(raw, language=from_lang)
        return pysubs2.SSAFile.from_file(StringIO(content, newline=None))
    except (OSError, SubtitleSourceChanged) as error:
        if source_tool is None and isinstance(error, OSError):
            raise
        raise SourceTranslationChanged(
            "The source subtitle changed before translation"
        ) from error


def translation_write_kwargs(translator, job_id):
    """The staged_subtitle_write arguments this translation's own context adds.

    A sports operation supplies its publication guard, its bound destination
    versions and its cancel signal. An auto-queued translation supplies the
    destination versions its queueing sighting captured, so a subtitle that
    landed while the job waited is refused rather than replaced. The two
    never mix: an operation binds its own versions, which already carry the
    same guarantee from the moment it bound them.
    """
    if getattr(translator, "sports_operation", None) is not None:
        from sportarr.profile_hooks import sports_write_kwargs

        return dict(sports_write_kwargs(translator, job_id))
    captured = getattr(translator, "expected_destination_versions", ())
    # Runtime legacy dispatch retains its input and destination snapshots. These
    # must not turn a manual source request into an automatic profile request.
    expected = tuple(captured or ()) + tuple(
        getattr(translator, "expected_runtime_versions", ())
    )
    kwargs = {"expected_versions": expected} if expected else {}
    source = getattr(translator, "source", None)
    if source is not None:
        from media_sources.indexer import (
            SourcePublicationOwnerIndex,
            SourcePublicationOwnersChanged,
        )
        from media_sources.translation import automatic_translation_is_current
        from media_sources.wanted import arr_claim_blocks_wanted
        from subtitles.tools.subsync_engines import (
            SubtitleSourceChanged,
            subtitle_source_version,
            sync_output_owner_is_unique,
        )

        video_version = getattr(
            translator, "source_video_version", None
        ) or source_translation_video_version(translator.video_path)
        owners = SourcePublicationOwnerIndex()
        source_tool = getattr(translator, "source_tool", None)

        def prepare():
            return validate_source_translation(
                source,
                translator.video_path,
                translator.source_srt_file,
                translator.dest_srt_file,
                translator.from_lang,
                translator.orig_to_lang,
                translator.forced,
                translator.hi,
                captured,
                owners,
            )

        @contextmanager
        def publication():
            try:
                with owners.publication(
                    source,
                    prepare,
                    destination=translator.dest_srt_file,
                    cleanup_outputs=True,
                    native_owners=source_tool is not None,
                    guard_registry=source.wanted_file_stamp is not None,
                ) as (current, connection, prepared):
                    if current is None or current.profile_id != prepared.profile_id:
                        raise SourceTranslationChanged(
                            "The source item moved, was disabled, or its profile changed"
                        )
                    if (
                        current.wanted_file_stamp is not None
                        and arr_claim_blocks_wanted(current, target=connection)
                    ):
                        raise _SourceTranslationArrClaimed(
                            "An Arr item now owns the source path"
                        )
                    if source_tool is not None:
                        source_tool.check_current(current, connection)
                    if subtitle_source_version(translator.video_path) != video_version:
                        raise SourceTranslationChanged(
                            "The source media file changed during translation"
                        )
                    owners.refresh_mapped_owners()
                    if not sync_output_owner_is_unique(
                        translator.video_path, translator.source_srt_file, owners
                    ):
                        raise SourceTranslationInputAmbiguous(
                            "The translation input lost its unique media owner"
                        )
                    if not sync_output_owner_is_unique(
                        translator.video_path, translator.dest_srt_file, owners
                    ):
                        raise SourceTranslationChanged(
                            "The translated subtitle destination lost its unique media owner"
                        )
                    if captured and not automatic_translation_is_current(
                        current,
                        translator.source_srt_file,
                        translator.from_lang,
                        translator.orig_to_lang,
                        translator.forced,
                        translator.hi,
                        connection=connection,
                    ):
                        raise SourceTranslationChanged(
                            "The source translation is no longer eligible"
                        )
                    yield
            except _SourceTranslationArrClaimed:
                arr_claim_blocks_wanted(source)
                raise
            except (SourcePublicationOwnersChanged, SubtitleSourceChanged) as error:
                raise SourceTranslationChanged(str(error)) from error

        kwargs.update(publication_guard=publication, invalidate_outputs=False)
    return kwargs


class SourceTranslationChanged(JobCancelled):
    """The source item or its translation request ceased to be current."""


class _SourceTranslationArrClaimed(SourceTranslationChanged):
    """Abort publication before recording the Arr shadow outside the transaction."""


class SourceTranslationInputAmbiguous(SourceTranslationChanged):
    """The subtitle input is shared, so an automatic job can search providers instead."""


def source_translation_video_version(video_path):
    from subtitles.tools.subsync_engines import subtitle_source_version

    version = subtitle_source_version(video_path)
    if version is None:
        raise SourceTranslationChanged(
            "The source media file is missing or unavailable"
        )
    return version


def validate_source_translation(
    source,
    video_path,
    subtitle_path,
    destination,
    from_lang,
    to_lang,
    forced,
    hi,
    captured=(),
    owners=None,
):
    """Validate the queued source item, profile and write destination."""
    from media_sources.indexer import SourcePublicationOwnerIndex
    from media_sources.translation import automatic_translation_is_current, live_source
    from subtitles.tools.subsync_engines import sync_output_owner_is_unique

    current = live_source(source)
    if current is None or current.path != video_path:
        raise SourceTranslationChanged(
            "The source item moved, was removed, or was disabled"
        )
    if destination != translated_destination_path(video_path, to_lang, forced, hi):
        raise SourceTranslationChanged("The configured subtitle destination changed")
    if captured and (
        str(captured[0].path) != destination
        or not automatic_translation_is_current(
            current, subtitle_path, from_lang, to_lang, forced, hi
        )
    ):
        raise SourceTranslationChanged(
            "The source profile or translation eligibility changed"
        )
    if owners is None:
        owners = SourcePublicationOwnerIndex()
    if not sync_output_owner_is_unique(video_path, destination, ownership_index=owners):
        raise SourceTranslationChanged(
            "The translated subtitle destination does not have one media owner"
        )
    if not sync_output_owner_is_unique(
        video_path, subtitle_path, ownership_index=owners
    ):
        raise SourceTranslationInputAmbiguous(
            "The translation input does not have one media owner"
        )
    return current


class EmptySourceTranslation(JobFailed):
    """The engine returned no usable change to a source subtitle's dialogue."""

    def __init__(self):
        super().__init__(
            "The translator returned no translated cues",
            reason="empty_translation",
            retryable=False,
        )


# Bidi_Control characters from Unicode. Joiners used to shape words are meaningful and stay.
_BIDI_CONTROLS = str.maketrans(
    "", "", "\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
)


def require_source_translation(source, original, translated):
    """Stop before publication if none of the subtitle cues was translated."""
    if source is None:
        return
    for old, new in zip(original, translated):
        if isinstance(new, str):
            before = old.translate(_BIDI_CONTROLS).strip()
            after = new.translate(_BIDI_CONTROLS).strip()
            if before and after and before != after:
                return
    raise EmptySourceTranslation()


def record_source_translation(source, result):
    """Record an action-6 row when the translation belongs to a source item."""
    if source is None:
        return False
    from media_sources.db import source_transaction
    from media_sources.history import history_log_source

    with source_transaction() as connection:
        history_log_source(6, source, result, target=connection)
    return True


def create_process_result(
    message,
    video_path,
    orig_to_lang,
    forced,
    hi,
    dest_srt_file,
    media_type,
    sports_context=None,
    source=None,
):
    """Create a ProcessSubtitlesResult object with common parameters."""
    if source is not None:

        def prr(path):
            return path

        score_type = "episode" if source.kind == "episode" else "movie"
        score = round(
            (settings.translator.default_score / 100) * MAX_SCORES[score_type]
        )
    elif sports_context is not None:
        from sportarr.subtitles import reverse_path

        def prr(path):
            return reverse_path(sports_context, path)

        score = round((settings.translator.default_score / 100) * MAX_SCORES["movie"])
    elif media_type == "episode":
        prr = path_mappings.path_replace_reverse
        score = round((settings.translator.default_score / 100) * MAX_SCORES["episode"])
    else:
        prr = path_mappings.path_replace_reverse_movie
        score = round((settings.translator.default_score / 100) * MAX_SCORES["movie"])

    return ProcessSubtitlesResult(
        message=message,
        reversed_path=prr(video_path),
        downloaded_language_code2=orig_to_lang,
        downloaded_provider=None,
        score=score,
        forced=forced,
        subtitle_id=None,
        reversed_subtitles_path=prr(dest_srt_file),
        hearing_impaired=hi,
    )


def add_translator_info(dest_srt_file, info):
    if settings.translator.translator_info:
        # Load the SRT content
        with open(dest_srt_file, "r", encoding="utf-8") as f:
            srt_content = f.read()

        # Parse subtitles
        subtitles = list(srt.parse(srt_content))

        if subtitles:
            # Find the last subtitle's end time and add the info after it
            last_end = max(sub.end for sub in subtitles)
            start_time = last_end + datetime.timedelta(milliseconds=100)
            end_time = start_time + datetime.timedelta(seconds=4)
        else:
            # If no subtitles exist, add at the end of a typical video
            start_time = datetime.timedelta(hours=2)
            end_time = start_time + datetime.timedelta(seconds=4)

        # Add the info subtitle at the end
        new_sub = srt.Subtitle(
            index=len(subtitles) + 1, start=start_time, end=end_time, content=info
        )
        subtitles.append(new_sub)

        # Re-index (no sorting needed since we're adding at the end)
        for i, sub in enumerate(subtitles, start=1):
            sub.index = i

        with open(dest_srt_file, "w", encoding="utf-8") as f:
            f.write(srt.compose(subtitles))


# The callers do not agree on how to spell this: the manual translate endpoint
# sends "movie" while the batch and mass-operation paths send "movies". Both mean
# the same thing, and matching only one of them silently produced an empty title
# and an empty prompt description for every movie translated from its own page.
MOVIE_MEDIA_TYPES = ("movie", "movies")


def is_movie_media_type(media_type) -> bool:
    return str(media_type or "").strip().lower() in MOVIE_MEDIA_TYPES


def _scope(statement, table, arr_instance_id):
    """Narrow a lookup to the owning arr instance (#156).

    ``radarrId`` and ``sonarrSeriesId`` are unique only together with
    ``arr_instance_id``, so an unscoped query can return a sibling instance's
    media. Callers that genuinely have no owner (older paths, and the tests that
    seed a single instance) pass None and keep the previous behaviour.
    """
    if arr_instance_id is None:
        return statement
    return statement.where(table.arr_instance_id == arr_instance_id)


def get_description(
    media_type,
    radarr_id,
    sonarr_series_id,
    arr_instance_id=None,
    sports_context=None,
    source=None,
):
    if source is not None:
        from media_sources.context import source_item_title

        return source_item_title(source)
    if sports_context is not None:
        from sportarr.profile_hooks import metadata

        return metadata(sports_context)[1]
    try:
        if is_movie_media_type(media_type):
            movie = database.execute(
                _scope(
                    select(
                        TableMovies.title,
                        TableMovies.imdbId,
                        TableMovies.year,
                        TableMovies.overview,
                    ).where(TableMovies.radarrId == radarr_id),
                    TableMovies,
                    arr_instance_id,
                )
            ).first()

            if movie:
                return (
                    f"You will translate movie that is called {movie.title} from {movie.year} "
                    f"and it has IMDB ID = {movie.imdbId}. Its overview: {movie.overview}"
                )
            else:
                logger.info(f"No movie found for this radarr_id: {radarr_id}")  # noqa: G004
                return ""

        else:
            series = database.execute(
                _scope(
                    select(
                        TableShows.title,
                        TableShows.imdbId,
                        TableShows.year,
                        TableShows.overview,
                    ).where(TableShows.sonarrSeriesId == sonarr_series_id),
                    TableShows,
                    arr_instance_id,
                )
            ).first()

            if series:
                return (
                    f"You will translate TV show that is called {series.title} from {series.year} "
                    f"and it has IMDB ID = {series.imdbId}. Its overview: {series.overview}"
                )
            else:
                logger.info(
                    f"No series found for this sonarr_series_id: {sonarr_series_id}"  # noqa: G004
                )
                return ""
    except Exception:
        logger.exception("Problem with getting media info")
        return ""


def get_title(
    media_type: str,
    radarr_id: Union[int, None] = None,
    sonarr_series_id: Union[int, None] = None,
    sonarr_episode_id: Union[int, None] = None,
    arr_instance_id: Union[int, None] = None,
    sports_context=None,
    source=None,
) -> str:
    if source is not None:
        from media_sources.context import source_item_title

        return source_item_title(source)
    if sports_context is not None:
        from sportarr.profile_hooks import metadata

        return metadata(sports_context)[0]
    try:
        if is_movie_media_type(media_type):
            if radarr_id is None:
                return ""

            movie_row = database.execute(
                _scope(
                    select(TableMovies.title).where(TableMovies.radarrId == radarr_id),
                    TableMovies,
                    arr_instance_id,
                )
            ).first()

            if movie_row is None:
                return ""

            title_attr = getattr(movie_row, "title", None)
            if title_attr is None:
                return ""

            movie_title = str(title_attr).strip()
            if movie_title == "":
                return ""

            return movie_title

        # Handle series
        if sonarr_series_id is None:
            return ""

        series_row = database.execute(
            _scope(
                select(TableShows.title).where(
                    TableShows.sonarrSeriesId == sonarr_series_id
                ),
                TableShows,
                arr_instance_id,
            )
        ).first()

        if series_row is None:
            return ""

        series_title_attr = getattr(series_row, "title", None)
        if series_title_attr is None:
            return ""

        series_title = str(series_title_attr).strip()
        if series_title == "":
            return ""

        # If episode ID is provided, get episode details and format as "Series - S##E## - Episode Title"
        if sonarr_episode_id is not None:
            episode_row = database.execute(
                _scope(
                    select(
                        TableEpisodes.season, TableEpisodes.episode, TableEpisodes.title
                    ).where(TableEpisodes.sonarrEpisodeId == sonarr_episode_id),
                    TableEpisodes,
                    arr_instance_id,
                )
            ).first()

            if episode_row is not None:
                season = getattr(episode_row, "season", None)
                episode = getattr(episode_row, "episode", None)
                episode_title = getattr(episode_row, "title", None)

                if season is not None and episode is not None:
                    season_str = f"S{season:02d}"
                    episode_str = f"E{episode:02d}"

                    full_title = f"{series_title} - {season_str}{episode_str}"

                    if episode_title and str(episode_title).strip():
                        full_title += f" - {str(episode_title).strip()}"

                    return full_title

        return series_title

    except Exception:
        logger.exception("Problem with getting title")
        return ""
