# coding=utf-8
"""Manifest v2: the envelope every plugin kind shares.

Schema 2 adds what the platform needs to decide whether, where and how a
plugin can run, and what it depends on. Schema-1 provider manifests stay
valid: they are lifted into the same envelope with the values they have
always meant, a subtitle provider shipped as a Python bundle and run as a
stdio worker on any platform.

Only the envelope is checked here. The fields a kind adds (a provider's
entry module and config schema, for example) are the kind's to validate.
Keys this host does not know are kept in the manifest and ignored.

The compatibility fields (``kind_api``, ``min_host_version``, ``platforms``,
``python_tags`` and ``runtime``) are checked when the manifest is read. The
listing, install and selection then check them against the running host
(compatibility.py), so a plugin the host cannot run is refused with the reason.
"""

from __future__ import annotations

import re

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from .manifest import ManifestValidationError
from .service_spec import ServiceSpec, parse_service_spec

PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
KIND_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
KIND_API_RE = re.compile(r"^bazarr\.[a-z][a-z0-9_]*\.v(?P<major>[1-9][0-9]*)$")
CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\.v[1-9][0-9]*$")
SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
# A fixed origin a plugin's code contacts, written in full as scheme, host and
# port (https://openrouter.ai:443) so that a change in any of the three is a
# new origin. A destination the user types is a settings field instead.
ENDPOINT_RE = re.compile(
    r"^(?P<scheme>https|http)://"
    r"(?P<host>(?=.{1,253}:)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})"
    r":(?P<port>[1-9][0-9]{0,4})$"
)
# The image a managed container runs, named without a tag or a digest: an optional registry host
# (with a dot or a port, or localhost) and a lowercase repository path, as Docker reads them.
OCI_IMAGE_RE = re.compile(
    r"(?:(?:localhost|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"|[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?=:))(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*\Z"
)
# The digest of the multi-arch image index (the manifest list a registry serves for the image name),
# not of one platform's manifest: the same pin then holds on every architecture. Only sha256.
OCI_INDEX_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
OCI_IMAGE_MAX_CHARS = 255
ARCHIVE_FORMATS = frozenset({"tar.gz", "zip"})
ARCHIVE_MAX_SIZE = 1024 * 1024 * 1024  # 1 GiB
ARCHIVE_MAX_URL_CHARS = 2048
ARCHIVE_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
MEMORY_REQUEST_MAX_BYTES = 8 * 1024 * 1024 * 1024  # 8 GiB
SEMVER_RE = re.compile(
    r"^v?(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

ANY_PLATFORM = "any"
PLATFORMS = frozenset(
    {
        ANY_PLATFORM,
        "linux-x86_64",
        "linux-aarch64",
        "linux-armv7l",
        "linux-i686",
        "linux-musl-x86_64",
        "linux-musl-aarch64",
        "windows-x86_64",
        "macos-x86_64",
        "macos-arm64",
    }
)

PYTHON_BUNDLE = "python"
STDIO_WORKER = "worker"
ARCHIVE = "archive"
OCI = "oci"
# The runtime pairs a manifest may declare. Whether this host runs a declared pair is
# decided by AVAILABLE_RUNTIMES in compatibility.py.
RUNTIME_COMBINATIONS = frozenset(
    {
        (PYTHON_BUNDLE, STDIO_WORKER),
        (ARCHIVE, STDIO_WORKER),
        (ARCHIVE, "daemon"),
        (OCI, "daemon"),
        ("none", "external"),
    }
)
PERMISSIONS = frozenset(
    {
        "network",
        "media_read",
        "media_write",
        "data_dir",
        "binaries",
        "docker",
        "interactive_login",
        "vpn_tunnel",
    }
)
# The keys a login declares, and the sign-in flows it may name: a device code the user enters on
# another device, or a paste code the user copies back.
LOGIN_KEYS = frozenset({"argv", "flow", "paths"})
LOGIN_FLOWS = frozenset({"device_code", "paste_code"})
SETTING_TYPES = frozenset(
    {
        "text",
        "secret",
        "number",
        "integer",
        "toggle",
        "choice",
        "list",
        "key_list",
        "orderable_list",
        "options",
    }
)
# The host owns these fields of a back end: it keeps them in columns of their own, outside the settings
# JSON, and treats them as plain values. A manifest may declare one to label it or set its limits, but not
# as a secret or an address, which would need the handling the host does not give them.
BACKEND_HOST_FIELD_KEYS = frozenset(
    {"model", "price_input_per_million", "price_output_per_million"}
)
# The types a field may carry the ``secret`` flag on: the host draws exactly these as a masked secret. Any other
# type marked secret would be drawn as a plain input, so a manifest that does that is refused.
SECRET_FLAG_TYPES = frozenset({"text", "secret", "key_list"})
HOST_CAPABILITY_PREFIX = "host."
MEDIA_PANEL_TYPES = frozenset(
    {"movie", "series", "episode", "source", "sports", "sports_event"}
)
UI_MEDIA_TYPES = MEDIA_PANEL_TYPES
UI_KEYS = frozenset({"entry", "media_panel", "settings_panel", "pages", "widgets"})
UI_MEDIA_PANEL_KEYS = frozenset({"label", "icon", "media_types"})
UI_SETTINGS_PANEL_KEYS = frozenset({"entry", "label", "full_bleed"})
UI_PAGE_KEYS = frozenset({"id", "label", "entry", "icon", "full_bleed"})
UI_WIDGET_KEYS = frozenset({"id", "label", "entry", "size", "height"})
UI_ICON_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
UI_SLOT_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
UI_RESERVED_SLOT_IDS = frozenset({"constructor", "__proto__", "prototype"})
UI_SLOT_LABEL_MAX = 48
UI_MAX_PAGES = 2
UI_MAX_WIDGETS = 2
UI_ICON_ALLOWLIST = frozenset(
    {
        "puzzle",
        "plug",
        "wrench",
        "sliders",
        "bolt",
        "clock",
        "list",
        "table",
        "chart",
        "activity",
        "file",
        "folder",
        "search",
        "globe",
        "film",
        "tv",
    }
)
UI_WIDGET_SIZES = frozenset({"half", "full"})
UI_WIDGET_HEIGHT_MIN = 160
UI_WIDGET_HEIGHT_MAX = 480
UI_WIDGET_HEIGHT_DEFAULT = 240
# CPython compatibility tags of the wheels an entry's closure ships (cp312,
# cp313, cp314, cp315), or py3 when every wheel is pure Python.
PYTHON_TAG_RE = re.compile(r"^(?:cp3[0-9]{1,2}|py3)$")


@dataclass(frozen=True)
class Extends:
    plugin_id: str
    capability: str


@dataclass(frozen=True)
class ArchiveAsset:
    """One pinned prebuilt archive for a specific host platform."""

    url: str
    sha256: str
    size: int
    format: str
    entrypoint: str


@dataclass(frozen=True)
class PluginManifest:
    raw: dict[str, Any]
    schema_version: int
    plugin_id: str
    kind: str
    kind_api: str
    name: str
    version: str
    min_host_version: str | None
    platforms: tuple[str, ...]
    artifact: str
    process: str
    permissions: tuple[str, ...]
    requires: tuple[str, ...]
    provides: tuple[str, ...]
    extends: Extends | None
    settings_version: int | None
    settings_fields: tuple[dict[str, Any], ...]
    endpoints: tuple[str, ...] = ()
    python_tags: tuple[str, ...] = ()
    # Per back-end type, for a plugin that serves several (settings.backend_types):
    # (type id, origins) and (type id, fields), sorted by type id.
    backend_endpoints: tuple[tuple[str, tuple[str, ...]], ...] = ()
    backend_fields: tuple[tuple[str, tuple[dict[str, Any], ...]], ...] = ()
    # The validated login a back end declares (argv, flow and paths), or None when it declares none.
    login: dict[str, Any] | None = None
    # For an oci runtime only: the image name (no tag) and the digest of its multi-arch index.
    oci_image: str | None = None
    oci_index_digest: str | None = None
    # For an archive runtime: sorted (platform, ArchiveAsset) pairs and optional disclosed memory budget.
    archives: tuple[tuple[str, ArchiveAsset], ...] = ()
    memory_request: int | None = None
    # For an (oci, daemon) service only: the validated declarative container spec, or None for a manifest
    # written before service_spec existed (the host then falls back to its legacy built-in specs).
    service_spec: ServiceSpec | None = None
    # The validated declarative settings page (settings_schema.SettingsPage), or None when none is declared.
    settings_page: Any = None
    # Optional sandboxed plugin UI declaration (``entry`` under ``ui/``, optional ``media_panel``, ``settings_panel``, ``pages``, ``widgets``).
    ui: dict[str, Any] | None = None
    # Optional JSON Schema URI from ``$schema`` on schema-2 manifests.
    schema_uri: str | None = None
    # Optional minimum bazarr-plugin-sdk semantic version on schema-2 manifests.
    min_sdk_version: str | None = None
    # Optional display metadata shown on Plugin Hub cards and detail sheets.
    author: str | None = None
    docs_url: str | None = None
    repository: str | None = None
    homepage: str | None = None

    def archive_for(self, plat: str) -> ArchiveAsset | None:
        """Return the pinned archive asset for ``plat``, or None if not declared."""
        for candidate, asset in self.archives:
            if candidate == plat:
                return asset
        return None

    @property
    def oci_reference(self) -> str | None:
        """The digest-pinned reference a daemon is asked to run, ``image@sha256:...``, or None."""
        if self.oci_image is None or self.oci_index_digest is None:
            return None
        return f"{self.oci_image}@{self.oci_index_digest}"

    @property
    def kind_api_major(self) -> int:
        return int(KIND_API_RE.match(self.kind_api).group("major"))

    @property
    def all_endpoints(self) -> tuple[str, ...]:
        """Every fixed origin the plugin's code contacts: the top-level list and each back-end type's."""
        origins = set(self.endpoints)
        for _type, listed in self.backend_endpoints:
            origins.update(listed)
        return tuple(sorted(origins))


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestValidationError(f"{field} must be a non-empty string")
    return value


def _optional_author(value: Any) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(
            ord(ch) < 0x20 or ord(ch) == 0x7F or (ch.isspace() and ch != " ")
            for ch in value
        )
    ):
        raise ManifestValidationError(
            "author must be a clean non-empty string up to 120 characters"
        )
    cleaned = value.strip()
    if len(cleaned) > 120:
        raise ManifestValidationError(
            "author must be a clean non-empty string up to 120 characters"
        )
    return cleaned


