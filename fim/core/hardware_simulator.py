# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""HardwareSimulatorController: fault injection on a physical board.

The board sits behind a GDB server (a probe server package, or
any other GDB stub). One run is:

    reset ladder -> load -> every thread of the cluster at the entry
    -> run to fim_init -> trigger (a time after fim_init, drawn from the
    golden window) -> halt -> check every thread is stopped -> write the fault
    on the target hart -> resume -> run to fim_exit or timeout
    -> exit code, observables, console text

The campaign stages the fault first (inject_register_fault /
inject_memory_fault) and then calls continue_and_wait, the same order the
gem5 backend uses, so the campaign loop is shared.

Everything specific to a board is in board.yaml's `hardware:` section
(fim/core/hardware_spec.py) and in the probe package manifest. This
module names no board, probe, vendor, loader or framework.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from fim.analysis.classifier import fim_exit_is_crash
from fim.core.fault_models import (
    FaultWidthError, apply_fault_mask, check_fault_mask, memory_fault_width,
)
from fim.core.gdb_controller import GDBError
from fim.core.hardware_spec import HardwareSpec, hardware_spec
from fim.core.hardware_window import Probe, RunMeasure, RunWindow, run_window, summarize
from fim.core.hardware_station import (
    Console, ProbeServer, StationError, StationLock, make_console, run_reset_step,
)
from fim.core.simulator_controller import (
    CampaignStopped, GoldenResult, InjectionRun, SimulatorController,
)
from fim.utils.logger import get_logger

logger = get_logger(__name__)

# The targets a debug interface can reach. Caches, TLBs and the other
# micro-architectural targets are not visible through it.
HARDWARE_TARGETS = ("register", "memory")


class HardwareRunError(RuntimeError):
    """A run could not reach the point where the fault is written, or could
    not be read to its end."""


class LinkLost(HardwareRunError):
    """The debug link or the console went away, so nothing says how the
    program behaved."""

    def __init__(self, what: str, detail: str):
        super().__init__(f"the {what} was lost ({detail})")
        self.what, self.detail = what, detail


# ----------------------------------------------------------------------
# GDB session
# ----------------------------------------------------------------------

class GdbSession:
    """The GDB calls the hardware backend makes, on top of GDBController.

    Time comes from `clock` and waits from `sleep`, the same ones the
    controller uses, so a timestamp the session returns (resume) can be
    compared with the controller's. Tests replace the whole session with a
    scripted fake of the same shape.
    """

    def __init__(self, gdb_binary: str, host: str, port: int, elf_path: str,
                 arch: str = "riscv64", timeout: float = 10.0,
                 hardware_breakpoints: bool = True,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 controller: Any = None, xlen: Optional[int] = None):
        from fim.core.gdb_controller import GDBController
        self.elf_path = elf_path
        self.hardware_breakpoints = hardware_breakpoints
        self._clock, self._sleep = clock, sleep
        # The probe server halts the whole cluster at once (halt group).
        self.halt_spread_s = 0.0
        # A halt request sent while the target stopped on its own (a
        # breakpoint) is answered by that stop; the interrupt itself stays
        # pending and stops the target again right after the next resume.
        self._interrupt_pending = False
        self._held: Optional[Dict[str, Any]] = None
        # `controller` replaces the GDBController (tests script GDB's answers).
        self._gdb = controller or GDBController(gdb_binary=gdb_binary, host=host, port=port,
                                                timeout=timeout, arch=arch, xlen=xlen,
                                                mi_async=True)

    def connect(self) -> None:
        # A stop or an interrupt left over belongs to the old connection.
        self._interrupt_pending, self._held = False, None
        self._gdb.clear_stop_events()
        self._gdb.connect(self.elf_path)

    @property
    def link_lost(self) -> Optional[str]:
        """Why GDB has no target any more, None while it has one."""
        return getattr(self._gdb, "link_lost", None)

    def disconnect(self) -> None:
        try:
            self._gdb.disconnect_without_detach()
        except Exception:
            pass

    def monitor(self, command: str) -> str:
        return self._gdb.monitor(command)

    def load(self) -> None:
        self._gdb.load_program()

    def threads(self) -> List[Tuple[int, str, Optional[int]]]:
        return self._gdb.threads()

    def select_thread(self, tid: int) -> None:
        self._gdb.select_thread(tid)

    def refresh(self) -> None:
        """Read registers from the target from here on, not from GDB's
        cache. Called once per observation of a halted cluster."""
        self._gdb.flush_register_cache()

    def read_register(self, name: str) -> int:
        if self._gdb.is_core_register(name):
            return self._gdb.read_register(name)
        return self._gdb.read_csr(name)

    def write_register(self, name: str, value: int) -> None:
        self._gdb.write_register(name, value)

    def write_csr(self, name: str, value: int) -> None:
        self._gdb.write_csr(name, value)

    def register_bits(self) -> int:
        return self._gdb.register_bits()

    def read_memory(self, address: int, size: int) -> bytes:
        return self._gdb.read_memory(address, size)

    def write_memory(self, address: int, value: int, size: int) -> None:
        self._gdb.write_memory(address, value, size)

    def set_breakpoint(self, address: int, ignore_count: int = 0) -> int:
        return self._gdb.set_breakpoint(address, ignore_count=ignore_count,
                                        hardware=self.hardware_breakpoints)

    def delete_breakpoints(self) -> None:
        self._gdb.delete_all_breakpoints()

    # Stops come from GDB's *stopped records (GDBController keeps every one
    # it reads, whatever command it came with). The thread list is read
    # only while the target is stopped: asking for it while the cluster
    # runs makes GDB query the probe server mid-run, and behind a halt
    # group that list changes as harts change state.

    def resume(self) -> float:
        """Resume and return the time the continue went out. GDB's answer
        to the continue says whether the target resumed."""
        sent, pending = self.send_resume()
        self.confirm_resume(pending)
        return sent

    # resume and interrupt in two halves, so a cluster of one connection
    # per hart (fim/core/hardware_cluster.py) sends to every hart before
    # it waits on any.
    #
    # A halt request can cross a stop the target makes on its own (it
    # reaches a breakpoint as the interrupt goes out): GDB answers the
    # request with that stop, and the interrupt stays pending in the probe
    # server, which stops the target again right after the next continue.
    # The session tracks that and resumes past the leftover, so a resume
    # returns with the target running and no interrupt on its way.

    # How long a resume waits for a pending interrupt's leftover stop.
    LEFTOVER_WAIT_S = 1.0

    def send_resume(self) -> Tuple[float, Any]:
        """Send the continue; return when it went out and what to confirm."""
        self._gdb.clear_stop_events()
        self._held = None
        sent = self._clock()
        return sent, self._gdb.send_continue()

    def confirm_resume(self, pending: Any) -> None:
        from fim.core.gdb_controller import GDBError
        try:
            self._gdb.confirm_continue(pending)
        except GDBError as e:
            raise HardwareRunError(
                f"the target did not resume ({e}); check that the breakpoint kind "
                "(hardware.debug.breakpoints) is one this target supports") from e
        if self._interrupt_pending:
            event = self._take(self.LEFTOVER_WAIT_S)
            if event is None:
                # The probe server dropped it (a reset clears it on some).
                self._interrupt_pending = False
            elif _is_interrupt(event):
                self._interrupt_pending = False
                self.confirm_resume(self.send_resume()[1])
            else:
                # A real stop came first: keep it for the next read; the
                # leftover is still dealt with there.
                self._held = event

    def _take(self, timeout: float) -> Optional[Dict[str, Any]]:
        if self._held is not None:
            event, self._held = self._held, None
            return event
        return self._gdb.take_stop(timeout)

    def wait_stop(self, timeout: float) -> Optional[str]:
        """The next stop's reason, None when none comes within `timeout`.
        The leftover of a crossed halt request is not a stop of the run:
        the target is resumed past it."""
        deadline = self._clock() + timeout
        while True:
            event = self._take(max(0.0, deadline - self._clock()))
            if event is None:
                return None
            if self._interrupt_pending and _is_interrupt(event):
                self._interrupt_pending = False
                self._gdb.clear_stop_events()
                self._gdb.confirm_continue(self._gdb.send_continue())
                continue
            return str(event.get("reason") or "stopped")

    def request_halt(self, timeout: float = 5.0) -> Optional[str]:
        """Ask the target to stop. Returns the reason when it had already
        stopped on its own (a stop report was waiting), else None and the
        caller waits with await_halt."""
        event = self._take(0)
        if event is not None:
            if self._interrupt_pending and _is_interrupt(event):
                self._interrupt_pending = False
            return str(event.get("reason") or "stopped")
        # Nothing waits here: the answer comes back as a stop, read by await_halt.
        self._gdb.send_interrupt()
        return None

    def await_halt(self, timeout: float = 5.0) -> str:
        event = self._take(timeout)
        if event is None:
            raise HardwareRunError(f"halt request not honoured within {timeout:g}s")
        if not _is_interrupt(event):
            # Answered by a stop of its own: the interrupt is still pending.
            self._interrupt_pending = True
        return "interrupted"

    def interrupt(self, timeout: float = 5.0) -> str:
        return self.request_halt(timeout) or self.await_halt(timeout)

    def exit_code_at(self, address: int) -> Optional[int]:
        return self._gdb.exit_code_at(address)


