# coding=utf-8

import operator
import ast

import sqlalchemy as sa

from flask_restx import Resource, Namespace, inputs, reqparse, fields, marshal
from functools import reduce

from app.database import (
    TableMovies,
    TableHistoryMovie,
    TableBlacklistMovie,
    database,
    select,
    func,
)
from subtitles.upgrade import get_upgradable_movies_subtitles, _language_still_desired
from api.swaggerui import subtitles_language_model
from utilities.pretty_date import pretty_date

from media_sources import repository
from media_sources.history_rows import (
    arr_history_rows,
    history_origin_fields,
    merge_history_rows,
    mixed_history_page,
)
from media_sources.union import SourceKeyFilter, add_source_arguments, includes_sources

from api.utils import authenticate, postprocess

api_ns_movies_history = Namespace(
    "Movies History", description="List movies history events"
)


@api_ns_movies_history.route("movies/history")
class MoviesHistory(Resource):
    get_request_parser = reqparse.RequestParser()
    get_request_parser.add_argument(
        "start", type=int, required=False, default=0, help="Paging start integer"
    )
    get_request_parser.add_argument(
        "length", type=int, required=False, default=-1, help="Paging length integer"
    )
    get_request_parser.add_argument(
        "id", type=int, required=False, help="Local movie ID"
    )
    get_request_parser.add_argument(
        "radarrid", type=int, required=False, help="Movie ID"
    )
    get_request_parser.add_argument(
        "include_embedded",
        type=inputs.boolean,
        required=False,
        default=False,
        help="Include Embedded Source records (default excludes them)",
    )
    get_request_parser.add_argument(
        "include_upgradable",
        type=inputs.boolean,
        required=False,
        default=True,
        help="Include the upgradable computation (default includes it)",
    )
    get_request_parser.add_argument(
        "provider", type=str, required=False, help="Filter by provider name"
    )
    get_request_parser.add_argument(
        "origin", type=str, required=False, help="Filter by translation origin"
    )

    add_source_arguments(get_request_parser, require_opt_in=True)

    get_language_model = api_ns_movies_history.model(
        "subtitles_language_model", subtitles_language_model
    )

    data_model = api_ns_movies_history.model(
        "history_movies_data_model",
        {
            "id": fields.Integer(),
            "history_id": fields.Integer(),
            # Owning instance (#156) so secondary actions (blacklist) can route.
            "arr_instance_id": fields.Integer(),
            "action": fields.Integer(),
            "title": fields.String(),
            "timestamp": fields.String(),
            "timestamp_iso": fields.String(),
            "description": fields.String(),
            "radarrId": fields.Integer(),
            "monitored": fields.Boolean(),
            "path": fields.String(),
            "language": fields.Nested(get_language_model),
            "tags": fields.List(fields.String),
            "score": fields.String(),
            "ai_translated": fields.Boolean(),
            "machine_translated": fields.Boolean(),
            "subs_id": fields.String(),
            "provider": fields.String(),
            "subtitles_path": fields.String(),
            "upgradable": fields.Boolean(),
            "parsed_timestamp": fields.String(),
            "blacklisted": fields.Boolean(),
            "matches": fields.List(fields.String),
            "dont_matches": fields.List(fields.String),
        },
    )

    get_response_model = api_ns_movies_history.model(
        "MovieHistoryGetResponse",
        {
            "data": fields.Nested(data_model),
            "total": fields.Integer(),
        },
    )

    mixed_data_model = api_ns_movies_history.model(
        "MovieHistorySourceRow", {**data_model, **history_origin_fields}
    )
    mixed_response_model = {
        **get_response_model,
        "data": fields.Nested(mixed_data_model),
        "source_keys": fields.List(fields.String),
    }

    @authenticate
    @api_ns_movies_history.response(401, "Not Authenticated")
    @api_ns_movies_history.doc(parser=get_request_parser)
    def get(self):
        """List movies history events"""
        args = self.get_request_parser.parse_args()
        source_filter = SourceKeyFilter(tuple(args.get("source_key[]") or ()))
        history = repository.History
        mixed = includes_sources(
            args, database, history, history.c.item_kind == "movie"
        )
        start = args.get("start")
        length = args.get("length")
        movie_id = args.get("id")
        radarrid = args.get("radarrid")
        include_embedded = args.get("include_embedded")
        include_upgradable = not mixed or args.get("include_upgradable")

        blacklisted_subtitles = select(
            TableBlacklistMovie.provider,
            TableBlacklistMovie.subs_id,
            TableBlacklistMovie.arr_instance_id,
        ).subquery()

        query_conditions = [TableMovies.title.is_not(None)]
        if source_filter.keys:
            query_conditions.append(
                source_filter.arr(TableHistoryMovie.arr_instance_id)
            )
        if not include_embedded:
            # "Treat Embedded Subtitles as Downloaded" writes one action=7 row
            # per episode/language combination; a large library carries six
            # figures of them and they bury real events. They stay in the table
            # (scoring and upgrade logic read them) but out of the listing and
            # its total unless the caller asks.
            query_conditions.append((TableHistoryMovie.action != 7))
        if movie_id:
            query_conditions.append((TableMovies.id == movie_id))
        elif radarrid:
            query_conditions.append((TableMovies.radarrId == radarrid))
        from subtitles.translation_origin import history_origin_and_provider_conditions

        query_conditions.extend(
            history_origin_and_provider_conditions(
                provider_col=TableHistoryMovie.provider,
                action_col=TableHistoryMovie.action,
                ai_col=TableHistoryMovie.ai_translated,
                mt_col=TableHistoryMovie.machine_translated,
                provider=args.get("provider"),
                origin=args.get("origin"),
                is_int_flags=False,
            )
        )

        stmt = (
            select(
                TableHistoryMovie.id.label("history_id"),
                TableMovies.id,
                TableHistoryMovie.arr_instance_id,
                TableHistoryMovie.action,
                TableMovies.title,
                TableHistoryMovie.timestamp,
                TableHistoryMovie.description,
                TableHistoryMovie.radarrId,
                TableMovies.monitored,
                TableMovies.path,
                TableHistoryMovie.language,
                TableMovies.tags,
                TableHistoryMovie.score,
                TableHistoryMovie.ai_translated,
                TableHistoryMovie.machine_translated,
                TableHistoryMovie.score_out_of,
                TableHistoryMovie.subs_id,
                TableHistoryMovie.provider,
                TableHistoryMovie.subtitles_path,
                TableHistoryMovie.video_path,
                TableHistoryMovie.matched,
                TableHistoryMovie.not_matched,
                TableMovies.profileId,
                TableMovies.subtitles.label("external_subtitles"),
                blacklisted_subtitles.c.subs_id.label("blacklisted"),
            )
            .select_from(TableHistoryMovie)
            .join(TableMovies)
            .join(
                blacklisted_subtitles,
                onclause=(
                    (TableHistoryMovie.subs_id == blacklisted_subtitles.c.subs_id)
                    & (
                        func.coalesce(TableHistoryMovie.provider, "")
                        == func.coalesce(blacklisted_subtitles.c.provider, "")
                    )
                    & (
                        func.coalesce(TableHistoryMovie.arr_instance_id, -1)
                        == func.coalesce(blacklisted_subtitles.c.arr_instance_id, -1)
                    )
                ),
                isouter=True,
            )
            .where(reduce(operator.and_, query_conditions))
        )
        if mixed:
            arr_keys = select(
                TableHistoryMovie.id,
                TableHistoryMovie.arr_instance_id.label("_owner"),
                sa.cast(TableHistoryMovie.timestamp, sa.Text).label("timestamp"),
            ).select_from(TableHistoryMovie)
            arr_keys = arr_keys.join(TableMovies).where(*query_conditions)
            timeline, count = mixed_history_page(
                database, arr_keys, "movie", args, arr_detail=bool(movie_id or radarrid)
            )
            rows = arr_history_rows(
                database,
                stmt.add_columns(TableHistoryMovie.upgradedFromId),
                TableHistoryMovie.id,
                timeline,
            )
        else:
            stmt = stmt.order_by(
                TableHistoryMovie.timestamp.desc(), TableHistoryMovie.id.desc()
            )
            if length > 0:
                stmt = stmt.limit(length).offset(start)
            rows = database.execute(stmt).all()
        movie_history = [
            {
                "history_id": x.history_id,
                "id": x.id,
                "arr_instance_id": x.arr_instance_id,
                "action": x.action,
                "title": x.title,
                "timestamp": x.timestamp,
                "timestamp_iso": x.timestamp.isoformat() if x.timestamp else None,
                "description": x.description,
                "radarrId": x.radarrId,
                "monitored": x.monitored,
                "path": x.path,
                "language": x.language,
                "profileId": x.profileId,
                "tags": x.tags,
                "score": x.score,
                "ai_translated": x.ai_translated is True,
                "machine_translated": x.machine_translated is True,
                "score_out_of": x.score_out_of,
                "subs_id": x.subs_id,
                "provider": x.provider,
                "subtitles_path": x.subtitles_path,
                "video_path": x.video_path,
                "matches": x.matched,
                "dont_matches": x.not_matched,
                "external_subtitles": [
                    y[1] for y in ast.literal_eval(x.external_subtitles) if y[1]
                ],
                "blacklisted": bool(x.blacklisted),
                **({"upgradedFromId": x.upgradedFromId} if mixed else {}),
            }
            for x in rows
        ]

        upgradable_movies_not_perfect = {}
        if include_upgradable and (movie_history or not mixed):
            history_ids = [row["history_id"] for row in movie_history]
            upgradable_movies_not_perfect = get_upgradable_movies_subtitles(
                history_id_list=history_ids
            )

        for item in movie_history:
            # is this language still desired or should we simply skip this subtitles from upgrade logic?
            still_desired = (
                _language_still_desired(item["language"], item["profileId"])
                if include_upgradable
                else None
            )

            item.update(postprocess(item))

            # Mark upgradable and get original_id
            item.update(
                {"original_id": upgradable_movies_not_perfect.get(item["history_id"])}
            )
            item.update(
                {
                    "upgradable": item["history_id"]
                    in upgradable_movies_not_perfect.keys()
                }
            )

            # Mark not upgradable if video/subtitles file doesn't exist anymore or if language isn't desired anymore
            if item["upgradable"]:
                if (
                    item["subtitles_path"] not in item["external_subtitles"]
                    or item["video_path"] != item["path"]
                    or not still_desired
                ):
                    item.update({"upgradable": False})

            del item["path"]
            if not mixed:
                del item["video_path"]
            del item["external_subtitles"]
            del item["profileId"]

            # A score of 0 is a score, so it is formatted like any other when its scale is known.
            if item["score"] is not None and item["score_out_of"]:
                item["score"] = (
                    f"{round((int(item['score']) * 100 / item['score_out_of']), 2)}%"
                )

            # Make timestamp pretty
            if item["timestamp"]:
                item["parsed_timestamp"] = item["timestamp"].strftime("%x %X")
                item["timestamp"] = pretty_date(item["timestamp"])

            # Parse matches and dont_matches
            if item["matches"]:
                item.update({"matches": ast.literal_eval(item["matches"])})
            else:
                item.update({"matches": []})

            if item["dont_matches"]:
                item.update({"dont_matches": ast.literal_eval(item["dont_matches"])})
            else:
                item.update({"dont_matches": []})

        if mixed:
            data, source_keys = merge_history_rows(
                database,
                timeline,
                movie_history,
                "movie",
                arr_item_column=TableHistoryMovie.__table__.c.movie_id,
                include_upgradable=include_upgradable,
            )
            return marshal(
                {"data": data, "total": count, "source_keys": source_keys},
                self.mixed_response_model,
            )

        count = database.execute(
            select(func.count())
            .select_from(TableHistoryMovie)
            .join(TableMovies)
            .where(reduce(operator.and_, query_conditions))
        ).scalar()

        return marshal({"data": movie_history, "total": count}, self.get_response_model)
