"""The ``bazarr.workflow.v1`` kind.

A workflow plugin subclasses :class:`WorkflowPlugin` and is named as the runtime
entry of its manifest. Workflow plugins hold no worker-side secrets: every
:class:`~bazarr_plugin_sdk.kinds.MethodSpec` sets ``secrets=False`` and leaves
``embed_secrets_in=None``.

Each method may be a plain function or a coroutine function; plain functions run
in a worker thread so blocking work never stalls the event loop that answers
cancel and heartbeat frames. A method that declares a ``ctx`` parameter receives
the call's :class:`~bazarr_plugin_sdk.context.PluginContext`.

The shapes of ``config``, ``request`` and the results are defined by the host
and the plugin's manifest, not by this module; the SDK carries them as JSON.
"""

from __future__ import annotations

from typing import Any, ClassVar

from ..context import PluginContext
from ..kinds import KindSpec, MethodSpec, lifecycle_methods

KIND_API = "bazarr.workflow.v1"


class WorkflowPlugin:
    """Base class of a workflow plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    # Maximum concurrent calls this worker accepts. The host never exceeds it.
    max_in_flight: ClassVar[int] = 4

    def describe(self) -> dict[str, Any]:
        """Return workflow plugin capabilities and runtime metadata."""
        raise NotImplementedError

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Validate ``config`` and return ``{"valid": bool, "errors": [...], "contributions": {...}}``."""
        return {"valid": True, "errors": [], "contributions": {}}

    def migrate(self, from_version: int, settings: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Bring settings saved under an older ``settings_version`` to the current one.

        Return the migrated settings mapping. Receives no worker-side secrets.
        """
        return dict(settings)

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Return actions, tasks, events, webhooks, and selectable options derived from ``config``."""
        raise NotImplementedError

    async def options(
        self,
        field: str,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        """Return live choices for a settings field, such as presets or step targets."""
        return []

    async def test(
        self,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Verify stored workflows against live host state."""
        raise NotImplementedError

    async def match(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Return candidate workflows matching ``request`` as ``{"candidates": [...]}``."""
        return {"candidates": []}

    async def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Execute a workflow using host capabilities via ``ctx.host_call``."""
        raise NotImplementedError

    async def on_task(self, task_id: str, config: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Execute a scheduled or manually triggered plugin task."""
        return {"processed": 0}

    async def on_event(self, event: dict[str, Any], config: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Handle a subscribed host event."""
        return {"handled": False}

    async def on_webhook(self, request: dict[str, Any], config: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        """Handle a host-authenticated inbound webhook request."""
        return {"status": 404, "body": {"error": "not_found"}}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a manifest-declared settings or media-panel action."""
        raise NotImplementedError

    async def on_install(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called after the plugin is installed. Receives no secrets."""
        return None

    async def on_upgrade(self, from_version: str, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called after upgrading from ``from_version``. Receives no secrets."""
        return None

    async def on_uninstall(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called when the plugin is uninstalled. Receives no secrets."""
        return None

    async def on_enable(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called when the plugin is enabled. Receives no secrets."""
        return None

    async def on_disable(self, ctx: PluginContext | None = None) -> dict[str, Any] | None:
        """Optional hook called when the plugin is disabled. Receives no secrets."""
        return None


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="workflow",
    major=1,
    minor=0,
    base_class=WorkflowPlugin,
    methods={
        "describe": MethodSpec("describe", secrets=False),
        "validate": MethodSpec("validate", ("config",), secrets=False),
        "migrate": MethodSpec("migrate", ("from_version", "settings"), secrets=False),
        "contributions": MethodSpec("contributions", ("config",), secrets=False),
        "options": MethodSpec("options", ("field", "config"), secrets=False),
        "test": MethodSpec("test", ("config",), secrets=False),
        "match": MethodSpec("match", ("request",), secrets=False),
        "run": MethodSpec("run", ("request",), secrets=False),
        "on_task": MethodSpec("on_task", ("task_id", "config"), secrets=False),
        "on_event": MethodSpec("on_event", ("event", "config"), secrets=False),
        "on_webhook": MethodSpec("on_webhook", ("request", "config"), secrets=False),
        "run_action": MethodSpec(
            "run_action", ("action", "config"), secrets=False, optional_params=("target", "params")
        ),
        **lifecycle_methods(),
    },
)

__all__ = ["KIND_API", "SPEC", "WorkflowPlugin"]
