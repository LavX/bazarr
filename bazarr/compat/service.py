from __future__ import annotations
import logging
import os
import re
from threading import Lock
from typing import Iterable
from urllib.parse import quote
from babelfish import Language
from subliminal.video import Episode, Movie, Video
from subliminal_patch.core_persistent import list_all_subtitles_parallel

from app.config import settings
from app.get_providers import (
    announce_provider_throttle,
    is_credential_throttle_reason,
    get_provider_language_hook,
    get_providers_sorted,
    get_providers_auth,
    provider_is_usable,
    provider_throttle,
)
from . import auth, cache as C, response_mapper as M
from .local_subs import search_local, _UNRESOLVED_SPORTS
from utilities.url_guard import assert_safe_outbound, resolve_safe_url, UnsafeURLError  # noqa: F401

logger = logging.getLogger("bazarr.compat.service")

_pool_lock = Lock()
_compat_pool = None  # lazy singleton, dedicated (B2)
# Bumped every time the pool is dropped. A drop does not cancel the searches
# already running on the old pool, and those calls carry the credentials the
# user has just replaced, so their verdict on those credentials has to be told
# apart from the new pool's.
_pool_generation = 0
# Providers that consume the client-supplied OpenSubtitles-style moviehash.
# NapiProjekt is intentionally excluded: it keys on a different hash (md5 of the
# first 10 MB, a 32-char digest), and feeding it the 16-char OS hash makes its
# get_subhash() raise instead of matching.
_CLIENT_MOVIEHASH_PROVIDERS = (
    "bsplayer",
    "napisy24",
    "opensubtitles",
    "opensubtitlescom",
)
_SHOOTER_HASH_RE = re.compile(r"^[0-9a-fA-F]{32}(?:;[0-9a-fA-F]{32}){3}$")


def _record_throttle(
    name,
    exception,
    ids=None,
    language=None,
    sports_context=None,
    operation=None,
    announce=True,
    provider_owner=None,
):
    """Record a provider failure without spending the fanout's wall clock.

    ``announce`` defaults the way provider_throttle's own does, so a caller
    that omits it keeps the visible line rather than losing it below the
    default filter.

    provider_throttle sleeps between the first few rate-limit events, which is
    correct where it came from: the library search retries the same provider in
    the same call, and the pause is what makes the retry worth attempting. This
    pool never retries. Its callback runs inside the provider future, before
    the detailed outcome is returned, so the sleep would be charged to the wall
    the remaining providers are still searching against. With the smallest
    valid five-second wall, the default five-second pause is enough on its own
    to have the provider reported as abandoned instead of cooling down, its
    retry metadata discarded and a health failure counted against it, all for a
    failure we had already classified correctly.
    """
    ownership = {} if provider_owner is None else {"provider_owner": provider_owner}
    return provider_throttle(
        name,
        exception,
        ids=ids,
        language=language,
        sports_context=sports_context,
        wait=False,
        operation=operation,
        announce=announce,
        **ownership,
    )


def _throttle_recorder(generation):
    """The pool's throttle callback, tied to the pool that was given it.

    Dropping the pool is how a credential change takes effect, but it does not
    cancel the searches already in flight on the old one. Those calls are still
    presenting the password the user has just corrected, so the
    AuthenticationError one of them is about to raise is evidence about the old
    credentials and none at all about the new ones. Recorded anyway, it writes
    the twelve-hour entry back over the one the save just cleared, and the
    provider the user has only now fixed is skipped again with nothing on
    screen to say why. Only the credential classes are dropped: a rate limit or
    an outage a superseded call ran into is about the provider itself and
    stands whatever the local configuration does.

    A save replaces the whole pool's configuration, so this covers every
    provider on the old pool rather than one. An unchanged provider whose
    credentials really are wrong therefore records its backoff on the next
    search instead of this one, which is the right way round to be wrong: it
    asks a bad provider once more, where the alternative keeps skipping one the
    user has just fixed.
    """

    def record(
        name,
        exception,
        ids=None,
        language=None,
        sports_context=None,
        operation=None,
        announce=True,
        provider_owner=None,
    ):
        if generation != _pool_generation and (
            is_credential_throttle_reason(exception.__class__.__name__)
        ):
            logger.info(
                "compat: not recording a %s backoff for %s, the configuration it "
                "judged has already been replaced",
                exception.__class__.__name__,
                name,
            )
            # What a no-wait record returns when nothing was recorded: there is
            # no retry on this path either way, and a download now announces
            # only what its own calls recorded.
            return False
        return _record_throttle(
            name,
            exception,
            ids=ids,
            language=language,
            sports_context=sports_context,
            operation=operation,
            announce=announce,
            provider_owner=provider_owner,
        )

    return record


def _get_compat_pool(*, restore_available=False):
    """Dedicated SZAsyncProviderPool instance. MUST NOT share app.get_providers._pools."""
    global _compat_pool
    with _pool_lock:
        if _compat_pool is None:
            from subliminal_patch.core import SZAsyncProviderPool

            _compat_pool = SZAsyncProviderPool(
                providers=get_providers_sorted(),
                provider_configs=get_providers_auth(),
                blacklist=None,
                ban_list=None,
                # The library pool has carried these two since the backoff was
                # written; this pool never did, so every per-exception cool-off
                # in provider_throttle_map() was dead code on the compat and
                # Discover paths and throttled_providers.dat was never written
                # by them. A provider returning 500 to every request was asked
                # again on the next search, forever. throttle_callback records
                # the failure with the duration its exception class earns, and
                # adoption_gate keeps a provider that is serving out a backoff
                # from being re-adopted into the pool behind that record's back.
                throttle_callback=_throttle_recorder(_pool_generation),
                # A Discover download announces the one line the same way the
                # library pools do: once the download stops, naming the
                # deadline the attempts recorded.
                throttle_announce=announce_provider_throttle,
                adoption_gate=provider_is_usable,
                language_hook=get_provider_language_hook(),
                language_equals=[],
            )
        elif restore_available:
            # This pool lives for the process and is never update()d, so a
            # discard (a provider failure, which also records a backoff) lasted
            # until a restart: the backoff ran out and the provider was still
            # skipped by every search, while the provider list reported it
            # healthy. Discards the adoption gate no longer upholds are lifted
            # first, so the provider is restored below like any other.
            _compat_pool.readmit_discarded()
            # A cold pool can omit a configured provider while it is throttled.
            # Restore availability without update() retiring initialized
            # members that another search is using.
            missing = [
                name
                for name in get_providers_sorted() or []
                if name not in _compat_pool.providers
            ]
            if missing:
                configs = get_providers_auth()
                for name in missing:
                    try:
                        _compat_pool.adopt_provider(name, configs)
                    except KeyError:
                        # Registration or the pool's adoption gate can change
                        # after the availability snapshot. Coverage reports it.
                        continue
        return _compat_pool


def reset_compat_pool() -> None:
    """Called on settings-change or provider toggle so stale creds don't persist."""
    global _compat_pool, _pool_generation
    with _pool_lock:
        _compat_pool = None
        _pool_generation += 1


def _tt(imdb_id) -> str:
    """Normalize an IMDb id to the 'tt' + digits form that external
    services (OMDB, TVDB v1, TVDB v4) uniformly require. Clients like the
    Jellyfin plugin strip 'tt' before sending it to us as an int-string;
    every outbound metadata call has to put it back.
    Returns '' for None / empty / unparseable."""
    if imdb_id is None:
        return ""
    s = str(imdb_id).strip().lower()
    if not s:
        return ""
    if s.startswith("tt"):
        return s
    return f"tt{s}" if s.isdigit() or s.lstrip("0").isdigit() else ""


