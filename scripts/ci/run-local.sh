#!/usr/bin/env bash
# Run the pull request CI pipeline on this machine, in parallel.
#
# Mirrors .github/workflows/ci.yml for a pull request into development: the
# frontend build, checks, unit tests and coverage floor; ruff and every backend
# pytest group, with the isolation files each in their own process; the
# application startup check; and the docs checks against origin/development.
# The Release hero job runs too when the change touches what it builds from.
# The suites are read out of ci.yml, so nothing here lists a test file.
#
# Usage: scripts/ci/run-local.sh [--backend-only | --frontend-only]
#                                [--python VERSION] [--jobs N] [--hero]
#                                [--full-frontend]
#
#   --backend-only   ruff, pytest groups and the startup check (reuses a current
#                    frontend/build when available, otherwise builds the UI once)
#   --frontend-only  frontend build, checks, tests and coverage
#   --python X.Y     backend interpreter; default: the Docker image's version
#   --jobs N         processes at a time; default: the number of CPUs
#   --hero           run Release hero even when nothing it builds from changed
#   --full-frontend  force frontend checks, tests and coverage even when
#                    frontend/ is untouched in the branch diff
#
# Needs python X.Y (found through uv when it is installed), node and pnpm, and
# docker for a throwaway PostgreSQL 16 on a random local port, removed on exit.
# The virtualenv is cached under ~/.cache/bazarr-ci and rebuilt when the
# requirements change. Exits non-zero when anything fails.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# A background launch (nohup, a detached terminal, `( cmd & )` from a
# non-interactive shell) starts this script with SIGHUP or SIGINT
# ignored, and every job it runs inherits those dispositions. A signal ignored on
# entry to a shell cannot be trapped again, so the installer's HUP and INT traps
# never engage and its tests fail however the suite itself was launched. Bash
# cannot reset the disposition, so re-exec through python, which can, and land
# back here with the marker set. Without python3 the launch runs as it did before.
# A mirror launched with
# `( cmd & )` from a non-interactive shell now stops on a Ctrl-C sent to the
# foreground.
if [[ -z "${BAZARR_CI_SIGHUP_RESET:-}" ]] && command -v python3 >/dev/null; then
  BAZARR_CI_SIGHUP_RESET=1 exec python3 "$ROOT/scripts/ci/reset_sighup.py" \
    "$ROOT/scripts/ci/$(basename "${BASH_SOURCE[0]}")" "$@"
fi

MODE=all
PYTHON_VERSION=""
_NPROC="$(nproc 2>/dev/null || echo 4)"
# Cap default concurrency below logical thread count to avoid SMT/Postgres thrashing;
# pass --jobs N to override explicitly.
JOBS="$(( (_NPROC * 3 + 3) / 4 ))"
if (( JOBS > 10 )); then JOBS=10; fi
if (( JOBS < 4 )); then JOBS="$_NPROC"; fi
HERO=()
FULL_FRONTEND=()

# Scrub ambient proxy and custom CA variables so localhost HTTP/TLS/sandbox
# tests do not route loopback calls through a host proxy or fail default CA
# verification. Set BAZARR_CI_KEEP_PROXY=1 to keep them.
if [[ "${BAZARR_CI_KEEP_PROXY:-0}" != "1" ]]; then
  unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY \
        no_proxy NO_PROXY SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE \
        CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS
fi

# Prefer the Node version pinned in frontend/.nvmrc when installed under nvm.
if [[ -f "$ROOT/frontend/.nvmrc" ]]; then
  _NVMRC_VER="$(tr -d '[:space:]' < "$ROOT/frontend/.nvmrc")"
  _NVM_BIN="${NVM_DIR:-$HOME/.nvm}/versions/node/v${_NVMRC_VER#v}/bin"
  if [[ -d "$_NVM_BIN" ]]; then
    export PATH="$_NVM_BIN:$PATH"
  fi
fi

usage() { sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backend-only) MODE=backend ;;
    --frontend-only) MODE=frontend ;;
    --python) PYTHON_VERSION="${2:?--python needs a version, such as 3.13}"; shift ;;
    --python=*) PYTHON_VERSION="${1#*=}" ;;
    --jobs) JOBS="${2:?--jobs needs a number}"; shift ;;
    --jobs=*) JOBS="${1#*=}" ;;
    --hero) HERO=(--hero) ;;
    --full-frontend) FULL_FRONTEND=(--full-frontend) ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

STARTED=$(date +%s)
CACHE="${BAZARR_CI_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/bazarr-ci}"
mkdir -p "$CACHE"

