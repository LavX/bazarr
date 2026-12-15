# coding=utf-8

import ast
import json
import os

from flask import request
from flask_restx import Namespace, Resource, marshal
import sqlalchemy as sa

from media_sources import identify, overrides, repository, service
from media_sources.db import handle
from media_sources.history_rows import group_history, source_history_fields
from media_sources.indexer import effective_profile_id
from media_sources.service import SourceError

from ..queued_job import queued_job_response
from ..utils import authenticate

api_ns_sources_groups = Namespace(
    "sources_groups", description="Groups of media source items"
)


def _group_path(row):
    if row.group_key and os.path.isabs(row.group_key):
        return row.group_key
    if (row.group_key or "").startswith("server:"):
        paths = [
            p
            for p in handle()
            .execute(
                sa.select(repository.Items.c.path).where(
                    repository.group_item_scope(row.id)
                )
            )
            .scalars()
            .all()
            if isinstance(p, str) and os.path.isabs(p)
        ]
        if paths:
            parents = [os.path.dirname(p) for p in paths]
            common = parents[0] if len(parents) == 1 else os.path.commonpath(parents)
            if os.path.isabs(common) and os.path.dirname(common) != common:
                return common
    return None


def _parse_list(text):
    if not text:
        return []
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return []
    return value if isinstance(value, list) else []


def _extract_audio_names(rows):
    audios = []
    seen = set()
    for item in rows:
        for entry in _parse_list(item.audio_language):
            name = entry.get("name") if isinstance(entry, dict) else entry
            text = str(name) if name else ""
            if text and text not in seen:
                seen.add(text)
                audios.append(text)
    return audios


def _group_summary(row):
    is_league = row.kind == "league"
    file_key = "event_file_count" if is_league else "episode_file_count"
    missing_key = "event_missing_count" if is_league else "episode_missing_count"
    items_table = repository.Items
    if items_table is None:
        return {
            file_key: 0,
            missing_key: 0,
            "audio_language": [],
        }
    items = items_table.c
    item_kind = "sports_event" if is_league else "episode"
    rows = (
        handle()
        .execute(
            sa.select(
                items.audio_language,
                items.missing_subtitles,
                items.arr_shadow,
                items.monitored,
            ).where(
                repository.group_item_scope(row.id),
                items.source_id == row.source_id,
                items.library_id == row.library_id,
                items.kind == item_kind,
                items.server_missing == 0,
            )
        )
        .all()
    )
    missing_count = sum(
        len(_parse_list(item.missing_subtitles))
        for item in rows
        if not item.arr_shadow and item.monitored
    )
    return {
        file_key: len(rows),
        missing_key: missing_count,
        "audio_language": _extract_audio_names(rows),
    }


def group_to_dict(row):
    library = repository.get_library(row.library_id)
    if library is not None and library.source_id != row.source_id:
        library = None
    summary = _group_summary(row) if row.kind in ("show", "league") else {}
    return {
        "id": row.id,
        "source_id": row.source_id,
        "library_id": row.library_id,
        "kind": row.kind,
        "title": row.title,
        "parsed_title": row.parsed_title,
        "year": row.year,
        "poster": row.poster,
        "imdb_id": row.imdb_id,
        "tmdb_id": row.tmdb_id,
        "tvdb_id": row.tvdb_id,
        "identity_source": row.identity_source,
        "identity_state": row.identity_state,
        "identity_candidates": identify.candidates_from_json(row.identity_candidates),
        "identify_pending": bool(row.identify_pending),
        "profile_id": row.profile_id,
        "monitored": bool(row.monitored),
        "whisper_fallback": getattr(row, "whisper_fallback", None),
        "effective_whisper_fallback": service.resolve_source_group_whisper_fallback(
            row
        ),
        "resolution_note": row.resolution_note,
        "effective_profile_id": effective_profile_id(row, library=library),
        "path": _group_path(row),
        **summary,
    }


@api_ns_sources_groups.route("sources/groups/<int:group_id>")
class SourceGroup(Resource):
    @authenticate
    @api_ns_sources_groups.response(404, "No such group")
    def get(self, group_id):
        """Get a source group and its identity"""
        row = repository.get_group(group_id)
        kind = request.args.get("kind")
        if row is None or (kind is not None and row.kind != kind):
            return {"error": "not_found"}, 404
        return group_to_dict(row)

    @authenticate
    @api_ns_sources_groups.response(
        400, "Invalid identity correction or language profile"
    )
    @api_ns_sources_groups.response(404, "No such group")
    @api_ns_sources_groups.response(409, "The match candidates changed while editing")
    def patch(self, group_id):
        """Correct a source group's identity or change its language profile"""
        body = request.get_json(silent=True)
        kind = request.args.get("kind")
        try:
            if isinstance(body, dict) and "profile_id" in body:
                row = service.update_group_profile(group_id, body, expected_kind=kind)
            elif isinstance(body, dict) and "whisper_fallback" in body:
                row = service.update_group_whisper_fallback(
                    group_id, body, expected_kind=kind
                )
            else:
                row = overrides.override_identity(
                    group_id, body, group=True, expected_kind=kind
                )
        except SourceError as error:
            return {"error": error.code, "message": str(error)}, error.status
        return group_to_dict(row)


@api_ns_sources_groups.route("sources/groups/<int:group_id>/search")
class SourceGroupSearch(Resource):
    @authenticate
    @api_ns_sources_groups.response(202, "The search was queued as a job")
    @api_ns_sources_groups.response(404, "No such show")
    @api_ns_sources_groups.response(409, "The source or library is disabled")
    def post(self, group_id):
        """Search eligible missing subtitles within this source show."""
        try:
            return queued_job_response(
                service.queue_group_search(group_id) or None
            ), 202
        except SourceError as error:
            return {"error": error.code, "message": str(error)}, error.status


@api_ns_sources_groups.route("sources/groups/<int:group_id>/items")
class SourceLeagueItems(Resource):
    @authenticate
    def get(self, group_id):
        """Return the source league's events, with dated events first."""
        from .items import _item_detail

        group = repository.get_group(group_id)
        if group is None or group.kind != "league":
            return {"error": "not_found"}, 404
        library = repository.get_library(group.library_id)
        items = repository.Items
        rows = handle().execute(
            sa.select(items)
            .where(
                items.c.group_id == group_id,
                items.c.source_id == group.source_id,
                items.c.library_id == group.library_id,
                items.c.kind == "sports_event",
            )
            .order_by(
                items.c.event_date.asc().nulls_last(),
                items.c.season.asc().nulls_last(),
                items.c.episode.asc().nulls_last(),
                items.c.part_number,
                items.c.id,
            )
        )
        data = [_item_detail(item, group, library) for item in rows]
        return {"data": data, "total": len(data)}


@api_ns_sources_groups.route("sources/groups/<int:group_id>/history")
class SourceGroupHistory(Resource):
    @authenticate
    @api_ns_sources_groups.response(404, "No such group")
    def get(self, group_id):
        """Return subtitle history for all live items in a source show or league."""
        group = repository.get_group(group_id)
        kind = request.args.get("kind")
        if (
            group is None
            or group.kind not in ("show", "league")
            or (kind is not None and group.kind != kind)
        ):
            return {"error": "not_found"}, 404
        result = group_history(handle(), group, include_embedded=True)
        return {
            "data": marshal(result["data"], source_history_fields),
            "total": result["total"],
        }
