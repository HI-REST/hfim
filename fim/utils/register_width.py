# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Register widths: what a register must read back after a write.

Two widths take part. The effective width is the hart's XLEN (32 or 64).
The storage width is how wide the debug link holds the register, from its
target description. They are equal on an RV64 core and on a true RV32 core
(an ESP32-C3); the store is wider when an RV64 core runs in an RV32 context
(QEMU presents it so), and the RISC-V spec then makes the upper bits the
sign-extension of bit XLEN-1.
"""


def expected_readback(value: int, xlen: int, storage_bits: int) -> int:
    """The value a register of `storage_bits` must hold after `value` is
    written on a hart of effective width `xlen`."""
    low_mask = (1 << xlen) - 1
    low = value & low_mask
    storage = max(xlen, storage_bits)
    if storage > xlen and low & (1 << (xlen - 1)):
        return low | (((1 << storage) - 1) ^ low_mask)
    return low


def elf_class_bits(path: str) -> "int | None":
    """32 or 64 from an ELF header's EI_CLASS byte, None when unreadable."""
    try:
        with open(path, "rb") as fh:
            ident = fh.read(5)
    except OSError:
        return None
    if len(ident) < 5 or ident[:4] != b"\x7fELF":
        return None
    return {1: 32, 2: 64}.get(ident[4])


_ARCH_BITS = {"riscv32": 32, "arm": 32, "riscv64": 64, "aarch64": 64}


def register_xlen(stated, elf_bits, arch) -> int:
    """The width the register path uses. A stated
    xlen wins: a hart whose debug link reports another width (an RV64 core
    in an RV32 context). Then a stated arch that names a width. Otherwise
    the ELF's class decides, as the build made it."""
    if stated:
        return int(stated)
    if arch in _ARCH_BITS:
        return _ARCH_BITS[arch]
    if elf_bits in (32, 64):
        return int(elf_bits)
    return 64
