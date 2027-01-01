# coding=utf-8
# fmt: off

import os
import sys
import logging
from functools import partial
from media_servers.events import publication_callback, observe_subtitle_change

from subzero.language import Language
from subliminal_patch.core import save_subtitles
from subliminal_patch.subtitle import Subtitle
from pysubs2.formats import get_format_identifier

from languages.get_languages import language_from_alpha3, alpha2_from_alpha3, alpha3_from_alpha2
from app.config import settings
from utilities.helper import get_target_folder, force_unicode
from utilities.post_processing import pp_replace, set_chmod
from utilities.path_mappings import path_mappings
from radarr.history import history_log_movie
from radarr.notify import notify_radarr
from sonarr.history import history_log
from arr_instances.resolution import scoped, client_for_instance
from sonarr.notify import notify_sonarr
from languages.custom_lang import CustomLanguage
from app.database import (TableEpisodes, TableMovies, TableShows,
                         get_profiles_list, get_audio_profile_languages,
                          database, select)
from app.jobs_queue import jobs_queue, JobFailed
from app.event_handler import event_stream
from app.notifier import send_notifications
from app.notifier import send_notifications_movie
from subtitles.indexer.utils import normalize_subtitle_language_variant
from subtitles.processing import ProcessSubtitlesResult
from subtitles.tools.subsync_engines import (SubtitlePublication, write_subtitle_file,
                                            regular_subtitle_version, subtitle_source_version, subtitle_write_locks)

from .sync import sync_subtitles, _index_keep_all_outputs
from .post_processing import postprocessing
from .utils import upload_fake_score
from plex.operations import plex_set_movie_added_date_now, plex_set_episode_added_date_now


def _upload_fake_score(media_type):
    return upload_fake_score(media_type, getattr(settings.general, 'local_subtitle_score', 0))


def _refresh_uploaded_subtitles(video_path, subtitle_path, sonarr_series_id=None, sonarr_episode_id=None,
                                radarr_id=None, arr_instance_id=None):
    _index_keep_all_outputs(video_path, sonarr_series_id=sonarr_series_id,
                            sonarr_episode_id=sonarr_episode_id, radarr_id=radarr_id,
                            arr_instance_id=arr_instance_id)


def _record_single_language_upload(source, path, code, version):
    from media_sources.indexer import remember_single_language_upload

    entry = [code, path, version[2], version]
    try:
        remember_single_language_upload(source, entry)
    except Exception:
        # Publication already happened. Final indexing can still use this exact revision.
        logging.warning('BAZARR could not record the language of uploaded subtitle %s; the subtitle was retained',
                        path, exc_info=True)
    return entry


def _notify_upload(consumer, callback, *args, **kwargs):
    try:
        callback(*args, **kwargs)
    except Exception as exc:
        logging.warning('BAZARR upload notification failed for %s (%s)', consumer, type(exc).__name__)


def _refresh_upload_consumers(media_type, metadata, arr_instance_id):
    callbacks = []
    if media_type == 'sports':
        return
    if media_type == 'series':
        callbacks.append(('Sonarr', lambda: notify_sonarr(
            metadata.sonarrSeriesId,
            arr_client=client_for_instance(database, arr_instance_id, enabled_only=False))))
    else:
        callbacks.append(('Radarr', lambda: notify_radarr(
            metadata.radarrId,
            arr_client=client_for_instance(database, arr_instance_id, enabled_only=False))))
    for consumer, callback in callbacks:
        try:
            callback()
        except Exception as exc:
            logging.warning('BAZARR upload refresh failed for %s (%s)', consumer, type(exc).__name__)


def _profile_original_format(profile_id):
    """Whether this profile keeps the uploaded subtitle in its original format.

    get_profiles_list only returns a profile when the id resolves to one. A NULL
    profileId (the column is nullable, and the media editor sets it to nothing)
    makes it return the whole profile LIST, and an id that no longer resolves
    makes it return None, so subscripting the answer raised TypeError and lost
    the upload behind the endpoint's 204.

    No usable profile means no preference to honour, so the answer is False: the
    subtitle is converted to srt, which is what every profile does until someone
    turns originalFormat on. Uploading is a deliberate act on a file the user
    chose, and refusing it because the media carries no profile would be a worse
    answer than saving it in the default format.
    """
    profile = get_profiles_list(profile_id)
    if not isinstance(profile, dict):
        return False
    return bool(profile["originalFormat"])


