# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Fixtures of the remote tests: a fake Gateway, an isolated Member home, a
campaign repository read through the real artifacts adapters, and one Server
Entry per adapter under test. No test opens a connection beyond loopback
and this process's own Unix sockets.
"""
import json
import os
import shutil
import stat
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fim.remote.preflight import PreflightService, core_identity

from .fake_gateway import FakeGateway

STUBS = Path(__file__).parent / "stubs"

# The tests in loopback/ and contract/ need the Test Host and its stack;
# tests/provision/live/run-in-host.sh runs them there with
# HFIM_TEST_HOST_RUN=1. Anywhere else they are not collected, so the
# offline client suite stays offline (it counts no deselection as a pass).
if os.environ.get("HFIM_TEST_HOST_RUN") != "1":
    collect_ignore = ["loopback", "contract"]
TOKEN = "tok-123"
FIXED_NOW = datetime(2026, 10, 12, 10, 15, 0, 123456)
FIXED_UTC = datetime(2026, 10, 12, 10, 15, 0, tzinfo=timezone.utc)


class MemoryKeyring:
    """An in-memory keyring backend (CONF-keychain)."""

    def __init__(self):
        import keyring.backend

        class _Backend(keyring.backend.KeyringBackend):
            priority = 1
            store: Dict[Tuple[str, str], str] = {}

            def get_password(self, service, username):
                return self.store.get((service, username))

            def set_password(self, service, username, password):
                self.store[(service, username)] = password

            def delete_password(self, service, username):
                self.store.pop((service, username), None)

        self.backend = _Backend()
        _Backend.store = {}


@pytest.fixture
def short_tmp():
    """Unix socket paths must stay short; pytest's tmp_path is too long."""
    d = tempfile.mkdtemp(prefix="hfr-", dir="/tmp")
    yield Path(d)
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def member(tmp_path, monkeypatch):
    """An isolated Member: HOME, HFIM_HOME, HFIM_SERVERS, no HFIM_ON, a
    memory keychain, and a bin/ with the stub ssh first on PATH."""
    import keyring
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HFIM_SERVERS", str(home / ".hfim" / "servers.yaml"))
    monkeypatch.delenv("HFIM_ON", raising=False)
    kr = MemoryKeyring()
    old = keyring.get_keyring()
    keyring.set_keyring(kr.backend)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("ssh", "vendor-tunnel", "op"):
        stub = bin_dir / tool
        stub.write_text(f"#!{sys.executable}\n" + (STUBS / tool).read_text().split("\n", 1)[1]
                        .replace("os.path.dirname(os.path.abspath(__file__))", repr(str(STUBS))))
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HFIM_TEST_SSH_LOG", str(tmp_path / "ssh.log"))
    from fim.remote.access.credentials import command as cred_command
    cred_command._CACHE.clear()
    yield Member(home, tmp_path, kr.backend)
    keyring.set_keyring(old)


class Member:
    def __init__(self, home: Path, tmp: Path, keyring_backend):
        self.home, self.tmp, self.keyring = home, tmp, keyring_backend
        self.servers_file = home / ".hfim" / "servers.yaml"

    def write_servers(self, servers: Dict[str, Any], default: str = "local") -> Path:
        self.servers_file.parent.mkdir(parents=True, exist_ok=True)
        self.servers_file.write_text(yaml.safe_dump(
            {"version": 1, "default": default, "servers": servers}, sort_keys=False))
        return self.servers_file

    def ssh_calls(self) -> List[List[str]]:
        f = self.tmp / "ssh.log"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.is_file() else []


@pytest.fixture
def gateway(short_tmp):
    gw = FakeGateway(core_identity())
    gw.url = gw.start_tcp()
    gw.start_unix(str(short_tmp / "gw.sock"))
    yield gw
    gw.stop()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from tests.artifacts.realrepo import RealRepo
    return RealRepo(tmp_path, monkeypatch, kind="template")


def relay_cmd(*args: str) -> str:
    return " ".join([sys.executable, str(STUBS / "relay.py"), *args])


