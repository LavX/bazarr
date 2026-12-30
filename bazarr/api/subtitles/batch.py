# coding=utf-8

import logging
from contextlib import nullcontext
from flask_restx import Resource, Namespace, fields
from sqlalchemy import and_, or_, func

from app.config import settings
from app.database import (
    TableArrInstances,
    TableEpisodes,
    TableHistory,
    TableHistoryMovie,
    TableHistorySports,
    TableMovies,
    TableSportsEvents,
    database,
    select,
)
from app.jobs_queue import jobs_queue
from sportarr.workflows import require_sports_enabled
from subtitles.mass_operations import mass_batch_operation, VALID_ACTIONS  # noqa: F401
from subtitles.tools.translate.availability import translation_available
from subtitles.tools.translate.pick import pin_value
from ..queued_job import queued_job_model, queued_job_response
from ..swaggerui import job_queued_model
from ..utils import authenticate

ACTION_LABELS = {
    "sync": "Syncing Subtitles",
    "translate": "Translating Subtitles",
    "OCR_fixes": "Applying OCR Fixes",
    "common": "Applying Common Fixes",
    "remove_HI": "Removing Hearing Impaired Tags",
    "remove_tags": "Removing Style Tags",
    "fix_uppercase": "Fixing Uppercase",
    "reverse_rtl": "Reversing RTL",
    "emoji": "Removing Emoji",
    "scan-disk": "Scanning Disk",
    "search-missing": "Searching Missing Subtitles",
    "upgrade": "Upgrading Subtitles",
    "extract": "Extracting Embedded Tracks",
    "ocr": "Reading Image Subtitles with OCR",
    "post_process": "Running Post-Processor Plugin",
    "plugin_action": "Running Plugin Action",
    "workflow": "Running Workflow Plugin",
}

logger = logging.getLogger(__name__)

api_ns_batch = Namespace("Batch", description="Unified batch subtitle operations")


