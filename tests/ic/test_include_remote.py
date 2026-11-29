# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`include:` on the Server.

The Snapshot carries every file of each campaign's include chain
(`input_files` lists them) and a loopback Server receives them. A Server
whose hfim does not read `include:` is refused in the client's
preflight, its version named, before any file moves.
"""
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml

from fim.core.artifacts.records import sha256_bytes
from fim.remote.preflight import core_identity
from fim.remote.snapshot import default_input_files
from tests.artifacts.realrepo import RealRepo
from tests.remote.conftest import fixed_service_kw
from tests.remote.fake_gateway import FakeGateway

CHAIN = ["campaigns/app/app.yaml", "campaigns/shared/platform.yaml"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = RealRepo(tmp_path, monkeypatch, kind="template")
    r.write("campaigns/shared/platform.yaml", "crash_patterns: [FATAL]\n")
    shared = r.root / "campaigns" / "app" / "app.yaml"
    shared.write_text(shared.read_text().replace(
        "benchmark: app\n", "benchmark: app\ninclude: ../shared/platform.yaml\n"))
    return r


@pytest.fixture
def gateway():
    d = tempfile.mkdtemp(prefix="hfi-", dir="/tmp")
    gw = FakeGateway(core_identity())
    gw.url = gw.start_tcp()
    gw.start_unix(str(Path(d) / "gw.sock"))
    yield gw
    gw.stop()
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def member(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".hfim").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HFIM_SERVERS", str(home / ".hfim" / "servers.yaml"))
    monkeypatch.delenv("HFIM_ON", raising=False)
    return home


def _submit(repo, gateway, member, campaign=None):
    from fim.remote.commands import run_remote
    (member / ".hfim" / "servers.yaml").write_text(yaml.safe_dump({
        "version": 1, "default": "lab", "servers": {"lab": {
            "api": gateway.url, "transport": {"kind": "direct"},
            "credential": {"kind": "none"}}}}))
    gateway.reset()
    out = []
    rc = run_remote("lab", str(campaign or repo.path()), [], out=out.append,
                    service_kw=fixed_service_kw(repo.root))
    return rc, "\n".join(out)


def test_input_files_list_every_chain_file(repo):
    files = {p.resolve() for p in default_input_files(repo.path())}
    for rel in CHAIN:
        assert (repo.root / rel).resolve() in files, rel


def test_the_preflight_names_the_included_files(repo):
    from fim.remote.preflight import PreflightService
    pf = PreflightService(repo.root).run(repo.path())
    assert pf.included == CHAIN
    assert set(CHAIN) <= set(pf.snapshot.manifest.paths())


def test_a_loopback_server_receives_every_chain_file(repo, gateway, member):
    rc, out = _submit(repo, gateway, member)
    assert rc == 0, out
    (manifest,) = gateway.snapshots.values()
    sent = {f["path"]: f["hash"] for f in manifest["files"]}
    for rel in CHAIN:
        content = (repo.root / rel).read_bytes()
        assert sent[rel] == sha256_bytes(content), rel
        assert gateway.blobs[sent[rel]] == content, rel


def test_a_server_without_include_support_is_refused_naming_its_version(repo, gateway, member):
    gateway.core_identity = "1.13.0"
    rc, out = _submit(repo, gateway, member)
    assert rc == 1
    assert "refused before any file was sent (include)" in out
    assert "the Server runs hfim 1.13.0" in out and "1.14.0 or later" in out
    assert "campaigns/app/app.yaml" in out and "Server administration" in out
    assert not [r for r in gateway.requests if r["method"] == "PUT"]
    assert not [r for r in gateway.requests if r["path"] == "/v1/submissions"]


def test_a_newer_server_core_is_refused_for_its_identity_only(repo, gateway, member):
    gateway.core_identity = "1.14.1"
    rc, out = _submit(repo, gateway, member)
    assert rc == 1 and "(core_identity)" in out and "(include)" not in out


def test_a_campaign_without_includes_is_not_refused_for_them(repo, gateway, member):
    (repo.root / "campaigns" / "app" / "app.yaml").unlink()
    (repo.root / "campaigns" / "shared" / "platform.yaml").unlink()
    repo.campaign(include=None, observable_outputs={"variables": [{"name": "result"}]})
    gateway.core_identity = "1.13.0"
    rc, out = _submit(repo, gateway, member)
    assert rc == 1 and "(core_identity)" in out and "(include)" not in out
