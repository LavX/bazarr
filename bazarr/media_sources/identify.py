# coding=utf-8
"""Derive identities from filenames, source hints and TMDB metadata."""

import json
import os

from discover import metadata

from .parse import parse_episode_file, parse_movie_file, parse_show_directory
from .sports_parse import parse_sports_file, season_year


_EMPTY_IDENTITY = dict(
    identity_source="filename",
    identity_candidates=None,
    original_title=None,
    alternative_titles=None,
    tmdb_id=None,
    imdb_id=None,
    tvdb_id=None,
    external_id=None,
    poster=None,
    identify_pending=0,
)
_HEALTHY = ("available", "cached")


def _clean_title(value):
    if isinstance(value, str) and "\x00" not in value:
        cleaned = value.strip()[:500]
        return cleaned or None
    return None


def _parse_alternative_titles(value):
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return []
        value = parsed
    if not isinstance(value, (list, tuple)):
        return []
    return [cleaned for item in value if (cleaned := _clean_title(item))]


def serialize_alternative_titles(
    titles, *, primary=None, extra=(), limit=metadata.MAX_ALTERNATIVE_TITLES
):
    """Deduplicate, bound, and JSON-serialize alternative titles, excluding ``primary``."""
    seen = set()
    primary_clean = _clean_title(primary)
    if primary_clean:
        seen.add(
            _normalized(primary_clean) or " ".join(primary_clean.split()).casefold()
        )
    ordered = []
    for raw in (*_parse_alternative_titles(titles), *extra):
        cleaned = _clean_title(raw)
        if not cleaned:
            continue
        key = _normalized(cleaned) or " ".join(cleaned.split()).casefold()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(cleaned)
        if len(ordered) >= limit:
            break
    return json.dumps(ordered, ensure_ascii=False) if ordered else None


def _named(title, year):
    return dict(title=title, sort_title=title.lower(), year=str(year) if year else None)


def _normalized(value):
    try:
        return metadata.normalize_query(value)
    except ValueError:
        return None


def _from_episode_files(directory, paths):
    titles = {}
    years = set()
    for path in sorted(paths):
        episode = parse_episode_file(path, directory)
        title = episode.parsed_title
        key = _normalized(title)
        if key:
            titles.setdefault(key, title)
            if episode.year is not None:
                years.add(episode.year)
        if len(titles) > 1:
            return None, None
    title = next(iter(titles.values()), None)
    year = next(iter(years)) if len(years) == 1 else None
    return title, year


def identify_group(directory, paths=(), *, directory_key=True):
    """Seed a show from the directory first, then from agreeing episode filenames."""
    name = os.path.basename(directory.rstrip("/\\")) or directory
    parsed = parse_show_directory(name) if directory_key else None
    title = parsed.parsed_title if parsed else None
    year = parsed.year if parsed else None
    if not title:
        title, file_year = _from_episode_files(
            directory if directory_key else None, paths
        )
        year = file_year or year
    return {
        **_EMPTY_IDENTITY,
        **_named(title or name, year),
        "parsed_title": title,
        "identity_state": "parsed" if title else "unmatched",
        "identify_pending": int(bool(title)),
    }


def identify_league(directory):
    name = os.path.basename(directory.rstrip("/\\")) or directory
    return {
        **_EMPTY_IDENTITY,
        **_named(name, None),
        "parsed_title": name,
        "identity_state": "parsed",
    }


def has_provider_id(hints):
    return bool(hints and (hints.imdb_id or hints.tmdb_id or hints.tvdb_id))


def _apply_hints(values, hints):
    if not hints:
        return values
    hint_original = _clean_title(getattr(hints, "original_title", None))
    values = {**values, "external_id": hints.external_id}
    if not has_provider_id(hints):
        if hint_original is not None:
            values["original_title"] = hint_original
        return values
    title = (hints.title or "").strip() or values["title"]
    values.update(_named(title, hints.year or values.get("year")))
    values.update(
        identity_source="media_server",
        identity_state="identified",
        identity_candidates=None,
        identify_pending=0,
        original_title=hint_original,
        alternative_titles=None,
        imdb_id=hints.imdb_id,
        tmdb_id=str(hints.tmdb_id) if hints.tmdb_id else None,
        tvdb_id=hints.tvdb_id,
        poster=hints.poster,
    )
    return values


