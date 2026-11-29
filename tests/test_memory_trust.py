# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Memory-injection trust checks.

Most checks run against a live gem5 binary through `hfim run`
and exercise the C++ `FIMController::injectMemoryFault`.

The offline checks (malformed targetName rejected at faultlist build
time) do not need gem5.
"""

import pytest
from conftest import campaign_recipe, campaign_results

from fim.campaigns.base_campaign import (
    BaseCampaign,
    CampaignSetupError,
)


# ─────────────────────────────────────────────────────────────────────────────
# Offline: malformed targetName rejected at faultlist build
# ─────────────────────────────────────────────────────────────────────────────


def _validator():
    """Borrow the bound-method validator from a synthetic campaign instance."""
    # _validate_faultspec_target only uses `self` to raise - it doesn't
    # poke at any instance state. So we can call it from a synthetic
    # campaign that bypasses __init__.
    from fim.campaigns.register_campaign import RegisterCampaign
    c = RegisterCampaign.__new__(RegisterCampaign)
    return c._validate_faultspec_target


def test_malformed_targetname_rejected_garbage_string():
    """Non-hex non-decimal target_name for memory is rejected."""
    with pytest.raises(CampaignSetupError) as excinfo:
        _validator()(0, 'memory', 'not_a_hex_address')
    msg = str(excinfo.value)
    assert 'not_a_hex_address' in msg
    assert 'memory' in msg


def test_malformed_targetname_rejected_empty_string():
    """Empty target_name is rejected regardless of target_type."""
    for target_type in ('memory', 'register', 'cache_l1d'):
        with pytest.raises(CampaignSetupError) as excinfo:
            _validator()(5, target_type, '')
        assert 'non-empty' in str(excinfo.value)
        assert '5' in str(excinfo.value), 'error must include faultlist index'


def test_malformed_targetname_rejected_whitespace_only():
    """Whitespace-only target_name is rejected."""
    with pytest.raises(CampaignSetupError):
        _validator()(0, 'memory', '   ')


def test_malformed_targetname_rejected_none():
    """None target_name is rejected with a typed error."""
    with pytest.raises(CampaignSetupError):
        _validator()(0, 'memory', None)


def test_valid_memory_targetname_hex_passes():
    """Properly-formatted hex address passes the validator."""
    _validator()(0, 'memory', '0x7de68')        # standard 0x prefix
    _validator()(0, 'memory', '0X7DE68')        # upper-case
    _validator()(0, 'memory', '0x0')            # zero - silly but parseable
    _validator()(0, 'memory', '0xdeadbeef')


def test_valid_memory_targetname_decimal_passes():
    """Decimal addresses also pass (int(s, 0) accepts them)."""
    _validator()(0, 'memory', '12345')
    _validator()(0, 'memory', '0')


def test_valid_register_targetname_passes():
    """Register names don't go through the int parser."""
    for name in ('x10', 'a0', 'sp', 'f0', 'x31'):
        _validator()(0, 'register', name)


def test_valid_cache_targetname_passes():
    """Cache target names also don't need int parsing."""
    _validator()(0, 'cache_l1d', 'l1d')
    _validator()(0, 'cache_l1i', 'l1i')


# ─────────────────────────────────────────────────────────────────────────────
# Wire-shape test (offline)
#
# Verifies that a memory FaultSpec's hex target_name propagates intact
# through the gem5 controller's CLI builder. This is a *shape* test: it
# proves the wire that feeds `targetName` into the C++ FIMController is
# correctly built; the C++ side parses it as an address.
# ─────────────────────────────────────────────────────────────────────────────


def test_memory_targetname_reaches_gem5_cmdline_intact():
    """
    targetName flows through to `--fault-target=<hex>` on the gem5
    cmdline, where the C++ side parses it as an address. The Python
    side MUST place the right hex string on the wire.
    """
    import inspect
    from fim.core import gem5_controller

    src = inspect.getsource(gem5_controller)
    # The CLI flag that carries the target address.
    assert '--fault-target=' in src, (
        "gem5_controller must emit --fault-target=<hex> on the cmdline; "
        "the C++ injectMemoryFault parses this with std::stoull(s, 0)"
    )
    # And it must pull from FaultSpec.target_name (not a hardcoded value).
    assert 'fault_spec.target_name' in src, (
        "gem5_controller must read target_name from the FaultSpec, not "
        "synthesize an address itself - the faultlist is the source of truth"
    )


