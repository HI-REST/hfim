# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
QEMU Controller for C906 RISC-V simulation with QMP protocol support.

This module manages the QEMU process lifecycle, including startup, snapshot
management via QMP (QEMU Machine Protocol), and graceful shutdown. It provides
the foundation for fault injection by enabling checkpoint/restore functionality.
"""

import _socket
import json
import logging
import os
import select
import shutil
import uuid
import socket
import subprocess
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from fim.core import qemu_options
from fim.utils.elf_parser import ELFParser, ELFParserError

logger = logging.getLogger(__name__)


# Node name of the snapshot drive on an SD-booted board (QEMUController
# ._snapshot_devices_only).
SNAPSHOT_NODE = "fim-snap"


class QMPError(Exception):
    """Exception raised for QMP protocol errors."""
    pass


def resolve_firmware_entry(firmware_path: str,
                           firmware_entry: Union[None, int, str]) -> int:
    """Address every hart starts at for a firmware boot.

    None reads e_entry from the firmware ELF. A firmware that is not an ELF
    is refused rather than guessed at: a wrong start address boots every
    hart into memory the firmware never touched, with nothing to say so.
    """
    if firmware_entry is not None:
        return int(str(firmware_entry), 0)
    try:
        return ELFParser(firmware_path).get_entry_point()
    except ELFParserError as e:
        raise ValueError(
            f"Cannot read an entry point from firmware {firmware_path} "
            f"({e}); set firmware_entry explicitly.") from e


def qemu_kwargs_from_config(config: Dict[str, Any], default_machine: str,
                            default_cpu: str) -> Dict[str, Any]:
    """QEMUController arguments that must match between a golden and its
    campaign, from the QEMU View (fim.core.qemu_launch)."""
    from fim.core.qemu_launch import qemu_launch
    return qemu_launch(config, default_machine, default_cpu).controller_kwargs()


def alloc_free_tcp_port() -> int:
    """Return a TCP port the OS guarantees is free *right now* on loopback.

    Closed-loop allocation: bind to port 0, let the kernel pick an unused
    ephemeral port, read it back, release the socket. This is the only way to
    "know what's in use" across an arbitrary number of workers AND users on
    one host. Deterministic base-plus-index offsets can collide with a stale
    QEMU holding the port or
    with a second user whose worker-0 computes the same base. The kernel's
    allocator never hands the same port to two callers, so this is
    collision-free by construction regardless of who else is running.

    There is a small TOCTOU window between close() here and QEMU's bind(); we
    shrink it by allocating immediately before launch. SO_REUSEADDR is NOT set
    -- we want the port to be genuinely idle, not merely re-bindable.
    """
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()



def alloc_free_port_pair() -> Tuple[int, int]:
    """Two distinct kernel-allocated free ports: (gdb, qmp)."""
    gdb = alloc_free_tcp_port()
    qmp = alloc_free_tcp_port()
    while qmp == gdb:
        qmp = alloc_free_tcp_port()
    return gdb, qmp


def _close_lifeline(*ends: Any) -> None:
    for end in ends:
        end.close()


class _ContainerLaunch:
    """A container this controller asked Docker to run, until the daemon
    confirms it is gone.

    The `docker run` client inherits one end of a connected socket pair
    (the lifeline), and the controller keeps the other. The kept end reads
    end of file once no process of this launch holds the client's end any
    more, so whether a client of the launch still runs is known without its
    Popen handle or its pid: a signal can land in the launch before either
    was stored, and the client then still creates the container.

    Both ends are socket objects made by one C call (_socket.socketpair;
    the public socket.socketpair re-wraps them in Python code, a window in
    which an interrupt would drop a bare descriptor). Each object owns its
    descriptor from the moment it exists: an interrupt before this record
    is registered, or between two closes, leaves the descriptor with its
    object, which closes it when it is collected, and a close is one C call
    that also marks the object closed, so no descriptor number is ever
    closed twice. A finalizer closes both ends when the record is collected
    without close() (the controller collected with a launch still pending);
    once both ends are closed it is detached (see _disarm_if_closed).
    """

    def __init__(self) -> None:
        self.created = False
        self.clients_gone_at: Optional[float] = None
        # The `docker run` client, once Popen has returned it.
        self.client: Optional[subprocess.Popen] = None
        # No `docker` on PATH when the launch was spawned: Popen cannot have
        # started a client, whatever ended it.
        self.cli_missing = False
        self._ends = _socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self._finalizer = weakref.finalize(self, _close_lifeline, *self._ends)

    @property
    def client_end(self) -> int:
        """The descriptor the client inherits (pass_fds)."""
        return self._ends[1].fileno()

    def release_client_end(self) -> None:
        """Close this process's copy of the client's end, so only clients
        hold it."""
        self._ends[1].close()

    def clients_alive(self) -> bool:
        """Whether a process of this launch still holds the lifeline.
        Nothing ever writes to it, so a readable kept end is end of file
        (poll, not select: select refuses a descriptor at or above
        FD_SETSIZE, and a campaign process can hold that many). The kept end
        is closed once it reads end of file; the time that was first seen
        starts the CREATE_ANSWER_S window."""
        self.release_client_end()
        kept = self._ends[0]
        fd = kept.fileno()
        if fd >= 0:
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            if not poller.poll(0):
                return True
        if self.clients_gone_at is None:
            self.clients_gone_at = time.monotonic()
        kept.close()
        self._disarm_if_closed()
        return False

    def client_exited_on_its_own(self) -> bool:
        """The client exited with a status below 125: the status of the
        QEMU it ran, which `docker run` reports only after the container
        ran, or 1 for a CLI that never reached the daemon. Either way no
        create of this launch is outstanding. `docker run` keeps 125 to 127
        for its own errors, and a client ended by a signal exits with a
        negative status or 128 plus the signal (130 on SIGINT, also when the
        daemon creates the container afterwards): those prove nothing."""
        client = self.client
        if client is None:
            return False
        code = client.poll()
        return code is not None and 0 <= code < 125

    def close(self) -> None:
        # Closing an end that is already closed does nothing, so a close
        # cut short by an interrupt is completed by the next one (or the
        # finalizer).
        for end in self._ends:
            end.close()
        self._disarm_if_closed()

    def _disarm_if_closed(self) -> None:
        """Detach the finalizer once both ends are closed. Left armed, it
        runs as a weakref callback when the record is collected, and Python
        cannot raise from such a callback: a Ctrl-C landing in it would be
        printed and lost, and the campaign would go on to the next launch."""
        if self.closed:
            self._finalizer.detach()

    @property
    def closed(self) -> bool:
        return all(end.fileno() < 0 for end in self._ends)


class _QEMUExitedWhileStarting(QMPError):
    """The launched child exited before its QMP socket answered."""

class QEMUController:
    """
    Manages a QEMU C906 instance with QMP and GDB server support.

    The controller starts QEMU in stopped mode (-S) with a GDB server enabled,
    and establishes a QMP socket connection for programmatic control of
    snapshots (savevm/loadvm) and VM state.

    Example:
        >>> qemu = QEMUController(
        ...     elf_path="/path/to/benchmark.elf",
        ...     qemu_binary="/path/to/qemu-system-riscv64",
        ...     gdb_port=1234,
        ...     qmp_port=4444
        ... )
        >>> qemu.start()
        >>> qemu.savevm("checkpoint1")
        >>> # ... run benchmark ...
        >>> qemu.loadvm("checkpoint1")
        >>> qemu.stop()
    """

    # QMP protocol constants
    QMP_CONNECT_TIMEOUT = 5.0  # seconds
    QMP_COMMAND_TIMEOUT = 10.0  # seconds
    QEMU_START_TIMEOUT = 5.0   # seconds

    def __init__(
        self,
        elf_path: str,
        qemu_binary: str,
        gdb_port: int = 1234,
        qmp_port: int = 4444,
        machine: str = "virt",
        cpu: str = "c906fdv",
        memory: str = "256M",
        working_dir: Optional[str] = None,
        snapshot_file: Optional[str] = None,
        snapshot_mode: bool = False,
        plugin_path: Optional[str] = None,
        plugin_args: Optional[str] = None,
        serial_pty: bool = False,
        num_cores: int = 1,
        firmware_path: Optional[str] = None,
        firmware_entry: Union[None, int, str] = None,
        sd_image_path: Optional[str] = None,
        guest_uart_serial: Optional[str] = None,
        extra_args: Optional[List[str]] = None,
        docker_image: Optional[str] = None,
        docker_env: Optional[Dict[str, str]] = None,
        precise_stops: Optional[bool] = None,
    ):
        """
        Initialize QEMU controller.

        Args:
            elf_path: Path to the RISC-V ELF binary to execute.
            qemu_binary: Path to qemu-system-riscv64 executable.
            gdb_port: TCP port for GDB server (default: 1234).
            qmp_port: TCP port for QMP socket (default: 4444).
            machine: QEMU machine type (default: "virt").
            cpu: QEMU CPU model (default: "c906fdv").
            memory: RAM size (default: "256M").
            working_dir: Working directory for QEMU process (default: current dir).
            snapshot_file: Path to qcow2 file for snapshot storage. Required for
                          savevm/loadvm to work. Without this, snapshots silently fail.
            snapshot_mode: If True, open snapshot_file read-only (-snapshot flag).
                          Use for campaign injections to avoid modifying the golden qcow2.
            plugin_path: Optional path to QEMU TCG plugin .so file (e.g., icount_breakpoint.so).
            plugin_args: Optional plugin arguments (e.g., "output=/tmp/icount.json,fim_init_addr=0x80000608").
                        Only used if plugin_path is provided.
            serial_pty: If True, add '-serial pty' to QEMU command line. QEMU will
                       allocate a pseudo-terminal for UART I/O instead of using stdout.
                       The PTY path is available via get_serial_pty_path() after start().
            num_cores: Number of harts to launch (default 1 -> -smp 1, a
                      single-core machine). num_cores>1 launches
                      an SMP machine whose harts are addressable as GDB threads.
                      Multicore campaigns are NOT bit-exact
                      reproducible under QEMU; the campaign layer warns.
            firmware_path: Optional path to a boot FIRMWARE ELF (a
                      heterogeneous SoC e.g. PolarFire HSS). When set, QEMU
                      boots the firmware (which launches the payload embedded
                      in it on the application cores) instead of loading
                      elf_path with -kernel: the command becomes
                      `-bios none -device loader,file=<firmware>` plus a
                      per-hart loader that sets every hart's PC to the
                      firmware entry. elf_path is then the payload ELF
                      used only for symbol/section resolution (it is NOT
                      -kernel-loaded), so it need not be QEMU-bootable itself.
            firmware_entry: Where every hart starts when firmware_path is
                      set. Default None reads the firmware ELF's own
                      e_entry, so the address travels with the binary and
                      cannot drift from its linker script. An int or
                      "0x..." string overrides it (a firmware with no ELF
                      header needs one).
            sd_image_path: Optional path to a raw disk image (GPT, boot
                      partition holding an hss-payload-generator boot.bin)
                      attached as an SD card (`-drive if=sd,...`). When set
                      together with firmware_path, the firmware boots the
                      OS off this image rather than from a payload linked
                      into the firmware itself (the polarfire-u54-zephyr
                      template's real SD/GPT boot path, distinct from the
                      polarfire-u54 template's embedded-payload path - the
                      two are mutually exclusive per run).
            extra_args: Extra command-line arguments (the config's
                      qemu_args), appended last, e.g. ["-icount", "shift=auto"].
            guest_uart_serial: Optional path to a host file. When set
                      together with firmware_path, wires a SECOND UART
                      (MMUART1 on PolarFire) to this file via
                      `-chardev file,... -serial chardev:...`, in addition
                      to the firmware's own console on the first -serial.
                      Needed because on this SoC the firmware (HSS) console
                      and a Zephyr guest's own console are different
                      physical UARTs; firmware_path alone only wires the
                      first one. get_uart_output() never sees this second
                      UART's bytes (they go straight to guest_uart_serial,
                      not stdio) - read the file directly after the run.
            docker_image: same meaning as in GEM5Controller. When
                      set, qemu_binary and plugin_path are paths INSIDE this
                      image (as the hfim-sim-qemu manifest gives them, e.g.
                      /opt/qemu/bin/qemu-system-riscv64) rather than on the
                      host, and start() runs `docker run <image> <qemu_binary>
                      ...` instead of the binary directly. GDB/QMP are
                      published to the host on the same port numbers via -p,
                      so every other method (gdb_controller, _connect_qmp)
                      is unchanged: they already dial 127.0.0.1, and never
                      cared whether the far end of that socket was a native
                      process or a container's. QMP's own bind address
                      becomes 0.0.0.0 in this mode -- 127.0.0.1 inside a
                      container is the container's loopback, unreachable
                      from the host regardless of -p.
            docker_env: extra `-e KEY=VALUE` for the container (the
                      manifest's runtime.docker.env), not read from qemu_binary.

        Raises:
            FileNotFoundError: If elf_path, qemu_binary, or firmware_path
                              (when given) doesn't exist.
            ValueError: If ports are invalid.
        """
        # Validate inputs. elf_path is always a real host file: docker mode
        # mounts it into the container at the same path it has on the host
        # (see _build_docker_cmd), so this checks what will actually be
        # mounted. qemu_binary is NOT checked against the host filesystem in
        # docker mode -- it is a path INSIDE the image (per the manifest,
        # e.g. /opt/qemu/bin/qemu-system-riscv64) that this host need not
        # and generally will not have.
        if not os.path.isfile(elf_path):
            raise FileNotFoundError(f"ELF file not found: {elf_path}")
        if firmware_path is not None and not os.path.isfile(firmware_path):
            raise FileNotFoundError(f"Firmware ELF not found: {firmware_path}")
        if docker_image is None and not os.path.isfile(qemu_binary):
            raise FileNotFoundError(f"QEMU binary not found: {qemu_binary}")
        if not (1024 <= gdb_port <= 65535):
            raise ValueError(f"Invalid GDB port: {gdb_port}")
        if not (1024 <= qmp_port <= 65535):
            raise ValueError(f"Invalid QMP port: {qmp_port}")
        if gdb_port == qmp_port:
            raise ValueError("GDB and QMP ports must be different")

        self.elf_path = os.path.abspath(elf_path)
        self.qemu_binary = qemu_binary if docker_image else os.path.abspath(qemu_binary)
        self.docker_image = docker_image
        self.docker_env = dict(docker_env or {})
        self.gdb_port = gdb_port
        self.qmp_port = qmp_port
        self.machine = machine
        self.cpu = cpu
        self.memory = memory
        self.working_dir = working_dir or os.getcwd()
        # Absolute so the path QEMU is given matches the path it is
        # mounted at under the docker form (the mount is keyed on the
        # host's absolute path); harmless natively.
        self.snapshot_file = os.path.abspath(snapshot_file) if snapshot_file else snapshot_file
        self.snapshot_mode = snapshot_mode
        self.plugin_path = plugin_path
        self.plugin_args = plugin_args
        self.serial_pty = serial_pty
        if not isinstance(num_cores, int) or num_cores < 1:
            raise ValueError(f"num_cores must be a positive integer, got {num_cores!r}")
        self.num_cores = num_cores
        self.firmware_path = os.path.abspath(firmware_path) \
            if firmware_path else None
        self.firmware_entry: Optional[int] = (
            resolve_firmware_entry(self.firmware_path, firmware_entry)
            if self.firmware_path else None)
        if sd_image_path is not None and not os.path.isfile(sd_image_path):
            raise FileNotFoundError(f"SD image not found: {sd_image_path}")
        self.sd_image_path = os.path.abspath(sd_image_path) \
            if sd_image_path else None
        self.guest_uart_serial = guest_uart_serial
        # The config's qemu_args, appended last to whichever command is
        # built (e.g. ["-icount", "shift=auto"]).
        self.extra_args = [str(a) for a in (extra_args or [])]
        self.precise_stops = precise_stops
        # The file QEMU actually writes: the configured name plus this
        # process and gdb port, so parallel workers (threads of one process
        # or separate processes on one host) never share a console. Read
        # back by get_uart_output and saved per injection in output.txt.
        self._guest_console_path = None
        if guest_uart_serial:
            stem, ext = os.path.splitext(
                os.path.join(self.working_dir, guest_uart_serial))
            self._guest_console_path = f"{stem}.{os.getpid()}.{gdb_port}{ext}"
        self._guest_console_final: Optional[str] = None

        # Runtime state
        self._process: Optional[subprocess.Popen] = None
        # Unique per controller: several campaigns can share a machine,
        # and two runs must never name the same container.
        self._container_name = (
            f"hfim-qemu-{os.getpid()}-{self.qmp_port}-{uuid.uuid4().hex[:8]}")
        # Containers this controller launched whose removal the daemon has
        # not yet confirmed. stop() asks the daemon to remove only these, so
        # a stop with nothing launched (the reset before every start) costs
        # no daemon round trip, and a removal that failed is tried again
        # later.
        self._containers_pending: Dict[str, _ContainerLaunch] = {}
        self._qmp_socket: Optional[socket.socket] = None
        # The -name of the QEMU this controller launched last (start()).
        self.launch_name: Optional[str] = None
        self._qmp_buffer = b""
        # This launch's QMP reported a SHUTDOWN the guest asked for.
        self._guest_shutdown = False
        self._uart_output: List[str] = []
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_reader_thread: Optional[threading.Thread] = None
        self._stderr_lines: List[str] = []
        self._stop_reader = threading.Event()
        # Per launch: a pipe whose write end tells the readers the child has
        # ended (see _pump_lines), and whether they finished reading.
        self._reader_wake: Optional[Tuple[int, int]] = None
        self.output_complete: bool = True
        # Per launch: what stopped a reader before the end of its pipe.
        self._reader_errors: List[BaseException] = []
        self._exit_code: Optional[int] = None  # Exit code if QEMU exited
        self._serial_pty_path: Optional[str] = None
        self._serial_pty_ready = threading.Event()

    @property
    def _qmp_bind_addr(self) -> str:
        """Bind address for both the QMP socket and the gdbstub (a gdbstub
        listening on every interface would let anyone on the network attach
        to a running injection). In docker form the ports stay
        published on every host interface: the containerised GDB reaches
        them through host.docker.internal, which on Linux is the bridge
        address, not the host loopback.

        127.0.0.1 inside a container is the container's own loopback,
        unreachable from the host through a published port regardless of
        -p; bind 0.0.0.0 in docker mode so the container's port mapping
        actually reaches it. Native mode keeps the tighter 127.0.0.1."""
        return "0.0.0.0" if self.docker_image else "127.0.0.1"

    def _icount_targeted(self) -> bool:
        """True when this run must start with precise stops already on.

        The golden run loads the same plugin to COUNT instructions, and
        pays nothing for block-sized translation because it never stops
        mid-run. Only a run carrying target_icount needs the precise stop.

        A run that also carries prearm_icount turns the mode on partway
        through instead, once the plugin says the target is close, so it
        starts at full speed and pays only for the final stretch.
        """
        # Escape hatch for measuring what the precise mode costs, and for a
        # campaign that would rather have the speed than the accuracy and
        # says so. Off by default: the mode is on for a reason.
        precise = getattr(self, "precise_stops", None)
        if precise is None:
            from fim.core.qemu_launch import precise_stops_on
            precise = precise_stops_on()
        if not precise:
            return False
        args = self.plugin_args or ""
        return "target_icount=" in args and "prearm_icount=" not in args


    def _build_docker_cmd(self, inner_cmd: List[str]) -> List[str]:
        """Wrap a QEMU argv to run the binary INSIDE self.docker_image.

        Mirrors GEM5Controller._build_docker_image_cmd: only the files a
        run actually touches are mounted (the ELF, an optional snapshot
        file, an optional firmware ELF); the binary and any plugin come
        from the image, at the path the manifest gives them. GDB and QMP
        are published on the same port numbers used inside the container,
        so gdb_controller and _connect_qmp need no knowledge that the far
        end is a container rather than a native process.
        """
        cmd = [
            "docker", "run", "--rm", "-i",
            # Naming the container is what makes it killable by something
            # other than the local `docker run` process. That process
            # forwards SIGTERM, but a SIGKILL never reaches it, and the
            # container then outlives the run holding the fixed gdb and
            # qmp ports, so the next campaign cannot publish them.
            "--name", self._container_name,
            # Run as the caller, so what QEMU writes on the host (the
            # plugin's trigger and icount files, the guest console) belongs
            # to them, and the campaign can remove a trigger to release the
            # plugin's held vCPU instead of waiting out its 2 s timeout.
            *(["--user", f"{os.getuid()}:{os.getgid()}"] if hasattr(os, "getuid") else []),
            "-p", f"{self.gdb_port}:{self.gdb_port}",
            "-p", f"{self.qmp_port}:{self.qmp_port}",
        ]
        for host_path in {self.elf_path, self.snapshot_file, self.firmware_path,
                          self.sd_image_path}:
            if host_path:
                abs_path = os.path.abspath(host_path)
                # Docker creates a DIRECTORY for a bind mount whose source
                # is missing, and QEMU then reports "Is a directory" on a
                # path that looks right, which reads like a corrupt ELF
                # rather than an absent one. Say which file is missing.
                if not os.path.isfile(abs_path):
                    raise FileNotFoundError(
                        f"cannot mount {abs_path}: "
                        + ("it is a directory, not a file (a previous run "
                           "mounted it while it did not exist)"
                           if os.path.isdir(abs_path) else "no such file"))
                cmd += ["-v", f"{abs_path}:{abs_path}"]
        # A plugin writes its output to a host path named in plugin_args
        # (the icount JSON the golden run reads back afterwards). Mount
        # its DIRECTORY, since the file does not exist yet: bind-mounting
        # a missing file would have docker create it as a directory.
        for _out in self._plugin_output_dirs():
            cmd += ["-v", f"{_out}:{_out}"]
        if self._guest_console_path is not None:
            _console_dir = os.path.dirname(self._guest_console_path)
            cmd += ["-v", f"{_console_dir}:{_console_dir}"]
        for k, v in self.docker_env.items():
            cmd += ["-e", f"{k}={v}"]
        cmd.append(self.docker_image)
        cmd.extend(inner_cmd)
        return cmd

    def _plugin_output_dirs(self) -> List[str]:
        """Host directories a plugin will write into, from plugin_args.

        plugin_args is a comma-separated key=value string; any value that
        looks like a path gets its parent directory mounted so the file
        the plugin creates lands on the host, where the run reads it back.
        """
        dirs = []
        for part in (self.plugin_args or "").split(","):
            _, _, value = part.partition("=")
            value = value.strip()
            if not value or "/" not in value:
                continue
            parent = os.path.dirname(os.path.abspath(value))
            if os.path.isdir(parent) and parent not in dirs:
                dirs.append(parent)
        return dirs

    def _build_qemu_command(self) -> List[str]:
        """
        Build the QEMU command-line argument vector.

        Kept out of start() so the exact flags (notably -smp for
        multicore) can be unit-tested without launching a
        process. Pure function of self; no side effects.
        """
        # Firmware boot (heterogeneous SoC, e.g. PolarFire). The
        # machine boots the firmware ELF, which launches the payload embedded
        # in it on the application cores. This is a structurally different
        # command from the virt -kernel path, so it short-circuits here.
        if self.firmware_path is not None:
            return self._build_firmware_boot_command()

        cmd = [
            self.qemu_binary,
            "-machine", self.machine,
            "-cpu", self.cpu,
            "-m", self.memory,
        ]
        # An icount injection names one instruction, and QEMU can only
        # honour a pending stop at the end of a translation block. A hot
        # loop is one block that jumps to itself, so every stop lands on
        # its first instruction: measured on mmult, 13 of 14 injections
        # reported the same PC although the 13 loop instructions each run
        # 4096 times. One instruction per block makes the block boundary
        # and the targeted instruction the same place. The instruction
        # count is unchanged (the plugin counts instructions, not blocks),
        # so a seed still replays.
        #
        # What it costs, emulation only, median of five with the plugin
        # loaded: 7ms becomes 11ms at 60k instructions, and 617ms becomes
        # 1071ms at 69M. So the mode really is most of twice the work.
        #
        # It disappears anyway in a campaign of short benchmarks. A whole
        # fibonacci injection takes 11.8s, of which emulating its 1162
        # instructions is single-digit milliseconds; the rest is bringing a
        # simulator up, stopping it through GDB and tearing it down. Timed
        # end to end, three injections came to 35.07s and 35.08s precise
        # against 35.12s and 35.16s not, a difference of under 0.2%, while
        # the stops went from three distinct addresses to the same one
        # three times. On that scale there is no trade to make.
        if self._icount_targeted():
            cmd += ["-accel", "tcg,one-insn-per-tb=on"]
        # -bios none disables OpenSBI firmware (RISC-V only).
        # aarch64 virt has no "none" BIOS - omit the flag entirely.
        if "riscv" in self.qemu_binary:
            cmd += ["-bios", "none"]
            # RISC-V virt defaults to a single hart, so the single-core
            # path (num_cores==1) emits no -smp flag at all. Only add
            # -smp N for a genuine multicore machine.
            if self.num_cores > 1:
                cmd += ["-smp", str(self.num_cores)]
        else:
            # aarch64 virt defaults to multi-core; FIM forces it to 1.
            # Honor num_cores when >1, else 1.
            cmd += ["-smp", str(self.num_cores) if self.num_cores > 1 else "1"]
        # When serial_pty is enabled, route UART0 (serial0) to a PTY.
        # -nographic implies "-serial mon:stdio" by default, but an explicit
        # "-serial pty" overrides that, making serial0 the PTY.
        # We also add "-monitor none" to keep QEMU's monitor off stdio.
        if self.serial_pty:
            cmd += [
                "-nographic",
                "-monitor", "none",
                "-serial", "pty",
                "-kernel", self.elf_path,
                "-S",
                "-gdb", f"tcp:{self._qmp_bind_addr}:{self.gdb_port}",
                "-qmp", f"tcp:{self._qmp_bind_addr}:{self.qmp_port},server,wait=off",
            ]
        else:
            cmd += [
                "-nographic",
                "-kernel", self.elf_path,
                "-S",
                "-gdb", f"tcp:{self._qmp_bind_addr}:{self.gdb_port}",
                "-qmp", f"tcp:{self._qmp_bind_addr}:{self.qmp_port},server,wait=off",
            ]

        # Add qcow2 block device for snapshot storage (required for savevm/loadvm)
        if self.snapshot_file:
            cmd.extend([
                "-drive", f"if=none,id=snap,file={self.snapshot_file},format=qcow2",
            ])

        # Add -snapshot flag for read-only mode (campaign injections)
        if self.snapshot_mode:
            cmd.append("-snapshot")

        # Add TCG plugin if configured (e.g., icount_breakpoint.so for instruction counting)
        if self.plugin_path:
            if self.plugin_args:
                plugin_spec = f"{self.plugin_path},{self.plugin_args}"
            else:
                plugin_spec = self.plugin_path
            cmd.extend(["-plugin", plugin_spec])

        cmd += self._args_with_plugin_log(self.extra_args)
        return cmd

    def _build_firmware_boot_command(self) -> List[str]:
        """
        Build the QEMU command for a firmware boot (heterogeneous
        SoC like PolarFire). The firmware ELF (self.firmware_path, the HSS)
        is loaded as the boot image; it initialises the SoC and launches the
        payload embedded in it on the application cores. Per-hart loaders
        start every hart at the firmware entry. No -kernel and no -cpu (the machine defines its own
        heterogeneous cores). This launch boots a U54 payload.
        """
        cmd = [
            self.qemu_binary,
            "-machine", self.machine,
            "-m", self.memory,
            "-nographic",
            "-bios", "none",
        ]
        # A heterogeneous SoC has a fixed hart count (PolarFire: 5 = E51 + 4
        # U54); num_cores names how many the campaign addresses. Emit -smp for
        # the whole SoC so every hart exists as a GDB thread in its cluster.
        if self.num_cores > 1:
            cmd += ["-smp", str(self.num_cores)]
        # Load the firmware, then point every hart (E51 + U54s on
        # PolarFire) at its entry: the HSS parks the U54s in its own
        # crt.S and only later hands them the payload, so a U54 started
        # anywhere else never joins the boot. The address is whatever the
        # firmware was linked for (see resolve_firmware_entry), not a
        # board constant - the same HSS source links at 0x80000000 or
        # 0x08000000 depending on the template's patch. A guest OS's own
        # load address is applied later by the firmware, not here.
        cmd += ["-device", f"loader,file={self.firmware_path}"]
        if self.sd_image_path is not None:
            # snapshot=on: writes go to a throwaway overlay, so a fault that
            # makes the guest write the card cannot leak into the next
            # injection, and parallel runs can share one image without
            # fighting over its write lock.
            cmd += ["-drive", f"if=sd,file={self.sd_image_path},format=raw,snapshot=on"]
        for n in range(self.num_cores):
            cmd += ["-device", f"loader,addr=0x{self.firmware_entry:x},cpu-num={n}"]
        # UART off by default (the embedded-payload path is bare-metal; UART
        # would race the boot poll). An SD-booted guest OS (e.g. Zephyr) has
        # a real console worth capturing, so route the firmware's own first
        # UART to stdio there instead of nulling it.
        cmd += ["-serial", "mon:stdio" if self.sd_image_path is not None else "null"]
        # A guest OS's console can be a SECOND, physically distinct UART
        # from the firmware's own (e.g. PolarFire: HSS on MMUART0, Zephyr on
        # MMUART1) - wire it to a file so it doesn't fight stdio for the
        # first -serial slot.
        if self._guest_console_path is not None:
            os.makedirs(os.path.dirname(self._guest_console_path), exist_ok=True)
            self._guest_console_final = None
            cmd += ["-chardev", f"file,id=fim_guest_uart,path={self._guest_console_path}",
                    "-serial", "chardev:fim_guest_uart"]
        cmd += [
            "-S",
            "-gdb", f"tcp:{self._qmp_bind_addr}:{self.gdb_port}",
            "-qmp", f"tcp:{self._qmp_bind_addr}:{self.qmp_port},server,wait=off",
            "-no-reboot",
        ]
        if self.snapshot_file:
            # Named, so a snapshot on an SD-booted board can be confined to
            # this drive (see _snapshot_devices_only).
            node = f",node-name={SNAPSHOT_NODE}" if self.sd_image_path is not None else ""
            cmd += ["-drive",
                    f"if=none,id=snap,file={self.snapshot_file},format=qcow2{node}"]
        if self.snapshot_mode:
            cmd.append("-snapshot")
        if self.plugin_path:
            plugin_spec = (f"{self.plugin_path},{self.plugin_args}"
                           if self.plugin_args else self.plugin_path)
            cmd += ["-plugin", plugin_spec]
        cmd += self._args_with_plugin_log(self.extra_args)
        return cmd

    def _args_with_plugin_log(self, extra_args: List[str]) -> List[str]:
        """extra_args, with the plugin's messages kept in QEMU's log.

        QEMU prints a plugin's messages (qemu_plugin_outs) only when its log
        mask has `plugin`, and they are evidence the run reads: the icount
        plugin's hang cutoff and witness lines. QEMU keeps only the last -d
        it is given, so the campaign's last -d (in either spelling, see
        qemu_options) is not overridden but extended with `plugin`; without
        one, `-d plugin` is added. The log then goes
        to this launch's stderr, never to the guest's output.

        A campaign that names its own log file (-D, or --D: QEMU takes both)
        gets its arguments unchanged: the plugin's messages would go to that file, which can
        be the guest's output channel (-D /dev/stdout puts them in the
        UART and makes a false SDC), and HFIM does not read it as
        evidence (workers can share it, QEMU expands a %d in its name, and
        under Docker it can be private to the container). The plugin's
        witness file, its marker and its own stderr carry the evidence
        instead (see _check_cutoff_signal)."""
        args = list(extra_args)
        if not self.plugin_path or self._has_log_file(args):
            return args
        mask = qemu_options.last(args, "d")
        if mask is None:
            return ["-d", "plugin"] + args
        if mask.value is None or "plugin" in mask.value.split(","):
            return args  # QEMU refuses a -d without its argument
        return qemu_options.with_value(args, mask, mask.value + ",plugin")

    @staticmethod
    def _has_log_file(args: List[str]) -> bool:
        """True when args name a QEMU log file (-D or --D)."""
        return qemu_options.given(args, "D")

    def _plugin_arg(self, key: str) -> Optional[str]:
        for part in (self.plugin_args or "").split(","):
            name, sep, value = part.partition("=")
            if sep and name.strip() == key:
                return value.strip()
        return None

    def _check_cutoff_signal(self) -> None:
        """Refuse a launch whose hang cutoff HFIM could not see.

        The plugin reports a cutoff in its witness file, in its marker file
        (hang_trigger), and on QEMU's log. With a campaign's -D the log
        goes to a file HFIM does not read, and a plugin without the witness
        (an image built before it) then has only the marker. A marker whose
        directory does not exist on the host is never written (under Docker
        it is not mounted either), so a cutoff would end the run like a
        clean exit and classify as masked. Such a launch fails here, as an
        infrastructure failure, instead of reading the log."""
        if not self.plugin_path or not self._plugin_arg("hang_icount"):
            return
        if self._plugin_arg("witness") or not self._has_log_file(self.extra_args):
            return
        marker = self._plugin_arg("hang_trigger")
        parent = os.path.dirname(os.path.join(self.working_dir or os.getcwd(), marker)) if marker else ""
        if marker and parent and os.path.isdir(parent) and os.access(parent, os.W_OK):
            return
        raise RuntimeError(
            "infrastructure failure: hang cutoff unverifiable: the QEMU log "
            "goes to the campaign's -D file, the plugin has no stop witness, "
            + (f"and its marker directory {parent!r} is not writable"
               if marker else "and it has no marker (hang_trigger)"))

    def start(self) -> None:
        """
        Start QEMU process with GDB server and QMP socket.

        The process starts in stopped mode (-S), waiting for GDB to connect
        and continue execution.

        A start that does not complete, whatever ends it (a failed
        readiness check, or a KeyboardInterrupt or a handler's exception at
        any point of the launch), runs stop() before the exception leaves:
        the controller owns the launch from before its client exists, so
        nothing it started outlives the failed start.

        Raises:
            RuntimeError: If QEMU is already running or fails to start.
            QMPError: If QMP connection fails.
        """
        if self._process is not None:
            raise RuntimeError("QEMU is already running")
        self._check_cutoff_signal()

        # Build QEMU command line. Every launch carries a name of its own,
        # last so nothing in extra_args overrides it: _connect_qmp reads it
        # back (query-name) before sending any command, so a QMP client that
        # reached some other QEMU on this port (a concurrent campaign, a
        # stale container) fails the start instead of driving that machine.
        cmd = self._build_qemu_command()
        self.launch_name = f"hfim-{uuid.uuid4().hex[:16]}"
        cmd += ["-name", self.launch_name]
        if self.docker_image:
            # A container name per launch too: `--rm` removes the previous
            # one asynchronously, and reusing its name while it is still
            # being removed makes `docker run` exit 125.
            self._container_name = (
                f"hfim-qemu-{os.getpid()}-{self.launch_name[5:]}")
            cmd = self._build_docker_cmd(cmd)

        try:
            self._launch(cmd)
        except BaseException:
            self._stop_after_failed_start()
            raise

    def _stop_after_failed_start(self) -> None:
        """stop() for a start that did not complete, called while the
        exception that ended it is handled. A cleanup error must not replace
        that exception (a KeyboardInterrupt turned into a RuntimeError is
        retried as a failed boot), so an Exception from stop() is logged and
        the caller re-raises the original. A KeyboardInterrupt or other
        BaseException during cleanup does propagate (chained to the
        original): it is a new request to stop, not a cleanup error. The
        names stop() did not settle stay for the next stop()."""
        try:
            self.stop()
        except Exception:
            logger.warning("cleanup after a failed QEMU start failed",
                           exc_info=True)

    def _launch(self, cmd: List[str]) -> None:
        """Spawn QEMU (or its `docker run` client) and wait until it is
        ready. start() runs stop() on any exception from here."""
        # Use unbuffered binary mode to capture early output like PTY path
        from fim.utils.coredump import disable_core_dumps
        disable_core_dumps()
        # A container is owned before its client exists: its name is
        # registered first, and the client inherits the launch's lifeline,
        # so stop() can tell whether a client may still create it even if
        # an interrupt lands before the Popen handle is stored.
        launch = None
        spawn_kwargs: Dict[str, Any] = dict(
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.working_dir,
            bufsize=0,  # Unbuffered
        )
        if self.docker_image:
            launch = _ContainerLaunch()
            self._containers_pending[self._container_name] = launch
            launch.cli_missing = shutil.which(cmd[0]) is None
            spawn_kwargs["pass_fds"] = (launch.client_end,)
        try:
            # Stored by the same one-line statement: a stop() after an
            # interrupt at any later line ends this client and closes its
            # pipes.
            self._process = subprocess.Popen(cmd, **spawn_kwargs)
        except BaseException as e:
            # Popen ended without returning a handle. The name is dropped
            # at once only when no client can exist: Popen itself reported
            # that the fork or the exec failed (an OSError; it reaps a child
            # whose exec failed), or there was no `docker` to run, and
            # nothing holds the lifeline. A missing docker binary then costs
            # no daemon call per failed start. Anything else (an interrupt,
            # a handler's exception) may have landed after the client sent
            # its create, even if that client has exited since: the name
            # stays, and stop() settles it with the daemon.
            if (launch is not None
                    and (isinstance(e, OSError) or launch.cli_missing)
                    and not launch.clients_alive()):
                self._forget_container(self._container_name)
            if isinstance(e, Exception):
                raise RuntimeError(f"Failed to start QEMU: {e}") from e
            raise
        finally:
            if launch is not None:
                launch.client = self._process
                launch.release_client_end()

        # One controller serves every injection of a campaign (and of a
        # parallel worker), so the UART buffer must start empty per boot.
        # Otherwise a detection string or completion pattern printed by an
        # earlier injection is still in get_uart_output() for this one.
        self._uart_output = []
        self._stderr_lines = []
        self._exit_code = None

        # Start the readers before anything waits, so they capture early
        # output (e.g., the PTY path printed during QEMU startup)
        self._stop_reader.clear()
        self._serial_pty_path = None
        self._serial_pty_ready.clear()

        # Each reader keeps its own launch's pipe and buffer until it reaches
        # EOF, so a reader still draining one boot never writes into the
        # next boot's buffer.
        self._close_reader_wake()
        self._reader_wake = os.pipe()
        self.output_complete = True
        self._reader_errors = []
        wake_fd = self._reader_wake[0]
        self._reader_thread = threading.Thread(
            target=self._read_output_thread,
            args=(self._process.stdout, self._uart_output),
            kwargs={"wake_fd": wake_fd, "errors": self._reader_errors},
            daemon=True)
        self._reader_thread.start()

        self._stderr_reader_thread = threading.Thread(
            target=self._read_stderr_thread,
            args=(self._process.stderr, self._stderr_lines),
            kwargs={"wake_fd": wake_fd, "errors": self._reader_errors},
            daemon=True)
        self._stderr_reader_thread.start()

        # Readiness is QMP answering with this launch's name
        # (_connect_qmp), not a fixed wait: it polls the child on every
        # failed attempt, so a QEMU that dies while starting fails the start
        # at once with its own exit code and stderr.
        try:
            self._connect_qmp()
        except _QEMUExitedWhileStarting as e:
            raise RuntimeError(str(e)) from e
        except Exception as e:
            raise QMPError(f"Failed to establish QMP connection: {e}") from e
        if launch is not None:
            # QMP answered with this launch's name from inside the
            # container, so the daemon created it: stop() need not wait for
            # a create any more, and the lifeline is no longer needed.
            launch.created = True
            launch.close()

        # If serial PTY mode, discover PTY path via QMP query-chardev
        if self.serial_pty:
            pty_path = self._discover_serial_pty()
            if pty_path:
                self._serial_pty_path = pty_path
                self._serial_pty_ready.set()
            else:
                # Fallback: check if stdout/stderr reader found it
                if not self._serial_pty_ready.wait(timeout=2.0):
                    raise RuntimeError(
                        "QEMU did not report serial PTY path. "
                        "Check that -serial pty is supported."
                    )

    def _connect_qmp(self) -> None:
        """
        Establish QMP socket connection and negotiate capabilities.

        Raises:
            QMPError: If connection or capability negotiation fails.
        """
        # Connect to QMP port with retry
        # QEMU has to start, and under Docker that means pulling the
        # container up first. Two seconds covers an idle machine and
        # nothing else: a loaded one, a cold image or a slow disk pushes
        # first response past ten seconds, and the run then fails saying
        # the connection was refused rather than that it gave up early.
        #
        # Each attempt gets a FRESH socket. A socket whose connect() failed
        # is spent: on macOS every later connect() on it raises EINVAL
        # whatever the port is doing, so reusing one turns "not up yet" into
        # a permanent failure and the remaining retries are a formality.
        # The greeting is part of the same wait. Under Docker the published
        # port is held by the daemon's proxy, which accepts a connection
        # before QEMU inside the container is listening: the connect then
        # succeeds and the socket closes with nothing on it. Treating that
        # as a failed attempt rather than a fatal error is what makes the
        # retry cover the case it exists for.
        #
        # The whole wait has one deadline: every retry's pause plus one
        # connect budget. A greeting must arrive whole within the connect
        # budget, however it is split, and the receive polls our child, so
        # a peer that holds the port and dribbles bytes (another QEMU, a
        # stale proxy) cannot keep a launch that has died waiting.
        greeting = None
        from fim.core.qemu_launch import qmp_retries
        max_retries = qmp_retries()
        ready_by = time.monotonic() + max_retries * 0.2 + self.QMP_CONNECT_TIMEOUT
        for attempt in range(max_retries):
            try:
                self._qmp_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                self._qmp_socket.settimeout(self.QMP_CONNECT_TIMEOUT)
                self._qmp_socket.connect(("127.0.0.1", self.qmp_port))
                self._qmp_buffer = b""
                self._guest_shutdown = False
                greeting = self._qmp_receive(
                    timeout=max(0.0, min(self.QMP_CONNECT_TIMEOUT,
                                         ready_by - time.monotonic())),
                    child=self._process)
                if "QMP" not in greeting:
                    raise QMPError(f"Invalid QMP greeting: {greeting}")
                break
            except (ConnectionRefusedError, OSError, QMPError) as e:
                try:
                    self._qmp_socket.close()
                except OSError:
                    pass
                # A child that has exited will never answer: stop retrying
                # now instead of spending every remaining attempt on it.
                if self._process is not None and self._process.poll() is not None:
                    self._join_readers(deadline=2.0)
                    err = "".join(self._stderr_lines)[-400:]
                    raise _QEMUExitedWhileStarting(
                        f"QEMU process exited immediately with code "
                        f"{self._process.returncode} (QMP port {self.qmp_port})"
                        f"\nstderr: {err!r}") from e
                if attempt == max_retries - 1 or time.monotonic() >= ready_by:
                    raise QMPError(
                        f"QMP did not answer after {attempt + 1} attempts") from e
                time.sleep(0.2)

        # Execute qmp_capabilities command
        try:
            result = self._qmp_command("qmp_capabilities")
            if "return" not in result:
                raise QMPError(f"qmp_capabilities failed: {result}")
        except Exception as e:
            raise QMPError(f"Failed to negotiate QMP capabilities: {e}") from e
        self._check_launch_identity()

    def _check_launch_identity(self) -> None:
        """The QMP peer must be the QEMU this controller launched.

        A published port can answer for another machine: a concurrent
        campaign's QEMU, or a container left from an earlier run, while
        ours died binding the port (docker exits 125 with "port is already
        allocated"). Commands sent there would quit or resume someone
        else's run. The name given at launch is the proof; our own process
        must also still be alive. Either failing is a start failure, which
        the caller retries on fresh ports.
        """
        expected = getattr(self, "launch_name", None)
        if not expected:
            return
        try:
            got = (self._qmp_command("query-name").get("return") or {}).get("name")
        except Exception as e:
            raise QMPError(f"query-name failed: {e}") from e
        if got != expected:
            raise QMPError(
                f"port {self.qmp_port} answers for another QEMU "
                f"(name {got!r}, launched {expected!r})")
        if self._process is not None and self._process.poll() is not None:
            raise QMPError(
                f"QEMU exited with code {self._process.returncode} while "
                f"starting (QMP port {self.qmp_port})")

    def _qmp_receive(self, timeout: float = 10.0,
                     child: Optional[subprocess.Popen] = None) -> Dict[str, Any]:
        """
        Receive and parse a QMP response.

        Args:
            timeout: Seconds the whole message may take to arrive, however
                many pieces it comes in (default 10s).
            child: A process that must stay alive while this waits (the
                QEMU being started); its exit ends the wait at once.

        Returns:
            Parsed JSON response as dictionary.

        Raises:
            QMPError: If receive fails, times out, or JSON is invalid.
        """
        if self._qmp_socket is None:
            raise QMPError("QMP socket not connected")

        import select

        deadline = time.monotonic() + timeout
        try:
            # Check buffer first for leftover data from previous recv
            while b'\n' not in self._qmp_buffer:
                if child is not None and child.poll() is not None:
                    raise QMPError(
                        f"QEMU exited with code {child.returncode} while "
                        f"waiting for QMP")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise QMPError("timed out")
                wait = min(remaining, 0.1) if child is not None else remaining
                ready, _, _ = select.select([self._qmp_socket], [], [], wait)
                if not ready:
                    continue
                chunk = self._qmp_socket.recv(4096)
                if not chunk:
                    raise QMPError("QMP socket closed unexpectedly")
                self._qmp_buffer += chunk

            # Parse first complete JSON object, keep remainder in buffer
            line, self._qmp_buffer = self._qmp_buffer.split(b'\n', 1)
            message = json.loads(line.decode('utf-8'))
            self._note_guest_shutdown(message)
            return message
        except json.JSONDecodeError as e:
            raise QMPError(f"Invalid QMP JSON response: {e}") from e
        except QMPError:
            raise
        except Exception as e:
            raise QMPError(f"QMP receive error: {e}") from e

    def _note_guest_shutdown(self, message: Any) -> None:
        if (isinstance(message, dict) and message.get("event") == "SHUTDOWN"
                and (message.get("data") or {}).get("guest") is True):
            self._guest_shutdown = True

    def guest_shutdown_reported(self, wait: float = 1.0) -> Optional[bool]:
        """Whether this launch's QEMU said, over QMP, that the guest asked
        it to stop (a SHUTDOWN event with guest true, sent before it exits:
        the test device's pass or fail code, fim_exit). A QEMU that was
        killed, crashed or was ended by the icount plugin's _exit sends no
        such event. Reads what is left on the QMP socket, for at most
        `wait` seconds or until it closes. None when there is no QMP
        connection to read, so nothing can be said."""
        if self._guest_shutdown:
            return True
        sock = self._qmp_socket
        if sock is None:
            return None
        import select
        data = self._qmp_buffer
        deadline = time.monotonic() + wait
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                ready, _, _ = select.select([sock], [], [], remaining)
                if not ready:
                    break
                chunk = sock.recv(65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass
        self._qmp_buffer = b""
        for line in data.split(b"\n"):
            try:
                self._note_guest_shutdown(json.loads(line.decode("utf-8")))
            except (ValueError, UnicodeDecodeError):
                continue
        return self._guest_shutdown

    def _qmp_command(self, command: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Send a QMP command and wait for response, skipping async events.

        Args:
            command: QMP command name (e.g., "savevm", "stop").
            arguments: Optional command arguments.

        Returns:
            QMP response dictionary.

        Raises:
            QMPError: If command fails or response indicates error.
        """
        if self._qmp_socket is None:
            raise QMPError("QMP socket not connected")

        # Build command
        cmd = {"execute": command}
        if arguments:
            cmd["arguments"] = arguments

        # Send command
        try:
            cmd_json = json.dumps(cmd) + "\n"
            self._qmp_socket.sendall(cmd_json.encode('utf-8'))
        except Exception as e:
            raise QMPError(f"Failed to send QMP command: {e}") from e

        return self._qmp_await_response(command)

    def _qmp_await_response(self, command: str) -> Dict[str, Any]:
        """Read the reply to the command just sent, skipping async events."""
        # Receive response - skip async events until we get return/error
        for _ in range(20):
            response = self._qmp_receive(timeout=30.0)
            if "return" in response or "error" in response:
                break
        else:
            raise QMPError(f"No command response after skipping events for '{command}'")

        # Check for error
        if "error" in response:
            error_msg = response["error"].get("desc", str(response["error"]))
            raise QMPError(f"QMP command '{command}' failed: {error_msg}")

        return response

    def _snapshot_devices_only(self) -> bool:
        """An SD-booted board (PolarFire) attaches its card with
        snapshot=on, a throwaway overlay QEMU counts as a snapshot device.
        HMP savevm writes the snapshot into it too, and loadvm in the next
        QEMU, whose overlay is new, fails with "does not exist in one or
        more devices". There the snapshot goes into the snapshot drive
        only, through the QMP snapshot jobs (QEMU 6.0 or later)."""
        return bool(self.snapshot_file) and self.sd_image_path is not None

    def _snapshot_job(self, kind: str, name: str, timeout: float = 600.0) -> None:
        """Run snapshot-save or snapshot-load on the snapshot drive alone
        and wait for the job to conclude."""
        if not name or not isinstance(name, str):
            raise ValueError("Snapshot name must be a non-empty string")
        job = f"fim-{kind}-{uuid.uuid4().hex[:8]}"
        self._qmp_command(f"snapshot-{kind}", {
            "job-id": job, "tag": name,
            "vmstate": SNAPSHOT_NODE, "devices": [SNAPSHOT_NODE]})
        deadline = time.time() + timeout
        while True:
            jobs = self._qmp_command("query-jobs").get("return") or []
            mine = next((j for j in jobs if j.get("id") == job), None)
            if mine is None:
                raise QMPError(f"snapshot-{kind} '{name}': job {job} disappeared")
            if mine.get("status") == "concluded":
                error = mine.get("error")
                self._qmp_command("job-dismiss", {"id": job})
                if error:
                    raise QMPError(f"snapshot-{kind} '{name}' failed: {error}")
                return
            if time.time() > deadline:
                raise QMPError(f"snapshot-{kind} '{name}': no result in {timeout:.0f}s")
            time.sleep(0.05)

    def savevm(self, name: str) -> None:
        """
        Create a named snapshot of VM state.

        Args:
            name: Snapshot name (must be unique).

        Raises:
            QMPError: If snapshot creation fails.
            ValueError: If name is empty or invalid.
        """
        if not name or not isinstance(name, str):
            raise ValueError("Snapshot name must be a non-empty string")

        if self._snapshot_devices_only():
            self._snapshot_job("save", name)
            return
        # Use human-monitor-command for savevm (not all QEMU versions support native QMP savevm)
        try:
            result = self._qmp_command(
                "human-monitor-command",
                {"command-line": f"savevm {name}"}
            )
            # Check response - savevm returns empty string on success
            if "return" not in result:
                raise QMPError(f"savevm '{name}': unexpected QMP response (no 'return' key): {result}")
            return_value = result["return"].strip()
            if return_value and "error" in return_value.lower():
                raise QMPError(f"savevm failed: {return_value}")
        except QMPError:
            raise
        except Exception as e:
            raise QMPError(f"Failed to create snapshot '{name}': {e}") from e

    def set_one_insn_per_tb(self, enabled: bool) -> None:
        """Turn one-instruction-per-block translation on or off mid-run.

        Grouping instructions into blocks is what makes emulation fast, and
        it is also why a stop lands at the end of a block rather than on the
        instruction that was asked for. Starting QEMU with the mode on costs
        roughly a quarter of the run time on every instruction, including the
        long stretch before the injection point that nobody is stopping in.

        Switching it on only near the target keeps both properties. The
        instruction count does not move when the mode changes, because the
        plugin counts each instruction rather than each block, so a seed
        still picks the same targets either way.

        There is no QMP command for this, and the older `singlestep` spelling
        was removed, so it goes through the human monitor.
        """
        word = "on" if enabled else "off"
        try:
            result = self._qmp_command(
                "human-monitor-command",
                {"command-line": f"one-insn-per-tb {word}"}
            )
        except Exception as e:
            raise QMPError(f"one-insn-per-tb {word} failed: {e}") from e
        # HMP answers with an empty string when it worked, and with the
        # complaint itself when it did not.
        said = (result.get("return") or "").strip()
        if said:
            raise QMPError(f"one-insn-per-tb {word}: {said}")

    def loadvm(self, name: str) -> None:
        """
        Restore VM state from a named snapshot.

        Args:
            name: Snapshot name to restore.

        Raises:
            QMPError: If snapshot restoration fails.
            ValueError: If name is empty or invalid.
        """
        if not name or not isinstance(name, str):
            raise ValueError("Snapshot name must be a non-empty string")

        if self._snapshot_devices_only():
            self._snapshot_job("load", name)
            return
        # Use human-monitor-command for loadvm
        try:
            result = self._qmp_command(
                "human-monitor-command",
                {"command-line": f"loadvm {name}"}
            )
            # Check response
            if "return" not in result:
                raise QMPError(f"loadvm '{name}': unexpected QMP response (no 'return' key): {result}")
            return_value = result["return"].strip()
            if return_value and "error" in return_value.lower():
                raise QMPError(f"loadvm failed: {return_value}")
        except QMPError:
            raise
        except Exception as e:
            raise QMPError(f"Failed to restore snapshot '{name}': {e}") from e

    def _pump_lines(self, stream, sink: List[str], on_line=None, wake_fd=None,
                    errors: Optional[List[BaseException]] = None) -> None:
        """Copy a child's pipe into sink, one line at a time, until EOF or
        until stop() says the child has ended and the pipe is empty.

        A complete line goes into sink as it arrives; a last line with no
        newline goes in when the reading ends, as readline() handed it over
        at EOF. The reading does not depend on EOF to end: another process
        that inherited the pipe (a launcher's helper) can keep it open long
        after QEMU has gone. Once the child is reaped, everything it wrote
        is already in the pipe, so wake_fd (written by _request_drain)
        switches the reader to taking what is there and stopping at the
        first moment the pipe is empty.
        """
        import select
        if wake_fd is None:
            wake_fd = self._reader_wake[0] if self._reader_wake else None
        if errors is None:
            errors = self._reader_errors
        fd = stream.fileno()
        pending = b""
        # poll, not select: select refuses a descriptor at or above
        # FD_SETSIZE (1024), which a worker with many open files hands QEMU.
        pipe_only = select.poll()
        pipe_only.register(fd, select.POLLIN)
        watched = select.poll()
        watched.register(fd, select.POLLIN)
        if wake_fd is not None:
            watched.register(wake_fd, select.POLLIN)

        def ready_fds(poller, timeout_ms=None):
            events = poller.poll(timeout_ms)
            for f, ev in events:
                if ev & select.POLLNVAL:
                    raise OSError(f"descriptor {f} is not open")
            return [f for f, _ in events]

        def emit(raw: bytes) -> None:
            text = raw.decode('utf-8', errors='replace')
            sink.append(text)
            if on_line is not None:
                on_line(text)

        draining = False
        drain_until = 0.0
        try:
            while True:
                if draining:
                    ready = ready_fds(pipe_only, 0)
                    # Empty with the child reaped: all of QEMU's output has
                    # been read. A holder that keeps writing is not QEMU,
                    # and the bound keeps it from holding the run.
                    if not ready or time.monotonic() > drain_until:
                        break
                else:
                    ready = ready_fds(watched)
                    if fd not in ready:
                        draining = True
                        drain_until = time.monotonic() + self.DRAIN_DEADLINE_S
                        continue
                data = os.read(fd, 65536)
                if not data:
                    break  # EOF: every writer of the pipe has closed it
                pending += data
                while True:
                    nl = pending.find(b"\n")
                    if nl < 0:
                        break
                    emit(pending[:nl + 1])
                    pending = pending[nl + 1:]
        except (OSError, ValueError) as e:
            # The output was not read to its end: say so, so stop() leaves
            # output_complete False instead of handing a shorter output on.
            errors.append(e)
        finally:
            if pending:
                emit(pending)

    def _read_output_thread(self, stream=None, sink: Optional[List[str]] = None,
                            wake_fd=None, errors=None) -> None:
        """Read QEMU stdout (the guest's UART) into sink; see _pump_lines."""
        import re
        if stream is None:
            if self._process is None or self._process.stdout is None:
                return
            stream = self._process.stdout
        if sink is None:
            sink = self._uart_output

        def on_line(text: str) -> None:
            # QEMU prints PTY path to stdout (with -nographic -monitor none)
            if self.serial_pty and self._serial_pty_path is None:
                match = re.search(r'/dev/pts/\d+', text)
                if match:
                    self._serial_pty_path = match.group(0)
                    self._serial_pty_ready.set()

        self._pump_lines(stream, sink, on_line, wake_fd, errors)

    def _read_stderr_thread(self, stream=None, sink: Optional[List[str]] = None,
                            wake_fd=None, errors=None) -> None:
        """Read QEMU stderr into sink and detect the serial PTY path."""
        import re
        if stream is None:
            if self._process is None or self._process.stderr is None:
                return
            stream = self._process.stderr
        if sink is None:
            sink = self._stderr_lines

        def on_line(text: str) -> None:
            # QEMU prints: "char device redirected to /dev/pts/N (label serial0)"
            match = re.search(r'/dev/pts/\d+', text)
            if match:
                self._serial_pty_path = match.group(0)
                self._serial_pty_ready.set()

        self._pump_lines(stream, sink, on_line, wake_fd, errors)

    def _request_drain(self) -> None:
        """Tell this launch's readers the child has ended: read what is in
        the pipes and stop, without waiting for an EOF that a process which
        inherited them may hold back."""
        wake = self._reader_wake
        if wake is not None:
            try:
                os.write(wake[1], b"x")
            except OSError:
                pass

    def _close_reader_wake(self) -> None:
        wake, self._reader_wake = self._reader_wake, None
        if wake is not None:
            for fd in wake:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _join_readers(self, deadline: float = 2.0) -> bool:
        """Wait, at most deadline seconds, for both readers to finish.

        True when both finished. Called only for a child that has exited:
        the readers are told so first (_request_drain), and then end as
        soon as they have read what is in the pipes."""
        self._request_drain()
        end = time.monotonic() + deadline
        done = True
        for t in (self._reader_thread, self._stderr_reader_thread):
            # A reader assigned but never started (an interrupt between the
            # two) has nothing to finish, and join() would raise on it.
            if t is None or t.ident is None:
                continue
            t.join(timeout=max(0.0, end - time.monotonic()))
            done = done and not t.is_alive()
        # A reader that ended on an error did not read its pipe to the end.
        return done and not self._reader_errors

    def _discover_serial_pty(self) -> Optional[str]:
        """Discover serial PTY path via QMP query-chardev command."""
        try:
            result = self._qmp_command("query-chardev")
            chardevs = result.get("return", [])
            for dev in chardevs:
                filename = dev.get("filename", "")
                if filename.startswith("/dev/pts/"):
                    return filename
                # QMP may report as "pty:/dev/pts/N"
                if filename.startswith("pty:"):
                    return filename[4:]
        except Exception:
            pass
        return None

    def get_serial_pty_path(self) -> Optional[str]:
        """
        Get the PTY path allocated by QEMU for serial I/O.

        Only available after start() when serial_pty=True.

        Returns:
            PTY path (e.g., "/dev/pts/3") or None if serial PTY is not enabled.
        """
        return self._serial_pty_path

    def pause_vm(self, release: Optional[Callable[[], None]] = None,
                 settle_s: float = 0.1) -> None:
        """
        Pause the VM via QMP 'stop' command.

        release, when given, is called after the stop has been sent and
        before its reply is awaited: the hook for letting go of a vCPU that
        something (the icount plugin) is holding, which would otherwise
        keep the reply from ever arriving.

        This pauses all vCPUs. GDB will detect the stop and can then
        read/write registers and memory. Use resume_vm() to continue.

        Raises:
            QMPError: If QMP command fails.
        """
        if release is None:
            self._qmp_command("stop")
            return
        if self._qmp_socket is None:
            raise QMPError("QMP socket not connected")
        try:
            self._qmp_socket.sendall(b'{"execute": "stop"}\n')
        except Exception as e:
            raise QMPError(f"Failed to send QMP command: {e}") from e
        # QMP stop does not reply until every vCPU has paused
        # (pause_all_vcpus waits on them), and a vCPU the icount plugin is
        # holding in its callback cannot pause until it is released. Waiting
        # for the reply first therefore stalled every icount injection for
        # the plugin's full 2 s timeout. The stop request itself is acted on
        # at once: cpu_pause() flags each vCPU to exit and kicks it, so once
        # the main loop has read the command, releasing the vCPU lets it
        # finish the current instruction and stop, exactly where it stopped
        # before, just without the timeout. settle_s covers reading it.
        time.sleep(settle_s)
        release()
        self._qmp_await_response("stop")

    def resume_vm(self) -> None:
        """
        Resume the VM via QMP 'cont' command.

        Resumes all vCPUs after a pause_vm() call.

        Raises:
            QMPError: If QMP command fails.
        """
        self._qmp_command("cont")

    def qemu_error_line(self) -> Optional[str]:
        """QEMU's own error message from this boot's stderr, if it printed
        one ("qemu-system-riscv64: ..."). The guest never writes stderr, so
        such a line means QEMU itself failed, not the benchmark."""
        self._drain_if_exited()
        for line in self._stderr_lines:
            if not (line.startswith("qemu-system-") or line.startswith("qemu: ")):
                continue
            # Startup warnings (deprecations, missing firmware defaults) do
            # not stop QEMU; a run that prints one can still exit 1 through
            # fim_exit and must stay DETECTED.
            if "warning:" in line.lower():
                continue
            # "terminating on signal 15 from pid N" is QEMU acknowledging a
            # signal someone sent it (the campaign stopping it), not an
            # error of its own.
            if "terminating on signal" in line:
                continue
            return line.strip()
        return None

    # The line the icount plugin prints when its hang cutoff ends the run.
    HANG_CUTOFF_LINE = "[icount] HANG cutoff at instruction"

    def plugin_log_text(self) -> str:
        """This boot's plugin messages on QEMU's stderr: this launch's own
        pipe. A campaign's -D file is not read (see _args_with_plugin_log);
        what the run must know also goes to the plugin's witness file."""
        self._drain_if_exited()
        return "".join(self._stderr_lines)

    def hang_cutoff_reported(self) -> bool:
        """True when this boot's stderr carries the icount plugin's hang
        cutoff line. The plugin also writes a marker file and a `hang`
        record in its witness; this is one more witness for a cutoff whose
        marker could not be written, which would otherwise look like a
        clean exit."""
        return self.HANG_CUTOFF_LINE in self.plugin_log_text()

    def get_uart_output(self, wait_time: float = 0.5) -> str:
        """
        Get accumulated UART output from QEMU stdout.

        The output is collected by a background thread started when QEMU
        launches. This method returns all accumulated output.

        Args:
            wait_time: Time to wait for any pending output (seconds).

        Returns:
            UART output as string.
        """
        # A child that has exited wrote everything it will write: read its
        # pipe through EOF instead of guessing a wait. A live one may still
        # be writing, so it gets the caller's wait.
        if not self._drain_if_exited() and self._process is not None:
            time.sleep(wait_time)
        out = "".join(self._uart_output)
        # A guest OS whose console is a second UART (guest_uart_serial)
        # prints its program output there, not on the firmware's stdio, so
        # that file is part of the program's output: completion patterns
        # and output.txt must see it.
        if self._guest_console_final is not None:
            out += self._guest_console_final
        elif self._guest_console_path and os.path.isfile(self._guest_console_path):
            with open(self._guest_console_path, encoding="utf-8", errors="replace") as fh:
                out += fh.read()
        return out

    # How long stop() lets QEMU exit after SIGTERM before it sends SIGKILL.
    # Also how long stop() waits, before it ends the client of a launch that
    # was not confirmed, for the daemon to create the container it removes.
    TERMINATE_GRACE_S = 3.0
    # How long after the last client of an unconfirmed launch ended a
    # create it sent may still reach the daemon. A `docker run` ended by a
    # signal (even one it turns into exit 130 or 143) does not cancel a
    # create already sent: the container appears up to ~0.2 s later on an
    # idle host, created and never started.
    CREATE_ANSWER_S = 2.0
    # How long a reader keeps taking bytes after the child has ended, for a
    # pipe some other process keeps writing to (QEMU's own bytes are read
    # at once: they are already in the pipe).
    DRAIN_DEADLINE_S = 2.0
    # How long stop() waits for the readers to finish. Reading what is in
    # a pipe does not block, so this is a guard against a reader that is
    # stuck, not a budget the bytes have to fit in; a reader that misses it
    # leaves output_complete False instead of a shorter output.
    READER_JOIN_S = 30.0

    def _drain_if_exited(self) -> bool:
        """True when the child has exited; its readers are then finished
        (they read what is in the pipes), so the buffers hold all it wrote."""
        if self._process is None or self._process.poll() is None:
            return False
        if not self._join_readers(deadline=self.READER_JOIN_S):
            self.output_complete = False
        return True

    def stop(self) -> None:
        """
        Stop QEMU process and close connections.

        Order matters for what the run reads afterwards. The child is asked
        to end first (SIGTERM, which QEMU handles as a clean shutdown: a
        plugin's atexit output is written), then reaped, escalating to
        SIGKILL after TERMINATE_GRACE_S. Only then are the readers told to
        finish: they read what is in the pipes, so stdout, stderr and the
        guest console hold everything QEMU wrote before get_uart_output() is
        asked for them. A reader that could not finish leaves
        output_complete False; the run must not take that output as final.
        """
        process = self._process

        # Close QMP socket
        if self._qmp_socket is not None:
            try:
                self._qmp_socket.close()
            except Exception:
                pass  # Ignore errors during cleanup
            finally:
                self._qmp_socket = None

        # A launch that never confirmed its container is settled with the
        # daemon BEFORE its client is ended: a client ended while its create
        # request is outstanding leaves a container nothing removes.
        self._remove_pending_containers(unconfirmed_only=True)

        if process is not None:
            try:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=self.TERMINATE_GRACE_S)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=self.TERMINATE_GRACE_S)
            except Exception:
                pass  # Ignore errors during cleanup
            if process.poll() is None:
                # Not even SIGKILL ended it: it may still be writing.
                self.output_complete = False
            # The child is reaped (or could not be): whatever it wrote is in
            # the pipes. The readers take it and stop; they never wait on a
            # process that inherited the pipes and keeps them open. The
            # process is let go only once all of this is done, so a stop()
            # cut short (a second Ctrl-C) leaves it for the next stop().
            if not self._join_readers(deadline=self.READER_JOIN_S):
                self.output_complete = False
            readers_done = all(
                t is None or not t.is_alive()
                for t in (self._reader_thread, self._stderr_reader_thread))
            for stream in (process.stdin, process.stdout, process.stderr):
                # A reader still inside a read keeps its pipe open: closing
                # the descriptor under it could hand the number to another
                # file. It is closed when the stream is collected.
                if stream is not None and stream is not process.stdin and not readers_done:
                    continue
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            if readers_done:
                self._close_reader_wake()
            self._process = None
        self._reader_thread = None
        self._stderr_reader_thread = None
        self._stop_reader.set()
        self._serial_pty_path = None

        # Keep the guest console in memory and drop its file, so a long
        # campaign does not leave one file per injection behind.
        if self._guest_console_path and os.path.isfile(self._guest_console_path):
            try:
                with open(self._guest_console_path, encoding="utf-8",
                          errors="replace") as fh:
                    self._guest_console_final = fh.read()
                os.unlink(self._guest_console_path)
            except OSError:
                pass

        self._remove_pending_containers()

    def _forget_container(self, name: str) -> None:
        # Close, then forget: a launch still listed is closed again (a
        # no-op) by the next stop(), and one already dropped owns its ends.
        launch = self._containers_pending.get(name)
        if launch is not None:
            launch.close()
        self._containers_pending.pop(name, None)

    def _ask_daemon_to_remove(self, name: str) -> str:
        """`docker rm -f` one container: "removed", "absent" or "error".

        Only a removal echoes the name on stdout; a missing container is
        answered on stderr, with exit 0 or (older clients) 1. A removal
        already in progress is --rm removing a container that existed."""
        try:
            r = subprocess.run(["docker", "rm", "-f", name],
                               capture_output=True, timeout=10)
        except Exception:
            return "error"  # daemon unreachable or slow: try again later
        out, err = (r.stdout or b""), (r.stderr or b"")
        if isinstance(out, bytes):
            out = out.decode(errors="replace")
        if isinstance(err, bytes):
            err = err.decode(errors="replace")
        if "already in progress" in err or (
                r.returncode == 0 and name in out.split()):
            return "removed"
        if "No such container" in err:
            return "absent"
        return "error"

    def _remove_pending_containers(self, unconfirmed_only: bool = False) -> None:
        """Ask the daemon to remove every container this controller launched
        whose removal it has not confirmed yet.

        Ending the local `docker run` does not necessarily end the
        container: SIGTERM is forwarded, SIGKILL is not, and a survivor
        keeps the gdb and qmp ports the next run needs. A client ended
        between creating the container and starting it leaves it created
        and never started, which `--rm` does not remove. `docker rm -f`
        removes the container in either state.

        A name leaves the list once the daemon confirms the removal, or
        answers that no such container exists while no create can still
        come: the launch was confirmed (QMP answered from inside the
        container), its client exited on its own with QEMU's status (the
        container ran), or the answer was asked for CREATE_ANSWER_S or more
        after the lifeline was first seen at end of file. End of file only
        starts that window: a client ended by a signal can have sent its
        create already. Until then the daemon is asked again: every _POLL_S
        while a client runs (it is about to create the container, and the
        next answer removes it), once more when the window is over. A
        request that failed, or a client that has not created the container
        within TERMINATE_GRACE_S, keeps the name for the next stop(); the
        lifeline is still checked then, so a launch whose clients are gone
        holds no descriptor while it waits."""
        for name, launch in list(self._containers_pending.items()):
            if unconfirmed_only and launch.created:
                continue
            give_up = time.monotonic() + self.TERMINATE_GRACE_S
            while True:
                asked_at = time.monotonic()
                answer = self._ask_daemon_to_remove(name)
                if answer == "error":
                    launch.clients_alive()
                    break
                if answer == "removed" or launch.created:
                    self._forget_container(name)
                    break
                if launch.clients_alive():
                    if time.monotonic() >= give_up:
                        break
                    time.sleep(self._POLL_S)
                    continue
                if launch.client_exited_on_its_own():
                    self._forget_container(name)
                    break
                final_at = launch.clients_gone_at + self.CREATE_ANSWER_S
                if asked_at >= final_at:
                    self._forget_container(name)
                    break
                time.sleep(max(0.0, final_at - time.monotonic()))

    _POLL_S = 0.05

    def is_running(self) -> bool:
        """
        Check if QEMU process is running.

        Returns:
            True if process is active, False otherwise.
        """
        if self._process is None:
            return False
        return self._process.poll() is None

    def get_exit_status(self) -> Tuple[bool, Optional[int]]:
        """
        Check if QEMU process has exited and return exit code.

        This method performs a non-blocking check of the QEMU process status.
        When the benchmark writes to the sifive_test device, QEMU exits with:
        - Exit code 0: Benchmark passed (SIFIVE_TEST_PASS = 0x5555)
        - Exit code N: Benchmark failed with code N

        Returns:
            Tuple of (has_exited, exit_code):
                - (False, None) if QEMU is still running
                - (True, exit_code) if QEMU has exited

        Example:
            >>> exited, code = qemu.get_exit_status()
            >>> if exited:
            ...     print(f"QEMU exited with code {code}")
        """
        if self._process is None:
            return (True, self._exit_code)

        exit_code = self._process.poll()
        if exit_code is not None:
            self._exit_code = exit_code
            return (True, exit_code)

        return (False, None)

    def wait_for_exit(self, timeout: float = 60.0) -> Tuple[bool, Optional[int]]:
        """
        Wait for QEMU process to exit within timeout.

        This method blocks until QEMU exits or timeout is reached. Use this
        to wait for benchmark completion when the benchmark uses fim_exit()
        to terminate QEMU via the sifive_test device.

        Args:
            timeout: Maximum time to wait in seconds (default: 60.0).

        Returns:
            Tuple of (exited, exit_code):
                - (True, exit_code) if QEMU exited within timeout
                - (False, None) if timeout was reached

        Example:
            >>> exited, code = qemu.wait_for_exit(timeout=30.0)
            >>> if exited:
            ...     if code == 0:
            ...         print("Benchmark passed")
            ...     elif code == 1:
            ...         print("Benchmark detected error")
            ...     else:
            ...         print(f"Benchmark crashed with code {code}")
        """
        if self._process is None:
            return (True, self._exit_code)

        start_time = time.time()
        while time.time() - start_time < timeout:
            exit_code = self._process.poll()
            if exit_code is not None:
                self._exit_code = exit_code
                return (True, exit_code)
            time.sleep(0.1)

        return (False, None)

    @staticmethod
    def create_overlay_file(
        overlay_path: str,
        backing_file: str,
        qemu_img_binary: Optional[str] = None,
    ) -> None:
        """
        Create a COW (copy-on-write) overlay qcow2 file backed by an existing qcow2.

        The overlay inherits all data and snapshots from the backing file but
        directs writes to the overlay, protecting the backing file. This enables
        loadvm to find snapshots from the golden run while keeping it read-only.

        Args:
            overlay_path: Path for the new overlay qcow2 file.
            backing_file: Path to the backing qcow2 file (e.g., golden snapshot).
            qemu_img_binary: Path to qemu-img binary.

        Raises:
            RuntimeError: If overlay creation fails.
        """
        if qemu_img_binary is None:
            qemu_img_binary = "qemu-img"

        # Use absolute path for backing file to avoid path resolution issues
        abs_backing = os.path.abspath(backing_file)

        try:
            result = subprocess.run(
                [qemu_img_binary, "create", "-f", "qcow2",
                 "-b", abs_backing, "-F", "qcow2",
                 overlay_path],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"qemu-img create overlay failed (rc={result.returncode}): {result.stderr}"
                )
        except FileNotFoundError:
            raise RuntimeError(
                f"qemu-img not found at '{qemu_img_binary}'. "
                "Ensure QEMU tools are installed."
            )

    @staticmethod
    def create_snapshot_file(
        path: str,
        size: str = "64M",
        qemu_img_binary: Optional[str] = None,
        docker_image: Optional[str] = None,
    ) -> None:
        """
        Create a qcow2 file for QEMU snapshot storage.

        QEMU requires a block device with qcow2 format to store VM snapshots
        (savevm/loadvm). Without this, snapshots silently fail.

        Args:
            path: Path for the qcow2 file.
            size: Virtual disk size (default: "64M").
            qemu_img_binary: Path to qemu-img. If None, derives from qemu binary path
                            or falls back to "qemu-img" in PATH. With
                            docker_image set this is a path inside that image.
            docker_image: create the file inside this image instead of with a
                            host qemu-img, which a docker-form install does not
                            have. The file's own directory is mounted, so the
                            qcow2 lands on the host where QEMU will read it.

        Raises:
            RuntimeError: If qcow2 creation fails.
        """
        if qemu_img_binary is None:
            qemu_img_binary = "qemu-img"

        if docker_image:
            abs_path = os.path.abspath(path)
            parent = os.path.dirname(abs_path)
            os.makedirs(parent, exist_ok=True)
            argv = ["docker", "run", "--rm",
                    "--user", f"{os.getuid()}:{os.getgid()}",
                    "-v", f"{parent}:{parent}",
                    docker_image, qemu_img_binary,
                    "create", "-f", "qcow2", abs_path, size]
        else:
            argv = [qemu_img_binary, "create", "-f", "qcow2", path, size]

        try:
            result = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                raise RuntimeError(
                    f"qemu-img create failed (rc={result.returncode}): {result.stderr}"
                )
        except FileNotFoundError:
            raise RuntimeError(
                f"qemu-img not found at '{qemu_img_binary}'. "
                "Ensure QEMU tools are installed."
            )

    def __enter__(self):
        """Context manager entry.

        Python runs __exit__ only once __enter__ has returned, so an
        exception between a completed start() and that return (a
        KeyboardInterrupt) is cleaned up here. An entry refused because
        this controller already runs leaves that instance alone."""
        if self._process is not None:
            raise RuntimeError("QEMU is already running")
        try:
            self.start()
            return self
        except BaseException:
            self._stop_after_failed_start()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit with cleanup."""
        self.stop()
        return False

    def __repr__(self) -> str:
        """String representation."""
        status = "running" if self.is_running() else "stopped"
        return f"QEMUController(elf={Path(self.elf_path).name}, status={status})"
