# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Submission: the journal, the handshake refusals, the Forwarded
Environment, and the scenarios of a dropped route."""
import json

import pytest

from fim.remote.journal import FileJournal

from .conftest import TOKEN, adapter_entry, submit_once


def _sent_files(gw):
    return [r for r in gw.requests if r["method"] == "PUT"]


def _posted(gw):
    return [r for r in gw.requests if r["method"] == "POST" and r["path"] == "/v1/submissions"]


def test_journal_written_before_the_first_request(gateway, member, tmp_path, monkeypatch):
    saves = []
    real = FileJournal.save

    def spy(self, sub):
        saves.append((sub.state, len(gateway.requests),
                      any(sub.submission_id in json.dumps(r) for r in gateway.requests)))
        return real(self, sub)

    monkeypatch.setattr(FileJournal, "save", spy)
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "j", monkeypatch)
    assert run["rc"] == 0, run["out"]
    assert saves[0] == ("prepared", 0, False)
    sid = json.loads(json.dumps(_posted(gateway)[0]["body"]))["submission_id"]
    first = next(i for i, r in enumerate(gateway.requests) if sid in json.dumps(r))
    assert gateway.requests[first]["path"] == "/v1/submissions"
    journal = FileJournal(run["repo"].root).load(sid)
    assert journal.state == "succeeded" and journal.body["submission_id"] == sid
    assert set(journal.fetched) == {c.campaign_id for c in journal.campaigns}


REFUSALS = {
    # A release that reads include:, so the identity is the reason.
    "core_identity": lambda gw: setattr(gw, "core_identity", "1.14.1"),
    "api_version": lambda gw: setattr(gw, "api_version", "2.0"),
    "requirements": lambda gw: gw.unmet.append({"requirement": "core",
                                                "message": "hfim.yaml asks core >=2",
                                                "fix": "hfim server update"}),
    "no_live_worker": lambda gw: setattr(gw, "live_workers", 0),
    "free_space": lambda gw: setattr(gw, "free_bytes", 10),
}


@pytest.mark.parametrize("check", sorted(REFUSALS))
def test_handshake_refusals_before_any_file_moves(check, gateway, member, tmp_path,
                                                   monkeypatch):
    REFUSALS[check](gateway)
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "h", monkeypatch)
    assert run["rc"] == 1
    assert _sent_files(gateway) == [] and _posted(gateway) == []
    assert not [r for r in gateway.requests if r["path"] == "/v1/blobs/query"]
    text = "\n".join(run["out"])
    assert f"refused before any file was sent ({check})" in text
    assert "fix:" in text


def test_no_preparation_plan_on_the_client(gateway, member, tmp_path, monkeypatch):
    from fim.core.artifacts.staleness import StalenessService

    def refuse(*a, **kw):
        raise AssertionError("the Local Machine computed a Preparation Plan")

    for name in ("plan", "verify_golden", "golden_dir"):
        monkeypatch.setattr(StalenessService, name, refuse)
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "p", monkeypatch)
    assert run["rc"] == 0, run["out"]


def test_forwarded_environment(gateway, member, tmp_path, monkeypatch):
    """Only the Environment Inputs that have a value here travel.
    HFIM_RUNTIME, HFIM_HOME, HFIM_SIM_* and toolchain locations never do."""
    from fim.core.artifacts.inputs import ENVIRONMENT_INPUTS
    from fim.remote.commands import run_remote
    from tests.artifacts.realrepo import RealRepo
    from .conftest import fixed_service_kw
    r = RealRepo(tmp_path / "e", monkeypatch, kind="template")   # clears OPTFLAG and others
    for var, value in {"OPTFLAG": "-O3", "HFIM_RUNTIME": "docker", "HFIM_HOME": "/h/.hfim",
                       "HFIM_SIM_QEMU": "/opt/q", "ZEPHYR_BASE": "/opt/zephyr",
                       "XPACK_CC_DIR": "/opt/xpack", "AWS_SECRET": "s3cr3t"}.items():
        monkeypatch.setenv(var, value)
    monkeypatch.delenv("HFIM_NO_ONE_INSN_PER_TB", raising=False)
    member.write_servers({"lab": adapter_entry("direct", gateway, member)})
    out = []
    assert run_remote("lab", str(r.path()), [], out=out.append,
                      service_kw=fixed_service_kw(r.root)) == 0, out
    body = _posted(gateway)[0]["body"]
    assert body["forwarded_env"] == {"OPTFLAG": "-O3"}
    assert set(body["forwarded_env"]) <= set(ENVIRONMENT_INPUTS)
    assert "s3cr3t" not in json.dumps(gateway.requests)


def test_draining_gateway_refused_before_files(gateway, member, tmp_path, monkeypatch):
    gateway.draining = True
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "d", monkeypatch)
    assert run["rc"] == 1
    assert _sent_files(gateway) == [] and _posted(gateway) == []
    assert any("retry after the update" in l for l in run["out"])
    # Drained between the handshake and the submission: 503 server_draining,
    # the client prints the fix and stops with 1.
    gateway.draining = False
    gateway.drain_at_submit = True
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "d", monkeypatch)
    assert run["rc"] == 1
    text = "\n".join(run["out"])
    assert "server_draining" in text and "retry after the update" in text
    assert gateway.submissions == {}


def test_drop_during_blob_upload_then_only_missing_blobs(gateway, member, tmp_path,
                                                         monkeypatch):
    from fim.remote.commands import run_remote
    from .conftest import fixed_service_kw
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "b", monkeypatch)
    total = len([r for r in gateway.requests if r["path"].startswith("/v1/blobs/sha256")])
    assert run["rc"] == 0 and total >= 8

    gateway.reset()
    gateway.drop_blob_after = 3
    from fim.remote.preflight import PreflightService
    r = run["repo"]
    kw = fixed_service_kw(r.root)
    kw["rand"] = lambda: "aaaaaa"
    out = []
    assert run_remote("lab", str(r.path()), [], out=out.append, service_kw=kw) == 1
    assert any("only the files the Server lacks are sent" in l for l in out)
    stored = len(gateway.blobs)
    assert 0 < stored < total and gateway.submissions == {}

    gateway.drop_blob_after = None
    gateway.requests.clear()
    kw = fixed_service_kw(r.root)
    kw["rand"] = lambda: "bbbbbb"
    kw["preflight"] = PreflightService(r.root)
    out = []
    assert run_remote("lab", str(r.path()), [], out=out.append, service_kw=kw) == 0, out
    resent = [x for x in gateway.requests if x["path"].startswith("/v1/blobs/sha256")]
    assert len(resent) == total - stored
    assert len(gateway.snapshots) == 1                # staged once, the same Manifest


def test_lost_answer_after_submit_resends_same_key(gateway, member, tmp_path, monkeypatch):
    gateway.drop_submit_answers = 1
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "k", monkeypatch)
    assert run["rc"] == 0, run["out"]
    posts = _posted(gateway)
    assert len(posts) == 2
    assert posts[0]["body"] == posts[1]["body"]
    assert posts[0]["headers"]["Idempotency-Key"] == posts[1]["headers"]["Idempotency-Key"]
    assert len(gateway.submissions) == 1


def test_revoked_token_one_refresh_then_refusal(gateway, member, tmp_path, monkeypatch):
    gateway.tokens = {"another-token"}
    gateway.allow_anonymous = False
    run = submit_once(gateway, member, adapter_entry("keychain", gateway, member),
                      tmp_path / "t", monkeypatch)
    assert run["rc"] == 1
    infos = [r for r in gateway.requests if r["path"] == "/v1/info"]
    assert len(infos) == 2 and all(r["authorization"] == f"Bearer {TOKEN}" for r in infos)
    assert len(gateway.requests) == 2
    assert any("hfim remote login lab" in l for l in run["out"])


def test_older_core_on_the_server(gateway, member, tmp_path, monkeypatch):
    from fim.remote.preflight import core_identity
    gateway.core_identity = "1.10.0"
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "c", monkeypatch)
    text = "\n".join(run["out"])
    assert run["rc"] == 1
    assert "1.10.0" in text and core_identity() in text
    assert "hfim server update" in text
    assert _sent_files(gateway) == []


def test_pinned_simulator_missing_on_the_server(gateway, member, tmp_path, monkeypatch):
    gateway.installed = {"hfim-sim-qemu@9.2.0"}
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "s", monkeypatch)
    assert run["rc"] == 1
    assert any("hfim-sim-qemu@9.2.3" in l for l in run["out"])
    pre = [r for r in gateway.requests if r["path"] == "/v1/preflight"][0]["body"]
    assert pre["requirements"]["campaigns"][0]["simulator"] == "hfim-sim-qemu@9.2.3"
    assert pre["requirements"]["campaigns"][0]["requires_qemu_patches"] == ["sdhci-v4-sdma"]
    assert _sent_files(gateway) == []


def test_no_live_worker_no_inline_run(gateway, member, tmp_path, monkeypatch):
    gateway.live_workers = 0
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "w", monkeypatch)
    assert run["rc"] == 1
    assert _posted(gateway) == [] and gateway.submissions == {}
    assert any("never runs inline" in l for l in run["out"])
