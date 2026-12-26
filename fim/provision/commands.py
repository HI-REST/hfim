# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim server install` and `hfim server update`.

Two verbs, the verbs of `hfim sim`, with its PATH argument
and its `--no-update` and `--dry-run` flags. Every other change is an edit
of the Server Plan followed by `hfim server install`. `hfim doctor`
reports the state.

Exit codes: 0 done or nothing to do, 1 refused, 2 usage, 3 prerequisites
missing, 4 Health Check failed and Rollback done, 5 Drain time limit
reached and nothing changed.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import os
import shutil
import stat
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from fim.core.artifacts.hashing import hash_bytes
from fim.provision import EXIT_OK, EXIT_ROLLED_BACK, Refused
from fim.provision.drain import DrainCoordinator
from fim.provision.fresh_layout import check_layout, prepare_layout
from fim.provision.layout_units import sync_unit_aliases
from fim.provision.lock import ServerLock, load_lock, save_lock
from fim.provision.package import SERVER_PACKAGE, load_package
from fim.provision.plan import (
    ACCOUNT_INPUT, ACTIVE_LINK, ADMIN_SECRET, BACKUP_DIR, MACHINE_HOME,
    LOCK_PATH, MACHINE_LOCK, MEMBER_GROUP, NATIVE_ROOT, SSHD_DROPIN, ServerPlan, account_env,
    account_login, account_secret, check_account_name, check_against_host,
    default_account_name, default_plan, load_plan, parse_plan, plan_lines, server_plan_path,
)
from fim.provision.probe import ProbeError
from fim.provision.sdk import SdkInstaller, sdk_dir
from fim.provision.release import ReleaseStager, prune_releases, select_release
from fim.provision.steps import Provisioner, Step, check_prerequisites
from fim.provision.switch import Switcher
from fim.provision import switch_recovery

LOCK_WAIT_SECONDS = 10.0

# OpenSSH checks a Unix socket forward (-L <socket>:<path>) against the same
# local-forward permission as a TCP one: `AllowTcpForwarding no` also refuses
# the socket forward of a Server Route (OpenSSH 9.2, Debian 12). So the
# group gets local forwards only: no remote listener, no X11.
# A Member with a shell login reaches loopback ports from that shell anyway;
# Redis there refuses every command without its password.
SSHD_RULE = (
    "# Written by hfim server install (ssh_tunnel: true in /etc/hfim/server.yaml).\n"
    f"Match Group {MEMBER_GROUP}\n"
    "    AllowStreamLocalForwarding local\n"
    "    AllowTcpForwarding local\n"
    "    X11Forwarding no\n"
)


class HfimSimInstaller:
    """SimulatorInstaller: the existing `hfim sim install`, in native form,
    into the Machine Registry (HFIM_HOME=/opt/hfim/home, HFIM_RUNTIME=native)
    with the builds in /opt/hfim/sim (HFIM_NATIVE_ROOT). The checkout
    beside the hfim-server checkout is named outright: `hfim sim install`
    does not look for one in its working directory."""

    def __init__(self, privilege, cwd: Path):
        self.privilege = privilege
        self.cwd = cwd

    def newest(self, name: str) -> Dict:
        """The release install() takes: the newest release tag of `name`,
        {"version", "manifest"}, its manifest read from the tag. Raises
        Refused when the repository cannot be reached or holds
        no release."""
        from fim.install import simulators as S
        from fim.install.remote import InstallError
        try:
            version, _ = S.release_tag(name)
            return {"version": version, "manifest": S.release_manifest(name, version)}
        except InstallError as exc:
            raise Refused(str(exc)) from None

    def install(self, name: str, version: Optional[str] = None) -> Dict:
        env = {"HFIM_HOME": MACHINE_HOME, "HFIM_NATIVE_ROOT": NATIVE_ROOT,
               "HFIM_RUNTIME": "native"}
        # The checkout beside the hfim-server checkout builds without the
        # network, when it is the version asked for; else the release tag.
        checkout = Path(self.cwd) / name
        here: List[str] = []
        if (checkout / "manifest.yaml").is_file():
            from fim.install.simulators import manifest_data
            have = str(manifest_data(checkout / "manifest.yaml").get("version") or "")
            if version is None or have == version:
                here, version = [str(checkout)], have or version
        ref = name if here or version is None else f"{name}@{version}"
        r = self.privilege.run([sys.executable, "-P", "-m", "fim.cli", "sim", "install",
                                ref, *here, "--no-update"], env=env, cwd=str(self.cwd))
        if r.returncode != 0:
            raise Refused(f"hfim sim install {ref} failed in native form: "
                          f"{(r.stderr or r.stdout).strip()[-300:]}",
                          fix=f"HFIM_HOME={MACHINE_HOME} HFIM_NATIVE_ROOT={NATIVE_ROOT} "
                              f"HFIM_RUNTIME=native sudo hfim sim install {ref} "
                              f"{' '.join(here)}   # to read the full output")
        return {"name": name, "version": version} if version else {"name": name}


@dataclass
class Server:
    """Everything one command needs: the ports and the options."""
    privilege: object
    form: object
    package: object
    probe: object
    clock: object
    facts: object
    sims: object
    core_version: str
    environ: Dict[str, str] = field(default_factory=lambda: dict(os.environ))
    euid: int = 0
    out: Callable[[str], None] = print
    force: bool = False
    dry_run: bool = False
    core_identity: Optional[str] = None   # the Core Identity, when not the version
    core_source: Optional[str] = None     # where a release installs hfim from
    sdk: object = None                    # SdkInstaller; None in the docker form
    catalog: object = None
    which: Callable[[str], Optional[str]] = shutil.which   # a program on PATH


