"""The ``bazarr.sync_engine.v1`` kind for pluggable subtitle synchronization engines."""

from __future__ import annotations

from typing import Any, ClassVar

from .._worker_base import StandardWorkerPlugin, standard_worker_methods
from ..context import PluginContext
from ..kinds import KindSpec

KIND_API = "bazarr.sync_engine.v1"


class SyncEnginePlugin(StandardWorkerPlugin):
    """Base class of a subtitle sync-engine plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    max_in_flight: ClassVar[int] = 2

    async def sync(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Synchronize subtitle timings and return the aligned payload and metrics."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="sync_engine",
    major=1,
    minor=0,
    base_class=SyncEnginePlugin,
    methods=standard_worker_methods("sync"),
)

__all__ = ["KIND_API", "SPEC", "SyncEnginePlugin"]
