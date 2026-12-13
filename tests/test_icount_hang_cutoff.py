# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline tests for the icount hang cutoff, matching SOFIA's hang detection.

The cutoff is the instruction-deterministic hang criterion: declare a run a
hang once it executes more than factor x golden_icount instructions, mirroring
SOFIA's FIM_HANG_THRESHOLD=0.5 (1.5x golden_icount). It is opt-in and
backend-asymmetric: on QEMU it needs injection_mode: icount (the plugin is only
loaded there); OVP stops every replay there; gem5 is not handed it yet and is
refused when the configuration loads.
"""

import os
import tempfile
from typing import Tuple

import pytest

from fim.core.configuration.frozen import with_changes

from fim.campaigns.base_campaign import BaseCampaign
from fim.core.gem5_controller import GEM5Controller, InjectionRun  # noqa: F401
from fim.utils.config import validate_config, ConfigValidationError


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _trigger_dirs_in_tmp_path(tmp_path, monkeypatch):
    # The arming code makes the campaign's private marker directory with
    # mkdtemp, and these campaigns are never torn down; keep it under the
    # test's tmp_path so no hfim-triggers-* directory is left.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


@pytest.fixture
def concrete_campaign_class():
    class TestCampaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0x1234, 0x1235, bit_position or 0)

        def _select_injection_target(self) -> Tuple[str, str]:
            return ("register", "x10")

    return TestCampaign


def _write_config(tmp_path, extra=""):
    cfg = f"""
benchmark: "test_benchmark"
seed: 42
num_injections: 5
target_types:
  - "register"
