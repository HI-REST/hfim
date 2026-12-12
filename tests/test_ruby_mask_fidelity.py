# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Regression pins: Ruby-path fault-mask fidelity.

The faultlist's bit_position must deterministically reach the ruby_* injector
as a real byte-domain mask. If the ultra dispatch omits fault_mask, the
launcher emits --fault-mask=0 and the C++ mask-0 fallback draws from gem5's
default-seeded RNG - the SAME bit for every fresh subprocess - while
injections.csv reports the faultlist's varied bit_positions. Unit-level only; no gem5 binary required.
"""

from __future__ import annotations

import os

import pytest

from fim.core.gem5_simulator import Gem5SimulatorController


def _make_sim() -> Gem5SimulatorController:
    sim = Gem5SimulatorController()
    # inject_ultra_fault only touches _config; full setup() (which needs a
    # gem5 binary) is not required for the mask plumbing under test.
    sim._config = {"fault_model": "single_bit_flip"}
    return sim


@pytest.mark.parametrize(
    "bit_position, expected_mask",
    [
        (0, 0x01),
        (6, 0x40),
        (7, 0x80),
        (8, 0x01),    # byte fold: bit 8 -> bit 0 of the addressed byte
        (19, 0x08),   # 1<<19 folds to 1<<(19%8) == 1<<3
        (63, 0x80),
    ],
)
def test_ruby_mask_reaches_faultspec_byte_folded(bit_position, expected_mask):
    sim = _make_sim()
    sim.inject_ultra_fault(
        "ruby_directory",
        {"fault_mask": 1 << bit_position, "instruction_count": 1000},
    )
    assert sim._pending_fault is not None
    assert sim._pending_fault.fault_mask == expected_mask


def test_ruby_multibit_mask_folds_per_byte():
    sim = _make_sim()
    sim.inject_ultra_fault(
        "ruby_tbe",
        {"fault_mask": (1 << 3) | (1 << 19) | (1 << 41), "instruction_count": 1},
    )
    # bits 3, 19->3, 41->1 fold to 0x08 | 0x08 | 0x02
    assert sim._pending_fault.fault_mask == 0x0A


def test_ruby_zero_mask_stays_zero():
    # Explicit zero keeps the documented C++ random-fallback contract.
    sim = _make_sim()
    sim.inject_ultra_fault("ruby_mshr", {"fault_mask": 0, "instruction_count": 1})
    assert sim._pending_fault.fault_mask == 0


def test_non_ruby_mask_consuming_targets_keep_faultlist_domain():
    # phys_reg / lsq / cache_tag* consume faultMask in the C++ at the
    # faultlist's own width (64-bit regs, bit_width<=8 for cache tags), so
    # the sim layer must store the mask UNFOLDED for them.
    sim = _make_sim()
    sim.inject_ultra_fault("phys_reg", {"fault_mask": 1 << 19, "instruction_count": 1})
    assert sim._pending_fault.fault_mask == 1 << 19


def test_base_campaign_dispatch_passes_mask_for_consuming_targets_only():
    """The base_campaign ultra dispatch must include fault_mask for every
    target whose C++ injector applies faultMask as a bit mask, and only
    those. Targets that ignore the mask (rob/rename_map/coherence/
    branch_pred/tlb), dram (own re-seeded draw) and nvm_tags (mask LSB is a
    MODE selector) stay out. Pinned at source level to survive
    refactors of the dict."""
    import inspect
    from fim.campaigns import base_campaign
    consuming = base_campaign.MASK_CONSUMING_ULTRA_TARGETS
    assert consuming == frozenset({
        "ruby_mshr", "ruby_tbe", "ruby_directory", "ruby_message_buffer",
        "phys_reg", "lsq", "cache_tag", "cache_tag_parity",
    })
    assert "nvm_tags" not in consuming
    src = inspect.getsource(base_campaign.BaseCampaign)
    assert "if fault_target in MASK_CONSUMING_ULTRA_TARGETS:" in src
    assert "_ultra_params['fault_mask'] = fault_spec.fault_mask" in src


def test_report_mask_disagreement_is_infrastructure_failure(tmp_path):
    """injections.csv and injection_report.json can never
    silently disagree about the injected mask. A report whose fault_mask
    differs from the mask we passed, or that is stamped rng_fallback, must
    surface the classifier's infrastructure-failure marker."""
    import json
    from fim.core.gem5_controller import FaultSpec
    from fim.core.injection_integrity import report_rejection

    def check(pending, outdir):
        path = os.path.join(outdir, "injection_report.json")
        report = json.load(open(path)) if os.path.isfile(path) else None
        return report_rejection(pending, report)
    pending = FaultSpec(target_type="ruby_directory", target_name="ruby_directory",
                        fault_model="bit_flip", fault_mask=0x08, instruction_count=1)

    (tmp_path / "injection_report.json").write_text(json.dumps(
        {"fault_mask": "0x0000000000000008", "mask_source": "explicit", "instruction_count": 1}))
    assert check(pending, str(tmp_path)) is None

    (tmp_path / "injection_report.json").write_text(json.dumps(
        {"fault_mask": "0x0000000000000040", "mask_source": "rng_fallback", "instruction_count": 1}))
    msg = check(pending, str(tmp_path))
    assert msg and msg.startswith("infrastructure failure")
    assert "0x40" in msg and "0x8" in msg

    # explicit zero keeps the documented "C++ picks" contract: not enforced
    zero = FaultSpec(target_type="ruby_mshr", target_name="ruby_mshr",
                     fault_model="bit_flip", fault_mask=0, instruction_count=1)
    assert check(zero, str(tmp_path)) is None
    # no report at all (crash/timeout) is owned by those paths
    assert check(pending, str(tmp_path / "missing")) is None


