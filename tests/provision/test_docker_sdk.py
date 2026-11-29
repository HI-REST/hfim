# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Mount a versioned host SDK registry without hiding image-built simulators."""
import json
from types import SimpleNamespace

import pytest

from fim.provision import Refused
from fim.provision.commands import sdk_mount_repairs
from fim.provision.drain import DrainCoordinator
from fim.provision.forms.docker import DockerForm
from fim.provision.lock import ServerLock
from fim.provision.package import load_package
from fim.provision.plan import MACHINE_HOME, default_plan
from fim.provision.privilege import FakePrivilege, Result
from fim.provision.probe import ProbeError
from fim.provision.steps import FakeClock

from .conftest import copy_stub


def test_enables_declared_fragment_only_for_a_plan_with_sdk(tmp_path):
    package = load_package(copy_stub(tmp_path))
    form = DockerForm(FakePrivilege(tmp_path / "host"), package)
    plan = default_plan("docker", "ana", 2)
    with pytest.raises(Refused, match="does not support the Docker SDK"):
        form.use_plan(plan)
    spec = package.form("docker")
    fragment = package.checkout / "sdk-compose.yaml"
    spec["sdk_compose"] = fragment.name
    with pytest.raises(Refused, match="missing"):
        form.use_plan(plan)
    fragment.write_text("services: {}\n")
    form.use_plan(plan)
    assert str(fragment) in form._compose("fim-ana", "up", "-d")
    plan.sdk = False
    form.use_plan(plan)
    assert str(fragment) not in form._compose("fim-ana", "up", "-d")
    del spec["sdk_compose"]
    form.use_plan(plan)  # old server packages continue to work without an SDK


def test_missing_readonly_mount_on_existing_worker_is_a_scoped_repair(tmp_path):
    package = load_package(copy_stub(tmp_path))
    fragment = package.checkout / "sdk-compose.yaml"
    package.form("docker")["sdk_compose"] = fragment.name
    fragment.write_text("services: {}\n")
    directory = f"{MACHINE_HOME}/sdk"
    mount = {"Type": "bind", "Source": directory, "Destination": directory, "RW": False}
    mounts = {f"{account}-{service}": [dict(mount)]
              for account in ("fim-ana", "fim-bob") for service in ("gateway", "worker")}
    def docker(call):
        argv = call.argv
        if argv[:2] == ["docker", "inspect"]:
            return Result(0, json.dumps(mounts[argv[-1]]))
        assert "ps" in argv and "-q" in argv
        return Result(0, argv[argv.index("-p") + 1] + "-" + argv[-1])

    form = DockerForm(FakePrivilege(tmp_path / "host", handler=docker), package)
    plan = default_plan("docker", "ana", 2)
    plan.accounts["bob"] = plan.accounts["ana"]
    form.use_plan(plan)
    lock = ServerLock({"accounts": {k: {"state": "enabled"} for k in plan.accounts}})
    srv = SimpleNamespace(form=form)
    assert sdk_mount_repairs(srv, plan, lock) == []
    mounts["fim-bob-worker"] = []
    assert sdk_mount_repairs(srv, plan, lock) == ["bob"]
    mounts["fim-bob-worker"] = [dict(mount, RW=True)]
    assert "read-only SDK registry" in form.sdk_mount_problems("bob")[0]
    plan.sdk = False
    form.use_plan(plan)
    assert sdk_mount_repairs(srv, plan, lock) == ["ana", "bob"]


def test_sdk_repair_cannot_assume_an_unreachable_gateway_is_idle(tmp_path):
    class Offline:
        def health(self, name):
            raise ProbeError("socket unavailable")
        def cancel(self, name):
            raise ProbeError("socket unavailable")

    drain = DrainCoordinator(FakePrivilege(tmp_path), Offline(), FakeClock(), 2, False)
    drain.start(["ana"])
    with pytest.raises(Refused, match="cannot confirm ana is idle"):
        drain.wait_idle(worker_stopped=lambda _: True)
    drain.force = True
    with pytest.raises(Refused, match="cannot confirm ana is idle"):
        drain.wait_idle(worker_stopped=lambda _: False)
    drain.wait_idle(worker_stopped=lambda _: True)