# Force TMPDIR onto a fresh, letters-only directory under /tmp so pytest never
# inherits a cross-filesystem /var/tmp (btrfs st_dev mismatches) or a numeric
# temp folder name (such as pytest-1932) that guessit parses as a movie year.
_make_neutral_tmp() {
  local suffix dir
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    suffix="$(python3 -c 'import secrets, string; print("".join(secrets.choice(string.ascii_lowercase) for _ in range(10)))' 2>/dev/null || printf 'localrun')"
    dir="/tmp/bazarr-ci-${suffix}"
    if mkdir -m 700 "$dir" 2>/dev/null; then
      printf '%s\n' "$dir"
      return 0
    fi
  done
  mktemp -d /tmp/bazarr-ci-XXXXXX
}

WORK="$(_make_neutral_tmp)"
export TMPDIR="$WORK/tmp"
mkdir -m 700 "$TMPDIR"
LOGS="$CACHE/logs/$(date +%Y%m%d-%H%M%S)-$$"
PG_NAME=""

cleanup() {
  local rc=$?
  if [[ -n "$PG_NAME" ]]; then
    docker rm -f "$PG_NAME" >/dev/null 2>&1 || true
  fi
  if [[ -n "${WORK:-}" && -d "$WORK" ]]; then
    chmod -R u+w "$WORK" 2>/dev/null || true
    rm -rf "$WORK" 2>/dev/null || true
  fi
  return "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

say() { printf '==> %s\n' "$*"; }

if [[ -z "$PYTHON_VERSION" ]]; then
  PYTHON_VERSION="$(sed -nE 's/^FROM[[:space:]]+python:([0-9]+\.[0-9]+).*/\1/p' "$ROOT/Dockerfile" | head -n1)"
fi

if git -C "$ROOT" rev-parse --verify -q origin/development >/dev/null; then
  DOCS_BASE=origin/development
else
  DOCS_BASE=HEAD
fi

ARGS=(--mode "$MODE" --python "$PYTHON_VERSION" --jobs "$JOBS" --logs "$LOGS"
      --work "$WORK" --history "$CACHE/durations.json" --docs-base "$DOCS_BASE"
      ${HERO[@]+"${HERO[@]}"} ${FULL_FRONTEND[@]+"${FULL_FRONTEND[@]}"})

if [[ "$MODE" != frontend ]]; then
  PYTHON=""
  if command -v uv >/dev/null; then
    # The newest installed patch release, as setup-python picks in CI; a
    # release candidate earlier on PATH would otherwise win.
    PYTHON="$(uv python list "$PYTHON_VERSION" --only-installed --output-format json 2>/dev/null \
      | python3 -c '
import json, re, sys
entries = [e for e in json.load(sys.stdin)
           if e.get("implementation") == "cpython" and e.get("variant", "default") == "default"]
def key(e):
    parts = re.findall(r"\d+|[a-z]+", e["version"])
    final = not re.search(r"[a-z]", e["version"])
    return ([int(p) for p in parts[:3] if p.isdigit()], final)
if entries:
    print(max(entries, key=key)["path"])
' 2>/dev/null || true)"
  fi
  if [[ -z "$PYTHON" ]]; then
    PYTHON="$(command -v "python$PYTHON_VERSION" || true)"
  fi
  if [[ -z "$PYTHON" ]] || ! "$PYTHON" -c "import sys; sys.exit(f'{sys.version_info[0]}.{sys.version_info[1]}' != '$PYTHON_VERSION')"; then
    echo "Python $PYTHON_VERSION was not found. Install it, or pass --python." >&2
    exit 1
  fi

  VENV="$CACHE/venv-$PYTHON_VERSION"
  VENV_STAMP="$(cat "$ROOT/requirements.txt" "$ROOT/dev-requirements.txt" "$ROOT/postgres-requirements.txt" \
    <("$PYTHON" -VV) <(echo "$PYTHON") | sha256sum | cut -c1-16)"
  if [[ "$(cat "$VENV/.bazarr-ci-stamp" 2>/dev/null)" != "$VENV_STAMP" ]]; then
    say "Creating the Python $PYTHON_VERSION virtualenv in $VENV"
    rm -rf "$VENV"
    if command -v uv >/dev/null; then
      uv venv -q --seed --python "$PYTHON" "$VENV"
    else
      "$PYTHON" -m venv "$VENV"
    fi
    # The same installs as the CI backend jobs. Combined into one resolver pass
    # on a single line so ci_guard_list's check sees postgres-requirements.txt.
    "$VENV/bin/pip" install -q -r "$ROOT/requirements.txt" -r "$ROOT/dev-requirements.txt" -r "$ROOT/postgres-requirements.txt"
    "$VENV/bin/pip" install -q --no-deps signalrcore==1.0.2
    echo "$VENV_STAMP" > "$VENV/.bazarr-ci-stamp"
  fi
  ORCHESTRATOR_PYTHON="$VENV/bin/python"

  say "Preflight: ruff check and ruff format --check"
  (cd "$ROOT" && "$VENV/bin/ruff" check . && "$VENV/bin/ruff" format --check .)
else
  ORCHESTRATOR_PYTHON="$(command -v python3)"
  "$ORCHESTRATOR_PYTHON" -c "import yaml" 2>/dev/null || {
    echo "--frontend-only reads ci.yml and needs PyYAML for python3" >&2; exit 1; }
fi

RUN_FRONTEND_SUITE=1
NEED_UI_BUILD=1
while IFS='=' read -r _plan_key _plan_val; do
  case "$_plan_key" in
    RUN_FRONTEND_SUITE) RUN_FRONTEND_SUITE="$_plan_val" ;;
    NEED_UI_BUILD) NEED_UI_BUILD="$_plan_val" ;;
  esac