def _lookup_library_metadata(
    imdb_id: str, media_type: str, season: int | None = None, episode: int | None = None
) -> dict:
    """Best-effort title/year/tvdb_id/path resolution from the local Bazarr DB.

    Providers like supersubtitles and yifysubtitles score heavily on title
    match, so searching with a bare `imdb_id` and empty title returns few or
    irrelevant results. When the title is already in TableMovies/TableShows
    (almost always, since this is a library-backed deployment) we can hand
    the real title/year to the Video constructor and dramatically improve
    hit rate.

    When season+episode are supplied for episode searches, also resolves the
    per-episode file path and sceneName so _build_video can delegate to
    Bazarr's real parse_video pipeline (same scoring intelligence as the
    native manual search). Returns {} if the imdb_id is not in the library.
    """
    try:
        from app.database import (
            database,
            select,
            TableMovies,
            TableShows,
            TableEpisodes,
        )
    except Exception:
        return {}
    imdb = imdb_id if str(imdb_id).startswith("tt") else f"tt{imdb_id}"
    try:
        if media_type == "episode":
            show = database.execute(
                select(
                    TableShows.sonarrSeriesId,
                    TableShows.title,
                    TableShows.year,
                    TableShows.tvdbId,
                ).where(TableShows.imdbId == imdb)
            ).first()
            if not show:
                return {}
            out = {"title": show[1] or "", "year": show[2], "tvdb_id": show[3]}
            if season is not None and episode is not None:
                ep = database.execute(
                    select(
                        TableEpisodes.path, TableEpisodes.sceneName, TableEpisodes.title
                    )
                    .where(TableEpisodes.sonarrSeriesId == show[0])
                    .where(TableEpisodes.season == int(season))
                    .where(TableEpisodes.episode == int(episode))
                ).first()
                if ep:
                    out["path"] = ep[0] or ""
                    out["sceneName"] = ep[1] or ""
                    out["episode_title"] = ep[2] or ""
            return out
        else:
            row = database.execute(
                select(
                    TableMovies.title,
                    TableMovies.year,
                    TableMovies.path,
                    TableMovies.sceneName,
                ).where(TableMovies.imdbId == imdb)
            ).first()
            if row:
                return {
                    "title": row[0] or "",
                    "year": row[1],
                    "path": row[2] or "",
                    "sceneName": row[3] or "",
                }
    except Exception as e:
        logger.debug("compat library metadata lookup failed for %s: %s", imdb, e)
    return {}


def _guessit_filename(filename: str) -> dict:
    """Run guessit on a filename and return a plain dict of the interesting
    fields. Isolated from subliminal's Video.fromname so it doesn't raise
    when the type disagrees with what the client told us."""
    if not filename:
        return {}
    try:
        from subliminal_patch.core import guessit as _guessit

        g = _guessit(filename)
        return dict(g) if g else {}
    except Exception as e:
        logger.debug("compat guessit failed on %r: %s", filename, e)
        return {}


def _parse_video_from_library(
    path: str,
    meta: dict,
    media_type: str,
    imdb_id: str,
    season: int | None,
    episode: int | None,
    moviehash: str | None,
    moviebytesize: int | None = None,
) -> Video | None:
    """Build a Video via Bazarr's parse_video (same as native manual search).

    Returns None when the path is missing on disk or parse_video raises;
    the caller falls back to the virtual Video build in that case. On
    success the returned Video carries the rich metadata (release_group,
    source, resolution, codecs, and opensubtitles hashes when hashing is
    enabled) that ComputeScore needs to differentiate subtitle matches.
    """
    import os

    if not os.path.exists(path):
        return None
    try:
        from subtitles.utils import get_video
    except Exception as e:
        logger.debug("compat: get_video import failed: %s", e)
        return None
    title = meta.get("title") or ""
    scene_name = meta.get("sceneName") or "None"
    native_media_type = "series" if media_type == "episode" else "movie"
    try:
        v = get_video(
            path, title, scene_name, providers=None, media_type=native_media_type
        )
    except Exception as e:
        logger.debug("compat: get_video failed for %r: %s", path, e)
        return None
    if v is None:
        return None

    # get_video populates from path analysis and refiners, but doesn't know
    # the caller-supplied identifiers. Attach them so providers that look
    # up by imdb/tvdb hit on a single match.
    if media_type == "episode":
        if not getattr(v, "series_imdb_id", None):
            v.series_imdb_id = imdb_id
        if not getattr(v, "season", None) and season is not None:
            v.season = int(season)
        if not getattr(v, "episode", None) and episode is not None:
            v.episode = int(episode)
        tvdb_id = meta.get("tvdb_id")
        if tvdb_id and not getattr(v, "series_tvdb_id", None):
            try:
                v.series_tvdb_id = int(tvdb_id)
            except (TypeError, ValueError):
                pass
    else:
        if not getattr(v, "imdb_id", None):
            v.imdb_id = imdb_id

    # Client-supplied hash wins over whatever parse_video computed; the
    # client already has the file open and its computation is canonical.
    _apply_client_moviehash(v, moviehash)
    if moviebytesize:
        v.size = int(moviebytesize)
    return v


def _apply_client_moviehash(video, moviehash: str | None = None):
    if not moviehash:
        return video
    client_hash = str(moviehash).strip()
    hashes = dict(getattr(video, "hashes", {}) or {})
    if _SHOOTER_HASH_RE.match(client_hash):
        hashes["shooter"] = client_hash.lower()
        video.hashes = hashes
        return video
    for provider_id in _CLIENT_MOVIEHASH_PROVIDERS:
        hashes[provider_id] = client_hash
    video.hashes = hashes
    return video


def _apply_anidb_ids(
    video,
    series_anidb_id: int | None = None,
    series_anidb_episode_id: int | None = None,
):
    if series_anidb_id is not None:
        video.series_anidb_id = int(series_anidb_id)
        video.series_anidb_series_id = int(series_anidb_id)
    if series_anidb_episode_id is not None:
        video.series_anidb_episode_id = int(series_anidb_episode_id)
    return video


def _build_release_query_video(query: str | None) -> Video:
    """Parse only explicit release text into unverified provider query hints.

    These hints are neither resolved metadata nor a local video association.
    Keep the complete parse until ambiguity has been checked, without defaults
    from Video.fromname or Episode.fromguess.
    """
    hints = _guessit_filename(query) if query else {}
    kind, title, year = hints.get("type"), hints.get("title"), hints.get("year")
    if (
        kind not in ("movie", "episode")
        or not isinstance(title, str)
        or not any(c.isalnum() for c in title)
        or (year is not None and (type(year) is not int or not 1870 <= year <= 2200))
    ):
        raise ValueError(
            "Could not read this release name. Include a clear movie title or one numbered episode."
        )
    numbering = re.findall(
        r"(?<![a-z0-9])(?:s([0-9]{1,4})[ ._-]*e([0-9]{1,4})|([0-9]{1,4})x([0-9]{1,4}))(?![a-z0-9])",
        query,
        re.IGNORECASE,
    )
    if kind == "episode":
        season, episode = hints.get("season"), hints.get("episode")
        if (
            type(season) is not int
            or not 0 <= season <= 9999
            or type(episode) is not int
            or not 1 <= episode <= 9999
            or len(numbering) != 1
            or hints.get("date") is not None
        ):
            raise ValueError(
                "Use one explicitly numbered episode, for example Show.S02E03. Packs and absolute numbering need an exact episode."
            )
        s, e, x_s, x_e = numbering[0]
        if (int(s or x_s), int(e or x_e)) != (season, episode):
            raise ValueError(
                "This release name has conflicting episode numbers. Use one explicit season and episode."
            )
        return Episode(
            name=query, series=title, year=year, season=season, episodes=[episode]
        )
    if numbering or any(
        hints.get(key) is not None for key in ("season", "episode", "date")
    ):
        raise ValueError(
            "This release name has ambiguous episode hints. Use one explicit season and episode."
        )
    return Movie(name=query, title=title, year=year)


