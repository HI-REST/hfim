# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A budget the backend cannot enforce is refused before the board is
touched: hfim run and hfim prepare both stop at the configuration, before
the station lock and the golden measurement."""

import sys
from pathlib import Path

import pytest
import yaml

from fim import cli
from fim.core import hardware_simulator
from fim.core.hardware_station import NullConsole, StationLock
from tests.artifacts.realrepo import RealRepo
from tests.hardware.fakes import BOARD_YAML, FakeBoard, FakeClock, write_elf


@pytest.mark.parametrize("entry", ["run", "prepare"])
def test_unsupported_budget_is_refused_before_hardware_golden(tmp_path, monkeypatch, capsys, entry):
    repo = RealRepo(tmp_path, monkeypatch, kind="sdk")
    repo.board = yaml.safe_load(BOARD_YAML)
    repo.board["board"] = {"name": "Fixture station", "architecture": "riscv64"}
    repo.write_board()
    path = repo.campaign(
        simulator_backend="hardware", simulator=None, qemu_machine=None, num_cores=None,
        injection_mode="timer", num_injections=1, target_registers=["a0"],
        elf_path=repo.elf,
        observable_outputs={"variables": [{"name": "result", "type": "uint64_t"}]},
    )
    elf = repo.root / repo.elf
    elf.parent.mkdir(parents=True, exist_ok=True)
    write_elf(str(elf))
    service, request = repo.svc(), repo.request()
    loaded = service.loader.load(path)
    service.store.publish_build_record(
        service.outputs.build_dir(loaded), service.program.build_target(loaded),
        service.record("build", request),
    )
    # This project has a valid build and needs its first golden. The
    # factor goes in after the build record, which loads the campaign.
    config = yaml.safe_load(Path(path).read_text())
    config["hang_icount_factor"] = 2.0
    Path(path).write_text(yaml.safe_dump(config))
    clock = FakeClock()
    board = FakeBoard(clock)

    class FixtureController(hardware_simulator.HardwareSimulatorController):
        def __init__(self):
            super().__init__(session_factory=lambda *args: board,
                             console_factory=lambda spec: NullConsole(),
                             sleep=clock.sleep, clock=clock)

    monkeypatch.setattr(hardware_simulator, "HardwareSimulatorController", FixtureController)
    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    monkeypatch.setattr(sys, "argv", list(sys.argv))
    acquired = []
    real_acquire = StationLock.acquire

    def record_acquire(lock):
        result = real_acquire(lock)
        acquired.append(lock.station)
        return result

    monkeypatch.setattr(StationLock, "acquire", record_acquire)
    argv = (["run", "--local", "--no-install", str(path)] if entry == "run"
            else ["prepare", str(path), "--json"])
    try:
        code = cli.main(argv)
    except SystemExit as error:
        code = error.code
    assert (acquired, board.log.count("connect"), board.log.count("load")) == ([], 0, 0)
    assert code != 0
    printed = capsys.readouterr()
    assert "hang_icount_factor: 2.0 needs a backend" in printed.out + printed.err
    assert "Traceback" not in printed.out + printed.err
