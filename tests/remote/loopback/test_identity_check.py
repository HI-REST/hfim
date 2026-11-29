# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Identity Check turned on at a port.

The plan goes from the loopback Access Policy to an open port (no Account
Isolation, no Identity Check: the Default Account labowner), where a client
with the `none` Credential is served; then Identity Check goes on, and the
same client gets 401 with the fix `hfim remote login NAME`. The loopback
plan is installed again at the end.
"""
import shutil
from pathlib import Path

import httpx
import yaml

from tests.provision.live.conftest import health, install

from .conftest import ENDPOINT, PLAN, Client, save, wait_endpoint


def _install(plan: dict, log: str):
    Path("/etc/hfim/server.yaml").write_text(yaml.safe_dump(plan, sort_keys=False))
    # --force: results that no client fetched yet (detached test runs) are
    # left on the Server, and each id is printed.
    r = install("--force")
    save(log, f"exit {r.returncode}\n{r.stdout}\n{r.stderr}")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    wait_endpoint()
    return r


def test_identity_check_turned_on_at_the_port(stack):
    base = yaml.safe_load(PLAN.read_text())
    open_plan = dict(base, access={"accounts": False, "identity": False,
                                   "port": base["access"]["port"]},
                     accounts={"labowner": base["accounts"]["labowner"]})
    c = Client("sc27", stack)
    c.servers["open"] = {"api": ENDPOINT, "transport": {"kind": "direct"},
                         "credential": {"kind": "none"}}
    c.write()
    repo = c.repo()
    try:
        _install(open_plan, "sc27-install-open.log")
        r = httpx.get(f"{ENDPOINT}/v1/info")
        assert r.status_code == 200 and r.json()["access"]["identity"] is False, r.text
        d = c.hfim("doctor", "--on", "open", cwd=repo, log="sc27-doctor-open.log")
        assert d.returncode == 0, d.stdout

        closed = dict(open_plan, access=dict(open_plan["access"], identity=True))
        _install(closed, "sc27-install-identity.log")
        r = c.hfim("run", "--on", "open", "campaigns/fib.yaml", cwd=repo,
                   log="sc27-run-refused.log")
        assert r.returncode == 1, r.stdout
        assert "did not accept the Credential" in r.stdout
        assert "fix: hfim remote login open" in r.stdout, r.stdout
        assert httpx.get(f"{ENDPOINT}/v1/info").status_code == 401
        ok = httpx.get(f"{ENDPOINT}/v1/info",
                       headers={"Authorization": f"Bearer {stack.token('labowner')}"})
        assert ok.status_code == 200 and ok.json()["server_identity"] == "labowner"
    finally:
        shutil.copy(PLAN, "/etc/hfim/server.yaml")
        r = install("--force")
        save("sc27-install-restore.log", f"exit {r.returncode}\n{r.stdout}\n{r.stderr}")
        assert r.returncode == 0, r.stdout[-4000:]
        wait_endpoint()
        for account in ("labowner", "member1"):
            assert health(account)["workers_live"] >= 1
