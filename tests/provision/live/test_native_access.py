# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Native form: the Access Policy and the accounts.

The Admin Account is `labowner` (SUDO_USER=labowner). `member1` is a Member whose
public key is in the plan; `bob` is a local login outside fim-users. The plan
installs no simulator (the native QEMU build is proven by test_native_install)
and declares one Machine Toolchain, so the Machine Environment block is
non-trivial. The tests run in order on one Server and walk the Access Policy
combinations as an Admin Account would: edit the plan, run the install again.
"""

import json
import os
import stat
import subprocess
import time
from pathlib import Path

import pytest

from .conftest import (
    HFIM, SANDBOX_SRC, SERVER_SRC, account_ids, env_file, health, install, lock, plan,
    request, save, sh, socket_path, write_plan,
)
from .native_host import (
    NativeSubmission, as_login, evidence_json, gateway, login, mark_fetched, prepare_host,
    reset_native, tree_state, unfetched_result, unit_info, wait_live, worker,
)

ADMIN = {"SUDO_USER": "labowner"}
TOOL = "/opt/sp3-toolchain"
STATE = {}


def _plan(accounts: bool, identity: bool, port=None, members=("labowner", "member1"),
          drain_minutes: int = 30):
    acc = {"labowner": {"workers": 1}}
    if "member1" in members:
        acc["member1"] = {"workers": 1, "ssh_key": "/etc/hfim/keys/member1.pub"}
    if "carl" in members:
        acc["carl"] = {"workers": 1}
    return {"version": 1, "form": "native",
            "access": {"accounts": accounts, "identity": identity, "port": port},
            "accounts": acc, "simulators": [], "machine_env": {"SP3_TOOLCHAIN": TOOL},
            "ssh_tunnel": True, "redis": {"url": None}, "drain_minutes": drain_minutes}


def _install(log, *flags):
    r = install(*flags, env=ADMIN, log=log)
    return r


@pytest.fixture(scope="module")
def server():
    reset_native()
    prepare_host()
    Path(TOOL).mkdir(parents=True, exist_ok=True)
    for name in ("labowner", "member1", "bob"):
        STATE[name] = login(name)
    Path("/etc/hfim/keys").mkdir(parents=True, exist_ok=True)
    Path("/etc/hfim/keys/member1.pub").write_text(Path("/home/member1/.ssh/id_ed25519.pub").read_text())
    write_plan(_plan(True, True))
    r = _install("sc3-install.log", "--native")
    assert r.returncode == 0, r.stdout[-5000:] + r.stderr[-2000:]
    rid = lock()["active"]
    STATE["rid"] = rid
    for a in ("labowner", "member1"):
        wait_live(a, rid)
    # Results in each User Base, to prove later that nothing moved.
    for a in ("labowner", "member1"):
        NativeSubmission(a, "seed", jobs=1, seconds=1).wait_done(1, seconds=300)
    STATE["trees"] = {a: tree_state(f"/srv/hfim/users/{a}") for a in ("labowner", "member1")}
    return r


def _peer(account, uid, gid, groups="--clear-groups", caps=False):
    """A request on the account's socket as another uid, optionally with
    CAP_DAC_OVERRIDE, which passes the kernel's file checks: what is left is
    the Gateway's own peer check."""
    if not caps:
        return request(account, "GET", "/healthz", as_uid=uid, as_gid=gid, groups=groups)
    from .conftest import _CAMPAIGN_REPO
    argv = ["setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups",
            "--inh-caps=+dac_override", "--ambient-caps=+dac_override",
            "python3", "-c", _CAMPAIGN_REPO, socket_path(account), "GET", "/healthz"]
    r = sh(argv, check=False)
    if r.returncode != 0:
        return {"status": None, "error": (r.stderr or r.stdout)[-300:]}
    out = json.loads(r.stdout)
    try:
        out["json"] = json.loads(out["body"])
    except ValueError:
        out["json"] = None
    return out


