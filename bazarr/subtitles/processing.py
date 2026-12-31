# coding=utf-8
# fmt: off

import logging
from dataclasses import replace
import os
from media_servers.events import observe_subtitle_change

from app.config import settings, sync_checker as _defaul_sync_checker
from utilities.path_mappings import path_mappings
from utilities.post_processing import pp_replace, set_chmod
from utilities.autopulse_webhook import call_external_webhook
from utilities.helper import get_target_folder
from languages.get_languages import alpha2_from_alpha3, alpha2_from_language, alpha3_from_language, language_from_alpha3
from app.database import TableShows, TableEpisodes, TableMovies, database, select
from radarr.notify import notify_radarr
from sonarr.notify import notify_sonarr
from arr_instances.resolution import client_for_instance, scoped
from plex.operations import (  # noqa: F401
    plex_set_movie_added_date_now,
    plex_update_library,
    plex_set_episode_added_date_now,
)
from app.event_handler import event_stream

from .utils import _get_download_code3
from .post_processing import postprocessing
from .utils import _get_scores
from .language_profiles import profile_item_language_code
from .tools.combine.main import try_combine_for_video
from .tools.subsync_engines import regular_subtitle_version, subtitle_write_locks
from .tools.translate.availability import translation_available
from .translation_origin import (
    is_third_party_ai_translated,
    is_third_party_machine_translated,
)


class ProcessSubtitlesResult:
    def __init__(self, message, reversed_path, downloaded_language_code2, downloaded_provider, score, forced,
                 subtitle_id, reversed_subtitles_path, hearing_impaired, matched=None, not_matched=None,
                 ai_translated=None, machine_translated=None, *, source_indexed=False, published_file_version=None):
        self.message = message
        self.path = reversed_path
        self.provider = downloaded_provider
        self.score = score
        self.subs_id = subtitle_id
        self.subs_path = reversed_subtitles_path
        self.matched = matched
        self.not_matched = not_matched
        self.ai_translated = ai_translated if type(ai_translated) is bool else None
        self.machine_translated = machine_translated if type(machine_translated) is bool else None
        self.source_indexed = source_indexed
        self.published_file_version = published_file_version

        if hearing_impaired:
            self.language_code = f"{downloaded_language_code2}:hi"
        elif forced:
            self.language_code = f"{downloaded_language_code2}:forced"
        else:
            self.language_code = downloaded_language_code2


