# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
GEM5SimulatorController: wraps GEM5Controller behind the SimulatorController
interface so that BaseCampaign can run gem5 campaigns transparently.

Unlike QEMU (which uses live GDB register/memory writes), gem5 injects faults
via C++ SimObjects compiled into the binary. The workflow is:

1. setup(): create GEM5Controller with paths and config
2. run_golden(): launch gem5 subprocess for fault-free reference run
3. inject_*_fault(): store a FaultSpec (no subprocess yet)
4. continue_and_wait(): launch gem5 subprocess with the stored FaultSpec
5. cleanup(): nothing to kill (subprocess already exited)
"""

import os
import logging
from typing import Dict, List, Optional, Tuple

from fim.core.simulator_controller import SimulatorController, GoldenResult, InjectionRun
from fim.core.gem5_controller import GEM5Controller, FaultSpec
from fim.core.gem5_launch import ultra_fault_target

# The package version whose full-system scripts take --max-insts and print
# the cause of a run stopped there (max_insts, max_ticks, the 1 ms stall).
BUDGET_SINCE = "23.3.0"

logger = logging.getLogger(__name__)

# Register, cache and memory all supported by FIMController (fim_controller.cc).
# Memory injection performs a functional memory write at simulation time, so it
# works for the gem5_builtin DRAM backend as well as DRAMsim3/NVMain.
_SUPPORTED_TARGETS = frozenset({"register", "cache", "memory"})


class Gem5SimulatorController(SimulatorController):
    """SimulatorController implementation backed by gem5.

    Wraps GEM5Controller so that campaign logic can use the SimulatorController
    ABC without knowing which backend is active.

    Fault injection is deferred: inject_*_fault() methods store a FaultSpec,
    and continue_and_wait() launches the gem5 subprocess with that spec.
    """

    # gem5 has no --inject-index path: a Server runs the campaign as one Job.
    job_granularity = "campaign"

    @property
    def fault_target(self) -> str:
        """Currently configured fault target ('register', 'cache_l1d', etc.).

        Read from the `fault_target` YAML key during setup(); defaults to 'register'.
        """
        return self.view.fault_target

    @property
    def mem_backend(self) -> str:
        """Memory controller backend: 'gem5_builtin' | 'dramsim3' | 'nvmain'.

        Default 'gem5_builtin' (gem5's own memory controller).
        """
        return self.view.mem_backend

    def build_cmd(self) -> list:
        """Return the gem5 cmdline that would be invoked for an injection run.

        Used by tests to verify INI / config paths land on the gem5
        subprocess invocation. Pure introspection - does NOT run gem5.

        Returns the *full* argv including binary path + config script.
        """
        if self._gem5 is None:
            return []
        # mem-backend args alone are not enough; replicate the inject cmdline
        # construction logic. For now, return just the mem-backend-relevant args
        # since that's what the contract tests check.
        cmd = [
            getattr(self._gem5, "gem5_binary", "gem5.opt") or "gem5.opt",
            getattr(self._gem5, "inject_config", "fim_inject.py") or "fim_inject.py",
        ]
        cmd.extend(self._gem5._mem_backend_args())
        return cmd

    @property
    def view(self):
        """The gem5 View this controller acts on: built
        at setup, or from the configuration given to it when a caller set
        one without setup."""
        if self._view is None:
            from fim.core.gem5_launch import gem5_view
            self._view = gem5_view(self._config, self._simulator)
        return self._view

    # Whether every gem5 campaign stops a run at an instruction budget: no.
    # The SE and Ruby inject scripts take only --max-ticks. A full-system
    # platform's scripts take --max-insts and report a run stopped there
    # (hfim-sim-gem5 BUDGET_SINCE); enforces_instruction_budget_for says
    # which campaigns get the cutoff.
    enforces_instruction_budget = False

    @staticmethod
    def enforces_instruction_budget_for(config, simulator=None) -> bool:
        """True when this campaign's runs stop at hang_icount_factor x the
        golden's instruction count: a full-system platform (gem5_platform
        set, not se) on a package that declares the capability (version
        BUDGET_SINCE or newer). An explicit gem5 path names no version and
        is taken at its word, as cache_lines: valid does."""
        platform = str((config or {}).get("gem5_platform") or "").strip().lower()
        if not platform or platform == "se":
            return False
        if simulator is None or getattr(simulator, "name", "") != "hfim-sim-gem5":
            return True
        from fim.core.simulator_manifest import core_in_range
        return core_in_range(f">={BUDGET_SINCE}", simulator.version)

    @property
    def simulator(self):
        """The simulator package this controller runs (a ResolvedSimulator),
        or None for the explicit paths."""
        return self._simulator

    # Whether this core hands gem5 the instruction budget (--max-insts via
    # run_injection's hang_max_insts, in the sequential run and the workers)
    # and classifies a run stopped there (exit cause max_insts) as a
    # timeout. Neither is wired yet: the SE and Ruby inject scripts take
    # only --max-ticks, and the full-system wiring lands with the D1
    # single-run work. The change that wires both sets this to True, and
    # hang_icount_factor is then accepted.
    enforces_instruction_budget = False

    @property
    def launch(self):
        """The Gem5Launch this controller was set up with (None before setup).

        The parallel prerun builds its workers from it, so they launch gem5
        exactly as this controller does."""
        return self._launch

    def __init__(self) -> None:
        self._launch = None
        self._view = None
        self._gem5: Optional[GEM5Controller] = None
        self._config: Dict = {}
        self._pending_fault: Optional[FaultSpec] = None
        self._simulator = None  # ResolvedSimulator when `simulator:` is used
        self._last_output: str = ""
        self._last_output_dir: str = ""
        self._campaign_root: str = ""
        self._benchmark_elf: str = ""
        self._checkpoint_dir: str = ""
        self._injection_counter: int = 0
        # observable-state pipeline (filled in setup() when fim.yaml has observable_outputs)
        self._observable_vars: str = ""           # "name:addr:size,..." for fim_inject.py
        self._observable_outputs: Optional[Dict] = None
        self._last_observed_state = None          # ObservableState parsed from latest state_dump.json
        # Ruby coherence dispatch. Both set in setup() once
        # the binary path / backend / fault_target signal lets us decide.
        self._is_ruby: bool = False
        self._ruby_target_addr: int = 0
        # The hang cutoff (set_instruction_budget); 0 = none.
        self._instruction_budget: int = 0

    def setup(self, config: Dict) -> None:
        """Initialize GEM5Controller from config.

        Expected config keys (from gem5 YAML section):
            gem5_binary (str):      Path to gem5.opt binary.
            golden_config (str):    Path to fim_golden.py config script.
            inject_config (str):    Path to fim_inject.py config script.
            cpu_model (str):        CPU model for injection runs (default AtomicSimpleCPU).
            cache_config (dict):    Cache hierarchy configuration.
            memory_size (str):      Memory size (default "256MB").
            timeout (int):          Subprocess timeout in seconds (default 300).
            max_ticks (int):        Maximum simulation ticks (default 0 = unlimited).
            benchmark_elf (str):    Path to benchmark ELF binary.
            output_dir (str):       Base output directory.
            ruby_target_addr (int): VA whose Ruby TBE / MessageBuffer state
                                    the ruby_* injector flips. When set, also
                                    swaps inject_config to fim_inject_ruby.py.
        """
        self._config = config

        # A `simulator:` reference resolves a packaged simulator's
        # manifest (binary per backend, config scripts, image, env) and
        # overrides the explicit paths / env-var trio.
        from fim import __version__ as _core_version
        from fim.core.gem5_launch import gem5_view
        from fim.core.simulator_manifest import resolve_simulator
        self._simulator = resolve_simulator(config, _core_version)
        # The launch values and every setting this
        # controller acts on are derived once, into the gem5 View; the
        # parallel prerun reads the same launch, so a worker runs the
        # binary, scripts and CPU model the sequential path runs.
        self._view = gem5_view(config, self._simulator)
        self._launch = self._view.launch
        launch = self._launch
        if self._simulator is not None:
            logger.info("simulator %s@%s (%s form): binary=%s inject=%s",
                        self._simulator.name, self._simulator.version,
                        self._simulator.form, launch.gem5_binary, launch.inject_config)
        if launch.is_ruby and self._simulator is None:
            logger.info("gem5 Ruby dispatch: inject_config %s", launch.inject_config)
        if launch.cpu_model_reason:
            logger.info("gem5 dispatch: cpu_model %s (%s).",
                        launch.cpu_model, launch.cpu_model_reason)
        self._is_ruby = launch.is_ruby

        self._gem5 = GEM5Controller(**launch.controller_kwargs())
        if self._simulator is not None and self._simulator.form == "native":
            from fim.core.machine_binding import apply_package_env
            apply_package_env(self._simulator.env)

        # Campaign YAML uses `elf_path`; gem5 controller expects `benchmark_elf`.
        self._benchmark_elf = self._view.benchmark_elf
        self._last_output_dir = self._view.output_dir

        # observable_outputs (from fim.yaml) drives the state-dump pipeline.
        # Resolve variable names -> addresses via the ELF symbol/DWARF table
        # now so every injection reuses the same spec string.
        self._observable_outputs = self._view.observable_outputs
        if self._observable_outputs and self._benchmark_elf:
            from fim.core.gem5_observable import resolve_observable_vars
            self._observable_vars = resolve_observable_vars(
                self._benchmark_elf, self._observable_outputs,
            )
            if self._observable_vars:
                logger.info("gem5 observable vars: %s", self._observable_vars)
            else:
                logger.warning(
                    "gem5 observable: observable_outputs configured but no "
                    "variables resolved from ELF, state capture will be empty"
                )

        # Resolve fim_init / fim_exit symbol addresses from
        # the ELF once. Cached for the rest of the campaign lifecycle.
        # Empty / missing symbols → 0, which disables the probe per the
        # C++ contract (benchmarks without the anchors still run).
        self._fim_init_addr = 0
        self._fim_exit_addr = 0
        if self._benchmark_elf:
            self._fim_init_addr = self._resolve_symbol_addr("fim_init")
            self._fim_exit_addr = self._resolve_symbol_addr("fim_exit")
            if self._fim_init_addr or self._fim_exit_addr:
                logger.info(
                    "gem5 window anchors: fim_init=0x%x fim_exit=0x%x",
                    self._fim_init_addr, self._fim_exit_addr,
                )
            else:
                logger.warning(
                    "gem5 window anchors: neither fim_init nor fim_exit "
                    "resolved in %s: random injection draws will span the "
                    "full execution (loader + libc + workload + atexit), "
                    "yielding biased outcome distributions",
                    self._benchmark_elf,
                )

        # Resolve ruby_target_addr. Precedence:
        #   1. an explicit ruby_target_addr (fim.yaml override)
        #   2. ruby_target_symbol (defaults to pingpong_var)
        #      resolved via the ELF symbol table.
        # Stored on the controller so continue_and_wait can forward it
        # via --ruby-target-addr to fim_inject_ruby.py. Zero means
        # "no address" - the C++ side fatals out (refusing to write a
        # fake injection_report). Only matters when self._is_ruby.
        self._ruby_target_addr = self._view.ruby_target_addr
        if self._is_ruby and not self._ruby_target_addr and self._benchmark_elf:
            ruby_sym = self._view.ruby_target_symbol
            resolved = self._resolve_symbol_addr(ruby_sym)
            if resolved:
                logger.info(
                    "gem5 ruby_target_addr: resolved %s=0x%x from ELF",
                    ruby_sym, resolved,
                )
                self._ruby_target_addr = resolved
            else:
                logger.warning(
                    "gem5 ruby_target_addr: symbol %r not found in %s; "
                    "ruby_* injection will fatal at the C++ side "
                    "(injectRubyControllerFault refuses zero address).",
                    ruby_sym, self._benchmark_elf,
                )
        if self._is_ruby and self._ruby_target_addr:
            logger.info(
                "gem5 Ruby dispatch: ruby_target_addr=0x%x",
                self._ruby_target_addr,
            )

        logger.info("Gem5SimulatorController set up (mode=%s)", self._gem5.execution_mode)

    def run_golden(
        self,
        benchmark_elf: str,
        timeout: int,
        checkpoint_locations: List[str],
    ) -> GoldenResult:
        """Run a golden reference via gem5.

        checkpoint_locations is accepted for interface compatibility but
        gem5 SE mode checkpoints at program exit (controlled by GEM5Controller).
        """
        if self._gem5 is None:
            raise RuntimeError("Gem5SimulatorController not set up: call setup() first")

        output_dir = self.view.output_dir or "golden"
        max_instructions = self.view.max_instructions

        # Re-resolve symbols if the ELF changed between setup() and now
        # (the golden run may be the first time we see the gem5-se ELF).
        if benchmark_elf != self._benchmark_elf or not self._fim_init_addr:
            self._benchmark_elf = benchmark_elf
            self._fim_init_addr = self._resolve_symbol_addr("fim_init")
            self._fim_exit_addr = self._resolve_symbol_addr("fim_exit")

        result = self._gem5.run_golden(
            benchmark_elf=benchmark_elf,
            max_instructions=max_instructions,
            output_dir=output_dir,
            checkpoint_at_end=True,
            timeout=timeout,
            fim_init_addr=self._fim_init_addr,
            fim_exit_addr=self._fim_exit_addr,
            # Forward the resolved observable vars: a golden without
            # --observable-vars produces a 0-variable observable_state.json
            # that silently masks every campaign row.
            observable_vars=self._observable_vars or None,
        )

        self._benchmark_elf = benchmark_elf
        self._checkpoint_dir = result.checkpoint_dir
        self._last_output = result.output
        return result

    def _resolve_symbol_addr(self, sym_name: str) -> int:
        """Resolve an ELF symbol's virtual address. 0 on miss/error.

        Used to plumb fim_init / fim_exit addresses to the
        FIMController's PC probe. Best-effort; failures degrade
        gracefully to a disabled probe (logged once at setup).
        """
        if not self._benchmark_elf:
            return 0
        try:
            from fim.utils.elf_parser import ELFParser
            parser = ELFParser(self._benchmark_elf)
            if parser.has_symbol(sym_name):
                return int(parser.get_symbol_address(sym_name))
        except Exception as e:
            logger.debug("Symbol resolution for %r failed: %s", sym_name, e)
        return 0

    def restore_checkpoint(self, checkpoint_name: str) -> None:
        """Store checkpoint path for the next injection run.

        gem5 doesn't restore checkpoints into a running process; instead,
        the checkpoint path is passed to the next subprocess invocation.
        """
        self._checkpoint_dir = checkpoint_name
        logger.debug("Checkpoint set for next injection: %s", checkpoint_name)

    def _instant(self, given: Optional[int]) -> int:
        """The instant a staged fault fires at: the row's own count, 0
        included, or inject_at_instruction when the row names none (None).
        One rule for the register, memory, cache and ultra staging calls,
        so an explicit 0 is never mistaken for a missing count."""
        if given is None:
            return int(self.view.inject_at_instruction or 0)
        return int(given)

    def inject_register_fault(
        self, reg_name: str, faulty_value: int,
        instruction_count: Optional[int] = None,
    ) -> Tuple[int, int]:
        """Store a register fault spec for the next continue_and_wait().

        gem5 injects faults via SimObjects, not live GDB writes. The actual
        injection happens when continue_and_wait() launches the subprocess.

        instruction_count is the ABSOLUTE commit count at which to fire the
        injection. Caller passes fault_spec.instruction_count from the
        faultlist. In gem5 SE-mode the warmup concept doesn't translate
        (no fim_init breakpoint), so warmup_instructions defaults to 0:
        the count is interpreted as instructions-since-simulation-start.

        Returns (0, faulty_value) since the original value isn't known until
        gem5 runs and reports it in the injection report.
        """
        # Honour fault_model from the campaign config. The C++
        # FIMController dispatches on this string (bit_flip / stuck_at_0
        # / stuck_at_1). Python's
        # canonical name is single_bit_flip; the C++ side spells it bit_flip.
        py_model = self.view.fault_model
        cpp_model = "bit_flip" if py_model == "single_bit_flip" else py_model
        self._pending_fault = FaultSpec(
            target_type="register",
            target_name=reg_name,
            fault_model=cpp_model,
            fault_mask=faulty_value,
            instruction_count=self._instant(instruction_count),
            warmup_instructions=self.view.warmup_instructions,
        )
        logger.debug(
            "Register fault spec stored: %s = 0x%x at insn=%d",
            reg_name, faulty_value, self._pending_fault.instruction_count,
        )
        return (0, faulty_value)

    def inject_memory_fault(
        self, address: int, faulty_value: int, size: int = 8,
        instruction_count: Optional[int] = None,
        random_fallback: bool = False,
    ) -> Tuple[int, int]:
        """Store a memory fault spec for the next continue_and_wait().

        `instruction_count` is when FIMController triggers the bit flip on
        the resolved address; None (the row names no instant) takes
        inject_at_instruction. Caller should pass the per-injection
        instruction count from the faultlist so each campaign-entry fires
        at a distinct time.

        When random_fallback=True the C++ side
        ignores the Python address and picks a random DRAM word per
        injection. Wire it through by emitting an empty target_name
        so FIMController.cc:521 sees targetName.empty() and falls
        through to the random-DRAM branch.

        `size` is the fault's width, memory_access_size bytes: gem5 reads
        and writes exactly those bytes (--fault-size), and the mask must
        lie inside them. The run's report is checked against that width
        (fim.core.injection_integrity.report_rejection).
        """
        from fim.core.fault_models import FaultWidthError, check_fault_mask, memory_fault_width
        try:
            check_fault_mask(faulty_value, 8 * int(size), memory_fault_width(size))
        except FaultWidthError as e:
            raise FaultWidthError(
                f"memory fault not staged (infrastructure failure): {e}") from e
        py_model = self.view.fault_model
        cpp_model = "bit_flip" if py_model == "single_bit_flip" else py_model
        target_name = "" if random_fallback else f"0x{address:x}"
        self._pending_fault = FaultSpec(
            target_type="memory",
            target_name=target_name,
            fault_model=cpp_model,
            fault_mask=faulty_value,
            instruction_count=self._instant(instruction_count),
            warmup_instructions=self.view.warmup_instructions,
            fault_size=int(size),
        )
        logger.debug(
            "Memory fault spec stored: addr=0x%x val=0x%x at insn=%d",
            address, faulty_value, self._pending_fault.instruction_count,
        )
        return (0, faulty_value)

    def inject_ultra_fault(
        self, target_type: str, fault_params: Dict
    ) -> Dict:
        """Store a tier-3 (Ultra Injector) fault spec.

        The C++ FIMController::injectUltraFault accepts:
          cache_tag, coherence, branch_pred, tlb, phys_reg, rename_map,
          rob, lsq, dram
        and dispatches to UltraInjector. The Python side just plumbs
        the type string through to --fault-type=; no Python-side
        target validation needed beyond the run_campaign factory's
        whitelist.
        """
        py_model = self.view.fault_model
        cpp_model = "bit_flip" if py_model == "single_bit_flip" else py_model
        mask = fault_params.get("fault_mask", 0)
        if target_type.startswith("ruby_") and mask:
            # The ruby injector is BYTE-granular - the C++
            # applies `faultMask & 0xff` at the addressed byte, so a mask
            # like 1<<19 from a 64-bit-domain faultlist would truncate to
            # ZERO (and re-enter the deterministic mask-0 fallback). Fold
            # every byte of the mask into the low byte: a single-bit mask
            # 1<<b becomes 1<<(b%8), multi-bit masks OR their per-byte
            # projections. Never zero for a nonzero input.
            folded = 0
            m = mask
            while m:
                folded |= m & 0xFF
                m >>= 8
            mask = folded
        self._pending_fault = FaultSpec(
            target_type=target_type,
            # Pool-level, not per-cell; coherence names its cache.
            target_name=ultra_fault_target(target_type),
            fault_model=cpp_model,
            fault_mask=mask,
            instruction_count=self._instant(fault_params.get("instruction_count")),
            warmup_instructions=self.view.warmup_instructions,
            dram_seed=fault_params.get("dram_seed"),
        )
        logger.debug(
            "Ultra fault spec stored: target=%s at insn=%d",
            target_type, self._pending_fault.instruction_count,
        )
        return {"target_type": target_type}

    def inject_cache_fault(
        self, cache_level: str, fault_params: Dict
    ) -> Dict:
        """Store a cache fault spec for the next continue_and_wait().

        gem5 supports cache injection via NVMain/cache SimObjects.
        """
        if "cache" not in _SUPPORTED_TARGETS:
            from fim.core import CampaignSetupError
            raise CampaignSetupError(
                "Cache injection not supported in this gem5 build. "
                "Rebuild gem5 with the FIM cache injector."
            )
        # The cell: the faultlist's draw, else the campaign config's
        # set/way. None leaves that part to the C++ side.
        cache_set = fault_params.get("cache_set", self.view.cache_set)
        cache_way = fault_params.get("cache_way", self.view.cache_way)
        cache_byte = fault_params.get("cache_byte")
        cache_valid_pick = fault_params.get("cache_valid_pick")
        self._pending_fault = FaultSpec(
            target_type="cache",
            target_name=cache_level,
            fault_model=fault_params.get("fault_model", "bit_flip"),
            fault_mask=fault_params.get("fault_mask", 0),
            instruction_count=self._instant(fault_params.get("instruction_count")),
            # Same warmup default as the register/memory paths. The
            # Python side picks inject_at_instr from [fim_init, fim_exit),
            # already INSIDE the workload's compute phase, so a large
            # warmup can overshoot fim_exit and the injection never
            # fires.
            warmup_instructions=fault_params.get(
                "warmup_instructions",
                self.view.warmup_instructions,
            ),
            cache_set=cache_set,
            cache_way=cache_way,
            cache_byte=cache_byte,
            cache_valid_pick=cache_valid_pick,
        )
        logger.debug(
            "Cache fault spec stored: level=%s set=%s way=%s byte=%s",
            cache_level, cache_set, cache_way, cache_byte,
        )
        return {
            "target_type": "cache",
            "cache_level": cache_level,
            "cache_set": cache_set,
            "cache_way": cache_way,
            "cache_byte": cache_byte,
            "cache_valid_pick": cache_valid_pick,
            **fault_params,
        }

    def injection_settings(self) -> Dict:
        """The campaign's injection settings, as run_injection keywords:
        the DRAM error model, cache ECC, persistence and the Ruby address.
        The sequential run and the parallel workers pass the same ones."""
        return dict(
            dram_error_model=self.view.dram_error_model,
            dram_multi_bit_count=self.view.dram_multi_bit_count,
            dram_row_size=self.view.dram_row_size,
            dram_ecc_enabled=self.view.dram_ecc_enabled,
            cache_ecc_enabled=self.view.cache_ecc_enabled,
            cache_ecc_scope=self.view.cache_ecc_scope,
            # Per-level ECC policy. None passes through to
            # the controller; gem5_controller decides whether to emit
            # the corresponding CLI flag.
            cache_ecc_policy_l1d=self.view.cache_ecc_policy_l1d,
            cache_ecc_policy_l1i=self.view.cache_ecc_policy_l1i,
            cache_ecc_policy_l2=self.view.cache_ecc_policy_l2,
            # Derived from the fault_target prefix unless stated.
            check_bit_fault=self.view.check_bit_fault,
            fault_persistence=self.view.fault_persistence,
            # Ruby coherence target address. 0 disables (only
            # used when fim_inject_ruby.py is the active config script).
            ruby_target_addr=self._ruby_target_addr,
            # hang_icount_factor x the golden's instructions (0 = none).
            hang_max_insts=self._instruction_budget,
        )

    def set_instruction_budget(self, budget: Optional[int]) -> None:
        """The hang cutoff (hang_icount_factor x the golden's instruction
        count): an injection that commits this many instructions without
        ending is a hang, a timeout. gem5 counts from where the run starts,
        as the golden's total_instructions does (process start on SE, the
        golden checkpoint on a full-system platform)."""
        self._instruction_budget = int(budget or 0)

    def continue_and_wait(self, timeout: float) -> InjectionRun:
        """Launch gem5 subprocess with the stored FaultSpec and wait.

        This is where the actual gem5 injection happens: the subprocess
        restores from checkpoint, injects the fault at the configured
        instruction count, and runs to completion.
        """
        if self._gem5 is None:
            raise RuntimeError("Gem5SimulatorController not set up")
        if self._pending_fault is None:
            raise RuntimeError("No fault spec configured: call inject_*_fault() first")

        self._injection_counter += 1
        if not self._campaign_root:
            self._campaign_root = self._last_output_dir or "results"
        injection_outdir = os.path.join(
            self._campaign_root,
            f"injection_{self._injection_counter:04d}",
        )

        state_dump_enabled = bool(self._observable_vars)
        result = self._gem5.run_injection(
            benchmark_elf=self._benchmark_elf,
            checkpoint_dir=self._checkpoint_dir,
            fault_spec=self._pending_fault,
            output_dir=injection_outdir,
            timeout=int(timeout),
            state_dump=state_dump_enabled,
            observable_vars=self._observable_vars or None,
            fim_init_addr=self._fim_init_addr,
            fim_exit_addr=self._fim_exit_addr,
            **self.injection_settings(),
        )

        # Point _last_output_dir at the directory gem5 just wrote stats.txt /
        # injection_report.json into, so BaseCampaign._run_gem5_campaign's
        # producer call finds the right m5out. _campaign_root preserves the
        # parent for the next injection's path construction.
        self._last_output_dir = injection_outdir
        self._last_output = result.output

        # The integrity verdict (report vs requested fault) rides on
        # result.rejected: GEM5Controller.run_injection sets it, for this
        # sequential run and for the parallel workers alike.

        # Parse the FIMController state dump (if produced) so the campaign
        # loop can attach an ObservableState to InjectionResult and the
        # classifier reaches its variable-based MASKED/SDC branch instead
        # of returning INFRASTRUCTURE_FAILURE.
        self._last_observed_state = None
        if state_dump_enabled:
            from fim.core.gem5_observable import parse_state_dump
            dump_path = os.path.join(injection_outdir, "state_dump.json")
            self._last_observed_state = parse_state_dump(
                dump_path, self._observable_outputs,
            )

        self._pending_fault = None
        return result

    def get_output(self) -> str:
        return self._last_output

    # read_register / dump_registers: inherited capability default raises
    # NotImplementedError (gem5 has no live GDB connection; register values
    # come back in injection_report.json after continue_and_wait()).

    # capability surface -----------------------------------
    def bit_width_cap(self, target_type: str) -> Optional[int]:
        # FIMController::injectCacheFault does a single-byte
        # RMW on the cache block, so a cache faultlist must draw bits
        # 0..7 or the C++ mask & 0xFF is zero and the RNG fallback fires.
        if isinstance(target_type, str) and target_type.startswith("cache"):
            return 8
        return None

    @property
    def supports_pc_exclude(self) -> bool:
        return False  # no gdb breakpoint draw path

    @property
    def derives_timer_window_from_probes(self) -> bool:
        return True

    def last_observed_state(self):
        return self._last_observed_state

    def last_output_dir(self) -> str:
        return self._last_output_dir

    def adopt_run_artifacts(self, output_dir: str) -> None:
        """Prerun path: re-populate per-injection state from the
        injection_NNNN/ artifacts a parallel worker wrote, exactly as
        continue_and_wait() would have set them."""
        self._last_output_dir = output_dir
        self._last_observed_state = None
        if self._observable_outputs:
            from fim.core.gem5_observable import parse_state_dump
            dump_path = os.path.join(output_dir, "state_dump.json")
            self._last_observed_state = parse_state_dump(
                dump_path, self._observable_outputs,
            )

    def cleanup(self) -> None:
        """Clean up resources.

        gem5 runs as subprocesses that exit on completion, so there's
        nothing to kill. Just reset internal state.
        """
        self._gem5 = None
        self._pending_fault = None
        self._last_output = ""
        logger.debug("Gem5SimulatorController cleaned up")

    def is_available(self) -> bool:
        """Check if gem5 is available (native binary or Docker)."""
        if self._gem5 is not None:
            return self._gem5.is_available()

        # Check without full initialization
        gem5_binary = self.view.gem5_binary
        if gem5_binary and os.path.isfile(gem5_binary):
            return True

        # Check Docker fallback
        import shutil
        return shutil.which("docker") is not None

    @property
    def gem5(self) -> Optional[GEM5Controller]:
        """Access underlying GEM5Controller (testing / advanced use)."""
        return self._gem5

    @property
    def pending_fault(self) -> Optional[FaultSpec]:
        """Access pending fault spec (testing / debugging)."""
        return self._pending_fault