def test_explicit_injection_icounts_consumed_in_order_and_cycled():
    """`injection_icounts` bypasses random selection,
    is consumed in order, and cycles past its length."""
    from fim.campaigns.base_campaign import BaseCampaign

    class _Minimal(BaseCampaign):           # satisfy the ABC; neither method used
        def _select_injection_target(self):  # pragma: no cover
            raise NotImplementedError

        def inject_fault(self, *a, **k):     # pragma: no cover
            raise NotImplementedError

    c = _Minimal.__new__(_Minimal)          # method under test touches only config + idx
    c.config = {"injection_icounts": [111, 222, 333], "injection_mode": "icount"}
    picks = [c._select_injection_point() for _ in range(5)]
    assert picks == [111, 222, 333, 111, 222]


def test_no_injection_report_is_infrastructure_failure():
    """A run that never wrote injection_report.json never wrote a
    fault. Clean exit must not read as masked; an abort inside the injector
    must not read as a silicon crash. Both carry the classifier's
    infrastructure-failure marker, ranked ahead of CRASH."""
    from fim.core.gem5_controller import GEM5Controller
    from fim.analysis.classifier import OutcomeClassifier, Outcome
    clf = OutcomeClassifier(detection_string="X", golden_output="ok")

    aborted = GEM5Controller._no_report_message(True, "gem5 has encountered a segmentation fault!")
    assert aborted.startswith("infrastructure failure")
    assert clf.classify(False, True, "", error_message=aborted, exit_code=139) \
        == Outcome.INFRASTRUCTURE_FAILURE

    clean = GEM5Controller._no_report_message(False, "")
    assert "never reached" in clean or "no resident state" in clean
    assert clf.classify(False, False, "ok", error_message=clean, exit_code=0) \
        == Outcome.INFRASTRUCTURE_FAILURE


def test_report_icount_disagreement_is_infrastructure_failure(tmp_path):
    """The report's instruction_count must be the faultlist's. If
    warmup_instructions rebased the C++ counter, every gem5 injection with
    warmup N would land N instructions after the CSV said."""
    import json
    from fim.core.gem5_controller import FaultSpec
    from fim.core.injection_integrity import report_rejection

    def check(pending, outdir):
        return report_rejection(
            pending, json.load(open(os.path.join(outdir, "injection_report.json"))))
    pending = FaultSpec(target_type="cache", target_name="l1d",
                        fault_model="bit_flip", fault_mask=0x04, instruction_count=6191)
    (tmp_path / "injection_report.json").write_text(json.dumps(
        {"fault_mask": "0x4", "mask_source": "explicit", "instruction_count": 6191}))
    assert check(pending, str(tmp_path)) is None
    (tmp_path / "injection_report.json").write_text(json.dumps(
        {"fault_mask": "0x4", "mask_source": "explicit", "instruction_count": 7191}))
    msg = check(pending, str(tmp_path))
    assert msg and "7191" in msg and "6191" in msg
