# coding=utf-8
"""The sync-engine kind: plugins that synchronize subtitle timing."""

from __future__ import annotations

from . import SYNC_ENGINE, register_kind
from .live import LiveWorkerKind

SYNC_ENGINE_KIND_API = "bazarr.sync_engine.v1"


class SyncEngineKind(LiveWorkerKind):
    name = SYNC_ENGINE
    kind_api = SYNC_ENGINE_KIND_API
    kind_apis = frozenset({SYNC_ENGINE_KIND_API})
    noun = "sync engine"
    public_ops = frozenset({"describe", "sync"})


SYNC_ENGINE_KIND = register_kind(SyncEngineKind())
