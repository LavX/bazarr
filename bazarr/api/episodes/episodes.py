# coding=utf-8

from datetime import datetime

from flask import request
from flask_restx import Resource, Namespace, reqparse, fields, marshal

from app.database import TableEpisodes, TableShows, database, select, update
from app.event_handler import event_stream
from arr_instances.resolution import scoped
from api.swaggerui import (
    subtitles_model,
    subtitles_language_model,
    audio_language_model,
)
from subtitles.whisper import parse_whisper_fallback_value, resolve_whisper_fallback

from ..utils import authenticate, postprocess

api_ns_episodes = Namespace(
    "Episodes", description="List episodes metadata for specific series or episodes."
)


@api_ns_episodes.route("episodes")
class Episodes(Resource):
    get_request_parser = reqparse.RequestParser()
    get_request_parser.add_argument(
        "seriesid[]",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Upstream Sonarr series IDs (legacy; not unique across instances)",
    )
    get_request_parser.add_argument(
        "episodeid[]",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Upstream Sonarr episode IDs (legacy; not unique across instances)",
    )
    get_request_parser.add_argument(
        "series_id[]",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Canonical local series IDs (#156; preferred)",
    )
    get_request_parser.add_argument(
        "id[]",
        type=int,
        action="append",
        required=False,
        default=[],
        help="Canonical local episode IDs (#156; preferred)",
    )

    get_subtitles_model = api_ns_episodes.model("subtitles_model", subtitles_model)
    get_subtitles_language_model = api_ns_episodes.model(
        "subtitles_language_model", subtitles_language_model
    )
    get_audio_language_model = api_ns_episodes.model(
        "audio_language_model", audio_language_model
    )

    get_response_model = api_ns_episodes.model(
        "EpisodeGetResponse",
        {
            # Canonical local ids + owning instance (#156); additive alongside the
            # upstream sonarrEpisodeId/sonarrSeriesId. series_id is the local ref.
            "id": fields.Integer(),
            "arr_instance_id": fields.Integer(),
            "series_id": fields.Integer(),
            "audio_language": fields.Nested(get_audio_language_model),
            "episode": fields.Integer(),
            "missing_subtitles": fields.Nested(get_subtitles_language_model),
            "monitored": fields.Boolean(),
            "path": fields.String(),
            "season": fields.Integer(),
            "sonarrEpisodeId": fields.Integer(),
            "sonarrSeriesId": fields.Integer(),
            "subtitles": fields.Nested(get_subtitles_model),
            "title": fields.String(),
            "sceneName": fields.String(),
            "forced_search_pending": fields.Boolean(),
            "whisper_fallback": fields.Boolean(default=None),
            "effective_whisper_fallback": fields.Boolean(),
        },
    )

    @authenticate
    @api_ns_episodes.doc(parser=get_request_parser)
    @api_ns_episodes.response(200, "Success")
    @api_ns_episodes.response(401, "Not Authenticated")
    @api_ns_episodes.response(404, "Series or Episode ID not provided")
    def get(self):
        """List episodes metadata for specific series or episodes"""
        args = self.get_request_parser.parse_args()
        seriesId = args.get("seriesid[]")
        episodeId = args.get("episodeid[]")
        localSeriesId = args.get("series_id[]")
        localEpisodeId = args.get("id[]")

        stmt = (
            select(
                TableEpisodes.id,
                TableEpisodes.arr_instance_id,
                TableEpisodes.series_id,
                TableEpisodes.audio_language,
                TableEpisodes.episode,
                TableEpisodes.missing_subtitles,
                TableEpisodes.monitored,
                TableEpisodes.path,
                TableEpisodes.season,
                TableEpisodes.sonarrEpisodeId,
                TableEpisodes.sonarrSeriesId,
                TableEpisodes.subtitles,
                TableEpisodes.title,
                TableEpisodes.sceneName,
                TableEpisodes.forced_search_requested_at,
                TableEpisodes.whisper_fallback,
                TableShows.whisper_fallback.label("series_whisper_fallback"),
            )
            .select_from(TableEpisodes)
            .outerjoin(TableShows, TableShows.id == TableEpisodes.series_id)
        )

        # Prefer the canonical local ids (#156); fall back to upstream ids.
        if len(localEpisodeId) > 0:
            stmt_query = database.execute(
                stmt.where(TableEpisodes.id.in_(localEpisodeId))
            ).all()
        elif len(localSeriesId) > 0:
            stmt_query = database.execute(
                stmt.where(TableEpisodes.series_id.in_(localSeriesId)).order_by(
                    TableEpisodes.season.desc(), TableEpisodes.episode.desc()
                )
            ).all()
        elif len(episodeId) > 0:
            stmt_query = database.execute(
                stmt.where(TableEpisodes.sonarrEpisodeId.in_(episodeId))
            ).all()
        elif len(seriesId) > 0:
            stmt_query = database.execute(
                stmt.where(TableEpisodes.sonarrSeriesId.in_(seriesId)).order_by(
                    TableEpisodes.season.desc(), TableEpisodes.episode.desc()
                )
            ).all()
        else:
            return "Series or Episode ID not provided", 404

        episode_items = [
            postprocess(
                {
                    "id": x.id,
                    "arr_instance_id": x.arr_instance_id,
                    "series_id": x.series_id,
                    "audio_language": x.audio_language,
                    "episode": x.episode,
                    "missing_subtitles": x.missing_subtitles,
                    "monitored": x.monitored,
                    "path": x.path,
                    "season": x.season,
                    "sonarrEpisodeId": x.sonarrEpisodeId,
                    "sonarrSeriesId": x.sonarrSeriesId,
                    "subtitles": x.subtitles,
                    "title": x.title,
                    "sceneName": x.sceneName,
                    "forced_search_pending": x.forced_search_requested_at is not None,
                    "whisper_fallback": x.whisper_fallback,
                    "effective_whisper_fallback": resolve_whisper_fallback(
                        "series",
                        series_override=x.series_whisper_fallback,
                        item_override=x.whisper_fallback,
                    ),
                }
            )
            for x in stmt_query
        ]
        from subtitles.provisional import annotate_provisional_subtitles

        annotate_provisional_subtitles(episode_items, "episode")
        return marshal(
            episode_items,
            self.get_response_model,
            envelope="data",
        )

    patch_request_parser = reqparse.RequestParser()
    patch_request_parser.add_argument(
        "id",
        type=int,
        required=False,
        location=("args", "form", "json"),
        help="Canonical local episode ID",
    )
    patch_request_parser.add_argument(
        "seriesid",
        type=int,
        required=False,
        location=("args", "form", "json"),
        help="Upstream Sonarr series ID",
    )
    patch_request_parser.add_argument(
        "episodeid",
        type=int,
        required=False,
        location=("args", "form", "json"),
        help="Upstream Sonarr episode ID",
    )
    patch_request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        location=("args", "form", "json"),
        help="Owning Sonarr instance id",
    )
    patch_request_parser.add_argument(
        "whisper_fallback",
        type=str,
        required=False,
        location=("args", "form", "json"),
        help="WhisperAI fallback override (true, false, or null)",
    )

    @authenticate
    @api_ns_episodes.doc(parser=patch_request_parser)
    @api_ns_episodes.response(204, "Success")
    @api_ns_episodes.response(400, "Bad request")
    @api_ns_episodes.response(401, "Not Authenticated")
    @api_ns_episodes.response(404, "Episode not found")
    @api_ns_episodes.response(409, "Owning instance is ambiguous")
    def patch(self):
        """Update per-episode WhisperAI fallback override"""
        payload = request.get_json(silent=True) if request.is_json else None
        args = self.patch_request_parser.parse_args()

        local_id = (
            payload.get("id")
            if isinstance(payload, dict) and "id" in payload
            else args.get("id")
        )
        series_id = (
            payload.get("seriesid")
            if isinstance(payload, dict) and "seriesid" in payload
            else args.get("seriesid")
        )
        episode_id = (
            payload.get("episodeid")
            if isinstance(payload, dict) and "episodeid" in payload
            else args.get("episodeid")
        )
        arr_instance_id = (
            payload.get("arr_instance_id")
            if isinstance(payload, dict) and "arr_instance_id" in payload
            else args.get("arr_instance_id")
        )

        if isinstance(payload, dict) and "whisper_fallback" in payload:
            raw_wf = payload["whisper_fallback"]
        elif "whisper_fallback" in request.form:
            raw_wf = request.form["whisper_fallback"]
        elif "whisper_fallback" in request.args:
            raw_wf = request.args["whisper_fallback"]
        else:
            return "whisper_fallback is required", 400

        try:
            whisper_fallback = parse_whisper_fallback_value(raw_wf)
        except ValueError as exc:
            return str(exc), 400

        if local_id is not None:
            query = select(
                TableEpisodes.id,
                TableEpisodes.arr_instance_id,
                TableEpisodes.sonarrSeriesId,
            ).where(TableEpisodes.id == local_id)
            if arr_instance_id is not None:
                query = query.where(TableEpisodes.arr_instance_id == arr_instance_id)
            rows = database.execute(query.limit(2)).all()
        elif episode_id is not None:
            query = select(
                TableEpisodes.id,
                TableEpisodes.arr_instance_id,
                TableEpisodes.sonarrSeriesId,
            ).where(TableEpisodes.sonarrEpisodeId == episode_id)
            if series_id is not None:
                query = query.where(TableEpisodes.sonarrSeriesId == series_id)
            rows = database.execute(
                scoped(query, TableEpisodes.arr_instance_id, arr_instance_id).limit(2)
            ).all()
        else:
            return "id or episodeid is required", 400

        if not rows:
            return "Episode not found", 404
        if len(rows) > 1:
            return (
                "This episode exists in more than one instance; specify arr_instance_id",
                409,
            )

        row = rows[0]
        database.execute(
            update(TableEpisodes)
            .where(TableEpisodes.id == row.id)
            .values(whisper_fallback=whisper_fallback)
        )
        event_stream(type="series", action="update", payload=row.sonarrSeriesId)
        event_stream(type="episode", action="update", payload=row.id)
        return "", 204


