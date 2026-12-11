# coding=utf-8
# fmt: off

import ast
import logging
import operator
import os

from functools import reduce

from utilities.path_mappings import path_mappings
from utilities.job_dedupe import enqueue_or_existing
from subtitles.indexer.series import store_subtitles, list_missing_subtitles
from arr_instances.resolution import scoped
from sonarr.history import history_log
from app.notifier import send_notifications
from app.get_providers import get_providers
from app.database import (get_exclusion_clause, describe_exclusion_reasons, get_audio_profile_languages,
                          TableShows, TableEpisodes, database, select)
from app.jobs_queue import jobs_queue
from app.event_handler import event_stream
from app.config import settings

from ..download import generate_subtitles
from ..wanted.forced_flag import run_flagged_search
from ..whisper import resolve_whisper_fallback, whisper_fallback_available_for


def series_download_subtitles(no, job_id=None, job_sub_function=False, arr_instance_id=None):
    if not job_sub_function and not job_id:
        return jobs_queue.add_job_from_function(f"""Downloading missing subtitles for {database.scalar(
            scoped(select(TableShows.title).where(TableShows.sonarrSeriesId == no),
                   TableShows.arr_instance_id, arr_instance_id)) or 'Unknown Series'}""", is_progress=True,
                   return_existing=True)

    series_row = database.execute(scoped(
        select(TableShows.path,
               TableShows.arr_instance_id,
               TableShows.title)
        .where(TableShows.sonarrSeriesId == no),
        TableShows.arr_instance_id, arr_instance_id))\
        .first()

    if series_row and not os.path.exists(
            path_mappings.path_replace_instance(series_row.path, series_row.arr_instance_id, 'series')):
        raise OSError

    conditions = [(TableEpisodes.sonarrSeriesId == no),
                  (TableEpisodes.missing_subtitles != '[]')]
    conditions += get_exclusion_clause('series')
    episodes_details = database.execute(scoped(
        select(TableEpisodes.sonarrEpisodeId,
               TableEpisodes.arr_instance_id,
               TableShows.title,
               TableEpisodes.season,
               TableEpisodes.episode,
               TableEpisodes.title.label('episodeTitle'),
               TableEpisodes.missing_subtitles,
               TableEpisodes.whisper_fallback,
               TableShows.whisper_fallback.label('series_whisper_fallback'))
        .select_from(TableEpisodes)
        .join(TableShows)
        .where(reduce(operator.and_, conditions)),
        TableEpisodes.arr_instance_id, arr_instance_id)) \
        .all()

    # The series Search consumes forced-search requests. The query above is left as it is; flagged
    # episodes it did not return (nothing looks missing, which is the case a request exists for) come
    # from a second query under the same exclusions.
    flagged_conditions = [(TableEpisodes.sonarrSeriesId == no),
                          TableEpisodes.forced_search_requested_at.is_not(None)]
    flagged_conditions += get_exclusion_clause('series')
    flagged_details = database.execute(scoped(
        select(TableEpisodes.sonarrEpisodeId,
               TableEpisodes.arr_instance_id,
               TableShows.title,
               TableEpisodes.season,
               TableEpisodes.episode,
               TableEpisodes.title.label('episodeTitle'),
               TableEpisodes.missing_subtitles,
               TableEpisodes.whisper_fallback,
               TableShows.whisper_fallback.label('series_whisper_fallback'))
        .select_from(TableEpisodes)
        .join(TableShows)
        .where(reduce(operator.and_, flagged_conditions)),
        TableEpisodes.arr_instance_id, arr_instance_id)) \
        .all()
    flagged_keys = {(episode.arr_instance_id, episode.sonarrEpisodeId) for episode in flagged_details}
    listed_keys = {(episode.arr_instance_id, episode.sonarrEpisodeId) for episode in episodes_details}
    episodes_details = list(episodes_details) + [
        episode for episode in flagged_details
        if (episode.arr_instance_id, episode.sonarrEpisodeId) not in listed_keys]
    throttled = False
    if not episodes_details:
        logging.debug(f"BAZARR no episode for that sonarrSeriesId have been found in database or they have all been "  # noqa: G004
                      f"ignored because of monitored status, series type or series tags: {no}")
    else:
        count_episodes_details = len(episodes_details)

        if not job_sub_function:
            jobs_queue.update_job_progress(job_id=job_id, progress_max=count_episodes_details)
        for i, episode in enumerate(episodes_details, start=1):
            message = f'{episode.title} - S{episode.season:02d}E{episode.episode:02d} - {episode.episodeTitle}'
            if not job_sub_function:
                jobs_queue.update_job_progress(job_id=job_id, progress_value=i,
                                               progress_message=message)
            else:
                # A sub-step cannot touch the parent's counters, but it must
                # still pass through update_job_progress between episodes:
                # that is where a pressed Stop is noticed, the same seam the
                # sync sub-steps use. Without it a stopped batch search runs
                # every remaining episode of the current show.
                jobs_queue.update_job_progress(job_id=job_id, progress_message=message)

            providers_list = get_providers()
            fallback_allowed = settings.general.use_whisper_fallback and settings.general.use_whisper_fallback_series
            if providers_list or whisper_fallback_available_for(
                'series',
                series_override=getattr(episode, 'series_whisper_fallback', None),
                item_override=getattr(episode, 'whisper_fallback', None),
                default_global=fallback_allowed,
                settings_obj=settings,
            ):
                episode_download_subtitles(no=episode.sonarrEpisodeId, job_id=job_id, job_sub_function=True,
                                           providers_list=providers_list, fallback_allowed=fallback_allowed,
                                           arr_instance_id=episode.arr_instance_id,
                                           forced=(episode.arr_instance_id, episode.sonarrEpisodeId) in flagged_keys)
            else:
                if any(
                    whisper_fallback_available_for(
                        'series',
                        series_override=getattr(rem, 'series_whisper_fallback', None),
                        item_override=getattr(rem, 'whisper_fallback', None),
                        default_global=fallback_allowed,
                        settings_obj=settings,
                    )
                    for rem in episodes_details[i:]
                ):
                    continue
                if not job_sub_function:
                    jobs_queue.update_job_progress(job_id=job_id, progress_value=count_episodes_details)
                logging.info("BAZARR All providers are throttled")
                throttled = True
                break

    outcome_msg = ("All providers throttled" if throttled
                   else "Search completed")
    if not job_sub_function:
        jobs_queue.update_job_progress(job_id=job_id, progress_message=outcome_msg)
        jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Downloaded missing subtitles for {series_row.title}")


