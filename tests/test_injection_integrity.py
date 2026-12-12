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
               exit_status: int = 0, output: str = "OK", stderr: str = "",
               guest_files: bool = False) -> Path:
    """A gem5 stand-in: writes stats.txt and injection_report.json next to
    --injection-report. Like FIMController, the fault lands at the first
    committed instruction at or after the requested one, never before the
    first instruction (1) or the warmup; icount_skew moves it further. The
    report echoes the requested mask (or `mask` when given). A memory fault's
    report is the one hfim-sim-gem5 23.4.0 writes: mem[<address>] and the
    fault_size it was given. With guest_files, hfim-sim-gem5 23.5.0: asked
    with --guest-output, the program's output goes to guest_stdout.txt and
    guest_stderr.txt in the outdir and the console holds only gem5's own
    lines; without, the program writes into gem5's console, as on 23.4.0."""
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
    target = args['fault-target']
    extra = {{}}
    if args['fault-type'] == 'memory':
        target = 'mem[0x%016x]' % int(target or '0', 0)
        if 'fault-size' in args:
            extra['fault_size'] = int(args['fault-size'])
    with open(report, 'w') as fh:
        json.dump(dict(fault_type=args['fault-type'], target=target, **extra,
                       fault_mask=hex(mask), mask_source='explicit',
                       instruction_count=max(int(args['inject-at-instr']), 1,
                                             int(args.get('warmup-instr', 0))) + {icount_skew},
                       original_value='0x0', faulty_value=hex(mask)), fh)
if {guest_files!r} and '--guest-output' in sys.argv:
    out = args.get('outdir') or os.path.dirname(report or '') or '.'
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, 'guest_stdout.txt'), 'w') as fh:
        fh.write({output!r} + '\\n')
    with open(os.path.join(out, 'guest_stderr.txt'), 'w') as fh:
        fh.write({stderr!r})
    print('gem5 Simulator System.  command line: gem5.opt ' + ' '.join(sys.argv[1:]))
else:
    print({output!r})
    sys.stderr.write({stderr!r})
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
              icounts=(100, 200), extra=None, **fake):
    binary = _fake_gem5(tmp_path, **fake)
    if fake.get("guest_files"):
        # The package declares the files and their option (manifest
        # guest_output), as hfim-sim-gem5 23.5.0 does.
        from fim.core import gem5_launch
        monkeypatch.setattr(gem5_launch, "_guest_output", lambda simulator: {
            "guest_output_option": "--guest-output",
            "guest_output_files": ("guest_stdout.txt", "guest_stderr.txt")})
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
        **(extra or {}),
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
    names = {"register": ("x10", "x11"), "cache_l1d": ("l1d", "l1d")}.get(
        fault_target, (fault_target, fault_target))
    campaign.faultlist = [
        FaultSpec(index=i, instruction_count=icounts[i],
                  target_type=fault_target, target_name=names[i], bit_position=i + 1)
        for i in range(2)
    ]
    return campaign, path


def _classify(path, campaign, results, golden_streams=None):
    """golden_streams: a golden of a package that writes the guest's
    files records their bytes (run_golden), so a run that has them is
    compared with them."""
    runner = CampaignRunner(str(path))
    runner.campaign = campaign
    runner.classifier = OutcomeClassifier(golden_output="OK", golden_streams=golden_streams)
    runner._apply_classification(results)
    return [r.outcome for r in results]


SIMS = pytest.mark.parametrize("guest_files", [False, True],
                               ids=["console-sim", "guest-file-sim"])


@SIMS
@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("exit_status", [0, 127], ids=["clean-exit", "teardown-noise"])
def test_a_fault_at_another_instruction_is_rejected(tmp_path, monkeypatch,
                                                    workers, exit_status, guest_files):
    """A63-10: report instruction_count = requested + 1. Serial and worker
    paths, with and without the gem5 teardown exit, all reject the row."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               icount_skew=1, exit_status=exit_status,
                               guest_files=guest_files)
    results = campaign._run_gem5_campaign()
    assert [r.injection_id for r in results] == [1, 2]
    for r in results:
        assert "instruction_count" in (r.error_message or "")
    assert _classify(path, campaign, results) == ["infrastructure_failure"] * 2


@SIMS
@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_a_fault_with_another_mask_is_rejected(tmp_path, monkeypatch, workers, guest_files):
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers, mask=0x40,
                               guest_files=guest_files)
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["infrastructure_failure"] * 2


@SIMS
@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("exit_status", [0, 127], ids=["clean-exit", "teardown-noise"])
def test_an_agreeing_report_is_a_fault_outcome(tmp_path, monkeypatch,
                                               workers, exit_status, guest_files):
    """The control: the same runs with an agreeing report classify as masked
    (the teardown exit of a completed run is not a crash)."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               exit_status=exit_status, guest_files=guest_files)
    results = campaign._run_gem5_campaign()
    golden_streams = None
    if guest_files:
        assert [r.uart_output for r in results] == ["OK\n"] * 2
        golden_streams = (b"OK\n", b"")
    assert _classify(path, campaign, results, golden_streams) == ["masked"] * 2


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


