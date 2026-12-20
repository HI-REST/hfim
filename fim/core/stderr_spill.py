# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Bounded, lossless stderr capture for native full-system gem5."""

import argparse
import collections
import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import threading
import time

LOG = "gem5_stderr.log"
FULL = "gem5_stderr.full.zst"
INDEX = "gem5_stderr.spill.json"
LOG_PART, FULL_PART, INDEX_PART = LOG + ".part", FULL + ".part", INDEX + ".tmp"
PENDING = (INDEX_PART, LOG_PART, FULL_PART)
BLOCK = 1 << 20
DEFAULT_LIMIT = 4 << 20
DEFAULT_BUDGET = 64 << 20
MAX_VIEW = 8 << 20
MAX_INDEX = 1 << 20
MAX_RECORDS = 200
KEEP_WARNINGS = 20

# Preserve every line except runs of this exact, complete warning. An
# omission marker keeps lines separated for the controller's ending parser.
WARNING = (
    rb"src/dev/isa_fake\.cc:\d+: warn: Device system\.(?:cpu_axi|membus)"
    rb"\.badaddr_responder accessed by "
    rb"(?:read to address (?:0|0x[0-9a-f]+) size=\d+"
    rb"|write to address (?:0|0x[0-9a-f]+) size=\d+ data=(?:0|0x[0-9a-f]+))\n"
)
RUNS = re.compile(rb"^(?:" + WARNING + rb")+", re.M)
NOTABLE = re.compile(
    rb"panic|fatal|Assertion|abort|no instruction committed|Segmentation|[Ee]rror"
    rb"|FIM_EXIT_CAUSE:|FIM_SIMULATOR_STOP_V1|Exiting @ tick"
)


class CaptureError(OSError):
    """The log cannot be used as evidence for this attempt."""

    returncode = None
    timed_out = False
    elapsed = 0.0


class LockUnsupported(OSError):
    """The filesystem has no locks for a directory."""


# What flock answers where the operation does not exist. Anything else (no
# descriptor left, no permission, an interrupted call) says nothing about
# who owns the directory.
NO_DIRECTORY_LOCKS = frozenset({errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP})

_owned = threading.local()


