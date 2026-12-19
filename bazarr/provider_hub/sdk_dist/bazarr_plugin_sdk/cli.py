"""Standalone zero-dependency developer CLI for Bazarr+ plugins.

Entry point: ``bazarr-plugin`` (``bazarr_plugin_sdk.cli:main``).
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import html
import http.client
import http.cookiejar
import io
import ipaddress
import json
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Iterable, Sequence
from email.message import Message
from pathlib import Path
from typing import IO, Any

from .manifest_schema import (
    EXTENSION,
    KNOWN_KIND_APIS,
    LOCAL_COMMIT_PLACEHOLDER,
    PLUGIN_MANIFEST_FILE,
    PLUGIN_SCHEMA_URL,
    POST_PROCESSOR,
    SCHEMA_VERSION_PLUGIN,
    SUBTITLE_PROVIDER,
    TRANSCRIBER,
    TRANSLATOR,
    WHEELS_DIR,
    WORKFLOW,
    ManifestValidationError,
    PLUGIN_ID_RE,
    bundle_sha256_bytes,
    discover_bundle_files,
    dump_manifest,
    file_sha256,
    find_manifest_path,
    generate_plugin_json_schema,
    load_plugin_json_schema,
    parse_schema_version,
    read_manifest,
    refresh_manifest_hashes,
    validate_baked_wheels,
    validate_manifest,
    validate_manifest_dir,
)

SCAFFOLD_KINDS: tuple[str, ...] = (
    EXTENSION,
    POST_PROCESSOR,
    WORKFLOW,
    TRANSLATOR,
    TRANSCRIBER,
    SUBTITLE_PROVIDER,
)
DEFAULT_MIN_HOST_VERSION = "2.8.3"
DEFAULT_MIN_SDK_VERSION = "0.3.0"
DEFAULT_VERSION = "0.1.0"
DETERMINISTIC_ZIP_DATE = (2020, 1, 1, 0, 0, 0)
TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled", "canceled", "error"})
SUCCESS_JOB_STATUSES = frozenset({"completed"})
HTTP_TIMEOUT_SECONDS = 60.0
API_KEY_HEADER = "X-API-KEY"
CONSENT_PATH = "/api/plugins/installations/local/consent"
INSTALL_PATH = "/api/plugins/installations/local"
JOBS_PATH = "/api/system/jobs"
SETTINGS_PATH = "/api/system/settings"
ACCOUNT_PATH = "/api/system/account"
ACCOUNT_CONFIRM_PATH = "/api/system/account/confirm"
_SECURE_COOKIE_ATTR_RE = re.compile(r";\s*secure(?:\s*;|\s*$)", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"((?:[a-zA-Z][a-zA-Z0-9+.-]*:|(?<![a-zA-Z0-9+.-:/]))//)([^\s/?#<>]+)@")
_URL_SECRET_PARAM_RE = re.compile(
    r"([?&](?:apikey|api_key|password|passwd|token|secret)=)([^&\s#<>]+)",
    re.IGNORECASE,
)
_CONFIRM_PASSWORD_GUIDANCE = (
    "HTTP 403 (confirm_password): this Bazarr+ instance has form or basic login enabled. "
    "Installing local plugins requires password confirmation rather than an API key alone. "
    "Provide a password via --password-file, --password-stdin (with --yes), BAZARR_PASSWORD, "
    "or an interactive TTY, upload the packed .zip in Plugin Hub, or target an instance without login enabled."
)


class CliError(Exception):
    """User-facing CLI error printed cleanly to stderr without a traceback."""

    def __init__(self, message: str, *, fatal: bool = False, status_code: int | None = None) -> None:
        super().__init__(message)
        self.fatal = fatal
        self.status_code = status_code


class _ConfirmPasswordRequired(CliError):
    """Internal signal raised when the host returns HTTP 403 confirm_password."""

    def __init__(self, message: str, *, auth_type: str | None = None) -> None:
        super().__init__(message, fatal=True, status_code=403)
        self.auth_type = auth_type


def _safe_quote_variants(value: str) -> list[str]:
    if not value:
        return []
    out = [value]
    try:
        out.append(urllib.parse.quote_plus(value))
        out.append(urllib.parse.quote(value, safe=""))
    except UnicodeEncodeError:
        pass
    return out


def _sanitize_secrets(text: str, secrets: Iterable[str | None]) -> str:
    tokens = sorted({item for item in secrets if item}, key=len, reverse=True)
    cleaned = text
    for token in tokens:
        cleaned = cleaned.replace(token, "[REDACTED]")
    cleaned = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", cleaned)
    cleaned = _URL_SECRET_PARAM_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


def _sanitize_secret(text: str, secret: str | None) -> str:
    return _sanitize_secrets(text, (secret,))


def _derive_plugin_id(directory: Path) -> str:
    raw = directory.name.strip().lower()
    cleaned = re.sub(r"[^a-z0-9_]+", "_", raw).strip("_")
    if not cleaned:
        cleaned = "my_plugin"
    if not cleaned[0].isalpha():
        cleaned = f"p_{cleaned}"
    if len(cleaned) == 1:
        cleaned = f"{cleaned}_plugin"
    return cleaned[:64]


def _derive_class_name(plugin_id: str, kind: str) -> str:
    parts = [part.capitalize() for part in plugin_id.split("_") if part]
    base = "".join(parts) or "Sample"
    suffix = "Provider" if kind == SUBTITLE_PROVIDER else "Plugin"
    if base.endswith(suffix):
        return base
    return f"{base}{suffix}"


def _derive_display_name(plugin_id: str) -> str:
    parts = [part.capitalize() for part in plugin_id.split("_") if part]
    return " ".join(parts) or plugin_id


def _safe_output_path(raw: str | os.PathLike[str]) -> Path:
    """Resolve only the output parent directory, preserving the lexical filename.

    Refuses any existing symlink at the destination so atomic replacement cannot
    dereference and overwrite a symlink target.
    """
    candidate = Path(os.path.expanduser(os.fspath(raw)))
    if not candidate.name or candidate.name in (".", ".."):
        raise CliError(f"invalid output file path: {raw}")
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    parent_resolved = candidate.parent.resolve()
    if parent_resolved.exists() and not parent_resolved.is_dir():
        raise CliError(f"output parent is not a directory: {candidate.parent}")
    dest = parent_resolved / candidate.name
    if os.path.lexists(dest) and os.path.islink(dest):
        raise CliError(f"refusing to overwrite symlink output path: {dest}")
    if dest.exists() and dest.is_dir():
        raise CliError(f"output path is a directory: {dest}")
    return dest


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    if os.path.lexists(path) and os.path.islink(path):
        raise CliError(f"refusing to overwrite symlink output path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if os.path.lexists(path) and os.path.islink(path):
            raise CliError(f"refusing to overwrite symlink output path: {path}")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _render_python_module(kind: str, plugin_id: str, class_name: str, with_ui: bool) -> str:
    if kind == EXTENSION:
        return f'''"""{class_name}: Bazarr+ extension plugin."""

from __future__ import annotations

from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.extension.v1 import ExtensionPlugin


class {class_name}(ExtensionPlugin):
    """Minimal extension plugin. Optional lifecycle hooks are inherited as no-ops."""

    def describe(self) -> dict[str, Any]:
        return {{"id": {plugin_id!r}, "name": {class_name!r}, "has_ui": {with_ui!r}}}

    def validate(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        return {{"valid": True, "errors": [], "contributions": self.contributions(config, ctx)}}

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        return {{
            "media_actions": [
                {{"id": "ping", "label": "Run {plugin_id}"}},
            ],
        }}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return {{"ok": True, "message": "Ready"}}

    async def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        return {{"ok": True, "action": request.get("action"), "target": request.get("target")}}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        if action == "ping":
            return {{
                "ok": True,
                "message": config.get("note") or "Pong",
                "target": target,
                "params": params or {{}},
            }}
        return {{"ok": False, "message": f"Unknown action: {{action}}"}}
'''
    if kind == POST_PROCESSOR:
        return f'''"""{class_name}: Bazarr+ post-processor plugin."""

from __future__ import annotations

from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.post_processor.v1 import PostProcessorPlugin


class {class_name}(PostProcessorPlugin):
    """Minimal subtitle post-processor plugin."""

    def describe(self) -> dict[str, Any]:
        return {{"formats": ["srt", "vtt"], "dry_run": True}}

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        return {{
            "subtitle_actions": [
                {{"id": "process", "label": "Process with {plugin_id}", "supports_preview": True}},
            ],
        }}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return {{"ok": True, "message": "Ready"}}

    async def process(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        content = str(request.get("content", "")).strip()
        if content:
            content += "\\n"
        return {{
            "content": content,
            "format": request.get("format", "srt"),
            "warnings": [],
        }}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        secrets: dict[str, Any],
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        if action == "ping":
            return {{"ok": True, "message": config.get("note") or "Pong", "target": target}}
        return {{"ok": False, "message": f"Unknown action: {{action}}"}}
'''
    if kind == WORKFLOW:
        return f'''"""{class_name}: Bazarr+ workflow plugin."""

from __future__ import annotations

from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.workflow.v1 import WorkflowPlugin


class {class_name}(WorkflowPlugin):
    """Minimal workflow plugin. Workflow methods never receive worker-side secrets."""

    def describe(self) -> dict[str, Any]:
        return {{"id": {plugin_id!r}, "version": 1}}

    def contributions(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        return {{
            "media_actions": [
                {{"id": "run", "label": "Run {plugin_id}"}},
            ],
        }}

    async def test(self, config: dict[str, Any], ctx: PluginContext | None = None) -> dict[str, Any]:
        return {{"ok": True, "message": "Ready"}}

    async def run(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        ctx.raise_if_cancelled()
        ctx.progress(1, 1, "completed")
        return {{"ok": True, "target": request.get("target")}}

    async def run_action(
        self,
        action: str,
        config: dict[str, Any],
        target: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        if action == "ping":
            return {{"ok": True, "message": config.get("note") or "Pong", "target": target}}
        return {{"ok": False, "message": f"Unknown action: {{action}}"}}
'''
    if kind == TRANSLATOR:
        return f'''"""{class_name}: Bazarr+ translator plugin."""

from __future__ import annotations

from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.translator.v1 import TranslatorPlugin


class {class_name}(TranslatorPlugin):
    """Minimal translator plugin."""

    def describe(self) -> dict[str, Any]:
        return {{"backend_types": [{plugin_id!r}], "languages": ["en"]}}

    def validate(self, config: dict[str, Any]) -> dict[str, Any]:
        return dict(config)

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return {{"ok": True, "message": "Ready"}}

    async def translate(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        ctx.raise_if_cancelled()
        lines = list(request.get("lines") or [])
        ctx.progress(len(lines), max(len(lines), 1), "done")
        return {{"lines": lines}}
'''
    if kind == TRANSCRIBER:
        return f'''"""{class_name}: Bazarr+ transcriber plugin."""

from __future__ import annotations

from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.transcriber.v1 import TranscriberPlugin


class {class_name}(TranscriberPlugin):
    """Minimal transcriber plugin."""

    def describe(self) -> dict[str, Any]:
        return {{"languages": ["en"], "modes": ["local"]}}

    def validate(self, config: dict[str, Any]) -> dict[str, Any]:
        return dict(config)

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return {{"ok": True, "message": "Ready"}}

    async def detect_language(
        self,
        request: dict[str, Any],
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return {{"language": "en", "confidence": 1.0}}

    async def transcribe(self, request: dict[str, Any], ctx: PluginContext) -> dict[str, Any]:
        ctx.raise_if_cancelled()
        ctx.progress(1, 1, "done")
        return {{"content": "", "language": "en"}}
'''
    # subtitle_provider (schema-2)
    return f'''"""{class_name}: Bazarr+ schema-2 subtitle provider plugin."""

from __future__ import annotations

from typing import Any

from bazarr_plugin_sdk import PluginContext
from bazarr_plugin_sdk.subtitle_provider.v1 import SubtitleProviderPlugin


class {class_name}(SubtitleProviderPlugin):
    """Minimal schema-2 subtitle provider plugin."""

    def describe(self) -> dict[str, Any]:
        return {{"id": {plugin_id!r}, "supported_media": ["movie", "episode"], "languages": ["eng"]}}

    async def test(
        self,
        config: dict[str, Any],
        secrets: dict[str, Any] | None = None,
        ctx: PluginContext | None = None,
    ) -> dict[str, Any]:
        return {{"ok": True, "message": "Ready"}}

    async def search(
        self,
        video: dict[str, Any],
        languages: list[dict[str, Any]],
        config: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        secrets: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Search for subtitles. Each entry in languages uses SubtitleLanguage keys
        (alpha3, alpha2, country_alpha2, script, basename, ietf, hi, forced)."""
        return []

    async def download(
        self,
        subtitle: dict[str, Any],
        config: dict[str, Any],
        ctx: PluginContext | None = None,
        *,
        secrets: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {{"empty": True}}
'''


def _render_test_module(kind: str, plugin_id: str, class_name: str) -> str:
    if kind == WORKFLOW:
        test_call = '        resp = host.request("test", {"config": {}})'
    else:
        test_call = '        resp = host.request("test", {"config": {}}, secrets={})'
    return f'''"""Smoke tests for {class_name} using LoopbackHost."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bazarr_plugin_sdk.testing import LoopbackHost

from {plugin_id} import {class_name}


def test_describe_and_test() -> None:
    with LoopbackHost({class_name}) as host:
        desc = host.request("describe")
        assert desc.ok, desc.error
        assert isinstance(desc.value, dict)
{test_call}
        assert resp.ok, resp.error
        assert resp.value.get("ok") is True
'''


def _render_ui_html(display_name: str) -> str:
    safe_name = html.escape(display_name, quote=True)
    return f"""<!DOCTYPE html>
<html lang="en" data-color-scheme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_name}</title>
  <link rel="stylesheet" href="styles.css">
  <script src="../../_sdk/ui-bridge.v1.js" defer></script>
  <script src="app.js" defer></script>
