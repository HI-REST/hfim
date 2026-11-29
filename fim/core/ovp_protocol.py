# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Host side of the OVP driver protocol, version 5.

The driver (hfim-ovp-driver, in the hfim-sim-ovp package) runs one attempt per process
and talks to the host in line records on its stdout, each starting with
``@hfim `` followed by a KIND and ``key=value`` fields. Anything else on
stdout is the simulator's own log. The host answers on the driver's stdin.

The exchange for one fault:

    driver  READY    protocol=3 op=... variant=... model=...
    host    FAULT    id=<injection id> target=reg reg=<model name> coord=<N>
                  or id=<injection id> target=mem addr=0x..|deferred size=<1|2|4|8> coord=<N>
                  (breakpoint mode, protocol 3: pc=0x.. hit=<K> instead of coord)
    driver  STOPPED  id target reg|addr,size coord|pc_target,hit count pc sp
                     original|bytes init_seen
    host    ADDR     addr=0x..   (only after a deferred memory STOPPED)
    driver  BYTES    id target=mem addr size bytes
    host    WRITE    value=<register value> | bytes=<memory bytes, target order>
    driver  WRITTEN  id target reg|addr,size value|bytes readback
    host    RESUME   (or ABORT)
    driver  REWRITE  id target reg|addr,size n count pc value|bytes   (protocol 4,
                     persist=1: after each program write to the target)
    host    KEEP | WRITE value=..|bytes=..  then, after REWRITTEN, RESUME
    driver  EVENT... END reason=... OBS... DONE

