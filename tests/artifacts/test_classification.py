# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Key Classification and the Environment Inputs."""
import re
from pathlib import Path

from fim.core.artifacts import ENVIRONMENT_INPUTS, Group, classify, unclassified
from fim.core.artifacts.classification import (BOARD_CLASSIFICATION, CONFIG_CLASSIFICATION,
                                               PATH_SETTINGS, TEMPLATE_CLASSIFICATION, keys_in)
from fim.utils.config import KNOWN_CONFIG_KEYS
from tests.artifacts.conftest import keys

BOARD_PY = Path(__file__).resolve().parents[2] / "fim" / "utils" / "board.py"


def board_properties_read_by_core():
    """Every board.yaml property fim/utils/board.py reads, as section.key."""
    src = BOARD_PY.read_text()
    # _section(<the config or its BoardSettings>, "cpu").get("clusters")
    found = set(re.findall(r'_section\((?:[^()]|\([^()]*\))*, "(\w+)"\)\.get\("(\w+)"', src))
    # `emu = _section(s, "emulation")` then emu.get("...")
    found |= {("emulation", k) for k in re.findall(r'\bemu\.get\("(\w+)"', src)}
    return {f"{s}.{k}" for s, k in found}


def test_every_key_has_exactly_one_group():
    for scope, table in (("config", CONFIG_CLASSIFICATION), ("board", BOARD_CLASSIFICATION),
                         ("template", TEMPLATE_CLASSIFICATION)):
        assert all(isinstance(g, Group) for g in table.values())
        # One group per key: the groups partition the table.
        per_group = [set(keys_in(g, scope)) for g in Group]
        assert sum(len(s) for s in per_group) == len(table)
        assert set().union(*per_group) == set(table)
    # A path setting is fingerprinted by content in exactly one place.
    assert PATH_SETTINGS <= set(CONFIG_CLASSIFICATION)


def test_an_unclassified_key_counts_as_execution_setup(repo, svc):
    assert classify("my_new_flag") is Group.EXECUTION_SETUP
    assert classify("cpu.vector_unit", "board") is Group.EXECUTION_SETUP
    before = keys(svc, repo)
    repo.campaign(my_new_flag=True)
    after = keys(svc, repo)
    assert after["build"] == before["build"]
    assert after["golden"] != before["golden"]


def test_every_key_classified():
    assert "results_store" in KNOWN_CONFIG_KEYS
    assert unclassified(KNOWN_CONFIG_KEYS) == []
    props = board_properties_read_by_core()
    assert {"cpu.clusters", "emulation.exit_device", "emulation.boot_seconds"} <= props
    assert unclassified(props, "board") == []
    assert classify("results_store") is Group.NEUTRAL
    assert classify("emulation.boot_seconds", "board") is Group.NEUTRAL
    assert classify("memory_map.ddr", "board") is Group.NEUTRAL
    assert classify("toolchain", "template") is Group.PROGRAM


def test_environment_inputs_are_public_and_are_all_that_is_read(repo, svc):
    assert set(ENVIRONMENT_INPUTS) == {"OPTFLAG", "HFIM_NO_ONE_INSN_PER_TB"}
    for name in ("ZEPHYR_BASE", "XPACK_CC_DIR", "ZEPHYR_SDK_INSTALL_DIR", "HFIM_HOME",
                 "HFIM_RUNTIME", "HFIM_SIM_QEMU"):
        assert name not in ENVIRONMENT_INPUTS
    repo.campaign(checkpoint={"anchor": "fim_init"})
    repo.build(svc)
    svc.plan(repo.request())
    svc.input_files(repo.request())
    for kind in ("build", "golden", "checkpoint", "campaign"):
        svc.record(kind, repo.request())
    assert repo.env.asked == set(ENVIRONMENT_INPUTS)
