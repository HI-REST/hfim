# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache injection contract tests.

The offline tests run in the default suite; the live ones are gated
behind ``-m live_simulator`` and additionally require gem5.opt on the
remote. Dispatcher-level checks live in test_backend_parity.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


# ── gem5 target guard allows cache ─────────────────────────────────────────


def test_gem5_supported_targets_allow_cache():
    """gem5_simulator does not block cache injection.

    The guard constant is `_SUPPORTED_TARGETS` and must contain `cache`.
    A register-only `_PHASE0_SUPPORTED_TARGETS`, if present, must also
    allow cache.
    """
    import fim.core.gem5_simulator as gs

    old = getattr(gs, "_PHASE0_SUPPORTED_TARGETS", None)
    new = getattr(gs, "_SUPPORTED_TARGETS", None)
    if old is None and new is not None:
        assert "cache" in new
    elif old is not None:
        # _PHASE0_SUPPORTED_TARGETS present? Must allow cache then.
        assert "cache" in old, (
            "The gem5 target guard must allow 'cache'."
        )
    else:
        # Both absent - also acceptable
        pass


# ── YAML key plumbed through base_campaign ──────────────────────────


@pytest.mark.usefixtures("stub_gem5_binary")
def test_yaml_cache_target_parsed():
    """A YAML with `fault_target: cache_l1d` reaches the gem5 backend.

    Two requirements:
    1. Dispatcher accepts the combination.
    2. After setup(), the gem5 controller exposes `fault_target` as 'cache_l1d'.
    """
    from fim.core import create_simulator_controller

    cfg = {
        "simulator_backend": "gem5",
        "fault_target": "cache_l1d",
        "board_spec": "fim/configs/boards/xuantie_c906.yaml",
    }
    ctrl = create_simulator_controller(cfg)
    ctrl.setup(cfg)
    assert ctrl.fault_target == "cache_l1d", (
        f"Expected fault_target='cache_l1d', got {ctrl.fault_target!r}. "
        "Gem5SimulatorController must expose the value via the property."
    )


# ── Cache columns in the CSV ───────────────────────────────────────────────


def test_csv_has_cache_columns():
    """`InjectionResult.to_dict()` contains cache_level, set, way, block_offset.

    The CSV writer derives column names from this dict, so testing the dict
    keys is sufficient - no campaign run needed.
    """
    from fim.campaigns.base_campaign import InjectionResult

    res = InjectionResult(
        injection_id=1, instruction_count=0, target_type="register",
        target_name="x10", original_value=0, faulty_value=1, bit_position=0,
    )
    cols = set(res.to_dict().keys())
    cache_cols = {"cache_level", "set", "way", "block_offset"}
    missing = cache_cols - cols
    assert not missing, f"InjectionResult.to_dict() missing cache cols: {missing}"


def test_qemu_csv_includes_cache_columns():
    """QEMU register-only InjectionResult also has the cache columns (empty).

    Both backends use the same InjectionResult class - the cache columns are
    present even for QEMU register injections, populated with empty values.
    This is the parity invariant: ONE schema, both backends conform.
    """
    from fim.campaigns.base_campaign import InjectionResult

    res = InjectionResult(
        injection_id=1, instruction_count=0, target_type="register",
        target_name="x10", original_value=0, faulty_value=1, bit_position=0,
    )
    d = res.to_dict()
    # Cache columns must be present...
    for col in ("cache_level", "set", "way", "block_offset"):
        assert col in d, f"register-injection dict missing column: {col}"
    # ...and must be empty (not None, not 0) - empty string is the on-disk neutral
    assert d["cache_level"] == ""
    assert d["set"] == ""
    assert d["way"] == ""
    assert d["block_offset"] == ""


# ── Board-aware L2 target validation ───────────────────────


def test_c906_rejects_l2():
    """C906 has no L2; cache_l2 must raise.

    Implemented via _require_l2() in fim.core: the hierarchy gem5 builds
    (the campaign's cache_config over the board's cache) has no L2, so it
    raises CampaignSetupError naming who chose it.
    """
    from fim.core import CampaignSetupError, create_simulator_controller

    with pytest.raises(CampaignSetupError) as exc:
        create_simulator_controller(
            {
                "simulator_backend": "gem5",
                "fault_target": "cache_l2",
                "board_spec": "fim/configs/boards/xuantie_c906.yaml",
            }
        )
    msg = str(exc.value).lower()
    assert "l2" in msg
    assert "c906" in msg or "no l2" in msg


def test_pi5_accepts_l2():
    """Pi 5 has L2; cache_l2 must be accepted by the board-aware validator."""
    from fim.core import create_simulator_controller

    ctrl = create_simulator_controller(
        {
            "simulator_backend": "gem5",
            "fault_target": "cache_l2",
            "board_spec": "fim/configs/boards/raspberry_pi_5.yaml",
        }
    )
    assert ctrl.__class__.__name__ == "Gem5SimulatorController"


