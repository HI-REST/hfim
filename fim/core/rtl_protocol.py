# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Host side of the RTL testbench contract, protocol 1.

The testbench (hfim-rtl-<design>, in the hfim-sim-rtl package's docker image)
runs one attempt per process: a program from reset, with at most one fault on
a state element of the design, and prints one JSON object as the last line of
its stdout:

    {"protocol": 1, "status": "completed|timeout|crash", "crash_reason": str|null,
     "exit_code": int|null, "cycles": N, "max_cycles": N, "fim_init_cycle": N|null,
     "mmio_result": "0x.."|null, "observed": {"0x<addr>": "<hex bytes>"},
     "fault": null | {"target", "bit", "cycle", "model", "width", "applied",
                      "before": "0x..", "after": "0x..", "reapplied"}}

A package whose manifest says `memory_faults: true` (hfim-sim-rtl 0.6.0)
takes a memory fault too, `memory:ADDR:SIZE:BITS:CYCLE:MODEL` (bits of the
SIZE bytes at ADDR of its RAM), whose record names the address, size and
bits (PROTOCOL.md, Memory faults), and on a golden --sp-min (record sp_min)
and --ram-trace (record ram_trace).

The fault is written by the testbench from the mask it is given (bitflip XORs
it once after the rising edge of the cycle; stuck0/stuck1 force it after every
edge from that cycle on). This module does no fault arithmetic of its own: the
readback is checked against fim/core/fault_models.apply_fault_mask, and any
other value means the run measured another fault.

In the docker form every attempt is one `docker run --rm` named
CONTAINER_PREFIX + this process's run token + the Server Job's id (when the
process runs one, JOB_ENV) + a counter, and labelled with the token
(RUN_LABEL). The token is random, not the pid: two processes with one pid
(workers in containers that share the Docker socket) still have their own
names, and kill_live() removes only this process's containers, found by the
label. The Job's id only says, in `docker ps`, which Job a container is of. In the native form an attempt is the testbench binary
of the package's native install, a child process of this one.

A package whose manifest says `batch: true` (hfim-sim-rtl 0.3.0) runs its
testbench with --batch: one process (native) or one container (docker) runs
fault after fault, one line of stdin per fault and one record per line,
each from reset on a new model (Batch). The record is the one the
one-attempt form prints for that fault. In the docker form the program
reaches the container on stdin there too, before the fault lines.

A design of several cores (hfim-sim-rtl 0.9.0, rocket4) also takes
--exit-addr and --crash-addr on every run (the retirement of fim_exit by
any core ends it, that of the program's fatal handler is a crash) and, on
the golden, --arrival-addr (every retirement of the point of
injection_mode: breakpoint, the record's `arrivals`) and --dcache-check (the
proof of its `observed` reading). The record names the cores (`cores`,
`fim_init_core`, `exit_core`) and the fault its core (`fault.core`).

A package whose manifest says `checkpoints: true` (hfim-sim-rtl 0.4.0)
records the golden's checkpoints (--checkpoints-out -: framed on stdout
before the result line, split off by run()) and starts a fault run from the
last one at or before its cycle (--checkpoints), stopping a bit flip early
when its state is the golden's again (--early-stop). The checkpoint file
reaches a container on stdin, after the program; a native testbench reads
it where it is.
"""
from __future__ import annotations

import collections
import itertools
import json
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from fim.core.fault_models import apply_fault_mask

PROTOCOL_VERSION = 1
CONTAINER_PREFIX = "hfim_rtl_"
RUN_LABEL = "org.hfim.rtl.run"
# This process's run token: in every container name and label it creates.
RUN_TOKEN = uuid.uuid4().hex[:12]
# The Server Job this process runs (run_campaign sets it from --campaign-id
# and --inject-index, as the Server names the Job), in its container names.
JOB_ENV = "HFIM_JOB_ID"
STATUSES = ("completed", "timeout", "crash")
# The record's field on a run from the golden's checkpoints (PROTOCOL.md).
CHECKPOINT_FIELD = "checkpoint"
# HFIM's fault model names, as the testbench spells them.
TB_MODELS = {"single_bit_flip": "bitflip", "bit_flip": "bitflip",
             "stuck_at_0": "stuck0", "stuck_at_1": "stuck1"}
# The target of a memory fault, in the fault line and the record.
MEMORY = "memory"
# Where the program is written inside the container.
_IN = "/tmp/hfim-program"

_live: Dict[str, subprocess.Popen] = {}
_lock = threading.Lock()
_counter = itertools.count(1)


# How a TestbenchError of the wall-clock cap (the campaign's timeout) starts.
WALL_TIMEOUT = "wall-clock timeout"


class TestbenchError(RuntimeError):
    """The testbench did not produce a run to judge: the container did not
    start or died, the image is missing, the JSON line is absent or not
    protocol 1. Always an infrastructure failure, never an outcome."""

    __test__ = False  # not a pytest class


@dataclass
class TestbenchRun:
    status: str
    crash_reason: Optional[str]
    exit_code: Optional[int]
    cycles: int
    max_cycles: int
    fim_init_cycle: Optional[int]
    mmio_result: Optional[int]
    observed: Dict[int, bytes]
    fault: Optional[Dict]
    wall_seconds: float
    record: Dict = field(default_factory=dict)
    stderr: str = ""
    # Where a run with --checkpoints started and whether it ended early.
    checkpoint: Optional[Dict] = None


def container_name() -> str:
    """hfim_rtl_<run token>_<n>, or hfim_rtl_<run token>_<job id>_<n> in a
    Server Job."""
    job = re.sub(r"[^A-Za-z0-9_.-]", "_", os.environ.get(JOB_ENV, "").strip())[:80]
    return f"{CONTAINER_PREFIX}{RUN_TOKEN}_{job + '_' if job else ''}{next(_counter)}"


class Command(list):
    """A command line; in the docker form also its container's name and the
    files run() sends on its stdin: `program` as it is (the one-attempt
    form writes it to a file in the container), or `framed`, each as a line
    with its size and then its bytes (--program -, --checkpoints -)."""
    program: Optional[str] = None
    framed: Tuple[str, ...] = ()
    name: Optional[str] = None
    # --checkpoints-out -: the testbench frames the checkpoint file on stdout.
    checkpoints_out: bool = False


def _stdin(cmd) -> bytes:
    """The bytes a command's stdin gets before any fault line."""
    try:
        if getattr(cmd, "framed", ()):
            data = b""
            for path in cmd.framed:
                blob = open(path, "rb").read()
                data += f"{len(blob)}\n".encode() + blob
            return data
        program = getattr(cmd, "program", None)
        return open(program, "rb").read() if program else b""
    except OSError as e:
        raise TestbenchError(f"cannot read {e.filename}: {e.strerror}") from None


def split_checkpoints(out: bytes) -> Tuple[bytes, Optional[bytes]]:
    """stdout without the checkpoint file --checkpoints-out - framed in it
    (a line `hfim-checkpoints <size>`, the bytes, a newline), and the file;
    None when there is none."""
    mark = b"hfim-checkpoints "
    if out.startswith(mark):
        at = 0
    else:
        at = out.find(b"\n" + mark) + 1
        if at == 0:
            return out, None
    eol = out.find(b"\n", at)
    try:
        size = int(out[at + len(mark):eol]) if eol > 0 else -1
    except ValueError:
        size = -1
    start, stop = eol + 1, eol + 1 + size
    if size < 0 or out[stop:stop + 1] != b"\n":
        return out, None
    return out[:at] + out[stop + 1:], out[start:stop]


def argv(image: Optional[str], binary: str, program: str, *, max_cycles: int,
         init_addr: Optional[int] = None, observe: Sequence[Tuple[int, int]] = (),
         fault: Optional[Tuple[str, int, int, str]] = None,
         name: Optional[str] = None, read_trace: bool = False,
         checkpoints_out: bool = False, checkpoints: Optional[str] = None,
         early_stop: int = 0, sp_min: bool = False, ram_trace: bool = False,
         cache_trace: bool = False, mhcr_trace: bool = False,
         exit_addr: Optional[int] = None, crash_addr: Optional[int] = None,
         arrival_addr: Optional[int] = None, dcache_check: bool = False) -> Command:
    """The command line of one attempt; `fault` is (target, bit, cycle,
    testbench model). With an image (the docker form) the program reaches
    the container on its stdin, written to a file there before the
    testbench starts: no path of the client's filesystem is mounted, so a
    client that is itself in a container (sharing the Docker socket of the
    host) works the same. Without one (the native form) `binary` is the
    testbench on this host and reads the program where it is.

    `checkpoints_out`: the golden records its checkpoints (run() writes
    them where its `checkpoints_to` says). `checkpoints`: the golden's
    checkpoint file this fault run starts from, with `early_stop` the
    checkpoints it compares after the fault; in the docker form the program
    and the file both come on stdin (--program - --checkpoints -).
    `exit_addr`, `crash_addr` (rocket4): the retirements that end a run;
    `arrival_addr`, `dcache_check`: a golden's arrivals and observed proof."""
    if image is None:
        cmd = Command([binary, "--program", os.path.abspath(program),
                       "--max-cycles", str(int(max_cycles))])
        if checkpoints:
            cmd += ["--checkpoints", os.path.abspath(checkpoints)]
    elif checkpoints:
        cmd = Command(_docker(image, name) + [binary, "--program", "-", "--checkpoints", "-",
                                              "--max-cycles", str(int(max_cycles))])
        cmd.framed = (os.path.abspath(program), os.path.abspath(checkpoints))
        cmd.name = cmd[cmd.index("--name") + 1]
    else:
        cmd = Command(_docker(image, name) + ["sh", "-c", f'cat > {_IN} && exec "$0" "$@"', binary,
                                              "--program", _IN, "--max-cycles", str(int(max_cycles))])
        cmd.program = os.path.abspath(program)
        cmd.name = cmd[cmd.index("--name") + 1]
    cmd += _options(init_addr, observe, exit_addr, crash_addr)
    if fault is not None:
        cmd += ["--fault", fault_spec(fault)]
    if read_trace:
        # The targets the run never reads, in the record's read_trace.
        cmd += ["--read-trace"]
    if checkpoints and early_stop:
        cmd += ["--early-stop", str(int(early_stop))]
    if fault is None and not checkpoints:
        # A golden's lowest sp from fim_init and the RAM words it reads
        # (memory_faults: true).
        cmd += ["--sp-min"] if sp_min else []
        cmd += ["--ram-trace"] if ram_trace else []
        # Each L1 line's valid bit and tag over the run (cache_trace: true).
        cmd += ["--cache-trace"] if cache_trace else []
        # The MHCR the core runs with (archs.<arch>.mhcr_trace: true, 0.8.0).
        cmd += ["--mhcr-trace"] if mhcr_trace else []
        # rocket4 (0.9.0): every retirement of the breakpoint's point, and
        # the proof of the observed reading.
        cmd += ["--arrival-addr", hex(arrival_addr)] if arrival_addr is not None else []
        cmd += ["--dcache-check"] if dcache_check else []
    if checkpoints_out:
        cmd += ["--checkpoints-out", "-"]
        cmd.checkpoints_out = True
    return cmd


def batch_argv(image: Optional[str], binary: str, program: str, *, max_cycles: int,
               init_addr: Optional[int] = None, observe: Sequence[Tuple[int, int]] = (),
               name: Optional[str] = None, checkpoints: Optional[str] = None,
               early_stop: int = 0, exit_addr: Optional[int] = None,
               crash_addr: Optional[int] = None) -> Command:
    """The command line of a batch (--batch): the faults come on stdin. In
    the docker form the program comes first on stdin too (--program -, its
    size on a line and then its bytes), so nothing is mounted; and so does
    the golden's checkpoint file after it (--checkpoints -)."""
    if image is None:
        cmd = Command([binary, "--batch", "--program", os.path.abspath(program)])
        if checkpoints:
            cmd += ["--checkpoints", os.path.abspath(checkpoints)]
    else:
        cmd = Command(_docker(image, name) + [binary, "--batch", "--program", "-"])
        cmd.framed = (os.path.abspath(program),)
        if checkpoints:
            cmd += ["--checkpoints", "-"]
            cmd.framed += (os.path.abspath(checkpoints),)
        cmd.name = cmd[cmd.index("--name") + 1]
    cmd += ["--max-cycles", str(int(max_cycles))] + _options(init_addr, observe, exit_addr,
                                                              crash_addr)
    if checkpoints and early_stop:
        cmd += ["--early-stop", str(int(early_stop))]
    return cmd


def _docker(image: str, name: Optional[str]) -> List[str]:
    return ["docker", "run", "-i", "--rm", "--network", "none", "--name",
            name or container_name(), "--label", f"{RUN_LABEL}={RUN_TOKEN}", image]


def _options(init_addr: Optional[int], observe: Sequence[Tuple[int, int]],
             exit_addr: Optional[int] = None, crash_addr: Optional[int] = None) -> List[str]:
    opts = ["--init-addr", hex(init_addr)] if init_addr is not None else []
    opts += ["--exit-addr", hex(exit_addr)] if exit_addr is not None else []
    opts += ["--crash-addr", hex(crash_addr)] if crash_addr is not None else []
    for addr, size in observe:
        opts += ["--observe", f"{hex(addr)}:{int(size)}"]
    return opts


def fault_spec(fault: Tuple) -> str:
    """TARGET:BIT:CYCLE:MODEL (a state element: (target, bit, cycle,
    model)) or memory:ADDR:SIZE:BITS:CYCLE:MODEL (a memory fault: (MEMORY,
    address, size, bits, cycle, model)), the value of --fault and a line of
    a batch."""
    if fault[0] == MEMORY:
        _, address, size, bits, cycle, model = fault
        return (f"{MEMORY}:{hex(int(address))}:{int(size)}:{','.join(str(int(b)) for b in bits)}"
                f":{int(cycle)}:{model}")
    target, bit, cycle, model = fault
    return f"{target}:{int(bit)}:{int(cycle)}:{model}"


def batch_capable(manifest: Optional[Dict]) -> bool:
    """Whether the package's testbench takes --batch (its manifest's
    `batch: true`). A package without the key runs one process per fault."""
    return (manifest or {}).get("batch") is True


def checkpoints_capable(manifest: Optional[Dict]) -> bool:
    """Whether the package's testbench takes --checkpoints-out,
    --checkpoints and --early-stop (its manifest's `checkpoints: true`). A
    package without the key runs every fault from reset."""
    return (manifest or {}).get("checkpoints") is True


def parse(stdout: str) -> Dict:
    """The JSON record of a run: the last non-empty line of stdout."""
    lines = [l for l in stdout.splitlines() if l.strip()]
    if not lines:
        raise TestbenchError("the testbench printed no result line")
    try:
        record = json.loads(lines[-1])
    except ValueError:
        raise TestbenchError(f"the testbench's last line is not JSON: {lines[-1][:200]!r}") from None
    if isinstance(record, dict) and "error" in record and "status" not in record:
        # A batch's answer to a fault line it could not run.
        raise TestbenchError(f"the testbench refused the fault: {record['error']}")
    if not isinstance(record, dict) or record.get("protocol") != PROTOCOL_VERSION:
        raise TestbenchError(
            f"the testbench speaks protocol {record.get('protocol') if isinstance(record, dict) else '?'}, "
            f"this core reads protocol {PROTOCOL_VERSION}")
    if record.get("status") not in STATUSES:
        raise TestbenchError(f"the testbench reported status {record.get('status')!r}")
    return record


def to_run(record: Dict, wall: float, stderr: str = "") -> TestbenchRun:
    observed = {int(k, 0): bytes.fromhex(v) for k, v in (record.get("observed") or {}).items()}
    mmio = record.get("mmio_result")
    return TestbenchRun(
        status=record["status"], crash_reason=record.get("crash_reason"),
        exit_code=record.get("exit_code"), cycles=int(record["cycles"]),
        max_cycles=int(record["max_cycles"]), fim_init_cycle=record.get("fim_init_cycle"),
        mmio_result=int(mmio, 0) if mmio else None, observed=observed,
        fault=record.get("fault"), wall_seconds=wall, record=record, stderr=stderr,
        checkpoint=record.get(CHECKPOINT_FIELD))


def run(cmd: List[str], timeout: float, checkpoints_to: Optional[str] = None) -> TestbenchRun:
    """Run one attempt. A wall-clock timeout, a testbench that exits with an
    error or prints no record raises TestbenchError; the container (docker
    form) or the process (native form) is removed in every case. A command
    with --checkpoints-out - writes the checkpoint file the testbench framed
    on stdout to `checkpoints_to`."""
    name = getattr(cmd, "name", None) or (cmd[cmd.index("--name") + 1] if "--name" in cmd
                                          else None)
    key = name or f"native_{next(_counter)}"
    data = _stdin(cmd)
    start = time.monotonic()
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except FileNotFoundError:
        raise TestbenchError(f"{cmd[0]} is not on this host" if name is None
                             else "docker is not installed on this host") from None
    except PermissionError:
        raise TestbenchError(f"{cmd[0]} is not executable") from None
    with _lock:
        _live[key] = proc
    try:
        raw, err = proc.communicate(input=data, timeout=timeout)
        err = err.decode(errors="replace")
        blob = None
        if getattr(cmd, "checkpoints_out", False):
            raw, blob = split_checkpoints(raw)
        out = raw.decode(errors="replace")
    except subprocess.TimeoutExpired:
        _stop(proc, name)
        raise TestbenchError(f"{WALL_TIMEOUT} after {timeout:.0f}s "
                             f"({f'container {name}' if name else 'testbench'} removed)")
    except BaseException:
        # An interrupt: the docker client may still be creating the
        # container, so it is stopped first and the container removed after.
        _stop(proc, name)
        raise
    finally:
        with _lock:
            _live.pop(key, None)
    wall = time.monotonic() - start
    if proc.returncode != 0:
        # A client that failed or was interrupted can leave its container
        # created but never started, which --rm does not remove.
        if name:
            remove(name)
        tail = "; ".join(l.strip() for l in err.splitlines() if l.strip())[-400:]
        raise TestbenchError(f"the testbench {'container ' if name else ''}exited with "
                             f"{proc.returncode}: {tail}")
    result = to_run(parse(out), wall, err)
    if getattr(cmd, "checkpoints_out", False) and checkpoints_to:
        if blob is None:
            raise TestbenchError("the testbench was asked for its checkpoints and printed none")
        tmp = f"{checkpoints_to}.{os.getpid()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(blob)
        os.replace(tmp, checkpoints_to)
    return result


class Batch:
    """One testbench of a package with `batch: true`, kept for fault after
    fault: a process of the native install, or one container. run() writes
    a fault line and reads its record. A wall-clock timeout, or a testbench
    that exits or dies, removes the process (and its container) and raises
    TestbenchError for that fault, as run() does for an attempt; the next
    fault starts a new one. One thread uses a Batch at a time.

    The process is in _live while it runs, so kill_live() removes it."""

    def __init__(self, image: Optional[str], binary: str, program: str, *, max_cycles: int,
                 init_addr: Optional[int] = None, observe: Sequence[Tuple[int, int]] = (),
                 checkpoints: Optional[str] = None, early_stop: int = 0,
                 exit_addr: Optional[int] = None, crash_addr: Optional[int] = None):
        self._argv = dict(image=image, binary=binary, program=program, max_cycles=max_cycles,
                          init_addr=init_addr, observe=tuple(observe), checkpoints=checkpoints,
                          early_stop=early_stop, exit_addr=exit_addr, crash_addr=crash_addr)
        self._proc: Optional[subprocess.Popen] = None
        self._name: Optional[str] = None
        self._key = ""
        self._lines: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._err: collections.deque = collections.deque(maxlen=50)
        self._lock = threading.Lock()
        self._closed = False
        self.started = 0  # testbench processes started

    def _start(self) -> None:
        cmd = batch_argv(**self._argv)
        name = cmd.name
        data = _stdin(cmd)
        with self._lock:
            if self._closed:
                raise TestbenchError("the testbench batch was stopped")
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
            except FileNotFoundError:
                raise TestbenchError(f"{cmd[0]} is not on this host" if name is None
                                     else "docker is not installed on this host") from None
            except PermissionError:
                raise TestbenchError(f"{cmd[0]} is not executable") from None
            self._proc, self._name = proc, name
            self._key = name or f"native_{next(_counter)}"
            self._lines, self._err = queue.Queue(), collections.deque(maxlen=50)
            self.started += 1
            with _lock:
                _live[self._key] = proc
        threading.Thread(target=_pump, args=(proc.stdout, self._lines.put), daemon=True).start()
        threading.Thread(target=_pump, args=(proc.stderr, self._err.append), daemon=True).start()
        if data:
            # The program first (--program -): its size on a line, then its
            # bytes; the checkpoint file after it the same way (--checkpoints -).
            self._write(data)

    def _write(self, data: bytes) -> None:
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass  # it exited: the read that follows says how

    def run(self, fault: Tuple[str, int, int, str], timeout: float) -> TestbenchRun:
        start = time.monotonic()
        if self._proc is None or self._proc.poll() is not None:
            self.close(final=False)
            self._start()
        name = self._name
        self._write((fault_spec(fault) + "\n").encode())
        try:
            line = self._lines.get(timeout=max(0.0, timeout - (time.monotonic() - start)))
        except queue.Empty:
            self.close(final=False)
            raise TestbenchError(f"{WALL_TIMEOUT} after {timeout:.0f}s "
                                 f"({f'container {name}' if name else 'testbench'} removed)")
        except BaseException:
            self.close(final=False)
            raise
        if line is None:
            proc = self._proc
            try:
                code = proc.wait(timeout=10) if proc is not None else None
            except subprocess.TimeoutExpired:
                code = None
            time.sleep(0.05)  # the last of stderr
            tail = "; ".join(l.decode(errors="replace").strip() for l in list(self._err)
                             if l and l.strip())[-400:]
            self.close(final=False)
            raise TestbenchError(f"the testbench {'container ' if name else ''}exited with "
                                 f"{code}: {tail}")
        return to_run(parse(line.decode(errors="replace")), time.monotonic() - start)

    def close(self, final: bool = True) -> None:
        """Stop the testbench (and remove its container); with `final`, no
        later run() starts another."""
        with self._lock:
            if final:
                self._closed = True
            proc, name, key = self._proc, self._name, self._key
            self._proc, self._name = None, None
        if proc is None:
            return
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
        if name:
            remove(name)
        with _lock:
            _live.pop(key, None)


def _pump(stream, put) -> None:
    """Hand every line of `stream` to `put`, then None at its end."""
    try:
        for line in iter(stream.readline, b""):
            put(line)
    except (OSError, ValueError):
        pass
    put(None)


def _stop(proc: subprocess.Popen, name: Optional[str]) -> None:
    proc.kill()
    try:
        proc.communicate(timeout=10)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        pass
    if name:
        remove(name)


def remove(name: str) -> None:
    subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL)


