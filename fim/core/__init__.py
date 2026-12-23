# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM Core Components.

Core controllers and infrastructure for fault injection management.
"""

from fim.core.qemu_controller import QEMUController, QMPError
from fim.core.gdb_controller import GDBController, GDBError
from fim.core.fault_models import FaultModel, SingleBitFlip, StuckAt, StuckAtType
from fim.core.checkpoint import CheckpointManager, CheckpointError, CheckpointNotFoundError
from fim.core.simulator_controller import (
    SimulatorController,
    GoldenResult,
    InjectionRun,
)


class CampaignSetupError(Exception):
    """Raised when campaign configuration is invalid or backend unavailable."""


VALID_BACKENDS = frozenset({"qemu", "gem5", "gem5-ruby", "hardware", "ovp", "rtl"})

# How a Server schedules a campaign of each backend: "campaign" (one Job)
# or "injections" (one Job per --inject-index); a backend not listed takes
# "injections". The one source: the Server's v1 API reads it
# (job_granularity), with no simulator import. gem5 has no --inject-index.
# OVP and RTL run every row from reset with --inject-index. RTL as
# Injection Jobs (hfim 1.25.2, native, 200 faults, 4 workers): openC906
# mmult 363 s against 1,161 s as one Campaign Job, PicoRV32 sum 52.1 s
# against 4.0 s (a job costs about 1 s however short its row). Injection
# Jobs all the same: the long campaigns are the ones that matter, and only
# they scale with the workers.
JOB_GRANULARITY = {"gem5": "campaign", "gem5-ruby": "campaign", "ovp": "injections",
                   "rtl": "injections"}


def job_granularity(config: dict) -> str:
    """"campaign" or "injections" for this campaign's backend."""
    from fim.campaigns.campaign_view import campaign_spec
    return JOB_GRANULARITY.get(campaign_spec(config or {}).backend, "injections")


_QEMU_UNSUPPORTED_TARGETS = frozenset({"cache_l1d", "cache_l1i", "cache_l2"})

# Valid mem_backend values for gem5
VALID_MEM_BACKENDS = frozenset({"gem5_builtin", "dramsim3", "nvmain"})


def _require_l2(config: dict) -> None:
    """Refuse cache_l2 on a machine gem5 builds without an L2: the
    campaign's cache_config over the board's cache (a board without L2
    runs without one). Raises CampaignSetupError naming who chose the
    hierarchy."""
    from fim.core.gem5_launch import campaign_caches, machine_origin
    caches = campaign_caches(config)
    if not caches["l2_enabled"]:
        raise CampaignSetupError(
            f"fault_target: 'cache_l2' rejected: the machine gem5 builds has no L2 cache "
            f"(chosen by {machine_origin(config, 'cache_config')}). Use cache_l1d or "
            f"cache_l1i, or select a board with L2."
        )


def controller_class(backend: str):
    """The SimulatorController class of `backend`, imported only when asked,
    so a capability it declares as a class attribute is read with no
    controller built. None for an unknown backend."""
    if backend == "qemu":
        from fim.core.qemu_simulator import QEMUSimulatorController
        return QEMUSimulatorController
    if backend in ("gem5", "gem5-ruby"):
        from fim.core.gem5_simulator import Gem5SimulatorController
        return Gem5SimulatorController
    if backend == "hardware":
        from fim.core.hardware_simulator import HardwareSimulatorController
        return HardwareSimulatorController
    if backend == "ovp":
        from fim.core.ovp_simulator import OVPSimulatorController
        return OVPSimulatorController
    if backend == "rtl":
        from fim.core.rtl_simulator import RTLSimulatorController
        return RTLSimulatorController
    return None


def create_simulator_controller(config: dict) -> SimulatorController:
    """Backend dispatcher for fault-injection campaigns.

    Reads ``config['simulator_backend']`` and returns a fresh, un-setup
    SimulatorController instance of the corresponding type.

    Default backend is QEMU - a config without the key resolves to QEMU,
    so a campaign YAML that predates the key still runs.

    The gem5 import is lazy: QEMU-only users never need gem5 installed.

    Targets QEMU cannot model (cache_l1d/i/l2) are rejected with a clear
    error message naming the gem5 backend - preventing silent fallback to
    register injection when a student requested a cache target.
    """
    from fim.campaigns.campaign_view import campaign_spec
    spec = campaign_spec(config)
    backend = spec.backend

    if backend == "qemu":
        target = spec.fault_target
        if target in _QEMU_UNSUPPORTED_TARGETS:
            raise CampaignSetupError(
                f"fault_target: '{target}' is not supported on the QEMU backend "
                "(QEMU does not expose cache state). "
                "Set simulator_backend: gem5 to use cache injection."
            )
        from fim.core.qemu_simulator import QEMUSimulatorController
        return QEMUSimulatorController()

    if backend in ("gem5", "gem5-ruby"):
        # "gem5-ruby" is the same controller; the Ruby
        # dispatch inside Gem5SimulatorController.setup keys on it.
        # Board-aware L2 validation.
        if spec.fault_target == "cache_l2":
            _require_l2(config)
        # Validate mem_backend choice
        mb = spec.mem_backend
        if mb not in VALID_MEM_BACKENDS:
            raise CampaignSetupError(
                f"Unknown mem_backend: '{mb}'. "
                f"Valid options: {', '.join(sorted(VALID_MEM_BACKENDS))}"
            )
        try:
            from fim.core.gem5_simulator import Gem5SimulatorController
        except ImportError as e:
            raise CampaignSetupError(
                f"gem5 backend requested but gem5 dependencies not available: {e}. "
                "Install gem5 integration package or use simulator_backend: 'qemu'."
            )
        return Gem5SimulatorController()

    if backend == "hardware":
        # A physical board behind a GDB server. The debug
        # interface reaches registers and memory only.
        target = spec.fault_target or "register"
        if target not in ("register", "memory"):
            raise CampaignSetupError(
                f"fault_target: '{target}' is not reachable on the hardware "
                "backend (a debug interface reaches registers and memory only).")
        from fim.core.hardware_simulator import HardwareSimulatorController
        return HardwareSimulatorController()

    if backend == "ovp":
        # The OVP plan check is imported here only, so no other backend
        # loads it.
        from fim.core.ovp_plan import PlanRefused, check_config
        try:
            check_config(config)
        except PlanRefused as e:
            raise CampaignSetupError(str(e)) from None
        from fim.core.ovp_simulator import OVPSimulatorController
        return OVPSimulatorController()

    if backend == "rtl":
        # The RTL plan check is imported here only, so no other backend
        # loads it.
        from fim.core.rtl_plan import PlanRefused as RTLPlanRefused, check_config as rtl_check
        try:
            rtl_check(config)
        except RTLPlanRefused as e:
            raise CampaignSetupError(str(e)) from None
        from fim.core.rtl_simulator import RTLSimulatorController
        return RTLSimulatorController()

    raise CampaignSetupError(
        f"Unknown simulator_backend: '{backend}'. "
        f"Valid backends: {', '.join(sorted(VALID_BACKENDS))}"
    )


__all__ = [
    "QEMUController",
    "QMPError",
    "GDBController",
    "GDBError",
    "FaultModel",
    "SingleBitFlip",
    "StuckAt",
    "StuckAtType",
    "CheckpointManager",
    "CheckpointError",
    "CheckpointNotFoundError",
    "SimulatorController",
    "GoldenResult",
    "InjectionRun",
    "CampaignSetupError",
    "VALID_BACKENDS",
    "JOB_GRANULARITY",
    "job_granularity",
    "controller_class",
    "create_simulator_controller",
]
