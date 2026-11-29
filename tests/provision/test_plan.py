# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Server Plan and the Access Policy (fake host, stub hfim-server)."""

import yaml

from fim.provision import EXIT_REFUSED
from fim.provision.plan import PLAN_PATH, account_env

from .conftest import copy_stub, snapshot


def _plan(members=None, **access):
    a = {"accounts": False, "identity": True, "port": None}
    a.update(access)
    return {"version": 1, "form": "native", "access": a,
            "accounts": members or {"ana": {"workers": 2}},
            "simulators": [], "ssh_tunnel": False, "drain_minutes": 30}


def test_accounts_without_identity_refused_before_change(box):
    box.write_plan(_plan({"ana": {"workers": 2}, "member1": {"workers": 2}},
                         accounts=True, identity=False))
    before = snapshot(box.root)
    assert box.install() == EXIT_REFUSED
    assert "accounts: true with identity: false" in box.text
    assert snapshot(box.root) == before
    assert box.host.privilege.calls == []


def test_account_name_refused_before_change(box):
    for bad in ("ana-maria", "Ana", "a", "1ana"):
        box.write_plan(_plan({bad: {"workers": 1}}))
        before = snapshot(box.root)
        assert box.install() == EXIT_REFUSED, bad
        assert f"accounts.{bad}" in box.text and "^[a-z][a-z0-9]{1,30}$" in box.text
        assert snapshot(box.root) == before
    assert box.host.privilege.calls == []


def test_one_enabled_account_without_isolation_and_one_per_account_with_it(box):
    assert box.install("native") == 0
    assert [n for n, a in box.host.accounts.items() if a.enabled] == ["ana"]

    box.edit_plan(access={"accounts": True, "identity": True, "port": None},
                  accounts={"ana": {"workers": 2}, "member1": {"workers": 2},
                            "bob": {"workers": 1}})
    assert box.install() == 0, box.text
    assert sorted(n for n, a in box.host.accounts.items() if a.enabled) == ["ana", "bob", "member1"]

    box.edit_plan(accounts={"ana": {"workers": 2}, "member1": {"workers": 2}})
    assert box.install() == 0, box.text
    assert sorted(n for n, a in box.host.accounts.items() if a.enabled) == ["ana", "member1"]
    ledger = box.p("/srv/hfim/users/member1/.fim-stage/fim.db")
    ledger.parent.mkdir(parents=True)
    ledger.write_text("member1 ledger")

    box.edit_plan(access={"accounts": False, "identity": True, "port": None},
                  accounts={"ana": {"workers": 2}})
    assert box.install() == 0, box.text
    assert [n for n, a in box.host.accounts.items() if a.enabled] == ["ana"]
    # A disabled account loses its units, Redis user and env file; its
    # User Base and Ledger stay.
    assert not box.p("/etc/hfim/member1.redis").exists()
    assert not box.p(account_env("member1")).exists()
    assert ledger.read_text() == "member1 ledger"


def test_port_without_public_endpoint_refused(box):
    box.write_plan(_plan(port="127.0.0.1:8443"))
    before = snapshot(box.root)
    assert box.install() == EXIT_REFUSED
    assert "public_endpoint" in box.text
    assert "hfim-server@1.2.0" in box.text
    assert snapshot(box.root) == before


def test_open_port_non_loopback_warns_and_goes_on(tmp_path, make_box):
    pkg = copy_stub(tmp_path)
    manifest = yaml.safe_load((pkg / "manifest.yaml").read_text())
    manifest["components"]["public_endpoint"] = {"per": "server"}
    unit = "deploy/systemd/fim-public_endpoint.service"
    manifest["forms"]["native"]["units"].append(unit)
    (pkg / unit).write_text("[Service]\nExecStart=/bin/true\n")
    (pkg / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    box = make_box(package_dir=pkg)
    box.write_plan(_plan(identity=False, port="0.0.0.0:8443"))
    assert box.install() == 0, box.text
    warnings = [line for line in box.lines if line.startswith("warning:")]
    assert len(warnings) == 1 and "0.0.0.0:8443" in warnings[0]
    assert box.host.accounts["ana"].enabled


def test_missing_machine_toolchain_refused(box):
    data = _plan()
    data["machine_env"] = {"ZEPHYR_BASE": "/opt/zephyrproject/zephyr"}
    box.write_plan(data)
    before = snapshot(box.root)
    assert box.install() == EXIT_REFUSED
    assert "/opt/zephyrproject/zephyr" in box.text and "machine_env.ZEPHYR_BASE" in box.text
    assert snapshot(box.root) == before
    # Once the toolchain is there the same plan installs, and the Machine
    # Environment reaches the account content.
    (box.p("/opt/zephyrproject/zephyr")).mkdir(parents=True)
    assert box.install() == 0, box.text
    assert "ZEPHYR_BASE=/opt/zephyrproject/zephyr" in box.p(account_env("ana")).read_text()


def test_root_without_sudo_user_default_account_hfim(make_box):
    box = make_box(environ={"USER": "root"}, euid=0)
    assert box.install("native") == 0, box.text
    assert list(box.plan()["accounts"]) == ["hfim"]
    assert "fim-hfim" in box.text
    assert box.host.accounts["hfim"].enabled


def test_docker_on_macos_refused(make_box):
    from fim.provision.forms.fake import linux_facts
    facts = linux_facts()
    facts.linux, facts.systemd, facts.docker_desktop = False, False, True
    box = make_box(facts=facts, environ={"USER": "ana"}, euid=501)
    before = snapshot(box.root)
    assert box.install("docker") == EXIT_REFUSED
    assert "need Linux" in box.text
    assert "port: 127.0.0.1:8443" in box.text and "identity: false or true" in box.text
    assert snapshot(box.root) == before
    assert not box.p(PLAN_PATH).exists()
