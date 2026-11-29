# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What an administrator sees while an install runs and when it fails:
a step that takes minutes must not look hung, and a
failed account must point at something that holds the cause."""

import threading

import pytest

from fim.provision import Refused
from fim.provision.forms.native import NativeForm
from fim.provision.lock import ServerLock
from fim.provision.plan import AccountSettings, account_log
from fim.provision.privilege import FakePrivilege, Result
from fim.provision.steps import Provisioner, Step


def _provisioner(tmp_path, lines, heartbeat):
    return Provisioner(FakePrivilege(tmp_path), ServerLock({"form": "native"}), lines.append,
                       heartbeat=heartbeat)


def _step(change):
    return Step("simulator:hfim-sim-qemu", "install hfim-sim-qemu",
                check=lambda: False, change=change)


def test_a_long_step_says_it_is_still_running(tmp_path):
    lines = []
    beat = threading.Event()

    def out(line):
        lines.append(line)
        if "still running" in line:
            beat.set()

    prov = Provisioner(FakePrivilege(tmp_path), ServerLock({"form": "native"}), out,
                       heartbeat=0.01)
    prov.run("install", [_step(lambda: beat.wait(5))])
    assert beat.is_set()
    assert any(l.startswith("  still running simulator:hfim-sim-qemu (0m ") for l in lines)


def test_a_quick_step_prints_no_heartbeat(tmp_path):
    lines = []
    _provisioner(tmp_path, lines, 60).run("install", [_step(lambda: None)])
    assert not any("still running" in l for l in lines)


def test_the_heartbeat_stops_with_a_step_that_fails(tmp_path):
    before = threading.active_count()

    def fail():
        raise Refused("the build failed")

    with pytest.raises(Refused):
        _provisioner(tmp_path, [], 0.01).run("install", [_step(fail)])
    assert threading.active_count() == before


def test_a_dry_run_starts_no_heartbeat(tmp_path):
    lines = []
    prov = Provisioner(FakePrivilege(tmp_path), ServerLock({"form": "native"}), lines.append,
                       dry_run=True, heartbeat=0.001)
    prov.run("install", [_step(lambda: pytest.fail("a dry run changes nothing"))])
    assert lines[0] == "would install hfim-sim-qemu"


class _Package:
    checkout = "/checkout"

    def file(self, form, key):
        return f"/checkout/{key}.sh"


def _failing_form(tmp_path):
    def handler(call):
        return Result(1, "Created user fim-juan\n", "x" * 400 + "\nFailed to build pybullet\n")
    return NativeForm(FakePrivilege(tmp_path, handler=handler), _Package())


def test_a_failed_account_points_at_its_log_not_at_an_empty_journal(tmp_path):
    with pytest.raises(Refused) as exc:
        _failing_form(tmp_path).apply_account("juan", AccountSettings(workers=4), "/input")
    assert "journalctl" not in exc.value.fix
    assert account_log("juan") in exc.value.fix and "again" in exc.value.fix


def test_the_account_log_keeps_what_the_refusal_cuts(tmp_path):
    with pytest.raises(Refused):
        _failing_form(tmp_path).apply_account("juan", AccountSettings(workers=4), "/input")
    log = tmp_path / account_log("juan").lstrip("/")
    text = log.read_text()
    assert "Created user fim-juan" in text and "x" * 400 in text
    assert log.stat().st_mode & 0o777 == 0o600
