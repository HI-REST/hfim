# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The hardware backend on a physical ESP32-C3.

The board is an ESP32-C3 Super Mini on its built-in USB-Serial/JTAG,
driven by Espressif's OpenOCD (hfim-probe-openocd-esp32) and gdb-multiarch,
with tests/hardware/esp32c3/bench flashed (flash.sh). Needs the board on
USB; without it the test skips.
"""

import glob
import os
import shutil

import pytest

from tests.hardware_live.probes import installed_probe

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
STATION = os.path.join(ROOT, "tests", "hardware", "esp32c3")
ELF = os.path.join(STATION, "bench", "build", "c3_bench.elf")
PROBE = installed_probe("hfim-probe-openocd-esp32@0.12.0-esp32-20260831")


def _board_present() -> bool:
    for dev in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            if open(dev).read().strip() == "303a":
                return True
        except OSError:
            pass
    return False


pytestmark = pytest.mark.skipif(
    not (_board_present() and PROBE and shutil.which("gdb-multiarch")
         and os.path.exists(ELF)),
    reason="ESP32-C3 station missing (board on USB, hfim probe install "
           "hfim-probe-openocd-esp32@0.12.0-esp32-20260831, gdb-multiarch, built bench)")


@pytest.fixture(scope="module")
def controller(tmp_path_factory):
    import yaml
    from fim.core.hardware_simulator import HardwareSimulatorController
    out = tmp_path_factory.mktemp("c3")
    mp = pytest.MonkeyPatch()
    mp.setenv("HFIM_HOME", str(out / "home"))
    with open(os.path.join(STATION, "campaign.yaml")) as fh:
        cfg = yaml.safe_load(fh)
    cfg.update({"elf_path": ELF, "board_spec": os.path.join(STATION, "board.yaml"),
                "probe_manifest": PROBE,
                "golden_dir": str(out / "golden"), "output_dir": str(out / "results")})
    os.makedirs(cfg["golden_dir"]), os.makedirs(cfg["output_dir"])
    ctrl = HardwareSimulatorController()
    ctrl.setup(cfg)
    yield ctrl
    ctrl.cleanup()
    mp.undo()


@pytest.fixture(scope="module")
def golden(controller):
    return controller.run_golden(timeout=30)


def test_golden_is_rate_calibrated_and_stable(controller, golden):
    t = golden.trace
    assert t["hardware_window_calibrated"] is True
    assert t["hardware_window_spread_seconds"] < 0.02
    assert t["hardware_stop_latency_seconds"] > 0
    # The C3's counter goes on while halted; the golden measured it.
    assert all(r["halted_rate_per_s"] > 0 for r in t["hardware_runs"][1:])
    assert golden.observable_state["variables"]["result"] is not None


def test_bit_31_of_a_32_bit_register_reads_back(controller, golden):
    assert controller.bit_width_cap("register") == 32
    mid = (golden.fim_init_icount + golden.total_instructions) // 2
    controller.inject_register_fault("t6", 1 << 31, instruction_count=mid)
    run = controller.continue_and_wait(timeout=30)
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    assert rep["counter"] == "mpccr"
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 31)
    assert abs(rep["delay_after_resume_s"] - rep["delay_planned_s"]) < 0.005
    assert run.completed and run.exit_code == 0


def test_a_flip_in_the_observable_survives_to_the_end(controller, golden):
    """result[] is XOR-accumulated, so a bit flipped in it mid-run stays:
    the run completes and its observable differs from the golden."""
    from fim.utils.elf_parser import ELFParser
    addr = ELFParser(ELF).get_object_symbol("result")[0] + 5 * 4
    mid = (golden.fim_init_icount + golden.total_instructions) // 2
    controller.inject_memory_fault(addr, 1 << 3, size=4, instruction_count=mid)
    run = controller.continue_and_wait(timeout=30)
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 3)
    assert run.completed
    got = controller.last_observed_state().to_dict()["variables"]["result"]
    assert got != golden.observable_state["variables"]["result"]
