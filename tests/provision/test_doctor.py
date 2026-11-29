# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The server section of `hfim doctor`, Drift and the Concurrency Cap."""

from fim.provision.doctor import server_section
from fim.provision.plan import BACKUP_DIR, SSHD_DROPIN, account_env
from fim.utils.board import concurrency_cap, harts_per_injection

from .conftest import changing_calls, snapshot


def _doctor(box, cpu_count=8):
    out = []
    ok = server_section(box.host.privilege, box.host.probe, box.host.form,
                        cpu_count=cpu_count, out=out.append)
    return ok, out


def test_drift_reported_and_backed_up(box):
    assert box.install("native") == 0
    original = box.p(SSHD_DROPIN).read_text()
    box.p(SSHD_DROPIN).write_text(original + "    AllowTcpForwarding yes\n")
    ok, out = _doctor(box)
    assert not ok
    assert f"  Drift: {SSHD_DROPIN} differs from what hfim wrote" in out
    assert "    fix: hfim server install" in out

    assert box.install() == 0, box.text
    backups = list(box.p(BACKUP_DIR).rglob("50-hfim.conf"))
    assert len(backups) == 1 and "AllowTcpForwarding yes" in backups[0].read_text()
    assert backups[0].relative_to(box.p(BACKUP_DIR)).parts[0].endswith("Z")   # UTC time
    assert box.p(SSHD_DROPIN).read_text() == original
    assert _doctor(box)[0]


def test_hand_edit_of_an_account_env_file(box):
    assert box.install("native") == 0
    env = box.p(account_env("ana"))
    edited = env.read_text().replace("FIM_WORKER_COUNT=7", "FIM_WORKER_COUNT=8")
    env.write_text(edited)
    ok, out = _doctor(box)
    assert not ok
    i = out.index(f"  Drift: {account_env('ana')} differs from what hfim wrote")
    assert out[i + 1] == ("    fix: set workers in /etc/hfim/server.yaml, "
                          "then hfim server install")

    assert box.install() == 0, box.text
    saved = list(box.p(BACKUP_DIR).rglob("ana.env"))
    assert len(saved) == 1 and saved[0].read_text() == edited
    assert "FIM_WORKER_COUNT=7" in env.read_text()
    assert _doctor(box)[0]


def test_doctor_changes_nothing_and_prints_fixes(box):
    assert box.install("native") == 0
    before = snapshot(box.root)
    ok, out = _doctor(box)
    assert ok and not any("fix:" in line for line in out)
    assert snapshot(box.root) == before

    # Three failures: Drift, a Gateway that lost its workers, a drain marker.
    box.p(account_env("ana")).write_text("hand edit\n")
    box.host.broken.add(box.host.accounts["ana"].release)
    box.p("/etc/hfim/drain").mkdir(parents=True)
    box.p("/etc/hfim/drain/ana").write_text("")
    before = snapshot(box.root)
    calls = len(box.host.privilege.calls)
    ok, out = _doctor(box)
    assert not ok
    failures = [l for l in out if l.startswith("  ") and not l.startswith("    ")
                and ("Drift" in l or "drained" in l or "Gateway reports" in l)]
    fixes = [l for l in out if l.startswith("    fix: ")]
    assert len(failures) == 3 and len(fixes) == 3
    assert "journalctl -u fim-gateway@ana.service" in "\n".join(out)
    assert snapshot(box.root) == before
    # Only reads: the interpreter check and no state-changing command.
    assert changing_calls(box.host.privilege.calls[calls:]) == []


def test_concurrency_cap_and_capacity_warning(box, tmp_path):
    board = tmp_path / "board.yaml"
    board.write_text("cpu:\n  cores: 5\n  clusters: 2\n")
    harts = harts_per_injection({"board_spec": str(board)})
    assert harts == 5
    assert concurrency_cap(64, 24, harts) == 4          # floor(24 / 5)
    assert concurrency_cap(64, 10, harts) == 2          # floor(10 / 5)
    assert concurrency_cap(4, 24, harts) == 1           # never 0
    assert harts_per_injection({"num_cores": 2}) == 2   # no board: the -smp count

    assert box.install("native") == 0
    box.edit_plan(access={"accounts": True, "identity": True, "port": None},
                  accounts={"ana": {"workers": 24}, "member1": {"workers": 48}})
    assert box.install() == 0, box.text
    ok, out = _doctor(box, cpu_count=64)
    warnings = [l for l in out if "warning:" in l]
    assert ok and len(warnings) == 1 and "72 workers on 64 cores" in warnings[0]
    ok, out = _doctor(box, cpu_count=128)
    assert ok and not any("warning:" in l for l in out)


def test_a_socket_this_user_may_not_open_is_not_a_gateway_fault(box):
    """Run by an admin's own login on the Server host, every account socket
    answered Permission denied, and doctor said the Gateway does not answer
    and to run hfim server install, which changes nothing."""
    from fim.provision.probe import ProbeAccessDenied

    class Denied:
        def health(self, name):
            raise ProbeAccessDenied(f"/run/fim-{name}/api.sock: [Errno 13] Permission denied")

    assert box.install("native") == 0
    out = []
    ok = server_section(box.host.privilege, Denied(), box.host.form, cpu_count=8,
                        out=out.append)
    assert ok, out
    assert not any("does not answer" in line or "fix:" in line for line in out), out
    assert any("Gateway not checked" in line and "`sudo hfim doctor` checks it" in line
               for line in out), out


def test_doctor_names_the_simulators_of_the_plan_and_one_it_lacks(box):
    """The server section named the Machine Registry's SDKs and never its
    simulators, so a plan that gained one gave no word whether the update
    built it."""
    from fim.provision.plan import MACHINE_HOME
    assert box.install("native") == 0
    ok, out = _doctor(box)
    assert ok and "  simulators hfim-sim-qemu 1.0.0 in the Machine Registry" in out, out
    plan = box.plan()
    plan["simulators"] = ["hfim-sim-qemu", "hfim-sim-qemu-xuantie"]
    box.write_plan(plan)
    ok, out = _doctor(box)
    assert not ok
    assert (f"  hfim-sim-qemu-xuantie: in /etc/hfim/server.yaml but not in the Machine "
            f"Registry {MACHINE_HOME}/simulators") in out, out
    assert box.install() == 0, box.text
    assert _doctor(box)[0]
