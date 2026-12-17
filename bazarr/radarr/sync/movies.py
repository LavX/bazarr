# coding=utf-8

import logging
import os
import operator

from datetime import datetime
from functools import reduce

from app.config import settings
from app.database import (
    TableMovies,
    TableLanguagesProfiles,
    database,
    insert,
    update,
    delete,
    select,
    get_exclusion_clause,
)
from app.event_handler import event_stream
from subtitles.mismatch import forget_media_by_upstream
from app.jobs_queue import jobs_queue
from app.notifier import send_notifications_movie
from constants import MINIMUM_VIDEO_SIZE
from radarr.rootfolder import check_radarr_rootfolder
from subtitles.indexer.movies import store_subtitles_movie
from subtitles.mass_download import movies_download_subtitles  # noqa: F401
from utilities.path_mappings import path_mappings
from subtitles.adaptive_searching import is_search_active
from arr_instances.resolution import (
    client_for_instance,
    default_instance_id,
    resolve_default_profile,
    scoped,
    skip_unscoped_sync,
    stamp_owner,
)

from sqlalchemy.exc import IntegrityError
from .parser import movieParser
from .utils import get_profile_list, get_tags, get_movies_from_radarr_api

# map between booleans and strings in DB
bool_map = {"True": True, "False": False}

FEATURE_PREFIX = "SYNC_MOVIES "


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


def get_movie_file_size_from_db(movie_path):
    try:
        bazarr_file_size = os.path.getsize(path_mappings.path_replace_movie(movie_path))
    except OSError:
        bazarr_file_size = 0
    return bazarr_file_size


