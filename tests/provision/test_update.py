# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim server update`: Drain, Release Switch, Health Check, Rollback."""

import json
import os

from fim.provision import EXIT_DRAIN_TIMEOUT, EXIT_REFUSED, EXIT_ROLLED_BACK
from fim.provision.forms.fake import Load
from fim.provision.plan import LOCK_PATH

from .conftest import CORE

OLD = f"core-{CORE}+server-1.2.0+py3.11"
NEW = "core-1.12.0+server-1.2.0+py3.11"


def _link(box):
    return os.readlink(box.p("/opt/hfim/.venv"))


def _lock(box):
    return json.loads(box.p(LOCK_PATH).read_text())


def test_switch_only_after_drain_and_idle_with_timeout(box):
    assert box.install("native") == 0
    marker = box.p("/etc/hfim/drain/ana")

    # 1. A Job runs for 20 more minutes: the switch waits for Idle.
    seen = []
    box.host.load["ana"] = lambda t: (seen.append(marker.exists()) or
                                      Load(running=1 if t < 1200 else 0))
    assert box.update(core="1.12.0") == 0, box.text
    assert box.clock.t >= 1200 and all(seen)            # drained the whole wait
    assert box.text.index("ana is Idle") < box.text.index("Release Switch")
    assert _link(box).endswith(f"{NEW}/venv") and not marker.exists()

    # 2. At the drain_minutes limit: markers go, nothing changes, exit 5.
    box.edit_plan(drain_minutes=30)
    box.host.load["ana"] = lambda t: Load(running=1)
    start = box.clock.t
    assert box.update(core="1.12.1") == EXIT_DRAIN_TIMEOUT, box.text
    assert box.clock.t - start >= 30 * 60
    assert _link(box).endswith(f"{NEW}/venv") and _lock(box)["active"] == NEW
    assert not marker.exists()
    assert "nothing was changed" in box.text

    # 3. --force cancels every Submission that is not terminal, prints it, goes on.
    box.host.load["ana"] = lambda t: Load(running=1, active=["sub-9"])
    assert box.update(core="1.12.1", force=True) == 0, box.text
    assert "cancelled Submission sub-9 (account ana)" in box.text
    assert box.text.index("cancelled Submission sub-9") < box.text.index("Release Switch")
    assert _lock(box)["active"] == "core-1.12.1+server-1.2.0+py3.11"


def test_failed_health_rolls_back_exit4(box):
    assert box.install("native") == 0
    box.host.broken.add(NEW)                        # the new Gateway never sees a worker
    assert box.update(core="1.12.0") == EXIT_ROLLED_BACK
    assert "Health Check failed for account ana" in box.text
    assert "journalctl -u fim-gateway@ana.service" in box.text
    assert _link(box).endswith(f"{OLD}/venv")
    lock = _lock(box)
    assert lock["active"] == OLD
    assert next(r for r in lock["releases"] if r["id"] == NEW)["state"] == "broken"
    assert box.host.accounts["ana"].release == OLD           # restarted on the old one
    assert box.clock.t >= 60                                   # waited the full minute
    assert not box.p("/etc/hfim/drain/ana").exists()


def test_switch_only_to_staged_verified_release(box):
    assert box.install("native") == 0
    box.host.import_fail.add(NEW)
    assert box.update(core="1.12.0") == EXIT_REFUSED
    assert "does not import fim and hfim_server" in box.text
    assert _link(box).endswith(f"{OLD}/venv") and _lock(box)["active"] == OLD
    assert "Release Switch" not in box.text and "draining" not in box.text
    # The interpreter of the release must run: a staged release whose
    # interpreter is gone is staged again, not switched to.
    box.host.import_fail.clear()
    os.remove(box.p(f"/opt/hfim/releases/{NEW}/venv/bin/python3"))
    assert box.update(core="1.12.0") == 0, box.text
    assert "staged Server Release " + NEW in box.text and _lock(box)["active"] == NEW


def test_measurement_version_line_before_drain(box):
    assert box.install("native") == 0
    lock = _lock(box)
    for r in lock["releases"]:
        r["measurement"] = 1
    box.p(LOCK_PATH).write_text(json.dumps(lock))
    assert box.update(core="1.12.0") == 0, box.text
    lines = [l for l in box.lines if "the next Submissions measure new Goldens" in l]
    assert len(lines) == 1
    assert box.text.index(lines[0]) < box.text.index("draining ana")


