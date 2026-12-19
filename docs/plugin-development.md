# Building Plugins for Bazarr+

Bazarr+ runs third-party and official plugins in isolated out-of-process workers (or managed containers and native daemons for service plugins) and exposes the host boundary through the standalone, standard-library-only [`bazarr-plugin-sdk`](https://github.com/LavX/bazarr-plugin-sdk) package (Python 3.10+, MIT licensed).

Bazarr+ bundles `bazarr-plugin-sdk` onto every worker's import path, so a plugin does not list it as a runtime dependency. Install it locally only for development, the `bazarr-plugin` CLI, and unit tests:

```bash
pip install bazarr-plugin-sdk
```

To install directly from a GitHub tag instead:

```bash
pip install "git+https://github.com/LavX/bazarr-plugin-sdk@v0.3.0"
```

For the full Python API, wire lifecycle, and conformance helpers, see the SDK documentation:

- [Building Plugins](https://github.com/LavX/bazarr-plugin-sdk/blob/main/docs/BUILDING_PLUGINS.md)
- [UI Bridge Reference](https://github.com/LavX/bazarr-plugin-sdk/blob/main/docs/UI_BRIDGE.md)
- [Publishing and Packaging](https://github.com/LavX/bazarr-plugin-sdk/blob/main/docs/PUBLISHING.md)
- [Stability and Versioning](https://github.com/LavX/bazarr-plugin-sdk/blob/main/docs/STABILITY.md)
- [Manifest JSON Schema (`plugin.schema.json`)](https://github.com/LavX/bazarr-plugin-sdk/blob/main/schemas/plugin.schema.json)

## Plugin Kinds

Bazarr+ defines seven plugin kinds. Every kind attaches and detaches live.

| Kind | `kind_api` | SDK base class | Role |
| --- | --- | --- | --- |
| `subtitle_provider` | `bazarr.subtitle_provider.v1` (legacy schema 1: `bazarr.provider-hub.v1`) | `bazarr_plugin_sdk.subtitle_provider.v1.SubtitleProviderPlugin` (optional on schema 2) | Searches and downloads subtitles in the provider pool and Discover. Schema-1 `provider.json` bundles and optional schema-2 `plugin.json` bundles are both supported. |
| `translator` | `bazarr.translator.v1` | `bazarr_plugin_sdk.translator.v1.TranslatorPlugin` | Translates subtitles and manages translator connections and usage accounting. |
| `transcriber` | `bazarr.transcriber.v1` | `bazarr_plugin_sdk.transcriber.v1.TranscriberPlugin` | Transcribes video audio into subtitles on demand or as a fallback. |
| `service` | `bazarr.service.v1` | Declarative (`service_spec`) or native archive daemon | Runs a shared companion service (for example `flaresolverr.v1` or `ai_harness.v1`) reachable by other plugins through short-lived host leases. |
| `post_processor` | `bazarr.post_processor.v1` | `bazarr_plugin_sdk.post_processor.v1.PostProcessorPlugin` | Transforms subtitle content in memory with optional `dry_run` preview; the host handles atomic file writes and backups. |
| `workflow` | `bazarr.workflow.v1` | `bazarr_plugin_sdk.workflow.v1.WorkflowPlugin` | Coordinates multi-step subtitle pipelines through host capabilities without reading worker-side secrets. |
| `extension` | `bazarr.extension.v1` | `bazarr_plugin_sdk.extension.v1.ExtensionPlugin` | Contributes subtitle or media actions, scheduled tasks, event handlers, inbound webhooks, selectable options, and optional custom UI panels. |

Supported `runtime` (`artifact`, `process`) combinations in schema-2 manifests are:

- `python` + `worker` (default when `runtime` is omitted; stdio framed worker)
- `archive` + `worker` (platform-specific prebuilt worker)
- `archive` + `daemon` (platform-specific prebuilt daemon; requires `binaries` permission and explicit `platforms`)
- `oci` + `daemon` (managed container pinned by multi-arch `index_digest` with declarative `service_spec`; requires `docker` permission)
- `none` + `external` (external integration declaration)

## Zero Trusted-Only Capability Gate

Official plugins from [LavX/bazarr-provider-catalog](https://github.com/LavX/bazarr-provider-catalog) (Subtitle Hub, `/subtitle-hub`) and [LavX/bazarr-plugin-catalog](https://github.com/LavX/bazarr-plugin-catalog) (Plugin Hub, `/plugin-hub`) display the **Official** badge when verified against the offline signing root outside development mode. Community and local plugins cannot shadow built-in provider IDs, official catalog plugin IDs, or reserved Bazarr+ configuration sections.

Bazarr+ does **not** restrict host capabilities or Discover participation to official or trusted plugins. Any installed, active, enabled plugin (official, community catalog, or local `.zip`) may use the host capabilities it explicitly declares in `requires`, as long as it is not revoked, blocked, or removed. Every host call re-checks that state at runtime. Likewise, Discover uses all installed, active, enabled Subtitle Hub providers regardless of source trust.

Available host capabilities:

- `host.media.v1`: resolve and inspect media items, metadata, profiles, and instance IDs.
- `host.subtitles.v1`: read, atomically write, transcribe, translate, run built-in tools, and search subtitles.
- `host.ai_transform.v1`: reuse configured AI translator connections and models without exposing raw credentials. Under a spend cap, local OpenAI-compatible presets reached via Docker Compose or LAN hostnames require `localhost`, `*.localhost`, or an explicit local IP literal (`127.0.0.0/8`, `::1`, link-local, RFC 1918, or RFC 4193 ULA `fc00::/7`) in `base_url` for automatic zero-cost model overrides; otherwise use the configured model with explicit prices (a different override model on a non-local hostname returns unknown pricing).
- `host.plugins.v1`: discover and call other installed, enabled plugins through the host boundary.
- `host.jobs.v1`: enqueue and inspect self-targeted background jobs.
- `host.events.v1`: emit custom namespaced events (`plugin.<plugin_id>.<event_name>`, JSON object payload up to 32 KiB, unique `event_id` per emission so identical events are not coalesced, no self-delivery, max async event hop depth of 2 tracked across `host.jobs.v1`, and pending-queue caps of 32 per plugin and 256 globally returning `rate_limited`, HTTP `429`). Subscribers can listen to the four core events (`subtitle_downloaded`, `subtitle_upgraded`, `media_imported`, `subtitle_missing`) or any valid `plugin.<plugin_id>.<event_name>`.
- `host.translation.v1`: invoke the configured host translation pipeline.
- `host.captcha.v1`: request captcha solving through the host-configured captcha service without exposing credentials.
- URL-leased service capabilities such as `flaresolverr.v1` and `ai_harness.v1`: supplied only for the duration of a call via ephemeral host leases when declared in `requires` (or legacy provider flags).

At runtime, workers receive their granted capabilities via `ctx.granted_capabilities` (a `frozenset[str]`), `ctx.has_capability(name)`, and the bundled SDK version via `ctx.sdk_version`.

Security boundaries apply equally to all sources:

- **Explicit consent and update deltas**: installing or updating presents permissions, fixed outbound origins (`endpoints`), runtime artifacts, and external requirements (including newly added capabilities on upgrade). The request must echo back the matching SHA-256 consent digest.
- **Sandboxing and secret isolation**: workers run under the host's configured sandbox (for example Linux Landlock when enabled). Settings marked `host_only: true` stay inside Bazarr+ and never enter the worker process. When a translator connection is served by a separate extension back end, Bazarr+ withholds the parent engine's secrets (passing at most the connection's own destination-scoped secrets), while still forwarding the parent engine's saved non-secret settings under `config.settings` on translation and transform requests, connection tests, and dynamic option lookups. Do not store sensitive values or internal addresses you want kept private from separately installed extension back ends in non-secret engine fields.
- **Optional lifecycle hooks**: `on_install`, `on_upgrade(from_version, ctx)`, `on_uninstall`, `on_enable`, and `on_disable` are optional no-ops by default and never receive secrets.
- **Manifest and compatibility checks**: every file in `files` is verified by SHA-256 along with `bundle_sha256`. Optional `min_host_version` and `min_sdk_version` semver fields are enforced on install so incompatible releases fail with a clear message.
- **Password confirmation when login is enabled**: when form or basic authentication is configured, actions that install, update, or remove plugins or modify catalog sources require a signed-in user session with recent password confirmation. An API key alone receives HTTP `403` with `code: "confirm_password"` and `auth_type` (`"form"` or `"basic"`).

## Manifest and SDK Features

A schema-2 plugin is described by `plugin.json` at the root of the plugin directory (with `schema_version: 2`). Optional `"$schema"` and `"min_sdk_version"` fields are accepted alongside `"min_host_version"`:

```json
{
  "$schema": "https://raw.githubusercontent.com/LavX/bazarr-plugin-sdk/main/schemas/plugin.schema.json",
  "schema_version": 2,
  "id": "my_extension",
  "kind": "extension",
  "kind_api": "bazarr.extension.v1",
  "name": "My Extension",
  "version": "0.1.0",
  "min_host_version": "2.8.3",
  "min_sdk_version": "0.3.0",
  "entry_module": "my_extension",
  "entry_class": "MyExtension",
  "runtime": { "artifact": "python", "process": "worker" },
  "platforms": ["any"],
  "python_tags": ["py3"],
  "permissions": [],
  "requires": ["host.media.v1", "host.events.v1"],
  "provides": [],
  "endpoints": [],
  "dependencies": { "requirements": [] },
  "files": {},
  "bundle_sha256": ""
}
```

Use `settings` (with `settings_version`) and `settings_page` for a host-rendered declarative settings page, or add a `ui` block for custom sandboxed panels.

Two optional manifest fields wire up cross-plugin consumers without adding plugin-specific core code:

- `requires_provides`: list of capability strings (for example `["my_pipeline.v1"]`) that must be provided by at least one active, enabled plugin when `host.plugins.v1` is bound. Post-download event fan-out also skips subscribers providing any capability listed in the producing provider's `requires_provides` (as well as the provider itself) to prevent loops.
- `requires_option_slot`: lowercase slot identifier (for example `"my_fallback_slot"`) binding the plugin to a generic per-profile `plugin_options` selection in the language profile editor. At least one active option in that slot must exist before `host.plugins.v1` resolves ready, and searches enforce any pinned selection against the caller's `action_id` or `option_id`. Producers contribute choices under `contributions.selectable_options[slot]` and may attach optional display metadata under `contributions.option_slots[slot]` (`{"label", "description"}`); otherwise Bazarr+ derives a title-cased label from the slot key. Reserved JavaScript prototype keys (`constructor`, `__proto__`, and `prototype`) are rejected as slot names.

Legacy schema-1 `host_workflow` manifest mappings (`capabilities.py`, normalizing `host_workflow` to `host.plugins.v1`, `fallback_workflow`, and `workflow.v1`) and the exposed `provider_traits["host_workflow"]` event field (`hooks/events.py`) remain strictly for backward compatibility and are scheduled for removal when schema-1 `host_workflow` support ends. New plugins should declare `requires`, `requires_provides`, and `requires_option_slot` explicitly.

For schema-2 `subtitle_provider` plugins using `SubtitleProviderPlugin`, declare `kind: "subtitle_provider"`, `kind_api: "bazarr.subtitle_provider.v1"`, and `runtime: {"artifact": "python", "process": "worker"}` (or `settings_page` or omit `config_schema`). Schema-1 `provider.json` subtitle providers continue to work unchanged.

Raise `PluginError(code, message, ...)` for predictable HTTP status mapping on plugin endpoints:

| Error code | HTTP status |
| --- | --- |
| `invalid`, `invalid_request`, `invalid_config` | `400` |
| `denied`, `unauthorized`, `forbidden` | `403` |
| `not_found` | `404` |
| `conflict` | `409` |
| `rate_limited` | `429` |
| `cancelled` | `499` |
| `unavailable`, `not_configured`, `dependency_unavailable` | `503` |
| `timeout` | `504` |
| Other unhandled errors | `502` |

## The `bazarr-plugin` CLI

`bazarr-plugin-sdk` 0.3.0 provides a pure-stdlib CLI named `bazarr-plugin` covering the full authoring loop:

```bash
# Scaffold a new plugin (kinds: extension, post_processor, workflow, translator, transcriber, subtitle_provider)
bazarr-plugin init my_extension --kind extension --with-ui

# Compute and write per-file SHA-256 hashes and bundle_sha256 (works for plugin.json and provider.json; add --json for JSON output)
bazarr-plugin hash my_extension --write

# Validate manifest schema, declared files, and hashes (supports --ignore-hashes, --strict-source, and --json)
bazarr-plugin validate my_extension

# Export the draft 2020-12 JSON Schema (add --generate to rebuild instead of reading the packaged copy)
bazarr-plugin schema --output plugin.schema.json

# Build a deterministic .zip archive (optionally refreshing hashes and bundling wheels under wheels/)
bazarr-plugin pack my_extension -o dist/my_extension.zip --update-hashes
```

Test plugins locally before uploading using `LoopbackHost` (in-process), `ProcessHost` (real stdio worker), `default_host_calls()` (stateful in-memory fake host handlers), `recorded_host_calls`, and `run_conformance` from `bazarr_plugin_sdk.testing`.

## Local `.zip` Install and `--replace`

Local archives may be up to 100 MiB and are checked for zip-slip, symlinks, and oversized extraction. You can omit `source` in `plugin.json` for local packages (Bazarr+ treats an omitted source as local, and `bazarr-plugin pack` adds a local source entry automatically).

Install or iterate on a live Bazarr+ instance with `--replace`. Export `BAZARR_API_KEY` (or pass `--api-key-file` or `--api-key-stdin`) instead of putting a raw API key in `--api-key` command-line arguments:

```bash
export BAZARR_API_KEY="..."

# Initial install or same-version in-place replacement (prompts for consent unless --yes is passed;
# pass --update-hashes to refresh before packing)
bazarr-plugin install my_extension \
  --url http://127.0.0.1:6767 \
  --replace

# Watch for file changes and automatically pack and reinstall with --replace (add --once to run a single pass)
bazarr-plugin dev my_extension \
  --url http://127.0.0.1:6767 \
  --yes --interval 1.0
```

> **Note:** When form or basic login is enabled on the target Bazarr+ instance, `POST /api/plugins/installations/local` rejects an API key alone with HTTP `403`, `code: "confirm_password"`, and `auth_type` (`"form"` or `"basic"`). On that refusal, `bazarr-plugin install` and `bazarr-plugin dev` authenticate reactively using the existing `POST /api/system/account` (in `form` mode) and `POST /api/system/account/confirm` endpoints with an in-memory-only cookie jar and retry once. Supply the username with `--username` or `BAZARR_USERNAME` (otherwise read from `GET /api/system/settings` or prompted interactively), and supply the password via `--password-file`, `--password-stdin` (requires `--yes` and cannot be combined with `--api-key-stdin`), `BAZARR_PASSWORD`, or an interactive prompt. There is no raw `--password` CLI flag, cookies and passwords are never written to disk, non-loopback `http://` targets require `--allow-insecure-password` before sending a password, and the CLI never calls `action=logout` on exit because that revokes all active browser sessions.

When `replace=true` is set, Bazarr+ replaces an already installed plugin cleanly in place even when the `version` string is unchanged (re-extracting when `bundle_sha256` differs), while preserving saved user settings and keeping an enabled `subtitle_provider` enabled.

If you prefer calling the HTTP API directly (for example from your own script), send the `X-API-KEY` header (or an authenticated, password-confirmed browser session when login is enabled):

1. Request the consent summary and digest with multipart field `package` (or `file`):
   ```bash
   POST /api/plugins/installations/local/consent
   ```
2. Queue the install with the same archive, the returned `consent` digest, and optional `replace=true`:
   ```bash
   POST /api/plugins/installations/local
   ```
   This returns HTTP `202` with `{"job_id": <id>}`. Poll `GET /api/system/jobs?id=<id>` until `status` is `completed` (or `failed`).
3. To remove a plugin, call `DELETE /api/plugins/installations/<plugin_id>?keep_data=false` (omit or pass `true` to keep saved settings and data) and poll the returned `job_id`.

You can also upload `.zip` packages directly from the **Plugin Hub** (`/plugin-hub`) or **Subtitle Hub** (`/subtitle-hub`) UI.

## Sandboxed UI Bridge

Plugins can ship static UI assets (`.html`, `.js`, `.css`, `.svg`, `.json`, up to 2 MiB per file) under `ui/` inside the bundle. Every served asset must be listed in `files` with its SHA-256 digest and declared through the `ui` block in `plugin.json`:

```json
"ui": {
  "entry": "ui/panel.html",
  "settings_panel": {
    "entry": "ui/settings.html",
    "label": "My Extension",
    "full_bleed": false
  },
  "media_panel": {
    "label": "My Panel",
    "icon": "puzzle",
    "media_types": ["movie", "series", "episode", "sports_event"]
  },
  "pages": [
    {
      "id": "overview",
      "label": "My Page",
      "entry": "ui/page.html",
      "icon": "puzzle",
      "full_bleed": false
    }
  ],
  "widgets": [
    {
      "id": "summary",
      "label": "Summary",
      "entry": "ui/widget.html",
      "size": "half",
      "height": 240
    }
  ]
}
```

- Top-level `ui.entry` is required only when `media_panel` is declared or when a `settings_panel`, `pages`, or `widgets` item omits its own `entry`. Every resolved `entry` must be a relative `ui/*.html` path listed in `files`.
- `settings_panel` loads on `/settings/plugins/<plugin_id>`.
- `media_panel` renders on matching detail pages and row modals (movies, series, episodes, sports leagues, sports events, and media source items). Both the manifest validator (`ui.media_panel.media_types`) and the host endpoints (`GET /api/plugins/media-panels` and `POST /api/plugins/<plugin_id>/media-panel-action`) accept the canonical set `movie`, `series`, `episode`, `source`, `sports`, and `sports_event` (returning `400` for other values such as `source_group`). When no active plugin declares a panel for a view, Bazarr+ renders nothing.
- `pages` declares up to 2 top-level sidebar routes mounted at `/plugins/<plugin_id>/<id>`. Each item requires a unique lowercase slug `id` (1 to 32 characters; `constructor`, `__proto__`, and `prototype` are rejected) and `label` (1 to 48 characters), with optional `entry`, allowlisted `icon` (defaults to `"puzzle"`), and `full_bleed` boolean (defaults to `false`).
- `widgets` declares up to 2 dashboard tiles shown on the home Discover view. Each item requires a unique lowercase slug `id` and `label` (1 to 48 characters), with optional `entry`, `size` (`"half"` or `"full"`, defaults to `"half"`), and integer `height` in pixels (`160` to `480`, defaults to `240`).
- Bazarr+ serves plugin assets at `GET /api/plugins/<plugin_id>/ui/<asset_path>` inside `<iframe sandbox="allow-scripts" referrerPolicy="no-referrer">` with `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, and `Cache-Control: no-store`. `.html` assets include a response-level Content Security Policy with `sandbox allow-scripts; default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'none'; object-src 'none'; frame-src 'none'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'` so direct tab navigation stays sandboxed in an opaque origin. `.svg` assets include `sandbox; script-src 'none'` (without `allow-scripts`). `.js`, `.css`, and `.json` files are served as subresources without `sandbox`. The Bazarr+ SPA shell sets `frame-src 'self'`.
- Because `allow-same-origin` is intentionally omitted, the iframe runs in an opaque origin: do not access `localStorage`, `sessionStorage`, or cookies, and keep JavaScript in external `.js` files (no inline scripts).

Load the host-served bridge helper with a relative path such as `../../_sdk/ui-bridge.v1.js` (from top-level `ui/panel.html`, adjust `../` depth for nested HTML files; relative paths remain valid under a non-root `base_url`) and connect with `await window.BazarrPluginUI.connect(...)`. The bridge script is served at `<base_url>/api/plugins/_sdk/ui-bridge.v1.js` without authentication, matching `<base_url>/api/plugins/<plugin_id>/ui/<asset_path>`, because opaque-origin sandboxed iframes cannot send `X-API-KEY`:

```html
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <script src="../../_sdk/ui-bridge.v1.js" defer></script>
    <script src="./panel.js" defer></script>
  </head>
  <body>
    <div id="app">Loading...</div>
  </body>
</html>
```

```js
const bridge = await window.BazarrPluginUI.connect();
```

Key bridge behavior:

- Sends `bazarr:plugin-ui-ready` once per loaded document (`BazarrPluginUI.connect()` is idempotent and returns the active promise until `destroy()` or handshake timeout) and resolves when the host replies with `bazarr:plugin-init` (the bridge also accepts `bazarr:plugin-ui-init`). The host transfers a `MessagePort` (`event.ports[0]` from a fresh `MessageChannel`) alongside `bazarr:plugin-init`. Note the initial pre-handshake limitation: accepting the first `bazarr:plugin-ui-ready` relies on `event.source === iframe.contentWindow` under the SPA shell's `frame-src 'self'` CSP, so a same-origin replacement document that activates before the initial handshake would receive that initial port; once bound, the transferred `MessagePort` binds the initialized document, and all subsequent RPC, toast, dirty-state, resize, download, theme, and update messages travel strictly over that port (messages sent over `window` before the handshake completes or after binding are ignored). Custom UIs that do not use `bazarr-ui-bridge.v1.js` must likewise send `bazarr:plugin-ui-ready` once, capture `event.ports[0]`, and communicate exclusively over it. The init payload includes `protocolVersion: 1`, `hostVersion` (when set), `sdkVersion`, `pluginId`, `panelKind` (`"settings"`, `"media"`, `"page"`, or `"dashboard_widget"`), `panelId` (for `page` and `dashboard_widget` slots), `target` (for media panels), `config`, `secretsConfigured`, `trusted`, `schema` (for settings when available), and `theme` (`{ colorScheme, vars, tokens }`).
- Any in-iframe navigation (including `location.reload()` or a second `load` event) or duplicate `bazarr:plugin-ui-ready` immediately closes the `MessagePort`, discards in-flight replies, unmounts the iframe, and shows a disconnected alert. Users recover by clicking **Reload panel**, which remounts a fresh iframe and `MessageChannel`. Changing the panel URL or plugin version likewise remounts the iframe cleanly on a new generation.
- Applies `data-color-scheme`, `--bz-*` tokens, and `--*` theme variables onto `document.documentElement` on init and on `bazarr:plugin-theme` updates.
- Exposes `save(config, options?)`, `test(config?)`, `callAction(action, params?, config?)`, `getOptions(field, values?)`, `callPanelAction(action, params?)`, `toast(message, kind?, title?)`, `setDirty(dirty)`, `download(filename, content, mimeType?)` (host-sanitized to `.json`), `onThemeChange(fn)`, `onUpdate(fn)`, and `destroy()`.
- Media panel discovery runs through authenticated `GET /api/plugins/media-panels?media_type=<type>` (returning `{"panels": [...]}` with `plugin_id`, `label`, `icon`, `url`, `media_types`, and `version`). Sidebar pages and dashboard widgets are listed through authenticated `GET /api/plugins/ui-slots` (returning `{"pages": [...], "widgets": [...]}`). Media panel actions post to authenticated `POST /api/plugins/<plugin_id>/media-panel-action` with the target bound by the host component, so an iframe cannot spoof another media item's target: `episode` resolves to `media_type: "episode"`, `sports` remains league-only (`target.entity` defaults to `"league"` and rejects other values with `400`), and `sports_event` rejects any `entity` input field, resolves the event record, and passes canonical `{"media_type": "sports", "entity": "event", "id": ..., "arr_instance_id": ...}` to `run_action` so plugins can pass `target` straight to `host.*` calls. Target-less page and widget actions post to authenticated `POST /api/plugins/<plugin_id>/panel-action` with `{"panel_kind": "page" | "dashboard_widget", "panel_id", "action", "params"}` (explicitly rejecting `target` or unknown keys with `400`, and returning `404` when the slot is not declared). Error responses include both `error` and `code` (for example `invalid_request`, `not_found`, `denied`, or the plugin's `PluginError` code). The backend calls `run_action` synchronously with `{"action", "params", "config"}` (plus `"target"` for media panels; `target` and `params` are optional parameters on `run_action` and are forwarded only if your method accepts them or `**kwargs`), honoring the plugin's declared `network` permission. Because panel actions execute inside the HTTP request with the 60-second `LIGHT_TIMEOUT`, keep them fast and offload long-running work to `host.jobs.v1`.

## Bundling Dependencies and Community Catalogs

### Locking and bundling Python wheels

Declare third-party Python dependencies under `dependencies.requirements` with bare distribution names (no extras, markers, or URLs), exact versions, and `sha256:` wheel hashes. For ABI-specific packages, include hashes across every supported Python ABI (`cp313`, `cp314`, `cp315`, or compatible `abi3`) and target platform (`manylinux2014_x86_64`, `manylinux2014_aarch64`). Do not bundle archive libraries (`py7zz`, `py7zr`, `rarfile`); Bazarr+ extracts subtitle archives on the host.

To ship wheels directly inside a schema-2 bundle (so installs can work without fetching from PyPI), pass `--wheels-dir <dir>` to `bazarr-plugin pack`. Every file under `wheels/` must match a locked dependency name, version, and hash in `dependencies.requirements` and appear in `files` and `bundle_sha256`.

### Hosting a community catalog

Bazarr+ reads community catalogs from public GitHub HTTPS file URLs:

```text
https://github.com/<owner>/<repo>/blob/<branch>/catalog.json
```

(`raw` URLs in the same shape are also accepted.)

- Place schema-1 subtitle providers in the top-level `providers` array (`[{"manifest": {...}}]`). Do not include schema-2 entries in `providers`; the host refuses schema-2 manifests there.
- Place schema-2 plugins (including optional schema-2 `subtitle_provider` plugins) in the top-level `plugins` array (`[{"manifest": {...}}]`).
- Each manifest points `source` at its GitHub repository (`type: "github"`, `repo: "<owner>/<repo>"`, `ref: "<branch>"`, a 40-character hex `commit`, and relative `path`). On refresh, Bazarr+ pins entries to the resolved catalog commit and marks community sources untrusted (no Official badge), while still granting every capability the plugin declares and the user consents to.

Users add a community catalog in **Plugin Hub** (`/plugin-hub`) or **Subtitle Hub** (`/subtitle-hub`), or via API:

```bash
POST /api/plugins/catalog/sources
Content-Type: application/json

{
  "name": "my-community-catalog",
  "url": "https://github.com/<owner>/<repo>/blob/main/catalog.json"
}
```

Official source names are reserved and cannot be reused.
