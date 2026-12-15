# coding=utf-8

import logging

from app.config import settings
from .client import JellyfinClient, _redact_secret

logger = logging.getLogger(__name__)


def _redact(text, override_secret: str = None) -> str:
    """Scrub Jellyfin api_key (saved AND any per-call override) plus any
    Token="..." form from text destined for logs or HTTP responses.

    Test Connection / Libraries previews accept unsaved override credentials.
    If those calls fail and Jellyfin reflects the submitted key into an error
    string, the override key would leak into logs unless we know about it
    here. Callers that handle override credentials must pass the override
    via `override_secret`."""
    out = str(text)
    saved = ""
    try:
        candidate = settings.jellyfin.apikey
        if isinstance(candidate, str):
            saved = candidate
    except Exception:
        pass
    if (
        isinstance(override_secret, str)
        and override_secret
        and override_secret != saved
    ):
        out = _redact_secret(out, override_secret)
    # _redact_secret also strips Token="..." form regardless of the secret.
    return _redact_secret(out, saved)


def get_jellyfin_client(
    url: str = None, apikey: str = None, verify_ssl: bool = None
) -> JellyfinClient:
    """Create a JellyfinClient from settings or explicit parameters.

    Falls back to saved settings ONLY when the argument is None ("caller
    did not provide an override"). An explicit empty string is treated as
    invalid input, NOT as "use saved", so a user clearing the API-key
    field on the Settings page and clicking Test cannot accidentally
    validate against the previously-saved key and "succeed" - they'd save
    a broken config thinking it had been validated.

    verify_ssl=None means "use the saved setting" (the JellyfinClient
    constructor reads it lazily). Pass an explicit True/False to override
    for a single call - used by Test Connection / Libraries previews so
    the user can flip the verify_ssl checkbox and see the effect before
    saving."""
    if url is None:
        url = settings.jellyfin.url
    if apikey is None:
        apikey = settings.jellyfin.apikey

    if not url:
        raise ValueError("Jellyfin URL not configured.")
    if not apikey:
        raise ValueError("Jellyfin API key not configured.")

    return JellyfinClient(url, apikey, verify_ssl=verify_ssl)


def jellyfin_test_connection(
    url: str = None, apikey: str = None, verify_ssl: bool = None
) -> dict:
    """Test connectivity to a Jellyfin server. Returns server info or error.

    Error responses do NOT echo exception text back to the caller: a misbehaving
    Jellyfin can put server banners, URLs, or even pieces of the Authorization
    header into HTTP error messages, and we already strip those server-side via
    _redact() before logging. Surface a coarse `error_code` instead so the UI
    can render a friendly message without leaking diagnostics to the network."""
    try:
        client = get_jellyfin_client(url, apikey, verify_ssl=verify_ssl)
        info = client.get_system_info()
        return {
            "success": True,
            "server_name": info.get("ServerName", ""),
            "version": info.get("Version", ""),
        }
    except ValueError as e:
        # Configuration errors (missing url / apikey) are safe to surface:
        # they originate from our own code, not the server.
        logger.error(
            f"Failed to connect to Jellyfin server: {_redact(e, override_secret=apikey)}"  # noqa: G004
        )
        return {
            "success": False,
            "error_code": "configuration",
        }
    except Exception as e:
        logger.error(
            f"Failed to connect to Jellyfin server: {_redact(e, override_secret=apikey)}"  # noqa: G004
        )
        return {
            "success": False,
            "error_code": "connection_failed",
        }


