"""Shared base classes and MethodSpec builder for worker plugin kinds."""

from __future__ import annotations

from typing import Any

from .context import PluginContext
from .kinds import MethodSpec, lifecycle_methods


class LifecycleHooksMixin:
    """Default no-op lifecycle hooks shared by schema-2 plugin base classes."""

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


class StandardWorkerPlugin(LifecycleHooksMixin):
    """Common defaults for live-attached worker plugin kinds."""

    def describe(self) -> dict[str, Any]:
        """Return runtime capabilities and limits."""
        raise NotImplementedError

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Normalize and validate ``config`` without network calls."""
        return {"valid": True, "errors": [], "contributions": {}}

    def migrate(self, from_version: int, settings: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Bring settings saved under an older ``settings_version`` to the current one."""
        return dict(settings)

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Return UI actions, tasks, events, webhooks, or selectable options for ``config``."""
        return {}

    async def options(
        self,
        field: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> list[dict[str, Any]]:
        """Return live choices for a settings field."""
        return []

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Verify readiness or connectivity against the given configuration."""
        raise NotImplementedError

    async def on_task(
        self,
        task_id: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Execute a scheduled or manually triggered plugin task."""
        return {"ok": True}

    async def on_event(
        self,
        event: dict[str, Any],
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Handle a subscribed host event."""
        return {"handled": False}

    async def on_webhook(
        self,
        request: dict[str, Any],
        config: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        """Handle a host-authenticated inbound webhook request without worker-side secrets."""
        return {"status": 404, "body": {"error": "not_found"}}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run a manifest-declared settings or media-panel action."""
        raise NotImplementedError


def standard_worker_methods(primary_op: str) -> dict[str, MethodSpec]:
    """Return the wire MethodSpec mapping for a standard worker kind with ``primary_op``."""
    return {
        "describe": MethodSpec("describe", secrets=False),
        "validate": MethodSpec("validate", ("config",), secrets=False),
        "migrate": MethodSpec("migrate", ("from_version", "settings"), secrets=False),
        "contributions": MethodSpec("contributions", ("config",), secrets=False),
        "options": MethodSpec("options", ("field", "config"), secrets=True),
        "test": MethodSpec("test", ("config",), secrets=True),
        primary_op: MethodSpec(primary_op, ("request",), embed_secrets_in="request"),
        "on_task": MethodSpec("on_task", ("task_id", "config"), secrets=True),
        "on_event": MethodSpec("on_event", ("event", "config"), secrets=True),
        "on_webhook": MethodSpec("on_webhook", ("request", "config"), secrets=False),
        "run_action": MethodSpec(
            "run_action", ("action", "config"), secrets=True, optional_params=("target", "params")
        ),
        **lifecycle_methods(),
    }
