# coding=utf-8
# fmt: off

import os
import sys
import tempfile
import logging
from copy import deepcopy
from functools import partial
from media_servers.events import publication_callback
from arr_instances.resolution import scoped
import subliminal
import ast
from contextlib import ExitStack, contextmanager

from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from subzero.language import Language
from subliminal_patch.core import save_subtitles
from subtitles.tools.subsync_engines import (
    SubtitleDestinationChanged, SubtitleSourceChanged, _report_subtitle_publication, is_sync_engine_output,
    plan_sync_output_cleanup, regular_subtitle_version, subtitle_mutation,
    subtitle_source_version, subtitle_write_locks, sync_output_owner_is_unique, write_subtitle_file,
)
from subliminal_patch.core_persistent import download_best_subtitles

from app.config import settings
from app.database import TableEpisodes, TableMovies, database, select, get_profiles_list
from app.jobs_queue import JobCancelled, JobFailed
from utilities.path_mappings import path_mappings
from utilities.helper import force_unicode, get_subtitle_destination_folder, get_target_folder
from languages.get_languages import alpha3_from_alpha2, alpha3_from_language

from .mismatch import clear_mismatch_for_video, report_release_type_mismatch
from .pool import update_pools, _get_pool
from .utils import get_video, _get_lang_obj, _get_scores
from .processing import describe_subtitle_download, process_subtitle


class SourceMissingLanguagesUnavailable(OSError):
    """The source publication cannot verify whether the target language is missing."""


class SourceUpgradeHistoryFailed(JobFailed):
    """An upgrade lost the transaction needed to record its replacement."""


