# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Helpers of the native Server Form live tests, beside conftest.py.

conftest.py is shared with the docker form and loopback tests (their run
logs are tied to its content hash), so what only the native form needs lives here: a reset that
also stops the systemd units, the build dependencies of the native QEMU
install, scripted Submissions put on an account's queue with the release's
own Python and ssh logins for the tunnel tests.
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

from tests.disposable_host import require_disposable_host

from .conftest import (
    EVIDENCE, HFIM, SANDBOX_SRC, SERVER_SRC, SERVER_STATE, account_ids, env_file, health,
    hfim, request, reset_server, save, sh,
)

LIVE = Path(__file__).parent
# The server version of the checkout under test (its manifest).
def _server_version() -> Optional[str]:
    try:
        text = (SERVER_SRC / "manifest.yaml").read_text()
    except OSError:          # not in the Test Host: the tests are deselected
        return None
    return next((l.split(":", 1)[1].split("#")[0].strip() for l in text.splitlines()
                 if l.startswith("version:")), None)


SERVER_VERSION = _server_version()
UA_LAYOUT = LIVE / "ua_layout"
LOGINS = ("ana", "bob", "labowner", "member1", "carl")
NATIVE_STATE = (SERVER_STATE + ", the fim-* systemd units and slices, the logins and homes "
                "of " + ", ".join(LOGINS) + ", and /var/tmp/hfim-server-*")
RELEASE_PY = "/opt/hfim/.venv/bin/python3"

# What `hfim sim install` with HFIM_RUNTIME=native needs to build QEMU (the
# package list of hfim-sim-qemu's Dockerfile), and gdb-multiarch, which the
# prerequisite check of a native Server with a simulator asks for. The Admin
# Account installs these, so the Test Host does it once.
BUILD_DEPS = ("build-essential ninja-build meson pkg-config python3-venv libglib2.0-dev "
              "libpixman-1-dev libslirp-dev zlib1g-dev gdb-multiarch "
              "binutils-riscv64-unknown-elf redis-tools")


def prepare_host() -> None:
    """Once per Test Host: build dependencies, a pip wheel cache shared by
    every account's Feeder Venv, and a QEMU source tree outside the sandbox."""
    require_disposable_host(NATIVE_STATE)
    if not shutil.which("ninja") or not shutil.which("gdb-multiarch") \
            or not shutil.which("redis-cli"):
        sh(f"apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q "
           f"--no-install-recommends {BUILD_DEPS}", timeout=3600)
    # Feeder Venvs install pybullet, numpy and friends once per account; a
    # wheelhouse makes the second and later accounts local. pip reads
    # /etc/pip.conf for every user, also under `sudo -u fim-<name>`.
    house = Path("/var/cache/hfim-wheels")
    if not (house / ".done").exists():
        house.mkdir(parents=True, exist_ok=True)
        sh(f"python3 -m pip wheel -q -w {house} pip pybullet pyserial pyyaml numpy",
           timeout=5400)
        (house / ".done").write_text("ok\n")
    Path("/etc/pip.conf").write_text(f"[global]\nfind-links = {house}\n")
    os.environ["QEMU_SRC"] = "/var/cache/hfim-qemu-src"
    save("host-systemd.txt", sh("systemctl --version; systemctl is-system-running; "
                                "cat /etc/os-release; python3 --version", check=False).stdout)


def reset_native() -> None:
    """A clean Server: the native units go, then everything conftest's
    reset removes (accounts, /etc/hfim, /opt/hfim, /srv/hfim, containers).
    Raises NotDisposableHost, before any command, on a machine not marked
    disposable."""
    require_disposable_host(NATIVE_STATE)
    units = sh("systemctl list-units --all --plain --no-legend 'fim-*' | awk '{print $1}'",
               check=False).stdout.split()
    for unit in units:
        sh(["systemctl", "disable", "--now", unit], check=False)
    sh("systemctl reset-failed 'fim-*' 2>/dev/null; true", check=False)
    sh("rm -rf /etc/systemd/system/fim-* /etc/systemd/system/user-*.slice.d", check=False)
    sh("systemctl daemon-reload", check=False)
    reset_server()
    for login in LOGINS:
        sh(["userdel", "-r", login], check=False)
        sh(["rm", "-rf", f"/home/{login}"], check=False)
    sh("rm -rf /var/tmp/hfim-server-* /etc/hfim /home/labowner", check=False)
    sh("systemctl reload ssh", check=False)