@api_ns_batch.route("subtitles/batch")
class BatchOperation(Resource):
    post_item_model = api_ns_batch.model(
        "BatchItem",
        {
            "type": fields.String(
                required=True, description='Type: "episode", "movie", or "series"'
            ),
            "sonarrSeriesId": fields.Integer(description="Sonarr Series ID"),
            "sonarrEpisodeId": fields.Integer(description="Sonarr Episode ID"),
            "radarrId": fields.Integer(description="Radarr Movie ID"),
            "arr_instance_id": fields.Integer(
                description="Owning Sonarr/Radarr instance id (#156)"
            ),
        },
    )

    post_options_model = api_ns_batch.model(
        "BatchOptions",
        {
            "max_offset_seconds": fields.Integer(default=60),
            "no_fix_framerate": fields.Boolean(default=True),
            "gss": fields.Boolean(default=True),
            "force_resync": fields.Boolean(default=False),
            "output_mode": fields.String(
                description="Sync output mode: overwrite or keep_all"
            ),
            "from_lang": fields.String(
                description="Source language code for translate action"
            ),
            "to_lang": fields.String(
                description="Target language code for translate action"
            ),
            "connection_id": fields.Integer(
                description="Translate only: the id of one back end of the new translator to run every job on"
            ),
            "engine_id": fields.Integer(
                description="Translate only: the id of one engine with no back ends to run every job on"
            ),
            "plugin_id": fields.String(
                description="Plugin ID for plugin batch actions"
            ),
            "action_id": fields.String(
                description="Action ID for plugin batch actions"
            ),
            "option_id": fields.String(
                description="Optional option ID for plugin batch actions"
            ),
            "params": fields.Raw(description="Optional plugin parameter object"),
            "target_language": fields.String(
                description="Optional target language for plugin actions"
            ),
        },
    )

    post_request_model = api_ns_batch.model(
        "BatchRequest",
        {
            "items": fields.List(fields.Nested(post_item_model), required=True),
            "action": fields.String(
                required=True,
                description=f"Action: one of {', '.join(sorted(VALID_ACTIONS))}",
            ),
            "options": fields.Nested(post_options_model),
        },
    )

    post_response_model = api_ns_batch.model(
        "BatchResponse",
        {
            "queued": fields.Integer(description="Number of items processed"),
            "skipped": fields.Integer(description="Number of items skipped"),
            "errors": fields.List(fields.String(), description="Error messages"),
            **job_queued_model,
            "session": queued_job_model["session"],
        },
    )

    @authenticate
    @api_ns_batch.response(200, "Success", post_response_model)
    @api_ns_batch.response(400, "Bad Request")
    @api_ns_batch.response(401, "Not Authenticated")
    @api_ns_batch.response(
        409, "Translation unavailable: the gate refuses before queuing"
    )
    def post(self):
        """Execute a batch operation on multiple items"""
        from flask import request

        data = request.get_json()

        if not data:
            return {"error": "No data provided"}, 400

        action = data.get("action")
        if not action or action not in VALID_ACTIONS:
            return {
                "error": f"Invalid action. Must be one of: {', '.join(sorted(VALID_ACTIONS))}"
            }, 400

        items = data.get("items")
        if items is None:
            return {"error": "No items provided"}, 400

        if not isinstance(items, list):
            return {"error": "items must be a list"}, 400

        if not items:
            return {"error": "Empty items list"}, 400

        VALID_ITEM_KEYS = {
            "type",
            "sonarrSeriesId",
            "sonarrEpisodeId",
            "radarrId",
            "sportsEventId",
            "sportsLeagueId",
            "sourceItemId",
            "arr_instance_id",
        }
        # 'sports' names an event, as it does everywhere else in the sports
        # code, and 'sportsLeague' names a league the way 'series' names a show.
        VALID_TYPES = {"episode", "movie", "series", "sports", "sportsLeague", "source"}

        sanitized_items = []
        for item in items:
            if not isinstance(item, dict) or item.get("type") not in VALID_TYPES:
                continue
            sanitized_items.append(
                {k: v for k, v in item.items() if k in VALID_ITEM_KEYS}
            )
        items = sanitized_items

        if not items:
            return {"error": "No valid items after sanitization"}, 400

        # A translate batch refuses before it queues anything: without the gate
        # a switched-off or half-configured translator turned one request into
        # one doomed job per item.
        if action == "translate":
            options = data.get("options") or {}
            picks = {}
            for name in ("connection_id", "engine_id"):
                value = options.get(name) if isinstance(options, dict) else None
                if value is not None and (
                    isinstance(value, bool) or not isinstance(value, int)
                ):
                    return {"error": f"{name} must be a whole number"}, 400
                picks[name] = value
            try:
                pin = pin_value(**picks)
            except ValueError as exc:
                return {"error": str(exc)}, 400
            availability = (
                translation_available(pin=pin)
                if pin is not None
                else translation_available()
            )
            if not availability.available:
                return {"error": availability.reason}, 409

        if action in ("post_process", "plugin_action", "workflow"):
            raw_opts = data.get("options")
            if raw_opts is not None and not isinstance(raw_opts, dict):
                return {"error": "options must be an object."}, 400
            opts = raw_opts if isinstance(raw_opts, dict) else {}
            if not str(opts.get("plugin_id") or "").strip():
                return {"error": "options.plugin_id is required."}, 400
            if opts.get("params") is not None and not isinstance(
                opts.get("params"), dict
            ):
                return {"error": "options.params must be an object."}, 400

        # Use Sportarr off leaves the instance rows enabled, so the Sports
        # pages could still queue work here. The sports rows are dropped and
        # the rest of the batch runs; a batch of only sports rows is refused
        # the way the sports routes refuse.
        skipped, errors = 0, []
        try:
            require_sports_enabled()
        except ValueError as exc:
            kept = [
                item for item in items if item["type"] not in ("sports", "sportsLeague")
            ]
            if not kept:
                return {"error": str(exc)}, 400
            if len(kept) < len(items):
                skipped, errors = len(items) - len(kept), [str(exc)]
            items = kept

        MAX_BATCH_SIZE = 10000

        if len(items) > MAX_BATCH_SIZE:
            return {"error": f"Batch size exceeds maximum of {MAX_BATCH_SIZE}"}, 400

        options = data.get("options", {})

        label = ACTION_LABELS.get(action, f"Batch {action}")
        job_name = f"{label} ({len(items)} items)"

        # One OCR job at a time, this request's own included: the check and
        # the queueing are one step, so two requests cannot both find the
        # queue empty and queue two runs where one slot exists.
        queue_lock = nullcontext()
        if action == "ocr":
            from subtitles.tools.embedded_ocr import (
                BUSY,
                ocr_job_waiting_or_running,
                ocr_queue_lock,
            )

            queue_lock = ocr_queue_lock()
        with queue_lock:
            if action == "ocr" and ocr_job_waiting_or_running():
                return {"error": BUSY}, 409
            job_id = jobs_queue.feed_jobs_pending_queue(
                job_name=job_name,
                module="subtitles.mass_operations",
                func="mass_batch_operation",
                kwargs={
                    "items": items,
                    "action": action,
                    "options": options,
                },
                is_progress=True,
                return_existing=True,
            )

        return {
            "queued": len(items),
            "skipped": skipped,
            "errors": errors,
            **queued_job_response(job_id or None),
        }, 200