# -- helpers ---------------------------------------------------------------

def simulator_releases(srv: Server, plan: ServerPlan) -> Dict[str, Optional[Dict]]:
    """The release each simulator of the plan would be installed at, by
    name: {"version", "manifest"}, or None when the installer cannot say
    (the docker form, whose image holds the packages, or a repository it
    cannot reach, said in a line)."""
    newest = getattr(srv.sims, "newest", None)
    out: Dict[str, Optional[Dict]] = {}
    for sim in plan.simulators:
        if srv.catalog:
            from fim.install.simulators import manifest_data
            checkout = srv.catalog.simulators.get(sim)
            if checkout is None:
                raise Refused(f"release {srv.catalog.release} does not include {sim}",
                              fix="select a release with the simulators in the server plan, "
                                  "or supply your custom server checkout")
            manifest = manifest_data(checkout / "manifest.yaml")
            if plan.form == "docker":
                srv.form.pinned_simulators[sim] = str(manifest["version"])
            out[sim] = ({"version": str(manifest["version"]), "manifest": manifest}
                        if plan.form == "native" else None)
            continue
        out[sim] = None
        if newest is None:
            continue
        try:
            out[sim] = newest(sim)
        except Refused as exc:
            srv.out(f"{sim}: its newest release is not known ({exc.reason}); the versions "
                    f"installed stay, and one is installed by name if none is")
    return out


def registered_versions(privilege, sim: str) -> List[Dict]:
    """The versions of `sim` in the Machine Registry, oldest first: each
    {"version", "manifest", "root"}, root being its native prefix on this
    host (None when the manifest names none)."""
    from fim.core.simulator_manifest import _vtuple
    from fim.install.simulators import manifest_data
    base = privilege.path(f"{MACHINE_HOME}/simulators/{sim}")
    found = []
    for d in sorted(base.iterdir(), key=lambda d: _vtuple(d.name)) if base.is_dir() else []:
        if not (d / "manifest.yaml").is_file():
            continue
        data = manifest_data(d / "manifest.yaml")
        root = (((data.get("runtime") or {}).get("native") or {}).get("root"))
        found.append({"version": d.name, "manifest": data,
                      "root": str(privilege.path(str(root))) if root else None})
    return found


def missing_compilers(srv: Server, plan: ServerPlan,
                      releases: Dict[str, Optional[Dict]]) -> Optional[str]:
    """The prerequisite line for the compilers the plan's simulators build
    benchmarks with (their manifests' sdk.toolchains) that this host lacks,
    native form only (an image carries its own): the release about to be
    installed, else the newest one installed. None when nothing is missing."""
    from fim.provision.hostdeps import how_to_install, install_command
    from fim.provision.hostdeps import missing_compilers as lacking
    if plan.form != "native":
        return None
    deps, who = [], []
    for sim in plan.simulators:
        installed = registered_versions(srv.privilege, sim)
        release = releases.get(sim)
        if release is not None:
            same = [r for r in installed if r["version"] == release["version"]]
            manifest, root = release["manifest"], (same[0]["root"] if same else None)
            version = release["version"]
        elif installed:
            manifest, root, version = (installed[-1]["manifest"], installed[-1]["root"],
                                       installed[-1]["version"])
        else:
            continue
        for dep in lacking(manifest, root, srv.which):
            who.append(f"{dep.name} ({sim}@{version})")
            if all(d.name != dep.name for d in deps):
                deps.append(dep)
    if not deps:
        return None
    return (f"the compilers the simulator packages build benchmarks with: {', '.join(who)} "
            f"({how_to_install(deps, install_command(deps))})")


def simulator_steps(srv: Server, plan: ServerPlan, lock: ServerLock,
                    releases: Dict[str, Optional[Dict]], where: str) -> List[Step]:
    """One step per simulator of the plan. When the installer names the
    release it would install, the step is that release: installed when the
    Machine Registry lacks that version, beside the versions installed
    before, which campaigns and templates may still pin. Otherwise it is
    the package by name."""
    steps: List[Step] = []
    for sim in plan.simulators:
        version = (releases.get(sim) or {}).get("version")

        def install_sim(sim=sim, version=version):
            entry = srv.sims.install(sim, version) if version else srv.sims.install(sim)
            entry = entry if isinstance(entry, dict) and entry.get("name") == sim \
                else {"name": sim}
            if entry not in lock.data["simulators"]:
                lock.data["simulators"].append(entry)
        if version:
            manifest = f"{MACHINE_HOME}/simulators/{sim}/{version}/manifest.yaml"
            steps.append(Step(f"simulator:{sim}@{version}",
                              f"install {sim}@{version}, its newest release, {where}",
                              check=lambda manifest=manifest: srv.privilege.exists(manifest),
                              change=install_sim))
        else:
            steps.append(Step(f"simulator:{sim}", f"install {sim} {where}",
                              check=lambda sim=sim: any(s.get("name") == sim
                                                        for s in lock.data["simulators"]),
                              change=install_sim))
    return steps


def sdk_steps(srv: Server, plan: ServerPlan, lock: ServerLock) -> List[Step]:
    """hfim-sdk into the Machine Registry: copied again only
    when the checkout's version or commit differs from what the lock names."""
    if srv.sdk is None or not plan.sdk:
        return []
    entry = srv.sdk.describe()

    def install_sdk():
        lock.data["sdk"] = srv.sdk.install(entry)

    return [Step(f"sdk:{entry['version']}",
                 f"install {entry['name']}@{entry['version']} ({entry['commit'][:12]}) into "
                 f"the Machine Registry {MACHINE_HOME}",
                 check=lambda: lock.data.get("sdk") == entry and srv.sdk.installed(entry),
                 change=install_sdk, verify=lambda: srv.sdk.installed(entry),
                 files=[sdk_dir(entry["version"])])]


