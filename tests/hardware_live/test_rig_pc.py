# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The PC trigger on the Spike rig.

progress() runs 7 times on hart 0 only: a PC one hart reaches, so each
hit halts the group from one hart (several harts halting at once lose
stop reports). The golden counts the 7 hits, and an injection
stops on a chosen hit with the whole cluster halted. Needs the rig tools, as
test_rig.py does.
"""

import os
import shutil
import subprocess

import pytest

from tests.hardware_live.probes import installed_probe

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
RIG = os.path.join(ROOT, "tests", "hardware", "rig")
SPIKE = os.environ.get("SPIKE") or shutil.which("spike") or os.path.expanduser("~/opt/spike/bin/spike")

PROBE = installed_probe("hfim-probe-openocd@0.12.0")

pytestmark = pytest.mark.skipif(
    not (os.path.exists(SPIKE) and PROBE and shutil.which("openocd") and shutil.which("gdb-multiarch")
         and shutil.which("riscv64-unknown-elf-gcc")),
    reason="rig tools missing (spike, hfim probe install hfim-probe-openocd@0.12.0, openocd, "
           "gdb-multiarch, riscv64-unknown-elf-gcc)")


@pytest.fixture(scope="module")
def controller(tmp_path_factory):
    import yaml
    from fim.core.hardware_simulator import HardwareSimulatorController
    subprocess.run(["make", "-s", "-C", os.path.join(RIG, "bench")], check=True)
    subprocess.run([os.path.join(RIG, "spike-power-cycle.sh")], check=True,
                   env=dict(os.environ, SPIKE=SPIKE))
    out = tmp_path_factory.mktemp("rig-pc")
    mp = pytest.MonkeyPatch()
    mp.setenv("HFIM_HOME", str(out / "home"))
    with open(os.path.join(RIG, "campaign_pc.yaml")) as fh:
        cfg = yaml.safe_load(fh)
    cfg.update({"elf_path": os.path.join(RIG, "bench", "rig_bench.elf"),
                "board_spec": os.path.join(RIG, "board.yaml"),
                "probe_manifest": PROBE,
                "golden_dir": str(out / "golden"), "output_dir": str(out / "results")})
    os.makedirs(cfg["golden_dir"]), os.makedirs(cfg["output_dir"])
    ctrl = HardwareSimulatorController()
    ctrl.setup(cfg)
    yield ctrl
    ctrl.cleanup()
    mp.undo()
    subprocess.run(["pkill", "-f", "[s]pike .*--rbb-port=9824"])


@pytest.fixture(scope="module")
def golden(controller):
    return controller.run_golden(timeout=60)


def test_golden_counts_7_group_stops_at_progress(controller, golden):
    pc = controller.injection_pc()
    assert golden.trace["window_hits"] == {hex(pc): 7}
    assert golden.trace["window_hits_capped"] is False
    assert golden.trace["window_hits_simultaneous"] is False


def test_injection_stops_on_the_chosen_hit(controller, golden):
    from unittest.mock import MagicMock
    pc = controller.injection_pc()
    controller.select_injection_core(1)
    controller.prepare_injection(MagicMock(hit_instance=4))
    controller.inject_register_fault("t6", 1 << 4, instruction_count=pc)
    run = controller.continue_and_wait(timeout=60)
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    assert rep["pc"] == hex(pc) and rep["hit_instance"] == 4
    assert rep["threads_at_pc"]
    harts = rep["harts_at_halt"]
    assert sorted(harts) == ["1", "2", "3", "4"]
    assert pc in {h["pc"] for h in harts.values()}, harts
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 4)
    assert run.completed and run.exit_code == 0


def test_hit_past_the_last_is_refused(controller, golden):
    from unittest.mock import MagicMock
    pc = controller.injection_pc()
    controller.prepare_injection(MagicMock(hit_instance=9))
    controller.inject_register_fault("t6", 1, instruction_count=pc)
    run = controller.continue_and_wait(timeout=60)
    assert run.error_message.startswith("infrastructure failure:"), run.error_message
    assert "before hit 9" in run.error_message and "7 times" in run.error_message
