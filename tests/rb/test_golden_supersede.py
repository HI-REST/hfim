# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The one-time Golden key change.

RECORD_VERSION 2 fingerprints the program ELF by its loaded image, so every
Golden an older core published (record version 1, whole-file hash) is
never reused again. `hfim golden list` shows those as superseded and `hfim
golden prune` offers them for removal; the results compared against them
keep their Provenance. A fixture campaign repository read through the real
adapters (RealRepo), commands through `fim.cli.main`.
"""
import json
import shutil
from pathlib import Path

import pytest

from fim.cli import main
from fim.core.artifacts import RECORD_VERSION, InputFingerprint, InputRecord
from fim.core.artifacts import retention
from fim.core.artifacts.records import RECORD_FILE, canonical_json
from tests.artifacts.realrepo import RealRepo, tree_state

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture
def real(tmp_path, monkeypatch):
    return RealRepo(tmp_path, monkeypatch, kind="template")


def run(capsys, *argv):
    rc = main(list(argv))
    return rc, capsys.readouterr().out


def older_core_golden(real, record: InputRecord, version: int = 1) -> str:
    """The Golden a core of record version `version` published for the same
    campaign: the program ELF fingerprinted whole, as version 1 did."""
    elf = real.root / real.elf
    fps = []
    for f in record.fingerprints:
        if (f.category, f.name) == ("build_output", "program_elf"):
            f = InputFingerprint(f.category, f.name, real.svc().hasher.hash_file(elf))
        fps.append(f)
    old = InputRecord("golden", tuple(fps), record.parent_key,
                      created_by={"hfim_core": "1.13.0", "at": "2026-10-01T08:00:00Z"})
    data = old.to_dict()
    data["record_version"] = version
    d = real.golden_root() / old.key
    d.mkdir(parents=True)
    (d / "trace.json").write_text('{"total_instructions": 100}')
    (d / RECORD_FILE).write_bytes(canonical_json(data))
    return old.key


def result(real, name, golden_key):
    d = real.root / "results" / name
    d.mkdir(parents=True)
    (d / "provenance.json").write_text(json.dumps({
        "campaign_id": name,
        "execution": {"started_at": "2026-10-02T10:00:00Z", "completed_at": "2026-10-02T11:00:00Z"},
        "artifacts": {"golden_key": golden_key}}))
    return d


@pytest.fixture
def updated(real):
    """A repository after the update: the Golden this core measured, one
    an older core measured that a result names, and a Legacy one."""
    real.build()
    shutil.copyfile(FIXTURES / "checksum_riscv64_a.elf", real.root / real.elf)
    record = real.svc().record("golden", real.request())
    old = older_core_golden(real, record)
    assert old != record.key, "the program ELF's new fingerprint gives a new key"
    current = real.measure().name
    assert current == record.key
    run_dir = result(real, "before_update", old)
    (real.golden_root() / "0123456789abcdef").mkdir()               # no Input Record: Legacy
    return current, old, run_dir


def test_the_older_record_version_is_never_chosen(real, updated):
    current, old, _ = updated
    assert RECORD_VERSION == 2
    store = real.svc().store
    assert store.find_golden("app", old) is None
    assert list(store.superseded_goldens("app")) == [old]
    assert real.svc().verify_golden(real.request()).name == current


def test_list_marks_the_older_record_version_superseded(real, updated, capsys):
    current, old, _ = updated
    by = {e.name: e for e in retention.inventory(real.root).entries}
    assert by[old].superseded == 1 and not by[old].legacy
    assert by[old].published == "2026-10-01T08:00:00Z"
    assert [r.label for r in by[old].results] == ["before_update"]
    assert by[current].superseded is None and by["0123456789abcdef"].legacy

    rc, out = run(capsys, "golden", "list")
    assert rc == 0
    line = {k: next(l for l in out.splitlines() if l.strip().startswith(k))
            for k in (current, old, "0123456789abcdef")}
    assert "superseded, record version 1, never reused" in line[old]
    assert "before_update" in line[old]
    assert "superseded" not in line[current] and "campaigns/c.yaml" in line[current]
    assert "legacy" in line["0123456789abcdef"] and "superseded" not in line["0123456789abcdef"]
    assert "1 Golden(s) are superseded" in out and "hfim golden prune" in out


def test_prune_offers_the_superseded_and_keeps_old_results(real, updated, capsys):
    current, old, run_dir = updated
    results_before = tree_state(real.root / "results")
    golden_before = tree_state(real.root / "golden")

    rc, out = run(capsys, "golden", "prune")
    assert rc == 0
    assert f"would remove app/{old}" in out and "(superseded, record version 1)" in out
    assert f"keep app/{current}: campaign campaigns/c.yaml uses it" in out
    assert "app/0123456789abcdef" not in out            # a Legacy Golden goes only by name
    assert tree_state(real.root / "golden") == golden_before

    rc, out = run(capsys, "golden", "prune", "--yes")
    assert rc == 0 and f"remove app/{old}" in out
    assert not (real.golden_root() / old).exists()
    assert (real.golden_root() / current / RECORD_FILE).is_file()
    assert (real.golden_root() / "0123456789abcdef").is_dir()
    assert not [p for p in real.golden_root().iterdir() if p.name.startswith(".")]
    # The result compared against it keeps its Provenance.
    assert tree_state(real.root / "results") == results_before
    assert json.loads((run_dir / "provenance.json").read_text())["artifacts"]["golden_key"] == old


def test_a_named_superseded_golden_goes_without_force(real, updated, capsys):
    current, old, _ = updated
    rc, out = run(capsys, "golden", "prune", old, "--yes")
    assert rc == 0 and "forced" not in out
    assert not (real.golden_root() / old).exists()


def test_an_unresolved_campaign_does_not_protect_a_superseded_golden(real, updated, capsys):
    current, old, _ = updated
    real.campaign("elsewhere", simulator="hfim-sim-qemu@7.0.0")     # not installed here
    rc, out = run(capsys, "golden", "prune", "--yes")
    assert rc == 0 and "campaigns/elsewhere.yaml cannot be resolved here" in out
    assert f"keep app/{current}" in out
    assert not (real.golden_root() / old).exists()


def test_a_newer_record_version_is_not_superseded(real, updated, capsys):
    """A Golden from a later core is not this core's to call superseded."""
    current, old, _ = updated
    record = real.svc().record("golden", real.request())
    newer = InputRecord("golden", record.fingerprints + (
        InputFingerprint("measurement", "from_the_future", "1"),), record.parent_key)
    data = newer.to_dict()
    data["record_version"] = RECORD_VERSION + 1
    d = real.golden_root() / newer.key
    d.mkdir()
    (d / RECORD_FILE).write_bytes(canonical_json(data))
    by = {e.name: e for e in retention.inventory(real.root).entries}
    assert by[newer.key].legacy and by[newer.key].superseded is None
    rc, out = run(capsys, "golden", "prune")
    assert f"app/{newer.key}" not in out
