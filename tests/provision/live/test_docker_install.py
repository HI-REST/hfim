# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Docker form: the first install with the default plan, and the invariants
of that installation.

The Admin Account is `ana`, who runs `sudo hfim server install --docker`
(SUDO_USER=ana). The Test Host has 4 cores, so the Default Account has 3
workers.
"""

import hashlib
import json
import os
import stat
from pathlib import Path

import pytest

from .conftest import (
    account_ids, containers, env_file, inspect, install, lock, plan, request,
    reset_server, save, sh, socket_path, wait_health,
)

ADMIN = {"SUDO_USER": "ana"}


@pytest.fixture(scope="module")
def server():
    reset_server()
    sh("useradd -m -s /bin/bash ana")
    r = install("--docker", env=ADMIN, log="pj2-install.log")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-2000:]
    return r


def _workers() -> int:
    return max(1, (os.cpu_count() or 1) - 1)


def test_first_install_docker(server):
    out = server.stdout
    p = plan()
    assert p["form"] == "docker"
    assert p["access"] == {"accounts": False, "identity": True, "port": None}
    assert list(p["accounts"]) == ["ana"] and p["accounts"]["ana"]["workers"] == _workers()
    assert "single user" in out and "Default Account: ana" in out

    lk = lock()
    rid = lk["active"]
    assert rid.startswith("core-") and rid.endswith("+image")
    rel = next(r for r in lk["releases"] if r["id"] == rid)
    assert rel["state"] == "active" and rel["image"] and rel["image_id"]
    assert sh(["docker", "image", "inspect", "-f", "{{.Id}}", rel["image"]]).stdout.strip() \
        == rel["image_id"]
    assert lk["accounts"]["ana"]["state"] == "enabled"

    # The socket on the host, for the group fim-users, and ana is a member.
    st = os.stat(socket_path("ana"))
    assert stat.S_ISSOCK(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o660
    assert st.st_gid == int(sh("getent group fim-users | cut -d: -f3").stdout)
    assert "fim-users" in sh(["id", "-nG", "ana"]).stdout.split()
    assert stat.S_IMODE(os.stat("/run/fim-ana").st_mode) == 0o750

    # ana submits through it with no other command: the Gateway answers her.
    uid = int(sh(["id", "-u", "ana"]).stdout)
    gid = int(sh(["id", "-g", "ana"]).stdout)
    r = request("ana", "GET", "/healthz", as_uid=uid, as_gid=gid, groups="--init-groups")
    assert r["status"] == 200 and r["json"]["release"] == rid, r
    h = wait_health("ana", rid)
    assert h["workers_live"] >= 1 and h["draining"] is False
    assert h["versions"]["server"] == rel["server"] and h["versions"]["core"] == rel["core"]
    save("pj2-state.json", json.dumps({"plan": p, "lock": lk, "health": h}, indent=2))


def test_sdk_registry_is_visible_inside_the_account_containers(server):
    sdk = lock()["sdk"]
    registry = "/opt/hfim/home/sdk"
    for container in containers("ana").values():
        mounts = inspect(container)["Mounts"]
        assert any(m["Type"] == "bind" and m["Destination"] == registry
                   and not m["RW"] and Path(m["Source"]).samefile(registry) for m in mounts)
        installed = f"{registry}/{sdk['version']}"
        sh(["docker", "exec", container, "test", "-x", f"{installed}/build.sh"])
        commit = sh(["docker", "exec", container, "cat", f"{installed}/.hfim-commit"])
        assert commit.stdout.strip() == sdk["commit"]


def _snapshot():
    files = {}
    for root in ("/etc/hfim", "/srv/hfim/users/ana/.fim-stage"):
        for path in Path(root).rglob("*"):
            if path.is_file() and path.suffix not in (".db", ".db-wal", ".db-shm") \
                    and "logs" not in path.parts and "work" not in path.parts:
                files[str(path)] = (hashlib.sha256(path.read_bytes()).hexdigest(),
                                    path.stat().st_mtime_ns)
    return files


def test_second_install_changes_nothing(server):
    before = _snapshot()
    started = {c: inspect(c)["State"]["StartedAt"] for c in containers("ana").values()}
    started["fim-redis"] = inspect("fim-redis")["State"]["StartedAt"]
    r = install(env=ADMIN, log="inv14-second-install.log")
    assert r.returncode == 0, r.stdout
    assert "nothing to do" in r.stdout
    assert _snapshot() == before
    after = {c: inspect(c)["State"]["StartedAt"] for c in containers("ana").values()}
    after["fim-redis"] = inspect("fim-redis")["State"]["StartedAt"]
    assert after == started


def test_reapplying_install_restores_the_socket_rule_without_restarting(server):
    rule = Path("/etc/tmpfiles.d/hfim-runtime-ana.conf")
    original_rule = rule.read_bytes()
    before = {c: inspect(c)["State"]["StartedAt"] for c in containers("ana").values()}
    rule.unlink()
    r = install("--dry-run", env=ADMIN)
    assert r.returncode == 0 and "repair the gateway socket directory for ana" in r.stdout
    assert not rule.exists()
    r = install(env=ADMIN)
    assert r.returncode == 0, r.stdout
    assert rule.read_bytes() == original_rule
    assert {c: inspect(c)["State"]["StartedAt"] for c in containers("ana").values()} == before


def test_python_P_and_the_release_packages(server):
    rid = lock()["active"]
    stale = "/srv/hfim/fim/__init__.py"
    for service, name in containers("ana").items():
        c = inspect(name)
        assert c["Config"]["Cmd"][:2] == ["python3", "-P"], c["Config"]["Cmd"]
        assert c["Config"]["WorkingDir"] == "/srv/hfim"
        cmdline = sh(["docker", "exec", name, "cat", "/proc/1/cmdline"]).stdout.split("\0")
        assert "-P" in cmdline, cmdline
        # A stale source tree where the processes start cannot shadow the release.
        sh(["docker", "exec", "-u", "0", name, "sh", "-c",
            f"mkdir -p /srv/hfim/fim /srv/hfim/hfim_server && "
            f"echo 'raise SystemExit(\"stale\")' > {stale}"])
        try:
            for argv in (["python3", "-P"], ["python3"]):   # PYTHONSAFEPATH covers children
                # hfim_server is a namespace package: every entry of its path
                # and its api package must be in the release.
                out = sh(["docker", "exec", "-w", "/srv/hfim", name, *argv, "-c",
                          "import fim, hfim_server, hfim_server.api; print(fim.__file__); "
                          "print(*hfim_server.__path__); print(hfim_server.api.__file__)"]
                         ).stdout.split()
                assert len(out) >= 3, out
                assert all(p.startswith("/opt/hfim/.venv/") for p in out), out
        finally:
            sh(["docker", "exec", "-u", "0", name, "rm", "-rf", "/srv/hfim/fim",
                "/srv/hfim/hfim_server"])
        assert c["Config"]["Labels"]["org.hfim.server-release"] == rid
    assert wait_health("ana", rid)["release"] == rid


def test_compose_limits(server):
    w = _workers()
    ncpu = int(sh("nproc").stdout)
    names = containers("ana")
    gw, wk = inspect(names["gateway"])["HostConfig"], inspect(names["worker"])["HostConfig"]
    mib = 1024 * 1024
    # Compose reads `cpus:` as a float32: 63 CPUs (a 64-core host) come back as
    # 62999998464 ns. Equal within that precision, exact on small hosts.
    for got in (wk["NanoCpus"], gw["NanoCpus"]):
        assert abs(got - w * 10 ** 9) <= w * 10 ** 9 * 2 ** -23, (got, w)
    assert wk["Memory"] + gw["Memory"] == (w * 1024 + 512) * mib
    assert gw["Memory"] == 512 * mib
    assert wk["PidsLimit"] + gw["PidsLimit"] == 256 + w * (128 + 2 * ncpu)
    save("inv23-limits.json", json.dumps({"gateway": gw, "worker": wk}, indent=2,
                                          default=str))


def test_simulator_native_in_the_image(server):
    lk = lock()
    image = next(r for r in lk["releases"] if r["id"] == lk["active"])["image"]
    sims = {s["name"]: s for s in lk["simulators"]}
    assert sims["hfim-sim-qemu"]["in"] == image
    manifest = sh(["docker", "run", "--rm", "--entrypoint", "sh", image, "-c",
                   "cat /opt/hfim/home/simulators/hfim-sim-qemu/*/manifest.yaml"]).stdout
    assert "${HFIM_SIM_QEMU}" not in manifest
    assert "/opt/hfim/sim/hfim-sim-qemu/" in manifest
    gateway = containers("ana")["gateway"]
    uid, gid = account_ids("ana")
    resolved = sh(["docker", "exec", "-u", f"{uid}:{gid}", gateway, "python3", "-P", "-c",
                   "import fim, json; from fim.core.simulator_manifest import "
                   "resolve_simulator as r; s = r({'simulator': 'hfim-sim-qemu'}, "
                   "fim.__version__); print(json.dumps({'form': s.form, "
                   "'binary': s.binaries['riscv64']}))"]).stdout
    got = json.loads(resolved.strip().splitlines()[-1])   # after any log line
    assert got["form"] == "native", got
    assert got["binary"].startswith("/opt/hfim/sim/hfim-sim-qemu/")
    version = sh(["docker", "exec", "-u", f"{uid}:{gid}", gateway, got["binary"],
                  "--version"]).stdout
    assert "QEMU emulator version" in version
    # A Server Account cannot write in the Machine Registry.
    for path in ("/opt/hfim/home/simulators/x", "/opt/hfim/sim/x"):
        r = sh(["docker", "exec", "-u", f"{uid}:{gid}", gateway, "touch", path], check=False)
        assert r.returncode != 0, path
    save("inv25-simulator.txt", manifest + "\n" + resolved + version)


def test_no_docker_socket_and_native_inside(server):
    ids = sh("docker ps -q").stdout.split()
    assert len(ids) >= 3      # fim-redis, gateway, worker
    for cid in ids:
        c = inspect(cid)
        sources = [m.get("Source", "") for m in c["Mounts"]]
        assert not any(s.endswith("docker.sock") for s in sources), (c["Name"], sources)
        assert not c["HostConfig"]["Privileged"], c["Name"]
    env = env_file("ana")
    assert env["HFIM_RUNTIME"] == "native" and env["HFIM_HOME"] == "/opt/hfim/home"
    gateway = containers("ana")["gateway"]
    seen = sh(["docker", "exec", gateway, "printenv", "HFIM_RUNTIME"]).stdout.strip()
    assert seen == "native"
