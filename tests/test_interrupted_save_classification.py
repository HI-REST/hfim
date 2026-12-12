# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Ctrl-C during a campaign saves the injections that finished. Those rows
must carry the outcomes a completed campaign gives them: the same
classifier and the same outcome overrides (cache ECC, tag parity,
endurance), not the classifier alone."""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from fim.analysis.classifier import OutcomeClassifier
from fim.campaigns.base_campaign import InjectionResult
from fim.scripts import run_campaign
from fim.scripts.run_campaign import CampaignRunner


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump({
        "benchmark": "test", "simulator_backend": "gem5",
        "fault_target": "cache_l1d", "fault_model": "single_bit_flip",
        "seed": 7, "num_injections": 5, "timeout": 5,
    }))
    return path


def _rows():
    """Finished cache rows whose output equals the golden, each with the
    device evidence of one override."""
    evidence = [
        {"cache_ecc_engaged": True, "cache_ecc_detected_bits": 2},     # detected
        {"cache_ecc_engaged": True, "cache_evicted_unread": True,
         "cache_evicted_dirty": True},                                   # latent_dirty
        {"cache_ecc_engaged": True, "ecc_false_correct": True},         # ecc_false_correct
        {"tag_fault_engaged": True, "tag_verdict_snapshot": "tag_false_hit"},
        {"endurance_failed": True},                                      # stuck_after_wear
    ]
    rows = []
    for i, ev in enumerate(evidence, 1):
        r = InjectionResult(i, 10 * i, "cache_l1d", "l1d", 0, 1, 0)
        r.uart_output, r.exit_code, r.completed = "OK", 0, True
        for k, v in ev.items():
            setattr(r, k, v)
        rows.append(r)
    return rows


def _outcomes(path: Path):
    with path.open(newline="") as fh:
        return [row["outcome"] for row in csv.DictReader(fh)]


def test_interrupted_save_keeps_the_override_outcomes(tmp_path, monkeypatch):
    config = _config(tmp_path)

    # The normal path: a completed campaign classifies and writes.
    done = CampaignRunner(str(config))
    done.campaign_id = "done"
    done.classifier = OutcomeClassifier(golden_output="OK")
    done.output_dir = str(tmp_path / "done")
    Path(done.output_dir).mkdir()
    rows = _rows()
    done._classify_outcomes(rows)
    done._save_results(rows)
    expected = _outcomes(tmp_path / "done" / "injections.csv")
    assert expected == ["detected", "latent_dirty", "ecc_false_correct",
                        "tag_false_hit", "stuck_after_wear"]

    # The interrupted path: the real main() catches Ctrl-C mid-campaign
    # and saves the rows that finished.
    out = tmp_path / "interrupted"
    out.mkdir()

    def run(self, *args, **kwargs):
        self.campaign_id = "interrupted"
        self.output_dir = str(out)
        self.classifier = OutcomeClassifier(golden_output="OK")
        self.campaign = SimpleNamespace(results=_rows())
        raise KeyboardInterrupt

    monkeypatch.setattr(CampaignRunner, "run", run)
    monkeypatch.setattr(sys, "argv", ["run_campaign", str(config)])
    with pytest.raises(SystemExit) as exc:
        run_campaign.main()
    assert exc.value.code == 130
    assert _outcomes(out / "injections.csv") == expected


# -- round 2 ---------------------------------------------------------------


def test_interrupted_save_keeps_a_preclassified_infrastructure_failure(
        tmp_path, monkeypatch):
    """A row already infrastructure_failure (its injection_end hook failed,
    a dead coprocess, a not-run remainder) is a fact, not a classifier
    verdict: Ctrl-C must not reclassify it from its output."""
    config = _config(tmp_path)
    out = tmp_path / "interrupted"
    out.mkdir()

    def rows():
        ok = InjectionResult(1, 10, "register", "x10", 0, 1, 0)
        ok.uart_output, ok.exit_code = "OK", 0
        hook = InjectionResult(2, 20, "register", "x10", 0, 1, 0)
        hook.uart_output, hook.exit_code = "OK", 0
        hook.outcome = "infrastructure_failure"
        hook.error_message = "[hooks.injection_end failed]"
        return [ok, hook]

    def run(self, *args, **kwargs):
        self.campaign_id = "interrupted"
        self.output_dir = str(out)
        self.classifier = OutcomeClassifier(golden_output="OK")
        self.campaign = SimpleNamespace(results=rows())
        raise KeyboardInterrupt

    monkeypatch.setattr(CampaignRunner, "run", run)
    monkeypatch.setattr(sys, "argv", ["run_campaign", str(config)])
    with pytest.raises(SystemExit):
        run_campaign.main()
    with (out / "injections.csv").open(newline="") as fh:
        saved = list(csv.DictReader(fh))
    assert [r["outcome"] for r in saved] == ["masked", "infrastructure_failure"]
    assert saved[1]["error_message"] == "[hooks.injection_end failed]"


def test_classification_keeps_preclassified_rows_for_every_caller(tmp_path):
    """One rule for run(), the sampling stop check and the interrupted
    save: _apply_classification itself keeps a pre-classified
    infrastructure failure and its message."""
    runner = CampaignRunner(str(_config(tmp_path)))
    runner.classifier = OutcomeClassifier(golden_output="OK")
    r = InjectionResult(1, 10, "cache_l1d", "l1d", 0, 1, 0)
    r.uart_output, r.exit_code = "OK", 0
    r.outcome, r.error_message = "infrastructure_failure", "not run (campaign aborted: x)"
    r.cache_ecc_engaged, r.cache_ecc_detected_bits = True, 2
    runner._apply_classification([r])
    assert (r.outcome, r.error_message) == (
        "infrastructure_failure", "not run (campaign aborted: x)")


def _riscv_compiler():
    import os
    import shutil
    return os.environ.get("RISCV_CC") or shutil.which("riscv64-unknown-elf-gcc")


@pytest.mark.skipif(not _riscv_compiler(),
                    reason="the fake OVP golden builds fibonacci with a riscv64 compiler")
@pytest.mark.parametrize("when", ["injection_end", "campaign_end"])
def test_sigint_keeps_hook_verdicts_and_finalized_files(tmp_path, monkeypatch, when):
    """The real run_campaign process with the fake OVP package, SIGINT'd
    while the third row's injection_end hook runs (before results are
    written) or while campaign_end runs (after injections.csv and
    provenance.json are final). Row 2's failed hook stays
    infrastructure_failure, and finalized files are not rewritten."""
    import hashlib
    import json
    import signal
    import subprocess
    import time
    from tests.ovp_support import ROOT, install_package
    from tests.test_ovp_outputs import _repo, _run

    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40,
                                            "corrupt_on_bits": [3]})
    root, elf = _repo(tmp_path)
    path = root / "campaigns" / "ovp.yaml"
    cfg = yaml.safe_load(path.read_text())
    pause = "touch ready-for-sigint && exec sleep 5"
    end = "test {injection_id} != 2"
    if when == "injection_end":
        end = "if test {injection_id} = 3; then " + pause + "; else " + end + "; fi"
    cfg["hooks"] = {"injection_end": end,
                    "campaign_end": pause if when == "campaign_end" else "true"}
    path.write_text(yaml.safe_dump(cfg))
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-2000:] + g.stderr[-2000:]

    import os
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
    log = root / "run.log"
    with log.open("wb") as stream:
        p = subprocess.Popen([sys.executable, "-m", "fim.scripts.run_campaign",
                              "campaigns/ovp.yaml"], cwd=root, env=env,
                             stdout=stream, stderr=subprocess.STDOUT)
        try:
            stop = time.monotonic() + 60
            while (not (root / "ready-for-sigint").exists() and p.poll() is None
                   and time.monotonic() < stop):
                time.sleep(0.02)
            assert (root / "ready-for-sigint").exists(), log.read_text()[-2000:]
            before = None
            if when == "campaign_end":
                before, = (root / "results").glob("*/injections.csv")
                before = before.read_bytes()
            p.send_signal(signal.SIGINT)
            assert p.wait(timeout=30) == 130, log.read_text()[-2000:]
        finally:
            if p.poll() is None:
                p.kill()

    csv_path, = (root / "results").glob("*/injections.csv")
    with csv_path.open(newline="") as fh:
        saved = list(csv.DictReader(fh))
    assert saved[1]["outcome"] == "infrastructure_failure"
    assert "[hooks.injection_end failed]" in saved[1]["error_message"]
    if when == "campaign_end":
        assert csv_path.read_bytes() == before
        recorded = json.loads((csv_path.parent / "provenance.json").read_text())
        assert (recorded["outputs"]["injections_csv"]["sha256"]
                == hashlib.sha256(csv_path.read_bytes()).hexdigest())


# -- round 3 ---------------------------------------------------------------


_REUSE_CHILD = r"""
import csv, json, sys
from pathlib import Path
from fim.scripts.run_campaign import CampaignRunner
runner = CampaignRunner("campaigns/ovp.yaml")
runner.run()
first = Path(runner.output_dir) / "injections.csv"
snapshot = first.read_bytes()
Path("second").touch()
try:
    runner.run()
