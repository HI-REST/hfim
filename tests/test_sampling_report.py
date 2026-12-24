# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Zone sizes, the per-campaign report and the results.txt section."""

import json
import logging
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest

from fim.analysis import sampling as S
from fim.analysis.sampling_report import (campaign_identity, campaign_population, format_text,
                                          sampling_report, write_sampling_json, zone_name)

BASE = {"benchmark": "b", "seed": 1, "num_injections": 1000, "fault_model": "single_bit_flip",
        "timeout": 30, "injection_mode": "icount"}
GEOM = {"l1d": {"n_sets": 64, "n_ways": 4, "line_size": 64},
        "l1i": {"n_sets": 128, "n_ways": 2, "line_size": 64}}


def camp(**kw):
    return SimpleNamespace(fim_init_icount=0, total_instructions=10000,
                           _cache_geometry=GEOM.get, **kw)


def test_memory_zone_counts_aligned_words():
    pop = campaign_population(camp(_memory_start=0x1001, _memory_end=0x1100),
                              {**BASE, "target_types": ["memory"], "fault_target": "memory",
                               "section": ".data", "memory_access_size": 4})
    z = pop["zones"][".data"]
    # 0x1004..0x1100 in 4-byte words: 63 words of 32 bits.
    assert (z["sites"], z["bits_per_site"], z["space"]) == (63, 32, 63 * 32)
    assert z["population"] == 63 * 32 * pop["instants"]["count"]


def test_cache_valid_is_reported_as_a_conditioned_population():
    c = {**BASE, "target_types": ["cache_l1d"], "fault_target": "cache_l1d",
         "simulator_backend": "gem5"}
    pop = campaign_population(camp(), c)
    assert pop["zones"]["cache_l1d"]["space"] == 64 * 4 * 64 * 8
    assert any("conditioned population" in n for n in pop["notes"])
    every = campaign_population(camp(), {**c, "cache_lines": "all"})
    assert not any("conditioned" in n for n in every["notes"])


def test_a_fixed_cache_set_shrinks_the_zone():
    pop = campaign_population(camp(), {**BASE, "target_types": ["cache_l1d"],
                                       "fault_target": "cache_l1d", "cache_lines": "all",
                                       "cache_set": 3, "simulator_backend": "gem5"})
    assert pop["zones"]["cache_l1d"]["sites"] == 4 * 64
    assert any("cache_set=3" in n for n in pop["notes"])


def _sweep_population():
    return campaign_population(camp(), {
        **BASE, "target_types": ["cache_l1d", "cache_l1i"], "fault_target": "cache_l1d",
        "cache_level_sweep": ["l1d", "l1i"], "cache_lines": "all", "simulator_backend": "gem5"})


def test_a_level_sweep_has_one_zone_per_level():
    pop = _sweep_population()
    assert set(pop["zones"]) == {"cache_l1d", "cache_l1i"}
    assert zone_name("l1i", list(pop["zones"])) == "cache_l1i"
    assert zone_name("x10", list(pop["zones"])) == "x10"


def _record(strata="by_size"):
    return {"rule": {"margin": 0.05, "confidence": 0.95, "outcome": "sdc", "interval": "wilson",
                     "strata": strata, "min_injections": 10, "batch": 10},
            "cap": 400, "stop_index": 400, "stop_reason": "cap_reached"}


def test_a_sweep_report_weights_levels_by_size():
    pop = _sweep_population()
    outcomes = ["sdc"] * 20 + ["masked"] * 180 + ["sdc"] * 2 + ["masked"] * 198
    zones = ["l1d"] * 200 + ["l1i"] * 200
    rep = sampling_report(_record(), outcomes, pop, zones)
    wd = pop["zones"]["cache_l1d"]["space"]
    wi = pop["zones"]["cache_l1i"]["space"]
    expect = (wd * 0.10 + wi * 0.01) / (wd + wi)
    assert abs(rep["stratified"]["sdc"]["estimate"] - expect) < 1e-12
    assert rep["estimates"]["sdc"]["estimate"] == 22 / 400
    none = sampling_report(_record("none"), outcomes, pop, zones)
    assert "stratified" not in none
    assert any("strata: none" in n for n in none["notes"])


