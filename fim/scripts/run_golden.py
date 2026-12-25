#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""
Golden Run Script for FIM.

This script executes a benchmark without faults to capture reference data:
- Expected UART output (expected_output.txt)
- Execution trace with PC values and register snapshots (trace.json)
- Checkpoints at specified locations for campaign fast-forward

The golden run data serves as the baseline for fault injection campaign comparison.
"""

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

# Add FIM package to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from fim.core import QEMUController, GDBController, CheckpointManager
from fim.core.qemu_launch import qemu_launch
from fim.core.clock_view import GEM5_GOLDEN_CAP_S, injection_clock
from fim.core.golden_view import (compared_variables, golden_spec,
                                  memory_regions as golden_memory_regions)
from fim.utils import board as _board
from fim.core.gdb_controller import GDBError
from fim.utils import get_logger, initialize_logging, ELFParser
from fim.utils.config import load_config, ConfigError
from fim.utils.sp_probes import (GDB_REPORT, gdb_tracker_commands, parse_gdb_report,
                                 sp_probe_addresses)
from fim.campaigns.fault_plan import needs_stack_envelope
from fim.analysis import ObservableState, StateCaptureError


# Constants: these are fallback defaults; toolchains.json overrides per arch.
DEFAULT_QEMU = "qemu-system-riscv64"
DEFAULT_GDB = "gdb-multiarch"
DEFAULT_GDB_PORT = 1234
DEFAULT_QMP_PORT = 4444
DEFAULT_TIMEOUT = 60  # seconds; a gem5 Golden takes its campaign's (_run_gem5_golden)
# An RTL Golden's wall cap when neither --timeout nor a numeric campaign
# timeout gives one: a 4-core design runs zephyr_pi in five to seven minutes.
RTL_GOLDEN_CAP_S = 7200
DEFAULT_SP_PROBE_BUDGET = 1800  # seconds the sp probe pass may take
TRACE_SAMPLE_INTERVAL = 100  # Sample trace every N instructions


class GoldenRunError(Exception):
    """Exception raised during golden run execution."""
    pass


def match_breakpoint(pc: int, candidates) -> Optional[str]:
    """The owner of a breakpoint stop at `pc`, from (owner, address) pairs.

    An exact address match wins. Only when no address matches exactly does
    the few-byte alignment tolerance apply, and then the nearest address
    wins (ties: the first listed). Addresses that are None are ignored.
    """
    known = [(owner, addr) for owner, addr in candidates if addr is not None]
    for owner, addr in known:
        if addr == pc:
            return owner
    near = [(abs(pc - addr), i, owner) for i, (owner, addr) in enumerate(known)
            if abs(pc - addr) <= 4]
    return min(near)[2] if near else None


class GoldenRunner:
    """
    Orchestrates golden run execution.

    The golden runner coordinates QEMU, GDB, and checkpoint managers to execute
    a benchmark without faults while capturing reference data.
    """

    def __init__(
        self,
        benchmark: str,
        elf_path: str,
        output_dir: str = "golden",
        qemu_binary: str = DEFAULT_QEMU,
        gdb_binary: str = DEFAULT_GDB,
        gdb_port: int = DEFAULT_GDB_PORT,
        qmp_port: int = DEFAULT_QMP_PORT,
        timeout: int = DEFAULT_TIMEOUT,
        checkpoint_locations: Optional[List[str]] = None,
        config_path: Optional[str] = None,
        force_checkpoints: bool = False,
        sp_envelope: bool = False,
        sp_probe_budget: float = DEFAULT_SP_PROBE_BUDGET,
        auto_envelope: bool = True,
    ):
        """
        Initialize golden runner.

        Args:
            benchmark: Name of the benchmark (e.g., "hello_world", "quicksort_dmr").
            elf_path: Path to the ELF binary to execute.
            output_dir: Base directory for golden run output (default: "golden").
            qemu_binary: Path to QEMU executable.
            gdb_binary: Path to GDB executable.
            gdb_port: TCP port for GDB server.
            qmp_port: TCP port for QMP socket.
            timeout: Execution timeout in seconds.
            checkpoint_locations: List of function names for checkpoint creation.
            config_path: Optional path to campaign config for checkpoint locations.
            force_checkpoints: If True, overwrite existing checkpoints.
            sp_envelope: If True, capture the exact deepest stack pointer by
                probing every sp-lowering instruction (needed for .stack-live
                in icount/timer mode).
            sp_probe_budget: Seconds the sp probe pass may take before it
                stops with an error (the probes are slow on a call-heavy program).
            auto_envelope: If True (an unkeyed Golden), a .stack-live campaign
                config turns sp_envelope on by itself and the envelope goes into
                trace.json. A keyed Golden passes False: its envelope is an
                Envelope Artifact of its own (measure_envelope_only).

        Raises:
            FileNotFoundError: If ELF file doesn't exist.
            ValueError: If ports are invalid.
        """
        self.benchmark = benchmark
        self.elf_path = elf_path
        self.output_dir = Path(output_dir)
        self.qemu_binary = qemu_binary
        self.gdb_binary = gdb_binary
        self.gdb_port = gdb_port
        self.qmp_port = qmp_port
        self.timeout = timeout
        self.checkpoint_locations = checkpoint_locations or []
        self.config_path = config_path
        self.config = None  # Loaded lazily from config_path; _initialize_controllers reads it.
        self.force_checkpoints = force_checkpoints
        self.fim_exit_addr = None  # Set during _initialize_controllers
        self.sp_envelope = sp_envelope
        self.sp_probe_budget = sp_probe_budget
        self.auto_envelope = auto_envelope
        self._sp_probe_deadline: Optional[float] = None
        self._sp_probe_count = 0
        self._sp_probes: set = set()
        self._sp_probe_hits = 0
        self._sp_probe_min: Optional[int] = None
        # fim_exit's argument when the run ended there without QEMU exiting.
        self._fim_exit_code: Optional[int] = None

        # Create logger
        self.logger = get_logger(f"fim.golden.{benchmark}")

        # Output paths
        self.golden_dir = self.output_dir / benchmark
        self.trace_path = self.golden_dir / "trace.json"
        self.output_path = self.golden_dir / "expected_output.txt"
        self.observable_state_path = self.golden_dir / "observable_state.json"
        self.initial_registers_path = self.golden_dir / "initial_registers.json"
        self.final_registers_path = self.golden_dir / "final_registers.json"
        self.checkpoints_dir = self.golden_dir / "checkpoints"

        # Runtime state
        self.qemu: Optional[QEMUController] = None
        self.gdb: Optional[GDBController] = None
        self.checkpoint_mgr: Optional[CheckpointManager] = None
        self.elf_parser: Optional[ELFParser] = None

        # Snapshot storage for checkpoints
        self.snapshot_path = self.golden_dir / "snapshot.qcow2"

        # Instruction count plugin output
        self.icount_json_path = self.golden_dir / "icount.json"

        # Trace data
        self.trace: List[Dict[str, Any]] = []
        self.instruction_count = 0
        self.fim_init_icount = 0

        # Checkpoint address map (populated in _set_checkpoints)
        self._checkpoint_address_map: Dict[int, str] = {}
        # Stops set before the run (fim_exit, the state capture), re-armed
        # after a snapshot clears every breakpoint.
        self._stop_breakpoints: List[str] = []

        # Serial feeder subprocess (for benchmarks needing a serial partner)
        self._serial_feeder: Optional[subprocess.Popen] = None

        # Timing: record wall-clock time from checkpoint continue to first stop
        # Used by campaign to calibrate timer-based injection
        # NOTE: We measure checkpoint-to-first-stop, NOT checkpoint-to-exit,
        # because state capture (register/memory reads) at the breakpoint adds
        # significant overhead that doesn't exist during campaign execution.
        self._checkpoint_created = False  # Set after main checkpoint is created
        self._checkpoint_continue_time: Optional[float] = None
        self._first_stop_after_checkpoint_time: Optional[float] = None
        # Unconditional fallback timing, set for every golden
        # run regardless of whether a checkpoint fires. See run()'s
        # execution loop for where this gets measured.
        self._exec_loop_wall_time: Optional[float] = None

    def _qemu_view(self, machine: str = "virt", cpu: str = "rv64"):
        """The QEMU View of the golden run, the same one
        the campaign builds; fixed by the first call with the machine and
        CPU the ELF and the package give."""
        view = getattr(self, "_qemu_view_cache", None)
        if view is None:
            from fim.core.qemu_launch import qemu_launch
            view = self._qemu_view_cache = qemu_launch(self.config or {}, machine, cpu)
        return view

    def _load_config_if_available(self) -> Optional[Dict[str, Any]]:
        """
        Load campaign config if provided to extract checkpoint locations.

        Returns:
            Config dictionary or None if not available.
        """
        if not self.config_path:
            return None

        try:
            config = load_config(self.config_path)
            self.logger.info(f"Loaded config from {self.config_path}")
            # The golden run defines the reference the whole campaign is
            # measured against, so where observable_outputs came from
            # belongs in this log too.
            for f in golden_spec(config).included_files:
                if f.get("keys"):
                    self.logger.info("Using included file %s: %s",
                                     f["path"], ", ".join(f["keys"]))
            return config
        except ConfigError as e:
            # A file the loader refuses (for example a partial fim.yaml) is
            # not measured from raw YAML: the golden runs without a
            # campaign configuration, and says why.
            self.logger.warning(f"--config {self.config_path} not used: {e}")
            return None

    def _discard_golden_artifacts(self) -> None:
        """Remove what a rejected golden already wrote, so nothing mistakes
        it for a usable reference."""
        for path in (self.trace_path, self.observable_state_path,
                     self.icount_json_path, self.output_path):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as e:
                self.logger.warning(f"could not remove {path}: {e}")

    def _setup_directories(self) -> None:
        """Create golden run directory structure."""
        self.logger.info(f"Creating golden run directory: {self.golden_dir}")
        self.golden_dir.mkdir(parents=True, exist_ok=True)
        self.checkpoints_dir.mkdir(parents=True, exist_ok=True)
        # Artifacts this run regenerates. A copy left by an earlier golden
        # would otherwise survive a run whose plugin or capture failed and
        # be read back as if this run had produced it.
        for stale in (self.observable_state_path, self.icount_json_path):
            try:
                stale.unlink()
                self.logger.info(f"Removed previous {stale.name}")
            except FileNotFoundError:
                pass

    def _resolve_ports(self) -> None:
        """Free loopback ports for the GDB server and QMP, unless the caller
        named ports other than the defaults.

        A Golden on the fixed 1234/4444 collided with any other Golden
        measured at the same moment on the host: two Preparation Jobs of two
        Workspaces, or of two Members, and the second QEMU exited at once.
        Injection Jobs take kernel-assigned ports (base_campaign.py), and so
        does the Golden.
        """
        from fim.core.qemu_controller import alloc_free_tcp_port
        if self.gdb_port in (0, DEFAULT_GDB_PORT):
            self.gdb_port = alloc_free_tcp_port()
        if self.qmp_port in (0, DEFAULT_QMP_PORT) or self.qmp_port == self.gdb_port:
            qmp = alloc_free_tcp_port()
            while qmp == self.gdb_port:
                qmp = alloc_free_tcp_port()
            self.qmp_port = qmp

    def _initialize_controllers(self) -> None:
        """Initialize QEMU, GDB, and checkpoint managers."""
        self._resolve_ports()
        self.logger.info(f"Golden ports: gdb {self.gdb_port}, qmp {self.qmp_port}")
        # The checkpoint block resolves to an
        # anchor address + label and rides the existing creation flow.
        self._ckpt = None
        if golden_spec(self.config).checkpoint_stated:
            from fim.core.checkpoint_policy import (
                parse_checkpoint_config, CheckpointConfigError)
            from fim.utils.elf_parser import ELFParser as _EP
            try:
                _ep = _EP(str(self.elf_path))
                self._ckpt = parse_checkpoint_config(self.config, _ep, self.logger)
            except CheckpointConfigError as e:
                raise RuntimeError(f"checkpoint config error: {e}")
            if self._ckpt:
                self.checkpoint_locations = [self._ckpt['anchor_label']]

        # Load ELF symbols early to resolve fim_init for plugin
        self.logger.info(f"Parsing ELF file: {self.elf_path}")
        self.elf_parser = ELFParser(self.elf_path)

        # Detect arch from ELF to pick correct CPU/machine/binary defaults
        # (must happen before plugin discovery so we know the right QEMU path)
        try:
            from fim.utils.elf_parser import detect_elf_arch
            arch = detect_elf_arch(self.elf_path)
            from fim.core.qemu_launch import default_machine_cpu
            self._arch_name, qemu_machine, qemu_cpu = default_machine_cpu(arch)
            # --qemu/--gdb, else the Simulator Machine Binding: the rule
            # the campaign and the Records use, so the
            # golden runs the QEMU the injections run and the Golden Record
            # fingerprints. A `simulator:` package replaces it below.
            from fim.core.machine_binding import qemu_binding
            cfg = self.config or {}
            spec = golden_spec(cfg)
            binding = qemu_binding(cfg, str(self.elf_path), None)
            if self.qemu_binary == DEFAULT_QEMU:
                self.qemu_binary = binding.binary
            if self.gdb_binary == DEFAULT_GDB:
                self.gdb_binary = binding.gdb
            if spec.firmware_path:
                # A firmware boot runs the machine's own CPUs; no -cpu is
                # passed, so naming the ELF's default CPU here misled.
                self.logger.info(
                    f"Detected ELF arch: {self._arch_name} (firmware boot on "
                    f"{qemu_launch(cfg, qemu_machine, qemu_cpu).machine}, which fixes its CPUs)")
            else:
                self.logger.info(f"Detected ELF arch: {self._arch_name} (cpu={qemu_cpu})")
        except Exception:
            qemu_cpu     = "rv64"
            qemu_machine = "virt"
            self._arch_name = "riscv64"

        # A `simulator:` reference resolves a packaged
        # simulator (binary + form + image/env), exactly as the gem5 branch
        # of this same method already does. toolchains.json (above) stays
        # the fallback for a config with no simulator: line, e.g. a bare
        # ELF given directly to `hfim golden --elf`.
        self.docker_image = None
        self.docker_env: Dict[str, str] = {}
        try:
            from fim import __version__ as _core_version
            from fim.core.simulator_manifest import resolve_simulator
            _sim = resolve_simulator(self.config or {}, _core_version)
        except Exception as e:
            # Same rule as the campaign: a pinned simulator that does not
            # resolve is an error, never a silent fallback to another QEMU.
            _pinned = golden_spec(self.config).simulator
            if _pinned:
                raise GoldenRunError(
                    f"simulator {_pinned!r} could not be "
                    f"resolved: {e}") from e
            _sim = None
        # A pinned package that does not declare QEMU cannot run this golden.
        # Reading its name instead sent such runs to toolchains.json's QEMU.
        if _sim is not None and not _sim.drives("qemu"):
            raise GoldenRunError(
                f"simulator {_sim.name}@{_sim.version} declares backends "
                f"{_sim.backends or '(none)'} in its manifest, not qemu, and this "
                f"golden runs on QEMU. Pin a QEMU package, or add qemu to the "
                f"package's backends: if it is one.")
        # The fixes the board needs in its QEMU (board.yaml), checked against
        # what the simulator package carries, as each injection does.
        try:
            _patch_note = _board.check_qemu_patches(
                self.config or {},
                _sim.raw if (_sim is not None and _sim.drives("qemu")) else None)
        except ValueError as e:
            raise GoldenRunError(str(e)) from e
        if _patch_note:
            self.logger.warning(_patch_note)
        if _sim is not None and _sim.drives("qemu"):
            from fim.core.machine_binding import qemu_binding
            self.qemu_binary = qemu_binding(self.config or {}, str(self.elf_path), _sim).binary
            # The package says which machine/cpu its build actually
            # implements; toolchains.json's c906fdv is a XuanTie model an
            # upstream QEMU has never carried, so it fails at launch. The
            # same chain the campaign uses (qemu_launch.default_machine_cpu).
            try:
                from fim.utils.elf_parser import detect_elf_arch
                _elf_arch = detect_elf_arch(self.elf_path)
            except Exception:
                _elf_arch = {}
            from fim.core.qemu_launch import cpu_origin, default_machine_cpu
            _arch, qemu_machine, qemu_cpu = default_machine_cpu(_elf_arch, _sim.archs)
            # The CPU the board (or the campaign) asks for must be one the
            # package provides. A firmware boot passes no -cpu.
            if not golden_spec(self.config or {}).firmware_path:
                from fim.core.simulator_manifest import SimulatorManifestError, check_cpu
                try:
                    check_cpu(_sim, _arch, self._qemu_view(qemu_machine, qemu_cpu).cpu,
                              cpu_origin(self.config or {}),
                              golden_spec(self.config or {}).template_simulator)
                except SimulatorManifestError as e:
                    raise GoldenRunError(str(e)) from e
            # The package's gdb is used in both forms, but it means
            # different things: a host path natively, and a path inside
            # the image under docker, where GDBController runs it in a
            # container of its own (the image ships gdb-multiarch, so
            # nothing needs installing on this machine).
            if _sim.gdb:
                self.gdb_binary = _sim.gdb
            if _sim.plugins.get("icount_breakpoint"):
                self._icount_plugin_override = _sim.plugins["icount_breakpoint"]
            if _sim.form == "docker":
                self.docker_image, self.docker_env = _sim.image, _sim.env
            else:
                from fim.core.machine_binding import apply_package_env
                apply_package_env(_sim.env)
            self.logger.info("simulator %s@%s (%s form): golden binary=%s",
                              _sim.name, _sim.version, _sim.form, self.qemu_binary)

        # Create qcow2 snapshot file if checkpoints are configured
        snapshot_file = None
        if self.checkpoint_locations:
            self.logger.info(f"Creating qcow2 snapshot file: {self.snapshot_path}")
            # Derive qemu-img path from qemu binary path
            qemu_img = str(Path(self.qemu_binary).parent / "qemu-img")
            QEMUController.create_snapshot_file(
                path=str(self.snapshot_path),
                size="64M",
                qemu_img_binary=qemu_img,
                docker_image=getattr(self, "docker_image", None),
            )
            snapshot_file = str(self.snapshot_path)
            self.logger.info("qcow2 snapshot file created")

        # Configure icount plugin for instruction counting
        # Skip for timer mode: icount plugin slows serial I/O heavily
        injection_mode = injection_clock(self.config or {}).injection_mode
        plugin_path = None
        plugin_args = None

        if injection_mode == 'timer':
            self.logger.info("Timer injection mode, skipping icount plugin for faster execution")
            icount_plugin_so = None
        elif getattr(self, "docker_image", None):
            # The manifest resolver already gave us the plugin's path INSIDE
            # the image (e.g. /opt/qemu/lib/libicount_breakpoint.so); that
            # path does not exist on the host, so the .exists() discovery
            # below would always miss it under docker.
            icount_plugin_so = Path(getattr(self, "_icount_plugin_override", "") or "")
            if not str(icount_plugin_so):
                icount_plugin_so = None
        else:
            # Discovery, as the campaign does it (_find_icount_plugin): the
            # simulator package's plugin (a native install keeps it under its
            # prefix's lib/), then <qemu_binary_dir>/plugins/, then fim/plugins/.
            # Missing the package's one took the golden without a window, so
            # the campaign had no histogram to draw its points from.
            override = getattr(self, "_icount_plugin_override", None)
            icount_plugin_so = Path(override) if override else None
            if icount_plugin_so is None or not icount_plugin_so.exists():
                icount_plugin_so = Path(self.qemu_binary).parent / "plugins" / "libicount_breakpoint.so"
            if not icount_plugin_so.exists():
                icount_plugin_so = Path(__file__).parent.parent / "plugins" / "libicount_breakpoint.so"

        _plugin_present = (icount_plugin_so is not None
                           and (getattr(self, "docker_image", None) or icount_plugin_so.exists()))
        if _plugin_present:
            self.logger.info(f"Found icount plugin: {icount_plugin_so}")
            plugin_path = str(icount_plugin_so)

            # Resolve fim_init and fim_exit addresses from ELF
            fim_init_addr = None
            fim_exit_addr = None
            try:
                func_addrs = self.elf_parser.get_function_addresses()
                if "fim_init" in func_addrs:
                    fim_init_addr = self.elf_parser.get_symbol_address("fim_init")
                    self.logger.info(f"Resolved fim_init to 0x{fim_init_addr:x}")
                else:
                    self.logger.warning("fim_init symbol not found in ELF - plugin will report 0 for fim_init_icount")
                if "fim_exit" in func_addrs:
                    fim_exit_addr = self.elf_parser.get_symbol_address("fim_exit")
                    self.logger.info(f"Resolved fim_exit to 0x{fim_exit_addr:x}")
            except Exception as e:
                self.logger.warning(f"Failed to resolve FIM symbols: {e}")

            # Build plugin arguments: output=<path>,fim_init_addr=<hex>,fim_exit_addr=<hex>
            # Absolute: under the docker form this exact string is read
            # inside the container, where a relative path would resolve
            # against the container's cwd instead of the host's.
            plugin_args = f"output={self.icount_json_path.resolve()}"
            if fim_init_addr is not None:
                plugin_args += f",fim_init_addr=0x{fim_init_addr:x}"
            if fim_exit_addr is not None:
                plugin_args += f",fim_exit_addr=0x{fim_exit_addr:x}"
            # Attach the per-PC window counter to the program's own code
            # only. The histogram is the same either way (nothing outside
            # the program runs inside the window), but whatever runs before
            # it, a firmware, a bootloader, a ROM, would pay a callback on
            # every instruction; on PolarFire that slowed the HSS enough to
            # break its timed boot. Taken from the ELF, so it fits any board.
            if fim_init_addr is not None and fim_exit_addr is not None:
                code = self.elf_parser.get_executable_range()
                if code is not None:
                    plugin_args += (f",instrument_lo=0x{code[0]:x}"
                                    f",instrument_hi=0x{code[1]:x}")

            self.logger.info(f"Plugin args: {plugin_args}")
        else:
            self.logger.warning(
                f"icount plugin not found at {icount_plugin_so} - "
                "instruction counting will not be available. "
                "Build with: make -C fim/plugins/"
            )

        self.logger.info("Initializing QEMU controller")
        self.qemu = QEMUController(
            elf_path=self.elf_path,
            qemu_binary=self.qemu_binary,
            gdb_port=self.gdb_port,
            qmp_port=self.qmp_port,
            snapshot_file=snapshot_file,
            snapshot_mode=False,
            plugin_path=plugin_path,
            plugin_args=plugin_args,
            docker_image=self.docker_image,
            docker_env=self.docker_env,
            # Same machine, RAM, cores and boot path as the campaign.
            **self._qemu_view(qemu_machine, qemu_cpu).controller_kwargs(),
        )

        self.logger.info("Starting QEMU process")
        self.qemu.start()

        # Build serial feeder command (launched later, right before execution)
        self._feeder_cmd = None
        # Honor the coprocess.injection
        # spelling in goldens too (it is the same slot as serial_feeder_cmd).
        # A config from load_config was validated and normalized there, and
        # is read-only; only the raw fail-open read below still needs it.
        from fim.core.configuration.frozen import FrozenConfig
        if self.config and not isinstance(self.config, FrozenConfig):
            try:
                from fim.core.configuration.lifecycle_rules import validate_and_normalize
                from fim.core.lifecycle import LifecycleConfigError
                validate_and_normalize(self.config, self.logger)
            except LifecycleConfigError as e:
                raise RuntimeError(f"lifecycle config error: {e}")
        from fim.core.hook_view import hook_spec
        serial_feeder_cmd = hook_spec(self.config or {}).feeder_cmd
        if serial_feeder_cmd:
            pty_path = self.qemu.get_serial_pty_path()
            if pty_path:
                cmd_str = serial_feeder_cmd.replace('{pty}', pty_path)
                if '{benchmark_dir}' in cmd_str and self.elf_path:
                    elf_p = Path(self.elf_path).resolve()
                    if elf_p.parent.name == 'build':
                        bench_dir = str(elf_p.parent.parent)
                    else:
                        bench_name = elf_p.stem
                        for suffix in ('_riscv64', '_aarch64'):
                            if bench_name.endswith(suffix):
                                bench_name = bench_name[:-len(suffix)]
                                break
                        from fim.core.machine_binding import legacy_benchmark_roots
                        for base in legacy_benchmark_roots():
                            candidate = base / bench_name
                            if candidate.exists():
                                bench_dir = str(candidate)
                                break
                        else:
                            bench_dir = str(elf_p.parent)
                    cmd_str = cmd_str.replace('{benchmark_dir}', bench_dir)
                if '{injection_outdir}' in cmd_str:
                    # Golden has no injections; map {injection_outdir} to the
                    # golden_dir so a "golden trajectory" is captured as the
                    # baseline that injection runs are later compared against.
                    self.golden_dir.mkdir(parents=True, exist_ok=True)
                    cmd_str = cmd_str.replace(
                        '{injection_outdir}', str(self.golden_dir)
                    )
                from fim.core.machine_binding import feeder_venv
                user_venv = feeder_venv()
                if not user_venv:
                    fim_venv = Path(__file__).resolve().parent.parent.parent / '.venv'
                    if fim_venv.exists():
                        user_venv = str(fim_venv)
                if user_venv and 'python3' in cmd_str and '/python3' not in cmd_str:
                    cmd_str = cmd_str.replace('python3', os.path.join(user_venv, 'bin', 'python3'), 1)
                self._feeder_cmd = cmd_str

        time.sleep(1.0)

        self.logger.info("Initializing GDB controller")
        self.gdb = GDBController(
            gdb_binary=self.gdb_binary,
            host="127.0.0.1",
            port=self.gdb_port,
            arch=self._arch_name,
            docker_image=self.docker_image,
            docker_mounts=[self.elf_path],
            # Same as the campaign (base_campaign builds it the same way):
            # a multi-cluster machine needs every cluster resumed, or one
            # stays halted (PolarFire's E51) and never hands over.
            firmware_boot=_board.multi_cluster(self.config or {}),
        )

        self.logger.info("Connecting to GDB server")
        self.gdb.connect(elf_path=self.elf_path)

        # Link GDB to QEMU for exit detection
        self.gdb.set_qemu_controller(self.qemu)
        # Bind the second cluster exactly as each injection does, or a
        # firmware boot never gets past the firmware.
        self.gdb.bind_firmware_clusters(self.config or {})

        # Set breakpoint at fim_exit so GDB detects completion on any arch.
        # On RISC-V, QEMU exits via sifive_test; on aarch64/others, PSCI may not
        # terminate the process, so the breakpoint is the reliable detection method.
        self.fim_exit_addr = self.elf_parser.get_symbol_address("fim_exit") if self.elf_parser.has_symbol("fim_exit") else None
        if self.fim_exit_addr:
            self.gdb.set_breakpoint(f"*{hex(self.fim_exit_addr)}")
            self._stop_breakpoints.append(f"*{hex(self.fim_exit_addr)}")
            self.logger.info(f"Set completion breakpoint at fim_exit ({hex(self.fim_exit_addr)})")

        # ELF parser already initialized in _initialize_controllers for plugin config
        # No need to re-parse here

        # Initialize checkpoint manager
        self.logger.info("Initializing checkpoint manager")
        self.checkpoint_mgr = CheckpointManager(
            qemu=self.qemu,
            benchmark_name=self.benchmark,
            base_dir=str(self.output_dir),
        )


    def _set_checkpoints(self) -> None:
        """Set breakpoints at checkpoint locations and record their addresses."""
        # Map from address to checkpoint location name for breakpoint identification
        self._checkpoint_address_map: Dict[int, str] = {}

        if not self.checkpoint_locations:
            self.logger.info("No checkpoint locations specified")
            return

        self.logger.info(
            f"Setting breakpoints at {len(self.checkpoint_locations)} checkpoint locations"
        )

        for location in self.checkpoint_locations:
            try:
                # Block anchors are pre-resolved and use a
                # HARDWARE breakpoint (never a memory patch: nothing to
                # fossilize into the snapshot).
                if getattr(self, '_ckpt', None) and location == self._ckpt['anchor_label']:
                    addr = self._ckpt['anchor_addr']
                    self._checkpoint_address_map[addr] = location
                    self.gdb.set_breakpoint(addr, hardware=True)
                    self.logger.info(
                        f"Set checkpoint HW breakpoint at: {location} (0x{addr:x})")
                    continue
                # Try to resolve symbol address
                addr = None
                if self.elf_parser and location in self.elf_parser.get_function_addresses():
                    addr = self.elf_parser.get_symbol_address(location)
                    self.logger.debug(f"Resolved {location} to address 0x{addr:x}")
                    # Store mapping from address to location name
                    self._checkpoint_address_map[addr] = location

                # Set breakpoint (GDB handles both symbols and addresses)
                self.gdb.set_breakpoint(location)
                self.logger.info(f"Set checkpoint breakpoint at: {location}")
            except Exception as e:
                self.logger.warning(f"Failed to set breakpoint at {location}: {e}")

    def _capture_trace_entry(self) -> None:
        """Capture a trace entry with PC and selected register values."""
        try:
            pc = self.gdb.get_pc()

            # Capture key registers for trace (not all 32 to keep size manageable)
            registers = {}
            for reg in ['ra', 'sp', 'a0', 'a1', 'a2', 'a3', 't0', 't1']:
                try:
                    registers[reg] = self.gdb.read_register(reg)
                except Exception:
                    # Register read can fail during initialization, skip it
                    pass

            trace_entry = {
                "instruction_count": self.instruction_count,
                "pc": pc,
                "registers": registers,
            }

            self.trace.append(trace_entry)
        except Exception as e:
            self.logger.debug(f"Failed to capture trace entry: {e}")

    def _sp_probe_addresses(self) -> List[int]:
        """The address after every sp-lowering instruction (exact sp minimum)."""
        sections = self.elf_parser.get_executable_sections()
        if not sections:
            raise GoldenRunError("sp envelope: ELF has no executable section")
        insns = []
        for name, (addr, size) in sections.items():
            insns.extend(self.gdb.disassemble_range(addr, addr + size))
        insns.sort()
        # The pass ends at fim_exit, whose own stop must stay a stop.
        addrs = [a for a in sp_probe_addresses(insns) if a != self.fim_exit_addr]
        if not addrs:
            raise GoldenRunError("sp envelope: no sp-lowering instruction found")
        self.logger.info(f"sp envelope: {len(addrs)} probes over {len(insns)} instructions")
        self._sp_probe_count = len(addrs)
        return addrs

    def _install_sp_probes(self) -> None:
        """Probes hfim handles itself, one GDB round trip per stop."""
        for addr in self._sp_probe_addresses():
            self.gdb.set_breakpoint(addr)
            self._sp_probes.add(addr)

    def _install_gdb_sp_probes(self) -> bool:
        """Probes GDB handles itself (GDB_TRACKER): a probe never stops hfim.
        False when this GDB has no Python, so hfim handles them instead."""
        addrs = self._sp_probe_addresses()
        try:
            self.gdb.console("python import gdb")
        except GDBError as e:
            self.logger.info(f"sp envelope: GDB has no Python ({e}); hfim handles each probe stop")
            for addr in addrs:
                self.gdb.set_breakpoint(addr)
                self._sp_probes.add(addr)
            return False
        for cmd in gdb_tracker_commands(addrs):
            self.gdb.console(cmd, timeout=max(self.timeout, 120))
        return True

    def _over_budget(self, hits: int) -> GoldenRunError:
        return GoldenRunError(
            f"sp envelope: the probe pass ran past its {self.sp_probe_budget:.0f} s "
            f"budget{f' after {hits} probe stops' if hits else ''}. "
            "This benchmark makes too many calls "
            "to measure the stack this way. Use injection_mode: breakpoint (reads "
            "sp at each injection), a smaller input, or a larger budget: "
            "`hfim golden <benchmark> --config <campaign> --sp-probe-budget <s>`, "
            "then `hfim run` reuses that Golden.")

    def _is_pure_sp_probe_stop(self, result: str) -> bool:
        """Record sp at a probe stop; True if the stop was only a probe."""
        if not self._sp_probes or result not in ("breakpoint-hit", "breakpoint-modified", "stopped"):
            return False
        if not self.gdb.is_connected():
            return False
        pc = self.gdb.get_pc()
        if pc not in self._sp_probes:
            return False
        sp = self.gdb.read_register("sp")
        self._sp_probe_hits += 1
        if self._sp_probe_min is None or sp < self._sp_probe_min:
            if sp != 0:  # sp is still unset before the startup code runs
                self._sp_probe_min = sp
        if self._sp_probe_deadline is not None and time.time() > self._sp_probe_deadline:
            raise self._over_budget(self._sp_probe_hits)
        return True

    def _stack_envelope(self) -> Tuple[Optional[int], Optional[int], Optional[str]]:
        """(stack_sp_min, stack_sp_initial, stack_sp_method) from the sp
        probe pass; three None when it did not run.

        The live stack lives in [sp_min, __stack_top]. The trace only has a
        stop at each breakpoint (a handful of entries), so its sp values miss
        almost every frame. Only the sp-probe capture observes every
        sp-lowering instruction and is exact; without it the envelope is left
        null rather than reporting a misleading minimum.
        """
        if not (self.sp_envelope and self.elf_parser is not None):
            # Only a .stack-live campaign in icount/timer mode reads it.
            self.logger.debug("Stack SP envelope not measured (no sp probes)")
            return None, None, None
        stack_low, stack_size = self.elf_parser.get_stack_region()
        stack_top = stack_low + stack_size
        samples = [
            e["registers"]["sp"]
            for e in self.trace
            if isinstance(e.get("registers"), dict) and "sp" in e["registers"]
        ]
        if self._sp_probe_min is not None:
            samples.append(self._sp_probe_min)
        live = [sp for sp in samples if stack_low < sp <= stack_top]
        if not live:
            raise GoldenRunError("sp envelope: no sp observed inside the stack region")
        stack_sp_min = min(live)
        if stack_sp_min % 4:
            # The RISC-V ABIs keep sp at least 4-byte aligned; an odd
            # value means a probe saw a register that was not yet sp.
            raise GoldenRunError(
                f"sp envelope: unaligned sp_min 0x{stack_sp_min:x}; "
                "an sp probe observed a partial value"
            )
        self.logger.info(
            f"Stack SP envelope: sp_min=0x{stack_sp_min:x} "
            f"sp_initial(__stack_top)=0x{stack_top:x} "
            f"({stack_top - stack_sp_min} live bytes, "
            f"{self._sp_probe_count} probes, {self._sp_probe_hits} probe stops)"
        )
        return stack_sp_min, stack_top, "sp-write-probes"

    def measure_envelope_only(self) -> Dict[str, Any]:
        """The sp probe pass alone, for the Envelope of a published Golden:
        the deepest sp of the program from reset to fim_exit and
        __stack_top. Nothing of the Golden is measured or written."""
        config = self._load_config_if_available()
        self.config = config or {}
        spec = golden_spec(config)
        self.sp_envelope = True
        self.trace = []
        self._setup_directories()
        self._measure_sp_envelope(spec)
        sp_min, sp_initial, method = self._stack_envelope()
        return {"benchmark": self.benchmark, "stack_sp_min": sp_min,
                "stack_sp_initial": sp_initial, "stack_sp_method": method,
                "sp_probes": self._sp_probe_count, "sp_probe_stops": self._sp_probe_hits}

    def _measure_sp_envelope(self, spec) -> None:
        """Run the program once with the sp probes, before the timed Golden.

        A run with probes is far slower than the program. It is its own run,
        from reset to the end, that records only the sp minimum; the Golden
        after it runs without probes, so its wall time (and timeout: auto,
        which scales from it) is the program's alone. GDB handles the probes
        itself when it has Python; otherwise hfim handles each stop. Either
        way the pass stops at sp_probe_budget seconds.
        """
        self.logger.info("sp envelope: probe pass (a run of its own, not timed)")
        started = time.time()
        self._sp_probe_deadline = started + self.sp_probe_budget
        in_gdb = False
        try:
            self._initialize_controllers()
            in_gdb = self._install_gdb_sp_probes()
            patterns = spec.golden_completion_patterns(self.fim_exit_addr is not None)
            while True:
                remaining = self._sp_probe_deadline - time.time()
                if remaining <= 0:
                    raise self._over_budget(self._sp_probe_hits)
                try:
                    result = self.gdb.continue_execution(
                        timeout=remaining if in_gdb else min(self.timeout, remaining),
                        uart_patterns=patterns)
                except GDBError as e:
                    # A wait cut short by the budget raises rather than
                    # returning "timeout".
                    if time.time() >= self._sp_probe_deadline - 1:
                        raise self._over_budget(self._sp_probe_hits) from e
                    raise
                if self._is_pure_sp_probe_stop(result):
                    continue
                if result in ("exited", "qemu-exited", "uart-pattern-detected"):
                    break
                if result == "breakpoint-hit":
                    if self.fim_exit_addr is not None and self.gdb.get_pc() == self.fim_exit_addr:
                        break
                    continue  # another stop (a checkpoint location): no business here
                if result == "timeout":
                    if time.time() >= self._sp_probe_deadline:
                        raise self._over_budget(self._sp_probe_hits)
                    raise GoldenRunError(
                        f"sp envelope: the probe pass found no stop within {self.timeout}s")
                raise GoldenRunError(f"sp envelope: the probe pass ended with {result!r}")
            if in_gdb:
                # The report needs a live GDB; a program that exits QEMU
                # leaves GDB up, just without its target.
                self._sp_probe_hits, self._sp_probe_min = parse_gdb_report(
                    self.gdb.console(GDB_REPORT))
        finally:
            self._cleanup()
            self.gdb = None
            self.qemu = None
            self._stop_breakpoints = []
            self._sp_probe_deadline = None
        took = time.time() - started
        if self._sp_probe_min is None:
            self.logger.info(f"sp envelope: {self._sp_probe_hits} probe stops in {took:.1f}s, "
                             "no sp observed")
        else:
            self.logger.info(f"sp envelope: {self._sp_probe_hits} probe stops in {took:.1f}s "
                             f"({'in GDB' if in_gdb else 'through hfim'}), "
                             f"sp_min=0x{self._sp_probe_min:x}")

    def _execute_until_checkpoint_or_completion(self, uart_patterns: Optional[List[str]] = None) -> str:
        """
        Execute until next checkpoint or program completion.

        This method handles four completion scenarios:
        1. GDB reports normal exit (rare for bare-metal)
        2. QEMU process exits via sifive_test (fim_exit() called)
        3. Breakpoint hit (checkpoint reached)
        4. UART pattern detected (completion string found in output)

        Args:
            uart_patterns: Optional list of UART output strings to watch for.

        Returns:
            Stop reason: "breakpoint-hit", "exited", "qemu-exited", "timeout",
                        "uart-pattern-detected", or "error".
        """
        try:
            # Start timing if this is the first continue after main checkpoint
            timing_this_continue = (
                self._checkpoint_created
                and self._checkpoint_continue_time is None
            )
            if timing_this_continue:
                self._checkpoint_continue_time = time.time()

            # Use continue_execution to run until breakpoint or exit
            # This is much faster than stepping one instruction at a time
            # start feeder just before resuming execution (C code is ready for serial)
            if self._feeder_cmd and self._serial_feeder is None:
                import shlex, subprocess
                self.logger.info(f"Starting serial feeder: {self._feeder_cmd}")
                import os as _os
                _fenv = dict(_os.environ)
                _stdin = subprocess.DEVNULL
                if getattr(self, '_ckpt', None):
                    # creation-side coordination: the feeder holds all data
                    # until GO, so nothing can land in the RX FIFO between
                    # the anchor stop and the savevm (quiescence by
                    # coordination, and checked anyway).
                    _fenv['FIM_CHECKPOINT_CREATE'] = '1'
                    _stdin = subprocess.PIPE
                self._serial_feeder = subprocess.Popen(
                    shlex.split(self._feeder_cmd),
                    stdin=_stdin,
                    env=_fenv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )

            result = self.gdb.continue_execution(timeout=self.timeout, uart_patterns=uart_patterns)

            # Record first stop time for execution timing calibration
            if timing_this_continue and self._first_stop_after_checkpoint_time is None:
                self._first_stop_after_checkpoint_time = time.time()

            # Check if QEMU exited (benchmark called fim_exit())
            if result in ("qemu-exited", "target-disconnected"):
                exited, exit_code = self.qemu.get_exit_status()
                if exited:
                    self.logger.info(f"QEMU exited with code {exit_code} (fim_exit() called)")
                    # Store exit code in trace for later analysis
                    if self.trace:
                        self.trace[-1]["exit_code"] = exit_code
                    return "qemu-exited"
                else:
                    self.logger.warning("Target disconnected but QEMU still running")
                    return "error"

            # Capture trace entry at stop point (only if still connected)
            if self.gdb.is_connected():
                self._capture_trace_entry()

            # Map GDB stop reasons to our return values
            if result == "uart-pattern-detected":
                self.logger.info("UART completion pattern detected")
                return "uart-pattern-detected"
            elif result in ("exited-normally", "exited"):
                self.logger.info("Program exited normally")
                return "exited"
            elif result in ("breakpoint-hit", "breakpoint-modified", "stopped"):
                pc = self.gdb.get_pc()
                self.logger.info(f"Breakpoint hit at PC=0x{pc:x}")
                return "breakpoint-hit"
            elif result == "signal-received":
                self.logger.warning(f"Signal received: {result}")
                return "error"
            else:
                self.logger.info(f"Execution stopped: {result}")
                # Treat unknown stops as potential completion
                return "exited"

        except TimeoutError:
            self.logger.error(f"Execution timeout after {self.timeout}s")
            return "timeout"
        except Exception as e:
            self.logger.error(f"Execution error: {e}")
            return "error"

    def _create_checkpoint(self, name: str, force: bool = False) -> bool:
        """
        Create a checkpoint at the current execution state.

        Args:
            name: Checkpoint name.
            force: If True, overwrite existing checkpoint. If False, skip if exists.

        Returns:
            True if checkpoint was created, False if skipped.
        """
        try:
            # Check if checkpoint already exists
            if self.checkpoint_mgr.checkpoint_exists(name):
                if force:
                    self.logger.info(f"Overwriting existing checkpoint '{name}'")
                    self.checkpoint_mgr.delete_checkpoint(name)
                else:
                    self.logger.info(f"Checkpoint '{name}' already exists, skipping")
                    return False

            pc = self.gdb.get_pc()
            if getattr(self, '_ckpt', None) and name == self._ckpt['anchor_label']:
                # Verify quiescence (never assume), and take the
                # snapshot with an EMPTY stub (no breakpoint state of any
                # kind at savevm time).
                if self._qemu_view().serial_pty:
                    from fim.core.checkpoint_policy import (
                        check_quiescence, CheckpointConfigError)
                    try:
                        check_quiescence(self.gdb, 'virt', self.logger)
                    except CheckpointConfigError as e:
                        raise RuntimeError(str(e))
                self.gdb.delete_all_breakpoints()
            self.checkpoint_mgr.create_checkpoint(
                name=name,
                pc=pc,
                instruction_count=self.instruction_count,
            )
            self.logger.info(f"Created checkpoint '{name}' at PC=0x{pc:x}")
            if getattr(self, '_ckpt', None) and name == self._ckpt['anchor_label']:
                self._rearm_stop_breakpoints()
                # The Checkpoint Record that ties this snapshot to its Golden
                # is written when the Golden is published (main()).
                # release the held feeder: snapshot is taken, data may flow
                if self._serial_feeder is not None and self._serial_feeder.stdin:
                    try:
                        self._serial_feeder.stdin.write(b"GO\n")
                        self._serial_feeder.stdin.flush()
                        self.logger.info("Feeder released (GO)")
                    except Exception as e:
                        self.logger.warning("feeder GO failed: %s", e)
            # Mark that checkpoint was created so timing starts on next continue
            if name == "main":
                self._checkpoint_created = True
            return True
        except Exception as e:
            self.logger.error(f"Failed to create checkpoint '{name}': {e}")
            return False

    def _rearm_stop_breakpoints(self) -> None:
        """The snapshot is taken with no breakpoint in the stub, so the
        stops the golden still needs (fim_exit, the state capture) are set
        again after it. Without them a board with no exit device (PolarFire)
        runs past fim_exit forever and the golden times out."""
        for location in dict.fromkeys(self._stop_breakpoints):
            try:
                self.gdb.set_breakpoint(location)
                self.logger.info(f"Re-armed breakpoint after the snapshot: {location}")
            except Exception as e:
                self.logger.warning(f"Failed to re-arm breakpoint {location}: {e}")

    def _get_checkpoint_name_for_pc(self, pc: int) -> Optional[str]:
        """
        Get the checkpoint location name for a given PC address.

        Args:
            pc: Program counter value.

        Returns:
            Location name if this PC matches a checkpoint location, None otherwise.
        """
        # Direct match
        if pc in self._checkpoint_address_map:
            return self._checkpoint_address_map[pc]

        # Check for nearby addresses (within a few bytes, in case of alignment)
        for addr, name in self._checkpoint_address_map.items():
            if abs(pc - addr) <= 4:  # Allow small offset for instruction alignment
                return name

        return None

    def _read_cpu_harts(self):
        """The program's CPU-to-hart map, from its fim_cpu_hart array.

        A benchmark on an SMP operating system can publish, in a 32-bit
        array named fim_cpu_hart, the hart each of its CPUs runs on (Zephyr:
        _kernel.cpus[i].arch.hartid). Per-CPU memory is laid out by that
        CPU numbering, which need not be the hart numbering; a
        memory_per_core campaign maps one to the other with this list.
        None when the program does not publish it or it cannot be read.
        """
        try:
            if not (self.elf_parser and self.elf_parser.has_symbol("fim_cpu_hart")):
                return None
            addr, size, _ = self.elf_parser.get_object_symbol("fim_cpu_hart")
            if not size or size % 4:
                return None
            raw = self.gdb.read_memory(addr, size)
            harts = [int.from_bytes(raw[i:i + 4], "little") for i in range(0, size, 4)]
            self.logger.info(f"CPU-to-hart map from fim_cpu_hart: {harts}")
            return harts
        except Exception as e:
            self.logger.warning(f"Could not read fim_cpu_hart: {e}")
            return None

    def _save_trace(self) -> None:
        """Save execution trace to JSON file."""
        self.logger.info(f"Saving trace with {len(self.trace)} entries to {self.trace_path}")

        # Read instruction counts from icount plugin output if available
        total_instructions = self.instruction_count
        fim_init_icount = self.fim_init_icount
        # Per-PC window histogram: {pc_hex: hit_count} over [fim_init,
        # fim_exit). Empty when the plugin lacked window bounds; the campaign
        # degrades hit-instance K to 0 (first-hit) in that case.
        window_hits: dict = {}
        # The vCPUs the plugin counted over; None when it did not say.
        num_vcpus = None

        if self.icount_json_path.exists():
            try:
                with open(self.icount_json_path, 'r') as f:
                    icount_data = json.load(f)
                total_instructions = icount_data.get("total_instructions", 0)
                fim_init_icount = icount_data.get("fim_init_icount", 0)
                window_hits = icount_data.get("window_hits", {}) or {}
                num_vcpus = icount_data.get("num_vcpus")
                # Keep what the plugin measured: the run summary reports
                # self.instruction_count, which otherwise stays at its
                # initial 0 and makes a successful golden run look like it
                # executed nothing.
                self.instruction_count = total_instructions
                self.fim_init_icount = fim_init_icount
                self.logger.info(
                    f"Read icount plugin data: total_instructions={total_instructions}, "
                    f"fim_init_icount={fim_init_icount}, "
                    f"window_pcs={len(window_hits)}"
                )
            except Exception as e:
                self.logger.warning(f"Failed to read icount.json: {e} - using fallback counts")
        else:
            self.logger.warning(
                "icount.json not found - instruction counts will be 0 in trace.json. "
                "This is expected if the icount plugin was not available."
            )

        # The program's exit code: fim_exit's argument when the run ended at
        # its breakpoint (a board with no exit device, where QEMU is stopped
        # by the runner and reports none), else QEMU's own.
        exit_code = self._fim_exit_code
        if exit_code is None and self.qemu:
            exited, exit_code = self.qemu.get_exit_status()
        self._golden_exit_code = exit_code

        # Calculate golden execution time (wall-clock, from checkpoint continue to first stop)
        # This measures ACTUAL execution time without state capture overhead
        # (register/memory reads at breakpoints inflate the total time significantly)
        golden_execution_time = None
        if self._checkpoint_continue_time and self._first_stop_after_checkpoint_time:
            golden_execution_time = (
                self._first_stop_after_checkpoint_time - self._checkpoint_continue_time
            )
        elif self._exec_loop_wall_time is not None:
            # Fallback for benchmarks that don't use checkpointing (the
            # branch above never fires for them). Without it
            # golden_execution_time stays None and base_campaign.py's
            # breakpoint-arrival timeout falls to a flat 30s floor with no
            # scaling for the workload's actual size. Less precise than the
            # checkpoint-delta measurement (includes state-capture overhead
            # this run may have paid), but a flat 30s floor is ~3x too small
            # for a realistic multicore workload (99.3s to arrive at a
            # 100k-hit breakpoint), so an overestimate here is far safer
            # than None.
            golden_execution_time = self._exec_loop_wall_time
            self.logger.info(f"Golden execution time: {golden_execution_time:.3f}s")

        # Stack SP envelope for SOFIA-style .stack-live injection on non-feeder
        # (icount/timer) benchmarks: the live stack lives in [sp_min, __stack_top].
        # The trace only has a stop at each breakpoint (a handful of entries),
        # so its sp values miss almost every frame. Only the sp-probe capture
        # (--sp-envelope) observes every sp-lowering instruction and is exact;
        # without it the envelope is left null rather than reporting a
        # misleading minimum.
        stack_sp_min, stack_sp_initial, stack_sp_method = self._stack_envelope()

        # QEMU has no probe-fired distinction; emit
        # fim_exit_icount = total_instructions (when known) so the
        # field's presence is honest. What the golden was measured from is
        # its Input Record, written beside this file when it is published.
        trace_data = {
            "benchmark": self.benchmark,
            "total_instructions": total_instructions,
            "fim_init_icount": fim_init_icount,
            "fim_exit_icount": total_instructions if total_instructions > 0 else None,
            "stack_sp_min": stack_sp_min,
            "stack_sp_initial": stack_sp_initial,
            "stack_sp_method": stack_sp_method,
            "window_hits": window_hits,
            # Above 1 the counts sum every vCPU and icount mode is refused.
            "num_vcpus": num_vcpus,
            # fim_cpu_hart[i]: the hart the program's CPU i ran on, when the
            # benchmark publishes it (see BaseCampaign memory_per_core).
            "cpu_harts": getattr(self, '_cpu_harts', None),
            "golden_execution_time": golden_execution_time,
            "sample_interval": TRACE_SAMPLE_INTERVAL,
            "trace_entries": len(self.trace),
            "exit_code": exit_code,
            "trace": self.trace,
        }

        with open(self.trace_path, 'w') as f:
            json.dump(trace_data, f, indent=2)

        self.logger.info(
            f"Trace saved successfully (total_instructions={total_instructions}, "
            f"fim_init_icount={fim_init_icount}, exit_code={exit_code})"
        )

    def _save_output(self) -> None:
        """Save UART output to file."""
        if not self.qemu:
            self.logger.warning("QEMU not initialized, cannot capture output")
            return

        output = self.qemu.get_uart_output()
        self.logger.info(f"Saving UART output ({len(output)} bytes) to {self.output_path}")

        with open(self.output_path, 'w') as f:
            f.write(output)

        self.logger.info("UART output saved successfully")

    def _capture_and_save_observable_state(
        self,
        observable_outputs_config: Optional[Dict[str, Any]]
    ) -> bool:
        """
        Capture and save observable state if configured.

        Args:
            observable_outputs_config: Observable outputs configuration from campaign config

        Returns:
            True if state was captured and saved, False if not configured or failed
        """
        if not observable_outputs_config:
            self.logger.debug("No observable_outputs configured, skipping state capture")
            return False

        if not self.gdb or not self.elf_parser:
            self.logger.warning("GDB or ELF parser not available, cannot capture observable state")
            return False

        try:
            # Variable and memory region specs (fim.core.golden_view).
            variables = compared_variables(observable_outputs_config)
            memory_regions = golden_memory_regions(observable_outputs_config)

            if not variables and not memory_regions:
                self.logger.warning("observable_outputs configured but no variables/memory_regions specified")
                return False

            self.logger.info(f"Capturing observable state: {len(variables)} variables, "
                           f"{len(memory_regions)} memory regions")

            # Capture state using ObservableState.capture()
            state = ObservableState.capture(
                gdb_controller=self.gdb,
                elf_parser=self.elf_parser,
                variable_specs=variables,
                memory_region_specs=memory_regions
            )

            # Save to JSON
            self.logger.info(f"Saving observable state to {self.observable_state_path}")
            state_dict = state.to_dict()

            with open(self.observable_state_path, 'w') as f:
                json.dump(state_dict, f, indent=2)

            self.logger.info(f"Observable state saved: {len(state.variables)} variables, "
                           f"{len(state.memory_regions)} memory regions")

            # Log captured variable names for verification
            if state.variables:
                var_names = ', '.join(state.variables.keys())
                self.logger.info(f"Captured variables: {var_names}")

            return True

        except StateCaptureError as e:
            self.logger.error(f"Failed to capture observable state: {e}")
            return False
        except Exception as e:
            self.logger.error(f"Unexpected error capturing observable state: {e}", exc_info=True)
            return False

    def _capture_and_save_register_dump(
        self,
        capture_point: str,
        output_path: Path
    ) -> bool:
        """
        Capture and save register dump.

        Args:
            capture_point: Description of capture point (e.g., "checkpoint", "program_end")
            output_path: Path to save register dump JSON file

        Returns:
            True if registers were captured and saved, False otherwise
        """
        if not self.gdb:
            self.logger.warning("GDB not available, cannot capture register dump")
            return False

        try:
            self.logger.info(f"Capturing register dump at {capture_point}")

            # Dump all registers using GDB controller
            register_dump = self.gdb.dump_all_registers(capture_point=capture_point)

            # Save to JSON
            self.logger.info(f"Saving register dump to {output_path}")
            with open(output_path, 'w') as f:
                json.dump(register_dump, f, indent=2)

            self.logger.info(f"Register dump saved: PC={register_dump.get('pc', 'unknown')}")
            return True

        except GDBError as e:
            self.logger.error(f"Failed to capture register dump: {e}")
            return False
        except Exception as e:
            self.logger.error(f"Unexpected error capturing register dump: {e}", exc_info=True)
            return False

    def _cleanup(self) -> None:
        """Clean up resources."""
        self.logger.info("Cleaning up resources")

        # Stop serial feeder before QEMU
        if self._serial_feeder is not None:
            try:
                self._serial_feeder.terminate()
                self._serial_feeder.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._serial_feeder.kill()
                self._serial_feeder.wait()
            except Exception as e:
                self.logger.debug(f"Serial feeder cleanup: {e}")
            finally:
                self._serial_feeder = None

        if self.gdb:
            try:
                self.gdb.disconnect()
                self.logger.debug("GDB disconnected")
            except Exception as e:
                self.logger.warning(f"Failed to disconnect GDB: {e}")

        if self.qemu:
            try:
                self.qemu.stop()
                self.logger.debug("QEMU stopped")
            except Exception as e:
                self.logger.warning(f"Failed to stop QEMU: {e}")

    def run(self) -> Dict[str, Any]:
        """
        Execute golden run.

        Returns:
            Dict with golden run summary:
                - success: bool
                - instruction_count: int
                - checkpoints_created: List[str]
                - output_files: Dict[str, str]

        Raises:
            GoldenRunError: If golden run fails.
        """
        self.logger.info(f"Starting golden run for benchmark: {self.benchmark}")
        self.logger.info(f"ELF path: {self.elf_path}")

        try:
            # Load config if provided
            config = self._load_config_if_available()
            self.config = config or {}
            spec = golden_spec(config)
            if config and not self.checkpoint_locations:
                self.checkpoint_locations = list(spec.checkpoint_locations)

            # A campaign that draws from the sp envelope gets it without a
            # flag: its Golden Input Record already says the probes ran.
            if (self.auto_envelope and not self.sp_envelope and config
                    and needs_stack_envelope(config)):
                self.logger.info("sp envelope: this campaign needs it (.stack-live, "
                                 "icount/timer), turning the sp probes on")
                self.sp_envelope = True
            if self.sp_envelope:
                self._setup_directories()
                self._measure_sp_envelope(spec)

            # Setup
            self._setup_directories()
            self._initialize_controllers()
            self._set_checkpoints()

            # Capture initial state
            self._capture_trace_entry()

            # Capture initial register state if save_register_dump is enabled
            save_register_dump = spec.save_register_dump

            if save_register_dump:
                self._capture_and_save_register_dump(
                    capture_point="initial",
                    output_path=self.initial_registers_path
                )

            # UART completion patterns. Explicit ones always end the run: a
            # guest OS demo never calls fim_exit, and without them the golden
            # waits out the timeout and fails. The VERIFICATION defaults only
            # make sense for a benchmark that publishes observables (same
            # rule as BaseCampaign._get_completion_patterns), and only when
            # there is no fim_exit to stop at: a program that calls it ends
            # there, and listing patterns it never prints only misleads.
            has_observable_outputs = spec.observables_stated
            completion_patterns = spec.golden_completion_patterns(
                getattr(self, 'fim_exit_addr', None) is not None)
            if completion_patterns:
                self.logger.info(f"UART completion patterns: {completion_patterns}")

            # Set breakpoint at state_capture_function for observable state capture
            # This is more reliable than UART polling because the breakpoint fires
            # BEFORE WFI/exit, while the CPU is still alive and state is readable.
            # Supports both symbol names ("software_reset") and addresses ("*0x800002e2").
            state_capture_function = None
            state_capture_address = None
            if has_observable_outputs and config:
                state_capture_function = spec.state_capture_function

                # Auto-resolve: if no state_capture_function specified, use fim_exit symbol
                if not state_capture_function and self.elf_parser:
                    try:
                        if self.elf_parser.has_symbol('fim_exit'):
                            fim_exit_addr = self.elf_parser.get_symbol_address('fim_exit')
                            state_capture_function = 'fim_exit'
                            state_capture_address = fim_exit_addr
                            self.logger.info(
                                f"Auto-resolved state_capture_function to fim_exit "
                                f"(0x{fim_exit_addr:x})"
                            )
                    except Exception as e:
                        self.logger.warning(f"Failed to auto-resolve fim_exit: {e}")

                if state_capture_function:
                    try:
                        self.gdb.set_breakpoint(state_capture_function)
                        self._stop_breakpoints.append(state_capture_function)
                        # Extract address for PC matching (if not already set by auto-resolve)
                        if state_capture_address is None:
                            if state_capture_function.startswith("*0x"):
                                # Address-based: parse directly
                                state_capture_address = int(state_capture_function[1:], 16)
                            elif self.elf_parser:
                                func_addrs = self.elf_parser.get_function_addresses()
                                if state_capture_function in func_addrs:
                                    state_capture_address = self.elf_parser.get_symbol_address(
                                        state_capture_function
                                    )
                        self.logger.info(
                            f"Set state capture breakpoint at: {state_capture_function}"
                            + (f" (0x{state_capture_address:x})" if state_capture_address else "")
                        )
                    except Exception as e:
                        self.logger.warning(f"Failed to set state capture breakpoint: {e}")
                        state_capture_function = None

            # Execute with checkpoints
            checkpoints_created = []
            # Track which checkpoint locations have been created to avoid duplicates
            checkpoints_hit = set()
            # Track whether target is still alive (can read registers/memory)
            target_alive = True
            # Track whether observable state was captured at fim_exit
            observable_state_captured = False

            # Unconditional wall-clock bracket around the whole
            # execution loop, independent of whether a checkpoint fires.
            # The checkpoint-continue-to-first-stop delta
            # (_checkpoint_continue_time/_first_stop_after_checkpoint_time)
            # is more precise when available (it excludes state-capture
            # overhead, per its own comment) but is None for any benchmark
            # not using checkpointing, which would collapse
            # base_campaign.py's breakpoint-arrival timeout to a flat 30s
            # floor with no scaling for the workload's actual size. This
            # is the fallback that fires for every golden run.
            _exec_loop_start_time = time.time()

            while True:
                # Execute until next stop point
                # Pass uart_patterns only if we haven't captured observable state yet
                active_patterns = completion_patterns if (completion_patterns and not observable_state_captured) else None
                stop_reason = self._execute_until_checkpoint_or_completion(uart_patterns=active_patterns)

                if stop_reason == "uart-pattern-detected" and not has_observable_outputs:
                    # A program that never exits (a guest OS demo) is done
                    # when it prints its completion line; there is no state
                    # to capture and no exit to wait for. The campaign stops
                    # its runs at the same point (BaseCampaign._ended_by_output).
                    self.logger.info("UART completion pattern detected - run complete")
                    break

                if stop_reason == "uart-pattern-detected":
                    self.logger.info("UART pattern detected, capturing observable state")

                    # Capture observable state while CPU is paused
                    observable_state_captured = self._capture_and_save_observable_state(
                        spec.observable_outputs
                    )

                    # Capture final register dump if enabled
                    if save_register_dump:
                        self._capture_and_save_register_dump(
                            capture_point="program_end",
                            output_path=self.final_registers_path
                        )

                    # Resume execution to let program exit
                    continue

                elif stop_reason == "breakpoint-hit":
                    # Reaching fim_exit ends the golden, with its argument as
                    # the exit code, on every board: a machine with no exit
                    # device (PolarFire) never gets further. Matched by
                    # thread, since the stop may come from any hart, as each
                    # injection does (BaseCampaign._exit_code_at_fim_exit).
                    if self.fim_exit_addr is not None:
                        code = self.gdb.exit_code_at(self.fim_exit_addr)
                        if isinstance(code, int):
                            self.logger.info(f"fim_exit({code}) reached - run complete")
                            self._cpu_harts = self._read_cpu_harts()
                            if has_observable_outputs and not observable_state_captured:
                                observable_state_captured = self._capture_and_save_observable_state(
                                    spec.observable_outputs
                                )
                            self._fim_exit_code = code
                            break

                    # Get current PC to identify which breakpoint we hit
                    pc = self.gdb.get_pc()
                    # One stop has one owner. An exact address match wins
                    # over the few-byte tolerance: fim_init and fim_exit can
                    # be 2 bytes apart (a compressed `ret` each), and the
                    # tolerance alone gave the checkpoint stop at fim_init to
                    # the state capture at fim_exit, so no snapshot was taken.
                    candidates = []
                    if state_capture_function and not observable_state_captured:
                        candidates.append(("state_capture", state_capture_address))
                    candidates.append(("fim_exit", self.fim_exit_addr))
                    candidates += [("checkpoint", a) for a in self._checkpoint_address_map]
                    stop_owner = match_breakpoint(pc, candidates)

                    # Check if this is the state capture breakpoint
                    if stop_owner == "state_capture":
                        self.logger.info(
                            f"State capture breakpoint hit at {state_capture_function} "
                            f"(PC=0x{pc:x}), capturing observable state"
                        )

                        # Capture observable state while CPU is paused at breakpoint
                        observable_state_captured = self._capture_and_save_observable_state(
                            spec.observable_outputs
                        )

                        # Capture final register dump if enabled
                        if save_register_dump:
                            self._capture_and_save_register_dump(
                                capture_point="program_end",
                                output_path=self.final_registers_path
                            )

                        # Continue to let program exit (WFI loop)
                        continue

                    # Check if this is the fim_exit completion breakpoint
                    if stop_owner == "fim_exit":
                        self.logger.info(
                            f"Completion breakpoint hit at fim_exit (PC=0x{pc:x})"
                        )
                        # Capture final register dump if enabled
                        if save_register_dump:
                            self._capture_and_save_register_dump(
                                capture_point="program_end",
                                output_path=self.final_registers_path
                            )
                        # Let program continue to exit naturally
                        continue

                    checkpoint_name = self._get_checkpoint_name_for_pc(pc)

                    if checkpoint_name:
                        # Use the function/location name for the checkpoint
                        if checkpoint_name not in checkpoints_hit:
                            if self._create_checkpoint(
                                checkpoint_name, force=self.force_checkpoints
                            ):
                                checkpoints_created.append(checkpoint_name)
                            checkpoints_hit.add(checkpoint_name)
                        else:
                            self.logger.debug(
                                f"Checkpoint '{checkpoint_name}' already hit, skipping"
                            )
                    else:
                        # Fallback to generic name if PC not in our map
                        fallback_name = f"checkpoint_0x{pc:x}"
                        self.logger.warning(
                            f"Unknown breakpoint at PC=0x{pc:x}, using name '{fallback_name}'"
                        )
                        if self._create_checkpoint(
                            fallback_name, force=self.force_checkpoints
                        ):
                            checkpoints_created.append(fallback_name)

                    # Continue execution after breakpoint
                    continue

                elif stop_reason in ("exited", "qemu-exited"):
                    # Program completed successfully - target no longer readable
                    target_alive = False
                    # Note: For qemu-exited, trace entry was already captured
                    if stop_reason == "exited" and self.gdb.is_connected():
                        self._capture_trace_entry()  # Final state
                    break

                elif stop_reason == "timeout":
                    raise GoldenRunError(f"Execution timeout after {self.timeout}s")

                elif stop_reason == "error":
                    raise GoldenRunError("Execution error during golden run")

            # Unconditional fallback wall-clock end time, paired
            # with _exec_loop_start_time above.
            self._exec_loop_wall_time = time.time() - _exec_loop_start_time

            # The icount plugin writes its counts (and the window histogram
            # the campaign draws K from) when QEMU exits. A run that ended
            # at fim_exit has to be stopped first, or the trace is saved
            # without them.
            if self._fim_exit_code is not None:
                self.qemu.stop()
                target_alive = False

            # Save results
            self._save_trace()
            if self._fim_exit_code is not None:
                self._golden_exit_code = self._fim_exit_code
            self._save_output()

            # Capture observable state fallback (if fim_exit breakpoint approach was not used)
            if has_observable_outputs and not observable_state_captured and target_alive:
                observable_state_captured = self._capture_and_save_observable_state(
                    spec.observable_outputs
                )
            elif has_observable_outputs and not observable_state_captured and not target_alive:
                self.logger.warning(
                    "Observable state NOT captured: program exited before UART completion "
                    "pattern was detected. Check completion_patterns in config."
                )

            # A golden is the reference every injection is judged against, so
            # it has to be a clean run. Without the observable state the
            # campaign has nothing to compare; a golden that itself exits
            # through the detection (1) or crash (>1) path is not a
            # fault-free baseline.
            if has_observable_outputs and not observable_state_captured:
                self._discard_golden_artifacts()
                raise GoldenRunError(
                    "observable_outputs is configured but the observable "
                    "state was not captured; see the errors above")
            golden_exit = getattr(self, '_golden_exit_code', None)
            if golden_exit not in (None, 0):
                # trace.json and observable_state.json are already on disk
                # by now; left there, the next `hfim run` finds a fresh
                # trace and uses the rejected golden as its reference.
                self._discard_golden_artifacts()
                raise GoldenRunError(
                    f"the golden run exited with code {golden_exit} "
                    f"(0 expected: 1 means the benchmark's own detection "
                    f"fired, >1 a crash)")

            # Capture final register state fallback
            register_dumps_captured = False
            if save_register_dump and target_alive and self.gdb and self.gdb.is_connected():
                register_dumps_captured = self._capture_and_save_register_dump(
                    capture_point="program_end",
                    output_path=self.final_registers_path
                )
            elif save_register_dump and not target_alive:
                self.logger.info("Skipping final register dump: program has already exited")

            # Summary
            output_files = {
                "trace": str(self.trace_path),
                "output": str(self.output_path),
                "checkpoints": str(self.checkpoints_dir),
            }

            if observable_state_captured:
                output_files["observable_state"] = str(self.observable_state_path)

            if register_dumps_captured:
                output_files["initial_registers"] = str(self.initial_registers_path)
                output_files["final_registers"] = str(self.final_registers_path)

            summary = {
                "success": True,
                "instruction_count": self.instruction_count,
                "checkpoints_created": checkpoints_created,
                "observable_state_captured": observable_state_captured,
                "output_files": output_files,
            }

            self.logger.info("Golden run completed successfully")
            self.logger.info(f"Total instructions: {self.instruction_count}")
            self.logger.info(f"Checkpoints created: {len(checkpoints_created)}")

            return summary

        except GoldenRunError:
            # A refusal that says why already (the CPU check, a backend the
            # package lacks): main() prints it once. Wrapped again and logged
            # with its traceback, its message came out four times.
            raise
        except Exception as e:
            self.logger.error(f"Golden run failed: {e}", exc_info=True)
            raise GoldenRunError(f"Golden run failed: {e}") from e

        finally:
            self._cleanup()


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Execute golden run for fault injection baseline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Basic golden run with default paths
  %(prog)s hello_world

  # Golden run with custom ELF path
  %(prog)s quicksort_dmr --elf /path/to/quicksort_dmr.elf

  # Golden run using campaign config for checkpoint locations
  %(prog)s quicksort_dmr --config fim/configs/quicksort_dmr.yaml

  # Golden run with custom timeout and output directory
  %(prog)s benchmark --timeout 120 --output-dir /tmp/golden
        """,
    )

    parser.add_argument(
        "benchmark",
        help="Benchmark name (e.g., hello_world, quicksort_dmr)",
    )

    parser.add_argument(
        "--elf",
        dest="elf_path",
        default=None,
        help="Path to ELF binary (default: benchmarks/<benchmark>/build/<benchmark>_<arch>.elf, from hfim-sdk)",
    )

    parser.add_argument(
        "--output-dir",
        default="golden",
        help="Base directory for golden run output (default: golden)",
    )

    parser.add_argument(
        "--qemu",
        dest="qemu_binary",
        default=DEFAULT_QEMU,
        help=f"Path to QEMU binary (default: {DEFAULT_QEMU})",
    )

    parser.add_argument(
        "--gdb",
        dest="gdb_binary",
        default=DEFAULT_GDB,
        help=f"Path to GDB binary (default: {DEFAULT_GDB})",
    )

    parser.add_argument(
        "--gdb-port",
        type=int,
        default=DEFAULT_GDB_PORT,
        help=f"GDB server port (default: {DEFAULT_GDB_PORT})",
    )

    parser.add_argument(
        "--qmp-port",
        type=int,
        default=DEFAULT_QMP_PORT,
        help=f"QMP socket port (default: {DEFAULT_QMP_PORT})",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help=f"Execution timeout in seconds (default: {DEFAULT_TIMEOUT}; on gem5 the "
             f"campaign's numeric timeout, else {GEM5_GOLDEN_CAP_S:.0f})",
    )

    parser.add_argument(
        "--checkpoint",
        dest="checkpoints",
        action="append",
        default=None,
        help="Function name for checkpoint (can be specified multiple times)",
    )

    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help="Path to campaign config YAML (for checkpoint locations)",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        default=False,
        help="Force overwrite existing checkpoints (default: skip existing)",
    )

    parser.add_argument(
        "--sp-envelope",
        action="store_true",
        default=False,
        help="Capture the exact deepest stack pointer in a probe run of its own. "
             "With --config it is published as the Golden's Envelope "
             "(envelopes/<key>/envelope.json), measured by itself for a campaign "
             "that needs it (.stack-live in icount/timer mode); QEMU only",
    )

    parser.add_argument(
        "--sp-probe-budget",
        type=float,
        default=DEFAULT_SP_PROBE_BUDGET,
        help=f"Seconds the sp probe pass may take before it stops with an error "
             f"(default: {DEFAULT_SP_PROBE_BUDGET})",
    )

    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Logging level (default: INFO)",
    )

    # gem5 backend dispatch. Without --backend gem5 the script runs
    # QEMU on a gem5-SE ELF, producing 0 instructions and never writing
    # a checkpoint.
    parser.add_argument(
        "--backend",
        choices=["qemu", "gem5", "hardware", "ovp", "rtl"],
        default=None,
        help="Simulator backend (default: the campaign's with --config, else qemu)",
    )
    parser.add_argument(
        "--gem5-binary",
        default=None,
        help="Path to gem5 binary (for gem5 backend)",
    )
    parser.add_argument(
        "--gem5-config",
        default=None,
        help="Path to fim_golden.py config script (for gem5 backend)",
    )

    parser.add_argument(
        "--resolved",
        dest="resolved_path",
        help="the run's resolved configuration (hfim run writes it); used instead "
             "of resolving --config again",
    )
    return parser.parse_args()


