# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The loopback stack in the Test Host, and the client.

These tests run as root inside the Test Host (tests/provision/host), through
tests/provision/live/run-in-host.sh, which sets HFIM_TEST_HOST_RUN=1;
tests/remote/conftest.py does not collect them anywhere else. The stack is
the one `hfim server install --docker` makes from server.yaml beside this
file. The client is this hfim, as a Member runs it: the `hfim` command,
a Server Entry with the `direct` Transport and the `token` Credential, and a
campaign repository made from repo/ (a template with its own build command).

Making the stack wipes the Server of the machine (reset_server), so the
stack fixture skips, before any command or evidence file, on a machine
without the disposable host marker /etc/hfim-disposable-host
(tests/disposable_host.py); the Test Host image creates it.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import pytest
import yaml

from tests.disposable_host import skip_unless_disposable_host
from tests.provision.live.conftest import (   # the Test Host helpers
    SERVER_SRC, SERVER_STATE, health, install, reset_server, sh,
)

HERE = Path(__file__).parent
PLAN = HERE / "server.yaml"
FIXTURE = HERE / "repo"
EVIDENCE = Path(os.environ.get("HFIM_TEST_EVIDENCE", "/sandbox/evidence/r2"))
HFIM = str(Path(sys.executable).parent / "hfim")
ENDPOINT = "http://127.0.0.1:8443"
ACCOUNTS = ("labowner", "member1")
CLIENTS = Path("/root/r2-clients")


def save(name: str, text: str) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / name).write_text(text)


def save_json(name: str, data) -> None:
    save(name, json.dumps(data, indent=2, sort_keys=True, default=str))


def issue_token(member: str) -> str:
    return sh(["docker", "exec", "fim-endpoint", "hfim-server", "token", "issue",
               member]).stdout.strip()


def wait_live(account: str, seconds: float = 120) -> None:
    """The account's Gateway answers and a worker is live (a restarted
    container needs a moment before its socket exists)."""
    from tests.provision.live.conftest import request
    deadline = time.time() + seconds
    last = None
    while time.time() < deadline:
        last = request(account, "GET", "/healthz")
        if last.get("status") == 200 and (last.get("json") or {}).get("workers_live", 0) >= 1:
            return
        time.sleep(1)
    raise AssertionError(f"{account} is not live: {last}")


def wait_endpoint(seconds: float = 60) -> None:
    import httpx
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            httpx.get(f"{ENDPOINT}/v1/info", timeout=2)
            return
        except httpx.HTTPError:
            time.sleep(1)
    raise AssertionError("the Public Endpoint does not answer on 127.0.0.1:8443")


class Stack:
    def __init__(self, install_log: str):
        self.install_log = install_log
        self.tokens: Dict[str, str] = {}
        self.release = json.loads(Path("/etc/hfim/server.lock").read_text())["active"]

    def token(self, member: str) -> str:
        if member not in self.tokens:
            self.tokens[member] = issue_token(member)
        return self.tokens[member]

    @staticmethod
    def run_tree(account: str, workspace: str, sid: str) -> Path:
        return Path(f"/srv/hfim/users/{account}/v1/workspaces/{workspace}/runs/{sid}")

    @staticmethod
    def workspace(account: str, workspace: str) -> Path:
        return Path(f"/srv/hfim/users/{account}/v1/workspaces/{workspace}")


def bring_up(log_name: str = "install.log") -> str:
    reset_server()
    Path("/etc/hfim").mkdir(parents=True, exist_ok=True)
    shutil.copy(PLAN, "/etc/hfim/server.yaml")
    r = install("--docker")
    text = f"$ hfim server install --docker {SERVER_SRC} --no-update\nexit {r.returncode}\n" \
           f"{r.stdout}\n{r.stderr}"
    save(log_name, text)
    assert r.returncode == 0, text[-5000:]
    wait_endpoint()
    return text


