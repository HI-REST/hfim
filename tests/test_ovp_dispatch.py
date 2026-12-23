# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Which controller and loop an OVP campaign gets, and how a Server
schedules it."""
import pytest

import fim.core as core
from fim.core import JOB_GRANULARITY, CampaignSetupError, job_granularity
from fim.core.ovp_simulator import OVPSimulatorController
from fim.core.simulator_controller import SimulatorController
from tests.ovp_support import install_package, ovp_config
from tests.test_ovp_outputs import _repo, _run


def test_factory_selects_ovp(tmp_path, monkeypatch):
    """ovp gets the OVP controller; a plan it cannot run is refused by
    the factory before a controller exists; QEMU is untouched."""
    install_package(tmp_path, monkeypatch)
    c = core.create_simulator_controller(ovp_config(tmp_path))
    assert isinstance(c, OVPSimulatorController)
    with pytest.raises(CampaignSetupError, match="injects register and memory faults"):
        core.create_simulator_controller(dict(ovp_config(tmp_path), target_types=["cache_l1d"]))
    q = core.create_simulator_controller({"target_types": ["register"]})
    assert type(q).__name__ == "QEMUSimulatorController"


def test_run_does_not_use_gem5_loop(tmp_path, monkeypatch):
    """BaseCampaign.run routes the OVP controller (injection_loop
    "replay") to the replay loop: no gem5 loop, producers or prerun."""
    import fim.campaigns.base_campaign as bc
    from fim.campaigns.register_campaign import RegisterCampaign

    install_package(tmp_path, monkeypatch, {"golden_count": 1200, "init_count": 40})
    root, elf = _repo(tmp_path)
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr

    def forbidden(*a, **kw):
        raise AssertionError("the gem5 path was entered for an OVP campaign")
    monkeypatch.setattr(bc.BaseCampaign, "_run_gem5_campaign", forbidden)
    monkeypatch.setattr(bc.BaseCampaign, "_gem5_parallel_prerun", forbidden)
    monkeypatch.setattr("fim.core.gem5_producers.populate_result_from_m5out", forbidden)
    monkeypatch.chdir(root)
    c = RegisterCampaign(str(root / "campaigns" / "ovp.yaml"))
    # The runner binds the Golden (run_campaign does it before run()).
    c.run_context.golden_dir = str(next((root / "golden").rglob("trace.json")).parent)
    results = c.run()
    assert [r.injection_id for r in results] == [1, 2, 3]
    assert all(r.completed for r in results)
    assert isinstance(c._sim_controller, OVPSimulatorController)


def test_existing_backends_unchanged():
    """gem5 and hardware keep the staged loop; QEMU and hardware keep
    Injection Jobs; gem5 keeps one Campaign Job."""
    from fim.core.gem5_simulator import Gem5SimulatorController
    from fim.core.hardware_simulator import HardwareSimulatorController
    assert SimulatorController.injection_loop == "staged"
    assert Gem5SimulatorController.injection_loop == "staged"
    assert HardwareSimulatorController.injection_loop == "staged"
    for backend, shape in (("qemu", "injections"), ("hardware", "injections"),
                           ("gem5", "campaign"), ("gem5-ruby", "campaign")):
        assert job_granularity({"simulator_backend": backend}) == shape, backend
    assert job_granularity({}) == "injections"


def test_job_granularity_capability():
    """JOB_GRANULARITY is the one source the Server reads: OVP and RTL run
    as Injection Jobs, as the Server has scheduled them (its v1 API asked
    only whether the backend was gem5), and no controller class carries a
    second copy that could disagree."""
    from fim.core import controller_class
    assert job_granularity({"simulator_backend": "ovp"}) == "injections"
    assert job_granularity({"simulator_backend": "rtl"}) == "injections"
    assert OVPSimulatorController.injection_loop == "replay"
    for backend in ("qemu", "gem5", "hardware", "ovp", "rtl"):
        assert not hasattr(controller_class(backend), "job_granularity"), backend
    assert set(JOB_GRANULARITY.values()) <= {"campaign", "injections"}
