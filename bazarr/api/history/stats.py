# coding=utf-8

import datetime
import operator
import itertools

from dateutil import rrule
from flask_restx import Resource, Namespace, reqparse, fields, marshal
from functools import reduce
from sqlalchemy import func

from app.database import (
    TableHistory,
    TableHistoryMovie,
    TableHistorySports,
    TableSourceHistory,
    database,
    select,
)

from ..utils import authenticate
from .metrics import ACQUISITION_ACTIONS, language_matches

api_ns_history_stats = Namespace(
    "History Statistics", description="Get history statistics"
)


@api_ns_history_stats.route("history/stats")
class HistoryStats(Resource):
    get_request_parser = reqparse.RequestParser()
    get_request_parser.add_argument(
        "timeFrame",
        type=str,
        default="month",
        help='Timeframe to get stats for. Must be in ["week", "month", "trimester", '
        '"year"]',
    )
    get_request_parser.add_argument(
        "action", type=str, default="All", help="Action type to filter for."
    )
    get_request_parser.add_argument(
        "provider", type=str, default="All", help="Provider name to filter for."
    )
    get_request_parser.add_argument(
        "language", type=str, default="All", help="Language name to filter for"
    )
    get_request_parser.add_argument(
        "sources", type=str, help="Use 1 to include source downloads."
    )

    series_data_model = api_ns_history_stats.model(
        "history_series_stats_data_model",
        {
            "date": fields.String(),
            "count": fields.Integer(),
        },
    )

    movies_data_model = api_ns_history_stats.model(
        "history_movies_stats_data_model",
        {
            "date": fields.String(),
            "count": fields.Integer(),
        },
    )

    sports_data_model = api_ns_history_stats.model(
        "history_sports_stats_data_model",
        {
            "date": fields.String(),
            "count": fields.Integer(),
        },
    )

    get_response_model = api_ns_history_stats.model(
        "HistoryStatsGetResponse",
        {
            "series": fields.Nested(series_data_model),
            "movies": fields.Nested(movies_data_model),
            "sports": fields.Nested(sports_data_model),
        },
    )

    @authenticate
    @api_ns_history_stats.response(401, "Not Authenticated")
    @api_ns_history_stats.doc(parser=get_request_parser)
    def get(self):
        """Get history statistics"""
        args = self.get_request_parser.parse_args()
        timeframe = args.get("timeFrame")
        action = args.get("action")
        provider = args.get("provider")
        language = args.get("language")

        # timeframe must be in ['week', 'month', 'trimester', 'year']
        if timeframe == "year":
            delay = 364 * 24 * 60 * 60
        elif timeframe == "trimester":
            delay = 90 * 24 * 60 * 60
        elif timeframe == "month":
            delay = 30 * 24 * 60 * 60
        elif timeframe == "week":
            delay = 6 * 24 * 60 * 60

        now = datetime.datetime.now()
        past = now - datetime.timedelta(seconds=delay)

        history_where_clauses = [(TableHistory.timestamp.between(past, now))]
        history_where_clauses_movie = [(TableHistoryMovie.timestamp.between(past, now))]
        history_where_clauses_sports = [
            (TableHistorySports.timestamp.between(past, now))
        ]

        if action != "All":
            # Parsed as a string with an 'All' sentinel, so anything else may
            # still not be a number. Comparing the raw string matched nothing
            # against the integer column; int() on it raised out of the handler.
            try:
                action = int(action)
            except (TypeError, ValueError):
                return 'Action must be a number or "All"', 400
            history_where_clauses.append((TableHistory.action == action))
            history_where_clauses_movie.append((TableHistoryMovie.action == action))
            history_where_clauses_sports.append((TableHistorySports.action == action))
        else:
            history_where_clauses.append((TableHistory.action.in_([1, 2, 3])))
            history_where_clauses_movie.append(
                (TableHistoryMovie.action.in_([1, 2, 3]))
            )
            history_where_clauses_sports.append(
                (TableHistorySports.action.in_([1, 2, 3]))
            )

        if provider != "All":
            history_where_clauses.append((TableHistory.provider == provider))
            history_where_clauses_movie.append((TableHistoryMovie.provider == provider))
            history_where_clauses_sports.append(
                (TableHistorySports.provider == provider)
            )

        if language != "All":
            # The same variant match as the metrics tiles above this chart.
            history_where_clauses.append(
                language_matches(TableHistory.language, language)
            )
            history_where_clauses_movie.append(
                language_matches(TableHistoryMovie.language, language)
            )
            history_where_clauses_sports.append(
                language_matches(TableHistorySports.language, language)
            )

        history_where_clause = reduce(operator.and_, history_where_clauses)
        history_where_clause_movie = reduce(operator.and_, history_where_clauses_movie)
        history_where_clause_sports = reduce(
            operator.and_, history_where_clauses_sports
        )

        data_series = [
            {
                "timestamp": x.timestamp,
                "id": x.id,
            }
            for x in database.execute(
                select(TableHistory.timestamp, TableHistory.id)
                .where(history_where_clause)
                .order_by(TableHistory.timestamp)
            ).all()
        ]
        data_series = [
            {"date": date[0], "count": sum(1 for item in date[1])}
            for date in itertools.groupby(
                list(data_series), key=lambda x: x["timestamp"].strftime("%Y-%m-%d")
            )
        ]

        data_movies = [
            {
                "timestamp": x.timestamp,
                "id": x.id,
            }
            for x in database.execute(
                select(TableHistoryMovie.timestamp, TableHistoryMovie.id)
                .where(history_where_clause_movie)
                .order_by(TableHistoryMovie.timestamp)
            ).all()
        ]
        data_movies = [
            {"date": date[0], "count": sum(1 for item in date[1])}
            for date in itertools.groupby(
                list(data_movies), key=lambda x: x["timestamp"].strftime("%Y-%m-%d")
            )
        ]

        # Sports downloads were absent from the chart entirely, so the tab
        # silently under-reported for anyone using Sportarr.
        data_sports = [
            {
                "timestamp": x.timestamp,
                "id": x.id,
            }
            for x in database.execute(
                select(TableHistorySports.timestamp, TableHistorySports.id)
                .where(history_where_clause_sports)
                .order_by(TableHistorySports.timestamp)
            ).all()
        ]
        data_sports = [
            {"date": date[0], "count": sum(1 for item in date[1])}
            for date in itertools.groupby(
                list(data_sports), key=lambda x: x["timestamp"].strftime("%Y-%m-%d")
            )
        ]

        for dt in rrule.rrule(
            rrule.DAILY,
            dtstart=datetime.datetime.now() - datetime.timedelta(seconds=delay),
            until=datetime.datetime.now(),
        ):
            if not any(d["date"] == dt.strftime("%Y-%m-%d") for d in data_series):
                data_series.append({"date": dt.strftime("%Y-%m-%d"), "count": 0})
            if not any(d["date"] == dt.strftime("%Y-%m-%d") for d in data_movies):
                data_movies.append({"date": dt.strftime("%Y-%m-%d"), "count": 0})
            if not any(d["date"] == dt.strftime("%Y-%m-%d") for d in data_sports):
                data_sports.append({"date": dt.strftime("%Y-%m-%d"), "count": 0})

        sorted_data_series = sorted(data_series, key=lambda i: i["date"])
        sorted_data_movies = sorted(data_movies, key=lambda i: i["date"])
        sorted_data_sports = sorted(data_sports, key=lambda i: i["date"])

        response = marshal(
            {
                "series": sorted_data_series,
                "movies": sorted_data_movies,
                "sports": sorted_data_sports,
            },
            self.get_response_model,
        )
        if args.get("sources") == "1":
            table = TableSourceHistory
            filters = [table.timestamp.between(past, now)]
            filters.append(
                table.action.in_(ACQUISITION_ACTIONS)
                if action == "All"
                else table.action == action
            )
            if provider != "All":
                filters.append(table.provider == provider)
            if language != "All":
                filters.append(language_matches(table.language, language))
            day = func.date(table.timestamp)
            counts = {
                str(row.date): row.count
                for row in database.execute(
                    select(day.label("date"), func.count().label("count"))
                    .where(*filters)
                    .group_by(day)
                )
            }
            if counts:
                dates = sorted(
                    {row["date"] for row in sorted_data_series} | counts.keys()
                )
                response["sources"] = [
                    {"date": day, "count": counts.get(day, 0)} for day in dates
                ]
        return response
