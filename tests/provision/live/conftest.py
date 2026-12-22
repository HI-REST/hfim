# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Live provision tests: they run inside the Test Host (tests/provision/host)
as root, through tests/provision/live/run-in-host.sh, which sets
HFIM_TEST_HOST_RUN=1. Anywhere else they are deselected, so an ordinary
`pytest tests/` on a laptop does not try to install a Server.

Inside the Test Host a missing docker is a failure, never a skip.

They wipe the Server of the machine they run on (see SERVER_STATE), so
they also need the disposable host marker /etc/hfim-disposable-host, which
only root can create and the Test Host image does (tests/disposable_host.py).
Without it every test skips and says why, before any command runs or any
evidence is written; reset_server() and sh() raise NotDisposableHost.

Each module starts from a clean Server: the fim-* compose projects, accounts
and files of the last module go, the Server Images stay (they are the build
cache, and the loopback tests reuse them).
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, List, Optional

import pytest
import yaml

from tests.disposable_host import require_disposable_host, skip_unless_disposable_host

LIVE = Path(__file__).parent
REPO = LIVE.parents[2]
SANDBOX_SRC = Path(os.environ.get("HFIM_TEST_SRC", REPO.parent))
SERVER_SRC = Path(os.environ.get("HFIM_SERVER_SRC", SANDBOX_SRC / "hfim-server"))
EVIDENCE = Path(os.environ.get("HFIM_TEST_EVIDENCE", "/sandbox/evidence/thinkpad"))
HFIM = shutil.which("hfim") or str(Path(os.sys.executable).parent / "hfim")
# What reset_server() deletes, for the refusal on a machine not marked disposable.
SERVER_STATE = ("the fim-* compose projects and containers, the fim-* accounts and the "
                "logins ana and bob, the group fim-users, /etc/hfim, /opt/hfim, /srv/hfim, "
                "/var/lib/hfim, /run/fim-*, /etc/ssh/sshd_config.d/50-hfim.conf, /home/ana "
                "and /home/bob")


def pytest_collection_modifyitems(config, items):
    if os.environ.get("HFIM_TEST_HOST_RUN") == "1":
        return
    live = [i for i in items if LIVE in Path(str(i.fspath)).parents]
    if live:
        config.hook.pytest_deselected(items=live)
        items[:] = [i for i in items if i not in live]


# -- the machine ---------------------------------------------------------------

def sh(cmd, check: bool = True, env: Optional[Dict[str, str]] = None,
       input: Optional[str] = None, cwd: Optional[str] = None,
       timeout: float = 600) -> subprocess.CompletedProcess:
    # Every command of these tests runs as root on a Server: none on a machine
    # that is not marked disposable.
    require_disposable_host(SERVER_STATE)
    argv = cmd if isinstance(cmd, list) else ["bash", "-c", cmd]
    full = dict(os.environ)
    full.update(env or {})
    r = subprocess.run(argv, capture_output=True, text=True, env=full, input=input,
                       cwd=cwd, timeout=timeout)
    if check and r.returncode != 0:
        raise AssertionError(f"{cmd!r} exited {r.returncode}\n{r.stdout[-3000:]}\n"
                             f"{r.stderr[-3000:]}")
    return r


def save(name: str, text: str) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / name).write_text(text)


def check_test_host() -> None:
    """The Test Host is marked disposable, has root, systemd, and a working
    Docker Engine. The marker comes first: nothing runs or is written
    before it."""
    skip_unless_disposable_host(SERVER_STATE)
    if shutil.which("docker") is None:
        pytest.fail("docker is not installed in the Test Host: the docker form "
                    "cannot be tested (a missing docker is a failure)")
    r = sh(["docker", "info", "-f", "{{.ServerVersion}}"], check=False)
    if r.returncode != 0:
        pytest.fail(f"the Test Host's docker engine does not answer: {r.stderr}")
    if os.geteuid() != 0:
        pytest.fail("the live provision tests run as root in the Test Host")
    if not (SERVER_SRC / "manifest.yaml").is_file():
        pytest.fail(f"no server checkout with a manifest.yaml at {SERVER_SRC}")
    save("host.txt", sh("uname -a; nproc; free -m; docker version; docker compose version",
                        check=False).stdout)


@pytest.fixture(scope="session", autouse=True)
def test_host():
    check_test_host()
    yield


