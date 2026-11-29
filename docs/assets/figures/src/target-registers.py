# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Register fault target: one 64-bit register before and after a single-bit flip.

Values are from a real QEMU run of the Fibonacci benchmark: injections.csv
row 2 of fibonacci_riscv64_20260907_120959_904756_4fd5dc (seed 1234), where
x12 held 0x1028 and HFIM flipped bit 4, giving 0x1038 (outcome masked).
"""
from figlib import save, bits, zoom

BEFORE = 0x1028
AFTER = 0x1038
BIT = 4
X = 24
BYTE_X = 400


def build(fig):
    fig.caption("before: golden value", X, 30)
    s1 = bits(fig, X, 66, BEFORE, 64, golden=True, name="x12")
    b1 = bits(fig, BYTE_X, s1.bottom + 44, BEFORE & 0xff, 8, golden=True,
              indices="all", hex_digits=2)
    zoom(fig, s1.span(7, 0, "bottom"), b1.span(7, 0, "top"))

    y2 = b1.bottom + 40
    fig.caption("after: HFIM flips bit 4", X, y2)
    s2 = bits(fig, X, y2 + 64, AFTER, 64, faulted=[BIT], name="x12",
              marker=(BIT, "XOR (1 << 4)"), value_pos="above")
    b2 = bits(fig, BYTE_X, s2.bottom + 44, AFTER & 0xff, 8, faulted=[BIT],
              indices="all", hex_digits=2)
    zoom(fig, s2.span(7, 0, "bottom"), b2.span(7, 0, "top"))


if __name__ == "__main__":
    save("target-registers", build, "Register bit flip",
         "Register x12 holds 0x1028. HFIM flips bit 4 of the 64-bit register, so it "
         "holds 0x1038; the zoomed low byte goes from 0x28 to 0x38.")
