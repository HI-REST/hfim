# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The install home, $HFIM_HOME, and how something lands in it.

    sdk/<version>/          an hfim-sdk release: the files git tracks at tag
                            v<version>, and .hfim-commit; or a link to a
                            checkout (a linked checkout, `--path`)
    simulators/<name>/<v>/  the registered manifest of a simulator package
    sim/<name>/<version>/   a native simulator build (HFIM_NATIVE_ROOT)
    tmp/                    clones an install builds from, removed after it

An install is made in tmp/ and renamed into place, so an interrupted one
leaves the previous state, never half of a new one. The SDK layout is the
one `hfim server install` writes into a Server's Machine Registry
(fim/provision/sdk.py), so both keep the SDK the same way.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterator

import yaml

COMMIT_FILE = ".hfim-commit"      # the commit a release was copied from
SOURCE_FILE = ".hfim-source"      # the checkout a simulator was built from
NATIVE_FILE = ".hfim-native"      # the prefix hfim installed a native build into
PREBUILT_FILE = ".hfim-prebuilt"  # the registry reference a docker image was pulled by
STALE_SECONDS = 12 * 3600         # a tmp/ entry older than this is a leftover


def home() -> Path:
    from fim.core.machine_binding import hfim_home
    return hfim_home()


def sdk_dir() -> Path:
    return home() / "sdk"


def registry() -> Path:
    return home() / "simulators"


@contextlib.contextmanager
def staging(prefix: str) -> Iterator[Path]:
    """A fresh directory under $HFIM_HOME/tmp, removed when the block ends,
    whether it ended well or not. Leftovers of an install that was killed
    are swept on the way in."""
    tmp = home() / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for old in tmp.iterdir():
        try:
            if now - old.lstat().st_mtime > STALE_SECONDS:
                remove(old)
        except OSError:
            pass
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=str(tmp)))
    try:
        yield work
    finally:
        shutil.rmtree(work, ignore_errors=True)


def remove(path: Path) -> None:
    """A link is removed as a link, never followed into what it names."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def place(staged: Path, target: Path) -> None:
    """Rename `staged` into place as `target`. A previous `target` (a link or
    a directory) is first renamed aside in the same directory, and removed
    only once the new one is in place: whoever reads the directory finds one
    or the other at every moment, never neither."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not (target.exists() or target.is_symlink()):
        os.rename(staged, target)
        return
    aside = target.with_name(f".{target.name}.replaced-{os.getpid()}")
    os.rename(target, aside)
    os.rename(staged, target)
    remove(aside)


def sweep_replaced(directory: Path) -> None:
    """Tidy what an interrupted place() left aside: removed once the entry it
    stood for is back in place, renamed back when it is not."""
    if not directory.is_dir():
        return
    for entry in directory.iterdir():
        name = entry.name
        if name.startswith(".") and ".replaced-" in name:
            real = directory / name[1:].split(".replaced-", 1)[0]
            if real.exists() or real.is_symlink():
                remove(entry)
            else:
                os.rename(entry, real)


def read_state(path: Path) -> Dict[str, Any]:
    """One of hfim's own small state files, such as a campaign repository's
    .hfim/template.yaml (what `hfim init` copied). {} when it is missing or
    unreadable."""
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state(path: Path, data: Dict[str, Any], comment: str) -> None:
    """Written whole and renamed into place, so a reader never sees half."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(f"# {comment}\n" + yaml.safe_dump(data, sort_keys=False))
    os.replace(tmp, path)
