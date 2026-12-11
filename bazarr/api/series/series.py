# coding=utf-8

import operator

from flask import request
from flask_restx import Resource, Namespace, inputs, reqparse, fields, marshal
from functools import reduce
from sqlalchemy import case

from app.database import (
    get_exclusion_clause,
    TableEpisodes,
    TableShows,
    TableHistory,
    database,
    select,
    update,
    func,
)
from arr_instances.resolution import scoped
from sonarr.sync.series import sync_one_series
from subtitles.indexer.missing_refresh import queue_missing_subtitles_recalculation
from subtitles.indexer.series import series_scan_disk
from subtitles.mass_download import series_download_subtitles
from app.jobs_queue import jobs_queue
from subtitles.wanted import (
    wanted_search_missing_subtitles_series,
    wanted_scan_subtitles_series,
)
from app.event_handler import event_stream
from api.queued_job import queued_job_model, queued_job_response
from api.swaggerui import (
    subtitles_model,
    subtitles_language_model,
    audio_language_model,
    job_queued_model,
)

from api.utils import authenticate, None_Keys, lowest_subtitle_scores, chunked
from subtitles.whisper import parse_whisper_fallback_value, resolve_whisper_fallback
from media_sources import repository
from media_sources.library_rows import (
    library_page,
    library_row,
    library_row_fields,
    show_rows,
)
from media_sources.union import SourceKeyFilter, add_source_arguments, includes_sources

api_ns_series = Namespace(
    "Series",
    description="List series metadata, update series languages profile or run actions "
    "for specific series.",
)


