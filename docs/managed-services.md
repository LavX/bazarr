# Managed Services and FlareSolverr Setup

Subtitle providers such as OpenSubtitles.org, Subs4Series, TurkceAltyazi.org, Prijevodi Online, NapiProjekt, and Subscene use FlareSolverr when a site returns a Cloudflare browser challenge. Instead of repeating the same URL on every provider, Bazarr+ supports one shared setup across all of them in three ways:

1. **External FlareSolverr URL** (Settings > Providers > FlareSolverr or `FLARESOLVERR_URL`)
2. **Bazarr-managed container** (`FlareSolverr` OCI plugin in Docker)
3. **Bare-metal native service** (`FlareSolverr (Native)` plugin on Linux x86_64 and Windows x86_64)

If you configure an external address in **Settings > Providers > FlareSolverr** or `FLARESOLVERR_URL`, Bazarr+ always uses that external address and does not start a managed instance.

## Option 1: Bazarr-managed container (Docker)

Docker users who want Bazarr+ to start, monitor, and idle-stop FlareSolverr automatically can enable `BAZARR_MANAGED_CONTAINERS=true` together with Docker API access.

> **Security notice:** Access to `/var/run/docker.sock` or a Docker API proxy with write permissions on `CONTAINERS`, `IMAGES`, and `NETWORKS` is root-equivalent on the host machine. If you prefer keeping Bazarr+ completely isolated from Docker, run your own FlareSolverr container and enter its URL in **Settings > Providers > FlareSolverr**.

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

After restarting Bazarr+, open **Plugin Hub** (`/plugin-hub`), install **FlareSolverr**, and leave **Settings > Providers > FlareSolverr** blank.

## Option 2: Bare-metal native service (Linux x64 & Windows x64)

On bare-metal Linux `x86_64` and Windows `x86_64` hosts (outside Docker), install **FlareSolverr (Native)** from **Plugin Hub**:

- **Linux x86_64:** requires `xvfb` and standard Chromium shared libraries installed on the host.
- **Windows x86_64:** works out of the box.
- **Verification & lifecycle:** Bazarr+ downloads the exact SHA-256 pinned upstream archive, re-verifies every extracted file before every launch, binds it behind an authenticated loopback front on `127.0.0.1`, supervises the full Chromium child process tree, and stops it after 10 minutes with no active leases.
- **Docker note:** `FlareSolverr (Native)` is not offered inside Docker containers so the main Bazarr+ image stays slim.

## Option 3: AI Harness (`claude -p`, Codex CLI, OpenCode)

To keep the core Bazarr+ image free of Node.js and fast-moving CLI tools, CLI coding harnesses run in the dedicated `ghcr.io/lavx/bazarr-ai-harness` container. It bundles Claude Code (`claude -p`), OpenAI Codex CLI (`codex exec`), and OpenCode (`opencode run`) behind an OpenAI-compatible HTTP API with shell, file, MCP, hook, and auto-updater features disabled per call.

### Managed mode

1. Enable managed containers (`BAZARR_MANAGED_CONTAINERS=true` with a socket proxy or direct socket mount as shown above).
2. Install **AI Harness** from **Plugin Hub** (`/plugin-hub?type=service`).
3. Open **Translation > AI Subtitle Translator** and scroll to **CLI AI harnesses**.
4. Enter your Claude `setup-token` (or Anthropic API key), sign in to Codex CLI with the guided ChatGPT device code flow (or `auth.json` / `CODEX_API_KEY`), or enter an OpenCode Zen / Go key. Credentials are stored encrypted in Bazarr+ and synced to ephemeral containers over the authenticating front when a lease opens.
5. Click **Add to back ends** on each signed-in harness to append it to your translator connection order (subscription harnesses share the same rolling usage limits as interactive CLI sessions).

### Standalone container example

If you prefer keeping Bazarr+ isolated from the Docker daemon, run the harness container yourself and enter its address under **External URL** in **Translation > AI Subtitle Translator > CLI AI harnesses** (or set `AI_HARNESS_URL` and optional `AI_HARNESS_TOKEN`):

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