def test_members_update_line_after_switch(box):
    assert box.install("native") == 0
    assert box.update(core="1.12.0") == 0, box.text
    line = "Members: run `hfim update v1.12.0` on each Local Machine"
    assert line in box.text
    assert box.text.index("Release Switch") < box.text.index(line)
    # Same pair: no switch, no line, the plan only.
    assert box.update(core="1.12.0") == 0
    assert "applying the plan only" in box.text and line not in box.text


def test_unknown_work_refuses_update_and_lifts_drain(box, monkeypatch):
    from fim.provision.probe import ProbeError
    assert box.install("native") == 0
    def unavailable(_):
        raise ProbeError("unavailable")
    monkeypatch.setattr(box.host.probe, "health", unavailable)
    assert box.update(core="1.12.0") == EXIT_REFUSED
    assert "cannot confirm ana is idle" in box.text
    assert _lock(box)["active"] == OLD
    assert _link(box).endswith(f"{OLD}/venv")
    assert not box.p("/etc/hfim/drain/ana").exists()


def test_rollback_after_partial_restart_restores_each_account_and_files(box, monkeypatch):
    from fim.provision import Refused
    from fim.provision.plan import account_env
    assert box.install("native") == 0
    p = box.plan()
    p["access"]["accounts"] = True
    p["accounts"]["bea"] = {"workers": 1}
    box.write_plan(p)
    assert box.install() == 0, box.text
    saved = box.p(account_env("ana")).read_bytes()
    restart = box.host.form.restart_account
    def interrupt_second(name):
        if name == "bea" and _link(box).endswith(f"{NEW}/venv"):
            box.p(account_env("ana")).write_text("FIM_IMAGE=unexpected\n")
            raise Refused("simulated restart failure on second account")
        restart(name)
    monkeypatch.setattr(box.host.form, "restart_account", interrupt_second)
    assert box.update(core="1.12.0") == EXIT_ROLLED_BACK, box.text
    assert box.p(account_env("ana")).read_bytes() == saved
    assert all(a.release == OLD for a in box.host.accounts.values())
    assert _lock(box)["healthy"] == OLD and not _lock(box)["running"]
    assert not box.p("/etc/hfim/provision/release-switch.json").exists()


def test_interrupted_switch_resumes_previous_release_under_lock(box, monkeypatch):
    from fim.provision.switch_recovery import JOURNAL
    assert box.install("native") == 0
    restart = box.host.form.restart_account
    def power_loss(name):
        raise SystemExit("power loss after link switch")
    monkeypatch.setattr(box.host.form, "restart_account", power_loss)
    import pytest
    with pytest.raises(SystemExit):
        box.update(core="1.12.0")
    assert box.p(JOURNAL).is_file() and box.p("/etc/hfim/drain/ana").is_file()
    monkeypatch.setattr(box.host.form, "restart_account", restart)
    assert box.install() == EXIT_ROLLED_BACK, box.text
    assert _link(box).endswith(f"{OLD}/venv") and _lock(box)["healthy"] == OLD
    assert not box.p("/etc/hfim/drain/ana").exists() and not box.p(JOURNAL).exists()


def test_sdk_same_version_replacement_waits_for_idle_and_is_restored_on_rollback(box):
    from fim.provision.sdk import COMMIT_FILE, sdk_dir
    assert box.install("native") == 0
    sdk_commit = box.p(sdk_dir("1.0.0")) / COMMIT_FILE
    old = sdk_commit.read_text()
    box.sdk.entry["commit"] = "dead" * 10
    box.host.broken.add(NEW)
    def load(t):
        if t < 30:
            assert sdk_commit.read_text() == old
            return Load(running=1)
        return Load()
    box.host.load["ana"] = load
    assert box.update(core="1.12.0") == EXIT_ROLLED_BACK, box.text
    assert sdk_commit.read_text() == old
    assert _lock(box)["sdk"]["commit"] == old.strip()


def test_incomplete_health_cannot_be_used_as_idle(monkeypatch):
    import pytest
    from fim.provision.probe import SocketProbe, ProbeError
    probe = SocketProbe()
    base = dict(queued=0, running=0, workers_live=1, draining=True, active=[], unfetched=[])
    for bad in (dict(base, queue_error="Redis down"), dict(base, ledger_error="cannot read"),
                dict(base, queued=None), dict(base, workers_live=False), {}, []):
        monkeypatch.setattr(probe, "_call", lambda *args: bad)
        with pytest.raises(ProbeError):
            probe.health("ana")
    monkeypatch.setattr(probe, "_call", lambda *args: dict(base, active=["unfinished"]))
    assert not probe.health("ana").idle