def _build_video(
    imdb_id: str | None,
    season: int | None,
    episode: int | None,
    media_type: str,
    query: str | None = None,
    moviehash: str | None = None,
    moviebytesize: int | None = None,
    series_anidb_id: int | None = None,
    series_anidb_episode_id: int | None = None,
    *,
    title_only: bool = False,
    year: int | None = None,
    release_query: bool = False,
    episode_identity: dict | None = None,
    copy_path: str | None = None,
) -> Video:
    """Construct a Video for compat fanout.

    Preferred path: when the imdb_id resolves to a library entry with a
    real file on disk, delegate to Bazarr's parse_video pipeline so
    providers and ComputeScore get the same release_group / source /
    resolution / codecs / hash intelligence as Bazarr's native manual
    search UI. Attach imdb / tvdb identifiers that the library path
    doesn't populate so providers can still look up the title.

    Fallback (library miss OR library hit but file missing): build a
    virtual Video from whatever we can scrape, library metadata + guessit
    on the client's filename + OMDB/TVDB refiner lookups. Lower scoring
    signal but still better than nothing for query-only searches.
    """
    if release_query:
        if (
            title_only
            or imdb_id
            or season is not None
            or episode is not None
            or year is not None
            or moviehash
            or moviebytesize is not None
            or series_anidb_id is not None
            or series_anidb_episode_id is not None
            or episode_identity is not None
            or copy_path is not None
        ):
            raise ValueError(
                "A release query cannot adopt identified media or file properties."
            )
        return _build_release_query_video(query)
    # Normalize up front: clients (Jellyfin plugin) strip 'tt' before
    # sending. OMDB / TVDB v1 / v4 all reject the bare numeric form, so
    # carrying the normalized value through the Video avoids having to
    # re-prepend in every downstream caller.
    imdb_id = _tt(imdb_id) or imdb_id
    if title_only:
        if media_type == "episode":
            identity = episode_identity or {}
            video = Episode(
                name=copy_path or "",
                series=query or "",
                season=season,
                episodes=[episode],
                year=year,
                series_imdb_id=imdb_id,
                title=identity.get("title"),
                imdb_id=identity.get("imdb_id"),
                tvdb_id=identity.get("tvdb_id"),
                series_tvdb_id=identity.get("show_tvdb_id"),
                tmdb_id=identity.get("id"),
                series_tmdb_id=identity.get("show_id"),
            )
            video.episode_title = identity.get("title")
            return video
        return Movie(
            name=copy_path or "", title=query or "", year=year, imdb_id=imdb_id
        )
    meta = _lookup_library_metadata(imdb_id, media_type, season, episode)

    path = meta.get("path") or ""
    if path:
        real = _parse_video_from_library(
            path, meta, media_type, imdb_id, season, episode, moviehash, moviebytesize
        )
        if real is not None:
            return _apply_anidb_ids(real, series_anidb_id, series_anidb_episode_id)
        logger.debug(
            "compat: library has path %r but parse_video failed; "
            "falling back to virtual Video build",
            path,
        )
    title = meta.get("title") or ""
    year_raw = meta.get("year")
    try:
        year = int(str(year_raw)[:4]) if year_raw else None
    except (TypeError, ValueError):
        year = None

    g = _guessit_filename(query) if query else {}
    # guessit may expose 'title' in a different shape than our library; prefer
    # the library title when both exist because it's been curated.
    g_title = g.get("title") or ""
    g_year = g.get("year")
    g_source = g.get("source")
    g_release_group = g.get("release_group")
    g_resolution = g.get("screen_size") or g.get("resolution")
    g_video_codec = g.get("video_codec")
    g_audio_codec = g.get("audio_codec")

    # Prefer the client's filename (it carries release info) as the Video.name,
    # since many providers match subtitle names against it fuzzily.
    name_fallback = query or None

    # Title precedence: library (curated) > refiner (OMDB/TVDB) > guessit.
    # guessit titles are unreliable noise when the filename is bad, so we
    # only fall back to them as a last resort.
    if media_type == "episode":
        name = name_fallback or (
            f"{title or g_title or imdb_id}.S{int(season or 0):02d}E{int(episode or 0):02d}.mkv"
        )
        v = Episode(
            name=name,
            series=title,  # will be filled by refiner then guessit if empty
            season=int(season or 0),
            episode=int(episode or 0),
            series_imdb_id=imdb_id,
            year=year,
            source=g_source,
            release_group=g_release_group,
            resolution=g_resolution,
            video_codec=g_video_codec,
            audio_codec=g_audio_codec,
        )
        tvdb_id = meta.get("tvdb_id")
        if tvdb_id:
            try:
                v.series_tvdb_id = int(tvdb_id)
            except (TypeError, ValueError):
                pass
    else:
        name = name_fallback or (
            f"{title or imdb_id}.{year}.mkv" if year else f"{title or imdb_id}.mkv"
        )
        v = Movie(
            name=name,
            title=title,  # will be filled by refiner then guessit if empty
            year=year,
            imdb_id=imdb_id,
            source=g_source,
            release_group=g_release_group,
            resolution=g_resolution,
            video_codec=g_video_codec,
            audio_codec=g_audio_codec,
        )
    v.size = int(moviebytesize) if moviebytesize else None
    # Client-supplied hashes give hash-based providers an exact-match path
    # when the client knows the provider-specific value.
    v.hashes = {}
    _apply_client_moviehash(v, moviehash)

    _apply_anidb_ids(v, series_anidb_id, series_anidb_episode_id)

    # Library miss -> try the TMDB/TVDB refiners (network, best-effort).
    refine_reasons = []
    if not getattr(v, "title", None) and not getattr(v, "series", None):
        refine_reasons = _refine_from_imdb(v, media_type) or []

    # Refiner miss -> last-resort guessit title. Do NOT clobber a real value.
    if media_type == "episode":
        if not getattr(v, "series", None) and g_title:
            v.series = g_title
    else:
        if not getattr(v, "title", None) and g_title:
            v.title = g_title
    if not getattr(v, "year", None) and g_year:
        v.year = g_year
    # A still-nameless video with no hashes and no guessit title fans out
    # to the whole pool with nothing to match on. Say so once, with the
    # per-source outcomes, so an unresolvable or mistyped imdb id is
    # diagnosable from the log instead of looking like provider failures.
    # Hash-bearing searches keep an exact-match path, so they stay quiet.
    if refine_reasons:
        resolved = (
            getattr(v, "series", None)
            if media_type == "episode"
            else getattr(v, "title", None)
        )
        if not resolved and not g_title and not getattr(v, "hashes", None):
            _id = getattr(v, "series_imdb_id", None) or getattr(v, "imdb_id", None)
            logger.warning(
                "compat metadata unresolved: imdb_id=%s type=%s no_%s "
                "reason=%s hash_present=False; the search pool has "
                "nothing to match on for this id",
                _id,
                media_type,
                "series" if media_type == "episode" else "title",
                ",".join(refine_reasons),
            )
    return v


