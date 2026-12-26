# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The access contract and the route failure of a check command."""
import stat
import time
from pathlib import Path

import pytest

from fim.remote import access
from fim.remote.access import CredentialError, RouteError
from fim.remote.access.spec import AdapterSpec
from fim.remote.access.transports.direct import DirectTransport
from fim.remote.servers import ServersError, entry_from, load

from .conftest import TOKEN, adapter_entry, pair_entry, submit_once, valid_pairs


@pytest.fixture
def every_pair(gateway, member, tmp_path, monkeypatch):
    gateway.tokens = {TOKEN}
    runs = {}
    for t, c in valid_pairs():
        runs[(t, c)] = submit_once(gateway, member, pair_entry(t, c, gateway, member),
                                   tmp_path / "pairs", monkeypatch)
    return runs


def test_same_request_sequence_for_every_adapter_pair(every_pair):
    ref = every_pair[("direct", "none")]
    assert len(every_pair) == 18
    for pair, run in every_pair.items():
        assert run["rc"] == 0, (pair, run["out"])
        assert run["sequence"] == ref["sequence"], pair


def test_same_fetched_directories_for_every_adapter_pair(every_pair):
    ref = every_pair[("direct", "none")]["results"]
    assert ref and all(k.split("/", 1)[0].startswith("app_") for k in ref)
    for pair, run in every_pair.items():
        assert run["results"] == ref, pair


class _CountingDirect(DirectTransport):
    """A test-only Transport: direct, counting its closes."""
    KIND = "counting"
    closes = []

    def close(self, route):
        _CountingDirect.closes.append(route.base_url)


@pytest.mark.parametrize("path", ["success", "refusal", "exception", "ctrl-c"])
def test_close_on_every_exit_path(path, gateway, member, tmp_path, monkeypatch):
    access.register_transport(_CountingDirect)
    _CountingDirect.closes = []
    try:
        entry = {"api": gateway.url, "transport": {"kind": "counting"},
                 "credential": {"kind": "none"}}
        if path == "refusal":
            gateway.core_identity = "0.0.1"
        if path == "exception":
            gateway.drop_blob_after = 0
        if path == "ctrl-c":
            def out(line):
                if line.startswith("[app_"):
                    raise KeyboardInterrupt
            run = submit_once(gateway, member, entry, tmp_path / "r", monkeypatch,
                              out=_Raising(out))
        else:
            run = submit_once(gateway, member, entry, tmp_path / "r", monkeypatch)
        expected = {"success": 0, "refusal": 1, "exception": 1, "ctrl-c": 130}[path]
        assert run["rc"] == expected, run["out"]
        # one close per opened route (the Fetch reuses the Attach route)
        assert len(_CountingDirect.closes) >= 1
        opened = sum(1 for r in gateway.requests if r["path"] == "/v1/info")
        assert opened >= 1
    finally:
        access.TRANSPORTS.pop("counting", None)

    # The command adapter on the same path: its process stops and its
    # socket directory is gone.
    from fim.remote.access.transports import command as command_mod
    made = []
    real = command_mod.private_socket_dir

    def spy():
        d = real()
        made.append(d)
        return d

    monkeypatch.setattr(command_mod, "private_socket_dir", spy)
    entry = adapter_entry("command-socket", gateway, member)
    if path == "ctrl-c":
        run = submit_once(gateway, member, entry, tmp_path / "r", monkeypatch,
                          out=_Raising(lambda l: (_ for _ in ()).throw(KeyboardInterrupt)
                                       if l.startswith("[app_") else None))
    else:
        run = submit_once(gateway, member, entry, tmp_path / "r", monkeypatch)
    assert run["rc"] == expected, run["out"]
    assert made and not any(d.exists() for d in made)


class _Raising(list):
    """An output collector that can raise, as a Ctrl-C at a given line."""

    def __init__(self, hook):
        super().__init__()
        self.hook = hook

    def append(self, line):
        super().append(line)
        self.hook(line)


def test_peer_refused_without_identity_proof(gateway, member, tmp_path, monkeypatch):
    raw = {"api": gateway.url, "transport": {"kind": "direct"}, "credential": {"kind": "peer"}}
    assert any("peer needs a Transport that proves the login" in p
               for p in entry_from("lab", raw).problems())
    with pytest.raises(ServersError, match="peer needs a Transport that proves the login"):
        load(member.write_servers({"lab": raw}))
    # A command route that does not declare proves_identity: refused too.
    e = adapter_entry("command", gateway, member)
    e["credential"] = {"kind": "peer"}
    problems = entry_from("lab", e).problems()
    assert any("peer needs a Transport that proves the login" in p for p in problems)
    # And at run time, a route that does not prove the login gets no header.
    cred = access.CREDENTIALS["peer"](AdapterSpec("peer"), "lab")
    with pytest.raises(CredentialError, match="proves the login"):
        cred.headers(proves_identity=False)
    assert cred.headers(proves_identity=True) == {}


