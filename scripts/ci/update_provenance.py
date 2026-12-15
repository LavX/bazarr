#!/usr/bin/env python3
"""Generate or verify REUSE.toml provenance metadata against upstream Bazarr.

Classifies every tracked file at a target Git ref into copyright/license
buckets using the repository's `.mailmap`, full Git commit history, and a tree
comparison against upstream `morpheus65535/bazarr`.
"""

from __future__ import annotations

import argparse
import difflib
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

UPSTREAM_URL = "https://github.com/morpheus65535/bazarr.git"
UPSTREAM_BRANCH = "development"
DEFAULT_UPSTREAM_SHA_FILE = Path(__file__).with_name("upstream_provenance_sha.txt")
PINNED_UPSTREAM_REF = "refs/remotes/upstream/provenance-pin"

# Canonical LavX identity after `.mailmap` resolution.
LAVX_EMAILS = frozenset({"lavx@lavx.hu"})
BOT_EMAILS = frozenset(
    {
        "41898282+github-actions[bot]@users.noreply.github.com",
        "49699333+dependabot[bot]@users.noreply.github.com",
    }
)
# Historical commits by Grudging0042 (LavX/bazarr#967, LavX/bazarr#971, LavX/bazarr#972)
# whose Git client used the default placeholder identity, already mapped in `.mailmap`.
KNOWN_PLACEHOLDER_COMMITS = frozenset(
    {
        "a772623aaf7e2da12b46d38efb5227668c506aa8",
        "36c8094bf13c7fbbc6bae9d391085aca5e328f9d",
        "9c06d41bc5a18136edd345c0bffefd297cede907",
        "328f30bb9cf08e44772d3a9ecedcce913ba79d26",
    }
)
PLACEHOLDER_EMAILS = frozenset(
    {
        "you@example.com",
        "user@example.com",
        "example@example.com",
    }
)
# Files removed from upstream/development that originated upstream and are kept
# with LavX modifications in this fork.
UPSTREAM_ORIGIN_RETAINED = frozenset(
    {
        "Dockerfile",
        ".github/ISSUE_TEMPLATE/feature_request.md",
    }
)


HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,200}$")


def validate_hex_sha(value: str) -> str:
    """Validate and return a canonical 40-char lowercase hex Git SHA."""
    candidate = value.strip().lower()
    if not HEX_SHA_RE.fullmatch(candidate):
        raise ValueError(f"Expected 40-char hex commit SHA, got {value!r}")
    raw = bytes.fromhex(candidate)
    if len(raw) != 20:
        raise ValueError(f"Expected 20-byte commit SHA, got {value!r}")
    return raw.hex()


def validate_git_ref(value: str) -> str:
    """Validate a Git ref name against option injection and path traversal."""
    candidate = value.strip()
    match = GIT_REF_RE.fullmatch(candidate)
    if not match or candidate.startswith("-") or ".." in candidate:
        raise ValueError(f"Invalid Git ref {value!r}")
    return match.group(0)


def run_git(repo: Path, args: list[str]) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return res.stdout


def run_git_bytes(repo: Path, args: list[str]) -> bytes:
    res = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        check=True,
    )
    return res.stdout


