# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An in-memory Server for the offline tests.

The native adapter runs on top of it unchanged: FakeHost is a
FakePrivilege handler that plays the commands the adapter sends (the
account script of the manifest, systemctl, venv, pip, docker) against a
temporary root and an in-memory state, and a GatewayProbe that answers
from that state. Scripts are recognised by the paths the Server Package
Manifest gives, never by name.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from fim.provision.forms.native import NativeForm
from fim.provision.plan import ACTIVE_LINK, account_env, account_secret
from fim.provision.privilege import Call, FakePrivilege, Result
from fim.provision.probe import GatewayProbe, Health, ProbeError
from fim.provision.release import VERIFY_IMPORTS
from fim.provision.steps import HostFacts


@dataclass
class FakeAccount:
    enabled: bool = False
    release: Optional[str] = None
    workers: int = 1
    restarts: int = 0


@dataclass
class Load:
    queued: int = 0
    running: int = 0
    unfetched: List[str] = field(default_factory=list)
    active: List[str] = field(default_factory=list)


def linux_facts(cpu_count: int = 8) -> HostFacts:
    return HostFacts(linux=True, systemd=True, python="/usr/bin/python3.11",
                     python_version="3.11", python_venv=True, git=True, docker=True,
                     sshd_dropins=True, cpu_count=cpu_count)


class FakeSimInstaller:
    """The SimulatorInstaller of the fake host: with a privilege, it leaves
    what a native install leaves in the Machine Registry, a manifest under
    simulators/<name>/<version>/, its root in the native prefix, and there
    the compilers of a package that bundles them.

    `version` is the newest release of every package, `releases` the
    manifest of a package's newest release where a test gives one;
    `reachable` False stands for a repository that cannot be reached."""

    def __init__(self, privilege=None, version: str = "1.0.0",
                 releases: Optional[Dict[str, Dict]] = None):
        self.privilege = privilege
        self.version = version
        self.releases: Dict[str, Dict] = dict(releases or {})
        self.reachable = True
        self.installed: List[str] = []
        self.versions: List[Tuple[str, Optional[str]]] = []

    def _manifest(self, name: str) -> Dict:
        return dict(self.releases.get(name) or {"name": name, "version": self.version})

    def newest(self, name: str) -> Dict:
        if not self.reachable:
            from fim.provision import Refused
            raise Refused(f"{name}: could not reach the package repository")
        manifest = self._manifest(name)
        return {"version": str(manifest["version"]), "manifest": manifest}

    def install(self, name: str, version: Optional[str] = None) -> Dict:
        self.installed.append(name)
        self.versions.append((name, version))
        manifest = self._manifest(name)
        version = version or str(manifest["version"])
        if self.privilege is not None:
            import yaml
            from fim.provision.hostdeps import bundles_compilers, declared_compilers
            from fim.provision.plan import MACHINE_HOME, NATIVE_ROOT
            root = f"{NATIVE_ROOT}/{name}/{version}"
            native = dict((manifest.get("runtime") or {}).get("native") or {}, root=root)
            manifest = dict(manifest, version=version,
                            runtime=dict(manifest.get("runtime") or {}, native=native))
            self.privilege.write(f"{MACHINE_HOME}/simulators/{name}/{version}/manifest.yaml",
                                 yaml.safe_dump(manifest).encode())
            if bundles_compilers(manifest):
                for _, compiler in declared_compilers(manifest):
                    self.privilege.write(f"{root}/bin/{compiler}", b"#!/bin/sh\n", mode=0o755)
        return {"name": name, "version": version}


