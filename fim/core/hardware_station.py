# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The parts of a hardware station around the GDB session.

A station is one physical board with its probe and console. This module
holds what the hardware backend needs besides GDB: a lock so two
campaigns never drive the same board, the probe server process when hfim
starts it, the console reader, and the reset ladder. None of it names a
board or a probe; the commands come from board.yaml and the probe
package manifest.
"""

from __future__ import annotations

import os
import re

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional

from fim.core.hardware_spec import HardwareSpec, ResetStep
from fim.utils.logger import get_logger


def _hfim_home() -> Path:
    from fim.core.machine_binding import hfim_home
    return hfim_home()

logger = get_logger(__name__)


class StationError(RuntimeError):
    """The station could not be used (busy, probe down, reset failed)."""


class StationBusy(StationError):
    """Another campaign holds the station lock."""


# ----------------------------------------------------------------------
# Lock
# ----------------------------------------------------------------------

def station_wait() -> bool:
    """True when a busy station is waited for instead of refused:
    HFIM_STATION_WAIT=1, which a Server sets for its Jobs, so a queued
    campaign starts when the campaign holding its station ends."""
    return os.environ.get("HFIM_STATION_WAIT", "").strip().lower() in ("1", "true", "yes")


class StationLock:
    """An exclusive lock on one station, held for a whole campaign.

    A file lock under $HFIM_HOME/stations, so it is released by the kernel
    when the process dies and never needs cleaning up. A busy station is
    refused (StationBusy), or waited for when `wait` (default:
    station_wait()) is true.
    """

    POLL_S = 0.5

    def __init__(self, station: str, home: Optional[str] = None):
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", station) or "station"
        root = (Path(home).expanduser() if home else _hfim_home()) / "stations"
        self.path = root / f"{safe}.lock"
        self.station = station
        self._fh = None

    def acquire(self, wait: Optional[bool] = None) -> "StationLock":
        import fcntl
        if wait is None:
            wait = station_wait()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        told = False
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                fh.seek(0)
                holder = fh.read().strip()
                busy = (f"station {self.station!r} is in use"
                        + (f" by {holder}" if holder else "")
                        + f" (lock {self.path})")
                if not wait:
                    fh.close()
                    raise StationBusy(busy) from None
                if not told:
                    logger.info("%s; waiting for it", busy)
                    told = True
                time.sleep(self.POLL_S)
        fh.seek(0)
        fh.truncate()
        fh.write(f"pid {os.getpid()}\n")
        fh.flush()
        self._fh = fh
        return self

    def release(self) -> None:
        if self._fh is not None:
            import fcntl
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    def __enter__(self) -> "StationLock":
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


# ----------------------------------------------------------------------
# Probe server
# ----------------------------------------------------------------------

class ProbeServer:
    """The GDB server process hfim starts for a managed probe.

    `command` and `args` come from the probe package manifest (`server:`).
    `{config}`, `{port}` and `{root}` in the arguments are replaced with
    the board's probe config path, the debug port and the package root.
    The server is ready when a line of its output matches `ready`.
    """

    def __init__(self, command: str, args: List[str], ready: str,
                 startup_seconds: float = 15.0, env: Optional[Dict[str, str]] = None):
        self.command = command
        self.args = list(args)
        self.ready = re.compile(ready)
        self.startup_seconds = startup_seconds
        self.env = env
        self._proc: Optional[subprocess.Popen] = None
        self._lines: List[str] = []
        self._ready = threading.Event()

    @classmethod
    def from_manifest(cls, manifest: Dict, root: str, spec: HardwareSpec) -> "ProbeServer":
        server = manifest.get("server") or {}
        if not server.get("command") or not server.get("ready"):
            raise StationError(
                f"probe package {manifest.get('name')!r}: manifest server: needs command and ready")
        values = {"config": spec.resolve(spec.probe_config) or "", "port": str(spec.port),
                  "root": root}

        def fill(s: str) -> str:
            for k, v in values.items():
                s = s.replace("{" + k + "}", v)
            return os.path.expanduser(os.path.expandvars(s))

        command = fill(str(server["command"]))
        if not os.path.isabs(command) and os.path.exists(os.path.join(root, command)):
            command = os.path.join(root, command)
        env = dict(os.environ)
        env.update({k: fill(str(v)) for k, v in (manifest.get("env") or {}).items()})
        return cls(command, [fill(str(a)) for a in server.get("args") or []],
                   str(server["ready"]), float(server.get("startup_seconds", 15)), env)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def output(self) -> str:
        return "".join(self._lines)

    def _pump(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            self._lines.append(line)
            if self.ready.search(line):
                self._ready.set()

    def start(self) -> None:
        if self.running:
            return
        self._lines = []
        self._ready.clear()
        try:
            self._proc = subprocess.Popen(
                [self.command, *self.args], stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1, env=self.env)
        except OSError as e:
            raise StationError(f"cannot start probe server {self.command!r}: {e}") from e
        threading.Thread(target=self._pump, daemon=True).start()
        deadline = time.monotonic() + self.startup_seconds
        while time.monotonic() < deadline:
            if self._ready.wait(0.05):
                return
            if self._proc.poll() is not None:
                break
        tail = self.output()[-800:]
        self.stop()
        raise StationError(
            f"probe server {os.path.basename(self.command)} did not become ready "
            f"within {self.startup_seconds:g}s. Its output:\n{tail}")

    def stop(self) -> None:
        if self._proc is None:
            return
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=5)
        self._proc = None

    def restart(self) -> None:
        self.stop()
        self.start()


# ----------------------------------------------------------------------
# Console
# ----------------------------------------------------------------------

class Console:
    """Collects the board's console text in the background."""

    def __init__(self) -> None:
        self._buf: List[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _append(self, text: str) -> None:
        with self._lock:
            self._buf.append(text)

    def text(self) -> str:
        with self._lock:
            return "".join(self._buf)

    def clear(self) -> None:
        with self._lock:
            self._buf = []

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def _run(self) -> None:  # pragma: no cover - overridden
        pass


class NullConsole(Console):
    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class TcpConsole(Console):
    """A console served over TCP (for example ser2net on the station host)."""

    def __init__(self, host: str, port: int) -> None:
        super().__init__()
        self.host, self.port = host, port
        self._sock: Optional[socket.socket] = None

    def start(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=5)
        except OSError as e:
            raise StationError(f"console {self.host}:{self.port} unreachable: {e}") from e
        self._sock.settimeout(0.2)
        super().start()

    def _run(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                data = self._sock.recv(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data:
                break
            self._append(data.decode("utf-8", "replace"))

    def stop(self) -> None:
        super().stop()
        if self._sock is not None:
            self._sock.close()
            self._sock = None


class SerialConsole(Console):
    """A serial port on this machine. Needs pyserial (`pip install pyserial`)."""

    def __init__(self, device: str, baud: int) -> None:
        super().__init__()
        self.device, self.baud = device, baud
        self._port = None

    def start(self) -> None:
        try:
            import serial  # type: ignore
        except ImportError:
            raise StationError(
                "hardware.console.kind serial needs pyserial: pip install pyserial") from None
        try:
            # Open with DTR and RTS released: on many boards (ESP32,
            # Arduino) they drive reset and the boot-mode pin, and the
            # default open would hold the chip in its download mode.
            port = serial.Serial()
            port.port, port.baudrate, port.timeout = self.device, self.baud, 0.2
            port.dtr = False
            port.rts = False
            port.open()
            self._port = port
        except Exception as e:
            raise StationError(f"cannot open console {self.device}: {e}") from e
        super().start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data = self._port.read(4096)
            except Exception:
                break
            if data:
                self._append(data.decode("utf-8", "replace"))

    def stop(self) -> None:
        super().stop()
        if self._port is not None:
            try:
                self._port.close()
            finally:
                self._port = None


def make_console(spec: HardwareSpec) -> Console:
    if spec.console_kind == "serial":
        return SerialConsole(spec.console_device or "", spec.console_baud)
    if spec.console_kind == "tcp":
        return TcpConsole(spec.console_host or "", int(spec.console_port or 0))
    return NullConsole()


# ----------------------------------------------------------------------
# Reset ladder
# ----------------------------------------------------------------------

def run_reset_step(step: ResetStep, monitor: Callable[[str], str], base_dir: str,
                   prompt: Optional[Callable[[str], None]] = None,
                   sleep: Callable[[float], None] = time.sleep) -> None:
    """Run one reset step; raise StationError when it fails.

    gdb: `monitor <run>` on the GDB server. command: `run` through the shell
    from the board directory, exit 0 required. manual: ask a person, only
    when someone is at the terminal.
    """
    if step.method == "gdb":
        monitor(step.run or "")
    elif step.method == "command":
        proc = subprocess.run(step.run or "", shell=True, cwd=base_dir,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise StationError(
                f"reset command {step.run!r} exited {proc.returncode}: "
                f"{(proc.stderr or proc.stdout).strip()[-400:]}")
    elif step.method == "manual":
        if prompt is not None:
            prompt("Reset the board now, then press Enter.")
        elif sys.stdin.isatty():
            input("Reset the board now, then press Enter. ")
        else:
            raise StationError("reset method manual needs a person at the terminal")
    else:
        raise StationError(f"unknown reset method {step.method!r}")
    if step.settle_seconds:
        sleep(step.settle_seconds)


