<p align="center">
  <img src="frontend/public/images/logo128.png" alt="Bazarr+ Logo" width="128">
</p>

# <p align="center">Bazarr+

  <a href="https://ghcr.io/lavx/bazarr"><img src="https://img.shields.io/badge/ghcr.io-lavx%2Fbazarr-blue?style=for-the-badge&logo=docker" alt="Docker"></a>
  <a href="https://github.com/LavX/bazarr/releases/latest"><img src="https://img.shields.io/github/v/release/LavX/bazarr?style=for-the-badge&label=RELEASE" alt="Latest Release"></a>
  <a href="https://github.com/LavX/bazarr/actions/workflows/build-docker.yml"><img src="https://img.shields.io/github/actions/workflow/status/LavX/bazarr/build-docker.yml?style=for-the-badge&label=DOCKER%20BUILD" alt="Docker Build"></a>
  <a href="https://forge.lavx.hu/p/bazarr-plus"><img src="https://forge.lavx.hu/api/badge/bazarr-plus.svg?variant=version" alt="Bazarr+ on LavX Forge"></a>
  <a href="https://discord.gg/fpp5JXmB8f"><img src="https://img.shields.io/badge/Discord-Join%20Chat-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Discord"></a>
</p>

<p align="center">
  <a href="https://sonarcloud.io/summary/new_code?id=LavX_bazarr"><img src="https://sonarcloud.io/api/project_badges/measure?project=LavX_bazarr&metric=alert_status" alt="Quality Gate Status"></a>
  <a href="https://sonarcloud.io/summary/new_code?id=LavX_bazarr"><img src="https://sonarcloud.io/api/project_badges/measure?project=LavX_bazarr&metric=coverage" alt="Coverage"></a>
  <a href="https://sonarcloud.io/summary/new_code?id=LavX_bazarr"><img src="https://sonarcloud.io/api/project_badges/measure?project=LavX_bazarr&metric=security_rating" alt="Security Rating"></a>
  <a href="https://sonarcloud.io/summary/new_code?id=LavX_bazarr"><img src="https://sonarcloud.io/api/project_badges/measure?project=LavX_bazarr&metric=reliability_rating" alt="Reliability Rating"></a>
  <a href="https://sonarcloud.io/summary/new_code?id=LavX_bazarr"><img src="https://sonarcloud.io/api/project_badges/measure?project=LavX_bazarr&metric=sqale_rating" alt="Maintainability Rating"></a>
</p>

<p align="center">
  <strong>Self-hosted subtitles for movies, TV, and sports</strong>
</p>

<p align="center">
  <strong>Run with no library, local folders, or your full stack.</strong> Search, preview, and download subtitles through Discover with nothing connected, point at local folders or Jellyfin/Emby libraries as standalone Media Sources, or integrate multi-instance <strong>Sonarr</strong>, <strong>Radarr</strong>, <strong>Sportarr</strong>, <strong>Plex</strong>, <strong>Jellyfin</strong>, <strong>Emby</strong>, and <strong>Silo</strong>.
</p>

<p align="center">
  Subtitle and translator plugins, in-process AI translation, local Tesseract OCR, bilingual and trilingual subtitles, multi-engine sync, zero telemetry
</p>

<p align="center">
  <a href="https://lavx.github.io/bazarr/guides/"><strong>Guides</strong></a>&nbsp;&nbsp;&nbsp;
  <a href="https://forge.lavx.hu/p/bazarr-plus"><strong>LavX Forge</strong></a>&nbsp;&nbsp;&nbsp;
  <a href="https://github.com/LavX/bazarr"><strong>GitHub</strong></a>&nbsp;&nbsp;&nbsp;
  <a href="https://github.com/LavX/bazarr/releases/latest"><strong>Releases</strong></a>
</p>

---

<p align="center">
  <a href="https://lavx.github.io/bazarr/"><img src="screenshot/hero-cortex-v2.8.3.gif" alt="Bazarr+ v2.8.3 Cortex: seven new official plugins, redesigned Plugin Hub, in-process AI translation, Subtitle Hub, standalone Media Sources, and embedded OCR" width="960"></a>
</p>

## Start here

Choose the path that matches your setup:

| I want to... | Start with |
|---|---|
| **Find a subtitle for any film or show** | Run Bazarr+ with no library and use [Discover search](https://lavx.github.io/bazarr/guides/getting-started.html#no-library). |
| **Scan local folders or Jellyfin/Emby directly** | Add standalone Media Sources under **Settings &gt; Connections** (no Sonarr or Radarr needed). |
| **Automate an existing Arr stack** | Follow [Getting Started](https://lavx.github.io/bazarr/guides/getting-started.html) and connect any number of Sonarr, Radarr, and Sportarr servers. |
| **Switch from upstream Bazarr** | Back up `/config` first, then follow the [migration guide](https://lavx.github.io/bazarr/guides/migration.html). |

Install and start the hardened Docker Compose stack in one command:

```bash
curl -fsSL https://lavx.github.io/bazarr/install.sh | bash
```

[Review the installer script and manual Docker Compose options](https://lavx.github.io/bazarr/guides/getting-started.html#one-liner-install) before running it.

---

## What is Bazarr+?

Bazarr+ is a hard fork of [Bazarr](https://github.com/morpheus65535/bazarr) by morpheus65535. It keeps the core subtitle workflows (language profiles, scheduled searches, scoring, sync) and expands the platform into a self-contained subtitle hub with:

- **No required library**: Discover is the homepage for searching any title by name or IMDb ID (with built-in TMDB metadata and optional Seerr/Jellyseerr/Overseerr requests), and standalone **Media Sources** index local folders or Jellyfin and Emby libraries directly alongside multi-instance Sonarr, Radarr, and Sportarr.
- **Dual plugin marketplaces**: **Subtitle Hub** manages 80 official subtitle providers (including native **OpenSubtitles.org** and **Auto Translate**, with zero built-in subtitle providers left in core), while **Plugin Hub** manages translator, transcriber (**WhisperAI**), and managed service plugins (**FlareSolverr**, **AI Harness**, and NVIDIA CUDA or AMD/Intel Vulkan **Whisper GPU** containers), community catalogs, local `.zip` packages, declarative plugin Settings pages, async Jobs progress, active Linux Landlock worker sandboxing, and live hot attach.
- **In-process AI translation, WhisperAI transcription, and local OCR**: Translate subtitles on demand, in batches, or automatically via **Auto Translate** using OpenRouter, OpenAI-compatible APIs (OpenAI, LM Studio, Ollama), Gemini, CLI AI Harnesses (`claude -p`, Codex CLI, OpenCode), or seeded Google Translate; transcribe audio locally or on GPU via **WhisperAI** with per-item fallback overrides; and OCR bitmap PGS/VobSub tracks locally with Tesseract.
- **Multi-tenant Distribution Hub and security hardening**: Expose an OpenSubtitles-compatible `/api/v1` API with scoped keys and metering, encrypt stored secrets with AES, enforce PBKDF2-SHA256 auth and SSRF checks, and remove all analytics/telemetry.

Bazarr+ is a drop-in container replacement for upstream Bazarr (using independent semver starting at `v2.0.0`). Point it at a backup copy of your `/config` and database migrations run automatically. Config changes are not backward-compatible with upstream Bazarr, so see [Switching from upstream Bazarr?](#switching-from-upstream-bazarr) first.

---

## Switching from upstream Bazarr?

- Back up your `/config` directory (and PostgreSQL database if used) before switching; Bazarr+ migrations are not backward-compatible with upstream Bazarr
- Swap the container image to `ghcr.io/lavx/bazarr:latest` and start the container to migrate existing settings, language profiles, providers, and legacy External Integration tokens automatically
- **Subtitle Hub** (`LavX/bazarr-provider-catalog`) and **Plugin Hub** (`LavX/bazarr-plugin-catalog`) attach official, community, and local `.zip` plugins live (often without requiring a restart)
- Existing `/settings/external` tokens preserve cleanly under **Distribution Hub** (`/distribution-hub`), and `translator.runtime_v2: false` remains available as a temporary fallback in `config.yaml` during v2.8
- See the [migration guide](https://lavx.github.io/bazarr/guides/migration.html) and [GitHub Releases](https://github.com/LavX/bazarr/releases) (including the [v2.8.3 Cortex release notes](docs/release-notes/v2.8.3-cortex.md), [v2.8.2 Cortex release notes](docs/release-notes/v2.8.2-cortex.md), [v2.8.1 Cortex release notes](docs/release-notes/v2.8.1-cortex.md), and [v2.8.0 Cortex release notes](docs/release-notes/v2.8.0-cortex.md)) for upgrade details

---

## At a Glance

### Native integrations

Bazarr+ separates media discovery/indexing (**Library sources**), player library updates (**Media servers**), and title requests (**Seerr**):

| Role | Applications | Notes |
|---|---|---|
| **Library sources** | **Sonarr**, **Radarr**, **Sportarr**, plus standalone **local folders**, **Jellyfin**, and **Emby** Media Sources | Multi-instance; every sync, search, download, upgrade, blacklist, Wanted, History, and mass-edit action stays scoped to its owning source. Sports shares the full Movie/Series workflow. |
| **Media servers** | **Plex**, **Jellyfin**, **Emby**, **Silo** | Multi-instance background refresh workers with retry, **Play on `<Server>`** links on owned items and History rows, and optional **Browser URL** overrides. |
| **Title requests** | **Seerr**, **Jellyseerr**, **Overseerr** | Request unowned movies or shows (with season selection) directly from Discover title pages. |

Server notes before setup:
- **Emby and Silo** require path mappings for exact-path matching. **Silo** uses native **API v2** (`/api/v2/libraries`, `/api/v2/scan`, `/api/v2/admin/catalog/items`), resolving by exact path (watched via `/api/v2/events/ws-ticket` when permitted, or cleanly submitted as **Refresh sent** with an admin API key) with a library-scan fallback.
- **Jellyfin and Plex** refreshes do not require path mappings. Plex account discovery, webhooks, and Autopulse helpers remain single-instance while refreshes fan out across configured Plex servers.

### Compared with upstream Bazarr

| Feature | Upstream Bazarr | Bazarr+ (v2.8.3 "Cortex") |
|---|---|---|
| **Standalone Discover** | Not available | Homepage works with an empty library; search any title, browse trending/digital releases, preview subtitles, and download with built-in TMDB metadata. |
| **Standalone Media Sources** | Not available | Index local folders or Jellyfin and Emby libraries directly for Movies, Series, and Sports with full Wanted, History, Upgrades, and Tools support. |
| **Sports as a media type** | Not available | First-class **Sportarr** instance support and dedicated Sports views alongside Movies and Series. |
| **Multi-instance Arr servers** | 1 Sonarr + 1 Radarr | Unlimited Sonarr, Radarr, and Sportarr instances with per-instance scoping, webhooks, SignalR clients, and per-instance subtitle settings. |
| **Media servers & Play on** | 1 Plex, 1 Jellyfin | Multi-instance Plex, Jellyfin, Emby, and Silo (API v2) refresh workers, library refresh actions, **Play on `<Server>`** links, and per-destination Browser URLs. |
| **Seerr integration** | Not available | Request unowned titles directly from Discover via Seerr, Jellyseerr, or Overseerr. |
| **Subtitle Hub & Plugin Hub** | Built-in modules only | Split official catalogs (`LavX/bazarr-provider-catalog` & `LavX/bazarr-plugin-catalog`) with zero built-in subtitle providers left in core, Official badges, Universal Plugin Contract (declarative Settings pages + async Jobs progress), explicit consent dialog, hot attach and rollback, community GitHub catalogs, local `.zip` uploads, active Linux Landlock worker sandbox, signed floors, and Pages mirror fallback. |
| **In-process AI Translation & WhisperAI** | Not available | Top-level `/translation` workspace with OpenRouter, OpenAI-compatible (OpenAI, LM Studio, Ollama), Gemini, CLI AI Harnesses (`claude -p`, Codex CLI, OpenCode), seeded Google Translate, legacy Lingarr, failover order, spending caps, official **Auto Translate** catalog provider, and **WhisperAI** Plugin Hub transcription (local CPU models, managed GPU containers, per-item fallback). |
| **Managed Services** | External manual setup | Run managed **FlareSolverr**, **AI Harness**, and NVIDIA CUDA or AMD/Intel Vulkan **Whisper GPU** containers via Plugin Hub (Docker API lease with inline Host setup help and live Jobs progress, or bare-metal `(archive, daemon)` host runtime). |
| **Embedded tracks & local OCR** | Basic extraction only | Text tracks support Extract to file, cleanup tools, Sync, View, Edit, Download, and Hide track. PGS and VobSub tracks support manual local Tesseract OCR (`OCR to text...`, `OCR Image Subtitles`, and `Translate from`). |
| **Combined subtitles** | Not available | Composes on-disk subtitles into bilingual or trilingual SRT/ASS files per profile or on demand (never triggers translation). |
| **Multi-engine subtitle sync** | Single engine | Compare outputs side-by-side across ffsubsync, autosubsync, and ALASS; enforces configured max-offset acceptance threshold. |
| **Subtitle Editor & Viewer** | Not available | Browser editor with video preview, waveform timeline, QC checks, AI line translation, ffsubsync, 8 formats, and 40+ keyboard shortcuts, plus cue viewer and zip downloads. |
| **Bulk Operations & Archives** | Minimal | 14 batch actions up to 10,000 items (including Mass Sync, Translate, Combine, Extract, and OCR) plus zip-slip-safe `.zip`/`.rar`/`.7z` subtitle uploads. |
| **Distribution Hub** | Shared token only | Multi-tenant `/api/v1` OpenSubtitles-compatible API with named keys, editable tiers, rate metering, per-key provider scoping, and [Jellyfin](https://github.com/LavX/jellyfin-plugin-bazarr-plus) / [VLSub](https://github.com/LavX/vlsub-bazarr-plus) clients. |
| **Statistics & Setup Wizard** | Basic History chart | System > Statistics with 5 cross-filtered tabs (Activity, Providers, Quality, Distribution, Translator) and an intent-driven `/setup` wizard. |
| **Provider Priority & Scoring** | Simultaneous only, fixed | Toggle sequential priority order with early stop, per-provider score modifiers, release-info scoring, and release-type mismatch warnings. |
| **Security & Zero Telemetry** | MD5, GA4/UA tracking | AES encryption at rest for all secrets, PBKDF2-SHA256 (600k iterations), CSRF/SSRF/brute-force protection, step-up password confirmation, log secret scrubbing, and all telemetry removed. |
| **Runtime & Distribution** | Python 3.8-3.13, 3rd-party images | Python 3.15, multi-arch `ghcr.io/lavx/bazarr` images (`linux/amd64`, `linux/arm64`), and first-class PostgreSQL. |

---

### Screenshots

| Translation Engine (In-Process Back Ends) | Translation Activity & Live Progress |
|:---:|:---:|
| ![Translation Engine](site/screenshots/v2.8.0/translation-engine.png "Top-level Translation > Engine tab showing failover order, OpenRouter, Gemini, OpenAI-compatible presets, and CLI AI Harnesses") | ![Translation Activity](site/screenshots/v2.8.0/translation-activity.png "Translation > Activity tab showing queue status, live tokens/s telemetry, costs, and job history") |

| Plugin Hub Marketplace | Subtitle Hub Marketplace |
|:---:|:---:|
| ![Plugin Hub](site/screenshots/v2.8.3/plugin-hub.png "Plugin Hub showing AI Harness, AI Subtitle Repair, AI Subtitle Translator, Per-Title Context Memory, External Context Sources, and FlareSolverr") | ![Subtitle Hub Marketplace](site/screenshots/v2.8.0/subtitle-hub-marketplace.png "Subtitle Hub Marketplace listing installable subtitle providers from the official catalog and community sources") |

| Subtitle Hub > My Providers | Subtitle Editor |
|:---:|:---:|
| ![Subtitle Hub My Providers](site/screenshots/v2.8.3/subtitle-hub-my-providers.png "Enabled search providers first, followed by Search behavior, Challenge solvers, and Metadata integrations") | ![Subtitle editor](screenshot/editor-translate.png "Subtitle editor with cue list, AI Translate panel, video overlay, and audio waveform timeline") |

| Discover Homepage | Discover Subtitle Search (No Library) |
|:---:|:---:|
| ![Discover](screenshot/discover-home.png "Discover homepage with hero banner, Still missing queue, and trending titles") | ![Discover subtitle search](screenshot/discover-title-subtitle-search.png "Discover title page marked Not in your library with live subtitle results and preview") |

| Multi-Instance Connections | Statistics & Sports |
|:---:|:---:|
| ![Connections](screenshot/connections-instances.png "Connections settings supporting multiple Sonarr, Radarr, Sportarr, Plex, Jellyfin, Emby, Silo, Seerr, and local Media Sources") | ![Statistics](screenshot/statistics-activity.png "System > Statistics Activity tab aggregating Series, Movies, Sports, Distribution, and Translator metrics") |

---

## Quick Start

**CPU requirement:** on x86-64 hardware, the Docker image and native installs require an **x86-64-v2** CPU (SSE4.2 and POPCNT, roughly 2009 and newer) because `numpy` 2.4+ raised the baseline. On older x86-64 Linux CPUs, Bazarr+ logs a warning and disables `ffsubsync` and `autosubsync` while keeping `ALASS` active (`ALASS` does not use `numpy`). ARM64 is not affected.

**OCR requirement:** converting PGS or VobSub image subtitles to text requires **`ffmpeg` 6.1 or newer** and **`ffprobe`** (included in the Docker image).

### Option 1: Interactive Installer or Docker Compose (Recommended)

Run the guided installer to generate and start the hardened stack:

```bash
curl -fsSL https://lavx.github.io/bazarr/install.sh | bash
```

Or copy [`docker-compose.yml`](docker-compose.yml) (shown in [Docker Compose Setup](#docker-compose-setup) below), adjust your host media paths and `PUID`/`PGID`, and start it:

```bash
docker compose up -d
# Access Bazarr+ at http://localhost:6767
```

### Option 2: Pull Pre-built Multi-Arch Image

```bash
docker pull ghcr.io/lavx/bazarr:latest
```

### Option 3: Run without Docker

Requires Python 3.15 and the Node.js version pinned in [`frontend/.nvmrc`](frontend/.nvmrc) (use `nvm install` inside `frontend/`).

```bash
git clone https://github.com/LavX/bazarr.git
cd bazarr

# Install Python dependencies
pip install -r requirements.txt
# OCR of image-based subtitles uses tesserocr and cysignals (Linux x86_64/ARM64 glibc, x86_64 musl).
# On platforms without wheels or headers (e.g., Alpine ARM64 or 32-bit OS), install without OCR:
#   grep -Ev '^(cysignals|tesserocr)' requirements.txt > /tmp/requirements-no-ocr.txt
#   pip install -r /tmp/requirements-no-ocr.txt

# Optional: only required if you use PostgreSQL instead of SQLite
pip install -r postgres-requirements.txt

# signalrcore over-pins msgpack==1.1.2; install --no-deps against msgpack==1.2.3 in requirements.txt
pip install --no-deps signalrcore==1.0.2

# Build the frontend (run corepack enable once if pnpm is not on PATH)
cd frontend && pnpm install --frozen-lockfile && pnpm run build && cd ..

# Run (uses Settings > General port, 6767 by default; pass --port to pin)
python3 docker/supervisor.py --config ./data
```

**System dependencies** (when running outside Docker):
- `ffmpeg` (6.1+ for OCR, sync, and video preview) and `ffprobe`
- `mediainfo` (media metadata and embedded track inspection)
- `unrar`, `unar`, or `7z` built with RAR support (compressed archive handling)
- `postgresql-client` (`pg_dump` / `pg_restore` matching your PostgreSQL server major version, if using PostgreSQL)

---

<details>
<summary><strong>Feature Details</strong></summary>

### Subtitle Hub, Plugin Hub, and Safety Boundary
- **Dual official catalogs (zero built-in providers in core)**: Every subtitle provider (including **Auto Translate** and **Embedded Subtitles**) lives under **Subtitle Hub** (`/subtitle-hub`, reading `LavX/bazarr-provider-catalog`), while translators, transcribers (**WhisperAI**), and managed services live under **Plugin Hub** (`/plugin-hub`, reading `LavX/bazarr-plugin-catalog`). Every plugin from the official Plugin Hub catalog displays the **Official** badge outside Dev mode. Both hubs support custom GitHub catalogs and local `.zip` uploads (up to 100 MiB, zip-slip and zip-bomb guarded).
- **Universal Plugin Contract, consent, and live lifecycle**: Plugins can declare full `settings_page` schemas rendered automatically under **Settings** (`/settings/plugins/<id>`). Installing, updating, repairing, removing, pulling managed GPU containers, and running heavy plugin actions execute asynchronously in **Jobs** with live progress. Installing, updating, or rolling back shows declared/enforced permissions, outbound endpoints, binaries, dependencies, and cost limits in a step-up password consent dialog, and plugins hot-attach, detach, and roll back live without restarting Bazarr+.
- **Isolation**: Python plugin workers (translators, transcribers, and subtitle providers) run inside an active Linux Landlock worker sandbox with live status on **System > Status** (separate from Docker-isolated OCI service containers and supervised native archive daemons). Official catalog bundles are hash-verified against pinned commits, revocation-checked, shipped offline as signed image floors, and fall back to GitHub Pages mirrors if raw GitHub requests fail.

### In-Process AI Translation, Auto Translate, and WhisperAI
- **Translation workspace (`/translation`)**: Runs directly in-process via [ai-subtitle-translator](https://github.com/LavX/ai-subtitle-translator) (`translator.runtime_v2: true` by default; `translator.runtime_v2: false` fallback kept in v2.8). Configure failover order across OpenRouter, OpenAI-compatible endpoints (OpenAI API, LM Studio, Ollama, custom), Gemini, CLI AI Harnesses (`claude -p`, Codex CLI, OpenCode), seeded Google Translate, and legacy Lingarr.
- **Official `autotranslate` catalog provider**: Install **Auto Translate** from **Subtitle Hub > Marketplace** and place it in **Subtitle Hub > My Providers** to automatically translate existing external or embedded text tracks on demand through your active Translation failover order and monthly/per-job spending caps.
- **WhisperAI speech-to-text**: Install **WhisperAI** (local `whisper.cpp`, Parakeet TDT v3, Silero VAD, or external audio APIs) or managed **Whisper GPU** containers (NVIDIA CUDA or AMD/Intel Vulkan, which extend and install **WhisperAI** automatically) from **Plugin Hub**, configure them on **Settings > WhisperAI**, and override fallback per series, movie, episode, or sports event.
- **Entry points & telemetry**: Translate from the missing-subtitles menu (including PGS/VobSub OCR sources), series/movie/sports bulk actions, or the Subtitle Editor, and inspect live tokens/s and spending under **System > Statistics > Translator**.

### Embedded Tracks, Local Tesseract OCR, and Media Sources
- **Embedded track tools**: Embedded text tracks support Extract to file, cleanup mods, Sync, Change Frame Rate, Adjust Times, Add Color, View, Edit, Download, and Hide track (keeps the video file untouched and treats hidden tracks as wanted again).
- **Local OCR**: Convert bitmap PGS or VobSub tracks to SRT with `OCR to text...`, the `OCR Image Subtitles` batch action, or `Translate from` via `tesserocr` (`tessdata_fast` 4.1.0 language packs auto-fetched with SHA-256 verification into `{config}/tessdata`, or placed manually offline).
- **Standalone Media Sources & Play on**: Index local folders or Jellyfin/Emby libraries under **Settings > Connections**, and jump straight to playback with **Play on `<Server>`** links and custom **Browser URL** overrides.

### Distribution Hub (`/api/v1`)
- Multi-tenant OpenSubtitles-compatible REST API replacing `/settings/external` with named keys, preset/custom rate-limit tiers, 30-day usage charts, per-key provider scoping (including reserved `local`), JWT auth, HMAC-signed temporary download URLs, SSRF DNS pinning, TVDB/OMDB enrichment, and first-party [Jellyfin](https://github.com/LavX/jellyfin-plugin-bazarr-plus) and [VLSub](https://github.com/LavX/vlsub-bazarr-plus) clients.

### OpenSubtitles.org and FlareSolverr Leases
- The native **OpenSubtitles.org** Subtitle Hub plugin scrapes in-process using `ai-cloudscraper` with inline Anubis solving (no VIP account or XML-RPC key needed).
- Configure a global FlareSolverr address once under **Subtitle Hub > My Providers > FlareSolverr** (`FLARESOLVERR_URL`) or install managed **FlareSolverr** in **Plugin Hub** (`BAZARR_MANAGED_CONTAINERS=true`). Bazarr+ shares leases across all 10 FlareSolverr-capable official providers plus third-party `flaresolverr.v1` plugins using precedence: per-provider override > global URL > managed lease. See [`docs/managed-services.md`](docs/managed-services.md).
- [Trawl](https://github.com/germondai/trawl) works in place of FlareSolverr: enter its address (`http://trawl:8191/v1`) in the same field or in `FLARESOLVERR_URL`.

### Security Hardening & Credential Scrubbing
- AES encryption at rest (`secret_store`) for all stored keys, keys auto-migrated and rotatable.
- Logs and job output scrub known tokens by pattern and mask configured secrets (`>= 6` characters anywhere, shorter secrets on key/value, header, URL, or quoted boundaries).
- PBKDF2-SHA256 password hashing (600,000 iterations), CSRF OAuth state checks, SSRF DNS rebinding protection, per-IP brute-force lockout, filesystem browser path restrictions, `hmac.compare_digest()`, zero `eval()` in cache loading, and zero analytics telemetry.

</details>

<details>
<summary><strong>Installation and Configuration</strong></summary>

### Docker Compose Setup

```yaml
services:
  # FlareSolverr - recommended for OpenSubtitles.org and other Cloudflare-protected
  # plugins. Enter http://flaresolverr:8191/v1 once under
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

  bazarr:
    image: ghcr.io/lavx/bazarr:latest
    container_name: bazarr
    restart: unless-stopped
    # The right-hand port must match Settings > General (6767 by default).
    ports:
      - "6767:6767"
    # Starts as root to fix /config ownership and drops to PUID:PGID itself.
    # Do not set user: unless /config is already writable by that UID/GID.
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=UTC
    volumes:
      - ./config:/config
      - /path/to/movies:/movies
      - /path/to/tv:/tv

    # Hardened container posture: read-only root filesystem, bounded /tmp tmpfs,
    # dropped Linux capabilities except startup chown/setuid/setgid.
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

Run `docker compose up -d`.

### Environment Variables

| Variable | Default | Description |
|---|---|---|
| `PUID` / `PGID` | `1000` | UID and GID for `/config` and media file permissions (`group_add` supplementary non-root groups are preserved) |
| `TZ` | `UTC` | Container timezone (e.g., `Europe/Budapest`) |
| `FLARESOLVERR_URL` | unset | Shared external FlareSolverr `/v1` URL for Cloudflare-protected subtitle providers |
| `AI_HARNESS_URL` | unset | External AI Harness daemon endpoint for CLI harness translation backends |
| `BAZARR_MANAGED_CONTAINERS` | `false` | Set `true` with Docker API/socket-proxy access to let **Plugin Hub** manage FlareSolverr, AI Harness, and Whisper GPU containers automatically (see [`docs/managed-services.md`](docs/managed-services.md)) |
| `BAZARR_PROVIDER_HUB_CATALOG_URL` | unset | Override the official provider catalog (`catalog.json`, read unsigned) with a fork/branch URL |
| `BAZARR_PLUGIN_HUB_CATALOG_URL` | unset | Override the official plugin catalog (`catalog.json`, read unsigned) with a fork/branch URL |

### Volumes & Initial Setup

| Path | Description |
|---|---|
| `/config` | Configuration, SQLite database, encrypted secrets, downloaded plugins, and `{config}/tessdata` OCR packs |
| `/movies`, `/tv` | Media paths matching your Arr or Media Server mappings |

1. Open `http://localhost:6767` and follow the `/setup` wizard (or skip libraries if using Discover or standalone Media Sources).
2. Under **Subtitle Hub > Marketplace**, install **OpenSubtitles.org** and any preferred providers, then enable them under **My Providers** and enter your FlareSolverr URL if needed.
3. Under **Translation > Engine** (and **Plugin Hub** for Google Translate / AI Harness), configure one or more AI translation back ends, test connectivity, and save.

</details>

<details>
<summary><strong>Architecture and Troubleshooting</strong></summary>

### Container Topology

```
┌──────────────────────────────────────────────────────────┐
│                      Docker Network                      │
│                                                          │
│  ┌────────────────────────┐      ┌────────────────────┐  │
│  │        Bazarr+         │      │    FlareSolverr    │  │
│  │  WebUI + API (:6767)   │      │    (optional /     │  │
│  │                        │ HTTP │   recommended,     │  │
│  │  - In-process AI Trans │─────▶│     Port 8191)     │  │
│  │  - Local Tesseract OCR │ /v1  │  Cloudflare solver │  │
│  │  - Subtitle & Plugin   │      └─────────┬──────────┘  │
│  │    Hub workers         │                │             │
│  │  - Distribution Hub    │                ▼             │
│  └───────────┬────────────┘       Protected provider     │
│              │                    sites (challenge pass) │
│              ▼                                           │
│   TMDB, Catalogs/Mirrors, Arr stacks, Media servers,     │
│   Seerr, OpenRouter / OpenAI / Gemini / CLI Harnesses    │
└──────────────────────────────────────────────────────────┘
```

### Common Troubleshooting

- **FlareSolverr / Cloudflare challenges**: Check `curl -s -X POST http://localhost:8191/v1 -H "Content-Type: application/json" -d '{"cmd":"sessions.list"}'` and `docker logs flaresolverr`. Use `http://flaresolverr:8191/v1` on a shared Docker bridge network, or `http://localhost:8191/v1` with host networking. A `Name or service not known` error means the `flaresolverr` hostname is unreachable on your current Docker network mode.
- **No subtitles found**: Confirm the item's IMDb/TMDB/TVDB ID, enabled languages, and enabled providers under **Subtitle Hub > My Providers**.
- **PostgreSQL backups**: Ensure host `pg_dump` / `pg_restore` matches or exceeds the PostgreSQL server major version; see [`docs/postgresql-backups.md`](docs/postgresql-backups.md).
- **Wrong file permissions**: Match `PUID`/`PGID` (and any needed `group_add`) to the owner of `/config` and your media directories.

</details>

<details>
<summary><strong>Supported Subtitle Providers & Plugins</strong></summary>

- **80 official subtitle providers** in [LavX/bazarr-provider-catalog](https://github.com/LavX/bazarr-provider-catalog) (with zero built-in subtitle providers left in core), including native **OpenSubtitles.org** (in-process `ai-cloudscraper` + inline Anubis solver), **OpenSubtitles.com** (REST API), **Auto Translate** (`autotranslate`), **Embedded Subtitles**, Addic7ed, AnimeKalesi, AnimeTosho, AnimeSub.info, Assrt, AvistaZ, Bazarr+ Peer, BetaSeries, BSPlayer, CinemaZ, Gestdown, GreekSubs.net, HDBits, Jimaku, Karagarga, Kitsunekko, Ktuvit, LegendasDivx, NapiProjekt, Napisy24, Prijevodi-Online, RegieLive, SubDL, SubF2M, SubScene, SubSource, Subs.ro, Subs4Free, Subs4Series, SubsUnacs, SubSynchro, Subtitrari Noi, Subtitri.id, SuperSubtitles, Titlovi, Titrari.ro, Titulky.com, TurkceAltyazi.org, TVsubtitles, UNIT3D, Wizdom, Yavka.net, YIFYSubtitles, Zimuku, and more (including 10 FlareSolverr-capable providers).
- **Official translator, transcriber, post-processor, workflow, and service plugins** in [LavX/bazarr-plugin-catalog](https://github.com/LavX/bazarr-plugin-catalog): **AI Subtitle Translator**, **AI Harness** (Claude Code, Codex CLI, OpenCode), **FlareSolverr**, **Google Translate** (also seeded offline in the image), **WhisperAI** (local `whisper.cpp`, Parakeet TDT v3, Silero VAD, and external audio APIs), **Whisper GPU (NVIDIA CUDA)**, **Whisper GPU (AMD / Intel Vulkan)**, **Per-Title Context Memory**, **External Context Sources**, **AI Subtitle Repair**, **Subtitle Check**, **Ad Removal**, **Subtitle Workflows**, and **MKV Subtitle Remux**.
- **Extensible**: Add community GitHub catalog URLs or upload local `.zip` plugins via **Subtitle Hub** and **Plugin Hub**.

</details>

<details>
<summary><strong>About the Maintainer</strong></summary>

Maintained by **LavX**. Related projects and services:

- **[LavX Forge](https://forge.lavx.hu/p/bazarr-plus)** - Project hub and release tracking
- **[Jellyfin Plugin: Bazarr+ Subtitles](https://github.com/LavX/jellyfin-plugin-bazarr-plus)** - Jellyfin 10.11+ plugin consuming the Distribution Hub API
- **[VLSub Bazarr+](https://github.com/LavX/vlsub-bazarr-plus)** - VLC 3.0+ Lua extension backed by Bazarr+
- **[AI Subtitle Translator](https://github.com/LavX/ai-subtitle-translator)** - In-process LLM subtitle translation library
- **[LavX Managed Systems](https://lavx.hu)** | **[LavX News](https://news.lavx.hu)** | **[LMS Tools](https://tools.lavx.hu)**

</details>

---

## Roadmap

- **v2.8.3 "Cortex"**: A plugin and stability release. Adds seven official plugins (Per-Title Context Memory, External Context Sources, AI Subtitle Repair, Subtitle Check, Ad Removal, Subtitle Workflows, and MKV Subtitle Remux), a redesigned **Plugin Hub**, an optional **Plugins** step in the Setup Wizard, plugin pages, widgets, media panels, and non-destructive timing checks through **Plugin SDK 0.3.0**, a cleaner **Subtitle Hub > My Providers** layout (moving provider sandboxing to **Settings > General > Security**), and a [Plugins section](https://lavx.github.io/bazarr/plugins/) in the documentation. Fixes warped ALASS output, file writes on mounts without `chmod`, SRT positioning tags, source encodings, translated scores, Gemini cost caps, Auto Translate source selection, adaptive search age, and one bad archive pausing a whole provider. Also searches by original and alternative titles, accepts **Trawl** in place of FlareSolverr, tightens the plugin sandbox, and runs three database migrations. Full details in [`docs/release-notes/v2.8.3-cortex.md`](docs/release-notes/v2.8.3-cortex.md).
- **v2.8.2 "Cortex"**: Adds **LAPSE** as a fourth subtitle sync engine (local binary and remote HTTP modes) and isolates `ffsubsync` in a dedicated worker subprocess with configurable concurrency caps; fixes Provider Hub forced subtitle routing, forced-as-HI upgrade loops, score floors, and Remove HI bracket preservation; streams granular **WhisperAI** extraction, VAD, and chunk transcription progress into Jobs Manager alongside job durations and a Series continuing/ended filter; adds password-confirmed backup archive uploads, CIDR `trusted_proxy` support with a Socket.IO scheme-mismatch monitor, opt-in enhanced notifications, and opt-in UN M.49 language tags; adds Series TMDB IDs and lookup indexes; clears all SonarCloud findings with broad security hardening; and adds automated GPL-3 REUSE provenance checks. Full details in [`docs/release-notes/v2.8.2-cortex.md`](docs/release-notes/v2.8.2-cortex.md).
- **v2.8.1 "Cortex"**: Moves **WhisperAI** into Plugin Hub with a declarative **Settings > WhisperAI** page, local CPU models (`large-v3-turbo`, Parakeet TDT v3, Silero VAD), managed NVIDIA CUDA and AMD/Intel Vulkan GPU containers with inline host setup help, and per-item fallback overrides; adds the Universal Plugin Contract (declarative Settings pages, Official badges across all official catalog plugins, and live Jobs tracking for installs, updates, repairs, GPU pulls, and heavy actions); reports and enforces the active Linux Landlock worker sandbox cleanly across Python workers vs OCI/archive runtimes; migrates native Silo support to **Silo API v2**; retires Auto Translate and all remaining built-in subtitle providers into the signed official catalog (zero built-in providers left in core); upgrades the runtime to Python 3.15; and adds mobile bottom-sheet menus, bottom spacing, iOS status bar polish, and stability fixes. Full details in [`docs/release-notes/v2.8.1-cortex.md`](docs/release-notes/v2.8.1-cortex.md).
- **v2.8.0 "Cortex"**: In-process AI translation (`/translation`, **Auto Translate**, failover back ends, spending caps, CLI AI Harnesses, seeded Google Translate, no sidecar container), split **Subtitle Hub** and **Plugin Hub** catalogs with community catalogs, `.zip` uploads, Landlock sandboxing, Managed Services, embedded track tools and manual Tesseract OCR, standalone local/Jellyfin/Emby **Media Sources**, and **Play on `<Server>`** links. Full details in [`docs/release-notes/v2.8.0-cortex.md`](docs/release-notes/v2.8.0-cortex.md).
- **Next on the v2 line**: In-subtitle dialogue search (find episodes by remembered quotes) and native desktop installers.
- **v3.0.0 "Galaxy"**: Peer-to-peer subtitle sharing across a self-organizing mesh of Bazarr+ instances.

---

## Documentation

- [Bazarr+ Guides](https://lavx.github.io/bazarr/guides/): getting started, Plugin Hub & Subtitle Hub, Managed Services, Distribution Hub, subtitle processing, AI translation, and migration
- [v2.8.3 "Cortex" Release Notes](docs/release-notes/v2.8.3-cortex.md): v2.8.3 changelog, Alembic migrations, and upgrade notes
- [v2.8.2 "Cortex" Release Notes](docs/release-notes/v2.8.2-cortex.md): v2.8.2 changelog, Alembic migration, and upgrade notes
- [v2.8.1 "Cortex" Release Notes](docs/release-notes/v2.8.1-cortex.md): v2.8.1 changelog, Alembic migration, and upgrade notes
- [v2.8.0 "Cortex" Release Notes](docs/release-notes/v2.8.0-cortex.md): full Cortex line feature changelog, database migrations, and upgrade guidance
- [Managed Services Setup](docs/managed-services.md): shared FlareSolverr, AI Harness, and Whisper GPU Docker or bare-metal configuration
- [PostgreSQL Backups](docs/postgresql-backups.md): backup and restore checkpoints with plugin data
- [Share Bazarr+](docs/share-bazarr-plus.md): concise project summary, proof points, and visual assets
- [Maintenance Guide](docs/MAINTENANCE.md): standalone repo structure, versioning, provenance, and Docker builds
- [LavX Forge](https://forge.lavx.hu/p/bazarr-plus) | [Provider Catalog](https://github.com/LavX/bazarr-provider-catalog) | [Plugin Catalog](https://github.com/LavX/bazarr-plugin-catalog) | [AI Subtitle Translator](https://github.com/LavX/ai-subtitle-translator)

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for the full guide:

1. Fork this repository
2. Create a feature branch from `development`
3. Submit a PR targeting `development`

## License

- [GNU GPL v3](http://www.gnu.org/licenses/gpl.html)
- Based on [Bazarr](https://github.com/morpheus65535/bazarr) by morpheus65535
- Fork modifications Copyright 2025-2026 LavX