def manual_upload_subtitle(path, language, forced, hi, media_type, subtitle, filename, audio_language, job_id=None,
                           sonarrSeriesId=None, sonarrEpisodeId=None, radarrId=None, arr_instance_id=None,
                           sportsEventId=None, *, source=None):
    if not job_id:
        return jobs_queue.add_job_from_function(f"Uploading {filename}", is_progress=False)

    # The queue retains ten completed and ten failed jobs, and the kwargs a
    # job was queued with stay on the retained one. The BytesIO the route
    # wrapped the uploaded file in is one of those kwargs, so a retained job
    # held a copy of the file, up to the 150 MiB ceiling, for as long as it
    # stayed listed. Nothing reads the buffer once this function has
    # returned: upload jobs are queued as non-retryable, so no retry replays
    # the arguments, and the jobs the UI lists render only named fields.
    # BytesIO.close() releases the underlying buffer, which is what stops a
    # retained job from holding the bytes.
    try:
        if source is None and media_type == 'sports':
            from sportarr.upload import upload_sports_subtitle
            return upload_sports_subtitle(sportsEventId, arr_instance_id, language, forced, hi,
                                          subtitle, filename, job_id)

        publication_options = {}
        if source is not None:
            from media_sources.indexer import SourcePublicationOwnerIndex
            from media_sources.manual import current_manual_source
            source = current_manual_source(source)
            publication_options['ownership_index'] = SourcePublicationOwnerIndex()
            path, audio_language = source.path, source.audio_language
            media_type = source.media_type

        logging.debug(f'BAZARR Manually uploading subtitles: {filename}')  # noqa: G004

        single = settings.general.single_language
        record_upload = source is not None and single

        # Resolve post-processing against the owning instance (#227) so a per-instance
        # override applies to manual uploads too, matching the download path. Manual
        # uploads are not score-gated, so the threshold values are ignored here.
        from subtitles.processing import _postprocessing_config
        use_postprocessing, postprocessing_cmd, _, _ = _postprocessing_config(
            media_type, arr_instance_id)

        chmod = int(settings.general.chmod, 8) if not sys.platform.startswith(
            'win') and settings.general.chmod_enabled else None

        language = alpha3_from_alpha2(language)
        language_code = alpha2_from_alpha3(language)

        custom = CustomLanguage.from_value(language, "alpha3")
        if custom is None:
            lang_obj = Language(language)
        else:
            lang_obj = custom.subzero_language()

        if hi:
            lang_obj = Language.rebuild(lang_obj, hi=True)

        if forced:
            lang_obj = Language.rebuild(lang_obj, forced=True)

        if source is not None:
            use_original_format = _profile_original_format(source.profile_id)
        elif media_type == 'series':
            episode_metadata = database.execute(scoped(
                select(TableEpisodes.sonarrSeriesId,
                       TableEpisodes.sonarrEpisodeId,
                       TableEpisodes.season,
                       TableEpisodes.episode,
                       TableShows.profileId,
                       TableShows.imdbId,
                       TableShows.tvdbId)
                .select_from(TableEpisodes)
                .join(TableShows)
                .where(TableEpisodes.sonarrEpisodeId == sonarrEpisodeId),
                TableEpisodes.arr_instance_id, arr_instance_id)) \
                .first()

            if episode_metadata:
                sonarrSeriesId = episode_metadata.sonarrSeriesId
                sonarrEpisodeId = episode_metadata.sonarrEpisodeId
                use_original_format = _profile_original_format(episode_metadata.profileId)
            else:
                raise JobFailed(f'Could not upload {filename}: the episode is no longer in the library.')
        else:
            movie_metadata = database.execute(scoped(
                select(TableMovies.radarrId, TableMovies.profileId,
                       TableMovies.imdbId, TableMovies.tmdbId)
                .where(TableMovies.radarrId == radarrId),
                TableMovies.arr_instance_id, arr_instance_id)) \
                .first()

            if movie_metadata:
                radarrId = movie_metadata.radarrId
                use_original_format = _profile_original_format(movie_metadata.profileId)
            else:
                raise JobFailed(f'Could not upload {filename}: the movie is no longer in the library.')

        audio_language = get_audio_profile_languages(audio_language)
        if len(audio_language) and isinstance(audio_language[0], dict):
            audio_language = audio_language[0]
        else:
            audio_language = {'name': '', 'code2': '', 'code3': ''}

        from subtitles.tools.mods import get_subzero_mods
        sub = Subtitle(
            lang_obj,
            mods=get_subzero_mods(arr_instance_id),
            original_format=use_original_format
        )

        sub.content = subtitle.getvalue()
        if not sub.is_valid():
            logging.exception(f'BAZARR Invalid subtitle file: {filename}')  # noqa: G004
            sub.mods = None

        if settings.general.utf8_encode:
            sub.set_encoding("utf-8")

        try:
            sub.format = (get_format_identifier(os.path.splitext(filename)[1]),)
        except Exception:
            pass

        saved_subtitles = []
        written_paths = []
        uploaded_entry = None
        try:
            # ensure that formats must be a tuple of strings
            sub_format = (sub.format,) if isinstance(sub.format, str) else sub.format
            subtitle_directory = get_target_folder(path)
            with subtitle_write_locks(path, os.path.join(subtitle_directory or os.path.dirname(path), '.destination')):
                on_publish = publication_callback(media_type, path, 'upload', arr_instance_id,
                                                  **({'source': source} if source is not None else {}))
                if source is None:
                    writer = partial(write_subtitle_file, path, written_paths=written_paths, on_publish=on_publish)
                else:
                    from media_sources.manual import write_source_subtitle
                    written_versions = {}

                    def writer(destination, content):
                        written_versions[destination] = write_source_subtitle(
                            source, destination, content, written_paths=written_paths, on_publish=on_publish,
                            capture_version=record_upload, mode=(chmod or None) if record_upload else None)
                saved_subtitles = save_subtitles(path,
                                                [sub],
                                                single=single,
                                                tags=None,  # fixme
                                                m49_language_tag=bool(getattr(settings.general, "use_m49_language_tag", False)),
                                                directory=subtitle_directory,
                                                chmod=None if record_upload else chmod,
                                                formats=sub_format if use_original_format else ("srt",),
                                                path_decoder=force_unicode,
                                                write_subtitle=writer)
                saved_subtitles = [saved for saved in saved_subtitles if saved.storage_path in written_paths]
                source_version = None
                if saved_subtitles:
                    saved = saved_subtitles[0]
                    source_version = (written_versions.get(saved.storage_path) if record_upload
                                      else subtitle_source_version(saved.storage_path))
                    if record_upload and source_version is not None:
                        saved_code = normalize_subtitle_language_variant(
                            language_code, forced=saved.language.forced, hi=saved.language.hi and not saved.language.forced)
                        uploaded_entry = _record_single_language_upload(
                            source, saved.storage_path, saved_code, source_version)
                source_publication = (SubtitlePublication(path, saved_subtitles[0].storage_path, source_version,
                                                           regular_source=record_upload,
                                                           **publication_options)
                                      if source_version is not None else None)
        except Exception as e:
            if record_upload and written_paths:
                logging.exception('BAZARR saved uploaded subtitle %s but could not finish publication setup',
                                  written_paths[0])
                raise JobFailed(f'Saved {filename} to disk, but could not finish the upload.') from e
            logging.exception(f'BAZARR Error saving Subtitles file to disk for this file {path}: {repr(e)}')  # noqa: G004
            raise JobFailed(f'Could not save {filename} to disk: {e}') from e

        if len(saved_subtitles) < 1:
            logging.error(f'BAZARR Error saving Subtitles file to disk for this file: {path}')  # noqa: G004
            raise JobFailed(f'Could not save {filename} to disk: nothing was written. Check that the file is a '
                                   f'readable subtitle and that the media folder is writable.')

        # An uploaded subtitle satisfies the language as surely as a downloaded one,
        # so whatever mismatch was recorded for it no longer describes anything. This
        # path has no Video object, only the ids, which is all the resolver reads.
        from types import SimpleNamespace

        from .manual import clear_mismatch_after_manual_save

        if source is None:
            clear_mismatch_after_manual_save(
                SimpleNamespace(sonarrEpisodeId=sonarrEpisodeId, radarrId=radarrId,
                                original_path=path, arr_instance_id=arr_instance_id),
                media_type, saved_subtitles, arr_instance_id)

        subtitle_path = saved_subtitles[0].storage_path

        if hi:
            modifier_string = " HI"
        elif forced:
            modifier_string = " forced"
        else:
            modifier_string = ""

        if hi:
            modifier_code = ":hi"
        elif forced:
            modifier_code = ":forced"
        else:
            modifier_code = ""
        uploaded_language_code3 = language + modifier_code
        uploaded_language = language_from_alpha3(language) + modifier_string
        uploaded_language_code2 = language_code + modifier_code

        if use_postprocessing:
            try:
                command = pp_replace(postprocessing_cmd, path, subtitle_path, uploaded_language, uploaded_language_code2,
                                     uploaded_language_code3, audio_language['name'], audio_language['code2'],
                                     audio_language['code3'], 100, "1", "manual", "user", "unknown", sonarrSeriesId,
                                     sonarrEpisodeId or radarrId)
            except ValueError as exc:
                logging.error('BAZARR invalid post-processing command: %s', exc)
            else:
                with subtitle_write_locks(path, subtitle_path):
                    read_version = regular_subtitle_version if record_upload else subtitle_source_version
                    if source_version is not None and read_version(subtitle_path) == source_version:
                        with observe_subtitle_change(media_type, path, subtitle_path, 'upload', arr_instance_id,
                                                     **({'source': source} if source is not None else {})):
                            postprocessing(command, path, subtitle_path=subtitle_path)
                            set_chmod(subtitles_path=subtitle_path)
                        processed_version = read_version(subtitle_path)
                        if record_upload and processed_version != source_version and processed_version is not None:
                            uploaded_entry = _record_single_language_upload(
                                source, subtitle_path, uploaded_entry[0], processed_version)
                        source_version = processed_version
                        source_publication.release()
                        source_publication = (SubtitlePublication(path, subtitle_path, source_version,
                                                                   regular_source=record_upload, **publication_options)
                                              if source_version is not None else None)

        if source is not None:
            _finish_source_upload(source, subtitle_path, uploaded_language, language_code, forced, hi,
                                  source_publication, uploaded_entry)
            from subtitles.provisional import clear_provisional_on_human_save

            clear_provisional_on_human_save(
                media_type="source",
                source_item_id=source.item_id,
                subtitle_path=subtitle_path,
                language=uploaded_language_code2,
            )
            return '', 204

        refresh_subtitles = partial(_refresh_uploaded_subtitles, path, subtitle_path, sonarr_series_id=sonarrSeriesId,
                                    sonarr_episode_id=sonarrEpisodeId, radarr_id=radarrId,
                                    arr_instance_id=arr_instance_id)
        refresh_subtitles()

        if media_type == 'series':
            # Reverse-map through the owning instance's path_mappings (#156); None
            # owner => global mapping (the default/single-instance path), unchanged.
            reversed_path = path_mappings.path_replace_reverse_instance(path, arr_instance_id, "series")
            reversed_subtitles_path = path_mappings.path_replace_reverse_instance(
                subtitle_path, arr_instance_id, "series")
            # Route the rescan at the OWNING instance's server (#156). None owner =
            # default server (legacy single-instance), unchanged.
            event_stream(type='series', action='update', payload=episode_metadata.sonarrSeriesId)
            event_stream(type='episode-wanted', action='delete', payload=episode_metadata.sonarrEpisodeId)
        else:
            # Reverse-map through the owning instance's path_mappings (#156); None
            # owner => global mapping (the default/single-instance path), unchanged.
            reversed_path = path_mappings.path_replace_reverse_instance(path, arr_instance_id, "movie")
            reversed_subtitles_path = path_mappings.path_replace_reverse_instance(
                subtitle_path, arr_instance_id, "movie")
            event_stream(type='movie', action='update', payload=movie_metadata.radarrId)
            event_stream(type='movie-wanted', action='delete', payload=movie_metadata.radarrId)

        result = ProcessSubtitlesResult(message=f"{language_from_alpha3(language)}{modifier_string} Subtitles manually "
                                                "uploaded.",
                                        reversed_path=reversed_path,
                                        downloaded_language_code2=uploaded_language_code2,
                                        downloaded_provider=None,
                                        score=None,
                                        forced=None,
                                        subtitle_id=None,
                                        reversed_subtitles_path=reversed_subtitles_path,
                                        hearing_impaired=None)

        if not result:
            logging.debug(f"BAZARR unable to process subtitles for this {'episode' if media_type == 'series' else 'movie'}:"  # noqa: G004
                          f" {path}")
        else:
            if isinstance(result, tuple) and len(result):
                result = result[0]
            provider = "manual"
            from subtitles.provisional import clear_provisional_on_human_save

            clear_provisional_on_human_save(
                media_type=media_type,
                video_path=reversed_path,
                subtitle_path=reversed_subtitles_path,
                language=uploaded_language_code2,
                arr_instance_id=arr_instance_id,
            )
            if media_type == 'series':
                history_log(4, sonarrSeriesId, sonarrEpisodeId, result, fake_provider=provider,
                            fake_score=_upload_fake_score('series'), arr_instance_id=arr_instance_id)
                if not settings.general.dont_notify_manual_actions:
                    _notify_upload("user", send_notifications, sonarrSeriesId, sonarrEpisodeId, result.message,
                                       arr_instance_id=arr_instance_id)
                if settings.general.use_plex:
                    if settings.plex.set_episode_added:
                        _notify_upload("Plex added date", plex_set_episode_added_date_now, episode_metadata)
            else:
                history_log_movie(4, radarrId, result, fake_provider=provider, fake_score=_upload_fake_score('movie'),
                                  arr_instance_id=arr_instance_id)
                if not settings.general.dont_notify_manual_actions:
                    _notify_upload("user", send_notifications_movie, radarrId, result.message, arr_instance_id=arr_instance_id)
                if settings.general.use_plex:
                    if settings.plex.set_movie_added:
                        _notify_upload("Plex added date", plex_set_movie_added_date_now, movie_metadata)

        refresh_consumers = partial(
            _refresh_upload_consumers, media_type,
            episode_metadata if media_type == 'series' else movie_metadata,
            arr_instance_id)
        refresh_consumers()
        if source_publication is not None:
            sync_subtitles(video_path=path, srt_path=subtitle_path, srt_lang=uploaded_language_code2,
                           percent_score=100, forced=forced, hi=hi, sonarr_series_id=sonarrSeriesId,
                           sonarr_episode_id=sonarrEpisodeId, radarr_id=radarrId,
                           arr_instance_id=arr_instance_id, callback=refresh_subtitles,
                           source_version=source_publication, on_success=refresh_consumers)
        return '', 204
    finally:
        subtitle.close()


