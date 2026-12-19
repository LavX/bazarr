# coding=utf-8

import os
import logging
import operator
import semver

from sqlalchemy.exc import IntegrityError
from datetime import datetime
from functools import reduce

from constants import MINIMUM_VIDEO_SIZE
from app.database import (
    database,
    TableShows,
    TableEpisodes,
    TableArrInstances,
    delete,
    update,
    insert,
    select,
    get_exclusion_clause,
)
from app.config import settings
from utilities.path_mappings import path_mappings
from subtitles.indexer.series import store_subtitles, series_full_scan_subtitles  # noqa: F401
from subtitles.mass_download import episode_download_subtitles  # noqa: F401
from app.event_handler import event_stream
from subtitles.mismatch import forget_media_by_upstream
from sonarr.info import get_sonarr_info
from app.jobs_queue import jobs_queue
from app.notifier import send_notifications
from subtitles.adaptive_searching import is_search_active
from arr_instances.resolution import (
    client_for_instance,
    default_instance_id,
    scoped,
    skip_unscoped_sync,
    sonarr_series_owner,
    stamp_owner,
)

from .parser import episodeParser
from .utils import get_episodes_from_sonarr_api, get_episodesFiles_from_sonarr_api

# map between booleans and strings in DB
bool_map = {"True": True, "False": False}

FEATURE_PREFIX = "SYNC_EPISODES "

# Max rows per batched INSERT. Each episode row binds ~19 values, so
# 50 stays well under SQLite's legacy SQLITE_MAX_VARIABLE_NUMBER (999)
# while still amortizing round-trip cost for typical full-season
# inserts on modern SQLite/PostgreSQL deployments.
EPISODE_INSERT_CHUNK_SIZE = 50

# Returned by sync_episodes when the series was skipped whole: its episode-file
# answer could not be decoded, its episode list could not be fetched or decoded
# into an episode array, or no enabled default Sonarr instance exists to own
# the sync. The bulk sync counts that series as skipped the way it counts a
# failed pre-fetch. Every other return, including the implicit one, means the
# sync itself ran.
SYNC_SKIPPED_UNREADABLE_EPISODE_FILES = object()


def trace(message):
    if settings.general.debug:
        logging.debug(FEATURE_PREFIX + message)  # noqa: G003


def get_episodes_monitored_table(series_id, arr_instance_id=None):
    episodes_monitored = database.execute(
        scoped(
            select(TableEpisodes.episode_file_id, TableEpisodes.monitored).where(
                TableEpisodes.sonarrSeriesId == series_id
            ),
            TableEpisodes.arr_instance_id,
            arr_instance_id,
        )
    ).all()
    episode_dict = dict((x, y) for x, y in episodes_monitored)
    return episode_dict


def check_actual_file_size(original_episode_path):
    try:
        bazarr_file_size = os.path.getsize(
            path_mappings.path_replace(original_episode_path)
        )
    except OSError:
        bazarr_file_size = 0

    return bazarr_file_size > MINIMUM_VIDEO_SIZE


