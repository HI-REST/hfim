# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""single_bit_flip: one byte before and after XOR with one bit.

Values are the injections.csv row the docs use for the Fibonacci memory
campaign (reference/output-files.md, "Reading a row"): the byte at
0x80000210, the low byte of result[6], held 0x08; HFIM drew bit 4 and wrote
0x08 XOR (1 << 4) = 0x18 (outcome sdc, result[6]: expected 8, got 24).
"""
from figlib import save, bits, baseline_for, measure

BEFORE = 0x08
BIT = 4
AFTER = BEFORE ^ (1 << BIT)
X = 236            # left edge of both rows, so every bit keeps its x
LX = 24            # row labels


def row_label(fig, key, sub, y):
    """A mono name and a sub label to the left of a 24 px row at y."""
    fig.mono(key, LX, baseline_for(y + 12, "mono", 14) - 8)
    fig.label(sub, LX, baseline_for(y + 12, "medium", 14) + 10)


def build(fig):
    x = LX
    for text, mono in (("byte at ", False), ("0x80000210", True), (", the low byte of ", False),
                       ("result[6]", True)):
        if mono:
            fig.mono(text, x, 30)
            x += measure(text, "mono", 14)
        else:
            fig.label(text, x, 30)
            x += measure(text, "medium", 14)

    y1 = 76
    bits(fig, X, y1, BEFORE, 8, golden=True, indices="ends", hex_digits=2,
         value_pos="right")
    row_label(fig, "original_value", "before: golden", y1)

    y2 = y1 + 100
    bits(fig, X, y2, AFTER, 8, faulted=[BIT], indices="all", hex_digits=2,
         marker=(BIT, "XOR (1 << 4)"), value_pos="right")
    row_label(fig, "faulty_value", "after: bit 4 inverted", y2)


if __name__ == "__main__":
    save("model-single-bit-flip", build, "Single-bit flip",
         "The byte at 0x80000210 holds 0x08. HFIM XORs it with 1 << 4, so bit 4 "
         "inverts from 0 to 1 and the byte holds 0x18; the other seven bits keep "
         "their values.")