def resolve_commit_sha(repo: Path, ref: str) -> str | None:
    """Resolve a validated Git ref or SHA to a 40-char hex commit SHA, or None."""
    safe_ref = validate_git_ref(ref)
    res = subprocess.run(
        [
            "git",
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{safe_ref}^{{commit}}",
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if res.returncode != 0:
        return None
    return validate_hex_sha(res.stdout)


def resolve_upstream_ref(
    repo: Path,
    upstream_ref: str | None,
    sha_file: Path,
    fetch_upstream: bool,
    advance_upstream: bool,
) -> tuple[str, str | None]:
    """Ensure the upstream commit is available locally and return (commit_sha, new_pinned_sha)."""
    if advance_upstream:
        subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                "--depth=1",
                "--",
                UPSTREAM_URL,
                f"{UPSTREAM_BRANCH}:{PINNED_UPSTREAM_REF}",
            ],
            cwd=repo,
            check=True,
        )
        resolved_sha = validate_hex_sha(
            run_git(repo, ["rev-parse", PINNED_UPSTREAM_REF])
        )
        return resolved_sha, resolved_sha

    if upstream_ref is not None:
        safe_ref = validate_git_ref(upstream_ref)
        resolved = resolve_commit_sha(repo, safe_ref)
        if resolved is None:
            if not fetch_upstream:
                raise RuntimeError(
                    f"Upstream ref {safe_ref} is not present locally; pass --fetch-upstream"
                )
            subprocess.run(
                [
                    "git",
                    "fetch",
                    "--no-tags",
                    "--depth=1",
                    "--",
                    UPSTREAM_URL,
                    f"{UPSTREAM_BRANCH}:{PINNED_UPSTREAM_REF}",
                ],
                cwd=repo,
                check=True,
            )
            resolved = validate_hex_sha(
                run_git(repo, ["rev-parse", PINNED_UPSTREAM_REF])
            )
        return resolved, None

    pinned_sha = validate_hex_sha(sha_file.read_text(encoding="utf-8"))
    if resolve_commit_sha(repo, pinned_sha) is None:
        if not fetch_upstream:
            raise RuntimeError(
                f"Pinned upstream commit {pinned_sha} is not present locally; pass --fetch-upstream"
            )
        subprocess.run(
            [
                "git",
                "fetch",
                "--no-tags",
                "--depth=1",
                "--",
                UPSTREAM_URL,
                pinned_sha,
            ],
            cwd=repo,
            check=True,
        )
    return pinned_sha, None


def parse_ls_tree(repo: Path, ref: str) -> dict[str, tuple[str, str]]:
    """Return {path: (obj_type, sha)} for all entries at ref."""
    out = run_git_bytes(repo, ["ls-tree", "-r", "-z", ref])
    entries: dict[str, tuple[str, str]] = {}
    for raw in out.split(b"\0"):
        if not raw:
            continue
        meta, path_b = raw.split(b"\t", 1)
        parts = meta.decode("ascii").split()
        obj_type, sha = parts[1], parts[2]
        entries[path_b.decode("utf-8", errors="replace")] = (obj_type, sha)
    return entries


def count_lines_batch(
    repo: Path, entries: dict[str, tuple[str, str]]
) -> dict[str, tuple[int, bool]]:
    """Return {path: (line_count, is_binary)} for blob entries via cat-file --batch."""
    blobs = [(p, sha) for p, (obj_type, sha) in entries.items() if obj_type == "blob"]
    if not blobs:
        return {}
    proc = subprocess.Popen(
        ["git", "cat-file", "--batch"],
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    payload = "".join(f"{sha}\n" for _, sha in blobs).encode("ascii")
    out, _ = proc.communicate(payload)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git cat-file --batch failed with exit code {proc.returncode}"
        )

    results: dict[str, tuple[int, bool]] = {}
    idx = 0
    for path, _sha in blobs:
        nl = out.index(b"\n", idx)
        header = out[idx:nl].decode("ascii").split()
        size = int(header[2])
        content = out[nl + 1 : nl + 1 + size]
        idx = nl + 1 + size + 1
        if b"\x00" in content[:8192]:
            results[path] = (0, True)
        else:
            lines = content.count(b"\n")
            if content and not content.endswith(b"\n"):
                lines += 1
            results[path] = (lines, False)
    return results


def parse_numstat(
    repo: Path, upstream_ref: str, target_ref: str, extra_flags: list[str]
) -> dict[str, tuple[int | None, int | None, bool]]:
    """Return {new_path: (added, deleted, is_renamed)} between upstream and target."""
    args = [
        "-c",
        "diff.renameLimit=10000",
        "diff",
        "--numstat",
        "-z",
        "-M50%",
        *extra_flags,
        "--end-of-options",
        upstream_ref,
        target_ref,
    ]
    out = run_git_bytes(repo, args)
    tokens = out.split(b"\0")
    stats: dict[str, tuple[int | None, int | None, bool]] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        parts = tok.split(b"\t")
        add_s = parts[0].decode("ascii")
        del_s = parts[1].decode("ascii")
        added = None if add_s == "-" else int(add_s)
        deleted = None if del_s == "-" else int(del_s)
        if len(parts) == 3 and parts[2] == b"":
            new_path = tokens[i + 2].decode("utf-8", errors="replace")
            stats[new_path] = (added, deleted, True)
            i += 3
        else:
            path = parts[2].decode("utf-8", errors="replace")
            stats[path] = (added, deleted, False)
            i += 1
    return stats


