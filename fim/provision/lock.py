# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Server Lock (`/etc/hfim/server.lock`): what hfim installed on a Server.

JSON, written only by hfim, with a temporary file and a rename after every
Provisioning Step, so a command that stops resumes after
its last completed step. It holds no secret: file entries
are content hashes.
"""

from __future__ import annotations

import json
from typing import Dict, List, Optional

from fim.core.artifacts.hashing import hash_bytes
from fim.provision.plan import LOCK_PATH

LOCK_VERSION = 1


class ServerLock:
    def __init__(self, data: Optional[Dict] = None):
        d = dict(data or {})
        d.setdefault("version", LOCK_VERSION)
        d.setdefault("form", None)
        d.setdefault("active", None)
        d.setdefault("previous", None)
        d.setdefault("releases", [])
        d.setdefault("files", {})
        d.setdefault("simulators", [])
        d.setdefault("sdk", None)
        d.setdefault("accounts", {})
        d.setdefault("redis", {})
        d.setdefault("steps", [])
        d.setdefault("command", None)
        self.data = d

    # -- releases ---------------------------------------------------------
    def release(self, release_id: Optional[str]) -> Optional[Dict]:
        for r in self.data["releases"]:
            if r["id"] == release_id:
                return r
        return None

    def put_release(self, entry: Dict) -> None:
        old = self.release(entry["id"])
        if old is None:
            self.data["releases"].append(entry)
        else:
            old.update(entry)

    @property
    def active(self) -> Optional[str]:
        return self.data["active"]

    # -- files hfim wrote -------------------------------------------------
    def record_file(self, path: str, content: Optional[bytes]) -> None:
        if content is None:
            self.data["files"].pop(path, None)
        else:
            self.data["files"][path] = hash_bytes(content)

    # -- accounts ---------------------------------------------------------
    def account(self, name: str) -> Optional[Dict]:
        return self.data["accounts"].get(name)

    def enabled_accounts(self) -> List[str]:
        return sorted(n for n, a in self.data["accounts"].items()
                      if a.get("state") == "enabled")

    # -- steps ------------------------------------------------------------
    def begin(self, command: str) -> None:
        """A new command: forget the steps of the last one, unless it stopped."""
        if self.data.get("command") != command or not self.data.get("running"):
            self.data["steps"] = []
        self.data["command"] = command
        self.data["running"] = True

    def done(self, step: str) -> None:
        if step not in self.data["steps"]:
            self.data["steps"].append(step)

    def finish(self) -> None:
        self.data["running"] = False

    def to_bytes(self) -> bytes:
        return (json.dumps(self.data, indent=2, sort_keys=True) + "\n").encode()


def load_lock(privilege) -> Optional[ServerLock]:
    raw = privilege.read(LOCK_PATH)
    if raw is None:
        return None
    return ServerLock(json.loads(raw.decode()))


def save_lock(privilege, lock: ServerLock) -> None:
    privilege.write(LOCK_PATH, lock.to_bytes(), mode=0o644)
