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
import stat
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


_MAX_LINK_HOPS = 40


class _FetchPlan:
    """The run as it will be after a fetch: the archive's members over the
    entries the run already has, which a fetch keeps.

    The whole archive is checked here, from its metadata only, before
    anything is written, so a refused fetch changes nothing. A member is
    accepted only when:
      - its name is <campaign_id> or below it, with no absolute part, '..'
        or backslash, and it is a directory, a regular file or a link;
      - every directory above it is a real directory in the final tree:
        never a link (from the archive or already in the run), never a file
        of the run, so a write never goes through a link;
      - a symbolic link resolves inside the run against the final tree,
        following the links of the archive and the links the run keeps;
      - a hardlink names an earlier regular file of the archive;
      - what it replaces is a file or link of the run the fetching user may
        replace (not a directory, not a read-only file), in a directory the
        user may write.
    """

    def __init__(self, root: str, campaign_id: str):
        self.root = root
        self.top = os.path.join(root, campaign_id)
        self.cid = campaign_id
        self.members = []      # (rel, member) in archive order
        self.archive = {}      # rel -> member
        self._above = set()    # every directory above a member
        self._disk = {}

    # -- names -------------------------------------------------------------

    def _rel(self, name: str, what: str = "member") -> tuple:
        if os.path.isabs(name) or ".." in Path(name).parts or "\\" in name:
            raise ResultsStoreError(f"archive {what} escapes the destination: {name}")
        parts = [p for p in name.split("/") if p not in ("", ".")]
        if not parts or parts[0] != self.cid:
            raise ResultsStoreError(f"archive {what} escapes the destination: {name}")
        return tuple(parts[1:])

    def path(self, rel: tuple) -> str:
        return os.path.join(self.top, *rel)

    # -- the run as it is on disk -------------------------------------------

    def disk(self, rel: tuple):
        """('dir'|'file'|'link'|'other', link target or None) for the entry
        the run has at rel, or (None, None). Only reached through real
        directories: below a link or a file of the run there is nothing."""
        if rel in self._disk:
            return self._disk[rel]
        if rel and self.disk(rel[:-1])[0] != "dir":
            found = (None, None)
        else:
            try:
                st = os.lstat(self.path(rel))
            except FileNotFoundError:
                found = (None, None)
            else:
                if stat.S_ISLNK(st.st_mode):
                    found = ("link", os.readlink(self.path(rel)))
                elif stat.S_ISDIR(st.st_mode):
                    found = ("dir", None)
                elif stat.S_ISREG(st.st_mode):
                    found = ("file", None)
                else:
                    found = ("other", None)
        self._disk[rel] = found
        return found

    # -- the run after the fetch --------------------------------------------

    def final(self, rel: tuple):
        """The kind and link target at rel once the archive is extracted."""
        member = self.archive.get(rel)
        if member is not None:
            if member.isdir():
                return "dir", None
            if member.issym():
                return "link", member.linkname
            return "file", None
        if rel in self._above:
            return "dir", None  # made by the fetch for a member below it
        return self.disk(rel)

    def _kind_at(self, path: str):
        if path == self.top:
            return "dir", None
        if _inside(path, self.top):
            return self.final(tuple(os.path.relpath(path, self.top).split(os.sep)))
        try:
            if os.path.islink(path):
                return "link", os.readlink(path)
        except OSError:
            pass
        return "other", None  # outside the run the fetch changes nothing

    def resolve(self, start: str, link: str) -> str:
        """Where link, read in directory start, leads in the final tree: the
        os.path.realpath rule, with the archive's links in place."""
        pending = link.split("/")
        pos = start
        hops = 0
        while pending:
            part = pending.pop(0)
            if part in ("", "."):
                continue
            if part == "..":
                pos = os.path.dirname(pos)
                continue
            nxt = os.path.join(pos, part)
            kind, target = self._kind_at(nxt)
            if kind != "link":
                pos = nxt
                continue
            hops += 1
            if hops > _MAX_LINK_HOPS:
                raise ResultsStoreError(f"archive link does not resolve: {link}")
            if os.path.isabs(target):
                pos = os.sep
            pending = target.split("/") + pending
        return pos

    # -- the check ----------------------------------------------------------

    def add(self, member) -> None:
        name = member.name
        if not (member.isdir() or member.isreg() or member.issym() or member.islnk()):
            raise ResultsStoreError(f"archive member is not a file or directory: {name}")
        rel = self._rel(name)
        if not rel and not member.isdir():
            raise ResultsStoreError(f"archive member escapes the destination: {name}")
        if rel in self.archive:
            raise ResultsStoreError(f"archive holds {name} twice")
        for n in range(1, len(rel)):
            above = self.archive.get(rel[:n])
            if above is not None and not above.isdir():
                raise ResultsStoreError(
                    f"archive member escapes the destination through a link: {name}")
        if member.islnk():
            source = self._rel(member.linkname, "link")
            src = self.archive.get(source)
            while src is not None and src.islnk():
                src = self.archive.get(self._rel(src.linkname, "link"))
            if src is None or not src.isreg():
                raise ResultsStoreError(
                    f"archive hardlink names no earlier file of the archive: "
                    f"{name} -> {member.linkname}")
        elif member.issym():
            if not member.linkname or os.path.isabs(member.linkname):
                raise ResultsStoreError(
                    f"archive link escapes the destination: {name} -> {member.linkname}")
        self.archive[rel] = member
        self.members.append((rel, member))
        self._above.update(rel[:n] for n in range(len(rel)))

    def check(self) -> None:
        """Check the whole archive against the run as it will be."""
        if not self.members:
            raise ResultsStoreError(f"the archive holds no {self.cid} directory")
        if os.path.islink(self.top) or (os.path.lexists(self.top)
                                         and not os.path.isdir(self.top)):
            raise ResultsStoreError(f"the fetch destination is not a directory: {self.top}")
        wanted = {}
        for rel, member in self.members:
            for n in range(len(rel)):
                wanted.setdefault(rel[:n], None)  # a directory above a member
            wanted[rel] = member
        for rel in sorted(wanted, key=len):
            member = wanted[rel]
            here = self.path(rel)
            have, _target = self.disk(rel)
            if member is None or member.isdir():
                if have == "link":
                    raise ResultsStoreError(
                        f"the fetch would write through a link of the run: {here}")
                if have not in (None, "dir"):
                    raise ResultsStoreError(
                        f"the fetch would replace a file of the run with a directory: {here}")
                if have == "dir":
                    continue
            else:
                if have == "dir":
                    raise ResultsStoreError(
                        f"the fetch would replace a directory of the run with a file: {here}")
                if have == "other":
                    raise ResultsStoreError(
                        f"the fetch would replace something that is not a file: {here}")
                if have == "file" and not os.access(here, os.W_OK):
                    raise ResultsStoreError(
                        f"cannot write the fetch over a read-only file of the run: {here}")
            parent = os.path.dirname(here)
            parent_kind = self.disk(rel[:-1])[0] if rel else "dir"
            if parent_kind == "dir" and not os.access(parent, os.W_OK | os.X_OK):
                raise ResultsStoreError(f"cannot write the fetch into {parent}")
        for rel, member in self.members:
            if member.issym():
                start = os.path.dirname(self.path(rel))
                if not _inside(self.resolve(start, member.linkname), self.top):
                    raise ResultsStoreError(
                        f"archive link escapes the destination: "
                        f"{member.name} -> {member.linkname}")

    # -- the write ----------------------------------------------------------

    def _mkdirs(self, rel: tuple) -> None:
        for n in range(len(rel) + 1):
            p = self.path(rel[:n])
            if not os.path.lexists(p):
                os.mkdir(p)

    def write(self, tar) -> None:
        """Extract in archive order, in place. Directories get the default
        mode (an archived read-only directory never blocks its own files),
        files and every name of a hardlinked file _data_mode, applied after
        all contents are written; ownership is the fetching user's."""
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        files = []
        for rel, member in self.members:
            here = self.path(rel)
            if member.isdir():
                self._mkdirs(rel)
                continue
            self._mkdirs(rel[:-1])
            if os.path.lexists(here):
                os.unlink(here)
            if member.issym():
                os.symlink(member.linkname, here)
            elif member.islnk():
                os.link(self.path(self._rel(member.linkname, "link")), here)
            else:
                fd = os.open(here, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
                with os.fdopen(fd, "wb") as out, tar.extractfile(member) as data:
                    shutil.copyfileobj(data, out)
                files.append((here, member))
        for here, member in files:
            os.chmod(here, _data_mode(member.mode))
            os.utime(here, (member.mtime, member.mtime))


def _unpack(archive: str, dest: str, campaign_id: str) -> str:
    """Extract a store archive into dest/<campaign_id>, and nowhere else.

    The archive comes from a store other people may write to. Its complete
    member list is read and checked first (_FetchPlan) against the run as
    it will be, so a refused archive changes nothing; then the members are
    written in place, into dest/<campaign_id> only. The data of each file is
    read at the offset the checked metadata gives, so an archive changed in
    the store meanwhile cannot bring in a member that was not checked.
    Archive files replace the run's, the run's other entries stay.
    """
    out = Path(dest)
    try:
        out.mkdir(parents=True, exist_ok=True)
        root_real = os.path.realpath(out)
        with tarfile.open(archive, "r:gz") as tar:
            plan = _FetchPlan(root_real, campaign_id)
            for member in tar.getmembers():
                plan.add(member)
            plan.check()
            plan.write(tar)
    except (OSError, tarfile.TarError) as exc:
        raise ResultsStoreError(f"cannot extract {campaign_id}: {exc}") from None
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
