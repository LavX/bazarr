# coding=utf-8

import gc
import os
import logging
import ast

from subliminal_patch import core, search_external_subtitles

from languages.custom_lang import CustomLanguage
from app.database import (
    get_profiles_list,
    get_profile_cutoff,
    normalize_profile_hi_value,
    TableEpisodes,
    TableShows,
    TableHistory,
    get_audio_profile_languages,
    database,
    update,
    select,
)
from languages.get_languages import alpha2_from_alpha3, get_language_set
from app.config import settings
from utilities.helper import get_subtitle_destination_folder, get_target_folder
from subtitles.tools.subsync_engines import SyncOutputOwnerIndex, subtitle_write_locks
from utilities.path_mappings import path_mappings
from utilities.video_analyzer import embedded_subs_reader
from app.event_handler import event_stream
from subtitles.indexer.entries import embedded_entry, entry_codec, entry_stream_index
from subtitles.indexer.utils import (
    add_sync_engine_outputs,
    add_combined_outputs,
    guess_external_subtitles,
    get_external_subtitles_path,
    normalize_subtitle_language_variant,
    embedded_codecs_by_language,
    embedded_history_language,
    note_uncounted_track,
    partition_embedded_entries,
    retract_embedded_history,
    subtitle_language_with_sync_modifier,
    subtitle_language_with_combined_modifier,
)
from subtitles.processing import ProcessSubtitlesResult
from subtitles.utils import _get_scores
from sonarr.history import history_log
from app.jobs_queue import jobs_queue
from subtitles.adaptive_searching import is_search_given_up
from subtitles.mismatch import prune_mismatches_for_media
from subtitles.embedded_hidden import hidden_languages, is_track_hidden
from arr_instances.resolution import scoped

gc.enable()