def group_hints(row, hints):
    values = dict(title=row.title, year=row.year, parsed_title=row.parsed_title)
    values = _apply_hints(values, hints)
    same_tmdb = bool(
        hints and hints.tmdb_id and getattr(row, "tmdb_id", None) == str(hints.tmdb_id)
    )
    if same_tmdb:
        if not values.get("original_title") and getattr(row, "original_title", None):
            values["original_title"] = row.original_title
        if not values.get("alternative_titles") and getattr(
            row, "alternative_titles", None
        ):
            values["alternative_titles"] = row.alternative_titles
    return values


def identify_item(
    content_kind, path, group_directory=None, group_state="parsed", hints=None
):
    """Seed an item from a filename and item-level hints."""
    if content_kind == "movie":
        parsed = parse_movie_file(path)
        values = {
            **_EMPTY_IDENTITY,
            **_named(parsed.title, parsed.year),
            "parsed_title": parsed.parsed_title,
            "identity_state": parsed.identity_state,
            "scene_name": parsed.scene_name,
            "identify_pending": int(bool(parsed.parsed_title)),
        }
        return _apply_hints(values, hints)

    if content_kind == "sports":
        parsed = parse_sports_file(path, group_directory)
        named = parsed
        if hints and hints.title:
            remote_title = hints.title.replace("/", " ").replace("\\", " ")
            named = parse_sports_file(
                os.path.join(os.path.dirname(path), remote_title + ".mkv"),
                group_directory,
            )
        event_date = (
            (hints.premiere_date if hints else None)
            or parsed.event_date
            or named.event_date
        )
        year = (
            parsed.year
            or (season_year(event_date[:4]) if event_date else None)
            or named.year
        )
        round_number = parsed.round if parsed.round is not None else named.round
        parsed_title = named.parsed_title or parsed.parsed_title
        part_number = parsed.part_number or named.part_number
        complete = event_date or (year is not None and round_number is not None)
        values = {
            **_EMPTY_IDENTITY,
            **_named(parsed_title or parsed.title, year),
            "parsed_title": parsed_title,
            "identity_state": "parsed" if parsed_title and complete else "unmatched",
            "scene_name": parsed.scene_name,
            "season": parsed.season if parsed.season is not None else year,
            "episode": round_number,
            "event_date": event_date,
            "part_name": parsed.part_name or named.part_name,
            "part_number": part_number or 0,
        }
        if hints:
            values.update(
                external_id=hints.external_id,
                imdb_id=hints.imdb_id,
                tmdb_id=hints.tmdb_id,
                tvdb_id=hints.tvdb_id,
            )
        return values

    parsed = parse_episode_file(path, group_directory)
    values = {
        **_EMPTY_IDENTITY,
        **_named(parsed.title, parsed.year),
        "parsed_title": parsed.parsed_title,
        "episode_title": parsed.episode_title,
        "season": parsed.season,
        "episode": parsed.episode,
        "scene_name": parsed.scene_name,
    }
    values = _apply_hints(values, hints)
    if hints:
        if hints.title and hints.title.strip():
            values.update(
                _named(hints.title.strip(), hints.year or parsed.year),
                episode_title=hints.title.strip(),
            )
        for number in ("season", "episode"):
            if getattr(hints, number) is not None:
                values[number] = getattr(hints, number)
        if hints.season is not None and hints.episode is not None:
            values["identity_source"] = "media_server"
    if parsed.multi_episode and not (
        hints and hints.season is not None and hints.episode is not None
    ):
        values.update(season=None, episode=None)
    complete = values["season"] is not None and values["episode"] is not None
    values["identity_state"] = episode_state(
        group_state, complete, values["identity_source"]
    )
    return values


def episode_state(group_state, complete, source):
    if not complete or group_state == "unmatched":
        return "unmatched"
    if group_state == "ambiguous":
        return "ambiguous"
    return "identified" if source in ("media_server", "user") else "parsed"


def candidates_from_json(value):
    try:
        items = json.loads(value) if value else []
    except (ValueError, TypeError):
        return []
    return items if isinstance(items, list) else []


def _answered(payload):
    return payload["status"] in _HEALTHY and not payload.get("service_status")


def _candidate(item):
    return {
        key: item.get(key)
        for key in (
            "id",
            "title",
            "year",
            "poster_url",
            "imdb_id",
            "tvdb_id",
            "original_title",
            "original_name",
            "alternative_titles",
        )
    }


