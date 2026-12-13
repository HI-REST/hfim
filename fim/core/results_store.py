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

import errno
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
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

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
# A directory opened to read its entries (needs read permission).
_LIST_FLAGS = os.O_RDONLY | _O_DIRECTORY
# A directory opened only to reach what is in it, through the *at system
# calls: search permission is enough where the platform has such an open
# (O_PATH on Linux, O_SEARCH on macOS and the BSDs); elsewhere it reads.
if hasattr(os, "O_PATH"):
    _SEARCH_FLAGS = os.O_PATH | _O_DIRECTORY
elif hasattr(os, "O_SEARCH"):
    _SEARCH_FLAGS = os.O_SEARCH | _O_DIRECTORY
else:
    _SEARCH_FLAGS = _LIST_FLAGS
# The errors after which a search-only open is made again as a read open.
_SEARCH_RETRY = {errno.EINVAL, errno.EISDIR, errno.EOPNOTSUPP,
                 getattr(errno, "ENOTSUP", errno.EOPNOTSUPP), errno.EACCES}
# Every temporary name of a fetch has this one length, whatever the name it
# replaces, so it never exceeds the longest name the file system takes.
_TMP_PREFIX = ".hfim-fetch-"


def _open_dir(name, follow: bool = False, **at) -> int:
    """A search descriptor of the directory name (relative to at's dir_fd,
    where given). A link is never followed unless follow; a kernel that
    refuses the search-only open is asked for a read one instead."""
    nofollow = 0 if follow else _NOFOLLOW
    try:
        return os.open(name, _SEARCH_FLAGS | nofollow, **at)
    except OSError as exc:
        # EACCES: O_SEARCH needs search permission, which a directory with
        # read permission only (0444) lacks; the read open main makes works.
        if _SEARCH_FLAGS == _LIST_FLAGS or exc.errno not in _SEARCH_RETRY:
            raise
    return os.open(name, _LIST_FLAGS | nofollow, **at)


def _listdir(name, **at) -> list:
    """The entry names of the directory name (relative to at's dir_fd)."""
    fd = os.open(name, _LIST_FLAGS | _NOFOLLOW, **at)
    try:
        return os.listdir(fd)
    finally:
        os.close(fd)


class _Dest:
    """The fetch destination, opened once. Every system call of a fetch is
    made relative to this descriptor, or to a descriptor reached from it,
    so the length of the destination's path never counts: a path near
    PATH_MAX, inside the working directory or anywhere else, works as a
    short one does. The open follows a link at the destination itself, as
    the destination path does; it needs only search permission on the
    destination where the platform allows (see _SEARCH_FLAGS).

    When the destination cannot be opened at all, calls name entries by
    path below the destination as the user gave it, as main does."""

    def __init__(self, path: str):
        self.path = os.fspath(path)
        try:
            self.fd: Optional[int] = _open_dir(self.path, follow=True)
        except OSError:
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def at(self, name: str):
        """(name, keyword arguments) for a system call on the entry name of
        the destination."""
        if self.fd is None:
            return os.path.join(self.path, name), {}
        return name, {"dir_fd": self.fd}


def _name_too_long(dest: _Dest, parents: tuple, name: str) -> bool:
    """Whether the file system that will hold name refuses it as too long.

    The file system answers, not a count: PC_NAME_MAX is in bytes on Linux
    but APFS and HFS+ count characters, so a byte count would refuse names
    they store. The answer comes from the deepest existing directory of
    parents below the destination, opened step by step, because a
    directory of the run can be another mount with its own limit. Each
    lookup is relative to its directory, so the length of the destination
    path never counts. Nothing is written."""
    fd = None
    try:
        for part in parents:
            target, at = dest.at(part) if fd is None else (part, {"dir_fd": fd})
            try:
                nfd = _open_dir(target, **at)
            except OSError as exc:
                if exc.errno == errno.ENAMETOOLONG:
                    return True
                break  # not there yet: it is made in the deepest existing one
            if fd is not None:
                os.close(fd)
            fd = nfd
        target, at = dest.at(name) if fd is None else (name, {"dir_fd": fd})
        try:
            os.lstat(target, **at)
        except OSError as exc:
            return exc.errno == errno.ENAMETOOLONG
        return False
    finally:
        if fd is not None:
            os.close(fd)


