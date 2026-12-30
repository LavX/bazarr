# coding=utf-8
"""The media-source kind: plugins that enumerate external media libraries."""

from __future__ import annotations

from . import MEDIA_SOURCE, register_kind
from .live import LiveWorkerKind

MEDIA_SOURCE_KIND_API = "bazarr.media_source.v1"


class MediaSourceKind(LiveWorkerKind):
    name = MEDIA_SOURCE
    kind_api = MEDIA_SOURCE_KIND_API
    kind_apis = frozenset({MEDIA_SOURCE_KIND_API})
    noun = "media source"
    keeps_data = True
    public_ops = frozenset({"describe", "list_items"})


MEDIA_SOURCE_KIND = register_kind(MediaSourceKind())