def _refine_from_imdb(video, media_type: str) -> list:
    """Best-effort network lookup to populate title/series/year/tvdb ids
    when the local library doesn't know the imdb_id. Swallows all exceptions.

    Returns one outcome code per source that was attempted ('v4=ok',
    'v4=no_match', 'tmdb=ok', 'omdb=not_configured', ...), so the boundary
    log can say which source failed and how. Every path resolves keyless:
    TVDB v4 and TMDB both carry app-shipped keys, and OMDB runs only on
    installs that configured a key, never as a requirement.

    Episode resolution path:
      1. TVDB v4 by imdb_id - native episode support via /search/remoteid,
         whether the client sent the series' imdb or the episode's.
      2. TMDB find - keyless, through the app's built-in TMDB key.
      3. OMDB bridge (configured installs only) - translates the episode
         imdb to the series' imdb via OMDB's `seriesID` field, then retries
         TVDB v4 and TMDB with the parent id, which the indexes are far
         more likely to carry than an episode's own id.

    For movies: TMDB find first (keyless), then OMDB when a key exists.
    """
    reasons = []
    if media_type == "episode":
        if _tvdb_v4_episode_lookup(video) and getattr(video, "series", None):
            return ["v4=ok"]
        reasons.append(
            "v4=partial" if getattr(video, "series_tvdb_id", None) else "v4=no_match"
        )
        if _tmdb_lookup_by_imdb(video, "episode"):
            reasons.append("tmdb=ok")
            return reasons
        reasons.append("tmdb=no_match")
        series_imdb = _omdb_episode_to_series_imdb(video)
        if not series_imdb:
            # A series-root record names the series itself (the client's
            # id already was the series id), so no retry is left to do.
            if getattr(video, "series", None):
                reasons.append("omdb=ok")
            else:
                reasons.append(
                    "omdb=not_configured" if not _omdb_key() else "omdb=no_match"
                )
            return reasons
        video.series_imdb_id = series_imdb
        reasons.append("omdb=parent")
        if _tvdb_v4_episode_lookup(video) and getattr(video, "series", None):
            reasons.append("v4=parent_ok")
            return reasons
        if _tmdb_lookup_by_imdb(video, "episode"):
            reasons.append("tmdb=parent_ok")
        else:
            reasons.append("tmdb=parent_no_match")
    else:
        if _tmdb_lookup_by_imdb(video, "movie"):
            return ["tmdb=ok"]
        reasons.append("tmdb=no_match")
        _omdb_lookup_by_imdb(video)
        if getattr(video, "title", None):
            reasons.append("omdb=ok")
        else:
            reasons.append(
                "omdb=not_configured" if not _omdb_key() else "omdb=no_match"
            )
    return reasons


def _tvdb_v4_episode_lookup(video) -> bool:
    """Resolve an episode via TVDB v4's /search/remoteid endpoint.

    Returns True if we populated at least series_tvdb_id; False on any
    failure or no-match. Hydrates series name/year from the v4 series
    record once we have the numeric series_tvdb_id, since v4's search
    result omits series fields when the imdb maps to an episode. Callers
    that need a usable series name check video.series themselves: a True
    return can carry ids without a name, and the chain continues on to
    the other sources in that case.
    """
    try:
        from subliminal_patch.refiners import tvdb_v4

        imdb = getattr(video, "series_imdb_id", None) or getattr(video, "imdb_id", None)
        if not imdb:
            return False
        match = tvdb_v4.get_client().search_by_imdb_id(imdb)
        if not match:
            return False

        series_id = None
        if "episode" in match and isinstance(match["episode"], dict):
            ep = match["episode"]
            series_id = ep.get("seriesId")
            episode_id = ep.get("id")
            if not getattr(video, "tvdb_id", None) and episode_id:
                try:
                    video.tvdb_id = int(episode_id)
                except (TypeError, ValueError):
                    pass
            if not getattr(video, "title", None) and ep.get("name"):
                video.title = ep["name"]
            aired = ep.get("aired") or ""
            if aired and not getattr(video, "year", None):
                try:
                    video.year = int(aired[:4])
                except (TypeError, ValueError):
                    pass
            # /search/remoteid returns episode stubs with seasonNumber /
            # number set to null. Fetch the full record so season/episode
            # numbers land on the video, which the response mapper reads
            # for feature_details - otherwise clients that filter results
            # by (season, episode) see all zeros and drop every hit.
            if episode_id and (
                not getattr(video, "season", None)
                or not getattr(video, "episode", None)
            ):
                try:
                    full_ep = tvdb_v4.get_client().get_episode(int(episode_id))
                except (TypeError, ValueError):
                    full_ep = None
                if full_ep:
                    if not getattr(video, "season", None):
                        sn = full_ep.get("seasonNumber")
                        if sn is not None:
                            try:
                                video.season = int(sn)
                            except (TypeError, ValueError):
                                pass
                    if not getattr(video, "episode", None):
                        en = full_ep.get("number")
                        if en is not None:
                            try:
                                video.episode = int(en)
                            except (TypeError, ValueError):
                                pass
                    if not getattr(video, "title", None) and full_ep.get("name"):
                        video.title = full_ep["name"]
        elif "series" in match and isinstance(match["series"], dict):
            s = match["series"]
            series_id = s.get("id")
            if not getattr(video, "series", None) and s.get("name"):
                video.series = s["name"]
            fa = s.get("firstAired") or ""
            if fa and not getattr(video, "year", None):
                try:
                    video.year = int(fa[:4])
                except (TypeError, ValueError):
                    pass
        else:
            return False

        if not series_id:
            return False
        try:
            video.series_tvdb_id = int(series_id)
        except (TypeError, ValueError):
            return False

        # Hydrate series name/year via the v4 series record if we don't
        # have them yet (the episode match omits series fields). The v1
        # API family is retired even where its endpoints still answer,
        # so nothing in this chain calls it any more.
        if not getattr(video, "series", None) or not getattr(video, "year", None):
            try:
                s_data = tvdb_v4.get_client().get_series(int(series_id))
                if s_data:
                    if not getattr(video, "series", None) and s_data.get("name"):
                        video.series = s_data["name"]
                    if not getattr(video, "year", None):
                        fa = s_data.get("firstAired") or ""
                        try:
                            video.year = int(fa[:4])
                        except (TypeError, ValueError):
                            pass
            except Exception as e:
                logger.debug("v4 get_series hydrate failed: %s", e)
        return True
    except Exception as e:
        logger.debug("TVDB v4 episode lookup failed: %s", e)
        return False


def _omdb_key() -> str:
    """The configured OMDB key, or ''. Kept separate from the OMDB lookups
    so the reason codes can distinguish not-configured from no-match
    without spending a request."""
    try:
        from subliminal_patch.refiners.omdb import _resolve_omdb_apikey

        return _resolve_omdb_apikey() or ""
    except Exception:
        return ""


