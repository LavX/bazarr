# =============================================================================
# Bazarr+ Production Docker Image
# =============================================================================
# Multi-stage build optimized for layer caching
# Based on Debian Slim for better compatibility (unrar, etc.)
# =============================================================================

# A build must identify itself: the line version, the source commit and the
# build date are required at bake time, so there is no default to fall back
# on and an unstamped bake fails instead of shipping an unnamed image.
ARG BAZARR_VERSION
ARG BUILD_DATE
ARG VCS_REF
ARG ALASS_CLI_VERSION=2.0.0

# =============================================================================
# Stage 1: Install Python Dependencies (cached heavily)
# =============================================================================
FROM python:3.15-slim-trixie AS python-builder

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    git \
    libffi-dev \
    libpq-dev \
    libxml2-dev \
    libxslt1-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy ONLY requirements first for maximum caching
# This layer will only rebuild when requirements files change
COPY requirements.txt postgres-requirements.txt ./

# Use pip cache mount to avoid re-downloading packages across builds
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --prefix=/install --ignore-installed "setuptools>=82.0.1" --only-binary :all: \
    && pip install --prefix=/install -r requirements.txt -r postgres-requirements.txt \
    && pip install --prefix=/install --no-deps --only-binary :all: signalrcore==1.0.2

# =============================================================================
# Stage 2: Build ALASS CLI
# =============================================================================
FROM rust:1.95-slim-trixie AS alass-builder