def _run_hardware_golden(args, elf_path: str, logger) -> int:
    """Golden on a physical board, repeated hardware.golden_repeats
    times. Writes the same files the campaign reads after any golden:
    expected_output.txt, trace.json (with the minstret window and the
    wall-clock window the time trigger draws from) and, with
    observable_outputs, observable_state.json."""
    import json
    from pathlib import Path
    from fim.core.hardware_simulator import HardwareSimulatorController

    if not args.config_path:
        logger.error("hardware golden needs --config <campaign.yaml> (board_spec, hardware)")
        return 1
    try:
        cfg = load_config(args.config_path)
    except ConfigError as e:
        logger.error(f"hardware golden: {e}")
        return 1
    golden_dir = Path(args.output_dir) / args.benchmark
    golden_dir.mkdir(parents=True, exist_ok=True)
    cfg = dict(cfg, elf_path=elf_path, output_dir=str(golden_dir), golden_dir=str(golden_dir))
    # A golden stages no fault; HardwareView defaults fault_target to
    # register, which is all the controller needs.
    controller = HardwareSimulatorController()
    try:
        controller.setup(cfg)
        result = controller.run_golden(benchmark_elf=elf_path, timeout=args.timeout)
    except Exception as e:
        logger.error(f"hardware golden failed: {e}")
        return 1
    finally:
        controller.cleanup()
    (golden_dir / "expected_output.txt").write_text(result.output or "")
    trace = dict(result.trace, benchmark=args.benchmark,
                 golden_execution_time=result.trace.get("hardware_window_seconds"),
                 checkpoint_dir="", stack_sp_min=None, stack_sp_initial=None)
    (golden_dir / "trace.json").write_text(json.dumps(trace, indent=2))
    if result.observable_state is not None:
        (golden_dir / "observable_state.json").write_text(
            json.dumps(result.observable_state, indent=2, default=str))
    logger.info(f"Hardware golden saved under {golden_dir} "
                f"({trace['golden_repeats']} runs, window "
                f"{trace['hardware_window_seconds']:.3f}s)")
    return 0


