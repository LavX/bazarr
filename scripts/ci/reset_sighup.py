#!/usr/bin/env python3
# coding=utf-8
"""Reset the SIGHUP and SIGINT a launcher ignored, then exec the command given.

A background launch (nohup, a detached terminal, or `( cmd & )` from a
non-interactive shell) starts the local CI mirror with SIGHUP or SIGINT
ignored, and every job it runs inherits those dispositions. A signal
ignored on entry to a shell cannot be trapped again, so the installer's
HUP and INT traps never engage and its tests fail however the suite itself was
launched. A shell cannot reset the disposition itself, so run-local.sh
re-execs itself through here, where python can, before it does anything else.

Despite its name, the helper covers SIGHUP and SIGINT.
"""

import os
from pathlib import Path
import signal
import sys

RESET_SIGNALS = (signal.SIGHUP, signal.SIGINT)
RUN_LOCAL_SCRIPT = Path(__file__).resolve().with_name("run-local.sh")
SELF_SCRIPT = Path(__file__).resolve()
ALLOWED_FLAGS = {
    "--backend-only": "--backend-only",
    "--frontend-only": "--frontend-only",
    "--hero": "--hero",
    "-h": "-h",
    "--help": "--help",
}


def reset_signals():
    for number in RESET_SIGNALS:
        signal.signal(number, signal.SIG_DFL)


def _sanitize_python_version(raw: str) -> str:
    parts = raw.split(".")
    if not 1 <= len(parts) <= 3 or not all(p.isdigit() for p in parts):
        raise SystemExit(f"Invalid --python version: {raw!r}")
    return ".".join(str(int(p)) for p in parts)


def _sanitize_jobs(raw: str) -> str:
    if not raw.isdigit():
        raise SystemExit(f"Invalid --jobs value: {raw!r}")
    value = int(raw)
    if value < 1:
        raise SystemExit(f"Invalid --jobs value: {raw!r}")
    return str(value)


def _sanitize_run_local_args(raw_args: list[str]) -> list[str]:
    sanitized: list[str] = []
    index = 0
    while index < len(raw_args):
        arg = raw_args[index]
        if arg in ALLOWED_FLAGS:
            sanitized.append(ALLOWED_FLAGS[arg])
        elif arg == "--python":
            if index + 1 >= len(raw_args):
                raise SystemExit("--python needs a version, such as 3.13")
            sanitized.extend(
                ["--python", _sanitize_python_version(raw_args[index + 1])]
            )
            index += 1
        elif arg.startswith("--python="):
            sanitized.append(
                f"--python={_sanitize_python_version(arg.split('=', 1)[1])}"
            )
        elif arg == "--jobs":
            if index + 1 >= len(raw_args):
                raise SystemExit("--jobs needs a number")
            sanitized.extend(["--jobs", _sanitize_jobs(raw_args[index + 1])])
            index += 1
        elif arg.startswith("--jobs="):
            sanitized.append(f"--jobs={_sanitize_jobs(arg.split('=', 1)[1])}")
        else:
            print(f"Unknown option: {arg}", file=sys.stderr)
            raise SystemExit(2)
        index += 1
    return sanitized


def _resolve_exec_command(argv: list[str]) -> tuple[str, list[str]]:
    if not argv:
        raise SystemExit("Usage: reset_sighup.py <run-local.sh> [options...]")
    if argv == ["--probe-signals"]:
        return sys.executable, [sys.executable, str(SELF_SCRIPT), "--print-signals"]
    target_path = Path(argv[0]).resolve()
    if target_path != RUN_LOCAL_SCRIPT:
        raise SystemExit(f"Refusing to exec unsupported target: {argv[0]!r}")
    sanitized_args = _sanitize_run_local_args(argv[1:])
    target = str(RUN_LOCAL_SCRIPT)
    return target, [target, *sanitized_args]


if __name__ == "__main__":
    if sys.argv[1:] == ["--print-signals"]:
        print(
            ",".join(
                str(signal.getsignal(number) != signal.SIG_IGN)
                for number in RESET_SIGNALS
            )
        )
        raise SystemExit(0)
    executable, exec_argv = _resolve_exec_command(sys.argv[1:])
    reset_signals()
    os.execve(executable, exec_argv, os.environ)
