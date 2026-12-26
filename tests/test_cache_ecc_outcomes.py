# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What a campaign row says when cache or DRAM ECC saw the fault.

A read the ECC cannot correct gets an error response, and gem5 aborts on
it (the assertion text below is the one gem5 prints). The row is then
`detected`: in syscall emulation, on a full-system platform, serial and
in parallel workers. Any other failure of the simulator stays an
infrastructure failure.

gem5 is the stand-in script of test_injection_integrity; the controller,
the campaign loop and the classification are the real code.
"""

from __future__ import annotations


from pathlib import Path

import pytest

from fim.analysis.classifier import OutcomeClassifier, apply_outcome_overrides
from fim.core.gem5_producers import populate_result_from_m5out
from tests.test_gem5_d1_single_run import _run
from tests.test_injection_integrity import _campaign, _classify

_INFO = "src/mem/cache/base.cc:3072: info: "
SECDED = _INFO + "FIM-ECC detected bits=2 offset=0 mask=0x03\n"
CHECK_BITS = _INFO + "FIM-ECC false_due offset=0 check_mask=0x03\n"
PARITY = _INFO + "FIM-ECC parity_detected bits=1 offset=0 mask=0x01\n"
PARITY_CHECK = _INFO + "FIM-ECC parity_check_false_due offset=0 mask=0x01\n"
DETECTIONS = [(SECDED, 2), (CHECK_BITS, 2), (PARITY, 1), (PARITY_CHECK, 1)]
detections = pytest.mark.parametrize("verdict,bits", DETECTIONS, ids=[
    "secded", "check-bits", "parity", "parity-check-bit"])

ABORT = ("gem5.opt: src/mem/packet.hh:788: void gem5::Packet::setBadAddress(): "
         "Assertion `isResponse()' failed.\n"
         "Program aborted at tick 208288000\n--- BEGIN LIBC BACKTRACE ---\n")
OTHER_ABORT = ("gem5.opt: src/cpu/o3/commit.cc:1100: Assertion `x' failed.\n"
               "Program aborted at tick 208288000\n--- BEGIN LIBC BACKTRACE ---\n")
STOP = "FIM_SIMULATOR_STOP_V1 unmodeled_data_response\n"


def _row(run, tmp_path, stderr):
    """The row of a controller run, classified as a campaign classifies it."""
    from fim.campaigns.base_campaign import InjectionResult
    from fim.core.injection_integrity import settle
    out = tmp_path / "injection_0001"
    (out / "gem5_stderr.log").write_text(stderr)
    r = InjectionResult(1, 10, "cache_l1d", "l1d", 0, 1, 0)
    r.uart_output, r.exit_code = run.output, run.exit_code
    r.timed_out, r.crashed, r.completed = run.timed_out, run.crashed, run.completed
    r.error_message, r.simulator_abort = run.error_message, run.simulator_abort
    settle(r, run.rejected)
    populate_result_from_m5out(r, str(out), fault_target="cache_l1d")
    OutcomeClassifier(golden_output="done\n").classify_batch([r])
    apply_outcome_overrides(r)
    return r


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
@detections
def test_an_uncorrectable_read_is_detected_in_a_campaign(
        tmp_path, monkeypatch, workers, verdict, bits):
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers,
                               fault_target="cache_l1d", exit_status=134,
                               stderr=verdict + ABORT)
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["detected"] * 2
    for r in results:
        row = r.to_dict()
        assert row["cache_ecc_engaged"] == "True"
        assert row["cache_ecc_corrected"] == "False"
        assert row["cache_ecc_detected_bits"] == bits


@pytest.mark.parametrize("single_run", [True, False], ids=["single-run", "platform"])
@pytest.mark.parametrize("returncode", [134, -6], ids=["container", "native"])
@detections
def test_an_uncorrectable_read_is_detected_on_a_platform(
        tmp_path, single_run, returncode, verdict, bits):
    run = _run(tmp_path, "", stderr=verdict + ABORT, returncode=returncode,
               platform="d1", single_run=single_run)
    assert run.crashed and not run.completed
    assert "infrastructure failure" not in run.error_message
    row = _row(run, tmp_path, verdict + ABORT)
    assert row.outcome == "detected"
    assert row.cache_ecc_detected_bits == bits


@pytest.mark.parametrize("stop,returncode", [
    ("src/cpu/simple/timing.cc:953: panic: panic condition pkt->isError() occurred: "
     "Data access ([0x80:0x87] D=0) failed: ReadResp\n", 134),
    ("src/cpu/simple/timing.cc:828: panic: panic condition pkt && pkt->isError() occurred: "
     "Instruction fetch ([0x80:0x83] IF) failed: ReadResp\n", 134),
    ("src/cpu/minor/execute.cc:411: fatal: Received error response packet for inst: 0/1.1\n", 1),
    ("gem5.opt: src/mem/cache/cache.cc:823: virtual void gem5::Cache::serviceMSHRTargets(): "
     "Assertion `!is_error' failed.\n", 134),
    (STOP, 86),
], ids=["data", "fetch", "minor", "next-cache", "model-stop"])
def test_every_way_gem5_stops_on_an_error_response(tmp_path, stop, returncode):
    run = _run(tmp_path, "", stderr=SECDED + stop, returncode=returncode, platform="d1")
    assert _row(run, tmp_path, SECDED + stop).outcome == "detected"


@pytest.mark.parametrize("stderr,returncode", [
    (SECDED + OTHER_ABORT, 134),               # another assertion
    (SECDED + OTHER_ABORT + ABORT, 134),       # another assertion came first
    (ABORT + SECDED, 134),                     # the stop came before the verdict
    (ABORT, 134),                              # no verdict at all
    (_INFO + "FIM-ECC corrected bits=1 offset=0 mask=0x01\n" + ABORT, 134),
    (_INFO + "FIM-ECC parity_silent bits=2 offset=0 mask=0x03\n" + ABORT, 134),
    (STOP, 86),
    (SECDED + STOP, 134),                      # a stop record with another status
    (SECDED + "Program aborted at tick 1\n--- BEGIN LIBC BACKTRACE ---\n", 134),
], ids=["other", "other-first", "before", "none", "corrected", "parity-silent",
        "model-stop", "wrong-status", "no-reason"])
def test_another_simulator_failure_stays_an_infrastructure_failure(tmp_path, stderr, returncode):
    run = _run(tmp_path, "", stderr=stderr, returncode=returncode, platform="d1")
    assert run.error_message.startswith("infrastructure failure")
    assert _row(run, tmp_path, stderr).outcome == "infrastructure_failure"


@pytest.mark.parametrize("stdout,dump,returncode,outcome", [
    ("FIM_EXIT_CAUSE: fim_exit\n", {"fim_exit_a0": 0}, 0, "detected"),
    ("FIM_EXIT_CAUSE: fim_exit\n", {"fim_exit_a0": 7}, 0, "detected"),
    ("FIM_EXIT_CAUSE: max_insts\n", None, 0, "detected"),
    ("FIM_EXIT_CAUSE: fim_exit\n", {}, 0, "detected"),
    ("", None, 0, "detected"),
    ("", None, 139, "infrastructure_failure"),   # gem5 died, and not of the detection
], ids=["clean", "crash-code", "hang", "no-exit-code", "no-end", "segfault"])
def test_a_detection_stands_however_the_run_ended(tmp_path, stdout, dump, returncode, outcome):
    """A CPU model that raises a trap instead of stopping lets the program
    go on after the detection."""
    run = _run(tmp_path, stdout, dump=dump, stderr=SECDED, returncode=returncode,
               platform="d1", uart="done\n")
    assert _row(run, tmp_path, SECDED).outcome == outcome


def test_a_detection_without_the_fault_asked_for_is_not_counted(tmp_path):
    """No report, or a report of another fault: the run is no trial."""
    run = _run(tmp_path, "", stderr=SECDED + ABORT, returncode=134, platform="d1", report=False)
    assert _row(run, tmp_path, SECDED + ABORT).outcome == "infrastructure_failure"


@pytest.mark.parametrize("verdict,bits", [
    (_INFO + "FIM-ECC parity_silent bits=2 offset=0 mask=0x03\n", 2),
    (_INFO + "FIM-ECC ecc_off bits=2 offset=0 mask=0x03\n", 2),
    (_INFO + "FIM-ECC silent bits=3 offset=0 mask=0x07\n", 3),
], ids=["parity-even", "policy-none", "secded-3"])
@pytest.mark.parametrize("output,outcome", [("OK\n", "masked"), ("KO\n", "sdc")])
def test_bits_the_ecc_missed_are_left_to_the_classifier(
        tmp_path, monkeypatch, verdict, bits, output, outcome):
    campaign, path = _campaign(tmp_path, monkeypatch, workers=1, fault_target="cache_l1d",
                               output=output.strip(), guest_files=True)
    out = campaign.output_dir
    results = campaign._run_gem5_campaign()
    for r in results:
        # The program's stderr is a file of its own here; gem5's holds the verdict.
        d = Path(out) / f"injection_{r.injection_id:04d}"
        (d / "gem5_stderr.log").write_text(verdict)
        populate_result_from_m5out(r, str(d), fault_target="cache_l1d")
    assert _classify(path, campaign, results, (b"OK\n", b"")) == [outcome] * 2
    assert results[0].cache_ecc_engaged is True
    assert results[0].cache_ecc_detected_bits == bits


# -- an unread or a corrected fault never hides what the program did ------

def _device_row(outcome, **evidence):
    from fim.campaigns.base_campaign import InjectionResult
    r = InjectionResult(1, 10, "cache_l1d", "l1d", 0, 1, 0)
    r.outcome = outcome
    for k, v in evidence.items():
        setattr(r, k, v)
    return r


@pytest.mark.parametrize("line,latent", [
    ("FIM-ECC latent_dirty at 0x80000 offset=12 mask=0x40\n", "latent_dirty"),
    ("FIM-ECC latent_clean at 0x80000 offset=12 mask=0x40\n", "latent_clean")])
@pytest.mark.parametrize("outcome", ["masked", "sdc", "crash", "timeout", "detected"])
def test_a_latent_verdict_only_splits_masked(tmp_path, line, latent, outcome):
    """A dirty line written back carries the wrong byte on: the program may
    read it from the next level, and that outcome stands."""
    r = _device_row(None)
    (tmp_path / "gem5_stderr.log").write_text(_INFO + line)
    populate_result_from_m5out(r, str(tmp_path), fault_target="cache_l1d")
    r.outcome = outcome  # the classifier's
    apply_outcome_overrides(r)
    assert r.outcome == (latent if outcome == "masked" else outcome)
    assert r.cache_evicted_unread is True


@pytest.mark.parametrize("outcome", ["masked", "sdc", "crash", "timeout"])
def test_a_corrected_read_keeps_the_outcome_of_the_run(tmp_path, outcome):
    """The ECC corrects the value it returns, not the array: written back
    later, the byte is wrong in the next level."""
    r = _device_row(None)
    (tmp_path / "gem5_stderr.log").write_text(
        _INFO + "FIM-ECC corrected bits=1 offset=0 mask=0x01\n")
    populate_result_from_m5out(r, str(tmp_path), fault_target="cache_l1d")
    r.outcome = outcome
    apply_outcome_overrides(r)
    assert r.outcome == outcome and r.cache_ecc_corrected is True


# -- DRAM ECC ----------------------------------------------------------------

def _dram(verdict, bits):
    return (f"/opt/fim/fim_controller.cc:1689: info: FIM-DRAM-ECC {verdict} "
            f"bits={bits} addr=0x32c5140\n")


@pytest.mark.parametrize("log,outcome,expected", [
    (_dram("detected", 2), "sdc", "detected"),
    (_dram("detected", 2), "crash", "detected"),
    (_dram("detected", 2), "timeout", "detected"),
    (_dram("detected", 2), "masked", "masked"),  # maybe never read
    (_dram("corrected", 1) + _dram("detected", 2), "sdc", "detected"),
    (_dram("detected", 2) + _dram("silent", 3), "sdc", "sdc"),  # which word was read?
    (_dram("silent", 3), "crash", "crash"),
    (_dram("corrected", 1), "masked", "masked"),
    (_dram("corrected", 1), "sdc", "sdc"),
    ("", "sdc", "sdc"),
    (_dram("detected", 2), "infrastructure_failure", "infrastructure_failure"),
])
def test_what_a_dram_ecc_verdict_makes_of_the_outcome(tmp_path, log, outcome, expected):
    (tmp_path / "gem5_stderr.log").write_text(log)
    r = _device_row(None)
    populate_result_from_m5out(r, str(tmp_path), fault_target="dram")
    r.outcome = outcome
    apply_outcome_overrides(r)
    assert r.outcome == expected


@pytest.mark.parametrize("workers", [1, 2], ids=["serial", "parallel"])
def test_a_wrong_result_from_a_detected_dram_word_is_detected(tmp_path, monkeypatch, workers):
    campaign, path = _campaign(tmp_path, monkeypatch, workers=workers, fault_target="dram",
                               output="KO", stderr=_dram("detected", 2),
                               extra={"dram_error_model": "row", "dram_ecc_enabled": True})
    results = campaign._run_gem5_campaign()
    assert _classify(path, campaign, results) == ["detected"] * 2


def test_dram_ecc_needs_a_package_that_acts_on_it(tmp_path, caplog):
    from fim.campaigns.base_campaign import CampaignExecutionError
    from tests.test_gem5_fault_draws import _cache_campaign, _package
    keys = {"fault_model": "single_bit_flip", "dram_error_model": "row"}
    ecc = _cache_campaign(tmp_path, "dram", dram_ecc_enabled=True, **keys)
    old, new = _package(tmp_path, "23.8.0"), _package(tmp_path, "23.9.0")
    with pytest.raises(CampaignExecutionError, match=(
            r"dram_ecc_enabled: true needs hfim-sim-gem5 23\.9\.0 or newer "
            r"\(installed: 23\.8\.0\)")):
        ecc._check_simulator(old)
    ecc._check_simulator(new)
    ecc._check_simulator(None)   # explicit gem5 paths name no version
    _cache_campaign(tmp_path, "dram", **keys)._check_simulator(old)


@pytest.mark.parametrize("extra", [{"dram_error_model": "row"},
                                   {"dram_error_model": "single_bit", "dram_ecc_enabled": True}])
def test_the_dram_keys_are_refused_on_ruby(extra):
    """Its injection script takes none of them: each fault would be one
    flipped bit without ECC."""
    from fim.utils.config import ConfigValidationError, validate_config
    base = {"benchmark": "b", "fault_model": "single_bit_flip", "fault_target": "dram",
            "seed": 1, "num_injections": 1, "timeout": 5, "target_types": ["dram"]}
    validate_config({**base, **extra, "simulator_backend": "gem5"})
    validate_config({**base, "dram_error_model": "single_bit", "simulator_backend": "gem5-ruby"})
    with pytest.raises(ConfigValidationError, match="gem5-ruby"):
        validate_config({**base, **extra, "simulator_backend": "gem5-ruby"})


def test_a_stuck_at_on_a_cache_warns_about_an_older_package(tmp_path, monkeypatch):
    from tests.test_gem5_fault_draws import _cache_campaign, _package
    campaign = _cache_campaign(tmp_path, "cache_l1d", fault_model="stuck_at_0")
    said = []
    monkeypatch.setattr(campaign.logger, "warning", lambda m, *a: said.append(m % a if a else m))
    campaign._check_simulator(_package(tmp_path, "23.9.0"))
    assert not said
    campaign._check_simulator(_package(tmp_path, "23.8.0"))
    assert len(said) == 1 and "23.9.0" in said[0] and "infrastructure_failure" in said[0]
