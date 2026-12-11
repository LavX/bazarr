"""Discover and execute isolated per-file backend pytest shards."""

from __future__ import annotations

import argparse
import glob
import pathlib
import shlex
import subprocess
import sys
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


def discover_covered_files(
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
) -> set[str]:
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    jobs = workflow.get("jobs", {})
    covered: set[str] = set()
    for job_name in NON_ISOLATION_JOBS:
        job = jobs.get(job_name)
        if not isinstance(job, dict):
            raise RuntimeError(f"Expected job {job_name!r} in {workflow_path}")
        for step in job.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                covered |= _extract_pytest_targets(step["run"], repo_root)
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
    return isolation[shard - 1 :: total]


def run_shard(
    shard: int,
    total: int,
    repo_root: pathlib.Path = REPO_ROOT,
    workflow_path: pathlib.Path = WORKFLOW_PATH,
) -> int:
    targets = shard_files(
        shard, total, repo_root=repo_root, workflow_path=workflow_path
    )
    if not targets:
        print(f"Shard {shard}/{total}: 0 isolated test files assigned.")
        return 0
    print(f"Shard {shard}/{total}: running {len(targets)} isolated test file(s).")
    for rel_path in targets:
        print(f"::group::{rel_path}", flush=True)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                rel_path,
                "-p",
                "no:cacheprovider",
                "-q",
            ],
            cwd=repo_root,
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--total", type=int, required=True)
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)
    if args.list:
        for path in shard_files(args.shard, args.total):
            print(path)
        return 0
    return run_shard(args.shard, args.total)


if __name__ == "__main__":
    raise SystemExit(main())