def jellyfin_refresh_all_libraries() -> dict:
    """Trigger a refresh on every configured Jellyfin library, both movie
    and series. Used by the Maintenance "Refresh now" button so the user
    can verify their setup or recover from a Jellyfin restart without
    waiting for the next subtitle download.

    Returns a structured summary so the UI can render a toast like
    "Refreshed 4 of 5 libraries" without leaking exception text.
    """
    result = {
        "success": False,
        "movies_total": 0,
        "movies_refreshed": 0,
        "series_total": 0,
        "series_refreshed": 0,
    }
    try:
        client = get_jellyfin_client()
    except ValueError as e:
        logger.error(f"Jellyfin refresh-all aborted: {_redact(e)}")  # noqa: G004
        return {**result, "error_code": "configuration"}
    except Exception as e:
        logger.error(f"Jellyfin refresh-all aborted: {_redact(e)}")  # noqa: G004
        return {**result, "error_code": "connection_failed"}

    for is_movie in (True, False):
        ids = (
            settings.jellyfin.movie_library_ids
            if is_movie
            else settings.jellyfin.series_library_ids
        )
        if not isinstance(ids, list):
            ids = [ids] if ids else []
        ids = [i for i in ids if i]
        key_total = "movies_total" if is_movie else "series_total"
        key_done = "movies_refreshed" if is_movie else "series_refreshed"
        result[key_total] = len(ids)
        for library_id in ids:
            try:
                client.refresh_item(
                    library_id,
                    metadata_refresh_mode="Default",
                    image_refresh_mode="Default",
                )
                result[key_done] += 1
            except Exception as e:
                logger.error(
                    f"Failed to refresh Jellyfin library {library_id!r}: "  # noqa: G004
                    f"{_redact(e)}"
                )

    refreshed = result["movies_refreshed"] + result["series_refreshed"]
    total = result["movies_total"] + result["series_total"]
    result["success"] = total > 0 and refreshed == total
    if total == 0:
        result["error_code"] = "no_libraries_configured"
    return result


def jellyfin_get_libraries(
    url: str = None,
    apikey: str = None,
    verify_ssl: bool = None,
    include_all: bool = False,
) -> dict:
    """Get movie/series libraries, or all types for a Sports selector.

    Returns a structured result so the API layer can distinguish "no
    libraries exist" from "we couldn't reach the server." Collapsing both
    into `[]` (the previous behavior) made the UI render misleading
    "no libraries found" guidance on auth/TLS/connectivity failures.

    Shape: {'libraries': [...], 'error_code': None | 'configuration' |
    'connection_failed'}.
    """
    try:
        client = get_jellyfin_client(url, apikey, verify_ssl=verify_ssl)
        libraries = client.get_libraries()

        logger.debug(
            f"Jellyfin returned {len(libraries)} library folders: "  # noqa: G004
            f"{[(lib.get('Name'), lib.get('CollectionType')) for lib in libraries]}"
        )

        return {
            "libraries": [
                {
                    "id": lib.get("ItemId", ""),
                    "name": lib["Name"],
                    "type": (lib.get("CollectionType") or "").lower(),
                    **(
                        {
                            "locations": [
                                path
                                for path in lib["Locations"]
                                if isinstance(path, str)
                            ]
                        }
                        if isinstance(lib.get("Locations"), list)
                        else {}
                    ),
                }
                for lib in libraries
                if include_all
                or (lib.get("CollectionType") or "").lower() in ("movies", "tvshows")
            ],
            "error_code": None,
        }
    except ValueError as e:
        # Configuration errors (missing url / apikey) - safe to surface as
        # a distinct error_code so the UI guides "configure URL/key first".
        logger.error(
            f"Failed to get Jellyfin libraries: {_redact(e, override_secret=apikey)}"  # noqa: G004
        )
        return {"libraries": [], "error_code": "configuration"}
    except Exception as e:
        logger.error(
            f"Failed to get Jellyfin libraries: {_redact(e, override_secret=apikey)}"  # noqa: G004
        )
        return {"libraries": [], "error_code": "connection_failed"}