@api_ns_series.route("series")
class Series(Resource):
    get_request_parser = reqparse.RequestParser()
    get_request_parser.add_argument(
        "start", type=int, required=False, default=0, help="Paging start integer"
    )
    get_request_parser.add_argument(
        "length", type=int, required=False, default=-1, help="Paging length integer"
    )
    get_request_parser.add_argument(
        "seriesid[]",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Upstream Sonarr series IDs (legacy; not unique across instances)",
    )
    get_request_parser.add_argument(
        "id[]",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Canonical local series IDs (#156; preferred, unique across instances)",
    )
    get_request_parser.add_argument(
        "scores",
        type=inputs.boolean,
        required=False,
        default=False,
        help="Add lowest_subtitle_score per series (opt-in; absent = unchanged response)",
    )

    add_source_arguments(get_request_parser)
    get_request_parser.add_argument(
        "needs_attention",
        type=inputs.boolean,
        location="args",
        default=False,
        help="Only source rows with unresolved identity or no effective profile",
    )

    get_subtitles_model = api_ns_series.model("subtitles_model", subtitles_model)
    get_subtitles_language_model = api_ns_series.model(
        "subtitles_language_model", subtitles_language_model
    )
    get_audio_language_model = api_ns_series.model(
        "audio_language_model", audio_language_model
    )

    data_model = api_ns_series.model(
        "series_data_model",
        {
            # Canonical local id + owning instance (#156). Additive: the upstream
            # sonarrSeriesId stays for back-compat; the frontend migrates to id.
            "id": fields.Integer(),
            "arr_instance_id": fields.Integer(),
            "alternativeTitles": fields.List(fields.String),
            "audio_language": fields.Nested(get_audio_language_model),
            "episodeFileCount": fields.Integer(default=0),
            "ended": fields.Boolean(),
            "episodeMissingCount": fields.Integer(default=0),
            "fanart": fields.String(),
            "imdbId": fields.String(),
            "lastAired": fields.String(),
            "monitored": fields.Boolean(),
            "overview": fields.String(),
            "path": fields.String(),
            "poster": fields.String(),
            "profileId": fields.Integer(),
            "seriesType": fields.String(),
            "sonarrSeriesId": fields.Integer(),
            "tags": fields.List(fields.String),
            "title": fields.String(),
            "tvdbId": fields.Integer(),
            "whisper_fallback": fields.Boolean(default=None),
            "effective_whisper_fallback": fields.Boolean(),
            "year": fields.String(),
        },
    )

    get_response_model = api_ns_series.model(
        "SeriesGetResponse",
        {
            "data": fields.Nested(data_model),
            "total": fields.Integer(),
        },
    )

    # Opt-in variant (scores=1): adds lowest_subtitle_score. Kept as a separate
    # model so the default response stays byte-identical (marshal drops fields
    # the model does not declare).
    data_model_with_scores = api_ns_series.clone(
        "series_data_model_scores",
        data_model,
        {
            "lowest_subtitle_score": fields.Float(),
        },
    )

    get_response_model_with_scores = api_ns_series.model(
        "SeriesGetResponseScores",
        {
            "data": fields.Nested(data_model_with_scores),
            "total": fields.Integer(),
        },
    )

    mixed_data_model = api_ns_series.clone(
        "series_mixed_data", data_model, library_row_fields
    )
    mixed_data_model_with_scores = api_ns_series.clone(
        "series_mixed_data_scores", data_model_with_scores, library_row_fields
    )

    @authenticate
    @api_ns_series.doc(parser=get_request_parser)
    @api_ns_series.response(200, "Success")
    @api_ns_series.response(401, "Not Authenticated")
    def get(self):
        """List series metadata for specific series"""
        args = self.get_request_parser.parse_args()
        start = args.get("start")
        length = args.get("length")
        seriesId = args.get("seriesid[]")
        localId = args.get("id[]")
        scores = args.get("scores")
        needs_attention = args.get("needs_attention")
        owner_filter = SourceKeyFilter(tuple(args.get("source_key[]") or ()))
        explicit_ids = bool(localId or seriesId)
        source_table = repository.Groups
        mixed = (
            not explicit_ids
            and args.get("sources") == "1"
            and includes_sources(
                args, database, source_table, source_table.c.kind == "show"
            )
        )
        if needs_attention and not mixed:
            return {"data": [], "total": 0}

        episodeFileCount = (
            select(
                TableEpisodes.series_id,
                func.count(TableEpisodes.id).label("episodeFileCount"),
            )
            .select_from(TableEpisodes)
            .group_by(TableEpisodes.series_id)
            .subquery()
        )

        episodes_missing_conditions = [
            (TableEpisodes.missing_subtitles.is_not(None)),
            (TableEpisodes.missing_subtitles != "[]"),
        ]
        episodes_missing_conditions += get_exclusion_clause("series")

        episodeMissingCount = (
            select(
                TableEpisodes.series_id,
                func.count(TableEpisodes.id).label("episodeMissingCount"),
            )
            .select_from(TableEpisodes)
            .join(TableShows, TableShows.id == TableEpisodes.series_id)
            .where(reduce(operator.and_, episodes_missing_conditions))
            .group_by(TableEpisodes.series_id)
            .subquery()
        )

        # Correlated subquery: get the first non-empty audio_language from an episode
        # for this series (fallback for Sonarr v4 where series-level audio_language is empty)
        first_episode_audio = (
            select(TableEpisodes.audio_language)
            .where(TableEpisodes.series_id == TableShows.id)
            .where(TableEpisodes.audio_language.is_not(None))
            .where(TableEpisodes.audio_language != "[]")
            .limit(1)
            .correlate(TableShows)
            .scalar_subquery()
        )

        audio_language_col = case(
            (TableShows.audio_language.in_(["[]", None, ""]), first_episode_audio),
            else_=TableShows.audio_language,
        ).label("audio_language")

        stmt = (
            select(
                TableShows.id,
                TableShows.arr_instance_id,
                TableShows.tvdbId,
                TableShows.alternativeTitles,
                audio_language_col,
                TableShows.fanart,
                TableShows.imdbId,
                TableShows.monitored,
                TableShows.overview,
                TableShows.path,
                TableShows.poster,
                TableShows.profileId,
                TableShows.seriesType,
                TableShows.sonarrSeriesId,
                TableShows.tags,
                TableShows.title,
                TableShows.year,
                TableShows.ended,
                TableShows.lastAired,
                episodeFileCount.c.episodeFileCount,
                episodeMissingCount.c.episodeMissingCount,
            )
            .select_from(TableShows)
            .join(
                episodeFileCount,
                TableShows.id == episodeFileCount.c.series_id,
                isouter=True,
            )
            .join(
                episodeMissingCount,
                TableShows.id == episodeMissingCount.c.series_id,
                isouter=True,
            )
            .order_by(TableShows.sortTitle)
        )

        # Prefer the canonical local id (#156); fall back to the upstream id.
        if len(localId) != 0:
            stmt = stmt.where(TableShows.id.in_(localId))
        elif len(seriesId) != 0:
            stmt = stmt.where(TableShows.sonarrSeriesId.in_(seriesId))

        if owner_filter.keys:
            stmt = stmt.where(owner_filter.arr(TableShows.arr_instance_id))
        if mixed:
            rows, count = library_page(
                database,
                stmt,
                show_rows(owner_filter, database),
                TableShows.sortTitle,
                start=start,
                length=length,
                needs_attention=needs_attention,
            )
        else:
            count_query = select(func.count()).select_from(TableShows)
            if owner_filter.keys:
                count_query = select(func.count()).select_from(
                    stmt.order_by(None).subquery()
                )
            if length > 0 and not explicit_ids:
                stmt = stmt.limit(length).offset(start)
            rows = database.execute(stmt).all()
            count = (
                len(rows)
                if (length <= 0 or explicit_ids) and start == 0
                else database.execute(count_query).scalar()
            )
        results = [library_row(row, mixed) for row in rows]

        arr_ids = [
            item["id"]
            for item in results
            if not mixed or item.get("origin") != "source"
        ]
        wf_map = {}
        if arr_ids:
            for chunk in chunked(arr_ids):
                wf_map.update(
                    database.execute(
                        select(TableShows.id, TableShows.whisper_fallback).where(
                            TableShows.id.in_(chunk)
                        )
                    ).all()
                )
        for item in results:
            wf = (
                wf_map.get(item["id"])
                if (not mixed or item.get("origin") != "source")
                else None
            )
            item["whisper_fallback"] = wf
            item["effective_whisper_fallback"] = resolve_whisper_fallback(
                "series", series_override=wf
            )

        if scores:
            arr_rows = [row for row in rows if not mixed or row.origin == "arr"]
            score_map = self._series_lowest_subtitle_scores([x.id for x in arr_rows])
            for item in results:
                item["lowest_subtitle_score"] = (
                    score_map.get(item["id"])
                    if item.get("origin") != "source"
                    else None
                )

        if mixed:
            model = (
                self.mixed_data_model_with_scores if scores else self.mixed_data_model
            )
            response_model = {**self.get_response_model, "data": fields.Nested(model)}
        else:
            response_model = (
                self.get_response_model_with_scores
                if scores
                else self.get_response_model
            )
        return marshal({"data": results, "total": count}, response_model)

    @staticmethod
    def _series_lowest_subtitle_scores(series_ids):
        """Lowest current-subtitle score (%) per series: the minimum over all of
        the series' episodes' current subtitles, or None when nothing scores."""
        if not series_ids:
            return {}

        # Chunk the series id list so the IN (...) clause stays within SQLite's
        # bound-parameter limit for large libraries; equivalent on Postgres.
        episodes = []
        for chunk in chunked(series_ids):
            episodes.extend(
                database.execute(
                    select(
                        TableEpisodes.id,
                        TableEpisodes.series_id,
                        TableEpisodes.subtitles,
                        TableEpisodes.path,
                        TableEpisodes.arr_instance_id,
                    ).where(TableEpisodes.series_id.in_(chunk))
                ).all()
            )
        if not episodes:
            return {}

        series_of_episode = {e.id: e.series_id for e in episodes}
        episode_scores = lowest_subtitle_scores(
            database,
            {e.id: e.subtitles for e in episodes},
            TableHistory.episode_id,
            TableHistory,
            videos_by_id={e.id: (e.path, e.arr_instance_id) for e in episodes},
            media_type="series",
        )

        series_lowest = {}
        for episode_id, percent in episode_scores.items():
            series_id = series_of_episode[episode_id]
            current = series_lowest.get(series_id)
            if current is None or percent < current:
                series_lowest[series_id] = percent
        return series_lowest

    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "seriesid",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Sonarr series ID",
    )
    post_request_parser.add_argument(
        "id",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Canonical local series ID(s) (#156; preferred)",
    )
    post_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Owning Sonarr instance id for legacy seriesid fallback (#156)",
    )
    post_request_parser.add_argument(
        "profileid",
        type=str,
        action="append",
        required=False,
        default=[],
        help='Languages profile(s) ID or "none"',
    )
    post_request_parser.add_argument(
        "whisper_fallback",
        type=str,
        action="append",
        required=False,
        default=[],
        help="WhisperAI fallback override (true, false, or null)",
    )

    @authenticate
    @api_ns_series.doc(parser=post_request_parser)
    @api_ns_series.response(204, "Success")
    @api_ns_series.response(
        400, "Invalid whisper_fallback value or ambiguous series ID"
    )
    @api_ns_series.response(401, "Not Authenticated")
    @api_ns_series.response(404, "Languages profile not found")
    def post(self):
        """Update specific series languages profile or WhisperAI fallback override"""
        payload = request.get_json(silent=True) if request.is_json else None
        args = self.post_request_parser.parse_args()

        def _extract(key, fallback):
            if isinstance(payload, dict) and key in payload:
                val = payload[key]
                return val if isinstance(val, list) else [val]
            return fallback

        seriesIdList = _extract("seriesid", args.get("seriesid"))
        localIdList = _extract("id", args.get("id"))
        arrInstanceIdList = _extract("arr_instance_id", args.get("arr_instance_id"))
        profileIdList = _extract("profileid", args.get("profileid"))
        whisperFallbackList = _extract("whisper_fallback", args.get("whisper_fallback"))
        targetList = localIdList if localIdList else seriesIdList
        changed = []

        for idx in range(len(targetList)):
            values = {}
            profile_updated = False
            if idx < len(profileIdList):
                profileId = profileIdList[idx]

                if profileId in None_Keys or profileId is None:
                    profileId = None
                else:
                    try:
                        profileId = int(profileId)
                    except Exception:
                        return "Languages profile not found", 404
                values["profileId"] = profileId
                profile_updated = True

            if idx < len(whisperFallbackList):
                try:
                    values["whisper_fallback"] = parse_whisper_fallback_value(
                        whisperFallbackList[idx]
                    )
                except ValueError as exc:
                    return str(exc), 400

            if not values:
                continue

            if localIdList:
                localId = targetList[idx]
                series = database.execute(
                    select(TableShows.sonarrSeriesId, TableShows.arr_instance_id).where(
                        TableShows.id == localId
                    )
                ).first()
                if not series:
                    continue
                database.execute(
                    update(TableShows).values(**values).where(TableShows.id == localId)
                )
                seriesId = series.sonarrSeriesId
                arr_instance_id = series.arr_instance_id
            else:
                seriesId = targetList[idx]
                arr_instance_id = (
                    arrInstanceIdList[idx] if idx < len(arrInstanceIdList) else None
                )
                if arr_instance_id is None:
                    matches = database.execute(
                        select(TableShows.id).where(
                            TableShows.sonarrSeriesId == seriesId
                        )
                    ).all()
                    if len(matches) > 1:
                        return (
                            "Ambiguous Sonarr series ID; pass id or arr_instance_id",
                            400,
                        )
                else:
                    series = database.execute(
                        scoped(
                            select(TableShows.id).where(
                                TableShows.sonarrSeriesId == seriesId
                            ),
                            TableShows.arr_instance_id,
                            arr_instance_id,
                        )
                    ).first()
                    if not series:
                        continue
                database.execute(
                    scoped(
                        update(TableShows)
                        .values(**values)
                        .where(TableShows.sonarrSeriesId == seriesId),
                        TableShows.arr_instance_id,
                        arr_instance_id,
                    )
                )

            if profile_updated:
                changed.append((seriesId, arr_instance_id))
            event_stream(type="series", payload=seriesId)

        # What is missing is recalculated by a queued job, which announces the
        # episodes and the badges once it has. Doing it here, one full pass per
        # series, held the save for as long as the whole selection took.
        if changed:
            queue_missing_subtitles_recalculation(series=changed)

        return "", 204

    patch_request_parser = reqparse.RequestParser()
    patch_request_parser.add_argument(
        "seriesid", type=int, required=False, help="Sonarr series ID"
    )
    patch_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        help="Owning Sonarr instance id (#156)",
    )
    patch_request_parser.add_argument(
        "sources",
        type=int,
        required=False,
        help="Set to 1 to include media sources in Search All",
    )
    patch_request_parser.add_argument(
        "action",
        type=str,
        required=False,
        help='Action to perform from ["scan-disk", '
        '"search-missing", "search-wanted", "sync"]',
    )

    patch_job_model = api_ns_series.model(
        "JobQueuedInSession",
        {**job_queued_model, "session": queued_job_model["session"]},
    )

    @authenticate
    @api_ns_series.doc(parser=patch_request_parser)
    @api_ns_series.response(
        202, "Scan, sync or subtitle search queued as a job", patch_job_model
    )
    @api_ns_series.response(204, "Success for every other action")
    @api_ns_series.response(400, "Unknown action")
    @api_ns_series.response(401, "Not Authenticated")
    @api_ns_series.response(500, "Series directory not found. Path mapping issue?")
    def patch(self):
        """Run actions on specific series"""
        args = self.patch_request_parser.parse_args()
        seriesid = args.get("seriesid")
        arr_instance_id = args.get("arr_instance_id")
        action = args.get("action")
        if action == "scan-disk":
            job_id = series_scan_disk(seriesid, arr_instance_id=arr_instance_id)
            return queued_job_response(job_id or None), 202
        elif action == "search-missing":
            try:
                job_id = series_download_subtitles(
                    seriesid, arr_instance_id=arr_instance_id
                )
            except OSError:
                return "Series directory not found. Path mapping issue?", 500
            else:
                return queued_job_response(job_id or None), 202
        elif action == "search-wanted":
            from media_sources.wanted import arr_wanted_condition, queue_wanted_search

            source_job = (
                queue_wanted_search("episode") if args.get("sources") == 1 else None
            )
            if not source_job:
                wanted_search_missing_subtitles_series()
            elif database.scalar(
                select(
                    select(TableEpisodes.id)
                    .where(
                        arr_wanted_condition("sonarr", TableEpisodes.arr_instance_id)
                    )
                    .exists()
                )
            ):
                wanted_search_missing_subtitles_series(active_owners_only=True)
            return "", 204
        elif action == "scan-wanted":
            wanted_scan_subtitles_series()
            return "", 204
        elif action == "sync":
            return queued_job_response(
                sync_one_series(seriesid, arr_instance_id=arr_instance_id) or None
            ), 202

        return "Unknown action", 400


