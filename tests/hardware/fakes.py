# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline stand-ins for a board behind a GDB server.

`write_elf` writes a minimal RISC-V ELF with fim_init, fim_exit and one
observable (`result`), so the ELF parser and the observable capture run
for real. `FakeBoard` plays a 4-hart board with program time, breakpoints,
a reset, and fixed reactions to faults:

    register t6  -> masked
    register sp  -> crash (stops with a signal)
    register ra  -> hang (never reaches fim_exit)
    register a0  -> fim_exit(1)
    memory result -> the observable differs (SDC)
"""

from __future__ import annotations

import struct
from typing import Dict, List, Optional, Tuple

TEXT = 0x80000000
FIM_INIT = TEXT + 0x10
FIM_EXIT = TEXT + 0x20
LOOP = TEXT + 0x40          # a PC hit loop_hits times inside the window
RESULT = 0x80001000
RESULT_VALUE = 42
RESET_PC = 0x20220000


def write_elf(path: str) -> str:
    """A loadable-looking ELF64 RISC-V file with three global symbols."""
    shstr = b"\0.text\0.data\0.symtab\0.strtab\0.shstrtab\0"
    names = {n: shstr.index(n.encode()) for n in (".text", ".data", ".symtab", ".strtab", ".shstrtab")}
    strtab = b"\0fim_init\0fim_exit\0result\0"
    sname = {n: strtab.index(n.encode()) for n in ("fim_init", "fim_exit", "result")}
    text = b"\x13\x00\x00\x00" * 16          # nop x16
    data = struct.pack("<Q", RESULT_VALUE) + b"\0" * 56

    def sym(name, value, size, info, shndx):
        return struct.pack("<IBBHQQ", name, info, 0, shndx, value, size)
    STB_GLOBAL, STT_FUNC, STT_OBJECT = 1, 2, 1
    symtab = (b"\0" * 24
              + sym(sname["fim_init"], FIM_INIT, 4, (STB_GLOBAL << 4) | STT_FUNC, 1)
              + sym(sname["fim_exit"], FIM_EXIT, 4, (STB_GLOBAL << 4) | STT_FUNC, 1)
              + sym(sname["result"], RESULT, 8, (STB_GLOBAL << 4) | STT_OBJECT, 2))

    off = 64
    blobs = []
    for blob in (text, data, symtab, strtab, shstr):
        blobs.append((off, blob))
        off += len(blob)
        off = (off + 7) & ~7
    shoff = off

    def sh(name, typ, flags, addr, o, size, link=0, info=0, align=1, entsize=0):
        return struct.pack("<IIQQQQIIQQ", name, typ, flags, addr, o, size, link, info, align, entsize)
    (to, tb), (do, db), (so, sb), (stro, strb), (sho, shb) = blobs
    sections = (b"\0" * 64
                + sh(names[".text"], 1, 0x6, TEXT, to, len(tb), align=4)
                + sh(names[".data"], 1, 0x3, RESULT, do, len(db), align=8)
                + sh(names[".symtab"], 2, 0, 0, so, len(sb), link=4, info=1, align=8, entsize=24)
                + sh(names[".strtab"], 3, 0, 0, stro, len(strb))
                + sh(names[".shstrtab"], 3, 0, 0, sho, len(shb)))
    ident = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\0" * 8
    header = ident + struct.pack("<HHIQQQIHHHHHH", 2, 243, 1, TEXT, 0, shoff, 0,
                                 64, 56, 0, 64, 6, 5)
    out = bytearray(header)
    for o, blob in blobs:
        out += b"\0" * (o - len(out)) + blob
    out += b"\0" * (shoff - len(out)) + sections
    with open(path, "wb") as fh:
        fh.write(bytes(out))
    return path


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class GdbFail(RuntimeError):
    pass


class FakeBoard:
    """A 4-hart board in program time, driven like a GDB session."""

    def __init__(self, clock: FakeClock, threads=(1, 2, 3, 4), boot=0.5, window=2.0,
                 rate=1000.0, soft_failures=0, straggler=False, fast_finish=False,
                 latency=0.0, loop_hits=5, counter="minstret", counter_bits=64,
                 counter_offset=0, halted_rate=0.0, harts_at_loop=1):
        self.clock = clock
        self.tids = list(threads)
        self.boot, self.window, self.rate = boot, window, rate
        self.soft_failures = soft_failures
        self.fail_soft_until_hard = False
        self.straggler = straggler          # thread 4 keeps running after a halt
        self.fast_finish = fast_finish      # the program ends right after fim_init
        self.latency = latency              # the host learns of a stop this late
        self.loop_hits = loop_hits
        self.harts_at_loop = harts_at_loop  # harts sitting at LOOP in one stop there
        self.counter, self.counter_bits, self.counter_offset = counter, counter_bits, counter_offset
        self.halted_rate = halted_rate      # counts per host second while halted
        self._t_reset = clock()
        self.csr_writes: List[Tuple[int, str, int]] = []
        self.bp_numbers: Dict[int, int] = {}
        self.bp_hits: Dict[int, int] = {}
        self.p = 0.0                        # program time since reset
        self.running = False
        self._t_ref = clock()
        self._seen_after = 0.0
        self._reason: Optional[str] = None
        self.connected = False
        self.reconnects = 0
        self.hard_done = False
        self.bps: Dict[int, int] = {}        # addr -> hits still to ignore
        self.mem: Dict[int, int] = {RESULT: 0}
        self.regs: Dict[int, Dict[str, int]] = {t: {} for t in self.tids}
        self.pcs: Dict[int, Optional[int]] = {t: RESET_PC for t in self.tids}
        self.current = self.tids[0]
        self.effect: Optional[str] = None
        self.exit_code = 0
        self.fault_exit_code = 1            # fim_exit's argument after a fault on a0
        self.golden_exit_code = 0           # and with no such fault
        self.writes: List[Tuple[str, object, int]] = []
        self.log: List[str] = []
        self.halt_spread_s = 0.0

    # session API -------------------------------------------------------
    def connect(self) -> None:
        if self.connected is False and self.log and self.fail_soft_until_hard:
            self.hard_done = True
        self.connected = True
        self.reconnects += 1
        self.log.append("connect")

    def disconnect(self) -> None:
        self.connected = False
        self.log.append("disconnect")

    def monitor(self, command: str) -> str:
        self.log.append(f"monitor {command}")
        if command == "reset halt":
            if self.fail_soft_until_hard and not self.hard_done:
                raise GdbFail("target not halted")
            if self.soft_failures > 0:
                self.soft_failures -= 1
                raise GdbFail("target not halted")
            self.p = 0.0
            self._t_reset = self.clock()
            self.running = False
            self.effect = None
            self.exit_code = 0
            self.pcs = {t: RESET_PC for t in self.tids}
            self.regs = {t: {} for t in self.tids}
        return ""

    def load(self) -> None:
        self.log.append("load")
        self.mem[RESULT] = RESULT_VALUE

    # time ----------------------------------------------------------
    # The board runs on the host clock, as a real one does: program time
    # advances while it runs whether or not anyone asks. A stop is real at
    # once but reaches the host `latency` seconds later.

    def _next_event(self, consume_until=None):
        """The next event that stops the board. Breakpoint hits with an
        ignore count left are counted and passed; with consume_until, those
        before that program time are consumed for real."""
        ignore = dict(self.bps)
        for at, addr, reason in sorted(self._events()):
            if at <= self.p or not (addr in self.bps or reason == "signal-received"):
                continue
            if addr in ignore and ignore[addr] > 0:
                ignore[addr] -= 1
                if consume_until is not None and at <= consume_until:
                    self.bps[addr] -= 1
                    self.bp_hits[addr] = self.bp_hits.get(addr, 0) + 1
                continue
            return at, addr, reason
        return None

    def _sync(self) -> None:
        if not self.running:
            return
        target = self.p + (self.clock() - self._t_ref)
        nxt = self._next_event()
        if nxt is not None and nxt[0] <= target:
            self._next_event(consume_until=nxt[0])
            self.bp_hits[nxt[1]] = self.bp_hits.get(nxt[1], 0) + 1
            host_at = self._t_ref + (nxt[0] - self.p)
            self.p = nxt[0]
            self.running = False
            self._stop_at(nxt)
            self._reason = nxt[2]
            self._seen_after = host_at + self.latency
        else:
            self._next_event(consume_until=target)
            self.p = target
            self._t_ref = self.clock()

    def _visible_stop(self) -> bool:
        return not self.running and self.clock() >= self._seen_after

    def threads(self):
        self._sync()
        out = []
        for t in self.tids:
            running = (not self._visible_stop()) or (
                self.straggler and t == self.tids[-1] and self.p > self.boot + 0.01)
            out.append((t, "running" if running else "stopped", None if running else self.pcs[t]))
        return out

    def select_thread(self, tid: int) -> None:
        self.current = tid

    def read_register(self, name: str) -> int:
        self._sync()
        if name == "pc":
            return self.pcs[self.current] or 0
        if name == self.counter:
            # Program time p advances 1:1 with the host clock while running,
            # so the rest of the time since reset was spent halted.
            halted = max(0.0, (self.clock() - self._t_reset) - self.p)
            value = self.counter_offset + int(self.rate * self.p + self.halted_rate * halted)
            return value % (1 << self.counter_bits)
        if name in ("minstret", "mcycle"):
            raise GdbFail(f"register {name} not found")
        return self.regs[self.current].get(name, 0x1000 + self.current)

    def write_register(self, name: str, value: int) -> None:
        if name == "pc":
            self.pcs[self.current] = value
            return
        old = self.read_register(name)
        self.regs[self.current][name] = value
        if self.p > self.boot:
            self.writes.append(("register", name, value))
            self.effect = {"t6": "masked", "sp": "crash", "ra": "hang", "a0": "exit1"}.get(name, "masked")
            del old

    def write_csr(self, name: str, value: int) -> None:
        self.csr_writes.append((self.current, name, value))

    def read_memory(self, address: int, size: int) -> bytes:
        return int(self.mem.get(address, 0)).to_bytes(size, "little")

    def write_memory(self, address: int, value: int, size: int) -> None:
        self.mem[address] = value
        if self.p > self.boot:
            self.writes.append(("memory", address, value))
            self.effect = "sdc" if address == RESULT else "masked"

    def set_breakpoint(self, address: int, ignore_count: int = 0) -> int:
        self.bps[address] = ignore_count
        self.bp_hits[address] = 0
        number = len(self.bp_numbers) + 1
        self.bp_numbers[number] = address
        return number

    def delete_breakpoints(self) -> None:
        self.bps = {}

    def breakpoint_hits(self, number: int) -> int:
        return self.bp_hits.get(self.bp_numbers[number], 0)

    def resume(self) -> float:
        self._sync()
        self.running = True
        self._t_ref = self.clock()
        self._reason = None
        return self._t_ref

    def register_bits(self) -> int:
        return 64

    def refresh(self) -> None:
        self.refreshes = getattr(self, "refreshes", 0) + 1

    def _events(self):
        ev = [(self.boot, FIM_INIT, "breakpoint-hit")]
        span = 0.05 if self.fast_finish else self.window
        ev += [(self.boot + span * (i + 1) / (self.loop_hits + 1), LOOP, "breakpoint-hit")
               for i in range(self.loop_hits)]
        end = self.boot + (0.05 if self.fast_finish else self.window)
        if self.effect == "crash":
            ev.append((self.p + 0.1, 0xDEAD, "signal-received"))
        elif self.effect != "hang":
            ev.append((end, FIM_EXIT, "breakpoint-hit"))
        return ev

    def wait_stop(self, timeout: float) -> Optional[str]:
        deadline = self.clock() + timeout
        while True:
            self._sync()
            if self._visible_stop():
                return self._reason or "stopped"
            if self.clock() >= deadline:
                return None
            if self.running:
                nxt = self._next_event()
                wake = (self._t_ref + (nxt[0] - self.p) + self.latency) if nxt else deadline
            else:
                wake = self._seen_after
            self.clock.sleep(max(1e-6, min(deadline, wake) - self.clock()))

    def _stop_at(self, nxt) -> None:
        for t in self.tids:
            self.pcs[t] = TEXT + 0x100 + t
        self.pcs[self.tids[0]] = nxt[1]
        if nxt[1] == LOOP:
            for t in self.tids[:self.harts_at_loop]:
                self.pcs[t] = LOOP
        if nxt[1] == FIM_EXIT:
            self.regs[self.tids[0]]["a0"] = (
                self.fault_exit_code if self.effect == "exit1" else self.golden_exit_code)

    def interrupt(self, timeout: float = 5.0) -> str:
        self._sync()
        if self.running:
            self.running = False
            for t in self.tids:
                self.pcs[t] = TEXT + 0x80 + t
        self._seen_after = self.clock()
        return "signal-received"

    def exit_code_at(self, address: int) -> Optional[int]:
        for t, state, pc in self.threads():
            if state == "stopped" and pc == address:
                return self.regs[t].get("a0", 0)
        return None


BOARD_YAML = """
cpu:
  cores: 5
  clusters: 2
  harts:
    - {hart: 0, core: E51, cluster: 0}
    - {hart: 1, core: U54_1, cluster: 1}
    - {hart: 2, core: U54_2, cluster: 1}
    - {hart: 3, core: U54_3, cluster: 1}
    - {hart: 4, core: U54_4, cluster: 1}
hardware:
  station: test-station
  debug:
    host: 127.0.0.1
    port: 3333
    cluster: 1
    threads: [1, 2, 3, 4]
    boot_timeout: 5
  probe:
    managed: false
  load: {method: gdb_load}
  reset:
    soft: {method: gdb, run: "reset halt"}
    hard: {method: command, run: "true", settle_seconds: 1}
  console: {kind: none}
  golden_repeats: 3
"""
