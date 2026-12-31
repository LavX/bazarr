#!/usr/bin/env python3
# coding=utf-8
"""Run the pull request pipeline from .github/workflows/ci.yml on this machine.

Started by scripts/ci/run-local.sh, which prepares the virtualenv, node_modules
and a throwaway PostgreSQL first. The suites are read out of ci.yml rather than
listed here, so the two cannot drift apart: every `run:` step of every backend
job is run as written, except the setup steps the virtualenv already covers,
and the per-file isolation loops are unrolled so their files run in parallel,
each in its own pytest process and against its own database.

The frontend runs the steps of the Frontend build and Frontend checks jobs as
written. The unit tests run the way CI runs them: every shard of the Frontend
tests job writes its blob report, and the Frontend coverage step then merges
the reports and checks the coverage floor, both as written in ci.yml. The shards
write into the folder their job uploads and the coverage job downloads into,
so a report that lands anywhere else fails here as it fails in CI.

The Release hero job runs its steps as written, one after another, when the
working tree changes what it builds from compared with --docs-base, by the
planner's own rule, or when --hero asks for it.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PLANNER = ROOT / ".github" / "scripts" / "ci_plan.py"
ISOLATION_RUNNER = ROOT / ".github" / "scripts" / "run_isolation_shard.py"
HERO_JOB = "release-hero"
HERO_DIR = ROOT / "scripts" / "release" / "hero"
HERO_STAMP = HERO_DIR / "node_modules" / ".bazarr-ci-stamp"
# Headless Chrome, rendering the still, is the one hero step that loads a
# machine's cores, so the worker budget counts it at this weight rather than
# at whatever weight Task defaults to next.
HERO_RENDER_WEIGHT = 1

# Rough first-run estimates in seconds, so the longest work starts first. Every
# run records what each task really took and later runs use that instead.
DEFAULT_ESTIMATES = {"loop": 30.0, "step": 120.0, "vitest": 300.0}
# The step every backend task waits for, as CI's backend jobs wait for the job.
UI_BUILD = "Frontend build: Build"
_PROXY_AND_CA_VARS = (
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
)
_HEAVY_ISOLATION_WEIGHT = {
    "tests/bazarr/test_provider_hub_worker_pool.py": 2,
}
_PYTEST_VALUE_OPTS = frozenset(
    {
        "-p",
        "-k",
        "-m",
        "-n",
        "--dist",
        "-W",
        "-r",
        "--tb",
        "--rootdir",
        "--basetemp",
        "--color",
        "--durations",
        "--maxfail",
        "--log-level",
        "--junitxml",
        "--cov",
        "--cov-report",
        "--cov-config",
        "--ignore",
        "--deselect",
    }
)


def _needs_ui_build(script: str) -> bool:
    """Whether a backend step mounts or inspects frontend/build."""
    lines = _logical_lines(script)
    if not lines:
        return True
    static_prefixes = (
        "ruff ",
        "basedpyright",
        "python3 .github/scripts/run_deptry.py",
        "git ls-files",
        "python3 packaging/",
    )
    if all(line.startswith(static_prefixes) for line in lines):
        return False
    if any("tests/compat/" in line for line in lines) and not any(
        "tests/bazarr/" in line for line in lines
    ):
        return False
    return True


def _split_pytest_step(
    script: str, py_exe: str, max_chunks: int
) -> tuple[list[tuple[str, list[str]]], int] | None:
    """Split a large single-command multi-file pytest step into balanced chunks.

    Returns ``(chunks, weight)`` or ``None`` if the step is not a plain single
    pytest command. For large file lists (> 8 files), strips ``-n``/``--dist``
    so ``local_ci.py`` schedules balanced chunks directly without xdist CPU
    oversubscription. For smaller xdist commands, caps ``-n auto`` to match the
    local scheduler's worker budget.
    """
    lines = _logical_lines(script)
    # Ignore a leading `pip install ...` when the venv already provides it.
    run_lines = [line for line in lines if not line.startswith("pip install ")]
    if len(run_lines) != 1:
        return None
    line = run_lines[0]
    if any(op in line for op in ("&&", "||", ";", "|")):
        return None
    tokens = shlex.split(line)
    if not tokens or tokens[0] != "pytest":
        return None

    flags: list[str] = []
    files: list[str] = []
    has_xdist_auto = False
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in {"-n", "--dist"} and i + 1 < len(tokens):
            if tok == "-n" and tokens[i + 1] == "auto":
                has_xdist_auto = True
            i += 2
            continue
        if tok.startswith(("-n=", "--dist=")):
            if tok == "-n=auto":
                has_xdist_auto = True
            i += 1
            continue
        if tok in _PYTEST_VALUE_OPTS and i + 1 < len(tokens):
            flags.extend([tok, tokens[i + 1]])
            i += 2
            continue
        if tok.startswith("-"):
            flags.append(tok)
            i += 1
            continue
        files.append(tok)
        i += 1

    if not files:
        return None

    if len(files) > 8 and all(
        path.startswith("tests/") and path.endswith(".py") for path in files
    ):

        def _size(rel: str) -> int:
            try:
                return (ROOT / rel).stat().st_size
            except OSError:
                return 1

        num_chunks = min(max(2, max_chunks), max(2, len(files) // 14))
        ordered = sorted(files, key=lambda rel: (-_size(rel), rel))
        buckets: list[list[str]] = [[] for _ in range(num_chunks)]
        sizes = [0] * num_chunks
        for rel in ordered:
            idx = min(range(num_chunks), key=lambda k: (sizes[k], len(buckets[k]), k))
            buckets[idx].append(rel)
            sizes[idx] += _size(rel)
        chunks = [
            (
                f"shard {idx + 1}/{num_chunks}",
                [
                    py_exe,
                    "-m",
                    "pytest",
                    *flags,
                    *sorted(bucket, key=lambda rel: (Path(rel).parent.parts, rel)),
                ],
            )
            for idx, bucket in enumerate(buckets)
            if bucket
        ]
        return chunks, 1

    if has_xdist_auto:
        workers = min(2, max(1, max_chunks // 3))
        xdist_flags = ["-n", str(workers), "--dist", "loadfile"] if workers > 1 else []
        return [("", [py_exe, "-m", "pytest", *xdist_flags, *flags, *files])], workers

    return [("", [py_exe, "-m", "pytest", *flags, *files])], 1


@dataclass
class Task:
    group: str
    label: str
    argv: list
    cwd: Path = ROOT
    env: dict = field(default_factory=dict)
    weight: int = 1
    needs_db: bool = False
    after: tuple = ()
    kind: str = "step"
    key: str = ""
    # Filled in while running.
    process: object = None
    log: Path = None
    database: str = ""
    started: float = 0.0
    finished: float = 0.0
    returncode: int = None

    @property
    def passed(self):
        return self.returncode == 0


def _job_name(job_id: str, job: dict, python: str) -> str:
    name = str(job.get("name") or job_id)
    if "${{" in name:
        name = name.replace("${{ matrix.python-version }}", python)
        name = re.sub(r"\$\{\{\s*matrix\.shard\s*\}\}(?:/\d+)?", "", name)
        name = " ".join(name.split())
    if name.endswith(")"):
        idx = name.rfind("(Python ")
        if idx != -1 and ")" not in name[idx + len("(Python ") : -1]:
            return name[:idx].strip()
    return name.strip()


def _logical_lines(script: str) -> list:
    lines, pending = [], ""
    for raw in script.splitlines():
        stripped = raw.strip()
        if not pending and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            pending += stripped[:-1] + " "
            continue
        lines.append(pending + stripped)
        pending = ""
    if pending:
        lines.append(pending)
    return lines


def _unroll_loop(script: str) -> tuple:
    """(files, pytest argv template) of a `for f in ...; do pytest "$f" ...; done` step."""
    files, template, variable = [], None, None
    for line in _logical_lines(script):
        tokens = shlex.split(line)
        if tokens and tokens[0] == "for":
            variable = tokens[1]
            files = [token for token in tokens[3:] if token not in {";", "do"}]
            files = [token.rstrip(";") for token in files if token.rstrip(";")]
        elif tokens and tokens[0] == "pytest" and variable:
            template = tokens
    if not files or not template:
        raise SystemExit(f"cannot unroll the loop in:\n{script}")
    return files, template, "$" + variable


def _is_setup(script: str) -> bool:
    """Steps the virtualenv and the system packages already stand for."""
    first = _logical_lines(script)[0] if _logical_lines(script) else ""
    return first.startswith(
        ("sudo apt-get", "pip install -r", "corepack enable", "pnpm install")
    )


def _installs_node_modules(script: str) -> bool:
    """The one setup step that fills a node_modules, which is what a stamp records."""
    first = _logical_lines(script)[0] if _logical_lines(script) else ""
    return first.startswith("pnpm install")


def _ui_path(path: str, frontend_dir: Path) -> Path:
    return Path(path.replace("${{ env.UI_DIRECTORY }}", str(frontend_dir)))


def _step(job: dict, predicate) -> dict:
    return next(step for step in job.get("steps") or [] if predicate(step))


def _runs_vitest(step: dict) -> bool:
    return isinstance(step.get("run"), str) and "vitest" in step["run"]


def _uses(action: str):
    return lambda step: str(step.get("uses", "")).startswith(action + "@")


def frontend_test_tasks(
    args,
    jobs: dict,
    frontend_dir: Path,
    work: Path,
    *,
    clean_reports: bool = False,
) -> list:
    """The Frontend tests shards and the Frontend coverage merge, as CI runs them.

    Every shard runs the job's vitest step with its matrix value filled in, and
    must leave a file in the folder the job uploads, as the upload's
    `if-no-files-found: error` requires. The coverage step then runs as written,
    after all of them, in the folder the coverage job downloads the reports to.
    """
    tests, coverage = jobs["frontend-tests"], jobs["frontend-coverage"]
    upload = _step(tests, _uses("actions/upload-artifact"))
    download = _step(coverage, _uses("actions/download-artifact"))
    reports = _ui_path(upload["with"]["path"], frontend_dir)
    if reports != _ui_path(download["with"]["path"], frontend_dir):
        raise SystemExit(
            "Frontend tests uploads its blob reports from a different folder "
            "than Frontend coverage downloads them to"
        )
    # Reports left by an earlier run must not stand in for a shard that fails
    # to write one. Only delete them during a real local CI run so unit tests
    # calling build_tasks() concurrently with vitest shards never wipe live
    # blob reports in the worktree.
    if clean_reports:
        shutil.rmtree(reports, ignore_errors=True)

    shard_step = _step(tests, _runs_vitest)
    shards = [str(shard) for shard in tests["strategy"]["matrix"]["shard"]]
    job_name = _job_name("frontend-tests", tests, args.python)
    marker = "${{ matrix.shard }}"
    marker_idx = job_name.find(marker)
    group = job_name[:marker_idx].rstrip() if marker_idx != -1 else job_name
    uploaded = (
        f'test -n "$(ls -A {shlex.quote(str(reports))} 2>/dev/null)" || '
        f'{{ echo "No files were found with the provided path: {reports}"; exit 1; }}'
    )
    # The shards share the workers that one vitest run is given, so the tests
    # load the machine no more than a single run would; three shards at full
    # width each starved the slower tests past their timeouts. The first shards
    # take the remainder, so the total is the budget. A budget smaller than the
    # number of shards still gives each shard one worker, and so goes over.
    base, extra = divmod(args.vitest_workers, len(shards))
    tasks = []
    for index, shard in enumerate(shards):
        workers = max(1, base + (index < extra))
        name = shard_step.get("name", "step").replace("${{ matrix.shard }}", shard)
        # A coverage folder of its own for each shard, because vitest empties
        # that folder when it starts and the shards run side by side here.
        script = (
            shard_step["run"].replace("${{ matrix.shard }}", shard)
            + f" --coverage.reportsDirectory={shlex.quote(str(work / f'coverage-{shard}'))}"
            + f" --maxWorkers={workers}\n"
            + uploaded
        )
        tasks.append(
            Task(
                group,
                name,
                ["bash", "-e", "-c", script],
                cwd=frontend_dir,
                weight=workers,
                kind="vitest",
                key=f"{group}: {name}",
            )
        )

    merge_step = _step(coverage, _runs_vitest)
    merge_group = _job_name("frontend-coverage", coverage, args.python)
    name = merge_step.get("name", "step")
    tasks.append(
        Task(
            merge_group,
            name,
            ["bash", "-e", "-c", merge_step["run"]],
            cwd=frontend_dir,
            after=tuple(task.key for task in tasks),
            key=f"{merge_group}: {name}",
        )
    )
    return tasks


def _local_database_url(url: str, port, database: str) -> str:
    """The step's own URL, pointed at the local server and one worker's database.

    Only where it connects changes. The scheme, and with it the driver, stays
    whatever ci.yml wrote, so the mirror cannot run a driver CI does not.
    """
    parts = urlsplit(url)
    credentials, _, _ = parts.netloc.rpartition("@")
    netloc = f"127.0.0.1:{port}"
    if credentials:
        netloc = f"{credentials}@{netloc}"
    return urlunsplit(parts._replace(netloc=netloc, path=f"/{database}"))


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _changed_files_against(base: str) -> list[str] | None:
    """Tracked diff against base's merge base plus untracked files, or None on git failure."""
    if not isinstance(base, str) or not re.fullmatch(
        r"[A-Za-z0-9._/@~^][A-Za-z0-9._/@~^-]*", base
    ):
        return None

    def git(*command: str):
        result = subprocess.run(
            ["git", *command], cwd=ROOT, capture_output=True, text=True
        )
        return result.stdout if result.returncode == 0 else None

    merge_base = git("merge-base", base, "HEAD")
    commit = merge_base.strip() if merge_base else ""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    listing = git("diff", "--name-only", "--no-renames", commit, "--")
    untracked = git("ls-files", "--others", "--exclude-standard")
    if listing is None or untracked is None:
        return None
    return [line for line in (listing + untracked).splitlines() if line.strip()]