def _find_item(
    client: JellyfinClient,
    is_movie: bool,
    library_ids: list,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: int | None = None,
    title: str | None = None,
    year: int | None = None,
) -> dict | None:
    """Find a Jellyfin item by provider IDs, with title fallback.

    Searches by year to narrow results, matches by provider IDs first,
    falls back to case-insensitive title match.
    Returns the full item dict (with Path, Id, ProviderIds) or None.
    """
    item_type = "Movie" if is_movie else "Series"

    for library_id in library_ids:
        if not library_id:
            continue

        try:
            params = {
                "parentId": library_id,
                "recursive": "true",
                "includeItemTypes": item_type,
                "fields": "Path,ProviderIds",
            }
            if year:
                params["years"] = str(year)

            items = client.get_items(params)

            # Single pass: check IDs first, remember title match as fallback
            title_match = None
            for item in items:
                # Jellyfin DTOs allow ProviderIds to be null, not just missing.
                # `.get(key, {})` only honors the default when the key is
                # absent; with `"ProviderIds": null` it returns None and the
                # following `.get()` would AttributeError, abort the loop,
                # and the caller would fall back to a full-library refresh
                # instead of finding the targeted item.
                provider_ids = item.get("ProviderIds") or {}
                if imdb_id and provider_ids.get("Imdb") == imdb_id:
                    return item
                if tmdb_id and provider_ids.get("Tmdb") == str(tmdb_id):
                    return item
                if tvdb_id and provider_ids.get("Tvdb") == str(tvdb_id):
                    return item
                if (
                    title
                    and not title_match
                    and item.get("Name", "").lower() == title.lower()
                ):
                    title_match = item

            if title_match:
                return title_match
        except Exception as e:
            logger.debug(f"Error searching library {library_id}: {_redact(e)}")  # noqa: G004
            continue

    if year:
        # Jellyfin's production year can differ from the year Bazarr knows:
        # retry without the filter.
        logger.debug(
            f"No match with year {year}, searching again without the year filter"  # noqa: G004
        )
        return _find_item(
            client,
            is_movie,
            library_ids,
            imdb_id=imdb_id,
            tmdb_id=tmdb_id,
            tvdb_id=tvdb_id,
            title=title,
            year=None,
        )

    return None


def _find_episode(
    client: JellyfinClient, series_id: str, season: int, episode: int
) -> str | None:
    """Find a specific episode within a series by season and episode number."""
    try:
        episodes = client.get_episodes(series_id, season)
        for ep in episodes:
            if ep.get("IndexNumber") == episode:
                return ep["Id"]
    except Exception as e:
        logger.debug(
            f"Error finding episode S{season:02d}E{episode:02d} in series {series_id}: {_redact(e)}"  # noqa: G004
        )

    return None


def _year_from_db(
    is_movie: bool,
    imdb_id: str | None = None,
    tmdb_id: str | None = None,
    tvdb_id: int | None = None,
) -> int | None:
    """Year of the movie or series from Bazarr's database, None if unknown."""
    try:
        from app.database import TableMovies, TableShows, database, select

        table = TableMovies if is_movie else TableShows
        if is_movie and tmdb_id:
            cond = TableMovies.tmdbId == str(tmdb_id)
        elif not is_movie and tvdb_id:
            cond = TableShows.tvdbId == tvdb_id
        elif imdb_id:
            cond = table.imdbId == imdb_id
        else:
            # Comparing with None would compile to IS NULL and match an unrelated row.
            return None
        row = database.execute(select(table.year).where(cond)).first()
        return int(str(row[0])[:4]) if row and row[0] else None
    except Exception as e:
        logger.debug(f"Could not read the year from the database: {e}")  # noqa: G004
        return None


