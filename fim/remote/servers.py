# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server Entries: `~/.hfim/servers.yaml` (or $HFIM_SERVERS), version 1.

    version: 1
    default: local              # a server name, or local
    servers:
      NAME:
        api: https://...        # optional when the Transport gives the address
        site_hint: "text"       # shown when the route cannot open
        transport: {kind: ..., <settings>}
        credential: {kind: ..., <settings>}

The file holds no secret. What each Transport and Credential block may
contain is the business of fim/remote/access/, which validates it.
"""
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from . import access
from .access.spec import AdapterSpec
from .location import servers_path  # noqa: F401  (the one place that names the file)

SCHEMA_VERSION = 1
LOCAL = "local"
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


class ServersError(Exception):
    """The Server Entries file, or one entry, is not usable. The message
    names the key."""


@dataclass
class ServerEntry:
    name: str
    api: Optional[str]
    transport: AdapterSpec
    credential: AdapterSpec
    site_hint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if self.api:
            out["api"] = self.api
        if self.site_hint:
            out["site_hint"] = self.site_hint
        out["transport"] = self.transport.to_dict()
        out["credential"] = self.credential.to_dict()
        return out

    def problems(self) -> List[str]:
        errs = access.validate(self.name, self.api, self.transport, self.credential)
        return [f"servers.{self.name}.{e}" for e in errs]


def entry_from(name: str, raw: Any) -> ServerEntry:
    if not _NAME.match(str(name)) or str(name) == LOCAL:
        raise ServersError(f"servers.{name}: not a usable Server name "
                           f"(letters, digits, '.', '_', '-'; not 'local')")
    if not isinstance(raw, dict):
        raise ServersError(f"servers.{name}: must be a mapping")
    unknown = set(raw) - {"api", "site_hint", "transport", "credential"}
    if unknown:
        raise ServersError(f"servers.{name}.{sorted(unknown)[0]}: not a Server Entry key "
                           f"(api, site_hint, transport, credential)")
    try:
        transport = access.parse_transport(raw.get("transport"))
    except TypeError as e:
        raise ServersError(f"servers.{name}.transport: {e}") from None
    try:
        credential = access.parse_credential(raw.get("credential"), transport)
    except TypeError as e:
        raise ServersError(f"servers.{name}.credential: {e}") from None
    api = raw.get("api")
    return ServerEntry(name=str(name), api=str(api).rstrip("/") if api else None,
                       transport=transport, credential=credential,
                       site_hint=str(raw.get("site_hint") or ""))


@dataclass
class ServerEntries:
    path: Path
    default: str = LOCAL
    servers: Dict[str, ServerEntry] = field(default_factory=dict)

    def get(self, name: str) -> ServerEntry:
        """The entry, validated. Raises ServersError naming the key."""
        entry = self.servers.get(name)
        if entry is None:
            known = ", ".join(sorted(self.servers)) or "none"
            raise ServersError(f"no Server named {name!r} in {self.path} (declared: {known}). "
                               f"Add it with `hfim remote add {name} ...`")
        problems = entry.problems()
        if problems:
            raise ServersError("; ".join(problems))
        return entry

    def to_dict(self) -> Dict[str, Any]:
        return {"version": SCHEMA_VERSION, "default": self.default,
                "servers": {n: e.to_dict() for n, e in sorted(self.servers.items())}}

    def save(self) -> None:
        """Atomic write. The file holds no secret, but stays private."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".servers-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w") as fh:
                yaml.safe_dump(self.to_dict(), fh, sort_keys=False)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def read_servers_file(path) -> Any:
    """The Server Entries file as written (the one reader of it).
    Raises OSError or yaml.YAMLError."""
    return yaml.safe_load(Path(path).read_text()) or {}


def load(path: Optional[Path] = None) -> ServerEntries:
    """The Server Entries file. A missing file is an empty list with the
    Local Machine as default. Every entry is validated on load."""
    path = Path(path) if path is not None else servers_path()
    if not path.is_file():
        return ServerEntries(path=path)
    try:
        data = read_servers_file(path)
    except (OSError, yaml.YAMLError) as e:
        raise ServersError(f"{path}: cannot read it: {e}") from None
    if not isinstance(data, dict):
        raise ServersError(f"{path}: must be a mapping")
    version = data.get("version")
    if version != SCHEMA_VERSION:
        raise ServersError(f"{path}: version: {version!r} is not {SCHEMA_VERSION}")
    unknown = set(data) - {"version", "default", "servers"}
    if unknown:
        raise ServersError(f"{path}: {sorted(unknown)[0]}: not a key of the Server Entries file")
    raw_servers = data.get("servers") or {}
    if not isinstance(raw_servers, dict):
        raise ServersError(f"{path}: servers: must be a mapping of names to entries")
    entries = ServerEntries(path=path, default=str(data.get("default") or LOCAL))
    for name, raw in raw_servers.items():
        entries.servers[str(name)] = entry_from(str(name), raw)
    problems = [p for e in entries.servers.values() for p in e.problems()]
    if problems:
        raise ServersError(f"{path}: " + "; ".join(problems))
    if entries.default != LOCAL and entries.default not in entries.servers:
        raise ServersError(f"{path}: default: {entries.default!r} is not a declared Server")
    return entries
