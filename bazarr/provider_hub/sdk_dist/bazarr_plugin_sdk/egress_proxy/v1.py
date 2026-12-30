"""The ``bazarr.egress_proxy.v1`` kind.

An egress proxy plugin subclasses :class:`EgressProxyPlugin` and is named as
the runtime entry of its manifest. It provides generic outbound proxy routing
configuration (such as a managed VPN tunnel service, an external HTTP/HTTPS
proxy, or a monitor-only container tunnel) and status/actions for Bazarr+'s
host-level loopback ``EgressProxyRouter``.

``resolve_route``, ``get_status``, ``test``, and ``run_action`` receive
``secrets`` as a separate keyword argument. ``describe``, ``validate``,
``migrate``, and all lifecycle hooks (``on_install``, ``on_upgrade``,
``on_uninstall``, ``on_enable``, ``on_disable``) are strictly secret-free.
"""

from __future__ import annotations

from typing import Any, ClassVar, TypedDict

from .._worker_base import LifecycleHooksMixin
from ..context import PluginContext
from ..kinds import KindSpec, MethodSpec, lifecycle_methods

KIND_API = "bazarr.egress_proxy.v1"

EGRESS_MODES: frozenset[str] = frozenset(
    {
        "managed_service",
        "external_proxy",
        "monitor_only",
        "disabled",
    }
)

EGRESS_STATES: frozenset[str] = frozenset(
    {
        "disabled",
        "connecting",
        "active",
        "fail_closed",
        "bypass_on_failure",
        "degraded",
        "error",
    }
)


class _EgressRouteSpecRequired(TypedDict):
    mode: str


class EgressRouteSpec(_EgressRouteSpecRequired, total=False):
    """Typed route specification returned by :meth:`EgressProxyPlugin.resolve_route`."""

    kill_switch: bool
    bypass_rules: list[str]
    bypass_local_targets: bool
    route_remote_arr: bool
    proxy_url: str | None
    proxy_username: str | None
    proxy_password: str | None
    service_plugin_id: str | None
    service_capability: str | None
    runtime_env: dict[str, str]
    secret_files: dict[str, str]
    control_url: str | None
    control_api_key: str | None
    control_headers: dict[str, str]
    connect_timeout_seconds: int | float
    label: str


class _EgressStatusRequired(TypedDict):
    state: str


class EgressStatus(_EgressStatusRequired, total=False):
    """Typed runtime status returned by :meth:`EgressProxyPlugin.get_status`."""

    mode: str
    connected: bool
    kill_switch: bool
    public_ip: str | None
    country: str | None
    region: str | None
    city: str | None
    isp: str | None
    organization: str | None
    latency_ms: int | float | None
    uptime_seconds: int | float | None
    proxied_count: int
    bypassed_count: int
    blocked_count: int
    message: str
    details: dict[str, Any]


class _TestResultRequired(TypedDict):
    ok: bool


class TestResult(_TestResultRequired, total=False):
    """Typed connectivity verification result returned by :meth:`EgressProxyPlugin.test`."""

    message: str
    public_ip: str | None
    country: str | None
    latency_ms: int | float | None
    details: dict[str, Any]


class EgressProxyPlugin(LifecycleHooksMixin):
    """Base class of an egress proxy plugin. Construct it without arguments."""

    kind_apis: ClassVar[tuple[str, ...]] = (KIND_API,)
    # Maximum concurrent calls this worker accepts. The host never exceeds it.
    max_in_flight: ClassVar[int] = 4

    def describe(self) -> dict[str, Any]:
        """Return egress proxy capabilities and runtime metadata."""
        raise NotImplementedError

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Validate ``config`` and return ``{"valid": bool, "errors": [...]}``."""
        return {"valid": True, "errors": []}

    def migrate(self, from_version: int, settings: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        """Bring settings saved under an older ``settings_version`` to the current one.

        Return the migrated settings mapping. Receives no worker-side secrets.
        """
        return dict(settings)

    async def resolve_route(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> EgressRouteSpec | dict[str, Any]:
        """Resolve the active :class:`EgressRouteSpec` for the host router."""
        raise NotImplementedError

    async def get_status(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> EgressStatus | dict[str, Any]:
        """Return current :class:`EgressStatus` including connectivity and exit metadata."""
        raise NotImplementedError

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> TestResult | dict[str, Any]:
        """Verify readiness or connectivity against the given configuration."""
        return {"ok": True, "message": "Ready"}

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
        """Run a manifest-declared settings, page, or dashboard widget action."""
        raise NotImplementedError


SPEC = KindSpec(
    kind_api=KIND_API,
    wire_kind="egress_proxy",
    major=1,
    minor=0,
    base_class=EgressProxyPlugin,
    methods={
        "describe": MethodSpec("describe", secrets=False),
        "validate": MethodSpec("validate", ("config",), secrets=False),
        "migrate": MethodSpec("migrate", ("from_version", "settings"), secrets=False),
        "resolve_route": MethodSpec("resolve_route", ("config",), secrets=True),
        "get_status": MethodSpec("get_status", ("config",), secrets=True),
        "test": MethodSpec("test", ("config",), secrets=True),
        "run_action": MethodSpec(
            "run_action", ("action", "config"), secrets=True, optional_params=("target", "params")
        ),
        **lifecycle_methods(),
    },
)

__all__ = [
    "EGRESS_MODES",
    "EGRESS_STATES",
    "EgressProxyPlugin",
    "EgressRouteSpec",
    "EgressStatus",
    "KIND_API",
    "SPEC",
    "TestResult",
]