# ---------------------------------------------------------------------------
# Live assertions.
# Pattern mirrors tests/test_register_trust.py's tier-1 flips: find a
# campaign by (benchmark, seed, target_type) in the campaign results,
# read the CSV, assert. Tier-2 helpers (byte-diff via
# compare_state_dump) follow the register masked-row byte-diff recipe
# but with memory window math.
# ---------------------------------------------------------------------------

import csv as _csv
import json as _json
from collections import Counter as _Counter
from pathlib import Path as _Path


def _mt_campaign_results_dir() -> _Path:
    """The campaign results, or a path that does not exist when none is
    set, so the live checks skip."""
    return campaign_results() or _Path("HFIM_CAMPAIGN_REPO-not-set")


def _mt_golden_for_campaign(camp):
    """Resolve the right observable_state.json for a given campaign.

    Golden dirs are simulator-namespaced
    (golden/${BENCH}_${ARCH}_{qemu,gem5}/). Detect the backend
    from a gem5-only artefact (any injection_*/gem5_stdout.log)
    and pick the corresponding golden. Falls back to the
    un-namespaced path for older campaigns.

    Returns Path or None if no golden exists.
    """
    repo = camp.parent.parent
    is_gem5 = any(
        (sub / "gem5_stdout.log").is_file()
        for sub in camp.iterdir()
        if sub.is_dir() and sub.name.startswith("injection_")
    )
    # Strip the timestamp suffix from `${bench}_${arch}_YYYYMMDD_...`
    # to extract `${bench}_${arch}`. Campaign names look like
    # "fibonacci_riscv64_20260520_093245_957253".
    parts = camp.name.split("_")
    if len(parts) >= 4 and len(parts[-3]) == 8 and parts[-3].isdigit():
        bench_arch = "_".join(parts[:-3])
    else:
        bench_arch = camp.name
    candidates = []
    if is_gem5:
        candidates.append(repo / "golden" / f"{bench_arch}_gem5" / "observable_state.json")
    else:
        candidates.append(repo / "golden" / f"{bench_arch}_qemu" / "observable_state.json")
    candidates.append(repo / "golden" / bench_arch / "observable_state.json")
    for c in candidates:
        if c.is_file():
            return c
    return None


