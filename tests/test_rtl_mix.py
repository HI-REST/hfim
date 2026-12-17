# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A campaign and a package of different backends are refused, both ways,
before anything runs: an RTL campaign pinned to a QEMU package, and a QEMU
campaign pinned to the RTL package."""
from unittest.mock import patch

import pytest
import yaml

from fim.core.rtl_simulator import RTLSetupError, RTLSimulatorController
from tests.rtl_support import SUM_ELF, manifest, package_checkout


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(h))
    for var in ("HFIM_RUNTIME", "HFIM_SIM_RTL", "HFIM_SIM_QEMU"):
        monkeypatch.delenv(var, raising=False)
    return h


def _register(home, data):
    d = home / "simulators" / data["name"] / str(data["version"])
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.yaml").write_text(yaml.safe_dump(data))


def test_an_rtl_campaign_refuses_a_qemu_package(home, tmp_path):
    _register(home, {"name": "hfim-sim-qemu", "version": "9.2.3", "core": ">=1.0,<2",
                     "backends": ["qemu"],
                     "runtime": {"docker": {"image": "hfim-sim-qemu:9.2.3",
                                            "binary": {"riscv64": "/opt/qemu/bin/qemu"}}}})
    cfg = {"benchmark": "sum", "simulator": "hfim-sim-qemu@9.2.3", "simulator_backend": "rtl",
           "target_types": ["register"], "target_registers": ["all"],
           "fault_model": "single_bit_flip", "elf_path": str(SUM_ELF),
           "observable_outputs": {"variables": [{"name": "result"}]},
           "output_dir": str(tmp_path / "out")}
    with pytest.raises(RTLSetupError, match=r"hfim-sim-qemu@9.2.3 does not declare backend "
                                            r"'rtl' in its manifest \(backends: \['qemu'\]\)"):
        RTLSimulatorController().setup(cfg)


@patch("fim.campaigns.base_campaign.QEMUController")
@patch("fim.campaigns.base_campaign.GDBController")
@patch("fim.campaigns.base_campaign.CheckpointManager")
def test_a_qemu_campaign_refuses_the_rtl_package(_ckpt, _gdb, qemu_cls, home, tmp_path,
                                                 monkeypatch):
    from fim.campaigns.base_campaign import BaseCampaign, CampaignSetupError
    package_checkout()
    data = manifest()
    _register(home, data)
    monkeypatch.chdir(tmp_path)

    class Campaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

        def _select_injection_target(self):
            return ("register", "x10")

    cfg = tmp_path / "campaign.yaml"
    cfg.write_text(yaml.safe_dump({
        "benchmark": "sum", "simulator": f"rtl@{data['version']}", "injection_mode": "timer",
        "seed": 1, "num_injections": 1, "target_types": ["register"],
        "target_registers": ["x10"], "fault_model": "single_bit_flip", "timeout": 10,
        "output_dir": "results", "elf_path": str(SUM_ELF)}))
    with pytest.raises(CampaignSetupError, match=r"\['rtl'\] in its manifest, not qemu"):
        Campaign(str(cfg)).setup()
    qemu_cls.assert_not_called()
