# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Per-level cache ECC policy (parity / SECDED / none).

Offline gates: validator, preset, plumbing.
Live gates: paired campaigns with L1D parity vs L2 SECDED.
"""

from __future__ import annotations

import csv
import re
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
GEM5_CONTROLLER = REPO_ROOT / "fim" / "core" / "gem5_controller.py"
GEM5_SIMULATOR = REPO_ROOT / "fim" / "core" / "gem5_simulator.py"
GEM5_LAUNCH = REPO_ROOT / "fim" / "core" / "gem5_launch.py"
# The gem5 sources live in the HI-REST/hfim-sim-gem5 package; resolve
# the package checkout rather than a path inside this repository.
from fim.core.simulator_manifest import find_package_source  # noqa: E402
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)

PKG = find_package_source()
VENDOR_BASE_CC = (
    PKG / "gem5" / "src" / "mem" / "cache" / "base.cc" if PKG else None
)
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)
C906_PRESET = (
    REPO_ROOT / "fim" / "configs" / "ecc_policies" / "c906.yaml"
)


def _base_config():
    return {
        "benchmark": "fibonacci",
        "num_injections": 1,
        "seed": 7,
        "fault_model": "single_bit_flip",
        "bit_width": 64,
        "target_types": ["cache_l1d"],
        "fault_target": "cache_l1d",
        "timeout": 60,
    }


# ----------------------------------------------------------------------
# Validator accepts cache_ecc_policy_l*
# ----------------------------------------------------------------------

def test_validator_accepts():
    from fim.utils.config import validate_config, ConfigValidationError

    base = _base_config()
    base["cache_ecc_enabled"] = True

    for level_key in ("cache_ecc_policy_l1d", "cache_ecc_policy_l1i",
                       "cache_ecc_policy_l2"):
        for value in ("parity", "secded", "none"):
            validate_config({**base, level_key: value})

    # Unknown values rejected.
    with pytest.raises(ConfigValidationError, match="cache_ecc_policy"):
        validate_config({**base, "cache_ecc_policy_l1d": "hamming72"})


# ----------------------------------------------------------------------
# Validator rejects ECC-off + non-none policy
# ----------------------------------------------------------------------

def test_validator_rejects_inconsistent():
    from fim.utils.config import validate_config, ConfigValidationError

    base = _base_config()
    base["cache_ecc_enabled"] = False

    # ECC off + per-level policy demanding ECC -> rejected.
    with pytest.raises(ConfigValidationError,
                       match="requires cache_ecc_enabled=true"):
        validate_config({
            **base,
            "cache_ecc_policy_l1d": "parity",
        })

    # ECC off + policy=none -> allowed (consistent).
    validate_config({
        **base,
        "cache_ecc_policy_l1d": "none",
    })

    # ECC on + any policy -> allowed.
    validate_config({
        **base,
        "cache_ecc_enabled": True,
        "cache_ecc_policy_l1d": "parity",
        "cache_ecc_policy_l2": "secded",
    })


# ----------------------------------------------------------------------
# C906 preset YAML exists and is sane
# ----------------------------------------------------------------------

def test_c906_preset_shape():
    assert C906_PRESET.is_file(), f"{C906_PRESET} missing"
    data = yaml.safe_load(C906_PRESET.read_text())
    assert data.get("cache_ecc_enabled") is True
    assert data.get("cache_ecc_policy_l1d") == "parity"
    assert data.get("cache_ecc_policy_l1i") == "parity"
    assert data.get("cache_ecc_policy_l2") == "secded"


# ----------------------------------------------------------------------
# Python plumbing forwards per-level policy
# ----------------------------------------------------------------------

@needs_pkg
def test_python_plumbing():
    ctrl_src = GEM5_CONTROLLER.read_text()
    sim_src = GEM5_SIMULATOR.read_text()

    # gem5_controller accepts the three kwargs + emits CLI flags.
    for key in ("cache_ecc_policy_l1d", "cache_ecc_policy_l1i",
                "cache_ecc_policy_l2"):
        assert key in ctrl_src, (
            f"{key} missing from gem5_controller.py"
        )
    assert "--cache-ecc-policy-l1d" in ctrl_src, (
        "gem5_controller.py missing --cache-ecc-policy-l1d "
        "CLI flag"
    )

    # The gem5 View reads them and gem5_simulator
    # forwards the View's values.
    launch_src = GEM5_LAUNCH.read_text()
    for key in ("cache_ecc_policy_l1d", "cache_ecc_policy_l1i",
                "cache_ecc_policy_l2"):
        assert f'g("{key}")' in launch_src, (
            f"gem5_launch.py does not read {key} from config"
        )
        assert f"{key}=self.view.{key}" in sim_src, (
            f"gem5_simulator.py does not forward {key}"
        )

    # vendor C++ has the parity branch.
    cc = VENDOR_BASE_CC.read_text()
    assert "policy_parity" in cc, (
        "applyFimEccDecode missing policy_parity branch"
    )
    assert "parity_detected" in cc or "parity_silent" in cc, (
        "applyFimEccDecode missing parity verdict markers"
    )


# ----------------------------------------------------------------------
# Live gates - skip-with-recipe until paired campaigns
# ----------------------------------------------------------------------

RECIPE = (
    "The per-level ECC live gates need a gem5.opt rebuild + paired campaigns. Recipe:\n"
    "  1. Server: bash scripts/server-side/sync-vendor-to-server.sh\n"
    "     then the Docker scons one-liner.\n"
    "  2. "
    + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                      target_types=["cache_l1d"], cpu_model="TimingSimpleCPU",
                      num_injections=20, seed=7, cache_ecc_enabled=True)
    + "\n     For the L1D parity case add cache_ecc_policy_l1d: parity."
)


def _latest_policy_campaign(level: str, policy: str):
    """Find a fibonacci campaign whose FIMController config dump has
    cache_ecc_policy=<policy>. We accept campaigns where the verdict
    never fired (latent_clean case) because the falsifier-shaped
    assertion is "no SDC on this policy", not "parity_detected was
    emitted".
    """
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    best = None
    for camp in base.glob("fibonacci*_riscv64_*"):
        cfg = camp / "injection_0001" / "config.ini"
        if not cfg.is_file():
            continue
        try:
            cfg_text = cfg.read_text()
        except OSError:
            continue
        if f"cache_ecc_policy={policy}" not in cfg_text:
            continue
        mtime = camp.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, camp)
    return None if best is None else best[1]


@pytest.mark.live_simulator
def test_live_l1d_parity_detects():
    """L1D parity: zero `masked` rows from correction, but
    detected/latent permitted.
    """
    camp = _latest_policy_campaign("l1d", "parity")
    if camp is None:
        pytest.skip(f"{RECIPE}")
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    # If any row classifies as detected, that's the correct signal.
    # The falsifier: no row should classify as `masked` from a
    # SECDED-style 1-bit correction.
    # (Latent_clean is permitted for never-read lines.)
    masked_rows = [r for r in rows if r.get("outcome") == "masked"]
    # SDC must also be zero (parity doesn't silently miss 1-bit).
    sdc_rows = [r for r in rows if r.get("outcome") == "sdc"]
    assert not sdc_rows, (
        f"{camp.name}: {len(sdc_rows)} SDC rows on a parity "
        f"campaign. Parity catches every odd-bit fault that reaches a "
        f"read; SDC implies the policy isn't engaging."
    )
    # If masked rows exist, they must come from never-read latent
    # path, not from oracle correction. Verify via the engaged flag.
    bad_masked = [
        r for r in masked_rows
        if (r.get("cache_ecc_engaged") or "").strip() == "True"
    ]
    assert not bad_masked, (
        f"{camp.name}: {len(bad_masked)} rows classified "
        f"masked AFTER ECC engaged on a parity-only policy. Parity "
        f"detects, it does not correct - the model is mis-classifying."
    )


@pytest.mark.live_simulator
def test_live_l2_secded_masks():
    """L2 SECDED: no SDC on 1-bit faults (SECDED corrects)."""
    camp = _latest_policy_campaign("l2", "secded")
    if camp is None:
        pytest.skip(f"{RECIPE}")
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    sdc_rows = [r for r in rows if r.get("outcome") == "sdc"]
    assert not sdc_rows, (
        f"{camp.name}: {len(sdc_rows)} SDC rows on an L2 "
        f"SECDED campaign. SECDED must correct every 1-bit fault that "
        f"reaches a read."
    )
