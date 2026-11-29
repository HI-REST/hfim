# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Resolver reads each Source once and gives every value its Origin."""

import shutil
from pathlib import Path

import pytest

from fim.core.configuration import resolver, sources
from fim.core.configuration.resolver import resolve

FIXTURE = Path(__file__).with_name("fixtures") / "resolution_repo"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    dst = tmp_path / "repo"
    shutil.copytree(FIXTURE, dst)
    monkeypatch.chdir(dst)
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    return dst


def _origin(config, key):
    return config.origins[key]


def test_every_value_has_an_origin(repo):
    config = resolve("campaigns/register.yaml")
    missing = sorted(k for k in config if k not in config.origins)
    assert not missing, missing


@pytest.mark.parametrize("key,source,where", [
    ("seed", "campaign file", "campaigns/register.yaml"),
    ("detection_string", "included file", "campaigns/app/app.yaml"),
    ("serial_pty", "included file", "campaigns/app/app.yaml"),
    ("board_spec", "derived", "hfim.yaml"),
    ("gdb_port", "default", ""),
    ("fault_target", "derived", ""),
])
def test_the_origin_names_the_source(repo, key, source, where):
    origin = _origin(resolve("campaigns/register.yaml"), key)
    assert origin.source == source
    assert origin.where.endswith(where)


def test_an_alias_names_its_spelling(repo):
    assert _origin(resolve("campaigns/memory.yaml"), "target_variable").spelling == "target_symbol"


def test_a_command_option_wins_and_says_so(repo):
    config = resolve("campaigns/register.yaml", {"num_workers": 6})
    assert config["num_workers"] == 6
    assert _origin(config, "num_workers").text() == "command option --workers"


def test_the_campaign_wins_over_what_it_includes(repo):
    config = resolve("campaigns/memory.yaml")
    assert config["detection_string"] == "OVERRIDE"
    assert _origin(config, "detection_string").source == "campaign file"


def test_a_derivation_names_what_it_comes_from(repo):
    config = resolve("campaigns/gem5_cache.yaml")
    assert config["injection_mode"] == "timer"
    assert _origin(config, "injection_mode").derived_from == ("simulator_backend",)
    assert config["cache_level_sweep"] == ["l1d", "l2"]
    assert _origin(config, "cache_level_sweep").derived_from == ("target_types",)


def test_each_source_is_read_once(repo, monkeypatch):
    """One resolution opens each Source file once."""
    reads = []
    real = sources.read_yaml

    def counting(path):
        reads.append(Path(path).resolve())
        return real(path)

    real_hashed = sources.read_hashed

    def counting_hashed(path):
        reads.append(Path(path).resolve())
        return real_hashed(path)

    monkeypatch.setattr(sources, "read_yaml", counting)
    monkeypatch.setattr(resolver, "read_yaml", counting)
    monkeypatch.setattr(sources, "read_hashed", counting_hashed)
    resolve("campaigns/register.yaml")
    # board.yaml too: the resolution checks the Board Description it names;
    # app.yaml is the file the campaign includes.
    assert sorted(p.name for p in reads) == ["app.yaml", "board.yaml", "hfim.yaml",
                                             "register.yaml"]


def test_the_digest_follows_the_values_not_the_spelling(repo):
    a = resolve("campaigns/memory.yaml")
    (repo / "campaigns" / "respelled.yaml").write_text(
        (repo / "campaigns" / "memory.yaml").read_text()
        .replace("target_symbol:", "target_variable:"))
    b = resolve("campaigns/respelled.yaml")
    assert a.digest == b.digest
    assert resolve("campaigns/memory.yaml", {"num_workers": 3}).digest != a.digest


def test_the_explanation_lists_every_setting(repo):
    config = resolve("campaigns/register.yaml")
    lines = resolver.explain(config)
    assert any(line.startswith("seed = 7") and "campaign file" in line for line in lines)
    assert len(lines) == len([k for k in config if not k.startswith("_")])
