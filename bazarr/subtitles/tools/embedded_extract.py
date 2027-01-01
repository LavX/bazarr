# coding=utf-8
"""Extract to file: an embedded subtitle track written next to its video.

The track is pulled out of the container with the extractors translation
already uses (text as SRT, image-based tracks as they are) and written as a
new external subtitle, named the way a downloaded subtitle for that language
would be, in the folder downloads go to. It never overwrites a file. The
write gets its own history row (action 8, Extracted), the media is indexed
again, and from then on the file is an ordinary external subtitle every tool
works on.

``materialise_embedded_track`` is the primitive. The queued jobs below run it
on its own (Extract to file) or ahead of a tool the user picked on the
embedded row (the tool then works on the new file). OCR will write its result
through ``publish_new_subtitle`` with its own provider.
"""

import logging
import os
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime
from dataclasses import dataclass, replace
from types import SimpleNamespace

from subliminal_patch.core import SUBTITLE_EXTENSIONS, get_subtitle_path
from subliminal_patch.score import MAX_SCORES
from subzero.language import Language

from app.config import settings
from app.database import (
    TableArrInstances,
    TableEpisodes,
    TableHistory,
    TableHistoryMovie,
    TableHistorySports,
    TableMovies,
    TableShows,
    TableSportsEvents,
    database,
    select,
    update,
)
from app.event_handler import event_stream
from app.jobs_queue import JobFailed, jobs_queue
from arr_instances.resolution import scoped
from languages.custom_lang import CustomLanguage
from languages.get_languages import alpha3_from_alpha2, language_from_alpha2
from subtitles.new_subtitle import SubtitleFileExists, write_new_subtitle
from subtitles.tools.embedded_streams import (
    OUTPUT_EXTENSIONS,
    TEXT_OUTPUT_EXTENSIONS,
    bitmap_family,
    output_extensions,
)
from utilities.helper import get_target_folder
from utilities.path_mappings import path_mappings

logger = logging.getLogger(__name__)

EXTRACTED = 8
PROVIDER = "embedded"


class ExtractionError(Exception):
    """A reason the user can act on. ``status`` is what the API answers."""

    status = 400


def _extraction_error(message, status=400):
    error = ExtractionError(message)
    error.status = status
    return error


class TrackNotFound(ExtractionError):
    status = 404


class NotExtractable(ExtractionError):
    status = 415


@dataclass(frozen=True)
class EmbeddedTrack:
    """One embedded track as the row shows it, with where its video is."""

    media_type: str  # "movie", "episode", "sports" or "source"
    media_id: int  # radarrId, sonarrEpisodeId, or local sports/source id
    arr_instance_id: int | None
    language: str  # alpha2, as the row's language key starts
    hi: bool
    forced: bool
    video_path: str  # the local path, through the owner's mapping
    db_path: str  # the path as the row stores it
    local_id: int
    series_id: int | None  # sonarrSeriesId of an episode, or group_id of a source item
    title: str
    source_context: object = None

    @property
    def language_code(self):
        """The language as history stores it: hi wins over forced."""
        return self.language + (":hi" if self.hi else ":forced" if self.forced else "")

    @property
    def label(self):
        name = language_from_alpha2(self.language) or self.language.upper()
        return name + (" (HI)" if self.hi else " (forced)" if self.forced else "")


def _only_row(rows, not_found, id_label):
    """The one row an upstream id names.

    Two instances can hold the same radarrId or sonarrEpisodeId, so an
    unscoped request that matches both is refused rather than served from one
    of them, as the single-file download route does.
    """
    if not rows:
        raise TrackNotFound(not_found)
    if len(rows) > 1:
        raise ExtractionError(f"Ambiguous {id_label} ID; pass arr_instance_id")
    return rows[0]


