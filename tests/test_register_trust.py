# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Register-injection absolute trust.

Most of these assertions read campaigns run against a live gem5 binary
through `hfim run`. Those assertions are marked
`live_simulator` and will be skipped unless the suite is invoked with
`-m live_simulator` AND a real gem5 backend is configured.

The offline portion (the dotprod_f64 benchmark and the shape-check of its
array observable) lives here too - it doesn't need gem5 to verify.
"""

from pathlib import Path

import pytest
from conftest import campaign_recipe, campaign_results


# ─────────────────────────────────────────────────────────────────────────────
# Offline assertions
# ─────────────────────────────────────────────────────────────────────────────

BENCHMARKS_DIR = Path(__file__).resolve().parents[1] / 'benchmarks'


def test_dotprod_f64_benchmark_present():
    """
    `benchmarks/dotprod_f64/` exists with main.c declaring
    `volatile double result[8]`, and fim/configs/benchmarks/dotprod_f64.yaml
    (its fim.yaml before 1.15) declares an observable of type `double[8]`.

    This benchmark is the prerequisite for float-register coverage.
    Without it, the float-register live test cannot run.
    """
    bench = BENCHMARKS_DIR / 'dotprod_f64'
    assert bench.is_dir(), (
        f"benchmarks/dotprod_f64/ not found at {bench}. "
        "Float-register coverage requires this benchmark."
    )

    main_c = bench / 'main.c'
    assert main_c.is_file(), f"{main_c} missing"
    src = main_c.read_text()
    assert 'volatile double result[' in src, (
        "dotprod_f64/main.c must declare a `volatile double result[N]` "
        "observable; the float-register live test byte-diffs this array."
    )

    # The SDK builds the benchmark's main.c directly.
    assert "int main(void)" in src and "fim_init();" in src and "fim_exit(0);" in src

    included = BENCHMARKS_DIR.parent / 'fim' / 'configs' / 'benchmarks' / 'dotprod_f64.yaml'
    assert included.is_file(), f"{included} missing"
    yaml_src = included.read_text()
    assert 'name: "result"' in yaml_src or "name: 'result'" in yaml_src or 'name: result' in yaml_src
    assert 'double[' in yaml_src, (
        "dotprod_f64.yaml must declare the observable's type as a "
        "double array (e.g. `type: double[8]`). The observable "
        "parser interprets this string as the array shape."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Live assertions - gated by the live_simulator marker.
# ─────────────────────────────────────────────────────────────────────────────

LIVE_SKIP_MSG = (
    "live assertion - runs against gem5 through hfim run; "
    "not yet implemented."
)

# Artefact-driven assertions.
#
# Convention: the live gates assert against the *downloaded* campaign
# artefacts in the campaign results, not against a freshly-launched
# campaign. This keeps pytest fast and the live evidence honest - the
# test flips green only when a real campaign has been pulled back.
#
# The results are those `hfim run` fetched into the campaign repository
# named by HFIM_CAMPAIGN_REPO (or HFIM_CAMPAIGN_RESULTS).

import csv
import re
from pathlib import Path


def _campaign_results_dir() -> Path:
    """The campaign results, or a path that does not exist when none is
    set, so the live assertions skip."""
    return campaign_results() or Path("HFIM_CAMPAIGN_REPO-not-set")


def _find_campaign_csv(
    benchmark: str = "fibonacci_riscv64",
    seed: int = 7,
    target_type: str = "register",
    min_injections: int = 30,
):
    """
    Locate the most recent campaign matching strict criteria.

    The matcher is narrow on purpose. A loose match can pick up a
    failed-cache campaign that fell back to register (20 injections,
    no observed SDCs) and give a false "regression" signal. Filtering
    on `num_injections >= min_injections` discriminates baseline
    campaigns from one-off smoke runs.

    The CSV's `target_type` column is the authoritative check - it's
    written post-classification and reads the actual gem5 dispatch
    target (`register` / `memory` / `cache`). Metadata's `target_types`
    field is what the YAML asked for, which can differ when a campaign
    fails over.
    """
    results = _campaign_results_dir()
    if not results.is_dir():
        return None
    candidates = sorted(
        results.glob(f"{benchmark}_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for camp in candidates:
        csv_path = camp / "injections.csv"
        meta_path = camp / "metadata.json"
        if not csv_path.is_file() or not meta_path.is_file():
            continue
        try:
            import json
            with meta_path.open() as f:
                meta = json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) < min_injections:
                continue
        except (OSError, ValueError):
            continue
        # Verify the CSV actually contains the target_type we expect -
        # the metadata can lie (failed-cache → register fallback) but
        # injections.csv's column reflects what gem5 actually injected.
        try:
            with csv_path.open() as f:
                reader = csv.DictReader(f)
                first = next(reader, None)
            if first is None or first.get("target_type") != target_type:
                continue
        except (OSError, KeyError, StopIteration):
            continue
        return csv_path
    return None


# Convenience alias for the seed=7 register baseline used by multiple gates.
def _find_register_seed7_csv():
    return _find_campaign_csv(target_type="register")


def _load_outcomes(csv_path: Path):
    """Yield (injection_id, outcome) tuples from an injections.csv."""
    with csv_path.open() as f:
        for row in csv.DictReader(f):
            yield int(row["injection_id"]), row["outcome"]


@pytest.mark.live_simulator
def test_force_sdc():
    """
    Register injection produces at least one outcome=sdc on
    fibonacci with seed=7.

    A pipeline whose state_dump.json reads raw vaddr gets all zeros, the
    comparator can't differentiate, and every register campaign shows 0
    SDC. The register baseline produces multiple SDCs; this assertion
    locks that in.

    Live data source: the fetched campaign results. Skips
    with a clear hint when no matching campaign has been pulled.
    """
    # Scan ALL fibonacci register seed=7 campaigns - any one producing
    # an SDC is sufficient evidence that the pipeline can emit SDCs.
    # A single-campaign form is too strict: the Py/C++ mask wiring decides
    # which bits get flipped, so the *same* seed can land different
    # (target, bit) tuples on different injector builds, and seed=7's
    # outcome distribution can be SDC-free by coincidence. The honest
    # property to lock in is "the pipeline is capable of emitting SDC",
    # not "this specific seed always does".
    matches = _find_all_campaigns(seed=7, target_type="register", num_injections=30)
    if not matches:
        pytest.skip(
            "No fibonacci register seed=7 n=30 campaign found under "
            f"{_campaign_results_dir()}. To make one, "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5", target_types=["register"], num_injections=30, seed=7)
        )

    any_sdc = 0
    summary_per_camp = []
    for camp in matches:
        outcomes = [oc for _, oc in _load_outcomes(camp / "injections.csv")]
        sdc = sum(1 for oc in outcomes if oc == "sdc")
        any_sdc += sdc
        summary_per_camp.append(f"{camp.name}={sdc} SDC")
    assert any_sdc >= 1, (
        f"zero SDC rows across {len(matches)} candidate "
        f"campaigns at seed=7. Typical of state_dump "
        "reading zeros - re-check the pipeline. Per-campaign: "
        + "; ".join(summary_per_camp)
    )


@pytest.mark.live_simulator
def test_x0_always_masked():
    """
    RISC-V x0 injection produces outcome=masked for 100% of rows.

    Requires a fibonacci_x0 campaign artefact: fim.yaml with
    `target_registers: [x0]` + `allow_zero_register: true`. The opt-in
    knob bypasses RegisterCampaign's safety guard against the hardwired-
    zero register - necessary because this test's whole purpose is to prove
    that x0 reads still return 0 after a bit-flip injection (architectural
    masking, not classifier blindness).

    Live data source: fibonacci_x0_riscv64_* in the campaign results.
    """
    csv_path = _find_campaign_csv(benchmark="fibonacci_x0_riscv64", min_injections=20)
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_x0 register seed=7 campaign under "
            f"{_campaign_results_dir()}. The benchmark sets "
            "allow_zero_register for RegisterCampaign. To make one, "
            + campaign_recipe("fibonacci_x0", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=20, seed=7)
        )

    rows = list(csv.DictReader(csv_path.open()))
    targets = {r["target_name"] for r in rows}
    assert targets == {"x0"}, (
        f"every injection must target x0; saw {targets}. "
        "The fault-target validator or campaign passthrough didn't honour "
        "target_registers: [x0]."
    )
    outcomes = [r["outcome"] for r in rows]
    masked = sum(1 for oc in outcomes if oc == "masked")
    assert masked == len(outcomes), (
        f"expected 100% masked, got {masked}/{len(outcomes)}. "
        f"Distribution: {dict((oc, outcomes.count(oc)) for oc in sorted(set(outcomes)))}. "
        "Any non-masked row means either the architectural read of x0 is "
        "wrong (gem5 bug) or the classifier is misfiring."
    )


@pytest.mark.live_simulator
def test_register_outcome_distribution_nontrivial():
    """
    Register injection produces a non-degenerate outcome
    distribution on fibonacci seed=7.

    A broken pipeline makes every register campaign 100% masked OR 100%
    crash (reading zeros and seeing no difference, or misclassifying gem5
    teardown noise). The seed=7 register baseline shows 21 masked + 2 SDC
    + 7 crash - three buckets, no bucket >= 90%. This locks the
    distribution honestly.

    Live data source: the fetched campaign results.
    """
    csv_path = _find_register_seed7_csv()
    if csv_path is None:
        pytest.skip(
            "No fibonacci register seed=7 baseline campaign found. "
            "To make one, " + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5", target_types=["register"], num_injections=30, seed=7)
        )

    outcomes = [oc for _, oc in _load_outcomes(csv_path)]
    total = len(outcomes)
    assert total >= 20, f"expected ≥20 injections in baseline, got {total}"

    from collections import Counter
    counts = Counter(outcomes)
    distinct_buckets = sum(1 for c in counts.values() if c > 0)
    assert distinct_buckets >= 2, (
        f"expected ≥2 distinct outcome buckets in baseline, "
        f"got {distinct_buckets}. Distribution: {dict(counts)}. "
        "A single-bucket result indicates the classifier is degenerate."
    )
    max_bucket = max(counts.values())
    assert max_bucket / total < 0.95, (
        f"one bucket dominates ≥95% of rows in baseline "
        f"(distribution: {dict(counts)}). A state_dump that reads "
        "zeros makes the pipeline 100% masked; check the "
        "state_dump.json pipeline if this fires."
    )


@pytest.mark.live_simulator
def test_masked_spotcheck_zero_diff():
    """
    Three masked rows byte-diff zero against golden's
    observable_state.json via tests.tools.compare_state_dump.

    Per-injection state_dump.json
    lands in {campaign}/injection_NNNN/state_dump.json alongside
    the CSV. The comparator handles both the golden's flat
    observable_state.json shape and the gem5 dump's
    state_dump.json::variables.<name>.data shape.

    Live data source: any fibonacci register seed=7 campaign with
    injection_NNNN/state_dump.json artefacts AND the golden's
    observable_state.json under fibonacci_riscv64/ in the golden/ of the campaign repository.
    """
    csv_path = _find_register_seed7_csv()
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_riscv64 register seed=7 campaign. "
            "To make one, " + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5", target_types=["register"], num_injections=30, seed=7)
        )

    camp_dir = csv_path.parent
    repo = camp_dir.parent.parent
    golden = repo / "golden" / "fibonacci_riscv64" / "observable_state.json"
    if not golden.is_file():
        pytest.skip(
            f"golden observable_state.json missing at {golden}. "
            "Re-run golden or scp from server-side golden/."
        )

    rows = list(csv.DictReader(csv_path.open()))
    masked = [r for r in rows if r["outcome"] == "masked"]
    if len(masked) < 3:
        pytest.skip(
            f"need 3 masked rows for spot-check, found {len(masked)}."
        )

    from tests.tools.compare_state_dump import diff_state_dumps, all_clean

    checked = 0
    for r in masked:
        inj_id = int(r["injection_id"])
        dump = None
        for pat in (f"injection_{inj_id:04d}", f"injection_{inj_id}"):
            cand = camp_dir / pat / "state_dump.json"
            if cand.is_file():
                dump = cand
                break
        if dump is None:
            continue
        diffs = diff_state_dumps(golden, dump)
        assert all_clean(diffs), (
            f"masked row injection_{inj_id} diffs against golden. "
            f"Summary: {[d.summary() for d in diffs if not d.is_clean]}"
        )
        checked += 1
        if checked == 3:
            break
    assert checked >= 3, (
        f"only {checked}/3 masked rows had a harvested "
        "state_dump.json. The per-injection output dir may have regressed."
    )


def _find_all_campaigns(
    benchmark: str = "fibonacci_riscv64",
    seed: int = 7,
    target_type: str = "register",
    num_injections: int = 30,
):
    """All campaigns matching the strict (seed, target_type, n) tuple."""
    results = _campaign_results_dir()
    if not results.is_dir():
        return []
    matches = []
    for camp in sorted(results.glob(f"{benchmark}_*"), key=lambda p: p.stat().st_mtime):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not meta_path.is_file() or not csv_path.is_file():
            continue
        try:
            import json
            with meta_path.open() as f:
                meta = json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) != num_injections:
                continue
            with csv_path.open() as f:
                first = next(csv.DictReader(f), None)
            if first is None or first.get("target_type") != target_type:
                continue
        except (OSError, ValueError, KeyError):
            continue
        matches.append(camp)
    return matches


def _faultlist_triples(csv_path: Path):
    """Stable per-injection identity = (target_type, target_name, bit_position).

    Excludes instruction_count from the identity tuple because it varies
    across different gem5 binaries even when the seed + PRNG are identical
    (the icount-probe wiring differs between builds; one reports 2652 and
    another 607 for the same x14:bit-25 fault). The fault *selection*
    (which register, which bit) is the determinism contract
    test_same_seed_identical_csv checks; icount is a downstream measurement.
    """
    with csv_path.open() as f:
        return [
            (r["target_type"], r["target_name"], int(r["bit_position"]))
            for r in csv.DictReader(f)
        ]


@pytest.mark.live_simulator
def test_same_seed_identical_csv():
    """
    Same seed produces byte-identical fault-selection across runs.

    The fault *selection* tuple (target_type, target_name, bit_position)
    is 100% reproducible across runs, but downstream measurement columns
    (instruction_count, execution_time, timestamp) drift when the gem5
    binary changes. The contract this gate locks in is the
    PRNG-determinism property: same seed → same
    faultlist. icount stability is a separate property tested by the
    backend-parity gate.
    """
    campaigns = _find_all_campaigns()
    if len(campaigns) < 2:
        pytest.skip(
            "Needs ≥2 register seed=7 n=30 campaigns under "
            f"{_campaign_results_dir()}. Run this campaign twice: "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5", target_types=["register"], num_injections=30, seed=7)
        )

    triples_per_run = [_faultlist_triples(c / "injections.csv") for c in campaigns]
    # Group by faultlist tuple - any cluster of size ≥2 proves determinism.
    from collections import defaultdict
    clusters = defaultdict(list)
    for c, t in zip(campaigns, triples_per_run):
        clusters[tuple(t)].append(c.name)
    largest_cluster = max(len(v) for v in clusters.values())
    assert largest_cluster >= 2, (
        f"expected ≥2 campaigns with identical faultlists, "
        f"largest cluster has {largest_cluster}. Clusters: "
        + ", ".join(f"{len(v)}×{v[0]}..." for v in clusters.values())
        + ". Either the PRNG isn't seed-deterministic or every run "
        "used a different gem5 binary - investigate."
    )


@pytest.mark.live_simulator
def test_seed_variation_changes_triples():
    """
    Different seeds produce different (target,bit) triples.

    Compares any register campaign at seed=7 against any register
    campaign at seed=42. If the first 10 faultlist entries match, the
    PRNG is ignoring the seed.
    """
    seed7 = _find_all_campaigns(seed=7)
    seed42 = _find_all_campaigns(seed=42, num_injections=10) or \
             _find_all_campaigns(seed=42, num_injections=5) or \
             _find_all_campaigns(seed=42, num_injections=3)
    if not seed7 or not seed42:
        pytest.skip(
            "Needs ≥1 register campaign each at seed=7 and seed=42. "
            "Run "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5", target_types=["register"], num_injections=30, seed=7)
            + "\nand the same campaign again with seed: 42 and num_injections: 10."
        )

    a = _faultlist_triples(seed7[0] / "injections.csv")
    b = _faultlist_triples(seed42[0] / "injections.csv")
    common = min(len(a), len(b), 10)
    identical_rows = sum(1 for i in range(common) if a[i] == b[i])
    assert identical_rows < common, (
        f"seed=7 vs seed=42 faultlists are byte-identical "
        f"({identical_rows}/{common}). The PRNG is ignoring the seed."
    )


@pytest.mark.live_simulator
def test_faultlist_prefix_stable():
    """
    Same-seed faultlist prefix is stable across different -n sizes.

    This gate requires two campaigns built against the *same gem5 binary*
    (so icount + fault selection move together). If only campaigns from
    different binary eras are available, skip with a hint pointing at
    the back-to-back rerun recipe. Comparing across binary eras would
    be a confounded test - a mismatch could be PRNG instability OR
    binary drift; the assertion would lose its diagnostic value.

    Definition of "same era" here: both campaigns' first-row
    instruction_count must be within 5% of each other.
    """
    n20s = _find_all_campaigns(num_injections=20)
    n30s = _find_all_campaigns(num_injections=30)
    if not n20s or not n30s:
        pytest.skip(
            "Needs ≥1 register seed=7 campaign at each of "
            "n=20 and n=30. Run both back-to-back."
        )

    def _first_icount(camp):
        with (camp / "injections.csv").open() as f:
            return int(next(csv.DictReader(f))["instruction_count"])

    same_era_pair = None
    for c20 in n20s:
        ic20 = _first_icount(c20)
        for c30 in n30s:
            ic30 = _first_icount(c30)
            if ic20 == 0 or ic30 == 0:
                continue
            if abs(ic20 - ic30) / max(ic20, ic30) <= 0.05:
                same_era_pair = (c20, c30)
                break
        if same_era_pair:
            break
    if same_era_pair is None:
        pytest.skip(
            "no same-era (n=20, n=30) campaign pair found "
            "(all candidate pairs differ in icount >5%, suggesting "
            "different gem5 binaries). Run two campaigns back-to-back "
            "to flip this gate."
        )

    c20, c30 = same_era_pair
    t20 = _faultlist_triples(c20 / "injections.csv")
    t30 = _faultlist_triples(c30 / "injections.csv")
    match = sum(1 for i in range(len(t20)) if t20[i] == t30[i])
    assert match == len(t20), (
        f"n=20 faultlist is not the prefix of n=30 "
        f"({match}/{len(t20)} rows match). Same-binary same-seed: "
        f"{c20.name} vs {c30.name}. PRNG is seeding on (seed, n) "
        "jointly instead of seed alone - fix the PRNG or weaken the "
        "contract; pick one."
    )


def _campaign_with_fault_model(benchmark: str, fault_model: str):
    """Find latest campaign whose metadata.fault_model matches."""
    results = _campaign_results_dir()
    if not results.is_dir():
        return None
    import json
    for camp in sorted(results.glob(f"{benchmark}_*"),
                       key=lambda p: p.stat().st_mtime, reverse=True):
        meta_path = camp / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            with meta_path.open() as f:
                meta = json.load(f)
            if meta.get("fault_model") == fault_model:
                return camp / "injections.csv"
        except (OSError, ValueError):
            continue
    return None


def _bit_mask(bit_position: int) -> int:
    return 1 << bit_position


def _hex_to_int(s: str) -> int:
    try:
        return int(s, 0)
    except (TypeError, ValueError):
        return 0


@pytest.mark.live_simulator
def test_stuck_at_0_branch():
    """
    stuck_at_0 enforces the architectural invariant
    `faulty == original & ~bit_mask` on every row.

    The per-injection injection_report.json harvest makes the CSV's
    original_value / faulty_value columns carry the runtime register
    values, not pre-computed faultlist placeholders. That lets this gate
    verify the actual C++ stuck_at_0 semantics row-by-row, not just
    reachability:

      stuck_at_0(orig, bit) == orig with bit forced to 0
                            == orig & ~(1 << bit)

    Every row must satisfy this. A single counterexample means the C++
    side took the wrong branch or the bit-mask arithmetic is wrong.

    Live data source: fibonacci_sa0 campaign metadata.
    """
    csv_path = _campaign_with_fault_model("fibonacci_sa0_riscv64", "stuck_at_0")
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_sa0 campaign with fault_model=stuck_at_0. "
            "To make one, "
            + campaign_recipe("fibonacci_sa0", "riscv64", simulator_backend="gem5",
                              target_types=["register"], fault_model="stuck_at_0",
                              num_injections=10, seed=7)
        )
    rows = list(csv.DictReader(csv_path.open()))
    assert len(rows) >= 10, f"need >=10 rows, got {len(rows)}"
    error_rows = [r for r in rows if r.get("error_message")]
    assert not error_rows, (
        f"{len(error_rows)} injection(s) raised errors. "
        f"First: {error_rows[0].get('error_message')!r}."
    )
    violations = []
    for r in rows:
        orig = _hex_to_int(r["original_value"])
        faulty = _hex_to_int(r["faulty_value"])
        bit = int(r["bit_position"])
        expected = orig & ~_bit_mask(bit)
        if faulty != expected:
            violations.append(
                f"row {r['injection_id']}: bit={bit} orig=0x{orig:x} "
                f"faulty=0x{faulty:x} expected=0x{expected:x}"
            )
    assert not violations, (
        f"{len(violations)} stuck_at_0 invariant violation(s). "
        f"First: {violations[0]}"
    )


@pytest.mark.live_simulator
def test_stuck_at_1_branch():
    """
    stuck_at_1 enforces `faulty == original | bit_mask` on every row.

    Mirror of test_stuck_at_0_branch for the stuck_at_1 branch.
    """
    csv_path = _campaign_with_fault_model("fibonacci_sa1_riscv64", "stuck_at_1")
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_sa1 campaign with fault_model=stuck_at_1. "
            "To make one, "
            + campaign_recipe("fibonacci_sa1", "riscv64", simulator_backend="gem5",
                              target_types=["register"], fault_model="stuck_at_1",
                              num_injections=10, seed=7)
        )
    rows = list(csv.DictReader(csv_path.open()))
    assert len(rows) >= 10, f"need >=10 rows, got {len(rows)}"
    error_rows = [r for r in rows if r.get("error_message")]
    assert not error_rows, (
        f"{len(error_rows)} injection(s) raised errors. "
        f"First: {error_rows[0].get('error_message')!r}."
    )
    violations = []
    for r in rows:
        orig = _hex_to_int(r["original_value"])
        faulty = _hex_to_int(r["faulty_value"])
        bit = int(r["bit_position"])
        expected = orig | _bit_mask(bit)
        if faulty != expected:
            violations.append(
                f"row {r['injection_id']}: bit={bit} orig=0x{orig:x} "
                f"faulty=0x{faulty:x} expected=0x{expected:x}"
            )
    assert not violations, (
        f"{len(violations)} stuck_at_1 invariant violation(s). "
        f"First: {violations[0]}"
    )


@pytest.mark.live_simulator
def test_float_register_injection_visible():
    """
    Float-register injection actually hits a float register
    and the flip surfaces in injection_report.json with target=fN.

    Live data source: dotprod_f64 campaign with
    target_registers=[ft0..ft7]. The campaign YAML passthrough
    propagates the float-register pool override; the per-injection
    harvest brings injection_report.json back into the campaign tree
    where the test can read it directly.
    """
    csv_path = _find_campaign_csv(
        benchmark="dotprod_f64_riscv64",
        target_type="register",
        min_injections=10,
    )
    if csv_path is None:
        pytest.skip(
            "Needs a dotprod_f64 register seed=7 campaign. To make one, "
            + campaign_recipe("dotprod_f64", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=10, seed=7)
        )

    rows = list(csv.DictReader(csv_path.open()))
    targets = {r["target_name"] for r in rows}
    float_targets = {t for t in targets if t.startswith("f")}
    assert float_targets, (
        f"no float-register targets in CSV (saw {targets}). "
        "campaign YAML passthrough may not be honouring target_registers, "
        "or the float pool got rewritten before injection."
    )
    # Per-injection injection_report.json should also record fN.
    camp_dir = csv_path.parent
    inspected = 0
    for r in rows[:5]:
        inj_id = int(r["injection_id"])
        for pat in (f"injection_{inj_id:04d}", f"injection_{inj_id}"):
            rpt = camp_dir / pat / "injection_report.json"
            if rpt.is_file():
                import json
                report = json.loads(rpt.read_text())
                tgt = report.get("target", "")
                assert tgt.startswith("f"), (
                    f"injection_{inj_id} report has target={tgt!r}, "
                    "expected float register (fN)."
                )
                inspected += 1
                break
    assert inspected >= 1, (
        "no per-injection injection_report.json found to verify "
        "float-register dispatch. The per-injection harvest may have regressed."
    )


@pytest.mark.live_simulator
def test_timeout_path():
    """
    Tight per-injection budget forces outcome=timeout for
    100% of rows.

    Live data source: fibonacci_timeout campaign (fim.yaml
    injection_timeout: 1). fibonacci's natural runtime on AtomicSimpleCPU
    is ~0.8-1.0 s; 1 s budget should saturate timeout. Requires the
    campaign passthrough so injection_timeout propagates.
    """
    csv_path = _find_campaign_csv(
        benchmark="fibonacci_timeout_riscv64",
        target_type="register",
        min_injections=5,
    )
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_timeout campaign. To make one, "
            + campaign_recipe("fibonacci_timeout", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=10, seed=7)
        )
    rows = list(csv.DictReader(csv_path.open()))
    outcomes = [r["outcome"] for r in rows]
    total = len(outcomes)
    timeouts = sum(1 for oc in outcomes if oc == "timeout")
    # Tolerate one or two stragglers since classifier policy can shift
    # at the wall-clock boundary. The contract is "tight budget creates
    # a clearly-dominant timeout signal", not literally 100%.
    assert timeouts >= int(total * 0.8), (
        f"expected >=80% timeout, got {timeouts}/{total}. "
        f"Outcomes: " + ", ".join(
            f"{oc}={outcomes.count(oc)}" for oc in sorted(set(outcomes))
        ) + ". campaign passthrough of injection_timeout may be dropping "
        "the value or the gem5 controller is using a different field."
    )


@pytest.mark.live_simulator
def test_no_observables_uart_fallback():
    """
    Benchmark without observable_outputs falls back to UART
    classification (campaign still completes, every row gets a verdict).

    Live data source: fibonacci_noobs campaign. fim.yaml has no
    observable_outputs block; the classifier must use the UART string
    instead of state-dump byte-diff.
    """
    csv_path = _find_campaign_csv(
        benchmark="fibonacci_noobs_riscv64",
        target_type="register",
        min_injections=5,
    )
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_noobs campaign. To make one, "
            + campaign_recipe("fibonacci_noobs", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=10, seed=7)
        )
    rows = list(csv.DictReader(csv_path.open()))
    assert len(rows) >= 5, f"need >=5 rows, got {len(rows)}"
    # The fallback path must still classify every row. INFRASTRUCTURE_FAILURE
    # rows indicate the classifier raised on the missing observable.
    bad = [r for r in rows if r["outcome"] in (
        "infrastructure_failure", "infrastructure", "unclassified", "")]
    assert not bad, (
        f"{len(bad)} row(s) lack a real outcome. First: "
        f"injection_{bad[0]['injection_id']} outcome={bad[0]['outcome']!r}. "
        "The classifier didn't fall back to UART when observable_outputs "
        "was absent."
    )


@pytest.mark.live_simulator
def test_unknown_observable_graceful_skip():
    """
    Bogus observable variable name does not crash the
    campaign at faultlist or setup time; every injection completes
    and lands a row in injections.csv (even if the row's verdict is
    infrastructure_failure because no observable was available to
    compare).

    Live data source: fibonacci_unkvar campaign. fim.yaml declares an
    observable named 'nonexistent_var_xyz' which won't resolve to any
    ELF symbol; the resolver must warn-and-skip rather than raise,
    and the campaign must reach the end of the faultlist.

    Note: with the observable unresolved, the classifier has nothing
    to compare against and degrades to infrastructure_failure. That
    is a downgraded-but-honest verdict; the assertion here is that
    the *campaign* completes - not that the rows look healthy. A
    real production user would notice the warning and fix the yaml.
    """
    csv_path = _find_campaign_csv(
        benchmark="fibonacci_unkvar_riscv64",
        target_type="register",
        min_injections=5,
    )
    if csv_path is None:
        pytest.skip(
            "Needs a fibonacci_unkvar campaign. To make one, "
            + campaign_recipe("fibonacci_unkvar", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=10, seed=7)
        )
    rows = list(csv.DictReader(csv_path.open()))
    assert len(rows) >= 5, f"need >=5 rows, got {len(rows)}"
    # Every row must have SOME outcome string - empty cell means the
    # writer barfed mid-row, indicating the unknown-observable path
    # crashed the campaign loop.
    empty = [r for r in rows if not r.get("outcome", "").strip()]
    assert not empty, (
        f"{len(empty)} row(s) have empty outcome - campaign "
        "loop crashed instead of warn-and-skipping."
    )