@contextlib.contextmanager
def directory_lock(directory):
    """Own an attempt's output directory until the block ends.

    The directory already exists and is locked without allocating another
    file. A second owner, in this process or another, is refused with
    CaptureError. The owning thread may enter again: the controller owns
    the directory for the whole attempt, and the capture inside it needs
    the same ownership. LockUnsupported: the filesystem has no such lock.
    Any other OSError leaves the ownership unknown."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        info = os.fstat(fd)
        key = (info.st_dev, info.st_ino)
        held = _owned.__dict__.setdefault("directories", set())
        if key in held:
            yield fd
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise CaptureError("another attempt owns the output directory") from exc
        except OSError as exc:
            if exc.errno in NO_DIRECTORY_LOCKS:
                raise LockUnsupported(exc.errno, exc.strerror, str(directory)) from exc
            raise
        held.add(key)
        try:
            yield fd
        finally:
            held.discard(key)
    finally:
        os.close(fd)



def has_capture(directory):
    directory = Path(directory)
    return any((directory / name).exists() for name in (INDEX, *PENDING, FULL))


@contextlib.contextmanager
def legacy_capture(directory):
    """Remove obsolete spill artifacts before opening the regular stderr log."""
    directory = Path(directory)
    with directory_lock(directory):
        for name in (INDEX, *PENDING, FULL):
            (directory / name).unlink(missing_ok=True)
        yield


def _prepare(directory):
    # Invalidate the previous commit before touching its data. Pending is
    # created before any new log bytes and is renamed to publish success.
    (directory / INDEX).unlink(missing_ok=True)
    (directory / INDEX_PART).touch()
    for name in (LOG, FULL, LOG_PART, FULL_PART):
        (directory / name).unlink(missing_ok=True)
    with (directory / INDEX_PART).open("wb"):
        pass


def _invalidate(directory):
    # Retain data and even a prewritten index if the helper died just after
    # publication. A failed attempt can never be restored as a complete one.
    final = directory / INDEX
    if final.exists():
        final.replace(directory / INDEX_PART)


class _Budget:
    """Charge allocation blocks for all three files, including staging."""

    def __init__(self, directory, limit, min_free):
        self.directory, self.limit, self.min_free = directory, limit, min_free
        stat = os.statvfs(directory)
        self.block_size = stat.f_frsize or stat.f_bsize
        self.sizes = {}

    def allocated(self, size):
        block = self.block_size
        return (size + block - 1) // block * block

    def set_size(self, name, size):
        growth = self.allocated(size) - self.allocated(self.sizes.get(name, 0))
        total = growth + sum(self.allocated(value) for value in self.sizes.values())
        if total > self.limit:
            raise CaptureError(f"stderr capture disk budget exceeded ({self.limit} bytes)")
        self.sizes[name] = size
        return growth

    def check_free(self, growth=0):
        info = os.statvfs(self.directory)
        available = info.f_bavail * self.block_size
        if available - growth < self.min_free:
            raise CaptureError(f"stderr capture filesystem reserve would fall below {self.min_free} bytes")

    @contextlib.contextmanager
    def reserve(self, file, length, growth):
        if not self.min_free or growth <= 0:
            yield
            return
        mount = self.directory.resolve()
        device = mount.stat().st_dev
        while mount.parent != mount and mount.parent.stat().st_dev == device:
            mount = mount.parent
        if mount == self.directory.resolve():
            raise CaptureError("use a subdirectory of the evidence filesystem for stderr capture")
        fd = os.open(mount, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # All enabled workers on this filesystem check and allocate
            # under one lock. Extents are charged before the next check.
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.check_free(growth)
            if hasattr(os, "posix_fallocate"):
                os.posix_fallocate(file.fileno(), file.tell(), length)
                yield
            else:
                yield
                os.fsync(file.fileno())
        finally:
            os.close(fd)

    def write(self, file, name, data):
        if not data:
            return
        growth = self.set_size(name, file.tell() + len(data))
        with self.reserve(file, len(data), growth):
            remaining = memoryview(data)
            while remaining:
                count = file.write(remaining)
                if not count:
                    raise OSError("short write to stderr capture")
                remaining = remaining[count:]


class _Zstd:
    """Independent checksummed frames keep codec memory and work bounded.

    Use the installed codec in the capture process. There is no compressor
    child, temporary compressor file or IPC to clean up if the helper dies.
    """

    def __init__(self):
        try:
            self.lib = ctypes.CDLL("libzstd.1.dylib" if sys.platform == "darwin" else "libzstd.so.1")
        except OSError as exc:
            raise CaptureError(f"stderr capture requires libzstd: {exc}") from exc
        pointer, integer, size = ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t
        self._bind("ZSTD_isError", ctypes.c_uint, size)
        self._bind("ZSTD_getErrorName", ctypes.c_char_p, size)
        self._bind("ZSTD_compressBound", size, size)
        self._bind("ZSTD_createCCtx", pointer)
        self._bind("ZSTD_freeCCtx", size, pointer)
        self._bind("ZSTD_CCtx_setParameter", size, pointer, integer, integer)
        self._bind("ZSTD_compress2", size, pointer, pointer, size, pointer, size)
        self._bind("ZSTD_findFrameCompressedSize", size, pointer, size)
        self._bind("ZSTD_decompress", size, pointer, size, pointer, size)
        self.max_frame = self.lib.ZSTD_compressBound(BLOCK)
        self.buffer = ctypes.create_string_buffer(self.max_frame)

    def _bind(self, name, restype, *args):
        method = getattr(self.lib, name)
        method.restype = restype
        method.argtypes = args

    def _checked(self, size):
        if self.lib.ZSTD_isError(size):
            message = self.lib.ZSTD_getErrorName(size).decode("ascii", "replace")
            raise CaptureError(f"stderr capture zstd error: {message}")
        return size

    @contextlib.contextmanager
    def compressor(self):
        ctx = self.lib.ZSTD_createCCtx()
        if not ctx:
            raise CaptureError("stderr capture could not allocate a zstd context")
        try:
            # Stable zstd C API parameters for compression level and checksum.
            self._checked(self.lib.ZSTD_CCtx_setParameter(ctx, 100, 3))
            self._checked(self.lib.ZSTD_CCtx_setParameter(ctx, 201, 1))
            yield ctx
        finally:
            self.lib.ZSTD_freeCCtx(ctx)

    def compress(self, ctx, data):
        size = self._checked(self.lib.ZSTD_compress2(
            ctx, self.buffer, self.max_frame, data, len(data)
        ))
        return self.buffer.raw[:size]

    def read(self, file):
        stash = bytearray(2 * self.max_frame)
        addresses = (ctypes.c_char * len(stash)).from_buffer(stash)
        position = end = 0
        while True:
            if end - position < self.max_frame:
                unread = end - position
                stash[:unread] = stash[position:end]
                end = unread + file.readinto(memoryview(stash)[unread:])
                position = 0
            if position == end:
                return
            frame = ctypes.byref(addresses, position)
            size = self._checked(self.lib.ZSTD_findFrameCompressedSize(frame, end - position))
            if not 0 < size <= end - position:
                raise CaptureError("invalid zstd frame size")
            position += size
            decoded = self._checked(self.lib.ZSTD_decompress(self.buffer, BLOCK, frame, size))
            if not 0 < decoded <= BLOCK:
                raise CaptureError("invalid zstd frame payload")
            yield self.buffer.raw[:decoded]


class _View:
    def __init__(self, file, budget, prefix):
        self.file, self.budget = file, budget
        self.offset, self.line = 0, 1
        self.recent = collections.deque()
        self.omitted = self.total_omitted = self.notable_count = 0
        self.records = []
        self.pending = bytearray()
        self._note(prefix)
        self._advance(prefix)

    def _write(self, data):
        if self.file.tell() + len(data) > MAX_VIEW:
            raise CaptureError(f"stderr capture diagnostic view exceeded {MAX_VIEW} bytes")
        self.budget.write(self.file, LOG_PART, data)

    def _flush_warnings(self, context):
        if not context:
            self.omitted += len(self.recent)
            self.recent.clear()
        if self.omitted:
            self._write(
                f"[hfim view: {self.omitted} lines omitted here, all bytes are in {FULL}]\n"
                .encode("ascii")
            )
            self.total_omitted += self.omitted
            self.omitted = 0
        for line in self.recent:
            self._write(line)
        self.recent.clear()

    def _note(self, data):
        start, line = 0, self.line
        while match := NOTABLE.search(data, start):
            line_start = data.rfind(b"\n", start, match.start()) + 1
            line_start = max(start, line_start)
            line += data.count(b"\n", start, line_start)
            end = data.find(b"\n", match.end())
            end = len(data) if end < 0 else end
            self.notable_count += 1
            if len(self.records) >= MAX_RECORDS:
                self.records.pop(MAX_RECORDS // 2)
            self.records.append({
                "offset": self.offset + line_start,
                "line": line,
                "text": data[line_start:min(end, line_start + 400)].decode("utf-8", "replace"),
            })
            start = end + 1
            line += 1

    def _advance(self, data):
        self.offset += len(data)
        self.line += data.count(b"\n")

    def _keep(self, data):
        if data:
            first_end = data.find(b"\n")
            first_line = data if first_end < 0 else data[:first_end]
            self._flush_warnings(context=NOTABLE.search(first_line) is not None)
            self._write(data)
            self._note(data)
            self._advance(data)

    def _warnings(self, data):
        count = data.count(b"\n")
        # A regex-shaped but enormous line is kept and is subject to the
        # view bound. The warning context only holds small, regular records.
        parts = data.rsplit(b"\n", KEEP_WARNINGS + 1)
        if len(data) > count * 512 or any(len(line) > 512 for line in parts[-KEEP_WARNINGS-1:-1]):
            self._keep(data)
            return
        if count > KEEP_WARNINGS:
            self.omitted += len(self.recent) + count - KEEP_WARNINGS
            self.recent.clear()
            parts = parts[1:]
        self.recent.extend(line + b"\n" for line in parts[:-1])
        while len(self.recent) > KEEP_WARNINGS:
            self.recent.popleft()
            self.omitted += 1
        self._advance(data)

    def feed(self, chunk):
        cut = chunk.rfind(b"\n") + 1
        if not cut:
            if len(self.pending) + len(chunk) > MAX_VIEW:
                raise CaptureError(f"stderr capture exceeded the {MAX_VIEW}-byte line limit")
            self.pending.extend(chunk)
            return
        if len(self.pending) + chunk.index(b"\n") + 1 > MAX_VIEW:
            raise CaptureError(f"stderr capture exceeded the {MAX_VIEW}-byte line limit")
        data = bytes(self.pending) + chunk[:cut]
        self.pending[:] = chunk[cut:]
        at = 0
        for run in RUNS.finditer(data):
            self._keep(data[at:run.start()])
            self._warnings(run.group())
            at = run.end()
        self._keep(data[at:])

    def finish(self):
        self._keep(bytes(self.pending))
        self._flush_warnings(context=True)


def _read_blocks(file):
    return iter(lambda: file.read(BLOCK), b"")


def _write_all(output, block):
    # A raw output (python -u, a pipe, a file at its size limit) may take
    # part of a block and report the rest as unwritten.
    remaining = memoryview(block)
    while remaining:
        count = output.write(remaining)
        if not count:
            raise CaptureError("restore output accepted no more data")
        remaining = remaining[count:]


def _checked_stream(directory, index, output=None, *, staged=False):
    """Verify the original bytes with a fixed memory cost."""
    sidecar = index["sidecar"]
    name = (FULL_PART if staged else FULL) if sidecar else (LOG_PART if staged else LOG)
    sha, size = hashlib.sha256(), 0
    with (directory / name).open("rb") as source:
        if sidecar and os.fstat(source.fileno()).st_size != index["compressed_bytes"]:
            raise CaptureError("stderr sidecar length differs from its capture index")
        blocks = _Zstd().read(source) if sidecar else _read_blocks(source)
        for block in blocks:
            sha.update(block)
            size += len(block)
            if size > index["bytes"]:
                raise CaptureError("restored stderr exceeds its recorded length")
            if output is not None:
                _write_all(output, block)
    if (size, sha.hexdigest()) != (index["bytes"], index["sha256"]):
        raise CaptureError("restored stderr length or SHA-256 differs from its capture index")
    if output is not None:
        output.flush()


def _capture(directory, source, max_bytes, min_free, threshold, head):
    budget = _Budget(directory, max_bytes, min_free)
    if min_free:
        budget.check_free()
    threshold = min(threshold, max_bytes // 2)
    sha, size = hashlib.sha256(), 0
    held = bytearray()
    spill = None
    with contextlib.ExitStack() as stack:
        log = stack.enter_context((directory / LOG_PART).open("xb", buffering=0))
        for chunk in _read_blocks(source):
            sha.update(chunk)
            size += len(chunk)
            if spill is None:
                held.extend(chunk)
                if size <= threshold:
                    budget.write(log, LOG_PART, chunk)
                    continue
                cut = held.rfind(b"\n", 0, min(head, threshold)) + 1
                if log.tell() < cut:
                    budget.write(log, LOG_PART, held[log.tell():cut])
                log.truncate(cut)
                log.seek(cut)
                budget.set_size(LOG_PART, cut)
                view = _View(log, budget, bytes(held[:cut]))
                spill = stack.enter_context((directory / FULL_PART).open("xb", buffering=0))
                codec = _Zstd()
                ctx = stack.enter_context(codec.compressor())
                for start in range(0, len(held), BLOCK):
                    data = bytes(held[start:start + BLOCK])
                    budget.write(spill, FULL_PART, codec.compress(ctx, data))
                view.feed(bytes(held[cut:]))
                held.clear()
            else:
                budget.write(spill, FULL_PART, codec.compress(ctx, chunk))
                view.feed(chunk)
        index = {"format": 1, "sha256": sha.hexdigest(), "bytes": size, "sidecar": spill is not None}
        if spill is not None:
            view.finish()
            os.fsync(spill.fileno())
            index.update(compressed_bytes=spill.tell(), view_bytes=log.tell(), cut_offset=cut,
                         omitted_lines=view.total_omitted, notable_lines=view.notable_count,
                         notable=view.records)
        os.fsync(log.fileno())
    _checked_stream(directory, index, staged=True)
    payload = (json.dumps(index, ensure_ascii=False) + "\n").encode()
    if len(payload) > MAX_INDEX:
        raise CaptureError("stderr capture index exceeded its size limit")
    with (directory / INDEX_PART).open("wb", buffering=0) as metadata:
        budget.write(metadata, INDEX_PART, payload)
        os.fsync(metadata.fileno())
    if spill is not None:
        (directory / FULL_PART).replace(directory / FULL)
    (directory / LOG_PART).replace(directory / LOG)
    (directory / INDEX_PART).replace(directory / INDEX)


def _restore(directory, output):
    if any((directory / path).exists() for path in PENDING):
        raise CaptureError("incomplete stderr capture")
    with (directory / INDEX).open("rb") as file:
        payload = file.read(MAX_INDEX + 1)
    if len(payload) > MAX_INDEX:
        raise CaptureError("stderr capture index exceeded its size limit")
    index = json.loads(payload)
    if (
        not isinstance(index, dict)
        or type(index.get("format")) is not int or index["format"] != 1
        or type(index.get("sidecar")) is not bool
        or type(index.get("bytes")) is not int or index["bytes"] < 0
        or not isinstance(index.get("sha256"), str)
        or re.fullmatch(r"[a-f0-9]{64}", index["sha256"]) is None
        or (index["sidecar"] and (
            type(index.get("compressed_bytes")) is not int or index["compressed_bytes"] <= 0
        ))
    ):
        raise CaptureError("invalid stderr capture index")
    _checked_stream(directory, index, output)


def _drain(source):
    for _ in _read_blocks(source):
        pass


def run(cmd, stdout_path, directory, timeout, drain_timeout=600):
    """Capture stderr while preserving the original process status and timeout."""
    directory = Path(directory)
    try:
        with directory_lock(directory):
            _prepare(directory)
            max_bytes = _byte_option("FIM_GEM5_STDERR_MAX_BYTES", DEFAULT_BUDGET, minimum=1)
            min_free = _byte_option("FIM_GEM5_STDERR_MIN_FREE_BYTES", 0, minimum=0)
            with open(stdout_path, "wb") as stdout:
                result = _run(cmd, stdout, directory, timeout, drain_timeout, max_bytes, min_free)
            try:
                with open(stdout_path, "r", errors="replace") as stdout:
                    result.stdout = stdout.read()
                with (directory / LOG).open("r", errors="replace") as stderr:
                    result.stderr = stderr.read(MAX_VIEW + 1)
                if len(result.stderr) > MAX_VIEW:
                    raise CaptureError("stderr capture view exceeds the reader limit")
            except OSError as exc:
                error = CaptureError(f"unable to read gem5 capture: {exc}")
                error.returncode = result.returncode
                raise error from exc
            return result
    except CaptureError:
        raise
    except OSError as exc:
        raise CaptureError(f"stderr capture could not start: {exc}") from exc


def _byte_option(name, default, *, minimum):
    try:
        value = int(os.environ.get(name, default))
        if minimum <= value <= sys.maxsize:
            return value
    except ValueError:
        pass
    raise CaptureError(f"{name} must be a byte count of at least {minimum}")


def _run(cmd, stdout, directory, timeout, drain_timeout, max_bytes, min_free):
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as read_end, os.fdopen(write_fd, "wb") as write_end:
        sink = subprocess.Popen(
            [sys.executable, "-I", __file__, "_prepared", str(directory),
             "--max-bytes", str(max_bytes), "--min-free-bytes", str(min_free)],
            stdin=read_end, stderr=subprocess.PIPE, start_new_session=True,
        )
        with sink:
            # Retain a reader in the parent. If the helper is killed, consume
            # the rest without storing it so the simulator keeps its real status.
            stopped = threading.Event()

            def fallback():
                if sink.wait() != 0:
                    while not stopped.is_set():
                        ready, _, _ = select.select([read_end], [], [], 0.1)
                        if ready and not read_end.read(BLOCK):
                            return

            backup = threading.Thread(target=fallback, daemon=True)
            writer = None
            timed_out = False
            start = time.monotonic()
            try:
                try:
                    try:
                        backup.start()
                    except RuntimeError as exc:
                        raise CaptureError(f"stderr capture could not start: {exc}") from exc
                    writer = subprocess.Popen(cmd, stdout=stdout, stderr=write_end)
                finally:
                    # The helper reads until every writer has closed the
                    # pipe: the parent's end goes first, on every path.
                    write_end.close()
                with writer:
                    try:
                        writer.wait(timeout=timeout)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                    except BaseException:
                        writer.kill()
                        raise
                    finally:
                        if timed_out:
                            writer.kill()
                            writer.wait()
                elapsed = time.monotonic() - start
                try:
                    sink.wait(timeout=drain_timeout)
                except subprocess.TimeoutExpired:
                    sink.kill()
                    sink.wait()
                    reason = "helper did not finish before the capture deadline"
                else:
                    reason = sink.stderr.read(2048).decode("utf-8", "replace").strip()
                if sink.returncode != 0 or not (directory / INDEX).is_file():
                    error = CaptureError(reason or f"stderr capture incomplete (helper exit {sink.returncode})")
                    error.returncode = writer.returncode
                    error.timed_out = timed_out
                    error.elapsed = elapsed
                    raise error
                if timed_out:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                return subprocess.CompletedProcess(cmd, writer.returncode)
            except subprocess.TimeoutExpired:
                raise
            except BaseException:
                if sink.poll() is None:
                    sink.kill()
                    sink.wait()
                _invalidate(directory)
                raise
            finally:
                # A descendant retaining stderr may delay EOF. Do not let
                # a failed log extend the simulator's deadline indefinitely.
                stopped.set()
                if backup.ident is not None:
                    backup.join()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("capture", "restore", "_prepared"))
    parser.add_argument("dir", type=Path)
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_BUDGET)
    parser.add_argument("--min-free-bytes", type=int, default=0)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    parser.add_argument("--head", type=int, default=64 << 10)
    args = parser.parse_args(argv)
    if not (
        0 < args.max_bytes <= sys.maxsize and 0 <= args.min_free_bytes <= sys.maxsize
        and 0 < args.limit <= DEFAULT_LIMIT and 0 <= args.head <= args.limit
    ):
        parser.error("invalid capture limits")
    try:
        if args.mode == "restore":
            _restore(args.dir, sys.stdout.buffer)
        elif args.mode == "_prepared":
            _capture(args.dir, sys.stdin.buffer, args.max_bytes, args.min_free_bytes, args.limit, args.head)
        else:
            with directory_lock(args.dir):
                _prepare(args.dir)
                _capture(args.dir, sys.stdin.buffer, args.max_bytes, args.min_free_bytes, args.limit, args.head)
    except (OSError, ValueError, AttributeError) as exc:
        print(f"stderr capture: {str(exc)[:1000]}", file=sys.stderr, flush=True)
        if args.mode != "restore":
            _drain(sys.stdin.buffer)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