def _list_series_episodes(series_id, arr_instance_id=None):
    rows = database.execute(
        scoped(
            select(
                TableEpisodes.sonarrEpisodeId,
                TableEpisodes.sonarrSeriesId,
                TableEpisodes.path,
                TableEpisodes.arr_instance_id,
            ).where(TableEpisodes.sonarrSeriesId == series_id),
            TableEpisodes.arr_instance_id,
            arr_instance_id,
        )
    ).all()
    return [
        {
            "sonarrEpisodeId": r.sonarrEpisodeId,
            "sonarrSeriesId": r.sonarrSeriesId,
            "path": r.path,
            "arr_instance_id": r.arr_instance_id,
        }
        for r in rows
    ]


@api_ns_series.route("series/<int:series_id>/subtitles/combine")
class SeriesSubtitlesCombine(Resource):
    @authenticate
    @api_ns_series.response(202, "Combine job queued")
    @api_ns_series.response(401, "Not Authenticated")
    @api_ns_series.response(404, "Series not found")
    def post(self, series_id):
        """Build the combined subtitle file for every episode in the series
        that has all required source languages on disk."""
        payload = request.get_json(silent=True) or {}
        languages = payload.get("languages")
        format_ = payload.get("format")
        arr_instance_id = request.args.get("arr_instance_id", type=int)

        episodes = _list_series_episodes(series_id, arr_instance_id=arr_instance_id)
        if not episodes:
            return {"status": "not_found"}, 404

        # One queued job for the whole series: it reports per-episode progress
        # and fails with a summary when any episode failed.
        show = database.execute(
            scoped(
                select(TableShows.title).where(TableShows.sonarrSeriesId == series_id),
                TableShows.arr_instance_id,
                arr_instance_id,
            )
        ).first()
        job_id = jobs_queue.feed_jobs_pending_queue(
            job_name=f"Combining subtitles for {show.title if show else f'series {series_id}'}",
            module="subtitles.tools.combine.batch",
            func="combine_series_subtitles",
            kwargs={
                "series_id": series_id,
                "languages": languages,
                "format": format_,
                "arr_instance_id": arr_instance_id,
            },
            is_progress=True,
            progress_max=len(episodes),
            return_existing=True,
        )
        return {"status": "queued", "job_id": job_id or None}, 202
