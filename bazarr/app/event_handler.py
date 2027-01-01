# coding=utf-8
"""Socket.IO event stream routing events to per-permission or per-user rooms."""

from __future__ import annotations

import logging

from .app import socketio

logger = logging.getLogger(__name__)

# Every emitted Socket.IO event type mapped to the room that may receive it.
# Unknown types default closed to perm:admin with an ERROR log so new backend
# events can never silently leak to lower-permission clients.
ROOM_FOR_TYPE: dict[str, str] = {
    # Library state & activity (library.read)
    "series": "perm:library.read",
    "movie": "perm:library.read",
    "episode": "perm:library.read",
    "episode-wanted": "perm:library.read",
    "movie-wanted": "perm:library.read",
    "reset-episode-wanted": "perm:library.read",
    "reset-movie-wanted": "perm:library.read",
    "episode-history": "perm:library.read",
    "movie-history": "perm:library.read",
    "episode-blacklist": "perm:library.read",
    "movie-blacklist": "perm:library.read",
    "sports": "perm:library.read",
    "sports-blacklist": "perm:library.read",
    "source-sports": "perm:library.read",
    "source-item": "perm:library.read",
    "source-group": "perm:library.read",
    "source-removed": "perm:library.read",
    "badges": "perm:library.read",
    "jobs": "perm:library.read",
    # Shared reference data (any authenticated principal)
    "languages": "perm:any",
    # System & admin-only events (admin)
    "settings": "perm:admin",
    "task": "perm:admin",
    "backup": "perm:admin",
    "message": "perm:admin",
}


def room_for(event_type: str) -> str:
    """Return the Socket.IO room for ``event_type``; unknown types fail closed to admin."""
    room = ROOM_FOR_TYPE.get(event_type)
    if room is not None:
        return room
    logger.error(
        "Unknown Socket.IO event type %r is not in ROOM_FOR_TYPE; routing to perm:admin",
        event_type,
    )
    return "perm:admin"


def event_stream(type, action="update", payload=None, user_id=None):
    """Emit a Socket.IO data event to one user room or the event's permission room.

    :param type: The type of element.
    :type type: str
    :param action: The action type of element from update and delete.
    :type action: str
    :param payload: The payload to send, can be anything.
    :param user_id: Optional target user id to deliver exclusively to ``user:<id>``.
    """
    try:
        payload = int(payload)
    except (ValueError, TypeError):
        pass
    target = f"user:{int(user_id)}" if user_id is not None else room_for(type)
    socketio.emit(
        "data", {"type": type, "action": action, "payload": payload}, to=target
    )
