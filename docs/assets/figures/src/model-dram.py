# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Which bits each dram_error_model value touches in one `fault: dram` injection.

Four small multiples of the same piece of main memory, one cell per byte,
with the byte that holds the drawn address zoomed to its 8 bits. Source of
truth: FIMController::injectDramFault in the gem5 integration
(simobjects-fim/fim/fim_controller.cc):

* single_bit (and none, which the injector maps to single_bit): one random
  bit 0..7 of the byte, XOR.
* multi_bit: dram_multi_bit_count ADJACENT bits of the same byte, the
  lowest one drawn in 0..8-count. Drawn adjacent on purpose: here the code
  builds a contiguous mask (startBit + i), unlike the multi_bit_count key.
* row: the dram_row_size-aligned block that holds the byte; 1 to 8 byte
  addresses drawn inside it, one random bit flipped in each.
* retention: one random bit cleared to 0 (AND); no change if it was 0.

The write goes to the memory's storage directly, so no row buffer is drawn.
Bit and byte positions are illustrative; widths are not to scale.
"""
from figlib import save, bits, zoom, dram_bank, inject_marker, wrap

ROW = 1                      # the row that holds the drawn byte
COL = 3                      # the drawn byte
COLS, ROWS = 8, 4
BEFORE = 0x2a

# (caption, faulted bank cells, outlined row, bits touched, value after, two lines)
PANELS = [
    ("single_bit, none", [(ROW, COL)], None, [6], BEFORE ^ 0x40,
     "0x2a -> 0x6a", "one bit flips"),
    ("multi_bit", [(ROW, COL)], None, [5, 4], BEFORE ^ 0x30,
     "0x2a -> 0x1a", "2 adjacent bits flip"),
    ("row", [(ROW, 1), (ROW, COL), (ROW, 6)], ROW, [0], BEFORE ^ 0x01,
     "0x2a -> 0x2b", "1 bit in 1 to 8 bytes"),
    ("retention", [(ROW, COL)], None, [3], BEFORE & ~0x08,
     "0x2a -> 0x22", "one 1 bit drops to 0"),
]


def panel(fig, i, x, y, w):
    cap, cells, trow, touched, after, line1, line2 = PANELS[i]
    bx = x + 3
    bank = dram_bank(fig, bx + 8, y + 4, rows=ROWS, cols=COLS, cell_w=14, cell_h=14,
                     row=None, faulted=cells, target_row=trow, row_buffer=False,
                     name=None)
    sx, _, sw, _ = bank.cell(ROW, COL)
    by = bank.y1 + 58
    b = bits(fig, bx, by, after, 8, faulted=touched, indices=None, show_hex=False,
             cell=16, digits=True)
    for bit in touched:
        inject_marker(fig, b.cx_bit(bit), by)
    zoom(fig, (sx, sx + sw, bank.y1 + 2), (b.x0, b.x1, by - 26))
    fig.mono(line1, bx, b.y1 + 22, size=14)
    y2 = b.y1 + 42
    for part in wrap(line2, "medium", 14, w - 6):
        fig.label(part, bx, y2)
        y2 += 18
    return y2 - 12


def build(fig):
    fig.caption("one injection per dram_error_model value", 24, 30)
    from figlib import small_multiples
    yb = small_multiples(fig, 46, [p[0] for p in PANELS], panel)
    fig.label("Top: main memory, one cell per byte (the outlined strip is one row).",
              24, yb + 22)
    fig.label("Bottom: the drawn byte, bit 7 on the left. Not to scale.", 24, yb + 42)


save("model-dram", build, "DRAM error models",
     "Four copies of the same piece of main memory, one cell per byte, each with the "
     "drawn byte 0x2a zoomed to its bits. single_bit flips one bit (0x6a), multi_bit "
     "flips two adjacent bits (0x1a), row flips one bit in each of several bytes of the "
     "outlined row (0x2b shown), and retention clears one bit that was 1 (0x22).")
