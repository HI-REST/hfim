# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Privilege: run one command, or write one file, as root.

Every change a `hfim server` command makes on the Server goes through one
of these adapters. The paths it is given are absolute Server paths, read
under `root` (`/` on a Server, a temporary directory in the tests), so the
same code runs against the machine and against a fake tree.

Secrets never travel in argv: a file whose content is
secret reaches root through stdin.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence


@dataclass
class Result:
    returncode: int
    stdout: str = ""
    stderr: str = ""


class Privilege:
    """Root access on the Server. `root` is the filesystem root of the host."""

    name = "abstract"

    def __init__(self, root: Path = Path("/")):
        self.root = Path(root)

    # -- paths ------------------------------------------------------------
    def path(self, server_path: str) -> Path:
        return self.root / str(server_path).lstrip("/")

    def read(self, server_path: str) -> Optional[bytes]:
        p = self.path(server_path)
        try:
            return p.read_bytes() if p.is_file() else None
        except PermissionError:
            r = self.run(["cat", str(p)])
            return r.stdout.encode() if r.returncode == 0 else None

    def exists(self, server_path: str) -> bool:
        return os.path.lexists(self.path(server_path))

    # -- what each adapter defines ----------------------------------------
    def check(self) -> Optional[str]:
        """None when root is available, else why not."""
        raise NotImplementedError

    def run(self, argv: Sequence[str], env: Optional[Dict[str, str]] = None,
            input: Optional[bytes] = None, cwd: Optional[str] = None) -> Result:
        raise NotImplementedError

    def write(self, server_path: str, data: bytes, mode: int = 0o644,
              owner: Optional[str] = None) -> None:
        raise NotImplementedError

    def move(self, src: str, dst: str) -> None:
        raise NotImplementedError

    def ensure_lock_file(self, server_path: str) -> None:
        """Create the machine lock if absent, preserving any concurrently created inode."""
        raise NotImplementedError

    def create_link(self, server_path: str, target: str) -> None:
        """Create a symbolic link; fail if the destination exists."""
        raise NotImplementedError

    def link(self, server_path: str, target: str) -> None:
        """Point a symbolic link at target with one rename."""
        raise NotImplementedError

    def remove(self, server_path: str) -> None:
        """Remove one file hfim itself wrote (a drain marker). Never data."""
        raise NotImplementedError

    def mkdir(self, server_path: str, mode: int = 0o755) -> None:
        raise NotImplementedError


