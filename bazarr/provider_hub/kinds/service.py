# coding=utf-8
"""The service kind: plugins that run something other plugins need, such as FlareSolverr.

A service ``provides`` capabilities (``flaresolverr.v1``). A plugin that ``requires`` one gets the address of
a service for the length of each call, through a lease (see ``provider_hub.leases``), and never keeps it. Where the
service runs is one of two things:

* a service the user runs and points Bazarr+ at: a remote binding, an address with a Test, a health status and an
  "External" label. Bazarr+ never starts, stops or upgrades it, and it is not a plugin at all;
* a service plugin Bazarr+ runs itself, a managed container behind its authenticating front. Enabled when
  ``BAZARR_MANAGED_CONTAINERS`` is set and a Docker daemon is reachable; ``provider_hub.managed_services``
  handles boot orphan cleanup, on-demand worker/front startup, idle shutdown, and uninstall cleanup.

A service is switched off, removed or revoked live. The detach closes every lease the service gave out, so no
token outlives it, and stops what it runs.
"""

from __future__ import annotations

import logging
from typing import Any, Sequence

from . import ATTACH_LIVE, DETACH_LIVE, SERVICE, Kind, register_kind

logger = logging.getLogger(__name__)

SERVICE_KIND_API = "bazarr.service.v1"
_WHISPER_GPU_SERVICE_IDS = frozenset({"whisper_gpu_cuda", "whisper_gpu_vulkan"})


def _emit_settings_update_if_whisper_gpu(plugin_id: str) -> None:
    if plugin_id not in _WHISPER_GPU_SERVICE_IDS:
        return
    try:
        from app.event_handler import event_stream

        event_stream(type="settings")
    except Exception:
        logger.debug("Could not emit settings refresh event for service %s", plugin_id)


class ServiceKind(Kind):
    name = SERVICE
    kind_apis = frozenset({SERVICE_KIND_API})
    attach_policy = ATTACH_LIVE
    detach_policy = DETACH_LIVE
    noun = "service"

    def detach(
        self,
        plugin_id: str,
        *,
        withdraw: bool,
        grace: float | None = None,
        release_key: str | None = None,
    ):
        """Nothing new is leased from the service, the leases it gave out are closed and what it runs is stopped.

        ``grace`` does not apply: a lease on a service that is going away is not left to run out, the way a call
        of a provider may be. The calls that held one fail on their next request to it. The returned thread ends
        when what the service ran has stopped.

        On a live replacement (``withdraw=False`` with ``release_key`` set), ``on_activated`` already swaps the
        registered service atomically via ``_swap_registered_service``, so draining afterwards must not unregister
        the newly active service.
        """
        if not withdraw and release_key is not None:
            return []
        from .. import leases

        return leases.detach_service(plugin_id)

    def on_installed(
        self, plugin_id: str, missing_required: Sequence[str] = ()
    ) -> bool:
        _emit_settings_update_if_whisper_gpu(plugin_id)
        return True

    def on_removed(self, plugin_id: str) -> bool:
        _emit_settings_update_if_whisper_gpu(plugin_id)
        return True

    def after_removed(self, plugin_id: str, keep_data: bool = False) -> bool | None:
        from ..managed_services import remove_managed_service

        remove_managed_service(plugin_id)
        _emit_settings_update_if_whisper_gpu(plugin_id)
        return True

    def on_activated(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
    ) -> str | None:
        from ..managed_services import register_active_service

        try:
            register_active_service(plugin_id, manifest)
        except Exception as error:
            logger.warning(
                "Could not register activated service %s (%s)",
                plugin_id,
                type(error).__name__,
            )
            _emit_settings_update_if_whisper_gpu(plugin_id)
            return f"Could not register managed service ({type(error).__name__})."
        _emit_settings_update_if_whisper_gpu(plugin_id)
        return None

    def on_attached_live(
        self,
        plugin_id: str,
        previous_manifest: dict[str, Any] | None,
        manifest: dict[str, Any],
        *,
        draining: bool = False,
    ) -> None:
        _emit_settings_update_if_whisper_gpu(plugin_id)
        return None

    def set_enabled(self, installation: dict[str, Any], enabled: bool) -> bool:
        installation["enabled"] = bool(enabled)
        plugin_id = str(installation.get("provider_id") or "")
        if (
            enabled
            and installation.get("state") == "active"
            and installation.get("active_version")
            and not installation.get("revoked")
            and not installation.get("blocked")
        ):
            manifest = installation.get("manifest")
            if isinstance(manifest, dict) and plugin_id:
                try:
                    from ..managed_services import register_active_service

                    register_active_service(plugin_id, manifest)
                except Exception as error:
                    logger.warning(
                        "Could not re-register service %s (%s)",
                        plugin_id,
                        type(error).__name__,
                    )
        if plugin_id:
            _emit_settings_update_if_whisper_gpu(plugin_id)
        return True

    def smoke_test(
        self, validated, bundle_path, python_path, timeout=None, *, data_dir=None
    ) -> None:
        from ..compatibility import host_platform
        from ..managed_services import build_archive_service_spec, build_service_spec
        from ..plugin_manifest import ARCHIVE, OCI, parse_plugin_manifest
        from ..runtime import archive_daemon, archive_store
        from ..state import provider_hub_dir

        plugin = parse_plugin_manifest(validated.raw)
        if plugin.artifact == OCI:
            build_service_spec(plugin)
            return
        if plugin.artifact == ARCHIVE and plugin.process == "daemon":
            plat = host_platform()
            spec = build_archive_service_spec(plugin, plat=plat)
            if spec.requires_xvfb:
                archive_daemon.check_flaresolverr_host_prereqs()
            hub_root = provider_hub_dir()
            download_timeout = 300.0 if timeout is None else max(30.0, float(timeout))
            archive_store.download_and_extract(
                hub_root,
                plugin.plugin_id,
                plugin.version,
                plat,
                spec.asset,
                timeout=download_timeout,
            )
            archive_store.verify_extracted(
                hub_root, plugin.plugin_id, plugin.version, plat, spec.asset
            )

    def validate_manifest(
        self, manifest, trusted: bool, *, allow_local_source: bool = False
    ):
        from ..manifest import ManifestValidationError, validate_plugin_bundle
        from ..plugin_manifest import parse_plugin_manifest

        validated = validate_plugin_bundle(
            manifest, allow_local_source=allow_local_source
        )
        if validated.kind != SERVICE or validated.api_version != SERVICE_KIND_API:
            raise ManifestValidationError(f"this is not a {SERVICE_KIND_API} manifest")
        if not parse_plugin_manifest(manifest).provides:
            raise ManifestValidationError(
                "a service must provide at least one capability, such as flaresolverr.v1"
            )
        return validated


SERVICE_KIND = register_kind(ServiceKind())
