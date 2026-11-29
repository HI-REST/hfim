# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The instruction counter as a board setting: a board whose
counter is not minstret, has to be set up, and is 32 bits wide."""

import pytest

from fim.core.hardware_spec import HardwareSpecError, from_sections

C3_COUNTER = {"name": "mpccr", "bits": 32, "setup": {"mpcer": "0x2", "mpcmr": 1}}


def _section(counter=None):
    debug = {"host": "127.0.0.1", "port": 3333, "threads": [1]}
    if counter is not None:
        debug["counter"] = counter
    return {"debug": debug}


def test_counter_forms():
    spec = from_sections(_section())
    assert (spec.counter_name, spec.counter_bits, spec.counter_setup) == ("minstret", 64, {})
    assert from_sections(_section("mcycle")).counter_name == "mcycle"
    spec = from_sections(_section(C3_COUNTER))
    assert (spec.counter_name, spec.counter_bits) == ("mpccr", 32)
    assert spec.counter_setup == {"mpcer": 2, "mpcmr": 1}


@pytest.mark.parametrize("counter, key", [
    ({"bits": 32}, "hardware.debug.counter"),
    ({"name": "mpccr", "bits": 16}, "hardware.debug.counter.bits"),
    ({"name": "mpccr", "setup": ["mpcer"]}, "hardware.debug.counter.setup"),
])
def test_counter_errors_name_the_key(counter, key):
    with pytest.raises(HardwareSpecError, match=key.replace(".", r"\.")):
        from_sections(_section(counter))


def test_counter_setup_is_written_on_every_hart_and_read_back(make_controller):
    ctrl, board, _ = make_controller(
        board_kwargs={"counter": "mpccr", "counter_bits": 32},
        hardware={"debug": {"counter": C3_COUNTER}})
    ctrl.inject_register_fault("t6", 1, instruction_count=6000)
    run = ctrl.continue_and_wait(timeout=10)
    rep = run.stats["injection_report"]
    assert rep["counter"] == "mpccr" and run.completed
    assert {(t, n, v) for t, n, v in board.csr_writes} == {
        (t, n, v) for t in (1, 2, 3, 4) for n, v in (("mpcer", 2), ("mpcmr", 1))}
    assert all(h["counter"] is not None for h in rep["harts_at_halt"].values())
    ctrl.cleanup()


def test_a_wrapping_32_bit_counter_keeps_the_window(make_controller):
    """The counter starts 300 counts below 2^32 and wraps inside the
    window; the golden must still see 2000 instructions per hart over
    the 2.0 s the program runs."""
    ctrl, _, _ = make_controller(
        board_kwargs={"counter": "mpccr", "counter_bits": 32,
                      "counter_offset": (1 << 32) - 300 - 500},
        hardware={"debug": {"counter": C3_COUNTER}})
    g = ctrl.run_golden(timeout=10)
    assert g.total_instructions - g.fim_init_icount == 4 * 2000
    assert g.trace["hardware_window_seconds"] == pytest.approx(2.0, abs=0.05)
    ctrl.cleanup()


def test_a_flash_boot_board_keeps_its_own_pc(make_controller):
    """load: none (the program is in flash) leaves the pc alone after the
    reset, so the board runs its boot code; gdb_load sets it."""
    ctrl, board, _ = make_controller(hardware={"load": {"method": "none"}})
    assert ctrl.spec.set_pc is False
    ctrl._load()
    assert all(pc == 0x20220000 for pc in board.pcs.values())
    ctrl.cleanup()
    ctrl, board, _ = make_controller()
    assert ctrl.spec.set_pc is True
    ctrl._load()
    assert all(pc == 0x80000000 for pc in board.pcs.values())
    ctrl.cleanup()


def test_probe_command_expands_home_and_variables(tmp_path, monkeypatch):
    from fim.core.hardware_station import ProbeServer
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PROBE_SCRIPTS", "/s")
    spec = from_sections(_section())
    srv = ProbeServer.from_manifest(
        {"name": "p", "server": {"command": "~/opt/ocd/bin/openocd",
                                 "args": ["-s", "$PROBE_SCRIPTS", "-c", "gdb port {port}"],
                                 "ready": "x"}}, str(tmp_path), spec)
    assert srv.command == str(tmp_path / "opt/ocd/bin/openocd")
    assert srv.args == ["-s", "/s", "-c", "gdb port 3333"]


def test_gdb_connect_waits_for_a_late_result_record():
    """A probe server's attach answer can arrive in two reads: the
    controller must not call the first, result-less read a failure."""
    from unittest.mock import MagicMock
    from fim.core.gdb_controller import GDBController
    g = GDBController.__new__(GDBController)
    g.timeout = 2.0
    g._gdbmi = MagicMock()
    g._gdbmi.get_gdb_response.side_effect = [
        [], [{"type": "notify", "message": "stopped"}],
        [{"type": "result", "message": "done"}]]
    first = [{"type": "console", "payload": "Remote debugging using :3333"}]
    out = g._read_until_result(first)
    assert g._is_success(out) and len(out) == 3


def test_window_with_a_counter_that_runs_while_halted(make_controller):
    """ESP32-C3 shape: the counter goes on at 600 counts/s while halted
    (rate 1000/s running) and a stop is heard 0.4 s late. The golden must
    still find the 2.0 s the program runs."""
    ctrl, _, _ = make_controller(board_kwargs={"latency": 0.4, "halted_rate": 600.0})
    g = ctrl.run_golden(timeout=10)
    assert g.trace["hardware_window_seconds"] == pytest.approx(2.0, abs=0.05)
    runs = g.trace["hardware_runs"]
    assert runs[1]["halted_rate_per_s"] == pytest.approx(4 * 600, rel=0.05)
    ctrl.cleanup()


def test_register_width_follows_the_arch(make_controller):
    """A 32-bit hart: the faultlist may only draw bits 0..31 for registers."""
    ctrl, _, _ = make_controller(arch="riscv32")
    assert ctrl.bit_width_cap("register") == 32 and ctrl.bit_width_cap("memory") is None
    ctrl.cleanup()
    ctrl, _, _ = make_controller()
    assert ctrl.bit_width_cap("register") == 64
    ctrl.cleanup()


def test_a_refused_register_write_is_an_infrastructure_failure(make_controller):
    from fim.core.gdb_controller import GDBError
    ctrl, board, _ = make_controller()
    def refuse(name, value):
        if name != "pc":
            raise GDBError("Value out of range for 32-bit register")
    board.write_register = refuse
    ctrl.inject_register_fault("t6", 1 << 40, instruction_count=6000)
    run = ctrl.continue_and_wait(timeout=10)
    assert run.error_message.startswith("infrastructure failure:")
    assert "out of range" in run.stats["injection_report"]["error"]
    ctrl.cleanup()


def test_expected_readback_follows_both_widths():
    """fim/utils/register_width.py: equal widths read back exactly (a true
    RV32 core, the ESP32-C3, or RV64); a 64-bit store under a 32-bit hart
    (QEMU's RV64 core in an RV32 context) holds the sign-extension."""
    from fim.utils.register_width import expected_readback
    assert expected_readback(0xE36F4BC8, 32, 32) == 0xE36F4BC8
    assert expected_readback(0xE36F4BC8, 32, 64) == 0xFFFFFFFFE36F4BC8
    assert expected_readback(0x6F4BC8, 32, 64) == 0x6F4BC8
    assert expected_readback(0xFFFFFFFFE36F4BC8, 64, 64) == 0xFFFFFFFFE36F4BC8


def test_gdb_write_verify_uses_the_width_read_at_connect():
    from unittest.mock import MagicMock
    from fim.core.gdb_controller import GDBController, GDBError
    g = GDBController(gdb_binary="gdb-multiarch", arch="riscv32")
    g._connected = True
    g._gdbmi = MagicMock()
    g._execute_command = MagicMock(return_value=[{"type": "result", "message": "done"}])
    g._storage_bits = 32                       # what connect read from GDB
    g.read_register = MagicMock(return_value=0xE36F4BC8)
    g.write_register("x14", 0xE36F4BC8)
    g._storage_bits = 64
    with pytest.raises(GDBError, match="sign-extension"):
        g.write_register("x14", 0xE36F4BC8)


def test_bit_width_cap_takes_the_narrower_width(make_controller):
    ctrl, board, _ = make_controller()
    board.register_bits = lambda: 32           # the link stores 32-bit registers
    assert ctrl.bit_width_cap("register") == 32   # though arch defaults to riscv64
    ctrl.cleanup()