class FakeSdkInstaller:
    """The SdkInstaller of the fake host: writes what the copy would leave in
    the Machine Registry, without git."""

    def __init__(self, privilege, version: str = "1.0.0", commit: str = "c0ffee" * 7):
        self.privilege = privilege
        self.entry = {"name": "hfim-sdk", "version": version, "commit": commit}
        self.copies: List[Dict[str, str]] = []

    def describe(self) -> Dict[str, str]:
        return dict(self.entry)

    def installed(self, entry: Dict[str, str]) -> bool:
        from fim.provision.sdk import COMMIT_FILE, sdk_dir
        c = self.privilege.read(f"{sdk_dir(entry['version'])}/{COMMIT_FILE}")
        return c is not None and c.decode().strip() == entry["commit"]

    def install(self, entry: Dict[str, str]) -> Dict[str, str]:
        from fim.provision.sdk import COMMIT_FILE, sdk_dir
        d = sdk_dir(entry["version"])
        self.privilege.write(f"{d}/manifest.yaml", f"version: {entry['version']}\n".encode())
        self.privilege.write(f"{d}/build.sh", b"#!/bin/sh\n", mode=0o755)
        self.privilege.write(f"{d}/{COMMIT_FILE}", (entry["commit"] + "\n").encode())
        self.copies.append(dict(entry))
        return dict(entry)