def replacing_sdk(srv: Server, plan: ServerPlan) -> Optional[str]:
    if not plan.sdk or srv.sdk is None:
        return None
    entry = srv.sdk.describe()
    path = sdk_dir(entry["version"])
    if srv.privilege.exists(path) and not srv.sdk.installed(entry):
        return path
    return None


def render_input(plan: ServerPlan, form_values: Optional[Dict[str, str]] = None) -> bytes:
    """The file handed to the account content: the same for every account.
    `form_values` are the lines of the Server Form (the Server Image)."""
    lines = ["# Written by hfim server install from /etc/hfim/server.yaml. Do not edit.",
             "# Machine Environment"]
    lines += [f"{k}={v}" for k, v in plan.machine_environment().items()]
    lines.append("# Socket access of the Access Policy")
    lines += [f"{k}={v}" for k, v in plan.access.socket_values().items()]
    if form_values:
        lines.append(f"# The {plan.form} Server Form")
        lines += [f"{k}={v}" for k, v in sorted(form_values.items())]
    return ("\n".join(lines) + "\n").encode()


def account_fingerprint(plan: ServerPlan, name: str,
                        form_values: Optional[Dict[str, str]] = None) -> Dict:
    s = plan.accounts[name]
    return {"workers": s.workers, "ssh_key": s.ssh_key, "form": plan.form,
            "access": [plan.access.accounts, plan.access.identity, plan.access.port],
            "input": hash_bytes(render_input(plan, form_values))}


def drifted(srv: Server, lock: ServerLock, path: str) -> bool:
    recorded = lock.data["files"].get(path)
    if recorded is None:
        return False
    current = srv.privilege.read(path)
    return current is None or hash_bytes(current) != recorded


def backup(srv: Server, lock: ServerLock, path: str, stamp: str) -> None:
    """Hand edits are Drift: keep the old content before writing."""
    current = srv.privilege.read(path)
    if current is None:
        return
    dest = f"{BACKUP_DIR}/{stamp}/{path.lstrip('/')}"
    srv.privilege.write(dest, current, mode=0o600)
    srv.out(f"Drift in {path}: the old content is saved in {BACKUP_DIR}/{stamp}/")


def write_managed(srv: Server, lock: ServerLock, path: str, content: bytes,
                  stamp: str, mode: int = 0o644) -> None:
    if drifted(srv, lock, path):
        backup(srv, lock, path, stamp)
    srv.privilege.write(path, content, mode=mode)
    lock.record_file(path, content)


def managed_ok(srv: Server, lock: ServerLock, path: str, content: bytes) -> bool:
    current = srv.privilege.read(path)
    return current == content and lock.data["files"].get(path) == hash_bytes(content)


def admin_login(srv: Server) -> Optional[str]:
    login = srv.environ.get("SUDO_USER")
    if login and login != "root":
        return login
    if srv.euid != 0:
        return srv.environ.get("USER")
    return None


# -- the machine lock -----------------------------------------------------

class MachineLock:
    def __init__(self, srv: Server):
        self.srv = srv
        self.fd = None

    def __enter__(self):
        path = self.srv.privilege.path(MACHINE_LOCK)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            self.fd = os.open(path, flags)
        except FileNotFoundError:
            # /run is recreated at boot. Two commands acquiring the first
            # lock must open the same inode even if both saw it missing.
            self.srv.privilege.ensure_lock_file(MACHINE_LOCK)
            self.fd = os.open(path, flags)
        except OSError as exc:
            raise Refused(f"cannot open {MACHINE_LOCK}: {exc.strerror}") from exc
        if not stat.S_ISREG(os.fstat(self.fd).st_mode):
            os.close(self.fd)
            self.fd = None
            raise Refused(f"{MACHINE_LOCK} is not a regular file")
        start = self.srv.clock.now()
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError as exc:
                if exc.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
            if self.srv.clock.now() - start >= LOCK_WAIT_SECONDS:
                os.close(self.fd)
                self.fd = None
                raise Refused(f"another hfim server command holds {MACHINE_LOCK}",
                              fix="wait for it to finish, then run this command again")
            self.srv.clock.sleep(0.5)

    def __exit__(self, *exc):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
        return False


# -- accounts --------------------------------------------------------------

def account_ok(srv: Server, lock: ServerLock, plan: ServerPlan, name: str) -> bool:
    entry = lock.account(name)
    if not entry or entry.get("state") != "enabled":
        return False
    if entry.get("applied") != account_fingerprint(plan, name, srv.form.input_values()):
        return False
    if srv.form.account_problems(name):
        return False
    if srv.form.name == "docker" and srv.form.sdk_mount_problems(name):
        return False
    return not any(drifted(srv, lock, f) for f in entry.get("files", []))


