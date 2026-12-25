# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""RTL backend: SimulatorController over the hfim-sim-rtl Verilator testbench.

Imported only when a campaign selects ``simulator_backend: rtl``
(fim.core.create_simulator_controller); other installs never load it.

Each attempt (a golden, or one replay row) is one run of the package's
testbench from reset: in its own `docker run --rm` in the docker form, a
process of the native install in the native form (fim.core.rtl_protocol).
A package whose manifest says `batch: true` keeps one testbench per worker
instead (one process, or one container) and sends it row after row; each
row still runs from reset, on a new model, and gets the record a process
of its own prints.
A package whose manifest says `checkpoints: true` takes checkpoints of the
golden (CHECKPOINTS_FILE in the golden's directory, beside trace.json, so
it travels with the Golden wherever the Golden goes). With rtl_checkpoints
(the default) a row starts from the last one at or before its cycle, and a
bit flip whose whole state is the golden's again at one of the next
EARLY_STOP checkpoints ends there with the golden's end: the record a run
from reset to the end gives.
The fault is a bit of a state element of the design at a clock cycle
(fault: flop, or fault: register on the element that holds xN), or bits
of an access of the testbench's RAM (fault: memory, a package with
`memory_faults: true`, hfim-sim-rtl 0.6.0); the testbench writes it and
reports the value before and after, which this controller checks against
fim/core/fault_models.apply_fault_mask. A cache fault (fault: cache_l1i,
cache_l1d, hfim-sim-rtl 0.7.0) is a bit of a word of the cache's data
array, a memory of the design, written as a state element's; with
cache_lines: valid its line is one the golden's cache_trace says is valid
at its cycle. The
verdict is the common classifier's, from the observed bytes, the program's
exit code and the cycle budget.

The instant is a clock cycle counted from the release of reset (cycle 0 is
the first rising edge with resetn high). HFIM's instruction-count fields
carry it: the golden's total_instructions is its cycles to the end of the
program, fim_init_icount the cycle of the first fetch of fim_init, and the
budget (hang_icount_factor x the golden, 10 by default) is in cycles.

