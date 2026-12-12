# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""hang_icount_factor runs only where the backend enforces it.

The factor is an instruction budget: a run that commits more than factor x
the golden's instructions is a hang. A backend that cannot stop a run there
(gem5, which this core does not hand the budget yet, and real hardware)
would run without the cutoff, so a campaign that states the factor
there is refused when its configuration loads, before a golden or a
station lock, and again at setup. No gem5 starts.
"""

from __future__ import annotations

import sys
import textwrap

import pytest
import yaml

import fim.core
from fim.campaigns.base_campaign import BaseCampaign, CampaignSetupError
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.core.hardware_simulator import HardwareSimulatorController
from fim.core.ovp_simulator import OVPSimulatorController
from fim.core.qemu_simulator import QEMUSimulatorController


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
    with pytest.raises(CampaignSetupError,
                       match=r"hang_icount_factor: 2\.0 needs a backend that stops a run"):
        _campaign(tmp_path, monkeypatch, fault_target=fault_target,
                  hang_icount_factor=2.0, **extra)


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
    """A controller that does not say it enforces a budget is refused at
    setup too, whatever the configuration check let through."""
    monkeypatch.setattr("fim.utils.config.refuse_unenforced_budget",
                        lambda factor, backend: None)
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
    assert HardwareSimulatorController.enforces_instruction_budget is False
    assert QEMUSimulatorController.enforces_instruction_budget is True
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


# -- review cases from #14 ------------------------------------------------------

@pytest.mark.parametrize("workers", [1, 2])
def test_a_full_system_campaign_with_the_factor_is_refused(tmp_path, monkeypatch, workers):
    """gem5_platform d1 takes --max-insts in its script, but this core does
    not hand gem5 the budget: the factor is refused, not advertised."""
    import json
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(yaml.safe_dump({
        "name": "hfim-sim-gem5", "version": "23.2.0", "core": ">=1.1,<2",
        "backends": ["gem5"],
        "configs": {"golden": "integration/configs/fim_golden.py",
                    "inject": "integration/configs/fim_inject.py",
                    "golden_d1": "integration/configs/fim_golden_d1.py",
                    "inject_d1": "integration/configs/fim_inject_d1.py"},
        "runtime": {"docker": {"image": "hfim-sim-gem5:23.2.0",
                               "binary": {"gem5": "/opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt"},
                               "root": "/opt/hfim-sim-gem5"}},
    }))
    monkeypatch.setattr(sys.modules[__name__], "_gem5_paths", lambda root: {})
    (tmp_path / "trace.json").write_text(json.dumps({"total_instructions": 1000}))
    with pytest.raises(CampaignSetupError, match="hang_icount_factor: 2.0"):
        _campaign(tmp_path, monkeypatch, hang_icount_factor=2.0, gem5_platform="d1",
                  simulator="hfim-sim-gem5@23.2.0", simulator_manifest=str(manifest),
                  runtime="docker", num_workers=workers, num_injections=2)


@pytest.mark.parametrize("refused_at", ["load", "setup"])
def test_a_refused_hardware_campaign_leaves_the_station_free(tmp_path, monkeypatch, refused_at):
    """Both checks run before the backend's setup (the configuration check
    first, the campaign's at setup), so a refused hardware campaign never
    takes the station lock or connects the board."""
    from pathlib import Path

    from fim.campaigns.register_campaign import RegisterCampaign
    from fim.core.hardware_station import NullConsole, StationLock
    from tests.hardware import conftest as hardware_fixtures
    from tests.hardware.fakes import FakeBoard, FakeClock

    home = hardware_fixtures.hfim_home.__wrapped__(tmp_path, monkeypatch)
    fixture = hardware_fixtures.station.__wrapped__(tmp_path, home)
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump({
        "benchmark": "bench", "seed": 1, "timeout": 10,
        "simulator_backend": "hardware", "board_spec": fixture["board"],
        "elf_path": fixture["elf"], "output_dir": fixture["out"], "golden_dir": fixture["golden"],
        "fault_target": "register", "target_types": ["register"], "target_registers": ["a0"],
        "num_injections": 1, "num_workers": 1, "fault_model": "single_bit_flip",
        "hang_icount_factor": 2.0,
    }))
    station = yaml.safe_load(Path(fixture["board"]).read_text())["hardware"]["station"]
    clock = FakeClock()
    board = FakeBoard(clock)
    controller = HardwareSimulatorController(session_factory=lambda *args: board,
                                             console_factory=lambda spec: NullConsole(),
                                             sleep=clock.sleep, clock=clock)
    monkeypatch.setattr(fim.core, "create_simulator_controller", lambda config: controller)
    if refused_at == "load":
        with pytest.raises(CampaignSetupError, match="hang_icount_factor"):
            RegisterCampaign(str(path))
    else:
        monkeypatch.setattr("fim.utils.config.refuse_unenforced_budget",
                            lambda factor, backend: None)
        campaign = RegisterCampaign(str(path))
        monkeypatch.setattr(campaign, "_bind_golden", lambda: None)
        monkeypatch.setattr(campaign, "_golden_dir", lambda: fixture["golden"])
        try:
            with pytest.raises(CampaignSetupError, match="hang_icount_factor"):
                with campaign:
                    pass
        finally:
            campaign.teardown()
    assert (board.log.count("connect"), board.log.count("load")) == (0, 0)
    with StationLock(station):
        pass
