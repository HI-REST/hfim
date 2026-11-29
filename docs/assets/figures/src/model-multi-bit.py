# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Multi-bit fault model: three independently drawn bits of one byte flip together.

Values are from a real QEMU run of the template's Fibonacci benchmark with
multi_bit_count: 3 on .bss (campaign fibonacci-multi-bit, seed 7):
injections.csv row 2 of fibonacci_20261129_172119_897815. The byte at
0x80000240 (the low byte of result[12]) held 0x90; HFIM drew bits 0, 3 and 5
and wrote 0x90 XOR 0x29 = 0xb9 (outcome sdc: result[12] 144 became 185).
"""
from figlib import save, bits, multibit, mem_row, zoom

ADDR = 0x80000240
BEFORE = 0x90
AFTER = 0xb9
POSITIONS = [0, 3, 5]
X = 24
BYTE_X = 260


def build(fig):
    fig.caption("result[12] in memory", X, 30)
    m = mem_row(fig, X, 46, ADDR, [BEFORE, 0, 0, 0, 0, 0, 0, 0], target=0)

    y1 = m.y1 + 70
    g = bits(fig, BYTE_X, y1, BEFORE, 8, golden=True, indices="all", hex_digits=2)
    fig.caption("before: golden", X, y1 + 17)
    zoom(fig, m.byte_span(0), g.span(7, 0, "top"))

    y2 = g.bottom + 40
    multibit(fig, BYTE_X, y2, AFTER, 8, POSITIONS, indices="all", hex_digits=2)
    fig.caption("after: 3 bits flip", X, y2 + 17)


if __name__ == "__main__":
    save("model-multi-bit", build, "Multi-bit fault",
         "The byte at 0x80000240, the low byte of result[12], holds 0x90. With "
         "multi_bit_count: 3, HFIM draws bits 0, 3 and 5 independently and flips "
         "all three in one write, so the byte becomes 0xb9.")
