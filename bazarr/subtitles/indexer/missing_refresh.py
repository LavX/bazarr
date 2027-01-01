# coding=utf-8
"""Recalculating missing subtitles after a save, as a queued job.

Saving language profiles, the toggles that change what counts as missing, and
the mass profile edit all recomputed missing subtitles inside the save
request: the whole library for the first two, every edited item for the last.
On a large library that held the request for minutes, and a proxy that gave up
first showed "Save failed" for a save that had in fact gone through. The save
now finishes on its own and this job does the recalculation after it.
"""

import logging
import uuid
from functools import partial

from app.config import settings
from app.event_handler import event_stream
from app.jobs_queue import jobs_queue

JOB_LABEL = "Recalculating missing subtitles"
JOB_MODULE = "subtitles.indexer.missing_refresh"
JOB_FUNC = "recalculate_missing_subtitles"
EMBEDDED_REINDEX_LABEL = "Refreshing embedded subtitles for updated profiles"
EMBEDDED_REINDEX_FUNC = "reindex_embedded_subtitles_for_profiles"


def _normalise(items):
    if items is None:
        return None
    return [
        [int(upstream_id), None if owner is None else int(owner)]
        for upstream_id, owner in items
    ]


def _job_label(series, movies):
    if series is None and movies is None:
        return JOB_LABEL
    parts = []
    if series:
        parts.append(f"{len(series)} series")
    if movies:
        parts.append(f"{len(movies)} {'movie' if len(movies) == 1 else 'movies'}")
    return f"{JOB_LABEL} for {' and '.join(parts)}" if parts else JOB_LABEL


def _pending_job_for(series, movies, source_scope):
    """A queued, not yet started, recalculation that covers this scope.

    Only a pending one absorbs a new request: it has not read anything yet, so
    it will see what this save wrote. A running one may already have passed
    the items this save changed, so a second save while it runs queues one
    more pass rather than being folded into it.
    """
    for job in list(jobs_queue.jobs_pending_queue):
        if job.module != JOB_MODULE or job.func != JOB_FUNC or job.status != "pending":
            continue
        if job.kwargs.get("series") == series and job.kwargs.get("movies") == movies:
            pending_scope = job.kwargs.get("source_scope")
            if pending_scope == source_scope or (
                source_scope is not None and pending_scope in (None, {})
            ):
                return job.job_id
    return None


def queue_missing_subtitles_recalculation(
    series=None, movies=None, *, source_scope=None
):
    """Queue the recalculation and return its job id without waiting for it.

    With neither argument the whole library is recalculated. Otherwise
    ``series`` and ``movies`` are lists of ``(upstream id, owning instance)``
    pairs. ``source_scope`` limits the pass to source items, optionally by item, group or library.

    Never raises: the save that called this has already been written, and
    failing its response now would report a save that did happen as one that
    did not. The scheduled indexer picks up anything missed. A failure is
    logged and returns None, as a scope with no items does; a job that was
    queued, or a pending one it joins, returns its id.
    """
    try:
        series = _normalise(series)
        movies = _normalise(movies)
        if series is not None and movies is not None and not series and not movies:
            return None
        existing = _pending_job_for(series, movies, source_scope)
        if existing:
            return existing
        kwargs = {"series": series, "movies": movies, "request": uuid.uuid4().hex}
        label = _job_label(series, movies)
        if source_scope is not None:
            kwargs["source_scope"] = source_scope
            label = f"{JOB_LABEL} for source items"
        return (
            jobs_queue.feed_jobs_pending_queue(
                job_name=label,
                module=JOB_MODULE,
                func=JOB_FUNC,
                # The request token keeps the queue's own duplicate check, which also
                # matches running jobs, from dropping a pass that is still needed.
                kwargs=kwargs,
                is_progress=True,
            )
            or None
        )
    except Exception:
        logging.exception("BAZARR could not queue the missing subtitles recalculation")
        return None


def _source_steps(source_scope=None):
    from media_sources import repository

    if not repository.has_sources():
        return []
    from media_sources.indexer import (
        recalculate_missing_subtitles as recalculate_sources,
    )

    return [("source items", partial(recalculate_sources, **(source_scope or {})))]