def apply_account(srv: Server, lock: ServerLock, plan: ServerPlan, name: str,
                  stamp: str) -> None:
    entry = lock.account(name) or {}
    was_enabled = entry.get("state") == "enabled"
    for f in entry.get("files", []):
        if drifted(srv, lock, f):
            backup(srv, lock, f, stamp)
    form_values = srv.form.input_values()
    write_managed(srv, lock, ACCOUNT_INPUT, render_input(plan, form_values), stamp)
    files = [account_env(name)]
    dropin = srv.form.access_dropin(name, plan.access)
    if dropin:
        write_managed(srv, lock, dropin[0], dropin[1], stamp)
        files.append(dropin[0])
    for old in entry.get("files", []):
        if old not in files and old != account_env(name):
            srv.privilege.remove(old)
            lock.record_file(old, None)
    srv.form.reload()
    srv.form.apply_account(name, plan.accounts[name], ACCOUNT_INPUT)
    if not srv.privilege.exists(account_secret(name)):
        srv.form.disable_account(name)
        lock.data["accounts"][name] = {"state": "disabled", "files": files}
        save_lock(srv.privilege, lock)
        raise Refused(f"account {name} has no Redis user of its own "
                      f"({account_secret(name)} is missing), so it was not started. "
                      "The shared Redis password is never used",
                      fix="read the account content output above (is Redis up, is "
                          f"{ADMIN_SECRET} readable by root?), then hfim server install")
    if was_enabled:
        srv.form.restart_account(name)
    if srv.form.name == "docker":
        problems = srv.form.sdk_mount_problems(name)
        if problems:
            raise Refused(f"SDK mount verification failed for {name}", items=problems,
                          fix="check the server package Compose files and repeat the install")
    lock.record_file(account_env(name), srv.privilege.read(account_env(name)))
    lock.data["accounts"][name] = {"state": "enabled", "files": files,
                                   "applied": account_fingerprint(plan, name, form_values)}


# -- server Components beside the accounts (the Public Endpoint) ------------

ENDPOINT_COMPONENT = "public_endpoint"
ENDPOINT_ENV = "/etc/hfim/endpoint.env"


def endpoint_values(srv: Server, plan: ServerPlan, lock: ServerLock) -> Dict[str, str]:
    """The Public Endpoint's settings: the Access Policy of the plan, where
    its tokens are, and the Active Release it runs."""
    default = next(iter(plan.accounts), "")
    values = {"FIM_ACCESS_PORT": plan.access.port or "",
              "FIM_ACCESS_ACCOUNTS": "1" if plan.access.accounts else "0",
              "FIM_ACCESS_IDENTITY": "1" if plan.access.identity else "0",
              "FIM_DEFAULT_ACCOUNT": "" if plan.access.accounts else default,
              "FIM_ENDPOINT_TOKENS": "/etc/hfim/endpoint/tokens.json",
              # A new Server Release changes the values, so the running
              # endpoint is restarted onto its code (native: same unit file).
              "FIM_ENDPOINT_RELEASE": lock.active or ""}
    values.update(srv.form.input_values())
    return values


def apply_endpoint(srv: Server, lock: ServerLock, plan: ServerPlan) -> None:
    """Start the Public Endpoint when the plan sets access.port, stop it
    when the port goes. Its name and service come from the Server Package
    Manifest (the `public_endpoint` Component)."""
    if plan.access.port is None:
        if lock.data.get("public_endpoint"):
            srv.form.stop_component(ENDPOINT_COMPONENT)
            lock.data.pop("public_endpoint", None)
            srv.out("stopped the Public Endpoint (the plan has no access.port)")
        return
    values = endpoint_values(srv, plan, lock)
    text = ("# Written by hfim server install from /etc/hfim/server.yaml. Do not edit.\n"
            + "".join(f"{k}={v}\n" for k, v in sorted(values.items()))).encode()
    srv.privilege.write(ENDPOINT_ENV, text, mode=0o600)
    lock.record_file(ENDPOINT_ENV, text)
    srv.form.start_component(ENDPOINT_COMPONENT, ENDPOINT_ENV)
    lock.data["public_endpoint"] = values
    srv.out(f"the Public Endpoint listens on {plan.access.port} "
            f"({plan.access.combination}); `hfim-server token issue NAME` makes an "
            "Access Token")


def endpoint_ok(srv: Server, lock: ServerLock, plan: ServerPlan) -> bool:
    if plan.access.port is None:
        return not lock.data.get("public_endpoint")
    return (lock.data.get("public_endpoint") == endpoint_values(srv, plan, lock)
            and srv.form.component_running(ENDPOINT_COMPONENT))


def sdk_mount_repairs(srv: Server, plan: ServerPlan, lock: ServerLock) -> List[str]:
    if srv.form.name != "docker":
        return []
    return [name for name in lock.enabled_accounts()
            if name in plan.accounts and srv.form.sdk_mount_problems(name)]


def repair_runtime_before_drain(srv: Server, accounts: List[str]) -> None:
    """Recover a gateway that cannot bind its socket before asking whether it is idle."""
    if srv.form.name != "docker" or srv.dry_run:
        return
    for name in sorted(set(accounts)):
        step = srv.form.installed_runtime_directory_step(name)
        if step is None or step.check():
            continue
        srv.out(step.describe)
        step.change()
        if srv.force and srv.form.worker_stopped(name):
            continue
        # A crash-looping gateway can be between Docker's restart attempts
        # for a full minute. Never restart the worker or assume it is idle.
        deadline = srv.clock.now() + 75
        while True:
            try:
                srv.probe.health(name)
                break
            except ProbeError as exc:
                if srv.clock.now() >= deadline:
                    raise Refused(f"the socket directory is repaired but {name} still "
                                  f"does not answer: {exc}", fix=srv.form.log_command(
                                      name, "gateway")) from exc
                srv.clock.sleep(1)


def affected_accounts(lock: ServerLock, plan: ServerPlan) -> List[str]:
    """Enabled accounts that a plan change stops or re-routes."""
    out = []
    for name in lock.enabled_accounts():
        entry = lock.account(name)
        if name not in plan.accounts:
            out.append(name)
            continue
        applied = (entry.get("applied") or {}).get("access")
        if applied is not None and applied[:2] != [plan.access.accounts, plan.access.identity]:
            out.append(name)
    return out


