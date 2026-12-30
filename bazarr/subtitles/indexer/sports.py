"""Subtitle discovery and profile state for exact, owned sports file rows."""

import ast
import logging
import os
import pickle
import time
from types import SimpleNamespace

from sqlalchemy import select
from subliminal_patch import core, search_external_subtitles
from subliminal_patch.score import MAX_SCORES

from app.config import settings
from app.jobs_queue import jobs_queue, JobCancelled
from app.database import (
    database,
    get_audio_profile_languages,
    get_profile_cutoff,
    get_profiles_list,
    normalize_profile_hi_value,
    TableArrInstances,
    TableHistorySports,
    TableSportsEvents,
)
from languages.custom_lang import CustomLanguage
from languages.get_languages import alpha2_from_alpha3, get_language_set
from sportarr.analysis import parse_video_metadata
from sportarr.connection import check_cancelled
from sportarr.db import sports_transaction
from sportarr.identity import resolve_event_in_session
from sportarr.parser import positive_id
from sportarr.settings import get_sports_settings
from sportarr.sync.leagues import notify, require_sportarr
from subtitles.adaptive_searching import is_search_given_up
from subtitles.embedded_hidden import hidden_languages, is_track_hidden
from subtitles.mismatch import prune_mismatches_for_media
from subtitles.indexer.entries import embedded_entry
from subtitles.indexer.utils import (
    add_combined_outputs,
    add_sync_engine_outputs,
    embedded_codecs_by_language,
    embedded_history_language,
    get_external_subtitles_path,
    guess_external_subtitles,
    normalize_subtitle_language_variant,
    note_uncounted_track,
    retract_embedded_history,
    subtitle_language_with_combined_modifier,
    subtitle_language_with_sync_modifier,
)
from subtitles.tools.subsync_engines import SyncOutputOwnerIndex, subtitle_write_locks
from utilities.helper import get_subtitle_destination_folder, get_target_folder
from utilities.path_mappings import apply_sports_mapping, read_sports_mappings
from utilities.video_analyzer import audio_languages_from_metadata
from utilities.video_analyzer import embedded_subtitles_from_metadata


def _file_signature(context, row, mappings):
    stat = os.stat(context.mapped_path)
    return (
        context.event_id,
        context.arr_instance_id,
        context.file_id,
        context.original_path,
        context.mapped_path,
        os.path.realpath(context.mapped_path),
        mappings,
        row.file_size,
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
    )


def _read_from_this_file(read_from, context, row, mappings):
    """Whether the last good read, by its signature, is of the file the row
    names now, as far as an outage lets anyone tell: the same event and owner,
    upstream file and size, mapped path, and the same local path for every
    stored sidecar. Mapping edits that move neither are not a change.

    A replacement with the same upstream identity cannot be told apart while
    the file cannot be reached; once it can, its inode and times differ from
    the signature and force a new read.
    """
    if not isinstance(read_from, tuple) or len(read_from) < 8:
        return False
    identity = (
        context.event_id,
        context.arr_instance_id,
        context.file_id,
        context.original_path,
        context.mapped_path,
        row.file_size,
    )
    if tuple(read_from[:5]) + (read_from[7],) != identity:
        return False
    if read_from[6] == mappings:
        return True
    try:
        before, now = read_sports_mappings(read_from[6]), read_sports_mappings(mappings)
        sidecars = [
            entry[1]
            for entry in ast.literal_eval(row.subtitles or "[]")
            if isinstance(entry, (list, tuple))
            and len(entry) > 1
            and isinstance(entry[1], str)
        ]
        return all(
            apply_sports_mapping(path, before) == apply_sports_mapping(path, now)
            for path in sidecars
        )
    except (ValueError, SyntaxError, TypeError):
        return False


def _last_read(row):
    """The signature of the row's last good read, kept across invalidations."""
    read_from = _stored_cache(row).get("sports_file")
    return read_from if isinstance(read_from, tuple) else None


