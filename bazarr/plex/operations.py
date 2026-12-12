# coding=utf-8
import logging
import threading
from collections import OrderedDict
from datetime import datetime

import requests
from requests.adapters import HTTPAdapter

from app.config import settings, write_config  # noqa: F401
from plexapi.server import PlexServer

logger = logging.getLogger(__name__)
DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"

# Cache PlexServer instances (and their underlying pooled requests.Session)
# keyed by (baseurl, token, verify). PlexServer is expensive to construct:
# its initialiser performs a /system/status round trip and warms an internal
# metadata cache. plex_set_movie_added_date_now / plex_refresh_item / etc.
# are called once per item processed, so without this cache we were paying
# a fresh TCP+TLS handshake AND a fresh PlexServer init for every item.
#
# The cache is bounded (FIFO eviction) so a credential rotation in the
# settings UI cannot leak stale PlexServer objects forever.
_PLEX_CACHE_MAX_ENTRIES = 4
_plex_cache: "OrderedDict[tuple, PlexServer]" = OrderedDict()
_plex_cache_lock = threading.Lock()


def _build_pooled_session(verify: bool) -> requests.Session:
    """Build a requests.Session backed by an HTTPAdapter that actually pools
    connections, so subsequent calls to the same Plex server reuse the
    existing TCP+TLS connection.

    Retries are disabled (``max_retries=0``) so 5xx/connection failures surface
    immediately to the caller without resending ``X-Plex-Token`` or sleeping
    on ``Retry-After``.

    Redirects are refused outright: this session carries the Plex token on
    every request (operations, refreshes, probes and the status page all
    share it), and a server that answers with a redirect is not the server
    the address was verified for. ``max_redirects = 0`` makes requests raise
    before the next hop is ever contacted."""
    s = requests.Session()
    s.verify = verify
    s.max_redirects = 0
    adapter = HTTPAdapter(
        pool_connections=20,
        pool_maxsize=50,
        max_retries=0,
    )
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


def plex_server_for(baseurl: str, token: str, verify: bool) -> PlexServer:
    """A pooled PlexServer for one explicit endpoint.

    Native destinations carry their own URL and token rather than reading the
    scalar settings, so the cache is keyed the same way but the credentials
    come from the caller. Same cache, same FIFO bound: a destination rotation
    evicts old entries instead of leaking them.

    ``verify`` has no default. Every caller knows which instance it is talking
    to, and a default would let one quietly skip certificate checks.
    """
    cache_key = (baseurl, token, verify)
    with _plex_cache_lock:
        cached = _plex_cache.get(cache_key)
        if cached is not None:
            _plex_cache.move_to_end(cache_key)
            return cached
        session = _build_pooled_session(verify=verify)
        plex_server = PlexServer(baseurl, token, session=session)
        _plex_cache[cache_key] = plex_server
        while len(_plex_cache) > _PLEX_CACHE_MAX_ENTRIES:
            _plex_cache.popitem(last=False)
        return plex_server


def _build_lookup_session(verify: bool) -> requests.Session:
    """A session for one lookup alone, which never resends a request.

    requests' own adapter makes no retries, so each request the guard let
    through is sent once, and a redirect is refused before the next hop, as
    on the pooled session."""
    s = requests.Session()
    s.verify = verify
    s.max_redirects = 0
    return s


class _GuardedSession:
    """A session that runs a guard before every request sent over it.

    plexapi sends every request through ``PlexServer.query`` with the
    session's get, post, put or delete, and touches nothing else on it, so
    these four are all a server built over this can send with. Anything
    else is missing rather than passed through unguarded. ``close`` sends
    nothing; it lets the owner release the connection.
    """

    def __init__(self, session, guard):
        self._session = session
        self._guard = guard

    def get(self, *args, **kwargs):
        self._guard()
        return self._session.get(*args, **kwargs)

    def post(self, *args, **kwargs):
        self._guard()
        return self._session.post(*args, **kwargs)

    def put(self, *args, **kwargs):
        self._guard()
        return self._session.put(*args, **kwargs)

    def delete(self, *args, **kwargs):
        self._guard()
        return self._session.delete(*args, **kwargs)

    def close(self):
        self._session.close()


