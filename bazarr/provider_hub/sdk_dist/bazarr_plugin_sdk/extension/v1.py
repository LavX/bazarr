"""The ``bazarr.extension.v1`` kind.

An extension plugin subclasses :class:`ExtensionPlugin` and is named as the
runtime entry of its manifest. Extensions contribute actions, scheduled tasks,
event handlers, inbound webhooks, and selectable options, and coordinate work
through :meth:`~bazarr_plugin_sdk.context.PluginContext.host_call`.

``options``, ``test``, ``on_task``, ``on_event`` and ``run_action`` receive
``secrets`` as a separate keyword argument; ``run`` receives them under
``request["secrets"]``. ``on_webhook`` never receives worker-side secrets
(``secrets=False``); webhook verification secrets should be marked ``host_only``
in the manifest so the host validates them before invoking the worker.
"""

from __future__ import annotations

from typing import Any, ClassVar

from .._worker_base import StandardWorkerPlugin, standard_worker_methods
from ..context import PluginContext
from ..kinds import KindSpec

KIND_API = "bazarr.extension.v1"


class ExtensionPlugin(StandardWorkerPlugin):
    """Base class of an extension plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    # Maximum concurrent calls this worker accepts. The host never exceeds it.
    max_in_flight: ClassVar[int] = 4

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Verify readiness or connectivity against the given configuration."""
        return {"ok": True, "message": "Ready"}

    async def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Execute an extension-contributed subtitle or media action."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="extension",
    major=1,
    minor=0,
    base_class=ExtensionPlugin,
    methods=standard_worker_methods("run"),
)

__all__ = ["ExtensionPlugin", "KIND_API", "SPEC"]