# -- install ---------------------------------------------------------------

def prepare_server_layout(srv: Server, form: str) -> List[str]:
    units = [unit.name for unit in srv.package.units("native")] if form == "native" else []
    if units:
        sync_unit_aliases(srv.privilege, unit_names=units, dry_run=True,
                          out=srv.out if srv.dry_run else lambda line: None)
    prepare_layout(srv.privilege, dry_run=srv.dry_run, out=srv.out)
    return units


def run_install(srv: Server, flag_form: Optional[str], command: str = "install") -> int:
    p = srv.privilege
    check_layout(p, installed=p.exists(LOCK_PATH))
    switch_recovery.recover(srv)
    plan_path = server_plan_path()
    lock = load_lock(p)
    stamp = srv.clock.utc_stamp()
    if p.exists(plan_path):
        plan = load_plan(p.path(plan_path))
        if flag_form and flag_form != plan.form:
            raise Refused(f"this Server is installed in the {plan.form} form, and "
                          f"--{flag_form} asks for {flag_form}. A Server keeps its form",
                          fix=f"run hfim server install without --{flag_form}; a move to "
                              f"{flag_form} is a new install on a clean Server")
    else:
        name = default_account_name(srv.environ, srv.euid)
        check_account_name(name)
        form = flag_form or ("docker" if srv.catalog or not srv.facts.systemd else "native")
        plan = default_plan(form, name, srv.facts.cpu_count, srv.facts.linux)
    plan = parse_plan(plan.to_dict())
    srv.form.use_plan(plan)
    for line in check_against_host(plan, srv.package, p.root):
        srv.out(line)
    releases = simulator_releases(srv, plan)
    check_prerequisites(srv.facts, plan, p.check(), missing_compilers(srv, plan, releases))

    lock = lock or ServerLock({"form": plan.form})
    lock.data["package"] = {"path": str(srv.package.checkout),
                            "version": srv.package.version}
    selection = None
    if lock.active is None:
        selection = select_release(srv.core_version, srv.package, plan.form,
                                   srv.facts.python, srv.facts.python_version,
                                   srv.core_identity, srv.core_source, srv.catalog)

    unit_names = prepare_server_layout(srv, plan.form)

    drain = DrainCoordinator(p, srv.probe, srv.clock, plan.drain_minutes, srv.force, srv.out)
    if not srv.dry_run:
        drain.lift_leftover()
    affected = affected_accounts(lock, plan)
    repairs = sdk_mount_repairs(srv, plan, lock)
    draining = affected + repairs
    if lock.enabled_accounts() and replacing_sdk(srv, plan):
        draining = lock.enabled_accounts()
    repair_runtime_before_drain(srv, draining)
    try:
        if draining and not srv.dry_run:
            drain.start(draining)
            drain.wait_idle(worker_stopped=getattr(srv.form, "worker_stopped", None))
            drain.check_unfetched(affected, "the plan stops or re-routes " + ", ".join(affected))
        steps = install_steps(srv, lock, plan, selection, stamp, releases, plan_path)
        changed = Provisioner(p, lock, srv.out, srv.dry_run).run(command, steps)
    finally:
        drain.lift()
    if not srv.dry_run and (lock.data.get("applied_sdk") != plan.sdk or "applied_plan" in lock.data):
        lock.data["applied_sdk"] = plan.sdk
        lock.data.pop("applied_plan", None)
        save_lock(p, lock)
    if unit_names and not srv.dry_run:
        sync_unit_aliases(p, unit_names=unit_names, out=srv.out)
    if changed and not srv.dry_run and plan.access.port is None:
        srv.out("done. `hfim doctor` reports the installation.")
        if srv.catalog and plan.ssh_tunnel and len(plan.accounts) == 1:
            import socket
            from fim.provision.plan import account_socket
            account = next(iter(plan.accounts))
            login = account_login(account) if plan.access.accounts else "<login>"
            srv.out(f"Member connection: hfim remote add myserver --transport ssh-tunnel "
                    f"--set ssh={login}@{socket.gethostname()} "
                    f"--set socket={account_socket(account)} --credential peer")
    return EXIT_OK


def disable(srv: Server, lock: ServerLock, name: str) -> None:
    srv.form.disable_account(name)
    lock.data["accounts"][name]["state"] = "disabled"
    srv.out(f"disabled {name}: its units stopped and its Redis user is gone; "
            "its User Base, Ledger, results, ssh key and Feeder Venv stay")


