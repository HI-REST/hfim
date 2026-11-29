# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The "server" section of `hfim doctor`.

Printed when /etc/hfim/server.yaml exists. It changes nothing: it reads the Server Plan and the Server Lock, recomputes the content
hash of every file hfim wrote (Drift), asks each Gateway for its health,
and prints one fix command for each failed check. A warning (the sum of
`workers` above the CPU count) is not a failure.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Optional

from fim.core.artifacts.hashing import hash_bytes
from fim.provision import Refused
from fim.provision.drain import marker
from fim.provision.lock import load_lock
from fim.provision.plan import (
    MACHINE_HOME,
    ACTIVE_LINK, account_env, account_secret, load_plan,
    server_plan_path,
)
from fim.provision.probe import ProbeAccessDenied, ProbeError
from fim.provision.steps import python_runs

INSTALL = "hfim server install"
UPDATE = "hfim server update"


class _Report:
    def __init__(self, out):
        self.out = out
        self.ok = True

    def good(self, text: str) -> None:
        self.out(f"  {text}")

    def fail(self, text: str, fix: str) -> None:
        self.ok = False
        self.out(f"  {text}")
        self.out(f"    fix: {fix}")

    def warn(self, text: str) -> None:
        self.out(f"  warning: {text}")


def drift_fix(path: str, plan) -> str:
    for name in (plan.accounts if plan else {}):
        if path == account_env(name):
            return f"set workers in {server_plan_path()}, then {INSTALL}"
    return INSTALL


def _sim_build_deps():
    """(missing names, the install command for this host or None)."""
    from fim.provision.hostdeps import install_command, missing_sim_build
    lacking = missing_sim_build()
    return [d.name for d in lacking], (install_command(lacking) if lacking else None)


def _feeder_build_deps():
    """(missing names, the install command for this host or None)."""
    from fim.provision.hostdeps import install_command, missing_feeder_build
    lacking = missing_feeder_build()
    return [d.name for d in lacking], (install_command(lacking) if lacking else None)


def _compilers(r: _Report, privilege, plan, which: Callable[[str], Optional[str]]) -> None:
    """The compiler each installed version of the plan's simulators builds
    benchmarks with (its manifest's sdk.toolchains): in the version's
    prefix bin/ or on PATH, where a build looks. Native
    form only; an image carries its own."""
    from fim.provision.commands import registered_versions
    from fim.provision.hostdeps import (bundles_compilers, declared_compilers,
                                        how_to_install, install_command, missing_compilers)
    from fim.provision.plan import NATIVE_ROOT
    for sim in plan.simulators:
        for entry in registered_versions(privilege, sim):
            ref = f"{sim}@{entry['version']}"
            lacking = missing_compilers(entry["manifest"], entry["root"] or "", which)
            arch = dict((c, a) for a, c in declared_compilers(entry["manifest"]))
            for dep in lacking:
                what = (f"{dep.name}, the compiler {ref} builds {arch[dep.name]} benchmarks "
                        f"with, is neither in its prefix's bin/ nor on PATH")
                if bundles_compilers(entry["manifest"]):
                    r.fail(f"{what}; its install puts it there",
                           f"HFIM_HOME={MACHINE_HOME} HFIM_NATIVE_ROOT={NATIVE_ROOT} "
                           f"HFIM_RUNTIME=native sudo hfim sim update {ref} --rebuild")
                else:
                    r.fail(f"{what}: a campaign on {ref} cannot build",
                           how_to_install([dep], install_command([dep]))
                           .replace("install them with: ", "", 1))