def _is_interrupt(event: Dict[str, Any]) -> bool:
    """A stop that answers an interrupt (GDB reports it as SIGINT)."""
    return event.get("reason") == "signal-received" and event.get("signal-name") in (None, "SIGINT")


# Factories, replaced in tests.
SessionFactory = Callable[..., Any]


def _default_session(spec: HardwareSpec, config: Dict[str, Any], elf_path: str,
                     clock: Callable[[], float] = time.monotonic,
                     sleep: Callable[[float], None] = time.sleep) -> Any:
    from fim.core.hardware_view import hardware_view
    view = hardware_view(config)

    def connection(port: int) -> GdbSession:
        return GdbSession(view.gdb_path, spec.host, port, elf_path,
                          arch=view.arch or "riscv64", xlen=view.xlen,
                          hardware_breakpoints=spec.breakpoints == "hardware",
                          clock=clock, sleep=sleep)
    if spec.ports:
        from fim.core.hardware_cluster import ClusterSession
        return ClusterSession([connection(p) for p in spec.ports], spec.threads,
                              step_command=spec.step_command or "",
                              probe_targets=spec.probe_targets,
                              halt_command=spec.halt_command or "", clock=clock)
    return connection(spec.port)


SESSION_FACTORY: SessionFactory = _default_session
CONSOLE_FACTORY: Callable[[HardwareSpec], Console] = make_console


def _given(instruction_count: Optional[int]) -> Optional[int]:
    """A row's instant as given: None stays None (the row named none)."""
    return None if instruction_count is None else int(instruction_count)


@dataclass
class _Pending:
    kind: str                 # register | memory
    target: Any               # register name, or address
    mask: int
    # The row's instant: a count (time trigger) or a PC (pc trigger), 0
    # included. None when the row names none: the time trigger then fires
    # at the window start, the pc trigger at the configured PC.
    instruction_count: Optional[int]
    size: int = 8