Protocol 5 with --harts N > 1: FAULT carries hart=<i>,
the hart written; STOPPED carries hart=<i> and stop_hart=<j>, the hart whose
execution of pc is the K-th counted over every hart (it need not be i), count
(every hart's retired instructions, summed) and counts=c0,c1,.. (each
hart's); WRITTEN carries hart=<i>. Only the written hart is the target; the
stopping hart is evidence, never a reason to refuse the stop.

A golden sends ``GOLDEN`` instead of ``FAULT``. The driver copies bytes and
values and does no fault arithmetic; neither does this module. A memory
word is the little-endian integer of its bytes (as on the QEMU path,
memory_campaign.py); the caller derives the write value from the original
with fim/core/fault_models.py.
"""
from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

PROTOCOL_VERSION = 5
PREFIX = "@hfim "

# The OVP RISC-V model names its integer registers by ABI name
# (`--list-registers` on the driver).
MODEL_INT_NAMES: Dict[str, str] = {
    "x1": "ra", "x2": "sp", "x3": "gp", "x4": "tp",
    "x5": "t0", "x6": "t1", "x7": "t2", "x8": "s0", "x9": "s1",
    "x10": "a0", "x11": "a1", "x12": "a2", "x13": "a3",
    "x14": "a4", "x15": "a5", "x16": "a6", "x17": "a7",
    "x18": "s2", "x19": "s3", "x20": "s4", "x21": "s5",
    "x22": "s6", "x23": "s7", "x24": "s8", "x25": "s9",
    "x26": "s10", "x27": "s11",
    "x28": "t3", "x29": "t4", "x30": "t5", "x31": "t6",
}

# FP registers f0..f31 by their ABI names and the program counter, as the
# driver lists them.
MODEL_FP_NAMES: Dict[str, str] = {
    "f0": "ft0", "f1": "ft1", "f2": "ft2", "f3": "ft3", "f4": "ft4", "f5": "ft5",
    "f6": "ft6", "f7": "ft7", "f8": "fs0", "f9": "fs1",
    "f10": "fa0", "f11": "fa1", "f12": "fa2", "f13": "fa3", "f14": "fa4",
    "f15": "fa5", "f16": "fa6", "f17": "fa7",
    "f18": "fs2", "f19": "fs3", "f20": "fs4", "f21": "fs5", "f22": "fs6",
    "f23": "fs7", "f24": "fs8", "f25": "fs9", "f26": "fs10", "f27": "fs11",
    "f28": "ft8", "f29": "ft9", "f30": "ft10", "f31": "ft11",
}
MODEL_REG_NAMES: Dict[str, str] = {**MODEL_INT_NAMES, **MODEL_FP_NAMES, "pc": "pc"}

KINDS = frozenset({"READY", "REGS", "STOPPED", "BYTES", "WRITTEN", "REWRITE", "REWRITTEN",
                   "EVENT", "END", "OBS", "DONE", "ERROR"})
END_REASONS = frozenset({"exit", "test_device", "trap", "budget", "stop", "aborted",
                         "watch_loop", "unknown"})


class ProtocolError(Exception):
    """The driver said something protocol v1 does not allow, or nothing."""


@dataclass
class Record:
    tag: str
    fields: Dict[str, str]

    def int(self, key: str) -> int:
        try:
            return int(self.fields[key], 0)
        except KeyError:
            raise ProtocolError(f"{self.tag} record has no {key}") from None
        except ValueError:
            raise ProtocolError(f"{self.tag} {key}={self.fields[key]!r} is not a number") from None


def parse_record(line: str) -> Optional[Record]:
    """A protocol record, or None for a line that is the simulator's log."""
    if not line.startswith(PREFIX):
        return None
    parts = line[len(PREFIX):].strip().split(" ")
    tag = parts[0]
    if tag not in KINDS:
        raise ProtocolError(f"unknown record kind {tag!r}")
    fields: Dict[str, str] = {}
    last = None
    for p in parts[1:]:
        if not p:
            continue
        key, sep, value = p.partition("=")
        if not sep:
            # A word with no "=" continues the previous value: the driver
            # prints the model's stop reason text as is ("stop_reason=Fetch
            # privilege exception sr=0x9"), and it is kept whole.
            if last is None:
                raise ProtocolError(f"malformed field {p!r} in {tag}")
            fields[last] += " " + p
            continue
        fields[key] = value
        last = key
    return Record(tag, fields)


# Protocols this host speaks. Protocol 1 (hfim-sim-ovp 0.1.0) carries
# register faults only; its records have no target field, which reads as
# a register target, so a campaign pinned to @0.1.0 keeps working.
# Protocol 3 (0.4.0) adds breakpoint faults, the stepping golden and the
# deferred memory address. Protocol 4 (0.5.0) adds the permanent fault's
# REWRITE exchange.
SUPPORTED_PROTOCOLS = frozenset({1, 2, 3, 4, 5})


def check_ready(rec: Record) -> int:
    """The protocol the driver speaks, or ProtocolError for one this host
    does not."""
    if rec.tag != "READY":
        raise ProtocolError(f"expected READY, got {rec.tag}")
    version = rec.fields.get("protocol")
    if version not in {str(v) for v in SUPPORTED_PROTOCOLS}:
        raise ProtocolError(
            f"driver speaks protocol {version!r}; this core speaks "
            f"{', '.join(str(v) for v in sorted(SUPPORTED_PROTOCOLS))}. "
            f"Install the hfim-sim-ovp release built for this core.")
    return int(version)


@dataclass
class Attempt:
    """Everything one driver run reported, in order."""
    ready: Dict[str, str] = field(default_factory=dict)
    stopped: Optional[Dict[str, str]] = None
    written: Optional[Dict[str, str]] = None
    events: List[Dict[str, str]] = field(default_factory=list)
    end: Optional[Dict[str, str]] = None
    observed: Dict[str, Dict[str, str]] = field(default_factory=dict)
    error: Optional[Dict[str, str]] = None
    order: List[str] = field(default_factory=list)
    log: List[str] = field(default_factory=list)
    returncode: Optional[int] = None
    host_timeout: bool = False
    aborted_reason: Optional[str] = None
    requested_value: Optional[int] = None
    requested_bytes: Optional[str] = None
    bytes_at: Optional[Dict[str, str]] = None   # BYTES (deferred memory address)
    chosen_addr: Optional[int] = None
    rewrites: List[Dict[str, object]] = field(default_factory=list)   # permanent faults
    csr_effect: Optional[str] = None   # CSR faults: none | partial | full

    @property
    def finished(self) -> bool:
        """The driver ended its protocol (DONE) and exited 0."""
        return "DONE" in self.order and self.returncode == 0

    def observed_bytes(self) -> Dict[int, bytes]:
        """address -> bytes the driver read at the end of the run."""
        out = {}
        for o in self.observed.values():
            if o.get("ok") == "1":
                hexs = o.get("bytes", "")
                out[int(o["addr"], 0)] = b"" if hexs == "-" else bytes.fromhex(hexs)
        return out

    def to_evidence(self) -> Dict[str, object]:
        return {
            "protocol": PROTOCOL_VERSION,
            "ready": self.ready, "stopped": self.stopped, "written": self.written,
            "events": self.events, "end": self.end, "observed": self.observed,
            "error": self.error, "order": self.order, "returncode": self.returncode,
            "host_timeout": self.host_timeout, "aborted_reason": self.aborted_reason,
            "requested_value": (f"0x{self.requested_value:016x}"
                                if self.requested_value is not None else None),
            "requested_bytes": self.requested_bytes,
            "bytes_at": self.bytes_at,
            "chosen_addr": (f"0x{self.chosen_addr:x}" if self.chosen_addr is not None else None),
            "rewrites": self.rewrites,
            "csr_effect": self.csr_effect,
        }


WriteValueFn = Callable[[int], int]
"""original register value -> the value to write (fim/core/fault_models.py)."""

AddressFn = Callable[[int], int]
"""live sp at the stop -> the address of a deferred memory fault (raises
ValueError with the reason when there is none)."""


def _where(fault: Dict[str, object]) -> str:
    if "pc" in fault:
        return f"pc=0x{int(fault['pc']):x} hit={int(fault['hit'])}"
    return f"coord={int(fault['coord'])}"


def _persist(fault: Dict[str, object]) -> str:
    return " persist=1" if fault.get("persist") else ""


def _echo(att: "Attempt", fault: Dict[str, object], rec: "Record", before: int) -> bool:
    """For an inverted cell, a REWRITE
    that carries the value the host last wrote, with no instruction retired
    since, reports the driver's own write, not the program's; answering it
    with V ^ mask would undo the fault, so it is kept. (The licensed model
    reports no such write; the guard does not rely on that.)"""
    if not fault.get("invert"):
        return False
    last = next((r for r in reversed(att.rewrites) if r.get("action") == "write"), None)
    if last is not None:
        count, wrote = last["count"], int(str(last["requested"]).replace("0x", "") or "0", 16) \
            if fault.get("target") != "mem" else word_from_bytes(last["requested"], int(fault["size"]))
    elif att.stopped is not None and att.requested_value is not None:
        count, wrote = int(att.stopped.get("count", -1)), int(att.requested_value)
    else:
        return False
    return rec.int("count") == count and before == wrote


def _hart(fault: Dict[str, object]) -> str:
    return f" hart={int(fault['hart'])}" if "hart" in fault else ""


def _watch(fault: Dict[str, object]) -> str:
    """The bytes a permanent memory
    fault watches, as offsets into its word (the driver adds the word's
    effective address, so a deferred address is followed); without the
    field the whole word."""
    if "watch" not in fault:
        return ""
    lo, hi = fault["watch"]
    return f" watch={int(lo)}:{int(hi)}"


def _mem_write(att: "Attempt", fault: Dict[str, object], hexbytes: str,
               write_value: WriteValueFn, send) -> None:
    size = int(fault["size"])
    original = word_from_bytes(hexbytes, size)
    value = int(write_value(original))
    if not 0 <= value < 2 ** (8 * size):
        raise ProtocolError(f"write value {value:#x} does not fit {size} bytes")
    att.requested_value = value
    att.requested_bytes = bytes_from_word(value, size)
    send(f"WRITE bytes={att.requested_bytes}")


def run_attempt(argv: List[str], env: Dict[str, str], cwd: str, timeout: float,
                fault: Optional[Dict[str, object]] = None,
                write_value: Optional[WriteValueFn] = None,
                address_for: Optional[AddressFn] = None,
                on_spawn: Optional[Callable[[subprocess.Popen], None]] = None) -> Attempt:
    """Run one driver process to DONE (or failure) and return what it said.

    `fault` is {"id": ..., "reg": <model name>, "coord": N}; None runs a
    golden. The subprocess is always gone when this returns: killed on host
    timeout, protocol error or any exception.
    """
    att = Attempt()
    fault = dict(fault) if fault is not None else None   # a deferred address is filled in
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    if on_spawn is not None:
        on_spawn(proc)
    deadline = time.monotonic() + timeout
    timer = threading.Timer(timeout, _kill, args=(proc, att))
    timer.daemon = True
    timer.start()

    def send(line: str) -> None:
        assert proc.stdin is not None
        proc.stdin.write(line + "\n")
        proc.stdin.flush()

    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            rec = parse_record(line)
            if rec is None:
                att.log.append(line)
                continue
            att.order.append(rec.tag)
            if rec.tag == "READY":
                version = check_ready(rec)
                att.ready = rec.fields
                if fault is None:
                    send("GOLDEN")
                elif fault.get("target") == "mem" and version < 2:
                    raise ProtocolError(
                        f"memory faults need driver protocol 2 (hfim-sim-ovp >= 0.2.0); "
                        f"this package's driver speaks protocol {version}. Pin "
                        f"simulator: hfim-sim-ovp@0.2.0 for a memory campaign.")
                elif fault.get("persist") and version < 4:
                    raise ProtocolError(
                        f"permanent faults need driver protocol 4 (hfim-sim-ovp >= 0.5.0); "
                        f"this package's driver speaks protocol {version}. Pin "
                        f"simulator: hfim-sim-ovp@0.5.0.")
                elif "hart" in fault and version < 5:
                    raise ProtocolError(
                        f"a fault on a named hart needs driver protocol 5 (hfim-sim-ovp >= "
                        f"0.6.0); this package's driver speaks protocol {version}. Pin "
                        f"simulator: hfim-sim-ovp@0.6.0.")
                elif ("pc" in fault or fault.get("addr") == "deferred") and version < 3:
                    raise ProtocolError(
                        f"breakpoint faults and the live stack need driver protocol 3 "
                        f"(hfim-sim-ovp >= 0.4.0); this package's driver speaks protocol "
                        f"{version}. Pin simulator: hfim-sim-ovp@0.4.0.")
                elif fault.get("target") == "mem":
                    addr = fault["addr"]
                    addr = addr if addr == "deferred" else f"0x{int(addr):x}"
                    send(f"FAULT id={fault['id']} target=mem addr={addr} "
                         f"size={int(fault['size'])} {_where(fault)}{_persist(fault)}"
                         f"{_watch(fault)}{_hart(fault)}")
                else:
                    send(f"FAULT id={fault['id']} target=reg reg={fault['reg']} "
                         f"{_where(fault)}{_persist(fault)}{_hart(fault)}")
            elif rec.tag == "STOPPED":
                att.stopped = rec.fields
                if fault is None or write_value is None:
                    raise ProtocolError("STOPPED in a run that staged no fault")
                if "hart" in fault:
                    # Before any write: a malformed per-hart record is a
                    # protocol error, never a stop to inject into.
                    hart_stop(rec, int(att.ready.get("harts") or 1))
                reason = _stop_problem(rec, fault)
                if reason:
                    att.aborted_reason = reason
                    send("ABORT")
                    continue
                if fault.get("target") == "mem" and fault.get("addr") == "deferred":
                    # The address comes from the live sp at this stop.
                    if address_for is None:
                        raise ProtocolError("deferred memory STOPPED with no address rule")
                    try:
                        chosen = int(address_for(rec.int("sp")))
                    except ValueError as e:
                        att.aborted_reason = f"no live-stack address: {e}"
                        send("ABORT")
                        continue
                    att.chosen_addr = chosen
                    fault["addr"] = chosen
                    send(f"ADDR addr=0x{chosen:x}")
                elif fault.get("target") == "mem":
                    _mem_write(att, fault, rec.fields.get("bytes", ""), write_value, send)
                else:
                    value = int(write_value(rec.int("original")))
                    if not 0 <= value < 2 ** 64:
                        raise ProtocolError(f"write value {value:#x} is not a 64-bit register value")
                    att.requested_value = value
                    send(f"WRITE value=0x{value:016x}")
            elif rec.tag == "BYTES":
                if fault is None or att.chosen_addr is None or write_value is None:
                    raise ProtocolError("BYTES without a deferred memory address")
                wrong = _target_problem(rec, fault, "BYTES")
                if wrong:
                    att.aborted_reason = wrong
                    send("ABORT")
                    continue
                att.bytes_at = rec.fields
                _mem_write(att, fault, rec.fields.get("bytes", ""), write_value, send)
            elif rec.tag == "WRITTEN" and fault is not None and fault.get("csr"):
                # A CSR is WARL: the hart keeps what it keeps. The driver must
                # have written what was sent; the readback is the effect.
                att.written = rec.fields
                reason = _target_problem(rec, fault, "WRITTEN")
                if not reason and rec.int("value") != att.requested_value:
                    reason = (f"the driver wrote {rec.int('value'):#x}, not the requested "
                              f"{att.requested_value:#x}")
                if reason:
                    att.aborted_reason = reason
                    send("ABORT")
                    continue
                back = rec.int("readback")
                original = int(att.stopped["original"], 0)
                att.csr_effect = ("full" if back == att.requested_value else
                                  "none" if back == original else "partial")
                send("RESUME")
            elif rec.tag == "WRITTEN":
                att.written = rec.fields
                reason = _written_problem(rec, fault, att.requested_value, att.requested_bytes)
                if reason:
                    att.aborted_reason = reason
                    send("ABORT")
                else:
                    send("RESUME")
            elif rec.tag == "REWRITE":
                if fault is None or not fault.get("persist") or write_value is None:
                    raise ProtocolError("REWRITE for a fault that is not permanent")
                wrong = _target_problem(rec, fault, "REWRITE")
                if wrong:
                    att.aborted_reason = wrong
                    send("ABORT")
                    continue
                entry = {"n": rec.int("n"), "count": rec.int("count"),
                         "pc": rec.fields.get("pc")}
                if fault.get("target") == "mem":
                    size = int(fault["size"])
                    before = word_from_bytes(rec.fields.get("bytes", ""), size)
                    value = int(write_value(before))
                    if _echo(att, fault, rec, before):
                        value = before
                    entry.update(before=rec.fields.get("bytes"),
                                 requested=bytes_from_word(value, size))
                    if value == before:
                        entry["action"] = "keep"
                        send("KEEP")
                    else:
                        entry["action"] = "write"
                        send(f"WRITE bytes={entry['requested']}")
                else:
                    before = rec.int("value")
                    value = int(write_value(before))
                    if _echo(att, fault, rec, before):
                        value = before
                    entry.update(before=f"0x{before:016x}", requested=f"0x{value:016x}")
                    if value == before:
                        entry["action"] = "keep"
                        send("KEEP")
                    else:
                        entry["action"] = "write"
                        send(f"WRITE value=0x{value:016x}")
                att.rewrites.append(entry)
            elif rec.tag == "REWRITTEN":
                last = att.rewrites[-1] if att.rewrites else None
                if last is None or last.get("action") != "write":
                    raise ProtocolError("REWRITTEN without a WRITE")
                wrong = _target_problem(rec, fault, "REWRITTEN")
                key = "bytes" if fault.get("target") == "mem" else "value"
                wrote = rec.fields.get(key, "").lower()
                back = rec.fields.get("readback", "").lower()
                last.update(written=wrote, readback=back)
                if not wrong and fault.get("target") != "mem":
                    want = int(str(last["requested"]), 0)
                    if int(wrote, 0) != want or int(back, 0) != want:
                        wrong = (f"REWRITTEN wrote {wrote} / read back {back}, "
                                 f"requested {last['requested']}")
                elif not wrong and (wrote != last["requested"] or back != last["requested"]):
                    wrong = (f"REWRITTEN wrote {wrote} / read back {back}, "
                             f"requested {last['requested']}")
                if wrong:
                    att.aborted_reason = wrong
                    send("ABORT")
                else:
                    send("RESUME")
            elif rec.tag == "EVENT":
                att.events.append(rec.fields)
            elif rec.tag == "END":
                att.end = rec.fields
            elif rec.tag == "OBS":
                att.observed[rec.fields.get("name", "")] = rec.fields
            elif rec.tag == "ERROR":
                att.error = rec.fields
            elif rec.tag == "DONE":
                break
            if time.monotonic() > deadline:
                break
    except ProtocolError as e:
        # The records read so far stay with the error: the sidecar keeps
        # what the driver said up to the record the host could not take.
        _kill(proc, None)
        e.attempt = att
        raise
    except Exception:
        _kill(proc, None)
        raise
    finally:
        timer.cancel()
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            att.returncode = proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill(proc, None)
            att.returncode = proc.wait()
    return att


def word_from_bytes(hexstr: str, size: int) -> int:
    """The word a memory fault applies to: the little-endian integer of the
    bytes the guest holds (QEMU path: memory_campaign.py int.from_bytes)."""
    data = bytes.fromhex(hexstr)
    if len(data) != size:
        raise ProtocolError(f"{len(data)} bytes reported for a {size}-byte word")
    return int.from_bytes(data, "little")


def bytes_from_word(value: int, size: int) -> str:
    """The bytes to write for a faulted word: its little-endian encoding."""
    return value.to_bytes(size, "little").hex()


def _target_problem(rec: Record, fault: Dict[str, object], what: str) -> Optional[str]:
    """A STOPPED/WRITTEN record that is not for the staged fault and target."""
    if rec.fields.get("id") != str(fault["id"]):
        return f"{what} for fault {rec.fields.get('id')!r}, staged {fault['id']!r}"
    target = str(fault.get("target") or "reg")
    if rec.fields.get("target", "reg") != target:
        return f"{what} for target {rec.fields.get('target')!r}, staged {target!r}"
    # The written hart is part of the target; the hart that reached pc
    # (stop_hart) is not and may be any hart.
    if "hart" in fault and rec.fields.get("hart") != str(int(fault["hart"])):
        return f"{what} for hart {rec.fields.get('hart')!r}, staged {int(fault['hart'])}"
    if target == "mem":
        if fault.get("addr") == "deferred":
            if rec.fields.get("addr") != "deferred" or rec.int("size") != int(fault["size"]):
                return (f"{what} for memory {rec.fields.get('addr')}/{rec.fields.get('size')}, "
                        f"staged deferred/{int(fault['size'])}")
        elif rec.int("addr") != int(fault["addr"]) or rec.int("size") != int(fault["size"]):
            return (f"{what} for memory {rec.fields.get('addr')}/{rec.fields.get('size')}, "
                    f"staged 0x{int(fault['addr']):x}/{int(fault['size'])}")
    elif rec.fields.get("reg") != str(fault["reg"]):
        return f"{what} for register {rec.fields.get('reg')!r}, staged {fault['reg']!r}"
    return None


def _nonneg(text: object, what: str) -> int:
    s = str(text)
    if not s.isdigit():
        raise ProtocolError(f"malformed {what} {text!r}: not a non-negative decimal integer")
    return int(s)


def hart_stop(rec: Record, harts: int) -> "tuple[int, List[int]]":
    """(stop_hart, per-hart counts) of a protocol-5 STOPPED on a named hart,
    or ProtocolError: `counts` has exactly the harts READY announced, each a
    non-negative integer, summing to `count`; stop_hart is one of them."""
    if harts < 2:
        raise ProtocolError(f"a STOPPED on a named hart from a driver that announced harts={harts}")
    raw = rec.fields.get("counts")
    if raw is None:
        raise ProtocolError("STOPPED on a named hart without counts")
    parts = str(raw).split(",")
    if len(parts) != harts:
        raise ProtocolError(f"malformed counts {raw!r}: {len(parts)} components for {harts} harts")
    counts = [_nonneg(p, "counts component") for p in parts]
    total = _nonneg(rec.fields.get("count"), "count")
    if sum(counts) != total:
        raise ProtocolError(f"malformed counts {raw!r}: sum {sum(counts)} is not count {total}")
    stop_hart = _nonneg(rec.fields.get("stop_hart"), "stop_hart")
    if stop_hart >= harts:
        raise ProtocolError(f"malformed stop_hart {stop_hart}: the driver announced {harts} harts")
    _nonneg(rec.fields.get("hart"), "hart")
    return stop_hart, counts


def _stop_problem(rec: Record, fault: Dict[str, object]) -> Optional[str]:
    """Why a STOPPED record must not be injected into, or None."""
    wrong = _target_problem(rec, fault, "stopped")
    if wrong:
        return wrong
    if "pc" in fault:
        # The stop is at the staged address, on the staged execution.
        pc, hit = int(fault["pc"]), int(fault["hit"])
        if rec.int("pc_target") != pc or rec.int("hit") != hit:
            return (f"stopped for pc_target {rec.fields.get('pc_target')} hit "
                    f"{rec.fields.get('hit')}; staged 0x{pc:x} hit {hit}")
        if rec.int("pc") != pc:
            return f"stopped at pc {rec.fields.get('pc')}, not at the staged 0x{pc:x}"
        return None
    coord = int(fault["coord"])
    if "hart" in fault:
        # N is the staged hart's own count, so the
        # stop is that hart's, N-1 retired by it (count is the harts' sum).
        hart = int(fault["hart"])
        counts = str(rec.fields.get("counts", "")).split(",")
        stop_hart, counts = hart_stop(rec, len(counts))   # shape checked again, strictly
        if stop_hart != hart:
            return (f"stopped on hart {stop_hart}; coordinate {coord} is hart {hart}'s own count")
        if hart >= len(counts) or counts[hart] != coord - 1:
            got = counts[hart] if hart < len(counts) else "?"
            return (f"hart {hart} stopped after {got} of its instructions; coordinate {coord} "
                    f"needs {coord - 1} (missed breakpoint)")
        return None
    # Stop before instruction N executes, i.e. N-1 instructions retired.
    if rec.int("count") != coord - 1:
        return (f"stopped after {rec.int('count')} instructions; coordinate {coord} "
                f"needs {coord - 1} (missed breakpoint)")
    return None


def _written_problem(rec: Record, fault: Optional[Dict[str, object]],
                     requested: Optional[int],
                     requested_bytes: Optional[str] = None) -> Optional[str]:
    """Why a WRITTEN record must not be resumed from, or None: it must be
    for the staged fault and target, and both what the driver says it wrote
    and the readback must be what the host sent."""
    if fault is None or requested is None:
        return "WRITTEN before the host sent a WRITE"
    wrong = _target_problem(rec, fault, "WRITTEN")
    if wrong:
        return wrong
    if fault.get("target") == "mem":
        wrote, back = rec.fields.get("bytes", "").lower(), rec.fields.get("readback", "").lower()
        if wrote != requested_bytes:
            return f"the driver wrote bytes {wrote}, not the requested {requested_bytes}"
        if back != requested_bytes:
            return (f"readback differs from the written value: read bytes {back}, "
                    f"requested {requested_bytes}")
        return None
    if rec.int("value") != requested:
        return (f"the driver wrote {rec.int('value'):#x}, not the requested "
                f"{requested:#x}")
    if rec.int("readback") != requested:
        return (f"readback differs from the written value: read {rec.int('readback'):#x}, "
                f"requested {requested:#x}")
    return None


def _kill(proc: subprocess.Popen, att: Optional[Attempt]) -> None:
    if att is not None:
        att.host_timeout = True
    try:
        proc.kill()
    except OSError:
        pass


__all__ = ["PROTOCOL_VERSION", "MODEL_INT_NAMES", "MODEL_FP_NAMES", "MODEL_REG_NAMES",
           "SUPPORTED_PROTOCOLS", "ProtocolError", "Record", "Attempt", "AddressFn",
           "parse_record", "check_ready", "run_attempt"]
