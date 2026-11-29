# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One GDB connection per hart on the Spike rig.

The rig's four harts are four OpenOCD targets with a GDB port each and no
halt group (tests/hardware/rig/spike-per-hart.cfg), as on a board whose
vendor OpenOCD leaves `target smp` off. hfim halts and resumes the harts
itself (fim/core/hardware_cluster.py). rig_bench_all.elf calls progress()
7 times on every hart in near lockstep, so the harts reach the injection
PC together: the case that lost stop reports behind OpenOCD's halt group.
Needs the rig tools and a RISC-V OpenOCD that sets Spike's triggers
(the probe package hfim-probe-openocd-esp32); without them the test skips.
"""

import os
import shutil
import subprocess
from unittest.mock import MagicMock

import pytest

from tests.hardware_live.probes import installed_probe

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
RIG = os.path.join(ROOT, "tests", "hardware", "rig")
SPIKE = os.environ.get("SPIKE") or shutil.which("spike") or os.path.expanduser("~/opt/spike/bin/spike")
PROBE = installed_probe("hfim-probe-openocd-esp32@0.12.0-esp32-20260831")

pytestmark = pytest.mark.skipif(
    not (os.path.exists(SPIKE) and PROBE and shutil.which("gdb-multiarch")
         and shutil.which("riscv64-unknown-elf-gcc")),
    reason="per-hart rig tools missing (spike, hfim probe install "
           "hfim-probe-openocd-esp32@0.12.0-esp32-20260831, gdb-multiarch, "
           "riscv64-unknown-elf-gcc)")

ARRIVALS = 28   # 7 calls of progress() on each of 4 harts


def _controller(out):
    import yaml
    from fim.core.hardware_simulator import HardwareSimulatorController
    with open(os.path.join(RIG, "campaign_per_hart.yaml")) as fh:
        cfg = yaml.safe_load(fh)
    cfg.update({"elf_path": os.path.join(RIG, "bench", "rig_bench_all.elf"),
                "board_spec": os.path.join(RIG, "board-per-hart.yaml"),
                "probe_manifest": PROBE,
                "golden_dir": str(out / "golden"), "output_dir": str(out / "results")})
    os.makedirs(cfg["golden_dir"], exist_ok=True), os.makedirs(cfg["output_dir"], exist_ok=True)
    ctrl = HardwareSimulatorController()
    ctrl.setup(cfg)
    return ctrl


@pytest.fixture(scope="module")
def rig(tmp_path_factory):
    subprocess.run(["make", "-s", "-C", os.path.join(RIG, "bench")], check=True)
    subprocess.run([os.path.join(RIG, "spike-power-cycle.sh")], check=True,
                   env=dict(os.environ, SPIKE=SPIKE))
    out = tmp_path_factory.mktemp("rig-per-hart")
    mp = pytest.MonkeyPatch()
    mp.setenv("HFIM_HOME", str(out / "home"))
    yield out
    mp.undo()
    subprocess.run(["pkill", "-f", "[s]pike .*--rbb-port=9824"])


@pytest.fixture(scope="module")
def controller(rig):
    ctrl = _controller(rig)
    yield ctrl
    ctrl.cleanup()


@pytest.fixture(scope="module")
def golden(controller):
    return controller.run_golden(timeout=60)


def test_golden_counts_every_arrival_the_same_on_every_run(controller, golden):
    """28 arrivals at the shared PC, and the same 28 on two more counts:
    the number does not depend on how the harts line up."""
    pc = controller.injection_pc()
    assert golden.trace["window_hits"] == {hex(pc): ARRIVALS}
    assert golden.trace["window_hits_capped"] is False
    assert golden.trace["window_hits_simultaneous"] is True
    for _ in range(2):
        assert controller._count_pc_hits(60)[1] == ARRIVALS


def test_injection_at_a_shared_pc_stops_on_the_chosen_arrival(controller, golden):
    pc = controller.injection_pc()
    controller.select_injection_core(2)
    controller.prepare_injection(MagicMock(hit_instance=13))
    controller.inject_register_fault("t6", 1 << 4, instruction_count=pc)
    run = controller.continue_and_wait(timeout=60)
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    assert rep["pc"] == hex(pc) and rep["hit_instance"] == 13 and rep["threads_at_pc"]
    harts = rep["harts_at_halt"]
    assert sorted(harts) == ["1", "2", "3", "4"] and all(h["pc"] for h in harts.values())
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 4)
    assert run.completed and run.exit_code == 0


def test_time_trigger_halts_every_hart_through_its_own_connection(controller, golden):
    controller.config["hardware_trigger"] = "time"     # same station, same golden
    try:
        mid = (golden.fim_init_icount + golden.total_instructions) // 2
        controller.select_injection_core(3)
        controller.inject_register_fault("t6", 1 << 6, instruction_count=mid)
        run = controller.continue_and_wait(timeout=60)
    finally:
        controller.config.pop("hardware_trigger")
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    assert rep["trigger"] == "time" and 0 < rep["halt_spread_s"] < 1.0
    assert sorted(rep["harts_at_halt"]) == ["1", "2", "3", "4"]
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 6)
    assert run.completed and run.exit_code == 0
