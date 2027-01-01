# coding=utf-8
"""What a person agrees to when a plugin is installed or updated.

``install_summary`` describes an install: the plugin and every plugin its closure would add, with
where each comes from and whether Bazarr+ trusts that source, the permissions each asks for (marked
enforced when this host's worker sandbox enforces them and declared otherwise), the fixed origins its
code contacts, any binary or container it runs, and what the closure needs that no plugin supplies.
``update_delta`` describes only what an update adds to what is already installed.

Each summary carries a digest of the facts it shows. The install or update request returns that
digest, and the host refuses the request when the set it would act on no longer matches, so a catalog
refresh between the dialog and the install cannot slip something in that nobody saw. Marks are left out
of the digest: they describe this host's sandbox, which can finish probing in between, and the
facts they describe do not change.
"""

from __future__ import annotations

import hashlib
import json

from typing import Any, Callable, Mapping

from .closure import Closure, Member, installed_plugins
from .compatibility import host_platform
from .kinds import SUBTITLE_PROVIDER
from .plugin_manifest import ARCHIVE, OCI, PluginManifest
from .service_spec import (
    GPU_PROFILE_CUDA,
    GPU_PROFILE_VULKAN,
    NETWORK_PROFILE_VPN_TUNNEL,
)

DIGEST_PREFIX = "sha256:"
ENFORCED = "enforced"
DECLARED = "declared"
_FILESYSTEM_PERMISSIONS = frozenset({"media_read", "media_write", "data_dir"})


def permission_mark(
    permission: str,
    sandbox: Mapping[str, Any] | None,
    *,
    kind: str,
    artifact: str | None = None,
) -> str:
    """``enforced`` when the worker sandbox of this host enforces what the permission names, else ``declared``."""
    sandbox = sandbox or {}
    if artifact in (OCI, ARCHIVE):
        # Managed OCI containers (isolated by Docker) and native archive daemons do not run inside
        # the Python Landlock worker sandbox, so Landlock does not enforce their permissions.
        return DECLARED
    if kind == SUBTITLE_PROVIDER:
        # The provider profile confines folders, but leaves outbound connections open apart from its own host ports.
        providers = sandbox.get("providers") or {}
        if (
            permission in _FILESYSTEM_PERMISSIONS
            and providers.get("enabled") is not False
            and providers.get("state") == ENFORCED
        ):
            return ENFORCED
        return DECLARED
    if not sandbox.get("workers_sandboxed"):
        return DECLARED
    if permission == "network":
        return ENFORCED if sandbox.get("network") == ENFORCED else DECLARED
    if permission in _FILESYSTEM_PERMISSIONS:
        return ENFORCED if sandbox.get("filesystem") == ENFORCED else DECLARED
    return DECLARED


def sandbox_status() -> dict[str, Any]:
    """The cached sandbox probe, never waiting on it. A probe that cannot be read marks everything declared."""
    try:
        from .sandbox.spawn import sandbox_status_nowait

        return sandbox_status_nowait()
    except Exception:
        return {}


_WHISPER_GPU_CAPABILITY = "whisper_gpu.v1"
_WHISPER_GPU_CUDA_CAPABILITY = "whisper_gpu_cuda.v1"
_WHISPER_GPU_VULKAN_CAPABILITY = "whisper_gpu_vulkan.v1"
_GPU_PROFILE_LABELS = {
    GPU_PROFILE_CUDA: "NVIDIA GPU (CUDA)",
    GPU_PROFILE_VULKAN: "AMD or Intel GPU (/dev/dri Vulkan)",
}


def _binaries(plugin: PluginManifest) -> list[dict[str, str]]:
    if plugin.artifact in (ARCHIVE, OCI):
        return [{"artifact": plugin.artifact, "process": plugin.process}]
    return []


