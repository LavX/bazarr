# coding=utf-8
# fmt: off

import ast
import logging
import operator
import os

from functools import reduce

from utilities.path_mappings import path_mappings
from subtitles.indexer.movies import store_subtitles_movie, list_missing_subtitles_movies
from radarr.history import history_log_movie
from arr_instances.resolution import scoped
from app.notifier import send_notifications_movie
from app.get_providers import get_providers
from app.database import (
    get_exclusion_clause,
    describe_exclusion_reasons,
    get_audio_profile_languages,
    TableMovies,
    database,
    select,
)
from app.jobs_queue import jobs_queue
from app.event_handler import event_stream
from app.config import settings

from ..download import generate_subtitles
from ..whisper import resolve_whisper_fallback, whisper_fallback_available_for


def movies_download_subtitles(no, job_id=None, job_sub_function=False, arr_instance_id=None, ignore_exclusions=False):
    if not job_sub_function and not job_id:
        jobs_queue.add_job_from_function(f"""Downloading missing subtitles for """
                                         f"""{database.scalar(scoped(select(TableMovies.title)
                                                              .where(TableMovies.radarrId == no),
                                                              TableMovies.arr_instance_id, arr_instance_id))}"""
                                         f""" ({database.scalar(scoped(select(TableMovies.year)
                                                                .where(TableMovies.radarrId == no),
                                                                TableMovies.arr_instance_id, arr_instance_id))})""",
                                         is_progress=True)
        return

    conditions = [(TableMovies.radarrId == no)]
    if not ignore_exclusions:
        conditions += get_exclusion_clause('movie')
    stmt = scoped(select(TableMovies.path,
                  TableMovies.missing_subtitles,
                  TableMovies.audio_language,
                  TableMovies.radarrId,
                  TableMovies.sceneName,
                  TableMovies.title,
                  TableMovies.year,
                  TableMovies.tags,
                  TableMovies.monitored,
                  TableMovies.profileId,
                  TableMovies.arr_instance_id,
                  TableMovies.subtitles,
                  TableMovies.whisper_fallback)
        .where(reduce(operator.and_, conditions)),
        TableMovies.arr_instance_id, arr_instance_id)
    movie = database.execute(stmt).first()

    if not movie:
        existing_movie = (
            None
            if ignore_exclusions
            else database.execute(
                scoped(
                    select(
                        TableMovies.title,
                        TableMovies.monitored,
                        TableMovies.tags,
                    ).where(TableMovies.radarrId == no),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
        )
        if existing_movie is not None:
            exclusion_reasons = describe_exclusion_reasons('movie', existing_movie)
            reason_text = ", ".join(exclusion_reasons) if exclusion_reasons else "active exclusion settings"
            logging.info("BAZARR skipping subtitle search for movie %s (radarrId=%s): excluded (%s)",
                         existing_movie.title, no, reason_text)
            if job_id is not None:
                jobs_queue.update_job_progress(
                    job_id=job_id,
                    progress_message=f"Movie skipped by exclusion settings ({reason_text}).",
                )
            return
        logging.warning("BAZARR no movie with that radarrId can be found in database: %s", no)
        jobs_queue.update_job_progress(job_id=job_id, progress_message="Movie not found in database.")
        return

    if movie.subtitles is None:
        # subtitles indexing for this movie is incomplete, we'll do it again
        store_subtitles_movie(movie.path, path_mappings.path_replace_instance(movie.path, movie.arr_instance_id, 'movie'), arr_instance_id=movie.arr_instance_id)
        movie = database.execute(stmt).first()
    elif movie.missing_subtitles is None:
        # missing subtitles calculation for this movie is incomplete, we'll do it again
        list_missing_subtitles_movies(no=no, arr_instance_id=arr_instance_id)
        movie = database.execute(stmt).first()

    arr_instance_id = movie.arr_instance_id
    moviePath = path_mappings.path_replace_instance(movie.path, arr_instance_id, 'movie')

    if not os.path.exists(moviePath):
        logging.debug(f"BAZARR movie file not found. Path mapping issue?: {moviePath}")  # noqa: G004
        jobs_queue.update_job_progress(job_id=job_id, progress_message=f"Movie path doesn't exists: {moviePath}")
        raise OSError

    if ast.literal_eval(movie.missing_subtitles):
        count_movie = len(ast.literal_eval(movie.missing_subtitles))
    else:
        count_movie = 0

    audio_language_list = get_audio_profile_languages(movie.audio_language)
    if len(audio_language_list) > 0:
        audio_language = audio_language_list[0]['name']
    else:
        audio_language = 'None'

    languages = []

    if job_sub_function:
        jobs_queue.update_job_progress(job_id=job_id, progress_message=movie.title)
    else:
        jobs_queue.update_job_progress(job_id=job_id, progress_max=count_movie, progress_message=movie.title)

    providers_list = get_providers()
    fallback_allowed = resolve_whisper_fallback(
        'movie',
        item_override=getattr(movie, 'whisper_fallback', None),
        default_global=False,
        settings_obj=settings,
    )
    whisper_ok = whisper_fallback_available_for(
        'movie',
        item_override=getattr(movie, 'whisper_fallback', None),
        default_global=False,
        settings_obj=settings,
    )

    downloaded_count = 0
    if providers_list or whisper_ok:
        for language in ast.literal_eval(movie.missing_subtitles):
            if language is not None:
                hi_ = "True" if language.endswith(':hi') else "False"
                forced_ = "True" if language.endswith(':forced') else "False"
                languages.append((language.split(":")[0], hi_, forced_))

        if languages:
            for result in generate_subtitles(moviePath,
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
                    store_subtitles_movie(movie.path, moviePath, arr_instance_id=arr_instance_id)
                    history_log_movie(1, no, result, arr_instance_id=arr_instance_id)
                    send_notifications_movie(no, result.message, arr_instance_id=arr_instance_id)
                    downloaded_count += 1
        outcome_msg = (f"{downloaded_count} subtitle(s) downloaded"
                       if downloaded_count else "No subtitles found")
    else:
        logging.info("BAZARR All providers are throttled")
        outcome_msg = "All providers throttled"

    if job_sub_function:
        jobs_queue.update_job_progress(job_id=job_id, progress_message=outcome_msg)
    else:
        jobs_queue.update_job_progress(job_id=job_id, progress_value="max",
                                       progress_message=outcome_msg)
        jobs_queue.update_job_name(job_id=job_id,
                                   new_job_name=f"Downloaded missing subtitles for {movie.title} ({movie.year})")


def movie_download_specific_subtitles(radarr_id, language, hi, forced, job_id=None, arr_instance_id=None):
    if not job_id:
        return jobs_queue.add_job_from_function("Searching subtitles", is_progress=True)

    movieInfo = database.execute(
        scoped(
            select(
                TableMovies.title,
                TableMovies.path,
                TableMovies.sceneName,
                TableMovies.arr_instance_id,
                TableMovies.profileId,
                TableMovies.audio_language,
                TableMovies.whisper_fallback)
            .where(TableMovies.radarrId == radarr_id),
            TableMovies.arr_instance_id, arr_instance_id)) \
        .first()

    if not movieInfo:
        return 'Movie not found', 404

    arr_instance_id = movieInfo.arr_instance_id
    moviePath = path_mappings.path_replace_instance(movieInfo.path, arr_instance_id, 'movie')

    if not os.path.exists(moviePath):
        return 'Movie file not found. Path mapping issue?', 500

    sceneName = movieInfo.sceneName or 'None'

    title = movieInfo.title

    if hi == 'True':
        language_str = f'{language}:hi'
    elif forced == 'True':
        language_str = f'{language}:forced'
    else:
        language_str = language

    jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Searching {language_str.upper()} for {title}")
    jobs_queue.update_job_progress(job_id=job_id, progress_message="Preparing search...")

    audio_language_list = get_audio_profile_languages(movieInfo.audio_language)
    if len(audio_language_list) > 0:
        audio_language = audio_language_list[0]['name']
    else:
        audio_language = None

    try:
        fallback_allowed = resolve_whisper_fallback(
            'movie',
            item_override=getattr(movieInfo, 'whisper_fallback', None),
            default_global=False,
            settings_obj=settings,
        )
        result = list(generate_subtitles(moviePath, [(language, hi, forced)], audio_language,
                                         sceneName, title, 'movie', profile_id=movieInfo.profileId,
                                         job_id=job_id, fallback_allowed=fallback_allowed,
                                         arr_instance_id=arr_instance_id))
        if isinstance(result, list) and len(result):
            result = result[0]
            history_log_movie(1, radarr_id, result, arr_instance_id=arr_instance_id)
            send_notifications_movie(radarr_id, result.message, arr_instance_id=arr_instance_id)
            store_subtitles_movie(result.path, moviePath, arr_instance_id=arr_instance_id)
            jobs_queue.update_job_progress(job_id=job_id, progress_value='max',
                                           progress_message="Subtitle downloaded")
        else:
            jobs_queue.update_job_progress(job_id=job_id, progress_value='max',
                                           progress_message="No subtitles found")
            event_stream(type='movie', payload=radarr_id)
            return '', 204
    except OSError:
        return 'Unable to save subtitles file. Permission or path mapping issue?', 409
    else:
        jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Searched {language_str.upper()} for {title}")
        return '', 204
