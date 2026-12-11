#!/usr/bin/env python3
# coding=utf-8
"""Decide what one CI run has to do, and hand the answer to the jobs after it.

Every job in .github/workflows/ci.yml that runs tests waits on this script's
`plan` step and reads six outputs from it:

- `docs`: "true" when a pull request touches documentation, or one of the
  documents a test reads, which starts the docs job.
- `frontend`: "true" when a change can affect the frontend checks, Vitest
  suites, or coverage, or when the change list cannot be read.
- `backend`: "true" when a change can affect backend code, backend tests, or
  shared tooling/workflow files, or when the change list cannot be read.
- `ui_build`: "true" whenever `frontend` or `backend` is "true" (backend tests
  also mount the built UI bundle).
- `python`: the JSON list of Python versions the backend jobs run on. A pull
  request into anything but master gets one version, the one the Docker image
  ships, because that is the interpreter users run. Everything else gets the
  full matrix: pushes to master, the release pull request into master, the
  weekly schedule and a manual run.
- `hero`: "true" when the change touches what the Release hero job builds
  from, and on the release pull request into master, the weekly schedule and
  a manual run. That job type-checks scripts/release/hero and renders one
  still of it.

The script fails towards running more. Anything it cannot work out, a missing
parent commit, an unreadable event payload, an empty change list, yields
`frontend=true`, `backend=true`, `ui_build=true`, `hero=true`, and the full
matrix. The only thing that can switch suites off is a change list the script
read in full and classified cleanly.

tests/bazarr/test_ci_guard_list.py imports this file and checks that no test
file, no Python file and none of the files the tests read can ever be skipped
untested, and that the version list is never empty.
tests/bazarr/test_ci_plan.py checks the decisions themselves.
"""

import fnmatch
import json
import os
import pathlib
import re
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

# Every version the backend supports. The Docker image's version must be one
# of them; the guard checks that too.
FULL_MATRIX = ("3.12", "3.13", "3.14", "3.15")

# What counts as documentation. fnmatch semantics, so `*` crosses directories.
DOCS_PATTERNS = (
    "docs/*",
    "*.md",
    "site/*",
)

# Files that look like documentation and are read by a test, so a change to
# one of them has to run the backend. tests/bazarr/test_container_hardening.py
# parses the compose block out of the README and checks the installer and the
# getting-started guide for the same hardening. tests/bazarr/test_installer_backup.py
# runs the installer's backup and the migration guide's backup and restore commands.
TESTED_DOCUMENTS = frozenset(
    {
        "README.md",
        "site/install.sh",
        "site/guides/getting-started.html",
        "site/guides/migration.html",
    }
)

# Trees that are never documentation, whatever the file inside them is called:
# a Markdown fixture under tests/ is test input, and a README inside a source
# tree ships with the code it sits next to.
CODE_TREES = ("tests/", "bazarr/", "custom_libs/", "migrations/", "frontend/src/")

FRONTEND_TREES = ("frontend/",)
BACKEND_TREES = (
    "bazarr/",
    "tests/",
    "custom_libs/",
    "migrations/",
    "packaging/",
    "scripts/ci/",
    "docker/",
    "dev-setup/",
)
BACKEND_FILES = frozenset(
    {
        "requirements.txt",
        "dev-requirements.txt",
        "postgres-requirements.txt",
        "Dockerfile",
        ".hadolint.yaml",
        "pyproject.toml",
        "pyrightconfig.json",
        "ruff.toml",
        ".basedpyright/baseline.json",
        "bazarr.py",
        "sonar-project.properties",
    }
)
CI_SHARED_FILES = frozenset(
    {
        ".github/workflows/ci.yml",
        ".github/scripts/ci_plan.py",
        ".pre-commit-config.yaml",
        "frontend/.nvmrc",
    }
)

# What the Release hero job builds from: the Remotion project, the brand font
# its still copies in from site/fonts/, the Node version it installs, and the
# job and planner that start it.
HERO_TREES = ("scripts/release/hero/", "site/fonts/")
HERO_FILES = frozenset(
    {
        ".github/workflows/ci.yml",
        ".github/scripts/ci_plan.py",
        "frontend/.nvmrc",
    }
)


def is_documentation(path: str) -> bool:
    """Whether a change to this repository-relative path cannot affect a test."""
    path = path.strip()
    if not path or path in TESTED_DOCUMENTS:
        return False
    if path.startswith(CODE_TREES) or path.endswith(".py"):
        return False
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in DOCS_PATTERNS)


def _classify_path(path: str, event: str, base_ref: str) -> tuple[bool, bool]:
    """Return (needs_frontend, needs_backend) for a single repository path."""
    path = path.strip()
    if not path:
        return (True, True)
    if is_documentation(path):
        return (False, False)
    if path in TESTED_DOCUMENTS:
        # On pull requests not targeting master, the docs job runs the
        # container hardening, installer backup, and README CPU baseline checks.
        if event == "pull_request" and base_ref != "master":
            return (False, False)
        return (False, True)
    if path in CI_SHARED_FILES:
        return (True, True)
    if path.startswith("scripts/release/hero/") and not path.endswith((".py", ".sh")):
        return (False, False)
    if path.startswith(FRONTEND_TREES) and not path.endswith((".py", ".sh")):
        return (True, False)
    if (
        path.startswith(BACKEND_TREES)
        or path in BACKEND_FILES
        or path.endswith((".py", ".sh"))
        or path.startswith((".github/", ".husky/"))
    ):
        return (False, True)
    return (True, True)