def test_account_isolation_lab_shape(server):
    rid = STATE["rid"]
    units = sh("systemctl list-units --plain --no-legend 'fim-*@*' | awk '{print $1}'").stdout.split()
    assert sorted(units) == sorted([gateway("labowner"), worker("labowner"),
                                    gateway("member1"), worker("member1")]), units
    for a in ("labowner", "member1"):
        uid, gid = account_ids(a)
        d = os.stat(f"/run/fim-{a}")
        s = os.stat(socket_path(a))
        assert stat.S_IMODE(d.st_mode) == 0o700 and d.st_uid == uid
        assert stat.S_IMODE(s.st_mode) == 0o660 and s.st_uid == uid
        assert not Path(f"/etc/systemd/system/fim-gateway@{a}.service.d/50-access.conf").exists()
        assert env_file(a)["FIM_PEER_CHECK"] == "uid" and env_file(a)["FIM_ACCOUNT_UID"] == str(uid)
    luid, lgid = account_ids("member1")
    denied = request("labowner", "GET", "/healthz", as_uid=luid, as_gid=lgid)
    assert denied["status"] is None and "Permission denied" in denied["error"], denied
    euid, egid = account_ids("labowner")
    own = request("labowner", "GET", "/healthz", as_uid=euid, as_gid=egid)
    assert own["status"] == 200 and own["json"]["release"] == rid
    evidence_json("sc3-sockets.json", {"own": own, "member1_on_labowner": denied})


def test_machine_environment_block_is_the_same(server):
    blocks = {}
    for a in ("labowner", "member1"):
        text = Path(f"/etc/hfim/{a}.env").read_text()
        head = "# From hfim server install"
        assert head in text, text
        blocks[a] = text[text.index(head):].split("\n", 1)[1]
        env = env_file(a)
        assert env["SP3_TOOLCHAIN"] == TOOL and env["HFIM_HOME"] == "/opt/hfim/home"
        assert env["HFIM_RUNTIME"] == "native"
    assert blocks["labowner"] == blocks["member1"], blocks
    # The units see it: the Gateway reports the Machine Environment it runs with.
    pid = unit_info(gateway("member1"))["MainPID"]
    environ = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    assert f"SP3_TOOLCHAIN={TOOL}".encode() in environ
    save("inv24-block.txt", blocks["labowner"])


def test_own_redis_user_or_no_start(server):
    # Every enabled account has its own Redis user and password file.
    for a in ("labowner", "member1"):
        env = env_file(a)
        uid, _ = account_ids(a)
        assert env["FIM_REDIS_USERNAME"] == f"fim-{a}"
        assert env["FIM_REDIS_PASSWORD_FILE"] == f"/etc/hfim/{a}.redis"
        st = os.stat(f"/etc/hfim/{a}.redis")
        assert stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == uid
        assert "redis.pass" not in Path(f"/etc/hfim/{a}.env").read_text()
    # The fleet script refuses an account without one: the shared password is gone.
    sh("useradd -r -m -d /srv/hfim/users/dave -s /bin/bash fim-dave")
    script = SERVER_SRC / "deploy" / "systemd" / "fim-fleet-enable.sh"
    r = sh([str(script), "dave", "1"], check=False)
    assert r.returncode == 1 and "shared password is never used" in r.stderr, r.stdout + r.stderr
    assert not Path("/etc/hfim/dave.env").exists()
    assert unit_info(gateway("dave")).get("ActiveState") != "active"
    sh("userdel -r fim-dave", check=False)
    # hfim does not start an account whose Redis user cannot be made.
    secret = Path("/etc/hfim/redis.pass")
    good = secret.read_text()
    secret.write_text("not-the-admin-password\n")
    try:
        write_plan(_plan(True, True, members=("labowner", "member1", "carl")))
        r = _install("inv18-install.log")
        assert r.returncode == 1, r.stdout[-3000:]
        assert "carl" in r.stdout and "refused" in r.stdout, r.stdout[-3000:]
    finally:
        secret.write_text(good)
    assert unit_info(gateway("carl")).get("ActiveState") != "active"
    assert unit_info(worker("carl")).get("ActiveState") != "active"
    assert not Path("/etc/hfim/carl.redis").exists()
    assert (lock()["accounts"].get("carl") or {}).get("state") != "enabled"
    write_plan(_plan(True, True))
    r = _install("inv18-restore.log")
    assert r.returncode == 0, r.stdout[-3000:]


