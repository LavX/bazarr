# coding=utf-8
# fmt: off

import os
import sys
import logging
from threading import Thread
from media_servers.events import publication_callback
import subliminal

from guessit.api import GuessitException
from subzero.language import Language
from subliminal_patch.core import ListingStopped, _subtitle_matches_requested_languages, save_subtitles
from subliminal_patch.episode_gate import episode_mismatch_reason
from subtitles.tools.subsync_engines import subtitle_write_locks, write_subtitle_file
from subliminal_patch.core_persistent import list_all_subtitles, download_subtitles
from subliminal_patch.score import compute_score, DEFAULT_SCORES

from languages.get_languages import alpha3_from_alpha2, get_language_set
from app.config import settings
from utilities.helper import get_target_folder, force_unicode
from utilities.path_mappings import path_mappings
from app.database import (database, get_profiles_list, select, TableEpisodes, TableShows, get_audio_profile_languages,
                          TableMovies)
from app import activity
from app.jobs_queue import jobs_queue, JobCancelled, JobFailed, USER_SEARCH_LANE
from app.notifier import send_notifications, send_notifications_movie
from sonarr.history import history_log
from radarr.history import history_log_movie
from arr_instances.resolution import scoped
from subtitles.indexer.series import store_subtitles
from subtitles.indexer.movies import store_subtitles_movie
from subtitles.processing import ProcessSubtitlesResult  # noqa: F401

from .cache import subtitle_cache
from .pool import update_pools, _get_pool
from .utils import get_video, _get_lang_obj, _get_scores
from .mismatch import clear_mismatch_for_video
from .processing import process_subtitle
from .search_result import marshal_search_results


def _profile_plugin_options_for(profile_id):
    if profile_id is None:
        return {}
    try:
        from subtitles.language_profiles import get_profile_plugin_options

        return get_profile_plugin_options(get_profiles_list(profile_id=profile_id))
    except Exception:
        return {}


def _profile_anime_prefs_for(profile_id):
    if profile_id is None:
        return {}
    try:
        from subtitles.language_profiles import extract_profile_anime_prefs

        return extract_profile_anime_prefs(get_profiles_list(profile_id=profile_id))
    except Exception:
        return {}


@update_pools
def manual_search(path, profile_id, providers, sceneName, title, media_type, *, context=None,
                  language_set=None, original_format=False, cancel=None, arr_instance_id=None, observed=True,
                  provider_outcomes=None, source=None):
    logging.debug(f'BAZARR Manually searching subtitles for this file: {path}')  # noqa: G004
    from provider_hub.capabilities import host_search_context
    import threading

    cancel_event = cancel if isinstance(cancel, threading.Event) else None
    with host_search_context(
        is_upgrade=False,
        job_id=getattr(cancel, "job_id", None),
        cancel_event=cancel_event,
        profile_id=profile_id,
        profile_options=_profile_plugin_options_for(profile_id),
        profile_anime_prefs=_profile_anime_prefs_for(profile_id),
    ):
        if not observed:
            # A search run by a queue job is observed through the job itself.
            # Observing it here too would list one search as two operations.
            return _manual_search(path, profile_id, providers, sceneName, title, media_type,
                                  context=context, language_set=language_set,
                                  original_format=original_format, cancel=cancel,
                                  arr_instance_id=arr_instance_id, provider_outcomes=provider_outcomes, source=source)

        publication_type = source.publication_type if source is not None else ('episode' if media_type == 'series' else 'movie')
        # A manual search that answers a request runs on the request thread and
        # never enters the jobs queue, so without this observation it is invisible
        # to any status reader while it is the only thing the server is actually
        # doing.
        with activity.observed_operation('manual_search', scope_kind='media',
                                         media_type=publication_type, title=title):
            return _manual_search(path, profile_id, providers, sceneName, title, media_type,
                                  context=context, language_set=language_set,
                                  original_format=original_format, cancel=cancel,
                                  arr_instance_id=arr_instance_id, provider_outcomes=provider_outcomes, source=source)


class _Stopped(Exception):
    """The caller's cancel signal said stop without raising anything itself."""


