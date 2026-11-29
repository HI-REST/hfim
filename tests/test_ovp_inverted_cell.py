# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The OVP-native inverted cell, offline on the protocol-4 exchange of the
fake driver; nothing here runs the licensed simulator."""
import os

import pytest

from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_plan import PlanRefused, check_config
from fim.core.ovp_protocol import run_attempt
from fim.utils.config import ConfigValidationError, validate_config
from tests.ovp_support import driver_source, install_package, new_controller, ovp_config


def _cfg(tmp_path, **over):
    cfg = ovp_config(tmp_path, fault_persistence="permanent", ovp_permanent_model="inverted_cell",
                     target_registers=["t0"])
    cfg.update(over)
    return cfg


def test_inverted_cell_plan(tmp_path, monkeypatch):
    """The inverted cell is opted into with ovp_permanent_model:
    inverted_cell, a permanent bit flip on OVP; without it a permanent bit
    flip stays refused (the message naming the opt-in); it is refused with a stuck-at or transient fault and off OVP."""
    cfg = _cfg(tmp_path)
    check_config(cfg)
    validate_config(dict(cfg))
    plain = dict(cfg)
    plain.pop("ovp_permanent_model")
    with pytest.raises(PlanRefused, match="opted into with ovp_permanent_model: inverted_cell"):
        check_config(plain)
    for over in ({"fault_model": "stuck_at_1"}, {"fault_persistence": "transient"}):
        with pytest.raises(PlanRefused, match="inverted_cell is a permanent bit flip"):
            check_config(dict(cfg, **over))
    with pytest.raises(ConfigValidationError, match="read only with simulator_backend: ovp"):
        validate_config(dict(cfg, simulator_backend="qemu", fault_persistence="transient"))
    install_package(tmp_path, monkeypatch)
    c = new_controller(cfg)
    c.set_instruction_budget(4000)
    from fim.campaigns.base_campaign import FaultSpec
    c.prepare_injection(FaultSpec(index=0, instruction_count=8, target_type="register",
                                  target_name="t0", bit_position=0))
    c.inject_register_fault("t0", 1, instruction_count=8)
    assert c._pending["persist"] and c._pending["invert"]
    assert c._requested(c._pending)["persistence"] == "permanent (inverted cell)"


def _exchange(tmp_path, monkeypatch, scenario, invert=True, model="single_bit_flip"):
    paths = install_package(tmp_path, monkeypatch, dict({"original": "0x1"}, **scenario))
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    fault = {"id": 1, "target": "reg", "reg": "t0", "coord": 8, "persist": True,
             **({"invert": True} if invert else {})}
    return run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                       write_value=lambda o: apply_fault_mask(model, o, 1))


def test_every_program_write_is_inverted(tmp_path, monkeypatch):
    """The fault inverts the cell at the stop (1 -> 0) and then every
    program write V is stored as V ^ mask: 2 -> 3, 4 -> 5 and 7 -> 6, where a
    stuck-at-1 keeps 7 (it already holds the bit)."""
    att = _exchange(tmp_path, monkeypatch, {"rewrites": ["2", "4", "7"]})
    assert att.aborted_reason is None and int(att.written["readback"], 0) == 0
    assert [(r["before"], r["action"], r["requested"]) for r in att.rewrites] == [
        ("0x0000000000000002", "write", "0x0000000000000003"),
        ("0x0000000000000004", "write", "0x0000000000000005"),
        ("0x0000000000000007", "write", "0x0000000000000006")]
    sa = _exchange(tmp_path / "s", monkeypatch, {"rewrites": ["2", "4", "7"]}, invert=False,
                   model="stuck_at_1")
    assert [r["action"] for r in sa.rewrites] == ["write", "write", "keep"]


def test_echo_is_not_inverted_back(tmp_path, monkeypatch):
    """A REWRITE carrying the value the host last wrote with no
    instruction retired since (the driver's own write reported back) is
    kept, not inverted again, so the fault is not undone; a program write
    of that same value after an instruction retired is inverted."""
    att = _exchange(tmp_path, monkeypatch, {"rewrites": ["2"], "echo_same_count": True})
    assert [(r["before"], r["action"]) for r in att.rewrites] == [
        ("0x0000000000000002", "write"), ("0x0000000000000003", "keep")]
    again = _exchange(tmp_path / "p", monkeypatch, {"rewrites": ["2", "3"]})
    assert [(r["before"], r["action"], r["requested"]) for r in again.rewrites] == [
        ("0x0000000000000002", "write", "0x0000000000000003"),
        ("0x0000000000000003", "write", "0x0000000000000002")]


def test_memory_watch_is_the_affected_byte(tmp_path, monkeypatch):
    """An inverted memory cell asks the driver to watch only the
    byte that holds the mask's bits (a store to another byte of the word is
    not a write of the cell), a mask over two bytes is refused, a package
    without watch_range is refused for it, and a stuck-at memory fault keeps
    watching the whole word."""
    from fim.campaigns.base_campaign import FaultSpec
    from fim.core.ovp_protocol import _watch
    from fim.core.ovp_simulator import OVPSetupError
    mem = dict(target_types=["memory"], target_registers=None, memory_access_size=8,
               memory_start="0x80000000", memory_end="0x80001000")
    install_package(tmp_path, monkeypatch)
    c = new_controller(_cfg(tmp_path, **mem))
    c.set_instruction_budget(4000)
    c.prepare_injection(FaultSpec(index=0, instruction_count=8, target_type="memory",
                                  target_name="0x80000100", bit_position=3))
    c.inject_memory_fault(0x80000100, 1 << 3, size=8, instruction_count=8)
    assert c._pending["watch"] == (0, 0)
    assert _watch(c._pending) == " watch=0:0"
    c.inject_memory_fault(0x80000100, 1 << 57, size=8, instruction_count=8)
    assert c._pending["watch"] == (7, 7)
    with pytest.raises(OVPSetupError, match="spans bytes"):
        c.inject_memory_fault(0x80000100, (1 << 3) | (1 << 12), size=8, instruction_count=8)
    sa = new_controller(ovp_config(tmp_path, fault_persistence="permanent",
                                   fault_model="stuck_at_0", **mem))
    sa.set_instruction_budget(4000)
    sa.prepare_injection(FaultSpec(index=0, instruction_count=8, target_type="memory",
                                   target_name="0x80000100", bit_position=3))
    sa.inject_memory_fault(0x80000100, 1 << 3, size=8, instruction_count=8)
    assert "watch" not in sa._pending
    install_package(tmp_path / "old", monkeypatch, version="0.6.1")
    with pytest.raises(OVPSetupError, match="does not declare watch_range"):
        new_controller(_cfg(tmp_path, simulator="hfim-sim-ovp@0.6.1", **mem))
    new_controller(_cfg(tmp_path, simulator="hfim-sim-ovp@0.6.1"))      # registers: no watch


def test_driver_watch_range():
    """In the driver, the watch field narrows the memory watchpoint to
    lo:hi inside the word; without it the whole word is watched."""
    src = driver_source()
    assert 'field(rec, "watch", val, sizeof val)' in src
    assert "Uns64 wLo = memAddr + (watchRange ? watchLo : 0);" in src
    assert "opProcessorWriteWatchpointNew(cpu, True, wLo, wHi, 0, 0)" in src
    assert 'fail("bad_fault", "watch outside the word")' in src


def test_watch_follows_a_deferred_address(tmp_path, monkeypatch):
    """The watch is offsets into the word, so it follows the
    address the host names at the stop: a deferred memory fault whose final
    address differs from its placeholder, with the bit in byte 3, sends
    watch=3:3 and the driver adds the effective address; an inverted cell
    with .stack-live sets up."""
    rec = tmp_path / "argv.jsonl"
    paths = install_package(tmp_path, monkeypatch, {"mem_bytes": "0000000000000000",
                                                    "record_argv": str(rec)})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    sent = []
    fault = {"id": 1, "target": "mem", "addr": "deferred", "size": 8, "pc": 0x80000040,
             "hit": 0, "persist": True, "invert": True, "watch": (3, 3)}
    import fim.core.ovp_protocol as proto
    real = proto.subprocess.Popen

    class Spy(real):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            inner = self.stdin

            class W:
                def write(self, line):
                    sent.append(line)
                    return inner.write(line)

                def __getattr__(self, name):
                    return getattr(inner, name)
            self.stdin = W()
    monkeypatch.setattr(proto.subprocess, "Popen", Spy)
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: o ^ (1 << 27),
                      address_for=lambda sp: 0x80003ff0)
    assert att.aborted_reason is None and att.chosen_addr == 0x80003ff0
    line = next(l for l in sent if l.startswith("FAULT "))
    assert " watch=3:3" in line and "addr=deferred" in line
    assert att.written["bytes"] == "0000000800000000"     # bit 27: byte 3 of the word
    sl = new_controller(_cfg(tmp_path, target_types=["memory"], target_registers=None,
                             memory_access_size=8, section=".stack-live",
                             injection_mode="breakpoint"))
    assert sl._inverted and sl._stack_live


def test_driver_watches_the_resolved_address():
    """In the driver, the watch offsets are added to the address the
    host resolved at the stop, not to the placeholder."""
    src = driver_source()
    arm = src[src.index("if (watchRange && watchHi >= memSize)"):]
    arm = arm[:arm.index("watch = opProcessorWriteWatchpointNew")]
    assert "memAddr + (watchRange ? watchLo : 0)" in arm   # memAddr: the resolved address
