# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One test per row of the `sampling:` decision matrix.

The matrix is in docs/manual/statistical-sampling.md.
Every row is SUPPORTED (works, defined semantics), REJECTED (refused when
the configuration loads, with the reason and what to use instead) or WARNED
(accepted, with a warning that says what the estimate then means). Rows
whose semantics live in the runner are tested in test_sampling_runner.py
and named here by their id; the server fan-out row (M11) is in
server/tests/test_audit_fixes.py.
"""

import json
import os
import warnings

import pytest

from fim.analysis import sampling as S
from fim.campaigns.sampling_view import check_sampling, sampling_rule
from fim.utils.config import ConfigValidationError, expand_batch, load_config

BASE = {
    "benchmark": "b", "seed": 1, "num_injections": 20000, "fault_model": "single_bit_flip",
    "target_types": ["register"], "fault_target": "register", "timeout": 30,
    "sampling": {"margin": 0.01},
}


def cfg(**kw):
    c = dict(BASE)
    sampling = kw.pop("sampling", None)
    if sampling is not None:
        c["sampling"] = sampling
    c.update(kw)
    return c


def check(c):
    """(warnings, error message or None)."""
    said = []
    try:
        check_sampling(c, warn=said.append)
    except ConfigValidationError as e:
        return said, str(e)
    return said, None


def supported(c):
    said, err = check(c)
    assert err is None, err
    assert said == [], said


def rejected(c, *words):
    said, err = check(c)
    assert err is not None, f"accepted: {c}"
    for w in words:
        assert w in err, (w, err)
    return err


def warned(c, *words):
    said, err = check(c)
    assert err is None, err
    text = " ".join(said)
    for w in words:
        assert w in text, (w, said)
    return said


# -- M1-M8: the block and num_injections -----------------------------------

def test_M1_without_sampling_nothing_runs():
    c = dict(BASE)
    del c["sampling"]
    said, err = check(c)
    assert (said, err) == ([], None)
    assert sampling_rule(c) is None


def test_M2_num_injections_is_the_cap():
    supported(cfg())
    rule = sampling_rule(cfg(num_injections=12345))
    assert rule.cap == 12345 and rule.checkpoints()[-1] == 12345
    assert (rule.margin, rule.confidence, rule.outcome, rule.min_injections, rule.batch,
            rule.strata, rule.interval) == (0.01, 0.95, "sdc", 300, 200, "by_size", "wilson")


def test_M3_a_cap_below_leveugle_is_warned_not_refused():
    warned(cfg(num_injections=1000), "below the Leveugle size 9604", "cap_reached")


def test_M4_min_injections_above_the_cap_is_refused():
    rejected(cfg(num_injections=100, sampling={"min_injections": 300, "margin": 0.2}),
             "exceeds the cap")


@pytest.mark.parametrize("block,words", [
    ({"margin": 0.6}, ["margin"]),
    ({"margin": 0}, ["margin"]),
    ({"confidence": 1.0}, ["confidence"]),
    ({"batch": 0}, ["batch"]),
    ({"min_injections": True}, ["min_injections"]),
    ({"interval": "wald"}, ["Brown, Cai, DasGupta"]),
    ({"zones": {"data": 100}}, ["unknown key", "never stated"]),
    ("0.01", ["mapping"]),
])
def test_M5_malformed_blocks_are_refused(block, words):
    rejected(cfg(sampling=block), *words)


def test_M6_neyman_is_refused_with_the_pilot_route():
    rejected(cfg(sampling={"strata": "neyman"}), "pilot", "hfim sampling combine")


@pytest.mark.parametrize("o", ["unknown", "infrastructure_failure", "error"])
def test_M7_framework_outcomes_are_refused(o):
    rejected(cfg(sampling={"outcome": o}), "sampling.outcome")


@pytest.mark.parametrize("o", ["sdc", "masked", "crash", "timeout", "failure", "all"])
def test_M7_silicon_outcomes_are_accepted(o):
    supported(cfg(sampling={"outcome": o}))


def test_M8_detected_without_detection_string_is_warned():
    warned(cfg(sampling={"outcome": "detected"}), "fim_exit(1)", "rule-of-three")
    supported(cfg(sampling={"outcome": "detected"}, detection_string="DMR MISMATCH"))


# -- M9-M14: replay, server, batch, combine --------------------------------

def test_M9_faultlist_csv_is_refused():
    rejected(cfg(faultlist_csv="faults.csv"), "not drawn at random",
             "replay its injections.csv without sampling")


def test_M10_the_cap_comes_only_from_num_injections(tmp_path):
    # num_injections is not a command option (the resolver refuses it), so the
    # file, or a batch entry's `injections` alias, is the only source of the cap.
    # The gateway's -n sizes a faultlist replay, which M9 refuses.
    p = tmp_path / "c.yaml"
    p.write_text("benchmark: b\nseed: 1\nnum_injections: 777\nfault_model: single_bit_flip\n"
                 "target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n"
                 "sampling: {margin: 0.05, min_injections: 10}\n")
    assert sampling_rule(load_config(str(p))).cap == 777
    with pytest.raises(ConfigValidationError, match="command option"):
        load_config(str(p), {"num_injections": 5})
    entry = expand_batch({"defaults": {k: v for k, v in BASE.items() if k != "num_injections"},
                          "campaigns": [{"injections": 4321}]})[0]
    assert sampling_rule(entry).cap == 4321


def test_M11_server_does_not_fan_out_a_sampled_campaign():
    # Core is installed without the server package, so load the module
    # (standard library only) from its file.
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "server", "hfim_server",
                        "campaign_config.py")
    spec = importlib.util.spec_from_file_location("_campaign_config", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    is_sampled = mod.is_sampled
    assert is_sampled({"sampling": {}}) and not is_sampled({"num_injections": 5})
    # The gateway test is server/tests/test_audit_fixes.py::
    # test_gateway_runs_a_sampled_campaign_as_one_job.


def test_M12_inject_index_is_warned_in_the_runner():
    import inspect
    from fim.scripts.run_campaign import CampaignRunner
    src = inspect.getsource(CampaignRunner.run_single_index)
    assert "no stop" in src and "sampling_rule" in src


def test_M13_batch_entry_sampling_replaces_the_defaults_block():
    batch = {"defaults": {**{k: v for k, v in BASE.items() if k != "sampling"},
                          "sampling": {"margin": 0.02, "outcome": "crash"}},
             "campaigns": [{}, {"sampling": {"outcome": "sdc"}}, {"num_injections": 5000}]}
    a, b, c = expand_batch(batch)
    assert sampling_rule(a).margin == 0.02 and sampling_rule(a).outcome == "crash"
    # An entry's block is the whole block: margin falls back to the default.
    assert sampling_rule(b).margin == 0.01 and sampling_rule(b).outcome == "sdc"
    assert sampling_rule(c).cap == 5000


def _fake_run(tmp_path, name, zone, space, counts, identity, instants=None,
              with_replacement=True, seed=None, **zone_fields):
    d = tmp_path / name
    d.mkdir()
    (d / "metadata.json").write_text(json.dumps({
        "fault_model": identity["fault_model"], **({"seed": seed} if seed is not None else {})}))
    valid = sum(counts.values())
    (d / "sampling.json").write_text(json.dumps({
        "counts": counts, "valid": valid, "identity": identity,
        "population": {"zones": {zone: {
            "space": space, "population": space * instants if instants else None,
            **zone_fields}}, "with_replacement": with_replacement}}))
    return str(d)


IDENT = {"binary": "aa", "golden": "gg", "fault_model": "single_bit_flip",
         "backend": "qemu", "multi_bit_count": 1, "injection_window": "icount"}


def test_M14_combine_weights_by_size_and_refuses_mismatches(tmp_path):
    from fim.analysis.sampling_report import CombineRefused, combine
    r1 = _fake_run(tmp_path, "regs", "registers", 32 * 64,
                   {"sdc": 5, "masked": 495}, IDENT)
    r2 = _fake_run(tmp_path, "data", ".data", 4096 * 8,
                   {"sdc": 40, "masked": 460}, IDENT)
    out = combine([r1, r2])
    w = 2048 / (2048 + 32768)
    assert abs(out["weighted"]["estimate"] - (w * 0.01 + (1 - w) * 0.08)) < 1e-12
    # The injection-weighted figure (what totals were before) differs.
    assert abs(out["injection_weighted"]["estimate"] - 45 / 1000) < 1e-12
    for key, other in [("binary", "bb"), ("golden", "hh"), ("fault_model", "stuck_at_0"),
                       ("backend", "gem5"), ("injection_window", "breakpoint")]:
        bad = _fake_run(tmp_path, f"bad_{key}", ".bss", 100,
                        {"sdc": 1, "masked": 9}, {**IDENT, key: other})
        with pytest.raises(CombineRefused, match=key):
            combine([r1, bad])
    with pytest.raises(CombineRefused, match="not recorded"):
        combine([r1, _fake_run(tmp_path, "nobin", ".bss", 100, {"masked": 9},
                               {**IDENT, "binary": None})])


def test_M14_combine_corrects_for_bits_times_instants(tmp_path):
    from fim.analysis.sampling_report import combine

    def pair(tag, instants, second_with_replacement=False):
        return [_fake_run(tmp_path, f"regs{tag}", "registers", 1792,
                          {"sdc": 360, "masked": 1440}, IDENT, instants, False),
                _fake_run(tmp_path, f"data{tag}", ".data", 256,
                          {"sdc": 250, "masked": 4750}, IDENT, instants,
                          second_with_replacement)]
    w = combine(pair("a", 100_000))["weighted"]
    assert w["effective_n"] == pytest.approx(2174.6, abs=0.1)
    assert w["interval"]["half_width"] == pytest.approx(0.01619, abs=1e-5)
    # Unknown instants, or one campaign with replacement: no correction.
    unknown = combine(pair("b", None))["weighted"]
    mixed = combine(pair("c", 100_000, True))["weighted"]
    assert unknown["variance"] == mixed["variance"] > w["variance"]


def test_M14_combine_groups_zones_and_allocates(tmp_path):
    from fim.analysis.sampling_report import combine
    r1 = _fake_run(tmp_path, "d", ".data", 1000, {"sdc": 10, "masked": 190}, IDENT)
    r2 = _fake_run(tmp_path, "b", ".bss", 3000, {"sdc": 2, "masked": 198}, IDENT)
    r3 = _fake_run(tmp_path, "r", "registers", 2048, {"sdc": 1, "masked": 199}, IDENT)
    out = combine([r1, r2, r3], groups={".data": "data", ".bss": "data"},
                  allocate="neyman", margin=0.01)
    zones = {z["zone"]: z for z in out["zones"]}
    assert zones["data"]["space"] == 4000 and zones["data"]["n"] == 400
    a = out["allocation"]
    assert a["method"] == "neyman" and sum(a["per_zone"].values()) == a["total"]
    # A follow-up campaign has one zone, so the allocation is per zone and
    # is the one without groups.
    assert set(a["per_zone"]) == {".data", ".bss", "registers"}
    assert a == combine([r1, r2, r3], allocate="neyman", margin=0.01)["allocation"]


def test_M14_groups_do_not_change_the_total(tmp_path):
    from fim.analysis.sampling_report import combine
    runs = [_fake_run(tmp_path, "r", "registers", 2000, {"sdc": 100, "masked": 900}, IDENT),
            _fake_run(tmp_path, "d", ".data", 100, {"sdc": 500, "masked": 500}, IDENT),
            _fake_run(tmp_path, "b", ".bss", 9900, {"sdc": 0, "masked": 1000}, IDENT)]
    plain = combine(runs)
    grouped = combine(runs, groups={".data": "data", ".bss": "data"})
    assert grouped["weighted"] == plain["weighted"]
    assert grouped["weighted"]["estimate"] == pytest.approx(250 / 12000)
    rows = {z["zone"]: z for z in grouped["zones"]}
    assert set(rows) == {"registers", "data"}
    # 100 bits at 50 % and 9900 at 0 %: 0.5 % of the group, not 25 %.
    assert rows["data"]["weighted"]["estimate"] == pytest.approx(0.005)
    assert rows["data"]["weight"] == pytest.approx(10000 / 12000)
    assert "weighted" not in rows["registers"]


def test_M14_a_pilot_without_events_still_gets_injections(tmp_path):
    from fim.analysis.sampling_report import combine
    regs = _fake_run(tmp_path, "r", "registers", 384, {"masked": 237, "timeout": 163}, IDENT)
    bss = _fake_run(tmp_path, "b", ".bss", 4096, {"masked": 100}, IDENT)
    a = combine([regs, bss], outcome="masked", allocate="neyman", margin=0.03)["allocation"]
    # .bss is planned at its rule-of-three bound (0.97), not at a certain 1.
    assert a["pilot"][".bss"] == pytest.approx(1 - S.rule_of_three(100))
    assert a["per_zone"][".bss"] > a["per_zone"]["registers"] > 0


def test_M14_repeats_of_a_zone_are_one_stratum(tmp_path):
    from fim.analysis.sampling_report import CombineRefused, combine
    r1 = _fake_run(tmp_path, "d1", ".data", 1000, {"sdc": 10, "masked": 90}, IDENT, seed=1)
    r2 = _fake_run(tmp_path, "d2", ".data", 1000, {"sdc": 40, "masked": 260}, IDENT, seed=2)
    bss = _fake_run(tmp_path, "b", ".bss", 3000, {"sdc": 0, "masked": 400}, IDENT, seed=1)
    out = combine([r1, r2, bss])
    assert out["weighted"]["weights"] == {".data": 0.25, ".bss": 0.75}
    assert out["weighted"]["estimate"] == pytest.approx(0.25 * 50 / 400)
    data = out["zones"][0]
    assert (data["space"], data["n"], data["successes"]) == (1000, 400, 50)
    same_seed = _fake_run(tmp_path, "d3", ".data", 1000, {"sdc": 9, "masked": 80}, IDENT, seed=1)
    for again in (same_seed, r1):
        with pytest.raises(CombineRefused, match="same faults"):
            combine([r1, bss, again])


def test_M14_repeats_get_no_finite_correction(tmp_path):
    from fim.analysis.sampling_report import combine
    def run(name, zone, seed, with_replacement):
        return _fake_run(tmp_path, f"{name}{with_replacement}", zone, 10,
                         {"sdc": 100, "masked": 300}, IDENT, 100, with_replacement, seed)
    variance = [combine([run("a", ".data", 1, r), run("b", ".data", 2, r),
                         run("c", ".bss", 1, r)])["weighted"]["variance"]
                for r in (False, True)]
    assert variance[0] == variance[1]


def test_M14_two_register_sets_are_two_zones(tmp_path):
    from fim.analysis.sampling_report import combine
    small = _fake_run(tmp_path, "s", "registers", 64, {"sdc": 50, "masked": 50}, IDENT,
                      seed=1, what="x10")
    large = _fake_run(tmp_path, "l", "registers", 576, {"sdc": 0, "masked": 100}, IDENT,
                      seed=1, what="x11, x12, x13, x14, x15, x16, x17, x18, x19")
    out = combine([small, large])
    assert out["weighted"]["estimate"] == pytest.approx(0.05)
    assert len(out["zones"]) == 2


def test_M14_the_cli_prints_the_subtotal_of_a_group(tmp_path, capsys):
    from fim.cli import main
    d = _fake_run(tmp_path, "d", ".data", 100, {"sdc": 500, "masked": 500}, IDENT)
    b = _fake_run(tmp_path, "b", ".bss", 9900, {"sdc": 0, "masked": 1000}, IDENT)
    assert main(["sampling", "combine", d, b, "--group", ".data=data",
                 "--group", ".bss=data"]) == 0
    out = capsys.readouterr().out
    assert "sdc weighted by zone size: 0.00500" in out
    assert "data: 500/2000, size 10000 (weight 1.0000)" in out
    assert ".data, .bss weighted by size: 0.00500" in out


# -- M15-M28: targets ------------------------------------------------------

def test_M15_registers_supported():
    supported(cfg())


@pytest.mark.parametrize("extra", [{"section": ".data"}, {"section": ".bss"},
                                   {"memory_start": 0x80000000, "memory_end": 0x80001000},
                                   {"target_variable": "matrix"}])
def test_M16_memory_targets_supported(extra):
    supported(cfg(target_types=["memory"], fault_target="memory", **extra))


def test_M17_stack_live():
    supported(cfg(target_types=["memory"], fault_target="memory", section=".stack-live",
                  injection_mode="icount"))
    warned(cfg(target_types=["memory"], fault_target="memory", section=".stack-live",
               injection_mode="breakpoint"), "redrawn inside the live stack")


def test_M18_memory_random_fallback_warned():
    warned(cfg(target_types=["memory"], fault_target="memory", memory_random_fallback=True,
               simulator_backend="gem5"), "gem5 draws the address")


@pytest.mark.parametrize("level", ["cache_l1d", "cache_l1i", "cache_l2"])
def test_M19_cache_every_cell_supported(level):
    supported(cfg(target_types=[level], fault_target=level, simulator_backend="gem5",
                  cache_lines="all"))


@pytest.mark.parametrize("lines", [None, "valid"])
def test_M20_cache_lines_valid_is_a_conditioned_population(lines):
    c = cfg(target_types=["cache_l1d"], fault_target="cache_l1d", simulator_backend="gem5")
    if lines:
        c["cache_lines"] = lines
    warned(c, "conditioned population")


def test_M21_fixed_cache_slot_warned():
    warned(cfg(target_types=["cache_l1d"], fault_target="cache_l1d", simulator_backend="gem5",
               cache_lines="all", cache_set=3), "that slot only")


def test_M22_cache_level_sweep():
    sweep = dict(target_types=["cache_l1d", "cache_l1i"], fault_target="cache_l1d",
                 cache_level_sweep=["l1d", "l1i"], simulator_backend="gem5")
    supported(cfg(cache_lines="all", **sweep))
    rejected(cfg(cache_lines="valid", **sweep), "cannot weight", "cache_lines: all")
    warned(cfg(cache_lines="all", sampling={"strata": "none"}, **sweep),
           "weights every level equally")


@pytest.mark.parametrize("t", ["cache_tag", "cache_tag_parity", "coherence", "branch_pred",
                               "tlb", "phys_reg", "rename_map", "rob", "lsq", "ruby_mshr",
                               "ruby_tbe", "ruby_directory", "ruby_message_buffer", "nvm_tags"])
def test_M23_gem5_chosen_sites_refused(t):
    rejected(cfg(target_types=[t], fault_target=t, simulator_backend="gem5"),
             "not independent random draws")


def test_M24_dram_supported():
    supported(cfg(target_types=["dram"], fault_target="dram", simulator_backend="gem5"))


@pytest.mark.parametrize("t", ["ecc_parity_l1d", "ecc_parity_l2"])
def test_M25_ecc_parity_is_a_cache_target(t):
    supported(cfg(target_types=[t], fault_target=t, simulator_backend="gem5",
                  cache_lines="all"))


def test_M26_cache_on_ruby_refused():
    rejected(cfg(target_types=["cache_l1d"], fault_target="cache_l1d",
                 simulator_backend="gem5-ruby"), "gem5-ruby")
    supported(cfg(simulator_backend="gem5-ruby"))   # registers on Ruby are fine


def test_M27_csr_refused():
    rejected(cfg(target_types=["csr"], fault_target="csr"), "cannot target csr")


def test_M28_ovp_refused():
    rejected(cfg(simulator_backend="ovp"), "OVP backend")


# -- M29-M36: fault models, timing, multicore ------------------------------

@pytest.mark.parametrize("model", ["single_bit_flip", "stuck_at_0", "stuck_at_1"])
def test_M29_fault_models_supported(model):
    supported(cfg(fault_model=model))


def _population(**plan_cfg):
    from types import SimpleNamespace
    from fim.analysis.sampling_report import campaign_population
    c = {**{k: v for k, v in BASE.items() if k != "sampling"}, **plan_cfg}
    camp = SimpleNamespace(_target_registers=["a0", "a1", "a2", "a3"], fim_init_icount=100,
                           total_instructions=1099)
    return campaign_population(camp, c)


def test_M30_multi_bit_count_population_counts_bit_sets():
    supported(cfg(multi_bit_count=2))
    pop = _population(multi_bit_count=2, injection_mode="icount")
    z = pop["zones"]["registers"]
    assert z["faults_per_site"] == 64 * 63 // 2
    assert z["population"] == 4 * 2016 * 1000


def test_M31_bit_width_sets_bits_per_site():
    supported(cfg(bit_width=32))
    assert _population(bit_width=32, injection_mode="icount")["zones"]["registers"]["space"] == 128


def test_M32_injection_modes():
    supported(cfg(injection_mode="icount"))
    supported(cfg(injection_mode="timer"))
    supported(cfg(injection_mode="breakpoint"))
    assert _population(injection_mode="icount")["instants"]["count"] == 1000
    # A golden without hit counts: a static address, and no known population.
    static = _population(injection_mode="breakpoint")["instants"]
    assert static["count"] is None and "per static address" in static["how"]


def _breakpoint_instants(hits, symbols=None, exclusions=(), **plan_cfg):
    from types import SimpleNamespace
    from fim.analysis.sampling_report import campaign_population

    def address(name):
        return (symbols or {})[name]
    camp = SimpleNamespace(
        _target_registers=["a0"], window_hits=hits,
        elf_parser=SimpleNamespace(get_symbol_address=address),
        _get_point_selector=lambda: SimpleNamespace(pc_exclusions=lambda: list(exclusions)))
    pop = campaign_population(camp, {**BASE, "injection_mode": "breakpoint", **plan_cfg})
    assert pop["zones"]["registers"]["population"] == (
        64 * pop["instants"]["count"] if pop["instants"]["count"] else None)
    return pop["instants"]


def test_M32_breakpoint_is_uniform_over_the_counted_executions():
    hits = {0x1000: 1, 0x2000: 99, 0x3000: 900}
    every = _breakpoint_instants(hits)
    assert every["count"] == 1000
    assert "1000 instruction executions" in every["how"] and "static" not in every["how"]
    kept = _breakpoint_instants(hits, exclusions=[(0x2f00, 0x3000)], injection_pc_exclude=["x"])
    assert kept["count"] == 100
    # One address: its hits are the instants, as they are drawn.
    assert _breakpoint_instants(hits, inject_at_addr="0x1ffc", inject_at_offset=4)["count"] == 99
    assert _breakpoint_instants(hits, {"kernel": 0x2000}, inject_at_symbol="kernel")["count"] == 99
    assert _breakpoint_instants(hits, inject_at_addr=0x5000)["count"] == 1
    # The marker is the only PC when it ran, and nothing when it did not.
    assert _breakpoint_instants(hits, {"fim_breakpoint": 0x1000})["count"] == 1
    assert _breakpoint_instants(hits, {"fim_breakpoint": 0x9000})["count"] == 1000


def test_M32_breakpoint_draw_is_weighted_by_hits():
    # The property the description rests on, from the selector itself.
    import logging
    from types import SimpleNamespace
    from fim.campaigns.fault_plan import fault_plan
    from fim.campaigns.injection_point_selector import InjectionPointSelector
    from fim.utils.prng import SeededPRNG
    config = {**BASE, "injection_mode": "breakpoint"}
    selector = InjectionPointSelector(SimpleNamespace(
        config=config, fault_plan=fault_plan(config), logger=logging.getLogger("t"),
        prng=SeededPRNG(seed=1), window_hits={0x1000: 1, 0x2000: 99},
        elf_parser=SimpleNamespace()))
    drawn = [selector.select_address() for _ in range(5000)]
    assert drawn.count(0x1000) / 5000 == pytest.approx(0.01, abs=0.01)


def test_M33_injection_icounts_refused():
    rejected(cfg(injection_icounts=[100, 200]), "fixed list")


@pytest.mark.parametrize("key,val", [("inject_at_addr", 0x80000100),
                                     ("inject_at_symbol", "kernel"),
                                     ("inject_at_instruction", 5000)])
def test_M34_fixed_instants_warned(key, val):
    warned(cfg(**{key: val}), "one fixed instant")


def test_M34_a_named_address_icount_never_reads_is_not_warned_about():
    supported(cfg(injection_mode="icount", inject_at_symbol="kernel"))


def test_M35_pc_exclude_supported():
    supported(cfg(injection_mode="icount", injection_pc_exclude=["0x80000000-0x80000100"]))
    assert any("injection_pc_exclude" in n for n in _population(
        injection_mode="icount", injection_pc_exclude=["x"])["notes"])


def test_M36_multicore():
    supported(cfg(num_cores=2, simulator_backend="gem5-ruby", target_core="random"))
    supported(cfg(num_cores=4, simulator_backend="hardware", target_core=[0, 1]))
    supported(cfg(num_cores=2, simulator_backend="gem5-ruby", target_types=["memory"],
                  fault_target="memory", memory_per_core=True))
    warned(cfg(num_cores=2, injection_mode="breakpoint", target_core="random"),
           "not bit-exact")


# -- M37-M50: execution ----------------------------------------------------

def test_M37_workers_do_not_change_the_stop():
    supported(cfg(num_workers=8))
    # Semantics: test_sampling_runner.py::test_parallel_executor_stops_on_the_index_prefix
    # (1, 3 and 8 workers stop at the same index as the index-ordered prefix).


def test_M38_serial_pty_feeder_supported():
    supported(cfg(serial_pty=True, injection_mode="icount"))


def test_M39_gem5_sequential_and_parallel():
    supported(cfg(simulator_backend="gem5"))
    supported(cfg(simulator_backend="gem5", num_workers=4))
    # Semantics: test_sampling_runner.py::test_gem5_loop_runs_checkpoint_windows.


def test_M40_hardware_supported():
    supported(cfg(simulator_backend="hardware"))


def test_M41_timeouts_are_outcomes_and_wait_in_the_prefix():
    supported(cfg(injection_timeout=5, hang_icount_factor=3))
    supported(cfg(sampling={"outcome": "timeout"}))
    rule = S.SamplingRule(margin=0.2, outcome="timeout", min_injections=4, batch=1, cap=10)
    assert S.evaluate(rule, ["timeout", "masked", "masked", "masked"]).valid == 4


def test_M42_error_rows_leave_the_denominator():
    supported(cfg(continue_on_error=True))
    rule = S.SamplingRule(margin=0.4, min_injections=3, batch=1, cap=5)
    d = S.evaluate(rule, ["sdc", "error", "masked"])
    assert d.valid == 2 and d.excluded == 1


def test_M43_interrupt_closes_on_the_prefix():
    # Semantics: test_sampling_runner.py::test_interrupted_run_closes_on_its_prefix;
    # the runner's save_partial() records stop_reason "interrupted".
    import inspect
    from fim.scripts.run_campaign import CampaignRunner
    assert 'finish("interrupted")' in inspect.getsource(CampaignRunner.save_partial)


def test_M44_restart_draws_the_same_cap(tmp_path):
    # There is no resume: a rerun with the same seed draws the same faultlist,
    # so it runs the same entries and stops at the same index.
    from tests.test_sampling_regression import faultlist_of
    a = faultlist_of(tmp_path / "a", 500, sampling=True)
    b = faultlist_of(tmp_path / "b", 500, sampling=True)
    assert a == b


def test_M45_sampling_does_not_touch_the_golden():
    from fim.core.configuration.schema import BY_KEY, Group
    assert BY_KEY["sampling"].group is Group.INJECTION_PLAN


def test_M46_with_and_without_replacement():
    supported(cfg(sampling_with_replacement=True))
    supported(cfg(sampling_with_replacement=False))
    # With replacement, N does not shrink n (Leveugle at N -> infinity);
    # without, the finite-population form applies.
    assert S.leveugle_sample_size(0.01, population=20000, with_replacement=True) == 9604
    assert S.leveugle_sample_size(0.01, population=20000) == 6489


def test_M47_one_zone_by_size_is_the_simple_estimate():
    from fim.analysis.sampling_report import sampling_report
    rec = {"rule": {"margin": 0.05, "confidence": 0.95, "outcome": "sdc", "interval": "wilson",
                    "strata": "by_size", "min_injections": 1, "batch": 1}, "cap": 10}
    pop = {"zones": {"registers": {"space": 2048}}, "with_replacement": True}
    rep = sampling_report(rec, ["sdc"] * 3 + ["masked"] * 7, pop, ["a0"] * 10)
    assert "stratified" not in rep
    assert rep["estimates"]["sdc"]["estimate"] == 0.3
    assert any("one zone" in n for n in rep["notes"])


def test_M48_hooks_and_M49_checkpoints_supported():
    supported(cfg(hooks={"injection_start": "true"}))
    supported(cfg(checkpoint=True))


def test_M50_results_options_supported():
    supported(cfg(results={"cleanup_injections": True}))


def test_load_config_runs_the_matrix(tmp_path):
    """The checks run when a campaign loads, not only when called."""
    p = tmp_path / "c.yaml"
    p.write_text("benchmark: b\nseed: 1\nnum_injections: 20\nfault_model: single_bit_flip\n"
                 "target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n"
                 "faultlist_csv: f.csv\nsampling: {margin: 0.05, min_injections: 10}\n")
    (tmp_path / "f.csv").write_text("injection_id\n")
    with pytest.raises(ConfigValidationError, match="not drawn at random"):
        load_config(str(p))


def test_M7_target_specific_outcomes_count_in_n():
    # A cache campaign's latent and ECC verdicts are outcomes of the system,
    # not framework rows: they stay in the denominator.
    supported(cfg(sampling={"outcome": "latent_clean"}))
    counts, valid, excluded = S.outcome_counts(
        ["sdc", "latent_clean", "ecc_false_correct", "masked", "unknown"])
    assert (valid, excluded) == (4, 1) and counts["latent_clean"] == 1
