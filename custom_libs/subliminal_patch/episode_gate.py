# coding=utf-8
"""Pre-scoring wrong-episode candidate gate for TV and anime searches.

Rejects subtitle candidates whose explicit structured metadata or release
description unambiguously names a different season or episode than the target
video before scoring runs. Biased toward zero false rejections:

- Movies, sports events (missing season/episode), and generated fallback
  providers (whisperai, autotranslate) are never filtered.
- Candidates with no explicit season or episode tokens pass through to normal
  scoring.
- Multi-episode packs (e.g. S01E01E02, S01E01-E03) match any contained episode.
- Multi-line or multi-release descriptions pass if any parseable entry matches
  the target episode, and reject only when explicit season/episode info is
  present and zero entries match.
- Anime absolute numbering (AniDB offset / episode number / absolute_episode)
  and Season 0 specials are handled explicitly without false rejections.
"""

from __future__ import annotations

import logging
import re

from guessit import guessit
from subliminal.video import Episode

logger = logging.getLogger(__name__)

_GENERATED_PROVIDERS = frozenset({"whisperai", "autotranslate"})
_SEGMENT_SPLIT_RE = re.compile(r"[\r\n;,]+")


def _is_concrete_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_int_set(value) -> set[int]:
    """Extract a set of non-negative integers from a scalar or iterable."""
    if value is None or isinstance(value, bool):
        return set()
    if isinstance(value, int):
        return {value} if value >= 0 else set()
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return {int(text)}
        return set()
    if isinstance(value, (list, tuple, set, frozenset)):
        found: set[int] = set()
        for item in value:
            found.update(_extract_int_set(item))
        return found
    return set()


def _is_generated_provider(provider_name: str | None) -> bool:
    if not provider_name:
        return False
    if provider_name in _GENERATED_PROVIDERS:
        return True
    try:
        from provider_hub.traits import is_generated_subtitle_provider

        return bool(is_generated_subtitle_provider(provider_name))
    except Exception:
        return False


def _allowed_absolute_episodes(video) -> set[int]:
    """Return known positive absolute episode numbers for an anime video."""
    allowed: set[int] = set()
    for attr in ("absolute_episode", "series_anidb_episode_no"):
        raw = getattr(video, attr, None)
        if _is_concrete_int(raw) and raw > 0:
            allowed.add(raw)
        elif isinstance(raw, str) and raw.strip().isdigit():
            parsed = int(raw.strip())
            if parsed > 0:
                allowed.add(parsed)

    offset = getattr(video, "series_anidb_season_episode_offset", None)
    if _is_concrete_int(offset) and offset > 0 and _is_concrete_int(video.episode):
        candidate = video.episode + offset
        if candidate > 0:
            allowed.add(candidate)
    return allowed


def _is_anime_video(video, allowed_abs: set[int]) -> bool:
    if allowed_abs:
        return True
    if getattr(video, "is_anime", False):
        return True
    if getattr(video, "series_anidb_id", None) or getattr(
        video, "series_anidb_series_id", None
    ):
        return True
    return False


def _pair_matches_video(
    parsed_seasons: set[int],
    parsed_episodes: set[int],
    video: Episode,
    allowed_abs: set[int],
    is_anime: bool,
) -> bool:
    target_season = video.season
    target_episode = video.episode

    # Season 0 specials: reject explicit non-zero seasons or explicit S00Exx
    # mismatches, but fail open on seasonless OVA/special numbering.
    if target_season == 0:
        if parsed_seasons:
            if 0 not in parsed_seasons:
                return False
            if parsed_episodes and target_episode not in parsed_episodes:
                return False
            return True
        return True

    # Standard TV match (supports multi-episode lists and season packs).
    season_ok = (not parsed_seasons) or (target_season in parsed_seasons)
    episode_ok = (not parsed_episodes) or (target_episode in parsed_episodes)
    if season_ok and episode_ok:
        return True

    # Anime absolute episode numbering: matches when release omits season or
    # reports season 1 with the absolute episode number.
    if (
        parsed_episodes
        and allowed_abs
        and (not parsed_seasons or parsed_seasons == {1})
        and (parsed_episodes & allowed_abs)
    ):
        return True

    # Unrefined anime on Season 2+: if AniDB offset is unknown, do not reject
    # seasonless higher episode numbers that may be absolute numbering.
    if (
        is_anime
        and not allowed_abs
        and target_season > 1
        and not parsed_seasons
        and parsed_episodes
        and max(parsed_episodes) > target_episode
    ):
        return True

    return False


