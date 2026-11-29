# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Native form: update, Drain, Release Switch, Rollback, and repairs.

Two isolated accounts, labowner and member1, one worker each, no simulator. A
new Server Release is the same server checkout with another manifest
version (conftest.bumped_checkout): the checkout is SERVER_VERSION, 1.9.1 a good
update, 1.9.2 an update whose Gateway cannot start. The tests run in order
and share one Server.
"""

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from .conftest import (
    HFIM, SANDBOX_SRC, SERVER_SRC, account_ids, bumped_checkout, health, hfim, install,
    lock, request, save, sh, write_plan,
)
from .native_host import (
    NativeSubmission, RELEASE_PY, SERVER_VERSION, as_account, evidence_json, finish, gateway, journal,
    prepare_host, redis_cli, reset_native, unit_info, update_proc, wait_live, worker,
)

ACCOUNTS = ("labowner", "member1")
DOCTOR = ["/sandbox/venv/bin/python3", "-c",
          "import sys; from fim.provision.doctor import server_doctor; "
          "sys.exit(0 if server_doctor() else 1)"]
STATE = {}


def _plan():
    return {"version": 1, "form": "native",
            "access": {"accounts": True, "identity": True, "port": None},
            "accounts": {a: {"workers": 1} for a in ACCOUNTS}, "simulators": [],
            "machine_env": {}, "ssh_tunnel": False, "redis": {"url": None},
            "drain_minutes": 30}


def _venv(rid: str) -> str:
    return f"/opt/hfim/releases/{rid}/venv"


def _started(units):
    return {u: unit_info(u).get("ExecMainStartTimestampMonotonic") for u in units}


@pytest.fixture(scope="module")
def server():
    reset_native()
    prepare_host()
    write_plan(_plan())
    r = install("--native", log="update-install.log")
    assert r.returncode == 0, r.stdout[-5000:] + r.stderr[-2000:]
    STATE["A"] = lock()["active"]
    for a in ACCOUNTS:
        wait_live(a, STATE["A"])
    STATE["B_checkout"] = bumped_checkout("1.9.1")
    broken = bumped_checkout("1.9.2")
    # The Gateway of 1.9.2 dies at start; `import hfim_server` (the staging
    # check) still works, so only the Health Check can find it.
    (broken / "hfim_server" / "api" / "__main__.py").write_text(
        "raise SystemExit('broken release: the Gateway cannot start')\n")
    STATE["C_checkout"] = broken
    return r


class _LinkWatch(threading.Thread):
    """Reads /opt/hfim/.venv as fast as it can during an update."""

    def __init__(self):
        super().__init__(daemon=True)
        self.targets, self.errors, self.reads = set(), [], 0
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            try:
                self.targets.add(os.readlink("/opt/hfim/.venv"))
            except OSError as exc:
                self.errors.append(repr(exc))
            self.reads += 1


@pytest.fixture(scope="module")
def pj4(server):
    """The update to 1.9.1 under a running Submission, with a Member trying
    the Old Entry Point and the Gateway while the account is drained."""
    s = NativeSubmission("labowner", "pj4", jobs=1, seconds=40)
    s.wait_running()
    watch = _LinkWatch()
    watch.start()
    t0 = time.time()
    proc = update_proc(STATE["B_checkout"])
    deadline = time.time() + 2400
    while time.time() < deadline and not Path("/etc/hfim/drain/labowner").exists():
        time.sleep(0.5)
    assert Path("/etc/hfim/drain/labowner").exists(), "the update never drained"
    uid, gid = account_ids("labowner")
    busy = request("labowner", "POST", "/v1/campaigns", body={"config_path": "/x.yaml"},
                   as_uid=uid, as_gid=gid)
    out = finish(proc, "pj4-update.log")
    watch.stop.set()
    watch.join()
    STATE["B"] = lock()["active"]
    return {"out": out, "code": proc.returncode, "busy": busy,
            "jobs": s.wait_done(1, seconds=60), "watch": watch, "seconds": time.time() - t0}


def test_update_to_a_new_release(pj4):
    out, A, B = pj4["out"], STATE["A"], STATE["B"]
    assert pj4["code"] == 0, out[-4000:]
    assert B != A and "+server-1.9.1+" in B
    assert f"staged Server Release {B}" in out
    assert "draining labowner, member1" in out and "labowner is Idle" in out
    assert out.index("labowner is Idle") < out.index(f"Release Switch: {A} -> {B}")
    assert f"labowner: healthy on {B}" in out and f"member1: healthy on {B}" in out
    assert "Members: run `hfim update v" in out
    assert pj4["busy"]["status"] == 503 and "server_draining" in pj4["busy"]["body"]
    # The Submission ran wholly on the old release, before the switch.
    assert pj4["jobs"][0]["prefix"] == _venv(A) and pj4["jobs"][0]["server"] == SERVER_VERSION
    lk = lock()
    assert lk["active"] == B and lk["previous"] == A
    for a in ACCOUNTS:
        h = health(a)
        # bumped_checkout changes the manifest version only, so the package
        # metadata still says SERVER_VERSION; the Release Id names the manifest's.
        assert h["release"] == B and h["versions"]["core"] == pj4["jobs"][0]["core"]
    assert not any(Path("/etc/hfim/drain").glob("*"))
    evidence_json("pj4-state.json", {"lock": lk, "busy": pj4["busy"], "jobs": pj4["jobs"]})


def test_switch_is_one_rename_of_the_link(pj4):
    w = pj4["watch"]
    A, B = STATE["A"], STATE["B"]
    assert w.reads > 1000, w.reads
    assert w.errors == [], w.errors[:5]             # never absent, never half-made
    assert w.targets == {_venv(A), _venv(B)}, w.targets
    assert os.readlink("/opt/hfim/.venv") == _venv(B)
    assert Path(_venv(A), "bin", "python3").exists()  # the old release stays
    evidence_json("inv10-link.json", {"reads": w.reads, "targets": sorted(w.targets),
                                      "errors": w.errors})


@pytest.fixture(scope="module")
def broken(pj4):
    """The update to 1.9.2, whose Gateway cannot start."""
    B = STATE["B"]
    units = [gateway(a) for a in ACCOUNTS] + [worker(a) for a in ACCOUNTS]
    before = _started(units)
    t0 = time.time()
    proc = update_proc(STATE["C_checkout"])
    out = finish(proc, "sc11-update.log")
    took = time.time() - t0
    STATE["C"] = next(r["id"] for r in lock()["releases"] if "+server-1.9.2+" in r["id"])
    health_after = {a: wait_live(a, B) for a in ACCOUNTS}
    return {"out": out, "code": proc.returncode, "before": before, "after": _started(units),
            "seconds": took, "health": health_after,
            "journal": journal(gateway("labowner"), 60)}


def test_failed_health_check_rolls_back(broken):
    out, B, C = broken["out"], STATE["B"], STATE["C"]
    assert broken["code"] == 4, out[-4000:]
    assert f"Release Switch: {B} -> {C}" in out
    assert "Health Check failed for labowner" in out
    assert f"Rollback: {C} -> {B}" in out
    assert "the Health Check failed for account labowner" in out   # the first failed account
    assert "journalctl -u fim-gateway@labowner.service" in out
    for a in ACCOUNTS:
        assert broken["health"][a]["release"] == B
    lk = lock()
    assert lk["active"] == B
    assert next(r for r in lk["releases"] if r["id"] == C)["state"] == "broken"
    assert os.readlink("/opt/hfim/.venv") == _venv(B)
    assert "broken release" in broken["journal"]
    evidence_json("sc11-state.json", {"lock": lk, "health": broken["health"]})


def test_rollback_restarts_each_account_in_time(broken):
    out = broken["out"]
    # Every unit of every account started again (onto C, then back onto B).
    for unit, t in broken["before"].items():
        assert broken["after"][unit] != t, unit
    # The check gives each Gateway 60 s: the failure is found in that window,
    # and the whole update with its Rollback stays well inside a few minutes.
    switch_at = out.index("Release Switch:")
    assert out.index("Health Check failed for labowner") > switch_at
    assert broken["seconds"] < 600, broken["seconds"]
    assert "labowner: healthy on" in out[out.index("Rollback:"):]
    assert "member1: healthy on" in out[out.index("Rollback:"):]


def test_rollback_by_hand_reuses_the_release(broken):
    A, B = STATE["A"], STATE["B"]
    # hfim-server back to the checkout version: `hfim server update` with no
    # network at all, because the release of that pair is staged.
    proc = subprocess.Popen(["unshare", "-n", HFIM, "server", "update", str(SERVER_SRC),
                             "--no-update"], cwd=str(SANDBOX_SRC), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    out = finish(proc, "pj5-update.log")
    assert proc.returncode == 0, out[-4000:]
    assert f"reused Server Release {A}" in out
    assert f"Release Switch: {B} -> {A}" in out
    for a in ACCOUNTS:
        h = wait_live(a, A)
        assert h["versions"]["server"] == SERVER_VERSION
    assert lock()["active"] == A and os.readlink("/opt/hfim/.venv") == _venv(A)


def test_staged_release_never_changes(broken):
    A = lock()["active"]
    target = Path(_venv(A)).glob("lib/python3*/site-packages/hfim_server/api/__init__.py")
    target = next(iter(target))
    original = target.read_bytes()
    clean = sh(DOCTOR, check=False)
    assert clean.returncode == 0, clean.stdout
    target.write_bytes(original + b"\n# changed after staging\n")
    try:
        doctor = sh(DOCTOR, check=False)
    finally:
        target.write_bytes(original)
    save("inv9-doctor.txt", doctor.stdout)
    assert doctor.returncode == 1
    assert f"the staged release {A} changed after staging" in doctor.stdout
    assert "fix: hfim server update" in doctor.stdout
    # Bytecode written by an import is not a change of the release.
    sh([RELEASE_PY, "-c", "import fim, hfim_server, hfim_server.api"])
    assert sh(DOCTOR, check=False).returncode == 0


def test_redis_recreated_without_its_aclfile(broken):
    A = lock()["active"]
    seed = sh([RELEASE_PY, "-P", "-m", "hfim_server.redis_acl", "seed",
               "/etc/hfim/redis.pass"]).stdout
    # The administrator recreates Redis, and the account users are lost.
    sh("docker rm -f fim-redis")
    Path("/var/lib/hfim/redis/users.acl").write_text(seed)
    sh("rm -f /var/lib/hfim/redis/appendonly* ; rm -rf /var/lib/hfim/redis/appendonlydir")
    sh("docker run -d --name fim-redis --restart unless-stopped --network host "
       "-v /var/lib/hfim/redis:/data -v /etc/hfim/redis:/etc/redis:ro redis:7 "
       "redis-server /etc/redis/redis.conf")
    time.sleep(3)
    own = Path("/etc/hfim/labowner.redis").read_text().strip()
    assert "WRONGPASS" in redis_cli(user="fim-labowner", password=own)
    doctor = sh(DOCTOR, check=False)
    save("sc16-doctor.txt", doctor.stdout)
    assert doctor.returncode == 1
    for a in ACCOUNTS:
        assert f"account {a}: Redis refuses its user fim-{a}" in doctor.stdout, doctor.stdout
    assert "fix: hfim server install" in doctor.stdout
    r = install(log="sc16-install.log")
    assert r.returncode == 0, r.stdout[-4000:]
    for a in ACCOUNTS:
        pw = Path(f"/etc/hfim/{a}.redis").read_text().strip()
        assert redis_cli(user=f"fim-{a}", password=pw) == "PONG"
        wait_live(a, A)
    assert "NOAUTH" in redis_cli()
    assert sh(DOCTOR, check=False).returncode == 0


def test_feeder_venv_made_again(broken):
    venv = Path("/srv/hfim/users/member1/.venv")
    # The Member installed a package of its own; the venv then loses its interpreter.
    as_account("member1", [str(venv / "bin" / "pip"), "install", "-q", "six"], timeout=600)
    held = sh([str(venv / "bin" / "python3"), "-c", "import six, numpy; print('ok')"]).stdout
    assert "ok" in held
    for name in ("python", "python3"):
        p = venv / "bin" / name
        p.unlink()
        p.symlink_to("/usr/bin/python3.gone")
    doctor = sh(DOCTOR, check=False)
    save("inv33-doctor.txt", doctor.stdout)
    assert doctor.returncode == 1
    assert "account member1: the Feeder Venv interpreter" in doctor.stdout
    assert "does not run" in doctor.stdout and "fix: hfim server install" in doctor.stdout
    r = install(log="inv33-install.log")
    assert r.returncode == 0, r.stdout[-4000:]
    again = sh([str(venv / "bin" / "python3"), "-c",
                "import six, numpy, pybullet, serial, yaml; print('ok')"], check=False)
    assert "ok" in again.stdout, again.stdout + again.stderr
    assert list(venv.parent.glob(".venv.broken-*")), "the old venv was not kept aside"
    assert sh(DOCTOR, check=False).returncode == 0
