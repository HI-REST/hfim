# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The package index: the templates, simulators, probes and SDK hfim knows
by name, with a one-line description of each.

The index is the public repository HI-REST/hfim-index. Its `index.yaml`
holds every entry in one file, so a client makes one request. A copy of
that file ships in this package (index.yaml beside this module) and is
what hfim uses when the network is not there, the repository cannot be
reached, or the caller does not want the network at all.

Only listings go to the network (`hfim init` with no template, `hfim sim
install` and `hfim probe install` with no name), with a short timeout.
Descriptions printed elsewhere come from the built-in copy.

HFIM_INDEX_URL names another index file (https://, http:// or file://);
HFIM_INDEX_URL=off uses only the built-in copy.
"""

from __future__ import annotations

import os
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import yaml

INDEX_URL = "https://raw.githubusercontent.com/HI-REST/hfim-index/main/index.yaml"
SNAPSHOT = Path(__file__).with_name("index.yaml")
TIMEOUT = 3.0
MAX_BYTES = 1 << 20
KINDS = ("template", "simulator", "probe", "sdk")
# The repository name of an official package is this prefix and its short
# name; the SDK is the one package without a short name of its own.
PREFIX = {"template": "hfim-template-", "simulator": "hfim-sim-", "probe": "hfim-probe-"}


@dataclass(frozen=True)
class Entry:
    kind: str
    name: str
    repo: str
    description: str
    tier: str

    @property
    def package(self) -> str:
        """The repository name: hfim-sim-qemu for the simulator qemu."""
        return self.repo.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


def parse(text: str) -> List[Entry]:
    """The entries of an index file. Raises ValueError when it is not one."""
    data = yaml.safe_load(text)
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("not an hfim index (no entries: list)")
    out = []
    for item in data["entries"]:
        if not isinstance(item, dict):
            raise ValueError("an entry is not a mapping")
        try:
            entry = Entry(**{k: str(item[k]) for k in
                             ("kind", "name", "repo", "description", "tier")})
        except KeyError as e:
            raise ValueError(f"an entry has no {e.args[0]}") from None
        if entry.kind in KINDS:     # a kind a later index adds is skipped, not an error
            out.append(entry)
    if not out:
        raise ValueError("the index has no entries")
    return out


def snapshot() -> List[Entry]:
    """The built-in copy of the index."""
    return parse(SNAPSHOT.read_text())


def _url() -> Optional[str]:
    url = os.environ.get("HFIM_INDEX_URL")
    if url is None:
        return INDEX_URL
    url = url.strip()
    return None if url.lower() in ("", "off", "0", "no", "false") else url


def fetch(url: str, timeout: float = TIMEOUT) -> List[Entry]:
    """The entries of the index at `url`. Raises on any failure."""
    with urllib.request.urlopen(url, timeout=timeout) as r:      # noqa: S310 (fixed or user-set URL)
        text = r.read(MAX_BYTES + 1)
    if len(text) > MAX_BYTES:
        raise ValueError("the index is larger than 1 MiB")
    return parse(text.decode("utf-8"))


_fetched: Dict[str, List[Entry]] = {}


def entries(online: bool = False) -> List[Entry]:
    """Every entry. With `online`, the published index when it answers
    within the timeout, else the built-in copy, silently."""
    url = _url() if online else None
    if url:
        if url not in _fetched:
            try:
                _fetched[url] = fetch(url)
            except Exception:          # offline, 404, a proxy page, a bad file
                _fetched[url] = []
        if _fetched[url]:
            return _fetched[url]
    return snapshot()


def of_kind(kind: str, online: bool = False) -> List[Entry]:
    return [e for e in entries(online) if e.kind == kind]


def descriptions(kind: str, online: bool = False) -> Dict[str, str]:
    """{repository name: description} of one kind, in index order."""
    return {e.package: e.description for e in of_kind(kind, online)}
