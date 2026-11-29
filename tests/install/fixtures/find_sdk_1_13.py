# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""find_sdk as hfim 1.13.0 released it (tag v1.13.0, 71528ff), frozen.

Copied from fim/core/simulator_manifest.py with the two machine facts it
read through fim.core.machine_binding inlined, so it runs on its own. The
migration test asks it to find the SDK in the install home layout: a machine that
moved in keeps working with every core from 1.3.0 to 1.13.0.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import List, Optional, Tuple

import yaml


def _vtuple(v: str) -> Tuple[int, ...]:
    parts = re.split(r"[.+-]", v)
    out: List[int] = []
    for p in parts:
        m = re.match(r"^\d+", p)
        if not m:
            break
        out.append(int(m.group(0)))
    return tuple(out) or (0,)


def _sdk_root() -> Optional[str]:
    return os.environ.get("HFIM_SDK") or None


def _hfim_home() -> Path:
    return Path(os.environ.get("HFIM_HOME", "~/.hfim")).expanduser()


def read_package_file(path):
    with open(path) as fh:
        return yaml.safe_load(fh)


def find_sdk(version: Optional[str] = None,
             start: Optional[Path] = None) -> Optional[Path]:
    candidates = []
    root = _sdk_root()
    if root:
        candidates.append(Path(root).expanduser())
    home = _hfim_home()
    reg = home / "sdk"
    if reg.is_dir():
        found = sorted((d for d in reg.iterdir() if (d / "manifest.yaml").is_file()),
                       key=lambda d: _vtuple(d.name), reverse=True)
        candidates.extend(found)
    here = Path(start or Path.cwd()).resolve()
    for base in (here, *here.parents):
        candidates.append(base / "hfim-sdk")
        candidates.append(base.parent / "hfim-sdk")
    for c in candidates:
        if not (c / "manifest.yaml").is_file() or not (c / "build.sh").is_file():
            continue
        if version:
            have = _sdk_version(c / "manifest.yaml")
            if not have or _vtuple(have) < _vtuple(version):
                continue
        return c
    return None


def _sdk_version(path: Path) -> Optional[str]:
    try:
        data = read_package_file(path) or {}
    except (OSError, yaml.YAMLError):
        return None
    v = data.get("version")
    return str(v) if v is not None else None
