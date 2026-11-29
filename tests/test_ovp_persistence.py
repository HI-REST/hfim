# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP permanent faults, offline on the protocol-4 fake driver. The licensed
behaviour, including whether the driver's own write re-triggers the
watchpoint, is not exercised here; nothing here runs the licensed simulator."""
import os
import re

import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_plan import PlanRefused, check_config, check_replay
from fim.core.ovp_protocol import run_attempt
from fim.core.ovp_simulator import OVPSetupError
from tests.ovp_support import driver_source, install_package, new_controller, ovp_config



def test_persistence_plan(tmp_path, monkeypatch):
    """Permanent stuck-at is accepted on OVP; a permanent bit flip
    and a permanent fault on pc are refused; a package before protocol 4
    refuses permanent at setup; transient is unchanged."""
    from fim.utils.config import validate_config
    base = ovp_config(tmp_path, target_registers=["a0"])
    for model in ("stuck_at_0", "stuck_at_1"):
        check_config(dict(base, fault_model=model, fault_persistence="permanent"))
        validate_config(dict(base, fault_model=model, fault_persistence="permanent"))
    with pytest.raises(PlanRefused, match="permanent bit flip has no agreed meaning"):
        check_config(dict(base, fault_persistence="permanent"))
    check_config(dict(base, fault_persistence="transient"))
    row = FaultSpec(index=0, instruction_count=10, target_type="register", target_name="pc",
                    bit_position=2)
    with pytest.raises(PlanRefused, match="permanent fault on pc"):
        check_replay([row], register_classes=("int", "fp", "pc"), persist=True)
    install_package(tmp_path, monkeypatch, version="0.4.1")
    with pytest.raises(OVPSetupError, match="needs protocol 4"):
        new_controller(dict(base, simulator="hfim-sim-ovp@0.4.1", fault_model="stuck_at_1",
                            fault_persistence="permanent"))


def _attempt(tmp_path, monkeypatch, scenario, fault, model, mask):
    paths = install_package(tmp_path, monkeypatch, scenario)
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    return run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                       write_value=lambda o: apply_fault_mask(model, o, mask))


def test_rewrite_exchange(tmp_path, monkeypatch):
    """After each program write the host derives the stuck value with
    apply_fault_mask, answers KEEP when it changes nothing (an idempotent
    write, or the echo of its own write), and resumes only on a matching
    REWRITTEN; a repeated stop with no progress is an infrastructure
    diagnostic (watch_loop)."""
    fault = {"id": 1, "target": "reg", "reg": "t0", "coord": 6, "persist": True}
    att = _attempt(tmp_path, monkeypatch, {"original": "0x1", "rewrites": ["2", "4", "7"]},
                   fault, "stuck_at_1", 1)
    acts = [(r["before"], r["action"], r.get("requested")) for r in att.rewrites]
    assert acts == [("0x0000000000000002", "write", "0x0000000000000003"),
                    ("0x0000000000000004", "write", "0x0000000000000005"),
                    ("0x0000000000000007", "keep", "0x0000000000000007")]
    assert all(r["readback"] == r["requested"] for r in att.rewrites if r["action"] == "write")
    assert (att.end["reapplied"], att.end["kept"]) == ("2", "1") and att.aborted_reason is None

    echo = _attempt(tmp_path / "e", monkeypatch, {"original": "0x1", "rewrites": ["2"],
                                                  "echo": True}, fault, "stuck_at_1", 1)
    assert [r["action"] for r in echo.rewrites] == ["write", "keep"]   # the echo is a KEEP

    mem = _attempt(tmp_path / "m", monkeypatch, {"mem_bytes": "0000000000000000",
                                                 "rewrites": ["ffffffffffffffff"]},
                   {"id": 1, "target": "mem", "addr": 0x80000078, "size": 8, "coord": 20,
                    "persist": True}, "stuck_at_0", 1 << 3)
    assert mem.rewrites[0]["requested"] == "f7ffffffffffffff" == mem.rewrites[0]["readback"]

    paths = install_package(tmp_path / "w", monkeypatch, {"rewrites": ["2"], "watch_loop": True})
    c = new_controller(ovp_config(tmp_path / "w", fault_model="stuck_at_1",
                                  fault_persistence="permanent"))
    c.set_instruction_budget(4000)
    c.prepare_injection(FaultSpec(index=0, instruction_count=500, target_type="register",
                                  target_name="a0", bit_position=3))
    c.inject_register_fault("a0", 1 << 3, instruction_count=500)
    run = c.continue_and_wait(timeout=30)
    assert "watchpoint stopped the run repeatedly" in run.error_message
    assert paths  # the package the controller ran


def test_no_driver_arithmetic():
    """The driver's re-application only copies what the host sends
    (no mask, shift or bitwise fault arithmetic in the REWRITE path)."""
    src = driver_source()
    block = src[src.index("if (sr == OP_SR_WATCHPOINT && watch) {"):
                src.index("if (sr == OP_SR_BP_ICOUNT) {          /* the instruction budget */")]
    code = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
    assert not re.search(r"[^&|]\s*[&|^]\s*[^&|=]|<<|>>|~", code.replace("&&", "").replace("||", "")), \
        "fault arithmetic in the driver's re-application"
    assert "OP_RWP_WRITTEN" in src and "opProcessorWriteWatchpointNew" in src
    assert "WATCH_GUARD" in block