# Update movies in DB
def update_movie(updated_movie, arr_instance_id=None):
    try:
        previous_movie_data = database.execute(
            scoped(
                select(TableMovies.movie_file_id, TableMovies.path).where(
                    TableMovies.radarrId == updated_movie["radarrId"]
                ),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        ).first()

        previous_movie_id = updated_movie["radarrId"]
        previous_movie_file_id = previous_movie_data.movie_file_id
        previous_movie_path = previous_movie_data.path

        updated_movie["updated_at_timestamp"] = datetime.now()
        database.execute(
            scoped(
                update(TableMovies)
                .values(updated_movie)
                .where(TableMovies.radarrId == updated_movie["radarrId"]),
                TableMovies.arr_instance_id,
                arr_instance_id,
            )
        )
    except IntegrityError as e:
        logging.error(
            f"BAZARR cannot update movie {updated_movie['path']} because of {e}"  # noqa: G004
        )
    else:
        if (
            previous_movie_file_id != updated_movie["movie_file_id"]
            or previous_movie_path != updated_movie["path"]
        ):
            # Store subtitles for updated movie where path or movie_file_id changed
            logging.debug(
                f"BAZARR updating subtitles for movie {updated_movie['path']}"  # noqa: G004
            )
            store_subtitles_movie(
                updated_movie["path"],
                path_mappings.path_replace_instance(
                    updated_movie["path"], arr_instance_id, "movie"
                ),
                arr_instance_id=arr_instance_id,
            )
        else:
            logging.debug(
                f"BAZARR skipping subtitle update for movie {updated_movie['path']} as path "  # noqa: G004
                f"and movie_file_id unchanged"
            )

        event_stream(type="movie", action="update", payload=previous_movie_id)


def get_movie_monitored_status(movie_id, arr_instance_id=None):
    existing_movie_monitored = database.execute(
        scoped(
            select(TableMovies.monitored).where(TableMovies.radarrId == str(movie_id)),
            TableMovies.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    if existing_movie_monitored is None:
        return True
    else:
        return bool_map[existing_movie_monitored[0]]


# Insert new movies in DB
def add_movie(added_movie):
    try:
        added_movie["created_at_timestamp"] = datetime.now()
        database.execute(insert(TableMovies).values(added_movie))
    except IntegrityError as e:
        logging.error(
            f"BAZARR cannot insert movie {added_movie['path']} because of {e}"  # noqa: G004
        )
    else:
        store_subtitles_movie(
            added_movie["path"],
            path_mappings.path_replace_instance(
                added_movie["path"], added_movie.get("arr_instance_id"), "movie"
            ),
            arr_instance_id=added_movie.get("arr_instance_id"),
        )
        event_stream(
            type="movie", action="update", payload=int(added_movie["radarrId"])
        )


def update_movies(
    job_id=None, wait_for_completion=False, arr_instance_id=None, arr_client=None
):
    # arr_instance_id/arr_client thread an instance identity through the sync;
    # both None = today's exact default-instance path (byte-identical).
    if not job_id:
        jobs_queue.add_job_from_function(
            "Syncing movies with Radarr",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return

    check_radarr_rootfolder(arr_instance_id=arr_instance_id, arr_client=arr_client)
    logging.debug("BAZARR Starting movie sync from Radarr.")
    apikey_radarr = settings.radarr.apikey

    # The scalar apikey gate only blocks the legacy default path; an
    # instance-scoped sync carries its own credentials in arr_client.
    if arr_client is None and apikey_radarr is None:
        pass
    else:
        audio_profiles = get_profile_list(arr_client=arr_client)
        tagsDict = get_tags(arr_client=arr_client)
        language_profiles = get_language_profiles()

        # Resolve the owning instance once: the explicit instance when scoped,
        # else the enabled default. stamp_owner leaves it unset pre-backfill.
        instance_id = (
            arr_instance_id
            if arr_instance_id is not None
            else default_instance_id(database, "radarr")
        )

        # Default languages profile for movies this pass INSERTS: the owning
        # instance's override when it has one, otherwise the global default
        # exactly as before, so an instance without an override is unaffected.
        movie_default_profile = resolve_default_profile(
            instance_id,
            settings.general.movie_default_enabled,
            settings.general.movie_default_profile,
            session=database,
        )

        # Prevent trying to insert a movie with a non-existing languages profileId
        if (
            movie_default_profile
            and not database.execute(
                select(TableLanguagesProfiles).where(
                    TableLanguagesProfiles.profileId == movie_default_profile
                )
            ).first()
        ):
            movie_default_profile = None

        # Get movies data from radarr
        movies = get_movies_from_radarr_api(
            apikey_radarr=apikey_radarr, arr_client=arr_client
        )
        if not isinstance(movies, list):
            return
        else:
            movies_count = len(movies)
            jobs_queue.update_job_progress(job_id=job_id, progress_max=movies_count)
            # Get current movies in DB in ONE narrow-column SELECT keyed
            # by radarrId. Pre-refactor this issued two queries: a small
            # one for the id list, then a `select(TableMovies)` that
            # pulled the FULL row (including the heavy ffprobe_cache
            # LargeBinary blob plus subtitles/failedAttempts/overview/
            # fanart) into memory, materialized every row via
            # `_asdict()['TableMovies'].__dict__`, and then ran an
            # O(N**2) subset scan (`any(parsed.items() <= x for x in
            # list)`) for every Radarr movie against every cached row.
            # Combine into one query that fetches just the parser-output
            # columns and key by radarrId for O(1) lookup. profileId is
            # included because movieParser conditionally emits it for
            # tag-driven matches and the subset check would always fail
            # without it on the DB side.
            # Lockstep invariant: the dict-comprehension keys below and
            # the SELECT column tuple after them must enumerate the same
            # 22 columns. If movieParser starts emitting a new key for
            # action='update', add it to BOTH lists. A mismatch silently
            # corrupts the equality check or raises AttributeError.
            current_movies_in_db_dict = {
                row.radarrId: {
                    "radarrId": row.radarrId,
                    "title": row.title,
                    "path": row.path,
                    "tmdbId": row.tmdbId,
                    "poster": row.poster,
                    "fanart": row.fanart,
                    "audio_language": row.audio_language,
                    "sceneName": row.sceneName,
                    "monitored": row.monitored,
                    "year": row.year,
                    "sortTitle": row.sortTitle,
                    "alternativeTitles": row.alternativeTitles,
                    "format": row.format,
                    "resolution": row.resolution,
                    "video_codec": row.video_codec,
                    "audio_codec": row.audio_codec,
                    "overview": row.overview,
                    "imdbId": row.imdbId,
                    "movie_file_id": row.movie_file_id,
                    "tags": row.tags,
                    "file_size": row.file_size,
                    "profileId": row.profileId,
                }
                for row in database.execute(
                    scoped(
                        select(
                            TableMovies.radarrId,
                            TableMovies.title,
                            TableMovies.path,
                            TableMovies.tmdbId,
                            TableMovies.poster,
                            TableMovies.fanart,
                            TableMovies.audio_language,
                            TableMovies.sceneName,
                            TableMovies.monitored,
                            TableMovies.year,
                            TableMovies.sortTitle,
                            TableMovies.alternativeTitles,
                            TableMovies.format,
                            TableMovies.resolution,
                            TableMovies.video_codec,
                            TableMovies.audio_codec,
                            TableMovies.overview,
                            TableMovies.imdbId,
                            TableMovies.movie_file_id,
                            TableMovies.tags,
                            TableMovies.file_size,
                            TableMovies.profileId,
                        ),
                        TableMovies.arr_instance_id,
                        arr_instance_id,
                    )
                ).all()
            }
            current_movies_id_db = list(current_movies_in_db_dict.keys())
            initial_empty_radarr = len(current_movies_id_db) == 0
            imported_movies_for_plugins = []

            current_movies_radarr = [
                movie["id"]
                for movie in movies
                if movie["hasFile"]
                and "movieFile" in movie
                and (
                    movie["movieFile"]["size"] > MINIMUM_VIDEO_SIZE
                    or get_movie_file_size_from_db(movie["movieFile"]["path"])
                    > MINIMUM_VIDEO_SIZE
                    or (
                        settings.general.enable_strm_support
                        and movie["movieFile"]["path"].lower().endswith(".strm")
                    )
                )
            ]

            # Remove movies from DB that either no longer exist in Radarr or exist and Radarr says do not have a movie file
            movies_to_delete = list(
                set(current_movies_id_db) - set(current_movies_radarr)
            )
            movies_deleted = []
            if len(movies_to_delete):
                forget_media_by_upstream("movie", movies_to_delete, arr_instance_id)
                try:
                    database.execute(
                        scoped(
                            delete(TableMovies).where(
                                TableMovies.radarrId.in_(movies_to_delete)
                            ),
                            TableMovies.arr_instance_id,
                            arr_instance_id,
                        )
                    )
                except IntegrityError as e:
                    logging.error(f"BAZARR cannot delete movies because of {e}")  # noqa: G004
                else:
                    for removed_movie in movies_to_delete:
                        movies_deleted.append(removed_movie)
                        event_stream(
                            type="movie", action="delete", payload=removed_movie
                        )

            # Add new movies and update movies that Radarr says have media files
            # Any new movies added to Radarr that don't have media files yet will not be added to DB
            sync_monitored = settings.radarr.sync_only_monitored_movies
            if sync_monitored:
                skipped_count = 0
            files_missing = 0
            movies_added = []
            movies_updated = []
            for i, movie in enumerate(movies, start=1):
                jobs_queue.update_job_progress(
                    job_id=job_id, progress_value=i, progress_message=movie["title"]
                )
                # Only movies that Radarr says have files downloaded will be kept up to date in the DB
                if movie["hasFile"] is True:
                    if "movieFile" in movie:
                        if sync_monitored:
                            if (
                                get_movie_monitored_status(movie["id"], arr_instance_id)
                                != movie["monitored"]
                            ):
                                # monitored status is not the same as our DB
                                trace(
                                    f"{i}: (Monitor Status Mismatch) {movie['title']}"
                                )
                            elif not movie["monitored"]:
                                trace(f"{i}: (Skipped Unmonitored) {movie['title']}")
                                skipped_count += 1
                                continue

                        if (
                            movie["movieFile"]["size"] > MINIMUM_VIDEO_SIZE
                            or get_movie_file_size_from_db(movie["movieFile"]["path"])
                            > MINIMUM_VIDEO_SIZE
                            or (
                                settings.general.enable_strm_support
                                and movie["movieFile"]["path"].lower().endswith(".strm")
                            )
                        ):
                            # Add/update movies from Radarr that have a movie file to current movies list
                            trace(f"{i}: (Processing) {movie['title']}")
                            if movie["id"] in current_movies_in_db_dict:
                                parsed_movie = movieParser(
                                    movie,
                                    action="update",
                                    tags_dict=tagsDict,
                                    language_profiles=language_profiles,
                                    movie_default_profile=movie_default_profile,
                                    audio_profiles=audio_profiles,
                                    arr_instance_id=instance_id,
                                )
                                cached_db_row = current_movies_in_db_dict[movie["id"]]
                                if not (parsed_movie.items() <= cached_db_row.items()):
                                    # Stamp AFTER the subset-diff so the added
                                    # key never forces a spurious update.
                                    stamp_owner(parsed_movie, instance_id)
                                    update_movie(parsed_movie, arr_instance_id)
                                    movies_updated.append(parsed_movie["title"])
                                    if cached_db_row.get(
                                        "movie_file_id"
                                    ) != parsed_movie.get(
                                        "movie_file_id"
                                    ) or cached_db_row.get("path") != parsed_movie.get(
                                        "path"
                                    ):
                                        imported_movies_for_plugins.append(parsed_movie)
                            else:
                                parsed_movie = movieParser(
                                    movie,
                                    action="insert",
                                    tags_dict=tagsDict,
                                    language_profiles=language_profiles,
                                    movie_default_profile=movie_default_profile,
                                    audio_profiles=audio_profiles,
                                    arr_instance_id=instance_id,
                                )
                                stamp_owner(parsed_movie, instance_id)
                                add_movie(parsed_movie)
                                movies_added.append(parsed_movie["title"])
                                imported_movies_for_plugins.append(parsed_movie)
                else:
                    trace(f"{i}: (Skipped File Missing) {movie['title']}")
                    files_missing += 1

            trace(f"Skipped {files_missing} file missing movies out of {movies_count}")
            if sync_monitored:
                trace(
                    f"Skipped {skipped_count} unmonitored movies out of {movies_count}"
                )
                trace(
                    f"Processed {movies_count - files_missing - skipped_count} movies out of {movies_count} "
                    f"with {len(movies_added)} added, {len(movies_updated)} updated and "
                    f"{len(movies_deleted)} deleted"
                )
            else:
                trace(
                    f"Processed {movies_count - files_missing} movies out of {movies_count} with {len(movies_added)} added and "
                    f"{len(movies_updated)} updated"
                )

            logging.debug("BAZARR All movies synced from Radarr into database.")
            if imported_movies_for_plugins and not initial_empty_radarr:
                from provider_hub.hooks.events import emit_plugin_event

                for imp_mv in imported_movies_for_plugins:
                    emit_plugin_event(
                        "media_imported",
                        {
                            "media_type": "movie",
                            "id": imp_mv["radarrId"],
                            "arr_instance_id": instance_id,
                            "video_path": path_mappings.path_replace_instance(
                                imp_mv["path"], arr_instance_id, "movie"
                            ),
                        },
                    )
    jobs_queue.update_job_name(job_id=job_id, new_job_name="Synced movies with Radarr")


def update_movies_for_instance(arr_instance_id, job_id=None, wait_for_completion=False):
    """Bulk-sync one Radarr instance (scheduler fan-out entry).

    Mirrors update_movies's enqueue-then-run so only the int arr_instance_id
    travels the job queue; the per-instance ArrClient is built on the real run.
    A missing/disabled instance is skipped.
    """
    if not job_id:
        jobs_queue.add_job_from_function(
            f"Syncing movies with Radarr (instance {arr_instance_id})",
            is_progress=True,
            wait_for_completion=wait_for_completion,
        )
        return
    arr_client = client_for_instance(database, arr_instance_id)
    if arr_client is None:
        logging.warning(
            "BAZARR skipping Radarr sync for unknown/disabled instance %s",
            arr_instance_id,
        )
        return
    update_movies(job_id=job_id, arr_instance_id=arr_instance_id, arr_client=arr_client)


def sync_one_movie(movie_id, arr_instance_id=None, job_id=None):
    """Sync one movie with Radarr from its detail page, as a queued job.

    The request used to fetch the movie itself, which held the page's request
    for as long as Radarr took to answer. Pressing it again while it runs
    follows the job that is running.
    """
    if not job_id:
        return jobs_queue.add_job_from_function(
            "Syncing movie with Radarr", is_progress=False, return_existing=True
        )

    from app.job_errors import ArrSyncFailed, ArrSyncSkipped, reason_of
    from app.jobs_queue import JobFailed

    movie = database.execute(
        scoped(
            select(TableMovies.title).where(TableMovies.radarrId == movie_id),
            TableMovies.arr_instance_id,
            arr_instance_id,
        )
    ).first()
    title = movie.title if movie else f"movie {movie_id}"
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Syncing {title} with Radarr"
    )
    try:
        # The search for subtitles the sync would trigger is left to the
        # scheduled search, as it always was for this button.
        if arr_instance_id is not None:
            update_one_movie_for_instance(
                arr_instance_id,
                movie_id,
                "updated",
                defer_search=True,
                raise_on_failure=True,
            )
        else:
            update_one_movie(movie_id, "updated", True, raise_on_failure=True)
    except ArrSyncSkipped as skipped:
        # Left alone on purpose, so the job ends as a skip and not as a sync that happened.
        jobs_queue.update_job_name(
            job_id=job_id,
            new_job_name=f"Skipped syncing {title} with Radarr: {skipped.reason}",
        )
        return
    except Exception as error:
        logging.warning(
            "BAZARR syncing movie %s with Radarr failed: reason=%s",
            movie_id,
            reason_of(error),
        )
        raise JobFailed(
            f"Syncing {title} with Radarr failed: {reason_of(error)}",
            reason=error.reason if isinstance(error, ArrSyncFailed) else "failed",
        ) from error
    jobs_queue.update_job_name(
        job_id=job_id, new_job_name=f"Synced {title} with Radarr"
    )


def update_one_movie_for_instance(
    arr_instance_id, movie_id, action, raise_on_failure=False, **kwargs
):
    """Single-movie sync scoped to one instance (webhook/signalr entry)."""
    arr_client = client_for_instance(database, arr_instance_id)
    if arr_client is None:
        if raise_on_failure:
            from app.job_errors import ArrSyncFailed

            raise ArrSyncFailed(
                f"Radarr instance {arr_instance_id} is not configured",
                "arr_instance_unknown",
            )
        logging.warning(
            "BAZARR skipping Radarr movie %s for unknown instance %s",
            movie_id,
            arr_instance_id,
        )
        return
    update_one_movie(
        movie_id,
        action,
        arr_instance_id=arr_instance_id,
        arr_client=arr_client,
        raise_on_failure=raise_on_failure,
        **kwargs,
    )


def update_one_movie(
    movie_id,
    action,
    defer_search=False,
    is_signalr=False,
    arr_instance_id=None,
    arr_client=None,
    raise_on_failure=False,
):
    """Update or delete one movie in the DB.

    ``raise_on_failure`` makes a movie Radarr cannot return raise
    ``ArrSyncFailed`` instead of being logged and skipped, for the detail
    page's job, which has to tell the user the sync did not happen.
    """
    logging.debug("BAZARR syncing this specific movie from Radarr: %s", movie_id)

    if arr_instance_id is None and skip_unscoped_sync(
        database, "radarr", settings.general.use_radarr, f"movie {movie_id}"
    ):
        if raise_on_failure:
            from app.job_errors import ArrSyncSkipped

            raise ArrSyncSkipped("no enabled Radarr instance owns it")
        return

    # Check if there's a row in the database for this movie ID
    existing_movie = database.execute(
        scoped(
            select(TableMovies.path).where(TableMovies.radarrId == movie_id),
            TableMovies.arr_instance_id,
            arr_instance_id,
        )
    ).first()

    # Remove movie from DB
    if action == "deleted":
        if existing_movie:
            forget_media_by_upstream("movie", [movie_id], arr_instance_id)
            try:
                database.execute(
                    scoped(
                        delete(TableMovies).where(TableMovies.radarrId == movie_id),
                        TableMovies.arr_instance_id,
                        arr_instance_id,
                    )
                )
            except IntegrityError as e:
                logging.error(
                    f"BAZARR cannot delete movie {path_mappings.path_replace_movie(existing_movie.path)} "  # noqa: G004
                    f"because of {e}"
                )
            else:
                event_stream(type="movie", action="delete", payload=int(movie_id))
                logging.debug(
                    "BAZARR deleted this movie from the database: %s",
                    path_mappings.path_replace_movie(existing_movie.path),
                )
        return

    audio_profiles = get_profile_list(arr_client=arr_client)
    tagsDict = get_tags(arr_client=arr_client)
    language_profiles = get_language_profiles()

    # Resolve the owning instance: explicit when scoped, else the default.
    instance_id = (
        arr_instance_id
        if arr_instance_id is not None
        else default_instance_id(database, "radarr")
    )

    # Same per-instance default resolution as the bulk sync above; see there.
    movie_default_profile = resolve_default_profile(
        instance_id,
        settings.general.movie_default_enabled,
        settings.general.movie_default_profile,
        session=database,
    )

    try:
        # Get movie data from radarr api
        movie = None
        movie_data = get_movies_from_radarr_api(
            apikey_radarr=settings.radarr.apikey,
            radarr_id=movie_id,
            arr_client=arr_client,
        )
        if not movie_data:
            # The fetch helper has already logged why when Radarr did not answer.
            if raise_on_failure:
                from app.job_errors import ArrSyncFailed

                raise ArrSyncFailed(
                    f"Radarr did not return movie {movie_id}", "radarr_unreachable"
                )
            return
        else:
            if action == "updated" and existing_movie:
                movie = movieParser(
                    movie_data,
                    action="update",
                    tags_dict=tagsDict,
                    language_profiles=language_profiles,
                    movie_default_profile=movie_default_profile,
                    audio_profiles=audio_profiles,
                    arr_instance_id=instance_id,
                )
            elif action == "updated" and not existing_movie:
                movie = movieParser(
                    movie_data,
                    action="insert",
                    tags_dict=tagsDict,
                    language_profiles=language_profiles,
                    movie_default_profile=movie_default_profile,
                    audio_profiles=audio_profiles,
                    arr_instance_id=instance_id,
                )
    except Exception as error:
        if raise_on_failure:
            from app.job_errors import ArrSyncFailed, reason_of

            if isinstance(error, ArrSyncFailed):
                raise
            raise ArrSyncFailed(
                f"Radarr could not return movie {movie_id}: {reason_of(error)}",
                "radarr_unreachable",
            ) from error
        logging.exception(
            "BAZARR cannot get movie returned by SignalR feed from Radarr API."
        )
        return

    # Drop useless events
    if not movie and not existing_movie:
        return

    # Remove movie from DB
    if not movie and existing_movie:
        forget_media_by_upstream("movie", [movie_id], arr_instance_id)
        try:
            database.execute(
                scoped(
                    delete(TableMovies).where(TableMovies.radarrId == movie_id),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            )
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot delete movie {path_mappings.path_replace_movie(existing_movie.path)} because "  # noqa: G004
                f"of {e}"
            )
        else:
            event_stream(type="movie", action="delete", payload=int(movie_id))
            logging.debug(
                "BAZARR deleted this movie from the database:%s",
                path_mappings.path_replace_movie(existing_movie.path),
            )
        return

    # Update existing movie in DB
    elif movie and existing_movie:
        _movie_file_changed = getattr(
            existing_movie, "movie_file_id", None
        ) != movie.get("movie_file_id") or getattr(
            existing_movie, "path", None
        ) != movie.get("path")
        try:
            movie["updated_at_timestamp"] = datetime.now()
            stamp_owner(movie, instance_id)
            database.execute(
                scoped(
                    update(TableMovies)
                    .values(movie)
                    .where(TableMovies.radarrId == movie["radarrId"]),
                    TableMovies.arr_instance_id,
                    arr_instance_id,
                )
            )
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot update movie {path_mappings.path_replace_movie(movie['path'])} because "  # noqa: G004
                f"of {e}"
            )
        else:
            store_subtitles_movie(
                movie["path"],
                path_mappings.path_replace_instance(
                    movie["path"], arr_instance_id, "movie"
                ),
                arr_instance_id=arr_instance_id,
            )
            event_stream(type="movie", action="update", payload=int(movie_id))
            logging.debug(
                "BAZARR updated this movie into the database:%s",
                path_mappings.path_replace_movie(movie["path"]),
            )
            if _movie_file_changed:
                from provider_hub.hooks.events import emit_plugin_event

                emit_plugin_event(
                    "media_imported",
                    {
                        "media_type": "movie",
                        "id": movie["radarrId"],
                        "arr_instance_id": instance_id,
                        "video_path": path_mappings.path_replace_instance(
                            movie["path"], arr_instance_id, "movie"
                        ),
                    },
                )

    # Insert new movie in DB
    elif movie and not existing_movie:
        try:
            movie["created_at_timestamp"] = datetime.now()
            stamp_owner(movie, instance_id)
            database.execute(insert(TableMovies).values(movie))
        except IntegrityError as e:
            logging.error(
                f"BAZARR cannot insert movie {path_mappings.path_replace_movie(movie['path'])} because "  # noqa: G004
                f"of {e}"
            )
        else:
            store_subtitles_movie(
                movie["path"],
                path_mappings.path_replace_instance(
                    movie["path"], arr_instance_id, "movie"
                ),
                arr_instance_id=arr_instance_id,
            )
            event_stream(type="movie", action="update", payload=int(movie_id))
            logging.debug(
                "BAZARR inserted this movie into the database:%s",
                path_mappings.path_replace_movie(movie["path"]),
            )
            from provider_hub.hooks.events import emit_plugin_event

            emit_plugin_event(
                "media_imported",
                {
                    "media_type": "movie",
                    "id": movie["radarrId"],
                    "arr_instance_id": instance_id,
                    "video_path": path_mappings.path_replace_instance(
                        movie["path"], arr_instance_id, "movie"
                    ),
                },
            )

    # Downloading missing subtitles
    if defer_search:
        logging.debug(
            "BAZARR searching for missing subtitles is deferred until scheduled task execution for this movie: "
            "%s",
            path_mappings.path_replace_movie(movie["path"]),
        )
    else:
        if os.path.exists(path_mappings.path_replace_movie(movie["path"])):
            logging.debug(
                "BAZARR downloading missing subtitles for this movie: %s (%s)",
                movie["title"],
                movie["year"],
            )
            if _is_there_missing_subtitles(radarr_id=movie_id):
                jobs_queue.feed_jobs_pending_queue(
                    job_name=f"Downloading missing subtitles for {movie['title']} "
                    f"({movie['year']})",
                    module="subtitles.mass_download.movies",
                    func="movies_download_subtitles",
                    args=[],
                    kwargs={"no": movie_id, "arr_instance_id": instance_id},
                    is_signalr=is_signalr,
                )
            else:
                if (
                    is_signalr
                    and settings.general.notify_if_nothing_is_missing_for_signalr_event
                ):
                    send_notifications_movie(
                        movie_id,
                        "There are no missing subtitles in this movie.",
                        arr_instance_id=arr_instance_id,
                    )
                logging.debug(
                    "BAZARR no missing subtitles for this movie: %s (%s)",
                    movie["title"],
                    movie["year"],
                )
        else:
            logging.debug(
                "BAZARR cannot find this file yet (Radarr may be slow to import movie between disks?). "
                "Searching for missing subtitles is deferred until scheduled task execution for this movie: "
                "%s (%s)",
                movie["title"],
                movie["year"],
            )


def _is_there_missing_subtitles(radarr_id: int) -> bool:
    """
    Determines if there are any missing subtitles for a specified movie in the database.

    This function checks a movie identified by its radarr_id within the database to
    see if there are subtitles flagged as missing. It also considers the search activity
    status for the missing subtitles to determine whether there are active missing episodes.

    :param radarr_id: The ID of the movie in the Radarr system.
    :type radarr_id: int

    :return: A boolean indicating whether there are any active missing subtitles
             for the specified movie.
    :rtype: bool
    """
    movies_conditions = [
        (TableMovies.missing_subtitles.is_not(None)),
        (TableMovies.missing_subtitles != "[]"),
        (TableMovies.radarrId == radarr_id),
    ]
    if not radarr_id:
        return False
    movies_conditions += get_exclusion_clause("movie")
    missing_movies = database.execute(
        select(TableMovies.missing_subtitles, TableMovies.failedAttempts)
        .select_from(TableMovies)
        .where(reduce(operator.and_, movies_conditions))
    ).all()
    for missing_movie in missing_movies:
        for language in missing_movie.missing_subtitles:
            if is_search_active(
                desired_language=language, attempt_string=missing_movie.failedAttempts
            ):
                return True
    return False