def resolve_track(
    media_type, media_id, arr_instance_id, language, hi=False, forced=False
):
    """The row behind a request, scoped to its owner.

    Raises TrackNotFound, or ExtractionError (400) for an upstream id two
    instances share when the request names no owner.
    """
    if media_type == "sports":
        row = database.execute(
            scoped(
                select(
                    TableSportsEvents.id,
                    TableSportsEvents.path,
                    TableSportsEvents.arr_instance_id,
                    TableSportsEvents.title,
                )
                # An enabled Sportarr owner only: its mapping has no global
                # fallback and refuses a disabled one.
                .join(
                    TableArrInstances,
                    TableSportsEvents.arr_instance_id == TableArrInstances.id,
                )
                .where(
                    TableSportsEvents.id == media_id,
                    TableArrInstances.kind == "sportarr",
                    TableArrInstances.enabled == 1,
                ),
                TableSportsEvents.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        if not row:
            raise TrackNotFound("Sports event not found")
        owner = row.arr_instance_id
        local_id, series_id, title = row.id, None, row.title
    elif media_type == "episode":
        row = _only_row(
            database.execute(
                scoped(
                    select(
                        TableEpisodes.id,
                        TableEpisodes.path,
                        TableEpisodes.arr_instance_id,
                        TableEpisodes.sonarrSeriesId,
                        TableEpisodes.season,
                        TableEpisodes.episode,
                        TableShows.title,
                    )
                    .join(
                        TableShows,
                        TableEpisodes.series_id == TableShows.id,
                        isouter=True,
                    )
                    .where(TableEpisodes.sonarrEpisodeId == media_id),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).all(),
            "Episode not found",
            "Sonarr episode",
        )
        owner = row.arr_instance_id
        local_id, series_id = row.id, row.sonarrSeriesId
        title = (
            f"{row.title or 'Episode'} S{row.season or 0:02d}E{row.episode or 0:02d}"
        )
    elif media_type == "movie":
        row = _only_row(
            database.execute(
                scoped(
                    select(
                        TableMovies.id,
                        TableMovies.path,
                        TableMovies.arr_instance_id,
                        TableMovies.title,
                    ).where(TableMovies.radarrId == media_id),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            ).all(),
            "Movie not found",
            "Radarr movie",
        )
        owner = row.arr_instance_id
        local_id, series_id, title = row.id, None, row.title
    elif media_type == "source":
        from media_sources.context import source_item_title
        from media_sources.subtitle_tools import SourceToolError, tool_item

        try:
            source, _item = tool_item(media_id, arr_instance_id)
        except SourceToolError as error:
            raise (
                TrackNotFound(str(error))
                if error.status == 404
                else _extraction_error(str(error), error.status)
            )
        return EmbeddedTrack(
            media_type=media_type,
            media_id=source.item_id,
            arr_instance_id=None,
            language=language,
            hi=bool(hi),
            forced=bool(forced),
            video_path=source.path,
            db_path=source.path,
            local_id=source.item_id,
            series_id=source.group_id,
            title=source_item_title(source),
            source_context=source,
        )
    else:
        raise ExtractionError(f"Unknown media type: {media_type}")
    return EmbeddedTrack(
        media_type=media_type,
        media_id=media_id,
        arr_instance_id=owner,
        language=language,
        hi=bool(hi),
        forced=bool(forced),
        video_path=path_mappings.path_replace_instance(row.path, owner, media_type),
        db_path=row.path,
        local_id=local_id,
        series_id=series_id,
        title=title,
    )


def _subtitle_language(language, hi, forced):
    """The Language a downloaded subtitle in this language would carry."""
    alpha3 = alpha3_from_alpha2(language)
    custom = CustomLanguage.from_value(alpha3, "alpha3") if alpha3 else None
    lang_obj = custom.subzero_language() if custom is not None else Language(alpha3)
    return Language.rebuild(lang_obj, hi=hi, forced=forced)


def output_paths(video_path, language, hi, forced, extensions, create=False):
    """Where the extracted files go: named and placed like a downloaded subtitle.

    ``<video>.<language>[.<hi extension>|.forced].<ext>`` in the configured
    subtitle folder, or next to the video when none is set. The HI tag is the
    one the HI Extension setting names, as for downloads.
    """
    lang_obj = _subtitle_language(language, hi, forced)
    folder = get_target_folder(video_path, create=create) or os.path.dirname(video_path)
    return [
        os.path.join(
            folder,
            os.path.basename(
                get_subtitle_path(
                    video_path,
                    language=lang_obj,
                    extension=extension,
                    forced_tag=forced,
                    hi_tag=hi,
                    m49_language_tag=bool(
                        getattr(settings.general, "use_m49_language_tag", False)
                    ),
                )
            ),
        )
        for extension in extensions
    ]


def twins(video_path, paths):
    """The same names next to the video, where the indexer also reads them."""
    folder = os.path.dirname(video_path)
    return [
        os.path.join(folder, os.path.basename(path))
        for path in paths
        if os.path.dirname(path) != folder
    ]


def existing_output(video_path, paths):
    """The first of ``paths`` (or of its twins next to the video) already on disk."""
    return next(
        (path for path in (*paths, *twins(video_path, paths)) if os.path.isfile(path)),
        None,
    )


def single_language_taken(video_path, extensions):
    """The language-less subtitle already beside ``video_path`` in single-language mode, or None.

    In that mode downloads and uploads are saved as ``<video>.<ext>``, with no
    language in the name, and keep their own format (``<video>.ass``, say).
    Such a file already is the subtitle of the one language, so a text
    extraction (``extensions`` writing text) counts it as taken rather than
    write a second ``<video>.<language>.srt`` beside it. Matched the way the
    external subtitle search lists files: the name's stem equal to the
    video's ignoring case, a subtitle extension in any case, and never the
    ``.sub`` half of a VobSub pair. Looked up in the subtitle folder and next
    to the video, where the indexer reads both.
    """
    if not settings.general.single_language or not set(extensions) & set(
        TEXT_OUTPUT_EXTENSIONS
    ):
        return None
    stem = os.path.splitext(os.path.basename(video_path))[0].lower()
    beside = os.path.dirname(video_path)
    folders = [get_target_folder(video_path, create=False) or beside]
    if os.path.normcase(folders[0]) != os.path.normcase(beside):
        folders.append(beside)
    for folder in folders:
        try:
            entries = sorted(
                (
                    entry
                    for entry in os.scandir(folder)
                    if entry.is_file(follow_symlinks=False)
                ),
                key=lambda entry: entry.name,
            )
        except OSError:
            continue
        names = {entry.name.lower() for entry in entries}
        for entry in entries:
            root, extension = os.path.splitext(entry.name)
            if root.lower() != stem or extension.lower() not in SUBTITLE_EXTENSIONS:
                continue
            if extension.lower() == ".sub" and f"{root}.idx".lower() in names:
                continue
            return entry.path
    return None


def taken_output(track, extensions, extra=()):
    """The first file in the way of an extraction of ``track`` to ``extensions``, or None.

    The names output_paths() gives, then ``extra``, each also next to the
    video, then a language-less subtitle in single-language mode.
    """
    return existing_output(
        track.video_path,
        output_paths(
            track.video_path, track.language, track.hi, track.forced, extensions
        )
        + list(extra),
    ) or single_language_taken(track.video_path, extensions)


def refuse_taken_name(track, extensions):
    """Raise SubtitleFileExists when a name an extraction of ``track`` would take is a file."""
    taken = taken_output(track, extensions)
    if taken:
        raise SubtitleFileExists(taken)


def _extract_files(track, codec, work_dir, text_only=False, *, stream_index=None):
    """(extensions, files) pulled out of the video for ``track``.

    Only the track the row names: its language with exactly its HI and forced
    flags. Translate's language-only fallback would write another variant's
    text under this row's name (the full English track as Film.en.forced.srt,
    which players then show as forced subtitles), so it is off here.

    When ``stream_index`` is carried by the row and still matches that stream
    in the container, extraction addresses that stream directly: a codec-less
    WebVTT row beside a DVB track of the same language key extracts its own
    text stream instead of taking the DVB track. When ``stream_index`` is
    absent or its stream no longer matches the row (container replaced since
    indexing), extraction falls back to the 2.8.0 rule: DVB wins for a
    codec-less row unless text_only, then text, then image-based fallback.
    """
    from subtitles.tools.translate.batch import (
        BitmapCopyFailed,
        embedded_track_family,
        extract_embedded_bitmap,
        extract_embedded_subtitle,
    )

    def copy_bitmap(copy_codec, *, copy_stream_index=None):
        try:
            kwargs = {}
            if copy_stream_index is not None:
                kwargs["stream_index"] = copy_stream_index
            return extract_embedded_bitmap(
                track.video_path,
                track.language,
                track.media_type,
                work_dir,
                hi=track.hi,
                forced=track.forced,
                arr_instance_id=track.arr_instance_id,
                codec=copy_codec,
                before_copy=lambda family: refuse_taken_name(
                    track, OUTPUT_EXTENSIONS[family]
                ),
                **kwargs,
            )
        except BitmapCopyFailed as error:
            raise NotExtractable(
                f"Could not extract the {track.label} track: ffmpeg could not copy it (see the log)."
            ) from error

    if stream_index is not None:
        identified_family = embedded_track_family(
            track.video_path,
            track.language,
            track.media_type,
            hi=track.hi,
            forced=track.forced,
            arr_instance_id=track.arr_instance_id,
            stream_index=stream_index,
            strict_stream_index=True,
        )
        expected_bitmap = bitmap_family(codec)
        family_matches_codec = (
            not codec
            or (expected_bitmap is None and identified_family == "text")
            or (expected_bitmap is not None and identified_family == expected_bitmap)
        )
        if not family_matches_codec:
            identified_family = None
        if identified_family == "text":
            text = extract_embedded_subtitle(
                track.video_path,
                track.language,
                track.media_type,
                hi=track.hi,
                forced=track.forced,
                arr_instance_id=track.arr_instance_id,
                exact=True,
                codec=codec,
                stream_index=stream_index,
            )
            if text:
                return TEXT_OUTPUT_EXTENSIONS, [text]
            raise NotExtractable(
                f"Could not extract the {track.label} track: ffmpeg could not read it as text (see the log)."
            )
        elif identified_family is not None:
            if text_only:
                raise NotExtractable(
                    f"The {track.label} track could not be read as text, and the tools need text. If it is "
                    f"image-based, Extract to file copies it out as it is, for players."
                )
            bitmap_hint = codec or (
                "dvb_subtitle" if identified_family == "dvb" else identified_family
            )
            files = copy_bitmap(bitmap_hint, copy_stream_index=stream_index)
            if files:
                return output_extensions(_family_of(files)), files
            raise NotExtractable(
                f"Could not extract the {track.label} track: ffmpeg could not copy it (see the log)."
            )

    if not codec and not text_only:
        files = copy_bitmap("dvb_subtitle")
        if files:
            return output_extensions(_family_of(files)), files
    if not bitmap_family(codec):
        # A text codec picks between text tracks of one language key.
        text = extract_embedded_subtitle(
            track.video_path,
            track.language,
            track.media_type,
            hi=track.hi,
            forced=track.forced,
            arr_instance_id=track.arr_instance_id,
            exact=True,
            codec=codec,
        )
        if text:
            return TEXT_OUTPUT_EXTENSIONS, [text]
        if codec:
            # The row names a text codec that this file no longer has. Another
            # family's track under that name (a PGS copy as Film.en.sup for an
            # ASS row) is not the track the row stands for.
            raise NotExtractable(
                f"The {track.label} track was stored as {codec}, and the file no longer has a text "
                f"track of that codec. Extract to file will not substitute a different track."
            )
    if text_only:
        raise NotExtractable(
            f"The {track.label} track could not be read as text, and the tools need text. If it is "
            f"image-based, Extract to file copies it out as it is, for players."
        )
    files = copy_bitmap(codec)
    if files:
        return output_extensions(_family_of(files)), files
    raise NotExtractable(
        f"Could not extract the {track.label} track. The language track was not found, or ffmpeg "
        f"could not read it (see the log)."
    )


def _family_of(files):
    return {".sup": "pgs", ".idx": "vobsub", ".mks": "dvbsub"}[
        os.path.splitext(files[0])[1]
    ]


def _source_score(track):
    """The score of the track's own action 7 row, else the media type's maximum."""
    from subtitles.indexer.utils import embedded_history_language

    if track.media_type == "source":
        from media_sources import repository
        from media_sources.db import handle

        kind = (
            track.source_context.kind if track.source_context is not None else "movie"
        )
        row_language = (
            track.language
            + (":hi" if track.hi else "")
            + (":forced" if track.forced else "")
        )
        score = (
            handle()
            .execute(
                select(repository.History.c.score)
                .where(
                    repository.History.c.item_id == track.local_id,
                    repository.History.c.language
                    == embedded_history_language(row_language),
                    repository.History.c.action == 7,
                )
                .order_by(
                    repository.History.c.timestamp.desc(),
                    repository.History.c.id.desc(),
                )
            )
            .scalar()
        )
        return score or MAX_SCORES["episode" if kind == "episode" else "movie"]
    if track.media_type == "sports":
        table, where = (
            TableHistorySports,
            [TableHistorySports.event_id == track.local_id],
        )
    elif track.media_type == "episode":
        table, where = TableHistory, [TableHistory.sonarrEpisodeId == track.media_id]
    else:
        table, where = TableHistoryMovie, [TableHistoryMovie.radarrId == track.media_id]
    # The track's own row, recorded under the code embedded_history_language() gives it.
    row_language = embedded_history_language(
        track.language
        + (":hi" if track.hi else "")
        + (":forced" if track.forced else "")
    )
    score = database.execute(
        scoped(
            select(table.score)
            .where(*where, table.language == row_language, table.action == 7)
            .order_by(table.timestamp.desc()),
            table.arr_instance_id,
            track.arr_instance_id,
        )
    ).scalar()
    return score or MAX_SCORES["episode" if track.media_type == "episode" else "movie"]


def log_extracted(
    track,
    subtitle_path,
    *,
    provider=PROVIDER,
    description=None,
    sports_context=None,
    score=None,
):
    """Record history action 8 for a file written from ``track``.

    ``score`` defaults to the track's own embedded score. The row is also
    the file's extraction lineage, which keeps the upgrade job off it.
    """
    score = _source_score(track) if score is None else score
    description = (
        description or f"{track.label} subtitles extracted from the video file."
    )
    kind = "sports" if track.media_type == "sports" else track.media_type
    reverse = path_mappings.path_replace_reverse_instance
    if track.media_type == "source":
        from media_sources.db import source_transaction
        from media_sources.history import history_log_source
        from subtitles.processing import ProcessSubtitlesResult

        result = ProcessSubtitlesResult(
            message=description,
            reversed_path=track.db_path,
            downloaded_language_code2=track.language,
            downloaded_provider=provider,
            score=score,
            forced=track.forced,
            subtitle_id=None,
            reversed_subtitles_path=subtitle_path,
            hearing_impaired=track.hi,
        )
        with source_transaction() as connection:
            history_log_source(
                EXTRACTED,
                track.source_context,
                result,
                fake_provider=provider,
                fake_score=score,
                target=connection,
            )
        return
    if track.media_type == "sports":
        from sportarr.subtitles import sports_history

        result = SimpleNamespace(
            message=description,
            path=sports_context.original_path,
            language_code=track.language_code,
            provider=provider,
            score=score,
            subs_id=None,
            subs_path=reverse(subtitle_path, track.arr_instance_id, kind),
            matched=[],
            not_matched=[],
        )
        sports_history(database, sports_context, result, action=EXTRACTED)
        database.commit()
        return
    from subtitles.processing import ProcessSubtitlesResult

    result = ProcessSubtitlesResult(
        message=description,
        reversed_path=track.db_path,
        downloaded_language_code2=track.language,
        downloaded_provider=provider,
        score=score,
        forced=track.forced,
        subtitle_id=None,
        reversed_subtitles_path=reverse(subtitle_path, track.arr_instance_id, kind),
        hearing_impaired=track.hi,
    )
    if track.media_type == "episode":
        from sonarr.history import history_log

        history_log(
            EXTRACTED,
            track.series_id,
            track.media_id,
            result,
            fake_provider=provider,
            fake_score=score,
            arr_instance_id=track.arr_instance_id,
        )
    else:
        from radarr.history import history_log_movie

        history_log_movie(
            EXTRACTED,
            track.media_id,
            result,
            fake_provider=provider,
            fake_score=score,
            arr_instance_id=track.arr_instance_id,
        )


def reindex(track):
    """Index the media again and push the events the other writes push."""
    if track.media_type == "source":
        from media_sources.indexer import index_and_notify_item

        index_and_notify_item(track.source_context)
        return
    if track.media_type == "sports":
        from subtitles.indexer.sports import store_subtitles_sports

        # Sports subtitle writes ask Sportarr for no rescan: the file
        # publication already reached the media servers.
        try:
            store_subtitles_sports(track.local_id, track.arr_instance_id)
        except Exception:
            # The file is written and published; the next index lists it.
            logger.exception(
                "BAZARR could not index sports event %s after extracting a track",
                track.local_id,
            )
        event_stream(type="sports", action="update", payload=track.local_id)
    elif track.media_type == "episode":
        from subtitles.indexer.series import store_subtitles

        # The video did not change, so its cached probe still holds.
        store_subtitles(
            track.db_path, track.video_path, arr_instance_id=track.arr_instance_id
        )
        event_stream(type="series", payload=track.series_id)
        event_stream(type="episode", payload=track.local_id)
    else:
        from subtitles.indexer.movies import store_subtitles_movie

        store_subtitles_movie(
            track.db_path, track.video_path, arr_instance_id=track.arr_instance_id
        )
        event_stream(type="movie", payload=track.local_id)


def publish_new_subtitle(
    track,
    outputs,
    *,
    provider=PROVIDER,
    description=None,
    publication_guard=None,
    sports_context=None,
):
    """Write ``outputs`` ([(path, bytes or source file)]) for ``track``, log action 8, index again.

    Raises SubtitleFileExists when a file of that name is already there, or,
    in single-language mode, a language-less subtitle of the video.
    """
    destinations = [path for path, _data in outputs]
    extensions = [os.path.splitext(path)[1] for path in destinations]
    paths = write_new_subtitle(
        track.video_path,
        outputs,
        track.media_type,
        track.arr_instance_id,
        operation="extract",
        publication_guard=publication_guard,
        also_check=twins(track.video_path, destinations),
        also_refuse=lambda: single_language_taken(track.video_path, extensions),
        source=track.source_context,
    )
    log_extracted(
        track,
        paths[0],
        provider=provider,
        description=description,
        sports_context=sports_context,
    )
    reindex(track)
    return paths


def materialise_embedded_track(
    media_type,
    media_id,
    arr_instance_id,
    language,
    hi=False,
    forced=False,
    codec=None,
    *,
    text_only=False,
    cancel=None,
    stream_index=None,
):
    """Extract one embedded track to a new subtitle file next to its video.

    Returns the written paths (the .idx first for VobSub). Raises
    ExtractionError or SubtitleFileExists, having written nothing.
    """
    track = resolve_track(media_type, media_id, arr_instance_id, language, hi, forced)
    return materialise_track(
        track, codec, text_only=text_only, cancel=cancel, stream_index=stream_index
    )


@contextmanager
def publication_scope(track, cancel=None):
    """``(track, publication_guard, sports_context)`` to write a new file for ``track`` under.

    Sports writes inside the owned boundary that pins the recording, so work
    that started before a resync replaced it cannot publish; the track's video
    path becomes the one that operation resolved. The other media types need
    neither and get None for both.
    """
    if track.media_type == "source":
        from media_sources.indexer import SourcePublicationOwnerIndex
        from media_sources.manual import manual_source_publication
        from subtitles.tools.subsync_engines import SubtitleDestinationChanged

        ownership_index = SourcePublicationOwnerIndex()

        @contextmanager
        def guard(output_path):
            try:
                with manual_source_publication(
                    track.source_context,
                    output_path,
                    ownership_index,
                    reject_native_owner=True,
                ):
                    yield
            except SubtitleDestinationChanged as error:
                raise _extraction_error(str(error), 409) from error

        yield track, guard, None
        return
    if track.media_type != "sports":
        yield track, None, None
        return
    from sportarr.subtitles import sports_manual_operation

    with sports_manual_operation(track.local_id, track.arr_instance_id, cancel) as (
        context,
        _validate,
        guard,
        video_path,
    ):
        yield replace(track, video_path=video_path), guard, context


def materialise_track(
    track, codec=None, *, text_only=False, cancel=None, stream_index=None
):
    """materialise_embedded_track for a track already resolved."""
    with publication_scope(track, cancel) as (scoped_track, guard, sports_context):
        return _materialise(
            scoped_track,
            codec,
            guard,
            sports_context,
            text_only,
            stream_index=stream_index,
        )


def _materialise(track, codec, guard, sports_context, text_only, *, stream_index=None):
    from subtitles.tools.translate.batch import extracted_subtitles_dir

    os.makedirs(extracted_subtitles_dir(), exist_ok=True)
    work_dir = tempfile.mkdtemp(prefix=".bitmap-", dir=extracted_subtitles_dir())
    try:
        extensions, files = _extract_files(
            track, codec, work_dir, text_only, stream_index=stream_index
        )
        destinations = output_paths(
            track.video_path,
            track.language,
            track.hi,
            track.forced,
            extensions,
            create=True,
        )
        return publish_new_subtitle(
            track,
            list(zip(destinations, files)),
            publication_guard=guard,
            sports_context=sports_context,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def extract_embedded_track(
    media_type,
    media_id,
    arr_instance_id,
    language,
    hi=False,
    forced=False,
    codec=None,
    label=None,
    job_id=None,
    stream_index=None,
):
    """Extract to file, as a queued job. Returns the job id when it queues one."""
    if not job_id:
        # No local may be assigned before this call: the queue re-invokes the
        # function with the frame's locals.
        return jobs_queue.add_job_from_function(
            f"Extract to file: {label or language.upper()}",
            is_progress=False,
            return_existing=True,
        )
    try:
        written = materialise_embedded_track(
            media_type,
            media_id,
            arr_instance_id,
            language,
            hi,
            forced,
            codec,
            stream_index=stream_index,
        )
    except (ExtractionError, SubtitleFileExists) as error:
        raise JobFailed(str(error)) from error
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Extracted {os.path.basename(written[0])}"
    )
    return written


def embedded_tool_allowed(action):
    """Whether ``action`` is a tool that can run on an embedded track once extracted."""
    if action == "sync":
        return True
    from subzero.modification import registry

    return (action or "").split("(", 1)[0] in registry.mods


def tool_name(action):
    from subtitles.tools.mods import MOD_LABELS

    if action == "sync":
        return "Sync"
    base = action.split("(", 1)[0]
    return MOD_LABELS.get(base) or {
        "shift_offset": "Adjust Times",
        "change_FPS": "Change Frame Rate",
        "two_point_fit": "Two-Point Fit",
        "color": "Add Color",
    }.get(base, base)


def tool_output_paths(track, action):
    """Where a tool leaves its result when that is not the file extraction wrote.

    Remove HI saves under the language's plain name, with no HI or forced tag
    (and no language at all in single-language mode), and drops the file it
    read, as it does for any subtitle. That name has to be free as well, or
    the tool would replace a file the user never picked.
    """
    from subtitles.tools.mods import has_remove_hi

    if not has_remove_hi([action]):
        return []
    language = (
        None
        if settings.general.single_language
        else _subtitle_language(track.language, False, False)
    )
    folder = get_target_folder(track.video_path, create=False) or os.path.dirname(
        track.video_path
    )
    name = os.path.basename(
        get_subtitle_path(
            track.video_path,
            language=language,
            extension=".srt",
            m49_language_tag=bool(
                getattr(settings.general, "use_m49_language_tag", False)
            ),
        )
    )
    return [os.path.join(folder, name)]


def run_tool_on_embedded_track(
    action,
    media_type,
    media_id,
    arr_instance_id,
    language,
    hi=False,
    forced=False,
    options=None,
    label=None,
    job_id=None,
    codec=None,
    stream_index=None,
):
    """Extract a text track to a file, then run the tool the user picked on that file.

    One job, named after the tool; extraction is its first step. The tool
    works on the new file next to the video, never on the extraction cache.
    ``codec`` is the text codec the row showed, which picks between text
    tracks of one language key.
    """
    if not job_id:
        return jobs_queue.add_job_from_function(
            f"{tool_name(action)}: {label or language.upper()}",
            is_progress=True,
            return_existing=True,
        )
    jobs_queue.update_job_progress(
        job_id=job_id, progress_message="Extracting the embedded subtitle track"
    )
    try:
        track = resolve_track(
            media_type, media_id, arr_instance_id, language, hi, forced
        )
        subtitle_path = materialise_track(
            track, codec, text_only=True, stream_index=stream_index
        )[0]
    except (ExtractionError, SubtitleFileExists) as error:
        raise JobFailed(str(error)) from error
    # The request checked this name; a file may have appeared since. The mod
    # checks it again under its own lock and never replaces it.
    replaced = existing_output(
        track.video_path,
        [path for path in tool_output_paths(track, action) if path != subtitle_path],
    )
    if replaced:
        raise JobFailed(_taken_by_another_file(replaced, subtitle_path))
    if action == "sync":
        # A skip answers falsy like a failure; only the batch tells them apart.
        return bool(_sync(track, subtitle_path, options or {}, job_id))
    from subtitles.tools.mods import apply_subtitle_mods

    source_tool = None
    if track.media_type == "source":
        from media_sources import repository
        from media_sources.subtitle_tools import SourceSubtitleTool, indexed_sidecar

        item = repository.get_item(track.local_id)
        sidecar = indexed_sidecar(track.source_context, item, path=subtitle_path)
        source_tool = SourceSubtitleTool.capture(track.source_context, sidecar)
    try:
        output_path = apply_subtitle_mods(
            language=track.language,
            subtitle_path=subtitle_path,
            mods=[action],
            video_path=track.video_path,
            media_type=track.media_type,
            media_id=track.local_id
            if track.media_type in ("sports", "source")
            else track.media_id,
            job_id=job_id,
            arr_instance_id=track.arr_instance_id,
            never_replace=True,
            source_tool=source_tool,
        )
    except JobFailed as failure:
        if isinstance(failure.__cause__, SubtitleFileExists):
            raise JobFailed(
                _taken_by_another_file(failure.__cause__.path, subtitle_path)
            ) from failure.__cause__
        raise
    # A tool that saves under another name (Remove HI) carried the
    # extraction's lineage to it inside the mod, under its locks.
    return output_path


# The history actions that put a file at a path, or remove it; an extraction
# is the file's lineage while it is the newest of them (subtitles.upgrade).
_FILE_WRITING_ACTIONS = (0, 1, 2, 3, 4, 6, EXTRACTED)
_HISTORY_TABLES = {
    "movie": TableHistoryMovie,
    "episode": TableHistory,
    "sports": TableHistorySports,
}


def carry_extraction_lineage(
    media_type, arr_instance_id, video_path, from_path, to_path, tool_label
):
    """Move the extraction row of ``from_path`` to ``to_path`` when the file there was extracted.

    For a tool that saved its result under another name and dropped the file
    it read. Only when the newest row that put a file at ``from_path`` is an
    extraction: its path and language (the plain one, as the tool's name
    has no HI or forced tag) move to the result, and its time becomes now, so
    it is the newest row at the new name too, over any download recorded
    there before. The one extraction keeps one row. Idempotent: once moved,
    no row names ``from_path``. Returns whether a row moved.
    """
    # The bulk mods name movies "movies".
    media_type = {"movies": "movie", "series": "episode"}.get(media_type, media_type)
    if media_type == "source":
        from media_sources import repository
        from media_sources.db import source_transaction

        history = repository.History
        with source_transaction() as connection:
            row = connection.execute(
                select(
                    history.c.id,
                    history.c.action,
                    history.c.language,
                    history.c.description,
                )
                .where(
                    history.c.video_path == video_path,
                    history.c.subtitles_path == from_path,
                    history.c.action.in_(_FILE_WRITING_ACTIONS),
                )
                .order_by(history.c.timestamp.desc(), history.c.id.desc())
                .limit(1)
            ).first()
            if row is None or row.action != EXTRACTED:
                return False
            connection.execute(
                update(history)
                .where(history.c.id == row.id)
                .values(
                    subtitles_path=to_path,
                    language=(row.language or "").split(":")[0],
                    timestamp=datetime.now(),
                    description=f"{(row.description or '').rstrip('.')}, then {tool_label}.",
                )
            )
        return True
    table = _HISTORY_TABLES.get(media_type)
    if table is None:
        return False
    reverse = path_mappings.path_replace_reverse_instance
    db_video, db_from, db_to = (
        reverse(path, arr_instance_id, media_type)
        for path in (video_path, from_path, to_path)
    )
    row = database.execute(
        scoped(
            select(table.id, table.action, table.language, table.description)
            .where(
                table.video_path == db_video,
                table.subtitles_path == db_from,
                table.action.in_(_FILE_WRITING_ACTIONS),
            )
            .order_by(table.timestamp.desc(), table.id.desc())
            .limit(1),
            table.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    if row is None or row.action != EXTRACTED:
        return False
    database.execute(
        update(table)
        .where(table.id == row.id)
        .values(
            subtitles_path=db_to,
            language=(row.language or "").split(":")[0],
            timestamp=datetime.now(),
            description=f"{(row.description or '').rstrip('.')}, then {tool_label}.",
        )
    )
    database.commit()
    return True


def _taken_by_another_file(taken, subtitle_path):
    return (
        f"A subtitle file named {os.path.basename(taken)} already exists. Use the tool on that file's "
        f"row instead. {os.path.basename(subtitle_path)} was extracted and kept."
    )


def _sync(track, subtitle_path, options, job_id):
    from subtitles.sync import sync_subtitles

    arguments = dict(
        srt_path=subtitle_path,
        srt_lang=track.language,
        hi=track.hi,
        forced=track.forced,
        percent_score=0,
        job_id=job_id,
        force_sync=True,
        arr_instance_id=track.arr_instance_id,
        max_offset_seconds=options.get("max_offset_seconds"),
        no_fix_framerate=bool(options.get("no_fix_framerate")),
        gss=bool(options.get("gss")),
        output_mode=options.get("output_mode"),
        enabled_engines=options.get("enabled_engines"),
    )
    if track.media_type == "source":
        from media_sources import repository
        from media_sources.subtitle_tools import SourceSubtitleTool, indexed_sidecar

        item = repository.get_item(track.local_id)
        sidecar = indexed_sidecar(track.source_context, item, path=subtitle_path)
        source_tool, reference = SourceSubtitleTool.capture_sync(
            track.source_context, item, sidecar, options.get("reference")
        )
        return sync_subtitles(
            video_path=track.video_path,
            reference=reference,
            return_job_id=False,
            source=track.source_context,
            source_tool=source_tool,
            **arguments,
        )
    if track.media_type == "sports":
        from sportarr.subtitles import sports_manual_operation

        with sports_manual_operation(track.local_id, track.arr_instance_id) as (
            context,
            validate,
            guard,
            video_path,
        ):
            return sync_subtitles(
                video_path=video_path,
                reference=options.get("reference") or video_path,
                context=context,
                validate=validate,
                publication_guard=guard,
                **arguments,
            )
    from api.subtitles.subtitles import postprocess_subtitles

    episode = track.media_type == "episode"
    metadata = SimpleNamespace(sonarrSeriesId=track.series_id)
    return sync_subtitles(
        video_path=track.video_path,
        reference=options.get("reference") or track.video_path,
        sonarr_series_id=track.series_id if episode else None,
        sonarr_episode_id=track.media_id if episode else None,
        radarr_id=None if episode else track.media_id,
        callback=lambda: postprocess_subtitles(
            subtitle_path,
            track.video_path,
            track.media_type,
            metadata,
            track.media_id,
            arr_instance_id=track.arr_instance_id,
        ),
        **arguments,
    )
