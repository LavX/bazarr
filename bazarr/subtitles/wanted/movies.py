# coding=utf-8
# fmt: off

import ast
import logging
import operator
import os

from functools import reduce

from utilities.path_mappings import path_mappings
from subtitles.indexer.movies import store_subtitles_movie, list_missing_subtitles_movies
from subtitles.utils import upload_fake_score
from arr_instances.resolution import scoped
from radarr.history import history_log_movie
from app.notifier import send_notifications_movie
from app.get_providers import get_providers
from app.config import settings
from app.database import (get_exclusion_clause, get_audio_profile_languages, get_profiles_list, TableMovies,
                          TableHistoryMovie, database, update, select)
from app.event_handler import event_stream
from app.jobs_queue import jobs_queue
from app import activity
from subliminal_patch.score import MAX_SCORES

from ..adaptive_searching import is_search_active, updateFailedAttempts
from ..download import generate_subtitles
from ..whisper import resolve_whisper_fallback, whisper_fallback_available_for
from ..language_profiles import build_translate_from_map
from ..tools.translate.failure_record import translation_recently_failed
from .utils import (SOURCE_HISTORY_ACTIONS, _find_existing_subtitle_path, _provider_file_on_disk,
                    evaluate_translation_gate, source_history_for_wait, source_wait_elapsed,
                    source_wait_enabled, translation_capture_paths)


