# coding=utf-8
"""Generic, vendor-agnostic metadata-refiner plugin hook (`metadata_refiner.v1`).

Runs ahead of built-in remote refiners (`anidb`, `anilist`). Completely inert
when no active, enabled extension plugin declares `provides: ["metadata_refiner.v1"]`,
bounded by a strict timeout, and strictly fail-open so errors never stall searches.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Mapping

logger = logging.getLogger(__name__)

METADATA_REFINER_CAPABILITY = "metadata_refiner.v1"
PLUGIN_REFINER_TIMEOUT_SECONDS = 3.0

_IMDB_ID_RE = re.compile(r"^tt\d{5,12}$")

_POSITIVE_INT_FIELDS = frozenset(
    {
        "series_anidb_id",
        "series_anidb_episode_id",
        "series_anidb_episode_no",
        "absolute_episode",
        "tvdb_id",
        "tmdb_id",
    }
)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            num = int(text)
            return num if num > 0 else None
    return None


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return None


def _active_metadata_refiner_plugins() -> list[tuple[str, bool]]:
    """Return ``(plugin_id, allow_network)`` for active plugins providing ``metadata_refiner.v1``."""
    try:
        from provider_hub import plugin_host
        from provider_hub.traits import is_installation_active_and_enabled
    except Exception:
        return []

    try:
        rows = plugin_host.load_installations()
    except Exception:
        logger.debug(
            "Could not load plugin installations for metadata refinement", exc_info=True
        )
        return []

    plugins: list[tuple[str, bool]] = []
    for pid, row in (rows or {}).items():
        if not isinstance(pid, str) or not pid or not isinstance(row, Mapping):
            continue
        if not is_installation_active_and_enabled(pid, row):
            continue
        manifest = row.get("manifest")
        if not isinstance(manifest, Mapping):
            continue
        provides = manifest.get("provides")
        if (
            isinstance(provides, (list, tuple))
            and METADATA_REFINER_CAPABILITY in provides
        ):
            perms = manifest.get("permissions")
            allow_network = isinstance(perms, (list, tuple)) and "network" in perms
            plugins.append((pid, allow_network))
    return sorted(plugins, key=lambda item: item[0])


def _sanitize_identifiers(raw: Any) -> dict[str, Any]:
    """Strictly allowlist and type-validate identifier fields returned by a plugin."""
    if not isinstance(raw, Mapping):
        return {}
    clean: dict[str, Any] = {}
    for key in _POSITIVE_INT_FIELDS:
        if key in raw:
            val = _positive_int(raw.get(key))
            if val is not None:
                clean[key] = val
    if "series_anidb_season_episode_offset" in raw:
        off = _non_negative_int(raw.get("series_anidb_season_episode_offset"))
        if off is not None:
            clean["series_anidb_season_episode_offset"] = off
    if "imdb_id" in raw:
        imdb_raw = raw.get("imdb_id")
        if isinstance(imdb_raw, str):
            imdb_str = imdb_raw.strip()
            if _IMDB_ID_RE.match(imdb_str):
                clean["imdb_id"] = imdb_str
    return clean


def _apply_identifiers(video: Any, identifiers: Mapping[str, Any]) -> bool:
    """Apply validated allowlisted identifiers onto *video* without overwriting core IDs."""
    applied = False
    if "series_anidb_id" in identifiers:
        val = identifiers["series_anidb_id"]
        video.series_anidb_id = val
        video.series_anidb_series_id = val
        applied = True
    if "series_anidb_episode_id" in identifiers:
        video.series_anidb_episode_id = identifiers["series_anidb_episode_id"]
        applied = True
    if "series_anidb_episode_no" in identifiers:
        video.series_anidb_episode_no = identifiers["series_anidb_episode_no"]
        applied = True
    if "series_anidb_season_episode_offset" in identifiers:
        video.series_anidb_season_episode_offset = identifiers[
            "series_anidb_season_episode_offset"
        ]
        applied = True
    if "absolute_episode" in identifiers:
        video.absolute_episode = identifiers["absolute_episode"]
        applied = True

    is_episode = hasattr(video, "series")
    if (
        "tvdb_id" in identifiers
        and not getattr(video, "series_tvdb_id", None)
        and not getattr(video, "tvdb_id", None)
    ):
        if is_episode:
            video.series_tvdb_id = identifiers["tvdb_id"]
        else:
            video.tvdb_id = identifiers["tvdb_id"]
        applied = True
    if "tmdb_id" in identifiers:
        if is_episode:
            if not getattr(video, "series_tmdb_id", None):
                video.series_tmdb_id = identifiers["tmdb_id"]
                applied = True
        elif not getattr(video, "tmdb_id", None):
            video.tmdb_id = identifiers["tmdb_id"]
            applied = True
    if "imdb_id" in identifiers:
        if is_episode:
            if not getattr(video, "series_imdb_id", None):
                video.series_imdb_id = identifiers["imdb_id"]
                applied = True
        elif not getattr(video, "imdb_id", None):
            video.imdb_id = identifiers["imdb_id"]
            applied = True
    return applied


def _build_media_payload(path: str, video: Any) -> dict[str, Any]:
    is_episode = hasattr(video, "episode") or hasattr(video, "series")
    media_type = "episode" if is_episode else "movie"
    norm_path = str(path or getattr(video, "original_path", "") or "")
    filename = os.path.basename(norm_path.replace("\\", "/")) if norm_path else ""
    season = getattr(video, "season", None)
    episode = getattr(video, "episode", None)
    return {
        "media_type": media_type,
        "path": norm_path,
        "filename": filename,
        "title": getattr(video, "series", None) or getattr(video, "title", None) or "",
        "season": season
        if isinstance(season, int) and not isinstance(season, bool)
        else None,
        "episode": episode
        if isinstance(episode, int) and not isinstance(episode, bool)
        else None,
        "tvdb_id": _positive_int(
            getattr(video, "series_tvdb_id", None) or getattr(video, "tvdb_id", None)
        ),
        "tmdb_id": _positive_int(
            getattr(video, "series_tmdb_id", None) or getattr(video, "tmdb_id", None)
        ),
        "imdb_id": getattr(video, "series_imdb_id", None)
        or getattr(video, "imdb_id", None),
    }


def _invoke_plugin_refiner(
    plugin_id: str,
    media_payload: dict[str, Any],
    *,
    allow_network: bool = True,
) -> dict[str, Any] | None:
    from provider_hub import plugin_host

    ctx, cfg, secrets = plugin_host.optional_context_config(plugin_id)
    if ctx is not None and getattr(ctx, "page", None) is not None:
        call_secrets = plugin_host._secrets_for(ctx, cfg, secrets)
        endpoint_hint = plugin_host._origin_hint(ctx, cfg)
    else:
        call_secrets = secrets
        endpoint_hint = None
    response = plugin_host.call_plugin(
        plugin_id,
        "run",
        {
            "request": {
                "op": "refine",
                "config": cfg or {},
                "media": media_payload,
            }
        },
        secrets=call_secrets or None,
        endpoint_hint=endpoint_hint,
        timeout=PLUGIN_REFINER_TIMEOUT_SECONDS,
        network=allow_network,
        allow_video_path_from_params=False,
    )
    return response if isinstance(response, dict) else None


def refine_from_plugins(path: str, video: Any) -> None:
    """Query active ``metadata_refiner.v1`` plugins and apply allowlisted IDs to *video*."""
    plugins = _active_metadata_refiner_plugins()
    if not plugins:
        return

    media_payload = _build_media_payload(path, video)
    for plugin_id, allow_network in plugins:
        try:
            response = _invoke_plugin_refiner(
                plugin_id,
                media_payload,
                allow_network=allow_network,
            )
        except Exception:
            logger.debug(
                "Metadata refiner plugin %s failed or timed out; continuing fail-open",
                plugin_id,
                exc_info=True,
            )
            continue
        if not isinstance(response, Mapping) or not response.get("ok"):
            continue
        identifiers = _sanitize_identifiers(response.get("identifiers"))
        if identifiers and _apply_identifiers(video, identifiers):
            logger.debug(
                "Metadata refiner plugin %s supplied identifiers %s for %s",
                plugin_id,
                sorted(identifiers.keys()),
                media_payload.get("filename") or path,
            )
            if getattr(video, "series_anidb_id", None) is not None:
                break