def _library_steps():
    steps = []
    if settings.general.use_sonarr:
        from subtitles.indexer.series import list_missing_subtitles

        steps.append(("series", list_missing_subtitles))
    if settings.general.use_radarr:
        from subtitles.indexer.movies import list_missing_subtitles_movies

        steps.append(("movies", list_missing_subtitles_movies))
    # Gated like its two siblings above. Ungated, saving any setting on
    # an install with Sportarr switched off still walked every sports
    # event row, one transaction and one locking select each.
    if settings.general.use_sportarr:
        from subtitles.indexer.sports import list_missing_subtitles_sports

        steps.append(("sports events", list_missing_subtitles_sports))
    return steps + _source_steps()


def recalculate_missing_subtitles(
    series=None, movies=None, request=None, job_id=None, *, source_scope=None
):
    from app.job_errors import reason_of
    from app.jobs_queue import JobCancelled, JobFailed

    # Raises JobCancelled once Stop was pressed. It is called between the items
    # a pass walks, so Stop ends the recalculation there instead of after it.
    def cancel():
        jobs_queue.update_job_progress(job_id=job_id)

    if series is None and movies is None:
        steps = (
            _library_steps() if source_scope is None else _source_steps(source_scope)
        )
        jobs_queue.update_job_progress(
            job_id=job_id, progress_value=0, progress_max=max(len(steps), 1)
        )
        failures = []
        for index, (name, recalculate) in enumerate(steps):
            jobs_queue.update_job_progress(
                job_id=job_id,
                progress_value=index,
                progress_message=f"Recalculating {name}",
            )
            try:
                recalculate(cancel=cancel)
            except JobCancelled:
                raise
            except Exception as error:
                # The other kinds are still recalculated: one failing library
                # does not leave the others out of date.
                logging.warning(
                    "BAZARR recalculating missing subtitles for %s failed: reason=%s",
                    name,
                    reason_of(error),
                )
                failures.append(f"{name} ({reason_of(error)})")
        if failures:
            raise JobFailed(
                f"Recalculating missing subtitles failed for {', '.join(failures)}"
            )
        jobs_queue.update_job_progress(
            job_id=job_id, progress_value="max", progress_message="Done"
        )
        return

    from app.database import TableEpisodes, database, select
    from arr_instances.resolution import scoped
    from subtitles.indexer.movies import list_missing_subtitles_movies
    from subtitles.indexer.series import list_missing_subtitles

    series = series or []
    movies = movies or []
    total = len(series) + len(movies)
    jobs_queue.update_job_progress(
        job_id=job_id, progress_value=0, progress_max=max(total, 1)
    )
    done = 0
    failures = []
    for series_id, owner in series:
        try:
            list_missing_subtitles(no=series_id, arr_instance_id=owner, cancel=cancel)
        except JobCancelled:
            raise
        except Exception as error:
            # The rest of the batch is still recalculated, and the job fails
            # at the end naming what could not be.
            logging.warning(
                "BAZARR recalculating missing subtitles for series %s failed: reason=%s",
                series_id,
                reason_of(error),
            )
            failures.append(f"series {series_id} ({reason_of(error)})")
        else:
            event_stream(type="series", payload=series_id)
            episodes = database.execute(
                scoped(
                    select(TableEpisodes.sonarrEpisodeId).where(
                        TableEpisodes.sonarrSeriesId == series_id
                    ),
                    TableEpisodes.arr_instance_id,
                    owner,
                )
            ).all()
            for episode in episodes:
                event_stream(type="episode-wanted", payload=episode.sonarrEpisodeId)
        done += 1
        jobs_queue.update_job_progress(job_id=job_id, progress_value=done)
    for radarr_id, owner in movies:
        try:
            list_missing_subtitles_movies(
                no=radarr_id, arr_instance_id=owner, cancel=cancel
            )
        except JobCancelled:
            raise
        except Exception as error:
            logging.warning(
                "BAZARR recalculating missing subtitles for movie %s failed: reason=%s",
                radarr_id,
                reason_of(error),
            )
            failures.append(f"movie {radarr_id} ({reason_of(error)})")
        else:
            event_stream(type="movie", payload=radarr_id)
            event_stream(type="movie-wanted", payload=radarr_id)
        done += 1
        jobs_queue.update_job_progress(job_id=job_id, progress_value=done)
    event_stream(type="badges")
    if failures:
        raise JobFailed(
            f"Recalculating missing subtitles failed for {', '.join(failures)}"
        )