def test_a_level_without_valid_rows_is_named_in_the_notes():
    pop = _sweep_population()
    rep = sampling_report(_record(), ["masked", "infrastructure_failure"] * 200, pop,
                          ["l1d", "l1i"] * 200)
    weight = rep["stratified"]["sdc"]["weights"]["cache_l1i"]
    assert rep["stratified"]["sdc"]["interval"]["upper"] > weight
    assert any("cache_l1i has no valid injections" in n for n in rep["notes"])


def _two_zones(instants, with_replacement=False):
    zones = {n: {"space": bits, "population": bits * instants if instants else None}
             for n, bits in (("registers", 1792), (".data", 256))}
    return {"zones": zones, "with_replacement": with_replacement}


def _two_zone_report(pop):
    outcomes = ["sdc"] * 360 + ["masked"] * 1440 + ["sdc"] * 250 + ["masked"] * 4750
    return sampling_report(_record(), outcomes, pop,
                           ["registers"] * 1800 + [".data"] * 5000)["stratified"]["sdc"]


def test_the_finite_correction_is_over_bits_times_instants():
    # 1792 and 256 bits over 100000 instants, more injections than bits: the
    # sampling fraction is n / (bits x instants), about 1e-5, not 1.
    est = _two_zone_report(_two_zones(100_000))
    assert est["effective_n"] == pytest.approx(2174.6, abs=0.1)
    assert est["interval"]["half_width"] == pytest.approx(0.01619, abs=1e-5)
    assert est["weights"]["registers"] == pytest.approx(1792 / 2048)
    # A small population is corrected: 5000 of the 256 x 40 faults of .data.
    small, big = _two_zone_report(_two_zones(40)), _two_zone_report(_two_zones(100_000))
    assert small["variance"] < big["variance"]


def test_the_stop_check_gets_the_population_and_not_the_bits():
    from fim.analysis.sampling_report import stratum_sizes
    from fim.scripts.run_campaign import CampaignRunner
    pop = _sweep_population()
    bits = {n: z["space"] for n, z in pop["zones"].items()}
    faults = {n: z["population"] for n, z in pop["zones"].items()}
    assert all(faults[n] == bits[n] * pop["instants"]["count"] for n in bits)
    assert stratum_sizes(pop["zones"], False) == (faults, True)
    assert stratum_sizes(pop["zones"], True) == (bits, False)
    runner = CampaignRunner.__new__(CampaignRunner)
    runner.config = {**BASE, "target_types": ["cache_l1d", "cache_l1i"],
                     "fault_target": "cache_l1d", "cache_level_sweep": ["l1d", "l1i"],
                     "cache_lines": "all", "simulator_backend": "gem5",
                     "sampling_with_replacement": False, "sampling": {"margin": 0.05}}
    runner.campaign = camp(faultlist=[])
    runner.logger = logging.getLogger("t")
    controller = runner._make_sampler()
    assert controller._zones == faults and controller._finite is True


def test_no_finite_correction_without_a_population_or_with_replacement():
    plain = _two_zone_report(_two_zones(100_000, with_replacement=True))
    unknown = _two_zone_report(_two_zones(None))
    assert unknown["variance"] == plain["variance"] > 0
    assert unknown["weights"] == plain["weights"]


def test_zero_counts_get_the_rule_of_three_and_framework_rows_leave_n():
    pop = {"zones": {"registers": {"space": 64}}, "with_replacement": True}
    rep = sampling_report(_record(), ["masked"] * 100 + ["error"] * 3, pop, ["a0"] * 103)
    assert rep["valid"] == 100 and rep["excluded_framework_rows"] == 3
    assert rep["estimates"]["sdc"]["rule_of_three_upper"] == pytest.approx(S.rule_of_three(100))


def test_without_replacement_the_report_gives_the_finite_size():
    pop = {"zones": {"registers": {"space": 64, "population": 5000}}, "with_replacement": False}
    rep = sampling_report(_record(), ["masked"] * 10, pop, ["a0"] * 10)
    assert rep["leveugle_n_p05_finite"] == S.leveugle_sample_size(0.05, population=5000)
    assert rep["leveugle_n_p05"] == 385


