"""Discover and execute isolated per-file backend pytest shards."""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import os
import pathlib
import queue
import shlex
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yml"
NON_ISOLATION_JOBS = ("backend-core", "backend-suites")


def is_test_filename(name: str) -> bool:
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def discover_all_test_files(repo_root: pathlib.Path = REPO_ROOT) -> set[str]:
    tests_root = repo_root / "tests"
    found: set[str] = set()
    for path in tests_root.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        if is_test_filename(path.name):
            found.add(path.relative_to(repo_root).as_posix())
    return found


def _expand_pytest_target(target: str, repo_root: pathlib.Path) -> set[str]:
    found: set[str] = set()
    if any(ch in target for ch in "*?["):
        matches = [
            pathlib.Path(match)
            for match in glob.glob(str(repo_root / target), recursive=False)
        ]
    else:
        matches = [repo_root / target]

    for candidate in matches:
        if candidate.is_file() and candidate.suffix == ".py":
            found.add(candidate.relative_to(repo_root).as_posix())
        elif candidate.is_dir():
            for child in candidate.rglob("*.py"):
                if "__pycache__" in child.parts:
                    continue
                if is_test_filename(child.name):
                    found.add(child.relative_to(repo_root).as_posix())
    return found


def _extract_pytest_targets(script: str, repo_root: pathlib.Path) -> set[str]:
    # Collapse shell line continuations before tokenizing.
    collapsed = script.replace("\\\n", " ")
    tokens = shlex.split(collapsed, comments=True)
    covered: set[str] = set()
    value_opts = {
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
        "--junit-prefix",
        "--cov",
        "--cov-report",
        "--cov-config",
        "--ignore",
        "--deselect",
    }

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        is_pytest = tok == "pytest" or (
            tok in {"python", "python3"}
            and i + 2 < len(tokens)
            and tokens[i + 1] == "-m"
            and tokens[i + 2] == "pytest"
        )
        if not is_pytest:
            i += 1
            continue

        j = i + (3 if tok != "pytest" else 1)
        while j < len(tokens):
            arg = tokens[j]
            if arg in {"&&", "||", ";", "|"} or arg.endswith(";"):
                break
            if arg in value_opts or arg.startswith(tuple(f"{o}=" for o in value_opts)):
                if "=" not in arg and j + 1 < len(tokens):
                    j += 2
                else:
                    j += 1
                continue
            if arg.startswith("-"):
                j += 1
                continue
            if arg.startswith("tests/") or arg == "tests":
                covered |= _expand_pytest_target(arg, repo_root)
            j += 1
        i = j
    return covered


def discover_job_steps(
    job_name: str,
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
) -> list[list[str]]:
    """Return one sorted list of test files per pytest step in ``job_name``."""
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    job = workflow.get("jobs", {}).get(job_name)
    if not isinstance(job, dict):
        raise RuntimeError(f"Expected job {job_name!r} in {workflow_path}")
    groups: list[list[str]] = []
    for step in job.get("steps") or []:
        if isinstance(step, dict) and isinstance(step.get("run"), str):
            targets = sorted(_extract_pytest_targets(step["run"], repo_root))
            if targets:
                groups.append(targets)
    return groups


def discover_covered_files(
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
) -> set[str]:
    covered: set[str] = set()
    for job_name in NON_ISOLATION_JOBS:
        for group in discover_job_steps(job_name, repo_root, workflow_path):
            covered.update(group)
    return covered


def discover_isolation_files(
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
) -> list[str]:
    all_files = discover_all_test_files(repo_root)
    covered = discover_covered_files(repo_root, workflow_path)
    return sorted(all_files - covered)


def shard_files(
    shard: int,
    total: int,
    files: list[str] | None = None,
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
) -> list[str]:
    if total < 1 or shard < 1 or shard > total:
        raise ValueError(f"Invalid shard {shard}/{total}")
    isolation = (
        discover_isolation_files(repo_root, workflow_path) if files is None else files
    )

    # Balance shards by file size (LPT greedy bin-packing) so large database
    # suites are spread evenly across CI shards instead of clumping by prefix.
    def _size(rel_path: str) -> int:
        try:
            return (repo_root / rel_path).stat().st_size
        except OSError:
            return 1

    ordered = sorted(isolation, key=lambda rel: (-_size(rel), rel))
    buckets: list[list[str]] = [[] for _ in range(total)]
    weights = [0] * total
    for rel in ordered:
        idx = min(range(total), key=lambda i: (weights[i], len(buckets[i]), i))
        buckets[idx].append(rel)
        weights[idx] += _size(rel)
    return buckets[shard - 1]


