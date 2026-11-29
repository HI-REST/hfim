# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim server install` on the fake host."""

import fcntl
import json
import os
import subprocess

import pytest
import yaml

from fim.provision import EXIT_PREREQUISITES, EXIT_REFUSED, Refused
from fim.provision.doctor import server_section
from fim.provision.forms.fake import Load, linux_facts
from fim.provision.plan import (
    ACCOUNT_INPUT, ADMIN_SECRET, LOCK_PATH, MACHINE_LOCK, PLAN_PATH, SSHD_DROPIN,
    account_env, account_secret,
)
from fim.provision.privilege import SudoPrivilege

from .conftest import CORE, Box, changing_calls, snapshot

RID = f"core-{CORE}+server-1.2.0+py3.11"


def _lock(box):
    return json.loads(box.p(LOCK_PATH).read_text())


def test_first_install_writes_default_plan_and_doctor_passes(box):
    assert box.install("native") == 0, box.text
    plan = box.plan()
    assert plan["form"] == "native"
    assert plan["access"] == {"accounts": False, "identity": True, "port": None}
    assert plan["accounts"] == {"ana": {"workers": 7}}          # cpu_count 8 - 1
    assert plan["simulators"] == ["hfim-sim-qemu"] and plan["ssh_tunnel"] is True
    assert plan["drain_minutes"] == 30
    assert box.sims.installed == ["hfim-sim-qemu"]
    assert box.host.accounts["ana"].enabled
    assert "ana" in box.host.groups["fim-users"]      # the Admin Account can submit
    dropin = box.p("/etc/systemd/system/fim-gateway@ana.service.d/50-access.conf").read_text()
    assert "Group=fim-users" in dropin and "RuntimeDirectoryMode=0750" in dropin
    assert "FIM_SOCKET_MODE=660" in box.p(ACCOUNT_INPUT).read_text()
    assert os.readlink(box.p("/opt/hfim/.venv")) == f"/opt/hfim/releases/{RID}/venv"
    out = []
    assert server_section(box.host.privilege, box.host.probe, box.host.form,
                          cpu_count=8, out=out.append), "\n".join(out)


def test_unchanged_plan_is_nothing_to_do(box):
    assert box.install("native") == 0
    before = snapshot(box.root)
    calls, events = len(box.host.privilege.calls), list(box.host.events)
    assert box.install() == 0
    assert box.lines == ["nothing to do"]
    assert snapshot(box.root) == before
    # Only reads (unit state, the Redis user, the Feeder Venv), no restart.
    assert changing_calls(box.host.privilege.calls[calls:]) == []
    assert box.host.events == events


def test_release_pair_recorded_and_core_range_refused(box, tmp_path):
    seen = []
    handle = box.host.handle

    def spy(call):
        if call.argv and call.argv[0] == str(box.package.file("native", "account")):
            seen.append(_lock(box))       # the lock as the first unit uses the release
        return handle(call)

    box.host.privilege.handler = spy
    assert box.install("native") == 0
    entry = next(r for r in seen[0]["releases"] if r["id"] == RID)
    assert entry["core"] == CORE and entry["server"] == "1.2.0"
    assert seen[0]["active"] == RID

    other = Box(tmp_path / "second", core="2.0.0")
    before = snapshot(other.root)
    assert other.install("native") == EXIT_REFUSED
    assert "hfim >=1.11,<1.13" in other.text and "2.0.0" in other.text
    assert snapshot(other.root) == before
    assert other.host.privilege.calls == []


def test_account_without_redis_user_not_started(box):
    box.host.no_redis_user.add("ana")
    assert box.install("native") == EXIT_REFUSED
    assert "no Redis user of its own" in box.text
    assert "shared Redis password is never used" in box.text
    assert not box.host.accounts["ana"].enabled            # stopped again
    assert _lock(box)["accounts"]["ana"]["state"] == "disabled"
    # Its env file is purged, so no unit can start it with the shared password.
    assert not box.p(account_env("ana")).exists()
    assert ("ana", "disable") in box.host.events


def test_every_missing_prerequisite_named_in_one_message(make_box):
    facts = linux_facts()
    facts.python, facts.python_venv, facts.git, facts.docker = None, False, False, False
    facts.sshd_dropins, facts.systemd = False, False
    facts.sim_build = ["ninja", "meson"]
    box = make_box(facts=facts)
    before = snapshot(box.root)
    assert box.install("native") == EXIT_PREREQUISITES
    for item in ("systemd as PID 1", "Python 3.11", "git", "Docker Engine",
                 "ninja, meson", "sshd_config.d"):
        assert item in box.text, item
    assert box.text.count("refused:") == 1
    assert snapshot(box.root) == before and box.host.privilege.calls == []


def test_no_root_and_no_sudo_refused_before_change(make_box):
    box = make_box(sudo_ok=False, environ={"USER": "ana"}, euid=1000)
    before = snapshot(box.root)
    assert box.install("native") == EXIT_PREREQUISITES
    assert "sudo -n needs a password" in box.text
    assert snapshot(box.root) == before and box.host.privilege.calls == []