def plex_guarded_server_for(
    baseurl: str, token: str, verify: bool, guard, timeout=None
) -> PlexServer:
    """A PlexServer of its own that runs ``guard`` before each request it sends.

    Its first request is the root document the initialiser fetches, so the
    guard runs before that too. It sends over a session of its own, not the
    pooled one, and that costs the lookup a fresh connection. The pooled
    adapter resends a request answered 502, 503 or 504, or cut off by a
    timeout or a dropped connection, inside the one call the guard ran
    before, and after a 503 it first sleeps whatever Retry-After the server
    asks, up to six hours. The resend carries the token with no guard run
    for it, long after the row may have been held or edited, so a lookup
    sends over :func:`_build_lookup_session`, which never resends. The
    cached client is not handed the guard either: refreshes and probes
    share it and run guards of their own.

    ``timeout`` is the lookup's own, for every request this server sends;
    None leaves plexapi's default. The caller closes the server's session
    once the lookup ends. A server that fails to connect is never handed
    over, so its session is closed here.
    """
    session = _build_lookup_session(verify=verify)
    try:
        return PlexServer(
            baseurl, token, session=_GuardedSession(session, guard), timeout=timeout
        )
    except BaseException:
        session.close()
        raise


def plex_server_identity(baseurl: str, token: str, verify: bool) -> tuple:
    """Read a Plex server's own name and version now, not when it was pooled.

    ``PlexServer`` fills friendlyName and version once, from the root document
    its initialiser fetches, and nothing it does afterwards re-reads them.
    Listing library sections certainly does not. So a pooled client keeps
    answering with whatever the server said when that client was built, and a
    Plex upgraded in place, same URL, same token, would report its old version
    until the entry is evicted or Bazarr restarts.

    Asking the server again is one small request, and it goes over the session
    the cached client already holds, so the connection pooling that the cache
    exists for is untouched. Dropping the client instead would pay a fresh
    TCP and TLS handshake plus a full PlexServer init, which is the cost the
    cache was added to avoid.
    """
    server = plex_server_for(baseurl, token, verify)
    root = server.query(server.key)
    attrib = getattr(root, "attrib", None) or {}
    return attrib.get("friendlyName") or "", attrib.get("version") or ""


def plex_account_verify_ssl() -> bool:
    """Whether to verify TLS for the Plex server the account connects to.

    Every function in this module connects with the account's own settings,
    and the media server instance the account owns, ``plex.instance_id``, is
    that same server. Its "Verify SSL" checkbox is the user's choice for it,
    the one the refresh client and the connection test already follow. It is
    read on every call, so a change takes effect on the next one.

    An account with no instance of its own has no such checkbox, so the
    legacy ``plex.verify_ssl`` setting decides, and it defaults to off. A
    database error is raised rather than read as off: guessing would switch
    verification off for someone who turned it on.
    """
    instance_id = settings.plex.get("instance_id", "")
    if isinstance(instance_id, str) and instance_id:
        from sqlalchemy import select
        from app.database import TableMediaServerInstances, database

        verify = database.execute(
            select(TableMediaServerInstances.verify_ssl).where(
                TableMediaServerInstances.id == instance_id,
                TableMediaServerInstances.kind == "plex",
            )
        ).scalar_one_or_none()
        if verify is not None:
            return bool(verify)
    return settings.plex.get("verify_ssl", False) is True


