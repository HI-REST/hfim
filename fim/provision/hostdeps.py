# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The system packages a native Server needs to build its simulator, and the
one command that installs the missing ones on this distribution.

hfim never installs an OS package itself (the Admin Account installs
prerequisites). It names what is missing and prints the exact
command for the package manager of this host, so the refusal of `hfim
server install` and the doctor line can be pasted as they are.

SIM_BUILD is what `hfim sim install` with the native form needs to build
hfim-sim-qemu (its Dockerfile's build stage: the tools, and the libraries
QEMU's configure cannot do without), plus gdb-multiarch, which drives the
injections. FEEDER_BUILD is what pip needs to fill an account's Feeder Venv.
A library is checked with pkg-config, so it is checked only once pkg-config
is there.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class Dep:
    name: str                       # what the message calls it
    tool: Optional[str] = None      # a program on PATH
    pc: Optional[str] = None        # a pkg-config module
    packages: Tuple[Tuple[str, str], ...] = ()   # (family, package)

    def package(self, family: str) -> Optional[str]:
        return dict(self.packages).get(family)


def _pk(debian, fedora, arch, suse, alpine):
    return tuple((f, p) for f, p in (("debian", debian), ("fedora", fedora), ("arch", arch),
                                     ("suse", suse), ("alpine", alpine)) if p)


SIM_BUILD: Tuple[Dep, ...] = (
    Dep("ninja", tool="ninja",
        packages=_pk("ninja-build", "ninja-build", "ninja", "ninja", "samurai")),
    Dep("meson", tool="meson",
        packages=_pk("meson", "meson", "meson", "meson", "meson")),
    Dep("pkg-config", tool="pkg-config",
        packages=_pk("pkg-config", "pkgconf-pkg-config", "pkgconf", "pkg-config", "pkgconf")),
    Dep("gdb-multiarch", tool="gdb-multiarch",
        packages=_pk("gdb-multiarch", None, None, None, "gdb-multiarch")),
    Dep("a C compiler (cc)", tool="cc",
        packages=_pk("build-essential", "gcc", "base-devel", "gcc", "build-base")),
    Dep("glib-2.0", pc="glib-2.0",
        packages=_pk("libglib2.0-dev", "glib2-devel", "glib2", "glib2-devel", "glib-dev")),
    Dep("pixman-1", pc="pixman-1",
        packages=_pk("libpixman-1-dev", "pixman-devel", "pixman", "libpixman-1-0-devel",
                     "pixman-dev")),
    Dep("zlib", pc="zlib",
        packages=_pk("zlib1g-dev", "zlib-devel", "zlib", "zlib-devel", "zlib-dev")),
)

# What pip compiles in an account's Feeder Venv. pybullet has no wheel for a
# new Python, so it builds C++ against the interpreter's headers. An account
# needs them even on a Server with no simulator to build: without them the
# account content stops at pip, after the account's user was made.
FEEDER_BUILD: Tuple[Dep, ...] = (
    Dep("Python headers", pc="python3",
        packages=_pk("python3-dev", "python3-devel", "python", "python3-devel", "python3-dev")),
    Dep("a C++ compiler (c++)", tool="c++",
        packages=_pk("build-essential", "gcc-c++", "base-devel", "gcc-c++", "build-base")),
)

# family -> the install command, without the package names
INSTALLERS: Dict[str, str] = {
    "debian": "apt install",
    "fedora": "dnf install",
    "arch": "pacman -S --needed",
    "suse": "zypper install",
    "alpine": "apk add",
}

_FAMILY_IDS = {
    "debian": ("debian", "ubuntu", "raspbian", "linuxmint", "pop", "kali"),
    "fedora": ("fedora", "rhel", "centos", "rocky", "almalinux", "ol", "amzn"),
    "arch": ("arch", "manjaro", "endeavouros"),
    "suse": ("opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles", "suse"),
    "alpine": ("alpine",),
}


def os_release(path: Path = Path("/etc/os-release")) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def family(release: Dict[str, str]) -> Optional[str]:
    """The package family of a host from its os-release ID and ID_LIKE."""
    ids = [release.get("ID", "")] + release.get("ID_LIKE", "").split()
    for ident in ids:
        ident = ident.lower()
        for fam, names in _FAMILY_IDS.items():
            if ident in names or (fam == "suse" and ident.startswith("opensuse")):
                return fam
    return None


def _pc_exists(module: str) -> bool:
    return subprocess.run(["pkg-config", "--exists", module],
                          capture_output=True).returncode == 0


def _missing(deps: Tuple[Dep, ...], which: Callable[[str], Optional[str]],
             pc_exists: Callable[[str], bool]) -> List[Dep]:
    """The dependencies this host lacks. Libraries count only when
    pkg-config can be asked."""
    missing = [d for d in deps if d.tool and not which(d.tool)]
    if which("pkg-config"):
        missing += [d for d in deps if d.pc and not pc_exists(d.pc)]
    return missing


def missing_sim_build(which: Callable[[str], Optional[str]] = shutil.which,
                      pc_exists: Callable[[str], bool] = _pc_exists) -> List[Dep]:
    """The simulator build dependencies this host lacks."""
    return _missing(SIM_BUILD, which, pc_exists)


def missing_feeder_build(which: Callable[[str], Optional[str]] = shutil.which,
                         pc_exists: Callable[[str], bool] = _pc_exists) -> List[Dep]:
    """What this host lacks to build an account's Feeder Venv."""
    return _missing(FEEDER_BUILD, which, pc_exists)


def install_command(missing: List[Dep], release: Optional[Dict[str, str]] = None,
                    euid: Optional[int] = None) -> Optional[str]:
    """`sudo apt install meson libpixman-1-dev ...` for this host, or None
    when its distribution is unknown or a dependency has no package there."""
    if not missing:
        return None
    fam = family(os_release() if release is None else release)
    if fam is None:
        return None
    packages: List[str] = []
    for d in missing:
        p = d.package(fam)
        if p is None:
            return None
        if p not in packages:
            packages.append(p)
    euid = os.geteuid() if euid is None and hasattr(os, "geteuid") else (euid or 0)
    prefix = "" if euid == 0 else "sudo "
    return f"{prefix}{INSTALLERS[fam]} {' '.join(packages)}"


def how_to_install(missing: List[Dep], command: Optional[str]) -> str:
    """How to install `missing` here: the command for this host, else the
    Debian one as an example."""
    if command:
        return f"install them with: {command}"
    debian = [p for p in dict.fromkeys(d.package("debian") for d in missing) if p]
    return ("install them with this distribution's package manager"
            + (f"; on Debian or Ubuntu: sudo apt install {' '.join(debian)}" if debian else ""))


def describe(missing: List[Dep], command: Optional[str]) -> str:
    """One line: what is missing, and how to install it here."""
    return f"{', '.join(d.name for d in missing)} ({how_to_install(missing, command)})"


# -- the compilers of the simulator packages -----------------------------------
#
# A package declares the compiler it builds benchmarks with (manifest
# sdk.toolchains, one per arch). A campaign on a native Server takes it from
# the package's prefix bin/, else from PATH (fim/core/artifacts/adapters/
# sdk.py), so a host that lacks it fails at the first build. A package whose
# native install puts its compilers in its prefix says so
# (runtime.native.compilers: bundled); otherwise they are the host's.

def compiler_dep(compiler: str) -> Dep:
    """A declared compiler as a Dep. Debian and Ubuntu package a GNU cross
    compiler <triple>-gcc as gcc-<triple>; other families get the generic
    line (describe)."""
    triple = compiler[:-len("-gcc")] if compiler.endswith("-gcc") else None
    return Dep(compiler, tool=compiler,
               packages=(("debian", f"gcc-{triple}"),) if triple else ())


def declared_compilers(manifest: Dict) -> List[Tuple[str, str]]:
    """(arch, compiler) of a package manifest's sdk.toolchains."""
    toolchains = ((manifest or {}).get("sdk") or {}).get("toolchains") or {}
    return [(str(a), str(c)) for a, c in toolchains.items() if c]


def bundles_compilers(manifest: Dict) -> bool:
    native = (((manifest or {}).get("runtime") or {}).get("native") or {})
    return str(native.get("compilers") or "").lower() == "bundled"


def missing_compilers(manifest: Dict, root: Optional[str] = None,
                      which: Callable[[str], Optional[str]] = shutil.which) -> List[Dep]:
    """The compilers a native install of this package would build with and
    this host lacks. `root` is the prefix of an installed version (its
    registered runtime.native.root): there, or on PATH, as a build looks.
    Without one the package is not installed yet, and a package that
    bundles its compilers brings them with its install."""
    missing: List[Dep] = []
    for _, compiler in declared_compilers(manifest):
        if any(d.name == compiler for d in missing):
            continue
        if root and os.access(Path(root) / "bin" / compiler, os.X_OK):
            continue
        if root is None and bundles_compilers(manifest):
            continue
        if which(compiler):
            continue
        missing.append(compiler_dep(compiler))
    return missing
