# coding=utf-8
"""Native Silo authentication, library selection and observed file scans."""

import re

from media_servers import resolution
from media_servers.http import MediaServerError, MediaServerHTTP
from typing import Callable

from .scans import native_library_id, refresh_file, refresh_library

# Silo anchors a content id on the first provider tag it holds, in a frozen
# precedence per type. Series ids from Bazarr carry no tmdb, so tvdb and imdb.
_ANCHORS = {
    "movie": ("tmdb", "imdb"),
    "series": ("tvdb", "imdb"),
    "episode": ("tvdb", "imdb"),
}
# Only ids that cannot change the shape of a content id or its URL path.
_ID_SHAPES = {
    "tmdb": re.compile(r"[0-9]+"),
    "tvdb": re.compile(r"[0-9]+"),
    "imdb": re.compile(r"tt[0-9]+"),
}
# Silo stores a library's kind as free text and classifies it in one package
# (internal/librarykind): Go's strings.TrimSpace, then strings.ToLower. Python
# is not a drop-in for either. strip() also trims U+001C to U+001F, which Go
# does not, and lower() maps some non-ASCII letters differently (a dotted
# capital I becomes "i" plus a combining dot where Go answers "i"). This
# reproduces both steps: trim Go's unicode.IsSpace set, lowercase A to Z,
# U+0130 (dotted capital I) to "i" and U+212A (Kelvin sign) to "k", and reject
# any other non-ASCII character. A kind spelled any other way is left out of
# the selector rather than sending a refresh Silo refuses.
_GO_SPACE = (
    " \t\n\r\v\f"
    "\u0085\u00a0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)
# Only these kinds hold video. A mixed library holds movies and series
# together, and since Silo has no sports kind, a Sports folder is a mixed
# library too.
_LIBRARY_KINDS = {
    "movie": "movies",
    "movies": "movies",
    "series": "series",
    "show": "series",
    "tv": "series",
    "tvshows": "series",
    "mixed": "mixed",
}


def _go_lower(value: str) -> str | None:
    """Lowercase the way Go's strings.ToLower does for kind spellings.

    Only A to Z, U+0130 and U+212A can lowercase into an ASCII letter. Any
    other non-ASCII character means Silo's librarykind package does not read
    the kind as a video library, so return None.
    """
    lowered = []
    for char in value:
        if "A" <= char <= "Z":
            lowered.append(chr(ord(char) + 32))
        elif char == "\u0130":
            lowered.append("i")
        elif char == "\u212a":
            lowered.append("k")
        elif char.isascii():
            lowered.append(char)
        else:
            return None
    return "".join(lowered)


def _library_kind(value: str) -> str | None:
    lowered = _go_lower(value.strip(_GO_SPACE))
    if lowered is None:
        return None
    return _LIBRARY_KINDS.get(lowered)


class SiloClient:
    # No identifier rungs, and not for want of asking: Silo's Jellyfin
    # compatibility layer (10.12.0) answers /Items with no ProviderIds key on
    # any item, so there is nothing a provider-id or title match could compare
    # against. Bazarr talks to the native API, which addresses media by path
    # and library, so the path is the first rung Silo can actually climb.
    REFRESH_STEPS = (resolution.PATH, resolution.LIBRARY)

    def __init__(
        self,
        url: str,
        apikey: str,
        verify_ssl: bool = True,
        *,
        guard: Callable[[], None] | None = None,
    ):
        if (
            not isinstance(apikey, str)
            or not apikey.strip()
            or any(ord(char) < 32 for char in apikey)
        ):
            raise MediaServerError("missing_credentials")
        self.http = MediaServerHTTP(
            url,
            verify_ssl=verify_ssl,
            headers={"Authorization": f"Bearer {apikey}"},
            guard=guard,
        )

    def close(self):
        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def test_connection(self) -> dict:
        info = self.http.request_json("GET", "/api/v1/health")
        if (
            not isinstance(info, dict)
            or info.get("status") != "ok"
            or any(
                not isinstance(info.get(key), str) or not info[key]
                for key in ("server_id", "server_name")
            )
        ):
            raise MediaServerError("invalid_response")
        # Health is public. Only the admin-only native libraries endpoint proves authentication.
        self.get_libraries()
        return {
            "success": True,
            "server_id": info["server_id"],
            "server_name": info["server_name"],
        }

    def get_libraries(self) -> list[dict]:
        payload = self.http.request_json("GET", "/api/v2/libraries")
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise MediaServerError("invalid_response")
        result, seen = [], set()
        for row in payload["items"]:
            if not isinstance(row, dict):
                raise MediaServerError("invalid_response")
            raw_id = row.get("id")
            if not isinstance(raw_id, str):
                raise MediaServerError("invalid_response")
            try:
                native_id = native_library_id(raw_id)
            except MediaServerError:
                raise MediaServerError("invalid_response") from None
            if (
                raw_id != str(native_id)
                or native_id in seen
                or not isinstance(row.get("name"), str)
                or not row["name"]
                or not isinstance(row.get("type"), str)
                or not isinstance(row.get("paths"), list)
                or any(not isinstance(path, str) or not path for path in row["paths"])
                or type(row.get("enabled")) is not bool
            ):
                raise MediaServerError("invalid_response")
            seen.add(native_id)
            kind = _library_kind(row["type"])
            if row["enabled"] and kind:
                result.append(
                    {
                        "id": raw_id,
                        "name": row["name"],
                        "type": kind,
                        "paths": row["paths"],
                    }
                )
        return result

    def refresh_file(
        self,
        library_id: str,
        video_path: str,
        *,
        timeout: float = 90.0,
        ensure_current: Callable[[], None] | None = None,
    ) -> dict | None:
        return refresh_file(
            self.http,
            library_id,
            video_path,
            timeout=timeout,
            ensure_current=ensure_current,
        )

    def refresh_library(
        self,
        library_id: str,
        *,
        ensure_current: Callable[[], None] | None = None,
        coalesce: Callable[[str], bool] | None = None,
    ) -> dict:
        return refresh_library(
            self.http, library_id, ensure_current=ensure_current, coalesce=coalesce
        )

    def catalog_item_exists(self, content_id: str) -> bool:
        payload = self.http.request_json(
            "GET",
            "/api/v2/admin/catalog/items",
            params={"content_ids": content_id},
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise MediaServerError("invalid_response")
        for row in payload["items"]:
            if not isinstance(row, dict) or not isinstance(row.get("content_id"), str):
                raise MediaServerError("invalid_response")
            if row["content_id"] == content_id:
                return True
        return False

    def locate(
        self,
        media_type: str,
        metadata,
        *,
        ensure_current: Callable[[], None] | None = None,
    ) -> str | None:
        """The native content id of the item a library row names, confirmed.

        Content ids are natural keys, so every candidate can be built without a
        search and is confirmed with one GET, in Silo's own precedence. An item
        Silo never matched carries a hashed local id nothing here can derive,
        so it is reported as not found. ``ensure_current`` runs before each
        GET, as it does before a scan request.
        """
        anchors = _ANCHORS.get(media_type)
        if anchors is None:
            raise MediaServerError("internal_error")
        if not metadata.locatable(media_type):
            return None
        values = {
            "tmdb": metadata.tmdb_id,
            "tvdb": metadata.tvdb_id,
            "imdb": metadata.imdb_id,
        }
        for provider in anchors:
            value = values[provider]
            if value in (None, "") or not _ID_SHAPES[provider].fullmatch(str(value)):
                continue
            if media_type == "episode":
                content_id = (
                    f"episode-{provider}-{value}-{metadata.season}-{metadata.episode}"
                )
            else:
                content_id = f"{media_type}-{provider}-{value}"
            if ensure_current:
                ensure_current()
            if self.catalog_item_exists(content_id):
                return content_id
        return None
