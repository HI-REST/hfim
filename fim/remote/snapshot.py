# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Snapshot: the repository files the campaigns of one Submission read,
as the Staleness service's input set names them.

SnapshotBuilder asks the StalenessService for the input files of each
campaign (`input_files`), keeps the ones inside the repository, drops every
file under a Generated Path, and hashes each with the ContentHasher, so
no second hashing code exists. Git does not choose files;
it only adds the commit and the dirty flag to the Snapshot Identity.
"""
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence

from fim.core.artifacts import ContentHasher
from fim.core.artifacts.hashing import hash_bytes
from fim.core.artifacts.records import ABSENT, canonical_json

# What hfim keeps in a repository for this machine alone (doctor's answers,
# a run's resolution, the Snapshot journal, the hash cache). Nobody commits
# it, and it is never anyone's uncommitted work.
LOCAL_STATE = (".hfim/local", ".hfim/hash-cache.json")
# Paths a run writes. Never part of a Snapshot.
GENERATED_PATHS = ("build", "golden", "results", "logs") + LOCAL_STATE


class SnapshotError(Exception):
    """The Snapshot cannot be made; nothing was sent."""


@dataclass(frozen=True)
class ManifestEntry:
    path: str
    mode: int
    size: int
    hash: str

    def to_dict(self) -> Dict[str, object]:
        return {"path": self.path, "mode": self.mode, "size": self.size, "hash": self.hash}


@dataclass
class SnapshotManifest:
    entries: List[ManifestEntry]

    def to_dict(self) -> Dict[str, object]:
        return {"version": 1, "files": [e.to_dict() for e in self.entries]}

    @property
    def hash(self) -> str:
        return hash_bytes(canonical_json(self.to_dict()))

    @property
    def size(self) -> int:
        return sum(e.size for e in self.entries)

    def paths(self) -> List[str]:
        return [e.path for e in self.entries]


@dataclass(frozen=True)
class SnapshotIdentity:
    git_commit: str
    dirty: bool
    manifest_hash: str

    def to_dict(self) -> Dict[str, object]:
        return {"manifest_hash": self.manifest_hash, "git_commit": self.git_commit,
                "dirty": self.dirty}


@dataclass
class Snapshot:
    root: Path
    manifest: SnapshotManifest
    identity: SnapshotIdentity
    files: Dict[str, Path] = field(default_factory=dict)    # relative path -> file

    def blob_paths(self) -> Dict[str, Path]:
        """Content hash -> one file with that content."""
        out: Dict[str, Path] = {}
        for e in self.manifest.entries:
            out.setdefault(e.hash, self.files[e.path])
        return out


def is_generated(rel: str) -> bool:
    return any(rel == g or rel.startswith(g + "/") for g in GENERATED_PATHS)


def git_env() -> Dict[str, str]:
    """The environment without git's own pointers. A caller can have them
    set (a pre-commit hook exports GIT_DIR and GIT_INDEX_FILE), and they
    would make git describe another repository than the one in cwd."""
    return {k: v for k, v in os.environ.items()
            if not k.startswith(("GIT_DIR", "GIT_INDEX", "GIT_WORK_TREE",
                                 "GIT_OBJECT", "GIT_COMMON"))}


def uncommitted_work(root: Path) -> str:
    """`git status --porcelain` of the repository at `root` without hfim's
    LOCAL_STATE: what someone changed and did not commit. Counting that
    state made every repository dirty after a `hfim doctor` or a run, so
    `hfim template update` refused the very person
    doctor had told to run them. Raises OSError or SubprocessError when git
    cannot be asked."""
    status = subprocess.run(["git", "status", "--porcelain", "--", ".",
                             *(f":(exclude){p}" for p in LOCAL_STATE)],
                            cwd=str(root), capture_output=True, text=True, timeout=30,
                            env=git_env())
    return status.stdout.strip()


# How .gitignore names each LOCAL_STATE path, and a path under it to ask
# git about (a directory is ignored when a file in it is).
_IGNORE_LINES = {".hfim/local": (".hfim/local/", ".hfim/local/resolved"),
                 ".hfim/hash-cache.json": (".hfim/hash-cache.json", ".hfim/hash-cache.json")}


def commit_first(root: Path, message: str) -> List[str]:
    """The commands that commit a repository's work before hfim changes it
    (`hfim template update`), with hfim's LOCAL_STATE left
    out: a bare `git add -A` would commit .hfim/local and .hfim/hash-cache.json,
    which change with every run on this machine. The paths
    go into .gitignore when it does not name them, and are untracked first
    when git tracks them (the files stay on disk)."""
    root = Path(root)
    tracked: List[str] = []
    unignored = [line for line, _ in _IGNORE_LINES.values()]
    if (root / ".git").exists():
        env = git_env()
        r = subprocess.run(["git", "ls-files", "--", *LOCAL_STATE], cwd=str(root),
                           capture_output=True, text=True, timeout=30, env=env)
        tracked = [p for p in LOCAL_STATE if r.returncode == 0 and any(
            line == p or line.startswith(p + "/") for line in r.stdout.splitlines())]
        unignored = [line for line, probe in _IGNORE_LINES.values()
                     if subprocess.run(["git", "check-ignore", "-q", "--no-index", "--", probe],
                                       cwd=str(root), capture_output=True, timeout=30,
                                       env=env).returncode != 0]
    out = []
    if tracked:
        out.append(f"git rm -r -q --cached -- {' '.join(tracked)}")
    if unignored:
        out.append(f"printf '%s\\n' {' '.join(unignored)} >> .gitignore")
    out.append(f"git add -A && git commit -m \"{message}\"")
    return out


def git_identity(root: Path) -> Dict[str, object]:
    """The commit and the dirty flag of the repository, or `none`."""
    env = git_env()
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(root), capture_output=True,
                              text=True, timeout=10, env=env)
        if head.returncode != 0:
            return {"git_commit": "none", "dirty": False}
        dirty = bool(uncommitted_work(root))
    except (OSError, subprocess.SubprocessError):
        return {"git_commit": "none", "dirty": False}
    return {"git_commit": head.stdout.strip(), "dirty": dirty}


def _mode(path: Path) -> int:
    return 0o755 if os.access(path, os.X_OK) else 0o644


def default_input_files(campaign: Path) -> List[Path]:
    """The Staleness input set of one campaign file on this machine.

    The Simulator Install of this machine is not asked: it adds no
    repository file to the input set, and the Server checks its own install
    in the preflight. So a Local Machine without the simulator installed
    can still send a campaign to a Server.
    """
    from fim.core.artifacts import PlanRequest
    from fim.core.artifacts.adapters import service_for
    from fim.core.artifacts.records import InputFingerprint
    svc = service_for(campaign, persist_cache=False)

    class _NotAsked:
        def fingerprint(self, lc):
            return InputFingerprint("simulator", "not-asked", ABSENT)

    svc.simulator = _NotAsked()
    return list(svc.input_files(PlanRequest(Path(campaign))))


class SnapshotBuilder:
    def __init__(self, root: Path, *, hasher: Optional[ContentHasher] = None,
                 input_files: Callable[[Path], Sequence[Path]] = default_input_files,
                 git: Callable[[Path], Dict[str, object]] = git_identity):
        self.root = Path(root).resolve()
        self.hasher = hasher or ContentHasher()
        self._input_files = input_files
        self._git = git

    def rel(self, path: Path) -> Optional[str]:
        """The path relative to the repository, or None when it is outside."""
        p = Path(path)
        p = p if p.is_absolute() else self.root / p
        try:
            return p.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return None

    def build(self, campaigns: Iterable[Path], extra: Iterable[Path] = (),
              skip: Iterable[Path] = ()) -> Snapshot:
        """The Snapshot of these campaign files. `extra` adds files the
        Submission names itself (a batch file); `skip` drops files that only
        exist for the duration of the build (expanded batch entries)."""
        skipped = {Path(p).resolve() for p in skip}
        files: Dict[str, Path] = {}
        outside: List[str] = []
        for campaign in campaigns:
            for f in self._input_files(Path(campaign)):
                f = Path(f)
                if f.resolve() in skipped:
                    continue
                rel = self.rel(f)
                if rel is None:
                    outside.append(str(f))
                    continue
                if is_generated(rel) or not f.resolve().is_file():
                    continue
                files[rel] = f.resolve()
        for f in extra:
            rel = self.rel(Path(f))
            if rel is None:
                outside.append(str(f))
            elif not is_generated(rel):
                files[rel] = Path(f).resolve()
        if outside:
            raise SnapshotError(
                "these input files are outside the repository, so a Server cannot get them "
                "(move them into the repository and name them relative to it): "
                + ", ".join(sorted(set(outside))))
        entries = []
        for rel in sorted(files):
            path = files[rel]
            digest = self.hasher.hash_file(path)
            entries.append(ManifestEntry(rel, _mode(path), path.stat().st_size, digest))
        manifest = SnapshotManifest(entries)
        git = self._git(self.root)
        identity = SnapshotIdentity(str(git["git_commit"]), bool(git["dirty"]), manifest.hash)
        return Snapshot(self.root, manifest, identity, files)
