# Managed Services and FlareSolverr Setup

Subtitle providers such as OpenSubtitles.org, LegendasDivx, NapiProjekt, Prijevodi-Online, SubScene, Subs4Free, Subs4Series, TurkceAltyazi.org, Wizdom, and Yavka.net use FlareSolverr when a site returns a Cloudflare browser challenge. Instead of repeating the same URL on every provider, Bazarr+ supplies one shared setup across all ten FlareSolverr-capable official providers plus any third-party plugin declaring `requires: ["flaresolverr.v1"]`:

1. **External FlareSolverr URL** (`Subtitle Hub > My Providers > FlareSolverr > FlareSolverr address` or `FLARESOLVERR_URL`)
2. **Bazarr-managed container** (`FlareSolverr` OCI plugin in Docker)
3. **Bare-metal native runtime** (`(archive, daemon)` host runtime on Linux x86_64 and Windows x86_64)

[Trawl](https://github.com/germondai/trawl) can stand in for an external FlareSolverr; see [Using Trawl instead of FlareSolverr](#using-trawl-instead-of-flaresolverr).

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

## Using Trawl instead of FlareSolverr

[Trawl](https://github.com/germondai/trawl) answers the same `/v1` API as FlareSolverr, so every FlareSolverr-capable provider can use it without changes. Run it yourself next to Bazarr+:

```yaml
services:
  trawl:
    image: ghcr.io/germondai/trawl:latest
    container_name: trawl
    restart: unless-stopped
    shm_size: 1gb
    environment:
      - SESSION_CACHE_DRIVER=memory
      - BROWSER_POOL_SIZE=1
```

Then enter `http://trawl:8191/v1` under **Subtitle Hub > My Providers > FlareSolverr > FlareSolverr address**, or set `FLARESOLVERR_URL` to it. **Test** names the service that answered, and **Detect** offers a container called `trawl` when no container called `flaresolverr` answers. Like FlareSolverr, Trawl's `/v1` has no authentication, so keep it on a trusted network.

Bazarr+ does not start or stop Trawl itself: the managed container is FlareSolverr only.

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

## Option 4: Whisper GPU Containers (NVIDIA CUDA & AMD / Intel Vulkan)

For GPU-accelerated speech-to-text transcription without bundling gigabytes of CUDA or Vulkan libraries into the core Bazarr+ image, install a managed GPU service plugin from **Plugin Hub** (`/plugin-hub`, filtered to **Service**). Both GPU service plugins extend **WhisperAI** via `extends`, so installing either GPU plugin from Plugin Hub installs the **WhisperAI** transcriber plugin automatically as part of its dependency closure (no separate manual install or CPU model downloads required). Once installed, **Settings > WhisperAI** (`/settings/plugins/whisper`, aliased at `/settings/whisperai`) appears automatically and Bazarr+ starts the container on demand and stops it after 10 minutes idle to free VRAM.

Inside **Settings > WhisperAI**, the selected GPU container service row provides a live status badge, an inline **Host setup help** toggle with copyable Docker host commands, a direct **Setup guide** link, and a **Pull and Start** button. Image pulls and container preparation run asynchronously in **Jobs** (visible both inline and in the Jobs drawer) with live layer progress and cancellation support.

### Prerequisites

- Enable managed containers (`BAZARR_MANAGED_CONTAINERS=true` on a bridge network with a Docker socket proxy or direct socket mount, as shown in Option 1).
- Bazarr+ itself does **not** need `--gpus all` or `/dev/dri` mounted. Docker attaches the GPU directly to the managed transcription container when Bazarr+ launches it.

### NVIDIA CUDA (`Whisper GPU (NVIDIA CUDA)`)

Runs Speaches (`ghcr.io/speaches-ai/speaches`) with Faster-Whisper Large-v3-Turbo (`deepdml/faster-whisper-large-v3-turbo-ct2`, default, fast transcribe only) and Faster-Whisper Large-v3 (`Systran/faster-whisper-large-v3`, maximum accuracy, supports audio-to-English translation). Models download automatically on first use into a persistent HuggingFace cache volume managed by Bazarr+, so they stay cached across idle shutdowns.

Docker on the **host machine** must have the NVIDIA Container Toolkit configured:

1. Install the NVIDIA Container Toolkit on the Docker host:
   - **Debian / Ubuntu:** follow NVIDIA's official APT repository setup and run `sudo apt-get install -y nvidia-container-toolkit`.
   - **Arch Linux:** `sudo pacman -S nvidia-container-toolkit`
   - **Fedora / RHEL:** `sudo dnf install -y nvidia-container-toolkit`
2. Register the NVIDIA runtime with Docker and restart the daemon:

```bash
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

3. Verify that Docker sees your NVIDIA GPU:

```bash
docker info | grep -i -E "runtimes|nvidia"
docker run --rm --gpus all nvidia/cuda:12.6.3-base-ubuntu24.04 nvidia-smi
```

4. In Bazarr+, open **Settings > WhisperAI**, select **Managed GPU Container** and **Whisper GPU (NVIDIA CUDA)**, click **Save**, and click **Pull and Start** (or expand **Host setup help** inline to copy the Docker host commands). The first image download is ~8.6 GB and streams live layer progress inline and in **Jobs**.

### AMD and Intel Vulkan (`Whisper GPU (AMD / Intel Vulkan)`)

Runs Speaches Reloaded (`ghcr.io/godsquantum/speaches-reloaded`) with `transcribe.cpp` Vulkan GGUF acceleration over `/dev/dri`, supporting Whisper Large-v3-Turbo (`handy-computer/whisper-large-v3-turbo-gguf`, default) and NVIDIA Parakeet TDT v3 (`handy-computer/parakeet-tdt-0.6b-v3-gguf`, 25 European languages). Built-in Silero VAD v5 runs unconditionally inside the container, and selected models download automatically on first use into a persistent cache volume. It uses Docker's standard `runc` runtime with no proprietary ROCm SDK or NVIDIA Container Toolkit required, and works on AMD Radeon, Intel Arc, and Intel integrated GPUs.

1. Confirm that DRM render nodes exist on the Docker host:

```bash
ls -l /dev/dri
```

   You should see at least one `renderD128` (or `renderD*`) device. Make sure host Mesa Vulkan drivers are installed (`mesa-vulkan-drivers` on Debian, Ubuntu, and Fedora; `vulkan-radeon` or `vulkan-intel` on Arch Linux).
2. In Bazarr+, open **Settings > WhisperAI**, select **Managed GPU Container** and **Whisper GPU (AMD / Intel Vulkan)**, click **Save**, and click **Pull and Start** (or expand **Host setup help** inline to copy the `/dev/dri` check command). The first image download is ~14.5 GB and streams live layer progress inline and in **Jobs**.

### Standalone external GPU container

If you keep Bazarr+ isolated from the Docker daemon, install the **WhisperAI** transcriber plugin from **Plugin Hub** (`/plugin-hub`, filtered to **Transcriber**) to enable external server modes in **Settings > WhisperAI**. Run Speaches in your own Docker Compose stack, install the model you plan to use inside Speaches before the first transcription (`POST /v1/models/<id>`, for example `curl -X POST http://localhost:8000/v1/models/deepdml%2Ffaster-whisper-large-v3-turbo-ct2`), and choose **External OpenAI-Compatible Audio API** in **Settings > WhisperAI** with Endpoint URL `http://speaches:8000/v1` and click **Save**:

```yaml
services:
  speaches:
    image: ghcr.io/speaches-ai/speaches:latest-cuda
    container_name: bazarr-speaches
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - ./speaches-cache:/home/ubuntu/.cache/huggingface/hub
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
```

### Whisper GPU troubleshooting

- **`Docker on this host does not have the NVIDIA Container Toolkit runtime enabled` (or `could not select device driver "nvidia"`):** Expand **Host setup help** in **Settings > WhisperAI** or install `nvidia-container-toolkit` on the Docker host, run `sudo nvidia-ctk runtime configure --runtime=docker && sudo systemctl restart docker`, verify with `docker info | grep -i -E "runtimes|nvidia"`, then click **Test Connection** again. If you have an AMD or Intel GPU or prefer standard `runc`, install **Whisper GPU (AMD / Intel Vulkan)** instead.
- **`/dev/dri` missing or Vulkan GPU unavailable:** Run `ls -l /dev/dri` on the Docker host to verify `renderD*` nodes exist and install host Mesa Vulkan drivers.
- **First GPU pull takes several minutes:** The NVIDIA CUDA image is ~8.6 GB and the AMD / Intel Vulkan image is ~14.5 GB. Click **Pull and Start** in **Settings > WhisperAI** to monitor live layer progress inline and in the **Jobs** drawer before running **Test Connection**.