def jellyfin_refresh_item(
    imdb_id: str | None = None,
    is_movie: bool = True,
    season: int | None = None,
    episode: int | None = None,
    tmdb_id: str | None = None,
    tvdb_id: int | None = None,
    title: str | None = None,
    year: int | None = None,
) -> None:
    """
    Refresh a specific item in Jellyfin after subtitle changes.

    1. Find item by provider IDs (IMDB, TMDB, TVDB) with title fallback
    2. Immediate: POST /Items/{id}/Refresh (direct, no external API calls)
       Async: POST /Library/Media/Updated with file path (batched ~30-60s)
    3. Fall back to full library update if item not found
    """
    try:
        client = get_jellyfin_client()
        library_ids = (
            settings.jellyfin.movie_library_ids
            if is_movie
            else settings.jellyfin.series_library_ids
        )

        if not isinstance(library_ids, list):
            library_ids = [library_ids] if library_ids else []

        if not library_ids:
            library_type = "movie" if is_movie else "series"
            logger.debug(f"No {library_type} libraries configured in Jellyfin settings")  # noqa: G004
            return

        if not (imdb_id or tmdb_id or tvdb_id or title):
            logger.warning("No IDs or title provided for Jellyfin refresh")
            jellyfin_update_library(client, is_movie, library_ids)
            return

        immediate = settings.jellyfin.get("refresh_method", "immediate") == "immediate"

        # Without a year filter Jellyfin may return the whole library with
        # provider ids on only a few items, so the id match misses. Callers
        # may omit year: use the database when available.
        if not year:
            year = _year_from_db(is_movie, imdb_id, tmdb_id, tvdb_id)

        if is_movie:
            item = _find_item(
                client,
                is_movie=True,
                library_ids=library_ids,
                imdb_id=imdb_id,
                tmdb_id=tmdb_id,
                title=title,
                year=year,
            )
            if item:
                _refresh_or_report(
                    client, immediate, item_id=item["Id"], path=item.get("Path")
                )
                logger.info(
                    f"Refreshed movie in Jellyfin: {item.get('Path', item['Id'])}"  # noqa: G004
                )
                return
        else:
            series = _find_item(
                client,
                is_movie=False,
                library_ids=library_ids,
                imdb_id=imdb_id,
                tvdb_id=tvdb_id,
                title=title,
                year=year,
            )
            if series and immediate:
                # A found series is never given up for a full library update:
                # refresh the episode, or the whole series when the episode
                # cannot be matched. "Default" picks up new external subtitles.
                if season is not None and episode is not None:
                    season_num = int(season)
                    episode_num = int(episode)
                    episode_id = _find_episode(
                        client, series["Id"], season_num, episode_num
                    )
                else:
                    season_num = 0
                    episode_num = 0
                    episode_id = None
                if episode_id:
                    client.refresh_item(
                        episode_id,
                        metadata_refresh_mode="Default",
                        image_refresh_mode="Default",
                    )
                    logger.info(
                        f"Refreshed episode in Jellyfin (immediate): "  # noqa: G004
                        f"S{season_num:02d}E{episode_num:02d}"
                    )
                else:
                    client.refresh_item(
                        series["Id"],
                        metadata_refresh_mode="Default",
                        image_refresh_mode="Default",
                    )
                    logger.info(
                        f"Episode not matched, refreshed the series in Jellyfin: "  # noqa: G004
                        f"{series.get('Path') or series['Id']}"
                    )
                return
            if series and season is not None and episode is not None:
                # Pass item_id alongside path so _refresh_or_report can
                # fall back to a series-level metadata refresh when
                # Jellyfin returns a series match with no Path (some
                # libraries / API-key permissions strip Path). Without
                # the fallback the async branch silently no-ops and the
                # episode never gets a refresh nudge.
                _refresh_or_report(
                    client,
                    immediate,
                    item_id=series["Id"],
                    path=series.get("Path"),
                    metadata_refresh_mode="Default",
                    image_refresh_mode="Default",
                )
                logger.info(
                    f"Reported series update to Jellyfin (async): "  # noqa: G004
                    f"{series.get('Path') or series['Id']} "
                    f"S{int(season):02d}E{int(episode):02d}"
                )
                return

        # Fallback: full library update
        logger.warning(
            f"Item not found in Jellyfin (IMDB: {imdb_id}, TMDB: {tmdb_id}, TVDB: {tvdb_id}), "  # noqa: G004
            f"falling back to library update"
        )
        jellyfin_update_library(client, is_movie, library_ids)

    except Exception as e:
        logger.warning(
            f"Failed to refresh Jellyfin item, falling back to library update: {_redact(e)}"  # noqa: G004
        )
        try:
            jellyfin_update_library(get_jellyfin_client(), is_movie)
        except Exception:
            logger.error("Failed to refresh Jellyfin library as fallback")


