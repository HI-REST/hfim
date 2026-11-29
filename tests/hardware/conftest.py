# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

import json

import pytest

from tests.hardware.fakes import BOARD_YAML, FakeBoard, FakeClock, write_elf


@pytest.fixture
def hfim_home(tmp_path, monkeypatch):
    home = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(home))
    return home


@pytest.fixture
def station(tmp_path, hfim_home):
    """A board.yaml, an ELF and a hardware golden in a temp tree."""
    board = tmp_path / "board.yaml"
    board.write_text(BOARD_YAML)
    elf = write_elf(str(tmp_path / "bench.elf"))
    golden = tmp_path / "golden" / "bench"
    golden.mkdir(parents=True)
    (golden / "trace.json").write_text(json.dumps({
        "fim_init_icount": 2000, "total_instructions": 10000,
        "hardware_window_seconds": 2.0,
    }))
    out = tmp_path / "out"
    out.mkdir()
    return {"board": str(board), "elf": elf, "golden": str(golden), "out": str(out),
            "dir": tmp_path}


@pytest.fixture
def make_controller(station):
    """A HardwareSimulatorController wired to a FakeBoard."""
    from fim.core.hardware_simulator import HardwareSimulatorController
    from fim.core.hardware_station import NullConsole

    def make(board_kwargs=None, **config):
        clock = FakeClock()
        board = FakeBoard(clock, **(board_kwargs or {}))
        cfg = {
            "simulator_backend": "hardware", "board_spec": station["board"],
            "elf_path": station["elf"], "golden_dir": station["golden"],
            "output_dir": station["out"], "fault_target": "register",
            "fault_model": "single_bit_flip", "num_cores": 4, "target_cluster": 1,
            "observable_outputs": {"variables": [{"name": "result", "type": "uint64_t"}]},
        }
        cfg.update(config)
        ctrl = HardwareSimulatorController(
            session_factory=lambda spec, c, elf: board,
            console_factory=lambda spec: NullConsole(),
            sleep=clock.sleep, clock=clock)
        ctrl.setup(cfg)
        return ctrl, board, clock

    return make
