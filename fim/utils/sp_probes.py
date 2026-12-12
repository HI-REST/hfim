# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Locate the instructions after which the stack pointer can reach a new minimum.

The stack pointer only moves through instructions that write sp. A breakpoint
on the instruction following each such write observes every sp value the
program ever holds, so the minimum over those stops is the exact deepest stack
extent -- unlike a time-sampled trace, which sees only a few stops.

Instructions that can only raise sp (``addi sp,sp,+N``) cannot create a new
minimum and are skipped to keep the number of stops small.

Which instructions write sp depends on the instruction set, so the patterns
are per architecture (SP_ARCHS): RISC-V, where sp is the destination
operand, and AArch64, where a pre- or post-indexed access also writes its
sp base back. For any other architecture the minimum cannot be shown to be
exact, and sp_probe_addresses refuses rather than return a partial set.
"""

import re
from typing import Iterable, List, Optional, Set, Tuple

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


# -- AArch64 ------------------------------------------------------------------

# First operand is sp but only read (flags from a comparison).
_A64_COMPARE = {"cmp", "cmn", "tst", "ccmp", "ccmn"}
_A64_SP = {"sp", "wsp"}
# [sp, #imm]! (pre-index) and [sp], #imm (post-index) write sp back.
_A64_PRE = re.compile(r"\[\s*w?sp\s*,\s*#?([^\]]+)\]!")
_A64_POST = re.compile(r"\[\s*w?sp\s*\]\s*,\s*#?(\S+)")


def _a64_imm(text: str):
    """The integer of an immediate operand (#-64, #0x10), or None."""
    text = text.strip().lstrip("#").strip()
    return int(text, 0) if _IMM_RE.match(text) else None


def writes_sp_downward_aarch64(inst: str) -> bool:
    """True if the AArch64 ``inst`` writes sp and might lower it."""
    text = inst.split("//", 1)[0].split("<", 1)[0].strip()
    parts = text.split(None, 1)
    if len(parts) < 2:
        return False
    mnem, rest = parts[0].lower(), parts[1]
    for pattern in (_A64_PRE, _A64_POST):
        m = pattern.search(rest)
        if m:
            imm = _a64_imm(m.group(1))
            return imm is None or imm < 0
    ops = [o.strip() for o in rest.split(",")]
    if ops[0] not in _A64_SP or mnem in _A64_COMPARE:
        return False
    if mnem in ("add", "sub") and len(ops) >= 3 and ops[1] in _A64_SP:
        imm = _a64_imm(ops[2])
        if imm is not None:
            return (imm < 0) if mnem == "add" else (imm > 0)
    return True


class UnsupportedArch(ValueError):
    """No sp-write patterns for this architecture: an exact stack envelope
    cannot be measured on it."""


# The architectures whose sp writes are recognised.
SP_ARCHS = ("riscv64", "riscv32", "aarch64")


# -- RISC-V Zcmp ----------------------------------------------------------------
#
# Zcmp's cm.push lowers sp, and it is encoded in the space of the compressed
# FP store c.fsdsp (the two extensions exclude each other). A disassembler
# that does not know the program's ISA prints cm.push {ra,s0},-32 as
# fsd fs5,48(sp). Unless the ELF's ISA rules Zcmp out, every 2-byte
# sp-relative fsd is probed too: a probe after a real store only reads sp.

_CM_PUSH = {"cm.push"}
_C_FSDSP = {"fsd", "c.fsdsp"}


def _may_be_cm_push(inst: str, length: int) -> bool:
    mnem, ops = _split(inst)
    if mnem in _CM_PUSH:
        return True
    return (length == 2 and mnem in _C_FSDSP and len(ops) == 2
            and ops[1].replace(" ", "").endswith("(sp)"))


def riscv_isa(attributes: bytes) -> Optional[str]:
    """The ISA string (Tag_RISCV_arch, e.g. rv64i2p1_m2p0_zcmp1p0) in the
    contents of a .riscv.attributes section, or None."""
    m = re.search(rb"(rv(?:32|64)[a-z0-9_]+)\x00", attributes or b"")
    return m.group(1).decode() if m else None


def rules_out_zcmp(isa: Optional[str]) -> bool:
    """Whether an ISA string settles that the program has no Zcmp. None
    (no attributes) settles nothing."""
    if not isa:
        return False
    return "zcmp" not in isa.split("_")[0] and not any(
        p.startswith("zcmp") for p in isa.split("_")[1:])


def probe_patterns(arch: str, isa: Optional[str] = None) -> Optional[str]:
    """The sp-write pattern set a measurement on this program uses, when it
    differs from the first release's (RISC-V without Zcmp): it names the
    Envelope's Record, so an envelope measured with older patterns is
    measured again, and the rest keep their keys. None for the first set."""
    if arch in ("riscv64", "riscv32"):
        return None if rules_out_zcmp(isa) else "riscv-zcmp-1"
    if arch == "aarch64":
        return "aarch64-1"
    return f"{arch}-unsupported"


def sp_probe_addresses(insns: Iterable[Tuple[int, str]],
                       arch: str = "riscv64", isa: Optional[str] = None) -> List[int]:
    """Addresses of the instruction following every sp-lowering write.

    ``insns`` is an address-ordered (address, text) sequence; the successor
    address is taken from the next entry, so the final entry yields no probe.
    A ``lui``/``auipc`` into sp is probed only after the instruction that
    completes the address (the next one, when it writes sp), so the partial
    upper-immediate value is never observed.

    `isa` is the RISC-V ISA string of the program (riscv_isa); unless it
    rules out Zcmp, a compressed sp-relative fsd is probed too.

    Raises UnsupportedArch for an architecture outside SP_ARCHS.
    """
    seq = list(insns)
    probes: Set[int] = set()
    if arch == "aarch64":
        for i in range(len(seq) - 1):
            if writes_sp_downward_aarch64(seq[i][1]):
                probes.add(seq[i + 1][0])
        return sorted(probes)
    if arch not in ("riscv64", "riscv32"):
        raise UnsupportedArch(
            f"no sp-write patterns for {arch!r} (supported: {', '.join(SP_ARCHS)})")
    zcmp = not rules_out_zcmp(isa)
    for i in range(len(seq) - 1):
        inst = seq[i][1]
        if zcmp and _may_be_cm_push(inst, seq[i + 1][0] - seq[i][0]):
            probes.add(seq[i + 1][0])
        elif i > 0 and _is_upper_imm_to_sp(seq[i - 1][1]) and _writes_sp(inst):
            probes.add(seq[i + 1][0])
        elif _is_upper_imm_to_sp(inst):
            if not _writes_sp(seq[i + 1][1]):
                probes.add(seq[i + 1][0])
        elif writes_sp_downward(inst):
            probes.add(seq[i + 1][0])
    return sorted(probes)


# -- probes run by GDB itself -------------------------------------------------
#
# A probe handled by hfim is a round trip per stop: GDB reports the stop, hfim
# reads pc and sp, and resumes. A gdb.Breakpoint whose stop() returns False
# never reports the stop: GDB reads sp, keeps the minimum and resumes on its
# own, and hfim asks for the minimum once at the end.

GDB_TRACKER = """
import gdb

class HfimSpProbe(gdb.Breakpoint):
    hits = 0
    low = None

    def stop(self):
        sp = int(gdb.selected_frame().read_register("sp"))
        HfimSpProbe.hits += 1
        if sp and (HfimSpProbe.low is None or sp < HfimSpProbe.low):
            HfimSpProbe.low = sp
        return False
"""

GDB_REPORT = ("python print('HFIM_SP %d %d' % "
              "(HfimSpProbe.hits, HfimSpProbe.low or 0))")

_REPORT_RE = re.compile(r"HFIM_SP (\d+) (\d+)")


def gdb_tracker_commands(addresses: Iterable[int], per_command: int = 200) -> List[str]:
    """GDB console commands that define the tracker and set one probe per
    address (several per command: a large program has thousands)."""
    import base64
    code = base64.b64encode(GDB_TRACKER.encode()).decode()
    cmds = [f"python import base64; exec(base64.b64decode('{code}').decode())"]
    addrs = list(addresses)
    for i in range(0, len(addrs), per_command):
        cmds.append("python " + "; ".join(
            f"HfimSpProbe('*0x{a:x}', internal=True)" for a in addrs[i:i + per_command]))
    return cmds


def parse_gdb_report(text: str) -> Tuple[int, "int | None"]:
    """(probe hits, lowest sp or None) from GDB_REPORT's output."""
    m = _REPORT_RE.search(text or "")
    if not m:
        raise ValueError(f"no HFIM_SP line in {text!r}")
    hits, low = int(m.group(1)), int(m.group(2))
    return hits, (low or None)


def program_patterns(elf_path) -> Tuple[str, Optional[str], Optional[str]]:
    """(arch, RISC-V ISA string or None, probe_patterns) of an ELF."""
    from fim.utils.elf_parser import ARCH_NAMES
    with open(elf_path, "rb") as f:
        head = f.read(0x14)
    arch = ARCH_NAMES.get(int.from_bytes(head[0x12:0x14], "little"), "unknown")
    if arch == "riscv64" and head[4:5] == b"\x01":
        arch = "riscv32"
    isa = None
    if arch.startswith("riscv"):
        try:
            from elftools.elf.elffile import ELFFile
            with open(elf_path, "rb") as f:
                section = ELFFile(f).get_section_by_name(".riscv.attributes")
                isa = riscv_isa(section.data()) if section is not None else None
        except Exception:
            isa = None
    return arch, isa, probe_patterns(arch, isa)
