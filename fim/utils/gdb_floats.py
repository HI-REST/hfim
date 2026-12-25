# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Floating-point registers of Arm and AArch64 are not a target through GDB.

On RISC-V, GDB reads and writes a float register as its raw 64 bits. On Arm
the only path there was read the register as a number cut to an integer and
wrote it as a decimal: 0.5 read as 0, writing 0x3f800000 to s0 stored 0.0,
and v0 is a 128-bit union GDB cannot cast. The fault recorded was not the
fault written, so these targets are refused. gem5 and RTL write registers
with injectors of their own.
"""

import re
from typing import Any, Iterable, Optional

# The backends that write registers through GDB.
GDB_BACKENDS = ("qemu", "hardware")

# b, h, s, d and q name parts of one AArch64 v register; s and d overlay the
# Arm VFP's q ones.
_FLOAT_NAMES = {
    "aarch64": re.compile(r"[vqdshb]([0-9]|[12][0-9]|3[01])"),
    "arm": re.compile(r"[qds]([0-9]|[12][0-9]|3[01])"),
}
# With the architecture unknown, only the names no RISC-V register has
# (s0 is x8 there).
_NEVER_RISCV = re.compile(r"[vqd]([0-9]|[12][0-9]|3[01])")


def float_target_refusal(arch: Optional[str], names: Any,
                         include_floats: bool = False) -> Optional[str]:
    """Why these register targets cannot be injected through GDB, or None.

    arch: the program's architecture, None when it is not known yet.
    names: the registers asked for by name. include_floats: whether the
    automatic pool was asked for the float registers."""
    if arch is None:
        pattern, where = _NEVER_RISCV, "Arm or AArch64"
    elif arch in _FLOAT_NAMES:
        pattern, where = _FLOAT_NAMES[arch], arch
    else:
        return None
    if isinstance(names, str) or not isinstance(names, Iterable):
        names = []
    asked = [str(n) for n in names if pattern.fullmatch(str(n).strip().lower())]
    if arch is not None and include_floats:
        asked.append("include_floats: true")
    if not asked:
        return None
    return (f"{', '.join(asked[:5])}{', ...' if len(asked) > 5 else ''}: "
            f"floating-point registers are not a target on {where} with the QEMU "
            f"and hardware backends, because GDB does not read and write their raw "
            f"bits there. Target integer registers instead.")