def _trigger_auto_translation(downloaded_lang, subtitle_path, video_path, media_type,
                              series_id=None, episode_id=None, radarr_id=None,
                              source_score_percent=None, forced=False, arr_instance_id=None,
                              sports_operation=None, cancel=None, source=None):
    """
    After a subtitle is downloaded, check if any profile language is configured to
    auto-translate from the just-downloaded language. If so, queue translation.

    source_score_percent: 0-100 score of the just-downloaded source subtitle. If
    provided and below settings.translator.min_source_score, translation is
    skipped (poorly-matched sources shouldn't seed translations).

    forced: True when the just-downloaded subtitle is a forced track. Forced
    subtitles cover only foreign-language inserts and are not a valid
    translation seed, so we skip auto-translate for them.
    """
    # The download already happened; the gate only decides whether anything
    # gets queued for it. A closed gate leaves the language to the next
    # wanted scan, which asks the same gate before keeping a language away
    # from the provider search.
    if source is not None:
        if forced or not subtitle_path or not downloaded_lang:
            return
        try:
            from media_sources.translation import queue_missing_translations

            return queue_missing_translations(source, downloaded_path=subtitle_path, downloaded_language=downloaded_lang,
                                              score=source_score_percent)
        except Exception:
            logging.exception('BAZARR could not queue a translation for source item %s', source.item_id)
            return

    availability = translation_available()
    if not availability.available:
        logging.debug('BAZARR auto-translate skipped after this download: %s', availability.reason)
        return
    if media_type == 'sports':
        from sportarr.profile_hooks import queue_translations
        if sports_operation is None:
            raise ValueError('Sports profile processing requires its captured operation')
        return queue_translations(sports_operation, subtitle_path, downloaded_lang,
                                  source_score_percent, forced, cancel)
    try:
        from app.database import get_profile_id, get_profiles_list
        from subtitles.tools.subsync_engines import capture_subtitle_versions
        from subtitles.tools.translate.core.translator_utils import translated_destination_path
        from subtitles.tools.translate.main import translate_subtitles_file
        from subtitles.download import check_missing_languages
        from subtitles.wanted.utils import source_wait_enabled
        from app.database import (TableEpisodes, TableShows, TableMovies,
                                  database, select)

        if not subtitle_path or not downloaded_lang:
            return

        if forced:
            return

        # Fetch the episode/movie row that postprocess_subtitles dereferences
        # for plex/jellyfin refresh (sonarrSeriesId, imdbId, season, episode,
        # tvdbId for episodes; imdbId, tmdbId for movies). Passing None here
        # crashed the translation job during post-processing.
        translation_metadata = None
        profile_id = None
        if media_type == 'series' and episode_id:
            metadata_query = (
                select(TableEpisodes.sonarrSeriesId,
                       TableEpisodes.season,
                       TableEpisodes.episode,
                       TableShows.imdbId,
                       TableShows.tvdbId,
                       TableShows.profileId)
                .select_from(TableEpisodes)
                .join(TableShows, TableShows.id == TableEpisodes.series_id)
                .where(TableEpisodes.sonarrEpisodeId == episode_id)
            )
            if arr_instance_id is not None:
                metadata_query = metadata_query.where(TableEpisodes.arr_instance_id == arr_instance_id)
            translation_metadata = database.execute(metadata_query).first()
            if translation_metadata:
                profile_id = translation_metadata.profileId
        elif media_type == 'series' and series_id:
            profile_query = select(TableShows.profileId).where(TableShows.sonarrSeriesId == series_id)
            if arr_instance_id is not None:
                profile_query = profile_query.where(TableShows.arr_instance_id == arr_instance_id)
            profile_data = database.execute(profile_query).first()
            if profile_data:
                profile_id = profile_data.profileId
        elif media_type in ('movie', 'movies') and radarr_id:
            metadata_query = (
                select(TableMovies.imdbId,
                       TableMovies.tmdbId,
                       TableMovies.profileId)
                .where(TableMovies.radarrId == radarr_id)
            )
            if arr_instance_id is not None:
                metadata_query = metadata_query.where(TableMovies.arr_instance_id == arr_instance_id)
            translation_metadata = database.execute(metadata_query).first()
            if translation_metadata:
                profile_id = translation_metadata.profileId

        if not profile_id:
            if arr_instance_id is not None:
                return
            if media_type == 'series' and episode_id:
                profile_id = get_profile_id(episode_id=episode_id)
            elif media_type == 'series' and series_id:
                profile_id = get_profile_id(series_id=series_id)
            else:
                profile_id = get_profile_id(movie_id=radarr_id)

        if not profile_id:
            return

        profile = get_profiles_list(profile_id=profile_id)
        if not profile:
            return

        translation_targets = [
            item for item in profile.get('items', [])
            if item.get('translate_from') == downloaded_lang
            and item.get('language') != downloaded_lang
        ]
        if not translation_targets:
            return

        min_score = settings.translator.min_source_score
        if source_score_percent is not None and source_score_percent < min_score:
            logging.info(
                'BAZARR auto-translate skipped: source score %.1f%% '
                'below threshold %.1f%% for %s',
                source_score_percent, min_score, video_path,
            )
            return

        # This trigger runs right after the save, so the source arrived just now and
        # is always inside the wait. The file's own time is not consulted: a file
        # system whose clock runs behind this one would date it in the past. The
        # next wanted scan measures the wait from the history instead.
        if source_wait_enabled():
            logging.info(
                'BAZARR auto-translate skipped: translator.min_source_wait_minutes holds a '
                'just-saved source subtitle for %s',
                video_path,
            )
            return

        # Hoisted out of the loop: check_missing_languages is independent of the
        # profile item being considered, so calling it once per profile item
        # (potentially N database/indexer queries) is wasteful. Compute the
        # missing-codes set once and reuse for every item.
        missing = check_missing_languages(path=video_path, media_type=media_type)
        missing_codes = set()
        for lang_obj in missing or []:
            try:
                code2 = alpha2_from_alpha3(lang_obj.alpha3)
            except Exception:
                code2 = None
            if not code2:
                continue
            if getattr(lang_obj, 'hi', False):
                missing_codes.add(f'{code2}:hi')
            elif getattr(lang_obj, 'forced', False):
                missing_codes.add(f'{code2}:forced')
            else:
                missing_codes.add(code2)

        for item in translation_targets:
            target_lang = item.get('language')

            target_code = profile_item_language_code(item)
            if target_code not in missing_codes:
                logging.debug(
                    'BAZARR auto-translate skipped: %s already satisfied for %s',
                    target_code, video_path,
                )
                continue

            item_forced = item.get('forced') == 'True'
            item_hi = item.get('hi') == 'True'
            destination = translated_destination_path(video_path, target_lang, item_forced, item_hi)
            expected_destination_versions = capture_subtitle_versions(video_path, (destination,))
            # The capture holds the media write lock, so this answers for the
            # instant it recorded: a subtitle already at the destination is the
            # provider's, landed after the last index pass, and the better
            # track. The missing list is the indexer's view and does not know
            # it yet; a translation would replace it.
            if expected_destination_versions[0].version is not None:
                logging.info(
                    'BAZARR auto-translate skipped: %s is already on disk for %s',
                    target_code, video_path,
                )
                continue
            logging.info(
                'BAZARR auto-translate queuing %s -> %s for %s',
                downloaded_lang, target_lang, video_path,
            )
            translate_media_type = 'episode' if media_type == 'series' else 'movies'
            translate_subtitles_file(
                video_path=video_path,
                source_srt_file=subtitle_path,
                from_lang=downloaded_lang,
                to_lang=target_lang,
                forced=item_forced,
                hi=item_hi,
                media_type=translate_media_type,
                sonarr_series_id=series_id,
                sonarr_episode_id=episode_id,
                radarr_id=radarr_id,
                metadata=translation_metadata,
                arr_instance_id=arr_instance_id,
                # The queueing sighting: a subtitle that lands here before the
                # job writes is the provider's, and the job refuses to replace
                # it (see translate_subtitles_file).
                expected_destination_versions=expected_destination_versions,
            )
    except Exception:
        logging.exception('BAZARR error in _trigger_auto_translation')