def scan_history_external_commits(
    repo: Path, target_ref: str, target_paths: set[str]
) -> tuple[dict[str, int], list[str]]:
    """Single-pass mailmap-aware log returning external commit counts per path and unmapped placeholder commits."""
    out = run_git(
        repo,
        [
            "log",
            "--use-mailmap",
            "--no-merges",
            "--format=COMMIT:%H\t%aE\t%an\t%ae",
            "--name-only",
            "--end-of-options",
            target_ref,
        ],
    )
    ext_counts: dict[str, int] = dict.fromkeys(target_paths, 0)
    unmapped_placeholders: list[str] = []
    cur_is_external = False
    for line in out.splitlines():
        if line.startswith("COMMIT:"):
            full_oid, mapped_email, raw_name, raw_email = line[7:].split("\t", 3)
            email_l = mapped_email.strip().lower()
            raw_email_l = raw_email.strip().lower()
            raw_name_l = raw_name.strip().lower()
            if full_oid not in KNOWN_PLACEHOLDER_COMMITS and (
                raw_name_l == "your name" or raw_email_l in PLACEHOLDER_EMAILS
            ):
                unmapped_placeholders.append(
                    f"{full_oid[:9]} ({raw_name.strip()} <{raw_email.strip()}>)"
                )
            cur_is_external = email_l not in LAVX_EMAILS and email_l not in BOT_EMAILS
        elif cur_is_external and line in ext_counts:
            ext_counts[line] += 1
    return ext_counts, unmapped_placeholders


def compress_to_patterns(buckets: dict[str, str]) -> dict[str, list[str]]:
    """Collapse pure single-bucket directories to `dir/**` and list remaining files."""
    dir_buckets: dict[str, set[str]] = defaultdict(set)
    for path, bucket in buckets.items():
        parts = path.split("/")
        for i in range(1, len(parts)):
            dir_buckets["/".join(parts[:i])].add(bucket)

    pure_dirs = {d: next(iter(bs)) for d, bs in dir_buckets.items() if len(bs) == 1}
    maximal_pure_dirs: dict[str, str] = {}
    for d, bucket in sorted(
        pure_dirs.items(), key=lambda kv: (kv[0].count("/"), kv[0])
    ):
        parts = d.split("/")
        if not any(
            "/".join(parts[:i]) in maximal_pure_dirs for i in range(1, len(parts))
        ):
            maximal_pure_dirs[d] = bucket

    patterns: dict[str, list[str]] = defaultdict(list)
    for d, bucket in sorted(maximal_pure_dirs.items()):
        patterns[bucket].append(f"{d}/**")
    for path, bucket in sorted(buckets.items()):
        parts = path.split("/")
        if not any(
            "/".join(parts[:i]) in maximal_pure_dirs for i in range(1, len(parts))
        ):
            patterns[bucket].append(path)
    return patterns


def format_paths(pats: list[str]) -> str:
    if len(pats) == 1:
        return f'path = "{pats[0]}"'
    inner = "\n".join(f'    "{p}",' for p in pats)
    return f"path = [\n{inner}\n]"


