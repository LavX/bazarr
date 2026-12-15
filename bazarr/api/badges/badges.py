# coding=utf-8

import operator
import ast

from functools import reduce
from flask import request
from flask_restx import Resource, Namespace, fields, marshal

from app.database import (
    get_exclusion_clause,
    TableEpisodes,
    TableShows,
    TableMovies,
    database,
    select,
)
from app.config import settings
from app.get_args import args

from app.get_providers import get_throttled_providers
from app.signalr_client import (
    all_sonarr_signalr_connected,
    all_radarr_signalr_connected,
)
from app.announcements import get_all_announcements
from sportarr.sse_client import all_sportarr_sse_connected
from utilities.health import get_health_issues

from ..utils import authenticate

api_ns_badges = Namespace(
    "Badges",
    description="Get badges count to update the UI (episodes and movies wanted "
    "subtitles, providers with issues, health issues and announcements.",
)


@api_ns_badges.route("badges")
class Badges(Resource):
    get_model = api_ns_badges.model(
        "BadgesGet",
        {
            "episodes": fields.Integer(),
            "movies": fields.Integer(),
            "sports": fields.Integer(),
            "providers": fields.Integer(),
            "status": fields.Integer(),
            "sonarr_signalr": fields.String(),
            "radarr_signalr": fields.String(),
            "sportarr_sse": fields.String(),
            "announcements": fields.Integer(),
        },
    )

    @authenticate
    @api_ns_badges.response(401, "Not Authenticated")
    @api_ns_badges.doc(parser=None)
    def get(self):
        """Get badges count to update the UI"""
        include_sources = request.args.get("sources") == "1"
        arr_conditions = {}
        if include_sources:
            from media_sources.wanted import (
                arr_wanted_condition,
                configured_item_kinds,
                wanted_language_count,
            )

            kinds = configured_item_kinds(database)
            if "episode" in kinds:
                arr_conditions["episode"] = [
                    arr_wanted_condition("sonarr", TableEpisodes.arr_instance_id)
                ]
            if "movie" in kinds:
                arr_conditions["movie"] = [
                    arr_wanted_condition("radarr", TableMovies.arr_instance_id)
                ]

        episodes_conditions = [
            (TableEpisodes.missing_subtitles.is_not(None)),
            (TableEpisodes.missing_subtitles != "[]"),
        ]
        episodes_conditions += get_exclusion_clause("series") + arr_conditions.get(
            "episode", []
        )
        missing_episodes = database.execute(
            select(TableEpisodes.missing_subtitles)
            .select_from(TableEpisodes)
            .join(TableShows)
            .where(reduce(operator.and_, episodes_conditions))
        ).all()
        missing_episodes_count = 0
        for episode in missing_episodes:
            missing_episodes_count += len(ast.literal_eval(episode.missing_subtitles))

        movies_conditions = [
            (TableMovies.missing_subtitles.is_not(None)),
            (TableMovies.missing_subtitles != "[]"),
        ]
        movies_conditions += get_exclusion_clause("movie") + arr_conditions.get(
            "movie", []
        )
        missing_movies = database.execute(
            select(TableMovies.missing_subtitles)
            .select_from(TableMovies)
            .where(reduce(operator.and_, movies_conditions))
        ).all()
        missing_movies_count = 0
        for movie in missing_movies:
            missing_movies_count += len(ast.literal_eval(movie.missing_subtitles))

        from sportarr.workflows import wanted_badge

        # Gated on the master toggle, the way the global search and the health
        # check are. With Sportarr off the nav item is hidden, so this count
        # was queried on every badge poll and then never displayed.
        missing_sports_count = (
            wanted_badge(database) if settings.general.use_sportarr else 0
        )

        # The folder-only sidebar uses the source contribution when the Arr route is disabled.
        source_counts = {}
        if include_sources:
            if "episode" in kinds:
                source_counts["source_episodes"] = wanted_language_count(
                    "episode", database
                )
                missing_episodes_count += source_counts["source_episodes"]
            if "movie" in kinds:
                source_counts["source_movies"] = wanted_language_count(
                    "movie", database
                )
                missing_movies_count += source_counts["source_movies"]
            if "sports_event" in kinds:
                source_counts["source_sports"] = wanted_language_count(
                    "sports_event", database
                )
                missing_sports_count += source_counts["source_sports"]

        throttled_providers = len(get_throttled_providers())

        health_issues = len(get_health_issues())

        live_str = "LIVE" if settings.general.show_live_badge else ""

        if args.no_signalr:
            sonarr_signalr = radarr_signalr = "OFF"
        else:
            sonarr_signalr = live_str if all_sonarr_signalr_connected() else "DOWN"
            radarr_signalr = live_str if all_radarr_signalr_connected() else "DOWN"

        result = {
            "episodes": missing_episodes_count,
            "movies": missing_movies_count,
            "sports": missing_sports_count,
            "providers": throttled_providers,
            "status": health_issues,
            "sonarr_signalr": sonarr_signalr,
            "radarr_signalr": radarr_signalr,
            "sportarr_sse": live_str if all_sportarr_sse_connected() else "DOWN",
            "announcements": len(get_all_announcements()),
        }
        return {**marshal(result, self.get_model), **source_counts}