def _split_release_segments(text: str) -> list[str]:
    segments: list[str] = []
    for raw in _SEGMENT_SPLIT_RE.split(text):
        cleaned = raw.strip()
        if cleaned:
            segments.append(cleaned)
    return segments


def _parse_segment(segment: str) -> tuple[set[int], set[int]]:
    # Bare numeric strings (e.g. provider result IDs like "0", "2", "12345")
    # carry no explicit episode marker and must fail open rather than being
    # guessed as an episode number by guessit.
    if segment.isdigit():
        return set(), set()
    try:
        guess = guessit(segment, {"type": "episode"})
    except Exception:
        return set(), set()
    return _extract_int_set(guess.get("season")), _extract_int_set(guess.get("episode"))


def _format_parsed(seasons: set[int], episodes: set[int]) -> str:
    parts = []
    if seasons:
        parts.append("S" + "/".join(f"{s:02d}" for s in sorted(seasons)))
    if episodes:
        parts.append("E" + "/".join(f"{e:02d}" for e in sorted(episodes)))
    return "".join(parts) or "unknown"


def episode_mismatch_reason(subtitle, video) -> str | None:
    """Return a short mismatch description if ``subtitle`` explicitly targets a
    different season or episode than ``video``, or ``None`` if allowed."""
    if not isinstance(video, Episode):
        return None
    if not (_is_concrete_int(video.season) and _is_concrete_int(video.episode)):
        return None
    if video.season < 0 or video.episode < 0:
        return None

    provider_name = getattr(subtitle, "provider_name", None)
    if _is_generated_provider(provider_name):
        return None

    allowed_abs = _allowed_absolute_episodes(video)
    is_anime = _is_anime_video(video, allowed_abs)
    expected = f"S{video.season:02d}E{video.episode:02d}"

    # 1. Explicit structured attributes on the subtitle candidate (if provided).
    attr_seasons = _extract_int_set(getattr(subtitle, "season", None))
    attr_episodes = _extract_int_set(getattr(subtitle, "episode", None))
    if (attr_seasons or attr_episodes) and not _pair_matches_video(
        attr_seasons, attr_episodes, video, allowed_abs, is_anime
    ):
        return (
            f"candidate metadata {_format_parsed(attr_seasons, attr_episodes)} "
            f"does not match {expected}"
        )

    # 2. Explicit season/episode tokens in release_info (or filename fallback).
    release_text = getattr(subtitle, "release_info", None)
    if not isinstance(release_text, str) or not release_text.strip():
        fallback_name = getattr(subtitle, "filename", None)
        release_text = fallback_name if isinstance(fallback_name, str) else ""

    if not release_text.strip():
        return None

    parsed_any = False
    first_mismatch: str | None = None
    for segment in _split_release_segments(release_text):
        parsed_seasons, parsed_episodes = _parse_segment(segment)
        if not parsed_seasons and not parsed_episodes:
            continue
        parsed_any = True
        if _pair_matches_video(
            parsed_seasons, parsed_episodes, video, allowed_abs, is_anime
        ):
            return None
        if first_mismatch is None:
            first_mismatch = _format_parsed(parsed_seasons, parsed_episodes)

    if parsed_any and first_mismatch is not None:
        return f"release {first_mismatch} does not match {expected}"
    return None


def is_wrong_episode_candidate(subtitle, video) -> bool:
    """Return True when ``subtitle`` explicitly targets a different episode."""
    return episode_mismatch_reason(subtitle, video) is not None
