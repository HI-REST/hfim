# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP driver protocol v1 and the injection it carries.

The controller runs against tests/fixtures/ovp/fake_driver.py, which speaks
the protocol the real driver speaks. What these tests prove offline is the
host side: the order of the exchange, the fault arithmetic staying in fault_models, and
an attempt that did not land the requested fault never counting as a guest
outcome. The licensed runtime's own behaviour is not exercised here.
"""
import re
import subprocess

import pytest

from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_protocol import ProtocolError, parse_record, run_attempt
from fim.utils.elf_parser import ELFParser
from tests.ovp_support import (
    ROOT, WITNESS_ELF, driver_source, golden_dir_from, install_package, new_controller, ovp_config,
    set_scenario,
)


def _inject(c, spec_index, reg, mask, coord, monkeypatch=None):
    from fim.campaigns.base_campaign import FaultSpec
    c.prepare_injection(FaultSpec(spec_index, coord, "register", reg, mask.bit_length() - 1))
    c.set_instruction_budget(3600)
    c.inject_register_fault(reg, mask, instruction_count=coord)
    return c.continue_and_wait(timeout=30)


def test_witness_evidence_shape(tmp_path, monkeypatch):
    """The witness ELF numbers its instructions as its listing says, and
    one fault's evidence comes in the protocol's order with the stop count
    N-1."""
    p = ELFParser(str(WITNESS_ELF))
    assert p.get_symbol_address("_start") == 0x80000000          # entry, RAM base
    assert p.get_symbol_address("fim_init") == 0x8000002c
    assert p.get_symbol_address("fim_exit") == 0x80000030
    listing = (WITNESS_ELF.parent / "witness.lst").read_text()
    body = listing.split("<_start>:")[1]
    insns = re.findall(r"^\s+([0-9a-f]+):\s+[0-9a-f]+\s+(\S+)", body, re.M)
    # N=5 is the producer, N=6 the consumer (witness.S); N=4 is fim_init's ret.
    assert [m for _, m in insns[:3]] == ["auipc", "addi", "jal"]
    assert insns[3][1] == "li" and insns[4][1] == "add"

    install_package(tmp_path, monkeypatch, {"golden_count": 11, "init_count": 3})
    cfg = ovp_config(tmp_path, elf=WITNESS_ELF, rows=((1, 6, "t0", 0),),
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "result", "type": "uint64_t"}]})
    c = new_controller(cfg)
    run = _inject(c, 0, "t0", 1, 6)
    ev = run.stats["ovp"]
    assert ev["order"] == ["READY", "STOPPED", "WRITTEN", "EVENT", "END", "OBS", "DONE"]
    assert int(ev["stopped"]["count"]) == 5            # before instruction 6
    from tests.ovp_support import PROTOCOL
    assert ev["ready"]["protocol"] == PROTOCOL and ev["ready"]["variant_reported"] == "RV64GC"


@pytest.mark.parametrize("reg,canon", [("ra", "x1"), ("x1", "x1"), ("t6", "x31"), ("x31", "x31")])
@pytest.mark.parametrize("bit", [0, 31, 32, 63])
def test_bit_identity_matrix(tmp_path, monkeypatch, reg, canon, bit):
    """x1 and x31, bits 0/31/32/63. The value the driver writes is
    apply_fault_mask(original); it differs from the original in exactly the
    requested bit, and the readback equals it."""
    original = 0x8000_0000_0000_0001
    install_package(tmp_path, monkeypatch, {"original": hex(original)})
    c = new_controller(ovp_config(tmp_path, rows=((1, 500, reg, bit),)))
    run = _inject(c, 0, reg, 1 << bit, 500)
    assert run.completed and run.error_message is None
    stopped, written = run.stats["ovp"]["stopped"], run.stats["ovp"]["written"]
    assert stopped["reg"] == {"x1": "ra", "x31": "t6"}[canon]
    assert int(stopped["original"], 16) == original
    value = int(written["value"], 16)
    assert value == apply_fault_mask("single_bit_flip", original, 1 << bit)
    diff = value ^ original
    assert diff == 1 << bit and bin(diff).count("1") == 1
    assert int(written["readback"], 16) == value


@pytest.mark.parametrize("scenario,why", [
    ({"readback_xor": "0x4"}, "readback differs"),
    # value == readback, both consistent, but not the value the host sent.
    ({"written_value_xor": "0x10"}, "not the requested"),
    ({"written_id": "9"}, "WRITTEN for fault '9'"),
    ({"written_reg": "a1"}, "WRITTEN for register 'a1'"),
    ({"stop_skew": 1}, "missed breakpoint"),
    ({"outcome": "no_land"}, "never landed"),
])
def test_invalid_injection_paths(tmp_path, monkeypatch, scenario, why):
    """A failed readback, a write of another value than the one sent
    (even reported consistently), a WRITTEN for another fault or register,
    a stop at the wrong count or a fault that never lands is an
    infrastructure diagnostic, never a guest outcome, and no RESUME is sent."""
    install_package(tmp_path, monkeypatch, scenario)
    c = new_controller(ovp_config(tmp_path))
    run = _inject(c, 0, "a0", 8, 500)
    assert run.error_message and run.error_message.startswith("infrastructure failure: ")
    assert why in run.error_message
    assert not run.completed and not run.crashed and not run.timed_out
    ev = run.stats["ovp"]
    assert ev["end"]["injected"] == "0"                     # the driver never resumed
    if ev["written"]:
        assert int(ev["requested_value"], 16) == apply_fault_mask(
            "single_bit_flip", int(ev["stopped"]["original"], 16), 8)


def test_written_must_match_the_requested_value_exactly(tmp_path, monkeypatch):
    """At the protocol layer the host keeps the value it sent and
    resumes only when WRITTEN names the staged fault and register and both
    its value and readback equal that value."""
    paths = install_package(tmp_path, monkeypatch, {"written_value_xor": "0x1"})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    att = run_attempt(argv, dict(__import__("os").environ), str(tmp_path), 30,
                      fault={"id": 1, "reg": "a0", "coord": 5},
                      write_value=lambda original: original | 0x100)
    assert att.requested_value == 0x8000000000000101
    assert int(att.written["value"], 16) == int(att.written["readback"], 16) == 0x8000000000000100
    assert "not the requested 0x8000000000000101" in att.aborted_reason
    assert att.end["injected"] == "0"


def test_no_private_fault_math():
    """The OVP host modules do no bit arithmetic of their own; the
    write value comes from fim/core/fault_models.py."""
    paths = [ROOT / "fim" / "core" / n for n in ("ovp_protocol.py", "ovp_simulator.py",
                                                  "ovp_plan.py")]
    for path in paths:
        code = "\n".join(l.split("#")[0] for l in path.read_text().splitlines())
        code = re.sub(r'"""[\s\S]*?"""', "", code)
        assert not re.search(r"\^|1\s*<<|<<\s*\w+_?bit", code), path
    assert "apply_fault_mask" in (ROOT / "fim" / "core" / "ovp_simulator.py").read_text()


def test_driver_does_no_fault_math():
    """The driver (hfim-sim-ovp's source) does no bit arithmetic either."""
    driver = re.sub(r"/\*[\s\S]*?\*/", "", driver_source())
    assert "^" not in driver


def test_protocol_version_refused(tmp_path, monkeypatch):
    """Another protocol version, an unknown record kind or a malformed
    field is refused."""
    paths = install_package(tmp_path, monkeypatch, {"protocol": 6})
    with pytest.raises(ProtocolError, match="protocol '6'"):
        run_attempt([str(paths["driver"]), "--program", "x", "--init-addr", "1",
                     "--exit-addr", "2"], dict(__import__("os").environ), str(tmp_path), 30)
    with pytest.raises(ProtocolError, match="unknown record kind"):
        parse_record("@hfim LAUNCH now=1")
    with pytest.raises(ProtocolError, match="malformed"):
        parse_record("@hfim END reason")
    assert parse_record("Info (OR_OF) some simulator log") is None
