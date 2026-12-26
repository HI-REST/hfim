# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Provisioning Steps, the Provisioner, prerequisites and the Clock.

A Provisioning Step has three parts: check the current state, change it,
check the result. The Provisioner runs the steps in order, writes the
Server Lock after each one, skips the steps that a stopped
run of the same command completed, and with `--dry-run` prints what each
step would change without changing it.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, List, Optional

from fim.provision import EXIT_PREREQUISITES, Refused
from fim.provision.lock import save_lock


# -- Clock ---------------------------------------------------------------

class SystemClock:
    def now(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def utc_stamp(self) -> str:
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


class FakeClock(SystemClock):
    """Tests: time moves only when the code sleeps."""

    def __init__(self, start: float = 0.0):
        self.t = float(start)
        self.slept = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds
        self.slept += seconds

    def utc_stamp(self) -> str:
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(1760000000 + int(self.t)))


# -- Prerequisites ---------------------------------------------------------

@dataclass
class HostFacts:
    linux: bool
    systemd: bool                      # systemd is PID 1
    python: Optional[str]              # interpreter path for a Server Release
    python_version: Optional[str]      # "3.11"
    python_venv: bool                  # venv and ensurepip available
    git: bool
    docker: bool                       # Docker Engine and compose v2 reachable
    sshd_dropins: bool                 # sshd includes sshd_config.d/*.conf
    sim_build: List[str] = field(default_factory=list)   # missing QEMU build deps
    sim_build_install: Optional[str] = None   # the package command for them, this distro
    feeder_build: List[str] = field(default_factory=list)   # missing Feeder Venv build deps
    feeder_build_install: Optional[str] = None   # the package command for them, this distro
    cpu_count: int = 1
    disk_free_gib: float = 100.0
    docker_desktop: bool = False


def _python_candidates() -> List[str]:
    found = []
    for v in ("3.13", "3.12", "3.11"):
        p = shutil.which(f"python{v}")
        if p:
            found.append(p)
    p3 = shutil.which("python3")
    if p3:
        found.append(p3)
    return found


