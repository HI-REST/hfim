# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The disposable host guard (tests/disposable_host.py) refuses before the
first command.

No test here runs a live or loopback test, and none touches
/etc/hfim-disposable-host: MARKER points into tmp_path, and every way a
command could start (subprocess.run, subprocess.Popen, shutil.which) is
replaced by a recorder, and so is every file delete, rename, write and
os.exec*/os.spawn* outside tmp_path, so a refusal is proven by an empty record and an
evidence directory with no host.txt.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests import disposable_host as dh
from tests.provision.live import conftest as live
from tests.provision.live import native_host
from tests.provision.live import test_native_python as native_python
from tests.remote.loopback import conftest as loopback


@pytest.fixture(autouse=True)
def marker(tmp_path, monkeypatch):
    """The marker path, in tmp_path; it does not exist until a test makes it."""
    path = tmp_path / "hfim-disposable-host"
    monkeypatch.setattr(dh, "MARKER", path)
    return path


@pytest.fixture
def launched(monkeypatch, tmp_path):
    """Every command anyone tries to start, and every file change outside
    tmp_path (a delete, a rename, a write, a new directory), recorded
    instead of done. Inside tmp_path the file calls are the real ones."""
    calls = []

    def record(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("args"))
        return subprocess.CompletedProcess(calls[-1], 0, "", "")

    def popen(*args, **kwargs):
        calls.append(args[0] if args else kwargs.get("args"))
        raise AssertionError("a process was started")

    def inside(path) -> bool:
        return str(os.fspath(path)).startswith(str(tmp_path))

    def guard_fs(owner, name, npaths=1):
        real = getattr(owner, name)

        def call(*args, **kwargs):
            paths = list(args[:npaths])
            if paths and all(inside(a) for a in paths):
                return real(*args, **kwargs)
            calls.append((name, *[str(a) for a in paths]))
            return None
        monkeypatch.setattr(owner, name, call)

    def refuse_process(owner, name):
        def call(*args, **kwargs):
            calls.append((name, *[str(a) for a in args]))
            raise AssertionError(f"{name} was called")
        monkeypatch.setattr(owner, name, call)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(os, "system", lambda cmd: calls.append(cmd) or 0)
    monkeypatch.setattr(live.shutil, "which", lambda name, *a, **k: calls.append(name) or None)
    for name in ("unlink", "remove", "rmdir", "mkdir", "makedirs"):
        guard_fs(os, name)
    for name in ("replace", "rename", "symlink"):
        guard_fs(os, name, 2)
    guard_fs(shutil, "rmtree")
    for name in ("copytree", "copy", "copy2", "move"):
        guard_fs(shutil, name, 2)
    for name in ("write_text", "write_bytes", "unlink", "mkdir", "rmdir"):
        guard_fs(Path, name)
    for name in ("rename", "replace", "symlink_to"):
        guard_fs(Path, name, 2)
    for name in [n for n in dir(os) if n.startswith(("exec", "spawn", "posix_spawn"))
                 or n in ("fork", "forkpty")]:
        if callable(getattr(os, name)):
            refuse_process(os, name)
    return calls


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    out = tmp_path / "evidence"
    monkeypatch.setattr(live, "EVIDENCE", out)
    monkeypatch.setattr(loopback, "EVIDENCE", out)
    return out


def _good_marker(marker, monkeypatch, mode=0o644):
    marker.write_text("disposable\n")
    marker.chmod(mode)
    monkeypatch.setattr(dh, "ROOT_UID", os.getuid())


# -- the marker -------------------------------------------------------------------

def test_missing_marker_refuses_and_says_what_and_how(marker):
    refusal = dh.disposable_host_refusal("the fim-* accounts")
    assert f"{marker} does not exist" in refusal
    assert "would delete the fim-* accounts" in refusal
    assert "run-in-host.sh" in refusal
    assert "install -m 0644 -o root -g root /dev/null /etc/hfim-disposable-host" in refusal


def test_marker_not_owned_by_root_refuses(marker):
    marker.write_text("x\n")
    marker.chmod(0o644)
    if os.getuid() == 0:
        pytest.skip("run as root: a file of tmp_path is root's")
    assert "not by root" in dh.disposable_host_refusal("x")


def test_marker_writable_by_others_refuses(marker, monkeypatch):
    _good_marker(marker, monkeypatch, mode=0o666)
    assert "writable by others (mode 0666)" in dh.disposable_host_refusal("x")
    marker.chmod(0o664)
    assert "writable by others (mode 0664)" in dh.disposable_host_refusal("x")


def test_marker_that_is_a_link_refuses(marker, monkeypatch, tmp_path):
    target = tmp_path / "target"
    target.write_text("x\n")
    target.chmod(0o644)
    marker.symlink_to(target)
    monkeypatch.setattr(dh, "ROOT_UID", os.getuid())
    assert "not a regular file" in dh.disposable_host_refusal("x")


def test_marker_directory_refuses(marker, monkeypatch):
    marker.mkdir()
    monkeypatch.setattr(dh, "ROOT_UID", os.getuid())
    assert "not a regular file" in dh.disposable_host_refusal("x")


