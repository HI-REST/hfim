# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Location Choice: which Campaign Machine executes a command, and the
one source that decided it (ADR-0010).

Precedence, first source with a value wins:

    flag          --on NAME or --local
    env           HFIM_ON
    repository    .hfim/local/server (written by `hfim remote use`, never committed)
    user_default  `default` in ~/.hfim/servers.yaml
    builtin       the Local Machine

No campaign key and no hfim.yaml key takes part. This module reads two
small files and the environment, and never opens a connection.
"""
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

import yaml

LOCAL = "local"
SOURCES = ("flag", "env", "repository", "user_default", "builtin")
REPO_FILE = Path(".hfim") / "local" / "server"


class LocationError(Exception):
    pass


def servers_path(env: Optional[Dict[str, str]] = None) -> Path:
    """The Server Entries file: $HFIM_SERVERS, else ~/.hfim/servers.yaml."""
    env = os.environ if env is None else env
    return Path(env.get("HFIM_SERVERS") or "~/.hfim/servers.yaml").expanduser()


@dataclass(frozen=True)
class LocationChoice:
    machine: str
    source: str

    @property
    def is_local(self) -> bool:
        return self.machine == LOCAL

    def line(self) -> str:
        where = "the Local Machine" if self.is_local else f"Server {self.machine}"
        return f"location: {where} (from {self.source})"


def _repo_value(repo: Optional[Path]) -> Optional[str]:
    if repo is None:
        return None
    f = Path(repo) / REPO_FILE
    try:
        value = f.read_text().strip()
    except OSError:
        return None
    return value or None


def _user_default(servers_file: Optional[Path]) -> Optional[str]:
    if servers_file is None or not Path(servers_file).is_file():
        return None
    try:
        from fim.remote.servers import read_servers_file
        data = read_servers_file(servers_file)
    except (OSError, yaml.YAMLError) as e:
        raise LocationError(f"{servers_file}: cannot read it: {e}") from None
    value = data.get("default") if isinstance(data, dict) else None
    return str(value).strip() if value else None


def resolve(*, on: Optional[str] = None, local: bool = False,
            env: Optional[Dict[str, str]] = None, repo: Optional[Path] = None,
            servers_file: Optional[Path] = None) -> LocationChoice:
    if on and local:
        raise LocationError("--on and --local name two different machines; give one")
    if on:
        return LocationChoice(str(on), "flag")
    if local:
        return LocationChoice(LOCAL, "flag")
    env = os.environ if env is None else env
    value = (env.get("HFIM_ON") or "").strip()
    if value:
        return LocationChoice(value, "env")
    value = _repo_value(repo)
    if value:
        return LocationChoice(value, "repository")
    value = _user_default(servers_file)
    if value:
        return LocationChoice(value, "user_default")
    return LocationChoice(LOCAL, "builtin")


def write_repo_choice(repo: Path, machine: str) -> Path:
    """`hfim remote use`: the choice of this Member in this repository."""
    f = Path(repo) / REPO_FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    ignore = f.parent / ".gitignore"
    if not ignore.exists():
        # .hfim/local/ is this Member's state: it is never committed.
        ignore.write_text("*\n")
    f.write_text(machine + "\n")
    return f