def _fd_name(fd: int) -> Optional[str]:
    """The stored name of the entry open as fd, from fgetattrlist
    (ATTR_CMN_NAME, macOS), whatever the length of its path; None where
    the call is not there or fails."""
    if sys.platform != "darwin":
        return None
    import ctypes
    import ctypes.util

    class _AttrList(ctypes.Structure):
        _fields_ = [("bitmapcount", ctypes.c_ushort),
                    ("reserved", ctypes.c_ushort),
                    ("commonattr", ctypes.c_uint32),
                    ("volattr", ctypes.c_uint32),
                    ("dirattr", ctypes.c_uint32),
                    ("fileattr", ctypes.c_uint32),
                    ("forkattr", ctypes.c_uint32)]

    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        fgetattrlist = libc.fgetattrlist
    except (OSError, AttributeError):
        return None
    fgetattrlist.argtypes = [ctypes.c_int, ctypes.POINTER(_AttrList),
                             ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32]
    fgetattrlist.restype = ctypes.c_int
    attrs = _AttrList(bitmapcount=5, commonattr=0x00000001)  # ATTR_CMN_NAME
    buf = ctypes.create_string_buffer(4 + 8 + 1024 + 1)
    if fgetattrlist(fd, ctypes.byref(attrs), buf, len(buf), 0) != 0:
        return None
    # u_int32 length, then attrreference_t {int32 offset, u_int32 length};
    # the offset counts from the attrreference_t itself.
    offset = int.from_bytes(buf.raw[4:8], sys.byteorder, signed=True)
    length = int.from_bytes(buf.raw[8:12], sys.byteorder)
    start = 4 + offset
    if offset <= 0 or length == 0 or start + length > len(buf):
        return None
    return os.fsdecode(buf.raw[start:start + length].split(b"\0", 1)[0])


def _stored_spelling(dest: _Dest, name: str, st) -> Optional[str]:
    """How the directory name (lstat st) is spelled in the destination,
    read without listing it: a fetch needs only search permission on the
    directory that holds the run.

    A campaign id is ASCII, so the only other spelling one file system may
    take as the same entry is another letter case. When the swapped case is
    not the same entry, the file system tells the two apart and name is the
    entry itself. Where it is, the kernel is asked for the stored name of
    the directory's descriptor (F_GETPATH, macOS); without that, the
    destination is listed if it can be; else None: the spelling cannot be
    told."""
    other = name.swapcase()
    if other == name:
        return name
    target, at = dest.at(other)
    try:
        if not os.path.samestat(os.lstat(target, **at), st):
            return name
    except OSError:
        return name
    try:
        import fcntl
        getpath = getattr(fcntl, "F_GETPATH", None)
    except ImportError:
        getpath = None
    if getpath is not None:
        target, at = dest.at(name)
        fd = _open_dir(target, **at)
        try:
            if os.path.samestat(os.fstat(fd), st):
                try:
                    found = fcntl.fcntl(fd, getpath, bytes(1024)).split(b"\0", 1)[0]
                    return os.path.basename(os.fsdecode(found))
                except OSError:
                    # F_GETPATH returns the whole path, which does not fit
                    # when it reaches PATH_MAX; ask for the name alone.
                    found = _fd_name(fd)
                    if found is not None:
                        return found
        except OSError:
            pass  # no stored name from the kernel: list instead
        finally:
            os.close(fd)
    try:
        target, at = dest.at(os.curdir)
        listed = _listdir(target, **at)
    except OSError:
        return None
    if name in listed:
        return name
    return next((e for e in sorted(listed) if e.lower() == name.lower()), None)