def _episode_series_title(sonarr_episode_id, arr_instance_id):
    """Title of the series that owns this episode, or None when that is not one series.

    ``sonarr_episode_id`` is an episode id, so the series is reached through the
    episode's local relationship, never by comparing it with a series id.
    Without an owner the same upstream id can exist in several instances, and
    a label that picked one of them would name the wrong series.
    """
    titles = database.execute(scoped(
        select(TableShows.title)
        .select_from(TableEpisodes)
        .join(TableShows, TableEpisodes.series_id == TableShows.id)
        .where(TableEpisodes.sonarrEpisodeId == sonarr_episode_id),
        TableEpisodes.arr_instance_id, arr_instance_id).limit(2)).all()
    return titles[0].title if len(titles) == 1 else None


def episode_download_subtitles(no, job_id=None, job_sub_function=False, providers_list=None, fallback_allowed=False,
                               arr_instance_id=None, forced=False, ignore_exclusions=False):
    """Search one episode for its missing subtitles.

    ``forced`` lets the search consume a forced-search request on the episode: the series Search passes it,
    and the Sonarr and Plex webhooks, the Sonarr sync and the blacklist API do not, so they search the
    normal way and leave the request alone.
    """
    if not job_sub_function and not job_id:
        # No local variables here: the queue re-binds this frame's locals as the
        # job's keyword arguments.
        return jobs_queue.add_job_from_function(
            f"Downloading missing subtitles for {_episode_series_title(no, arr_instance_id) or 'Unknown Series'}",
            is_progress=True, return_existing=True)

    conditions = [(TableEpisodes.sonarrEpisodeId == no)]
    if not ignore_exclusions:
        conditions += get_exclusion_clause('series')
    stmt = scoped(select(TableEpisodes.path,
                  TableEpisodes.arr_instance_id,
                  TableEpisodes.missing_subtitles,
                  TableEpisodes.monitored,
                  TableEpisodes.sonarrEpisodeId,
                  TableEpisodes.sceneName,
                  TableShows.tags,
                  TableShows.title,
                  TableShows.sonarrSeriesId,
                  TableEpisodes.audio_language,
                  TableShows.seriesType,
                  TableEpisodes.title.label('episodeTitle'),
                  TableEpisodes.season,
                  TableEpisodes.episode,
                  TableShows.profileId,
                  TableEpisodes.subtitles,
                  TableEpisodes.forced_search_requested_at,
                  TableEpisodes.failedAttempts,
                  TableEpisodes.whisper_fallback,
                  TableShows.whisper_fallback.label('series_whisper_fallback'))
        .select_from(TableEpisodes)
        .join(TableShows)
        .where(reduce(operator.and_, conditions)),
        TableEpisodes.arr_instance_id, arr_instance_id)
    episode = database.execute(stmt).first()

    if not episode:
        existing_episode = (
            None
            if ignore_exclusions
            else database.execute(
                scoped(
                    select(
                        TableShows.title,
                        TableEpisodes.season,
                        TableEpisodes.episode,
                        TableEpisodes.monitored,
                        TableShows.monitored.label('series_monitored'),
                        TableShows.tags,
                        TableShows.seriesType,
                    )
                    .select_from(TableEpisodes)
                    .join(TableShows)
                    .where(TableEpisodes.sonarrEpisodeId == no),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
        )
        if existing_episode is not None:
            exclusion_reasons = describe_exclusion_reasons('series', existing_episode)
            reason_text = ", ".join(exclusion_reasons) if exclusion_reasons else "active exclusion settings"
            logging.info(
                "BAZARR skipping subtitle search for episode %s S%02dE%02d (sonarrEpisodeId=%s): excluded (%s)",
                existing_episode.title, existing_episode.season, existing_episode.episode, no, reason_text,
            )
            if job_id is not None:
                jobs_queue.update_job_progress(
                    job_id=job_id,
                    progress_message=f"Episode skipped by exclusion settings ({reason_text}).",
                )
            return
        logging.warning("BAZARR no episode with that sonarrEpisodeId can be found in database: %s", no)
        jobs_queue.update_job_progress(job_id=job_id, progress_message="Episode not found in database.")
        return

    if episode.subtitles is None:
        # subtitles indexing for this episode is incomplete, we'll do it again
        store_subtitles(episode.path,
                        path_mappings.path_replace_instance(episode.path, episode.arr_instance_id, 'series'),
                        arr_instance_id=episode.arr_instance_id)
        episode = database.execute(stmt).first()
    elif episode.missing_subtitles is None:
        # missing subtitles calculation for this episode is incomplete, we'll do it again
        list_missing_subtitles(epno=no, arr_instance_id=arr_instance_id)
        episode = database.execute(stmt).first()

    arr_instance_id = episode.arr_instance_id
    episodePath = path_mappings.path_replace_instance(episode.path, arr_instance_id, 'series')

    if not os.path.exists(episodePath):
        logging.debug(f"BAZARR episode file not found. Path mapping issue?: {episodePath}")  # noqa: G004
        jobs_queue.update_job_progress(job_id=job_id, progress_message=f"Episode path doesn't exists: {episodePath}")
        raise OSError

    if not providers_list:
        providers_list = get_providers()

    downloaded_count = 0
    effective_fallback = resolve_whisper_fallback(
        'series',
        series_override=getattr(episode, 'series_whisper_fallback', None),
        item_override=getattr(episode, 'whisper_fallback', None),
        default_global=bool(fallback_allowed),
        settings_obj=settings,
    )
    whisper_ok = whisper_fallback_available_for(
        'series',
        series_override=getattr(episode, 'series_whisper_fallback', None),
        item_override=getattr(episode, 'whisper_fallback', None),
        default_global=bool(fallback_allowed),
        settings_obj=settings,
    )
    if (
        (providers_list or whisper_ok)
        and forced
        and getattr(episode, "forced_search_requested_at", None) is not None
    ):
        # A flagged episode gets the forced duplicate search in place of the normal one.
        if not job_sub_function and job_id:
            jobs_queue.update_job_progress(job_id=job_id, progress_max=1,
                                           progress_message=f'{episode.title} - S{episode.season:02d}E'
                                                            f'{episode.episode:02d} - {episode.episodeTitle}')
        searched = run_flagged_search(episode, job_id=job_id, fallback_allowed=effective_fallback)
        downloaded_count = len(searched.downloaded) if searched else 0
        outcome_msg = (f"{downloaded_count} subtitle(s) downloaded"
                       if downloaded_count else "No subtitles found")
    elif providers_list or whisper_ok:
        audio_language_list = get_audio_profile_languages(episode.audio_language)
        if len(audio_language_list) > 0:
            audio_language = audio_language_list[0]['name']
        else:
            audio_language = 'None'

        languages = []

        if not job_sub_function and job_id:
            jobs_queue.update_job_progress(job_id=job_id, progress_max=1,
                                           progress_message=f'{episode.title} - S{episode.season:02d}E'
                                                            f'{episode.episode:02d} - {episode.episodeTitle}')

        for language in ast.literal_eval(episode.missing_subtitles):
            if language is not None:
                hi_ = "True" if language.endswith(':hi') else "False"
                forced_ = "True" if language.endswith(':forced') else "False"
                languages.append((language.split(":")[0], hi_, forced_))

        if languages:
            for result in generate_subtitles(episodePath,
                                             languages,
                                             audio_language,
                                             str(episode.sceneName),
                                             episode.title,
                                             'series',
                                             episode.profileId,
                                             check_if_still_required=True,
                                             job_id=job_id,
                                             fallback_allowed=effective_fallback,
                                             arr_instance_id=arr_instance_id):
                if result:
                    store_subtitles(episode.path,
                                    path_mappings.path_replace_instance(episode.path, episode.arr_instance_id,
                                                                        'series'),
                                    arr_instance_id=episode.arr_instance_id)
                    history_log(1, episode.sonarrSeriesId, episode.sonarrEpisodeId, result,
                                arr_instance_id=arr_instance_id)
                    send_notifications(episode.sonarrSeriesId, episode.sonarrEpisodeId, result.message,
                                       arr_instance_id=arr_instance_id)
                    downloaded_count += 1
        outcome_msg = (f"{downloaded_count} subtitle(s) downloaded"
                       if downloaded_count else "No subtitles found")
    else:
        logging.info("BAZARR All providers are throttled")
        outcome_msg = "All providers throttled"

    if not job_sub_function and job_id:
        jobs_queue.update_job_progress(job_id=job_id, progress_value='max',
                                       progress_message=outcome_msg)
        jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Downloaded missing subtitles for {episode.title}")


def episode_download_specific_subtitles(sonarr_series_id, sonarr_episode_id, language, hi, forced, job_id=None,
                                        arr_instance_id=None):
    if not job_id:
        return enqueue_or_existing("Searching subtitles", __name__, 'episode_download_specific_subtitles',
            {'sonarr_series_id': sonarr_series_id, 'sonarr_episode_id': sonarr_episode_id,
             'language': language, 'hi': hi, 'forced': forced, 'job_id': job_id,
             'arr_instance_id': arr_instance_id}, is_progress=True)

    episodeInfo = database.execute(
        scoped(
            select(TableEpisodes.id,
                   TableEpisodes.arr_instance_id,
                   TableEpisodes.path,
                   TableEpisodes.sceneName,
                   TableEpisodes.audio_language,
                   TableEpisodes.season,
                   TableEpisodes.episode,
                   TableEpisodes.title.label("episodeTitle"),
                   TableShows.profileId,
                   TableShows.title,
                   TableEpisodes.whisper_fallback,
                   TableShows.whisper_fallback.label('series_whisper_fallback'))
            .select_from(TableEpisodes)
            .join(TableShows)
            .where(TableEpisodes.sonarrEpisodeId == sonarr_episode_id),
            TableEpisodes.arr_instance_id, arr_instance_id)) \
        .first()

    if not episodeInfo:
        return 'Episode not found', 404

    arr_instance_id = episodeInfo.arr_instance_id
    episodePath = path_mappings.path_replace_instance(episodeInfo.path, arr_instance_id, 'series')

    if not os.path.exists(episodePath):
        return 'Episode file not found. Path mapping issue?', 500

    sceneName = episodeInfo.sceneName or "None"

    title = episodeInfo.title

    episode_long_title = f'{title} - S{episodeInfo.season:02d}E{episodeInfo.episode:02d} - {episodeInfo.episodeTitle}'

    if hi == 'True':
        language_str = f'{language}:hi'
    elif forced == 'True':
        language_str = f'{language}:forced'
    else:
        language_str = language

    jobs_queue.update_job_name(job_id=job_id,
                               new_job_name=f"Searching {language_str.upper()} for {episode_long_title}")
    jobs_queue.update_job_progress(job_id=job_id, progress_message="Preparing search...")

    audio_language_list = get_audio_profile_languages(episodeInfo.audio_language)
    if len(audio_language_list) > 0:
        audio_language = audio_language_list[0]['name']
    else:
        audio_language = None

    try:
        fallback_allowed = resolve_whisper_fallback(
            'series',
            series_override=getattr(episodeInfo, 'series_whisper_fallback', None),
            item_override=getattr(episodeInfo, 'whisper_fallback', None),
            default_global=False,
            settings_obj=settings,
        )
        result = list(generate_subtitles(episodePath, [(language, hi, forced)], audio_language, sceneName,
                                         title, 'series', profile_id=episodeInfo.profileId,
                                         job_id=job_id, fallback_allowed=fallback_allowed,
                                         arr_instance_id=arr_instance_id))
        if isinstance(result, list) and len(result):
            result = result[0]
            history_log(1, sonarr_series_id, sonarr_episode_id, result, arr_instance_id=arr_instance_id)
            send_notifications(sonarr_series_id, sonarr_episode_id, result.message,
                               arr_instance_id=arr_instance_id)
            store_subtitles(result.path, episodePath, arr_instance_id=arr_instance_id)
            jobs_queue.update_job_progress(job_id=job_id, progress_value='max',
                                           progress_message="Subtitle downloaded")
        else:
            jobs_queue.update_job_progress(job_id=job_id, progress_value='max',
                                           progress_message="No subtitles found")
            # Emit the LOCAL episode id (#156): the frontend caches episode
            # detail by local id; the upstream sonarrEpisodeId is not unique
            # across instances. episodeInfo was fetched scoped to the owner.
            event_stream(type='episode', payload=episodeInfo.id)
            return '', 204
    except OSError:
        return 'Unable to save subtitles file. Permission or path mapping issue?', 409
    else:
        jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Searched {language_str.upper()} for {episode_long_title}")
        return '', 204