@update_pools
def generate_subtitles(path, languages, audio_language, sceneName, title, media_type, profile_id,
                       forced_minimum_score=None, is_upgrade=False, check_if_still_required=False,
                       previous_subtitles_to_delete=None, job_id=None, fallback_allowed=False,
                       arr_instance_id=None, source=None, auto_translate=True, source_wanted_stamp=None,
                       source_upgrade=None, source_wanted_deferred=None, human_only=False):
    if not languages:
        return None
    if human_only:
        fallback_allowed = False
        auto_translate = False

    video_version = subtitle_source_version(path) if source is not None else None
    if source is not None and video_version is None:
        return None

    # A media source item is described by its context. Its publication type is what the media servers hear
    # (a sports event publishes as sports although it is scored as a movie), and nothing here reads or writes
    # an arr row for it.
    publication_type = media_type if source is None else source.publication_type

    logging.debug(f'BAZARR Searching subtitles for this file: {path}')  # noqa: G004

    if settings.general.utf8_encode:
        os.environ["SZ_KEEP_ENCODING"] = ""
    else:
        os.environ["SZ_KEEP_ENCODING"] = "True"

    pool = _get_pool(media_type, profile_id) if source is None else _get_pool(media_type, profile_id, source=source)
    providers = pool.providers

    language_set = _get_language_obj(languages=languages)
    profile = get_profiles_list(profile_id=profile_id)
    if source is not None and profile is None:
        return None
    original_format = profile['originalFormat']
    wanted_profile = deepcopy(profile) if source_wanted_stamp is not None else None

    try:
        video_extra = {} if source is None else {'source': source}
        video = get_video(force_unicode(path), title, sceneName, providers=providers, media_type=media_type,
                          **video_extra)
    except ValueError as e:
        logging.exception(f'BAZARR Unable to get video object for {path}: {e}')  # noqa: G004
        return None

    if video:
        # The caller's value wins over the database refiner's, which reverses
        # the path through the global mapping and can miss the row of an
        # instance with a mapping of its own. A provider failure reports the
        # video's ids, and an exclusion the provider demands is recorded under
        # the instance they name.
        if arr_instance_id is not None:
            video.arr_instance_id = arr_instance_id
        minimum_score = settings.general.minimum_score
        minimum_score_movie = settings.general.minimum_score_movie
        if source is not None and source.kind == 'sports_event':
            # Scored as a movie, held to the sports minimum.
            minimum_score_movie = settings.general.minimum_score_sports
        min_score, max_score, scores = _get_scores(media_type, minimum_score_movie, minimum_score)

        from subtitles.tools.mods import get_subzero_mods
        subz_mods = get_subzero_mods(arr_instance_id)
        saved_any = False

        whisper_only = False
        if not providers and fallback_allowed and not is_upgrade and not forced_minimum_score:
            from . import whisper_runtime

            if whisper_runtime.whisper_availability().get("available"):
                whisper_only = True

        if providers or whisper_only:
            if providers and job_id:
                from app.jobs_queue import jobs_queue as _jq
                active_providers = [p for p in providers if p not in pool.discarded_providers]
                _provider_count = len(active_providers)

                def _on_provider(provider_name):
                    try:
                        idx = active_providers.index(provider_name) + 1
                    except ValueError:
                        idx = 0
                    _jq.update_job_progress(job_id=job_id,
                                            progress_message=f"Searching {provider_name} ({idx}/{_provider_count})")

                pool.provider_progress_callback = _on_provider

            if forced_minimum_score:
                min_score = int(forced_minimum_score)

            # Languages whose subtitle was downloaded. Their recorded release-type
            # mismatch is cleared once the file is actually on disk, not before:
            # save_subtitles can still fail, and clearing early would drop the
            # badge while the language is in fact still missing.
            languages_that_landed = []
            from provider_hub.capabilities import (
                host_search_context,
                was_transcriber_attempted,
            )
            from subtitles.language_profiles import (
                extract_profile_anime_prefs,
                get_profile_plugin_options,
            )

            profile_options = get_profile_plugin_options(profile)
            profile_anime_prefs = extract_profile_anime_prefs(profile)
            attempted_transcriber_keys: set[tuple[str, str]] = set()
            for language in language_set:
                hi_required = "force HI" if language.hi else "don't prefer"
                # The saver may adjust the provider's HI flag. Keep the originally requested variant.
                source_language = Language.rebuild(language) if source is not None else None
                # confirm if language is still missing or if cutoff has been reached
                if check_if_still_required and language not in (
                        check_missing_languages_source(source, stored=True) if source_wanted_stamp is not None
                        else check_missing_languages(path, media_type, arr_instance_id,
                                                     **({'source': source} if source is not None else {}))):
                    # cutoff has been reached
                    logging.debug(f"BAZARR this language ({parse_language_object(language)}) is ignored because cutoff "  # noqa: G004
                                  f"has been reached during this search.")
                    continue
                else:
                    # Every candidate this search scores lands in the sink,
                    # including the ones the download loop rejects. When the
                    # search comes back empty they are the only evidence of what
                    # the providers actually have, and looking at them costs no
                    # extra provider request.
                    candidate_sink = []
                    use_orig_fmt = original_format in (1, "1", "True", True)
                    extra_download_kwargs = {}
                    guards = []
                    if human_only:
                        from subtitles.provisional import (
                            provisional_human_only_candidate_guard,
                        )

                        guards.append(provisional_human_only_candidate_guard)
                    if any(profile_anime_prefs.values()):
                        from datetime import timedelta as _timedelta
                        from subtitles.anime_tracks import check_anime_candidate_guard

                        raw_duration = getattr(video, "duration", None)
                        dur_seconds = (
                            raw_duration.total_seconds()
                            if isinstance(raw_duration, _timedelta)
                            else (float(raw_duration) if isinstance(raw_duration, (int, float)) else None)
                        )

                        def _make_anime_guard(prefs, upgrade_flag, existing_path, forced_flag, dur, orig_fmt):
                            def _guard(sub, *, downloaded: bool = True) -> str | None:
                                return check_anime_candidate_guard(
                                    sub,
                                    prefs,
                                    is_upgrade=upgrade_flag,
                                    existing_subtitle_path=existing_path,
                                    target_forced=forced_flag,
                                    duration_seconds=dur,
                                    downloaded=downloaded,
                                    use_original_format=orig_fmt,
                                )

                            return _guard

                        guards.append(
                            _make_anime_guard(
                                profile_anime_prefs,
                                bool(is_upgrade),
                                previous_subtitles_to_delete,
                                bool(getattr(language, "forced", False)),
                                dur_seconds,
                                use_orig_fmt,
                            )
                        )
                    if guards:
                        def _make_combined_guard(guard_list):
                            def _combined(sub, *, downloaded: bool = True) -> str | None:
                                for guard_fn in guard_list:
                                    reason = guard_fn(sub, downloaded=downloaded)
                                    if reason:
                                        return reason
                                return None

                            return _combined

                        extra_download_kwargs["candidate_guard"] = _make_combined_guard(
                            guards
                        )
                    if providers:
                        try:
                            with host_search_context(
                                is_upgrade=bool(is_upgrade),
                                job_id=job_id,
                                attempted_transcriber_keys=attempted_transcriber_keys,
                                profile_id=profile_id,
                                profile_options=profile_options,
                                profile_anime_prefs=profile_anime_prefs,
                                target_language=language,
                            ):
                                downloaded_subtitles = download_best_subtitles(videos={video},
                                                                               languages={language},
                                                                               pool_instance=pool,
                                                                               min_score=int(min_score),
                                                                               hearing_impaired=hi_required,  # pyright: ignore[reportArgumentType]
                                                                               use_original_format=use_orig_fmt,
                                                                               use_provider_priority=settings.general.use_provider_priority,
                                                                               fallback_allowed=fallback_allowed,
                                                                               candidate_sink=candidate_sink,
                                                                               **extra_download_kwargs)
                        except Exception as e:
                            if isinstance(e, JobCancelled) and e.job_id == job_id:
                                # The provider callback raised through the pool
                                # because Stop was pressed on this job. That is
                                # not a download failure, and swallowing it here
                                # would run every remaining language and episode
                                # of a stopped search. The pool is shared between
                                # the jobs of a profile, so a different job's stop
                                # arrives here as well; it keeps the handling
                                # below, one failed episode.
                                raise
                            logging.exception(f'BAZARR Error downloading Subtitles for this file {path}: {repr(e)}')  # noqa: G004
                            return None
                    else:
                        downloaded_subtitles = {}

                    if (
                        not downloaded_subtitles.get(video)
                        and fallback_allowed
                        and not is_upgrade
                        and not forced_minimum_score
                        and not getattr(language, "forced", False)
                        and not was_transcriber_attempted(attempted_transcriber_keys, path, language)
                    ):
                        from .manual import _JobStop
                        from .whisper import whisper_fallback_subtitle

                        whisper_audio_langs = None
                        if audio_language and audio_language != "None":
                            audio_code = alpha3_from_language(audio_language) or audio_language
                            whisper_audio_langs = [audio_code]
                        whisper_subs = whisper_fallback_subtitle(
                            video,
                            language,
                            audio_languages=whisper_audio_langs,
                            cancel=_JobStop(job_id) if job_id else None,
                        )
                        if whisper_subs:
                            downloaded_subtitles[video] = whisper_subs

                    # An upgrade search raises the minimum above the score of
                    # the subtitle the user already has, so every candidate is
                    # "rejected" by construction and nothing is actually
                    # missing. Reporting a mismatch there would be pure noise.
                    if not downloaded_subtitles.get(video) and providers and not is_upgrade \
                            and not forced_minimum_score and source is None:
                        try:
                            report_release_type_mismatch(video, media_type, language,
                                                         candidate_sink, int(min_score),
                                                         arr_instance_id=arr_instance_id)
                        except Exception:
                            # A report must never cost the user a search.
                            logging.exception('BAZARR Error checking for a release type '
                                              'mismatch for this file %s', path)
                    elif downloaded_subtitles.get(video):
                        # Only remembered here. The record is cleared after the
                        # file is actually on disk: save_subtitles can fail on
                        # permissions or a full filesystem, and clearing first
                        # would drop the badge and the once-only record while
                        # the language is still missing.
                        languages_that_landed.append((video, language))

                    if not downloaded_subtitles.get(video) and not is_upgrade and not forced_minimum_score:
                        try:
                            from provider_hub.hooks.events import emit_plugin_event

                            emit_plugin_event(
                                "subtitle_missing",
                                {
                                    "media_type": "source" if source is not None else ("episode" if media_type == "series" else media_type),
                                    "id": source.item_id if source is not None else None,
                                    "video_path": path,
                                    "language": getattr(language, "alpha3", None) or str(language),
                                    "hi": bool(getattr(language, "hi", False)),
                                    "forced": bool(getattr(language, "forced", False)),
                                    "profile_id": profile_id,
                                    "arr_instance_id": arr_instance_id,
                                    "attempted_transcriber_keys": set(attempted_transcriber_keys),
                                },
                            )
                        except Exception:
                            logging.debug("BAZARR Could not emit subtitle_missing event", exc_info=True)

                if downloaded_subtitles:
                    for video, subtitles in downloaded_subtitles.items():
                        if not subtitles:
                            continue

                        subtitle_formats = set()
                        for s in subtitles:
                            s.mods = subz_mods
                            subtitle_formats.add(s.format)

                        try:
                            destination_setting = (
                                _source_subtitle_destination_setting() if source is not None else None
                            )
                            if destination_setting is None:
                                fld = get_target_folder(path)
                                single = settings.general.single_language
                            else:
                                subfolder, custom_folder, single = destination_setting
                                fld = get_target_folder(path, destination_setting=(subfolder, custom_folder))
                            chmod = int(settings.general.chmod, 8) if not sys.platform.startswith(
                                'win') and settings.general.chmod_enabled else None
                            publish = publication_callback(publication_type, path, 'download', arr_instance_id,
                                                           **({'source': source} if source is not None else {}))
                            with subtitle_write_locks(path, os.path.join(fld or os.path.dirname(path), '.destination'),
                                                      previous_subtitles_to_delete or path):
                                written_paths = []
                                published_versions = {}
                                writer = partial(write_subtitle_file, path, written_paths=written_paths,
                                                 on_publish=publish)
                                writer_arg = 'write_subtitle'
                                upgrade_history = {}
                                owner_kwargs = {}
                                if source is not None:
                                    writer = partial(_write_source_download, path, source=source,
                                                     language=source_language, recheck_missing=check_if_still_required,
                                                     is_upgrade=is_upgrade, written_paths=written_paths,
                                                     on_publish=publish, wanted_stamp=source_wanted_stamp,
                                                     wanted_profile=wanted_profile, upgrade=source_upgrade,
                                                     video_version=video_version,
                                                     published_versions=published_versions, mode=chmod or None,
                                                     destination_setting=destination_setting,
                                                     wanted_deferred=source_wanted_deferred,
                                                     upgrade_history=upgrade_history, max_score=max_score)
                                    writer_arg = 'write_selected_subtitle'
                                    if is_upgrade and source_upgrade is None:
                                        from media_sources.indexer import SourcePublicationOwnerIndex

                                        owner_kwargs['ownership_index'] = SourcePublicationOwnerIndex()
                                saved_subtitles = save_subtitles(video.original_path, subtitles,
                                                                 single=single,
                                                                 tags=None,  # fixme
                                                                 m49_language_tag=bool(getattr(settings.general, "use_m49_language_tag", False)),
                                                                 directory=fld,
                                                                 chmod=chmod if source is None else None,
                                                                 formats=subtitle_formats,
                                                                 path_decoder=force_unicode,
                                                                 **{writer_arg: writer})
                                written_subtitles = [saved for saved in saved_subtitles if saved.storage_path in written_paths]
                                if (
                                    previous_subtitles_to_delete is not None
                                    and _should_remove_superseded_subtitle(
                                        is_upgrade=is_upgrade,
                                        source_upgrade=source_upgrade,
                                        previous_path=previous_subtitles_to_delete,
                                        written_paths=written_paths,
                                        written_subtitles=written_subtitles,
                                    )
                                ):
                                    try:
                                        with subtitle_mutation(path, previous_subtitles_to_delete, **owner_kwargs):
                                            from subtitles.tools.trash import (
                                                archive_subtitle_to_trash,
                                                discard_archived_entry,
                                            )

                                            if source is not None:
                                                trash_media_type = (
                                                    "source_sports"
                                                    if source.kind == "sports_event"
                                                    else f"source_{source.media_type}"
                                                )
                                                trash_original = previous_subtitles_to_delete
                                                trash_media = path
                                                trash_owner = {"source_item_id": source.item_id}
                                            elif media_type == "series":
                                                trash_media_type = "series"
                                                trash_original = path_mappings.path_replace_reverse_instance(
                                                    previous_subtitles_to_delete, arr_instance_id, "series"
                                                )
                                                trash_media = path_mappings.path_replace_reverse_instance(
                                                    path, arr_instance_id, "series"
                                                )
                                                trash_owner = {
                                                    "arr_instance_id": arr_instance_id,
                                                    "sonarr_series_id": getattr(video, "sonarrSeriesId", None),
                                                    "sonarr_episode_id": getattr(video, "sonarrEpisodeId", None),
                                                }
                                            elif media_type == "sports":
                                                trash_media_type = "sports"
                                                trash_original = path_mappings.path_replace_reverse_instance(
                                                    previous_subtitles_to_delete, arr_instance_id, "sports"
                                                )
                                                trash_media = path_mappings.path_replace_reverse_instance(
                                                    path, arr_instance_id, "sports"
                                                )
                                                sports_event_id = getattr(video, "sportsEventId", None)
                                                if sports_event_id is None and trash_media:
                                                    try:
                                                        from app.database import TableSportsEvents

                                                        sports_event_id = database.execute(
                                                            scoped(
                                                                select(TableSportsEvents.id).where(
                                                                    TableSportsEvents.path == str(trash_media)
                                                                ),
                                                                TableSportsEvents.arr_instance_id,
                                                                arr_instance_id,
                                                            )
                                                        ).scalar_one_or_none()
                                                    except Exception:
                                                        sports_event_id = None
                                                trash_owner = {
                                                    "arr_instance_id": arr_instance_id,
                                                    "sports_event_id": sports_event_id,
                                                }
                                            else:
                                                trash_media_type = "movie"
                                                trash_original = path_mappings.path_replace_reverse_instance(
                                                    previous_subtitles_to_delete, arr_instance_id, "movie"
                                                )
                                                trash_media = path_mappings.path_replace_reverse_instance(
                                                    path, arr_instance_id, "movie"
                                                )
                                                trash_owner = {
                                                    "arr_instance_id": arr_instance_id,
                                                    "radarr_id": getattr(video, "radarrId", None),
                                                }
                                            matched_sub = (
                                                written_subtitles[0]
                                                if written_subtitles
                                                else (subtitles[0] if subtitles else None)
                                            )
                                            matched_lang = getattr(matched_sub, "language", None)
                                            if matched_lang is not None:
                                                from languages.get_languages import alpha2_from_alpha3

                                                alpha3_val = getattr(matched_lang, "alpha3", None) or str(matched_lang)
                                                lang_code = alpha2_from_alpha3(alpha3_val) or str(
                                                    getattr(matched_lang, "alpha2", None) or alpha3_val
                                                )
                                                is_hi = bool(getattr(matched_lang, "hi", False))
                                                is_forced = bool(getattr(matched_lang, "forced", False))
                                            else:
                                                first_lang = languages[0] if languages else ("", False, False)
                                                lang_code = (
                                                    first_lang[0]
                                                    if isinstance(first_lang, (tuple, list))
                                                    else str(first_lang)
                                                )
                                                is_hi = (
                                                    bool(first_lang[1])
                                                    if isinstance(first_lang, (tuple, list)) and len(first_lang) > 1
                                                    else False
                                                )
                                                is_forced = (
                                                    bool(first_lang[2])
                                                    if isinstance(first_lang, (tuple, list)) and len(first_lang) > 2
                                                    else False
                                                )
                                            trash_id = archive_subtitle_to_trash(
                                                previous_subtitles_to_delete,
                                                media_path=str(trash_media or path),
                                                original_path=str(trash_original or previous_subtitles_to_delete),
                                                media_type=trash_media_type,
                                                language=lang_code,
                                                forced=is_forced,
                                                hi=is_hi,
                                                action_type="upgrade_replace",
                                                **trash_owner,
                                            )
                                            try:
                                                os.remove(previous_subtitles_to_delete)
                                            except OSError:
                                                discard_archived_entry(trash_id)
                                                raise
                                            publish(previous_subtitles_to_delete)
                                    except OSError:
                                        logging.exception('BAZARR unable to remove superseded subtitle: %s',
                                                          previous_subtitles_to_delete)
                                saved_subtitles = written_subtitles

                        except (SourceMissingLanguagesUnavailable, SourceUpgradeHistoryFailed):
                            # Unverified source admission or an unavailable History write must fail the job.
                            raise
                        except Exception as e:
                            logging.exception(
                                f'BAZARR Error saving Subtitles file to disk for this file {path}: {repr(e)}')  # noqa: G004
                            pass
                        else:
                            saved_any = True
                            # Only for a subtitle that really reached disk.
                            # save_subtitles returns normally without writing
                            # anything when get_modified_content yields nothing:
                            # it logs and still appends the subtitle to its
                            # result, so its return value is not evidence of a
                            # file. storage_path is set where the write happens.
                            # The file, not the attribute: save_subtitles sets
                            # storage_path before it writes, so a subtitle whose
                            # content came back empty still carries a path to a
                            # file that was never created.
                            written = {str(getattr(saved, 'language', None))
                                       for saved in saved_subtitles
                                       if getattr(saved, 'storage_path', None)
                                       and os.path.isfile(saved.storage_path)}
                            for landed_video, landed_language in languages_that_landed:
                                if str(landed_language) not in written or source is not None:
                                    # The release-type mismatch detector resolves an item by path in the arr
                                    # tables, so it never runs for a source item.
                                    continue
                                clear_mismatch_for_video(landed_video, media_type, landed_language,
                                                         arr_instance_id=arr_instance_id)
                            languages_that_landed = []
                            for subtitle in saved_subtitles:
                                _retain_hash_match_fields(subtitle)
                                processed_subtitle = process_subtitle(subtitle=subtitle, media_type=media_type,
                                                                      audio_language=audio_language,
                                                                      is_upgrade=is_upgrade, is_manual=False,
                                                                      path=path, max_score=max_score, job_id=job_id,
                                                                      arr_instance_id=arr_instance_id,
                                                                      **({} if source is None else {
                                                                          'source': source,
                                                                          'published_file_version': published_versions.get(
                                                                              subtitle.storage_path),
                                                                      }),
                                                                      **({'source_upgrade_history_id':
                                                                          upgrade_history[subtitle.storage_path]}
                                                                         if source_upgrade is not None else {}),
                                                                      **({} if auto_translate else {'auto_translate': False}))
                                if not processed_subtitle:
                                    logging.debug(f"BAZARR unable to process this subtitles: {subtitle}")  # noqa: G004
                                    continue
                                from subtitles.provisional import (
                                    clear_provisional_on_human_save,
                                )

                                clear_provisional_on_human_save(
                                    media_type="source" if source is not None else media_type,
                                    source_item_id=source.item_id if source is not None else None,
                                    video_path=getattr(processed_subtitle, "path", None),
                                    subtitle_path=getattr(processed_subtitle, "subs_path", None),
                                    language=getattr(processed_subtitle, "language_code", None),
                                    provider=getattr(processed_subtitle, "provider", None)
                                    or getattr(subtitle, "provider_name", None),
                                    machine_translated=bool(
                                        getattr(subtitle, "machine_translated", False)
                                    ),
                                    arr_instance_id=arr_instance_id,
                                )
                                yield processed_subtitle
        else:
            logging.info("BAZARR All providers are throttled")
            return None

        if not saved_any:
            logging.debug(f'BAZARR No Subtitles were found for this file: {path}')  # noqa: G004
            return None

    subliminal.region.backend.sync()

    logging.debug(f'BAZARR Ended searching Subtitles for file: {path}')  # noqa: G004


