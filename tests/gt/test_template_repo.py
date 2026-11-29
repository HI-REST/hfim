# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The gem5 template repository.

hfim-template-nezha-c906-gem5 is the nezha C906 on gem5, the twin of
hfim-template-nezha-c906-qemu. Its hfim.yaml pins hfim-sim-gem5 23.0.3, a
core of 1.15 or later and the SDK whose gem5 shim defines fim_breakpoint,
and names no build and no startup: a gem5-se benchmark is a static Linux
program, built for the target the campaign's backend says. Its board.yaml
is the C906 as gem5 builds it (MinorCPU, the C906's L1s, no L2) and passes
check_board_file. Every campaign under campaigns/ resolves as `hfim run`
resolves it, states its simulator_backend and a numeric timeout, never
injection_mode: icount, and names a memory window by a symbol, never by an
address. The Ruby and NVMain campaigns run two harts on gem5-ruby, and the
NVMain config each one names is a file of the repository.

A campaign selects Ruby and NVMain with campaign keys shared through an
included file (campaigns/nvmain.yaml), not with a second board: what a Ruby
or NVMain board would add (coherence:, memory.nvmain_config) is a
description core does not read, so the campaign states those keys either
way. Every board*.yaml the template ships passes check_board_file.

The template checkout is HFIM_GEM5_TEMPLATE_SRC, else the directory beside
this repository, or beside its parent for a worktree (hfim-gt under
FIM-worktrees). A missing checkout fails; it never skips.
"""

import os
import re
import warnings
from pathlib import Path

import pytest
import yaml

from fim.core.configuration.resolver import origin_of
from fim.core.gem5_launch import cache_args, gem5_launch, machine_text
from fim.core.simulator_manifest import core_in_range, sdk_range
from fim.utils.board import check_board_file, gem5_shape
from fim.utils.config import load_config

pytestmark = pytest.mark.maintainer

ROOT = Path(__file__).resolve().parents[2]
NAME = "hfim-template-nezha-c906-gem5"
STATED = ("campaign file", "included file")


def _template() -> Path:
    suffix = ROOT.name[len("hfim"):] if ROOT.name.startswith("hfim-") else ""
    env = os.environ.get("HFIM_GEM5_TEMPLATE_SRC")
    candidates = ([Path(env)] if env else []) + [
        ROOT.parent / NAME, ROOT.parent / f"{NAME}{suffix}", ROOT.parent.parent / NAME]
    return next((c for c in candidates if (c / "hfim.yaml").is_file()), candidates[0]).resolve()


TEMPLATE = _template()


@pytest.fixture(scope="module", autouse=True)
def require_template():
    assert (TEMPLATE / "hfim.yaml").is_file(), (
        f"no {NAME} checkout at {TEMPLATE}; set HFIM_GEM5_TEMPLATE_SRC")


def _read(path: Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def _includes(path: Path) -> list:
    named = _read(path).get("include") or []
    return [(path.parent / p).resolve() for p in ([named] if isinstance(named, str) else named)]


def _files():
    """The campaign files, and the files they include (which name no fault
    and are never run on their own)."""
    every = sorted(p.resolve() for p in (TEMPLATE / "campaigns").rglob("*.yaml"))
    included = {i for p in every for i in _includes(p)}
    return [p for p in every if p not in included], sorted(included)


CAMPAIGNS, INCLUDED = _files()


def _id(path: Path) -> str:
    return str(path.relative_to(TEMPLATE / "campaigns"))


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """No machine state from the person running the test."""
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "hfim-home"))
    for var in ("HFIM_SIM_GEM5", "FIM_GEM5_BINARY", "FIM_GEM5_IMAGE", "HFIM_RUNTIME"):
        monkeypatch.delenv(var, raising=False)


# -- hfim.yaml ------------------------------------------------------------------------

def test_the_template_pins_gem5_23_0_3_core_1_15_and_the_sdk_with_the_gem5_shim():
    manifest = _read(TEMPLATE / "hfim.yaml")
    assert manifest["template"] == NAME
    assert manifest["simulator"] == "hfim-sim-gem5@23.0.3"
    assert core_in_range(manifest["core"], "1.15.0")
    assert not core_in_range(manifest["core"], "1.14.9")
    assert core_in_range(sdk_range(manifest["sdk"]), "1.5.0")
    assert not core_in_range(sdk_range(manifest["sdk"]), "1.4.0")
    assert (TEMPLATE / manifest["board"]).is_file()
    assert "build" not in manifest and "startup" not in manifest


# -- the board ------------------------------------------------------------------------

def test_every_board_passes_check_board_file():
    boards = sorted(TEMPLATE.glob("board*.yaml"))
    assert TEMPLATE / "board.yaml" in boards
    for board in boards:
        check_board_file(str(board))


def test_the_board_is_the_c906_as_gem5_builds_it():
    board = _read(TEMPLATE / "board.yaml")
    assert "emulation" not in board
    shape = gem5_shape({"board_spec": str(TEMPLATE / "board.yaml")})
    assert shape["cpu_model"] == "MinorCPU"
    assert shape["cache_config"] == {"line_size": 64, "l1i_size": "32kB", "l1i_assoc": 2,
                                     "l1d_size": "32kB", "l1d_assoc": 4, "l2_enabled": False}


# -- every campaign ---------------------------------------------------------------------

def test_the_campaigns_are_the_ones_the_template_promises():
    names = {_id(p) for p in CAMPAIGNS}
    for bench in ("fibonacci", "mmult"):
        assert {f"{bench}/{c}.yaml" for c in
                ("register", "memory", "cache_l1d", "cache_l1i", "cache_tag")} <= names
    assert {f"pingpong/{c}.yaml" for c in
            ("ruby_mshr", "ruby_tbe", "ruby_directory", "nvm_tags")} <= names
    for path in INCLUDED:
        assert (TEMPLATE / "campaigns") in path.parents, path
        assert not {"target_types", "fault", "fault_target"} & set(_read(path)), path


@pytest.fixture(params=CAMPAIGNS or [pytest.param(None, id="no-campaigns")], ids=_id)
def campaign(request):
    """A campaign file resolved as `hfim run` resolves it: no refusal, and
    no warning either."""
    assert request.param is not None, f"no campaign files in {TEMPLATE / 'campaigns'}"
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        config = load_config(str(request.param))
    assert [str(w.message) for w in said] == []
    return request.param, config


def test_it_states_its_backend_and_a_numeric_timeout(campaign):
    path, config = campaign
    assert config["simulator_backend"] in ("gem5", "gem5-ruby")
    assert origin_of(config, "simulator_backend").source in STATED
    timeout = config["timeout"]
    assert isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0
    assert origin_of(config, "timeout").source in STATED


def test_it_never_counts_instructions_with_icount(campaign):
    path, config = campaign
    assert config["injection_mode"] != "icount"
    for f in [path] + _includes(path):
        assert _read(f).get("injection_mode") != "icount", f


def _address(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and re.fullmatch(r"\s*(0[xX][0-9a-fA-F]+|\d+)\s*", value) is not None


def test_it_names_memory_by_symbol_never_by_address(campaign):
    path, config = campaign
    for key in ("memory_start", "memory_end", "ruby_target_addr", "inject_at_addr"):
        assert not _address(config.get(key)), (key, config.get(key))
    if config["fault_target"] == "memory":
        assert config.get("target_variable") or config.get("section")


def test_it_runs_on_the_machine_its_memory_system_needs(campaign):
    path, config = campaign
    target = config["fault_target"]
    ruby = config["simulator_backend"] == "gem5-ruby"
    assert ruby == (target.startswith("ruby_") or target == "nvm_tags"), target
    launch = gem5_launch(config)
    line = machine_text(launch, config)
    assert line.startswith("cpu MinorCPU at 1GHz"), line
    assert "L1I 32kB 2-way, L1D 32kB 4-way" in line, line
    if ruby:
        assert int(config["num_cores"]) >= 2
        assert config.get("ruby_target_symbol")
        assert "Ruby's L2" in line and f"{config['num_cores']} harts" in line, line
    else:
        assert "--no-l2" in cache_args(launch.cache_config)
        assert ", no L2," in line and line.endswith("(board.yaml)"), line
    if target == "nvm_tags":
        assert config.get("mem_backend") == "nvmain"
        assert f"NVMain {Path(config['nvmain_config']).name}" in line, line


def test_the_nvmain_config_it_names_is_in_the_repository(campaign):
    path, config = campaign
    if config.get("mem_backend") != "nvmain":
        assert not config.get("nvmain_config")
        return
    named = Path(config["nvmain_config"])
    assert named.is_file(), named
    assert TEMPLATE in named.resolve().parents, named


def test_its_benchmark_is_code_only(campaign):
    path, config = campaign
    bench = TEMPLATE / "benchmarks" / config["benchmark"]
    assert (bench / "main.c").is_file()
    assert not (bench / "fim.yaml").exists()
