# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hang_icount_factor runs only where the backend enforces it.

The factor is an instruction budget: a run that commits more than factor x
the golden's instructions is a hang. A backend that cannot stop a run there
(gem5, which this core does not hand the budget yet, and real hardware)
would run without the cutoff, so a campaign that states the factor
there is refused at setup. No gem5 starts.
"""

from __future__ import annotations

import textwrap

import pytest
import yaml

import fim.core
from fim.campaigns.base_campaign import BaseCampaign, CampaignSetupError
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.core.hardware_simulator import HardwareSimulatorController
from fim.core.ovp_simulator import OVPSimulatorController


class _Campaign(BaseCampaign):
    def inject_fault(self, target, model):
        return (0, 0, 0)

    def _select_injection_target(self):
        return ("register", "x10")


def _gem5_paths(tmp_path):
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    configs = tmp_path / "configs"
    configs.mkdir()
    for name in ("fim_golden.py", "fim_inject.py", "fim_inject_ruby.py"):
        (configs / name).write_text("")
    return {"gem5_binary": str(binary), "inject_config": str(configs / "fim_inject.py"),
            "golden_config": str(configs / "fim_golden.py")}


def _campaign(tmp_path, monkeypatch, **extra):
    config = {
        "benchmark": "test", "simulator_backend": "gem5", "fault_target": "register",
        "target_types": ["register"], "target_registers": ["x10"],
        "fault_model": "single_bit_flip", "seed": 42, "num_injections": 1,
        "num_workers": 1, "output_dir": str(tmp_path / "out"), "timeout": 5,
        "elf_path": str(tmp_path / "fake.elf"), **_gem5_paths(tmp_path), **extra,
    }
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump(config))
    campaign = _Campaign(str(path))
    monkeypatch.setattr(campaign, "_bind_golden", lambda: None)
    monkeypatch.setattr(campaign, "_golden_dir", lambda: str(tmp_path))
    monkeypatch.setattr(campaign, "_resolve_elf_path", lambda: str(tmp_path / "fake.elf"))
    return campaign


@pytest.mark.parametrize("fault_target,extra", [
    ("register", {}),
    ("ruby_mshr", {"simulator_backend": "gem5-ruby", "target_types": ["ruby_mshr"],
                   "target_registers": None}),
])
def test_a_gem5_se_campaign_with_the_factor_is_refused(tmp_path, monkeypatch,
                                                      fault_target, extra):
    campaign = _campaign(tmp_path, monkeypatch, fault_target=fault_target,
                         hang_icount_factor=2.0, **extra)
    with pytest.raises(CampaignSetupError,
                       match=r"hang_icount_factor: 2\.0 needs a backend that stops a run"):
        campaign.setup()


def test_a_gem5_se_campaign_without_the_factor_passes_the_check(tmp_path, monkeypatch):
    campaign = _campaign(tmp_path, monkeypatch)

    class Checked(Exception):
        pass

    def check_then_stop():
        BaseCampaign._check_instruction_budget(campaign)
        raise Checked

    monkeypatch.setattr(campaign, "_check_instruction_budget", check_then_stop)
    with pytest.raises(Checked):
        campaign.setup()


def test_a_backend_without_a_budget_is_refused(tmp_path, monkeypatch):
    """Hardware, or any staged backend that does not say it enforces a
    budget, is refused the same way."""
    campaign = _campaign(tmp_path, monkeypatch, hang_icount_factor=1.5)

    class Controller:
        simulator = None

        def setup(self, config):
            pass

    monkeypatch.setattr(fim.core, "create_simulator_controller", lambda config: Controller())
    with pytest.raises(CampaignSetupError, match="hang_icount_factor: 1.5"):
        campaign.setup()


def test_which_backends_enforce_a_budget(tmp_path, monkeypatch):
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "HFIM_RUNTIME", "HFIM_SIM_GEM5"):
        monkeypatch.delenv(var, raising=False)
    assert HardwareSimulatorController.enforces_instruction_budget.fget(
        HardwareSimulatorController.__new__(HardwareSimulatorController)) is False
    assert OVPSimulatorController.enforces_instruction_budget is True

    se = Gem5SimulatorController()
    se.setup({"simulator_backend": "gem5", "fault_target": "register",
              **_gem5_paths(tmp_path)})
    assert se.enforces_instruction_budget is False

    manifest = tmp_path / "pkg" / "manifest.yaml"
    manifest.parent.mkdir()
    manifest.write_text(textwrap.dedent("""\
        name: hfim-sim-gem5
        version: 23.2.0
        core: ">=1.1,<2"
        backends: [gem5]
        configs:
          golden: integration/configs/fim_golden.py
          inject: integration/configs/fim_inject.py
          golden_d1: integration/configs/fim_golden_d1.py
          inject_d1: integration/configs/fim_inject_d1.py
        runtime:
          docker:
            image: hfim-sim-gem5:23.2.0
            binary:
              gem5: /opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt
            root: /opt/hfim-sim-gem5
        """))
    fs = Gem5SimulatorController()
    fs.setup({"simulator": "hfim-sim-gem5@23.2.0", "simulator_manifest": str(manifest),
              "runtime": "docker", "simulator_backend": "gem5",
              "fault_target": "cache_l1d", "gem5_platform": "d1"})
    # The full-system script takes --max-insts, but this core does not hand
    # it the budget yet: the factor is refused there too.
    assert fs.enforces_instruction_budget is False
