"""The ``bazarr.notifier.v1`` kind for pluggable notification channel plugins."""

from __future__ import annotations

from typing import Any, ClassVar

from .._worker_base import StandardWorkerPlugin, standard_worker_methods
from ..context import PluginContext
from ..kinds import KindSpec

KIND_API = "bazarr.notifier.v1"


class NotifierPlugin(StandardWorkerPlugin):
    """Base class of a notification channel plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    max_in_flight: ClassVar[int] = 4

    async def send(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Deliver a notification payload and return ``{"ok": bool, ...}``."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="notifier",
    major=1,
    minor=0,
    base_class=NotifierPlugin,
    methods=standard_worker_methods("send"),
)

__all__ = ["KIND_API", "SPEC", "NotifierPlugin"]
