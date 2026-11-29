# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Native form: the first install with the default plan, and what that
installation guarantees.

The Admin Account is `ana`, who runs `sudo hfim server install --native`
(SUDO_USER=ana). The default plan installs hfim-sim-qemu natively into the
Machine Registry, so this module builds QEMU once. The tests run in order
and share one Server; the last one breaks a unit.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest

from .conftest import (
    HFIM, account_ids, env_file, health, install, lock, plan, request, save, sh,
    socket_path, wait_health,
)
from .native_host import (
    NativeSubmission, RELEASE_PY, SERVER_VERSION, Tunnel, as_account, as_login, evidence_json, gateway,
    login, prepare_host, redis_cli, reset_native, unit_info, wait_active, wait_live, worker,
)

ADMIN = {"SUDO_USER": "ana"}
ACCOUNT = "ana"
DOCTOR = ["/sandbox/venv/bin/python3", "-c",
          "import sys; from fim.provision.doctor import server_doctor; "
          "sys.exit(0 if server_doctor() else 1)"]
STATE = {}


def _workers() -> int:
    return max(1, (os.cpu_count() or 1) - 1)


def _secrets():
    return [p.read_text().strip() for p in
            [Path("/etc/hfim/redis.pass"), *Path("/etc/hfim").glob("*.redis")]
            if p.is_file() and p.read_text().strip()]


class _ArgvWatch(threading.Thread):
    """Reads the argv of every process on the host while a command runs."""

    def __init__(self):
        super().__init__(daemon=True)
        self.seen = set()
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            for pid in os.listdir("/proc"):
                if pid.isdigit():
                    try:
                        self.seen.add(Path(f"/proc/{pid}/cmdline").read_bytes()
                                      .replace(b"\0", b" ").decode(errors="replace"))
                    except OSError:
                        pass
            time.sleep(0.02)


@pytest.fixture(scope="module")
def server():
    reset_native()
    prepare_host()
    STATE["ana"] = login("ana")
    watch = _ArgvWatch()
    watch.start()
    try:
        r = install("--native", env=ADMIN, log="pj1-install.log")
    finally:
        watch.stop.set()
        watch.join()
    STATE["argv_first"] = watch.seen
    assert r.returncode == 0, r.stdout[-5000:] + r.stderr[-2000:]
    return r


def test_first_install_native(server):
    out = server.stdout
    p = plan()
    assert p["form"] == "native"
    assert p["access"] == {"accounts": False, "identity": True, "port": None}
    assert list(p["accounts"]) == [ACCOUNT] and p["accounts"][ACCOUNT]["workers"] == _workers()
    assert p["simulators"] == ["hfim-sim-qemu"] and p["ssh_tunnel"] is True
    assert "single user" in out and "Default Account: ana" in out

    lk = lock()
    rid = lk["active"]
    assert rid.startswith("core-") and f"+server-{SERVER_VERSION}+py3." in rid, rid
    rel = next(r for r in lk["releases"] if r["id"] == rid)
    assert rel["state"] == "active" and rel["server"] == SERVER_VERSION and rel["content_hash"]
    venv = f"/opt/hfim/releases/{rid}/venv"
    assert Path(venv, "bin", "python3").exists()
    assert os.readlink("/opt/hfim/.venv") == venv
    assert lk["accounts"][ACCOUNT]["state"] == "enabled"
    assert any(s.get("name") == "hfim-sim-qemu" for s in lk["simulators"])

    wait_active([gateway(ACCOUNT), worker(ACCOUNT)])
    st = os.stat(socket_path(ACCOUNT))
    assert stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o660
    assert st.st_gid == int(sh("getent group fim-users | cut -d: -f3").stdout)
    assert stat.S_IMODE(os.stat("/run/fim-ana").st_mode) == 0o750
    assert "fim-users" in sh(["id", "-nG", "ana"]).stdout.split()
    h = wait_live(ACCOUNT, rid)
    assert h["versions"]["server"] == SERVER_VERSION and h["versions"]["core"] == rel["core"]

    doctor = sh(DOCTOR, check=False)
    save("pj1-doctor.txt", doctor.stdout + doctor.stderr)
    assert doctor.returncode == 0, doctor.stdout
    evidence_json("pj1-state.json", {"plan": p, "lock": lk, "health": h})