def get_plex_server() -> PlexServer:
    """Connect to the Plex server and return the server instance.

    Credentials live encrypted at rest via secret_store and are decrypted
    into the live settings object at boot, so this function reads
    plain-text apikey / token directly from settings - no per-call
    decryption ceremony, no auto-encrypt branch, no encryption_key /
    apikey_encrypted bookkeeping.

    TLS verification follows the account's own Plex instance, see
    :func:`plex_account_verify_ssl`.

    The constructed PlexServer (and its pooled Session) is cached by
    (baseurl, token, verify) so a sync that touches many items does not
    rebuild the server connection for each one, and ticking or clearing
    "Verify SSL" gets a new connection rather than the old one. The cache is
    FIFO-bounded so a settings rotation evicts old entries.
    """
    try:
        # The method, the address, the credential and the TLS choice are one
        # snapshot under the account lock, the one every account save holds,
        # so an address-and-key replacement landing between two reads cannot
        # pair one account's address with another's key: the connection
        # carries the snapshot's own credential to its own address. The
        # account branch reads its addresses and credential in one call and
        # follows the same snapshot. The plex.tv ask itself runs outside the
        # lock, because it is a network request no lock may be held across:
        # sign-ins and instance saves must not wait on a connection being
        # built.
        from media_servers.plex_account import ACCOUNT_LOCK

        with ACCOUNT_LOCK:
            auth_method = settings.plex.get("auth_method", "apikey")
            verify = plex_account_verify_ssl()

            if auth_method == "oauth":
                if not settings.plex.get("token"):
                    raise ValueError(
                        "OAuth token not found. Please re-authenticate with Plex."
                    )
                baseurl = settings.plex.get("server_url")
                if not baseurl:
                    raise ValueError(
                        "Server URL not configured. Please select a Plex server."
                    )
                token = settings.plex.get("token")
            else:
                protocol = "https://" if settings.plex.ssl else "http://"
                baseurl = f"{protocol}{settings.plex.ip}:{settings.plex.port}"

                credential = settings.plex.get("apikey")
                if not credential:
                    raise ValueError(
                        "API key not configured. Please configure Plex authentication."
                    )

        if auth_method == "oauth":
            # The account token goes only to an address plex.tv lists for the
            # signed-in account, and to the URI plex.tv listed for it rather
            # than the stored string on its word. The answer is remembered per
            # credential, so this costs one plex.tv call per start. The
            # credential it verified is the one this connection sends.
            from media_servers.plex_account import verified_server_addresses

            addresses, status, credential = verified_server_addresses(settings)
            if (
                status != "ok"
                or not addresses
                or not credential
                or not credential.strip()
            ):
                raise ValueError(
                    "Plex does not list the saved server address for the "
                    "signed-in account. Choose the server again on the Plex card."
                )
            with ACCOUNT_LOCK:
                # A sign-in or a sign-out can land while plex.tv was being
                # asked, so the captured account is confirmed against what is
                # stored before anything connects with the answer: the answer
                # belongs to the account it was asked about, and a sign-in
                # landing between the ask and the send stops the connection
                # rather than letting the older account's listing carry its
                # credential.
                if (
                    settings.plex.get("auth_method", "apikey") != "oauth"
                    or settings.plex.get("token") != token
                ):
                    raise ValueError(
                        "The Plex account changed while its server address "
                        "was being read. Start the connection again."
                    )
            baseurl = addresses[0]

        return plex_server_for(baseurl, credential, verify)

    except Exception as e:
        logger.error(f"Failed to connect to Plex server: {e}")  # noqa: G004
        raise


def update_added_date(video, added_date: str) -> None:
    """Update the added date of a video in Plex."""
    try:
        updates = {"addedAt.value": added_date}
        video.edit(**updates)
        logger.info(f"Updated added date for {video.title} to {added_date}")  # noqa: G004
    except Exception as e:
        logger.error(f"Failed to update added date for {video.title}: {e}")  # noqa: G004
        raise


