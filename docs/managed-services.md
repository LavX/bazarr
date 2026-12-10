# Managed Services and FlareSolverr Setup

Subtitle providers such as OpenSubtitles.org, LegendasDivx, NapiProjekt, Prijevodi-Online, SubScene, Subs4Series, TurkceAltyazi.org, Wizdom, and Yavka.net use FlareSolverr when a site returns a Cloudflare browser challenge. Instead of repeating the same URL on every provider, Bazarr+ supplies one shared setup across all nine FlareSolverr-capable official providers plus any third-party plugin declaring `requires: ["flaresolverr.v1"]`:

1. **External FlareSolverr URL** (`Subtitle Hub > My Providers > FlareSolverr > FlareSolverr address` or `FLARESOLVERR_URL`)
2. **Bazarr-managed container** (`FlareSolverr` OCI plugin in Docker)
3. **Bare-metal native runtime** (`(archive, daemon)` host runtime on Linux x86_64 and Windows x86_64)

Three-tier precedence: an individual provider's own `flaresolverr_url` setting always overrides everything else for that provider only; when it is blank, a configured global address under **Subtitle Hub > My Providers > FlareSolverr** (note `/settings/providers` redirects to `/subtitle-hub`) or `FLARESOLVERR_URL` is used without starting a managed service; when both are blank, eligible providers receive a managed lease automatically.

## Option 1: Bazarr-managed container (Docker)

Docker users who want Bazarr+ to start, monitor, and idle-stop FlareSolverr automatically can enable `BAZARR_MANAGED_CONTAINERS=true` together with Docker API access.

> **Security notice:** Access to `/var/run/docker.sock` or a Docker API proxy with write permissions on `CONTAINERS`, `IMAGES`, and `NETWORKS` is root-equivalent on the host machine. If you prefer keeping Bazarr+ completely isolated from Docker, run your own FlareSolverr container and enter its URL in **Subtitle Hub > My Providers > FlareSolverr**.

### Requirements

- Run Bazarr+ on a Docker bridge or user-defined network (`network_mode: host` is not supported for managed containers).
- Set `BAZARR_MANAGED_CONTAINERS=true`.
- Expose Docker via a socket proxy (`DOCKER_HOST=tcp://docker-socket-proxy:2375`) or a `/var/run/docker.sock` mount.

### Compose example with a Docker socket proxy

```yaml
services:
  docker-socket-proxy:
    image: lscr.io/linuxserver/socket-proxy:latest
    container_name: bazarr-docker-proxy
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /run
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    environment:
      - CONTAINERS=1
      - IMAGES=1
      - NETWORKS=1
      - INFO=1
      - POST=1
    networks:
      - bazarr_docker_api

  bazarr:
    image: ghcr.io/lavx/bazarr:latest
    container_name: bazarr
    restart: unless-stopped
    read_only: true
    ports:
      - "6767:6767"
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=UTC
      - BAZARR_MANAGED_CONTAINERS=true
      - DOCKER_HOST=tcp://docker-socket-proxy:2375
    volumes:
      - ./config:/config
      - ./media:/media
    tmpfs:
      - /tmp:size=512m
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
      - SETUID
      - SETGID
    security_opt:
      - no-new-privileges:true
    networks:
      - default
      - bazarr_docker_api
    depends_on:
      - docker-socket-proxy

networks:
  bazarr_docker_api:
    internal: true
```

### Compose example with direct socket mount

```yaml
  bazarr:
    image: ghcr.io/lavx/bazarr:latest
    container_name: bazarr
    restart: unless-stopped
    read_only: true
    ports:
      - "6767:6767"
    environment:
      - PUID=1000
      - PGID=1000
      - TZ=UTC
      - BAZARR_MANAGED_CONTAINERS=true
    group_add:
      - "999" # Host docker group GID from: stat -c '%g' /var/run/docker.sock
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - ./config:/config
      - ./media:/media
    tmpfs:
      - /tmp:size=512m
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
      - SETUID
      - SETGID
    security_opt:
      - no-new-privileges:true
```

After restarting Bazarr+, open **Plugin Hub** (`/plugin-hub`), install **FlareSolverr**, and leave **Subtitle Hub > My Providers > FlareSolverr > FlareSolverr address** blank.

## Option 2: Bare-metal native runtime (Linux x64 & Windows x64)

Bazarr+ v2.8 includes bare-metal `(archive, daemon)` service plugin supervision for Linux `x86_64` and Windows `x86_64` hosts outside Docker:

- **Current catalog availability:** The official `LavX/bazarr-plugin-catalog` currently ships the Docker OCI **FlareSolverr** service plugin only, so bare-metal hosts without Docker should run FlareSolverr separately and set **Subtitle Hub > My Providers > FlareSolverr** unless installing a native archive package (community catalog or local `.zip`).
- **Linux `x86_64`:** requires `xvfb` and standard Chromium shared libraries installed on the host.
- **Windows `x86_64`:** works out of the box.
- **Verification & lifecycle:** Bazarr+ downloads the exact SHA-256 pinned archive, re-verifies every extracted file before every launch, binds it behind an authenticated loopback front on `127.0.0.1`, supervises the full Chromium child process tree, and stops it after 10 minutes with no active leases.
- **Docker note:** Inside Docker containers, Bazarr+ uses managed OCI containers instead so the main Bazarr+ image stays slim.

## Option 3: AI Harness (`claude -p`, Codex CLI, OpenCode)

To keep the core Bazarr+ image free of Node.js and fast-moving CLI tools, CLI coding harnesses run in the dedicated `ghcr.io/lavx/bazarr-ai-harness` container. It bundles Claude Code (`claude -p`), OpenAI Codex CLI (`codex exec`), and OpenCode (`opencode run`) behind an OpenAI-compatible HTTP API with shell, file, MCP, hook, and auto-updater features disabled per call.

### Managed mode

1. Enable managed containers (`BAZARR_MANAGED_CONTAINERS=true` with a socket proxy or direct socket mount as shown above).
2. Install **AI Harness** from **Plugin Hub** (`/plugin-hub`, filtered to **Service**).
3. Open **Translation > Engine** (`/translation?tab=engine`), click **Add a back end**, and pick **Claude Code**, **Codex CLI**, or **OpenCode**.
4. Sign in interactively (**Sign in with Claude**, **Sign in with ChatGPT** device-code flow, or **Sign in with OpenCode**) or open the manual fallback toggle to save a Claude `setup-token` / Anthropic key, Codex `auth.json` / `CODEX_API_KEY`, or OpenCode Zen / Go key. Credentials are stored encrypted in Bazarr+ and synced to ephemeral containers over the authenticating front when a lease opens.
5. Click **Add back end** and place it in your translator failover order (subscription harnesses share the same rolling usage limits as interactive CLI sessions).

### Standalone container example

If you prefer keeping Bazarr+ isolated from the Docker daemon, run the harness container yourself and click **Harness endpoint** inside the **Claude Code**, **Codex CLI**, or **OpenCode** back-end editor to enter **External AI Harness URL** and optional **Bearer token** (or set `AI_HARNESS_URL` and `AI_HARNESS_TOKEN`):

```yaml
services:
  ai-harness:
    image: ghcr.io/lavx/bazarr-ai-harness:latest
    container_name: bazarr-ai-harness
    restart: unless-stopped
    read_only: true
    ports:
      - "8195:8195"
    environment:
      - HARNESS_PORT=8195
      - HARNESS_BEARER_TOKEN=replace-with-a-random-secret
    tmpfs:
      - /tmp:size=512m
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
```