def test_admin_submits_with_no_other_command(server):
    rid = lock()["active"]
    a = STATE["ana"]
    # ana, a member of fim-users, through the Default Account socket.
    info = request(ACCOUNT, "GET", "/v1/info", as_uid=a["uid"], as_gid=a["gid"],
                   groups="--init-groups")
    assert info["status"] == 200, info
    assert info["json"]["server_release"] == rid and info["json"]["fleet"]["live"] >= 1
    # The /v1/campaigns submit route answers her too: it reaches the config check.
    sub = request(ACCOUNT, "POST", "/v1/campaigns", body={"config_path": "/nonexistent.yaml"},
                  as_uid=a["uid"], as_gid=a["gid"], groups="--init-groups")
    assert sub["status"] == 400 and "config_path" in sub["body"], sub
    # A scripted Submission runs on the Worker Fleet with this release.
    s = NativeSubmission(ACCOUNT, "inv3", jobs=2, seconds=1)
    done = s.wait_done(2, seconds=300)
    assert all(d["prefix"] == f"/opt/hfim/releases/{rid}/venv" for d in done), done
    assert all(d["server"] == SERVER_VERSION for d in done)
    evidence_json("inv3-submit.json", {"info": info["json"], "submit": sub, "jobs": done})


def test_single_user_zero_steps_and_the_tunnel(server):
    rid = lock()["active"]
    # One Server Account, one Gateway and one Worker Fleet.
    units = sh("systemctl list-units --plain --no-legend 'fim-*@*' | awk '{print $1}'").stdout.split()
    assert sorted(units) == sorted([gateway(ACCOUNT), worker(ACCOUNT)]), units
    assert sh(["id", "-u", "fim-ana"]).returncode == 0
    # The Member command on a laptop: an ssh-tunnel entry with the
    # peer Credential, which checks the route with hfim doctor --on.
    r = as_login("ana", f"{HFIM} remote add lab --transport ssh-tunnel "
                 f"--set ssh=ana@127.0.0.1 --set socket={socket_path(ACCOUNT)} "
                 f"--credential peer", timeout=120)
    save("sc1-remote-add.log", r.stdout + r.stderr)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "route      ok" in r.stdout and "workers    ok" in r.stdout, r.stdout
    # /healthz through the tunnel, as ana.
    t = Tunnel("ana", "/tmp/ana-lab.sock", socket_path(ACCOUNT))
    try:
        sh("chmod 0666 /tmp/ana-lab.sock", check=False)
        h = request(ACCOUNT, "GET", "/healthz", sock="/tmp/ana-lab.sock")
    finally:
        t.close()
    assert h["status"] == 200 and h["json"]["release"] == rid, h


def test_ssh_tunnel_through_the_sshd_rule(server):
    rule = Path("/etc/ssh/sshd_config.d/50-hfim.conf").read_text()
    assert "Match Group fim-users" in rule and "AllowStreamLocalForwarding local" in rule
    # OpenSSH checks a socket forward against the local-forward permission,
    # so the rule allows local forwards and nothing else.
    assert "AllowTcpForwarding local" in rule and "X11Forwarding no" in rule
    # A Unix socket forward works ...
    t = Tunnel("ana", "/tmp/ana-sc24.sock", socket_path(ACCOUNT))
    try:
        sh("chmod 0666 /tmp/ana-sc24.sock", check=False)
        ok = request(ACCOUNT, "GET", "/healthz", sock="/tmp/ana-sc24.sock")
    finally:
        t.close()
    assert ok["status"] == 200, ok
    # ... a TCP forward to Redis reaches nothing without the password ...
    t = Tunnel("ana", "9000", "127.0.0.1:6379")
    try:
        r = sh("timeout 5 python3 -c \"import socket,sys; "
               "s=socket.create_connection(('127.0.0.1',9000),timeout=5); "
               "s.sendall(b'PING\\r\\n'); print(repr(s.recv(64)))\"", check=False)
    finally:
        err = t.close()
    assert "PONG" not in r.stdout and "NOAUTH" in r.stdout, r.stdout + r.stderr
    # ... and a remote forward (a listener on the Server) is refused by sshd.
    remote = as_login("ana", "timeout 20 ssh -N -o BatchMode=yes -o ExitOnForwardFailure=yes "
                      "-R 9100:127.0.0.1:22 ana@127.0.0.1", timeout=60)
    save("sc24-tunnel.txt", f"socket forward: {ok}\ntcp forward to redis: {r.stdout}{r.stderr}\n"
                            f"ssh -L: {err}\nssh -R: exit {remote.returncode} {remote.stderr}")
    assert remote.returncode not in (0, 124), remote.stdout + remote.stderr
    assert "remote port forwarding failed" in remote.stderr, remote.stderr