def _fold(name: str) -> str:
    """A name as the widest file system HFIM runs on compares it: letter case
    ignored (macOS APFS and HFS+ by default, a Windows or macOS folder shared
    into a Linux container) and Unicode composed and decomposed forms equal
    (APFS). Two names with one fold are one entry there."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def _show(rel: tuple) -> str:
    return "/".join(rel) or "."


class _FetchPlan:
    """The run as it will be after a fetch: the archive's members over the
    entries the run already has, which a fetch keeps.

    The whole archive is checked here, from its metadata only, before
    anything is written, so a refused fetch changes nothing. A member is
    accepted only when:
      - its name is <campaign_id> or below it, with no absolute part, '..'
        or backslash, and it is a directory, a regular file or a link;
      - no two names of the archive, and no name of the archive and an entry
        the run has, are one entry on a file system that ignores letter case
        or Unicode form (_fold) while differing letter for letter: the plan
        compares names exactly, so such a pair is refused rather than
        modelled two ways (HFIM never writes one);
      - every directory above it is a real directory in the final tree:
        never a link (from the archive or already in the run), never a file
        of the run or of the archive, so a write never goes through a link;
      - a symbolic link resolves inside the run against the final tree,
        following the links of the archive and the links the run keeps;
      - a hardlink names an earlier regular file of the archive;
      - what it replaces is a file or link of the run the fetching user may
        replace (not a directory, not a read-only file), in a directory the
        user may write.

    The check and the write make every system call relative to the
    destination's descriptor (dest) or to a directory descriptor reached
    from it one component at a time, never through a link (_Dirs); the
    check verifies each directory it reads in is the one it looked at, and
    the write refuses a directory that is not the one checked here.
    """

    def __init__(self, root: str, campaign_id: str, dest: _Dest):
        # root/top are the real absolute paths the checks reason about (link
        # containment) and the messages name; no system call uses them.
        self.root = root
        self.top = os.path.join(root, campaign_id)
        self.dest = dest
        self.cid = campaign_id
        self.members = []      # (rel, member) in archive order
        self.archive = {}      # rel -> member
        self._above = set()    # every directory above a member
        self._spelled = {}     # folded rel -> rel, for every name and prefix
        self._disk = {}
        self._disk_dirs = {}   # rel -> (st_dev, st_ino) of a directory the run has
        self._listed = {}      # rel of a directory of the run -> fold -> names
        self._top_checked = False
        self._dirs = _Dirs(self, make=False)  # the directories the check reads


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

    def _at(self, rel: tuple):
        """(name, keyword arguments) for a system call on the entry rel of
        the run, whose parent the run has as a directory: relative to the
        descriptor of that directory."""
        if not rel:
            return self.dest.at(self.cid)
        return rel[-1], {"dir_fd": self._dirs.open(rel[:-1])}

    def _spelling(self, rel: tuple) -> None:
        """Refuse rel when the archive, or the directory of the run that
        holds it, has the same entry under another spelling. Nothing above
        the run is listed: the run directory itself is checked by
        _top_spelling, and other campaigns next to it are not the fetch's
        concern."""
        if not rel:
            self._top_spelling()
            return
        seen = self._spelled.get(tuple(_fold(p) for p in rel))
        if seen is not None and seen != rel:
            raise ResultsStoreError(
                f"archive names {self.cid}/{_show(seen)} and {self.cid}/{_show(rel)}, "
                "one entry where letter case or Unicode form is ignored")
        parent, name = rel[:-1], rel[-1]
        if self.disk(parent)[0] != "dir":
            return
        where = self.path(parent)
        if parent not in self._listed:
            listed = {}
            for entry in _listdir(os.curdir, dir_fd=self._dirs.open(parent)):
                listed.setdefault(_fold(entry), set()).add(entry)
            self._listed[parent] = listed
        spellings = self._listed[parent].get(_fold(name), set())
        if spellings and name not in spellings:
            raise ResultsStoreError(
                f"the archive names {os.path.join(where, name)} where the run has "
                f"{os.path.join(where, sorted(spellings)[0])}, one entry where letter "
                "case or Unicode form is ignored")

    def _top_spelling(self) -> None:
        """Refuse a run directory the destination has under another
        spelling of the campaign id (Run1 for run1 where letter case is
        ignored): that is another campaign's directory."""
        if self._top_checked:
            return
        self._top_checked = True
        name, at = self.dest.at(self.cid)
        try:
            st = os.lstat(name, **at)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(st.st_mode):
            return  # check() refuses it
        stored = _stored_spelling(self.dest, self.cid, st)
        if stored is None:
            raise ResultsStoreError(
                f"cannot tell whether {self.top} is spelled {self.cid}: the destination "
                "ignores letter case and cannot be listed")
        if stored != self.cid:
            raise ResultsStoreError(
                f"the archive names {self.top} where the destination has "
                f"{os.path.join(self.root, stored)}, one entry where letter case or "
                "Unicode form is ignored")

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
            name, at = self._at(rel)
            try:
                st = os.lstat(name, **at)
            except FileNotFoundError:
                found = (None, None)
            else:
                if stat.S_ISLNK(st.st_mode):
                    found = ("link", os.readlink(name, **at))
                elif stat.S_ISDIR(st.st_mode):
                    found = ("dir", None)
                    self._disk_dirs[rel] = (st.st_dev, st.st_ino)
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
            rel = tuple(os.path.relpath(path, self.top).split(os.sep))
            self._spelling(rel)
            return self.final(rel)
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
        if rel in self._above and not member.isdir():
            raise ResultsStoreError(
                f"archive holds {name} both as a file and as the directory of "
                "earlier members")
        folded = ()
        for n in range(1, len(rel) + 1):
            folded += (_fold(rel[n - 1]),)
            seen = self._spelled.setdefault(folded, rel[:n])
            if seen != rel[:n]:
                raise ResultsStoreError(
                    f"archive names {self.cid}/{_show(seen)} and {self.cid}/"
                    f"{_show(rel[:n])}, one entry where letter case or Unicode "
                    "form is ignored")
        for n in range(1, len(rel)):
            above = self.archive.get(rel[:n])
            if above is not None and not above.isdir():
                raise ResultsStoreError(
                    f"archive member escapes the destination through a link: {name}")
        if member.islnk():
            if self._source(member) is None:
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

    def _source(self, member):
        """(rel, member) of the regular file of the archive a hardlink names,
        or None."""
        rel = self._rel(member.linkname, "link")
        src = self.archive.get(rel)
        while src is not None and src.islnk():
            rel = self._rel(src.linkname, "link")
            src = self.archive.get(rel)
        if src is None or not src.isreg():
            return None
        return rel, src

    def check(self) -> None:
        """Check the whole archive against the run as it will be."""
        try:
            self._check()
        finally:
            self._dirs.close()

    def _check(self) -> None:
        if not self.members:
            raise ResultsStoreError(f"the archive holds no {self.cid} directory")
        if self.disk(())[0] not in (None, "dir"):
            raise ResultsStoreError(f"the fetch destination is not a directory: {self.top}")
        wanted = {}
        for rel, member in self.members:
            for n in range(len(rel)):
                wanted.setdefault(rel[:n], None)  # a directory above a member
            wanted[rel] = member
        for rel in wanted:
            if rel and _name_too_long(self.dest, (self.cid,) + tuple(rel[:-1]), rel[-1]):
                raise ResultsStoreError(
                    f"archive member name is longer than the file system of "
                    f"{self.cid}/{_show(rel[:-1]) if rel[:-1] else ''} takes: "
                    f"{self.cid}/{_show(rel)}")
        for rel in sorted(wanted, key=len):
            member = wanted[rel]
            here = self.path(rel)
            self._spelling(rel)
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
                if have == "file":
                    name, at = self._at(rel)
                    if not os.access(name, os.W_OK, **at):
                        raise ResultsStoreError(
                            f"cannot write the fetch over a read-only file of the run: {here}")
            parent = os.path.dirname(here)
            parent_kind = self.disk(rel[:-1])[0] if rel else "dir"
            if parent_kind == "dir":
                if rel:
                    name, at = os.curdir, {"dir_fd": self._dirs.open(rel[:-1])}
                else:
                    name, at = self.dest.at(os.curdir)
                if not os.access(name, os.W_OK | os.X_OK, **at):
                    raise ResultsStoreError(f"cannot write the fetch into {parent}")
        for rel, member in self.members:
            if member.issym():
                start = os.path.dirname(self.path(rel))
                if not _inside(self.resolve(start, member.linkname), self.top):
                    raise ResultsStoreError(
                        f"archive link escapes the destination: "
                        f"{member.name} -> {member.linkname}")

    # -- the write ----------------------------------------------------------

    def write(self, tar) -> None:
        """Extract in archive order, in place. Directories get the default
        mode (an archived read-only directory never blocks its own files),
        files and every name of a hardlinked file _data_mode, applied after
        all contents are written; ownership is the fetching user's.

        Each entry is written into a directory reached by _Dirs, never
        through a link, and is first made under a temporary name in that
        directory, then renamed over the entry it replaces: an entry of the
        run is only replaced once its replacement exists. A hardlink that
        cannot be made (another file system, one without hardlinks) becomes
        a copy of the file it names, read from the archive."""
        files = []
        with _Dirs(self, make=True) as dirs:
            for rel, member in self.members:
                if member.isdir():
                    dirs.open(rel)
                    continue
                fd = dirs.open(rel[:-1])
                if member.issym():
                    _replace(fd, rel[-1], lambda tmp: os.symlink(
                        member.linkname, tmp, dir_fd=fd))
                elif member.islnk():
                    src_rel, src = self._source(member)
                    src_fd = os.dup(dirs.open(src_rel[:-1]))
                    try:
                        fd = dirs.open(rel[:-1])
                        if _replace(fd, rel[-1], lambda tmp: _hardlink(
                                src_fd, src_rel[-1], fd, tmp, tar, src)) == "copy":
                            files.append((rel, src))
                    finally:
                        os.close(src_fd)
                else:
                    _replace(fd, rel[-1], lambda tmp: _copy(tar, member, fd, tmp))
                    files.append((rel, member))
            for rel, member in files:
                fd = os.open(rel[-1], os.O_RDONLY | _NOFOLLOW, dir_fd=dirs.open(rel[:-1]))
                try:
                    os.fchmod(fd, _data_mode(member.mode))
                    os.utime(fd, (member.mtime, member.mtime))
                finally:
                    os.close(fd)