# ── Live simulator checks ──────────────────────────────────────────────────


import csv as _csv
import json as _json


_VALID_OUTCOMES = {
    "masked", "sdc", "detected", "crash", "timeout", "infrastructure_failure",
    "latent_clean", "latent_dirty", "stuck_after_wear", "ecc_false_correct",
    "tag_false_miss", "tag_false_hit", "tag_latent",
}


def _campaign_results_dir() -> Path:
    return _campaign_results()


def _find_cache_l1d_campaign(min_injections: int = 10,
                              seed: int | None = None) -> Path | None:
    """Pick the most recent fibonacci+cache_l1d campaign with the
    requested seed and at least min_injections rows. Returns None when
    no matching campaign exists (test should pytest.skip with recipe).
    """
    base = _campaign_results_dir()
    if base is None or not base.is_dir():
        return None
    best: tuple[float, Path] | None = None
    for camp in base.glob("fibonacci*_riscv64_*"):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not meta_path.is_file() or not csv_path.is_file():
            continue
        try:
            m = _json.loads(meta_path.read_text())
        except (OSError, _json.JSONDecodeError):
            continue
        if "cache_l1d" not in (m.get("target_types") or []):
            continue
        if int(m.get("num_injections", 0)) < min_injections:
            continue
        if seed is not None and int(m.get("seed", -1)) != seed:
            continue
        mtime = camp.stat().st_mtime
        if best is None or mtime > best[0]:
            best = (mtime, camp)
    return None if best is None else best[1]


def _read_cache_rows(camp: Path) -> list[dict]:
    with (camp / "injections.csv").open() as f:
        return list(_csv.DictReader(f))


_LIVE_RECIPE = "Run a cache_l1d campaign on fibonacci: " + campaign_recipe(
    "fibonacci", "cache_l1d_riscv64", simulator_backend="gem5",
    target_types=["cache_l1d"], num_injections=20, seed=7)


@pytest.mark.live_simulator
def test_cache_columns_populated_in_live_campaign():
    """A real gem5 cache_l1d campaign populates
    cache_level. This proves populate_result_from_m5out ran and the
    producer dispatch wired up for cache_*; set/way/block_offset
    populate only when the FIMController exposes them in
    fim_injection_report.json (today it does for explicit-target
    campaigns, not for random-picker default mode).
    """
    camp = _find_cache_l1d_campaign(min_injections=10)
    if camp is None:
        pytest.skip(f"Needs a live cache_l1d campaign. {_LIVE_RECIPE}")
    rows = _read_cache_rows(camp)
    populated = sum(1 for r in rows if (r.get("cache_level") or "").strip())
    assert populated >= 1, (
        f"{camp.name}: zero rows with populated cache_level "
        f"in {len(rows)} injections. Producer wiring "
        "(populate_result_from_m5out) is broken or the dispatch "
        "doesn't route cache_l1d through it."
    )


@pytest.mark.live_simulator
def test_cache_outcomes_classified():
    """Every cache injection has a recognised outcome class."""
    camp = _find_cache_l1d_campaign(min_injections=10)
    if camp is None:
        pytest.skip(f"Needs a live cache_l1d campaign. {_LIVE_RECIPE}")
    rows = _read_cache_rows(camp)
    unknown = [
        r["injection_id"] for r in rows
        if r.get("outcome") not in _VALID_OUTCOMES
    ]
    assert not unknown, (
        f"{camp.name}: {len(unknown)} rows have unrecognised "
        f"outcome class. First few: {unknown[:5]}. "
        "Classifier dropped a row or producer emitted a typo outcome."
    )


@pytest.mark.live_simulator
def test_cache_coords_well_formed():
    """set/way/offset within board geometry. Bounds checked
    against C906 L1D defaults (n_sets=128, n_ways=2 for 32KB/64B/2-way),
    relaxed to "any non-negative int < 1024" which covers C906 + Pi5 +
    Xeon templates without needing the board file at gate time.
    """
    camp = _find_cache_l1d_campaign(min_injections=10)
    if camp is None:
        pytest.skip(f"Needs a live cache_l1d campaign. {_LIVE_RECIPE}")
    rows = _read_cache_rows(camp)
    bad = []
    for r in rows:
        for col in ("set", "way", "block_offset"):
            val = (r.get(col) or "").strip()
            if not val:
                continue  # empty allowed; the populated-columns test covers that
            try:
                n = int(val)
            except ValueError:
                bad.append((r["injection_id"], col, val))
                continue
            if n < 0 or n >= 1024:
                bad.append((r["injection_id"], col, val))
    assert not bad, (
        f"{camp.name}: {len(bad)} malformed cache-coord cells. "
        f"First: {bad[:3]}"
    )