def test_lock_written_per_step_and_resume(box):
    lock_states = []
    handle = box.host.handle

    def spy(call):
        if box.p(LOCK_PATH).exists():
            lock_states.append(json.loads(box.p(LOCK_PATH).read_text()))   # always whole
        return handle(call)

    box.host.privilege.handler = spy
    box.host.no_redis_user.add("ana")            # the command stops at the account step
    assert box.install("native") == EXIT_REFUSED
    stopped = _lock(box)
    assert stopped["running"] is True
    assert stopped["steps"][:3] == ["plan", f"release:{RID}", "activate"]
    assert "sshd" in stopped["steps"] and "account:ana" not in stopped["steps"]
    assert len({len(s["steps"]) for s in lock_states}) > 2         # one write per step
    assert not list(box.root.rglob("*.hfim-tmp"))                  # temp file + rename

    venvs = sum(1 for c in box.host.privilege.calls if c.argv[1:3] == ["-m", "venv"])
    box.host.no_redis_user.clear()
    assert box.install() == 0, box.text
    assert box.lines[0] == "resuming install after step sshd"
    assert box.sims.installed == ["hfim-sim-qemu"]                  # not installed twice
    assert sum(1 for c in box.host.privilege.calls if c.argv[1:3] == ["-m", "venv"]) == venvs
    assert _lock(box)["running"] is False and box.host.accounts["ana"].enabled


def test_no_secret_in_argv_env_lock_rendered_or_output(box, monkeypatch):
    assert box.install("native") == 0
    secrets = [box.p(ADMIN_SECRET).read_text().strip(),
               box.p(account_secret("ana")).read_text().strip()]
    assert oct(box.p(ADMIN_SECRET).stat().st_mode & 0o777) == "0o600"
    places = [" ".join(c.argv) + json.dumps(c.env) for c in box.host.privilege.calls]
    places += [box.p(p).read_text() for p in (account_env("ana"), LOCK_PATH, PLAN_PATH,
                                               ACCOUNT_INPUT, SSHD_DROPIN)]
    places += box.lines
    for secret in secrets:
        assert secret and not any(secret in place for place in places)

    # The sudo adapter hands a secret file to root through stdin, never argv.
    seen = []

    class Done:
        returncode, stdout, stderr = 0, b"", b""

    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append((argv, kw)) or Done())
    SudoPrivilege(box.root).write(ADMIN_SECRET, b"TOPSECRET-42", mode=0o600)
    assert seen and all(b"TOPSECRET-42" not in " ".join(a).encode() for a, _ in seen)
    assert seen[0][1]["input"] == b"TOPSECRET-42"


def test_release_source_can_be_cloned_without_an_ssh_agent(tmp_path, monkeypatch):
    from fim.provision.commands import find_checkout
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HFIM_PACKAGE_ORG", raising=False)
    calls = []

    def unavailable(command, env):
        calls.append(command)
        assert "SSH_AUTH_SOCK" not in env
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(Refused, match="could not clone"):
        find_checkout(None, {}, no_update=False, dry_run=False)
    assert calls == [["git", "clone", "https://github.com/HI-REST/hfim-server.git",
                      str(tmp_path / "hfim-server")]]


def test_second_install_waits_for_machine_lock_then_refuses(box):
    path = box.p(MACHINE_LOCK)
    path.write_text("")
    fd = os.open(str(path), os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        before = snapshot(box.root)
        assert box.install("native") == EXIT_REFUSED
        assert f"another hfim server command holds {MACHINE_LOCK}" in box.text
        assert 10.0 <= box.clock.t < 11.0
        assert snapshot(box.root) == before
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert box.install("native") == 0


def test_isolation_change_refuses_unfetched_without_force(box):
    assert box.install("native") == 0
    box.host.load["ana"] = lambda t: Load(unfetched=["sub-7"])
    box.edit_plan(access={"accounts": True, "identity": True, "port": None},
                  accounts={"ana": {"workers": 2}, "member1": {"workers": 2}})
    before = snapshot(box.root)
    assert box.install() == EXIT_REFUSED
    assert "sub-7 (account ana)" in box.text and "--force" in box.text
    assert "member1" not in box.host.accounts
    assert snapshot(box.root) == before

    # With --force the change goes on, after Drain and Idle: ana runs a Job
    # for 5 more minutes (a Submission that is not cancellable here).
    box.host.load["ana"] = lambda t: Load(running=1 if t < 300 else 0, unfetched=["sub-7"])
    assert box.install(force=True) == 0, box.text
    assert "left in its Ledger (--force): sub-7 (account ana)" in box.text
    assert box.clock.t >= 300
    assert box.text.index("draining ana") < box.text.index("apply the account ana")
    assert box.host.accounts["member1"].enabled and box.host.accounts["ana"].enabled
    assert not box.p("/etc/hfim/drain/ana").exists()
    assert not box.p("/etc/systemd/system/fim-gateway@ana.service.d/50-access.conf").exists()


def test_a_run_with_nothing_to_do_clears_a_running_lock(box):
    """A command that stopped leaves `running: true` with its finished steps.
    A later run with nothing left to do finished without saving the lock, so
    `running` stayed true and every install after it skipped those steps as
    done: a hand edit of an account's env file was never repaired (found
    administering the lab Server)."""
    from fim.provision.plan import account_env
    assert box.install("native") == 0
    lock = _lock(box)
    lock.update(running=True, command="install")
    box.p(LOCK_PATH).write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n")
    assert box.install() == 0, box.text
    assert _lock(box)["running"] is False
    env = box.p(account_env("ana"))
    env.write_text("hand edit\n")
    assert box.install() == 0, box.text
    assert env.read_text() != "hand edit\n"                  # repaired, not skipped
    assert _lock(box)["running"] is False