def test_simulator_native_in_the_machine_registry(server):
    sims = list(Path("/opt/hfim/home/simulators/hfim-sim-qemu").iterdir())
    assert len(sims) == 1
    manifest = (sims[0] / "manifest.yaml").read_text()
    prefix = f"/opt/hfim/sim/hfim-sim-qemu/{sims[0].name}"
    assert "${HFIM_SIM_QEMU}" not in manifest and prefix in manifest
    qemu = Path(prefix, "bin", "qemu-system-riscv64")
    assert os.access(qemu, os.X_OK)
    assert "QEMU emulator" in sh([str(qemu), "--version"]).stdout
    assert Path(prefix, "lib", "libicount_breakpoint.so").is_file()
    # The account sees it with the Machine Environment of its env file ...
    env = env_file(ACCOUNT)
    assert env["HFIM_HOME"] == "/opt/hfim/home" and env["HFIM_RUNTIME"] == "native"
    r = as_account(ACCOUNT, [RELEASE_PY, "-P", "-c",
                             "import fim; from fim.core.simulator_manifest import resolve_simulator; "
                             "s = resolve_simulator({'simulator': 'hfim-sim-qemu'}, fim.__version__); "
                             "print(s)"], check=False)
    assert prefix in r.stdout, r.stdout + r.stderr
    # ... and cannot write in the Machine Registry.
    for path in ("/opt/hfim/home/simulators", prefix, f"{prefix}/bin"):
        w = as_account(ACCOUNT, ["touch", f"{path}/x"], check=False)
        assert w.returncode != 0 and "Permission denied" in w.stderr, (path, w.stderr)
    save("inv25-simulator.txt", f"{manifest}\n{r.stdout}")


def test_python_P_and_the_release_packages(server):
    rid = lock()["active"]
    venv = f"/opt/hfim/releases/{rid}/venv"
    for unit in (gateway(ACCOUNT), worker(ACCOUNT)):
        pid = unit_info(unit)["MainPID"]
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        assert argv[0] == b"/opt/hfim/.venv/bin/python3" and argv[1] == b"-P", argv
        assert os.readlink(f"/proc/{pid}/cwd") == "/srv/hfim"
        assert os.path.realpath(f"/proc/{pid}/exe").startswith("/usr/bin/python3")
        maps = Path(f"/proc/{pid}/maps").read_text()
        libs = {line.split()[-1] for line in maps.splitlines() if "site-packages" in line}
        assert all(l.startswith(venv + "/") for l in libs), libs
        if unit == gateway(ACCOUNT):     # FastAPI loads compiled modules from the release
            assert libs, maps[-2000:]
    r = as_account(ACCOUNT, [RELEASE_PY, "-P", "-c",
                             "import fim, hfim_server, hfim_server.api; print(fim.__file__); "
                             "print(*hfim_server.__path__); print(hfim_server.api.__file__)"])
    files = [os.path.realpath(p) for p in r.stdout.split()]
    assert files and all(f.startswith(venv + "/") for f in files), files


