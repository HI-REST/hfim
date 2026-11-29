# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The directory roots of a Server: /etc/hfim, /opt/hfim, /srv/hfim and
/var/lib/hfim. Checked before provisioning reads or writes the plan, and
created under the machine lock."""

import os
import sys
from pathlib import Path

from fim.provision import Refused

PARENTS = ("/etc", "/opt", "/srv", "/var/lib")
ROOT_NAME = "hfim"


def _refuse(path, why="unexpected server directory layout", fix=None):
    raise Refused(f"{why} at {path}",
                  fix=fix or f"inspect {path}; hfim server install creates only the "
                             f"{ROOT_NAME} directories and changes nothing else there")


def check_layout(privilege, installed: bool) -> None:
    """Refuse before anything changes: a root, or a directory above it,
    that is a link or a file; a `fim` directory beside a root (another
    server layout on this host); and, before the first install, a root that
    holds anything but an administrator's own server.yaml."""
    # The server layout targets Linux. Docker Desktop's open-port form
    # still uses macOS's system-provided /etc and /var links.
    if privilege.root == Path("/") and sys.platform == "darwin":
        return
    for name in PARENTS:
        parent = privilege.path(name)
        ancestor = parent
        while ancestor != privilege.root:
            if ancestor.is_symlink() or (ancestor.exists() and not ancestor.is_dir()):
                _refuse(ancestor)
            ancestor = ancestor.parent
        root, other = parent / ROOT_NAME, parent / "fim"
        if root.is_symlink() or (os.path.lexists(root) and not root.is_dir()):
            _refuse(root)
        # A link fim -> hfim names the same directory and is harmless.
        if os.path.lexists(other) and not (other.is_symlink()
                                           and os.readlink(other) == ROOT_NAME):
            _refuse(other, "another server layout",
                    fix=f"move or remove {name}/fim; hfim keeps a Server under "
                        f"{name}/{ROOT_NAME}")
        if not installed and root.is_dir():
            # Accept an administrator's new plan and empty directories left
            # by a failed first install. Never take over a populated tree.
            for entry in root.iterdir():
                if not (name == "/etc" and entry.name == "server.yaml"
                        and not entry.is_symlink() and entry.is_file()):
                    _refuse(entry)


def prepare_layout(privilege, *, dry_run, out):
    """Create the missing roots, under the machine lock."""
    for name in PARENTS:
        root = f"{name}/{ROOT_NAME}"
        if not privilege.exists(root):
            if dry_run:
                out(f"would create {root}")
            else:
                privilege.mkdir(root)
