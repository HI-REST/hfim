# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What hfim may depend on, name and expose."""

import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from fim import cli

from .conftest import Box, copy_stub

REPO = Path(__file__).resolve().parents[2]
SERVER_DEPS = ("hfim-server", "hfim_server", "fastapi", "uvicorn", "redis", "docker")
# Unit templates, scripts and compose file of hfim-server. "fim-worker" alone
# is also a thread name in fim/campaigns, so the unit is matched with its "@".
# The lookbehind keeps "hfim-gateway", the client's placeholder host, out.
CONTENT_NAMES = re.compile(r"(?<![\w-])(?:fim-gateway|fim-worker@|add-user\.sh|fim-fleet|"
                           r"fim-redis-acl|docker-compose\.yml)")


def test_no_server_dependency():
    text = (REPO / "pyproject.toml").read_text()
    deps = re.search(r"^dependencies = \[(.*?)\]", text, re.S | re.M).group(1)
    for name in SERVER_DEPS:
        assert not re.search(rf'"{name}\b', deps), name
    bad = re.compile(r"^\s*(import|from)\s+(hfim_server|fastapi|uvicorn|redis|docker)\b", re.M)
    for py in (REPO / "fim" / "provision").rglob("*.py"):
        assert not bad.search(py.read_text()), py


def test_no_content_names_and_manifest_renames_followed(tmp_path):
    for py in (REPO / "fim").rglob("*.py"):
        hits = CONTENT_NAMES.findall(py.read_text())
        assert not hits, f"{py.relative_to(REPO)} names {hits}"

    # A package that renames every file still installs: the names come from
    # its manifest.
    pkg = copy_stub(tmp_path)
    (pkg / "add-user.sh").rename(pkg / "make-account.sh")
    (pkg / "deploy" / "systemd" / "fim-gateway@.service").rename(
        pkg / "deploy" / "systemd" / "lab-gateway@.service")
    (pkg / "deploy" / "systemd" / "fim-worker@.service").rename(
        pkg / "deploy" / "systemd" / "lab-worker@.service")
    m = yaml.safe_load((pkg / "manifest.yaml").read_text())
    m["forms"]["native"]["account"] = "make-account.sh"
    m["forms"]["native"]["units"] = ["deploy/systemd/lab-gateway@.service",
                                     "deploy/systemd/lab-worker@.service"]
    (pkg / "manifest.yaml").write_text(yaml.safe_dump(m))
    box = Box(tmp_path / "renamed", package_dir=pkg)
    assert box.install("native") == 0, box.text
    argv = [c.argv for c in box.host.privilege.calls]
    assert any(a[0] == str(pkg / "make-account.sh") and a[1] == "ana" for a in argv)
    assert box.p("/etc/systemd/system/lab-gateway@ana.service.d/50-access.conf").is_file()
    assert box.update(core="1.12.0") == 0, box.text
    argv = [c.argv for c in box.host.privilege.calls]
    assert ["systemctl", "stop", "lab-worker@ana.service"] in argv
    assert ["systemctl", "restart", "lab-gateway@ana.service"] in argv


def test_client_commands_do_not_import_provision():
    probe = (
        "import sys, fim.cli\n"
        "for argv in (['run', '--help'], ['golden', '--help'], ['build', '--help'],\n"
        "             ['results', '--help'], ['sim', 'list', '--help']):\n"
        "    try:\n"
        "        fim.cli.main(argv)\n"
        "    except SystemExit:\n"
        "        pass\n"
        "print(sorted(m for m in sys.modules if m.startswith('fim.provision')))\n")
    r = subprocess.run([sys.executable, "-c", probe], cwd=REPO, capture_output=True,
                       text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().splitlines()[-1] == "[]"
    for sub in ("scripts", "campaigns", "core", "analysis", "utils", "remote"):
        d = REPO / "fim" / sub
        for py in (d.rglob("*.py") if d.is_dir() else []):
            assert "fim.provision" not in py.read_text(), py


def _options(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 0
    text = capsys.readouterr().out
    usage = text.split("\n\n")[0]
    return set(re.findall(r"--[a-z-]+|-h\b", usage)), usage


def test_server_provision_and_layout_options(capsys):
    with pytest.raises(SystemExit):
        cli.main(["server", "--help"])
    assert "{install,update}" in capsys.readouterr().out
    flags, usage = _options(["server", "install", "--help"], capsys)
    assert flags == {"-h", "--native", "--docker", "--no-update", "--force", "--dry-run"}
    assert "[--native | --docker]" in usage and "[path]" in usage
    flags, usage = _options(["server", "update", "--help"], capsys)
    assert flags == {"-h", "--no-update", "--force", "--dry-run"} and "[path]" in usage
    for verb in ("status", "rollback", "logs", "add"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["server", verb])
        assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        cli.main(["server", "install", "--native", "--docker"])
    assert exc.value.code == 2
    capsys.readouterr()