def _refresh_or_report(
    client: JellyfinClient,
    immediate: bool,
    item_id: str | None = None,
    path: str | None = None,
    metadata_refresh_mode: str = "ValidationOnly",
    image_refresh_mode: str = "ValidationOnly",
) -> None:
    """Execute the appropriate refresh method based on user setting."""
    if immediate and item_id:
        client.refresh_item(
            item_id,
            metadata_refresh_mode=metadata_refresh_mode,
            image_refresh_mode=image_refresh_mode,
        )
    elif path:
        client.report_media_updated(path)
    elif item_id:
        client.refresh_item(
            item_id,
            metadata_refresh_mode=metadata_refresh_mode,
            image_refresh_mode=image_refresh_mode,
        )


def jellyfin_update_library(
    client: JellyfinClient = None,
    is_movie_library: bool = True,
    library_ids: list = None,
) -> None:
    """
    Trigger a library refresh for configured libraries of the given type.
    Uses POST /Items/{libraryId}/Refresh to fill missing metadata and images.
    """
    try:
        if client is None:
            client = get_jellyfin_client()

        if library_ids is None:
            library_ids = (
                settings.jellyfin.movie_library_ids
                if is_movie_library
                else settings.jellyfin.series_library_ids
            )
            if not isinstance(library_ids, list):
                library_ids = [library_ids] if library_ids else []

        if not library_ids:
            library_type = "movie" if is_movie_library else "series"
            logger.debug(f"No {library_type} libraries configured in Jellyfin settings")  # noqa: G004
            return

        updated_count = 0
        for library_id in library_ids:
            if not library_id:
                continue

            try:
                # A library refresh can discover new items. ValidationOnly would
                # create them without running metadata or image providers.
                client.refresh_item(
                    library_id,
                    metadata_refresh_mode="Default",
                    image_refresh_mode="Default",
                )
                logger.info(f"Triggered refresh for Jellyfin library: {library_id}")  # noqa: G004
                updated_count += 1
            except Exception as e:
                logger.error(
                    f"Failed to refresh Jellyfin library '{library_id}': {_redact(e)}"  # noqa: G004
                )
                continue

        if updated_count > 0:
            logger.debug(
                f"Successfully triggered refresh for {updated_count} Jellyfin libraries"  # noqa: G004
            )
        else:
            logger.warning("Failed to refresh any Jellyfin libraries")

    except Exception as e:
        logger.error(f"Error in jellyfin_update_library: {_redact(e)}")  # noqa: G004


def jellyfin_update_sports_library() -> None:
    """Trigger a library refresh for every configured Jellyfin sports library.

    A sports event carries no identifiers of its own, so the item-level refresh
    has nothing to resolve; refreshing each configured sports library is the
    equivalent refresh for the sports content in it.
    """
    try:
        client = get_jellyfin_client()
    except ValueError as e:
        logger.error(f"Jellyfin sports library refresh aborted: {_redact(e)}")  # noqa: G004
        return

    library_ids = settings.jellyfin.sports_library_ids
    if not isinstance(library_ids, list):
        library_ids = [library_ids] if library_ids else []
    library_ids = [library_id for library_id in library_ids if library_id]

    if not library_ids:
        logger.debug("No sports libraries configured in Jellyfin settings")
        return

    updated_count = 0
    for library_id in library_ids:
        try:
            client.refresh_item(
                library_id,
                metadata_refresh_mode="Default",
                image_refresh_mode="Default",
            )
            logger.info(f"Triggered refresh for Jellyfin sports library: {library_id}")  # noqa: G004
            updated_count += 1
        except Exception as e:
            logger.error(
                f"Failed to refresh Jellyfin sports library '{library_id}': {_redact(e)}"  # noqa: G004
            )
            continue

    if updated_count > 0:
        logger.debug(
            f"Successfully triggered refresh for {updated_count} Jellyfin sports libraries"  # noqa: G004
        )
    else:
        logger.warning("Failed to refresh any Jellyfin sports libraries")
