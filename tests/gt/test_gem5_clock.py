# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""gem5's clock.

The gem5 Golden's wall cap comes from the campaign (its timeout when
numeric, else a gem5-sized cap), not a fixed cap, so a benchmark gem5 needs
long for can still be measured. A gem5 GoldenResult carries its wall time,
which trace.json records and `timeout: auto` scales from, as on QEMU,
rather than falling to its 30 s floor. No
gem5 runs here: subprocess.run and the clock are stand-ins.
"""

import argparse
import json
import logging

import pytest

from fim.core import gem5_controller
from fim.core.clock_view import GEM5_GOLDEN_CAP_S, injection_clock
from fim.core.gem5_controller import GEM5Controller
from tests.gt.test_board_drives_gem5 import _resolve, repo  # noqa: F401


@pytest.fixture
def gem5(monkeypatch):
    """gem5 runs for `seconds` of wall time (the clock steps by it), and
    each run's timeout is recorded."""
    caps = []
    state = {"seconds": 0.0, "now": 1000.0}

    def run(cmd, *a, timeout=None, **k):
        caps.append(timeout)
        state["now"] += state["seconds"]
        return gem5_controller.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gem5_controller.subprocess, "run", run)
    monkeypatch.setattr(gem5_controller.time, "monotonic", lambda: state["now"])
    return caps, state


def _golden(tmp_path, path, timeout=None):
    from fim.scripts.run_golden import _run_gem5_golden
    args = argparse.Namespace(benchmark="fibonacci", output_dir=str(tmp_path / "golden"),
                              gem5_binary=None, gem5_config=None, config_path=str(path),
                              timeout=timeout)
    assert _run_gem5_golden(args, str(tmp_path / "fibonacci_riscv64_gem5.elf"),
                            logging.getLogger("t")) == 0
    return json.loads((tmp_path / "golden" / "fibonacci" / "trace.json").read_text())


# -- the Golden's wall cap -------------------------------------------------------------

def test_the_golden_cap_is_the_campaigns_numeric_timeout(repo, tmp_path, gem5):
    caps, _ = gem5
    path, _ = _resolve(repo, timeout=1200)
    _golden(tmp_path, path)
    assert caps == [1200]


def test_an_auto_timeout_gives_the_golden_a_gem5_sized_cap(repo, tmp_path, gem5):
    caps, _ = gem5
    path, _ = _resolve(repo, timeout="auto")
    _golden(tmp_path, path)
    assert caps == [GEM5_GOLDEN_CAP_S] and GEM5_GOLDEN_CAP_S > 60


def test_an_explicit_golden_timeout_still_wins(repo, tmp_path, gem5):
    caps, _ = gem5
    path, _ = _resolve(repo, timeout=1200)
    _golden(tmp_path, path, timeout=45)
    assert caps == [45]


def test_the_clock_view_rule():
    assert injection_clock({"timeout": 120}).golden_cap(900) == 120.0
    assert injection_clock({"timeout": "auto"}).golden_cap(900) == 900.0
    assert injection_clock({}).golden_cap(900) == 900.0


def test_a_golden_that_outlives_its_cap_says_which_setting_raises_it(tmp_path, monkeypatch):
    def timed_out(cmd, *a, timeout=None, **k):
        raise gem5_controller.subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(gem5_controller.subprocess, "run", timed_out)
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    controller = GEM5Controller(gem5_binary=str(binary), golden_config="/c/fim_golden.py")
    with pytest.raises(RuntimeError, match="numeric timeout in the campaign is also the "
                                           "Golden's wall cap"):
        controller.run_golden(str(tmp_path / "b.elf"), 0, str(tmp_path / "g"), timeout=5)


# -- the Golden's execution time -------------------------------------------------------

def test_a_gem5_golden_result_has_its_execution_time(tmp_path, gem5, monkeypatch):
    _, state = gem5
    state["seconds"] = 12.5
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY"):
        monkeypatch.delenv(var, raising=False)
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    controller = GEM5Controller(gem5_binary=str(binary), golden_config="/c/fim_golden.py")
    result = controller.run_golden(str(tmp_path / "b.elf"), 0, str(tmp_path / "g"))
    assert result.execution_time == 12.5


def test_trace_json_records_it_and_timeout_auto_scales_from_it(repo, gem5):
    from fim.campaigns.base_campaign import BaseCampaign

    class Campaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0, 1, 0)

        def _select_injection_target(self):
            return ("register", "a0")

    _, state = gem5
    state["seconds"] = 40.0
    path, _ = _resolve(repo, timeout="auto", output_dir="results")
    trace = _golden(repo, path)
    assert trace["golden_execution_time"] == 40.0
    elf = repo / "benchmarks" / "fibonacci" / "build" / "fibonacci_riscv64_gem5.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(b"\x7fELF")
    campaign = Campaign(str(path))
    campaign.setup()
    # 1.5 x 40 s, above the 30 s floor: the cap follows the measured Golden.
    assert campaign.golden_execution_time == 40.0
    assert campaign._timeout_s(300) == 60.0