def _tmdb_lookup_by_imdb(video, media_type: str) -> bool:
    """Resolve series/title through TMDB find, keyless: the app ships its
    own read-only TMDB key (app.tmdb), the same one Discover authenticates
    with, so library-miss searches resolve on any install with nothing
    configured. Best-effort; never raises.

    An episode imdb resolves through tv_episode_results -> the show's
    /tv/{id} record (season and episode numbers included); a series imdb
    through tv_results directly; a movie through movie_results. Success
    means the video's series (title for movies) is populated.
    """
    try:
        from app.tmdb import api_key

        imdb = _tt(
            getattr(video, "series_imdb_id", None) or getattr(video, "imdb_id", None)
        )
        if not imdb:
            return False
        import requests

        r = requests.get(
            f"https://api.themoviedb.org/3/find/{imdb}",
            params={"api_key": api_key(), "external_source": "imdb_id"},
            timeout=5,
        )
        if r.status_code != 200:
            logger.debug("compat TMDB find %s -> HTTP %s", imdb, r.status_code)
            return False
        data = r.json()
        if media_type == "episode":
            episode = (data.get("tv_episode_results") or [None])[0]
            if episode:
                if not getattr(video, "season", None):
                    try:
                        sn = int(episode.get("season_number") or 0)
                        if sn:
                            video.season = sn
                    except (TypeError, ValueError):
                        pass
                if not getattr(video, "episode", None):
                    try:
                        en = int(episode.get("episode_number") or 0)
                        if en:
                            video.episode = en
                    except (TypeError, ValueError):
                        pass
                if not getattr(video, "title", None) and episode.get("name"):
                    video.title = episode["name"]
                show_id = episode.get("show_id")
                if show_id:
                    try:
                        video.series_tmdb_id = int(show_id)
                    except (TypeError, ValueError):
                        pass
                    if _tmdb_series_name(video, show_id):
                        return True
            series = (data.get("tv_results") or [None])[0]
            if series and series.get("name"):
                # The client sent a series id; name the series directly.
                video.series = series["name"]
                if not getattr(video, "year", None) and series.get("first_air_date"):
                    try:
                        video.year = int(str(series["first_air_date"])[:4])
                    except (TypeError, ValueError):
                        pass
                return True
            return False
        movie = (data.get("movie_results") or [None])[0]
        if movie:
            # Providers with a TMDB id fallback (SubDL) only retry when the
            # video carries the id, so keep the one this lookup resolved.
            if not getattr(video, "tmdb_id", None) and movie.get("id"):
                try:
                    video.tmdb_id = int(movie["id"])
                except (TypeError, ValueError):
                    pass
            if not getattr(video, "title", None) and movie.get("title"):
                video.title = movie["title"]
            if not getattr(video, "year", None) and movie.get("release_date"):
                try:
                    video.year = int(str(movie["release_date"])[:4])
                except (TypeError, ValueError):
                    pass
        return bool(getattr(video, "title", None))
    except Exception as e:
        logger.debug("compat TMDB find failed: %s", e)
        return False


def _tmdb_series_name(video, show_id) -> bool:
    """Hydrate the series name/year from TMDB's /tv/{id} record. Never raises."""
    try:
        from app.tmdb import api_key
        import requests

        r = requests.get(
            f"https://api.themoviedb.org/3/tv/{show_id}",
            params={"api_key": api_key()},
            timeout=5,
        )
        if r.status_code != 200:
            logger.debug("compat TMDB tv %s -> HTTP %s", show_id, r.status_code)
            return False
        data = r.json() or {}
        if not data.get("name"):
            return False
        if not getattr(video, "series", None):
            video.series = data["name"]
        if not getattr(video, "year", None) and data.get("first_air_date"):
            try:
                video.year = int(str(data["first_air_date"])[:4])
            except (TypeError, ValueError):
                pass
        return True
    except Exception as e:
        logger.debug("compat TMDB tv lookup failed: %s", e)
        return False


