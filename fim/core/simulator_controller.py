# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
SimulatorController abstract interface and result data classes.

Defines the common interface that all simulator backends (QEMU, gem5)
must implement. This abstraction allows FIM to run fault injection
campaigns against different simulators without changing campaign logic.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


class CampaignStopped(BaseException):
    """The backend can run no more injections (a board that does not come
    back). Not an Exception: the injection loops turn any Exception into the
    row of one injection and go on (continue_on_error), and every later
    injection would fail the same way. CampaignRunner.run catches it, keeps
    the rows of the injections that ran and reports the campaign failed."""


@dataclass
class GoldenResult:
    """Result of a golden (fault-free) reference run.

    Captures all outputs needed to compare against injection runs:
    the program output, instruction counts for timing, and optionally
    the full observable state (register/memory snapshots).
    """

    output: str
    total_instructions: int
    fim_init_icount: int
    checkpoint_dir: str
    trace: Dict
    observable_state: Optional[Dict] = None
    # Kernel-exit instruction count, populated when the
    # fim_exit PC probe fired. Distinct from total_instructions
    # (which is the injection-window upper bound; gem5 today silently
    # sets it = fim_exit_icount when the probe fires, making the two
    # numerically equal but provenance-conflated). None when the probe
    # did not fire or the simulator doesn't surface the signal.
    fim_exit_icount: Optional[int] = None
    # Wall-clock seconds the run took, None when the backend does not
    # measure it. trace.json's golden_execution_time: `timeout: auto`
    # scales the per-injection cap from it (fim.core.clock_view).
    execution_time: Optional[float] = None
    # Whether `output` is the guest's own output stream, which the runs'
    # outputs are compared with. False: the package writes one and the run
    # left none. None: the backend does not say (compared as before).
    output_comparable: Optional[bool] = None
    # The bytes of each guest output stream, as written (InjectionRun).
    output_streams: Optional[Tuple[bytes, ...]] = None


@dataclass
class InjectionRun:
    """Result of a single fault injection run.

    Captures the outcome of executing a benchmark after injecting a fault,
    including whether it crashed, timed out, or produced incorrect output.
    """

    output: str
    exit_code: Optional[int]
    timed_out: bool
    crashed: bool
    execution_time: float
    error_message: Optional[str] = None
    stats: Dict = field(default_factory=dict)
    # Evidence, not a verdict. True when the backend saw the
    # run finish (gem5: stats.txt AND injection_report.json present),
    # False when it did not, None when the backend cannot tell.
    completed: Optional[bool] = None
    # The integrity verdict (fim.core.injection_integrity): why the fault
    # the backend reports applying is not the fault it was asked for, or
    # None. Set, the run measured another fault and its row is an
    # infrastructure failure whatever else the run shows.
    rejected: Optional[str] = None
    # Evidence, not a verdict. True when `output` is the guest's own
    # output stream, comparable with the golden's; False when the package
    # writes one and the run left none (a gem5 script that failed before
    # publishing it), and `output` is empty: the simulator's console is
    # never read for the guest's markers; None when the backend does not say
    # (compared as before: an older gem5 SE package, whose program writes
    # into gem5's console).
    output_comparable: Optional[bool] = None
    # Evidence: the simulator's own console shows an abort (an assertion,
    # a panic), read there by the backend; None when it does not say.
    simulator_abort: Optional[bool] = None
    # The bytes of each guest output stream as the run wrote them (a gem5
    # package's simout; or the program's stdout and stderr), compared with
    # the golden's stream by stream; None when the backend has only text.
    output_streams: Optional[Tuple[bytes, ...]] = None
    # The backend confirmed that the instruction budget stopped this run.
    # Other timeouts leave this false.
    hang_cutoff: bool = False