def _stop_check(cancel):
    """The check a listing consults before and while each provider answers, or None when nothing can stop it.

    ``cancel`` is the caller's signal: ``is_set()`` returns True to stop, or raises ``JobCancelled`` when
    the job was stopped. Either ends the listing as ``ListingStopped``. Any other error from it is not a
    stop: the listing logs it and asks again at its next poll.

    A signal that is costly to ask offers ``is_stop_requested`` as well, the same question without the
    side effects of ``is_set`` (the sports signal publishes the job's progress from ``is_set``), and the
    listing asks that one, as often as it polls.
    """
    if cancel is None:
        return None

    ask = getattr(cancel, "is_stop_requested", None) or cancel.is_set

    def check():
        try:
            stopped = ask()
        except JobCancelled as error:
            raise ListingStopped(error) from error
        if stopped:
            raise ListingStopped(_Stopped())

    return check


class _JobStop:
    """The stop signal of a queue job: Stop pressed on it raises ``JobCancelled`` from ``is_set``."""

    def __init__(self, job_id):
        self.job_id = job_id

    def is_set(self):
        jobs_queue.raise_if_cancelled(self.job_id)
        return False


def _manual_search(path, profile_id, providers, sceneName, title, media_type, *, context=None,
                   language_set=None, original_format=False, cancel=None, arr_instance_id=None,
                   provider_outcomes=None, source=None):
    final_subtitles = []

    outcomes = {}
    if provider_outcomes is not None:
        from app.get_providers import get_providers_sorted, provider_is_throttled

        # Selection normally removes backed-off providers. Keep them in the
        # summary without adding them to the pool that will be searched.
        for name in get_providers_sorted(include_throttled=True) or providers or []:
            outcomes[name] = dict(name=name, status='throttled' if provider_is_throttled(name) else 'empty', results=0)

        def record_outcome(result):
            if result.status == 'success':
                status = 'found'
            elif result.status == 'empty':
                status = 'empty'
            elif result.status == 'cooldown':
                status = 'throttled'
            elif result.status == 'skipped':
                status = ('busy' if result.reason == 'provider_busy' else
                          'throttled' if provider_is_throttled(result.provider) else 'excluded')
            else:
                status = 'failed'
            outcomes[result.provider] = dict(name=result.provider, status=status, results=0)

    video_args = {}
    if source is not None:
        video_args['source'] = source
    if context is not None:
        video_args['context'] = context
    pool = _get_pool(media_type, profile_id, **video_args)
    if context is not None:
        video_args['cancel'] = cancel

    signature = None
    if source is not None:
        from media_sources.analysis import local_content_stamp
        signature = local_content_stamp(source.path)
        if signature is None:
            return []
    elif context is not None:
        from sportarr.subtitles import candidate_signature
        signature = candidate_signature(context)
    if language_set is None:
        if source is not None and (profile_id is None or not get_profiles_list(profile_id=profile_id)):
            language_set = get_language_set()
        else:
            language_set, original_format = _get_language_obj(profile_id=profile_id)
    also_forced = any([x.forced for x in language_set])
    forced_required = all([x.forced for x in language_set])
    normal = not also_forced and not forced_required and all([not x.hi for x in language_set])

    if providers:
        video = get_video(force_unicode(path), title, sceneName, providers=providers, media_type=media_type,
                          **video_args)
    else:
        logging.info("BAZARR All providers are throttled")
        return 'All providers are throttled'
    if video and arr_instance_id is not None:
        # As in generate_subtitles: the database refiner can miss the row of
        # an instance with a path mapping of its own, and a provider failure
        # while listing records its exclusion under the video's instance.
        video.arr_instance_id = arr_instance_id
    if video:
        try:
            if providers:
                minimum_score = settings.general.minimum_score
                minimum_score_movie = (settings.general.minimum_score_sports
                                       if source is not None and source.kind == 'sports_event'
                                       else settings.general.minimum_score_movie)
                min_score, max_score, scores = _get_scores(media_type, minimum_score_movie, minimum_score)
                subtitles = list_all_subtitles([video], language_set, pool, min_score=int(min_score),
                                               cancel=_stop_check(cancel),
                                               **({'on_outcome': record_outcome} if provider_outcomes is not None else {}))
            else:
                logging.info("BAZARR All providers are throttled")
                return 'All providers are throttled'
        except ListingStopped as stopped:
            # Stop was pressed while the providers were being listed. What was listed so far is not a
            # result, so none is built: the check's own exception goes to the caller, and a stop that
            # only said so (``is_set`` returned True) leaves the caller to read it and act, as before.
            if isinstance(stopped.original, _Stopped):
                return []
            raise stopped.original from None
        except Exception as e:
            logging.exception(f"BAZARR Error trying to get Subtitle list from provider for this file {path}: {repr(e)}")  # noqa: G004
        else:
            subtitles_list = []
            score_handler = DEFAULT_SCORES['episode'] if media_type == "series" else DEFAULT_SCORES['movie']

            for s in subtitles[video]:
                if (not _subtitle_matches_requested_languages(s, language_set)
                        or ((context is not None or not normal) and s.language not in language_set)):
                    logging.debug(f"Skipping subtitle {s.language} because it's not requested")  # noqa: G004
                    continue

                if media_type == "series":
                    mismatch_reason = episode_mismatch_reason(s, video)
                    if mismatch_reason:
                        logging.debug(
                            "BAZARR Skipping wrong-episode candidate %r (%s)",
                            s,
                            mismatch_reason,
                        )
                        continue

                try:
                    matches = s.matches if hasattr(s, 'matches') and isinstance(s.matches, set) and len(s.matches) \
                        else s.get_matches(video)
                    matches = {match for match in matches if match in score_handler.keys()}  # cleanup unwanted criterion
                except AttributeError:
                    continue
                except GuessitException as e:
                    logging.error("%r: Match computation failed, subtitle skipped: %s", s,
                                  (str(e).splitlines() or [""])[0][:200])
                    continue

                # skip wrong season/episodes
                if media_type == "series":
                    can_verify_series = True
                    if not s.hash_verifiable and "hash" in matches:
                        can_verify_series = False

                    if can_verify_series and not {"series", "season", "episode"}.issubset(matches):
                        try:
                            logging.debug(f"BAZARR Skipping {s}, because it doesn't match our series/episode")  # noqa: G004
                        except TypeError:
                            logging.debug("BAZARR Ignoring invalid subtitles")
                        continue

                if s.hearing_impaired or normal:
                    matches.add('hearing_impaired')

                score, score_without_hash = compute_score(matches, s, video, hearing_impaired=s.hearing_impaired,)
                if source is not None and source.kind == 'sports_event' and score < int(min_score):
                    continue

                if 'hash' not in matches:
                    not_matched = scores - matches
                    not_matched = {match for match in not_matched if match in score_handler.keys()}
                    s.score = score_without_hash
                else:
                    matches = s.matches = {match for match in matches if match in ("hash", "hearing_impaired")}
                    s.score = score
                    not_matched = set()

                releases = []
                if hasattr(s, 'release_info'):
                    if s.release_info is not None:
                        for s_item in s.release_info.split(','):
                            if s_item.strip():
                                releases.append(s_item)  # noqa: PERF401

                if s.uploader and s.uploader.strip():
                    s_uploader = s.uploader.strip()
                else:
                    s_uploader = None

                if original_format in (1, "1", "True", True):
                    s.use_original_format = True

                from .translation_origin import (
                    is_third_party_ai_translated,
                    is_third_party_machine_translated,
                )

                subtitles_list.append(
                    dict(score=round((score / max_score * 100), 2),
                         orig_score=score,
                         score_without_hash=score_without_hash,
                         forced=str(s.language.forced),
                         language=str(s.language.basename),
                         hearing_impaired=str(s.hearing_impaired),
                         provider=s.provider_name,
                         subtitle=_cache_search_result(s, context, signature, source),
                         url=s.page_link,
                         original_format=s.use_original_format,
                         matches=list(matches),
                         dont_matches=list(not_matched),
                         release_info=releases,
                         uploader=s_uploader,
                         ai_translated=is_third_party_ai_translated(s),
                         machine_translated=is_third_party_machine_translated(s)))

            final_subtitles = sorted(subtitles_list, key=lambda x: (x['orig_score'], x['score_without_hash']),
                                     reverse=True)
            logging.debug(f'BAZARR {len(final_subtitles)} Subtitles have been found for this file: {path}')  # noqa: G004
            logging.debug(f'BAZARR Ended searching Subtitles for this file: {path}')  # noqa: G004

    subliminal.region.backend.sync()

    if provider_outcomes is not None:
        for row in final_subtitles:
            outcomes.setdefault(row['provider'],
                                dict(name=row['provider'], status='found', results=0))['results'] += 1
        for outcome in outcomes.values():
            if outcome['status'] == 'found' and not outcome['results']:
                outcome['status'] = 'empty'
        provider_outcomes.extend(outcomes.values())

    return final_subtitles


