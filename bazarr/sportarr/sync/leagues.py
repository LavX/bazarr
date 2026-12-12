"""Reconcile native Sportarr leagues without crossing instance boundaries."""

from datetime import datetime
import logging

from sqlalchemy import delete, select

from app.config import settings
from app.database import (
    database,
    TableArrInstances,
    TableLanguagesProfiles,
    TableSportsLeagues,
)
from app.jobs_queue import jobs_queue, JobCancelled
from arr_instances.client import ArrClientFactory
from arr_instances.resolution import resolve_default_profile
from sportarr.db import sports_transaction
from sportarr.connection import check_cancelled, connection_identity, owner_sync_lock
from sportarr.settings import get_sports_settings
from utilities.sql_limits import in_chunks


def require_sportarr(session, arr_instance_id):
    if type(arr_instance_id) is not int or arr_instance_id <= 0:
        raise ValueError("A Sportarr instance owner is required")
    instance = session.execute(
        select(TableArrInstances)
        .where(
            TableArrInstances.id == arr_instance_id,
            TableArrInstances.kind == "sportarr",
            TableArrInstances.enabled == 1,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if instance is None:
        raise ValueError("Enabled Sportarr instance not found")
    return instance


def _get_list(client, path):
    try:
        response = client.get(path)
        if response.status_code != 200:
            raise ValueError("Sportarr request failed")
        data = response.json()
    except Exception:
        # Do not propagate credential-bearing transport exception strings.
        raise ValueError("Could not read the complete Sportarr response") from None
    if not isinstance(data, list):
        raise ValueError("Sportarr response must be a complete list")
    return data


def _parse_leagues(data, client):
    ids = set()
    for item in data:
        if (
            not isinstance(item, dict)
            or type(item.get("id")) is not int
            or item["id"] <= 0
            or not isinstance(item.get("name"), str)
            or not item["name"].strip()
            or type(item.get("monitored")) is not bool
            or not isinstance(item.get("tags", []), list)
            or any(type(tag) is not int for tag in item.get("tags", []))
            or item.get("path") is not None
            and not isinstance(item["path"], str)
        ):
            raise ValueError("Malformed Sportarr league")
        if item["id"] in ids:
            raise ValueError("Duplicate Sportarr league identity")
        ids.add(item["id"])
    tags = {}
    if any(item.get("tags") for item in data):
        for tag in _get_list(client, "/api/tag"):
            if (
                not isinstance(tag, dict)
                or type(tag.get("id")) is not int
                or not isinstance(tag.get("label"), str)
            ):
                raise ValueError("Malformed Sportarr tag")
            tags[tag["id"]] = tag["label"]
        if any(tag not in tags for item in data for tag in item.get("tags", [])):
            raise ValueError("Incomplete Sportarr tags")
    return [(item, [tags[tag] for tag in item.get("tags", [])]) for item in data]


def _prune_leagues(session, owner, upstream_ids):
    stale = (
        session.execute(
            select(TableSportsLeagues.id).where(
                TableSportsLeagues.arr_instance_id == owner,
                TableSportsLeagues.sportarrLeagueId.not_in(upstream_ids),
            )
        )
        .scalars()
        .all()
    )
    if not stale:
        return
    forget_league_event_mismatches(session, owner, stale)
    for batch in in_chunks(stale):
        session.execute(
            delete(TableSportsLeagues).where(
                TableSportsLeagues.arr_instance_id == owner,
                TableSportsLeagues.id.in_(batch),
            )
        )


def forget_league_event_mismatches(session, owner, league_ids):
    """Forget the mismatches of the events a league deletion is about to cascade.

    The events go with their league through the foreign key, but
    release_type_mismatches has no foreign key and matches on media_id alone,
    so nothing removes those rows. SQLite reuses a deleted event id for a later
    insert, and the orphan then badges a recording that never earned it, while
    report_release_type_mismatch dedups its real one away. The per-event prune
    in sync/events.py has always done this; the league and whole-instance paths
    did not.

    In its own SAVEPOINT, and never raises: this shares a transaction with the
    delete that follows, and on PostgreSQL a failed statement would abort it.
    The savepoint covers the lookups as well as the delete, because a swallowed
    failure in either leaves that transaction just as aborted.
    """
    try:
        # Inside the try, not above it: these are function-local to dodge an
        # import cycle, and a first resolution that fails would otherwise raise
        # straight into the caller's open transaction, against the contract
        # this docstring states.
        from app.database import TableSportsEvents
        from subtitles.mismatch import forget_media

        with session.begin_nested():
            event_ids = []
            for batch in in_chunks(list(league_ids)):
                event_ids.extend(
                    session.execute(
                        select(TableSportsEvents.id).where(
                            TableSportsEvents.arr_instance_id == owner,
                            TableSportsEvents.league_id.in_(batch),
                        )
                    )
                    .scalars()
                    .all()
                )
            if event_ids:
                forget_media(session, "sports", event_ids)
    except Exception:
        logging.exception(
            "BAZARR could not forget the pruned sports leagues mismatches"
        )


def notify(local_ids):
    from app.event_handler import event_stream

    try:
        event_stream(type="sports")
    except Exception:
        logging.exception("Could not notify sports library listeners")


def sync_leagues(
    arr_instance_id,
    *,
    cancel=None,
    expected_connection=None,
    http_get=None,
    lock_timeout=None,
):
    with owner_sync_lock(arr_instance_id, cancel, timeout=lock_timeout):
        return _sync_leagues(arr_instance_id, cancel, expected_connection, http_get)


def _language_profiles(session):
    """The (profileId, name, tag) rows the tag matcher walks, once per sync.

    The Sonarr and Radarr parsers hoist the same lookup out of their loops; a
    per-league fetch would be 3N queries for a sync that only needs one pass.
    """
    return session.execute(
        select(
            TableLanguagesProfiles.profileId,
            TableLanguagesProfiles.name,
            TableLanguagesProfiles.tag,
        )
    ).all()


def get_matching_profile(tags, language_profiles):
    """The FIRST language profile whose tag is one of this league's tags.

    Mirrors the Sonarr and Radarr matchers exactly: first profile whose tag is
    in the media's tags wins, and no tag matching means no profile from tags.
    """
    matching_profile = None
    if len(tags) > 0:
        for profileId, name, tag in language_profiles:
            if tag in tags:
                matching_profile = profileId
                break
    return matching_profile


def _sync_leagues(arr_instance_id, cancel, expected_connection, http_get):
    """Return synced local league IDs, after complete owner-scoped reconciliation."""
    instance = require_sportarr(database, arr_instance_id)
    expected = connection_identity(instance)
    if expected_connection is not None and expected != expected_connection:
        raise ValueError("Sportarr connection changed during synchronization")
    factory = ArrClientFactory()
    client = (
        factory.from_row(instance, http_get=http_get)
        if http_get
        else factory.from_row(instance)
    )
    parsed = _parse_leagues(_get_list(client, "/api/leagues"), client)
    local_ids = []
    with sports_transaction(database) as session:
        check_cancelled(cancel)
        # Revalidate after the network roundtrip: disable/delete must stop writes.
        instance = require_sportarr(session, arr_instance_id)
        if connection_identity(instance) != expected:
            raise ValueError("Sportarr connection changed during synchronization")
        options = get_sports_settings(instance)
        # The precedence Series and Movies already use: a Series/Movie tag, then
        # the owning instance's override when it has one, then the global
        # default. Sports resolved the override alone, so an install that never
        # set a per-instance override stamped no profile on any league and the
        # Languages page had nothing to point at.
        profile = resolve_default_profile(
            arr_instance_id,
            settings.general.sports_default_enabled,
            settings.general.sports_default_profile,
            session=session,
        )
        existing = {
            row.sportarrLeagueId: row
            for row in session.execute(
                select(TableSportsLeagues).where(
                    TableSportsLeagues.arr_instance_id == arr_instance_id
                )
            ).scalars()
        }
        # The tag rules the Languages page configures, hoisted once per sync.
        # Without them the default profile only reaches brand-new leagues, the
        # same insert-only behaviour Series and Movies use.
        language_profiles = (
            _language_profiles(session) if settings.general.sports_tag_enabled else None
        )
        remove_profile_tags = (
            set(settings.general.remove_profile_tags or ())
            if settings.general.sports_tag_enabled
            else set()
        )
        kept = []
        for item, tags in parsed:
            if options["sync_only_monitored_leagues"] and not item["monitored"]:
                continue
            kept.append(item["id"])
            row = existing.get(item["id"])
            now = datetime.now()
            if row is None:
                row = TableSportsLeagues(
                    arr_instance_id=arr_instance_id,
                    sportarrLeagueId=item["id"],
                    profileId=profile,
                    created_at_timestamp=now,
                )
                session.add(row)
            if language_profiles is not None:
                # Mirrors the Series and Movies parsers: a matching profile tag
                # wins over the default (and over a UI-assigned profile, so a
                # renamed tag visibly changes the league), and a tag on the
                # remove list wins over everything. No tag matches and no
                # remove tag means the existing profile is kept as-is.
                if set(tags) & remove_profile_tags:
                    row.profileId = None
                else:
                    tag_profile = get_matching_profile(tags, language_profiles)
                    if tag_profile:
                        row.profileId = tag_profile
            row.externalId = item.get("externalId")
            row.path = item.get("path")
            row.title = row.sortTitle = item["name"]
            row.overview = item.get("description")
            row.poster = item.get("posterUrl") or item.get("logoUrl")
            row.fanart = item.get("bannerUrl")
            row.sport = item.get("sport")
            row.monitored = str(item["monitored"])
            row.tags = str(tags)
            row.audio_language = "[]"
            row.updated_at_timestamp = now
            session.flush()
            local_ids.append(row.id)
        _prune_leagues(session, arr_instance_id, kept)
    notify(local_ids)
    return local_ids


def update_sports_for_instance(
    arr_instance_id,
    job_id=None,
    *,
    cancel=None,
    expected_connection=None,
    http_get=None,
    lock_timeout=None,
    is_signalr=False,
):
    """Startup and periodic repair of one complete owned sports library.

    ``lock_timeout`` is threaded through so a request-thread caller can bound
    its wait; background callers leave it None and wait as they always have.
    ``is_signalr`` marks a sync that a live library event triggered, the sports
    analog of the Sonarr and Radarr signalr flag: only those syncs may report
    "no missing subtitles".
    """
    from sportarr.rootfolder import sync_rootfolders
    from sportarr.sync.events import sync_event_leagues
    from sportarr.workflows import SportsJobSignal

    # Queued from the Sports UI, this runs with the job_id the queue injects and
    # nothing else: stopping the task from the Tasks page marked the job
    # cancelled while every checkpoint here was still asking a None signal, so
    # the fetches, reconciliation, indexing and search-after-sync all ran to the
    # end anyway. An explicit signal from the caller still wins.
    if cancel is None and job_id:
        cancel = SportsJobSignal(arr_instance_id, job_id)
    with owner_sync_lock(arr_instance_id, cancel, timeout=lock_timeout):
        expected = expected_connection or connection_identity(
            require_sportarr(database, arr_instance_id)
        )
        # The lock is re-entrant and already held here, so the nested calls
        # cannot block on it; they take the same owner's RLock again.
        kwargs = dict(cancel=cancel, expected_connection=expected, http_get=http_get)
        sync_rootfolders(arr_instance_id, **kwargs)
        ids = sync_leagues(arr_instance_id, **kwargs)
        if job_id:
            jobs_queue.update_job_progress(job_id=job_id, progress_max=len(ids))
        check_cancelled(cancel)
        sync_event_leagues(
            ids,
            arr_instance_id,
            job_id=job_id,
            **kwargs,
            is_signalr=is_signalr,
            complete=True,
        )
        return ids


def _owner_is_enabled(arr_instance_id):
    return (
        database.execute(
            select(TableArrInstances.id).where(
                TableArrInstances.id == arr_instance_id,
                TableArrInstances.kind == "sportarr",
                TableArrInstances.enabled == 1,
            )
        ).scalar_one_or_none()
        is not None
    )


def sync_sports_for_instance(arr_instance_id, job_id=None, wait_for_completion=False):
    """Scheduled sync of one Sportarr instance, run through the jobs queue.

    The Sonarr and Radarr enqueue-then-run shape: without a job_id this queues
    itself and returns, and the queue calls it again with the job_id it
    injects. Called straight from the scheduler, the sync ran inside the
    scheduler thread, so it never appeared in System > Jobs, could not be
    stopped, had no per-job stop signal, and kept going after its instance was
    deleted. Only the parameters may exist before the enqueue, because
    add_job_from_function captures this frame's locals.

    The live stream and the webhook keep calling update_sports_for_instance
    directly: they bring their own stop signal and lock timeout.
    """
    if not job_id:
        # An instance change sweeps the queued syncs before it drops this
        # schedule, so a tick that fires in between must not queue another.
        if settings.general.use_sportarr and _owner_is_enabled(arr_instance_id):
            jobs_queue.add_job_from_function(
                f"Syncing sports library with Sportarr (instance {arr_instance_id})",
                is_progress=True,
                wait_for_completion=wait_for_completion,
            )
        return
    from sportarr.workflows import SportsJobSignal

    if not settings.general.use_sportarr:
        # The master toggle can flip off between the tick's check above and
        # this queued run, after the setting change swept the pending jobs
        # and could no longer reach this one. That is the stop, not a
        # failure.
        raise JobCancelled("Use Sportarr was switched off")

    try:
        ids = update_sports_for_instance(arr_instance_id, job_id=job_id)
    except ValueError:
        # An instance change stops the event streams before it cancels this
        # job, so the sync can reach its missing owner first. That is the
        # owner's stop, not a failure. The check uses a new signal because the
        # sync's own one can still hold a cached "enabled".
        if SportsJobSignal(arr_instance_id, job_id).is_set():
            raise JobCancelled("Sportarr owner stopped") from None
        raise
    jobs_queue.update_job_name(
        job_id=job_id,
        new_job_name=f"Synced sports library with Sportarr (instance {arr_instance_id})",
    )
    noun = "league" if len(ids) == 1 else "leagues"
    # A Stop that landed after the sync's last checkpoint must not turn a
    # committed sync into "Cancelled by user".
    jobs_queue.update_job_progress(
        job_id=job_id,
        progress_message=f"{len(ids)} {noun} synced",
        allow_cancelled=True,
    )
