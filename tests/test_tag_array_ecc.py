# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Tag-array ECC (parity) injection.

Offline gates: outcome classes, validator, vendor shadow map, FIM
dispatch, producer parser.

Live gates: cache_tag_parity fibonacci campaign.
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
_TAGS = PKG / "gem5" / "src" / "mem" / "cache" / "tags" if PKG else None
_SIMOBJ = PKG / "integration" / "simobjects-fim" / "fim" if PKG else None
VENDOR_TAGS_H = _TAGS / "base.hh" if PKG else None
VENDOR_TAGS_CC = _TAGS / "base.cc" if PKG else None
ULTRA_HH = _SIMOBJ / "ultra_injector.hh" if PKG else None
ULTRA_CC = _SIMOBJ / "ultra_injector.cc" if PKG else None
FIM_CC = _SIMOBJ / "fim_controller.cc" if PKG else None


def _base_config():
    return {
        "benchmark": "fibonacci",
        "num_injections": 1,
        "seed": 7,
        "fault_model": "single_bit_flip",
        "bit_width": 64,
        "timeout": 60,
    }


# ----------------------------------------------------------------------
# Outcome classes registered
# ----------------------------------------------------------------------

def test_outcome_classes():
    from fim.analysis.classifier import Outcome, OUTCOME_CLASSES

    assert Outcome.TAG_FALSE_MISS.value == "tag_false_miss"
    assert Outcome.TAG_FALSE_HIT.value == "tag_false_hit"
    assert Outcome.TAG_LATENT.value == "tag_latent"
    for v in ("tag_false_miss", "tag_false_hit", "tag_latent"):
        assert v in OUTCOME_CLASSES


# ----------------------------------------------------------------------
# Validator accepts cache_tag_parity
# ----------------------------------------------------------------------

def test_validator_accepts():
    from fim.utils.config import validate_config

    base = _base_config()
    validate_config({
        **base,
        "fault_target": "cache_tag_parity",
        "target_types": ["cache_tag_parity"],
    })


# ----------------------------------------------------------------------
# BaseTags carries the shadow map
# ----------------------------------------------------------------------

@needs_pkg
def test_vendor_carries_tag_shadow_map():
    h = VENDOR_TAGS_H.read_text()
    cc = VENDOR_TAGS_CC.read_text()

    assert "fimTagFaultMap" in h, (
        "base.hh missing fimTagFaultMap member"
    )
    assert "struct FimTagFaultRecord" in h, (
        "base.hh missing FimTagFaultRecord struct"
    )
    for sig in ("registerFimTagFault", "fimDrainTagFaults"):
        assert sig in h, (
            f"base.hh missing {sig} declaration"
        )

    # findBlock must consult the shadow map.
    findblock_start = cc.find("BaseTags::findBlock(Addr addr")
    assert findblock_start != -1, (
        "BaseTags::findBlock not found"
    )
    next_fn = cc.find("\nvoid\nBaseTags::", findblock_start + 1)
    body = (cc[findblock_start:next_fn]
            if next_fn != -1 else cc[findblock_start:])
    assert "fimTagFaultMap.find(" in body, (
        "findBlock body does not consult fimTagFaultMap"
    )
    # Must emit at least the false_miss / false_hit / latent markers.
    for verdict in ("false_miss", "false_hit", "latent"):
        assert f"FIM-TAG {verdict}" in body, (
            f"findBlock missing FIM-TAG {verdict} marker"
        )


# ----------------------------------------------------------------------
# UltraInjector + FIMController wire the shadow path
# ----------------------------------------------------------------------

@needs_pkg
def test_fim_dispatches_shadow_path():
    ultra_hh = ULTRA_HH.read_text()
    ultra_cc = ULTRA_CC.read_text()
    fim_cc = FIM_CC.read_text()

    assert "injectCacheTagShadow" in ultra_hh, (
        "ultra_injector.hh missing injectCacheTagShadow decl"
    )

    # Locate the shadow injector body and verify it (a) calls
    # registerFimTagFault and (b) does NOT call setTag.
    shadow_start = ultra_cc.find("UltraInjector::injectCacheTagShadow")
    assert shadow_start != -1, (
        "injectCacheTagShadow definition missing"
    )
    next_fn = ultra_cc.find("\nUltraInjector::", shadow_start + 1)
    shadow_body = (ultra_cc[shadow_start:next_fn]
                   if next_fn != -1 else ultra_cc[shadow_start:])
    assert "registerFimTagFault" in shadow_body, (
        "injectCacheTagShadow does not call "
        "registerFimTagFault"
    )
    assert "setTag(" not in shadow_body, (
        "injectCacheTagShadow calls setTag(); should "
        "leave storage clean and use the shadow map instead"
    )

    # FIMController dispatch branch.
    assert 'faultType == "cache_tag_parity"' in fim_cc, (
        "fim_controller.cc missing cache_tag_parity dispatch"
    )
    assert "injectCacheTagShadow" in fim_cc, (
        "fim_controller.cc does not route to "
        "injectCacheTagShadow"
    )