class _Dirs:
    """The directories of a fetch, opened from the destination's descriptor
    one component at a time with O_NOFOLLOW, so the kernel never follows a
    link on the way whatever names it takes as equal, and no path longer
    than one name is ever looked up. Each directory must be the one the
    plan saw (same device and inode, where the run had it) and no two
    names may reach one directory. Only the current chain is held open.
    Each is opened for search only where the platform allows, so the
    destination and the run's directories need search permission, never
    read, to be reached.

    The write (make) makes a missing directory; the check only opens the
    directories the run has, each after it has looked at it."""

    def __init__(self, plan: _FetchPlan, make: bool):
        self.plan = plan
        self.make = make
        self.chain = []   # [(part, fd)] from <campaign_id> down
        self.seen = {}    # (st_dev, st_ino) -> rel

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        for _part, fd in self.chain:
            os.close(fd)
        self.chain = []
        self.seen = {}

    def open(self, rel: tuple) -> int:
        """An fd of the directory <campaign_id>/rel, made where missing."""
        parts = (self.plan.cid,) + rel
        keep = 0
        while keep < len(self.chain) and keep < len(parts) \
                and self.chain[keep][0] == parts[keep]:
            keep += 1
        for _part, fd in self.chain[keep:]:
            os.close(fd)
        del self.chain[keep:]
        for n in range(keep, len(parts)):
            parent = self.chain[-1][1] if self.chain else None
            self.chain.append((parts[n], self._one(parent, parts[n], rel[:n])))
        return self.chain[-1][1]

    def _one(self, parent: Optional[int], part: str, rel: tuple) -> int:
        """Open (for the write, make where missing) part in the directory
        parent, or, for the run directory (parent None), in the
        destination."""
        where = self.plan.path(rel)
        if parent is None:
            name, at = self.plan.dest.at(part)
        else:
            name, at = part, {"dir_fd": parent}
        checked = self.plan._disk_dirs.get(rel)
        try:
            fd = _open_dir(name, **at)
        except FileNotFoundError:
            if not self.make or checked is not None:
                raise ResultsStoreError(
                    f"the fetch found another directory at {where} than the one it checked"
                ) from None
            os.mkdir(name, 0o777, **at)
            fd = _open_dir(name, **at)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                raise ResultsStoreError(
                    f"the fetch would write through something that is not a "
                    f"directory of the run: {where}") from None
            raise
        st = os.fstat(fd)
        ident = (st.st_dev, st.st_ino)
        other = self.seen.setdefault(ident, rel)
        if (checked is not None and checked != ident) or other != rel \
                or (checked is None and not self.make) or not stat.S_ISDIR(st.st_mode):
            os.close(fd)
            raise ResultsStoreError(
                f"the fetch found another directory at {where} than the one it checked")
        return fd