@pytest.fixture(scope="session")
def stack():
    """The loopback stack, made once per run from server.yaml."""
    skip_unless_disposable_host(SERVER_STATE + ", and " + str(CLIENTS))
    save("host.txt", sh("uname -a; nproc; free -m; docker version; docker compose version",
                        check=False).stdout)
    text = bring_up()
    save("server.yaml", PLAN.read_text())
    st = Stack(text)
    for account in ACCOUNTS:
        h = health(account)
        assert h["workers_live"] >= 1, h
    tree = sh(["git", "-C", str(SERVER_SRC), "rev-parse", "HEAD^{tree}"], check=False).stdout.strip()
    manifest = yaml.safe_load((SERVER_SRC / "manifest.yaml").read_text())
    save_json("server.json", {"version": str(manifest["version"]), "tree": tree,
                              "release": st.release, "checkout": str(SERVER_SRC)})
    save("docker-ps.txt", sh("docker ps --format '{{.Names}} {{.Image}} {{.Status}}'").stdout)
    yield st
    save("docker-ps-end.txt", sh("docker ps -a --format '{{.Names}} {{.Image}} {{.Status}}'",
                                 check=False).stdout)


# -- the client -----------------------------------------------------------------------

class Client:
    """One Member's Local Machine: its home (Server Entries, client id,
    keychain-free), and campaign repositories made from the fixture."""

    def __init__(self, name: str, stack: Stack, member: str = "labowner"):
        self.base = CLIENTS / name
        shutil.rmtree(self.base, ignore_errors=True)
        self.home = self.base / "home"
        self.home.mkdir(parents=True)
        self.stack, self.member = stack, member
        self.servers: Dict[str, Dict] = {}
        self.token_file = self.base / f"token-{member}"
        self.token_file.write_text(stack.token(member) + "\n")
        self.token_file.chmod(0o600)

    @property
    def servers_file(self) -> Path:
        return self.home / ".hfim" / "servers.yaml"

    def entry(self, name: str = "lab", member: Optional[str] = None, **transport) -> Dict:
        token = self.token_file
        if member and member != self.member:
            token = self.base / f"token-{member}"
            token.write_text(self.stack.token(member) + "\n")
            token.chmod(0o600)
        e = {"api": ENDPOINT, "transport": {"kind": "direct", **transport},
             "credential": {"kind": "token", "file": str(token)}}
        self.servers[name] = e
        self.write()
        return e

    def write(self, default: str = "local") -> None:
        self.servers_file.parent.mkdir(parents=True, exist_ok=True)
        self.servers_file.write_text(yaml.safe_dump(
            {"version": 1, "default": default, "servers": self.servers}, sort_keys=False))

    def env(self, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("HFIM_", "FIM_")) and k not in ("OPTFLAG",)}
        env.update({"HOME": str(self.home), "HFIM_SERVERS": str(self.servers_file),
                    "HFIM_HOME": str(self.home / ".hfim"), "PYTHONUNBUFFERED": "1"})
        env.update(extra or {})
        return env

    def repo(self, name: str = "repo") -> Path:
        dest = self.base / name
        shutil.rmtree(dest, ignore_errors=True)
        shutil.copytree(FIXTURE, dest, ignore=shutil.ignore_patterns(
            "build", "golden", "results", "logs", ".hfim", "__pycache__"))
        git = ["git", "-c", "user.name=r2", "-c", "user.email=r2@test"]
        sh(git + ["init", "-q"], cwd=str(dest))
        sh(git + ["add", "-A"], cwd=str(dest))
        sh(git + ["commit", "-qm", "fixture"], cwd=str(dest))
        return dest

    def hfim(self, *args: str, cwd: Path, input: Optional[str] = None,
             env: Optional[Dict[str, str]] = None, timeout: float = 1800,
             log: Optional[str] = None) -> subprocess.CompletedProcess:
        r = subprocess.run([HFIM, *args], cwd=str(cwd), env=self.env(env), input=input,
                           capture_output=True, text=True, timeout=timeout)
        if log:
            save(log, f"$ hfim {' '.join(args)}\nexit {r.returncode}\n{r.stdout}\n{r.stderr}")
        return r

    def spawn(self, *args: str, cwd: Path, env: Optional[Dict[str, str]] = None):
        return subprocess.Popen([HFIM, *args], cwd=str(cwd), env=self.env(env),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                start_new_session=True)

    def api(self, member: Optional[str] = None):
        from fim.remote.api import ApiClient
        return ApiClient(ENDPOINT, {"Authorization": f"Bearer {self.stack.token(member or self.member)}"})

    @staticmethod
    def journal(repo: Path, sid: str) -> Dict:
        return json.loads((repo / ".hfim" / "local" / "submissions" / f"{sid}.json").read_text())