def _run_ovp_golden(args, elf_path: str, logger) -> int:
    """phase OVP-register: golden on the OVP RISC-V model through HFIM's
    driver. One run from reset: fim_init and fim_exit instruction counts
    and the declared observable bytes, written as the files every golden
    writes (expected_output.txt, trace.json, observable_state.json)."""
    import json
    from pathlib import Path
    from fim.core.ovp_simulator import OVPSimulatorController

    if not args.config_path:
        logger.error("OVP golden needs --config <campaign.yaml> (simulator, observable_outputs)")
        return 1
    try:
        cfg = load_config(args.config_path)
    except ConfigError as e:
        logger.error(f"OVP golden: {e}")
        return 1
    golden_dir = Path(args.output_dir) / args.benchmark
    golden_dir.mkdir(parents=True, exist_ok=True)
    cfg = dict(cfg, elf_path=elf_path, output_dir=str(golden_dir), golden_dir=str(golden_dir))
    controller = OVPSimulatorController()
    try:
        controller.setup(cfg)
        result = controller.run_golden(benchmark_elf=elf_path, timeout=args.timeout)
    except Exception as e:
        logger.error(f"OVP golden failed: {e}")
        return 1
    finally:
        controller.cleanup()
    (golden_dir / "expected_output.txt").write_text(result.output or "")
    # The SP envelope is the controller's: a protocol-3 OVP golden measures
    # it, an earlier one records none.
    trace = dict({"stack_sp_min": None, "stack_sp_initial": None}, **result.trace,
                 benchmark=args.benchmark, checkpoint_dir="")
    (golden_dir / "trace.json").write_text(json.dumps(trace, indent=2, default=str))
    if result.observable_state is not None:
        (golden_dir / "observable_state.json").write_text(
            json.dumps(result.observable_state, indent=2, default=str))
    logger.info(f"OVP golden saved under {golden_dir}: {result.total_instructions} "
                f"instructions from reset, fim_init at {result.fim_init_icount}")
    return 0