def available_cpus() -> int:
    try:
        count = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        count = os.cpu_count() or 1
    try:
        with open("/sys/fs/cgroup/cpu.max") as limits:
            quota, period = limits.read().split()
        if quota != "max":
            count = min(count, max(1, int(quota) // int(period)))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return max(1, count)


def gather_facts() -> HostFacts:
    """The facts of this host. Read only."""
    linux = platform.system() == "Linux"
    systemd = os.path.isdir("/run/systemd/system")
    python = version = None
    venv_ok = False
    for cand in _python_candidates():
        r = subprocess.run([cand, "-c", "import sys, venv, ensurepip; "
                            "print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            v = r.stdout.strip()
            if tuple(int(x) for x in v.split(".")) >= (3, 11):
                python, version, venv_ok = cand, v, True
                break
    docker = False
    desktop = False
    if shutil.which("docker"):
        r = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True)
        i = subprocess.run(["docker", "info", "-f", "{{.OperatingSystem}}"],
                           capture_output=True, text=True)
        docker = r.returncode == 0 and i.returncode == 0
        desktop = "Docker Desktop" in (i.stdout or "")
    dropins = False
    try:
        with open("/etc/ssh/sshd_config") as fh:
            dropins = "sshd_config.d" in fh.read()
    except OSError:
        pass
    from fim.provision.hostdeps import install_command, missing_feeder_build, missing_sim_build
    lacking = missing_sim_build() if linux else []
    missing = [d.name for d in lacking]
    feeder = missing_feeder_build() if linux else []
    usage = shutil.disk_usage("/opt" if os.path.isdir("/opt") else "/")
    return HostFacts(linux=linux, systemd=systemd, python=python, python_version=version,
                     python_venv=venv_ok, git=bool(shutil.which("git")), docker=docker,
                     sshd_dropins=dropins, sim_build=missing,
                     sim_build_install=install_command(lacking) if lacking else None,
                     feeder_build=[d.name for d in feeder],
                     feeder_build_install=install_command(feeder) if feeder else None,
                     cpu_count=available_cpus(),
                     disk_free_gib=usage.free / 2 ** 30, docker_desktop=desktop)


def missing_prerequisites(facts: HostFacts, plan, privilege_problem: Optional[str]) -> List[str]:
    """Every missing item, so the command names all of them in one message."""
    missing = []
    if not facts.linux:
        if plan.form == "native":
            missing.append("Linux (the native Server Form needs systemd and useradd)")
    if plan.form == "native" and not facts.systemd:
        missing.append("systemd as PID 1 (the units and slices)")
    if privilege_problem:
        missing.append(f"root or sudo: {privilege_problem}")
    if plan.form == "native" and not (facts.python and facts.python_venv):
        missing.append("Python 3.11 or later with venv and ensurepip (the units run python3 -P)")
    if not facts.git:
        missing.append("git (the Release Source)")
    if not facts.docker and (plan.form == "docker" or not plan.redis_url):
        missing.append("Docker Engine with compose v2 (the fim-redis container"
                       + (" and the Server Image)" if plan.form == "docker" else ")"))
    if plan.form == "native" and plan.simulators and facts.sim_build:
        missing.append("simulator build dependencies: " + ", ".join(facts.sim_build)
                       + (f" (install them with: {facts.sim_build_install})"
                          if facts.sim_build_install else ""))
    if plan.form == "native" and facts.feeder_build:
        missing.append("Feeder Venv build dependencies: " + ", ".join(facts.feeder_build)
                       + (f" (install them with: {facts.feeder_build_install})"
                          if facts.feeder_build_install else ""))
    if plan.ssh_tunnel and not facts.sshd_dropins:
        missing.append("OpenSSH 8.2 or later with Include /etc/ssh/sshd_config.d/*.conf "
                       "(ssh_tunnel: true)")
    need = 3.0 if plan.form == "docker" else 2.0
    if facts.disk_free_gib < need:
        missing.append(f"{need:.0f} GiB of free disk for one Server Release "
                       f"({facts.disk_free_gib:.1f} GiB free)")
    return missing


def check_prerequisites(facts: HostFacts, plan, privilege_problem: Optional[str],
                        compilers: Optional[str] = None) -> None:
    """Refuse, naming every missing item at once. `compilers` is the line
    for the compilers of the plan's simulators this host lacks
    (commands.missing_compilers), which depends on the plan's packages."""
    if plan.form == "docker" and (not facts.linux or facts.docker_desktop):
        if plan.access.accounts or plan.access.port is None:
            raise Refused(
                "Account Isolation and the ssh-tunnel route need Linux: Unix socket "
                "bind mounts do not carry connections out of the Docker Desktop VM",
                fix="on this host use the open port plan: in /etc/hfim/server.yaml set "
                    "access: {accounts: false, identity: false or true, port: 127.0.0.1:8443}, "
                    "then hfim server install --docker")
    missing = missing_prerequisites(facts, plan, privilege_problem)
    if compilers:
        missing.append(compilers)
    if missing:
        fix = "install the items above, then run this command again"
        if facts.sim_build_install and any(m.startswith("simulator build") for m in missing):
            # hfim installs no OS package; it prints the one command that does.
            fix = (f"install the items above, the simulator's with: "
                   f"{facts.sim_build_install}; then run this command again")
        raise Refused("prerequisites missing, nothing was changed", items=missing,
                      fix=fix, code=EXIT_PREREQUISITES)


# -- Steps and the Provisioner -------------------------------------------

HEARTBEAT_SECONDS = 30.0


@dataclass
class Step:
    """One Provisioning Step. `check` is True when nothing needs to change."""
    name: str
    describe: str
    check: Callable[[], bool]
    change: Callable[[], None]
    verify: Callable[[], bool] = lambda: True
    files: List[str] = field(default_factory=list)   # what a dry run lists


class _Heartbeat:
    """A line every `every` seconds while a step runs. A simulator build or a
    Feeder Venv prints nothing for minutes, and a silent command cannot be
    told from a hung one. Flushed, because `| tee` makes stdout a pipe."""

    def __init__(self, name: str, out: Callable[[str], None], every: float):
        self.name = name
        self.out = out
        self.every = every
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._beat, daemon=True)

    def _beat(self) -> None:
        start = time.monotonic()
        while not self._done.wait(self.every):
            minutes, seconds = divmod(int(time.monotonic() - start), 60)
            self.out(f"  still running {self.name} ({minutes}m {seconds:02d}s)")
            sys.stdout.flush()

    def __enter__(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._done.set()
        self._thread.join()


class Provisioner:
    def __init__(self, privilege, lock, out: Callable[[str], None] = print,
                 dry_run: bool = False, heartbeat: float = HEARTBEAT_SECONDS):
        self.privilege = privilege
        self.lock = lock
        self.out = out
        self.dry_run = dry_run
        self.heartbeat = heartbeat
        self.changed: List[str] = []

    def run(self, command: str, steps: List[Step]) -> List[str]:
        was_running = bool(self.lock.data.get("running"))
        resumed = list(self.lock.data.get("steps") or []) \
            if was_running and self.lock.data.get("command") == command else []
        if resumed and not self.dry_run:
            self.out(f"resuming {command} after step {resumed[-1]}")
        if not self.dry_run:
            self.lock.begin(command)
        for step in steps:
            # Also a step the stopped run had done: the plan or the machine may
            # have changed since.
            if step.check():
                if not self.dry_run:
                    self.lock.done(step.name)
                continue
            if self.dry_run:
                self.out(f"would {step.describe}")
                for f in step.files:
                    self.out(f"  changes {f}")
                self.changed.append(step.name)
                continue
            self.out(step.describe)
            with _Heartbeat(step.name, self.out, self.heartbeat):
                step.change()
            if not step.verify():
                save_lock(self.privilege, self.lock)
                raise Refused(f"step {step.name} did not reach its result",
                              fix="run the command again; it resumes after the last "
                                  "completed step")
            self.changed.append(step.name)
            self.lock.done(step.name)
            save_lock(self.privilege, self.lock)
        if not self.dry_run:
            self.lock.finish()
            # Saved when the lock was left running, even with nothing to do:
            # unsaved, `running` stayed true on disk and every later run
            # skipped the steps it lists as done. A run that found the lock
            # finished and changed nothing writes nothing.
            if self.changed or was_running:
                save_lock(self.privilege, self.lock)
        if not self.changed:
            self.out("nothing to do")
        return self.changed


def python_runs(privilege, interpreter: Optional[str]) -> bool:
    """Whether an interpreter path exists and starts (Python upgrades)."""
    if not interpreter:
        return False
    p = privilege.path(interpreter)
    if not (p.exists() or p.is_symlink()):
        return False
    r = privilege.run([str(p), "-c", "pass"])
    return r.returncode == 0


def current_python() -> str:
    return sys.executable
