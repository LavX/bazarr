# coding=utf-8

import os
import sys
import logging
from contextlib import nullcontext

from subliminal_patch.subtitle import Subtitle
from subliminal_patch.core import get_subtitle_path
from subzero.language import Language

from app.config import settings, get_array_from
from app.jobs_queue import jobs_queue
from languages.custom_lang import CustomLanguage
from languages.get_languages import alpha3_from_alpha2
from subtitles.indexer.utils import get_subtitle_destination_path
from utilities.helper import get_target_folder
from utilities.security_guards import subtitle_path_within_area
from media_servers.events import publication_callback
from subtitles.tools.subsync_engines import (
    _report_subtitle_publication,
    apply_mode_best_effort,
    subtitle_mutation,
    subtitle_write_locks,
)


def has_remove_hi(mods):
    """Whether the Remove HI mod is present, tolerating its parameterized form
    (e.g. remove_HI(keep_lyrics=1)). See https://github.com/LavX/bazarr/issues/225
    """
    return any(m == "remove_HI" or m.startswith("remove_HI(") for m in (mods or []))


def with_keep_lyrics(mods, arr_instance_id=None):
    """Rewrite the Remove HI mod to preserve song lyrics when the setting is on.

    The preference is encoded as a subzero mod parameter so it travels through
    the (settings-agnostic) subtitle modification pipeline.
    See https://github.com/LavX/bazarr/issues/225

    When ``arr_instance_id`` is given the preserve-lyrics preference resolves
    against that instance's per-instance override, falling back to the global
    setting (#227). A None instance keeps the legacy global-only behaviour.
    """
    from arr_instances.resolution import resolve_subtitle_setting

    keep_lyrics = resolve_subtitle_setting(
        arr_instance_id,
        "general.subzero_mods_keep_lyrics",
        settings.general.subzero_mods_keep_lyrics,
    )
    if not mods or not keep_lyrics:
        return mods
    return ["remove_HI(keep_lyrics=1)" if m == "remove_HI" else m for m in mods]


def get_subzero_mods(arr_instance_id=None):
    """Configured subzero mods with the preserve-song-lyrics preference applied.

    With ``arr_instance_id`` the configured mods + keep-lyrics preference resolve
    against that instance's overrides (#227). The per-instance value is stored as
    a list; the global value is a comma-separated string, so both shapes are
    normalised here. A None instance preserves the legacy global behaviour.
    """
    from arr_instances.resolution import resolve_subtitle_setting

    configured = resolve_subtitle_setting(
        arr_instance_id, "general.subzero_mods", settings.general.subzero_mods
    )
    mods = configured if isinstance(configured, list) else get_array_from(configured)
    return with_keep_lyrics(mods, arr_instance_id)


MOD_LABELS = {
    "remove_HI": "Remove HI Tags",
    "remove_tags": "Remove Style Tags",
    "OCR_fixes": "OCR Fixes",
    "common": "Common Fixes",
    "fix_uppercase": "Fix Uppercase",
    "reverse_rtl": "Reverse RTL",
    "add_color": "Add Color",
    "change_frame_rate": "Change Frame Rate",
    "adjust_time": "Adjust Times",
    "emoji": "Remove Emoji",
}