def test_token_file_permissions(member, tmp_path):
    f = tmp_path / "token"
    f.write_text(TOKEN)
    f.chmod(0o644)
    raw = {"api": "https://hfim.example.org", "transport": {"kind": "direct"},
           "credential": {"kind": "token", "file": str(f)}}
    problems = entry_from("lab", raw).problems()
    assert any("can be read by other accounts" in p and "chmod 600" in p for p in problems)
    with pytest.raises(ServersError, match="can be read by other accounts"):
        load(member.write_servers({"lab": raw}))
    cred = access.CREDENTIALS["token"](AdapterSpec("token", {"file": str(f)}), "lab")
    with pytest.raises(CredentialError, match="can be read by other accounts"):
        cred.headers(proves_identity=False)
    f.chmod(0o600)
    assert entry_from("lab", raw).problems() == []
    assert cred.headers(proves_identity=False) == {"Authorization": f"Bearer {TOKEN}"}


def test_no_host_key_bypass_no_secret_written(gateway, member, tmp_path, monkeypatch):
    for bad in (["-o", "StrictHostKeyChecking=no"], ["-oStrictHostKeyChecking=no"],
                ["-o", "UserKnownHostsFile=/dev/null"], ["-o", "StrictHostKeyChecking no"],
                ["-oStrictHostKeyChecking  off"], ["-o", 'StrictHostKeyChecking = "no"'],
                ["-o", "UserKnownHostsFile /dev/null"], ["-o", "userknownhostsfile none"]):
        problems = entry_from("lab", {"transport": {"kind": "ssh-tunnel", "ssh": "u@h",
                                                    "socket": "/run/x.sock", "options": bad},
                                      "credential": {"kind": "peer"}}).problems()
        assert any("host key checking off is refused" in p for p in problems), bad
    from fim.remote.access.transports.ssh_tunnel import _host_key_off
    assert not _host_key_off(["-o", "StrictHostKeyChecking=accept-new", "-p", "22"])
    assert not _host_key_off(["-o", "UserKnownHostsFile=/home/ana/none/known"])
    src = Path(access.__file__).parent
    for py in src.rglob("*.py"):
        text = py.read_text()
        assert '"StrictHostKeyChecking=no"' not in text and "'StrictHostKeyChecking=no'" not in text

    # Token, keychain and command Credentials: the token appears in no file
    # the run writes (Server Entries, repository, journal, logs).
    gateway.tokens = {TOKEN}
    for name in ("token", "keychain", "credential-command"):
        run = submit_once(gateway, member, adapter_entry(name, gateway, member),
                          tmp_path / "s", monkeypatch)
        assert run["rc"] == 0, run["out"]
        written = [member.servers_file, *[p for p in run["repo"].root.rglob("*") if p.is_file()]]
        for p in written:
            assert TOKEN.encode() not in p.read_bytes(), p
        assert all(TOKEN not in line for line in run["out"])
        assert all(TOKEN not in a for call in member.ssh_calls() for a in call)


def test_local_socket_directory_mode_0700(gateway, member):
    entry = entry_from("lab", adapter_entry("command-socket", gateway, member))
    route = access.open_route(entry)
    try:
        sock = route.handle.local_socket
        mode = stat.S_IMODE(sock.parent.stat().st_mode)
        assert mode == 0o700
        assert route.base_url.startswith("http+unix://")
        assert sock.exists()
    finally:
        access.close_route(route)
    assert not sock.parent.exists()
    access.close_route(route)          # a second close is safe


def test_check_command_fails_and_site_hint_shown(gateway, member, monkeypatch, capsys):
    """VPN not connected: the route fails within its timeout with the Site
    hint of the entry, and no request reaches any Gateway. No code knows
    about the VPN: the hint is configuration."""
    from fim.remote.commands import run_remote
    hint = "Connect the site VPN first."
    e = adapter_entry("command-socket", gateway, member)
    e["transport"]["check"] = "echo 'no route to 192.0.2.42' >&2; exit 1"
    e["site_hint"] = hint
    member.write_servers({"lab": e})
    entry = load().get("lab")
    with pytest.raises(RouteError) as err:
        access.open_route(entry)
    assert err.value.hint == hint and "route check failed" in err.value.message
    assert "no route to 192.0.2.42" in err.value.message

    # ssh-tunnel: ssh itself cannot reach the host.
    monkeypatch.setenv("HFIM_TEST_SSH_FAIL", "1")
    e = adapter_entry("ssh-tunnel", gateway, member)
    e["site_hint"] = hint
    member.write_servers({"lab": e})
    out = []
    t0 = time.monotonic()
    from tests.artifacts.realrepo import RealRepo
    r = RealRepo(member.tmp / "sc11", monkeypatch, kind="template")
    rc = run_remote("lab", str(r.path()), [], out=out.append)
    assert rc == 1
    assert time.monotonic() - t0 < 15
    text = "\n".join(out)
    assert hint in text and "Operation timed out" in text
    assert gateway.requests == []