class HardwareSimulatorController(SimulatorController):
    """A physical board behind a GDB server."""

    def __init__(self, session_factory: Optional[SessionFactory] = None,
                 console_factory: Optional[Callable[[HardwareSpec], Console]] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._session_factory = session_factory
        self._console_factory = console_factory
        self._sleep = sleep
        self._clock = clock
        self.spec: Optional[HardwareSpec] = None
        self.config: Dict[str, Any] = {}
        self.session = None
        self.console: Optional[Console] = None
        self.probe: Optional[ProbeServer] = None
        self._lock: Optional[StationLock] = None
        self._elf_path = ""
        self._elf_parser = None
        self._fim_init = 0
        self._fim_exit = 0
        self._entry = 0
        self._pending: Optional[_Pending] = None
        self._core: Optional[int] = None
        self._hit: int = 0
        self._most_harts_at_pc = 0
        self._run_index = 0
        self._output_dir = ""
        self._last_state = None
        self._last_run_dir = ""
        self._golden: Dict[str, Any] = {}
        self._last_exit_code: Optional[int] = None
        # The links to the board: closed and not opened again, or a board
        # that answered no reset over a link that looks alive. Either way the
        # next injection opens them again first (_restore_links).
        self._links_closed = False
        self._no_answer = ""
        # Whether the staged fault reached the board: False before the write,
        # None from the write until its readback agrees, True after it.
        self._fault_written: Optional[bool] = False

    @property
    def view(self):
        """The hardware View of the campaign as it stands now. Derived on
        each use, not kept from setup: a caller that sets
        `hardware_trigger` on the same station after setup (a time
        trigger test) must see it."""
        from fim.core.hardware_view import hardware_view
        return hardware_view(self.config)

    # ------------------------------------------------------------------
    # setup / teardown
    # ------------------------------------------------------------------

    def setup(self, config: Dict) -> None:
        # Read-only: the controller takes what it needs from its Views.
        self.config = config
        self.spec = hardware_spec(self.config)
        target = self.view.fault_target
        if target not in HARDWARE_TARGETS:
            raise StationError(
                f"fault_target {target!r} is not reachable through a debug "
                f"interface; the hardware backend injects {', '.join(HARDWARE_TARGETS)}")
        self._elf_path = self.view.elf_path
        if not self._elf_path or not os.path.isfile(self._elf_path):
            raise StationError(f"hardware backend: ELF not found ({self._elf_path!r})")
        self._resolve_symbols()
        self._output_dir = self.view.output_dir
        self._load_golden()

        self._lock = StationLock(self.spec.station).acquire()
        try:
            if self.spec.probe_managed:
                self._start_probe()
            if self._session_factory is not None:
                self.session = self._session_factory(self.spec, self.config, self._elf_path)
            else:
                self.session = SESSION_FACTORY(self.spec, self.config, self._elf_path,
                                               clock=self._clock, sleep=self._sleep)
            self.session.connect()
            self.console = (self._console_factory or CONSOLE_FACTORY)(self.spec)
            self.console.start()
            self._links_closed, self._no_answer = False, ""
        except Exception:
            self.cleanup()
            raise

    def _start_probe(self) -> None:
        from fim.core.simulator_manifest import resolve_probe
        from fim import __version__ as core_version
        resolved = resolve_probe(self.config, core_version)
        if resolved is None:
            raise StationError(
                "hardware.probe.managed is true but the campaign names no "
                "probe: package (probe: <name>@<version> in hfim.yaml)")
        manifest, root = resolved
        self.probe = ProbeServer.from_manifest(manifest, root, self.spec)
        self.probe.start()

    def _resolve_symbols(self) -> None:
        from fim.utils.elf_parser import ELFParser
        self._elf_parser = ELFParser(self._elf_path)
        try:
            self._fim_init = self._elf_parser.get_symbol_address("fim_init")
            self._fim_exit = self._elf_parser.get_symbol_address("fim_exit")
        except Exception as e:
            raise StationError(
                f"hardware backend needs fim_init and fim_exit in {self._elf_path}: {e}") from e
        self._entry = self.spec.entry if self.spec.entry is not None else self._elf_entry()

    def _elf_entry(self) -> int:
        from elftools.elf.elffile import ELFFile
        with open(self._elf_path, "rb") as fh:
            return int(ELFFile(fh)["e_entry"])

    def _load_golden(self) -> None:
        golden_dir = self.view.golden_dir
        path = os.path.join(golden_dir or "", "trace.json")
        if golden_dir and os.path.isfile(path):
            with open(path) as fh:
                self._golden = json.load(fh)

    def cleanup(self) -> None:
        self._detach_board()
        self.console = None
        self.session = None
        self.probe = None
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def is_available(self) -> bool:
        return self.session is not None

    # ------------------------------------------------------------------
    # capability surface
    # ------------------------------------------------------------------

    def bit_width_cap(self, target_type: str) -> Optional[int]:
        """A register fault draws bits below the narrower of the hart's
        width (xlen, or the arch) and the width the debug link stores the
        register in. Memory takes the faultlist's own width."""
        if target_type != "register":
            return None
        from fim.utils.register_width import elf_class_bits, register_xlen
        width = register_xlen(self.view.xlen, elf_class_bits(self._elf_path),
                              self.view.arch)
        return min(width, self.session.register_bits()) if self.session else width

    @property
    def supports_pc_exclude(self) -> bool:
        return False

    @property
    def derives_timer_window_from_probes(self) -> bool:
        return True

    def last_observed_state(self):
        return self._last_state

    def last_output_dir(self) -> str:
        # No simulator artefact directory for the gem5 producers to read.
        return ""

    @property
    def honours_drawn_core(self) -> bool:
        return True

    def select_injection_core(self, core: Optional[int]) -> None:
        self._core = core

    def prepare_injection(self, fault_spec) -> None:
        self._hit = int(getattr(fault_spec, "hit_instance", 0) or 0)

    # --- the PC trigger -------------------------------------------------

    @property
    def trigger(self) -> str:
        """time, or pc when the campaign runs in breakpoint mode."""
        return self.view.trigger

    def injection_pc(self) -> int:
        """The fixed PC of a breakpoint-mode campaign. A random PC per entry
        would need a hit count for every PC, one halt per hit, so the
        hardware backend asks for inject_at_symbol or inject_at_addr."""
        offset = self.view.inject_at_offset
        offset = offset if isinstance(offset, int) else int(str(offset), 0)
        if self.view.inject_at_symbol:
            return self._elf_parser.get_symbol_address(self.view.inject_at_symbol) + offset
        addr = self.view.inject_at_addr
        if addr is not None:
            return (addr if isinstance(addr, int) else int(str(addr), 0)) + offset
        raise StationError(
            "the pc trigger on hardware needs inject_at_symbol or inject_at_addr "
            "(a fixed PC); random PCs would need a hit count for every PC")

    def restore_checkpoint(self, checkpoint_name: str) -> None:
        raise NotImplementedError("a physical board has no checkpoints; every run starts from reset")

    # ------------------------------------------------------------------
    # staging
    # ------------------------------------------------------------------

    def inject_register_fault(self, reg_name: str, faulty_value: int,
                              instruction_count: Optional[int] = None) -> Tuple[int, int]:
        # As on gem5, the campaign hands over the faultlist mask; the value
        # is written at the injection point.
        self._pending = _Pending("register", reg_name, int(faulty_value),
                                 _given(instruction_count))
        return (0, 0)

    def inject_memory_fault(self, address: int, faulty_value: int, size: int = 8,
                            instruction_count: Optional[int] = None,
                            random_fallback: bool = False,
                            **_: Any) -> Tuple[int, int]:
        # Address 0 is an address; only random_fallback (or none at all)
        # means the row named none.
        if random_fallback or address is None:
            raise StationError("memory injection on hardware needs an explicit address")
        self._pending = _Pending("memory", int(address), int(faulty_value),
                                 _given(instruction_count), int(size))
        return (0, 0)

    # ------------------------------------------------------------------
    # one run
    # ------------------------------------------------------------------

    def _resume(self) -> float:
        """Resume the cluster; the session returns when the continue went
        out, on the controller's clock."""
        return self.session.resume()

    def _monitor(self, command: str) -> str:
        return self.session.monitor(command)

    def _detach_board(self) -> None:
        """Close every link to the board: console, debug session, probe
        server. A hard reset cuts the power of the whole board, the debug
        probe and its serial ports included, so nothing may hold them across
        it (an on-board probe drops off USB and comes back)."""
        self._links_closed = True
        if self.console is not None:
            self.console.stop()
        if self.session is not None:
            self.session.disconnect()
        if self.probe is not None:
            self.probe.stop()

    def _attach_board(self) -> None:
        """Reopen the links in dependency order once the board is back."""
        if self.probe is not None:
            self.probe.start()
        self.session.connect()
        if self.console is not None:
            self.console.start()
        self._links_closed, self._no_answer = False, ""

    # A lost link is not an outcome: with no debug link a hart that runs, one
    # that hangs and one that crashed look the same, and with no console a
    # crash or detection message may be missing.

    # How often, and how far apart, the links are opened again: a probe that
    # drops off USB takes a moment to come back.
    RECONNECT_ATTEMPTS = 3
    RECONNECT_WAIT_S = 2.0

    def _link_loss(self) -> Optional[LinkLost]:
        """The link that is known to be gone, None while there is no sign."""
        if self._links_closed:
            return LinkLost("debug link", "closed for a hard reset and not opened again")
        if self.probe is not None and getattr(self.probe, "running", True) is False:
            return LinkLost("debug link", "the probe server ended")
        said = getattr(self.session, "link_lost", None)
        if said:
            return LinkLost("debug link", str(said))
        said = getattr(self.console, "error", None)
        if said:
            return LinkLost("console", str(said))
        return None

    def _check_links(self) -> None:
        lost = self._link_loss()
        if lost is not None:
            raise lost

    def _restore_links(self) -> Optional[str]:
        """Before an injection: when the last one lost a link, open them all
        again and prove the board answers with a reset. Returns what was
        wrong, None when nothing was; raises StationError when the board does
        not come back."""
        lost = self._link_loss()
        if lost is None and not self._no_answer:
            return None
        why = str(lost) if lost is not None else self._no_answer
        logger.warning("%s; opening the links to the board again", why)
        last: Optional[Exception] = None
        for attempt in range(self.RECONNECT_ATTEMPTS):
            if attempt:
                self._sleep(self.RECONNECT_WAIT_S)
            try:
                self._detach_board()
                self._attach_board()
                self.reset()
                self._check_links()
                return why
            except Exception as e:
                last = e
        raise StationError(f"{why}, and the board did not come back after "
                           f"{self.RECONNECT_ATTEMPTS} attempts: {last}")

    def _answers_a_reset(self) -> bool:
        """Whether the soft reset still halts the cluster: the proof that the
        debug link works when a halt request failed."""
        if self.spec.soft_reset.method == "manual":
            return False
        for _ in range(self.spec.soft_attempts):
            try:
                run_reset_step(self.spec.soft_reset, self._monitor, self.spec.base_dir,
                               sleep=self._sleep)
                if self._all_stopped():
                    return True
            except Exception as e:
                logger.debug("reset after a failed halt request: %s", e)
        return False

    def reset(self) -> str:
        """Bring the board to a halted reset state. Returns 'soft' or 'hard'."""
        spec = self.spec
        last: Optional[Exception] = None
        for _ in range(spec.soft_attempts):
            try:
                run_reset_step(spec.soft_reset, self._monitor, spec.base_dir, sleep=self._sleep)
                if self._all_stopped():
                    self._no_answer = ""
                    return "soft"
                last = StationError("soft reset left a thread running")
            except Exception as e:
                last = e
        # Until a reset works: the next injection opens the links again
        # before it tries, and stops the campaign if that does not help.
        self._no_answer = f"the board did not answer a reset ({last})"
        if spec.hard_reset is None:
            raise StationError(f"soft reset failed and no hard reset is declared: {last}")
        logger.warning("soft reset failed (%s); running the hard reset", last)
        self._detach_board()
        run_reset_step(spec.hard_reset, self._monitor, spec.base_dir, sleep=self._sleep)
        self._attach_board()
        self._no_answer = "the board did not answer a hard reset"
        run_reset_step(spec.soft_reset, self._monitor, spec.base_dir, sleep=self._sleep)
        if not self._all_stopped():
            raise StationError("board still not halted after the hard reset")
        self._no_answer = ""
        return "hard"

    def _cluster_threads(self) -> List[Tuple[int, str, Optional[int]]]:
        wanted = set(self.spec.threads)
        return [t for t in self.session.threads() if t[0] in wanted]

    def _all_stopped(self) -> bool:
        threads = self._cluster_threads()
        return len(threads) == len(self.spec.threads) and all(s == "stopped" for _, s, _ in threads)

    def _load(self) -> None:
        spec = self.spec
        if spec.load_method == "gdb_load":
            self.session.load()
        elif spec.load_method == "command":
            import subprocess
            proc = subprocess.run(spec.load_run, shell=True, cwd=spec.base_dir,
                                  capture_output=True, text=True,
                                  env=dict(os.environ, HFIM_ELF=self._elf_path))
            if proc.returncode != 0:
                raise StationError(f"load command exited {proc.returncode}: "
                                   f"{(proc.stderr or proc.stdout).strip()[-400:]}")
        for tid in spec.threads:
            self.session.select_thread(tid)
            if spec.set_pc:
                self.session.write_register("pc", self._entry)

    def _stopped_at(self, address: int) -> bool:
        """Whether a hart of the stopped cluster is at `address`. GDB lists
        every hart of a stopped target, so an empty list is a failed read,
        not a hart elsewhere: read as that, a lost link would be a crash."""
        threads = self._cluster_threads() or self._cluster_threads()
        if not threads:
            raise HardwareRunError("GDB reported no thread state")
        return any(s == "stopped" and pc == address for _, s, pc in threads)

    def _halt(self) -> float:
        """Stop the cluster; return the time the halt was asked for."""
        t = self._clock()
        self.session.interrupt()
        if self.spec.halt == "group" and not self._all_stopped():
            raise HardwareRunError(
                "halt left a thread of the cluster running: "
                + ", ".join(f"{i}:{s}" for i, s, _ in self._cluster_threads()))
        return t

    def _snapshot(self) -> Dict[str, Dict[str, Optional[int]]]:
        # One observation of the halted cluster: read the target, not GDB's
        # cache (a counter can move while halted).
        self.session.refresh()
        out: Dict[str, Dict[str, Optional[int]]] = {}
        for tid in self.spec.threads:
            row: Dict[str, Optional[int]] = {}
            self.session.select_thread(tid)
            for key, reg in (("pc", "pc"), ("counter", self.spec.counter_name)):
                try:
                    row[key] = self.session.read_register(reg)
                except Exception:
                    row[key] = None
            out[str(tid)] = row
        return out

    def _counts(self) -> Dict[str, int]:
        return {t: (r.get("counter") or 0) for t, r in self._snapshot().items()}

    def _counted_since(self, start: Dict[str, int]) -> int:
        """Instructions retired by the cluster since `start`, summed over the
        threads; a counter narrower than 64 bits may wrap once."""
        mod = 1 << self.spec.counter_bits
        now = self._counts()
        return sum((now[t] - start.get(t, 0)) % mod for t in now)

    def _target_thread(self) -> int:
        core = self._core
        if core is None:
            from fim.utils.board import core_candidates
            core = core_candidates(self.config)[0]
        return self.spec.thread_for(int(core))

    def _write_fault(self, pending: _Pending) -> Tuple[int, int]:
        model = self.view.fault_model
        self.session.select_thread(self._target_thread())
        if pending.kind == "register":
            original = self.session.read_register(pending.target)
            faulty = apply_fault_mask(model, original, pending.mask)
            self._fault_written = None
            self.session.write_register(pending.target, faulty)
            readback = self.session.read_register(pending.target)
        else:
            # The fault is the memory_access_size bytes at the address. A
            # mask outside them is refused before anything is written: a
            # truncated mask would write the word unchanged and the run
            # would look masked.
            try:
                check_fault_mask(pending.mask, 8 * pending.size,
                                 memory_fault_width(pending.size))
            except FaultWidthError as e:
                raise HardwareRunError(f"memory fault not written: {e}")
            raw = self.session.read_memory(pending.target, pending.size)
            original = int.from_bytes(raw, "little")
            faulty = apply_fault_mask(model, original, pending.mask)
            self._fault_written = None
            self.session.write_memory(pending.target, faulty, pending.size)
            readback = int.from_bytes(self.session.read_memory(pending.target, pending.size), "little")
        if readback != faulty:
            raise HardwareRunError(
                f"fault write did not stick: wrote {faulty:#x}, read back {readback:#x}")
        self._fault_written = True
        return original, faulty

    def _delay_for(self, instruction_count: int) -> float:
        g = self._golden
        lo = int(g.get("fim_init_icount") or 0)
        hi = int(g.get("total_instructions") or 0)
        window = float(g.get("hardware_window_seconds") or 0)
        if window <= 0 or hi <= lo:
            raise StationError(
                "the time trigger needs a hardware golden (trace.json with "
                "hardware_window_seconds and the counter window)")
        frac = min(1.0, max(0.0, (instruction_count - lo) / float(hi - lo)))
        return frac * window

    def _boot_to_fim_init(self) -> Tuple[str, float]:
        how = self.reset()
        self._load()
        self.session.delete_breakpoints()
        self.session.set_breakpoint(self._fim_init)
        if self.console is not None:
            self.console.clear()
        self.session.resume()
        reason = self.session.wait_stop(self.spec.boot_timeout)
        if reason is None or not self._stopped_at(self._fim_init):
            raise HardwareRunError(
                f"fim_init not reached within {self.spec.boot_timeout:g}s (stop: {reason})")
        if self.spec.halt == "group" and not self._all_stopped():
            raise HardwareRunError("a thread kept running at the fim_init stop")
        # A counter that has to be told what to count (board.yaml
        # debug.counter.setup) is set here, at fim_init, on every hart: the
        # program's own startup code may reprogram it (ESP-IDF sets the
        # ESP32-C3 counter to cycles while it boots).
        for tid in self.spec.threads:
            if self.spec.counter_setup:
                self.session.select_thread(tid)
            for csr, value in self.spec.counter_setup.items():
                self.session.write_csr(csr, value)
        return how, self._clock()

    def _finish(self, deadline: float) -> Dict[str, Any]:
        """Run to fim_exit or the deadline; report how it ended. Raises when
        a lost link leaves that unknown."""
        self.session.delete_breakpoints()
        self.session.set_breakpoint(self._fim_exit)
        resumed = self._resume()
        remaining = max(0.0, deadline - resumed)
        reason = self.session.wait_stop(remaining)
        ran = self._clock() - resumed
        if reason is None:
            end = {"timed_out": True, "completed": False, "exit_code": None,
                   "reason": "timeout", "ran": ran}
            try:
                self.session.interrupt()
            except Exception as e:
                # No stop came and the halt request failed too: a program
                # that hangs, or a link that is gone.
                self._check_links()
                end["output"] = self.get_output()     # before the reset's own text
                if not self._answers_a_reset():
                    self._no_answer = "the board did not answer a halt request or a reset"
                    raise LinkLost("debug link", f"{self._no_answer}: {e}") from e
                end["halt_failed"] = str(e)
            return end
        if self._stopped_at(self._fim_exit):
            code = self.session.exit_code_at(self._fim_exit)
            if code is None:
                raise HardwareRunError(
                    "a hart stopped at fim_exit and its argument could not be read")
            return {"timed_out": False, "completed": True, "ran": ran,
                    "exit_code": code, "reason": reason}
        return {"timed_out": False, "completed": False, "exit_code": None,
                "reason": reason, "ran": ran}

    def _capture_state(self):
        outputs = self.view.observable_outputs
        if not outputs:
            return None
        from fim.analysis.observable_state import ObservableState
        variables = [v for v in outputs.get("variables", []) if v.get("compare") is not False]
        return ObservableState.capture(
            gdb_controller=self.session, elf_parser=self._elf_parser,
            variable_specs=variables or None,
            memory_region_specs=outputs.get("memory_regions") or None)

    def _crash_in(self, text: str) -> bool:
        return any(re.search(p, text) for p in self.view.crash_patterns)

    def continue_and_wait(self, timeout: float) -> InjectionRun:
        if self._pending is None:
            raise StationError("continue_and_wait called with no staged fault")
        pending, self._pending = self._pending, None
        self._run_index += 1
        self._last_state = None
        self._fault_written = False
        start = self._clock()
        try:
            restored = self._restore_links()
        except StationError as e:
            # Every later injection would fail the same way.
            raise CampaignStopped(str(e)) from e
        report: Dict[str, Any] = {"target_type": pending.kind,
                                  "target": pending.target if pending.kind == "register"
                                  else hex(pending.target),
                                  "fault_mask": hex(pending.mask)}
        if restored:
            report["links_restored"] = restored
        try:
            how, t_init = self._boot_to_fim_init()
            report["reset"] = how
            trigger = self.trigger
            if trigger == "pc":
                pc = (self.injection_pc() if pending.instruction_count is None
                      else pending.instruction_count)
                k = self._hit
                if k > self.spec.max_pc_hits:
                    raise StationError(
                        f"hit {k} is above hardware.debug.max_pc_hits "
                        f"({self.spec.max_pc_hits}); each hit is a halt")
                report["pc"] = hex(pc)
                report["hit_instance"] = k
                hits = self._run_to_hit(pc, k, t_init + timeout)
                if hits is not None:
                    raise HardwareRunError(
                        f"the program reached fim_exit before hit {k} of {pc:#x} "
                        f"(harts arrived there {hits} times)")
                report["threads_at_pc"] = [t for t, _, p in self._cluster_threads() if p == pc]
                t_halt = self._clock()
            elif trigger == "time":
                ic = pending.instruction_count
                delay = self._delay_for(0 if ic is None else ic)
                report["delay_planned_s"] = round(delay, 6)
                self.session.delete_breakpoints()
                self.session.set_breakpoint(self._fim_exit)
                resumed = self._resume()
                # How long the link took to confirm the resume: the earliest
                # point a halt can be asked for.
                report["resume_confirmed_s"] = round(self._clock() - resumed, 6)
                # Sleep, do not poll: each thread query is a round trip over the
                # debug link, and polling would only let the halt land between
                # queries. A program that ended early is caught after the halt.
                # The delay counts from when the continue went out.
                remaining = delay - (self._clock() - resumed)
                if remaining > 0:
                    self._sleep(remaining)
                t_halt = self._halt()
                if self._stopped_at(self._fim_exit):
                    raise HardwareRunError(
                        "the program reached fim_exit before the injection time "
                        "(it ran shorter than the golden window)")
                report["delay_after_resume_s"] = round(t_halt - resumed, 6)
            else:
                raise StationError(f"hardware_trigger must be time or pc, got {trigger!r}")
            report["trigger"] = trigger
            # From the first hart's stop to the last hart halted (0 when the
            # probe server halts the cluster as one).
            report["halt_spread_s"] = round(self.session.halt_spread_s, 6)
            report["counter"] = self.spec.counter_name
            report["harts_at_halt"] = self._snapshot()
            self._check_links()
            original, faulty = self._write_fault(pending)
            report["original_value"] = hex(original)
            report["faulty_value"] = hex(faulty)
            report["halt_ms"] = round((self._clock() - t_halt) * 1000.0, 3)
            end = self._finish(t_init + timeout)
            output = end.get("output", self.get_output())
            if end["completed"]:
                try:
                    self._last_state = self._capture_state()
                except Exception as e:
                    logger.warning("observable capture failed: %s", e)
            if end.get("halt_failed"):
                report["halt_failed"] = end["halt_failed"]
            else:
                report["threads_at_end"] = [f"{t}:{st}@{hex(pc) if pc is not None else '?'}"
                                            for t, st, pc in self._cluster_threads()]
            # Everything above was read over these links: a run that lost one
            # of them is not judged, however it seemed to end.
            self._check_links()
        except (HardwareRunError, StationError, GDBError) as e:
            # The fault was not written, or how the run ended is not known:
            # an infrastructure failure with its report, not an exception.
            return self._infrastructure(e, report, self._clock() - start)
        except Exception as e:
            # Any other error is the campaign's to record, unless it only
            # says in its own way that a link is gone.
            if self._link_loss() is None:
                raise
            return self._infrastructure(e, report, self._clock() - start)
        crashed = ((not end["completed"] and not end["timed_out"])
                   or fim_exit_is_crash(end["exit_code"]) or self._crash_in(output))
        if report.get("reset") == "hard":
            report["hard_reset"] = True
        report.update({"fault_written": True, "stop": end["reason"],
                       "exit_code": end["exit_code"]})
        self._write_report(report)
        return InjectionRun(output=output, exit_code=end["exit_code"],
                            timed_out=end["timed_out"], crashed=crashed,
                            execution_time=self._clock() - start,
                            stats={"injection_report": report}, completed=end["completed"])

    def _infrastructure(self, error: Exception, report: Dict[str, Any],
                        elapsed: float) -> InjectionRun:
        """The run of an injection that measured nothing. The message and
        the report say whether the fault had been written, which a lost link
        leaves open to a reader otherwise."""
        self._last_state = None
        lost = error if isinstance(error, LinkLost) else self._link_loss()
        written = self._fault_written
        message = str(error)
        if lost is not None:
            when = {False: "before the fault was written",
                    None: "while the fault was being written",
                    True: "after the fault was written"}[written]
            message = f"the {lost.what} was lost {when} ({lost.detail})"
            if lost is not error and lost.detail not in str(error):
                message += f": {error}"
            report["link_lost"] = {"what": lost.what, "when": when, "detail": lost.detail}
        report["fault_written"] = written
        report["error"] = str(error)
        self._write_report(report)
        return InjectionRun(output=self.get_output(), exit_code=None, timed_out=False,
                            crashed=False, execution_time=elapsed,
                            # The classifier's marker: never a fault outcome.
                            error_message=f"infrastructure failure: {message}",
                            stats={"injection_report": report}, completed=None)

    def _write_report(self, report: Dict[str, Any]) -> None:
        if not self._output_dir:
            return
        run_dir = os.path.join(self._output_dir, f"injection_{self._run_index:04d}")
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "injection_report.json"), "w") as fh:
            json.dump(report, fh, indent=2, default=str)
        self._last_run_dir = run_dir

    def get_output(self) -> str:
        return self.console.text() if self.console else ""

    # ------------------------------------------------------------------
    # golden
    # ------------------------------------------------------------------

    # A hit is one arrival of a hart at the PC: a cluster stop with n harts
    # sitting at it counts n. How many stops those arrivals take depends on
    # how the harts line up (several can arrive within one stop); how many
    # arrivals there are depends on the program only. Hits are counted
    # here: GDB's own ignore count is not reliable behind a halt group
    # (several harts report the same stop).

    def _run_to_hit(self, pc: int, k: int, deadline: float) -> Optional[int]:
        """Run from fim_init until the (k+1)th arrival of a hart at `pc`,
        with the cluster halted there. None when it did; the number of
        arrivals at `pc` when the program reached fim_exit first."""
        self.session.delete_breakpoints()
        self.session.set_breakpoint(pc)
        self.session.set_breakpoint(self._fim_exit)
        seen = 0
        self._most_harts_at_pc = 0
        while True:
            self.session.resume()
            reason = self.session.wait_stop(max(0.0, deadline - self._clock()))
            if reason is None:
                raise HardwareRunError(f"hit {k} of {pc:#x} not reached before the timeout")
            at_pc = sum(1 for _, st, p in self._cluster_threads() if st == "stopped" and p == pc)
            if at_pc:
                self._most_harts_at_pc = max(self._most_harts_at_pc, at_pc)
                if seen + at_pc > k:
                    if self.spec.halt == "group" and not self._all_stopped():
                        raise HardwareRunError("a thread kept running at the injection breakpoint")
                    return None
                seen += at_pc
                continue
            if self._stopped_at(self._fim_exit):
                return seen
            raise HardwareRunError(f"stopped elsewhere before hit {k} of {pc:#x} ({reason})")

    def _count_pc_hits(self, timeout: float) -> Tuple[int, int, bool, bool]:
        """One more golden run that counts the hits of the injection PC
        between fim_init and fim_exit. Each hit is a halt, so the count
        stops at hardware.debug.max_pc_hits; a campaign then draws K only
        from those first hits."""
        pc = self.injection_pc()
        cap = self.spec.max_pc_hits
        self._boot_to_fim_init()
        hits = self._run_to_hit(pc, cap, self._clock() + timeout)
        simultaneous = self._most_harts_at_pc > 1
        # One connection per hart keeps every hart's stop report; behind a
        # probe server's halt group they can be lost.
        if simultaneous and not self.spec.ports:
            logger.warning(
                "hardware golden: %#x is reached by several harts at once; behind a halt "
                "group the debug link can lose stop reports there. Inject at "
                "a PC one hart reaches.", pc)
        if hits is None:
            logger.warning("hardware golden: %#x is hit more than %d times; K is drawn "
                           "from the first %d (hardware.debug.max_pc_hits)", pc, cap, cap)
            return pc, cap, True, simultaneous
        if hits < 1:
            raise StationError(f"{pc:#x} is never executed between fim_init and fim_exit")
        return pc, hits, False, simultaneous

    def _halted_rate(self, gap: float = 0.3) -> float:
        """Counts per second while the cluster is halted. Zero where the
        counter stops in debug mode; on the ESP32-C3 the debug park loop
        retires instructions and dcsr.stopcount cannot be set."""
        a, ta = self._counts(), self._clock()
        self._sleep(gap)
        b, tb = self._counts(), self._clock()
        mod = 1 << self.spec.counter_bits
        return sum((b[t] - a[t]) % mod for t in b) / max(1e-9, tb - ta)

    def run_golden(self, benchmark_elf: str = "", timeout: int = 60,
                   checkpoint_locations: Optional[List[str]] = None,
                   repeats: Optional[int] = None, **_: Any) -> GoldenResult:
        """Run the program `repeats` times with no fault and measure its
        window (fim/core/hardware_window.py has the arithmetic). From the
        second run on, each run measures the halted counter rate and halts
        once at a quarter of the first run's time. Refuses when the
        observables or the exit code differ between runs.
        """
        n = int(repeats or self.spec.golden_repeats)
        measured: List[RunWindow] = []
        results: List[Dict[str, Any]] = []
        probe_after: Optional[float] = None
        for i in range(n):
            self._boot_to_fim_init()
            first = self._counts()
            m = self._measure_run(first, probe_after, timeout, i, n)
            if probe_after is None:
                probe_after = m.reported_s / 4.0
            measured.append(run_window(m))
            state = self._capture_state()
            self._check_links()
            results.append({"init": sum(first.values()), "exit_code": self._last_exit_code,
                            "output": self.console.text() if self.console else "",
                            "state": state.to_dict() if state is not None else None})

        def values(state):
            # The capture time differs on every run; the values must not.
            if not state:
                return state
            return {k: v for k, v in state.items() if k != "capture_timestamp"}
        states = {json.dumps(values(r["state"]), sort_keys=True, default=str) for r in results}
        codes = {r["exit_code"] for r in results}
        if len(states) > 1 or len(codes) > 1:
            raise StationError(
                f"golden is not stable over {n} runs: {len(states)} distinct observable "
                f"states, exit codes {sorted(map(str, codes))}")
        code = results[0]["exit_code"]
        if code not in (None, 0):
            # As on every other backend: an injection run is compared with
            # this one, so it has to be a normal end.
            raise StationError(
                f"the golden run ended with fim_exit({code}); 0 expected (1 means the "
                "benchmark's own check fired, any other code is a crash)")
        summary = summarize(measured)
        if not summary["hardware_window_calibrated"]:
            logger.warning("hardware golden: no rate probe; the window includes the "
                           "debug link's stop-report latency")
        window_hits = self._count_pc_hits(timeout) if self.trigger == "pc" else None
        init = int(statistics.median(r["init"] for r in results))
        exit_ = init + summary.pop("counted")
        trace = {"total_instructions": exit_, "fim_init_icount": init, "fim_exit_icount": exit_,
                 **summary, "golden_repeats": n, "exit_code": results[0]["exit_code"]}
        if window_hits is not None:
            # The faultlist draws the hit instance K from this, as it does
            # from the QEMU plugin's histogram.
            pc, hits, capped, simultaneous = window_hits
            trace["window_hits"] = {hex(pc): hits}
            trace["window_hits_capped"] = capped
            trace["window_hits_simultaneous"] = simultaneous
        self._golden = trace
        return GoldenResult(output=results[0]["output"], total_instructions=exit_,
                            fim_init_icount=init, checkpoint_dir="", trace=trace,
                            observable_state=results[0]["state"], fim_exit_icount=exit_)

    def _measure_run(self, first: Dict[str, int], probe_after: Optional[float],
                     timeout: float, i: int, n: int) -> RunMeasure:
        """One golden run from the fim_init stop to the reported fim_exit,
        with a rate probe when `probe_after` is set."""
        mod = 1 << self.spec.counter_bits

        def since(c0: Dict[str, int]) -> int:
            now = self._counts()
            return sum((now[t] - c0.get(t, 0)) % mod for t in now)

        h = self._halted_rate() if probe_after else 0.0
        self.session.delete_breakpoints()
        self.session.set_breakpoint(self._fim_exit)
        seg_c, seg_t = self._counts(), self._clock()
        probe: Optional[Probe] = None
        ran_before = 0.0
        if probe_after:
            t_r = self._resume()
            if self.session.wait_stop(probe_after) is None:
                t_h = self._halt()
                if not self._stopped_at(self._fim_exit):
                    counts, t_read = since(seg_c), self._clock()
                    ran_before = t_h - t_r
                    probe = Probe(counts=counts, running_s=ran_before,
                                  halted_s=(t_r - seg_t) + (t_read - t_h))
                    seg_c, seg_t = self._counts(), self._clock()
        end = self._finish(self._clock() + timeout)
        if not end["completed"]:
            raise StationError(
                f"golden run {i + 1}/{n} did not reach fim_exit ({end['reason']})")
        self._last_exit_code = end["exit_code"]
        tail_counts, tail_host = since(seg_c), self._clock() - seg_t
        return RunMeasure(reported_s=ran_before + end["ran"], counted=since(first),
                          halted_rate=h, probe=probe,
                          tail_counts=tail_counts, tail_host_s=tail_host)
