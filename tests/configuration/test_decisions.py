# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Key Schema's classification decisions, through the real loader on
real files."""

import glob
import warnings
from pathlib import Path

import pytest
import yaml

from fim.core.configuration import schema
from fim.utils.config import (ConfigValidationError, expand_batch,
                              load_config)

ROOT = Path(__file__).resolve().parents[2]
BASE = {"benchmark": "app", "seed": 1, "num_injections": 2, "target_types": ["register"],
        "target_registers": ["a0"], "fault_model": "single_bit_flip", "timeout": 10}


def _repo(tmp_path, campaign=None, included=None):
    """A campaign, and with `included` the file it includes:
    campaigns/app/app.yaml, the settings every campaign of app shares."""
    (tmp_path / "campaigns").mkdir(exist_ok=True)
    campaign = {**BASE, **(campaign or {})}
    if included is not None:
        (tmp_path / "campaigns" / "app").mkdir(parents=True, exist_ok=True)
        (tmp_path / "campaigns" / "app" / "app.yaml").write_text(yaml.safe_dump(included))
        campaign["include"] = "app/app.yaml"
    (tmp_path / "campaigns" / "c.yaml").write_text(yaml.safe_dump(campaign))
    return str(tmp_path / "campaigns" / "c.yaml")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)


# -- 11: an Operator Override that disagrees with a stated value ---------------

def test_optflag_disagreeing_with_the_campaign_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTFLAG", "O3")
    with pytest.raises(ConfigValidationError, match="OPTFLAG=O3 .* build_optflag: O2 in the campaign"):
        load_config(_repo(tmp_path, {"build_optflag": "O2"}))


def test_optflag_disagreeing_with_an_included_file_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTFLAG", "O3")
    with pytest.raises(ConfigValidationError, match="build_optflag: O1 in campaigns/app/app.yaml"):
        load_config(_repo(tmp_path, included={"build_optflag": "O1"}))


def test_optflag_agreeing_or_alone_loads(tmp_path, monkeypatch):
    monkeypatch.setenv("OPTFLAG", "-O2")
    assert load_config(_repo(tmp_path, {"build_optflag": "O2"}))["build_optflag"] == "O2"
    assert "build_optflag" not in load_config(_repo(tmp_path))


def test_a_neutral_override_wins_over_the_campaign(tmp_path, monkeypatch):
    from fim.core.results_store import FileStore, store_from_config
    from fim.core.simulator_manifest import simulator_form
    monkeypatch.setenv("HFIM_RESULTS_STORE", f"file://{tmp_path}")
    assert isinstance(store_from_config({"results_store": "ssh://h/p"}), FileStore)
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    assert simulator_form("hfim-sim-qemu", {}, {"runtime": "docker"}) == ("native", "HFIM_RUNTIME")


# -- 12: unknown keys in every Source --------------------------------------------

def test_an_unknown_key_in_a_batch_layer_is_refused():
    with pytest.raises(ConfigValidationError, match="unknown key 'frobnicate'"):
        expand_batch({"defaults": {**BASE, "frobnicate": 1}, "campaigns": [{"benchmark": "a"}]})


def test_the_batch_vocabulary_is_declared():
    defaults = {k: v for k, v in BASE.items() if k != "num_injections"}
    entries = expand_batch({"defaults": {**defaults, "injections": 5, "workers": 3},
                            "campaigns": [{"benchmark": "a"}]})
    assert entries[0]["num_injections"] == 5 and entries[0]["num_workers"] == 3


# -- 15: a Setting of another backend ------------------------------------------

@pytest.mark.parametrize("key,value,backend", [
    ("cpu_model", "MinorCPU", "qemu"),
    ("mem_backend", "nvmain", "qemu"),
    ("qemu_machine", "virt", "gem5"),
    ("serial_pty", True, "gem5"),
    ("hardware_trigger", "breakpoint", "qemu"),
])
def test_a_result_changing_setting_of_another_backend_is_refused(tmp_path, key, value, backend):
    with pytest.raises(ConfigValidationError, match=f"{key} applies to the .* runs on {backend}"):
        load_config(_repo(tmp_path, {key: value, "simulator_backend": backend}))


def test_a_neutral_setting_of_another_backend_is_dropped(tmp_path):
    with pytest.warns(UserWarning, match="gdb_port applies to the qemu backend"):
        loaded = load_config(_repo(tmp_path, {"gdb_port": 5555, "simulator_backend": "gem5"}))
    assert loaded["gdb_port"] != 5555


def test_a_value_that_asks_for_nothing_is_not_refused(tmp_path):
    loaded = load_config(_repo(tmp_path, {"serial_pty": False, "qemu_args": [],
                                          "simulator_backend": "gem5"}))
    assert loaded["serial_pty"] is False


def test_a_setting_of_its_own_backend_loads(tmp_path):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        loaded = load_config(_repo(tmp_path, {"cpu_model": "MinorCPU", "simulator_backend": "gem5-ruby"}))
    assert loaded["cpu_model"] == "MinorCPU"


def test_an_included_key_of_another_backend_names_its_file(tmp_path):
    with pytest.raises(ConfigValidationError, match=r"serial_pty \(from campaigns/app/app.yaml\)"):
        load_config(_repo(tmp_path, {"simulator_backend": "gem5"}, included={"serial_pty": True}))


# -- 17: how the benchmark talks to the world, shared by an included file --------

def test_serial_keys_come_from_an_included_file(tmp_path):
    loaded = load_config(_repo(tmp_path, included={
        "serial_pty": True, "serial_feeder_cmd": "python3 f.py --pty {pty}"}))
    assert loaded["serial_pty"] is True and loaded["serial_feeder_cmd"].startswith("python3")


@pytest.mark.parametrize("name", ["mmult_memory_gem5", "mmult", "quicksort_dmr", "sum"])
def test_the_core_campaigns_load_without_a_warning(name, monkeypatch):
    monkeypatch.chdir(ROOT)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        load_config(f"fim/configs/{name}.yaml")


# -- 18: the coherence section of the Ruby board ---------------------------------

def test_the_ruby_board_loads(monkeypatch):
    from fim.utils.board import check_board_file
    monkeypatch.chdir(ROOT)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        check_board_file("fim/configs/boards/xuantie_c906_ruby_nvmain.yaml")
    assert "coherence" in schema.BOARD_DESCRIPTIVE_SECTIONS


# board_spec_schema.yaml describes the board format; it is not a board.
BOARDS = sorted(b for b in glob.glob(str(ROOT / "fim/configs/boards/*.yaml"))
                if not b.endswith("board_spec_schema.yaml"))


@pytest.mark.parametrize("board", BOARDS)
def test_every_core_board_loads(board):
    from fim.utils.board import check_board_file
    check_board_file(board)


@pytest.mark.parametrize("backend", ["gem5", "gem5-ruby", "ovp", "hardware", "rtl"])
@pytest.mark.parametrize("per_variable", [False, True])
def test_readback_requires_qemu(tmp_path, backend, per_variable):
    variable = {"name": "result"}
    outputs = {"variables": [variable]}
    (variable if per_variable else outputs)["record_at_injection"] = True
    with pytest.raises(ConfigValidationError, match="record_at_injection.*QEMU"):
        load_config(_repo(tmp_path, {"simulator_backend": backend, "observable_outputs": outputs}))


def test_disabled_readback_keeps_gem5_observables(tmp_path):
    outputs = {"record_at_injection": False,
               "variables": [{"name": "result", "record_at_injection": False}]}
    assert load_config(_repo(tmp_path, {"simulator_backend": "gem5",
                                        "observable_outputs": outputs}))["observable_outputs"] == outputs