def login(name: str) -> Dict[str, object]:
    """A local login with an ssh key that reaches this host's sshd."""
    sh(f"id {name} >/dev/null 2>&1 || useradd -m -s /bin/bash {name}")
    home = Path(f"/home/{name}")
    ssh = home / ".ssh"
    if not (ssh / "id_ed25519").exists():
        sh(["runuser", "-u", name, "--", "env", f"HOME={home}", "sh", "-c",
            "cd ~ && mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            "ssh-keygen -q -t ed25519 -N '' -f ~/.ssh/id_ed25519 && "
            "cat ~/.ssh/id_ed25519.pub >> ~/.ssh/authorized_keys && "
            "chmod 600 ~/.ssh/authorized_keys"])
    # The host key, as a first plain ssh login would have accepted it.
    keys = [f"127.0.0.1 {p.read_text().split()[0]} {p.read_text().split()[1]}"
            for p in sorted(Path("/etc/ssh").glob("ssh_host_*_key.pub"))]
    (ssh / "known_hosts").write_text("\n".join(keys) + "\n")
    sh(["chown", f"{name}:{name}", str(ssh / "known_hosts")])
    uid = int(sh(["id", "-u", name]).stdout)
    gid = int(sh(["id", "-g", name]).stdout)
    return {"name": name, "uid": uid, "gid": gid, "key": str(ssh / "id_ed25519")}