def queue_manual_search(path, profile_id, scene_name, title, media_type, label, arr_instance_id=None, *, source=None):
    """Queue a manual search as a standard job and start it at once.

    A person pressing Search is waiting, so the job does not queue behind a
    backlog of library work: it starts the way an editor sync does. Pressing
    Search again for the same file while that search runs follows it instead
    of starting a second one. The rows come back as the job's result. The job
    is not retryable: the rows go to the window that asked, so a retry from the
    drawer would run a search nobody reads. Searching again is the retry.

    :return: The job id.
    """
    job_id = jobs_queue.feed_jobs_pending_queue(
        job_name=f"Searching subtitles for {label}", module=__name__, func="run_manual_search_job",
        kwargs={"path": path, "profile_id": profile_id, "scene_name": scene_name, "title": title,
                "media_type": media_type, "arr_instance_id": arr_instance_id,
                **({"source": source} if source is not None else {})},
        is_progress=True, progress_max=2, retryable=False, return_existing=True,
        lane=USER_SEARCH_LANE)
    Thread(target=jobs_queue.force_start_pending_job, args=(job_id, True), daemon=True).start()
    return job_id


def run_manual_search_job(path, profile_id, scene_name, title, media_type, arr_instance_id=None, job_id=None, *, source=None):
    """The job body: list the providers for one file and publish what they offered."""
    from app.get_providers import get_providers_sorted

    if source is not None:
        from media_sources.manual import current_manual_source, source_search_title
        source = current_manual_source(source)
        path, profile_id, scene_name = source.path, source.profile_id, str(source.scene_name)
        title = source_search_title(source)
    publication_type = source.publication_type if source is not None else ('episode' if media_type == 'series' else 'movie')
    activity.register(activity.activity_id_for_job(job_id), operation='manual_search', scope_kind='media',
                      media_type=publication_type, title=title)
    jobs_queue.update_job_progress(job_id=job_id, progress_value=0, progress_max=2,
                                   progress_message="Searching the providers")
    # The job's own stop, read before and while each provider answers, so Stop ends the search at the
    # provider it is waiting on instead of after the last one.
    provider_outcomes = []
    found = manual_search(path, profile_id, get_providers_sorted(), scene_name, title, media_type,
                          arr_instance_id=arr_instance_id, observed=False, cancel=_JobStop(job_id),
                          provider_outcomes=provider_outcomes, **({'source': source} if source is not None else {}))
    if isinstance(found, str):
        # The search says why it could not run as its return value.
        logging.warning("Manual search failed: reason=providers_unavailable title=%s: %s", title, found)
        raise JobFailed(found, reason="providers_unavailable")
    jobs_queue.update_job_progress(job_id=job_id, progress_value=1,
                                   progress_message=f"Preparing {len(found)} result(s)")
    jobs_queue.publish_job_result(job_id, {'data': marshal_search_results(found), 'providers': provider_outcomes})
    jobs_queue.update_job_progress(job_id=job_id, progress_value="max", allow_cancelled=True,
                                   progress_message=f"{len(found)} subtitle(s) found")


