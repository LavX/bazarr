FROM node:22-bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 \
    OPENCODE_DISABLE_AUTOUPDATE=1 \
    HOME=/tmp/harness-home \
    HARNESS_STATE_DIR=/tmp/harness-state \
    HARNESS_PORT=8195

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    git \
    python3 \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g --ignore-scripts \
    @anthropic-ai/claude-code@2.1.337 \
    @openai/codex@0.174.0 \
    @opencode/cli@2.4.5 \
    && node "$(npm root -g)/@anthropic-ai/claude-code/install.cjs" \
    && node "$(npm root -g)/@opencode/cli/postinstall.mjs" \
    && npm cache clean --force

WORKDIR /app
COPY --chmod=0555 server.py /app/server.py

RUN chmod 0555 /app

USER 1000:1000
EXPOSE 8195

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8195/health',timeout=3).status==200 else 1)"

ENTRYPOINT ["python3", "-I", "/app/server.py"]