def _get_language_obj(languages):
    language_set = set()

    if not isinstance(languages, (set, list)):
        languages = [languages]

    for language in languages:
        lang, hi_item, forced_item = language

        # Always use alpha2 in API Request
        lang = alpha3_from_alpha2(lang)

        lang_obj = _get_lang_obj(lang)

        if forced_item == "True":
            lang_obj = Language.rebuild(lang_obj, forced=True)
        if hi_item == "True":
            lang_obj = Language.rebuild(lang_obj, hi=True)

        language_set.add(lang_obj)

    return language_set


def _is_forced_subtitle_path(path):
    return os.path.splitext(os.path.splitext(path)[0])[1].lower() == '.forced'


def _should_remove_superseded_subtitle(*, is_upgrade, source_upgrade, previous_path, written_paths, written_subtitles):
    """Decide whether an arr upgrade should delete the previous subtitle file.

    A file tagged ``.forced`` is never deleted by a non-forced replacement so an upgrade cannot
    swap a forced subtitle for a normal one and trigger a download loop.
    """
    if not (is_upgrade and source_upgrade is None and previous_path and written_paths):
        return False
    if os.path.normcase(os.path.realpath(previous_path)) in {
            os.path.normcase(os.path.realpath(written)) for written in written_paths}:
        return False
    if _is_forced_subtitle_path(previous_path) and not any(
            getattr(getattr(subtitle, 'language', None), 'forced', False) for subtitle in written_subtitles):
        return False
    return True