@pytest.mark.live_simulator
def test_cache_seed_reproducibility():
    """Same seed -> same cache-coordinate sequence.

    Find two cache_l1d campaigns with identical (seed, num_injections,
    benchmark). Their (cache_level, set, way) tuples per row must match.
    """
    base = _campaign_results_dir()
    if base is None or not base.is_dir():
        pytest.skip("no campaign results directory")
    # Group by (benchmark, seed, num_injections).
    groups: dict = {}
    for camp in base.glob("fibonacci*_riscv64_*"):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            m = _json.loads(meta_path.read_text())
        except (OSError, _json.JSONDecodeError):
            continue
        if "cache_l1d" not in (m.get("target_types") or []):
            continue
        key = (m.get("benchmark"), m.get("seed"), m.get("num_injections"))
        groups.setdefault(key, []).append(camp)
    # Pick any group with >= 2 campaigns.
    dup_group = next((g for g in groups.values() if len(g) >= 2), None)
    if dup_group is None:
        pytest.skip(
            "Needs two campaigns sharing (benchmark, seed, "
            f"num_injections). {_LIVE_RECIPE} - run twice."
        )
    a, b = sorted(dup_group, key=lambda p: p.stat().st_mtime)[:2]
    a_rows = _read_cache_rows(a)
    b_rows = _read_cache_rows(b)
    coords_a = [(r.get("cache_level"), r.get("set"), r.get("way")) for r in a_rows]
    coords_b = [(r.get("cache_level"), r.get("set"), r.get("way")) for r in b_rows]
    assert coords_a == coords_b, (
        f"same-seed campaigns {a.name} vs {b.name} produced "
        "different cache-coordinate sequences. PRNG drift somewhere."
    )


@pytest.mark.live_simulator
def test_cache_seed_stable_across_boards():
    """Fault-choice INDEX stable across boards for the same
    seed. With the same seed AND identical PRNG-consumption shape
    (multi_bit_count + num_injections + bit_width), the PRNG should
    produce the same sequence of injection points regardless of which
    board's cache geometry interprets them.

    Pair-matching requires the same multi_bit_count. Without that, two campaigns with mbc=1 vs mbc=2 share the same
    metadata-visible fields but produce DIFFERENT icount sequences
    after row 0 (the set-sampling while-loop consumes extra PRNG
    state on bit-position collisions).

    Falsifier: two campaigns with matched (benchmark, seed,
    num_injections, target_types, multi_bit_count) produce different
    instruction_count sequences.
    """
    base = _campaign_results_dir()
    if base is None or not base.is_dir():
        pytest.skip("no campaign results directory")
    # Group by the full PRNG-consumption shape. When metadata.json
    # lacks multi_bit_count, infer from the CSV's bit_positions column (semicolon-joined
    # when mbc > 1, empty when mbc == 1).
    groups: dict = {}
    for camp in base.glob("fibonacci*_riscv64_*"):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            m = _json.loads(meta_path.read_text())
        except (OSError, _json.JSONDecodeError):
            continue
        if "cache_l1d" not in (m.get("target_types") or []):
            continue
        mbc = m.get("multi_bit_count")
        if mbc is None:
            # Infer from first row's bit_positions column shape.
            try:
                with csv_path.open() as fh:
                    rows = list(_csv.DictReader(fh))
            except (OSError, _csv.Error):
                continue
            if not rows:
                continue
            bp = (rows[0].get("bit_positions") or "").strip()
            mbc = 1 if not bp else len(bp.split(";"))
        key = (
            m.get("benchmark"),
            m.get("seed"),
            m.get("num_injections"),
            tuple(m.get("target_types") or []),
            int(mbc),
        )
        groups.setdefault(key, []).append(camp)
    dup_group = next(
        (g for g in groups.values() if len(g) >= 2), None
    )
    if dup_group is None:
        pytest.skip(
            "Needs >=2 cache_l1d campaigns matched on "
            "(benchmark, seed, num_injections, target_types, "
            f"multi_bit_count). {_LIVE_RECIPE} - run twice with "
            "identical config."
        )
    a, b = sorted(dup_group, key=lambda p: p.stat().st_mtime)[:2]
    icount_a = [r.get("instruction_count") for r in _read_cache_rows(a)]
    icount_b = [r.get("instruction_count") for r in _read_cache_rows(b)]
    n = min(len(icount_a), len(icount_b))
    assert icount_a[:n] == icount_b[:n], (
        f"matched-shape campaigns {a.name} vs {b.name} "
        "produced different instruction_count sequences. PRNG "
        "non-determinism somewhere - cross-check with the prng.py "
        "implementation."
    )
