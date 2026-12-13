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
    ssh://user@host/srv/hfim/archive      a directory on a server, over ssh

The cloud schemes (gdrive://, onedrive://, dropbox://) are reserved so a
manifest written today stays valid when one is implemented; asking for one
now raises rather than silently doing nothing.
"""

from __future__ import annotations

import os
import re
import shlex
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

# A campaign id names one file in the store and one directory under the
# fetch destination, so it is one path component: the rule the Server
# applies to the campaign ids of a Submission (hfim_server/v1/store.py NAME).
CAMPAIGN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ResultsStoreError(RuntimeError):
    """The store could not be reached, or was asked for something it does
    not implement."""


def safe_campaign_id(campaign_id: str) -> str:
    """The campaign id, when it is a single safe path component."""
    if not isinstance(campaign_id, str) or not CAMPAIGN_ID.match(campaign_id) \
            or campaign_id in (".", ".."):
        raise ResultsStoreError(
            f"not a campaign id: {campaign_id!r} (at most 128 letters, digits, '.', "
            "'_' and '-', starting with a letter or digit)")
    return campaign_id


@dataclass
class ResultsStore:
    """Base: a store addressed by campaign id. Every verb checks the id here,
    once, before a provider turns it into a path or a command."""

    uri: str

    def put(self, campaign_id: str, path: str) -> str:
        return self._put(safe_campaign_id(campaign_id), path)

    def get(self, campaign_id: str, dest: str) -> str:
        return self._get(safe_campaign_id(campaign_id), dest)

    def exists(self, campaign_id: str) -> bool:
        return self._exists(safe_campaign_id(campaign_id))

    def url(self, campaign_id: str) -> str:
        return f"{self.uri.rstrip('/')}/{safe_campaign_id(campaign_id)}{ARCHIVE_SUFFIX}"

    def _put(self, campaign_id: str, path: str) -> str:
        raise NotImplementedError

    def _get(self, campaign_id: str, dest: str) -> str:
        raise NotImplementedError

    def _exists(self, campaign_id: str) -> bool:
        raise NotImplementedError


def _pack(campaign_dir: str, campaign_id: str) -> Path:
    """Tar a campaign directory into an archive in a new private temporary
    directory; the caller removes that directory. The small tier is included
    too: an archive should restore the whole run, not a fragment."""
    src = Path(campaign_dir)
    if not src.is_dir():
        raise ResultsStoreError(f"not a campaign directory: {campaign_dir}")
    tmp = Path(tempfile.mkdtemp(prefix="hfim-store-")) / f"{campaign_id}{ARCHIVE_SUFFIX}"
    with tarfile.open(tmp, "w:gz") as tar:
        tar.add(src, arcname=campaign_id)
    return tmp


def _inside(path: str, root: str) -> bool:
    return os.path.commonpath([path, root]) == root


def _data_mode(mode: int) -> int:
    """The mode a regular file (or a hardlink to one) gets on fetch: the rule
    of tarfile's "data" filter, applied here on every Python so the result
    never depends on which one runs. High bits and group/other write go,
    the owner keeps read and write, execute stays only where the owner had
    it."""
    mode &= 0o755
    if not mode & 0o100:
        mode &= ~0o111
    return mode | 0o600


def _check_member(member, root: str, top: str) -> None:
    """Refuse a member that would leave top (root/<campaign_id>), against
    the tree as it is on disk at that moment: os.path.realpath follows the
    links already extracted."""
    name = member.name
    if os.path.isabs(name) or ".." in Path(name).parts or "\\" in name:
        raise ResultsStoreError(f"archive member escapes the destination: {name}")
    if not (member.isdir() or member.isreg() or member.issym() or member.islnk()):
        raise ResultsStoreError(f"archive member is not a file or directory: {name}")
    target = os.path.realpath(os.path.join(root, name))
    if not _inside(target, top) or (target == top and not member.isdir()):
        raise ResultsStoreError(f"archive member escapes the destination: {name}")
    if member.issym():
        link = member.linkname
        dest_of_link = os.path.realpath(
            os.path.join(os.path.dirname(os.path.join(root, name)), link))
        if os.path.isabs(link) or not _inside(dest_of_link, top):
            raise ResultsStoreError(
                f"archive link escapes the destination: {name} -> {link}")
    elif member.islnk():
        dest_of_link = os.path.realpath(os.path.join(root, member.linkname))
        if os.path.isabs(member.linkname) or not _inside(dest_of_link, top):
            raise ResultsStoreError(
                f"archive link escapes the destination: {name} -> {member.linkname}")


def _extract(archive: str, root: str, campaign_id: str) -> None:
    """Extract the whole archive into root, an empty directory, refusing it
    at the first member that would leave root/<campaign_id>.

    Only directories, regular files and links are extracted. Attributes are
    not taken from the archive: directories get the default mode (a
    read-only directory in the archive never blocks its own files), files
    and every name of a hardlinked file get _data_mode, ownership is the
    fetching user's. These are the rules of tarfile's "data" filter, which
    is also passed where this Python has it; the checks here give every
    supported Python the same containment and the same modes.
    """
    top = os.path.join(root, campaign_id)
    use_filter = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
    files = []
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            _check_member(member, root, top)
            path = os.path.join(root, member.name)
            if member.isdir():
                os.makedirs(path, exist_ok=True)
                continue
            tar.extract(member, root, set_attrs=False, **use_filter)
            if member.isreg() or member.islnk():
                files.append((path, member))
    for path, member in files:
        if member.islnk():
            # A hardlink shares its inode with the file it names; the mode
            # comes from that member, so every name ends with the same one.
            continue
        os.chmod(path, _data_mode(member.mode))
        os.utime(path, (member.mtime, member.mtime))


def _publish(staged: str, run: str) -> None:
    """Move a staged run into place. A new run is one rename. Into an existing
    run the archive's files replace the run's and the run's other files
    stay, as a fetch always did; every move is checked first, so a conflict
    refuses the fetch before anything in the run changes. Only real
    directories of the run are entered, never a link."""
    if not os.path.lexists(run):
        os.rename(staged, run)
        return
    if os.path.islink(run) or not os.path.isdir(run):
        raise ResultsStoreError(f"the fetch destination is not a directory: {run}")
    moves = []

    def plan(src_dir: str, dst_dir: str) -> None:
        for name in sorted(os.listdir(src_dir)):
            src, dst = os.path.join(src_dir, name), os.path.join(dst_dir, name)
            src_is_dir = os.path.isdir(src) and not os.path.islink(src)
            dst_is_dir = os.path.isdir(dst) and not os.path.islink(dst)
            if src_is_dir and dst_is_dir:
                plan(src, dst)
            elif src_is_dir and os.path.lexists(dst):
                raise ResultsStoreError(
                    f"the fetch would replace a file of the run with a directory: {dst}")
            elif dst_is_dir:
                raise ResultsStoreError(
                    f"the fetch would replace a directory of the run with a file: {dst}")
            else:
                moves.append((src, dst))

    plan(staged, run)
    for d in sorted({os.path.dirname(dst) for _src, dst in moves}):
        if not os.access(d, os.W_OK | os.X_OK):
            raise ResultsStoreError(f"cannot write the fetch into {d}")
    for src, dst in moves:
        os.replace(src, dst)


def _unpack(archive: str, dest: str, campaign_id: str) -> str:
    """Extract a store archive into dest/<campaign_id>, and nowhere else.

    The archive comes from a store other people may write to. It is extracted
    whole into a new staging directory inside dest, each member checked as in
    _check_member, and only a completely accepted archive is published into
    dest/<campaign_id>; a refused one leaves dest as it was.
    """
    out = Path(dest)
    out.mkdir(parents=True, exist_ok=True)
    root_real = os.path.realpath(out)
    staging = tempfile.mkdtemp(prefix=".hfim-fetch-", dir=root_real)
    try:
        try:
            _extract(archive, staging, campaign_id)
        except (OSError, tarfile.TarError) as exc:
            raise ResultsStoreError(f"cannot extract {campaign_id}: {exc}") from None
        staged = os.path.join(staging, campaign_id)
        if not os.path.isdir(staged):
            raise ResultsStoreError(f"the archive holds no {campaign_id} directory")
        _publish(staged, os.path.join(root_real, campaign_id))
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return str(out / campaign_id)


class FileStore(ResultsStore):
    """file:///path - a directory on local disk or a mounted share."""

    @property
    def root(self) -> Path:
        parsed = urlparse(self.uri)
        return Path(parsed.path).expanduser()

    def _archive(self, campaign_id: str) -> Path:
        return self.root / f"{campaign_id}{ARCHIVE_SUFFIX}"

    def _put(self, campaign_id: str, path: str) -> str:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = _pack(path, campaign_id)
        try:
            shutil.move(str(tmp), self._archive(campaign_id))
        finally:
            shutil.rmtree(tmp.parent, ignore_errors=True)
        return str(self._archive(campaign_id))

    def _get(self, campaign_id: str, dest: str) -> str:
        archive = self._archive(campaign_id)
        if not archive.is_file():
            raise ResultsStoreError(f"{campaign_id} is not in {self.uri}")
        return _unpack(str(archive), dest, campaign_id)

    def _exists(self, campaign_id: str) -> bool:
        return self._archive(campaign_id).is_file()


class SSHStore(ResultsStore):
    """ssh://[user@]host/path - over the ssh login the client already uses.

    Every remote action is one shell command line built here, each value
    quoted with shlex.quote, so neither the store path nor the campaign id is
    read as shell syntax on the store host. The archive itself travels on
    ssh's stdin and stdout (no scp, whose remote path rules differ between
    OpenSSH versions). The destination follows `--`, and one that starts with
    '-' is refused, so it is never read as an ssh option."""

    @property
    def _target(self):
        parsed = urlparse(self.uri)
        if not parsed.hostname:
            raise ResultsStoreError(f"ssh store needs a host: {self.uri}")
        host = f"{parsed.username}@{parsed.hostname}" if parsed.username else parsed.hostname
        if host.startswith("-"):
            raise ResultsStoreError(f"ssh store host must not start with '-': {self.uri}")
        root = parsed.path.rstrip("/")
        if not root:
            raise ResultsStoreError(f"ssh store needs a directory: {self.uri}")
        return host, root

    def _ssh(self, host: str, remote: str, **kw):
        argv = ["ssh", "--", host, remote]
        kw.setdefault("stdout", subprocess.PIPE)
        kw.setdefault("stderr", subprocess.PIPE)
        try:
            return subprocess.run(argv, **kw)
        except OSError as exc:
            raise ResultsStoreError(f"ssh not available: {exc}") from None

    @staticmethod
    def _err(r) -> str:
        err = r.stderr
        return (err.decode(errors="replace") if isinstance(err, bytes) else (err or "")).strip()

    def _put(self, campaign_id: str, path: str) -> str:
        host, root = self._target
        tmp = _pack(path, campaign_id)
        final = f"{root}/{campaign_id}{ARCHIVE_SUFFIX}"
        partial = f"{final}.partial"
        remote = (f"mkdir -p -- {shlex.quote(root)} && cat > {shlex.quote(partial)} "
                  f"&& mv -f -- {shlex.quote(partial)} {shlex.quote(final)}")
        try:
            with open(tmp, "rb") as fh:
                r = self._ssh(host, remote, stdin=fh)
            if r.returncode != 0:
                raise ResultsStoreError(f"cannot store {campaign_id} on {host}: {self._err(r)}")
        finally:
            shutil.rmtree(tmp.parent, ignore_errors=True)
        return self.url(campaign_id)

    def _get(self, campaign_id: str, dest: str) -> str:
        host, root = self._target
        tmpdir = tempfile.mkdtemp(prefix="hfim-store-")
        local = os.path.join(tmpdir, f"{campaign_id}{ARCHIVE_SUFFIX}")
        remote = f"cat -- {shlex.quote(f'{root}/{campaign_id}{ARCHIVE_SUFFIX}')}"
        try:
            with open(local, "wb") as fh:
                r = self._ssh(host, remote, stdout=fh)
            if r.returncode != 0:
                raise ResultsStoreError(f"{campaign_id} is not in {self.uri}: {self._err(r)}")
            return _unpack(local, dest, campaign_id)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def _exists(self, campaign_id: str) -> bool:
        host, root = self._target
        probe = self._ssh(host, f"test -f {shlex.quote(f'{root}/{campaign_id}{ARCHIVE_SUFFIX}')}")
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