A design of several cores (the manifest's machines.<board> entry with
`cores`, hfim-sim-rtl 0.9.0 rocket4: four Rocket cores on one clock) runs a
campaign whose num_cores is its core count; each fault lands on the integer
register xN of one core (target_core), drawn after the register, the bit
and the cycle. With injection_mode: breakpoint and inject_at_symbol the
golden records every arrival of a core at the symbol (its retirement of the
symbol's first instruction), FaultlistBuilder draws the arrival and the
core as for QEMU and the hardware, and the fault is written right after the
clock edge of that arrival: the machine runs on, with the instructions in
flight on every core (docs/backends/rtl.md).
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fim.analysis.classifier import fim_exit_is_crash
from fim.core import rtl_plan, rtl_protocol
from fim.core.simulator_controller import GoldenResult, InjectionRun, SimulatorController
from fim.utils.logger import get_logger

logger = get_logger("fim.core.rtl_simulator")

EVIDENCE_VERSION = 1
EVIDENCE_DIR = "rtl_evidence"
INFRA = "infrastructure failure: "
# Said of a row the wall-clock cap stopped: it may be a hang the cycle
# budget had not reached yet (results.txt counts these rows).
WALL_CAP_HINT = ("the wall-clock cap (timeout) stopped the run before its cycle budget, so it "
                 "may be a hang: raise timeout and run the row again")
# The golden's own cycle cap when the campaign states no max_instructions.
GOLDEN_MAX_CYCLES = 50_000_000
# The golden's checkpoints (hfim-sim-rtl 0.4.0, PROTOCOL.md), in its directory.
CHECKPOINTS_FILE = "rtl_checkpoints.bin"
# trace.json stack_sp_method of an RTL golden: sp (x2) read through the
# register file at the end of every cycle from fim_init (--sp-min), exact.
STACK_SP_METHOD = "rtl-x2-every-cycle"
# rocket4 (hfim-sim-rtl 0.9.0): the program's fatal handler, whose
# retirement is a crash (Zephyr's z_fatal_error), the program's CPU-to-hart
# map (docs/manual/multicore.md) and the bytes at the reset address the
# testbench's jump to an entry elsewhere takes (PROTOCOL.md).
CRASH_SYMBOL = "z_fatal_error"
CPU_HARTS_SYMBOL = "fim_cpu_hart"
BOOT_JUMP_BYTES = 12
# The checkpoints after a bit flip at which its state is compared with the
# golden's; past them a fault that still differs runs to the end (latent).
EARLY_STOP = 16
# num_workers > 1: rows submitted ahead of the one the campaign waits for,
# as a multiple of num_workers.
LOOKAHEAD = 2
# The most testbenches (processes or containers) one HFIM process runs at a
# time, whatever num_workers says. A Server Job, or any parallel worker
# (FIM_WORKER_INDEX set), is one slot of its Worker Fleet: one testbench.
MAX_TESTBENCHES_ENV = "HFIM_RTL_MAX_TESTBENCHES"
_cleanup_registered = False
# The id each image tag had at its first setup in this process: one
# campaign sets up more than once (golden, injections), and every setup
# runs the image its first one resolved.
_image_ids: Dict[str, str] = {}


class RTLSetupError(RuntimeError):
    """The RTL runtime cannot run this campaign on this host; the message
    says what is missing and where HFIM looked."""


class _DumpReader:
    """The read_memory() ObservableState.capture asks for, answered from the
    bytes the testbench read at the end of the run."""

    def __init__(self, dumps: Dict[int, bytes]):
        self._dumps = dumps

    def read_memory(self, address: int, size: int) -> bytes:
        data = self._dumps.get(int(address))
        if data is None or len(data) < size:
            raise RuntimeError(f"the testbench read no {size} bytes at 0x{address:x}")
        return data[:size]


class RTLSimulatorController(SimulatorController):
    """One CPU design in a Verilator testbench, state-element faults by replay."""

    injection_loop = "replay"
    # The testbench stops every replay at the cycle budget.
    enforces_instruction_budget = True
    # The budget a campaign that states no hang_icount_factor gets.
    default_hang_icount_factor = rtl_plan.DEFAULT_HANG_FACTOR
    # timeout: auto covers the budget: timeout_factor x hang factor x this
    # x the golden's wall time (clock_view). The golden runs alone and the
    # rows num_workers at a time: a hang of openC906 took up to 14.4 golden
    # times with a budget of 10 (cache_l1i, load 45 to 50 on 64 cores).
    auto_timeout_load_margin = 2.0

    def __init__(self) -> None:
        self._config: Dict[str, Any] = {}
        self._view = None
        self._sim = None
        # Docker form: the image as the manifest names it (a tag), and its id
        # resolved at setup, which every container runs.
        self._image_ref: Optional[str] = None
        self._image: Optional[str] = None
        self._binary = ""
        self._elf: Optional[str] = None
        self._init_addr: Optional[int] = None
        self._observe: List[Tuple[int, int]] = []
        self._targets: List[rtl_plan.Target] = []
        self._targets_digest = ""
        self._chosen: List[rtl_plan.Target] = []
        # The campaign's fault family (rtl_plan.FAMILIES), and for register
        # the state element that holds each xN (targets.json arch_reg).
        self._family = rtl_plan.FLOP
        self._by_reg: Dict[str, str] = {}
        # fault: memory: the package writes memory faults (manifest
        # memory_faults: true), and the window, access and bits the
        # campaign draws (set_memory_target).
        self._memory_faults = False
        # The design's golden takes --cache-trace (manifest
        # archs.<arch>.cache_trace: true, hfim-sim-rtl 0.7.0 on openC906):
        # each L1 line's valid bit and tag.
        self._cache_trace = False
        # The design's testbench reads `observed` through the D-cache and
        # gives its line layout (archs.<arch>.dcache: true), and its golden
        # takes --mhcr-trace (archs.<arch>.mhcr_trace: true), hfim-sim-rtl
        # 0.8.0 on openC906.
        self._dcache = False
        self._mhcr_trace = False
        self._memory: Optional[Tuple[int, int, int, int]] = None
        self._stack_top: Optional[int] = None
        self._ram: Tuple[int, int] = (0, 0x20000)
        # The manifest's archs entry the campaign runs (rtl_plan.arch_of).
        self._arch = rtl_plan.ARCH
        self._output_dir = "."
        self._budget: Optional[int] = None
        self._golden_top: Optional[int] = None
        # The package's testbench takes --read-trace (manifest read_trace:
        # true), and what the golden reported (trace.json rtl.read_trace).
        self._read_trace = False
        self._golden_reads: Optional[Dict[str, Any]] = None
        self._golden_rtl: Optional[Dict[str, Any]] = None
        # The package's testbench takes checkpoints (manifest checkpoints:
        # true); the golden's checkpoint file the rows start from, if any.
        self._checkpoints = False
        self._ck_path: Optional[str] = None
        self._workers = 1
        self._faults: List[Any] = []
        self._position: Dict[int, int] = {}
        self._pool: Optional[ThreadPoolExecutor] = None
        self._futures: Dict[int, Any] = {}
        # batch: true: one rtl_protocol.Batch per worker, handed out by _free.
        self._batch = False
        self._batches: List[rtl_protocol.Batch] = []
        self._batch_key: Optional[Tuple] = None
        self._free: "queue.Queue[rtl_protocol.Batch]" = queue.Queue()
        self._batch_lock = threading.Lock()
        self._done: set = set()
        self._spec = None
        self._pending: Optional[Dict[str, Any]] = None
        self._last_state = None
        self._last_dir = ""
        self.identity: Dict[str, Any] = {}
        # The machines.<board> entry the campaign runs (hfim-sim-rtl 0.9.0),
        # None for an archs entry; the design's cores and the ones the
        # campaign's target_core allows (core_candidates), in order.
        self._machine: Optional[str] = None
        self._entry: Dict[str, Any] = {}
        self._design = ""
        self._cores = 1
        self._candidates: List[int] = [0]
        # (core, xN) -> the register's state element, on a design of
        # several cores; the core the staged fault is on (select_injection_core).
        self._by_core_reg: Dict[Tuple[int, str], str] = {}
        self._core: Optional[int] = None
        # rocket4: the retirements that end a run (fim_exit, and the
        # program's fatal handler, z_fatal_error) and, injection_mode:
        # breakpoint, the point whose arrivals the golden records.
        self._exit_addr: Optional[int] = None
        self._crash_addr: Optional[int] = None
        self._arrival_addr: Optional[int] = None
        self._arrivals: Optional[rtl_plan.Arrivals] = None
        self._arrivals_record: Optional[Dict[str, Any]] = None
        # The program's CPU-to-hart map (fim_cpu_hart, docs/manual/multicore.md),
        # read with the observed bytes on a design of several cores.
        self._cpu_harts_at: Optional[Tuple[int, int]] = None

    @property
    def draws_own_faults(self) -> bool:
        """FaultlistBuilder.generate asks draw_faultlist for the seeded draw,
        except in injection_mode: breakpoint: there the builder draws the
        arrival and the core as for every backend (FaultlistBuilder), from
        the golden's arrivals (trace.json window_hits)."""
        return not self._breakpoint()

    def _breakpoint(self) -> bool:
        return self._view is not None and self._view.injection_mode == rtl_plan.BREAKPOINT

    @property
    def honours_drawn_core(self) -> bool:
        """A design of several cores writes each fault on its row's core."""
        return self._cores > 1

    def select_injection_core(self, core: Optional[int]) -> None:
        self._core = int(core) if core is not None else None

    # -- setup -------------------------------------------------------------

    def setup(self, config: Dict) -> None:
        from fim import __version__
        from fim.core.rtl_view import rtl_view
        from fim.core.simulator_manifest import (SimulatorManifestError, package_protocol,
                                                 resolve_simulator)
        global _cleanup_registered
        self._config = config
        self._view = rtl_view(config)
        try:
            rtl_plan.check_config(config)
        except rtl_plan.PlanRefused as e:
            raise RTLSetupError(str(e)) from None
        try:
            sim = resolve_simulator(config, __version__)
        except SimulatorManifestError as e:
            raise RTLSetupError(f"RTL simulator package: {e}") from None
        if sim is None or not sim.drives(rtl_plan.BACKEND):
            name = f"{sim.name}@{sim.version}" if sim else self._view.simulator
            raise RTLSetupError(
                f"simulator {name} does not declare backend 'rtl' in its manifest "
                f"(backends: {sim.backends if sim else []}); pin an RTL package "
                f"(simulator: hfim-sim-rtl@<version>) or drop simulator_backend: rtl.")
        if package_protocol(sim.raw, rtl_plan.BACKEND) != rtl_protocol.PROTOCOL_VERSION:
            raise RTLSetupError(
                f"{sim.name}@{sim.version} speaks testbench protocol "
                f"{package_protocol(sim.raw, rtl_plan.BACKEND)}; this core reads protocol "
                f"{rtl_protocol.PROTOCOL_VERSION}.")
        if sim.form == "docker" and not sim.image:
            raise RTLSetupError(f"{sim.name}@{sim.version} names no image (runtime.docker.image)")
        self._sim = sim
        self._batch = rtl_protocol.batch_capable(sim.raw)
        self._read_trace = (sim.raw or {}).get("read_trace") is True
        self._checkpoints = rtl_protocol.checkpoints_capable(sim.raw)
        self._memory_faults = (sim.raw or {}).get("memory_faults") is True
        self._family = rtl_plan.family(self._view)
        self._ck_path = None
        self._machine, arch, binary_key = self._select_design(sim)
        self._entry = arch
        self._design = str(arch.get("design") or arch.get("cpu") or self._arch)
        self._cores = max(1, int(arch.get("cores") or 1))
        if self._machine is not None:
            # A machines entry says what its design takes; the package's
            # top-level keys are those of its archs designs.
            self._read_trace = arch.get("read_trace") is True
            self._memory_faults = arch.get("memory_faults") is True
        if self._family == rtl_plan.MEMORY and not self._memory_faults:
            raise RTLSetupError(
                f"fault: memory: {sim.name}@{sim.version} writes no memory faults "
                f"{'on the ' + self._design + ' design ' if self._machine else ''}(its "
                f"manifest has no memory_faults: true); hfim-sim-rtl 0.6.0 and newer do on "
                f"PicoRV32 and openC906.")
        # The design's golden traces its caches' lines (archs.<arch>.cache_trace).
        self._cache_trace = arch.get("cache_trace") is True
        self._dcache = arch.get("dcache") is True
        self._mhcr_trace = arch.get("mhcr_trace") is True
        self._check_board(sim, arch)
        self._check_design(sim, arch)
        try:
            self._binary = sim.binary(binary_key)
        except SimulatorManifestError as e:
            raise RTLSetupError(str(e)) from None
        self._image_ref = sim.image if sim.form == "docker" else None
        self._ram = (int(str(arch.get("ram_base", "0x0")), 0),
                     int(str(arch.get("ram_size", "0x20000")), 0))
        build = self._inspect_image() if self._image_ref else self._inspect_binary()
        # The containers run the image by its id: a tag moved to another
        # image while the campaign runs changes nothing that runs.
        self._image = build if self._image_ref else None
        self._load_targets(self._targets_path(str(arch.get("targets") or "")))
        self._by_reg = {t.arch_reg: t.name for t in self._targets if t.arch_reg}
        self._by_core_reg = {(t.core, t.arch_reg): t.name for t in self._targets
                             if t.arch_reg and t.core is not None}
        if self._cores > 1 and sorted({c for c, _ in self._by_core_reg}) != list(range(self._cores)):
            raise RTLSetupError(
                f"the target list of the {self._design} design names the registers of cores "
                f"{sorted({c for c, _ in self._by_core_reg})}, not of its {self._cores} cores "
                f"(targets.json core)")
        try:
            if self._family == rtl_plan.REGISTER:
                self._chosen = rtl_plan.select_registers(
                    self._targets, self._view.target_registers,
                    core=self._candidates[0] if self._cores > 1 else None)
            elif self._family == rtl_plan.FLOP:
                self._chosen = rtl_plan.select(self._targets, self._view.target_elements)
            elif self._family in rtl_plan.CACHES:
                self._chosen = rtl_plan.select_cache(
                    self._targets, self._family,
                    str(arch.get("design") or arch.get("cpu") or self._arch))
            else:
                self._chosen = []
        except rtl_plan.PlanRefused as e:
            raise RTLSetupError(str(e)) from None
        # A replay (faultlist_csv) draws nothing: only a draw, or a valid
        # the campaign states, needs the line trace and layout.
        draws_valid = self._cache_lines() == "valid" and (
            not self._view.faultlist_csv or self._view.cache_lines is not None)
        if self._family in rtl_plan.CACHES and draws_valid and not self._cache_trace:
            raise RTLSetupError(
                f"fault: {self._family} with cache_lines: valid: the {self._arch} design of "
                f"{sim.name}@{sim.version} traces no cache line (its manifest has no "
                f"archs.{self._arch}.cache_trace: true; hfim-sim-rtl 0.7.0 on openC906 does). "
                f"Use cache_lines: all, or that package.")
        if self._family == rtl_plan.CACHE_L1D and draws_valid and not self._dcache:
            # 0.7.0 traces the D-cache's tags but gives no layout of its
            # lines, and reads the result from the RAM.
            raise RTLSetupError(
                f"fault: cache_l1d with cache_lines: valid: {sim.name}@{sim.version} gives no "
                f"layout of the D-cache's lines in its data array (its manifest has no "
                f"archs.{self._arch}.dcache: true; hfim-sim-rtl 0.8.0 does), so a valid line "
                f"has no bits to draw. Use cache_lines: all, or that package.")
        self._workers = self._testbench_limit(max(1, int(self._view.num_workers or 1)))
        self._output_dir = self._view.output_dir
        if self._view.elf_path:
            self._bind_elf(str(self._view.elf_path))
        self.identity = {
            "simulator": f"{sim.name}@{sim.version}",
            "form": sim.form,
            "image": self._image_ref,
            # The image's id (docker form), the one every container runs, or
            # the testbench's sha256 (native).
            ("image_id" if self._image else "binary_sha256"): build,
            "design": str(arch.get("design") or arch.get("cpu") or ""),
            "targets_sha256": self._targets_digest,
            "targets": len(self._targets),
            # A design chosen by its board (machines, hfim-sim-rtl 0.9.0)
            # and its cores; absent on a design chosen by its arch.
            **({"machine": self._machine, "cores": self._cores} if self._machine else {}),
        }
        if self._image:
            logger.info("RTL: image %s runs as %s; containers %s%s_*, label %s=%s",
                        self._image_ref, self._image, rtl_protocol.CONTAINER_PREFIX,
                        rtl_protocol.RUN_TOKEN, rtl_protocol.RUN_LABEL, rtl_protocol.RUN_TOKEN)
        if not _cleanup_registered:
            atexit.register(rtl_protocol.kill_live)
            _cleanup_registered = True

    @staticmethod
    def _testbench_limit(workers: int) -> int:
        """num_workers, at most HFIM_RTL_MAX_TESTBENCHES, and 1 in a Server
        Job or parallel worker: the testbenches this process may run at a
        time."""
        from fim.core.configuration.run_context import in_parallel_worker
        raw = os.environ.get(MAX_TESTBENCHES_ENV, "").strip()
        limit = None
        if raw:
            try:
                limit = int(raw)
            except ValueError:
                limit = 0
            if limit < 1:
                raise RTLSetupError(f"{MAX_TESTBENCHES_ENV}={raw!r}: give a whole number, 1 "
                                    f"or more")
        if in_parallel_worker():
            limit, why = min(limit or 1, 1), "a Server Job or parallel worker (FIM_WORKER_INDEX)"
        else:
            why = MAX_TESTBENCHES_ENV
        if limit is not None and workers > limit:
            logger.warning("RTL: num_workers %d, but %d testbench(es) at a time (%s)",
                           workers, limit, why)
            return limit
        return workers

    def _select_design(self, sim) -> Tuple[Optional[str], Dict[str, Any], str]:
        """The design a campaign runs (PROTOCOL.md, Design selection by
        machine): the manifest's machines.<board> entry when the campaign's
        board (board.yaml board.name) is one of its keys (hfim-sim-rtl
        0.9.0), the campaign's arch, when stated, being the entry's; else
        archs.<arch> as before. The board's name (None for an archs
        entry), the entry and the key of its testbench binary."""
        from fim.utils import board
        spec = board.board(self._config)
        name = str((spec.get("board") or {}).get("name") or "") if spec else ""
        machines = (sim.raw or {}).get("machines")
        entry = machines.get(name) if isinstance(machines, dict) and name else None
        if isinstance(entry, dict):
            stated = str(self._view.arch or "").strip()
            self._arch = str(entry.get("arch") or stated or rtl_plan.ARCH)
            if stated and stated != self._arch:
                raise RTLSetupError(
                    f"arch {stated}: board {name!r} is the {entry.get('design') or name} design of "
                    f"{sim.name}@{sim.version}, which is {self._arch} (machines.{name}.arch); "
                    f"state arch: {self._arch} or leave it unstated.")
            return name, dict(entry), str(entry.get("binary") or entry.get("design") or name)
        self._arch = rtl_plan.arch_of(self._view.arch, sim.archs)
        if self._arch not in sim.archs:
            raise RTLSetupError(
                f"arch {self._arch}: {sim.name}@{sim.version} verilates no design for it "
                f"(archs: {sorted(sim.archs)}); state the arch of the package's design "
                f"(arch: {' or '.join(sorted(sim.archs))}).")
        return None, dict(sim.archs.get(self._arch) or {}), self._arch

    def _check_design(self, sim, arch: Dict[str, Any]) -> None:
        """Refuse what the design does not take, before anything runs:
        num_cores other than its cores, a target_core outside them, a family
        or fault model its machines entry does not list (rocket4: bit flips
        in x1..x31 only), and injection_mode: breakpoint on a design whose
        golden records no arrivals (PicoRV32, openC906)."""
        v = self._view
        me = f"the {self._design} design of {sim.name}@{sim.version}"
        stated = v.num_cores if isinstance(v.num_cores, int) and not isinstance(
            v.num_cores, bool) else 1
        if stated != self._cores:
            if self._cores == 1:
                raise RTLSetupError(f"num_cores: {stated}; {me} has one core.")
            raise RTLSetupError(
                f"num_cores: {stated}; {me} has {self._cores} cores, so a campaign on it states "
                f"num_cores: {self._cores} (target_core chooses the core each fault lands on).")
        if self._cores > 1:
            from fim.utils.board import core_candidates
            try:
                self._candidates = list(core_candidates(self._config))
            except ValueError as e:
                raise RTLSetupError(str(e)) from None
            bad = [c for c in self._candidates if not 0 <= c < self._cores]
            if bad:
                raise RTLSetupError(f"target_core {bad[0]} is not a core of {me} (0 to "
                                    f"{self._cores - 1})")
        else:
            self._candidates = [0]
        families = arch.get("families")
        if isinstance(families, list) and self._family not in families:
            raise RTLSetupError(
                f"fault: {self._family}: {me} takes {', '.join(map(str, families))} faults only "
                f"(the integer registers x1..x31 of each core); its flip-flops, the memory, the "
                f"caches and the float registers are not targets in this version.")
        models = arch.get("models")
        model = rtl_protocol.TB_MODELS.get(v.fault_model.lower())
        if isinstance(models, list) and model not in models:
            raise RTLSetupError(
                f"fault_model: {v.fault_model}: {me} takes "
                f"{' and '.join('bit flips (single_bit_flip)' if m == 'bitflip' else str(m) for m in models)}"
                f" only; stuck-at faults are not on it in this version.")
        if self._breakpoint() and arch.get("arrivals") is not True:
            raise RTLSetupError(
                f"injection_mode: breakpoint: {me} records no arrivals at a symbol (its golden "
                f"takes no --arrival-addr; hfim-sim-rtl 0.9.0 does on rocket4), so it has no "
                f"breakpoint instant. Use injection_mode: icount, a clock cycle drawn uniformly "
                f"in the window.")

    def _check_board(self, sim, arch: Dict[str, Any]) -> None:
        """The board.yaml's board.name must be one the package simulates and,
        when the package has more than one design, the arch's own (its
        archs.<arch>.machine): a campaign names its design twice, by arch
        and by board, and both must agree."""
        from fim.utils import board
        spec = board.board(self._config)
        name = str((spec.get("board") or {}).get("name") or "") if spec else ""
        if name and name not in sim.boards:
            raise RTLSetupError(
                f"board {name!r} is not one {sim.name}@{sim.version} simulates "
                f"(manifest boards: {sim.boards or '[]'}). Use a board.yaml whose "
                f"board.name is one of those.")
        machine = str(arch.get("machine") or "")
        if self._machine is not None:
            return
        if name and machine and len(sim.archs) > 1 and name != machine:
            raise RTLSetupError(
                f"board {name!r} is not the {self._arch} design of {sim.name}@{sim.version} "
                f"(archs.{self._arch}.machine: {machine}); state the arch of the board's "
                f"design or use its board.yaml.")

    def _inspect_image(self) -> str:
        try:
            got = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}",
                                  self._image_ref],
                                 capture_output=True, text=True)
        except FileNotFoundError:
            raise RTLSetupError("the RTL backend runs its testbench in Docker, which this host "
                                "does not have") from None
        if got.returncode != 0:
            raise RTLSetupError(
                f"the docker image {self._image_ref} of {self._sim.name}@{self._sim.version} is not "
                f"on this host; install it with `hfim sim install {self._sim.name}` (or "
                f"--path <checkout>).")
        found = got.stdout.strip()
        first = _image_ids.setdefault(self._image_ref, found)
        if found != first:
            raise RTLSetupError(
                f"the docker image {self._image_ref} moved from {first} to {found} while this "
                f"campaign ran; its runs must all be on one image. Run the campaign again.")
        return first

    def _inspect_binary(self) -> str:
        """The native testbench's sha256; refused when it is not there."""
        if not os.path.isfile(self._binary) or not os.access(self._binary, os.X_OK):
            raise RTLSetupError(
                f"the testbench {self._binary} of {self._sim.name}@{self._sim.version} (native "
                f"form) is not an executable file; install it with `hfim sim install "
                f"{self._sim.name}` under HFIM_RUNTIME=native (or --path <checkout>).")
        from fim.core.artifacts.hashing import hex_file
        return hex_file(self._binary)

    def _targets_path(self, path: str) -> str:
        """The target list the manifest names (archs.<arch>.targets): as
        written when absolute, else under the form's root."""
        if not path:
            raise RTLSetupError(f"{self._sim.name}@{self._sim.version} names no target list "
                                f"(archs.{self._arch}.targets)")
        return path if os.path.isabs(path) else os.path.join(self._sim.root, path)

    def _load_targets(self, path: str) -> None:
        if not self._image:
            try:
                text = Path(path).read_text()
            except OSError as e:
                raise RTLSetupError(f"could not read the target list {path}: {e}") from None
            self._parse_targets(text, path)
            return
        got = subprocess.run(["docker", "run", "--rm", "--network", "none", "--name",
                              rtl_protocol.container_name(), "--label",
                              f"{rtl_protocol.RUN_LABEL}={rtl_protocol.RUN_TOKEN}",
                              self._image, "cat", path],
                             capture_output=True, text=True)
        if got.returncode != 0:
            raise RTLSetupError(f"could not read the target list {path} from {self._image_ref} "
                                f"({self._image}): {got.stderr.strip()[-300:]}")
        self._parse_targets(got.stdout, f"{path} in {self._image_ref} ({self._image})")

    def _parse_targets(self, text: str, where: str) -> None:
        try:
            self._targets, self._targets_digest = rtl_plan.parse_targets(text)
        except (ValueError, KeyError) as e:
            raise RTLSetupError(f"the target list {where} is unreadable: {e}") from None

    def _bind_elf(self, elf: str) -> None:
        from fim.core.gem5_observable import resolve_observable_vars
        from fim.utils.elf_parser import ELFParser
        if not os.path.isfile(elf):
            raise RTLSetupError(f"ELF {elf} does not exist")
        self._check_load_segments(elf)
        parser = ELFParser(elf)
        try:
            self._init_addr = parser.get_symbol_address("fim_init")
            parser.get_symbol_address("fim_exit")
        except Exception as e:
            raise RTLSetupError(
                f"{elf} has no fim_init/fim_exit ({e}); an RTL campaign needs an ELF built "
                f"with the HFIM SDK's fim_init()/fim_exit() markers.") from None
        outputs = self._view.observable_outputs
        vars_ = resolve_observable_vars(elf, outputs, include_witnesses=True) if outputs else ""
        self._observe = []
        for item in (p for p in vars_.split(",") if p):
            _, addr, size = item.rsplit(":", 2)
            self._observe.append((int(addr, 0), int(size)))
        if outputs and not self._observe:
            raise RTLSetupError(
                f"observable_outputs names no variable found in {elf}; the RTL backend "
                f"classifies from the declared observables only.")
        self._bind_cores(elf, parser)
        # __stack_top, the top of the live stack window (.stack-live): the
        # sp_min of the golden is its bottom.
        try:
            low, size = parser.get_stack_region()
            self._stack_top = low + size
        except Exception:
            try:
                self._stack_top = parser.get_symbol_address("__stack_top")
            except Exception:
                self._stack_top = None
        self._elf = elf

    def _bind_cores(self, elf: str, parser) -> None:
        """The addresses a design of several cores runs with (rocket4,
        machines entry with exit_addr, crash_addr, arrivals): fim_exit,
        whose retirement by any core ends a run (Zephyr's fim_exit is a
        wfi loop and writes no device); the program's fatal handler
        (z_fatal_error), whose retirement is a crash, when the ELF has
        one; the point of injection_mode: breakpoint (inject_at_symbol +
        inject_at_offset, or inject_at_addr), whose arrivals the golden
        records; and fim_cpu_hart, the program's CPU-to-hart map, read with
        the observed bytes when the ELF has it."""
        self._exit_addr = self._crash_addr = self._arrival_addr = None
        self._cpu_harts_at = None
        if self._machine is None:
            return
        e = self._entry
        if e.get("exit_addr") is True:
            self._exit_addr = parser.get_symbol_address("fim_exit")
        if e.get("crash_addr") is True and parser.has_symbol(CRASH_SYMBOL):
            self._crash_addr = parser.get_symbol_address(CRASH_SYMBOL)
        if self._breakpoint():
            v = self._view
            def _number(key, value):
                try:
                    return int(str(value), 0)
                except ValueError:
                    raise RTLSetupError(
                        f"injection_mode: breakpoint: {key} {value!r} is not a number "
                        f"(decimal or 0x hex)") from None
            offset = _number("inject_at_offset", v.inject_at_offset or 0)
            if v.inject_at_symbol:
                try:
                    base = parser.get_symbol_address(str(v.inject_at_symbol))
                except Exception as ex:
                    raise RTLSetupError(
                        f"injection_mode: breakpoint: inject_at_symbol {v.inject_at_symbol!r} "
                        f"is not in {elf} ({ex})") from None
            else:
                base = _number("inject_at_addr", v.inject_at_addr)
            self._arrival_addr = base + offset
        if parser.has_symbol(CPU_HARTS_SYMBOL):
            at = parser.get_symbol_address(CPU_HARTS_SYMBOL)
            self._cpu_harts_at = (at, 4 * self._cores)
            if (at, 4 * self._cores) not in self._observe:
                self._observe.append((at, 4 * self._cores))

    def _check_load_segments(self, elf: str) -> None:
        """Every loaded segment must lie in the board's RAM, and the entry
        must be the design's reset address. A design chosen by its board
        (rocket4) takes an entry anywhere in its RAM: its testbench writes a
        jump to it at the reset address when the ELF loads nothing there
        (PROTOCOL.md, rocket4, The machine)."""
        from elftools.elf.elffile import ELFFile
        lo, size = self._ram
        outside = []
        bits = 64 if self._arch.endswith("64") else 32
        with open(elf, "rb") as f:
            ef = ELFFile(f)
            if ef.elfclass != bits or ef["e_machine"] != "EM_RISCV":
                raise RTLSetupError(f"{elf} is not a {bits}-bit RISC-V ELF; the design is "
                                    f"RV{bits}.")
            entry = ef["e_entry"]
            jump = self._machine is not None and entry != lo
            if entry != lo and not (jump and lo <= entry < lo + size):
                raise RTLSetupError(f"{elf} enters at 0x{entry:x}; the design resets to "
                                    f"0x{lo:x}. Link the startup code there.")
            for seg in ef.iter_segments():
                if seg["p_type"] != "PT_LOAD" or not seg["p_memsz"]:
                    continue
                start, end = seg["p_paddr"], seg["p_paddr"] + seg["p_memsz"]
                if start < lo or end > lo + size:
                    outside.append(f"0x{start:x}-0x{end - 1:x}")
                elif jump and start < lo + BOOT_JUMP_BYTES:
                    raise RTLSetupError(
                        f"{elf} enters at 0x{entry:x} but loads 0x{start:x}-0x{end - 1:x}, where "
                        f"the design resets (0x{lo:x}): the testbench writes its jump to the entry "
                        f"only when the ELF loads nothing in its first {BOOT_JUMP_BYTES} bytes.")
        if outside:
            raise RTLSetupError(f"{elf} loads {', '.join(outside)}, outside the board's RAM "
                                f"0x{lo:x}-0x{lo + size - 1:x}.")

    # -- runs --------------------------------------------------------------

    def _argv(self, max_cycles: int, fault=None, read_trace: bool = False,
              checkpoints_out: bool = False, memory_golden: bool = False,
              cache_golden: bool = False, mhcr_golden: bool = False) -> List[str]:
        golden = fault is None
        return rtl_protocol.argv(self._image, self._binary, self._elf, max_cycles=max_cycles,
                                 init_addr=self._init_addr, observe=self._observe, fault=fault,
                                 read_trace=read_trace, checkpoints_out=checkpoints_out,
                                 checkpoints=self._ck_path if fault is not None else None,
                                 early_stop=EARLY_STOP, sp_min=memory_golden,
                                 ram_trace=memory_golden, cache_trace=cache_golden,
                                 mhcr_trace=mhcr_golden, exit_addr=self._exit_addr,
                                 crash_addr=self._crash_addr,
                                 arrival_addr=self._arrival_addr if golden else None,
                                 dcache_check=golden and self._entry.get("dcache_check") is True
                                 and self._machine is not None)

    def _cache_lines(self) -> str:
        """cache_lines of a cache campaign: valid (the default, as on gem5) or all."""
        return str(self._view.cache_lines or "valid")

    def _capture_state(self, observed: Dict[int, bytes]):
        outputs = self._view.observable_outputs
        if not outputs:
            return None
        from fim.analysis.observable_state import ObservableState
        from fim.utils.elf_parser import ELFParser
        variables = [v for v in outputs.get("variables", []) or [] if v.get("compare") is not False]
        try:
            return ObservableState.capture(
                gdb_controller=_DumpReader(observed), elf_parser=ELFParser(self._elf),
                variable_specs=variables or None,
                memory_region_specs=outputs.get("memory_regions") or None)
        except Exception as e:
            logger.warning("RTL observable state not captured: %s", e)
            return None

    def run_golden(self, benchmark_elf: str, timeout: int,
                   checkpoint_locations: Optional[List[str]] = None) -> GoldenResult:
        if checkpoint_locations:
            raise RTLSetupError("the RTL backend takes no checkpoints; remove checkpoint_locations")
        if benchmark_elf != self._elf:
            self._bind_elf(benchmark_elf)
        cap = int(self._view.max_instructions or GOLDEN_MAX_CYCLES)
        # The checkpoints go beside trace.json: in the golden's directory,
        # which run_golden makes the output directory, whatever the
        # campaign's rtl_checkpoints says, since one Golden serves both.
        ck_file = (os.path.join(self._output_dir, CHECKPOINTS_FILE)
                   if self._checkpoints else None)
        if ck_file:
            Path(ck_file).parent.mkdir(parents=True, exist_ok=True)
        try:
            # A package that writes memory faults also gives, on every
            # golden, the lowest sp from fim_init (.stack-live) and the RAM
            # words it reads (prune_unread_memory), and one that traces the
            # caches each L1 line's valid bit and tag (cache_lines: valid)
            # and, hfim-sim-rtl 0.8.0, the MHCR the program runs with:
            # one Golden serves every family.
            run = rtl_protocol.run(self._argv(cap, read_trace=self._read_trace,
                                              checkpoints_out=bool(ck_file),
                                              memory_golden=self._memory_faults,
                                              cache_golden=self._cache_trace,
                                              mhcr_golden=self._mhcr_trace),
                                   float(timeout), checkpoints_to=ck_file)
        except rtl_protocol.TestbenchError as e:
            raise RTLSetupError(f"RTL golden: {e}") from None
        if run.status != "completed":
            raise RTLSetupError(
                f"RTL golden did not complete: {run.status}"
                f"{' (' + run.crash_reason + ')' if run.crash_reason else ''} after {run.cycles} "
                f"cycles; a golden must reach fim_exit within {cap} cycles (max_instructions).")
        if run.exit_code != 0:
            raise RTLSetupError(f"RTL golden exited with fim_exit({run.exit_code}); the "
                                f"fault-free run must exit with 0.")
        if run.fim_init_cycle is None:
            raise RTLSetupError(f"RTL golden never fetched fim_init (0x{self._init_addr:x}); the "
                                f"injection window has no start.")
        state = self._capture_state(run.observed)
        if self._view.observable_outputs and state is None:
            raise RTLSetupError("RTL golden read no declared observable")
        reads = run.record.get("read_trace") if self._read_trace else None
        if self._read_trace and not (isinstance(reads, dict) and "never_read" in reads):
            raise RTLSetupError(f"RTL golden: {self._sim.name}@{self._sim.version} declares "
                                f"read_trace but its testbench reported none")
        mhcr = run.record.get("mhcr") if self._mhcr_trace else None
        if self._mhcr_trace and not isinstance(mhcr, dict):
            raise RTLSetupError(f"RTL golden: {self._sim.name}@{self._sim.version} declares "
                                f"mhcr_trace but its testbench reported no MHCR")
        self._check_dcache(run.record)
        incomplete = rtl_plan.pending_problem(run.record)
        if incomplete:
            raise RTLSetupError(f"RTL golden: {incomplete}, so the golden's result is "
                                f"incomplete and no row can be compared with it.")
        cores = self._cores_trace(run)
        trace = {
            "total_instructions": run.cycles, "fim_init_icount": run.fim_init_cycle,
            "fim_exit_icount": run.cycles, "fim_exit_seen": True,
            "end_reason": "exit", "exit_code": 0,
            "golden_execution_time": run.wall_seconds,
            "icount_origin": "reset release",
            "icount_convention": "clock cycles: cycle 0 is the first rising edge with resetn "
                                 "high; total_instructions is the cycle of the exit write, "
                                 "fim_init_icount the cycle of the first fetch of fim_init",
            # The targets the golden never reads (a fault there is masked):
            # the draw leaves them out (RTL_MEASUREMENT_VERSION 2).
            "rtl": dict(self.identity, read_trace=reads, checkpoints=self._checkpoint_record(ck_file),
                        **({"ram_trace": run.record.get("ram_trace")}
                           if self._memory_faults else {}),
                        **({"cache_trace": run.record.get("cache_trace")}
                           if self._cache_trace else {}),
                        # The MHCR the program ran with (RTL_MEASUREMENT_VERSION 6).
                        **({"mhcr": mhcr} if self._mhcr_trace else {}),
                        # A design of several cores: each core's count, the
                        # arrivals at the breakpoint's point and the proof
                        # of the observed reading (RTL_MEASUREMENT_VERSION 8).
                        **cores.pop("rtl", {})),
        }
        # window_hits (the arrivals in the window, the count FaultlistBuilder
        # draws a breakpoint's hit from) and cpu_harts (fim_cpu_hart).
        trace.update(cores)
        trace.update(self._stack_envelope(run.record))
        # The bytes the program wrote to the UART (openC906; PicoRV32 has
        # none): the golden's output, as QEMU's console is.
        return GoldenResult(output=_uart(run), total_instructions=run.cycles,
                            fim_init_icount=run.fim_init_cycle, checkpoint_dir="", trace=trace,
                            observable_state=state.to_dict() if state is not None else None,
                            fim_exit_icount=run.cycles, execution_time=run.wall_seconds)

    def _cores_trace(self, run) -> Dict[str, Any]:
        """What the golden of a design of several cores adds to trace.json
        (empty on one core): under `rtl` each core's record (`cores`), the
        cores of fim_init and of the end, the testbench's proof of the
        observed reading (`dcache_check`, refused when it fails) and, with
        injection_mode: breakpoint, the arrivals at the point in the
        injection window (from the first retirement of fim_init by any core
        to the end); beside it `window_hits`, their count at the point, and
        `cpu_harts`, the program's CPU-to-hart map (fim_cpu_hart)."""
        if self._machine is None:
            return {}
        record = run.record
        sim = f"{self._sim.name}@{self._sim.version}"
        cores = record.get("cores")
        if not isinstance(cores, list) or len(cores) != self._cores:
            raise RTLSetupError(f"RTL golden: {sim} reported no record of its {self._cores} "
                                f"cores (cores)")
        rtl: Dict[str, Any] = {"cores": cores, "fim_init_core": record.get("fim_init_core"),
                               "exit_core": record.get("exit_core")}
        if self._entry.get("dcache_check") is True:
            check = record.get("dcache_check")
            if not isinstance(check, dict):
                raise RTLSetupError(f"RTL golden: {sim} declares dcache_check but its testbench "
                                    f"reported none")
            why = rtl_plan.check_problem(check)
            if why:
                raise RTLSetupError(
                    f"RTL golden: the testbench's check of the observed reading fails ({why}, "
                    f"dcache_check), so a result read through the D-caches may be wrong.")
            rtl["dcache_check"] = check
        out: Dict[str, Any] = {"rtl": rtl}
        if self._arrival_addr is not None:
            raw = record.get("arrivals")
            where = (f"{self._view.inject_at_symbol}" if self._view.inject_at_symbol
                     else f"0x{self._arrival_addr:x}")
            if not isinstance(raw, list):
                raise RTLSetupError(f"RTL golden: {sim} reported no arrivals at {where} "
                                    f"(--arrival-addr)")
            if record.get("arrivals_truncated"):
                raise RTLSetupError(
                    f"RTL golden: the cores reach {where} more than the {len(raw)} times the "
                    f"testbench records (arrivals_truncated), so an arrival drawn could not be "
                    f"placed. Choose a point the program reaches fewer times.")
            lo, hi = int(run.fim_init_cycle), int(run.cycles)
            window = [[int(c), int(k)] for c, k in raw if lo <= int(c) < hi]
            if not window:
                raise RTLSetupError(
                    f"RTL golden: no core reaches {where} (0x{self._arrival_addr:x}) between "
                    f"fim_init (cycle {lo}) and the end (cycle {hi}), so injection_mode: "
                    f"breakpoint has no instant.")
            rtl["arrivals"] = {"address": hex(self._arrival_addr),
                               "symbol": self._view.inject_at_symbol,
                               "offset": int(str(self._view.inject_at_offset or 0), 0),
                               "window": window, "total": len(raw),
                               "per_core": [sum(1 for _, k in window if k == c)
                                            for c in range(self._cores)]}
            out["window_hits"] = {hex(self._arrival_addr): len(window)}
        harts = self._cpu_harts(run.observed)
        if harts is not None:
            out["cpu_harts"] = harts
            if harts != list(range(self._cores)):
                logger.warning(
                    "RTL: the program's CPU-to-hart map (fim_cpu_hart) is %s: CPU i of the "
                    "program is not core i, so target_core k is Zephyr's CPU %s", harts,
                    ", ".join(f"{harts.index(k) if k in harts else '?'} for k={k}"
                              for k in range(self._cores)))
        return out

    def _cpu_harts(self, observed: Dict[int, bytes]) -> Optional[List[int]]:
        """fim_cpu_hart as the run left it (entry i: the hart CPU i runs
        on), or None when the ELF has none."""
        if self._cpu_harts_at is None:
            return None
        at, size = self._cpu_harts_at
        data = observed.get(at)
        if data is None or len(data) < size:
            return None
        return [int.from_bytes(data[i:i + 4], "little") for i in range(0, size, 4)]

    def _check_dcache(self, record: Dict[str, Any]) -> None:
        """Refuse a golden whose result this package cannot read. A package
        before hfim-sim-rtl 0.8.0 (no archs.<arch>.dcache: true) reads the
        observed bytes from the RAM: a program that turns openC906's
        D-cache on leaves its last stores in dirty lines, and the result
        read from the RAM is wrong. The golden's D-cache line trace (0.7.0)
        shows it: a line filled means the D-cache was on. Without that
        trace (before 0.7.0) nothing tells, and the golden says so."""
        if self._dcache:
            return
        sim = f"{self._sim.name}@{self._sim.version}"
        why = rtl_plan.dcache_unread(record.get("cache_trace") if self._cache_trace else None)
        if why:
            # A program that cleans the D-cache before fim_exit leaves the
            # RAM right, but the line trace cannot tell it from one that
            # does not: both are refused.
            raise RTLSetupError(
                f"RTL golden: {why}, and {sim} reads the result from the RAM, not through the "
                f"D-cache: a store still in a dirty line is not there, and the line trace cannot "
                f"tell whether the program cleans the D-cache before fim_exit, so the result "
                f"may be wrong. Use hfim-sim-rtl 0.8.0 or newer, which reads the result through "
                f"the D-cache, or keep the D-cache off (MHCR.DE 0).")
        if why is None and str(self.identity.get("design")) == "c906":
            logger.warning(
                "RTL: %s traces neither the MHCR nor openC906's D-cache lines: if the program "
                "turns the D-cache on, the result is read from the RAM and can miss a store "
                "still in a dirty line. hfim-sim-rtl 0.8.0 reads it through the D-cache.", sim)

    def _stack_envelope(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """trace.json's stack envelope, the window of section: .stack-live
        (MemoryCampaign._load_golden_sp_envelope): the lowest sp the
        testbench read at the end of any cycle from fim_init to the end
        (record sp_min, hfim-sim-rtl 0.6.0) and __stack_top. Exact, as
        QEMU's sp probes are, so it carries their own method name's
        meaning under STACK_SP_METHOD. Empty without both."""
        raw = record.get("sp_min") if self._memory_faults else None
        if not isinstance(raw, str) or self._stack_top is None:
            return {}
        sp_min = int(raw, 0)
        if not sp_min <= self._stack_top:
            return {}
        return {"stack_sp_min": sp_min, "stack_sp_initial": self._stack_top,
                "stack_sp_method": STACK_SP_METHOD}

    @staticmethod
    def _checkpoint_record(path: Optional[str]) -> Optional[Dict[str, Any]]:
        """trace.json's rtl.checkpoints: the file beside it and its sha256,
        or None (the package takes no checkpoints)."""
        if not path:
            return None
        from fim.core.artifacts.hashing import hex_file
        return {"file": CHECKPOINTS_FILE, "sha256": hex_file(path),
                "bytes": os.path.getsize(path)}

    def restore_checkpoint(self, checkpoint_name: str) -> None:
        raise RTLSetupError("the RTL backend restores its own checkpoints (rtl_checkpoints)")

    def set_golden_dir(self, golden_dir: Optional[str]) -> None:
        """The Golden the rows run against (base_campaign, before the first
        row): its checkpoint file, when the campaign wants it
        (rtl_checkpoints), the package takes checkpoints, and the file is
        the one its trace.json names, taken on this testbench. Else every
        row runs from reset, as before. A cache_l1d campaign warns here,
        drawn or replayed, when the golden's MHCR says the D-cache is not on
        over the whole injection window (rtl_plan.dcache_warning)."""
        self._ck_path = None
        try:
            trace = json.loads((Path(golden_dir) / "trace.json").read_text()) if golden_dir else {}
        except (OSError, ValueError):
            trace = {}
        rtl = trace.get("rtl") if isinstance(trace, dict) else None
        # injection_mode: breakpoint: the golden's arrivals, which the rows'
        # hits name (check_replay refuses a golden without them).
        self._arrivals = (rtl_plan.arrivals_of((rtl or {}).get("arrivals"))
                          if self._breakpoint() and isinstance(rtl, dict) else None)
        self._arrivals_record = ((rtl or {}).get("arrivals")
                                 if self._breakpoint() and isinstance(rtl, dict) else None)
        if self._family == rtl_plan.CACHE_L1D and golden_dir:
            note = rtl_plan.dcache_warning(rtl)
            if note:
                logger.warning("RTL: %s.", note)
        if self._view.rtl_checkpoints is False or not self._checkpoints or not golden_dir:
            return
        why = None
        record = (rtl or {}).get("checkpoints") if isinstance(rtl, dict) else None
        path = os.path.join(str(golden_dir), CHECKPOINTS_FILE)
        build = "image_id" if self._image else "binary_sha256"
        if not isinstance(record, dict):
            why = "its golden has none (measured by an older core or package)"
        elif (rtl or {}).get(build) != self.identity.get(build):
            why = f"they were taken on another testbench ({build} {(rtl or {}).get(build)})"
        elif not os.path.isfile(path):
            why = f"{path} is missing"
        else:
            from fim.core.artifacts.hashing import hex_file
            if hex_file(path) != record.get("sha256"):
                why = f"{path} is not the file the golden's trace.json names"
        if why:
            logger.info("RTL: every row runs from reset: no checkpoints, %s", why)
            return
        self._ck_path = path
        logger.info("RTL: rows start from the golden's checkpoints (%s), early stop after %d",
                    path, EARLY_STOP)

    # -- the fault list ----------------------------------------------------

    def set_golden_trace(self, rtl: Optional[Dict[str, Any]]) -> None:
        """The golden's trace.json `rtl` record, before the draw."""
        reads = (rtl or {}).get("read_trace")
        self._golden_reads = reads if isinstance(reads, dict) else None
        self._golden_rtl = rtl if isinstance(rtl, dict) else None

    def set_memory_target(self, start: int, end: int, size: int, bits: int) -> None:
        """A memory campaign's window [start, end), as MemoryCampaign
        resolved it from the ELF, its access in bytes and the bits a fault
        is drawn from (FaultlistBuilder.generate, before the draw)."""
        self._memory = (int(start), int(end), int(size), int(bits))

    def draw_faultlist(self, prng, num: int, window: Tuple[int, int],
                       with_replacement: bool = True) -> List[Any]:
        """The campaign's seeded draw (FaultlistBuilder.generate): uniform over
        every bit of the chosen targets, but the pruned ones
        (rtl_plan.prune, include_pruned_targets), and every cycle of the
        window; for memory, over every access of the window and its bits
        (rtl_plan.draw_memory). Also written as faultlist.csv, the form
        faultlist_csv replays, beside the target list it was drawn from and
        what was pruned."""
        from fim.campaigns.base_campaign import FaultSpec
        # The golden's total is the cycle its exit write is on the bus: the
        # run ends there, so the last cycle a fault can land is the one before.
        window = (int(window[0]), int(window[1]) - 1)
        # A stuck-at is a permanent fault: it holds from the window's start,
        # and only its bit is drawn (RTL_MEASUREMENT_VERSION 3).
        permanent = self._view.fault_model.lower() not in rtl_plan.FLIP_MODELS
        Path(self._output_dir).mkdir(parents=True, exist_ok=True)
        if self._family == rtl_plan.MEMORY:
            return self._draw_memory(prng, int(num), window, with_replacement, permanent)
        if self._family in rtl_plan.CACHES:
            return self._draw_cache(prng, int(num), window, with_replacement, permanent)
        include = rtl_plan.include_pruned(self._view.include_pruned_targets)
        reads = self._golden_reads
        if reads and self._cores > 1:
            # The draw prunes one core's registers for every core: a read
            # trace of one core would leave out a register another core
            # reads. Nothing is pruned as never read on several cores.
            logger.warning("RTL: the golden's read trace is not used on a design of several "
                           "cores: nothing is pruned as never read")
            reads = None
        kept, pruned = rtl_plan.prune(self._chosen, reads.get("never_read") if reads else None,
                                      include)
        # A design of several cores: the core of each fault, drawn after its
        # register, bit and cycle (rtl_plan.draw), among target_core's.
        cores = self._candidates if self._cores > 1 else ()
        try:
            drawn = rtl_plan.draw(prng, int(num), kept, window, with_replacement,
                                  permanent=permanent, cores=cores)
        except rtl_plan.PlanRefused as e:
            raise RTLSetupError(str(e)) from None
        on = [f[3] for f in drawn] if cores else None
        drawn = [f[:3] for f in drawn]
        # A register row names the ISA register (xN), as QEMU's does; the
        # state element that holds it goes to the evidence.
        if self._family == rtl_plan.REGISTER:
            names = {t.name: t.arch_reg for t in self._chosen}
            drawn = [(names[name], bit, cycle) for name, bit, cycle in drawn]
        rtl_plan.write_csv(os.path.join(self._output_dir, "faultlist.csv"), drawn, self._family,
                           cores=on)
        self._write_json(os.path.join(self._output_dir, "rtl_targets.json"), {
            "sha256": self._targets_digest, "form": self._sim.form, "image": self._image_ref,
            "image_id": self._image,
            "family": self._family,
            "chosen": [t.name for t in self._chosen],
            # Every bit of the chosen targets; `bits` is what the draw
            # picked from. The pruned difference is masked by construction,
            # so results.txt rescales the rates by bits / chosen_bits. On a
            # design of several cores the population is the chosen
            # registers of every core target_core allows: the bits of one
            # core's (the draw picks the register and bit there) times the
            # cores (the core is drawn after them, uniform).
            "chosen_bits": sum(t.width * t.depth for t in self._chosen) * max(1, len(cores)),
            "include_pruned_targets": sorted(include),
            # The golden's read trace, or null: the package's testbench has
            # none (before hfim-sim-rtl 0.3.0) and nothing is pruned as never read.
            "read_trace": reads,
            "pruned": pruned,
            "drawn_from": [t.name for t in kept],
            "bits": sum(t.bits for t in kept) * max(1, len(cores)),
            "window": list(window),
            **self._mhcr_record(),
            # A design of several cores: its cores, the ones target_core
            # allows (each fault's core is drawn among them), and the
            # register targets of the first, which the draw picks from.
            **({"cores": self._cores, "target_core": list(self._candidates),
                "registers": sorted((t.arch_reg for t in self._chosen), key=lambda r: int(r[1:])),
                "bits_per_core": sum(t.bits for t in kept)} if cores else {}),
            "targets": self._target_records()})
        return [FaultSpec(index=i, instruction_count=cycle, target_type=self._family,
                          target_name=name, bit_position=bit,
                          target_core=on[i] if on is not None else None)
                for i, (name, bit, cycle) in enumerate(drawn)]

    def _write_breakpoint_population(self) -> None:
        """rtl_targets.json of injection_mode: breakpoint, where
        FaultlistBuilder draws the rows (draw_faultlist does not run): the
        population they are drawn from, every (arrival, core, register,
        bit) uniform, from the golden's arrivals at the point, the cores
        target_core allows and the chosen registers; or, for a replayed
        faultlist, the population its rows name points of."""
        a = self._arrivals
        rec = self._arrivals_record if isinstance(self._arrivals_record, dict) else {}
        regs = sorted((t.arch_reg for t in self._chosen), key=lambda r: int(r[1:]))
        width = self._chosen[0].width if self._chosen else 0
        n = len(a.window) if a is not None else 0
        self._write_json(os.path.join(self._output_dir, "rtl_targets.json"), {
            "sha256": self._targets_digest, "form": self._sim.form, "image": self._image_ref,
            "image_id": self._image, "family": self._family,
            "population": rtl_plan.BREAKPOINT,
            "replayed": bool(self._view.faultlist_csv),
            "point": {"symbol": self._view.inject_at_symbol,
                      "offset": int(str(self._view.inject_at_offset or 0), 0),
                      "address": hex(self._arrival_addr) if self._arrival_addr is not None else None},
            "arrivals": n, "arrivals_per_core": rec.get("per_core"),
            "cores": self._cores,
            "target_core": "arriving" if self._arriving() else list(self._candidates),
            "registers": regs, "register_bits": width,
            # Every fault the draw can make: an arrival, a core (none drawn
            # with arriving: the arrival's), a register and a bit, each
            # uniform and drawn apart.
            "faults": n * (1 if self._arriving() else len(self._candidates)) * len(regs) * width,
            "targets": self._target_records()})

    def _mhcr_record(self) -> Dict[str, Any]:
        """rtl_targets.json's `mhcr`: the MHCR the golden ran with (its
        rtl.mhcr, hfim-sim-rtl 0.8.0), null when the golden has none; no key
        when the design traces no MHCR (PicoRV32, an older package)."""
        if not self._mhcr_trace:
            return {}
        return {"mhcr": (self._golden_rtl or {}).get("mhcr")}

    def _target_records(self) -> List[Dict[str, Any]]:
        """rtl_targets.json's copy of the target list: name, width, kind and
        the arch_reg, depth and family a target has."""
        return [dict({"name": t.name, "width": t.width, "kind": t.element},
                     **({"core": t.core} if t.core is not None else {}),
                     **({"arch_reg": t.arch_reg} if t.arch_reg else {}),
                     **({"depth": t.depth, "family": t.family} if t.memory else {}))
                for t in self._targets]

    def _draw_cache(self, prng, num: int, window: Tuple[int, int], with_replacement: bool,
                    permanent: bool) -> List[Any]:
        """The cache draw: every bit of the family's data array (cache_lines:
        all, rtl_plan.draw over its memories) or a bit of a line valid at the
        fault's cycle in the golden (valid, rtl_plan.draw_valid_lines). The
        row names the word and its bit; rtl_targets.json says, for valid,
        which line each row hits and the golden's tag."""
        from fim.campaigns.base_campaign import FaultSpec
        how = self._cache_lines()
        chosen_bits = sum(t.width * t.depth for t in self._chosen)
        record: Dict[str, Any] = {
            "sha256": self._targets_digest, "form": self._sim.form, "image": self._image_ref,
            "image_id": self._image, "family": self._family, "cache_lines": how,
            "chosen": [t.name for t in self._chosen], "chosen_bits": chosen_bits,
            "window": list(window)}
        # The MHCR the golden ran with (hfim-sim-rtl 0.8.0), and for
        # cache_l1d what it means: no warning with the D-cache on over the
        # whole window.
        record.update(self._mhcr_record())
        note = (rtl_plan.dcache_warning(self._golden_rtl)
                if self._family == rtl_plan.CACHE_L1D else None)
        if note:
            record["warning"] = note
        try:
            if how == "all":
                drawn = rtl_plan.draw(prng, num, self._chosen, window, with_replacement,
                                      permanent=permanent)
                record.update(bits=chosen_bits, drawn_from=record["chosen"])
            else:
                lines = rtl_plan.cache_lines((self._golden_rtl or {}).get("cache_trace"),
                                             self._family, self._chosen, window[1])
                drawn = rtl_plan.draw_valid_lines(prng, num, lines, window, with_replacement,
                                                  permanent=permanent, note=note)
                # The population is conditioned (faults in lines holding
                # data at their cycle), as gem5's cache_lines: valid: no
                # rescaling to the whole array.
                line_bits = lines.line_bits(0)
                # Each (valid line, cycle) pair alike (hfim 1.25.2): a
                # record of hfim 1.25.1 has no valid_draw (the cycle first).
                record["valid_draw"] = "line_cycle"
                record.update(bits=chosen_bits, lines={
                    "sets": lines.sets, "ways": lines.ways, "line_bits": line_bits,
                    "valid_lines_in_golden": len(lines.valid),
                    # The testbench's check of the layout (a failed one
                    # refuses the draw, rtl_plan.cache_lines).
                    "check": lines.check,
                    **({"dirty_lines_in_golden": len(lines.dirty)}
                       if lines.dirty is not None else {})},
                    rows=[dict(f[3], injection_id=i + 1, address=hex(f[3]["address"]),
                               tag=hex(f[3]["tag"])) for i, f in enumerate(drawn)])
        except rtl_plan.PlanRefused as e:
            raise RTLSetupError(str(e)) from None
        rtl_plan.write_csv(os.path.join(self._output_dir, "faultlist.csv"), drawn, self._family)
        self._write_json(os.path.join(self._output_dir, "rtl_targets.json"),
                         dict(record, targets=self._target_records()))
        return [FaultSpec(index=i, instruction_count=f[2], target_type=self._family,
                          target_name=f[0], bit_position=f[1])
                for i, f in enumerate(drawn)]

    def _draw_memory(self, prng, num: int, window: Tuple[int, int], with_replacement: bool,
                     permanent: bool) -> List[Any]:
        """The memory draw: the window, access and bits of the campaign
        (set_memory_target), every access in it unless prune_unread_memory
        leaves out those the golden never reads (its ram_trace)."""
        from fim.campaigns.base_campaign import FaultSpec
        if self._memory is None:
            raise RTLSetupError("fault: memory: the campaign resolved no memory window")
        start, end, size, bits = self._memory
        count = max(0, (end // size * size - (start + size - 1) // size * size) // size)
        unread = None
        if self._view.prune_unread_memory:
            trace = (self._golden_rtl or {}).get("ram_trace")
            unread = rtl_plan.unread_accesses(trace, (start, end), size)
            if unread is None:
                raise RTLSetupError(
                    "prune_unread_memory: the golden has no RAM read trace (ram_trace, "
                    "hfim-sim-rtl 0.6.0); run the golden again on such a package.")
        try:
            drawn = rtl_plan.draw_memory(prng, num, (start, end), size, bits, window,
                                         with_replacement, permanent=permanent,
                                         multi_bit_count=int(self._view.multi_bit_count or 1),
                                         unread=unread)
        except rtl_plan.PlanRefused as e:
            raise RTLSetupError(str(e)) from None
        rtl_plan.write_csv(os.path.join(self._output_dir, "faultlist.csv"), drawn, rtl_plan.MEMORY)
        kept = count - len(unread or ())
        self._write_json(os.path.join(self._output_dir, "rtl_targets.json"), {
            "sha256": self._targets_digest, "form": self._sim.form, "image": self._image_ref,
            "image_id": self._image, "family": rtl_plan.MEMORY,
            "memory": {"start": hex(start), "end": hex(end), "access": size,
                       "accesses": count, "bits_per_access": bits},
            # The population as a flop campaign's: every bit of every access
            # of the window, and the bits drawn from (the same unless
            # prune_unread_memory left out the accesses never read).
            "chosen_bits": count * bits,
            "prune_unread_memory": bool(self._view.prune_unread_memory),
            "pruned": [{"address": hex(a), "why": "never_read", "bits": "all"}
                       for a in sorted(unread or ())],
            "bits": kept * bits,
            "window": list(window),
            **self._mhcr_record()})
        return [FaultSpec(index=i, instruction_count=cycle, target_type=rtl_plan.MEMORY,
                          target_name=f"0x{address:x}", bit_position=picked[0],
                          bit_positions=list(picked) if len(picked) > 1 else None)
                for i, (address, picked, cycle) in enumerate(drawn)]

    def set_golden_top(self, top: Optional[int]) -> None:
        self._golden_top = int(top) if top else None

    def check_replay(self, faults) -> List[str]:
        """Refuse a faultlist with any row the design cannot run, naming
        every one, before the first injection. In injection_mode:
        breakpoint every row names an arrival the golden recorded at the
        campaign's point."""
        if self._breakpoint():
            a = self._arrivals
            if a is None or a.address != self._arrival_addr:
                where = (f"{self._view.inject_at_symbol} (0x{self._arrival_addr:x})"
                         if self._arrival_addr is not None else "the point")
                raise rtl_plan.PlanRefused(
                    f"injection_mode: breakpoint: the golden records no arrivals at {where} "
                    f"(trace.json rtl.arrivals"
                    f"{', it records them at ' + hex(a.address) if a is not None else ''}); run "
                    f"the golden again with this campaign's inject_at_symbol.")
        if self._breakpoint():
            self._write_breakpoint_population()
        problems = rtl_plan.check_replay(faults, self._targets, self._golden_top, self._family,
                                         self._ram, self._access_size(),
                                         design_cores=self._cores,
                                         candidates=self._candidates if self._cores > 1 else None,
                                         arrivals=self._arrivals if self._breakpoint() else None,
                                         arriving=self._arriving())
        if problems:
            raise rtl_plan.PlanRefused(
                "the RTL backend cannot replay this faultlist:\n  - " + "\n  - ".join(problems))
        self._faults = list(faults)
        self._position = {f.index: i for i, f in enumerate(self._faults)}
        self._stop_pool()
        self._done = set()
        return []

    def set_instruction_budget(self, budget: Optional[int]) -> None:
        """The cycle from reset release at which a run is a hang."""
        self._budget = int(budget) if budget else None

    def prepare_injection(self, fault_spec) -> None:
        self._spec = fault_spec
        self._core = None

    def _access_size(self) -> int:
        from fim.utils.config import memory_word_bytes
        return int(memory_word_bytes(self._config))

    def inject_register_fault(self, reg_name: str, faulty_value: int,
                              instruction_count: int = 0) -> Tuple[int, int]:
        """Stage one fault on a state element (flop) or on the one that
        holds an ISA register (register: xN). `faulty_value` is the
        faultlist's mask, as on the other replay backends; the testbench
        writes it at the cycle."""
        mask = int(faulty_value)
        if mask <= 0 or mask & (mask - 1):
            raise RTLSetupError(f"the RTL testbench writes one bit per fault; mask {mask:#x}")
        index = getattr(self._spec, "index", None)
        name = str(reg_name)
        core = self._core
        if self._cores > 1 and (core is None or self._arriving()):
            core = self._row_core(self._spec)
        target = self._element(name, core)
        cycle, arrival = self._cycle(int(instruction_count), getattr(self._spec, "hit_instance", 0))
        self._pending = {"id": (index + 1) if index is not None else 0,
                         "index": index, "name": name, "target": target,
                         "cycle": cycle, "mask": mask, "core": core, "arrival": arrival,
                         "arriving": self._arriving(),
                         "tb": self._tb_fault(target, mask.bit_length() - 1, cycle)}
        return 0, mask

    def _row_core(self, f) -> Optional[int]:
        """The core a row's fault lands on (a design of several cores): its
        target_core, else the first the campaign's target_core allows, as
        base_campaign.injection_core picks it; None on one core."""
        if self._cores <= 1:
            return None
        if self._arriving():
            # target_core: arriving: the core of the row's arrival.
            return self._cycle(int(f.instruction_count), getattr(f, "hit_instance", 0))[1][1]
        core = getattr(f, "target_core", None)
        return int(core) if core is not None else self._candidates[0]

    def _arriving(self) -> bool:
        """target_core: arriving (breakpoint mode): each fault on the core
        whose arrival it is, known from the golden before the run."""
        return self._view is not None and self._view.target_core == "arriving"

    def _cycle(self, instruction_count: int, hit) -> Tuple[int, Optional[Tuple]]:
        """The cycle a row's fault is written at, and in injection_mode:
        breakpoint the arrival it is (cycle, core, every core arriving on
        that cycle): the golden's hit_instance-th arrival at the point,
        whose address the row's instruction_count holds (check_replay)."""
        if not self._breakpoint():
            return int(instruction_count), None
        if self._arrivals is None:
            raise RTLSetupError("injection_mode: breakpoint: the golden's arrivals are not loaded "
                                "(check_replay runs first)")
        arrival = self._arrivals.at(int(hit or 0))
        return arrival[0], arrival

    def inject_memory_fault(self, address: int, faulty_value: int, size: int,
                            instruction_count: int = 0) -> Tuple[int, int]:
        """Stage one memory fault: the bits of `faulty_value` (the mask) in
        the `size` bytes at `address` of the testbench's RAM."""
        if self._family != rtl_plan.MEMORY:
            raise RTLSetupError(f"a memory fault in a fault: {self._family} campaign")
        mask = int(faulty_value)
        if mask <= 0 or mask >> (8 * int(size)):
            raise RTLSetupError(f"memory fault mask {mask:#x} is not inside {size} bytes")
        index = getattr(self._spec, "index", None)
        bits = tuple(b for b in range(8 * int(size)) if mask >> b & 1)
        name = f"0x{int(address):x}"
        self._pending = {"id": (index + 1) if index is not None else 0,
                         "index": index, "name": name, "target": rtl_protocol.MEMORY,
                         "address": int(address), "size": int(size), "bits": list(bits),
                         "cycle": int(instruction_count), "mask": mask,
                         "tb": self._tb_memory(int(address), int(size), bits,
                                               int(instruction_count))}
        return 0, mask

    def _element(self, name: str, core: Optional[int] = None) -> str:
        """The state element a row names: its path (flop), or the one
        that holds xN (register), of `core` on a design of several cores."""
        if self._family == rtl_plan.REGISTER and self._cores > 1:
            path = self._by_core_reg.get((int(core or 0), name))
            if path is None:
                raise RTLSetupError(f"register {name} of core {core}: no state element of the "
                                    f"{self._design} design is tagged with it (targets.json core, "
                                    f"arch_reg)")
            return path
        if self._family == rtl_plan.REGISTER:
            path = self._by_reg.get(name)
            if path is None:
                raise RTLSetupError(f"register {name}: no state element of the design is "
                                    f"tagged with it (targets.json arch_reg)")
            return path
        return name

    def _tb_fault(self, target: str, bit: int, cycle: int):
        return (target, bit, cycle, rtl_protocol.TB_MODELS[self._view.fault_model.lower()])

    def _tb_memory(self, address: int, size: int, bits, cycle: int):
        return (rtl_protocol.MEMORY, address, size, tuple(bits), cycle,
                rtl_protocol.TB_MODELS[self._view.fault_model.lower()])

    def _row_fault(self, f):
        """The testbench's fault for a faultlist row (FaultSpec)."""
        if f.target_type == rtl_plan.MEMORY:
            bits = tuple(f.bit_positions or [f.bit_position])
            return self._tb_memory(int(str(f.target_name), 0), self._access_size(), bits,
                                   int(f.instruction_count))
        cycle, _ = self._cycle(int(f.instruction_count), getattr(f, "hit_instance", 0))
        return self._tb_fault(self._element(str(f.target_name), self._row_core(f)),
                              int(f.bit_position), cycle)

    def _attempt(self, fault, timeout: float):
        """One run of the testbench fault `fault`, or the TestbenchError it
        raised, and its wall time: on a worker's batch testbench when the
        package has one, else a process of its own."""
        start = time.monotonic()
        try:
            if not self._batch:
                return rtl_protocol.run(self._argv(self._budget, fault),
                                        timeout), time.monotonic() - start
            batch, free = self._take_batch()
            try:
                return batch.run(fault, timeout), time.monotonic() - start
            finally:
                free.put(batch)
        except rtl_protocol.TestbenchError as e:
            return e, time.monotonic() - start

    def _take_batch(self) -> Tuple[rtl_protocol.Batch, "queue.Queue"]:
        """A free worker's testbench, and the queue it goes back to. There
        are num_workers of them, made for the program and budget the rows
        run with, so at most num_workers testbench processes (or containers)
        exist at a time."""
        key = (self._image, self._binary, self._elf, self._budget, self._init_addr,
               tuple(self._observe), self._ck_path, self._exit_addr, self._crash_addr)
        with self._batch_lock:
            if self._batch_key != key:
                self._close_batches()
                self._batches = [
                    rtl_protocol.Batch(self._image, self._binary, self._elf,
                                       max_cycles=self._budget, init_addr=self._init_addr,
                                       observe=self._observe, checkpoints=self._ck_path,
                                       early_stop=EARLY_STOP, exit_addr=self._exit_addr,
                                       crash_addr=self._crash_addr)
                    for _ in range(self._workers)]
                self._free = queue.Queue()
                for b in self._batches:
                    self._free.put(b)
                self._batch_key = key
                logger.info("RTL: one testbench %s per worker (batch), %d worker(s)",
                            "container" if self._image else "process", self._workers)
            free = self._free
        return free.get(), free

    def _close_batches(self) -> None:
        for b in self._batches:
            b.close()
        self._batches, self._batch_key = [], None

    def _ahead(self, index: int, timeout: float):
        """num_workers > 1: the run of row `index`, with the rows after it
        already running. At most num_workers containers run at a time and
        LOOKAHEAD x num_workers rows are submitted ahead, so continue_and_wait
        hands each row back as soon as it is done: the campaign keeps its
        per-row progress, and an interrupt keeps every row already returned.
        Each run starts from reset, so the order they finish in changes
        nothing."""
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=self._workers)
            logger.info("RTL: %d injections on %d workers", len(self._faults), self._workers)
        pos = self._position[index]
        for f in self._faults[pos:pos + LOOKAHEAD * self._workers]:
            if f.index not in self._futures and f.index not in self._done:
                self._futures[f.index] = self._pool.submit(
                    self._attempt, self._row_fault(f), timeout)
        self._done.add(index)
        fut = self._futures.pop(index)
        try:
            return fut.result()
        except BaseException:
            self._stop_pool()
            raise

    def _stop_pool(self) -> None:
        """Cancel the rows not started, stop the workers' testbenches and
        remove the running containers."""
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        self._futures = {}
        with self._batch_lock:
            self._close_batches()
        rtl_protocol.kill_live()

    def continue_and_wait(self, timeout: float) -> InjectionRun:
        if self._pending is None:
            raise RTLSetupError("continue_and_wait with no staged fault")
        if self._budget is None:
            raise RTLSetupError("no cycle budget set (set_instruction_budget)")
        pending, self._pending = self._pending, None
        self._last_state = None
        index = pending["index"]
        same_row = (index is not None and any(
            f.index == index and self._row_fault(f) == pending["tb"] for f in self._faults))
        if self._workers > 1 and same_row and index not in self._done:
            result, elapsed = self._ahead(index, timeout)
        else:
            result, elapsed = self._attempt(pending["tb"], timeout)
        run = self._verdict_evidence(result, pending, elapsed)
        if run.completed and not isinstance(result, Exception):
            self._last_state = self._capture_state(result.observed)
        self._write_sidecar(pending, result, run)
        return run

    def _verdict_evidence(self, result, pending: Dict[str, Any], elapsed: float) -> InjectionRun:
        """The evidence the common classifier reads. Host failures carry the
        infrastructure marker; a fault the testbench did not write as asked is
        a rejection (terminal); guest outcomes carry neither."""
        from fim.core.injection_integrity import REJECTION_PREFIX

        def infra(why: str, stats=None) -> InjectionRun:
            return InjectionRun(output="", exit_code=None, timed_out=False, crashed=False,
                                execution_time=elapsed, error_message=INFRA + why,
                                stats=stats or {}, completed=False)

        if isinstance(result, rtl_protocol.TestbenchError):
            hint = (f"; {WALL_CAP_HINT}" if str(result).startswith(rtl_protocol.WALL_TIMEOUT)
                    else "")
            return infra(f"RTL testbench: {result}{hint}",
                         {"injection_report": dict({"cycle": pending["cycle"]},
                                                   **self._arrival_report(pending))})
        stats = self._stats(result, pending["cycle"], self._arrival_report(pending))
        if not (result.fault or {}).get("applied"):
            return infra(rtl_protocol.fault_problem(result, self._view.fault_model, pending["mask"],
                                                    pending["target"], pending["cycle"],
                                                    pending.get("address"))
                         or "the fault never landed", stats)
        why = rtl_protocol.fault_problem(result, self._view.fault_model, pending["mask"],
                                         pending["target"], pending["cycle"],
                                         pending.get("address"))
        if why:
            run = infra(f"injection rejected: {why}", stats)
            run.rejected = f"{REJECTION_PREFIX}: {why}"
            return run
        if result.status == "timeout":
            return InjectionRun(output=_uart(result), exit_code=None, timed_out=True, crashed=False,
                                execution_time=elapsed, stats=stats, completed=False,
                                hang_cutoff=True)
        if result.status == "crash":
            return InjectionRun(output=_uart(result), exit_code=None, timed_out=False, crashed=True,
                                execution_time=elapsed, stats=stats, completed=False,
                                error_message=f"guest crash: {result.crash_reason}")
        # The program reached fim_exit, so its observables are read as for any
        # completed run; the code says if it is a crash.
        code = int(result.exit_code or 0)
        # Exit code 0 leaves masked or sdc to the observed bytes. With a store
        # the testbench could not apply they are not the program's result, so
        # the row has no class, as such a golden is refused. Another exit code
        # decides the class by itself.
        incomplete = rtl_plan.pending_problem(result.record) if code == 0 else None
        if incomplete:
            return infra(f"incomplete result: {incomplete}", stats)
        return InjectionRun(output=_uart(result), exit_code=code, timed_out=False,
                            crashed=fim_exit_is_crash(code), execution_time=elapsed,
                            stats=stats, completed=True)

    @staticmethod
    def _arrival_report(pending: Dict[str, Any]) -> Dict[str, Any]:
        """injection_mode: breakpoint: the arrival a row's fault is at, as
        injections.csv records it: the core that arrived (arrival_core) and
        every core that arrived on that cycle (harts_at_pc, `;` between
        them); empty otherwise."""
        arrival = pending.get("arrival")
        if not arrival:
            return {}
        _, core, cores = arrival
        out = {"arrival_core": int(core), "harts_at_pc": ";".join(str(c) for c in cores)}
        if pending.get("arriving"):
            # target_core: arriving: the row's core is the arrival's.
            out.update(target_core=int(pending["core"]))
        return out

    @staticmethod
    def _stats(result, cycle: int, arrival: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """The row's values (injection_report: before and after, the cycle,
        the instructions retired since fim_init when the testbench counts
        them, and whether the run's state at its end is the golden's) and
        the testbench's evidence."""
        f = result.fault or {}
        report: Dict[str, Any] = {"cycle": int(cycle), **(arrival or {})}
        if f.get("applied"):
            report.update(original_value=f.get("before"), faulty_value=f.get("after"))
            # openC906 counts the instructions it retires (PROTOCOL.md):
            # fault.instret before the fault, fim_init_instret with the
            # first instruction of fim_init. Their difference places the
            # fault in the program, the same on any backend that counts
            # instructions (faultlist_qemu.csv). rocket4 counts per core:
            # fault.instret is its core's, from that core's own first
            # retirement of fim_init (none when it never ran fim_init).
            init = result.record.get("fim_init_instret")
            if isinstance(f.get("core"), int) and isinstance(result.record.get("cores"), list):
                init = next((c.get("fim_init_instret") for c in result.record["cores"]
                             if isinstance(c, dict) and c.get("core") == f["core"]), None)
            if isinstance(f.get("instret"), int) and isinstance(init, int) and init >= 0:
                report["instret"] = f["instret"] - init
        # hfim-sim-rtl 0.5.0 (fault.state_equal_at_end): the run ended as the
        # golden did and the model's whole state then is the golden's (true
        # on an early stop). Absent: unknown.
        if isinstance(f.get("state_equal_at_end"), bool):
            report["state_equal_at_end"] = f["state_equal_at_end"]
        return {"injection_report": report,
                "rtl": {"status": result.status, "cycles": result.cycles,
                        "crash_reason": result.crash_reason, "exit_code": result.exit_code,
                        "testbench_seconds": round(result.wall_seconds, 4),
                        "reapplied": f.get("reapplied"),
                        # rocket4: the core that ended the run.
                        **({"exit_core": result.record.get("exit_core")}
                           if "exit_core" in result.record else {}),
                        # Where the row started and whether it ended early
                        # (rtl_checkpoints); absent from reset.
                        "checkpoint": result.checkpoint}}

    def _write_sidecar(self, pending: Dict[str, Any], result, run: InjectionRun) -> None:
        """Per-fault evidence keyed by HFIM injection ID: what was asked for,
        and what the testbench reported."""
        d = Path(self._output_dir) / EVIDENCE_DIR
        # The row's name (xN, a path, an address) and what the testbench
        # was asked to write: the state element, or the RAM access.
        requested = {k: pending[k] for k in ("name", "target", "cycle")}
        if pending["target"] == rtl_protocol.MEMORY:
            requested.update(address=hex(pending["address"]), size=pending["size"],
                             bits=pending["bits"])
        else:
            requested["bit"] = pending["mask"].bit_length() - 1
        requested["family"] = self._family
        if pending.get("core") is not None:
            requested["core"] = pending["core"]
        if pending.get("arrival"):
            cycle, core, cores = pending["arrival"]
            requested["arrival"] = {"hit_instance": getattr(self._spec, "hit_instance", None),
                                    "cycle": cycle, "core": core, "cores": list(cores)}
        requested["model"] = self._view.fault_model
        requested["mask"] = hex(pending["mask"])
        requested["budget_cycles"] = self._budget
        observed = (result.record if not isinstance(result, Exception)
                    else {"error": str(result)})
        path = d / f"injection_{pending['id']:04d}.json"
        self._last_dir = str(d)
        # hfim-sim-rtl 0.8.0: stores pending at the end that the testbench
        # could not apply; results.txt lists the row (_verdict_evidence).
        incomplete = (rtl_plan.pending_problem(observed)
                      if not isinstance(result, Exception) else None)
        if incomplete:
            logger.warning("RTL: injection %d: %s; results.txt lists it.",
                           pending["id"], incomplete)
        self._write_json(str(path), {"version": EVIDENCE_VERSION, "requested": requested,
                                     "observed": observed, "error": run.error_message,
                                     **({"observed_incomplete": incomplete}
                                        if incomplete else {})})

    @staticmethod
    def _write_json(path: str, data: Any) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh, indent=2, default=str)
        os.replace(tmp, path)

    def last_observed_state(self):
        return self._last_state

    def last_output_dir(self) -> str:
        return self._last_dir

    def get_output(self) -> str:
        return ""

    @property
    def supports_pc_exclude(self) -> bool:
        return False

    def cleanup(self) -> None:
        self._stop_pool()

    def is_available(self) -> bool:
        if self._sim is not None and not self._image:
            return os.access(self._binary, os.X_OK)
        try:
            return subprocess.run(["docker", "version"], capture_output=True).returncode == 0
        except FileNotFoundError:
            return False


def _uart(run) -> str:
    """What the program wrote to the testbench's UART (record `uart`):
    the run's output, compared as QEMU compares its console; empty on a
    design without one."""
    uart = (run.record or {}).get("uart")
    return uart if isinstance(uart, str) else ""