def _wanted_movie(movie, providers_list, job_id=None, translation_gate=True):
    arr_instance_id = getattr(movie, 'arr_instance_id', None)
    audio_language_list = get_audio_profile_languages(movie.audio_language)
    if len(audio_language_list) > 0:
        audio_language = audio_language_list[0]['name']
    else:
        audio_language = 'None'

    profile = get_profiles_list(profile_id=movie.profileId) if movie.profileId else None
    translate_from_map = build_translate_from_map(profile)

    languages = []
    languages_to_stamp = []
    video_path = path_mappings.path_replace_movie(movie.path)

    for language in ast.literal_eval(movie.missing_subtitles):
        lang_code = language.split(':')[0]

        translate_cfg = translate_from_map.get(language)
        # A closed gate leaves the language to the provider search exactly as
        # if the profile had no translate-from for it at all: the reason was
        # logged once when the gate was read for this run.
        if translate_cfg and translation_gate:
            source_srt = _find_existing_subtitle_path(
                movie.subtitles,
                translate_cfg['from'],
                path_replace_fn=path_mappings.path_replace_movie,
            )
            if source_srt and translation_recently_failed(
                    arr_instance_id, 'movies', movie.radarrId, translate_cfg['from'], lang_code,
                    translate_cfg['forced'], translate_cfg['hi']):
                # The last translation of this item died inside the job, so
                # re-offering it would only queue another doomed job every
                # scan; the hold expires and every settings save clears it.
                logging.debug(
                    "BAZARR auto-translate (wanted-scan) skipped for %s: a recent translation of "
                    "%s -> %s failed (falling back to provider search)",
                    video_path, translate_cfg['from'], lang_code,
                )
            elif source_srt:
                min_score = settings.translator.min_source_score
                history = database.execute(
                    scoped(
                        select(TableHistoryMovie.score, TableHistoryMovie.action)
                        .where(TableHistoryMovie.radarrId == movie.radarrId)
                        .where(TableHistoryMovie.language.like(f"{translate_cfg['from']}%"))
                        .where(TableHistoryMovie.score.is_not(None))
                        .order_by(TableHistoryMovie.timestamp.desc())
                        .limit(1),
                        TableHistoryMovie.arr_instance_id,
                        arr_instance_id,
                    )
                ).first()
                # A stored score can predate a change to the local score, so a hand
                # upload (action 4) is read at the local score the subtitle list shows
                # for it, not at the score its row stores.
                local_score = getattr(settings.general, 'local_subtitle_score', 0)
                if history is not None and history.action == 4:
                    source_score_pct = round(
                        upload_fake_score('movie', local_score) * 100 / MAX_SCORES['movie'], 1)
                elif history is not None:
                    source_score_pct = round((history.score / MAX_SCORES['movie']) * 100, 1)
                else:
                    # No history record: a sidecar the disk scan found, or a file placed by
                    # hand. Treat it as exactly at threshold so we proceed with translation
                    # instead of silently falling back to provider search, whatever
                    # local_subtitle_score is.
                    source_score_pct = min_score
                # The score gate lets a hand upload through below the threshold when a
                # local score is set. The source wait never holds a hand upload, whatever
                # the local score.
                local_upload = history is not None and history.action == 4 and local_score > 0
                if source_score_pct < min_score and not local_upload:
                    logging.debug(
                        "BAZARR auto-translate (wanted-scan) skipped for %s: "
                        "source score %s%% < threshold %s%% "
                        "(falling back to provider search)",
                        video_path, source_score_pct, min_score,
                    )
                else:
                    # Guard: skip if we already have a translate history entry
                    # for this target language AND the translated file still
                    # exists on disk. Why: the translate service writes
                    # action=6 on successful completion, which blocks
                    # re-queuing after a successful translation. But if the
                    # translated subtitle was deleted or moved after that
                    # success, the file is missing again and we must re-queue;
                    # checking only the history row would suppress the
                    # replacement forever.
                    already_translated = database.execute(
                        scoped(
                            select(TableHistoryMovie.subtitles_path)
                            .where(TableHistoryMovie.radarrId == movie.radarrId)
                            .where(TableHistoryMovie.language == language)
                            .where(TableHistoryMovie.action == 6)
                            .order_by(TableHistoryMovie.timestamp.desc())
                            .limit(1),
                            TableHistoryMovie.arr_instance_id,
                            arr_instance_id,
                        )
                    ).first()
                    if already_translated and already_translated.subtitles_path:
                        local_subs_path = path_mappings.path_replace_movie(
                            already_translated.subtitles_path
                        )
                        if local_subs_path and os.path.exists(local_subs_path):
                            continue
                        # The translated file is gone, and the upgrade that
                        # removed it left a provider file for the language
                        # behind. Translating again would put a row with the 50%
                        # default back on top of the history and hand the next
                        # upgrade the same listing to fetch, so a real subtitle
                        # on disk ends this: it is already better than the
                        # translation asking to be written.
                        if _provider_file_on_disk(
                            movie.subtitles,
                            language,
                            already_translated.subtitles_path,
                            path_replace_fn=path_mappings.path_replace_movie,
                        ):
                            logging.debug(
                                "BAZARR auto-translate (wanted-scan) skipped for %s: "
                                "language %s is already served by a subtitle from a "
                                "provider",
                                video_path, language,
                            )
                            continue
                    # Fetch additional columns required by postprocess_subtitles
                    # (imdbId/tmdbId for plex/jellyfin refresh). movie row
                    # only carries the subset selected for wanted scans.
                    metadata = database.execute(
                        scoped(
                            select(TableMovies.imdbId,
                                   TableMovies.tmdbId,
                                   TableMovies.arr_instance_id)
                            .where(TableMovies.radarrId == movie.radarrId),
                            TableMovies.arr_instance_id,
                            arr_instance_id,
                        )
                    ).first()
                    try:
                        from subtitles.tools.subsync_engines import capture_subtitle_versions
                        from subtitles.tools.translate.core.translator_utils import (
                            translated_destination_path,
                        )
                        from subtitles.tools.translate.main import translate_subtitles_file
                        destination = translated_destination_path(
                            video_path, lang_code, translate_cfg['forced'], translate_cfg['hi'])
                        # The capture holds the media write lock, so it answers
                        # for one instant: a subtitle already at the destination
                        # is the provider's, landed after the last index pass,
                        # and the better track. A translation would replace it,
                        # so this target is served already and queues nothing.
                        expected_versions = capture_subtitle_versions(
                            video_path, translation_capture_paths(destination, source_srt))
                        if expected_versions[0].version is not None:
                            logging.info(
                                "BAZARR auto-translate (wanted-scan) skipped: %s is already "
                                "on disk for %s", lang_code, video_path,
                            )
                            continue
                        # The source wait is measured from when the history says the file being
                        # translated was downloaded or uploaded. Only a sync keeps that time: it
                        # rewrites the file in place. Any other change to the file (an edit, a
                        # modification tool, a copy or an import from outside) counts from the file
                        # time and loses the hand-upload exemption, and so does a source with no
                        # row (a sidecar the disk scan found). Only the newest row stored for
                        # source_srt counts: a newer upload of another file does not vouch for
                        # this one. The rows are read only while the wait is on, so the default
                        # wait of 0 never runs this query.
                        held = False
                        if source_wait_enabled():
                            source_rows = database.execute(
                                scoped(
                                    select(TableHistoryMovie.subtitles_path, TableHistoryMovie.action, TableHistoryMovie.timestamp)
                                    .where(TableHistoryMovie.radarrId == movie.radarrId)
                                    .where(TableHistoryMovie.language.like(f"{translate_cfg['from']}%"))
                                    .where(TableHistoryMovie.action.in_(SOURCE_HISTORY_ACTIONS))
                                    .order_by(TableHistoryMovie.timestamp.desc()),
                                    TableHistoryMovie.arr_instance_id,
                                    arr_instance_id,
                                )
                            ).all()
                            def local_forms(stored_path, _owner=arr_instance_id):
                                return (
                                    path_mappings.path_replace_instance(stored_path, _owner, 'movie'),
                                    path_mappings.path_replace_movie(stored_path),
                                )

                            written_at, hand_upload = source_history_for_wait(
                                source_rows, source_srt, local_forms)
                            held = not hand_upload and not source_wait_elapsed(source_srt, written_at)
                        if held:
                            logging.debug(
                                "BAZARR auto-translate (wanted-scan) skipped for %s: "
                                "source subtitle is younger than translator.min_source_wait_minutes "
                                "(falling back to provider search)",
                                video_path,
                            )
                        else:
                            translate_kwargs = dict(
                                video_path=video_path,
                                source_srt_file=source_srt,
                                from_lang=translate_cfg['from'],
                                to_lang=lang_code,
                                forced=translate_cfg['forced'],
                                hi=translate_cfg['hi'],
                                media_type='movies',
                                sonarr_series_id=None,
                                sonarr_episode_id=None,
                                radarr_id=movie.radarrId,
                                metadata=metadata,
                                arr_instance_id=arr_instance_id,
                                sports_operation=None,
                                embedded_source=None,
                                expected_destination_versions=expected_versions,
                            )
                            # Guard: skip if an identical translate job is already
                            # pending or running. Why: history guard (action=6) only
                            # blocks re-queue after successful completion; without
                            # this check, every wanted-scan tick during a pending
                            # translation would enqueue a duplicate job.
                            # The kwargs have to name every parameter the queued
                            # job binds, including the defaulted ones: the queue
                            # compares the whole dict, so a partial dict never
                            # matched and this guard never fired.
                            if jobs_queue._is_an_existing_job(
                                module='subtitles.tools.translate.main',
                                func='translate_subtitles_file',
                                args=[],
                                kwargs={**translate_kwargs, 'source': None},
                            ):
                                continue
                            logging.info(
                                "BAZARR auto-translate (wanted-scan) queuing %s -> %s for %s",
                                translate_cfg['from'], lang_code, video_path,
                            )
                            translate_subtitles_file(**translate_kwargs)
                            continue
                    except Exception:
                        logging.exception(
                            "BAZARR failed to queue auto-translate for %s",
                            video_path,
                        )
                        # Fall through to normal provider search on queuing failure

        if is_search_active(desired_language=language, attempt_string=movie.failedAttempts):
            hi_ = "True" if language.endswith(':hi') else "False"
            forced_ = "True" if language.endswith(':forced') else "False"
            languages.append((language.split(":")[0], hi_, forced_))
            languages_to_stamp.append(language)

        else:
            logging.info(f"BAZARR Search is throttled by adaptive search for this movie {movie.path} and "  # noqa: G004
                         f"language: {language}")

    found_any = False
    fallback_allowed = resolve_whisper_fallback(
        'movie',
        item_override=getattr(movie, 'whisper_fallback', None),
        default_global=getattr(settings.general, 'use_whisper_fallback', False),
        settings_obj=settings,
    )
    for result in generate_subtitles(video_path,
                                     languages,
                                     audio_language,
                                     str(movie.sceneName),
                                     movie.title,
                                     'movie',
                                     movie.profileId,
                                     check_if_still_required=True,
                                     job_id=job_id,
                                     fallback_allowed=fallback_allowed,
                                     arr_instance_id=arr_instance_id):

        if result:
            found_any = True
            store_subtitles_movie(movie.path, path_mappings.path_replace_instance(movie.path, arr_instance_id, 'movie'), arr_instance_id=arr_instance_id)
            history_log_movie(1, movie.radarrId, result, arr_instance_id=arr_instance_id)
            event_stream(type='movie-wanted', action='delete', payload=movie.radarrId)
            send_notifications_movie(movie.radarrId, result.message, arr_instance_id=arr_instance_id)

    if not found_any and providers_list:
        for language in languages_to_stamp:
            updated = updateFailedAttempts(
                desired_language=language,
                attempt_string=movie.failedAttempts)
            stmt = scoped(
                update(TableMovies)
                .values(failedAttempts=updated)
                .where(TableMovies.radarrId == movie.radarrId),
                TableMovies.arr_instance_id, arr_instance_id)
            database.execute(stmt)


