# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP backend: SimulatorController over HFIM's native OVP driver.

Imported only when a campaign selects ``simulator_backend: ovp``
(fim.core.create_simulator_controller); QEMU and gem5 installs never load it.

Each attempt (a golden, or one replay row) is one driver process in its
own work directory. The driver stops the hart before the requested
instruction, reports the register, and writes back the value this
controller derives with fim/core/fault_models.apply_fault_mask, the one
place HFIM computes faults (AGENTS.md rule 5). The run's evidence (what
the driver reported, in order) is kept per injection in a versioned
sidecar; the verdict is the common classifier's, from the observed bytes,
the guest's exit and the instruction budget.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fim.analysis.classifier import fim_exit_is_crash
from fim.core import ovp_plan
from fim.core.ovp_protocol import (MODEL_REG_NAMES, Attempt, ProtocolError, run_attempt,
                                   word_from_bytes)
from fim.core.simulator_controller import GoldenResult, InjectionRun, SimulatorController
from fim.utils.logger import get_logger

logger = get_logger("fim.core.ovp_simulator")

EVIDENCE_VERSION = 1
EVIDENCE_DIR = "ovp_evidence"
RUNS_DIR = "ovp_runs"
INFRA = "infrastructure failure: "
# The stop reasons OVP gives for an access to an address with no memory.
ACCESS_STOP = re.compile(r"(?:read|write|fetch) (?:privilege|abort) exception", re.I)
MAX_OBSERVE = 32    # the driver's --observe limit (hfim_ovp_driver.c MAX_OBSERVE)


class OVPSetupError(RuntimeError):
    """The OVP runtime cannot run this campaign on this host; the message
    says what is missing and where HFIM looked."""


def _digest(path: str) -> str:
    from fim.core.artifacts.hashing import hex_file
    return hex_file(path)


class _DumpReader:
    """The read_memory() ObservableState.capture asks for, answered from the
    bytes the driver read at the end of the run."""

    def __init__(self, dumps: Dict[int, bytes]):
        self._dumps = dumps

    def read_memory(self, address: int, size: int) -> bytes:
        data = self._dumps.get(int(address))
        if data is None or len(data) < size:
            raise RuntimeError(f"the driver read no {size} bytes at 0x{address:x}")
        return data[:size]