def _load_planner():
    spec = importlib.util.spec_from_file_location("_ci_plan", PLANNER)
    planner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(planner)
    return planner


def hero_changed(base: str) -> bool:
    """Whether the working tree touches what Release hero builds from, against
    base's merge base. A change list git cannot give counts as touching it."""
    changed = _changed_files_against(base)
    if changed is None:
        return True
    planner = _load_planner()
    return any(planner.touches_hero(path) for path in changed)


def frontend_changed(base: str) -> bool:
    """Whether the working tree touches frontend/ or shared CI files against base."""
    changed = _changed_files_against(base)
    if changed is None:
        return True
    if not changed:
        return False
    planner = _load_planner()
    return bool(planner.plan("pull_request", "development", changed)["frontend"])


def _frontend_build_stamp(frontend_dir: Path | None = None) -> str:
    """Git tree hash of frontend/ when clean, or '' if dirty or unreadable."""
    target = frontend_dir or (ROOT / "frontend")
    if not target.is_dir():
        return ""
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", "frontend"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if status.returncode != 0 or status.stdout.strip():
        return ""
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD:frontend"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if tree.returncode != 0:
        return ""
    return tree.stdout.strip()


def frontend_build_current(frontend_dir: Path | None = None) -> bool:
    """Whether frontend/build already matches the current clean frontend/ tree."""
    target = frontend_dir or (ROOT / "frontend")
    index_html = target / "build" / "index.html"
    stamp_file = target / "build" / ".bazarr-ci-build-stamp"
    if not index_html.is_file() or not stamp_file.is_file():
        return False
    expected = _frontend_build_stamp(target)
    if not expected:
        return False
    try:
        return stamp_file.read_text(encoding="utf-8").strip() == expected
    except OSError:
        return False