def test_text_and_json(tmp_path):
    pop = _sweep_population()
    rep = sampling_report(_record(), ["sdc", "masked"] * 50, pop, ["l1d", "l1i"] * 50)
    text = format_text(rep)
    assert "STATISTICAL SAMPLING" in text and "cap_reached" in text
    path = write_sampling_json(str(tmp_path), rep)
    assert json.load(open(path))["stop_reason"] == "cap_reached"


def test_identity_reads_the_provenance_hashes():
    ident = campaign_identity({"benchmark": {"elf_image_sha256": "e"},
                               "golden_run": {"trace_json": "t"}},
                              "single_bit_flip", "qemu", 1, {"how": "icount"})
    assert ident == {"binary": "e", "golden": "t", "fault_model": "single_bit_flip",
                     "backend": "qemu", "multi_bit_count": 1, "injection_window": "icount"}


def test_cli_plan_prints_the_leveugle_size():
    out = subprocess.run([sys.executable, "-m", "fim.cli", "sampling", "plan", "--margin",
                          "0.01"], capture_output=True, text=True, timeout=60,
                         cwd=str(pathlib.Path(__file__).resolve().parents[1]))
    assert out.returncode == 0, out.stderr
    assert "9604" in out.stdout


def test_target_specific_outcomes_are_reported_when_seen():
    pop = {"zones": {"cache_l1d": {"space": 64}}, "with_replacement": True}
    rep = sampling_report(_record(), ["latent_clean"] * 3 + ["masked"] * 7, pop, ["l1d"] * 10)
    assert rep["valid"] == 10
    assert rep["estimates"]["latent_clean"]["estimate"] == 0.3
    assert "tag_false_hit" not in rep["estimates"]


def test_identity_reads_the_golden_artifact_record():
    # provenance.json keeps the golden under artifacts, not inputs.
    arts = {"golden_key": "466bea43350622f5",
            "records": {"golden": {"record_key_full": "sha256:466bea"}}}
    ident = campaign_identity({"benchmark": {"elf_image_sha256": "e"}}, "single_bit_flip",
                              "qemu", 1, {"how": "icount"}, arts)
    assert ident["golden"] == "sha256:466bea"
    assert campaign_identity({}, "m", "qemu", 1, {}, {"golden_key": "k"})["golden"] == "k"


def _registers(**kw):
    pop = campaign_population(camp(_target_registers=["a0", "a1"]), {
        **BASE, "target_types": ["register"], "fault_target": "register", **kw})
    return pop["zones"]["registers"]["sites"]


def test_a_register_zone_counts_only_the_harts_the_draw_uses():
    assert _registers() == 2
    assert _registers(num_cores=4) == 2 * 4
    assert _registers(num_cores=4, target_core="random") == 2 * 4
    assert _registers(num_cores=4, target_core=0) == 2
    assert _registers(num_cores=4, target_core=[1, 3]) == 2 * 2


def test_a_per_core_memory_zone_counts_only_the_slices_the_draw_uses():
    def sites(**kw):
        pop = campaign_population(camp(_memory_start=0x1000, _memory_end=0x1400), {
            **BASE, "target_types": ["memory"], "fault_target": "memory",
            "target_variable": "stacks", "memory_access_size": 4, "num_cores": 4, **kw})
        return pop["zones"]["stacks"]["sites"]
    assert sites() == 256
    assert sites(target_core=0) == 256                          # memory every hart shares
    assert sites(memory_per_core=True) == 256
    assert sites(memory_per_core=True, target_core=0) == 64


def test_icount_never_reads_a_named_address():
    c = {**BASE, "target_types": ["register"], "fault_target": "register"}
    plain = campaign_population(camp(_target_registers=["a0"]), c)
    named = campaign_population(camp(_target_registers=["a0"]), {**c, "inject_at_symbol": "f"})
    assert named["instants"]["count"] == plain["instants"]["count"] > 1
