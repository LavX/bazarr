#!/usr/bin/env python3
# coding=utf-8
"""Decide which SonarCloud jobs a run needs.

Reuses .github/scripts/ci_plan.py so path classification stays identical to CI:
- Docs-only pull requests and pushes skip all coverage shards and the scan.
- Frontend-only pull requests run only the frontend coverage shards and scan.
- Backend-only pull requests run only the backend coverage shards and scan.
- Pushes to development skip the entire run when an open development -> master
  pull request is already analyzing the exact same commit SHA.
- Any unreadable change list or API lookup error fails safe towards running.
"""

import importlib.util
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
CI_PLAN_PATH = pathlib.Path(__file__).resolve().with_name("ci_plan.py")


def _load_ci_plan():
    spec = importlib.util.spec_from_file_location("_ci_plan_for_sonar", CI_PLAN_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def has_matching_release_pr(
    repo: str, sha: str, token: str, *, api_base: str = "https://api.github.com"
) -> bool:
    """Return True when an open development -> master PR has head.sha == sha."""
    if not repo or "/" not in repo or not sha or not token:
        return False
    owner = repo.split("/", 1)[0]
    query = urllib.parse.urlencode(
        {
            "state": "open",
            "base": "master",
            "head": f"{owner}:development",
            "per_page": "10",
        }
    )
    url = f"{api_base.rstrip('/')}/repos/{repo}/pulls?{query}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "bazarr-sonar-plan",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            pulls = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    if not isinstance(pulls, list):
        return False
    for pull in pulls:
        if not isinstance(pull, dict):
            continue
        head = pull.get("head") or {}
        if head.get("sha") == sha:
            return True
    return False


def plan(
    event: str,
    ref: str,
    base_ref: str,
    changed,
    *,
    release_pr_matches_sha: bool = False,
    ci_plan_mod=None,
) -> dict:
    """Decide whether SonarCloud runs and which coverage matrices it needs."""
    if ci_plan_mod is None:
        ci_plan_mod = _load_ci_plan()

    if event == "workflow_dispatch":
        return {
            "run": True,
            "frontend": True,
            "backend": True,
            "reason": "manual workflow_dispatch runs full coverage and scan",
        }

    decision = ci_plan_mod.plan(event, base_ref, changed)
    need_frontend = bool(decision["frontend"])
    need_backend = bool(decision["backend"])

    if not need_frontend and not need_backend:
        return {
            "run": False,
            "frontend": False,
            "backend": False,
            "reason": "documentation-only change skips coverage matrices and scan",
        }

    if event == "push":
        if ref == "refs/heads/development" and release_pr_matches_sha:
            return {
                "run": False,
                "frontend": False,
                "backend": False,
                "reason": "open development -> master PR already analyzes this commit",
            }
        # Branch analyses on development/master keep both coverage reports so
        # overall branch metrics never drop to zero for the untouched side.
        return {
            "run": True,
            "frontend": True,
            "backend": True,
            "reason": "branch push with code changes runs full coverage and scan",
        }

    if event == "pull_request":
        return {
            "run": True,
            "frontend": need_frontend,
            "backend": need_backend,
            "reason": "pull request runs coverage only for affected areas",
        }

    return {
        "run": True,
        "frontend": True,
        "backend": True,
        "reason": f"event {event or 'unknown'} defaults to full coverage and scan",
    }


def main() -> int:
    ci_plan_mod = _load_ci_plan()
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    ref = os.environ.get("GITHUB_REF", "")
    base_ref = os.environ.get("GITHUB_BASE_REF", "")
    sha = os.environ.get("GITHUB_SHA", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    payload = {}
    try:
        with open(os.environ.get("GITHUB_EVENT_PATH", ""), encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        pass

    changed = ci_plan_mod.changed_files(event, payload)
    release_pr_matches = (
        event == "push"
        and ref == "refs/heads/development"
        and has_matching_release_pr(repo, sha, token)
    )
    decision = plan(
        event,
        ref,
        base_ref,
        changed,
        release_pr_matches_sha=release_pr_matches,
        ci_plan_mod=ci_plan_mod,
    )

    outputs = {
        "run": "true" if decision["run"] else "false",
        "frontend": "true" if decision["frontend"] else "false",
        "backend": "true" if decision["backend"] else "false",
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
            else f"{len(changed)} changed file(s)"
        )
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(
                f"### SonarCloud plan\n\n"
                f"- Event: `{event}`, ref `{ref or '-'}`, base `{base_ref or '-'}`\n"
                f"- Change: {read}\n"
                f"- Decision: {decision['reason']}\n"
                f"- Run scan: {'yes' if decision['run'] else 'skipped'}\n"
                f"- Frontend coverage: {'run' if decision['frontend'] else 'skipped'}\n"
                f"- Backend coverage: {'run' if decision['backend'] else 'skipped'}\n"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