def _hero_stamp() -> str:
    """What decides the hero's node_modules are current: the three files a frozen
    `pnpm install` reads and the Node that runs what it installs, as the job's
    cache key takes the same inputs."""
    digest = hashlib.sha256()
    for name in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"):
        digest.update((HERO_DIR / name).read_bytes())
    node = subprocess.run(["node", "--version"], capture_output=True)
    digest.update(node.stdout if node.returncode == 0 else b"")
    return digest.hexdigest()[:16]


def hero_tasks(jobs: dict, work: Path) -> list:
    """The Release hero job's steps, each after the one before. `pnpm install`
    runs only when the stamp of the last install no longer matches, and records
    a fresh stamp once it has, so the mirror skips it as the job's cache does.
    Only the install records the stamp: a stamp written after `corepack enable`
    would let a failed install be skipped on the next run."""
    job = jobs[HERO_JOB]
    group = _job_name(HERO_JOB, job, "")
    stamp = _hero_stamp()
    installed = HERO_STAMP.is_file() and HERO_STAMP.read_text() == stamp
    tasks = []
    for step in job.get("steps") or []:
        script = step.get("run")
        if not isinstance(script, str):
            continue
        if installed and _is_setup(script):
            continue
        name = step.get("name") or "step"
        if script.strip() == "corepack enable":
            script = "command -v pnpm >/dev/null 2>&1 || corepack enable"
        if _installs_node_modules(script):
            script += f'\nprintf %s "{stamp}" > {shlex.quote(str(HERO_STAMP))}\n'
        tasks.append(
            Task(
                group,
                name,
                ["bash", "-e", "-c", script],
                cwd=ROOT / step.get("working-directory", "."),
                env={"RUNNER_TEMP": str(work)},
                weight=HERO_RENDER_WEIGHT if "pnpm run still" in script else 1,
                after=(tasks[-1].key,) if tasks else (),
                key=f"{group}: {name}",
            )
        )
    return tasks


