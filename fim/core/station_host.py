# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What the machine a board is plugged into needs, checked.

A template that runs on a physical board lists, under `hardware.host` in
its board.yaml, what that machine must have before a campaign can reach
the board:

    hardware:
      host:
        packages: [openocd, gdb-multiarch]   # Debian package names
        usb: ["1514:2008"]                   # the probe, vendor:product
        groups: [plugdev, dialout]           # the user's groups
        udev_rules: [station/70-board.rules] # relative to board.yaml
        dkms:                                # a kernel module built from source
          - {name: ftdi_sio, version: "1", source: station/ftdi_sio}

`hfim doctor` reports each need as met or missing. hfim never changes the
system itself: a missing need comes with the exact command that
fixes it, to be run by whoever administers the machine. The console device
the hardware section names is reported too, but only as a note: a station
can be prepared before its board is plugged in.

Core names no board, vendor or driver; every fact comes from board.yaml.
"""

from __future__ import annotations

import glob
import grp
import os
import platform
import pwd
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

UDEV_DIR = "/etc/udev/rules.d"


class HostSpecError(ValueError):
    """hardware.host is malformed; the message names the key."""


@dataclass(frozen=True)
class Dkms:
    name: str
    version: str
    source: str            # absolute


@dataclass(frozen=True)
class HostNeeds:
    packages: List[str] = field(default_factory=list)
    usb: List[str] = field(default_factory=list)
    groups: List[str] = field(default_factory=list)
    udev_rules: List[str] = field(default_factory=list)   # absolute
    dkms: List[Dkms] = field(default_factory=list)
    console_device: Optional[str] = None


@dataclass(frozen=True)
class Line:
    status: str            # ok | missing | note
    what: str
    fix: List[str] = field(default_factory=list)


def host_needs(hardware: Dict[str, Any], base_dir: str) -> Optional[HostNeeds]:
    """The needs of a board.yaml `hardware:` mapping, or None without a host
    section. Paths are made absolute against board.yaml's directory."""
    host = (hardware or {}).get("host")
    if host is None:
        return None
    if not isinstance(host, dict):
        raise HostSpecError("hardware.host must be a mapping")
    known = {"packages", "usb", "groups", "udev_rules", "dkms"}
    unknown = sorted(set(host) - known)
    if unknown:
        raise HostSpecError(f"unknown key hardware.host.{unknown[0]}")

    def strings(key: str) -> List[str]:
        value = host.get(key) or []
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise HostSpecError(f"hardware.host.{key} must be a list of strings")
        return value

    def path(p: str) -> str:
        p = os.path.expanduser(p)
        return p if os.path.isabs(p) else os.path.normpath(os.path.join(base_dir, p))

    for ident in strings("usb"):
        parts = ident.split(":")
        if len(parts) != 2 or not all(len(x) == 4 and all(c in "0123456789abcdefABCDEF" for c in x)
                                      for x in parts):
            raise HostSpecError(f"hardware.host.usb entry {ident!r} is not vendor:product in hex")
    modules = []
    for i, entry in enumerate(host.get("dkms") or []):
        if not isinstance(entry, dict) or not all(entry.get(k) for k in ("name", "version", "source")):
            raise HostSpecError(f"hardware.host.dkms[{i}] needs name, version and source")
        modules.append(Dkms(str(entry["name"]), str(entry["version"]), path(str(entry["source"]))))
    console = (hardware.get("console") or {})
    device = console.get("device") if console.get("kind") == "serial" else None
    return HostNeeds(packages=strings("packages"), usb=[u.lower() for u in strings("usb")],
                     groups=strings("groups"), udev_rules=[path(p) for p in strings("udev_rules")],
                     dkms=modules, console_device=device)


@dataclass
class Machine:
    """How the checks look at this machine; the tests pass fakes."""
    system: Callable[[], str] = platform.system
    kernel: Callable[[], str] = lambda: os.uname().release
    user: Callable[[], str] = None
    installed: Callable[[str], Optional[bool]] = None    # None: no dpkg here
    groups_of: Callable[[str], List[str]] = None
    usb_ids: Callable[[], List[str]] = None
    read: Callable[[str], Optional[bytes]] = None
    dkms_installed: Callable[[str, str, str], Optional[bool]] = None   # None: no dkms
    exists: Callable[[str], bool] = os.path.exists

    def __post_init__(self):
        self.user = self.user or _user
        self.installed = self.installed or _dpkg_installed
        self.groups_of = self.groups_of or _groups_of
        self.usb_ids = self.usb_ids or _usb_ids
        self.read = self.read or _read
        self.dkms_installed = self.dkms_installed or _dkms_installed


def _dpkg_installed(package: str) -> Optional[bool]:
    try:
        out = subprocess.run(["dpkg-query", "-W", "-f=${Status}", package],
                             capture_output=True, text=True)
    except FileNotFoundError:
        return None
    return out.returncode == 0 and "install ok installed" in out.stdout


