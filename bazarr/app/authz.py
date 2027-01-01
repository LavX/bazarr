# coding=utf-8
"""Permission catalogue, implication closure, and default-deny route classifier.

Pure Python with zero Flask imports so every decision can be unit-tested
directly alongside the security guard helpers.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# Canonical permission catalogue (never use "tier").
PERMISSIONS: tuple[str, ...] = (
    "discover.search",
    "library.read",
    "subtitles.write",
    "subtitles.translate",
    "library.manage",
    "admin",
)

_PERMISSION_SET: frozenset[str] = frozenset(PERMISSIONS)

# Direct implication edges; close_under_implication computes the transitive closure.
IMPLIES: dict[str, frozenset[str]] = {
    "discover.search": frozenset(),
    "library.read": frozenset(),
    "subtitles.write": frozenset({"library.read"}),
    "subtitles.translate": frozenset({"subtitles.write"}),
    "library.manage": frozenset({"subtitles.write"}),
    "admin": _PERMISSION_SET,
}

# One plain sentence per permission, shared by API metadata and the Roles UI.
DESCRIPTIONS: dict[str, str] = {
    "discover.search": (
        "Search subtitle providers for any title on Discover and download results to your device."
    ),
    "library.read": (
        "Browse series, movies, episodes, sports, history, wanted and blacklist lists, "
        "and view subtitle text (reveals library file names and folder paths)."
    ),
    "subtitles.write": (
        "Download subtitles into the library, upload, create, edit, sync, combine, "
        "promote, blacklist and delete subtitles."
    ),
    "subtitles.translate": "Start, watch and cancel AI subtitle translation jobs.",
    "library.manage": (
        "Change language profiles, scan disks, run wanted searches, mass actions "
        "and library webhooks."
    ),
    "admin": (
        "Manage settings, users, roles, backups, logs, plugins, connections and system tasks."
    ),
}

# Sentinels for routes that do not require a named permission.
PUBLIC = object()
AUTHENTICATED = object()

Requirement = object  # PUBLIC | AUTHENTICATED | frozenset[str]

_DISCOVER = frozenset({"discover.search"})
_LIB_READ = frozenset({"library.read"})
_SUB_WRITE = frozenset({"subtitles.write"})
_TRANSLATE = frozenset({"subtitles.translate"})
_LIB_MANAGE = frozenset({"library.manage"})
_ADMIN = frozenset({"admin"})


def close_under_implication(permissions: Iterable[str]) -> frozenset[str]:
    """Return the transitive implication closure of ``permissions``.

    Raises ``ValueError`` if any item is not in ``PERMISSIONS``.
    """
    closed: set[str] = set()
    stack: list[str] = []
    for perm in permissions:
        if perm not in _PERMISSION_SET:
            raise ValueError(f"Unknown permission: {perm!r}")
        if perm not in closed:
            closed.add(perm)
            stack.append(perm)
    while stack:
        current = stack.pop()
        for implied in IMPLIES[current]:
            if implied not in closed:
                closed.add(implied)
                stack.append(implied)
    return frozenset(closed)


def is_allowed(granted: Iterable[str], requirement: Requirement) -> bool:
    """Return True when ``granted`` satisfies ``requirement``.

    ``PUBLIC`` and ``AUTHENTICATED`` are satisfied by any authenticated
    principal (callers check principal presence separately for
    ``AUTHENTICATED``). Unknown or ``None`` requirements fail closed.
    """
    if requirement is PUBLIC:
        return True
    if requirement is AUTHENTICATED:
        return True
    if isinstance(requirement, (set, frozenset)):
        if not requirement:
            return True
        known = [p for p in granted if p in _PERMISSION_SET]
        closed = close_under_implication(known)
        return requirement.issubset(closed)
    return False


def missing_permission(granted: Iterable[str], requirement: Requirement) -> str | None:
    """Return the deterministic permission name lacking from ``granted``, if any."""
    if not isinstance(requirement, (set, frozenset)):
        return None
    known = [p for p in granted if p in _PERMISSION_SET]
    closed = close_under_implication(known)
    missing = sorted(requirement - closed)
    return missing[0] if missing else None


def normalize_rule(rule: str, *, base_url: str = "") -> str:
    """Normalise a Flask URL rule for lookup in ``ROUTES``.

    Collapses duplicate slashes (e.g. ``/api//system/compat/health``), strips
    an optional configured ``base_url`` prefix, and strips the ``/api/`` prefix
    for API resource paths while keeping ``api/`` (the Swagger UI root),
    ``api/swagger.json``, ``api/swaggerui/static/<path:filename>``, and UI
    paths unambiguous.
    """
    collapsed = re.sub(r"/+", "/", str(rule or "").strip())
    if base_url:
        norm_base = re.sub(r"/+", "/", base_url.strip()).rstrip("/")
        if norm_base and not norm_base.startswith("/"):
            norm_base = "/" + norm_base
        if norm_base and norm_base != "/":
            if collapsed == norm_base:
                collapsed = "/"
            elif collapsed.startswith(norm_base + "/"):
                collapsed = collapsed[len(norm_base) :]

    # Keep exact root and UI catch-all distinguishable.
    if collapsed in ("", "/"):
        return "/"

    stripped = collapsed.lstrip("/")
    if stripped in (
        "api",
        "api/",
        "api/swagger.json",
        "api/swaggerui/static/<path:filename>",
    ):
        return stripped
    if stripped.startswith("api/"):
        return stripped[4:]
    return stripped


# Endpoint overrides for Flask / Blueprint / Flask-RESTX built-in rules whose
# URL shape may vary with static_url_path or blueprint mounting.
ENDPOINT_RULES: dict[str, dict[str, Requirement]] = {
    "api.doc": {"GET": _ADMIN},
    "api.root": {"GET": _ADMIN},
    "api.specs": {"GET": _ADMIN},
    "restx_doc.static": {"GET": PUBLIC},
    "ui.swaggerui_static": {"GET": PUBLIC},
    "ui.static": {"GET": PUBLIC},
    "ui.images.static": {"GET": PUBLIC},
    "static": {"GET": PUBLIC},
    "ui.catch_all": {"GET": PUBLIC},
    "ui.api_root_not_found": {
        "GET": PUBLIC,
        "POST": PUBLIC,
        "PUT": PUBLIC,
        "PATCH": PUBLIC,
        "DELETE": PUBLIC,
    },
    "ui.login_backdrops": {"GET": PUBLIC},
    "ui.approve_refused_host": {"POST": PUBLIC},
    "approve_refused_host_at_root": {"POST": PUBLIC},
    "ui.movies_images": {"GET": _LIB_READ},
    "ui.series_images": {"GET": _LIB_READ},
    "ui.download_log": {"GET": _ADMIN},
    "ui.backup_download": {"GET": _ADMIN},
    "ui.proxy": {"GET": _ADMIN},
    "ui.proxy_service": {"GET": _ADMIN},
}


# Central default-deny route classification table keyed by normalised rule
# -> {HTTP method -> Requirement}.
ROUTES: dict[str, dict[str, Requirement]] = {
    # --- UI & documentation routes (normalised rule form) ---
    "/": {"GET": PUBLIC},
    "<path:path>": {"GET": PUBLIC},
    "api": {
        "GET": PUBLIC,
        "POST": PUBLIC,
        "PUT": PUBLIC,
        "PATCH": PUBLIC,
        "DELETE": PUBLIC,
    },
    "api/": {"GET": _ADMIN},
    "api/swagger.json": {"GET": _ADMIN},
    "api/swaggerui/static/<path:filename>": {"GET": PUBLIC},
    "assets/<path:filename>": {"GET": PUBLIC},
    "images/<path:filename>": {"GET": PUBLIC},
    "static/<path:filename>": {"GET": PUBLIC},
    "swaggerui/<path:filename>": {"GET": PUBLIC},
    "system/backdrops": {"GET": PUBLIC},
    "host-approval": {"POST": PUBLIC},
    "images/movies/<path:url>": {"GET": _LIB_READ},
    "images/series/<path:url>": {"GET": _LIB_READ},
    "bazarr.log": {"GET": _ADMIN},
    "system/backup/download/<path:filename>": {"GET": _ADMIN},
    "test/<protocol>/<path:url>": {"GET": _ADMIN},
    "test/<service>": {"GET": _ADMIN},
    # --- Public API routes ---
    "system/ping": {"GET": PUBLIC},
    "system/account": {"POST": PUBLIC},
    "system/compat/health": {"GET": PUBLIC},
    "system/passkeys/authenticate/options": {"POST": PUBLIC},
    "system/passkeys/authenticate/verify": {"POST": PUBLIC},
    # --- Authenticated API routes (any signed-in principal) ---
    "system/account/confirm": {"POST": AUTHENTICATED},
    "system/passkeys": {"GET": AUTHENTICATED},
    "system/passkeys/<string:credential_id>": {
        "PATCH": AUTHENTICATED,
        "DELETE": AUTHENTICATED,
    },
    "system/passkeys/register/options": {"POST": AUTHENTICATED},
    "system/passkeys/register/verify": {"POST": AUTHENTICATED},
    "system/passkeys/reauth/options": {"POST": AUTHENTICATED},
    "system/passkeys/reauth/verify": {"POST": AUTHENTICATED},
    "system/session": {"GET": AUTHENTICATED},
    "system/session/password": {"POST": AUTHENTICATED},
    "system/session/api-key": {"GET": AUTHENTICATED},
    "system/session/api-key/rotate": {"POST": AUTHENTICATED},
    "system/languages": {"GET": AUTHENTICATED},
    "system/languages/audio": {"GET": AUTHENTICATED},
    "system/languages/profiles": {"GET": AUTHENTICATED},
    "system/releases": {"GET": AUTHENTICATED},
    "system/announcements": {"GET": AUTHENTICATED, "POST": _ADMIN},
    "system/announcements/legacy-translator-stopped": {"POST": _ADMIN},
    # --- Users and roles administration ---
    "system/users": {"GET": _ADMIN, "POST": _ADMIN},
    "system/users/<int:user_id>": {"GET": _ADMIN, "PATCH": _ADMIN, "DELETE": _ADMIN},
    "system/users/<int:user_id>/api-key/rotate": {"POST": _ADMIN},
    "system/roles": {"GET": _ADMIN, "POST": _ADMIN},
    "system/roles/<int:role_id>": {"GET": _ADMIN, "PATCH": _ADMIN, "DELETE": _ADMIN},
    # --- Discover ---
    "discover/search": {"POST": _DISCOVER},
    "discover/preview": {"GET": _DISCOVER},
    "discover/download": {"GET": _DISCOVER, "POST": _DISCOVER},
    "discover/feeds/digital": {"GET": _DISCOVER},
    "discover/feeds/recent-episodes": {"GET": _DISCOVER},
    "discover/feeds/trending": {"GET": _DISCOVER},
    "discover/metadata/search": {"GET": _DISCOVER},
    "discover/metadata/status": {"GET": _DISCOVER},
    "discover/metadata/movies/<string:movie_id>": {"GET": _DISCOVER},
    "discover/metadata/shows/<string:show_id>": {"GET": _DISCOVER},
    "discover/metadata/shows/<string:show_id>/seasons/<string:season>": {
        "GET": _DISCOVER
    },
    "discover/metadata/shows/<string:show_id>/seasons/<string:season>/episodes/<string:episode>": {
        "GET": _DISCOVER
    },
    "discover/metadata/test": {"POST": _ADMIN},
    "discover/copies": {"GET": _LIB_READ},
    "discover/summary": {"GET": _LIB_READ},
    # --- Library reads, writes & management: Series / Episodes / Movies ---
    "badges": {"GET": _LIB_READ},
    "system/searches": {"GET": _LIB_READ},
    "history/metrics": {"GET": _LIB_READ},
    "history/stats": {"GET": _LIB_READ},
    "series": {"GET": _LIB_READ, "POST": _LIB_MANAGE, "PATCH": _LIB_MANAGE},
    "series/<int:seriesId>/subtitles/download": {"GET": _LIB_READ},
    "series/<int:series_id>/subtitles/combine": {"POST": _SUB_WRITE},
    "episodes": {"GET": _LIB_READ, "PATCH": _LIB_MANAGE},
    "episodes/history": {"GET": _LIB_READ},
    "episodes/wanted": {"GET": _LIB_READ},
    "episodes/blacklist": {
        "GET": _LIB_READ,
        "POST": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "episodes/subtitles": {
        "POST": _SUB_WRITE,
        "PATCH": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "episodes/forced-search": {"POST": _SUB_WRITE, "DELETE": _SUB_WRITE},
    "episodes/whisper": {"POST": _SUB_WRITE},
    "episodes/<int:episode_id>/subtitles/combine": {"POST": _SUB_WRITE},
    "episodes/<int:sonarrEpisodeId>/subtitles": {"POST": _SUB_WRITE},
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/content": {
        "GET": _LIB_READ,
        "PUT": _SUB_WRITE,
    },
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/download": {"GET": _LIB_READ},
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/promote": {"POST": _SUB_WRITE},
    "episodes/<int:sonarrEpisodeId>/subtitles/<language>/sync-status": {
        "GET": _LIB_READ
    },
    "movies": {"GET": _LIB_READ, "POST": _LIB_MANAGE, "PATCH": _LIB_MANAGE},
    "movies/history": {"GET": _LIB_READ},
    "movies/wanted": {"GET": _LIB_READ},
    "movies/blacklist": {
        "GET": _LIB_READ,
        "POST": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "movies/subtitles": {
        "POST": _SUB_WRITE,
        "PATCH": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "movies/whisper": {"POST": _SUB_WRITE},
    "movies/<int:radarr_id>/subtitles/combine": {"POST": _SUB_WRITE},
    "movies/<int:radarrId>/subtitles": {"POST": _SUB_WRITE},
    "movies/<int:radarrId>/subtitles/<language>/content": {
        "GET": _LIB_READ,
        "PUT": _SUB_WRITE,
    },
    "movies/<int:radarrId>/subtitles/<language>/download": {"GET": _LIB_READ},
    "movies/<int:radarrId>/subtitles/<language>/promote": {"POST": _SUB_WRITE},
    "movies/<int:radarrId>/subtitles/<language>/sync-status": {"GET": _LIB_READ},
    "movies/<int:radarrId>/subtitles/download": {"GET": _LIB_READ},
    # --- Media sources items and groups ---
    "sources/groups/<int:group_id>": {"GET": _LIB_READ, "PATCH": _LIB_MANAGE},
    "sources/groups/<int:group_id>/history": {"GET": _LIB_READ},
    "sources/groups/<int:group_id>/items": {"GET": _LIB_READ},
    "sources/groups/<int:group_id>/search": {"POST": _LIB_MANAGE},
    "sources/items": {"GET": _LIB_READ},
    "sources/items/<int:item_id>": {"GET": _LIB_READ, "PATCH": _LIB_MANAGE},
    "sources/items/<int:item_id>/blacklist": {"POST": _SUB_WRITE},
    "sources/items/<int:item_id>/history": {"GET": _LIB_READ},
    "sources/items/<int:item_id>/manual": {"GET": _SUB_WRITE, "POST": _SUB_WRITE},
    "sources/items/<int:item_id>/manual/search": {"POST": _SUB_WRITE},
    "sources/items/<int:item_id>/search": {"POST": _SUB_WRITE},
    "sources/items/<int:item_id>/subtitles": {
        "POST": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "sources/items/<int:item_id>/subtitles/<language>/content": {
        "GET": _LIB_READ,
        "PUT": _SUB_WRITE,
    },
    "sources/items/<int:item_id>/subtitles/<language>/promote": {"POST": _SUB_WRITE},
    "sources/items/<int:item_id>/subtitles/<language>/sync-status": {"GET": _LIB_READ},
    "sources/items/<int:item_id>/subtitles/combine": {"POST": _SUB_WRITE},
    "sources/items/<int:item_id>/upgrade": {"POST": _SUB_WRITE},
    "sources/items/<int:item_id>/whisper": {"POST": _SUB_WRITE},
    # --- Sports library ---
    "sports/leagues": {"GET": _LIB_READ},
    "sports/leagues/<int:league_id>": {"GET": _LIB_READ, "PATCH": _LIB_MANAGE},
    "sports/leagues/<int:league_id>/events": {"GET": _LIB_READ},
    "sports/leagues/<int:league_id>/download": {"POST": _LIB_MANAGE},
    "sports/leagues/<int:league_id>/subtitles/combine": {"POST": _SUB_WRITE},
    "sports/leagues/<int:league_id>/sync": {"POST": _LIB_MANAGE},
    "sports/leagues/profiles": {"POST": _LIB_MANAGE},
    "sports/leagues/sync": {"POST": _LIB_MANAGE},
    "sports/leagues/<int:leagueId>/subtitles/download": {"GET": _LIB_READ},
    "sports/events/<int:event_id>": {"GET": _LIB_READ, "PATCH": _LIB_MANAGE},
    "sports/events/<int:event_id>/automatic": {"POST": _SUB_WRITE},
    "sports/events/<int:event_id>/download": {"POST": _SUB_WRITE},
    "sports/events/<int:event_id>/search": {"POST": _SUB_WRITE},
    "sports/events/<int:event_id>/subtitles": {
        "POST": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "sports/events/<int:event_id>/subtitles/combine": {"POST": _SUB_WRITE},
    "sports/events/<int:event_id>/subtitles/upload": {"POST": _SUB_WRITE},
    "sports/events/<int:event_id>/whisper": {"POST": _SUB_WRITE},
    "sports/events/<int:eventId>/subtitles/create": {"POST": _SUB_WRITE},
    "sports/events/<int:eventId>/subtitles/<language>/content": {
        "GET": _LIB_READ,
        "PUT": _SUB_WRITE,
    },
    "sports/events/<int:eventId>/subtitles/<language>/download": {"GET": _LIB_READ},
    "sports/events/<int:eventId>/subtitles/<language>/promote": {"POST": _SUB_WRITE},
    "sports/events/<int:eventId>/subtitles/<language>/sync-status": {"GET": _LIB_READ},
    "sports/history": {"GET": _LIB_READ},
    "sports/history/<int:history_id>/blacklist": {"POST": _SUB_WRITE},
    "sports/blacklist": {"GET": _LIB_READ, "DELETE": _SUB_WRITE},
    "sports/blacklist/<int:entry_id>": {"DELETE": _SUB_WRITE},
    "sports/wanted": {"GET": _LIB_READ, "POST": _LIB_MANAGE},
    "sports/upgrade": {"POST": _LIB_MANAGE},
    "sports/jobs/<int:job_id>": {"GET": _LIB_READ},
    "sports/rootfolders": {"GET": _ADMIN},
    # --- Subtitles tools, archive, batch, hidden tracks, manual provider searches ---
    "subtitles": {"GET": _LIB_READ, "PATCH": _SUB_WRITE},
    "subtitles/info": {"GET": _LIB_READ},
    "subtitles/contents": {"GET": _LIB_READ},
    "subtitles/upgradable": {"GET": _LIB_READ},
    "subtitles/archive": {"POST": _SUB_WRITE},
    "subtitles/batch": {"POST": _SUB_WRITE},
    "subtitles/embedded-hidden": {
        "GET": _LIB_READ,
        "POST": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "subtitles/inventory": {"GET": _LIB_READ},
    "subtitles/inventory/rebuild": {"POST": _LIB_MANAGE},
    "subtitles/inventory/bulk": {"POST": _LIB_MANAGE},
    "subtitles/inventory/scan": {"POST": _LIB_MANAGE},
    "subtitles/inventory/trust": {"POST": _SUB_WRITE, "DELETE": _SUB_WRITE},
    "subtitles/score-override": {"POST": _SUB_WRITE},
    "subtitles/trash": {"GET": _LIB_READ},
    "subtitles/trash/<int:trash_id>": {"DELETE": _SUB_WRITE},
    "subtitles/trash/<int:trash_id>/restore": {"POST": _SUB_WRITE},
    "subtitles/trash/purge": {"POST": _SUB_WRITE},
    "subtitles/provisional/pin": {"POST": _SUB_WRITE},
    "subtitles/plugin-actions": {"GET": _LIB_READ},
    "subtitles/plugin-action": {"POST": _SUB_WRITE},
    "subtitles/plugin-action/preview": {"POST": _SUB_WRITE},
    "providers/episodes": {"GET": _SUB_WRITE, "POST": _SUB_WRITE},
    "providers/episodes/search": {"POST": _SUB_WRITE},
    "providers/movies": {"GET": _SUB_WRITE, "POST": _SUB_WRITE},
    "providers/movies/search": {"POST": _SUB_WRITE},
    # --- Subtitle editor (media, waveform, sync, stream token) ---
    "editor/hls/<string:media_type>/<int:media_id>/<int:audio_track>/<string:start_time>/<string:filename>": {
        "GET": _SUB_WRITE
    },
    "editor/info": {"GET": _SUB_WRITE},
    "editor/peaks": {"GET": _SUB_WRITE},
    "editor/stream-token": {"GET": _SUB_WRITE},
    "editor/subtitles": {"GET": _SUB_WRITE},
    "editor/sync": {"GET": _SUB_WRITE, "POST": _SUB_WRITE},
    # --- Jobs queue ---
    "system/jobs": {
        "GET": _LIB_READ,
        "POST": _SUB_WRITE,
        "PATCH": _SUB_WRITE,
        "DELETE": _SUB_WRITE,
    },
    "system/jobs/result": {"GET": _LIB_READ},
    # --- Translation jobs & status (translate) vs config (admin) ---
    "translator/editor": {
        "GET": _TRANSLATE,
        "POST": _TRANSLATE,
        "DELETE": _TRANSLATE,
    },
    "translation/history": {"GET": _TRANSLATE},
    "translation/history/<int:history_id>": {"GET": _TRANSLATE},
    "translation/jobs/<int:job_id>/cancel": {"POST": _TRANSLATE},
    "translation/jobs/<int:job_id>/retry": {"POST": _TRANSLATE},
    "translation/jobs/bulk/cancel": {"POST": _TRANSLATE},
    "translation/jobs/bulk/retry": {"POST": _TRANSLATE},
    "translation/queue": {"GET": _TRANSLATE},
    "translation/stats": {"GET": _TRANSLATE},
    "translation/summary": {"GET": _TRANSLATE},
    "translation/state": {"GET": _ADMIN},
    "translation/limits": {"PUT": _ADMIN},
    "translation/pointers": {"PUT": _ADMIN},
    "translation/engines/<int:instance_id>": {"PATCH": _ADMIN},
    "translation/engines/<int:instance_id>/connections": {"POST": _ADMIN},
    "translation/engines/<int:instance_id>/connections/order": {"PUT": _ADMIN},
    "translation/engines/<int:instance_id>/options": {"POST": _ADMIN},
    "translation/connections/<int:connection_id>": {
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "translation/connections/<int:connection_id>/install": {
        "POST": _ADMIN,
        "DELETE": _ADMIN,
    },
    "translation/connections/<int:connection_id>/test": {"POST": _ADMIN},
    "translation/harness/status": {"GET": _ADMIN},
    "translation/harness/config": {"PUT": _ADMIN},
    "translation/harness/<string:harness>/auth": {"DELETE": _ADMIN},
    "translation/harness/<string:harness>/auth/code/<string:session_id>": {
        "POST": _ADMIN
    },
    "translation/harness/<string:harness>/auth/poll/<string:session_id>": {
        "GET": _ADMIN
    },
    "translation/harness/<string:harness>/auth/start": {"POST": _ADMIN},
    "translation/harness/<string:harness>/auth/token": {"POST": _ADMIN},
    # --- Library webhooks (manage) and plugin webhooks (admin) ---
    "webhooks/plex": {"POST": _LIB_MANAGE},
    "webhooks/radarr": {"POST": _LIB_MANAGE},
    "webhooks/radarr/<string:stable_key>": {"POST": _LIB_MANAGE},
    "webhooks/sonarr": {"POST": _LIB_MANAGE},
    "webhooks/sonarr/<string:stable_key>": {"POST": _LIB_MANAGE},
    "webhooks/sportarr": {"POST": _LIB_MANAGE},
    "webhooks/sportarr/<string:stable_key>": {"POST": _LIB_MANAGE},
    "webhooks/plugins/<string:plugin_id>": {"POST": _ADMIN},
    "webhooks/plugins/<string:plugin_id>/<string:hook_id>": {"POST": _ADMIN},
    # --- Seerr ---
    "seerr/media/<string:media_type>/<int:tmdb_id>": {"GET": _DISCOVER},
    "seerr/media/tv/by-tvdb/<int:tvdb_id>": {"GET": _DISCOVER},
    "seerr/request": {"POST": _LIB_MANAGE},
    "seerr/test-connection": {"POST": _ADMIN},
    # --- Admin-only system, settings, backups, logs, filesystem, connections, hubs ---
    "system": {"POST": _ADMIN},
    "system/settings": {"GET": _ADMIN, "POST": _ADMIN},
    "system/status": {"GET": _ADMIN},
    "system/health": {"GET": _ADMIN, "POST": _ADMIN},
    "system/tasks": {"GET": _ADMIN, "POST": _ADMIN},
    "system/backups": {
        "GET": _ADMIN,
        "POST": _ADMIN,
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "system/backups/upload": {"POST": _ADMIN},
    "system/logs": {"GET": _ADMIN, "DELETE": _ADMIN},
    "system/notifications": {"PATCH": _ADMIN},
    "system/lapse/test": {"POST": _ADMIN},
    "system/webhooks/test": {"POST": _ADMIN},
    "system/arr-instances": {"GET": _ADMIN, "POST": _ADMIN},
    "system/arr-instances/labels": {"GET": _LIB_READ},
    "system/arr-instances/<int:instance_id>": {
        "GET": _ADMIN,
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "system/arr-instances/<int:instance_id>/apply-default-profile": {"POST": _ADMIN},
    "system/arr-instances/<int:instance_id>/test": {"POST": _ADMIN},
    "system/arr-instances/test": {"POST": _ADMIN},
    "system/compat/clear_cache": {"POST": _ADMIN},
    "system/compat/regenerate": {"POST": _ADMIN},
    "system/compat/stats": {"GET": _ADMIN},
    "system/media-server-instances": {"GET": _ADMIN, "POST": _ADMIN},
    "system/media-server-instances/<string:instance_id>": {
        "GET": _ADMIN,
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "system/media-server-instances/<string:instance_id>/libraries": {"POST": _ADMIN},
    "system/media-server-instances/<string:instance_id>/refresh-libraries": {
        "POST": _ADMIN
    },
    "system/media-server-instances/<string:instance_id>/retry-pending": {
        "POST": _ADMIN
    },
    "system/media-server-instances/<string:instance_id>/status": {"GET": _ADMIN},
    "system/media-server-instances/<string:instance_id>/test-connection": {
        "POST": _ADMIN
    },
    "system/media-server-instances/probe": {"POST": _ADMIN},
    "system/media-server-instances/probe-libraries": {"POST": _ADMIN},
    "system/media-server-links/candidates": {"GET": _ADMIN},
    "system/media-server-links/destinations": {"GET": _ADMIN},
    "system/media-server-links/resolve": {"GET": _ADMIN},
    "system/media-sources": {"GET": _ADMIN, "POST": _ADMIN},
    "system/media-sources/<int:source_id>": {
        "GET": _ADMIN,
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "system/media-sources/<int:source_id>/libraries": {"POST": _ADMIN},
    "system/media-sources/<int:source_id>/libraries/<int:library_id>": {
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "system/media-sources/<int:source_id>/libraries/<int:library_id>/roots/preview": {
        "POST": _ADMIN
    },
    "system/media-sources/<int:source_id>/libraries/<int:library_id>/scan": {
        "POST": _ADMIN
    },
    "system/media-sources/<int:source_id>/scan": {"POST": _ADMIN},
    "system/media-sources/server-libraries": {"GET": _ADMIN},
    "system/media-sources/server-roots/validate": {"POST": _ADMIN},
    "system/media-sources/validate-path": {"POST": _ADMIN},
    # --- Filesystem browsers ---
    "files": {"GET": _ADMIN},
    "files/radarr": {"GET": _ADMIN},
    "files/sonarr": {"GET": _ADMIN},
    "files/sportarr": {"GET": _ADMIN},
    # --- Media server / Plex / Whisper / Provider configuration ---
    "emby/test-connection": {"POST": _ADMIN},
    "jellyfin/libraries": {"POST": _ADMIN},
    "jellyfin/refresh-libraries": {"POST": _ADMIN},
    "jellyfin/test-connection": {"POST": _ADMIN},
    "silo/libraries": {"POST": _ADMIN},
    "silo/test-connection": {"POST": _ADMIN},
    "plex/apikey": {"POST": _ADMIN},
    "plex/autopulse/config": {"GET": _ADMIN},
    "plex/encrypt-apikey": {"POST": _ADMIN},
    "plex/oauth/libraries": {"GET": _ADMIN},
    "plex/oauth/logout": {"POST": _ADMIN},
    "plex/oauth/pin": {"GET": _ADMIN, "POST": _ADMIN},
    "plex/oauth/pin/<string:pin_id>/check": {"GET": _ADMIN},
    "plex/oauth/servers": {"GET": _ADMIN},
    "plex/oauth/validate": {"GET": _ADMIN},
    "plex/select-server": {"GET": _ADMIN, "POST": _ADMIN},
    "plex/test-connection": {"GET": _ADMIN, "POST": _ADMIN},
    "plex/webhook/create": {"POST": _ADMIN},
    "plex/webhook/delete": {"POST": _ADMIN},
    "plex/webhook/list": {"GET": _ADMIN},
    "whisper/gpu/prepare": {"POST": _ADMIN},
    "whisper/gpu/status": {"GET": _ADMIN},
    "whisper/models": {"POST": _ADMIN},
    "whisper/models/delete": {"POST": _ADMIN},
    "whisper/models/download": {"POST": _ADMIN},
    "whisper/settings": {"GET": _ADMIN, "POST": _ADMIN},
    "whisper/test": {"POST": _ADMIN},
    "providers": {"GET": _ADMIN, "POST": _ADMIN},
    "providers/<string:provider_id>/credentials": {"GET": _ADMIN, "POST": _ADMIN},
    "providers/<string:provider_id>/credentials/<int:entry_id>": {
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "providers/<string:provider_id>/credentials/<int:entry_id>/test": {"POST": _ADMIN},
    "providers/priorities": {"GET": _ADMIN, "POST": _ADMIN},
    "providers/flaresolverr": {"GET": _ADMIN, "POST": _ADMIN},
    "providers/flaresolverr/test": {"POST": _ADMIN},
    # --- Distribution Hub, Provider Hub, and Plugins ---
    "distribution-hub/keys": {"GET": _ADMIN, "POST": _ADMIN},
    "distribution-hub/keys/<int:key_id>": {
        "GET": _ADMIN,
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "distribution-hub/keys/<int:key_id>/rotate": {"POST": _ADMIN},
    "distribution-hub/legacy-token": {"GET": _ADMIN},
    "distribution-hub/providers": {"GET": _ADMIN},
    "distribution-hub/regenerate": {"POST": _ADMIN},
    "distribution-hub/settings": {"GET": _ADMIN, "PATCH": _ADMIN},
    "distribution-hub/stats/overview": {"GET": _ADMIN},
    "distribution-hub/stats/timeseries": {"GET": _ADMIN},
    "distribution-hub/tiers": {"GET": _ADMIN, "PUT": _ADMIN},
    "provider-hub/catalog": {"GET": _ADMIN},
    "provider-hub/catalog/refresh": {"POST": _ADMIN},
    "provider-hub/catalog/sources": {"POST": _ADMIN},
    "provider-hub/catalog/sources/<path:name>": {"PATCH": _ADMIN, "DELETE": _ADMIN},
    "provider-hub/installations": {"POST": _ADMIN},
    "provider-hub/installations/<string:provider_id>": {"DELETE": _ADMIN},
    "provider-hub/installations/<string:provider_id>/repair": {"POST": _ADMIN},
    "provider-hub/installations/local": {"POST": _ADMIN},
    "provider-hub/jobs": {"GET": _ADMIN},
    "provider-hub/jobs/<string:job_id>": {"GET": _ADMIN},
    "provider-hub/providers": {"GET": _ADMIN},
    "provider-hub/providers/<string:provider_id>": {"GET": _ADMIN, "PATCH": _ADMIN},
    "provider-hub/providers/<string:provider_id>/test": {"POST": _ADMIN},
    "provider-hub/updates/apply": {"POST": _ADMIN},
    "provider-hub/updates/check": {"POST": _ADMIN},
    "plugins/<string:plugin_id>/actions/<string:action_id>": {"POST": _ADMIN},
    "plugins/<string:plugin_id>/media-panel-action": {"POST": _ADMIN},
    "plugins/<string:plugin_id>/options": {"POST": _ADMIN},
    "plugins/<string:plugin_id>/panel-action": {"POST": _ADMIN},
    "plugins/<string:plugin_id>/settings": {"GET": _ADMIN, "POST": _ADMIN},
    "plugins/<string:plugin_id>/test": {"POST": _ADMIN},
    "plugins/<string:plugin_id>/ui/<path:asset_path>": {"GET": _ADMIN},
    "plugins/_sdk/ui-bridge.v1.js": {"GET": _ADMIN},
    "plugins/catalog": {"GET": _ADMIN},
    "plugins/catalog/consent": {"GET": _ADMIN},
    "plugins/catalog/refresh": {"POST": _ADMIN},
    "plugins/catalog/sources": {"POST": _ADMIN},
    "plugins/catalog/sources/<path:name>": {"PATCH": _ADMIN, "DELETE": _ADMIN},
    "plugins/installations": {"GET": _ADMIN, "POST": _ADMIN},
    "plugins/installations/<string:plugin_id>": {
        "GET": _ADMIN,
        "PATCH": _ADMIN,
        "DELETE": _ADMIN,
    },
    "plugins/installations/<string:plugin_id>/log": {"GET": _ADMIN},
    "plugins/installations/<string:plugin_id>/repair": {"POST": _ADMIN},
    "plugins/installations/<string:plugin_id>/review/dismiss": {"POST": _ADMIN},
    "plugins/installations/<string:plugin_id>/rollback": {
        "GET": _ADMIN,
        "POST": _ADMIN,
    },
    "plugins/installations/local": {"POST": _ADMIN},
    "plugins/installations/local/consent": {"POST": _ADMIN},
    "plugins/jobs": {"GET": _ADMIN},
    "plugins/jobs/<string:job_id>": {"GET": _ADMIN},
    "plugins/media-panels": {"GET": _ADMIN},
    "plugins/settings-pages": {"GET": _ADMIN},
    "plugins/ui-slots": {"GET": _ADMIN},
    "plugins/updates/apply": {"POST": _ADMIN},
    "plugins/updates/check": {"POST": _ADMIN},
    "plugins/updates/consent": {"GET": _ADMIN},
}


def classify(
    method: str,
    endpoint: str | None,
    rule: str,
    *,
    base_url: str = "",
) -> Requirement | None:
    """Return the requirement for ``(method, endpoint, rule)``, or ``None`` if unclassified.

    ``HEAD`` and ``OPTIONS`` follow ``GET``. Anything absent from the table
    returns ``None`` (default-deny).
    """
    m = (method or "").upper()
    lookup_method = "GET" if m in ("HEAD", "OPTIONS") else m

    if endpoint and endpoint in ENDPOINT_RULES:
        ep_map = ENDPOINT_RULES[endpoint]
        if lookup_method in ep_map:
            return ep_map[lookup_method]
        if m == "OPTIONS":
            # Automatic Flask OPTIONS response on a known endpoint without GET.
            return PUBLIC
        return None

    norm = normalize_rule(rule, base_url=base_url)
    rule_map = ROUTES.get(norm)
    if rule_map is None:
        return None
    if lookup_method in rule_map:
        return rule_map[lookup_method]
    if m == "OPTIONS":
        return PUBLIC
    return None