def frontend_plan(args, frontend_dir: Path | None = None) -> tuple[bool, bool]:
    """Return (run_frontend_suite, need_ui_build) for the current mode and diff."""
    target = frontend_dir or (ROOT / "frontend")
    if args.mode == "frontend":
        return True, True
    if args.mode == "backend":
        return False, not frontend_build_current(target)
    if getattr(args, "full_frontend", False) or frontend_changed(args.docs_base):
        return True, True
    return False, not frontend_build_current(target)


def build_tasks(
    args, workflow: dict, work: Path, *, clean_reports: bool = False
) -> list:
    jobs = workflow["jobs"]
    tasks = []
    ui = UI_BUILD
    frontend_dir = ROOT / "frontend"
    run_frontend_suite, need_ui_build = frontend_plan(args, frontend_dir)

    if need_ui_build:
        build_stamp = _frontend_build_stamp(frontend_dir)
        job = jobs["frontend-build"]
        group = _job_name("frontend-build", job, args.python)
        for step in job.get("steps") or []:
            script = step.get("run")
            if not isinstance(script, str) or _is_setup(script):
                continue
            name = step.get("name") or "step"
            key = f"{group}: {name}"
            if key == ui and build_stamp:
                stamp_path = shlex.quote(
                    str(frontend_dir / "build" / ".bazarr-ci-build-stamp")
                )
                script = f"{script}\nprintf '%s\\n' {shlex.quote(build_stamp)} > {stamp_path}"
            tasks.append(
                Task(
                    group,
                    name,
                    ["bash", "-e", "-c", script],
                    cwd=frontend_dir,
                    key=key,
                )
            )
        if not any(task.key == ui for task in tasks):
            raise SystemExit(
                f"ci.yml has no step called {ui!r} any more; update {__file__}"
            )

    if run_frontend_suite:
        job = jobs["frontend-checks"]
        group = _job_name("frontend-checks", job, args.python)
        for step in job.get("steps") or []:
            script = step.get("run")
            if not isinstance(script, str) or _is_setup(script):
                continue
            name = step.get("name") or "step"
            tasks.append(
                Task(
                    group,
                    name,
                    ["bash", "-e", "-c", script],
                    cwd=frontend_dir,
                    key=f"{group}: {name}",
                )
            )
        tasks.extend(
            frontend_test_tasks(
                args, jobs, frontend_dir, work, clean_reports=clean_reports
            )
        )

    ui_deps = (ui,) if need_ui_build else ()

    if args.mode != "frontend":
        venv_bin = str(Path(args.venv) / "bin")
        base_env = {
            "PATH": venv_bin + os.pathsep + os.environ.get("PATH", ""),
            "VIRTUAL_ENV": args.venv,
            "ROOT_DIRECTORY": str(ROOT),
            "UI_DIRECTORY": str(frontend_dir),
            "SCRIPTS_DIRECTORY": str(ROOT / ".github" / "scripts"),
        }
        for job_id, job in jobs.items():
            if not job_id.startswith("backend-"):
                continue
            group = _job_name(job_id, job, args.python)
            for step in job.get("steps") or []:
                script = step.get("run")
                if not isinstance(script, str) or _is_setup(script):
                    continue
                env = dict(base_env)
                env.update({str(k): str(v) for k, v in (step.get("env") or {}).items()})
                needs_db = "BAZARR_PG_TEST_URL" in env
                name = step.get("name") or "step"
                if "build_test.sh" in script:
                    env["BAZARR_SMOKE_PORT"] = str(_free_port())
                    env["BAZARR_SMOKE_CONFIG"] = str(work / "startup-config")
                    tasks.append(
                        Task(
                            group,
                            name,
                            ["bash", str(ROOT / ".github/scripts/build_test.sh")],
                            env=env,
                            after=ui_deps,
                            key=f"{group}: {name}",
                        )
                    )
                elif "run_isolation_shard.py" in script:
                    spec = importlib.util.spec_from_file_location(
                        "_isolation_runner", ISOLATION_RUNNER
                    )
                    runner = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(runner)
                    py_exe = str(Path(args.venv) / "bin" / "python")
                    tasks.extend(
                        Task(
                            group,
                            path,
                            [
                                py_exe,
                                "-m",
                                "pytest",
                                path,
                                "-p",
                                "no:cacheprovider",
                                "-q",
                            ],
                            env=env,
                            weight=_HEAVY_ISOLATION_WEIGHT.get(path, 1),
                            needs_db=needs_db,
                            after=ui_deps,
                            kind="loop",
                            key=path,
                        )
                        for path in runner.discover_isolation_files(ROOT, WORKFLOW)
                    )
                elif re.search(r"^\s*for\s", script, flags=re.MULTILINE):
                    files, template, reference = _unroll_loop(script)
                    for path in files:
                        argv = [
                            path if token == reference else token for token in template
                        ]
                        tasks.append(
                            Task(
                                group,
                                path,
                                argv,
                                env=env,
                                weight=_HEAVY_ISOLATION_WEIGHT.get(path, 1),
                                needs_db=needs_db,
                                after=ui_deps,
                                kind="loop",
                                key=path,
                            )
                        )
                else:
                    py_exe = str(Path(args.venv) / "bin" / "python")
                    deps = ui_deps if _needs_ui_build(script) else ()
                    split = _split_pytest_step(script, py_exe, args.jobs)
                    if split is not None:
                        chunks, weight = split
                        for suffix, argv in chunks:
                            label = f"{name} ({suffix})" if suffix else name
                            tasks.append(
                                Task(
                                    group,
                                    label,
                                    argv,
                                    env=env,
                                    weight=weight,
                                    needs_db=needs_db,
                                    after=deps,
                                    key=f"{group}: {label}",
                                )
                            )
                    else:
                        tasks.append(
                            Task(
                                group,
                                name,
                                ["bash", "-e", "-c", script],
                                env=env,
                                needs_db=needs_db,
                                after=deps,
                                key=f"{group}: {name}",
                            )
                        )

    if args.hero or hero_changed(args.docs_base):
        tasks.extend(hero_tasks(jobs, work))

    if args.mode == "all":
        docs_env = {"PATH": os.environ.get("PATH", "")}
        base = args.docs_base
        tasks.append(
            Task(
                "Docs",
                "docs_check.py",
                [
                    sys.executable,
                    str(ROOT / ".github/scripts/docs_check.py"),
                    "--base",
                    base,
                ],
                env=docs_env,
                key="docs",
            )
        )
    return tasks