def _retain_hash_match_fields(subtitle):
    if "hash" in subtitle.matches:
        subtitle.matches = {match for match in subtitle.matches if match in ("hash", "hearing_impaired")}


def _wanted_source_can_publish(source, language, stamp, profile, *, target=None):
    """Recheck the item and destination after the provider, under the subtitle write lock."""
    from media_sources import repository
    from media_sources.analysis import local_content_stamp
    from media_sources.db import handle
    from media_sources.translation import wanted_missing_language_candidates
    from media_sources.wanted import arr_claim_blocks_wanted, wanted_items

    if local_content_stamp(source.path) != stamp or get_profiles_list(profile_id=source.profile_id) != profile:
        return False
    items = repository.Items.c
    live = handle(target).execute(wanted_items(
        items.missing_subtitles, items.failed_attempts, items.subtitles, items.audio_language,
        kind=source.kind, profile_id=source.profile_id).where(
            items.id == source.item_id, items.created_at == source.created_at, items.path == source.path,
            items.source_id == source.source_id, items.library_id == source.library_id)).first()
    if live is None or language not in _get_language_obj(
            languages=wanted_missing_language_candidates(live, source.profile_id, profile=profile)):
        return False
    return not arr_claim_blocks_wanted(source, target=target)


def check_missing_languages_source(source, *, stored=False, external_subtitles=None, target=None):
    from media_sources import repository
    from media_sources.translation import missing_language_candidates, wanted_missing_language_candidates

    if stored:
        item = repository.get_item(source.item_id, target)
        if item is None or not source.same_item(item) or item.path != source.path:
            return set()
        candidates = wanted_missing_language_candidates(item, source.profile_id)
    else:
        candidates = missing_language_candidates(source, external_subtitles=external_subtitles, target=target)
    return _get_language_obj(languages=candidates)


