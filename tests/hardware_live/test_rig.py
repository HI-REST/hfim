# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The hardware backend against a real GDB server with no board.

Spike (four harts, --rbb-port) plays the board, the system OpenOCD
attaches over remote_bitbang with the harts in one halt group, and
gdb-multiarch drives it through the same HardwareSimulatorController a
physical board uses. Needs spike, openocd, gdb-multiarch and
riscv64-unknown-elf-gcc on PATH (or SPIKE=<path>); without them the test
skips.
"""

import json
import os
import shutil
import subprocess
import time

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


def _power_cycle():
    env = dict(os.environ, SPIKE=SPIKE)
    subprocess.run([os.path.join(RIG, "spike-power-cycle.sh")], check=True, env=env)


@pytest.fixture(scope="module")
def rig(tmp_path_factory):
    subprocess.run(["make", "-s", "-C", os.path.join(RIG, "bench")], check=True)
    _power_cycle()
    out = tmp_path_factory.mktemp("rig")
    yield out
    subprocess.run(["pkill", "-f", "[s]pike .*--rbb-port=9824"])


def _config(out, **extra):
    import yaml
    with open(os.path.join(RIG, "campaign.yaml")) as fh:
        cfg = yaml.safe_load(fh)
    cfg.update({
        "elf_path": os.path.join(RIG, "bench", "rig_bench.elf"),
        "board_spec": os.path.join(RIG, "board.yaml"),
        "probe_manifest": PROBE,
        "golden_dir": str(out / "golden"), "output_dir": str(out / "results"),
    })
    cfg.update(extra)
    os.makedirs(cfg["golden_dir"], exist_ok=True)
    os.makedirs(cfg["output_dir"], exist_ok=True)
    return cfg


@pytest.fixture(scope="module")
def controller(rig, monkeypatch_module):
    from fim.core.hardware_simulator import HardwareSimulatorController
    monkeypatch_module.setenv("HFIM_HOME", str(rig / "home"))
    ctrl = HardwareSimulatorController()
    ctrl.setup(_config(rig))
    yield ctrl
    ctrl.cleanup()


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def golden(controller, rig):
    g = controller.run_golden(timeout=60)
    with open(os.path.join(rig, "golden", "trace.json"), "w") as fh:
        json.dump(g.trace, fh)
    return g


def test_golden_is_stable_and_counts_all_harts(golden):
    assert golden.trace["golden_repeats"] == 3
    assert golden.trace["hardware_window_seconds"] > 0
    assert golden.total_instructions > golden.fim_init_icount > 0
    values = golden.observable_state["variables"]["result"]
    assert values is not None


def test_halt_group_stops_every_hart(controller, golden):
    controller.select_injection_core(2)
    controller.inject_register_fault("t6", 1 << 7, instruction_count=
                                     (golden.fim_init_icount + golden.total_instructions) // 2)
    run = controller.continue_and_wait(timeout=60)
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    harts = rep["harts_at_halt"]
    assert sorted(harts) == ["1", "2", "3", "4"]
    assert all(h["pc"] and h["counter"] for h in harts.values())
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 7)
    assert run.completed and run.exit_code == 0


def test_memory_fault_is_written_and_masked_by_the_later_store(controller, golden):
    """Mid-run, flip a bit of result[1]. Hart 1 stores its final value
    there at the end of its work, so the flip is overwritten: the write
    goes through the debug port and the run ends equal to the golden."""
    from fim.utils.elf_parser import ELFParser
    addr = ELFParser(controller._elf_path).get_object_symbol("result")[0] + 8
    controller.select_injection_core(0)
    controller.inject_memory_fault(addr, 1 << 3, size=8, instruction_count=
                                   (golden.fim_init_icount + golden.total_instructions) // 2)
    run = controller.continue_and_wait(timeout=60)
    rep = run.stats["injection_report"]
    assert "error" not in rep, rep
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 3)
    assert run.completed and run.exit_code == 0
    state = controller.last_observed_state().to_dict()
    assert state["variables"] == golden.observable_state["variables"]


def test_hard_reset_recovers_a_dead_board(controller, golden):
    subprocess.run(["pkill", "-f", "[s]pike .*--rbb-port=9824"])
    time.sleep(0.5)
    controller.inject_register_fault("t5", 1, instruction_count=golden.fim_init_icount)
    run = controller.continue_and_wait(timeout=60)
    rep = run.stats["injection_report"]
    assert rep.get("reset") == "hard", rep
    assert run.completed
