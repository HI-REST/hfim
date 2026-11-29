# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ContentHasher: the content hash of a file or a tree.

The cache uses stable file metadata to avoid rereading unchanged files,
such as a 4 GiB Boot Image. It never
decides a Staleness Verdict: verdicts compare the content hashes it
returns.

An ELF Build output has a second fingerprint, `elf-image-v1`, over what a
loader reads from it rather than over the whole file. Every
value names its method (`elf-image-v1:` or `sha256:`), so a difference
says which one changed.
"""
import hashlib
import json
import os
import struct
from pathlib import Path
from time import time_ns
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .records import ABSENT, canonical_json, sha256_bytes

_CHUNK = 1 << 20

# Never part of an Input: build outputs, VCS metadata, caches.
DEFAULT_EXCLUDES = frozenset({"build", "__pycache__", ".git", ".hfim"})

ELF_IMAGE = "elf-image-v1"


def hash_bytes(data: bytes) -> str:
    return sha256_bytes(data)


def hex_bytes(data: bytes) -> str:
    """The bare hex digest, for the Provenance format that predates the
    `sha256:` prefix. Same hash function as every Record."""
    return sha256_bytes(data).split(":", 1)[1]


def hex_file(path) -> str:
    digest = ContentHasher().hash_file(Path(path))
    if digest == ABSENT:
        raise FileNotFoundError(path)
    return digest.split(":", 1)[1]


def hex_tree(directory, extensions: Tuple[str, ...] = (".py",)) -> str:
    """One digest over the files under a directory with the given
    extensions, by relative path and content (Provenance of the core)."""
    root = Path(directory)
    parts = []
    for rel, (path, digest) in sorted(ContentHasher().hash_tree(root, root).items()):
        if rel.endswith(tuple(extensions)):
            parts.append(f"{rel}\0{digest}\0")
    return hex_bytes("".join(parts).encode("utf-8"))


def elf_image_fingerprint(path) -> str:
    """The elf-image-v1 value of an ELF, or the whole-file sha256 of a file
    that is not one, each with its method as prefix (Provenance)."""
    value = ContentHasher().hash_elf_image(Path(path))
    if value == ABSENT:
        raise FileNotFoundError(path)
    return value


# Two writes in one filesystem clock tick can have identical metadata.
# Allow for timestamps with up to two-second resolution before caching.
_STAT_SETTLE_NS = 2_000_000_000


def _stable_stat_key(path: Path) -> Optional[Tuple[Any, ...]]:
    observed = time_ns()
    st = path.stat()
    if observed - max(st.st_mtime_ns, st.st_ctime_ns) <= _STAT_SETTLE_NS:
        return None
    return (str(path.resolve()), st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


class _NotAnImage(Exception):
    """The file does not parse as an ELF whose loaded image can be read."""


def _elf_image(path: Path) -> str:
    """elf-image-v1:<hex> over a canonical serialization of what decides
    the program a simulator loads, and nothing that records how or where
    it was built:

    - the header: class, data, machine, flags, type, entry;
    - every PT_LOAD, sorted by (paddr, vaddr): its addresses, memory size,
      flags and file bytes, so a note it loads (a build id) is part of it;
    - the allocated sections, sorted by (addr, name): name, type, flags,
      address, size;
    - .symtab without file and section symbols, sorted by (name, value):
      name, value, size, type, binding, visibility and the name of the
      defining section.

    Debug sections, .comment, notes that are not loaded, file offsets and
    section order do not enter it, so a temporary object name, a build
    directory or a build time recorded there changes nothing. Raises
    _NotAnImage when the file does not parse as an ELF.
    """
    from elftools.common.exceptions import ELFError
    from elftools.construct import ConstructError
    from elftools.elf.constants import SH_FLAGS
    from elftools.elf.elffile import ELFFile

    h = hashlib.sha256()

    def put(obj: Any) -> None:
        # One canonical JSON line per entry. JSON escapes newlines, and the
        # segment bytes after a line are exactly its filesz long, so no two
        # serializations run together.
        h.update(canonical_json(obj) + b"\n")

    with open(path, "rb") as fh:
        try:
            elf = ELFFile(fh)
            hdr = elf.header
            header = {"class": elf.elfclass, "data": hdr["e_ident"]["EI_DATA"],
                      "machine": hdr["e_machine"], "flags": hdr["e_flags"],
                      "type": hdr["e_type"], "entry": hdr["e_entry"]}
            loads = [({"vaddr": s["p_vaddr"], "paddr": s["p_paddr"], "memsz": s["p_memsz"],
                       "flags": s["p_flags"], "filesz": s["p_filesz"]}, s["p_offset"])
                     for s in elf.iter_segments() if s["p_type"] == "PT_LOAD"]
            sections = list(elf.iter_sections())
            names = [s.name for s in sections]
            allocated = [{"name": s.name, "type": s["sh_type"], "flags": s["sh_flags"],
                          "addr": s["sh_addr"], "size": s["sh_size"]}
                         for s in sections if s["sh_flags"] & SH_FLAGS.SHF_ALLOC]
            symbols: List[Dict[str, Any]] = []
            for s in sections:
                if s["sh_type"] != "SHT_SYMTAB":
                    continue
                for sym in s.iter_symbols():
                    kind = sym["st_info"]["type"]
                    if kind in ("STT_FILE", "STT_SECTION"):
                        continue
                    ndx = sym["st_shndx"]
                    defined_in = (names[ndx] if isinstance(ndx, int) and 0 <= ndx < len(names)
                                  else str(ndx))
                    symbols.append({"name": sym.name, "value": sym["st_value"],
                                    "size": sym["st_size"], "type": kind,
                                    "binding": sym["st_info"]["bind"],
                                    "visibility": sym["st_other"]["visibility"],
                                    "section": defined_in})
        except (ELFError, ConstructError, struct.error, ValueError, KeyError, IndexError,
                TypeError, EOFError) as e:
            raise _NotAnImage(f"{type(e).__name__}: {e}") from None

        put({"method": ELF_IMAGE, "header": header})
        for seg, offset in sorted(loads, key=lambda s: (s[0]["paddr"], s[0]["vaddr"],
                                                        canonical_json(s[0]))):
            put({"segment": seg})
            fh.seek(offset)
            left = seg["filesz"]
            while left:
                chunk = fh.read(min(left, _CHUNK))
                if not chunk:
                    raise _NotAnImage("a loaded segment runs past the end of the file")
                h.update(chunk)
                left -= len(chunk)
        put({"sections": sorted(allocated, key=lambda s: (s["addr"], s["name"],
                                                          canonical_json(s)))})
        put({"symbols": sorted(symbols, key=lambda s: (s["name"], s["value"],
                                                       canonical_json(s)))})
    return f"{ELF_IMAGE}:{h.hexdigest()}"


class ContentHasher:
    def __init__(self, cache_file: Optional[Path] = None):
        self._cache: Dict[Tuple[Any, ...], str] = {}
        self._cache_file = cache_file
        self.hits = 0
        self.misses = 0
        if cache_file and cache_file.is_file():
            try:
                for row in json.loads(cache_file.read_text()):
                    self._cache[tuple(row[0])] = row[1]
            except (ValueError, TypeError, IndexError):
                self._cache = {}

    def hash_file(self, path: Path) -> str:
        """sha256:<hex> of the content, or `absent` when there is no file."""
        path = Path(path)
        if not path.is_file():
            return ABSENT
        key = _stable_stat_key(path)
        cached = self._cache.get(key) if key is not None else None
        if cached is not None:
            self.hits += 1
            return cached
        self.misses += 1
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                h.update(chunk)
        digest = "sha256:" + h.hexdigest()
        if key is not None:
            self._cache[key] = digest
        return digest

    def hash_elf_image(self, path: Path) -> str:
        """elf-image-v1:<hex> of an ELF's loaded image (_elf_image), the
        whole-file sha256:<hex> of a file that does not parse as ELF, or
        `absent` when there is no file. Cached like hash_file, under its
        own key: the two methods give two values for one file."""
        path = Path(path)
        if not path.is_file():
            return ABSENT
        stat_key = _stable_stat_key(path)
        key = (ELF_IMAGE,) + stat_key if stat_key is not None else None
        cached = self._cache.get(key) if key is not None else None
        if cached is not None:
            self.hits += 1
            return cached
        self.misses += 1
        try:
            digest = _elf_image(path)
        except _NotAnImage:
            digest = self.hash_file(path)
        if key is not None:
            self._cache[key] = digest
        return digest

    def hash_tree(self, root: Path, base: Path,
                  excludes: Iterable[str] = DEFAULT_EXCLUDES,
                  skip_files: Iterable[Path] = ()) -> Dict[str, Tuple[Path, str]]:
        """Every file under `root` (or `root` itself), keyed by its path
        relative to `base` in POSIX form, so the key is the same under any
        repository root."""
        root, base = Path(root), Path(base)
        skip = set(excludes)
        if root.is_file():
            files = [root]
        elif root.is_dir():
            files = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = sorted(d for d in dirnames if d not in skip)
                files.extend(Path(dirpath) / f for f in sorted(filenames))
        else:
            return {}
        skipped = {Path(p).resolve() for p in skip_files}
        return {f.relative_to(base).as_posix(): (f, self.hash_file(f)) for f in files
                if f.resolve() not in skipped}

    def save(self) -> None:
        if not self._cache_file:
            return
        self._cache_file.parent.mkdir(parents=True, exist_ok=True)
        # One temporary file per process: the Injection Jobs of one Run Tree
        # (and parallel workers of one repository) save the cache at the same
        # time, and a shared temporary name let one rename the other's away.
        tmp = self._cache_file.with_name(f".{self._cache_file.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps([[list(k), v] for k, v in self._cache.items()]))
            os.replace(tmp, self._cache_file)
        except OSError:
            # The cache only saves reading unchanged files again; a lost
            # write costs time, never a verdict.
            tmp.unlink(missing_ok=True)
