# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Docker form: the loopback stack, the account uid of the containers and
of the peer check, and an account made again with a new uid.

The plan is tests/remote/loopback/server.yaml: Account Isolation with the
accounts labowner and member1.
"""

import json
import os
import shutil
import stat
from pathlib import Path

import pytest

from .conftest import (
    REPO, SERVER_SRC, Submission, account_ids, containers, env_file, inspect,
    install, lock, request, reset_server, save, sh, socket_path, wait_health,
)

LOOPBACK = REPO / "tests" / "remote" / "loopback" / "server.yaml"
ACCOUNTS = ("labowner", "member1")


@pytest.fixture(scope="module")
def server():
    reset_server()
    Path("/etc/hfim").mkdir(parents=True, exist_ok=True)
    shutil.copy(LOOPBACK, "/etc/hfim/server.yaml")
    r = install("--docker", log="pj9-install.log")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    return r


def test_loopback_stack(server):
    rid = lock()["active"]
    assert inspect("fim-redis")["State"]["Running"]
    for account in ACCOUNTS:
        names = containers(account)
        assert set(names) == {"gateway", "worker"}
        assert all(inspect(n)["State"]["Running"] for n in names.values())
        st = os.stat(socket_path(account))
        uid, _gid = account_ids(account)
        assert stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o660
        rundir = os.stat(f"/run/fim-{account}")
        assert stat.S_IMODE(rundir.st_mode) == 0o700 and rundir.st_uid == uid
        wait_health(account, rid)
    # The loopback tests submit through it: a Submission through each account runs.
    subs = [Submission(a, f"sc26-{a}", jobs=1, seconds=1) for a in ACCOUNTS]
    for s in subs:
        (done,) = s.wait_done(1, seconds=180)
        assert done["release"] == rid
    # Redis refuses a command without a password.
    r = sh(["docker", "exec", "fim-redis", "redis-cli", "ping"], check=False)
    assert "NOAUTH" in (r.stdout + r.stderr), r.stdout + r.stderr


def test_one_command_makes_the_stack(server):
    lk = lock()
    assert Path("/etc/hfim/server.yaml").read_bytes() == LOOPBACK.read_bytes()
    assert lk["form"] == "docker" and sorted(lk["accounts"]) == list(ACCOUNTS)
    assert all(lk["accounts"][a]["state"] == "enabled" for a in ACCOUNTS)
    for step in ("plan", "redis", "account:labowner", "account:member1", "health"):
        assert step in lk["steps"], (step, lk["steps"])
    assert lk["healthy"] == lk["active"]
    assert "sshd" not in " ".join(lk["steps"])     # ssh_tunnel: false
    doctor = sh(["/sandbox/venv/bin/python3", "-c",
                 "import sys; from fim.provision.doctor import server_doctor; "
                 "sys.exit(0 if server_doctor() else 1)"], check=False)
    save("pj9-doctor.txt", doctor.stdout + doctor.stderr)
    assert doctor.returncode == 0, doctor.stdout
    # What the loopback tests build on: the stack, as it runs.
    rel = next(r for r in lk["releases"] if r["id"] == lk["active"])
    stack = {"release": lk["active"], "image": rel["image"], "image_id": rel["image_id"],
             "server_checkout": str(SERVER_SRC),
             "sockets": {a: socket_path(a) for a in ACCOUNTS},
             "projects": {a: containers(a) for a in ACCOUNTS},
             "compose_ps": sh("docker ps --format '{{.Names}} {{.Image}} {{.Status}}'").stdout}
    save("r2-stack.json", json.dumps(stack, indent=2))


def test_account_uid(server):
    labowner_uid, labowner_gid = account_ids("labowner")
    member1_uid, member1_gid = account_ids("member1")
    for account in ACCOUNTS:
        uid, gid = account_ids(account)
        assert env_file(account)["FIM_ACCOUNT_UID"] == str(uid)
        for name in containers(account).values():
            c = inspect(name)
            assert c["Config"]["User"] == f"{uid}:{gid}", c["Config"]["User"]
            status = sh(["docker", "exec", name, "cat", "/proc/1/status"]).stdout
            uids = next(l for l in status.splitlines() if l.startswith("Uid:")).split()[1:]
            assert set(uids) == {str(uid)}, uids
            # The image has no passwd entry for it: the check cannot use one.
            r = sh(["docker", "exec", name, "getent", "passwd", str(uid)], check=False)
            assert r.returncode != 0
    # The Gateway answers its own account.
    ok = request("labowner", "GET", "/v1/campaigns?user=labowner",
                 as_uid=labowner_uid, as_gid=labowner_gid)
    assert ok["status"] == 200, ok
    # The kernel stops member1 at the socket directory (0700) ...
    denied = request("labowner", "GET", "/healthz", as_uid=member1_uid, as_gid=member1_gid)
    assert denied["status"] is None and "Permission denied" in denied["error"], denied
    # ... and with the directory and socket opened up, the Gateway itself
    # refuses member1, by FIM_ACCOUNT_UID.
    sh("chmod 0755 /run/fim-labowner && chmod 0666 /run/fim-labowner/api.sock")
    try:
        refused = request("labowner", "GET", "/healthz", as_uid=member1_uid, as_gid=member1_gid)
        assert refused["status"] == 403, refused
        assert refused["json"]["code"] == "peer_refused"
        stranger = request("labowner", "GET", "/healthz", as_uid=4242, as_gid=4242)
        assert stranger["status"] == 403, stranger
    finally:
        sh("chmod 0700 /run/fim-labowner && chmod 0660 /run/fim-labowner/api.sock")
    save("inv27-peer.json", json.dumps({"own": ok, "member1": refused, "4242": stranger},
                                       indent=2))


def test_account_made_again_with_a_new_uid(server):
    rid = lock()["active"]
    old_uid, _ = account_ids("member1")
    new_uid = 1990
    assert old_uid != new_uid
    sh("userdel fim-member1")
    sh(f"useradd -r -u {new_uid} -d /srv/hfim/users/member1 -s /bin/bash fim-member1")
    # hfim doctor names the uid in the env file that differs from the account.
    doctor = sh(["/sandbox/venv/bin/python3", "-c",
                 "import sys; from fim.provision.doctor import server_doctor; "
                 "sys.exit(0 if server_doctor() else 1)"], check=False)
    save("sc25-doctor-before.txt", doctor.stdout)
    assert doctor.returncode == 1
    assert f"as uid {old_uid}, and fim-member1 has uid {new_uid}" in doctor.stdout
    assert "fix: hfim server install" in doctor.stdout
    # The next install writes the new uid and recreates the project.
    r = install(log="sc25-install.log")
    assert r.returncode == 0, r.stdout[-4000:]
    assert env_file("member1")["FIM_ACCOUNT_UID"] == str(new_uid)
    for name in containers("member1").values():
        assert inspect(name)["Config"]["User"].startswith(f"{new_uid}:")
    wait_health("member1", rid)
    # The data stayed, and belongs to the account as it is now.
    assert os.stat("/srv/hfim/users/member1/.fim-stage").st_uid == new_uid
    assert os.stat("/etc/hfim/member1.redis").st_uid == new_uid
    assert Path("/srv/hfim/users/member1/scripted/out/sc26-member1-0.json").is_file()
    (done,) = Submission("member1", "sc25", jobs=1, seconds=1).wait_done(1, seconds=180)
    assert done["release"] == rid
