#!/usr/bin/env python3
# coding=utf-8
"""Install Python dependencies required by the SonarCloud coverage workflow."""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--postgres",
        action="store_true",
        help="Also install postgres-requirements.txt.",
    )
    parser.add_argument(
        "--coverage-only",
        action="store_true",
        help="Install only coverage for merging Cobertura reports.",
    )
    args = parser.parse_args(argv)

    if args.coverage_only:
        commands = [
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--quiet",
                "--only-binary",
                ":all:",
                "coverage>=7.10.6",
            ]
        ]
    else:
        dev_cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "-r",
            str(REPO_ROOT / "dev-requirements.txt"),
        ]
        if args.postgres:
            dev_cmd.extend(["-r", str(REPO_ROOT / "postgres-requirements.txt")])
        dev_cmd.append("pyjwt")
        commands = [
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "-r",
                str(REPO_ROOT / "requirements.txt"),
            ],
            [
                sys.executable,
                "-m",
                "pip",
                "install",
                "--no-deps",
                "signalrcore==1.0.2",
            ],
            dev_cmd,
        ]

    for command in commands:
        result = subprocess.run(command, check=False)
        if result.returncode != 0:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
