# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The RTL testbench contract (protocol 1), on the package's real testbench.

Every case runs the PicoRV32 testbench in both forms: in Docker (skipped
without Docker or the image) and natively (skipped without a native install,
HFIM_SIM_RTL_NATIVE); tests/rtl_support.py.
"""
from pathlib import Path

import pytest

from fim.core import rtl_protocol as P
from tests.rtl_support import image, manifest, native_prefix

FIX = Path(__file__).parent / "fixtures" / "rtl"
SUM = str(FIX / "sum.hex")


@pytest.fixture(scope="module", params=["docker", "native"])
def tb(request):
    if request.param == "docker":
        ref = image()
        binary = manifest()["runtime"]["docker"]["binary"]["riscv32"]
    else:
        ref, binary = None, str(native_prefix() / "bin" / "hfim-rtl-picorv32")

    def run(program=SUM, max_cycles=7410, fault=None, observe=()):
        return P.run(P.argv(ref, binary, program, max_cycles=max_cycles, fault=fault,
                            observe=observe), timeout=60)
    return run


def test_completed_golden(tb):
    r = tb()
    assert (r.status, r.exit_code, r.cycles, r.mmio_result) == ("completed", 0, 741, 0x9B)
    assert r.fault is None


def test_golden_is_deterministic(tb):
    assert tb().record == tb().record


def test_timeout_on_the_cycle_budget(tb):
    r = tb(fault=("cpuregs[6]", 1, 300, "bitflip"))
    assert (r.status, r.cycles, r.exit_code) == ("timeout", 7410, None)


def test_crash_on_a_bus_error(tb):
    r = tb(fault=("reg_next_pc", 31, 300, "bitflip"))
    assert r.status == "crash" and r.crash_reason == "bus error fetch at 0x80000010"


def test_crash_on_a_core_trap(tb):
    r = tb(program=str(FIX / "ebreak.hex"))
    assert (r.status, r.crash_reason) == ("crash", "trap")


def test_bitflip_reports_before_and_after(tb):
    r = tb(fault=("cpuregs[10]", 4, 300, "bitflip"))
    assert r.mmio_result == 0x8B
    assert (r.fault["before"], r.fault["after"], r.fault["applied"]) == ("0x3d", "0x2d", True)
    assert P.fault_problem(r, "single_bit_flip", 1 << 4, "cpuregs[10]", 300) is None


def test_stuck_at_0_holds_to_the_end(tb):
    r = tb(fault=("cpuregs[10]", 4, 300, "stuck0"))
    # Forced again after every later write of the accumulator: every partial
    # sum, and so the result, keeps bit 4 clear (0x2b, not the golden 0x9b).
    assert r.mmio_result == 0x2B and not r.mmio_result & (1 << 4) and r.fault["reapplied"] > 0
    assert P.fault_problem(r, "stuck_at_0", 1 << 4, "cpuregs[10]", 300) is None


def test_stuck_at_1_holds_to_the_end(tb):
    r = tb(fault=("cpuregs[10]", 4, 300, "stuck1"))
    assert r.mmio_result == 0xFB and r.mmio_result & (1 << 4) and r.fault["reapplied"] > 0
    # Bit 4 was already 1: the readback equals the value before, as the model says.
    assert r.fault["before"] == r.fault["after"] == "0x3d"
    assert P.fault_problem(r, "stuck_at_1", 1 << 4, "cpuregs[10]", 300) is None


def test_observe_returns_the_bytes(tb):
    r = tb(observe=[(0x34, 8)])
    assert r.observed == {0x34: bytes([3, 0, 0, 0, 1, 0, 0, 0])}


def test_an_unchanged_readback_is_an_infrastructure_failure(tb):
    # A parameter takes no write: the run completes like the golden, and
    # without the readback check it would be counted as masked.
    r = tb(fault=("regfile_size", 1, 3, "bitflip"))
    assert r.status == "completed" and r.mmio_result == 0x9B
    why = P.fault_problem(r, "single_bit_flip", 1 << 1, "regfile_size", 3)
    assert why and "unchanged" in why


def test_a_fault_after_the_end_never_landed(tb):
    r = tb(fault=("cpuregs[10]", 4, 900, "bitflip"))
    why = P.fault_problem(r, "single_bit_flip", 1 << 4, "cpuregs[10]", 900)
    assert why and "never landed" in why


def test_an_unknown_target_is_an_error_not_a_run(tb):
    with pytest.raises(P.TestbenchError, match="no state element nope"):
        tb(fault=("nope", 1, 3, "bitflip"))


def test_a_missing_image_is_an_error_not_a_run():
    cmd = P.argv("rtl_hfim_no_such_image:0", "/x", SUM, max_cycles=10)
    with pytest.raises(P.TestbenchError):
        P.run(cmd, timeout=60)


def test_the_native_form_runs_the_testbench_on_this_host():
    cmd = P.argv(None, "/prefix/bin/hfim-rtl-picorv32", SUM, max_cycles=10,
                 fault=("cpuregs[10]", 4, 3, "bitflip"))
    assert cmd[:3] == ["/prefix/bin/hfim-rtl-picorv32", "--program", SUM]
    assert "docker" not in cmd and cmd.name is None and cmd.program is None
    assert cmd[-2:] == ["--fault", "cpuregs[10]:4:3:bitflip"]


def test_a_native_testbench_past_its_wall_clock_is_killed():
    binary = str(native_prefix() / "bin" / "hfim-rtl-picorv32")
    # t4 flipped before the end marker is stored: the program spins on its
    # last jump, with no cycle budget to stop it.
    cmd = P.argv(None, binary, SUM, max_cycles=10**12, fault=("cpuregs[29]", 0, 731, "bitflip"))
    with pytest.raises(P.TestbenchError, match="wall-clock timeout"):
        P.run(cmd, timeout=1)
    assert not P._live


def test_a_missing_native_testbench_is_an_error_not_a_run(tmp_path):
    with pytest.raises(P.TestbenchError, match="is not on this host"):
        P.run(P.argv(None, str(tmp_path / "nope"), SUM, max_cycles=10), timeout=60)


def test_parse_refuses_another_protocol():
    with pytest.raises(P.TestbenchError, match="protocol 2"):
        P.parse('{"protocol": 2, "status": "completed"}')
    with pytest.raises(P.TestbenchError, match="no result line"):
        P.parse("\n")


def test_names_are_per_run_and_cleanup_removes_only_its_own():
    import subprocess
    ref = image()
    name = P.container_name()
    assert name.startswith(f"hfim_rtl_{P.RUN_TOKEN}_") and str(__import__("os").getpid()) not in name
    other = f"hfim_rtl_othertoken_{name.rsplit('_', 1)[1]}"
    # A container of another HFIM process (another run token): left alone.
    subprocess.run(["docker", "run", "-d", "--rm", "--name", other, "--label",
                    f"{P.RUN_LABEL}=othertoken", ref, "sleep", "60"], check=True,
                   capture_output=True)
    mine = P.container_name()
    subprocess.run(["docker", "run", "-d", "--rm", "--name", mine, "--label",
                    f"{P.RUN_LABEL}={P.RUN_TOKEN}", ref, "sleep", "60"], check=True,
                   capture_output=True)
    try:
        assert P.kill_live() == [mine]
        running = subprocess.run(["docker", "ps", "--format", "{{.Names}}"],
                                 capture_output=True, text=True).stdout.split()
        assert other in running and mine not in running
    finally:
        subprocess.run(["docker", "rm", "-f", other], capture_output=True)