def reset_server() -> None:
    """Remove what an install made: compose projects, containers, accounts,
    files. Images stay. Raises NotDisposableHost, before any command, on a
    machine not marked disposable."""
    require_disposable_host(SERVER_STATE)
    listed = sh("docker compose ls -a --format json", check=False).stdout.strip()
    for proj in json.loads(listed or "[]"):
        if proj["Name"].startswith("fim-"):
            sh(["docker", "compose", "-p", proj["Name"], "down", "--remove-orphans"],
               check=False)
    sh("docker ps -aq --filter name=^fim- | xargs -r docker rm -f", check=False)
    for line in Path("/etc/passwd").read_text().splitlines():
        login = line.split(":")[0]
        if login.startswith("fim-") or login in ("ana", "bob"):
            sh(["userdel", login], check=False)
    sh(["groupdel", "fim-users"], check=False)
    sh("rm -rf /etc/hfim /opt/hfim /srv/hfim /var/lib/hfim /run/fim-* /run/fim-provision.lock "
       "/etc/ssh/sshd_config.d/50-hfim.conf /home/ana /home/bob", check=False)


def hfim(*args: str, env: Optional[Dict[str, str]] = None, check: bool = False,
         timeout: float = 5400, log: Optional[str] = None) -> subprocess.CompletedProcess:
    r = sh([HFIM, *args], check=False, env=env, cwd=str(SANDBOX_SRC), timeout=timeout)
    text = f"$ hfim {' '.join(args)}\nexit {r.returncode}\n{r.stdout}\n{r.stderr}"
    if log:
        save(log, text)
    if check and r.returncode != 0:
        raise AssertionError(text[-5000:])
    return r


def install(*extra: str, env=None, log: Optional[str] = None) -> subprocess.CompletedProcess:
    return hfim("server", "install", str(SERVER_SRC), "--no-update", *extra, env=env, log=log)


def write_plan(data: Dict) -> None:
    require_disposable_host(SERVER_STATE)
    Path("/etc/hfim").mkdir(parents=True, exist_ok=True)
    Path("/etc/hfim/server.yaml").write_text(yaml.safe_dump(data, sort_keys=False))


def plan() -> Dict:
    return yaml.safe_load(Path("/etc/hfim/server.yaml").read_text())


def lock() -> Dict:
    return json.loads(Path("/etc/hfim/server.lock").read_text())