@update_pools
def manual_download_subtitle(path, audio_language, hi, forced, subtitle, provider, sceneName, title, media_type,
                             use_original_format, profile_id, job_id=None, arr_instance_id=None, *, context=None, cancel=None,
                             source=None):
    logging.debug(f'BAZARR Manually downloading Subtitles for this file: {path}')  # noqa: G004

    if settings.general.utf8_encode:
        os.environ["SZ_KEEP_ENCODING"] = ""
    else:
        os.environ["SZ_KEEP_ENCODING"] = "True"

    subtitle = subtitle_cache.get(subtitle)
    if subtitle is None:
        logging.error("BAZARR Subtitle not found in cache (expired or invalid ID)")
        raise JobFailed('The search result has expired. Search again and pick the subtitle from the new '
                               'results.')
    from media_sources.manual import SourceCandidate
    from sportarr.subtitles import SportsCandidate, validate_candidate

    source_candidate = None
    if source is not None:
        from copy import deepcopy
        from media_sources.manual import validate_source_candidate

        source_candidate = subtitle
        subtitle = deepcopy(validate_source_candidate(source_candidate, source, provider))
        # Provider download errors need the source owner before the call, including
        # cached candidates whose provider never attached it during listing.
        subtitle.source_context = source
        subtitle.arr_instance_id = None
    elif isinstance(subtitle, SourceCandidate):
        raise JobFailed('This search result belongs to a media source item. Search again.')
    elif context is not None:
        from copy import deepcopy
        candidate = subtitle
        validate_candidate(candidate, context, cancel=cancel)
        subtitle = deepcopy(candidate.subtitle)
        if provider != subtitle.provider_name:
            raise ValueError('Subtitle provider does not match cached result')
    elif isinstance(subtitle, SportsCandidate) or media_type == 'sports':
        raise ValueError('Sports downloads require their exact event context')
    if hi == 'True':
        subtitle.language.hi = True
    else:
        subtitle.language.hi = False
    if forced == 'True':
        subtitle.language.forced = True
    else:
        subtitle.language.forced = False
    if use_original_format in (1, "1", "True", True):
        subtitle.use_original_format = True

    from subtitles.tools.mods import get_subzero_mods
    subtitle.mods = get_subzero_mods(arr_instance_id)
    # The listing tagged the subtitle with the instance the database refiner
    # found, which can be none. Its download failure reports the subtitle's
    # ids, so it names the instance this download is for.
    if arr_instance_id is not None:
        subtitle.arr_instance_id = arr_instance_id
    video_args = {}
    pool_args = {}
    if source is not None:
        video_args['source'] = pool_args['source'] = source
    if context is not None:
        video_args.update(context=context, cancel=cancel)
        pool_args['context'] = context
    video = get_video(force_unicode(path), title, sceneName, providers={provider}, media_type=media_type, **video_args)
    if not video:
        raise JobFailed(f'Could not read the video file {path}. Check that it exists and that the path '
                               f'mapping is right.')
    try:
        if provider:
            import threading
            from provider_hub.capabilities import host_search_context

            cancel_event = cancel if isinstance(cancel, threading.Event) else None
            with host_search_context(
                is_upgrade=False,
                job_id=job_id,
                cancel_event=cancel_event,
                profile_id=profile_id,
                profile_options=_profile_plugin_options_for(profile_id),
            ):
                download_subtitles([subtitle], _get_pool(media_type, profile_id, **pool_args))
            logging.debug(f'BAZARR Subtitles file downloaded for this file: {path}')  # noqa: G004
        else:
            logging.info("BAZARR All providers are throttled")
            raise JobFailed('All providers are throttled. Try again later.')
    except (JobFailed, JobCancelled):
        raise
    except Exception as e:
        logging.exception(f'BAZARR Error downloading Subtitles for this file {path}')  # noqa: G004
        raise JobFailed(f'Downloading the subtitle from {provider} failed: {e}') from e
    else:
        if not subtitle.is_valid():
            if not subtitle.content:
                # The pool answers False without raising when the provider is
                # throttled, discarded or refuses the download, which leaves the
                # subtitle empty.
                logging.error(f"BAZARR {provider} returned no subtitle for this file: {path}")  # noqa: G004
                raise JobFailed(f'{provider} did not return the subtitle. It may be throttled or '
                                       f'unavailable; try again later or pick a result from another provider.')
            logging.error(f"BAZARR Downloaded subtitles isn't valid for this file: {path}")  # noqa: G004
            raise JobFailed(f'The subtitle downloaded from {provider} is not a valid subtitle file.')
        if context is not None:
            from sportarr.subtitles import save_sports_subtitle
            return save_sports_subtitle(video, subtitle, candidate, audio_language, job_id=job_id, cancel=cancel)
        published_versions = {}
        try:
            with subtitle_write_locks(path, os.path.join(get_target_folder(path) or os.path.dirname(path), '.destination')):
                saved_subtitles = _save_downloaded_subtitles(
                    video, subtitle, path,
                    on_publish=publication_callback(media_type, path, 'download', arr_instance_id,
                                                    **({'source': source} if source is not None else {})),
                    **({'source': source, 'source_candidate': source_candidate, 'published_versions': published_versions}
                       if source is not None else {}))

        except JobFailed:
            raise
        except Exception as e:
            logging.exception(f'BAZARR Error saving Subtitles file to disk for this file {path}: {repr(e)}')  # noqa: G004
            raise JobFailed(f'Saving the subtitle to disk failed: {e}') from e
        else:
            if saved_subtitles:
                if source is None:
                    clear_mismatch_after_manual_save(video, media_type, saved_subtitles, arr_instance_id)
                _, max_score, _ = _get_scores(media_type)
                for saved_subtitle in saved_subtitles:
                    processed_subtitle = process_subtitle(subtitle=saved_subtitle, media_type=media_type,
                                                          audio_language=audio_language, is_upgrade=False,
                                                          is_manual=True, path=path, max_score=max_score,
                                                          job_id=job_id, arr_instance_id=arr_instance_id,
                                                          **({'source': source, 'auto_translate': False,
                                                              'published_file_version': published_versions.get(
                                                                  saved_subtitle.storage_path)}
                                                             if source is not None else {}))
                    if processed_subtitle:
                        from subtitles.provisional import clear_provisional_on_human_save

                        clear_provisional_on_human_save(
                            media_type="source" if source is not None else media_type,
                            source_item_id=source.item_id if source is not None else None,
                            video_path=getattr(processed_subtitle, "path", None),
                            subtitle_path=getattr(processed_subtitle, "subs_path", None),
                            language=getattr(processed_subtitle, "language_code", None),
                            provider=getattr(processed_subtitle, "provider", None)
                            or getattr(saved_subtitle, "provider_name", None),
                            arr_instance_id=arr_instance_id,
                        )
                        return processed_subtitle
                    else:
                        logging.debug(f"BAZARR unable to process this subtitles: {subtitle}")  # noqa: G004
                        continue
                raise JobFailed('The subtitle was saved but could not be processed. Check the logs.')
            else:
                logging.error(
                    f"BAZARR Tried to manually download a Subtitles for file: {path} but we weren't able to do "  # noqa: G004
                    f"(probably throttled by {subtitle.provider_name}. Please retry later or select a Subtitles "
                    f"from another provider.")
                raise JobFailed(f'No subtitle file was written, probably because {subtitle.provider_name} '
                                       f'is throttled. Try again later or pick a result from another provider.')


