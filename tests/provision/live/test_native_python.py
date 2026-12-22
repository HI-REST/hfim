# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Native form: a Python upgrade.

The Test Host is Debian 12 with Python 3.11. The upgrade is played the way a
distribution does it: a Python 3.12 appears as /usr/bin/python3.12,
/usr/bin/python3 names it, and /usr/bin/python3.11 goes away. The 3.12 is a
standalone CPython build (Debian 12 has no 3.12 package). The Admin Account's
own hfim moves to the new Python too (as pipx would after the upgrade), so
the commands after the upgrade run from a 3.12 venv of the same checkout.
The old Python comes back when the module ends.
"""

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from tests.disposable_host import require_disposable_host

from .conftest import SANDBOX_SRC, SERVER_SRC, install, lock, save, sh, write_plan
from .native_host import (
    NATIVE_STATE, RELEASE_PY, evidence_json, finish, gateway, prepare_host, reset_native, unit_info,
    update_proc, wait_live, worker,
)

ACCOUNTS = ("labowner", "member1")
PY312 = Path("/opt/py312")
HFIM312 = Path("/var/tmp/hfim312")
CORE_SRC = Path(SANDBOX_SRC) / "hfim-core"
STATE = {}


def _plan():
    return {"version": 1, "form": "native",
            "access": {"accounts": True, "identity": True, "port": None},
            "accounts": {a: {"workers": 1} for a in ACCOUNTS}, "simulators": [],
            "machine_env": {}, "ssh_tunnel": False, "redis": {"url": None},
            "drain_minutes": 30}


def _standalone_python() -> None:
    """CPython 3.12 from python-build-standalone, once per Test Host."""
    if (PY312 / "bin" / "python3.12").exists():
        return
    tar = Path("/var/cache/hfim-py312.tar.gz")
    if not tar.exists():
        api = json.loads(sh("curl -fsSL https://api.github.com/repos/astral-sh/"
                            "python-build-standalone/releases/latest").stdout)
        url = next(a["browser_download_url"] for a in api["assets"]
                   if a["name"].startswith("cpython-3.12.")
                   and a["name"].endswith("-x86_64-unknown-linux-gnu-install_only.tar.gz"))
        sh(["curl", "-fsSL", "-o", str(tar), url], timeout=1800)
    sh(f"rm -rf /tmp/py312x && mkdir -p /tmp/py312x && tar -C /tmp/py312x -xzf {tar} "
       f"&& rm -rf {PY312} && mv /tmp/py312x/python {PY312}")


def _doctor(py: str):
    return sh([py, "-c", "import sys; from fim.provision.doctor import server_doctor; "
                         "sys.exit(0 if server_doctor() else 1)"], check=False)


def _restore() -> None:
    """The distribution Python as it was. Raises NotDisposableHost, before
    any rename, on a machine not marked disposable."""
    require_disposable_host("/usr/bin/python3.11 and /usr/bin/python3.12 (renamed and "
                            "relinked), and " + NATIVE_STATE)
    if Path("/usr/bin/python3.11.removed").exists():
        os.replace("/usr/bin/python3.11.removed", "/usr/bin/python3.11")
    sh("ln -sfn python3.11 /usr/bin/python3")
    for p in ("/usr/bin/python3.12",):
        if os.path.islink(p):
            os.unlink(p)


@pytest.fixture(scope="module")
def server():
    _restore()
    reset_native()
    prepare_host()
    _standalone_python()
    write_plan(_plan())
    r = install("--native", log="pj6-install.log")
    assert r.returncode == 0, r.stdout[-5000:] + r.stderr[-2000:]
    STATE["old"] = lock()["active"]
    assert STATE["old"].endswith("+py3.11"), STATE["old"]
    for a in ACCOUNTS:
        wait_live(a, STATE["old"])
    # A package of its own in each Feeder Venv, to see it come back.
    for a in ACCOUNTS:
        sh(["sudo", "-u", f"fim-{a}", f"/srv/hfim/users/{a}/.venv/bin/pip", "install", "-q",
            "six"], timeout=600)
    # The Admin Account's hfim on the new Python (pipx reinstall, in effect).
    if not (HFIM312 / "bin" / "hfim").exists():
        sh([str(PY312 / "bin" / "python3.12"), "-m", "venv", str(HFIM312)])
        sh([str(HFIM312 / "bin" / "pip"), "install", "-q", "-e", str(CORE_SRC)], timeout=1800)
    # The distribution upgrade.
    os.symlink(str(PY312 / "bin" / "python3.12"), "/usr/bin/python3.12")
    sh("ln -sfn python3.12 /usr/bin/python3")
    os.replace("/usr/bin/python3.11", "/usr/bin/python3.11.removed")
    yield r
    _restore()


def test_doctor_reports_the_missing_interpreter(server):
    old = STATE["old"]
    doctor = _doctor(str(HFIM312 / "bin" / "python3"))
    save("sc12-doctor.txt", doctor.stdout + doctor.stderr)
    out = doctor.stdout
    assert doctor.returncode == 1, out
    assert "release interpreter /usr/bin/python3.11 missing" in out, out
    for a in ACCOUNTS:
        assert f"account {a}: the Feeder Venv was made for Python 3.11, and its " \
               f"interpreter now runs 3.12" in out, out
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if "release interpreter" in line or "Feeder Venv" in line:
            assert lines[i + 1].strip() == "fix: hfim server update", lines[i:i + 2]
    # The running units still hold the old interpreter in memory.
    assert unit_info(gateway("labowner"))["ActiveState"] == "active"
    assert lock()["active"] == old


def test_python_upgrade(server):
    old = STATE["old"]
    proc = update_proc(SERVER_SRC, hfim_bin=str(HFIM312 / "bin" / "hfim"))
    out = finish(proc, "pj6-update.log", timeout=7200)
    assert proc.returncode == 0, out[-5000:]
    new = lock()["active"]
    assert new.endswith("+py3.12") and new.replace("+py3.12", "+py3.11") == old, (old, new)
    assert f"Release Switch: {old} -> {new}" in out
    rel = next(r for r in lock()["releases"] if r["id"] == new)
    assert rel["python_version"] == "3.12" and rel["python"] == "/usr/bin/python3.12"
    for a in ACCOUNTS:
        h = wait_live(a, new)
        for unit in (gateway(a), worker(a)):
            pid = unit_info(unit)["MainPID"]
            assert os.path.realpath(f"/proc/{pid}/exe").startswith(str(PY312)), unit
        venv = Path(f"/srv/hfim/users/{a}/.venv")
        r = sh([str(venv / "bin" / "python3"), "-c",
                "import sys, six, numpy; print('%d.%d' % sys.version_info[:2])"], check=False)
        assert r.stdout.strip() == "3.12", r.stdout + r.stderr
        assert list(venv.parent.glob(".venv.broken-*"))
    doctor = _doctor(str(HFIM312 / "bin" / "python3"))
    save("pj6-doctor-after.txt", doctor.stdout)
    assert doctor.returncode == 0, doctor.stdout
    evidence_json("pj6-state.json", {"old": old, "new": new, "release": rel})