def _prepare_worker_databases(base_url: str, workers: int) -> list[str]:
    """Create per-worker PostgreSQL databases so isolated files can run in parallel.

    Falls back to ``[base_url]`` (serial execution) if ``psycopg2`` is not
    available or database creation fails.
    """
    if not base_url or workers <= 1:
        return [base_url]
    try:
        import psycopg2  # type: ignore[import-not-found]
    except Exception:
        return [base_url]

    parts = urlsplit(base_url)
    base_db = (parts.path or "/bazarr_test").lstrip("/") or "bazarr_test"
    connect_url = urlunsplit(parts._replace(scheme="postgresql"))
    urls: list[str] = []
    try:
        conn = psycopg2.connect(connect_url)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                for idx in range(1, workers + 1):
                    db_name = f"{base_db}_w{idx}"
                    cur.execute(
                        "SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)
                    )
                    if cur.fetchone() is None:
                        cur.execute(f'CREATE DATABASE "{db_name}"')
                    urls.append(urlunsplit(parts._replace(path=f"/{db_name}")))
        finally:
            conn.close()
    except Exception:
        return [base_url]
    return urls


def _safe_coverage_dir(raw: pathlib.Path, repo_root: pathlib.Path) -> pathlib.Path:
    """Resolve ``raw`` and ensure it remains inside ``repo_root``."""
    root = repo_root.resolve()
    candidate = (raw if raw.is_absolute() else root / raw).resolve()
    if candidate != root and not candidate.is_relative_to(root):
        raise ValueError(f"coverage_dir must stay within repository root {root}: {raw}")
    return candidate