def plex_set_movie_added_date_now(movie_metadata) -> None:
    """
    Update the added date of a movie in Plex to the current datetime.
    Searches across all configured movie libraries.

    :param movie_metadata: Metadata object containing the movie's IMDb ID.
    """
    try:
        plex = get_plex_server()
        movie_libraries = settings.plex.movie_library

        # Ensure we have a list
        if not isinstance(movie_libraries, list):
            movie_libraries = [movie_libraries] if movie_libraries else []

        if not movie_libraries:
            logger.debug("No movie libraries configured in Plex settings")
            return

        # Search through all configured movie libraries
        for library_name in movie_libraries:
            if not library_name:  # Skip empty strings
                continue

            try:
                library = plex.library.section(library_name)
                video = library.getGuid(guid=movie_metadata.imdbId)
                update_added_date(video, datetime.now().strftime(DATETIME_FORMAT))
                logger.debug(
                    f"Updated added date for movie in library '{library_name}'"  # noqa: G004
                )
                return  # Success - no need to check other libraries
            except Exception as lib_error:
                # Movie not found in this library, try next one
                logger.debug(
                    f"Movie not found in library '{library_name}': {lib_error}"  # noqa: G004
                )
                continue

        # If we get here, movie wasn't found in any library
        logger.warning(
            f"Movie with IMDB ID {movie_metadata.imdbId} not found in any configured Plex movie library"  # noqa: G004
        )

    except Exception as e:
        logger.error(f"Error in plex_set_movie_added_date_now: {e}")  # noqa: G004


def plex_set_episode_added_date_now(episode_metadata) -> None:
    """
    Update the added date of a TV episode in Plex to the current datetime.
    Searches across all configured series libraries.

    :param episode_metadata: Metadata object containing the episode's IMDb ID, season, and episode number.
    """
    try:
        plex = get_plex_server()
        series_libraries = settings.plex.series_library

        # Ensure we have a list
        if not isinstance(series_libraries, list):
            series_libraries = [series_libraries] if series_libraries else []

        if not series_libraries:
            logger.debug("No series libraries configured in Plex settings")
            return

        # Search through all configured series libraries
        for library_name in series_libraries:
            if not library_name:  # Skip empty strings
                continue

            try:
                library = plex.library.section(library_name)
                show = library.getGuid(episode_metadata.imdbId)
                episode = show.episode(
                    season=episode_metadata.season, episode=episode_metadata.episode
                )
                update_added_date(episode, datetime.now().strftime(DATETIME_FORMAT))
                logger.debug(
                    f"Updated added date for episode in library '{library_name}'"  # noqa: G004
                )
                return  # Success - no need to check other libraries
            except Exception as lib_error:
                # Show not found in this library, try next one
                logger.debug(f"Show not found in library '{library_name}': {lib_error}")  # noqa: G004
                continue

        # If we get here, show wasn't found in any library
        logger.warning(
            f"Show with IMDB ID {episode_metadata.imdbId} not found in any configured Plex series library"  # noqa: G004
        )

    except Exception as e:
        logger.error(f"Error in plex_set_episode_added_date_now: {e}")  # noqa: G004


def plex_update_library(is_movie_library: bool) -> None:
    """
    Trigger a library update for the specified library type.
    Updates all configured libraries of the given type.

    :param is_movie_library: True for movie library, False for series library.
    """
    try:
        plex = get_plex_server()
        library_names = (
            settings.plex.movie_library
            if is_movie_library
            else settings.plex.series_library
        )

        # Ensure we have a list
        if not isinstance(library_names, list):
            library_names = [library_names] if library_names else []

        if not library_names:
            library_type = "movie" if is_movie_library else "series"
            logger.debug(f"No {library_type} libraries configured in Plex settings")  # noqa: G004
            return

        # Update all configured libraries
        updated_count = 0
        for library_name in library_names:
            if not library_name:  # Skip empty strings
                continue

            try:
                library = plex.library.section(library_name)
                library.update()
                logger.info(f"Triggered update for library: {library_name}")  # noqa: G004
                updated_count += 1
            except Exception as lib_error:
                logger.error(f"Failed to update library '{library_name}': {lib_error}")  # noqa: G004
                continue

        if updated_count > 0:
            logger.debug(f"Successfully triggered update for {updated_count} libraries")  # noqa: G004
        else:
            logger.warning("Failed to update any Plex libraries")

    except Exception as e:
        logger.error(f"Error in plex_update_library: {e}")  # noqa: G004