def _restore_upgrade_file(backup, path):
    from subtitles.new_subtitle import _restore_backup

    try:
        if not _restore_backup(backup, path):
            logging.error('BAZARR could not restore %s because the path is occupied. Kept %s', path, backup)
    except OSError:
        logging.exception('BAZARR could not restore %s from %s', path, backup)


@contextmanager
def _preserve_source_subtitle(path, expected_version, *, retire, keep_backup):
    """Back up the old bytes until the transaction commits."""
    from subtitles.new_subtitle import _backup_for_replacement, _discard

    try:
        backup = _backup_for_replacement(path, expected_version=expected_version)
    except (OSError, SubtitleSourceChanged) as error:
        raise SubtitleDestinationChanged(f'Unable to back up the previous source subtitle: {error}') from error
    if backup is None:
        raise SubtitleDestinationChanged('The previous subtitle disappeared during publication')

    try:
        if regular_subtitle_version(path) != expected_version:
            raise SubtitleDestinationChanged('The previous subtitle changed during publication')
        if retire:
            os.remove(path)
    except OSError as error:
        _discard(backup)
        raise SubtitleDestinationChanged(f'Unable to retire the previous source subtitle: {error}') from error
    except BaseException:
        _discard(backup)
        raise

    try:
        yield
    except BaseException:
        if regular_subtitle_version(path) == expected_version:
            _discard(backup)
        else:
            _restore_upgrade_file(backup, path)
        raise
    else:
        if keep_backup():
            logging.warning('BAZARR retained the previous source subtitle at %s for History recovery', backup)
        else:
            _discard(backup)