def queue_embedded_reindex_for_profiles(profile_ids):
    """Queue an embedded-subtitle reindex for Sonarr/Radarr media on *profile_ids*.

    Used when a profile's ``ignore_signs_only_tracks`` preference changes so cached
    embedded track listings are refreshed from ffprobe cache without waiting for
    a full disk scan. Never raises.
    """
    try:
        normalized = sorted({int(pid) for pid in (profile_ids or [])})
        if not normalized or not settings.general.use_embedded_subs:
            return None
        for job in list(jobs_queue.jobs_pending_queue):
            if (
                job.module == JOB_MODULE
                and job.func == EMBEDDED_REINDEX_FUNC
                and job.status == "pending"
                and set(normalized).issubset(set(job.kwargs.get("profile_ids") or ()))
            ):
                return job.job_id
        return (
            jobs_queue.feed_jobs_pending_queue(
                job_name=EMBEDDED_REINDEX_LABEL,
                module=JOB_MODULE,
                func=EMBEDDED_REINDEX_FUNC,
                kwargs={"profile_ids": normalized, "request": uuid.uuid4().hex},
                is_progress=True,
            )
            or None
        )
    except Exception:
        logging.exception(
            "BAZARR could not queue embedded subtitles reindex for updated profiles"
        )
        return None


def reindex_embedded_subtitles_for_profiles(profile_ids, request=None, job_id=None):
    """Re-index cached embedded tracks for episodes and movies using *profile_ids*."""
    from app.database import TableEpisodes, TableMovies, TableShows, database, select
    from app.job_errors import reason_of
    from app.jobs_queue import JobCancelled, JobFailed
    from subtitles.indexer.movies import store_subtitles_movie
    from subtitles.indexer.series import store_subtitles
    from subtitles.tools.subsync_engines import SyncOutputOwnerIndex
    from utilities.path_mappings import path_mappings

    normalized = sorted({int(pid) for pid in (profile_ids or [])})
    if not normalized or not settings.general.use_embedded_subs:
        return

    episodes = []
    if settings.general.use_sonarr:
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
            .where(TableShows.profileId.in_(normalized))
        ).all()

    movies = []
    if settings.general.use_radarr:
        movies = database.execute(
            select(
                TableMovies.path,
                TableMovies.title,
                TableMovies.arr_instance_id,
            ).where(TableMovies.profileId.in_(normalized))
        ).all()

    total = len(episodes) + len(movies)

    def _update_progress(**kw):
        if job_id is not None:
            jobs_queue.update_job_progress(job_id=job_id, **kw)

    _update_progress(progress_value=0, progress_max=max(total, 1))
    if total == 0:
        _update_progress(progress_value="max", progress_message="Done")
        return

    ownership_index = SyncOutputOwnerIndex()
    done = 0
    failures = []
    for episode in episodes:
        _update_progress(
            progress_value=done,
            progress_message=f"{episode.title} - S{episode.season:02d}E{episode.episode:02d}",
        )
        try:
            store_subtitles(
                episode.path,
                path_mappings.path_replace_instance(
                    episode.path, episode.arr_instance_id, "series"
                ),
                use_cache=True,
                arr_instance_id=episode.arr_instance_id,
                ownership_index=ownership_index,
            )
        except JobCancelled:
            raise
        except Exception as error:
            logging.warning(
                "BAZARR reindexing embedded subtitles for episode %s failed: reason=%s",
                episode.path,
                reason_of(error),
            )
            failures.append(f"episode {episode.path} ({reason_of(error)})")
        done += 1
        _update_progress(progress_value=done)

    for movie in movies:
        _update_progress(
            progress_value=done,
            progress_message=movie.title,
        )
        try:
            store_subtitles_movie(
                movie.path,
                path_mappings.path_replace_instance(
                    movie.path, movie.arr_instance_id, "movie"
                ),
                use_cache=True,
                arr_instance_id=movie.arr_instance_id,
                ownership_index=ownership_index,
            )
        except JobCancelled:
            raise
        except Exception as error:
            logging.warning(
                "BAZARR reindexing embedded subtitles for movie %s failed: reason=%s",
                movie.path,
                reason_of(error),
            )
            failures.append(f"movie {movie.path} ({reason_of(error)})")
        done += 1
        _update_progress(progress_value=done)

    event_stream(type="badges")
    if failures:
        raise JobFailed(
            f"Refreshing embedded subtitles failed for {', '.join(failures)}"
        )
    _update_progress(progress_value="max", progress_message="Done")
