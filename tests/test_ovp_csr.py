# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP CSR faults, offline on the fake driver. Which bits each CSR keeps on
the licensed model is measured by the csrwitness probe; nothing here runs the
licensed simulator."""
import os

import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_plan import CSRS, PlanRefused, check_config, check_replay
from fim.core.ovp_protocol import run_attempt
from fim.core.ovp_simulator import OVPSetupError
from fim.utils.config import ConfigValidationError, validate_config
from tests.ovp_support import install_package, new_controller, ovp_config

ALL = ("int", "fp", "pc", "csr")


def _row(name, bit=0, n=9):
    return FaultSpec(index=0, instruction_count=n, target_type="csr", target_name=name,
                     bit_position=bit)


def test_csr_plan(tmp_path, monkeypatch):
    """csr is a target of OVP only, replayed from a faultlist, for the
    supported set, with a package that declares it; the shared parser takes a
    csr row."""
    assert set(CSRS) == {"mscratch", "mepc", "mtvec", "mcause", "mtval", "mstatus",
                         "fcsr", "frm", "fflags"}
    cfg = ovp_config(tmp_path, target_types=["csr"], target_registers=None)
    check_config(cfg)
    validate_config(dict(cfg))
    with pytest.raises(ConfigValidationError, match="injected only by the OVP backend"):
        validate_config(dict(cfg, simulator_backend="qemu"))
    no_csv = dict(cfg)
    no_csv.pop("faultlist_csv")
    with pytest.raises(PlanRefused, match="replayed from an explicit faultlist"):
        check_config(no_csv)
    assert check_replay([_row("mscratch", 5), _row("FCSR", 63)], register_classes=ALL) \
        == ["mscratch", "fcsr"]
    with pytest.raises(PlanRefused, match="not in the supported set"):
        check_replay([_row("mcycle")], register_classes=ALL)
    with pytest.raises(PlanRefused, match="without csr"):
        check_replay([_row("mscratch")], register_classes=("int", "fp", "pc"))
    row = FaultSpec.from_csv_row({"injection_id": "1", "instruction_count": "9",
                                  "target_type": "csr", "target_name": "mtvec",
                                  "bit_position": "2"})
    assert row.target_type == "csr" and row.target_name == "mtvec"
    install_package(tmp_path, monkeypatch, version="0.5.0")
    old = new_controller(dict(cfg, simulator="hfim-sim-ovp@0.5.0"))
    with pytest.raises(PlanRefused, match="without csr"):
        old.check_replay([_row("mscratch")])


@pytest.mark.parametrize("readback_xor,effect", [(0, "full"), (1 << 5, "none"), (1 << 4, "partial")])
def test_effective_write(tmp_path, monkeypatch, readback_xor, effect):
    """The requested value is apply_fault_mask on the original; the run
    resumes on any readback (WARL); the effect is full when the hart kept the
    request, none when it kept the original, partial otherwise; a driver
    that wrote something else than was sent is refused."""
    mask = (1 << 5) | (1 << 4) if effect == "partial" else 1 << 5
    paths = install_package(tmp_path, monkeypatch, {"original": "0x0",
                                                    "readback_xor": hex(readback_xor)})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    fault = {"id": 1, "target": "reg", "reg": "frm", "coord": 9, "csr": True}
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: apply_fault_mask("single_bit_flip", o, mask))
    assert att.aborted_reason is None and att.end["injected"] == "1"
    assert att.requested_value == mask and att.csr_effect == effect
    assert int(att.written["readback"], 0) == mask ^ readback_xor

    paths = install_package(tmp_path / "x", monkeypatch, {"original": "0x0",
                                                          "written_value_xor": "0x1"})
    bad = run_attempt([str(paths["driver"]), "--program", "x", "--init-addr", "0x1",
                       "--exit-addr", "0x2"], dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: apply_fault_mask("single_bit_flip", o, mask))
    assert "not the requested" in bad.aborted_reason


def test_controller_stages_a_csr_row(tmp_path, monkeypatch):
    """In the controller, a csr row is staged by name with the csr flag and
    its sidecar names the CSR and the effect."""
    install_package(tmp_path, monkeypatch, {"original": "0x0"})
    c = new_controller(ovp_config(tmp_path, target_types=["csr"], target_registers=None))
    c.set_instruction_budget(4000)
    spec = _row("mscratch", 3, n=500)
    c.prepare_injection(spec)
    c.inject_register_fault("mscratch", 1 << 3, instruction_count=500)
    assert c._pending["reg"] == "mscratch" and c._pending["csr"]
    run = c.continue_and_wait(timeout=30)
    assert run.stats["ovp"]["csr_effect"] == "full"
    with pytest.raises(OVPSetupError, match="not in the supported set"):
        c.prepare_injection(_row("satp"))
        c.inject_register_fault("satp", 1, instruction_count=500)