class SimulatorController(ABC):
    """Abstract interface for simulator backends.

    Both QEMU and gem5 implement this interface so that campaign logic
    (golden runs, fault injection, result collection) remains
    backend-agnostic.
    """

    # Which per-injection loop BaseCampaign.run drives for a non-QEMU
    # backend: "staged" (stage, run, producers: gem5 and hardware) or
    # "replay" (one attempt per replay row, no simulator producers).
    injection_loop = "staged"

    @abstractmethod
    def setup(self, config: Dict) -> None:
        """Initialize the simulator with the given configuration.

        Args:
            config: Backend-specific configuration dictionary containing
                    paths, ports, and simulator options.
        """

    @abstractmethod
    def run_golden(
        self,
        benchmark_elf: str,
        timeout: int,
        checkpoint_locations: List[str],
    ) -> GoldenResult:
        """Execute a golden (fault-free) run and create checkpoints.

        Args:
            benchmark_elf: Path to the benchmark ELF binary.
            timeout: Maximum execution time in seconds.
            checkpoint_locations: List of symbol names or addresses
                                  where checkpoints should be taken.

        Returns:
            GoldenResult with reference output and instruction counts.
        """

    @abstractmethod
    def restore_checkpoint(self, checkpoint_name: str) -> None:
        """Restore simulator state to a previously saved checkpoint.

        Args:
            checkpoint_name: Name of the checkpoint to restore.
        """

    @abstractmethod
    def inject_register_fault(
        self, reg_name: str, faulty_value: int,
        instruction_count: int = 0,
    ) -> Tuple[int, int]:
        """Inject a fault into a CPU register.

        Args:
            reg_name: Register name (e.g. 'a0', 'sp', 'fa3').
            faulty_value: Value to write into the register.
            instruction_count: Injection instant for backends that arm
                the fault for a later run (gem5). Live backends (QEMU)
                inject immediately and ignore it.

        Returns:
            Tuple of (original_value, faulty_value).
        """

    @abstractmethod
    def inject_memory_fault(
        self, address: int, faulty_value: int, size: int
    ) -> Tuple[int, int]:
        """Inject a fault into memory.

        Args:
            address: Memory address to modify.
            faulty_value: Value to write.
            size: Number of bytes to write (1, 2, 4, or 8).

        Returns:
            Tuple of (original_value, faulty_value).
        """

    def inject_cache_fault(
        self, cache_level: str, fault_params: Dict
    ) -> Dict:
        """Inject a fault into a cache line.

        Only supported by simulators with cache modeling (e.g. gem5).
        QEMU does not model caches, so the default raises NotImplementedError.

        Args:
            cache_level: Cache level identifier (e.g. 'L1d', 'L2').
            fault_params: Backend-specific parameters for the cache fault.

        Returns:
            Dict with injection details (backend-specific).

        Raises:
            NotImplementedError: If the backend does not support cache injection.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not support cache fault injection"
        )

    def inject_ultra_fault(self, target_type: str, fault_params: Dict) -> None:
        """Arm a micro-architectural (tier-3) fault: cache_tag, rob, lsq,
        phys_reg, rename_map, branch_pred, tlb, ruby_*, nvm_tags, dram.

        Only backends that compile an injector into the simulator (gem5)
        support these.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not support micro-architectural "
            f"fault injection (target {target_type!r})"
        )

    # ------------------------------------------------------------------
    # Capability surface. A backend answers these for itself instead of
    # the campaign layer branching on the config string simulator_backend,
    # so a new backend cannot be mis-handled by a forgotten `== 'gem5'`
    # somewhere in base_campaign.
    # ------------------------------------------------------------------

    def bit_width_cap(self, target_type: str) -> Optional[int]:
        """Largest bit_width the backend can honour for a target, or None
        when the faultlist's own width applies (registers: 64)."""
        return None

    @property
    def supports_pc_exclude(self) -> bool:
        """Whether injection_pc_exclude can shape this backend's
        breakpoint-mode PC draw."""
        return True

    @property
    def derives_timer_window_from_probes(self) -> bool:
        """Whether timer-mode windows should be bounded by the
        fim_init/fim_exit probe icounts (backends with no live icount)."""
        return False

    # Whether the backend stops a run at an instruction budget
    # (hang_icount_factor x the golden's instruction count). A class
    # attribute, so the configuration check reads it with no controller
    # built (fim.core.controller_class): a campaign that states
    # hang_icount_factor on a backend that does not is refused when it
    # loads, before a golden or a station lock, and again at setup.
    enforces_instruction_budget = False
    # The hang_icount_factor a campaign that states none runs with, or None
    # (no budget unless the campaign states one). A class attribute, read
    # with no controller built (fim.core.clock_view).
    default_hang_icount_factor: Optional[float] = None

    @classmethod
    def enforces_instruction_budget_for(cls, config) -> bool:
        """Whether a campaign with this configuration stops its runs at the
        instruction budget, answered before any controller is built (the
        configuration check, and the campaign before setup()). The class
        attribute, unless the backend's answer depends on the campaign."""
        return cls.enforces_instruction_budget

    @property
    def honours_drawn_core(self) -> bool:
        """Whether the backend injects on the hart each faultlist entry drew
        (select_injection_core). False: it takes the hart from the config."""
        return False

    def select_injection_core(self, core: Optional[int]) -> None:
        """The hart (within target_cluster) the next staged fault targets.

        The campaign calls it before staging each fault. Backends that pick
        the hart elsewhere (gem5 reads the config) ignore it.
        """
        return None

    def prepare_injection(self, fault_spec) -> None:
        """The faultlist entry the next staged fault belongs to (its hit
        instance, for example). Called before staging; a backend that needs
        nothing from it ignores it."""
        return None

    def last_observed_state(self):
        """ObservableState captured by the most recent continue_and_wait,
        or None when the backend captures state another way."""
        return None

    def last_output_dir(self) -> str:
        """Directory the most recent run wrote its artifacts into (empty
        for backends without per-run output directories)."""
        return ""

    def adopt_run_artifacts(self, output_dir: str) -> None:
        """Point the backend at a run that was executed elsewhere (a
        parallel worker) so last_output_dir()/last_observed_state() answer
        for it. Backends without per-run artifacts ignore the call."""
        return None

    @abstractmethod
    def continue_and_wait(self, timeout: float) -> InjectionRun:
        """Continue execution after fault injection and wait for completion.

        Args:
            timeout: Maximum wall-clock time to wait in seconds.

        Returns:
            InjectionRun with the execution outcome.
        """

    @abstractmethod
    def get_output(self) -> str:
        """Get the current program output captured from the simulator.

        Returns:
            Program output as a string.
        """

    def read_register(self, reg_name: str) -> int:
        """Read a single register value.

        Args:
            reg_name: Register name (e.g. 'a0', 'pc').

        Returns:
            Current register value.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not support live register access"
        )

    def dump_registers(self) -> Dict[str, int]:
        """Dump all register values.

        Returns:
            Dict mapping register names to their current values.
        """
        raise NotImplementedError(
            f"{type(self).__name__} does not support live register access"
        )

    @abstractmethod
    def cleanup(self) -> None:
        """Release all simulator resources (processes, temp files, sockets)."""

    @abstractmethod
    def is_available(self) -> bool:
        """Check if this simulator backend is installed and available.

        Returns:
            True if the simulator binary exists and can be invoked.
        """
