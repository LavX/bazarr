#!/usr/bin/env python3
# coding=utf-8
"""Install Python dependencies required by the docs job's tested-document checks."""

import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def main() -> int:
    commands = [
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-r",
            str(REPO_ROOT / "requirements.txt"),
        ],
        [sys.executable, "-m", "pip", "install", "--no-deps", "signalrcore==1.0.2"],
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "pytest>=9.1,<9.2",
            "pyyaml",
            "packaging",
        ],
    ]
    for command in commands:
        result = subprocess.run(command, check=False)
        if result.returncode != 0:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
