"""Opaque UI result handles backed by the existing bounded subtitle store."""

from __future__ import annotations

import hmac
import re
import secrets
import time

from compat.file_id_store import get_store


def mint_result(subtitle, context: dict, search_id: str, ttl: int) -> tuple[str, float]:
    nonce = secrets.token_urlsafe(24)
    expires_at = time.time() + ttl
    file_id = get_store().put(
        {
            "discover_nonce": nonce,
            "subtitle": subtitle,
            "context": dict(context),
            "search_id": search_id,
            "expires_at": expires_at,
        },
        ttl_seconds=ttl,
    )
    return f"d1.{file_id}.{nonce}", expires_at


def renew_result(result_id: str, ttl: int, *, shorten: bool = False) -> float | None:
    """Give a live handle a full lifetime again, without changing the handle.

    A row published while the search was still running started its TTL then,
    while the snapshot that finally carries it starts its cache lifetime when
    the fanout returns. With a short result TTL and a long search wall, the
    first rows offered can be dead before the finished snapshot is even filed,
    and every reader served that snapshot from cache gets ids the store has
    already dropped. Minting replacements would fix the lifetime at the cost of
    retiring ids readers were already offered mid-search, so the lifetime moves
    instead of the id. Returns the new expiry, or None if the handle is gone.

    A renewal never shortens a lifetime unless ``shorten`` is set. A live handle
    is minted with the search wall added to its TTL, so it cannot expire on
    screen while the search runs. When the search finishes, that padding has
    done its job, and the completion path asks for exactly one TTL from now.
    """
    if resolve_result(result_id) is None:
        return None
    return get_store().renew(result_id.split(".")[1], ttl, shorten=shorten)


def resolve_result(result_id: str, search_id: str | None = None) -> dict | None:
    if not isinstance(result_id, str) or not re.fullmatch(
        r"d1\.[1-9][0-9]{0,19}\.[A-Za-z0-9_-]{32}", result_id
    ):
        return None
    parts = result_id.split(".")
    if len(parts) != 3 or parts[0] != "d1":
        return None
    found, record = get_store().get(parts[1])
    if not found or not hmac.compare_digest(record.get("discover_nonce", ""), parts[2]):
        return None
    if search_id is not None and record.get("search_id") != search_id:
        return None
    return record