class RootPrivilege(Privilege):
    """The command already runs as root."""

    name = "root"

    def check(self) -> Optional[str]:
        return None if os.geteuid() == 0 else "this command does not run as root"

    def run(self, argv, env=None, input=None, cwd=None) -> Result:
        full = dict(os.environ)
        full.update(env or {})
        r = subprocess.run(list(argv), env=full, input=input, cwd=cwd,
                           capture_output=True)
        return Result(r.returncode, r.stdout.decode(errors="replace"),
                      r.stderr.decode(errors="replace"))

    def write(self, server_path, data, mode=0o644, owner=None) -> None:
        p = self.path(server_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".hfim-tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        os.chmod(tmp, mode)
        if owner:
            shutil.chown(tmp, user=owner, group=owner)
        os.replace(tmp, p)

    def move(self, src, dst) -> None:
        d = self.path(dst)
        d.parent.mkdir(parents=True, exist_ok=True)
        os.rename(self.path(src), d)

    def ensure_lock_file(self, server_path: str) -> None:
        path = self.path(server_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
        os.close(fd)

    def create_link(self, server_path: str, target: str) -> None:
        self.path(server_path).symlink_to(target)

    def link(self, server_path, target) -> None:
        p = self.path(server_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".hfim-new")
        if os.path.lexists(tmp):
            os.unlink(tmp)
        os.symlink(str(target), tmp)
        os.replace(tmp, p)

    def remove(self, server_path) -> None:
        p = self.path(server_path)
        if os.path.lexists(p):
            os.unlink(p)

    def mkdir(self, server_path, mode=0o755) -> None:
        self.path(server_path).mkdir(parents=True, exist_ok=True, mode=mode)


class SudoPrivilege(Privilege):
    """The Admin Account with sudo: one `sudo -v`, then `sudo -n` per command.

    A password needed later is a refusal, not a prompt in the middle of a
    Release Switch. SSH_AUTH_SOCK is kept so that the Release Source reads
    the private repositories through the forwarded agent.
    """

    name = "sudo"

    def check(self) -> Optional[str]:
        if not shutil.which("sudo"):
            return "sudo is not installed and this command does not run as root"
        if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
            return "sudo -n needs a password (run `sudo -v` first, or run as root)"
        return None

    def _sudo(self) -> List[str]:
        return ["sudo", "-n", "--preserve-env=SSH_AUTH_SOCK"]

    def run(self, argv, env=None, input=None, cwd=None) -> Result:
        pre = self._sudo()
        if env:
            pre += ["env"] + [f"{k}={v}" for k, v in sorted(env.items())]
        r = subprocess.run(pre + list(argv), input=input, cwd=cwd, capture_output=True)
        return Result(r.returncode, r.stdout.decode(errors="replace"),
                      r.stderr.decode(errors="replace"))

    def _ok(self, r: Result, what: str) -> None:
        if r.returncode != 0:
            raise OSError(f"{what}: {r.stderr.strip() or r.returncode}")

    def write(self, server_path, data, mode=0o644, owner=None) -> None:
        p = str(self.path(server_path))
        script = ('umask 077; mkdir -p "$(dirname "$1")" && cat > "$1.hfim-tmp" '
                  '&& chmod "$2" "$1.hfim-tmp" '
                  + ('&& chown "$3:$3" "$1.hfim-tmp" ' if owner else '')
                  + '&& mv -f "$1.hfim-tmp" "$1"')
        argv = ["sh", "-c", script, "sh", p, format(mode, "o")] + ([owner] if owner else [])
        self._ok(self.run(argv, input=data), f"write {p}")

    def move(self, src, dst) -> None:
        d = str(self.path(dst))
        self._ok(self.run(["mkdir", "-p", os.path.dirname(d)]), f"mkdir {d}")
        self._ok(self.run(["mv", "-T", str(self.path(src)), d]), f"move {src}")

    def ensure_lock_file(self, server_path: str) -> None:
        path = str(self.path(server_path))
        self._ok(self.run(["sh", "-c", 'umask 022; touch -h -- "$1"', "sh", path]),
                 f"create {path}")

    def create_link(self, server_path: str, target: str) -> None:
        self._ok(self.run(["ln", "-sT", "--", target, str(self.path(server_path))]),
                 f"create {server_path}")

    def link(self, server_path, target) -> None:
        p = str(self.path(server_path))
        self._ok(self.run(["ln", "-sfn", str(target), p + ".hfim-new"]), f"link {p}")
        self._ok(self.run(["mv", "-T", p + ".hfim-new", p]), f"switch {p}")

    def remove(self, server_path) -> None:
        self._ok(self.run(["rm", "-f", str(self.path(server_path))]), f"remove {server_path}")

    def mkdir(self, server_path, mode=0o755) -> None:
        self._ok(self.run(["install", "-d", "-m", format(mode, "o"),
                           str(self.path(server_path))]), f"mkdir {server_path}")


@dataclass
class Call:
    argv: List[str]
    env: Dict[str, str] = field(default_factory=dict)
    input: Optional[bytes] = None


class FakePrivilege(RootPrivilege):
    """Tests: files go to a temporary root, commands are recorded, not run.

    `handler(call)` may return a Result and simulate the effect of a
    command on the fake tree.
    """

    name = "fake"

    def __init__(self, root: Path, sudo_ok: bool = True,
                 handler: Optional[Callable[[Call], Optional[Result]]] = None):
        super().__init__(root)
        self.sudo_ok = sudo_ok
        self.handler = handler
        self.calls: List[Call] = []
        self.writes: List[str] = []

    def check(self) -> Optional[str]:
        return None if self.sudo_ok else "sudo -n needs a password (run `sudo -v` first, or run as root)"

    def run(self, argv, env=None, input=None, cwd=None) -> Result:
        call = Call([str(a) for a in argv], dict(env or {}), input)
        self.calls.append(call)
        if self.handler:
            r = self.handler(call)
            if r is not None:
                return r
        return Result(0)

    def write(self, server_path, data, mode=0o644, owner=None) -> None:
        self.writes.append(str(server_path))
        super().write(server_path, data, mode, None)