def wanted_download_subtitles_movie(radarr_id, job_id=None, arr_instance_id=None, translation_gate=None):
    # A single-item search reads the gate for itself, unless the run that
    # spawned it already read the gate for every item in it.
    if translation_gate is None:
        translation_gate = evaluate_translation_gate()
    stmt = scoped(
        select(TableMovies.path,
               TableMovies.missing_subtitles,
               TableMovies.radarrId,
               TableMovies.arr_instance_id,
               TableMovies.audio_language,
               TableMovies.sceneName,
               TableMovies.failedAttempts,
               TableMovies.title,
               TableMovies.profileId,
               TableMovies.subtitles,
               TableMovies.whisper_fallback)
        .where(TableMovies.radarrId == radarr_id),
        TableMovies.arr_instance_id, arr_instance_id)
    movie = database.execute(stmt).first()

    if not movie:
        logging.debug(f"BAZARR no movie with that radarrId can be found in database: {radarr_id}")  # noqa: G004
        return
    elif movie.subtitles is None:
        # subtitles indexing for this movie is incomplete, we'll do it again
        store_subtitles_movie(movie.path, path_mappings.path_replace_instance(movie.path, arr_instance_id, 'movie'), arr_instance_id=arr_instance_id)
        movie = database.execute(stmt).first()
    elif movie.missing_subtitles is None:
        # missing subtitles calculation for this movie is incomplete, we'll do it again
        list_missing_subtitles_movies(no=radarr_id, arr_instance_id=arr_instance_id)
        movie = database.execute(stmt).first()

    providers_list = get_providers()

    if providers_list or whisper_fallback_available_for(
        'movie',
        item_override=getattr(movie, 'whisper_fallback', None),
        settings_obj=settings,
    ):
        _wanted_movie(movie, providers_list, job_id=job_id, translation_gate=translation_gate)
    else:
        logging.info("BAZARR All providers are throttled")