class OVPSimulatorController(SimulatorController):
    """One RV64 hart on the OVP RISC-V model, register faults by replay."""

    # Capabilities the campaign layer reads instead of the backend's name.
    injection_loop = "replay"
    # The driver stops every replay at the instruction budget.
    enforces_instruction_budget = True

    def __init__(self) -> None:
        self._config: Dict[str, Any] = {}
        self._view = None
        self._sim = None
        self._driver: Optional[str] = None
        self._env: Dict[str, str] = {}
        self._licence_var: Optional[str] = None
        self._elf: Optional[str] = None
        self._init_addr = 0
        self._exit_addr = 0
        self._observe: List[str] = []
        self._cpu_hart_map: Optional[Tuple[int, int]] = None
        self._variant = "RV64GC"
        self._ram: Tuple[int, int] = (0x80000000, 0x08000000)
        self._output_dir = "."
        self._budget: Optional[int] = None
        self._pending: Optional[Dict[str, Any]] = None
        self._spec = None
        self._last_attempt: Optional[Attempt] = None
        self._last_dir = ""
        self._last_state = None
        self._last_output = ""
        self.identity: Dict[str, Any] = {}

    # -- setup -------------------------------------------------------------

    def setup(self, config: Dict) -> None:
        from fim import __version__
        from fim.core.simulator_manifest import (SimulatorManifestError, package_protocol,
                                                 resolve_simulator)

        from fim.core.ovp_view import ovp_view
        self._config = config
        self._view = ovp_view(config)
        try:
            ovp_plan.check_config(self._config)
        except ovp_plan.PlanRefused as e:
            raise OVPSetupError(str(e)) from None
        try:
            sim = resolve_simulator(self._config, __version__)
        except SimulatorManifestError as e:
            raise OVPSetupError(f"OVP simulator package: {e}") from None
        if sim is None or not sim.drives(ovp_plan.BACKEND):
            name = f"{sim.name}@{sim.version}" if sim else self._view.simulator
            raise OVPSetupError(
                f"simulator {name} does not declare backend 'ovp' in its manifest "
                f"(backends: {sim.backends if sim else []}); pin an OVP package "
                f"(simulator: hfim-sim-ovp@<version>) or drop simulator_backend: ovp.")
        self._sim = sim
        # Protocol 1 packages (0.1.0, no `protocol:` key) carry register
        # faults only; refuse a memory campaign before any run.
        if ("memory" in self._view.target_types or self._view.fault_target == "memory") \
                and package_protocol(sim.raw, "ovp") < 2:
            raise OVPSetupError(
                f"memory faults need hfim-sim-ovp >= 0.2.0 (driver protocol 2); "
                f"{sim.name}@{sim.version} speaks protocol "
                f"{package_protocol(sim.raw, 'ovp')}. Pin simulator: hfim-sim-ovp@0.2.0.")
        declared = (sim.raw or {}).get("register_classes") or ovp_plan.DEFAULT_REGISTER_CLASSES
        unknown = sorted(set(declared) - set(ovp_plan.REGISTER_CLASSES))
        if unknown:
            raise OVPSetupError(
                f"{sim.name}@{sim.version} manifest register_classes {unknown} are not "
                f"known to this core ({list(ovp_plan.REGISTER_CLASSES)})")
        self._register_classes = tuple(declared)
        self._protocol = package_protocol(sim.raw, "ovp")
        self._mode = str(self._view.injection_mode or "icount")
        self._stack_live = ".stack-live" in (self._view.section, self._view.memory_start)
        self._persist = self._view.fault_persistence == "permanent"
        # The inverted cell: every program write V is stored as
        # V ^ mask (the write value is the flip, applied again each time).
        self._inverted = self._persist and self._view.ovp_permanent_model == "inverted_cell"
        memory = "memory" in self._view.target_types or self._view.fault_target == "memory"
        if self._inverted and memory and not (sim.raw or {}).get("watch_range"):
            raise OVPSetupError(
                f"{sim.name}@{sim.version} does not declare watch_range: an inverted memory "
                f"cell needs the write watchpoint on the affected byte only (a store to another "
                f"byte of the word must not invert it again). "
                f"Pin simulator: hfim-sim-ovp@0.6.2 or later.")
        if self._persist and self._protocol < 4:
            raise OVPSetupError(
                f"{sim.name}@{sim.version} speaks driver protocol {self._protocol}: a permanent "
                f"fault needs protocol 4 (the re-application after each program write). Pin "
                f"simulator: hfim-sim-ovp@0.5.0 or later.")
        if (self._mode == "breakpoint" or self._stack_live) and self._protocol < 3:
            raise OVPSetupError(
                f"{sim.name}@{sim.version} speaks driver protocol {self._protocol}: breakpoint "
                f"mode and .stack-live need protocol 3 (the golden histogram and SP envelope, "
                f"faults at an address's K-th execution, the live-stack address). Pin "
                f"simulator: hfim-sim-ovp@0.4.0 or later.")
        # A drawn campaign (seeded draw or injection_icounts) lands faults at
        # the window's edges, the entries of fim_init and fim_exit, where the
        # address and count breakpoints coincide; only a driver that handles
        # that (manifest window_edges, 0.3.1) runs one. Explicit replay stays
        # open to every package.
        drawn = not self._view.faultlist_csv or bool(self._view.injection_icounts)
        if drawn and not (sim.raw or {}).get("window_edges"):
            raise OVPSetupError(
                f"{sim.name}@{sim.version} does not declare window_edges: its driver cannot "
                f"land a fault at the entry of fim_init or fim_exit, the edges of a drawn "
                f"window. Pin simulator: hfim-sim-ovp@0.3.1 or later for a random campaign "
                f"or injection_icounts; an explicit faultlist_csv runs on this package.")
        # Several harts need protocol 5 and a
        # package that declares how many harts its driver builds.
        self._harts = self._view.num_cores if isinstance(self._view.num_cores, int) else 1
        self._hart: Optional[int] = None
        self._quantum = 0.0
        self._hart_histogram = False
        self._stepped_multi = False
        if self._harts > 1:
            most = int((sim.raw or {}).get("harts") or 1)
            if self._protocol < 5 or most < self._harts:
                raise OVPSetupError(
                    f"{sim.name}@{sim.version} declares harts {most} (protocol "
                    f"{self._protocol}); num_cores {self._harts} needs a package with harts >= "
                    f"{self._harts} and driver protocol 5. Pin simulator: hfim-sim-ovp@0.6.0.")
            # An icount coordinate on a hart is that hart's own count,
            # which only a package that declares it runs (0.6.1).
            if self._mode != "breakpoint" and (sim.raw or {}).get("hart_coordinate") != "own":
                raise OVPSetupError(
                    f"{sim.name}@{sim.version} does not declare hart_coordinate: own; an icount "
                    f"campaign with num_cores {self._harts} needs the per-hart coordinate "
                    f"Pin simulator: hfim-sim-ovp@0.6.1, or use "
                    f"injection_mode: breakpoint.")
            # A breakpoint draw needs
            # the golden histogram over every hart (0.6.3).
            self._hart_histogram = bool((sim.raw or {}).get("hart_histogram"))
            drawn_bp = (self._mode == "breakpoint" and not self._view.faultlist_csv)
            # The golden's measurement with several harts: stepped (the
            # histogram, for a breakpoint draw) or plain; it is in the
            # golden key (adapters/simulator.py), so neither is reused for
            # the other.
            # It also needs the slice edges, revision 2 (0.6.6): before 0.6.5 the
            # histogram counts a hart's last instruction of a slice on the wrong
            # side of a window edge another hart sets, and the injection loses
            # the first visit of the pc a hart resumes on; 0.6.5 (revision 1)
            # loses a target's visit at a slice's last instruction after a step
            # over it.
            raw_edges = (sim.raw or {}).get("slice_edges")
            edges = (isinstance(raw_edges, int) and not isinstance(raw_edges, bool)
                     and raw_edges >= 2)
            self._stepped_multi = drawn_bp and self._hart_histogram and edges
            if drawn_bp and not (self._hart_histogram and edges):
                missing = "hart_histogram" if not self._hart_histogram else "slice_edges: 2"
                raise OVPSetupError(
                    f"{sim.name}@{sim.version} does not declare {missing}: a breakpoint "
                    f"draw with num_cores {self._harts} needs the golden window histogram over "
                    f"every hart, counted and injected at the instant each slice's last "
                    f"instruction runs. Pin "
                    f"simulator: hfim-sim-ovp@0.6.6, use a faultlist_csv, or injection_mode: "
                    f"icount.")
            # The scheduling quantum is the package's (its manifest is in
            # the Golden key); every run checks the slice in effect.
            try:
                self._quantum = float((sim.raw or {}).get("quantum"))
            except (TypeError, ValueError):
                self._quantum = 0.0
            if not self._quantum > 0:
                raise OVPSetupError(
                    f"{sim.name}@{sim.version} declares no scheduling quantum (manifest "
                    f"quantum, seconds); several harts need one.")
        self._check_board(sim)
        self._driver = self._find_driver(sim)
        self._env, self._licence_var = self._host_environment(sim)

        arch = sim.archs.get(ovp_plan.ARCH) or {}
        self._variant = str(arch.get("cpu") or "RV64GC")
        self._ram = (int(str(arch.get("ram_base", "0x80000000")), 0),
                     int(str(arch.get("ram_size", "0x08000000")), 0))
        self._output_dir = self._view.output_dir
        elf = self._view.elf_path
        if elf:
            self._bind_elf(str(elf))
        self.identity = {
            "simulator": f"{sim.name}@{sim.version}",
            "driver_digest": _digest(self._driver),
            "model": str(arch.get("model") or "riscv.ovpworld.org/processor/riscv/1.0"),
            "variant": self._variant,
            "host_files": {k: _digest(v) for k, v in sorted(self._host_files(sim).items())},
            "licence": f"resolved from {self._licence_var}",
        }

    def _check_board(self, sim) -> None:
        from fim.utils import board
        spec = board.board(self._config)
        name = str((spec.get("board") or {}).get("name") or "") if spec else ""
        if not name:
            return
        if name not in sim.boards:
            raise OVPSetupError(
                f"board {name!r} is not one {sim.name}@{sim.version} emulates "
                f"(manifest boards: {sim.boards or '[]'}). Use a board.yaml whose "
                f"board.name is one of those, or a QEMU/gem5 backend for this board.")

    def _find_driver(self, sim) -> str:
        from fim.core.simulator_manifest import SimulatorManifestError
        try:
            path = sim.binary(ovp_plan.ARCH)
        except SimulatorManifestError as e:
            raise OVPSetupError(str(e)) from None
        if not os.path.isfile(path) or not os.access(path, os.X_OK):
            raise OVPSetupError(
                f"the OVP driver {path} ({sim.name}@{sim.version}, manifest "
                f"{sim.manifest_path}) does not exist or is not executable; "
                f"reinstall with `hfim sim install {sim.name}`.")
        return path

    @staticmethod
    def _host(sim) -> Dict[str, Any]:
        host = (sim.raw or {}).get("host") or {}
        return host if isinstance(host, dict) else {}

    def _host_files(self, sim) -> Dict[str, str]:
        files = {}
        for key, path in (self._host(sim).get("files") or {}).items():
            files[str(key)] = os.path.expandvars(str(path))
        return files

    def _host_environment(self, sim) -> Tuple[Dict[str, str], str]:
        """The driver's environment: this host's, plus the package's env.
        Refuses what the execution host lacks, naming it."""
        host = self._host(sim)
        from fim.core.machine_binding import host_variable
        missing = [v for v in host.get("requires") or [] if not host_variable(v)]
        if missing:
            raise OVPSetupError(
                f"{sim.name}@{sim.version} needs {', '.join(missing)} set on the "
                f"execution host (the installed OVP/Imperas SDK); it is not set in "
                f"this environment.")
        licence_vars = [str(v) for v in host.get("licence_env") or []]
        found = next((v for v in licence_vars if host_variable(v)), None)
        if licence_vars and found is None:
            raise OVPSetupError(
                f"no OVP licence on this host: none of {', '.join(licence_vars)} is "
                f"set. Point one at the licence file or server on the execution host.")
        for key, path in self._host_files(sim).items():
            if "${" in path or not os.path.isfile(path):
                raise OVPSetupError(
                    f"the OVP runtime file {key} is missing: looked for {path} "
                    f"({sim.name}@{sim.version} manifest host.files).")
        env = dict(os.environ)
        for key, value in (sim.env or {}).items():
            value = os.path.expandvars(str(value))
            if "${" in value:
                raise OVPSetupError(
                    f"{sim.name}@{sim.version} env {key}={value!r} names a variable "
                    f"this host does not set.")
            env[str(key)] = value
        return env, found or "the package defaults"

    def _bind_elf(self, elf: str) -> None:
        from fim.core.gem5_observable import resolve_observable_vars
        from fim.utils.elf_parser import ELFParser
        if not os.path.isfile(elf):
            raise OVPSetupError(f"ELF {elf} does not exist")
        self._check_load_segments(elf)
        parser = ELFParser(elf)
        try:
            self._init_addr = parser.get_symbol_address("fim_init")
            self._exit_addr = parser.get_symbol_address("fim_exit")
        except Exception as e:
            raise OVPSetupError(
                f"{elf} has no fim_init/fim_exit ({e}); an OVP campaign needs an "
                f"ELF built with the HFIM SDK's fim_init()/fim_exit() markers.") from None
        outputs = self._view.observable_outputs
        vars_ = resolve_observable_vars(elf, outputs, include_witnesses=True) if outputs else ""
        self._observe = [p for p in vars_.split(",") if p]
        if outputs and not self._observe:
            raise OVPSetupError(
                f"observable_outputs names no variable found in {elf}; the OVP "
                f"backend classifies from the declared observables only.")
        try:
            lo, size = parser.get_stack_region()
            self._stack = (lo, lo + size)
        except Exception:
            self._stack = None
        # A generated multi-hart
        # .stack-live campaign folds from the stopping hart's sp (the driver's
        # stack_live_sp: stop) inside a reservation the campaign declares shared,
        # checked against this ELF here and against every stop's sp.
        self._shared_stack = None
        if (self._stack_live and self._harts > 1 and self._mode == "breakpoint"
                and not self._view.faultlist_csv):
            rev = (self._sim.raw or {}).get("stack_live_sp")
            if not (isinstance(rev, int) and not isinstance(rev, bool) and rev >= 2):
                raise OVPSetupError(
                    f"{self._sim.name}@{self._sim.version} declares stack_live_sp: {rev!r}, not "
                    f"revision 2: its driver cannot name a deferred .stack-live address from the "
                    f"stopping hart's sp with several harts and report it for the staged hart "
                    f"(0.6.8 names it with `stop` but sends BYTES without hart=). Pin simulator: "
                    f"hfim-sim-ovp@0.6.9 or later.")
            self._shared_stack = self._check_shared_reservation(parser, elf)
        # The program's CPU-to-hart map (fim_cpu_hart, 32-bit entries), read
        # by the golden at fim_exit as QEMU's run_golden does, whatever the
        # campaign, with several harts (one hart has no slices); only into the
        # trace (cpu_harts), never an observable (OVP_MEASUREMENT_VERSION 6).
        self._cpu_hart_map = None
        try:
            if self._harts > 1 and parser.has_symbol("fim_cpu_hart"):
                addr, msize, _ = parser.get_object_symbol("fim_cpu_hart")
                if msize and msize % 4 == 0:
                    self._cpu_hart_map = (addr, msize)
        except Exception as e:
            logger.warning("OVP: could not locate fim_cpu_hart: %s", e)
        self._code = parser.get_executable_range()
        self._elf = elf
        # A seeded per-core draw needs the map; explicit replay rows name
        # their addresses (QEMU's load_from_csv takes them as given), so a
        # map the golden cannot read refuses only the draw.
        how = self._map_read()[1]
        if self._view.memory_per_core and not self._view.faultlist_csv and how[0] == "unreadable":
            raise OVPSetupError(
                f"memory_per_core: {elf} publishes fim_cpu_hart but the golden cannot read it "
                f"({how[1]}); a per-CPU slice would be guessed. Observe fewer variables or one "
                f"that covers fim_cpu_hart.")

    def _map_read(self) -> Tuple[Optional[List[str]], Tuple[Any, ...]]:
        """How the golden reads fim_cpu_hart: (extra --observe entries, how).
        how: ("none",) without a map; ("declared", base) when a declared
        observable already covers it (its bytes are sliced, nothing added:
        the driver keys observed bytes by address, so a second read there
        would replace the declared one); ("own", addr) as one more observe;
        ("unreadable", why) when no declared observable covers it and one
        starts at its address (a second read there would replace that one),
        or the driver's MAX_OBSERVE would be passed. Every declared
        observable is looked at for a cover before any refusal."""
        cmap = self._cpu_hart_map
        if not cmap:
            return None, ("none",)
        addr, size = cmap
        alias = None
        for o in self._observe:
            try:
                _, a, s = o.rsplit(":", 2)
                a, s = int(a, 0), int(s)
            except ValueError:
                continue
            if a <= addr and addr + size <= a + s:
                return None, ("declared", a)
            if a == addr and alias is None:
                alias = o
        if alias is not None:
            return None, ("unreadable", f"the declared observable {alias} starts at its address "
                                        f"with fewer than its {size} bytes")
        if len(self._observe) >= MAX_OBSERVE:
            return None, ("unreadable", f"the driver reads at most {MAX_OBSERVE} observables and "
                                        f"the campaign declares {len(self._observe)}")
        return [f"fim_cpu_hart:0x{addr:x}:{size}"], ("own", addr)

    def _check_load_segments(self, elf: str) -> None:
        """Refuse, before any run, an ELF the board cannot load: every
        loaded segment must lie in the board's RAM. A program linked with
        -Ttext alone puts its headers in a segment below the RAM base,
        which the OVP loader refuses (OR_SAI, unmapped region)."""
        from elftools.elf.elffile import ELFFile
        lo, size = self._ram
        hi = lo + size
        outside = []
        with open(elf, "rb") as f:
            for seg in ELFFile(f).iter_segments():
                if seg["p_type"] != "PT_LOAD" or not seg["p_memsz"]:
                    continue
                start, end = seg["p_paddr"], seg["p_paddr"] + seg["p_memsz"]
                if start < lo or end > hi:
                    outside.append(f"0x{start:x}-0x{end - 1:x}")
        if outside:
            raise OVPSetupError(
                f"{elf} loads {', '.join(outside)}, outside the board's RAM "
                f"0x{lo:x}-0x{hi - 1:x}. Link it for the hfim-ovp-virt map (a linker "
                f"script that places every section in RAM, as the template's "
                f"startup/riscv64/link.ld does).")

    def _driver_log(self, att: Attempt, work: str) -> str:
        """Keep the driver's own output beside its evidence, with the licence
        value removed, and return its error lines for the diagnostic."""
        secret = self._env.get(self._licence_var or "", "") if self._licence_var else ""
        lines = [l.replace(secret, "<licence>") if secret else l for l in att.log]
        try:
            Path(work, "driver.log").write_text("\n".join(lines) + "\n")
        except OSError:
            pass
        errors = [l.strip() for l in lines if l.lstrip().startswith(("Error", "Fatal"))]
        tail = errors[-3:] or [l.strip() for l in lines if l.strip()][-3:]
        return "; ".join(tail)

    # -- runs --------------------------------------------------------------

    def _argv(self, console: str, budget: Optional[int],
              window_hits: Optional[str] = None, extra_observe: Optional[List[str]] = None) -> List[str]:
        argv = [self._driver, "--program", self._elf, "--variant", self._variant,
                "--ram-base", hex(self._ram[0]), "--ram-size", hex(self._ram[1]),
                "--init-addr", hex(self._init_addr), "--exit-addr", hex(self._exit_addr),
                "--console", console]
        if self._harts > 1:
            argv += ["--harts", str(self._harts), "--time-slice", repr(self._quantum)]
        if budget:
            argv += ["--budget", str(int(budget))]
        for o in self._observe + (extra_observe or []):
            argv += ["--observe", o]
        if window_hits:
            # The stepping golden's histogram and SP envelope.
            argv += ["--window-hits", window_hits]
            if self._stack and self._harts == 1:
                argv += ["--stack-range", f"{self._stack[0]:#x}:{self._stack[1]:#x}"]
        return argv

    def _attempt_dir(self, label: str) -> str:
        """A fresh directory per attempt: a retry never reads an earlier
        attempt's files."""
        base = Path(self._output_dir) / RUNS_DIR / label
        base.mkdir(parents=True, exist_ok=True)
        n = 1
        while (base / f"attempt_{n}").exists():
            n += 1
        d = base / f"attempt_{n}"
        d.mkdir()
        return str(d)

    def _capture_state(self, att: Attempt):
        outputs = self._view.observable_outputs
        if not outputs:
            return None
        from fim.analysis.observable_state import ObservableState
        from fim.utils.elf_parser import ELFParser
        variables = [v for v in outputs.get("variables", []) or [] if v.get("compare") is not False]
        try:
            return ObservableState.capture(
                gdb_controller=_DumpReader(att.observed_bytes()),
                elf_parser=ELFParser(self._elf), variable_specs=variables or None,
                memory_region_specs=outputs.get("memory_regions") or None)
        except Exception as e:
            logger.warning("OVP observable state not captured: %s", e)
            return None

    def run_golden(self, benchmark_elf: str, timeout: int,
                   checkpoint_locations: Optional[List[str]] = None) -> GoldenResult:
        if checkpoint_locations:
            raise OVPSetupError("the OVP backend takes no checkpoints; remove checkpoint_locations")
        if benchmark_elf != self._elf:
            self._bind_elf(benchmark_elf)
        work = self._attempt_dir("golden")
        console = os.path.join(work, "console.txt")
        # In a seeded stepi draw, max_instructions is the draw's top, in steps from
        # the declared reset, not a cap on the
        # golden: a [R, R+1] window would stop a fresh golden before fim_exit (and
        # a reused one, keyed without it, would hide that). A stepi replay
        # (faultlist_csv) draws nothing and, like every other mode, keeps it as
        # the golden's budget.
        drawn_stepi = self._mode == "stepi" and not self._view.faultlist_csv
        budget = None if drawn_stepi else self._view.max_instructions
        # One hart: the stepping golden's histogram (protocol 3). Several:
        # the histogram over every hart when the package declares it
        # (0.6.3), else none.
        hist = (os.path.join(work, "window_hits.txt")
                if self._protocol >= 3 and (self._harts == 1 or self._stepped_multi) else None)
        cmap = self._cpu_hart_map
        extra, how = self._map_read()
        start = time.monotonic()
        att = run_attempt(self._argv(console, budget, hist, extra), self._env, work, float(timeout))
        elapsed = time.monotonic() - start
        self._write_json(os.path.join(work, "evidence.json"), att.to_evidence())
        said = self._driver_log(att, work)
        problem = self._golden_problem(att) or self._quantum_problem(att)
        if problem:
            raise OVPSetupError(f"{problem}; the driver said: {said or '(nothing)'} "
                                f"(evidence in {work})")
        end = att.end or {}
        state = self._capture_state(att)
        if self._view.observable_outputs and state is None:
            raise OVPSetupError(f"OVP golden read no declared observable (evidence in {work})")
        output = Path(console).read_text(errors="replace") if os.path.isfile(console) else ""
        # The driver reports instructions RETIRED when the hart reaches
        # fim_init and fim_exit. HFIM's window bounds are coordinates, as
        # QEMU's icount plugin counts them (the instruction at the address
        # is counted before it executes): the coordinate of the first
        # instruction of fim_init / fim_exit is retired + 1
        # (records.OVP_MEASUREMENT_VERSION 2).
        # Only an END at fim_exit (reason exit) observed fim_exit. A program
        # that ends through the test device without passing it has no
        # fim_exit coordinate: its total is the instructions it executed, the
        # count QEMU's plugin reports without a fim_exit, and the window ends
        # at its last instruction.
        retired_end = int(end["count"])
        retired_init = int(end.get("init_count") or 0)
        exit_seen = end.get("reason") == "exit"
        total = retired_end + 1 if exit_seen else retired_end
        init = retired_init + 1 if end.get("init_seen") == "1" else 0
        trace = {
            "total_instructions": total, "fim_init_icount": init,
            "fim_exit_icount": total if exit_seen else None, "fim_exit_seen": exit_seen,
            "end_reason": end.get("reason"),
            "retired_at_fim_init": retired_init,
            "retired_at_fim_exit": retired_end if exit_seen else None,
            "retired_at_end": retired_end,
            "golden_execution_time": elapsed, "exit_code": int(end.get("exit_code", 0)),
            "icount_origin": "reset", "icount_convention": "stop before instruction N (N-1 retired)",
            "window_convention": "fim_init_icount/fim_exit_icount are the coordinates N of the "
                                 "first instruction of fim_init/fim_exit (retired + 1); "
                                 "without fim_exit the window ends at the last instruction "
                                 "executed (total = retired_at_end)",
            "ovp": {**self.identity, "ready": att.ready},
        }
        if hist:
            trace.update(self._window_record(hist, end))
        if cmap:
            # the program's CPU i runs on hart cpu_harts[i] (as QEMU's
            # run_golden records it); None when the bytes were not read
            raw = None
            if how[0] in ("own", "declared"):
                got = att.observed_bytes().get(how[1])
                off = cmap[0] - how[1]
                if got is not None and len(got) >= off + cmap[1]:
                    raw = got[off:off + cmap[1]]
            if raw is not None:
                trace["cpu_harts"] = [int.from_bytes(raw[i:i + 4], "little")
                                      for i in range(0, cmap[1], 4)]
            elif how[0] in ("own", "declared"):
                # planned and not delivered (OBS ok=0 or short bytes): no
                # golden without the map it was to record, which a per-core
                # campaign sharing its key would take for "no map" and draw
                # by the identity
                raise OVPSetupError(
                    f"OVP golden: the program publishes fim_cpu_hart at 0x{cmap[0]:x} "
                    f"({cmap[1]} bytes) but the driver read no such bytes (evidence in {work})")
            else:
                trace["cpu_harts"] = None
                trace["cpu_harts_unread"] = how[1]
                logger.warning("OVP golden: fim_cpu_hart was not read (%s)",
                               trace["cpu_harts_unread"])
        if self._harts > 1:
            trace["harts"] = {"num_harts": self._harts, "counts_at_end": end.get("counts"),
                              "exit_hart": end.get("exit_hart"),
                              "count_convention": "count is every hart's retired "
                                                  "instructions summed; counts per hart",
                              "names": att.ready.get("hart_names"),
                              "start_pcs": att.ready.get("start_pcs"),
                              "mhartids": att.ready.get("mhartids"),
                              "quantum": self._quantum,
                              "time_slice": att.ready.get("time_slice"),
                              "windows": self._hart_windows(att, end, exit_seen),
                              "measurement_mode": "stepped" if hist else "plain"}
            if att.ready.get("slice_instructions") is not None:
                # From 0.6.5: one hart's instructions per slice, time_slice x
                # mips as the driver read them
                trace["harts"].update({k: att.ready.get(k) for k in
                                       ("slice_instructions", "mips", "mips_set")})
        self._last_output = output
        return GoldenResult(output=output, total_instructions=total, fim_init_icount=init,
                            checkpoint_dir="", trace=trace,
                            observable_state=state.to_dict() if state is not None else None,
                            fim_exit_icount=total, execution_time=elapsed)

    def _hart_windows(self, att: Attempt, end: Dict[str, str],
                      exit_seen: bool) -> Optional[List[List[int]]]:
        """Each hart's own icount window [lo, hi]: lo = its count at the first fim_init entry by any hart + 1; hi =
        its count at the end, + 1 on the hart that entered fim_exit (that
        entry is a coordinate, as on one hart). None without the counts."""
        init = next((e for e in att.events if e.get("kind") == "init" and e.get("counts")), None)
        if init is None or not end.get("counts"):
            return None
        lo = [int(c) + 1 for c in str(init["counts"]).split(",")]
        hi = [int(c) for c in str(end["counts"]).split(",")]
        if len(lo) != self._harts or len(hi) != self._harts:
            return None
        if exit_seen and str(end.get("exit_hart", "")).isdigit():
            hi[int(end["exit_hart"])] += 1
        return [[a, b] for a, b in zip(lo, hi)]

    def hart_windows(self, golden_harts: Optional[Dict[str, Any]],
                     candidates: Optional[List[int]] = None) -> Optional[List[Optional[List[int]]]]:
        """Each hart's own window [lo, hi], both ends included, for a seeded
        draw over harts: the shared builder draws
        the hart from `candidates` (the harts target_core allows), then N
        uniformly in that hart's window with its own sampler. None (the
        builder's usual draw) with one hart, in breakpoint mode or for
        explicit replay. A golden without windows (one measured before OVP
        measurement version 5) or with another number of harts is refused,
        and so is an empty window of a hart that can be drawn; a hart outside
        `candidates` is never drawn, so its window (None here) does not
        matter, empty or not."""
        if self._harts == 1 or self._mode == "breakpoint" or self._view.faultlist_csv:
            return None
        windows = (golden_harts or {}).get("windows")
        if not windows or len(windows) != self._harts:
            raise OVPSetupError(
                f"the golden records no per-hart windows for {self._harts} harts (a seeded "
                f"draw over harts needs OVP measurement version 5); run the golden again")
        allowed = set(range(self._harts) if candidates is None else candidates)
        out: List[Optional[List[int]]] = []
        for h, (lo, hi) in enumerate(windows):
            if h not in allowed:
                out.append(None)
                continue
            lo, hi = int(lo), int(hi)
            if hi < lo:
                raise OVPSetupError(f"hart {h} has an empty window [{lo}, {hi}] in the golden "
                                    f"(it retires nothing after the window opens) and target_core "
                                    f"allows it; it cannot be drawn. Leave it out of target_core.")
            out.append([lo, hi])
        return out

    def _window_record(self, hist: str, end: Dict[str, str]) -> Dict[str, Any]:
        """The stepping golden's window histogram and SP envelope, in the
        trace.json fields the campaign reads: window_hits keyed
        "0x<pc>" as QEMU's plugin keys them, over the program's code."""
        hits: Dict[str, int] = {}
        visits: Dict[str, List[int]] = {}
        if os.path.isfile(hist):
            for line in Path(hist).read_text().split("\n"):
                if not line.strip():
                    continue
                pc_s, n_s, *rest = line.split()
                pc = int(pc_s, 16)
                if self._code is None or self._code[0] <= pc < self._code[1]:
                    hits[f"0x{pc:x}"] = int(n_s)
                    for r in rest:
                        # several harts (multihart-bpdraw): the first visits' harts
                        if r.startswith("v="):
                            visits[f"0x{pc:x}"] = [int(h) for h in r[2:].split(",") if h]
        sp_min = end.get("sp_min")
        envelope = sp_min not in (None, "", "none") and self._stack is not None
        extra = {"window_visits": visits} if self._harts > 1 else {}
        return {**extra, "window_hits": hits,
                "stack_sp_min": int(sp_min, 16) if envelope else None,
                "stack_sp_initial": self._stack[1] if envelope else None,
                "window_hits_convention": "executions per pc in [fim_init entry, fim_exit "
                                          "entry), every instruction stepped"}

    @staticmethod
    def _golden_problem(att: Attempt) -> Optional[str]:
        if att.error:
            return f"driver error {att.error}"
        if att.host_timeout:
            return "host timeout before the program exited"
        end = att.end
        if not end:
            return f"the driver ended without a result (exit {att.returncode})"
        if not att.finished:
            return (f"the driver did not finish its protocol (DONE "
                    f"{'seen' if 'DONE' in att.order else 'missing'}, exit {att.returncode})")
        if end.get("reason") not in ("exit", "test_device"):
            return f"the program did not exit (end reason {end.get('reason')})"
        if end.get("init_seen") != "1":
            return "the program never reached fim_init"
        if int(end.get("exit_code", 0)) != 0:
            return f"the program exited with code {end.get('exit_code')}"
        return None

    def restore_checkpoint(self, checkpoint_name: str) -> None:
        raise OVPSetupError("the OVP backend replays from reset and has no checkpoints")

    def prepare_injection(self, fault_spec) -> None:
        self._spec = fault_spec

    @property
    def honours_drawn_core(self) -> bool:
        return getattr(self, "_harts", 1) > 1

    def select_injection_core(self, core: Optional[int]) -> None:
        """The hart the next fault is written on; the hart that reaches
        the stop may be another."""
        self._hart = None if core is None else int(core)

    def _hart_field(self) -> Dict[str, int]:
        if self._harts == 1:
            return {}
        if self._hart is None or not 0 <= self._hart < self._harts:
            raise OVPSetupError(f"no hart of 0..{self._harts - 1} selected for the fault")
        return {"hart": self._hart}

    def set_instruction_budget(self, budget: Optional[int]) -> None:
        """The absolute instruction count from reset at which a run is a
        hang (hang_icount_factor x the golden's instruction count)."""
        self._budget = int(budget) if budget else None

    def inject_register_fault(self, reg_name: str, faulty_value: int,
                              instruction_count: int = 0) -> Tuple[int, int]:
        """Stage one fault. `faulty_value` is the faultlist's mask, as on
        the other replay backends; the write value is derived at the stop
        from the original the driver reads."""
        if self._spec is not None and getattr(self._spec, "target_type", "") == "csr":
            return self._stage_csr(str(reg_name).strip().lower(), faulty_value,
                                   instruction_count)
        from fim.campaigns.register_campaign import canonical_register
        canon = canonical_register(reg_name, ovp_plan.ARCH)
        if canon not in ovp_plan.REGISTERS:
            raise OVPSetupError(f"register {reg_name!r} is not one of x1..x31, f0..f31 or pc")
        if ovp_plan.register_class(canon) not in self._register_classes:
            raise OVPSetupError(
                f"register {canon}: {self._sim.name}@{self._sim.version} declares "
                f"register_classes {list(self._register_classes)}")
        if self._budget is None:
            raise OVPSetupError("no instruction budget: hang_icount_factor was not resolved "
                                "against a golden instruction count")
        fid = (self._spec.index + 1) if self._spec is not None else 0
        self._pending = {"id": fid, "target": "reg", "reg": MODEL_REG_NAMES[canon],
                         "canonical": canon, "mask": int(faulty_value),
                         **self._instant(instruction_count), **self._hart_field(),
                         **({"persist": True} if self._persist else {}),
                         **({"invert": True} if self._inverted else {})}
        return (0, 0)

    def _stage_csr(self, name: str, faulty_value: int, instruction_count: int) -> Tuple[int, int]:
        """A CSR fault: written by name like a
        register; its effect is what the hart keeps (the readback)."""
        if name not in ovp_plan.CSRS:
            raise OVPSetupError(f"CSR {name!r} is not in the supported set {', '.join(ovp_plan.CSRS)}")
        if "csr" not in self._register_classes:
            raise OVPSetupError(f"{self._sim.name}@{self._sim.version} declares register_classes "
                                f"{list(self._register_classes)}, without csr")
        if self._budget is None:
            raise OVPSetupError("no instruction budget: hang_icount_factor was not resolved "
                                "against a golden instruction count")
        fid = (self._spec.index + 1) if self._spec is not None else 0
        self._pending = {"id": fid, "target": "reg", "reg": name, "canonical": name,
                         "csr": True, "mask": int(faulty_value),
                         **self._instant(instruction_count)}
        return (0, 0)

    def inject_memory_fault(self, address: int, faulty_value: int, size: int,
                            instruction_count: int = 0, **_unused) -> Tuple[int, int]:
        """Stage one memory fault: the `size`-byte word at `address`, with the
        faultlist's mask. The word and its write
        value are taken at the stop from the bytes the driver reads."""
        if int(size) not in ovp_plan.WORD_SIZES:
            raise OVPSetupError(f"memory word size {size} must be 1, 2, 4 or 8")
        from fim.core.fault_models import FaultWidthError, check_fault_mask, memory_fault_width
        try:
            check_fault_mask(faulty_value, 8 * int(size), memory_fault_width(size))
        except FaultWidthError as e:
            raise OVPSetupError(f"memory fault not staged (infrastructure failure): {e}")
        lo, rsize = self._ram
        if int(address) < lo or int(address) + int(size) > lo + rsize:
            raise OVPSetupError(f"0x{int(address):x}+{size} is outside the board's RAM")
        if self._budget is None:
            raise OVPSetupError("no instruction budget: hang_icount_factor was not resolved "
                                "against a golden instruction count")
        fid = (self._spec.index + 1) if self._spec is not None else 0
        self._pending = {"id": fid, "target": "mem", "addr": int(address), "size": int(size),
                         "canonical": f"0x{int(address):x}", "mask": int(faulty_value),
                         **self._instant(instruction_count), **self._hart_field(),
                         **({"persist": True} if self._persist else {}),
                         **({"invert": True} if self._inverted else {})}
        if self._inverted:
            # Only the byte that holds the mask's bits is watched, so a
            # store to another byte of the word is not taken for a write of
            # the cell; a mask over several bytes is not this model.
            lanes = [i for i in range(int(size)) if (int(faulty_value) >> (8 * i)) & 0xff]
            if len(lanes) != 1:
                raise OVPSetupError(
                    f"an inverted memory cell flips bits of one byte; mask "
                    f"0x{int(faulty_value):x} spans bytes {lanes} of the word")
            self._pending["watch"] = (lanes[0], lanes[0])        # offsets into the word
        if self._stack_live and self._mode == "breakpoint" and not self._view.faultlist_csv:
            # The row's address is a placeholder; the slot is folded into
            # the live window at the stop, as QEMU's breakpoint path does. A
            # replay row carries the address that was injected and is kept.
            if self._stack is None:
                raise OVPSetupError(".stack-live needs __stack_top in the ELF")
            self._pending.update(addr="deferred", placeholder=int(address))
        return (0, 0)

    def _instant(self, instruction_count: int) -> Dict[str, int]:
        """Where the staged fault lands: a coordinate from reset (icount),
        or the (hit+1)-th execution of a pc counted from fim_init's
        entry (breakpoint)."""
        if self._mode == "breakpoint":
            hit = int(getattr(self._spec, "hit_instance", 0) or 0) if self._spec else 0
            return {"pc": int(instruction_count), "hit": hit}
        if self._mode == "stepi":
            # N single steps from the declared reset -> the coordinate from the
            # entry; check_replay refused N < reset steps.
            return {"coord": ovp_plan.stepi_coordinate(instruction_count,
                                                      self._view.stepi_reset_steps)}
        return {"coord": int(instruction_count)}

    def memory_region(self) -> Optional[Tuple[int, int]]:
        """[start, end) of the memory the campaign states (section,
        target_variable, or memory_start/end), resolved from the ELF as the
        QEMU memory campaign does; None when it states none."""
        from fim.utils.elf_parser import ELFParser
        v = self._view
        parser = ELFParser(self._elf)
        if v.target_variable:
            addr, size, is_data = parser.get_object_symbol(v.target_variable)
            if not is_data or not size:
                raise OVPSetupError(f"target_variable {v.target_variable!r} is not a sized "
                                    f"data symbol in {self._elf}")
            return addr, addr + size
        if v.section:
            start, size = parser.get_section_info(v.section)
            return start, start + size

        def bound(x, end):
            if x in (None, ""):
                return None
            if isinstance(x, str) and x.startswith("."):
                start, size = parser.get_section_info(x)
                return start + size if end else start
            return int(str(x), 0)
        lo, hi = bound(v.memory_start, False), bound(v.memory_end, True)
        if lo is None and hi is None:
            return None
        if lo is None or hi is None:
            raise OVPSetupError("memory_start and memory_end are stated together on OVP")
        return lo, hi

    def set_golden_top(self, top: Optional[int]) -> None:
        """The golden's last coordinate (total_instructions of the OVP golden),
        for the stated window of a seeded stepi draw."""
        self._golden_top = top

    def check_replay(self, faults) -> List[str]:
        """The rows' canonical targets, or ovp_plan.PlanRefused naming every
        row this board and campaign cannot run (before the first one)."""
        if self._mode == "stepi" and not self._view.faultlist_csv:
            top = getattr(self, "_golden_top", None)
            if not top:
                raise ovp_plan.PlanRefused("the OVP replay cannot run:\n  - a seeded stepi draw "
                                           "needs the golden's last coordinate "
                                           "(total_instructions) to check its window")
            bad = ovp_plan.stepi_window_problems(int(self._view.min_instructions),
                                                 int(self._view.max_instructions),
                                                 self._view.stepi_reset_steps, top)
            if bad:
                raise ovp_plan.PlanRefused("the OVP replay cannot run:\n  - " + "\n  - ".join(bad))
        region = None
        if any(f.target_type == "memory" for f in faults) and not self._stack_live:
            region = self.memory_region()
        return ovp_plan.check_replay(faults, fault_model=self._view.fault_model,
                                     word_size=self._view.memory_access_size,
                                     ram=self._ram, region=region,
                                     mode=self._mode, code=self._code, persist=self._persist,
                                     register_classes=self._register_classes,
                                     package=f"{self._sim.name}@{self._sim.version}",
                                     harts=self._harts,
                                     edges=((self._exit_addr,) if self._hart_histogram
                                            else (self._init_addr, self._exit_addr)),
                                     reset_steps=(self._view.stepi_reset_steps
                                                  if self._mode == "stepi" else 0))

    def _check_shared_reservation(self, parser, elf) -> Tuple[int, int]:
        """The declared shared reservation is this ELF's one stack region:
        its symbols resolve to exactly the region get_stack_region resolves,
        and no second recognised stack pair, nor a .stack section disagreeing,
        makes the region ambiguous. Returns (bottom, top)."""
        decl = self._view.stack_live_shared_reservation or {}
        try:
            bottom = parser.get_symbol_address(decl["bottom"])
            top = parser.get_symbol_address(decl["top"])
        except Exception as e:
            raise OVPSetupError(
                f"stack_live_shared_reservation names {decl.get('bottom')!r}/{decl.get('top')!r}, "
                f"which {elf} does not resolve ({e}).") from None
        pairs = [(lo, hi) for lo, hi in parser._STACK_SYMBOL_PAIRS
                 if parser.has_symbol(lo) and parser.has_symbol(hi)]
        section = parser.get_section_info(".stack") if ".stack" in parser._parse_sections() else None
        if len(pairs) != 1 or (section is not None and (section[0], section[0] + section[1]) != self._stack):
            raise OVPSetupError(
                f"{elf} has an ambiguous stack region (recognised pairs {pairs}, .stack section "
                f"{section}): one shared reservation must be the only one.")
        if self._stack is None or (bottom, top) != self._stack:
            raise OVPSetupError(
                f"stack_live_shared_reservation [{decl['bottom']} 0x{bottom:x}, {decl['top']} "
                f"0x{top:x}) is not {elf}'s stack region "
                f"{'none' if self._stack is None else f'[0x{self._stack[0]:x}, 0x{self._stack[1]:x})'}.")
        return bottom, top

    def _live_address(self, pending: Dict[str, Any]):
        """For a deferred .stack-live fault: live sp -> the address, by the
        fold QEMU's breakpoint path uses (memory_campaign.fold_into_live_stack)."""
        if pending.get("addr") != "deferred":
            return None
        from fim.campaigns.memory_campaign import fold_into_live_stack
        top, size, placeholder = self._stack[1], pending["size"], pending["placeholder"]
        shared = self._shared_stack

        def address(sp: int) -> int:
            # With several harts the stopping hart's sp must lie in the
            # declared shared reservation, else this row is refused (never folded).
            if shared is not None and not shared[0] <= sp < shared[1]:
                raise ValueError(
                    f"the stopping hart's sp 0x{sp:x} is outside the declared shared "
                    f"reservation [0x{shared[0]:x}, 0x{shared[1]:x}) (a private stack?)")
            return fold_into_live_stack(sp, top, size, placeholder, lambda lo, hi: lo)
        return address

    def continue_and_wait(self, timeout: float) -> InjectionRun:
        if self._pending is None:
            raise OVPSetupError("continue_and_wait with no staged fault")
        from fim.core.fault_models import apply_fault_mask
        pending, self._pending = self._pending, None
        model = self._view.fault_model
        mask = pending["mask"]
        work = self._attempt_dir(f"injection_{pending['id']:04d}")
        console = os.path.join(work, "console.txt")
        self._last_dir, self._last_state = work, None
        start = time.monotonic()
        try:
            att = run_attempt(self._argv(console, self._budget), self._env, work, float(timeout),
                              fault={k: pending[k] for k in ("id", "target", "reg", "addr",
                                                              "size", "coord", "pc", "hit",
                                                              "persist", "csr", "hart",
                                                              "invert", "watch")
                                     if k in pending},
                              write_value=lambda original: apply_fault_mask(model, original, mask),
                              address_for=self._live_address(pending))
        except ProtocolError as e:
            att = getattr(e, "attempt", None) or Attempt()
            att.error = {"what": "protocol", "detail": str(e)}
        elapsed = time.monotonic() - start
        self._last_attempt = att
        output = Path(console).read_text(errors="replace") if os.path.isfile(console) else ""
        self._last_output = output
        said = self._driver_log(att, work)
        run = self._verdict_evidence(att, pending, output, elapsed, said)
        if run.completed:
            self._last_state = self._capture_state(att)
        self._write_sidecar(pending, att, work, run)
        return run

    def _verdict_evidence(self, att: Attempt, pending: Dict[str, Any], output: str,
                          elapsed: float, said: str = "") -> InjectionRun:
        """The evidence the common classifier reads. Host failures carry the
        infrastructure marker; guest outcomes do not."""
        def infra(why: str) -> InjectionRun:
            return InjectionRun(output=output, exit_code=None, timed_out=False, crashed=False,
                                execution_time=elapsed, error_message=INFRA + why,
                                stats=self._stats(att, pending), completed=False)

        if att.error:
            return infra(f"OVP driver error {att.error.get('what')}: {att.error.get('detail')}")
        quantum = self._quantum_problem(att)
        if quantum:
            return infra(quantum)
        if att.host_timeout:
            return infra("OVP driver exceeded the host timeout (the instruction budget did not stop it)")
        end = att.end
        if not end:
            return infra(f"OVP driver ended without a result (exit {att.returncode}); "
                         f"the driver said: {said or '(nothing)'}")
        if att.aborted_reason:
            return infra(f"fault not injected: {att.aborted_reason}")
        if not att.finished:
            # An END with no DONE, or a non-zero exit after it: the record
            # may be incomplete, so it is no evidence of a guest outcome.
            return infra(f"OVP driver did not finish its protocol (DONE "
                         f"{'seen' if 'DONE' in att.order else 'missing'}, exit "
                         f"{att.returncode}); the driver said: {said or '(nothing)'}")
        if end.get("reason") == "watch_loop":
            return infra(f"the permanent fault's watchpoint stopped the run repeatedly with no "
                         f"instruction retired (count {end.get('watch_count')}): not a guest "
                         f"outcome")
        if end.get("landed") != "1" or not att.stopped:
            per_hart = f" ({end['counts']} per hart)" if end.get("counts") else ""
            return infra(f"fault never landed: the run ended ({end.get('reason')}) after "
                         f"{end.get('count')} instructions{per_hart}, before "
                         f"{self._where(pending)}")
        if end.get("injected") != "1" or not att.written:
            return infra("fault not injected: no verified write")
        reason = end.get("reason")
        stats = self._stats(att, pending)
        if reason == "budget":
            return InjectionRun(output=output, exit_code=None, timed_out=True, crashed=False,
                                execution_time=elapsed, stats=stats, completed=False)
        if reason == "trap":
            return InjectionRun(output=output, exit_code=None, timed_out=False, crashed=True,
                                execution_time=elapsed, stats=stats, completed=False,
                                error_message=(f"guest trap mcause={end.get('mcause')} "
                                               f"mepc={end.get('mepc')} mtval={end.get('mtval')}"))
        if reason in ("exit", "test_device"):
            if end.get("init_seen") != "1":
                return infra("the program exited without reaching fim_init (unobserved boundary)")
            # The program reached fim_exit, so its console and observables are
            # read as for any completed run; the code says if it is a crash.
            code = int(end.get("exit_code", 0))
            return InjectionRun(output=output, exit_code=code, timed_out=False,
                                crashed=fim_exit_is_crash(code), execution_time=elapsed,
                                stats=stats, completed=True)
        # A simulator stop (no fim_exit, no trap through the guest's vector)
        # keeps its real reason, code and place.
        stop = (f"OVP stopped for {end.get('stop_reason') or reason} "
                f"(sr={end.get('sr')}, pc={end.get('pc')}, count={end.get('count')})")
        if ACCESS_STOP.fullmatch(str(end.get("stop_reason") or "").strip()):
            # After the fault the program accessed an address with no memory:
            # its own doing, and a crash as on RTL and gem5. OVP stops
            # on the access itself, before the hart takes the trap.
            return InjectionRun(output=output, exit_code=None, timed_out=False, crashed=True,
                                execution_time=elapsed, stats=stats, completed=False,
                                error_message=f"{stop}: the program accessed an address "
                                              f"outside memory")
        return infra(f"{stop} with no guest trap; not counted as a guest crash")

    def _quantum_problem(self, att: Attempt) -> Optional[str]:
        """With several harts, why the run's time slice is not the package's
        quantum, or None."""
        if self._harts == 1 or not att.ready:
            return None
        said = att.ready.get("time_slice")
        try:
            ok = abs(float(said) - self._quantum) <= 1e-9 * self._quantum
        except (TypeError, ValueError):
            ok = False
        if ok:
            return None
        return (f"the OVP run's scheduling time slice is {said!r}, not the package's quantum "
                f"{self._quantum!r}")

    @staticmethod
    def _where(pending: Dict[str, Any]) -> str:
        if "pc" in pending:
            return f"hit {pending['hit']} of pc 0x{pending['pc']:x} in the window"
        if "hart" in pending:
            # The hart's own count, not the sum.
            return f"coordinate {pending['coord']} of hart {pending['hart']}'s own count"
        return f"coordinate {pending['coord']}"

    def _stats(self, att: Attempt, pending: Dict[str, Any]) -> Dict[str, Any]:
        report = {}
        if "hit" in pending:
            report["hit_instance"] = pending["hit"]
        if "hart" in pending:
            # The hart written and the hart whose execution stopped the
            # run, kept apart.
            report["write_hart"] = pending["hart"]
            if att.stopped:
                report["stop_hart"] = att.stopped.get("stop_hart")
                report["stop_counts"] = att.stopped.get("counts")
        if pending.get("target") == "mem":
            size = pending["size"]
            if att.chosen_addr is not None:
                report["target_name"] = f"0x{att.chosen_addr:x}"
                if att.bytes_at and att.bytes_at.get("bytes"):
                    report["original_value"] = hex(word_from_bytes(att.bytes_at["bytes"], size))
            if att.stopped and att.stopped.get("bytes"):
                report["original_value"] = hex(word_from_bytes(att.stopped["bytes"], size))
            if att.written and att.written.get("readback"):
                report["faulty_value"] = hex(word_from_bytes(att.written["readback"], size))
        else:
            if att.stopped:
                report["original_value"] = att.stopped.get("original")
            if att.written:
                report["faulty_value"] = att.written.get("readback")
        return {"injection_report": report, "ovp": att.to_evidence()}

    def _write_sidecar(self, pending: Dict[str, Any], att: Attempt, work: str,
                       run: InjectionRun) -> None:
        """Per-fault native evidence keyed by HFIM injection ID."""
        d = Path(self._output_dir) / EVIDENCE_DIR
        d.mkdir(parents=True, exist_ok=True)
        record = {
            "evidence_version": EVIDENCE_VERSION,
            "injection_id": pending["id"],
            "requested": self._requested(pending),
            "observed": {
                "stop_count": att.stopped.get("count") if att.stopped else None,
                "stop_pc": att.stopped.get("pc") if att.stopped else None,
                "original": att.stopped.get("original") if att.stopped else None,
                "written": att.written.get("value") if att.written else None,
                "readback": att.written.get("readback") if att.written else None,
                "bytes_before": (att.bytes_at or att.stopped or {}).get("bytes"),
                "stop_hit": att.stopped.get("hit") if att.stopped else None,
                "stop_sp": att.stopped.get("sp") if att.stopped else None,
                "stop_sp_hart": att.stopped.get("sp_hart") if att.stopped else None,
                "stop_hart": att.stopped.get("stop_hart") if att.stopped else None,
                "write_hart": att.stopped.get("hart") if att.stopped else None,
                "stop_counts": att.stopped.get("counts") if att.stopped else None,
                "written_hart": att.written.get("hart") if att.written else None,
                "address_injected": (f"0x{att.chosen_addr:x}" if att.chosen_addr is not None
                                     else None),
                "rewrites": att.rewrites,
                "csr_effect": att.csr_effect,
                "watch_stops": (att.end or {}).get("watch_stops"),
                "reapplied": (att.end or {}).get("reapplied"),
                "kept": (att.end or {}).get("kept"),
                "bytes_written": att.written.get("bytes") if att.written else None,
                "requested_value": (f"0x{att.requested_value:x}"
                                    if att.requested_value is not None else None),
                "requested_bytes": att.requested_bytes,
                "end": att.end,
            },
            "event_order": att.order,
            "attempt_dir": os.path.relpath(work, self._output_dir),
            "host": {"timed_out": run.timed_out, "crashed": run.crashed,
                     "completed": run.completed, "error": run.error_message},
            "identity": self.identity,
        }
        self._write_json(os.path.join(work, "evidence.json"), att.to_evidence())
        self._write_json(str(d / f"injection_{pending['id']:04d}.json"), record)

    @staticmethod
    def _requested(pending: Dict[str, Any]) -> Dict[str, Any]:
        if "pc" in pending:
            common = {"pc": f"0x{pending['pc']:x}", "hit_instance": pending["hit"],
                      "mask": f"0x{pending['mask']:x}"}
        else:
            common = {"coordinate": pending["coord"], "mask": f"0x{pending['mask']:x}",
                      "stop_count_expected": pending["coord"] - 1}
        common["persistence"] = ("permanent (inverted cell)" if pending.get("invert")
                                 else "permanent" if pending.get("persist") else "transient")
        if "hart" in pending:
            common["hart"] = pending["hart"]
        if pending.get("csr"):
            return dict(common, target="csr", csr=pending["canonical"])
        if pending.get("target") == "mem":
            return dict(common, target="memory", address=pending["canonical"],
                        size=pending["size"],
                        **({"address_rule": "live stack (deferred)",
                            "placeholder": f"0x{pending['placeholder']:x}"}
                           if pending.get("addr") == "deferred" else {}))
        return dict(common, target="register", register=pending["canonical"],
                    model_register=pending["reg"])

    @staticmethod
    def _write_json(path: str, data: Any) -> None:
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True, default=str)
        os.replace(tmp, path)

    # -- interface -----------------------------------------------------------

    def last_observed_state(self):
        return self._last_state

    def last_output_dir(self) -> str:
        return self._last_dir

    def get_output(self) -> str:
        return self._last_output

    def bit_width_cap(self, target_type: str) -> Optional[int]:
        return ovp_plan.REGISTER_WIDTH

    @property
    def supports_pc_exclude(self) -> bool:
        # The exclusion filters HFIM's shared breakpoint draw.
        return True

    def cleanup(self) -> None:
        self._pending = None

    def is_available(self) -> bool:
        return bool(self._driver and os.path.isfile(self._driver))


__all__ = ["OVPSimulatorController", "OVPSetupError", "EVIDENCE_VERSION"]