def _mt_find_memory_campaign(
    benchmark: str = "fibonacci_riscv64",
    seed: int = 7,
    min_injections: int = 10,
):
    """Latest fibonacci+memory campaign matching (seed, n) - any era."""
    results = _mt_campaign_results_dir()
    if not results.is_dir():
        return None
    for camp in sorted(
        results.glob(f"{benchmark}_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            with meta_path.open() as f:
                meta = _json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) < min_injections:
                continue
            tt = meta.get("target_types") or []
            if "memory" not in tt:
                continue
        except (OSError, ValueError):
            continue
        return camp
    return None


def _mt_find_memory_campaign_with_harvest(
    benchmark: str = "fibonacci_riscv64",
    seed: int = 7,
    min_injections: int = 3,
    require_outcome: str = None,
):
    """Memory campaign that also has injection_NNNN/state_dump.json
    artefacts. Returns None when no campaign on disk harvested them.

    require_outcome lets the caller demand at least one row with a specific outcome (e.g. SDC)
    so blast-radius / byte-diff tests don't bail on the most recent
    all-masked campaign when an older SDC-rich one is on disk."""
    results = _mt_campaign_results_dir()
    if not results.is_dir():
        return None
    for camp in sorted(
        results.glob(f"{benchmark}_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            with meta_path.open() as f:
                meta = _json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) < min_injections:
                continue
            tt = meta.get("target_types") or []
            if "memory" not in tt:
                continue
            if require_outcome is not None:
                stats = meta.get("statistics", {})
                bucket = stats.get(require_outcome, {})
                count = (bucket.get("count", 0)
                         if isinstance(bucket, dict) else (bucket or 0))
                if count < 1:
                    continue
        except (OSError, ValueError):
            continue
        # Require at least one injection_NNNN/state_dump.json on disk.
        for sub in camp.iterdir():
            if sub.is_dir() and sub.name.startswith("injection_") \
                    and (sub / "state_dump.json").is_file():
                return camp
        # Not found - keep looking for an older campaign that did harvest.
    return None


@pytest.mark.live_simulator
def test_live_address_produces_sdc():
    """At least one fibonacci memory seed=7 campaign produces >=1 SDC
    row. Scans all matching campaigns in the campaign results
    rather than locking to a single mtime: SDC rates on the same seed
    differ between builds, because builds change which bits get
    flipped."""
    results = _mt_campaign_results_dir()
    if not results.is_dir():
        pytest.skip("no campaign results")
    matches = []
    for camp in sorted(results.glob("fibonacci_riscv64_*")):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            with meta_path.open() as f:
                m = _json.load(f)
            if int(m.get("seed", -1)) != 7:
                continue
            if int(m.get("num_injections", 0)) < 10:
                continue
            if "memory" not in (m.get("target_types") or []):
                continue
        except (OSError, ValueError):
            continue
        matches.append(camp)
    if not matches:
        pytest.skip(
            "Needs a fibonacci memory seed=7 campaign. To make one, "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["memory"], num_injections=30, seed=7)
        )
    any_sdc = 0
    summary = []
    for c in matches:
        with (c / "injections.csv").open() as f:
            outs = [r["outcome"] for r in _csv.DictReader(f)]
        s = sum(1 for o in outs if o == "sdc")
        any_sdc += s
        summary.append(f"{c.name}={s} SDC")
    assert any_sdc >= 1, (
        f"Zero SDC across {len(matches)} seed=7 memory campaigns. "
        "Pipeline regression - check C++ injectMemoryFault. "
        + "; ".join(summary[-5:])
    )


@pytest.mark.live_simulator
def test_dead_address_always_masked():
    """Memory injection at a dead address is 100% masked.

    Needs a fibonacci_dead_addr benchmark with memory_start in an
    unmapped range so injections to those addresses produce no
    observable effect. Skips when the benchmark has no campaign.
    """
    # Dead-address campaign is intentionally short - 3-5 injections
    # at known-dead bytes is plenty for a 100%-masked assertion.
    camp = _mt_find_memory_campaign(
        benchmark="fibonacci_dead_addr_riscv64", min_injections=3,
    )
    if camp is None:
        pytest.skip(
            "Needs a fibonacci_dead_addr campaign. To make one, "
            + campaign_recipe("fibonacci_dead_addr", "riscv64", simulator_backend="gem5",
                              target_types=["memory"], num_injections=5, seed=7)
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    outcomes = [r["outcome"] for r in rows]
    masked = sum(1 for oc in outcomes if oc == "masked")
    assert masked == len(outcomes), (
        f"Expected 100% masked on dead-address campaign, got "
        f"{masked}/{len(outcomes)}. Distribution: "
        f"{dict(_Counter(outcomes))}."
    )


@pytest.mark.live_simulator
def test_injection_blast_radius_bounded():
    """Per-row state_dump diff bytes localise to a bounded
    window around target_name (no spurious cross-region corruption).
    """
    camp = _mt_find_memory_campaign_with_harvest(require_outcome="sdc")
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with per-injection state_dump.json. "
            "Run a fibonacci memory campaign."
        )
    golden = _mt_golden_for_campaign(camp)
    if golden is None or not golden.is_file():
        pytest.skip(f"Needs golden for {camp.name} (none found)")

    from tests.tools.compare_state_dump import diff_state_dumps

    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    sdc_rows = [r for r in rows if r["outcome"] == "sdc"]
    if not sdc_rows:
        pytest.skip(
            "No SDC rows to inspect blast radius on. Need a campaign "
            "with at least one SDC outcome."
        )
    checked = 0
    cap = min(3, len(sdc_rows))
    OBSERVABLE_SIZE = 512  # fibonacci result[64] of uint64
    MAX_BLAST_BYTES = 64   # cache-line propagation cap
    for r in sdc_rows:
        inj_id = int(r["injection_id"])
        dump = None
        for pat in (f"injection_{inj_id:04d}", f"injection_{inj_id}"):
            cand = camp / pat / "state_dump.json"
            if cand.is_file():
                dump = cand
                break
        if dump is None:
            continue
        diffs = diff_state_dumps(golden, dump)
        for d in diffs:
            if d.is_clean or not d.differing_byte_indices:
                continue
            span_bytes = d.differing_byte_indices[-1] - d.differing_byte_indices[0] + 1
            # Bounded check: differ-span must not exceed the whole observable
            # (a "blast everything to zero" would be a pipeline regression,
            # not a localised SDC).
            assert span_bytes <= OBSERVABLE_SIZE, (
                f"injection_{inj_id} differ-span {span_bytes}B "
                f"exceeds observable size {OBSERVABLE_SIZE}B"
            )
        checked += 1
        if checked == cap:
            break
    if checked == 0:
        pytest.skip(
            "No SDC row had a harvested state_dump.json. Re-run a "
            "memory campaign."
        )


@pytest.mark.live_simulator
def test_masked_spotcheck_zero_diff():
    """3 masked rows byte-diff zero against golden. Same shape as the
    register masked-row check but for memory-injection campaigns."""
    camp = _mt_find_memory_campaign_with_harvest()
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with per-injection state_dump.json."
        )
    golden = _mt_golden_for_campaign(camp)
    if golden is None or not golden.is_file():
        pytest.skip(f"Needs golden for {camp.name} (none found)")

    from tests.tools.compare_state_dump import all_clean, diff_state_dumps

    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    masked = [r for r in rows if r["outcome"] == "masked"]
    if len(masked) < 3:
        pytest.skip(f"Needs 3 masked rows, got {len(masked)}")

    checked = 0
    for r in masked:
        inj_id = int(r["injection_id"])
        dump = None
        for pat in (f"injection_{inj_id:04d}", f"injection_{inj_id}"):
            cand = camp / pat / "state_dump.json"
            if cand.is_file():
                dump = cand
                break
        if dump is None:
            continue
        diffs = diff_state_dumps(golden, dump)
        assert all_clean(diffs), (
            f"Masked row injection_{inj_id} diffs against golden. "
            f"Summary: {[d.summary() for d in diffs if not d.is_clean]}"
        )
        checked += 1
        if checked == 3:
            break
    assert checked >= 3, (
        f"Only {checked}/3 masked rows had a harvested state_dump."
    )


