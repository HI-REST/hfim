# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP extended register faults, offline on the fake driver; nothing here
runs the licensed simulator."""
import os

import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.campaigns.register_campaign import ARCH_REGISTERS, canonical_register
from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_plan import FP_REGISTERS, REGISTERS, PlanRefused, check_config, check_replay
from fim.core.ovp_protocol import MODEL_FP_NAMES, MODEL_INT_NAMES, MODEL_REG_NAMES, run_attempt
from tests.ovp_support import driver_source, install_package, new_controller, ovp_config

ONE = 0x3ff0000000000000


ALL = ("int", "fp", "pc")


def _row(name, bit=1, bits=None, n=10):
    return FaultSpec(index=0, instruction_count=n, target_type="register", target_name=name,
                     bit_position=bit, bit_positions=bits)


def test_register_ext_plan(tmp_path):
    """f0..f31 (by canonical or ABI name) and pc are accepted, as
    are stuck-at and multi-bit register campaigns and rows; x0 and CSRs stay
    refused."""
    assert check_replay([_row("fa0", 63), _row("f31", 0), _row("ft0"), _row("pc", 2)],
                        register_classes=ALL) == ["f10", "f31", "f0", "pc"]
    assert check_replay([_row("fa0", 63, bits=[63, 0]), _row("t5", 0, bits=[0, 1, 2])],
                        register_classes=ALL) == ["f10", "x30"]
    for model in ("stuck_at_0", "stuck_at_1"):
        check_config(dict(ovp_config(tmp_path), fault_model=model))
    check_config(dict(ovp_config(tmp_path), multi_bit_count=2))
    for name, needle in (("x0", "x0 is hardwired"), ("zero", "x0 is hardwired"),
                         ("mstatus", "is not a riscv64 register")):
        with pytest.raises(PlanRefused, match=needle):
            check_replay([_row(name)])
    with pytest.raises(PlanRefused, match="outside 0..63"):
        check_replay([_row("fa0", 64)], register_classes=ALL)


@pytest.mark.parametrize("version,accepted", [
    ("0.1.0", False), ("0.2.0", False), (None, True),     # None: this package (0.3.0)
])
def test_register_classes_follow_the_manifest(tmp_path, monkeypatch, version, accepted):
    """FP and pc rows run only on a package whose manifest declares
    those register classes (0.3.0); a campaign pinned to 0.1.0 or 0.2.0
    keeps integer registers only and is refused before any run, both in the
    row check and at staging."""
    install_package(tmp_path, monkeypatch, version=version)
    pin = f"hfim-sim-ovp@{version}" if version else None
    cfg = ovp_config(tmp_path, **({"simulator": pin} if pin else {}))
    c = new_controller(cfg)
    assert c.check_replay([_row("a0")]) == ["x10"]
    for name, cls in (("fa0", "fp"), ("pc", "pc")):
        if accepted:
            assert c.check_replay([_row(name)]) == [canonical_register(name, "riscv64")]
        else:
            with pytest.raises(PlanRefused, match=f"is a {cls} register; hfim-sim-ovp@{version} "
                                                  r"declares register_classes \['int'\]"):
                c.check_replay([_row(name)])
            with pytest.raises(Exception, match="declares register_classes"):
                c.inject_register_fault(name, 1, instruction_count=10)


def test_model_names():
    """Every canonical register the plan accepts maps to one model
    name; the FP names are the RISC-V ABI names HFIM's register table
    aliases to f0..f31, and pc maps to pc."""
    assert set(MODEL_REG_NAMES) == REGISTERS
    assert set(MODEL_FP_NAMES) == FP_REGISTERS
    assert MODEL_REG_NAMES["pc"] == "pc"
    assert len(set(MODEL_REG_NAMES.values())) == len(MODEL_REG_NAMES)
    assert set(MODEL_FP_NAMES.values()).isdisjoint(MODEL_INT_NAMES.values())
    fp = [r for r in ARCH_REGISTERS["riscv64"]["valid"] if r[0] == "f" and r[1:].isdigit()]
    assert set(fp) == FP_REGISTERS
    for canon, abi in MODEL_FP_NAMES.items():
        assert canonical_register(abi, "riscv64") == canon, abi


def test_driver_pc_path():
    """The driver routes "pc" through opProcessorPC/opProcessorPCSet
    (the model has no pc among its named registers) and speaks protocol 2."""
    src = driver_source()
    read = src[src.index("static Uns64 regReadOn("):src.index("static void regWrite(")]
    write = src[src.index("static void regWrite("):src.index("/* --- memory access")]
    assert 'strcmp(name, "pc")' in read and "opProcessorPC(p)" in read
    assert 'strcmp(name, "pc")' in write and "opProcessorPCSet(wcpu" in write
    import re
    assert int(re.search(r"#define PROTOCOL_VERSION (\d+)", src).group(1)) >= 2


@pytest.mark.parametrize("model,mask,original,expected", [
    ("single_bit_flip", 1 << 63, ONE, 0xbff0000000000000),           # f1
    ("single_bit_flip", (1 << 63) | 1, ONE, 0xbff0000000000001),     # f4
    ("stuck_at_1", 1 << 62, ONE, 0x7ff0000000000000),                # a1
    ("stuck_at_1", 1 << 61, ONE, ONE),                               # a2: already 1
    ("stuck_at_0", 1 << 61, ONE, 0x1ff0000000000000),                # z3
    ("stuck_at_0", 1 << 1, 1, 1),                                    # z2: already 0
    ("single_bit_flip", 1 << 2, 0x80000040, 0x80000044),             # p1
])
def test_register_masks(tmp_path, monkeypatch, model, mask, original, expected):
    """On a register row the host writes apply_fault_mask(original)
    through the register exchange and resumes only on a readback equal to
    it; a stuck bit that already holds the value writes the original back."""
    assert apply_fault_mask(model, original, mask) == expected
    paths = install_package(tmp_path, monkeypatch, {"original": hex(original)})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    fault = {"id": 1, "target": "reg", "reg": "fa0" if expected != 0x80000044 else "pc",
             "coord": 8}
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: apply_fault_mask(model, o, mask))
    assert att.aborted_reason is None
    assert int(att.written["value"], 0) == expected == int(att.written["readback"], 0)
    assert att.requested_value == expected
