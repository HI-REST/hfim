# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Fetcher: copy each Server Campaign directory to the same relative path
on the Local Machine, whole or not at all.

For each campaign: GET its manifest, GET every file into
`.hfim/local/incoming/<submission id>/<campaign id>/`, check each content
hash with the AS ContentHasher, then publish with one rename to
`<output_dir>/<campaign id>/`. A destination that exists is
never written: with the same content the campaign counts as fetched, with
other content the Fetch of that campaign stops and keeps the incoming copy
(invariant 30). The Submission log goes to logs/server/<server>/<id>.log.
"""
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional

from fim.core.artifacts import ContentHasher
from fim.core.artifacts.hashing import hash_bytes
from fim.core.artifacts.records import canonical_json

from .api import ApiClient, ApiError


class FetchError(Exception):
    pass


@dataclass
class FetchReport:
    published: Dict[str, Path] = field(default_factory=dict)
    same: Dict[str, Path] = field(default_factory=dict)
    conflicts: Dict[str, str] = field(default_factory=dict)
    failed: Dict[str, str] = field(default_factory=dict)
    log: Optional[Path] = None

    @property
    def ok(self) -> bool:
        return not self.conflicts and not self.failed


def _safe_rel(rel: str) -> str:
    p = PurePosixPath(rel)
    if p.is_absolute() or not rel or any(part in ("..", "") for part in p.parts) or "\\" in rel:
        raise FetchError(f"the Server named an unsafe path: {rel!r}")
    return p.as_posix()


def manifest_hash(manifest: Dict) -> str:
    files = sorted(({"path": f["path"], "hash": f["hash"]} for f in manifest.get("files", [])),
                   key=lambda f: f["path"])
    return hash_bytes(canonical_json(files))


def _tree(directory: Path, hasher: ContentHasher) -> Dict[str, str]:
    return {rel: digest for rel, (_, digest) in hasher.hash_tree(directory, directory,
                                                                 excludes=()).items()}


class Fetcher:
    def __init__(self, root: Path, journal, *, out: Callable[[str], None] = print,
                 hasher: Optional[ContentHasher] = None):
        self.root = Path(root).resolve()
        self.journal = journal
        self.out = out
        self.hasher = hasher or ContentHasher()

    def incoming(self, sid: str) -> Path:
        return self.root / ".hfim" / "local" / "incoming" / sid

    def fetch(self, api: ApiClient, sub, only: Optional[List[str]] = None) -> FetchReport:
        report = FetchReport()
        for c in sub.campaigns:
            if only and c.campaign_id not in only:
                continue
            try:
                self._campaign(api, sub, c, report)
            except (ApiError, FetchError, OSError) as e:
                report.failed[c.campaign_id] = str(e)
                self.out(f"{c.campaign_id}: not fetched: {e}")
            self.journal.save(sub)
        try:
            report.log = self._log(api, sub)
        except (ApiError, OSError) as e:
            self.out(f"{sub.submission_id}: the Submission log was not fetched: {e}")
        return report

    def _campaign(self, api: ApiClient, sub, c, report: FetchReport) -> None:
        sid, cid = sub.submission_id, c.campaign_id
        _safe_rel(cid)
        manifest = api.campaign_manifest(sid, cid)
        files = manifest.get("files") or []
        mhash = manifest_hash(manifest)
        if manifest.get("manifest_hash") and manifest["manifest_hash"] != mhash:
            raise FetchError(f"the manifest names hash {manifest['manifest_hash']}, its file "
                             f"list gives {mhash}")
        dest = self.root / _safe_rel(c.output_dir) / cid
        stage = self.incoming(sid) / cid
        stage.mkdir(parents=True, exist_ok=True)
        expected: Dict[str, str] = {}
        for f in files:
            rel = _safe_rel(str(f["path"]))
            expected[rel] = str(f["hash"])
            target = stage / rel
            if target.is_file() and self.hasher.hash_file(target) == f["hash"]:
                continue
            if target.is_file() and target.stat().st_size >= int(f.get("size") or 0):
                target.unlink()          # a whole copy with the wrong content: start over
            api.download(sid, cid, rel, target)
            got = self.hasher.hash_file(target)
            if got != f["hash"]:
                target.unlink(missing_ok=True)
                raise FetchError(f"{rel}: the content hash {got} is not the {f['hash']} "
                                 f"the Server listed; run the fetch again")
            if f.get("mode"):
                os.chmod(target, int(f["mode"]) & 0o777)
        extra = set(_tree(stage, self.hasher)) - set(expected)
        for rel in extra:                # left from an older manifest
            (stage / rel).unlink()
        if dest.exists() or dest.is_symlink():
            if dest.is_dir() and _tree(dest, self.hasher) == expected:
                shutil.rmtree(stage, ignore_errors=True)
                report.same[cid] = dest
                sub.fetched[cid] = mhash
                self.out(f"{cid}: already here with the same content, {dest}")
                return
            report.conflicts[cid] = str(dest)
            self.out(f"{cid}: {dest} exists with other content, so nothing was written there; "
                     f"the fetched copy is in {stage}")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.rename(stage, dest)           # one rename: a reader sees all of it or none
        sub.fetched[cid] = mhash
        report.published[cid] = dest
        self.out(f"{cid}: fetched {len(files)} files into {dest.relative_to(self.root)}")

    def _log(self, api: ApiClient, sub) -> Optional[Path]:
        data = api.log(sub.submission_id)
        dest = self.root / "logs" / "server" / sub.server / f"{sub.submission_id}.log"
        if dest.exists():
            if dest.read_bytes() == data:
                return dest
            keep = self.incoming(sub.submission_id) / "submission.log"
            keep.parent.mkdir(parents=True, exist_ok=True)
            keep.write_bytes(data)
            self.out(f"{dest} exists with other content; the fetched log is in {keep}")
            return keep
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.part")
        tmp.write_bytes(data)
        os.rename(tmp, dest)
        return dest
