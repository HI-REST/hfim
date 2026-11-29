# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The native Server Form: systemd units, run through the hfim-server scripts.

Every script and unit name comes from the Server Package Manifest
(`forms.native`), so this adapter knows the roles (account, account
disable, Redis user, the unit of each Component) and not the files.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fim.provision import Refused
from fim.provision.plan import (
    ACTIVE_LINK, ADMIN_SECRET, LOCK_PATH, MEMBER_GROUP, REDIS_DATA, RELEASES_DIR,
    AccessPolicy, account_env, account_log, account_login, account_secret,
)

SYSTEMD_DIR = "/etc/systemd/system"
REDIS_CONTAINER = "fim-redis"
REDIS_IMAGE = "redis:7"
REDIS_CONF_DIR = "/etc/hfim/redis"
USER_BASE = "/srv/hfim/users"
JOURNAL_LINES = 20

# The causes `hfim doctor` names for a unit that does not run: a pattern of
# its journal, the cause, the fix.
CAUSES: List[Tuple[str, str, str]] = [
    (r"status=203/EXEC|python3?[0-9.]*: No such file or directory|"
     r"Failed to (locate|execute) executable",
     "the interpreter of the release is missing", "hfim server update"),
    (r"ModuleNotFoundError|ImportError",
     "an import from outside the release failed", "hfim server update"),
    (r"WRONGPASS|NOPERM|NOAUTH|invalid username-password",
     "Redis refuses the account's Redis user (NOPERM or WRONGPASS)", "hfim server install"),
    (r"Address already in use",
     "the socket path is in use", "hfim server install"),
]


def release_hash(lib: Path) -> str:
    """The content hash of a staged release venv: every file under lib/,
    except the bytecode Python writes when it imports."""
    from fim.core.artifacts.hashing import ContentHasher, hex_bytes
    parts = []
    for rel, (_path, digest) in sorted(ContentHasher().hash_tree(lib, lib).items()):
        if "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        parts.append(f"{rel}\0{digest}\0")
    return hex_bytes("".join(parts).encode("utf-8"))


def feeder_venv(name: str) -> str:
    """The Feeder Venv of an account: `.venv` in its User Base."""
    return f"{USER_BASE}/{name}/.venv"


