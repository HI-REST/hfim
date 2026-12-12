# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The sampling design behind an estimate: what each zone is weighted by,
what its draws are uniform over, and how the instant is drawn.

A zone's weight is its size in bits. Its finite-population correction is
another number: the count of distinct faults its draws are uniform over
(bits x instants), and it applies only when the campaign draws without
replacement. `--group` only adds subtotals; the total stays on the zones.
Each test goes through the entry point a campaign or a user calls:
campaign_population, sampling_report, the runner's stop controller and
`hfim sampling combine`.
"""

import json
import logging
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fim.analysis import sampling as S
from fim.analysis.sampling_report import CombineRefused, campaign_population, combine, sampling_report
from fim.campaigns.faultlist_builder import FaultSpec

IDENT = {"binary": "aa", "golden": "gg", "fault_model": "single_bit_flip",
         "backend": "qemu", "multi_bit_count": 1, "injection_window": "icount"}


def _run(tmp_path, name, zone, z, counts, with_replacement=True):
    d = tmp_path / name
    d.mkdir()
    (d / "metadata.json").write_text(json.dumps({"fault_model": "single_bit_flip"}))
    (d / "sampling.json").write_text(json.dumps({
        "counts": counts, "valid": sum(counts.values()), "identity": IDENT,
        "population": {"zones": {zone: z}, "with_replacement": with_replacement}}))
    return str(d)


def _cochran(strata):
    """sum W^2 (1 - n/N) p q / (n - 1) over (weight size, N or None, x, n)."""
    total = sum(s[0] for s in strata)
    v = 0.0
    for size, big_n, x, n in strata:
        w, p = size / total, x / n
        f = n / big_n if big_n else 0.0
        v += w * w * (1 - f) * p * (1 - p) / (n - 1)
    return v


# ---------------------------------------------------------------------------
# The finite-population correction uses the design population, not the bits
# ---------------------------------------------------------------------------

REG = {"sites": 32, "bits_per_site": 64, "faults_per_site": 64, "space": 2048,
       "population": 2048 * 100000, "design_population": 2048 * 100000}


def test_combine_corrects_by_the_faults_drawn_from_not_the_bits(tmp_path):
    # 2500 distinct faults from each zone's 204,800,000: the correction is
    # tiny. Dividing by the 2048 bits would call each zone a census.
    a = _run(tmp_path, "a", "registers", REG, {"sdc": 1250, "masked": 1250}, False)
    b = _run(tmp_path, "b", ".data", REG, {"sdc": 1250, "masked": 1250}, False)
    out = combine([a, b])
    expect = _cochran([(2048, 2048 * 100000, 1250, 2500)] * 2)
    assert out["weighted"]["variance"] == pytest.approx(expect, rel=1e-12)
    assert expect == pytest.approx(0.0000500194, rel=1e-5)


def test_combine_corrects_each_zone_by_its_own_design(tmp_path):
    # One zone drawn with replacement, one without: only the second is corrected.
    small = {**REG, "space": 64, "population": 64 * 2, "design_population": 64 * 2}
    a = _run(tmp_path, "a", "registers", small, {"sdc": 50, "masked": 50}, False)
    b = _run(tmp_path, "b", ".data", small, {"sdc": 50, "masked": 50}, True)
    out = combine([a, b])
    expect = _cochran([(64, 128, 50, 100), (64, None, 50, 100)])
    assert out["weighted"]["variance"] == pytest.approx(expect, rel=1e-12)


def test_combine_records_a_correction_it_cannot_make(tmp_path):
    # Without replacement, but the record does not say what the draws were
    # uniform over (a breakpoint window before it was sized, a conditioned
    # cache population, a record older than the field): no correction, and
    # the output says so.
    unsized = {"sites": 32, "bits_per_site": 64, "faults_per_site": 64, "space": 2048,
               "population": None}
    a = _run(tmp_path, "a", "registers", unsized, {"sdc": 10, "masked": 90}, False)
    b = _run(tmp_path, "b", ".data", REG, {"sdc": 10, "masked": 90}, False)
    out = combine([a, b])
    expect = _cochran([(2048, None, 10, 100), (2048, 2048 * 100000, 10, 100)])
    assert out["weighted"]["variance"] == pytest.approx(expect, rel=1e-12)
    assert any("registers" in n and "finite population correction" in n
               for n in out["notes"])


def test_the_report_corrects_by_the_design_population():
    geom = {"l1d": {"n_sets": 64, "n_ways": 4, "line_size": 64},
            "l1i": {"n_sets": 128, "n_ways": 2, "line_size": 64}}
    camp = SimpleNamespace(fim_init_icount=0, total_instructions=10000, _cache_geometry=geom.get)
    config = {"benchmark": "b", "seed": 1, "num_injections": 1000, "timeout": 30,
              "fault_model": "single_bit_flip", "injection_mode": "timer",
              "min_instructions": 1, "max_instructions": 10001,
              "target_types": ["cache_l1d", "cache_l1i"], "fault_target": "cache_l1d",
              "cache_level_sweep": ["l1d", "l1i"], "cache_lines": "all",
              "simulator_backend": "gem5", "sampling_with_replacement": False}
    pop = campaign_population(camp, config)
    zd, zi = pop["zones"]["cache_l1d"], pop["zones"]["cache_l1i"]
    assert zd["design_population"] == zd["space"] * 10001
    record = {"rule": {"margin": 0.05, "confidence": 0.95, "outcome": "sdc",
                       "interval": "wilson", "strata": "by_size", "min_injections": 10,
                       "batch": 10}, "cap": 4000, "stop_index": 4000, "stop_reason": "cap_reached"}
    outcomes = ["sdc"] * 1000 + ["masked"] * 1000 + ["sdc"] * 200 + ["masked"] * 1800
    rep = sampling_report(record, outcomes, pop, ["l1d"] * 2000 + ["l1i"] * 2000)
    expect = _cochran([(zd["space"], zd["design_population"], 1000, 2000),
                       (zi["space"], zi["design_population"], 200, 2000)])
    assert rep["stratified"]["sdc"]["variance"] == pytest.approx(expect, rel=1e-12)


def test_a_conditioned_cache_population_has_no_design_population():
    camp = SimpleNamespace(fim_init_icount=0, total_instructions=10000,
                           _cache_geometry=lambda level: {"n_sets": 64, "n_ways": 4,
                                                          "line_size": 64})
    pop = campaign_population(camp, {
        "benchmark": "b", "seed": 1, "num_injections": 10, "timeout": 30,
        "fault_model": "single_bit_flip", "injection_mode": "timer",
        "min_instructions": 1, "max_instructions": 10001,
        "target_types": ["cache_l1d"], "fault_target": "cache_l1d",
        "simulator_backend": "gem5", "cache_lines": "valid"})
    assert pop["zones"]["cache_l1d"]["design_population"] is None


def test_a_timer_window_is_not_claimed_as_the_design():
    # The timer window can come from the backend's probes, not this count.
    pop = campaign_population(SimpleNamespace(fim_init_icount=5, total_instructions=10000), {
        "benchmark": "b", "seed": 1, "num_injections": 10, "timeout": 30,
        "fault_model": "single_bit_flip", "injection_mode": "timer",
        "target_types": ["register"], "fault_target": "register",
        "target_registers": ["x10"], "bit_width": 64, "sampling_with_replacement": False})
    z = pop["zones"]["registers"]
    assert z["population"] is not None and z["design_population"] is None


def test_a_timer_window_with_both_bounds_stated_is_the_design():
    # min_instructions and max_instructions both set: the selector draws
    # exactly that window, whatever the backend's probes say.
    pop = campaign_population(SimpleNamespace(fim_init_icount=5, total_instructions=10000), {
        "benchmark": "b", "seed": 1, "num_injections": 10, "timeout": 30,
        "fault_model": "single_bit_flip", "injection_mode": "timer",
        "min_instructions": 100, "max_instructions": 199,
        "target_types": ["register"], "fault_target": "register",
        "target_registers": ["x10"], "bit_width": 64, "sampling_with_replacement": False})
    assert pop["zones"]["registers"]["design_population"] == 64 * 100


def _sweep_runner(geometry):
    from fim.scripts.run_campaign import CampaignRunner
    runner = CampaignRunner.__new__(CampaignRunner)
    runner.config = {
        "benchmark": "b", "seed": 1, "num_injections": 2000, "timeout": 30,
        "fault_model": "single_bit_flip", "injection_mode": "timer",
        "min_instructions": 1, "max_instructions": 10001,
        "target_types": ["cache_l1d", "cache_l1i"], "fault_target": "cache_l1d",
        "cache_level_sweep": ["l1d", "l1i"], "cache_lines": "all",
        "simulator_backend": "gem5", "sampling_with_replacement": False,
        "sampling": {"margin": 0.04, "min_injections": 800, "batch": 200}}
    faults = [FaultSpec(index=i, instruction_count=i, target_type="cache",
                        target_name="l1d" if i % 2 == 0 else "l1i", bit_position=0)
              for i in range(2000)]
    runner.campaign = SimpleNamespace(fim_init_icount=0, total_instructions=10000,
                                      _cache_geometry=geometry.get, faultlist=faults)
    runner._apply_classification = lambda results: None
    runner.logger = logging.getLogger("test_sampling_design")
    return runner


def test_the_stop_rule_corrects_by_the_design_population():
    # Zone l1d is 320 bits, l1i 32 bits; each is drawn from 10001 instants.
    # 400 distinct faults of 3.2 million are a sample, not a census of l1d's
    # 320 bits, so its variance stays and the margin is not reached at 800.
    geometry = {"l1d": {"n_sets": 1, "n_ways": 1, "line_size": 40},
                "l1i": {"n_sets": 1, "n_ways": 1, "line_size": 4}}
    runner = _sweep_runner(geometry)
    sampler = runner._make_sampler()
    outcome = []
    for i in range(800):
        zone_d = i % 2 == 0
        o = "sdc" if (zone_d and i % 4 == 0) or (not zone_d and i % 20 == 1) else "masked"
        outcome.append(o)
        sampler.record(i, SimpleNamespace(outcome=o), outcome=o)
    assert not sampler.stopped
    est = S.stratified_estimate([
        S.Stratum("cache_l1d", 320, 200, 400, fault_population=320 * 10001),
        S.Stratum("cache_l1i", 32, 40, 400, fault_population=32 * 10001)])
    assert est.interval.half_width > 0.04
    assert sampler.history[-1]["half_width"] == pytest.approx(est.interval.half_width)


def test_a_stratum_cannot_hold_more_distinct_faults_than_its_population():
    with pytest.raises(ValueError, match="more"):
        S.stratified_estimate([S.Stratum("a", 10, 5, 20, fault_population=10),
                               S.Stratum("b", 10, 5, 20)])


# ---------------------------------------------------------------------------
# --group adds subtotals; the total stays on the original zones
# ---------------------------------------------------------------------------

def _three(tmp_path):
    z = lambda space: {"sites": space // 8, "bits_per_site": 8, "faults_per_site": 8,
                       "space": space, "population": None}
    return [_run(tmp_path, "d", ".data", z(1000), {"sdc": 100, "masked": 100}),
            _run(tmp_path, "b", ".bss", z(30000), {"sdc": 2, "masked": 998}),
            _run(tmp_path, "r", "registers", z(2048), {"sdc": 10, "masked": 190})]


def _cli(cwd, *args):
    out = subprocess.run([sys.executable, "-m", "fim.cli", "sampling", "combine", *args],
                         capture_output=True, text=True, timeout=120, cwd=str(cwd))
    assert out.returncode == 0, out.stderr
    return out.stdout


def _cli_json(cwd, *args):
    # The CLI logs one line to stdout before the JSON document.
    text = _cli(cwd, *args, "--json")
    return json.loads(text[text.index("\n{") + 1:] if not text.startswith("{") else text)


def test_group_does_not_change_the_total(tmp_path):
    runs = _three(tmp_path)
    plain = _cli_json(tmp_path, *runs)
    grouped = _cli_json(tmp_path, *runs, "--group", ".data=data", "--group", ".bss=data")
    assert grouped["weighted"] == plain["weighted"]
    assert grouped["injection_weighted"] == plain["injection_weighted"]
    expect = (1000 * 0.5 + 30000 * 0.002 + 2048 * 0.05) / 33048
    assert grouped["weighted"]["estimate"] == pytest.approx(expect, rel=1e-12)
    assert [z["zone"] for z in grouped["zones"]] == [".data", ".bss", "registers"]


def test_a_group_subtotal_weights_its_zones_by_size(tmp_path):
    runs = _three(tmp_path)
    out = _cli_json(tmp_path, *runs, "--group", ".data=data", "--group", ".bss=data")
    data = out["groups"]["data"]
    assert data["zones"] == [".data", ".bss"]
    expect = (1000 * 0.5 + 30000 * 0.002) / 31000
    assert data["estimate"] == pytest.approx(expect, rel=1e-12)
    # Pooling the raw counts would give (100 + 2) / 1200 = 0.085.
    assert data["weights"] == pytest.approx({".data": 1000 / 31000, ".bss": 30000 / 31000})
    assert data["weight_in_total"] == pytest.approx(31000 / 33048)
    text = _cli(tmp_path, *runs, "--group", ".data=data", "--group", ".bss=data")
    assert "data (.data, .bss)" in text


def test_allocation_keeps_the_original_zones(tmp_path):
    runs = _three(tmp_path)
    out = combine(runs, groups={".data": "data", ".bss": "data"},
                  allocate="proportional", margin=0.01)
    assert set(out["allocation"]["per_zone"]) == {".data", ".bss", "registers"}


def test_two_campaigns_of_the_same_zone_are_one_stratum(tmp_path):
    # A second campaign of the same zone (same name and range) adds draws to
    # that zone; it does not double its size.
    z = {"sites": 4, "bits_per_site": 8, "faults_per_site": 8, "space": 32,
         "what": "0x10..0x14", "population": None, "pinned": {}}
    a = _run(tmp_path, "a", ".data", z, {"sdc": 5, "masked": 5})
    a2 = _run(tmp_path, "a2", ".data", z, {"sdc": 5, "masked": 5})
    r = _run(tmp_path, "r", "registers", {**z, "what": "x10"}, {"sdc": 0, "masked": 10})
    out = combine([a, a2, r])
    assert out["weighted"]["weights"] == pytest.approx({".data": 0.5, "registers": 0.5})
    assert out["weighted"]["estimate"] == pytest.approx(0.25)
    zones = {z["zone"]: z for z in out["zones"]}
    assert zones[".data"]["n"] == 20 and zones[".data"]["space"] == 32


def test_a_zone_recorded_without_its_coordinates_is_not_merged(tmp_path):
    # A record from before zones named their pinned coordinates cannot tell
    # a repeat of one zone from two disjoint cache sets of the same size.
    z = {"sites": 4, "bits_per_site": 8, "faults_per_site": 8, "space": 32,
         "what": "1 sets x 1 ways x 4 bytes", "population": None}
    a = _run(tmp_path, "a", "cache_l1d", z, {"sdc": 5, "masked": 5})
    b = _run(tmp_path, "b", "cache_l1d", {**z, "pinned": {}}, {"sdc": 5, "masked": 5})
    with pytest.raises(CombineRefused, match="pinned harts, memory slice, cache set"):
        combine([a, b])


def test_an_older_breakpoint_record_is_named_as_the_reason(tmp_path):
    # Records before this version described a breakpoint draw that did not
    # run; combine refuses to mix them with current ones and says why.
    z = {"sites": 4, "bits_per_site": 8, "faults_per_site": 8, "space": 32,
         "what": "x10", "population": None, "pinned": {}}
    a = _run(tmp_path, "a", "registers", z, {"sdc": 1, "masked": 9})
    b = _run(tmp_path, "b", ".data", {**z, "what": "0x10..0x14"}, {"sdc": 1, "masked": 9})
    rec = json.loads((tmp_path / "a" / "sampling.json").read_text())
    rec["identity"] = {**rec["identity"], "injection_window":
                       "breakpoint: a static PC of the window uniformly, then one of its hits "
                       "uniformly; each PC weighs the same whatever its hit count, so the "
                       "population is not sites x executed instructions"}
    (tmp_path / "a" / "sampling.json").write_text(json.dumps(rec))
    with pytest.raises(CombineRefused, match="written by an earlier version"):
        combine([a, b])


def test_zones_of_one_name_and_different_sizes_stay_apart(tmp_path):
    z = {"sites": 4, "bits_per_site": 8, "faults_per_site": 8, "space": 32, "population": None}
    a = _run(tmp_path, "a", "memory", z, {"sdc": 4, "masked": 6})
    b = _run(tmp_path, "b", "memory", {**z, "space": 96}, {"sdc": 0, "masked": 10})
    out = combine([a, b])
    assert out["weighted"]["weights"] == pytest.approx({"memory": 0.25, "memory #2": 0.75})
    assert out["weighted"]["estimate"] == pytest.approx(0.1)


# ---------------------------------------------------------------------------
# The report names the instant draw that actually ran
# ---------------------------------------------------------------------------

class _Elf:
    def __init__(self, symbols):
        self.symbols = symbols

    def get_symbol_address(self, name):
        if name not in self.symbols:
            raise KeyError(name)
        return self.symbols[name]


BP = {"benchmark": "b", "seed": 1, "num_injections": 10, "timeout": 30,
      "fault_model": "single_bit_flip", "injection_mode": "breakpoint",
      "target_types": ["register"], "fault_target": "register",
      "target_registers": ["x10", "x11"], "bit_width": 64}
HITS = {0x100: 10, 0x104: 1, 0x108: 5}


def _bp_campaign(hits=HITS, symbols=None):
    return SimpleNamespace(fim_init_icount=0, total_instructions=10000, window_hits=dict(hits),
                           elf_parser=_Elf(symbols or {"fim_init": 0x100, "fim_exit": 0x200}))


def test_breakpoint_with_a_histogram_draws_an_executed_instruction():
    pop = campaign_population(_bp_campaign(), BP)
    inst = pop["instants"]
    assert inst["count"] == 16 and inst["strategy"] == "histogram"
    assert "static" not in inst["how"]
    z = pop["zones"]["registers"]
    assert z["population"] == 2 * 64 * 16 == z["design_population"]


def test_breakpoint_exclusions_come_from_the_selector():
    pop = campaign_population(_bp_campaign(), {**BP, "injection_pc_exclude": ["0x108-0x10b"]})
    assert pop["instants"]["count"] == 11
    assert "0x108" in pop["instants"]["how"]


def test_breakpoint_with_a_fixed_pc_draws_among_its_hits():
    pop = campaign_population(_bp_campaign(), {**BP, "inject_at_addr": 0x100})
    assert pop["instants"]["count"] == 10 and pop["instants"]["strategy"] == "fixed_pc"
    marker = campaign_population(
        _bp_campaign(symbols={"fim_init": 0x100, "fim_exit": 0x200, "fim_breakpoint": 0x108}),
        BP)
    assert marker["instants"]["count"] == 5 and marker["instants"]["strategy"] == "marker"


def test_breakpoint_without_a_histogram_is_an_address_draw():
    pop = campaign_population(_bp_campaign(hits={}), BP)
    inst = pop["instants"]
    assert inst["strategy"] == "aligned_address" and inst["count"] is None
    assert pop["zones"]["registers"]["design_population"] is None


@pytest.mark.parametrize("extra,hits", [({}, HITS), ({"inject_at_addr": 0x104}, HITS),
                                        ({"injection_pc_exclude": ["0x100-0x103"]}, HITS),
                                        ({}, {})])
def test_the_described_draw_is_the_selectors_draw(extra, hits):
    # Whatever the report says the support is, select_address draws inside it.
    from fim.campaigns.injection_point_selector import InjectionPointSelector
    from fim.utils.prng import SeededPRNG
    from fim.campaigns.fault_plan import fault_plan
    config = {**BP, **extra}
    camp = _bp_campaign(hits=hits)
    camp.config, camp.prng = config, SeededPRNG(seed=3)
    camp.fault_plan = fault_plan(config)
    camp.logger = SimpleNamespace(debug=lambda *a, **k: None, info=lambda *a, **k: None,
                                  warning=lambda *a, **k: None)
    sel = InjectionPointSelector(camp)
    desc = sel.describe_breakpoint_draw()
    drawn = {sel.select_address() for _ in range(200)}
    assert drawn <= set(desc["support"])
    if desc["count"] is not None:
        assert desc["count"] == sum(max(hits.get(pc, 0), 1) for pc in desc["support"])


def test_breakpoint_stack_live_has_no_fixed_size():
    camp = _bp_campaign()
    camp._memory_start, camp._memory_end = 0x8000, 0x18000
    pop = campaign_population(camp, {**BP, "target_types": ["memory"],
                                     "fault_target": "memory", "section": ".stack-live"})
    z = pop["zones"][".stack-live"]
    assert z["sites"] is None and z["space"] is None
    assert "65536" in z["what"]
