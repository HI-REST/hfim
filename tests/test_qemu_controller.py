# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for QEMU Controller.

These tests verify the QEMUController's ability to manage QEMU processes,
establish QMP connections, and perform snapshot operations.
"""

import io
import os
import tempfile
import time
import pytest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch, MagicMock, call
import socket
import subprocess

from fim.core.qemu_controller import QEMUController, QMPError


@pytest.fixture
def mock_popen(monkeypatch):
    # The controller's reader threads must reach EOF even if a test only
    # starts the process. A mock readline() otherwise produces data forever.
    process = MagicMock(stdout=io.BytesIO(), stderr=io.BytesIO())
    popen = MagicMock(return_value=process)
    # Other threads, including pytest's memory watchdog, use real subprocesses.
    local_subprocess = SimpleNamespace(**vars(subprocess))
    local_subprocess.Popen = popen
    monkeypatch.setattr("fim.core.qemu_controller.subprocess", local_subprocess)
    return popen


class TestQEMUControllerInit:
    """Test QEMUController initialization and validation."""

    def test_init_with_valid_paths(self, tmp_path):
        """Test initialization with valid file paths."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu-system-riscv64"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
            gdb_port=1234,
            qmp_port=4444,
        )

        assert controller.elf_path == str(elf_file.absolute())
        assert controller.qemu_binary == str(qemu_binary.absolute())
        assert controller.gdb_port == 1234
        assert controller.qmp_port == 4444
        assert controller.machine == "virt"
        assert controller.cpu is None
        assert controller.memory == "256M"

    def test_init_with_missing_elf(self, tmp_path):
        """Test initialization fails with missing ELF file."""
        qemu_binary = tmp_path / "qemu-system-riscv64"
        qemu_binary.touch()

        with pytest.raises(FileNotFoundError, match="ELF file not found"):
            QEMUController(
                elf_path="/nonexistent/file.elf",
                qemu_binary=str(qemu_binary),
            )

    def test_init_with_missing_qemu_binary(self, tmp_path):
        """Test initialization fails with missing QEMU binary."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()

        with pytest.raises(FileNotFoundError, match="QEMU binary not found"):
            QEMUController(
                elf_path=str(elf_file),
                qemu_binary="/nonexistent/qemu",
            )

    def test_init_with_invalid_gdb_port(self, tmp_path):
        """Test initialization fails with invalid GDB port."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        with pytest.raises(ValueError, match="Invalid GDB port"):
            QEMUController(
                elf_path=str(elf_file),
                qemu_binary=str(qemu_binary),
                gdb_port=100,  # Too low
            )

        with pytest.raises(ValueError, match="Invalid GDB port"):
            QEMUController(
                elf_path=str(elf_file),
                qemu_binary=str(qemu_binary),
                gdb_port=70000,  # Too high
            )

    def test_init_with_same_ports(self, tmp_path):
        """Test initialization fails when GDB and QMP ports are the same."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        with pytest.raises(ValueError, match="GDB and QMP ports must be different"):
            QEMUController(
                elf_path=str(elf_file),
                qemu_binary=str(qemu_binary),
                gdb_port=1234,
                qmp_port=1234,
            )

    def test_init_with_custom_parameters(self, tmp_path):
        """Test initialization with custom machine and CPU parameters."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
            machine="custom",
            cpu="rv64",
            memory="512M",
        )

        assert controller.machine == "custom"
        assert controller.cpu == "rv64"
        assert controller.memory == "512M"


