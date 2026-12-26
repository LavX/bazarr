# coding=utf-8
"""Fill a provider video from a source item's context instead of from the arr tables.

The registered database, ffprobe and arr-history refiners look the file up in the arr tables by path, so for an
item an arr also holds they would read the arr row. The source arm of ``get_video`` skips them and applies this.
"""

import os

from subliminal import Episode, Movie
from subliminal_patch.utils import sanitize

from subtitles.refiners.ffprobe import refine_from_metadata

from . import repository
from .analysis import cached_metadata, local_stat, streams
from .context import SourceItemContext


def _alternative_key(title: str) -> str:
    sanitized = sanitize(title)
    if sanitized:
        return sanitized.casefold()
    return " ".join(title.split()).casefold()


def _iter_titles(value):
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _merge_alternatives(primary, existing, candidates) -> list[str]:
    """Return a fresh deduplicated list of alternative titles distinct from ``primary``."""
    seen: set[str] = set()
    if isinstance(primary, str):
        primary_clean = primary.strip()
        if primary_clean:
            seen.add(_alternative_key(primary_clean))
    prior = (
        (existing,)
        if isinstance(existing, str)
        else (existing if existing is not None else ())
    )
    merged: list[str] = []
    for raw in (*prior, *candidates):
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = _alternative_key(cleaned)
        if key in seen:
            continue
        seen.add(key)
        merged.append(cleaned)
    return merged


def refine_from_source(path, video, source: SourceItemContext):
    """Apply confirmed source identities and fill gaps with the scanner's parse."""
    authoritative = source.identity_source in ("user", "media_server", "tmdb")
    if isinstance(video, Episode):
        guessed_series = video.series
        if source.group_title:
            video.series = source.group_title
        video.alternative_series = _merge_alternatives(
            video.series,
            getattr(video, "alternative_series", None),
            (
                source.group_original_title,
                *_iter_titles(source.group_alternative_titles),
                source.group_parsed_title,
                source.parsed_title,
                guessed_series,
            ),
        )
        # An unresolved or multi-episode parse has no single episode number.
        video.season = source.season
        video.episode = source.episode
        video.title = source.title
        if authoritative and source.year:
            video.year = source.year
        elif source.series_year and (
            source.series_identity_source != "filename" or not video.year
        ):
            video.year = source.series_year
        elif not video.year:
            video.year = source.year
        if source.tvdb_id or authoritative:
            video.tvdb_id = source.tvdb_id
        if source.imdb_id or authoritative:
            video.imdb_id = source.imdb_id
        if source.tmdb_id or authoritative:
            video.tmdb_id = int(source.tmdb_id) if source.tmdb_id else None
        if source.series_tvdb_id:
            video.series_tvdb_id = int(source.series_tvdb_id)
        if source.series_imdb_id:
            video.series_imdb_id = source.series_imdb_id
        if source.series_tmdb_id:
            video.series_tmdb_id = int(source.series_tmdb_id)
    elif isinstance(video, Movie):
        if source.kind == "sports_event":
            # What get_sports_video does: the event's own title and year, never a movie id.
            video.title = source.title
            video.year = source.year
            video.imdb_id = None
            video.tmdb_id = None
            try:
                video.size = os.path.getsize(path)
            except OSError:
                pass
        else:
            guessed_title = video.title
            video.title = source.title
            video.alternative_titles = _merge_alternatives(
                video.title,
                getattr(video, "alternative_titles", None),
                (
                    source.original_title,
                    *_iter_titles(source.alternative_titles),
                    source.parsed_title,
                    guessed_title,
                ),
            )
            if source.year and (authoritative or not video.year):
                video.year = source.year
            if source.imdb_id or authoritative:
                video.imdb_id = source.imdb_id
            if source.tmdb_id or authoritative:
                video.tmdb_id = int(source.tmdb_id) if source.tmdb_id else None
    stat = local_stat(path)
    if stat is not None:
        item = repository.get_item(source.item_id)
        if item is not None and item.path == path:
            data = cached_metadata(item, stat)
            refine_from_metadata(video, data)
            duration = streams(data).get("duration")
            if duration is not None:
                video.duration = (
                    duration.total_seconds()
                    if hasattr(duration, "total_seconds")
                    else duration
                )
    return video
