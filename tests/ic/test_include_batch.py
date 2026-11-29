# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`include:` in a batch file.

A batch file may name `include:` at the top (every entry), under
`defaults:` and inside an entry. Each entry resolves as if it were its own
campaign file including, in order, its own files, then those of
`defaults:`, then those at the top. The expander resolves include paths
against the batch file before it writes an entry's campaign file, so that
file resolves wherever it is written.
"""
import argparse
import warnings
from pathlib import Path

import pytest
import yaml

from fim.core.configuration.resolver import resolve
from fim.utils.config import expand_batch

RUN = {"num_injections": 10, "fault": "register", "target_registers": ["a0"],
       "fault_model": "single_bit_flip", "timeout": 30}
FIB = {"benchmark": "fibonacci",
       "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "hfim.yaml").write_text("template: t\n")
    write(tmp_path, "campaigns/fibonacci/fibonacci.yaml", FIB)
    write(tmp_path, "campaigns/shared/board.yaml", {"crash_patterns": ["FATAL"],
                                                     "detection_string": "board"})
    write(tmp_path, "campaigns/shared/strict.yaml", {"detection_string": "strict",
                                                      "description": "strict"})
    return tmp_path


def write(repo: Path, rel: str, data) -> Path:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(data, sort_keys=False))
    return p


def load(path: Path):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        return resolve(str(path))


BATCH = {
    "include": "fibonacci/fibonacci.yaml",
    "defaults": {**RUN, "include": "shared/board.yaml"},
    "campaigns": [
        {"seed": 1},
        {"seed": 2, "include": ["shared/strict.yaml"]},
    ],
}


def _entries(repo):
    batch = write(repo, "campaigns/sweeps/sweep.yaml", {
        **BATCH, "include": "../fibonacci/fibonacci.yaml",
        "defaults": {**RUN, "include": "../shared/board.yaml"},
        "campaigns": [{"seed": 1}, {"seed": 2, "include": ["../shared/strict.yaml"]}]})
    raw = yaml.safe_load(batch.read_text())
    return batch, expand_batch(raw, str(batch.parent))


def test_entries_resolve_as_if_each_were_its_own_file(repo):
    batch, entries = _entries(repo)
    by_hand = [
        write(repo, "campaigns/one.yaml", {"include": ["shared/board.yaml",
                                                       "fibonacci/fibonacci.yaml"],
                                           **RUN, "seed": 1}),
        write(repo, "campaigns/two.yaml", {"include": ["shared/strict.yaml", "shared/board.yaml",
                                                       "fibonacci/fibonacci.yaml"],
                                           **RUN, "seed": 2}),
    ]
    for i, (entry, own) in enumerate(zip(entries, by_hand), 1):
        path = batch.parent / f".hfim-batch-sweep-{i}.yaml"
        path.write_text(yaml.safe_dump(entry, sort_keys=False))
        a, b = load(path), load(own)
        assert a.digest == b.digest
        assert a["benchmark"] == "fibonacci" and a["crash_patterns"] == ["FATAL"]
    # The entry's own include wins over defaults', which wins over the top's.
    first = load(by_hand[0])
    second = load(by_hand[1])
    assert first["detection_string"] == "board" and second["detection_string"] == "strict"


def test_the_layers_include_in_order_entry_defaults_top(repo):
    _, entries = _entries(repo)
    names = [[Path(p).name for p in e["include"]] for e in entries]
    assert names == [["board.yaml", "fibonacci.yaml"],
                     ["strict.yaml", "board.yaml", "fibonacci.yaml"]]


def test_include_paths_are_made_absolute_against_the_batch_file(repo):
    batch, entries = _entries(repo)
    for entry in entries:
        for p in entry["include"]:
            assert Path(p).is_absolute() and Path(p).is_file()
            assert Path(p).resolve().is_relative_to((repo / "campaigns").resolve())


@pytest.mark.parametrize("where", ["campaigns", "campaigns/sweeps/deeper/still",
                                   ".hfim/local/batch", "elsewhere"])
def test_an_entry_file_resolves_wherever_it_is_written(repo, where):
    batch, entries = _entries(repo)
    beside = batch.parent / ".hfim-batch-sweep-2.yaml"
    beside.write_text(yaml.safe_dump(entries[1], sort_keys=False))
    moved = repo / where / "entry-2.yaml"
    moved.parent.mkdir(parents=True, exist_ok=True)
    moved.write_text(yaml.safe_dump(entries[1], sort_keys=False))
    assert load(moved).digest == load(beside).digest


def test_without_a_base_the_paths_stay_relative_to_the_batch_file(repo):
    """The Submission sends an entry inline and the Server writes it beside
    the batch file in its Run Tree, so the remote preflight keeps the paths
    as written, relative to that place."""
    batch = write(repo, "campaigns/sweep.yaml", BATCH)
    entries = expand_batch(yaml.safe_load(batch.read_text()))
    assert entries[1]["include"] == ["shared/strict.yaml", "shared/board.yaml",
                                     "fibonacci/fibonacci.yaml"]
    beside = repo / "campaigns" / ".hfim-remote-sweep-2.yaml"
    beside.write_text(yaml.safe_dump(entries[1], sort_keys=False))
    assert load(beside)["detection_string"] == "strict"


def test_hfim_run_runs_each_entry_with_its_includes(repo, monkeypatch):
    """The local batch: every entry's campaign file, as `hfim run` writes
    and runs it, resolves with the batch's includes."""
    import fim.cli as cli
    batch = write(repo, "campaigns/sweep.yaml", BATCH)
    seen = []

    def fake_run(args):
        config = load(Path(args.campaign))
        seen.append((config["seed"], config["benchmark"], config["detection_string"]))
        return 0

    monkeypatch.setattr(cli, "_cmd_run", fake_run)
    assert cli._run_batch(str(batch), [], build=False, golden=False) == 0
    assert seen == [(1, "fibonacci", "board"), (2, "fibonacci", "strict")]
    assert not list((repo / "campaigns").glob(".hfim-batch-*"))


def test_a_batch_include_leaving_campaigns_is_refused(repo):
    from fim.utils.config import ConfigValidationError
    write(repo, "elsewhere.yaml", FIB)
    batch = write(repo, "campaigns/sweep.yaml", {**BATCH, "include": "../elsewhere.yaml"})
    entries = expand_batch(yaml.safe_load(batch.read_text()), str(batch.parent))
    path = batch.parent / ".hfim-batch-sweep-1.yaml"
    path.write_text(yaml.safe_dump(entries[0], sort_keys=False))
    with pytest.raises(ConfigValidationError, match="outside campaigns/"):
        load(path)


def test_defaults_still_mean_what_they_meant(repo):
    batch = write(repo, "campaigns/sweep.yaml", {
        "defaults": {**RUN, **FIB, "seed": 5}, "campaigns": [{}, {"seed": 6}]})
    entries = expand_batch(yaml.safe_load(batch.read_text()), str(batch.parent))
    assert [e["seed"] for e in entries] == [5, 6]
    assert all("include" not in e for e in entries)