def install_steps(srv: Server, lock: ServerLock, plan: ServerPlan, selection,
                  stamp: str, releases: Optional[Dict[str, Optional[Dict]]] = None,
                  plan_path: Optional[str] = None) -> List[Step]:
    p = srv.privilege
    plan_path = plan_path or server_plan_path()
    stager = ReleaseStager(p, srv.form)
    steps: List[Step] = []
    plan_text = plan.dump().encode()

    def write_plan():
        p.write(plan_path, plan_text, mode=0o644)
        for line in plan_lines(plan, plan_path):
            srv.out(line)

    steps.append(Step("plan", f"write the default Server Plan {plan_path}",
                      check=lambda: p.exists(plan_path), change=write_plan,
                      files=[plan_path]))

    if selection is not None:
        def stage():
            entry = stager.stage(selection, srv.package, lock)
            from fim.core.artifacts import MEASUREMENT_VERSION
            entry.setdefault("measurement", MEASUREMENT_VERSION)
            srv.out(("reused" if entry.get("reused") else "staged")
                    + f" Server Release {selection.release_id}")

        def activate():
            srv.form.switch(selection)
            lock.data["active"] = selection.release_id
            lock.release(selection.release_id)["state"] = "active"

        steps.append(Step(f"release:{selection.release_id}",
                          f"stage Server Release {selection.release_id}",
                          check=lambda: (lock.release(selection.release_id) or {}).get("state")
                          in ("staged", "active"),
                          change=stage, files=[selection.venv]))
        where = f" ({ACTIVE_LINK})" if plan.form == "native" else ""
        steps.append(Step("activate", f"make {selection.release_id} the Active Release"
                          + where,
                          check=lambda: lock.active == selection.release_id,
                          change=activate, files=[ACTIVE_LINK]))

    steps += simulator_steps(srv, plan, lock, releases or {},
                             f"in native form into the Machine Registry {MACHINE_HOME}")
    steps += sdk_steps(srv, plan, lock)

    def redis():
        if not p.exists(ADMIN_SECRET):
            p.write(ADMIN_SECRET, _secret(), mode=0o600)
            srv.out(f"created the Admin Secret {ADMIN_SECRET} (0600 root)")
        for line in srv.form.ensure_redis(plan, f"{ACTIVE_LINK}/bin/python3"):
            srv.out(line)
        lock.data["redis"].update({"managed": True, "url": plan.redis_url})

    steps.append(Step("redis", "start the managed Redis" if not plan.redis_url
                      else f"use the external Redis {plan.redis_url}",
                      check=lambda: bool(lock.data["redis"].get("managed")),
                      change=redis, files=[ADMIN_SECRET]))

    if plan.ssh_tunnel:
        steps.append(Step("sshd", f"write the sshd rule {SSHD_DROPIN}",
                          check=lambda: managed_ok(srv, lock, SSHD_DROPIN, SSHD_RULE.encode()),
                          change=lambda: (write_managed(srv, lock, SSHD_DROPIN,
                                                        SSHD_RULE.encode(), stamp),
                                          p.run(["systemctl", "reload", "ssh"])),
                          files=[SSHD_DROPIN]))

    touched = {"accounts": False}

    def change_account(name):
        touched["accounts"] = True
        lock.data.pop("healthy", None)      # until the Health Check of this change
        apply_account(srv, lock, plan, name, stamp)

    for name in plan.accounts:
        steps.append(Step(f"account:{name}",
                          f"apply the account {name} ({account_login(name)}, "
                          f"workers {plan.accounts[name].workers})",
                          check=lambda name=name: account_ok(srv, lock, plan, name),
                          change=lambda name=name: change_account(name),
                          files=[account_env(name), ACCOUNT_INPUT]))

    if plan.form == "docker":
        steps += srv.form.runtime_directory_steps(plan)

    login = admin_login(srv)
    if login and not plan.access.accounts and plan.access.identity:
        def add_member():
            srv.form.add_member(login)
            lock.data.setdefault("members", []).append(login)
        steps.append(Step(f"member:{login}", f"add {login} to {MEMBER_GROUP}, so it can "
                          "submit through the Default Account socket",
                          check=lambda: login in lock.data.get("members", []),
                          change=add_member))

    for name in lock.enabled_accounts():
        if name in plan.accounts:
            continue
        steps.append(Step(f"disable:{name}", f"disable the account {name}",
                          check=lambda name=name: (lock.account(name) or {}).get("state")
                          != "enabled", change=lambda name=name: disable(srv, lock, name)))

    if plan.access.port is not None or lock.data.get("public_endpoint"):
        steps.append(Step(ENDPOINT_COMPONENT,
                          f"the Public Endpoint on {plan.access.port}" if plan.access.port
                          else "stop the Public Endpoint",
                          check=lambda: endpoint_ok(srv, lock, plan),
                          change=lambda: apply_endpoint(srv, lock, plan),
                          files=[ENDPOINT_ENV]))

    def health():
        failed = Switcher(srv.form, srv.probe, srv.clock, lock, srv.out).health(
            lock.enabled_accounts(), lock.active)
        if failed:
            raise Refused(f"the Health Check failed for account {failed}",
                          fix=srv.form.log_command(failed, "gateway"))
        lock.data["healthy"] = lock.active

    steps.append(Step("health", "check the health of every Gateway",
                      check=lambda: lock.data.get("healthy") == lock.active
                      and not touched["accounts"], change=health))
    return steps


def _secret() -> bytes:
    import base64
    return base64.urlsafe_b64encode(os.urandom(30)).rstrip(b"=")


# -- update ----------------------------------------------------------------

