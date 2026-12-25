# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
GDB Controller for programmatic control via GDB/MI protocol.

This module provides a GDB/MI interface for controlling execution, reading/writing
registers and memory, and setting breakpoints. It connects to QEMU's GDB server
to enable fault injection capabilities.
"""

import itertools
import os
import re
import subprocess
import time
import uuid
from typing import Optional, Dict, Any, List, Tuple, Union
from pygdbmi.gdbcontroller import GdbController

from fim.utils.coredump import disable_core_dumps
from fim.utils.logger import get_logger
from fim.utils.register_width import expected_readback

# GDB/MI tokens for resumes: GDB echoes a command's token on its result
# record, so an answer can be matched to the command that asked for it.
_MI_TOKENS = itertools.count(1)

logger = get_logger("fim.core.gdb_controller")

# Stop reasons that say the machine is gone, so nothing is left to resume:
# the program ended, or gdb lost the target (target_was_lost tells which).
MACHINE_GONE_REASONS = ("qemu-exited", "target-disconnected", "exited",
                        "exited-normally", "exited-signalled")


class GDBError(Exception):
    """Exception raised for GDB operation errors."""
    pass


class GDBLinkLost(GDBError):
    """GDB has no target any more: its connection to the GDB server closed,
    or the gdb process ended. No stop will come from it."""


# What GDB says, on its console, in its log or as a command's error, when its
# connection to the server is gone. "Error detected on fd" is a connection
# that was reset while the target ran (seen on GDB 18, which answers no
# command after it). An error reply of a server that still answers ("Remote
# failure reply") is not among them.
_LINK_LOST_TEXTS = (
    "Remote connection closed", "Remote communication error", "Target disconnected",
    "Connection reset", "The target is not responding", "Error detected on fd",
)


def _link_loss_in(msg: Dict[str, Any]) -> Optional[str]:
    """GDB's own words when `msg` says the connection is gone, else None."""
    if msg.get("type") == "notify" and msg.get("message") == "thread-group-exited":
        # GDB drops every thread with the connection; a bare board has no
        # process that could end by itself.
        return "GDB dropped the target"
    if msg.get("type") in ("console", "log"):
        text = str(msg.get("payload") or "")
    elif msg.get("type") == "result" and msg.get("message") == "error":
        payload = msg.get("payload")
        text = str(payload.get("msg") or "") if isinstance(payload, dict) else ""
    else:
        return None
    return text.strip() if any(t in text for t in _LINK_LOST_TEXTS) else None


