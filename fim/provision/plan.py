# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Server Plan (`/etc/hfim/server.yaml`, version 1) and the Access Policy.

The Server Plan is the wanted state of one Server Installation. The first
`hfim server install` writes it with defaults that need no other command
(single user, the Admin Account's own Default Account). The Admin Account
changes the installation by editing it and running `hfim server install`
again.
"""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from fim.provision import Refused

# Paths of a Server Installation.
PLAN_PATH = "/etc/hfim/server.yaml"
# Moves the Server Plan elsewhere. Unset on a Server; the tests point it into
# a temporary directory so that a host's own plan never reaches them.
PLAN_PATH_ENV = "HFIM_SERVER_PLAN"
LOCK_PATH = "/etc/hfim/server.lock"
DRAIN_DIR = "/etc/hfim/drain"
BACKUP_DIR = "/etc/hfim/backup"
ADMIN_SECRET = "/etc/hfim/redis.pass"
RELEASES_DIR = "/opt/hfim/releases"
ACTIVE_LINK = "/opt/hfim/.venv"
MACHINE_HOME = "/opt/hfim/home"
# Native simulator builds, beside the Machine Registry. A Local Machine keeps
# them in $HFIM_HOME/sim; a Server states this place.
NATIVE_ROOT = "/opt/hfim/sim"
MACHINE_LOCK = "/run/fim-provision.lock"
SSHD_DROPIN = "/etc/ssh/sshd_config.d/50-hfim.conf"
REDIS_DATA = "/var/lib/hfim/redis"
MEMBER_GROUP = "fim-users"
DEFAULT_SIMULATOR = "hfim-sim-qemu"


def server_plan_path(default: Optional[str] = None) -> str:
    """Where this host's Server Plan is: $HFIM_SERVER_PLAN, else `default`
    (PLAN_PATH unless the caller names the layout's own).

    Every command that asks whether this host is a Server, or reads or
    writes its plan, asks here."""
    return os.environ.get(PLAN_PATH_ENV) or default or PLAN_PATH


def account_env(name: str) -> str:
    return f"/etc/hfim/{name}.env"


def account_secret(name: str) -> str:
    return f"/etc/hfim/{name}.redis"


def account_log(name: str) -> str:
    """The output of the account content's last failed run."""
    return f"/var/log/hfim/account-{name}.log"


# The file hfim hands to the account content (`--machine-env FILE`): the
# Machine Environment block and the socket access values of the Access
# Policy. Both are machine-wide, so it is one file, the same for every
# account. It is an input of the script, not an
# EnvironmentFile of the units: the account env file stays their one source.
ACCOUNT_INPUT = "/etc/hfim/provision/account.env"


def account_socket(name: str) -> str:
    return f"/run/fim-{name}/api.sock"


def account_login(name: str) -> str:
    return f"fim-{name}"


ACCOUNT_NAME = re.compile(r"^[a-z][a-z0-9]{1,30}$")
FORMS = ("native", "docker")

_TOP = {"version", "form", "access", "accounts", "simulators", "sdk", "machine_env",
        "ssh_tunnel", "redis", "drain_minutes"}
_ACCESS = {"accounts", "identity", "port"}
_ACCOUNT = {"workers", "ssh_key"}
_REDIS = {"url"}


@dataclass(frozen=True)
class AccessPolicy:
    accounts: bool = False        # Account Isolation
    identity: bool = True         # Identity Check
    port: Optional[str] = None    # adds the Public Endpoint

    @property
    def combination(self) -> str:
        """The name of this combination of access settings."""
        names = {
            (False, True, False): "single user",
            (False, False, False): "trusted lab",
            (True, True, False): "account isolation",
            (False, True, True): "token on a port, shared",
            (True, True, True): "token on a port, isolated",
            (False, False, True): "open port",
        }
        return names[(self.accounts, self.identity, self.port is not None)]

    def socket_values(self) -> Dict[str, str]:
        """Socket mode, socket group and runtime directory mode of a Gateway,
        and the peer check it makes at connect: the account uid
        with Account Isolation, the group through the socket mode with the
        Identity Check alone, none without it."""
        # The port reaches the Gateway too, so /v1/info reports the
        # whole Access Policy.
        port = {"FIM_ACCESS_PORT": self.port or ""}
        if self.accounts:
            return {"FIM_SOCKET_MODE": "660", "FIM_SOCKET_GROUP": "",
                    "FIM_RUNDIR_MODE": "0700", "FIM_PEER_CHECK": "uid", **port}
        if self.identity:
            return {"FIM_SOCKET_MODE": "660", "FIM_SOCKET_GROUP": MEMBER_GROUP,
                    "FIM_RUNDIR_MODE": "0750", "FIM_PEER_CHECK": "group", **port}
        return {"FIM_SOCKET_MODE": "666", "FIM_SOCKET_GROUP": "",
                "FIM_RUNDIR_MODE": "0755", "FIM_PEER_CHECK": "none", **port}


@dataclass(frozen=True)
class AccountSettings:
    workers: int
    ssh_key: Optional[str] = None


@dataclass
class ServerPlan:
    form: str
    access: AccessPolicy = field(default_factory=AccessPolicy)
    accounts: Dict[str, AccountSettings] = field(default_factory=dict)
    simulators: List[str] = field(default_factory=lambda: [DEFAULT_SIMULATOR])
    sdk: bool = True          # hfim-sdk in the Machine Registry
    machine_env: Dict[str, str] = field(default_factory=dict)
    ssh_tunnel: bool = True
    redis_url: Optional[str] = None
    drain_minutes: int = 30
    version: int = 1

    def to_dict(self) -> Dict:
        accounts = {}
        for name, s in self.accounts.items():
            entry = {"workers": s.workers}
            if s.ssh_key:
                entry["ssh_key"] = s.ssh_key
            accounts[name] = entry
        return {
            "version": self.version,
            "form": self.form,
            "access": {"accounts": self.access.accounts,
                       "identity": self.access.identity,
                       "port": self.access.port},
            "accounts": accounts,
            "simulators": list(self.simulators),
            "sdk": self.sdk,
            "machine_env": dict(sorted(self.machine_env.items())),
            "ssh_tunnel": self.ssh_tunnel,
            "redis": {"url": self.redis_url},
            "drain_minutes": self.drain_minutes,
        }

    def dump(self) -> str:
        head = ("# Server Plan of this Server. Edit it, then run "
                "`hfim server install`.\n")
        return head + yaml.safe_dump(self.to_dict(), sort_keys=False)

    def machine_environment(self) -> Dict[str, str]:
        """The Machine Environment: the same for every Server Account."""
        env = dict(self.machine_env)
        env["HFIM_HOME"] = MACHINE_HOME
        env["HFIM_NATIVE_ROOT"] = NATIVE_ROOT
        env["HFIM_RUNTIME"] = "native"
        return dict(sorted(env.items()))


def default_account_name(environ: Dict[str, str], euid: int) -> str:
    """The Default Account: the Admin Account login, `hfim` for a bare root."""
    login = environ.get("SUDO_USER")
    if not login or login == "root":
        login = environ.get("USER") if euid != 0 else None
    return login or "hfim"


def default_plan(form: str, admin: str, cpu_count: int, linux: bool = True) -> ServerPlan:
    """The plan of a first install, with the default settings."""
    return ServerPlan(
        form=form,
        access=AccessPolicy(accounts=False, identity=True, port=None),
        accounts={admin: AccountSettings(workers=max(1, cpu_count - 1))},
        simulators=[DEFAULT_SIMULATOR],
        ssh_tunnel=linux,
        drain_minutes=30,
    )


def _err(key: str, msg: str, fix: Optional[str] = None) -> Refused:
    return Refused(f"{server_plan_path()}: {key}: {msg}",
                   fix=fix or f"edit {key} in {server_plan_path()}, then run hfim server install")


def _unknown(data: Dict, allowed, prefix: str) -> None:
    for key in data:
        if key not in allowed:
            raise _err(prefix + str(key), "unknown key")


def check_account_name(name: str) -> None:
    if not ACCOUNT_NAME.match(str(name)):
        raise _err(f"accounts.{name}",
                   "an account name must match ^[a-z][a-z0-9]{1,30}$ (no dash: "
                   "systemd nests fim-a-b.slice under fim-a.slice)")


def check_access(access: AccessPolicy) -> None:
    if access.accounts and not access.identity:
        raise _err("access", "accounts: true with identity: false is not a valid "
                   "Access Policy: with Account Isolation the Gateway must know "
                   "the account, and without an Identity Check it cannot")


def parse_plan(data: Dict) -> ServerPlan:
    """Validate a plan mapping. Refuses with the key name."""
    if not isinstance(data, dict):
        raise _err("(top)", "the plan is not a mapping")
    _unknown(data, _TOP, "")
    if data.get("version", 1) != 1:
        raise _err("version", f"version {data.get('version')!r} is not 1")
    form = data.get("form")
    if form not in FORMS:
        raise _err("form", f"{form!r} is not native or docker")
    raw_access = data.get("access") or {}
    if not isinstance(raw_access, dict):
        raise _err("access", "not a mapping")
    _unknown(raw_access, _ACCESS, "access.")
    port = raw_access.get("port")
    if port is not None:
        port = str(port)
        if not re.match(r"^[^:\s]+:\d{1,5}$", port):
            raise _err("access.port", f"{port!r} is not host:port")
    access = AccessPolicy(accounts=bool(raw_access.get("accounts", False)),
                          identity=bool(raw_access.get("identity", True)),
                          port=port)
    check_access(access)
    accounts: Dict[str, AccountSettings] = {}
    for name, spec in (data.get("accounts") or {}).items():
        check_account_name(name)
        spec = spec or {}
        if not isinstance(spec, dict):
            raise _err(f"accounts.{name}", "not a mapping")
        _unknown(spec, _ACCOUNT, f"accounts.{name}.")
        workers = spec.get("workers", 1)
        if not isinstance(workers, int) or isinstance(workers, bool) or workers < 1:
            raise _err(f"accounts.{name}.workers", f"{workers!r} is not a count of 1 or more")
        accounts[str(name)] = AccountSettings(workers, spec.get("ssh_key"))
    if not accounts:
        raise _err("accounts", "the plan names no account")
    if not access.accounts and len(accounts) != 1:
        raise _err("accounts", "without Account Isolation the plan names exactly the "
                   f"Default Account, it names {len(accounts)}",
                   fix=f"set access.accounts: true in {server_plan_path()}, or keep one account")
    raw_redis = data.get("redis") or {}
    _unknown(raw_redis, _REDIS, "redis.")
    machine_env = {str(k): str(v) for k, v in (data.get("machine_env") or {}).items()}
    drain = data.get("drain_minutes", 30)
    if not isinstance(drain, int) or isinstance(drain, bool) or drain < 0:
        raise _err("drain_minutes", f"{drain!r} is not 0 or more")
    simulators = data.get("simulators")
    if simulators is None:
        simulators = [DEFAULT_SIMULATOR]
    sdk = data.get("sdk", True)
    if not isinstance(sdk, bool):
        raise _err("sdk", f"{sdk!r} is not true or false")
    return ServerPlan(form=form, access=access, accounts=accounts,
                      simulators=[str(s) for s in simulators], sdk=sdk,
                      machine_env=machine_env,
                      ssh_tunnel=bool(data.get("ssh_tunnel", True)),
                      redis_url=raw_redis.get("url"), drain_minutes=drain)


def check_against_host(plan: ServerPlan, package, root: Path) -> List[str]:
    """The checks that need the Server Package and the host. Returns warnings.

    `port` needs a `public_endpoint` Component in the manifest, and every
    `machine_env` path must exist.
    """
    if plan.access.port is not None and not package.has_component("public_endpoint"):
        raise _err("access.port",
                   f"{package.name}@{package.version} declares no public_endpoint "
                   "Component, so it cannot serve a port",
                   fix=f"remove access.port, or update hfim-server to the release "
                       f"that declares public_endpoint, then hfim server install")
    for key, value in sorted(plan.machine_env.items()):
        if value.startswith("/") and not (root / value.lstrip("/")).exists():
            raise _err(f"machine_env.{key}", f"{value} does not exist",
                       fix=f"install the Machine Toolchain at {value}, or fix "
                           f"machine_env.{key} in {server_plan_path()}")
    warnings = []
    if plan.access.port and not plan.access.identity:
        host = plan.access.port.rsplit(":", 1)[0]
        if not _loopback(host):
            warnings.append(f"warning: the open port {plan.access.port} accepts any "
                            "client that reaches it (identity: false on a non-loopback "
                            "address)")
    return warnings


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_plan(path: Path) -> ServerPlan:
    try:
        data = yaml.safe_load(Path(path).read_text())
    except yaml.YAMLError as exc:
        raise Refused(f"{server_plan_path()} is not readable YAML: {exc}") from None
    return parse_plan(data or {})


def plan_lines(plan: ServerPlan, path: Optional[str] = None) -> List[str]:
    """One line per default value (the PlanWritten event)."""
    path = path or server_plan_path()
    (name, settings), = list(plan.accounts.items())[:1] or [("?", None)]
    return [
        f"wrote {path}:",
        f"  form: {plan.form}",
        f"  access: {plan.access.combination} (accounts: {str(plan.access.accounts).lower()}, "
        f"identity: {str(plan.access.identity).lower()}, port: {plan.access.port or 'null'})",
        f"  Default Account: {name} (unix account {account_login(name)}, "
        f"workers: {settings.workers if settings else '?'})",
        f"  simulators: {', '.join(plan.simulators)}",
        f"  sdk: {str(plan.sdk).lower()}",
        f"  ssh_tunnel: {str(plan.ssh_tunnel).lower()}",
        f"  drain_minutes: {plan.drain_minutes}",
    ]


def concurrency_summary(plan: ServerPlan, host_cores: int) -> Tuple[int, int]:
    """(sum of workers over the accounts of the plan, host cores)."""
    return sum(s.workers for s in plan.accounts.values()), host_cores