def plex_update_sports_library() -> None:
    """Trigger a library update for every configured Plex sports library.

    A sports event carries no IMDB id, so ``plex_refresh_item`` has nothing to
    resolve the item with; scanning each configured sports section is the
    equivalent refresh for the sports content in it.
    """
    try:
        plex = get_plex_server()
        library_names = settings.plex.sports_library

        # Ensure we have a list
        if not isinstance(library_names, list):
            library_names = [library_names] if library_names else []

        if not library_names:
            logger.debug("No sports libraries configured in Plex settings")
            return

        # Update all configured sports libraries
        updated_count = 0
        for library_name in library_names:
            if not library_name:  # Skip empty strings
                continue

            try:
                library = plex.library.section(library_name)
                library.update()
                logger.info(f"Triggered update for sports library: {library_name}")  # noqa: G004
                updated_count += 1
            except Exception as lib_error:
                logger.error(
                    f"Failed to update sports library '{library_name}': {lib_error}"  # noqa: G004
                )
                continue

        if updated_count > 0:
            logger.debug(
                f"Successfully triggered update for {updated_count} sports libraries"  # noqa: G004
            )
        else:
            logger.warning("Failed to update any Plex sports libraries")

    except Exception as e:
        logger.error(f"Error in plex_update_sports_library: {e}")  # noqa: G004


def plex_refresh_item(
    imdb_id: str, is_movie: bool, season: int = None, episode: int = None
) -> None:
    """
    Refresh a specific item in Plex instead of scanning the entire library.
    This is much more efficient than a full library scan when subtitles are added.
    Searches across all configured libraries of the appropriate type.

    :param imdb_id: IMDB ID of the content
    :param is_movie: True for movie, False for TV episode
    :param season: Season number for TV episodes
    :param episode: Episode number for TV episodes
    """
    try:
        plex = get_plex_server()
        library_names = (
            settings.plex.movie_library if is_movie else settings.plex.series_library
        )

        # Ensure we have a list
        if not isinstance(library_names, list):
            library_names = [library_names] if library_names else []

        if not library_names:
            library_type = "movie" if is_movie else "series"
            logger.debug(f"No {library_type} libraries configured in Plex settings")  # noqa: G004
            return

        # Search through all configured libraries
        for library_name in library_names:
            if not library_name:  # Skip empty strings
                continue

            try:
                library = plex.library.section(library_name)

                if is_movie:
                    # Refresh specific movie
                    item = library.getGuid(f"imdb://{imdb_id}")
                    item.refresh()
                    logger.info(
                        f"Refreshed movie in '{library_name}': {item.title} (IMDB: {imdb_id})"  # noqa: G004
                    )
                    return  # Success - no need to check other libraries
                else:
                    # Refresh specific episode
                    show = library.getGuid(f"imdb://{imdb_id}")
                    episode_item = show.episode(season=season, episode=episode)
                    episode_item.refresh()
                    logger.info(
                        f"Refreshed episode in '{library_name}': {show.title} S{season:02d}E{episode:02d} (IMDB: {imdb_id})"  # noqa: G004
                    )
                    return  # Success - no need to check other libraries

            except Exception as lib_error:
                # Item not found in this library, try next one
                logger.debug(f"Item not found in library '{library_name}': {lib_error}")  # noqa: G004
                continue

        # If we get here, item wasn't found in any library - fall back to full update
        logger.warning(
            f"Item (IMDB: {imdb_id}) not found in any configured library, falling back to library update"  # noqa: G004
        )
        plex_update_library(is_movie)

    except Exception as e:
        logger.warning(
            f"Failed to refresh specific item (IMDB: {imdb_id}), falling back to library update: {e}"  # noqa: G004
        )
        # Fallback to full library update if specific refresh fails
        plex_update_library(is_movie)