def kill_live() -> List[str]:
    """Remove every container this process started that still exists: the
    ones running, and any a client left behind (created, never started).
    A native testbench still running is killed."""
    with _lock:
        names = {k for k in _live if not k.startswith("native_")}
        native = [p for k, p in _live.items() if k.startswith("native_")]
        # A batch's testbench stays in _live between faults: it is gone now.
        _live.clear()
    for proc in native:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        listed = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}", "--filter",
                                 f"label={RUN_LABEL}={RUN_TOKEN}"], capture_output=True, text=True)
        names |= set(listed.stdout.split())
    except OSError:
        pass
    for name in sorted(names):
        remove(name)
    return sorted(names)


def fault_problem(run: TestbenchRun, fault_model: str, mask: int, target: str,
                  cycle: int, address: Optional[int] = None) -> Optional[str]:
    """Why the run did not measure the fault asked for (an infrastructure
    failure), or None. The readback must be the value fault_models gives for
    the value read before the write; a bit flip must change it. A memory
    fault (target MEMORY) names its address and the bits of `mask`."""
    f = run.fault
    if not f:
        return "the testbench reports no fault"
    if f.get("target") != target or int(f.get("cycle", -1)) != int(cycle):
        return (f"the testbench injected {f.get('target')} at cycle {f.get('cycle')}, "
                f"not {target} at cycle {cycle}")
    if target == MEMORY:
        try:
            got = int(str(f.get("address")), 0)
        except ValueError:
            got = None
        named = sum(1 << int(b) for b in f.get("bits") or [])
        if got != address or named != mask:
            return (f"the testbench injected memory at {f.get('address')} bits {f.get('bits')}, "
                    f"not at {hex(address or 0)} the bits of mask {hex(mask)}")
        target = f"memory 0x{address:x}"
    if not f.get("applied"):
        return (f"the fault never landed: the run ended at cycle {run.cycles} "
                f"({run.status}) before cycle {cycle}")
    before, after = int(f["before"], 0), int(f["after"], 0)
    want = apply_fault_mask(fault_model, before, mask)
    if after != want:
        if after == before:
            return (f"readback of {target} unchanged after the write ({hex(before)}); "
                    f"expected {hex(want)}: the element did not take the fault")
        return f"readback of {target} is {hex(after)}, expected {hex(want)} from {hex(before)}"
    return None
