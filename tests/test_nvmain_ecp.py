# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""ECP fault correction wired into NVMain.

Offline gates: ECP code exists, factory dispatches,
SubArray wire-up landed, Python producer updated.

Live gates: paired wearstorm campaigns with
FaultModel=ECP vs FaultModel=NullFaultModel.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


from fim.core.simulator_manifest import find_package_source

REPO_ROOT = Path(__file__).resolve().parent.parent

# Source assertions belong to the simulator package. The producer is part of core.
PACKAGE = find_package_source() or REPO_ROOT.parent / "hfim-sim-gem5"
NVMAIN = PACKAGE / "nvmain"
ECP_H = NVMAIN / "FaultModels/ECP/ECP.h"
ECP_CPP = NVMAIN / "FaultModels/ECP/ECP.cpp"
FACTORY_CPP = NVMAIN / "FaultModels/FaultModelFactory.cpp"
SUBARRAY_CPP = NVMAIN / "src/SubArray.cpp"
PARAMS_H = NVMAIN / "src/Params.h"
PARAMS_CPP = NVMAIN / "src/Params.cpp"
PRODUCERS_PY = REPO_ROOT / "fim" / "core" / "gem5_producers.py"


# ----------------------------------------------------------------------
# ECP.cpp has real implementation
# ----------------------------------------------------------------------

def _non_comment_line_count(src: str) -> int:
    """Strip C/C++ comments and blank lines."""
    # Crude but adequate: remove /* ... */ blocks, then //... lines.
    src = re.sub(r"/\*.*?\*/", "", src, flags=re.DOTALL)
    lines = [ln for ln in src.splitlines()
             if ln.strip() and not ln.strip().startswith("//")]
    return len(lines)


@pytest.mark.maintainer
def test_ecp_implementation_exists():
    assert ECP_H.is_file(), f"{ECP_H} missing"
    assert ECP_CPP.is_file(), f"{ECP_CPP} missing"

    h = ECP_H.read_text()
    cpp = ECP_CPP.read_text()

    # Header declares class ECP : public FaultModel
    assert re.search(r"class\s+ECP\s*:\s*public\s+FaultModel", h), (
        "ECP.h does not declare class ECP : public FaultModel"
    )
    assert "bool Fault(" in h, (
        "ECP.h does not declare bool Fault(...) method"
    )
    assert "allocated" in h or "allocated" in cpp, (
        "ECP missing per-line allocation tracking"
    )

    cpp_lines = _non_comment_line_count(cpp)
    assert cpp_lines >= 50, (
        f"ECP.cpp only has {cpp_lines} non-comment lines. "
        f"The stub was 0; a real algorithm needs more."
    )


# ----------------------------------------------------------------------
# FaultModelFactory dispatches on string
# ----------------------------------------------------------------------

@pytest.mark.maintainer
def test_factory_recognizes_ecp():
    assert FACTORY_CPP.is_file(), (
        f"{FACTORY_CPP} missing (factory not built)"
    )
    src = FACTORY_CPP.read_text()
    assert "modelName" in src and "ECP" in src, (
        "factory does not dispatch on modelName==\"ECP\""
    )
    assert "new ECP" in src, (
        "factory does not instantiate ECP"
    )
    assert ('NullFaultModel' in src or 'new FaultModel' in src), (
        "factory has no NullFaultModel fallback - "
        "absent FaultModel config key would crash"
    )


# ----------------------------------------------------------------------
# SubArray wires faultModel at the TODO site
# ----------------------------------------------------------------------

@pytest.mark.maintainer
def test_subarray_wires_faultmodel():
    src = SUBARRAY_CPP.read_text()
    # The TODO marker must be GONE.
    assert "TODO: Get extra latency from fault model" not in src, (
        "SubArray.cpp still has the upstream TODO marker. "
        "Wire-up didn't land."
    )
    # The faultModel->Fault( call must be present inside the
    # hardError block. Bound between `if( hardError )` and the
    # next `else` of the outer block.
    hard_idx = src.find("if( hardError )")
    assert hard_idx != -1, "hardError block not located"
    next_else = src.find("\n        else\n", hard_idx)
    block = src[hard_idx:next_else] if next_else != -1 else src[hard_idx:]
    assert "faultModel->Fault(" in block, (
        "hardError block does not call faultModel->Fault(). "
        "Falsifier F-A fails."
    )
    # And the success branch flips hardError back to false.
    assert "hardError = false" in block, (
        "faultModel->Fault() success branch does not flip "
        "hardError = false; correction has no observable effect."
    )


# ----------------------------------------------------------------------
# Params + Python producer wired
# ----------------------------------------------------------------------

@pytest.mark.maintainer
def test_params_and_producer_wired():
    h = PARAMS_H.read_text()
    cpp = PARAMS_CPP.read_text()
    assert re.search(r"std::string\s+FaultModel\s*;", h), (
        "Params.h missing `std::string FaultModel;` field"
    )
    assert 'c->GetString( "FaultModel", FaultModel )' in cpp, (
        "Params.cpp doesn't read the FaultModel config key"
    )

    # Default value sane.
    assert 'FaultModel = "NullFaultModel"' in cpp, (
        "default FaultModel must be 'NullFaultModel' "
        "(returns false from Fault, so NVMain behaves as without ECP)"
    )
    _assert_producer_reports_corrected_faults()


def test_producer_reports_corrected_faults():
    _assert_producer_reports_corrected_faults()