def test_isolated_to_shared(server):
    rid = STATE["rid"]
    s = NativeSubmission("member1", "sc7", jobs=1, seconds=25)
    s.wait_running()
    write_plan(_plan(False, True, members=("labowner",)))
    r = _install("sc7-install.log")
    assert r.returncode == 0, r.stdout[-4000:]
    assert "draining" in r.stdout and "member1 is Idle" in r.stdout, r.stdout
    done = s.results()
    assert done, "the running Job of member1 was not let finish before its fleet stopped"
    for u in (gateway("member1"), worker("member1")):
        assert unit_info(u)["ActiveState"] != "active"
    assert not Path(socket_path("member1")).exists()
    assert "disabled member1" in r.stdout
    # The Default Account socket is open to fim-users again.
    d = os.stat("/run/fim-labowner")
    assert stat.S_IMODE(d.st_mode) == 0o750
    assert Path("/etc/systemd/system/fim-gateway@labowner.service.d/50-access.conf").is_file()
    # member1's ssh-tunnel route is refused now (its socket is gone).
    member1 = STATE["member1"]
    add = as_login("member1", f"{HFIM} remote add lab --transport ssh-tunnel "
                   f"--set ssh=fim-member1@127.0.0.1 --set socket={socket_path('member1')} "
                   f"--set 'options=[\"-i\",\"{member1['key']}\"]' --credential peer", timeout=120)
    save("sc7-remote-add.log", add.stdout + add.stderr)
    # ssh logs in, but the forwarded socket does not exist any more.
    assert add.returncode != 0, add.stdout
    assert "route      FAIL" in add.stdout or "/v1/info   FAIL" in add.stdout, add.stdout
    assert "Host key verification failed" not in add.stdout + add.stderr
    assert "Permission denied" not in add.stdout + add.stderr      # the login itself works
    wait_live("labowner", rid)


def test_disabled_account_keeps_its_data(server):
    assert sh(["id", "fim-member1"]).returncode == 0
    base = Path("/srv/hfim/users/member1")
    for rel in (".fim-stage/fim.db", ".fim_user.json", ".venv/bin/python3",
                ".ssh/authorized_keys"):
        assert (base / rel).exists(), rel
    assert any((base / "scripted-seed" / "out").iterdir())
    assert Path("/srv/hfim/keys/member1").is_dir()
    assert not Path("/etc/hfim/member1.redis").exists()       # its Redis user went
    assert not Path("/etc/hfim/member1.env").exists()         # the fleet env went (--purge)
    before = STATE["trees"]["member1"]
    now = tree_state(str(base))
    missing = [p for p in before if p not in now]
    assert missing == [], missing
    assert (lock()["accounts"]["member1"]["state"]) == "disabled"


def test_shared_to_isolated_with_a_running_submission(server):
    rid = STATE["rid"]
    # member1 ran in the Default Account once; its results there were not fetched.
    held = unfetched_result("labowner", "member1", "sub-member1-sc6", "camp-member1-sc6")
    assert "camp-member1-sc6" in held
    s = NativeSubmission("labowner", "sc6", jobs=2, seconds=30)
    s.wait_running()
    write_plan(_plan(True, True))
    refused = _install("sc6-install-refused.log")
    assert refused.returncode == 1, refused.stdout
    assert "camp-member1-sc6 (account labowner)" in refused.stdout, refused.stdout
    assert "--force" in refused.stdout
    assert not Path(socket_path("member1")).exists()      # nothing changed
    assert not Path("/etc/hfim/drain/labowner").exists()
    # member1 fetches them; the install then drains, waits for Idle, and changes.
    mark_fetched("labowner", "camp-member1-sc6")
    proc = subprocess.Popen([HFIM, "server", "install", str(SERVER_SRC), "--no-update"],
                            cwd=str(SANDBOX_SRC), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, env=dict(os.environ, **ADMIN))
    deadline = time.time() + 60
    while time.time() < deadline and not Path("/etc/hfim/drain/labowner").exists():
        time.sleep(0.5)
    assert Path("/etc/hfim/drain/labowner").exists()
    euid, egid = account_ids("labowner")
    busy = request("labowner", "POST", "/v1/campaigns", body={"config_path": "/x.yaml"},
                   as_uid=euid, as_gid=egid)
    out, _ = proc.communicate(timeout=1800)
    save("sc6-install.log", f"exit {proc.returncode}\n{out}")
    assert proc.returncode == 0, out[-4000:]
    assert busy["status"] == 503 and "server_draining" in busy["body"], busy
    assert out.index("labowner is Idle") < out.index("apply the account member1")
    done = s.wait_done(2, seconds=60)
    assert len(done) == 2
    wait_live("labowner", rid)
    wait_live("member1", rid)
    assert not Path("/etc/hfim/drain/labowner").exists()
    evidence_json("sc6-state.json", {"busy": busy, "jobs": done})