def sync_episodes(
    series_id,
    defer_search=False,
    is_signalr=False,
    episodes_data=None,
    arr_instance_id=None,
    arr_client=None,
    initial_empty_instance=None,
):
    """Sync one series' episodes between Sonarr and the local DB.

    The bulk update_series() caller pre-fetches episode lists in
    parallel and passes them in via `episodes_data` so we skip the
    serial per-series HTTP call. Single-series callers (signalr,
    manual refresh, the insert/update branches in update_one_series)
    omit it and we fetch on demand as before.
    """
    logging.debug(
        "BAZARR Starting episodes sync from Sonarr for series ID %s.", series_id
    )
    apikey_sonarr = settings.sonarr.apikey

    # Get current episodes for the series in ONE narrow-column SELECT.
    # Pre-refactor this issued two adjacent queries: a small one for the
    # id list, then a `select(TableEpisodes)` that pulled the FULL row
    # (including the heavy ffprobe_cache blob) into a dict only used for
    # comparing against episodeParser output. Combine into one query
    # that fetches just the parser-output columns - the only fields the
    # comparison and the per-row update path actually read.
    if not series_id:
        return

    # Resolve the sync scope BEFORE the first database access. A caller that
    # names no instance (manual syncs, settings-triggered syncs, the bulk
    # update_series() run without an instance) is a default-instance sync, so
    # its rows belong to the enabled default. Leaving the scope unset kept the
    # current-rows read, the deletes, the updates and the mismatch cleanup
    # below unscoped, and on a multi-instance install those span instances: an
    # upstream series or episode id shared with another instance could delete
    # or rewrite its rows. A pre-backfill install has no instance row at all
    # and keeps the legacy unscoped behaviour. Saved instances without an
    # enabled default name no owner, so the series is skipped rather than risk
    # another instance's rows.
    if arr_instance_id is None:
        arr_instance_id = default_instance_id(database, "sonarr")
        if (
            arr_instance_id is None
            and database.execute(
                select(TableArrInstances.id)
                .where(TableArrInstances.kind == "sonarr")
                .limit(1)
            ).first()
            is not None
        ):
            logging.warning(
                "BAZARR cannot tell which instance owns the episodes of series %s "
                "because no enabled default Sonarr instance exists; the series was "
                "skipped and no episode was deleted",
                series_id,
            )
            return SYNC_SKIPPED_UNREADABLE_EPISODE_FILES

    if initial_empty_instance is None:
        initial_empty_instance = (
            database.execute(
                scoped(
                    select(TableEpisodes.id).limit(1),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            is None
        )
    imported_episodes_for_plugins = []
    current_episodes_in_db_row_as_dict = {
        row.sonarrEpisodeId: {
            "sonarrSeriesId": row.sonarrSeriesId,
            "sonarrEpisodeId": row.sonarrEpisodeId,
            "title": row.title,
            "path": row.path,
            "season": row.season,
            "episode": row.episode,
            "sceneName": row.sceneName,
            "monitored": row.monitored,
            "format": row.format,
            "resolution": row.resolution,
            "video_codec": row.video_codec,
            "audio_codec": row.audio_codec,
            "episode_file_id": row.episode_file_id,
            "audio_language": row.audio_language,
            "file_size": row.file_size,
            "absoluteEpisode": row.absoluteEpisode,
            "tvdbId": row.tvdbId,
        }
        for row in database.execute(
            scoped(
                select(
                    TableEpisodes.sonarrSeriesId,
                    TableEpisodes.sonarrEpisodeId,
                    TableEpisodes.title,
                    TableEpisodes.path,
                    TableEpisodes.season,
                    TableEpisodes.episode,
                    TableEpisodes.sceneName,
                    TableEpisodes.monitored,
                    TableEpisodes.format,
                    TableEpisodes.resolution,
                    TableEpisodes.video_codec,
                    TableEpisodes.audio_codec,
                    TableEpisodes.episode_file_id,
                    TableEpisodes.audio_language,
                    TableEpisodes.file_size,
                    TableEpisodes.absoluteEpisode,
                    TableEpisodes.tvdbId,
                ).where(TableEpisodes.sonarrSeriesId == series_id),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).all()
    }
    current_episodes_id_db_list = list(current_episodes_in_db_row_as_dict.keys())

    current_episodes_sonarr = []
    episodes_to_update = []
    episodes_to_add = []

    # Get episodes data for a series from Sonarr (or use the
    # pre-fetched payload from the bulk update_series() caller).
    if episodes_data is None:
        episodes = get_episodes_from_sonarr_api(
            apikey_sonarr=apikey_sonarr, series_id=series_id, arr_client=arr_client
        )
    else:
        episodes = episodes_data
    # A fetch failure and a real empty list are different answers and must not
    # share a branch. Only a list is a real answer: the fetch helper answers
    # None for a connection error, a non-200 status or a body that is not JSON,
    # and a 200 carrying a JSON object or a string instead of the episode array
    # is just as unreadable. Nothing in any of those can be trusted, and
    # reading it as "no episodes" would delete every local row of the series on
    # a transient Sonarr outage or a proxy interposing a different body, so the
    # series is skipped and the sentinel return tells the bulk sync to count it
    # as skipped. An empty list is a real answer: Sonarr has no episodes for
    # this series anymore, so the delete path below removes the stale local
    # rows.
    if not isinstance(episodes, list):
        logging.error(
            "BAZARR could not read the episodes of series %s from Sonarr; "
            "the series was skipped and no episode was deleted",
            series_id,
        )
        return SYNC_SKIPPED_UNREADABLE_EPISODE_FILES

    # Episodes inherit their owning instance (and local series ref) from
    # their parent series. Resolved BEFORE parsing, not after: episodeParser
    # reads the embedded audio track, and that metadata cache is keyed by
    # the owning instance, so handing it an unresolved scope would leave the
    # cache query unscoped. The lookup is scoped to the sync's instance, so a
    # parent row of another instance that happens to share the upstream series
    # id is never adopted: the episodes written here belong to the synced
    # instance, and the local series ref stays unset when its parent row does
    # not exist in scope yet. Falls back to the default instance when the
    # parent is unstamped; leaves both unset for a pre-backfill install.
    owner_instance_id, parent_local_id = sonarr_series_owner(
        database, series_id, arr_instance_id
    )
    if arr_instance_id is not None:
        owner_instance_id = arr_instance_id

    # The scope was resolved at entry, so the reads, deletes, updates and
    # mismatch cleanup below are all confined to the instance being synced.
    # A pre-backfill install has no instances at all: every row is the
    # implicit default's and the operations stay unscoped, as before.
    delete_scope = arr_instance_id

    sonarr_version = get_sonarr_info.semver()
    if episodes and not (
        sonarr_version and sonarr_version >= semver.Version(*(4, 0, 9, 2421))
    ):
        # For Sonarr lower than 4.0.9.2421, we need to update episodes to integrate the
        # episodeFile API endpoint results. An empty episode list needs no file records,
        # so the endpoint is not asked at all; a failed fetch below must not turn an
        # empty answer into a skipped series either.
        episodeFiles = get_episodesFiles_from_sonarr_api(
            apikey_sonarr=apikey_sonarr, series_id=series_id, arr_client=arr_client
        )
        if not isinstance(episodeFiles, list):
            # A body that is not a JSON episode-file array is a failed fetch,
            # not an empty answer: a decoded object or string would leave every
            # episode without its file record below, so every one of them
            # would count as gone and the sync would delete the whole series
            # (an object answer would crash at the id lookup instead). Skip
            # the series instead, the way a failed episodes fetch does.
            logging.error(
                "BAZARR could not read the episode files of series %s from Sonarr; "
                "the series was skipped and no episode was deleted",
                series_id,
            )
            return SYNC_SKIPPED_UNREADABLE_EPISODE_FILES
        if episodeFiles:
            for episode in episodes:
                if episode["hasFile"]:
                    item = [
                        x for x in episodeFiles if x["id"] == episode["episodeFileId"]
                    ]
                    if item:
                        episode["episodeFile"] = item[0]

    sync_monitored = (
        settings.sonarr.sync_only_monitored_series
        and settings.sonarr.sync_only_monitored_episodes
    )
    if sync_monitored:
        episodes_monitored = get_episodes_monitored_table(series_id, arr_instance_id)
        skipped_count = 0

    for episode in episodes:
        if "hasFile" in episode and episode["hasFile"] and "episodeFile" in episode:
            if sync_monitored:
                try:
                    monitored_status_db = bool_map[
                        episodes_monitored[episode["episodeFileId"]]
                    ]
                except KeyError:
                    monitored_status_db = None

                if monitored_status_db is None:
                    # not in db, might need to add, if we have a file on disk
                    pass
                elif monitored_status_db != episode["monitored"]:
                    # monitored status changed and we don't know about it until now
                    trace(f"(Monitor Status Mismatch) {episode['title']}")
                    # pass
                elif not episode["monitored"]:
                    # Add unmonitored episode in sonarr to current episode list, otherwise it will be deleted from db
                    current_episodes_sonarr.append(episode["id"])
                    skipped_count += 1
                    continue

            if (
                episode["episodeFile"]["size"] > MINIMUM_VIDEO_SIZE
                or check_actual_file_size(episode["episodeFile"]["path"])
                or (
                    settings.general.enable_strm_support
                    and episode["episodeFile"]["path"].lower().endswith(".strm")
                )
            ):
                # Add episodes in sonarr to current episode list
                current_episodes_sonarr.append(episode["id"])

                # Parse episode data
                if episode["id"] in current_episodes_in_db_row_as_dict:
                    parsed_episode = episodeParser(
                        episode, arr_instance_id=owner_instance_id
                    )
                    if not set(parsed_episode.items()).issubset(
                        set(current_episodes_in_db_row_as_dict[episode["id"]].items())
                    ):
                        episodes_to_update.append(parsed_episode)
                else:
                    episodes_to_add.append(
                        episodeParser(episode, arr_instance_id=owner_instance_id)
                    )

    if sync_monitored:
        # try to avoid unnecessary database calls
        if settings.general.debug:
            series_title = database.execute(
                scoped(
                    select(TableShows.title).where(
                        TableShows.sonarrSeriesId == series_id
                    ),
                    TableShows.arr_instance_id,
                    arr_instance_id,
                )
            ).first()[0]
            trace(
                f"Skipped {skipped_count} unmonitored episodes out of {len(episodes)} for {series_title}"
            )

    # Remove old episodes from DB
    episodes_to_delete = list(
        set(current_episodes_id_db_list) - set(current_episodes_sonarr)
    )

    if not episodes:
        # An empty answer removes every row of the series in the owning scope.
        # The current-rows read above runs in the same owning scope, so its
        # id list is already limited to this instance's episodes. Upstream
        # episode ids still collide across instances and series: applying an
        # id list to the owning scope could delete and clean up an unrelated
        # series' episode that happens to share an id. This read only decides
        # whether there is anything to delete; the delete below is carried by
        # the series clause in the owning scope, never by an id list. Within
        # one instance an episode id belongs to exactly one series, so the
        # series clause never blocks a legitimate delete.
        episodes_to_delete = (
            database.execute(
                scoped(
                    select(TableEpisodes.sonarrEpisodeId).where(
                        TableEpisodes.sonarrSeriesId == series_id
                    ),
                    TableEpisodes.arr_instance_id,
                    delete_scope,
                )
            )
            .scalars()
            .all()
        )

    rows_changed = False

    if len(episodes_to_delete):
        # Before the row goes: the mismatch record points at the local id with
        # no foreign key to enforce it, and SQLite reuses a deleted id.
        if not episodes:
            forget_media_by_upstream(
                "series", [], delete_scope, series_upstream_id=series_id
            )
        else:
            forget_media_by_upstream("series", episodes_to_delete, delete_scope)
        try:
            if not episodes:
                # One bound variable per episode row overflows the 999-variable
                # limit of legacy SQLite builds on a series with about a
                # thousand episodes, the OperationalError escapes the
                # IntegrityError catch below, and it fires after the mismatch
                # records were already forgotten. Delete by series instead; the
                # scoped read above already gated that there is a row to lose.
                stmt = delete(TableEpisodes).where(
                    TableEpisodes.sonarrSeriesId == series_id
                )
            else:
                stmt = delete(TableEpisodes).where(
                    TableEpisodes.sonarrEpisodeId.in_(episodes_to_delete)
                )
            database.execute(scoped(stmt, TableEpisodes.arr_instance_id, delete_scope))
        except IntegrityError as e:
            logging.error(f"BAZARR cannot delete episodes because of {e}")  # noqa: G004
        else:
            # Per-row episode delete events used to fire one socketio
            # packet per row here (5000 packets for an initial sync of a
            # 5000-episode library). The frontend only needs to know that
            # episodes for this series changed; we coalesce all per-row
            # episode events into a single series.update emit at the end.
            rows_changed = True

    # Insert new episodes in DB. Batch inserts in fixed-size chunks to
    # stay under bind-parameter limits (SQLite builds with the legacy
    # 999-variable limit fail at ~52 rows since each episode row binds
    # ~19 values, and the IntegrityError catch wouldn't recover from
    # the resulting OperationalError). On IntegrityError fall back to
    # per-row inserts for that chunk only - preserving the existing
    # convert-to-update recovery for individual conflicting rows.
    if len(episodes_to_add):
        insertion_timestamp = datetime.now()
        for added_episode in episodes_to_add:
            added_episode["created_at_timestamp"] = insertion_timestamp
            stamp_owner(added_episode, owner_instance_id)
            if parent_local_id is not None:
                added_episode["series_id"] = parent_local_id

        for chunk_start in range(0, len(episodes_to_add), EPISODE_INSERT_CHUNK_SIZE):
            chunk = episodes_to_add[
                chunk_start : chunk_start + EPISODE_INSERT_CHUNK_SIZE
            ]
            try:
                database.execute(insert(TableEpisodes).values(chunk))
            except IntegrityError as batch_err:
                logging.debug(
                    "BAZARR batched episode insert failed (%s); "
                    "falling back to per-row insert with update recovery",
                    batch_err,
                )
                for added_episode in chunk:
                    try:
                        database.execute(insert(TableEpisodes).values(added_episode))
                    except IntegrityError as e:
                        logging.error(
                            f"BAZARR cannot insert episodes because of {e}. We'll try to update it instead."  # noqa: G004
                        )
                        del added_episode["created_at_timestamp"]
                        episodes_to_update.append(added_episode)
                    else:
                        store_subtitles(
                            added_episode["path"],
                            path_mappings.path_replace_instance(
                                added_episode["path"], arr_instance_id, "episode"
                            ),
                            arr_instance_id=arr_instance_id,
                        )
                        imported_episodes_for_plugins.append(added_episode)
                        rows_changed = True
            else:
                for added_episode in chunk:
                    store_subtitles(
                        added_episode["path"],
                        path_mappings.path_replace_instance(
                            added_episode["path"], arr_instance_id, "episode"
                        ),
                        arr_instance_id=arr_instance_id,
                    )
                    imported_episodes_for_plugins.append(added_episode)
                    rows_changed = True

    # Update existing episodes in DB
    if len(episodes_to_update):
        for updated_episode in episodes_to_update:
            previous_episode_id = updated_episode["sonarrEpisodeId"]
            # Read previous values from the cache built up at the top of
            # this function instead of re-querying. Pre-refactor this
            # loop ran an extra SELECT per updated episode just to read
            # episode_file_id + path - both are already in the dict.
            cached_previous = current_episodes_in_db_row_as_dict.get(
                previous_episode_id, {}
            )
            previous_episode_file_id = cached_previous.get("episode_file_id")
            previous_episode_path = cached_previous.get("path")

            try:
                updated_episode["updated_at_timestamp"] = datetime.now()
                # Stamp AFTER the subset-diff above (line ~188) so the added
                # key never forces a spurious update on the next sync.
                stamp_owner(updated_episode, owner_instance_id)
                if parent_local_id is not None:
                    updated_episode["series_id"] = parent_local_id
                database.execute(
                    scoped(
                        update(TableEpisodes)
                        .values(updated_episode)
                        .where(
                            TableEpisodes.sonarrEpisodeId
                            == updated_episode["sonarrEpisodeId"]
                        ),
                        TableEpisodes.arr_instance_id,
                        arr_instance_id,
                    )
                )
            except IntegrityError as e:
                logging.error(f"BAZARR cannot update episodes because of {e}")  # noqa: G004
            else:
                if (
                    previous_episode_file_id != updated_episode["episode_file_id"]
                    or previous_episode_path != updated_episode["path"]
                ):
                    # Store subtitles for updated episode where path or episode_file_id changed
                    logging.debug(
                        "BAZARR updating subtitles for episode %s",
                        updated_episode["path"],
                    )
                    store_subtitles(
                        updated_episode["path"],
                        path_mappings.path_replace_instance(
                            updated_episode["path"], arr_instance_id, "episode"
                        ),
                        arr_instance_id=arr_instance_id,
                    )
                    imported_episodes_for_plugins.append(updated_episode)
                else:
                    logging.debug(
                        "BAZARR skipping subtitle update for episode %s as path "
                        "and episode_file_id unchanged",
                        updated_episode["path"],
                    )
                rows_changed = True

    if imported_episodes_for_plugins and not initial_empty_instance:
        from provider_hub.hooks.events import emit_plugin_event

        for imp_ep in imported_episodes_for_plugins:
            mapped_imp = path_mappings.path_replace_instance(
                imp_ep["path"], arr_instance_id, "episode"
            )
            emit_plugin_event(
                "media_imported",
                {
                    "media_type": "episode",
                    "id": imp_ep["sonarrEpisodeId"],
                    "arr_instance_id": owner_instance_id,
                    "video_path": mapped_imp,
                },
            )

    # Downloading missing subtitles
    series_data = database.execute(
        scoped(
            select(TableShows.title, TableShows.year, TableShows.path).where(
                TableShows.sonarrSeriesId == series_id
            ),
            TableShows.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    if not series_data:
        pass
    else:
        if defer_search:
            logging.debug(
                "BAZARR searching for missing subtitles is deferred until scheduled task execution for this series: "
                "%s (%s)",
                series_data.title,
                series_data.year,
            )
        else:
            for episode in episodes_to_update + episodes_to_add:
                episode_title = (
                    f"{series_data.title} - S{episode['season']:02d}E{episode['episode']:02d} "
                    f"- {episode['title']}"
                )
                if _is_there_missing_subtitles(
                    episode_id=episode["sonarrEpisodeId"],
                    arr_instance_id=arr_instance_id,
                ):
                    if os.path.exists(path_mappings.path_replace(episode["path"])):
                        logging.debug(
                            "BAZARR downloading missing subtitles for this episode: %s",
                            episode_title,
                        )
                        jobs_queue.feed_jobs_pending_queue(
                            job_name=f"Downloading missing subtitles for "
                            f"{episode_title}",
                            module="subtitles.mass_download.series",
                            func="episode_download_subtitles",
                            args=[],
                            kwargs={
                                "no": episode["sonarrEpisodeId"],
                                "arr_instance_id": owner_instance_id,
                            },
                            is_signalr=is_signalr,
                        )
                    else:
                        logging.debug(
                            "BAZARR cannot find this episode file yet (Sonarr may be slow to import episode "
                            "between disks?). Searching for missing subtitles is deferred until scheduled "
                            "task execution for this episode: %s",
                            episode_title,
                        )
                else:
                    if (
                        is_signalr
                        and settings.general.notify_if_nothing_is_missing_for_signalr_event
                    ):
                        send_notifications(
                            series_id,
                            episode["sonarrEpisodeId"],
                            "There are no missing subtitles in this episode.",
                            arr_instance_id=arr_instance_id,
                        )
                    logging.debug(
                        "BAZARR no missing subtitles for this episode: %s",
                        episode_title,
                    )

    # One coalesced socketio packet per series replaces what used to be
    # up to thousands of per-row episode events. The frontend already
    # handles series.update for refresh purposes (used elsewhere via
    # update_series). When nothing changed, stay silent.
    if rows_changed:
        event_stream(type="series", action="update", payload=int(series_id))

    logging.debug(
        "BAZARR All episodes from series ID %s synced from Sonarr into database.",
        series_id,
    )


def sync_one_episode_for_instance(arr_instance_id, episode_id, **kwargs):
    """Single-episode sync scoped to one instance (webhook/signalr entry)."""
    arr_client = client_for_instance(database, arr_instance_id)
    if arr_client is None:
        logging.warning(
            "BAZARR skipping Sonarr episode %s for unknown instance %s",
            episode_id,
            arr_instance_id,
        )
        return
    sync_one_episode(
        episode_id, arr_instance_id=arr_instance_id, arr_client=arr_client, **kwargs
    )


def sync_one_episode(
    episode_id,
    defer_search=False,
    is_signalr=False,
    arr_instance_id=None,
    arr_client=None,
):
    logging.debug("BAZARR syncing this specific episode from Sonarr: %s", episode_id)
    if arr_instance_id is None:
        # A call that names no instance is the default instance's sync. Resolve
        # it once and hand the same answer to the guard, so a default disabled
        # between two reads cannot turn the row lookup, update or delete below
        # into an unscoped write against another instance's row.
        arr_instance_id = default_instance_id(database, "sonarr")
        if skip_unscoped_sync(
            database,
            "sonarr",
            settings.general.use_sonarr,
            f"episode {episode_id}",
            default_id=arr_instance_id,
        ):
            return
    apikey_sonarr = settings.sonarr.apikey

    # Check if there's a row in database for this episode ID
    existing_episode = database.execute(
        scoped(
            select(TableEpisodes.path, TableEpisodes.episode_file_id).where(
                TableEpisodes.sonarrEpisodeId == episode_id
            ),
            TableEpisodes.arr_instance_id,
            arr_instance_id,
        )
    ).first()

    try:
        # Get episode data from sonarr api
        episode = None
        episode_data = get_episodes_from_sonarr_api(
            apikey_sonarr=apikey_sonarr, episode_id=episode_id, arr_client=arr_client
        )
        if not episode_data:
            return

        else:
            if existing_episode and episode_data["hasFile"]:
                episode_data["episodeFile"] = get_episodesFiles_from_sonarr_api(
                    apikey_sonarr=apikey_sonarr,
                    episode_file_id=episode_data["episodeFileId"],
                    arr_client=arr_client,
                )
            # Resolve the owning instance (and local series ref) from the parent
            # series BEFORE parsing. episodeParser reads the embedded audio
            # track, and that metadata cache is keyed by the owning instance, so
            # the requested scope would leave the cache query unscoped. The upstream payload's
            # seriesId is what the parser itself stores as sonarrSeriesId.
            # seriesId is read defensively: a payload without it cannot be
            # parsed into a writable episode anyway, and the delete path used to
            # reach the parser without resolving an owner at all. Raising here
            # would land in the except below and abort the sync silently.
            owner_instance_id = parent_local_id = None
            if episode_data.get("seriesId") is not None:
                owner_instance_id, parent_local_id = sonarr_series_owner(
                    database, episode_data["seriesId"], arr_instance_id
                )
                if arr_instance_id is not None:
                    owner_instance_id = arr_instance_id
            episode = episodeParser(episode_data, arr_instance_id=owner_instance_id)
    except Exception:
        logging.exception(
            "BAZARR cannot get episode returned by SignalR feed from Sonarr API."
        )
        return

    # Drop useless events
    if not episode and not existing_episode:
        return

    # Remove episode from DB
    if not episode and existing_episode:
        # Resolve the LOCAL episode id BEFORE the row is deleted (#156): the
        # frontend caches episode detail by local id, and the upstream
        # sonarrEpisodeId is not unique across instances. Fall back to the
        # upstream id if the row vanished. The owning scope is resolved before
        # this point.
        local_id_row = database.execute(
            scoped(
                select(TableEpisodes.id).where(
                    TableEpisodes.sonarrEpisodeId == episode_id
                ),
                TableEpisodes.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        local_episode_id = local_id_row.id if local_id_row else int(episode_id)
        forget_media_by_upstream("series", [episode_id], arr_instance_id)
        try:
            database.execute(
                scoped(
                    delete(TableEpisodes).where(
                        TableEpisodes.sonarrEpisodeId == episode_id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            )
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot delete episode {existing_episode.path} because of {e}"  # noqa: G004
            )
        else:
            event_stream(type="episode", action="delete", payload=local_episode_id)
            logging.debug(
                "BAZARR deleted this episode from the database:%s",
                path_mappings.path_replace(existing_episode.path),
            )
        return

    # Update existing episodes in DB
    elif episode and existing_episode:
        _single_file_changed = getattr(
            existing_episode, "episode_file_id", None
        ) != episode.get("episode_file_id") or getattr(
            existing_episode, "path", None
        ) != episode.get("path")
        try:
            episode["updated_at_timestamp"] = datetime.now()
            stamp_owner(episode, owner_instance_id)
            if parent_local_id is not None:
                episode["series_id"] = parent_local_id
            database.execute(
                scoped(
                    update(TableEpisodes)
                    .values(episode)
                    .where(TableEpisodes.sonarrEpisodeId == episode_id),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            )
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot update episode {episode['path']} because of {e}"  # noqa: G004
            )
        else:
            store_subtitles(
                episode["path"],
                path_mappings.path_replace_instance(
                    episode["path"], arr_instance_id, "episode"
                ),
                arr_instance_id=arr_instance_id,
            )
            # Emit the LOCAL episode id (#156): the frontend caches episode
            # detail by local id, and the upstream sonarrEpisodeId is not unique
            # across instances. The owning scope is resolved before this point.
            local_id_row = database.execute(
                scoped(
                    select(TableEpisodes.id).where(
                        TableEpisodes.sonarrEpisodeId == episode_id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            event_stream(
                type="episode",
                action="update",
                payload=local_id_row.id if local_id_row else int(episode_id),
            )
            logging.debug(
                "BAZARR updated this episode into the database:%s",
                path_mappings.path_replace(episode["path"]),
            )
            if _single_file_changed:
                from provider_hub.hooks.events import emit_plugin_event

                emit_plugin_event(
                    "media_imported",
                    {
                        "media_type": "episode",
                        "id": episode_id,
                        "arr_instance_id": owner_instance_id,
                        "video_path": path_mappings.path_replace_instance(
                            episode["path"], arr_instance_id, "episode"
                        ),
                    },
                )

    # Insert new episodes in DB
    elif episode and not existing_episode:
        try:
            episode["created_at_timestamp"] = datetime.now()
            stamp_owner(episode, owner_instance_id)
            if parent_local_id is not None:
                episode["series_id"] = parent_local_id
            database.execute(insert(TableEpisodes).values(episode))
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot insert episode {episode['path']} because of {e}"  # noqa: G004
            )
        else:
            store_subtitles(
                episode["path"],
                path_mappings.path_replace_instance(
                    episode["path"], arr_instance_id, "episode"
                ),
                arr_instance_id=arr_instance_id,
            )
            # Emit the LOCAL episode id (#156): see the update branch above.
            local_id_row = database.execute(
                scoped(
                    select(TableEpisodes.id).where(
                        TableEpisodes.sonarrEpisodeId == episode_id
                    ),
                    TableEpisodes.arr_instance_id,
                    arr_instance_id,
                )
            ).first()
            event_stream(
                type="episode",
                action="update",
                payload=local_id_row.id if local_id_row else int(episode_id),
            )
            logging.debug(
                "BAZARR inserted this episode into the database:%s",
                path_mappings.path_replace(episode["path"]),
            )
            from provider_hub.hooks.events import emit_plugin_event

            emit_plugin_event(
                "media_imported",
                {
                    "media_type": "episode",
                    "id": episode_id,
                    "arr_instance_id": owner_instance_id,
                    "video_path": path_mappings.path_replace_instance(
                        episode["path"], arr_instance_id, "episode"
                    ),
                },
            )

    # Downloading missing subtitles
    if defer_search:
        logging.debug(
            "BAZARR searching for missing subtitles is deferred until scheduled task execution for this episode: "
            "%s",
            path_mappings.path_replace(episode["path"]),
        )
    else:
        series_title = database.execute(
            scoped(
                select(TableShows.title).where(
                    TableShows.sonarrSeriesId == episode["sonarrSeriesId"]
                ),
                TableShows.arr_instance_id,
                arr_instance_id,
            )
        ).first()[0]
        episode_full_title = (
            f"{series_title} - S{episode['season']:02d}E{episode['episode']:02d} - "
            f"{episode['title']}"
        )

        if os.path.exists(path_mappings.path_replace(episode["path"])):
            logging.debug(
                "BAZARR downloading missing subtitles for this episode: %s",
                episode_full_title,
            )
            if _is_there_missing_subtitles(
                episode_id=episode_id, arr_instance_id=arr_instance_id
            ):
                jobs_queue.feed_jobs_pending_queue(
                    job_name=f"Downloading missing subtitles for {series_title}",
                    module="subtitles.mass_download.series",
                    func="episode_download_subtitles",
                    args=[],
                    kwargs={"no": episode_id, "arr_instance_id": owner_instance_id},
                    is_signalr=is_signalr,
                )
            else:
                if (
                    is_signalr
                    and settings.general.notify_if_nothing_is_missing_for_signalr_event
                ):
                    send_notifications(
                        episode["sonarrSeriesId"],
                        episode_id,
                        "There are no missing subtitles in this episode.",
                        arr_instance_id=arr_instance_id,
                    )
                logging.debug(
                    "BAZARR no missing subtitles for this episode: %s",
                    episode_full_title,
                )
        else:
            logging.debug(
                "BAZARR cannot find this file yet (Sonarr may be slow to import episode between disks?). "
                "Searching for missing subtitles is deferred until scheduled task execution for this episode"
                ": %s",
                episode_full_title,
            )


def _is_there_missing_subtitles(
    series_id: int = None, episode_id: int = None, arr_instance_id: int = None
) -> bool:
    """
    Determines whether there are missing subtitles for a given series or episode.

    This function checks if there are missing subtitles based on the given
    series ID or episode ID. If both `series_id` and `episode_id` are provided,
    or if neither is provided, the function returns False. Otherwise, it evaluates
    the specified conditions to determine if subtitles are missing for the
    requested series or episode.

    :param series_id: The ID of the series to check for missing subtitles.
        Optional, defaults to None.
    :param episode_id: The ID of the episode to check for missing subtitles.
        Optional, defaults to None.
    :param arr_instance_id: The owning instance to confine the lookup to.
        Optional: a None scope is the legacy unscoped read.
    :return: Boolean indicating whether there are missing subtitles (`True`)
        or not (`False`).
    :rtype: bool
    """
    episodes_conditions = [
        (TableEpisodes.missing_subtitles.is_not(None)),
        (TableEpisodes.missing_subtitles != "[]"),
    ]
    if all([series_id, episode_id]) or not any([series_id, episode_id]):
        return False
    elif series_id:
        episodes_conditions.append(TableEpisodes.sonarrSeriesId == series_id)
    elif episode_id:
        episodes_conditions.append(TableEpisodes.sonarrEpisodeId == episode_id)
    episodes_conditions += get_exclusion_clause("series")
    missing_episodes = database.execute(
        scoped(
            select(TableEpisodes.missing_subtitles, TableEpisodes.failedAttempts)
            .select_from(TableEpisodes)
            .join(TableShows)
            .where(reduce(operator.and_, episodes_conditions)),
            TableEpisodes.arr_instance_id,
            arr_instance_id,
        )
    ).all()
    for missing_episode in missing_episodes:
        for language in missing_episode.missing_subtitles:
            if is_search_active(
                desired_language=language, attempt_string=missing_episode.failedAttempts
            ):
                return True
    return False
