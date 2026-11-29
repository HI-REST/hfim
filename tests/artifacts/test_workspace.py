# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Workspace ArtifactStore and the Campaign Machine entries,
offline: what a Run Tree on a Server uses through the same StalenessService
as a Local Machine. The live proof is tests/remote/loopback."""
import json
import os
from pathlib import Path

import pytest

from fim.core.artifacts import ContentHasher, InputRecord
from fim.core.artifacts.records import InputFingerprint
from fim.core.artifacts.staleness import campaign_machine
from fim.core.artifacts.workspace import WorkspaceArtifactStore

from .realrepo import RealRepo


def _build(d: Path, key_text: str) -> InputRecord:
    d.mkdir(parents=True, exist_ok=True)
    (d / "app.elf").write_bytes(b"ELF " + key_text.encode())
    return InputRecord("build", (InputFingerprint("benchmark_source", "main.c", key_text),), None)


def test_a_kept_build_is_copied_into_another_run_tree(tmp_path):
    ws = WorkspaceArtifactStore(tmp_path / "run1", tmp_path / "ws")
    record = _build(tmp_path / "run1" / "build" / "app", "v1")
    ws.publish_build_record(tmp_path / "run1" / "build" / "app", "template", record)
    kept = ws.keep_build(tmp_path / "run1" / "build" / "app", "template", record)
    assert kept == tmp_path / "ws" / "builds" / "template" / record.key
    assert ws.keep_build(tmp_path / "run1" / "build" / "app", "template", record) is None
    other = tmp_path / "run2" / "build" / "app"
    assert ws.link_build("template", record.key, other)
    assert (other / "app.elf").read_bytes() == b"ELF v1"
    assert os.stat(other / "app.elf").st_ino != os.stat(kept / "app.elf").st_ino
    assert ws.build_record(other, "template") == record
    assert not ws.link_build("template", record.key, other)       # already there
    assert not ws.link_build("template", "0" * 16, tmp_path / "run3")


def test_hfim_workspace_moves_goldens_and_keeps_every_key(tmp_path, monkeypatch):
    repo = RealRepo(tmp_path, monkeypatch, kind="template")
    keys = repo.keys()
    monkeypatch.setenv("HFIM_WORKSPACE", str(tmp_path / "ws"))
    monkeypatch.setenv("HFIM_CAMPAIGN_MACHINE", json.dumps({
        "machine": "lab-host", "submission_id": "repo-20261013T000000-aaaaaa",
        "transport": "public_endpoint", "not_neutral": "dropped"}))
    svc = repo.svc()
    assert isinstance(svc.store, WorkspaceArtifactStore)
    assert svc.store.golden_dir("app", "k") == tmp_path / "ws" / "golden" / "app" / "k"
    assert repo.keys() == keys                       # same keys, offline


def test_hfim_prepare_json(tmp_path, monkeypatch):
    """`hfim prepare --json`: one JSON object on stdout, the plan and the
    build's own output on stderr; the keys, the injections, the harts."""
    import subprocess
    import sys
    repo = RealRepo(tmp_path, monkeypatch, kind="template")
    r = subprocess.run([sys.executable, "-m", "fim.cli", "prepare", "campaigns/c.yaml",
                        "--json", "--no-golden"], cwd=repo.root, capture_output=True,
                       text=True, env=dict(os.environ, HFIM_RUNTIME="native"))
    report = json.loads(r.stdout)                     # stdout is the object alone
    assert r.returncode == 1 and report["ok"] is False   # no Golden may be measured
    assert report["keys"]["build"] == repo.keys()["build"]
    assert report["injections"] == 10 and report["harts"] == 5
    assert "golden" in r.stderr and "refuse" in json.dumps(report["plan"])


def test_campaign_machine_entries(monkeypatch):
    monkeypatch.delenv("HFIM_CAMPAIGN_MACHINE", raising=False)
    assert campaign_machine() == {}
    monkeypatch.setenv("HFIM_CAMPAIGN_MACHINE", "not json")
    assert campaign_machine() == {}
    monkeypatch.setenv("HFIM_CAMPAIGN_MACHINE", json.dumps(
        {"machine": "m", "core_identity": "1.11.12", "extra": 1}))
    assert campaign_machine() == {"machine": "m", "core_identity": "1.11.12"}


def test_a_hash_cache_that_cannot_be_written_costs_nothing(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root writes through a 0o500 directory, so it cannot be made unwritable")
    f = tmp_path / "ro" / "hash-cache.json"
    f.parent.mkdir()
    hasher = ContentHasher(f)
    (tmp_path / "x").write_text("x")
    hasher.hash_file(tmp_path / "x")
    f.parent.chmod(0o500)
    try:
        hasher.save()                                # no exception, no stray file
    finally:
        f.parent.chmod(0o700)
    assert list(f.parent.iterdir()) == []