def adapter_entry(name: str, gw: FakeGateway, member: Member) -> Dict[str, Any]:
    """The Server Entry of one conformance case. Every case reaches the same
    fake Gateway; only the route and the proof of identity differ."""
    sock = gw.socket_path
    if name == "direct":
        return {"api": gw.url, "transport": {"kind": "direct"}, "credential": {"kind": "none"}}
    if name == "command":
        return {"transport": {"kind": "command", "ready": "stdout", "timeout": 10,
                              "open": relay_cmd("--listen-tcp", "{local_port}", "--to-tcp",
                                                str(gw.port), "--print",
                                                "http://127.0.0.1:{local_port}")},
                "credential": {"kind": "none"}}
    if name == "command-socket":
        return {"transport": {"kind": "command", "ready": "socket", "timeout": 10,
                              "proves_identity": True,
                              "open": relay_cmd("--listen-unix", "{local_socket}",
                                                "--to-unix", sock)},
                "credential": {"kind": "peer"}}
    if name == "ssh-tunnel":
        return {"transport": {"kind": "ssh-tunnel", "ssh": "fim-member@lab.example",
                              "socket": sock, "options": ["-i", "~/.ssh/fim-member"],
                              "timeout": 10},
                "credential": {"kind": "peer"}}
    if name == "none":
        return {"api": gw.url, "transport": {"kind": "direct"}, "credential": {"kind": "none"}}
    if name == "token":
        f = member.tmp / "token"
        f.write_text(TOKEN + "\n")
        f.chmod(0o600)
        return {"api": gw.url, "transport": {"kind": "direct"},
                "credential": {"kind": "token", "file": str(f)}}
    if name == "keychain":
        member.keyring.set_password("hfim:lab", "access-token", TOKEN)
        return {"api": gw.url, "transport": {"kind": "direct"}, "credential": {"kind": "keychain"}}
    if name == "credential-command":
        # A password manager stand-in: the token comes from a file the
        # Server Entry only names, so the entry itself holds no secret.
        f = member.tmp / "vault" / "hfim-token"
        f.parent.mkdir(exist_ok=True)
        f.write_text(TOKEN + "\n")
        f.chmod(0o600)
        return {"api": gw.url, "transport": {"kind": "direct"},
                "credential": {"kind": "command", "command": f"cat {f}", "ttl": 60}}
    if name == "peer":
        return adapter_entry("ssh-tunnel", gw, member)
    raise KeyError(name)


TRANSPORT_CASES = ("direct", "command", "command-socket", "ssh-tunnel")
CREDENTIAL_CASES = ("none", "token", "keychain", "credential-command", "peer")


def pair_entry(transport: str, credential: str, gw: FakeGateway, member: Member) -> Dict[str, Any]:
    """The route of one transport case with the proof of one credential case."""
    entry = dict(adapter_entry(transport, gw, member))
    entry["credential"] = adapter_entry(credential, gw, member)["credential"]
    return entry


def valid_pairs() -> List[Tuple[str, str]]:
    """Every pair the access layer accepts: peer only on a route that
    proves the login."""
    proves = {"command-socket", "ssh-tunnel"}
    return [(t, c) for t in TRANSPORT_CASES for c in CREDENTIAL_CASES
            if c != "peer" or t in proves]


def fixed_service_kw(root: Path) -> Dict[str, Any]:
    """Ids and clocks that do not change between runs, so two runs of one
    Submission send the same requests."""
    return {"utcnow": lambda: FIXED_UTC, "rand": lambda: "3fa2c1",
            "client": lambda: "client-1",
            "preflight": PreflightService(root, now=lambda: FIXED_NOW)}


def tree(directory: Path) -> Dict[str, bytes]:
    return {p.relative_to(directory).as_posix(): p.read_bytes()
            for p in sorted(directory.rglob("*")) if p.is_file()}


def submit_once(gw: FakeGateway, member: Member, entry: Dict[str, Any], base: Path,
                monkeypatch, out: Optional[list] = None, **kw) -> Dict[str, Any]:
    """One full Submission of the fixture repository through `entry`, in a
    repository at the fixed path `base`/repo. Returns the exit code, the
    recorded request sequence, and the fetched results tree."""
    from fim.remote.commands import run_remote
    from tests.artifacts.realrepo import RealRepo
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    r = RealRepo(base, monkeypatch, kind="template")
    member.write_servers({"lab": entry})
    gw.reset()
    lines: list = [] if out is None else out
    rc = run_remote("lab", str(r.path()), [], out=lines.append,
                    service_kw=fixed_service_kw(r.root), **kw)
    return {"rc": rc, "sequence": gw.sequence(), "results": tree(r.root / "results")
            if (r.root / "results").is_dir() else {}, "repo": r, "out": lines}
