# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What an RTL campaign reports beyond its outcomes: the fixed-n intervals
and the rates rescaled to every chosen bit (results.txt), the cycle, the
instructions from fim_init and the state at the end of a masked row
(injections.csv), faultlist_qemu.csv and its placement by instret, and the
stuck-at draw."""
import csv
import json

import pytest

from fim.analysis import rtl_report
from fim.analysis.sampling import wilson_interval
from fim.campaigns.base_campaign import FaultSpec, InjectionResult
from fim.core import rtl_plan
from fim.utils.prng import SeededPRNG

GPR = "x_cpu_top.x_aq_top_0.x_aq_core.x_aq_idu_top.x_aq_idu_id_gpr.x_aq_idu_id_gpr_gated_reg_{}.reg_dout"


def _targets(tmp_path, bits=50, chosen_bits=100):
    data = {"chosen": ["a", "b"], "chosen_bits": chosen_bits, "bits": bits, "window": [10, 99],
            "targets": [{"name": "a", "width": 50, "kind": "flop"},
                        {"name": GPR.format(5), "width": 64, "kind": "flop", "arch_reg": "x5"},
                        {"name": GPR.format(6), "width": 64, "kind": "flop", "arch_reg": "x6"}]}
    (tmp_path / "rtl_targets.json").write_text(json.dumps(data))


def _rows(outcomes):
    return [{"injection_id": i + 1, "outcome": o} for i, o in enumerate(outcomes)]


def test_the_section_rescales_a_pruned_draw_to_every_chosen_bit(tmp_path):
    _targets(tmp_path, bits=985, chosen_bits=1802)
    text = rtl_report.section(str(tmp_path), _rows(["masked"] * 174 + ["sdc"] * 11
                                                  + ["crash"] * 11 + ["timeout"] * 4))
    assert "Bits chosen:     1802" in text and "Bits drawn from: 985 (817 pruned" in text
    line = next(l for l in text.splitlines() if l.strip().startswith("sdc"))
    ci = wilson_interval(11, 200)
    s = 985 / 1802
    assert line.split()[1:] == ["11"] + [f"{v:.5f}" for v in (ci.estimate, ci.lower, ci.upper,
                                                              ci.estimate * s, ci.lower * s,
                                                              ci.upper * s)]
    masked = next(l for l in text.splitlines() if l.strip().startswith("masked")).split()
    assert float(masked[5]) == pytest.approx(1 - 26 / 200 * s, abs=1e-5)
    assert float(masked[6]) < float(masked[5]) < float(masked[7])


def test_no_event_gets_the_rule_of_three_and_no_pruning_no_rescale(tmp_path):
    _targets(tmp_path, bits=100, chosen_bits=100)
    text = rtl_report.section(str(tmp_path), _rows(["masked"] * 99 + ["infrastructure_failure"]))
    assert "Valid injections: 99 (+1 framework rows excluded)" in text
    assert "rescaled" not in text
    sdc = next(l for l in text.splitlines() if l.strip().startswith("sdc"))
    assert "rule of three: <= 0.03026)" in sdc


def test_a_replay_has_no_population(tmp_path):
    text = rtl_report.section(str(tmp_path), _rows(["masked", "sdc"]))
    assert "a replayed faultlist" in text and "Bits chosen" not in text


def test_the_section_states_the_measured_mhcr(tmp_path):
    mhcr = {"reset": "0x108", "changes": [[1084, "0x179"]], "fim_init": "0x179", "end": "0x179",
            "de_window": "off"}
    warning = rtl_plan.dcache_warning({"mhcr": mhcr})
    data = {"chosen": ["a"], "chosen_bits": 100, "bits": 100, "window": [10, 99], "mhcr": mhcr,
            "warning": warning, "targets": [{"name": "a", "width": 100, "kind": "flop"}]}
    (tmp_path / "rtl_targets.json").write_text(json.dumps(data))
    text = rtl_report.section(str(tmp_path), _rows(["masked"] * 3))
    assert ("  MHCR:            0x179 at fim_init and at the end, the D-cache off over the "
            "injection window (1 change from reset), measured by the golden") in text
    assert f"  Warning:         {warning}" in text and "MHCR 0x179" in warning
    # PicoRV32 or a package without the MHCR trace: no MHCR line.
    _targets(tmp_path)
    assert "MHCR" not in rtl_report.section(str(tmp_path), _rows(["masked"] * 3))


def test_the_section_lists_the_rows_with_an_incomplete_result(tmp_path):
    _targets(tmp_path)
    ev = tmp_path / "rtl_evidence"
    ev.mkdir()
    for i in (1, 2, 3):
        flag = {"observed_incomplete": "the observed bytes miss 1 store"} if i != 2 else {}
        (ev / f"injection_{i:04d}.json").write_text(json.dumps(dict({"version": 1}, **flag)))
    text = rtl_report.section(str(tmp_path), _rows(["masked", "sdc", "masked"]))
    assert ("  Warning:         2 rows with an incomplete result (stores pending at the end the "
            "testbench could not apply, or on rocket4 a line of observed bytes on its way to the "
            "DRAM, observed_pending): injection 1, 3; each keeps its class")\
        in text
    assert rtl_report.incomplete_rows(str(tmp_path / "none")) == []


def test_masked_split_by_state_at_end(tmp_path):
    rows = []
    for i, (outcome, equal) in enumerate([("masked", True), ("masked", False), ("masked", None),
                                          ("sdc", False)]):
        r = InjectionResult(i + 1, 5, "register", "a", 0, 1, 0)
        r.outcome, r.state_equal_at_end = outcome, equal
        rows.append(r)
    assert [r.to_dict()["masked_state"] for r in rows] == ["state_equal", "latent", "", ""]
    text = rtl_report.section(str(tmp_path), rows)
    assert "1 state equal to the golden's, 1 latent (some state differs), 1 not said" in text
    # A package before hfim-sim-rtl 0.5.0 says nothing: no split.
    for r in rows:
        r.state_equal_at_end = None
    assert "Masked by state" not in rtl_report.section(str(tmp_path), rows)


def test_the_rtl_columns_are_blank_elsewhere():
    d = InjectionResult(1, 100, "register", "x5", 0, 1, 0).to_dict()
    assert (d["cycle"], d["instret"], d["masked_state"]) == ("", "", "")
    from fim.analysis.consolidate import prune_empty_columns
    assert {"cycle", "instret", "masked_state"}.isdisjoint(prune_empty_columns(list(d), [d]))


def test_faultlist_qemu_has_the_architectural_rows_placed_by_instret(tmp_path):
    """A flop row on a GPR's flip-flops, a register row (xN) and a memory
    row (the address and its bits) run on QEMU; a flop row on another
    element, or a row with no instret, does not."""
    _targets(tmp_path)
    rows = []
    for i, (kind, name, instret, bits) in enumerate([
            ("flop", GPR.format(5), 120, None), ("flop", "a", 3, None),
            ("flop", GPR.format(5), None, None), ("register", "x6", 9, None),
            ("memory", "0x80000250", 40, [3, 17])]):
        r = InjectionResult(i + 1, 1000 + i, kind, name, 0, 1, bits[0] if bits else 7,
                            bit_positions=bits)
        r.cycle, r.instret, r.outcome = 1000 + i, instret, "masked"
        rows.append(r)
    path = rtl_report.write_qemu_faultlist(str(tmp_path), rows)
    got = list(csv.DictReader(open(path)))
    assert got == [{"injection_id": "1", "instruction_count": "", "instret": "120",
                    "target_type": "register", "target_name": "x5", "bit_position": "7",
                    "bit_positions": "", "rtl_cycle": "1000", "rtl_target": GPR.format(5)},
                   {"injection_id": "4", "instruction_count": "", "instret": "9",
                    "target_type": "register", "target_name": "x6", "bit_position": "7",
                    "bit_positions": "", "rtl_cycle": "1003", "rtl_target": GPR.format(6)},
                   {"injection_id": "5", "instruction_count": "", "instret": "40",
                    "target_type": "memory", "target_name": "0x80000250", "bit_position": "3",
                    "bit_positions": "3;17", "rtl_cycle": "1004", "rtl_target": ""}]
    spec = FaultSpec.from_csv_row(got[0])
    assert (spec.instruction_count, spec.instret, spec.target_name) == (None, 120, "x5")
    assert FaultSpec.from_csv_row(got[2], 32).bit_positions == [3, 17]
    assert rtl_report.write_qemu_faultlist(str(tmp_path), rows[1:3]) is None


def _builder(tmp_path, backend, fim_init=7391):
    from fim.campaigns.faultlist_builder import FaultlistBuilder

    class Campaign:
        config = {"simulator_backend": backend, "target_types": ["register"],
                  "target_registers": ["x5"], "arch": "riscv64"}
        fim_init_icount = fim_init
        output_dir = str(tmp_path)
        logger = __import__("logging").getLogger("t")
    return FaultlistBuilder(Campaign(), lambda: 0, lambda: ("register", "x5"), lambda t: None)


def test_a_row_by_instret_lands_after_fim_init(tmp_path):
    path = tmp_path / "f.csv"
    path.write_text("injection_id,instruction_count,instret,target_type,target_name,bit_position\n"
                    "1,,120,register,x5,7\n2,9000,,register,x5,3\n")
    faults = _builder(tmp_path, "qemu").load_from_csv(str(path))
    assert [f.instruction_count for f in faults] == [7391 + 120, 9000]
    from fim.campaigns.base_campaign import CampaignSetupError
    with pytest.raises(CampaignSetupError, match="places a fault by its clock cycle"):
        _builder(tmp_path, "rtl").load_from_csv(str(path))


def test_a_stuck_at_draws_its_bit_only_from_the_window_start():
    targets = [rtl_plan.Target("flag", 1), rtl_plan.Target("reg_pc", 32)]
    stuck = rtl_plan.draw(SeededPRNG(seed=3), 50, targets, (63, 850), permanent=True)
    assert {c for _, _, c in stuck} == {63}
    # One PRNG draw per fault (the bit): the next draw is the 51st number.
    prng = SeededPRNG(seed=3)
    bits = [prng.randint(0, 32) for _ in range(50)]
    assert [b if b < 1 else b - 1 for b in bits] == [b for _, b, _ in stuck]
    flips = rtl_plan.draw(SeededPRNG(seed=3), 50, targets, (63, 850))
    assert len({c for _, _, c in flips}) > 1


def test_sampling_is_refused_with_its_real_reason():
    with pytest.raises(rtl_plan.PlanRefused, match="adaptive stop") as e:
        rtl_plan.check_config({"simulator": "hfim-sim-rtl@0.4.1", "simulator_backend": "rtl",
                               "observable_outputs": {"variables": [{"name": "result"}]},
                               "sampling": {"margin": 0.05}})
    assert "STATISTICAL SAMPLING" in str(e.value) and "no seeded draw" not in str(e.value)


def test_a_permanent_stuck_at_loads_on_rtl_and_not_on_qemu():
    from fim.utils.config import ConfigValidationError, validate_config
    rtl = {"simulator_backend": "rtl", "fault_model": "stuck_at_1", "fault_persistence": "permanent",
           "benchmark": "sum", "num_injections": 1, "seed": 1, "target_types": ["register"],
           "target_registers": ["x5"], "timeout": 10}
    try:
        validate_config(dict(rtl))
    except ConfigValidationError as e:
        assert "permanent" not in str(e), e
    with pytest.raises(ConfigValidationError, match="the QEMU backend writes the fault once"):
        validate_config(dict(rtl, simulator_backend="qemu"))