def _forget_another_files_listing(row, context, mappings):
    """Empty the listing when the last good read was of another file.

    Runs wherever the row is about to keep its listing without a fresh index
    or to record a newer read, reachable or not: a listing only survives a
    failure of the file it was read from. True when it emptied the listing.
    """
    read_from = _last_read(row)
    if read_from is None or _read_from_this_file(read_from, context, row, mappings):
        return False
    row.subtitles = "[]"
    row.missing_subtitles = str(
        _missing(context.profile_id, [], row.audio_language, row.failedAttempts)
    )
    return True


def _stored_cache(row):
    """The row's cached metadata whatever file it was read from, or {}."""
    try:
        data = pickle.loads(row.ffprobe_cache)
    except (TypeError, ValueError, EOFError, pickle.UnpicklingError):
        return {}
    return data if isinstance(data, dict) else {}


def _snapshot(event_id, owner, cancel=None):
    check_cancelled(cancel)
    context = resolve_event_in_session(database, event_id, owner)
    instance = require_sportarr(database, context.arr_instance_id)
    row = database.get(TableSportsEvents, event_id, populate_existing=True)
    if row is None:
        raise ValueError("Sports event not found for this owner")
    mappings = instance.path_mappings
    try:
        signature = _file_signature(context, row, mappings)
    except OSError:
        with sports_transaction(database) as session:
            check_cancelled(cancel)
            require_sportarr(session, context.arr_instance_id)
            current = resolve_event_in_session(
                session, event_id, context.arr_instance_id
            )
            if current == context:
                row = session.get(
                    TableSportsEvents,
                    event_id,
                    populate_existing=True,
                    with_for_update=True,
                )
                cached = _stored_cache(row)
                if _forget_another_files_listing(row, context, mappings):
                    # A new mapping or a new upstream file points at a file that
                    # cannot be reached. Do not keep displaying subtitles from
                    # the previous file while a later repair retries.
                    row.ffprobe_cache = None
                elif cached:
                    # The same file, unreachable for now: a share that dropped,
                    # a permission error. The listing stays, and the row is
                    # left unindexed so the next sync or scan retries it. The
                    # cached read stays too, so a later outage can still tell
                    # this file from a moved one.
                    row.ffprobe_cache = pickle.dumps(
                        cached | {"sports_indexed": False}, pickle.HIGHEST_PROTOCOL
                    )
                session.flush()
                check_cancelled(cancel)
        raise
    check_cancelled(cancel)
    return context, mappings, signature