def store_subtitles(
    original_path,
    reversed_path,
    use_cache=True,
    arr_instance_id=None,
    ownership_index=None,
):
    logging.debug(f"BAZARR started subtitles indexing for this file: {reversed_path}")  # noqa: G004
    actual_subtitles = []
    # The owning instance decides everything below: which per-instance
    # path_mappings resolve the paths, which ffprobe cache row the embedded pass
    # reads and overwrites, and which row receives the listing (#156).
    #
    # Take it from the caller when it knows, which is nearly always, because
    # resolving it here from the path cannot be done reliably: path is not
    # unique across instances, and per-instance mappings can point the same
    # remote path at two different local files. An unscoped first() would then
    # index this file's result into the other instance's row and probe the other
    # instance's file id. Falling back to the lookup keeps the default and
    # single-instance path byte-identical to legacy behaviour.
    if arr_instance_id is not None:
        owner_instance_id = arr_instance_id
    else:
        owner_row = database.execute(
            select(TableEpisodes.arr_instance_id).where(
                TableEpisodes.path == original_path
            )
        ).first()
        owner_instance_id = owner_row.arr_instance_id if owner_row else None

    def _pr(p):
        return path_mappings.path_replace_instance(p, owner_instance_id, "series")

    def _prr(p):
        return path_mappings.path_replace_reverse_instance(
            p, owner_instance_id, "series"
        )

    # Languages of embedded subtitle tracks detected on this pass. Used after
    # indexing to record a source-quality history entry (action=7) per language.
    embedded_languages = []
    # Tracks the file holds but the indexer does not count (hidden, or skipped by
    # an ignore switch), by the language their Embedded Source rows record, with
    # their codecs; and the codecs the last stored listing counted per language.
    uncounted_embedded = {}
    previous_embedded = {}
    # Set when the retraction below fails: the new listing is then not stored,
    # so the next pass finds the track in the old one and retracts again.
    retraction_failed = False
    if os.path.exists(reversed_path):
        if settings.general.use_embedded_subs:
            logging.debug("BAZARR is trying to index embedded subtitles.")
            # Every row sharing this file, read once: the first gives the file
            # details, and all of them get the listing written below.
            sharing_file = database.execute(
                scoped(
                    select(
                        TableEpisodes.id,
                        TableEpisodes.episode_file_id,
                        TableEpisodes.file_size,
                        TableEpisodes.subtitles,
                        TableEpisodes.sonarrSeriesId,
                    ).where(TableEpisodes.path == original_path),
                    TableEpisodes.arr_instance_id,
                    owner_instance_id,
                )
            ).all()
            item = sharing_file[0] if sharing_file else None
            if not item:
                logging.exception(
                    f"BAZARR error when trying to select this episode from database: {reversed_path}"  # noqa: G004
                )
            else:
                ignore_signs_only = False
                try:
                    from app.database import get_profiles_list
                    from subtitles.language_profiles import extract_profile_anime_prefs

                    show_profile_row = database.execute(
                        scoped(
                            select(TableShows.profileId).where(
                                TableShows.sonarrSeriesId == item.sonarrSeriesId
                            ),
                            TableShows.arr_instance_id,
                            owner_instance_id,
                        )
                    ).first()
                    if show_profile_row and show_profile_row.profileId is not None:
                        ignore_signs_only = extract_profile_anime_prefs(
                            get_profiles_list(show_profile_row.profileId)
                        )["ignore_signs_only_tracks"]
                except Exception:
                    ignore_signs_only = False
                # A track hidden on any row sharing the file is skipped for the file.
                hidden = hidden_languages(
                    database,
                    "episode",
                    [row.id for row in sharing_file],
                    owner_instance_id,
                    include_streams=True,
                )
                # What the last index counted, from every row sharing the file.
                for row in sharing_file:
                    for language, codecs in embedded_codecs_by_language(
                        row.subtitles
                    ).items():
                        previous_embedded.setdefault(language, set()).update(codecs)
                try:
                    subtitle_languages = embedded_subs_reader(
                        reversed_path,
                        file_size=item.file_size,
                        episode_file_id=item.episode_file_id,
                        use_cache=use_cache,
                        arr_instance_id=owner_instance_id,
                    )
                    for subtitle_track in subtitle_languages:
                        (
                            subtitle_language,
                            subtitle_forced,
                            subtitle_hi,
                            subtitle_codec,
                        ) = subtitle_track[:4]
                        subtitle_title = (
                            subtitle_track[4] if len(subtitle_track) > 4 else None
                        )
                        subtitle_stream_index = getattr(
                            subtitle_track, "stream_index", None
                        )
                        try:
                            # A track whose format the parser cannot name has no
                            # codec, so no ignore switch can match it: keep it.
                            codec = subtitle_codec.lower() if subtitle_codec else None
                            if codec and (
                                (settings.general.ignore_pgs_subs and codec == "pgs")
                                or (
                                    settings.general.ignore_vobsub_subs
                                    and codec == "vobsub"
                                )
                                or (settings.general.ignore_ass_subs and codec == "ass")
                            ):
                                logging.debug(
                                    "BAZARR skipping %s sub for language: %s"  # noqa: G002
                                    % (
                                        subtitle_codec,
                                        alpha2_from_alpha3(subtitle_language),
                                    )
                                )
                                if alpha2_from_alpha3(subtitle_language) is not None:
                                    note_uncounted_track(
                                        uncounted_embedded,
                                        normalize_subtitle_language_variant(
                                            alpha2_from_alpha3(subtitle_language),
                                            forced=subtitle_forced,
                                            hi=subtitle_hi,
                                        ),
                                        codec,
                                    )
                                continue

                            if (
                                ignore_signs_only
                                and not subtitle_forced
                                and subtitle_title
                            ):
                                from subtitles.anime_tracks import (
                                    classify_track_metadata,
                                )

                                if classify_track_metadata(
                                    title=subtitle_title,
                                    forced=False,
                                )["is_signs_only"]:
                                    logging.debug(
                                        "BAZARR skipping signs/songs-only embedded track (%s) for language: %s",
                                        subtitle_title,
                                        alpha2_from_alpha3(subtitle_language),
                                    )
                                    if (
                                        alpha2_from_alpha3(subtitle_language)
                                        is not None
                                    ):
                                        note_uncounted_track(
                                            uncounted_embedded,
                                            normalize_subtitle_language_variant(
                                                alpha2_from_alpha3(subtitle_language),
                                                forced=subtitle_forced,
                                                hi=subtitle_hi,
                                            ),
                                            codec,
                                        )
                                    continue

                            if alpha2_from_alpha3(subtitle_language) is not None:
                                lang = normalize_subtitle_language_variant(
                                    alpha2_from_alpha3(subtitle_language),
                                    forced=subtitle_forced,
                                    hi=subtitle_hi,
                                )
                                if is_track_hidden(hidden, lang, subtitle_stream_index):
                                    logging.debug(
                                        "BAZARR skipping hidden embedded subtitles: %s",
                                        lang,
                                    )
                                    note_uncounted_track(
                                        uncounted_embedded, lang, codec, hidden=True
                                    )
                                    continue
                                logging.debug(
                                    f"BAZARR embedded subtitles detected: {lang}"  # noqa: G004
                                )
                                actual_subtitles.append(
                                    embedded_entry(
                                        lang,
                                        subtitle_codec,
                                        subtitle_title,
                                        stream_index=subtitle_stream_index,
                                    )
                                )
                                embedded_languages.append(lang)
                        except Exception as error:
                            logging.debug(
                                "BAZARR unable to index this unrecognized language: %s (%s)",
                                subtitle_language,
                                error,
                            )
                except Exception:
                    logging.exception(
                        "BAZARR error when trying to analyze this %s file: %s"  # noqa: G002
                        % (
                            os.path.splitext(reversed_path)[1],
                            reversed_path,
                        )
                    )
                    # Keep the tracks the last good read stored, so a failed
                    # read does not make every embedded language wanted again.
                    # They were recorded in history then, so not again now.
                    actual_subtitles, dropped = partition_embedded_entries(
                        item.subtitles, hidden
                    )
                    embedded_languages = []
                    # The listing stored below drops the tracks now hidden or
                    # skipped, so this is the only pass that can retract them.
                    uncounted_embedded = {}
                    for entry in dropped:
                        note_uncounted_track(
                            uncounted_embedded,
                            entry[0],
                            entry_codec(entry),
                            hidden=is_track_hidden(
                                hidden, entry[0], entry_stream_index(entry)
                            ),
                        )
                # Before the new listing is stored, so a pass that fails here
                # still finds the track in the old one and tries again. What the
                # listing about to be stored holds counts, a failed read's too.
                # A delete that fails (None) keeps the old listing for the next
                # pass, since the one stored now would drop the track.
                retraction_failed = (
                    retract_embedded_history(
                        database,
                        TableHistory,
                        original_path,
                        uncounted_embedded,
                        [entry[0] for entry in actual_subtitles],
                        previous_embedded,
                        owner_instance_id,
                    )
                    is None
                )
                if retraction_failed:
                    embedded_languages = []
        destination = os.path.join(
            get_target_folder(reversed_path, create=False)
            or os.path.dirname(reversed_path),
            ".destination",
        )
        with subtitle_write_locks(reversed_path, destination):
            try:
                dest_folder = get_subtitle_destination_folder()
                core.CUSTOM_PATHS = [dest_folder] if dest_folder else []

                # get previously indexed subtitles that haven't changed:
                item = database.execute(
                    scoped(
                        select(TableEpisodes.subtitles).where(
                            TableEpisodes.path == original_path
                        ),
                        TableEpisodes.arr_instance_id,
                        owner_instance_id,
                    )
                ).first()
                if not item:
                    previously_indexed_subtitles_to_exclude = []
                else:
                    previously_indexed_subtitles = (
                        ast.literal_eval(item.subtitles) if item.subtitles else []
                    )
                    previously_indexed_subtitles_to_exclude = [
                        x
                        for x in previously_indexed_subtitles
                        if len(x) == 3
                        and x[1]
                        and os.path.isfile(_pr(x[1]))
                        and os.stat(_pr(x[1])).st_size == x[2]
                    ]

                subtitles = search_external_subtitles(
                    reversed_path,
                    languages=get_language_set(),
                    only_one=settings.general.single_language,
                )
                full_dest_folder_path = os.path.dirname(reversed_path)
                if dest_folder:
                    if settings.general.subfolder == "absolute":
                        full_dest_folder_path = dest_folder
                    elif settings.general.subfolder == "relative":
                        full_dest_folder_path = os.path.join(
                            os.path.dirname(reversed_path), dest_folder
                        )
                subtitles = add_sync_engine_outputs(
                    full_dest_folder_path,
                    subtitles,
                    video_path=reversed_path,
                    ownership_index=ownership_index,
                )
                subtitles = add_combined_outputs(
                    full_dest_folder_path,
                    subtitles,
                    video_filename=os.path.basename(reversed_path),
                )
                subtitles = guess_external_subtitles(
                    full_dest_folder_path,
                    subtitles,
                    "series",
                    previously_indexed_subtitles_to_exclude,
                )
            except Exception as e:
                logging.exception(
                    f"BAZARR unable to index external subtitles for this file {reversed_path}: {repr(e)}"  # noqa: G004
                )
            else:
                for subtitle, language in subtitles.items():
                    valid_language = False
                    if language:
                        if hasattr(language, "alpha3"):
                            valid_language = alpha2_from_alpha3(language.alpha3)
                    else:
                        logging.debug(
                            f"Skipping subtitles because we are unable to define language: {subtitle}"  # noqa: G004
                        )
                        continue

                    if not valid_language:
                        logging.debug(
                            f"{language.alpha3} is an unsupported language code."  # noqa: G004
                        )
                        continue

                    subtitle_path = get_external_subtitles_path(reversed_path, subtitle)

                    try:
                        subtitle_size = os.stat(subtitle_path).st_size
                    except FileNotFoundError:
                        logging.debug(
                            f"BAZARR skipping missing subtitle file: {subtitle_path}"  # noqa: G004
                        )
                        continue

                    custom = CustomLanguage.found_external(subtitle, subtitle_path)
                    if custom is not None:
                        actual_subtitles.append(
                            [custom, _prr(subtitle_path), subtitle_size]
                        )

                    elif str(language.basename) != "und":
                        if language.forced:
                            language_str = f"{language}:forced"
                        elif language.hi:
                            language_str = f"{language}:hi"
                        else:
                            language_str = str(language)
                        language_str = subtitle_language_with_sync_modifier(
                            language_str, subtitle
                        )
                        language_str = subtitle_language_with_combined_modifier(
                            language_str, subtitle
                        )
                        logging.debug(
                            f"BAZARR external subtitles detected: {language_str}"  # noqa: G004
                        )
                        actual_subtitles.append(
                            [language_str, _prr(subtitle_path), subtitle_size]
                        )

            if retraction_failed:
                logging.warning(
                    "BAZARR keeping the stored subtitles listing of %s, because the embedded "
                    "subtitle history could not be updated. It is tried again on the next index.",
                    reversed_path,
                )
            else:
                database.execute(
                    scoped(
                        update(TableEpisodes)
                        .values(subtitles=str(actual_subtitles))
                        .where(TableEpisodes.path == original_path),
                        TableEpisodes.arr_instance_id,
                        owner_instance_id,
                    )
                )
        matching_episodes = database.execute(
            scoped(
                select(
                    TableEpisodes.id,
                    TableEpisodes.sonarrEpisodeId,
                    TableEpisodes.sonarrSeriesId,
                    TableEpisodes.arr_instance_id,
                ).where(TableEpisodes.path == original_path),
                TableEpisodes.arr_instance_id,
                owner_instance_id,
            )
        ).all()

        from subtitles.inventory import safe_sync_item_inventory

        for episode in matching_episodes:
            if episode:
                safe_sync_item_inventory("episode", episode.id, session=database)
                logging.debug(
                    f"BAZARR subtitles found for this episode: {actual_subtitles}"  # noqa: G004
                )
                # Scope the missing-subtitle recompute to the owning instance so
                # an upstream id shared across instances can't recompute the
                # wrong row (no-op for the default/single-instance path).
                list_missing_subtitles(
                    epno=episode.sonarrEpisodeId,
                    arr_instance_id=episode.arr_instance_id,
                )
                if embedded_languages:
                    # Pass the DB-side path (original_path), not the local
                    # filesystem path. history_log stores result.path verbatim,
                    # and download history rows store DB-side paths via
                    # path_replace_reverse. Embedded rows must match so path
                    # comparisons line up in path-mapped installs.
                    _log_embedded_history(
                        episode.sonarrSeriesId,
                        episode.sonarrEpisodeId,
                        embedded_languages,
                        original_path,
                        arr_instance_id=episode.arr_instance_id,
                    )
            else:
                logging.debug(
                    f"BAZARR haven't been able to update existing subtitles to DB: {actual_subtitles}"  # noqa: G004
                )
    else:
        logging.debug("BAZARR this file doesn't seems to exist or isn't accessible.")

    logging.debug(f"BAZARR ended subtitles indexing for this file: {reversed_path}")  # noqa: G004

    return actual_subtitles