def apply_subtitle_mods(
    language,
    subtitle_path,
    mods,
    video_path,
    media_type=None,
    media_id=None,
    job_id=None,
    arr_instance_id=None,
    never_replace=False,
    require_within_area=False,
    source_tool=None,
):
    """Job-aware wrapper for subtitles_apply_mods.

    ``require_within_area`` is set when the path came from the request. The route
    checks it when it queues the job, and the job checks it again when it runs: the
    path can be a symlink the file system has redirected since, or the media's
    folder or the custom subtitle folder can have changed while the job waited.

    ``never_replace`` makes a mod that saves under another name (Remove HI)
    refuse a file already at that name instead of replacing it.

    When called without a job_id, queues the work as a backend job and returns
    its id immediately. When called with a job_id (by the job queue consumer),
    does the actual work and handles post-processing (store_subtitles,
    event_stream, chmod). A mod that could not be applied raises with the
    reason, which is what marks the job failed.
    """
    if not job_id:
        # No local variables can be assigned before add_job_from_function because
        # it introspects the frame and re-passes all locals as kwargs on re-invocation.
        return jobs_queue.add_job_from_function(
            (lambda m, p: f"{MOD_LABELS.get(m, m)}: {os.path.basename(p)}")(
                mods[0] if mods else "mods", subtitle_path
            ),
            is_progress=False,
            return_existing=media_type in ("episode", "source"),
        )

    from app.job_errors import reason_of
    from app.jobs_queue import JobFailed

    mod_label = MOD_LABELS.get(mods[0], mods[0]) if mods else "Apply Mods"
    filename = os.path.basename(subtitle_path)

    if (
        require_within_area
        and source_tool is None
        and not subtitle_path_within_area(
            subtitle_path,
            video_path,
            subfolder_mode=settings.general.subfolder,
            custom_subfolder=settings.general.subfolder_custom,
        )
    ):
        logging.warning(
            "BAZARR %s refused: reason=outside_media_library file=%s",
            mod_label,
            filename,
        )
        jobs_queue.update_job_name(
            job_id=job_id, new_job_name=f"Failed {mod_label}: {filename}"
        )
        raise JobFailed(
            f"{mod_label} was not applied to {filename}: the subtitle is no longer inside the media "
            f"library.",
            reason="outside_media_library",
            retryable=False,
        )

    try:
        if source_tool is not None:
            source_tool.validate()
        output_path = subtitles_apply_mods(
            language=language,
            subtitle_path=subtitle_path,
            mods=mods,
            video_path=video_path,
            arr_instance_id=arr_instance_id,
            media_type=media_type,
            never_replace=never_replace,
            **({"source_tool": source_tool} if source_tool is not None else {}),
            **({"sports_event_id": media_id} if media_type == "sports" else {}),
        )
    except Exception as error:
        jobs_queue.update_job_name(
            job_id=job_id,
            new_job_name=f"Failed {mod_label}: {filename}",
        )
        raise JobFailed(
            f"{mod_label} failed on {filename}: {reason_of(error)}"
        ) from error

    if not output_path:
        # subtitles_apply_mods answers None for a file it cannot parse and for a
        # mod that produced nothing to write. Nothing changed on disk, and the
        # request that queued this used to answer 409 for it.
        jobs_queue.update_job_name(
            job_id=job_id,
            new_job_name=f"Failed {mod_label}: {filename}",
        )
        raise JobFailed(
            f"{mod_label} failed on {filename}: the subtitle file could not be read "
            f"or the mod produced no content"
        )

    if source_tool is not None:
        from api.subtitles.subtitles import postprocess_subtitles
        from media_sources.subtitle_tools import log_source_edit

        source = source_tool.source
        code = source_tool.sidecar.language
        if output_path != subtitle_path and has_remove_hi(mods):
            code = ":".join(part for part in code.split(":") if part.lower() != "hi")
        log_source_edit(source, output_path, code, f"{mod_label} applied.")
        postprocess_subtitles(
            output_path, video_path, "source", None, source.item_id, source=source
        )
        jobs_queue.update_job_name(
            job_id=job_id, new_job_name=f"{mod_label}: {filename}"
        )
        return output_path

    # apply chmod if required. Remove HI can rename the file, so the one to
    # chmod is the output, not the path the request named.
    chmod = (
        int(settings.general.chmod, 8)
        if not sys.platform.startswith("win") and settings.general.chmod_enabled
        else None
    )
    if chmod and os.path.exists(output_path):
        apply_mode_best_effort(output_path, chmod)

    # re-index subtitles so Bazarr's DB picks up the changes
    from subtitles.indexer.series import store_subtitles
    from subtitles.indexer.movies import store_subtitles_movie
    from app.event_handler import event_stream
    from utilities.path_mappings import path_mappings

    if media_type == "episode":
        store_subtitles(
            path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "episode"
            ),
            video_path,
            arr_instance_id=arr_instance_id,
        )
    elif media_type == "movie":
        store_subtitles_movie(
            path_mappings.path_replace_reverse_instance(
                video_path, arr_instance_id, "movie"
            ),
            video_path,
            arr_instance_id=arr_instance_id,
        )

    if media_id and media_type:
        if media_type == "episode":
            from app.database import TableEpisodes, database, select
            from arr_instances.resolution import scoped

            # Scope the lookup to the owning instance (#156): media_id is the
            # upstream sonarrEpisodeId, not unique across instances. Emit the
            # LOCAL episode id so the frontend invalidates the right cached row.
            metadata = database.execute(
                scoped(
                    select(TableEpisodes.id, TableEpisodes.sonarrSeriesId).where(
                        TableEpisodes.sonarrEpisodeId == media_id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            if metadata:
                event_stream(type="series", payload=metadata.sonarrSeriesId)
            event_stream(type="episode", payload=metadata.id if metadata else media_id)
        elif media_type == "sports":
            # Reindexed by its own indexer, which takes the event id rather
            # than a pair of paths, and announced as a sports event. Falling
            # through to the movie branch announced an event id as a movie id.
            #
            # Best effort, unlike the sibling indexers above: those swallow
            # their own indexing failures, while the sports one raises a bare
            # OSError on a probe failure or its analysis timeout. The mod is already applied to the file by
            # here, so letting that through would fail the job for work that
            # succeeded and skip the event below, leaving the UI on the old state.
            from subtitles.indexer.sports import store_subtitles_sports

            try:
                store_subtitles_sports(media_id, arr_instance_id)
            except Exception:
                logging.exception(
                    "BAZARR could not reindex sports event %s after applying mods",
                    media_id,
                )
            event_stream(type="sports", action="update", payload=media_id)
        else:
            event_stream(type="movie", payload=media_id)

    jobs_queue.update_job_name(
        job_id=job_id,
        new_job_name=f"{mod_label}: {filename}",
    )
    return output_path


def _carry_extraction_lineage(
    video_path, subtitle_path, modded_subtitles_path, media_type, arr_instance_id, mods
):
    """Move a renamed file's extraction lineage to its new name, best effort.

    Remove HI saves under the language's plain name and drops the file it
    read. When that file was extracted from an embedded track, its lineage
    has to follow, from every route into the mods (the embedded row, the
    file's own row, a bulk action), or an older download of the plain
    language whose file is gone adopts the result and the upgrade replaces
    it. Tried once more after a rollback; a second failure is logged and
    the mod, whose work is done, still succeeds.
    """
    if not media_type:
        return
    from app.database import database
    from subtitles.tools.embedded_extract import carry_extraction_lineage

    label = MOD_LABELS.get(mods[0].split("(", 1)[0], mods[0]) if mods else "Apply Mods"
    for attempt in (1, 2):
        try:
            carry_extraction_lineage(
                media_type,
                arr_instance_id,
                video_path,
                subtitle_path,
                modded_subtitles_path,
                label,
            )
            return
        except Exception:
            logging.exception(
                "BAZARR could not move the extraction history of %s to %s (attempt %s)",
                subtitle_path,
                modded_subtitles_path,
                attempt,
            )
            try:
                database.rollback()
            except Exception:
                logging.debug("BAZARR could not roll back the session", exc_info=True)


def subtitles_apply_mods(
    language,
    subtitle_path,
    mods,
    video_path,
    arr_instance_id=None,
    media_type=None,
    *,
    sports_event_id=None,
    cancel=None,
    never_replace=False,
    source_tool=None,
):
    destination = os.path.join(
        get_target_folder(video_path, create=False) or os.path.dirname(video_path),
        ".destination",
    )
    with subtitle_write_locks(video_path, subtitle_path, destination, cancel=cancel):
        publication_guard = None
        if source_tool is not None:
            publication_guard = source_tool.publication
        elif media_type == "sports":
            from sportarr.subtitles import sports_modification_guard

            publication_guard = sports_modification_guard(
                sports_event_id, arr_instance_id, video_path, subtitle_path, cancel
            )
        return _apply_mods_locked(
            language,
            subtitle_path,
            mods,
            video_path,
            arr_instance_id,
            media_type,
            publication_guard=publication_guard,
            never_replace=never_replace,
            source_tool=source_tool,
        )


def _apply_mods_locked(
    language,
    subtitle_path,
    mods,
    video_path,
    arr_instance_id,
    media_type=None,
    *,
    publication_guard=None,
    never_replace=False,
    source_tool=None,
):
    # The mod list is user-chosen here, so only the keep-lyrics preference is
    # instance-relevant: resolve it against the media's owning instance (#227).
    # A None owner keeps the legacy global-only behaviour (single-instance).
    mods = with_keep_lyrics(mods, arr_instance_id)
    language = alpha3_from_alpha2(language)
    custom = CustomLanguage.from_value(language, "alpha3")
    if custom is None:
        lang_obj = Language(language)
    else:
        lang_obj = custom.subzero_language()
    if (
        source_tool is not None
        and "forced" in source_tool.sidecar.language.split(":")[1:]
    ):
        lang_obj = Language.rebuild(lang_obj, forced=True)
    single = settings.general.single_language

    sub = Subtitle(lang_obj, mods=mods, original_format=True)
    if source_tool is not None:
        sub.content = source_tool.sidecar.read()
    else:
        with open(subtitle_path, "rb") as f:
            sub.content = f.read()

    if not sub.is_valid():
        logging.exception(f"BAZARR Invalid subtitle file: {subtitle_path}")  # noqa: G004
        return

    content = sub.get_modified_content(format=sub.format)
    if content:
        if (
            hasattr(sub, "mods")
            and isinstance(sub.mods, list)
            and has_remove_hi(sub.mods)
        ):
            # get the modded subtitles path if the subtitles are alongside the video
            modded_subtitles_path_if_alongside_video = get_subtitle_path(
                video_path,
                language=None if single else sub.language,
                forced_tag=sub.language.forced,
                hi_tag=False,
                tags=[],
                extension=f".{sub.format}",
                m49_language_tag=bool(
                    getattr(settings.general, "use_m49_language_tag", False)
                ),
            )

            # get the real modded subtitles path taking into account if the user set up Bazarr to store external
            # subtitles in a custom folder or relative folder
            modded_subtitles_path = get_subtitle_destination_path(
                file=video_path,
                subtitle=os.path.basename(modded_subtitles_path_if_alongside_video),
            )
        else:
            modded_subtitles_path = subtitle_path
            modded_subtitles_path_if_alongside_video = subtitle_path
        renamed = modded_subtitles_path != subtitle_path

        mutation_kwargs = {}
        if source_tool is not None:
            from media_sources.indexer import SourcePublicationOwnerIndex

            mutation_kwargs["ownership_index"] = SourcePublicationOwnerIndex()

        with (
            publication_guard(modded_subtitles_path)
            if publication_guard
            else nullcontext(),
            subtitle_mutation(
                video_path, subtitle_path, modded_subtitles_path, **mutation_kwargs
            ),
        ):
            if never_replace and renamed:
                # Checked under the directory locks, so none of Bazarr+'s own
                # writers can slip in, and the shared no-replace writer refuses
                # a file another program creates meanwhile. It writes through a
                # temporary name, so a failed write leaves no partial file. The
                # source is only removed once the result is in place, and if
                # removing it fails the result written here is taken back, so
                # a retry finds the name free and the source untouched.
                from subtitles.new_subtitle import (
                    SubtitleFileExists,
                    discard_if_owned,
                    write_bytes_atomically,
                )

                for taken in {
                    modded_subtitles_path,
                    modded_subtitles_path_if_alongside_video,
                } - {subtitle_path}:
                    if os.path.exists(taken):
                        raise SubtitleFileExists(taken)
                # The identity comes from the file the writer wrote, not from
                # the name afterwards, which another program may already have
                # replaced.
                published = write_bytes_atomically(
                    modded_subtitles_path, content, replace=False
                )
                try:
                    os.remove(subtitle_path)
                except FileNotFoundError:
                    # Gone already: removing it is what this step was for.
                    pass
                except BaseException:
                    # Only the file this call published is taken back.
                    discard_if_owned(modded_subtitles_path, published)
                    raise
            elif source_tool is not None:
                from subtitles.new_subtitle import write_bytes_atomically

                write_bytes_atomically(modded_subtitles_path, content)
            else:
                if os.path.exists(subtitle_path):
                    os.remove(subtitle_path)

                if os.path.exists(modded_subtitles_path):
                    os.remove(modded_subtitles_path)

                with open(modded_subtitles_path, "wb") as f:
                    f.write(content)

            # The mod rewrote the subtitle, and Remove HI can rename it on the
            # way. Publish the file this leaves behind, here rather than at each
            # caller, so every route into the mods (the subtitle toolbar, a bulk
            # action, the job queue) reaches the same destinations. Through the
            # same guarded reporter every other publication inside a mutation
            # uses: the file is already written, so nothing raised here may
            # take the mod down with it.
            if media_type:
                _report_subtitle_publication(
                    publication_callback(
                        media_type,
                        video_path,
                        "edit",
                        arr_instance_id,
                        **(
                            {"source": source_tool.source}
                            if source_tool is not None
                            else {}
                        ),
                    ),
                    modded_subtitles_path,
                )
            else:
                logging.debug(
                    "BAZARR mod on %s published nothing: no media type was given",
                    video_path,
                )
        if renamed and source_tool is None:
            # Still under the directory locks subtitles_apply_mods holds, and
            # before the caller indexes the new name; after the sports
            # publication guard, which holds a database transaction of its own.
            _carry_extraction_lineage(
                video_path,
                subtitle_path,
                modded_subtitles_path,
                media_type,
                arr_instance_id,
                mods,
            )
        return modded_subtitles_path