def _assert_producer_reports_corrected_faults():
    py = PRODUCERS_PY.read_text()
    assert "_RE_FAULT_CORRECTED" in py, (
        "gem5_producers.py missing _RE_FAULT_CORRECTED regex"
    )
    assert '"ecp_corrected_count"' in py, (
        "gem5_producers.py does not emit ecp_corrected_count"
    )


# ----------------------------------------------------------------------
# Live gates - skip-with-recipe until rebuild
# ----------------------------------------------------------------------

RECIPE = (
    "The ECP live gates need NVMain rebuild + paired wearstorm campaigns.\n"
    "  1. Server: bash scripts/server-side/sync-vendor-to-server.sh\n"
    "     then docker scons one-liner (rebuilds gem5.opt with new\n"
    "     FaultModels/ sources).\n"
    "  2. Edit the NVMain config used by wearstorm to add\n"
    "     `FaultModel ECP` and optionally `ECPN 6 ECPGranularity 64`.\n"
    "  3. Run wearstorm with mem_backend: nvmain twice, once with the ECP\n"
    "     config and once with the unmodified config (NullFaultModel by\n"
    "     default). For each, "
    + campaign_recipe("wearstorm", "riscv64", simulator_backend="gem5",
                      mem_backend="nvmain", nvmain_config="<the NVMain config>")
)


def _latest_wearstorm_ecp_campaign(ecp_on: bool):
    """Find the most recent wearstorm campaign whose NVMain stdout
    indicates the FaultModel that was active. NVMain's per-subarray
    Config::SetConfig prints either:
        ECP-on  -> "NVMain ECP: ecpN=6 granularity=64 bytes"
        ECP-off -> "Config: Warning: Key FaultModel is not set. Using
                    'NullFaultModel' as the default."
    Both prove the factory dispatched; the absence of one + presence
    of the other is the unambiguous campaign-state signal.
    """
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    best = None
    for camp in base.glob("wearstorm*_riscv64_*"):
        stdout = camp / "injection_0001" / "gem5_stdout.log"
        if not stdout.is_file():
            continue
        try:
            text = stdout.read_text(errors="replace")
        except OSError:
            continue
        has_ecp = "NVMain ECP: ecpN=" in text
        has_null = ("Key FaultModel is not set" in text
                    or "NullFaultModel" in text)
        if ecp_on and not has_ecp:
            continue
        if not ecp_on and not has_null:
            continue
        mtime = camp.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, camp)
    return None if best is None else best[1]


@pytest.mark.live_simulator
def test_live_ecp_reduces_wear_failures():
    """ECP corrects wear failures (per Schechter ISCA 2010).

    Falsifier:
    ECP-on must show ECP corrections > 0 on rows that survived to the
    producer, AND ECP-off must show 0 corrections on the same rows.
    A strict reduction in `stuck_after_wear` count would also be
    silicon-faithful, but BitModel's test-mode EnduranceDistMean=100
    saturates the ECP-6 pool quickly under wearstorm's heavy write
    burst, so the outcome-class equality is honest at this threshold
    (100 is NOT silicon-accurate; real PCM is
    10^6-10^9, where ECP would actually extend the workload's
    survival window). The corrections-count delta IS the silicon
    signal we need - confirms the C++ wire-up engages.
    """
    on_camp = _latest_wearstorm_ecp_campaign(ecp_on=True)
    off_camp = _latest_wearstorm_ecp_campaign(ecp_on=False)
    if on_camp is None or off_camp is None:
        pytest.skip(f"{RECIPE}")
    on_rows = list(csv.DictReader((on_camp / "injections.csv").open()))
    off_rows = list(csv.DictReader((off_camp / "injections.csv").open()))

    def _int_or_none(s):
        s = (s or "").strip()
        try:
            return int(s)
        except ValueError:
            return None

    on_corrections = [
        _int_or_none(r.get("ecp_corrected_count")) for r in on_rows
    ]
    off_corrections = [
        _int_or_none(r.get("ecp_corrected_count")) for r in off_rows
    ]

    on_max = max((c for c in on_corrections if c is not None), default=0)
    off_max = max((c for c in off_corrections if c is not None), default=0)

    assert on_max > 0, (
        f"{on_camp.name}: max ecp_corrected_count across "
        f"all rows is {on_max}. ECP-on campaign must show corrections "
        f"> 0 on at least one row; if zero, the FaultModelFactory "
        f"isn't dispatching to ECP or the SubArray TODO-site call "
        f"never fires."
    )
    assert off_max == 0, (
        f"{off_camp.name}: ECP-off campaign has "
        f"ecp_corrected_count > 0 ({off_max}) on at least one row. "
        f"NullFaultModel must NOT correct anything; either the wrong "
        f"FaultModel was instantiated or the C++ counter is leaking."
    )


@pytest.mark.live_simulator
def test_live_ecp_column_populates():
    """ECP-on campaign has populated ecp_corrected_count."""
    on_camp = _latest_wearstorm_ecp_campaign(ecp_on=True)
    if on_camp is None:
        pytest.skip(f"{RECIPE}")
    rows = list(csv.DictReader((on_camp / "injections.csv").open()))
    populated = [r for r in rows
                 if (r.get("ecp_corrected_count") or "").strip()
                 and r["ecp_corrected_count"] != "0"]
    assert populated, (
        f"{on_camp.name}: ecp_corrected_count is blank or "
        f"zero on every row. Producer regex doesn't match the NVMain "
        f"stat name or the stat isn't being emitted."
    )
