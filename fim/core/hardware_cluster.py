# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A cluster of harts reached through one GDB connection per hart.

Some boards are debugged with every hart as its own target, each with its
own GDB port, and no halt group in the probe server (a multicore SoC
whose vendor probe server leaves its SMP grouping off).
The hardware backend still sees a cluster: ClusterSession has the calls of
one GdbSession, and does the group halt itself:

- resume sends the continue to every hart, then reads every answer, so the
  harts start within one round of writes of each other;
- a stop is the first hart that reports one; the others are then halted
  by the probe server, by name (hardware.debug.halt_command), sent through
  the stopped hart's connection, every request out before any wait. A
  hart that stopped on its own in the meantime keeps its own report:
  every connection has its own stop records, so two harts stopping
  together cannot lose one (the failure measured behind a probe server's
  halt group). A GDB interrupt is not used for this: sent as
  the hart stops on its own, it crosses that stop, and on the rig the
  probe server then refused that hart's next breakpoint. The probe
  server's halt of a halted hart is a no-op. Only when no hart has
  stopped yet (a time trigger) does one hart get a GDB interrupt first;
- breakpoints go to every hart. They have to be hardware triggers: a
  software breakpoint is an instruction written to shared memory, and a
  second GDB would save the first one's breakpoint as the original
  instruction and put it back on removal;
- a hart sitting on a breakpoint is moved off it with the probe server's
  hardware single step (hardware.debug.step) before the cluster resumes.
  Left to GDB, the step-over is a software single step on RISC-V: a
  breakpoint instruction written at the next address, in shared memory,
  where every other hart running that code stops on it (measured on the
  rig: all four harts at the PC+2 with a SIGTRAP no GDB had asked for).