def _validated_row(session, context, signature, cancel=None):
    check_cancelled(cancel)
    # Lock the owner before re-resolving context. SQLite's BEGIN IMMEDIATE is
    # supplied by sports_transaction; PostgreSQL also locks the exact file row.
    instance = require_sportarr(session, context.arr_instance_id)
    current = resolve_event_in_session(
        session, context.event_id, context.arr_instance_id
    )
    row = session.execute(
        select(TableSportsEvents)
        .where(
            TableSportsEvents.id == context.event_id,
            TableSportsEvents.arr_instance_id == context.arr_instance_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    if (
        current != context
        or _file_signature(current, row, instance.path_mappings) != signature
    ):
        raise ValueError("Sports file changed during subtitle indexing")
    check_cancelled(cancel)
    return row


def _cached(row, signature):
    try:
        data = pickle.loads(row.ffprobe_cache)
        if isinstance(data, dict) and data.get("sports_file") == signature:
            return data
    except (TypeError, ValueError, EOFError, pickle.UnpicklingError):
        pass
    return {}


def _metadata(context, signature, cached, use_cache, cancel=None):
    check_cancelled(cancel)
    parser = settings.general.embedded_subtitles_parser
    if use_cache and cached.get(parser):
        return cached
    data = parse_video_metadata(
        context.mapped_path,
        os.path.getsize(context.mapped_path),
        use_cache=False,
        cancel=cancel,
    )
    check_cancelled(cancel)
    if not data or not data.get(parser):
        raise OSError("Could not analyze sports video")
    return data | {"sports_file": signature}


def parse_sports_video_metadata(
    event_id, arr_instance_id=None, use_cache=True, file=None, *, cancel=None
):
    """Probe one local event and publish cache only while its ownership still matches."""
    context, mappings, signature = _snapshot(event_id, arr_instance_id, cancel)
    if file is not None and file != context.mapped_path:
        raise ValueError("Sports probe path does not match the local event")
    row = database.get(TableSportsEvents, event_id, populate_existing=True)
    data = _metadata(context, signature, _cached(row, signature), use_cache, cancel)
    with sports_transaction(database) as session:
        row = _validated_row(session, context, signature, cancel)
        # The signature published below replaces the one the listing was read
        # from, so a listing of another file cannot stay behind it.
        _forget_another_files_listing(row, context, mappings)
        # A probe alone must never turn a pending subtitle scan into a completed one.
        data = data | {
            "sports_indexed": bool(_cached(row, signature).get("sports_indexed"))
        }
        row.ffprobe_cache = pickle.dumps(data, pickle.HIGHEST_PROTOCOL)
        session.flush()
        check_cancelled(cancel)
    return data


def _missing(profile_id, subtitles, audio_language, failed_attempts, *, profile=None):
    if profile_id is None:
        return []
    supplied_profile = profile is not None
    profile = profile if supplied_profile else get_profiles_list(profile_id=profile_id)
    if not profile:
        return []
    audio = {item["code2"] for item in get_audio_profile_languages(audio_language)}
    actual = set()
    for language, path, *_ in subtitles:
        if not path and not settings.general.use_embedded_subs:
            continue
        base, *variants = language.split(":")
        if any(item.startswith("combined-") for item in variants):
            continue
        actual.add((base, "forced" in variants, "hi" in variants))
        if "hi" in variants and "forced" not in variants:
            actual.add((base, False, False))

    def key(item):
        return (
            item["language"],
            item["forced"] == "True",
            normalize_profile_hi_value(item.get("hi")) == "True",
        )

    def audio_allowed(item):
        return item.get("audio_only_include") != "True" or item["language"] in audio

    def excluded(item):
        return item.get("audio_exclude") == "True" and item["language"] in audio

    cutoff = (
        [
            item
            for item in profile["items"]
            if profile.get("cutoff") in (item["id"], 65535)
        ]
        if supplied_profile
        else get_profile_cutoff(profile_id)
    )
    for item in cutoff or []:
        if audio_allowed(item) and (excluded(item) or key(item) in actual):
            return []
    missing = []
    for item in profile["items"]:
        if not audio_allowed(item) or excluded(item) or key(item) in actual:
            continue
        base, forced, hi = key(item)
        lang = base + (":forced" if forced else ":hi" if hi else "")
        if is_search_given_up(lang, failed_attempts or "[]"):
            continue
        missing.append(lang)
    return missing


def _external(context, mappings, ownership_index, cancel=None):
    check_cancelled(cancel)
    dest_folder = get_subtitle_destination_folder()
    # Discovery also searches CUSTOM_PATHS. Set this in the same way as the
    # existing indexers; the destination policy is global for all media kinds.
    core.CUSTOM_PATHS = [dest_folder] if dest_folder else []
    found = search_external_subtitles(
        context.mapped_path,
        languages=get_language_set(),
        only_one=settings.general.single_language,
    )
    folder = get_target_folder(context.mapped_path, create=False) or os.path.dirname(
        context.mapped_path
    )
    found = add_sync_engine_outputs(
        folder, found, video_path=context.mapped_path, ownership_index=ownership_index
    )
    found = add_combined_outputs(
        folder, found, video_filename=os.path.basename(context.mapped_path)
    )
    reverse = lambda path: apply_sports_mapping(path, mappings, reverse=True)  # noqa: E731
    actual = []
    for subtitle, language in found.items():
        check_cancelled(cancel)
        path = get_external_subtitles_path(context.mapped_path, subtitle)
        if not path or not os.path.isfile(path):
            continue
        # Existing sidecars may be beside the video even when new downloads go
        # into a configured folder. Analyze the actual discovered file.
        language = guess_external_subtitles(
            os.path.dirname(path), {subtitle: language}, "sports", path_reverse=reverse
        )[subtitle]
        if not language or not alpha2_from_alpha3(language.alpha3):
            continue
        custom = CustomLanguage.found_external(subtitle, path)
        code = custom or normalize_subtitle_language_variant(
            str(language), forced=language.forced, hi=language.hi
        )
        if code.split(":")[0] == "und":
            continue
        code = subtitle_language_with_sync_modifier(code, subtitle)
        code = subtitle_language_with_combined_modifier(code, subtitle)
        actual.append([code, reverse(path), os.stat(path).st_size])
    check_cancelled(cancel)
    return actual


def store_subtitles_sports(
    event_id, arr_instance_id=None, *, use_cache=None, ownership_index=None, cancel=None
):
    """Index an exact playable-file row. Failures leave the row retryable."""
    context, raw_mappings, signature = _snapshot(event_id, arr_instance_id, cancel)
    mappings = read_sports_mappings(raw_mappings)
    instance = require_sportarr(database, context.arr_instance_id)
    if use_cache is None:
        use_cache = get_sports_settings(instance)["use_ffprobe_cache"]
    destination = os.path.join(
        get_target_folder(context.mapped_path, create=False)
        or os.path.dirname(context.mapped_path),
        ".destination",
    )
    with subtitle_write_locks(context.mapped_path, destination, cancel=cancel):
        with sports_transaction(database) as session:
            row = _validated_row(session, context, signature, cancel)
            cached = _cached(row, signature)
            # Set when the listing belongs to another file and is emptied, so
            # the signature of that file's read goes with it.
            forgotten = False
            if not cached:
                # The listing of this same file stays: this commits before the
                # probe below, and a probe that cannot run leaves the row as it
                # stands here, so an emptied listing would show no subtitles at
                # all, external files included, until the next good index
                # replaces it. A listing read from another file, by a new
                # mapping or upstream file, is emptied.
                row.failedAttempts = "[]"
                forgotten = _forget_another_files_listing(row, context, raw_mappings)
                # Recomputed for the reset attempts, from the listing the row
                # keeps, since a failed probe leaves this value in place too.
                # The Wanted query filters on missing_subtitles != '[]', so a
                # value from the old attempts could keep a language the new
                # file should be searched for out of Wanted.
                try:
                    kept = ast.literal_eval(row.subtitles or "[]")
                    row.missing_subtitles = str(
                        _missing(
                            context.profile_id,
                            kept,
                            row.audio_language,
                            row.failedAttempts,
                        )
                    )
                except (ValueError, SyntaxError, TypeError):
                    # A listing that cannot be read must not block the index
                    # that would replace it.
                    row.subtitles = "[]"
                    row.missing_subtitles = str(
                        _missing(
                            context.profile_id,
                            [],
                            row.audio_language,
                            row.failedAttempts,
                        )
                    )
            if cached:
                row.ffprobe_cache = pickle.dumps(
                    cached | {"sports_indexed": False}, pickle.HIGHEST_PROTOCOL
                )
            else:
                # The metadata no longer applies, but the signature of the last
                # good read stays with the listing it produced, so the
                # stat-failure path in _snapshot can still tell a moved file
                # from this one. _cached matches it only if the file is exactly
                # that one again, and then finds no metadata to reuse.
                read_from = None if forgotten else _last_read(row)
                row.ffprobe_cache = (
                    pickle.dumps(
                        {"sports_file": read_from, "sports_indexed": False},
                        pickle.HIGHEST_PROTOCOL,
                    )
                    if read_from
                    else None
                )
            session.flush()
        data = cached | {"sports_file": signature}
        actual = []
        # Parsed once and shared: embedded subtitles and audio track languages
        # come out of the same blob, and probing a multi-GB file twice for it
        # would be wasteful.
        if (
            settings.general.use_embedded_subs
            or settings.general.parse_embedded_audio_track
        ):
            data = _metadata(context, signature, cached, use_cache, cancel)
        embedded_codes = []
        # Tracks the file holds but the indexer does not count (hidden, or skipped
        # by an ignore switch), by the language their Embedded Source rows record.
        uncounted_codes = {}
        if settings.general.use_embedded_subs:
            # Hidden tracks are skipped: not listed, and not counted by _missing.
            hidden = hidden_languages(
                database,
                "sports",
                [context.event_id],
                context.arr_instance_id,
                include_streams=True,
            )
            for track in embedded_subtitles_from_metadata(data):
                language, forced, hi, codec = track[:4]
                title = track[4] if len(track) > 4 else None
                stream_index = getattr(track, "stream_index", None)
                if codec and (
                    (settings.general.ignore_pgs_subs and codec.lower() == "pgs")
                    or (
                        settings.general.ignore_vobsub_subs
                        and codec.lower() == "vobsub"
                    )
                    or (settings.general.ignore_ass_subs and codec.lower() == "ass")
                ):
                    if alpha2_from_alpha3(language):
                        note_uncounted_track(
                            uncounted_codes,
                            normalize_subtitle_language_variant(
                                alpha2_from_alpha3(language), forced=forced, hi=hi
                            ),
                            codec,
                        )
                    continue
                code = alpha2_from_alpha3(language)
                if code:
                    code = normalize_subtitle_language_variant(
                        code, forced=forced, hi=hi
                    )
                    if is_track_hidden(hidden, code, stream_index):
                        note_uncounted_track(uncounted_codes, code, codec, hidden=True)
                        continue
                    actual.append(
                        embedded_entry(code, codec, title, stream_index=stream_index)
                    )
                    embedded_codes.append(code)
        actual.extend(_external(context, mappings, ownership_index, cancel))
        with sports_transaction(database) as session:
            row = _validated_row(session, context, signature, cancel)
            previous = embedded_codecs_by_language(row.subtitles)
            row.subtitles = str(actual)
            # Written BEFORE _missing reads it: the audio_exclude and
            # audio_only_include profile rules are evaluated off this column,
            # and Sportarr itself reports no audio metadata at all, so ffprobe
            # is the only source there has ever been.
            if settings.general.parse_embedded_audio_track:
                row.audio_language = str(
                    audio_languages_from_metadata(data, context.mapped_path)
                )
            missing_subtitles_text = str(
                _missing(
                    context.profile_id, actual, row.audio_language, row.failedAttempts
                )
            )
            row.missing_subtitles = missing_subtitles_text
            row.ffprobe_cache = pickle.dumps(
                data | {"sports_indexed": True}, pickle.HIGHEST_PROTOCOL
            )
            session.flush()
            check_cancelled(cancel)
            # Committed with the index: an account of the tracks read from the
            # file, not a separate event that could land without its media state.
            # A failed delete would abort this transaction, so it is not guarded.
            retract_embedded_history(
                session,
                TableHistorySports,
                context.original_path,
                uncounted_codes,
                embedded_codes,
                previous,
                context.arr_instance_id,
                guard=False,
            )
            _log_embedded_history(session, context, embedded_codes, cancel)
            # The transaction session flushes only what this block flushes, so
            # the history rows above stay pending until they are flushed too.
            session.flush()
    # Every way a subtitle can arrive ends here, exactly as it does for series
    # and movies, which is what makes this the right place to retire a
    # release-type mismatch. Sports mismatches are written by the automatic
    # search and read by the sports Wanted page. The manual save and upload
    # paths clear their own language through clear_mismatch_after_manual_save,
    # deliberately: that one does not depend on the indexer being reached or on
    # profile state. This is the safety net under every other arrival, not a
    # replacement for it, and the overlap is intended.
    # Outside the publication transaction, the way the sibling indexers run it:
    # this never raises, and a failed statement inside would abort the commit
    # that just recorded the index.
    prune_mismatches_for_media("sports", context.event_id, missing_subtitles_text)
    from subtitles.inventory import safe_sync_item_inventory

    safe_sync_item_inventory("sports", context.event_id, session=database)
    check_cancelled(cancel)
    notify([event_id])
    return actual


def _log_embedded_history(session, context, embedded_codes, cancel=None):
    """Record one source-quality history row per newly detected embedded track.

    Mirrors the series and movies indexers: each embedded language writes an
    action=7 (EmbeddedSource) row with a full score, and a history lookup
    deduplicates so re-indexing the same event does not grow the table. The
    tracks live inside the video file, so the rows carry no sidecar path; the
    video path pins which file the tracks were read from, which is the "path"
    half of the event+language+path dedup.
    """
    from sportarr.subtitles import sports_history

    for code in embedded_codes:
        check_cancelled(cancel)
        # The same code the series and movies indexers record: forced wins over
        # HI, so a forced and HI track is not recorded as plain HI.
        canonical = embedded_history_language(code)
        existing = session.execute(
            select(TableHistorySports.id)
            .where(TableHistorySports.event_id == context.event_id)
            .where(TableHistorySports.arr_instance_id == context.arr_instance_id)
            .where(TableHistorySports.language == canonical)
            .where(TableHistorySports.action == 7)
            .where(TableHistorySports.video_path == context.original_path)
        ).first()
        if existing:
            continue
        result = SimpleNamespace(
            message=f"{canonical} embedded subtitles detected.",
            path=context.original_path,
            language_code=canonical,
            provider="embedded",
            score=MAX_SCORES["movie"],
            subs_id=None,
            subs_path=None,
            matched=[],
            not_matched=[],
        )
        sports_history(session, context, result, action=7)


def refresh_sports_files(event_ids, arr_instance_id, cancel=None):
    """Retry incomplete scans, including files changed only by path mapping."""
    check_cancelled(cancel)
    index = SyncOutputOwnerIndex()
    for event_id in event_ids:
        check_cancelled(cancel)
        try:
            context, _, signature = _snapshot(event_id, arr_instance_id, cancel)
            row = database.get(TableSportsEvents, event_id, populate_existing=True)
            if not _cached(row, signature).get("sports_indexed"):
                store_subtitles_sports(
                    event_id,
                    context.arr_instance_id,
                    ownership_index=index,
                    cancel=cancel,
                )
        except Exception:
            check_cancelled(cancel)
            logging.exception(
                "Could not index sports event %s for owner %s; next sync will retry",
                event_id,
                arr_instance_id,
            )
    check_cancelled(cancel)


def _events(event_id=None, league_id=None, arr_instance_id=None):
    for value in (event_id, league_id, arr_instance_id):
        if value is not None and not positive_id(value):
            raise ValueError("Sports filters require positive local IDs")
    query = (
        select(TableSportsEvents.id, TableSportsEvents.arr_instance_id)
        .join(
            TableArrInstances, TableSportsEvents.arr_instance_id == TableArrInstances.id
        )
        .where(TableArrInstances.kind == "sportarr", TableArrInstances.enabled == 1)
    )
    if arr_instance_id is not None:
        require_sportarr(database, arr_instance_id)
        query = query.where(TableSportsEvents.arr_instance_id == arr_instance_id)
    if event_id is not None:
        context = resolve_event_in_session(database, event_id, arr_instance_id)
        if league_id is not None and context.league_id != league_id:
            raise ValueError("Sports event does not belong to this league")
        query = query.where(TableSportsEvents.id == event_id)
    if league_id is not None:
        from sportarr.library import get_league

        if get_league(database, league_id, arr_instance_id) is None:
            raise ValueError("Sports league not found for this owner")
        query = query.where(TableSportsEvents.league_id == league_id)
    return database.execute(query.order_by(TableSportsEvents.id)).all()


def list_missing_subtitles_sports(
    event_id=None, league_id=None, arr_instance_id=None, cancel=None
):
    ids = _events(event_id, league_id, arr_instance_id)
    for local_id, owner in ids:
        # Raises when the job running this was stopped.
        if cancel is not None:
            cancel()
        with sports_transaction(database) as session:
            require_sportarr(session, owner)
            context = resolve_event_in_session(session, local_id, owner)
            row = session.execute(
                select(TableSportsEvents)
                .where(
                    TableSportsEvents.id == local_id,
                    TableSportsEvents.arr_instance_id == owner,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one()
            row.missing_subtitles = str(
                _missing(
                    context.profile_id,
                    ast.literal_eval(row.subtitles or "[]"),
                    row.audio_language,
                    row.failedAttempts,
                )
            )
            session.flush()
    notify([local_id for local_id, _ in ids])


class _ScanJobSignal:
    def __init__(self, job_id):
        self.job_id = job_id

    def is_set(self):
        # The queue raises JobCancelled so callers retain the cancelled outcome.
        jobs_queue.update_job_progress(job_id=self.job_id)
        return False

    def wait(self, timeout):
        time.sleep(timeout)
        return self.is_set()


def sports_full_scan_subtitles(
    job_id=None,
    arr_instance_id=None,
    *,
    wait_for_completion=False,
    refresh_audio=False,
    audio_mode=None,
    audio_refresh_id=None,
):
    # Settings saves supply a distinct refresh ID: both modes can already be
    # running when a later save needs another scan. Jobs use the latest setting.
    if not job_id:
        if not _events(arr_instance_id=arr_instance_id):
            return
        if refresh_audio and audio_mode is None:
            # Direct refresh requests retain same-mode deduplication.
            audio_mode = bool(settings.general.parse_embedded_audio_track)
        return jobs_queue.add_job_from_function(
            "Indexing sports subtitles",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
    cancel = _ScanJobSignal(job_id)
    check_cancelled(cancel)
    if refresh_audio and not settings.general.parse_embedded_audio_track:
        # Parsed audio replaces the upstream value in the local row. Restore
        # that value through the owned reconciliation before recomputing Wanted.
        from sportarr.sync.events import sync_events

        query = (
            select(TableSportsEvents.league_id, TableSportsEvents.arr_instance_id)
            .join(
                TableArrInstances,
                TableSportsEvents.arr_instance_id == TableArrInstances.id,
            )
            .where(TableArrInstances.kind == "sportarr", TableArrInstances.enabled == 1)
        )
        if arr_instance_id is not None:
            require_sportarr(database, arr_instance_id)
            query = query.where(TableSportsEvents.arr_instance_id == arr_instance_id)
        for league_id, owner in database.execute(query.distinct()).all():
            sync_events(league_id, owner, cancel=cancel)
    ids = _events(arr_instance_id=arr_instance_id)
    jobs_queue.update_job_progress(
        job_id=job_id, progress_max=len(ids), progress_message="Indexing"
    )
    index = SyncOutputOwnerIndex()
    failures = []
    for position, (event_id, owner) in enumerate(ids, 1):
        try:
            store_subtitles_sports(
                event_id, owner, ownership_index=index, cancel=cancel
            )
        except JobCancelled:
            raise
        except Exception:
            failures.append(event_id)
            logging.exception(
                "Could not index sports event %s for owner %s", event_id, owner
            )
        jobs_queue.update_job_progress(job_id=job_id, progress_value=position)
    if failures:
        raise OSError(f"Could not index {len(failures)} sports files; see the log")
    jobs_queue.update_job_name(job_id=job_id, new_job_name="Indexed sports subtitles")
