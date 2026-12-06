"""Restore Git metadata for an unmodified GitHub ZIP using a verified remote tree."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

REMOTE = "https://github.com/Aoki-311/oura_navi_monitor.git"


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "-c", "core.autocrlf=false", *args],
        check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def initialize_checkout(root: Path, remote: str = REMOTE, ref: str = "main") -> str:
    if (root / ".git").exists():
        raise ValueError("This directory already has Git metadata. Continue with git status.")
    if ref != "main" and not re.fullmatch(r"[0-9a-f]{40}", ref):
        raise ValueError("--ref must be main or one complete 40-character commit SHA.")
    git(root, "init", "--initial-branch=main")
    git(root, "remote", "add", "origin", remote)
    target = "refs/heads/main:refs/remotes/origin/main" if ref == "main" else ref
    git(root, "fetch", "--depth=1", "origin", target)
    sha = git(root, "rev-parse", "FETCH_HEAD")
    tree = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-rz", "--full-tree", sha],
        check=True, capture_output=True,
    ).stdout
    mismatches = []
    for row in tree.split(b"\0"):
        if not row:
            continue
        metadata, raw_name = row.split(b"\t", 1)
        mode, kind, expected = metadata.split()
        name = raw_name.decode("utf-8")
        path = root / name
        if kind != b"blob" or not path.is_file():
            mismatches.append(name)
            continue
        data = os.readlink(path).encode("utf-8") if mode == b"120000" and path.is_symlink() else path.read_bytes()
        actual = hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()
        if actual != expected.decode("ascii"):
            mismatches.append(name)
    if mismatches:
        raise ValueError(
            "ZIP files differ from the selected GitHub version. Working files were preserved. "
            "Use the matching --ref or download a fresh ZIP before editing. Mismatches: "
            + ", ".join(mismatches[:12])
        )
    git(root, "reset", "--mixed", sha)
    git(root, "config", "core.filemode", "false")
    if ref == "main":
        git(root, "branch", "--set-upstream-to=origin/main", "main")
    return sha


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initialize", action="store_true", help="Fetch and verify ZIP files, then restore local Git metadata.")
    parser.add_argument("--ref", default="main", help="main or the full commit SHA used for this ZIP.")
    args = parser.parse_args()
    if not args.initialize:
        parser.print_help()
        return 0
    root = Path(__file__).resolve().parents[2]
    try:
        sha = initialize_checkout(root, ref=args.ref)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        if isinstance(error, subprocess.CalledProcessError):
            print(error.stderr, file=sys.stderr)
        return 1
    print("Git ready on main at " + sha)
    print("Next: git status")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