def env_file(account: str) -> Dict[str, str]:
    out = {}
    for line in Path(f"/etc/hfim/{account}.env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            out[k] = v
    return out


def inspect(container: str) -> Dict:
    return json.loads(sh(["docker", "inspect", container]).stdout)[0]


def containers(account: str) -> Dict[str, str]:
    """{service: container name} of an account's compose project."""
    out = {}
    for row in sh(["docker", "compose", "-p", f"fim-{account}", "ps", "-a",
                   "--format", "json"]).stdout.splitlines():
        if row.strip():
            d = json.loads(row)
            out[d["Service"]] = d["Name"]
    return out


def account_ids(account: str):
    uid = int(sh(["id", "-u", f"fim-{account}"]).stdout)
    gid = int(sh(["id", "-g", f"fim-{account}"]).stdout)
    return uid, gid


# -- the Gateway over its socket -----------------------------------------------

def socket_path(account: str) -> str:
    return f"/run/fim-{account}/api.sock"


_CAMPAIGN_REPO = r'''
import http.client, json, socket, sys
class C(http.client.HTTPConnection):
    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(10)
        s.connect(sys.argv[1]); self.sock = s
c = C("localhost", timeout=10)
body = sys.argv[4] if len(sys.argv) > 4 else None
c.request(sys.argv[2], sys.argv[3], body=body,
          headers={"Content-Type": "application/json"} if body else {})
r = c.getresponse()
print(json.dumps({"status": r.status, "body": r.read().decode()}))
'''


def request(account: str, method: str, path: str, body: Optional[Dict] = None,
            as_uid: Optional[int] = None, as_gid: Optional[int] = None,
            groups: str = "--clear-groups", sock: Optional[str] = None) -> Dict:
    """One HTTP request on a Gateway socket, as root or as another uid."""
    argv = ["python3", "-c", _CAMPAIGN_REPO, sock or socket_path(account), method, path]
    if body is not None:
        argv.append(json.dumps(body))
    if as_uid is not None:
        argv = ["setpriv", f"--reuid={as_uid}", f"--regid={as_gid or as_uid}", groups] + argv
    r = sh(argv, check=False)
    if r.returncode != 0:
        return {"status": None, "error": (r.stderr or r.stdout).strip()[-500:]}
    out = json.loads(r.stdout)
    try:
        out["json"] = json.loads(out["body"])
    except ValueError:
        out["json"] = None
    return out


def health(account: str) -> Dict:
    r = request(account, "GET", "/healthz")
    assert r["status"] == 200, r
    return r["json"]


def wait_health(account: str, release: str, seconds: float = 120) -> Dict:
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        r = request(account, "GET", "/healthz")
        if r.get("status") == 200:
            last = r["json"]
            if last["release"] == release and last["workers_live"] >= 1:
                return last
        time.sleep(2)
    raise AssertionError(f"{account} is not healthy on {release}: {last}")


# -- a scripted Submission -------------------------------------------------------

_FAKE_RUNNER = '''\
"""A scripted campaign runner (live provision tests): it sleeps, then records
the release, the hfim and hfim-server versions of the Job that ran it."""
import json, os, sys, time
from importlib.metadata import version
core_version = version("hfim-cli")
start = time.time()
time.sleep(float(os.environ["FAKE_SECONDS"]))
out = {"cid": os.environ["FAKE_CID"], "release": os.environ.get("FIM_RELEASE"),
       "core": core_version, "server": version("hfim-server"),
       "python": sys.executable, "start": start, "end": time.time()}
path = os.path.join(os.environ["FAKE_OUT"], out["cid"] + ".json")
with open(path, "w") as fh:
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


class Submission:
    """A Submission of `jobs` scripted Jobs of `seconds` each, put on the
    account's queue by its own Gateway code, as the account uid."""

    def __init__(self, account: str, name: str, jobs: int, seconds: float):
        self.account = account
        self.cids = [f"{name}-{k}" for k in range(jobs)]
        base = Path(f"/srv/hfim/users/{account}/scripted")
        pkg = base / "fim" / "scripts"
        pkg.mkdir(parents=True, exist_ok=True)
        (base / "fim" / "__init__.py").write_text("")
        (pkg / "__init__.py").write_text("")
        (pkg / "run_campaign.py").write_text(_FAKE_RUNNER)
        (base / "out").mkdir(exist_ok=True)
        (base / "campaign.yaml").write_text("benchmark: scripted\n")
        self.out = base / "out"
        uid, gid = account_ids(account)
        sh(["chown", "-R", f"{uid}:{gid}", str(base)])
        args = {"cids": self.cids, "user": account, "config": str(base / "campaign.yaml"),
                "env": {"PYTHONPATH": str(base), "FAKE_SECONDS": str(seconds),
                        "FAKE_OUT": str(self.out)}}
        gateway = containers(account)["gateway"]
        sh(["docker", "exec", "-u", f"{uid}:{gid}", gateway, "python3", "-P", "-c",
            _ENQUEUE, json.dumps(args)])

    def results(self) -> List[Dict]:
        out = []
        for cid in self.cids:
            p = self.out / f"{cid}.json"
            if p.is_file():
                out.append(json.loads(p.read_text()))
        return out

    def wait_running(self, seconds: float = 60) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if health(self.account)["running"] >= 1:
                return
            time.sleep(1)
        raise AssertionError(f"no Job of {self.cids[0]} started")

    def wait_done(self, count: int, seconds: float = 600) -> List[Dict]:
        deadline = time.time() + seconds
        while time.time() < deadline:
            done = self.results()
            if len(done) >= count:
                return done
            time.sleep(2)
        raise AssertionError(f"only {len(self.results())} of {count} Jobs ended")


def bumped_checkout(version: str) -> Path:
    """A copy of the server checkout whose manifest names another
    version: a new Server Release with the same code. The hfim-sdk checkout
    goes beside it, as beside SERVER_SRC: a native install or update reads
    the SDK from there."""
    require_disposable_host(SERVER_STATE)
    dst = Path(f"/var/tmp/hfim-server-{version}")
    if dst.exists():
        shutil.rmtree(dst)
    sdk = dst.parent / "hfim-sdk"
    if sdk.exists():
        shutil.rmtree(sdk)
    shutil.copytree(SANDBOX_SRC / "hfim-sdk", sdk, symlinks=True)
    shutil.copytree(SERVER_SRC, dst, ignore=shutil.ignore_patterns(".git", "*.egg-info",
                                                                   "build", "__pycache__"))
    m = dst / "manifest.yaml"
    data = m.read_text().splitlines()
    m.write_text("\n".join(f"version: {version}" if line.startswith("version:") else line
                           for line in data) + "\n")
    return dst
