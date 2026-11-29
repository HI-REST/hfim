# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Docker form: Drain and Release Switch under a running Submission.

The Drain time limit, one Core Identity per Submission, the previous Server
Image staying, and --force. The Submissions are scripted Jobs
on the account's real queue (conftest.Submission): each records the release,
hfim and hfim-server it ran with. A new Server Release is the same
server checkout with another manifest version (conftest.bumped_checkout),
so each update builds a new Server Image on the cached simulator layer.

The tests of this module run in order and share one Server.
"""

import json
import subprocess
import time
from pathlib import Path

import pytest

from .conftest import (
    HFIM, SANDBOX_SRC, SERVER_SRC, Submission, bumped_checkout, env_file, health,
    hfim, lock, request, reset_server, save, sh, wait_health, write_plan,
)

ACCOUNT = "ana"
STATE = {}


def _plan(drain_minutes: int):
    return {"version": 1, "form": "docker",
            "access": {"accounts": True, "identity": True, "port": None},
            "accounts": {ACCOUNT: {"workers": 1}}, "simulators": ["hfim-sim-qemu"],
            "machine_env": {}, "ssh_tunnel": False, "redis": {"url": None},
            "drain_minutes": drain_minutes}


@pytest.fixture(scope="module")
def server():
    reset_server()
    write_plan(_plan(30))
    r = hfim("server", "install", str(SERVER_SRC), "--no-update", "--docker",
             log="update-install.log")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    STATE["A"] = lock()["active"]
    STATE["B_checkout"] = bumped_checkout("1.2.1")
    STATE["C_checkout"] = bumped_checkout("1.2.2")
    STATE["B_staged"] = _stage(STATE["B_checkout"])
    STATE["C_staged"] = _stage(STATE["C_checkout"])
    return r


def _update(checkout: Path, *flags: str) -> subprocess.Popen:
    return subprocess.Popen([HFIM, "server", "update", str(checkout), "--no-update", *flags],
                            cwd=str(SANDBOX_SRC), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def _finish(proc: subprocess.Popen, log: str, timeout: float = 3600) -> str:
    out, _ = proc.communicate(timeout=timeout)
    save(log, f"exit {proc.returncode}\n{out}")
    return out


_STAGE = """
import argparse, sys
from fim.provision.commands import build_server
from fim.provision.lock import load_lock, save_lock
from fim.provision.plan import PLAN_PATH, load_plan
from fim.provision.release import ReleaseStager, select_release
args = argparse.Namespace(path=sys.argv[1], no_update=True, dry_run=False, force=False,
                          form=None)
srv = build_server(args)
plan = load_plan(srv.privilege.path(PLAN_PATH))
srv.form.use_plan(plan)
sel = select_release(srv.core_version, srv.package, plan.form, None, None,
                     srv.core_identity, srv.core_source)