class NativeForm:
    name = "native"

    def __init__(self, privilege, package):
        self.privilege = privilege
        self.package = package
        self.plan = None

    # -- what the commands tell the form ------------------------------------
    def use_plan(self, plan) -> None:
        self.plan = plan

    def input_values(self) -> Dict[str, str]:
        return {}

    def account_problems(self, name: str) -> List[str]:
        """What keeps an applied account from working; an install applies
        an account with a problem again (the doctor prints each one)."""
        out = []
        if self.redis_managed():
            state = self.redis_state()
            if state != "running":
                out.append(f"the managed Redis container {REDIS_CONTAINER} is {state}")
        for component, state in self.unit_state(name).items():
            if state != "active":
                out.append(f"account {name}: the {component} unit is {state}")
        broken = self.feeder_problem(name)
        if broken:
            out.append(broken)
        if self.redis_user_refused(name):
            out.append(f"account {name}: Redis refuses its user {account_login(name)} "
                       f"(the Redis user is missing or its password differs from "
                       f"{account_secret(name)})")
        return out

    def redis_managed(self) -> bool:
        """hfim started the Redis of this Server (not an external one)."""
        if self.plan is not None and self.plan.redis_url:
            return False
        raw = self.privilege.read(LOCK_PATH)
        try:
            redis = (json.loads(raw.decode()).get("redis") or {}) if raw else {}
        except ValueError:
            return False
        return bool(redis.get("managed")) and not redis.get("url")

    def feeder_problem(self, name: str) -> Optional[str]:
        """A Feeder Venv whose interpreter does not run, or runs another
        Python than the one the venv was made for."""
        # The check runs as the account, not as root: hfim reads nothing in
        # a Member's User Base itself. The account's own process
        # says whether the venv exists, which Python it was made for (its
        # pyvenv.cfg) and which one its interpreter runs.
        venv = feeder_venv(name)
        probe = ("[ -e {v} ] || exit 9; sed -n 's/^version[_a-z]* *= *\\([0-9]*\\.[0-9]*\\).*/"
                 "want=\\1/p' {v}/pyvenv.cfg 2>/dev/null | head -n1; "
                 "{v}/bin/python3 -c \"import sys; print('have=%d.%d' % sys.version_info[:2])\""
                 ).format(v=venv)
        try:
            r = self.privilege.run(["runuser", "-u", account_login(name), "--",
                                    "sh", "-c", probe])
        except OSError:
            return None
        if r.returncode == 9:
            return None
        found = dict(l.split("=", 1) for l in r.stdout.split() if "=" in l)
        want, have = found.get("want"), found.get("have")
        if r.returncode != 0 or (r.stdout.strip() and not have):
            return (f"account {name}: the Feeder Venv interpreter {venv}/bin/"
                    "python3 does not run")
        if want and have and have != want:
            return (f"account {name}: the Feeder Venv was made for Python {want}, and its "
                    f"interpreter now runs {have}")
        return None

    def redis_user_refused(self, name: str) -> bool:
        """True when the managed Redis refuses the account's own user."""
        if self.plan is not None and self.plan.redis_url:
            return False
        secret = self.privilege.read(account_secret(name))
        if not secret:
            return False
        r = self.privilege.run(
            ["docker", "exec", "-i", "-e", "REDISCLI_AUTH", REDIS_CONTAINER, "redis-cli",
             "--no-auth-warning", "--user", account_login(name)],
            env={"REDISCLI_AUTH": secret.decode().strip()}, input=b"PING\n")
        text = (r.stdout + r.stderr).upper()
        return any(w in text for w in ("WRONGPASS", "NOAUTH", "NOPERM", "INVALID USERNAME"))

    # -- releases ---------------------------------------------------------
    def stage_release(self, selection, package, core_spec: str) -> Dict:
        venv = selection.venv
        python = selection.python or "python3"
        steps = [
            [python, "-m", "venv", self.privilege.path(venv).as_posix()],
            [f"{self.privilege.path(venv)}/bin/pip", "install", "--quiet",
             core_spec, str(package.checkout)],
        ]
        for argv in steps:
            r = self.privilege.run(argv, env={"PYTHONDONTWRITEBYTECODE": "1"})
            if r.returncode != 0:
                raise Refused(f"staging {selection.release_id} failed at "
                              f"`{' '.join(argv[:3])}`: {(r.stderr or r.stdout).strip()[:300]}",
                              fix="the Active Release is unchanged; fix the cause and run again")
        lib = self.privilege.path(venv) / "lib"
        content = release_hash(lib) if lib.is_dir() else None
        return {"content_hash": content}

    def verify_release(self, selection) -> bool:
        from fim.provision.release import VERIFY_IMPORTS
        py = self.privilege.path(selection.venv) / "bin" / "python3"
        if not py.exists() and not py.is_symlink():
            return False
        r = self.privilege.run([str(py), "-P", "-c", VERIFY_IMPORTS],
                               env={"PYTHONDONTWRITEBYTECODE": "1"},
                               cwd=str(self.privilege.root))
        return r.returncode == 0 and r.stdout.strip().startswith(selection.core)

    def switch(self, selection) -> None:
        """One rename of the /opt/hfim/.venv link. Then the
        release directories the Server Lock marks pruned are removed."""
        self.privilege.link(ACTIVE_LINK, selection.venv)
        self.remove_pruned(keep=selection.release_id)

    def remove_pruned(self, keep: str) -> List[str]:
        """Remove the directory of each release the Server Lock marks
        `pruned` (never the target of the link, never the one being
        switched to). Releases are hfim's own files, not Member data."""
        raw = self.privilege.read(LOCK_PATH)
        if not raw:
            return []
        try:
            releases = json.loads(raw.decode()).get("releases") or []
        except ValueError:
            return []
        target = self.active_target() or ""
        removed = []
        for r in releases:
            rid = str(r.get("id") or "")
            if r.get("state") != "pruned" or not rid or rid == keep or "/" in rid \
                    or rid in target:
                continue
            path = f"{RELEASES_DIR}/{rid}"
            if self.privilege.exists(path):
                self.privilege.run(["rm", "-rf", "--one-file-system",
                                    str(self.privilege.path(path))])
                removed.append(rid)
        return removed

    def active_target(self) -> Optional[str]:
        p = self.privilege.path(ACTIVE_LINK)
        return os.readlink(p) if p.is_symlink() else None

    # -- machine parts ----------------------------------------------------
    def redis_state(self) -> str:
        """`running`, `stopped` or `absent`: the managed Redis container."""
        state = self.privilege.run(["docker", "inspect", "-f", "{{.State.Running}}",
                                    REDIS_CONTAINER])
        if state.returncode != 0:
            return "absent"
        return "running" if state.stdout.strip() == "true" else "stopped"

    def ensure_redis(self, plan, release_python: str, data: Optional[str] = None,
                     user: Optional[str] = None, image: Optional[str] = None) -> List[str]:
        """The managed `fim-redis` container, unless the plan names a Redis.

        It runs with the host network, so the redis.conf of the release
        (`bind 127.0.0.1`) is the host's loopback, as in the docker form.
        """
        if plan is not None and plan.redis_url:
            return []
        state = self.redis_state()
        if state == "running":
            return []
        if state == "stopped":
            r = self.privilege.run(["docker", "start", REDIS_CONTAINER])
            if r.returncode == 0:
                return [f"started the stopped {REDIS_CONTAINER} container"]
        data = data or REDIS_DATA
        conf = self.privilege.run([release_python, "-P", "-m", "hfim_server.redis_acl",
                                   "conf"])
        if conf.returncode != 0:
            raise Refused("the Server Release could not render the Redis configuration",
                          fix="hfim server update (the release may be broken)")
        self.privilege.write(f"{REDIS_CONF_DIR}/redis.conf", conf.stdout.encode(), mode=0o644)
        acl = f"{data}/users.acl"
        if not self.privilege.exists(acl):
            seed = self.privilege.run([release_python, "-P", "-m", "hfim_server.redis_acl",
                                       "seed", ADMIN_SECRET])
            if seed.returncode != 0:
                raise Refused("the Server Release could not render the Redis admin user",
                              fix="hfim server update (the release may be broken)")
            self.privilege.write(acl, seed.stdout.encode(), mode=0o600)
            if user:     # "uid:gid" of a data directory Redis already used
                self.privilege.run(["chown", user, str(self.privilege.path(acl))])
        if state == "stopped":
            self.privilege.run(["docker", "rm", "-f", REDIS_CONTAINER])
        argv = ["docker", "run", "-d", "--name", REDIS_CONTAINER, "--restart",
                "unless-stopped", "--network", "host"]
        if user:
            argv += ["--user", user]
        argv += ["-v", f"{data}:/data", "-v", f"{REDIS_CONF_DIR}:/etc/redis:ro",
                 image or REDIS_IMAGE, "redis-server", "/etc/redis/redis.conf"]
        r = self.privilege.run(argv)
        if r.returncode != 0:
            raise Refused(f"could not start {REDIS_CONTAINER}: {r.stderr.strip()[:200]}")
        return [f"started {REDIS_CONTAINER} (data {data})"]

    def add_member(self, login: str) -> None:
        self.privilege.run(["usermod", "-aG", MEMBER_GROUP, login])

    # -- accounts ---------------------------------------------------------
    def apply_account(self, name: str, settings, input_file: str) -> None:
        # The account content makes the account's Redis user, so the managed
        # Redis must answer first (a Redis that went away is started again).
        if self.plan is not None and self.privilege.exists(ADMIN_SECRET):
            self.ensure_redis(self.plan, f"{ACTIVE_LINK}/bin/python3")
        script = self.package.file("native", "account")
        argv = [str(script), name, "--workers", str(settings.workers)]
        if settings.ssh_key:
            argv += ["--ssh-key", settings.ssh_key]
        argv += ["--machine-env", input_file]
        r = self.privilege.run(argv, cwd=str(self.package.checkout))
        if r.returncode != 0:
            raise self._account_failed(f"the account content for {name}", name, r)

    def _account_failed(self, what: str, name: str, r) -> Refused:
        """The refusal for an account script that failed. The account's
        services have not started yet, so its journal is empty: the script's
        own output is what names the cause, and a pip build's last lines
        rarely do, so all of it is kept."""
        log = account_log(name)
        self.privilege.write(log, f"{r.stdout}\n{r.stderr}".encode(), mode=0o600)
        return Refused(f"{what} failed ({r.returncode}): "
                       f"{(r.stderr or r.stdout).strip()[-300:]}",
                       fix=f"read {log}, correct the cause and run this command again: "
                           "it resumes at this account")

    def apply_redis_user(self, name: str) -> None:
        """The account's own Redis user and password file (`redis_user`)."""
        r = self.privilege.run([str(self.package.file("native", "redis_user")), name],
                               env={"FIM_PYTHON": f"{ACTIVE_LINK}/bin/python3"},
                               cwd=str(self.package.checkout))
        if r.returncode != 0:
            raise Refused(f"the Redis user of {name} could not be made ({r.returncode}): "
                          f"{(r.stderr or r.stdout).strip()[-300:]}",
                          fix="docker logs fim-redis")

    def disable_account(self, name: str) -> None:
        """Units stop, the Redis user goes, every file in the User Base stays."""
        self.privilege.run([str(self.package.file("native", "account_disable")),
                            name, "--purge"])
        self.privilege.run([str(self.package.file("native", "redis_user")),
                            name, "--delete"])

    def _instance(self, component: str, name: str) -> Optional[str]:
        unit = self.package.unit_for(component)
        return unit.replace("@.", f"@{name}.") if unit else None

    def restart_account(self, name: str) -> None:
        """Stop the Worker Fleet, restart the Gateway, start the Worker Fleet."""
        gateway = self._instance("gateway", name)
        worker = self._instance("worker", name)
        for action, unit in (("stop", worker), ("restart", gateway), ("start", worker)):
            if not unit:
                raise Refused(f"missing gateway or worker unit for account {name}")
            result = self.privilege.run(["systemctl", action, unit])
            if result.returncode:
                raise Refused(f"cannot {action} {unit}: {result.stderr.strip()}")

    def release_problems(self, name: str, release_id: str) -> List[str]:
        return [f"{component} unit is {state}" for component, state in self.unit_state(name).items()
                if state != "active"]

    # -- server Components (the Public Endpoint) ----------------------------
    def _component_unit(self, component: str):
        unit = self.package.unit_for(component)
        if unit is None:
            raise Refused(f"{self.package.name}@{self.package.version} declares no native "
                          f"unit for the {component} Component",
                          fix="remove access.port from /etc/hfim/server.yaml, or update "
                              "hfim-server to a release whose manifest lists the unit")
        return unit

    def start_component(self, component: str, env_file: str) -> None:
        """A per-server Component: its unit file from the manifest, started
        (and restarted, so a changed env file or release takes effect)."""
        unit = self._component_unit(component)
        src = next(u for u in self.package.units("native") if u.name == unit)
        self.privilege.write(f"{SYSTEMD_DIR}/{unit}", src.read_bytes(), mode=0o644)
        self.privilege.run(["systemctl", "daemon-reload"])
        self.privilege.run(["systemctl", "enable", unit])
        r = self.privilege.run(["systemctl", "restart", unit])
        if r.returncode != 0:
            raise Refused(f"{unit} did not start: {(r.stderr or r.stdout).strip()[-300:]}",
                          fix=f"journalctl -u {unit} -n 20")

    def stop_component(self, component: str) -> None:
        unit = self.package.unit_for(component)
        if unit:
            self.privilege.run(["systemctl", "disable", "--now", unit])

    def component_running(self, component: str) -> bool:
        unit = self.package.unit_for(component)
        if not unit:
            return False
        r = self.privilege.run(["systemctl", "is-active", unit])
        return r.returncode == 0 and r.stdout.strip() in ("", "active")

    def access_dropin(self, name: str, access: AccessPolicy) -> Optional[tuple]:
        """The Gateway access drop-in, only without Account Isolation."""
        gateway = self._instance("gateway", name)
        if access.accounts or not gateway:
            return None
        values = access.socket_values()
        lines = ["# Written by hfim server install. Edit /etc/hfim/server.yaml instead.",
                 "[Service]"]
        if values["FIM_SOCKET_GROUP"]:
            lines.append(f"Group={values['FIM_SOCKET_GROUP']}")
        lines.append(f"RuntimeDirectoryMode={values['FIM_RUNDIR_MODE']}")
        path = f"{SYSTEMD_DIR}/{gateway}.d/50-access.conf"
        return path, ("\n".join(lines) + "\n").encode()

    def reload(self) -> None:
        self.privilege.run(["systemctl", "daemon-reload"])

    def log_command(self, name: str, component: str) -> str:
        unit = self._instance(component, name)
        return f"journalctl -u {unit} -n 20" if unit else "journalctl -n 20"

    def unit_state(self, name: str) -> Dict[str, str]:
        out = {}
        for component in ("gateway", "worker"):
            unit = self._instance(component, name)
            if unit:
                r = self.privilege.run(["systemctl", "is-active", unit])
                out[component] = r.stdout.strip() or ("active" if r.returncode == 0 else "inactive")
        return out

    # -- the doctor's view of a unit that does not run ----------------------
    def diagnose(self, name: str) -> List[Dict]:
        """For each unit of the account that is not active: its state, the
        last journal lines, one cause from a fixed list and one fix."""
        out = []
        for component, state in self.unit_state(name).items():
            if state == "active":
                continue
            unit = self._instance(component, name)
            r = self.privilege.run(["journalctl", "-u", unit, "-n", str(JOURNAL_LINES),
                                    "--no-pager", "-o", "cat"])
            journal = [l for l in r.stdout.splitlines() if l.strip()][-JOURNAL_LINES:]
            cause, fix = self._cause(name, "\n".join(journal))
            out.append({"component": component, "unit": unit, "state": state,
                        "journal": journal, "cause": cause, "fix": fix})
        return out

    def _cause(self, name: str, journal: str) -> Tuple[str, str]:
        from fim.provision.drain import marker
        if self.privilege.exists(marker(name)):
            return f"the drain marker {marker(name)} is present", \
                "hfim server update   # an update that stopped left it"
        lock = self.privilege.read(LOCK_PATH)
        if lock:
            from fim.core.artifacts.hashing import hash_bytes
            try:
                recorded = json.loads(lock.decode()).get("files", {}).get(account_env(name))
            except ValueError:
                recorded = None
            current = self.privilege.read(account_env(name))
            if recorded and (current is None or hash_bytes(current) != recorded):
                return f"Drift in the env file {account_env(name)}", "hfim server install"
        for pattern, cause, fix in CAUSES:
            if re.search(pattern, journal):
                return cause, fix
        return "no known cause in the last journal lines", "hfim server install"