def episode_manually_download_specific_subtitle(sonarr_series_id, sonarr_episode_id, hi, forced, use_original_format,
                                                selected_provider, subtitle, job_id=None, arr_instance_id=None):
    if not job_id:
        return jobs_queue.add_job_from_function("Manually downloading Subtitles", is_progress=False,
                                                return_existing=True)

    episodeInfo = database.execute(scoped(
        select(
            TableEpisodes.audio_language,
            TableEpisodes.path,
            TableEpisodes.sceneName,
            TableEpisodes.season,
            TableEpisodes.episode,
            TableEpisodes.arr_instance_id,
            TableEpisodes.title.label('episodeTitle'),
            TableShows.profileId,
            TableShows.title)
        .select_from(TableEpisodes)
        .join(TableShows)
        .where(TableEpisodes.sonarrEpisodeId == sonarr_episode_id),
        TableEpisodes.arr_instance_id, arr_instance_id)) \
        .first()

    if not episodeInfo:
        raise JobFailed('The episode is no longer in the library.')

    title = episodeInfo.title
    observed = activity.register(activity.activity_id_for_job(job_id), operation='manual_download',
                                 scope_kind='media', media_type='episode', title=title,
                                 episode_title=episodeInfo.episodeTitle, season=episodeInfo.season,
                                 episode=episodeInfo.episode, arr_instance_id=arr_instance_id,
                                 upstream_series_id=sonarr_series_id,
                                 upstream_episode_id=sonarr_episode_id)
    jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Manually downloading Subtitles for {title} - "
                                                           f"S{episodeInfo.season:02d}E{episodeInfo.episode:02d} - "
                                                           f"{episodeInfo.episodeTitle}")
    arr_instance_id = episodeInfo.arr_instance_id
    episodePath = path_mappings.path_replace_instance(episodeInfo.path, arr_instance_id, 'series')
    sceneName = episodeInfo.sceneName or "None"

    audio_language_list = get_audio_profile_languages(episodeInfo.audio_language)
    if len(audio_language_list) > 0:
        audio_language = audio_language_list[0]['name']
    else:
        audio_language = 'None'

    try:
        result = manual_download_subtitle(episodePath, audio_language, hi, forced, subtitle, selected_provider,
                                          sceneName, title, 'series', use_original_format,
                                          profile_id=episodeInfo.profileId, job_id=job_id,
                                          arr_instance_id=arr_instance_id)
    except OSError as e:
        raise JobFailed(f'Unable to save the subtitle file: {e}') from e
    if not result:
        raise JobFailed('The subtitle could not be downloaded. Check the logs.')
    # The subtitle exists and its history row is about to be written, so this
    # is the evidence of a publication. A failure raised above instead, and
    # the job keeps its "downloading" name next to the failed status.
    activity.note_publication(observed, outcome='success',
                              language=getattr(result, 'language', None),
                              provider=selected_provider)
    history_log(2, sonarr_series_id, sonarr_episode_id, result, arr_instance_id=arr_instance_id)
    if not settings.general.dont_notify_manual_actions:
        send_notifications(sonarr_series_id, sonarr_episode_id, result.message,
                           arr_instance_id=arr_instance_id)
    store_subtitles(result.path, episodePath, arr_instance_id=arr_instance_id)
    jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Manually downloaded Subtitles for {title} - "
                                                           f"S{episodeInfo.season:02d}E{episodeInfo.episode:02d} - "
                                                           f"{episodeInfo.episodeTitle}")
    return '', 204