def _trigger_combine(video_path, media_type, radarr_id, series_id, episode_id,
                     arr_instance_id=None, sports_operation=None, cancel=None, source=None):
    """After a subtitle download/upgrade/translate completes, try to build or
    rebuild the combined subtitle file for the video's profile rule. Best-effort:
    never raises, never blocks the caller."""
    if media_type == 'sports':
        return try_combine_for_video(video_path, media_type, sports_operation=sports_operation, cancel=cancel)
    try:
        try_combine_for_video(
            video_path=video_path,
            media_type=media_type,
            radarr_id=radarr_id,
            sonarr_series_id=series_id,
            sonarr_episode_id=episode_id,
            arr_instance_id=arr_instance_id,
            **({'source': source} if source is not None else {}),
        )
    except Exception:
        logging.exception("BAZARR error in _trigger_combine")


def _postprocessing_config(media_type, arr_instance_id):
    """Resolve the post-processing settings for a download, honouring the owning
    instance's per-instance overrides (#227) with global fallback. The threshold
    is coerced to int because the global value may be stored as a string."""
    from arr_instances.resolution import resolve_subtitle_setting as _resolve
    use_pp = _resolve(arr_instance_id, "general.use_postprocessing",
                      settings.general.use_postprocessing)
    cmd = _resolve(arr_instance_id, "general.postprocessing_cmd",
                   settings.general.postprocessing_cmd)
    if media_type == 'series':
        use_threshold = _resolve(arr_instance_id, "general.use_postprocessing_threshold",
                                 settings.general.use_postprocessing_threshold)
        threshold = int(_resolve(arr_instance_id, "general.postprocessing_threshold",
                                 settings.general.postprocessing_threshold))
    else:
        # Movies AND sports. Sports deliberately shares the movie threshold
        # rather than owning a key of its own: it is scored on the movie scale
        # throughout (MAX_SCORES["movie"], a minimum_score defaulting to 70), so
        # a percentage of that scale means exactly the same thing for both. This
        # used to be an unremarked fall-through, which read like an oversight.
        use_threshold = _resolve(arr_instance_id, "general.use_postprocessing_threshold_movie",
                                 settings.general.use_postprocessing_threshold_movie)
        threshold = int(_resolve(arr_instance_id, "general.postprocessing_threshold_movie",
                                 settings.general.postprocessing_threshold_movie))
    return use_pp, cmd, use_threshold, threshold