def test_stale_source_tree_does_not_shadow(server):
    rid = lock()["active"]
    stale = Path("/srv/hfim/fim")
    stale.mkdir(parents=True, exist_ok=True)
    (stale / "__init__.py").write_text("__version__ = '0.0.0-stale'\n"
                                       "raise SystemExit('stale source tree imported')\n")
    Path("/srv/hfim/hfim_server").mkdir(exist_ok=True)
    Path("/srv/hfim/hfim_server/__init__.py").write_text("raise SystemExit('stale')\n")
    try:
        sh(["systemctl", "restart", gateway(ACCOUNT)])
        wait_active([gateway(ACCOUNT), worker(ACCOUNT)])
        h = wait_live(ACCOUNT, rid)
        assert h["versions"]["core"] != "0.0.0-stale" and h["release"] == rid
        # A campaign runner the worker starts does not import it either.
        s = NativeSubmission(ACCOUNT, "sc13", jobs=1, seconds=1)
        done = s.wait_done(1, seconds=300)
        assert done[0]["prefix"] == f"/opt/hfim/releases/{rid}/venv"
    finally:
        sh("rm -rf /srv/hfim/fim /srv/hfim/hfim_server")
    evidence_json("sc13-health.json", h)


def _span_seconds(text: str) -> float:
    """A systemd time span ("63s", "1min 3s", "500ms") in seconds."""
    units = {"h": 3600.0, "min": 60.0, "s": 1.0, "ms": 0.001, "us": 0.000001}
    total = 0.0
    for value, unit in re.findall(r"([0-9.]+)\s*(h|min|ms|us|s)", text):
        total += float(value) * units[unit]
    return total


def test_slice_limits(server):
    w = _workers()
    ncpu = int(sh("nproc").stdout)
    sl = "fim-ana.slice"
    show = {}
    for line in sh(["systemctl", "show", sl, "-p", "CPUQuotaPerSecUSec,MemoryMax,TasksMax"]
                   ).stdout.splitlines():
        k, v = line.split("=", 1)
        show[k] = v
    # systemd writes a span of a minute or more as "1min 3s" (63 workers on
    # a 64-core host), so compare seconds, not the text.
    assert _span_seconds(show["CPUQuotaPerSecUSec"]) == w, show
    assert int(show["MemoryMax"]) == (w * 1024 + 512) * 1024 * 1024, show
    assert int(show["TasksMax"]) == 256 + w * (128 + 2 * ncpu), show
    for unit in (gateway(ACCOUNT), worker(ACCOUNT)):
        assert f"/{sl}/" in unit_info(unit)["ControlGroup"], unit_info(unit)
    evidence_json("inv23-limits.json", show)


def test_admin_secret_root_0600(server):
    st = os.stat("/etc/hfim/redis.pass")
    assert stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == 0 and st.st_gid == 0
    uid, gid = account_ids(ACCOUNT)
    r = as_account(ACCOUNT, ["cat", "/etc/hfim/redis.pass"], check=False)
    assert r.returncode != 0
    a = STATE["ana"]
    r = sh(["setpriv", f"--reuid={a['uid']}", f"--regid={a['gid']}", "--init-groups",
            "cat", "/etc/hfim/redis.pass"], check=False)
    assert r.returncode != 0
    own = os.stat(f"/etc/hfim/{ACCOUNT}.redis")
    assert stat.S_IMODE(own.st_mode) == 0o600 and own.st_uid == uid


def test_redis_refuses_without_a_password(server):
    no_pass = redis_cli()
    assert "NOAUTH" in no_pass, no_pass
    # Also from the host network, as any local user.
    r = sh("python3 -c \"import socket; s=socket.create_connection(('127.0.0.1',6379)); "
           "s.sendall(b'PING\\r\\n'); print(s.recv(128))\"", check=False)
    assert "NOAUTH" in r.stdout, r.stdout + r.stderr
    own = Path(f"/etc/hfim/{ACCOUNT}.redis").read_text().strip()
    assert redis_cli(user="fim-ana", password=own) == "PONG"
    # The account's user reaches only its own streams.
    denied = redis_cli(user="fim-ana", password=own, stdin="XLEN campaign_jobs:member1\n")
    assert "NOPERM" in denied, denied
    save("inv39-redis.txt", f"no password: {no_pass}\nraw: {r.stdout}\nother stream: {denied}\n")


