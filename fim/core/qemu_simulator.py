# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
QEMUSimulatorController - wraps QEMUController + GDBController + CheckpointManager
behind the SimulatorController interface.

This is a pure refactor: no behavior changes. Existing QEMU campaign logic
can use this controller interchangeably with the raw QEMUController/GDB pair.
"""

import os
import time
from typing import Dict, List, Optional, Tuple

from fim.core.simulator_controller import SimulatorController, GoldenResult, InjectionRun
from fim.core.qemu_controller import QEMUController
from fim.core.gdb_controller import MACHINE_GONE_REASONS, GDBController, GDBError
from fim.core.checkpoint import CheckpointManager
from fim.utils.logger import get_logger

logger = get_logger("fim.core.qemu_simulator")


class QEMUSimulatorController(SimulatorController):
    """SimulatorController implementation backed by QEMU + GDB.

    Wraps QEMUController, GDBController, and CheckpointManager so that
    campaign logic can use the SimulatorController ABC without knowing
    which backend is active.
    """

    # The icount plugin cuts the run at the budget. It is loaded only with
    # injection_mode: icount, which the configuration check requires.
    enforces_instruction_budget = True

    # Default timeout for continue_and_wait (seconds)
    DEFAULT_TIMEOUT = 60.0

    def __init__(self) -> None:
        self._qemu: Optional[QEMUController] = None
        self._gdb: Optional[GDBController] = None
        self._checkpoint_mgr: Optional[CheckpointManager] = None
        self._session = None

    # -- SimulatorController interface ----------------------------------------

    def setup(self, config: Dict) -> None:
        """Initialize QEMU, GDB, and CheckpointManager from *config*.

        Expected config keys:
            elf_path (str):          Path to the benchmark ELF binary.
            qemu_binary (str):       Path to qemu-system-riscv64.
            gdb_binary (str):        Path to GDB executable.
            gdb_port (int):          TCP port for GDB server (default 1234).
            qmp_port (int):          TCP port for QMP socket (default 4444).
            machine (str):           QEMU machine type (default "virt").
            cpu (str):               QEMU CPU model (default "c906fdv").
            memory (str):            RAM size (default "256M").
            working_dir (str):       QEMU working directory.
            snapshot_file (str):     Path to qcow2 for snapshots.
            snapshot_mode (bool):    If True, open qcow2 read-only.
            plugin_path (str):       Path to TCG plugin .so.
            plugin_args (str):       Plugin argument string.
            serial_pty (bool):       Use PTY for UART.
            benchmark_name (str):    Benchmark name for checkpoint directory.
            checkpoint_base_dir (str): Base dir for checkpoints (default "golden").
            arch (str):              Architecture for GDB register set (default "riscv64").
        """
        from fim.core.qemu_launch import qemu_session
        s = self._session = qemu_session(config)

        elf_path = s.elf_path
        qemu_binary = s.qemu_binary
        gdb_binary = s.gdb_binary

        gdb_port = s.gdb_port
        qmp_port = s.qmp_port

        # Create QEMUController
        self._qemu = QEMUController(
            elf_path=elf_path,
            qemu_binary=qemu_binary,
            gdb_port=gdb_port,
            qmp_port=qmp_port,
            machine=s.machine,
            cpu=s.cpu,
            memory=s.memory,
            working_dir=s.working_dir,
            snapshot_file=s.snapshot_file,
            snapshot_mode=s.snapshot_mode,
            plugin_path=s.plugin_path,
            plugin_args=s.plugin_args,
            serial_pty=s.serial_pty,
        )
        self._qemu.start()
        logger.info("QEMU started")

        # Create GDBController and connect
        arch = s.arch
        self._gdb = GDBController(
            gdb_binary=gdb_binary,
            host="127.0.0.1",
            port=gdb_port,
            arch=arch,
        )
        try:
            self._gdb.connect(elf_path=elf_path)
        except Exception:
            # QEMU is already running; a failed attach must not leave it
            # behind (each leak holds a port and counts against nproc).
            try:
                self._qemu.stop()
            finally:
                self._qemu = None
            raise
        self._gdb.set_qemu_controller(self._qemu)
        logger.info("GDB connected")

        # Create CheckpointManager (optional - requires benchmark_name)
        benchmark_name = s.benchmark_name
        if benchmark_name:
            checkpoint_base = s.checkpoint_base_dir
            self._checkpoint_mgr = CheckpointManager(
                qemu=self._qemu,
                benchmark_name=benchmark_name,
                base_dir=checkpoint_base,
            )
            logger.info("CheckpointManager initialised")

    def run_golden(
        self,
        benchmark_elf: str,
        timeout: int,
        checkpoint_locations: List[str],
    ) -> GoldenResult:
        """Delegate to the existing GoldenRunner.

        The GoldenRunner already orchestrates QEMU + GDB + CheckpointManager
        for golden runs. This method creates a GoldenRunner configured with
        the same paths/ports and returns a GoldenResult.
        """
        from fim.scripts.run_golden import GoldenRunner

        s = self._session
        runner = GoldenRunner(
            benchmark=s.benchmark_name or "unknown",
            elf_path=benchmark_elf,
            output_dir=s.checkpoint_base_dir,
            qemu_binary=s.qemu_binary,
            gdb_binary=s.gdb_binary,
            gdb_port=s.gdb_port,
            qmp_port=s.qmp_port,
            timeout=timeout,
            checkpoint_locations=checkpoint_locations,
        )

        # GoldenRunner manages its own QEMU/GDB lifecycle, so tear down
        # the instances created in setup() first to free ports.
        self.cleanup()

        summary = runner.run()

        # Re-establish controllers for subsequent injection calls
        # (caller is expected to call setup() again if they need the
        # controllers, or use a fresh config with snapshot_mode=True).

        checkpoint_dir = str(
            runner.golden_dir / "checkpoints"
        )

        # QEMU's icount plugin doesn't surface a separate
        # kernel-exit count distinct from total instruction count. Set
        # fim_exit_icount = total_instructions so the field is populated
        # honestly (same value, no probe-fired distinction) rather than
        # left None (which would falsely suggest the workload didn't
        # exit through fim_exit).
        total_insts = summary.get("instruction_count", 0)
        return GoldenResult(
            output=runner.qemu.get_uart_output() if runner.qemu else "",
            total_instructions=total_insts,
            fim_init_icount=runner.fim_init_icount,
            checkpoint_dir=checkpoint_dir,
            trace=runner.trace if runner.trace else {},
            observable_state=None,
            fim_exit_icount=total_insts if total_insts > 0 else None,
        )

    def restore_checkpoint(self, checkpoint_name: str) -> None:
        """Restore a QEMU snapshot and reconnect GDB."""
        if self._checkpoint_mgr is None:
            raise RuntimeError("CheckpointManager not initialised (missing benchmark_name in config)")
        if self._gdb is None:
            raise RuntimeError("GDB not initialised")

        self._checkpoint_mgr.restore_checkpoint(checkpoint_name)

        # After loadvm, GDB's register cache is stale.
        # Disconnect without detaching (keeps CPU stopped) then reconnect.
        self._gdb.disconnect_without_detach()
        time.sleep(0.2)
        self._gdb.connect(elf_path=self._session.elf_path)
        self._gdb.set_qemu_controller(self._qemu)
        logger.info("Checkpoint restored and GDB reconnected")

    def inject_register_fault(
        self, reg_name: str, faulty_value: int,
        instruction_count: int = 0,
    ) -> Tuple[int, int]:
        """Read original value, write faulty value, return both."""
        if self._gdb is None:
            raise RuntimeError("GDB not initialised")

        original = self._gdb.read_register(reg_name)
        self._gdb.write_register(reg_name, faulty_value)
        return (original, faulty_value)

    def inject_memory_fault(
        self, address: int, faulty_value: int, size: int
    ) -> Tuple[int, int]:
        """Read original memory, write faulty value, return both."""
        if self._gdb is None:
            raise RuntimeError("GDB not initialised")

        original_bytes = self._gdb.read_memory(address, size)
        original_value = int.from_bytes(original_bytes, byteorder="little")
        self._gdb.write_memory(address, faulty_value, size)
        return (original_value, faulty_value)

    # inject_cache_fault - inherited default raises NotImplementedError

    # As in BaseCampaign: the wait for the exit status of a machine that is
    # gone, and for a stop nobody asked for to turn out to be a shutdown.
    EXIT_WAIT_S = 15.0
    UNASKED_STOP_EXIT_WAIT_S = 1.0

    def _await_exit(self, wait_s: float) -> Tuple[bool, Optional[int]]:
        """QEMU's (exited, exit code), polled for up to wait_s."""
        deadline = time.monotonic() + wait_s
        while True:
            exited, exit_code = self._qemu.get_exit_status()
            if exited or time.monotonic() >= deadline:
                return exited, exit_code
            time.sleep(0.05)

    def continue_and_wait(self, timeout: float) -> InjectionRun:
        """Continue execution, wait for completion, capture output."""
        if self._gdb is None or self._qemu is None:
            raise RuntimeError("Controllers not initialised")

        start = time.time()
        error_msg: Optional[str] = None
        timed_out = False
        crashed = False
        exit_code: Optional[int] = None

        try:
            stop_reason = self._gdb.continue_execution(timeout=timeout)
        except GDBError as exc:
            stop_reason = "error"
            error_msg = str(exc)

        elapsed = time.time() - start

        if stop_reason == "error":
            timed_out = "timeout" in (error_msg or "").lower()
        elif stop_reason in MACHINE_GONE_REASONS:
            # Under docker the watched process is the client, which exits
            # about a second after QEMU.
            exited, exit_code = self._await_exit(self.EXIT_WAIT_S)
            if not exited:
                exit_code = None
                if (stop_reason == "target-disconnected"
                        or self._gdb.target_was_lost() is True):
                    error_msg = (f"infrastructure failure: the debugger lost the target ({stop_reason}) "
                                 f"and QEMU gave no exit status")
                else:
                    error_msg = (f"infrastructure failure: the program ended "
                                 f"({stop_reason}) but QEMU gave no exit status "
                                 f"within {self.EXIT_WAIT_S:g} s")
        else:
            # This controller arms no breakpoint and passes no console
            # pattern, so a stop with the machine still there is not an end.
            where = self._gdb.describe_stop()
            exited, exit_code = self._await_exit(self.UNASKED_STOP_EXIT_WAIT_S)
            if not exited:
                exit_code = None
                error_msg = (f"infrastructure failure: the machine stopped for a "
                             f"reason nobody asked for ({stop_reason}, {where}); "
                             f"the program did not end")

        # One crash rule for every backend (classifier owns it).
        from fim.analysis.classifier import decide_crash
        crashed = decide_crash(exit_code=exit_code, completed=None,
                               error_message=error_msg, timed_out=timed_out)

        output = self._qemu.get_uart_output(wait_time=0.5)

        return InjectionRun(
            output=output,
            exit_code=exit_code,
            timed_out=timed_out,
            crashed=crashed,
            execution_time=elapsed,
            error_message=error_msg,
        )

    def get_output(self) -> str:
        if self._qemu is None:
            raise RuntimeError("QEMU not initialised")
        return self._qemu.get_uart_output()

    def read_register(self, reg_name: str) -> int:
        if self._gdb is None:
            raise RuntimeError("GDB not initialised")
        return self._gdb.read_register(reg_name)

    def dump_registers(self) -> Dict[str, int]:
        if self._gdb is None:
            raise RuntimeError("GDB not initialised")
        raw = self._gdb.dump_all_registers()
        # dump_all_registers returns hex-string values; convert to int
        result: Dict[str, int] = {}
        for key, val in raw.items():
            if key in ("timestamp", "capture_point"):
                continue
            if isinstance(val, str) and val.startswith("0x"):
                result[key] = int(val, 16)
            elif isinstance(val, int):
                result[key] = val
        return result

    def cleanup(self) -> None:
        if self._gdb is not None:
            try:
                # The QEMU is stopped below: end the session without the
                # `detach` that would resume it first.
                if self._qemu is not None:
                    self._gdb.disconnect_without_detach()
                else:
                    self._gdb.disconnect()
            except Exception:
                pass
            self._gdb = None

        if self._qemu is not None:
            try:
                self._qemu.stop()
            except Exception:
                pass
            self._qemu = None

        self._checkpoint_mgr = None

    def is_available(self) -> bool:
        """Check if the configured QEMU binary exists."""
        session = self._session
        return bool(session and session.qemu_binary) and os.path.isfile(session.qemu_binary)

    # -- Accessors for internal controllers (testing / advanced use) ----------

    @property
    def qemu(self) -> Optional[QEMUController]:
        return self._qemu

    @property
    def gdb(self) -> Optional[GDBController]:
        return self._gdb

    @property
    def checkpoint_mgr(self) -> Optional[CheckpointManager]:
        return self._checkpoint_mgr
