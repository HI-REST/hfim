#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
# scripts/release.sh [--dry-run] <version>
# Set the package version. Create a local
# release commit and annotated tag; --dry-run only prints the proposed diff.
set -euo pipefail
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE
cd "$(dirname "$0")/.."

dry=0
if [ "${1:-}" = "--dry-run" ]; then dry=1; shift; fi
if [ "$#" -ne 1 ] || ! [[ "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    echo "usage: scripts/release.sh [--dry-run] <version>" >&2
    exit 2
fi
version="$1"
tag="v$version"
if [ "$dry" = 0 ]; then
    if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
        echo "Commit or stash tracked changes before making a release." >&2
        exit 1
    fi
    if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
        echo "Tag $tag already exists." >&2
        exit 1
    fi
fi

python3 - "$version" "$dry" <<'PY'
import difflib
from pathlib import Path
import re
import sys

version, dry = sys.argv[1:]
# The version is stated in two places. The install guide names no version:
# `pipx install hfim-cli` takes the latest release from PyPI.
semver = r"\d+\.\d+\.\d+"
rules = {
    "fim/__init__.py": [r'^(__version__ = ")' + semver + r'(?="$)'],
    "pyproject.toml": [r'^(version = ")' + semver + r'(?="$)'],
}
updates = {}
for name, patterns in rules.items():
    path = Path(name)
    old = path.read_text()
    new = old
    for pattern in patterns:
        new, count = re.subn(pattern, lambda m: m[1] + version, new, flags=re.M)
        if count != 1:
            sys.exit(f"{path}: expected one release pin for {pattern!r}, found {count}")
    updates[path] = old, new

for path, (old, new) in updates.items():
    if dry == "1":
        sys.stdout.writelines(difflib.unified_diff(
            old.splitlines(keepends=True), new.splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}",
        ))
    else:
        path.write_text(new)
PY

if [ "$dry" = 1 ]; then
    echo "Would commit the package and manual together and tag $tag."
    exit 0
fi

git add -- fim/__init__.py pyproject.toml
if ! git diff --cached --quiet; then
    git commit -q -m "Release hfim $version" \
        -m "Set the package version to $tag."
fi
git tag -a "$tag" -m "hfim $version"
echo "Created local tag $tag. To publish the release:"
echo "  git push --atomic origin $(git rev-parse --abbrev-ref HEAD) $tag"
