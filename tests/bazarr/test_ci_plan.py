# coding=utf-8
"""The CI planner: which suites a run needs, and on which Python versions.

.github/scripts/ci_plan.py is what lets a documentation-only pull request skip
the backend and the frontend, and what gives a pull request into development
one Python version instead of three. Both are ways to run fewer tests, so the
decisions are pinned here case by case. test_ci_guard_list.py separately checks
that no file a test can depend on is ever classified as documentation. The last
section covers the local mirror, scripts/ci/local_ci.py.
"""

import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PLANNER = REPO_ROOT / ".github" / "scripts" / "ci_plan.py"
DOCS_CHECK = REPO_ROOT / ".github" / "scripts" / "docs_check.py"


def _load():
    spec = importlib.util.spec_from_file_location("_ci_plan_under_test", PLANNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ci_plan = _load()
FULL = list(ci_plan.FULL_MATRIX)


def _plan(event, base, changed, image="3.15"):
    return ci_plan.plan(event, base, changed, image_python=image)


@pytest.mark.parametrize(
    "path",
    [
        "docs/agents/ci.md",
        "docs/release-notes/v2.7.0-atlas.md",
        "docs/images/diagram.png",
        "CONTRIBUTING.md",
        "frontend/README.md",
        ".github/ISSUE_TEMPLATE/bug_report.md",
        "site/index.html",
        "site/js/stats.js",
        "site/guides/upgrading.html",
    ],
)
def test_documentation_is_recognised(path):
    assert ci_plan.is_documentation(path)


@pytest.mark.parametrize(
    "path",
    [
        # Read by tests/bazarr/test_container_hardening.py.
        "README.md",
        "site/install.sh",
        "site/guides/getting-started.html",
        # Its backup and restore commands are run by tests/bazarr/test_installer_backup.py.
        "site/guides/migration.html",
        # Test input and source trees, whatever the file is called.
        "tests/bazarr/fixtures/notes.md",
        "custom_libs/subliminal_patch/providers/README.md",
        "bazarr/app/README.md",
        "frontend/src/pages/Help.md",
        # Python is code wherever it lives.
        "docs/tools/render.py",
        "site/build.py",
        # Everything that is not documentation.
        "bazarr/main.py",
        "frontend/pnpm-lock.yaml",
        "frontend/pnpm-workspace.yaml",
        "requirements.txt",
        "Dockerfile",
        ".github/workflows/ci.yml",
        ".github/scripts/ci_plan.py",
        "scripts/ci/run-local.sh",
        "",
    ],
)
def test_code_and_tested_documents_are_not_documentation(path):
    assert not ci_plan.is_documentation(path)


def test_a_documentation_only_pull_request_skips_the_suites():
    decision = _plan("pull_request", "development", ["docs/a.md", "site/index.html"])
    assert decision == {
        "docs": True,
        "frontend": False,
        "backend": False,
        "ui_build": False,
        "python": ["3.15"],
        "hero": False,
    }


def test_one_code_file_runs_everything():
    decision = _plan("pull_request", "development", ["docs/a.md", "bazarr/main.py"])
    assert decision["backend"] is True
    assert decision["frontend"] is False
    assert decision["ui_build"] is True
    assert decision["docs"] is True


def test_a_code_only_pull_request_needs_no_docs_job():
    decision = _plan("pull_request", "development", ["bazarr/main.py"])
    assert decision == {
        "docs": False,
        "frontend": False,
        "backend": True,
        "ui_build": True,
        "python": ["3.15"],
        "hero": False,
    }


@pytest.mark.parametrize("path", sorted(ci_plan.TESTED_DOCUMENTS))
def test_a_document_a_test_reads_runs_the_docs_job_only_on_pr(path):
    """On routine PRs the docs job runs the document guards without the full matrix."""
    decision = _plan("pull_request", "development", [path])
    assert decision == {
        "docs": True,
        "frontend": False,
        "backend": False,
        "ui_build": False,
        "python": ["3.15"],
        "hero": False,
    }
    assert _plan("pull_request", "master", [path])["backend"] is True
    assert _plan("push", "", [path])["backend"] is True


@pytest.mark.parametrize(
    "path",
    [
        "frontend/src/App.tsx",
        "frontend/package.json",
        "frontend/e2e/lib/a11y.ts",
    ],
)
def test_frontend_only_pull_request_skips_backend(path):
    decision = _plan("pull_request", "development", [path])
    assert decision == {
        "docs": False,
        "frontend": True,
        "backend": False,
        "ui_build": True,
        "python": ["3.15"],
        "hero": False,
    }


def test_frontend_nvmrc_triggers_both_frontend_and_backend():
    decision = _plan("pull_request", "development", ["frontend/.nvmrc"])
    assert decision["frontend"] is True
    assert decision["backend"] is True
    assert decision["ui_build"] is True
    assert decision["hero"] is True


@pytest.mark.parametrize("base", ["development", "feature/stacked-on-something"])
def test_a_pull_request_not_into_master_runs_the_image_python_only(base):
    assert _plan("pull_request", base, ["bazarr/main.py"])["python"] == ["3.15"]


def test_the_release_pull_request_runs_the_full_matrix():
    assert _plan("pull_request", "master", ["bazarr/main.py"])["python"] == FULL


@pytest.mark.parametrize(
    "event", ["push", "schedule", "workflow_dispatch", "merge_group"]
)
def test_everything_but_a_pull_request_runs_the_full_matrix(event):
    decision = _plan(event, "", ["bazarr/main.py"])
    assert decision["python"] == FULL
    assert decision["backend"] is True
    assert decision["ui_build"] is True
    assert decision["docs"] is False


def test_a_documentation_only_push_skips_the_suites():
    decision = _plan("push", "", ["docs/a.md"])
    assert decision["frontend"] is False
    assert decision["backend"] is False
    assert decision["ui_build"] is False


@pytest.mark.parametrize("event", ["pull_request", "push", "schedule"])
def test_an_unreadable_change_list_runs_everything(event):
    decision = _plan(event, "development", None)
    assert decision["frontend"] is True
    assert decision["backend"] is True
    assert decision["ui_build"] is True
    assert decision["docs"] is (event == "pull_request")
    assert decision["python"] == FULL


def test_an_empty_change_list_runs_everything():
    assert _plan("pull_request", "development", [])["backend"] is True
    assert _plan("pull_request", "development", [])["frontend"] is True
    assert _plan("pull_request", "development", ["", "  "])["backend"] is True
    assert _plan("pull_request", "development", [])["hero"] is True
    assert _plan("pull_request", "development", [])["python"] == FULL


@pytest.mark.parametrize(
    "path",
    [
        "scripts/release/hero/src/Root.tsx",
        "scripts/release/hero/pnpm-lock.yaml",
        "scripts/release/hero/pnpm-workspace.yaml",
        # The still loads the brand font from here.
        "site/fonts/Geist-Variable.woff2",
        # The job itself, the planner that starts it, and the Node it runs on.
        ".github/workflows/ci.yml",
        ".github/scripts/ci_plan.py",
        "frontend/.nvmrc",
    ],
)
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_a_change_to_what_the_hero_builds_from_renders_it(event, path):
    assert _plan(event, "development", ["bazarr/main.py", path])["hero"] is True


def test_a_font_only_change_renders_the_hero_and_skips_the_suites():
    decision = _plan("pull_request", "development", ["site/fonts/Geist-Variable.woff2"])
    assert decision["hero"] is True
    assert decision["frontend"] is False
    assert decision["backend"] is False
    assert decision["ui_build"] is False


@pytest.mark.parametrize(
    "path",
    [
        "bazarr/main.py",
        "frontend/src/App.tsx",
        "frontend/pnpm-lock.yaml",
        "scripts/release/notes.py",
        "site/hero/index.html",
        "docs/agents/release-hero.md",
    ],
)
@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_an_unrelated_change_does_not_render_the_hero(event, path):
    assert _plan(event, "development", [path])["hero"] is False


@pytest.mark.parametrize(
    "event,base,changed",
    [
        ("pull_request", "development", None),
        ("push", "", None),
        ("schedule", "", ["bazarr/main.py"]),
        ("workflow_dispatch", "", ["bazarr/main.py"]),
        ("pull_request", "master", ["bazarr/main.py"]),
    ],
)
def test_the_hero_renders_whenever_the_change_is_unknown_or_a_release(
    event, base, changed
):
    assert _plan(event, base, changed)["hero"] is True


@pytest.mark.parametrize("image", ["", "3.12", "4.0"])
def test_an_image_version_outside_the_matrix_runs_the_full_matrix(image):
    assert (
        _plan("pull_request", "development", ["bazarr/main.py"], image)["python"]
        == FULL
    )


def test_the_image_python_is_read_from_the_dockerfile(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text("FROM python:3.13-slim AS builder\nFROM python:3.13-slim\n")
    assert ci_plan.docker_python(dockerfile) == "3.13"
    assert ci_plan.docker_python(tmp_path / "missing") == ""


def test_the_real_image_python_is_in_the_matrix():
    """Otherwise pull requests would test a version users never run."""
    assert ci_plan.docker_python() in ci_plan.FULL_MATRIX


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q")
    (tmp_path / "bazarr.py").write_text("one\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "one")
    first = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "page.md").write_text("two\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "two")
    monkeypatch.setattr(ci_plan, "REPO_ROOT", tmp_path)
    return first


def test_a_pull_request_diff_is_against_the_first_parent(repo):
    assert ci_plan.changed_files("pull_request", {}) == ["docs/page.md"]


def test_a_push_diff_is_against_the_previous_tip(repo):
    assert ci_plan.changed_files("push", {"before": repo}) == ["docs/page.md"]


@pytest.mark.parametrize(
    "event,payload",
    [
        ("push", {"before": "0" * 40}),
        ("push", {}),
        ("push", {"before": "not-a-sha"}),
        ("push", {"before": "1" * 40}),
        ("schedule", {}),
        ("workflow_dispatch", {}),
    ],
)
def test_a_change_list_that_cannot_be_read_is_none(repo, event, payload):
    assert ci_plan.changed_files(event, payload) is None


def test_a_shallow_pull_request_checkout_is_unreadable(tmp_path, monkeypatch):
    """With no parent commit to compare against, the planner must not guess."""
    _git(tmp_path, "init", "-q")
    (tmp_path / "docs.md").write_text("x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "only")
    monkeypatch.setattr(ci_plan, "REPO_ROOT", tmp_path)
    assert ci_plan.changed_files("pull_request", {}) is None


def test_main_writes_the_outputs_the_workflow_reads(tmp_path, monkeypatch):
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    monkeypatch.setenv("GITHUB_BASE_REF", "")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "no-event.json"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    assert ci_plan.main() == 0
    written = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert written["frontend"] == "true"
    assert written["backend"] == "true"
    assert written["ui_build"] == "true"
    assert written["docs"] == "false"
    assert written["hero"] == "true"
    assert json.loads(written["python"]) == FULL
    assert "CI plan" in summary.read_text()


@pytest.mark.parametrize("path", sorted(ci_plan.TESTED_DOCUMENTS))
def test_the_docs_check_still_checks_a_document_a_test_reads(
    tmp_path, monkeypatch, capsys, path
):
    """The Docs job runs .github/scripts/docs_check.py, which picks its files through the planner.

    Every document that schedules the job is scanned, the installer included: it
    prints what it says to the user, and a job that skipped it would pass unread.
    """
    spec = importlib.util.spec_from_file_location("_docs_check_under_test", DOCS_CHECK)
    docs_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(docs_check)
    document = tmp_path / path
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text("<p>Before.</p>\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "one")
    # Spelled as a code point so this file does not contain the character the check bans.
    document.write_text("<p>Before.</p>\n<p>Added " + chr(0x2014) + " here.</p>\n")
    monkeypatch.setattr(docs_check, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["docs_check.py", "--base", "HEAD"])

    assert docs_check.main() == 1
    assert f"{path}:2: adds an em dash" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# The local mirror, scripts/ci/local_ci.py.
# ---------------------------------------------------------------------------

LOCAL_CI = REPO_ROOT / "scripts" / "ci" / "local_ci.py"


def _load_local_ci():
    spec = importlib.util.spec_from_file_location("_local_ci_under_test", LOCAL_CI)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_mirror_installs_the_hero_only_when_its_stamp_is_stale(
    tmp_path, monkeypatch
):
    """The hero's `pnpm install` runs when no stamp stands for it, records one,
    and is skipped once the stamp matches, as the job skips it on a cache hit.
    Only the install records the stamp, so a failed install is retried. The
    still itself is the one hero step that loads a machine's cores, so the
    worker budget counts it at the weight the model gives it."""
    local_ci = _load_local_ci()
    stamp = tmp_path / "node_modules" / ".bazarr-ci-stamp"
    monkeypatch.setattr(local_ci, "HERO_STAMP", stamp)
    jobs = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text())[
        "jobs"
    ]

    fresh = local_ci.hero_tasks(jobs, tmp_path)
    corepack = next(task for task in fresh if "corepack enable" in task.argv[3])
    install = next(task for task in fresh if "pnpm install" in task.argv[3])
    assert ".bazarr-ci-stamp" in install.argv[3], "a fresh install records no stamp"
    assert ".bazarr-ci-stamp" not in corepack.argv[3], (
        "a stamp written before the install would outlive a failed install"
    )
    render = next(task for task in fresh if "pnpm run still" in task.argv[3])
    assert render.weight == local_ci.HERO_RENDER_WEIGHT == 1

    stamp.parent.mkdir(parents=True)
    stamp.write_text(local_ci._hero_stamp())
    stamped = local_ci.hero_tasks(jobs, tmp_path)
    assert not any(
        "pnpm install" in task.argv[3] or "corepack enable" in task.argv[3]
        for task in stamped
    ), "the mirror reinstalls a hero the stamp already stands for"
    assert [task.key for task in stamped] == [
        task.key for task in fresh if task is not install and task is not corepack
    ], "skipping the setup steps has to leave the chain of the other steps intact"


def test_local_ci_job_name_stays_linear_on_pathological_50k_whitespace():
    import time

    local_ci = _load_local_ci()
    assert (
        local_ci._job_name("backend", {"name": "Backend (Python 3.15)"}, "3.15")
        == "Backend"
    )
    assert (
        local_ci._job_name(
            "backend-isolation",
            {"name": "Backend isolation ${{ matrix.shard }}/6 (Python 3.15)"},
            "3.15",
        )
        == "Backend isolation"
    )
    assert (
        local_ci._job_name("backend", {"name": "Test (Python a) b)"}, "3.15")
        == "Test (Python a) b)"
    )

    payload = (" " * 50000) + "x"
    start = time.perf_counter()
    assert local_ci._job_name("backend", {"name": payload}, "3.15") == "x"
    assert (time.perf_counter() - start) * 1000 < 50.0


def test_docs_check_rejects_flag_injection_base_refs():
    spec = importlib.util.spec_from_file_location("_docs_check_sec_test", DOCS_CHECK)
    docs_check = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(docs_check)

    for bad_ref in ("--exec=id", "-p", "HEAD..main", "HEAD@{0}", "main."):
        with pytest.raises(SystemExit):
            docs_check._resolve_commit_sha(bad_ref)

    resolved = docs_check._resolve_commit_sha("HEAD")
    assert len(resolved) == 40
    assert all(ch in "0123456789abcdef" for ch in resolved)


def test_local_ci_resolve_local_path_rejects_traversal_and_outside_roots(tmp_path):
    local_ci = _load_local_ci()

    inside = tmp_path / "logs"
    assert local_ci._resolve_local_path(str(inside), label="--logs") == inside.resolve()

    with pytest.raises(SystemExit):
        local_ci._resolve_local_path(str(tmp_path / ".." / "escape"), label="--logs")
    with pytest.raises(SystemExit):
        local_ci._resolve_local_path("/etc/passwd", label="--history")
