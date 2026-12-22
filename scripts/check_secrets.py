#!/usr/bin/env python3
"""
Fail if a tracked file contains a Mem0 API key.

One was once committed to docs/agents.md (see docs/SECURITY.md). This check
needs only Python and git, so it runs anywhere the tests do. It covers that one
kind of key; the Secret Scan workflow runs gitleaks for everything else, and
for history and built packages.

Findings are reported as path and line only: echoing the value would copy it
into terminals and CI logs.

Usage:
    python scripts/check_secrets.py [repository]

Exit status: 0 nothing found, 1 key found, 2 the files could not be listed.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
# Kept identical to the mem0-api-key rule in .gitleaks.toml. Placeholders such as
# "m0-your-key-here" do not match: a real key has no separators after "m0-".
MEM0_KEY = re.compile(rb"\b(m0-[A-Za-z0-9]{20,})")


def tracked_files(root: Path) -> list[Path]:
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True)
    return [root / os.fsdecode(name) for name in listed.stdout.split(b"\0") if name]


def find_keys(root: Path) -> list[tuple[str, int]]:
    """Return (relative path, line number) for every line holding a key."""
    found = []
    for path in tracked_files(root):
        # A symlink may point outside the repository, and a file deleted but not
        # yet staged has no content to check.
        if path.is_symlink() or not path.is_file():
            continue
        # Bytes, so that a binary or oddly encoded file cannot hide a key.
        for number, line in enumerate(path.read_bytes().split(b"\n"), start=1):
            if MEM0_KEY.search(line):
                found.append((path.relative_to(root).as_posix(), number))
    return found


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check tracked files for Mem0 API keys")
    parser.add_argument("root", nargs="?", type=Path, default=REPO_ROOT, help="repository to check")
    args = parser.parse_args(argv)

    try:
        found = find_keys(args.root.resolve())
    except (OSError, subprocess.CalledProcessError) as error:
        print(f"could not list tracked files in {args.root}: {error}", file=sys.stderr)
        return 2

    for name, number in found:
        print(f"{name}:{number}: Mem0 API key (value not shown)")
    if found:
        print("Remove it, read the key from MEM0_API_KEY instead, and revoke the exposed key.")
        return 1
    print("OK: no Mem0 API key in tracked files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
