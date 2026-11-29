# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Where a campaign's bulk artifacts go when the repository keeps only the
small tier.

A campaign repository commits what makes a run readable and diffable:
injections.csv, faultlist.json, metadata.json, provenance.json, report.tsv,
the golden and the classification. The per-injection tree (state dumps,
m5out, gem5 logs, config dumps) is large and belongs elsewhere, addressed
by campaign id so the manifest can point at it.

The store is deliberately thin. Four verbs cover packing a finished
campaign, fetching it back, checking before a rerun, and printing a link:

    put(campaign_id, path)   archive a campaign directory
    get(campaign_id, dest)   restore it
    exists(campaign_id)      is it there
    url(campaign_id)         where it is, for a report or a manifest

Providers resolve by URI scheme. Two ship:

    file:///srv/hfim/results-archive      a directory (local disk or a mount)
    ssh://user@host/srv/hfim/archive      scp to a server

The cloud schemes (gdrive://, onedrive://, dropbox://) are reserved so a
manifest written today stays valid when one is implemented; asking for one
now raises rather than silently doing nothing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

ARCHIVE_SUFFIX = ".tar.gz"

# Files a campaign repository is expected to commit. Everything else in a
# campaign directory is bulk and belongs in the store.
SMALL_TIER = (
    "injections.csv", "faultlist.json", "metadata.json", "provenance.json",
    "report.tsv", "results.txt", "classification.json", "outcomes.csv",
)

RESERVED_SCHEMES = ("gdrive", "onedrive", "dropbox", "s3", "gs")


class ResultsStoreError(RuntimeError):
    """The store could not be reached, or was asked for something it does
    not implement."""


@dataclass
class ResultsStore:
    """Base: a store addressed by campaign id."""

    uri: str

    def put(self, campaign_id: str, path: str) -> str:
        raise NotImplementedError

    def get(self, campaign_id: str, dest: str) -> str:
        raise NotImplementedError

    def exists(self, campaign_id: str) -> bool:
        raise NotImplementedError

    def url(self, campaign_id: str) -> str:
        return f"{self.uri.rstrip('/')}/{campaign_id}{ARCHIVE_SUFFIX}"


def _pack(campaign_dir: str, campaign_id: str) -> str:
    """Tar a campaign directory into a temporary archive. The small tier is
    included too: an archive should restore the whole run, not a fragment."""
    src = Path(campaign_dir)
    if not src.is_dir():
        raise ResultsStoreError(f"not a campaign directory: {campaign_dir}")
    tmp = Path(tempfile.mkdtemp(prefix="hfim-store-")) / f"{campaign_id}{ARCHIVE_SUFFIX}"
    with tarfile.open(tmp, "w:gz") as tar:
        tar.add(src, arcname=campaign_id)
    return str(tmp)


def _unpack(archive: str, dest: str, campaign_id: str) -> str:
    out = Path(dest)
    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        # A store archive is ours, but refuse paths that would escape dest.
        for member in tar.getmembers():
            target = (out / member.name).resolve()
            if not str(target).startswith(str(out.resolve())):
                raise ResultsStoreError(
                    f"archive member escapes the destination: {member.name}")
        tar.extractall(out)
    return str(out / campaign_id)


class FileStore(ResultsStore):
    """file:///path - a directory on local disk or a mounted share."""

    @property
    def root(self) -> Path:
        parsed = urlparse(self.uri)
        return Path(parsed.path).expanduser()

    def _archive(self, campaign_id: str) -> Path:
        return self.root / f"{campaign_id}{ARCHIVE_SUFFIX}"

    def put(self, campaign_id: str, path: str) -> str:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = _pack(path, campaign_id)
        try:
            shutil.move(tmp, self._archive(campaign_id))
        finally:
            shutil.rmtree(Path(tmp).parent, ignore_errors=True)
        return str(self._archive(campaign_id))

    def get(self, campaign_id: str, dest: str) -> str:
        archive = self._archive(campaign_id)
        if not archive.is_file():
            raise ResultsStoreError(f"{campaign_id} is not in {self.uri}")
        return _unpack(str(archive), dest, campaign_id)

    def exists(self, campaign_id: str) -> bool:
        return self._archive(campaign_id).is_file()


class SSHStore(ResultsStore):
    """ssh://[user@]host/path - scp, the transport the client already uses."""

    @property
    def _target(self):
        parsed = urlparse(self.uri)
        if not parsed.hostname:
            raise ResultsStoreError(f"ssh store needs a host: {self.uri}")
        host = f"{parsed.username}@{parsed.hostname}" if parsed.username else parsed.hostname
        return host, parsed.path.rstrip("/")

    def _run(self, argv, **kw):
        try:
            return subprocess.run(argv, capture_output=True, text=True, **kw)
        except OSError as exc:
            raise ResultsStoreError(f"{argv[0]} not available: {exc}") from None

    def put(self, campaign_id: str, path: str) -> str:
        host, root = self._target
        tmp = _pack(path, campaign_id)
        try:
            mk = self._run(["ssh", host, f"mkdir -p {root}"])
            if mk.returncode != 0:
                raise ResultsStoreError(f"cannot create {root} on {host}: {mk.stderr.strip()}")
            cp = self._run(["scp", "-q", tmp, f"{host}:{root}/{campaign_id}{ARCHIVE_SUFFIX}"])
            if cp.returncode != 0:
                raise ResultsStoreError(f"scp to {host} failed: {cp.stderr.strip()}")
        finally:
            shutil.rmtree(Path(tmp).parent, ignore_errors=True)
        return self.url(campaign_id)

    def get(self, campaign_id: str, dest: str) -> str:
        host, root = self._target
        tmpdir = tempfile.mkdtemp(prefix="hfim-store-")
        local = os.path.join(tmpdir, f"{campaign_id}{ARCHIVE_SUFFIX}")
        try:
            cp = self._run(["scp", "-q", f"{host}:{root}/{campaign_id}{ARCHIVE_SUFFIX}", local])
            if cp.returncode != 0:
                raise ResultsStoreError(
                    f"{campaign_id} is not in {self.uri}: {cp.stderr.strip()}")
            return _unpack(local, dest, campaign_id)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def exists(self, campaign_id: str) -> bool:
        host, root = self._target
        probe = self._run(["ssh", host, f"test -f {root}/{campaign_id}{ARCHIVE_SUFFIX}"])
        return probe.returncode == 0


def open_store(uri: str) -> ResultsStore:
    """Resolve a store URI to a provider."""
    if not uri:
        raise ResultsStoreError("no results store configured (results_store: <uri>)")
    scheme = urlparse(uri).scheme or "file"
    if scheme == "file":
        return FileStore(uri if "://" in uri else f"file://{os.path.abspath(uri)}")
    if scheme == "ssh":
        return SSHStore(uri)
    if scheme in RESERVED_SCHEMES:
        raise ResultsStoreError(
            f"{scheme}:// is reserved but not implemented. The store interface "
            f"is provider-agnostic; add a ResultsStore subclass for {scheme} "
            f"and register it in open_store().")
    raise ResultsStoreError(f"unknown results store scheme: {scheme}://")


def store_from_config(config: dict, template: Optional[dict] = None) -> Optional[ResultsStore]:
    """The results store: HFIM_RESULTS_STORE, else the campaign's
    `results_store:`, else the one the template's hfim.yaml names; None when
    results stay local. A Neutral Setting, so the more specific source wins:
    the Operator Override over the files."""
    from fim.core.results_view import results_store_uri
    uri = results_store_uri(config, template)
    return open_store(uri) if uri else None


def split_tier(campaign_dir: str):
    """Return (small, bulk): the paths a repository commits, and the rest."""
    root = Path(campaign_dir)
    small, bulk = [], []
    for p in sorted(root.iterdir()):
        (small if p.name in SMALL_TIER else bulk).append(str(p))
    return small, bulk
