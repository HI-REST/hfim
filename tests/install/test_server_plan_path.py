# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Server Plan is found in one place, and the install tests never see the host's.

On a Server, `/etc/hfim/server.yaml` exists. Commands that asked for it by
that literal path made every install test run there judge the host's own
Server: `hfim doctor` printed its plan and its stopped containers, and the
tests that expect nothing missing failed. HFIM_SERVER_PLAN moves the plan,
and the `machine` fixture points it into tmp_path.
"""

import json

import fim.provision.plan as plan_module
from fim.provision.plan import PLAN_PATH, server_plan_path
from tests.install.conftest import machine, packages, run  # noqa: F401  (fixtures)

LAB_PLAN = """version: 1
form: native
access: {accounts: true, identity: true, port: null}
accounts:
  lab: {workers: 2}
simulators: [hfim-sim-qemu]
"""


def _host_plan(machine, monkeypatch):
    """This host is a Server: its default plan path holds a plan."""
    host = machine.tmp / "host" / "etc" / "fim" / "server.yaml"
    host.parent.mkdir(parents=True)
    host.write_text(LAB_PLAN)
    monkeypatch.setattr(plan_module, "PLAN_PATH", str(host))
    return host


def _doctor_server(capsys):
    rc, out, _ = run(capsys, "doctor", "--json")
    return rc, json.loads(out)["server"]


def test_the_default_is_the_server_plan_path(monkeypatch):
    monkeypatch.delenv("HFIM_SERVER_PLAN", raising=False)
    assert server_plan_path() == PLAN_PATH == "/etc/hfim/server.yaml"
    assert server_plan_path("/etc/hfim/server.yaml") == "/etc/hfim/server.yaml"


def test_the_variable_moves_the_plan(monkeypatch, tmp_path):
    monkeypatch.setenv("HFIM_SERVER_PLAN", str(tmp_path / "server.yaml"))
    assert server_plan_path() == str(tmp_path / "server.yaml")
    assert server_plan_path("/etc/hfim/server.yaml") == str(tmp_path / "server.yaml")


def test_doctor_reads_the_hosts_plan_without_the_variable(machine, capsys, monkeypatch):
    """What a test on a Server saw before: the host's plan, judged."""
    _host_plan(machine, monkeypatch)
    monkeypatch.delenv("HFIM_SERVER_PLAN")
    rc, server = _doctor_server(capsys)
    assert server is not None and server["lines"][0] == "server:"
    assert rc == 1


def test_a_local_machine_on_a_server_host_does_not_see_the_hosts_plan(machine, capsys,
                                                                      monkeypatch):
    _host_plan(machine, monkeypatch)
    rc, server = _doctor_server(capsys)
    assert (rc, server) == (0, None)
    rc, out, _ = run(capsys, "doctor")
    assert "server:" not in out


def test_the_variable_names_a_server(machine, capsys, monkeypatch):
    machine.server_plan.parent.mkdir(parents=True)
    machine.server_plan.write_text(LAB_PLAN)
    rc, server = _doctor_server(capsys)
    assert server["lines"][1] == (f"  plan {machine.server_plan}: form native, "
                                  f"access account isolation, accounts lab")
