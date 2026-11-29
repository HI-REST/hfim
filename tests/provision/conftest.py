# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Fixtures: a fake Server under a temporary root and a stub hfim-server.

No network, no docker, no real host. The native adapter runs unchanged on
top of the fake host (fim/provision/forms/fake.py).
"""

import os
import shutil
from pathlib import Path

import pytest
import yaml

from fim.provision.commands import Server, run
from fim.provision.forms.fake import FakeHost, FakeSdkInstaller, FakeSimInstaller, linux_facts
from fim.provision.package import load_package
from fim.provision.plan import MACHINE_LOCK, PLAN_PATH
from fim.provision.steps import FakeClock

STUB_SERVER = Path(__file__).parent / "stub_server"
STUB_SIM = Path(__file__).parent / "stub_sim"
CORE = "1.11.12"


class Box:
    """One fake Server: the ports, the output lines, and helpers."""

    def __init__(self, tmp_path, package_dir=STUB_SERVER, core=CORE, facts=None,
                 environ=None, euid=0, sudo_ok=True):
        self.root = tmp_path / "host"
        (self.root / "usr" / "bin").mkdir(parents=True, exist_ok=True)
        (self.root / "usr" / "bin" / "python3.11").write_text("#!fake\n")
        (self.root / "run").mkdir(exist_ok=True)
        self.clock = FakeClock()
        self.package = load_package(Path(package_dir))
        self.host = FakeHost(self.root, self.package, self.clock, sudo_ok=sudo_ok)
        self.lines = []
        self.sims = FakeSimInstaller(self.host.privilege)
        self.sdk = FakeSdkInstaller(self.host.privilege)
        self.srv = Server(privilege=self.host.privilege, form=self.host.form,
                          package=self.package, probe=self.host.probe, clock=self.clock,
                          facts=facts or linux_facts(), sims=self.sims, core_version=core,
                          environ=environ if environ is not None else
                          {"SUDO_USER": "ana", "USER": "root"},
                          euid=euid, out=self.lines.append, sdk=self.sdk)

    def install(self, form=None, force=False, dry_run=False):
        self.srv.force, self.srv.dry_run = force, dry_run
        self.lines.clear()
        return run(self.srv, "install", form)

    def update(self, core=None, force=False):
        if core:
            self.srv.core_version = core
        self.srv.force = force
        self.lines.clear()
        return run(self.srv, "update")

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def p(self, server_path: str) -> Path:
        return self.root / server_path.lstrip("/")

    def plan(self) -> dict:
        return yaml.safe_load(self.p(PLAN_PATH).read_text())

    def write_plan(self, data: dict) -> None:
        self.p(PLAN_PATH).parent.mkdir(parents=True, exist_ok=True)
        self.p(PLAN_PATH).write_text(yaml.safe_dump(data, sort_keys=False))

    def edit_plan(self, **changes) -> None:
        data = self.plan()
        for key, value in changes.items():
            data[key] = value
        self.write_plan(data)


def snapshot(root: Path, skip=(MACHINE_LOCK,)):
    """Every file and link under root, with its content, except `skip`."""
    skipped = {str(root / s.lstrip("/")) for s in skip}
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if str(p) in skipped:
                continue
            if p.is_symlink():
                out[str(p.relative_to(root))] = "link:" + os.readlink(p)
            elif p.is_file():
                out[str(p.relative_to(root))] = p.read_bytes()
    return out


def changing_calls(calls):
    """The commands that may change the host. Reads are left out: unit
    state, the journal, `docker inspect`, a PING with the account's own
    Redis user, and an interpreter that prints its version."""
    out = []
    for c in calls:
        a = c.argv
        if a[:2] == ["systemctl", "is-active"] or a[:1] == ["journalctl"]:
            continue
        if a[:2] == ["docker", "inspect"]:
            continue
        if a[:2] == ["docker", "exec"] and "redis-cli" in a and c.input == b"PING\n":
            continue
        if os.path.basename(a[0]).startswith("python3") and a[1:2] == ["-c"]:
            continue
        if a[:1] == ["runuser"] and "pyvenv.cfg" in a[-1]:   # the Feeder Venv, as its account
            continue
        out.append(a)
    return out


def copy_stub(tmp_path, name="hfim-server", src=STUB_SERVER) -> Path:
    dst = tmp_path / name
    shutil.copytree(src, dst)
    return dst


@pytest.fixture(autouse=True)
def _default_plan_path(monkeypatch):
    """A Box keeps its plan at the default path under its own root."""
    monkeypatch.delenv("HFIM_SERVER_PLAN", raising=False)


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


@pytest.fixture
def make_box(tmp_path):
    def _make(**kw):
        return Box(tmp_path, **kw)
    return _make