target_registers:
  - "x10"
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
min_instructions: 100
max_instructions: 10000
output_dir: "{tmp_path / 'results'}"
{extra}
"""
    p = tmp_path / "config.yaml"
    p.write_text(cfg)
    return str(p)


def _base_valid_config(**overrides):
    cfg = {
        "benchmark": "test",
        "seed": 0,
        "num_injections": 1,
        "target_types": ["register"],
        "target_registers": ["x10"],
        "fault_model": "single_bit_flip",
        "timeout": 10,
    }
    cfg.update(overrides)
    return cfg


# ---------------------------------------------------------------------------
# hang_icount_factor validation
# ---------------------------------------------------------------------------

def test_factor_positive_accepted():
    # icount mode required on the (default) QEMU backend
    validate_config(_base_valid_config(
        hang_icount_factor=1.5, injection_mode="icount"))
    validate_config(_base_valid_config(
        hang_icount_factor=2, injection_mode="icount"))


def test_factor_unset_accepted():
    # Unset is the rollback path; no icount-mode requirement.
    validate_config(_base_valid_config())


@pytest.mark.parametrize("bad", [0, -1, -0.5, "fast", [], {}])
def test_factor_non_positive_or_nonnumeric_rejected(bad):
    with pytest.raises(ConfigValidationError, match="hang_icount_factor"):
        validate_config(_base_valid_config(
            hang_icount_factor=bad, injection_mode="icount"))


# ---------------------------------------------------------------------------
# Backend asymmetry
# ---------------------------------------------------------------------------

def test_qemu_requires_icount_mode():
    # QEMU default + timer mode -> reject (plugin not loaded in timer mode).
    with pytest.raises(ConfigValidationError, match="injection_mode: icount"):
        validate_config(_base_valid_config(
            hang_icount_factor=1.5, injection_mode="timer"))
    # Omitting the mode uses QEMU's icount default.
    validate_config(_base_valid_config(hang_icount_factor=1.5))


def test_qemu_icount_mode_ok():
    validate_config(_base_valid_config(
        hang_icount_factor=1.5, injection_mode="icount"))


@pytest.mark.parametrize("mode", ["timer", None])
def test_gem5_is_refused_the_factor_in_any_mode(mode):
    # This core does not hand gem5 the budget yet, so no mode makes it hold.
    extra = {"injection_mode": mode} if mode else {}
    with pytest.raises(ConfigValidationError, match="This gem5 campaign would run without"):
        validate_config(_base_valid_config(
            hang_icount_factor=1.5, simulator_backend="gem5", **extra))


# ---------------------------------------------------------------------------
# Factor -> absolute icount resolution
# ---------------------------------------------------------------------------

def test_resolve_hang_icount(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    c.total_instructions = 10000
    c._resolve_hang_icount()
    assert c._hang_icount == 15000


def test_resolve_hang_icount_rounds(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    c.total_instructions = 13246  # the measured AES UNM golden
    c._resolve_hang_icount()
    assert c._hang_icount == round(1.5 * 13246)  # 19869


def test_resolve_unset_is_none(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path)  # no hang_icount_factor
    c = concrete_campaign_class(cfg)
    c.total_instructions = 10000
    c._resolve_hang_icount()
    assert c._hang_icount is None


def test_resolve_zero_golden_disables(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    c.total_instructions = 0  # golden icount unknown (e.g. timer mode)
    c._resolve_hang_icount()
    assert c._hang_icount is None  # never guesses


# ---------------------------------------------------------------------------
# Arming: rollback + checkpoint-relative + post-injection
# ---------------------------------------------------------------------------

def _arm(campaign, target_instruction):
    """Drive _start_qemu_for_injection just far enough to capture the plugin
    args, with a stub QEMU controller so no process is spawned. start() raises
    so we stop right after plugin_args is set (base_campaign wraps it in a
    CampaignExecutionError)."""
    from fim.campaigns.base_campaign import CampaignExecutionError

    class _StubQEMU:
        plugin_args = ""
        def stop(self): pass
        def start(self, *a, **k): raise RuntimeError("stop here")
    campaign.qemu = _StubQEMU()
    campaign._ckpt = "test-checkpoint"  # the plugin counter restarts after loadvm
    campaign.config = with_changes(campaign.config, injection_mode="icount")
    try:
        campaign._start_qemu_for_injection(
            target_instruction=target_instruction, injection_id=1)
    except CampaignExecutionError:
        pass  # stub raised in start() after plugin_args was set
    return campaign.qemu.plugin_args


def test_unset_emits_no_hang_arg(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path)  # no hang_icount_factor
    c = concrete_campaign_class(cfg)
    c.fim_init_icount = 1000
    c._hang_icount = None
    args = _arm(c, target_instruction=5000)
    assert "hang_icount" not in args
    assert "hang_trigger" not in args
    # byte-identical to the TRIGGER string shape without a hang cutoff
    assert args.startswith("target_icount=4000,trigger=")


def test_hang_arg_checkpoint_relative(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    c.fim_init_icount = 1000
    c.total_instructions = 10000
    c._resolve_hang_icount()           # absolute 15000
    args = _arm(c, target_instruction=5000)
    # hang is checkpoint-relative: 15000 - 1000 = 14000
    assert "hang_icount=14000" in args
    assert "hang_trigger=" in args


def test_hang_arg_omitted_when_not_past_injection(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    c.fim_init_icount = 1000
    c.total_instructions = 10000
    c._resolve_hang_icount()           # absolute 15000 -> relative 14000
    # injection target relative = 16000 (past the hang point) -> no hang arm
    args = _arm(c, target_instruction=17000)
    assert "hang_icount" not in args
    assert c._hang_trigger_path is None


# ---------------------------------------------------------------------------
# Hang-trigger consumption -> TIMEOUT
# ---------------------------------------------------------------------------

def test_consume_hang_trigger_fires(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    marker = tmp_path / "fim_x.hang"
    marker.write_text("15001\n")
    c._hang_trigger_path = str(marker)
    assert c._consume_hang_trigger() is True
    assert not marker.exists()              # consumed (one-shot)
    assert c._hang_trigger_path is None     # cleared


def test_consume_hang_trigger_absent(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra="hang_icount_factor: 1.5\ninjection_mode: icount")
    c = concrete_campaign_class(cfg)
    c._hang_trigger_path = str(tmp_path / "never_written.hang")
    assert c._consume_hang_trigger() is False


def test_consume_hang_trigger_noop_when_unarmed(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path)
    c = concrete_campaign_class(cfg)
    c._hang_trigger_path = None
    assert c._consume_hang_trigger() is False


def test_timed_out_classifies_timeout():
    from fim.analysis.classifier import OutcomeClassifier, Outcome
    clf = OutcomeClassifier(golden_output="OK")
    # A hang-cut run sets timed_out=True; classifier Priority 1 -> TIMEOUT.
    assert clf.classify(
        timed_out=True, crashed=False, output="partial") == Outcome.TIMEOUT


# ---------------------------------------------------------------------------
# gem5 native --max-insts resolution
# ---------------------------------------------------------------------------

def test_gem5_run_injection_emits_max_insts():
    """run_injection(hang_max_insts=N>0) must append --max-insts=N; N=0 none."""
    import inspect
    src = inspect.getsource(GEM5Controller.run_injection)
    assert "hang_max_insts" in src
    assert "--max-insts" in src
    # the arg is gated on > 0 (no flag when unset)
    assert "hang_max_insts > 0" in src