</head>
<body>
  <main class="shell" aria-live="polite">
    <section class="panel">
      <header class="panel-header">
        <h1 id="panel-title" class="panel-title">{safe_name}</h1>
        <p id="panel-subtitle" class="panel-subtitle">Connecting to Bazarr+...</p>
      </header>

      <div id="settings-view" class="view hidden">
        <div class="field">
          <label for="input-note" class="field-label">Note</label>
          <input id="input-note" type="text" class="input" placeholder="Optional status note">
        </div>
        <div class="actions">
          <button id="btn-save" type="button" class="btn btn-primary">Save</button>
          <button id="btn-test" type="button" class="btn">Test</button>
          <button id="btn-ping" type="button" class="btn">Run ping</button>
        </div>
      </div>

      <div id="media-view" class="view hidden">
        <dl class="meta">
          <div class="meta-row">
            <dt>Media type</dt>
            <dd id="target-type">unknown</dd>
          </div>
          <div class="meta-row">
            <dt>Item ID</dt>
            <dd id="target-id">unknown</dd>
          </div>
        </dl>
        <div class="actions">
          <button id="btn-media-ping" type="button" class="btn btn-primary">Run ping</button>
        </div>
      </div>

      <p id="status-line" class="status" role="status"></p>
    </section>
  </main>