def _run_rtl_golden(args, elf_path: str, logger) -> int:
    """Golden on an RTL design in the hfim-sim-rtl testbench. One run from
    reset: the cycles to fim_exit, the cycle of fim_init and the declared
    observable bytes, written as the files every golden writes
    (expected_output.txt, trace.json, observable_state.json)."""
    import json
    from pathlib import Path
    from fim.core.rtl_simulator import RTLSimulatorController

    if not args.config_path:
        logger.error("RTL golden needs --config <campaign.yaml> (simulator, observable_outputs)")
        return 1
    try:
        cfg = load_config(args.config_path)
    except ConfigError as e:
        logger.error(f"RTL golden: {e}")
        return 1
    golden_dir = Path(args.output_dir) / args.benchmark
    golden_dir.mkdir(parents=True, exist_ok=True)
    cfg = dict(cfg, elf_path=elf_path, output_dir=str(golden_dir), golden_dir=str(golden_dir))
    # The Golden's wall cap: --timeout when given, else the campaign's
    # numeric timeout, else RTL_GOLDEN_CAP_S. The run's own limit is in
    # cycles (max_instructions); a rocket4 golden takes minutes, so 60 s
    # would end it as fatal.
    timeout = (args.timeout if args.timeout is not None
               else injection_clock(cfg).golden_cap(RTL_GOLDEN_CAP_S))
    logger.info(f"Golden wall cap: {timeout:.0f}s")
    controller = RTLSimulatorController()
    try:
        controller.setup(cfg)
        result = controller.run_golden(benchmark_elf=elf_path, timeout=timeout)
    except Exception as e:
        logger.error(f"RTL golden failed: {e}")
        return 1
    finally:
        controller.cleanup()
    (golden_dir / "expected_output.txt").write_text(result.output or "")
    trace = dict({"stack_sp_min": None, "stack_sp_initial": None}, **result.trace,
                 benchmark=args.benchmark, checkpoint_dir="")
    (golden_dir / "trace.json").write_text(json.dumps(trace, indent=2, default=str))
    if result.observable_state is not None:
        (golden_dir / "observable_state.json").write_text(
            json.dumps(result.observable_state, indent=2, default=str))
    logger.info(f"RTL golden saved under {golden_dir}: {result.total_instructions} "
                f"cycles from reset, fim_init at cycle {result.fim_init_icount}")
    return 0


