# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Public systemd service aliases for a managed native Server.

Keep the installed template as the unit's identity. Both spellings then
select the same running instance, account-specific drop-ins and service PID.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from fim.provision import Refused
from fim.provision.lock import load_lock
from fim.provision.package import load_package

UNIT_DIR = "/etc/systemd/system"
RECORD = "/etc/hfim/layout-unit-aliases.json"
_UNIT = re.compile(r"fim-[a-zA-Z0-9_.-]+@?\.service\Z")
_EXTRA = (".d", ".wants", ".requires", ".upholds")


def _unit_dirs(privilege):
    if privilege.root == Path("/"):
        # Use the manager's actual search order, including runtime generators,
        # local overrides, unit-control paths and the distribution's unit dir.
        result = subprocess.run(["systemctl", "show", "--property=UnitPath", "--value"],
                                text=True, capture_output=True)
        if result.returncode or not result.stdout.strip():
            raise Refused("cannot read systemd's unit search path", fix="check the system manager")
        paths = [Path(item) for item in result.stdout.split()]
    else:
        paths = [privilege.path(path) for path in
                 (UNIT_DIR, "/run/systemd/system", "/usr/local/lib/systemd/system",
                  "/usr/lib/systemd/system", "/lib/systemd/system")]
    return {p.resolve() for p in paths if p.is_dir()}


def _check_names(unit_dirs, dest, name):
    """Refuse foreign configurations that aliasing would shadow or activate."""
    alias = "h" + name
    template = "@" in name
    # systemd also reads prefix drop-ins, e.g. foo-.service.d applies to
    # foo-bar@ana.service. Adding an alias can activate those settings too.
    stem = alias.removesuffix(".service")
    prefix_dropins = {stem[:i + 1] + ".service.d" for i, char in enumerate(stem) if char == "-"}
    for folder in unit_dirs:
        for item in folder.iterdir():
            if item == dest and item.is_symlink() and os.readlink(item) == name:
                continue
            entry = item.name
            for suffix in _EXTRA:
                if entry.endswith(suffix):
                    entry = entry[:-len(suffix)]
                    break
            if (item.name in prefix_dropins or entry == alias
                    or (template and entry.startswith(alias.split("@")[0] + "@")
                        and entry.endswith(".service"))):
                raise Refused(f"existing systemd configuration collides with {alias}: {item}")
            if (template and item.name.startswith(name.split("@")[0] + "@")
                    and item.name.endswith(".service") and item.name != name):
                raise Refused(f"instance-specific unit {item} needs an explicit alias")


def _save(privilege, owned, pending):
    if owned or pending:
        data = {"owned": sorted(owned), "reload_pending": pending}
        privilege.write(RECORD, (json.dumps(data, sort_keys=True) + "\n").encode())
    else:
        privilege.remove(RECORD)


def sync_unit_aliases(privilege, *, rollback=False, dry_run=False, out=print, unit_names=None):
    """Validate all destinations before changing one; call inside the machine lock."""
    if privilege.path(RECORD).is_symlink():
        raise Refused(f"unexpected symlink at {RECORD}")
    raw = privilege.read(RECORD)
    try:
        data = json.loads(raw) if raw is not None else {}
        owned = set(data.get("owned", []))
        pending = data.get("reload_pending", False)
        if any(not _UNIT.fullmatch(n) for n in owned) or not isinstance(pending, bool):
            raise ValueError("invalid unit alias record")
    except (TypeError, ValueError, AttributeError) as exc:
        raise Refused(f"invalid {RECORD}: {exc}") from exc

    if rollback:
        names = owned.copy()
    else:
        if unit_names is None:
            lock = load_lock(privilege)
            if lock is None or lock.data.get("form") != "native":
                return
            package_dir = (lock.data.get("package") or {}).get("path")
            if not package_dir or not Path(package_dir).is_absolute():
                raise Refused("the native Server Lock has no absolute package checkout path")
            package = load_package(privilege.path(package_dir))
            unit_names = [p.name for p in package.units("native")]
        names = {n for n in unit_names if _UNIT.fullmatch(n)}
    if not names and not pending:
        return

    folder = privilege.path(UNIT_DIR).resolve()
    search = _unit_dirs(privilege)
    changes = []
    for name in sorted(names):
        alias = folder / ("h" + name)
        present = alias.is_symlink() and os.readlink(alias) == name
        if rollback:
            if os.path.lexists(alias) and not present:
                raise Refused(f"refusing to remove modified alias {alias}")
            if present:
                changes.append(name)
        else:
            _check_names(search, alias, name)
            source = folder / name
            if not os.path.lexists(source):
                continue  # The optional component has not been installed.
            if source.is_symlink() or not source.is_file():
                raise Refused(f"expected a regular installed unit at {source}")
            if not present:
                changes.append(name)
    for name in changes:
        action = "remove" if rollback else "add"
        out(f"{action} service alias h{name} -> {name}")
    if dry_run or not (changes or pending or (rollback and owned)):
        return

    # Journal the reload before touching aliases. A killed command can leave
    # files correct while systemd still has its old view; retry must reload.
    if not rollback:
        owned.update(changes)
    _save(privilege, owned, True)
    for name in changes:
        alias_path = UNIT_DIR + "/h" + name
        if rollback:
            privilege.remove(alias_path)
        else:
            privilege.create_link(alias_path, name)
    result = privilege.run(["systemctl", "daemon-reload"])
    if result.returncode:
        raise Refused(f"systemd daemon-reload failed: {result.stderr.strip()}",
                      fix="correct the manager error and repeat the layout command")
    _save(privilege, set() if rollback else owned, False)
