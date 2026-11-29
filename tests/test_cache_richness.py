# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Cache injection richness.

Offline checks (yaml parse, board-aware rejection, C++ set/way params)
verify the validator, the CacheCampaign geometry check and the
FIMController source without running gem5. Live checks verify CSV
column population and the requested set/way slot against real
campaigns in the campaign results.
"""

from __future__ import annotations

import csv
import json
import tempfile
from pathlib import Path
from typing import Optional

import pytest
from conftest import campaign_recipe, campaign_results

from fim.core.simulator_manifest import find_package_source


PKG = find_package_source()
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)


def _campaign_results_dir() -> Path:
    """The campaign results, or a path that does not exist when none is
    set, so the live tests skip."""
    return campaign_results() or Path("HFIM_CAMPAIGN_REPO-not-set")


# ---------------------------------------------------------------------------
# Offline: yaml parses + validator accepts/rejects per range
# ---------------------------------------------------------------------------


def test_cache_set_way_yaml_parsed():
    """validate_config accepts cache_set / cache_way; rejects
    negative; rejects on non-cache fault_target."""
    from fim.utils.config import validate_config, ConfigValidationError

    def base():
        return {
            "benchmark": "fibonacci_riscv64",
            "elf_path": "/tmp/x.elf",
            "seed": 7,
            "num_injections": 10,
            "num_workers": 1,
            "fault_model": "single_bit_flip",
            "target_types": ["cache_l1d"],
            "fault_target": "cache_l1d",
            "bit_width": 64,
            "timeout": 60,
            "injection_mode": "timer",
            "checkpoint_locations": ["main"],
            "gdb_port": 1234,
            "qmp_port": 4444,
            "output_dir": "/tmp",
            "golden_dir": "/tmp/g",
            "qemu_path": "qemu",
            "gdb_path": "gdb",
            "qemu_cpu": "rv64",
            "qemu_machine": "virt",
        }

    # valid: cache_set=5, cache_way=2
    cfg = base()
    cfg["cache_set"] = 5
    cfg["cache_way"] = 2
    validate_config(cfg)  # no raise

    # rejects negative
    cfg = base()
    cfg["cache_set"] = -1
    with pytest.raises(ConfigValidationError, match="cache_set"):
        validate_config(cfg)

    # rejects non-int
    cfg = base()
    cfg["cache_way"] = "two"
    with pytest.raises(ConfigValidationError, match="cache_way"):
        validate_config(cfg)

    # rejects cache_set on non-cache fault_target (register target).
    # NOTE: fault_target == "" is allowed (YAMLs without the key).
    cfg = base()
    cfg["fault_target"] = "register"
    cfg["target_types"] = ["register"]
    cfg["target_registers"] = ["a0"]
    cfg["cache_set"] = 0
    with pytest.raises(ConfigValidationError, match="cache_set"):
        validate_config(cfg)


# ---------------------------------------------------------------------------
# Offline: CacheCampaign rejects out-of-range set/way per board
# ---------------------------------------------------------------------------


def test_cache_set_out_of_range_rejected(tmp_path):
    """CacheCampaign __init__ raises when cache_set exceeds the
    board's n_sets. C906 l1d: 32kB / (64B * 4-way) = 128 sets, so
    cache_set=9999 is out of range."""
    from fim.campaigns.cache_campaign import CacheCampaign
    from fim.campaigns.base_campaign import CampaignExecutionError

    # Write a minimal campaign YAML pointing at the bundled C906 board.
    import yaml
    fim_repo = Path(__file__).resolve().parents[1]
    board_path = fim_repo / "fim" / "configs" / "boards" / "xuantie_c906.yaml"
    assert board_path.is_file(), f"board YAML missing: {board_path}"

    cfg = {
        "benchmark": "fibonacci_riscv64",
        "elf_path": str(fim_repo / "fim.elf"),
        "seed": 7,
        "num_injections": 10,
        "num_workers": 1,
        "fault_model": "single_bit_flip",
        "target_types": ["cache_l1d"],
        "fault_target": "cache_l1d",
        "bit_width": 64,
        "timeout": 60,
        "injection_mode": "timer",
        "checkpoint_locations": ["main"],
        "output_dir": str(tmp_path),
        "golden_dir": str(tmp_path),
        "board_spec": str(board_path),
        "cache_set": 9999,
        # A cache target runs on gem5 only; the
        # loader refuses cache keys on a QEMU campaign. The range check
        # under test runs in CacheCampaign.__init__, before any setup.
        "simulator_backend": "gem5",
    }
    cfg_path = tmp_path / "campaign.yaml"
    with cfg_path.open("w") as f:
        yaml.safe_dump(cfg, f)

    with pytest.raises(CampaignExecutionError, match="cache_set=9999"):
        CacheCampaign(str(cfg_path))


# ---------------------------------------------------------------------------
# Live: CSV cache_level/set/way population
# ---------------------------------------------------------------------------


def _has_landed_rows(csv_path: Path) -> bool:
    """True iff at least one row carries a real injected fault."""
    try:
        with csv_path.open() as fh:
            for row in csv.DictReader(fh):
                if row.get("outcome") == "infrastructure_failure":
                    continue
                try:
                    if int(row.get("original_value", "0"), 0) != int(row.get("faulty_value", "0"), 0):
                        return True
                except ValueError:
                    continue
    except (OSError, csv.Error):
        return False
    return False


def _find_cache_campaign(
    target: str = "cache_l1d",
    seed: int = 7,
    min_injections: int = 5,
    requires_set_way: Optional[bool] = None,
) -> Optional[Path]:
    """Locate a fibonacci cache campaign; optionally filter by whether
    its metadata declares cache_set/cache_way (campaign-level config)."""
    results = _campaign_results_dir()
    if not results.is_dir():
        return None
    for camp in sorted(
        results.glob("fibonacci*_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            with meta_path.open() as f:
                meta = json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) < min_injections:
                continue
            if meta.get("target_types") != [target]:
                continue
            # These tests pin the slot-selection mechanism under the plain
            # bit-flip model; a stuck-at campaign whose masked bits are
            # already at the stuck value legitimately writes no fault.
            if meta.get("fault_model", "single_bit_flip") != "single_bit_flip":
                continue
        except (OSError, ValueError):
            continue
        # A campaign with no landed fault (every row infrastructure_failure,
        # original == faulty) carries no evidence for these assertions and
        # must not displace one that did (an empty explicit slot is one
        # such campaign).
        if not _has_landed_rows(csv_path):
            continue
        if requires_set_way is True:
            # Heuristic: peek the CSV's first row for a populated set/way.
            try:
                with csv_path.open() as f:
                    row = next(csv.DictReader(f), None)
                if row and row.get("set", "") and row.get("way", ""):
                    return camp
                continue
            except (OSError, StopIteration):
                continue
        if requires_set_way is False:
            try:
                with csv_path.open() as f:
                    row = next(csv.DictReader(f), None)
                if row and not row.get("set", "") and not row.get("way", ""):
                    return camp
                continue
            except (OSError, StopIteration):
                continue
        return camp
    return None


@pytest.mark.live_simulator
def test_cache_columns_populated_when_explicit():
    """cache_l1d campaign with explicit cache_set/cache_way
    writes those values into the CSV `set` and `way` columns."""
    camp = _find_cache_campaign(requires_set_way=True)
    if camp is None:
        pytest.skip(
            "Needs a cache_l1d campaign that sets cache_set and cache_way. "
            "To make one, "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["cache_l1d"], cache_set=0, cache_way=0,
                              num_injections=5, seed=7)
        )
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    assert len(rows) >= 5, f"need >=5 rows, got {len(rows)}"
    # Every row must have a populated set + way (the campaign-level
    # config copied them in via base_campaign result building).
    bad = [r for r in rows if not r.get("set", "") or not r.get("way", "")]
    assert not bad, (
        f"{len(bad)} row(s) missing set/way. First: "
        f"injection_{bad[0]['injection_id']} set={bad[0].get('set')!r} "
        f"way={bad[0].get('way')!r}."
    )


@pytest.mark.live_simulator
def test_cache_random_fallback_still_works():
    """cache_l1d campaign WITHOUT cache_set/cache_way still
    completes (random block selection). CSV set/way
    columns can be empty - that's the random-fallback signal.
    """
    camp = _find_cache_campaign(requires_set_way=False)
    if camp is None:
        pytest.skip(
            "Needs a cache_l1d campaign withOUT explicit set/way. "
            "To make one, "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["cache_l1d"], num_injections=5, seed=7)
        )
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    assert len(rows) >= 5, f"need >=5 rows, got {len(rows)}"
    # Every row must have classified - random fallback should not
    # produce infrastructure_failure.
    bad = [r for r in rows if r["outcome"] in (
        "infrastructure_failure", "infrastructure", "")]
    assert not bad, (
        f"{len(bad)} row(s) failed to classify on random "
        "fallback. First: " + str(bad[0])
    )
    # cache_level OR target_name must carry the level. Older
    # campaigns left cache_level empty and put the level in
    # target_name; the base_campaign result-builder populates
    # cache_level explicitly. Accept either signal.
    levels = {r.get("cache_level", "") for r in rows} | \
             {r.get("target_name", "") for r in rows}
    assert "l1d" in levels, (
        f"no row carries 'l1d' in cache_level OR target_name. "
        f"Saw cache_level={set(r.get('cache_level','') for r in rows)} "
        f"target_name={set(r.get('target_name','') for r in rows)}."
    )


# ---------------------------------------------------------------------------
# Live: multi-level sweep
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_cache_sweep_visits_all_levels():
    """cache_level_sweep: [l1d, l1i] campaign produces rows
    at each level. Distribution should be roughly even but the
    assertion is "every requested level appears at least once".

    Implementation note: cache_level_sweep is currently a config-only
    knob; the CacheCampaign needs an _alternate_levels generator to
    actually cycle. Until that lands the test skips honestly.
    """
    results = _campaign_results_dir()
    if not results.is_dir():
        pytest.skip("No campaign results")
    found = None
    for camp in sorted(
        results.glob("fibonacci*_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            with meta_path.open() as f:
                meta = json.load(f)
            tt = meta.get("target_types") or []
            if len(tt) >= 2 and all(t.startswith("cache_l") for t in tt):
                found = camp
                break
        except (OSError, ValueError):
            continue
    if found is None:
        pytest.skip(
            "Needs a sweep campaign (target_types: [cache_l1d, "
            "cache_l1i]). Sweep dispatch requires a CacheCampaign "
            "extension."
        )
    rows = list(csv.DictReader((found / "injections.csv").open()))
    from collections import Counter
    levels = Counter(r.get("cache_level", "") for r in rows)
    expected = {t.replace("cache_", "") for t in
                json.load((found / "metadata.json").open()).get("target_types", [])}
    missing = expected - set(levels.keys())
    assert not missing, (
        f"sweep missed levels {sorted(missing)}. "
        f"Distribution: {dict(levels)}."
    )


@needs_pkg
def test_cpp_declares_and_honours_set_way_params():
    """The FIMController
    SimObject declares cache_set/cache_way, fim_inject.py forwards them,
    and the C++ cache injector selects the block through
    BaseTags::findBlockBySetAndWay instead of the random draw."""
    root = PKG / "integration"
    simobj = (root / "simobjects-fim" / "fim" / "FIMController.py").read_text()
    assert "cache_set = Param.Int(-1" in simobj and "cache_way = Param.Int(-1" in simobj
    cfg = (root / "configs" / "fim_inject.py").read_text()
    assert "cache_set=args.cache_set" in cfg and "cache_way=args.cache_way" in cfg
    cc = (root / "simobjects-fim" / "fim" / "fim_controller.cc").read_text()
    assert "findBlockBySetAndWay(cacheSet, cacheWay)" in cc


@pytest.mark.live_simulator
def test_cpp_honours_explicit_set_way_live():
    """Every injection_report.json of an explicit set/way campaign
    names exactly the requested slot, so the CSV's set/way columns
    document the slot the C++ actually touched."""
    camp = _find_cache_campaign(requires_set_way=True)
    if camp is None:
        pytest.skip(
            "Needs a fibonacci cache_l1d campaign with cache_set/"
            "cache_way set (same artifact as the explicit set/way columns test)."
        )
    with (camp / "injections.csv").open() as f:
        first = next(csv.DictReader(f))
    want = f"cache[set={int(first['set'])},way={int(first['way'])},"
    reports = sorted(camp.glob("injection_*/injection_report.json"))
    assert reports, f"no injection_report.json under {camp}"
    bad = []
    for r in reports:
        with r.open() as f:
            tgt = json.load(f).get("target", "")
        if not tgt.startswith(want):
            bad.append((r.parent.name, tgt))
    assert not bad, f"reports not on the requested slot {want!r}: {bad[:3]}"