except KeyboardInterrupt:
    second = Path(runner.output_dir) / "injections.csv"
    saved = runner.save_partial()
    outcomes = None
    if second.is_file():
        with second.open(newline="") as fh:
            outcomes = [r["outcome"] for r in csv.DictReader(fh)]
    print("PROBE " + json.dumps(dict(
        distinct=str(first) != str(second),
        first_unchanged=first.read_bytes() == snapshot,
        finished=len(runner.campaign.results), saved=saved,
        outcomes=outcomes)), flush=True)
    sys.exit(0)
sys.exit(3)
"""


@pytest.mark.skipif(not _riscv_compiler(),
                    reason="the fake OVP golden builds fibonacci with a riscv64 compiler")
def test_a_reused_runner_saves_its_second_interrupted_run(tmp_path, monkeypatch):
    """A CampaignRunner that finished one run and is interrupted in its
    second must save the second run's rows. The finalized marker of the
    first run does not belong to the second."""
    import json
    import os
    import signal
    import subprocess
    import time
    from tests.ovp_support import ROOT, install_package
    from tests.test_ovp_outputs import _repo, _run

    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40,
                                            "corrupt_on_bits": [3]})
    root, elf = _repo(tmp_path)
    path = root / "campaigns" / "ovp.yaml"
    cfg = yaml.safe_load(path.read_text())
    cfg["hooks"] = {"injection_start": (
        "if test -f second && test {injection_id} = 3; then "
        "touch ready-for-sigint && exec sleep 5; fi")}
    path.write_text(yaml.safe_dump(cfg))
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-2000:] + g.stderr[-2000:]

    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
    log = root / "run.log"
    with log.open("wb") as stream:
        p = subprocess.Popen([sys.executable, "-c", _REUSE_CHILD], cwd=root,
                             env=env, stdout=stream, stderr=subprocess.STDOUT)
        try:
            stop = time.monotonic() + 60
            while (not (root / "ready-for-sigint").exists() and p.poll() is None
                   and time.monotonic() < stop):
                time.sleep(0.02)
            assert (root / "ready-for-sigint").exists(), log.read_text()[-2000:]
            p.send_signal(signal.SIGINT)
            assert p.wait(timeout=30) == 0, log.read_text()[-2000:]
        finally:
            if p.poll() is None:
                p.kill()
    probe, = [ln for ln in log.read_text().splitlines() if ln.startswith("PROBE ")]
    got = json.loads(probe[len("PROBE "):])
    assert got["distinct"] and got["first_unchanged"]
    assert got["finished"] == 2 and got["saved"] == 2
    assert got["outcomes"] == ["sdc", "masked"]


# -- round 4 ---------------------------------------------------------------


@pytest.mark.skipif(not _riscv_compiler(),
                    reason="the fake OVP golden builds fibonacci with a riscv64 compiler")
@pytest.mark.golden_gate  # an in-process run binds the Golden it ran against
def test_an_interrupt_while_the_next_run_is_built_leaves_the_last_run_alone(
        tmp_path, monkeypatch):
    """Ctrl-C while a reused runner builds its next campaign: the next run
    has no rows and no outputs yet, so nothing is saved, and no file of
    the finished run (signed by its provenance.json) is rewritten."""
    import hashlib
    import json
    from tests.ovp_support import install_package
    from tests.test_ovp_outputs import _repo, _run

    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40,
                                            "corrupt_on_bits": [3]})
    root, elf = _repo(tmp_path)
    path = root / "campaigns" / "ovp.yaml"
    cfg = yaml.safe_load(path.read_text())
    cfg["hooks"] = {"injection_end": "test {injection_id} != 2"}
    path.write_text(yaml.safe_dump(cfg))
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-2000:] + g.stderr[-2000:]
    monkeypatch.chdir(root)

    runner = CampaignRunner("campaigns/ovp.yaml")
    runner.run()
    out = Path(runner.output_dir)

    def files():
        return {p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                for p in out.iterdir() if p.is_file()}

    before = files()
    assert _outcomes(out / "injections.csv") == ["sdc", "infrastructure_failure", "masked"]

    def interrupted(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(CampaignRunner, "_create_campaign", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner.run()
    assert runner.save_partial() == 0
    assert files() == before
    signed = json.loads((out / "provenance.json").read_text())["outputs"]
    assert signed["injections_csv"]["sha256"] == before["injections.csv"][1]