def _finish_source_upload(source, subtitle_path, language, language_code, forced, hi, publication, uploaded_entry=None):
    from app.notifier import send_notifications_source
    from media_sources.context import resolve_same_item
    from media_sources.db import source_transaction
    from media_sources.history import history_log_source
    from media_sources.indexer import index_and_notify_item

    result = ProcessSubtitlesResult(
        message=f"{language} Subtitles manually uploaded.", reversed_path=source.path,
        downloaded_language_code2=language_code, downloaded_provider=None, score=None, forced=forced,
        subtitle_id=None, reversed_subtitles_path=subtitle_path, hearing_impaired=hi)
    with source_transaction() as connection:
        history_log_source(4, source, result, fake_provider='manual', fake_score=_upload_fake_score(source.media_type),
                           target=connection)
    from subtitles.provisional import clear_provisional_subtitle

    clear_provisional_subtitle(
        media_type="source",
        media_id=source.item_id,
        arr_instance_id=0,
        language=language_code,
        subtitle_path=subtitle_path,
    )
    current = resolve_same_item(source)
    if current is None:
        return
    index_and_notify_item(current, uploaded_entry=uploaded_entry)
    if not settings.general.dont_notify_manual_actions:
        _notify_upload('user', send_notifications_source, current, result.message)
    if publication is not None:
        sync_options = {}
        if uploaded_entry is not None:
            synced_entry = None

            def carry_overwrite_version(version):
                nonlocal synced_entry
                if version is not None:
                    synced_entry = _record_single_language_upload(current, subtitle_path, uploaded_entry[0], version)

            def index_overwritten_upload():
                if synced_entry is not None:
                    index_and_notify_item(current, uploaded_entry=synced_entry)

            sync_options = dict(expected_source_version=uploaded_entry[3], on_overwrite_version=carry_overwrite_version,
                                on_success=index_overwritten_upload)
        sync_subtitles(video_path=source.path, srt_path=subtitle_path, srt_lang=language_code, percent_score=100,
                       forced=forced, hi=hi, source=current, source_version=publication,
                       publication_operation='upload', **sync_options)
