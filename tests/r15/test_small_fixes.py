# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Four small fixes.

1. A campaign pinning a QEMU that lacks the board's CPU stops before
   anything is built, in one line, not as a traceback after a full build,
   and a golden run that refuses says so once.
2. The warning of a campaign that leaves its template's simulator is one
   plain line, not a raw Python UserWarning with hfim's file, line and
   source.
3. The refusal of `hfim template update` on uncommitted work suggests a commit that leaves .hfim/local and
   .hfim/hash-cache.json out (a plain `git add -A` would commit them), and
   untracks them when they are tracked.
4. results.txt says what ran for a packaged run, not "QEMU: unknown, GDB:
   unknown".
"""
import logging
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

import fim.cli
from fim.cli import main
from tests.xt.test_board_cpu import C906, _board, _pkg
from tests.xt.test_package_backend import _golden, home  # noqa: F401  (fixture)

ROOT = Path(fim.__file__).resolve().parents[1]


# -- 1. the CPU refusal, once, before the build --------------------------------------

def _campaign_file(tmp_path, board):
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump({
        "benchmark": "app", "simulator": "acme-emu@1.0.0", "board_spec": board,
        "seed": 1, "num_injections": 1, "target_types": ["register"],
        "target_registers": ["x10"], "fault_model": "single_bit_flip",
        "injection_mode": "icount", "timeout": 10}))
    return str(path)


def test_a_missing_cpu_stops_hfim_run_before_the_build_in_one_line(
        home, tmp_path, monkeypatch, capsys):
    _pkg(home, "acme-emu", ["rv64"])
    campaign = _campaign_file(tmp_path, _board(tmp_path, C906))
    monkeypatch.chdir(tmp_path)
    acted = []
    monkeypatch.setattr(fim.cli, "_build_local", lambda args: acted.append("build") or 0)
    monkeypatch.setattr(fim.cli, "_golden_local", lambda args: acted.append("golden") or 0)
    monkeypatch.setattr("fim.scripts.run_campaign.main", lambda: acted.append("campaign") or 0)
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    from fim.core.configuration.resolver import unpin
    unpin()
    rc = main(["run", campaign])
    out = capsys.readouterr()
    assert rc == 1 and acted == []
    said = [line for line in (out.out + out.err).splitlines() if "asks for CPU" in line]
    assert said == [said[0]] and said[0].startswith(
        "hfim: board.yaml (emulation.qemu_cpu) asks for CPU c906fdv (riscv64), which "
        "acme-emu@1.0.0 does not provide"), said
    assert "Traceback" not in out.out + out.err
    assert "simulator: acme-emu@1.0.0" in out.out          # what runs, said first
    unpin()


@patch("fim.scripts.run_golden.QEMUController")
@patch("fim.scripts.run_golden.GDBController")
@patch("fim.scripts.run_golden.CheckpointManager")
@patch("fim.scripts.run_golden.ELFParser")
def test_a_golden_run_that_refuses_says_why_once(_elf, _ckpt, _gdb, qemu_cls, home, tmp_path,
                                                 caplog):
    """`hfim golden` asks the same before boot: its refusal is not wrapped in
    "Golden run failed: " again, nor logged with a traceback."""
    from fim.scripts.run_golden import GoldenRunError
    _pkg(home, "acme-emu", ["rv64"])
    config = {"simulator": "acme-emu@1.0.0", "board_spec": _board(tmp_path, C906)}
    runner = _golden(tmp_path, config)
    runner._load_config_if_available = lambda: config
    with caplog.at_level(logging.ERROR), pytest.raises(GoldenRunError) as refused:
        runner.run()
    assert str(refused.value).startswith("board.yaml (emulation.qemu_cpu) asks for CPU c906fdv")
    assert not [r for r in caplog.records if r.exc_info]
    qemu_cls.assert_not_called()


# -- 2. a warning is one plain line ----------------------------------------------------

def test_a_user_warning_prints_as_one_plain_line():
    fim.cli._WARNED.discard("this campaign pins simulator a@1.0.0")
    text = fim.cli._format_warning(UserWarning("this campaign pins simulator a@1.0.0"),
                                   UserWarning, "/x/fim/core/configuration/resolver.py", 340,
                                   "    _follow_template_simulator(config, origins)")
    assert text == "warning: this campaign pins simulator a@1.0.0\n"
    other = fim.cli._format_warning(DeprecationWarning("old"), DeprecationWarning, "f.py", 1)
    assert "DeprecationWarning" in other


def test_a_user_warning_is_shown_once_per_command():
    fim.cli._WARNED.discard("pins twice")
    shown = [fim.cli._format_warning(UserWarning("pins twice"), UserWarning, "f.py", 1)
             for _ in range(2)]
    assert shown == ["warning: pins twice\n", ""]


def test_the_template_simulator_warning_of_a_run_is_one_line(tmp_path):
    """The template simulator warning as `hfim run --explain` prints it: the
    program, not pytest's capture. With both packages installed it prints
    once, not as a raw UserWarning with hfim's source line each time."""
    home = tmp_path / "hfim-home"
    for name in ("acme-a", "acme-b"):
        d = home / "simulators" / name / "1.0.0"
        d.mkdir(parents=True)
        (d / "manifest.yaml").write_text(yaml.safe_dump({
            "name": name, "version": "1.0.0", "core": ">=1.0,<2", "backends": ["qemu"],
            "archs": {"riscv64": {"machine": "virt", "cpu": "rv64", "cpus": ["rv64"]}},
            "runtime": {"docker": {"image": f"{name}:1.0.0",
                                   "binary": {"riscv64": "/opt/q/bin/qemu-system-riscv64"}}}}))
    repo = tmp_path / "repo"
    (repo / "campaigns").mkdir(parents=True)
    (repo / "hfim.yaml").write_text("template: t\nsimulator: acme-a@1.0.0\n")
    (repo / "campaigns" / "c.yaml").write_text(yaml.safe_dump({
        "benchmark": "app", "simulator": "acme-b@1.0.0", "seed": 1, "num_injections": 1,
        "target_types": ["register"], "target_registers": ["x10"],
        "fault_model": "single_bit_flip", "timeout": 10}))
    env = dict(os.environ, HOME=str(tmp_path), HFIM_HOME=str(home),
               PYTHONPATH=str(ROOT), FIM_LOG_DIR=str(tmp_path / "logs"))
    r = subprocess.run([sys.executable, "-m", "fim.cli", "run", "campaigns/c.yaml", "--explain"],
                       cwd=repo, env=env, capture_output=True, text=True, timeout=120)
    lines = [line for line in r.stderr.splitlines() if "pins simulator" in line]
    assert len(lines) == 1, r.stderr
    assert lines[0].startswith("warning: this campaign pins simulator acme-b@1.0.0; its template")
    assert "UserWarning" not in r.stderr and "_follow_template_simulator" not in r.stderr