def _omdb_episode_to_series_imdb(video) -> str | None:
    """When the client sends the episode's imdb_id, OMDB tells us the
    series' imdb_id via the `seriesID` field. Also populates year /
    episode title as a side-effect. A series-root record populates
    video.series itself and returns None: the caller's id already was the
    series id, so there is no parent to retry with. Returns the series
    imdb ('tt...') or None on any failure / no-key. Safe to call without
    OMDB configured."""
    try:
        from subliminal_patch.refiners.omdb import _resolve_omdb_apikey

        apikey = _resolve_omdb_apikey()
        if not apikey:
            return None
        imdb = _tt(
            getattr(video, "series_imdb_id", None) or getattr(video, "imdb_id", None)
        )
        if not imdb:
            return None
        import requests

        r = requests.get(
            "https://www.omdbapi.com/", params={"i": imdb, "apikey": apikey}, timeout=5
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("Response") != "True":
            return None
        # Year on the episode record is the air year; good enough as a
        # fallback when TVDB doesn't know the show.
        if not getattr(video, "year", None):
            try:
                video.year = int(str(data.get("Year", ""))[:4])
            except (TypeError, ValueError):
                pass
        # An episode record carries the episode title; the series title we
        # get from TVDB or TMDB. A series record carries the series title
        # itself, so it lands in video.series where providers read it.
        if data.get("Type") == "series":
            if not getattr(video, "series", None) and data.get("Title"):
                video.series = data["Title"]
        elif not getattr(video, "title", None):
            video.title = data.get("Title") or None
        # OMDB episode records carry Season / Episode numbers as strings;
        # populate them when the client didn't send season_number /
        # episode_number (which is exactly when we took this path).
        if not getattr(video, "season", None):
            try:
                season = int(data.get("Season", "") or 0)
                if season:
                    video.season = season
            except (TypeError, ValueError):
                pass
        if not getattr(video, "episode", None):
            try:
                episode = int(data.get("Episode", "") or 0)
                if episode:
                    video.episode = episode
            except (TypeError, ValueError):
                pass
        series_id = data.get("seriesID")
        if series_id and str(series_id).startswith("tt"):
            return str(series_id)
        # If OMDB says this is actually a series root (not an episode),
        # the caller's series_imdb_id is already correct.
        return None
    except Exception as e:
        logger.debug("compat OMDB episode->series lookup failed: %s", e)
        return None


def _omdb_lookup_by_imdb(video) -> None:
    """Query OMDB by imdb_id directly (`?i=tt...`) and populate title/year.
    Requires settings.omdb.apikey or OMDB_API_KEY env. No-op without a key;
    TMDB find carries the keyless path, so this is extra coverage for
    configured installs, never a requirement."""
    try:
        from subliminal_patch.refiners.omdb import _resolve_omdb_apikey

        apikey = _resolve_omdb_apikey()
        if not apikey:
            return
        imdb = _tt(getattr(video, "imdb_id", None))
        if not imdb:
            return
        import requests

        r = requests.get(
            "https://www.omdbapi.com/", params={"i": imdb, "apikey": apikey}, timeout=5
        )
        if r.status_code != 200:
            return
        data = r.json()
        if data.get("Response") != "True":
            return
        if not getattr(video, "title", None):
            video.title = data.get("Title") or ""
        if not getattr(video, "year", None):
            try:
                video.year = int(str(data.get("Year", ""))[:4])
            except (TypeError, ValueError):
                pass
    except Exception as e:
        logger.debug("compat OMDB-by-imdb lookup failed: %s", e)


# Providers whose check() passes for a virtual video but that physically
# cannot produce results without the file on disk. Skipping them at fanout
# time frees a thread-pool slot and cuts wall time.
_SKIP_FOR_VIRTUAL_VIDEO = frozenset({"embeddedsubtitles", "autotranslate"})

# Reserved provider name addressing locally-stored subtitles in the allow-list /
# exclude knobs. Locals are not a pool provider, so they are governed by this
# name: with an allow-list active they are served only when it lists `local`;
# with no allow-list they follow serve_local_subs unless `local` is excluded.
LOCAL_PROVIDER = "local"


# Release facts a chosen local copy may contribute, and the guessit key each
# one is read from. Identity is deliberately absent: a copy refines how a
# release is described, never which title, episode or numbering was confirmed.
COPY_RELEASE_ATTRIBUTES = (
    ("release_group", "release_group"),
    ("source", "source"),
    ("resolution", "screen_size"),
    ("video_codec", "video_codec"),
    ("audio_codec", "audio_codec"),
    ("edition", "edition"),
    ("streaming_service", "streaming_service"),
    ("other", "other"),
)
_COPY_STORED_COLUMNS = (
    ("source", "source"),
    ("resolution", None),
    ("video_codec", "video_codec"),
    ("audio_codec", "audio_codec"),
)


def _copy_release_hints(text: str) -> dict:
    """Bounded string parsing of one release-bearing name, nothing more."""
    if not isinstance(text, str) or not text.strip() or len(text) > 500:
        return {}
    return _guessit_filename(text.strip())


def refine_video_with_copy(video, copy_facts: dict):
    """Supplement one prebuilt title target with facts from a chosen local copy.

    Only release description, file name, observed size and, when it was
    computed, the content hash are contributed. Title, series, season, episode
    and every external identifier are left exactly as the confirmed target
    established them, so a copy can never redirect the search to another work.

    Every fact comes from the copy the reader picked: the mapped path's own
    file name first, then its scene name, then the stored release columns. No
    refiner registry, no media probe, no cache write and no network call.

    ``Video.name`` is read-only and takes part in the video's hash, so the
    chosen copy's path is supplied to ``_build_video`` at construction instead
    of being assigned here.
    """
    from subtitles.refiners.utils import convert_to_guessit

    path = copy_facts.get("path") or ""
    hints = _copy_release_hints(os.path.basename(path))
    scene = _copy_release_hints(copy_facts.get("release"))
    for attribute, key in COPY_RELEASE_ATTRIBUTES:
        for source in (hints, scene):
            value = source.get(key)
            if value and getattr(video, attribute, None) in (None, "", []):
                setattr(video, attribute, value)
    for attribute, key in _COPY_STORED_COLUMNS:
        stored = copy_facts.get(attribute)
        # convert_to_guessit returns its argument unchanged on a miss, and the
        # column can hold the literal string "None" from an older writer.
        if not stored or stored == "None" or getattr(video, attribute, None):
            continue
        setattr(video, attribute, convert_to_guessit(key, stored) if key else stored)
    size = copy_facts.get("observed_size")
    if isinstance(size, int) and size > 0:
        video.size = size
    if copy_facts.get("file_hash"):
        _apply_client_moviehash(video, copy_facts["file_hash"])
    return video


def search_wall_seconds() -> int:
    """How long one fanout may run, clamped the way the fanout clamps it.

    A caller that hands something out while the search is still running needs
    this number too, and two copies of the clamp would drift.
    """
    return max(5, min(120, int(settings.compat_endpoint.search_timeout_seconds)))


def search_title(video, languages, pool, providers, on_outcome):
    """Search a prebuilt title target using the shared bounded provider executor."""
    # Imported here for the same reason discover.search._coverage does it: the
    # API blueprint imports every namespace eagerly, and a module-level import
    # of the health tracker drags provider internals into modules whose tests
    # replace subliminal_patch with a bounded stub.
    from subliminal_patch.provider_health import get_tracker

    health = get_tracker()
    wall = search_wall_seconds()
    return list_all_subtitles_parallel(
        [video],
        set(languages),
        pool,
        per_provider_timeout=max(3, int(wall * 0.6)),
        wall_timeout=wall,
        exclude_providers=set(pool.providers) - set(providers),
        # Without this the tracker only ever read: discover.search consults
        # currently_discarded() while nothing fed record(), so the escalating
        # discard could never engage no matter how badly a provider behaved.
        on_result=health.record,
        on_outcome=on_outcome,
    ).get(video, [])


def _do_fanout(
    imdb_id,
    season,
    episode,
    languages,
    media_type,
    query=None,
    moviehash=None,
    moviebytesize=None,
    series_anidb_id=None,
    series_anidb_episode_id=None,
    moviehash_match=None,
    requested_languages=None,
    exclude_providers=None,
    timeout_seconds=None,
    only_providers=None,
    sports_match=_UNRESOLVED_SPORTS,
):
    from subliminal_patch.provider_health import get_tracker as _get_health_tracker
    from subliminal_patch.score import ComputeScore, MAX_SCORES

    health = _get_health_tracker()
    # restore_available, for the same reason Discover asks for it. Any pool
    # reset, a settings save, a provider toggle or a Hub configuration change,
    # is served by the next fanout building a pool from the providers that are
    # searchable right then, so a provider serving out a backoff at that moment
    # is left out of a membership list nothing else ever adds to. On this path
    # that is permanent: the exclusion below is re-checked per fanout, while
    # nothing re-checked the way back in, so one provider's backoff plus one
    # unrelated save dropped it from every compat search for the life of the
    # process. Adoption still goes through provider_is_usable, so the backoff
    # itself is served out in full.
    pool = _get_compat_pool(restore_available=True)
    video = _build_video(
        imdb_id,
        season,
        episode,
        media_type,
        query=query,
        moviehash=moviehash,
        moviebytesize=moviebytesize,
        series_anidb_id=series_anidb_id,
        series_anidb_episode_id=series_anidb_episode_id,
    )
    health_discarded = health.currently_discarded()
    video_has_file = bool(
        getattr(video, "name", None) and os.path.exists(getattr(video, "name", ""))
    )
    # Per-request / per-key provider exclusion (Distribution Hub req #1) is
    # unioned with the health-discard set and the virtual-video skip list.
    requested_exclude = {
        str(p).strip() for p in (exclude_providers or []) if str(p).strip()
    }
    # The adoption gate only guards the way IN. It is consulted when a name is
    # missing from pool.providers and has to be adopted, which is exactly the
    # case a throttled provider is not in: this pool is a process-lifetime
    # singleton, so a provider that was healthy when it was built stays in
    # pool.providers for as long as the process lives, and the fanout submits
    # every member. Writing the throttle table therefore took that provider out
    # of the library search and out of Discover's coverage while this path went
    # on asking it on every request, with the rest of Bazarr reporting it as
    # throttled. Re-check the membership we already hold, per fanout, against
    # the same gate.
    throttled = {name for name in pool.providers if not provider_is_usable(name)}
    virtual_skip = set()
    if not video_has_file:
        from provider_hub.traits import provider_traits

        virtual_skip = set(_SKIP_FOR_VIRTUAL_VIDEO) | {
            name
            for name in pool.providers
            if provider_traits(name).generated_subtitle
            or provider_traits(name).local_only
        }
    exclude = health_discarded | requested_exclude | throttled | virtual_skip
    # Per-request / per-key allow-list (only_providers). None means no allow-list
    # (every enabled provider is in play); a list (even empty) scopes the search
    # to exactly those names, so everything else the pool knows about is excluded.
    # An allow-list that matches nothing leaves the full pool excluded, yielding
    # an empty result set (contract-safe: data == []). It only NARROWS - the
    # operator's per-key exclusions and the health/virtual skips above remain
    # subtracted on top.
    #
    # `local` (LOCAL_PROVIDER) addresses on-disk subtitles, which are not a pool
    # provider: with an allow-list active, locals are served only when it lists
    # `local`; with no allow-list, locals follow serve_local_subs unless `local`
    # is explicitly excluded.
    if only_providers is not None:
        requested_only = {str(p).strip() for p in only_providers if str(p).strip()}
        exclude |= set(pool.providers) - requested_only
        local_allowed = (
            LOCAL_PROVIDER in requested_only and LOCAL_PROVIDER not in requested_exclude
        )
    else:
        requested_only = None
        local_allowed = LOCAL_PROVIDER not in requested_exclude
    logger.info(
        "compat fanout: video=%r lang=%s providers=%d health_skipped=%s throttled=%s "
        "req_excluded=%s req_only=%s local_allowed=%s",
        video,
        [str(l) for l in languages],  # noqa: E741
        len(pool.providers),
        sorted(health_discarded) or "[]",
        sorted(throttled) or "[]",
        sorted(requested_exclude) or "[]",
        "none" if requested_only is None else (sorted(requested_only) or "[]"),
        local_allowed,
    )

    stats: dict[str, tuple[str, int]] = {}

    def _on_result(name, outcome, latency_ms):
        stats[name] = (outcome, latency_ms)
        health.record(name, outcome, latency_ms)

    # Per-request / per-key timeout override (req #2), clamped to the same
    # [5, 120] bounds the search_timeout_seconds validator enforces.
    if timeout_seconds:
        wall = max(5, min(120, int(timeout_seconds)))
    else:
        wall = int(settings.compat_endpoint.search_timeout_seconds)
    per_provider = max(3, int(wall * 0.6))
    results = list_all_subtitles_parallel(
        [video],
        set(languages),
        pool,
        per_provider_timeout=per_provider,
        wall_timeout=wall,
        exclude_providers=exclude,
        on_result=_on_result,
    )

    if stats:
        compact = ", ".join(f"{n}={o}:{l}ms" for n, (o, l) in sorted(stats.items()))  # noqa: E741
        logger.info("compat fanout complete: %s", compact)

    subs = []
    for v, sub_list in results.items():  # noqa: PERF102
        subs.extend(sub_list)

    # moviehash_match filtering: "only" drops every non-hash row. This
    # is what makes Jellyfin's "perfect match" toggle work: without the
    # filter, plugin sees all results and filters client-side on the
    # all-False moviehash_match field, which historically eliminated
    # everything.
    def _has_hash(s):
        try:
            return "hash" in (getattr(s, "matches", None) or set())
        except TypeError:
            return False

    if moviehash_match == "only":
        subs = [s for s in subs if _has_hash(s)]

    # Project Bazarr's real score into attributes.ratings so the plugin's
    # sort (moviehash_match -> download_count -> ratings) has something
    # meaningful beyond the first two keys.
    compute = ComputeScore()
    max_score = MAX_SCORES["episode" if media_type == "episode" else "movie"]

    # Pick a single requested_language for the mapper. The plugin sends
    # one language per search anyway (BCP-47), so when there's only one
    # entry we preserve its region subtag.
    req_lang_map = _build_requested_language_map(requested_languages or [])

    entries = []
    for sub in subs:
        file_id = auth.mint_file_id(
            provider=getattr(sub, "provider_name", "unknown"),
            native_id=getattr(sub, "id", ""),
            language=str(getattr(sub, "language", "")),
            release_info=getattr(sub, "release_info", "") or "",
            subtitle=sub,
        )
        try:
            matches = (
                sub.get_matches(video)
                if hasattr(sub, "get_matches")
                else (getattr(sub, "matches", None) or set())
            )
        except Exception:
            matches = getattr(sub, "matches", None) or set()
        try:
            score, _sc_no_hash = compute(matches, sub, video)
        except Exception:
            score = 0
        # Popularity augment: when the virtual video has no source file,
        # ComputeScore collapses every sub with the same matches to the
        # same number, so the plugin's tertiary sort (ratings) has nothing
        # to rank on. A log-scaled download_count boost differentiates
        # community-validated subs without ever exceeding a real
        # release_group match (20 pts). Subs with no count stay at raw
        # score.
        try:
            dc = int(getattr(sub, "download_count", 0) or 0)
            if dc > 0:
                import math

                score = int(score) + min(20, int(math.log10(dc + 1) * 4))
        except (TypeError, ValueError):
            pass
        sub_lang = getattr(sub, "language", None)
        sub_alpha2 = getattr(sub_lang, "alpha2", None) or ""
        req_lang = req_lang_map.get(sub_alpha2)
        if req_lang and "-" in req_lang:
            sub_country = (
                getattr(getattr(sub_lang, "country", None), "alpha2", None) or ""
            )
            req_region = req_lang.split("-", 1)[1].upper()
            if sub_country and sub_country.upper() != req_region:
                req_lang = None
        entries.append(
            M.subtitle_to_os_entry(
                sub,
                file_id,
                media_type,
                imdb_id,
                season,
                episode,
                video=video,
                hash_matched=_has_hash(sub),
                score=(int(score), int(max_score)),
                requested_language=req_lang,
            )
        )
    # Surface locally-stored subtitles alongside provider results when the
    # operator hasn't disabled the feature. Locals carry a synthetic high
    # download_count, so the existing single-key sort below pins them to
    # the top of the list naturally.
    if local_allowed and bool(settings.compat_endpoint.serve_local_subs):
        try:
            local_entries = search_local(
                imdb_id=imdb_id,
                season=season,
                episode=episode,
                media_type=media_type,
                languages=requested_languages or [],
                query=query,
                moviehash=moviehash,
                moviehash_match=moviehash_match,
                sports_match=sports_match,
            )
        except Exception as e:
            logger.warning(
                "compat: search_local failed (continuing without locals): %s", e
            )
            local_entries = []
        if local_entries:
            entries = local_entries + entries
    entries.sort(key=lambda e: -int(e["attributes"].get("download_count", 0)))
    return M.search_envelope(entries, per_page=50, page=1)


def _build_requested_language_map(requested_languages: list[str]) -> dict:
    """Map alpha2 -> original BCP-47 code so mapper can preserve region
    subtags like zh-CN.

    When the caller sends multiple variants of the same base (e.g.
    'zh-CN,zh-TW'), we can't safely tag every returned Chinese sub with
    one specific region, so we drop the override for that base and let
    the mapper emit the bare alpha2. The plugin's match is
    case-insensitive on alpha2, so this degrades correctly.
    """
    collected: dict[str, list[str]] = {}
    for code in requested_languages:
        if not code:
            continue
        base = code.split("-", 1)[0].lower()
        collected.setdefault(base, []).append(code)
    out: dict[str, str] = {}
    for base, codes in collected.items():
        if len(codes) == 1:
            out[base] = codes[0]
    return out


def available_providers() -> list[str]:
    """The provider names currently enabled on this install, sorted. Backs the
    /api/v1/providers discovery endpoint so a client can learn the valid names
    for the exclude_providers/only_providers knobs. Fail-soft to [] so a
    provider-config hiccup degrades discovery to 'empty' rather than 500."""
    try:
        return sorted(get_providers_sorted() or [])
    except Exception:
        return []


class SportsSelectionChanged(RuntimeError):
    pass


def search(
    imdb_id: str,
    season,
    episode,
    languages: Iterable[Language],
    media_type: str,
    query: str | None = None,
    moviehash: str | None = None,
    moviebytesize: int | None = None,
    series_anidb_id: int | None = None,
    series_anidb_episode_id: int | None = None,
    moviehash_match: str | None = None,
    requested_languages: list[str] | None = None,
    exclude_providers: list[str] | None = None,
    timeout_seconds: int | None = None,
    only_providers: list[str] | None = None,
) -> dict:
    enabled = get_providers_sorted()
    key = C.build_key(
        media_type,
        imdb_id,
        season,
        episode,
        languages,
        enabled,
        query=query,
        moviehash=moviehash,
        moviebytesize=moviebytesize,
        series_anidb_id=series_anidb_id,
        series_anidb_episode_id=series_anidb_episode_id,
        moviehash_match=moviehash_match,
        requested_languages=requested_languages,
        exclude_providers=exclude_providers,
        timeout_seconds=timeout_seconds,
        only_providers=only_providers,
    )
    local_allowed = LOCAL_PROVIDER not in (exclude_providers or []) and (
        only_providers is None or LOCAL_PROVIDER in only_providers
    )
    check_sports = local_allowed and bool(settings.compat_endpoint.serve_local_subs)
    from .sports import resolve_for_request

    def resolve_sports():
        if check_sports:
            return resolve_for_request(
                imdb_id, season, episode, media_type, query, moviehash, moviehash_match
            )
        return None

    cache_ttl = int(settings.compat_endpoint.cache_ttl_seconds)
    fid_ttl = int(settings.compat_endpoint.file_id_ttl_seconds)
    ttl = min(cache_ttl, fid_ttl)
    fanout_started = False
    for attempt in range(2):
        sports_match = resolve_sports()
        sports_key = sports_match.cache_key() if sports_match is not None else None
        cache_key = key + ":sports:" + sports_key if sports_key is not None else key

        def validate_selection():
            current = resolve_sports()
            current_key = current.cache_key() if current is not None else None
            if current_key != sports_key:
                raise SportsSelectionChanged("Sports selection changed during search")

        def create():
            nonlocal fanout_started
            validate_selection()
            # Bind local results to the match used for this key. Explicit None
            # also matters: a newly appearing sports file cannot enter a native key.
            fanout_started = True
            result = _do_fanout(
                imdb_id,
                season,
                episode,
                languages,
                media_type,
                query=query,
                moviehash=moviehash,
                moviebytesize=moviebytesize,
                series_anidb_id=series_anidb_id,
                series_anidb_episode_id=series_anidb_episode_id,
                moviehash_match=moviehash_match,
                requested_languages=requested_languages,
                exclude_providers=exclude_providers,
                timeout_seconds=timeout_seconds,
                only_providers=only_providers,
                sports_match=sports_match,
            )
            validate_selection()
            return result

        try:
            result = C.compat_region.get_or_create(
                cache_key, creator=create, expiration_time=ttl
            )
            # Cache hits need the same current-selection check as new results.
            validate_selection()
            return result
        except SportsSelectionChanged:
            if attempt == 1 or fanout_started:
                raise
            # Creation exceptions are not cached. Retry once before provider work
            # starts; never spend a second fanout timeout or another admission.


def download(
    file_id, base_host: str = "", remaining: int = 0, reset_iso: str = ""
) -> dict:
    """Resolve the int file_id, mint a short-lived stream token, return a
    download link. No provider fetch happens here - the subtitle is fetched
    only when the client follows the link.

    The link is relative by default (starts with `/api/v1/...`) because
    Bazarr+ can't reliably determine its own public URL behind its supervisor
    proxy. Clients already know the host they connected to. Pass base_host
    to override for callers that want an absolute URL.
    """
    ok, _payload = auth.parse_file_id(file_id)
    if not ok:
        raise FileNotFoundError("file_id invalid or expired")
    if _payload.get("media_type") == "sports":
        from .sports import validate_payload

        try:
            validate_payload(_payload)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise FileNotFoundError("Sports subtitle is no longer available") from exc
        stream_tok = auth.mint_file_stream_token(
            int(file_id), sports_binding=_payload["sports"]["binding"]
        )
    else:
        stream_tok = auth.mint_file_stream_token(int(file_id))
    base_url = (settings.general.base_url or "").rstrip("/")
    path = f"{base_url}/api/v1/download/stream/{quote(stream_tok, safe='')}"
    link = f"{base_host.rstrip('/')}{path}" if base_host else path
    return M.download_response(link, remaining=remaining, reset_iso=reset_iso)


def _fetch_subtitle_bytes(sub) -> bytes:
    """SSRF-guard the provider URL and invoke pool.download_subtitle(sub).

    `sub` is the original Subtitle instance retained from search (stashed in
    the file_id store). Downloading via the pool is the only portable path:
    each provider's `download_subtitle(sub)` knows exactly how to resolve its
    own subtitle's URL, auth, and content encoding - most providers do not
    expose a generic `get_subtitle_by_id` method.
    """
    if sub is None:
        raise FileNotFoundError("subtitle payload missing")

    # SSRF guard: only apply when download_link/url is a full http(s) URL.
    # Many providers store an internal reference (native id, zip name, etc.)
    # in these fields and construct the actual fetch URL inside their own
    # download_subtitle(). Running the guard on a non-URL string would reject
    # perfectly legitimate providers for the wrong reason.
    #
    # Scheme detection is case-insensitive: HTTP clients treat schemes as
    # case-insensitive per RFC 3986, so a hostile provider returning
    # `HTTP://169.254.169.254/...` (uppercase) must NOT slip past the
    # guard just because `startswith` is byte-exact. The request would
    # still hit the cloud-metadata endpoint via pool.download_subtitle()
    # with no SSRF check applied.
    #
    # Also walk the redirect chain via HEAD before invoking the pool. The
    # provider HTTP client follows redirects automatically, so a public
    # URL that 30x-redirects to 127.0.0.1 or 169.254.169.254 would
    # otherwise fetch the private target with no per-hop SSRF check.
    # Pre-resolve every Location and refuse any unsafe hop.
    url = getattr(sub, "download_link", None) or getattr(sub, "url", None)
    if isinstance(url, str) and url[:8].lower().startswith(("http://", "https://")):
        resolve_safe_url(url)  # raises UnsafeURLError on any unsafe hop

    provider_name = getattr(sub, "provider_name", None)
    if not provider_name:
        raise FileNotFoundError("subtitle has no provider_name")

    pool = _get_compat_pool()
    try:
        pool.download_subtitle(sub)
    except Exception as e:
        logger.exception(
            "compat: download_subtitle failed for %s: %s", provider_name, e
        )
        raise

    # Re-validate after download: some providers follow redirects that
    # could land on a private/loopback address, bypassing the pre-download
    # SSRF guard. Check the post-download URL if the provider updated it.
    post_url = getattr(sub, "download_link", None) or getattr(sub, "url", None)
    if (
        isinstance(post_url, str)
        and post_url[:8].lower().startswith(("http://", "https://"))
        and post_url != url
    ):
        assert_safe_outbound(post_url)
    content = getattr(sub, "content", None)
    if not content:
        # Plugin contract: 200 + empty body = "broken subtitle, blocklist
        # this file_id and don't retry". Returning FileNotFoundError ->
        # 404 breaks that signal and the plugin retries on every scan.
        return b""
    return content


def serve_subtitle_content(stream_token: str) -> tuple[bytes, str]:
    """Validate the stream token and return the subtitle bytes + content-type.

    Raises:
        ValueError: stream token invalid or expired
        FileNotFoundError: subtitle not found
        UnsafeURLError: provider URL failed SSRF guard
    """
    ok, payload = auth.parse_file_stream_token(stream_token)
    if not ok:
        raise ValueError("stream token invalid or expired")
    fid = payload.get("fid")
    if fid is None:
        raise ValueError("stream token missing file_id")
    ok, fpayload = auth.parse_file_id(fid)
    if not ok:
        raise FileNotFoundError("file_id expired or not found")

    if fpayload.get("media_type") == "sports" or payload.get("sports") is not None:
        from .sports import serve

        binding = (fpayload.get("sports") or {}).get("binding")
        if (
            fpayload.get("media_type") != "sports"
            or not binding
            or payload.get("sports") != binding
        ):
            raise FileNotFoundError("Sports capability no longer matches its file")
        return serve(fpayload)

    # Local-library payloads carry an explicit kind discriminator; serve
    # them from disk (with on-the-fly format conversion) instead of the
    # provider fanout pool.
    if fpayload.get("kind") == "local":
        from .local_subs import serve_local

        return serve_local(fpayload)

    sub = fpayload.get("sub")
    # Surface the guard symbol so tests can patch it.
    _ = assert_safe_outbound
    blob = _fetch_subtitle_bytes(sub)
    return blob, "application/x-subrip"


def guessit_filename(filename: str) -> dict:
    """Thin wrapper over guessit. Returns a JSON-safe dict.

    Rejects null bytes and filenames >512 chars (defense against path abuse).
    """
    if not filename or "\x00" in filename:
        raise ValueError("filename contains null byte or is empty")
    if len(filename) > 512:
        raise ValueError("filename too long")
    from subliminal_patch.core import guessit as _guessit

    result = _guessit(filename)
    # guessit returns a MatchesDict; coerce to plain dict with JSON-friendly values.
    import json
    from guessit.jsonutils import GuessitEncoder

    return json.loads(json.dumps(dict(result), cls=GuessitEncoder))
