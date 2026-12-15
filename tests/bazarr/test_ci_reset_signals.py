# coding=utf-8
"""scripts/ci/reset_sighup.py hands its command signals that are not ignored.

A background launch leaves SIGHUP and SIGINT ignored, and bash cannot
trap a signal that was ignored on entry. The helper undoes that before it execs.
"""

import importlib.util
import pathlib
import signal
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
HELPER = REPO_ROOT / "scripts" / "ci" / "reset_sighup.py"
SIGNALS = ("SIGHUP", "SIGINT")


def _load_helper():
    spec = importlib.util.spec_from_file_location("_reset_sighup_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ignore_all():
    for name in SIGNALS:
        signal.signal(getattr(signal, name), signal.SIG_IGN)


def test_the_helper_stops_ignoring_signals():
    result = subprocess.run(
        [sys.executable, str(HELPER), "--probe-signals"],
        preexec_fn=_ignore_all,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "True,True"


def test_the_helper_rejects_arbitrary_executables():
    result = subprocess.run(
        [sys.executable, str(HELPER), sys.executable, "-c", "print('nope')"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "nope" not in result.stdout


def test_the_helper_sanitizes_run_local_arguments():
    helper = _load_helper()
    run_local = str(REPO_ROOT / "scripts" / "ci" / "run-local.sh")
    exe, argv = helper._resolve_exec_command(
        [run_local, "--backend-only", "--python", "3.13", "--jobs=4", "--hero"]
    )
    assert exe == str(helper.RUN_LOCAL_SCRIPT)
    assert argv == [
        str(helper.RUN_LOCAL_SCRIPT),
        "--backend-only",
        "--python",
        "3.13",
        "--jobs=4",
        "--hero",
    ]
    with pytest.raises(SystemExit):
        helper._resolve_exec_command([run_local, "--python", "3.13;rm -rf /"])
    with pytest.raises(SystemExit):
        helper._resolve_exec_command([run_local, "--unknown-flag"])


def test_the_probe_sees_ignored_signals_without_the_helper():
    probe = (
        "import signal; "
        "print(','.join(str(signal.getsignal(getattr(signal, n)) == signal.SIG_IGN) "
        "for n in ('SIGHUP', 'SIGINT')))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        preexec_fn=_ignore_all,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "True,True"