class GDBController:
    """
    Manages GDB connection via GDB/MI protocol.

    This controller connects to a GDB server (typically provided by QEMU)
    and provides methods for reading/writing registers and memory, setting
    breakpoints, and controlling execution.

    Example:
        >>> gdb = GDBController(
        ...     gdb_binary="/path/to/riscv64-unknown-linux-gnu-gdb",
        ...     host="localhost",
        ...     port=1234
        ... )
        >>> gdb.connect()
        >>> pc = gdb.get_pc()
        >>> gdb.set_breakpoint("main")
        >>> gdb.continue_execution()
        >>> gdb.disconnect()
    """

    # GDB/MI protocol constants
    CONNECT_TIMEOUT = 10.0  # seconds
    COMMAND_TIMEOUT = 5.0   # seconds
    EXIT_TIMEOUT = 30.0     # seconds gdb gets to quit before it is killed
    MAX_RETRIES = 3

    # Per-architecture register sets. Each arch lists valid register names
    # that GDB accepts via $name. Built from ARCH_REGISTERS in register_campaign.py
    # but kept self-contained here so gdb_controller has no campaign dependency.
    _ARCH_VALID_REGISTERS = {
        'riscv64': {
            'pc', 'x0', 'zero',
            'x1', 'ra', 'x2', 'sp', 'x3', 'gp', 'x4', 'tp',
            'x5', 't0', 'x6', 't1', 'x7', 't2',
            'x8', 's0', 'fp', 'x9', 's1',
            'x10', 'a0', 'x11', 'a1', 'x12', 'a2', 'x13', 'a3',
            'x14', 'a4', 'x15', 'a5', 'x16', 'a6', 'x17', 'a7',
            'x18', 's2', 'x19', 's3', 'x20', 's4', 'x21', 's5',
            'x22', 's6', 'x23', 's7', 'x24', 's8', 'x25', 's9',
            'x26', 's10', 'x27', 's11',
            'x28', 't3', 'x29', 't4', 'x30', 't5', 'x31', 't6',
            # RISC-V float registers (F/D extension)
            'f0', 'ft0', 'f1', 'ft1', 'f2', 'ft2', 'f3', 'ft3',
            'f4', 'ft4', 'f5', 'ft5', 'f6', 'ft6', 'f7', 'ft7',
            'f8', 'fs0', 'f9', 'fs1',
            'f10', 'fa0', 'f11', 'fa1', 'f12', 'fa2', 'f13', 'fa3',
            'f14', 'fa4', 'f15', 'fa5', 'f16', 'fa6', 'f17', 'fa7',
            'f18', 'fs2', 'f19', 'fs3', 'f20', 'fs4', 'f21', 'fs5',
            'f22', 'fs6', 'f23', 'fs7', 'f24', 'fs8', 'f25', 'fs9',
            'f26', 'fs10', 'f27', 'fs11',
            'f28', 'ft8', 'f29', 'ft9', 'f30', 'ft10', 'f31', 'ft11',
        },
        'aarch64': {
            'pc', 'sp', 'cpsr',
            *{f'x{i}' for i in range(31)},  # x0-x30
            'fp', 'lr',  # aliases for x29, x30
            # AArch64 float/SIMD registers
            *{f'd{i}' for i in range(32)},   # d0-d31 (64-bit double)
            *{f'v{i}' for i in range(32)},   # v0-v31 (128-bit SIMD)
        },
        'arm': {
            'pc', 'sp', 'lr', 'cpsr',
            *{f'r{i}' for i in range(16)},   # r0-r15
            'fp',  # alias for r11
            # ARM VFP float registers
            *{f'd{i}' for i in range(16)},   # d0-d15
            *{f's{i}' for i in range(32)},   # s0-s31
        },
    }
    # A RISC-V hart may run in an RV32 context (mstatus
    # SXL/UXL=1). The GDB-visible register NAMES are identical to RV64;
    # only the effective GPR width differs, which _effective_arch_bits()
    # resolves. Declaring arch="riscv32" is how a user pins that width.
    _ARCH_VALID_REGISTERS['riscv32'] = _ARCH_VALID_REGISTERS['riscv64']

    # Float register names per architecture - these need special read/write
    # handling because GDB returns them as {float=X, double=Y} instead of raw int.
    _ARCH_FLOAT_REGISTERS = {
        'riscv64': {f'f{i}' for i in range(32)} | {
            'ft0', 'ft1', 'ft2', 'ft3', 'ft4', 'ft5', 'ft6', 'ft7',
            'fs0', 'fs1', 'fs2', 'fs3', 'fs4', 'fs5', 'fs6', 'fs7',
            'fs8', 'fs9', 'fs10', 'fs11',
            'fa0', 'fa1', 'fa2', 'fa3', 'fa4', 'fa5', 'fa6', 'fa7',
            'ft8', 'ft9', 'ft10', 'ft11',
        },
        'aarch64': {f'd{i}' for i in range(32)} | {f'v{i}' for i in range(32)},
        'arm': {f'd{i}' for i in range(16)} | {f's{i}' for i in range(32)},
    }
    _ARCH_FLOAT_REGISTERS['riscv32'] = _ARCH_FLOAT_REGISTERS['riscv64']

    # Default effective GPR width per architecture.
    # This is the CONFIG-DECLARED width, not the hart's runtime XLEN: a
    # RV64-class ELF can execute in an RV32 context, so the authoritative
    # override is the explicit xlen= ctor arg (see below).
    _ARCH_BITS = {
        'arm': 32,
        'riscv32': 32,
        'aarch64': 64,
        'riscv64': 64,
    }

    def __init__(
        self,
        gdb_binary: str,
        host: str = "127.0.0.1",
        port: int = 1234,
        timeout: float = COMMAND_TIMEOUT,
        arch: str = "riscv64",
        xlen: Optional[int] = None,
        firmware_boot: bool = False,
        docker_image: Optional[str] = None,
        mi_async: bool = False,
        docker_mounts: Optional[List[str]] = None,
    ):
        """
        Initialize GDB controller.

        Args:
            gdb_binary: Path to GDB executable (e.g., gdb-multiarch). With
                       docker_image set this is a path INSIDE that image.
            host: GDB server host (default: "127.0.0.1").
            docker_image: run GDB inside this image instead of on the host.
                       The simulator package already ships a gdb-multiarch,
                       so a docker-form campaign needs nothing installed
                       locally. GDB still attaches over TCP: QEMU publishes
                       its port to the host, and the GDB container reaches
                       it back through host.docker.internal.
            docker_mounts: host paths to bind at the same path inside the
                       GDB container -- the ELF, whose symbols GDB reads.
            port: GDB server port (default: 1234).
            timeout: Command timeout in seconds (default: 5.0).
            arch: Target architecture for register validation
                  ("riscv64", "riscv32", "aarch64", "arm"). Default: "riscv64".
            xlen: Explicit effective RISC-V GPR width override (32 or 64).
                  When set, this beats the arch-derived
                  default for every width decision (range guards, read
                  normalization, read-back verify). This is the config-
                  declared path for a target whose hart runs in an RV32
                  context while its ELF class is 64-bit; runtime mstatus
                  SXL/UXL probing is deliberately NOT implemented here.
            firmware_boot: True when gdb supervises a FIRMWARE
                  boot of a multi-cluster SoC (PolarFire). Changes MI setup:
                  mi-async on BEFORE target remote (async MI stays responsive
                  while the target runs; synchronous all-stop MI blocks and
                  looks like a dead connection), schedule-multiple on after
                  connect (-exec-continue must resume BOTH cluster processes,
                  else only the current inferior runs and the HSS never
                  boots), and _wait_for_stop additionally POLLS thread state
                  because some gdb builds never emit *stopped for stops on
                  the second process.

        Raises:
            ValueError: If port is invalid, arch is unknown, or xlen is not
                None/32/64.
        """
        if not (1024 <= port <= 65535):
            raise ValueError(f"Invalid port: {port}")
        if arch not in self._ARCH_VALID_REGISTERS:
            raise ValueError(f"Unknown architecture: {arch}")
        if xlen is not None and xlen not in (32, 64):
            raise ValueError(f"Invalid xlen: {xlen} (must be 32 or 64)")

        self.gdb_binary = gdb_binary
        self.docker_image = docker_image
        self.docker_mounts = list(docker_mounts or [])
        # QEMU publishes its GDB port to the host; from inside another
        # container that host is reachable as host.docker.internal, so a
        # caller passing the usual localhost still lands on the right
        # target rather than on the GDB container's own loopback.
        if docker_image and host in ("localhost", "127.0.0.1"):
            host = "host.docker.internal"
        self.host = host
        self.port = port
        self.timeout = timeout
        self.arch = arch
        self.xlen = xlen
        self.firmware_boot = firmware_boot
        # Async MI without the firmware_boot stop poll. A GDB
        # server in front of a board sends real *stopped records; the poll
        # would also fire while gdb steps a thread over a breakpoint.
        self.mi_async = mi_async
        self._valid_registers = self._ARCH_VALID_REGISTERS[arch]
        self._float_registers = self._ARCH_FLOAT_REGISTERS.get(arch, set())
        # Per-inferior cached name->regnum maps built from
        # -data-list-register-names (never hardcoded numbers; the numbering
        # comes from the target description). Keyed by inferior because
        # heterogeneous clusters expose different register sets (the E51
        # cluster has no FPU).
        self._regnum_maps: dict = {}
        self._current_inferior = 1

        # Runtime state
        self._gdbmi: Optional[GdbController] = None
        self._container_name: Optional[str] = None  # docker form only
        self._connected = False
        self._elf_path: Optional[str] = None  # Track ELF path for reconnection
        self._qemu_controller = None  # Optional reference to QEMU controller for exit detection
        # GDB inferiors we have already attached, keyed by
        # inferior number. A heterogeneous SoC (e.g. PolarFire) presents
        # each cpu-cluster as a SEPARATE gdb process/inferior, and only
        # inferior 1 is attached on connect(). Selecting a hart in another
        # cluster requires a one-time `add-inferior; inferior N; attach N`.
        # Inferior 1 is always considered attached (the connect() target).
        # On a single-cluster machine (virt) this stays {1} and the
        # cluster path is never exercised.
        self._attached_inferiors: set = {1}

    def _effective_arch_bits(self) -> int:
        """Effective GPR width for this target.

        The explicit xlen override wins; otherwise the arch-derived default
        applies (arm/riscv32 -> 32, riscv64/aarch64 -> 64). Every width
        decision in the register path (read normalization, write range
        guard, read-back verify) must go through this helper instead of a
        hardcoded `else 64`, so a target declared 32-bit is treated as
        32-bit everywhere.

        RISC-V spec background: in a mode with XLEN=32, a GPR is a 32-bit
        value sign-extended to 64 bits; bits [32, 64) are NOT independent
        storage. QEMU's gdbstub enforces that on writes, so FIM must not
        construct or expect wide state on such a hart.
        """
        # getattr: offline test fakes subclass GDBController without running
        # its constructor; treat "no xlen attribute" as the default path.
        if getattr(self, 'xlen', None) is not None:
            return self.xlen
        return self._ARCH_BITS.get(self.arch, 64)

    def register_bits(self) -> int:
        """How wide GDB stores a general register on this target (its target
        description, sizeof $pc), asked once per connection. 64 when it
        cannot be asked (not connected, or an offline stand-in)."""
        if not getattr(self, "_storage_bits", None):
            if not (getattr(self, "_connected", False) and getattr(self, "_gdbmi", None)):
                return 64
            self._storage_bits = self._read_register_bits()
        return self._storage_bits

    def _read_register_bits(self) -> int:
        """Ask GDB the size of pc in its target description."""
        try:
            for msg in self._execute_command("-data-evaluate-expression sizeof($pc)"):
                if msg.get("type") == "result" and msg.get("message") == "done":
                    size = int(str((msg.get("payload") or {}).get("value", "")).strip())
                    if size in (4, 8):
                        return size * 8
        except Exception:
            pass
        return 64

    # ------------------------------------------------------------------
    # Raw-bit FP register transport
    #
    # FP-register injection moves BITS. Decoding the raw pattern to a C
    # double, formatting it with .17g and letting gdb parse it back is a
    # float-conversion layer that silently flushes SUBNORMAL patterns
    # (single flips of a 0.0 register) to zero, aborting every such
    # fault. The raw path carries the full
    # FLEN-wide bit pattern through MI with no float conversion in either
    # direction:
    #   write: -data-write-register-values x <regnum> "0x<16 hex digits>"
    #   read:  -data-list-register-values x <regnum>  (union's double view)
    # Regnums come from -data-list-register-names per inferior (never
    # hardcoded); QEMU exposes RISC-V FPU registers as {float,double}
    # unions whose double member carries the full FLEN pattern.
    # ------------------------------------------------------------------

    _FP_RAW_ARCHES = {'riscv64', 'riscv32'}

    # RISC-V FP ABI aliases <-> canonical fN names. The live target
    # description exposes ONE of the two spellings per register
    # (QEMU exposes the fa0-style spelling);
    # both spellings resolve through the map either way.
    _FP_ALIAS_PAIRS = (
        [("ft%d" % i, "f%d" % i) for i in range(8)]
        + [("fs0", "f8"), ("fs1", "f9")]
        + [("fa%d" % i, "f%d" % (i + 10)) for i in range(8)]
        + [("fs%d" % i, "f%d" % (i + 16)) for i in range(2, 12)]
        + [("ft%d" % i, "f%d" % (i + 20)) for i in range(8, 12)]
    )

    def _fp_reg_bits(self) -> int:
        """FLEN for this architecture's scalar FP registers.

        Deliberately NOT _effective_arch_bits(): XLEN is a GPR concept. An
        RV32+D hart still has 64-bit F registers, so an FP fault must never
        be clamped to the integer width.
        """
        return 64

    def _refresh_regnum_map(self) -> None:
        """Fetch -data-list-register-names for the CURRENT inferior."""
        response = self._execute_command("-data-list-register-names")
        payload = None
        for msg in response:
            if msg.get("type") == "result" and isinstance(
                    msg.get("payload"), dict):
                payload = msg["payload"]
                break
        if payload is None or "register-names" not in payload:
            raise GDBError("Failed to list register names from target")
        names = payload["register-names"]
        rmap = {n.lower(): i for i, n in enumerate(names) if n}
        if getattr(self, "arch", "riscv64") in self._FP_RAW_ARCHES:
            for alias, canonical in self._FP_ALIAS_PAIRS:
                if alias in rmap and canonical not in rmap:
                    rmap[canonical] = rmap[alias]
                elif canonical in rmap and alias not in rmap:
                    rmap[alias] = rmap[canonical]
        self._regnum_maps[self._current_inferior] = rmap

    def _regnum(self, reg_lower: str) -> int:
        """Regnum for a name in the current inferior's map, fetched lazily
        once per inferior (the numbering comes from the target description;
        hardcoding it would mistarget on any layout change)."""
        rmap = getattr(self, "_regnum_maps", {}).get(
            getattr(self, "_current_inferior", 1))
        if rmap is None:
            self._refresh_regnum_map()
            rmap = self._regnum_maps[self._current_inferior]
        if reg_lower not in rmap:
            raise GDBError(
                f"register {reg_lower!r} is absent from inferior "
                f"{self._current_inferior}'s target description "
                "(e.g. an FP register on an FPU-less cluster)"
            )
        return rmap[reg_lower]

    @staticmethod
    def _fp_mi_hex(value: int, flen: int) -> str:
        """Quoted MI token carrying value's full FLEN-wide raw bits."""
        return f'"0x{value & ((1 << flen) - 1):0{flen // 4}x}"'

    @staticmethod
    def _parse_fp_raw(value_str: str) -> int:
        """Extract the double-member bits from a union-formatted value.

        gdb prints format-x of a {float,double} union as
        '{float = 0x<hex>, double = 0x<hex>}' with leading zeros stripped;
        a set sign bit may surface as a '-' prefix on the whole token.
        """
        m = re.search(r"double\s*=\s*(-?)0x([0-9a-fA-F]+)", value_str)
        if not m:
            raise GDBError(
                f"Cannot parse raw FP value from target response: "
                f"{value_str[:120]}"
            )
        v = int(m.group(2), 16)
        if m.group(1) == "-":
            v |= 1 << 63
        return v

    def _fp_raw_read(self, reg_name: str, reg_lower: str) -> int:
        """Raw-bit read of one FP register via -data-list-register-values."""
        regnum = self._regnum(reg_lower)
        response = self._execute_command(
            f"-data-list-register-values x {regnum}"
        )
        if not self._is_success(response):
            raise GDBError(f"Failed to read register {reg_name}")
        for msg in response:
            if msg.get("type") == "result" and isinstance(
                    msg.get("payload"), dict):
                for rr in msg["payload"].get("register-values", []):
                    if rr.get("number") == str(regnum):
                        return self._parse_fp_raw(str(rr.get("value", "")))
        raise GDBError(f"No value returned when reading register {reg_name}")

    def _gdb_command(self) -> List[str]:
        """The argv pygdbmi spawns to get an MI channel.

        Native: gdb itself. Docker: gdb inside the simulator package's
        image, which already ships one, so a docker-form campaign needs
        no gdb installed on this machine. pygdbmi only needs a process
        speaking MI on stdin/stdout, which `docker run -i` provides.
        """
        argv = [self.gdb_binary, "--interpreter=mi3", "--quiet"]
        if not self.docker_image:
            return argv
        # Named, so a container that outlives its `docker run` client can
        # still be stopped through the daemon (see _stop_gdb). One name per
        # spawn: a reconnect starts a new container.
        self._container_name = (
            f"hfim-gdb-{os.getpid()}-{self.port}-{uuid.uuid4().hex[:8]}")
        cmd = ["docker", "run", "--rm", "-i", "--name", self._container_name,
               "--add-host", "host.docker.internal:host-gateway"]
        for host_path in self.docker_mounts:
            abs_path = os.path.abspath(host_path)
            cmd += ["-v", f"{abs_path}:{abs_path}"]
        cmd.append(self.docker_image)
        cmd.extend(argv)
        return cmd

    def connect(self, elf_path: Optional[str] = None) -> None:
        """
        Connect to GDB server and optionally load symbol file.

        Args:
            elf_path: Optional path to ELF file for symbol loading.

        Raises:
            GDBError: If connection fails or GDB startup fails.
        """
        if self._connected:
            raise GDBError("Already connected to GDB server")

        try:
            # Start GDB/MI interface. gdb can crash while it is torn down
            # after a timeout; it must not leave a core in the Run Tree.
            disable_core_dumps()
            self._gdbmi = GdbController(command=self._gdb_command())

            # Wait for a containerised GDB to be up: `docker run -i` may
            # not forward what is written before the container runs. A
            # local gdb reads its stdin pipe once it starts, so nothing
            # written earlier is lost, and every command below reads until
            # its result record arrives (_execute_command): the attach
            # answering is the readiness check, with no fixed wait.
            if self.docker_image:
                time.sleep(3.0)

            # mi-async must be enabled BEFORE the target is
            # connected (gdb rejects "set mi-async on" while an inferior
            # exists). Async MI keeps the command channel alive while the
            # target runs; synchronous all-stop MI blocks inside every
            # command, which on a multi-cluster firmware boot looks like a
            # dead connection.
            if self.firmware_boot or self.mi_async:
                response = self._execute_command("-gdb-set mi-async on")
                if not self._is_success(response):
                    raise GDBError("Failed to enable mi-async")

            # Load symbol file if provided. Absolute, because under the
            # docker form the mount inside the container is at the ELF's
            # absolute host path; a relative path would resolve against
            # the container's own working directory instead.
            if elf_path:
                if self.docker_image:
                    elf_path = os.path.abspath(elf_path)
                response = self._execute_command(f"-file-exec-and-symbols {elf_path}")
                if not self._is_success(response):
                    raise GDBError(f"Failed to load symbols from {elf_path}")
                # Store ELF path for reconnection
                self._elf_path = elf_path

            # Connect to remote target - must use -interpreter-exec to stay in GDB/MI mode
            target_cmd = f'-interpreter-exec console "target extended-remote {self.host}:{self.port}"'
            response = self._execute_command(target_cmd)
            # pygdbmi returns with the first output it reads. A GDB server
            # that answers the attach in parts (a board's probe server) can
            # leave the result record for a later read; wait for it.
            response = self._read_until_result(response)
            if not self._is_success(response):
                raise GDBError(
                    f"Failed to connect to GDB server at {self.host}:{self.port}"
                )

            self._connected = True
            # A fresh connection has only inferior 1 attached.
            self._attached_inferiors = {1}
            # A fresh connection invalidates cached register maps.
            self._regnum_maps = {}
            self._storage_bits = None
            self._current_inferior = 1

            # Continue must resume ALL cluster processes, not
            # just the current inferior. With the default schedule-multiple
            # off and inferior 2 selected, the E51 stays halted and the HSS
            # boot never completes.
            if self.firmware_boot:
                response = self._execute_command("-gdb-set schedule-multiple on")
                if not self._is_success(response):
                    raise GDBError("Failed to enable schedule-multiple")

        except Exception as e:
            self._stop_gdb()
            raise GDBError(f"GDB connection failed: {e}") from e

    def _stop_gdb(self) -> None:
        """End the gdb process, never waiting on it for long.

        pygdbmi's exit() is terminate() and then a wait() with no timeout.
        Under the docker form the process is the `docker run` client, which
        forwards SIGTERM to the container; a SIGTERM that arrives while the
        container is still starting is lost, and then neither the client
        nor gdb ever exits. A connect that failed on a loaded host hit
        exactly that window and held its worker for two hours. Kill a
        process that outlives EXIT_TIMEOUT, and ask the daemon to kill the
        container, since the client does not forward SIGKILL.
        """
        gdbmi, self._gdbmi = self._gdbmi, None
        container, self._container_name = self._container_name, None
        if getattr(gdbmi, "gdb_process", None) is None:
            return
        proc, gdbmi.gdb_process = gdbmi.gdb_process, None
        try:
            proc.terminate()
            try:
                proc.wait(timeout=self.EXIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                logger.warning(
                    f"gdb did not quit within {self.EXIT_TIMEOUT:.0f}s, killing it")
                proc.kill()
                proc.wait()
        except OSError:
            pass  # Already gone
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        # A client that exited 0 did so because gdb did; any other end
        # (killed by us, or by the SIGTERM before it was forwarding) can
        # leave the container running.
        if container and proc.returncode != 0:
            try:
                subprocess.run(["docker", "kill", container],
                               capture_output=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass  # The container is usually already gone

    def disconnect(self) -> None:
        """
        Disconnect from GDB server and clean up.

        This method sends 'detach' which resumes the target CPU, then exits
        the GDB process. Use disconnect_without_detach() if you want to close
        the connection without resuming the target.

        This method is idempotent and safe to call multiple times.
        """
        if self._gdbmi:
            try:
                if self._connected:
                    # Detach from target
                    self._execute_command("detach", timeout=2.0)
            except Exception:
                # Best effort: the target may already be gone
                pass
            finally:
                self._stop_gdb()
                self._connected = False

    def disconnect_without_detach(self) -> None:
        """
        Disconnect GDB without detaching from target (target remains stopped).

        This method uses '-target-disconnect' instead of 'detach' to close
        the GDB connection WITHOUT resuming the target CPU. This is essential
        after QEMU loadvm operations where we need to reconnect GDB to refresh
        its register cache, but we want the CPU to remain in its stopped state.

        The difference between disconnect() and disconnect_without_detach():
        - disconnect(): Sends 'detach' (resumes CPU), then closes connection
        - disconnect_without_detach(): Sends '-target-disconnect' (keeps CPU stopped),
          then closes connection

        Use case: After QEMU loadvm restores a snapshot, GDB's register cache
        is stale. You must disconnect_without_detach() and reconnect() to get
        fresh register values, while keeping the CPU paused at the checkpoint.

        This method is idempotent and safe to call multiple times.
        """
        if self._gdbmi:
            try:
                if self._connected:
                    # Disconnect from target without detaching (keeps CPU stopped)
                    self._execute_command("-target-disconnect", timeout=2.0)
            except Exception:
                # Best effort - connection may already be closed
                pass
            finally:
                # Exit the GDB process and reset state
                self._stop_gdb()
                self._connected = False

    def reconnect(self) -> None:
        """
        Disconnect and reconnect to GDB server.

        This method is useful after QEMU loadvm restores a snapshot,
        which invalidates the GDB session state. It cleanly disconnects
        and re-establishes the connection with the same parameters.

        Note: This method uses disconnect() which sends 'detach' and resumes
        the target. For checkpoint restoration where you want to keep the
        target stopped, use disconnect_without_detach() followed by connect()
        instead.

        The ELF symbol file (if originally provided) is reloaded.

        This method is idempotent and safe to call multiple times.

        Raises:
            GDBError: If reconnection fails.
        """
        # Store the ELF path before disconnect (disconnect doesn't clear it)
        elf_path = self._elf_path

        # Disconnect existing session
        self.disconnect()

        # Small delay to ensure clean disconnect
        time.sleep(0.2)

        # Reconnect with the same parameters
        self.connect(elf_path=elf_path)

    def is_connected(self) -> bool:
        """Check if connected to GDB server."""
        return self._connected and self._gdbmi is not None

    def set_qemu_controller(self, qemu) -> None:
        """
        Set reference to QEMU controller for exit detection.

        When set, the GDB controller can check if QEMU has exited during
        wait_for_stop operations, allowing proper handling of benchmark
        completion via fim_exit().

        Args:
            qemu: QEMUController instance to monitor for exit.
        """
        self._qemu_controller = qemu

    def _refuse_float_without_raw_bits(self, reg_name: str) -> None:
        """Raise for a float register of an architecture with no raw
        transport (fim/utils/gdb_floats.py). The marker keeps a row that got
        this far out of the outcomes: nothing was written."""
        if self.arch not in self._FP_RAW_ARCHES:
            raise GDBError(
                f"infrastructure failure: float register {reg_name} of {self.arch} "
                f"has no raw-bit access through GDB; nothing was read or written")

    def read_register(self, reg_name: str) -> int:
        """
        Read register value.

        Args:
            reg_name: Register name (e.g., "x10", "a0", "pc").

        Returns:
            Register value as integer.

        Raises:
            GDBError: If not connected or register read fails.
            ValueError: If register name is invalid.
        """
        # Normalize register name
        reg_lower = reg_name.lower()
        if reg_lower not in self._valid_registers:
            raise ValueError(f"Invalid register name for {self.arch}: {reg_name}")

        self._check_connected()

        # FP registers read as raw FLEN-wide bits via
        # -data-list-register-values (no float formatting layer). A
        # `(unsigned long long)$reg` cast goes through gdb's value
        # machinery; the raw query is bit-exact by construction.
        if reg_lower in self._float_registers:
            self._refuse_float_without_raw_bits(reg_name)
            return self._fp_raw_read(reg_name, reg_lower)
        expr = f"${reg_lower}"

        response = self._execute_command(f"-data-evaluate-expression {expr}")

        if not self._is_success(response):
            raise GDBError(f"Failed to read register {reg_name}")

        # Parse the value from response
        for msg in response:
            if msg.get("type") == "result" and msg.get("message") == "done":
                payload = msg.get("payload", {})
                value_str = payload.get("value", "")
                value = self._parse_value(value_str)
                # GDB prints register values as SIGNED decimal, so a
                # 64-bit GPR with bit 63 set comes back negative (e.g. sp holding
                # 0x8000...). Normalize to the unsigned two's-complement value so
                # read-modify-write bit-flips and the write_register [0, 2**bits)
                # range guard both work for the full register width. Only applied
                # to register reads (memory/PC parsing is unchanged).
                # Width comes from _effective_arch_bits(), not a hardcoded 64.
                if value < 0:
                    arch_bits = self._effective_arch_bits()
                    value &= (1 << arch_bits) - 1
                return value

        raise GDBError(f"No valid response when reading register {reg_name}")

    def write_register(self, reg_name: str, value: int,
                       verify: bool = True) -> None:
        """
        Write value to register.

        Args:
            reg_name: Register name (e.g., "x10", "a0").
            value: Value to write (integer).
            verify: When True (default), read the register back and raise if
                the stored value does not match what was written, where
                "match" is width-aware: at effective XLEN=W,
                the low W bits must equal the written value and the upper
                64-W bits must be exactly the RISC-V-mandated sign-extension
                of bit W-1. On a hart in an RV32 context the gdbstub stores
                that sign-extended form by spec; accepting it here means a
                spec-correct injection is not falsely aborted, while a
                genuine mismatch (wrong low bits, or non-sign-extended upper
                garbage) still raises. At W=64 this degenerates to exact
                equality (RV64 behavior unchanged). Set False only for
                callers that expect a legitimate non-roundtrip (rare).

        Raises:
            GDBError: If not connected, the write fails, or (verify=True) the
                read-back is not the width-aware expected form -- the write
                did not land as intended.
            ValueError: If register name is invalid or value is out of range.
        """
        # Normalize register name
        reg_lower = reg_name.lower()
        if reg_lower not in self._valid_registers:
            raise ValueError(f"Invalid register name for {self.arch}: {reg_name}")

        if reg_lower in self._float_registers:
            self._refuse_float_without_raw_bits(reg_name)

        # Validate value range based on the target's effective GPR width
        # (via _effective_arch_bits(), not a hardcoded 64).
        # FP registers are validated against FLEN instead - XLEN is
        # a GPR concept and must never truncate an FP fault (see the raw
        # transport block above).
        if reg_lower in self._float_registers:
            arch_bits = self._fp_reg_bits()
        else:
            arch_bits = self._effective_arch_bits()
        if not (0 <= value < 2**arch_bits):
            raise ValueError(f"Value out of range for {arch_bits}-bit register: {value}")

        self._check_connected()

        # FP registers write RAW BITS via
        # -data-write-register-values with the quoted full-width hex token.
        # A decode-to-double + .17g + reparse transport would flush
        # subnormal patterns to zero.
        if reg_lower in self._float_registers:
            hex_token = self._fp_mi_hex(value, self._fp_reg_bits())
            regnum = self._regnum(reg_lower)
            response = self._execute_command(
                f"-data-write-register-values x {regnum} {hex_token}"
            )
        else:
            set_cmd = f"set ${reg_lower} = {value}"
            response = self._execute_command(f'-interpreter-exec console "{set_cmd}"')

        if not self._is_success(response):
            raise GDBError(f"Failed to write register {reg_name}")

        # Read-back verify. On a hart running in an RV32
        # context (effective XLEN=32), the RISC-V spec MANDATES that a GPR is
        # a 32-bit value sign-extended to 64 bits: the upper 32 bits are
        # copies of bit 31, not independent storage. QEMU's gdbstub enforces
        # that on write, which is spec-correct behavior, NOT a bug.
        #
        # The caller is expected to have clamped the
        # fault to [0, W) already (register_campaign passes the effective
        # width into the fault model), so the intended value fits in W bits.
        # The verify therefore ACCEPTS the spec-mandated sign-extension of
        # bit W-1 in the read-back and raises only on a genuine mismatch:
        #   - low W bits differ from the written value, or
        #   - upper (64-W) bits are not exactly the sign-extension of bit
        #     W-1 of the written value.
        # For W=64 the comparison degenerates to exact equality, which keeps
        # the RV64 path an exact compare.
        if verify:
            readback = self.read_register(reg_lower)
            # FP raw verify compares full FLEN bits exactly (no
            # sign-extension concept for FP); GPRs keep the
            # width-aware compare against effective XLEN.
            if reg_lower in self._float_registers:
                w = self._fp_reg_bits()
            else:
                w = self._effective_arch_bits()
            # w is the hart's effective width; register_bits() the width the
            # debug link stores the register in (fim/utils/register_width.py).
            # On a 64-bit hart the read-back is exact whatever the store, so
            # the storage width is only asked for a narrower hart.
            intended_low = value & ((1 << w) - 1)
            expected = expected_readback(value, w, self.register_bits() if w < 64 else 64)
            if readback != expected:
                raise GDBError(
                    f"register write to {reg_name} not honored: wrote "
                    f"{value:#x}, read back {readback:#x}. Expected the low "
                    f"{w} bits to equal {intended_low:#x} and the upper bits "
                    f"to be the RISC-V-mandated sign-extension of bit "
                    f"{w - 1}; neither holds, so the write did not land as "
                    f"intended."
                )

    def _ensure_inferior_attached(self, inferior: int) -> None:
        """
        Attach a GDB inferior (cpu-cluster) once, idempotently.

        A heterogeneous RISC-V SoC models each cpu-cluster as a separate
        gdb process. QEMU's gdbstub attaches only the first cluster on
        connect; the rest exist as further inferiors but start DETACHED.
        To read/write a hart in another cluster we must bind its inferior
        with `add-inferior; inferior N; attach N` -- exactly once.

        Inferior 1 is the connect() target and is always attached, so
        this is a no-op for it (and for any single-cluster machine like
        `virt`, where inferior is always 1).

        Args:
            inferior: 1-based GDB inferior number (cluster index + 1).

        Raises:
            GDBError: If not connected or the attach fails.
        """
        if inferior in self._attached_inferiors:
            return

        # add-inferior creates the next inferior slot; inferior N makes it
        # current; attach N binds it to the already-existing gdb process N.
        # Issued via console MI so gdb parses the multiprocess verbs.
        for verb in ("add-inferior",
                     f"inferior {inferior}",
                     f"attach {inferior}"):
            resp = self._execute_command(
                f'-interpreter-exec console "{verb}"'
            )
            if not self._is_success(resp):
                raise GDBError(
                    f"Failed to attach GDB inferior {inferior} "
                    f"(cluster {inferior - 1}) via '{verb}'. Is the "
                    f"machine heterogeneous (multi-cluster) with that "
                    f"cluster present?"
                )
        self._attached_inferiors.add(inferior)

    def thread_states(self) -> List[str]:
        """One "id:state@pc" string per GDB thread, for diagnostics.

        Best effort: a failed query returns an empty list rather than
        raising, since this only ever runs while reporting another error.
        """
        out: List[str] = []
        try:
            # Through _execute_command: read until the answer, not pygdbmi's
            # 0.2 s tail (the hardware backend reads thread states dozens of
            # times per injection).
            for msg in self._execute_command("-thread-info", timeout=3):
                if msg.get("type") != "result" or not isinstance(msg.get("payload"), dict):
                    continue
                for t in msg["payload"].get("threads", []):
                    frame = t.get("frame") or {}
                    out.append(f"{t.get('id')}:{t.get('state')}@{frame.get('addr', '?')}")
        except Exception:
            pass
        return out

    def thread_table(self, attempts: int = 3, timeout: float = 10.0) -> List[Dict[str, Any]]:
        """Every GDB thread as -thread-info gives it: {"id", "target_id",
        "pc" (None while running), "state", "current"}.

        The query carries an MI token and only the result with that token
        answers it, so a late answer is never taken for another command's,
        nor another command's for this one. When no answer comes in
        `timeout`, the reader waits as long again for it (an answer left in
        the stream would be read as the next command's), then asks again
        with a new token; after `attempts` the stream cannot be trusted and
        GDBError is raised: the injection is an infrastructure failure."""
        self._check_connected()
        problems = []
        for _ in range(max(1, attempts)):
            token = next(_MI_TOKENS)
            out = self._read_until_result(self._send_only(f"{token}-thread-info"),
                                          timeout=timeout, token=token)
            result = next((m for m in out if m.get("type") == "result"
                           and m.get("token") == token), None)
            if result is None:
                out += self._read_until_result([], timeout=timeout, token=token)
                result = next((m for m in out if m.get("type") == "result"
                               and m.get("token") == token), None)
            if result is None:
                problems.append(f"no answer to token {token} in {2 * timeout:.0f} s")
                continue
            payload = result.get("payload")
            if result.get("message") != "done" or not isinstance(payload, dict):
                problems.append(f"token {token} answered {result.get('message')}: {payload}")
                continue
            return self._threads_of(payload)
        raise GDBError("-thread-info: " + "; ".join(problems))

    @staticmethod
    def _threads_of(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        current = str(payload.get("current-thread-id") or "")
        out: List[Dict[str, Any]] = []
        for t in payload.get("threads", []):
            addr = (t.get("frame") or {}).get("addr")
            try:
                pc: Optional[int] = int(str(addr), 16)
            except (TypeError, ValueError):
                pc = None
            out.append({"id": str(t.get("id")), "target_id": str(t.get("target-id") or ""),
                        "pc": pc, "state": t.get("state"),
                        "current": str(t.get("id")) == current})
        return out

    def exit_code_at(self, address: int) -> Optional[int]:
        """The fim_exit(code) argument of the thread stopped at `address`.

        Reaching fim_exit is the end of the run and its first argument is
        the exit code, the same number an exit device would hand QEMU. The stop may have been seen through the -thread-info poll,
        which leaves gdb's selected thread wherever it was, so find the
        thread whose pc is `address` and read the argument there. None when
        no thread is stopped at it.
        """
        for entry in self.thread_states():
            tid, _, rest = entry.partition(":")
            state, _, addr = rest.partition("@")
            try:
                if state != "stopped" or int(addr, 16) != address:
                    continue
            except ValueError:
                continue
            self._execute_command(f"-thread-select {tid}")
            reg = {"aarch64": "x0", "arm": "r0"}.get(self.arch, "a0")
            value = self.read_register(reg) & 0xFFFFFFFF
            return value - (1 << 32) if value & 0x80000000 else value
        return None

    def bind_firmware_clusters(self, config: Dict[str, Any]) -> None:
        """Attach the cluster a firmware-booted multicore config targets.

        On a heterogeneous SoC each cluster is its own GDB inferior and a
        fresh connection has only the first attached. continue resumes
        attached inferiors only, so the other cluster's harts never run
        (the firmware waits for them forever), and a breakpoint stop on
        that side is reported for an unknown process. The golden and every
        injection must bind it the same way before the first continue.
        """
        from fim.utils.board import core_candidates, multi_cluster
        from fim.utils.board_view import board_settings
        board = board_settings(config)
        if not multi_cluster(board) or board.num_cores <= 1:
            return
        # Any hart of the cluster attaches its inferior; the injected one
        # is selected later, per injection.
        try:
            hart = core_candidates(board)[0]
        except ValueError:
            hart = 0
        cluster = board.target_cluster
        logger.debug(f"Binding firmware cluster {cluster} (hart {hart}) before resuming")
        self.select_hart(hart, cluster=cluster)

    def select_hart(self, hart: int, cluster: int = 0) -> None:
        """
        Select a hart (CPU core) as the active GDB thread.

        On a homogeneous QEMU SMP `virt` machine every hart is a GDB
        thread within a SINGLE inferior; `cluster` defaults to 0 and this
        is the single-inferior path (hart K -> thread K+1).

        On a heterogeneous SoC (e.g. PolarFire: E51 e-cluster + U54
        u-cluster) each cluster is a separate GDB inferior. Passing
        `cluster > 0` binds that inferior once (add-inferior/attach) and
        selects the hart as `thread <inferior>.<hart+1>`. GDB/MI register
        and memory ops act on the currently selected thread, so this
        scopes the injection to that specific core in that cluster.

        Args:
            hart: 0-based hart index WITHIN its cluster.
            cluster: 0-based cluster index. 0 = the connect() inferior
                     (single-cluster machine). >0 selects a
                     further cpu-cluster (inferior = cluster + 1).

        Raises:
            GDBError: If not connected, the inferior attach fails, or the
                     thread-select fails (hart absent -> too few -smp
                     cores, or wrong cluster).
            ValueError: If hart or cluster is negative.
        """
        if hart < 0:
            raise ValueError(f"hart must be non-negative, got {hart}")
        if cluster < 0:
            raise ValueError(f"cluster must be non-negative, got {cluster}")

        self._check_connected()

        gdb_thread_id = hart + 1  # GDB thread ids are 1-based.

        # The selected inferior defines the target-description
        # context for register numbering (the E51 cluster has no FPU, so
        # fa0-style names only resolve against the u-cluster's map).
        self._current_inferior = cluster + 1

        if cluster == 0:
            # Single-cluster path: plain thread select in the
            # connect() inferior.
            response = self._execute_command(
                f"-thread-select {gdb_thread_id}"
            )
            if not self._is_success(response):
                raise GDBError(
                    f"Failed to select hart {hart} (GDB thread "
                    f"{gdb_thread_id}). Was QEMU launched with enough "
                    f"-smp cores?"
                )
            return

        # Multi-cluster path: bind the cluster's inferior once,
        # then select the qualified thread <inferior>.<thread>.
        inferior = cluster + 1
        self._ensure_inferior_attached(inferior)
        response = self._execute_command(
            f'-interpreter-exec console "thread {inferior}.{gdb_thread_id}"'
        )
        if not self._is_success(response):
            raise GDBError(
                f"Failed to select hart {hart} in cluster {cluster} "
                f"(GDB thread {inferior}.{gdb_thread_id}). Is that hart "
                f"present and the cluster attached?"
            )

    # ------------------------------------------------------------------
    # The calls a GDB server in front of a physical board needs
    # (a probe server such as OpenOCD). QEMU never takes these paths.
    # ------------------------------------------------------------------

    def monitor(self, command: str, timeout: Optional[float] = None) -> str:
        """Send `monitor <command>` to the GDB server, return its console text.

        Raises GDBError when the server answers with an error.
        """
        self._check_connected()
        escaped = command.replace("\\", "\\\\").replace('"', '\\"')
        # Read until GDB's answer, not for pygdbmi's whole read window: a
        # cluster halt sends one of these while the other harts still run.
        response = self._read_until_result(
            self._send_only(f'-interpreter-exec console "monitor {escaped}"'),
            timeout=timeout)
        text = "".join(str(m.get("payload") or "") for m in response
                       if m.get("type") in ("console", "target"))
        if not self._is_success(response):
            raise GDBError(f"monitor {command!r} failed: {text.strip() or response}")
        return text

    def console(self, command: str, timeout: Optional[float] = None) -> str:
        """Run a GDB console (CLI) command, return its console text.

        Raises GDBError when GDB answers with an error.
        """
        self._check_connected()
        escaped = command.replace("\\", "\\\\").replace('"', '\\"')
        response = self._read_until_result(
            self._send_only(f'-interpreter-exec console "{escaped}"'), timeout=timeout)
        text = "".join(str(m.get("payload") or "") for m in response
                       if m.get("type") in ("console", "target", "log"))
        if not self._is_success(response):
            raise GDBError(f"{command[:60]!r} failed: {text.strip() or response}")
        return text

    def load_program(self, timeout: float = 120.0) -> None:
        """Write the loadable sections of the connected ELF to the target."""
        self._check_connected()
        # Read until GDB's answer: a download over a slow link (the
        # PolarFire's FlashPro5, about 44 KB/s) sends +download progress
        # first, and a read that stops at the first output takes that
        # progress for the whole answer.
        response = self._read_until_result(self._send_only("-target-download"),
                                           timeout=timeout)
        if not self._is_success(response):
            raise GDBError(f"load failed: {response}")

    def select_thread(self, thread_id: int) -> None:
        """Make GDB thread `thread_id` current for register and memory calls."""
        self._check_connected()
        response = self._execute_command(f"-thread-select {int(thread_id)}")
        if not self._is_success(response):
            raise GDBError(f"Failed to select GDB thread {thread_id}")

    def read_csr(self, name: str) -> int:
        """Read a control and status register (e.g. minstret) of the
        selected thread. The GDB server must expose it in its target
        description; read_register only knows the general and float sets."""
        self._check_connected()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError(f"bad register name {name!r}")
        response = self._execute_command(f"-data-evaluate-expression ${name}")
        for msg in response:
            if msg.get("type") == "result" and msg.get("message") == "done":
                value = str((msg.get("payload") or {}).get("value", "")).split()[0]
                try:
                    return int(value, 0) & ((1 << 64) - 1)
                except ValueError:
                    break
        raise GDBError(f"Failed to read {name}: {response}")

    # ------------------------------------------------------------------
    # Stop events. A *stopped record can arrive in the reply to any
    # command; it is kept here instead of being lost with that reply, and
    # taken by a caller waiting for a stop. Replies are still returned
    # whole, so callers that read stops from them see every record.
    # ------------------------------------------------------------------

    def _keep_stop_events(self, response: List[Dict[str, Any]]) -> None:
        events = self.__dict__.setdefault("_stop_events", [])
        for msg in response or []:
            if msg.get("type") == "notify" and msg.get("message") == "stopped":
                events.append(msg.get("payload") or {})
                continue
            lost = _link_loss_in(msg)
            if lost:
                # With the gdb it came from: a new connection starts clean.
                self.__dict__["_lost_link"] = (self.__dict__.get("_gdbmi"), lost)

    @property
    def link_lost(self) -> Optional[str]:
        """Why this connection has no target any more (what GDB said when it
        closed, or that gdb ended), None while there is no sign of it. Reads
        what is known already; it asks GDB nothing."""
        gdbmi = self.__dict__.get("_gdbmi")
        if gdbmi is None:
            return None
        connection, said = self.__dict__.get("_lost_link", (None, ""))
        if connection is gdbmi:
            return said
        process = getattr(gdbmi, "gdb_process", None)
        code = process.poll() if process is not None else None
        return f"gdb ended (exit {code})" if isinstance(code, int) else None

    def clear_stop_events(self) -> None:
        """Forget stops already seen (call before a resume)."""
        self.__dict__["_stop_events"] = []

    def take_stop(self, timeout: float) -> Optional[Dict[str, Any]]:
        """The next *stopped record, read from GDB if none is kept yet;
        None when none arrives within `timeout`. A timeout of 0 does not wait,
        but still reads what GDB has already sent: a stop that is there is
        returned, not left for a later call. Reads GDB's output only: it
        sends no command, so the target is not disturbed while it runs.
        Raises GDBLinkLost when the connection is gone and no stop is left
        to take: that is no answer about the target, not a running one."""
        events = self.__dict__.setdefault("_stop_events", [])
        deadline = time.time() + timeout
        while not events:
            remaining = max(0.0, deadline - time.time())
            try:
                # Short reads: pygdbmi keeps reading for its whole window
                # after output arrives, which would delay every stop seen.
                got = self._gdbmi.get_gdb_response(timeout_sec=min(0.02, remaining),
                                                   raise_error_on_timeout=False)
            except Exception as e:
                kind = GDBLinkLost if self.link_lost else GDBError
                raise kind(f"reading GDB output failed: {e}") from e
            self._keep_stop_events(got)
            if events:
                break
            if self.link_lost:
                raise GDBLinkLost(self.link_lost)
            if remaining <= 0:
                return None
        return events.pop(0)

    def flush_register_cache(self) -> None:
        """Drop GDB's register cache, so the next reads go to the target.
        GDB keeps register values for as long as the target is stopped; a
        register that moves while halted (a counter, on a board whose debug
        park loop retires instructions) needs a fresh read."""
        self._check_connected()
        self._execute_command('-interpreter-exec console "maintenance flush register-cache"')

    def is_core_register(self, name: str) -> bool:
        """True for the general, float and pc registers read_register and
        write_register handle; a CSR goes through read_csr and write_csr."""
        return name.lower() in self._ARCH_VALID_REGISTERS.get(self.arch, set())

    def resume(self, timeout: Optional[float] = None) -> None:
        """Send -exec-continue and return once GDB has answered it.

        GDB answers ^running when the target resumed and ^error when it
        could not (a breakpoint it could not insert, for example); that
        answer, not the threads' state, says whether the target runs. A
        target that reaches its next stop at once looks unchanged to a
        thread query, so polling for "running" cannot tell.
        """
        self.confirm_continue(self.send_continue(), timeout=timeout)

    def send_continue(self) -> List[Dict[str, Any]]:
        """Send -exec-continue without waiting for GDB's answer; hand what
        was read to confirm_continue. Lets a caller holding one connection
        per hart send every continue before reading any answer."""
        self._check_connected()
        self._resume_token = next(_MI_TOKENS)
        return self._send_only(f"{self._resume_token}-exec-continue")

    # GDB answers ^running and only then inserts the breakpoints; when an
    # insert fails it answers the same continue again with ^error ("Command
    # aborted.") and the target never runs. How long to keep reading after
    # ^running for that second answer.
    CONTINUE_ABORT_WINDOW_S = 0.05

    def confirm_continue(self, sent: List[Dict[str, Any]],
                         timeout: Optional[float] = None) -> None:
        """Read GDB's answer to a continue sent with send_continue: return
        on ^running not followed by an abort, raise GDBError on ^error or
        no answer."""
        token = getattr(self, "_resume_token", None)
        response = self._read_until_result(sent, timeout=timeout, token=token)
        for i, msg in enumerate(response):
            # Only the answer to this continue (its token) counts.
            if msg.get("type") != "result" or msg.get("token") != token:
                continue
            if msg.get("message") == "error":
                payload = msg.get("payload") or {}
                raise GDBError(f"continue refused: {payload.get('msg', payload)}")
            if msg.get("message") == "running":
                after = response[i + 1:]
                deadline = time.time() + self.CONTINUE_ABORT_WINDOW_S
                while time.time() < deadline:
                    try:
                        got = self._gdbmi.get_gdb_response(timeout_sec=0.01,
                                                           raise_error_on_timeout=False)
                    except Exception:
                        break
                    self._keep_stop_events(got)
                    after += got
                    # A stop means the target ran (and the inserts held).
                    if any(m.get("type") == "notify" and m.get("message") == "stopped"
                           for m in got):
                        break
                for m in after:
                    if (m.get("type") == "result" and m.get("token") == token
                            and m.get("message") == "error"):
                        payload = m.get("payload") or {}
                        raise GDBError(f"continue aborted after ^running: "
                                       f"{payload.get('msg', payload)}")
                return
        raise GDBError(f"no answer to -exec-continue: {response}")

    def send_interrupt(self, timeout: Optional[float] = None) -> None:
        """Ask the target to stop and return; the caller watches for the
        stop. With `timeout` the answer is read for that long; without it
        the request goes out and nothing waits."""
        self._check_connected()
        if timeout is None:
            self._send_only("-exec-interrupt")
        else:
            self._execute_command("-exec-interrupt", timeout=timeout)

    def _send_only(self, command: str) -> List[Dict[str, Any]]:
        """Write a command and read only what is already there (a short
        read: pygdbmi waits out its whole read window, and GDB's answer
        usually comes within milliseconds). No answer yet is not an error;
        the caller reads it later."""
        if not self._gdbmi:
            raise GDBError("GDB not initialized")
        try:
            response = self._gdbmi.write(command, timeout_sec=0.01,
                                         raise_error_on_timeout=False)
        except Exception as e:
            raise GDBError(f"Command failed: {command} - {e}") from e
        self._keep_stop_events(response)
        return response

    def write_csr(self, name: str, value: int) -> None:
        """Write a control and status register of the selected thread and
        read it back (e.g. the counter-control registers of a board)."""
        self._check_connected()
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError(f"bad register name {name!r}")
        response = self._execute_command(
            f'-interpreter-exec console "set ${name} = {int(value):#x}"')
        if not self._is_success(response):
            raise GDBError(f"Failed to write {name}: {response}")
        if self.read_csr(name) != int(value) & ((1 << 64) - 1):
            raise GDBError(f"{name} did not keep {int(value):#x}")

    def threads(self) -> List[Tuple[int, str, Optional[int]]]:
        """(thread id, state, pc) for every GDB thread; pc None while running."""
        out: List[Tuple[int, str, Optional[int]]] = []
        for entry in self.thread_states():
            tid, _, rest = entry.partition(":")
            state, _, addr = rest.partition("@")
            try:
                pc: Optional[int] = int(addr, 16)
            except ValueError:
                pc = None
            try:
                out.append((int(tid), state, pc))
            except ValueError:
                continue
        return out

    def get_stopped_hart(self, response: List[Dict[str, Any]]) -> Optional[int]:
        """
        Extract which hart triggered a stop from a GDB stop-reply.

        When execution stops (breakpoint, signal), QEMU's stop-reply
        carries the thread-id of the hart that caused it. This lets a
        multicore campaign confirm WHICH core hit a shared-PC
        breakpoint before injecting, and resume until the intended
        `target_core` is the one that stopped.

        Args:
            response: The GDB/MI message list from the stopping
                     command (e.g. the return of continue/interrupt or
                     a captured async *stopped notification).

        Returns:
            0-based hart index of the stopped thread, or None if no
            thread-id is present in the payload (single-core targets
            may omit it).
        """
        for msg in response:
            payload = msg.get("payload")
            # pygdbmi payloads are usually dicts, but some records carry
            # a bare string (e.g. console output). Only dicts can hold a
            # thread-id, so skip anything else defensively.
            if not isinstance(payload, dict):
                continue
            # GDB *stopped async record carries thread-id (the hart
            # that stopped) as a string. Some builds also expose
            # 'thread-id' on the result payload.
            tid = payload.get("thread-id")
            if tid is not None:
                try:
                    gdb_thread_id = int(tid)
                except (TypeError, ValueError):
                    continue
                # Translate 1-based GDB thread id back to 0-based hart.
                return max(gdb_thread_id - 1, 0)
        return None

    def read_memory(self, address: int, size: int) -> bytes:
        """
        Read memory contents.

        Args:
            address: Memory address to read from.
            size: Number of bytes to read.

        Returns:
            Memory contents as bytes.

        Raises:
            GDBError: If not connected or memory read fails.
            ValueError: If address or size is invalid.
        """
        self._check_connected()

        if address < 0:
            raise ValueError(f"Invalid address: {address:#x}")
        if size <= 0:
            raise ValueError(f"Invalid size: {size}")

        # Use GDB/MI data-read-memory-bytes
        response = self._execute_command(
            f"-data-read-memory-bytes {address:#x} {size}"
        )

        if not self._is_success(response):
            raise GDBError(f"Failed to read memory at {address:#x}")

        # Parse memory contents from response
        for msg in response:
            if msg.get("type") == "result" and msg.get("message") == "done":
                payload = msg.get("payload", {})
                memory_list = payload.get("memory", [])
                if memory_list:
                    contents = memory_list[0].get("contents", "")
                    # Convert hex string to bytes
                    return bytes.fromhex(contents)

        raise GDBError(f"No valid response when reading memory at {address:#x}")

    def write_memory(self, address: int, value: int, size: int,
                     verify: bool = False) -> None:
        """
        Write value to memory.

        Args:
            address: Memory address to write to.
            value: Value to write (integer).
            size: Size in bytes (1, 2, 4, or 8).
            verify: When True, read back the bytes after writing and
                raise GDBError if they don't match `value`. Off by
                default to avoid the extra GDB/MI round-trip on every
                write; campaign callers that want injection certainty
                set it to True (memory_campaign.py honours
                config['verify_injection'] this way).

        Raises:
            GDBError: If not connected, memory write fails, or
                verify=True and the readback doesn't match.
            ValueError: If address, value, or size is invalid.
        """
        self._check_connected()

        if address < 0:
            raise ValueError(f"Invalid address: {address:#x}")
        if size not in [1, 2, 4, 8]:
            raise ValueError(f"Invalid size (must be 1, 2, 4, or 8): {size}")

        # Validate value fits in specified size
        max_value = 2 ** (size * 8)
        if not (0 <= value < max_value):
            raise ValueError(
                f"Value {value} out of range for {size}-byte memory write"
            )

        # Convert value to bytes (little-endian for RISC-V)
        value_bytes = value.to_bytes(size, byteorder='little')
        hex_string = value_bytes.hex()

        # Use GDB/MI -data-write-memory-bytes (avoids shell-escaping issues
        # with the older "set {type} addr = val" console command, which fails
        # when curly braces are passed through -interpreter-exec console)
        response = self._execute_command(
            f"-data-write-memory-bytes {address:#x} {hex_string}"
        )

        if not self._is_success(response):
            raise GDBError(f"Failed to write memory at {address:#x}")

        # Opt-in post-write readback: prove the bytes landed at the
        # target address. Used by campaigns that need injection
        # certainty (see memory_campaign.py verify_injection path).
        if verify:
            readback = self._execute_command(
                f"-data-read-memory-bytes {address:#x} {size}"
            )
            if not self._is_success(readback):
                raise GDBError(
                    f"write_memory verify: readback failed at {address:#x}"
                )
            # Extract contents from MI result payload. Shape per
            # GDB/MI: result.payload.memory[0].contents = hex string.
            contents_hex = None
            for msg in readback:
                if msg.get("type") != "result":
                    continue
                payload = msg.get("payload", {})
                memory = payload.get("memory", [])
                if memory and isinstance(memory, list):
                    contents_hex = memory[0].get("contents")
                    break
            if contents_hex is None:
                raise GDBError(
                    f"write_memory verify: readback at {address:#x} "
                    "returned no memory payload"
                )
            try:
                readback_bytes = bytes.fromhex(contents_hex)
                readback_value = int.from_bytes(readback_bytes, byteorder="little")
            except ValueError as e:
                raise GDBError(
                    f"write_memory verify: unparseable readback hex "
                    f"{contents_hex!r}: {e}"
                )
            if readback_value != value:
                raise GDBError(
                    f"write_memory verify: readback mismatch at "
                    f"{address:#x}: wrote {value:#x}, read back "
                    f"{readback_value:#x}"
                )

    def set_breakpoint(self, location: Union[str, int], ignore_count: int = 0,
                       hardware: bool = False) -> int:
        """
        Set breakpoint at address or symbol.

        Args:
            location: Function name (str) or address (int).
            ignore_count: Number of hits to ignore before the breakpoint fires.
                With the default 0 the breakpoint fires on the first hit. With
                K>0 it fires on the (K+1)th hit (GDB MI `-break-insert -i K`).
                Used to spread breakpoint-mode injection across loop iterations:
                the same in-loop PC can be hit on a chosen iteration instead of
                always the first.

        Returns:
            Breakpoint number.

        Raises:
            GDBError: If not connected, ignore_count is negative, or breakpoint
                set fails.
        """
        self._check_connected()

        if ignore_count < 0:
            raise GDBError(f"ignore_count must be >= 0, got {ignore_count}")

        if isinstance(location, int):
            location_str = f"*{location:#x}"
        else:
            location_str = location

        # `-i K` sets the ignore-count atomically at insert time. Omit it when
        # K == 0 so the issued command is the plain -break-insert form
        # (callers and golden runs that pass no K issue the same command).
        hw = "-h " if hardware else ""
        if ignore_count > 0:
            cmd = f"-break-insert {hw}-i {ignore_count} {location_str}"
        else:
            cmd = f"-break-insert {hw}{location_str}"

        response = self._execute_command(cmd)

        if not self._is_success(response):
            raise GDBError(f"Failed to set breakpoint at {location}")

        # Extract breakpoint number
        for msg in response:
            if msg.get("type") == "result" and msg.get("message") == "done":
                payload = msg.get("payload", {})
                bkpt = payload.get("bkpt", {})
                number = bkpt.get("number")
                if number:
                    return int(number)

        raise GDBError(f"No breakpoint number returned for {location}")

    def delete_all_breakpoints(self) -> None:
        """Wipe every breakpoint in the stub.
        Used before each loadvm so no stale breakpoint (hw list entry or
        soft patch bookkeeping) survives into the restored guest."""
        self._execute_command("-break-delete")

    def delete_breakpoint(self, bp_number: int) -> None:
        """
        Delete breakpoint by number.

        Args:
            bp_number: Breakpoint number from set_breakpoint().

        Raises:
            GDBError: If not connected or deletion fails.
        """
        self._check_connected()

        response = self._execute_command(f"-break-delete {bp_number}")
        if not self._is_success(response):
            raise GDBError(f"Failed to delete breakpoint {bp_number}")

    def set_watchpoint(self, address: int, size: int, mode: str = "w") -> int:
        """
        Set a hardware watchpoint on a memory range.

        Unlike set_breakpoint (break on PC), a watchpoint breaks on DATA
        ACCESS to [address, address+size) regardless of which instruction
        performs it. GDB/MI's -break-watch takes an expression, not a raw
        address; `*(char(*)[size])address` is the standard idiom for
        watching size bytes at a runtime address without a symbol.

        Args:
            address: Memory address to watch.
            size: Number of bytes to watch.
            mode: 'w' (write, GDB `watch`), 'r' (read, GDB `rwatch`), or
                'a' (access, GDB `awatch`).

        Returns:
            Watchpoint number (same numbering space as breakpoints, per
            GDB's own -break-watch response; see delete_watchpoint).

        Raises:
            GDBError: If not connected, mode is invalid, or the watchpoint
                could not be set.
        """
        self._check_connected()

        if mode not in ("r", "w", "a"):
            raise GDBError(f"mode must be one of 'r', 'w', 'a', got {mode!r}")
        if size <= 0:
            raise GDBError(f"size must be > 0, got {size}")

        flag = {"w": "", "r": "-r ", "a": "-a "}[mode]
        expr = f"*(char(*)[{size}])({address:#x})"
        cmd = f"-break-watch {flag}{expr}"

        response = self._execute_command(cmd)

        if not self._is_success(response):
            raise GDBError(f"Failed to set watchpoint at {address:#x}")

        for msg in response:
            if msg.get("type") == "result" and msg.get("message") == "done":
                payload = msg.get("payload", {})
                wpt = payload.get("wpt") or payload.get("hw-rwpt") or payload.get("hw-awpt")
                if wpt:
                    number = wpt.get("number")
                    if number:
                        return int(number)

        raise GDBError(f"No watchpoint number returned for {address:#x}")

    def delete_watchpoint(self, wp_number: int) -> None:
        """
        Delete watchpoint by number.

        Watchpoints share GDB's breakpoint-number space, so this is
        `-break-delete` exactly like delete_breakpoint. Kept as a distinct
        method (not an alias) so campaign code reads its intent at the
        call site, and so a future GDB/protocol quirk that DOES need
        different handling has a home that doesn't touch delete_breakpoint.

        Args:
            wp_number: Watchpoint number from set_watchpoint().

        Raises:
            GDBError: If not connected or deletion fails.
        """
        self._check_connected()

        response = self._execute_command(f"-break-delete {wp_number}")
        if not self._is_success(response):
            raise GDBError(f"Failed to delete watchpoint {wp_number}")

    def continue_async(self) -> None:
        """
        Send -exec-continue and return quickly after receiving ^running ack.

        Used by timer-based injection: send continue, sleep, then interrupt.
        Uses a very short pygdbmi timeout (5ms) to get the ^running ack
        without waiting for the program to stop.

        Raises:
            GDBError: If not connected or command fails.
        """
        self._check_connected()
        if not self._gdbmi:
            raise GDBError("GDB not initialized")

        try:
            # Use minimal timeout: just enough to send command and get ^running ack.
            # Must be very short to avoid consuming *stopped notification if the
            # benchmark completes quickly.
            # Tokened, so a late ^running for it is never read as the
            # answer to a later resume (continue_execution).
            self._resume_token = next(_MI_TOKENS)
            self._gdbmi.write(
                f"{self._resume_token}-exec-continue",
                timeout_sec=0.001,
                raise_error_on_timeout=False
            )
        except Exception as e:
            raise GDBError(f"Failed to send continue: {e}") from e

    def _resume_rejection(self, records: List[Dict[str, Any]],
                          token: Optional[int]) -> Optional[str]:
        """GDB's reason for refusing the resume with this token, from any
        of its result records: GDB can answer ^running and then, when a
        breakpoint cannot be inserted, ^error for the same command."""
        if token is None:
            return None
        for m in records:
            if (m.get("type") == "result" and m.get("token") == token
                    and m.get("message") == "error"):
                payload = m.get("payload") or {}
                return str(payload.get("msg", payload) if isinstance(payload, dict) else payload)
        return None

    def start_resume(self, timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        """Send -exec-continue with an MI token and read GDB's answer to it;
        return everything read. Only a result record carrying this token is
        the answer: one with another token or with none answers an earlier
        command (a fire-and-forget continue, read late). Any ^error with
        this token is a rejected resume, and no answer within `timeout` is
        a resume GDB never acknowledged; both raise GDBError as an
        infrastructure failure. The token stays active, so an ^error for
        it that comes later, while the stop is awaited, is caught too
        (_wait_for_stop)."""
        self._check_connected()
        cmd_timeout = timeout if timeout is not None else self.timeout
        token = next(_MI_TOKENS)
        self._resume_token = token
        response = self._read_until_result(
            self._send_only(f"{token}-exec-continue"), timeout=cmd_timeout,
            token=token)
        rejected = self._resume_rejection(response, token)
        if rejected is not None:
            raise GDBError(
                f"infrastructure failure: GDB rejected the resume "
                f"(-exec-continue): {rejected}")
        if not any(m.get("type") == "result" and m.get("token") == token for m in response):
            raise GDBError(
                f"infrastructure failure: GDB did not acknowledge the "
                f"resume (-exec-continue) within {cmd_timeout}s")
        return response

    def pending_resume_rejection(self) -> Optional[str]:
        """A rejection of the active resume that GDB sent after its
        ^running, read without waiting; None when there is none."""
        token = getattr(self, "_resume_token", None)
        if token is None or not self._gdbmi:
            return None
        try:
            got = self._gdbmi.get_gdb_response(timeout_sec=0.05,
                                               raise_error_on_timeout=False)
        except Exception:
            return None
        if not isinstance(got, list):
            return None
        self._keep_stop_events(got)
        return self._resume_rejection(got, token)

    def continue_execution(self, timeout: Optional[float] = None, uart_patterns: Optional[List[str]] = None,
                           abort_patterns: Optional[List[str]] = None) -> str:
        """
        Resume execution until breakpoint or completion.

        Args:
            timeout: Optional timeout in seconds (default: self.timeout).
            uart_patterns: Optional list of UART output strings to watch for.
                          When a pattern is detected, the CPU is interrupted and
                          "uart-pattern-detected" is returned.

        Returns:
            Stop reason: "breakpoint-hit", "exited-normally", "signal-received",
                        "uart-pattern-detected", etc.

        Raises:
            GDBError: If not connected or execution fails.
        """
        self._check_connected()

        cmd_timeout = timeout if timeout is not None else self.timeout
        self._last_stop = None
        self._end_records = []
        response = self.start_resume(timeout=cmd_timeout)

        # Look for a *real* stop in the immediate response. GDB/MI emits two
        # classes of async record that pygdbmi both surface as type=="notify":
        #   - exec-async  (*stopped, *running): the execution state changed.
        #   - notify-async (=breakpoint-modified, =breakpoint-created,
        #     =thread-*, =library-*): informational; execution did NOT stop.
        # A breakpoint set with an ignore-count makes GDB emit
        # =breakpoint-modified as soon as -exec-continue resumes (the hit count
        # field changes). Only a "stopped" record (or exit, handled by
        # _wait_for_stop) is terminal; everything else is ignored so we fall
        # through and actually wait for the stop.
        #
        # A *stopped before GDB's answer to this resume belongs to an earlier
        # stop (attaching another cluster prints one): it is not where this
        # run stopped.
        token = getattr(self, "_resume_token", None)
        answered = next((i for i, m in enumerate(response)
                         if m.get("type") == "result" and m.get("token") == token), -1)
        for msg in response[answered + 1:]:
            if msg.get("type") == "notify" and msg.get("message") == "stopped":
                payload = msg.get("payload") or {}
                self._last_stop = payload
                return payload.get("reason", "stopped")

        # No immediate stop in the response: the target is running (whether or
        # not the "running" record was in this batch). Wait for the real stop.
        stop_response = self._wait_for_stop(timeout=cmd_timeout, uart_patterns=uart_patterns,
                                            abort_patterns=abort_patterns)
        return stop_response

    def describe_stop(self) -> str:
        """The signal and pc of the last stop continue_execution returned,
        for an error message: "signal SIGTRAP, pc 0x80000010". A stop seen
        without a *stopped record (the firmware_boot poll) is described by
        where the threads are."""
        stop = getattr(self, "_last_stop", None) or {}
        parts = []
        if stop.get("signal-name"):
            parts.append(f"signal {stop['signal-name']}")
        pc = (stop.get("frame") or {}).get("addr")
        if pc:
            parts.append(f"pc {pc}")
        else:
            threads = self.thread_states()
            parts.append(f"threads {' '.join(threads)}" if threads else "pc unknown")
        return ", ".join(parts)

    def stopped_at_breakpoint(self, number: Optional[int],
                              address: Optional[int] = None) -> bool:
        """Whether the last "breakpoint-hit" was breakpoint `number`.

        GDB's record names the breakpoint. The firmware_boot poll has no
        record and says "breakpoint-hit" whenever every thread is stopped,
        whatever stopped them; there a thread must be at `address`. False
        only on evidence of another stop: with nothing to go by, True."""
        hit = (getattr(self, "_last_stop", None) or {}).get("bkptno")
        if hit is not None:
            return number is None or str(hit) == str(number)
        if address is None:
            return True
        pcs = []
        for entry in self.thread_states():
            state, _, addr = entry.partition(":")[2].partition("@")
            try:
                if state == "stopped":
                    pcs.append(int(addr, 16))
            except ValueError:
                continue
        return not pcs or address in pcs

    def target_was_lost(self) -> bool:
        """Whether the last run ended with gdb losing the connection, not
        with the program's end.

        Both start with the same =thread-exited record, which is all
        _wait_for_stop needs for "exited". What follows differs: a program
        that ended has an exit code (=thread-group-exited with exit-code,
        then *stopped,reason="exited..."), a lost connection has neither and
        prints "Remote connection closed"."""
        records = list(getattr(self, "_end_records", None) or [])
        if self._gdbmi:
            try:
                records += self._gdbmi.get_gdb_response(
                    timeout_sec=0.05, raise_error_on_timeout=False) or []
            except Exception:
                pass
        for msg in records:
            payload = msg.get("payload")
            if isinstance(payload, dict) and (
                    "exit-code" in payload
                    or str(payload.get("reason", "")).startswith("exited")):
                return False
        return any(text in str(msg.get("payload", "")) for msg in records
                   for text in self._LOST_TARGET_TEXTS)

    _LOST_TARGET_TEXTS = ("Remote connection closed", "Connection reset by peer",
                          "The target is not responding")

    def interrupt_execution(self, timeout: Optional[float] = None) -> str:
        """
        Interrupt (pause) a running target.

        Sends -exec-interrupt to halt the CPU. If GDB interrupt fails (e.g.,
        on macOS where signal delivery is restricted), falls back to QMP 'stop'
        command via the QEMU controller.

        Args:
            timeout: Optional timeout in seconds for waiting for stop (default: self.timeout).

        Returns:
            Stop reason string (e.g., "signal-received", "stopped").

        Raises:
            GDBError: If not connected or interrupt fails.
        """
        self._check_connected()

        cmd_timeout = timeout if timeout is not None else self.timeout

        try:
            response = self._execute_command("-exec-interrupt", timeout=cmd_timeout)

            # Check immediate response for stopped notification
            for msg in response:
                if msg.get("type") == "notify" and msg.get("message") == "stopped":
                    payload = msg.get("payload", {})
                    return payload.get("reason", "stopped")

            # If we only got result:done, wait for the stopped notification
            for msg in response:
                if msg.get("type") == "result" and msg.get("message") == "done":
                    stop_response = self._wait_for_stop(timeout=cmd_timeout)
                    return stop_response

            return "unknown"

        except GDBError:
            # GDB interrupt failed - fall back to QMP stop (works on macOS)
            if hasattr(self, '_qemu_controller') and self._qemu_controller is not None:
                logger.warning("GDB interrupt failed, falling back to QMP stop")
                self._qemu_controller.pause_vm()
                import time
                time.sleep(0.5)
                # Drain pending GDB responses after QMP stop
                try:
                    self._gdbmi.get_gdb_response(timeout_sec=2, raise_error_on_timeout=False)
                except Exception:
                    pass
                return "qmp-stop"
            raise

    def step_instruction(self) -> None:
        """
        Execute single instruction (stepi).

        Raises:
            GDBError: If not connected or step fails.
        """
        self._check_connected()

        response = self._execute_command("-exec-step-instruction")
        if not self._is_success(response):
            raise GDBError("Failed to execute step instruction")

    def disassemble_range(self, start: int, end: int) -> List[Tuple[int, str]]:
        """Disassemble [start, end) from the loaded ELF; returns (address, text)."""
        self._check_connected()
        response = self._execute_command(
            f"-data-disassemble -s {start:#x} -e {end:#x} -- 0",
            timeout=max(self.timeout, 120),
        )
        if not self._is_success(response):
            raise GDBError(f"Failed to disassemble [{start:#x}, {end:#x})")
        for msg in response:
            if msg.get("type") == "result" and msg.get("message") == "done":
                insns = (msg.get("payload") or {}).get("asm_insns")
                if insns is None:
                    break
                return [(int(i["address"], 16), i["inst"]) for i in insns]
        raise GDBError(f"No disassembly returned for [{start:#x}, {end:#x})")

    def get_pc(self) -> int:
        """
        Get current program counter value.

        Returns:
            PC value as integer.

        Raises:
            GDBError: If not connected or PC read fails.
        """
        return self.read_register("pc")

    def _dump_registers(self) -> List[Tuple[str, str]]:
        """(name in the dump, name GDB takes) of each general-purpose register."""
        if self.arch == "arm":
            return [(f"r{i}", {13: "sp", 14: "lr", 15: "pc"}.get(i, f"r{i}")) for i in range(16)]
        if self.arch == "aarch64":
            return [(f"x{i}", f"x{i}") for i in range(31)] + [("sp", "sp")]
        return [(f"x{i}", f"x{i}") for i in range(32)]

    def dump_all_registers(self, capture_point: str = "unknown") -> Dict[str, Any]:
        """
        Dump the general-purpose registers of the architecture, and PC.

        x0-x31 on RISC-V, x0-x30 and sp on AArch64, r0-r15 on Arm (GDB calls
        r13-r15 sp, lr and pc), each as a 64-bit hex string with 0x prefix and
        16 hex digits.

        Args:
            capture_point: Description of where/when registers were captured
                          (e.g., "injection_point", "program_end", "checkpoint").

        Returns:
            Dictionary containing:
                - timestamp: ISO 8601 timestamp string
                - capture_point: The capture point description
                - pc: Program counter as 64-bit hex string
                - one entry per register: its value as a 64-bit hex string

        Raises:
            GDBError: If not connected or register read fails.

        Example:
            >>> gdb.dump_all_registers("injection_point")
            {
                'timestamp': '2026-02-05T12:34:56',
                'capture_point': 'injection_point',
                'pc': '0x0000000000010234',
                'x0': '0x0000000000000000',
                'x1': '0x00000000800001a8',
                ...
                'x31': '0x0000000012345678'
            }
        """
        from datetime import datetime

        self._check_connected()

        result = {
            'timestamp': datetime.now().isoformat(),
            'capture_point': capture_point,
        }

        # Read PC
        pc_value = self.read_register("pc")
        result['pc'] = f"0x{pc_value:016x}"

        for reg_name, gdb_name in self._dump_registers():
            try:
                reg_value = self.read_register(gdb_name)
                result[reg_name] = f"0x{reg_value:016x}"
            except (GDBError, ValueError) as e:
                # Log warning but continue with other registers
                logger.warning(f"Failed to read register {reg_name}: {e}")
                result[reg_name] = "0x????????????????"  # Placeholder for failed read

        return result

    def _execute_command(
        self,
        command: str,
        timeout: Optional[float] = None
    ) -> List[Dict[str, Any]]:
        """
        Execute GDB/MI command and return response.

        Args:
            command: GDB/MI command string.
            timeout: Optional timeout in seconds.

        Returns:
            List of response messages.

        Raises:
            GDBError: If command execution fails.
        """
        if not self._gdbmi:
            raise GDBError("GDB not initialized")

        cmd_timeout = timeout if timeout is not None else self.timeout

        # The answer is GDB's result record: read until it arrives, not for
        # a fixed window. pygdbmi's write() keeps reading 0.2 s after the
        # last output (time_to_check_for_additional_output_sec), a floor
        # under every command; on the PolarFire's four GDB connections that
        # floor was most of an injection (64 thread reads, 18 s).
        return self._read_until_result(self._send_only(command), timeout=cmd_timeout)

    def _wait_for_stop(self, timeout: float, uart_patterns: Optional[List[str]] = None,
                       abort_patterns: Optional[List[str]] = None) -> str:
        """
        Wait for stopped or exited notification after continue.

        This method handles four stop conditions:
        1. Normal GDB stop (breakpoint, signal, etc.)
        2. Program exit via GDB notification
        3. QEMU process exit (target disconnected) - when benchmark uses fim_exit()
        4. UART pattern detected - when uart_patterns is provided and a pattern
           is found in UART output, the CPU is interrupted

        Args:
            timeout: Timeout in seconds.
            uart_patterns: Optional list of UART output strings to watch for.
                          When a pattern is detected, the CPU is interrupted and
                          "uart-pattern-detected" is returned.

        Returns:
            Stop reason string:
                - "breakpoint-hit": Stopped at breakpoint
                - "exited-normally", "exited": Program exited via GDB
                - "qemu-exited": QEMU process exited (fim_exit() was called)
                - "target-disconnected": Remote target disconnected
                - "uart-pattern-detected": UART pattern matched, CPU interrupted
                - "crash-reported": an abort_patterns string on the console
                - "signal-received", "watchpoint-trigger", ...: any other
                  reason GDB gives; describe_stop() has its signal and pc
                - "stopped": GDB gave no reason

        "exited" is also what a lost connection reads as when GDB prints
        =thread-exited first (target_was_lost() tells). With firmware_boot,
        "breakpoint-hit" means only that every thread is stopped
        (stopped_at_breakpoint() tells whether it is a given breakpoint).

        Raises:
            GDBError: If timeout or error occurs.
        """
        if not self._gdbmi:
            raise GDBError("GDB not initialized")

        start_time = time.time()
        last_poll = 0.0
        while time.time() - start_time < timeout:
            # Firmware mode: some gdb builds (Debian
            # gdb-multiarch 12 + QEMU 9.2 icicle-kit multi-cluster stub)
            # never emit the *stopped async record for stops on the second
            # cluster process, but gdb's internal thread state DOES update.
            # Poll -thread-info: all threads "stopped" == machine halted at
            # our breakpoint. Throttled to 2 Hz; under mi-async the query is
            # safe while the target runs.
            if self.firmware_boot and time.time() - last_poll >= 0.5:
                last_poll = time.time()
                polled_rejection = None
                try:
                    ti = self._gdbmi.write("-thread-info", timeout_sec=3)
                    # This read also takes whatever GDB sent before the
                    # answer, such as a late ^error for the resume. Stopped
                    # threads then are the target that never ran, not a
                    # breakpoint hit.
                    polled_rejection = self._resume_rejection(
                        ti, getattr(self, "_resume_token", None))
                    if polled_rejection is not None:
                        ti = []
                    for msg in ti:
                        if msg.get("type") == "result" and \
                                isinstance(msg.get("payload"), dict):
                            threads = msg["payload"].get("threads", [])
                            if threads and all(
                                    t.get("state") == "stopped"
                                    for t in threads):
                                logger.debug(
                                    "firmware_boot: stop detected via "
                                    "-thread-info poll (no *stopped notify)"
                                )
                                return "breakpoint-hit"
                except Exception as e:
                    logger.debug(f"thread-info poll skipped: {e}")
                if polled_rejection is not None:
                    raise GDBError(
                        f"infrastructure failure: GDB rejected the resume "
                        f"(-exec-continue): {polled_rejection}")

            rejected = None
            # Check GDB responses FIRST, before QEMU exit status.
            # This prevents a race condition where QEMU exits (e.g. via WFI)
            # before we process a buffered breakpoint-hit notification from GDB.
            try:
                # Reduced timeout from 0.5s to 0.1s for faster exit detection
                responses = self._gdbmi.get_gdb_response(timeout_sec=0.1)
                # GDB refused the resume this wait belongs to (an ^error
                # with its token, after its ^running: a breakpoint it could
                # not insert). The target never ran, so no stop will come,
                # and running out the budget is not the guest's timeout.
                rejected = self._resume_rejection(
                    responses, getattr(self, "_resume_token", None))
                if rejected is not None:
                    responses = []
                for msg in responses:
                    msg_type = msg.get("type")
                    message = msg.get("message")
                    payload_str = str(msg.get("payload", ""))

                    # Log all messages for debugging
                    if msg_type in ("notify", "result", "console", "log"):
                        logger.debug(f"GDB msg: type={msg_type}, message={message}, payload={msg.get('payload', {})}")

                    # Check for target disconnection in console/log output
                    if msg_type in ("console", "log"):
                        if "Remote connection closed" in payload_str or \
                           "Connection reset by peer" in payload_str or \
                           "The target is not responding" in payload_str:
                            logger.debug("Detected target disconnect in GDB output")
                            self._connected = False
                            return "target-disconnected"

                    if msg_type == "notify":
                        if message == "stopped":
                            # Extract actual stop reason from payload
                            payload = msg.get("payload") or {}
                            self._last_stop = payload
                            self._end_records = responses
                            reason = payload.get("reason", "stopped")
                            return reason
                        elif message in ("thread-exited", "exited"):
                            # Program exited
                            self._end_records = responses
                            return "exited"
                    elif msg_type == "result":
                        # Check for exit in result messages too
                        if message == "exit":
                            self._end_records = responses
                            return "exited"
                        # Check for error indicating target disconnect
                        if message == "error":
                            error_msg = str(msg.get("payload", {}).get("msg", ""))
                            if "Remote connection closed" in error_msg or \
                               "The target is not responding" in error_msg:
                                logger.debug("Detected target disconnect in GDB error")
                                self._connected = False
                                return "target-disconnected"
            except Exception as e:
                error_str = str(e)
                logger.debug(f"GDB response error: {e}")
                # Check if exception indicates target disconnect
                if "Remote connection closed" in error_str or \
                   "Connection reset" in error_str:
                    self._connected = False
                    return "target-disconnected"

                # Check QEMU exit status IMMEDIATELY after GDB timeout
                # This enables fast detection when program crashes/exits
                if self._qemu_controller is not None:
                    exited, exit_code = self._qemu_controller.get_exit_status()
                    if exited:
                        logger.debug(f"QEMU exited with code {exit_code}")
                        self._connected = False
                        return "qemu-exited"
            if rejected is not None:
                raise GDBError(
                    f"infrastructure failure: GDB rejected the resume "
                    f"(-exec-continue): {rejected}")

            # Check if QEMU has exited AFTER processing GDB responses.
            # This ordering ensures we don't miss buffered breakpoint-hit
            # notifications when QEMU exits quickly after a breakpoint.
            if self._qemu_controller is not None:
                exited, exit_code = self._qemu_controller.get_exit_status()
                if exited:
                    logger.debug(f"QEMU exited with code {exit_code}")
                    self._connected = False  # Mark as disconnected
                    return "qemu-exited"

            # Check UART output for completion patterns (e.g., "VERIFICATION PASSED").
            # When detected, interrupt the CPU (still alive during WFI) so the caller
            # can capture observable state while the target is paused.
            if uart_patterns and self._qemu_controller is not None:
                uart_output = self._qemu_controller.get_uart_output(wait_time=0)
                for pattern in uart_patterns:
                    if pattern in uart_output:
                        logger.debug(f"UART pattern detected: '{pattern}'")
                        # Interrupt CPU so caller can read registers/memory
                        # Uses interrupt_execution which has QMP fallback for macOS
                        try:
                            self.interrupt_execution(timeout=5.0)
                        except GDBError:
                            pass
                        return "uart-pattern-detected"

            # The guest reported its own crash (crash_patterns): the outcome
            # is decided, and an OS that halts after its fatal-error report
            # would otherwise be waited on until the timeout.
            if abort_patterns and self._qemu_controller is not None:
                uart_output = self._qemu_controller.get_uart_output(wait_time=0)
                if any(p in uart_output for p in abort_patterns):
                    logger.debug("crash report seen on the console, stopping")
                    try:
                        self.interrupt_execution(timeout=5.0)
                    except GDBError:
                        pass
                    return "crash-reported"

            # No need for additional sleep since get_gdb_response already waited 0.1s

        raise GDBError(f"Timeout waiting for stop notification ({timeout}s)")

    def _read_until_result(self, response: List[Dict[str, Any]],
                           timeout: Optional[float] = None,
                           token: Optional[int] = None) -> List[Dict[str, Any]]:
        """Keep reading GDB output until a result record arrives or the
        timeout passes; return everything read. With token, only a result
        carrying that token ends the read: any other result answers an
        earlier command."""
        out = list(response)
        deadline = time.time() + (timeout if timeout is not None else self.timeout)

        def answered() -> bool:
            return any(m.get("type") == "result"
                       and (token is None or m.get("token") == token)
                       for m in out)

        while not answered() and time.time() < deadline:
            try:
                got = self._gdbmi.get_gdb_response(timeout_sec=0.02, raise_error_on_timeout=False)
            except Exception:
                break
            if not isinstance(got, list):   # pygdbmi returns a list; a stub may not
                break
            # A target that stops at once (a breakpoint right after the
            # resume point) reports it alongside the answer: keep it.
            self._keep_stop_events(got)
            out += got
        return out

    def _is_success(self, response: List[Dict[str, Any]]) -> bool:
        """
        Check if GDB/MI response indicates success.

        Args:
            response: Response message list.

        Returns:
            True if successful, False otherwise.
        """
        for msg in response:
            if msg.get("type") == "result":
                message = msg.get("message", "")
                if message in ["done", "running", "connected"]:
                    return True
                if message in ["error"]:
                    return False
        # If no explicit result, check for errors
        for msg in response:
            if msg.get("type") == "console" and "error" in msg.get("payload", "").lower():
                return False
        # Empty response or no result message means GDB did not acknowledge the command
        if not any(msg.get("type") == "result" for msg in response):
            return False
        return True

    def _parse_value(self, value_str: str) -> int:
        """
        Parse GDB value string to integer.

        Args:
            value_str: Value string from GDB (e.g., "0x1234", "42", "0x800001a8 <main+2>").

        Returns:
            Parsed integer value.

        Raises:
            ValueError: If parsing fails.
        """
        value_str = value_str.strip().strip('"')

        # Strip symbol annotations like "<main+2>" that GDB adds when symbols are loaded
        if ' <' in value_str:
            value_str = value_str.split(' <')[0]

        # Handle hex format
        if value_str.startswith("0x") or value_str.startswith("0X"):
            return int(value_str, 16)

        # Handle decimal
        try:
            return int(value_str)
        except ValueError:
            raise ValueError(f"Cannot parse value: {value_str}")

    def _check_connected(self) -> None:
        """
        Verify connection is established.

        Raises:
            GDBError: If not connected.
        """
        if not self._connected or not self._gdbmi:
            raise GDBError("Not connected to GDB server")

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit - ensures cleanup."""
        self.disconnect()
        return False
