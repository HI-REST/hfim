# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""How the running hfim was installed, and where its command lives.

`hfim update` reinstalls hfim the way it was installed, and `hfim doctor`
warns when the command pip wrote is not on PATH. Both ask this module.

The four ways, in the order they are told apart:

- pipx: the environment pipx made (it holds pipx_metadata.json);
- venv: any other virtual environment, whose own pip updates it;
- user: `pip install --user` into a Python that is not a virtual
  environment (Apple's python3 does this by itself when its site-packages
  is not writable). The command lands in the user base's bin directory,
  which is often not on PATH;
- system: anything else, such as a distribution package. hfim does not
  update those.
"""

from __future__ import annotations

import os
import site
import sys
import sysconfig
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PIPX = "pipx"
VENV = "venv"
USER = "user"
SYSTEM = "system"


@dataclass(frozen=True)
class SelfInstall:
    method: str
    scripts: Optional[Path] = None   # where pip put the hfim command (user installs)


def _within(path: Path, parent: Optional[str]) -> bool:
    if not parent:
        return False
    try:
        path.resolve().relative_to(Path(parent).resolve())
        return True
    except (ValueError, OSError):
        return False


def classify(prefix: str, base_prefix: str, module_file: str,
             user_site: Optional[str], user_scripts: Optional[str]) -> SelfInstall:
    """The install kind from plain facts, so tests need no real install."""
    if (Path(prefix) / "pipx_metadata.json").is_file():
        return SelfInstall(PIPX)
    if prefix != base_prefix:
        return SelfInstall(VENV)
    if _within(Path(module_file), user_site):
        return SelfInstall(USER, Path(user_scripts) if user_scripts else None)
    return SelfInstall(SYSTEM)


def _user_scripts() -> Optional[str]:
    """The directory `pip install --user` writes commands to."""
    if hasattr(sysconfig, "get_preferred_scheme"):          # Python 3.10+
        scheme = sysconfig.get_preferred_scheme("user")
    elif sys.platform == "darwin" and getattr(sys, "_framework", ""):
        scheme = "osx_framework_user"
    else:
        scheme = f"{os.name}_user"
    try:
        return sysconfig.get_path("scripts", scheme)
    except KeyError:
        return None


def current() -> SelfInstall:
    import fim
    try:
        user_site = site.getusersitepackages()
    except AttributeError:          # some embedded or frozen interpreters
        user_site = None
    return classify(sys.prefix, sys.base_prefix, fim.__file__, user_site, _user_scripts())


def on_path(directory: Path, path: Optional[str] = None) -> bool:
    """Whether `directory` is one of PATH's entries."""
    entries = (os.environ.get("PATH", "") if path is None else path).split(os.pathsep)
    want = os.path.normcase(os.path.realpath(directory))
    return any(e and os.path.normcase(os.path.realpath(e)) == want for e in entries)


def path_hint(directory: Path) -> str:
    """The line that puts `directory` on PATH for the user's shell."""
    shell = os.path.basename(os.environ.get("SHELL", ""))
    rc = "~/.zshrc" if shell == "zsh" else "~/.bashrc"
    shown = str(directory)
    home = os.path.expanduser("~")
    if home and shown.startswith(home + os.sep):
        shown = "$HOME" + shown[len(home):]
    return f"echo 'export PATH=\"{shown}:$PATH\"' >> {rc}"
