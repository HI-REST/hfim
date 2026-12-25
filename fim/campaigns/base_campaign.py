# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Base campaign class for fault injection campaigns.

This module provides the abstract BaseCampaign class that defines the interface
and common functionality for all fault injection campaigns. Concrete implementations
(RegisterCampaign, MemoryCampaign) inherit from this base class.
"""

import glob
import hashlib
import os
import re
import csv
import shlex
import subprocess
import time
import json
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Iterator, Optional, Tuple, List

from fim.core.qemu_controller import QEMUController, qemu_kwargs_from_config, QMPError  # noqa: F401
from fim.core import lifecycle as _lifecycle
from fim.core.hook_view import hook_spec
from fim.core.injection_integrity import settle as settle_integrity
from fim.core.clock_view import AUTO_TIMEOUT_FLOOR_S
from fim.core.configuration.run_context import RunContext
from fim.core.gdb_controller import MACHINE_GONE_REASONS, GDBController, GDBError
from fim.core.checkpoint import CheckpointManager, CheckpointError
from fim.core.fault_models import (
    FaultModel, FaultWidthError, SingleBitFlip, StuckAt, StuckAtType, check_fault_bits,
    memory_fault_width,
)
from fim.utils.prng import SeededPRNG
from fim.utils.logger import get_logger
from fim.utils.config import load_config, memory_word_bytes
from fim.utils import board as _board

# Breakpoint mode: from this hit instance on, the icount plugin counts the
# hits instead of gdb's ignore count (one machine stop per skipped hit).
# On a multi-cluster machine gdb detects each stop by polling thread state,
# about 0.5 s a stop, so there the plugin counts every K > 0.
PC_TRIGGER_MIN_HITS = 1000
PC_TRIGGER_MIN_HITS_FIRMWARE = 1
# Arrival budget per hit on the exact path (gdb's ignore count, one machine
# stop per hit; about 1.3 ms a hit measured on a 2-hart virt machine).
EXACT_STOP_SECONDS_PER_HIT = 0.005
# A counted PC-hit stop (plugin feature pc_hit_count) fires the plugin this
# many hits before the drawn one and lets gdb count the rest, each hit
# recorded in the witness. It covers the hits other harts take between the
# fire and the pause; see BaseCampaign._COUNTED_STOP_PATH.
PC_HIT_COUNT_MARGIN = 16


def _replay_backend(sim) -> bool:
    """A controller that runs its own replay loop (OVP), not gem5's staging."""
    return getattr(sim, 'injection_loop', 'staged') == 'replay'


def _lifecycle_for_replay(spec, lifecycle_off: bool):
    """The HookSpec a replay backend's LifecycleManager gets: off as fleet
    dispatch sets it, else the hooks with no coprocess."""
    from dataclasses import replace
    if lifecycle_off:
        return spec.off()
    return replace(spec, coprocess_campaign=None, feeder_cmd=None)
# A boot that hangs before the program starts injected nothing; boot the
# same injection again this many times before calling it a failure.
BOOT_RETRIES = 2
from fim.utils.elf_parser import ELFParser, ELFParserError
from fim.utils.injection_file_writer import InjectionFileWriter, InjectionFileWriterError


class CampaignError(Exception):
    """Base exception for campaign-related errors."""
    pass


class CampaignSetupError(CampaignError):
    """Raised when campaign setup fails."""
    pass


class CampaignExecutionError(CampaignError):
    """Raised during campaign execution failures."""
    pass


def _injection_seed(seed: int, stream: str, injection_id: int) -> bytes:
    """The bytes a per-injection seed is cut from: a pure function of the
    campaign seed, the draw it serves and the injection id. A seed, not an
    Input Fingerprint."""
    return hashlib.sha256(f"{seed}:{stream}:{injection_id}".encode()).digest()


def _retry_seed(seed: int, injection_id: int) -> int:
    """Seed for an injection's breakpoint-miss replacement draws: a pure
    function of the campaign seed and the injection id."""
    return int.from_bytes(_injection_seed(seed, "bp-retry", injection_id)[:8], "big")


def _dram_seed(seed: int, injection_id: int) -> int:
    """Seed of the gem5 DRAM injector's own draws (address, bits) for one
    injection: a pure function of the campaign seed and the injection id,
    so a campaign replays and its injections draw apart. 32 bits, never 0
    (gem5 takes 0 as "not given")."""
    return int.from_bytes(_injection_seed(seed, "dram", injection_id)[:4], "big") or 1


def _arriving_draw(seed: int, injection_id: int, harts: int) -> int:
    """Which of `harts` harts at the point (in hart order) target_core:
    arriving takes when several are there: a pure function of the campaign
    seed and the injection id, drawn from no shared generator (its own
    stream, not _retry_seed's), so every other draw of the row is unchanged
    and 1 or N workers or a resume give the same pick."""
    return int.from_bytes(_injection_seed(seed, "arriving-hart", injection_id)[:8], "big") % harts


class InjectionResult:
    """
    Encapsulates the result of a single fault injection.

    Attributes:
        injection_id: Unique identifier for this injection.
        timestamp: ISO-format timestamp of injection.
        instruction_count: Instruction count at injection point.
        target_type: Type of target ("register", "memory"; "flop",
            "cache_l1i", "cache_l1d" on RTL).
        target_name: Name of target (e.g., "x10", "0x80001000", an RTL
            state element's path, or a word of a design memory, `path[index]`).
        original_value: Original value before injection.
        faulty_value: Value after fault injection.
        bit_position: Bit position that was flipped.
        actual_pc: Program counter where execution really stopped, which is
            not always the one that was requested.
        target_pc: On a multicore register campaign, the injected hart's
            program counter at the flip (it need not be the hart that
            stopped).
        outcome: Classification result (will be set by classifier).
        execution_time: Time taken for injection execution in seconds.
        error_message: Error message if injection failed (None on success).
        uart_output: UART output captured during execution.
        observed_state: Optional ObservableState captured at program end (for variable-based SDC detection).
        sdc_details: Optional detailed SDC information from StateComparator.
        state_match: Optional boolean indicating if observed_state matches golden (True=match, False=mismatch, None=not captured).
    """

    def __init__(
        self,
        injection_id: int,
        instruction_count: int,
        target_type: str,
        target_name: str,
        original_value: int,
        faulty_value: int,
        bit_position: int,
        bit_positions: Optional[List[int]] = None,
        hit_instance: int = 0,
    ):
        """Initialize injection result."""
        self.injection_id = injection_id
        self.timestamp = datetime.now().isoformat()
        self.instruction_count = instruction_count
        self.target_type = target_type
        self.target_name = target_name
        self.original_value = original_value
        self.faulty_value = faulty_value
        self.bit_position = bit_position
        # Breakpoint-mode hit-instance K (GDB ignore-count) this injection
        # fired on. 0 = first hit / not breakpoint mode. Carried in the row so
        # a prior run's injections.csv replays as a faultlist preserving K.
        self.hit_instance = hit_instance
        # Multi-bit fault model. When the campaign used
        # multi_bit_count > 1, this is the full list of bits that
        # were OR'd into the fault_mask; otherwise None and the
        # single-bit bit_position column is canonical.
        self.bit_positions: Optional[List[int]] = bit_positions
        # Which hart the fault was injected into. None for
        # single-core campaigns (the default); set to target_core for
        # multicore (num_cores>1) runs so a report can be attributed to
        # the correct core.
        self.target_core: Optional[int] = None
        # Which cluster the target hart is in (0 = the connect
        # inferior / single-cluster; >0 = a further cpu-cluster on a
        # heterogeneous SoC, e.g. 1 for the PolarFire U54 u-cluster).
        # None for single-core; stamped alongside target_core for multicore.
        self.target_cluster: Optional[int] = None
        # Where execution actually stopped, as opposed to where it was asked
        # to. The two can differ: QEMU honours a pending stop at the end of a
        # translation block, so without one-insn-per-tb a whole hot loop stops
        # at its first instruction. Recording it is what makes that visible in
        # the results rather than only in a debug log. None when it could not
        # be read, or for a backend that does not report it.
        self.actual_pc: Optional[int] = None
        self.target_pc: Optional[int] = None
        # Breakpoint mode on several harts: the hart whose arrival at the
        # point was the stop (arrival_core; it need not be target_core) and
        # every hart at the point at that stop (harts_at_pc, `;` between
        # them). Blank, and pruned, where a backend does not record them.
        self.arrival_core: Optional[int] = None
        self.harts_at_pc: Optional[str] = None
        # The symbol (and offset) the row's point was given by, a row of
        # faultlist_csv with inject_symbol: instruction_count holds the
        # address it resolves to in this campaign's ELF. Blank otherwise.
        self.inject_symbol: Optional[str] = None
        self.inject_offset: Optional[int] = None
        # True when exit_code was read from fim_exit's argument at its
        # breakpoint (QEMU still running), not from QEMU's own exit.
        self.exit_code_from_fim_exit: bool = False
        self.outcome: Optional[str] = None
        self.execution_time: float = 0.0
        self.error_message: Optional[str] = None
        self.uart_output: str = ""
        self.exit_code: Optional[int] = None  # QEMU exit code from fim_exit()
        self.timed_out: bool = False  # True if execution timed out
        # Controller evidence carried to the classifier instead
        # of being folded into exit_code/error_message upstream.
        self.crashed: Optional[bool] = None     # backend crash verdict (decide_crash)
        self.completed: Optional[bool] = None   # backend saw the run finish
        # uart_output is the guest's own stream, comparable with the
        # golden's (InjectionRun.output_comparable); None: not said.
        self.output_comparable: Optional[bool] = None
        # The simulator's console shows an abort (InjectionRun.simulator_abort).
        self.simulator_abort: Optional[bool] = None
        # The bytes of each guest output stream (InjectionRun.output_streams),
        # compared with the golden's; not written to injections.csv.
        self.output_streams = None
        # The run's integrity verdict (InjectionRun.rejected): set, the
        # fault that ran is not the one this row documents, and the row is
        # an infrastructure failure that no outcome override can change.
        self.injection_rejected: Optional[str] = None
        # True when the run was cut by the icount hang cutoff
        # (factor x golden_icount) rather than the wall-clock timeout. Both
        # classify as TIMEOUT (matching SOFIA's hang detection); this flag records
        # WHICH mechanism fired, for cross-simulator provenance.
        self.hang_cutoff: bool = False
        # How the injection point was reached when it was not the usual
        # path: "gdb_ignore_count" when the plugin refused the PC-hit stop
        # and the same fault ran on gdb's count of the hits. Empty otherwise.
        self.stop_path: str = ""
        self.observed_state: Optional[Any] = None  # ObservableState (TYPE_CHECKING import to avoid circular dependency)
        self.sdc_details: Optional[str] = None  # Detailed SDC information from state comparison
        self.state_match: Optional[bool] = None  # True if observed_state matches golden, False on mismatch, None if not captured
        # RTL: the clock cycle of the fault (instruction_count carries it
        # too, for the readers and the replay that take it there), the
        # instructions retired from the first one of fim_init when the
        # testbench counts them (openC906), and whether the model's whole
        # state at the end of the run is the golden's (hfim-sim-rtl 0.5.0;
        # None: not said). Blank, and pruned, on the other backends.
        self.cycle: Optional[int] = None
        self.instret: Optional[int] = None
        self.state_equal_at_end: Optional[bool] = None
        # Cache-injection coordinates (blank for non-cache targets, populated by gem5 cache campaigns)
        self.cache_level: str = ""      # 'l1d', 'l1i', 'l2', or '' for non-cache injections
        self.set: Optional[int] = None  # cache set index
        self.way: Optional[int] = None  # cache way index
        self.block_offset: Optional[int] = None  # byte offset within cache line
        # DRAMsim3 per-access energy (populated only when mem_backend=dramsim3)
        self.dram_energy_J: Optional[float] = None
        # McPAT power/area (populated by post-processor on gem5 campaigns)
        self.core_power_W: Optional[float] = None
        self.l1d_power_W: Optional[float] = None
        self.l2_power_W: Optional[float] = None
        self.total_power_W: Optional[float] = None
        self.total_area_mm2: Optional[float] = None
        # Provenance of the power numbers. Travels with the row
        # so a reader can tell whether total_power_W
        # is calibrated to silicon or inherited from a reference template.
        # Enum: 'mcpat_generic_ooo_reference' | 'mcpat_c906_calibrated'
        # | 'mcpat_c906_inorder' | None when not modelled.
        self.power_model: Optional[str] = None
        # Methodology-gap note + silicon-typ reference.
        # power_model_note: free-text describing known systematic bias of
        #   the active power model (e.g. McPAT 0.8 in-order under-estimation
        #   factor cited from Alejandro MicMicro 2022).
        # total_power_W_silicon_typ: BL808 datasheet typical for the
        #   workload class, in W. Independent of McPAT - lets downstream
        #   compare total_power_W vs silicon truth in the same row.
        self.power_model_note: Optional[str] = None
        self.total_power_W_silicon_typ: Optional[float] = None
        # NVMain endurance metrics (populated only when mem_backend=nvmain)
        self.dram_writes_per_cell_max: Optional[int] = None
        self.endurance_failed: Optional[bool] = None
        # Total corrections by the active FaultModel
        # (ECP allocates from a per-line pool each time a cell would
        # have died). Blank when no FaultModel is active.
        self.ecp_corrected_count: Optional[int] = None
        # Cache ECC outcome. cache_ecc_corrected=True when the
        # SECDED oracle undid the byte write; cache_ecc_detected_bits
        # carries the popcount for detected-but-not-corrected (2-bit) and
        # silent (3+) outcomes so producers can compute corrected_count vs
        # detected_count downstream. Blank for non-cache or ECC-off runs.
        self.cache_ecc_corrected: Optional[bool] = None
        self.cache_ecc_detected_bits: Optional[int] = None
        # DRAM ECC: whether the fault left a word the controller flags on a
        # read (2 wrong bits), and one it misses (3 or more). Not columns:
        # the outcome says it (override_outcome_for_dram_ecc). None: no
        # DRAM ECC verdict.
        self.dram_ecc_detected: Optional[bool] = None
        self.dram_ecc_silent: Optional[bool] = None
        # Shadow-map ECC on read. cache_ecc_engaged=True iff the
        # oracle fired during a satisfyRequest (the fault sat in the cache
        # long enough to be consumed); False means the line was never read
        # before eviction. cache_evicted_unread=True iff the eviction hook
        # in BaseCache observed an unread fault record (paired with
        # outcome in {latent_clean, latent_dirty}). Distinction matters
        # for diagnosis: oracle ran and decided uncorrectable vs oracle
        # never ran because line was never read.
        self.cache_ecc_engaged: Optional[bool] = None
        self.cache_evicted_unread: Optional[bool] = None
        # True: a read hit an error the cache ECC cannot correct (SECDED
        # or parity, on data or check bits). Not a column: the outcome
        # `detected` says it. None: no producer read the ECC verdicts.
        self.cache_ecc_detected: Optional[bool] = None
        # ECC check-bit fault produced a miscorrection
        # (decoder flipped a clean data bit because the check bits
        # were corrupted). Blank for non-check-bit campaigns.
        self.ecc_false_correct: Optional[bool] = None
        # Tag-array parity fault engaged (BaseTags::
        # findBlock applied the verdict on at least one lookup).
        # Blank for non-tag-fault campaigns.
        self.tag_fault_engaged: Optional[bool] = None

    @classmethod
    def csv_columns(cls) -> List[str]:
        """Every injections.csv column, in the order the writer emits them
        (to_dict's keys). A writer drops the ones empty in its rows; this is
        the order any set of them is merged back into."""
        return list(cls(0, 0, "", "", 0, 0, 0).to_dict())

    def to_dict(self) -> Dict[str, Any]:
        """Convert result to dictionary for CSV/JSON serialization."""
        return {
            'injection_id': self.injection_id,
            'timestamp': self.timestamp,
            'instruction_count': self.instruction_count,
            # RTL: the cycle, and the instructions from fim_init (above).
            'cycle': self.cycle if self.cycle is not None else '',
            'instret': self.instret if self.instret is not None else '',
            'target_type': self.target_type,
            'target_name': self.target_name,
            'original_value': f"0x{self.original_value:x}",
            'faulty_value': f"0x{self.faulty_value:x}",
            'bit_position': self.bit_position,
            # Multi-bit positions, semicolon-separated.
            # Empty for single-bit campaigns.
            'bit_positions': (
                ';'.join(str(b) for b in self.bit_positions)
                if self.bit_positions else ''
            ),
            # Breakpoint-mode hit-instance K (GDB ignore-count). Non-core;
            # prunes away when every row is 0 (non-breakpoint / first-hit runs).
            'hit_instance': self.hit_instance,
            # Where the machine actually stopped, which is not always where
            # it was asked to: QEMU can only honour a pending stop at the end
            # of a translation block. Comparing this column against the
            # requested point is what shows a stop landing somewhere else.
            'actual_pc': (
                f"0x{self.actual_pc:x}" if self.actual_pc is not None else ''
            ),
            # Where the injected hart was when its register flipped. Blank
            # for single-core and memory campaigns.
            'target_pc': (
                f"0x{self.target_pc:x}" if self.target_pc is not None else ''
            ),
            # Injected hart. Blank for single-core campaigns.
            'target_core': self.target_core if self.target_core is not None else '',
            # Cluster of the injected hart (0 single-cluster,
            # 1 = PolarFire U54 u-cluster). Blank for single-core.
            'target_cluster': self.target_cluster if self.target_cluster is not None else '',
            # Breakpoint mode on several harts: the hart whose arrival was
            # the stop, and the harts at the point then. Blank elsewhere.
            'arrival_core': self.arrival_core if self.arrival_core is not None else '',
            'harts_at_pc': self.harts_at_pc or '',
            # A row given by symbol (faultlist_csv inject_symbol): the
            # symbol and offset instruction_count was resolved from.
            'inject_symbol': self.inject_symbol or '',
            'inject_offset': self.inject_offset if self.inject_offset is not None else '',
            'outcome': self.outcome or 'unknown',
            'execution_time': f"{self.execution_time:.3f}",
            'error_message': self.error_message or '',
            'exit_code': self.exit_code,
            'timed_out': self.timed_out,
            # True when the icount hang cutoff fired (vs a wall-clock
            # timeout). Distinguishes the icount hang cut from a real
            # wall-clock TIMEOUT so analysis can tell the two apart.
            'hang_cutoff': self.hang_cutoff,
            # How a hit instance counted in the plugin reached its stop
            # (BaseCampaign._COUNTED_STOP_PATH, or _EXACT_STOP_PATH for the
            # fallback); empty otherwise, so the column is pruned from a run
            # that never used either.
            'stop_path': self.stop_path,
            'sdc_details': self.sdc_details or '',
            'state_match': self.state_match if self.state_match is not None else '',
            # A masked row split by its state at the end (RTL, hfim-sim-rtl
            # 0.5.0): state_equal, the run ended in the golden's state;
            # latent, the outcome is the golden's but some state differs.
            # Blank: not masked, or not said. The outcome is unchanged.
            'masked_state': (
                ('state_equal' if self.state_equal_at_end else 'latent')
                if self.state_equal_at_end is not None
                and (self.outcome or '').lower() == 'masked' else ''
            ),
            # Cache-injection columns (blank for non-cache targets)
            'cache_level': self.cache_level,
            'set': self.set if self.set is not None else '',
            'way': self.way if self.way is not None else '',
            'block_offset': self.block_offset if self.block_offset is not None else '',
            # DRAMsim3 per-access energy
            'dram_energy_J': self.dram_energy_J if self.dram_energy_J is not None else '',
            # McPAT power/area
            'core_power_W': self.core_power_W if self.core_power_W is not None else '',
            'l1d_power_W': self.l1d_power_W if self.l1d_power_W is not None else '',
            'l2_power_W': self.l2_power_W if self.l2_power_W is not None else '',
            'total_power_W': self.total_power_W if self.total_power_W is not None else '',
            'total_area_mm2': self.total_area_mm2 if self.total_area_mm2 is not None else '',
            # Provenance label - travels with the row so any
            # downstream analysis can tell where the power numbers came from.
            'power_model': self.power_model or '',
            # Methodology-gap note + silicon-typ reference.
            'power_model_note': self.power_model_note or '',
            'total_power_W_silicon_typ': (
                self.total_power_W_silicon_typ
                if self.total_power_W_silicon_typ is not None else ''
            ),
            # NVMain endurance
            'dram_writes_per_cell_max': self.dram_writes_per_cell_max if self.dram_writes_per_cell_max is not None else '',
            'endurance_failed': self.endurance_failed if self.endurance_failed is not None else '',
            # Corrections by the active FaultModel.
            'ecp_corrected_count': self.ecp_corrected_count if self.ecp_corrected_count is not None else '',
            # Cache ECC outcome (blank for non-cache and ECC-off rows).
            'cache_ecc_corrected': (
                str(self.cache_ecc_corrected)
                if self.cache_ecc_corrected is not None else ''
            ),
            'cache_ecc_detected_bits': (
                self.cache_ecc_detected_bits
                if self.cache_ecc_detected_bits is not None else ''
            ),
            # Shadow-map ECC on read.
            'cache_ecc_engaged': (
                str(self.cache_ecc_engaged)
                if self.cache_ecc_engaged is not None else ''
            ),
            'cache_evicted_unread': (
                str(self.cache_evicted_unread)
                if self.cache_evicted_unread is not None else ''
            ),
            # ECC check-bit false-correct flag.
            'ecc_false_correct': (
                str(self.ecc_false_correct)
                if self.ecc_false_correct is not None else ''
            ),
            # Tag-array parity fault engaged.
            'tag_fault_engaged': (
                str(self.tag_fault_engaged)
                if self.tag_fault_engaged is not None else ''
            ),
        }


def _reports_arrivals(campaign) -> bool:
    """The campaign writes the 1.26.0 arrival columns (fim/campaigns/arrivals.py),
    decided once per campaign object."""
    cached = getattr(campaign, '_reports_arrivals_cached', None)
    if cached is None:
        from fim.campaigns.arrivals import reports_arrivals
        cached = reports_arrivals(getattr(campaign, 'config', None) or {})
        try:
            campaign._reports_arrivals_cached = cached
        except AttributeError:
            pass
    return cached


def _is_arriving(config: Dict[str, Any]) -> bool:
    """target_core: arriving (QEMU, RTL breakpoint mode)."""
    from fim.utils.board_view import board_settings
    return board_settings(config).target_core == "arriving"


def injection_core(config: Dict[str, Any], drawn: Optional[int]) -> int:
    """The hart an injection targets: the one its faultlist entry drew,
    else the first the config allows (a fixed target_core)."""
    if drawn is not None:
        return int(drawn)
    from fim.utils.board import core_candidates
    return core_candidates(config)[0]


# The FaultSpec keys naming the cache cell of a fault.
CACHE_CELL_KEYS = ('cache_set', 'cache_way', 'cache_byte', 'cache_valid_pick')


def is_gem5_cache_row(row: Dict[str, Any]) -> bool:
    """Whether a CSV row is one of a gem5 cache or check-bit campaign's
    injections.csv. An RTL cache row has the same target_type and names a
    state element, never a level."""
    kind, _, level = str(row.get('target_type') or '').strip().rpartition('_')
    return (kind in ('cache', 'ecc_parity') and level in ('l1d', 'l1i', 'l2')
            and str(row.get('target_name') or '').strip() in ('l1d', 'l1i', 'l2'))


