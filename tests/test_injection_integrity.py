# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The injection integrity verdict: a run whose report says the fault went in
at another instruction, or with another mask, than the faultlist asked for
measured a different fault. Its row is an infrastructure failure on every
path (serial, parallel workers, a run with gem5 teardown noise), and no
outcome override (cache ECC, tag parity, endurance) turns it back into a
fault outcome.

The gem5 binary is a stand-in script that answers the real command line the
controller builds; everything above it (GEM5Controller, the simulator
controller, the campaign's gem5 loop with and without workers, the campaign
runner's classification) is the real code.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml

from fim.analysis.classifier import OutcomeClassifier, outcome_statistics
from fim.campaigns.base_campaign import BaseCampaign, FaultSpec
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.scripts.run_campaign import CampaignRunner


def _fake_gem5(tmp_path: Path, *, icount_skew: int = 0, mask=None,
               exit_status: int = 0, output: str = "OK") -> Path:
    """A gem5 stand-in: writes stats.txt and injection_report.json next to
    --injection-report, echoing the requested instant plus icount_skew and
    the requested mask (or `mask` when given)."""
    script = tmp_path / "gem5.opt"
    script.write_text(f"""#!{sys.executable}
import json, os, sys
args = dict(a[2:].split('=', 1) for a in sys.argv[1:] if a.startswith('--') and '=' in a)
report = args.get('injection-report')
if report:
    out = os.path.dirname(report)
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'stats.txt'), 'w') as fh:
        fh.write('simInsts 20\\n')
    mask = {mask!r}
    if mask is None:
        mask = int(args['fault-mask'])
    with open(report, 'w') as fh:
        json.dump(dict(fault_type=args['fault-type'], target=args['fault-target'],
                       fault_mask=hex(mask), mask_source='explicit',
                       instruction_count=int(args['inject-at-instr']) + {icount_skew},
                       original_value='0x0', faulty_value=hex(mask)), fh)
print({output!r})
sys.exit({exit_status})
""")
    script.chmod(0o755)
    return script


class _Campaign(BaseCampaign):
    def inject_fault(self, target, model):
        return (0, 0, 0)

    def _select_injection_target(self):
        return ("register", "x10")


def _campaign(tmp_path, monkeypatch, *, workers: int, fault_target="register",
              **fake):
    binary = _fake_gem5(tmp_path, **fake)
    configs = tmp_path / "configs"
    configs.mkdir()
    for name in ("fim_golden.py", "fim_inject.py"):
        (configs / name).write_text("")
    (tmp_path / "fake.elf").write_text("")
    config = {
        "benchmark": "test", "simulator_backend": "gem5",
        "fault_target": fault_target, "fault_model": "single_bit_flip",
        "seed": 42, "num_injections": 2, "num_workers": workers,
        "output_dir": str(tmp_path / "out"), "timeout": 30,
        "continue_on_error": False,
        "elf_path": str(tmp_path / "fake.elf"),
        "gem5_binary": str(binary),
        "inject_config": str(configs / "fim_inject.py"),
        "golden_config": str(configs / "fim_golden.py"),
    }
    if fault_target == "register":
        config.update(target_types=["register"], target_registers=["x10", "x11"])
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump(config))
    campaign = _Campaign(str(path))
    monkeypatch.setattr(campaign, "_golden_dir", lambda: str(tmp_path))
    monkeypatch.delenv("FIM_GEM5_IMAGE", raising=False)
    campaign._shared_output_dir = str(tmp_path / "out")
    campaign._create_output_directory()
    sim = Gem5SimulatorController()
    sim.setup({**config, "output_dir": campaign.output_dir})
    campaign._sim_controller = sim
    names = ("x10", "x11") if fault_target == "register" else ("l1d", "l1d")
    campaign.faultlist = [
        FaultSpec(index=i, instruction_count=100 * (i + 1),
                  target_type=fault_target, target_name=names[i], bit_position=i + 1)
        for i in range(2)
    ]
    return campaign, path


def _classify(path, campaign, results):
    runner = CampaignRunner(str(path))
    runner.campaign = campaign
    runner.classifier = OutcomeClassifier(golden_output="OK")
    runner._apply_classification(results)
    return [r.outcome for r in results]


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("exit_status", [0, 127], ids=["clean-exit", "teardown-noise"])
def test_a_fault_at_another_instruction_is_rejected(tmp_path, monkeypatch,
                                                    workers, exit_status):
    """A63-10: report instruction_count = requested + 1. Serial and worker
    paths, with and without the gem5 teardown exit, all reject the row."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               icount_skew=1, exit_status=exit_status)
    results = campaign._run_gem5_campaign()
    assert [r.injection_id for r in results] == [1, 2]
    for r in results:
        assert "instruction_count" in (r.error_message or "")
    assert _classify(path, campaign, results) == ["infrastructure_failure"] * 2


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_a_fault_with_another_mask_is_rejected(tmp_path, monkeypatch, workers):
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers, mask=0x40)
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["infrastructure_failure"] * 2


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("exit_status", [0, 127], ids=["clean-exit", "teardown-noise"])
def test_an_agreeing_report_is_a_fault_outcome(tmp_path, monkeypatch,
                                               workers, exit_status):
    """The control: the same runs with an agreeing report classify as masked
    (the teardown exit of a completed run is not a crash)."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               exit_status=exit_status)
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["masked"] * 2


@pytest.mark.parametrize("evidence", [
    {"cache_ecc_engaged": True, "cache_ecc_detected_bits": 2},
    {"cache_ecc_engaged": True, "cache_evicted_unread": True},
    {"cache_ecc_engaged": True, "ecc_false_correct": True},
    {"tag_fault_engaged": True, "tag_verdict_snapshot": "tag_false_hit"},
    {"endurance_failed": True},
], ids=["ecc-due", "ecc-evicted-unread", "ecc-false-correct", "tag-parity",
        "endurance"])
def test_no_override_turns_a_rejected_row_into_a_fault_outcome(
        tmp_path, monkeypatch, evidence):
    """A63-36: device evidence on a rejected cache row (here a SECDED double
    error, an unread eviction, a false correction, a tag verdict, a worn
    cell) must not launder it into a valid outcome or the rate
    denominator."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=1,
                               fault_target="cache_l1d", icount_skew=1)
    results = campaign._run_gem5_campaign()
    for r in results:
        for key, value in evidence.items():
            setattr(r, key, value)
    outcomes = _classify(path, campaign, results)
    assert outcomes == ["infrastructure_failure"] * 2
    assert outcome_statistics(outcomes)["valid_total"] == 0