def run_update(srv: Server) -> int:
    p = srv.privilege
    check_layout(p, installed=True)
    switch_recovery.recover(srv)
    plan_path = server_plan_path()
    if not p.exists(plan_path):
        raise Refused("this Server has no Server Plan", fix="hfim server install")
    lock = load_lock(p)
    if lock is None or lock.active is None:
        raise Refused("this Server has no Server Lock", fix="hfim server install")
    plan = load_plan(p.path(plan_path))
    srv.form.use_plan(plan)
    check_against_host(plan, srv.package, p.root)
    selection = select_release(srv.core_version, srv.package, plan.form,
                               srv.facts.python, srv.facts.python_version,
                               srv.core_identity, srv.core_source, srv.catalog)
    if lock.active == selection.release_id:
        srv.out(f"{selection.release_id} is the Active Release; applying the plan only")
        return run_install(srv, None, command="update")
    releases = simulator_releases(srv, plan)
    check_prerequisites(srv.facts, plan, p.check(), missing_compilers(srv, plan, releases))

    unit_names = prepare_server_layout(srv, plan.form)

    from fim.core.artifacts import MEASUREMENT_VERSION
    active = lock.release(lock.active) or {}
    stamp = srv.clock.utc_stamp()
    stager = ReleaseStager(p, srv.form)
    accounts = lock.enabled_accounts()
    sdk_replacement = replacing_sdk(srv, plan)
    drain = DrainCoordinator(p, srv.probe, srv.clock, plan.drain_minutes, srv.force, srv.out)
    switcher = Switcher(srv.form, srv.probe, srv.clock, lock, srv.out)

    def stage():
        entry = stager.stage(selection, srv.package, lock)
        measurement = entry.setdefault("measurement", MEASUREMENT_VERSION)
        if active.get("measurement") not in (None, measurement):
            srv.out(f"hfim {selection.core} measures Goldens differently "
                    f"(Measurement Version {active['measurement']} -> "
                    f"{measurement}): the next Submissions measure new Goldens")
        srv.out(("reused" if entry.get("reused") else "staged")
                + f" Server Release {selection.release_id}")

    def apply_plan():
        for name in plan.accounts:
            if not account_ok(srv, lock, plan, name):
                apply_account(srv, lock, plan, name, stamp)
        if not endpoint_ok(srv, lock, plan):
            apply_endpoint(srv, lock, plan)

    def switch():
        repair_runtime_before_drain(srv, lock.enabled_accounts())
        affected = affected_accounts(lock, plan)
        try:
            drain.start(lock.enabled_accounts())
            drain.wait_idle(worker_stopped=getattr(srv.form, "worker_stopped", None))
            drain.check_unfetched(affected, "the plan stops or re-routes " + ", ".join(affected))
            backup = switch_recovery.checkpoint(srv, lock, plan, selection.release_id, sdk_replacement)
            if sdk_replacement:
                p.move(sdk_replacement, backup)
                step, = sdk_steps(srv, plan, lock)
                step.change()
                if not step.verify():
                    raise Refused("SDK replacement failed verification")
            switcher.switch(selection, accounts, apply_plan, sorted(set(accounts) | set(plan.accounts)))
            lock.data["healthy"] = selection.release_id
            lock.data["package"] = {"path": str(srv.package.checkout), "version": srv.package.version}
            lock.data["applied_sdk"] = plan.sdk
            lock.data.pop("applied_plan", None)
            save_lock(p, lock)
            p.remove(switch_recovery.JOURNAL)
            # An account the plan no longer has goes last: a rollback needs
            # its units and its Redis user.
            for name in lock.enabled_accounts():
                if name not in plan.accounts:
                    disable(srv, lock, name)
                    save_lock(p, lock)
            if backup:
                shutil.rmtree(p.path(backup))
        except (Refused, OSError) as exc:
            if p.exists(switch_recovery.JOURNAL):
                detail = "; ".join(exc.lines()) if isinstance(exc, Refused) else str(exc)
                switch_recovery.recover(srv, detail)
            raise
        finally:
            if not p.exists(switch_recovery.JOURNAL):
                drain.lift()
        for rid in prune_releases(lock):
            srv.out(f"pruned the old release {rid}")
        srv.out(f"Members: run `hfim update v{selection.core}` on each Local Machine, "
                "so their hfim equals this Server's")

    steps = [
        Step(f"release:{selection.release_id}", f"stage Server Release {selection.release_id}",
             check=lambda: (lock.release(selection.release_id) or {}).get("state")
             in ("staged", "active") and stager.verify(selection),
             change=stage, files=[selection.venv]),
    ]
    steps += simulator_steps(srv, plan, lock, releases, "into the Machine Registry")
    if not sdk_replacement:
        steps += sdk_steps(srv, plan, lock)
    steps.append(Step(f"switch:{selection.release_id}",
                      f"drain, switch to {selection.release_id}, restart and check health",
                      check=lambda: lock.active == selection.release_id,
                      change=switch, files=[ACTIVE_LINK]))
    if plan.form == "docker":
        steps += srv.form.runtime_directory_steps(plan)
    try:
        Provisioner(p, lock, srv.out, srv.dry_run).run("update", steps)
    except Refused as exc:
        if exc.code != EXIT_ROLLED_BACK and not p.exists(switch_recovery.JOURNAL):
            save_lock(p, lock)
        raise
    if unit_names and not srv.dry_run:
        sync_unit_aliases(p, unit_names=unit_names, out=srv.out)
    return EXIT_OK


# -- wiring ------------------------------------------------------------------

def find_checkout(path: Optional[str], environ: Dict[str, str], no_update: bool,
                  dry_run: bool, out=print) -> Path:
    """The hfim-server checkout, found or cloned the way `hfim sim install` does."""
    from fim.cli import _update_checkout
    if path:
        source = Path(path).expanduser().resolve()
    else:
        source = None
        for guess in (Path.cwd() / SERVER_PACKAGE, Path.cwd().parent / SERVER_PACKAGE,
                      Path.home() / SERVER_PACKAGE):
            if (guess / "manifest.yaml").is_file():
                source = guess.resolve()
                out(f"found an existing checkout at {source}")
                break
    if source is None:
        from fim.install.remote import package_url

        source = (Path.cwd() / SERVER_PACKAGE).resolve()
        out(f"cloning {SERVER_PACKAGE} into {source}")
        try:
            r = subprocess.run(["git", "clone", package_url(SERVER_PACKAGE), str(source)],
                               env={**environ, "GIT_TERMINAL_PROMPT": "0"})
        except FileNotFoundError:
            raise Refused("git is not on PATH", code=3) from None
        if r.returncode != 0:
            raise Refused("could not clone the hfim-server release source",
                          fix="check Git access to the package repository, or supply "
                              "the path of an existing hfim-server checkout")
        return source
    moved = _update_checkout(source, no_update, dry_run)
    if moved is None:
        raise Refused(f"{source} was not updated", fix="see the line above")
    return source


