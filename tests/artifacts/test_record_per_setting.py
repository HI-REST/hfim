# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Each Setting reaches the Record of its group.

The Records are computed from the resolved configuration by the group each
Setting declares in the Key Schema. For every Setting that is not a path
(paths enter by content, through the artifact ports), changing its value changes
the Record Key of its group and every Record downstream of it, and no Record
upstream: a Program Setting moves the Build Record; an Execution Setup
Setting the Golden Record and not the Build Record; a Checkpoint Setting the
Checkpoint Record only; an Injection Plan Setting the Campaign Record only; a
Neutral Setting none. The real StalenessService runs over the in-memory
repository of tests/artifacts/conftest.py.
"""
import pytest

from fim.core.artifacts.classification import PATH_SETTINGS
from fim.core.artifacts.staleness import PRESENCE_SETTINGS
from fim.core.configuration import schema
from fim.core.configuration.schema import Group
from tests.artifacts.conftest import keys

# Settings whose value is a file the Records hash by content, not a value.
BY_CONTENT = {"faultlist_csv"}
# A Checkpoint Setting needs a Checkpoint Record to move; this one asks for one.
CHECKPOINT_ON = {"checkpoint_locations": ["main"]}


def _settings(group):
    return sorted(s.key for s in schema.SETTINGS
                  if s.group is group and s.key not in PATH_SETTINGS and s.key not in BY_CONTENT)


def _other(setting, current):
    """A value of the Setting's kind different from `current`."""
    if setting.choices:
        for choice in sorted(setting.choices, key=str):
            if choice != current:
                return choice
    if setting.type == "bool":
        return not bool(current)
    if setting.type == "int":
        return int(current or 0) + 1
    return f"{current}-changed"


def _keys_with(repo, svc, key, value):
    name = f"k_{key}_{abs(hash(str(value))) % 10**8}"
    repo.campaign(name, **{key: value})
    out = dict(keys(svc, repo, name))
    out["campaign"] = svc.record("campaign", repo.request(name)).key
    return out


def _moved(repo, svc, key, base_changes=None):
    repo.configs["c"].update(base_changes or {})
    setting = schema.BY_KEY[key]
    before = _keys_with(repo, svc, key, repo.configs["c"].get(key))
    after = _keys_with(repo, svc, key, _other(setting, repo.configs["c"].get(key)))
    return {kind for kind in after if before.get(kind) != after.get(kind)}


@pytest.mark.parametrize("key", _settings(Group.PROGRAM))
def test_a_program_setting_moves_the_build(repo, svc, key):
    assert {"build", "golden", "campaign"} <= _moved(repo, svc, key)


@pytest.mark.parametrize("key", _settings(Group.EXECUTION_SETUP))
def test_an_execution_setup_setting_moves_the_golden_not_the_build(repo, svc, key):
    moved = _moved(repo, svc, key)
    assert "build" not in moved
    assert {"golden", "campaign"} <= moved


@pytest.mark.parametrize("key", _settings(Group.CHECKPOINT))
def test_a_checkpoint_setting_moves_the_checkpoint_only(repo, svc, key):
    moved = _moved(repo, svc, key, CHECKPOINT_ON)
    assert moved == {"checkpoint", "campaign"}


@pytest.mark.parametrize("key", _settings(Group.INJECTION_PLAN))
def test_an_injection_plan_setting_moves_the_campaign_only(repo, svc, key):
    assert _moved(repo, svc, key) == {"campaign"}


@pytest.mark.parametrize("key", _settings(Group.NEUTRAL))
def test_a_neutral_setting_moves_nothing(repo, svc, key):
    stated = {key: "a value"} if key in PRESENCE_SETTINGS else None
    assert _moved(repo, svc, key, stated) == set()


@pytest.mark.parametrize("key", PRESENCE_SETTINGS)
def test_stating_a_presence_setting_moves_the_golden(repo, svc, key):
    """guest_uart_serial decides which console the Golden records: stated or
    not is in the key, the path is not (test above)."""
    assert key not in repo.configs["c"]
    assert _moved(repo, svc, key) == {"golden", "campaign"}


def test_every_setting_is_covered():
    covered = set().union(*(_settings(g) for g in Group))
    left = {s.key for s in schema.SETTINGS} - covered - set(PATH_SETTINGS) - BY_CONTENT
    assert not left, left


def test_a_derived_value_enters_the_golden_record(tmp_path):
    """The gem5 CPU a cache target runs (a Derivation) is in the
    resolved configuration the Golden Record is computed from."""
    from fim.core.configuration.resolver import resolve
    p = tmp_path / "c.yaml"
    p.write_text("benchmark: b\nfault_model: single_bit_flip\nnum_injections: 1\nseed: 1\n"
                 "timeout: 10\nsimulator_backend: gem5\ntarget_types: [cache_l1d]\n")
    config = resolve(str(p))
    assert config["cpu_model"] == "TimingSimpleCPU"
    assert config.origins["cpu_model"].source == "derived"
    assert schema.BY_KEY["cpu_model"].group is Group.EXECUTION_SETUP


def test_the_staleness_loader_reads_the_runs_resolution(tmp_path):
    """`hfim run` pins its resolution before planning; the Records are then
    computed from that one, not from the file as it is when they are made."""
    from fim.core.artifacts.adapters.config import RepoConfigLoader
    from fim.core.configuration.resolver import pin, resolve, unpin
    p = tmp_path / "c.yaml"
    body = ("benchmark: b\nfault_model: single_bit_flip\nnum_injections: 1\nseed: {}\n"
            "timeout: 10\ntarget_types: [register]\nauto_registers: true\n")
    p.write_text(body.format(1))
    pin(str(p), resolve(str(p)))
    try:
        p.write_text(body.format(2))
        assert RepoConfigLoader().load(p).config["seed"] == 1
    finally:
        unpin(str(p))
    assert RepoConfigLoader().load(p).config["seed"] == 2