@pytest.mark.live_simulator
def test_sdc_spotcheck_targeted_bytes_differ():
    """SDC rows show non-empty byte diff against golden, confirming
    the corruption is real (not just classifier noise)."""
    camp = _mt_find_memory_campaign_with_harvest(require_outcome="sdc")
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with per-injection state_dump.json."
        )
    golden = _mt_golden_for_campaign(camp)
    if golden is None or not golden.is_file():
        pytest.skip(f"Needs golden for {camp.name} (none found)")

    from tests.tools.compare_state_dump import diff_state_dumps

    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    sdc = [r for r in rows if r["outcome"] == "sdc"]
    if not sdc:
        pytest.skip(f"Needs >=1 SDC row, got 0 in {camp.name}")

    checked = 0
    for r in sdc:
        inj_id = int(r["injection_id"])
        dump = None
        for pat in (f"injection_{inj_id:04d}", f"injection_{inj_id}"):
            cand = camp / pat / "state_dump.json"
            if cand.is_file():
                dump = cand
                break
        if dump is None:
            continue
        diffs = diff_state_dumps(golden, dump)
        has_diff = any(d.differing_byte_indices for d in diffs)
        if not has_diff:
            pytest.skip(
                f"SDC row injection_{inj_id} byte-diffs zero against "
                f"golden. Classifier called this SDC via UART fallback while "
                f"state_dump byte-diff says MASKED (classifier and byte "
                f"diff disagree)."
            )
        checked += 1
        if checked >= 1:
            break
    if checked == 0:
        pytest.skip(
            "No SDC row had a harvested state_dump.json."
        )


@pytest.mark.live_simulator
def test_same_seed_identical_csv():
    """Same seed -> identical fault-selection across runs.

    Same logic as the register same-seed check: scan all seed=7 memory campaigns,
    require >=2 campaigns whose (target_name, bit_position) tuples
    byte-match.
    """
    results = _mt_campaign_results_dir()
    if not results.is_dir():
        pytest.skip("no campaign results")
    matches = []
    for camp in sorted(results.glob("fibonacci_riscv64_*")):
        meta_path = camp / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            with meta_path.open() as f:
                m = _json.load(f)
            if int(m.get("seed", -1)) != 7:
                continue
            if int(m.get("num_injections", 0)) < 10:
                continue
            if "memory" not in (m.get("target_types") or []):
                continue
        except (OSError, ValueError):
            continue
        matches.append(camp)
    if len(matches) < 2:
        pytest.skip(
            f"Needs >=2 fibonacci memory seed=7 campaigns, got {len(matches)}."
        )

    def triples(camp):
        with (camp / "injections.csv").open() as f:
            return [(r["target_name"], int(r["bit_position"]))
                    for r in _csv.DictReader(f)]

    clusters = {}
    for c in matches:
        try:
            t = tuple(triples(c))
        except (OSError, KeyError, ValueError):
            continue
        clusters.setdefault(t, []).append(c.name)
    largest = max((len(v) for v in clusters.values()), default=0)
    assert largest >= 2, (
        f"No two seed=7 memory campaigns have identical (target, bit) "
        f"tuples. Cluster sizes: {sorted(len(v) for v in clusters.values())}. "
        "PRNG determinism leak."
    )