def build_server(args, out=print, catalog=None) -> Server:
    from fim.provision.forms.docker import DockerForm, DockerSimInstaller
    from fim.provision.forms.native import NativeForm
    from fim.provision.privilege import RootPrivilege, SudoPrivilege
    from fim.provision.probe import SocketProbe
    from fim.provision.release import image_tag, running_core
    from fim.provision.steps import SystemClock, gather_facts

    privilege = RootPrivilege() if os.geteuid() == 0 else SudoPrivilege()
    plan_path = server_plan_path()
    checkout = catalog.server if catalog else find_checkout(
        args.path, dict(os.environ), args.no_update, args.dry_run, out)
    package = load_package(checkout)
    plan_form = getattr(args, "form", None)
    if privilege.exists(plan_path):
        try:
            plan_form = load_plan(privilege.path(plan_path)).form
        except Refused:
            pass
    facts = gather_facts()
    if plan_form is None:
        plan_form = "docker" if catalog or not facts.systemd else "native"
    if plan_form == "docker":
        lock = load_lock(privilege)
        active = lock.active if lock else None
        active_entry = lock.release(active) if active else {}
        current = ((active_entry or {}).get("image") or image_tag(active)) if active else None
        form = DockerForm(privilege, package, current)
        sims = DockerSimInstaller(form)
    else:
        form = NativeForm(privilege, package)
        sims = HfimSimInstaller(privilege, checkout.parent)
    sdk = SdkInstaller(privilege, checkout.parent)
    if catalog:
        version, identity, source = catalog.version, catalog.version, str(catalog.wheel)
    else:
        version, identity, source = running_core()
    return Server(privilege=privilege, form=form, package=package,
                  probe=SocketProbe(), clock=SystemClock(), facts=facts,
                  sims=sims, core_version=version, environ=dict(os.environ),
                  euid=os.geteuid(), out=out, force=args.force, dry_run=args.dry_run,
                  core_identity=identity, core_source=source, sdk=sdk, catalog=catalog)


def run(srv: Server, verb: str, flag_form: Optional[str] = None) -> int:
    try:
        with nullcontext() if srv.dry_run else MachineLock(srv):
            if verb == "install":
                return run_install(srv, flag_form)
            return run_update(srv)
    except Refused as exc:
        for line in exc.lines():
            srv.out(line)
        return exc.code


def server_command(args: argparse.Namespace) -> int:
    """The handler of `hfim server install` and `update` (fim/cli.py registers them)."""
    from fim.provision.privilege import RootPrivilege
    from fim.provision.steps import SystemClock
    from types import SimpleNamespace

    try:
        if os.geteuid() != 0:
            return _sudo_server_command(args)
        privilege = RootPrivilege()
        machine = SimpleNamespace(privilege=privilege, clock=SystemClock())
        with nullcontext() if args.dry_run else MachineLock(machine):
            with _command_release(args, privilege) as catalog:
                srv = build_server(args, catalog=catalog)
                if args.server_command == "install":
                    return run_install(srv, getattr(args, "form", None))
                return run_update(srv)
    except Refused as exc:
        for line in exc.lines():
            print(line)
        return exc.code


def _sudo_server_command(args) -> int:
    """Ask the OS to authorize the entire operation before opening host state."""
    sudo = "/usr/bin/sudo"
    if not os.path.isfile(sudo):
        raise Refused("server administration requires root or sudo on this host")
    argv = [sudo]
    if not sys.stdin.isatty():
        argv.append("-n")
    argv += ["--", sys.executable, "-I", "-m", "fim.cli", "server", args.server_command]
    if getattr(args, "form", None):
        argv.append("--" + args.form)
    for flag in ("no_update", "force", "dry_run"):
        if getattr(args, flag, False):
            argv.append("--" + flag.replace("_", "-"))
    if args.path:
        argv.extend(["--", str(Path(args.path).expanduser().absolute())])
    return subprocess.run(argv).returncode


RELEASE_URL = "https://github.com/HI-REST/hfim/releases/latest/download/stable.json"
RELEASE_URL_FILE = "/etc/hfim-release-url"
RELEASE_CACHE = "/var/cache/hfim/releases"


def _command_release(args, privilege):
    from fim.provision.catalog import cached_release, resolve_release

    if args.path:
        return nullcontext(None)
    if args.no_update:
        raise Refused("--no-update requires an explicit server checkout")
    lock = load_lock(privilege)
    if args.server_command == "update" and not (lock and lock.active):
        raise Refused("this server has no active installation", fix="hfim server install")
    cache = privilege.path(RELEASE_CACHE)
    for directory in (cache.parent, cache):
        try:
            info = directory.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise Refused(f"{directory} must be a root-owned directory writable only by root")
    reapply = args.server_command == "install" or privilege.exists(switch_recovery.JOURNAL)
    if reapply and lock and lock.active:
        entry = lock.release(lock.active) or {}
        if entry.get("manifest_sha256"):
            return nullcontext(cached_release(cache, entry["manifest_sha256"]))
        path = (lock.data.get("package") or {}).get("path")
        if path and Path(path, "manifest.yaml").is_file():
            args.path, args.no_update = path, True
            return nullcontext(None)
        raise Refused("this source installation needs its original server checkout",
                      fix="supply its path or run hfim server update to install a managed release")
    config = privilege.path(RELEASE_URL_FILE)
    url = RELEASE_URL
    try:
        info = config.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise Refused(f"{config} must be a root-owned file writable only by root")
        url = config.read_text().strip()
    return resolve_release(url, cache, dry_run=args.dry_run)