def build_reuse_toml(
    repo: Path, target_ref: str, upstream_ref: str
) -> tuple[str, dict[str, int], list[str]]:
    target_entries = parse_ls_tree(repo, target_ref)
    upstream_entries = parse_ls_tree(repo, upstream_ref)
    upstream_blob_shas = {
        sha for obj_type, sha in upstream_entries.values() if obj_type == "blob"
    }

    line_counts = count_lines_batch(repo, target_entries)
    diff_raw = parse_numstat(repo, upstream_ref, target_ref, [])
    diff_nows = parse_numstat(repo, upstream_ref, target_ref, ["-w"])
    ext_counts, unmapped_placeholders = scan_history_external_commits(
        repo, target_ref, set(target_entries.keys())
    )

    buckets: dict[str, str] = {}
    for path, (obj_type, sha) in sorted(target_entries.items()):
        if obj_type == "commit":
            continue
        if path == "LICENSE" or path.startswith("LICENSES/"):
            continue
        if path.startswith("custom_libs/"):
            buckets[path] = "custom_libs"
            continue
        if (
            path.startswith(
                "packaging/truenas/ix-dev/community/bazarr-plus/templates/library/base_v2_3_14/"
            )
            or path == "packaging/truenas/LICENSE.LGPL-3.0"
        ):
            buckets[path] = "truenas_lgpl"
            continue

        total_lines, is_bin = line_counts.get(path, (0, False))
        in_up_same_path = path in upstream_entries
        d_raw = diff_raw.get(path)
        d_nows = diff_nows.get(path)
        ext_commits = ext_counts.get(path, 0)

        if in_up_same_path and sha == upstream_entries[path][1]:
            bucket = "upstream_only"
        elif d_raw is None and in_up_same_path:
            bucket = "upstream_only"
        elif sha in upstream_blob_shas:
            if total_lines <= 1 and ext_commits == 0:
                bucket = "lavx_solo"
            else:
                bucket = "upstream_only"
        elif (in_up_same_path or (d_raw is not None and d_raw[2])) and not is_bin:
            nows_add = (d_nows[0] or 0) if d_nows else 0
            nows_del = (d_nows[1] or 0) if d_nows else 0
            bucket = "upstream_only" if (nows_add == 0 and nows_del == 0) else "mixed"
        elif in_up_same_path or (d_raw is not None and d_raw[2]):
            bucket = "mixed"
        elif ext_commits > 0:
            bucket = "mixed" if path in UPSTREAM_ORIGIN_RETAINED else "lavx_plus_ext"
        else:
            bucket = "lavx_solo"

        buckets[path] = bucket

    patterns = compress_to_patterns(buckets)
    counts: dict[str, int] = defaultdict(int)
    for b in buckets.values():
        counts[b] += 1

    lines = [
        "# Generated by scripts/ci/update_provenance.py. Do not edit by hand.",
        "version = 1",
        "",
        'SPDX-PackageName = "Bazarr+"',
        'SPDX-PackageSupplier = "Laszlo Toth (LavX) <lavx@lavx.hu>"',
        'SPDX-PackageDownloadLocation = "https://github.com/LavX/bazarr"',
        "",
        "# Fallback for newly added files before the next provenance sync",
        "[[annotations]]",
        'path = "**"',
        'precedence = "closest"',
        'SPDX-FileCopyrightText = "Bazarr Contributors (morpheus65535/bazarr) and Bazarr+ Contributors"',
        'SPDX-License-Identifier = "GPL-3.0-or-later"',
    ]

    sections = [
        (
            "lavx_solo",
            "# 1. 100% LavX solo-authored files (zero upstream or external contributor commits)",
            'SPDX-FileCopyrightText = "2025-2026 Laszlo Toth (LavX) <lavx@lavx.hu>"',
            'SPDX-License-Identifier = "GPL-3.0-or-later"',
        ),
        (
            "lavx_plus_ext",
            "# 2. Non-upstream Bazarr+ files with external community PR contributions",
            'SPDX-FileCopyrightText = [\n    "2025-2026 Laszlo Toth (LavX) <lavx@lavx.hu>",\n    "Bazarr+ Contributors",\n]',
            'SPDX-License-Identifier = "GPL-3.0-or-later"',
        ),
        (
            "mixed",
            "# 3. Upstream Bazarr files modified by LavX (derivative works)",
            'SPDX-FileCopyrightText = [\n    "Bazarr Contributors (morpheus65535/bazarr)",\n    "2025-2026 Laszlo Toth (LavX) <lavx@lavx.hu>",\n]',
            'SPDX-License-Identifier = "GPL-3.0-or-later"',
        ),
        (
            "upstream_only",
            "# 4. Pure upstream Bazarr files (unchanged or reformatted only)",
            'SPDX-FileCopyrightText = "Bazarr Contributors (morpheus65535/bazarr)"',
            'SPDX-License-Identifier = "GPL-3.0-or-later"',
        ),
        (
            "custom_libs",
            "# 5. Vendored or patched third-party libraries (see NOTICES.md)",
            'SPDX-FileCopyrightText = "Upstream third-party library authors and Bazarr/Bazarr+ Contributors"',
            'SPDX-License-Identifier = "MIT AND GPL-3.0-or-later"',
        ),
        (
            "truenas_lgpl",
            "# 6. Vendored TrueNAS apps template library (see packaging/truenas/THIRD_PARTY.md)",
            'SPDX-FileCopyrightText = "iXsystems, Inc. and TrueNAS Apps Contributors"',
            'SPDX-License-Identifier = "LGPL-3.0-only"',
        ),
    ]

    for key, comment, copyright_line, license_line in sections:
        pats = patterns.get(key)
        if not pats:
            continue
        lines.extend(
            [
                "",
                comment,
                "[[annotations]]",
                format_paths(pats),
                'precedence = "override"',
                copyright_line,
                license_line,
            ]
        )

    lines.append("")
    return "\n".join(lines), dict(counts), unmapped_placeholders


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="Path to the repository root",
    )
    parser.add_argument("--target", default="HEAD", help="Target Git ref to classify")
    parser.add_argument(
        "--upstream-ref",
        default=None,
        help="Explicit upstream Git ref to compare against (default: pinned SHA file)",
    )
    parser.add_argument(
        "--upstream-sha-file",
        type=Path,
        default=DEFAULT_UPSTREAM_SHA_FILE,
        help="File recording the pinned upstream commit SHA for deterministic checks",
    )
    parser.add_argument(
        "--fetch-upstream",
        action="store_true",
        help="Fetch the pinned upstream commit (or --upstream-ref) if missing locally",
    )
    parser.add_argument(
        "--advance-upstream",
        action="store_true",
        help="Fetch the latest upstream development tip and update the pinned SHA file",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check whether REUSE.toml is up to date without modifying it",
    )
    args = parser.parse_args()

    if args.check and args.advance_upstream:
        parser.error("--check and --advance-upstream cannot be combined")

    repo = args.repo.resolve()
    if not repo.is_dir():
        raise ValueError(f"Repository path does not exist: {repo}")
    target_sha = resolve_commit_sha(repo, args.target)
    if target_sha is None:
        raise ValueError(
            f"Target Git ref does not resolve to a commit: {args.target!r}"
        )
    sha_file = args.upstream_sha_file.resolve()
    upstream_sha, new_pinned_sha = resolve_upstream_ref(
        repo,
        args.upstream_ref,
        sha_file,
        args.fetch_upstream,
        args.advance_upstream,
    )

    generated, counts, unmapped_placeholders = build_reuse_toml(
        repo, target_sha, upstream_sha
    )
    reuse_path = repo / "REUSE.toml"

    if unmapped_placeholders:
        print(
            "WARNING: commits with unmapped placeholder author identity:",
            file=sys.stderr,
        )
        for item in unmapped_placeholders[:10]:
            print(f"  {item}", file=sys.stderr)

    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
    print(f"Classified {sum(counts.values())} files ({summary})")

    if args.check:
        current = reuse_path.read_text(encoding="utf-8") if reuse_path.exists() else ""
        if current != generated:
            diff = list(
                difflib.unified_diff(
                    current.splitlines(),
                    generated.splitlines(),
                    fromfile="REUSE.toml (current)",
                    tofile="REUSE.toml (generated)",
                    lineterm="",
                )
            )
            print(
                "REUSE.toml is out of date. Run: python3 scripts/ci/update_provenance.py",
                file=sys.stderr,
            )
            for line in diff[:60]:
                print(line, file=sys.stderr)
            if len(diff) > 60:
                print(f"... ({len(diff) - 60} more diff lines)", file=sys.stderr)
            return 1
        print("REUSE.toml is up to date.")
        return 0

    if new_pinned_sha is not None:
        sha_file.write_text(f"{new_pinned_sha}\n", encoding="utf-8")
        print(f"Pinned upstream SHA {new_pinned_sha} in {sha_file}")

    reuse_path.write_text(generated, encoding="utf-8")
    print(f"Wrote {reuse_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
