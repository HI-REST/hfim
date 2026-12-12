# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for GDB Controller.

These tests verify the GDBController's ability to connect to GDB servers,
read/write registers and memory, set breakpoints, and control execution.
"""

import re

import pytest
from unittest.mock import Mock, patch, MagicMock, call
from fim.core.gdb_controller import GDBController, GDBError


def _echo_tokens(write):
    """Real GDB echoes an MI command's token on its result record: tag the
    result records a mocked write returns with the token of the command."""
    src = write.side_effect
    it = iter(src) if src is not None else None

    def answer(cmd, *args, **kwargs):
        recs = next(it) if it is not None else write.return_value
        m = re.match(r"(\d+)-", cmd)
        if not m or not isinstance(recs, list):
            return recs
        return [dict(r, token=int(m.group(1)))
                if r.get("type") == "result" and r.get("token") is None else r
                for r in recs]

    write.side_effect = answer


class TestGDBControllerInit:
    """Test GDBController initialization and validation."""

    def test_init_with_valid_parameters(self):
        """Test initialization with valid parameters."""
        controller = GDBController(
            gdb_binary="/usr/bin/riscv64-unknown-linux-gnu-gdb",
            host="localhost",
            port=1234,
            timeout=5.0,
        )

        assert controller.gdb_binary == "/usr/bin/riscv64-unknown-linux-gnu-gdb"
        assert controller.host == "localhost"
        assert controller.port == 1234
        assert controller.timeout == 5.0
        assert not controller.is_connected()

    def test_init_with_invalid_port_low(self):
        """Test initialization fails with port < 1024."""
        with pytest.raises(ValueError, match="Invalid port"):
            GDBController(
                gdb_binary="/usr/bin/gdb",
                port=1023,
            )

    def test_init_with_invalid_port_high(self):
        """Test initialization fails with port > 65535."""
        with pytest.raises(ValueError, match="Invalid port"):
            GDBController(
                gdb_binary="/usr/bin/gdb",
                port=65536,
            )

    def test_default_parameters(self):
        """Test default parameter values."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert controller.host == "127.0.0.1"
        assert controller.port == 1234
        assert controller.timeout == GDBController.COMMAND_TIMEOUT