done < <("$ORCHESTRATOR_PYTHON" "$ROOT/scripts/ci/local_ci.py" \
  --print-frontend-plan --mode "$MODE" --python "$PYTHON_VERSION" \
  --logs "$LOGS" --work "$WORK" --docs-base "$DOCS_BASE" \
  ${FULL_FRONTEND[@]+"${FULL_FRONTEND[@]}"})

if [[ "$RUN_FRONTEND_SUITE" == "1" || "$NEED_UI_BUILD" == "1" ]]; then
  command -v pnpm >/dev/null || { echo "pnpm is required (node from frontend/.nvmrc; corepack enable provides it)" >&2; exit 1; }
  LOCK_STAMP="$(cat "$ROOT/frontend/pnpm-lock.yaml" "$ROOT/frontend/pnpm-workspace.yaml" <(node --version) | sha256sum | cut -c1-16)"
  if [[ "$(cat "$ROOT/frontend/node_modules/.bazarr-ci-stamp" 2>/dev/null)" != "$LOCK_STAMP" ]]; then
    say "Installing frontend dependencies (pnpm install --frozen-lockfile)"
    (cd "$ROOT/frontend" && pnpm install --frozen-lockfile --reporter=silent)
    echo "$LOCK_STAMP" > "$ROOT/frontend/node_modules/.bazarr-ci-stamp"
  fi
  if [[ "$RUN_FRONTEND_SUITE" == "0" ]]; then
    say "Frontend untouched vs $DOCS_BASE; building UI once for backend and skipping frontend checks/tests/coverage (pass --full-frontend to force)"
  fi
else
  say "Frontend untouched vs $DOCS_BASE and frontend/build is current; skipping pnpm install and frontend suites (pass --full-frontend to force)"
fi

if [[ "$MODE" != frontend ]]; then
  command -v docker >/dev/null || { echo "docker is required for the PostgreSQL suites" >&2; exit 1; }
  # A name of our own, so the containers this machine may already run
  # (bazarr, bazarr-standalone, bazarr-atlas) are never touched.
  PG_NAME="bazarr-ci-local-$$-$RANDOM"
  say "Starting a throwaway PostgreSQL 16 ($PG_NAME)"
  docker run -d --rm --name "$PG_NAME" \
    -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=bazarr_test \
    --tmpfs /var/lib/postgresql/data \
    -p 127.0.0.1::5432 postgres:16-alpine \
    -c fsync=off \
    -c synchronous_commit=off \
    -c full_page_writes=off \
    -c checkpoint_timeout=1h \
    -c max_connections=250 \
    -c shared_buffers=256MB \
    -c work_mem=16MB >/dev/null
  for _ in $(seq 1 60); do
    if docker exec "$PG_NAME" pg_isready -q -h 127.0.0.1 -U postgres 2>/dev/null; then
      break
    fi
    sleep 1
  done
  docker exec "$PG_NAME" pg_isready -q -h 127.0.0.1 -U postgres
  PG_PORT="$(docker port "$PG_NAME" 5432/tcp | head -n1 | sed 's/.*://')"
  CREATE=()
  for index in $(seq 1 "$JOBS"); do
    CREATE+=(-c "CREATE DATABASE bazarr_test_$index")
  done
  docker exec "$PG_NAME" psql -q -U postgres "${CREATE[@]}" >/dev/null
  ARGS+=(--venv "$VENV" --pg-port "$PG_PORT" --databases "$JOBS")
fi

say "Setup took $(( $(date +%s) - STARTED ))s"
status=0
"$ORCHESTRATOR_PYTHON" "$ROOT/scripts/ci/local_ci.py" "${ARGS[@]}" || status=$?
say "Total, setup included: $(( $(date +%s) - STARTED ))s. Logs: $LOGS"
exit "$status"
