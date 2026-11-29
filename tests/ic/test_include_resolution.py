# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One Source, one resolution.

There is no Benchmark Contract Source; an Included File Source holds what
campaigns share. `hfim run --explain` names the file and the chain each included
value came from, a campaign resolves at any depth under campaigns/, and the
domain documents say so.
"""
import re
import warnings
from pathlib import Path

import pytest
import yaml

from fim.core.configuration import resolver, schema, sources
from fim.core.configuration.resolver import resolve

ROOT = Path(__file__).resolve().parents[2]
RUN = {"seed": 7, "num_injections": 10, "fault": "register", "target_registers": ["a0"],
       "fault_model": "single_bit_flip", "timeout": 30}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "hfim.yaml").write_text("template: t\nboard: board.yaml\n")
    (tmp_path / "board.yaml").write_text("cpu: {clusters: 1}\n")
    return tmp_path


def write(repo: Path, rel: str, data) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    return p


def _chain(repo):
    write(repo, "campaigns/shared/platform.yaml",
          {"crash_patterns": ["FATAL"], "guest_uart_serial": None, "description": "platform"})
    write(repo, "campaigns/fibonacci/fibonacci.yaml",
          {"include": "../shared/platform.yaml", "benchmark": "fibonacci",
           "observable_outputs": {"variables": [{"name": "result"}]}})
    return write(repo, "campaigns/fibonacci/register.yaml", {"include": "fibonacci.yaml", **RUN})


def test_explain_names_the_file_and_the_chain_of_every_included_value(repo, capsys):
    from fim.cli import _print_configuration
    campaign = _chain(repo)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        config = resolve(str(campaign))
        _print_configuration(str(campaign))
    out = capsys.readouterr().out
    lines = {line.split(" = ", 1)[0].strip(): line for line in out.splitlines() if " = " in line}
    expect = {
        "benchmark": "included file campaigns/fibonacci/fibonacci.yaml "
                     "(included by campaigns/fibonacci/register.yaml)",
        "observable_outputs": "included file campaigns/fibonacci/fibonacci.yaml "
                              "(included by campaigns/fibonacci/register.yaml)",
        "crash_patterns": "included file campaigns/shared/platform.yaml (included by "
                          "campaigns/fibonacci/register.yaml -> campaigns/fibonacci/fibonacci.yaml)",
        "description": "included file campaigns/shared/platform.yaml (included by "
                       "campaigns/fibonacci/register.yaml -> campaigns/fibonacci/fibonacci.yaml)",
    }
    included = sorted(k for k, o in config.origins.items()
                      if o.source == schema.Source.INCLUDED_FILE.value)
    assert included == sorted(expect)
    for key, text in expect.items():
        assert f"[{text}]" in lines[key], lines[key]
    assert "[campaign file" in lines["seed"]


def test_the_origin_carries_the_chain_through_resolved_json(repo, tmp_path):
    campaign = _chain(repo)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        config = resolve(str(campaign))
    path = resolver.write_resolved(config, str(campaign), str(tmp_path / "resolved.json"))
    back, _ = resolver.read_resolved(path)
    assert back.origins["crash_patterns"] == config.origins["crash_patterns"]
    assert back.origins["crash_patterns"].via == ("campaigns/fibonacci/register.yaml",
                                                   "campaigns/fibonacci/fibonacci.yaml")
    assert back.digest == config.digest


def test_a_campaign_four_folders_below_campaigns_resolves(repo):
    write(repo, "campaigns/shared.yaml", {"benchmark": "fibonacci", "elf_path": "build/f.elf"})
    deep = write(repo, "campaigns/a/b/c/d/run.yaml",
                 {"include": "../../../../shared.yaml", **RUN})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        config = resolve(str(deep))
    assert Path(config.root) == repo.resolve()
    assert config["benchmark"] == "fibonacci"
    # Paths resolve against the repository root, the template's board too.
    assert config["elf_path"] == str(repo.resolve() / "build" / "f.elf")
    assert config["board_spec"] == str(repo.resolve() / "board.yaml")
    assert config.origins["benchmark"].where == "campaigns/shared.yaml"


def test_a_campaign_in_a_subfolder_is_found_by_its_included_benchmark(repo):
    """`hfim build --on` and `hfim golden --on` look a benchmark's campaign
    up in every folder of campaigns/, by the benchmark it resolves to."""
    from fim.remote.commands import _campaigns_of
    _chain(repo)
    deep = write(repo, "campaigns/x/y/z/memory.yaml",
                 {"include": "../../../fibonacci/fibonacci.yaml",
                  **{**RUN, "fault": "memory", "target_registers": None}, "section": ".bss"})
    found = [p.relative_to(repo).as_posix() for p in _campaigns_of(repo, "fibonacci")]
    assert found == ["campaigns/fibonacci/register.yaml", deep.relative_to(repo).as_posix()]


def test_the_repository_root_is_the_nearest_hfim_yaml_at_any_depth(tmp_path):
    deep = tmp_path / "r" / "campaigns" / "1" / "2" / "3" / "4" / "5" / "x.yaml"
    deep.parent.mkdir(parents=True)
    deep.write_text("{}\n")
    (tmp_path / "r" / "hfim.yaml").write_text("template: t\n")
    assert sources.repository_root(str(deep)) == (tmp_path / "r").resolve()


def test_the_resolver_has_no_benchmark_contract_source():
    assert "benchmark contract" not in {s.value for s in schema.Source}
    assert not hasattr(schema.Source, "BENCHMARK_CONTRACT")
    assert schema.Source.INCLUDED_FILE in schema.CAMPAIGN_SOURCES
    assert "contract" not in resolver.ResolvedConfig.__slots__
    for module in (resolver, sources, schema):
        text = Path(module.__file__).read_text()
        assert not re.search(r"benchmark[ _]contract|BENCHMARK_CONTRACT|find_contract|"
                             r"read_contract", text, re.I), module.__name__


def test_include_is_a_directive_not_a_setting():
    assert schema.INCLUDE_KEY == "include"
    assert "include" not in schema.BY_KEY and "include" not in schema.ACCEPTED_KEYS


def _terms(text: str):
    """`**Term**:` blocks of a glossary, each with its body."""
    out = {}
    for m in re.finditer(r"^\*\*(.+?)\*\*([^\n]*)\n(.*?)(?=^\*\*|^#|\Z)", text, re.M | re.S):
        out[m.group(1).strip()] = m.group(2) + "\n" + m.group(3)
    return out


@pytest.mark.parametrize("doc", ["CONTEXT.md"])
def test_the_domain_defines_included_file(doc):
    terms = _terms((ROOT / doc).read_text())
    included = next((body for term, body in terms.items() if term.startswith("Included File")),
                    None)
    assert included and "include:" in included and "campaigns/" in included, doc