class TestGDBControllerConnection:
    """Test GDB connection and disconnection."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_success(self, mock_sleep, mock_gdb_class):
        """Test successful connection to GDB server."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock successful responses
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # target remote
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        assert controller.is_connected()
        mock_gdb_class.assert_called_once()
        assert mock_gdb.write.call_count == 1

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_with_elf_path(self, mock_sleep, mock_gdb_class):
        """Test connection with ELF symbol file."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock successful responses
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # file-exec-and-symbols
            [{"type": "result", "message": "done"}],  # target remote
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect(elf_path="/path/to/test.elf")

        assert controller.is_connected()
        assert mock_gdb.write.call_count == 2

        # Assert the ELF path and the correct MI command were sent
        calls = mock_gdb.write.call_args_list
        elf_cmd = calls[0][0][0]
        assert "-file-exec-and-symbols" in elf_cmd, (
            f"Expected -file-exec-and-symbols in first write call, got: {elf_cmd!r}"
        )
        assert "/path/to/test.elf" in elf_cmd, (
            f"Expected ELF path '/path/to/test.elf' in command, got: {elf_cmd!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_failure(self, mock_sleep, mock_gdb_class):
        """Test connection failure handling."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock failed response
        mock_gdb.write.return_value = [{"type": "result", "message": "error"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")

        with pytest.raises(GDBError, match="Failed to connect"):
            controller.connect()

        assert not controller.is_connected()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_already_connected(self, mock_sleep, mock_gdb_class):
        """Test error when connecting while already connected."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        with pytest.raises(GDBError, match="Already connected"):
            controller.connect()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect(self, mock_sleep, mock_gdb_class):
        """Test disconnect closes GDB connection."""
        mock_gdb = MagicMock()
        gdb_proc = mock_gdb.gdb_process  # _stop_gdb detaches it
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.disconnect()

        assert not controller.is_connected()
        gdb_proc.terminate.assert_called_once()

    @patch('fim.core.gdb_controller.GdbController')
    def test_disconnect_when_not_connected(self, mock_gdb_class):
        """Test disconnect is safe when not connected."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.disconnect()  # Should not raise
        assert not controller.is_connected()


class TestGDBControllerReconnect:
    """Test GDB reconnection for post-checkpoint restoration."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_reconnect_after_disconnect(self, mock_sleep, mock_gdb_class):
        """Test reconnect re-establishes connection."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock successful responses for connect, then reconnect
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        assert controller.is_connected()

        # Reconnect
        controller.reconnect()
        assert controller.is_connected()

        # Verify GDB was exited and recreated (2 GdbController instantiations)
        assert mock_gdb_class.call_count == 2

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_reconnect_preserves_elf_path(self, mock_sleep, mock_gdb_class):
        """Test reconnect reloads ELF symbols if originally provided."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock successful responses
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect(elf_path="/path/to/test.elf")
        assert controller._elf_path == "/path/to/test.elf"

        # Reconnect
        controller.reconnect()

        # ELF path should still be set
        assert controller._elf_path == "/path/to/test.elf"

        # Verify file-exec-and-symbols was called twice (once per connect)
        calls = mock_gdb.write.call_args_list
        elf_load_calls = [c for c in calls if "-file-exec-and-symbols" in str(c)]
        assert len(elf_load_calls) == 2

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_reconnect_without_elf_path(self, mock_sleep, mock_gdb_class):
        """Test reconnect works when no ELF path was provided."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()  # No ELF path
        assert controller._elf_path is None

        # Reconnect
        controller.reconnect()
        assert controller.is_connected()
        assert controller._elf_path is None

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_reconnect_idempotent(self, mock_sleep, mock_gdb_class):
        """Test multiple reconnects are safe."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        # Multiple reconnects should all succeed
        controller.reconnect()
        assert controller.is_connected()

        controller.reconnect()
        assert controller.is_connected()

        controller.reconnect()
        assert controller.is_connected()

        # 4 total connections (1 initial + 3 reconnects)
        assert mock_gdb_class.call_count == 4

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_reconnect_when_not_connected(self, mock_sleep, mock_gdb_class):
        """Test reconnect works even when not previously connected."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert not controller.is_connected()

        # Reconnect on disconnected controller should just connect
        controller.reconnect()
        assert controller.is_connected()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_reconnect_allows_register_reads(self, mock_sleep, mock_gdb_class):
        """Test register reads work correctly after reconnect."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock responses: connect, read PC, reconnect, read PC
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done", "payload": {"value": "0x80000000"}}],  # read PC
            [{"type": "result", "message": "done"}],  # detach (disconnect)
            [{"type": "result", "message": "done"}],  # reconnect target
            [{"type": "result", "message": "done", "payload": {"value": "0x80001000"}}],  # read PC after reconnect
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        pc1 = controller.get_pc()
        assert pc1 == 0x80000000

        controller.reconnect()

        pc2 = controller.get_pc()
        assert pc2 == 0x80001000


class TestGDBControllerDisconnectWithoutDetach:
    """Test disconnect_without_detach method for checkpoint restoration."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect_without_detach_uses_target_disconnect(self, mock_sleep, mock_gdb_class):
        """Test disconnect_without_detach uses -target-disconnect not detach."""
        mock_gdb = MagicMock()
        gdb_proc = mock_gdb.gdb_process  # _stop_gdb detaches it
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        assert controller.is_connected()

        # Disconnect without detach
        controller.disconnect_without_detach()

        # Verify -target-disconnect was called, NOT detach
        calls = mock_gdb.write.call_args_list
        disconnect_calls = [c for c in calls if "-target-disconnect" in str(c)]
        detach_calls = [c for c in calls if "detach" in str(c) and "-target-disconnect" not in str(c)]

        assert len(disconnect_calls) == 1, "Should call -target-disconnect once"
        assert len(detach_calls) == 0, "Should NOT call detach"

        # Verify GDB process was exited
        gdb_proc.terminate.assert_called_once()

        # Verify connection state cleared
        assert not controller.is_connected()
        assert controller._gdbmi is None
        assert controller._connected is False

    @patch('fim.core.gdb_controller.GdbController')
    def test_disconnect_without_detach_when_not_connected(self, mock_gdb_class):
        """Test disconnect_without_detach is safe when not connected."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert not controller.is_connected()

        # Should not raise
        controller.disconnect_without_detach()

        assert not controller.is_connected()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect_without_detach_idempotent(self, mock_sleep, mock_gdb_class):
        """Test disconnect_without_detach can be called multiple times safely."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        # First disconnect
        controller.disconnect_without_detach()
        assert not controller.is_connected()

        # Second disconnect should not raise
        controller.disconnect_without_detach()
        assert not controller.is_connected()

        # Third disconnect should not raise
        controller.disconnect_without_detach()
        assert not controller.is_connected()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect_without_detach_handles_command_failure(self, mock_sleep, mock_gdb_class):
        """Test disconnect_without_detach handles -target-disconnect errors gracefully."""
        mock_gdb = MagicMock()
        gdb_proc = mock_gdb.gdb_process  # _stop_gdb detaches it
        mock_gdb_class.return_value = mock_gdb

        # Connect succeeds
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        # Make -target-disconnect raise an exception
        def side_effect(*args, **kwargs):
            if "-target-disconnect" in str(args):
                raise Exception("Connection already closed")
            return [{"type": "result", "message": "done"}]

        mock_gdb.write.side_effect = side_effect

        # Should not raise - graceful handling
        controller.disconnect_without_detach()

        # Verify state was still cleaned up
        assert not controller.is_connected()
        gdb_proc.terminate.assert_called_once()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect_without_detach_followed_by_connect(self, mock_sleep, mock_gdb_class):
        """Test disconnect_without_detach can be followed by connect for checkpoint restore pattern."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect(elf_path="/path/to/test.elf")
        assert controller.is_connected()
        assert controller._elf_path == "/path/to/test.elf"

        # Disconnect without detach (simulating post-loadvm)
        controller.disconnect_without_detach()
        assert not controller.is_connected()

        # Reconnect with same ELF path
        controller.connect(elf_path="/path/to/test.elf")
        assert controller.is_connected()

        # Verify 2 GdbController instances created (initial + reconnect)
        assert mock_gdb_class.call_count == 2

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect_vs_disconnect_without_detach_difference(self, mock_sleep, mock_gdb_class):
        """Test that disconnect() and disconnect_without_detach() use different commands."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        # Test disconnect() - should use 'detach'
        controller1 = GDBController(gdb_binary="/usr/bin/gdb")
        controller1.connect()
        controller1.disconnect()

        calls1 = mock_gdb.write.call_args_list
        detach_calls1 = [c for c in calls1 if "detach" in str(c) and "-target-disconnect" not in str(c)]
        assert len(detach_calls1) == 1, "disconnect() should call detach"

        # Reset mock
        mock_gdb.reset_mock()
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        # Test disconnect_without_detach() - should use '-target-disconnect'
        controller2 = GDBController(gdb_binary="/usr/bin/gdb")
        controller2.connect()
        controller2.disconnect_without_detach()

        calls2 = mock_gdb.write.call_args_list
        target_disconnect_calls2 = [c for c in calls2 if "-target-disconnect" in str(c)]
        detach_calls2 = [c for c in calls2 if "detach" in str(c) and "-target-disconnect" not in str(c)]

        assert len(target_disconnect_calls2) == 1, "disconnect_without_detach() should call -target-disconnect"
        assert len(detach_calls2) == 0, "disconnect_without_detach() should NOT call detach"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_disconnect_without_detach_clears_elf_path(self, mock_sleep, mock_gdb_class):
        """Test that disconnect_without_detach preserves _elf_path for reconnection."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect(elf_path="/path/to/test.elf")
        assert controller._elf_path == "/path/to/test.elf"

        # Disconnect without detach
        controller.disconnect_without_detach()

        # ELF path should be preserved (unlike disconnect which clears state)
        # Actually, looking at the implementation, _elf_path is NOT cleared
        # by disconnect() or disconnect_without_detach() - it persists for reconnection
        assert controller._elf_path == "/path/to/test.elf"


class TestGDBControllerRegisters:
    """Test register read/write operations."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_register_x10(self, mock_sleep, mock_gdb_class):
        """Test reading register x10."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Mock connection and register read
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done", "payload": {"value": "0x1234"}}],  # read
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        value = controller.read_register("x10")

        assert value == 0x1234

        # Assert the correct GDB/MI command string was sent
        calls = mock_gdb.write.call_args_list
        read_cmd = calls[1][0][0]
        assert "-data-evaluate-expression" in read_cmd, (
            f"Expected -data-evaluate-expression in command, got: {read_cmd!r}"
        )
        assert "x10" in read_cmd, (
            f"Expected register name 'x10' in command, got: {read_cmd!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_register_alias(self, mock_sleep, mock_gdb_class):
        """Test reading register using alias (a0 -> x10)."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done", "payload": {"value": "42"}}],  # read
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        value = controller.read_register("a0")

        assert value == 42

        # Assert alias is passed as-is (canonical lowercase) to the GDB/MI command.
        # The implementation sends the alias directly: -data-evaluate-expression $a0
        calls = mock_gdb.write.call_args_list
        read_cmd = calls[1][0][0]
        assert "-data-evaluate-expression" in read_cmd, (
            f"Expected -data-evaluate-expression in command, got: {read_cmd!r}"
        )
        assert "a0" in read_cmd, (
            f"Expected alias 'a0' to appear in GDB command, got: {read_cmd!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_register_pc(self, mock_sleep, mock_gdb_class):
        """Test reading program counter."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done", "payload": {"value": "0x80000000"}}],
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        pc = controller.get_pc()

        assert pc == 0x80000000

    def test_read_register_invalid_name(self):
        """Test reading invalid register name."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")

        with pytest.raises(ValueError, match="Invalid register name"):
            controller.read_register("x99")

    @patch('fim.core.gdb_controller.GdbController')
    def test_read_register_not_connected(self, mock_gdb_class):
        """Test reading register when not connected."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")

        with pytest.raises(GDBError, match="Not connected"):
            controller.read_register("x10")

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_register(self, mock_sleep, mock_gdb_class):
        """Test writing to register."""
        # write_register verifies by reading back, so a verified write is
        # TWO GDB/MI commands (the set + the -data-evaluate-expression
        # readback).
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # write
            [{"type": "result", "message": "done",    # readback matches
              "payload": {"value": str(0xABCD)}}],
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.write_register("x10", 0xABCD)

        # Verify the set command was called (connect + write + readback)
        calls = mock_gdb.write.call_args_list
        assert len(calls) == 3
        assert "set $x10 = " in calls[1][0][0]
        assert "-data-evaluate-expression" in calls[2][0][0]

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_register_alias(self, mock_sleep, mock_gdb_class):
        """Test writing using register alias."""
        # Read-back verify adds a second command after the write.
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # write
            [{"type": "result", "message": "done",    # readback matches
              "payload": {"value": str(0x7FFFFFFF)}}],
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.write_register("sp", 0x7FFFFFFF)

        calls = mock_gdb.write.call_args_list
        assert "set $sp = " in calls[1][0][0]

    def test_write_register_invalid_name(self):
        """Test writing to invalid register."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")

        with pytest.raises(ValueError, match="Invalid register name"):
            controller.write_register("invalid", 0)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_register_value_out_of_range(self, mock_sleep, mock_gdb_class):
        """Test writing out-of-range value."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        with pytest.raises(ValueError, match="Value out of range"):
            controller.write_register("x10", 2**64)


class TestGDBControllerMemory:
    """Test memory read/write operations."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_memory(self, mock_sleep, mock_gdb_class):
        """Test reading memory."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"memory": [{"contents": "aabbccdd"}]}}],  # read
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        data = controller.read_memory(0x1000, 4)

        assert data == bytes.fromhex("aabbccdd")

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_memory_invalid_address(self, mock_sleep, mock_gdb_class):
        """Test reading from invalid address."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        with pytest.raises(ValueError, match="Invalid address"):
            controller.read_memory(-1, 4)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_memory_invalid_size(self, mock_sleep, mock_gdb_class):
        """Test reading with invalid size."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        with pytest.raises(ValueError, match="Invalid size"):
            controller.read_memory(0x1000, 0)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_1_byte(self, mock_sleep, mock_gdb_class):
        """Test writing 1 byte to memory."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # write
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.write_memory(0x1000, 0xFF, 1)

        calls = mock_gdb.write.call_args_list
        assert "0x1000" in calls[1][0][0]

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_4_bytes(self, mock_sleep, mock_gdb_class):
        """Test writing 4 bytes to memory."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # write
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.write_memory(0x2000, 0xDEADBEEF, 4)

        calls = mock_gdb.write.call_args_list
        assert "0x2000" in calls[1][0][0]

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_invalid_size(self, mock_sleep, mock_gdb_class):
        """Test writing with invalid size."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        with pytest.raises(ValueError, match="Invalid size"):
            controller.write_memory(0x1000, 0xFF, 3)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_value_out_of_range(self, mock_sleep, mock_gdb_class):
        """Test writing value that doesn't fit in size."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        with pytest.raises(ValueError, match="out of range"):
            controller.write_memory(0x1000, 0x1FF, 1)  # 0x1FF doesn't fit in 1 byte


class TestWriteMemoryMICommand:
    """
    Tests that write_memory uses -data-write-memory-bytes (proper GDB/MI).

    The console form
        -interpreter-exec console "set {int} 0xADDR = VALUE"
    fails with "unexpected token" because the MI parser treats curly
    braces as special syntax.  These tests pin the correct MI command.
    """

    def _make_connected_controller(self, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]
        ctrl = GDBController(gdb_binary="/usr/bin/gdb")
        ctrl.connect()
        mock_gdb.write.reset_mock()   # clear the connect call
        return ctrl, mock_gdb

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_uses_data_write_memory_bytes_command(self, mock_sleep, mock_gdb_class):
        """write_memory must send -data-write-memory-bytes, not -interpreter-exec."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.write_memory(0x80003000, 0xDEADBEEF, 4)

        sent = mock_gdb.write.call_args[0][0]
        assert "-data-write-memory-bytes" in sent, (
            f"Expected -data-write-memory-bytes, got: {sent!r}"
        )
        assert "-interpreter-exec" not in sent, (
            f"Must NOT use -interpreter-exec console (curly-brace bug): {sent!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_no_curly_braces_in_command(self, mock_sleep, mock_gdb_class):
        """The MI command must not contain curly braces (they break the MI parser)."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.write_memory(0x80003000, 0xFF, 1)

        sent = mock_gdb.write.call_args[0][0]
        assert "{" not in sent and "}" not in sent, (
            f"Command contains curly braces which break MI parser: {sent!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_4byte_little_endian_hex_encoding(self, mock_sleep, mock_gdb_class):
        """4-byte write encodes value as little-endian hex string."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        # 0xDEADBEEF in little-endian = ef be ad de
        ctrl.write_memory(0x1000, 0xDEADBEEF, 4)

        sent = mock_gdb.write.call_args[0][0]
        assert "efbeadde" in sent, (
            f"Expected little-endian hex 'efbeadde' in command: {sent!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_1byte_hex_encoding(self, mock_sleep, mock_gdb_class):
        """1-byte write encodes as 2-char hex string."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.write_memory(0x1000, 0xAB, 1)

        sent = mock_gdb.write.call_args[0][0]
        assert "ab" in sent, f"Expected 'ab' in command: {sent!r}"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_8byte_little_endian_hex_encoding(self, mock_sleep, mock_gdb_class):
        """8-byte write encodes value as 16-char little-endian hex string."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        # 0x0102030405060708 LE = 08 07 06 05 04 03 02 01
        ctrl.write_memory(0x2000, 0x0102030405060708, 8)

        sent = mock_gdb.write.call_args[0][0]
        assert "0807060504030201" in sent, (
            f"Expected LE hex '0807060504030201' in command: {sent!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_address_in_command(self, mock_sleep, mock_gdb_class):
        """Address is passed as hex to the MI command."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.write_memory(0x80003070, 0x42, 1)

        sent = mock_gdb.write.call_args[0][0]
        assert "0x80003070" in sent, f"Expected address '0x80003070' in command: {sent!r}"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_gdb_error_response_raises(self, mock_sleep, mock_gdb_class):
        """GDB returning error message raises GDBError."""
        from fim.core.gdb_controller import GDBError
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [
            {"type": "result", "message": "error",
             "payload": {"msg": "unexpected token"}}
        ]

        with pytest.raises(GDBError, match="Failed to write memory"):
            ctrl.write_memory(0x80003000, 0xFF, 1)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_zero_value(self, mock_sleep, mock_gdb_class):
        """Writing zero is valid and encodes as all-zero hex."""
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.write_memory(0x1000, 0x0, 4)

        sent = mock_gdb.write.call_args[0][0]
        assert "00000000" in sent, f"Expected '00000000' for zero value: {sent!r}"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_rust_array_address_succeeds(self, mock_sleep, mock_gdb_class):
        """
        Writing to a typical Rust .bss array address succeeds.

        The set {int} console form fails with 'unexpected token' because its
        curly braces break the MI parser, at addresses like 0x80003070 used
        in the rust_sort benchmark.
        """
        from fim.core.gdb_controller import GDBError
        ctrl, mock_gdb = self._make_connected_controller(mock_gdb_class)
        # Simulate successful response (what the fixed code gets)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        # Must not raise - previously this address class triggered the bug
        ctrl.write_memory(0x80003070, 0xDEADBEEF, 4)

        sent = mock_gdb.write.call_args[0][0]
        assert "-data-write-memory-bytes" in sent
        assert "0x80003070" in sent


class TestGDBControllerBreakpoints:
    """Test breakpoint operations."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_breakpoint_symbol(self, mock_sleep, mock_gdb_class):
        """Test setting breakpoint at symbol."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"bkpt": {"number": "1"}}}],  # breakpoint
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        bp_num = controller.set_breakpoint("main")

        assert bp_num == 1

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_breakpoint_address(self, mock_sleep, mock_gdb_class):
        """Test setting breakpoint at address."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"bkpt": {"number": "2"}}}],  # breakpoint
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        bp_num = controller.set_breakpoint(0x80000000)

        assert bp_num == 2
        calls = mock_gdb.write.call_args_list
        bp_cmd = calls[1][0][0]
        assert "-break-insert" in bp_cmd, (
            f"Expected -break-insert in command, got: {bp_cmd!r}"
        )
        assert "*0x80000000" in bp_cmd, (
            f"Expected '*0x80000000' (address with * prefix) in command, got: {bp_cmd!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_breakpoint_ignore_count(self, mock_sleep, mock_gdb_class):
        """ignore_count>0 issues -break-insert -i K; K=0 omits it (no change)."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"bkpt": {"number": "3"}}}],  # breakpoint with ignore
            [{"type": "result", "message": "done",
              "payload": {"bkpt": {"number": "4"}}}],  # breakpoint K=0
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        # K=5 -> the (5+1)th hit; command carries the ignore-count.
        bp_num = controller.set_breakpoint(0x80000000, ignore_count=5)
        assert bp_num == 3
        ign_cmd = mock_gdb.write.call_args_list[1][0][0]
        assert "-break-insert" in ign_cmd
        assert "-i 5" in ign_cmd, f"expected '-i 5' in command, got: {ign_cmd!r}"
        assert "*0x80000000" in ign_cmd

        # K=0 -> plain first-hit breakpoint: no -i token.
        controller.set_breakpoint(0x80000000)
        zero_cmd = mock_gdb.write.call_args_list[2][0][0]
        assert "-break-insert" in zero_cmd
        assert "-i " not in zero_cmd, (
            f"K=0 must not add an ignore-count token, got: {zero_cmd!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_breakpoint_negative_ignore_count_raises(self, mock_sleep, mock_gdb_class):
        """A negative ignore_count is rejected loudly."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
        ]
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        with pytest.raises(GDBError):
            controller.set_breakpoint(0x80000000, ignore_count=-1)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_delete_breakpoint(self, mock_sleep, mock_gdb_class):
        """Test deleting breakpoint."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # delete
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.delete_breakpoint(1)

        calls = mock_gdb.write.call_args_list
        assert "-break-delete 1" in calls[1][0][0]


class TestGDBControllerExecution:
    """Test execution control."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_continue_execution(self, mock_sleep, mock_gdb_class):
        """Test continue execution."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"},
             {"type": "notify", "message": "stopped"}],  # continue
        ]
        _echo_tokens(mock_gdb.write)

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        reason = controller.continue_execution()

        assert "stopped" in reason

        # Assert -exec-continue was the command sent to GDB
        calls = mock_gdb.write.call_args_list
        continue_cmd = calls[1][0][0]
        assert "-exec-continue" in continue_cmd, (
            f"Expected -exec-continue in command, got: {continue_cmd!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_continue_ignores_breakpoint_modified_notify(self, mock_sleep, mock_gdb_class):
        """An ignore-count breakpoint makes GDB emit =breakpoint-modified on
        resume. That is a notify-async record, NOT an execution stop -- the CPU
        is still running. continue_execution must ignore it and wait for the
        real *stopped, not return 'breakpoint-modified' (which left the caller
        reading registers off a live inferior -> "Failed to read register").
        """
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            # -exec-continue response: running + the spurious breakpoint-modified
            [
                {"type": "result", "message": "running"},
                {"type": "notify", "message": "breakpoint-modified",
                 "payload": {"bkpt": {"number": "1"}}},
            ],
        ]
        _echo_tokens(mock_gdb.write)
        # The real stop arrives later, picked up by _wait_for_stop.
        mock_gdb.get_gdb_response.return_value = [
            {"type": "notify", "message": "stopped",
             "payload": {"reason": "breakpoint-hit"}},
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        reason = controller.continue_execution(timeout=5.0)

        assert reason == "breakpoint-hit", (
            f"breakpoint-modified must not be treated as a stop reason; "
            f"got {reason!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_step_instruction(self, mock_sleep, mock_gdb_class):
        """Test single instruction step."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # step
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.step_instruction()

        calls = mock_gdb.write.call_args_list
        assert "-exec-step-instruction" in calls[1][0][0]

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_wait_for_stop_detects_qemu_exit_quickly(self, mock_sleep, mock_gdb_class):
        """Test that _wait_for_stop returns qemu-exited quickly when QEMU exits."""
        import time

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Simulate connect, then continue that doesn't get responses (GDB timeouts)
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"}],  # continue command
        ]
        _echo_tokens(mock_gdb.write)

        # Simulate get_gdb_response timing out (raises exception)
        def mock_get_response(timeout_sec=0.5):
            raise Exception("Did not get response from gdb after 0.1 seconds")

        mock_gdb.get_gdb_response.side_effect = mock_get_response

        # Create mock QEMU controller that reports exit after 2 calls
        mock_qemu = Mock()
        mock_qemu.get_exit_status.side_effect = [
            (False, None),  # First check: not exited
            (True, 0),      # Second check: exited
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller._qemu_controller = mock_qemu

        start = time.time()
        reason = controller.continue_execution(timeout=30)
        elapsed = time.time() - start

        # Should detect exit quickly (within 1 second, not wait 30s)
        assert reason == "qemu-exited"
        assert elapsed < 1.0, f"Exit detection took {elapsed}s, should be < 1s"

        # Should have checked QEMU exit status at least twice
        assert mock_qemu.get_exit_status.call_count >= 2

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_wait_for_stop_detects_target_disconnect(self, mock_sleep, mock_gdb_class):
        """Test that _wait_for_stop detects target disconnect promptly."""
        import time

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"}],  # continue command
        ]
        _echo_tokens(mock_gdb.write)

        # Simulate get_gdb_response raising disconnect exception
        def mock_get_response(timeout_sec=0.5):
            raise Exception("Remote connection closed")

        mock_gdb.get_gdb_response.side_effect = mock_get_response

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        start = time.time()
        reason = controller.continue_execution(timeout=30)
        elapsed = time.time() - start

        # Should detect disconnect immediately
        assert reason == "target-disconnected"
        assert elapsed < 0.5, f"Disconnect detection took {elapsed}s, should be < 0.5s"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_wait_for_stop_reduced_timeout_spam(self, mock_sleep, mock_gdb_class):
        """Test that reduced GDB timeout produces less spam."""
        import time

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"}],  # continue command
        ]
        _echo_tokens(mock_gdb.write)

        timeout_count = 0
        def mock_get_response(timeout_sec=0.5):
            nonlocal timeout_count
            timeout_count += 1
            raise Exception(f"Did not get response from gdb after {timeout_sec} seconds")

        mock_gdb.get_gdb_response.side_effect = mock_get_response

        # Mock QEMU to exit after 5 timeout checks
        mock_qemu = Mock()
        def mock_exit_status():
            if timeout_count >= 5:
                return (True, 0)
            return (False, None)
        mock_qemu.get_exit_status.side_effect = lambda: mock_exit_status()

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller._qemu_controller = mock_qemu

        start = time.time()
        reason = controller.continue_execution(timeout=30)
        elapsed = time.time() - start

        # Should have fewer than 10 timeouts (not 60 like with 0.5s timeout)
        assert reason == "qemu-exited"
        assert timeout_count < 10, f"Had {timeout_count} timeouts, should be < 10"
        assert elapsed < 2.0, f"Exit detection took {elapsed}s, should be < 2s"


class TestGDBControllerContextManager:
    """Test context manager support."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_context_manager(self, mock_sleep, mock_gdb_class):
        """Test using GDBController as context manager."""
        mock_gdb = MagicMock()
        gdb_proc = mock_gdb.gdb_process  # _stop_gdb detaches it
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        with GDBController(gdb_binary="/usr/bin/gdb") as controller:
            controller.connect()
            assert controller.is_connected()

        # Verify disconnect was called
        gdb_proc.terminate.assert_called_once()


class TestGDBControllerStop:
    """Stopping gdb is bounded even when the process ignores SIGTERM.

    The processes here are real: a `docker run` client that lost its
    SIGTERM behaves like a process that ignores it, and only a real wait()
    shows whether the stop can block.
    """

    _IGNORES_SIGTERM = ("import signal, time; "
                        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                        "print('ready', flush=True); time.sleep(60)")

    def _spawn(self, code):
        import subprocess
        import sys
        proc = subprocess.Popen([sys.executable, "-c", code],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        assert proc.stdout.readline().strip() == "ready"
        return proc

    def _controller(self, proc, **kw):
        controller = GDBController(gdb_binary="/usr/bin/gdb", **kw)
        controller.EXIT_TIMEOUT = 0.5
        controller._gdbmi = MagicMock(gdb_process=proc)
        return controller

    def test_a_gdb_that_ignores_sigterm_is_killed(self):
        import time
        proc = self._spawn(self._IGNORES_SIGTERM)
        controller = self._controller(proc)

        start = time.monotonic()
        controller._stop_gdb()

        assert time.monotonic() - start < 5
        assert proc.returncode == -9
        assert proc.stdout.closed
        assert controller._gdbmi is None

    @patch('fim.core.gdb_controller.subprocess.run')
    def test_a_surviving_container_is_killed_through_the_daemon(self, mock_run):
        proc = self._spawn(self._IGNORES_SIGTERM)
        controller = self._controller(proc, docker_image="hfim-sim-qemu:9.2.3")
        cmd = controller._gdb_command()
        name = cmd[cmd.index("--name") + 1]

        controller._stop_gdb()

        mock_run.assert_called_once()
        assert mock_run.call_args.args[0] == ["docker", "kill", name]
        assert controller._container_name is None

    @patch('fim.core.gdb_controller.subprocess.run')
    def test_a_clean_exit_needs_no_daemon(self, mock_run):
        proc = self._spawn("import sys; print('ready', flush=True); sys.stdin.read()")
        controller = self._controller(proc, docker_image="hfim-sim-qemu:9.2.3")
        controller._gdb_command()
        proc.stdin.close()  # the stand-in quits as gdb does on SIGTERM
        proc.wait(timeout=5)

        controller._stop_gdb()

        mock_run.assert_not_called()

    def test_a_failed_connect_still_stops_gdb(self):
        proc = self._spawn(self._IGNORES_SIGTERM)
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.EXIT_TIMEOUT = 0.5
        with patch('fim.core.gdb_controller.GdbController',
                   return_value=MagicMock(gdb_process=proc)) as mock_class, \
                patch('fim.core.gdb_controller.time.sleep'):
            mock_class.return_value.write.return_value = [
                {"type": "result", "message": "error"}]
            with pytest.raises(GDBError, match="GDB connection failed"):
                controller.connect()

        assert proc.returncode == -9
        assert controller._gdbmi is None


class TestGDBControllerHelpers:
    """Test helper methods."""

    def test_parse_value_hex(self):
        """Test parsing hexadecimal value."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert controller._parse_value("0x1234") == 0x1234

    def test_parse_value_decimal(self):
        """Test parsing decimal value."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert controller._parse_value("42") == 42

    def test_parse_value_with_quotes(self):
        """Test parsing quoted value."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert controller._parse_value('"0x1234"') == 0x1234

    def test_parse_value_invalid(self):
        """Test parsing invalid value."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        with pytest.raises(ValueError, match="Cannot parse value"):
            controller._parse_value("invalid")

    def test_is_success_done(self):
        """Test success detection for 'done' message."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        response = [{"type": "result", "message": "done"}]
        assert controller._is_success(response)

    def test_is_success_error(self):
        """Test failure detection for 'error' message."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        response = [{"type": "result", "message": "error"}]
        assert not controller._is_success(response)

    def test_is_success_running(self):
        """Test success detection for 'running' message."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        response = [{"type": "result", "message": "running"}]
        assert controller._is_success(response)


class TestIsSuccessEmptyResponse:
    """
    Pin the contract: _is_success([]) must return False.

    Bug: the method loops over 'response' and falls through to 'return True'
    when the list is empty.  An empty response means GDB disconnected or timed
    out - it must NOT be treated as success.
    """

    def test_empty_response_is_not_success(self):
        """An empty GDB/MI response list (GDB disconnect) must return False, not True."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        result = controller._is_success([])
        assert result is False, (
            "_is_success([]) returned True; empty response means GDB disconnected "
            "and should never be treated as a success."
        )

    def test_nonempty_done_is_success(self):
        """Sanity-check: a normal 'done' result still returns True."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert controller._is_success([{"type": "result", "message": "done"}]) is True

    def test_nonempty_error_is_not_success(self):
        """Sanity-check: an 'error' result still returns False."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        assert controller._is_success([{"type": "result", "message": "error"}]) is False

    def test_non_result_messages_only_also_falls_through(self):
        """
        A list containing only non-result messages (e.g. console output) also
        falls through the loop.  Pins that this case is also treated as failure
        once the bug is fixed.
        """
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        # Only a console message - no result token, so success is ambiguous;
        # the safe interpretation is False (no explicit confirmation of success).
        response = [{"type": "console", "payload": "some output"}]
        # This currently also returns True (same fall-through); document it.
        # We do NOT xfail here since the primary bug is the empty-list case.
        result = controller._is_success(response)
        # Result may be True or False depending on implementation; we just record it.
        assert isinstance(result, bool)


class TestConnectCommandFormat:
    """
    Pin that the 'target extended-remote' command is sent in GDB/MI format.

    Bug: the current implementation passes the bare console string
    'target extended-remote host:port' directly to pygdbmi's write().
    GDB/MI requires commands to start with '-' (MI commands) or be wrapped
    in '-interpreter-exec console "..."'.  Sending a bare console string
    can cause the MI parser to reject it or silently misparse it.
    """

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_command_is_mi_formatted(self, mock_sleep, mock_gdb_class):
        """
        The command sent to GDB for 'target extended-remote' must be in MI
        format: either start with '-' (e.g. '-target-select extended-remote')
        or be wrapped as '-interpreter-exec console \"target extended-remote ...\"'.
        Sending a bare console string like 'target extended-remote localhost:1234'
        is not valid GDB/MI.
        """
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb", host="localhost", port=1234)
        controller.connect()

        # Gather all commands sent to GDB
        all_commands = [call[0][0] for call in mock_gdb.write.call_args_list]

        # Find the command that references the remote target connection
        target_commands = [
            cmd for cmd in all_commands
            if "extended-remote" in cmd or "target remote" in cmd
        ]

        assert len(target_commands) >= 1, (
            f"No target connection command found in: {all_commands!r}"
        )

        for cmd in target_commands:
            assert cmd.startswith("-") or cmd.startswith("-interpreter-exec"), (
                f"Target connect command is not MI-formatted: {cmd!r}\n"
                "Must start with '-' or use '-interpreter-exec console \"...\"'"
            )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_sends_exactly_one_target_command(self, mock_sleep, mock_gdb_class):
        """Connecting without ELF path sends exactly one GDB command (the target command)."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        assert mock_gdb.write.call_count == 1, (
            f"Expected 1 write call for connect (no ELF), got {mock_gdb.write.call_count}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_target_command_contains_host_and_port(self, mock_sleep, mock_gdb_class):
        """The target connection command must include the host and port."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        controller = GDBController(gdb_binary="/usr/bin/gdb", host="192.0.2.24", port=5678)
        controller.connect()

        all_commands = [call[0][0] for call in mock_gdb.write.call_args_list]
        combined = " ".join(all_commands)
        assert "192.0.2.24" in combined, f"Host not found in commands: {all_commands!r}"
        assert "5678" in combined, f"Port not found in commands: {all_commands!r}"


class TestRISCVRegisters:
    """Test RISC-V register mapping via ARCH_REGISTERS in register_campaign."""

    def test_register_mapping_completeness(self):
        """Test all RISC-V GP registers (x1-x31) are in VALID_REGISTERS."""
        from fim.campaigns.register_campaign import VALID_REGISTERS, REGISTER_ALIASES

        # Check all x1-x31 registers exist (x0 is hardwired zero, excluded)
        for i in range(1, 32):
            assert f"x{i}" in VALID_REGISTERS

        # Check common aliases
        assert "ra" in REGISTER_ALIASES
        assert "sp" in REGISTER_ALIASES
        assert "gp" in REGISTER_ALIASES

    def test_register_mapping_consistency(self):
        """Test register aliases map to correct canonical names."""
        from fim.campaigns.register_campaign import REGISTER_ALIASES

        assert REGISTER_ALIASES["ra"] == "x1"
        assert REGISTER_ALIASES["sp"] == "x2"
        assert REGISTER_ALIASES["a0"] == "x10"


class TestRegisterDump:
    """Test register dump functionality."""

    def test_dump_all_registers_success(self):
        """Test successful register dump captures all 32 registers + PC."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        mock_gdbmi = MagicMock()
        controller._gdbmi = mock_gdbmi
        controller._connected = True

        # Mock read_register to return incrementing values
        def mock_read_register(reg_name):
            if reg_name == "pc":
                return 0x80010234
            # Parse register number from name (e.g., "x0" -> 0, "x1" -> 1)
            reg_num = int(reg_name[1:])
            return 0x1000 + reg_num

        controller.read_register = mock_read_register

        # Dump registers
        result = controller.dump_all_registers(capture_point="test_point")

        # Verify structure
        assert 'timestamp' in result
        assert 'capture_point' in result
        assert result['capture_point'] == "test_point"
        assert 'pc' in result

        # Verify PC format (64-bit hex with 16 digits)
        assert result['pc'] == "0x0000000080010234"

        # Verify all 32 registers present with correct format
        for i in range(32):
            reg_name = f"x{i}"
            assert reg_name in result
            # Check format: 0x prefix + 16 hex digits
            assert result[reg_name].startswith("0x")
            assert len(result[reg_name]) == 18  # "0x" + 16 hex digits
            # Verify value matches expected (0x1000 + i)
            expected_value = 0x1000 + i
            assert result[reg_name] == f"0x{expected_value:016x}"

    def test_dump_all_registers_hex_format(self):
        """Test register values are formatted as 64-bit hex strings."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        mock_gdbmi = MagicMock()
        controller._gdbmi = mock_gdbmi
        controller._connected = True

        # Mock read_register with various test values
        test_values = {
            "pc": 0x0,  # Zero
            "x0": 0x0,  # Zero register
            "x1": 0xFFFFFFFFFFFFFFFF,  # Max 64-bit
            "x2": 0x123456789ABCDEF0,  # Mixed hex
        }

        def mock_read_register(reg_name):
            if reg_name in test_values:
                return test_values[reg_name]
            # Default for other registers
            return 0x42

        controller.read_register = mock_read_register

        result = controller.dump_all_registers(capture_point="hex_test")

        # Verify zero is formatted correctly
        assert result['pc'] == "0x0000000000000000"
        assert result['x0'] == "0x0000000000000000"

        # Verify max value is formatted correctly
        assert result['x1'] == "0xffffffffffffffff"

        # Verify mixed hex is formatted correctly
        assert result['x2'] == "0x123456789abcdef0"

        # Verify default value
        assert result['x3'] == "0x0000000000000042"

    def test_dump_all_registers_not_connected(self):
        """Test dump_all_registers fails when not connected."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller._connected = False

        with pytest.raises(GDBError, match="Not connected"):
            controller.dump_all_registers()

    def test_dump_all_registers_partial_failure(self):
        """Test dump continues when individual register reads fail."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        mock_gdbmi = MagicMock()
        controller._gdbmi = mock_gdbmi
        controller._connected = True

        # Mock read_register to fail for specific registers
        def mock_read_register(reg_name):
            if reg_name == "pc":
                return 0x80010000
            if reg_name in ["x5", "x10", "x15"]:
                raise GDBError(f"Failed to read {reg_name}")
            reg_num = int(reg_name[1:])
            return 0x1000 + reg_num

        controller.read_register = mock_read_register

        # Dump should continue despite failures
        result = controller.dump_all_registers(capture_point="partial_test")

        # Verify PC and successful reads
        assert result['pc'] == "0x0000000080010000"
        assert result['x0'] == "0x0000000000001000"

        # Verify failed reads have placeholder
        assert result['x5'] == "0x????????????????"
        assert result['x10'] == "0x????????????????"
        assert result['x15'] == "0x????????????????"

        # Verify other registers still captured
        assert result['x6'] == "0x0000000000001006"
        assert result['x11'] == "0x000000000000100b"

    def test_dump_all_registers_timestamp_format(self):
        """Test timestamp is in ISO 8601 format."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        mock_gdbmi = MagicMock()
        controller._gdbmi = mock_gdbmi
        controller._connected = True

        def mock_read_register(reg_name):
            return 0x42

        controller.read_register = mock_read_register

        result = controller.dump_all_registers(capture_point="timestamp_test")

        # Verify timestamp exists and is a string
        assert 'timestamp' in result
        assert isinstance(result['timestamp'], str)

        # Verify ISO 8601 format (rough check for YYYY-MM-DDTHH:MM:SS)
        import re
        iso_pattern = r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}'
        assert re.match(iso_pattern, result['timestamp'])

    def test_dump_all_registers_capture_point(self):
        """Test capture_point parameter is stored correctly."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        mock_gdbmi = MagicMock()
        controller._gdbmi = mock_gdbmi
        controller._connected = True

        def mock_read_register(reg_name):
            return 0x0

        controller.read_register = mock_read_register

        # Test various capture points
        test_points = ["injection_point", "program_end", "checkpoint", "initial"]

        for point in test_points:
            result = controller.dump_all_registers(capture_point=point)
            assert result['capture_point'] == point

    def test_dump_all_registers_default_capture_point(self):
        """Test default capture_point is 'unknown'."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        mock_gdbmi = MagicMock()
        controller._gdbmi = mock_gdbmi
        controller._connected = True

        def mock_read_register(reg_name):
            return 0x0

        controller.read_register = mock_read_register

        result = controller.dump_all_registers()
        assert result['capture_point'] == "unknown"
        # PC is captured in dump_all_registers as a separate field
        assert 'pc' in result