def _run_gem5_golden(args, elf_path: str, logger) -> int:
    """gem5 golden dispatch.

    Uses GEM5Controller.run_golden to:
      1. Run fim_golden.py under gem5
      2. Capture stats / trace
      3. Write the checkpoint that injection runs will restore from
      4. Persist expected_output.txt + trace.json + observable_state.json
         the campaign loop needs.
    """
    import json
    from pathlib import Path

    benchmark = args.benchmark
    output_dir = Path(args.output_dir)
    golden_dir = output_dir / benchmark

    logger.info("=" * 80)
    logger.info("GEM5 GOLDEN RUN")
    logger.info("=" * 80)
    logger.info(f"Benchmark: {benchmark}")
    logger.info(f"ELF: {elf_path}")
    logger.info(f"Output: {golden_dir}")

    # Load gem5 config from campaign YAML if provided.
    # --gem5-binary and --gem5-config are Command Options of the golden:
    # the resolution applies them, with their Origin.
    options = {}
    if args.gem5_binary:
        options["gem5_binary"] = args.gem5_binary
    if args.gem5_config:
        options["golden_config"] = args.gem5_config
    view_config = options
    if args.config_path:
        # A campaign that does not resolve is refused here: the golden is the
        # reference the whole campaign is measured against, so it is never
        # measured from raw YAML.
        try:
            view_config = load_config(args.config_path, options)
        except ConfigError as e:
            logger.error(f"gem5 golden: {e}")
            return 1

    from fim.core.gem5_controller import GEM5Controller

    # The golden launches gem5 from the same gem5 View as the campaign's
    # sequential and parallel paths (binary, config scripts, Ruby dispatch,
    # CPU model, image), so a multi-hart Ruby golden runs the same CPU
    # model as its injections. This command's --gem5-binary and
    # --gem5-config are Command Options.
    from fim import __version__ as _core_version
    from fim.core.gem5_launch import gem5_view
    from fim.core.simulator_manifest import resolve_simulator
    _sim = resolve_simulator(view_config, _core_version)
    view = gem5_view(view_config, _sim)
    if _sim is not None:
        if _sim.form == "native":
            from fim.core.machine_binding import apply_package_env
            apply_package_env(_sim.env)
        logger.info("simulator %s@%s (%s form): golden binary=%s",
                    _sim.name, _sim.version, _sim.form, view.launch.gem5_binary)
    # The Golden's wall cap: --timeout when given, else the campaign's
    # numeric timeout, else a gem5-sized cap. A fixed 60 s cap would end
    # every gem5 Golden longer than that as fatal.
    timeout = (args.timeout if args.timeout is not None
               else injection_clock(view_config).golden_cap(GEM5_GOLDEN_CAP_S))
    logger.info(f"Golden wall cap: {timeout:.0f}s")
    controller = GEM5Controller(**view.launch.controller_kwargs(timeout_seconds=timeout))

    golden_dir.mkdir(parents=True, exist_ok=True)

    # Resolve fim_init / fim_exit so the golden state_dump
    # carries icount anchors injection campaigns reuse.
    fim_init_addr = 0
    fim_exit_addr = 0
    try:
        from fim.utils.elf_parser import ELFParser
        parser = ELFParser(elf_path)
        try:
            fim_init_addr = parser.get_symbol_address("fim_init")
        except Exception:
            pass
        try:
            fim_exit_addr = parser.get_symbol_address("fim_exit")
        except Exception:
            pass
    except Exception:
        pass

    # Resolve every selected output before asking the simulator to run.
    # An empty or partial reference could turn a wrong result into a match.
    observable_vars_str = None
    observable_outputs = view.observable_outputs
    if observable_outputs:
        from fim.analysis.observable_state import StateCaptureError
        from fim.core.gem5_observable import parse_state_dump, require_complete, required_layout
        try:
            observable_vars_str = required_layout(elf_path, observable_outputs)
        except (StateCaptureError, ValueError) as exc:
            logger.error(f"Cannot resolve gem5 golden outputs ({exc})")
            return 1
        logger.info(f"Golden observable vars resolved: {observable_vars_str}")

    result = controller.run_golden(
        benchmark_elf=elf_path,
        max_instructions=0,
        output_dir=str(golden_dir),
        checkpoint_at_end=True,
        timeout=timeout,
        fim_init_addr=fim_init_addr,
        fim_exit_addr=fim_exit_addr,
        observable_vars=observable_vars_str,
    )

    # expected_output.txt - UART stdout for QEMU-style consumers.
    output_path = golden_dir / "expected_output.txt"
    output_path.write_text(getattr(result, "output", "") or "")
    # The guest's streams as written, which the comparison reads (the text
    # above is for display and the guest's markers).
    from fim.analysis.comparator import write_golden_streams
    write_golden_streams(golden_dir, getattr(result, "output_streams", None))
    logger.info(f"Expected output saved: {output_path}")

    # trace.json - icount + checkpoint pointer for the campaign loop.
    # fim_exit_icount is its own field, populated when the
    # exit probe fired. None when the probe didn't fire (workload
    # crashed pre-exit, or simulator doesn't surface the signal).
    trace_data = {
        "benchmark": benchmark,
        "total_instructions": getattr(result, "total_instructions", 0),
        "fim_init_icount": getattr(result, "fim_init_icount", 0),
        "fim_exit_icount": getattr(result, "fim_exit_icount", None),
        "golden_execution_time": getattr(result, "execution_time", None),
        # .stack-live SP envelope is QEMU-only (gem5 path has no GDB sp read);
        # emit None for schema consistency.
        "stack_sp_min": None,
        "stack_sp_initial": None,
        "checkpoint_dir": getattr(result, "checkpoint_dir", ""),
        "exit_code": getattr(result, "exit_code", 0),
    }
    (golden_dir / "trace.json").write_text(json.dumps(trace_data, indent=2))
    logger.info(f"Trace saved: {golden_dir / 'trace.json'}")

    if observable_outputs:
        state_dump_path = golden_dir / "m5out" / "state_dump.json"
        if not state_dump_path.is_file():
            state_dump_path = golden_dir / "state_dump.json"
        observed = parse_state_dump(
            str(state_dump_path), observable_outputs, layout=observable_vars_str,
        )
        try:
            require_complete(observed, observable_outputs)
        except StateCaptureError as exc:
            logger.error(f"Unusable gem5 golden in {state_dump_path} ({exc})")
            return 1
        obs_path = golden_dir / "observable_state.json"
        observed.to_json(obs_path)
        logger.info(f"Observable state saved: {obs_path}")

    logger.info("=" * 80)
    logger.info("GEM5 GOLDEN RUN SUMMARY")
    logger.info("=" * 80)
    logger.info(f"Instructions executed: {trace_data['total_instructions']}")
    logger.info(f"Checkpoint directory: {trace_data['checkpoint_dir']}")
    logger.info(f"Output directory: {golden_dir}")
    logger.info("=" * 80)
    return 0