def describe_subtitle_download(subtitle, media_type, video_path, subtitles_path, max_score, *,
                               is_upgrade=False, is_manual=False, source_indexed=False, published_file_version=None):
    """Describe a selected subtitle without running postprocessing."""
    language_code3 = _get_download_code3(subtitle)
    downloaded_language = language_from_alpha3(language_code3)
    if subtitle.language.hi:
        modifier_string = " HI"
    elif subtitle.language.forced:
        modifier_string = " forced"
    else:
        modifier_string = ""
    if is_upgrade:
        action = "upgraded"
    elif is_manual:
        action = "manually downloaded"
    else:
        action = "downloaded"

    percent_score = round(subtitle.score * 100 / max_score, 2)
    is_mt = is_third_party_machine_translated(subtitle)
    is_ai = is_third_party_ai_translated(subtitle)
    if is_mt:
        origin_label = " machine-translated"
    elif is_ai:
        origin_label = " AI-translated"
    else:
        origin_label = ""
    message = (f"{downloaded_language}{modifier_string}{origin_label} subtitles {action} from {subtitle.provider_name} "
               f"with a score of {percent_score}%.")
    return ProcessSubtitlesResult(
        message=message, reversed_path=video_path, downloaded_language_code2=alpha2_from_alpha3(language_code3),
        downloaded_provider=subtitle.provider_name, score=subtitle.score, forced=subtitle.language.forced,
        subtitle_id=subtitle.id, reversed_subtitles_path=subtitles_path, hearing_impaired=subtitle.language.hi,
        matched=list(subtitle.matches or []), not_matched=_get_not_matched(subtitle, media_type),
        ai_translated=getattr(subtitle, "ai_translated", False) is True,
        machine_translated=is_mt, source_indexed=source_indexed,
        published_file_version=published_file_version)