def wanted_scan_subtitles_movies(job_id=None):
    if not job_id:
        jobs_queue.add_job_from_function("Scanning disk for missing movies subtitles", is_progress=True)
        return

    conditions = [(TableMovies.missing_subtitles.is_not(None)),
                  (TableMovies.missing_subtitles != '[]')]
    conditions += get_exclusion_clause('movie')
    movies = database.execute(
        select(TableMovies.radarrId,
               TableMovies.path,
               TableMovies.title,
               TableMovies.arr_instance_id)
        .where(reduce(operator.and_, conditions))) \
        .all()

    count_movies = len(movies)
    jobs_queue.update_job_progress(job_id=job_id, progress_max=count_movies)

    if count_movies == 0:
        jobs_queue.update_job_progress(job_id=job_id, progress_value='max')

    for i, movie in enumerate(movies, start=1):
        jobs_queue.update_job_progress(job_id=job_id, progress_value=i, progress_message=movie.title)
        store_subtitles_movie(movie.path,
                              path_mappings.path_replace_instance(movie.path,
                                                                  movie.arr_instance_id, 'movie'),
                              use_cache=False, arr_instance_id=movie.arr_instance_id)

    jobs_queue.update_job_progress(job_id=job_id, progress_message="Scan completed")


def wanted_search_missing_subtitles_movies(job_id=None, wait_for_completion=False, *, active_owners_only=False):
    if not job_id:
        jobs_queue.add_job_from_function("Searching for missing movies subtitles", is_progress=True,
                                         wait_for_completion=wait_for_completion)
        return

    if active_owners_only:
        from media_sources.wanted import arr_wanted_condition
        active_owners = [arr_wanted_condition('radarr', TableMovies.arr_instance_id)]
    else:
        active_owners = []

    conditions = [(TableMovies.missing_subtitles.is_not(None)),
                  (TableMovies.missing_subtitles != '[]')]
    conditions += get_exclusion_clause('movie') + active_owners
    movies = database.execute(
        select(TableMovies.radarrId,
               TableMovies.arr_instance_id,
               TableMovies.tags,
               TableMovies.monitored,
               TableMovies.title,
               TableMovies.whisper_fallback)
        .where(reduce(operator.and_, conditions))) \
        .all()

    count_movies = len(movies)
    jobs_queue.update_job_progress(job_id=job_id, progress_max=count_movies)

    if count_movies == 0:
        jobs_queue.update_job_progress(job_id=job_id, progress_value='max')

    throttled = False
    # Read once for the whole run: a closed gate is one fact about the
    # configuration and one log line, not one per movie in the library.
    translation_gate = evaluate_translation_gate()
    observed = activity.register(activity.activity_id_for_job(job_id), operation='wanted_search',
                                 scope_kind='server')
    for i, movie in enumerate(movies, start=1):
        jobs_queue.update_job_progress(job_id=job_id, progress_value=i, progress_message=movie.title)
        # Observation only: the bulk loop knows which item it is on, and
        # nothing else records that. "item i of N" is not N downloads.
        # The owner is deliberately not recorded: this scan spans every
        # instance, and a scope field that is never cleared would leave the
        # whole server-wide search reading as scoped to whichever instance it
        # touched last.
        activity.note_scope(observed, media_type='movie',
                            title=movie.title, upstream_movie_id=movie.radarrId)
        activity.note_progress(observed, unit='item', value=i, total=count_movies)

        providers = get_providers()
        if providers or whisper_fallback_available_for(
            'movie',
            item_override=getattr(movie, 'whisper_fallback', None),
            settings_obj=settings,
        ):
            wanted_download_subtitles_movie(movie.radarrId, job_id=job_id,
                                            arr_instance_id=movie.arr_instance_id,
                                            translation_gate=translation_gate)

            # make sure to override the progress value updated by the subtitles synchronization
            jobs_queue.update_job_progress(job_id=job_id, progress_value=i, progress_max=count_movies)
        else:
            if any(
                whisper_fallback_available_for(
                    'movie',
                    item_override=getattr(rem, 'whisper_fallback', None),
                    settings_obj=settings,
                )
                for rem in movies[i:]
            ):
                continue
            logging.info("BAZARR All providers are throttled")
            throttled = True
            break

    outcome_msg = ("All providers throttled" if throttled
                   else "Search completed")
    jobs_queue.update_job_progress(job_id=job_id, progress_message=outcome_msg)
    jobs_queue.update_job_name(job_id=job_id, new_job_name="Searched for missing movies subtitles")
    logging.info('BAZARR Finished searching for missing Movies Subtitles. Check History for more information.')