def as_login(name: str, cmd: str, check: bool = False, timeout: float = 120,
             env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    """A command in a login shell of `name` (its groups, its home)."""
    pre = "".join(f"export {k}='{v}'; " for k, v in (env or {}).items())
    return sh(["runuser", "-l", name, "-c", pre + cmd], check=check, timeout=timeout)


class Tunnel:
    """`ssh -N -L <local>:<remote>` as a login, to this host's sshd."""

    def __init__(self, user: str, local: str, remote: str, ssh_user: Optional[str] = None,
                 key: Optional[str] = None):
        self.local = local
        target = f"{ssh_user or user}@127.0.0.1"
        opts = "-o BatchMode=yes -o ExitOnForwardFailure=no -o StrictHostKeyChecking=no"
        if key:
            opts += f" -i {key}"
        self.proc = subprocess.Popen(
            ["runuser", "-u", user, "--", "sh", "-c",
             f"exec ssh -N {opts} -L {local}:{remote} {target}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        while time.time() < deadline and self.proc.poll() is None:
            if local.startswith("/") and os.path.exists(local):
                break
            if not local.startswith("/") and sh(f"ss -ltn | grep -q ':{local} '",
                                                check=False).returncode == 0:
                break
            time.sleep(0.2)

    def close(self) -> str:
        self.proc.terminate()
        try:
            _out, err = self.proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            _out, err = self.proc.communicate()
        if self.local.startswith("/") and os.path.exists(self.local):
            os.unlink(self.local)
        return err


def unit_info(unit: str) -> Dict[str, str]:
    out = {}
    for line in sh(["systemctl", "show", unit, "-p", "ActiveState,SubState,MainPID,"
                    "ActiveEnterTimestampMonotonic,NRestarts,ControlGroup,ExecMainStartTimestampMonotonic"],
                   check=False).stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k] = v
    return out


def gateway(name: str) -> str:
    return f"fim-gateway@{name}.service"


def worker(name: str) -> str:
    return f"fim-worker@{name}.service"


def wait_active(units: List[str], seconds: float = 60) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if all(unit_info(u).get("ActiveState") == "active" for u in units):
            return
        time.sleep(1)
    raise AssertionError({u: unit_info(u) for u in units})


def wait_live(account: str, release: Optional[str] = None, seconds: float = 120) -> Dict:
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        r = request(account, "GET", "/healthz")
        if r.get("status") == 200:
            last = r["json"]
            if last["workers_live"] >= 1 and (release is None or last["release"] == release):
                return last
        time.sleep(2)
    raise AssertionError(f"{account} has no live worker on {release}: {last}")


def redis_cli(*args: str, user: Optional[str] = None, password: Optional[str] = None,
              stdin: str = "PING\n") -> str:
    argv = ["docker", "exec", "-i"]
    env = {}
    if password is not None:
        argv += ["-e", "REDISCLI_AUTH"]
        env["REDISCLI_AUTH"] = password
    argv += ["fim-redis", "redis-cli", "--no-auth-warning"]
    if user:
        argv += ["--user", user]
    argv += list(args)
    r = sh(argv, check=False, env=env, input=stdin)
    return (r.stdout + r.stderr).strip()


def tree_state(root: str) -> Dict[str, tuple]:
    """inode and size of every file under root (a User Base): what a move
    or a rewrite would change. The account's ssh configuration is left out:
    the account content writes authorized_keys again on every apply."""
    out = {}
    for path in Path(root).rglob("*"):
        try:
            if path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts \
                    and ".venv" not in path.parts and "logs" not in path.parts \
                    and ".ssh" not in path.parts:
                st = path.stat()
                out[str(path)] = (st.st_ino, st.st_size)
        except OSError:
            pass
    return out


# -- scripted Submissions on the native form ----------------------------------

_RUNNER = '''\
"""A scripted campaign runner (native live tests): it sleeps, then records
the release, the hfim and hfim-server versions of the Job that ran it."""
import json, os, sys, time
from importlib.metadata import version
core_version = version("hfim-cli")
start = time.time()
time.sleep(float(os.environ["FAKE_SECONDS"]))
out = {"cid": os.environ["FAKE_CID"], "prefix": os.path.realpath(sys.prefix),
       "core": core_version, "server": version("hfim-server"),
       "python": sys.executable, "start": start, "end": time.time()}
with open(os.path.join(os.environ["FAKE_OUT"], out["cid"] + ".json"), "w") as fh:
    json.dump(out, fh)
print("fake job done", out["cid"])
'''

_ENQUEUE = '''
import json, sys
from hfim_server.api.db import Ledger
from hfim_server.worker.agent import WorkerAgent, redis_from_env
a = json.loads(sys.argv[1])
ledger, r = Ledger.from_env(), redis_from_env()
for cid in a["cids"]:
    ledger.record_submit(cid, a["user"], "scripted", 1)
    WorkerAgent.enqueue(r, cid, a["config"], user=a["user"], env=dict(a["env"], FAKE_CID=cid))
print("enqueued", len(a["cids"]))
'''


def as_account(account: str, argv: List[str], check: bool = True,
               timeout: float = 120) -> subprocess.CompletedProcess:
    """A command as fim-<account>, with the account env file, from /srv/hfim:
    what the units of the account see."""
    uid, gid = account_ids(account)
    env = dict(env_file(account))
    env.update({"HOME": f"/srv/hfim/users/{account}", "PATH": os.environ.get("PATH", "")})
    return subprocess.run(["setpriv", f"--reuid={uid}", f"--regid={gid}", "--init-groups"]
                          + argv, capture_output=True, text=True, env=env, cwd="/srv/hfim",
                          timeout=timeout, check=check)


class NativeSubmission:
    """`jobs` scripted Jobs of `seconds` each, put on the account's queue by
    its own Gateway code (the release's Python), as the account uid."""

    def __init__(self, account: str, name: str, jobs: int, seconds: float):
        self.account = account
        self.cids = [f"{name}-{k}" for k in range(jobs)]
        base = Path(f"/srv/hfim/users/{account}/scripted-{name}")
        pkg = base / "fim" / "scripts"
        pkg.mkdir(parents=True, exist_ok=True)
        (base / "fim" / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")
        (pkg / "run_campaign.py").write_text(_RUNNER)
        (base / "out").mkdir(exist_ok=True)
        (base / "campaign.yaml").write_text("benchmark: scripted\n")
        self.out = base / "out"
        uid, gid = account_ids(account)
        sh(["chown", "-R", f"{uid}:{gid}", str(base)])
        args = {"cids": self.cids, "user": account, "config": str(base / "campaign.yaml"),
                "env": {"PYTHONPATH": str(base), "FAKE_SECONDS": str(seconds),
                        "FAKE_OUT": str(self.out)}}
        r = as_account(account, [RELEASE_PY, "-P", "-c", _ENQUEUE, json.dumps(args)],
                       check=False)
        assert r.returncode == 0, r.stdout + r.stderr

    def results(self) -> List[Dict]:
        out = []
        for cid in self.cids:
            p = self.out / f"{cid}.json"
            if p.is_file():
                try:
                    out.append(json.loads(p.read_text()))
                except ValueError:
                    pass
        return out

    def wait_running(self, seconds: float = 90) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if health(self.account)["running"] >= 1:
                return
            time.sleep(1)
        raise AssertionError(f"no Job of {self.cids[0]} started: {health(self.account)}")

    def wait_done(self, count: int, seconds: float = 900) -> List[Dict]:
        deadline = time.time() + seconds
        while time.time() < deadline:
            done = self.results()
            if len(done) >= count:
                return done
            time.sleep(2)
        raise AssertionError(f"only {len(self.results())} of {count} Jobs ended")


_UNFETCHED = '''
import json, sys
from hfim_server.v1.api import ledger
a = json.loads(sys.argv[1])
lg = ledger()
lg.create(a["sid"], a["member"], "ws-" + a["member"], "0" * 64, {}, {}, "socket",
          [{"campaign_id": a["cid"], "config_path": "/dev/null", "output_dir": "/dev/null",
            "job_shape": "campaign"}])
lg.set_campaign(a["cid"], state="succeeded")
lg.set_submission(a["sid"], state="succeeded")
print(json.dumps(lg.unfetched()))
'''


def unfetched_result(account: str, member: str, sid: str, cid: str) -> List[str]:
    """A Submission of `member` that ended in the Ledger of `account` and
    whose results nobody fetched (what /healthz lists as unfetched)."""
    r = as_account(account, [RELEASE_PY, "-P", "-c", _UNFETCHED,
                             json.dumps({"sid": sid, "cid": cid, "member": member})])
    return json.loads(r.stdout.strip().splitlines()[-1])


def mark_fetched(account: str, cid: str) -> None:
    """The Member fetched a campaign's results (its manifest was served)."""
    as_account(account, [RELEASE_PY, "-P", "-c",
                         "import sys; from hfim_server.v1.api import ledger; "
                         "ledger().set_campaign(sys.argv[1], manifest_served=1)", cid])


def update_proc(checkout: Path, *flags: str, env: Optional[Dict[str, str]] = None,
                hfim_bin: Optional[str] = None) -> subprocess.Popen:
    full = dict(os.environ)
    full.update(env or {})
    return subprocess.Popen([hfim_bin or HFIM, "server", "update", str(checkout),
                             "--no-update", *flags],
                            cwd=str(SANDBOX_SRC), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, env=full)


def finish(proc: subprocess.Popen, log: str, timeout: float = 3600) -> str:
    out, _ = proc.communicate(timeout=timeout)
    save(log, f"exit {proc.returncode}\n{out}")
    return out


def journal(unit: str, lines: int = 40) -> str:
    return sh(["journalctl", "-u", unit, "-n", str(lines), "--no-pager"], check=False).stdout


def release_python_version() -> str:
    return sh([RELEASE_PY, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"]).stdout.strip()


def snapshot_files(roots: List[str]) -> Dict[str, str]:
    """sha256 of every regular file under the roots (links not followed)."""
    import hashlib
    out = {}
    for root in roots:
        base = Path(root)
        if base.is_file():
            out[str(base)] = hashlib.sha256(base.read_bytes()).hexdigest()
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            for f in filenames:
                p = Path(dirpath) / f
                if p.is_symlink() or not p.is_file():
                    continue
                try:
                    out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
                except OSError:
                    pass
    return out


def evidence_json(name: str, data) -> None:
    save(name, json.dumps(data, indent=2, sort_keys=True, default=str))