def _log_embedded_history(
    series_id, episode_id, embedded_languages, reversed_path, arr_instance_id=None
):
    """Record source-quality history entries for newly detected embedded subtitles.

    Why: Embedded subtitle tracks come from disc/streaming rips and are source
    quality, but previously had no score in history so they appeared as unknown
    quality and could be wrongly targeted for upgrade.
    What: For each embedded language not already recorded, writes a TableHistory
    entry with action=7 (EmbeddedSource) and score=score_out_of (100%). A history
    lookup deduplicates so re-indexing the same episode does not duplicate entries.
    Test: Index an episode with an embedded track twice; assert exactly one
    action=7 row exists for that episode+language with score == score_out_of.
    """
    try:
        _, score_out_of, _ = _get_scores("series")

        for lang in embedded_languages:
            # Forced wins over HI in the recorded code (see
            # embedded_history_language): a forced and HI track must not be
            # recorded as plain HI. The same code serves the dedup lookup and the
            # written row, so a re-index finds the row it wrote.
            canonical = embedded_history_language(lang)
            base, *variants = canonical.split(":")
            is_hi = "hi" in variants
            is_forced = "forced" in variants
            # Dedup: skip if we already logged action=7 for this episode+language
            # of this video file. The path is part of the key because the upgrade
            # check matches an Embedded Source row to a download by video path: a
            # video replaced at a new path needs a row of its own, and the old
            # path's row says nothing about the new file.
            # Not atomic under AUTOCOMMIT. Concurrent indexing of the same episode
            # could produce duplicates, but this is rare in practice and consistent
            # with how other parts of Bazarr dedup history entries.
            # Scope the dedup to the owning instance (#156): a sonarrEpisodeId
            # shared across instances must not let one instance's embedded row
            # suppress another's. No-op for the default/single-instance path.
            existing = database.execute(
                scoped(
                    select(TableHistory.id)
                    .where(TableHistory.sonarrEpisodeId == episode_id)
                    .where(TableHistory.language == canonical)
                    .where(TableHistory.video_path == reversed_path)
                    .where(TableHistory.action == 7),
                    TableHistory.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            if existing:
                continue

            result = ProcessSubtitlesResult(
                message=f"{canonical} embedded subtitles detected.",
                reversed_path=reversed_path,
                downloaded_language_code2=base,
                downloaded_provider="embedded",
                score=score_out_of,
                forced=is_forced,
                subtitle_id=None,
                reversed_subtitles_path=None,
                hearing_impaired=is_hi,
            )
            history_log(
                action=7,
                sonarr_series_id=series_id,
                sonarr_episode_id=episode_id,
                result=result,
                fake_provider="embedded",
                fake_score=score_out_of,
                arr_instance_id=arr_instance_id,
            )
    except Exception:
        logging.exception(
            "BAZARR error writing embedded subtitle history for episode %s", episode_id
        )


def _audio_matches(item, audio_language):
    return any(
        x["code2"] == item["language"]
        for x in get_audio_profile_languages(audio_language)
    )


def desired_subtitles_for_profile(profile_id, audio_language):
    """The profile's languages that apply to an episode with this audio, as ``{language, forced, hi}`` dicts.

    A language the audio rules exclude for this audio is left out, and so is one whose rule requires audio the
    episode does not have.
    """
    desired_subtitles_temp = get_profiles_list(profile_id=profile_id)
    desired_subtitles_result = []
    if desired_subtitles_temp:
        for language in desired_subtitles_temp["items"]:
            # .get, not [...]: the optional audio keys are added to
            # existing items by a startup migration, so an item saved
            # between two startups can lack them entirely and every
            # indexing pass then died on a KeyError. Absent means the
            # user set no audio restriction, which is "False": the
            # language stays desired.
            if language.get("audio_exclude") == "True":
                if _audio_matches(language, audio_language):
                    continue
            if language.get("audio_only_include") == "True":
                if not _audio_matches(language, audio_language):
                    continue
            desired_subtitles_result.append(
                {
                    "language": language["language"],
                    "forced": language["forced"],
                    "hi": normalize_profile_hi_value(language.get("hi")),
                }
            )
    return desired_subtitles_result


def stored_subtitles_list(subtitles_text, include_embedded):
    """The stored subtitles of an episode as ``{language, forced, hi}`` dicts.

    ``subtitles_text`` is the episode's ``subtitles`` column. With ``include_embedded`` False only the entries
    that have a file path (the external subtitles) are read.
    """
    stored_result = []
    if subtitles_text is not None:
        if include_embedded:
            actual_subtitles_temp = ast.literal_eval(subtitles_text)
        else:
            actual_subtitles_temp = [
                x for x in ast.literal_eval(subtitles_text) if x[1]
            ]

        for subtitles in actual_subtitles_temp:
            subtitles = subtitles[0].split(":")
            lang = subtitles[0]
            forced = False
            hi = False
            # A combined artifact (e.g. en:combined-hu) is a bilingual
            # stacked file, not a standalone subtitle of its base language,
            # so it must not count toward fulfilling that language. Without
            # this, removing the plain en while a combined remains left
            # Bazarr believing en was satisfied and it stopped searching.
            if any(p.startswith("combined-") for p in subtitles[1:]):
                continue
            if len(subtitles) > 1:
                if subtitles[1] == "forced":
                    forced = True
                    hi = False
                elif subtitles[1] == "hi":
                    forced = False
                    hi = True
            stored_result.append(
                {"language": lang, "forced": str(forced), "hi": str(hi)}
            )
    return stored_result


def profile_cutoff_met(profile_id, audio_language, actual_subtitles):
    """Whether the profile's cutoff is satisfied by ``actual_subtitles`` (see :func:`stored_subtitles_list`)."""
    cutoff_met = False
    cutoff_temp_list = get_profile_cutoff(profile_id=profile_id)

    if cutoff_temp_list:
        for cutoff_temp in cutoff_temp_list:
            cutoff_language = {
                "language": cutoff_temp["language"],
                "forced": cutoff_temp["forced"],
                "hi": normalize_profile_hi_value(cutoff_temp.get("hi")),
            }
            # Same items, same missing keys, same default.
            if cutoff_temp.get("audio_only_include") == "True" and not _audio_matches(
                cutoff_temp, audio_language
            ):
                # We don't want subs in this language unless it matches
                # the audio. Don't use it to meet the cutoff.
                continue
            elif cutoff_temp.get("audio_exclude") == "True" and _audio_matches(
                cutoff_temp, audio_language
            ):
                # The cutoff is met through one of the audio tracks.
                cutoff_met = True
            elif cutoff_language in actual_subtitles:
                cutoff_met = True
            # HI is considered as good as normal
            elif (
                cutoff_language
                and cutoff_language["forced"] == "False"
                and cutoff_language["hi"] == "False"
                and {
                    "language": cutoff_language["language"],
                    "forced": "False",
                    "hi": "True",
                }
                in actual_subtitles
            ):
                cutoff_met = True
    return cutoff_met


def list_missing_subtitles(no=None, epno=None, arr_instance_id=None, cancel=None):
    """Recalculate the missing subtitles of one episode, one series, or every episode.

    ``cancel`` is called before each episode and raises when the job running this was stopped, so a
    library-wide recalculation ends at Stop instead of running to the end.
    """
    stmt = (
        select(
            TableShows.sonarrSeriesId,
            TableEpisodes.sonarrEpisodeId,
            TableEpisodes.id,
            TableEpisodes.subtitles,
            TableEpisodes.failedAttempts,
            TableShows.profileId,
            TableEpisodes.audio_language,
        )
        .select_from(TableEpisodes)
        .join(TableShows)
    )

    # Scope to the owning instance when supplied so a shared upstream id resolves
    # the right episode/series; a no-op for the default (single-instance) path.
    if epno is not None:
        episodes_subtitles = database.execute(
            scoped(
                stmt.where(TableEpisodes.sonarrEpisodeId == epno),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).all()
    elif no is not None:
        episodes_subtitles = database.execute(
            scoped(
                stmt.where(TableEpisodes.sonarrSeriesId == no),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).all()
    else:
        episodes_subtitles = database.execute(stmt).all()

    use_embedded_subs = settings.general.use_embedded_subs

    for episode_subtitles in episodes_subtitles:
        if cancel is not None:
            cancel()
        missing_subtitles_text = "[]"
        if episode_subtitles.profileId:
            # get desired subtitles
            desired_subtitles_list = desired_subtitles_for_profile(
                episode_subtitles.profileId, episode_subtitles.audio_language
            )

            # get existing subtitles
            actual_subtitles_list = stored_subtitles_list(
                episode_subtitles.subtitles, use_embedded_subs
            )

            # check if cutoff is reached and skip any further check
            cutoff_met = profile_cutoff_met(
                episode_subtitles.profileId,
                episode_subtitles.audio_language,
                actual_subtitles_list,
            )

            if cutoff_met:
                missing_subtitles_text = str([])
            else:
                # if cutoff isn't met or None, we continue

                # get difference between desired and existing subtitles
                missing_subtitles_list = []
                for item in desired_subtitles_list:
                    if item not in actual_subtitles_list:
                        missing_subtitles_list.append(item)  # noqa: PERF401

                    # remove missing that have hi subtitles for this language in existing
                for item in actual_subtitles_list:
                    if item["hi"] == "True" and item["forced"] == "False":
                        try:
                            missing_subtitles_list.remove(
                                {
                                    "language": item["language"],
                                    "forced": "False",
                                    "hi": "False",
                                }
                            )
                        except ValueError:
                            pass

                # make the missing languages list looks like expected
                missing_subtitles_output_list = []
                for item in missing_subtitles_list:
                    lang = item["language"]
                    if item["forced"] == "True":
                        lang += ":forced"
                    elif item["hi"] == "True":
                        lang += ":hi"
                    if is_search_given_up(lang, episode_subtitles.failedAttempts):
                        continue
                    missing_subtitles_output_list.append(lang)

                missing_subtitles_text = str(missing_subtitles_output_list)

        database.execute(
            scoped(
                update(TableEpisodes)
                .values(missing_subtitles=missing_subtitles_text)
                .where(
                    TableEpisodes.sonarrEpisodeId == episode_subtitles.sonarrEpisodeId
                ),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        )

        # Every way a subtitle can arrive ends here, which is what makes this
        # the right place to retire a release-type mismatch: a scan, a sync, a
        # translation or a file the user dropped next to the video never touch
        # the download path where clearing used to live.
        prune_mismatches_for_media(
            "series", episode_subtitles.id, missing_subtitles_text
        )

        # Emit the LOCAL episode id (#156): the frontend caches episode detail
        # by local id (QueryKeys.Episodes, <local id>), and in multi-instance the
        # upstream sonarrEpisodeId is no longer unique, so emitting it would
        # invalidate the wrong (or no) cached episode. local == upstream on a
        # single-default install, so this is unchanged there.
        event_stream(type="episode", payload=episode_subtitles.id)
        event_stream(
            type="episode-wanted",
            action="update",
            payload=episode_subtitles.sonarrEpisodeId,
        )
    event_stream(type="badges")


def series_full_scan_subtitles(job_id=None, use_cache=None, wait_for_completion=False):
    if not job_id:
        jobs_queue.add_job_from_function(
            "Indexing all existing episodes subtitles",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return

    if use_cache is None:
        use_cache = settings.sonarr.use_ffprobe_cache

    # The owner comes along, because store_subtitles now scopes its write to it:
    # without it every row sharing a path would resolve to the same arbitrary
    # owner and the other instances would never be indexed at all.
    episodes = database.execute(
        select(
            TableEpisodes.path,
            TableShows.title,
            TableEpisodes.title.label("episodeTitle"),
            TableEpisodes.season,
            TableEpisodes.episode,
            TableEpisodes.arr_instance_id,
        )
        .select_from(TableEpisodes)
        .join(TableShows)
    ).all()

    jobs_queue.update_job_progress(
        job_id=job_id, progress_max=len(episodes), progress_message="Indexing"
    )
    ownership_index = SyncOutputOwnerIndex()
    for i, episode in enumerate(episodes, start=1):
        jobs_queue.update_job_progress(
            job_id=job_id,
            progress_value=i,
            progress_message=f"{episode.title} - S{episode.season:02d}E{episode.episode:02d} - {episode.episodeTitle}",
        )
        store_subtitles(
            episode.path,
            path_mappings.path_replace_instance(
                episode.path, episode.arr_instance_id, "series"
            ),
            use_cache=use_cache,
            arr_instance_id=episode.arr_instance_id,
            ownership_index=ownership_index,
        )

    logging.info("BAZARR All existing episode subtitles indexed from disk.")

    jobs_queue.update_job_name(
        job_id=job_id, new_job_name="Indexed all existing series subtitles"
    )

    gc.collect()


def series_scan_subtitles(no, arr_instance_id=None, cancel=None):
    episodes = database.execute(
        scoped(
            select(TableEpisodes.path, TableEpisodes.arr_instance_id)
            .where(TableEpisodes.sonarrSeriesId == no)
            .order_by(TableEpisodes.sonarrEpisodeId),
            TableEpisodes.arr_instance_id,
            arr_instance_id,
        )
    ).all()

    ownership_index = SyncOutputOwnerIndex()
    for episode in episodes:
        # Raises when the job running this scan was stopped.
        if cancel is not None:
            cancel()
        store_subtitles(
            episode.path,
            path_mappings.path_replace_instance(
                episode.path, episode.arr_instance_id, "series"
            ),
            use_cache=False,
            arr_instance_id=episode.arr_instance_id,
            ownership_index=ownership_index,
        )


def series_scan_disk(series_id, arr_instance_id=None, job_id=None):
    """Scan disk for one series from its detail page, as a queued job.

    The request used to run the whole scan itself, one ffprobe pass per
    episode, which held the page's request for as long as the series took and
    reported nothing while it did.
    """
    if not job_id:
        return jobs_queue.add_job_from_function(
            "Scanning disk for series subtitles",
            is_progress=False,
            return_existing=True,
        )

    from app.job_errors import reason_of
    from app.jobs_queue import JobCancelled, JobFailed

    show = database.execute(
        scoped(
            select(TableShows.title).where(TableShows.sonarrSeriesId == series_id),
            TableShows.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    if not show:
        raise JobFailed(
            f"Scanning disk failed: series {series_id} is no longer in the library"
        )
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Scanning disk for {show.title}"
    )
    try:
        # The queue raises JobCancelled from a progress update once Stop was
        # pressed, so the scan ends between two episodes instead of running on.
        series_scan_subtitles(
            series_id,
            arr_instance_id=arr_instance_id,
            cancel=lambda: jobs_queue.update_job_progress(job_id=job_id),
        )
    except JobCancelled:
        raise
    except Exception as error:
        raise JobFailed(
            f"Scanning disk for {show.title} failed: {reason_of(error)}"
        ) from error
    event_stream(type="series", payload=series_id)