# -- round 2 ---------------------------------------------------------------


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("target", ["rob", "dram"])
def test_the_instant_is_checked_without_a_mask(tmp_path, monkeypatch, workers, target):
    """A target the faultlist hands no mask (the injector draws the bits)
    still names the instant; a fault at another instant is rejected."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               fault_target=target, icount_skew=1)
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["infrastructure_failure"] * 2


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_a_warmup_that_delays_the_fault_is_rejected(tmp_path, monkeypatch, workers):
    """Requests before the warmup land at the warmup instead (FIMController
    gates on it), for a masked and an unmasked target alike."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               fault_target="dram", icounts=(11, 12),
                               extra={"warmup_instructions": 20})
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["infrastructure_failure"] * 2


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_instant_zero_is_checked(tmp_path, monkeypatch, workers):
    """Instant 0 is a request, not a missing one: no fault can land before
    the first instruction, so the report says another instant."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               icounts=(0, 5))
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["infrastructure_failure", "masked"]


def test_a_report_that_states_no_instant_or_mask_is_rejected():
    from fim.core.gem5_controller import FaultSpec as Gem5Fault
    from fim.core.injection_integrity import report_rejection
    fault = Gem5Fault(target_type="register", target_name="x10",
                      fault_model="bit_flip", fault_mask=0x8, instruction_count=10)
    assert report_rejection(fault, {"fault_mask": "0x8", "instruction_count": 10}) is None
    assert report_rejection(fault, {"fault_mask": "0x8"})
    assert report_rejection(fault, {"instruction_count": 10})
    assert report_rejection(fault, {"fault_mask": "bogus", "instruction_count": 10})


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_the_campaign_return_never_shows_a_device_verdict_on_a_rejected_row(
        tmp_path, monkeypatch, workers):
    """Campaign.run() returns rows before CampaignRunner classifies them.
    The ECC producer's detected verdict must not appear on a rejected row
    there either; its device columns stay recorded."""
    campaign, _ = _campaign(tmp_path, monkeypatch, workers=workers,
                            fault_target="cache_l1d", icount_skew=1,
                            stderr="FIM-ECC detected bits=2 addr=0x80\n")
    results = campaign._run_gem5_campaign()
    assert [r.outcome for r in results] == ["infrastructure_failure"] * 2
    assert [r.cache_ecc_detected_bits for r in results] == [2, 2]
    from fim.analysis.classifier import OutcomeClassifier as C
    assert C(golden_output="OK").get_statistics(results)["valid_total"] == 0


def _infra_row(rejected: bool):
    from fim.campaigns.base_campaign import InjectionResult
    from fim.core.injection_integrity import settle
    r = InjectionResult(1, 10, "cache_l1d", "l1d", 0, 1, 0)
    r.uart_output, r.exit_code = "OK", 0
    if rejected:
        settle(r, "infrastructure failure: injection rejected: test")
    else:
        r.outcome = "infrastructure_failure"
        r.error_message = "infrastructure failure: no injection_report.json"
    return r


@pytest.mark.parametrize("rejected", [True, False], ids=["rejected", "infra"])
@pytest.mark.parametrize("evidence", [
    {"cache_ecc_engaged": True, "cache_ecc_detected_bits": 2},
    {"cache_ecc_engaged": True, "cache_evicted_unread": True},
    {"cache_ecc_engaged": True, "ecc_false_correct": True},
    {"tag_fault_engaged": True, "tag_verdict_snapshot": "tag_false_hit"},
    {"endurance_failed": True},
], ids=["ecc-due", "ecc-evicted-unread", "ecc-false-correct", "tag-parity",
        "endurance"])
def test_every_override_hook_leaves_an_infrastructure_row_alone(evidence, rejected):
    """The hooks themselves, called directly (as before classification),
    cannot turn an infrastructure failure into a fault outcome."""
    from fim.analysis import classifier
    hooks = [classifier.override_outcome_for_endurance,
             classifier.override_outcome_for_cache_ecc,
             classifier.override_outcome_for_tag_parity,
             classifier.apply_outcome_overrides]
    for hook in hooks:
        r = _infra_row(rejected)
        for k, v in evidence.items():
            setattr(r, k, v)
        hook(r)
        assert r.outcome == "infrastructure_failure", hook.__name__


def test_the_producers_leave_an_infrastructure_row_alone(tmp_path):
    from fim.core.gem5_producers import populate_result_from_m5out
    (tmp_path / "gem5_stderr.log").write_text("FIM-ECC detected bits=2 addr=0x80\n")
    r = _infra_row(True)
    populate_result_from_m5out(r, str(tmp_path), fault_target="cache_l1d",
                               mem_backend="gem5_builtin")
    assert r.outcome == "infrastructure_failure"
    assert r.cache_ecc_detected_bits == 2


@pytest.mark.parametrize("timed_out,output,completed", [
    (True, "OK", False), (False, "PANIC", True), (False, "OK", False)],
    ids=["timeout", "crash-pattern", "incomplete"])
def test_single_row_classify_gives_a_rejection_infrastructure_failure(
        timed_out, output, completed):
    """OutcomeClassifier.classify, the single-row API, applies the same
    rule: a rejected injection is infrastructure_failure whatever the run
    did afterwards."""
    from fim.core.injection_integrity import REJECTION_PREFIX
    clf = OutcomeClassifier(golden_output="OK", crash_patterns=["PANIC"])
    msg = f"{REJECTION_PREFIX}: injection_report instruction_count 11 disagrees"
    assert clf.classify(timed_out, False, output, msg, 0,
                        completed=completed).value == "infrastructure_failure"


def test_batch_reads_the_rejection_from_the_message_too(tmp_path, monkeypatch):
    """A row whose message carries the rejection but not the flag (a row
    built from a CSV, say) is still a rejection, timeout or not."""
    from fim.campaigns.base_campaign import InjectionResult
    from fim.core.injection_integrity import report_rejection
    from fim.core.gem5_controller import FaultSpec as Gem5Fault
    r = InjectionResult(1, 10, "cache_l1d", "l1d", 0, 1, 0)
    r.timed_out = True
    r.error_message = report_rejection(
        Gem5Fault(target_type="cache", target_name="l1d", fault_model="bit_flip",
                  fault_mask=1, instruction_count=10),
        {"fault_mask": "0x1", "instruction_count": 11})
    r.cache_ecc_engaged, r.cache_ecc_detected_bits = True, 2
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({"benchmark": "t", "simulator_backend": "gem5",
                                    "fault_target": "cache_l1d", "seed": 1,
                                    "fault_model": "single_bit_flip",
                                    "num_injections": 1, "timeout": 5}))
    runner = CampaignRunner(str(path))
    runner.classifier = OutcomeClassifier(golden_output="OK")
    runner._apply_classification([r])
    assert r.outcome == "infrastructure_failure"


# -- round 3 ---------------------------------------------------------------


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_an_explicit_instant_zero_is_kept_on_a_memory_row(tmp_path, monkeypatch, workers):
    """inject_at_instruction is the fallback for a row that names no instant.
    A memory row that names 0 keeps 0 on every path, so serial and parallel
    reach the same verdict (no fault lands before the first instruction)."""
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               fault_target="memory", icounts=(0, 5),
                               extra={"inject_at_instruction": 7,
                                      "memory_access_size": 1,
                                      "target_types": ["memory"],
                                      "memory_start": 0x80001000,
                                      "memory_end": 0x80002000})
    for fs, addr in zip(campaign.faultlist, ("0x80001000", "0x80001001")):
        fs.target_name = addr
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["infrastructure_failure", "masked"]
    assert "disagrees with the faultlist instruction_count 0" in results[0].error_message


@pytest.mark.parametrize("stage", ["register", "memory", "cache", "ultra"])
def test_only_a_missing_instant_takes_inject_at_instruction(tmp_path, monkeypatch, stage):
    """The four gem5 staging calls: None (no instant given) takes the
    configured inject_at_instruction, an explicit 0 stays 0."""
    campaign, _ = _campaign(tmp_path, monkeypatch, workers=1,
                            extra={"inject_at_instruction": 7})
    sim = campaign._sim_controller

    def staged(given):
        if stage == "register":
            sim.inject_register_fault("x10", 1, instruction_count=given)
        elif stage == "memory":
            sim.inject_memory_fault(0x1000, 1, size=1, instruction_count=given)
        elif stage == "cache":
            sim.inject_cache_fault("l1d", {"fault_mask": 1, "instruction_count": given})
        else:
            sim.inject_ultra_fault("rob", {"instruction_count": given})
        return sim.pending_fault.instruction_count

    assert staged(None) == 7
    assert staged(0) == 0
    assert staged(5) == 5


def test_a_replay_with_a_repeated_injection_id_is_refused(tmp_path):
    """Two replay rows with one injection_id would share a worker result and
    an injection_NNNN directory, so one row's run would be recorded on the
    other. The load refuses them, whatever sampling_with_replacement says."""
    from fim.campaigns.base_campaign import CampaignSetupError
    from tests.test_sampling_with_replacement import (
        _campaign as _replay_campaign, _csv_row, _write_faultlist)
    rows = [_csv_row(1, target_name="x10", bit_position=0, instruction_count=10),
            _csv_row(1, target_name="x11", bit_position=1, instruction_count=11)]
    path = _write_faultlist(tmp_path / "faults.csv", rows)
    for replacement in (False, True):
        campaign = _replay_campaign(
            {"sampling_with_replacement": replacement, "faultlist_csv": path},
            points=iter(()), targets=iter(()))
        with pytest.raises(CampaignSetupError, match="injection_id 1 .*2 rows"):
            campaign._load_faultlist_from_csv(path)