</body>
</html>
"""


def _render_ui_css() -> str:
    return """:root {
  color-scheme: dark;
  --surface-base: var(--bz-surface-base, var(--bg, #121125));
  --surface-raised: var(--bz-surface-raised, var(--surface, #1a1a2e));
  --surface-card: var(--bz-surface-card, var(--card, #22223a));
  --text-primary: var(--bz-text-primary, var(--text, #e8e8f0));
  --text-secondary: var(--bz-text-secondary, var(--muted, #b8b8cc));
  --border-card: var(--bz-border-card, var(--border, rgba(255, 255, 255, 0.1)));
  --action-bg: var(--bz-action-bg, var(--accent, #e68a00));
  --action-hover: var(--bz-action-hover, var(--accent-hover, #ffca28));
  --action-fg: var(--bz-action-fg, var(--accent-fg, #121125));
  --radius-md: 10px;
  --radius-sm: 8px;
}

:root[data-color-scheme="light"] {
  color-scheme: light;
  --surface-base: var(--bz-surface-base, var(--bg, #f8f9fa));
  --surface-raised: var(--bz-surface-raised, var(--surface, #f1f3f5));
  --surface-card: var(--bz-surface-card, var(--card, #ffffff));
  --text-primary: var(--bz-text-primary, var(--text, #12121f));
  --text-secondary: var(--bz-text-secondary, var(--muted, #343a40));
  --border-card: var(--bz-border-card, var(--border, rgba(0, 0, 0, 0.12)));
  --action-bg: var(--bz-action-bg, var(--accent, #995c00));
  --action-hover: var(--bz-action-hover, var(--accent-hover, #7a4900));
  --action-fg: var(--bz-action-fg, var(--accent-fg, #ffffff));
}

* {
  box-sizing: border-box;
}

html,
body {
  margin: 0;
  padding: 0;
  background: transparent;
  color: var(--text-primary);
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  font-size: 14px;
  line-height: 1.5;
}

.shell {
  padding: 16px;
}

.panel {
  max-width: 680px;
  background: var(--surface-card);
  border: 1px solid var(--border-card);
  border-radius: var(--radius-md);
  padding: 20px;
}

.panel-header {
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-card);
}

.panel-title {
  margin: 0;
  font-size: 18px;
  font-weight: 600;
}

.panel-subtitle {
  margin: 4px 0 0;
  color: var(--text-secondary);
}

.view {
  margin-top: 16px;
}

.hidden {
  display: none;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field-label {
  font-weight: 500;
}

.input {
  width: 100%;
  min-height: 36px;
  padding: 8px 10px;
  border: 1px solid var(--border-card);
  border-radius: var(--radius-sm);
  background: var(--surface-base);
  color: var(--text-primary);
  font: inherit;
}

.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 14px;
}

.btn {
  min-height: 36px;
  padding: 0 14px;
  border: 1px solid var(--border-card);
  border-radius: var(--radius-sm);
  background: var(--surface-base);
  color: var(--text-primary);
  font: inherit;
  font-weight: 500;
  cursor: pointer;
}

.btn-primary {
  background: var(--action-bg);
  border-color: var(--action-bg);
  color: var(--action-fg);
}

.btn-primary:hover {
  background: var(--action-hover);
  border-color: var(--action-hover);
}

.meta {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 12px;
  margin: 0;
  padding: 12px;
  border-radius: var(--radius-sm);
  background: var(--surface-raised);
}

.meta-row dt {
  color: var(--text-secondary);
  font-size: 12px;
}

.meta-row dd {
  margin: 2px 0 0;
  font-weight: 500;
}

.status {
  margin: 14px 0 0;
  color: var(--text-secondary);
  min-height: 1.5em;
}
"""


def _render_ui_js(supports_actions: bool) -> str:
    return f""""use strict";

(function () {{
  const SUPPORTS_ACTIONS = {"true" if supports_actions else "false"};

  function byId(id) {{
    return document.getElementById(id);
  }}

  function setStatus(text) {{
    const el = byId("status-line");
    if (el) el.textContent = text;
  }}

  async function boot() {{
    if (!window.BazarrPluginUI) {{
      setStatus("UI bridge script is not available.");
      return;
    }}
    let bridge;
    try {{
      bridge = await window.BazarrPluginUI.connect();
    }} catch (err) {{
      setStatus(err && err.message ? err.message : "Could not connect to Bazarr+.");
      return;
    }}

    const title = byId("panel-title");
    const subtitle = byId("panel-subtitle");
    const applyTitle = (state) => {{
      const label = state && typeof state.name === "string" ? state.name.trim() : "";
      const fallback = state && typeof state.pluginId === "string" ? state.pluginId.trim() : "";
      if (title && (label || fallback)) title.textContent = label || fallback;
    }};
    applyTitle(bridge);

    if (bridge.panelKind === "media") {{
      if (subtitle) subtitle.textContent = "Media panel connected.";
      byId("media-view").classList.remove("hidden");
      const renderTarget = (target) => {{
        byId("target-type").textContent = target && target.media_type ? String(target.media_type) : "unknown";
        byId("target-id").textContent = target && target.id !== undefined ? String(target.id) : "unknown";
      }};
      renderTarget(bridge.target);
      bridge.onUpdate((next) => renderTarget(next.target));

      const btn = byId("btn-media-ping");
      if (!SUPPORTS_ACTIONS) {{
        btn.classList.add("hidden");
      }} else {{
        btn.addEventListener("click", async () => {{
          setStatus("Running ping...");
          try {{
            const result = await bridge.callPanelAction("ping", {{}});
            setStatus(result && result.message ? String(result.message) : "Action completed.");
          }} catch (err) {{
            setStatus(err && err.message ? err.message : "Action failed.");
          }}
        }});
      }}
      return;
    }}

    if (subtitle) subtitle.textContent = "Settings connected.";
    byId("settings-view").classList.remove("hidden");
    const noteInput = byId("input-note");
    noteInput.value = typeof bridge.config.note === "string" ? bridge.config.note : "";
    noteInput.addEventListener("input", () => bridge.setDirty(true));

    bridge.onUpdate((next) => {{
      if (next.config && typeof next.config.note === "string") {{
        noteInput.value = next.config.note;
      }}
    }});

    byId("btn-save").addEventListener("click", async () => {{
      setStatus("Saving...");
      try {{
        await bridge.save({{ note: noteInput.value }});
        bridge.setDirty(false);
        bridge.toast("Settings saved.", "success");
        setStatus("Saved.");
      }} catch (err) {{
        setStatus(err && err.message ? err.message : "Save failed.");
      }}
    }});

    byId("btn-test").addEventListener("click", async () => {{
      setStatus("Testing...");
      try {{
        const result = await bridge.test({{ note: noteInput.value }});
        const msg = result && result.message ? String(result.message) : "Test passed.";
        bridge.toast(msg, "info");
        setStatus(msg);
      }} catch (err) {{
        setStatus(err && err.message ? err.message : "Test failed.");
      }}
    }});

    const pingBtn = byId("btn-ping");
    if (!SUPPORTS_ACTIONS) {{
      pingBtn.classList.add("hidden");
    }} else {{
      pingBtn.addEventListener("click", async () => {{
        setStatus("Running ping...");
        try {{
          const result = await bridge.callAction("ping", {{}}, {{ note: noteInput.value }});
          setStatus(result && result.message ? String(result.message) : "Action completed.");
        }} catch (err) {{
          setStatus(err && err.message ? err.message : "Action failed.");
        }}
      }});
    }}
  }}

  if (document.readyState === "loading") {{
    document.addEventListener("DOMContentLoaded", boot, {{ once: true }});
  }} else {{
    void boot();
  }}
}})();
"""


def _build_scaffold_manifest(
    kind: str,
    plugin_id: str,
    display_name: str,
    class_name: str,
    *,
    with_ui: bool,
) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "$schema": PLUGIN_SCHEMA_URL,
        "schema_version": SCHEMA_VERSION_PLUGIN,
        "id": plugin_id,
        "kind": kind,
        "kind_api": KNOWN_KIND_APIS[kind],
        "name": display_name,
        "version": DEFAULT_VERSION,
        "description": f"{display_name} plugin for Bazarr+.",
        "min_host_version": DEFAULT_MIN_HOST_VERSION,
        "min_sdk_version": DEFAULT_MIN_SDK_VERSION,
        "platforms": ["any"],
        "python_tags": ["py3"],
        "runtime": {"artifact": "python", "process": "worker"},
        "entry_module": plugin_id,
        "entry_class": class_name,
        "permissions": [],
        "requires": [],
        "provides": [],
        "endpoints": [],
        "dependencies": {"requirements": []},
        "files": {},
        "bundle_sha256": LOCAL_COMMIT_PLACEHOLDER + "0" * 24,
    }
    if kind == SUBTITLE_PROVIDER:
        manifest["config_schema"] = {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }
        manifest["secret_fields"] = []
        manifest["supported_media"] = ["movie", "episode"]
        manifest["languages"] = ["eng"]
        if with_ui:
            manifest["ui"] = {
                "entry": "ui/index.html",
                "media_panel": {
                    "label": display_name,
                    "icon": "puzzle",
                    "media_types": ["movie", "series"],
                },
            }
        return manifest

    if with_ui:
        supports_actions = kind in (EXTENSION, POST_PROCESSOR, WORKFLOW)
        manifest["settings_version"] = 1
        manifest["settings"] = {
            "fields": [
                {
                    "key": "note",
                    "type": "text",
                    "label": "Note",
                    "description": "Optional note returned by the sample plugin.",
                    "default": "",
                }
            ]
        }
        actions: list[dict[str, Any]] = []
        if supports_actions:
            actions.append(
                {
                    "id": "ping",
                    "op": "run_action",
                    "label": "Run ping",
                    "network": False,
                    "heavy": False,
                    "params": {"action": "ping"},
                    "section": "general",
                }
            )
        manifest["settings_page"] = {
            "slug": plugin_id,
            "title": display_name,
            "description": f"Configure {display_name}.",
            "test_action": {"label": "Test", "op": "test"},
            "sections": [
                {
                    "id": "general",
                    "title": "General",
                    "fields": [
                        {
                            "key": "note",
                            "type": "text",
                            "label": "Note",
                            "description": "Optional note returned by the sample plugin.",
                            "default": "",
                        }
                    ],
                }
            ],
            "actions": actions,
        }
        manifest["ui"] = {
            "entry": "ui/index.html",
            "settings_panel": {
                "entry": "ui/index.html",
                "label": display_name,
                "full_bleed": False,
            },
            "media_panel": {
                "label": display_name,
                "icon": "puzzle",
                "media_types": ["movie", "series"],
            },
        }
    return manifest


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.directory).resolve()
    plugin_id = args.id or _derive_plugin_id(target)
    if not PLUGIN_ID_RE.match(plugin_id):
        raise CliError(
            f"invalid plugin id {plugin_id!r}: must start with a lowercase letter and use 2 to 64 lowercase letters, digits, or underscores"
        )
    display_name = args.name or _derive_display_name(plugin_id)
    kind = args.kind
    with_ui = bool(args.with_ui)
    class_name = _derive_class_name(plugin_id, kind)

    if target.exists() and not target.is_dir():
        raise CliError(f"target exists and is not a directory: {target}")
    if target.exists() and any(target.iterdir()) and not args.force:
        raise CliError(f"target directory is not empty: {target} (pass --force to overwrite)")

    target.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        target / f"{plugin_id}.py",
        _render_python_module(kind, plugin_id, class_name, with_ui),
    )
    _atomic_write_text(
        target / "tests" / f"test_{plugin_id}.py",
        _render_test_module(kind, plugin_id, class_name),
    )
    _atomic_write_text(
        target / ".gitignore",
        "__pycache__/\n*.py[cod]\n.pytest_cache/\n*.zip\n.venv/\ndist/\n",
    )
    if with_ui:
        supports_actions = kind in (EXTENSION, POST_PROCESSOR, WORKFLOW)
        _atomic_write_text(target / "ui" / "index.html", _render_ui_html(display_name))
        _atomic_write_text(target / "ui" / "styles.css", _render_ui_css())
        _atomic_write_text(target / "ui" / "app.js", _render_ui_js(supports_actions))

    manifest = _build_scaffold_manifest(kind, plugin_id, display_name, class_name, with_ui=with_ui)
    _atomic_write_text(target / PLUGIN_MANIFEST_FILE, dump_manifest(manifest))
    _, updated = refresh_manifest_hashes(target, write=True)
    print(f"initialized {kind} plugin {plugin_id} at {target}")
    print(f"bundle_sha256: {updated['bundle_sha256']}")
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    directory = Path(args.directory).resolve()
    try:
        validated = validate_manifest_dir(
            directory,
            ignore_hashes=bool(args.ignore_hashes),
            allow_local_source=not bool(args.strict_source),
        )
    except ManifestValidationError as exc:
        raise CliError(str(exc)) from exc

    if args.json:
        payload = {
            "ok": True,
            "id": validated.plugin_id,
            "version": validated.version,
            "schema_version": validated.schema_version,
            "kind": validated.kind,
            "kind_api": validated.kind_api,
            "files": len(validated.files or {}),
            "bundle_sha256": validated.bundle_sha256,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        suffix = " (hashes ignored)" if args.ignore_hashes else ""
        print(
            f"ok: {validated.plugin_id} {validated.version} "
            f"(schema {validated.schema_version}, {validated.kind}, "
            f"{len(validated.files or {})} files){suffix}"
        )
    return 0


def cmd_hash(args: argparse.Namespace) -> int:
    directory = Path(args.directory).resolve()
    try:
        manifest_path, updated = refresh_manifest_hashes(directory, write=bool(args.write))
    except ManifestValidationError as exc:
        raise CliError(str(exc)) from exc

    if args.json:
        print(
            json.dumps(
                {
                    "manifest": manifest_path.name,
                    "files": updated["files"],
                    "bundle_sha256": updated["bundle_sha256"],
                    "written": bool(args.write),
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        for rel, digest in sorted(updated["files"].items()):
            print(f"{digest}  {rel}")
        print(f"bundle_sha256  {updated['bundle_sha256']}")
        if args.write:
            print(f"updated {manifest_path}")
    return 0


def pack_plugin(
    directory: str | os.PathLike[str],
    output: str | os.PathLike[str] | None = None,
    *,
    update_hashes: bool = False,
    wheels_dir: str | os.PathLike[str] | None = None,
    snapshot_out: dict[str, tuple[int, int, str]] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Validate and pack a plugin or provider directory into a deterministic zip."""
    root = Path(directory).resolve()
    if update_hashes:
        refresh_manifest_hashes(root, write=True)

    manifest_path = find_manifest_path(root)
    try:
        validated = validate_manifest_dir(root, ignore_hashes=False, allow_local_source=True)
    except ManifestValidationError as exc:
        msg = str(exc)
        if not update_hashes and ("mismatch" in msg or "undeclared" in msg):
            msg += " (run 'bazarr-plugin hash --write' or pass --update-hashes)"
        raise CliError(msg) from exc

    assert validated.files is not None
    packaged_snap: dict[str, tuple[int, int, str]] = {}
    entries: dict[str, bytes] = {}
    for rel in sorted(validated.files):
        file_path = root / rel
        with file_path.open("rb") as handle:
            data = handle.read()
            st = os.fstat(handle.fileno())
        entries[rel] = data
        packaged_snap[rel] = (st.st_mtime_ns, len(data), hashlib.sha256(data).hexdigest())

    with manifest_path.open("rb") as handle:
        raw_manifest_bytes = handle.read()
        mst = os.fstat(handle.fileno())
    packaged_snap[manifest_path.name] = (
        mst.st_mtime_ns,
        len(raw_manifest_bytes),
        hashlib.sha256(raw_manifest_bytes).hexdigest(),
    )
    packed_manifest = dict(json.loads(raw_manifest_bytes.decode("utf-8")))
    packed_files = dict(validated.files)

    if wheels_dir is not None:
        wdir = Path(wheels_dir).resolve()
        if not wdir.is_dir():
            raise CliError(f"wheels directory not found: {wdir}")
        wheel_paths = sorted(p for p in wdir.iterdir() if (p.is_symlink() or p.is_file()) and p.suffix == ".whl")
        if not wheel_paths:
            raise CliError(f"no .whl files found in {wdir}")
        for wheel_path in wheel_paths:
            if wheel_path.is_symlink():
                raise CliError(f"symlink not allowed in wheels directory: {wheel_path}")
            rel = f"{WHEELS_DIR}/{wheel_path.name}"
            with wheel_path.open("rb") as handle:
                data = handle.read()
                wst = os.fstat(handle.fileno())
            if rel in entries and entries[rel] != data:
                raise CliError(f"conflicting wheel already present in bundle: {rel}")
            entries[rel] = data
            digest = hashlib.sha256(data).hexdigest()
            packed_files[rel] = digest
            packaged_snap[rel] = (wst.st_mtime_ns, len(data), digest)
        packed_manifest["files"] = dict(sorted(packed_files.items()))
        packed_manifest["bundle_sha256"] = bundle_sha256_bytes(entries)

    if packed_manifest.get("source") is None:
        packed_manifest["source"] = {
            "type": "local",
            "commit": LOCAL_COMMIT_PLACEHOLDER,
        }

    try:
        validate_manifest(packed_manifest, allow_local_source=True, require_files=True)
        if validated.schema_version == SCHEMA_VERSION_PLUGIN:
            validate_baked_wheels(packed_manifest, packed_files, wheel_bytes=entries)
    except ManifestValidationError as exc:
        raise CliError(str(exc)) from exc

    manifest_bytes = dump_manifest(packed_manifest).encode("utf-8")
    all_entries: dict[str, bytes] = {manifest_path.name: manifest_bytes, **entries}

    raw_output: str | os.PathLike[str] = (
        output if output is not None else (Path.cwd() / f"{validated.plugin_id}-{validated.version}.zip")
    )
    out_path = _safe_output_path(raw_output)
    if out_path == manifest_path.resolve() or any(out_path == (root / rel) for rel in validated.files):
        raise CliError(f"refusing to overwrite bundle source file: {out_path}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for rel in sorted(all_entries):
            info = zipfile.ZipInfo(filename=rel, date_time=DETERMINISTIC_ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            archive.writestr(info, all_entries[rel])
    _atomic_write_bytes(out_path, buf.getvalue())
    if snapshot_out is not None:
        snapshot_out.clear()
        snapshot_out.update(packaged_snap)
    return out_path, packed_manifest


def cmd_pack(args: argparse.Namespace) -> int:
    try:
        out_path, packed_manifest = pack_plugin(
            args.directory,
            args.output,
            update_hashes=bool(args.update_hashes),
            wheels_dir=args.wheels_dir,
        )
    except ManifestValidationError as exc:
        raise CliError(str(exc)) from exc
    print(f"wrote {out_path} ({len(packed_manifest['files'])} files)")
    print(f"bundle_sha256: {packed_manifest['bundle_sha256']}")
    return 0


def cmd_schema(args: argparse.Namespace) -> int:
    schema = load_plugin_json_schema() if not args.generate else generate_plugin_json_schema()
    rendered = json.dumps(schema, indent=2) + "\n"
    if args.output:
        out_path = _safe_output_path(args.output)
        _atomic_write_text(out_path, rendered)
        print(f"wrote {out_path}")
    else:
        sys.stdout.write(rendered)
    return 0


def _is_loopback_host(hostname: str | None) -> bool:
    if not hostname or "%" in hostname:
        return False
    lower = hostname.strip().lower().rstrip(".")
    if lower in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(lower).is_loopback
    except ValueError:
        return False


_AddrInfo = tuple[int, int, int, str, tuple[Any, ...]]


def _resolve_verified_loopback(hostname: str | None, port: int | None = None) -> tuple[_AddrInfo, ...] | None:
    """Resolve loopback target once and return verified socket addresses, or None if not loopback."""
    if not hostname or "%" in hostname:
        return None
    lower = hostname.strip().lower().rstrip(".")
    target_port = port if port is not None else 80
    try:
        literal = ipaddress.ip_address(lower)
    except ValueError:
        literal = None
    if literal is not None:
        if not literal.is_loopback:
            return None
        if literal.version == 6:
            return ((int(socket.AF_INET6), int(socket.SOCK_STREAM), 0, "", (str(literal), target_port, 0, 0)),)
        return ((int(socket.AF_INET), int(socket.SOCK_STREAM), 0, "", (str(literal), target_port)),)
    if lower != "localhost":
        return None
    try:
        infos = socket.getaddrinfo(lower, target_port, type=socket.SOCK_STREAM)
    except OSError:
        return None
    if not infos:
        return None
    verified: list[_AddrInfo] = []
    for info in infos:
        addr = info[4][0]
        if not isinstance(addr, str) or "%" in addr:
            return None
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return None
        if not ip.is_loopback:
            return None
        verified.append((int(info[0]), int(info[1]), int(info[2]), str(info[3]), tuple(info[4])))
    return tuple(verified)


def _is_verified_loopback_host(hostname: str | None, port: int | None = None) -> bool:
    """Return True only when hostname is a literal loopback IP or 'localhost' resolving solely to loopback."""
    return _resolve_verified_loopback(hostname, port) is not None


class _LoopbackPinnedHTTPHandler(urllib.request.HTTPHandler):
    """Connect http:// directly to pre-verified loopback addresses without re-resolving or redirecting."""

    def __init__(self, expected_host: str, expected_port: int, pinned_infos: tuple[_AddrInfo, ...]) -> None:
        super().__init__()
        self._expected_host = expected_host.strip().lower().rstrip(".")
        self._expected_port = expected_port
        self._pinned_infos = pinned_infos

    def http_open(self, req: urllib.request.Request) -> Any:
        raw_url = req.full_url
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url):
            raise CliError("refusing HTTP request to malformed destination", fatal=True)
        try:
            parsed = urllib.parse.urlsplit(raw_url)
            req_port = _effective_port(parsed.scheme, parsed.port)
        except ValueError:
            raise CliError("refusing HTTP request to malformed destination", fatal=True) from None
        req_host = (parsed.hostname or "").strip().lower().rstrip(".")
        if (
            "%" in parsed.netloc
            or parsed.scheme.lower() != "http"
            or req_host != self._expected_host
            or req_port != self._expected_port
        ):
            raise CliError("refusing HTTP request to unpinned destination", fatal=True)
        pinned_infos = self._pinned_infos

        class _PinnedConnection(http.client.HTTPConnection):
            def connect(self) -> None:
                last_err: OSError | None = None
                for family, socktype, proto, _, sockaddr in pinned_infos:
                    sock: socket.socket | None = None
                    try:
                        sock = socket.socket(family, socktype, proto)
                        timeout = self.timeout
                        if isinstance(timeout, (int, float)) or timeout is None:
                            sock.settimeout(timeout)
                        sock.connect(sockaddr)
                        self.sock = sock
                        return
                    except OSError as exc:
                        last_err = exc
                        if sock is not None:
                            sock.close()
                if last_err is not None:
                    raise last_err
                raise OSError("no verified loopback addresses available")

        return self.do_open(_PinnedConnection, req)


_IPV6_AUTHORITY_RE = re.compile(r"\[([0-9a-fA-F:.]+)\](?::([0-9]{1,5}))?")
_HOST_AUTHORITY_RE = re.compile(r"([A-Za-z0-9.-]+)(?::([0-9]{1,5}))?")


def _reject_url_control_chars(raw: str, original_url: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)


def _parse_strict_authority(netloc: str, original_url: str) -> tuple[str, int | None]:
    """Validate host[:port] strictly across Python versions, rejecting userinfo, %, and trailing bracket junk."""
    if not netloc:
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
    if "@" in netloc:
        raise CliError(
            "Bazarr+ URL must not include embedded credentials; use --username with --password-file or --password-stdin",
            fatal=True,
        )
    if "%" in netloc or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in netloc):
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
    if netloc.startswith("["):
        match = _IPV6_AUTHORITY_RE.fullmatch(netloc)
        if not match:
            raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
        host, port_text = match.group(1), match.group(2)
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True) from None
    else:
        if "[" in netloc or "]" in netloc:
            raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
        match = _HOST_AUTHORITY_RE.fullmatch(netloc)
        if not match:
            raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
        host, port_text = match.group(1), match.group(2)
        if not host.strip(".") or ".." in host or host.startswith("."):
            raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
    port: int | None = None
    if port_text is not None:
        port = int(port_text)
        if not (1 <= port <= 65535):
            raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {original_url}", ()), fatal=True)
    return host.lower().rstrip("."), port


def _validate_base_url(url: str) -> str:
    _reject_url_control_chars(url, url)
    raw = url.strip()
    if "?" in raw or "#" in raw:
        raise CliError("Bazarr+ base URL must not include a query string or fragment", fatal=True)
    base = raw.rstrip("/")
    try:
        parsed = urllib.parse.urlsplit(base)
        _ = parsed.port
    except ValueError:
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {url}", ()), fatal=True) from None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {url}", ()), fatal=True)
    _parse_strict_authority(parsed.netloc, url)
    if parsed.username is not None or parsed.password is not None:
        raise CliError(
            "Bazarr+ URL must not include embedded credentials; use --username with --password-file or --password-stdin",
            fatal=True,
        )
    return base


def _canonical_destination(url: str) -> tuple[str, str, int | None, str]:
    _reject_url_control_chars(url, url)
    raw = url.strip()
    if "?" in raw or "#" in raw:
        raise CliError("Bazarr+ base URL must not include a query string or fragment", fatal=True)
    try:
        parsed = urllib.parse.urlsplit(raw)
        _ = parsed.port
    except ValueError:
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {url}", ()), fatal=True) from None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {url}", ()), fatal=True)
    host, port = _parse_strict_authority(parsed.netloc, url)
    return (scheme, host, _effective_port(scheme, port), parsed.path.rstrip("/"))


def _effective_port(scheme: str | None, port: int | None) -> int | None:
    if port is not None:
        return port
    if scheme:
        lower = scheme.strip().lower()
        if lower == "http":
            return 80
        if lower == "https":
            return 443
    return None


def _parse_no_proxy_entry(entry: str) -> tuple[str, int | None] | None:
    if entry.startswith("["):
        end = entry.find("]")
        if end < 0:
            return None
        host = entry[1:end]
        rest = entry[end + 1 :]
        if not rest:
            return host, None
        if rest.startswith(":") and rest[1:].isdigit():
            port = int(rest[1:])
            return (host, port) if 1 <= port <= 65535 else None
        return None
    if entry.count(":") == 1:
        host, port_text = entry.rsplit(":", 1)
        if not port_text:
            return host, None
        if not port_text.isdigit():
            return None
        port = int(port_text)
        return (host, port) if 1 <= port <= 65535 else None
    return entry, None


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _matches_no_proxy(hostname: str | None, scheme: str | None = None, port: int | None = None) -> bool:
    if not hostname:
        return False
    raw = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    if not raw.strip():
        return False
    host = hostname.strip().lower().rstrip(".")
    host_is_ip = _is_ip_literal(host)
    target_port = _effective_port(scheme, port)
    for token in raw.split(","):
        entry = token.strip().lower()
        if not entry:
            continue
        if entry == "*":
            return True
        parsed_entry = _parse_no_proxy_entry(entry)
        if parsed_entry is None:
            continue
        entry_host, entry_port = parsed_entry
        entry_host = entry_host.lstrip(".").rstrip(".")
        if not entry_host:
            continue
        if entry_port is not None and entry_port != target_port:
            continue
        if host == entry_host:
            return True
        if not host_is_ip and not _is_ip_literal(entry_host) and host.endswith(f".{entry_host}"):
            return True
    return False


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject all HTTP redirects so X-API-KEY is never forwarded to another origin or downgraded."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            fp.close()
        except Exception:
            pass
        location = headers.get("Location") or newurl or "<unknown>"
        raise CliError(
            f"refusing HTTP {code} redirect from {req.full_url} to {location} "
            "to avoid leaking X-API-KEY; pass the final Bazarr+ base URL directly"
        )


class _AuthoritativeProxyHandler(urllib.request.ProxyHandler):
    """Route requests strictly from explicit proxies and _matches_no_proxy.

    Avoids urllib.request.proxy_bypass(), which ignores NO_PROXY ports and
    suffix-matches IP literals.
    """

    def proxy_open(self, req: urllib.request.Request, proxy: str, type: str) -> Any:
        parsed = urllib.parse.urlsplit(req.full_url)
        if _is_loopback_host(parsed.hostname) or _matches_no_proxy(parsed.hostname, parsed.scheme, parsed.port):
            return None
        orig_type = req.type
        proxy_url = proxy if "://" in proxy else f"{type}://{proxy}"
        split_proxy = urllib.parse.urlsplit(proxy_url)
        proxy_type = (split_proxy.scheme or orig_type).lower()
        host = urllib.parse.unquote(split_proxy.hostname or "")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        hostport = f"{host}:{split_proxy.port}" if split_proxy.port is not None else host
        if split_proxy.username is not None and split_proxy.password is not None:
            user = urllib.parse.unquote(split_proxy.username)
            password = urllib.parse.unquote(split_proxy.password)
            creds = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
            req.add_header("Proxy-authorization", f"Basic {creds}")
        req.set_proxy(hostport, proxy_type)
        if orig_type == proxy_type or orig_type == "https":
            return None
        return self.parent.open(req, timeout=req.timeout)


def _build_opener(
    url: str,
    *,
    cookie_jar: http.cookiejar.CookieJar | None = None,
    pinned_loopback: tuple[_AddrInfo, ...] | None = None,
) -> urllib.request.OpenerDirector:
    parsed = urllib.parse.urlsplit(url)
    if _is_loopback_host(parsed.hostname) or _matches_no_proxy(parsed.hostname, parsed.scheme, parsed.port):
        proxy_handler: urllib.request.ProxyHandler = urllib.request.ProxyHandler({})
    else:
        proxies = {k.lower(): v for k, v in urllib.request.getproxies().items() if k.lower() != "no" and v}
        proxy_handler = _AuthoritativeProxyHandler(proxies)
    handlers: list[urllib.request.BaseHandler] = [proxy_handler, _NoRedirectHandler()]
    if pinned_loopback and parsed.scheme.lower() == "http" and parsed.hostname:
        eff_port = _effective_port("http", parsed.port) or 80
        handlers.append(_LoopbackPinnedHTTPHandler(parsed.hostname, eff_port, pinned_loopback))
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))
    return urllib.request.build_opener(*handlers)


class _AuthSession:
    """In-memory authentication state for login-enabled Bazarr+ hosts.

    Cookies and credentials stay strictly in memory and are cleared on exit.
    Never calls action=logout because doing so revokes all browser sessions.
    """

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str,
        username: str | None = None,
        password: str | None = None,
        password_file: str | None = None,
        allow_insecure_password: bool = False,
        username_prompt_fn: Callable[[str], str] | None = None,
        password_prompt_fn: Callable[[str], str] | None = None,
    ) -> None:
        self.base_url = _validate_base_url(base_url)
        self.destination = _canonical_destination(self.base_url)
        self.api_key = api_key
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = _build_opener(self.base_url, cookie_jar=self.cookie_jar)
        self._default_opener = self.opener
        self._pinned_loopback: tuple[_AddrInfo, ...] | None = None
        self.username = username
        self.password = password
        self.password_file = password_file
        self.allow_insecure_password = allow_insecure_password
        self.auth_type: str | None = None
        self.basic_header: str | None = None
        self.logged_in = False
        self._username_prompt_fn = username_prompt_fn
        self._password_prompt_fn = password_prompt_fn

    def secrets(self) -> list[str]:
        items: list[str] = []
        if self.api_key:
            items.append(self.api_key)
        if self.password:
            items.extend(_safe_quote_variants(self.password))
        env_pw = os.environ.get("BAZARR_PASSWORD")
        if env_pw:
            items.extend(_safe_quote_variants(env_pw.rstrip("\r\n")))
        if self.basic_header:
            items.append(self.basic_header)
            if self.basic_header.startswith("Basic "):
                items.append(self.basic_header[6:])
        for cookie in self.cookie_jar:
            if cookie.value:
                items.append(cookie.value)
                items.append(urllib.parse.quote_plus(cookie.value))
        return [item for item in items if item]

    def clear_password(self) -> None:
        self.password = None
        self.basic_header = None

    def clear(self) -> None:
        self.password = None
        self.basic_header = None
        self.logged_in = False
        self._pinned_loopback = None
        self.cookie_jar.clear()


def _encode_multipart(
    fields: Sequence[tuple[str, str]],
    files: Sequence[tuple[str, str, str, bytes]],
) -> tuple[bytes, str]:
    boundary = f"bazarr-plugin-{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")
    for field_name, filename, content_type, data in files:
        safe_name = filename.replace('"', "_").replace("\r", "").replace("\n", "")
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _http_request(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    *,
    api_key: str,
    body: bytes | None = None,
    content_type: str | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    secrets: Iterable[str | None] = (),
    unredirected_headers: dict[str, str] | None = None,
) -> tuple[int, Message, str]:
    headers = {API_KEY_HEADER: api_key, "Accept": "application/json"}
    if content_type is not None:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    if unredirected_headers:
        for hname, hval in unredirected_headers.items():
            request.add_unredirected_header(hname, hval)
    all_secrets = (api_key, *secrets)
    try:
        with opener.open(request, timeout=timeout) as response:
            status = int(response.status)
            resp_headers = response.headers
            raw = response.read().decode("utf-8", errors="replace")
            return status, resp_headers, raw
    except CliError as exc:
        raise CliError(_sanitize_secrets(str(exc), all_secrets), fatal=exc.fatal, status_code=exc.status_code) from None
    except urllib.error.HTTPError as exc:
        raw_err = ""
        resp_headers = exc.headers if exc.headers is not None else Message()
        try:
            raw_err = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw_err = str(exc.reason or "")
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return int(exc.code), resp_headers, raw_err
    except urllib.error.URLError as exc:
        raise CliError(_sanitize_secrets(f"request failed for {method} {url}: {exc.reason}", all_secrets)) from None
    except OSError as exc:
        raise CliError(_sanitize_secrets(f"request failed for {method} {url}: {exc}", all_secrets)) from None


def _http_json(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    *,
    api_key: str,
    body: bytes | None = None,
    content_type: str | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
    secrets: Iterable[str | None] = (),
    unredirected_headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    all_secrets = (api_key, *secrets)
    status, _headers, raw = _http_request(
        opener,
        method,
        url,
        api_key=api_key,
        body=body,
        content_type=content_type,
        timeout=timeout,
        secrets=all_secrets,
        unredirected_headers=unredirected_headers,
    )
    if status >= 400:
        stripped = raw.strip()
        if status == 403 and stripped:
            try:
                err_payload = json.loads(stripped)
            except json.JSONDecodeError:
                err_payload = None
            if isinstance(err_payload, dict) and err_payload.get("code") == "confirm_password":
                raw_auth_type = err_payload.get("auth_type")
                auth_type = raw_auth_type.strip().lower() if isinstance(raw_auth_type, str) else None
                raise _ConfirmPasswordRequired(_CONFIRM_PASSWORD_GUIDANCE, auth_type=auth_type) from None
        detail = stripped or f"HTTP {status}"
        raise CliError(
            _sanitize_secrets(f"HTTP {status} from {method} {url}: {detail}", all_secrets),
            status_code=status,
        ) from None

    if not raw.strip():
        return status, {}
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CliError(_sanitize_secrets(f"invalid JSON response from {method} {url}: {exc}", all_secrets)) from None


def _read_password_file(path_str: str) -> str:
    path = Path(os.path.expanduser(path_str))
    try:
        raw = path.read_bytes().decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise CliError(f"password file is not valid UTF-8: {path_str}", fatal=True) from None
    except OSError as exc:
        raise CliError(f"could not read password file {path_str}: {exc}", fatal=True) from None
    password = raw.rstrip("\r\n")
    if not password:
        raise CliError(f"password file is empty: {path_str}", fatal=True)
    return password


def _read_stdin_utf8(label: str) -> str:
    buf = getattr(sys.stdin, "buffer", None)
    try:
        if buf is not None:
            raw_bytes = buf.read()
            if isinstance(raw_bytes, str):
                raw_bytes.encode("utf-8", errors="strict")
                return raw_bytes
            return raw_bytes.decode("utf-8", errors="strict")
        raw_text = sys.stdin.read()
        raw_text.encode("utf-8", errors="strict")
        return raw_text
    except (UnicodeDecodeError, UnicodeEncodeError):
        raise CliError(f"{label} on stdin is not valid UTF-8", fatal=True) from None
    except OSError as exc:
        raise CliError(f"could not read {label} from stdin: {exc}", fatal=True) from None


def _check_secure_cookie(session: _AuthSession, headers: Message, step: str) -> None:
    parsed = urllib.parse.urlsplit(session.base_url)
    if parsed.scheme != "http":
        return
    set_cookies = headers.get_all("Set-Cookie") or []
    has_secure_attr = any(_SECURE_COOKIE_ATTR_RE.search(header) for header in set_cookies)
    if has_secure_attr or len(session.cookie_jar) == 0:
        session.clear_password()
        raise CliError(
            f"Bazarr+ returned a Secure session cookie or no cookie was retained after {step} over http://. "
            "Connect over https:// or set auth.cookie_secure to auto in Bazarr+ settings.",
            fatal=True,
        )


def _raise_account_error(session: _AuthSession, step: str, status: int, headers: Message, raw: str) -> None:
    active_secrets = session.secrets()
    detail = raw.strip() or f"HTTP {status}"
    if status == 429:
        retry_after = headers.get("Retry-After")
        suffix = f" (Retry-After: {retry_after.strip()})" if retry_after and retry_after.strip() else ""
        message = _sanitize_secrets(f"Bazarr+ {step} rate limited (HTTP 429){suffix}: {detail}", active_secrets)
    elif status in (401, 403):
        message = _sanitize_secrets(f"Bazarr+ {step} failed (HTTP {status}): {detail}", active_secrets)
    else:
        message = _sanitize_secrets(f"Bazarr+ {step} failed unexpectedly (HTTP {status}): {detail}", active_secrets)
    session.clear()
    raise CliError(message, fatal=True, status_code=status)


def _post_account_form(
    session: _AuthSession,
    path: str,
    form_fields: Sequence[tuple[str, str]],
    *,
    include_basic: bool = False,
) -> tuple[int, Message, str]:
    _ensure_password_transport(session, session.base_url)
    body = urllib.parse.urlencode(form_fields).encode("utf-8")
    unredirected = {"Authorization": session.basic_header} if (include_basic and session.basic_header) else None
    return _http_request(
        session.opener,
        "POST",
        f"{session.base_url}{path}",
        api_key=session.api_key,
        body=body,
        content_type="application/x-www-form-urlencoded",
        secrets=session.secrets(),
        unredirected_headers=unredirected,
    )


def _build_pinned_http_opener(
    host: str,
    port: int,
    *,
    cookie_jar: http.cookiejar.CookieJar,
    pinned_loopback: tuple[_AddrInfo, ...],
) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
        _LoopbackPinnedHTTPHandler(host, port, pinned_loopback),
        urllib.request.HTTPCookieProcessor(cookie_jar),
    )


def _ensure_password_transport(session: _AuthSession, url: str) -> None:
    """Enforce https:// or verified, pinned loopback http:// before transmitting passwords."""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        session.clear()
        raise CliError(_sanitize_secrets(f"invalid Bazarr+ URL: {url}", ()), fatal=True)
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme != "http" or session.allow_insecure_password:
        return
    try:
        host, port = _parse_strict_authority(parsed.netloc, url)
    except CliError:
        session.clear()
        raise
    eff_port = _effective_port("http", port) or 80
    if (scheme, host, eff_port) != session.destination[:3]:
        session.clear()
        raise CliError("auth_session base URL does not match target URL", fatal=True)
    if session._pinned_loopback is not None:
        return
    pinned = _resolve_verified_loopback(host, eff_port)
    if not pinned:
        session.clear()
        raise CliError(
            "refusing to transmit a login password over non-loopback http://; "
            "use https:// or pass --allow-insecure-password",
            fatal=True,
        )
    session._pinned_loopback = pinned
    if session.opener is session._default_opener and isinstance(session.opener, urllib.request.OpenerDirector):
        pinned_opener = _build_pinned_http_opener(host, eff_port, cookie_jar=session.cookie_jar, pinned_loopback=pinned)
        session.opener = pinned_opener
        session._default_opener = pinned_opener


def _authenticate_and_confirm(session: _AuthSession, auth_type_hint: str | None) -> None:
    """Authenticate (form only) and confirm password in memory after 403 confirm_password."""
    _ensure_password_transport(session, session.base_url)

    auth_type = auth_type_hint if auth_type_hint in ("form", "basic") else session.auth_type
    if auth_type not in ("form", "basic") or not session.username:
        try:
            _, settings_payload = _http_json(
                session.opener,
                "GET",
                f"{session.base_url}{SETTINGS_PATH}",
                api_key=session.api_key,
                secrets=session.secrets(),
            )
        except CliError as exc:
            if exc.status_code in (401, 403, 429):
                active = session.secrets()
                session.clear()
                raise CliError(
                    _sanitize_secrets(str(exc), active),
                    fatal=True,
                    status_code=exc.status_code,
                ) from None
            settings_payload = None
        if isinstance(settings_payload, dict):
            auth_cfg = settings_payload.get("auth")
            if isinstance(auth_cfg, dict):
                if auth_type not in ("form", "basic"):
                    raw_type = auth_cfg.get("type")
                    if isinstance(raw_type, str) and raw_type.strip().lower() in ("form", "basic"):
                        auth_type = raw_type.strip().lower()
                if not session.username:
                    raw_user = auth_cfg.get("username")
                    if isinstance(raw_user, str) and raw_user.strip():
                        session.username = raw_user.strip()

    if auth_type not in ("form", "basic"):
        session.clear()
        raise CliError(_CONFIRM_PASSWORD_GUIDANCE, fatal=True)
    session.auth_type = auth_type

    if not session.username:
        if sys.stdin.isatty() or session._username_prompt_fn is not None:
            prompter = session._username_prompt_fn or input
            try:
                entered_user = prompter("Bazarr username: ").strip()
            except EOFError:
                entered_user = ""
            if not entered_user:
                session.clear_password()
                raise CliError("Bazarr username must not be empty", fatal=True)
            session.username = entered_user
        else:
            session.clear_password()
            raise CliError(
                "HTTP 403 (confirm_password): Bazarr username is required for password confirmation. "
                "Pass --username, set BAZARR_USERNAME, run in an interactive TTY, "
                "or upload the packed .zip in Plugin Hub.",
                fatal=True,
            )

    if auth_type == "basic" and ":" in session.username:
        session.clear_password()
        raise CliError("HTTP Basic authentication username cannot contain ':'", fatal=True)

    # Resolve password lazily (re-reading --password-file on each refresh).
    if session.password_file is not None:
        session.password = _read_password_file(session.password_file)
    elif session.password is None:
        env_pw = os.environ.get("BAZARR_PASSWORD")
        if env_pw is not None:
            trimmed = env_pw.rstrip("\r\n")
            if not trimmed:
                raise CliError("BAZARR_PASSWORD must not be empty", fatal=True)
            session.password = trimmed
        elif sys.stdin.isatty() or session._password_prompt_fn is not None:
            pw_prompter = session._password_prompt_fn or getpass.getpass
            try:
                entered_pw = pw_prompter("Bazarr password: ").rstrip("\r\n")
            except EOFError:
                entered_pw = ""
            if not entered_pw:
                raise CliError("Bazarr password must not be empty", fatal=True)
            session.password = entered_pw
        else:
            raise CliError(_CONFIRM_PASSWORD_GUIDANCE, fatal=True)

    username = session.username
    password = session.password
    assert username is not None and password is not None

    confirm_fields = [("username", username), ("password", password)]
    if auth_type == "form":
        login_fields = [("action", "login"), ("username", username), ("password", password)]
        if session.logged_in:
            status, headers, raw = _post_account_form(session, ACCOUNT_CONFIRM_PATH, confirm_fields)
            if status == 401:
                session.logged_in = False
                l_status, l_headers, l_raw = _post_account_form(session, ACCOUNT_PATH, login_fields)
                if l_status >= 400:
                    _raise_account_error(session, "login", l_status, l_headers, l_raw)
                _check_secure_cookie(session, l_headers, "login")
                c_status, c_headers, c_raw = _post_account_form(session, ACCOUNT_CONFIRM_PATH, confirm_fields)
                if c_status >= 400:
                    _raise_account_error(session, "password confirmation", c_status, c_headers, c_raw)
                _check_secure_cookie(session, c_headers, "password confirmation")
            elif status >= 400:
                _raise_account_error(session, "password confirmation", status, headers, raw)
            else:
                _check_secure_cookie(session, headers, "password confirmation")
        else:
            l_status, l_headers, l_raw = _post_account_form(session, ACCOUNT_PATH, login_fields)
            if l_status >= 400:
                _raise_account_error(session, "login", l_status, l_headers, l_raw)
            _check_secure_cookie(session, l_headers, "login")
            c_status, c_headers, c_raw = _post_account_form(session, ACCOUNT_CONFIRM_PATH, confirm_fields)
            if c_status >= 400:
                _raise_account_error(session, "password confirmation", c_status, c_headers, c_raw)
            _check_secure_cookie(session, c_headers, "password confirmation")
        session.logged_in = True
    else:
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        session.basic_header = f"Basic {token}"
        c_status, c_headers, c_raw = _post_account_form(
            session, ACCOUNT_CONFIRM_PATH, confirm_fields, include_basic=True
        )
        if c_status >= 400:
            _raise_account_error(session, "password confirmation", c_status, c_headers, c_raw)
        _check_secure_cookie(session, c_headers, "password confirmation")


def _print_consent_summary(summary: dict[str, Any]) -> None:
    plugin = summary.get("plugin")
    if isinstance(plugin, dict):
        pid = plugin.get("id", "unknown")
        version = plugin.get("version", "")
        kind = plugin.get("kind", "")
        name = plugin.get("name", pid)
        print(f"Plugin: {name} ({pid} {version}, {kind})")

    permissions = summary.get("permissions") or []
    print("Permissions:")
    if not permissions:
        print("  (none)")
    else:
        for item in permissions:
            if isinstance(item, dict):
                mark = item.get("mark")
                suffix = f" [{mark}]" if mark else ""
                print(f"  - {item.get('name', item)}{suffix}")
            else:
                print(f"  - {item}")

    external = summary.get("external_requirements") or []
    print("External requirements:")
    if not external:
        print("  (none)")
    else:
        for req in external:
            print(f"  - {req}")

    destinations = summary.get("destinations") or []
    if destinations:
        print("Destinations:")
        for dest in destinations:
            print(f"  - {dest}")

    digest = summary.get("digest")
    if digest:
        print(f"Consent digest: {digest}")


def _extract_job(payload: Any, job_id: Any) -> dict[str, Any] | None:
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict) and str(entry.get("job_id")) == str(job_id):
                    return entry
            if data and isinstance(data[0], dict):
                return data[0]
            return None
        if isinstance(data, dict):
            return data
        if "status" in payload:
            return payload
    return None


def _format_job_error(job: dict[str, Any]) -> str:
    err = job.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("reason")
        if msg:
            return str(msg)
        return json.dumps(err, sort_keys=True)
    if err:
        return str(err)
    return str(job.get("progress_message") or "install job failed")


def install_package(
    target: str | os.PathLike[str],
    *,
    url: str,
    api_key: str,
    yes: bool = False,
    replace: bool = False,
    update_hashes: bool = False,
    wheels_dir: str | os.PathLike[str] | None = None,
    timeout: float = 120.0,
    poll_interval: float = 0.5,
    prompt_fn: Callable[[str], str] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    snapshot_out: dict[str, tuple[int, int, str]] | None = None,
    username: str | None = None,
    password: str | None = None,
    password_file: str | None = None,
    allow_insecure_password: bool = False,
    auth_session: _AuthSession | None = None,
) -> dict[str, Any]:
    """Pack (if directory), inspect consent, upload, and poll install completion."""
    if not api_key or not api_key.strip():
        raise CliError("an API key is required (set BAZARR_API_KEY, or pass --api-key-file or --api-key-stdin)")
    base = _validate_base_url(url)

    target_path = Path(target).resolve()
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        if target_path.is_dir():
            temp_dir = tempfile.TemporaryDirectory(prefix="bazarr-plugin-pack-")
            zip_path = Path(temp_dir.name) / "package.zip"
            zip_path, packed = pack_plugin(
                target_path,
                zip_path,
                update_hashes=update_hashes,
                wheels_dir=wheels_dir,
                snapshot_out=snapshot_out,
            )
            pid = packed.get("id") or packed.get("provider_id") or "plugin"
            ver = packed.get("version") or "0.0.0"
            package_name = f"{pid}-{ver}.zip"
        elif target_path.is_file():
            zip_path = target_path
            package_name = target_path.name
        else:
            raise CliError(f"package path not found: {target_path}")
        zip_bytes = zip_path.read_bytes()
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()

    owned_session: _AuthSession | None = None
    if auth_session is None:
        owned_session = _AuthSession(
            base,
            api_key=api_key,
            username=username,
            password=password,
            password_file=password_file,
            allow_insecure_password=allow_insecure_password,
        )
        session = owned_session
    else:
        session = auth_session
        if session.destination != _canonical_destination(base):
            raise CliError("auth_session base URL does not match target URL", fatal=True)

    try:

        def _run_http_json(
            method: str,
            req_url: str,
            *,
            body: bytes | None = None,
            content_type: str | None = None,
            unredirected_headers: dict[str, str] | None = None,
            allow_confirm_signal: bool = False,
        ) -> tuple[int, Any]:
            if unredirected_headers and any(
                k.lower() == "authorization" and v.lower().startswith("basic ") for k, v in unredirected_headers.items()
            ):
                _ensure_password_transport(session, req_url)
            try:
                return _http_json(
                    session.opener,
                    method,
                    req_url,
                    api_key=api_key,
                    body=body,
                    content_type=content_type,
                    secrets=session.secrets(),
                    unredirected_headers=unredirected_headers,
                )
            except _ConfirmPasswordRequired:
                if allow_confirm_signal:
                    raise
                active = session.secrets()
                session.clear()
                raise CliError(
                    _sanitize_secrets(
                        "HTTP 403 (confirm_password) persisted after password confirmation.",
                        active,
                    ),
                    fatal=True,
                    status_code=403,
                ) from None
            except CliError as exc:
                if exc.status_code in (401, 403, 429):
                    active = session.secrets()
                    session.clear()
                    raise CliError(
                        _sanitize_secrets(str(exc), active),
                        fatal=True,
                        status_code=exc.status_code,
                    ) from None
                raise

        consent_body, consent_ct = _encode_multipart([], [("package", package_name, "application/zip", zip_bytes)])
        _, summary = _run_http_json(
            "POST",
            f"{base}{CONSENT_PATH}",
            body=consent_body,
            content_type=consent_ct,
        )
        if not isinstance(summary, dict):
            raise CliError("unexpected consent response from Bazarr+")
        _print_consent_summary(summary)

        if not yes:
            prompter = input if prompt_fn is None else prompt_fn
            try:
                answer = prompter("Proceed with install? [y/N]: ").strip().lower()
            except EOFError:
                answer = ""
            if answer not in ("y", "yes"):
                raise CliError("install aborted")

        fields: list[tuple[str, str]] = []
        digest = summary.get("digest")
        if isinstance(digest, str) and digest:
            fields.append(("consent", digest))
        if replace:
            fields.append(("replace", "true"))

        install_body, install_ct = _encode_multipart(fields, [("package", package_name, "application/zip", zip_bytes)])
        basic_hdr = (
            {"Authorization": session.basic_header} if (session.auth_type == "basic" and session.basic_header) else None
        )
        try:
            status, install_resp = _run_http_json(
                "POST",
                f"{base}{INSTALL_PATH}",
                body=install_body,
                content_type=install_ct,
                unredirected_headers=basic_hdr,
                allow_confirm_signal=True,
            )
        except _ConfirmPasswordRequired as exc:
            _authenticate_and_confirm(session, exc.auth_type)
            retry_basic_hdr = (
                {"Authorization": session.basic_header}
                if (session.auth_type == "basic" and session.basic_header)
                else None
            )
            status, install_resp = _run_http_json(
                "POST",
                f"{base}{INSTALL_PATH}",
                body=install_body,
                content_type=install_ct,
                unredirected_headers=retry_basic_hdr,
            )

        job_id = install_resp.get("job_id") if isinstance(install_resp, dict) else None
        if job_id is None:
            if status in (200, 201, 202):
                print("installed")
                return {"status": "completed", "response": install_resp}
            raise CliError("Bazarr+ did not return a job_id for the local install")

        print(f"queued install job {job_id}")
        deadline = time.monotonic() + max(timeout, 0.1)
        poll_url = f"{base}{JOBS_PATH}?id={urllib.parse.quote(str(job_id))}"
        while True:
            _, jobs_payload = _run_http_json("GET", poll_url)
            job = _extract_job(jobs_payload, job_id)
            if job is not None:
                job_status = str(job.get("status") or "").lower()
                if job_status in TERMINAL_JOB_STATUSES:
                    if job_status in SUCCESS_JOB_STATUSES:
                        print(f"install job {job_id} completed")
                        return job
                    raise CliError(
                        f"install job {job_id} {job_status}: "
                        f"{_sanitize_secrets(_format_job_error(job), session.secrets())}"
                    )
            if time.monotonic() >= deadline:
                raise CliError(f"timed out waiting for install job {job_id}")
            sleep_fn(max(poll_interval, 0.01))
    except CliError as exc:
        raise CliError(
            _sanitize_secrets(str(exc), session.secrets()),
            fatal=exc.fatal,
            status_code=exc.status_code,
        ) from None
    except ManifestValidationError as exc:
        raise ManifestValidationError(_sanitize_secrets(str(exc), session.secrets())) from None
    finally:
        if owned_session is not None:
            owned_session.clear()


def _resolve_api_key(args: argparse.Namespace) -> str:
    raw_cli = getattr(args, "api_key", None)
    key_file = getattr(args, "api_key_file", None)
    from_stdin = bool(getattr(args, "api_key_stdin", False))
    if raw_cli is not None:
        key = str(raw_cli).strip()
        if not key:
            raise CliError("an API key is required (set BAZARR_API_KEY, or pass --api-key-file or --api-key-stdin)")
        print(
            "warning: passing --api-key on the command line exposes it in the process list; "
            "prefer BAZARR_API_KEY, --api-key-file, or --api-key-stdin",
            file=sys.stderr,
        )
    elif key_file is not None:
        path = Path(os.path.expanduser(str(key_file)))
        try:
            key = path.read_bytes().decode("utf-8", errors="strict").strip()
        except UnicodeDecodeError:
            raise CliError(f"API key file is not valid UTF-8: {key_file}", fatal=True) from None
        except OSError as exc:
            raise CliError(f"could not read API key file {key_file}: {exc}", fatal=True) from None
        if not key:
            raise CliError(f"API key file is empty: {key_file}")
    elif from_stdin:
        if not bool(getattr(args, "yes", False)):
            raise CliError("--api-key-stdin cannot be combined with interactive prompts; pass --yes")
        key = _read_stdin_utf8("API key").strip()
        if not key:
            raise CliError("no API key provided on stdin")
    else:
        key = os.environ.get("BAZARR_API_KEY", "").strip()
        if not key:
            raise CliError("an API key is required (set BAZARR_API_KEY, or pass --api-key-file or --api-key-stdin)")
    setattr(args, "_resolved_api_key", key)
    return key


def _resolve_auth_options(args: argparse.Namespace) -> tuple[str | None, str | None, str | None, bool]:
    raw_user = getattr(args, "username", None)
    if raw_user is not None:
        username = str(raw_user).strip()
        if not username:
            raise CliError("--username must not be empty")
    else:
        env_user = os.environ.get("BAZARR_USERNAME", "").strip()
        username = env_user or None

    pw_file = getattr(args, "password_file", None)
    if pw_file is not None and not str(pw_file).strip():
        raise CliError("--password-file must not be empty")
    pw_stdin = bool(getattr(args, "password_stdin", False))
    api_key_stdin = bool(getattr(args, "api_key_stdin", False))
    if pw_stdin and api_key_stdin:
        raise CliError("--password-stdin cannot be combined with --api-key-stdin")
    if pw_stdin and not bool(getattr(args, "yes", False)):
        raise CliError("--password-stdin cannot be combined with interactive prompts; pass --yes")
    password: str | None = None
    if pw_stdin:
        password = _read_stdin_utf8("password").rstrip("\r\n")
        if not password:
            raise CliError("no password provided on stdin")
    allow_insecure = bool(getattr(args, "allow_insecure_password", False))
    return username, password, (str(pw_file) if pw_file is not None else None), allow_insecure


def cmd_install(args: argparse.Namespace) -> int:
    username, password, password_file, allow_insecure = _resolve_auth_options(args)
    api_key = _resolve_api_key(args)
    session = _AuthSession(
        args.url,
        api_key=api_key,
        username=username,
        password=password,
        password_file=password_file,
        allow_insecure_password=allow_insecure,
    )
    try:
        install_package(
            args.target,
            url=args.url,
            api_key=api_key,
            yes=bool(args.yes),
            replace=bool(args.replace),
            update_hashes=bool(args.update_hashes),
            wheels_dir=args.wheels_dir,
            timeout=float(args.timeout),
            poll_interval=float(args.poll_interval),
            auth_session=session,
        )
    except CliError as exc:
        raise CliError(
            _sanitize_secrets(str(exc), session.secrets()),
            fatal=exc.fatal,
            status_code=exc.status_code,
        ) from None
    except ManifestValidationError as exc:
        raise ManifestValidationError(_sanitize_secrets(str(exc), session.secrets())) from None
    finally:
        session.clear()
    return 0


def _snapshot_plugin_dir(
    root: Path,
    wheels_dir: Path | None = None,
) -> dict[str, tuple[int, int, str]]:
    manifest_path = find_manifest_path(root)
    manifest = read_manifest(manifest_path)
    schema_version = parse_schema_version(manifest.get("schema_version"))
    rel_files = [manifest_path.name, *discover_bundle_files(root, schema_version=schema_version)]
    snap: dict[str, tuple[int, int, str]] = {}
    for rel in sorted(set(rel_files)):
        path = root / rel
        if not path.is_file():
            continue
        st = path.stat()
        snap[rel] = (st.st_mtime_ns, st.st_size, file_sha256(path))
    if wheels_dir is not None and wheels_dir.is_dir():
        for wheel in sorted(p for p in wheels_dir.iterdir() if p.is_file() and p.suffix == ".whl"):
            st = wheel.stat()
            snap[f"{WHEELS_DIR}/{wheel.name}"] = (st.st_mtime_ns, st.st_size, file_sha256(wheel))
    return snap


def _safe_snapshot(root: Path, wheels_dir: Path | None) -> dict[str, tuple[int, int, str]] | None:
    try:
        return _snapshot_plugin_dir(root, wheels_dir)
    except (ManifestValidationError, OSError):
        return None


_MAX_BACKOFF_EXPONENT = 10


def _backoff_delay(poll_step: float, failures: int, max_backoff: float) -> float:
    exponent = min(max(failures - 1, 0), _MAX_BACKOFF_EXPONENT)
    cap = max(max_backoff, poll_step)
    return min(poll_step * float(1 << exponent), cap)


def watch_and_install(
    directory: str | os.PathLike[str],
    *,
    url: str,
    api_key: str,
    yes: bool = False,
    interval: float = 1.0,
    wheels_dir: str | os.PathLike[str] | None = None,
    max_polls: int | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    max_backoff: float = 30.0,
    poll_interval: float = 0.5,
    username: str | None = None,
    password: str | None = None,
    password_file: str | None = None,
    allow_insecure_password: bool = False,
    auth_session: _AuthSession | None = None,
) -> int:
    """Poll plugin files for changes and run pack + install --replace on each change."""
    if not api_key or not api_key.strip():
        raise CliError("an API key is required (set BAZARR_API_KEY, or pass --api-key-file or --api-key-stdin)")
    root = Path(directory).resolve()
    wdir = Path(wheels_dir).resolve() if wheels_dir is not None else None
    find_manifest_path(root)
    poll_step = max(interval, 0.05)

    validated_url = _validate_base_url(url)
    owned_session: _AuthSession | None = None
    if auth_session is None:
        owned_session = _AuthSession(
            validated_url,
            api_key=api_key,
            username=username,
            password=password,
            password_file=password_file,
            allow_insecure_password=allow_insecure_password,
        )
        session = owned_session
    else:
        session = auth_session
        if session.destination != _canonical_destination(validated_url):
            raise CliError("auth_session base URL does not match target URL", fatal=True)

    def _deploy(reason: str) -> tuple[bool, dict[str, tuple[int, int, str]] | None]:
        print(f"dev: {reason}; packing and installing with --replace")
        pre_snapshot = _safe_snapshot(root, wdir)
        packaged_snapshot: dict[str, tuple[int, int, str]] = {}
        try:
            install_package(
                root,
                url=url,
                api_key=api_key,
                yes=yes,
                replace=True,
                update_hashes=True,
                wheels_dir=wdir,
                poll_interval=poll_interval,
                snapshot_out=packaged_snapshot,
                auth_session=session,
            )
            return True, (packaged_snapshot or pre_snapshot)
        except CliError as exc:
            if exc.fatal:
                raise
            print(f"error: {_sanitize_secrets(str(exc), session.secrets())}", file=sys.stderr)
            return False, (packaged_snapshot or pre_snapshot)
        except ManifestValidationError as exc:
            print(f"error: {_sanitize_secrets(str(exc), session.secrets())}", file=sys.stderr)
            return False, (packaged_snapshot or pre_snapshot)

    try:
        try:
            initial_ok, initial_snapshot = _deploy("initial sync")
        except CliError as exc:
            print(f"error: {_sanitize_secrets(str(exc), session.secrets())}", file=sys.stderr)
            return 1

        if max_polls == 0:
            return 0 if initial_ok else 1

        last_success_snapshot = initial_snapshot if initial_ok else None
        last_attempted_snapshot = initial_snapshot
        consecutive_failures = 0 if initial_ok else 1
        snapshot_failed = not initial_ok and initial_snapshot is None
        next_retry_at: float | None = None
        if not initial_ok:
            delay = _backoff_delay(poll_step, consecutive_failures, max_backoff)
            next_retry_at = monotonic_fn() + delay
            print(f"dev: retrying in {delay:.1f}s (or sooner on file change)", file=sys.stderr)

        polls = 0
        try:
            while max_polls is None or polls < max_polls:
                sleep_fn(poll_step)
                polls += 1
                now = monotonic_fn()
                if snapshot_failed and next_retry_at is not None and now < next_retry_at:
                    continue
                try:
                    current = _snapshot_plugin_dir(root, wdir)
                except (ManifestValidationError, OSError) as exc:
                    consecutive_failures += 1
                    delay = _backoff_delay(poll_step, consecutive_failures, max_backoff)
                    next_retry_at = now + delay
                    snapshot_failed = True
                    print(f"error: {exc} (retrying in {delay:.1f}s)", file=sys.stderr)
                    continue
                snapshot_failed = False

                needs_deploy = last_success_snapshot is None or current != last_success_snapshot
                if not needs_deploy:
                    last_attempted_snapshot = current
                    consecutive_failures = 0
                    next_retry_at = None
                    continue

                changed_since_attempt = last_attempted_snapshot is None or current != last_attempted_snapshot
                reason: str | None = None
                if changed_since_attempt:
                    base_snap = last_attempted_snapshot or last_success_snapshot or {}
                    changed = sorted(
                        key for key in set(current) | set(base_snap) if current.get(key) != base_snap.get(key)
                    )
                    label = ", ".join(changed[:4])
                    if len(changed) > 4:
                        label += f" (+{len(changed) - 4} more)"
                    reason = f"change detected ({label})" if label else "change detected"
                    consecutive_failures = 0
                elif next_retry_at is not None and now >= next_retry_at:
                    reason = "retrying failed sync"

                if reason is None:
                    continue

                try:
                    ok, packaged_snapshot = _deploy(reason)
                except CliError as exc:
                    print(f"error: {_sanitize_secrets(str(exc), session.secrets())}", file=sys.stderr)
                    return 1

                recorded_snapshot = packaged_snapshot if packaged_snapshot is not None else current
                last_attempted_snapshot = recorded_snapshot
                if ok:
                    last_success_snapshot = recorded_snapshot
                    consecutive_failures = 0
                    next_retry_at = None
                else:
                    consecutive_failures += 1
                    delay = _backoff_delay(poll_step, consecutive_failures, max_backoff)
                    next_retry_at = monotonic_fn() + delay
                    print(f"dev: retrying in {delay:.1f}s (or sooner on file change)", file=sys.stderr)
        except KeyboardInterrupt:
            print("dev: stopped")
        return 0
    finally:
        if owned_session is not None:
            owned_session.clear()


def cmd_dev(args: argparse.Namespace) -> int:
    username, password, password_file, allow_insecure = _resolve_auth_options(args)
    api_key = _resolve_api_key(args)
    session = _AuthSession(
        args.url,
        api_key=api_key,
        username=username,
        password=password,
        password_file=password_file,
        allow_insecure_password=allow_insecure,
    )
    try:
        return watch_and_install(
            args.directory,
            url=args.url,
            api_key=api_key,
            yes=bool(args.yes),
            interval=float(args.interval),
            wheels_dir=args.wheels_dir,
            max_polls=0 if args.once else None,
            auth_session=session,
        )
    except CliError as exc:
        raise CliError(
            _sanitize_secrets(str(exc), session.secrets()),
            fatal=exc.fatal,
            status_code=exc.status_code,
        ) from None
    except ManifestValidationError as exc:
        raise ManifestValidationError(_sanitize_secrets(str(exc), session.secrets())) from None
    finally:
        session.clear()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bazarr-plugin",
        description="Developer CLI for scaffolding, validating, packing, and installing Bazarr+ plugins.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="scaffold a new schema-2 plugin directory")
    p_init.add_argument("directory", help="target directory for the new plugin")
    p_init.add_argument("--kind", required=True, choices=SCAFFOLD_KINDS, help="plugin kind")
    p_init.add_argument("--id", help="plugin id (defaults to sanitized directory name)")
    p_init.add_argument("--name", help="display name (defaults to title-cased id)")
    p_init.add_argument("--with-ui", action="store_true", help="include a sandboxed ui/ skeleton")
    p_init.add_argument("--force", action="store_true", help="allow writing into a non-empty directory")
    p_init.set_defaults(func=cmd_init)

    p_val = sub.add_parser("validate", help="validate plugin.json or provider.json and bundle files")
    p_val.add_argument("directory", nargs="?", default=".", help="plugin directory (default: .)")
    p_val.add_argument("--ignore-hashes", action="store_true", help="skip SHA-256 verification")
    p_val.add_argument("--strict-source", action="store_true", help="require a github source block")
    p_val.add_argument("--json", action="store_true", help="emit JSON output")
    p_val.set_defaults(func=cmd_validate)

    p_hash = sub.add_parser("hash", help="compute per-file SHA-256 and bundle_sha256 digests")
    p_hash.add_argument("directory", nargs="?", default=".", help="plugin directory (default: .)")
    p_hash.add_argument("--write", action="store_true", help="write updated digests into the manifest")
    p_hash.add_argument("--json", action="store_true", help="emit JSON output")
    p_hash.set_defaults(func=cmd_hash)

    p_pack = sub.add_parser("pack", help="create a deterministic zip bundle for local install")
    p_pack.add_argument("directory", nargs="?", default=".", help="plugin directory (default: .)")
    p_pack.add_argument("-o", "--output", help="output zip path (default: <id>-<version>.zip)")
    p_pack.add_argument("--update-hashes", action="store_true", help="refresh manifest hashes first")
    p_pack.add_argument("--wheels-dir", help="directory of locked .whl files to bundle under wheels/")
    p_pack.set_defaults(func=cmd_pack)

    p_schema = sub.add_parser("schema", help="print or write the draft 2020-12 plugin.json schema")
    p_schema.add_argument("--output", help="write schema JSON to this path")
    p_schema.add_argument(
        "--generate", action="store_true", help="generate fresh schema instead of loading packaged copy"
    )
    p_schema.set_defaults(func=cmd_schema)

    def _add_api_key_options(cmd: argparse.ArgumentParser) -> None:
        group = cmd.add_mutually_exclusive_group()
        group.add_argument(
            "--api-key-file",
            metavar="PATH",
            help="read Bazarr+ API key from file (whitespace trimmed); preferred over --api-key (or set BAZARR_API_KEY)",
        )
        group.add_argument(
            "--api-key-stdin",
            action="store_true",
            help="read Bazarr+ API key from stdin (requires --yes; cannot be combined with interactive prompts)",
        )
        group.add_argument(
            "--api-key",
            help="Bazarr+ API key (discouraged: visible in process list; prefer BAZARR_API_KEY, --api-key-file, or --api-key-stdin)",
        )

    def _add_auth_options(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument(
            "--username",
            help="Bazarr+ login username when password confirmation is required (or set BAZARR_USERNAME)",
        )
        pw_group = cmd.add_mutually_exclusive_group()
        pw_group.add_argument(
            "--password-file",
            metavar="PATH",
            help=(
                "read Bazarr+ login password from file when required "
                "(strips only trailing CR/LF; re-read on refresh; or set BAZARR_PASSWORD)"
            ),
        )
        pw_group.add_argument(
            "--password-stdin",
            action="store_true",
            help="read Bazarr+ login password from stdin (requires --yes; cannot be combined with --api-key-stdin)",
        )
        cmd.add_argument(
            "--allow-insecure-password",
            action="store_true",
            help="allow transmitting the login password over non-loopback http:// URLs",
        )

    p_install = sub.add_parser(
        "install",
        help="install a local plugin directory or zip into Bazarr+ (reads BAZARR_API_KEY by default)",
    )
    p_install.add_argument("target", help="plugin directory or .zip package")
    p_install.add_argument("--url", required=True, help="Bazarr+ base URL (e.g. http://127.0.0.1:6767)")
    _add_api_key_options(p_install)
    _add_auth_options(p_install)
    p_install.add_argument("--yes", action="store_true", help="skip interactive consent prompt")
    p_install.add_argument("--replace", action="store_true", help="replace an existing installation")
    p_install.add_argument("--update-hashes", action="store_true", help="refresh hashes before packing a directory")
    p_install.add_argument("--wheels-dir", help="directory of locked .whl files when packing a directory")
    p_install.add_argument("--timeout", type=float, default=120.0, help="job poll timeout in seconds")
    p_install.add_argument("--poll-interval", type=float, default=0.5, help="job poll interval in seconds")
    p_install.set_defaults(func=cmd_install)

    p_dev = sub.add_parser(
        "dev",
        help="watch a plugin directory and reinstall on every change (reads BAZARR_API_KEY by default)",
    )
    p_dev.add_argument("directory", nargs="?", default=".", help="plugin directory (default: .)")
    p_dev.add_argument("--url", required=True, help="Bazarr+ base URL")
    _add_api_key_options(p_dev)
    _add_auth_options(p_dev)
    p_dev.add_argument("--yes", action="store_true", help="skip interactive consent prompt")
    p_dev.add_argument("--interval", type=float, default=1.0, help="poll interval in seconds")
    p_dev.add_argument("--wheels-dir", help="directory of locked .whl files to bundle under wheels/")
    p_dev.add_argument("--once", action="store_true", help="perform one install and exit")
    p_dev.set_defaults(func=cmd_dev)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except (CliError, ManifestValidationError) as exc:
        api_key = (
            getattr(args, "_resolved_api_key", None)
            or getattr(args, "api_key", None)
            or os.environ.get("BAZARR_API_KEY", "")
        )
        env_pw = os.environ.get("BAZARR_PASSWORD", "")
        trimmed_env_pw = env_pw.rstrip("\r\n")
        fallback_secrets = (api_key, *_safe_quote_variants(env_pw), *_safe_quote_variants(trimmed_env_pw))
        print(f"error: {_sanitize_secrets(str(exc), fallback_secrets)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