def _estimate(task: Task, history: dict) -> float:
    if task.key == UI_BUILD:
        return float("inf")  # everything in the backend waits for it
    if task.key in history:
        return history[task.key]
    if task.kind == "loop":
        try:
            return max(15.0, (ROOT / task.key).stat().st_size / 1500.0)
        except OSError:
            pass
    return DEFAULT_ESTIMATES.get(task.kind, 60.0)


def run(tasks: list, args, logs: Path, history: dict) -> None:
    capacity = args.jobs
    databases = [f"bazarr_test_{index}" for index in range(1, args.databases + 1)]
    pending = sorted(tasks, key=lambda task: -_estimate(task, history))
    running = []
    done = set()
    failed_prerequisite = set()
    counter = 0
    finished_count = 0
    total_tasks = len(tasks)

    def launch(task):
        nonlocal counter
        counter += 1
        env = dict(os.environ)
        if env.get("BAZARR_CI_KEEP_PROXY") != "1":
            for var in _PROXY_AND_CA_VARS:
                env.pop(var, None)
        env.update(task.env)
        if task.needs_db:
            task.database = databases.pop()
            env["BAZARR_PG_TEST_URL"] = _local_database_url(
                task.env["BAZARR_PG_TEST_URL"], args.pg_port, task.database
            )
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{task.group}-{task.label}")[:150]
        task.log = logs / f"{counter:03d}-{safe}.log"
        handle = open(task.log, "w")
        handle.write(f"$ {shlex.join(task.argv)}\n(cwd {task.cwd})\n\n")
        handle.flush()
        task.started = time.monotonic()
        task.process = subprocess.Popen(
            task.argv,
            cwd=task.cwd,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        task.process._log_handle = handle
        running.append(task)

    def stop_all(signum=None, frame=None):
        for task in running:
            try:
                os.killpg(task.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_all)
    try:
        while pending or running:
            used = sum(task.weight for task in running)
            for task in list(pending):
                if failed_prerequisite.intersection(task.after):
                    pending.remove(task)
                    task.returncode = -1
                    task.log = None
                    continue
                if not done.issuperset(task.after):
                    continue
                weight = min(task.weight, capacity)
                if used + weight > capacity:
                    continue
                pending.remove(task)
                launch(task)
                used += weight
            time.sleep(0.2)
            for task in list(running):
                code = task.process.poll()
                if code is None:
                    if time.monotonic() - task.started > args.timeout:
                        os.killpg(task.process.pid, signal.SIGKILL)
                    continue
                task.returncode = code
                task.finished = time.monotonic()
                task.process._log_handle.close()
                running.remove(task)
                if task.database:
                    databases.append(task.database)
                if code == 0:
                    done.add(task.key)
                else:
                    failed_prerequisite.add(task.key)
                finished_count += 1
                mark = "ok  " if code == 0 else "FAIL"
                print(
                    f"  {mark} [{finished_count:3d}/{total_tasks:3d}] "
                    f"{task.finished - task.started:6.1f}s  {task.group}: {task.label}",
                    flush=True,
                )
    except KeyboardInterrupt:
        for task in running:
            try:
                os.killpg(task.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        raise


def summarise(tasks: list, total: float) -> bool:
    groups = {}
    for task in tasks:
        groups.setdefault(task.group, []).append(task)
    rows = []
    for group, members in groups.items():
        started = [task.started for task in members if task.started]
        finished = [task.finished for task in members if task.finished]
        wall = (max(finished) - min(started)) if started and finished else 0.0
        failed = [task for task in members if not task.passed]
        detail = f"{len(members)} {'files' if members[0].kind == 'loop' else 'steps'}"
        if failed:
            names = ", ".join(
                task.label if task.log else task.label + " (not started)"
                for task in failed
            )
            detail += f", failed: {names}"
        rows.append((group, "FAIL" if failed else "pass", f"{wall:6.1f}s", detail))
    width = max(len(row[0]) for row in rows)
    print("\n" + "Group".ljust(width) + "  Result  Time     Detail")
    print("-" * (width + 40))
    for group, result, wall, detail in rows:
        print(f"{group.ljust(width)}  {result:6}  {wall}  {detail}")
    minutes, seconds = divmod(int(round(total)), 60)
    print("-" * (width + 40))
    ok = all(task.passed for task in tasks)
    print(
        f"{'PASS' if ok else 'FAIL'}: {len(tasks)} tasks in {minutes}m {seconds:02d}s wall time"
    )
    return ok


def _allowed_local_roots() -> tuple[str, ...]:
    roots = [
        os.path.realpath(ROOT),
        os.path.realpath(tempfile.gettempdir()),
        os.path.realpath(Path.home()),
    ]
    for env_var in ("BAZARR_CI_CACHE", "XDG_CACHE_HOME"):
        val = os.environ.get(env_var, "").strip()
        if (
            val
            and os.path.isabs(val)
            and "\x00" not in val
            and ".." not in Path(val).parts
        ):
            roots.append(os.path.realpath(val))
    return tuple(roots)


def _resolve_local_path(raw: str, *, label: str) -> Path:
    if not raw or "\x00" in raw or ".." in Path(raw).parts:
        raise SystemExit(f"invalid {label} path: {raw!r}")
    resolved = os.path.realpath(raw)
    for root in _allowed_local_roots():
        prefix = root.rstrip(os.sep) + os.sep
        if resolved == root or resolved.startswith(prefix):
            return Path(resolved)
    raise SystemExit(f"{label} path escapes allowed directories: {resolved}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["all", "backend", "frontend"], default="all")
    parser.add_argument("--python", required=True)
    parser.add_argument("--venv", default="")
    parser.add_argument("--pg-port", default="")
    parser.add_argument("--databases", type=int, default=0)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 4)
    parser.add_argument(
        "--vitest-workers", type=int, default=max(2, (os.cpu_count() or 4) // 3)
    )
    parser.add_argument("--timeout", type=float, default=1800.0)
    parser.add_argument("--logs", required=True)
    parser.add_argument("--work", required=True)
    parser.add_argument("--history", default="")
    parser.add_argument("--docs-base", default="origin/development")
    parser.add_argument(
        "--hero",
        action="store_true",
        help="run Release hero even when nothing it builds from changed",
    )
    parser.add_argument(
        "--full-frontend",
        action="store_true",
        help="run frontend build, checks, tests and coverage even when frontend/ is untouched",
    )
    parser.add_argument(
        "--print-frontend-plan",
        action="store_true",
        help="print whether frontend suites and UI build are needed, then exit",
    )
    args = parser.parse_args()

    if args.print_frontend_plan:
        run_fe, need_build = frontend_plan(args)
        print(f"RUN_FRONTEND_SUITE={1 if run_fe else 0}")
        print(f"NEED_UI_BUILD={1 if need_build else 0}")
        return 0

    workflow = yaml.safe_load(WORKFLOW.read_text())
    logs = _resolve_local_path(args.logs, label="--logs")
    logs.mkdir(parents=True, exist_ok=True)
    history_path = (
        _resolve_local_path(args.history, label="--history") if args.history else None
    )
    history = {}
    if history_path is not None:
        try:
            history = json.loads(history_path.read_text())
        except (OSError, ValueError):
            history = {}

    tasks = build_tasks(args, workflow, Path(args.work), clean_reports=True)
    if args.mode != "frontend" and args.databases < 1:
        raise SystemExit("the backend needs --databases and --pg-port")
    print(
        f"Running {len(tasks)} tasks, {args.jobs} at a time, Python {args.python}. "
        f"Logs: {logs}",
        flush=True,
    )
    began = time.monotonic()
    try:
        run(tasks, args, logs, history)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    total = time.monotonic() - began

    if history_path is not None:
        for task in tasks:
            if task.passed and task.finished:
                history[task.key] = round(task.finished - task.started, 1)
        try:
            history_path.write_text(json.dumps(history, indent=1, sort_keys=True))
        except OSError:
            pass

    ok = summarise(tasks, total)
    for task in tasks:
        if not task.passed and task.log:
            print(
                f"\n==== {task.group}: {task.label} (exit {task.returncode}), {task.log}"
            )
            lines = task.log.read_text(errors="replace").splitlines()
            print("\n".join(lines[-40:]))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