# ----------------------------------------------------------------------
# Producer parses FIM-TAG verdicts
# ----------------------------------------------------------------------

def test_producer_parses_verdicts(tmp_path):
    from fim.core.gem5_producers import parse_tag_parity_verdict

    cases = [
        ("FIM-TAG false_miss set=12 way=1 stored_tag=0x100 "
         "corrupted_tag=0x101 lookup_tag=0x100\n",
         "tag_false_miss"),
        ("FIM-TAG false_hit set=5 way=0 stored_tag=0x200 "
         "corrupted_tag=0x205 lookup_tag=0x205\n",
         "tag_false_hit"),
        ("FIM-TAG latent set=3 way=2 mask=0x4\n",
         "tag_latent"),
        ("FIM-TAG latent_unconsumed set=8 way=1 mask=0x10 "
         "(end-of-sim drain)\n",
         "tag_latent"),
        ("FIM-TAG registered set=1 way=0 tag_mask=0x2\n",
         "tag_latent"),
    ]
    for marker, expected_outcome in cases:
        d = tmp_path / expected_outcome
        d.mkdir(exist_ok=True)
        (d / "gem5_stderr.log").write_text(marker)
        out = parse_tag_parity_verdict(str(d))
        assert out.get("tag_fault_engaged") is True, (
            f"missing tag_fault_engaged for marker: "
            f"{marker!r}"
        )
        assert out.get("outcome") == expected_outcome, (
            f"marker {marker!r} expected {expected_outcome}, "
            f"got {out.get('outcome')!r}"
        )

    # No FIM-TAG markers -> empty dict.
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "gem5_stderr.log").write_text("nothing here\n")
    assert parse_tag_parity_verdict(str(empty)) == {}


# ----------------------------------------------------------------------
# Live gates
# ----------------------------------------------------------------------

RECIPE = (
    "The tag-parity live gates need rebuilt gem5.opt with vendor tag-shadow "
    "code + a cache_tag_parity campaign. Recipe:\n"
    "  1. Server rebuild via sync-vendor-to-server.sh + docker scons.\n"
    "  2. "
    + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                      target_types=["cache_tag_parity"], cpu_model="TimingSimpleCPU",
                      num_injections=20, seed=7)
)


def _latest_tag_parity_campaign():
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    best = None
    for camp in base.glob("fibonacci*_riscv64_*"):
        stderr = camp / "injection_0001" / "gem5_stderr.log"
        if not stderr.is_file():
            continue
        try:
            text = stderr.read_text(errors="replace")
        except OSError:
            continue
        if "FIM-TAG registered" not in text:
            continue
        mtime = camp.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, camp)
    return None if best is None else best[1]


@pytest.mark.live_simulator
def test_live_tag_verdict_present():
    """cache_tag_parity campaign produces tag_* outcome."""
    camp = _latest_tag_parity_campaign()
    if camp is None:
        pytest.skip(f"{RECIPE}")
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    verdict_rows = [r for r in rows if r.get("outcome") in
                    ("tag_false_miss", "tag_false_hit", "tag_latent")]
    assert verdict_rows, (
        f"{camp.name}: zero tag_* outcome rows. Either the "
        f"BaseTags::findBlock hook isn't engaging or the producer "
        f"isn't parsing the FIM-TAG markers."
    )


@pytest.mark.live_simulator
def test_live_tag_engaged_column():
    """tag_fault_engaged CSV column populates."""
    camp = _latest_tag_parity_campaign()
    if camp is None:
        pytest.skip(f"{RECIPE}")
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    engaged = [r for r in rows
               if (r.get("tag_fault_engaged") or "").strip() == "True"]
    assert engaged, (
        f"{camp.name}: tag_fault_engaged blank on every row. "
        f"Producer parser not setting the column."
    )
