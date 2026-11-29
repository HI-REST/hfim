# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Server API v1 contract suite.

The same file runs against the loopback stack (`--server loopback`:
`direct` and `token` to the Public Endpoint in the Test Host) and against
a real server (`--server lab`: a Server Entry with `ssh-tunnel` and
`peer` in the Member's servers.yaml). It records the request sequence of
its fixture Submission, normalised (ids, hashes and times replaced by
placeholders), so the two can be compared: every adapter pair sends the
same request sequence, on a real Server too.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict

import pytest
import yaml

FIXTURE = Path(__file__).parents[1] / "loopback" / "repo"
EVIDENCE = Path(os.environ.get("HFIM_TEST_EVIDENCE", "/sandbox/evidence/r2"))
BASE = Path(os.environ.get("HFIM_CONTRACT_BASE", "/root/r2-contract"))


def pytest_addoption(parser):
    parser.addoption("--server", default=None,
                     help="loopback (the Test Host stack) or a Server Entry name")


@pytest.fixture(scope="session")
def server(request) -> Dict:
    name = request.config.getoption("--server")
    if not name:
        pytest.fail("the contract suite needs --server loopback or --server NAME")
    shutil.rmtree(BASE, ignore_errors=True)
    home = BASE / "home"
    (home / ".hfim").mkdir(parents=True)
    if name == "loopback":
        token = subprocess.run(["docker", "exec", "fim-endpoint", "hfim-server", "token",
                                "issue", "labowner"], capture_output=True, text=True,
                               check=True).stdout.strip()
        tf = BASE / "token"
        tf.write_text(token + "\n")
        tf.chmod(0o600)
        entry = {"api": "http://127.0.0.1:8443", "transport": {"kind": "direct"},
                 "credential": {"kind": "token", "file": str(tf)}}
        servers_file = home / ".hfim" / "servers.yaml"
        servers_file.write_text(yaml.safe_dump({"version": 1, "default": "local",
                                                "servers": {"lab": entry}}))
        return {"name": "loopback", "entry_name": "lab", "servers_file": servers_file,
                "home": home, "transport": "direct", "credential": "token"}
    from fim.remote import servers
    path = servers.servers_path()
    entry = servers.load(path).get(name)
    from fim.remote import access
    kinds = access.describe(entry).split(" + ")
    return {"name": name, "entry_name": name, "servers_file": path, "home": home,
            "transport": kinds[0], "credential": kinds[1]}


@pytest.fixture
def repo(server, monkeypatch):
    dest = BASE / "repo"
    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(FIXTURE, dest)
    vcs = ["git", "-c", "user.name=r2", "-c", "user.email=r2@test"]
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "fixture"]):
        subprocess.run(vcs + args, cwd=dest, check=True, capture_output=True)
    data = yaml.safe_load((dest / "campaigns" / "fib.yaml").read_text())
    data["num_injections"] = 2
    (dest / "campaigns" / "contract.yaml").write_text(yaml.safe_dump(data, sort_keys=False))
    monkeypatch.setenv("HFIM_SERVERS", str(server["servers_file"]))
    monkeypatch.setenv("HFIM_HOME", str(server["home"] / ".hfim"))
    monkeypatch.delenv("HFIM_ON", raising=False)
    monkeypatch.chdir(dest)
    return dest


def save(name: str, data) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    (EVIDENCE / name).write_text(json.dumps(data, indent=2, sort_keys=True))
