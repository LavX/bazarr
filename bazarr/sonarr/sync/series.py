# coding=utf-8

import itertools
import logging
import gc

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy.exc import IntegrityError
from datetime import datetime

from app.config import settings
from subtitles.indexer.series import list_missing_subtitles  # noqa: F401
from sonarr.rootfolder import check_sonarr_rootfolder
from app.database import (
    TableEpisodes,
    TableShows,
    TableLanguagesProfiles,
    database,
    insert,
    update,
    delete,
    select,
)
from utilities.path_mappings import path_mappings
from app.event_handler import event_stream
from subtitles.mismatch import forget_media_by_upstream
from app.jobs_queue import jobs_queue
from arr_instances.resolution import (
    client_for_instance,
    default_instance_id,
    resolve_default_profile,
    scoped,
    skip_unscoped_sync,
    stamp_owner,
)

from .episodes import SYNC_SKIPPED_UNREADABLE_EPISODE_FILES, sync_episodes
from .parser import seriesParser
from .utils import (
    get_profile_list,
    get_tags,
    get_series_from_sonarr_api,
    get_episodes_from_sonarr_api,
)

# map between booleans and strings in DB
bool_map = {"True": True, "False": False}

FEATURE_PREFIX = "SYNC_SERIES "

# Concurrency for the parallel episode prefetch in the bulk
# update_series() loop. Sonarr's GET /api/v3/episode endpoint is the
# dominant wall-clock cost of a full sync (one HTTP round-trip per
# series); 8 workers compresses that without overwhelming a typical
# home Sonarr instance.
SONARR_PREFETCH_WORKERS = 8
# How many episode payloads may be outstanding at once. Two per fetcher
# keeps them from idling between hand-offs without letting the read-ahead
# run away from a consumer that writes to the database serially.
SONARR_PREFETCH_WINDOW = SONARR_PREFETCH_WORKERS * 2
# After this many episode fetches fail in a row, stop asking Sonarr for the
# rest of the run: it is most likely struggling, and every further request adds
# to its load. The remaining series keep their episodes until the next sync.
SONARR_PREFETCH_FAILURE_LIMIT = 3
# How many skipped series ids the end-of-sync warning lists.
SONARR_SKIPPED_IDS_LOGGED = 20


def trace(message):
    if settings.general.debug:
        logging.debug(FEATURE_PREFIX + message)  # noqa: G003


def get_language_profiles():
    return database.execute(
        select(
            TableLanguagesProfiles.profileId,
            TableLanguagesProfiles.name,
            TableLanguagesProfiles.tag,
        )
    ).all()


def get_series_monitored_table(arr_instance_id=None):
    # Scope to the owning instance: two instances can share a sonarrSeriesId, so
    # an unscoped lookup collapses colliding ids (last writer wins) and would
    # hand sync_only_monitored_series another instance's monitored status.
    series_monitored = database.execute(
        scoped(
            select(TableShows.sonarrSeriesId, TableShows.monitored),
            TableShows.arr_instance_id,
            arr_instance_id,
        )
    ).all()
    series_dict = dict((x, y) for x, y in series_monitored)
    return series_dict


# None is a legitimate resolution ("no default profile"), so it cannot double as
# "the caller did not resolve one".
_UNRESOLVED = object()