def test_no_secret_in_argv_files_lock_or_output(server):
    secrets = _secrets()
    assert len(secrets) >= 2
    # A change that runs the account content again, watched like the first install.
    sh("sed -i 's/^FIM_WORKER_COUNT=.*/FIM_WORKER_COUNT=1/' /etc/hfim/ana.env")
    watch = _ArgvWatch()
    watch.start()
    try:
        r = install(env=ADMIN, log="inv16-install.log")
    finally:
        watch.stop.set()
        watch.join()
    assert r.returncode == 0, r.stdout[-3000:]
    seen = watch.seen | STATE["argv_first"]
    assert len(seen) > 50
    places = {"argv": "\n".join(seen), "lock": Path("/etc/hfim/server.lock").read_text(),
              "plan": Path("/etc/hfim/server.yaml").read_text(),
              "output": server.stdout + server.stderr + r.stdout + r.stderr}
    for f in [*Path("/etc/hfim").glob("*.env"), *Path("/etc/hfim/provision").glob("*"),
              Path("/etc/ssh/sshd_config.d/50-hfim.conf"),
              *Path("/etc/systemd/system").glob("fim-*"),
              *Path("/etc/systemd/system").glob("fim-*/*.conf")]:
        if f.is_file():
            places[str(f)] = f.read_text(errors="replace")
    for name, text in places.items():
        for s in secrets:
            assert s not in text, f"a secret appears in {name}"
    evidence_json("inv16-places.json", {"checked": sorted(places), "argv_samples": len(seen),
                                        "secrets": len(secrets)})


def _snapshot():
    files = {}
    for root in ("/etc/hfim", "/etc/systemd/system", "/etc/ssh/sshd_config.d", "/opt/hfim/.venv"):
        for path in Path(root).rglob("*") if Path(root).is_dir() else []:
            if path.is_file() and not path.is_symlink() and "backup" not in path.parts:
                files[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    files["link"] = os.readlink("/opt/hfim/.venv")
    return files


def test_second_install_changes_nothing(server):
    wait_live(ACCOUNT, lock()["active"])
    before = _snapshot()
    units = [gateway(ACCOUNT), worker(ACCOUNT), "fim-ana.slice"]
    started = {u: unit_info(u).get("ExecMainStartTimestampMonotonic") for u in units[:2]}
    redis_started = sh(["docker", "inspect", "-f", "{{.State.StartedAt}}", "fim-redis"]).stdout
    r = install(env=ADMIN, log="inv14-second-install.log")
    assert r.returncode == 0, r.stdout
    assert "nothing to do" in r.stdout, r.stdout
    assert _snapshot() == before
    assert {u: unit_info(u).get("ExecMainStartTimestampMonotonic") for u in units[:2]} == started
    assert sh(["docker", "inspect", "-f", "{{.State.StartedAt}}", "fim-redis"]).stdout \
        == redis_started


def test_a_unit_that_does_not_start(server):
    rid = lock()["active"]
    # A hand edit that keeps the Worker Fleet from starting.
    env = Path("/etc/hfim/ana.env")
    env.write_text(env.read_text().replace("FIM_WORKER_COUNT=", "FIM_WORKER_COUNT=x"))
    sh(["systemctl", "restart", gateway(ACCOUNT)])     # PartOf: the worker follows
    deadline = time.time() + 60
    while time.time() < deadline and unit_info(worker(ACCOUNT))["ActiveState"] == "active":
        time.sleep(1)
    doctor = sh(DOCTOR, check=False)
    save("pj7-doctor.txt", doctor.stdout + doctor.stderr)
    assert doctor.returncode == 1, doctor.stdout
    text = doctor.stdout
    assert f"{worker(ACCOUNT)} is" in text, text
    assert "cause: Drift in the env file /etc/hfim/ana.env" in text, text
    assert "      | " in text            # the journal lines of the unit
    assert "fix: hfim server install" in text
    # The fix it names repairs the Server.
    r = install(env=ADMIN, log="pj7-install.log")
    assert r.returncode == 0, r.stdout[-3000:]
    assert "Drift in /etc/hfim/ana.env" in r.stdout
    wait_active([gateway(ACCOUNT), worker(ACCOUNT)])
    wait_live(ACCOUNT, rid)
    after = sh(DOCTOR, check=False)
    save("pj7-doctor-after.txt", after.stdout)
    assert after.returncode == 0, after.stdout