def get_upgradable_media_ids():
    """Return sets of radarrIds and sonarrSeriesIds that have upgradable subtitles.

    Uses the same latest-row-per-video/language logic as upgrade.py to avoid
    false positives from old history entries that have already been superseded.
    """
    if not settings.general.upgrade_subs:
        return {
            "movies": [],
            "series": [],
            "sports": [],
            "movieKeys": [],
            "seriesKeys": [],
            "sportsKeys": [],
        }

    from subtitles.upgrade import (
        get_queries_condition_parameters,
        latest_row_actions,
        newer_embedded_source,
        _ai_translated_subtitles_are_upgrade_candidates,
        _manually_pinned_rows,
    )

    from subtitles.translation_origin import GENERATED_SUBTITLE_PROVIDERS

    minimum_timestamp, query_actions = get_queries_condition_parameters()
    # With a valid AI translated penalty the upgrade jobs take an AI translated
    # row whatever its score, so the markers have to as well.
    allow_high_score_ai = _ai_translated_subtitles_are_upgrade_candidates()

    # Movies: only consider the latest eligible history row per (video_path, language)
    max_movie_ts = (
        select(
            TableHistoryMovie.video_path,
            TableHistoryMovie.language,
            func.max(TableHistoryMovie.timestamp).label("timestamp"),
        )
        .where(TableHistoryMovie.action.in_(latest_row_actions(query_actions)))
        .group_by(TableHistoryMovie.video_path, TableHistoryMovie.language)
        .distinct()
        .subquery()
    )
    movie_score_conditions = [
        and_(TableHistoryMovie.score.is_(None), TableHistoryMovie.action == 6),
        TableHistoryMovie.score < TableHistoryMovie.score_out_of - 3,
    ]
    if allow_high_score_ai:
        movie_score_conditions.append(
            and_(
                TableHistoryMovie.action != 6,
                or_(
                    TableHistoryMovie.provider.is_(None),
                    func.lower(TableHistoryMovie.provider).notin_(
                        GENERATED_SUBTITLE_PROVIDERS
                    ),
                ),
                or_(
                    TableHistoryMovie.ai_translated.is_(True),
                    TableHistoryMovie.machine_translated.is_(True),
                ),
            )
        )

    movie_rows = database.execute(
        select(
            TableHistoryMovie.id,
            TableHistoryMovie.radarrId,
            TableHistoryMovie.arr_instance_id,
            TableHistoryMovie.video_path,
            TableHistoryMovie.language,
            TableHistoryMovie.subtitles_path,
            TableHistoryMovie.timestamp,
        )
        .join(
            TableMovies,
            onclause=and_(
                TableHistoryMovie.radarrId == TableMovies.radarrId,
                TableHistoryMovie.arr_instance_id == TableMovies.arr_instance_id,
            ),
        )
        .join(
            max_movie_ts,
            onclause=and_(
                TableHistoryMovie.video_path == max_movie_ts.c.video_path,
                TableHistoryMovie.language == max_movie_ts.c.language,
                TableHistoryMovie.timestamp == max_movie_ts.c.timestamp,
            ),
        )
        .where(
            and_(
                TableHistoryMovie.action.in_(query_actions),
                TableHistoryMovie.timestamp > minimum_timestamp,
                ~newer_embedded_source(TableHistoryMovie),
                or_(*movie_score_conditions),
            )
        )
    ).all()
    # A candidate the user pinned a score on is not offered to the upgrade job,
    # so the marker leaves it out too.
    pinned_movie_ids = _manually_pinned_rows(TableHistoryMovie, movie_rows)
    movie_results = list(
        {
            (r.radarrId, r.arr_instance_id): r
            for r in movie_rows
            if r.id not in pinned_movie_ids
        }.values()
    )
    movie_ids = [r.radarrId for r in movie_results]
    movie_keys = [
        {"radarrId": r.radarrId, "arr_instance_id": r.arr_instance_id}
        for r in movie_results
    ]

    # Series: only consider the latest eligible history row per (video_path, language)
    max_episode_ts = (
        select(
            TableHistory.video_path,
            TableHistory.language,
            func.max(TableHistory.timestamp).label("timestamp"),
        )
        .where(TableHistory.action.in_(latest_row_actions(query_actions)))
        .group_by(TableHistory.video_path, TableHistory.language)
        .distinct()
        .subquery()
    )
    episode_score_conditions = [
        and_(TableHistory.score.is_(None), TableHistory.action == 6),
        TableHistory.score < TableHistory.score_out_of - 3,
    ]
    if allow_high_score_ai:
        episode_score_conditions.append(
            and_(
                TableHistory.action != 6,
                or_(
                    TableHistory.provider.is_(None),
                    func.lower(TableHistory.provider).notin_(
                        GENERATED_SUBTITLE_PROVIDERS
                    ),
                ),
                or_(
                    TableHistory.ai_translated.is_(True),
                    TableHistory.machine_translated.is_(True),
                ),
            )
        )

    episode_rows = database.execute(
        select(
            TableHistory.id,
            TableHistory.sonarrSeriesId,
            TableHistory.arr_instance_id,
            TableHistory.video_path,
            TableHistory.language,
            TableHistory.subtitles_path,
            TableHistory.timestamp,
        )
        .join(
            TableEpisodes,
            onclause=and_(
                TableHistory.sonarrEpisodeId == TableEpisodes.sonarrEpisodeId,
                TableHistory.arr_instance_id == TableEpisodes.arr_instance_id,
            ),
        )
        .join(
            max_episode_ts,
            onclause=and_(
                TableHistory.video_path == max_episode_ts.c.video_path,
                TableHistory.language == max_episode_ts.c.language,
                TableHistory.timestamp == max_episode_ts.c.timestamp,
            ),
        )
        .where(
            and_(
                TableHistory.action.in_(query_actions),
                TableHistory.timestamp > minimum_timestamp,
                ~newer_embedded_source(TableHistory),
                or_(*episode_score_conditions),
            )
        )
    ).all()
    # The same pin rule as the movies above.
    pinned_episode_ids = _manually_pinned_rows(TableHistory, episode_rows)
    series_results = list(
        {
            (r.sonarrSeriesId, r.arr_instance_id): r
            for r in episode_rows
            if r.id not in pinned_episode_ids
        }.values()
    )
    series_ids = [r.sonarrSeriesId for r in series_results]
    series_keys = [
        {"sonarrSeriesId": r.sonarrSeriesId, "arr_instance_id": r.arr_instance_id}
        for r in series_results
    ]

    # Sports, keyed on the league the way series are keyed on the show: the
    # library page marks a league, and its rows are events. Same latest-row
    # logic, restricted to enabled sportarr owners, and the same score rule.
    sports_score_condition = (
        func.coalesce(TableHistorySports.score, 0)
        < func.coalesce(TableHistorySports.score_out_of, 180) - 3
    )
    if allow_high_score_ai:
        sports_score_condition = or_(
            sports_score_condition,
            and_(
                TableHistorySports.action != 6,
                or_(
                    TableHistorySports.provider.is_(None),
                    func.lower(TableHistorySports.provider).notin_(
                        GENERATED_SUBTITLE_PROVIDERS
                    ),
                ),
                or_(
                    TableHistorySports.ai_translated.is_(True),
                    TableHistorySports.machine_translated.is_(True),
                ),
            ),
        )
    latest_sports = select(
        TableHistorySports.id,
        func.row_number()
        .over(
            partition_by=(
                TableHistorySports.event_id,
                TableHistorySports.arr_instance_id,
                TableHistorySports.language,
            ),
            order_by=(
                TableHistorySports.timestamp.desc(),
                TableHistorySports.id.desc(),
            ),
        )
        .label("position"),
    ).subquery()

    sports_results = (
        database.execute(
            select(TableSportsEvents.league_id, TableSportsEvents.arr_instance_id)
            .distinct()
            .select_from(TableHistorySports)
            .join(
                TableSportsEvents,
                onclause=and_(
                    TableHistorySports.event_id == TableSportsEvents.id,
                    TableHistorySports.arr_instance_id
                    == TableSportsEvents.arr_instance_id,
                ),
            )
            .join(
                TableArrInstances,
                onclause=and_(
                    TableSportsEvents.arr_instance_id == TableArrInstances.id,
                    TableArrInstances.kind == "sportarr",
                    TableArrInstances.enabled == 1,
                ),
            )
            .join(
                latest_sports,
                onclause=and_(
                    TableHistorySports.id == latest_sports.c.id,
                    latest_sports.c.position == 1,
                ),
            )
            .where(
                and_(
                    TableHistorySports.action.in_(query_actions),
                    TableHistorySports.timestamp > minimum_timestamp,
                    or_(
                        TableHistorySports.score.is_not(None),
                        TableHistorySports.action == 6,
                    ),
                    sports_score_condition,
                )
            )
        ).all()
        if settings.general.use_sportarr
        else []
    )
    sports_ids = [r.league_id for r in sports_results]
    sports_keys = [
        {"sportsLeagueId": r.league_id, "arr_instance_id": r.arr_instance_id}
        for r in sports_results
    ]

    return {
        "movies": movie_ids,
        "series": series_ids,
        "sports": sports_ids,
        "movieKeys": movie_keys,
        "seriesKeys": series_keys,
        "sportsKeys": sports_keys,
    }


@api_ns_batch.route("subtitles/upgradable")
class UpgradableMedia(Resource):
    @authenticate
    def get(self):
        """Return movie and series IDs that have upgradable subtitles"""
        return get_upgradable_media_ids(), 200