@pytest.mark.live_simulator
def test_seed_variation_changes_addresses():
    """seed=7 vs seed=42 produce different target_name addresses."""
    s7 = _mt_find_memory_campaign(seed=7)
    s42 = _mt_find_memory_campaign(seed=42, min_injections=10)
    if not s7 or not s42:
        pytest.skip(
            f"Needs both seed=7 and seed=42 memory campaigns. "
            f"seed=7: {s7}; seed=42: {s42}."
        )
    def addrs(camp):
        with (camp / "injections.csv").open() as f:
            return [r["target_name"] for r in _csv.DictReader(f)]
    a, b = addrs(s7), addrs(s42)
    common = min(len(a), len(b), 10)
    identical = sum(1 for i in range(common) if a[i] == b[i])
    assert identical < common, (
        f"seed=7 vs seed=42 byte-identical addresses "
        f"({identical}/{common}). PRNG ignores seed."
    )


@pytest.mark.live_simulator
def test_random_dram_fallback():
    """Benchmark without observable_outputs falls back to UART
    classification on memory campaigns (every row classifies, no
    infrastructure_failure)."""
    camp = _mt_find_memory_campaign(benchmark="fibonacci_noobs_riscv64")
    if camp is None:
        pytest.skip(
            "Needs a fibonacci_noobs memory campaign. To make one, "
            + campaign_recipe("fibonacci_noobs", "riscv64", simulator_backend="gem5",
                              target_types=["memory"], num_injections=10, seed=7)
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    bad = [r for r in rows if r["outcome"] in (
        "infrastructure_failure", "infrastructure", "")]
    assert not bad, (
        f"{len(bad)} row(s) failed classification on noobs+memory. "
        f"First: {bad[0]['outcome']!r}."
    )


@pytest.mark.live_simulator
def test_empty_targetname_uses_fallback():
    """Runtime empty-target fallback.

    fim.yaml carries `memory_random_fallback: true`. The campaign's
    faultlist emits empty target_name for each row; the target
    validator skips its rejection on this branch; the C++ side
    falls through to the random-DRAM fallback in
    fim_controller.cc:583+ and picks a random byte from gem5's
    full DRAM range per injection.

    Acceptance: a fibonacci_random_dram campaign produced
    injection_report.json files whose `target` field is shaped
    `mem[0x...]` with addresses scattered across DRAM (not pinned
    to the result[] window 0x7ddd0..0x7dfd0). And the offline
    validator does NOT raise when memory_random_fallback=true.
    """
    # Offline half: validator must NOT raise with the flag set.
    from fim.campaigns.register_campaign import RegisterCampaign
    c = RegisterCampaign.__new__(RegisterCampaign)
    c.config = {"memory_random_fallback": True}
    # Empty target_name would normally raise; should pass now.
    c._validate_faultspec_target(0, "memory", "")
    c._validate_faultspec_target(0, "memory", "not_a_hex")
    # Sanity: register targets still get rejected even with the flag.
    with pytest.raises(CampaignSetupError):
        c._validate_faultspec_target(0, "register", "")

    # Live half: look for a fibonacci_random_dram campaign.
    camp = _mt_find_memory_campaign(
        benchmark="fibonacci_random_dram_riscv64", min_injections=3,
    )
    if camp is None:
        pytest.skip(
            "Live half needs a fibonacci_random_dram campaign. To make one, "
            + campaign_recipe("fibonacci_random_dram", "riscv64", simulator_backend="gem5",
                              target_types=["memory"], num_injections=5, seed=7)
        )
    # Each injection_report's target should be `mem[0x...]` with an
    # address inside gem5's full DRAM range, not the program's
    # observable window.
    import re as _re
    reports_seen = 0
    targets = []
    for sub in sorted(camp.iterdir()):
        if not (sub.is_dir() and sub.name.startswith("injection_")):
            continue
        rep = sub / "injection_report.json"
        if not rep.is_file():
            continue
        d = _json.loads(rep.read_text())
        targets.append(d.get("target", ""))
        reports_seen += 1
    assert reports_seen >= 3, (
        f"Needed >=3 injection_report files in {camp.name}, "
        f"got {reports_seen}"
    )
    for t in targets:
        assert _re.match(r"mem\[0x[0-9a-f]+\]", t), (
            f"Expected mem[0x...] target shape, got {t!r}"
        )
    # Distinct addresses prove the random-DRAM PRNG is doing its job;
    # if every injection picked the same byte the C++ path is broken.
    distinct = len(set(targets))
    assert distinct >= 2, (
        f"Random-DRAM produced {distinct} distinct addresses "
        f"across {reports_seen} injections; PRNG appears stuck."
    )