def process_subtitle(subtitle, media_type, audio_language, path, max_score, is_upgrade=False, is_manual=False,
                     job_id=None, arr_instance_id=None, *,
                     context=None, validate=None, cancel=None, publication_guard=None, auto_translate=True,
                     source=None, published_file_version=None, source_upgrade_history_id=None,
                     run_post_download_hooks: bool = True) -> ProcessSubtitlesResult | None:
    if media_type == 'sports' and (context is None or validate is None or publication_guard is None):
        raise ValueError('Sports processing requires its owned publication guard')
    if context is not None and media_type != 'sports':
        raise ValueError('Sports context requires sports media type')
    if source is not None and context is not None:
        raise ValueError('A source item cannot be combined with a sports context')
    # What the media servers hear about a write. A source sports event is scored as a movie and published as sports.
    publication_type = media_type if source is None else source.publication_type
    downloaded_provider = subtitle.provider_name
    uploader = subtitle.uploader
    release_info = subtitle.release_info
    downloaded_language_code3 = _get_download_code3(subtitle)
    downloaded_language = language_from_alpha3(downloaded_language_code3)
    downloaded_language_code2 = alpha2_from_alpha3(downloaded_language_code3)
    audio_language_code2 = alpha2_from_language(audio_language)
    audio_language_code3 = alpha3_from_language(audio_language)
    downloaded_path = subtitle.storage_path
    subtitle_id = subtitle.id
    percent_score = round(subtitle.score * 100 / max_score, 2)
    logging.debug(f'BAZARR Subtitles file saved to disk: {downloaded_path}')  # noqa: G004

    def processed_result(video_path, subtitles_path, *, source_indexed=False):
        return describe_subtitle_download(subtitle, media_type, video_path, subtitles_path, max_score,
                                          is_upgrade=is_upgrade, is_manual=is_manual, source_indexed=source_indexed,
                                          published_file_version=published_file_version)

    sync_checker = _defaul_sync_checker
    logging.debug("Sync checker: %s", sync_checker)

    if source is not None:
        # A media source item. The search that got here may have outlived its item, so it is resolved again by id.
        from media_sources.context import SourceItemGone, resolve_item
        try:
            current_source = resolve_item(source.item_id)
        except SourceItemGone:
            logging.info('BAZARR source item %s was deleted while its subtitles were being fetched; the file '
                         'was kept: %s', source.item_id, downloaded_path)
            return processed_result(path, downloaded_path)
        if (not source.same_item(current_source) or current_source.path != path
                or current_source.source_id != source.source_id or current_source.library_id != source.library_id):
            logging.info('BAZARR source item %s moved while its subtitles were being fetched; the file '
                         'was kept: %s', source.item_id, downloaded_path)
            return processed_result(path, downloaded_path)
        if source.wanted_file_stamp is not None:
            current_source = replace(current_source, wanted_file_stamp=source.wanted_file_stamp)
        series_id = None
        episode_id = None
        owner_instance_id = None
        if published_file_version is not None and sync_checker(subtitle) is True:
            from .sync import sync_subtitles

            original_version = published_file_version

            def carry_overwrite_version(version):
                nonlocal published_file_version
                published_file_version = version

            sync_subtitles(video_path=path, srt_path=downloaded_path, forced=subtitle.language.forced,
                           hi=subtitle.language.hi, srt_lang=downloaded_language_code2,
                           percent_score=percent_score, job_id=job_id, owns_job_progress=False,
                           track_job_progress=job_id is not None, publication_operation='download',
                           source=current_source, expected_source_version=published_file_version,
                           on_overwrite_version=carry_overwrite_version)
            if (source_upgrade_history_id is not None and published_file_version is not None
                    and published_file_version != original_version):
                from media_sources.history import refresh_source_upgrade_history

                # Sync emits its own History event before returning. Keep the acquisition as the
                # latest file proof only while the exact verified overwrite still exists.
                with subtitle_write_locks(path, downloaded_path):
                    if regular_subtitle_version(downloaded_path) == published_file_version:
                        refresh_source_upgrade_history(current_source, downloaded_path, source_upgrade_history_id,
                                                       published_file_version=published_file_version)
    elif media_type == 'sports':
        # A subtitle write does not change Sportarr's video inventory, so
        # Sportarr is not asked to rescan. The save that called this reports
        # the final file to the media servers once it releases its locks,
        # which is after the sync and post-processing below, and holds what
        # the sync publishes until then.
        instance = validate()
        if path != context.mapped_path:
            raise ValueError('Sports subtitle path does not match its event')
        owner_instance_id = context.arr_instance_id
        series_id = ''
        episode_id = ''
        if sync_checker(subtitle) is True:
            from .sync import sync_subtitles
            sync_subtitles(video_path=path, srt_path=downloaded_path, forced=subtitle.language.forced,
                           hi=subtitle.language.hi, srt_lang=downloaded_language_code2, percent_score=percent_score,
                           job_id=job_id, arr_instance_id=context.arr_instance_id, owns_job_progress=False,
                           track_job_progress=job_id is not None, context=context, validate=validate, cancel=cancel,
                           publication_guard=publication_guard)
    elif media_type == 'series':
        episode_metadata = database.execute(scoped(
            select(TableShows.imdbId, TableShows.tvdbId, TableEpisodes.sonarrSeriesId,
                   TableEpisodes.sonarrEpisodeId, TableEpisodes.season, TableEpisodes.episode,
                   TableEpisodes.arr_instance_id)
                .join(TableShows)\
                .where(TableEpisodes.path == path_mappings.path_replace_reverse_instance(path, arr_instance_id, 'series')),
                TableEpisodes.arr_instance_id, arr_instance_id))\
            .first()
        if not episode_metadata:
            return
        series_id = episode_metadata.sonarrSeriesId
        episode_id = episode_metadata.sonarrEpisodeId
        owner_instance_id = episode_metadata.arr_instance_id

        if sync_checker(subtitle) is True:
            from .sync import sync_subtitles
            sync_subtitles(video_path=path, srt_path=downloaded_path,
                           forced=subtitle.language.forced,
                           hi=subtitle.language.hi,
                           srt_lang=downloaded_language_code2,
                           percent_score=percent_score,
                           sonarr_series_id=episode_metadata.sonarrSeriesId,
                           sonarr_episode_id=episode_metadata.sonarrEpisodeId,
                           job_id=job_id,
                           arr_instance_id=episode_metadata.arr_instance_id,
                           owns_job_progress=False, publication_operation='download')
    else:
        movie_metadata = database.execute(scoped(
            select(TableMovies.radarrId, TableMovies.imdbId, TableMovies.tmdbId, TableMovies.arr_instance_id)
                .where(TableMovies.path == path_mappings.path_replace_reverse_instance(path, arr_instance_id, 'movie')),
                TableMovies.arr_instance_id, arr_instance_id))\
            .first()
        if not movie_metadata:
            return
        series_id = ""
        episode_id = movie_metadata.radarrId
        owner_instance_id = movie_metadata.arr_instance_id

        if sync_checker(subtitle) is True:
            from .sync import sync_subtitles
            sync_subtitles(video_path=path, srt_path=downloaded_path,
                           forced=subtitle.language.forced,
                           hi=subtitle.language.hi,
                           srt_lang=downloaded_language_code2,
                           percent_score=percent_score,
                           radarr_id=movie_metadata.radarrId,
                           job_id=job_id,
                           arr_instance_id=movie_metadata.arr_instance_id,
                           owns_job_progress=False, publication_operation='download')

    if media_type == 'sports' and validate is not None:
        validate()
    use_postprocessing, postprocessing_cmd, use_pp_threshold, pp_threshold = _postprocessing_config(
        media_type, owner_instance_id)
    if use_postprocessing is True:
        def command_for_subtitle(subtitle_path):
            return pp_replace(postprocessing_cmd, path, subtitle_path, downloaded_language, downloaded_language_code2,
                              downloaded_language_code3, audio_language, audio_language_code2, audio_language_code3,
                              percent_score, subtitle_id, downloaded_provider, uploader, release_info, series_id,
                              episode_id)
        try:
            command = command_for_subtitle(downloaded_path)
        except ValueError as exc:
            logging.error('BAZARR invalid post-processing command: %s', exc)
            command = None

        if command is not None and (not use_pp_threshold or (use_pp_threshold and percent_score < pp_threshold)):
            logging.debug(f"BAZARR Using post-processing command: {command}")  # noqa: G004
            if publication_guard is not None:
                # Sports stages its own write under the owned publication guard,
                # which takes the same locks internally; nesting the block below
                # around it would acquire them twice.
                postprocessing(command, path, subtitle_path=downloaded_path,
                               publication_guard=publication_guard,
                               command_builder=command_for_subtitle)
                set_chmod(subtitles_path=downloaded_path)
            else:
                destination = os.path.join(get_target_folder(path, create=False) or os.path.dirname(path), '.destination')
                lock_paths = (path, destination, downloaded_path)
                # Match the command's complete lock set before observing any bytes.
                with subtitle_write_locks(path, *lock_paths):
                    if source is not None and (published_file_version is None
                                               or regular_subtitle_version(downloaded_path) != published_file_version):
                        logging.info('BAZARR skipped post-processing because the downloaded subtitle changed: %s',
                                     downloaded_path)
                    else:
                        if source is not None:
                            # A command given the live path cannot attest which file it leaves there.
                            published_file_version = None
                        with observe_subtitle_change(publication_type, path, downloaded_path, 'download',
                                                     owner_instance_id,
                                                     **({'source': current_source} if source is not None else {})):
                            previous = regular_subtitle_version(downloaded_path) if source_upgrade_history_id else None
                            postprocessing(command, path, subtitle_path=downloaded_path, lock_paths=lock_paths)
                            if previous is not None:
                                current = regular_subtitle_version(downloaded_path)
                                if current is not None and current != previous:
                                    from media_sources.history import refresh_source_upgrade_history

                                    refresh_source_upgrade_history(current_source, downloaded_path, source_upgrade_history_id)
                            set_chmod(subtitles_path=downloaded_path)
        elif command is not None:
            logging.debug(f"BAZARR post-processing skipped because subtitles score isn't below this "  # noqa: G004
                          f"threshold value: {pp_threshold}%")

    source_indexed = False
    if source is not None:
        # The stored path is already the Bazarr-visible one: nothing is mapped, in either direction, and no arr
        # is told to rescan.
        from media_sources.indexer import index_and_notify_item
        reversed_path = path
        reversed_subtitles_path = downloaded_path
        source_indexed = index_and_notify_item(current_source)
    elif media_type == 'sports':
        from utilities.path_mappings import apply_sports_mapping, read_sports_mappings
        if validate is not None:
            instance = validate()
        mappings = read_sports_mappings(instance.path_mappings)
        reversed_path = apply_sports_mapping(path, mappings, reverse=True)
        reversed_subtitles_path = apply_sports_mapping(downloaded_path, mappings, reverse=True)
    elif media_type == 'series':
        # Reverse-map through the owning instance's path_mappings (#156) now that
        # the owner is known; None owner => global mapping, unchanged.
        reversed_path = path_mappings.path_replace_reverse_instance(
            path, episode_metadata.arr_instance_id, "series")
        reversed_subtitles_path = path_mappings.path_replace_reverse_instance(
            downloaded_path, episode_metadata.arr_instance_id, "series")
        # Route the rescan at the OWNING instance's Sonarr (#156); None owner =
        # default server (legacy single-instance), unchanged.
        notify_sonarr(episode_metadata.sonarrSeriesId,
                      arr_client=client_for_instance(database, episode_metadata.arr_instance_id, enabled_only=False))
        event_stream(type='series', action='update', payload=episode_metadata.sonarrSeriesId)
        event_stream(type='episode-wanted', action='delete',
                     payload=episode_metadata.sonarrEpisodeId)
        if settings.general.use_plex is True and settings.plex.set_episode_added is True:
            plex_set_episode_added_date_now(episode_metadata)

    else:
        reversed_path = path_mappings.path_replace_reverse_instance(
            path, movie_metadata.arr_instance_id, "movie")
        reversed_subtitles_path = path_mappings.path_replace_reverse_instance(
            downloaded_path, movie_metadata.arr_instance_id, "movie")
        notify_radarr(movie_metadata.radarrId,
                      arr_client=client_for_instance(database, movie_metadata.arr_instance_id, enabled_only=False))
        event_stream(type='movie-wanted', action='delete', payload=movie_metadata.radarrId)
        if settings.general.use_plex is True and settings.plex.set_movie_added is True:
            plex_set_movie_added_date_now(movie_metadata)

    # Call external webhook after all processing is complete if enabled
    call_external_webhook(
        subtitle_path=downloaded_path,
        media_path=path,
        language=downloaded_language,
        media_type=publication_type
    )

    if media_type != 'sports':
        radarr_id = movie_metadata.radarrId if source is None and media_type != 'series' else None
        source_kwargs = {'source': current_source} if source is not None else {}
        if run_post_download_hooks:
            from provider_hub.hooks.events import enqueue_post_download_events, serialize_file_version
            from subtitles.tools.subsync_engines import subtitle_source_version

            cur_src = source_kwargs.get('source')
            raw_item_id = (
                cur_src.item_id
                if cur_src is not None
                else (episode_id if media_type == 'series' else radarr_id)
            )
            enqueue_post_download_events(
                media_type='source' if source is not None else media_type,
                item_id=raw_item_id if isinstance(raw_item_id, int) and not isinstance(raw_item_id, bool) else None,
                subtitle_path=downloaded_path,
                language=str(downloaded_language_code2 or ''),
                hi=bool(subtitle.language.hi),
                forced=bool(subtitle.language.forced),
                provider=downloaded_provider,
                percent_score=percent_score,
                is_upgrade=bool(is_upgrade),
                is_manual=bool(is_manual),
                profile_id=getattr(cur_src, 'profile_id', None) if cur_src is not None else None,
                arr_instance_id=owner_instance_id,
                expected_file_version=published_file_version if source is not None else None,
                source_version=serialize_file_version(subtitle_source_version(path)),
            )
        # Auto-translate: trigger translation to any profile language configured with translate_from.
        # A caller that downloads on purpose to replace a source it distrusts (the forced duplicate search)
        # turns it off, so the new file is not turned into translations of other languages.
        from provider_hub.traits import is_skip_auto_translate_provider

        if (
            auto_translate
            and not is_skip_auto_translate_provider(downloaded_provider)
            and not is_third_party_machine_translated(subtitle)
        ):
            _trigger_auto_translation(
                downloaded_lang=downloaded_language_code2,
                subtitle_path=downloaded_path,
                video_path=path,
                media_type=media_type,
                series_id=series_id if media_type == 'series' else None,
                episode_id=episode_id if media_type == 'series' else None,
                radarr_id=radarr_id,
                source_score_percent=percent_score,
                forced=subtitle.language.forced,
                arr_instance_id=owner_instance_id,
                **source_kwargs,
            )

        # Combined subtitle: if the profile defines a combine rule and all sources
        # are now on disk, build or refresh the combined file.
        _trigger_combine(
            video_path=path,
            media_type=media_type,
            radarr_id=radarr_id,
            series_id=series_id if media_type == 'series' else None,
            episode_id=episode_id if media_type == 'series' else None,
            arr_instance_id=owner_instance_id,
            **source_kwargs,
        )

    return processed_result(reversed_path, reversed_subtitles_path, source_indexed=source_indexed)


def _get_not_matched(subtitle, media_type):
    _, _, scores = _get_scores(media_type)

    if subtitle.matches and isinstance(subtitle.matches, set) and 'hash' not in subtitle.matches:
        return list(set(scores) - set(subtitle.matches))
    else:
        return []