@contextmanager
def _quarantine_upgrade_output(path, expected_version):
    """Keep a generated sibling recoverable until its replacement commits."""
    if regular_subtitle_version(path) != expected_version:
        raise SubtitleDestinationChanged('A generated subtitle changed during publication')
    fd, backup = tempfile.mkstemp(prefix=f'.bazarr-sync-obsolete-{path.name[:40]}-',
                                 suffix='.bak', dir=path.parent)
    os.close(fd)
    try:
        os.replace(path, backup)
    except BaseException:
        os.unlink(backup)
        raise
    try:
        yield
    except BaseException:
        _restore_upgrade_file(backup, path)
        raise


def _source_subtitle_destination_setting():
    return settings.general.subfolder, get_subtitle_destination_folder(), settings.general.single_language


def _write_source_download(video_path, destination, content, *, source, language, recheck_missing, is_upgrade,
                           written_paths, on_publish, wanted_stamp=None, wanted_profile=None, upgrade=None,
                           video_version=None, destination_setting=None, published_versions=None, mode=None,
                           selected_subtitle=None, wanted_deferred=None, upgrade_history=None, max_score=None):
    """Publish the actual provider-selected file only while its destination is still eligible."""
    from media_sources import repository
    from media_sources.indexer import SourcePublicationBusy, SourcePublicationOwnerIndex
    from media_sources.translation import prepare_source_sidecars
    from media_sources.wanted import arr_claim_blocks_wanted

    ownership_index = SourcePublicationOwnerIndex()
    old_path = upgrade.subtitles_path if upgrade is not None else None
    upgrade_history_id = None
    upgrade_file_version = None
    upgrade_commit_uncertain = False

    def record_upgrade_version(version):
        nonlocal upgrade_file_version
        upgrade_file_version = version

    same_destination = old_path is not None and os.path.normcase(os.path.realpath(old_path)) == (
        os.path.normcase(os.path.realpath(destination)))
    old_is_forced = old_path is not None and _is_forced_subtitle_path(old_path)
    replacement_is_forced = bool(getattr(getattr(selected_subtitle, 'language', None), 'forced', False))
    remove_previous = (
        old_path is not None
        and not same_destination
        and not (old_is_forced and not replacement_is_forced)
    )
    registry_destination = destination
    if old_path is not None and os.path.dirname(old_path) != os.path.dirname(video_path):
        registry_destination = old_path
    release = None
    if selected_subtitle is not None:
        release = source.kind, str(selected_subtitle.provider_name), str(selected_subtitle.id)

    def prepare():
        if wanted_stamp is not None and not _wanted_source_can_publish(source, language, wanted_stamp, wanted_profile):
            raise SubtitleDestinationChanged('Wanted source eligibility changed during search')
        if old_path is not None:
            if arr_claim_blocks_wanted(source):
                raise SubtitleDestinationChanged('Arr claimed the source video during the upgrade search')
            if remove_previous and not sync_output_owner_is_unique(
                    video_path, old_path, ownership_index=ownership_index):
                raise SubtitleDestinationChanged('The previous subtitle does not have one media owner')
        if not sync_output_owner_is_unique(video_path, destination, ownership_index=ownership_index):
            raise SubtitleDestinationChanged('The source subtitle destination does not have one media owner')
        if old_path is not None:
            paths = (old_path, destination) if remove_previous else (destination,)
            outputs = tuple(output for path in paths
                            for output in plan_sync_output_cleanup(video_path, path, ownership_index))
            proof = ownership_index.prepare_registered_ownership(video_path, (*paths, *(path for path, _ in outputs)))
            return paths, outputs, proof
        if recheck_missing or wanted_stamp is not None:
            try:
                sidecars = prepare_source_sidecars(source, ownership_index, written_paths)
            except OSError as error:
                logging.warning('BAZARR could not verify missing languages for source item %s', source.item_id)
                raise SourceMissingLanguagesUnavailable(
                    'The source missing languages could not be verified. Try again when its subtitle files and '
                    'folders can be read.') from error
            # A sync output is made from a real subtitle of its language, and this publication retires the
            # destination's own outputs. Only a real subtitle that arrived meanwhile makes the language present.
            if sidecars is None:
                return None
            return [entry for entry in sidecars if not is_sync_engine_output(entry[1])]
        return None

    @contextmanager
    def check_history_commit():
        nonlocal upgrade_commit_uncertain
        try:
            yield
        except DBAPIError as error:
            if upgrade_history_id is None:
                raise
            if error.connection_invalidated:
                from media_sources.history import source_upgrade_history_committed

                # The file backups are still held. Check the exact History row on a fresh connection before rollback.
                try:
                    committed = source_upgrade_history_committed(
                        upgrade_history_id, upgrade.original_id, video_path, destination)
                except SQLAlchemyError:
                    committed = False
                if committed:
                    logging.info('BAZARR confirmed a source upgrade after losing the database acknowledgement')
                    return
                # An unconfirmed commit cannot authorize restoring a file that History may already supersede.
                upgrade_commit_uncertain = True
                return
            raise SourceUpgradeHistoryFailed(
                'Unable to commit the upgraded subtitle in History', reason='save_failed') from error

    @contextmanager
    def publication(files):
        nonlocal upgrade_history_id
        with (check_history_commit(),
              ownership_index.publication(
                  source, prepare, destination=registry_destination, cleanup_outputs=upgrade is None,
                  release=release, native_owners=upgrade is not None,
                  recheck_registered=wanted_stamp is not None,
                  guard_registry=wanted_stamp is not None) as (current, connection, prepared)):
            if current is None or current.path != video_path:
                raise SubtitleDestinationChanged('The source item moved or was removed')
            if video_version is not None and subtitle_source_version(video_path) != video_version:
                raise SubtitleDestinationChanged('The media file changed while searching for subtitles')
            if destination_setting is not None and destination_setting != _source_subtitle_destination_setting():
                raise SubtitleDestinationChanged('The subtitle destination setting changed before publication')
            overwrite = is_upgrade if upgrade is None else same_destination
            if os.path.lexists(destination) and (not overwrite or regular_subtitle_version(destination) is None):
                raise SubtitleDestinationChanged('The source subtitle destination is already occupied')
            if release is not None and repository.is_release_blacklisted(release, connection):
                raise SubtitleDestinationChanged('The source subtitle release has been excluded')
            if upgrade is not None:
                if current.profile_id != source.profile_id or not upgrade.can_publish(current, target=connection):
                    raise SubtitleDestinationChanged('Source upgrade eligibility changed during search')
                paths, outputs, proof = prepared
                output_paths = tuple(path for path, _ in outputs)
                ownership_index.require_current_ownership(video_path, (*paths, *output_paths), proof)
                files.enter_context(subtitle_mutation(video_path, old_path, *output_paths, invalidate_outputs=False))
                files.enter_context(_preserve_source_subtitle(
                    old_path, upgrade.subtitle_version, retire=remove_previous,
                    keep_backup=lambda: upgrade_commit_uncertain))
                for output, version in outputs:
                    files.enter_context(_quarantine_upgrade_output(output, version))
            else:
                if wanted_stamp is not None and not _wanted_source_can_publish(
                        current, language, wanted_stamp, wanted_profile, target=connection):
                    raise SubtitleDestinationChanged('Wanted source eligibility changed during search')
                if (recheck_missing or wanted_stamp is not None) and language not in check_missing_languages_source(
                        current, external_subtitles=prepared, target=connection):
                    raise SubtitleDestinationChanged('The source language is no longer missing')
            yield
            if upgrade is not None:
                from media_sources.history import history_log_source

                upgrade_result = describe_subtitle_download(
                    selected_subtitle, source.kind, video_path, destination, max_score, is_upgrade=True,
                    published_file_version=upgrade_file_version)
                try:
                    upgrade_history_id = history_log_source(
                        3, current, upgrade_result, upgraded_from_id=upgrade.original_id, target=connection)
                except Exception as error:
                    raise SourceUpgradeHistoryFailed(
                        'Unable to record the upgraded subtitle in History', reason='save_failed') from error

    try:
        with ExitStack() as files:
            if upgrade is not None:
                files.enter_context(subtitle_write_locks(video_path, destination, old_path))
            version = write_subtitle_file(video_path, destination, content,
                                          written_paths=written_paths if upgrade is None else None,
                                          on_publish=on_publish if upgrade is None else None,
                                          publication_guard=partial(publication, files),
                                          rollback_new_on_guard_error=upgrade is not None, invalidate_outputs=False,
                                          mode=mode, capture_version=published_versions is not None,
                                          on_version=record_upgrade_version if upgrade is not None else None)
    except SubtitleDestinationChanged as error:
        if wanted_deferred is not None and isinstance(error, SourcePublicationBusy):
            wanted_deferred.add(language)
        logging.info('BAZARR skipped saving a subtitle for source item %s: %s', source.item_id, error)
        return False
    if upgrade is not None:
        upgrade_history[destination] = upgrade_history_id
        written_paths.append(destination)
        _report_subtitle_publication(on_publish, destination)
        if remove_previous:
            _report_subtitle_publication(on_publish, old_path)
        if upgrade_commit_uncertain:
            raise SourceUpgradeHistoryFailed(
                'The subtitle was replaced, but its History commit could not be confirmed. '
                'The previous subtitle was retained for recovery.', reason='history_unverified', retryable=False)
    if published_versions is not None:
        published_versions[destination] = version
    return True