class FaultSpec:
    """
    Specification for a single fault injection.

    This class represents a pre-generated fault that will be injected
    during campaign execution. It contains all the parameters needed
    to perform the injection without requiring PRNG state access.

    Attributes:
        index: 0-based index in the faultlist (injection_id = index + 1).
        instruction_count: Instruction count or address for injection point.
        target_type: Type of target ("register", "memory"; "flop",
            "cache_l1i", "cache_l1d" on RTL).
        target_name: Name of target (e.g., "x10", "0x80001000", an RTL
            state element's path, or a word of a design memory, `path[index]`).
        bit_position: Bit position to flip (for bit-flip fault models).
        hit_instance: For breakpoint mode, the 0-based hit of the injection
            PC to fire on (GDB ignore-count = this value). 0 = first hit
            (the default). >0 spreads the injection across a loop's
            iterations. Mirrors SOFIA's auto FUNCTION_INSTANCE.
        target_core: Multicore campaigns: the hart (within target_cluster)
            this fault lands on, drawn per injection when the config names
            several. None for single-core campaigns.
        cache_set, cache_way, cache_byte: Cache campaigns: the cell the
            fault lands in, drawn from the campaign seed (set and way only
            with cache_lines: all). None leaves that part to gem5.
        cache_valid_pick: Cache campaigns with cache_lines: valid: the
            number gem5 takes modulo the valid lines at the injection to
            pick the line.
    """

    def __init__(
        self,
        index: int,
        instruction_count: int,
        target_type: str,
        target_name: str,
        bit_position: int,
        bit_positions: Optional[List[int]] = None,
        hit_instance: int = 0,
        target_core: Optional[int] = None,
        cache_set: Optional[int] = None,
        cache_way: Optional[int] = None,
        cache_byte: Optional[int] = None,
        cache_valid_pick: Optional[int] = None,
        instret: Optional[int] = None,
        inject_symbol: Optional[str] = None,
        inject_offset: Optional[int] = None,
    ):
        """Initialize fault specification.

        bit_position: primary (and for single-bit faults, only) bit
            flipped. Always populated for backward compatibility +
            CSV reporting.
        bit_positions: multi-bit fault model. When set,
            mask is the OR of (1 << b) for each b in the list, and
            bit_position is the first entry. None means single-bit
            (the default fault model).
        hit_instance: 0-based breakpoint hit to fire on (GDB ignore-count).
            0 = first hit, the default.
        """
        self.index = index
        self.instruction_count = instruction_count
        self.target_type = target_type
        self.target_name = target_name
        self.bit_position = bit_position
        self.bit_positions = bit_positions
        self.hit_instance = hit_instance
        self.target_core = target_core
        self.cache_set = cache_set
        self.cache_way = cache_way
        self.cache_byte = cache_byte
        self.cache_valid_pick = cache_valid_pick
        # A row that places the fault by instructions from fim_init (the
        # `instret` column of an RTL campaign's faultlist_qemu.csv) instead
        # of instruction_count; FaultlistBuilder.load_from_csv makes it the
        # golden's fim_init_icount + instret.
        self.instret = instret
        # A row that names its breakpoint point by symbol (the
        # `inject_symbol` and `inject_offset` columns), so one list runs
        # on two ELFs that place the symbol at other addresses;
        # FaultlistBuilder.load_from_csv resolves instruction_count from
        # this campaign's ELF.
        self.inject_symbol = inject_symbol
        self.inject_offset = inject_offset

    @property
    def fault_mask(self) -> int:
        """Computed mask. Multi-bit if bit_positions is set, else
        a single bit at bit_position."""
        if self.bit_positions:
            m = 0
            for b in self.bit_positions:
                m |= (1 << b)
            return m
        return 1 << self.bit_position

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        d = {
            'index': self.index,
            'instruction_count': self.instruction_count,
            'target_type': self.target_type,
            'target_name': self.target_name,
            'bit_position': self.bit_position,
            'hit_instance': self.hit_instance,
        }
        if self.bit_positions is not None:
            d['bit_positions'] = list(self.bit_positions)
        if self.target_core is not None:
            d['target_core'] = self.target_core
        if self.instret is not None:
            d['instret'] = self.instret
        if self.inject_symbol is not None:
            d['inject_symbol'] = self.inject_symbol
            if self.inject_offset:
                d['inject_offset'] = self.inject_offset
        for key in CACHE_CELL_KEYS:
            if getattr(self, key) is not None:
                d[key] = getattr(self, key)
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'FaultSpec':
        """Create FaultSpec from dictionary."""
        return cls(
            index=data['index'],
            instruction_count=data['instruction_count'],
            target_type=data['target_type'],
            target_name=data['target_name'],
            bit_position=data['bit_position'],
            bit_positions=data.get('bit_positions'),
            hit_instance=data.get('hit_instance', 0),
            target_core=data.get('target_core'),
            **{key: data.get(key) for key in CACHE_CELL_KEYS},
            instret=data.get('instret'),
            inject_symbol=data.get('inject_symbol'),
            inject_offset=data.get('inject_offset'),
        )

    # Columns a pre-generated faultlist CSV must carry. A strict subset of
    # the injections.csv schema (fim/analysis/consolidate.py:_CSV_CORE_COLUMNS),
    # so a prior run's output replays as-is. `bit_positions` is optional.
    CSV_REQUIRED_COLUMNS = (
        'injection_id', 'instruction_count', 'target_type',
        'target_name', 'bit_position',
    )

    @classmethod
    def from_csv_row(cls, row: Dict[str, Any], memory_bits: int = 8) -> 'FaultSpec':
        """Build a FaultSpec from one faultlist-CSV row.

        Source-agnostic: the row may come from a hand-authored file, a
        generator script, an external converter, or a prior run's
        injections.csv (extra result columns are ignored). The CSV is FIM's
        own format; no foreign report convention is interpreted here.

        Raises ValueError on a missing required column, a bad target_type,
        a bit named twice, or a memory or cache bit outside the bytes the
        fault writes: memory_bits (8 * memory_access_size) for memory, one
        byte for a cache fault.
        """
        # A memory row may leave target_name blank: the random-DRAM fallback
        # row a memory_random_fallback campaign writes. Whether the campaign
        # allows it is the faultlist builder's call (check_memory_fault).
        blank_ok = {'target_name'} if str(row.get('target_type') or '').strip() == 'memory' else set()
        # A row may place its fault by `instret`, the instructions retired
        # from the first one of fim_init (an RTL campaign's
        # faultlist_qemu.csv), and leave instruction_count blank: the
        # loader adds the golden's fim_init_icount to it.
        raw_instret = row.get('instret')
        by_instret = row.get('instruction_count') in (None, '') and raw_instret not in (None, '')
        if by_instret:
            blank_ok.add('instruction_count')
        # A breakpoint row may name its point by symbol (inject_symbol, and
        # inject_offset bytes after it) and leave instruction_count blank:
        # the loader resolves it in the campaign's ELF, and checks an
        # instruction_count given with it against that.
        symbol = str(row.get('inject_symbol') or '').strip() or None
        raw_offset = row.get('inject_offset')
        by_symbol = symbol is not None and row.get('instruction_count') in (None, '')
        if by_symbol:
            blank_ok.add('instruction_count')
        missing = [c for c in cls.CSV_REQUIRED_COLUMNS
                   if c not in blank_ok and row.get(c) in (None, '')]
        if missing:
            raise ValueError(
                f"faultlist row missing required column(s): "
                f"{', '.join(missing)}"
            )

        try:
            injection_id = int(row['injection_id'])
            instruction_count = (None if by_instret or by_symbol
                                 else int(row['instruction_count']))
            inject_offset = (int(str(raw_offset), 0) if symbol is not None
                             and raw_offset not in (None, '') else None)
            instret = int(raw_instret) if by_instret else None
            bit_position = int(row['bit_position'])
        except (TypeError, ValueError) as e:
            raise ValueError(
                f"faultlist row has a non-integer numeric field: {e}"
            )

        target_type = str(row['target_type']).strip()
        # A row of a gem5 cache campaign's injections.csv: its target_type
        # is the campaign's target and its target_name the level, where a
        # faultlist says `cache`. The cell gem5 hit (set, way, block_offset)
        # is the cell to hit again, unless the row carries the drawn one.
        if is_gem5_cache_row(row):
            target_type = 'cache'
            hit = [row.get(c) for c in ('set', 'way', 'block_offset')]
            if (all(v not in (None, '') for v in hit)
                    and all(row.get(k) in (None, '') for k in CACHE_CELL_KEYS)):
                row = {**row, **dict(zip(CACHE_CELL_KEYS, hit))}
        if target_type not in ('register', 'memory', 'cache', 'csr', 'flop',
                               'cache_l1i', 'cache_l1d'):
            raise ValueError(
                f"faultlist row target_type must be 'register', 'memory', "
                f"'cache', 'csr' (OVP only), 'flop', 'cache_l1i' or 'cache_l1d' "
                f"(RTL only), got {target_type!r}"
            )
        target_name = str(row.get('target_name') or '').strip()
        if target_type == 'memory' and target_name:
            # One spelling of an address for every backend: the C++ injector,
            # the GDB and board paths all read it as a C integer literal
            # (0x-prefixed hex or decimal). Normalized here, a row means the
            # same address whichever backend replays it.
            try:
                address = int(target_name, 0)
            except ValueError:
                address = -1
            if address < 0:
                raise ValueError(
                    f"memory faultlist row (injection_id={injection_id}) has "
                    f"target_name {target_name!r}, which is not an address: "
                    "write it 0x-prefixed hex (0x1000) or decimal (4096)")
            target_name = f"0x{address:x}"

        # Optional multi-bit column: ';'-separated, same convention as
        # to_dict()/the injections.csv writer.
        raw_positions = row.get('bit_positions')
        bit_positions: Optional[List[int]] = None
        if raw_positions not in (None, ''):
            if isinstance(raw_positions, (list, tuple)):
                bit_positions = [int(b) for b in raw_positions]
            else:
                bit_positions = [
                    int(b) for b in str(raw_positions).split(';') if b != ''
                ]
            if not bit_positions:
                bit_positions = None

        # A cache fault may name its cell (set, way, byte, or the valid-line
        # pick); a column left blank leaves that part to the campaign's
        # setting or to gem5, as a drawn faultlist does.
        cache_cell: Dict[str, Optional[int]] = {}
        if target_type == 'cache':
            for key in CACHE_CELL_KEYS:
                raw = row.get(key)
                if raw in (None, ''):
                    continue
                try:
                    cache_cell[key] = int(raw)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"faultlist row (injection_id={injection_id}) has a "
                        f"non-integer {key}: {raw!r}"
                    )
                if cache_cell[key] < 0:
                    raise ValueError(
                        f"faultlist row (injection_id={injection_id}) has a "
                        f"negative {key}: {cache_cell[key]}"
                    )

        # The width of the fault (fault_models.check_fault_bits). A memory
        # fault is the memory_access_size bytes at its address on every
        # backend (memory_bits = 8 * memory_access_size); a cache fault is
        # one byte of the line. Every bit is inside that width and named
        # once, so the row means the same fault to a backend that applies
        # bits one by one (QEMU) and to one that applies the OR mask.
        bits_to_check = bit_positions if bit_positions else [bit_position]
        if bit_positions and bit_position not in bit_positions:
            raise ValueError(
                f"faultlist row (injection_id={injection_id}) has bit_position "
                f"{bit_position}, which is not one of its bit_positions {bit_positions}")
        if target_type == 'memory':
            width, what = memory_bits, memory_fault_width(memory_bits // 8)
        elif target_type == 'cache':
            width, what = 8, "the cache byte"
        else:
            width, what = None, "the register"
        try:
            check_fault_bits(bits_to_check, width, what)
        except FaultWidthError as e:
            raise ValueError(
                f"{target_type} faultlist row (injection_id={injection_id}): {e}")

        # Optional breakpoint hit-instance column. Absent/blank -> 0 (first
        # hit), so faultlists written before this column still load.
        raw_hit = row.get('hit_instance')
        if raw_hit in (None, ''):
            hit_instance = 0
        else:
            try:
                hit_instance = int(raw_hit)
            except (TypeError, ValueError):
                raise ValueError(
                    f"faultlist row (injection_id={injection_id}) has a "
                    f"non-integer hit_instance: {raw_hit!r}"
                )
            if hit_instance < 0:
                raise ValueError(
                    f"faultlist row (injection_id={injection_id}) has a "
                    f"negative hit_instance: {hit_instance}"
                )

        # Optional hart column (multicore). Blank -> None: the campaign's
        # target_core decides, as for faultlists written before it existed.
        raw_core = row.get('target_core')
        target_core: Optional[int] = None
        if raw_core not in (None, ''):
            try:
                target_core = int(raw_core)
            except (TypeError, ValueError):
                raise ValueError(
                    f"faultlist row (injection_id={injection_id}) has a "
                    f"non-integer target_core: {raw_core!r}"
                )

        spec = cls(
            index=injection_id - 1,
            instruction_count=instruction_count,
            target_type=target_type,
            target_name=target_name,
            bit_position=bit_position,
            bit_positions=bit_positions,
            hit_instance=hit_instance,
            target_core=target_core,
            **cache_cell,
            instret=instret,
            inject_symbol=symbol,
            inject_offset=inject_offset,
        )
        # What a replayed injections.csv recorded of its instant (RTL: the
        # cycle and the arriving core), for a backend that checks the row
        # still means it; kept off faultlist.json.
        for key in ("cycle", "arrival_core"):
            raw = row.get(key)
            try:
                setattr(spec, f"recorded_{key}", int(raw) if raw not in (None, "") else None)
            except (TypeError, ValueError):
                setattr(spec, f"recorded_{key}", None)
        return spec


# Tier-3 (ultra) fault targets whose C++ injector applies
# faultMask as a bit mask on the corrupted value. These MUST receive the
# faultlist's mask or the C++ mask-0 fallback silently flips the same
# RNG-drawn bit in every fresh gem5 subprocess. Pinned by
# tests/test_ruby_mask_fidelity.py.
MASK_CONSUMING_ULTRA_TARGETS = frozenset({
    'ruby_mshr', 'ruby_tbe', 'ruby_directory', 'ruby_message_buffer',
    'phys_reg', 'lsq', 'cache_tag', 'cache_tag_parity',
})


class BaseCampaign(ABC):

    # The backend controller exists only for the
    # controller-driven path (gem5); the QEMU-direct path keeps its
    # faultlist width semantics (no cap).
    def _backend_bit_width_cap(self, target_type):
        sim = getattr(self, '_sim_controller', None)
        if sim is None:
            return None
        return sim.bit_width_cap(target_type)

    """
    Abstract base class for fault injection campaigns.

    This class provides the framework for running fault injection campaigns:
    - Loads and validates campaign configuration
    - Initializes QEMU, GDB, and checkpoint managers
    - Manages campaign lifecycle (setup, run, teardown)
    - Handles timeout and crash detection
    - Logs injection details and outcomes

    Concrete subclasses must implement:
    - inject_fault(): Perform the actual fault injection
    - _select_injection_target(): Choose what to inject into

    Example:
        >>> class RegisterCampaign(BaseCampaign):
        ...     def inject_fault(self, target, fault_model):
        ...         # Implementation
        ...         pass
        ...
        ...     def _select_injection_target(self):
        ...         # Implementation
        ...         pass
        >>>
        >>> campaign = RegisterCampaign("config.yaml")
        >>> results = campaign.run()
    """

    def __init__(self, config_path: str, options: Optional[Dict[str, Any]] = None):
        """
        Initialize campaign with configuration.

        Args:
            config_path: Path to YAML configuration file.
            options: Command Options of this invocation (load_config).

        Raises:
            CampaignSetupError: If configuration loading or validation fails.
        """
        # Store config path (needed by parallel worker to clone this campaign)
        self.config_path = config_path
        self.golden_binding = None
        # Run Facts (ports, the Golden binding, the derived timeout, worker
        # files, run flags) live here, never in self.config.
        self._run_context = RunContext()

        # Load and validate configuration
        try:
            self.config = load_config(config_path, options)
        except Exception as e:
            raise CampaignSetupError(f"Failed to load configuration: {e}")

        # Initialize logger with campaign context
        self.campaign_id = self._generate_campaign_id()
        self.logger = get_logger(
            f"fim.campaign.{self.campaign_spec.benchmark}",
            campaign_id=self.campaign_id
        )

        self.logger.info(f"Initializing campaign: {self.campaign_spec.campaign_name or 'unnamed'}")
        self.logger.info(f"Campaign ID: {self.campaign_id}")

        # Initialize components (will be created in setup())
        self.qemu: Optional[QEMUController] = None
        self.gdb: Optional[GDBController] = None
        self.checkpoint_mgr: Optional[CheckpointManager] = None
        self.prng: Optional[SeededPRNG] = None
        self.fault_model: Optional[FaultModel] = None
        self.elf_parser: Optional[ELFParser] = None

        # Runtime state
        self.results: list[InjectionResult] = []
        self.faultlist: List[FaultSpec] = []  # Pre-generated fault specifications
        self._setup_complete = False

        # Instruction counts from golden run (for icount mode)
        self.total_instructions: int = 0
        self.fim_init_icount: int = 0
        # Kernel-exit icount as its own field. Provenance:
        # populated only when fim_exit probe fired during golden. None
        # when the workload didn't exit through fim_exit (crashed
        # mid-run or simulator doesn't surface the signal).
        self.fim_exit_icount: Optional[int] = None
        self.golden_execution_time: Optional[float] = None
        # Breakpoint-mode hit histogram harvested from the golden run:
        # {pc_int: trip_count} over [fim_init, fim_exit). Drives the random
        # hit-instance K per injection (GDB ignore-count) so faults spread
        # across loop iterations, drawn from the SPECIFIC drawn PC's count.
        # Empty = unknown -> K degrades to 0 (first hit). window_hit_count is a
        # coarse aggregate (max trip count) kept for older consumers.
        self.window_hits: dict = {}
        self.window_hit_count: int = 0
        # RTL: the golden's trace.json `rtl` record (its read trace).
        self.golden_rtl: Optional[dict] = None

        # Trigger file path for icount mode (set per-injection)
        self._icount_trigger_path: Optional[str] = None
        # Breakpoint mode, large hit instance: the plugin counts the hits
        # (_start_qemu_for_injection). The plugin found at setup, and this
        # injection's trigger file when armed.
        self._pc_trigger_plugin: Optional[str] = None
        self._pc_trigger_path: Optional[str] = None

        # Hang cutoff, matching SOFIA's hang detection. Absolute instruction count
        # at which a post-injection run is declared a hang: hang_icount_factor x
        # golden total_instructions. Resolved once in setup() after the golden
        # icount is known; None when hang_icount_factor is unset (no cutoff).
        self._hang_icount: Optional[int] = None
        # Per-injection hang-trigger file the icount plugin writes when the
        # cutoff fires; presence distinguishes an icount-hang from a wall-clock
        # timeout at classification time.
        self._hang_trigger_path: Optional[str] = None
        # Set by whichever _execute_to_injection_point_* branch ran, read
        # once by _stamp_target_core when the result is built.
        self._last_actual_pc: Optional[int] = None
        self._last_target_pc: Optional[int] = None

        # Serial feeder subprocess (for benchmarks that need a serial partner)
        self._serial_feeder: Optional[subprocess.Popen] = None
        self._feeder_cmd: Optional[str] = None

    def _generate_campaign_id(self) -> str:
        """
        Generate unique campaign ID from timestamp and config.

        Returns:
            Campaign ID string (e.g., "quicksort_dmr_20260203_143052_123456").
            When ``campaign_label`` is set in config, it is inserted
            between the benchmark name and the timestamp so paired
            runs (e.g. ruby vs classic) land in
            ``<bench>_<label>_<timestamp>`` directories that downstream
            gate tests can match by prefix.
        """
        from fim.utils.config import make_campaign_id
        return make_campaign_id(self.campaign_spec.benchmark,
                                self.campaign_spec.campaign_label, datetime.now())

    def setup(self) -> None:
        """
        Set up campaign infrastructure.

        Initializes QEMU, GDB, checkpoint manager, PRNG, and fault model.
        Creates output directories and loads golden run data.

        Raises:
            CampaignSetupError: If setup fails.
        """
        # Say so when the campaign is running on keys it did not state
        # itself. observable_outputs in particular decides whether SDC is
        # detectable at all, so a reader of the log should never have to
        # guess where it came from.
        for f in self.campaign_spec.included_files:
            if f.get("keys"):
                self.logger.info("Using included file %s: %s",
                                 f["path"], ", ".join(f["keys"]))

        # The lifecycle surface was validated
        # and normalized by the loader, before anything runs.

        if self._setup_complete:
            self.logger.warning("Setup already complete, skipping")
            return

        self.logger.info("Setting up campaign infrastructure")

        # The Golden (and Checkpoint) this campaign runs against
        # is the one whose Input Record matches its Inputs, on every entry
        # point. Refused here, before anything starts.
        self._bind_golden()

        # Validate simulator_backend at the campaign layer.
        # This does NOT yet replace the QEMU-direct setup below; it only ensures
        # that simulator_backend: gem5 reaches the gem5 backend's setup() (via
        # the dispatcher) rather than silently running QEMU. Full polymorphism
        # arrives when QEMUSimulatorController.setup() absorbs the QEMU init
        # below.
        backend = self.campaign_spec.backend

        # Multicore QEMU is allowed but is NOT bit-exact
        # reproducible. QEMU's deterministic record/replay is
        # single-vCPU only, and under SMP it runs single-threaded
        # round-robin TCG whose interleaving is not guaranteed
        # reproducible across runs. Surface this loudly - a user
        # running a multicore campaign must know the seed does not
        # pin the result the way it does single-core. Config
        # validation already forced breakpoint mode (icount rejected).
        num_cores = self.campaign_spec.num_cores
        if backend == 'qemu' and isinstance(num_cores, int) and num_cores > 1:
            self.logger.warning(
                "QEMU multicore campaign (num_cores=%d): bit-exact "
                "seed replay is UNAVAILABLE under SMP. QEMU "
                "record/replay is single-vCPU only and SMP "
                "round-robin interleaving is not guaranteed "
                "reproducible. Results are per-hart SEU observations, "
                "not deterministically replayable runs. For "
                "reproducible campaigns use num_cores=1, or use "
                "simulator_backend: gem5-ruby for deterministic "
                "multicore coherence injection.",
                num_cores,
            )

        if backend != 'qemu':
            from fim.core import create_simulator_controller
            # The injection clock of a backend without the icount plugin is
            # timer, derived by the loader; a stated icount
            # was refused there.
            # Initialise PRNG / fault model / output dir - they're backend-agnostic
            # and needed for the faultlist + result writing.
            self._create_output_directory()
            self.prng = SeededPRNG(seed=self.campaign_spec.seed)
            self.fault_model = self._create_fault_model()
            self.elf_path = self._resolve_elf_path()
            self._refuse_unsupported_targets()
            # The SDC state.json writer; the QEMU path builds it further down.
            self.injection_file_writer = InjectionFileWriter(
                self.output_dir, self.results_plan)
            self._sim_controller = create_simulator_controller(self.config)
            # Point the simulator controller at the
            # campaign-specific output dir so per-injection artefacts
            # (injection_NNNN/injection_report.json, state_dump.json) land
            # alongside the campaign CSV instead of in the parent
            # results/ dir where they accumulate as orphans and get
            # silently lost between campaigns.
            # The controller loads this ELF itself. golden_dir is
            # the Golden this run is bound to (a Run Fact). elf_path is the
            # ELF this campaign resolved: the loaded config holds elf_path,
            # None by default, and without it gem5 would start with an
            # empty --cmd.
            from fim.core.configuration.frozen import with_changes
            sim_config = with_changes(self.config, output_dir=self.output_dir,
                                      golden_dir=self._golden_dir(),
                                      elf_path=self.elf_path)
            # Before setup: a refused campaign must not acquire anything
            # (a hardware station lock, a board connection).
            self._check_instruction_budget()
            self._sim_controller.setup(sim_config)
            self._check_simulator(getattr(self._sim_controller, "simulator", None))
            self._check_platform_budget(getattr(self._sim_controller, "launch", None))
            # What runs, for provenance: the package, and the machine gem5
            # builds with who chose each part of it, as the
            # QEMU path records its machine and CPU.
            _launch = getattr(self._sim_controller, "launch", None)
            if _launch is not None:
                from fim.core.gem5_launch import machine_record
                _gsim = self._sim_controller.simulator
                self.resolved_simulator = {
                    'simulator': f"{_gsim.name}@{_gsim.version}" if _gsim is not None else None,
                    'form': _gsim.form if _gsim is not None else None,
                    'image': _launch.docker_image,
                }
                if isinstance(getattr(_gsim, 'prebuilt', None), str):
                    self.resolved_simulator['image_prebuilt'] = _gsim.prebuilt
                self.resolved_simulator.update(machine_record(_launch, self.config))
            # A controller that identifies its own runtime (OVP: package,
            # driver hash, model, variant, host runtime hashes; never the
            # licence) records that, as the QEMU path records its machine.
            _identity = getattr(self._sim_controller, "identity", None)
            if _launch is None and isinstance(_identity, dict) and _identity:
                self.resolved_simulator = dict(_identity)
            # Harvest fim_init / total_instructions from the
            # golden run's trace.json (written by the gem5 producer after
            # FIMController's PC probe snapshots committedInsts). Without
            # this call, self.fim_init_icount / self.total_instructions
            # stay at 0 and _select_injection_point falls through to the
            # arbitrary 100k ceiling, missing the workload's actual
            # computation window.
            self._load_instruction_counts()
            try:
                self.elf_parser = ELFParser(self.elf_path)
                self.logger.debug("ELF parser initialised (gem5 backend)")
            except ELFParserError as e:
                self.logger.warning(f"ELF parser init failed: {e}")
                self.elf_parser = None
            # A replay backend (OVP) runs the lifecycle
            # hooks as QEMU's sequential path does; gem5's staged loop is left
            # as it was. The hooks only: a coprocess has no PTY to feed here and
            # is not validated on this loop, so it is named once and never
            # started (the fleet rule: loud, then ignored).
            if _replay_backend(self._sim_controller):
                spec = hook_spec(self.config)
                if (not self.run_context.lifecycle_off
                        and ("coprocess" in spec.stated or spec.feeder_cmd)):
                    self.logger.warning(
                        "lifecycle key coprocess is IGNORED on the %s backend: "
                        "its replay loop runs the hooks only (no serial PTY); "
                        "nothing is started", backend)
                self.lifecycle = _lifecycle.LifecycleManager(
                    _lifecycle_for_replay(spec, self.run_context.lifecycle_off),
                    self.output_dir, self.logger)
            self._setup_complete = True
            self.logger.info(
                "Campaign setup delegated to %s backend (output_dir=%s, "
                "fim_init_icount=%d, total_instructions=%d)",
                backend, self.output_dir,
                self.fim_init_icount, self.total_instructions,
            )
            return

        try:
            # Resolve ELF path
            self.elf_path = self._resolve_elf_path()
            self._refuse_unsupported_targets()

            # Early ELF parser: the checkpoint block below needs symbol
            # resolution BEFORE the QEMU controller is constructed (the
            # qcow2/work-copy decision feeds its -drive args).
            try:
                self.elf_parser = ELFParser(self.elf_path)
                self.logger.debug("ELF parser initialized (early)")
            except ELFParserError as e:
                self.logger.warning(f"ELF parser initialization failed: {e}")
                self.elf_parser = None

            # Create output directory
            self._create_output_directory()
            # lifecycle manager binds to the (now existing) output dir
            _hooks = hook_spec(self.config)
            self.lifecycle = _lifecycle.LifecycleManager(
                _hooks.off() if self.run_context.lifecycle_off else _hooks,
                self.output_dir, self.logger)

            # Checkpoint family. Parse+validate the
            # block, then REFUSE a stale snapshot (sealed to the ELF sha).
            self._ckpt = None
            if self.campaign_spec.checkpoint_stated:
                from fim.core.checkpoint_policy import (
                    parse_checkpoint_config, CheckpointConfigError)
                try:
                    self._ckpt = parse_checkpoint_config(
                        self.config, self.elf_parser, self.logger)
                    if self._ckpt:
                        # The Checkpoint Record was checked by _bind_golden.
                        _gdir = self._snapshot_dir()
                        self.run_context.ckpt_restore_name = self._ckpt['anchor_label']
                        # loadvm reads the INTERNAL snapshot table, which
                        # lives in the base file: a -snapshot overlay starts
                        # empty and loadvm silently fails. Work on a per-campaign WRITABLE copy
                        # instead, via the existing _worker_qcow2 mechanism.
                        import atexit as _ax
                        import shutil as _sh
                        import tempfile as _tf
                        _src = os.path.join(_gdir, 'snapshot.qcow2')
                        # One copy per campaign PROCESS. Fleet jobs of the
                        # same campaign share output_dir, and a single
                        # work_snapshot.qcow2 there would be truncated by the next
                        # job's copyfile while another QEMU has it open
                        # read-write. Removed when this process exits.
                        _wdir = _tf.mkdtemp(prefix='.ckpt-work-', dir=self.output_dir)
                        _ax.register(_sh.rmtree, _wdir, True)
                        _work = os.path.join(_wdir, 'work_snapshot.qcow2')
                        _sh.copyfile(_src, _work)
                        self.run_context.worker_qcow2 = os.path.abspath(_work)
                        self.logger.info(
                            "checkpoint: restoring '%s' per injection from "
                            "work copy %s (hardware breakpoints active)",
                            self._ckpt['anchor_label'], _work)
                        self.run_context.coprocess_recycle_every = int(
                            self._ckpt.get('recycle_every', 0) or 0)
                        self.lifecycle.recycle_every = self.run_context.coprocess_recycle_every
                        if self.lifecycle.spec.coprocess_campaign:
                            # Warm pair: opportunistic QEMU reuse. NOTE
                            # fim_exit terminates the QEMU process (test
                            # device), so a COMPLETED injection forces a
                            # fresh QEMU next time; reuse pays off on
                            # non-completing runs, and the big win (no
                            # pybullet reboot) comes from the persistent
                            # coprocess either way.
                            self.logger.info(
                                "checkpoint+coprocess: persistent feeder + "
                                "fresh QEMU + loadvm per injection")
                except CheckpointConfigError as e:
                    raise CampaignSetupError(str(e))


            self.logger.debug(f"ELF path: {self.elf_path}")

            # Which QEMU and GDB: the Simulator Machine Binding, one rule shared with the golden and the Records:
            # qemu_path, else the `simulator:` package (binary + form +
            # image/env), else the toolchain profile for the ELF's arch,
            # else the machine default. A stale profile is only reported
            # when it supplied a binary.
            from fim.core.machine_binding import qemu_binding

            self._qemu_docker_image = None
            self._qemu_docker_env: Dict[str, str] = {}
            self._qemu_icount_plugin_override = None
            self._qemu_objdump_override = None
            self._plugin_features: set = set()
            self._qemu_sim_package = False
            self._qemu_sim = None
            _qsim = None
            if not self.campaign_spec.qemu_path:
                try:
                    from fim import __version__ as _core_version
                    from fim.core.simulator_manifest import resolve_simulator
                    _qsim = resolve_simulator(self.config, _core_version)
                except Exception as e:
                    # A pinned simulator that does not resolve must stop the
                    # campaign. Falling through to toolchains.json ran the
                    # campaign on whatever QEMU the host had, and nothing in
                    # the results said so.
                    if self.campaign_spec.simulator:
                        raise CampaignSetupError(
                            f"simulator {self.campaign_spec.simulator!r} could not "
                            f"be resolved: {e}") from e
                    _qsim = None
            # A pinned package that does not declare QEMU cannot run this
            # campaign; reading its name sent such runs to another QEMU.
            if _qsim is not None and not _qsim.drives("qemu"):
                raise CampaignSetupError(
                    f"simulator {_qsim.name}@{_qsim.version} declares backends "
                    f"{_qsim.backends or '(none)'} in its manifest, not qemu, and this "
                    f"campaign runs on QEMU. Pin a QEMU package, or add qemu to the "
                    f"package's backends: if it is one.")
            # The board may need named fixes in its QEMU (board.yaml
            # emulation.requires_qemu_patches); a package says which it
            # carries. Stop here rather than on a boot that fails silently.
            try:
                _patch_note = _board.check_qemu_patches(
                    self.config, _qsim.raw if (_qsim is not None and _qsim.drives("qemu")) else None)
            except ValueError as e:
                raise CampaignSetupError(str(e)) from e
            if _patch_note:
                self.logger.warning(_patch_note)
            _qemu_pkg = _qsim if (_qsim is not None and _qsim.drives("qemu")) else None
            try:
                _binding = qemu_binding(self.config, self.elf_path, _qemu_pkg)
            except Exception as e:
                raise CampaignSetupError(
                    f"simulator {_qsim.name} has no QEMU binary for this "
                    f"campaign's arch: {e}") from e
            if _binding.warning:
                self.logger.warning("toolchain lookup for qemu_path/gdb_path: %s",
                                    _binding.warning)
            # The package's gdb is used in both forms, meaning different
            # things: a host path natively, a path inside the image under
            # docker, where GDBController runs it in a container.
            qemu_path, gdb_path = _binding.binary, _binding.gdb
            if _qemu_pkg is not None:
                if _qsim.plugins.get("icount_breakpoint"):
                    self._qemu_icount_plugin_override = _qsim.plugins["icount_breakpoint"]
                self._qemu_sim_package = True
                self._qemu_sim = _qemu_pkg
                self._qemu_sim_archs = _qsim.archs
                # What the bundled plugin understands. An older one
                # ignores an argument it does not know without saying
                # so, so a feature has to be declared to be used.
                self._plugin_features = self._package_plugin_features(_qsim)
                if "stop_witness" not in self._plugin_features:
                    self.logger.warning(
                        "simulator package's icount plugin has no stop_witness: "
                        "a trigger stop that lands past its instruction cannot "
                        "be detected with this build")
                # target_registers: auto disassembles the ELF; the
                # package ships the cross-target objdump.
                _tools = (_qsim.raw.get("runtime") or {}).get(_qsim.form) or {}
                self._qemu_objdump_override = (_tools.get("tools") or {}).get("objdump")
                if _qsim.form == "docker":
                    self._qemu_docker_image, self._qemu_docker_env = _qsim.image, _qsim.env
                else:
                    from fim.core.machine_binding import apply_package_env
                    apply_package_env(_qsim.env)
                self.logger.info("simulator %s@%s (%s form): campaign binary=%s",
                                  _qsim.name, _qsim.version, _qsim.form, qemu_path)

            # What actually runs, for provenance: config['qemu_path'] is
            # empty whenever a simulator: pin or the toolchain profile
            # supplied the binary.
            self.resolved_simulator = {
                'simulator': (f"{_qsim.name}@{_qsim.version}"
                              if _qsim is not None else None),
                'form': _qsim.form if _qsim is not None else None,
                'image': self._qemu_docker_image,
                'qemu_path': qemu_path,
                'gdb_path': gdb_path,
                'icount_plugin': self._qemu_icount_plugin_override,
            }
            # The registry reference the image was downloaded by (pinned by
            # digest), when it was not built on this machine.
            if isinstance(getattr(_qsim, 'prebuilt', None), str):
                self.resolved_simulator['image_prebuilt'] = _qsim.prebuilt

            # Look for golden qcow2 snapshot file for checkpoint support
            benchmark = self.campaign_spec.benchmark
            snapshot_file = None
            snapshot_mode = False
            golden_qcow2 = os.path.join(self._snapshot_dir(), "snapshot.qcow2")

            # Use golden qcow2 directly with -snapshot mode (read-only)
            if self.run_context.worker_qcow2:
                snapshot_file = self.run_context.worker_qcow2
                self.logger.info(f"Using WRITABLE work qcow2 (checkpoint/worker): {snapshot_file}")
            elif os.path.isfile(golden_qcow2):
                snapshot_file = os.path.abspath(golden_qcow2)
                snapshot_mode = True  # -snapshot flag: QEMU won't modify the file
                self.logger.info(f"Using golden snapshot (read-only): {golden_qcow2}")
            else:
                self.logger.debug(f"No golden qcow2 at {golden_qcow2}, running without snapshots")

            # Determine plugin path for icount mode
            # Discovery: <qemu_dir>/plugins/ > fim/plugins/ > system locations
            plugin_path = None
            plugin_args = None
            injection_mode = self.clock.injection_mode
            if injection_mode == "icount":
                if self._qemu_docker_image and self._qemu_icount_plugin_override:
                    # The manifest already gave us the plugin's path INSIDE
                    # the image; that path does not exist on this host, so
                    # the os.path.isfile discovery below would always miss
                    # it and wrongly abort a perfectly runnable campaign.
                    plugin_path = self._qemu_icount_plugin_override
                    self.logger.info(f"Found icount plugin (in image): {plugin_path}")
                else:
                    plugin_path = self._find_icount_plugin(qemu_path)

                if not plugin_path:
                    raise CampaignSetupError(
                        "Icount mode requires icount_breakpoint plugin. "
                        f"Expected at: {os.path.dirname(qemu_path)}/plugins/libicount_breakpoint.so"
                    )

                # plugin_args will be set per-injection in _start_qemu_for_injection
                # Just set plugin_path here, args are dynamic (target instruction changes)
            elif injection_mode == "breakpoint":
                # Optional here: a large hit instance is counted by the
                # plugin (see _start_qemu_for_injection); without it gdb's
                # ignore count does the job, just slowly for a hot PC. In
                # the docker form the plugin is at the manifest's path
                # INSIDE the image, which the host-side search cannot see;
                # skipping it there left gdb counting hundreds of thousands
                # of hits one stop at a time, and the injection timed out.
                if self._qemu_docker_image:
                    self._pc_trigger_plugin = self._qemu_icount_plugin_override
                    if self._pc_trigger_plugin:
                        self.logger.info(
                            f"Found icount plugin (in image): {self._pc_trigger_plugin}")
                else:
                    self._pc_trigger_plugin = self._find_icount_plugin(qemu_path)

            # The machine and CPU: the ELF's arch, then what the package's
            # build implements, then a stated qemu_cpu/qemu_machine (the
            # QEMU View; the golden uses the same chain).
            from fim.core.qemu_launch import default_machine_cpu, qemu_launch
            try:
                from fim.utils.elf_parser import detect_elf_arch
                _elf_arch = detect_elf_arch(self.elf_path)
            except Exception:
                _elf_arch = {}
            self._arch_name, default_machine, default_cpu = default_machine_cpu(
                _elf_arch, getattr(self, "_qemu_sim_archs", None))
            self._qemu_view = qemu_launch(self.config, default_machine, default_cpu)
            # The CPU the board (or the campaign) asks for must be one the
            # pinned package provides. A firmware boot passes
            # no -cpu.
            if self._qemu_sim is not None and not self.campaign_spec.firmware_path:
                from fim.core.qemu_launch import cpu_origin
                from fim.core.simulator_manifest import SimulatorManifestError, check_cpu
                try:
                    check_cpu(self._qemu_sim, self._arch_name, self._qemu_view.cpu,
                              cpu_origin(self.config),
                              self.campaign_spec.template_simulator)
                except SimulatorManifestError as e:
                    raise CampaignSetupError(str(e)) from e
            # What booted, for provenance: the machine and the CPU, and who
            # asked for the CPU. A firmware boot passes no
            # -cpu; the machine's own CPUs run.
            from fim.core.qemu_launch import cpu_origin as _cpu_origin
            self.resolved_simulator.update(
                machine=self._qemu_view.machine,
                cpu=(None if self.campaign_spec.firmware_path else self._qemu_view.cpu),
                cpu_from=("the machine (firmware boot)" if self.campaign_spec.firmware_path
                          else _cpu_origin(self.config)))

            # Closed-loop port allocation for parallel safety. A distributed
            # worker (FIM_WORKER_INDEX set) or a config that opts in with
            # gdb_port: 0 gets OS-assigned free loopback ports here, written
            # back into self.config so BOTH the QEMU controller and the GDB
            # controller below read the same resolved port. Unlike a
            # base-plus-worker-index port allocation,
            # the kernel never hands the same ephemeral port to two callers,
            # so N workers -- across any number of users on the host -- never
            # collide, and a stale QEMU holding 1234 cannot wedge a new run.
            # The single-process student path (gdb_port: 1234, no
            # worker env) keeps its fixed ports unchanged.
            from fim.core.qemu_controller import alloc_free_port_pair
            # The ports are Run Facts: the stated ones, those a parallel
            # worker was handed (run.gdb_port), or ones the kernel allocated.
            from fim.core.configuration.run_context import in_parallel_worker
            _parallel_ctx = in_parallel_worker()
            if self.run_context.gdb_port is None:
                self.run_context.gdb_port = self.campaign_spec.gdb_port
            if self.run_context.qmp_port is None:
                self.run_context.qmp_port = self.campaign_spec.qmp_port
            if (_parallel_ctx or self.run_context.gdb_port == 0
                    or self.run_context.qmp_port == 0):
                self.run_context.fresh_ports_per_launch = True
            if self.run_context.fresh_ports_per_launch:
                (self.run_context.gdb_port,
                 self.run_context.qmp_port) = alloc_free_port_pair()

            # Initialize QEMU controller
            self.logger.info(
                "Initializing QEMU controller (gdb_port=%s qmp_port=%s)",
                self.run_context.gdb_port, self.run_context.qmp_port,
            )
            self.qemu = QEMUController(
                elf_path=self.elf_path,
                qemu_binary=qemu_path,
                gdb_port=self.run_context.gdb_port,
                qmp_port=self.run_context.qmp_port,
                snapshot_file=snapshot_file,
                snapshot_mode=snapshot_mode,
                plugin_path=plugin_path,
                plugin_args=plugin_args,
                # The image ID the plugin's features were read from, so
                # the image that runs is the one that was asked; the tag
                # stays in resolved_simulator for provenance.
                docker_image=self._qemu_launch_image(),
                docker_env=self._qemu_docker_env,
                **self._qemu_view.controller_kwargs(),
            )

            # Initialize GDB controller
            self.logger.info("Initializing GDB controller")
            # An explicit config-declared xlen (32 or 64)
            # overrides the arch-derived default so a hart running in an
            # RV32 context is treated as 32-bit by the register path.
            self.gdb = GDBController(
                gdb_binary=gdb_path,
                host="127.0.0.1",
                port=self.run_context.gdb_port,
                arch=self._arch_name,
                xlen=self.campaign_spec.xlen,
                # A machine with several clusters (board.yaml cpu.clusters)
                # needs async MI + schedule-multiple plus polled stop
                # detection (see GDBController).
                firmware_boot=_board.multi_cluster(self.config),
                # Same package, same form: under docker the gdb that runs
                # is the image's own, so a campaign needs nothing installed
                # on this host either.
                docker_image=self._qemu_launch_image(),
                docker_mounts=[self.elf_path],
            )

            # Initialize checkpoint manager
            benchmark = self.campaign_spec.benchmark
            # The published Checkpoint holds the snapshot and its metadata;
            # without one, the Golden's own checkpoints/ (no Checkpoint
            # Setting, so nothing is restored from it).
            ckpt_dir = self.run_context.checkpoint_dir or os.path.join(
                self._golden_dir(), "checkpoints")
            self.checkpoint_mgr = CheckpointManager(
                qemu=self.qemu,
                benchmark_name=benchmark,
                checkpoint_dir=ckpt_dir,
            )

            # Initialize PRNG with configured seed
            seed = self.campaign_spec.seed
            self.logger.info(f"Initializing PRNG with seed: {seed}")
            self.prng = SeededPRNG(seed=seed)

            # Initialize fault model
            self.fault_model = self._create_fault_model()
            self.logger.info(f"Fault model: {self.campaign_spec.fault_model}")

            # ELF parser already initialized early (checkpoint block needs it)
            if getattr(self, 'elf_parser', None) is None:
                try:
                    self.elf_parser = ELFParser(self.elf_path)
                    self.logger.debug("ELF parser initialized")
                except ELFParserError as e:
                    self.logger.warning(f"ELF parser initialization failed: {e}")
                    self.elf_parser = None

            # Initialize InjectionFileWriter with results configuration
            self.injection_file_writer = InjectionFileWriter(
                self.output_dir,
                self.results_plan
            )
            self.logger.debug("InjectionFileWriter initialized")

            # Load instruction counts from golden run (for icount mode)
            self._load_instruction_counts()

            self._setup_complete = True
            self.logger.info("Campaign setup complete")

        except Exception as e:
            self.logger.error(f"Campaign setup failed: {e}", exc_info=True)
            raise CampaignSetupError(f"Setup failed: {e}")

    def _refuse_unsupported_targets(self) -> None:
        """Called by setup() once the ELF is known, before anything starts:
        raise CampaignSetupError for a target this backend cannot inject on
        the ELF's architecture."""

    def _resolve_elf_path(self) -> str:
        """
        Resolve ELF binary path from config or defaults.

        Returns:
            Absolute path to ELF file.

        Raises:
            CampaignSetupError: If ELF file not found.
        """
        elf_path = self.campaign_spec.elf_path

        if elf_path is None:
            # hfim-sdk's build.sh -- the only build path a template ships --
            # writes benchmarks/<name>/build/<name>_<arch>[_gem5].elf. The
            # bare build/<name>/bin/<name>.elf shape is an older layout,
            # kept for a caller whose ELF is already laid out that way.
            # Both under the repository root the Resolver found from the
            # campaign file, not the working directory.
            benchmark = self.campaign_spec.benchmark
            root = getattr(self.config, "root", "") or os.getcwd()
            legacy = os.path.join(root, "build", benchmark, "bin", f"{benchmark}.elf")
            sdk_dir = os.path.join(root, "benchmarks", benchmark, "build")
            sdk_hits = sorted(glob.glob(os.path.join(sdk_dir, f"{benchmark}_*.elf"))) \
                if os.path.isdir(sdk_dir) else []
            from fim.utils.config import pick_benchmark_elf
            picked = pick_benchmark_elf(
                benchmark, sdk_hits, self.campaign_spec.arch,
                self.campaign_spec.simulator_backend)
            elf_path = legacy if os.path.isfile(legacy) else (picked or legacy)

        elf_path = os.path.abspath(elf_path)

        if not os.path.isfile(elf_path):
            raise CampaignSetupError(
                f"ELF file not found: {elf_path}\n"
                f"Build it first: hfim-sdk/build.sh benchmarks/{self.campaign_spec.benchmark}")

        return elf_path

    def _load_instruction_counts(self) -> None:
        """
        Load instruction counts from golden trace.json for icount mode.
        Skipped if already populated (parallel workers inherit from main campaign).

        Reads total_instructions and fim_init_icount from the golden run's
        trace.json file. These values define the injection window for icount mode.

        Raises:
            CampaignSetupError: If icount mode is configured but trace.json is missing
                               or doesn't contain instruction count data.
        """
        import json

        # Skip if already populated by parallel worker (inherited from main campaign)
        if self.total_instructions > 0:
            self.logger.debug("Instruction counts already populated, skipping trace.json load")
            self._resolve_auto_timeout()
            self._resolve_hang_icount()
            return

        benchmark = self.campaign_spec.benchmark
        golden_dir = self._golden_dir()
        trace_path = os.path.join(golden_dir, "trace.json")

        if not os.path.isfile(trace_path):
            injection_mode = self.clock.injection_mode
            if injection_mode == "icount":
                raise CampaignSetupError(
                    f"Icount mode requires golden run data. "
                    f"trace.json not found at {trace_path}. "
                    f"Run golden run first: ./fim/scripts/fim.sh golden {benchmark}"
                )
            else:
                self.logger.debug(f"trace.json not found at {trace_path}, skipping instruction count load")
                self._resolve_auto_timeout()
                self._resolve_hang_icount()
                return

        try:
            with open(trace_path, 'r') as f:
                trace_data = json.load(f)

            self.total_instructions = trace_data.get('total_instructions', 0)
            self.fim_init_icount = trace_data.get('fim_init_icount', 0)
            # Several OVP harts: each hart's own window.
            self.golden_harts = trace_data.get('harts')
            # Kernel-exit instruction count, distinct from
            # total_instructions (the injection-window upper bound).
            # None when the exit probe didn't fire OR when reading an
            # older trace.json that predates this field.
            self.fim_exit_icount = trace_data.get('fim_exit_icount')
            self.golden_execution_time = trace_data.get('golden_execution_time')
            # Breakpoint-mode per-PC hit histogram: {pc_int: trip_count}
            # over [fim_init, fim_exit). A single global trip count over-counts
            # outer-loop PCs and under-counts inner-loop PCs, so K is drawn from
            # the SPECIFIC drawn PC's count. The plugin emits hex-string keys;
            # normalise to int. Absent in older/non-instrumented traces -> {},
            # and K degrades to first-hit (the default).
            self.cpu_harts = trace_data.get('cpu_harts')
            # Why a golden that should hold the map does not (OVP:
            # cpu_harts_unread); absent otherwise.
            self.cpu_harts_unread = trace_data.get('cpu_harts_unread')
            self.golden_rtl = trace_data.get('rtl')
            raw_hits = trace_data.get('window_hits', {}) or {}
            self.window_hits = {}
            for k, v in raw_hits.items():
                try:
                    pc = int(k, 16) if isinstance(k, str) else int(k)
                    self.window_hits[pc] = int(v)
                except (TypeError, ValueError):
                    continue
            # Scalar fallback: an older producer may have written a flat
            # window_hit_count instead of the histogram. Keep the max over the
            # histogram as a coarse aggregate for any consumer still reading it.
            legacy_scalar = int(trace_data.get('window_hit_count', 0) or 0)
            self.window_hit_count = (
                max(self.window_hits.values()) if self.window_hits
                else legacy_scalar
            )
            # trace.json's checkpoint_dir would
            # be the right field to feed into the inject path, BUT
            # running with --checkpoint-restore=1 on the regenerated
            # checkpoint causes gem5 to segfault mid-simulation
            # (tick 119417000 on fibonacci). Without checkpoint restore,
            # gem5 runs the WHOLE workload from start including
            # libc init - slower but produces valid SDC/crash outcomes
            # via UART comparison. checkpoint_dir is therefore left unset
            # and the slower working path is used.

            self.logger.info(
                f"Loaded instruction counts: total={self.total_instructions}, "
                f"fim_init={self.fim_init_icount}"
                + (f", exec_time={self.golden_execution_time:.3f}s" if self.golden_execution_time else "")
            )

            # Validate for icount mode
            injection_mode = self.clock.injection_mode
            if injection_mode == "icount":
                if self.total_instructions == 0:
                    raise CampaignSetupError(
                        f"Icount mode requires non-zero total_instructions. "
                        f"Re-run golden run with icount plugin enabled."
                    )
                # The golden's counts sum every vCPU; the plugin compares an
                # injection point with one vCPU's own count. num_cores above 1
                # is refused at load, but qemu_args or the machine can add
                # vCPUs too. A golden that does not say is not judged.
                vcpus = trace_data.get('num_vcpus')
                if isinstance(vcpus, int) and vcpus > 1:
                    raise CampaignSetupError(
                        f"injection_mode: icount needs a machine with one CPU, and QEMU ran "
                        f"the golden with {vcpus} vCPUs: its instruction counts are the sum "
                        f"of all of them, and no hart reaches such a count at that point. "
                        f"Remove the extra CPUs (-smp in qemu_args, or the machine's own), or "
                        f"state num_cores: {vcpus} and injection_mode: breakpoint."
                    )
                if self.fim_init_icount >= self.total_instructions:
                    raise CampaignSetupError(
                        f"Invalid instruction counts: fim_init_icount ({self.fim_init_icount}) "
                        f">= total_instructions ({self.total_instructions}). "
                        f"Re-run golden run to regenerate trace.json."
                    )

            # Now that golden_execution_time is known, resolve a `timeout: auto`
            # config into a concrete wall-clock cap derived from the golden run.
            self._resolve_auto_timeout()
            # And resolve the icount hang cutoff (factor x total_instructions).
            self._resolve_hang_icount()

        except json.JSONDecodeError as e:
            raise CampaignSetupError(f"Failed to parse trace.json: {e}")
        except CampaignSetupError:
            raise
        except Exception as e:
            raise CampaignSetupError(f"Failed to load instruction counts: {e}")

    def _check_platform_budget(self, launch) -> None:
        """Refuse a hang_icount_factor a full-system gem5 platform cannot
        enforce (Gem5Launch.enforces_instruction_budget): its package
        predates --max-insts, so the runs would go on without the cutoff
        the campaign asked for. The SE scripts take no budget and run
        without it, as before."""
        platform = getattr(launch, "gem5_platform", "") or ""
        if (not platform or self.clock.hang_icount_factor is None
                or getattr(launch, "enforces_instruction_budget", False) is True):
            return
        package = getattr(getattr(self._sim_controller, "simulator", None), "version", None)
        raise CampaignSetupError(
            f"hang_icount_factor: {self.clock.hang_icount_factor}: gem5_platform "
            f"{platform!r} on hfim-sim-gem5 {package or '(unknown)'} cannot stop a "
            f"run at an instruction budget "
            f"(hfim-sim-gem5 23.5.0 or newer can); pin a newer package or remove "
            f"hang_icount_factor")

    def _resolve_hang_icount(self) -> None:
        """Resolve hang_icount_factor into an absolute instruction-count cutoff.

        Matches SOFIA's hang detection. No-op unless config['hang_icount_factor']
        is set. When set:
            self._hang_icount = round(factor * total_instructions)
        This is the icount-deterministic analogue of SOFIA's Hang
        (FIM_HANG_THRESHOLD=0.5 -> 1.5x golden_icount). It is backend-agnostic
        as a SEMANTIC; resolution differs per backend at the point of use:
          - QEMU: armed as the icount plugin's hang_icount arg (absolute, then
            made checkpoint-relative in _start_qemu_for_injection like
            target_icount). Requires injection_mode == icount (config validation
            enforces this).
          - gem5: --max-insts on a full-system platform whose package takes
            it (Gem5Launch.enforces_instruction_budget); SE and Ruby take
            none. A backend that cannot enforce it is refused before setup
            (_check_instruction_budget), an old platform package after it
            (_check_platform_budget).
        Requires a known golden total_instructions; if it is 0 (golden never
        recorded an icount, e.g. timer mode on QEMU) the factor cannot be
        resolved and we warn + leave the cutoff disabled rather than guess.
        """
        factor = self.clock.hang_icount_factor
        if factor is None:
            return
        total = self.total_instructions
        cutoff = self.clock.hang_cutoff(total)
        if cutoff is None:
            self.logger.warning(
                "hang_icount_factor=%s set but golden total_instructions is "
                "unknown (0); icount hang-cutoff disabled. (icount mode + a "
                "golden run with the icount plugin are required.)",
                factor,
            )
            self._hang_icount = None
            return
        # The budget the runs get, not only the factor: a cutoff that
        # rounds below one instruction is no cutoff at all (gem5 reads
        # --max-insts=0 as none, and the launch leaves it out).
        if cutoff < 1:
            raise CampaignSetupError(
                f"hang_icount_factor: {factor} x the golden's {total} instructions "
                f"is a budget of {cutoff} instructions; a run needs at least one. "
                f"Raise hang_icount_factor or remove it.")
        self._hang_icount = cutoff
        self.logger.info(
            "hang_icount_factor=%s resolved to hang cutoff %d instructions "
            "(%sx golden %d)",
            factor, self._hang_icount, factor, total,
        )

    # Floor for auto-derived timeouts (seconds); see fim.core.clock_view.
    _AUTO_TIMEOUT_FLOOR_S: float = AUTO_TIMEOUT_FLOOR_S

    def _resolve_auto_timeout(self) -> None:
        """Resolve a `timeout: auto` config into golden_execution_time * factor.

        No-op unless config['timeout'] is the string "auto". When auto:
          timeout = max(_AUTO_TIMEOUT_FLOOR_S, ceil(factor * golden_execution_time))
        Requires golden_execution_time from trace.json; if the golden run never
        recorded it (older trace.json, or checkpoint-continue timing not wired),
        fall back to the floor and warn, so the cap is still defined.
        """
        clock = self.clock
        if not clock.timeout_auto:
            return  # explicit numeric timeout - honor it, no derivation

        factor = clock.timeout_factor
        gold = self.golden_execution_time
        derived, from_golden = clock.auto_timeout(gold)
        if from_golden:
            budget = (f" x {clock.auto_budget:g} for the cycle budget"
                      if clock.auto_budget else "")
            self.logger.info(
                f"timeout=auto resolved to {derived:.0f}s "
                f"({factor}x golden {gold:.3f}s{budget}, floor {clock.timeout_floor:.0f}s)"
            )
        else:
            self.logger.warning(
                "timeout=auto but golden_execution_time is missing from trace.json "
                f"(re-run the golden run to capture it); falling back to floor "
                f"{derived:.0f}s. Cap is defined but not golden-derived."
            )
        self.run_context.timeout_s = float(derived)

    def _default_qemu_path(self) -> str:
        """Get default QEMU path from toolchains.json based on ELF arch.

        detect_elf_arch validates that qemu_path/gdb_path
        exist and are executable, folding a stale-path problem into its
        `error` key. A stale toolchains.json would otherwise silently fall
        through to a bare `qemu-system-riscv64` (relying on $PATH) with
        no signal anything was wrong, and the campaign would then fail deep
        inside a subprocess launch instead of at setup. Log the specific
        problem so it is visible even though the bare-command fallback
        still runs (this method cannot raise without changing every
        caller's contract).
        """
        try:
            from fim.utils.elf_parser import detect_elf_arch
            arch = detect_elf_arch(self.elf_path)
            if arch.get("error"):
                self.logger.warning(
                    "toolchain lookup for qemu_path: %s", arch["error"])
            if arch.get("qemu_path"):
                return arch["qemu_path"]
        except Exception:
            pass
        return "qemu-system-riscv64"

    def _default_gdb_path(self) -> str:
        """Get default GDB path from toolchains.json based on ELF arch.
        See _default_qemu_path's docstring: same stale-path
        visibility fix, same fallback contract."""
        try:
            from fim.utils.elf_parser import detect_elf_arch
            arch = detect_elf_arch(self.elf_path)
            if arch.get("error"):
                self.logger.warning(
                    "toolchain lookup for gdb_path: %s", arch["error"])
            if arch.get("gdb_path"):
                return arch["gdb_path"]
        except Exception:
            pass
        return "gdb-multiarch"

    def _create_fault_model(self) -> FaultModel:
        """
        Create fault model instance based on config.

        Returns:
            FaultModel instance.

        Raises:
            CampaignSetupError: If fault model type is invalid.
        """
        fault_model_type = self.campaign_spec.fault_model

        if fault_model_type == 'single_bit_flip':
            return SingleBitFlip(prng=self.prng)
        elif fault_model_type == 'stuck_at_0':
            return StuckAt(stuck_at_type=StuckAtType.STUCK_AT_0, prng=self.prng)
        elif fault_model_type == 'stuck_at_1':
            return StuckAt(stuck_at_type=StuckAtType.STUCK_AT_1, prng=self.prng)
        else:
            raise CampaignSetupError(f"Unknown fault model: {fault_model_type}")

    def _create_output_directory(self) -> None:
        """Create output directory for campaign results."""
        # Parallel workers share the parent campaign's output dir
        if hasattr(self, '_shared_output_dir') and self._shared_output_dir:
            self.output_dir = self._shared_output_dir
            Path(self.output_dir).mkdir(parents=True, exist_ok=True)
            self.logger.debug(f"Worker using shared output dir: {self.output_dir}")
            return
        output_dir = self.results_plan.campaign_dir(self.campaign_id)
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        self.output_dir = output_dir
        self.logger.info(f"Output directory: {output_dir}")

    def _get_faultlist_builder(self):
        """Lazily construct the FaultlistBuilder collaborator.

        Import is deferred (not at module level) because
        fim.campaigns.faultlist_builder imports CampaignSetupError/
        FaultSpec FROM this module - a module-level import here would be
        circular. Built lazily (not in __init__) so it always sees the
        live self.window_hits/self.output_dir/self.campaign_id that
        setup() populates after __init__ runs, matching the pre-
        extraction code's direct self.* reads inside these methods.
        Cached on first use so repeated calls (e.g. from run()'s retry
        path) don't rebuild it.
        """
        if getattr(self, '_faultlist_builder', None) is None:
            from fim.campaigns.faultlist_builder import FaultlistBuilder
            self._faultlist_builder = FaultlistBuilder(
                campaign=self,
                select_point=self._select_injection_point,
                select_target=self._select_injection_target,
                backend_bit_width_cap=self._backend_bit_width_cap,
            )
        return self._faultlist_builder

    def _validate_faultspec_target(
        self, index: int, target_type: str, target_name: str
    ) -> None:
        """Reject malformed (target_type, target_name) pairs at faultlist
        build time. See FaultlistBuilder.validate_target for the full
        docstring (moved there; kept here as a thin delegator because
        tests and fim/scripts/run_campaign.py call this private name
        directly, not just through build_faultlist()).
        """
        self._get_faultlist_builder().validate_target(index, target_type, target_name)

    def build_faultlist(self) -> List[FaultSpec]:
        """Produce the campaign faultlist: load a pre-generated CSV when
        `faultlist_csv` is set, else draw from the seeded PRNG. See
        FaultlistBuilder.build for the full docstring (moved there; kept
        here as a thin delegator - this is the public name deployed
        run_campaign.py variants and the server's sequential/parallel
        loops call).
        """
        self._warn_pc_exclude_scope()
        self._injection_witnesses()  # surface warnings at setup
        return self._get_faultlist_builder().build()

    def _generate_faultlist(self) -> List[FaultSpec]:
        """Generate complete faultlist via the seeded PRNG. See
        FaultlistBuilder.generate for the full docstring (moved there;
        kept here as a thin delegator - tests call this private name
        directly to bypass the faultlist_csv replay branch in
        build_faultlist()).
        """
        return self._get_faultlist_builder().generate()

    def _load_faultlist_from_csv(self, csv_path: str) -> List[FaultSpec]:
        """Load a pre-generated faultlist from a FIM-native CSV. See
        FaultlistBuilder.load_from_csv for the full docstring (moved
        there; kept here as a thin delegator - tests call this private
        name directly).
        """
        return self._get_faultlist_builder().load_from_csv(csv_path)

    def _bind_golden(self) -> None:
        """Point the campaign at its Golden and Checkpoint."""
        from fim.campaigns.golden_gate import GoldenGateError, bind_golden
        try:
            self.golden_binding = bind_golden(
                self.config_path, self.config, self.logger,
                allow_stale=self.run_context.allow_stale,
                expected_key=self.run_context.expected_golden_key)
        except GoldenGateError as e:
            raise CampaignSetupError(str(e))
        self.run_context.golden_dir = str(self.golden_binding.golden_dir)
        self.run_context.golden_key = self.golden_binding.golden_key
        if self.golden_binding.checkpoint_dir is not None:
            self.run_context.checkpoint_dir = str(self.golden_binding.checkpoint_dir)
        if self.golden_binding.envelope_dir is not None:
            self.run_context.envelope_dir = str(self.golden_binding.envelope_dir)
        self.logger.info("Golden %s: %s", self.golden_binding.golden_key,
                         self.golden_binding.golden_dir)

    def _snapshot_dir(self) -> str:
        """Where the snapshot this campaign restores lives: its published
        Checkpoint, else the Golden directory."""
        return self.run_context.checkpoint_dir or self._golden_dir()

    @property
    def qemu_view(self):
        """The QEMU View this campaign launches with:
        set at setup from the ELF's arch and the package; built from the
        configuration alone for a campaign used without setup."""
        view = self.__dict__.get("_qemu_view")
        if view is None:
            from fim.core.qemu_launch import qemu_launch
            view = self.__dict__["_qemu_view"] = qemu_launch(self.config, "virt", "rv64")
        return view

    @property
    def campaign_spec(self):
        """The campaign View of this campaign's
        configuration, rebuilt if the configuration object is replaced."""
        config = self.__dict__.get("config") or {}
        cached = self.__dict__.get("_campaign_spec")
        if cached is None or cached[0] is not config:
            from fim.campaigns.campaign_view import campaign_spec
            cached = self.__dict__["_campaign_spec"] = (config, campaign_spec(config))
        return cached[1]

    @property
    def results_plan(self):
        """The results View of this campaign's
        configuration, rebuilt if the configuration object is replaced."""
        config = self.__dict__.get("config") or {}
        cached = self.__dict__.get("_results")
        if cached is None or cached[0] is not config:
            from fim.core.results_view import results_spec
            cached = self.__dict__["_results"] = (config, results_spec(config))
        return cached[1]

    @property
    def classification(self):
        """The classification View of this campaign's
        configuration, rebuilt if the configuration object is replaced."""
        config = self.__dict__.get("config") or {}
        cached = self.__dict__.get("_classification")
        if cached is None or cached[0] is not config:
            from fim.core.classifier_view import classifier_spec
            cached = self.__dict__["_classification"] = (config, classifier_spec(config))
        return cached[1]

    @property
    def clock(self):
        """The injection clock View of this campaign's
        configuration, rebuilt if the configuration object is replaced."""
        config = self.__dict__.get("config") or {}
        cached = self.__dict__.get("_clock")
        if cached is None or cached[0] is not config:
            from fim.core.clock_view import injection_clock
            cached = self.__dict__["_clock"] = (config, injection_clock(config))
        return cached[1]

    @property
    def fault_plan(self):
        """The fault plan View of this campaign's
        configuration, rebuilt if the configuration object is replaced."""
        # A campaign built without __init__ (tests do) has no configuration;
        # its plan is the empty one.
        config = self.__dict__.get("config") or {}
        cached = self.__dict__.get("_fault_plan")
        if cached is None or cached[0] is not config:
            from fim.campaigns.fault_plan import fault_plan
            cached = self.__dict__["_fault_plan"] = (config, fault_plan(config))
        return cached[1]

    @property
    def run_context(self) -> RunContext:
        """This run's Run Facts. Created on first use for a campaign built
        without __init__ (tests do)."""
        rc = self.__dict__.get("_run_context")
        if rc is None:
            rc = self.__dict__["_run_context"] = RunContext()
        return rc

    def _check_instruction_budget(self) -> None:
        """Refuse hang_icount_factor on a backend that cannot stop a run at
        an instruction budget, instead of running without the cutoff."""
        factor = self.clock.hang_icount_factor
        ctrl = self._sim_controller
        rule = getattr(type(ctrl), "enforces_instruction_budget_for", None)
        if (factor is None or getattr(ctrl, "enforces_instruction_budget", False)
                or (callable(rule) and rule(self.config) is True)):
            return
        raise CampaignSetupError(
            f"hang_icount_factor: {factor} needs a backend that stops a run at "
            f"an instruction budget (QEMU in icount mode, OVP, a gem5 full-system "
            f"gem5_platform). This "
            f"{self.campaign_spec.backend} campaign would run without the "
            f"cutoff. Remove hang_icount_factor; timeout still bounds every run.")

    def _check_simulator(self, simulator) -> None:
        """Refuse a campaign the resolved simulator package cannot run,
        before any injection. `simulator` is a ResolvedSimulator, or None
        for explicit paths. Every package can run a plain campaign."""

    def _golden_dir(self) -> str:
        """The Golden directory this run uses: its binding (a Run Fact),
        else the golden_dir Setting, else golden/<benchmark>."""
        return self.results_plan.golden_dir_for(self.run_context.golden_dir)

    def _timeout_s(self, default: float = 300) -> float:
        """The per-injection cap in seconds: the one derived from the Golden
        when the Setting says auto, else the Setting."""
        if self.run_context.timeout_s is not None:
            return self.run_context.timeout_s
        return self.clock.timeout_seconds(default)

    def _save_faultlist(self, faultlist: List[FaultSpec],
                        campaign_id: Optional[str] = None) -> None:
        """Save faultlist to JSON file in campaign output directory. See
        FaultlistBuilder.save for the full docstring (moved there; kept
        here as a thin delegator - fim/scripts/run_campaign.py and tests
        call this private name directly).
        """
        self._get_faultlist_builder().save(faultlist, campaign_id)


    def run(self) -> list[InjectionResult]:
        """
        Execute the fault injection campaign.

        Runs the configured number of fault injections, collecting results
        for each injection. Each injection runs in its own QEMU instance
        (hybrid execution model) to ensure clean state after fim_exit().

        Returns:
            List of InjectionResult objects, one per injection.

        Raises:
            CampaignError: If campaign execution fails.
        """
        try:
            # Setup campaign infrastructure (controllers, PRNG, fault model)
            # Note: QEMU/GDB are NOT started here - each injection manages its own
            if not self._setup_complete:
                self.setup()

            # Generate and save faultlist BEFORE executing any injection
            # This enables auditing the injection plan and reproducibility
            # Skip if already generated externally (e.g. by parallel runner)
            if not self.faultlist:
                # Opt-in replay (faultlist_csv) or seed-driven PRNG. The
                # decision lives in build_faultlist() so every execution
                # path shares it.
                self.faultlist = self.build_faultlist()
                self._save_faultlist(self.faultlist)

            # campaign_start hook (failure
            # aborts before injection 1) + campaign coprocess spawn.
            if getattr(self, 'lifecycle', None) is not None:
                try:
                    self.lifecycle.campaign_begin(self._lifecycle_campaign_values())
                except _lifecycle.LifecycleAbort as e:
                    raise CampaignExecutionError(str(e))

            # gem5 campaign path (uses _sim_controller).
            # When simulator_backend != qemu, setup() delegated to the gem5
            # backend and short-circuited the QEMU init. Route the per-injection
            # loop to _run_gem5_campaign() so producers fire after each run.
            if self.campaign_spec.backend != 'qemu':
                # The controller says which loop it needs (phase OVP-register):
                # a replay backend has no gem5 staging, producers or prerun.
                if getattr(self._sim_controller, 'injection_loop', 'staged') == 'replay':
                    return self._run_replay_campaign()
                return self._run_gem5_campaign()

            # Run injections - each handles its own QEMU lifecycle
            num_injections = len(self.faultlist)
            self.logger.info(f"Starting {num_injections} fault injections (hybrid mode)")

            for fault_spec in self.faultlist:
                injection_id = fault_spec.index + 1  # Convert 0-based to 1-based ID

                try:
                    result = self._run_single_injection_from_spec(fault_spec)
                    # INJECTION_END event +
                    # injection_end hook (hook failure marks THIS injection).
                    if getattr(self, 'lifecycle', None) is not None:
                        if not self.lifecycle.injection_finish(
                                injection_id, result.outcome or 'completed'):
                            result.outcome = 'infrastructure_failure'
                            result.error_message = (
                                (result.error_message or '') +
                                ' [hooks.injection_end failed]').strip()
                    self.results.append(result)

                    # Log progress
                    if injection_id % 10 == 0:
                        self.logger.info(f"Progress: {injection_id}/{num_injections}")

                except _lifecycle.LifecycleAbort as e:
                    # One death policy: abort immediately, remaining recorded
                    # as not-run. Never iterate against a dead companion.
                    self.logger.error("lifecycle abort: %s", e)
                    self._cleanup_injection()
                    for rest in self.faultlist:
                        rid = rest.index + 1
                        if rid >= injection_id:
                            r = self._create_error_result(
                                rid, f"not run (campaign aborted: {e})",
                                outcome='infrastructure_failure')
                            self.results.append(r)
                    break

                except Exception as e:
                    if self.results_plan.continue_on_error:
                        self.logger.warning(f"Injection {injection_id} failed: {e}")
                        # Create error result
                        result = self._create_error_result(injection_id, str(e))
                        self.results.append(result)
                        # Ensure cleanup after error
                        self._cleanup_injection()
                    else:
                        self._cleanup_injection()
                        raise CampaignExecutionError(
                            f"Injection {injection_id} failed: {e}"
                        )

            self.logger.info(f"Campaign complete: {len(self.results)} injections")
            return self.results

        except Exception as e:
            self.logger.error(f"Campaign execution failed: {e}", exc_info=True)
            raise CampaignExecutionError(f"Campaign failed: {e}")

        finally:
            # Final cleanup (should already be done per-injection, but ensure)
            self._final_warm_cleanup()
            self._cleanup_injection()
            # lifecycle: coprocess shutdown is guaranteed (no orphans);
            # the campaign_end hook runs later, when injections.csv exists
            # (see run_campaign.py), because {injections_csv} names it.
            if getattr(self, 'lifecycle', None) is not None:
                self.lifecycle.abort_cleanup()

    def _lifecycle_campaign_values(self):
        """Scope values for lifecycle placeholders/environment."""
        from pathlib import Path as _P
        elf_path = self.campaign_spec.elf_path or ''
        bench_dir = ''
        if elf_path:
            elf_p = _P(elf_path).resolve()
            if elf_p.parent.name == 'build':
                bench_dir = str(elf_p.parent.parent)
            else:
                bench_name = elf_p.stem
                for suffix in ('_riscv64', '_aarch64'):
                    if bench_name.endswith(suffix):
                        bench_name = bench_name[:-len(suffix)]
                        break
                for base in [_P('/opt/hfim/benchmarks'), _P('/srv/hfim')]:
                    cand = base / bench_name
                    if cand.exists():
                        bench_dir = str(cand)
                        break
                else:
                    bench_dir = str(elf_p.parent)
        benchmark = self.campaign_spec.benchmark or ''
        golden_dir = self._golden_dir()
        return {
            'campaign_id': self.campaign_id,
            'campaign_outdir': str(self.output_dir),
            'benchmark': benchmark,
            'benchmark_dir': bench_dir,
            'elf': elf_path,
            'seed': self.campaign_spec.seed if self.campaign_spec.seed is not None else '',
            'num_injections': (self.campaign_spec.num_injections
                               if self.campaign_spec.num_injections is not None else ''),
            'golden_dir': golden_dir,
        }

    def _start_infrastructure(self) -> None:
        """
        Start QEMU and GDB, establish connection.

        Raises:
            CampaignSetupError: If infrastructure startup fails.
        """
        self.logger.info("Starting QEMU")
        try:
            self.qemu.start()
            time.sleep(1)  # Allow QEMU to initialize
        except Exception as e:
            raise CampaignSetupError(f"Failed to start QEMU: {e}")

        self.logger.info("Connecting GDB")
        try:
            self.gdb.connect(elf_path=self._gdb_elf_arg())
            # Link GDB to QEMU for exit detection
            self.gdb.set_qemu_controller(self.qemu)
        except Exception as e:
            self.qemu.stop()
            raise CampaignSetupError(f"Failed to connect GDB: {e}")

    def _get_serial_feeder(self):
        """Lazily construct the SerialFeederManager collaborator.

        Import is deferred (module-level would be circular, same reason
        as _get_faultlist_builder). Cached on first use.
        """
        if getattr(self, '_serial_feeder_mgr', None) is None:
            from fim.campaigns.serial_feeder import SerialFeederManager
            self._serial_feeder_mgr = SerialFeederManager(self)
        return self._serial_feeder_mgr

    def _prepare_serial_feeder(self, injection_id: Optional[int] = None) -> None:
        """Start the serial feeder subprocess if configured. See
        SerialFeederManager.prepare for the full docstring (moved
        there; kept here as a thin delegator - tests call this private
        name directly).
        """
        self._get_serial_feeder().prepare(injection_id)

    def _launch_serial_feeder(self) -> None:
        """Launch the serial feeder subprocess. See
        SerialFeederManager.launch for the full docstring (moved there;
        kept here as a thin delegator).
        """
        self._get_serial_feeder().launch()

    def _stop_serial_feeder(self) -> None:
        """Stop the serial feeder subprocess if running. See
        SerialFeederManager.stop for the full docstring (moved there;
        kept here as a thin delegator).
        """
        self._get_serial_feeder().stop()


    def _start_qemu_for_injection(
        self,
        target_instruction: Optional[int] = None,
        injection_id: Optional[int] = None,
        pc_hit: Optional[Tuple[int, int]] = None,
    ) -> None:
        """
        Start fresh QEMU instance for this injection.

        In the hybrid execution model, each injection gets its own QEMU
        process to ensure clean state (no corruption from previous faults).

        For icount mode, configures the plugin with the target instruction count
        before starting QEMU. The plugin will pause CPU execution at exactly
        that instruction.

        Args:
            target_instruction: For icount mode, the instruction count where
                              the plugin should pause execution. Ignored for other modes.

        Raises:
            CampaignExecutionError: If QEMU fails to start.
        """
        # Always call stop() to reset state, even if QEMU already exited via fim_exit()
        # This is necessary because is_running() returns False after exit, but
        # _process may still be non-None, which would cause start() to fail
        self.logger.debug("Resetting QEMU state before starting new instance")
        try:
            self.qemu.stop()
        except Exception as e:
            self.logger.debug(f"QEMU stop during reset: {e}")

        # Configure icount plugin if in icount mode
        injection_mode = self.clock.injection_mode
        self._stop_witness_path = None
        if injection_mode == "icount" and target_instruction is not None:
            # TRIGGER mode: plugin creates trigger file at target instruction
            trigger_path = self._trigger_file("fim_", ".trigger")
            self._icount_trigger_path = trigger_path
            # A checkpointed run restores the machine with loadvm, and the
            # plugin's scoreboard restarts at 0 there, so the target has to
            # be expressed relative to the checkpoint. A run WITHOUT a
            # checkpoint never restarts that counter: subtracting there
            # moves every injection fim_init_icount instructions earlier
            # than asked, which lands them before fim_init on a benchmark
            # whose setup is long enough.
            if getattr(self, '_ckpt', None):
                relative_target = target_instruction - self.fim_init_icount
                if relative_target < 0:
                    relative_target = 0
            else:
                relative_target = target_instruction
            plugin_args = (f"target_icount={relative_target},trigger={trigger_path}"
                           + self._stop_witness_arg(trigger_path))

            self._prearm_path = None
            margin = self._effective_precise_stop_margin(relative_target)
            if margin > 0:
                prearm_path = self._trigger_file("fim_", ".prearm")
                self._prearm_path = prearm_path
                plugin_args += (
                    f",prearm_icount={relative_target - margin}"
                    f",prearm_file={prearm_path}"
                )

            # Arm the hang cutoff as a second, checkpoint-relative
            # icount target. _hang_icount is absolute (factor x golden total);
            # the plugin's scoreboard restarts at 0 after loadvm, so subtract
            # fim_init_icount exactly like target_icount. A hang target at or
            # below the injection target would fire before/at injection, so we
            # only arm it when it sits strictly beyond the injection point.
            if self._hang_icount is not None:
                # Same rule as target_icount above: only a checkpointed run
                # restarts the plugin's counter, so only it subtracts.
                if getattr(self, '_ckpt', None):
                    relative_hang = self._hang_icount - self.fim_init_icount
                else:
                    relative_hang = self._hang_icount
                if relative_hang > relative_target:
                    hang_trigger_path = self._trigger_file("fim_", ".hang")
                    self._hang_trigger_path = hang_trigger_path
                    plugin_args += (
                        f",hang_icount={relative_hang}"
                        f",hang_trigger={hang_trigger_path}"
                    )
                    self.logger.debug(
                        "Armed icount hang cutoff (absolute=%d, relative=%d, "
                        "hang_trigger=%s)",
                        self._hang_icount, relative_hang, hang_trigger_path,
                    )
                else:
                    self._hang_trigger_path = None

            self.qemu.plugin_args = plugin_args
            self.logger.debug(
                f"Configured icount plugin: TRIGGER mode "
                f"(absolute={target_instruction}, relative={relative_target}, "
                f"trigger={trigger_path})"
            )
        elif injection_mode == "icount":
            # COUNT mode (calibration or golden run)
            self.qemu.plugin_args = ""
            self.logger.debug("Configured icount plugin: COUNT mode")
        elif injection_mode == "breakpoint":
            self._arm_pc_hit_trigger(pc_hit)

        # Start fresh QEMU. A transient boot flake (QEMU exits immediately with
        # code 1, empty stdout/stderr) must NOT consume the data point: it would
        # otherwise surface as error_message -> CRASH and corrupt the outcome
        # tally. Retry a bounded number of times, tearing down the half-dead
        # process between attempts. Only a failure that survives every attempt
        # is a real infrastructure failure.
        # A start that fails for a port reason is a start failure, never a
        # data point: QEMU exits 1 when it cannot bind natively, docker exits
        # 125 when the port is already published, and a QMP peer that is not
        # the QEMU we launched (QEMUController._check_launch_identity) means
        # the port answered for someone else's machine. Each attempt takes
        # fresh kernel-allocated ports: a run whose ports are its own (a
        # worker, or a stated port 0) takes them before every launch, so a
        # long campaign never keeps a port another run may have taken since.
        self.logger.debug("Starting fresh QEMU instance")
        start_attempts = 3
        last_err = None
        for attempt in range(1, start_attempts + 1):
            if attempt > 1 or self.run_context.fresh_ports_per_launch:
                self._take_fresh_ports()
            try:
                # start() returns once this launch's QMP answers, so no
                # settling wait follows; a QEMU that died in between is
                # caught here.
                self.qemu.start()
                exited, code = self.qemu.get_exit_status()
                if exited:
                    raise RuntimeError(
                        f"QEMU exited with code {code} right after starting "
                        f"(gdb port {self.qemu.gdb_port}, qmp port {self.qemu.qmp_port})")
                last_err = None
                break
            except Exception as e:
                last_err = e
                self.logger.warning(
                    "QEMU start attempt %d/%d failed for injection %s: %s",
                    attempt, start_attempts, injection_id, e,
                )
                try:
                    self.qemu.stop()
                except Exception:
                    pass
                if attempt < start_attempts:
                    time.sleep(0.5 * attempt)
        if last_err is not None:
            raise CampaignExecutionError(
                f"infrastructure failure: QEMU did not start after "
                f"{start_attempts} attempts: {last_err}"
            )

        # Prepare serial feeder command (launched later, right before execution)
        self._prepare_serial_feeder(injection_id=injection_id)

    def _take_fresh_ports(self) -> None:
        """Give the next QEMU launch new kernel-allocated gdb and qmp ports,
        on the QEMU controller, the GDB controller (which connects after the
        launch) and the RunContext alike."""
        from fim.core.qemu_controller import alloc_free_port_pair
        gdb_port, qmp_port = alloc_free_port_pair()
        self.qemu.gdb_port = gdb_port
        self.qemu.qmp_port = qmp_port
        self.run_context.gdb_port = gdb_port
        self.run_context.qmp_port = qmp_port
        if self.gdb is not None:
            self.gdb.port = gdb_port

    def _connect_gdb_for_injection(self) -> None:
        """
        Connect GDB to fresh QEMU instance.

        Disconnects any existing GDB session and establishes a new connection
        to the freshly started QEMU instance.

        Raises:
            CampaignExecutionError: If GDB connection fails.
        """
        # Drop any existing GDB session. Its QEMU is gone or about to be;
        # never `detach` there, which resumes whatever machine the session
        # reached.
        if self.gdb.is_connected():
            self.logger.debug("Disconnecting existing GDB session")
            try:
                self.gdb.disconnect_without_detach()
            except Exception as e:
                self.logger.warning(f"Failed to disconnect GDB: {e}")

        # Connect to fresh QEMU
        self.logger.debug("Connecting GDB to QEMU")
        try:
            self._attach_gdb()
        except Exception as e:
            raise CampaignExecutionError(f"Failed to connect GDB: {e}")

    def _attach_gdb(self) -> None:
        """Open a GDB session on the running QEMU, every cluster bound.

        The one way a campaign connects GDB: for a fresh QEMU and again
        after loadvm. A new connection attaches only the first cluster's
        inferior, and continue resumes attached inferiors only, so on a
        multi-cluster board (PolarFire) a session that skips the binding
        runs the E51 alone and the U54s never leave the point they were
        stopped at (after a Checkpoint restore U54_1 would stay at
        fim_init and the trigger never fires). Binding is a no-op on a
        single-cluster machine.
        """
        self.gdb.connect(elf_path=self._gdb_elf_arg())
        # Link GDB to QEMU for exit detection
        self.gdb.set_qemu_controller(self.qemu)
        # Bind the u-cluster inferior BEFORE the arrival
        # continue. The arrival breakpoint stops a hart of the second
        # cluster process; if that process was never attached, the stop
        # is reported for an unknown process and the notification (and
        # any breakpoint semantics on that side) never materialize.
        # inject_fault's later _select_target_hart() re-selects the same
        # thread harmlessly.
        self.gdb.bind_firmware_clusters(self.config)

    def _run_gem5_campaign(self) -> list["InjectionResult"]:
        """gem5 per-injection loop.

        For each fault spec in the faultlist:
          1. Stage the fault on the gem5 sim controller (inject_*_fault).
          2. Launch the gem5 subprocess via continue_and_wait().
          3. Build an InjectionResult from the run output.
          4. Run producers to populate cache / dram_energy / power / endurance
             columns from m5out artifacts.
          5. Apply the classifier hook so NVMain endurance failures override
             outcome to STUCK_AFTER_WEAR.

        The dispatcher in setup() already created self._sim_controller and
        called its setup(). This loop only needs the per-injection actions.
        """
        from fim.core.gem5_producers import populate_result_from_m5out
        from fim.analysis.classifier import override_outcome_for_endurance

        sim = self._sim_controller
        num = len(self.faultlist)
        backend = self.campaign_spec.simulator_backend or 'gem5'
        self.logger.info(f"Starting {num} {backend} injections")

        # `fault_target` is the gem5-dispatch key. QEMU-style configs use
        # `target_types: [...]` (a list) so honour that as a fallback - the
        # gem5 path treats the first entry as the active target.
        fault_target = self.campaign_spec.fault_target
        if not fault_target:
            tt = self.campaign_spec.target_types
            if isinstance(tt, list) and tt:
                fault_target = tt[0]
            else:
                fault_target = 'register'
        mem_backend = self.campaign_spec.mem_backend
        # nvmain config path needed by parse_nvmain_stats so
        # writes-consumed is computed from the same EnduranceDistMean
        # the simulation used.
        nvmain_config = self.campaign_spec.nvmain_config
        mcpat_enabled = self.campaign_spec.mcpat
        mcpat_template = self.campaign_spec.mcpat_template
        mcpat_binary = self.campaign_spec.mcpat_binary
        mcpat_translator = self.campaign_spec.mcpat_translator
        timeout = self._timeout_s(300)

        # A full-system platform's golden with --checkpoint-symbol counts
        # its window from the checkpoint it took (fim_golden_<platform>.py),
        # so every injection must restore that checkpoint, or its
        # instruction count lands in the boot. A missing checkpoint stops
        # the campaign rather than degrading to a cold boot. Without
        # --checkpoint-symbol the golden takes no checkpoint and counts
        # from reset, and every injection boots from reset as well: gem5's
        # classic caches keep no lines in a checkpoint, so this is the way
        # to inject into the cache the board has at the window (the data
        # init left there, dirty). The SE route keeps not restoring.
        launch = getattr(sim, "launch", None)
        platform = getattr(launch, "gem5_platform", "") or ""
        gem5_args = getattr(launch, "gem5_args", ())
        wants_checkpoint = isinstance(gem5_args, (list, tuple)) and any(
            str(a).startswith("--checkpoint-symbol") for a in gem5_args)
        if platform and wants_checkpoint and not getattr(sim, "_checkpoint_dir", ""):
            ckpt = os.path.abspath(os.path.join(self._golden_dir(), "checkpoints"))
            if not os.path.isfile(os.path.join(ckpt, "m5.cpt")):
                raise CampaignSetupError(
                    f"gem5_platform {platform!r}: the golden left no checkpoint in "
                    f"{ckpt}; measure the golden again")
            sim.restore_checkpoint(ckpt)
            self.logger.info("gem5 %s: injections restore %s", platform, ckpt)
        elif platform and not wants_checkpoint:
            # The golden may have handed over the path of its (empty)
            # checkpoint directory: no injection restores anything.
            sim.restore_checkpoint("")
            self.logger.info("gem5 %s: no --checkpoint-symbol; every injection "
                             "boots from reset, as the golden did", platform)

        # hang_icount_factor: gem5 stops an injection at the instruction
        # budget (--max-insts) and the run is a hang, a timeout, as the
        # QEMU icount cutoff makes it. Only a full-system platform's
        # scripts on a package that declares it take --max-insts
        # (Gem5Launch.enforces_instruction_budget; setup refused a platform
        # campaign whose package cannot). The SE fim_inject.py takes no
        # budget, so an SE campaign keeps running without the cutoff.
        if (getattr(self, "_hang_icount", None) and hasattr(sim, "set_instruction_budget")
                and getattr(launch, "enforces_instruction_budget", False) is True):
            sim.set_instruction_budget(self._hang_icount)
            self.logger.info("gem5 hang cutoff: %d instructions", self._hang_icount)

        # Parallel gem5 dispatch when num_workers > 1.
        # Pre-runs the gem5 subprocesses in a ProcessPoolExecutor and
        # caches each InjectionRun under its injection_id. The
        # sequential loop below then consumes the cache instead of
        # calling sim.continue_and_wait(), which keeps all the
        # result-building / classifier / observable-state logic
        # identical to the serial path.
        num_workers = self.campaign_spec.num_workers
        prerun_cache: dict = {}
        prerun = None
        if num_workers > 1 and num > 1:
            def prerun(specs):
                return self._gem5_parallel_prerun(
                    fault_target=fault_target,
                    num_workers=num_workers,
                    timeout=timeout,
                    specs=specs,
                )

        for fault_spec in self._gem5_specs(prerun_cache, prerun):
            injection_id = fault_spec.index + 1

            try:
                # The hart this entry drew (multicore); _stamp_target_core
                # records it on the result.
                # Only for a backend that injects on the drawn hart: gem5
                # takes its hart from the config, so its column stays as it was.
                sim.prepare_injection(fault_spec)
                if sim.honours_drawn_core:
                    self._spec_target_core = getattr(fault_spec, 'target_core', None)
                    if self.campaign_spec.num_cores > 1:
                        sim.select_injection_core(
                            injection_core(self.config, self._spec_target_core))
                if injection_id in prerun_cache:
                    # Parallel path: gem5 already ran for this
                    # injection in the prerun pool; just consume the cached
                    # InjectionRun. Re-populate the sim controller's
                    # per-injection state (_last_output_dir, _last_observed_state)
                    # so the downstream observable/producer logic sees the
                    # same shape it would for a sequential run.
                    injection_run = prerun_cache[injection_id]
                    self._gem5_restore_sim_state_for_prerun(
                        sim, injection_id, fault_spec,
                    )
                else:
                    # Stage the fault on the sim controller
                    self._stage_gem5_fault(sim, fault_target, fault_spec, injection_id)

                    # Run gem5
                    injection_run = sim.continue_and_wait(timeout=timeout)

                # Build the result. For gem5 campaigns, original_value /
                # faulty_value on the fault_spec are pre-computed placeholders
                # (0 for register injections) because gem5 has no live GDB
                # read at faultlist-build time. Prefer the runtime values
                # the C++ FIMController wrote into injection_report.json
                # (see fim/core/gem5_controller.py).
                report = (
                    injection_run.stats.get("injection_report")
                    if injection_run.stats else None
                )

                def _int_from_hex(s, default=0):
                    if isinstance(s, int):
                        return s
                    if isinstance(s, str):
                        try:
                            return int(s, 0)
                        except (TypeError, ValueError):
                            return default
                    return default

                if report:
                    original_runtime = _int_from_hex(
                        report.get("original_value"),
                        getattr(fault_spec, 'original_value', 0),
                    )
                    faulty_runtime = _int_from_hex(
                        report.get("faulty_value"),
                        getattr(fault_spec, 'faulty_value', 0),
                    )
                else:
                    original_runtime = getattr(fault_spec, 'original_value', 0)
                    faulty_runtime = getattr(fault_spec, 'faulty_value', 0)

                result = InjectionResult(
                    injection_id=injection_id,
                    instruction_count=fault_spec.instruction_count,
                    # Full target string (split('_')[0] would mangle
                    # nvm_tags -> 'nvm' and ecc_parity_l1d -> 'ecc').
                    target_type=fault_target,
                    target_name=fault_spec.target_name,
                    original_value=original_runtime,
                    faulty_value=faulty_runtime,
                    bit_position=getattr(fault_spec, 'bit_position', 0),
                    # Pass multi-bit positions through if set.
                    bit_positions=getattr(fault_spec, 'bit_positions', None),
                )
                # Breakpoint mode: the hit the entry drew (0 in timer mode).
                result.hit_instance = int(getattr(fault_spec, 'hit_instance', 0) or 0)
                self._stamp_target_core(result)
                # The cache level and the slot this fault asked for. The
                # cell gem5 hit replaces them below, from its report
                # (populate_result_from_m5out); a run with no report keeps
                # what was asked. The tag faults take no slot and are
                # always in the L1D.
                if fault_target in ("cache_tag", "cache_tag_parity"):
                    result.cache_level = "l1d"
                elif (fault_target.startswith("cache_") or
                        fault_target.startswith("ecc_parity_")):
                    # Per-spec level (sweep) wins over the
                    # static fault_target. CacheCampaign sets
                    # fault_spec.target_name to the chosen level when
                    # cache_level_sweep is active.
                    # ecc_parity_* targets follow the same
                    # shape as cache_* for column population.
                    spec_level = getattr(fault_spec, 'target_name', None)
                    if spec_level and spec_level in ('l1d', 'l1i', 'l2'):
                        result.cache_level = spec_level
                    else:
                        result.cache_level = fault_target.split("_")[-1]
                    for column, key in (('set', 'cache_set'), ('way', 'cache_way')):
                        asked = getattr(fault_spec, key, None)
                        if asked is None:
                            asked = getattr(self.campaign_spec, key)
                        if asked is not None:
                            setattr(result, column, int(asked))
                result.uart_output = injection_run.output
                result.execution_time = injection_run.execution_time
                result.timed_out = injection_run.timed_out
                result.hang_cutoff = injection_run.hang_cutoff
                if injection_run.exit_code is not None:
                    result.exit_code = injection_run.exit_code
                result.error_message = injection_run.error_message
                # The integrity verdict, from the run itself whether it came
                # from this loop or from a parallel worker.
                settle_integrity(result, injection_run.rejected)
                # Carry the controller's evidence as-is. The
                # classifier applies the gem5 teardown-noise rule itself
                # (completed run => non-zero exit is not a crash); nothing
                # is rewritten here.
                result.crashed = injection_run.crashed
                result.completed = injection_run.completed
                result.output_comparable = injection_run.output_comparable
                result.simulator_abort = injection_run.simulator_abort
                result.output_streams = injection_run.output_streams

                # Attach the ObservableState parsed from FIMController's
                # state_dump.json (when observable_outputs is configured).
                # The classifier reads result.observed_state and reaches its
                # variable-based MASKED/SDC branch instead of returning
                # INFRASTRUCTURE_FAILURE.
                observed = sim.last_observed_state()
                if observed is not None:
                    result.observed_state = observed

                # Populate columns from m5out
                m5out_dir = sim.last_output_dir() or ''
                if m5out_dir:
                    populate_result_from_m5out(
                        result,
                        m5out_dir,
                        fault_target=fault_target,
                        mem_backend=mem_backend,
                        mcpat_enabled=mcpat_enabled,
                        mcpat_template=mcpat_template,
                        mcpat_binary=mcpat_binary,
                        translator=mcpat_translator,
                        nvmain_config=nvmain_config,
                    )
                    # A full-system platform's cache flip: whether the bit
                    # is still in the array at fim_exit (a latent fault
                    # when the output is right).
                    if platform and fault_target.startswith("cache_"):
                        from fim.core.gem5_producers import parse_resident_cache_fault
                        for k, v in parse_resident_cache_fault(m5out_dir).items():
                            setattr(result, k, v)

                # Classifier hook for endurance failures
                override_outcome_for_endurance(result)

                self.results.append(result)

                if injection_id % 10 == 0:
                    self.logger.info(f"Progress: {injection_id}/{num}")

            except Exception as exc:
                if self.results_plan.continue_on_error:
                    self.logger.warning(f"{backend} injection {injection_id} failed: {exc}")
                    self.results.append(self._create_error_result(injection_id, str(exc)))
                else:
                    raise

        self.logger.info(f"{backend} campaign complete: {len(self.results)} injections")
        return self.results

    def _start_replay(self, faults) -> float:
        """Check every row of `faults` on a replay backend and set its
        instruction budget, before the first one runs; the per-row timeout."""
        from fim.core.ovp_plan import PlanRefused

        sim = self._sim_controller
        if hasattr(sim, "set_golden_top"):
            sim.set_golden_top(self.total_instructions)
        if hasattr(sim, "set_golden_dir"):
            # RTL: the Golden's checkpoints, beside its trace.json.
            sim.set_golden_dir(self._golden_dir())
        try:
            sim.check_replay(faults)
        except PlanRefused as e:
            raise CampaignExecutionError(str(e))
        if self._hang_icount is None:
            raise CampaignExecutionError(
                "the replay needs an instruction budget: hang_icount_factor x the "
                "golden's total_instructions (trace.json) did not resolve")
        sim.set_instruction_budget(self._hang_icount)
        return self._timeout_s(300)

    def _run_replay_campaign(self) -> list["InjectionResult"]:
        """Per-injection loop of a replay backend (injection_loop == "replay",
        the OVP and RTL backends): one attempt per faultlist row, in order,
        with the campaign lifecycle events and none of the gem5 staging,
        producers or prerun. Every row is checked before the first one runs.
        """
        timeout = self._start_replay(self.faultlist)
        backend = self.campaign_spec.backend
        num = len(self.faultlist)
        self.logger.info("Starting %d %s replay injections (budget %d instructions from reset)",
                         num, backend, self._hang_icount)

        for fault_spec in self.faultlist:
            injection_id = fault_spec.index + 1
            try:
                self.results.append(self._replay_row(fault_spec, timeout))
                if injection_id % 10 == 0:
                    self.logger.info(f"Progress: {injection_id}/{num}")

            except _lifecycle.LifecycleAbort as e:
                self.logger.error("lifecycle abort: %s", e)
                for rest in self.faultlist:
                    rid = rest.index + 1
                    if rid >= injection_id:
                        self.results.append(self._create_error_result(
                            rid, f"not run (campaign aborted: {e})",
                            outcome='infrastructure_failure'))
                break
            except Exception as exc:
                if self.results_plan.continue_on_error:
                    self.logger.warning(f"{backend} injection {injection_id} failed: {exc}")
                    self.results.append(self._create_error_result(injection_id, str(exc)))
                else:
                    raise

        self.logger.info(f"{backend} replay complete: {len(self.results)} injections")
        return self.results

    def _run_replay_single(self, fault_spec: FaultSpec) -> InjectionResult:
        """One row of a replay backend, alone (run_campaign --inject-index):
        the row is checked and run as _run_replay_campaign runs it. Every run
        of a replay backend starts from reset, so the row is the one the
        whole campaign records at its index."""
        return self._replay_row(fault_spec, self._start_replay([fault_spec]))

    def _replay_row(self, fault_spec: FaultSpec, timeout: float) -> InjectionResult:
        """The result of one faultlist row on a replay backend."""
        sim = self._sim_controller
        injection_id = fault_spec.index + 1
        if getattr(self, 'lifecycle', None) is not None:
            values = self.lifecycle.injection_values(injection_id, '')
            if not self.lifecycle._run_hook('injection_start', values,
                                            values['injection_outdir']):
                return self._create_error_result(
                    injection_id, 'hooks.injection_start failed',
                    outcome='infrastructure_failure')
            if self.lifecycle.coproc is not None:
                self.lifecycle.injection_begin(injection_id, '')

        sim.prepare_injection(fault_spec)
        # The hart the row names (multicore), as the gem5 loop selects
        # it; _stamp_target_core records it on the result.
        if sim.honours_drawn_core:
            self._spec_target_core = getattr(fault_spec, 'target_core', None)
            if self.campaign_spec.num_cores > 1:
                sim.select_injection_core(
                    injection_core(self.config, self._spec_target_core))
        if fault_spec.target_type == "memory":
            # The row's address, as the QEMU memory path takes it.
            sim.inject_memory_fault(
                int(str(fault_spec.target_name), 0), fault_spec.fault_mask,
                size=self.fault_plan.memory_access_size,
                instruction_count=fault_spec.instruction_count)
        else:
            sim.inject_register_fault(
                fault_spec.target_name, fault_spec.fault_mask,
                instruction_count=fault_spec.instruction_count)
        run = sim.continue_and_wait(timeout=timeout)

        report = (run.stats or {}).get("injection_report") or {}

        def _value(key):
            v = report.get(key)
            return int(v, 0) if isinstance(v, str) else 0

        result = InjectionResult(
            injection_id=injection_id,
            instruction_count=fault_spec.instruction_count,
            target_type=fault_spec.target_type,
            # A live-stack fault records the address it was injected at.
            target_name=report.get("target_name") or fault_spec.target_name,
            original_value=_value("original_value"),
            faulty_value=_value("faulty_value"),
            bit_position=fault_spec.bit_position,
            bit_positions=fault_spec.bit_positions,
        )
        result.hit_instance = int(getattr(fault_spec, "hit_instance", 0) or 0)
        if self.campaign_spec.num_cores > 1:
            self._stamp_target_core(result)
        # What only an RTL testbench reports (InjectionResult.cycle), and
        # in breakpoint mode on several cores the arrival the row's fault
        # was at (arrival_core, harts_at_pc).
        for key in ("cycle", "instret", "arrival_core", "target_core"):
            if isinstance(report.get(key), int):
                setattr(result, key, report[key])
        if isinstance(report.get("harts_at_pc"), str):
            result.harts_at_pc = report["harts_at_pc"]
        result.inject_symbol = getattr(fault_spec, "inject_symbol", None)
        result.inject_offset = getattr(fault_spec, "inject_offset", None)
        if isinstance(report.get("state_equal_at_end"), bool):
            result.state_equal_at_end = report["state_equal_at_end"]
        result.uart_output = run.output
        result.execution_time = run.execution_time
        result.timed_out = run.timed_out
        # The instruction budget stopped it, as the QEMU icount hang
        # cutoff marks its rows (a hang, not a wall-clock timeout).
        result.hang_cutoff = bool(run.timed_out)
        if run.exit_code is not None:
            result.exit_code = run.exit_code
        result.error_message = run.error_message
        settle_integrity(result, run.rejected)
        result.crashed = run.crashed
        result.completed = run.completed
        result.output_comparable = run.output_comparable
        result.simulator_abort = run.simulator_abort
        result.output_streams = run.output_streams
        observed = sim.last_observed_state()
        if observed is not None:
            result.observed_state = observed

        # The INJECTION_END event only, as QEMU's sequential loop sends
        # it: the injection_end hook runs once, after classification,
        # with the final outcome (CampaignRunner.run).
        if getattr(self, 'lifecycle', None) is not None:
            self.lifecycle.injection_completed(injection_id)
        return result

    def _gem5_specs(self, prerun_cache: dict, prerun) -> Iterator["FaultSpec"]:
        """The faultlist entries the gem5 loop runs, in index order.

        Without `sampling:` it is the whole faultlist, prerun at once when
        there are workers (as before). With it, the entries come one
        checkpoint window at a time: the window is prerun, run, handed to
        the SamplingController, and the next window starts only if the
        controller did not stop. Every window ends on a checkpoint, so the
        controller always decides on a complete prefix.
        """
        sampler = getattr(self, "_sampling_controller", None)
        num = len(self.faultlist)
        pos = 0
        while pos < num:
            if sampler is None:
                end = num
            else:
                if sampler.stopped:
                    return
                end = min(num, max(sampler.next_checkpoint(), pos + 1))
            chunk = self.faultlist[pos:end]
            if prerun is not None:
                prerun_cache.update(prerun(chunk))
            for spec in chunk:
                before = len(self.results)
                yield spec
                if sampler is not None and len(self.results) > before:
                    sampler.record(spec.index, self.results[-1])
            pos = end

    def _stage_gem5_fault(self, sim, fault_target: str, fault_spec: "FaultSpec",
                          injection_id: int) -> None:
        """Stage one faultlist entry on the simulator controller: the one
        translation from the campaign's fault to the simulator's. The
        sequential loop runs what is staged; the parallel prerun takes it
        (take_staged_fault) for the injection's worker."""
        if fault_target in (
            # Ultra Injector tier-3 targets. The
            # C++ side dispatches on --fault-type= directly
            # so we just pass the type through verbatim.
            # cache_tag_parity rides the same path.
            # ruby_* coherence targets reach
            # FIMController::injectRubyControllerFault via the
            # same verbatim pass-through; the gem5 controller
            # picks fim_inject_ruby.py at setup() time when
            # the binary is the MESI_Two_Level build.
            "cache_tag", "cache_tag_parity",
            "coherence", "branch_pred", "tlb",
            "phys_reg", "rename_map", "rob", "lsq", "dram",
            "ruby_mshr", "ruby_tbe",
            "ruby_directory", "ruby_message_buffer",
            "nvm_tags", # NVM-resident tag store
        ):
            # Without fault_mask in this dict the launcher emits
            # --fault-mask=0, and the C++ mask-0 fallback draws
            # from gem5's default-seeded global RNG, i.e. the SAME
            # bit every fresh subprocess, while injections.csv
            # reports the faultlist's varied bit_positions.
            # Pass the real mask to every target whose C++
            # injector consumes faultMask as a bit mask. The sim
            # layer folds ruby_* masks to the byte domain; the
            # others take the faultlist's domain unchanged
            # (phys_reg/lsq are 64-bit; cache_tag* draw from the
            # bit_width<=8 cap above, inside any tag width).
            #
            # Deliberately NOT in the set: rob / rename_map /
            # coherence / branch_pred / tlb ignore faultMask
            # entirely; dram has its own error-model draw,
            # seeded per injection (dram_seed); nvm_tags
            # uses the mask's LSB as a MODE selector (arm-drop
            # vs statistical), so the faultlist's
            # bit_position must not drive it - it takes the
            # config's explicit fault_mask when present.
            _ultra_params = {
                'fault_model': self.campaign_spec.fault_model or 'bit_flip',
                'instruction_count': fault_spec.instruction_count,
            }
            if fault_target in MASK_CONSUMING_ULTRA_TARGETS:
                _ultra_params['fault_mask'] = fault_spec.fault_mask
            elif fault_target == 'nvm_tags' and self.campaign_spec.fault_mask is not None:
                _ultra_params['fault_mask'] = int(self.campaign_spec.fault_mask)
            if fault_target == 'dram':
                _ultra_params['dram_seed'] = _dram_seed(
                    self.campaign_spec.seed or 0, injection_id)
            sim.inject_ultra_fault(fault_target, _ultra_params)
        elif (fault_target.startswith('cache_') or
              fault_target.startswith('ecc_parity_')):
            # When cache_level_sweep is set, each
            # faultspec's target_name carries its level (per
            # CacheCampaign._select_injection_target). Use that
            # over fault_target's static value.
            # ecc_parity_* dispatches identically;
            # fim_inject.py + base_campaign FaultSpec ctor
            # rewrite the type and set check_bit_fault=true on
            # the FIMController C++ Param.
            spec_level = getattr(fault_spec, 'target_name', None)
            if spec_level and spec_level in ('l1d', 'l1i', 'l2'):
                cache_level = spec_level
            else:
                # Strip whichever prefix matched.
                cache_level = fault_target.split('_')[-1]
            # Translate Python's single_bit_flip
            # to the C++ enum name bit_flip. Without this the
            # gem5 CLI rejects --fault-model=single_bit_flip
            # (only bit_flip / stuck_at_0 / stuck_at_1 are
            # valid) and every cache injection crashes
            # before writeReport can fire, leaving an empty
            # injection_report.json.
            py_cache_model = self.campaign_spec.fault_model or 'bit_flip'
            cpp_cache_model = 'bit_flip' if py_cache_model == 'single_bit_flip' else py_cache_model
            # Pass the faultlist-resolved mask
            # through to the C++ side. Without this the
            # C++ injectCacheFault falls back to its own
            # random PRNG bit pick (mask=0 -> random) and
            # the CSV's bit_position column documents a
            # different bit than the one actually flipped,
            # which breaks stuck_at_0 / stuck_at_1 semantics.
            cache_params = {
                'fault_model': cpp_cache_model,
                'fault_mask': fault_spec.fault_mask,
                'instruction_count': fault_spec.instruction_count,
            }
            # The cell the faultlist drew, when it drew one.
            for key in CACHE_CELL_KEYS:
                if getattr(fault_spec, key, None) is not None:
                    cache_params[key] = getattr(fault_spec, key)
            sim.inject_cache_fault(cache_level, cache_params)
        elif fault_target == 'memory':
            # target_name is a hex address string from the faultlist
            # (e.g. "0x7de68"). Convert to int for the controller API.
            # When memory_random_fallback is
            # set the faultlist emits empty target_name; pass
            # random_fallback=True so the C++ side sees an empty
            # target_name and falls through to the random-DRAM
            # branch (fim_controller.cc:583+).
            target_name = fault_spec.target_name
            empty_target = not target_name or (
                isinstance(target_name, str) and not target_name.strip()
            )
            if empty_target:
                address = 0
            else:
                address = int(target_name, 0) if isinstance(target_name, str) else int(target_name)
            # Same explicit mask as the register
            # path below. Without it, mask=0 falls through to the
            # C++ random-bit fallback and the CSV's bit_position
            # disagrees with which bit actually flipped.
            # fault_mask is multi-bit-aware
            # (single-bit mask for backward compat).
            sim.inject_memory_fault(
                address,
                fault_spec.fault_mask,
                size=memory_word_bytes(self.config),
                instruction_count=fault_spec.instruction_count,
                random_fallback=empty_target,
            )
        else:
            # Pass the explicit bit-mask via
            # FaultSpec.fault_mask. On mask=0 the C++ side generates
            # its own random bit via gem5's internal PRNG, so the CSV's
            # Python-side bit_position would disagree with the bit
            # actually corrupted.
            # FaultSpec.fault_mask carries multi-bit
            # mask when multi_bit_count > 1.
            sim.inject_register_fault(
                fault_spec.target_name,
                fault_spec.fault_mask,
                instruction_count=fault_spec.instruction_count,
            )

    def _gem5_parallel_prerun(
        self,
        *,
        fault_target: str,
        num_workers: int,
        timeout: float,
        specs: Optional[List["FaultSpec"]] = None,
    ) -> Dict[int, "InjectionRun"]:
        """Run all gem5 injections in parallel before the
        sequential consumer loop. Returns {injection_id: InjectionRun}.

        The parallel runner is per-injection stateless: each worker gets
        the fault the sequential loop would stage (_stage_gem5_fault),
        constructs a fresh GEM5Controller, and runs one injection.
        """
        from fim.campaigns.gem5_parallel_runner import (
            GEM5ParallelExecutor, build_worker_spec,
        )

        sim = self._sim_controller
        # Workers launch gem5 from the setup's own launch
        # values, never from a copy of the configuration taken before setup
        # resolved the package binary, the config scripts and the CPU model.
        launch = sim.launch
        # The checkpoint the setup resolved for the simulator, the one a
        # sequential injection restores (Gem5SimulatorController
        # .run_injection): empty when every injection boots from reset, so
        # a checkpoint_dir the configuration still names is never restored.
        checkpoint_dir = getattr(sim, "_checkpoint_dir", "") or ""
        benchmark_elf = getattr(sim, "_benchmark_elf", "") or self.campaign_spec.elf_path or ""
        observable_vars = getattr(sim, "_observable_vars", "") or None
        fim_init_addr = int(getattr(sim, "_fim_init_addr", 0) or 0)
        fim_exit_addr = int(getattr(sim, "_fim_exit_addr", 0) or 0)

        campaign_root = self.output_dir
        # The injection settings the sequential path hands run_injection
        # (DRAM model, cache ECC, persistence, Ruby address): one source,
        # so a parallel campaign runs the same faults.
        settings = sim.injection_settings()

        faults = self.faultlist if specs is None else specs
        specs = []
        for fs in faults:
            injection_id = fs.index + 1
            BaseCampaign._stage_gem5_fault(self, sim, fault_target, fs, injection_id)
            specs.append(build_worker_spec(
                injection_id=injection_id,
                fault_spec=sim.take_staged_fault(),
                launch=launch,
                benchmark_elf=benchmark_elf,
                checkpoint_dir=checkpoint_dir,
                timeout=int(timeout),
                campaign_output_dir=campaign_root,
                state_dump=bool(observable_vars),
                observable_vars=observable_vars,
                fim_init_addr=fim_init_addr,
                fim_exit_addr=fim_exit_addr,
                settings=settings,
            ))

        executor = GEM5ParallelExecutor(num_workers=num_workers)
        worker_results = executor.run(specs)

        cache: Dict[int, "InjectionRun"] = {}
        for wr in worker_results:
            cache[wr.injection_id] = wr.run
        self.logger.info(
            "gem5 parallel prerun: %d injections completed across %d workers",
            len(cache), num_workers,
        )
        return cache

    def _gem5_restore_sim_state_for_prerun(
        self, sim, injection_id: int, fault_spec,
    ) -> None:
        """Re-populate sim controller's per-injection state from
        the on-disk injection_NNNN/ artefacts the parallel worker wrote.

        Goes through the interface (adopt_run_artifacts) instead
        of poking the backend's private attributes.
        """
        import os
        injection_outdir = os.path.join(
            self.output_dir, f"injection_{injection_id:04d}",
        )
        sim.adopt_run_artifacts(injection_outdir)

    def _trigger_file(self, prefix: str, suffix: str) -> str:
        """A fresh name for a file the icount plugin creates (the trigger,
        prearm and hang markers). The name is on the QEMU command line, which
        every local user can read, and the markers are trusted by their mere
        presence; so they live in a directory of this campaign that only its
        user can enter (mkdtemp makes it 0700), never in the shared temp
        directory, where another user could create the file first."""
        d = getattr(self, '_trigger_dir', None)
        if d is None or not os.path.isdir(d):
            import tempfile
            d = self._trigger_dir = tempfile.mkdtemp(prefix="hfim-triggers-")
        self._trigger_seq = getattr(self, '_trigger_seq', 0) + 1
        return os.path.join(d, f"{prefix}{self._trigger_seq}{suffix}")

    def _remove_trigger_dir(self) -> None:
        d = getattr(self, '_trigger_dir', None)
        if d:
            import shutil
            shutil.rmtree(d, ignore_errors=True)
            self._trigger_dir = None

    def _consume_hang_trigger(self) -> bool:
        """Return True if the icount hang cutoff fired this injection.

        The plugin writes self._hang_trigger_path and _exit(0)s the
        QEMU process when the post-injection run reaches factor x golden_icount.
        Presence of the file means the run hung (an icount-deterministic match for
        SOFIA's hang detection); the caller forces a TIMEOUT classification. The file is
        consumed (unlinked) so a stale marker can never bleed into the next
        injection. No-op (returns False) when the cutoff was never armed.
        """
        path = getattr(self, '_hang_trigger_path', None)
        if not path:
            return False
        fired = os.path.exists(path)
        if not fired:
            # The marker is one witness. The plugin also records the cutoff
            # in this launch's stop witness and prints it on this launch's
            # stderr. A marker that could not be written must not turn a
            # cutoff into a clean exit.
            try:
                reported = self.qemu.hang_cutoff_reported() if self.qemu else False
            except Exception:
                reported = False
            where = "on QEMU stderr" if reported is True else None
            if where is None and BaseCampaign._witness_records_hang(
                    getattr(self, '_stop_witness_path', None)):
                where = "in the plugin's stop witness"
            if where is not None:
                self.logger.warning(
                    "Icount hang cutoff reported %s without its "
                    "marker file (hang_trigger=%s)", where, path)
                self._hang_trigger_path = None
                return True
        if fired:
            # The plugin wrote the checkpoint-relative instruction count it cut
            # at into the marker before _exit(0). Read it before unlinking so the
            # log records the literal cutoff icount (~factor x golden_icount,
            # minus fim_init), making the SOFIA-Hang parity self-evident.
            cut_at = None
            try:
                with open(path) as fh:
                    cut_at = fh.read().strip()
            except OSError:
                pass
            try:
                os.unlink(path)
            except OSError:
                pass
            self.logger.info(
                "Icount hang cutoff fired (relative_icount=%s, hang_trigger=%s)",
                cut_at, path)
        # One-shot: clear so a later injection without a re-armed cutoff
        # doesn't re-read this path.
        self._hang_trigger_path = None
        return fired

    @staticmethod
    def _witness_records_hang(path: Optional[str]) -> bool:
        """True when this launch's stop witness (see _check_stop_witness)
        has the plugin's `hang <count>` record. The witness is named per
        launch, so unlike a shared -D log it cannot hold another run's
        cutoff."""
        if not path:
            return False
        try:
            with open(path) as fh:
                return any(line.split()[:1] == ["hang"] for line in fh)
        except OSError:
            return False

    def _final_warm_cleanup(self) -> None:
        """End-of-campaign teardown for the warm pair: never leak a QEMU."""
        if getattr(self, '_warm_keepalive', False):
            self._warm_keepalive = False
            self._cleanup_injection()

    def _cleanup_injection(self) -> None:
        """
        Cleanup after injection completes.

        QEMU may have already exited via fim_exit(), so this method handles
        both cases gracefully. Ensures clean state for next injection.

        Note: We always call stop() even if QEMU already exited, because
        stop() resets internal state (_process = None) needed for the next
        injection's start() to succeed.
        """
        # Stop serial feeder before QEMU (feeder needs the PTY to be alive)
        self._stop_serial_feeder()

        # The plugin's stop witness (see _check_stop_witness), one per launch.
        witness = getattr(self, '_stop_witness_path', None)
        if witness:
            try:
                os.unlink(witness)
            except OSError:
                pass

        # Disconnect GDB (may already be disconnected if QEMU exited). The
        # QEMU is stopped right below, so the session ends without `detach`:
        # a detach resumes the target, and on a port that answered for
        # another run's QEMU it would start that machine.
        if self.gdb:
            try:
                if self.qemu:
                    self.gdb.disconnect_without_detach()
                else:
                    self.gdb.disconnect()
            except Exception as e:
                self.logger.debug(f"GDB disconnect during cleanup: {e}")

        # Always call stop() to reset QEMU state for next injection
        if self.qemu:
            try:
                self.qemu.stop()
            except Exception as e:
                self.logger.debug(f"QEMU stop during cleanup: {e}")

    def _select_target_hart(self) -> None:
        """
        Select the campaign's target hart on the GDB connection before
        injection (single-cluster or multi-cluster).

        For a multicore QEMU campaign (num_cores>1), `target_core`
        picks which hart the fault lands on. GDB/MI register and memory
        ops act on the selected thread, so this must run AFTER the
        machine has stopped at the injection point and BEFORE the
        inject read/write.

        On a heterogeneous SoC (e.g. PolarFire: E51 e-cluster + U54
        u-cluster) `target_cluster` selects the cluster; each cluster is
        a separate GDB inferior and select_hart binds/attaches it. On a
        homogeneous QEMU virt machine `target_cluster` is 0 (the default)
        and this is the single-cluster path.

        No-op for single-core campaigns (num_cores<=1), so the default
        path is unchanged and this can
        be called unconditionally from every campaign's inject flow.
        """
        num_cores = self.campaign_spec.num_cores
        if num_cores <= 1:
            return
        if _is_arriving(self.config):
            target_core = BaseCampaign._arriving_hart(self)
        else:
            target_core = injection_core(
                self.config, getattr(self, '_spec_target_core', None))
        target_cluster = self.campaign_spec.target_cluster
        if self.gdb is None:
            return
        self.logger.debug(
            "Multicore: selecting hart %d in cluster %d (of %d cores) "
            "for injection", target_core, target_cluster, num_cores,
        )
        self.gdb.select_hart(target_core, cluster=target_cluster)

    def _resolve_state_capture_location(self, location):
        """Resolve a state-capture breakpoint symbol to an absolute address.

        On a firmware boot gdb connects symbol-less (see
        _gdb_elf_arg), so gdb cannot resolve a NAME breakpoint. Translate
        the symbol via fim's own ElfParser. Non-firmware (virt) campaigns
        keep passing the name through unchanged.
        """
        if not self.campaign_spec.firmware_path:
            return location
        if self.elf_parser:
            try:
                name = str(location)
                if self.elf_parser.has_symbol(name):
                    addr = self.elf_parser.get_symbol_address(name)
                    self.logger.debug(
                        f"state-capture symbol {name} -> 0x{addr:x}"
                    )
                    return addr
            except Exception as e:
                self.logger.warning(
                    f"Could not resolve state-capture symbol {location}: {e}"
                )
        return location

    def _gdb_elf_arg(self) -> Optional[str]:
        """ELF handed to gdb at connect(), or None for symbol-less connect.

        On a firmware boot (heterogeneous SoC), gdb's first
        inferior is a DIFFERENT-width hart than the payload ELF. Loading
        an lp64d ELF against the flen-0 E51 cluster aborts the connection
        ("bfd requires flen 8, but target has flen 0"). So gdb
        connects WITHOUT symbols: every FIM symbol,
        section and observable resolution goes through fim's own
        ElfParser, never through gdb's symbol table.
        """
        if self.campaign_spec.firmware_path:
            return None
        return self.elf_path

    # A GDB thread's target-id on QEMU's multiprocess gdbstub: "Thread P.T"
    # (P the cluster's process, cluster + 1; T the CPU, in hart order).
    _GDB_THREAD = re.compile(r"Thread (\d+)\.(\d+)")

    def _record_arrival(self) -> None:
        """Breakpoint mode on several harts, at the stop and before
        target_core is selected: which hart of target_cluster arrived at the
        point and every hart of the cluster at it (harts_at_pc), from GDB's
        threads. It need not be target_core. On a GDB breakpoint stop the
        arriving hart is the thread GDB stopped on when it is at the point.
        After the plugin's pause (_stop_by_pause) GDB's current thread is
        QEMU's own choice and does not decide. Otherwise the arriving hart is
        the only hart at the point, or with several there one of them drawn
        by _arriving_draw from (seed, injection_id) (each read at the point,
        so each is a valid arrival; it need not be the vCPU the plugin held,
        which the plugin does not report).
        A thread list GDB does not give is an infrastructure failure
        (GDBController.thread_table)."""
        self._last_arrival = None
        pc = getattr(self, '_last_actual_pc', None)
        table = getattr(self.gdb, 'thread_table', None)
        if pc is None or not callable(table):
            return
        try:
            threads = table() or []
        except GDBError as e:
            raise CampaignExecutionError(
                f"infrastructure failure: GDB gave no thread list at the stop ({e}); "
                f"nothing was injected") from e
        process = self.campaign_spec.target_cluster + 1
        members = []
        for t in threads:
            m = BaseCampaign._GDB_THREAD.match(str(t.get("target_id") or ""))
            if m and int(m.group(1)) == process:
                members.append((int(m.group(2)), t))
        members.sort(key=lambda m: m[0])
        at = [i for i, (_, t) in enumerate(members) if t.get("pc") == pc]
        if not at:
            return
        harts = ";".join(str(i) for i in at)
        if not getattr(self, '_stop_by_pause', False):
            current = next((i for i, (_, t) in enumerate(members) if t.get("current")), None)
            if current in at:
                self._last_arrival = (current, harts)
                return
        # The campaign's seed is required (the one results record).
        drawn = at[0] if len(at) == 1 else at[_arriving_draw(
            self.campaign_spec.seed, self._row_injection_id, len(at))]
        self._last_arrival = (drawn, harts)

    def _arriving(self) -> bool:
        """target_core: arriving: the fault goes into the registers of the
        hart whose arrival at the breakpoint is the stop."""
        return _is_arriving(self.config)

    def _arriving_hart(self) -> int:
        """The hart target_core: arriving selects: the one _record_arrival
        found at the point (the stopped thread when it is there, else the
        only hart there or one drawn from (seed, injection_id)), which
        becomes the row's target_core. A row's
        own target_core (a replay) does not choose it: on QEMU the hart that
        arrives can change from run to run."""
        arrival = getattr(self, '_last_arrival', None)
        if arrival is None:
            raise CampaignExecutionError(
                f"infrastructure failure: target_core: arriving: GDB shows no hart of "
                f"target_cluster {self.campaign_spec.target_cluster} at the point "
                f"{hex(self._last_actual_pc) if getattr(self, '_last_actual_pc', None) is not None else '(unknown)'} "
                f"at the stop; nothing was injected")
        stated = getattr(self, '_spec_target_core', None)
        if stated is not None and int(stated) != arrival[0]:
            self.logger.warning(
                "target_core: arriving: the row names hart %s, the hart that arrived is %d; "
                "the fault goes to the arriving hart", stated, arrival[0])
        self._spec_target_core = arrival[0]
        return arrival[0]

    def _check_arriving_pc(self) -> None:
        """target_core: arriving: the selected hart's pc, read before the
        write (target_pc), must be the point; otherwise the fault would land
        on a hart that did not arrive, and nothing is written."""
        pc, at = getattr(self, '_last_target_pc', None), getattr(self, '_last_actual_pc', None)
        if pc is None or at is None or pc != at:
            raise CampaignExecutionError(
                f"infrastructure failure: target_core: arriving: the selected hart "
                f"{getattr(self, '_spec_target_core', None)} is at "
                f"{hex(pc) if pc is not None else '(unread)'}, not at the point "
                f"{hex(at) if at is not None else '(unknown)'}; nothing was injected")

    def _stamp_target_core(self, result: "InjectionResult") -> "InjectionResult":
        """
        Record the injected hart (and cluster, for a heterogeneous SoC)
        on the result for a multicore campaign. No-op
        single-core so the CSV column stays blank and the default path
        is unchanged. Returns the same result for call-site convenience.
        """
        if self.campaign_spec.num_cores > 1:
            result.target_core = injection_core(
                self.config, getattr(self, '_spec_target_core', None))
            result.target_cluster = self.campaign_spec.target_cluster
        self._spec_target_core = None
        # Where the machine really stopped for this injection, recorded by
        # the execute-to-injection-point step. Consumed here so it cannot
        # leak into the next injection if that step never ran.
        result.actual_pc = self._last_actual_pc
        self._last_actual_pc = None
        result.target_pc = getattr(self, '_last_target_pc', None)
        self._last_target_pc = None
        arrival = getattr(self, '_last_arrival', None)
        self._last_arrival = None
        if arrival is not None and _reports_arrivals(self):
            result.arrival_core, result.harts_at_pc = arrival
        return result


    def _run_single_injection(self, injection_id: int) -> InjectionResult:
        """
        Execute a single fault injection.

        Each injection runs in its own QEMU instance (hybrid execution model):
        1. Start fresh QEMU instance
        2. Connect GDB
        3. Restore checkpoint (fast-forward to injection point)
        4. Inject fault
        5. Continue execution until fim_exit() called
        6. Capture UART output and exit_code
        7. Cleanup QEMU (it may have already exited)

        Args:
            injection_id: Unique ID for this injection.

        Returns:
            InjectionResult containing injection details and outcome.

        Raises:
            CampaignExecutionError: If injection fails.
        """
        start_time = time.time()

        # Select injection point (instruction count) BEFORE starting QEMU
        # This ensures PRNG sequence is consistent
        instruction_count = self._select_injection_point()

        # This per-injection path always fires on the first hit of the
        # breakpoint PC. Hit-instance spread is a faultlist-driven feature
        # (see _run_single_injection_from_spec).
        hit_instance = 0

        # Select injection target (register/memory location)
        target_type, target_name = self._select_injection_target()

        # Breakpoint mode retry logic: if the random address is in dead code
        # (never executed), pick a new address and retry. Max retries prevents
        # infinite loops for benchmarks where most .text is dead code.
        injection_mode = self.clock.injection_mode
        max_bp_retries = 10 if injection_mode == "breakpoint" else 0
        _lc_hook_done = False  # lifecycle: injection_start hook once per injection
        bp_attempt = 0

        while True:
            # Start fresh QEMU instance for this injection
            # For icount mode, pass target instruction to configure plugin
            if injection_mode == "icount":
                self._start_qemu_for_injection(
                    target_instruction=instruction_count,
                    injection_id=injection_id,
                )
            else:
                self._start_qemu_for_injection(
                    injection_id=injection_id,
                    pc_hit=(instruction_count, hit_instance)
                    if injection_mode == "breakpoint" else None,
                )

            # Connect GDB to fresh QEMU
            self._connect_gdb_for_injection()

            # Restore from checkpoint if available (fast-forward)
            self._restore_checkpoint()

            # Arm the lifecycle for this
            # guest instance. The injection_start hook fires once per
            # injection; the coprocess INJECTION_START event fires per fresh
            # QEMU (each start carries a new PTY the companion must attach).
            if getattr(self, 'lifecycle', None) is not None:
                _pty = ''
                if self.qemu_view.serial_pty:
                    try:
                        _pty = self.qemu.get_serial_pty_path() or ''
                    except Exception:
                        _pty = ''
                try:
                    if not _lc_hook_done:
                        _hook_ok = self.lifecycle._run_hook(
                            'injection_start',
                            self.lifecycle.injection_values(injection_id, _pty),
                            self.lifecycle.injection_values(injection_id)['injection_outdir'])
                        _lc_hook_done = True
                        if not _hook_ok:
                            self._cleanup_injection()
                            return self._create_error_result(
                                injection_id, 'hooks.injection_start failed',
                                outcome='infrastructure_failure')
                    if self.lifecycle.coproc is not None:
                        if not self.lifecycle.injection_begin(
                                injection_id, _pty):
                            # first READY timeout: retry once with a fresh
                            # guest (the wrapper-heal window). A second
                            # timeout raises LifecycleAbort from within.
                            self._cleanup_injection()
                            continue
                except _lifecycle.LifecycleAbort:
                    self._cleanup_injection()
                    raise

            # Execute until injection point
            try:
                self._execute_to_injection_point(instruction_count, hit_instance)
                break  # Success - breakpoint was hit (or stepi/timer completed)
            except CampaignExecutionError as e:
                bp_attempt += 1
                error_str = str(e)

                # Only retry for dead-code breakpoint misses
                if "dead code path" not in error_str and "without hitting breakpoint" not in error_str:
                    raise  # Not a breakpoint miss, propagate error

                if bp_attempt > max_bp_retries:
                    raise CampaignExecutionError(
                        f"Breakpoint not hit after {max_bp_retries} retries. "
                        f"Last address: 0x{instruction_count:x}. "
                        "The injection window may contain mostly dead code."
                    )

                self.logger.info(
                    f"Injection {injection_id}: breakpoint at 0x{instruction_count:x} "
                    f"not hit (attempt {bp_attempt}/{max_bp_retries}), retrying with new address"
                )

                # Cleanup before retry
                self._cleanup_injection()

                # Pick a new random address from PRNG (advances PRNG state)
                instruction_count = self._select_injection_address()

                # K is per-PC: re-draw it from the new PC's trip count, else a
                # stale K from the previous PC can exceed the new PC's hit count
                # and the breakpoint never reaches the K+1th hit.
                retry_mode = self.clock.injection_mode
                pc_trips = self.window_hits.get(instruction_count, 0) if retry_mode == 'breakpoint' else 0
                if retry_mode == 'breakpoint' and pc_trips > 1:
                    hit_instance = self.prng.randint(0, pc_trips - 1)
                else:
                    hit_instance = 0

        # Backend state (e.g. live sp) now exists at the breakpoint stop. Let
        # the campaign re-resolve its target before the flip (.stack-live).
        retargeted = self._post_breakpoint_retarget(target_type, target_name)
        if retargeted is not None:
            target_type, target_name = retargeted

        # Perform fault injection
        original_value, faulty_value, bit_position = self.inject_fault(
            target_name, self.fault_model
        )

        # Create result object
        result = InjectionResult(
            injection_id=injection_id,
            instruction_count=instruction_count,
            target_type=target_type,
            target_name=target_name,
            original_value=original_value,
            faulty_value=faulty_value,
            bit_position=bit_position,
        )
        self._stamp_target_core(result)  # record injected hart

        # Capture register dump at injection point if configured
        if self.classification.save_register_dump:
            try:
                if self.gdb and self.gdb.is_connected():
                    register_dump = self.gdb.dump_all_registers(capture_point="injection_point")
                    self.injection_file_writer.write_registers(injection_id, register_dump)
            except (GDBError, InjectionFileWriterError) as e:
                self.logger.warning(f"Failed to capture/write register dump for injection {injection_id}: {e}")

        # Set state capture breakpoint if observable_outputs configured
        # This breakpoint fires before WFI/exit, while CPU is alive and state is readable
        state_capture_function = self.classification.state_capture_function
        observable_outputs = self.classification.observable_outputs
        has_state_capture_bp = False
        self._capture_breakpoint = (False, None, None)
        self._stop_error = None

        # Auto-resolve: if no state_capture_function specified, use fim_exit symbol
        if not state_capture_function and observable_outputs and self.elf_parser:
            try:
                if self.elf_parser.has_symbol('fim_exit'):
                    fim_exit_addr = self.elf_parser.get_symbol_address('fim_exit')
                    state_capture_function = 'fim_exit'
                    self.logger.info(
                        f"Auto-resolved state_capture_function to fim_exit "
                        f"(0x{fim_exit_addr:x})"
                    )
            except Exception as e:
                self.logger.warning(f"Failed to auto-resolve fim_exit: {e}")

        if state_capture_function and observable_outputs:
            try:
                # Resolve symbol -> address when gdb is
                # symbol-less (firmware boot); see _gdb_elf_arg.
                capture_loc = self._resolve_state_capture_location(
                    state_capture_function
                )
                capture_bp = self.gdb.set_breakpoint(capture_loc)
                has_state_capture_bp = True
                self._capture_breakpoint = (
                    True, capture_bp, capture_loc if isinstance(capture_loc, int) else None)
                self.logger.debug(f"Set state capture breakpoint at: {capture_loc}")
            except GDBError as e:
                self.logger.warning(f"Failed to set state capture breakpoint: {e}")

        # Derive UART completion patterns for state capture (fallback if no breakpoint)
        completion_patterns = self._get_completion_patterns() if not has_state_capture_bp else None

        # Launch feeder right before resuming (C code is ready for serial)
        self._launch_serial_feeder()

        # Continue execution and capture output
        uart_output, exit_code, timed_out = self._execute_with_timeout(
            uart_patterns=completion_patterns
        )

        ended_by_output = (self._stop_error is not None
                           or self._ended_by_output(completion_patterns, exit_code, timed_out)
                           or getattr(self, '_ended_by_crash_report', False))

        # If CPU is still alive (exit_code is None, not timed_out), we likely hit
        # a breakpoint (state_capture_function) or UART pattern was detected.
        # Capture observable state while CPU is paused.
        resume_failure = None
        if exit_code is None and not timed_out and not ended_by_output:
            try:
                if self.gdb and self.gdb.is_connected():
                    # CPU is paused - capture observable state now
                    result.observed_state = self._capture_observable_state()

                    # NOTE: state.json is NOT written here.
                    # It will be written after classification, only for SDC outcomes.
                    # This provides ~95% disk savings (only SDC injections get state dumps).

                    # The run ends at fim_exit, with its argument as the
                    # exit code. Anywhere else, resume and let it exit.
                    fim_exit_code = self._exit_code_at_fim_exit()
                    if fim_exit_code is not None:
                        exit_code = fim_exit_code
                        result.exit_code_from_fim_exit = True
                        uart_output = self.qemu.get_uart_output(wait_time=0)
                    else:
                        try:
                            resume_output, resume_exit_code, resume_timed_out = self._execute_with_timeout()
                            # get_uart_output() is the whole boot's buffer, so
                            # the resumed read already contains the earlier part.
                            uart_output = resume_output
                            if resume_exit_code is not None:
                                exit_code = resume_exit_code
                            if resume_timed_out:
                                timed_out = True
                        except CampaignExecutionError as e:
                            # QEMU may have exited during resume - that's expected
                            exited, code = self.qemu.get_exit_status()
                            if exited:
                                exit_code = code
                                uart_output = self.qemu.get_uart_output()
                            else:
                                # The machine is alive and the resume did not
                                # run it to an end: nothing says the program
                                # finished, so no outcome can be read.
                                resume_failure = e

            except Exception as e:
                self.logger.warning(f"Failed to capture state at breakpoint/UART detection: {e}")

        # Detect the icount hang cutoff. The plugin _exit(0)s the
        # QEMU process when the run passes factor x golden_icount, leaving the
        # hang-trigger file behind. A clean process exit otherwise looks like a
        # normal completion, so check the marker and force the TIMEOUT
        # classification (matching SOFIA's hang detection). It is read before
        # a failed resume is raised: once the cutoff ended QEMU, gdb refusing
        # to resume ("The program is not being run") is that end, not a fault
        # of the infrastructure.
        hang_cutoff = self._consume_hang_trigger()
        if resume_failure is not None and not hang_cutoff:
            msg = str(resume_failure)
            if "infrastructure failure" not in msg:
                msg = f"infrastructure failure: resume after the state capture failed: {msg}"
            raise CampaignExecutionError(msg)
        if hang_cutoff:
            timed_out = True
            result.hang_cutoff = True
        elif self._stop_error is not None and not timed_out:
            result.error_message = self._stop_error

        result.exit_code = exit_code
        result.timed_out = timed_out
        self._flag_qemu_self_exit(result)

        # Capture ObservableState fallback (if breakpoint approach didn't capture it)
        if result.observed_state is None and not timed_out and not result.error_message:
            if self.gdb and self.gdb.is_connected():
                result.observed_state = self._capture_observable_state()

                # NOTE: state.json is NOT written here.
                # It will be written after classification, only for SDC outcomes.

        # Cleanup after injection (QEMU may have already exited via fim_exit).
        # The final output is read after it: stopping QEMU lets its readers
        # reach EOF, so the output holds everything the guest printed, with
        # no fixed wait for the reader to catch up.
        self._cleanup_injection()
        uart_output = self._final_uart_output(uart_output)
        result.uart_output = uart_output

        # Write output.txt after execution
        try:
            self.injection_file_writer.write_output(injection_id, uart_output)
        except InjectionFileWriterError as e:
            self.logger.warning(f"Failed to write output.txt for injection {injection_id}: {e}")

        # Record execution time
        result.execution_time = time.time() - start_time

        self.logger.debug(
            f"Injection {injection_id}: {target_type}={target_name}, "
            f"bit={bit_position}, time={result.execution_time:.3f}s"
        )

        return result

    def _run_single_injection_from_spec(self, fault_spec: FaultSpec) -> InjectionResult:
        """
        Execute a single fault injection using pre-generated fault specification.

        This method replaces the on-the-fly fault generation approach with
        parameters from the pre-generated faultlist. This enables:
        - Auditing the injection plan before execution
        - Exact reproducibility by fault index
        - Resuming partial campaigns (future feature)

        Each injection runs in its own QEMU instance (hybrid execution model):
        1. Start fresh QEMU instance
        2. Connect GDB
        3. Restore checkpoint (fast-forward to injection point)
        4. Execute to injection point
        5. Inject fault using pre-generated target and bit position
        6. Continue execution until fim_exit() called
        7. Capture UART output and exit_code
        8. Cleanup QEMU (it may have already exited)

        Args:
            fault_spec: Pre-generated fault specification from faultlist.

        Returns:
            InjectionResult containing injection details and outcome.

        Raises:
            CampaignExecutionError: If injection fails.
        """
        start_time = time.time()
        injection_id = fault_spec.index + 1  # Convert 0-based to 1-based ID

        # Extract pre-generated parameters from fault specification
        instruction_count = fault_spec.instruction_count
        target_type = fault_spec.target_type
        target_name = fault_spec.target_name
        bit_position = fault_spec.bit_position
        bit_positions = getattr(fault_spec, 'bit_positions', None)
        hit_instance = fault_spec.hit_instance
        self._spec_target_core = getattr(fault_spec, 'target_core', None)
        self._diag_injection_id = injection_id
        # The row's id, for target_core: arriving's draw among several harts.
        self._row_injection_id = injection_id

        # Breakpoint mode retry logic: if the random address is in dead code
        # (never executed), pick a new address and retry. Max retries prevents
        # infinite loops for benchmarks where most .text is dead code.
        injection_mode = self.clock.injection_mode
        max_bp_retries = 10 if injection_mode == "breakpoint" else 0
        _lc_hook_done = False  # lifecycle: injection_start hook once per injection
        bp_attempt = 0
        boot_attempt = 0
        retry_prng = None
        # Set once the plugin's witness refused a PC-hit stop: the same fault
        # then runs on gdb's own count of the hits (see _EXACT_STOP_PATH).
        exact_stop = False
        # A counted stop that is refused or misses runs once more with the
        # plugin firing on K itself (no early fire), then on gdb's count.
        stop_rung = "counted"
        # Set once a stop for this fault was refused or the plugin fired
        # early for it: from then on the fault (PC, K, hart, target, bit)
        # is kept whatever happens, never redrawn. A breakpoint row of
        # faultlist_csv is pinned from the start: a replay runs the hit it
        # names or fails it, on every backend.
        replayed = bool(self.fault_plan.faultlist_csv) and self.clock.injection_mode == "breakpoint"
        pinned = replayed

        while True:
            self._exact_stop = exact_stop
            self._stop_rung = stop_rung
            # No live-QEMU reuse: a completed guest kills the process via
            # fim_exit, and a non-completed one leaves a wedged QMP after
            # the wall timeout ("No command response"), so a live process at
            # cleanup time is precisely the untrustworthy case. Every
            # injection gets a fresh QEMU + loadvm; the persistent feeder
            # coprocess carries the actual speed win.
            # Start fresh QEMU instance for this injection
            # For icount mode, pass target instruction to configure plugin
            if injection_mode == "icount":
                self._start_qemu_for_injection(
                    target_instruction=instruction_count,
                    injection_id=injection_id,
                )
            else:
                self._start_qemu_for_injection(
                    injection_id=injection_id,
                    pc_hit=(instruction_count, hit_instance)
                    if injection_mode == "breakpoint" and not exact_stop else None,
                )

            # Connect GDB to fresh QEMU. A connection that fails (QEMU slow
            # to open its gdb port on a loaded host, or gone at start-up)
            # happens before anything is injected, so boot again, as for a
            # boot that hangs.
            try:
                self._connect_gdb_for_injection()
            except CampaignExecutionError as e:
                if boot_attempt < BOOT_RETRIES:
                    boot_attempt += 1
                    self.logger.info(
                        f"Injection {injection_id}: gdb could not connect, "
                        f"booting it again (attempt {boot_attempt}/{BOOT_RETRIES})")
                    self._cleanup_injection()
                    continue
                stderr = list(getattr(self.qemu, '_stderr_lines', []) or [])[-5:]
                raise CampaignExecutionError(
                    f"{e}" + (f" [qemu stderr: {' | '.join(l.strip() for l in stderr)}]"
                              if stderr else "")) from e

            # Restore from checkpoint if available (fast-forward)
            self._restore_checkpoint()

            # Arm the lifecycle for this
            # guest instance (hook once per injection; coprocess event per
            # fresh QEMU, each start carries a new PTY).
            if getattr(self, 'lifecycle', None) is not None:
                _pty = ''
                if self.qemu_view.serial_pty:
                    try:
                        _pty = self.qemu.get_serial_pty_path() or ''
                    except Exception:
                        _pty = ''
                try:
                    if not _lc_hook_done:
                        _hook_ok = self.lifecycle._run_hook(
                            'injection_start',
                            self.lifecycle.injection_values(injection_id, _pty),
                            self.lifecycle.injection_values(injection_id)['injection_outdir'])
                        _lc_hook_done = True
                        if not _hook_ok:
                            self._cleanup_injection()
                            return self._create_error_result(
                                injection_id, 'hooks.injection_start failed',
                                outcome='infrastructure_failure')
                    if self.lifecycle.coproc is not None:
                        if not self.lifecycle.injection_begin(
                                injection_id, _pty):
                            self._cleanup_injection()
                            continue
                except _lifecycle.LifecycleAbort:
                    self._cleanup_injection()
                    raise

            # Execute until injection point
            try:
                self._execute_to_injection_point(instruction_count, hit_instance)
                break  # Success - breakpoint was hit (or stepi/timer completed)
            except CampaignExecutionError as e:
                error_str = str(e)
                pc_hit_attempt = getattr(self, '_pc_trigger_path', None) is not None

                # The machine never reached fim_init: the firmware hung
                # booting (on PolarFire, the HSS stops in its own start-up
                # on a loaded host). Nothing was injected, so boot the same
                # injection again rather than lose it.
                if "fim_init not reached" in error_str and boot_attempt < BOOT_RETRIES:
                    boot_attempt += 1
                    self.logger.info(
                        f"Injection {injection_id}: the machine never reached "
                        f"fim_init, booting it again (attempt {boot_attempt}/"
                        f"{BOOT_RETRIES})")
                    self._cleanup_injection()
                    continue

                # The plugin refused a PC-hit stop. On a machine with several
                # harts and no -icount, another hart can take the next hit
                # while the one that fired is held, and a plain retry meets
                # the same race again. Run the same fault (PC, K, hart,
                # target, bit) once more on gdb's own count instead: every
                # hit stops the whole machine, so the stop is on hit K+1
                # whichever hart takes it. Nothing was injected yet. Not on
                # a firmware boot: there gdb counts from reset, not from
                # fim_init like the plugin (_execute_to_injection_point_
                # breakpoint), so its count would not be the same hit.
                # A fault whose stop was refused, or for which the plugin
                # fired on a hit (early on a counted stop, or on K: its hold
                # can change a timing-dependent guest's path), is pinned: a
                # refusal or a miss on it (the program ending before hit K,
                # the window closing) never draws another point. It runs
                # again as the same fault: a counted stop with the plugin
                # firing on K itself, then gdb's count; on a firmware boot
                # a fresh boot. Past that it is an infrastructure failure.
                refused = "stop off target" in error_str
                miss = any(m in error_str for m in (
                    "dead code path", "without hitting breakpoint",
                    "before reaching target"))
                counted_now = getattr(self, '_pc_hit_count', None) is not None
                if refused and pc_hit_attempt:
                    pinned = True
                if pc_hit_attempt and (getattr(self, '_pc_hit_fired', False)
                                       or self._witness_fired()):
                    pinned = True
                if (pinned and (refused or miss) and not exact_stop
                        and not self.campaign_spec.firmware_path):
                    if counted_now and stop_rung == "counted":
                        stop_rung = "at_k"
                        how = f"with the plugin firing on hit {hit_instance} itself"
                    else:
                        exact_stop = True
                        how = f"on gdb's count of the hits ({self._EXACT_STOP_PATH})"
                    self._record_off_target(
                        injection_id, error_str + f"; running the same fault {how}")
                    self.logger.warning(
                        f"Injection {injection_id}: {error_str}; running the "
                        f"same fault {how}")
                    self._cleanup_injection()
                    continue

                # On the exact path the fault keeps its identity: a stop it
                # cannot reach is an infrastructure failure, never a redraw.
                if exact_stop:
                    if error_str.startswith("infrastructure failure"):
                        raise
                    raise CampaignExecutionError(
                        f"infrastructure failure: the exact stop path "
                        f"({self._EXACT_STOP_PATH}) for hit {hit_instance} of "
                        f"0x{instruction_count:x} failed: {error_str}") from e

                # The plugin says the stop did not land on the drawn instant.
                # Nothing was injected: run the same fault again on a fresh
                # boot instead of writing it somewhere else, and keep the
                # refused stop on record.
                if "stop off target" in error_str and boot_attempt < BOOT_RETRIES:
                    boot_attempt += 1
                    self._record_off_target(injection_id, error_str)
                    self.logger.warning(
                        f"Injection {injection_id}: {error_str}; running it "
                        f"again (attempt {boot_attempt}/{BOOT_RETRIES})")
                    self._cleanup_injection()
                    continue

                if pinned and miss:
                    why = ("in this run; a replayed row of faultlist_csv is pinned"
                           if replayed else
                           "after the plugin fired for it or its stop was refused")
                    raise CampaignExecutionError(
                        f"infrastructure failure: hit {hit_instance} of "
                        f"0x{instruction_count:x} was not reached {why} "
                        f"({error_str}); the fault is kept, not redrawn") from e

                bp_attempt += 1

                # Only retry for dead-code breakpoint misses
                if "dead code path" not in error_str and "without hitting breakpoint" not in error_str:
                    raise  # Not a breakpoint miss, propagate error

                if bp_attempt > max_bp_retries:
                    raise CampaignExecutionError(
                        f"Breakpoint not hit after {max_bp_retries} retries. "
                        f"Last address: 0x{instruction_count:x}. "
                        "The injection window may contain mostly dead code."
                    )

                self.logger.info(
                    f"Injection {injection_id}: breakpoint at 0x{instruction_count:x} "
                    f"not hit (attempt {bp_attempt}/{max_bp_retries}), retrying with new address"
                )

                # Cleanup before retry
                self._cleanup_injection()

                # Replacement draws come from a PRNG keyed on (seed,
                # injection_id), not the campaign PRNG. In the fleet every
                # process rebuilds the same faultlist, so the campaign PRNG
                # sits in the same state everywhere and every retried index
                # drew the SAME replacement (PC, K); sequential runs drew a
                # different one. Keyed per injection, both paths agree and
                # indices stay independent.
                if retry_prng is None:
                    retry_prng = SeededPRNG(
                        seed=_retry_seed(self.campaign_spec.seed or 0, injection_id))
                campaign_prng, self.prng = self.prng, retry_prng
                try:
                    instruction_count = self._select_injection_address()

                    # K is per-PC: re-draw it from the new PC's trip count, else a
                    # stale K from the previous PC can exceed the new PC's hit count
                    # and the breakpoint never reaches the K+1th hit.
                    retry_mode = self.clock.injection_mode
                    pc_trips = self.window_hits.get(instruction_count, 0) if retry_mode == 'breakpoint' else 0
                    if retry_mode == 'breakpoint' and pc_trips > 1:
                        hit_instance = self.prng.randint(0, pc_trips - 1)
                    else:
                        hit_instance = 0
                finally:
                    self.prng = campaign_prng

        # Backend state (e.g. live sp) now exists at the breakpoint stop. Let
        # the campaign re-resolve its target before the flip. The base hook is
        # a no-op (returns None) so a normal faultlist replays its pre-drawn
        # address verbatim -- deterministic replay is preserved. Only
        # .stack-live overrides it: its spec address was drawn from the full
        # reservation with no live sp, so it MUST be re-drawn here inside the
        # live window [sp, __stack_top].
        retargeted = self._post_breakpoint_retarget(target_type, target_name)
        if retargeted is not None:
            target_type, target_name = retargeted

        # Perform fault injection using pre-specified bit position
        # The concrete inject_fault method will pass bit_position to the fault_model
        # Only pass bit_positions for a multi-bit spec, so campaign types
        # whose inject_fault predates it keep their signature.
        _multi = {'bit_positions': bit_positions} if bit_positions else {}
        original_value, faulty_value, injected_bit = self.inject_fault(
            target_name, self.fault_model, bit_position=bit_position, **_multi
        )

        # Create result object
        result = InjectionResult(
            injection_id=injection_id,
            instruction_count=instruction_count,
            target_type=target_type,
            target_name=target_name,
            original_value=original_value,
            faulty_value=faulty_value,
            bit_position=injected_bit,
            bit_positions=list(bit_positions) if bit_positions else None,
            hit_instance=hit_instance,
        )
        self._stamp_target_core(result)  # record injected hart
        # The symbol the point was named by, while the point is the row's.
        if instruction_count == fault_spec.instruction_count:
            result.inject_symbol = getattr(fault_spec, 'inject_symbol', None)
            result.inject_offset = getattr(fault_spec, 'inject_offset', None)
        if exact_stop:
            result.stop_path = self._EXACT_STOP_PATH
        elif getattr(self, '_pc_hit_count', None) is not None:
            result.stop_path = (self._COUNTED_STOP_PATH if stop_rung == "counted"
                                else self._AT_K_STOP_PATH)

        # Continue execution until fim_exit() or timeout
        observable_outputs = self.classification.observable_outputs
        state_capture_function = self.classification.state_capture_function

        # Set breakpoint for state capture if configured
        has_state_capture_bp = False
        self._capture_breakpoint = (False, None, None)
        self._stop_error = None

        # Auto-resolve: if no state_capture_function specified, use fim_exit symbol
        if not state_capture_function and observable_outputs and self.elf_parser:
            try:
                if self.elf_parser.has_symbol('fim_exit'):
                    fim_exit_addr = self.elf_parser.get_symbol_address('fim_exit')
                    state_capture_function = 'fim_exit'
                    self.logger.info(
                        f"Auto-resolved state_capture_function to fim_exit "
                        f"(0x{fim_exit_addr:x})"
                    )
            except Exception as e:
                self.logger.warning(f"Failed to auto-resolve fim_exit: {e}")

        if state_capture_function and observable_outputs:
            try:
                # Resolve symbol -> address when gdb is
                # symbol-less (firmware boot); see _gdb_elf_arg.
                capture_loc = self._resolve_state_capture_location(
                    state_capture_function
                )
                capture_bp = self.gdb.set_breakpoint(capture_loc)
                has_state_capture_bp = True
                self._capture_breakpoint = (
                    True, capture_bp, capture_loc if isinstance(capture_loc, int) else None)
                self.logger.debug(f"Set state capture breakpoint at: {capture_loc}")
            except GDBError as e:
                self.logger.warning(f"Failed to set state capture breakpoint: {e}")

        # Derive UART completion patterns for state capture (fallback if no breakpoint)
        completion_patterns = self._get_completion_patterns() if not has_state_capture_bp else None

        # Launch feeder right before resuming (C code is ready for serial)
        self._launch_serial_feeder()

        # Continue execution and capture output
        uart_output, exit_code, timed_out = self._execute_with_timeout(
            uart_patterns=completion_patterns
        )

        ended_by_output = (self._stop_error is not None
                           or self._ended_by_output(completion_patterns, exit_code, timed_out)
                           or getattr(self, '_ended_by_crash_report', False))

        # If CPU is still alive (exit_code is None, not timed_out), we likely hit
        # a breakpoint (state_capture_function) or UART pattern was detected.
        # Capture observable state while CPU is paused.
        resume_failure = None
        if exit_code is None and not timed_out and not ended_by_output:
            try:
                if self.gdb and self.gdb.is_connected():
                    # CPU is paused - capture observable state now
                    result.observed_state = self._capture_observable_state()

                    # NOTE: state.json is NOT written here.
                    # It will be written after classification, only for SDC outcomes.
                    # This provides ~95% disk savings (only SDC injections get state dumps).

                    # The run ends at fim_exit, with its argument as the
                    # exit code. Anywhere else, resume and let it exit.
                    fim_exit_code = self._exit_code_at_fim_exit()
                    if fim_exit_code is not None:
                        exit_code = fim_exit_code
                        result.exit_code_from_fim_exit = True
                        uart_output = self.qemu.get_uart_output(wait_time=0)
                    else:
                        try:
                            resume_output, resume_exit_code, resume_timed_out = self._execute_with_timeout()
                            # get_uart_output() is the whole boot's buffer, so
                            # the resumed read already contains the earlier part.
                            uart_output = resume_output
                            if resume_exit_code is not None:
                                exit_code = resume_exit_code
                            if resume_timed_out:
                                timed_out = True
                        except CampaignExecutionError as e:
                            # QEMU may have exited during resume - that's expected
                            exited, code = self.qemu.get_exit_status()
                            if exited:
                                exit_code = code
                                uart_output = self.qemu.get_uart_output()
                            else:
                                # The machine is alive and the resume did not
                                # run it to an end: nothing says the program
                                # finished, so no outcome can be read.
                                resume_failure = e

            except Exception as e:
                self.logger.warning(f"Failed to capture state at breakpoint/UART detection: {e}")

        # Detect the icount hang cutoff. The plugin _exit(0)s the
        # QEMU process when the run passes factor x golden_icount, leaving the
        # hang-trigger file behind. A clean process exit otherwise looks like a
        # normal completion, so check the marker and force the TIMEOUT
        # classification (matching SOFIA's hang detection). It is read before
        # a failed resume is raised: once the cutoff ended QEMU, gdb refusing
        # to resume ("The program is not being run") is that end, not a fault
        # of the infrastructure.
        hang_cutoff = self._consume_hang_trigger()
        if resume_failure is not None and not hang_cutoff:
            msg = str(resume_failure)
            if "infrastructure failure" not in msg:
                msg = f"infrastructure failure: resume after the state capture failed: {msg}"
            raise CampaignExecutionError(msg)
        if hang_cutoff:
            timed_out = True
            result.hang_cutoff = True
        elif self._stop_error is not None and not timed_out:
            result.error_message = self._stop_error

        result.exit_code = exit_code
        result.timed_out = timed_out
        self._flag_qemu_self_exit(result)

        # Capture ObservableState fallback (if breakpoint approach didn't capture it)
        if result.observed_state is None and not timed_out and not result.error_message:
            if self.gdb and self.gdb.is_connected():
                result.observed_state = self._capture_observable_state()

                # NOTE: state.json is NOT written here.
                # It will be written after classification, only for SDC outcomes.

        # Cleanup after injection (QEMU may have already exited via fim_exit).
        # The final output is read after it: stopping QEMU lets its readers
        # reach EOF, so the output holds everything the guest printed, with
        # no fixed wait for the reader to catch up.
        self._cleanup_injection()
        uart_output = self._final_uart_output(uart_output)
        result.uart_output = uart_output

        # Write output.txt after execution
        try:
            self.injection_file_writer.write_output(injection_id, uart_output)
        except InjectionFileWriterError as e:
            self.logger.warning(f"Failed to write output.txt for injection {injection_id}: {e}")

        # Record execution time
        result.execution_time = time.time() - start_time

        self.logger.debug(
            f"Injection {injection_id}: {target_type}={target_name}, "
            f"bit={bit_position}, time={result.execution_time:.3f}s"
        )

        return result

    def _final_uart_output(self, uart_output: str) -> str:
        """The run's whole console output, read once QEMU has stopped.

        get_uart_output() always returns the whole boot's buffer; after the
        stop that buffer is complete. A controller that could not read its
        pipes to the end says so (output_complete), and a shorter output
        must not be classified as if it were the program's: that run is an
        infrastructure failure. Without a controller, the output already
        read stands."""
        if not self.qemu:
            return uart_output
        if getattr(self.qemu, "output_complete", True) is False:
            raise CampaignExecutionError(
                "infrastructure failure: QEMU's console output could not be "
                "read to its end")
        try:
            return self.qemu.get_uart_output(wait_time=0)
        except Exception as e:
            self.logger.warning(f"Could not read the final console output: {e}")
            return uart_output

    def _create_error_result(self, injection_id: int, error_msg: str, outcome: str = "error") -> InjectionResult:
        """
        Create an error result for a failed injection.

        Args:
            injection_id: Injection ID.
            error_msg: Error message.

        Returns:
            InjectionResult marked as error.
        """
        result = InjectionResult(
            injection_id=injection_id,
            instruction_count=0,
            target_type="error",
            target_name="none",
            original_value=0,
            faulty_value=0,
            bit_position=0,
        )
        result.error_message = error_msg
        result.outcome = outcome
        return result

    def _get_point_selector(self):
        """Lazily construct the InjectionPointSelector collaborator.

        Import is deferred (module-level would be circular, same reason
        as _get_faultlist_builder). Cached on first use.
        """
        if getattr(self, '_point_selector', None) is None:
            from fim.campaigns.injection_point_selector import InjectionPointSelector
            self._point_selector = InjectionPointSelector(self)
        return self._point_selector

    def _select_injection_point(self) -> int:
        """Select random injection point (instruction count or PC
        address, depending on injection_mode). See
        InjectionPointSelector.select_point for the full docstring
        (moved there; kept here as a thin delegator - FaultlistBuilder
        and tests call this private name directly).
        """
        return self._get_point_selector().select_point()

    def _warn_pc_exclude_scope(self) -> None:
        """PC-exclude scope warning. See
        InjectionPointSelector.warn_pc_exclude_scope for the full
        docstring (moved there; kept here as a thin delegator -
        build_faultlist() and tests call this private name directly).
        """
        self._get_point_selector().warn_pc_exclude_scope()

    def _warn_explicit_pc_in_exclusion(self, addr: int, what: str) -> None:
        """Explicit-PC-in-exclusion precedence warning. See
        InjectionPointSelector.warn_explicit_pc_in_exclusion for the
        full docstring (moved there; kept here as a thin delegator).
        """
        self._get_point_selector().warn_explicit_pc_in_exclusion(addr, what)

    def _injection_pc_exclusions(self):
        """Resolve injection_pc_exclude to [(lo, hi)] PC ranges. See
        InjectionPointSelector.pc_exclusions for the full docstring
        (moved there; kept here as a thin delegator - tests call this
        private name directly).
        """
        return self._get_point_selector().pc_exclusions()

    def _select_injection_address(self) -> int:
        """Select a breakpoint-mode injection address. See
        InjectionPointSelector.select_address for the full docstring
        (moved there; kept here as a thin delegator - tests call this
        private name directly).
        """
        return self._get_point_selector().select_address()


    def _restore_checkpoint(self) -> None:
        """
        Restore from checkpoint if configured.

        Checkpoints dramatically reduce campaign execution time by avoiding
        full QEMU restart for each injection.

        After QEMU loadvm restores a snapshot, the GDB session becomes stale
        because the CPU state has changed. This method reconnects GDB after
        restoring to ensure subsequent operations work correctly.

        Raises:
            CampaignExecutionError: If checkpoint restore or GDB reconnect fails.
        """
        checkpoint_locations = list(self.campaign_spec.checkpoint_locations)
        block_name = self.run_context.ckpt_restore_name
        # Whether this guest resumed from a snapshot rather than reset; the
        # breakpoint arrival path needs to know where GDB starts counting.
        self._restored_from_checkpoint = False

        if not checkpoint_locations and not block_name:
            return

        # icount targets are absolute counts from reset, but after loadvm the
        # plugin counts from the snapshot, so every fault would land
        # icount(checkpoint) instructions late while the row claims the
        # requested count. The checkpoint_locations list therefore does not
        # restore in icount mode (the checkpoint block already refuses icount).
        if not block_name and self.clock.injection_mode == 'icount':
            self.logger.debug(
                "checkpoint_locations ignored in icount mode: targets count "
                "from reset")
            return

        # The checkpoint block's anchor label wins; the
        # checkpoint_locations list keeps its first-entry behavior. Hygiene: wipe every
        # stub breakpoint BEFORE loadvm (G-stub), so nothing stale survives
        # into the restored guest.
        checkpoint_name = block_name or checkpoint_locations[0]
        if block_name:
            try:
                self.gdb.delete_all_breakpoints()
            except Exception as e:
                self.logger.debug("pre-loadvm break-delete: %s", e)

        try:
            self.checkpoint_mgr.restore_checkpoint(checkpoint_name)
            self._restored_from_checkpoint = True
            self.logger.debug(f"Restored checkpoint: {checkpoint_name}")
        except CheckpointError as e:
            if block_name:
                # Under the checkpoint block a failed restore must NEVER
                # degrade to a cold run: the feeder is in skip-handshake
                # mode and a cold guest waits forever for a 'K' that will
                # not come (a 90s-per-injection zombie).
                raise CampaignExecutionError(
                    f"checkpoint restore '{checkpoint_name}' FAILED: {e}. "
                    "Refusing to continue cold.")
            # checkpoint_locations list path: checkpoint doesn't exist yet, run cold
            self.logger.debug(f"Checkpoint not found: {checkpoint_name}: {e}")
            return

        # After loadvm via QMP, the CPU state is restored but GDB's register
        # cache is stale (still shows pre-loadvm values like PC=0x1000).
        # We must disconnect GDB WITHOUT detaching (detach resumes the CPU)
        # and reconnect to get fresh state.
        try:
            # Close GDB connection without sending 'detach' (which resumes CPU)
            self.gdb.disconnect_without_detach()

            time.sleep(0.3)

            # Reconnect GDB (CPU is still stopped at checkpoint), with every
            # cluster bound as on a fresh QEMU: without it only the first
            # cluster resumes after the restore.
            self._attach_gdb()

            pc = self.gdb.get_pc()
            self.logger.debug(f"Checkpoint restored, PC=0x{pc:x}")

            # Verify PC matches expected checkpoint location
            try:
                metadata = self.checkpoint_mgr.get_checkpoint_info(checkpoint_name)
                expected_pc = metadata.get('pc') if isinstance(metadata, dict) else None
            except Exception:
                expected_pc = None

            if (isinstance(expected_pc, int) and pc != expected_pc
                    and self._some_thread_at(expected_pc)):
                # The selected thread is not the one the anchor stopped
                # (a multi-cluster board selects the target hart, and the
                # first thread read can be another cluster's); another
                # thread sits at the anchor, so the restore is right.
                pc = expected_pc
            if isinstance(expected_pc, int) and pc != expected_pc:
                if pc == 0x1000:
                    raise CampaignExecutionError(
                        f"Checkpoint restore failed: PC=0x{pc:x} (reset vector) "
                        f"instead of expected 0x{expected_pc:x}. "
                        "This usually means the qcow2 snapshot file is missing. "
                        "Re-run the golden run to create it."
                    )
                else:
                    self.logger.warning(
                        f"PC mismatch after checkpoint restore: "
                        f"got 0x{pc:x}, expected 0x{expected_pc:x} "
                        f"(threads {' '.join(self.gdb.thread_states()) or 'unknown'})"
                    )

        except GDBError as e:
            self.logger.error(f"GDB read failed after checkpoint restore: {e}")
            raise CampaignExecutionError(
                f"Failed to verify checkpoint restore: {e}"
            )

    def _some_thread_at(self, address: int) -> bool:
        """True when some GDB thread is stopped at `address`."""
        try:
            states = self.gdb.thread_states()
        except Exception:
            return False
        if not isinstance(states, (list, tuple)):
            return False
        for entry in states:
            _, _, rest = str(entry).partition(":")
            state, _, addr = rest.partition("@")
            try:
                if state == "stopped" and int(addr, 16) == address:
                    return True
            except ValueError:
                continue
        return False

    def _execute_to_injection_point(self, target_instruction: int, hit_instance: int = 0) -> None:
        """
        Execute until injection point is reached.

        Four modes are supported:
        - icount mode (SOFIA approach, recommended): plugin automatically pauses at target instruction
        - breakpoint mode (fast, reliable): set GDB breakpoint at random address, continue until hit
        - timer mode (fast but unreliable): continue for random time, then interrupt
        - stepi mode (slow): step instructions one at a time

        In icount mode, the QEMU plugin was configured with mode=breakpoint,target=N
        when QEMU started. The plugin counts instructions and pauses the CPU when
        the Nth instruction executes. GDB just continues until the plugin triggers.
        This is the most reliable method (deterministic, no timing issues, no dead code misses).

        In breakpoint mode, a random .text address is selected and a GDB breakpoint is set.
        The CPU continues execution and stops instantly when it hits the breakpoint.

        In timer mode, the instruction count is mapped to a time duration using
        the configurable timer_scale_factor. The CPU continues execution for
        that duration, then is interrupted. The fault happens at whatever
        instruction the CPU reached when interrupted.

        In stepi mode, the CPU steps exactly target_instruction steps via GDB
        stepi commands. This is slow over the network but deterministic.

        Args:
            target_instruction: For icount/stepi/timer modes: instruction count target.
                              For breakpoint mode: memory address to set breakpoint at.
            hit_instance: Breakpoint mode only. 0-based hit of the PC to fire on
                          (GDB ignore-count). 0 = first hit. >0 spreads injections
                          across a loop's iterations. Ignored by other modes.

        Raises:
            CampaignExecutionError: If program exits before reaching injection point
                                    or execution fails.
        """
        if target_instruction <= 0:
            return

        injection_mode = self.clock.injection_mode

        if injection_mode == "breakpoint":
            self._execute_to_injection_point_breakpoint(target_instruction, hit_instance)
            # In breakpoint mode the target IS the PC, and hit_instance says
            # which trip through it we stopped on.
            self._record_marker_readback(target_instruction, hit_instance)
        elif injection_mode == "icount":
            self._execute_to_injection_point_icount(target_instruction)
            self._record_marker_readback(self._stopped_pc(), 0)
        elif injection_mode == "timer":
            self._execute_to_injection_point_timer(target_instruction)
            self._record_marker_readback(self._stopped_pc(), 0)
        elif injection_mode == "stepi":
            self._execute_to_injection_point_stepi(target_instruction)
            self._record_marker_readback(self._stopped_pc(), 0)
        else:
            raise CampaignExecutionError(
                f"Invalid injection_mode '{injection_mode}'. "
                f"Valid modes: 'breakpoint', 'icount', 'timer', 'stepi'"
            )

    def _injection_witnesses(self):
        """Compute the effective injection-time witness
        set once, at setup, from observable_outputs.record_at_injection
        (group default, per-variable override with the SAME key name),
        compare: false (witness-only variables). Returns a list of {name,
        type} dicts in declaration order, deduped by name. Every
        surprising combination warns HERE, before injection 1."""
        cached = getattr(self, '_witnesses_cache', None)
        if cached is not None:
            return cached
        variables = self.classification.variables()
        group = self.classification.record_at_injection
        witnesses, names = [], set()
        if group:
            for v in variables:
                name = v.get('name')
                if not name:
                    continue
                if v.get('record_at_injection') is False:
                    continue
                if name in names:
                    self.logger.warning(
                        "record_at_injection: duplicate variable '%s' "
                        "deduplicated", name)
                    continue
                names.add(name)
                witnesses.append({'name': name, 'type': v.get('type')})
            if variables and not witnesses:
                self.logger.warning(
                    "record_at_injection: true but every variable opts out; "
                    "no witnesses will be recorded")
        else:
            if any(v.get('compare') is False for v in variables):
                self.logger.warning(
                    "compare: false has no effect without "
                    "record_at_injection: true (witness-only variables are "
                    "only read at injection time)")
        for v in variables:
            if v.get('record_at_injection') is False and v.get('compare') is False:
                self.logger.warning(
                    "observable '%s' has record_at_injection: false AND "
                    "compare: false: dead entry, it does nothing",
                    v.get('name'))
        self._witnesses_cache = witnesses
        return witnesses

    def _effective_precise_stop_margin(self, relative_target: int) -> int:
        """How far ahead of the target to ask for precise stops, or 0.

        Precise stops cost run time and almost all of it is spent before the
        injection point, where nothing stops, so the mode only has to cover
        the final stretch. Two things can rule that out:

        A plugin that cannot signal. Unknown arguments are discarded without
        complaint, so sending the signal to an older plugin would leave
        nothing to switch the mode on, and the run would end up LESS precise
        than if the key had never been set. Refusing the margin keeps the
        run fully precise, which is the safe direction to fail in.

        A target inside the margin. There is no fast stretch to save, and an
        early switch would only add a round trip.
        """
        margin = self.clock.precise_stop_margin
        if margin <= 0:
            return 0

        # Measured on fibonacci, three injections, same seed: without the
        # margin the stops landed on 0x800001ca, 0x800001c8 and 0x800001d6;
        # with it, on 0x800001b6 all three. Turning the mode on mid-run does
        # not undo the chaining already built between translation blocks, so
        # a hot loop keeps running the blocks it made earlier, at the size it
        # made them, and the stop collapses onto one address again. That is
        # the very problem one-insn-per-tb exists to prevent.
        #
        # Pausing the machine first to force the loop to be re-entered does
        # not work either: the campaign is already using QMP to catch the
        # trigger, and a second pause on that socket fails the injection.
        #
        # Holding the vCPU at the signal does not rescue it either. The
        # plugin blocks inside its callback there, exactly as it does at the
        # target, so the flag is flipped while execution is out of the chain
        # and released afterwards. Measured: the stops still collapse onto
        # one address. Breaking the chain at one instruction is not enough
        # when the blocks it was built from are still in the cache and get
        # chained again as soon as the loop comes round.
        #
        # And the ceiling is low even if someone makes it work. From the
        # measured per-instruction costs, a margin of 50k instructions would
        # bring a 69M-instruction run from 1090ms back to 637ms of emulation,
        # recovering nearly all of it. But the injection around that
        # emulation takes 11.8s, so the run goes from 12.9s to 12.4s: 3.5%,
        # and nothing at all on a short benchmark. Whatever is worth
        # optimising here is in the start-up and the GDB handshake, not in
        # how the instructions are grouped.
        #
        # Nor is there a trade to weigh: the same campaign timed 36.1s and
        # 35.4s without the margin against 35.4s and 35.6s with it, which is
        # inside the noise. Each injection spends about 11.8s bringing a
        # simulator up, stopping it through GDB and tearing it down, and
        # milliseconds emulating a short benchmark, so translation block
        # size is not what the time goes on. The key stays inert unless a
        # config opts in explicitly.
        if not self.clock.precise_stop_margin_forced:
            self.logger.warning(
                "precise_stop_margin ignored: switching precise stops on "
                "mid-run does not break the translation-block chaining "
                "already built, so stops collapse onto one address. The run "
                "stays fully precise instead.")
            return 0

        if "prearm_icount" not in getattr(self, "_plugin_features", set()):
            self.logger.warning(
                "precise_stop_margin ignored: the installed simulator's icount "
                "plugin does not support prearm_icount. Update hfim-sim-qemu "
                "to use it; the run stays fully precise.")
            return 0
        if relative_target <= margin:
            return 0
        return margin

    def _stopped_pc(self) -> int:
        """Where execution actually stopped, for the witness record.

        The other modes ask for an instant rather than an address, so unlike
        breakpoint mode there is no PC to pass in: read it off the halted
        machine. A failure here must not cost the injection, so it degrades
        to 0 and the row still gets written."""
        try:
            pc = self.gdb.get_pc()
        except Exception as e:
            self.logger.debug("witness: could not read pc: %s", e)
            return 0
        # Same read serves the results row, so the stop is recorded even
        # when no witnesses were asked for.
        self._last_actual_pc = pc
        return pc

    def _record_marker_readback(self, target_pc: int, hit_instance: int) -> None:
        """Witness every symbol in the effective set
        (see _injection_witnesses) at the injection stop, BEFORE the fault
        is applied. Every injection_mode records: the machine is halted at
        the injection point in all of them, and only the PC column differs
        (breakpoint knows it up front, the rest read it off the target). One CSV row per witness per injection, format=2:
        format,symbol,pc,hit_instance,size,size_source,truncated,raw_hex,value,typed_value
        raw_hex is the authoritative record (byte identity across replays
        is the determinism witness); value renders integers of 1/2/4/8
        bytes; typed_value renders via the declared or DWARF type when one
        exists. Never raises: any failure logs a warning and writes an
        error row so replay diffs stay honest."""
        witnesses = self._injection_witnesses()
        if not witnesses:
            return
        import os as _os
        path = _os.path.join(str(self.output_dir), 'marker_readback.csv')
        new_file = not _os.path.exists(path)
        try:
            fh = open(path, 'a')
        except Exception as e:
            self.logger.warning('marker readback: cannot open %s: %s', path, e)
            return
        with fh:
            if new_file:
                fh.write('format,symbol,pc,hit_instance,size,size_source,'
                         'truncated,raw_hex,value,typed_value\n')
            for w in witnesses:
                name = w['name']
                try:
                    size_source = 'elf'
                    truncated = 'no'
                    addr, st_size, _isdata = self.elf_parser.get_object_symbol(name)
                    size = st_size
                    if not size:
                        size, size_source = 4, 'fallback'
                    if size > 64:
                        size, truncated = 64, 'yes'
                    raw = self.gdb.read_memory(addr, size)
                    value = ''
                    if size in (1, 2, 4, 8):
                        value = str(int.from_bytes(raw, 'little'))
                    typed = ''
                    rtype = w.get('type')
                    if not rtype:
                        try:
                            rtype = self.elf_parser.get_variable_info(name).get('type')
                        except Exception:
                            rtype = None
                    if rtype:
                        try:
                            from fim.analysis.observable_state import ObservableState
                            parsed = ObservableState._parse_value(raw, rtype, size)
                            typed = '"%s"' % parsed if isinstance(parsed, list) else str(parsed)
                        except Exception:
                            typed = ''
                    fh.write('2,%s,0x%x,%d,%d,%s,%s,%s,%s,%s\n' % (
                        name, target_pc, hit_instance, size, size_source,
                        truncated, raw.hex(), value, typed))
                except Exception as e:
                    self.logger.warning('marker readback failed (%s): %s', name, e)
                    fh.write('2,%s,0x%x,%d,,,,,,error\n' % (name, target_pc, hit_instance))

    def _execute_to_injection_point_breakpoint(self, target_address: int, hit_instance: int = 0) -> None:
        """
        Execute to injection point using GDB breakpoint (fast, reliable).

        Sets a GDB breakpoint at the target address, then continues execution.
        The CPU stops instantly when it hits the breakpoint instruction.
        If the address is never executed (dead code path), the program will
        exit without hitting the breakpoint, and an error is raised.

        Args:
            target_address: Memory address to set breakpoint at.
            hit_instance: 0-based hit of the PC to fire on (GDB ignore-count).
                          0 = first hit (the default). >0 lets the breakpoint pass
                          the first K hits, so a PC inside a loop fires on the
                          (K+1)th iteration. Mirrors SOFIA's FUNCTION_INSTANCE.

        Raises:
            CampaignExecutionError: If breakpoint fails, program exits before
                                    hitting breakpoint (dead code path), or
                                    execution fails.
        """
        # Set when the stop is the plugin's pause (QMP) with the hart on the
        # point, where GDB's current thread is QEMU's own choice, not
        # necessarily the hart the plugin holds (_record_arrival).
        self._stop_by_pause = False
        drawn_hit = hit_instance
        self.logger.debug(
            f"Breakpoint mode: setting breakpoint at 0x{target_address:x} "
            f"(hit_instance={hit_instance})"
        )

        # For serial_pty benchmarks the injection breakpoint sits past the UART
        # handshake (e.g. the PID loop). The firmware blocks in uart_getc waiting
        # for the feeder's ACK before it can reach the breakpoint, so the feeder
        # must already be running here. The later _launch_serial_feeder() call is
        # idempotent, so this does not double-launch.
        if self.qemu_view.serial_pty:
            self._launch_serial_feeder()

        # Continue execution until breakpoint is hit
        # NOTE: Do NOT pass completion_patterns here. During the "get to injection
        # point" phase, we only care about breakpoint-hit or program exit.
        # UART patterns would cause false "success" when the program finishes
        # before hitting the breakpoint, leaving the CPU in a dying state where
        # register reads fail.
        # The default per-command timeout (5s) was sized for K=0 breakpoints that
        # fire on the first hit. With ignore-count spread, K can be thousands
        # of hits deep (e.g. K=2006 of a 4096-trip inner-loop PC); GDB/TCG checks
        # the breakpoint on every intervening hit, so arrival legitimately takes
        # longer than a single-command budget. Use the golden execution time (the
        # workload's full wall clock) scaled up, with a sane floor, so a real
        # never-fire still times out but a deep-but-valid K is allowed to arrive.
        golden_t = getattr(self, 'golden_execution_time', None) or 0.0
        # serial_pty benchmarks launch a PyBullet feeder per injection; under
        # fleet concurrency (N workers each start their own sim) the feeder can
        # take far longer than an isolated golden to begin feeding. Breakpoint
        # mode with no checkpoints never records golden_execution_time, so the
        # scaled term collapses and the timeout falls to the flat floor -- the
        # firmware, still blocked in uart_getc waiting for a contended feeder,
        # never reaches the breakpoint and the injection fails with 0 executed
        # instructions. Give serial_pty a larger floor for the arrival phase.
        # A board that boots firmware before the program says how long that
        # may take (board.yaml emulation.boot_seconds). Undeclared, a
        # firmware boot keeps the 90 s floor it always had.
        declared_boot = _board.boot_seconds(self.config)
        if self.qemu_view.serial_pty:
            arrival_floor = 90.0
        elif declared_boot is not None:
            arrival_floor = max(30.0, declared_boot)
        elif self.campaign_spec.firmware_path:
            arrival_floor = 90.0
        else:
            arrival_floor = 30.0
        bp_arrival_timeout = max(arrival_floor, golden_t * 10.0)
        # On the exact path (a refused PC-hit stop run again on gdb's count)
        # every hit before the drawn one is a machine stop: budget for each.
        if getattr(self, '_exact_stop', False):
            bp_arrival_timeout = max(
                bp_arrival_timeout,
                arrival_floor + hit_instance * EXACT_STOP_SECONDS_PER_HIT)

        # K was drawn from the golden's per-PC hits between fim_init and
        # fim_exit (the plugin only counts inside that window), but GDB's
        # ignore-count counts every hit from wherever the guest is now. From
        # reset that includes hits before fim_init, so a PC shared with boot
        # code (uart_putc, memcpy) would fire on the wrong iteration, possibly
        # before the window opened. Run to fim_init first so both count from
        # the same place. A restored checkpoint skips this step, and
        # so does a firmware boot: HSS runs its own embedded payload, whose
        # fim_init need not sit where the driver ELF says it does.
        window_pc = None
        if (not getattr(self, '_restored_from_checkpoint', False)
                and not self.campaign_spec.firmware_path):
            window_pc = self._run_to_window_start(bp_arrival_timeout)
        elif (self.campaign_spec.firmware_path
                and not getattr(self, '_restored_from_checkpoint', False)):
            # gdb counts a firmware boot's hits from reset. A loader that
            # starts on the target has that first hit pending, and gdb steps
            # over it unreported. It is a window hit only when the loader
            # starts on fim_init itself, where the window opens; a visit
            # before fim_init is outside it, as in the golden, and stays
            # uncounted.
            try:
                start_pc = self.gdb.get_pc()
            except GDBError:
                start_pc = None
            init = (self.elf_parser.get_symbol_address('fim_init')
                    if self.elf_parser and self.elf_parser.has_symbol('fim_init')
                    else None)
            if start_pc is not None and start_pc == init:
                window_pc = start_pc
        if window_pc is not None and window_pc == target_address:
            # Already stopped on the target's first window hit. GDB does not
            # report a breakpoint at the PC it resumes from, so arming one
            # here would skip this hit: count it as hit 0 instead.
            if hit_instance == 0:
                try:
                    self._last_actual_pc = self.gdb.get_pc()
                except GDBError:
                    pass
                return
            hit_instance -= 1

        # A large hit instance was armed in the plugin when QEMU started:
        # it counts the hits and holds the machine on the K-th, so gdb only
        # has to take the next one, the (K+1)th, as an ignore count of K
        # would. A counted stop (_COUNTED_STOP_PATH) fires a few hits early
        # and gdb counts the rest from the exact count the plugin recorded.
        counted = getattr(self, '_pc_hit_count', None)
        if self._pc_trigger_path:
            what = f"hit {counted[1] if counted else hit_instance} of 0x{target_address:x}"
            self._run_to_plugin_trigger(
                self._pc_trigger_path, bp_arrival_timeout, what)
            hit_instance = 0
            if counted:
                hits = counted[1]
                done, _over, _closed = self._witness_pc_hits()
                try:
                    pc_now = self.gdb.get_pc()
                except GDBError as e:
                    raise CampaignExecutionError(
                        f"infrastructure failure: stop at {what} unverified: "
                        f"no PC at the pause: {e}") from e
                if done == hits and pc_now == target_address:
                    # The pause is the stop before hit K+1 itself.
                    self._certify_pc_hit_count(target_address, pc_now, what)
                    self._last_actual_pc = pc_now
                    self._stop_by_pause = True
                    return
                # gdb steps the thread it resumes over a breakpoint at its
                # own PC without reporting it: that hit runs uncounted.
                hit_instance = hits - done - (1 if pc_now == target_address else 0)
                if hit_instance < 0:
                    raise CampaignExecutionError(
                        f"infrastructure failure: stop off target at {what}: "
                        f"the plugin counted {done} hits at the pause")
            else:
                # The pause can land with the hart on the target itself (a
                # loop head, at the end of a block): hit K is done and K+1
                # is next, so this is the stop. gdb would step this hart
                # over a breakpoint here without counting it, a hit late.
                try:
                    pc_now = self.gdb.get_pc()
                except GDBError:
                    pc_now = None
                if pc_now == target_address:
                    self._last_actual_pc = pc_now
                    self._stop_by_pause = True
                    return

        # Set GDB breakpoint at random address. ignore_count=hit_instance makes
        # GDB skip the first K hits and stop on the (K+1)th, spreading the
        # injection across a loop's iterations.
        try:
            bp_num = self.gdb.set_breakpoint(
                f"*0x{target_address:x}", ignore_count=hit_instance,
                hardware=bool(getattr(self, '_ckpt', None))
                or self.clock.hardware_breakpoints,
            )
            self.logger.debug(
                f"Breakpoint {bp_num} set at 0x{target_address:x} "
                f"(ignore_count={hit_instance})"
            )
        except GDBError as e:
            raise CampaignExecutionError(
                f"Failed to set breakpoint at 0x{target_address:x}: {e}"
            )

        # A program that ends before the drawn hit is a miss. Where QEMU
        # exits on its own (sifive_test, PSCI) that shows as the exit; on a
        # board with no exit device (board.yaml emulation.exit_device: none)
        # it would only show as the arrival timeout, so there arrival also
        # stops at fim_exit.
        # The drawn hit lies inside the golden's [fim_init, fim_exit) window
        # on every board, so arrival also stops at fim_exit wherever the
        # program defines it: a target the program still runs while it
        # shuts down is not taken for the drawn hit. A firmware boot runs
        # its own payload, whose fim_exit need not be the ELF's.
        exit_addr = (None if (_board.has_exit_device(self.config)
                              and self.campaign_spec.firmware_path)
                     else self._fim_exit_addr())
        exit_bp = None
        if exit_addr is not None and exit_addr != target_address:
            try:
                exit_bp = self.gdb.set_breakpoint(f"*0x{exit_addr:x}")
            except GDBError:
                exit_bp = None

        try:
            stop_reason = self.gdb.continue_execution(timeout=bp_arrival_timeout)
            self.logger.debug(
                f"Breakpoint arrival: bp=0x{target_address:x} K={hit_instance} "
                f"stop_reason={stop_reason!r}"
            )
        except GDBError as e:
            # Clean up breakpoint before raising
            for bp in (bp_num, exit_bp):
                if bp is None:
                    continue
                try:
                    self.gdb.delete_breakpoint(bp)
                except GDBError:
                    pass

            # Check if QEMU exited
            exited, exit_code = self.qemu.get_exit_status()
            if exited:
                raise CampaignExecutionError(
                    f"Program exited (code={exit_code}) without hitting breakpoint "
                    f"at 0x{target_address:x}. Address may be in dead code path."
                )
            raise CampaignExecutionError(
                f"Failed to continue to breakpoint at 0x{target_address:x}: {e}"
                f"{self._arrival_failure_context()}"
            )

        if exit_bp is not None:
            ended = isinstance(self.gdb.exit_code_at(exit_addr), int)
            for bp in ((bp_num, exit_bp) if ended else (exit_bp,)):
                try:
                    self.gdb.delete_breakpoint(bp)
                except GDBError:
                    pass
            if ended:
                raise CampaignExecutionError(
                    f"Program reached fim_exit without hitting breakpoint "
                    f"at 0x{target_address:x} (hit {hit_instance} does not "
                    f"occur in this run)")

        # Check if we hit the breakpoint or if program exited
        if stop_reason in ("qemu-exited", "exited", "exited-normally", "target-disconnected"):
            # Clean up breakpoint
            try:
                self.gdb.delete_breakpoint(bp_num)
            except GDBError:
                pass

            raise CampaignExecutionError(
                f"Program exited ({stop_reason}) without hitting breakpoint "
                f"at 0x{target_address:x}. Address may be in dead code path."
            )

        if "breakpoint-hit" not in stop_reason and "breakpoint" not in stop_reason.lower():
            # Stopped somewhere other than the breakpoint (arrival timeout,
            # UART pattern, signal). Injecting here would record the fault
            # against (PC, K) while it actually landed wherever the CPU was.
            try:
                self.gdb.delete_breakpoint(bp_num)
            except GDBError:
                pass
            if stop_reason == "timeout":
                # Same handling as a dead-code miss: the retry loop redraws.
                raise CampaignExecutionError(
                    f"Arrival window ended without hitting breakpoint at "
                    f"0x{target_address:x} (K={hit_instance})")
            raise CampaignExecutionError(
                f"Stopped for reason '{stop_reason}' instead of the breakpoint "
                f"at 0x{target_address:x}; not injecting at an unknown point")

        # Verify PC matches expected breakpoint address (within reason - could be off by a few bytes)
        try:
            actual_pc = self.gdb.get_pc()
            self._last_actual_pc = actual_pc
            self.logger.debug(
                f"Breakpoint hit: PC=0x{actual_pc:x}, "
                f"expected=0x{target_address:x}"
            )

        except GDBError:
            actual_pc = None
        # Allow small deviation (RISC-V compressed instructions cause +2 byte
        # offsets). Anything further is a different instruction, and the
        # row would claim a PC the fault never landed on.
        if actual_pc is not None and abs(actual_pc - target_address) > 4:
            try:
                self.gdb.delete_breakpoint(bp_num)
            except GDBError:
                pass
            raise CampaignExecutionError(
                f"PC deviation: expected 0x{target_address:x}, got "
                f"0x{actual_pc:x} (diff={actual_pc - target_address} bytes); "
                f"not injecting at the wrong instruction")

        # The window can close between the plugin's pause and this stop
        # (a guest whose timing the hold changed runs into fim_exit): the
        # plugin records it, on a counted stop and on the on-K trigger alike
        # (a firmware boot). A stop after it is outside the window. The
        # witness is read again in full here: one that cannot be read, a
        # record missing or a record the plugin could not write is no
        # evidence that the window is still open, and the stop is refused.
        try:
            if self._pc_trigger_path and getattr(self, '_stop_witness_path', None):
                self._check_stop_witness(
                    self._pc_trigger_path, f"hit {drawn_hit} of 0x{target_address:x}")
            if counted:
                self._certify_pc_hit_count(
                    target_address, actual_pc,
                    f"hit {counted[1]} of 0x{target_address:x}")
        except CampaignExecutionError:
            try:
                self.gdb.delete_breakpoint(bp_num)
            except GDBError:
                pass
            raise

        # Remove breakpoint to avoid interfering with post-injection execution
        try:
            self.gdb.delete_breakpoint(bp_num)
            self.logger.debug(f"Removed breakpoint {bp_num}")
        except GDBError as e:
            self.logger.warning(f"Failed to remove breakpoint {bp_num}: {e}")

    def _flag_qemu_self_exit(self, result) -> None:
        """Exit code 1 is the benchmark's own detection only when fim_exit
        produced it. QEMU also exits 1 on its own errors (a failed loadvm,
        a bad option), which the classifier would read as DETECTED. When
        QEMU printed its own error, the run measured nothing."""
        if result.error_message or result.exit_code is None:
            return
        # Read from fim_exit's argument at its breakpoint, with QEMU still
        # running: the benchmark's own value, whatever QEMU printed.
        if getattr(result, "exit_code_from_fim_exit", False):
            return
        if result.exit_code < 0:
            # Popen reports death by signal as -N. The guest cannot kill QEMU
            # (a guest fault traps inside the guest), so SIGSEGV/SIGABRT/
            # SIGKILL here is QEMU or the host failing. Otherwise it would fall
            # through the classifier's `exit_code > 1` test and read as
            # MASKED or SDC.
            result.error_message = (
                f"infrastructure failure: QEMU was killed by signal "
                f"{-result.exit_code}")
            return
        if result.exit_code > 128 and not getattr(result, "hang_cutoff", False) \
                and getattr(self.qemu, "docker_image", None):
            # Under the docker runtime the code is the `docker run`
            # client's, which reports a QEMU killed by signal N as 128+N
            # (docker kill: 137, a segfault: 139). A guest's own code can
            # be the same number (fim_exit(137)), so the code alone cannot
            # tell them apart: QEMU says on QMP when the guest asked it to
            # stop, and a killed QEMU never does.
            try:
                asked = self.qemu.guest_shutdown_reported()
            except Exception:
                asked = None
            if asked is False:
                result.error_message = (
                    f"infrastructure failure: QEMU was killed by signal "
                    f"{result.exit_code - 128} (docker run exited "
                    f"{result.exit_code}, and QEMU reported no guest shutdown)")
            return
        if result.exit_code != 1:
            return
        err = None
        try:
            err = self.qemu.qemu_error_line() if self.qemu else None
        except Exception:
            err = None
        if err:
            result.error_message = (
                f"infrastructure failure: QEMU exited 1 on its own error: {err}")

    def _run_to_window_start(self, timeout: float) -> Optional[int]:
        """Stop the guest at fim_init, where the golden's hit window opens,
        and return its address. None (and no stop) when the ELF has no
        fim_init: such benchmarks count from reset."""
        try:
            fim_init = self.elf_parser.get_symbol_address("fim_init") \
                if self.elf_parser else None
        except Exception:
            fim_init = None
        if not fim_init:
            self.logger.debug("no fim_init symbol: hit count starts at reset")
            return None
        try:
            bp = self.gdb.set_breakpoint(
                f"*0x{fim_init:x}",
                hardware=self.clock.hardware_breakpoints)
        except GDBError as e:
            raise CampaignExecutionError(
                f"Failed to set the fim_init window breakpoint: {e}")
        try:
            reason = self.gdb.continue_execution(timeout=timeout)
        except GDBError as e:
            raise CampaignExecutionError(
                f"Guest never reached fim_init (0x{fim_init:x}): {e}")
        finally:
            try:
                self.gdb.delete_breakpoint(bp)
            except GDBError:
                pass
        if "breakpoint" not in str(reason).lower():
            raise CampaignExecutionError(
                f"Stopped for reason '{reason}' before reaching fim_init "
                f"(0x{fim_init:x})")
        return fim_init

    def _execute_to_injection_point_timer(self, target_instruction: int) -> None:
        """
        Execute to injection point using timer-based approach (fast).

        Maps the target instruction count to a time duration using
        timer_scale_factor, then continues execution for that time
        and interrupts the CPU.

        Args:
            target_instruction: Number of instructions to reach (mapped to time).

        Raises:
            CampaignExecutionError: If execution fails or QEMU exits before interrupt.
        """
        import time

        # Map instruction count to time duration
        timer_scale_factor = self.clock.timer_scale_factor
        duration = target_instruction * timer_scale_factor

        self.logger.debug(
            f"Timer mode: continuing for {duration:.6f}s "
            f"(~{target_instruction} instructions at {timer_scale_factor} s/inst)"
        )

        # Start execution (non-blocking: send continue without waiting for stop)
        try:
            self.gdb.continue_async()
        except GDBError as e:
            raise CampaignExecutionError(f"Failed to continue execution: {e}")

        # Sleep for the target duration while CPU runs
        time.sleep(duration)

        # Check if QEMU exited during continue (program finished)
        exited, exit_code = self.qemu.get_exit_status()
        if exited:
            raise CampaignExecutionError(
                f"Program exited (code={exit_code}) during timer continue, "
                f"before interrupt at ~{target_instruction} instructions"
            )

        # Interrupt the CPU to pause execution at the injection point
        try:
            stop_reason = self.gdb.interrupt_execution()
            self.logger.debug(f"Interrupted execution, stop reason: {stop_reason}")
        except GDBError as e:
            # Check if QEMU exited during interrupt
            exited, exit_code = self.qemu.get_exit_status()
            if exited:
                raise CampaignExecutionError(
                    f"Program exited (code={exit_code}) before interrupt"
                )
            raise CampaignExecutionError(f"Failed to interrupt execution: {e}")

        # Check if program exited during interrupt wait
        if stop_reason in ("qemu-exited", "exited", "exited-normally", "target-disconnected"):
            raise CampaignExecutionError(
                f"Program exited ({stop_reason}) during timer continue, "
                f"before interrupt at ~{target_instruction} instructions"
            )

        # Log final PC for verification
        try:
            pc = self.gdb.get_pc()
            self.logger.debug(f"Injection point reached (timer mode), PC=0x{pc:x}")
        except GDBError:
            pass

    def _execute_to_injection_point_stepi(self, target_instruction: int) -> None:
        """
        Execute to injection point using stepi loop (slow, backward-compatible).

        Steps the CPU one instruction at a time using GDB's stepi command.
        Checks for QEMU exit after each step.

        Args:
            target_instruction: Number of instructions to step from checkpoint.

        Raises:
            CampaignExecutionError: If program exits before reaching target
                                    or stepping fails.
        """
        self.logger.debug(
            f"Stepi mode: stepping {target_instruction} instructions to injection point"
        )

        for i in range(target_instruction):
            # Check if QEMU has exited (program finished before target)
            exited, exit_code = self.qemu.get_exit_status()
            if exited:
                raise CampaignExecutionError(
                    f"Program exited (code={exit_code}) after {i} instructions, "
                    f"before reaching injection point at instruction {target_instruction}"
                )

            try:
                self.gdb.step_instruction()
            except GDBError as e:
                # Check if QEMU exited during the step
                exited, exit_code = self.qemu.get_exit_status()
                if exited:
                    raise CampaignExecutionError(
                        f"Program exited (code={exit_code}) during step {i}/{target_instruction}"
                    )
                raise CampaignExecutionError(
                    f"GDB step failed at instruction {i}/{target_instruction}: {e}"
                )

        # Log final PC for verification
        try:
            pc = self.gdb.get_pc()
            self.logger.debug(
                f"Reached injection point after {target_instruction} steps, PC=0x{pc:x}"
            )
        except GDBError:
            pass

    def _arm_pc_hit_trigger(self, pc_hit: Optional[Tuple[int, int]]) -> None:
        """Configure this injection's QEMU for a breakpoint-mode hit instance.

        A gdb ignore count stops the machine on every hit before the
        K-th: fine for a few, hopeless for a hot loop PC hit hundreds of
        thousands of times. From PC_TRIGGER_MIN_HITS on, the plugin
        counts the hits inside QEMU and fires on the K-th; gdb only
        takes the next one (_execute_to_injection_point_breakpoint).
        Below it, or without the plugin, nothing changes. On a firmware
        boot every gdb stop is slow (polled), so there any K > 0 goes to
        the plugin.
        """
        self._pc_trigger_path = None
        self._stop_witness_path = None
        self._pc_hit_count = None
        self._pc_hit_fired = False
        self.qemu.plugin_path = None
        self.qemu.plugin_args = ""
        min_hits = (PC_TRIGGER_MIN_HITS_FIRMWARE if _board.multi_cluster(self.config)
                    else PC_TRIGGER_MIN_HITS)
        if pc_hit is not None and pc_hit[1] >= min_hits:
            # A packaged simulator says what its plugin understands; an older
            # plugin would ignore target_pc without a word and the trigger
            # would never come. Without a package there is no such list.
            features = getattr(self, '_plugin_features', set())
            supported = (not getattr(self, '_qemu_sim_package', False)
                         or 'pc_hit_trigger' in features)
            # pc_hit_count is also the plugin that runs the markers' callbacks
            # before the target's, so it counts a target at fim_init's own
            # address from its first visit, as the golden's window does.
            marker_order = 'pc_hit_count' in features
            # Whether it may fire early (a counted stop): not on a firmware
            # boot, where gdb counts from reset.
            counts = (marker_order and 'stop_witness' in features
                      and not self.campaign_spec.firmware_path)
            # An older plugin counts such a target from its second visit,
            # one late against the golden's window; gdb counts it instead.
            init = (self.elf_parser.get_symbol_address('fim_init')
                    if self.elf_parser and self.elf_parser.has_symbol('fim_init') else None)
            at_init = (not marker_order and init is not None and pc_hit[0] == init
                       and supported)
            if at_init:
                supported = False
            if self._pc_trigger_plugin and supported:
                pc, hits = pc_hit
                self._pc_trigger_path = self._trigger_file("fim_pc_", ".trigger")
                self.qemu.plugin_path = self._pc_trigger_plugin
                witness = self._stop_witness_arg(self._pc_trigger_path)
                fire = hits
                # A counted stop: fire PC_HIT_COUNT_MARGIN hits early with
                # every hit up to K recorded, gdb counting the rest (on the
                # at_k rung of a retry, on K itself). Not on a firmware boot,
                # where gdb counts from reset.
                if counts:
                    if getattr(self, '_stop_rung', "counted") == "counted":
                        fire = max(1, hits - PC_HIT_COUNT_MARGIN)
                    self._pc_hit_count = (fire, hits)
                    witness += f",target_pc_last={hits}"
                self.qemu.plugin_args = (
                    f"target_pc=0x{pc:x},target_pc_hits={fire},"
                    f"trigger={self._pc_trigger_path}" + witness)
                # K was drawn from the golden's [fim_init, fim_exit)
                # histogram: count from fim_init too. fim_exit lets the
                # plugin say the program ended before the K-th hit.
                for marker in ('fim_init', 'fim_exit'):
                    if self.elf_parser and self.elf_parser.has_symbol(marker):
                        self.qemu.plugin_args += (
                            f",{marker}_addr=0x"
                            f"{self.elf_parser.get_symbol_address(marker):x}")
            else:
                self.logger.warning(
                    "hit instance %d at 0x%x is counted by gdb, one stop per "
                    "hit, since %s; it may not arrive within the timeout",
                    pc_hit[1], pc_hit[0],
                    "the simulator's plugin counts a target at fim_init one "
                    "late (it does not declare pc_hit_count)" if at_init
                    else "the simulator's plugin does not declare pc_hit_trigger"
                    if self._pc_trigger_plugin else "no icount plugin was found")

    def _find_icount_plugin(self, qemu_path: str) -> Optional[str]:
        """The simulator package's plugin, else the one beside this QEMU,
        else the repo's copy."""
        override = getattr(self, '_qemu_icount_plugin_override', None)
        for candidate in ((override,) if override else ()) + (
                os.path.join(os.path.dirname(qemu_path), "plugins", "libicount_breakpoint.so"),
                "fim/plugins/libicount_breakpoint.so",
                os.path.join(os.path.dirname(__file__), "..", "plugins", "libicount_breakpoint.so")):
            if os.path.isfile(candidate):
                path = os.path.abspath(candidate)
                self.logger.info(f"Found icount plugin: {path}")
                return path
        return None

    def _record_stall(self, what: str, timeout: float) -> str:
        """Write down where a machine that never reached its trigger was.

        A run that neither hits the drawn PC nor reaches fim_exit within the
        arrival wait is an infrastructure failure, and nothing said whether
        it stalled booting the firmware or inside the program. This keeps
        the evidence: whether the plugin saw fim_init, every hart's PC (read
        over QMP after pausing the VM), and the tail of the consoles. Written
        to infra_diagnostics/ in the campaign directory; returns a one-line
        summary for the error message. Never raises.
        """
        lines = [f"stalled waiting for {what} after {timeout}s"]
        summary = []
        try:
            stderr = list(getattr(self.qemu, '_stderr_lines', []) or [])
            saw_init = any('fim_init at instruction' in l for l in stderr)
            summary.append("fim_init reached" if saw_init else "fim_init not reached")
            lines.append(summary[-1])
            try:
                self.qemu._qmp_command("stop")
                regs = self.qemu._qmp_command(
                    "human-monitor-command",
                    {"command-line": "info registers -a"}).get("return", "")
                pcs = re.findall(r"^\s*pc\s+([0-9a-fA-F]+)", regs, re.M)
                if pcs:
                    summary.append("hart PCs " + " ".join(f"0x{int(p, 16):x}" for p in pcs))
                lines += ["", "== info registers -a", regs]
            except Exception as e:
                lines.append(f"(could not read the harts: {e})")
            lines += ["", "== qemu stderr (tail)", "\n".join(stderr[-40:])]
            try:
                out = self.qemu.get_uart_output(wait_time=0.1)
            except Exception as e:
                out = f"(could not read the consoles: {e})"
            lines += ["", "== consoles (tail)", out[-6000:]]
            out_dir = getattr(self, 'output_dir', None)
            if out_dir:
                d = os.path.join(out_dir, "infra_diagnostics")
                os.makedirs(d, exist_ok=True)
                inj = getattr(self, '_diag_injection_id', None)
                name = (f"injection_{int(inj):04d}.txt" if inj is not None
                        else f"stall_{int(time.time() * 1000)}.txt")
                with open(os.path.join(d, name), "w") as fh:
                    fh.write("\n".join(lines) + "\n")
        except Exception as e:
            self.logger.debug(f"stall record failed: {e}")
        return "; ".join(summary)

    def _run_to_plugin_trigger(self, trigger_path: str, timeout: float,
                               what: str, on_poll=None) -> None:
        """Resume and stop the machine where the icount plugin fires.

        The plugin writes trigger_path and holds the vCPU on the instruction
        it fired on; this resumes, waits for the file, pauses the VM over
        QMP and leaves gdb stopped there. Used by icount mode (instruction
        count) and by breakpoint mode for a large hit instance (the K-th
        execution of a PC, counted in QEMU instead of by gdb). on_poll runs
        on every wait iteration (icount's pre-arm switch)."""
        # Resume with an MI token and read GDB's own answer: a rejected
        # resume (^error, also after ^running) means the target never ran,
        # so waiting out the budget would turn it into a guest timeout.
        try:
            self.gdb.start_resume(timeout=2)
        except GDBError as e:
            raise CampaignExecutionError(str(e)) from e

        def _resume_rejected() -> None:
            rejected = self.gdb.pending_resume_rejection()
            if rejected is not None:
                raise CampaignExecutionError(
                    f"infrastructure failure: GDB rejected the resume "
                    f"(-exec-continue) before {what}: {rejected}")

        start_time = time.time()
        last_check = start_time
        trigger_detected = False
        while time.time() - start_time < timeout:
            if on_poll is not None:
                on_poll()

            if time.time() - last_check >= 0.25:
                last_check = time.time()
                _resume_rejected()

            # Check if trigger file was created by the plugin
            if os.path.exists(trigger_path):
                trigger_detected = True
                break

            # Check if QEMU exited (program finished before target)
            exited, exit_code = self.qemu.get_exit_status()
            if exited:
                raise CampaignExecutionError(
                    f"Program exited (code={exit_code}) before reaching "
                    f"target {what}"
                )

            time.sleep(0.001)  # 1ms polling interval

        if not trigger_detected:
            _resume_rejected()
            where = self._record_stall(what, timeout)
            raise CampaignExecutionError(
                f"Timeout ({timeout}s) waiting for icount trigger at {what}"
                + (f" ({where})" if where else "")
            )

        # The PC-hit trigger also fires when the program reaches fim_exit
        # first: the drawn hit does not exist in this run (a PC whose count
        # depends on scheduling). Same verdict as a program that exits
        # before its breakpoint, which the caller retries with a new draw.
        try:
            with open(trigger_path) as fh:
                fired = fh.read().split()
        except OSError:
            fired = []
        if (fired and fired[0] == "pc_hit"
                and trigger_path == getattr(self, '_pc_trigger_path', None)):
            self._pc_hit_fired = True
        if fired and fired[0] == "fim_exit":
            try:
                os.unlink(trigger_path)
            except OSError:
                pass
            raise CampaignExecutionError(
                f"Program reached fim_exit without hitting breakpoint "
                f"({what}; {fired[1] if len(fired) > 1 else '?'} hits this run)")

        # Trigger detected - remove trigger file to signal plugin to unblock vCPU,
        # then pause VM via QMP (faster + more reliable than GDB interrupt)
        self.logger.info("Trigger detected, pausing VM via QMP")
        # The plugin holds the vCPU in its callback until the trigger file
        # disappears, and QMP stop cannot complete while a vCPU is held. So
        # the file is removed between sending the stop and reading its reply
        # (pause_vm's release hook); removing it after the reply would
        # cost the plugin's full 2 s timeout on every icount injection. The
        # logged time sits near the 100 ms settle, not 2000 ms.
        def _release_vcpu():
            try:
                os.unlink(trigger_path)
            except OSError:
                pass

        _pause_t0 = time.time()
        try:
            self.qemu.pause_vm(release=_release_vcpu)
            self.logger.info(
                "icount trigger: QMP pause took %.0f ms",
                (time.time() - _pause_t0) * 1000.0)
        except Exception as e:
            # A QMP connection that drops mid-stop is usually QEMU exiting;
            # give the process a moment to be reaped before asking.
            exited, exit_code = self.qemu.get_exit_status()
            deadline = time.time() + 2.0
            while not exited and time.time() < deadline:
                time.sleep(0.05)
                exited, exit_code = self.qemu.get_exit_status()
            if exited and trigger_path == getattr(self, '_pc_trigger_path', None):
                # The plugin held the hart that took the drawn hit, yet the
                # machine ran to its end: another hart went on past the hit
                # while the pause was on its way. That stop is off target.
                raise CampaignExecutionError(
                    f"infrastructure failure: stop off target at {what}: the "
                    f"machine ran on and exited (code={exit_code}) before the "
                    f"pause took effect")
            if exited:
                raise CampaignExecutionError(
                    f"Program exited (code={exit_code}) between trigger and pause"
                )
            raise CampaignExecutionError(f"QMP pause failed: {e}")

        # Remove trigger file to release the plugin's vCPU blocking loop
        try:
            os.unlink(trigger_path)
        except OSError:
            pass

        # After QMP stop, GDB should receive a stopped notification.
        # Drain GDB responses to get the stop event.
        try:
            stop_reason = self.gdb.interrupt_execution(timeout=5)
            self.logger.info(f"GDB stop after QMP pause: stop_reason={stop_reason}")
        except GDBError as e:
            self.logger.warning(f"GDB interrupt after QMP pause: {e}")
            # QMP stop already paused the VM, GDB may just be confused

        # Check QEMU hasn't exited before reading PC
        exited, exit_code = self.qemu.get_exit_status()
        if exited:
            raise CampaignExecutionError(
                f"Program exited (code={exit_code}) after trigger at {what}"
            )

        self._check_stop_witness(trigger_path, what)

    def _package_plugin_features(self, _qsim) -> set:
        """What the package's icount plugin understands (plugin_features).
        In the docker form the stop witness is only asked of a plugin that
        has it: the image's own manifest says what its plugin is, and a
        prebuilt image can carry an older plugin than the package checkout
        lists. An image whose manifest cannot be read is not trusted with
        it; the stops then go unverified as before (warned at setup).

        The image is asked by its ID, resolved from the tag now, and the
        campaign launches that same ID (_qemu_docker_image_id): a tag moved
        to another image while the process runs is read again, and the
        image that runs is the one that was asked."""
        features = set(_qsim.raw.get("plugin_features") or [])
        self._qemu_docker_image_id = None
        if _qsim.form == "docker":
            from fim.core.machine_binding import docker_image_id
            self._qemu_docker_image_id = docker_image_id(_qsim.image)
        # The same holds for pc_hit_count (target_pc_last=), which an older
        # plugin would not understand.
        checked = [f for f in ("stop_witness", "pc_hit_count") if f in features]
        if checked and _qsim.form == "docker":
            from fim.core.machine_binding import image_plugin_features
            root = (((_qsim.raw.get("runtime") or {}).get("docker") or {})
                    .get("root") or "/opt/qemu")
            in_image = (image_plugin_features(self._qemu_docker_image_id, root)
                        if self._qemu_docker_image_id else None)
            for feature in checked:
                if in_image is None or feature not in in_image:
                    features.discard(feature)
                    self.logger.warning(
                        "image %s does not list %s in its own manifest "
                        "(%s/manifest.yaml): its plugin is older than the "
                        "package checkout's; rebuild the image for it",
                        _qsim.image, feature, root)
        return features

    def _qemu_launch_image(self) -> Optional[str]:
        """The docker image QEMU and GDB run in: the ID its features were
        read from when it resolved, else the configured name."""
        if not self._qemu_docker_image:
            return self._qemu_docker_image
        return getattr(self, "_qemu_docker_image_id", None) or self._qemu_docker_image

    def _stop_witness_arg(self, trigger_path: str) -> str:
        """The plugin argument that asks for a stop witness, when the
        packaged plugin offers one (feature stop_witness); empty otherwise,
        and the stop then goes unverified as before (warned at setup)."""
        if "stop_witness" not in getattr(self, "_plugin_features", set()):
            self._stop_witness_path = None
            return ""
        self._stop_witness_path = trigger_path + ".witness"
        return f",witness={self._stop_witness_path}"

    # The line the plugin prints when a witness record could not be written.
    WITNESS_FAILED_LINE = "[icount] WITNESS write failed"

    # How a row whose PC-hit stop the plugin refused reached its injection
    # point: gdb's ignore count on the target PC, the path a hit instance
    # below PC_TRIGGER_MIN_HITS always takes. Stamped in the row's stop_path.
    _EXACT_STOP_PATH = "gdb_ignore_count"
    # A hit instance counted in the plugin up to a few hits before K, gdb
    # counting the rest, and the stop certified from the plugin's record of
    # every hit: exactly K hits on all harts and the PC on the target.
    _COUNTED_STOP_PATH = "pc_hit_counted"
    # The same, with the plugin firing on K itself: the run again of a
    # counted stop that was refused or missed, without the early hold.
    _AT_K_STOP_PATH = "pc_hit_at_k"

    def _witness_fired(self) -> bool:
        """Whether the plugin's witness records that its trigger fired on a
        PC hit (its hold has happened in this run), on any line."""
        try:
            with open(getattr(self, '_stop_witness_path', None)) as fh:
                return any(line.split()[:2] == ["fired", "pc_hit"] for line in fh)
        except (OSError, TypeError):
            return False

    def _witness_pc_hits(self) -> Tuple[int, bool, bool]:
        """The highest PC hit the plugin's witness records (fired, hit or
        overshot), whether it records an overshoot, and whether the window
        closed (fim_exit) after the trigger; (0, False, False) without a
        readable witness."""
        path = getattr(self, '_stop_witness_path', None)
        try:
            with open(path) as fh:
                lines = fh.read().splitlines()
        except (OSError, TypeError):
            return 0, False, False
        top, over, closed = 0, False, False
        for line in lines:
            r = line.split()
            if len(r) == 3 and r[1] == "pc_hit" and r[2].isdigit():
                if r[0] == "closed":
                    closed = True
                    continue
                top = max(top, int(r[2]))
                over = over or r[0] == "overshot"
        return top, over, closed

    def _certify_pc_hit_count(self, target_address: int, pc, what: str) -> None:
        """Inject on a counted stop only where the plugin's record says the
        drawn hit is exact: K hits taken on all harts, none past it, and
        the stopped PC the target."""
        hits = self._pc_hit_count[1]
        done, over, closed = self._witness_pc_hits()
        if done != hits or over or closed or pc != target_address:
            pc_s = f"0x{pc:x}" if isinstance(pc, int) else "unknown"
            raise CampaignExecutionError(
                f"infrastructure failure: stop off target at {what}: the "
                f"plugin counted {done} hits{' and an overshoot' if over else ''}"
                f"{', the window closed (fim_exit)' if closed else ''} "
                f"at the stop, PC {pc_s}; not injecting")

    def _check_stop_witness(self, trigger_path: str, what: str) -> None:
        """Refuse a stop the icount plugin does not vouch for.

        With witness=<path> the plugin records, one a line: "fired", then
        "released" when the campaign released its hold in time or "expired"
        when the hold ran out (the vCPU ran on), and "overshot <n>" when an
        instruction after the one that fired started before the pause took
        effect ("overshot pc_hit <n>" when the PC of a PC-hit was hit again,
        on any vCPU, the hit count spanning them all). A stop is good only on fired + released with neither of the
        others: a missing record, a missing file or a record the plugin
        says it could not write is an unverified stop, never a good one.
        With precise stops off for this run (the HFIM_NO_ONE_INSN_PER_TB
        escape hatch, or a pre-armed switch) a stop at the end of its block
        is the documented trade and is only logged; an expired hold and a
        repeat PC hit are refused either way. A plugin without the feature gets no witness
        and its stops are taken as before."""
        path = getattr(self, '_stop_witness_path', None)
        if not path:
            return
        try:
            with open(path) as fh:
                records = [line.split() for line in fh.read().splitlines() if line.strip()]
        except OSError:
            records = None
        tags = [r[0] for r in records or []]
        if not tags or tags[0] != "fired":
            raise CampaignExecutionError(
                f"infrastructure failure: stop at {what} unverified: the "
                f"plugin's stop witness {path} has no fired record")
        if "expired" in tags:
            raise CampaignExecutionError(
                f"infrastructure failure: stop off target at {what}: the "
                f"plugin's hold expired before the pause, so the machine ran on")
        if "released" not in tags:
            raise CampaignExecutionError(
                f"infrastructure failure: stop at {what} unverified: the "
                f"plugin's stop witness has no release record")
        try:
            log = self.qemu.plugin_log_text() if self.qemu else ""
        except Exception:
            log = ""
        if isinstance(log, str) and self.WITNESS_FAILED_LINE in log:
            raise CampaignExecutionError(
                f"infrastructure failure: stop at {what} unverified: the "
                f"plugin could not write its stop witness")
        if "closed" in tags:
            raise CampaignExecutionError(
                f"infrastructure failure: stop off target at {what}: the "
                f"window closed (fim_exit) before this stop, so it is "
                f"outside it; not injecting")
        overshot = next((r for r in records if r[0] == "overshot"), None)
        if overshot is None:
            return
        at = overshot[-1] if len(overshot) > 1 else "?"
        if len(overshot) > 2 and overshot[1] == "pc_hit":
            # The PC was hit again after the drawn hit, on any vCPU: the
            # pause came after the hit, not at a block end, whatever the
            # precision setting.
            raise CampaignExecutionError(
                f"infrastructure failure: stop off target at {what}: the "
                f"target PC was hit again (hit {at}) before the pause took effect")
        precise = getattr(self.qemu, "_icount_targeted", None)
        if callable(precise) and precise() is True:
            raise CampaignExecutionError(
                f"infrastructure failure: stop off target at {what}: "
                f"instruction {at} started before the pause took effect")
        self.logger.info(
            "Stop for %s landed at the end of its block (instruction %s "
            "started); precise stops are off for this run", what, at)

    def _record_off_target(self, injection_id: int, message: str) -> None:
        """Keep the evidence of a refused stop in infra_diagnostics/."""
        out_dir = getattr(self, 'output_dir', None)
        if not out_dir:
            return
        try:
            d = os.path.join(out_dir, "infra_diagnostics")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"injection_{int(injection_id):04d}.txt"), "a") as fh:
                fh.write(message + "\n")
        except OSError as e:
            self.logger.debug(f"off-target record failed: {e}")

    def _execute_to_injection_point_icount(self, target_instruction: int) -> None:
        """
        Execute to injection point using icount plugin trigger.

        The plugin counts instructions and creates a trigger file when the
        target instruction count is reached. This method:
        1. Continues execution via GDB
        2. Polls for the trigger file (created by the plugin)
        3. When trigger detected, sends GDB interrupt to pause CPU
        4. CPU is paused at or very near the target instruction count

        Args:
            target_instruction: Target instruction count from PRNG.

        Raises:
            CampaignExecutionError: If execution fails or program exits before target.
        """
        trigger_path = getattr(self, '_icount_trigger_path', None)
        if not trigger_path:
            raise CampaignExecutionError(
                "No trigger path configured for icount mode"
            )

        # Remove trigger file if it exists from a previous run
        if os.path.exists(trigger_path):
            os.unlink(trigger_path)

        timeout = self._timeout_s(30)

        self.logger.info(
            f"Icount mode: target={target_instruction}, "
            f"trigger={trigger_path}"
        )

        # The plugin signals a margin ahead of the target. Switch to one
        # instruction per block for that last stretch, so the stop lands on
        # the instruction that was asked for without the whole run having
        # paid for precise translation.
        prearm_path = getattr(self, '_prearm_path', None)
        prearm_state = {'done': prearm_path is None}

        def _prearm():
            if prearm_state['done'] or not os.path.exists(prearm_path):
                return
            prearm_state['done'] = True
            try:
                self.qemu.set_one_insn_per_tb(True)
            except Exception as e:
                # Losing the switch costs precision, not the injection:
                # the stop still happens, it may just land at the end of
                # its block. Worth a warning, not an abort.
                self.logger.warning(
                    "could not enable precise stops near the target: %s", e)
            # Removing the file releases the vCPU, which the plugin is
            # holding on this instruction so the flag above lands while
            # execution is out of the block chain. Order matters: flip
            # first, release second. Nothing turns the flag back off,
            # since every injection starts its own QEMU.
            try:
                os.unlink(prearm_path)
            except OSError:
                pass

        self._run_to_plugin_trigger(
            trigger_path, timeout, f"instruction {target_instruction}",
            on_poll=_prearm)

        # Verify we can read registers (CPU is paused)
        try:
            pc = self.gdb.get_pc()
            self.logger.info(
                f"Icount mode: CPU paused at PC=0x{pc:x} "
                f"(target_instruction={target_instruction})"
            )
        except GDBError:
            raise CampaignExecutionError(
                "Failed to read PC after interrupt: CPU state not accessible"
            )

        # Trigger file already removed above (used as ack signal to plugin)

    def _fim_exit_addr(self) -> Optional[int]:
        """fim_exit's address, where every run ends, or None without one."""
        if not self.elf_parser:
            return None
        try:
            if self.elf_parser.has_symbol('fim_exit'):
                return self.elf_parser.get_symbol_address('fim_exit')
        except Exception:
            pass
        return None

    def _exit_code_at_fim_exit(self) -> Optional[int]:
        """fim_exit's argument when the run stopped there, else None.

        Reaching fim_exit is the end of the run on every board: its
        argument is the exit code an exit device (sifive_test, PSCI) would
        hand QEMU, and a machine without one (a PolarFire firmware boot,
        where fim_exit only loops) has nothing else to wait for."""
        addr = self._fim_exit_addr()
        if addr is None:
            return None
        try:
            code = self.gdb.exit_code_at(addr)
            return code if isinstance(code, int) else None
        except Exception as e:
            self.logger.warning(f"Could not read fim_exit's exit code: {e}")
            return None

    def _arrival_failure_context(self) -> str:
        """Where the machine was when the breakpoint never came: how far the
        console got and what every hart was doing. Without it the row says
        only that a timeout happened, which cannot tell a boot that hung
        from a stop gdb never reported."""
        try:
            out = self.qemu.get_uart_output(wait_time=0) if self.qemu else ""
        except Exception:
            out = ""
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        last = lines[-1][:80] if lines else ""
        threads = self.gdb.thread_states() if self.gdb else []
        return (f" [console {len(out)} bytes, last line {last!r};"
                f" threads {' '.join(threads) or 'unknown'}]")

    def _ended_by_output(self, completion_patterns, exit_code, timed_out) -> bool:
        """True when the run stopped because the program said it was done.

        A program that never exits (an RTOS demo) reports it is done only
        through its output. With completion_patterns and no observables,
        the matched pattern IS the end of the run: there is no state to
        capture and no exit to wait for, so the caller must not resume
        the guest to the timeout.
        """
        return (completion_patterns is not None
                and not self.classification.observes
                and exit_code is None and not timed_out)

    def _get_completion_patterns(self) -> Optional[list]:
        """
        Get UART completion patterns from config for state capture.

        Returns:
            The config's completion_patterns when set; otherwise the default
            patterns when observable_outputs is configured; otherwise None.
        """
        # An explicit list stands on its own: a program that never exits
        # (no fim_exit, no observables) still needs a way to say it is done.
        return self.classification.campaign_completion_patterns()

    # Stop reasons that say the program ended and the machine is gone, so
    # nothing is left to resume (gdb_controller._wait_for_stop).
    _PROGRAM_ENDED = MACHINE_GONE_REASONS
    # How long a run whose program ended waits for the watched process to
    # exit. Natively it already has; a `docker run` client exits once the
    # container is removed, about a second after QEMU on a loaded host.
    PROGRAM_END_EXIT_WAIT_S = 15.0
    # How long a stop nobody asked for waits for QEMU to turn out to be
    # shutting down, before it is taken for a stopped machine.
    UNASKED_STOP_EXIT_WAIT_S = 1.0

    def _await_process_end(self, wait_s: Optional[float] = None) -> Tuple[bool, Optional[int]]:
        """The watched process's (exited, exit code), polled until it has
        exited or wait_s (default PROGRAM_END_EXIT_WAIT_S) has passed."""
        deadline = time.monotonic() + (
            self.PROGRAM_END_EXIT_WAIT_S if wait_s is None else wait_s)
        while True:
            exited, exit_code = self.qemu.get_exit_status()
            if exited or time.monotonic() >= deadline:
                return exited, exit_code
            time.sleep(0.05)

    def _is_capture_stop(self, stop_reason) -> bool:
        """Whether this stop is the state capture breakpoint, the only
        breakpoint armed after an injection."""
        if stop_reason != "breakpoint-hit":
            return False
        armed, number, address = getattr(self, "_capture_breakpoint", None) or (True, None, None)
        if not armed:
            return False
        # `is not False`: a stand-in gdb without the query has no evidence
        # against the stop.
        return self.gdb.stopped_at_breakpoint(number, address) is not False

    def _no_exit_status_error(self, stop_reason) -> str:
        """The row's error when the machine is gone and QEMU gave no exit
        status. Neither case can be judged. A QEMU that died has an exit
        status, so a lost connection without one is a link cut on the host,
        which the program under test cannot do; and a program gdb saw end,
        whose exit code never came, does not say how it ended."""
        if stop_reason == "target-disconnected" or self.gdb.target_was_lost() is True:
            return (f"infrastructure failure: the debugger lost the target after the injection "
                    f"({stop_reason}) and QEMU gave no exit status")
        return (f"infrastructure failure: the program ended ({stop_reason}) but "
                f"QEMU gave no exit status within {self.PROGRAM_END_EXIT_WAIT_S:g} s")

    def _execute_with_timeout(self, uart_patterns: Optional[list] = None) -> Tuple[str, Optional[int], bool]:
        """
        Continue execution until completion or timeout.

        This method runs the benchmark after fault injection and captures:
        - UART output for comparison with golden reference
        - Exit code from fim_exit() for classification
        - Timeout status

        Returns:
            Tuple of (uart_output, exit_code, timed_out):
                - uart_output: UART output captured during execution
                - exit_code: QEMU exit code (0=pass, 1=detected, >1=crash), None if still running
                - timed_out: True if execution timed out

        A run that stopped without an end that can be judged (a stop nobody
        asked for, a machine gone with no exit status) leaves the row's error
        message in self._stop_error; it is None otherwise.

        Raises:
            CampaignExecutionError: If execution fails unexpectedly.
        """
        # The output returned here is what the run has printed so far, read
        # without waiting: the injection reads the final output again after
        # QEMU has stopped, through EOF (_final_uart_output).
        timeout = self._timeout_s()
        crash_patterns = list(self.classification.crash_patterns or ())
        self._ended_by_crash_report = False
        self._stop_error = None

        try:
            # Passed only when set, so a controller (or test double) with the
            # older two-argument signature keeps working for everyone else.
            extra = {'abort_patterns': list(crash_patterns)} if crash_patterns else {}
            stop_reason = self.gdb.continue_execution(
                timeout=timeout, uart_patterns=uart_patterns, **extra)

            # The guest printed its crash report: classified CRASH from the
            # output, so stop here instead of waiting out the timeout.
            if stop_reason == "crash-reported":
                self._ended_by_crash_report = True
                return (self.qemu.get_uart_output(wait_time=0), None, False)

            # UART pattern detected: CPU is paused, caller should capture state
            if stop_reason == "uart-pattern-detected":
                uart_output = self.qemu.get_uart_output(wait_time=0)
                return (uart_output, None, False)

            # The program ended: QEMU exited (fim_exit, or the icount hang
            # cutoff's _exit) and gdb saw its stub go. Under the docker
            # runtime the process watched is the `docker run` client, which
            # outlives QEMU by the container's teardown; read as "still
            # running", the run would go on to resume a machine that is gone.
            if stop_reason in self._PROGRAM_ENDED:
                exited, exit_code = self._await_process_end()
                if not exited:
                    self._stop_error = self._no_exit_status_error(stop_reason)
                # Get UART output before QEMU cleanup
                uart_output = self.qemu.get_uart_output(wait_time=0)
                return (uart_output, exit_code if exited else None, False)

            # Stopped with the machine still there
            uart_output = self.qemu.get_uart_output(wait_time=0)

            # Check if QEMU exited even if GDB didn't report it
            exited, exit_code = self.qemu.get_exit_status()

            if not exited and not self._is_capture_stop(stop_reason):
                # Nobody asked for this stop (a signal, a breakpoint that is
                # not the capture's). The console can still have decided the
                # run, just before the wait looked at it.
                if any(p in uart_output for p in crash_patterns):
                    self._ended_by_crash_report = True
                    return (uart_output, None, False)
                if any(p in uart_output for p in uart_patterns or ()):
                    return (uart_output, None, False)
                # The program did not end there, so its output and state are
                # not a result to compare with the golden's.
                where = self.gdb.describe_stop()
                exited, exit_code = self._await_process_end(self.UNASKED_STOP_EXIT_WAIT_S)
                uart_output = self.qemu.get_uart_output(wait_time=0)
                if not exited:
                    self._stop_error = (
                        f"infrastructure failure: the machine stopped after the "
                        f"injection for a reason nobody asked for ({stop_reason}, "
                        f"{where}); the program did not end")

            return (uart_output, exit_code if exited else None, False)

        except GDBError as e:
            error_str = str(e)
            # Check if it's a timeout
            if "Timeout" in error_str:
                # Try to get whatever output we have
                uart_output = self.qemu.get_uart_output(wait_time=0) if self.qemu else ""
                return (uart_output, None, True)

            # Check if QEMU exited (might have happened during GDB timeout)
            if self.qemu:
                exited, exit_code = self.qemu.get_exit_status()
                if exited:
                    uart_output = self.qemu.get_uart_output(wait_time=0)
                    return (uart_output, exit_code, False)

            raise CampaignExecutionError(f"Execution failed: {e}")

        except Exception as e:
            raise CampaignExecutionError(f"Execution failed: {e}")

    def _capture_observable_state(self) -> Optional[Any]:
        """
        Capture ObservableState at program end if configured.

        This method reads observable_outputs configuration and captures
        the specified variables/memory regions via GDB. Returns None if
        observable_outputs is not configured or if capture fails.

        Returns:
            ObservableState instance or None if not configured/capture failed.
        """
        # Check if observable_outputs is configured
        observable_outputs = self.classification.observable_outputs
        if not observable_outputs:
            return None

        # Check prerequisites
        if not self.gdb or not self.gdb.is_connected():
            self.logger.debug("GDB not connected, cannot capture observable state")
            return None

        if not self.elf_parser:
            self.logger.debug("ELF parser not available, cannot capture observable state")
            return None

        try:
            # Import here to avoid circular dependency
            from fim.analysis.observable_state import ObservableState, StateCaptureError

            # Extract variable specs and memory region specs.
            # Variables marked compare: false are
            # witness-only (photographed at injection time) and stay OUT of
            # the end-of-run SDC comparison.
            variable_specs = self.classification.compared_variables()
            memory_region_specs = self.classification.memory_regions()

            # Capture state
            state = ObservableState.capture(
                gdb_controller=self.gdb,
                elf_parser=self.elf_parser,
                variable_specs=variable_specs if variable_specs else None,
                memory_region_specs=memory_region_specs if memory_region_specs else None
            )

            self.logger.debug(
                f"Captured observable state: {len(state.variables)} variables, "
                f"{len(state.memory_regions)} memory regions"
            )

            return state

        except StateCaptureError as e:
            self.logger.warning(f"Failed to capture observable state: {e}")
            return None
        except Exception as e:
            self.logger.warning(f"Unexpected error capturing observable state: {e}")
            return None

    @abstractmethod
    def inject_fault(
        self, target: str, fault_model: FaultModel, bit_position: Optional[int] = None,
        bit_positions: Optional[List[int]] = None,
    ) -> Tuple[int, int, int]:
        """
        Inject a fault into the specified target.

        This method must be implemented by concrete campaign classes.

        Args:
            target: Target identifier (register name or memory address).
            fault_model: Fault model to use for injection.
            bit_position: Optional pre-specified bit position for fault injection.
                         If None, the fault model chooses a random bit.

        Returns:
            Tuple of (original_value, faulty_value, bit_position).

        Raises:
            CampaignExecutionError: If fault injection fails.
        """
        pass

    @abstractmethod
    def _select_injection_target(self) -> Tuple[str, str]:
        """
        Select a random injection target.

        This method must be implemented by concrete campaign classes.

        Returns:
            Tuple of (target_type, target_name).
            For registers: ("register", "x10")
            For memory: ("memory", "0x80001000")
        """
        pass

    def _post_breakpoint_retarget(self, target_type: str, target_name: str):
        """
        Hook fired after the breakpoint is hit, before inject_fault, with a
        live GDB stopped at the injection PC. Lets a campaign re-resolve its
        target using backend state that only exists at the stop (e.g. the live
        stack pointer for .stack-live). Default: no-op (keep the pre-breakpoint
        draw). Override returns a new (target_type, target_name) or None.
        """
        return None

    def teardown(self) -> None:
        """
        Clean up campaign resources.

        Disconnects GDB, stops QEMU, and releases the simulator controller
        setup() created (on hardware: the probe server, the debug session,
        the console and the station lock).
        """
        self.logger.info("Tearing down campaign infrastructure")

        sim = getattr(self, '_sim_controller', None)
        if sim is not None:
            try:
                sim.cleanup()
            except Exception as e:
                self.logger.warning(f"Simulator controller cleanup failed: {e}")
            self._sim_controller = None

        if self.gdb:
            try:
                # The QEMU is stopped next: end the session without resuming.
                if self.qemu:
                    self.gdb.disconnect_without_detach()
                else:
                    self.gdb.disconnect()
            except Exception as e:
                self.logger.warning(f"GDB disconnect failed: {e}")

        if self.qemu:
            try:
                self.qemu.stop()
            except Exception as e:
                self.logger.warning(f"QEMU stop failed: {e}")

        # After QEMU stopped: no plugin writes a marker any more.
        self._remove_trigger_dir()

        self.logger.info("Campaign teardown complete")

    def __enter__(self):
        """Context manager entry."""
        self.setup()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit."""
        self.teardown()
        return False  # Don't suppress exceptions