# -- 3. the commit it suggests leaves hfim's local state out --------------------------

def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_NOSYSTEM="1",
               HOME=str(repo.parent))
    return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True,
                          check=True).stdout


def _repo(tmp_path, track_local=False):
    repo = tmp_path / "repo"
    (repo / "campaigns").mkdir(parents=True)
    (repo / "campaigns" / "c.yaml").write_text("seed: 1\n")
    (repo / ".hfim" / "local").mkdir(parents=True)
    (repo / ".hfim" / "hash-cache.json").write_text("{}\n")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A" if track_local else "campaigns")
    _git(repo, "commit", "-qm", "start")
    (repo / ".hfim" / "local" / "server").write_text("lab\n")
    (repo / ".hfim" / "hash-cache.json").write_text('{"a": 1}\n')
    (repo / "campaigns" / "c.yaml").write_text("seed: 2\n")
    return repo


def test_a_gitignore_that_names_them_is_left_alone(tmp_path):
    from fim.remote.snapshot import commit_first
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text(".hfim/local/\n.hfim/hash-cache.json\n")
    assert [c for c in commit_first(repo, "x") if "gitignore" in c] == []


# -- 4. results.txt says what ran ------------------------------------------------------

def _results_txt(tmp_path, ran, config=None):
    from fim.analysis.classifier import OutcomeClassifier
    from fim.campaigns.campaign_view import campaign_spec
    from fim.scripts.run_campaign import CampaignRunner
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.campaign_id = "c"
    runner.config = config or {"benchmark": "fibonacci", "seed": 7,
                               "fault_model": "single_bit_flip"}
    runner.campaign = SimpleNamespace(resolved_simulator=ran)
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="DMR MISMATCH")
    assert runner.campaign_spec == campaign_spec(runner.config)
    row = SimpleNamespace(injection_id=1, outcome="masked", target_core=None,
                          target_cluster=None, target_name="x10", target_type="register",
                          execution_time=1.0, error_message=None)
    runner._save_results_txt([row])
    return (tmp_path / "results.txt").read_text()


def test_results_txt_names_the_package_qemu_and_gdb_that_ran(tmp_path):
    text = _results_txt(tmp_path, {
        "simulator": "hfim-sim-qemu-xuantie@9.0.2", "form": "docker",
        "image": "hfim-sim-qemu-xuantie:9.0.2", "qemu_path": "/opt/qemu/bin/qemu-system-riscv64",
        "gdb_path": "/usr/bin/gdb-multiarch", "machine": "virt", "cpu": "c906fdv"})
    assert "QEMU:            unknown" not in text and "GDB:             unknown" not in text
    assert ("  Simulator:       hfim-sim-qemu-xuantie@9.0.2 (docker form, image "
            "hfim-sim-qemu-xuantie:9.0.2)\n") in text
    assert "  QEMU:            /opt/qemu/bin/qemu-system-riscv64 (machine virt, cpu c906fdv)\n" \
        in text
    assert "  GDB:             /usr/bin/gdb-multiarch\n" in text


def test_results_txt_names_a_qemu_the_campaign_gave(tmp_path):
    text = _results_txt(tmp_path, None, {"benchmark": "b", "seed": 1, "fault_model": "f",
                                         "qemu_path": "/usr/local/bin/qemu-system-riscv64",
                                         "gdb_path": "/usr/bin/gdb-multiarch"})
    assert "  QEMU:            /usr/local/bin/qemu-system-riscv64\n" in text
    assert "  GDB:             /usr/bin/gdb-multiarch\n" in text
    assert "  Simulator:  " not in text