def test_good_marker_lets_through(marker, monkeypatch):
    _good_marker(marker, monkeypatch)
    assert dh.disposable_host_refusal("x") is None
    dh.require_disposable_host("x")
    dh.skip_unless_disposable_host("x")


def test_an_environment_variable_does_not_replace_the_marker(monkeypatch):
    for name in ("HFIM_TEST_HOST_RUN", "HFIM_TEST_EVIDENCE", "HFIM_DISPOSABLE_HOST"):
        monkeypatch.setenv(name, "1")
    with pytest.raises(dh.NotDisposableHost):
        dh.require_disposable_host("x")


# -- the sites: nothing runs, nothing is written ------------------------------

def test_reset_server_raises_before_any_command(launched, evidence):
    with pytest.raises(dh.NotDisposableHost) as err:
        live.reset_server()
    assert live.SERVER_STATE in str(err.value)
    assert launched == []
    assert not evidence.exists()


def test_reset_server_refuses_a_wrong_marker(marker, launched):
    marker.write_text("x\n")
    marker.chmod(0o666)
    with pytest.raises(dh.NotDisposableHost, match="writable by others|not by root"):
        live.reset_server()
    assert launched == []


def test_reset_native_raises_before_any_command(launched):
    with pytest.raises(dh.NotDisposableHost) as err:
        native_host.reset_native()
    assert "systemd units" in str(err.value)
    assert launched == []


def test_sh_refuses_every_command(launched):
    for cmd in ("userdel fim-member1", ["docker", "rm", "-f", "fim-redis"],
                "rm -rf /srv/hfim/fim"):
        with pytest.raises(dh.NotDisposableHost):
            live.sh(cmd, check=False)
    with pytest.raises(dh.NotDisposableHost):
        live.hfim("server", "install")
    assert launched == []


def test_sh_runs_on_a_marked_host(marker, monkeypatch, launched):
    _good_marker(marker, monkeypatch)
    live.sh(["true"])
    assert launched == [["true"]]


def test_live_session_skips_before_host_txt(launched, evidence):
    with pytest.raises(pytest.skip.Exception) as skip:
        live.check_test_host()
    text = str(skip.value)
    assert "not marked disposable" in text
    assert live.SERVER_STATE in text
    assert "install -m 0644 -o root -g root /dev/null" in text
    assert launched == []
    assert not evidence.exists()


def test_live_autouse_fixture_skips(launched, evidence):
    with pytest.raises(pytest.skip.Exception):
        next(live.test_host.__wrapped__())
    assert launched == []
    assert not evidence.exists()


def test_live_session_checks_the_marker_before_docker(marker, monkeypatch, launched, evidence):
    """With the marker the session goes on to its own checks: the guard
    is what skipped it, not a missing docker."""
    _good_marker(marker, monkeypatch)
    with pytest.raises(pytest.fail.Exception, match="docker is not installed"):
        live.check_test_host()
    assert launched == ["docker"]
    assert not evidence.exists()


def test_loopback_stack_skips_before_host_txt(launched, evidence):
    with pytest.raises(pytest.skip.Exception) as skip:
        next(loopback.stack.__wrapped__())
    text = str(skip.value)
    assert live.SERVER_STATE in text and str(loopback.CLIENTS) in text
    assert launched == []
    assert not evidence.exists()


def test_loopback_bring_up_raises(launched, evidence):
    with pytest.raises(dh.NotDisposableHost):
        loopback.bring_up()
    assert launched == []
    assert not evidence.exists()


def test_launched_records_deletes_and_renames(launched, tmp_path):
    """The recorder itself: changes outside tmp_path are recorded, not done."""
    os.replace("/usr/bin/python3.11.removed", "/usr/bin/python3.11")
    shutil.rmtree("/var/tmp/hfim-server-x")
    Path("/etc/pip.conf").write_text("x")
    (tmp_path / "mine").write_text("real")
    assert launched == [("replace", "/usr/bin/python3.11.removed", "/usr/bin/python3.11"),
                        ("rmtree", "/var/tmp/hfim-server-x"),
                        ("write_text", "/etc/pip.conf")]
    assert (tmp_path / "mine").read_text() == "real"
    with pytest.raises(AssertionError):
        os.execv("/bin/true", ["true"])


def test_native_python_restore_raises_before_any_rename(launched, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)    # as on a host after the test
    monkeypatch.setattr(os.path, "islink", lambda p: True)
    with pytest.raises(dh.NotDisposableHost) as err:
        native_python._restore()
    assert "/usr/bin/python3.11" in str(err.value)
    assert launched == []


def test_native_python_server_fixture_raises_before_restore(launched, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)
    with pytest.raises(dh.NotDisposableHost):
        next(native_python.server.__wrapped__())
    assert launched == []


def test_write_plan_raises_before_writing(launched):
    with pytest.raises(dh.NotDisposableHost):
        live.write_plan({"version": 1})
    assert launched == []


def test_bumped_checkout_raises_before_deleting(launched, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)    # old copies are there
    with pytest.raises(dh.NotDisposableHost):
        live.bumped_checkout("9.9.9")
    assert launched == []


def test_prepare_host_raises_before_apt_and_pip_conf(launched):
    with pytest.raises(dh.NotDisposableHost) as err:
        native_host.prepare_host()
    assert "systemd units" in str(err.value)
    assert launched == []