def movie_manually_download_specific_subtitle(radarr_id, hi, forced, use_original_format, selected_provider, subtitle,
                                              job_id=None, arr_instance_id=None):
    if not job_id:
        return jobs_queue.add_job_from_function("Manually downloading Subtitles", is_progress=False)

    movieInfo = database.execute(scoped(
        select(TableMovies.title,
               TableMovies.year,
               TableMovies.path,
               TableMovies.sceneName,
               TableMovies.arr_instance_id,
               TableMovies.profileId,
               TableMovies.audio_language)
        .where(TableMovies.radarrId == radarr_id),
        TableMovies.arr_instance_id, arr_instance_id)) \
        .first()

    if not movieInfo:
        raise JobFailed('The movie is no longer in the library.')

    title = movieInfo.title
    observed = activity.register(activity.activity_id_for_job(job_id), operation='manual_download',
                                 scope_kind='media', media_type='movie', title=title,
                                 arr_instance_id=arr_instance_id, upstream_movie_id=radarr_id)
    jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Manually downloading Subtitles for {title} "
                                                           f"({movieInfo.year})")
    arr_instance_id = movieInfo.arr_instance_id
    moviePath = path_mappings.path_replace_instance(movieInfo.path, arr_instance_id, 'movie')
    sceneName = movieInfo.sceneName or "None"

    audio_language_list = get_audio_profile_languages(movieInfo.audio_language)
    if len(audio_language_list) > 0:
        audio_language = audio_language_list[0]['name']
    else:
        audio_language = 'None'

    try:
        result = manual_download_subtitle(moviePath, audio_language, hi, forced, subtitle, selected_provider,
                                          sceneName, title, 'movie', use_original_format,
                                          profile_id=movieInfo.profileId, job_id=job_id,
                                          arr_instance_id=arr_instance_id)
    except OSError as e:
        raise JobFailed(f'Unable to save the subtitle file: {e}') from e
    if not result:
        raise JobFailed('The subtitle could not be downloaded. Check the logs.')
    activity.note_publication(observed, outcome='success',
                              language=getattr(result, 'language', None),
                              provider=selected_provider)
    history_log_movie(2, radarr_id, result, arr_instance_id=arr_instance_id)
    if not settings.general.dont_notify_manual_actions:
        send_notifications_movie(radarr_id, result.message, arr_instance_id=arr_instance_id)
    store_subtitles_movie(result.path, moviePath, arr_instance_id=arr_instance_id)
    jobs_queue.update_job_name(job_id=job_id, new_job_name=f"Manually downloaded Subtitles for {title} "
                                                           f"({movieInfo.year})")
    return '', 204


