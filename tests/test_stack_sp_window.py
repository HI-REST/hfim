# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Offline tests for SOFIA-style .stack-live (SP-relative stack-window) injection.

These tests exercise OUR window math, not pyelftools:
the ELF stack region is mocked to the fixture values
(__stack_bottom=0x80000620, __stack_top=0x80004620 -> 16 KB). The headline
assertion is that the live window is STRICTLY SMALLER than that 16 KB
reservation - which is the point of the window (uniform sampling over
16 KB hits the live ~100-byte frame <1% of the time -> 0% SDC).
"""

import json
from unittest.mock import Mock

import pytest

from fim.core.configuration.frozen import with_changes

from fim.campaigns.memory_campaign import MemoryCampaign, STACK_LIVE_SECTION
from fim.core.gdb_controller import GDBError
from fim.utils.prng import SeededPRNG


# Linked-ELF stack reservation used in these tests.
STACK_BOTTOM = 0x80000620
STACK_TOP = 0x80004620
RESERVATION_SIZE = STACK_TOP - STACK_BOTTOM  # 0x4000 = 16384


def _make_config(tmp_path, injection_mode, extra=""):
    config = f"""
benchmark: test_benchmark
seed: 42
num_injections: 5
target_types: [memory]
section: {STACK_LIVE_SECTION}
memory_access_size: 4
fault_model: single_bit_flip
injection_mode: {injection_mode}
gdb_port: 1234
qmp_port: 4444
timeout: 30
output_dir: results
{extra}
"""
    config_path = tmp_path / "test_config.yaml"
    config_path.write_text(config)
    build_dir = tmp_path / "build" / "test_benchmark"
    build_dir.mkdir(parents=True)
    (build_dir / "test_benchmark.elf").write_bytes(b"\x7fELF")
    return str(config_path)


def _campaign(tmp_path, injection_mode, extra=""):
    """Construct a MemoryCampaign without running BaseCampaign.setup().

    We wire only the pieces the .stack-live resolution touches: a mocked ELF
    parser returning the fixture reservation, a PRNG, and the access size.
    """
    cfg = _make_config(tmp_path, injection_mode, extra)
    camp = MemoryCampaign(cfg)
    camp.elf_parser = Mock()
    camp.elf_parser.get_stack_region.return_value = (STACK_BOTTOM, RESERVATION_SIZE)
    camp.prng = SeededPRNG(42)
    camp._memory_access_size = 4
    return camp


class TestStackLiveResolution:
    def test_window_smaller_than_reservation(self, tmp_path):
        """The live (breakpoint) window [sp, __stack_top) is STRICTLY smaller
        than the 16 KB static reservation - the core invariant."""
        camp = _campaign(tmp_path, "breakpoint")
        camp._stack_top = STACK_TOP
        # main()'s frame descends ~100 bytes; sp sits just below __stack_top.
        live_sp = STACK_TOP - 112
        gdb = Mock()
        gdb.is_connected.return_value = True
        gdb.read_register.return_value = live_sp
        camp.gdb = gdb
        camp.logger = Mock()

        result = camp._post_breakpoint_retarget("memory", "0x0")
        assert result is not None
        ttype, addr_str = result
        assert ttype == "memory"
        addr = int(addr_str, 0)

        # Window narrowed to [live_sp, __stack_top).
        assert camp._memory_start == live_sp
        assert camp._memory_end == STACK_TOP
        live_window = camp._memory_end - camp._memory_start
        assert live_window < RESERVATION_SIZE
        assert live_window == 112
        # Drawn address lands inside the live window, aligned.
        assert live_sp <= addr < STACK_TOP
        assert addr % camp._memory_access_size == 0

    def test_breakpoint_requires_live_sp_in_reservation(self, tmp_path):
        """An sp outside the reservation (e.g. breakpoint before the frame is
        set up) is rejected loudly rather than producing a garbage window."""
        from fim.campaigns.base_campaign import CampaignExecutionError

        camp = _campaign(tmp_path, "breakpoint")
        camp._stack_top = STACK_TOP
        gdb = Mock()
        gdb.is_connected.return_value = True
        gdb.read_register.return_value = STACK_TOP + 0x10  # above the top
        camp.gdb = gdb
        camp.logger = Mock()

        with pytest.raises(CampaignExecutionError, match="outside the stack"):
            camp._post_breakpoint_retarget("memory", "0x0")

    def test_golden_envelope_resolution(self, tmp_path):
        """icount/timer .stack-live reads [stack_sp_min, stack_sp_initial] from
        the golden trace.json (SOFIA's method), and the window is smaller than
        the reservation."""
        sp_min = STACK_TOP - 928  # SOFIA quickSort-style ~kilobyte frame
        golden_dir = tmp_path / "golden" / "test_benchmark"
        golden_dir.mkdir(parents=True)
        (golden_dir / "trace.json").write_text(json.dumps({
            "total_instructions": 1000,
            "stack_sp_min": sp_min,
            "stack_sp_initial": STACK_TOP,
            "stack_sp_method": "sp-write-probes",
        }))

        camp = _campaign(tmp_path, "icount")
        camp.config = with_changes(camp.config, golden_dir=str(golden_dir))
        camp.logger = Mock()

        lo, hi = camp._load_golden_sp_envelope()
        assert lo == sp_min
        assert hi == STACK_TOP
        assert (hi - lo) < RESERVATION_SIZE
        assert (hi - lo) == 928

    def test_envelope_artifact_is_read_before_the_trace(self, tmp_path):
        """The Golden's Envelope (envelopes/<key>/envelope.json, bound in
        run_context.envelope_dir) is what a keyed .stack-live campaign reads;
        the Golden's own trace.json carries no envelope any more."""
        sp_min = STACK_TOP - 48
        golden_dir = tmp_path / "golden" / "test_benchmark" / "k"
        envelope_dir = golden_dir / "envelopes" / "e"
        envelope_dir.mkdir(parents=True)
        (golden_dir / "trace.json").write_text(json.dumps({
            "total_instructions": 1000, "stack_sp_min": None,
            "stack_sp_initial": None, "stack_sp_method": None,
        }))
        (envelope_dir / "envelope.json").write_text(json.dumps({
            "stack_sp_min": sp_min, "stack_sp_initial": STACK_TOP,
            "stack_sp_method": "sp-write-probes",
        }))

        camp = _campaign(tmp_path, "icount")
        camp.config = with_changes(camp.config, golden_dir=str(golden_dir))
        camp.run_context.envelope_dir = str(envelope_dir)
        camp.logger = Mock()

        assert camp._load_golden_sp_envelope() == (sp_min, STACK_TOP)

    def test_golden_envelope_missing_fields_rejected(self, tmp_path):
        """A golden trace that predates the SP-envelope fields is rejected with
        a clear message, not a silent fall-through to the full reservation."""
        from fim.campaigns.base_campaign import CampaignSetupError

        golden_dir = tmp_path / "golden" / "test_benchmark"
        golden_dir.mkdir(parents=True)
        (golden_dir / "trace.json").write_text(json.dumps({
            "total_instructions": 1000,
            # no stack_sp_min / stack_sp_initial
        }))

        camp = _campaign(tmp_path, "icount")
        camp.config = with_changes(camp.config, golden_dir=str(golden_dir))
        camp.logger = Mock()

        with pytest.raises(CampaignSetupError, match="stack_sp_min"):
            camp._load_golden_sp_envelope()

    def test_golden_envelope_sampled_min_rejected(self, tmp_path):
        """A minimum not captured by exact sp probes (the old 2-stop trace
        sample) is refused instead of silently under-covering the stack."""
        from fim.campaigns.base_campaign import CampaignSetupError

        golden_dir = tmp_path / "golden" / "test_benchmark"
        golden_dir.mkdir(parents=True)
        (golden_dir / "trace.json").write_text(json.dumps({
            "stack_sp_min": STACK_TOP - 16,
            "stack_sp_initial": STACK_TOP,
        }))

        camp = _campaign(tmp_path, "icount")
        camp.config = with_changes(camp.config, golden_dir=str(golden_dir))
        camp.logger = Mock()

        with pytest.raises(CampaignSetupError, match="--sp-envelope"):
            camp._load_golden_sp_envelope()

    def test_ovp_envelope_needs_no_probe_method(self, tmp_path):
        """OVP steps every instruction, so its exact minimum is accepted
        without the QEMU probe tag."""
        golden_dir = tmp_path / "golden" / "test_benchmark"
        golden_dir.mkdir(parents=True)
        (golden_dir / "trace.json").write_text(json.dumps({
            "stack_sp_min": STACK_TOP - 16,
            "stack_sp_initial": STACK_TOP,
        }))

        camp = _campaign(tmp_path, "icount")
        camp.config = with_changes(camp.config, golden_dir=str(golden_dir),
                                   simulator_backend="ovp")
        camp.logger = Mock()

        assert camp._load_golden_sp_envelope() == (STACK_TOP - 16, STACK_TOP)