def _hardware_access(plugin: PluginManifest) -> list[str]:
    """Host GPU hardware passthrough granted to managed OCI GPU services.

    A manifest with ``service_spec`` is judged by its declared ``gpu_profile`` alone, the same enum the host
    derives the container's devices from. The capability and id checks serve only an installed manifest
    written before ``service_spec`` existed. The labels are part of the consent digest, so they stay fixed.
    """
    if plugin.artifact != OCI:
        return []
    if plugin.service_spec is not None:
        spec_access: list[str] = []
        label = _GPU_PROFILE_LABELS.get(plugin.service_spec.gpu_profile)
        if label:
            spec_access.append(label)
        if plugin.service_spec.network_profile == NETWORK_PROFILE_VPN_TUNNEL:
            spec_access.append("VPN Tunnel (NET_ADMIN + /dev/net/tun)")
        return spec_access
    access: list[str] = []
    if (
        _WHISPER_GPU_CUDA_CAPABILITY in plugin.provides
        or plugin.plugin_id == "whisper_gpu_cuda"
    ):
        access.append("NVIDIA GPU (CUDA)")
    if (
        _WHISPER_GPU_VULKAN_CAPABILITY in plugin.provides
        or plugin.plugin_id == "whisper_gpu_vulkan"
    ):
        access.append("AMD or Intel GPU (/dev/dri Vulkan)")
    if not access and _WHISPER_GPU_CAPABILITY in plugin.provides:
        access.append("GPU hardware passthrough")
    return access


def _destination_fields(plugin: PluginManifest) -> set[str]:
    """The settings fields the user points at an address, which are destinations the manifest does not fix."""
    keys = {
        str(field.get("key"))
        for field in plugin.settings_fields
        if field.get("destination") is True
    }
    for type_id, fields in plugin.backend_fields:
        keys.update(
            f"{type_id}.{field.get('key')}"
            for field in fields
            if field.get("destination") is True
        )
    return keys


def _member_facts(member: Member, plat: str | None = None) -> dict[str, Any]:
    plugin = member.plugin
    asset = plugin.archive_for(plat or host_platform())
    return {
        "id": plugin.plugin_id,
        "version": plugin.version,
        "bundle_sha256": member.entry["manifest"].get("bundle_sha256"),
        "commit": (member.entry["manifest"].get("source") or {}).get("commit"),
        "permissions": sorted(plugin.permissions),
        "destinations": list(plugin.all_endpoints),
        "destination_fields": sorted(_destination_fields(plugin)),
        "binaries": _binaries(plugin),
        "hardware_access": _hardware_access(plugin),
        "archive_sha256": asset.sha256 if asset is not None else None,
        "memory_request": plugin.memory_request,
    }