class FakeHost:
    def __init__(self, root: Path, package, clock, sudo_ok: bool = True):
        self.root = Path(root)
        self.package = package
        self.clock = clock
        self.privilege = FakePrivilege(self.root, sudo_ok=sudo_ok, handler=self.handle)
        self.form = NativeForm(self.privilege, package)
        self.probe = _HostProbe(self)
        self.accounts: Dict[str, FakeAccount] = {}
        self.broken: Set[str] = set()          # releases whose Gateways never get healthy
        self.import_fail: Set[str] = set()     # releases that do not import
        self.no_redis_user: Set[str] = set()   # accounts whose Redis user fails
        self.load: Dict[str, Callable[[float], Load]] = {}
        self.redis_running = False
        self.redis_data: Optional[str] = None
        self.groups: Dict[str, Set[str]] = {}
        self.events: List[Tuple[str, str]] = []   # (account, action)

    # -- helpers ----------------------------------------------------------
    def p(self, server_path: str) -> Path:
        return self.root / server_path.lstrip("/")

    def active_release(self) -> Optional[str]:
        link = self.p(ACTIVE_LINK)
        if not link.is_symlink():
            return None
        return Path(os.readlink(link)).parent.name

    def _script(self, key: str) -> str:
        return str(self.package.file("native", key))

    def _account_of(self, unit: str) -> Optional[str]:
        if "@" not in unit:
            return None
        return unit.split("@", 1)[1].split(".", 1)[0]

    # -- the commands -----------------------------------------------------
    def handle(self, call: Call) -> Optional[Result]:
        a = call.argv
        if not a:
            return None
        if a[0] == self._script("account"):
            return self._account(a)
        if a[0] == self._script("account_disable"):
            acct = self.accounts.setdefault(a[1], FakeAccount())
            acct.enabled = False
            self.events.append((a[1], "disable"))
            if "--purge" in a:
                self.p(account_env(a[1])).unlink(missing_ok=True)
            return Result(0)
        if a[0] == self._script("redis_user"):
            if "--delete" in a:
                self.p(account_secret(a[1])).unlink(missing_ok=True)
            return Result(0)
        if a[0] == "systemctl":
            return self._systemctl(a)
        if len(a) >= 4 and a[1:3] == ["-m", "venv"]:
            venv = Path(a[3])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "bin" / "python3").write_text("#!fake python\n")
            (venv / "lib").mkdir(exist_ok=True)
            return Result(0)
        if a[0].endswith("/bin/pip"):
            lib = Path(a[0]).parent.parent / "lib"
            lib.mkdir(parents=True, exist_ok=True)
            (lib / "installed.txt").write_text("\n".join(a[2:]) + "\n")
            return Result(0)
        if a[0].endswith("/bin/python3") and a[1:2] == ["-P"] and VERIFY_IMPORTS in a:
            rid = Path(a[0]).parent.parent.parent.name
            if rid in self.import_fail:
                return Result(1, "", "ModuleNotFoundError: hfim_server")
            return Result(0, rid.split("+", 1)[0].replace("core-", "") + "\n")
        if "python3" in Path(a[0]).name and a[1:] == ["-c", "pass"]:
            return Result(0 if Path(a[0]).exists() else 127)
        if a[0] == "docker":
            return self._docker(a)
        if a[0].endswith("python3") and "hfim_server.redis_acl" in a:
            return Result(0, "# redis.conf\n")
        if a[0] == "usermod" and a[1] == "-aG":
            self.groups.setdefault(a[2], set()).add(a[3])
            return Result(0)
        return Result(0)

    def _account(self, a: List[str]) -> Result:
        name = a[1]
        workers = int(a[a.index("--workers") + 1]) if "--workers" in a else 1
        machine = a[a.index("--machine-env") + 1] if "--machine-env" in a else None
        lines = [f"FIM_QUEUE_NS={name}", f"FIM_WORKER_COUNT={workers}"]
        if machine and self.p(machine).is_file():
            lines += [l for l in self.p(machine).read_text().splitlines()
                      if l and not l.startswith("#")]
        if name not in self.no_redis_user:
            secret = self.p(account_secret(name))
            secret.parent.mkdir(parents=True, exist_ok=True)
            if not secret.exists():
                secret.write_text(f"s3cret-{name}-0123456789\n")
                secret.chmod(0o600)
            lines += [f"FIM_REDIS_USERNAME=fim-{name}",
                      f"FIM_REDIS_PASSWORD_FILE={account_secret(name)}"]
        env = self.p(account_env(name))
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text("\n".join(lines) + "\n")
        acct = self.accounts.setdefault(name, FakeAccount())
        acct.enabled = True
        acct.workers = workers
        acct.release = self.active_release()
        self.events.append((name, "account"))
        return Result(0)

    def _systemctl(self, a: List[str]) -> Result:
        if a[1] == "is-active":
            name = self._account_of(a[2])
            ok = bool(name and self.accounts.get(name) and self.accounts[name].enabled)
            return Result(0 if ok else 3, "active\n" if ok else "inactive\n")
        if a[1] in ("stop", "start", "restart") and len(a) > 2:
            name = self._account_of(a[2])
            if name and name in self.accounts:
                self.events.append((name, f"{a[1]} {a[2]}"))
                if a[1] in ("restart", "start"):
                    self.accounts[name].release = self.active_release()
                    self.accounts[name].restarts += 1
        return Result(0)

    def _docker(self, a: List[str]) -> Result:
        if a[1] == "inspect":
            if "{{.State.Running}}" in a:
                return Result(0 if self.redis_running else 1,
                              "true\n" if self.redis_running else "")
            return Result(0 if self.redis_data else 1, (self.redis_data or "") + "\n")
        if a[1] == "run":
            self.redis_running = True
        return Result(0)


class _HostProbe(GatewayProbe):
    def __init__(self, host: FakeHost):
        self.host = host

    def health(self, account: str) -> Health:
        acct = self.host.accounts.get(account)
        if not acct or not acct.enabled:
            raise ProbeError(f"/run/fim-{account}/api.sock: no such file")
        load = self.host.load.get(account, lambda t: Load())(self.host.clock.now())
        broken = acct.release in self.host.broken
        return Health(release=acct.release, workers_live=0 if broken else acct.workers,
                      draining=self.host.p(f"/etc/hfim/drain/{account}").exists(),
                      queued=load.queued, running=load.running,
                      unfetched=list(load.unfetched), active=list(load.active))

    def cancel(self, account: str) -> List[str]:
        load = self.host.load.get(account, lambda t: Load())(self.host.clock.now())
        if load.active:
            self.host.load[account] = lambda t: Load(unfetched=list(load.unfetched))
        return list(load.active)
