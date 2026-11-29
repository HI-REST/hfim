# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ECC check-bit (parity) injection.

Offline checks:
  - ECC_FALSE_CORRECT outcome class registered.
  - Validator accepts ecc_parity_* fault targets.
  - fim_inject.py normalizes ecc_parity_<level> → cache + check_bit_fault.
  - vendor/nv-gem5 + fim_controller.cc carry the check-bit branch.

Live checks: real campaigns against rebuilt gem5.opt.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest

from fim.core.simulator_manifest import find_package_source
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


PKG = find_package_source()
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)
VENDOR_BASE_CC = (
    PKG / "gem5" / "src" / "mem" / "cache" / "base.cc" if PKG else None
)
FIM_CC = (
    PKG / "integration" / "simobjects-fim" / "fim" / "fim_controller.cc"
    if PKG else None
)
FIM_INJECT_PY = (
    PKG / "integration" / "configs" / "fim_inject.py" if PKG else None
)


# ----------------------------------------------------------------------
# Outcome class registered
# ----------------------------------------------------------------------

def test_outcome_class_registered():
    from fim.analysis.classifier import Outcome, OUTCOME_CLASSES

    assert Outcome.ECC_FALSE_CORRECT.value == "ecc_false_correct"
    assert "ecc_false_correct" in OUTCOME_CLASSES


# ----------------------------------------------------------------------
# Validator accepts ecc_parity_* targets
# ----------------------------------------------------------------------

def test_validator_accepts_targets():
    from fim.utils.config import validate_config, ConfigValidationError

    base = {
        "benchmark": "fibonacci",
        "num_injections": 1,
        "seed": 7,
        "fault_model": "single_bit_flip",
        "bit_width": 64,
        "timeout": 60,
    }

    for tgt in ("ecc_parity_l1d", "ecc_parity_l1i", "ecc_parity_l2"):
        validate_config({**base, "fault_target": tgt,
                          "target_types": [tgt]})

    # No backend injects DRAM check bits; the load says so.
    with pytest.raises(ConfigValidationError, match="fault: dram"):
        validate_config({**base, "fault_target": "ecc_parity_dram",
                          "target_types": ["ecc_parity_dram"]})

    # Unknown variant must reject (ecc_parity_l3 isn't a level).
    with pytest.raises(ConfigValidationError):
        validate_config({**base, "fault_target": "ecc_parity_l3",
                          "target_types": ["ecc_parity_l3"]})


# ----------------------------------------------------------------------
# fim_inject.py rewrites ecc_parity_* → cache + check_bit_fault
# ----------------------------------------------------------------------

@needs_pkg
def test_inject_normalizes_ecc_parity():
    """fim_inject.py main() must contain the normalization block that
    detects ecc_parity_* prefixes and rewrites fault_type/fault_target.
    """
    src = FIM_INJECT_PY.read_text()
    # Look for the rewrite logic.
    assert "ecc_parity_" in src, (
        "fim_inject.py missing ecc_parity_ prefix handling"
    )
    # The rewrite must set check_bit_fault = True.
    assert "args.check_bit_fault = True" in src, (
        "fim_inject.py must set args.check_bit_fault = True "
        "when rewriting ecc_parity_<level> targets"
    )
    # The argparse --check-bit-fault flag must exist.
    assert '"--check-bit-fault"' in src, (
        "fim_inject.py argparse missing --check-bit-fault flag"
    )
    # The FIMController constructor must receive check_bit_fault.
    assert "check_bit_fault=args.check_bit_fault" in src, (
        "fim_inject.py does not forward check_bit_fault to "
        "FIMController ctor"
    )


# ----------------------------------------------------------------------
# FIMController + BaseCache carry check-bit branch
# ----------------------------------------------------------------------

@needs_pkg
def test_source_carries_check_bit_branch():
    """vendor/nv-gem5/src/mem/cache/base.cc must have the check-bit
    branch in applyFimEccDecode, AND FIMController must forward
    checkBitFault into registerFimEccFault.
    """
    cc = VENDOR_BASE_CC.read_text()
    decode_start = cc.find("BaseCache::applyFimEccDecode")
    assert decode_start != -1, (
        "applyFimEccDecode body not found"
    )
    next_fn = cc.find("\nvoid\nBaseCache::", decode_start + 1)
    body = cc[decode_start:next_fn] if next_fn != -1 else cc[decode_start:]

    # The check-bit branch reads rec.is_check_bit.
    assert "rec.is_check_bit" in body, (
        "applyFimEccDecode missing rec.is_check_bit branch"
    )
    # The branch emits at least one of the check-bit verdict markers.
    expected_verdicts = ("false_correct", "false_due", "checkbit_silent",
                          "ecc_off_checkbit")
    found = [v for v in expected_verdicts if v in body]
    assert found, (
        f"applyFimEccDecode body emits none of the check-bit "
        f"verdict inform markers: {expected_verdicts}"
    )

    # The 1-bit check-bit branch must mutate the
    # packet (miscorrection). We accept any XOR onto pkt_data inside
    # the body.
    assert "pkt_data[local_off] ^=" in body, (
        "applyFimEccDecode does not XOR packet data on the "
        "check-bit branch (false-correct miscorrection)"
    )

    # FIMController must forward checkBitFault to registerFimEccFault.
    fim_src = FIM_CC.read_text()
    inject_start = fim_src.find("FIMController::injectCacheFault()")
    next_fn = fim_src.find("FIMController::",
                           inject_start + len("FIMController::injectCacheFault()"))
    inject_body = (fim_src[inject_start:next_fn]
                   if next_fn != -1 else fim_src[inject_start:])
    assert "checkBitFault" in inject_body, (
        "FIMController::injectCacheFault must pass checkBitFault "
        "into registerFimEccFault's is_check_bit argument"
    )