def touches_hero(path: str) -> bool:
    """Whether a change to this path can break the Release hero job."""
    path = path.strip()
    return path in HERO_FILES or path.startswith(HERO_TREES)


def needs_docs_check(path: str) -> bool:
    """Whether the docs job checks this path: documentation, and the documents a
    test reads, which run the suites too but are still text a reader sees."""
    return path.strip() in TESTED_DOCUMENTS or is_documentation(path)


def docker_python(dockerfile: pathlib.Path = REPO_ROOT / "Dockerfile") -> str:
    """The Python version the production image is built on, or "" if unreadable."""
    try:
        text = dockerfile.read_text()
    except OSError:
        return ""
    match = re.search(r"^FROM\s+python:(\d+\.\d+)", text, flags=re.MULTILINE)
    return match.group(1) if match else ""


def plan(event: str, base_ref: str, changed, image_python: str = None) -> dict:
    """What a run for this event and change list has to do.

    `changed` is the list of changed paths, or None when it could not be read.
    """
    if image_python is None:
        image_python = docker_python()
    files = [path for path in (changed or []) if path.strip()]
    checked = any(needs_docs_check(path) for path in files)

    if changed is None or not files:
        frontend = True
        backend = True
    else:
        frontend = False
        backend = False
        for path in files:
            need_fe, need_be = _classify_path(path, event, base_ref)
            frontend = frontend or need_fe
            backend = backend or need_be

    ui_build = frontend or backend
    one_version = (
        event == "pull_request"
        and base_ref != "master"
        and image_python in FULL_MATRIX
        and changed is not None
        and bool(files)
    )
    return {
        # An unreadable change list starts the docs job too, which then fails
        # loudly for the same reason instead of being skipped in silence.
        "docs": event == "pull_request" and (changed is None or checked),
        "frontend": frontend,
        "backend": backend,
        "ui_build": ui_build,
        "python": [image_python] if one_version else list(FULL_MATRIX),
        "hero": (
            not files
            or event in ("schedule", "workflow_dispatch")
            or (event == "pull_request" and base_ref == "master")
            or any(touches_hero(path) for path in files)
        ),
    }


def _git(*args: str):
    result = subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True
    )
    return result.stdout if result.returncode == 0 else None


def changed_files(event: str, payload: dict):
    """Paths this run's change touches, or None when they cannot be read in full.

    A pull request is checked out as GitHub's merge commit, whose first parent
    is the tip of the base branch, so HEAD^1..HEAD is exactly what merging the
    pull request would change. A push compares against the commit the branch
    pointed at before, fetched on demand when it is not in the shallow clone.
    """
    if event == "pull_request":
        base = "HEAD^1"
    elif event == "push":
        base = str(payload.get("before") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", base) or set(base) == {"0"}:
            return None
        if _git("cat-file", "-e", base + "^{commit}") is None:
            _git("fetch", "--no-tags", "--depth=1", "origin", base)
    else:
        return None
    listing = _git("diff", "--name-only", "--no-renames", base, "HEAD")
    if listing is None:
        return None
    return [line for line in listing.splitlines() if line.strip()]


def main() -> int:
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    base_ref = os.environ.get("GITHUB_BASE_REF", "")
    payload = {}
    try:
        with open(os.environ.get("GITHUB_EVENT_PATH", ""), encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        pass

    changed = changed_files(event, payload)
    decision = plan(event, base_ref, changed)

    outputs = {
        "docs": "true" if decision["docs"] else "false",
        "frontend": "true" if decision["frontend"] else "false",
        "backend": "true" if decision["backend"] else "false",
        "ui_build": "true" if decision["ui_build"] else "false",
        "python": json.dumps(decision["python"]),
        "hero": "true" if decision["hero"] else "false",
    }
    lines = [f"{key}={value}" for key, value in outputs.items()]
    print("\n".join(lines))
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        read = (
            "could not be read, so everything runs"
            if changed is None
            else (f"{len(changed)} changed file(s)")
        )
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(
                f"### CI plan\n\n- Event: `{event}`, base `{base_ref or '-'}`\n"
                f"- Change: {read}\n"
                f"- Frontend: {'run' if decision['frontend'] else 'skipped'}\n"
                f"- Backend: {'run' if decision['backend'] else 'skipped'}\n"
                f"- UI build: {'run' if decision['ui_build'] else 'skipped'}\n"
                f"- Docs checks: {'run' if decision['docs'] else 'not needed'}\n"
                f"- Python: {', '.join(decision['python'])}\n"
                f"- Release hero: {'run' if decision['hero'] else 'not needed'}\n"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
