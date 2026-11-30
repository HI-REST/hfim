# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Locate the instructions after which the stack pointer can reach a new minimum.

The stack pointer only moves through instructions that write sp. A breakpoint
on the instruction following each such write observes every sp value the
program ever holds, so the minimum over those stops is the exact deepest stack
extent -- unlike a time-sampled trace, which sees only a few stops.

Instructions that can only raise sp (``addi sp,sp,+N``) cannot create a new
minimum and are skipped to keep the number of stops small.
"""

import re
from typing import Iterable, List, Set, Tuple

_SP_NAMES = {"sp", "x2"}

# First operand is a source (store / branch / jump), not a destination.
_NO_RD_FIRST = {
    "sb", "sh", "sw", "sd", "fsb", "fsh", "fsw", "fsd",
    "c.sw", "c.sd", "c.fsw", "c.fsd", "c.swsp", "c.sdsp", "c.fswsp", "c.fsdsp",
    "beq", "bne", "blt", "bge", "bltu", "bgeu", "beqz", "bnez", "blez", "bgez",
    "bltz", "bgtz", "bgt", "ble", "bgtu", "bleu", "c.beqz", "c.bnez",
    "j", "jr", "c.j", "c.jr", "c.jal", "c.jalr", "ret", "ecall", "ebreak",
    "mret", "sret", "wfi", "fence", "fence.i", "nop", "c.nop",
}

# GDB >= 13 prints addi with the "add" alias (``add sp,sp,-16``).
_ADD_IMM = {"addi", "addiw", "add", "addw", "c.addi", "c.addiw", "c.addi16sp"}

# Build an absolute address in two steps (``auipc sp,hi`` + ``addi sp,sp,lo``);
# the value between them is not a stack pointer.
_UPPER_IMM = {"lui", "auipc", "c.lui"}

_IMM_RE = re.compile(r"^-?(0x[0-9a-fA-F]+|\d+)$")


def _split(inst: str) -> Tuple[str, List[str]]:
    inst = inst.split("#", 1)[0].split("<", 1)[0].strip()
    parts = inst.split(None, 1)
    if not parts:
        return "", []
    ops = [o.strip() for o in parts[1].split(",")] if len(parts) > 1 else []
    return parts[0], ops


def _writes_sp(inst: str) -> bool:
    mnem, ops = _split(inst)
    return bool(mnem) and mnem not in _NO_RD_FIRST and bool(ops) and ops[0] in _SP_NAMES


def _is_upper_imm_to_sp(inst: str) -> bool:
    mnem, ops = _split(inst)
    return mnem in _UPPER_IMM and bool(ops) and ops[0] in _SP_NAMES


def writes_sp_downward(inst: str) -> bool:
    """True if ``inst`` writes sp and might lower it."""
    if not _writes_sp(inst):
        return False
    mnem, ops = _split(inst)
    if mnem in _ADD_IMM and (len(ops) == 2 or ops[1] in _SP_NAMES):
        imm = ops[-1]
        if _IMM_RE.match(imm) and int(imm, 0) >= 0:
            return False
    return True


def sp_probe_addresses(insns: Iterable[Tuple[int, str]]) -> List[int]:
    """Addresses of the instruction following every sp-lowering write.

    ``insns`` is an address-ordered (address, text) sequence; the successor
    address is taken from the next entry, so the final entry yields no probe.
    A ``lui``/``auipc`` into sp is probed only after the instruction that
    completes the address (the next one, when it writes sp), so the partial
    upper-immediate value is never observed.
    """
    seq = list(insns)
    probes: Set[int] = set()
    for i in range(len(seq) - 1):
        inst = seq[i][1]
        if i > 0 and _is_upper_imm_to_sp(seq[i - 1][1]) and _writes_sp(inst):
            probes.add(seq[i + 1][0])
        elif _is_upper_imm_to_sp(inst):
            if not _writes_sp(seq[i + 1][1]):
                probes.add(seq[i + 1][0])
        elif writes_sp_downward(inst):
            probes.add(seq[i + 1][0])
    return sorted(probes)