lock = load_lock(srv.privilege)
entry = ReleaseStager(srv.privilege, srv.form).stage(sel, srv.package, lock)
save_lock(srv.privilege, lock)
print(entry["id"], entry["state"])
"""


def _stage(checkout: Path) -> str:
    """Stage the release of `checkout` before the timed part of a test, so the
    test measures the Drain and not the image build. It is the stager of
    `hfim server update`; the update then reuses the staged release."""
    r = sh(["/sandbox/venv/bin/python3", "-c", _STAGE, str(checkout)],
           cwd=str(SANDBOX_SRC), timeout=5400)
    save(f"stage-{checkout.name}.log", r.stdout + r.stderr)
    return r.stdout.strip().splitlines()[-1].split()[0]   # after any log line


def test_drain_time_limit(server):
    write_plan(_plan(1))
    sub = Submission(ACCOUNT, "sc9", jobs=1, seconds=110)
    sub.wait_running()
    proc = _update(STATE["B_checkout"])
    # While the update waits, the Gateway refuses new Submissions.
    deadline = time.time() + 900
    refused = None
    while time.time() < deadline and proc.poll() is None:
        if Path(f"/etc/hfim/drain/{ACCOUNT}").exists():
            refused = request(ACCOUNT, "POST", "/v1/campaigns",
                              {"config_path": "/nonexistent.yaml"})
            break
        time.sleep(1)
    out = _finish(proc, "sc9-update.log")
    assert refused and refused["status"] == 503, refused
    assert refused["json"]["code"] == "server_draining"
    assert proc.returncode == 5, out
    assert "drain time limit (1 min)" in out
    assert not Path(f"/etc/hfim/drain/{ACCOUNT}").exists()
    assert lock()["active"] == STATE["A"]
    h = health(ACCOUNT)
    assert h["release"] == STATE["A"] and h["running"] == 1, h
    (done,) = sub.wait_done(1, seconds=300)
    assert done["release"] == STATE["A"]
    write_plan(_plan(30))


def test_one_core_identity_per_submission(server):
    sub = Submission(ACCOUNT, "inv12", jobs=3, seconds=15)
    sub.wait_running()
    proc = _update(STATE["B_checkout"])
    out = _finish(proc, "inv12-update.log")
    assert proc.returncode == 0, out
    done = sub.wait_done(3, seconds=60)
    assert {d["release"] for d in done} == {STATE["A"]}
    assert len({(d["core"], d["server"]) for d in done}) == 1
    STATE["B"] = lock()["active"]
    assert STATE["B"] != STATE["A"] and "+server-1.2.1+" in STATE["B"]
    assert STATE["B"] == STATE["B_staged"]      # the staged release, reused
    assert f"{ACCOUNT} is Idle" in out[:out.index("Release Switch")]
    h = wait_health(ACCOUNT, STATE["B"])
    after = Submission(ACCOUNT, "inv12-after", jobs=1, seconds=1).wait_done(1, 180)
    assert after[0]["release"] == STATE["B"]
    save("inv12-jobs.json", json.dumps({"before": done, "after": after, "health": h},
                                       indent=2))


def test_old_image_stays(server):
    lk = lock()
    images = {r["id"]: r["image"] for r in lk["releases"]}
    assert lk["previous"] == STATE["A"]
    old, new = images[STATE["A"]], images[STATE["B"]]
    assert sh(["docker", "image", "inspect", old], check=False).returncode == 0
    assert sh(["docker", "image", "inspect", new], check=False).returncode == 0
    assert env_file(ACCOUNT)["FIM_IMAGE"] == new
    assert Path("/etc/hfim/provision/account.env").read_text().count(f"FIM_IMAGE={new}") == 1
    save("inv10-images.txt", sh("docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}'")
         .stdout)


def test_update_with_force(server):
    sub = Submission(ACCOUNT, "sc10", jobs=3, seconds=40)
    sub.wait_running()
    proc = _update(STATE["C_checkout"], "--force")
    out = _finish(proc, "sc10-update.log")
    assert proc.returncode == 0, out
    for cid in sub.cids:
        assert f"cancelled Submission {cid} (account {ACCOUNT})" in out, out
    assert out.index("cancelled Submission") < out.index("Release Switch")
    C = lock()["active"]
    assert "+server-1.2.2+" in C and C == STATE["C_staged"]
    wait_health(ACCOUNT, C)
    time.sleep(5)
    ran = sub.results()
    # The Job that was running ended on its release; the others never started.
    assert len(ran) == 1 and ran[0]["release"] == STATE["B"], ran
    ledger = sh(["docker", "exec", f"fim-{ACCOUNT}-gateway-1", "python3", "-P", "-c",
                 "import json; from hfim_server.api.db import Ledger; l = Ledger.from_env(); "
                 f"print(json.dumps([l.get_campaign(c, '{ACCOUNT}')['status'] "
                 f"for c in {sub.cids!r}]))"]).stdout
    statuses = json.loads(ledger)
    assert statuses.count("cancelled") == 2, statuses
    assert health(ACCOUNT)["active"] == []