Memory is shared: load, memory access and monitor commands go through the
first connection. Thread ids are the board's (hardware.debug.threads), one
per connection, in port order.
"""

from __future__ import annotations

import time
from typing import Any, Callable, List, Optional, Sequence, Tuple

# How long one look at one connection waits for a stop report while the
# cluster runs; a round over every connection is this times the harts.
POLL_SLICE_S = 0.005


class ClusterSession:
    def __init__(self, harts: Sequence[Any], threads: Sequence[int],
                 step_command: str, probe_targets: Sequence[str], halt_command: str,
                 clock: Callable[[], float] = time.monotonic):
        if not len(harts) == len(threads) == len(probe_targets):
            raise ValueError(f"{len(harts)} connections for {len(threads)} threads "
                             f"and {len(probe_targets)} probe targets")
        self._harts = list(harts)
        self._threads = list(threads)
        self._step_command = step_command
        self._probe_targets = list(probe_targets)
        self._halt_command = halt_command
        self._breakpoints: set = set()
        self._clock = clock
        self._current = 0
        # From the first hart's stop to the last hart halted, for the report.
        self.halt_spread_s = 0.0

    @property
    def _control(self) -> Any:
        return self._harts[0]

    @property
    def _selected(self) -> Any:
        return self._harts[self._current]

    # connection --------------------------------------------------------

    @property
    def link_lost(self) -> Optional[str]:
        """Why the first hart whose connection is gone lost it, None while
        every hart has its own."""
        for tid, h in zip(self._threads, self._harts):
            lost = getattr(h, "link_lost", None)
            if lost:
                return f"hart {tid}: {lost}"
        return None

    def connect(self) -> None:
        for h in self._harts:
            h.connect()

    def disconnect(self) -> None:
        for h in self._harts:
            h.disconnect()

    def monitor(self, command: str) -> str:
        out = self._control.monitor(command)
        # A probe-server command (a reset) changes every hart behind the
        # other connections' backs; their GDBs must read the target again.
        self.refresh()
        return out

    def load(self) -> None:
        self._control.load()

    # threads -----------------------------------------------------------

    def threads(self) -> List[Tuple[int, str, Optional[int]]]:
        return [(tid, *self._own_thread(i)) for i, tid in enumerate(self._threads)]

    def _own_thread(self, i: int) -> Tuple[str, Optional[int]]:
        """(state, pc) of hart i's one thread. An answer with no thread is a
        failed read, not a hart elsewhere: taken as "not at the PC", a hart
        on the breakpoint would go uncounted and unstepped, and GDB would
        step it over in software. Asked again once, then a run error."""
        for _ in range(2):
            own = self._harts[i].threads()
            if own:
                return own[0][1], own[0][2]
        from fim.core.hardware_simulator import HardwareRunError
        raise HardwareRunError(f"hart {self._threads[i]}: GDB reported no thread state")

    def select_thread(self, tid: int) -> None:
        try:
            self._current = self._threads.index(int(tid))
        except ValueError:
            raise ValueError(f"no hart with thread id {tid} (threads {self._threads})") from None

    def refresh(self) -> None:
        for h in self._harts:
            h.refresh()

    # registers and memory ------------------------------------------------

    def read_register(self, name: str) -> int:
        return self._selected.read_register(name)

    def write_register(self, name: str, value: int) -> None:
        self._selected.write_register(name, value)

    def write_csr(self, name: str, value: int) -> None:
        self._selected.write_csr(name, value)

    def register_bits(self) -> int:
        return self._selected.register_bits()

    def read_memory(self, address: int, size: int) -> bytes:
        return self._control.read_memory(address, size)

    def write_memory(self, address: int, value: int, size: int) -> None:
        self._control.write_memory(address, value, size)

    def exit_code_at(self, address: int) -> Optional[int]:
        for h in self._harts:
            code = h.exit_code_at(address)
            if code is not None:
                return code
        return None

    # breakpoints -----------------------------------------------------------

    def set_breakpoint(self, address: int, ignore_count: int = 0) -> int:
        ids = [h.set_breakpoint(address, ignore_count) for h in self._harts]
        self._breakpoints.add(int(address))
        return ids[0]

    def delete_breakpoints(self) -> None:
        for h in self._harts:
            h.delete_breakpoints()
        self._breakpoints.clear()

    def _step_off_breakpoints(self) -> None:
        """Move every hart that sits on a breakpoint one instruction on,
        in hardware, so no GDB steps over it in software."""
        if not self._breakpoints:
            return
        for i, (tid, h) in enumerate(zip(self._threads, self._harts)):
            at = self._own_thread(i)[1]
            if at not in self._breakpoints:
                continue
            h.monitor(self._step_command)
            h.refresh()
            if self._own_thread(i)[1] == at:
                from fim.core.hardware_simulator import HardwareRunError
                raise HardwareRunError(
                    f"hart {tid} did not move off the breakpoint at {at:#x} with "
                    f"monitor {self._step_command!r} (hardware.debug.step)")

    # run control -------------------------------------------------------------

    def resume(self) -> float:
        """Resume every hart; the time the first continue went out."""
        self._step_off_breakpoints()
        sent = [h.send_resume() for h in self._harts]
        for h, (_, pending) in zip(self._harts, sent):
            h.confirm_resume(pending)
        return sent[0][0]

    def wait_stop(self, timeout: float) -> Optional[str]:
        """The first hart's stop reason, with the whole cluster halted;
        None when no hart stops within `timeout`."""
        deadline = self._clock() + timeout
        while True:
            for i, h in enumerate(self._harts):
                reason = h.wait_stop(POLL_SLICE_S)
                if reason is not None:
                    self._halt_all(first=i, t_first=self._clock())
                    return reason
            if self._clock() >= deadline:
                return None

    def interrupt(self, timeout: float = 5.0) -> str:
        own = self._halt_all(first=None, t_first=self._clock(), timeout=timeout)
        return own or "interrupted"

    def _halt_all(self, first: Optional[int], t_first: float,
                  timeout: float = 5.0) -> Optional[str]:
        """Halt every hart but `first` (already stopped) through the probe
        server, from `first`'s connection: every request out before any
        wait. With no hart stopped yet, the first one is interrupted
        through GDB. Returns the reason a hart had stopped for on its own,
        if one had."""
        own: Optional[str] = None
        if first is None:
            first = 0
            own = self._harts[0].request_halt(timeout)
            if own is None:
                self._harts[0].await_halt(timeout)
        # One command line for all of them: one round trip on the link.
        relay = self._harts[first]
        relay.monitor("; ".join(self._halt_command.replace("{target}", self._probe_targets[i])
                                for i in range(len(self._harts)) if i != first))
        for i, h in enumerate(self._harts):
            if i == first:
                continue
            reason = h.wait_stop(timeout)
            if reason is None:
                from fim.core.hardware_simulator import HardwareRunError
                raise HardwareRunError(
                    f"hart {self._threads[i]} reported no stop within {timeout:g}s of "
                    f"its halt ({self._halt_command.replace('{target}', self._probe_targets[i])})")
            if own is None and reason not in ("signal-received",):
                own = reason
        self.halt_spread_s = self._clock() - t_first
        return own
