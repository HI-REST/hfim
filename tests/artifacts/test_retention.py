# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Golden retention on request: list, prune and the doctor size warning.

A fixture campaign repository read through the real adapters (RealRepo):
Goldens are published by the real store, campaigns are keyed by the same
service `hfim run` plans with, and the commands run through `fim.cli.main`.
"""
import json
from pathlib import Path

import pytest

from fim.cli import main
from fim.core.artifacts import retention
from tests.artifacts.realrepo import fake_golden_run, tree_state


@pytest.fixture
def no_qemu(monkeypatch):
    import fim.scripts.run_golden as rg
    fake_golden_run.calls = []
    monkeypatch.setattr(rg, "_measure", fake_golden_run)
    return fake_golden_run


def result(real, name, golden_key, at):
    """A Campaign Result whose Provenance names its Golden."""
    d = real.root / "results" / name
    d.mkdir(parents=True)  # name may hold an output_dir level
    (d / "provenance.json").write_text(json.dumps({
        "campaign_id": name, "execution": {"started_at": at, "completed_at": at},
        "artifacts": {"golden_key": golden_key, "build_key": "x"}}))
    (d / "injections.csv").write_text("index,outcome\n0,masked\n")
    return d


def three_goldens(real):
    """c's current Golden, one an older Execution Setup left behind that a
    result still names, and one nothing uses."""
    real.build()
    current = real.measure().name
    real.campaign("c", num_cores=4)
    named = real.measure().name
    real.campaign("c", num_cores=3)
    unused = real.measure().name
    real.campaign("c", num_cores=5)
    assert len({current, named, unused}) == 3
    return current, named, unused


def run(capsys, *argv):
    rc = main(list(argv))
    return rc, capsys.readouterr().out


def test_list_shows_size_users_and_last_use(real, capsys):
    current, named, unused = three_goldens(real)
    real.campaign("twin")                             # a second campaign, same Golden
    result(real, "old_run", named, "2026-10-01T10:00:00Z")
    result(real, "newer_run", named, "2026-10-05T09:30:00Z")
    result(real, "today", current, "2026-10-12T08:00:00Z")
    (real.golden_root() / "trace.json").write_text("{}")          # flat layout of an older core

    inv = retention.inventory(real.root)
    by = {e.name: e for e in inv.entries}
    assert sorted(by[current].campaigns) == ["campaigns/c.yaml", "campaigns/twin.yaml"]
    assert by[named].campaigns == [] and by[unused].campaigns == []
    assert by[named].last_use.at == "2026-10-05T09:30:00Z"
    assert by[named].last_use.path.name == "newer_run"
    assert by[unused].last_use is None
    assert by[current].size == retention.tree_size(real.golden_root() / current) > 0
    assert by["legacy"].legacy and by["legacy"].size == 2

    rc, out = run(capsys, "golden", "list")
    assert rc == 0
    line = {k: next(l for l in out.splitlines() if l.strip().startswith(k))
            for k in (current, named, unused, "legacy")}
    assert "campaigns/c.yaml" in line[current] and "campaigns/twin.yaml" in line[current]
    assert "2026-10-12T08:00:00Z" in line[current]
    assert "campaigns: none" in line[named] and "2026-10-05T09:30:00Z (newer_run, 2 result(s))" in line[named]
    assert "last use: never" in line[unused]
    assert retention.human(by[unused].size) in line[unused]
    assert "legacy" in line["legacy"] and "never reused" in line["legacy"]
    assert "total" in out


def test_a_result_counts_once(real):
    """results/<output_dir>/<campaign id>/ with per-injection provenance
    inside, reached both through results/ and through a campaign's
    output_dir: one Campaign Result."""
    current, named, unused = three_goldens(real)
    real.campaign("sweep", output_dir="results/sweep")
    d = result(real, "sweep/app_20261012_101010", named, "2026-10-12T10:10:10Z")
    for i in range(3):
        idx = d / "injections" / str(i)
        idx.mkdir(parents=True)
        (idx / "provenance.json").write_text(json.dumps(
            {"execution": {"completed_at": "2026-10-12T10:20:00Z"},
             "artifacts": {"golden_key": named}}))
    by = {e.name: e for e in retention.inventory(real.root).entries}
    assert [r.label for r in by[named].results] == ["sweep/app_20261012_101010"]
    assert by[named].last_use.at == "2026-10-12T10:20:00Z"


def test_prune_removes_only_the_unused_or_the_named(real, capsys):
    current, named, unused = three_goldens(real)
    result(real, "run1", named, "2026-10-05T09:30:00Z")
    (real.golden_root() / "trace.json").write_text("{}")
    before = tree_state(real.root / "golden")

    # Default is a dry run: it says what it would remove and removes nothing.
    rc, out = run(capsys, "golden", "prune")
    assert rc == 0
    assert f"would remove app/{unused}" in out
    assert f"keep app/{current}: campaign campaigns/c.yaml uses it" in out
    assert f"keep app/{named}: result run1 was compared against it" in out
    assert "app/legacy" not in out                     # a legacy Golden goes only by name
    assert tree_state(real.root / "golden") == before

    # --yes removes exactly the unused keyed Golden, nothing else.
    rc, out = run(capsys, "golden", "prune", "--yes")
    assert rc == 0 and f"remove app/{unused}" in out
    after = tree_state(real.root / "golden")
    assert {k: v for k, v in before.items() if not k.startswith(f"app/{unused}/")} == after
    assert not (real.golden_root() / unused).exists()
    assert not [p for p in real.golden_root().iterdir() if p.name.startswith(".")]

    # A named Golden that a result or a campaign uses is kept without --force.
    rc, out = run(capsys, "golden", "prune", named, f"app/{current}", "--yes")
    assert f"keep app/{named}" in out and f"keep app/{current}" in out
    assert tree_state(real.root / "golden") == after
    # Named with --force it goes; the current one is not named and stays.
    rc, out = run(capsys, "golden", "prune", named, "--force", "--yes")
    assert rc == 0 and "forced" in out
    assert not (real.golden_root() / named).exists()
    assert (real.golden_root() / current / "input-record.json").is_file()
    # --force never widens the unused sweep.
    rc, out = run(capsys, "golden", "prune", "--force", "--yes")
    assert rc == 2 and (real.golden_root() / current).is_dir()

    # The flat legacy layout goes only when named, and only its own files.
    rc, out = run(capsys, "golden", "prune", "app/legacy", "--yes")
    assert rc == 0
    assert not (real.golden_root() / "trace.json").exists()
    assert (real.golden_root() / current / "trace.json").is_file()

    # An unknown name removes nothing and says so.
    rc, out = run(capsys, "golden", "prune", "0123456789abcdef", "--yes")
    assert rc == 1 and "no Golden named 0123456789abcdef" in out


def test_a_campaign_that_cannot_be_keyed_protects_its_benchmark(real, capsys):
    current, named, unused = three_goldens(real)
    real.campaign("elsewhere", simulator="hfim-sim-qemu@7.0.0")   # not installed here
    rc, out = run(capsys, "golden", "prune", "--yes")
    assert rc == 0 and "nothing to remove" in out
    assert "campaigns/elsewhere.yaml cannot be resolved here" in out
    assert (real.golden_root() / unused).is_dir()
    # A Legacy Golden is never reused, so it stays prunable by name.
    (real.golden_root() / "trace.json").write_text("{}")
    rc, out = run(capsys, "golden", "prune", "app/legacy", "--yes")
    assert rc == 0 and not (real.golden_root() / "trace.json").exists()


def test_a_batch_entry_counts_as_a_current_campaign(real, capsys):
    import yaml
    current, named, unused = three_goldens(real)
    batch = dict(real.campaigns["c"])
    batch.pop("num_cores")
    real.write("campaigns/sweep.yaml", yaml.safe_dump(
        {"defaults": batch, "campaigns": [{"num_cores": 5}, {"num_cores": 3}]}))
    inv = retention.inventory(real.root)
    by = {e.name: e for e in inv.entries}
    assert "campaigns/sweep.yaml[2]" in by[unused].campaigns
    assert "campaigns/sweep.yaml[1]" in by[current].campaigns
    # The entries written to key them are gone again.
    assert not list((real.root / "campaigns").glob(".hfim-batch-*"))
    rc, out = run(capsys, "golden", "prune", "--yes")
    assert (real.golden_root() / unused).is_dir()


def test_doctor_warns_when_golden_is_above_the_threshold(real, capsys, monkeypatch):
    default = retention.GOLDEN_WARN_BYTES
    real.ready()
    used = retention.golden_usage(real.root)
    monkeypatch.setattr(retention, "GOLDEN_WARN_BYTES", used + 1)
    main(["doctor"])
    out = capsys.readouterr().out
    assert f"golden:  {retention.human(used)}" in out
    assert "warning: golden/" not in out
    monkeypatch.setattr(retention, "GOLDEN_WARN_BYTES", used - 1)
    main(["doctor"])
    out = capsys.readouterr().out
    assert "warning: golden/ holds" in out and "hfim golden prune" in out
    # The default threshold is far above one
    # measured Golden (176 KB to 3 MB), and it is a warning, not a removal.
    assert default >= 100 * 3 * 2**20
    assert retention.golden_usage(real.root) == used