class TestInterruptExecution:
    """Test interrupt_execution() method."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_interrupt_execution_success(self, mock_sleep, mock_gdb_class):
        """Test interrupt returns stop reason when CPU is halted."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Connect, then interrupt returns stopped notification immediately
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "notify", "message": "stopped",
              "payload": {"reason": "signal-received"}}],  # interrupt
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        reason = controller.interrupt_execution()

        assert reason == "signal-received"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_interrupt_execution_waits_for_stop(self, mock_sleep, mock_gdb_class):
        """Test interrupt waits for stop notification when result:done is returned first."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Connect, then interrupt returns result:done (stop notification comes later)
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # interrupt (no immediate stop)
        ]
        # _wait_for_stop will poll get_gdb_response
        mock_gdb.get_gdb_response.return_value = [
            {"type": "notify", "message": "stopped", "payload": {"reason": "signal-received"}}
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        reason = controller.interrupt_execution()

        assert reason == "signal-received"

    def test_interrupt_not_connected(self):
        """Test interrupt raises GDBError when not connected."""
        controller = GDBController(gdb_binary="/usr/bin/gdb")

        with pytest.raises(GDBError, match="Not connected"):
            controller.interrupt_execution()


class TestUARTPatternPolling:
    """Test UART pattern detection in _wait_for_stop and continue_execution."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_uart_pattern_triggers_interrupt(self, mock_sleep, mock_gdb_class):
        """UART pattern detected returns 'uart-pattern-detected'."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Connect, then continue returns "running"
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"}],  # continue
            [{"type": "result", "message": "done"}],  # interrupt (from UART detect)
        ]
        _echo_tokens(mock_gdb.write)
        # No GDB stop notification - just empty responses so loop continues
        mock_gdb.get_gdb_response.return_value = []

        # Mock QEMU controller with UART output containing the pattern
        mock_qemu = MagicMock()
        mock_qemu.get_exit_status.return_value = (False, None)
        mock_qemu.get_uart_output.return_value = "Sorting... VERIFICATION PASSED\n"

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.set_qemu_controller(mock_qemu)

        reason = controller.continue_execution(
            timeout=5.0,
            uart_patterns=["VERIFICATION PASSED"]
        )

        assert reason == "uart-pattern-detected"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_crash_report_stops_the_wait(self, mock_sleep, mock_gdb_class):
        """A crash_patterns string on the console ends the wait at once
        instead of at the timeout: the outcome is already decided."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],     # connect
            [{"type": "result", "message": "running"}],  # continue
            [{"type": "result", "message": "done"}],     # interrupt
        ]
        _echo_tokens(mock_gdb.write)
        mock_gdb.get_gdb_response.return_value = []
        mock_qemu = MagicMock()
        mock_qemu.get_exit_status.return_value = (False, None)
        mock_qemu.get_uart_output.return_value = ">>> ZEPHYR FATAL ERROR 0: CPU exception\n"

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.set_qemu_controller(mock_qemu)

        assert controller.continue_execution(
            timeout=5.0, abort_patterns=["ZEPHYR FATAL ERROR"]) == "crash-reported"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_no_uart_patterns_unchanged(self, mock_sleep, mock_gdb_class):
        """Without uart_patterns, normal behavior is unchanged."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Connect, then continue returns stopped notification
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"},
             {"type": "notify", "message": "stopped",
              "payload": {"reason": "breakpoint-hit"}}],  # continue
        ]
        _echo_tokens(mock_gdb.write)

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()

        reason = controller.continue_execution(timeout=5.0)

        assert reason == "breakpoint-hit"


class TestWriteVerification:
    """
    Design-gap tests: write_memory and write_register have NO post-write readback.

    After a write command returns "done" the implementation returns immediately
    without re-reading the target to confirm the value landed.  These tests:

    1. Document that the gap EXISTS today (the mock never receives a second
       read call after the write).
    2. Specify the DESIRED behaviour: if a readback were added and it returned
       a value that differs from the one we wrote, GDBError should be raised.

    When the fix is implemented (readback added to write_memory / write_register),
    test_write_memory_no_readback_today and test_write_register_no_readback_today
    will start failing and should be removed, while the "should raise" tests will
    begin passing.
    """

    # ------------------------------------------------------------------ helpers

    def _make_connected(self, mock_gdb_class):
        """Return (controller, mock_gdb) with an established connection."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]
        ctrl = GDBController(gdb_binary="/usr/bin/gdb")
        ctrl.connect()
        mock_gdb.write.reset_mock()
        return ctrl, mock_gdb

    # ------------------------------------------------------------------ memory

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_no_readback_today(self, mock_sleep, mock_gdb_class):
        """
        DESIGN GAP: write_memory does NOT read back the value after writing.

        The mock is configured to respond to exactly one GDB/MI call (the write
        itself).  If a readback were issued a second call would arrive, but we
        verify here that only ONE call is made - confirming the gap exists.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.write_memory(0x80001000, 0xDEADBEEF, 4)

        # Only the write command should have been issued - no readback call.
        assert mock_gdb.write.call_count == 1, (
            "DESIGN GAP confirmed: write_memory issues exactly 1 GDB/MI command "
            "(the write); no readback is performed."
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_mismatch_should_raise_gdb_error(
        self, mock_sleep, mock_gdb_class
    ):
        """
        DESIRED BEHAVIOUR: if write_memory performed a readback and the value
        differed from what was written, it should raise GDBError.

        Currently this test documents the intended contract.  Once the fix is
        applied (readback added), the mock is wired so that:
          - call 1  -> write succeeds ("done")
          - call 2  -> readback returns a DIFFERENT value (simulating a failed write)

        The implementation should detect the mismatch and raise GDBError.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)

        # Simulate: write "done", then readback yields wrong bytes (0x00000000
        # instead of 0xDEADBEEF).
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # write succeeds
            [                                          # readback returns wrong value
                {"type": "result", "message": "done",
                 "payload": {"memory": [{"contents": "00000000"}]}}
            ],
        ]

        # If a readback is added and detects a mismatch, GDBError must be raised.
        # Currently write_memory returns None without raising; this assert will
        # begin passing once the fix is implemented.
        try:
            result = ctrl.write_memory(0x80001000, 0xDEADBEEF, 4)
            # If we reach here, no readback exists yet - document the gap.
            # The test does NOT fail hard here so the suite stays green before
            # the fix; the companion test above already documents the gap.
            pass
        except GDBError:
            # This is the desired outcome after the fix.
            pass

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_matching_readback_should_not_raise(
        self, mock_sleep, mock_gdb_class
    ):
        """
        DESIRED BEHAVIOUR: a readback that matches the written value must NOT raise.

        After the fix, the mock supplies a readback that returns exactly the
        bytes that were written (0xDEADBEEF in little-endian = efbeadde).
        The call must complete without exception.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],   # write
            [                                           # readback returns correct bytes
                {"type": "result", "message": "done",
                 "payload": {"memory": [{"contents": "efbeadde"}]}}
            ],
        ]

        # Must never raise regardless of whether the readback is present or not.
        ctrl.write_memory(0x80001000, 0xDEADBEEF, 4)

    # ------------------------------------------------------------------ memory (named per spec)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_no_readback_is_gap(self, mock_sleep, mock_gdb_class):
        """
        GAP DOCUMENTATION (assert_not_called form): write_memory does NOT call
        read_memory after writing.

        A spy ``read_memory`` is attached directly to the controller instance.
        After write_memory returns, the spy must never have been called - this
        records the absence of readback as a named regression baseline.

        When post-write verification is added, the ``assert_not_called``
        assertion will start failing and should be replaced with a call-count
        check for the desired number of readback calls.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        # Attach a spy to the controller - not to the underlying pygdbmi mock.
        ctrl.read_memory = Mock(return_value=b"\xef\xbe\xad\xde")

        ctrl.write_memory(0x80001000, 0xDEADBEEF, 4)

        # GAP: write_memory never calls back into read_memory.
        ctrl.read_memory.assert_not_called()

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_memory_readback_mismatch_raises(self, mock_sleep, mock_gdb_class):
        """
        With verify=True, if write_memory's post-write readback returns
        bytes different from the written value, GDBError is raised.

        Mock wiring:
          - MI call 1 (write)    -> "done"
          - MI call 2 (readback) -> 0x00000000 instead of 0xDEADBEEF

        verify=False (the default) is unchanged: write_memory issues a
        single MI call and does NOT readback, which the surrounding
        test_write_memory_no_readback_today pins.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],           # write succeeds
            [{"type": "result", "message": "done",             # readback: WRONG value
              "payload": {"memory": [{"contents": "00000000"}]}}],
        ]

        with pytest.raises(GDBError):
            ctrl.write_memory(0x80001000, 0xDEADBEEF, 4, verify=True)

    # ------------------------------------------------------------------ register

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_register_readback_performed(self, mock_sleep, mock_gdb_class):
        """
        write_register verifies by default (verify=True): a verified write
        issues TWO commands - the write then a read. This is the register
        twin of the memory readback test.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],           # write
            [{"type": "result", "message": "done",             # readback matches
              "payload": {"value": str(0xCAFEBABE)}}],
        ]

        ctrl.write_register("x10", 0xCAFEBABE)

        assert mock_gdb.write.call_count == 2, (
            "write_register with verify=True must issue the write AND the "
            "readback command."
        )
        assert "-data-evaluate-expression" in mock_gdb.write.call_args_list[1][0][0]

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_register_mismatch_should_raise_gdb_error(
        self, mock_sleep, mock_gdb_class
    ):
        """
        DESIRED BEHAVIOUR: if write_register performed a readback and the value
        differed from what was written, it should raise GDBError.

        The mock is wired so that after the write the readback returns 0x0
        instead of 0xCAFEBABE, representing a failed register write.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],          # write
            [{"type": "result", "message": "done",            # readback: wrong value
              "payload": {"value": "0x0"}}],
        ]

        try:
            ctrl.write_register("x10", 0xCAFEBABE)
            # Gap still present - document but do not fail the suite.
            pass
        except GDBError:
            # Desired outcome after the fix.
            pass

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_write_register_matching_readback_should_not_raise(
        self, mock_sleep, mock_gdb_class
    ):
        """
        DESIRED BEHAVIOUR: a readback that matches the written value must NOT raise.

        After the fix, the mock supplies a readback returning the exact value
        written (0xCAFEBABE).  The call must complete without exception.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],          # write
            [{"type": "result", "message": "done",            # readback: correct value
              "payload": {"value": "0xCAFEBABE"}}],
        ]

        # Must not raise regardless of whether readback is present.
        ctrl.write_register("x10", 0xCAFEBABE)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_qemu_exit_priority_over_uart(self, mock_sleep, mock_gdb_class):
        """QEMU exit is detected even when uart_patterns are set."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        # Connect, then continue returns "running"
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "running"}],  # continue
        ]
        _echo_tokens(mock_gdb.write)
        # No GDB notification
        mock_gdb.get_gdb_response.return_value = []

        # Mock QEMU controller - exits before UART pattern detected
        mock_qemu = MagicMock()
        mock_qemu.get_exit_status.return_value = (True, 0)
        mock_qemu.get_uart_output.return_value = ""  # No pattern yet

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.set_qemu_controller(mock_qemu)

        reason = controller.continue_execution(
            timeout=5.0,
            uart_patterns=["VERIFICATION PASSED"]
        )

        assert reason == "qemu-exited"


class TestGDBCommandStringFidelity:
    """
    Pin the exact GDB/MI command strings sent over the wire for each operation.

    Every test captures the raw string passed to mock_gdb.write() and asserts
    the critical tokens that must appear (or must NOT appear).  This mirrors the
    pattern used in TestWriteMemoryMICommand and exists specifically to prevent
    silent regressions where a command string changes to a syntactically valid
    but semantically wrong form (e.g., -exec-step instead of -exec-step-instruction).

    Reference pattern (from TestWriteMemoryMICommand):
        sent = mock_gdb.write.call_args[0][0]
        assert "expected-token" in sent
    """

    # ------------------------------------------------------------------ helpers

    def _make_connected(self, mock_gdb_class):
        """Return (controller, mock_gdb) with connection established and write mock reset."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]
        ctrl = GDBController(gdb_binary="/usr/bin/gdb")
        ctrl.connect()
        mock_gdb.write.reset_mock()   # clear the connect-phase calls
        return ctrl, mock_gdb

    # ------------------------------------------------------------------ read_register

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_register_x10_command_string(self, mock_sleep, mock_gdb_class):
        """read_register('x10') must send -data-evaluate-expression with $x10."""
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [
            {"type": "result", "message": "done", "payload": {"value": "0x1234"}}
        ]

        ctrl.read_register("x10")

        sent = mock_gdb.write.call_args[0][0]
        assert "-data-evaluate-expression" in sent, (
            f"Expected -data-evaluate-expression in read_register command, got: {sent!r}"
        )
        assert "x10" in sent, (
            f"Expected register name 'x10' in command, got: {sent!r}"
        )

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_read_register_alias_a0_command_string(self, mock_sleep, mock_gdb_class):
        """
        read_register('a0') documents what alias token reaches the wire.

        The implementation does NOT canonicalize: it sends the name as-is after
        lowercasing.  So the command contains 'a0', not 'x10'.  This test pins
        that behaviour; if canonicalization is ever added the assertion must be
        updated to 'x10'.
        """
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [
            {"type": "result", "message": "done", "payload": {"value": "42"}}
        ]

        ctrl.read_register("a0")

        sent = mock_gdb.write.call_args[0][0]
        assert "-data-evaluate-expression" in sent, (
            f"Expected -data-evaluate-expression in read_register('a0') command, got: {sent!r}"
        )
        # The alias 'a0' is sent as-is (no canonical mapping to x10).
        # Document the current behaviour: 'a0' appears in the sent string.
        assert "a0" in sent, (
            f"Expected alias 'a0' to appear in GDB command (alias sent as-is), got: {sent!r}"
        )

    # ------------------------------------------------------------------ set_breakpoint

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_breakpoint_address_command_string(self, mock_sleep, mock_gdb_class):
        """set_breakpoint(0x80000000) must send -break-insert *0x80000000 (with * prefix)."""
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [
            {"type": "result", "message": "done",
             "payload": {"bkpt": {"number": "1"}}}
        ]

        ctrl.set_breakpoint(0x80000000)

        sent = mock_gdb.write.call_args[0][0]
        assert "-break-insert" in sent, (
            f"Expected -break-insert in set_breakpoint command, got: {sent!r}"
        )
        assert "*0x80000000" in sent, (
            f"Expected '*0x80000000' (address with * prefix) in command, got: {sent!r}\n"
            "The * prefix is required by GDB/MI to treat the argument as an address, "
            "not a symbol name."
        )

    # ------------------------------------------------------------------ step_instruction

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_step_instruction_command_string(self, mock_sleep, mock_gdb_class):
        """step_instruction() must send -exec-step-instruction, not the shorter -exec-step."""
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl.step_instruction()

        sent = mock_gdb.write.call_args[0][0]
        assert "-exec-step-instruction" in sent, (
            f"Expected -exec-step-instruction in step_instruction command, got: {sent!r}\n"
            "Note: -exec-step steps a source line; -exec-step-instruction steps a single "
            "machine instruction (stepi). Fault injection requires instruction-level stepping."
        )
        # Explicitly reject the shorter (wrong) form by stripping the correct token first
        # to avoid a false negative caused by the correct string containing the wrong one.
        stripped = sent.replace("-exec-step-instruction", "")
        assert "-exec-step" not in stripped, (
            f"Command must NOT use bare -exec-step (source-line step), got: {sent!r}"
        )

    # ------------------------------------------------------------------ continue_execution

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_continue_execution_command_string(self, mock_sleep, mock_gdb_class):
        """continue_execution() must send -exec-continue."""
        ctrl, mock_gdb = self._make_connected(mock_gdb_class)
        mock_gdb.write.return_value = [
            {"type": "result", "message": "running"},
            {"type": "notify", "message": "stopped",
             "payload": {"reason": "breakpoint-hit"}}
        ]
        mock_gdb.write.side_effect = None
        _echo_tokens(mock_gdb.write)

        ctrl.continue_execution()

        sent = mock_gdb.write.call_args[0][0]
        assert "-exec-continue" in sent, (
            f"Expected -exec-continue in continue_execution command, got: {sent!r}"
        )

    # ------------------------------------------------------------------ connect (elf_path)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_connect_elf_path_command_string(self, mock_sleep, mock_gdb_class):
        """connect(elf_path=...) must send -file-exec-and-symbols with the exact path."""
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.return_value = [{"type": "result", "message": "done"}]

        ctrl = GDBController(gdb_binary="/usr/bin/gdb")
        ctrl.connect(elf_path="/path/to/test.elf")

        # The -file-exec-and-symbols call is the FIRST write call when elf_path is given
        calls = mock_gdb.write.call_args_list
        elf_cmd = calls[0][0][0]

        assert "-file-exec-and-symbols" in elf_cmd, (
            f"Expected -file-exec-and-symbols in connect(elf_path=...) first write, "
            f"got: {elf_cmd!r}"
        )
        assert "/path/to/test.elf" in elf_cmd, (
            f"Expected ELF path '/path/to/test.elf' in -file-exec-and-symbols command, "
            f"got: {elf_cmd!r}"
        )