def update_series(
    job_id=None, wait_for_completion=False, arr_instance_id=None, arr_client=None
):
    # arr_instance_id/arr_client thread an instance identity through the sync.
    # Both None = today's exact default-instance path (byte-identical): the leaf
    # fetchers fall back to the scalar settings.sonarr path, and writes stamp the
    # resolved default. A client routes HTTP through that instance instead.
    if not job_id:
        jobs_queue.add_job_from_function(
            "Syncing series with Sonarr",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return

    # Update root folders and update their health status
    check_sonarr_rootfolder(arr_instance_id=arr_instance_id, arr_client=arr_client)

    # Get shows data from Sonarr
    try:
        series = get_series_from_sonarr_api(
            apikey_sonarr=settings.sonarr.apikey, arr_client=arr_client
        )
    except Exception as e:
        logging.exception(f"BAZARR Error trying to get series from Sonarr: {e}")  # noqa: G004
        return
    else:
        # The fetcher already logged why a failed one failed. An empty list is
        # a real answer (the sync walks on and removes what Sonarr no longer
        # holds); a None one means the list never arrived, and the sync must
        # not treat that as an empty library. End the run counted as skipped
        # instead of letting the failure vanish into the guard above.
        if series is None:
            logging.warning(
                "BAZARR Sonarr did not return a usable series list; "
                "the sync was skipped and the database was left unchanged."
            )
            jobs_queue.update_job_name(
                job_id=job_id,
                new_job_name="Synced series with Sonarr (series list skipped)",
            )
            return
        # Hoist invariants out of the per-series loop. update_one_series
        # used to call get_profile_list / get_tags / get_language_profiles
        # internally - that produced 3N redundant calls (2 HTTP + 1 SQL
        # per show) for a sync that only needs them once. Fetch here and
        # pass through. Single-series callers (signalr, manual refresh
        # buttons) keep the lazy-fetch path inside update_one_series for
        # backwards compat.
        audio_profiles = get_profile_list()
        tags_dict = get_tags(arr_client=arr_client)
        language_profiles = get_language_profiles()

        # One more invariant off the per-series path: resolving the default
        # language profile costs an indexed query per series whenever the
        # instance has an override, and every one of them returns the same
        # answer. A tag match still wins over it, inside seriesParser.
        bulk_instance_id = (
            arr_instance_id
            if arr_instance_id is not None
            else default_instance_id(database, "sonarr")
        )
        serie_default_profile = resolve_default_profile(
            bulk_instance_id,
            settings.general.serie_default_enabled,
            settings.general.serie_default_profile,
            session=database,
        )

        # Get current shows in DB (scoped to this instance when instance-synced,
        # so removed-series computation never sees another instance's shows).
        current_shows_db = set(
            database.execute(
                scoped(
                    select(TableShows.sonarrSeriesId),
                    TableShows.arr_instance_id,
                    arr_instance_id,
                )
            )
            .scalars()
            .all()
        )

        initial_empty_instance = (
            len(current_shows_db) == 0
            and database.execute(
                scoped(
                    select(TableEpisodes.id).limit(1),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            is None
        )

        current_shows_sonarr = set()

        series_count = len(series)
        skipped_count = 0

        series_monitored = None
        if settings.sonarr.sync_only_monitored_series:
            # Get current series monitored status in DB, scoped to this instance
            series_monitored = get_series_monitored_table(
                arr_instance_id=arr_instance_id
            )

        trace(f"Starting sync for {series_count} shows")

        # Pass 1: apply monitoring filters and decide which series we
        # will actually process. Doing this up-front lets the parallel
        # episode prefetch only fan out HTTP requests for the kept
        # series, and keeps the trace messages aligned with Sonarr's
        # original ordering.
        shows_to_process = []
        for i, show in enumerate(series, start=1):
            if settings.sonarr.sync_only_monitored_series:
                monitored_status_db = series_monitored.get(show["id"])
                if monitored_status_db is not None:
                    monitored_status_db = bool_map.get(monitored_status_db)
                if monitored_status_db is None:
                    # not in db, need to add
                    pass
                elif monitored_status_db != show["monitored"]:
                    # monitored status changed and we don't know about it until now
                    trace(f"{i}: (Monitor Status Mismatch) {show['title']}")
                    # pass
                elif not show["monitored"]:
                    # Add unmonitored series in sonarr to current series list, otherwise it will be deleted from db
                    trace(f"{i}: (Skipped Unmonitored) {show['title']}")
                    current_shows_sonarr.add(show["id"])
                    skipped_count += 1
                    continue

            current_shows_sonarr.add(show["id"])
            shows_to_process.append((i, show))

        process_count = len(shows_to_process)
        jobs_queue.update_job_progress(job_id=job_id, progress_max=process_count)

        skipped_series = []

        # Pass 2: parallel-prefetch the per-series episode lists from
        # Sonarr (the dominant wall-clock cost of a full sync) while
        # walking the kept series serially. update_one_series runs in
        # the main thread so DB writes stay single-threaded; only the
        # GET /api/v3/episode HTTP calls are fanned out.
        apikey_sonarr = settings.sonarr.apikey
        with ThreadPoolExecutor(
            max_workers=SONARR_PREFETCH_WORKERS,
            thread_name_prefix="bazarr-sonarr-prefetch",
        ) as executor:
            # Submitted a window at a time, not all at once. Submitting every
            # series up front bounds nothing: the fetchers finish far ahead of a
            # consumer that writes to the database serially, so completed
            # results simply queue up and peak memory tracks the size of the
            # library. Topping the window up as each result is consumed keeps
            # the outstanding payloads proportional to the fan-out instead.
            def _prefetch(entry):
                _, show = entry
                return executor.submit(
                    get_episodes_from_sonarr_api,
                    apikey_sonarr=apikey_sonarr,
                    series_id=show["id"],
                    arr_client=arr_client,
                )

            upcoming = iter(shows_to_process)
            in_flight = deque(
                (entry, _prefetch(entry))
                for entry in itertools.islice(upcoming, SONARR_PREFETCH_WINDOW)
            )

            processed_index = 0
            consecutive_failures = 0
            stopped_fetching = False
            while in_flight:
                (orig_index, show), episode_future = in_flight.popleft()
                # Top the window up before the slow part, so the fetchers stay
                # busy while this series is written. Once the prefetch has
                # stopped, the rest are queued with no fetch at all.
                following = next(upcoming, None)
                if following is not None:
                    in_flight.append(
                        (following, None if stopped_fetching else _prefetch(following))
                    )
                processed_index += 1
                jobs_queue.update_job_progress(
                    job_id=job_id,
                    progress_value=processed_index,
                    progress_message=show["title"],
                )
                trace(f"{orig_index}: (Processing) {show['title']}")

                # Update series row in DB - reuse the show payload we
                # already have from the bulk Sonarr fetch and the cached
                # existence answer from current_shows_db so the helper
                # doesn't re-issue a SELECT or per-series GET. The bulk
                # caller drives episode sync explicitly below using the
                # pre-fetched payload, so suppress the helper's internal
                # sync_episodes call.
                update_one_series(
                    show["id"],
                    action="updated",
                    series_data=show,
                    audio_profiles=audio_profiles,
                    tags_dict=tags_dict,
                    language_profiles=language_profiles,
                    existing_in_db=show["id"] in current_shows_db,
                    skip_episode_sync=True,
                    arr_instance_id=arr_instance_id,
                    arr_client=arr_client,
                    serie_default_profile=serie_default_profile,
                )

                episodes_data = None
                if episode_future is not None and not episode_future.cancelled():
                    try:
                        episodes_data = episode_future.result()
                    except Exception:
                        logging.exception(
                            f"BAZARR error pre-fetching episodes for series {show['id']}"  # noqa: G004
                        )

                if episodes_data is None:
                    # The fetcher already logged why. Handing None to
                    # sync_episodes would make it ask Sonarr a second time, so
                    # skip the series: its episodes stay as they are until the
                    # next sync.
                    skipped_series.append(show["id"])
                    if episode_future is not None and not stopped_fetching:
                        consecutive_failures += 1
                        if consecutive_failures >= SONARR_PREFETCH_FAILURE_LIMIT:
                            stopped_fetching = True
                            # Drop the queued fetches that have not started yet.
                            for _, pending in in_flight:
                                if pending is not None:
                                    pending.cancel()
                    continue

                consecutive_failures = 0
                outcome = sync_episodes(
                    series_id=show["id"],
                    episodes_data=episodes_data,
                    arr_instance_id=arr_instance_id,
                    arr_client=arr_client,
                    initial_empty_instance=initial_empty_instance,
                )
                del episodes_data
                # A series whose episode or episode-file answer could not be
                # decoded, or whose default instance could not be resolved, was
                # skipped whole the way a failed episode fetch is, so it belongs
                # in the skipped count and the job name too.
                if outcome is SYNC_SKIPPED_UNREADABLE_EPISODE_FILES:
                    skipped_series.append(show["id"])

        # Calculate series to remove from DB
        removed_series = current_shows_db - current_shows_sonarr

        for removed_series_id in removed_series:
            # Remove series from DB - we know it exists in DB (it came
            # from current_shows_db) so skip the existence SELECT.
            update_one_series(
                removed_series_id,
                action="deleted",
                existing_in_db=True,
                arr_instance_id=arr_instance_id,
                arr_client=arr_client,
            )

        if settings.sonarr.sync_only_monitored_series:
            trace(f"skipped {skipped_count} unmonitored series out of {series_count}")

        if skipped_series:
            shown_ids = ", ".join(
                str(x) for x in skipped_series[:SONARR_SKIPPED_IDS_LOGGED]
            )
            if len(skipped_series) > SONARR_SKIPPED_IDS_LOGGED:
                shown_ids += ", ..."
            logging.warning(
                "BAZARR skipped the episode sync for %d of %d series%s; their episodes were left "
                "unchanged until the next sync. Series ids: %s",
                len(skipped_series),
                process_count,
                f" (stopped asking after {SONARR_PREFETCH_FAILURE_LIMIT} failures in a row)"
                if stopped_fetching
                else "",
                shown_ids,
            )
            jobs_queue.update_job_name(
                job_id=job_id,
                new_job_name=f"Synced series with Sonarr ({len(skipped_series)} skipped)",
            )
        else:
            logging.debug("BAZARR All series synced from Sonarr into database.")
            jobs_queue.update_job_name(
                job_id=job_id, new_job_name="Synced series with Sonarr"
            )

    gc.collect()


def update_series_for_instance(arr_instance_id, job_id=None, wait_for_completion=False):
    """Bulk-sync one Sonarr instance (scheduler fan-out entry).

    Mirrors update_series's enqueue-then-run so only the int arr_instance_id
    travels through the job queue (add_job_from_function captures this frame's
    locals); the per-instance ArrClient is built on the real run, never queued.
    A missing/disabled instance is skipped.
    """
    if not job_id:
        jobs_queue.add_job_from_function(
            f"Syncing series with Sonarr (instance {arr_instance_id})",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return
    arr_client = client_for_instance(database, arr_instance_id)
    if arr_client is None:
        logging.warning(
            "BAZARR skipping Sonarr sync for unknown/disabled instance %s",
            arr_instance_id,
        )
        return
    update_series(job_id=job_id, arr_instance_id=arr_instance_id, arr_client=arr_client)


def sync_one_series(series_id, arr_instance_id=None, job_id=None):
    """Sync one series with Sonarr from its detail page, as a queued job.

    The request used to fetch the series and its episodes itself, which held
    the page's request for as long as Sonarr took to answer. Pressing it again
    while it runs follows the job that is running.
    """
    if not job_id:
        return jobs_queue.add_job_from_function(
            "Syncing series with Sonarr", is_progress=False, return_existing=True
        )

    from app.job_errors import ArrSyncFailed, ArrSyncSkipped, reason_of
    from app.jobs_queue import JobFailed

    show = database.execute(
        scoped(
            select(TableShows.title).where(TableShows.sonarrSeriesId == series_id),
            TableShows.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    title = show.title if show else f"series {series_id}"
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Syncing {title} with Sonarr"
    )
    try:
        if arr_instance_id is not None:
            update_one_series_for_instance(
                arr_instance_id, series_id, "updated", raise_on_failure=True
            )
        else:
            update_one_series(series_id, "updated", raise_on_failure=True)
    except ArrSyncSkipped as skipped:
        # Left alone on purpose, so the job ends as a skip and not as a sync that happened.
        jobs_queue.update_job_name(
            job_id=job_id,
            new_job_name=f"Skipped syncing {title} with Sonarr: {skipped.reason}",
        )
        return
    except Exception as error:
        logging.warning(
            "BAZARR syncing series %s with Sonarr failed: reason=%s",
            series_id,
            reason_of(error),
        )
        raise JobFailed(
            f"Syncing {title} with Sonarr failed: {reason_of(error)}",
            reason=error.reason if isinstance(error, ArrSyncFailed) else "failed",
        ) from error
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Synced {title} with Sonarr"
    )


def update_one_series_for_instance(
    arr_instance_id, series_id, action, raise_on_failure=False, **kwargs
):
    """Single-series sync scoped to one instance (webhook/signalr entry)."""
    arr_client = client_for_instance(database, arr_instance_id)
    if arr_client is None:
        if raise_on_failure:
            from app.job_errors import ArrSyncFailed

            raise ArrSyncFailed(
                f"Sonarr instance {arr_instance_id} is not configured",
                "arr_instance_unknown",
            )
        logging.warning(
            "BAZARR skipping Sonarr series %s for unknown instance %s",
            series_id,
            arr_instance_id,
        )
        return
    update_one_series(
        series_id,
        action,
        arr_instance_id=arr_instance_id,
        arr_client=arr_client,
        raise_on_failure=raise_on_failure,
        **kwargs,
    )


def _raise_if_episodes_skipped(episodes_outcome, raise_on_failure):
    """Tell the detail page's job that the series was written but its episodes were not synced.

    sync_episodes leaves the episodes alone when Sonarr's answer cannot be read or no enabled default
    instance owns the series. The series row is already updated, so this is raised last, and only for a
    caller that asked to hear about it: the job then ends as a named skip and not as a sync that ran.
    """
    if raise_on_failure and episodes_outcome is SYNC_SKIPPED_UNREADABLE_EPISODE_FILES:
        from app.job_errors import ArrSyncSkipped

        raise ArrSyncSkipped(
            "its episodes were left unchanged, because Sonarr's episode list could not be "
            "read or no enabled default Sonarr instance owns the series"
        )


def update_one_series(
    series_id,
    action,
    is_signalr=False,
    series_data=None,
    audio_profiles=None,
    tags_dict=None,
    language_profiles=None,
    existing_in_db=None,
    skip_episode_sync=False,
    arr_instance_id=None,
    arr_client=None,
    serie_default_profile=_UNRESOLVED,
    raise_on_failure=False,
):
    """Update or delete one series in the DB.

    ``raise_on_failure`` makes a series Sonarr cannot return raise
    ``ArrSyncFailed`` instead of being logged and skipped, for the detail
    page's job, which has to tell the user the sync did not happen.

    Optional injected arguments let the bulk `update_series()` caller
    skip the per-series Sonarr HTTP fetch and the three invariant
    profile / tag / language-profile lookups. `existing_in_db` lets
    the bulk caller answer the row-exists question from the cached
    `current_shows_db` set rather than re-issuing N SELECTs (and the
    fallback only fetches the indexed PK column rather than the full
    row). `skip_episode_sync` lets the bulk caller drive episode sync
    itself - typically with pre-fetched episode payloads - so the
    helper does not start its own serial HTTP fetch. Single-series
    callers (signalr feed, frontend "sync now" button, deletion path)
    call with only series_id + action and the helper falls back to
    the inline behavior.
    """
    logging.debug("BAZARR syncing this specific series from Sonarr: %s", series_id)
    episodes_outcome = None

    # Single-series callers only. The bulk sync always answers existing_in_db
    # and runs only while Sonarr is switched on, when the startup backfill
    # builds an instance for what it writes anyway.
    if (
        arr_instance_id is None
        and existing_in_db is None
        and skip_unscoped_sync(
            database, "sonarr", settings.general.use_sonarr, f"series {series_id}"
        )
    ):
        if raise_on_failure:
            from app.job_errors import ArrSyncSkipped

            raise ArrSyncSkipped("no enabled Sonarr instance owns it")
        return

    # Check if there's a row in database for this series ID. The
    # bulk caller already knows the answer from `current_shows_db`;
    # otherwise fetch only the indexed PK column instead of the full
    # row (the rest of this function only uses the boolean answer).
    if existing_in_db is None:
        existing_in_db = (
            database.execute(
                scoped(
                    select(TableShows.sonarrSeriesId).where(
                        TableShows.sonarrSeriesId == series_id
                    ),
                    TableShows.arr_instance_id,
                    arr_instance_id,
                )
            ).scalar()
            is not None
        )

    # Delete series from DB
    if action == "deleted" and existing_in_db:
        # The mismatch records are per episode, so a series deletion has to take
        # every one of its episodes' records with it.
        forget_media_by_upstream(
            "series", [], arr_instance_id, series_upstream_id=int(series_id)
        )
        database.execute(
            scoped(
                delete(TableShows).where(TableShows.sonarrSeriesId == int(series_id)),
                TableShows.arr_instance_id,
                arr_instance_id,
            )
        )

        event_stream(type="series", action="delete", payload=int(series_id))
        return

    # Fetch invariants only when the bulk caller didn't pre-load them.
    if audio_profiles is None:
        audio_profiles = get_profile_list()
    if tags_dict is None:
        tags_dict = get_tags()
    if language_profiles is None:
        language_profiles = get_language_profiles()

    # series_data: the bulk caller passes the show dict from the
    # complete-list Sonarr API response so we don't re-issue
    # GET /api/v3/series/{id} N times. When it's missing (signalr
    # feed, manual refresh) we fetch the single record on demand.
    if series_data is None:
        try:
            series_data_list = get_series_from_sonarr_api(
                apikey_sonarr=settings.sonarr.apikey,
                sonarr_series_id=int(series_id),
                arr_client=arr_client,
            )
        except Exception as error:
            if raise_on_failure:
                from app.job_errors import ArrSyncFailed, reason_of

                raise ArrSyncFailed(
                    f"Sonarr could not return series {series_id}: {reason_of(error)}",
                    "sonarr_unreachable",
                ) from error
            logging.exception(
                f"BAZARR cannot get series with ID {series_id} from Sonarr API."  # noqa: G004
            )
            return
        if not series_data_list:
            # The fetch helper has already logged why when Sonarr did not answer.
            if raise_on_failure:
                from app.job_errors import ArrSyncFailed

                raise ArrSyncFailed(
                    f"Sonarr did not return series {series_id}", "sonarr_unreachable"
                )
            return
        series_payload = series_data_list[0]
    else:
        series_payload = series_data

    # Resolve the owning instance once: the explicit instance when this sync is
    # instance-scoped, else the enabled default for the single-instance path.
    # stamp_owner leaves the column unset when neither exists (pre-backfill),
    # preserving legacy NULL behaviour.
    instance_id = (
        arr_instance_id
        if arr_instance_id is not None
        else default_instance_id(database, "sonarr")
    )

    # Default languages profile for a series this pass INSERTS: the owning
    # instance's override when it has one, otherwise the global default exactly
    # as before. An instance without an override changes nothing, which is what
    # keeps single-instance installs on the profile they already have. A tag
    # match still wins over both, inside seriesParser.
    # Resolved by the bulk caller when there is one: the lookup issues an
    # indexed query whenever an instance override is set, and the answer is the
    # same for every series in a sync. Single-series callers (signalr, the
    # manual refresh buttons) keep resolving it here, like the other invariants
    # this function still fetches lazily for them.
    if serie_default_profile is _UNRESOLVED:
        serie_default_profile = resolve_default_profile(
            instance_id,
            settings.general.serie_default_enabled,
            settings.general.serie_default_profile,
            session=database,
        )

    if action == "updated" and existing_in_db:
        # Update existing series in DB
        series = seriesParser(
            series_payload,
            action="update",
            tags_dict=tags_dict,
            language_profiles=language_profiles,
            serie_default_profile=serie_default_profile,
            audio_profiles=audio_profiles,
        )
        try:
            series["updated_at_timestamp"] = datetime.now()
            stamp_owner(series, instance_id)
            database.execute(
                scoped(
                    update(TableShows)
                    .values(series)
                    .where(TableShows.sonarrSeriesId == series["sonarrSeriesId"]),
                    TableShows.arr_instance_id,
                    arr_instance_id,
                )
            )
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot update series {series['path']} because of {e}"  # noqa: G004
            )
        else:
            if not is_signalr and not skip_episode_sync:
                # Sonarr emit two SignalR events when episodes must be refreshed.
                # The one that gets there doesn't include the episodeChanged flag.
                # The episodes are synced only when this function is called from the
                # frontend sync button in the episodes' page.
                episodes_outcome = sync_episodes(
                    series_id=int(series_id),
                    arr_instance_id=arr_instance_id,
                    arr_client=arr_client,
                )
            event_stream(type="series", action="update", payload=int(series_id))
            logging.debug(
                "BAZARR updated this series into the database:%s",
                path_mappings.path_replace(series["path"]),
            )
            _raise_if_episodes_skipped(episodes_outcome, raise_on_failure)
    elif action == "updated" and not existing_in_db:
        # Insert new series in DB
        series = seriesParser(
            series_payload,
            action="insert",
            tags_dict=tags_dict,
            language_profiles=language_profiles,
            serie_default_profile=serie_default_profile,
            audio_profiles=audio_profiles,
        )

        try:
            series["created_at_timestamp"] = datetime.now()
            stamp_owner(series, instance_id)
            database.execute(insert(TableShows).values(series))
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot insert series {series['path']} because of {e}"  # noqa: G004
            )
        else:
            if not is_signalr and not skip_episode_sync:
                # Newly inserted series have zero episodes in the DB; the
                # bulk update_series() loop relies on this call to
                # populate them. signalr callers get their own episode
                # events from Sonarr and skip this path.
                episodes_outcome = sync_episodes(
                    series_id=int(series_id),
                    arr_instance_id=arr_instance_id,
                    arr_client=arr_client,
                )
            event_stream(type="series", action="update", payload=int(series_id))
            logging.debug(
                "BAZARR inserted this series into the database:%s",
                path_mappings.path_replace(series["path"]),
            )
            _raise_if_episodes_skipped(episodes_outcome, raise_on_failure)
