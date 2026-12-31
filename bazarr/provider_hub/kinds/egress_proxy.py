# coding=utf-8
"""The egress_proxy kind: host-level outbound proxy routing plugins.

Vendor-agnostic platform plumbing for ``bazarr.egress_proxy.v1`` plugins:
- enforces singleton active routing (at most one ``egress_proxy`` plugin
  actively routing through ``EgressProxyRouter`` at a time),
- engages boot-time fail-closed ``CONNECTING`` hold before background tasks
  start when an enabled ``egress_proxy`` plugin has Kill-Switch ON,
- detaches live on disable, uninstall, or revocation (restoring direct or
  legacy proxy routing cleanly), and
- coordinates worker per-token binding and graceful Landlock ABI >= 4
  ``restart_after_drain`` when Kill-Switch toggles ON or OFF.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable, Mapping

from . import EGRESS_PROXY, kind_of, register_kind
from .live import LiveWorkerKind

logger = logging.getLogger(__name__)

EGRESS_PROXY_KIND_API = "bazarr.egress_proxy.v1"
_UNSAFE_TOKEN_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def _safe_worker_token_id(worker_id: str) -> str:
    """Return a colon-free Basic-auth-safe worker token identifier."""
    cleaned = _UNSAFE_TOKEN_CHARS.sub("_", str(worker_id or "").strip()).strip("_")
    return cleaned or "worker"


def _get_egress_router():
    """Return the singleton EgressProxyRouter, or None if unavailable."""
    try:
        from ..egress_router import get_egress_router

        return get_egress_router()
    except Exception:
        return None


def worker_kill_switch_enforced(router: Any = None) -> bool:
    """True when the host egress router is actively routing with Kill-Switch ON."""
    active_router = router if router is not None else _get_egress_router()
    if active_router is None:
        return False
    return bool(active_router.is_routing_active() and active_router.kill_switch)


def worker_egress_binding(
    worker_id: str,
    *,
    kind: str = "",
    leased_targets: Iterable[tuple[str, int]] = (),
    router: Any = None,
) -> tuple[str | None, int | None, bool]:
    """Return ``(egress_proxy_url, router_port, kill_switch_enforced)`` for a worker.

    ``egress_proxy`` plugins themselves are intentionally excluded so the VPN
    control plugin can always reach its local control server to reconnect or
    recover when Kill-Switch is fail-closed.
    """
    if kind == EGRESS_PROXY:
        return None, None, False
    active_router = router if router is not None else _get_egress_router()
    if active_router is None or not active_router.is_routing_active():
        return None, None, False
    port = active_router.port
    if port is None:
        return None, None, False
    proxy_url = active_router.issue_worker_token(
        _safe_worker_token_id(worker_id), leased_targets=leased_targets
    )
    return proxy_url, int(port), bool(active_router.kill_switch)


def release_worker_egress_binding(worker_id: str, *, router: Any = None) -> None:
    """Revoke the per-worker loopback proxy token issued to ``worker_id``."""
    active_router = router if router is not None else _get_egress_router()
    if active_router is None:
        return
    try:
        active_router.revoke_worker_token(_safe_worker_token_id(worker_id))
    except Exception:
        logger.debug("Could not revoke egress worker token", exc_info=True)


def restart_network_workers_after_drain() -> dict[str, int]:
    """Gracefully replace pooled network-capable workers after in-flight requests drain.

    Called only when Landlock ABI >= 4 Kill-Switch port-set enforcement
    transitions (OFF -> ON or ON -> OFF). Upstream server or country swaps that
    leave Kill-Switch state unchanged require zero worker restarts.
    """
    restarted = {"providers": 0, "translators": 0, "standalone": 0}

    # 1. Resident subtitle provider worker pool
    try:
        from .. import resident

        pool = getattr(resident, "_pool", None)
        if pool is not None and hasattr(pool, "restart_all_after_drain"):
            restarted["providers"] = int(pool.restart_all_after_drain())
    except Exception:
        logger.debug(
            "Could not restart resident provider pool after drain", exc_info=True
        )

    # 2. Translator worker pool
    try:
        import sys

        wb = sys.modules.get(
            "subtitles.tools.translate.runtime.worker_binding"
        ) or sys.modules.get("bazarr.subtitles.tools.translate.runtime.worker_binding")
        if wb is not None and hasattr(wb, "restart_all_after_drain"):
            restarted["translators"] = int(wb.restart_all_after_drain())
    except Exception:
        logger.debug(
            "Could not restart translator worker pool after drain", exc_info=True
        )

    # 3. Any standalone non-pooled provider worker clients
    try:
        from .. import worker as hub_worker

        for client in hub_worker.live_workers():
            if getattr(client, "resident_pool_managed", False):
                continue
            try:
                if client.stop_if_idle(0.0, grace_seconds=2.0):
                    restarted["standalone"] += 1
            except Exception:
                pass
    except Exception:
        logger.debug("Could not cycle standalone provider workers", exc_info=True)

    return restarted


def other_enabled_egress_plugin(
    plugin_id: str,
    installations: Mapping[str, Any] | None = None,
) -> str | None:
    """Return another installed, enabled ``egress_proxy`` plugin id, or None."""
    rows = installations
    if rows is None:
        try:
            from .. import state as hub_state

            raw = hub_state.load_state().get("installations")
            rows = raw if isinstance(raw, Mapping) else {}
        except Exception:
            return None
    for pid, row in rows.items():
        if pid == plugin_id or not isinstance(row, Mapping):
            continue
        if kind_of(row) != EGRESS_PROXY:
            continue
        if row.get("state") == "removed" or row.get("revoked") or row.get("blocked"):
            continue
        if bool(row.get("enabled", True)):
            return str(pid)
    return None


def boot_hold_if_configured() -> str | None:
    """Engage boot-time ``CONNECTING`` hold if an active ``egress_proxy`` has Kill-Switch ON.

    Reads only non-secret fields from the plugin's stored settings file so the
    fail-closed hold engages before any background provider search or scheduler
    job starts.
    """
    router = _get_egress_router()
    if router is None:
        return None
    try:
        from .. import plugin_host
        from .. import state as hub_state

        installations = hub_state.load_state().get("installations")
        if not isinstance(installations, Mapping):
            return None
    except Exception:
        return None

    for plugin_id, row in installations.items():
        if not isinstance(row, Mapping) or kind_of(row) != EGRESS_PROXY:
            continue
        if not plugin_host.is_live(row):
            continue
        try:
            cfg_path = plugin_host.settings_path(plugin_id)
            if not cfg_path.is_file() or cfg_path.is_symlink():
                continue
            stored = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(stored, Mapping):
            continue
        mode = str(stored.get("mode") or "disabled").strip()
        kill_switch = stored.get("kill_switch", True) is not False
        if mode not in ("managed_service", "external_proxy") or not kill_switch:
            continue
        raw_manifest = row.get("manifest")
        manifest = raw_manifest if isinstance(raw_manifest, Mapping) else {}
        plugin_name = str(manifest.get("name") or plugin_id)
        bypass_rules = stored.get("bypass_rules")
        if not isinstance(bypass_rules, list):
            bypass_rules = []
        router.activate_boot_hold(
            plugin_id,
            plugin_name,
            kill_switch=True,
            bypass_rules=[str(r) for r in bypass_rules if isinstance(r, str)],
            bypass_local_targets=stored.get("bypass_local_targets", True) is not False,
            route_remote_arr=stored.get("route_remote_arr", False) is True,
        )
        logger.info(
            "Engaged boot-time fail-closed egress hold for plugin %s", plugin_id
        )
        return str(plugin_id)
    return None


class EgressProxyKind(LiveWorkerKind):
    name = EGRESS_PROXY
    kind_api = EGRESS_PROXY_KIND_API
    kind_apis = frozenset({EGRESS_PROXY_KIND_API})
    noun = "egress proxy"
    keeps_data = True
    public_ops = frozenset(
        {"describe", "validate", "resolve_route", "get_status", "test", "run_action"}
    )

    def set_enabled(self, installation: dict[str, Any], enabled: bool) -> bool:
        plugin_id = str(installation.get("provider_id") or "")
        if enabled and plugin_id:
            conflict = other_enabled_egress_plugin(plugin_id)
            if conflict is not None:
                logger.warning(
                    "Refusing to enable egress proxy %s while %s is already enabled",
                    plugin_id,
                    conflict,
                )
                return False
        return super().set_enabled(installation, enabled)

    def detach(
        self,
        plugin_id: str,
        *,
        withdraw: bool,
        grace: float | None = None,
        release_key: str | None = None,
    ):
        # Preserve the active route when draining only a replaced release during a
        # live upgrade (withdraw=False with an explicit previous release_key).
        router = _get_egress_router()
        if (
            (withdraw or release_key is None)
            and router is not None
            and router.route.plugin_id == plugin_id
        ):
            prev_state = (
                router.is_routing_active(),
                worker_kill_switch_enforced(router),
            )
            router.disable()
            next_state = (
                router.is_routing_active(),
                worker_kill_switch_enforced(router),
            )
            if next_state != prev_state:
                restart_network_workers_after_drain()
        return super().detach(
            plugin_id,
            withdraw=withdraw,
            grace=grace,
            release_key=release_key,
        )


EGRESS_PROXY_KIND = register_kind(EgressProxyKind())