def _user() -> str:
    """This process's account name, or its uid when it has no passwd entry
    (a container started with --user)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return str(os.getuid())


def _group_name(gid: int) -> str:
    try:
        return grp.getgrgid(gid).gr_name
    except KeyError:
        return str(gid)


def _groups_of(user: str) -> List[str]:
    try:
        gids = os.getgrouplist(user, pwd.getpwnam(user).pw_gid)
    except KeyError:
        # No passwd entry: the groups this process runs with.
        gids = os.getgroups() + [os.getgid()]
    return [_group_name(g) for g in gids]


def _usb_ids() -> List[str]:
    ids = []
    for dev in glob.glob("/sys/bus/usb/devices/*"):
        try:
            vendor = Path(dev, "idVendor").read_text().strip()
            product = Path(dev, "idProduct").read_text().strip()
        except OSError:
            continue
        ids.append(f"{vendor}:{product}".lower())
    return ids


def _read(path: str) -> Optional[bytes]:
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def _dkms_installed(name: str, version: str, kernel: str) -> Optional[bool]:
    for dkms in ("dkms", "/usr/sbin/dkms"):
        try:
            out = subprocess.run([dkms, "status", "-m", name, "-v", version, "-k", kernel],
                                 capture_output=True, text=True)
        except FileNotFoundError:
            continue
        return "installed" in out.stdout
    return None


def check(needs: HostNeeds, machine: Optional[Machine] = None) -> List[Line]:
    """One line per need, in the order a fix has to happen: packages (the
    kernel headers a DKMS module builds against among them), then the
    module, the udev rules, the groups, and last the board itself."""
    m = machine or Machine()
    kernel = m.kernel()
    user = m.user()
    lines: List[Line] = []
    if m.system() != "Linux":
        # USB access, udev, DKMS and the groups are a Linux host's; a Mac or
        # Windows machine reaches a board only through a Linux station.
        return [Line("note", f"this machine runs {m.system()}: a station host is Linux "
                             "(the board's USB access, udev rules, kernel modules and groups)")]

    packages = list(needs.packages)
    if needs.dkms:
        packages += [p for p in ("dkms", f"linux-headers-{kernel}") if p not in packages]
    states = {p: m.installed(p) for p in packages}
    if any(s is None for s in states.values()):
        lines.append(Line("note", "packages: no dpkg on this machine; install by hand: "
                          + " ".join(packages)))
    else:
        for p in packages:
            if states[p]:
                lines.append(Line("ok", f"package {p}"))
        absent = [p for p in packages if not states[p]]
        if absent:
            fix = [f"sudo apt-get install {' '.join(absent)}"]
            if f"linux-headers-{kernel}" in absent:
                fix.append("# a kernel from backports has its headers there: "
                           "sudo apt-get install -t <codename>-backports linux-headers-" + kernel)
            lines.append(Line("missing", "packages " + ", ".join(absent), fix))

    for mod in needs.dkms:
        state = m.dkms_installed(mod.name, mod.version, kernel)
        what = f"kernel module {mod.name} {mod.version} (DKMS) for {kernel}"
        if state:
            lines.append(Line("ok", what))
        else:
            lines.append(Line("missing", what, [
                f"sudo dkms add {shlex.quote(mod.source)}",
                f"sudo dkms install -m {mod.name} -v {mod.version}",
                f"sudo modprobe -r {mod.name}; sudo modprobe {mod.name}"]))

    for rule in needs.udev_rules:
        target = os.path.join(UDEV_DIR, os.path.basename(rule))
        want = m.read(rule)
        if want is None:
            lines.append(Line("missing", f"udev rule {rule}: not in the template", []))
        elif m.read(target) == want:
            lines.append(Line("ok", f"udev rule {target}"))
        else:
            lines.append(Line("missing", f"udev rule {target}", [
                f"sudo install -m 0644 {shlex.quote(rule)} {UDEV_DIR}/",
                "sudo udevadm control --reload-rules && sudo udevadm trigger"]))

    have = set(m.groups_of(user))
    absent_groups = [g for g in needs.groups if g not in have]
    for g in needs.groups:
        if g in have:
            lines.append(Line("ok", f"user {user} in group {g}"))
    if absent_groups:
        lines.append(Line("missing", f"user {user} in group(s) {', '.join(absent_groups)}",
                          [f"sudo usermod -aG {','.join(absent_groups)} {user}",
                           "# then log in again"]))

    present = set(m.usb_ids())
    for ident in needs.usb:
        if ident in present:
            lines.append(Line("ok", f"board: USB {ident} plugged in"))
        else:
            lines.append(Line("note", f"board: USB {ident} not plugged in"))
    if needs.console_device:
        if m.exists(needs.console_device):
            lines.append(Line("ok", f"console {needs.console_device}"))
        else:
            lines.append(Line("note", f"console {needs.console_device} not present "
                              "(board unplugged, its driver not bound, or another board: "
                              "set hardware.console.device in the campaign)"))
    return lines