class TestQEMUControllerStartStop:
    """Test QEMU process lifecycle management."""

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_start_success(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test successful QEMU process start."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        # Mock process
        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None  # Process running

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        controller.start()

        # Verify QEMU was started with correct arguments
        mock_popen.assert_called_once()
        call_args = mock_popen.call_args
        cmd = call_args[0][0]

        assert str(qemu_binary.absolute()) in cmd
        assert "-machine" in cmd
        assert "virt" in cmd
        # No CPU given: QEMU boots the machine's own default CPU.
        assert "-cpu" not in cmd
        assert "-S" in cmd
        assert "-gdb" in cmd
        assert "tcp:127.0.0.1:1234" in cmd
        assert "-qmp" in cmd

        # Verify QMP connection was attempted
        mock_connect_qmp.assert_called_once()

    def test_start_process_crash(self, mock_popen, tmp_path):
        """Test handling of immediate QEMU process crash."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        # Mock process that exits immediately
        mock_process = mock_popen.return_value
        mock_process.poll.return_value = 1  # Exit code
        mock_process.returncode = 1
        mock_process.communicate.return_value = ("stdout", "stderr")

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        with pytest.raises(RuntimeError, match="QEMU process exited immediately"):
            controller.start()

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_start_already_running(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test that starting already-running QEMU raises error."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        controller.start()

        with pytest.raises(RuntimeError, match="QEMU is already running"):
            controller.start()

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_stop_graceful(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test graceful QEMU process stop."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        controller.start()
        controller.stop()

        # Verify process was terminated
        mock_process.terminate.assert_called_once()
        mock_process.wait.assert_called()

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_stop_force_kill(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test force kill when graceful termination times out."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None
        # First wait() times out, second wait() succeeds
        mock_process.wait.side_effect = [subprocess.TimeoutExpired("cmd", 3.0), None]

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        controller.start()
        controller.stop()

        # Verify process was terminated, then killed
        mock_process.terminate.assert_called_once()
        mock_process.kill.assert_called_once()

    def test_is_running(self, tmp_path):
        """Test is_running() status check."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        # Not started
        assert not controller.is_running()


class TestQEMUControllerQMP:
    """Test QMP protocol operations."""

    @patch('select.select')
    def test_qmp_receive_valid_json(self, mock_select, tmp_path):
        """Test receiving valid QMP JSON response."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        # Mock socket with integer fileno for select compatibility
        mock_socket = MagicMock()
        mock_socket.fileno.return_value = 5
        mock_socket.recv.return_value = b'{"return": {}}\n'
        controller._qmp_socket = mock_socket

        # Make select.select return the socket as ready
        mock_select.return_value = ([mock_socket], [], [])

        response = controller._qmp_receive()

        assert response == {"return": {}}

    def test_qmp_receive_no_socket(self, tmp_path):
        """Test _qmp_receive() fails when socket not connected."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        with pytest.raises(QMPError, match="QMP socket not connected"):
            controller._qmp_receive()

    def test_qmp_command_success(self, tmp_path):
        """Test successful QMP command execution."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        # Mock socket and receive
        mock_socket = MagicMock()
        controller._qmp_socket = mock_socket
        controller._qmp_receive = MagicMock(return_value={"return": {}})

        result = controller._qmp_command("test_command", {"arg": "value"})

        assert result == {"return": {}}
        # Verify command was sent
        mock_socket.sendall.assert_called_once()
        sent_data = mock_socket.sendall.call_args[0][0].decode('utf-8')
        assert "test_command" in sent_data
        assert "arg" in sent_data

    def test_qmp_command_error_response(self, tmp_path):
        """Test QMP command with error response."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        # Mock socket and receive with error
        mock_socket = MagicMock()
        controller._qmp_socket = mock_socket
        controller._qmp_receive = MagicMock(return_value={
            "error": {"desc": "Command failed"}
        })

        with pytest.raises(QMPError, match="Command failed"):
            controller._qmp_command("failing_command")


class TestQEMUControllerSnapshots:
    """Test snapshot (savevm/loadvm) operations."""

    def test_savevm_success(self, tmp_path):
        """Test successful snapshot creation."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        # Mock QMP command
        controller._qmp_socket = MagicMock()
        controller._qmp_command = MagicMock(return_value={"return": ""})

        controller.savevm("checkpoint1")

        # Verify human-monitor-command was called with savevm
        controller._qmp_command.assert_called_once()
        call_args = controller._qmp_command.call_args
        # call_args is (args, kwargs)
        assert call_args[0][0] == "human-monitor-command"
        assert "command-line" in call_args[0][1]
        assert "savevm checkpoint1" in call_args[0][1]["command-line"]

    def test_savevm_invalid_name(self, tmp_path):
        """Test savevm with invalid snapshot name."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        with pytest.raises(ValueError, match="Snapshot name must be a non-empty string"):
            controller.savevm("")

        with pytest.raises(ValueError, match="Snapshot name must be a non-empty string"):
            controller.savevm(None)

    def test_loadvm_success(self, tmp_path):
        """Test successful snapshot restoration."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        # Mock QMP command
        controller._qmp_socket = MagicMock()
        controller._qmp_command = MagicMock(return_value={"return": ""})

        controller.loadvm("checkpoint1")

        # Verify human-monitor-command was called with loadvm
        controller._qmp_command.assert_called_once()
        call_args = controller._qmp_command.call_args
        # call_args is (args, kwargs)
        assert call_args[0][0] == "human-monitor-command"
        assert "command-line" in call_args[0][1]
        assert "loadvm checkpoint1" in call_args[0][1]["command-line"]

    def test_loadvm_invalid_name(self, tmp_path):
        """Test loadvm with invalid snapshot name."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        with pytest.raises(ValueError, match="Snapshot name must be a non-empty string"):
            controller.loadvm("")


class TestQEMUControllerContextManager:
    """Test context manager functionality."""

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_context_manager(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test using QEMUController as context manager."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None

        with QEMUController(str(elf_file), str(qemu_binary)) as controller:
            assert controller.is_running()

        # Verify cleanup happened
        mock_process.terminate.assert_called_once()


class TestQEMUControllerUART:
    """Test UART output capture."""

    def test_get_uart_output_no_process(self, tmp_path):
        """Test get_uart_output() with no running process."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        output = controller.get_uart_output()
        assert output == ""


class TestQEMUControllerRepr:
    """Test string representation."""

    def test_repr_stopped(self, tmp_path):
        """Test __repr__ for stopped controller."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

        repr_str = repr(controller)
        assert "QEMUController" in repr_str
        assert "test.elf" in repr_str
        assert "stopped" in repr_str


class TestQEMUControllerPlugin:
    """Test QEMU plugin integration (icount_breakpoint)."""

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_plugin_path_added_to_command(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test that plugin_path is added to QEMU command line."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()
        plugin_file = tmp_path / "test_plugin.so"
        plugin_file.touch()

        # Mock process
        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
            plugin_path=str(plugin_file),
        )

        controller.start()

        # Verify plugin was added to command line
        call_args = mock_popen.call_args
        cmd = call_args[0][0]

        assert "-plugin" in cmd
        plugin_idx = cmd.index("-plugin")
        assert str(plugin_file) in cmd[plugin_idx + 1]

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_plugin_with_args_added_to_command(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test that plugin_path with plugin_args is correctly formatted."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()
        plugin_file = tmp_path / "icount_breakpoint.so"
        plugin_file.touch()

        # Mock process
        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None

        plugin_args = "output=/tmp/icount.json,fim_init_addr=0x80000608"

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
            plugin_path=str(plugin_file),
            plugin_args=plugin_args,
        )

        controller.start()

        # Verify plugin and args are combined correctly
        call_args = mock_popen.call_args
        cmd = call_args[0][0]

        assert "-plugin" in cmd
        plugin_idx = cmd.index("-plugin")
        plugin_spec = cmd[plugin_idx + 1]

        # Should be "path,args"
        assert str(plugin_file) in plugin_spec
        assert plugin_args in plugin_spec
        assert "," in plugin_spec  # Comma separates path and args

    @patch('fim.core.qemu_controller.QEMUController._connect_qmp')
    def test_no_plugin_when_not_configured(self, mock_connect_qmp, mock_popen, tmp_path):
        """Test that -plugin flag is not added when plugin_path is None."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()

        # Mock process
        mock_process = mock_popen.return_value
        mock_process.poll.return_value = None

        controller = QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
            plugin_path=None,
        )

        controller.start()

        # Verify -plugin is NOT in command line
        call_args = mock_popen.call_args
        cmd = call_args[0][0]

        assert "-plugin" not in cmd


class TestQMPCommandVerification:
    """
    Pin that pause_vm() and resume_vm() send the correct QMP JSON payloads.

    Bug: the methods call _qmp_command("stop") / _qmp_command("cont") but
    there are no existing tests that capture the raw bytes sent to the socket
    and assert the correct command names are present.  These tests do that.

    Additionally, savevm()/loadvm() silently succeed when the QMP response is
    missing the "return" key (e.g. {"status": "ok"}).  The 'if "return" in
    result:' guard means the response body is never inspected, so no error is
    raised.  These tests document that gap and mark it xfail.
    """

    # ------------------------------------------------------------------ helpers

    def _make_controller(self, tmp_path):
        """Return a QEMUController with real files but no running process."""
        elf_file = tmp_path / "test.elf"
        elf_file.touch()
        qemu_binary = tmp_path / "qemu"
        qemu_binary.touch()
        return QEMUController(
            elf_path=str(elf_file),
            qemu_binary=str(qemu_binary),
        )

    # ------------------------------------------------------------------ pause_vm / resume_vm

    def test_pause_vm_sends_stop_command(self, tmp_path):
        """
        pause_vm() must send a QMP command whose execute field is 'stop'.

        Captures raw bytes sent to the QMP socket and asserts the serialised
        JSON contains the string '"stop"', confirming the correct command name
        is on the wire.
        """
        controller = self._make_controller(tmp_path)

        sent_payloads = []

        mock_socket = MagicMock()

        def capture_sendall(data):
            sent_payloads.append(data.decode("utf-8") if isinstance(data, bytes) else data)

        mock_socket.sendall.side_effect = capture_sendall
        controller._qmp_socket = mock_socket
        controller._qmp_receive = MagicMock(return_value={"return": {}})

        controller.pause_vm()

        assert len(sent_payloads) >= 1, "pause_vm() did not send any data to the QMP socket"
        combined = " ".join(sent_payloads)
        assert '"stop"' in combined or "'stop'" in combined or "stop" in combined, (
            f"Expected QMP command 'stop' in sent data, got: {combined!r}"
        )
        # More precise: the execute field must be "stop"
        import json
        for payload in sent_payloads:
            try:
                obj = json.loads(payload.strip())
                if obj.get("execute") == "stop":
                    return  # Found it - test passes
            except (json.JSONDecodeError, AttributeError):
                continue
        pytest.fail(
            f"No QMP message with execute='stop' found in sent payloads: {sent_payloads!r}"
        )

    def test_resume_vm_sends_cont_command(self, tmp_path):
        """
        resume_vm() must send a QMP command whose execute field is 'cont'.

        Mirrors test_pause_vm_sends_stop_command for the resume path.
        """
        controller = self._make_controller(tmp_path)

        sent_payloads = []

        mock_socket = MagicMock()

        def capture_sendall(data):
            sent_payloads.append(data.decode("utf-8") if isinstance(data, bytes) else data)

        mock_socket.sendall.side_effect = capture_sendall
        controller._qmp_socket = mock_socket
        controller._qmp_receive = MagicMock(return_value={"return": {}})

        controller.resume_vm()

        assert len(sent_payloads) >= 1, "resume_vm() did not send any data to the QMP socket"

        import json
        for payload in sent_payloads:
            try:
                obj = json.loads(payload.strip())
                if obj.get("execute") == "cont":
                    return  # Found it - test passes
            except (json.JSONDecodeError, AttributeError):
                continue
        pytest.fail(
            f"No QMP message with execute='cont' found in sent payloads: {sent_payloads!r}"
        )

    def test_pause_vm_does_not_send_cont(self, tmp_path):
        """pause_vm() must not accidentally send 'cont' instead of 'stop'."""
        controller = self._make_controller(tmp_path)
        sent_payloads = []

        mock_socket = MagicMock()

        def capture_sendall(data):
            sent_payloads.append(data.decode("utf-8") if isinstance(data, bytes) else data)

        mock_socket.sendall.side_effect = capture_sendall
        controller._qmp_socket = mock_socket
        controller._qmp_receive = MagicMock(return_value={"return": {}})

        controller.pause_vm()

        import json
        for payload in sent_payloads:
            try:
                obj = json.loads(payload.strip())
                assert obj.get("execute") != "cont", (
                    f"pause_vm() sent 'cont' instead of 'stop': {payload!r}"
                )
            except (json.JSONDecodeError, AttributeError):
                continue

    # ------------------------------------------------------------------ savevm / loadvm missing "return" key

    def test_savevm_raises_on_missing_return_key(self, tmp_path):
        """
        savevm() must raise QMPError when the QMP response has no 'return' key.

        The current implementation guards with 'if \"return\" in result:' which
        means a response like {'status': 'ok'} passes silently.  A missing
        'return' key is unexpected and should be treated as an error.
        """
        controller = self._make_controller(tmp_path)
        controller._qmp_socket = MagicMock()
        # QMP returns something without a "return" key
        controller._qmp_command = MagicMock(return_value={"status": "ok"})

        with pytest.raises(QMPError, match="savevm"):
            controller.savevm("checkpoint1")

    def test_loadvm_raises_on_missing_return_key(self, tmp_path):
        """
        loadvm() must raise QMPError when the QMP response has no 'return' key.

        Mirrors test_savevm_raises_on_missing_return_key for the restore path.
        """
        controller = self._make_controller(tmp_path)
        controller._qmp_socket = MagicMock()
        controller._qmp_command = MagicMock(return_value={"status": "ok"})

        with pytest.raises(QMPError, match="loadvm"):
            controller.loadvm("checkpoint1")

    def test_savevm_succeeds_with_valid_return_key(self, tmp_path):
        """
        Sanity-check: savevm() must NOT raise when QMP returns {"return": ""}.

        This is the normal success path and must remain unaffected.
        """
        controller = self._make_controller(tmp_path)
        controller._qmp_socket = MagicMock()
        controller._qmp_command = MagicMock(return_value={"return": ""})

        controller.savevm("checkpoint1")  # Must not raise

    def test_loadvm_succeeds_with_valid_return_key(self, tmp_path):
        """
        Sanity-check: loadvm() must NOT raise when QMP returns {"return": ""}.

        This is the normal success path and must remain unaffected.
        """
        controller = self._make_controller(tmp_path)
        controller._qmp_socket = MagicMock()
        controller._qmp_command = MagicMock(return_value={"return": ""})

        controller.loadvm("checkpoint1")  # Must not raise
