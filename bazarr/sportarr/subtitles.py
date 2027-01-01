"""Sports subtitle operations bound to an exact local file and its owner."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
import logging
import os
import time

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from subzero.language import Language
from subliminal_patch.score import MAX_SCORES

from app.database import (
    database,
    get_audio_profile_languages,
    get_profiles_list,
    TableBlacklistSports,
    TableHistorySports,
    TableSportsEvents,
)
from app.config import settings
from app.get_providers import get_providers
from media_servers.events import publication_callback
from provider_hub.legacy_subs_id import blacklist_from_rows
from sportarr.connection import check_cancelled
from sportarr.db import SportsTransactionOutcome, error_sqlstate, sports_transaction
from sportarr.errors import SportsOwnersBusy
from sportarr.identity import SportsEventContext, resolve_event_in_session
from sportarr.output import (
    SportsOutputNamespace,
    lock_output_owners,
    output_policy,
    validate_output_path,
)
from sportarr.sync.leagues import require_sportarr
from subtitles.score_override import (
    MANUAL_SCORE_ACTION,
    newer_sports_file_history,
    sports_history_path,
)
from subtitles.wanted.utils import FILE_REPLACING_ACTIONS
from utilities.path_mappings import apply_sports_mapping, read_sports_mappings

# Bounded: the owner tables are busy for as long as one arr write takes, not
# for as long as a scan takes, so a few short waits either clear it or it is
# not contention.
_HISTORY_PUBLICATION_ATTEMPTS = 4
_HISTORY_PUBLICATION_BACKOFF = 0.25


def retry_while_owners_busy(attempt, cancel=None):
    """Run ``attempt`` again while the owned publication boundary is contended.

    The boundary is NOWAIT by design, so an overlapping arr write fails it
    outright rather than queueing behind a scan. Contention is transient and a
    caller with nothing left to undo should wait a moment rather than abandon
    the work; every other failure is passed straight through.

    Safe to retry because the boundary answers busy only for a lock it could
    not take or a transaction the server discarded, neither of which leaves
    anything behind. A failure that may have committed, or that is not
    contention at all, keeps its own type and is never repeated here.
    """
    for index in range(_HISTORY_PUBLICATION_ATTEMPTS):
        try:
            return attempt()
        except SportsOwnersBusy:
            if index == _HISTORY_PUBLICATION_ATTEMPTS - 1:
                raise
            check_cancelled(cancel)
            logging.warning(
                "Sports publication is waiting on the destination owners; retrying"
            )
            time.sleep(_HISTORY_PUBLICATION_BACKOFF * (index + 1))
            check_cancelled(cancel)


@dataclass(frozen=True)
class SportsCandidate:
    context: SportsEventContext
    signature: tuple
    subtitle: object


def _signature(context, instance):
    stat = os.stat(context.mapped_path)
    return (
        context,
        instance.path_mappings,
        os.path.realpath(context.mapped_path),
        stat.st_dev,
        stat.st_ino,
        stat.st_size,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
        output_policy(context),
    )


def validate_context(context, session=None):
    session = database if session is None else session
    if not isinstance(context, SportsEventContext):
        raise ValueError("An explicit sports event context is required")
    current = resolve_event_in_session(
        session, context.event_id, context.arr_instance_id
    )
    if current != context:
        raise ValueError("Sports event changed. Please search again.")
    return require_sportarr(session, context.arr_instance_id)


def bind_candidate(context, subtitle, signature=None):
    instance = validate_context(context)
    current = _signature(context, instance)
    if signature is not None and signature != current:
        raise ValueError("Sports file changed. Please search again.")
    return SportsCandidate(context, current, deepcopy(subtitle))


def candidate_signature(context, session=None):
    return _signature(context, validate_context(context, session))


def validate_candidate(candidate, context, session=None, cancel=None):
    check_cancelled(cancel)
    if not isinstance(candidate, SportsCandidate) or candidate.context != context:
        raise ValueError(
            "Subtitle result belongs to a different sports event. Please search again."
        )
    instance = validate_context(context, session)
    try:
        signature = _signature(context, instance)
    except OSError as exc:
        raise ValueError(
            "Sports file is unavailable. Check that the recording exists and is accessible, "
            "and verify its path mappings."
        ) from exc
    if signature != candidate.signature:
        raise ValueError("Sports file changed. Please search again.")
    if not get_blacklist_sports(context, session).is_valid(
        candidate.subtitle.provider_name, candidate.subtitle
    ):
        raise ValueError("Subtitle has been blacklisted. Please search again.")
    check_cancelled(cancel)
    return instance


def get_blacklist_sports(context, session=None):
    session = database if session is None else session
    validate_context(context, session)
    return blacklist_from_rows(
        session.execute(
            select(
                TableBlacklistSports.provider,
                TableBlacklistSports.subs_id,
                TableBlacklistSports.language,
            ).where(TableBlacklistSports.arr_instance_id == context.arr_instance_id)
        ).all()
    )


# 55P03 is a lock this boundary asked for with NOWAIT and could not have.
# 40001 and 40P01 are the server discarding the whole transaction, so nothing
# it wrote survived. SQLite reports the same conditions as a busy or locked
# database, with no code to read.
_CONTENTION_SQLSTATES = ("55P03", "40001", "40P01")


def _is_owner_contention(exc):
    """Whether this OperationalError is the owner tables being busy.

    Anything else is a database fault, and calling it contention hides the
    cause behind retry wording and then repeats it for as long as the retry
    budget lasts.

    The SQLSTATE is read through error_sqlstate, which takes both spellings.
    psycopg2, the driver the image ships and CI runs on, calls it ``pgcode``;
    psycopg 3 calls it ``sqlstate``. Reading only one of them silently
    classifies every real lock refusal as a fault, because the attribute is
    simply absent on the other driver.
    """
    state = error_sqlstate(exc)
    if state is not None:
        return state in _CONTENTION_SQLSTATES
    original = getattr(exc, "orig", None)
    message = str(original or exc).lower()
    return "database is locked" in message or "database is busy" in message


@contextmanager
def sports_file_publication(
    context,
    signature,
    cancel=None,
    extra_validate=None,
    *,
    outcome=None,
    output_path=None,
):
    """Short owned publication boundary for provider and nonprovider file work."""
    namespace = SportsOutputNamespace(context, database, read_path=output_path)
    # Classified by what the error IS, not by where it happened. Position was
    # the wrong axis twice: the pre-body region is not only the NOWAIT
    # statements (it also opens the connection, runs a plain SELECT through
    # resolve_event_in_session, and takes require_sportarr's FOR UPDATE without
    # nowait), and the post-body region is not only unrepeatable work (a
    # serialization failure at commit wrote nothing and is the one thing that
    # most wants retrying).
    #
    # So: a lock the boundary could not take, or a transaction the server threw
    # out, is contention. It is safe to repeat, because nothing it did survived.
    # Anything else keeps its own wording, including the ambiguous commit-time
    # connection drop that could have committed the caller's rows.
    in_body = False
    try:
        with sports_transaction(database, nowait=True, outcome=outcome) as session:
            lock_output_owners(session, context.arr_instance_id)

            def validate():
                check_cancelled(cancel)
                instance = validate_context(context, session)
                if _signature(context, instance) != signature:
                    raise ValueError("Sports file changed. Please try again.")
                if extra_validate is not None:
                    extra_validate(session)
                check_cancelled(cancel)
                return instance

            validate()
            session.execute(
                select(TableSportsEvents)
                .where(
                    TableSportsEvents.id == context.event_id,
                    TableSportsEvents.arr_instance_id == context.arr_instance_id,
                )
                .with_for_update(nowait=True)
                .execution_options(populate_existing=True)
            ).scalar_one()
            validate()
            namespace.validate(session)
            in_body = True
            yield session, validate
            in_body = False
            session.flush()
            validate()
            namespace.validate(session)
    except OperationalError as exc:
        # The caller's body keeps its own error whatever it is: this boundary
        # cannot know whether repeating that body is safe.
        if in_body or not _is_owner_contention(exc):
            raise
        raise SportsOwnersBusy(
            "Subtitle destination owners are busy. Please retry."
        ) from exc


@contextmanager
def sports_publication(candidate, cancel=None, *, outcome=None):
    with sports_file_publication(
        candidate.context,
        candidate.signature,
        cancel,
        lambda session: validate_candidate(
            candidate, candidate.context, session, cancel
        ),
        outcome=outcome,
    ) as publication:
        try:
            yield publication
        finally:
            pass


@contextmanager
def sports_manual_operation(event_id, arr_instance_id, cancel=None):
    """Everything a user-initiated file operation on a sports event needs.

    Yields (context, validate, publication_guard, video_path). The manual
    toolbox (sync, translate, subzero mods) runs through the shared
    /api/subtitles endpoint, which had no way to build these, so the endpoint
    rejected sports outright and the whole toolbox was unavailable for it.

    The guard is the same owned publication boundary the provider path uses:
    it pins the file signature, so an operation that started before a resync
    replaced the recording cannot publish over the new file.

    Use Sportarr is checked here rather than in require_sportarr(), which Local
    Hub lookup still relies on with the switch off. The editor, upload, delete
    and toolbox sync routes enter through this helper.
    """
    from sportarr.identity import resolve_event_in_session
    from sportarr.workflows import require_sports_enabled

    require_sports_enabled()
    context = resolve_event_in_session(database, event_id, arr_instance_id)
    signature = candidate_signature(context)

    def validate():
        check_cancelled(cancel)
        instance = validate_context(context, database)
        if _signature(context, instance) != signature:
            raise ValueError("Sports file changed. Please try again.")
        return instance

    @contextmanager
    def publication_guard(*, output_path=None):
        with sports_file_publication(
            context, signature, cancel, output_path=output_path
        ) as guard:
            yield guard

    yield context, validate, publication_guard, context.mapped_path


def sports_modification_guard(
    event_id, arr_instance_id, video_path, source_path, cancel=None
):
    """Pin a mod's source and validate its actual destination before any mutation.

    Called under the shared subtitle directory locks. In-place edits can use a
    video-side source even when new subtitles belong in a configured folder.
    """
    from subtitles.tools.subsync_engines import subtitle_source_version
    from sportarr.workflows import require_sports_enabled

    require_sports_enabled()
    context = resolve_event_in_session(database, event_id, arr_instance_id)
    if context.mapped_path != video_path:
        raise ValueError("Sports mod video no longer belongs to its event")
    check_cancelled(cancel)
    signature = candidate_signature(context)
    source_namespace = SportsOutputNamespace(context, database, read_path=source_path)
    source_version = subtitle_source_version(source_path)
    if (
        source_version is None
        or os.path.islink(source_path)
        or not os.path.isfile(source_path)
    ):
        raise ValueError("Sports mod requires a current regular subtitle source")

    @contextmanager
    def publication(destination):
        check_cancelled(cancel)
        if os.path.islink(source_path) or os.path.islink(destination):
            raise ValueError("Sports mod paths cannot be symlinks")
        with sports_file_publication(
            context,
            signature,
            extra_validate=source_namespace.validate,
            output_path=destination,
        ):
            # Cancellation stops work before mutation. Once bytes are written,
            # finish indexing and refreshes before the batch observes a stop.
            check_cancelled(cancel)
            if subtitle_source_version(source_path) != source_version:
                raise ValueError("Sports subtitle changed while applying mods")
            yield

    return publication


def sports_history(
    session, context, result, action=2, upgraded_from_id=None, artifact=None
):
    from subtitles.translation_origin import (
        is_third_party_ai_translated_row,
        is_third_party_machine_translated_row,
    )

    validate_context(context, session)
    is_provider_action = action in (1, 2, 3)
    ai_translated = (
        is_third_party_ai_translated_row(
            action=action,
            provider=result.provider,
            ai_translated=getattr(result, "ai_translated", False),
            machine_translated=getattr(result, "machine_translated", False),
        )
        if is_provider_action
        else None
    )
    machine_translated = (
        is_third_party_machine_translated_row(
            action=action,
            provider=result.provider,
            machine_translated=getattr(result, "machine_translated", False),
        )
        if is_provider_action
        else None
    )
    row = TableHistorySports(
        event_id=context.event_id,
        league_id=context.league_id,
        arr_instance_id=context.arr_instance_id,
        timestamp=datetime.now(),
        action=action,
        description=result.message,
        video_path=result.path,
        language=result.language_code,
        provider=result.provider,
        ai_translated=ai_translated,
        machine_translated=machine_translated,
        score=result.score,
        score_out_of=MAX_SCORES["movie"],
        subs_id=result.subs_id,
        subtitles_path=result.subs_path,
        matched=str(result.matched),
        not_matched=str(result.not_matched),
        upgradedFromId=upgraded_from_id,
        artifact=artifact,
    )
    session.add(row)
    flush = getattr(session, "flush", None)
    if callable(flush):
        flush()
        from subtitles.inventory import safe_sync_item_inventory

        safe_sync_item_inventory("sports", context.event_id, session=session)
    return row


def _remove_superseded_sports_subtitle(
    path, previous_artifact, written_paths, is_upgrade, on_publish=None
):
    """Delete the subtitle an upgrade replaced, when it lands under a new name.

    Mirrors subtitles/download.py:166. previous_artifact alone only proved the
    old file had not changed during the search; nothing ever removed it. An
    upgrade that changed the format or the language-variant suffix therefore
    left the lower-scored file on disk, where the next index picked it up as an
    additional subtitle for the event.

    A rewrite in place is not a replacement, so paths are compared by realpath
    to avoid deleting the file that was just written through a symlink or a
    differently-cased path.

    A removed file is handed to ``on_publish``; the caller decides when the
    media servers hear about it.
    """
    if not (is_upgrade and previous_artifact and written_paths):
        return
    previous_path = previous_artifact[0]
    if not previous_path:
        return
    from subtitles.tools.subsync_engines import subtitle_mutation

    if os.path.normcase(os.path.realpath(previous_path)) in {
        os.path.normcase(os.path.realpath(written)) for written in written_paths
    }:
        return
    try:
        with subtitle_mutation(path, previous_path):
            os.remove(previous_path)
    except OSError:
        logging.exception(
            "BAZARR unable to remove superseded sports subtitle: %s", previous_path
        )
        return
    if on_publish is not None:
        on_publish(previous_path)


def _validate_upgrade_score_pins(session, context, mappings, *paths):
    from sportarr.artifacts import ReplacementDestinationChanged

    targets = {os.path.normcase(os.path.realpath(path)) for path in paths if path}
    history = TableHistorySports
    pins = session.execute(
        select(history.subtitles_path).where(
            history.event_id == context.event_id,
            history.arr_instance_id == context.arr_instance_id,
            sports_history_path(history.video_path)
            == sports_history_path(context.original_path),
            history.action == MANUAL_SCORE_ACTION,
            history.subtitles_path.is_not(None),
            ~newer_sports_file_history(FILE_REPLACING_ACTIONS + (MANUAL_SCORE_ACTION,)),
        )
    ).scalars()
    for pin in pins:
        pinned_path = apply_sports_mapping(pin, mappings)
        if os.path.normcase(os.path.realpath(pinned_path)) in targets:
            raise ReplacementDestinationChanged(
                "Upgrade skipped because the subtitle has a manual score"
            )


@contextmanager
def _publish_after_release(video_path, arr_instance_id):
    """Tell the media servers about a save's file changes once it lets go.

    A refresh worker takes the video's subtitle locks before it scans, and the
    save holds them through processing, history and indexing, so a report made
    inside would park that server's only worker for all of it. Queuing the
    refresh also takes the dispatcher's configuration lock, which a media
    server settings save holds across its own database write, and must not
    wait for it while the publication transaction holds the database writer.

    Changes are recorded as they happen and reported on every exit, so a file
    that reached disk is announced even when later work fails or is cancelled.
    Everything the save publishes is queued as one batch once it lets go,
    including what an automatic sync reports for its output on the way, so
    an upgrade's new file, the one it replaced and a sync of it reach each
    server as one refresh rather than one each.
    """
    from media_servers.dispatcher import queued_together
    from subtitles.tools.subsync_engines import _report_subtitle_publication

    changes = []
    with queued_together():
        try:
            yield changes
        finally:
            for operation, subtitle_path in changes:
                _report_subtitle_publication(
                    publication_callback(
                        "sports", video_path, operation, arr_instance_id
                    ),
                    subtitle_path,
                )


def save_sports_subtitle(
    video,
    subtitle,
    candidate,
    audio_language,
    *,
    is_manual=True,
    is_upgrade=False,
    upgraded_from_id=None,
    job_id=None,
    cancel=None,
    previous_artifact=None,
    replacement_state=None,
):
    """Reusable save entrypoint for manual and automatic sports provider downloads."""
    from app.notifier import send_notifications_sports
    from subtitles.manual import _save_downloaded_subtitles
    from subtitles.processing import process_subtitle
    from subtitles.tools.mods import get_subzero_mods
    from subtitles.tools.subsync_engines import subtitle_write_locks
    from utilities.helper import get_target_folder

    context = candidate.context
    path = context.mapped_path
    if (
        video.original_path != path
        or subtitle.provider_name != candidate.subtitle.provider_name
        or subtitle.id != candidate.subtitle.id
    ):
        raise ValueError("Sports save inputs do not match the bound candidate")
    destination = os.path.join(
        get_target_folder(path) or os.path.dirname(path), ".destination"
    )

    pending_replacement = replacement_state is not None
    pending_upgrade = is_upgrade
    publication_destination = None

    def validate(destination=None):
        nonlocal publication_destination
        if destination is not None:
            validate_output_path(context, destination)
            publication_destination = destination
        return validate_candidate(candidate, context, cancel=cancel)

    @contextmanager
    def publication_guard():
        nonlocal pending_replacement, pending_upgrade
        outer_failed = False
        try:
            with sports_publication(candidate, cancel) as (session, check):
                if pending_upgrade:
                    # Format and language tags can change the path selected by the saver.
                    _validate_upgrade_score_pins(
                        session,
                        context,
                        read_sports_mappings(instance.path_mappings),
                        publication_destination,
                        previous_artifact[0] if previous_artifact else None,
                    )
                if pending_replacement:
                    from sportarr.artifacts import validate_replacement_state

                    validate_replacement_state(
                        replacement_state, publication_destination
                    )
                failed = False
                try:
                    yield session, check
                except BaseException:
                    failed = True
                    raise
                finally:
                    if not failed:
                        # Keep the owner and event locked over both the write and the old-file removal.
                        _remove_superseded_sports_subtitle(
                            path,
                            previous_artifact,
                            written_paths,
                            pending_upgrade,
                            on_publish=lambda removed: changes.append(
                                ("delete", removed)
                            ),
                        )
        except BaseException:
            outer_failed = True
            raise
        finally:
            if not outer_failed:
                pending_upgrade = False
                pending_replacement = False

    from subtitles.sync import auto_sync_slot

    with (
        auto_sync_slot(context.arr_instance_id, job_id=job_id, cancel=cancel),
        _publish_after_release(path, context.arr_instance_id) as changes,
        subtitle_write_locks(path, destination, cancel=cancel),
    ):
        instance = validate()
        if pending_replacement:
            from sportarr.artifacts import validate_replacement_state

            validate_replacement_state(replacement_state)
        if previous_artifact is not None:
            from sportarr.artifacts import capture_artifact

            previous_path, previous_proof = previous_artifact
            if (
                capture_artifact(context, previous_path, candidate.signature, cancel)
                != previous_proof
            ):
                raise ValueError(
                    "Sports subtitle artifact changed during upgrade search"
                )
        subtitle.mods = get_subzero_mods(context.arr_instance_id)
        from sportarr.publication import SportsSaveResult, publication_cancelled
        from sportarr.artifacts import capture_artifact, validate_artifact_stat
        from sportarr.profile_hooks import capture_profile_operation, trigger_saved

        outcome = SportsSaveResult()
        state = outcome.publication
        written_paths = []
        phase = "publication"
        history_outcome = SportsTransactionOutcome()
        history_started = False
        try:
            saved = _save_downloaded_subtitles(
                video,
                subtitle,
                path,
                validate=validate,
                publication_guard=publication_guard,
                written_paths=written_paths,
                on_publish=lambda written: changes.append(("download", written)),
            )
            if not saved:
                raise OSError("Could not save sports subtitles")
            # The sports branch returns from manual.py before it reaches
            # clear_mismatch_after_manual_save, so a release-type badge the
            # user was actively resolving stayed up after they resolved it.
            # Clear it here, where the write is known to have happened.
            try:
                from subtitles.manual import clear_mismatch_after_manual_save

                clear_mismatch_after_manual_save(
                    video, "sports", saved, context.arr_instance_id
                )
            except Exception:
                logging.exception(
                    "BAZARR could not clear the sports release-type mismatch after a save"
                )
            state["published"] = True
            phase = "processing"
            state[phase] = "running"
            result = process_subtitle(
                saved[0],
                "sports",
                audio_language,
                path,
                MAX_SCORES["movie"],
                is_manual=is_manual,
                is_upgrade=is_upgrade,
                job_id=job_id,
                context=context,
                validate=validate,
                cancel=cancel,
                publication_guard=publication_guard,
            )
            if not result or not os.path.isfile(saved[0].storage_path):
                raise OSError("Sports subtitle processing did not leave a saved file")
            outcome.result = result
            state[phase] = "completed"
            phase = "artifact"
            artifact = capture_artifact(
                context, saved[0].storage_path, candidate.signature, cancel
            )
            state[phase] = "completed"
            phase = "history"
            state[phase] = "running"

            def write_history():
                nonlocal history_started
                with sports_publication(candidate, cancel, outcome=history_outcome) as (
                    session,
                    check,
                ):
                    history_started = True
                    validate_artifact_stat(artifact, saved[0].storage_path)
                    sports_history(
                        session,
                        context,
                        result,
                        action=3 if is_upgrade else 2 if is_manual else 1,
                        upgraded_from_id=upgraded_from_id,
                        artifact=artifact,
                    )

            # Retried on contention alone. The file is already published by
            # here, and the boundary is NOWAIT, so an overlapping Sonarr or
            # Radarr write on the owner tables can fail it outright. Losing
            # this row loses the subtitle for good: upgrades walk history, and
            # so does the blacklist, and there is no repair path that would
            # write it later.
            retry_while_owners_busy(write_history, cancel)
            state[phase] = "committed"
            # Series and movies notify as soon as the download is recorded;
            # sports never did, so with Apprise configured every sports
            # download, upgrade and translate was invisible. Guarded because a
            # notifier fault must not push this state machine into the
            # "published but history uncertain" branch below. Silent for Manual
            # Actions suppresses the manual sender the same way it does for
            # series and movies.
            if not (is_manual and settings.general.dont_notify_manual_actions):
                try:
                    send_notifications_sports(
                        context.event_id,
                        result.message,
                        arr_instance_id=context.arr_instance_id,
                    )
                except Exception:
                    logging.exception("BAZARR could not send a sports notification")
            phase = "index"
            outcome.refresh(candidate, database, cancel)
            if state["index"] != "completed":
                state["failed_phase"] = phase
                if state["index"] == "failed":
                    outcome.refresh(candidate, database, cancel)
                return outcome.finish()
            phase = "profile processing"
            profile_operation = capture_profile_operation(
                context, candidate.signature, saved[0].storage_path, artifact, cancel
            )
        except Exception:
            if not written_paths:
                raise
            state["published"] = True
            state["failed_phase"] = phase
            state["cancelled"] = publication_cancelled(cancel)
            if phase == "history":
                state[phase] = (
                    "failed"
                    if not history_started or history_outcome.rollback_confirmed
                    else "uncertain"
                )
            elif phase in ("processing", "artifact"):
                state[phase] = "cancelled" if state["cancelled"] else "failed"
            logging.exception(
                "Sports subtitle published, but %s did not complete", phase
            )
            outcome.refresh(candidate, database, cancel)
            return outcome.finish()
    try:
        from provider_hub.hooks.events import (
            enqueue_post_download_events,
            serialize_file_version,
        )
        from subtitles.tools.subsync_engines import subtitle_source_version

        enqueue_post_download_events(
            media_type="sports",
            item_id=context.event_id,
            subtitle_path=saved[0].storage_path,
            language=result.language_code.split(":")[0],
            hi=bool(subtitle.language.hi),
            forced=bool(subtitle.language.forced),
            provider=result.provider,
            percent_score=round(result.score * 100 / MAX_SCORES["movie"], 2),
            is_upgrade=bool(is_upgrade),
            is_manual=bool(is_manual),
            profile_id=context.profile_id,
            arr_instance_id=context.arr_instance_id,
            source_version=serialize_file_version(
                subtitle_source_version(context.mapped_path)
            ),
        )
        from subtitles.translation_origin import is_third_party_machine_translated

        trigger_saved(
            profile_operation,
            saved[0].storage_path,
            result.language_code.split(":")[0],
            result.score * 100 / MAX_SCORES["movie"],
            subtitle.language.forced,
            cancel,
            allow_auto_translate=not is_third_party_machine_translated(subtitle),
        )
    except Exception:
        state["failed_phase"] = "profile processing"
        state["cancelled"] = publication_cancelled(cancel)
        logging.exception(
            "Sports subtitle published, but profile processing did not complete"
        )
    return outcome.finish()


def requested_search_language(language, hi=False, forced=False):
    """The language a sports search asks for, or the ValueError that says it is not valid."""
    from languages.get_languages import alpha3_from_alpha2
    from subtitles.utils import _get_lang_obj

    code = (
        alpha3_from_alpha2(language)
        if isinstance(language, str) and len(language) == 2
        else language
    )
    if (
        not isinstance(code, str)
        or len(code) != 3
        or type(hi) is not bool
        or type(forced) is not bool
    ):
        raise ValueError("A valid subtitle language and boolean variants are required")
    try:
        return Language.rebuild(_get_lang_obj(code), hi=hi, forced=forced)
    except (ValueError, KeyError) as exc:
        raise ValueError("Unknown subtitle language") from exc


def manual_search_sports(
    event_id,
    language,
    hi=False,
    forced=False,
    arr_instance_id=None,
    *,
    cancel=None,
    observed=True,
):
    from subtitles.manual import manual_search

    check_cancelled(cancel)
    context = resolve_event_in_session(database, event_id, arr_instance_id)
    row = database.get(TableSportsEvents, event_id, populate_existing=True)
    requested = requested_search_language(language, hi, forced)
    profile = get_profiles_list(context.profile_id) if context.profile_id else None
    result = manual_search(
        context.mapped_path,
        context.profile_id,
        get_providers(),
        row.sceneName or "None",
        row.title,
        "sports",
        context=context,
        language_set={requested},
        original_format=bool(
            profile and profile["originalFormat"] in (1, "1", True, "True")
        ),
        cancel=cancel,
        observed=observed,
    )
    check_cancelled(cancel)
    if isinstance(result, str):
        raise OSError(result)
    return result


def manual_download_sports(event_id, candidate, arr_instance_id=None, *, cancel=None):
    from subtitles.cache import subtitle_cache
    from app.jobs_queue import JobFailed
    from subtitles.manual import manual_download_subtitle

    context = resolve_event_in_session(database, event_id, arr_instance_id)
    if not isinstance(candidate, dict) or not isinstance(
        candidate.get("subtitle"), str
    ):
        raise ValueError("A cached subtitle result is required")
    cached = subtitle_cache.get(candidate["subtitle"])
    validate_candidate(cached, context, cancel=cancel)
    if candidate.get("provider") != cached.subtitle.provider_name:
        raise ValueError("Subtitle provider does not match its cached result")
    row = database.get(TableSportsEvents, event_id, populate_existing=True)
    languages = get_audio_profile_languages(row.audio_language)
    try:
        result = manual_download_subtitle(
            context.mapped_path,
            languages[0]["name"] if languages else "None",
            str(cached.subtitle.language.hi),
            str(cached.subtitle.language.forced),
            candidate["subtitle"],
            cached.subtitle.provider_name,
            row.sceneName or "None",
            row.title,
            "sports",
            cached.subtitle.use_original_format,
            context.profile_id,
            arr_instance_id=context.arr_instance_id,
            context=context,
            cancel=cancel,
        )
    except JobFailed as exc:
        # The route answers an OSError with its sentence as a 409, which is how
        # this synchronous path has always reported a download that failed.
        raise OSError(str(exc)) from exc
    if isinstance(result, str) or not result:
        raise OSError(result or "Could not download sports subtitle")
    return result


def reverse_path(context, path, session=None):
    instance = validate_context(context, session)
    return apply_sports_mapping(
        path, read_sports_mappings(instance.path_mappings), reverse=True
    )
