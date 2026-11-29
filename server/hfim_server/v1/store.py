# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Files of Server API v1 under the User Base of the account.

    <v1 root>/blobs/<2 hex>/<64 hex>                  content, by its sha256
    <v1 root>/workspaces/<ws>/snapshots/<64 hex>.json  staged Snapshot Manifests
    <v1 root>/workspaces/<ws>/runs/<submission id>/    one Run Tree per Submission
    <v1 root>/workspaces/<ws>/golden/ and builds/      shared by Record Key
                                                       (hfim's WorkspaceArtifactStore)
    <v1 root>/logs/<submission id>.log                 the Submission log

The v1 root is FIM_V1_ROOT, else <FIM_USER_BASE>/v1. Every content hash and
the manifest hash rule come from hfim (fim.core.artifacts), so the
client and the Server compute them with the same code.
"""
import os
import re
import shutil
import uuid
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional

from fim.core.artifacts.hashing import ContentHasher, hash_bytes
from fim.core.artifacts.records import canonical_json

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
# Paths a run writes: never part of a Snapshot, so a Run Tree comparison
# leaves them out.
GENERATED = ("build", "golden", "results", "logs", ".hfim")


class StoreError(Exception):
    def __init__(self, status: int, code: str, message: str, fix: str = "", **extra):
        super().__init__(message)
        self.status, self.code, self.message, self.fix = status, code, message, fix
        self.extra = extra


def v1_root() -> Path:
    explicit = os.environ.get("FIM_V1_ROOT", "").strip()
    if explicit:
        return Path(explicit)
    base = os.environ.get("FIM_USER_BASE", "").strip() or os.path.expanduser("~")
    return Path(base) / "v1"


def check_name(kind: str, value: str) -> str:
    if not NAME.match(value or ""):
        raise StoreError(400, f"bad_{kind}", f"{value!r} is not a valid {kind} name")
    return value


def check_digest(value: str) -> str:
    if not DIGEST.match(value or ""):
        raise StoreError(400, "bad_hash", f"{value!r} is not sha256:<64 hex>")
    return value


def safe_rel(rel: str) -> str:
    p = PurePosixPath(rel)
    if (not rel or p.is_absolute() or "\\" in rel
            or any(part in ("", ".", "..") for part in p.parts)):
        raise StoreError(400, "unsafe_path", f"{rel!r} is not a relative path inside "
                         "the repository")
    return p.as_posix()


def manifest_hash(manifest: Dict) -> str:
    """The name of a Snapshot Manifest: the hash of its canonical JSON."""
    return hash_bytes(canonical_json(manifest))


def campaign_manifest_hash(files: Iterable[Dict]) -> str:
    """The hash of a campaign directory listing: canonical JSON of the
    sorted [{path, hash}], as the client computes it."""
    pairs = sorted(({"path": f["path"], "hash": f["hash"]} for f in files),
                   key=lambda f: f["path"])
    return hash_bytes(canonical_json(pairs))


class Store:
    def __init__(self, root: Optional[Path] = None):
        self.root = Path(root) if root else v1_root()

    # -- blobs ---------------------------------------------------------------

    def blob_path(self, digest: str) -> Path:
        hexd = check_digest(digest).split(":", 1)[1]
        return self.root / "blobs" / hexd[:2] / hexd

    def has_blob(self, digest: str) -> bool:
        try:
            return self.blob_path(digest).is_file()
        except StoreError:
            return False

    def put_blob(self, digest: str, data: bytes, max_bytes: int) -> bool:
        """Store one content. True when it was new. The Server checks the hash."""
        path = self.blob_path(digest)
        if len(data) > max_bytes:
            raise StoreError(413, "blob_too_large", f"{len(data)} bytes is more than the "
                             f"{max_bytes} a blob may have")
        if hash_bytes(data) != digest:
            raise StoreError(400, "hash_mismatch", "the content does not have this hash")
        if path.is_file():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        return True

    # -- Workspaces and Snapshots -----------------------------------------------

    def workspace(self, ws: str) -> Path:
        return self.root / "workspaces" / check_name("workspace", ws)

    def snapshot_path(self, ws: str, mhash: str) -> Path:
        return self.workspace(ws) / "snapshots" / (check_digest(mhash).split(":", 1)[1] + ".json")

    def stage(self, ws: str, mhash: str, manifest: Dict) -> List[str]:
        """Stage a Snapshot Manifest. Returns the hashes still missing (then
        nothing is staged). Idempotent."""
        if manifest_hash(manifest) != check_digest(mhash):
            raise StoreError(400, "manifest_hash", "the Manifest does not have this hash")
        if manifest.get("version") != 1 or not isinstance(manifest.get("files"), list):
            raise StoreError(400, "bad_manifest", "a Manifest is {version: 1, files: [...]}")
        seen = set()
        for f in manifest["files"]:
            rel = safe_rel(str(f.get("path", "")))
            if rel in seen:
                raise StoreError(400, "bad_manifest", f"{rel} is listed twice")
            seen.add(rel)
            check_digest(str(f.get("hash", "")))
            if any(rel == g or rel.startswith(g + "/") for g in GENERATED):
                raise StoreError(400, "generated_path", f"{rel} is under a path a run "
                                 "writes; a Snapshot never holds it")
        missing = sorted({f["hash"] for f in manifest["files"] if not self.has_blob(f["hash"])})
        if missing:
            return missing
        path = self.snapshot_path(ws, mhash)
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(canonical_json(manifest))
            os.replace(tmp, path)
        return []

    def staged(self, ws: str, mhash: str) -> Optional[Dict]:
        import json
        try:
            return json.loads(self.snapshot_path(ws, mhash).read_bytes())
        except (OSError, ValueError):
            return None

    # -- Run Trees ---------------------------------------------------------------

    def run_tree(self, ws: str, sid: str) -> Path:
        return self.workspace(ws) / "runs" / check_name("submission", sid)

    def make_run_tree(self, ws: str, sid: str, manifest: Dict,
                      inline: Dict[str, bytes]) -> Path:
        """Write the Snapshot into a new Run Tree, then the expanded batch
        entries beside their batch file. Published with one rename, so a
        Run Tree is whole or absent."""
        final = self.run_tree(ws, sid)
        if final.exists():
            return final
        tmp = final.parent / f".tmp-{sid}-{uuid.uuid4().hex[:8]}"
        tmp.mkdir(parents=True)
        try:
            for f in manifest["files"]:
                rel = safe_rel(f["path"])
                dest = tmp / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.blob_path(f["hash"]), dest)
                os.chmod(dest, int(f.get("mode") or 0o644) & 0o777)
            for rel, data in inline.items():
                dest = tmp / safe_rel(rel)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            os.rename(tmp, final)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return final

    def log_path(self, sid: str) -> Path:
        return self.root / "logs" / f"{check_name('submission', sid)}.log"

    # -- campaign results ----------------------------------------------------------

    @staticmethod
    def campaign_files(directory: Path) -> List[Dict]:
        hasher = ContentHasher()
        files = []
        if not directory.is_dir():
            return files
        for rel, (path, digest) in sorted(hasher.hash_tree(directory, directory,
                                                           excludes=()).items()):
            if Path(path).is_symlink():
                continue
            st = Path(path).stat()
            files.append({"path": rel, "size": st.st_size, "hash": digest,
                          "mode": st.st_mode & 0o777})
        return files


def free_bytes(path: Path) -> Optional[int]:
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        st = os.statvfs(p)
    except OSError:
        return None
    return st.f_bavail * st.f_frsize
