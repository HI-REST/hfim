# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Repair the socket directory independently of the running Docker fleet."""

from types import SimpleNamespace

import pytest

from fim.provision import Refused
from fim.provision.commands import repair_runtime_before_drain
from fim.provision.forms.docker import DockerForm
from fim.provision.package import load_package
from fim.provision.plan import parse_plan
from fim.provision.privilege import FakePrivilege, Result
from fim.provision.probe import ProbeError
from fim.provision.steps import FakeClock

from .conftest import STUB_SERVER


@pytest.fixture
def host(tmp_path):
    package = load_package(STUB_SERVER)
    package.forms["docker"].update(runtime_directory="socket-dir", redis_user="redis-user")
    current = {"ready": False}

    def handle(call):
        if call.argv[0] == str(package.checkout / "socket-dir"):
            if call.argv[1] == "check":
                return Result(0 if current["ready"] else 1)
            current["ready"] = call.argv[1] == "ensure"
        return Result(0)

    privilege = FakePrivilege(tmp_path, handler=handle)
    form = DockerForm(privilege, package, "test-image")
    plan = parse_plan({"accounts": {"ana": {"workers": 1}}, "form": "docker"})
    return privilege, form, plan


def test_missing_boot_rule_repairs_without_restarting_a_fleet(host):
    p, form, plan = host
    step, = form.runtime_directory_steps(plan)
    assert not step.check()
    step.change()
    assert step.check()
    assert [call.argv[1:] for call in p.calls] == [
        [verb, "ana", "0750", "fim-users"] for verb in ("check", "ensure", "check")
    ]
    form.disable_account("ana")
    assert not step.check()
    assert ["remove", "ana"] in [c.argv[1:] for c in p.calls]


def test_packages_without_runtime_helper_keep_their_install_behavior(host):
    p, form, plan = host
    del form.package.forms["docker"]["runtime_directory"]
    assert form.runtime_directory_steps(plan) == []
    assert form.installed_runtime_directory_step("ana") is None
    assert p.calls == []


def test_combined_repair_waits_for_existing_gateway_without_changing_its_policy(host):
    p, form, _ = host
    # The requested plan uses the shared group. The active installation
    # still isolates each account until that change is drained.
    p.write("/etc/hfim/ana.env", b"FIM_RUNDIR_MODE=0700\nFIM_SOCKET_GROUP=\n")
    clock = FakeClock()

    def health(name):
        assert name == "ana"
        if clock.now() < 3:
            raise ProbeError("gateway restarting")

    srv = SimpleNamespace(form=form, clock=clock, probe=SimpleNamespace(health=health),
                          dry_run=False, force=False, out=lambda line: None)
    repair_runtime_before_drain(srv, ["ana", "ana"])
    assert clock.now() == 3
    assert [c.argv[1:] for c in p.calls if c.argv[0].endswith("/socket-dir")] == [
        [verb, "ana", "0700", ""] for verb in ("check", "ensure")
    ]
    assert all(c.argv[0] != "docker" for c in p.calls)


def test_repair_with_unreachable_gateway_refuses_to_proceed(host):
    p, form, _ = host
    p.write("/etc/hfim/ana.env", b"FIM_RUNDIR_MODE=0700\nFIM_SOCKET_GROUP=\n")

    def offline(name):
        raise ProbeError("gateway unavailable")

    srv = SimpleNamespace(form=form, clock=FakeClock(), probe=SimpleNamespace(health=offline),
                          dry_run=False, force=False, out=lambda line: None)
    with pytest.raises(Refused, match="still does not answer"):
        repair_runtime_before_drain(srv, ["ana"])
    assert srv.clock.now() == 75
