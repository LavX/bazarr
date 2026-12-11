#!/usr/bin/env python3
# coding=utf-8
"""Run deptry with inline pip options (--only-binary=...) stripped from requirements.txt."""

import pathlib
import re
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
_ONLY_BINARY_RE = re.compile(r"\s+--only-binary=\S+")


def main() -> int:
    raw = (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")
    sanitized = _ONLY_BINARY_RE.sub("", raw)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".txt",
        prefix="deptry-req-",
        delete=True,
    ) as handle:
        handle.write(sanitized)
        handle.flush()
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "deptry",
                ".",
                "--requirements-files",
                handle.name,
            ],
            cwd=REPO_ROOT,
        )
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