def _get_language_obj(profile_id):
    language_set = set()

    profile = get_profiles_list(profile_id=int(profile_id))
    language_items = profile['items']
    original_format = profile['originalFormat']

    for language in language_items:
        forced = language['forced']
        hi = language['hi']
        language = language['language']

        lang = alpha3_from_alpha2(language)

        lang_obj = _get_lang_obj(lang)

        if forced == "True":
            lang_obj = Language.rebuild(lang_obj, forced=True)

        if hi == "True":
            lang_obj = Language.rebuild(lang_obj, hi=True)

        language_set.add(lang_obj)

    return language_set, original_format


def clear_mismatch_after_manual_save(video, media_type, saved_subtitles, arr_instance_id=None):
    """Clear recorded mismatches for the languages a manual save actually wrote.

    A language satisfied by hand is satisfied: clearing only on the automatic
    download path would leave the badge up for a subtitle the user can see on
    disk. storage_path is the evidence a file was written, since save_subtitles
    returns a subtitle even when it wrote nothing.

    Kept deliberately now that the indexer prunes as well. This clears the exact
    language that was just written, at the moment it was written, and depends on
    neither the profile state nor on list_missing_subtitles being reached. The
    indexer prune is the safety net for every OTHER way a subtitle arrives, not
    a replacement for this one, and on a badge the user is actively resolving
    the overlap is worth its cost.
    """
    for saved in saved_subtitles or []:
        storage_path = getattr(saved, 'storage_path', None)
        # The file, not the attribute: save_subtitles assigns storage_path
        # before it writes, so a subtitle whose content came back empty carries
        # a path to a file that was never created.
        if not storage_path or not os.path.isfile(storage_path):
            continue
        language = getattr(saved, 'language', None)
        if language is None:
            continue
        clear_mismatch_for_video(video, media_type, language, arr_instance_id=arr_instance_id)


