"""The ``bazarr.media_source.v1`` kind for pluggable external media-source connectors."""

from __future__ import annotations

from typing import Any, ClassVar

from .._worker_base import StandardWorkerPlugin, standard_worker_methods
from ..context import PluginContext
from ..kinds import KindSpec

KIND_API = "bazarr.media_source.v1"


class MediaSourcePlugin(StandardWorkerPlugin):
    """Base class of a media-source connector plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    max_in_flight: ClassVar[int] = 2

    async def list_items(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Enumerate media items and return ``{"items": [...], ...}``."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="media_source",
    major=1,
    minor=0,
    base_class=MediaSourcePlugin,
    methods=standard_worker_methods("list_items"),
)

__all__ = ["KIND_API", "SPEC", "MediaSourcePlugin"]