def _campaign_backend(config_path: Optional[str]) -> Optional[str]:
    """The --backend a campaign runs on (gem5-ruby is gem5's), or None
    without a campaign that resolves."""
    if not config_path:
        return None
    from fim.campaigns.campaign_view import campaign_spec
    try:
        backend = campaign_spec(load_config(config_path)).backend
    except ConfigError:
        return None
    return "gem5" if backend.startswith("gem5") else backend


def main() -> int:
    """Main entry point."""
    args = parse_args()

    # Initialize logging
    initialize_logging(level=args.log_level)
    logger = get_logger("fim.golden")
    # One resolution per run: the run's resolved.json is
    # pinned for --config, so every load below returns it.
    if args.resolved_path and args.config_path:
        from fim.core.configuration.resolver import ResolvedFileError, pin, read_resolved
        try:
            pin(args.config_path, read_resolved(args.resolved_path)[0])
        except ResolvedFileError as e:
            logger.error(str(e))
            return 1

    # --gem5-binary and --gem5-config are settings of the campaign (Command
    # Options), so they are resolved and pinned before the Golden is keyed:
    # the Record then names the binary and the script the run uses.
    options = {k: v for k, v in (("gem5_binary", args.gem5_binary),
                                 ("golden_config", args.gem5_config)) if v}
    if options and args.config_path:
        from fim.core.configuration.resolver import pin
        try:
            pin(args.config_path, load_config(args.config_path, options))
        except ConfigError as e:
            logger.error(f"golden: {e}")
            return 1
        args.gem5_binary = args.gem5_config = None
        logger.warning("this Golden is keyed with %s: only a campaign that states the same "
                       "uses it", ", ".join(f"{k}={v}" for k, v in options.items()))

    if args.backend is None:
        args.backend = _campaign_backend(args.config_path) or "qemu"
    # The Golden's wall cap when --timeout is not given: a gem5 Golden takes
    # its campaign's (_run_gem5_golden), and so does an RTL one
    # (_run_rtl_golden); QEMU and hardware keep 60 s.
    if args.timeout is None and args.backend not in ("gem5", "rtl"):
        args.timeout = DEFAULT_TIMEOUT

    # Determine ELF path. Same precedence as the campaign
    # (base_campaign._resolve_elf_path): --elf, then the config's own
    # elf_path, then the conventional locations. Skipping the config made
    # a template that names its ELF outside benchmarks/ fail every golden.
    config_elf = None
    arch = backend = None       # which of hfim-sdk's builds the campaign runs
    if not args.elf_path and args.config_path:
        try:
            loaded = load_config(args.config_path)
            config_elf = golden_spec(loaded).elf_path
            from fim.campaigns.campaign_view import campaign_spec
            spec = campaign_spec(loaded)
            arch, backend = spec.arch, spec.simulator_backend
        except ConfigError:
            config_elf = None
    if args.elf_path:
        elf_path = args.elf_path
    elif config_elf:
        elf_path = str(config_elf)
    else:
        # hfim-sdk's build.sh (the only build path a template ships) writes
        # benchmarks/<name>/build/<name>_<arch>[_gem5].elf. The bare
        # build/<name>/bin/<name>.elf shape is accepted for a caller that
        # already has an ELF laid out that way.
        # Under the campaign's repository root; the
        # working directory when there is no campaign.
        if args.config_path:
            from fim.core.configuration.sources import repository_root
            root = repository_root(args.config_path)
        else:
            root = pathlib.Path.cwd()
        legacy = str(root / "build" / args.benchmark / "bin" / f"{args.benchmark}.elf")
        sdk_dir = root / "benchmarks" / args.benchmark / "build"
        sdk_hits = sorted(sdk_dir.glob(f"{args.benchmark}_*.elf")) if sdk_dir.is_dir() else []
        # The build of the target this backend runs, as the campaign picks
        # it: a plain sorted()[0] would give a gem5 Golden a stray
        # bare-metal <b>_riscv64.elf over <b>_riscv64_gem5.elf.
        from fim.utils.config import pick_benchmark_elf
        picked = pick_benchmark_elf(args.benchmark, [str(h) for h in sdk_hits], arch,
                                    backend or args.backend)
        if os.path.isfile(legacy):
            elf_path = legacy
        elif picked:
            elf_path = picked
        else:
            elf_path = legacy

    # Check if ELF exists
    if not os.path.isfile(elf_path):
        logger.error(f"ELF file not found: {elf_path}")
        logger.error("Please build the benchmark first (hfim-sdk/build.sh "
                      f"benchmarks/{args.benchmark}) or specify --elf path")
        return 1

    if args.config_path:
        return _measure_keyed(args, elf_path, logger)
    logger.warning(
        "no --config: this Golden has no Input Record, so no campaign will "
        "use it. Measure it with the campaign it serves: "
        "hfim golden %s --config campaigns/<campaign>.yaml, or hfim run.", args.benchmark)
    return _measure(args, elf_path, logger)