def digest_of(facts: Any) -> str:
    encoded = json.dumps(
        facts, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return DIGEST_PREFIX + hashlib.sha256(encoded.encode("ascii")).hexdigest()


def install_summary(
    closure: Closure,
    describe_source: Callable[[Any], dict[str, Any]],
    sandbox: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The consent summary of installing the plugin that is the last member of ``closure``."""
    plat = host_platform()
    members = []
    permissions: dict[str, str] = {}
    destinations: set[str] = set()
    binaries: list[dict[str, str]] = []
    hardware_access: list[str] = []
    download_sizes: list[int] = []
    memory_requests: list[int] = []
    for member in closure.members:
        plugin = member.plugin
        asset = plugin.archive_for(plat)
        member_download_size = asset.size if asset is not None else None
        if member_download_size is not None:
            download_sizes.append(member_download_size)
        if plugin.memory_request is not None:
            memory_requests.append(plugin.memory_request)
        marked = [
            {
                "name": name,
                "mark": permission_mark(
                    name, sandbox, kind=plugin.kind, artifact=plugin.artifact
                ),
            }
            for name in plugin.permissions
        ]
        # A closure-wide mark is enforced only when every member asking for the permission is held to it.
        for item in marked:
            if item["mark"] == DECLARED:
                permissions[item["name"]] = DECLARED
            else:
                permissions.setdefault(item["name"], ENFORCED)
        destinations.update(plugin.all_endpoints)
        for binary in _binaries(plugin):
            if binary not in binaries:
                binaries.append(binary)
        member_hardware = _hardware_access(plugin)
        for item in member_hardware:
            if item not in hardware_access:
                hardware_access.append(item)
        members.append(
            {
                "id": plugin.plugin_id,
                "name": plugin.name,
                "version": plugin.version,
                "kind": plugin.kind,
                "reason": member.reason,
                "source": describe_source(member.entry.get("source")),
                "permissions": marked,
                "destinations": list(plugin.all_endpoints),
                "binaries": _binaries(plugin),
                "hardware_access": member_hardware,
                "download_size": member_download_size,
                "memory_request": plugin.memory_request,
            }
        )
    if not closure.members:
        raise ValueError("a consent summary needs a plugin to describe")
    from .capabilities import declared_capabilities_of

    provided_in_closure = {
        cap for member in closure.members for cap in member.plugin.provides
    }
    satisfied_in_closure = {
        str(item.get("capability"))
        for item in closure.satisfied_by
        if isinstance(item, Mapping) and item.get("capability")
    }
    external = list(closure.external)
    seen_external = set(external)
    for member in closure.members:
        raw_manifest = (
            member.entry.get("manifest") if isinstance(member.entry, Mapping) else None
        )
        if isinstance(raw_manifest, Mapping):
            for cap in sorted(declared_capabilities_of(raw_manifest)):
                if (
                    cap not in seen_external
                    and cap not in provided_in_closure
                    and cap not in satisfied_in_closure
                ):
                    external.append(cap)
                    seen_external.add(cap)
    root = closure.members[-1]
    facts = {
        "members": [_member_facts(member, plat) for member in closure.members],
        "satisfied_by": sorted(
            (item["id"], item["capability"]) for item in closure.satisfied_by
        ),
        "external": external,
    }
    return {
        "plugin": {
            "id": root.plugin_id,
            "name": root.plugin.name,
            "version": root.plugin.version,
            "kind": root.plugin.kind,
        },
        "members": members,
        "already_installed": list(closure.satisfied_by),
        "external_requirements": external,
        "permissions": [
            {"name": name, "mark": permissions[name]} for name in sorted(permissions)
        ],
        "destinations": sorted(destinations),
        "configurable_destinations": any(
            member["destination_fields"] for member in facts["members"]
        ),
        "binaries": binaries,
        "hardware_access": hardware_access,
        "download_size": sum(download_sizes) if download_sizes else None,
        "memory_request": max(memory_requests) if memory_requests else None,
        "digest": digest_of(facts),
    }


_UI_PANEL_KEYS = ("settings_panel", "media_panel")
_EXTRA_MEDIA_PANEL_TYPES = frozenset({"episode", "sports_event"})


def _declared_requirements(plugin: PluginManifest | None) -> set[str]:
    """Host capabilities (including legacy flags) and non-self-provided requirements of ``plugin``."""
    if plugin is None:
        return set()
    from .capabilities import declared_capabilities_of

    provided = set(plugin.provides)
    declared = set(plugin.requires) | set(declared_capabilities_of(plugin.raw))
    return {capability for capability in declared if capability not in provided}


def _declared_ui_panels(plugin: PluginManifest | None) -> set[str]:
    """Sandboxed UI panels declared by ``plugin``."""
    if plugin is None or not isinstance(plugin.ui, Mapping):
        return set()
    panels = {key for key in _UI_PANEL_KEYS if isinstance(plugin.ui.get(key), Mapping)}
    media_panel = plugin.ui.get("media_panel")
    if isinstance(media_panel, Mapping):
        raw_types = media_panel.get("media_types")
        if isinstance(raw_types, list):
            for media_type in raw_types:
                if (
                    isinstance(media_type, str)
                    and media_type in _EXTRA_MEDIA_PANEL_TYPES
                ):
                    panels.add(f"media_panel:{media_type}")
    for raw_key, prefix in (("pages", "page"), ("widgets", "dashboard_widget")):
        items = plugin.ui.get(raw_key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, Mapping):
                    slot_id = item.get("id")
                    if isinstance(slot_id, str) and slot_id:
                        panels.add(f"{prefix}:{slot_id}")
    return panels


def _format_ui_panel_token(token: str) -> str:
    if token == "media_panel:episode":
        return "episode detail panel"
    if token == "media_panel:sports_event":
        return "sports event detail panel"
    if token.startswith("page:"):
        return f"sidebar page ({token[len('page:') :]})"
    if token.startswith("dashboard_widget:"):
        return f"dashboard widget ({token[len('dashboard_widget:') :]})"
    return token


def update_delta(
    state: dict[str, Any],
    installed_manifest: Any,
    new_entry: dict[str, Any],
    new_closure: Closure,
    sandbox: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """What updating to ``new_entry`` adds to what is installed, and whether that needs the person's consent.

    A new destination (a fixed origin, or a settings field the user points at an address), a new
    permission, a new declared capability requirement, a new sandboxed UI panel, a binary or
    container the plugin did not run before, or a plugin joining its closure asks again. A changed
    package set inside the plugin's own hashed environment, or a new version of a binary it already
    runs, asks nothing.
    """
    from .plugin_manifest import parse_plugin_manifest

    new = parse_plugin_manifest(new_entry["manifest"])
    try:
        old = parse_plugin_manifest(installed_manifest)
    except Exception:
        old = None
    old_destinations = set(old.all_endpoints) if old else set()
    old_permissions = set(old.permissions) if old else set()
    old_fields = _destination_fields(old) if old else set()
    old_hardware = set(_hardware_access(old)) if old else set()
    old_requirements = _declared_requirements(old)
    old_ui_panels = _declared_ui_panels(old)
    added_destinations = sorted(set(new.all_endpoints) - old_destinations)
    added_fields = sorted(_destination_fields(new) - old_fields)
    added_permissions = sorted(set(new.permissions) - old_permissions)
    added_hardware = sorted(set(_hardware_access(new)) - old_hardware)
    added_requirements = sorted(_declared_requirements(new) - old_requirements)
    added_ui_panels = sorted(_declared_ui_panels(new) - old_ui_panels)
    added_binaries = [
        binary
        for binary in _binaries(new)
        if not old or binary["artifact"] != old.artifact
    ]
    held = set(installed_plugins(state))
    joining = sorted(
        (
            member
            for member in new_closure.members
            if member.reason != "root" and member.plugin_id not in held
        ),
        key=lambda member: member.plugin_id,
    )
    added_plugins = [
        {
            "id": member.plugin_id,
            "name": member.plugin.name,
            "version": member.plugin.version,
            "kind": member.plugin.kind,
            "permissions": [
                {
                    "name": name,
                    "mark": permission_mark(
                        name,
                        sandbox,
                        kind=member.plugin.kind,
                        artifact=member.plugin.artifact,
                    ),
                }
                for name in member.plugin.permissions
            ],
            "destinations": list(member.plugin.all_endpoints),
            "binaries": _binaries(member.plugin),
            "hardware_access": _hardware_access(member.plugin),
        }
        for member in joining
    ]
    added = {
        "destinations": added_destinations,
        "destination_fields": added_fields,
        "permissions": [
            {
                "name": name,
                "mark": permission_mark(
                    name, sandbox, kind=new.kind, artifact=new.artifact
                ),
            }
            for name in added_permissions
        ],
        "binaries": added_binaries,
        "hardware_access": added_hardware,
        "external_requirements": added_requirements,
        "ui_panels": added_ui_panels,
        "plugins": added_plugins,
    }
    needs = any(added[key] for key in added)
    facts = {
        "id": new.plugin_id,
        "from": old.version if old else None,
        "to": new.version,
        "bundle_sha256": new_entry["manifest"].get("bundle_sha256"),
        "destinations": added_destinations,
        "destination_fields": added_fields,
        "permissions": added_permissions,
        "binaries": added_binaries,
        "hardware_access": added_hardware,
        "external_requirements": added_requirements,
        "ui_panels": added_ui_panels,
        # Everything about each plugin that joins, so a dependency changed after the person agreed no
        # longer matches.
        "plugins": [_member_facts(member) for member in joining],
    }
    return {
        "plugin": {
            "id": new.plugin_id,
            "name": new.name,
            "from_version": old.version if old else None,
            "to_version": new.version,
            "kind": new.kind,
        },
        "needs_consent": needs,
        "added": added,
        "digest": digest_of(facts),
    }


def delta_text(delta: Mapping[str, Any]) -> str:
    """One line naming what an update adds, for a refusal that asks the person to confirm it."""
    added = delta["added"]
    parts = []
    if added["destinations"]:
        parts.append("it contacts " + ", ".join(added["destinations"]))
    if added["destination_fields"]:
        parts.append(
            "it adds the address setting " + ", ".join(added["destination_fields"])
        )
    if added["permissions"]:
        parts.append(
            "it asks for " + ", ".join(item["name"] for item in added["permissions"])
        )
    if added["binaries"]:
        parts.append(
            "it runs " + ", ".join(item["artifact"] for item in added["binaries"])
        )
    if added.get("hardware_access"):
        parts.append(
            "it accesses host GPU hardware ("
            + ", ".join(added["hardware_access"])
            + ")"
        )
    if added.get("external_requirements"):
        parts.append("it requires " + ", ".join(added["external_requirements"]))
    if added.get("ui_panels"):
        parts.append(
            "it adds UI panels "
            + ", ".join(_format_ui_panel_token(item) for item in added["ui_panels"])
        )
    if added["plugins"]:
        parts.append(
            "it installs "
            + ", ".join(
                f"{item['name']} {item['version']}" for item in added["plugins"]
            )
        )
    return "This update needs your consent first: " + "; ".join(parts) + "."
