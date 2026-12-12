# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""QEMU's command-line options, read the way QEMU reads them.

Every check HFIM makes on a campaign's qemu_args goes through parse()
here, so an option counts however it is spelled. QEMU (system/vl.c,
lookup_opt) reads its arguments like this:

- An argument that does not start with "-" is a disk image, not an option.
- An option is "-name" or "--name": one leading dash more is dropped. There
  is no "-name=value" form: QEMU refuses it as an invalid option.
- An option with an argument takes the next argument as its value, even
  when that value starts with a dash.
- When an option is given more than once, the options HFIM reads (-d, -D,
  -icount) keep the last value.

Which options take an argument is QEMU's own table (qemu-options.hx,
DEF(..., HAS_ARG, ...)) for QEMU 9.2.4, below.
"""

from dataclasses import dataclass
from typing import List, Optional, Sequence

_WITH_ARGUMENT = frozenset((
    "D", "L", "M", "accel", "acpitable", "action", "add-fd", "append",
    "audio", "audiodev", "bios", "blockdev", "boot", "cdrom", "chardev",
    "compat", "cpu", "d", "debugcon", "device", "dfilter", "display",
    "drive", "dtb", "dump-vmstate", "echr", "fda", "fdb", "fsdev", "fw_cfg",
    "g", "gdb", "global", "hda", "hdb", "hdc", "hdd", "icount", "incoming",
    "initrd", "iscsi", "k", "kernel", "loadvm", "m", "machine", "mem-path",
    "mon", "monitor", "msg", "mtdblock", "name", "net", "netdev", "nic",
    "numa", "object", "option-rom", "overcommit", "parallel", "pflash",
    "pidfile", "plugin", "prom-env", "qmp", "qmp-pretty", "qtest",
    "qtest-log", "readconfig", "rtc", "run-with", "runas", "sandbox", "sd",
    "seed", "semihosting-config", "serial", "set", "smbios", "smp", "spice",
    "tpmdev", "trace", "usbdevice", "uuid", "vga", "virtfs", "vnc",
    "watchdog-action", "xen-domid"
))


@dataclass(frozen=True)
class Option:
    """One option on a QEMU command line."""
    name: str               # without its leading dashes, e.g. "D"
    index: int              # position of the option itself in the list
    value: Optional[str]    # its argument; None when it takes none


def canonical(arg: str) -> Optional[str]:
    """The option name an argument spells, as QEMU reads it, or None for
    an argument that is not an option (a disk image)."""
    if not arg.startswith("-"):
        return None
    name = arg[1:]
    if name.startswith("-"):
        name = name[1:]
    return name


def parse(args: Sequence[str]) -> List[Option]:
    """The options in args, in order. A value is never read as an option.
    An option QEMU does not know is listed without a value (QEMU itself
    refuses to start with it)."""
    args = [str(a) for a in args]
    options: List[Option] = []
    i = 0
    while i < len(args):
        name = canonical(args[i])
        if name is None:
            i += 1
            continue
        if name in _WITH_ARGUMENT and i + 1 < len(args):
            options.append(Option(name, i, args[i + 1]))
            i += 2
        else:
            options.append(Option(name, i, None))
            i += 1
    return options


def last(args: Sequence[str], name: str) -> Optional[Option]:
    """The occurrence of an option QEMU acts on: the last one given."""
    found = [o for o in parse(args) if o.name == name]
    return found[-1] if found else None


def given(args: Sequence[str], name: str) -> bool:
    """True when args carry the option, in any spelling QEMU accepts."""
    return last(args, name) is not None


def with_value(args: Sequence[str], option: Option, value: str) -> List[str]:
    """args with the value of this occurrence replaced; the spelling of
    the option and everything else are kept."""
    out = [str(a) for a in args]
    out[option.index + 1] = value
    return out