def test_member_with_account_isolation(server):
    rid = STATE["rid"]
    for a in ("labowner", "member1"):
        assert stat.S_IMODE(os.stat(f"/run/fim-{a}").st_mode) == 0o700
    # The Member's own public key, no key pair made on the Server.
    keys = Path("/srv/hfim/keys/member1")
    assert not (keys / "id_ed25519").exists(), list(keys.iterdir())
    line = Path("/srv/hfim/users/member1/.ssh/authorized_keys").read_text().strip().splitlines()[-1]
    pub = Path("/home/member1/.ssh/id_ed25519.pub").read_text().split()[1]
    assert pub in line
    assert line.startswith("no-agent-forwarding,no-X11-forwarding,no-user-rc ")
    assert "no-port-forwarding" not in line and "permitopen" not in line
    # member1 on a laptop: an ssh-tunnel entry as fim-member1, the peer Credential.
    member1 = STATE["member1"]
    add = as_login("member1", f"{HFIM} remote add lab --transport ssh-tunnel "
                   f"--set ssh=fim-member1@127.0.0.1 --set socket={socket_path('member1')} "
                   f"--set 'options=[\"-i\",\"{member1['key']}\"]' --credential peer", timeout=120)
    save("pj3-remote-add.log", add.stdout + add.stderr)
    assert add.returncode == 0, add.stdout + add.stderr
    assert "route      ok" in add.stdout and "workers    ok" in add.stdout
    assert health("member1")["release"] == rid


def test_isolation_changes_move_nothing(server):
    for a in ("labowner", "member1"):
        before = STATE["trees"][a]
        now = tree_state(f"/srv/hfim/users/{a}")
        moved = [p for p, (ino, _size) in before.items() if p not in now or now[p][0] != ino]
        assert moved == [], (a, moved)
    evidence_json("inv36-trees.json", {a: len(STATE["trees"][a]) for a in STATE["trees"]})


def test_trusted_lab(server):
    rid = STATE["rid"]
    write_plan(_plan(False, False, members=("labowner",)))
    r = _install("sc2-install.log")
    assert r.returncode == 0, r.stdout[-4000:]
    d = os.stat("/run/fim-labowner")
    s = os.stat(socket_path("labowner"))
    assert stat.S_IMODE(d.st_mode) == 0o755 and stat.S_IMODE(s.st_mode) == 0o666
    bob = STATE["bob"]
    assert "fim-users" not in sh(["id", "-nG", "bob"]).stdout.split()
    add = as_login("bob", f"{HFIM} remote add lab --transport ssh-tunnel "
                   f"--set ssh=bob@127.0.0.1 --set socket={socket_path('labowner')} "
                   f"--credential none", timeout=120)
    save("sc2-remote-add.log", add.stdout + add.stderr)
    assert add.returncode == 0, add.stdout + add.stderr
    assert "route      ok" in add.stdout and "workers    ok" in add.stdout
    direct = request("labowner", "GET", "/v1/info", as_uid=bob["uid"], as_gid=bob["gid"])
    assert direct["status"] == 200 and direct["json"]["access"]["identity"] is False
    wait_live("labowner", rid)


