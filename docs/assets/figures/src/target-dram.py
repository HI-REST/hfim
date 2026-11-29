# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What one `fault: dram` injection with `dram_error_model: row` corrupts.

Main memory is drawn as rows of dram_row_size bytes, one cell per byte (a
row is 8192 bytes by default, so only a slice of columns is shown). The
gem5 injector (FIMController::injectDramFault) picks a random byte of the
whole memory, takes the dram_row_size-aligned row that holds it, then draws
1 to 8 byte addresses in that row and flips one random bit in each. Rows
above and below are not touched. The write goes to the memory's storage
directly, so no row buffer is drawn. The positions here are illustrative.
"""
from figlib import save, bits, zoom, dram_bank, baseline_for

ROW = 2
HIT = [2, 7, 11, 16]               # bytes drawn in the row (illustrative)
SHOWN = 7                          # the byte expanded below


def build(fig):
    fig.caption("dram_error_model: row, one injection", 24, 30)

    x = 96
    bank = dram_bank(fig, x, 50, rows=5, cols=20, cell_w=16, cell_h=22,
                     row=ROW, faulted=[(ROW, c) for c in HIT], target_row=ROW,
                     row_buffer=False, name="main memory, one cell per byte")

    def mid(r0, r1):
        y0 = bank.cell(r0, 0)[1]
        y1 = bank.cell(r1, 0)[1] + bank.cell(r1, 0)[3]
        return baseline_for((y0 + y1) / 2, "medium", 14)

    # Labels to the right of the bank, one per band of rows.
    lx = bank.x1 + 20
    fig.label("unchanged", lx, mid(0, 1))
    fig.label("the row that holds a random byte", lx, mid(ROW, ROW), "ink")
    fig.label("unchanged", lx, mid(3, 4))

    # Zoom one corrupted byte to its bits, right under it.
    sx, sy, sw, sh = bank.cell(ROW, SHOWN)
    b = bits(fig, x + 40, bank.y1 + 76, 0x22, 8, faulted=[3], name="corrupted byte",
             marker=(3, "flip bit 3"), value_pos="right")
    zoom(fig, (sx, sx + sw, bank.y1 + 2), b.span(7, 0, "top"))

    fig.label("1 to 8 bytes drawn in the row, one random bit flipped in each.",
              x, b.bottom + 30)
    fig.label("A row is dram_row_size bytes (default 8192); only a slice is drawn.",
              x, b.bottom + 50)


save("target-dram", build, "DRAM row error",
     "Main memory drawn as rows of bytes. One row is outlined; four bytes inside it are "
     "corrupted and the rows above and below are unchanged. One corrupted byte is "
     "expanded: bit 3 is flipped, so it now reads 0x22.")