def _optional_http_url(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > ARCHIVE_MAX_URL_CHARS
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
    ):
        raise ManifestValidationError(f"{field} must be a clean http or https URL")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise ManifestValidationError(
            f"{field} must be a clean http or https URL"
        ) from exc
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or "@" in parts.netloc
    ):
        raise ManifestValidationError(f"{field} must be an http or https URL")
    return value


def _string_list(value: Any, field: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ManifestValidationError(f"{field} must be a list of strings")
    if len(set(value)) != len(value):
        raise ManifestValidationError(f"{field} must not repeat a value")
    return list(value)


def _capabilities(value: Any, field: str) -> tuple[str, ...]:
    items = _string_list(value, field)
    for item in items:
        if not CAPABILITY_RE.match(item):
            raise ManifestValidationError(
                f"{field} entry {item!r} must look like name.v1 (lowercase words joined by dots, then a major)"
            )
    return tuple(items)


def _validate_version_text(value: Any, field: str) -> str:
    text = _text(value, field)
    if not SEMVER_RE.match(text):
        raise ManifestValidationError(
            f"{field} must be a semantic version such as 2.8.0"
        )
    return text


def _platforms(value: Any) -> tuple[str, ...]:
    if value is None:
        return (ANY_PLATFORM,)
    items = _string_list(value, "platforms")
    if not items:
        raise ManifestValidationError("platforms must not be empty")
    unknown = sorted(set(items) - PLATFORMS)
    if unknown:
        raise ManifestValidationError(
            f"platforms names an unknown platform: {', '.join(unknown)}"
        )
    if ANY_PLATFORM in items and len(items) > 1:
        raise ManifestValidationError(
            "platforms lists 'any' together with specific platforms"
        )
    return tuple(items)


def _runtime(value: Any) -> tuple[str, str]:
    if value is None:
        return PYTHON_BUNDLE, STDIO_WORKER
    if not isinstance(value, dict):
        raise ManifestValidationError("runtime must be an object")
    artifact = _text(value.get("artifact"), "runtime.artifact")
    process = _text(value.get("process"), "runtime.process")
    if (artifact, process) not in RUNTIME_COMBINATIONS:
        raise ManifestValidationError(
            f"runtime {artifact} run as {process} is not a supported combination"
        )
    return artifact, process


def _oci_pin(value: Any, artifact: str) -> tuple[str | None, str | None]:
    """The image and index digest of an oci runtime, validated; (None, None) for any other artifact.

    An image is pinned by the digest of its multi-arch index, never by a tag: a tag can be moved to
    other content after the catalog was signed. The image name carries neither, so the two parts
    cannot disagree.
    """
    if artifact != OCI:
        return None, None
    # _runtime has already shown that the runtime is an object when the artifact is oci.
    image = value.get("image")
    if not isinstance(image, str) or not image:
        raise ManifestValidationError(
            "runtime.image must name the image an oci runtime starts"
        )
    if "@" in image:
        raise ManifestValidationError(
            "runtime.image must not carry a digest: put it in runtime.index_digest"
        )
    last = image.rsplit("/", 1)[-1]
    if ":" in last:
        raise ManifestValidationError(
            "runtime.image must not name a tag: a tag can move, so pin the image with runtime.index_digest"
        )
    if len(image) > OCI_IMAGE_MAX_CHARS or not OCI_IMAGE_RE.fullmatch(image):
        raise ManifestValidationError(
            "runtime.image must be an image name such as ghcr.io/owner/name"
        )
    digest = value.get("index_digest")
    if not isinstance(digest, str) or not digest:
        raise ManifestValidationError(
            "runtime.index_digest is required for an oci runtime: the sha256 digest of the multi-arch image index"
        )
    if not OCI_INDEX_DIGEST_RE.fullmatch(digest):
        raise ManifestValidationError(
            "runtime.index_digest must be a sha256 digest written as sha256:<64 lowercase hex digits>"
        )
    return image, digest


def _validate_archive_url(url: Any, plat: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise ManifestValidationError(
            f"runtime.archives.{plat}.url must be a non-empty https URL"
        )
    if len(url) > ARCHIVE_MAX_URL_CHARS or any(
        ch.isspace() or ord(ch) < 32 for ch in url
    ):
        raise ManifestValidationError(
            f"runtime.archives.{plat}.url must be a clean https URL"
        )
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ManifestValidationError(
            f"runtime.archives.{plat}.url must use https with a host name and no credentials"
        )
    return url


def _validate_archive_entrypoint(entrypoint: Any, plat: str) -> str:
    if (
        not isinstance(entrypoint, str)
        or not entrypoint.strip()
        or "\\" in entrypoint
        or "\x00" in entrypoint
    ):
        raise ManifestValidationError(
            f"runtime.archives.{plat}.entrypoint must be a relative POSIX path"
        )
    if entrypoint.startswith("/") or any(
        part in ("", ".", "..") for part in entrypoint.split("/")
    ):
        raise ManifestValidationError(
            f"runtime.archives.{plat}.entrypoint must be a relative POSIX path"
        )
    pure = PurePosixPath(entrypoint)
    if pure.is_absolute() or ".." in pure.parts:
        raise ManifestValidationError(
            f"runtime.archives.{plat}.entrypoint must be a relative POSIX path"
        )
    return pure.as_posix()


def _archive_pins(
    value: Any,
    artifact: str,
    process: str,
    platforms: tuple[str, ...],
) -> tuple[tuple[tuple[str, ArchiveAsset], ...], int | None]:
    """Validate optional ``memory_request`` and, for ``(archive, daemon)``, per-platform ``archives``."""
    memory_request: int | None = None
    if (
        isinstance(value, dict)
        and "memory_request" in value
        and value["memory_request"] is not None
    ):
        raw_mem = value["memory_request"]
        if (
            not isinstance(raw_mem, int)
            or isinstance(raw_mem, bool)
            or not 1 <= raw_mem <= MEMORY_REQUEST_MAX_BYTES
        ):
            raise ManifestValidationError(
                f"runtime.memory_request must be an integer between 1 and {MEMORY_REQUEST_MAX_BYTES}"
            )
        memory_request = raw_mem
    if artifact != ARCHIVE or process != "daemon":
        return (), memory_request
    raw_archives = value.get("archives") if isinstance(value, dict) else None
    if not isinstance(raw_archives, dict) or not raw_archives:
        raise ManifestValidationError(
            "runtime.archives is required for an archive daemon plugin"
        )
    unknown_platforms = sorted(set(raw_archives) - PLATFORMS)
    if unknown_platforms:
        raise ManifestValidationError(
            f"runtime.archives names an unknown platform: {', '.join(unknown_platforms)}"
        )
    if set(raw_archives) != set(platforms):
        raise ManifestValidationError(
            "runtime.archives must declare one asset for each platform in platforms"
        )
    assets: list[tuple[str, ArchiveAsset]] = []
    for plat in sorted(raw_archives):
        item = raw_archives[plat]
        if not isinstance(item, dict):
            raise ManifestValidationError(f"runtime.archives.{plat} must be an object")
        url = _validate_archive_url(item.get("url"), plat)
        sha256 = item.get("sha256")
        if not isinstance(sha256, str) or not ARCHIVE_SHA256_RE.fullmatch(sha256):
            raise ManifestValidationError(
                f"runtime.archives.{plat}.sha256 must be 64 lowercase hex digits"
            )
        size = item.get("size")
        if (
            not isinstance(size, int)
            or isinstance(size, bool)
            or not 1 <= size <= ARCHIVE_MAX_SIZE
        ):
            raise ManifestValidationError(
                f"runtime.archives.{plat}.size must be an integer between 1 and {ARCHIVE_MAX_SIZE}"
            )
        fmt = item.get("format")
        if not isinstance(fmt, str) or fmt not in ARCHIVE_FORMATS:
            raise ManifestValidationError(
                f"runtime.archives.{plat}.format must be one of: {', '.join(sorted(ARCHIVE_FORMATS))}"
            )
        entrypoint = _validate_archive_entrypoint(item.get("entrypoint"), plat)
        assets.append(
            (
                plat,
                ArchiveAsset(
                    url=url, sha256=sha256, size=size, format=fmt, entrypoint=entrypoint
                ),
            )
        )
    return tuple(assets), memory_request


def _check_runtime_needs(
    artifact: str,
    process: str,
    platforms: tuple[str, ...],
    permissions: tuple[str, ...],
) -> None:
    """Refuse a manifest that declares a runtime without what that runtime needs.

    A platform archive carries a native build with a digest per platform, so the
    manifest must name the platforms it is built for, and an archive daemon must
    declare the binaries permission. A managed container needs Docker access,
    which a plugin declares as the docker permission. Whether this host can
    start the runtime is decided later, in compatibility.py.
    """
    if artifact == ARCHIVE and ANY_PLATFORM in platforms:
        raise ManifestValidationError(
            f"runtime {artifact} run as {process} ships a native build per platform, "
            "so platforms must name the platforms it is built for, not any"
        )
    if artifact == ARCHIVE and process == "daemon" and "binaries" not in permissions:
        raise ManifestValidationError(
            f"runtime {artifact} run as {process} downloads and executes a native binary, "
            "so permissions must include binaries"
        )
    if artifact == OCI and "docker" not in permissions:
        raise ManifestValidationError(
            f"runtime {artifact} run as {process} starts a managed container, so permissions must include docker"
        )


def _permissions(value: Any) -> tuple[str, ...]:
    items = _string_list(value, "permissions")
    unknown = sorted(set(items) - PERMISSIONS)
    if unknown:
        raise ManifestValidationError(
            f"permissions names an unknown permission: {', '.join(unknown)}"
        )
    return tuple(sorted(items))


def _python_tags(value: Any) -> tuple[str, ...]:
    items = _string_list(value, "python_tags")
    for item in items:
        if not PYTHON_TAG_RE.match(item):
            raise ManifestValidationError(
                f"python_tags entry {item!r} must be a tag such as cp314 or py3"
            )
    return tuple(items)


def _endpoints(value: Any) -> tuple[str, ...]:
    items = _string_list(value, "endpoints")
    for item in items:
        match = ENDPOINT_RE.match(item)
        if not match or int(match.group("port")) > 65535:
            raise ManifestValidationError(
                f"endpoints entry {item!r} must be an origin written as scheme://host:port, "
                "such as https://openrouter.ai:443"
            )
    return tuple(sorted(items))


def _extends(value: Any) -> Extends | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ManifestValidationError(
            "extends must be an object with id and capability"
        )
    plugin_id = _text(value.get("id"), "extends.id")
    if not PLUGIN_ID_RE.match(plugin_id):
        raise ManifestValidationError("extends.id must be a plugin id")
    capability = _text(value.get("capability"), "extends.capability")
    if not CAPABILITY_RE.match(capability) or capability.startswith(
        HOST_CAPABILITY_PREFIX
    ):
        raise ManifestValidationError(
            "extends.capability must be a plugin capability such as ai_translator.backend.v1"
        )
    return Extends(plugin_id=plugin_id, capability=capability)


def _login_argv(value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or not 1 <= len(value) <= 64
        or not all(isinstance(arg, str) and arg and "\x00" not in arg for arg in value)
    ):
        raise ManifestValidationError(
            "login.argv must be a list of 1 to 64 non-empty strings without NUL bytes"
        )
    return list(value)


def _login_paths(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        raise ManifestValidationError(
            "login.paths must be a non-empty list of relative paths"
        )
    for path in value:
        if (
            not isinstance(path, str)
            or path.startswith("/")
            or "\\" in path
            or any(part in ("", "..") for part in path.split("/"))
        ):
            raise ManifestValidationError(
                f"login.paths entry {path!r} must be a relative POSIX path with no empty or '..' segment"
            )
    return list(value)


def _login(
    manifest: dict[str, Any], permissions: tuple[str, ...]
) -> dict[str, Any] | None:
    """The login a manifest declares, validated, or None when it declares none."""
    if "login" not in manifest:
        return None
    login = manifest["login"]
    if not isinstance(login, dict):
        raise ManifestValidationError(
            "login must be an object with argv, flow and paths"
        )
    unknown = sorted(str(key) for key in login if key not in LOGIN_KEYS)
    if unknown:
        raise ManifestValidationError(
            f"login names an unknown key: {', '.join(unknown)}"
        )
    if not LOGIN_KEYS <= set(login):
        raise ManifestValidationError("login must name argv, flow and paths")
    flow = login["flow"]
    if not isinstance(flow, str) or flow not in LOGIN_FLOWS:
        raise ManifestValidationError(
            "login.flow must be one of device_code or paste_code"
        )
    argv = _login_argv(login["argv"])
    paths = _login_paths(login["paths"])
    if "interactive_login" not in permissions:
        raise ManifestValidationError("login needs the interactive_login permission")
    return {"argv": argv, "flow": flow, "paths": paths}


def _field_list(
    fields: Any,
    where: str,
    *,
    host_keys: frozenset[str] = frozenset(),
    allow_constraints: bool = False,
) -> tuple[dict[str, Any], ...]:
    if not isinstance(fields, list):
        raise ManifestValidationError(f"{where} must be a list")
    seen = set()
    for index, item in enumerate(fields):
        if not isinstance(item, dict):
            raise ManifestValidationError(f"{where}[{index}] must be an object")
        key = item.get("key")
        if not isinstance(key, str) or not SETTING_KEY_RE.match(key):
            raise ManifestValidationError(f"{where}[{index}].key is invalid")
        if key in seen:
            raise ManifestValidationError(f"settings field {key} is declared twice")
        seen.add(key)
        if item.get("type") not in SETTING_TYPES:
            raise ManifestValidationError(
                f"settings field {key} has an unsupported type"
            )
        if item.get("secret") is True and item.get("type") not in SECRET_FLAG_TYPES:
            raise ManifestValidationError(
                f"settings field {key} is marked secret, which only a text or key list field can be"
            )
        if "help_url" in item and item["help_url"] is not None:
            _optional_http_url(item["help_url"], f"settings field {key} help_url")
        if key in host_keys and (
            item.get("type") == "secret"
            or item.get("secret") is True
            or item.get("destination") is True
        ):
            raise ManifestValidationError(
                f"settings field {key} is kept by the host as a plain value and cannot be a secret or an address"
            )
    declared = {item["key"]: item for item in fields}
    for item in fields:
        if "forbidden_if" not in item:
            continue
        name = f"{where}.{item['key']}.forbidden_if"
        if not allow_constraints:
            raise ManifestValidationError(
                f"{name} is only supported on translator connection fields"
            )
        condition = item["forbidden_if"]
        if (
            item["type"] != "list"
            or item.get("secret") is True
            or not isinstance(condition, dict)
            or set(condition) != {"key", "equals"}
            or not isinstance(condition["key"], str)
            or not isinstance(condition["equals"], str)
            or not condition["equals"].strip()
        ):
            raise ManifestValidationError(
                f"{name} needs a public list, key and nonempty equals"
            )
        required = item.get("required")
        if (required is not None and required is not False) or item.get(
            "default"
        ) not in (None, []):
            raise ManifestValidationError(
                f"{name} needs an optional clearable list with no default entries"
            )
        minima = (item.get("min"), item.get("min_items"), item.get("minItems"))
        max_items = item.get("max_items")
        if any(
            value is not None and (type(value) not in (int, float) or value != 0)
            for value in minima
        ) or (max_items is not None and (type(max_items) is not int or max_items < 0)):
            raise ManifestValidationError(
                f"{name} needs a clearable list with limits that allow zero entries"
            )
        if (
            "const" in item
            or "enum" in item
            or item.get("items") not in (None, [])
            or item.get("choices") not in (None, [])
        ):
            raise ManifestValidationError(
                f"{name} needs a clearable list without fixed values"
            )
        controller = declared.get(condition["key"], {})
        choices = controller.get("choices")
        if controller.get("type") != "choice" or not isinstance(choices, list):
            raise ManifestValidationError(f"{name} must name a declared choice field")
        values = set()
        for choice in choices:
            if isinstance(choice, dict):
                title, sets = choice.get("label"), choice.get("sets")
                if (title is not None and not isinstance(title, str)) or (
                    sets is not None and not isinstance(sets, dict)
                ):
                    raise ManifestValidationError(
                        f"{name} controller has an invalid choice"
                    )
                choice = choice.get("value")
            if not isinstance(choice, str) or not choice.strip() or choice in values:
                raise ManifestValidationError(
                    f"{name} controller needs distinct nonempty choice values"
                )
            values.add(choice)
        if condition["equals"] not in values:
            raise ManifestValidationError(f"{name} must name a declared choice value")
    return tuple(dict(item) for item in fields)


def _settings(
    manifest: dict[str, Any],
) -> tuple[
    int | None,
    tuple[dict[str, Any], ...],
    tuple[tuple[str, tuple[str, ...]], ...],
    tuple[tuple[str, tuple[dict[str, Any], ...]], ...],
]:
    """settings_version, the plugin's fields, and, per back-end type, its origins and fields."""
    settings = manifest.get("settings")
    settings_version = manifest.get("settings_version")
    if settings is None:
        if settings_version is not None:
            if manifest.get("settings_page") is None:
                raise ManifestValidationError(
                    "settings_version is set but there are no settings"
                )
            if (
                isinstance(settings_version, bool)
                or not isinstance(settings_version, int)
                or settings_version < 1
            ):
                raise ManifestValidationError(
                    "settings_version must be a positive integer"
                )
            return settings_version, (), (), ()
        return None, (), (), ()
    if not isinstance(settings, dict):
        raise ManifestValidationError("settings must be an object")
    if (
        isinstance(settings_version, bool)
        or not isinstance(settings_version, int)
        or settings_version < 1
    ):
        raise ManifestValidationError(
            "settings_version must be a positive integer when settings are declared"
        )
    fields = _field_list(settings.get("fields"), "settings.fields")
    backend_endpoints = []
    backend_fields = []
    types = settings.get("backend_types")
    if types is not None:
        if not isinstance(types, dict):
            raise ManifestValidationError("settings.backend_types must be an object")
        for type_id in sorted(types):
            definition = types[type_id]
            if (
                not isinstance(type_id, str)
                or not SETTING_KEY_RE.match(type_id)
                or not isinstance(definition, dict)
            ):
                raise ManifestValidationError(
                    f"settings.backend_types.{type_id} must be an object under a type id"
                )
            backend_endpoints.append((type_id, _endpoints(definition.get("endpoints"))))
            backend_fields.append(
                (
                    type_id,
                    _field_list(
                        definition.get("fields") or [],
                        f"settings.backend_types.{type_id}.fields",
                        host_keys=BACKEND_HOST_FIELD_KEYS,
                        allow_constraints=manifest.get("kind") == "translator",
                    ),
                )
            )
    return settings_version, fields, tuple(backend_endpoints), tuple(backend_fields)


def _settings_page(manifest: dict[str, Any], plugin_id: str, kind_api: str) -> Any:
    """The validated ``settings_page``, or None when the manifest declares none."""
    if manifest.get("settings_page") is None:
        return None
    from .settings_schema import parse_settings_page

    return parse_settings_page(
        manifest["settings_page"], plugin_id=plugin_id, kind_api=kind_api
    )


def _ui_html_entry(raw_value: Any, field: str, raw_files: Any) -> str:
    if (
        not isinstance(raw_value, str)
        or not raw_value.strip()
        or raw_value != raw_value.strip()
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_value)
    ):
        raise ManifestValidationError(f"unsafe {field} path: {raw_value!r}")
    entry = raw_value
    if (
        entry.startswith("/")
        or "\\" in entry
        or any(ch in entry for ch in ("#", "?", "%"))
        or any(part in ("", ".", "..") for part in entry.split("/"))
    ):
        raise ManifestValidationError(f"unsafe {field} path: {entry}")
    parsed = PurePosixPath(entry)
    if any(part in ("", ".", "..") for part in parsed.parts):
        raise ManifestValidationError(f"unsafe {field} path: {entry}")
    if len(parsed.parts) < 2 or parsed.parts[0] != "ui":
        raise ManifestValidationError(f"{field} must be a relative path under ui/")
    filename = parsed.name
    if (
        not filename.endswith(".html")
        or len(filename) <= 5
        or set(filename[:-5]) == {"."}
    ):
        raise ManifestValidationError(f"{field} must end with .html")
    entry_posix = parsed.as_posix()
    if raw_files is not None:
        if not isinstance(raw_files, dict) or entry_posix not in raw_files:
            raise ManifestValidationError(
                f"{field} must be declared in files with a SHA-256 digest: {entry_posix}"
            )
        digest = raw_files.get(entry_posix)
        if not isinstance(digest, str) or not ARCHIVE_SHA256_RE.fullmatch(
            digest.lower()
        ):
            raise ManifestValidationError(
                f"files.{entry_posix} must be a SHA256 hex digest"
            )
    return entry_posix


def _ui_slot_common(
    item: Any,
    where: str,
    allowed_keys: frozenset[str],
    seen_ids: set[str],
    default_entry: str | None,
    raw_files: Any,
) -> tuple[str, str, str]:
    if not isinstance(item, dict):
        raise ManifestValidationError(f"{where} must be an object")
    unknown = sorted(str(key) for key in item if key not in allowed_keys)
    if unknown:
        raise ManifestValidationError(
            f"{where} contains unsupported keys: {', '.join(unknown)}"
        )
    slot_id = item.get("id")
    if not isinstance(slot_id, str) or not UI_SLOT_ID_RE.fullmatch(slot_id):
        raise ManifestValidationError(f"{where}.id must be a lowercase slot identifier")
    if slot_id in UI_RESERVED_SLOT_IDS:
        raise ManifestValidationError(f"{where}.id uses a reserved name: {slot_id}")
    if slot_id in seen_ids:
        raise ManifestValidationError(f"{where}.id duplicates an earlier id: {slot_id}")
    seen_ids.add(slot_id)
    raw_label = item.get("label")
    if (
        not isinstance(raw_label, str)
        or not raw_label.strip()
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_label)
    ):
        raise ManifestValidationError(f"{where}.label must be a non-empty string")
    if len(raw_label) > UI_SLOT_LABEL_MAX:
        raise ManifestValidationError(
            f"{where}.label must be at most {UI_SLOT_LABEL_MAX} characters"
        )
    label = raw_label.strip()
    if "entry" in item:
        resolved_entry = _ui_html_entry(item["entry"], f"{where}.entry", raw_files)
    elif default_entry is not None:
        resolved_entry = default_entry
    else:
        raise ManifestValidationError(f"{where}.entry or ui.entry is required")
    return slot_id, label, resolved_entry


def _ui(manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Validate optional ``ui`` block for sandboxed plugin-bundled UIs."""
    if "ui" not in manifest:
        return None
    raw = manifest["ui"]
    if not isinstance(raw, dict):
        raise ManifestValidationError("ui must be an object")
    unknown = sorted(str(key) for key in raw if key not in UI_KEYS)
    if unknown:
        raise ManifestValidationError(
            f"ui contains unsupported keys: {', '.join(unknown)}"
        )
    raw_files = manifest.get("files")
    result: dict[str, Any] = {}
    entry_posix: str | None = None
    if "entry" in raw:
        entry_posix = _ui_html_entry(raw["entry"], "ui.entry", raw_files)
        result["entry"] = entry_posix
    if "media_panel" in raw:
        panel = raw["media_panel"]
        if not isinstance(panel, dict):
            raise ManifestValidationError("ui.media_panel must be an object")
        unknown_p = sorted(str(key) for key in panel if key not in UI_MEDIA_PANEL_KEYS)
        if unknown_p:
            raise ManifestValidationError(
                f"ui.media_panel contains unsupported keys: {', '.join(unknown_p)}"
            )
        if entry_posix is None:
            raise ManifestValidationError(
                "ui.entry is required when ui.media_panel is declared"
            )
        raw_mp_label = panel.get("label")
        if (
            not isinstance(raw_mp_label, str)
            or not raw_mp_label.strip()
            or len(raw_mp_label) > 80
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_mp_label)
        ):
            raise ManifestValidationError(
                "ui.media_panel.label must be 1 to 80 characters without control characters"
            )
        label = raw_mp_label.strip()
        if "icon" not in panel:
            icon = "puzzle"
        elif isinstance(panel["icon"], str) and UI_ICON_RE.fullmatch(panel["icon"]):
            icon = panel["icon"]
        else:
            raise ManifestValidationError(
                "ui.media_panel.icon must be a lowercase icon identifier"
            )
        media_types = _string_list(
            panel.get("media_types"), "ui.media_panel.media_types"
        )
        if not media_types:
            raise ManifestValidationError(
                "ui.media_panel.media_types must not be empty"
            )
        unknown_types = [mt for mt in media_types if mt not in MEDIA_PANEL_TYPES]
        if unknown_types:
            raise ManifestValidationError(
                f"ui.media_panel.media_types contains unsupported types: {', '.join(unknown_types)}"
            )
        result["media_panel"] = {
            "label": label,
            "icon": icon,
            "media_types": media_types,
        }
    if "settings_panel" in raw:
        settings_panel = raw["settings_panel"]
        if not isinstance(settings_panel, dict):
            raise ManifestValidationError("ui.settings_panel must be an object")
        unknown_sp = sorted(
            str(key) for key in settings_panel if key not in UI_SETTINGS_PANEL_KEYS
        )
        if unknown_sp:
            raise ManifestValidationError(
                f"ui.settings_panel contains unsupported keys: {', '.join(unknown_sp)}"
            )
        if "entry" in settings_panel:
            sp_entry = _ui_html_entry(
                settings_panel["entry"], "ui.settings_panel.entry", raw_files
            )
        elif entry_posix is not None:
            sp_entry = entry_posix
        else:
            raise ManifestValidationError(
                "ui.settings_panel.entry or ui.entry is required"
            )
        if "label" in settings_panel:
            raw_sp_label = settings_panel["label"]
            if (
                not isinstance(raw_sp_label, str)
                or not raw_sp_label.strip()
                or len(raw_sp_label) > 80
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_sp_label)
            ):
                raise ManifestValidationError(
                    "ui.settings_panel.label must be 1 to 80 characters without control characters"
                )
            sp_label: str | None = raw_sp_label.strip()
        else:
            sp_label = None
        full_bleed = settings_panel.get("full_bleed", False)
        if not isinstance(full_bleed, bool):
            raise ManifestValidationError(
                "ui.settings_panel.full_bleed must be a boolean"
            )
        sp_out: dict[str, Any] = {"entry": sp_entry, "full_bleed": full_bleed}
        if sp_label is not None:
            sp_out["label"] = sp_label
        result["settings_panel"] = sp_out
    if "pages" in raw:
        raw_pages = raw["pages"]
        if not isinstance(raw_pages, list) or not 1 <= len(raw_pages) <= UI_MAX_PAGES:
            raise ManifestValidationError(
                f"ui.pages must be a list of 1 to {UI_MAX_PAGES} items"
            )
        seen_page_ids: set[str] = set()
        pages_out: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_pages):
            where = f"ui.pages[{idx}]"
            slot_id, label, page_entry = _ui_slot_common(
                item, where, UI_PAGE_KEYS, seen_page_ids, entry_posix, raw_files
            )
            if "icon" not in item:
                page_icon = "puzzle"
            elif isinstance(item["icon"], str) and item["icon"] in UI_ICON_ALLOWLIST:
                page_icon = item["icon"]
            else:
                allowed = ", ".join(sorted(UI_ICON_ALLOWLIST))
                raise ManifestValidationError(f"{where}.icon must be one of: {allowed}")
            page_full_bleed = item.get("full_bleed", False)
            if not isinstance(page_full_bleed, bool):
                raise ManifestValidationError(f"{where}.full_bleed must be a boolean")
            pages_out.append(
                {
                    "id": slot_id,
                    "label": label,
                    "entry": page_entry,
                    "icon": page_icon,
                    "full_bleed": page_full_bleed,
                }
            )
        result["pages"] = pages_out
    if "widgets" in raw:
        raw_widgets = raw["widgets"]
        if (
            not isinstance(raw_widgets, list)
            or not 1 <= len(raw_widgets) <= UI_MAX_WIDGETS
        ):
            raise ManifestValidationError(
                f"ui.widgets must be a list of 1 to {UI_MAX_WIDGETS} items"
            )
        seen_widget_ids: set[str] = set()
        widgets_out: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_widgets):
            where = f"ui.widgets[{idx}]"
            slot_id, label, widget_entry = _ui_slot_common(
                item, where, UI_WIDGET_KEYS, seen_widget_ids, entry_posix, raw_files
            )
            if "size" not in item:
                size = "half"
            elif isinstance(item["size"], str) and item["size"] in UI_WIDGET_SIZES:
                size = item["size"]
            else:
                allowed = ", ".join(sorted(UI_WIDGET_SIZES))
                raise ManifestValidationError(f"{where}.size must be one of: {allowed}")
            height_raw = item.get("height", UI_WIDGET_HEIGHT_DEFAULT)
            if (
                not isinstance(height_raw, int)
                or isinstance(height_raw, bool)
                or not UI_WIDGET_HEIGHT_MIN <= height_raw <= UI_WIDGET_HEIGHT_MAX
            ):
                raise ManifestValidationError(
                    f"{where}.height must be an integer between "
                    f"{UI_WIDGET_HEIGHT_MIN} and {UI_WIDGET_HEIGHT_MAX}"
                )
            widgets_out.append(
                {
                    "id": slot_id,
                    "label": label,
                    "entry": widget_entry,
                    "size": size,
                    "height": height_raw,
                }
            )
        result["widgets"] = widgets_out
    if not result:
        raise ManifestValidationError(
            "ui must declare entry or at least one UI panel, page, or widget"
        )
    return result


def parse_plugin_manifest(manifest: Any) -> PluginManifest:
    """Validate the shared envelope of a schema 1 or 2 manifest."""
    from .kinds import SUBTITLE_PROVIDER
    from .kinds.subtitle_provider import (
        LEGACY_PROVIDER_HUB_API,
        SUBTITLE_PROVIDER_KIND_API,
    )

    if not isinstance(manifest, dict):
        raise ManifestValidationError("manifest must be an object")
    schema_version = manifest.get("schema_version")
    if schema_version == 1:
        api_version = manifest.get("api_version")
        if api_version != LEGACY_PROVIDER_HUB_API:
            raise ManifestValidationError(
                f"unsupported Provider Hub API version: {api_version}"
            )
        plugin_id = _text(manifest.get("provider_id"), "provider_id")
        if not PLUGIN_ID_RE.match(plugin_id):
            raise ManifestValidationError(
                "provider_id must use lowercase provider id syntax"
            )
        return PluginManifest(
            raw=dict(manifest),
            schema_version=1,
            plugin_id=plugin_id,
            kind=SUBTITLE_PROVIDER,
            kind_api=SUBTITLE_PROVIDER_KIND_API,
            name=_text(manifest.get("name"), "name"),
            version=_text(manifest.get("version"), "version"),
            min_host_version=None,
            platforms=(ANY_PLATFORM,),
            artifact=PYTHON_BUNDLE,
            process=STDIO_WORKER,
            permissions=(),
            requires=(),
            provides=(),
            extends=None,
            settings_version=None,
            settings_fields=(),
        )
    if schema_version != 2:
        raise ManifestValidationError("schema_version must be 1 or 2")

    plugin_id = _text(manifest.get("id"), "id")
    if not PLUGIN_ID_RE.match(plugin_id):
        raise ManifestValidationError("id must use lowercase plugin id syntax")
    legacy_id = manifest.get("provider_id")
    if legacy_id is not None and legacy_id != plugin_id:
        raise ManifestValidationError("provider_id, when present, must equal id")
    kind = _text(manifest.get("kind"), "kind")
    if not KIND_RE.match(kind):
        raise ManifestValidationError("kind must use lowercase kind syntax")
    kind_api = _text(manifest.get("kind_api"), "kind_api")
    if not KIND_API_RE.match(kind_api):
        raise ManifestValidationError("kind_api must look like bazarr.<kind>.v<major>")
    schema_uri = manifest.get("$schema")
    if schema_uri is not None:
        if not isinstance(schema_uri, str) or not schema_uri.strip():
            raise ManifestValidationError("$schema must be a non-empty string")
        if len(schema_uri) > 2048 or any(ord(ch) < 32 for ch in schema_uri):
            raise ManifestValidationError("$schema must be a clean string")
    min_host_version = manifest.get("min_host_version")
    if min_host_version is not None:
        min_host_version = _validate_version_text(min_host_version, "min_host_version")
    min_sdk_version = manifest.get("min_sdk_version")
    if min_sdk_version is not None:
        min_sdk_version = _validate_version_text(min_sdk_version, "min_sdk_version")
    artifact, process = _runtime(manifest.get("runtime"))
    settings_version, settings_fields, backend_endpoints, backend_fields = _settings(
        manifest
    )
    provides = _capabilities(manifest.get("provides"), "provides")
    if any(item.startswith(HOST_CAPABILITY_PREFIX) for item in provides):
        raise ManifestValidationError("a plugin cannot provide a host capability")
    extends = _extends(manifest.get("extends"))
    if extends is not None and extends.plugin_id == plugin_id:
        raise ManifestValidationError("a plugin cannot extend itself")
    permissions = _permissions(manifest.get("permissions"))
    platforms = _platforms(manifest.get("platforms"))
    _check_runtime_needs(artifact, process, platforms, permissions)
    oci_image, oci_index_digest = _oci_pin(manifest.get("runtime"), artifact)
    archives, memory_request = _archive_pins(
        manifest.get("runtime"), artifact, process, platforms
    )
    login = _login(manifest, permissions)
    service_spec = _service_spec(manifest, kind, artifact, process)
    if (
        service_spec is not None
        and service_spec.uses_vpn_tunnel
        and "vpn_tunnel" not in permissions
    ):
        raise ManifestValidationError(
            "service_spec.network_profile 'vpn_tunnel' requires the 'vpn_tunnel' permission"
        )
    return PluginManifest(
        raw=dict(manifest),
        schema_version=2,
        plugin_id=plugin_id,
        kind=kind,
        kind_api=kind_api,
        name=_text(manifest.get("name"), "name"),
        version=_text(manifest.get("version"), "version"),
        min_host_version=min_host_version,
        platforms=platforms,
        artifact=artifact,
        process=process,
        permissions=permissions,
        requires=_capabilities(manifest.get("requires"), "requires"),
        provides=provides,
        extends=extends,
        settings_version=settings_version,
        settings_fields=settings_fields,
        endpoints=_endpoints(manifest.get("endpoints")),
        python_tags=_python_tags(manifest.get("python_tags")),
        backend_endpoints=backend_endpoints,
        backend_fields=backend_fields,
        login=login,
        oci_image=oci_image,
        oci_index_digest=oci_index_digest,
        archives=archives,
        memory_request=memory_request,
        service_spec=service_spec,
        settings_page=_settings_page(manifest, plugin_id, kind_api),
        ui=_ui(manifest),
        schema_uri=schema_uri,
        min_sdk_version=min_sdk_version,
        author=_optional_author(manifest.get("author")),
        docs_url=_optional_http_url(manifest.get("docs_url"), "docs_url"),
        repository=_optional_http_url(manifest.get("repository"), "repository"),
        homepage=_optional_http_url(manifest.get("homepage"), "homepage"),
    )


def _service_spec(
    manifest: dict[str, Any], kind: str, artifact: str, process: str
) -> ServiceSpec | None:
    """The validated ``service_spec``, allowed only on an ``(oci, daemon)`` service plugin."""
    from .kinds import SERVICE

    raw = manifest.get("service_spec")
    if raw is None:
        return None
    if kind != SERVICE or artifact != OCI or process != "daemon":
        raise ManifestValidationError(
            "service_spec is only allowed on a service plugin with an (oci, daemon) runtime"
        )
    return parse_service_spec(raw)
