# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Probe packages in the install home.

A probe package is the GDB server in front of a physical board (OpenOCD, a
vendor's build of it, a J-Link server): a manifest.yaml naming the server
command and the line it prints when ready, and, when the server is not a
system package, an install.sh that fetches it with a pinned checksum. Unlike
a simulator, its files are used at run time from where it is installed:
$HFIM_HOME/probes/<name>/<version>/ holds the whole package, and a manifest
may name its server relative to that directory or through {root}.

Installed from a clone of tag v<version> of the package's repository, or
from a checkout with --path. install.sh runs with HFIM_PROBE_ROOT set to a
staging copy of the package; the copy replaces the registered one in one
rename, so a failed install leaves the old one as it was.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import yaml

from fim.core.simulator_manifest import _vtuple, highest_in_range, read_package_file
from fim.install import home as H
from fim.install import index as _index
from fim.install.remote import InstallError, by_version, clone_tag, package_url, remote_tags

PREFIX = "hfim-probe-"
# The probe packages `hfim probe install` knows by name, and what each one
# is, for the listing before anything is installed: the built-in copy of
# the package index. Once a package is installed its own manifest's
# description is the one printed.
KNOWN: Dict[str, str] = _index.descriptions("probe")
ORIGIN_FILE = ".hfim-origin"
# What the package's checkout carries that the installed copy does not need.
_SKIP = {".git", ".github", "__pycache__"}


def registry() -> Path:
    from fim.core import machine_binding
    return machine_binding.hfim_home() / "probes"


def install_command(name: str, version: Optional[str] = None) -> str:
    return f"hfim probe install {name}{'@' + version if version else ''}"


def registered() -> List[Tuple[str, str, Path]]:
    """(name, version, package directory) of every installed probe."""
    reg = registry()
    found = [(m.parent.parent.name, m.parent.name, m.parent)
             for m in (reg.glob("*/*/manifest.yaml") if reg.is_dir() else [])]
    return sorted(found, key=lambda t: (t[0], _vtuple(t[1])))


def description(name: str) -> str:
    """What a probe package is: its installed manifest's description, else
    the line this core knows it by."""
    for n, _, entry in reversed(registered()):
        if n == name:
            try:
                data = read_package_file(entry / "manifest.yaml") or {}
            except (OSError, yaml.YAMLError):
                continue
            text = " ".join(str(data.get("description") or "").split())
            if text:
                return text
    return KNOWN.get(name, "")


def listing(online: bool = False) -> List[str]:
    """The known probe packages, then any other one installed here, with
    what each one is (`hfim probe install` with no name and no pin). With
    `online`, the known ones are the published index's when it answers."""
    known = _index.descriptions("probe", online) if online else KNOWN
    names = list(known) + sorted({n for n, _, _ in registered()} - set(known))
    width = max(len(n) for n in names)
    return [f"  {n:<{width}}  {description(n) or known.get(n) or '(no description)'}"
            for n in names]


def origin(entry: Path) -> str:
    try:
        return (entry / ORIGIN_FILE).read_text().strip()
    except OSError:
        return "origin unknown"


def _read_manifest(source: Path) -> Dict:
    data = read_package_file(source / "manifest.yaml") or {}
    for key in ("name", "version", "core", "server"):
        if key not in data:
            raise InstallError(f"{source / 'manifest.yaml'} lacks {key!r}")
    return data


def install_from(source: Path, origin_text: str, expect: Optional[Tuple[str, str]] = None) -> int:
    """Copy the package at `source` into the registry, running its
    install.sh on the copy first."""
    from fim import __version__
    from fim.core.simulator_manifest import core_in_range
    try:
        data = _read_manifest(source)
    except (InstallError, OSError) as e:
        print(e)
        return 1
    name, version = str(data["name"]), str(data["version"])
    if expect and (name, version) != expect:
        print(f"{source} holds {name}@{version}, not {expect[0]}@{expect[1]}.")
        return 1
    if not core_in_range(str(data["core"]), __version__):
        print(f"{name}@{version} needs hfim {data['core']}; this is {__version__}.")
        return 1
    print(f"{name}@{version}: {' '.join(str(data.get('description') or '').split())}", flush=True)
    entry = registry() / name / version
    entry.parent.mkdir(parents=True, exist_ok=True)
    stage = entry.parent / f".{version}.{os.getpid()}"
    shutil.rmtree(stage, ignore_errors=True)
    shutil.copytree(source, stage, ignore=lambda d, names: [n for n in names if n in _SKIP])
    script = stage / "install.sh"
    if script.is_file():
        print(f"running its install.sh", flush=True)
        env = dict(os.environ, HFIM_PROBE_ROOT=str(stage))
        try:
            rc = subprocess.run(["bash", str(script)], cwd=str(stage), env=env).returncode
        except OSError as e:
            rc = 1
            print(e)
        if rc != 0:
            shutil.rmtree(stage, ignore_errors=True)
            print(f"install.sh failed ({rc}); {name}@{version} was not installed.")
            return rc or 1
    (stage / ORIGIN_FILE).write_text(origin_text + "\n")
    old = entry.parent / f".{version}.old.{os.getpid()}"
    if entry.exists():
        os.replace(entry, old)
    os.replace(stage, entry)
    shutil.rmtree(old, ignore_errors=True)
    print(f"installed {name}@{version} at {entry}")
    return 0


def install_release(name: str, version: Optional[str] = None, *, reinstall: bool = False) -> int:
    """name@version from a clone of its release tag (the highest when no
    version is given)."""
    url = package_url(name)
    try:
        # A named version may be a vendor's (0.12.0-esp32-20260831); the
        # newest one is chosen among numeric releases only.
        tags = remote_tags(url, any_version=version is not None)
    except InstallError as e:
        print(f"{name}: {e}")
        return 1
    if version is None:
        version = highest_in_range(tags, None)
        if version is None:
            print(f"{url} has no release tags (v<version>) yet.")
            return 1
    elif version not in tags:
        have = ", ".join("v" + v for v in by_version(tags)) or "none"
        print(f"{name} has no release v{version} (its tags: {have}).")
        return 1
    entry = registry() / name / version
    if (entry / "manifest.yaml").is_file() and not reinstall:
        print(f"{name}@{version} is installed ({origin(entry)}).")
        return 0
    with H.staging(f"{name}-{version}-") as tmp:
        src = tmp / name
        print(f"fetching {name} v{version} from {url}", flush=True)
        try:
            commit = clone_tag(url, version, src)
        except InstallError as e:
            print(f"{name}: {e}")
            return 1
        return install_from(src, f"release v{version} of {url} at {commit}", (name, version))