def _cache_search_result(subtitle, context=None, signature=None, source=None):
    if source is not None:
        from media_sources.manual import SourceCandidate
        subtitle = SourceCandidate(source, subtitle, signature)
    elif context is not None:
        from sportarr.subtitles import bind_candidate
        subtitle = bind_candidate(context, subtitle, signature)
    return subtitle_cache.store(subtitle)


def _save_downloaded_subtitles(video, subtitle, path, validate=None, publication_guard=None,
                               written_paths=None, on_publish=None, source=None, source_candidate=None,
                               published_versions=None):
    """Publish provider bytes using the common format, naming and atomic writer."""
    chmod = int(settings.general.chmod, 8) if not sys.platform.startswith('win') and settings.general.chmod_enabled else None
    written_paths = [] if written_paths is None else written_paths
    if source is not None and published_versions is None:
        published_versions = {}

    def write(destination, content):
        if validate is not None:
            validate(destination)
        if source is not None:
            from media_sources.manual import write_source_subtitle
            published_versions[destination] = write_source_subtitle(
                source, destination, content, written_paths=written_paths, on_publish=on_publish,
                candidate=source_candidate, mode=chmod or None, capture_version=True)
            return
        return write_subtitle_file(path, destination, content, written_paths=written_paths,
                                   on_publish=on_publish,
                                   **({'publication_guard': publication_guard} if publication_guard is not None else {}))
    saved = save_subtitles(video.original_path, [subtitle], single=settings.general.single_language, tags=None,
                           m49_language_tag=bool(getattr(settings.general, "use_m49_language_tag", False)),
                           directory=get_target_folder(path), chmod=chmod if source is None else None,
                           formats=(subtitle.format,),
                           path_decoder=force_unicode, write_subtitle=write)
    return [item for item in saved if item.storage_path in written_paths]
