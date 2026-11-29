# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The ArtifactStore of a Workspace.

On a Server every Submission runs in its own Run Tree, a fresh copy of the
Snapshot. The Run Trees of one Workspace share their Artifacts by Record
Key, so a second Submission of the same Program reuses the first one's
Build and Golden, and no Submission ever writes into another one's files:

    <workspace>/golden/<benchmark>/<golden key>/        Goldens and Checkpoints
    <workspace>/builds/<target>/<build key>/            a copy of each Build

A Golden is published into the shared golden root with the atomic rename of
LocalArtifactStore, so it is whole or absent and never rewritten. A Build is
made in the Run Tree's own build directory, as on any Campaign Machine,
and then kept under its Build Record Key; a later Run Tree whose
Inputs give the same key gets a copy before it plans, so the plan finds the
Build fresh. The copy never shares an inode with the kept one, so a rebuild
in one Run Tree cannot change another one's Build.

Selected by `HFIM_WORKSPACE`, which the Server Infrastructure sets for the
Jobs of a Submission. The Workspace path never enters a Record Key:
it only says where Artifacts are kept.
"""
import contextlib
import fcntl
import os
import shutil
import uuid
from pathlib import Path
from typing import Iterator, Optional

from .records import InputRecord
from .store import LocalArtifactStore

WORKSPACE_ENV = "HFIM_WORKSPACE"


def workspace_root() -> Optional[Path]:
    value = os.environ.get(WORKSPACE_ENV, "").strip()
    return Path(value) if value else None


class WorkspaceArtifactStore(LocalArtifactStore):
    def __init__(self, root: Path, workspace: Path, golden_root: Optional[Path] = None):
        self.workspace = Path(workspace)
        super().__init__(root, golden_root or self.workspace / "golden")

    # -- Builds by Record Key ---------------------------------------------

    def kept_build(self, target: str, key: str) -> Optional[Path]:
        d = self.workspace / "builds" / target / key
        record = self.build_record(d, target)
        return d if record is not None and record.key == key else None

    def link_build(self, target: str, key: str, build_dir: Path) -> bool:
        """Copy the kept Build with this key into `build_dir`. False when no
        Build is kept under the key, or when `build_dir` already holds it."""
        kept = self.kept_build(target, key)
        if kept is None:
            return False
        have = self.build_record(build_dir, target)
        if have is not None and have.key == key:
            return False
        Path(build_dir).mkdir(parents=True, exist_ok=True)
        shutil.copytree(kept, build_dir, dirs_exist_ok=True, symlinks=True)
        return True

    def keep_build(self, build_dir: Path, target: str, record: InputRecord) -> Optional[Path]:
        """Keep a copy of a finished Build under its key. Nothing happens
        when one is kept already: a kept Build is never rewritten."""
        if record.artifact_kind != "build":
            raise ValueError("keep_build needs a build Record")
        if self.kept_build(target, record.key) is not None:
            return None
        final = self.workspace / "builds" / target / record.key
        final.parent.mkdir(parents=True, exist_ok=True)
        tmp = final.parent / f".tmp-{record.key}-{uuid.uuid4().hex[:8]}"
        try:
            # Links stay links: a build tree may hold links that only resolve
            # inside the Build Image (Zephyr's syscalls_links into its own
            # ZEPHYR_BASE), and following them fails on the dangling ones
            # or copies whole trees from outside the build.
            shutil.copytree(build_dir, tmp, symlinks=True)
            os.rename(tmp, final)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            if self.kept_build(target, record.key) is None:
                raise
            return None
        return final

    # -- one preparation at a time per Workspace ------------------------------

    @contextlib.contextmanager
    def preparing(self) -> Iterator[None]:
        """Two Preparation Jobs of one Workspace that need the same Golden
        would both measure it; the second publish would then find it taken.
        They take turns instead, and the second one finds it fresh."""
        self.workspace.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.workspace / ".prepare.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