def campaign(repo: Path, name: str, commit: bool = True, **changes) -> str:
    """campaigns/<name>.yaml: the fixture campaign with `changes` (a value
    None removes the key). Returns its path relative to the repository."""
    data = yaml.safe_load((repo / "campaigns" / "fib.yaml").read_text())
    data.update(changes)
    data = {k: v for k, v in data.items() if v is not None}
    rel = f"campaigns/{name}.yaml"
    (repo / rel).write_text(yaml.safe_dump(data, sort_keys=False))
    if commit:
        commit_all(repo, name)
    return rel


def commit_all(repo: Path, message: str) -> None:
    vcs = ["git", "-c", "user.name=r2", "-c", "user.email=r2@test"]
    sh(vcs + ["add", "-A"], cwd=str(repo))
    sh(vcs + ["commit", "-qm", message], cwd=str(repo))


def submitted_id(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("submitted "):
            return line.split()[1]
    raise AssertionError(f"no `submitted` line in:\n{output[-3000:]}")


def wait_line(proc, text: str, seconds: float = 900) -> List[str]:
    """Read a spawned client's output until a line contains `text`."""
    lines: List[str] = []
    deadline = time.time() + seconds
    while time.time() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        lines.append(line.rstrip("\n"))
        if text in line:
            return lines
    raise AssertionError(f"{text!r} never came:\n" + "\n".join(lines[-40:]))


def kill(proc, sig=signal.SIGKILL) -> int:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    return proc.wait(timeout=60)


def wait_state(api, sid: str, states=("succeeded", "failed", "cancelled"),
               seconds: float = 1200) -> Dict:
    deadline = time.time() + seconds
    view = {}
    while time.time() < deadline:
        view = api.submission(sid)
        if view["state"] in states:
            return view
        time.sleep(2)
    raise AssertionError(f"{sid} is still {view.get('state')}: {view}")


def tree_hashes(directory: Path, skip=("build", "golden", "results", "logs", ".hfim")) -> Dict[str, str]:
    from fim.core.artifacts import ContentHasher
    out = {}
    for rel, (_p, digest) in ContentHasher().hash_tree(directory, directory, excludes=()).items():
        if rel.split("/")[0] in skip or "/__pycache__/" in f"/{rel}":
            continue
        out[rel] = digest
    return out


@pytest.fixture(scope="session")
def client(stack):
    """The common Member (labowner) with the Server Entry `lab`."""
    c = Client("main", stack)
    c.entry("lab")
    return c


@pytest.fixture(scope="session")
def first_run(client):
    """The first run on a new Server, shared by the tests that read
    what it left (results, Provenance, Run Tree, Workspace)."""
    repo = client.repo("first")
    r = client.hfim("run", "--on", "lab", "campaigns/fib.yaml", cwd=repo, log="sc1-run.log")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    sid = submitted_id(r.stdout)
    journal = client.journal(repo, sid)
    view = client.api().submission(sid)
    return {"repo": repo, "sid": sid, "out": r.stdout, "journal": journal, "view": view,
            "workspace": journal["workspace"], "cid": journal["campaigns"][0]["campaign_id"]}