def _endpoint(path: str, token=None):
    hdr = f"-H 'Authorization: Bearer {token}' " if token else ""
    r = sh(f"curl -s -o /dev/stdout -w '\\n%{{http_code}}' {hdr}http://127.0.0.1:8443{path}",
           check=False)
    body, _, code = r.stdout.rpartition("\n")
    return int(code or 0), body


def _wait_endpoint(seconds=60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _endpoint("/v1/info")[0] in (200, 401):
            return
        time.sleep(1)
    raise AssertionError(sh("journalctl -u fim-public_endpoint.service -n 30 --no-pager",
                            check=False).stdout)


def test_peer_check_for_every_combination(server):
    stranger = (4242, 4242)
    e = STATE["labowner"]
    seen = {}

    def apply(name, accounts, identity, port=None):
        write_plan(_plan(accounts, identity, port, members=("labowner",)))
        r = _install(f"inv6-{name}.log")
        assert r.returncode == 0, (name, r.stdout[-3000:])
        wait_live("labowner", STATE["rid"])
        if port:
            _wait_endpoint()

    # Trusted lab (now): any local uid.
    seen["trusted lab"] = _peer("labowner", *stranger)
    assert seen["trusted lab"]["status"] == 200, seen
    # Single user: a uid in fim-users, nobody else.
    apply("single", False, True)
    seen["single/member"] = _peer("labowner", e["uid"], e["gid"], groups="--init-groups")
    seen["single/stranger"] = _peer("labowner", *stranger)
    assert seen["single/member"]["status"] == 200
    assert seen["single/stranger"]["status"] is None and "Permission denied" in seen["single/stranger"]["error"]
    # Account isolation: the account uid; the Gateway itself refuses others.
    apply("isolation", True, True)
    uid, gid = account_ids("labowner")
    seen["iso/account"] = _peer("labowner", uid, gid)
    seen["iso/member"] = _peer("labowner", e["uid"], e["gid"], groups="--init-groups")
    seen["iso/stranger+dac"] = _peer("labowner", *stranger, caps=True)
    assert seen["iso/account"]["status"] == 200
    assert seen["iso/member"]["status"] is None
    assert seen["iso/stranger+dac"]["status"] == 403 \
        and seen["iso/stranger+dac"]["json"]["code"] == "peer_refused", seen
    # Token on a port, isolated: the Public Endpoint, with an Access Token only.
    apply("port-isolated", True, True, "127.0.0.1:8443")
    assert unit_info("fim-public_endpoint.service")["ActiveState"] == "active"
    token = sh(["/opt/hfim/.venv/bin/hfim-server", "token", "issue", "labowner"],
               env={"FIM_ENDPOINT_TOKENS": "/etc/hfim/endpoint/tokens.json"}).stdout.strip()
    seen["port-iso/no-token"] = _endpoint("/v1/info")
    seen["port-iso/token"] = _endpoint("/v1/info", token)
    assert seen["port-iso/no-token"][0] == 401
    assert seen["port-iso/token"][0] == 200
    assert json.loads(seen["port-iso/token"][1])["server_identity"] == "labowner"
    assert _peer("labowner", *stranger, caps=True)["status"] == 403
    # Token on a port, shared.
    apply("port-shared", False, True, "127.0.0.1:8443")
    seen["port-shared/no-token"] = _endpoint("/v1/info")
    seen["port-shared/token"] = _endpoint("/v1/info", token)
    assert seen["port-shared/no-token"][0] == 401 and seen["port-shared/token"][0] == 200
    assert _peer("labowner", e["uid"], e["gid"], groups="--init-groups")["status"] == 200
    # Open port: no token needed.
    apply("open-port", False, False, "127.0.0.1:8443")
    seen["open/no-token"] = _endpoint("/v1/info")
    assert seen["open/no-token"][0] == 200
    assert _peer("labowner", *stranger)["status"] == 200
    # The port goes: the Public Endpoint stops.
    apply("no-port", False, True)
    assert unit_info("fim-public_endpoint.service").get("ActiveState") != "active"
    assert _endpoint("/v1/info")[0] == 0
    evidence_json("inv6-peers.json", {k: (v if isinstance(v, tuple) else
                                          {"status": v.get("status"), "error": v.get("error")})
                                      for k, v in seen.items()})