def server_section(privilege, probe=None, form=None, cpu_count: Optional[int] = None,
                   out: Callable[[str], None] = print,
                   sim_build_deps: Optional[Callable[[], tuple]] = None,
                   which: Optional[Callable[[str], Optional[str]]] = None,
                   feeder_build_deps: Optional[Callable[[], tuple]] = None) -> bool:
    r = _Report(out)
    out("server:")
    try:
        plan_path = server_plan_path()
        plan = load_plan(privilege.path(plan_path))
        r.good(f"plan {plan_path}: form {plan.form}, access {plan.access.combination}, "
               f"accounts {', '.join(plan.accounts)}")
        if form is not None:
            form.use_plan(plan)
    except Refused as exc:
        plan = None
        r.fail(exc.reason, exc.fix or f"fix {server_plan_path()}")
    if sim_build_deps is not None and plan is not None and plan.form == "native" \
            and plan.simulators:
        # The next install or update builds the plan's simulators and
        # refuses without these; hfim installs no OS package, so the fix is
        # the command for this distribution.
        names, command = sim_build_deps()
        if names:
            r.fail(f"simulator build dependencies missing: {', '.join(names)} (the next "
                   f"{INSTALL} or {UPDATE} refuses)",
                   command or "install them with this distribution's package manager")
    if feeder_build_deps is not None and plan is not None and plan.form == "native":
        names, command = feeder_build_deps()
        if names:
            r.fail(f"Feeder Venv build dependencies missing: {', '.join(names)} (the next "
                   f"{INSTALL} or {UPDATE} refuses)",
                   command or "install them with this distribution's package manager")
    lock = load_lock(privilege)
    if lock is None:
        r.fail("no Server Lock: hfim did not install this Server yet", INSTALL)
        return r.ok

    active = lock.release(lock.active)
    release_python_gone = False
    if active is None:
        r.fail("no Active Release", INSTALL)
    else:
        r.good(f"Active Release {active['id']}")
        if plan is not None and plan.form == "native":
            link = privilege.path(ACTIVE_LINK)
            want = f"releases/{active['id']}/venv"
            if not link.is_symlink() or not os.readlink(link).endswith(want):
                r.fail(f"{ACTIVE_LINK} does not link to the Active Release", UPDATE)
        if active.get("python") and not python_runs(privilege, active["python"]):
            release_python_gone = True
            r.fail(f"release interpreter {active['python']} missing", UPDATE)
        recorded = active.get("content_hash")
        venv_lib = privilege.path(f"/opt/hfim/releases/{active['id']}/venv/lib")
        if recorded and venv_lib.is_dir():
            from fim.provision.forms.native import release_hash
            if release_hash(venv_lib) != recorded:
                r.fail(f"the staged release {active['id']} changed after staging", UPDATE)

    if plan is not None and plan.sdk:
        # A template that compiles with hfim-sdk finds it here.
        from fim.provision.sdk import registry_sdks
        want = lock.data.get("sdk") or {}
        have = registry_sdks(privilege)
        if not want:
            r.fail(f"no hfim-sdk in the Machine Registry {MACHINE_HOME}/sdk; "
                   "a template that compiles with it fails on this Server", UPDATE)
        elif have.get(want["version"]) != want["commit"]:
            r.fail(f"hfim-sdk@{want['version']} in {MACHINE_HOME}/sdk is not the copy "
                   f"of {want['commit'][:12]} the Server Lock names", UPDATE)
        else:
            r.good(f"hfim-sdk {', '.join(sorted(have))} in the Machine Registry "
                   f"(the lock names {want['version']} at {want['commit'][:12]})")

    if plan is not None and plan.simulators:
        # Each package the plan names, in the Machine Registry a campaign on
        # this Server runs from. Doctor named only the SDKs here, so a plan
        # that gained a simulator gave no word whether the update built it.
        registered = {s.get("name") for s in lock.data.get("simulators") or []
                      if isinstance(s, dict)}
        # In native form they are on this host; in docker form inside the
        # Server Image, which the installer checked, so the lock says it.
        versions: dict = {}
        if plan.form == "native":
            sims = privilege.path(f"{MACHINE_HOME}/simulators")
            versions = {d.name: sorted(v.name for v in d.iterdir() if v.is_dir())
                        for d in sims.iterdir() if d.is_dir()} if sims.is_dir() else {}
        missing = [n for n in plan.simulators if n not in registered
                   or (plan.form == "native" and not versions.get(n))]
        if missing:
            r.fail(f"{', '.join(missing)}: in {server_plan_path()} but not in the Machine Registry "
                   f"{MACHINE_HOME}/simulators", UPDATE)
        else:
            r.good("simulators " + ", ".join(
                f"{n} {', '.join(versions[n])}" if versions.get(n) else n
                for n in plan.simulators) + " in the Machine Registry")
        if plan.form == "native" and which is not None:
            _compilers(r, privilege, plan, which)

    for path, digest in sorted(lock.data["files"].items()):
        current = privilege.read(path)
        if current is None or hash_bytes(current) != digest:
            r.fail(f"Drift: {path} differs from what hfim wrote", drift_fix(path, plan))

    for name in sorted((plan.accounts if plan else {})):
        entry = lock.account(name) or {}
        if entry.get("state") != "enabled":
            r.fail(f"account {name} is in the plan but not enabled", INSTALL)
            continue
        if not privilege.exists(account_secret(name)):
            r.fail(f"account {name} has no Redis user password file "
                   f"{account_secret(name)}", INSTALL)
        if form is not None:
            diagnose = getattr(form, "diagnose", None)
            if form.name == "docker":
                for problem in form.sdk_mount_problems(name):
                    r.fail(f"account {name}: {problem}", INSTALL)
            for problem in form.account_problems(name):
                if diagnose is not None and " unit is " in problem:
                    continue    # printed below, with its journal and cause
                # A Python upgrade breaks the Feeder Venvs and the release
                # together; the update stages a release on the new Python
                # and makes each Feeder Venv again.
                feeder = "Feeder Venv" in problem
                r.fail(problem, UPDATE if feeder and release_python_gone else INSTALL)
            for unit in (diagnose(name) if diagnose else []):
                r.fail(f"account {name}: {unit['unit']} is {unit['state']}; cause: "
                       f"{unit['cause']}; last {len(unit['journal'])} journal lines:",
                       unit["fix"])
                for line in unit["journal"]:
                    out(f"      | {line}")
        if privilege.exists(marker(name)):
            r.fail(f"account {name} is drained ({marker(name)} exists)",
                   f"{UPDATE}   # an update that stopped left it")
        if probe is not None:
            try:
                h = probe.health(name)
                if h.release != lock.active or h.workers_live < 1:
                    log = form.log_command(name, "gateway") if form else "journalctl -n 20"
                    r.fail(f"account {name}: Gateway reports release {h.release} with "
                           f"{h.workers_live} live worker(s); log: {log}", INSTALL)
                else:
                    r.good(f"account {name}: healthy, {h.workers_live} live worker(s)")
            except (ProbeAccessDenied, PermissionError) as exc:
                # The account's socket is the account's: an admin's login
                # cannot open it, and that says nothing about the Gateway.
                # It read as "does not answer, fix: hfim server install".
                import getpass
                r.warn(f"account {name}: Gateway not checked: {getpass.getuser()} may not "
                       f"open its socket ({exc}); `sudo hfim doctor` checks it")
            except ProbeError as exc:
                log = form.log_command(name, "gateway") if form else "journalctl -n 20"
                r.fail(f"account {name}: Gateway does not answer ({exc}); log: {log}",
                       INSTALL)

    if plan is not None:
        cores = cpu_count or os.cpu_count() or 1
        total = sum(s.workers for n, s in plan.accounts.items()
                    if (lock.account(n) or {}).get("state") == "enabled")
        if total > cores:
            r.warn(f"the accounts run {total} workers on {cores} cores; injections "
                   "of one Submission are capped at floor(min(cores, workers) / harts), "
                   "but two accounts together can still oversubscribe the host")
    return r.ok


def server_doctor(out: Callable[[str], None] = print) -> bool:
    """The section as `hfim doctor` runs it on a Server. Reads only."""
    from fim.provision.privilege import RootPrivilege
    from fim.provision.probe import SocketProbe
    privilege = RootPrivilege(Path("/"))
    form = None
    lock = load_lock(privilege)
    pkg_path = ((lock.data.get("package") or {}).get("path")) if lock else None
    if pkg_path and Path(pkg_path, "manifest.yaml").is_file():
        from fim.provision.forms.docker import DockerForm
        from fim.provision.forms.native import NativeForm
        from fim.provision.package import load_package
        from fim.provision.release import image_tag
        try:
            package = load_package(Path(pkg_path))
            if lock.data.get("form") == "docker":
                form = DockerForm(privilege, package,
                                  ((lock.release(lock.active) or {}).get("image") or image_tag(lock.active))
                                  if lock.active else None)
            else:
                form = NativeForm(privilege, package)
        except Refused:
            form = None
    import shutil
    return server_section(privilege, SocketProbe(), form, out=out,
                          sim_build_deps=_sim_build_deps, which=shutil.which,
                          feeder_build_deps=_feeder_build_deps)
