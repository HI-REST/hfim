# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Unit tests for GDB hardware watchpoints.

Mirrors the mock style of TestGDBControllerBreakpoints in
test_gdb_controller.py: mock_gdb.write.side_effect supplies one scripted
response per expected -break-watch/-break-delete call.
"""

import pytest
from unittest.mock import MagicMock, patch

from fim.core.gdb_controller import GDBController, GDBError


class TestSetWatchpoint:
    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_watchpoint_write_mode(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"wpt": {"number": "5"}}}],  # watchpoint
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        wp_num = controller.set_watchpoint(0x80001000, 4, mode="w")

        assert wp_num == 5
        cmd = mock_gdb.write.call_args_list[1][0][0]
        assert "-break-watch" in cmd
        assert "-r " not in cmd
        assert "-a " not in cmd
        assert "0x80001000" in cmd

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_watchpoint_read_mode(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"hw-rwpt": {"number": "6"}}}],  # read watchpoint
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        wp_num = controller.set_watchpoint(0x80002000, 8, mode="r")

        assert wp_num == 6
        cmd = mock_gdb.write.call_args_list[1][0][0]
        assert "-break-watch -r " in cmd

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_watchpoint_access_mode(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done",
              "payload": {"hw-awpt": {"number": "7"}}}],  # access watchpoint
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        wp_num = controller.set_watchpoint(0x80003000, 1, mode="a")

        assert wp_num == 7
        cmd = mock_gdb.write.call_args_list[1][0][0]
        assert "-break-watch -a " in cmd

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_watchpoint_invalid_mode_raises(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
        ]
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        with pytest.raises(GDBError):
            controller.set_watchpoint(0x80000000, 4, mode="x")

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_watchpoint_zero_size_raises(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
        ]
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        with pytest.raises(GDBError):
            controller.set_watchpoint(0x80000000, 0)

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_set_watchpoint_command_failure_raises(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "error",
              "payload": {"msg": "watchpoints not supported"}}],  # failure
        ]
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        with pytest.raises(GDBError):
            controller.set_watchpoint(0x80000000, 4)


class TestDeleteWatchpoint:
    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_delete_watchpoint(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "done"}],  # delete
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        controller.delete_watchpoint(5)

        calls = mock_gdb.write.call_args_list
        assert "-break-delete 5" in calls[1][0][0]

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_delete_watchpoint_failure_raises(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
            [{"type": "result", "message": "error"}],  # delete fails
        ]
        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        with pytest.raises(GDBError):
            controller.delete_watchpoint(5)


class TestWatchpointStopReason:
    """_wait_for_stop already returns payload['reason'] verbatim (see
    gdb_controller.py's `notify`/`stopped` handling) - this test proves
    that existing, unmodified code correctly surfaces a watchpoint-specific
    reason string without any extra plumbing."""

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_wait_for_stop_surfaces_watchpoint_trigger(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
        ]
        mock_gdb.get_gdb_response.return_value = [
            {"type": "notify", "message": "stopped",
             "payload": {"reason": "watchpoint-trigger"}},
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        reason = controller._wait_for_stop(timeout=1.0)

        assert reason == "watchpoint-trigger"

    @patch('fim.core.gdb_controller.GdbController')
    @patch('fim.core.gdb_controller.time.sleep')
    def test_wait_for_stop_distinguishes_from_breakpoint_hit(self, mock_sleep, mock_gdb_class):
        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb
        mock_gdb.write.side_effect = [
            [{"type": "result", "message": "done"}],  # connect
        ]
        mock_gdb.get_gdb_response.return_value = [
            {"type": "notify", "message": "stopped",
             "payload": {"reason": "breakpoint-hit"}},
        ]

        controller = GDBController(gdb_binary="/usr/bin/gdb")
        controller.connect()
        reason = controller._wait_for_stop(timeout=1.0)

        assert reason == "breakpoint-hit"
        assert reason != "watchpoint-trigger"