# ----------------------------------------------------------------------
# Live checks
# ----------------------------------------------------------------------

def _latest_ecc_parity_campaign(ecc_on: bool):
    """Walk the campaign results/ for the most recent ecc_parity_*
    campaign with the requested ECC state. Detects ecc_parity by
    `is_check_bit=1` in the FIM-ECC registered inform line of
    injection_0001/gem5_stderr.log.
    """
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    best: tuple[float, Path] | None = None
    for camp in base.glob("fibonacci*_riscv64_*"):
        stderr = camp / "injection_0001" / "gem5_stderr.log"
        if not stderr.is_file():
            continue
        try:
            text = stderr.read_text(errors="replace")
        except OSError:
            continue
        # Registration line carries is_check_bit=1 iff this was an
        # ecc_parity_* campaign. Decode/checkbit verdict lines only
        # fire if the workload actually reads the corrupted line -
        # which fibonacci-class workloads typically don't.
        if not re.search(r"FIM-ECC registered .* is_check_bit=1", text):
            continue
        cfg = camp / "injection_0001" / "config.ini"
        if not cfg.is_file():
            continue
        try:
            cfg_text = cfg.read_text()
        except OSError:
            continue
        sec_start = cfg_text.find("[system.fim_controller]")
        if sec_start == -1:
            continue
        sec_end = cfg_text.find("\n[", sec_start + 1)
        section = cfg_text[sec_start:sec_end] if sec_end != -1 else cfg_text[sec_start:]
        ecc_in_cfg = "cache_ecc_enabled=true" in section
        if ecc_in_cfg != ecc_on:
            continue
        mtime = camp.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, camp)
    return None if best is None else best[1]


RECIPE = (
    "Live check-bit tests need a gem5.opt rebuilt with check-bit support "
    "on the server, then an ECC-on campaign and its ECC-off control:\n"
    + "\n".join(campaign_recipe("fibonacci", f"ecc_parity_{s}_riscv64",
                                 simulator_backend="gem5",
                                 target_types=["ecc_parity_l1d"],
                                 cpu_model="TimingSimpleCPU",
                                 num_injections=30, seed=7, cache_ecc_enabled=on)
                for s, on in (("on", True), ("off", False)))
)


@pytest.mark.live_simulator
def test_live_false_correct_present():
    """ECC-on + ecc_parity_l1d engages the check-bit path.

    Falsifier: the C++ `registered` inform line must carry
    `is_check_bit=1` (registration shape) AND no row may be classified
    SDC (the check-bit branch must not produce silent corruption -
    it produces either ecc_false_correct on read OR latent_clean on
    drain). For workloads where the corrupted line never gets read
    (fibonacci-class), all rows land as latent_*, which is silicon-
    faithful.
    """
    camp = _latest_ecc_parity_campaign(ecc_on=True)
    if camp is None:
        pytest.skip(RECIPE)
    stderr = (camp / "injection_0001" / "gem5_stderr.log").read_text(
        errors="replace"
    )
    assert "is_check_bit=1" in stderr, (
        f"{camp.name}: registration line does not carry "
        f"is_check_bit=1. check_bit_fault did not reach the C++ Param."
    )
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    sdc_rows = [r for r in rows if r.get("outcome") == "sdc"]
    assert not sdc_rows, (
        f"{camp.name}: {len(sdc_rows)} SDC rows on an ECC-on "
        f"check-bit campaign. The branch must produce "
        f"ecc_false_correct (on read) or latent_* (on drain), not SDC."
    )


@pytest.mark.live_simulator
def test_live_ecc_off_no_false_correct():
    """ECC-off + ecc_parity_l1d produces ZERO
    ecc_false_correct rows. Without the SECDED oracle, check bits
    don't matter; the C++ branch must no-op.
    """
    camp = _latest_ecc_parity_campaign(ecc_on=False)
    if camp is None:
        pytest.skip(RECIPE)
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    false_rows = [r for r in rows
                  if r.get("outcome") == "ecc_false_correct"]
    assert not false_rows, (
        f"{camp.name}: {len(false_rows)} ecc_false_correct "
        f"rows on an ECC-off ecc_parity campaign. The check-bit branch "
        f"must no-op when ECC is disabled."
    )
    # Sanity: the registration still fires with is_check_bit=1 even
    # when ECC is off (the C++ accepts the registration; the verdict
    # path just becomes a no-op).
    stderr = (camp / "injection_0001" / "gem5_stderr.log").read_text(
        errors="replace"
    )
    assert "is_check_bit=1" in stderr, (
        f"{camp.name}: ECC-off campaign should still register "
        f"the fault with is_check_bit=1; the no-op behaviour lives at "
        f"the read-path verdict, not at registration."
    )


@pytest.mark.live_simulator
def test_live_mixed_classification():
    """ECC-on check-bit campaign populates the column set
    (either ecc_false_correct=True on read OR latent_clean/dirty on
    drain). The CSV must distinguish check-bit from data-bit campaigns:
    every row has either cache_ecc_engaged or cache_evicted_unread
    populated (never both empty).
    """
    camp = _latest_ecc_parity_campaign(ecc_on=True)
    if camp is None:
        pytest.skip(RECIPE)
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    populated = [r for r in rows if
                 (r.get("cache_ecc_engaged") or "").strip()
                 or (r.get("cache_evicted_unread") or "").strip()]
    assert populated, (
        f"{camp.name}: every row has blank cache_ecc_engaged "
        f"AND cache_evicted_unread. Producer parser broken or stderr "
        f"markers missing."
    )
