<p align="center">
  <img src="frontend/public/images/logo128.png" alt="Bazarr+ Logo" width="128">
</p>

# <p align="center">Bazarr+


  <a href="https://ghcr.io/lavx/bazarr"><img src="https://img.shields.io/badge/ghcr.io-lavx%2Fbazarr-blue?style=for-the-badge&logo=docker" alt="Docker"></a>
  <a href="https://github.com/LavX/bazarr/releases/latest"><img src="https://img.shields.io/github/v/release/LavX/bazarr?style=for-the-badge&label=RELEASE" alt="Latest Release"></a>
  <a href="https://github.com/LavX/bazarr/actions/workflows/build-docker.yml"><img src="https://img.shields.io/github/actions/workflow/status/LavX/bazarr/build-docker.yml?style=for-the-badge&label=DOCKER%20BUILD" alt="Docker Build"></a>
  <a href="https://discord.gg/fpp5JXmB8f"><img src="https://img.shields.io/badge/Discord-Join%20Chat-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center">
  <strong>Self-hosted subtitles for movies, TV and sports</strong>
</p>

<p align="center">
  <strong>Works with no library at all.</strong> Search, preview and download subtitles for any film or show with no Sonarr, Radarr or Sportarr connected.<br>
  <strong>Or point it at your stack.</strong> Native <strong>Sonarr</strong>, <strong>Radarr</strong> and <strong>Sportarr</strong> library sources. Native <strong>Plex</strong>, <strong>Jellyfin</strong>, <strong>Emby</strong> and <strong>Silo</strong> refresh.
</p>

<p align="center">
  Provider plugins · subtitle sync · bilingual and trilingual subtitles · AI translation · no tracking
</p>

<p align="center">
  <a href="https://lavx.github.io/bazarr/guides/"><strong>Guides</strong></a> ·
  <a href="https://github.com/LavX/bazarr"><strong>GitHub</strong></a> ·
  <a href="https://github.com/LavX/bazarr/releases/latest"><strong>Releases</strong></a>
</p>

---

<p align="center">
  <a href="screenshot/discover-title-subtitle-search.png"><img src="site/screenshots/github-social-preview.png" alt="Bazarr+ standalone Discover search: subtitles for any film or show, with no library required" width="960"></a>
</p>

## Start here

Choose the path that matches how you watch:

| I want to... | Start with |
|---|---|
| **Find a subtitle for any film or show** | Run Bazarr+ with no library and use [Discover search](https://lavx.github.io/bazarr/guides/getting-started.html#no-library). |
| **Automate an existing media library** | Follow [Getting Started](https://lavx.github.io/bazarr/guides/getting-started.html), then connect any Sonarr, Radarr or Sportarr instances you run. |
| **Move from upstream Bazarr** | Back up `/config` first, then follow the [migration guide](https://lavx.github.io/bazarr/guides/migration.html). |

The fastest new install uses the project installer to write a Docker Compose stack and start it:

```bash
curl -fsSL https://lavx.github.io/bazarr/install.sh | bash
```

[Review the installer and full Docker Compose setup](https://lavx.github.io/bazarr/guides/getting-started.html#one-liner-install) before running it.

---

## What is Bazarr+?

Bazarr+ is a hard fork of [Bazarr](https://github.com/morpheus65535/bazarr) by morpheus65535. It keeps the subtitle management workflow you already know (Sonarr/Radarr integration, language profiles, scheduled searches, scoring) and builds on top of it: an installable provider plugin system, a multi-tenant subtitle API you can hand to other apps, AI translation, combined subtitle output, and a hardened, no-telemetry runtime.

**It no longer needs a library.** Bazarr+ runs as a standalone subtitle aggregator. Discover is the homepage: search any film or show by title or IMDb identity, browse trending titles, digital releases and recent episodes, then search, preview and download a subtitle for it. That works against an empty library, with no Sonarr, Radarr or Sportarr connection at all. Metadata comes from TMDB through the application's own built-in key, so there is nothing to configure before it works, and supplying your own key is an optional override. Where a title does happen to be in your library, Discover says so, and if you run Seerr, Jellyseerr or Overseerr, a title page can request it.

**It also talks to your stack natively.** Sonarr, Radarr and Sportarr feed it a library. Plex, Jellyfin, Emby and Silo get refreshed when a subtitle lands. Those are two different jobs, and [Native integrations](#native-integrations) says which is which.

**The UI is new.** Discover replaced the dashboard as the page you land on, the first-run wizard asks what you want to do rather than assuming Sonarr, and Statistics is a real page under System.

It is a drop-in container replacement for upstream Bazarr. Point it at your existing `/config`, start it, and your media, profiles, and providers carry over. See [Switching from upstream Bazarr?](#switching-from-upstream-bazarr) before you migrate.

Bazarr+ uses its own versioning starting at v2.0.0, unrelated to upstream version numbers.

---

## Switching from upstream Bazarr?

- Migration can be as simple as replacing the container image with `ghcr.io/lavx/bazarr:latest` and starting the container
- Back up your `/config` directory first
- Bazarr+ uses independent versioning starting at v2.0.0, unrelated to upstream version numbers
- Config changes made by Bazarr+ are not backwards-compatible with upstream Bazarr, so switching back requires restoring your backup
- Schema migrations run automatically on first boot; existing settings, profiles, providers, and any shared API token carry over
- Provider Hub is additive. Existing providers keep working, and installed plugin providers attach live and can be enabled under Subtitle Hub > My Providers
- The OpenSubtitles-compatible endpoint is now managed from the Distribution Hub. If you used the old Settings > External Integration page, your shared token is preserved as a Distribution Hub key and that route now redirects to the Distribution Hub
- Recommended: test with a copy of your config before committing to the switch
- See the [migration guide](https://lavx.github.io/bazarr/guides/migration.html) for the full walkthrough

---

## At a Glance

### Native integrations

Bazarr+ integrates natively with seven external applications (plus standalone local media folders), and they do two different jobs. Reading them as one list is the most common way to misconfigure an install.

**Library sources** tell Bazarr+ what media exists. Each kind is multi-instance: register as many servers of it as you run, and every action stays scoped to the instance that owns the item.

| Source | What it brings | Instances |
|--------|----------------|-----------|
| **Sonarr** | Series and episodes | Any number |
| **Radarr** | Movies | Any number |
| **Sportarr** | Sports events | Any number |

Sports is a first-class media type, not a side channel. It shares the subtitle workflows series and movies use: manual search, download, upload, editing, sync, translation, combine, Wanted, History, Excluded and global search.

You need none of the three. With no library source configured at all, Bazarr+ still indexes **local folders** or **Jellyfin**/**Emby** libraries directly as standalone Media Sources under **Settings &gt; Connections**, or runs with no library at all through Discover.

**Media servers** are refresh destinations. When a subtitle lands, Bazarr+ asks the servers that cover that file to rescan it, so the subtitle actually shows up in the player. All four now sit on one multi-instance layer, so two Jellyfin servers or three Embys are fine, and refreshes run on a background worker per server with pending state and retry, so one unreachable server does not hold up the others.

| Server | How it finds the item | Path mappings |
|--------|-----------------------|---------------|
| **Emby** | Provider id, then exact path, then title and year, then a library refresh | Required |
| **Silo** | Exact path, with a library-scan fallback | Required |
| **Jellyfin** | Provider id, then title and year, then its configured libraries | Not needed |
| **Plex** | IMDB guid, then a section update | Not needed |

Emby and Silo are new here. Jellyfin and Plex were single-server and moved onto the same layer.

Two limits worth knowing before you set this up:

- **Silo cannot match on provider identifiers.** Its Jellyfin-compatible API returns items with no `ProviderIds` field, confirmed against Silo 10.12.0, so there is nothing to match against. Silo uses the exact-path rung with a library-scan fallback instead, and Bazarr+ watches that scan to completion, so a Silo refresh is confirmed rather than merely requested.
- **Plex is converged for refreshes only.** Its account panel, OAuth server discovery, webhook and Autopulse helpers still read the single set of Plex settings, so this is not full Plex multi-instance parity.

### Compared with upstream Bazarr

| Feature | Upstream Bazarr | Bazarr+ |
|---------|-----------------|---------|
| **Standalone subtitle aggregator** | Not available | Discover is the homepage and works against an empty library. Search any film or show by title or IMDb identity, browse trending titles, digital releases and recent episodes, then search, preview and download a subtitle, with no Sonarr, Radarr or Sportarr connected. TMDB metadata works out of the box through a built-in key; your own key is an optional override. |
| **Sports as a media type** | Not available | Sportarr joins Sonarr and Radarr as a library instance kind, and Sports gets the same subtitle workflows and views as series and movies. |
| **Media server refresh and Play on** | One Plex and one Jellyfin | Plex, Jellyfin, Emby and Silo on one multi-instance layer, with per-server background workers, retry, **Play on `<Server>`** links and optional Browser URL overrides. |
| **Standalone Media Sources** | Not available | Add local folders or Jellyfin and Emby libraries directly as media sources for Movies, Series and Sports, sharing Wanted, Blacklist, History, Upgrades, Statistics and Subtitle Tools. |
| **Request a title in Seerr** | Not available | A Discover title page can request a title in Seerr, Jellyseerr or Overseerr. Requests are made as the Seerr owner, which auto-approves and dispatches immediately. |
| **Statistics** | A downloads chart under History | Its own page under System with five tabs, Activity, Providers, Quality, Distribution and Translator, driven by one shared row of timeframe, action, provider and language filters. |
| **Multiple Sonarr/Radarr/Sportarr instances** | One Sonarr + one Radarr only | Register any number of Sonarr, Radarr and Sportarr servers and manage them as a single library. Every sync, search, manual search, download, upgrade, blacklist, history, wanted, scan-disk and mass-edit action stays scoped to the instance that owns each item, so colliding upstream IDs across servers never cross-contaminate. Webhooks, SignalR, the cover-image proxy, root folders, path mappings and Plex updates all resolve per instance. First-class PostgreSQL. |
| **Per-instance subtitle settings** | Not available | Each instance can override how subtitles are produced (Subzero mods, custom post-processing, sync engines, keep-lyrics) and carry its own default language profile; settings resolve against the media's owning instance rather than a single global default. |
| **Compressed-archive uploads** | Not available | Drop a `.zip`, `.rar` or `.7z` of subtitles into the upload modal. Archives are expanded in memory (zip-slip-safe, with entry and size caps) and fed into the normal upload flow, with reliable drag-and-drop across the whole show/movie page. |
| **First-run setup wizard** | None (a fresh install lands on the settings page with no guidance) | A guided wizard that asks what you want first: run a library and have subtitles fetched automatically, or find subtitles for anything with no library. The answer filters the steps. Every library step is optional, Sonarr included; media servers, Seerr and the translator key are optional too; only languages and providers are not, and each says why in one line. It resumes cleanly if any provider needs a restart and skips it when plugins attach live. Existing installs are never interrupted. |
| **Plugin Hub and Subtitle Hub** | Not available | Dual-catalog marketplace for installable subtitle providers (`LavX/bazarr-provider-catalog`), translators and services (`LavX/bazarr-plugin-catalog`). Explicit install/update consent dialog, live hot attach and rollback across all three plugin kinds, community GitHub catalogs, local `.zip` installs, Landlock worker sandbox, verified catalog floors and Pages mirror fallback. |
| **Distribution Hub (multi-tenant subtitle API)** | Not available | Multi-tenant control plane for the OpenSubtitles-compatible API. Named API keys, editable tiers, per-window metering and rate limits, per-key provider scoping. Two first-party clients: [Jellyfin plugin](https://github.com/LavX/jellyfin-plugin-bazarr-plus) and [VLSub Bazarr+](https://github.com/LavX/vlsub-bazarr-plus). |
| **Combined subtitles (bilingual / trilingual)** | Not available | Composes existing on-disk subtitles into a single bilingual or trilingual SRT or ASS file, per language profile or on demand. Pure composition, never triggers translation. |
| **Embedded tracks and OCR** | Not available | Embedded text tracks support Extract to file, cleanup tools, Sync, View, Edit, Download and Hide track. PGS and VobSub image tracks support manual local Tesseract OCR (`OCR to text...`, `OCR Image Subtitles` and `Translate from`). |
| **Multi-engine subtitle sync** | Single engine | Multiple sync engines with a side-by-side output comparison before you keep a result. The configured maximum offset is an acceptance threshold for engines that report their offset (ffsubsync and autosubsync; alass reports only success or failure), and a keep-all sync job's outcome names the engines that failed instead of reporting an unqualified success. |
| **Scoring controls** | Fixed scoring | Per-provider score modifiers weight any provider up or down, Provider Hub candidates are scored on their release information, movie edition is preserved in matching, and release-type mismatches trigger a notification. |
| **Jellyfin Library Refresh** | Basic refresh (since upstream v1.6.0) | HTTPS with optional self-signed cert acceptance, per-library overrides, secret redaction, response cap, and a per-instance "Refresh libraries" action |
| **Provider Priority** | [Rejected](https://bazarr.featureupvote.com/suggestions/112323/provider-prioritization) | Dual mode: priority order with early stop, or classic simultaneous |
| **OpenSubtitles.org (native plugin)** | Not available | Subtitle Hub plugin that scrapes in-process via `ai-cloudscraper` with inline Anubis proof-of-work solving; global **FlareSolverr** or managed FlareSolverr container recommended for Cloudflare challenges |
| **In-process AI Translation** | Not available | Built-in OpenRouter, OpenAI-compatible (OpenAI API, LM Studio, Ollama), Gemini, Managed AI Harness (`claude -p`, Codex CLI, OpenCode), seeded Google Translate plugin, legacy Lingarr support, failover back ends, and **Auto Translate** provider, with no sidecar container |
| **API Key Encryption** | Not available | AES-encrypted **at rest** (provider keys, Sonarr/Radarr, media server tokens, AI translation keys, Distribution Hub token) with auto-migration and key rotation |
| **Translate from Missing Menu** | Not available | Action menu on missing subs with source language picker (including PGS/VobSub OCR) |
| **Batch Translation** | Not available | Translate entire series/libraries from Wanted pages |
| **Mass Subtitle Sync** | [Rejected](https://bazarr.featureupvote.com/suggestions/172013/mass-sync-all-subtitles) | Bulk sync from Tasks page or Mass Edit, skips already-synced |
| **Bulk Operations** | One-at-a-time only | 14 batch actions: sync, translate, combine, OCR fixes, common fixes, remove HI, remove tags, fix uppercase, reverse RTL, scan disk, extract embedded tracks, OCR image subtitles, search missing, upgrade (up to 10k items) |
| **Translation Page** | Not available | Top-level Translation page with connections, live model pricing, spending caps, queue activity and token totals |
| **No Tracking** | GA4 + legacy UA phone home to Google | All telemetry removed, nothing phones home |
| **Security Hardening** | MD5, no CSRF/SSRF/rate limiting | PBKDF2 (600k iter), CSRF, SSRF, brute-force, 4 more |
| **Subtitle Editor** | Not available | Full editor with video preview, waveform timeline, AI translation, ffsubsync, 8 format support, 40+ shortcuts |
| **Subtitle Viewer** | Not available | Read-only subtitle preview with SRT/VTT/ASS parsing, cue table, and format detection. Subtitle files can be downloaded one at a time from any subtitle menu, or as a zip per season, per language, or for a whole series or movie. |
| **Audio Language Display** | Not shown in tables | Badges in all table views |
| **Advanced Table Filters** | No filters | Include/exclude audio, missing subtitle, title search |
| **Floating Save + Ctrl+S** | Not available | Sticky save button with 3-option unsaved changes modal |
| **Navy + Amber Theme** | Purple | `#121125` navy to `#fff8e1` cream, amber accents |
| OpenSubtitles.com (API) | Available | Available |
| Docker images | linuxserver.io / hotio | ghcr.io/lavx (self-built, multi-arch) |
| Python runtime | 3.8-3.13 | 3.14 |

---

## Quick Start

**CPU requirement:** on x86-64 hardware the Docker image and a native install need an x86-64-v2 CPU (SSE4.2 and POPCNT, roughly 2009 and later), because numpy 2.4 and newer raise that baseline. On an older x86-64 CPU on Linux, Bazarr+ still starts, logs a warning and leaves ffsubsync and autosubsync out of subtitle synchronization, because they load numpy. ALASS does not use numpy and keeps working, so enable it there. The check reads `/proc/cpuinfo`, so it does not cover Windows or macOS. ARM64 is not affected.

**OCR requirement:** reading PGS or VobSub subtitles into text needs ffmpeg 6.1 or newer and ffprobe. OCR uses ffmpeg's per-frame timestamp log, which is unavailable before 6.1. Each OCR run checks the ffmpeg version before preparing its language pack or rendering images.

### Option 1: Docker Compose (Recommended)

```bash
# Clone with submodules
git clone --recursive https://github.com/LavX/bazarr.git
cd bazarr

# Configure your media paths in docker-compose.yml, then:
docker compose up -d

# Access Bazarr at http://localhost:6767
```

### Option 2: Pull Pre-built Images

```bash
# Pull the Bazarr+ image
docker pull ghcr.io/lavx/bazarr:latest
```

### Option 3: Run without Docker

Requires Python 3.14 and, for building the frontend, the Node.js version pinned in [`frontend/.nvmrc`](frontend/.nvmrc). With nvm, `nvm install` inside `frontend/` picks it up.

```bash
# Clone with submodules
git clone --recursive https://github.com/LavX/bazarr.git
cd bazarr

# Install Python dependencies
pip install -r requirements.txt
# OCR of image-based subtitles needs tesserocr and its cysignals dependency.
# The requirements file installs them only on Linux x86_64 and ARM64 (glibc,
# or musl on x86_64), and pip compiles cysignals on ARM64, which needs a C
# compiler and the Python headers. On macOS 15 or later the file skips them;
# add OCR by hand with `pip install tesserocr==2.11.0` (an Intel Mac compiles
# cysignals too). Where tesserocr has no wheel, for example Alpine on ARM64 or
# 32-bit Raspberry Pi OS on a 64-bit kernel, or where cysignals cannot be
# compiled, pip stops at their lines. Install everything else instead, and
# Bazarr+ runs with OCR unavailable:
#   grep -Ev '^(cysignals|tesserocr)' requirements.txt > /tmp/requirements-no-ocr.txt
#   pip install -r /tmp/requirements-no-ocr.txt
# Only if you use PostgreSQL instead of the default SQLite: its driver is
# kept in a separate file
pip install -r postgres-requirements.txt
# signalrcore over-pins the vulnerable msgpack==1.1.2, so install it with
# --no-deps (its only runtime dep is msgpack, pinned to 1.2.1 above)
pip install --no-deps signalrcore==1.0.2

# Build the frontend (pnpm comes with Node through Corepack: run corepack enable once)
cd frontend && pnpm install --frozen-lockfile && pnpm run build && cd ..

# Run
python3 docker/supervisor.py --config ./data
```

**System dependencies** (install via your package manager):
- `ffmpeg` (subtitle sync, video analysis)
- `mediainfo` (media file metadata)
- `unar` or `unrar` (compressed subtitle extraction). Bazarr+ tries `unrar`,
  then `unar`, then `7z`. `p7zip` alone is often not enough: several
  distributions build 7-Zip without a RAR decoder.
- `postgresql-client` (`pg_dump` and `pg_restore`), only if you use PostgreSQL.
  Backups and restores need them, at the server's major version or newer. See
  [PostgreSQL backups](docs/postgresql-backups.md).

**Notes:**
- The `--config` flag sets where the database, logs, and settings are stored
- The supervisor runs a lightweight aiohttp server on the same port, serving the frontend instantly and proxying API requests to the backend. You get a startup screen with progress stages while the backend initializes, and automatic restart on crashes.
- The supervisor listens on the Port under Settings > General, 6767 unless you change it, and picks up a new port when the supervisor itself restarts. `--port <number>` pins the port and overrides that setting.
- Media paths are configured in the web UI under Settings > Connections. None of that is required to start: with no library connected, Discover still searches and downloads subtitles for any title

---

### Screenshots

New in v2.7.0. Discover is the page Bazarr+ opens on, and the second shot is the whole argument of this release: a subtitle search running against a title that is not in the library, on an install that needs no library at all.

| Discover as the homepage | Subtitle search for a title you do not have |
|:---:|:---:|
| ![Discover](screenshot/discover-home.png "Discover as the homepage, with the library banner, the Still missing queue and Recently fetched") | ![Discover subtitle search](screenshot/discover-title-subtitle-search.png "A Discover title page marked Not in your library, listing subtitle results from several providers with preview and download on each") |

| Every integration on one page | Sport as a media type of its own |
|:---:|:---:|
| ![Connections](screenshot/connections-instances.png "The Connections settings page with tabs for Sonarr, Radarr, Sportarr, Plex, Jellyfin, Emby, Silo and Seerr") | ![Sports](screenshot/sports-events.png "A motorsport league page listing events grouped by season with their subtitle languages") |

| Statistics under System |
|:---:|
| ![Statistics](screenshot/statistics-activity.png "The Statistics page on its Activity tab with a per-day download chart") |

Earlier releases:

| Series with batch actions | Mass translate dialog |
|:---:|:---:|
| ![Series Batch Actions](screenshot/series-batch-actions.png "Series list with batch toolbar and subtitle tools") | ![Mass Translate](screenshot/mass-translate.png "Mass translate dialog with model and language selection") |

| Series detail with fanart | Subtitle viewer |
|:---:|:---:|
| ![Series Detail](screenshot/series-detail.png "Series detail page with fanart bleed and episode list") | ![Subtitle Viewer](screenshot/subtitle-viewer.png "Read-only subtitle viewer with cue table") |

| Legacy AI Translator settings (moved to top-level **Translation** in v2.8.0) |
|:---:|
| ![Legacy Translator Settings](screenshot/translator-settings-v2.png "Legacy v2.7 AI Translator settings view; v2.8.0 moves translation to the top-level Translation page") |

---

<details>
<summary><strong>Feature Details</strong></summary>

### Discover: Standalone Subtitle Aggregator
Discover is the page Bazarr+ lands on, and it does not need a library. Search any film or show by title or IMDb identity, browse trending titles, digital releases and recent episodes, then search, preview and download a subtitle for the title you picked. An install with no Sonarr, Radarr or Sportarr connection works this way from first boot.

- **No key to obtain**: metadata comes from TMDB through the application's own built-in key, so Discover works with nothing configured. Supplying your own TMDB key is an optional override
- **Browsing costs nothing at a provider**: browsing and refreshing never contact subtitle providers. Provider work happens only when you run an explicit search, which then shows per-provider progress and separates providers that cannot serve this request from providers that are unavailable
- **Preview before you commit**: a formatted preview opens beneath the selected result, and download is a single fetch on that exact row
- **Your library, where there is one**: Discover optionally matches a title against a copy in the local library. Where an install has a library, the page opens with a hero over the fanart of the most recent fetch, a "Still missing" queue grouped per library, and a "Needs attention" panel surfacing throttled providers, disconnected library sync and unreachable root folders. Where there is none, the global half is the whole page
- **Request in Seerr**: if you run Seerr, Jellyseerr or Overseerr, a title page can request the title, with a season picker for shows. Requests are made as the Seerr owner, which auto-approves and dispatches immediately, and the page says so next to the action

### Sports and Sportarr
Sportarr is a library instance kind alongside Sonarr and Radarr, and Sports is a first-class media type rather than a parallel implementation beside series and movies. It uses the shared subtitle workflows and views: manual search and download, uploads, subtitle editing and promotion, synchronization, translation, combine, scheduled work, Wanted, History, Excluded, global search and library actions. Settings support global defaults and per-instance overrides, and the owning instance is preserved throughout, including through asynchronous work, file access, history and provider callbacks.

### Media Server Refresh: Emby, Silo, Jellyfin and Plex
When a subtitle is downloaded or uploaded, Bazarr+ asks every enabled media server that covers that file to rescan the item, so the subtitle actually appears in the server. All four kinds sit on one multi-instance layer, so you can register several Emby, Silo, Jellyfin or Plex servers and they each keep their own enabled state, URL, encrypted API key, TLS verification, path mappings, library choices, pending targets, status and retry action. Refreshes run on a background worker per server, so one unreachable server does not block the others. Everything lives under Settings > Connections as named instance cards with per-instance enable, Test, Edit, Delete and Retry pending.

- **Resolution ladder**: a refresh target is resolved by walking a ladder and stopping at the first rung the server's adapter supports and resolves. Emby walks provider id, exact path, title and year, then a library refresh. Jellyfin walks provider id, title and year, then its configured libraries. Plex walks the IMDB guid, then a section update
- **Path mappings where they are needed, and only there**: Emby and Silo declare the exact-path rung and need mappings. Jellyfin and Plex do not declare it and have never needed them, and that requirement is now a consequence of the declared capability rather than a convention
- **Silo's ceiling is measured**: Silo's Jellyfin-compatible API returns items with no `ProviderIds` field, confirmed against Silo 10.12.0, so neither identity rung has anything to match on. Silo uses exact path with a library-scan fallback, and Bazarr+ observes the scan to completion, so a Silo refresh is confirmed rather than merely requested
- **Plex, for refreshes only**: Plex refreshes go through the instance row, but its account panel, OAuth server discovery, webhook and Autopulse helpers still read the single set of Plex settings. Opening the Plex tab no longer re-tests your servers and writes a new pick back to configuration as a side effect; listing is read-only, and the stored connection changes when you pick a server or sign in
- **Refresh libraries on demand**: every kind that declares the library rung gets a per-instance "Refresh libraries" action, scoped the way that kind scopes: chosen libraries for Jellyfin and Plex, mapping library ids for Silo, mapped roots for Emby

### Jellyfin Hardening
The base Jellyfin integration shipped upstream in v1.6.0; Bazarr+ carried it earlier (cherry-picked from upstream's `development` before that release). Bazarr+ adds the polish: an explicit `verify_ssl` toggle so HTTPS Jellyfin instances with self-signed certs work, humanised empty/loading/error states in the LibrarySelector, Atmospheric Dark conventions on the Settings page, and a hardening pass: API keys kept out of URL strings (header only), secret redaction in logs, response cap to prevent runaway downloads, ID validation on incoming `ProviderIds`, and streamed responses closed on read failure.

This pairs with the Distribution Hub to make the Bazarr+ and Jellyfin loop symmetric: library refresh is Bazarr+ to Jellyfin (push); the Distribution Hub API is Jellyfin to Bazarr+ (pull).

### Statistics
Statistics is a page of its own at `/system/statistics`, first in the System submenu. `GET /api/history/metrics` aggregates all three history tables (series, movies, sports) in SQL over the same timeframe, action, provider and language filters, and the filter row sits on the page so narrowing to one provider survives a tab switch. Five tabs, each plotting something:

- **Activity**: the daily download chart, plus total with media split, per-day average, busiest day, and the share that arrived without a manual search
- **Providers**: downloads per provider, mean match quality, and blacklist rate, so a provider high on both is visible as the one to turn off
- **Quality**: match-score distribution, languages counted with `:hi` and `:forced` separately, and how each subtitle arrived
- **Distribution** and **Translator**: the existing panels, reused rather than copied

Scores are normalised per media type before averaging, because episodes score out of 360 and movies out of 180. Panels reading from bounded sources say what the data cannot say: a capped deque of ten renders as "10+" and is labelled recent rather than total, expired provider throttles are current state and never a rate, and a null duration renders as a dash rather than `0ms`.

### Multiple Sonarr/Radarr Instances
The OpenSubtitles era of Bazarr+ assumed one Sonarr and one Radarr. Bazarr+ removes that assumption: register multiple Sonarr and Radarr servers in a single Bazarr+ and treat them as one library, while every action stays scoped to the instance that actually owns each item. Single-instance setups keep working exactly as before; multi-instance is purely additive.

- **Owned, not guessed**: items are addressed by their owning instance, not by an upstream id that two servers might both use, so colliding IDs across servers never cross-contaminate
- **Scoped end to end**: sync, search, manual search, download, upgrade, blacklist (add and remove), history, wanted, scan-disk and mass-edit all route to the correct instance
- **Per-instance routing for the whole stack**: webhooks for Sonarr, Radarr and Plex resolve per instance (with a configurable webhook URL per instance), SignalR maintains a client per server on its own connection, and the cover-image proxy, root folders and path mappings are each resolved against the owning instance
- **Plex fanout**: Plex library updates can fan out to every configured server
- **One Connections page**: Sonarr, Radarr, Sportarr, Plex, Jellyfin, Emby, Silo and Seerr live together under a single tabbed Settings > Connections page, mirroring the Subtitle Hub layout
- **First-class PostgreSQL**: the schema, backfill, and a native Postgres cutover path are all covered and tested

### Per-Instance Subtitle Settings
Each instance can override how subtitles are produced, and Bazarr+ resolves the right settings against the media's owning instance rather than a single global default. Overrides cover Subzero modifications threaded through the download path, custom post-processing on downloads and on manual uploads, audio synchronization (subsync) engines and options, and the keep-lyrics behavior honored in the apply-mods action. A dedicated per-instance Subtitle settings UI exposes all of it.

### Compressed-Archive Subtitle Uploads
Drop a `.zip`, `.rar` or `.7z` of subtitles into the upload modal and Bazarr+ expands it in memory (zip-slip-safe, with entry and size caps) before feeding the contents into the normal upload flow. Drag-and-drop is reliable inside the upload modal and across the whole show/movie page: manual episode picks are preserved and the modal no longer closes mid-extraction.

### First-Run Setup Wizard
A fresh install used to drop you on the General settings page with no direction. Now a guided, full-screen wizard at `/setup` opens with a question instead of a form: run Sonarr, Radarr or Sportarr and have subtitles fetched automatically, or find subtitles for anything with no library. The answer filters the step rail and nothing else, it is wizard-local with no backend setting written, and either answer can be changed later in Settings. It never auto-triggers for an install that already has any configuration.

- **Every library step is optional, Sonarr included**: the wizard was written when Bazarr+ could do nothing without Sonarr, and it registered Sonarr as required behind a "Skip for now" button that promised a return it never made. Media servers, Seerr and a translator key are optional steps too. Only languages and providers are not, and each says why in one line: nothing to fetch without a language, nothing to fetch from without a provider.
- **One way to skip**: the wizard shell owns skippability, so there is one control and one label everywhere, and the Providers step can be skipped even when the catalog is unreachable.
- **Every provider you picked is installed**: picking several providers used to install only the first, silently. Each selection is attempted now, per-provider outcomes are rendered with the backend's own failure message, and the failed subset is retryable in place without re-installing what worked.
- **Resilient provider install flow**: each selection in the wizard installs and attaches live, with per-provider failure reporting and retry in place without re-installing what worked, plus countdown/reload handling if a restart is triggered.
- **Just the essentials**: the configure step shows only the credentials a provider needs to start working; the full set of advanced options stays in Subtitle Hub > My Providers.
- **Out of your way**: it marks setup complete on finish or skip, so it never appears again, and the upgrade "What's New" dialog stays out of the wizard's way. A reader who chose the no-library path lands on Discover.

### Plugin Hub and Subtitle Hub
Bazarr+ turns subtitle providers, translators and auxiliary services into installable plugins. Subtitle providers live in **Subtitle Hub** (`/subtitle-hub`, with My Providers, Marketplace, Updates and Activity tabs), while translator engines and services are managed in the top-level **Plugin Hub** (`/plugin-hub`).

Subtitle Hub supports the official [LavX/bazarr-provider-catalog](https://github.com/LavX/bazarr-provider-catalog) source, and Plugin Hub supports the official [LavX/bazarr-plugin-catalog](https://github.com/LavX/bazarr-plugin-catalog) source, each alongside custom GitHub catalog sources for community addons. Each catalog repository includes SDK tooling for authors.

- **Marketplace install flow and consent**: browse cards, filter by source, see trust labels, and review declared permissions, network endpoints, binaries, dependency closures and cost caps in a shared consent dialog (with password confirmation) before installing, updating or rolling back
- **Hot attach and rollback across all plugin kinds**: subtitle providers, translators, and services attach, update, turn off, remove, and roll back live without restarting Bazarr+, with a restart only as a fallback when live detach fails or active release data needs a clean handover
- **Built-in replacement**: a trusted official provider catalog entry can reuse a built-in provider id and replace the shipped version, collapsing the built-in and its catalog mirror into a single provider card. Untrusted catalogs can never shadow a built-in
- **Offline floors and mirror fallback**: the image carries pinned official catalog floors for both catalogs for offline seeding, and falls back to the verified GitHub Pages mirrors if raw GitHub fetches fail
- **Local package installs and community catalogs**: add custom GitHub catalog sources or upload a `.zip` package (up to 100 MiB) from the Marketplace in either hub. Packages are extracted (zip-slip and zip-bomb guarded), manifest-validated, hash-verified, built into a venv, and smoke-tested, with stored plugin configuration and private release data isolated whenever ownership changes. Local installs are always untrusted, never shadow a built-in, and are never overwritten by a catalog update
- **Safety boundary**: subtitle provider plugins run inside a default-on Landlock worker sandbox with expandable scope details on **System > Status**; bundles are hash-checked, dependencies are exact and hash-pinned, files are fetched from pinned GitHub commits, revoked releases are held back, and imports are worker-validated before activation
- **Isolated shared environments and repair**: plugin dependencies install into deduplicated shared virtual environments instead of the app-wide runtime, with a one-click **Repair** action if an environment goes missing
- **Activity log**: catalog refreshes, installs, updates, rollbacks, tests, repairs, and removals, durations, target identities, version changes, and errors are visible to operators
- **Author SDKs**: both catalog repositories include `sdk` tooling (`python3 -B -m sdk validate`, `python3 -B -m sdk build-catalog`, `python3 -B -m sdk hash providers/<id>`, `python3 -B -m sdk smoke-test`, `python3 scripts/expand_wheel_hashes.py --strict`, and `python3 -B -m unittest discover -s tests`)

### Distribution Hub
Bazarr+ exposes an OpenSubtitles-compatible REST API (`/api/v1`) so external clients can query your Bazarr+ instance as a federated subtitle service. The Distribution Hub is the top-level menu where you manage that API as a multi-tenant control plane. Two first-party clients pair with it: a [Jellyfin 10.11+ subtitle plugin](https://github.com/LavX/jellyfin-plugin-bazarr-plus) and a [VLC 3.0+ Lua extension (VLSub Bazarr+)](https://github.com/LavX/vlsub-bazarr-plus).

- **Named API keys**: issue per-client keys from the API Keys tab. The token is shown once at creation, then only the hash is stored. Rotate, disable, or delete keys at any time
- **Tiers and metering**: assign editable preset tiers (0 means unlimited for that window) or set custom hourly, daily, weekly, and monthly limits per key. Usage is metered per window; over-limit search returns 429 and download returns 406. Metering is best-effort and never fails a subtitle request with a 500
- **Per-key provider scoping**: each key carries an allowed and excluded provider list, so different clients reach different subsets of your providers. A reserved `local` name controls access to on-disk subtitles. A per-request `only_providers` allow-list can narrow a key's grant but never widen it
- **Provider fanout**: search runs your enabled providers in parallel via a dedicated bounded thread pool with dogpile coalescing
- **JWT auth**: short-lived bearer tokens bound to their issuing key, with sliding-window rate limiting and immediate revocation on logout
- **Signed stream tokens**: downloads return HMAC-signed stream URLs that expire after a short TTL (5 minutes by default); raw provider URLs are never exposed. A stream URL is a bearer link that is not consumed on use: anyone holding it can fetch the subtitle again until it expires, though it can stop working sooner when the search result behind it expires or Bazarr+ restarts. Logging out or rotating, disabling or deleting a key does not revoke a link already issued; regenerating the Hub secrets or disabling the Hub stops it working
- **SSRF guard with DNS rebinding protection**: every outbound URL the API touches blocks loopback, RFC1918, link-local, and any IP that fails revalidation post-DNS resolution
- **TVDB v4 + OMDB enrichment**: given an IMDB id, the layer hydrates season/episode and TVDB series id so providers that key on TVDB just work; the OMDB refiner (broken since the Python 3 migration upstream) is revived
- **Usage UI**: Overview cards and a 30-day usage chart, a per-key usage tooltip, and an idempotent legacy seed that preserves your existing shared token as an unlimited default key so older clients keep working

The Distribution Hub replaces the old Settings > External Integration page. `/settings/external` now redirects to `/distribution-hub`, and your previous shared token is recoverable from the default key's "Reveal token" action.

### API Key Encryption at Rest
Every sensitive credential Bazarr+ stores on disk is AES-encrypted under a per-instance master key. Protected fields include all provider API keys, Sonarr/Radarr/Sportarr keys, media server tokens (Plex, Jellyfin, Emby, Silo), AI translation connection keys, and the Distribution Hub admin token. The settings API masks `SYSTEM_SECRETS` in `/api/system/settings` responses so the frontend never sees raw secrets, only a sentinel. The auth password hash is never returned to the UI.

A central `secret_store` module owns crypto: every sensitive field is registered up front (no field is encrypted by accident, no field is left in cleartext by accident). On first boot after upgrade, Bazarr+ auto-migrates existing cleartext values into the encrypted store. Key rotation is supported with end-to-end tests covering rotation, masking, migration, decrypt-on-read, encrypt-on-write, force-migrate, and the supervisor's index.html injection path.

Logs and job text are scrubbed for credentials too. Bearer tokens, Google and OpenRouter API keys and ciphertext are masked by their shape. A configured secret of six characters or more is masked wherever its exact value appears. A shorter one is masked only where it stands as a whole token: in a key=value pair, a JSON or YAML value, a query parameter, an Authorization header, a quoted string or the user and password of a URL. Ordinary words that contain the same letters are left alone, so a very short secret can still show up in prose that does not name it. A short value is not masked when a `:` or `.` follows it and then a word character (`abc.example`, `10:30:45`), when a `-`, `*`, `~` or a backtick follows it, or when it is a key in a URL path segment (`/abc/path`). Longer passwords are safer for the proxy, PostgreSQL and provider logins.

### OpenSubtitles.org (Native Subtitle Hub Plugin)
OpenSubtitles.org shut down their XML-RPC API for all third-party apps, VIP included. Since v2.4, OpenSubtitles.org is a native Subtitle Hub plugin. Install "OpenSubtitles.org" from the Subtitle Hub Marketplace and it scrapes the site in-process using `ai-cloudscraper`, solving the Anubis proof-of-work challenge inline. There is no separate microservice or sidecar container anymore. No API key or VIP subscription needed.

FlareSolverr is strongly recommended. Configure a shared FlareSolverr address once under **Subtitle Hub > My Providers > FlareSolverr > FlareSolverr address** (or `FLARESOLVERR_URL`), or install the **FlareSolverr** managed container service in **Plugin Hub** (`BAZARR_MANAGED_CONTAINERS=true` with Docker access, see [Managed Services](docs/managed-services.md)). Bazarr+ automatically supplies FlareSolverr leases across all nine FlareSolverr-capable official providers and any third-party provider declaring `flaresolverr.v1` in three-tier precedence (per-provider `flaresolverr_url` override > global external URL > managed lease). Use `http://flaresolverr:8191/v1` when Bazarr+ and FlareSolverr share a Docker network, or `http://localhost:8191/v1` with host networking.

### Provider Priority
Upstream Bazarr queries all subtitle providers simultaneously and picks the highest-scored result. There's no way to prefer one provider over another. This has been [requested for years](https://bazarr.featureupvote.com/suggestions/112323/provider-prioritization), but upstream rejected it as "won't happen," calling it a "major rework" that "would take months of development."

Bazarr+ solves it with a **Provider Priority toggle** in Subtitle Hub > My Providers. When enabled, providers are queried sequentially in the order you've arranged them. If a provider returns subtitles meeting the minimum score, Bazarr+ stops searching and uses those results. Your preferred providers (curated community sites, specialized language sources) always get first shot. When disabled, the original behavior is preserved: all providers queried simultaneously, best score wins.

### In-Process AI Subtitle Translation
Bazarr+ v2.8 runs subtitle translation directly in-process on the top-level **Translation** page (`/translation`, with Activity, Engine, and Defaults tabs), with no separate sidecar container needed (`translator.runtime_v2` defaults to `true`, with a `translator.runtime_v2: false` fallback in `config.yaml` kept through v2.8.0). Supported backends include **OpenRouter**, **OpenAI-compatible** endpoints (presets for OpenAI API, LM Studio, Ollama and custom URLs), **Gemini**, **CLI AI Harnesses** (`claude -p`, Codex CLI, OpenCode via Managed Services or `AI_HARNESS_URL`), the seeded **Google Translate** plugin, and legacy **Lingarr** setups. Features include:
- **Built-in Auto Translate provider**: place **Auto Translate** (`autotranslate`) ahead of lower-quality providers in **Subtitle Hub > My Providers** to automatically translate an existing external or embedded text track on demand through your active Translation failover order and spending limits
- **Translate from the subtitle action menu**: click (...) on a missing subtitle row and pick an existing text or PGS/VobSub source track to translate from
- **Batch translation** for entire series, movie and sports libraries from the Wanted pages
- **Translation workspace**: configure failover back ends in priority order, inspect the live model catalog or enter a custom model ID, tune temperature, reasoning and provider routing, set monthly and per-job spending caps, preserve SRT inline markup, track live tokens/s telemetry and costs, and inspect **System > Statistics > Translator**
- **Waiting window (`min_source_wait_minutes`)**: optionally delay automatic translation under **Translation > Defaults** so normal provider downloads get first shot
- **Auto disk scan** triggers Sonarr/Radarr to rescan after translation completes

### Combined Subtitles (Bilingual / Trilingual)
Combine existing on-disk subtitles into a single bilingual or trilingual file. This is pure composition of subtitles already on disk: it never triggers translation, and it is skipped silently if the source languages are not all present.

- **Per profile or on demand**: set a combine rule on a language profile to build combined output automatically after processing, or trigger it from a movie, episode, or series detail page
- **SRT or ASS output**: ASS supports Bottom, Top, and Middle positioning for stacked tracks
- **Index-based alignment**: detects sibling, offset, and overlap relationships between the source cues
- **Source priority**: plain over hearing-impaired over forced
- **Per-row controls**: a combined-output badge plus Rebuild, View, and Delete actions; mass-combine actions on the Movies and Series list pages

### Embedded Tracks and Local OCR
Embedded (in-container) subtitle tracks are indexed with their codec and score at 100% source quality.

- **Extract and tools on text tracks**: extract tracks to SRT beside the video, run Sync, Change Frame Rate, Adjust Times, cleanup tools, Add Color, Edit, View, Download or Hide track directly from the embedded row
- **Manual Tesseract OCR on PGS and VobSub**: convert image-based PGS and VobSub tracks to SRT via **OCR to text...**, the **OCR Image Subtitles** batch action, or **Translate from** on movies and episodes using local `tesserocr` (`ffmpeg >= 6.1` required, language packs fetched on first use from `tessdata_fast` 4.1.0 into `{config}/tessdata` with SHA-256 verification and manual offline placement supported)
- **Clean source list**: sync and combined outputs are kept out of the translate-from source list

### Standalone Media Sources and Play on Media Server
- **Media Sources**: add local folders or Jellyfin and Emby libraries directly under **Settings > Connections** as standalone sources for Movies, Series and Sports, sharing Wanted, Blacklist, History, Upgrades, Statistics, Subtitle Tools and the Subtitle Editor without needing Sonarr, Radarr or Sportarr
- **Play on a media server**: owned movies, series, episodes, sports events and History rows include a **Play on `<Server>`** action, with optional per-destination **Browser URL** overrides under **Settings > Connections**

### Multi-Engine Subtitle Sync
Subtitle synchronization can run through more than one engine. Run a sync from the editor or the mass-sync form, pick an engine, and compare results before keeping one.

- **Side-by-side comparison**: a compare view shows the produced output against the original so you can verify timing before saving
- **Acceptance threshold**: the configured maximum offset is enforced as an acceptance threshold for engines that report their offset (ffsubsync and autosubsync), so a result outside your tolerance is rejected rather than written; alass reports only success or failure and cannot be held to it
- **Explicit failures**: editor sync fails clearly when no output is produced instead of silently keeping the original, and a keep-all sync job's outcome names the engines that failed rather than reporting an unqualified success (overwrite mode stops at the first success, so the engines behind it never run; mass batch operations track per-item success only)
- **Indexed outputs**: sync outputs are indexed alongside combined outputs in movies and series

### Subtitle Editor
A full browser-based subtitle editor accessible from the subtitle action menu. No desktop software needed.

![Subtitle editor](screenshot/subtitle-editor.png "The subtitle editor: cue list with gap detection at the left, the film playing with the current line burned over it at the right, and the waveform beneath with every cue drawn as a block")

The film plays against the cue list, the current line is editable beside it, and the waveform beneath draws every cue as a block so a mistimed line is visible before you hear it.

| Keyboard shortcuts | AI Translate with reference |
|:---:|:---:|
| ![Shortcuts](screenshot/editor-shortcuts.png) | ![Translate](screenshot/editor-translate.png) |

- **Video preview** with direct play, remux, or transcode fallback. Audio track switching, seekbar, playback speed, subtitle overlay
- **Waveform timeline** with draggable/resizable cue regions, click-to-seek, audio track-aware peaks
- **Editable cue table** with inline timing (scroll-wheel adjust), CPS and line-length indicators, quality markers, gap detection, bookmarks
- **AI translation** with source toggle (reference/editor cues), reference subtitle loading from disk or file import, per-line AI translate button
- **ffsubsync integration** with VAD selection, Golden-Section Search, framerate options, progress tracking in Jobs Manager
- **Text styling** buttons (italic, bold, underline, symbols) with Ctrl+I/B/U shortcuts. CPS and line length strip HTML tags
- **QC panel** with configurable presets for overlap, gap, CPS, line length, and duration checks
- **Search and Replace** with regex support across all cues
- **Timing tools**: shift all cues, linear correction (two-point fit), nudge shortcuts
- **Undo/redo** with full operation history, auto-sort by start time
- **Auto-save** to localStorage on every change (2s debounce), recovery banner on reload
- **Subtitle language switcher** in breadcrumb for quick navigation between languages
- **Format support**: SRT, VTT, ASS/SSA, SUB (MicroDVD), SMI, MPL, TXT
- **40+ keyboard shortcuts** (press `?` to see the full sheet)
- **474 tests** (424 frontend + 50 backend)

### Subtitle Viewer
Read-only subtitle preview accessible from the subtitle action menu. Supports SRT, VTT, and ASS/SSA formats with automatic format detection. Shows a cue table with timestamps and text, file size, and format badge. Useful for quickly checking subtitle content and timing. When you do want the files, every subtitle menu has a Download action, and the series and movie pages can produce a zip of everything on disk, filtered by season and language.

### Mass Subtitle Sync
Upstream lets you sync subtitles one at a time, or per-series via Mass Edit. But there's no way to sync your entire library at once. This has been [requested for years](https://bazarr.featureupvote.com/suggestions/172013/mass-sync-all-subtitles), but upstream rejected it as "won't happen," saying "Bazarr isn't a batch tool."

Bazarr+ adds two entry points for bulk sync:
- **System Tasks page**: a "Mass Sync All Subtitles" task with a Run button that syncs every subtitle in your library
- **Mass Edit pages**: a "Sync Subtitles" button for both Movies and Series editors, so you can select specific items and sync their subtitles in bulk

Both use the existing ffsubsync engine. Already-synced subtitles are skipped by default (with a force re-sync option). Configurable max offset, Golden-Section Search, and framerate correction settings.

### Bulk Operations
Select multiple movies or series from the library pages and apply operations in batch. Available from the toolbar that appears when items are selected, or from the System Tasks page for library-wide runs. Confirmation is required for operations on 100+ items. Up to 10,000 items per batch.

**Subtitle modifications** (applied to all existing subtitles of selected items):
- **Sync**: align subtitle timing to audio using ffsubsync, with configurable max offset (1-600s), Golden-Section Search, framerate correction, and force re-sync
- **OCR Fixes**: correct common optical character recognition errors
- **Common Fixes**: apply standard subtitle formatting and whitespace corrections
- **Remove Hearing Impaired**: strip `[music]`, `(doorbell rings)`, and similar HI annotations
- **Remove Style Tags**: remove `<i>`, `<b>`, `<font>` and other formatting tags
- **Fix Uppercase**: convert ALL CAPS subtitles to proper case
- **Reverse RTL**: fix right-to-left punctuation for Arabic, Hebrew, and similar languages
- **Translate**: batch translate subtitles using any configured translator engine or failover back end (OpenRouter, OpenAI-compatible/LM Studio/Ollama, Gemini, CLI AI Harnesses, seeded Google Translate, or legacy Lingarr)
- **Combine**: build combined bilingual or trilingual subtitles across selected items

**Media operations** (search, extraction and scan actions for selected items):
- **Scan Disk**: rescan selected items for on-disk subtitle files
- **Extract Embedded Tracks**: extract uncovered embedded text and image tracks beside the video or in the subtitle folder
- **OCR Image Subtitles**: read PGS or VobSub tracks into SRT subtitles locally using Tesseract
- **Search Missing**: search all configured providers for missing subtitles
- **Upgrade**: replace low-scoring subtitles with better matches from providers

**Profile management:**
- **Bulk profile assignment**: select multiple movies or series and assign a language profile to all of them at once

### Smaller UI Differences from Upstream
- **Table filters** on Wanted and Library pages: include/exclude audio language (multi-select), missing subtitle language filter, title search, and tags from configured Sonarr, Radarr, or Sportarr instances. The tags filter remains available when no tags are configured. Active filters appear as chips in a collapsible filter panel.
- **Floating save button** with Ctrl+S/Cmd+S keyboard shortcut, visible only when settings have unsaved changes
- **Three-button unsaved changes modal**: Save & Leave, Discard, or Keep Editing (upstream only has Leave/Stay)
- **Navy + amber dark theme**: custom color palette from `#121125` (navy black) to `#fff8e1` (cream), with amber brand accents (`#e68a00` to `#b36b00`)
- **Audio language display** as blue badges in all table views

### No Tracking / No Telemetry
Upstream Bazarr ships two analytics systems that phone home to Google: a GA4 property (`G-3820T18GE3`) in `bazarr/utilities/analytics.py` that reports your Bazarr version, Python version, Sonarr/Radarr versions, OS, subtitle provider usage, every download action, and languages searched, plus a legacy Universal Analytics tracker (`UA-86466078-1`) in the SubZero library dependency. Bazarr+ has removed both entirely. No usage data leaves your server.

### Security Hardening
8 areas upstream doesn't address:
- **Password hashing**: PBKDF2-SHA256 with 600,000 iterations and 16-byte random salt (upstream uses plain MD5)
- **CSRF protection**: cryptographic state tokens (`secrets.token_urlsafe(32)`) on Plex OAuth with timing-safe validation
- **SSRF blocking**: DNS pinning with IP validation, blocks loopback and link-local addresses, fails closed
- **Brute-force protection**: 5 failed attempts trigger 300-second lockout per IP, tracks up to 10,000 IPs with thread-safe OrderedDict
- **Shell injection**: replaced naive character escaping with `shlex.quote()` (POSIX) and `subprocess.list2cmdline()` (Windows)
- **Filesystem sandboxing**: blocks `/proc`, `/sys`, `/dev`, `/etc`, `/root`, `/tmp` and 4 others from the filesystem browser, resolves symlinks
- **eval() removal**: replaced `eval()` in throttled provider cache with `json.loads()` to prevent arbitrary code execution
- **API key comparison**: `hmac.compare_digest()` for constant-time comparison (upstream uses Python `in` operator, which is timing-dependent)

### Python 3.14
Dockerfile uses `python:3.14-slim-trixie`. Upstream supports Python 3.8-3.13 and relies on third-party Docker images (LinuxServer.io, hotio). Bazarr+ builds and publishes its own multi-arch image to GHCR.

</details>


<details>
<summary><strong>Installation and Configuration</strong></summary>

### Docker Compose Setup

Create a `docker-compose.yml` file:

```yaml
services:
  # FlareSolverr - recommended for OpenSubtitles.org and other Cloudflare-protected
  # plugins. Solves Cloudflare browser challenges when ai-cloudscraper is itself
  # challenged. Enter http://flaresolverr:8191/v1 once under
  # Subtitle Hub > My Providers > FlareSolverr (or http://localhost:8191/v1 with
  # host networking), or use Managed Services in Plugin Hub.
  flaresolverr:
    image: ghcr.io/flaresolverr/flaresolverr:latest
    container_name: flaresolverr
    restart: unless-stopped
    ports:
      - "8191:8191"
    environment:
      - LOG_LEVEL=info

  # Bazarr+
  bazarr:
    image: ghcr.io/lavx/bazarr:latest
    container_name: bazarr
    restart: unless-stopped
    # The right-hand side is the Port under Settings > General (6767 unless
    # changed) and has to match it; the left-hand side is the port on this
    # host. A new port applies after a container restart.
    ports:
      - "6767:6767"
    # The image starts as root and drops to PUID/PGID itself. Do not set
    # user: on this service, put the ids in PUID and PGID. If you must run
    # non-root, PUID/PGID are ignored and /config must already be writable.
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=UTC
    volumes:
      - ./config:/config
      - /path/to/movies:/movies
      - /path/to/tv:/tv

    # Container hardening. The image is built to run this way: the application
    # tree is owned by root and everything written at runtime goes to /config.
    # The three capabilities are what the startup needs while it is still root,
    # to take ownership of /config and to become PUID:PGID. Drop read_only if
    # you mount your own source tree over /app/bazarr.
    read_only: true
    tmpfs:
      - /tmp:size=512m
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
      - SETUID
      - SETGID

networks:
  default:
    name: bazarr-network
```

Then run:

```bash
docker compose up -d
```

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `PUID` | `1000` | User ID for file permissions |
| `PGID` | `1000` | Group ID for file permissions |
| `TZ` | `UTC` | Timezone (e.g., `Europe/Budapest`) |
| `BAZARR_PROVIDER_HUB_CATALOG_URL` | unset | Reads the official provider catalog from a fork, such as `https://github.com/<owner>/bazarr-provider-catalog/blob/beta/catalog.json`, to try provider fixes before they reach the upstream catalog. The fork takes the official catalog's place, its trust follows the fork's own `main` and `beta`, and its `catalog.json` is read unsigned. Leave unset for the upstream catalog. |
| `BAZARR_PLUGIN_HUB_CATALOG_URL` | unset | Reads the official plugin catalog from a fork, such as `https://github.com/<owner>/bazarr-plugin-catalog/blob/beta/catalog.json`, to try translator or service plugin changes before they reach the upstream catalog. The fork takes the official plugin catalog's place and its `catalog.json` is read unsigned. Leave unset for the upstream catalog. |

For a root-started container, explicitly configured supplementary groups, such
as Compose `group_add`, are retained when dropping to `PUID` and `PGID`. Group
0 and the startup process's primary group are excluded. Grant only the groups
needed for your mounted files.

For shared FlareSolverr and AI Harness configuration, use global settings under **Subtitle Hub > My Providers > FlareSolverr** (`FLARESOLVERR_URL`), **Translation > Engine > Harness endpoint** (`AI_HARNESS_URL`), or Managed Containers in **Plugin Hub** (`BAZARR_MANAGED_CONTAINERS=true`). See [`docs/managed-services.md`](docs/managed-services.md).

### Volumes

| Path | Description |
|------|-------------|
| `/config` | Bazarr configuration and database |
| `/movies` | Movies library (match your Radarr path) |
| `/tv` | TV shows library (match your Sonarr path) |

### Enabling the Provider

1. Go to **Subtitle Hub** and open the **Marketplace** tab
2. Install **"OpenSubtitles.org"** (not OpenSubtitles.com, that's the API version) and enable it under **My Providers**
3. Enter your FlareSolverr URL once under **Subtitle Hub > My Providers > FlareSolverr** (`http://flaresolverr:8191/v1` on a shared Docker network, or `http://localhost:8191/v1` with host networking), or install the managed **FlareSolverr** service in **Plugin Hub**
4. Save and test with a manual search

### Enabling AI Translation

1. Go to **Translation > Engine** in the left navigation (or install translator/service plugins in **Plugin Hub**)
2. Add one or more back ends in failover order: **OpenRouter** (get a key at [openrouter.ai/keys](https://openrouter.ai/keys)), **OpenAI-compatible** (OpenAI API, LM Studio, Ollama), **Gemini**, **CLI AI Harnesses** (Claude Code, Codex CLI, OpenCode), or select **Google Translate**
3. Choose your preferred model from the live catalog or enter a custom model ID
4. Test the connection, set optional spending caps under **Translation > Defaults**, and save

</details>

<details>
<summary><strong>Architecture</strong></summary>

**Container topology.** The two containers and how they reach each other. What Bazarr+ reaches outbound is a separate list below the picture, because none of it is a container you host.

```
┌──────────────────────────────────────────────────────────┐
│                      Docker Network                      │
│                                                          │
│  ┌────────────────────────┐      ┌────────────────────┐  │
│  │        Bazarr+         │      │    FlareSolverr    │  │
│  │                        │      │  (recommended,     │  │
│  │  ┌──────────────────┐  │ HTTP │     Port 8191)     │  │
│  │  │ OpenSubtitles.org│──┼──────┼──│ /v1 challenge  │  │
│  │  │ plugin           │  │ /v1  │  │ solver         │  │
│  │  │ (ai-cloudscraper)│  │      │  └────────┬─────────┘  │
│  │  └────────┬─────────┘  │      │           │           │
│  │           │            │      │           ▼           │
│  │           ▼            │      │  ┌─────────────────┐  │
│  │   opensubtitles.org    │◀─────┼──│ Cloudflare      │  │
│  │   (scraped in-process) │      │  │ challenge pass  │  │
│  │                        │      │  └─────────────────┘  │
│  │  In-process AI         │      └────────────────────┘  │
│  │  Translation & OCR     │                              │
│  │  Port 6767 (WebUI)     │                              │
│  └────────────────────────┘                              │
└──────────────────────────────────────────────────────────┘
```

> **Note:** The OpenSubtitles.org Subtitle Hub plugin scrapes opensubtitles.org in-process via `ai-cloudscraper` with inline Anubis proof-of-work solving. [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) (port 8191) is strongly recommended as a fallback to solve Cloudflare browser challenges; enter its `/v1` URL once under **Subtitle Hub > My Providers > FlareSolverr** or let **Managed Services** manage the container for you. See [`docs/managed-services.md`](docs/managed-services.md) and the Docker Compose example above for the full setup.

**Data sources and destinations.** What Bazarr+ reaches outbound, none of it a container you host:

- **TMDB**: the film and show metadata behind Discover. It runs on a key the application carries, so there is nothing to configure, and supplying your own is an optional override
- **Subtitle providers**: the catalog plugins you install from the Plugin Hub or Subtitle Hub, and the sites the OpenSubtitles.org plugin reads in-process
- **Plex, Jellyfin, Emby and Silo**: one multi-instance layer, each server with its own credentials, asked to rescan a file when a subtitle lands (plus Jellyfin and Emby libraries and local folders as standalone Media Sources)
- **Seerr, Jellyseerr and Overseerr**: optional, for requesting a title you do not own from its page in Discover
- **AI translation endpoints**: OpenRouter, OpenAI-compatible servers (remote or local LM Studio/Ollama), Gemini, CLI AI Harnesses (`claude -p`, Codex CLI, OpenCode), or Google Translate, reached only when configured and active

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

### OpenSubtitles.org / FlareSolverr Issues

The OpenSubtitles.org plugin scrapes in-process, so there is no scraper container to check. When searches fail with Cloudflare challenges, verify FlareSolverr.

```bash
# Check if FlareSolverr is responding (lists active sessions)
curl -s -X POST http://localhost:8191/v1 \
  -H "Content-Type: application/json" \
  -d '{"cmd":"sessions.list"}'

# Check FlareSolverr logs
docker logs flaresolverr
```

Then confirm the global **FlareSolverr address** under **Subtitle Hub > My Providers > FlareSolverr** (or `FLARESOLVERR_URL`): `http://flaresolverr:8191/v1` when Bazarr+ and FlareSolverr share a Docker network, or `http://localhost:8191/v1` if Bazarr+ runs with host networking (or leave the address blank if using the managed FlareSolverr plugin). A `Name or service not known` error means the `flaresolverr` hostname can't be resolved, which is what happens under host networking; switch the URL to `localhost`. If `localhost` then gives a connection error, FlareSolverr's port isn't reachable on the host: publish `8191:8191` on the FlareSolverr service or run it with host networking too.

### Common Issues

| Issue | Solution |
|-------|----------|
| Cloudflare challenge errors | Ensure FlareSolverr is running and the global address under Subtitle Hub > My Providers > FlareSolverr (or Managed Services) is active |
| "No subtitles found" | Check IMDB ID is correct, try different language |
| Provider not showing | Install it from Subtitle Hub > Marketplace, then enable it under Subtitle Hub > My Providers |
| Wrong file permissions | Check PUID/PGID match your user |

</details>

<details>
<summary><strong>Supported Subtitle Providers</strong></summary>

Includes all upstream providers plus fork additions:

- Addic7ed
- AnimeKalesi
- Animetosho (requires [AniDb HTTP API client](https://wiki.anidb.net/HTTP_API_Definition))
- AnimeSub.info
- Assrt
- AvistaZ, CinemaZ
- BetaSeries
- BSplayer
- Embedded Subtitles
- Gestdown.info
- GreekSubs
- GreekSubtitles
- HDBits.org
- Karagarga.in
- Ktuvit (Get `hashed_password` using method described [here](https://github.com/XBMCil/service.subtitles.ktuvit))
- LegendasDivx
- Legendas.net
- Napiprojekt
- Napisy24
- Nekur
- OpenSubtitles.com
- **OpenSubtitles.org (Bazarr+ native Subtitle Hub plugin, no API needed)**
- Pipocas.tv
- Prijevodi-Online
- RegieLive
- Sous-Titres.eu
- SubClub.eu
- SubX
- subf2m.co
- Subs.sab.bz
- Subs4Free
- Subs4Series
- Subscene
- SubsRo
- Subsunacs.net
- SubSynchro
- Subtitrari-noi.ro
- subtitri.id.lv
- Subtitulamos.tv
- Supersubtitles
- Titlovi
- Titrari.ro
- Titulky.com
- Turkcealtyazi.org
- TuSubtitulo
- TVSubtitles
- Whisper (requires [whisper-asr-webservice](https://github.com/ahmetoner/whisper-asr-webservice))
- Wizdom
- Yavka.net
- YIFY Subtitles
- Zimuku

</details>

<details>
<summary><strong>About the Maintainer</strong></summary>

This fork is maintained by **LavX**. Explore more projects and services:

### Services
- **[LavX Managed Systems](https://lavx.hu)**: Enterprise AI solutions, RAG systems, and LLMOps.
- **[LavX News](https://news.lavx.hu)**: Latest insights on AI, Open Source, and emerging tech.
- **[LMS Tools](https://tools.lavx.hu)**: 140+ free, privacy-focused online tools for developers and researchers.

### Open Source Projects
- **[Jellyfin Plugin: Bazarr+ Subtitles](https://github.com/LavX/jellyfin-plugin-bazarr-plus)**: Jellyfin 10.11+ subtitle provider plugin that fetches from your Bazarr+ Distribution Hub API.
- **[VLSub Bazarr+](https://github.com/LavX/vlsub-bazarr-plus)**: VLC 3.0+ Lua extension that searches and downloads subtitles via your Bazarr+ instance.
- **[AI Subtitle Translator](https://github.com/LavX/ai-subtitle-translator)**: LLM-powered subtitle translation library used in-process by Bazarr+.
- **[JFrog to Nexus OSS](https://github.com/LavX/jfrogtonexusoss)**: Automated migration tool for repository managers.
- **[WeatherFlow](https://github.com/LavX/weatherflow)**: Multi-platform weather data forwarding (WU to Windy/Idokep).
- **[Like4Like Suite](https://github.com/LavX/Like4Like-Suite)**: Social media automation and engagement toolkit.

</details>

---

## Roadmap

Where Bazarr+ is heading. Plans shift, but the direction is steady.

- **v2.6.0 "Clockwork"**: correctness pass. Databases created by upstream Bazarr are adopted instead of crash-looping, sync results are checked against the offset you configured rather than merely bounded by it, Provider Hub candidates are scored on their release information, mass translate can work from an embedded subtitle track, and per-provider score modifiers let you weight a provider up or down.
- **v2.7.0 "Atlas"**: the release that changed what Bazarr+ is for. Discover became the homepage and works against an empty library, so Bazarr+ runs as a standalone subtitle aggregator with no Sonarr, Radarr or Sportarr at all. Sports arrived as a third media type with Sportarr as an instance kind, Emby and Silo joined Jellyfin and Plex on one multi-instance media server layer, Statistics got a page of its own under System, and the first-run wizard was rebuilt to ask what you want rather than assume Sonarr.
- **v2.8.0 "Cortex"**: AI translation moved in-process onto the top-level Translation page with OpenRouter, OpenAI-compatible (OpenAI API, LM Studio, Ollama), Gemini, CLI AI Harnesses (`claude -p`, Codex CLI, OpenCode), seeded Google Translate and the built-in **Auto Translate** provider, eliminating the sidecar container. Plugin Hub arrived alongside Subtitle Hub with split official catalogs, community catalogs, local `.zip` uploads, explicit install consent, Landlock worker sandbox isolation, Managed Services (FlareSolverr and AI Harness), and live hot attach and rollback across all three plugin kinds. Embedded tracks gained Extract to file, tools, Hide track and manual local Tesseract OCR, local folders and Jellyfin/Emby libraries joined as standalone Media Sources for Movies, Series and Sports, and owned items gained Play on media server links with per-destination Browser URLs.
- **Next on the v2 line**: search inside your subtitles, so a half-remembered line of dialogue finds the episode, plus native desktop installers.
- **v3.0.0 "Galaxy"**: peer-to-peer subtitle sharing, a self-organizing mesh of Bazarr+ instances.

---

## Documentation

- [Bazarr+ Guides](https://lavx.github.io/bazarr/guides/): getting started, Plugin Hub & Provider Hub, Managed Services, Distribution Hub, subtitle processing, AI translation, and migration
- [Managed Services Setup](docs/managed-services.md): shared FlareSolverr and AI Harness container or host configuration
- [Share Bazarr+](docs/share-bazarr-plus.md): concise project copy, proof points, canonical links and current visual assets
- [Fork Maintenance Guide](docs/FORK_MAINTENANCE.md): how upstream sync works
- [Provider Catalog](https://github.com/LavX/bazarr-provider-catalog): the OpenSubtitles.org plugin and other catalog providers
- [Plugin Catalog](https://github.com/LavX/bazarr-plugin-catalog): translator and managed service plugins
- [AI Subtitle Translator](https://github.com/LavX/ai-subtitle-translator): underlying translation library docs
- [Bazarr Wiki](https://wiki.bazarr.media): general upstream Bazarr documentation

## Contributing

Contributions are welcome! See [CONTRIBUTING.md](CONTRIBUTING.md) for the full guide.

1. Fork this repository
2. Create a feature branch from `development`
3. Submit a PR targeting `development`

For major changes, please open an issue first to discuss.

## License

- [GNU GPL v3](http://www.gnu.org/licenses/gpl.html)
- Based on [Bazarr](https://github.com/morpheus65535/bazarr) by morpheus65535
- Fork modifications Copyright 2025-2026 LavX
