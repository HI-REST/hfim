# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The native Server Form content that `hfim server install` runs: the
units start Python with -P, the fleet never falls back to the shared Redis
password, and the Member key allows the socket forward.

These read the files; the live proof is
tests/provision/live/test_native_*.py of this repo, in the Test Host."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "deploy" / "systemd"


def _exec_start(unit: str) -> str:
    text = (SYSTEMD / unit).read_text()
    return next(l for l in text.splitlines() if l.startswith("ExecStart="))


def test_units_start_python_with_P_from_srv_fim():
    assert _exec_start("fim-gateway@.service") == \
        "ExecStart=/opt/hfim/.venv/bin/python3 -P -m hfim_server.api"
    assert _exec_start("fim-worker@.service").startswith(
        "ExecStart=/opt/hfim/.venv/bin/python3 -P -m hfim_server.worker ")
    assert _exec_start("fim-public_endpoint.service").startswith(
        "ExecStart=/opt/hfim/.venv/bin/python3 -P -m hfim_server.endpoint")
    for unit in ("fim-gateway@.service", "fim-worker@.service", "fim-public_endpoint.service"):
        assert "WorkingDirectory=/srv/hfim" in (SYSTEMD / unit).read_text()
    # The socket is made by hfim_server.api, with the Access Policy's mode.
    gw = (SYSTEMD / "fim-gateway@.service").read_text()
    assert "ExecStartPost" not in gw and "chmod 660" not in gw
    ep = (SYSTEMD / "fim-public_endpoint.service").read_text()
    assert "ConfigurationDirectory=hfim/endpoint" in ep


def test_fleet_never_uses_the_shared_password():
    text = (SYSTEMD / "fim-fleet-enable.sh").read_text()
    assert "FIM_REDIS_PASSWORD_FILE=${REDIS_PASS_FILE}" not in text
    assert "chown root:fim-users" not in text and "chmod 640" not in text
    block = text[text.index('USER_REDIS_PASS_FILE="/etc/hfim/${STUDENT}.redis"'):]
    block = block[:block.index("OLD_ENV=")]
    assert "exit 1" in block and "shared password is never used" in block
    assert "FIM_ACCOUNT_UID=" in text and "PYTHONSAFEPATH=1" in text
    r = subprocess.run(["bash", "-n", str(SYSTEMD / "fim-fleet-enable.sh")])
    assert r.returncode == 0


def test_member_key_allows_the_socket_forward():
    text = (ROOT / "add-user.sh").read_text()
    opts = re.search(r'^KEY_OPTS="([^"]*)"', text, re.M).group(1)
    assert opts == "no-agent-forwarding,no-X11-forwarding,no-user-rc"
    assert not re.search(r'KEY_OPTS="\$\{KEY_OPTS\},no-port-forwarding"', text)
    assert subprocess.run(["bash", "-n", str(ROOT / "add-user.sh")]).returncode == 0


def test_feeder_venv_check_runs_the_interpreter():
    text = (ROOT / "add-user.sh").read_text()
    assert "_venv_runs" in text and 'elif [ -x "$USER_DIR/.venv/bin/pip" ]' not in text
    assert "${VENV}.broken-" in text and "dist-info" in text


def test_native_release_carries_the_core_identity(monkeypatch):
    """A native Gateway reports the Core Identity of its Release Id, as the
    docker form does with FIM_RELEASE: pip installed hfim into the
    release, so there is no checkout there to hash."""
    import os
    import sys

    import pytest
    pytest.importorskip("fastapi")
    from hfim_server.v1 import identity

    monkeypatch.delenv("FIM_RELEASE", raising=False)
    monkeypatch.delenv("FIM_CORE_IDENTITY", raising=False)
    monkeypatch.setattr(sys, "prefix",
                        "/opt/hfim/releases/core-1.11.12+src.abc+server-1.4.0+py3.11/venv")
    monkeypatch.setattr(os.path, "realpath", lambda p: p)
    assert identity.core_identity() == "1.11.12+src.abc"


def test_manifest_names_the_env_script():
    text = (ROOT / "manifest.yaml").read_text()
    assert "account_env: deploy/systemd/fim-fleet-enable.sh" in text