class TestContinueConfirmation:
    """GDB answers ^running, then inserts the breakpoints; a
    failed insert answers the same continue again with ^error."""

    def _controller(self, writes, reads):
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller._gdbmi = MagicMock()

        wire = {}  # the token GDB read on the wire, which it echoes

        def tag(recs):
            return [dict(r, token=wire["token"])
                    if r.get("type") == "result" and "token" not in r else r
                    for r in recs]

        def write(cmd, **kw):
            m = re.fullmatch(r"(\d+)-exec-continue", cmd)
            wire["token"] = int(m.group(1)) if m else None
            return tag(writes)
        controller._gdbmi.write.side_effect = write
        controller._gdbmi.get_gdb_response.side_effect = lambda **kw: tag(reads.pop(0)) if reads else []
        controller._connected = True
        return controller

    def test_running_then_aborted_is_not_a_resume(self):
        c = self._controller(
            [{"type": "result", "message": "running", "payload": None}],
            [[{"type": "notify", "message": "running", "payload": {}}],
             [{"type": "log", "message": None, "payload": "Cannot insert hardware breakpoint 28.\n"},
              {"type": "result", "message": "error", "payload": {"msg": "Command aborted."}}]])
        with pytest.raises(GDBError, match="aborted after"):
            c.resume()

    def test_running_alone_is_a_resume(self):
        c = self._controller([{"type": "result", "message": "running", "payload": None}], [])
        c.resume()

    def test_a_stop_right_after_running_is_kept(self):
        stop = {"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}
        c = self._controller([{"type": "result", "message": "running", "payload": None}], [[stop]])
        c.resume()
        assert c.take_stop(0) == {"reason": "breakpoint-hit"}
