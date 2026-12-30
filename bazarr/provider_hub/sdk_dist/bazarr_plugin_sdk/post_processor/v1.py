"""The ``bazarr.post_processor.v1`` kind.

A post-processor plugin subclasses :class:`PostProcessorPlugin` and is named as
the runtime entry of its manifest. Each method may be a plain function or a
coroutine function; plain functions run in a worker thread so blocking work
never stalls the event loop that answers cancel and heartbeat frames.

``options``, ``test``, ``on_task``, ``on_event`` and ``run_action`` receive
``secrets`` as a separate keyword argument; ``process`` receives them under
``request["secrets"]``. ``on_webhook`` and ``migrate`` never receive
worker-side secrets (``secrets=False``).
"""

from __future__ import annotations

from typing import Any, ClassVar

from .._worker_base import StandardWorkerPlugin, standard_worker_methods
from ..context import PluginContext
from ..kinds import KindSpec

KIND_API = "bazarr.post_processor.v1"


class PostProcessorPlugin(StandardWorkerPlugin):
    """Base class of a post-processor plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    # Maximum concurrent process calls this worker accepts. The host never exceeds it.
    max_in_flight: ClassVar[int] = 2

    async def process(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Transform subtitle content in memory and return the processed payload."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="post_processor",
    major=1,
    minor=0,
    base_class=PostProcessorPlugin,
    methods=standard_worker_methods("process"),
)

__all__ = ["KIND_API", "PostProcessorPlugin", "SPEC"]
