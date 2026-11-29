# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""command: a local command that the Member names opens the route.

Settings:
  open             the command; {local_socket} and {local_port} are filled in
  close            optional command run on close (same placeholders)
  check            optional command run first; a failure stops with the Site hint
  ready            stdout (the first output line is the base URL) or socket
                   (the route is http+unix://{local_socket} once it exists)
  proves_identity  true when the route itself proves the Member's login
  timeout          seconds to wait for ready (default 30)

{local_socket} lives in a new directory with mode 0700 that hfim makes and
removes. {local_port} is a free loopback port, used only
when the Member writes it into the command.
"""
import os
import queue
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from ..transport import Route, RouteError, TransportAdapter

DEFAULT_TIMEOUT = 30.0


def free_loopback_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


def private_socket_dir() -> Path:
    """A new directory only this account can enter. Short base, because a
    Unix socket path is limited to about 100 bytes."""
    base = "/tmp" if os.path.isdir("/tmp") else None
    d = Path(tempfile.mkdtemp(prefix="hfim-route-", dir=base))
    os.chmod(d, 0o700)
    return d


def unix_url(path: Path) -> str:
    return "http+unix://" + quote(str(path), safe="")


class _Process:
    """The running `open` command, its output, and its private directory."""

    def __init__(self, proc: subprocess.Popen, sock_dir: Path):
        self.proc, self.sock_dir = proc, sock_dir
        self.lines: "queue.Queue[Optional[str]]" = queue.Queue()
        self.stderr: deque = deque(maxlen=20)
        threading.Thread(target=self._pump_out, daemon=True).start()
        threading.Thread(target=self._pump_err, daemon=True).start()

    def _pump_out(self):
        for raw in iter(self.proc.stdout.readline, b""):
            self.lines.put(raw.decode("utf-8", "replace").strip())
        self.lines.put(None)

    def _pump_err(self):
        for raw in iter(self.proc.stderr.readline, b""):
            self.stderr.append(raw.decode("utf-8", "replace").rstrip())

    def err_tail(self) -> str:
        return "\n".join(list(self.stderr)[-5:])

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                self.proc.wait(timeout=5)
        shutil.rmtree(self.sock_dir, ignore_errors=True)


def _render(template: str, local_socket: Path, local_port: int) -> str:
    return (str(template).replace("{local_socket}", str(local_socket))
            .replace("{local_port}", str(local_port)))


class CommandTransport(TransportAdapter):
    KIND = "command"
    SETTINGS = frozenset({"open", "close", "check", "ready", "proves_identity", "timeout"})

    @classmethod
    def proves_identity(cls, spec) -> bool:
        return bool(spec.settings.get("proves_identity", False))

    @classmethod
    def validate(cls, spec, api: Optional[str]) -> List[str]:
        errors = []
        if not spec.settings.get("open"):
            errors.append("transport.open: the command that opens the route is missing")
        ready = spec.settings.get("ready", "stdout")
        if ready not in ("stdout", "socket"):
            errors.append(f"transport.ready: {ready!r} is not stdout or socket")
        pi = spec.settings.get("proves_identity", False)
        if not isinstance(pi, bool):
            errors.append("transport.proves_identity: must be true or false")
        t = spec.settings.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
            errors.append("transport.timeout: must be a positive number of seconds")
        return errors

    # The command this adapter starts. ssh-tunnel renders its own.
    def command(self) -> str:
        return str(self.spec.settings["open"])

    def ready_mode(self) -> str:
        return str(self.spec.settings.get("ready", "stdout"))

    def open(self, name: str, api: Optional[str], hint: str) -> Route:
        settings = self.spec.settings
        timeout = float(settings.get("timeout", DEFAULT_TIMEOUT))
        sock_dir = private_socket_dir()
        local_socket = sock_dir / "api.sock"
        local_port = free_loopback_port()
        try:
            check = settings.get("check")
            if check:
                try:
                    done = subprocess.run(["/bin/sh", "-c", _render(check, local_socket, local_port)],
                                          capture_output=True, text=True, timeout=timeout,
                                          stdin=subprocess.DEVNULL)
                except subprocess.TimeoutExpired:
                    raise RouteError(f"{name}: the route check did not answer in {timeout:.0f} s",
                                     hint) from None
                if done.returncode != 0:
                    detail = (done.stderr or done.stdout).strip().splitlines()[-1:] or [""]
                    raise RouteError(f"{name}: the route check failed (exit {done.returncode})"
                                     f"{': ' + detail[0] if detail[0] else ''}", hint)
            proc = subprocess.Popen(["/bin/sh", "-c", _render(self.command(), local_socket, local_port)],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
        except RouteError:
            shutil.rmtree(sock_dir, ignore_errors=True)
            raise
        except OSError as e:
            shutil.rmtree(sock_dir, ignore_errors=True)
            raise RouteError(f"{name}: cannot start the route command: {e}", hint) from None
        handle = _Process(proc, sock_dir)
        handle.local_socket, handle.local_port = local_socket, local_port
        try:
            base_url = self._wait_ready(name, hint, handle, timeout)
        except BaseException:
            handle.stop()
            raise
        return Route(base_url=base_url, proves_identity=self.proves_identity(self.spec),
                     handle=handle)

    def _wait_ready(self, name: str, hint: str, handle: _Process, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        if self.ready_mode() == "stdout":
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    line = handle.lines.get(timeout=min(left, 0.2))
                except queue.Empty:
                    continue
                if line is None:
                    break
                if line:
                    if not line.startswith(("http://", "https://", "http+unix://")):
                        raise RouteError(f"{name}: the route command printed {line!r}, "
                                         f"not a base URL", hint)
                    return line.rstrip("/")
        else:
            while time.monotonic() < deadline:
                if handle.local_socket.exists():
                    return unix_url(handle.local_socket)
                if handle.proc.poll() is not None:
                    break
                time.sleep(0.05)
        handle.proc.poll()
        rc = handle.proc.returncode
        time.sleep(0.05)
        tail = handle.err_tail()
        what = (f"the route command exited ({rc})" if rc is not None
                else f"the route was not ready within {timeout:.0f} s")
        raise RouteError(f"{name}: {what}{chr(10) + tail if tail else ''}", hint)

    def close(self, route: Route) -> None:
        handle = route.handle
        if handle is None:
            return
        try:
            close_cmd = self.spec.settings.get("close")
            if close_cmd:
                try:
                    subprocess.run(["/bin/sh", "-c", _render(close_cmd, handle.local_socket,
                                                             handle.local_port)],
                                   capture_output=True, timeout=DEFAULT_TIMEOUT,
                                   stdin=subprocess.DEVNULL)
                except (OSError, subprocess.SubprocessError):
                    pass
        finally:
            handle.stop()
