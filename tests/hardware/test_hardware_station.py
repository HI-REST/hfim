# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Station lock, probe server, probe package lookup, console, reset step,
backend registration, shared fault math, GDB helpers."""

import os
import re
import socket
import sys
import textwrap
import threading
from unittest.mock import MagicMock

import pytest

from fim.core.fault_models import apply_fault_mask
from fim.core.hardware_spec import ResetStep, from_sections
from fim.core.hardware_station import (
    ProbeServer, StationBusy, StationError, StationLock, TcpConsole, run_reset_step,
)


# --- lock -------------------------------------------------------------

def test_station_lock_is_exclusive(hfim_home):
    first = StationLock("board-1").acquire()
    with pytest.raises(StationBusy, match="board-1"):
        StationLock("board-1").acquire()
    first.release()
    StationLock("board-1").acquire().release()


# --- probe server -----------------------------------------------------

def _fake_server(tmp_path, body):
    script = tmp_path / "fake_server.py"
    script.write_text(textwrap.dedent(body))
    return script


def test_probe_server_waits_for_ready_line(tmp_path):
    script = _fake_server(tmp_path, """
        import sys, time
        print("booting", flush=True)
        print("Listening on port 3333 for gdb connections", flush=True)
        time.sleep(30)
    """)
    srv = ProbeServer(sys.executable, [str(script)], r"Listening on port \d+", 10)
    srv.start()
    try:
        assert srv.running and "booting" in srv.output()
    finally:
        srv.stop()
    assert not srv.running


def test_probe_server_not_ready_reports_its_output(tmp_path):
    script = _fake_server(tmp_path, """
        print("Error: no device found", flush=True)
    """)
    srv = ProbeServer(sys.executable, [str(script)], r"Listening", 5)
    with pytest.raises(StationError, match="no device found"):
        srv.start()


def test_probe_server_from_manifest_fills_placeholders(tmp_path):
    spec = from_sections({"debug": {"host": "127.0.0.1", "port": 4321, "threads": [1]},
                          "probe": {"config": "probe/board.cfg"}}, base_dir=str(tmp_path))
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "server").write_text("")
    manifest = {"name": "p", "server": {"command": "bin/server",
                                        "args": ["-f", "{config}", "-c", "gdb_port {port}", "-s", "{root}"],
                                        "ready": "ok"}}
    srv = ProbeServer.from_manifest(manifest, str(tmp_path), spec)
    assert srv.command == str(tmp_path / "bin" / "server")
    assert srv.args == ["-f", str(tmp_path / "probe/board.cfg"), "-c", "gdb_port 4321", "-s", str(tmp_path)]


# --- probe package lookup ---------------------------------------------

def _probe_pkg(root, version="0.12.0", core=">=1.0"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text(
        f"name: hfim-probe-test\nversion: {version}\ncore: '{core}'\n"
        "server: {command: srv, args: [], ready: ok}\n")
    return root


def test_resolve_probe_from_registry_env_and_explicit(hfim_home, tmp_path, monkeypatch):
    from fim.core.simulator_manifest import resolve_probe
    _probe_pkg(hfim_home / "probes" / "hfim-probe-test" / "0.12.0")
    data, root = resolve_probe({"probe": "hfim-probe-test@0.12.0"}, "1.11.12")
    assert data["version"] == "0.12.0" and root.endswith("0.12.0")
    other = _probe_pkg(tmp_path / "elsewhere", "0.13.0")
    monkeypatch.setenv("HFIM_PROBE_TEST", str(other))
    assert resolve_probe({"probe": "hfim-probe-test"}, "1.11.12")[0]["version"] == "0.13.0"
    third = _probe_pkg(tmp_path / "explicit", "0.14.0")
    assert resolve_probe({"probe": "hfim-probe-test", "probe_manifest": str(third)},
                         "1.11.12")[0]["version"] == "0.14.0"
    assert resolve_probe({}, "1.11.12") is None


def test_resolve_probe_refuses_core_range(hfim_home):
    from fim.core.simulator_manifest import SimulatorManifestError, resolve_probe
    _probe_pkg(hfim_home / "probes" / "hfim-probe-test" / "0.12.0", core=">=9")
    with pytest.raises(SimulatorManifestError, match="requires hfim "):
        resolve_probe({"probe": "hfim-probe-test@0.12.0"}, "1.11.12")


# --- console ----------------------------------------------------------

def test_tcp_console_collects_text():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]

    def serve():
        conn, _ = srv.accept()
        conn.sendall(b"*** Booting ***\nresult 42\n")
        conn.close()
    threading.Thread(target=serve, daemon=True).start()
    con = TcpConsole("127.0.0.1", port)
    con.start()
    import time
    deadline = time.time() + 5
    while "result 42" not in con.text() and time.time() < deadline:
        time.sleep(0.02)
    con.stop()
    srv.close()
    assert "result 42" in con.text()


# --- reset step -------------------------------------------------------

def test_reset_step_methods(tmp_path):
    seen = []
    run_reset_step(ResetStep("gdb", "reset halt"), seen.append, str(tmp_path))
    assert seen == ["reset halt"]
    run_reset_step(ResetStep("command", "touch cycled"), seen.append, str(tmp_path))
    assert (tmp_path / "cycled").exists()
    with pytest.raises(StationError, match="exited 3"):
        run_reset_step(ResetStep("command", "exit 3"), seen.append, str(tmp_path))
    prompts = []
    run_reset_step(ResetStep("manual"), seen.append, str(tmp_path), prompt=prompts.append)
    assert prompts


# --- backend registration, config keys, fault math --------------------

def test_factory_returns_hardware_and_refuses_unreachable_targets():
    from fim.core import CampaignSetupError, create_simulator_controller
    from fim.core.hardware_simulator import HardwareSimulatorController
    ctrl = create_simulator_controller({"simulator_backend": "hardware", "fault_target": "memory"})
    assert isinstance(ctrl, HardwareSimulatorController)
    with pytest.raises(CampaignSetupError, match="registers and memory"):
        create_simulator_controller({"simulator_backend": "hardware", "fault_target": "cache_l1d"})


def test_hardware_config_keys_are_known():
    from fim.utils.config import KNOWN_CONFIG_KEYS
    assert {"hardware", "hardware_trigger", "probe", "probe_manifest"} <= KNOWN_CONFIG_KEYS


def test_apply_fault_mask_matches_fault_models():
    from fim.core.fault_models import SingleBitFlip, StuckAt, StuckAtType
    v = 0xF0F0
    assert apply_fault_mask("single_bit_flip", v, 1 << 3) == SingleBitFlip(seed=1).inject(v, 64, 3)[0]
    assert apply_fault_mask("stuck_at_0", v, 1 << 4) == StuckAt(StuckAtType.STUCK_AT_0, seed=1).inject(v, 64, 4)[0]
    assert apply_fault_mask("stuck_at_1", v, 1 << 0) == StuckAt(StuckAtType.STUCK_AT_1, seed=1).inject(v, 64, 0)[0]
    with pytest.raises(ValueError):
        apply_fault_mask("melt", v, 1)


# --- GDB helpers --------------------------------------------------------

def _gdb(responses):
    from fim.core.gdb_controller import GDBController
    g = GDBController.__new__(GDBController)
    g._connected = True
    g.timeout = 5.0
    g.arch = "riscv64"
    g._gdbmi = MagicMock()
    batches = iter(responses)

    def write(cmd, *args, **kwargs):  # GDB echoes a command's MI token
        tok = cmd.split("-", 1)[0]
        return [dict(r, token=int(tok)) if r.get("type") == "result" and tok.isdigit() else r
                for r in next(batches)]
    g._gdbmi.write.side_effect = write
    return g


def test_gdb_monitor_load_select_and_threads():
    from fim.core.gdb_controller import GDBError
    g = _gdb([
        [{"type": "console", "payload": "halted\n"}, {"type": "result", "message": "done"}],
        [{"type": "result", "message": "error", "payload": {"msg": "x"}}],
        [{"type": "result", "message": "done"}],
        [{"type": "result", "message": "done"}],
        [{"type": "result", "message": "done", "payload": {"value": "0x1234"}}],
        [{"type": "result", "message": "done"}],
        [{"type": "result", "message": "done", "payload": {"threads": [
            {"id": "1", "state": "stopped", "frame": {"addr": "0x80000010"}},
            {"id": "2", "state": "running"}]}}],
    ])
    assert g.monitor('reset "halt"') == "halted\n"
    assert g._gdbmi.write.call_args_list[0].args[0] == '-interpreter-exec console "monitor reset \\"halt\\""'
    with pytest.raises(GDBError):
        g.monitor("bad")
    g.load_program()
    assert g._gdbmi.write.call_args_list[2].args[0] == "-target-download"
    g.select_thread(3)
    assert g._gdbmi.write.call_args_list[3].args[0] == "-thread-select 3"
    assert g.read_csr("minstret") == 0x1234
    assert g._gdbmi.write.call_args_list[4].args[0] == "-data-evaluate-expression $minstret"
    g.flush_register_cache()
    assert g._gdbmi.write.call_args_list[5].args[0] == \
        '-interpreter-exec console "maintenance flush register-cache"'
    assert g.is_core_register("a0") and g.is_core_register("pc") and not g.is_core_register("mpccr")
    assert g.threads() == [(1, "stopped", 0x80000010), (2, "running", None)]


@pytest.mark.parametrize("ports, given, width", [
    (None, {"xlen": 32}, 32), ([3344, 3355], {"xlen": 32}, 32), (None, {}, 64),
])
def test_the_session_takes_the_campaigns_xlen(ports, given, width):
    """xlen wins over the arch: on a hart in an RV32 context behind a 64-bit
    debug link, a register is written and read back as 32 bits, on the one
    connection and on one connection per hart."""
    from fim.core.hardware_simulator import _default_session
    debug = {"host": "127.0.0.1", "port": 3333, "threads": [1]}
    if ports:
        debug = {"host": "127.0.0.1", "ports": ports, "step": "step",
                 "probe_targets": ["cpu0", "cpu1"], "halt_command": "{target} arp_halt"}
    session = _default_session(from_sections({"debug": debug}),
                               dict(given, simulator_backend="hardware", arch="riscv64"), "x.elf")
    for one in getattr(session, "_harts", [session]):
        assert one._gdb._effective_arch_bits() == width


def test_gdb_load_waits_past_download_progress_for_the_answer():
    """A slow download answers with +download progress first; the load is
    GDB's result record, read until it arrives, or a failure without one."""
    from fim.core.gdb_controller import GDBError
    progress = {"type": "output", "payload": '+download,{section="text"}'}
    g = _gdb([[progress]])
    g._gdbmi.get_gdb_response.side_effect = [
        [progress], [], [{"type": "result", "message": "done"}]]
    g.load_program()
    assert g._gdbmi.write.call_args.args[0] == "-target-download"
    assert g._gdbmi.get_gdb_response.call_count == 3

    g = _gdb([[progress]])
    g._gdbmi.get_gdb_response.return_value = []
    with pytest.raises(GDBError):
        g.load_program(timeout=0.1)


