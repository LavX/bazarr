# coding=utf-8

import gc
import os
import logging
import ast
import time  # noqa: F401

from subliminal_patch import core, search_external_subtitles

from languages.custom_lang import CustomLanguage
from app.database import (
    get_profiles_list,
    get_profile_cutoff,
    normalize_profile_hi_value,
    TableMovies,
    TableHistoryMovie,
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
from radarr.history import history_log_movie
from app.jobs_queue import jobs_queue
from subtitles.adaptive_searching import is_search_given_up
from subtitles.mismatch import prune_mismatches_for_media
from subtitles.embedded_hidden import hidden_languages, is_track_hidden
from arr_instances.resolution import scoped

gc.enable()


def store_subtitles_movie(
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
    # Take it from the caller when it knows. Resolving it here from the path
    # cannot be done reliably: path is not unique across instances, and
    # per-instance mappings can point the same remote path at two different
    # local files. Falling back to the lookup keeps the default and
    # single-instance path byte-identical to legacy behaviour.
    if arr_instance_id is not None:
        owner_instance_id = arr_instance_id
    else:
        owner_row = database.execute(
            select(TableMovies.arr_instance_id).where(TableMovies.path == original_path)
        ).first()
        owner_instance_id = owner_row.arr_instance_id if owner_row else None

    def _pr(p):
        return path_mappings.path_replace_instance(p, owner_instance_id, "movie")

    def _prr(p):
        return path_mappings.path_replace_reverse_instance(
            p, owner_instance_id, "movie"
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
            item = database.execute(
                scoped(
                    select(
                        TableMovies.id,
                        TableMovies.movie_file_id,
                        TableMovies.file_size,
                        TableMovies.subtitles,
                        TableMovies.profileId,
                    ).where(TableMovies.path == original_path),
                    TableMovies.arr_instance_id,
                    owner_instance_id,
                )
            ).first()
            if not item:
                logging.exception(
                    f"BAZARR error when trying to select this movie from database: {reversed_path}"  # noqa: G004
                )
            else:
                ignore_signs_only = False
                try:
                    from app.database import get_profiles_list
                    from subtitles.language_profiles import extract_profile_anime_prefs

                    if item.profileId is not None:
                        ignore_signs_only = extract_profile_anime_prefs(
                            get_profiles_list(item.profileId)
                        )["ignore_signs_only_tracks"]
                except Exception:
                    ignore_signs_only = False
                # Tracks the user hid on this movie are skipped, so they neither
                # list nor satisfy their language, which makes it wanted again.
                hidden = hidden_languages(
                    database,
                    "movie",
                    [item.id],
                    owner_instance_id,
                    include_streams=True,
                )
                previous_embedded = embedded_codecs_by_language(item.subtitles)
                try:
                    subtitle_languages = embedded_subs_reader(
                        reversed_path,
                        file_size=item.file_size,
                        movie_file_id=item.movie_file_id,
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
                                f"BAZARR unable to index this unrecognized language: {subtitle_language} "  # noqa: G004
                                f"({error})"
                            )
                except Exception:
                    logging.exception(
                        f"BAZARR error when trying to analyze this {os.path.splitext(reversed_path)[1]} file: "  # noqa: G004
                        f"{reversed_path}"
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
                        TableHistoryMovie,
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
                        select(TableMovies.subtitles).where(
                            TableMovies.path == original_path
                        ),
                        TableMovies.arr_instance_id,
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
                    "movie",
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
                        update(TableMovies)
                        .values(subtitles=str(actual_subtitles))
                        .where(TableMovies.path == original_path),
                        TableMovies.arr_instance_id,
                        owner_instance_id,
                    )
                )
        matching_movies = database.execute(
            scoped(
                select(
                    TableMovies.id,
                    TableMovies.radarrId,
                    TableMovies.arr_instance_id,
                ).where(TableMovies.path == original_path),
                TableMovies.arr_instance_id,
                owner_instance_id,
            )
        ).all()

        from subtitles.inventory import safe_sync_item_inventory

        for movie in matching_movies:
            if movie:
                safe_sync_item_inventory("movie", movie.id, session=database)
                logging.debug(
                    f"BAZARR subtitles found for this movie: {actual_subtitles}"  # noqa: G004
                )
                # Scope the missing-subtitle recompute to the owning instance
                # (no-op for the default/single-instance path).
                list_missing_subtitles_movies(
                    no=movie.radarrId, arr_instance_id=movie.arr_instance_id
                )
                if embedded_languages:
                    # Pass the DB-side path (original_path), not the local
                    # filesystem path. history_log_movie stores result.path
                    # verbatim, and download history rows store DB-side paths
                    # via path_replace_reverse_movie. Embedded rows must match
                    # so path comparisons line up in path-mapped installs.
                    _log_embedded_history_movie(
                        movie.radarrId,
                        embedded_languages,
                        original_path,
                        arr_instance_id=movie.arr_instance_id,
                    )
            else:
                logging.debug(
                    f"BAZARR haven't been able to update existing subtitles to DB: {actual_subtitles}"  # noqa: G004
                )
    else:
        logging.debug("BAZARR this file doesn't seems to exist or isn't accessible.")

    logging.debug(f"BAZARR ended subtitles indexing for this file: {reversed_path}")  # noqa: G004

    return actual_subtitles


def _log_embedded_history_movie(
    radarr_id, embedded_languages, reversed_path, arr_instance_id=None
):
    """Record source-quality history entries for newly detected embedded subtitles.

    Why: Embedded subtitle tracks come from disc/streaming rips and are source
    quality, but previously had no score in history so they appeared as unknown
    quality and could be wrongly targeted for upgrade.
    What: For each embedded language not already recorded, writes a
    TableHistoryMovie entry with action=7 (EmbeddedSource) and score=score_out_of
    (100%). A history lookup deduplicates so re-indexing the same movie does not
    duplicate entries.
    Test: Index a movie with an embedded track twice; assert exactly one action=7
    row exists for that movie+language with score == score_out_of.
    """
    try:
        _, score_out_of, _ = _get_scores("movie")

        for lang in embedded_languages:
            # Forced wins over HI in the recorded code (see
            # embedded_history_language): a forced and HI track must not be
            # recorded as plain HI. The same code serves the dedup lookup and the
            # written row, so a re-index finds the row it wrote.
            canonical = embedded_history_language(lang)
            base, *variants = canonical.split(":")
            is_hi = "hi" in variants
            is_forced = "forced" in variants
            # Dedup: skip if we already logged action=7 for this movie+language
            # of this video file. The path is part of the key because the upgrade
            # check matches an Embedded Source row to a download by video path: a
            # video replaced at a new path needs a row of its own, and the old
            # path's row says nothing about the new file.
            # Not atomic under AUTOCOMMIT. Concurrent indexing of the same movie
            # could produce duplicates, but this is rare in practice and consistent
            # with how other parts of Bazarr dedup history entries.
            # Scope the dedup to the owning instance (#156): a radarrId shared
            # across instances must not let one instance's embedded row suppress
            # another's. No-op for the default/single-instance path.
            existing = database.execute(
                scoped(
                    select(TableHistoryMovie.id)
                    .where(TableHistoryMovie.radarrId == radarr_id)
                    .where(TableHistoryMovie.language == canonical)
                    .where(TableHistoryMovie.video_path == reversed_path)
                    .where(TableHistoryMovie.action == 7),
                    TableHistoryMovie.arr_instance_id,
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
            history_log_movie(
                action=7,
                radarr_id=radarr_id,
                result=result,
                fake_provider="embedded",
                fake_score=score_out_of,
                arr_instance_id=arr_instance_id,
            )
    except Exception:
        logging.exception(
            "BAZARR error writing embedded subtitle history for movie %s", radarr_id
        )


def list_missing_subtitles_movies(no=None, arr_instance_id=None, cancel=None):
    stmt = select(
        TableMovies.radarrId,
        TableMovies.id,
        TableMovies.subtitles,
        TableMovies.failedAttempts,
        TableMovies.profileId,
        TableMovies.audio_language,
    )

    # Scope to the owning instance when supplied (no-op for the default path).
    if no:
        movies_subtitles = database.execute(
            scoped(
                stmt.where(TableMovies.radarrId == no),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        ).all()
    else:
        movies_subtitles = database.execute(stmt).all()

    use_embedded_subs = settings.general.use_embedded_subs

    matches_audio = lambda language: any(  # noqa: E731
        x["code2"] == language["language"]
        for x in get_audio_profile_languages(movie_subtitles.audio_language)
    )

    for movie_subtitles in movies_subtitles:
        # Raises when the job running this was stopped.
        if cancel is not None:
            cancel()
        missing_subtitles_text = "[]"
        if movie_subtitles.profileId:
            # get desired subtitles
            desired_subtitles_temp = get_profiles_list(
                profile_id=movie_subtitles.profileId
            )
            desired_subtitles_list = []
            if desired_subtitles_temp:
                for language in desired_subtitles_temp["items"]:
                    # .get, not [...]: the optional audio keys are added to
                    # existing items by a startup migration, so an item saved
                    # between two startups can lack them entirely and every
                    # indexing pass then died on a KeyError. Absent means the
                    # user set no audio restriction, which is "False": the
                    # language stays desired.
                    if language.get("audio_exclude") == "True":
                        if matches_audio(language):
                            continue
                    if language.get("audio_only_include") == "True":
                        if not matches_audio(language):
                            continue
                    desired_subtitles_list.append(
                        {
                            "language": language["language"],
                            "forced": language["forced"],
                            "hi": normalize_profile_hi_value(language.get("hi")),
                        }
                    )

            # get existing subtitles
            actual_subtitles_list = []
            if movie_subtitles.subtitles is not None:
                if use_embedded_subs:
                    actual_subtitles_temp = ast.literal_eval(movie_subtitles.subtitles)
                else:
                    actual_subtitles_temp = [
                        x for x in ast.literal_eval(movie_subtitles.subtitles) if x[1]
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
                    actual_subtitles_list.append(
                        {"language": lang, "forced": str(forced), "hi": str(hi)}
                    )

            # check if cutoff is reached and skip any further check
            cutoff_met = False
            cutoff_temp_list = get_profile_cutoff(profile_id=movie_subtitles.profileId)

            if cutoff_temp_list:
                for cutoff_temp in cutoff_temp_list:
                    cutoff_language = {
                        "language": cutoff_temp["language"],
                        "forced": cutoff_temp["forced"],
                        "hi": normalize_profile_hi_value(cutoff_temp.get("hi")),
                    }
                    # Same items, same missing keys, same default.
                    if cutoff_temp.get(
                        "audio_only_include"
                    ) == "True" and not matches_audio(cutoff_temp):
                        # We don't want subs in this language unless it matches
                        # the audio. Don't use it to meet the cutoff.
                        continue
                    elif cutoff_temp.get("audio_exclude") == "True" and matches_audio(
                        cutoff_temp
                    ):
                        # The cutoff is met through one of the audio tracks.
                        cutoff_met = True
                    elif cutoff_language in actual_subtitles_list:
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
                        in actual_subtitles_list
                    ):
                        cutoff_met = True

            if cutoff_met:
                missing_subtitles_text = str([])
            else:
                # get difference between desired and existing subtitles
                missing_subtitles_list = []
                for item in desired_subtitles_list:
                    if item not in actual_subtitles_list:
                        missing_subtitles_list.append(item)  # noqa: PERF401

                    # remove missing that have forced or hi subtitles for this language in existing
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
                    if is_search_given_up(lang, movie_subtitles.failedAttempts):
                        continue
                    missing_subtitles_output_list.append(lang)

                missing_subtitles_text = str(missing_subtitles_output_list)

        database.execute(
            scoped(
                update(TableMovies)
                .values(missing_subtitles=missing_subtitles_text)
                .where(TableMovies.radarrId == movie_subtitles.radarrId),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        )

        # See the note in the series indexer: this is the one path every
        # subtitle arrival goes through.
        prune_mismatches_for_media("movie", movie_subtitles.id, missing_subtitles_text)

        event_stream(type="movie", payload=movie_subtitles.radarrId)
        event_stream(
            type="movie-wanted", action="update", payload=movie_subtitles.radarrId
        )
    event_stream(type="badges")


def movies_full_scan_subtitles(job_id=None, use_cache=None, wait_for_completion=False):
    if not job_id:
        jobs_queue.add_job_from_function(
            "Indexing all existing movies subtitles",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return

    if use_cache is None:
        use_cache = settings.radarr.use_ffprobe_cache

    # The owner comes along, because store_subtitles_movie now scopes its write
    # to it: without it every row sharing a path would resolve to the same
    # arbitrary owner and the other instances would never be indexed at all.
    movies = database.execute(
        select(TableMovies.path, TableMovies.title, TableMovies.arr_instance_id)
    ).all()

    jobs_queue.update_job_progress(
        job_id=job_id, progress_max=len(movies), progress_message="Indexing"
    )
    ownership_index = SyncOutputOwnerIndex()
    for i, movie in enumerate(movies, start=1):
        jobs_queue.update_job_progress(
            job_id=job_id, progress_value=i, progress_message=movie.title
        )
        store_subtitles_movie(
            movie.path,
            path_mappings.path_replace_instance(
                movie.path, movie.arr_instance_id, "movie"
            ),
            use_cache=use_cache,
            arr_instance_id=movie.arr_instance_id,
            ownership_index=ownership_index,
        )

    logging.info("BAZARR All existing movie subtitles indexed from disk.")

    jobs_queue.update_job_name(
        job_id=job_id, new_job_name="Indexed all existing movies subtitles"
    )

    gc.collect()


def movies_scan_subtitles(no, arr_instance_id=None):
    movies = database.execute(
        scoped(
            select(TableMovies.path, TableMovies.arr_instance_id)
            .where(TableMovies.radarrId == no)
            .order_by(TableMovies.radarrId),
            TableMovies.arr_instance_id,
            arr_instance_id,
        )
    ).all()

    ownership_index = SyncOutputOwnerIndex()
    for movie in movies:
        store_subtitles_movie(
            movie.path,
            path_mappings.path_replace_instance(
                movie.path, movie.arr_instance_id, "movie"
            ),
            use_cache=False,
            arr_instance_id=movie.arr_instance_id,
            ownership_index=ownership_index,
        )


def movies_scan_disk(radarr_id, arr_instance_id=None, job_id=None):
    """Scan disk for one movie from its detail page, as a queued job."""
    if not job_id:
        return jobs_queue.add_job_from_function(
            "Scanning disk for movie subtitles", is_progress=False, return_existing=True
        )

    from app.job_errors import reason_of
    from app.jobs_queue import JobFailed

    movie = database.execute(
        scoped(
            select(TableMovies.title).where(TableMovies.radarrId == radarr_id),
            TableMovies.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    if not movie:
        raise JobFailed(
            f"Scanning disk failed: movie {radarr_id} is no longer in the library"
        )
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Scanning disk for {movie.title}"
    )
    try:
        movies_scan_subtitles(radarr_id, arr_instance_id=arr_instance_id)
    except Exception as error:
        raise JobFailed(
            f"Scanning disk for {movie.title} failed: {reason_of(error)}"
        ) from error
    event_stream(type="movie", payload=radarr_id)
