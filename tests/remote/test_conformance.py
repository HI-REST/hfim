# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Adapter conformance: one suite, run once per adapter.

Each case drives one full Submission of the fixture repository through
fake_gateway.py with that adapter, and through the reference route (direct
with no credential), then asserts the same request sequence (apart from
the base URL and the Authorization header) and the same fetched campaign
directories. A new adapter passes this suite or it
does not merge.
"""

from .conftest import TOKEN, adapter_entry, submit_once


def _conform(name, gateway, member, tmp_path, monkeypatch):
    gateway.tokens = {TOKEN}
    ref = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "conf", monkeypatch)
    got = submit_once(gateway, member, adapter_entry(name, gateway, member),
                      tmp_path / "conf", monkeypatch)
    assert ref["rc"] == 0, ref["out"]
    assert got["rc"] == 0, got["out"]
    assert got["sequence"] == ref["sequence"]          # same request sequence
    assert got["results"] == ref["results"]            # same fetched directories
    assert got["results"], "the Submission fetched nothing"
    return got


def test_CONF_direct(gateway, member, tmp_path, monkeypatch):
    got = _conform("direct", gateway, member, tmp_path, monkeypatch)
    assert all(r["authorization"] is None for r in gateway.requests)
    assert got["results"]


def test_CONF_command(gateway, member, tmp_path, monkeypatch):
    """ready: stdout. The route is the URL the Site command prints."""
    _conform("command", gateway, member, tmp_path, monkeypatch)
    assert gateway.requests, "nothing reached the Gateway through the command route"


def test_CONF_ssh_tunnel(gateway, member, tmp_path, monkeypatch):
    """The rendered ssh command and the readiness rule, with a stub ssh."""
    _conform("ssh-tunnel", gateway, member, tmp_path, monkeypatch)
    calls = member.ssh_calls()
    assert calls, "the stub ssh never ran"
    argv = calls[-1]
    assert argv[:5] == ["-N", "-o", "ExitOnForwardFailure=yes", "-o", "BatchMode=yes"]
    assert argv[-1] == "fim-member@lab.example"
    local, _, remote = argv[argv.index("-L") + 1].partition(":")
    assert remote == gateway.socket_path
    assert local.endswith("/api.sock") and "{local_socket}" not in local
    assert argv[argv.index("-i") + 1] == str(member.home / ".ssh" / "fim-member")
    assert not any("StrictHostKeyChecking" in a for a in argv)


def test_CONF_none(gateway, member, tmp_path, monkeypatch):
    _conform("none", gateway, member, tmp_path, monkeypatch)
    assert all(r["authorization"] is None for r in gateway.requests)


def test_CONF_token(gateway, member, tmp_path, monkeypatch):
    _conform("token", gateway, member, tmp_path, monkeypatch)
    assert {r["authorization"] for r in gateway.requests} == {f"Bearer {TOKEN}"}


def test_CONF_keychain(gateway, member, tmp_path, monkeypatch):
    _conform("keychain", gateway, member, tmp_path, monkeypatch)
    assert {r["authorization"] for r in gateway.requests} == {f"Bearer {TOKEN}"}


def test_CONF_credential_command(gateway, member, tmp_path, monkeypatch):
    _conform("credential-command", gateway, member, tmp_path, monkeypatch)
    assert {r["authorization"] for r in gateway.requests} == {f"Bearer {TOKEN}"}


def test_CONF_peer(gateway, member, tmp_path, monkeypatch):
    """peer adds no header; the route (ssh-tunnel) proves the login."""
    _conform("peer", gateway, member, tmp_path, monkeypatch)
    assert all(r["authorization"] is None for r in gateway.requests)