@api_ns_episodes.route("episodes/forced-search")
class EpisodesForcedSearch(Resource):
    """Ask for, or withdraw, a forced duplicate subtitle search of one episode.

    Setting the request only records it: no search runs here. The next search
    run that covers the episode picks it up and clears it once it has finished.
    """

    request_parser = reqparse.RequestParser()
    # The query string wins over a form or JSON body.
    request_parser.add_argument(
        "seriesid",
        type=int,
        required=True,
        location=("args", "form", "json"),
        help="Upstream Sonarr series ID (legacy; not unique across instances)",
    )
    request_parser.add_argument(
        "episodeid",
        type=int,
        required=True,
        location=("args", "form", "json"),
        help="Upstream Sonarr episode ID (legacy; not unique across instances)",
    )
    request_parser.add_argument(
        "arr_instance_id",
        type=int,
        required=False,
        location=("args", "form", "json"),
        help="Owning Sonarr instance id; required when the ids exist in more than one",
    )

    @staticmethod
    def _change(requested_at):
        args = EpisodesForcedSearch.request_parser.parse_args()
        episode_id = args.get("episodeid")
        rows = database.execute(
            scoped(
                select(TableEpisodes.id, TableEpisodes.arr_instance_id).where(
                    TableEpisodes.sonarrEpisodeId == episode_id,
                    TableEpisodes.sonarrSeriesId == args.get("seriesid"),
                ),
                TableEpisodes.arr_instance_id,
                args.get("arr_instance_id"),
            ).limit(2)
        ).all()
        if not rows:
            return "Episode not found", 404
        if len(rows) > 1:
            return (
                "This episode exists in more than one instance; specify arr_instance_id",
                409,
            )
        row = rows[0]

        # Asking again keeps the time of the first request, and withdrawing a
        # request that is not there changes nothing: each write only touches a
        # row that is in the other state, so both answer success.
        # The write names the episode the way the lookup did, owner and upstream ids included. The
        # app runs on autocommit, so a sync can delete the row between the two statements and the
        # local id can be handed to a different episode.
        flag = TableEpisodes.forced_search_requested_at
        database.execute(
            update(TableEpisodes)
            .where(
                TableEpisodes.id == row.id,
                TableEpisodes.arr_instance_id.is_not_distinct_from(row.arr_instance_id),
                TableEpisodes.sonarrEpisodeId == episode_id,
                TableEpisodes.sonarrSeriesId == args.get("seriesid"),
                flag.is_(None) if requested_at is not None else flag.is_not(None),
            )
            .values(forced_search_requested_at=requested_at)
        )
        event_stream(type="series", action="update", payload=args.get("seriesid"))
        return "", 204

    @authenticate
    @api_ns_episodes.doc(parser=request_parser)
    @api_ns_episodes.response(204, "Forced search requested")
    @api_ns_episodes.response(401, "Not Authenticated")
    @api_ns_episodes.response(404, "Episode not found")
    @api_ns_episodes.response(409, "Owning instance is ambiguous")
    def post(self):
        """Request a forced duplicate search of an episode"""
        return self._change(datetime.now())

    @authenticate
    @api_ns_episodes.doc(parser=request_parser)
    @api_ns_episodes.response(204, "Forced search request cleared")
    @api_ns_episodes.response(401, "Not Authenticated")
    @api_ns_episodes.response(404, "Episode not found")
    @api_ns_episodes.response(409, "Owning instance is ambiguous")
    def delete(self):
        """Withdraw the forced duplicate search request of an episode"""
        return self._change(None)