def _measure(args, elf_path: str, logger) -> int:
    """One golden run, written under args.output_dir/<benchmark>/."""
    try:
        # gem5 backend dispatch. Without this branch the script would run
        # QEMU on the gem5-SE ELF, producing 0 instructions and no
        # checkpoint, and every campaign would end as infrastructure_failure.
        if getattr(args, "backend", "qemu") == "gem5":
            return _run_gem5_golden(args, elf_path, logger)
        if getattr(args, "backend", "qemu") == "hardware":
            return _run_hardware_golden(args, elf_path, logger)
        if getattr(args, "backend", "qemu") == "ovp":
            return _run_ovp_golden(args, elf_path, logger)
        if getattr(args, "backend", "qemu") == "rtl":
            return _run_rtl_golden(args, elf_path, logger)

        # Create golden runner
        runner = GoldenRunner(
            benchmark=args.benchmark,
            elf_path=elf_path,
            output_dir=args.output_dir,
            qemu_binary=args.qemu_binary,
            gdb_binary=args.gdb_binary,
            gdb_port=args.gdb_port,
            qmp_port=args.qmp_port,
            timeout=args.timeout,
            checkpoint_locations=args.checkpoints,
            config_path=args.config_path,
            force_checkpoints=args.force,
            sp_envelope=args.sp_envelope,
            sp_probe_budget=args.sp_probe_budget,
            auto_envelope=getattr(args, "auto_envelope", True),
        )

        # Execute golden run
        summary = runner.run()

        # Print summary
        logger.info("=" * 80)
        logger.info("GOLDEN RUN SUMMARY")
        logger.info("=" * 80)
        logger.info(f"Benchmark: {args.benchmark}")
        logger.info(f"Instructions executed: {summary['instruction_count']}")
        logger.info(f"Checkpoints created: {len(summary['checkpoints_created'])}")
        logger.info(f"Output directory: {args.output_dir}/{args.benchmark}/")
        logger.info("=" * 80)

        return 0

    except GoldenRunError as e:
        logger.error(f"Golden run failed: {e}")
        return 1
    except KeyboardInterrupt:
        logger.info("Golden run interrupted by user")
        return 130
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        return 1