def candidate_identity(candidate, kind, *, user=False):
    lookup = metadata.movie_details if kind == "movie" else metadata.show_details
    details = lookup(str(candidate["id"]))["data"]
    item = details.get("item")
    if _answered(details) and item and item.get("id") == candidate["id"]:
        detail_fields = {
            key: value
            for key, value in _candidate(item).items()
            if value is not None
            and (key != "alternative_titles" or bool(value) or not candidate.get(key))
        }
        candidate = {**candidate, **detail_fields}
    elif not _answered(details) and not user:
        return {"identify_pending": 1}
    orig_key = "original_title" if kind == "movie" else "original_name"
    original_title = _clean_title(candidate.get(orig_key))
    alternative_titles = serialize_alternative_titles(
        candidate.get("alternative_titles"),
        primary=candidate.get("title"),
    )
    return {
        **_named(candidate["title"], candidate.get("year")),
        "identity_state": "identified",
        "identity_source": "user" if user else "tmdb",
        "identity_candidates": None,
        "identify_pending": 0,
        "original_title": original_title,
        "alternative_titles": alternative_titles,
        "tmdb_id": str(candidate["id"]),
        "imdb_id": candidate.get("imdb_id"),
        "tvdb_id": candidate.get("tvdb_id"),
        "poster": candidate.get("poster_url"),
    }


def tmdb_enrichment(kind, tmdb_id):
    """Best-effort TMDB poster, original_title and alternative_titles lookup for a known tmdb_id."""
    if not tmdb_id:
        return {}
    lookup = metadata.movie_details if kind == "movie" else metadata.show_details
    try:
        details = lookup(str(tmdb_id))["data"]
    except Exception:
        return {}
    item = details.get("item") if isinstance(details, dict) else None
    if not (_answered(details) and isinstance(item, dict)):
        return {}
    orig_key = "original_title" if kind == "movie" else "original_name"
    return {
        "poster": item.get("poster_url"),
        "title": _clean_title(item.get("title")),
        "original_title": _clean_title(item.get(orig_key)),
        "alternative_titles": serialize_alternative_titles(
            item.get("alternative_titles"), primary=None
        ),
    }


def merge_tmdb_enrichment(
    values,
    enrichment,
    *,
    current_title=None,
    existing_original=None,
    existing_alternatives=None,
):
    """Apply TMDB poster, original_title and alternative_titles without discarding media-server titles."""
    if not enrichment:
        return values
    if enrichment.get("poster") and not values.get("poster"):
        values["poster"] = enrichment["poster"]
    effective_original = values.get("original_title") or existing_original
    tmdb_original = enrichment.get("original_title")
    extra_alts = []
    if not effective_original and tmdb_original:
        values["original_title"] = tmdb_original
    elif effective_original and tmdb_original:
        eff_key = (
            _normalized(effective_original)
            or " ".join(effective_original.split()).casefold()
        )
        tmdb_key = (
            _normalized(tmdb_original) or " ".join(tmdb_original.split()).casefold()
        )
        if tmdb_key != eff_key:
            extra_alts.append(tmdb_original)
    existing_list = _parse_alternative_titles(
        values.get("alternative_titles") or existing_alternatives
    )
    tmdb_title = _clean_title(enrichment.get("title"))
    tmdb_list = _parse_alternative_titles(enrichment.get("alternative_titles"))
    if tmdb_title:
        tmdb_list = [tmdb_title, *tmdb_list]
    if tmdb_list or extra_alts:
        merged_alts = serialize_alternative_titles(
            [*tmdb_list, *existing_list],
            primary=current_title or values.get("title"),
            extra=extra_alts,
        )
        if merged_alts is not None:
            values["alternative_titles"] = merged_alts
    return values


def poster_for_tmdb(kind, tmdb_id):
    """Best-effort TMDB poster URL lookup when a media-server hint supplied tmdb_id without poster."""
    return tmdb_enrichment(kind, tmdb_id).get("poster")


def confirm_title(title, year, kind):
    """Return the changes after checking the parsed title. An outage leaves the parse intact."""
    normalized = _normalized(title)
    if not normalized:
        return {"identify_pending": 0}
    search = metadata.search_movies if kind == "movie" else metadata.search_shows
    original = "original_title" if kind == "movie" else "original_name"
    payload = search(title, for_identification=True)["data"]
    if not _answered(payload):
        return {"identify_pending": 1}
    year = int(year) if year else None
    plausible = {}
    for item in payload["items"]:
        if normalized not in (
            _normalized(item["title"]),
            _normalized(item.get(original)),
        ):
            continue
        if year is not None and (item["year"] is None or abs(item["year"] - year) > 1):
            continue
        plausible.setdefault(item["id"], _candidate(item))
    if len(plausible) == 1 and not payload.get("truncated"):
        return candidate_identity(next(iter(plausible.values())), kind)
    if len(plausible) > 1:
        return {
            "identity_state": "ambiguous",
            "identity_candidates": json.dumps(list(plausible.values())),
            "identify_pending": 0,
        }
    return {"identify_pending": 0}
