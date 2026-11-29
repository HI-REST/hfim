# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Source Snapshot: every file one resolution reads, read once.

The campaign file, the files it includes, a benchmark's fim.yaml, the template's hfim.yaml (Template Manifest) and the board.yaml it
names (Board Description) are opened here and nowhere else in a resolution;
the checks and the merge downstream receive the parsed data.
"""

from __future__ import annotations

import functools
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import yaml


class SourceError(Exception):
    """A Source that cannot be read as configuration."""


@dataclass
class SourceFile:
    path: str
    data: Dict[str, Any]
    # The content hash of the bytes the data was parsed from, for a file
    # whose Provenance names it (an included file).
    digest: str = ""


@dataclass
class SourceSnapshot:
    campaign: SourceFile
    included: List[SourceFile] = field(default_factory=list)
    template: Optional[SourceFile] = None
    environment: Mapping[str, str] = field(default_factory=dict)
    options: Mapping[str, Any] = field(default_factory=dict)


def read_yaml(path: str) -> Any:
    with open(path) as fh:
        return yaml.safe_load(fh)


def read_hashed(path: str) -> SourceFile:
    """A YAML file and the content hash of the bytes it was parsed from.
    Raises OSError and yaml.YAMLError; `data` is the parsed value as is (a
    caller checks that it is a mapping)."""
    from fim.core.artifacts.records import sha256_bytes
    raw = Path(path).read_bytes()
    return SourceFile(str(path), yaml.safe_load(raw), sha256_bytes(raw))


@functools.lru_cache(maxsize=32)
def read_board(path: str) -> Dict[str, Any]:
    """A Board Description (board.yaml), read once per process; {} when it
    is missing or not a mapping."""
    try:
        data = read_yaml(path) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def find_template_manifest(config_path: str) -> Optional[str]:
    """The hfim.yaml of the repository a campaign file belongs to: the
    nearest one in its directory or above, at any depth (a campaign may
    sit in any subfolder of campaigns/)."""
    here = Path(config_path).resolve().parent
    for directory in (here, *here.parents):
        manifest = directory / "hfim.yaml"
        if manifest.is_file():
            return str(manifest)
    return None


def read_template(config_path: str) -> Optional[SourceFile]:
    path = find_template_manifest(config_path)
    if path is None:
        return None
    try:
        data = read_yaml(path) or {}
    except (OSError, yaml.YAMLError):
        return None
    return SourceFile(path, data if isinstance(data, dict) else {})


def is_batch_file(path: str) -> bool:
    """Whether a campaign file describes several campaigns (`campaigns:`).
    False for a file that cannot be read; resolving it reports why."""
    try:
        data = read_yaml(path)
    except Exception:
        return False
    return isinstance(data, dict) and "campaigns" in data


def repository_root(config_path: str) -> Path:
    """The one repository root: the directory of the
    hfim.yaml found from the campaign file upwards, else the working
    directory (a campaign outside a template)."""
    manifest = find_template_manifest(config_path)
    return Path(manifest).parent if manifest else Path.cwd().resolve()


def absolute_under(root: Path, value: Any, executable: bool = False) -> Any:
    """A path Setting made absolute against the repository root. For an
    executable, a bare name with no separator that is not a file under the
    root (qemu-system-riscv64, looked up on PATH) stays as written."""
    if not isinstance(value, str) or not value.strip():
        return value
    p = Path(value).expanduser()
    if p.is_absolute():
        return str(p)
    if executable and "/" not in value and os.sep not in value and not (root / p).is_file():
        return value
    return str((root / p).resolve())