def _measure_into(args, elf_path: str, logger, target: pathlib.Path) -> None:
    """Measure into a private staging directory beside the Golden, then
    move what the run wrote into `target`. The run writes where it always
    did (<output>/<benchmark>/), so nothing in the measurement changes."""
    import copy
    import shutil
    import uuid
    staging = target.parent / f".run-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    try:
        run_args = copy.copy(args)
        run_args.output_dir = str(staging)
        rc = _measure(run_args, elf_path, logger)
        if rc != 0:
            raise GoldenRunError(f"the golden run exited with {rc}")
        produced = staging / args.benchmark
        target.mkdir(parents=True, exist_ok=True)
        for item in produced.iterdir():
            shutil.move(str(item), str(target / item.name))
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _measure_envelope_into(args, elf_path: str, logger, target: pathlib.Path) -> None:
    """The sp probe pass of a published Golden's program, written as
    target/envelope.json. The run's own files stay in a private staging
    directory beside it and are dropped."""
    import json
    import shutil
    import uuid
    staging = target.parent / f".envelope-run-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    try:
        runner = GoldenRunner(
            benchmark=args.benchmark, elf_path=elf_path, output_dir=str(staging),
            qemu_binary=args.qemu_binary, gdb_binary=args.gdb_binary,
            gdb_port=args.gdb_port, qmp_port=args.qmp_port, timeout=args.timeout,
            checkpoint_locations=args.checkpoints, config_path=args.config_path,
            sp_probe_budget=args.sp_probe_budget, auto_envelope=False)
        envelope = runner.measure_envelope_only()
        target.mkdir(parents=True, exist_ok=True)
        (target / "envelope.json").write_text(json.dumps(envelope, indent=2) + "\n")
    finally:
        shutil.rmtree(staging, ignore_errors=True)


class CheckpointNotTaken(GoldenRunError):
    """The campaign sets a Checkpoint Setting but the golden run created no
    checkpoint, so there is nothing to publish under its Record."""


def _taken_checkpoints(source: pathlib.Path) -> int:
    import json
    metadata = source / "checkpoints" / "checkpoints.json"
    try:
        return len(json.loads(metadata.read_text()) or {})
    except (OSError, ValueError):
        return 0


def _move_checkpoint(source: pathlib.Path, ckpt_dir: pathlib.Path, record=None) -> None:
    """Move the snapshot and the checkpoint metadata of a run into the
    Checkpoint directory, and its Input Record when given (inside a Golden
    being published; a Checkpoint published on its own gets it from the
    store)."""
    import shutil
    from fim.core.artifacts import RECORD_FILE
    # The snapshot file is created before the run, empty: only the
    # checkpoint metadata says a snapshot was actually saved into it.
    # Publishing the empty file under a Record would make every campaign
    # restore nothing.
    if _taken_checkpoints(source) == 0:
        raise CheckpointNotTaken(
            "the campaign sets a Checkpoint Setting, but the golden run created "
            "no checkpoint (its anchor was never reached as a checkpoint stop)")
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    snapshot = source / "snapshot.qcow2"
    if snapshot.is_file():
        shutil.move(str(snapshot), str(ckpt_dir / "snapshot.qcow2"))
    metadata = source / "checkpoints" / "checkpoints.json"
    if metadata.is_file():
        shutil.move(str(metadata), str(ckpt_dir / "checkpoints.json"))
    if record is not None:
        (ckpt_dir / RECORD_FILE).write_bytes(record.to_json())


def _not_the_campaigns(args, elf_path: str, svc, req) -> Optional[str]:
    """Why this run would not measure the Golden its Record describes, or
    None. The Record is computed from the campaign, so a program, simulator
    or checkpoint given on the command line has to be the campaign's own."""
    import shutil
    from fim.core.artifacts.records import ABSENT
    lc = svc.loader.load(req.campaign)
    campaign = args.config_path

    backend = _campaign_backend(campaign)
    if args.backend != backend:
        return (f"--backend {args.backend}: {campaign} runs on {backend}. "
                f"Leave --backend out")

    def same(a, b, digest) -> bool:
        return digest(pathlib.Path(a)) == digest(pathlib.Path(b)) != ABSENT

    own = svc.outputs.files(lc).get("program_elf")
    if own is None or not same(elf_path, own, svc.hasher.hash_elf_image):
        return (f"{elf_path} is not the program of {campaign} ({own}). Set elf_path in the "
                f"campaign, or leave --config out to measure without a key")

    # A `simulator:` package replaces --qemu, so what runs is the campaign's.
    if (args.backend == "qemu" and args.qemu_binary != DEFAULT_QEMU
            and not lc.campaign.simulator):
        from fim.core.machine_binding import qemu_binding
        bound = qemu_binding(lc.config, str(own)).binary
        given, bound_file = (shutil.which(str(b)) or str(b) for b in (args.qemu_binary, bound))
        if not same(given, bound_file, svc.hasher.hash_file):
            return (f"--qemu {args.qemu_binary} is not the QEMU of {campaign} ({bound}). "
                    f"Set qemu_path in the campaign, or leave --config out to measure "
                    f"without a key")

    spec = golden_spec(lc.config)
    if (args.checkpoints and spec.checkpoint_locations and not spec.checkpoint_stated
            and list(args.checkpoints) != list(spec.checkpoint_locations)):
        return (f"--checkpoint {' '.join(args.checkpoints)}: {campaign} takes its checkpoint "
                f"at {', '.join(map(str, spec.checkpoint_locations))}. Set "
                f"checkpoint_locations in the campaign")
    return None


def _measure_keyed(args, elf_path: str, logger) -> int:
    """Measure the Golden of a campaign and publish it under
    golden/<benchmark>/<record key>/ with its Input Record.

    A published Golden is never rewritten: when the key exists there is
    nothing to measure, unless its Checkpoint for this campaign's
    Checkpoint Settings is missing, which is published on its own.
    """
    import tempfile
    from fim.core.artifacts import ArtifactExists, PlanRequest
    from fim.core.artifacts.adapters import service_for

    svc = service_for(args.config_path)
    req = PlanRequest(pathlib.Path(args.config_path))
    try:
        golden = svc.record("golden", req)
    except ConfigError as e:
        # A partial config (a bare fim.yaml contract) is not a campaign, so
        # there is no Record to key the Golden by and no campaign to use it.
        logger.warning("%s is not a complete campaign (%s): measuring without an "
                       "Input Record", args.config_path, e)
        return _measure(args, elf_path, logger)
    refusal = _not_the_campaigns(args, elf_path, svc, req)
    if refusal:
        logger.error("Golden %s was not measured: %s", golden.key, refusal)
        return 1
    try:
        checkpoint = svc.record("checkpoint", req)
    except ValueError:
        checkpoint = None
    # The stack Envelope is a child of the Golden, measured by a probe pass
    # of its own: the Golden is measured without probes for every campaign
    # of the binary, so they all share it.
    try:
        envelope = svc.record("envelope!" if args.sp_envelope else "envelope", req)
    except ValueError:
        envelope = None
    import copy
    golden_args = copy.copy(args)
    golden_args.sp_envelope = False
    golden_args.auto_envelope = False
    store = svc.store
    benchmark = args.benchmark
    gdir = store.golden_dir(benchmark, golden.key)

    try:
        if store.find_golden(benchmark, golden.key) is None:
            missing_checkpoint = []

            def populate(tmp: pathlib.Path) -> None:
                _measure_into(golden_args, elf_path, logger, tmp)
                if checkpoint is not None:
                    try:
                        _move_checkpoint(tmp, tmp / "checkpoints" / checkpoint.key, checkpoint)
                    except CheckpointNotTaken as e:
                        # The Golden itself is sound; publish it without the
                        # Checkpoint and refuse below.
                        missing_checkpoint.append(str(e))
                        (tmp / "snapshot.qcow2").unlink(missing_ok=True)
            try:
                store.publish_golden(benchmark, golden, populate)
                logger.info("Golden %s published: %s", golden.key, gdir)
            except ArtifactExists:
                logger.info("Golden %s was published meanwhile by another run", golden.key)
            if missing_checkpoint:
                raise CheckpointNotTaken(missing_checkpoint[0])
        elif checkpoint is not None and store.find_checkpoint(
                benchmark, golden.key, checkpoint.key) is None:
            def populate_checkpoint(tmp: pathlib.Path) -> None:
                with tempfile.TemporaryDirectory(dir=str(gdir.parent),
                                                 prefix=".ckpt-run-") as scratch:
                    run_dir = pathlib.Path(scratch) / "run"
                    _measure_into(golden_args, elf_path, logger, run_dir)
                    _move_checkpoint(run_dir, tmp)
            try:
                store.publish_checkpoint(benchmark, golden.key, checkpoint, populate_checkpoint)
                logger.info("Checkpoint %s published for Golden %s", checkpoint.key, golden.key)
            except ArtifactExists:
                pass
        else:
            logger.info("Golden %s already measured: %s", golden.key, gdir)
        if envelope is not None:
            if store.find_envelope(benchmark, golden.key, envelope.key) is None:
                try:
                    store.publish_envelope(
                        benchmark, golden.key, envelope,
                        lambda tmp: _measure_envelope_into(args, elf_path, logger, tmp))
                    logger.info("Envelope %s published for Golden %s", envelope.key, golden.key)
                except ArtifactExists:
                    pass
            else:
                logger.info("Envelope %s of Golden %s already measured", envelope.key,
                            golden.key)
    except CheckpointNotTaken as e:
        logger.error("Checkpoint not published: %s. Nothing restores from an empty "
                     "snapshot; run this campaign without its checkpoint setting, or fix "
                     "the anchor.", e)
        return 1
    except GoldenRunError as e:
        logger.error(f"Golden run failed: {e}")
        return 1
    finally:
        svc.hasher.save()
    return 0

if __name__ == "__main__":
    sys.exit(main())