def run_shard(
    shard: int,
    total: int,
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
    workers: int | None = None,
    *,
    coverage_dir: pathlib.Path | None = None,
) -> int:
    targets = shard_files(
        shard,
        total,
        repo_root=repo_root,
        workflow_path=workflow_path,
    )
    if not targets:
        print(f"Shard {shard}/{total}: 0 isolated test files assigned.")
        return 0
    safe_cov_dir: pathlib.Path | None = None
    if coverage_dir is not None:
        safe_cov_dir = _safe_coverage_dir(coverage_dir, repo_root)
        safe_cov_dir.mkdir(parents=True, exist_ok=True)
    requested_workers = (
        workers if workers is not None else min(4, max(1, os.cpu_count() or 1))
    )
    base_pg_url = os.environ.get("BAZARR_PG_TEST_URL", "")
    if base_pg_url and requested_workers > 1:
        db_urls = _prepare_worker_databases(base_pg_url, requested_workers)
        effective_workers = len(db_urls)
    else:
        db_urls = [base_pg_url] * max(1, requested_workers)
        effective_workers = max(1, requested_workers)

    def _pytest_cmd(rel_path: str) -> list[str]:
        if coverage_dir is not None:
            return [
                sys.executable,
                "-m",
                "coverage",
                "run",
                "--source=bazarr,custom_libs/subzero,custom_libs/subliminal_patch",
                "-m",
                "pytest",
                rel_path,
                "-p",
                "no:cacheprovider",
                "-q",
            ]
        return [
            sys.executable,
            "-m",
            "pytest",
            rel_path,
            "-p",
            "no:cacheprovider",
            "-q",
        ]

    def _cov_env(base_env: dict[str, str], index: int) -> dict[str, str]:
        if safe_cov_dir is None:
            return base_env
        env = dict(base_env)
        env["COVERAGE_FILE"] = str(safe_cov_dir / f".coverage.s{shard}.{index}")
        return env

    print(
        f"Shard {shard}/{total}: running {len(targets)} isolated test file(s) "
        f"with {effective_workers} worker(s).",
        flush=True,
    )
    if effective_workers == 1:
        for index, rel_path in enumerate(targets):
            print(f"::group::{rel_path}", flush=True)
            proc = subprocess.run(
                _pytest_cmd(rel_path),
                cwd=repo_root,
                env=_cov_env(dict(os.environ), index),
            )
            print("::endgroup::", flush=True)
            if proc.returncode != 0:
                print(
                    f"ERROR: {rel_path} failed with exit code {proc.returncode}",
                    file=sys.stderr,
                    flush=True,
                )
                return proc.returncode
        return 0

    work_q: queue.Queue[tuple[int, str]] = queue.Queue()
    for index, rel_path in enumerate(targets):
        work_q.put((index, rel_path))
    print_lock = threading.Lock()
    first_failure: list[int] = []
    stop_event = threading.Event()

    def _worker(worker_db_url: str) -> None:
        env = dict(os.environ)
        if worker_db_url:
            env["BAZARR_PG_TEST_URL"] = worker_db_url
        while not stop_event.is_set():
            try:
                index, rel_path = work_q.get_nowait()
            except queue.Empty:
                return
            started = time.monotonic()
            proc = subprocess.run(
                _pytest_cmd(rel_path),
                cwd=repo_root,
                env=_cov_env(env, index),
                capture_output=True,
                text=True,
            )
            elapsed = time.monotonic() - started
            with print_lock:
                print(f"::group::{rel_path} ({elapsed:.1f}s)", flush=True)
                if proc.stdout:
                    sys.stdout.write(proc.stdout)
                if proc.stderr:
                    sys.stderr.write(proc.stderr)
                sys.stdout.flush()
                sys.stderr.flush()
                print("::endgroup::", flush=True)
                if proc.returncode != 0:
                    print(
                        f"ERROR: {rel_path} failed with exit code {proc.returncode}",
                        file=sys.stderr,
                        flush=True,
                    )
                    if not first_failure:
                        first_failure.append(proc.returncode)
                    stop_event.set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=effective_workers) as pool:
        futures = [pool.submit(_worker, db_url) for db_url in db_urls]
        for fut in futures:
            fut.result()
    return first_failure[0] if first_failure else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=False, default=None)
    parser.add_argument("--total", type=int, required=False, default=None)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--list-covered", action="store_true")
    parser.add_argument("--run-job-coverage", default=None)
    parser.add_argument("--coverage-dir", type=pathlib.Path, default=None)
    args = parser.parse_args(argv)
    if args.list_covered:
        for path in sorted(discover_covered_files()):
            print(path)
        return 0
    if args.run_job_coverage:
        if args.run_job_coverage not in NON_ISOLATION_JOBS:
            parser.error(
                f"--run-job-coverage must be one of: {', '.join(NON_ISOLATION_JOBS)}"
            )
        if args.coverage_dir is None:
            parser.error("--coverage-dir is required with --run-job-coverage")
        safe_cov_dir = _safe_coverage_dir(args.coverage_dir, REPO_ROOT)
        safe_cov_dir.mkdir(parents=True, exist_ok=True)
        groups = discover_job_steps(args.run_job_coverage)
        for idx, group in enumerate(groups):
            env = dict(os.environ)
            env["COVERAGE_FILE"] = str(
                safe_cov_dir / f".coverage.{args.run_job_coverage}.{idx}"
            )
            cmd = [
                sys.executable,
                "-m",
                "pytest",
                "-n",
                "auto",
                "--dist",
                "loadfile",
                "--cov=bazarr",
                "--cov=custom_libs/subzero",
                "--cov=custom_libs/subliminal_patch",
                "--cov-report=",
                "-q",
                *group,
            ]
            proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env)
            if proc.returncode != 0:
                return proc.returncode
        return 0
    if args.shard is None or args.total is None:
        parser.error(
            "--shard and --total are required unless --list-covered or --run-job-coverage is passed"
        )
    if args.list:
        for path in shard_files(args.shard, args.total):
            print(path)
        return 0
    return run_shard(
        args.shard,
        args.total,
        workers=args.workers,
        coverage_dir=args.coverage_dir,
    )


if __name__ == "__main__":
    raise SystemExit(main())