ARG ALASS_CLI_VERSION

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    ca-certificates \
    pkg-config \
    && rm -rf /var/lib/apt/lists/*

RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    cargo install alass-cli --version "${ALASS_CLI_VERSION}" --locked

# =============================================================================
# Stage 3: Catalog release floor
# =============================================================================
# The image carries a read-only snapshot of the official provider catalog, on
# disk for the runtime reader, bazarr/provider_hub/floor.py. The snapshot
# is pinned by docker/catalog-pin.lock.json (one catalog commit and the sha256
# of every file), not by whatever the catalog branch holds on build day. The
# script fetches the branch, checks that the locked commit is the tip or an
# ancestor of it, checks every file against the lock and the catalog's own
# pins, and writes the files read-only. This stage's cache key is the lock and
# the script, so a rebuild with an unchanged lock reuses the layer and the
# bytes stay identical. This stage also derives the runtime bundles and shared
# environments from those verified bytes for the image's target architecture.
#
# When the lock pins the catalog's signed feed, the script verifies it with the
# application's own verifier and root (signing.py and signing_roots.py, copied
# here, with the cryptography package it needs) and fails the build on any
# result but a valid signature. The build is unsigned only when the locked
# commit carries no signed/<branch>/catalog.json; once it does, the lock must
# pin the signed files.
FROM python:3.15-slim-trixie AS catalog-floor

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    && rm -rf /var/lib/apt/lists/*

# The same requirement as requirements.txt, held equal by a test.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install "cryptography>=50.0.2" --only-binary :all:

COPY scripts/release/catalog_floor.py /opt/catalog_floor.py
COPY bazarr/provider_hub/signing.py bazarr/provider_hub/signing_roots.py /opt/provider_hub/
COPY bazarr/provider_hub/__init__.py bazarr/provider_hub/bundle.py bazarr/provider_hub/bundled_wheels.py \
     bazarr/provider_hub/compatibility.py bazarr/provider_hub/manifest.py bazarr/provider_hub/migration.py bazarr/provider_hub/plugin_manifest.py \
     bazarr/provider_hub/revocation.py bazarr/provider_hub/seed.py bazarr/provider_hub/service_spec.py bazarr/provider_hub/settings_schema.py \
     bazarr/provider_hub/venv.py bazarr/provider_hub/versions.py /opt/provider_hub/
COPY bazarr/provider_hub/kinds/__init__.py bazarr/provider_hub/kinds/service.py \
     bazarr/provider_hub/kinds/subtitle_provider.py bazarr/provider_hub/kinds/transcriber.py \
     bazarr/provider_hub/kinds/translator.py bazarr/provider_hub/kinds/live.py \
     bazarr/provider_hub/kinds/post_processor.py bazarr/provider_hub/kinds/workflow.py \
     bazarr/provider_hub/kinds/extension.py /opt/provider_hub/kinds/
COPY bazarr/provider_hub/sdk_dist /opt/provider_hub/sdk_dist
COPY docker/catalog-pin.lock.json /opt/catalog-pin.lock.json
COPY docker/plugin-catalog-pin.lock.json /opt/plugin-catalog-pin.lock.json

RUN python -I /opt/catalog_floor.py build \
        --lock /opt/catalog-pin.lock.json \
        --signing-dir /opt/provider_hub \
        --dest /app/bazarr/catalog_floor \
        --runtime-seed \
        --expect-root-owner \
    && python -I /opt/catalog_floor.py build \
        --lock /opt/plugin-catalog-pin.lock.json \
        --signing-dir /opt/provider_hub \
        --dest /app/bazarr/plugin_catalog_floor \
        --runtime-seed \
        --expect-root-owner

# =============================================================================
# Stage 4: Production Image
# =============================================================================
FROM python:3.15-slim-trixie AS production

ARG BAZARR_VERSION
ARG BUILD_DATE
ARG VCS_REF

LABEL org.opencontainers.image.title="Bazarr+" \
      org.opencontainers.image.description="Self-hosted subtitles for movies, TV and sports, with or without Sonarr, Radarr or Sportarr. Search on demand, or automate downloads, sync and AI translation. No tracking." \
      org.opencontainers.image.version="${BAZARR_VERSION}" \
      org.opencontainers.image.created="${BUILD_DATE}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.url="https://github.com/LavX/bazarr" \
      org.opencontainers.image.source="https://github.com/LavX/bazarr" \
      org.opencontainers.image.documentation="https://lavx.github.io/bazarr/guides/getting-started.html" \
      org.opencontainers.image.vendor="LavX" \
      org.opencontainers.image.licenses="GPL-3.0"

# Install runtime dependencies. RAR archives from subtitle providers are
# extracted via unar (from Debian main); unrar is used instead when an
# operator installs it, since it is not in Debian main. p7zip-full stays for
# zip/7z archives and as the last-resort RAR fallback in init_binaries().
# postgresql-client supplies pg_dump and pg_restore, which backup and restore
# shell out to when the instance runs on PostgreSQL. Without them a PostgreSQL
# backup refuses to run at all, so they belong in the image rather than in the
# operator's setup notes. Debian's client puts a version-selecting perl wrapper
# in front of the binaries, which is where most of its ~40 MB goes; taking the
# binaries out of the package by hand would save that but would stop them
# getting security updates with the rest of the image.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libxml2 \
    libxslt1.1 \
    libpq5 \
    mediainfo \
    p7zip-full \
    postgresql-client \
    unar \
    bash \
    util-linux \
    curl \
    && test -x /usr/bin/setpriv \
    && mkdir -p /config /defaults \
    && groupadd -g 1000 bazarr \
    && useradd -u 1000 -g bazarr -d /config -s /bin/bash bazarr

# Copy Python packages from builder (changes rarely)
COPY --from=python-builder /install /usr/local
COPY --from=alass-builder /usr/local/cargo/bin/alass-cli /usr/local/bin/alass-cli
RUN ln -s /usr/local/bin/alass-cli /usr/local/bin/alass

# PID 1 is tini. Without an init, the Python supervisor is PID 1, and a process
# that is orphaned inside the container (a plugin worker whose parent died, a
# grandchild left behind by a worker that was killed) is re-parented to it,
# never reaped, and stays a zombie until the container stops. tini reaps those
# and passes SIGTERM and SIGINT on to the supervisor. entrypoint.sh starts it
# as the last step, after the PUID:PGID drop: tini then runs as the same user as
# the supervisor, so forwarding a signal needs no CAP_KILL, which the hardened
# compose files drop. Debian's package, not a downloaded binary, so it gets
# security updates with the rest of the image. The version is pinned: the
# candidate must equal TINI_VERSION, optionally followed by Debian's
# binary-only rebuild suffix (+bN), or the build fails, and it fails too if tini
# is not where entrypoint.sh expects it.
# Override the default /bin/sh -c shell in production so piped RUN checks
# (such as apt-cache policy | sed) fail closed on upstream pipe errors.
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

ARG TINI_VERSION=0.19.0-3
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update \
    && tini_re="$(printf '%s' "${TINI_VERSION}" | sed 's/\./\\./g')" \
    && tini_candidate="$(apt-cache policy tini | sed -n 's/^  Candidate: //p')" \
    && printf '%s\n' "${tini_candidate}" | grep -Eq "^${tini_re}(\+b[0-9]+)?\$" \
    && apt-get install -y --no-install-recommends "tini=${tini_candidate}" \
    && test -x /usr/bin/tini \
    && /usr/bin/tini --version

# Copy entrypoint and supervisor scripts (changes rarely)
COPY docker/entrypoint.sh /entrypoint.sh
COPY docker/supervisor.py /app/bazarr/docker/supervisor.py
RUN chmod +x /entrypoint.sh

# Set work directory
WORKDIR /app/bazarr

# Copy Bazarr-owned compatibility libraries before main app code
COPY custom_libs ./custom_libs
COPY migrations ./migrations

# The catalog release floor lives beside the application tree, outside the
# /config volume, root-owned and read-only: files 0444, directories and
# runtime environment executables 0555. Set the top directory's mode after
# the COPY and assert every mode and owner. Runtime never writes here.
COPY --from=catalog-floor /app/bazarr/catalog_floor ./catalog_floor
COPY --from=catalog-floor /app/bazarr/plugin_catalog_floor ./plugin_catalog_floor
RUN chmod 0555 /app/bazarr/catalog_floor /app/bazarr/plugin_catalog_floor \
    && test -z "$(find /app/bazarr/catalog_floor ! -user root -print -quit)" \
    && test -z "$(find /app/bazarr/catalog_floor -type f ! -perm 0444 \
        \( ! -path '/app/bazarr/catalog_floor/runtime/shared_envs/*' -o ! -perm 0555 \) -print -quit)" \
    && test -z "$(find /app/bazarr/catalog_floor -type d ! -perm 0555 -print -quit)" \
    && test -z "$(find /app/bazarr/catalog_floor ! -type f ! -type d -print -quit)" \
    && test -f /app/bazarr/catalog_floor/catalog.json \
    && test -z "$(find /app/bazarr/plugin_catalog_floor ! -user root -print -quit)" \
    && test -z "$(find /app/bazarr/plugin_catalog_floor -type f ! -perm 0444 \
        \( ! -path '/app/bazarr/plugin_catalog_floor/runtime/shared_envs/*' -o ! -perm 0555 \) -print -quit)" \
    && test -z "$(find /app/bazarr/plugin_catalog_floor -type d ! -perm 0555 -print -quit)" \
    && test -z "$(find /app/bazarr/plugin_catalog_floor ! -type f ! -type d -print -quit)" \
    && test -f /app/bazarr/plugin_catalog_floor/catalog.json

# Copy main application code (changes most frequently - keep at end)
COPY bazarr.py ./
COPY bazarr ./bazarr

RUN test -n "${BAZARR_VERSION}" && test -n "${VCS_REF}" && test -n "${BUILD_DATE}" \
    || { echo 'BAZARR_VERSION, VCS_REF and BUILD_DATE are required build args' >&2; exit 1; }

# Verify the seeds against the final interpreter and stamped host version.
RUN PYTHONPATH=/app/bazarr/bazarr python -B -c \
    'import sys; from pathlib import Path; from provider_hub.seed import check_image_interpreter; check_image_interpreter(Path("catalog_floor"), sys.argv[1]); check_image_interpreter(Path("plugin_catalog_floor"), sys.argv[1])' \
    "${BAZARR_VERSION}"

# Write version to VERSION file so bazarr/main.py can read it
RUN echo "${BAZARR_VERSION}" > /app/bazarr/VERSION

# Write build stamp so System Status can show the commit and the build date
RUN printf 'commit=%s\ndate=%s\n' "${VCS_REF}" "${BUILD_DATE}" > /app/bazarr/BUILD

# Copy package identification file (shows version in System Status)
COPY package_info /app/bazarr/package_info

# Copy pre-built frontend (built in GitHub Actions workflow for caching)
# This layer only rebuilds when frontend/build changes
COPY frontend/build ./frontend/build

# The application tree belongs to root and to nobody else. Bazarr runs as
# PUID:PGID, and a runtime user who can write /app/bazarr can replace the code
# the host imports on its next restart, which would leave the Provider Hub's
# worker subprocess a fault boundary rather than a security one. Everything
# written at runtime lives under /config instead.
#
# COPY already lands as root:root, so this asserts the property rather than
# imposing it: a chown -R here would rewrite the metadata of every file and add
# a second copy of the whole tree to the image for no gain. The build fails if
# anything under /app is owned by someone else or is group/other writable.
RUN test -z "$(find /app \( ! -user root -o -perm /go=w \) -print -quit)"

# Set environment variables
ENV HOME="/config" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2

# glibc gives every thread its own malloc arena, up to 8 per core, and each one
# reserves address space that shows up as RSS as it is touched. The web server
# alone parks a thread per open browser tab for its event stream, so a normal
# session runs well over a hundred threads and pays for a heap arena on most of
# them. Two arenas is the usual server setting: it costs a little allocator
# contention under heavy concurrent allocation, which this workload does not do,
# and it stops resident memory scaling with thread count.
#
# Override it at runtime if you are profiling and want glibc's default back.

# Volume for persistent data
VOLUME /config

# Expose port
EXPOSE 6767

# Health check. The supervisor listens on general.port (6767 unless changed)
# and writes the port it bound to /tmp/bazarr-supervisor.port, so the check
# follows a changed port and never probes another instance that shares the
# network namespace. The check runs as root and the file is writable by the
# app user, so anything but a port number there fails the check instead of
# reaching curl.
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD port=$(cat /tmp/bazarr-supervisor.port 2>/dev/null || echo 6767); case "$port" in ""|*[!0-9]*) exit 1 ;; esac; curl -sf "http://localhost:$port/_supervisor/status" | grep -q '"running"' || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python", "docker/supervisor.py", "--no-update", "--config", "/config"]