def test_gdb_resume_follows_gdbs_answer():
    """resume returns on ^running (a stop may follow in the same read) and
    raises on ^error, the continue GDB could not start."""
    from fim.core.gdb_controller import GDBError
    g = _gdb([[{"type": "result", "message": "running"},
               {"type": "notify", "message": "stopped"}]])
    g.resume()
    assert re.fullmatch(r"[0-9]+-exec-continue", g._gdbmi.write.call_args_list[0].args[0])
    g = _gdb([[{"type": "log", "payload": "Cannot insert hardware breakpoint 1."},
               {"type": "result", "message": "error", "payload": {"msg": "Command aborted."}}]])
    with pytest.raises(GDBError, match="Command aborted"):
        g.resume()


def test_a_stop_gdb_has_already_sent_is_taken_with_no_wait():
    """take_stop(0) waits for nothing, but a stop already in GDB's output is
    a stop: a halt request that misses it would interrupt a target that
    has stopped. It reads once and sends no command."""
    g = _gdb([[]])
    waiting = [[{"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}]]
    g._gdbmi.get_gdb_response.side_effect = lambda **kw: waiting.pop(0) if waiting else []
    assert g.take_stop(0) == {"reason": "breakpoint-hit"}
    assert g.take_stop(0) is None
    assert g._gdbmi.get_gdb_response.call_count == 2
    assert all(c.kwargs["timeout_sec"] == 0 for c in g._gdbmi.get_gdb_response.call_args_list)
    g._gdbmi.write.assert_not_called()


def test_stop_events_are_kept_from_any_reply_and_taken_in_order():
    """A *stopped record that arrives with another command's reply is kept
    for the waiter; take_stop reads more output only when none is kept,
    and sends no command while waiting."""
    g = _gdb([[{"type": "result", "message": "running"},
               {"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}]])
    later = [[], [{"type": "notify", "message": "stopped", "payload": {"reason": "signal-received"}}]]
    g._gdbmi.get_gdb_response.side_effect = lambda **kw: later.pop(0) if later else []
    g.resume()
    assert g.take_stop(1.0)["reason"] == "breakpoint-hit"
    assert g.take_stop(1.0)["reason"] == "signal-received"
    assert g._gdbmi.write.call_count == 1          # only the continue was sent
    assert g.take_stop(0.05) is None
    g.clear_stop_events()