def _replace(fd: int, name: str, make):
    """Make the new entry under a fresh temporary name in the directory fd
    (make(tmp)), then rename it over name. Returns what make returns. The
    temporary name has a fixed length and does not hold name, so any name
    the file system takes has a temporary name it takes too."""
    for _attempt in range(100):
        tmp = f"{_TMP_PREFIX}{secrets.token_hex(8)}"
        try:
            made = make(tmp)
        except FileExistsError:
            continue
        except BaseException:
            _discard(fd, tmp)
            raise
        break
    else:
        raise ResultsStoreError(f"cannot find a free temporary name for {name}")
    try:
        os.rename(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
    except BaseException:
        _discard(fd, tmp)
        raise
    return made


def _discard(fd: int, tmp: str) -> None:
    try:
        os.unlink(tmp, dir_fd=fd)
    except OSError:
        pass


def _copy(tar, member, fd: int, tmp: str) -> str:
    """Write the data of a regular file member into a new file tmp."""
    out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(out, "wb") as dst, tar.extractfile(member) as data:
        shutil.copyfileobj(data, dst)
    return "copy"


def _hardlink(src_fd: int, src_name: str, fd: int, tmp: str, tar, src) -> str:
    """A second name tmp for the file src_name, or, where the file system
    refuses the link, a copy of that file's archive member."""
    try:
        os.link(src_name, tmp, src_dir_fd=src_fd, dst_dir_fd=fd, follow_symlinks=False)
        return "link"
    except FileExistsError:
        raise
    except (OSError, NotImplementedError):
        return _copy(tar, src, fd, tmp)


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
        with _Dest(out) as where, tarfile.open(archive, "r:gz") as tar:
            plan = _FetchPlan(root_real, campaign_id, where)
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
