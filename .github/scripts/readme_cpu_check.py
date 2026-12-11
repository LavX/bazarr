"""Verify the README x86-64-v2 note matches the numpy pin in requirements.txt."""

from __future__ import annotations

import pathlib
import sys

from packaging.requirements import Requirement
from packaging.version import Version

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
NUMPY_BASELINE_RAISED_AT = Version("2.4")
NUMPY_PROBES = ["2.4.0", "2.4.1", "2.5.0", "2.6.0", "3.0.0", "10.0.0"]


def numpy_pin_findings(requirements_text: str, readme_text: str) -> list[str]:
    line = next(
        raw for raw in requirements_text.splitlines() if raw.startswith("numpy")
    )
    spec, _, comment = line.partition("#")
    specifier = Requirement(spec.strip()).specifier
    versions = {Version(item.version) for item in specifier}
    probes = {Version(text) for text in NUMPY_PROBES} | versions
    admits_raised = any(
        version >= NUMPY_BASELINE_RAISED_AT
        and specifier.contains(version, prereleases=True)
        for version in probes
    )
    findings: list[str] = []
    if admits_raised:
        if "excludes" in comment:
            findings.append(
                "numpy pin admits >=2.4 but comment claims to exclude that line"
            )
        if "x86-64-v2" not in comment:
            findings.append(
                "numpy pin admits >=2.4 but comment does not name x86-64-v2"
            )
        if "x86-64-v2" not in readme_text:
            findings.append(
                "numpy pin admits >=2.4 but README.md does not name x86-64-v2"
            )
    else:
        if "excludes" not in comment:
            findings.append(
                "numpy pin is capped below 2.4 but comment does not say it excludes that line"
            )
        if "**CPU requirement:**" in readme_text:
            findings.append(
                "numpy pin is capped below 2.4 but README.md still announces x86-64-v2"
            )
    return findings


def main() -> int:
    findings = numpy_pin_findings(
        (REPO_ROOT / "requirements.txt").read_text(encoding="utf-8"),
        (REPO_ROOT / "README.md").read_text(encoding="utf-8"),
    )
    if findings:
        for finding in findings:
            print(f"ERROR: {finding}", file=sys.stderr)
        return 1
    print("README CPU baseline check passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