def parse_language_object(language):
    if isinstance(language, Language):
        hi = ":hi" if language.hi else ""
        forced = ":forced" if language.forced else ""
        return language.basename + hi + forced
    else:
        return language


def check_missing_languages(path, media_type, arr_instance_id=None, source=None):
    if source is not None:
        return check_missing_languages_source(source)
    # confirm if language is still missing or if cutoff has been reached
    reversed_path = path_mappings.path_replace_reverse_instance(path, arr_instance_id, media_type)
    if media_type == 'series':
        confirmed_missing_subs = database.execute(scoped(
            select(TableEpisodes.missing_subtitles)
            .where(TableEpisodes.path == reversed_path), TableEpisodes.arr_instance_id, arr_instance_id))\
            .first()
    else:
        confirmed_missing_subs = database.execute(scoped(
            select(TableMovies.missing_subtitles)
            .where(TableMovies.path == reversed_path), TableMovies.arr_instance_id, arr_instance_id))\
            .first()

    if not confirmed_missing_subs:
        logging.debug(f"BAZARR no media with this path have been found in database: {reversed_path}")  # noqa: G004
        return []

    languages = []
    for language in ast.literal_eval(confirmed_missing_subs.missing_subtitles):
        if language is not None:
            hi_ = "True" if language.endswith(':hi') else "False"
            forced_ = "True" if language.endswith(':forced') else "False"
            languages.append((language.split(":")[0], hi_, forced_))

    return _get_language_obj(languages=languages)
