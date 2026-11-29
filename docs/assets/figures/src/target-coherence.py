# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Coherence fault: clearing the dirty bit of a Modified L1D line makes gem5
drop the line's last writes when the line is evicted.

gem5's classic cache keeps three coherence bits per block (WritableBit,
ReadableBit, DirtyBit) beside the valid bit; CacheBlk::print() reads
W=1 D=1 as M and W=1 D=0 as E. Cache::evictBlock() writes a block back only
when DirtyBit is set (writeback_clean is off), so a dirty line read as E is
dropped and memory keeps its old bytes. The values (result[5] = 5, memory
still 0 from .bss) are a worked example of the Fibonacci benchmark, not a
campaign row.
"""
from figlib import save, small_multiples, entries, mesi_badge, arrow, edge_label, \
    inject_marker, outcome_chip, baseline_for

HEADER = ["W", "R", "D", "result[5]"]
WIDTHS = [40, 40, 40, 104]


def build(fig):
    def panel(fig, i, x, y, w):
        fault = i == 1
        fig.label("L1D line, set 5 way 1", x, y + 14)
        ty = y + 72
        row = ("1", "1", "0" if fault else "1", "0x05")
        t = entries(fig, x, ty, HEADER, [row], WIDTHS,
                    faulted=[(0, 2)] if fault else [])
        if fault:
            cx, _, cw, _ = t.cell(0, 2)
            # The chevron points down at the D column, above its header.
            inject_marker(fig, cx + cw / 2, ty - 2, "flip D")
        # The state gem5 reads from W, D and valid.
        bx = t.x1 + 20
        by = t.row_cy(0) - 12
        fig.label("state", bx - 4, baseline_for(ty + 16, "medium", 14) - 4)
        b = mesi_badge(fig, bx, by, "E" if fault else "M")
        if fault:
            fig.hatch(b.x0, b.y0, 24, 24, layer="mid")
            fig.plate("E", b.cx, b.cy, face="monobold")

        # Eviction.
        ey0 = t.y1
        ey1 = ey0 + 64
        ax = x + 60
        arrow(fig, [(ax, ey0), (ax, ey1)])
        edge_label(fig, "line evicted", ax, ey0 + 37)
        fig.label("dropped: no write-back" if fault else "dirty: written back",
                  ax + 56, ey0 + 37)

        m = entries(fig, x, ey1 - 26, [], [("0x00" if fault else "0x05",)],
                    [104], hatched=[(0, 0)] if fault else [])
        fig.label("memory, result[5]", m.x1 + 12, baseline_for(m.row_cy(0), "medium", 14))

        ry0 = m.y1
        ry1 = ry0 + 56
        arrow(fig, [(ax, ry0), (ax, ry1)])
        edge_label(fig, "next load", ax, ry0 + 33)
        if fault:
            c = outcome_chip(fig, x, ry1, "sdc", sub="the load reads 0x00")
            return c.y1
        fig.label("the load reads 0x05", x, ry1 + 24)
        return ry1 + 60

    small_multiples(fig, 24, ["golden", "DirtyBit cleared"], panel,
                    frames=["golden", None])


if __name__ == "__main__":
    save("target-coherence", build, "Coherence state fault",
         "An L1D line holds result[5] = 0x05 in state M: writable, readable and dirty, while "
         "memory still holds 0x00. HFIM clears the dirty bit, so gem5 reads the line as E. "
         "When the line is evicted it is dropped without a write-back, memory keeps 0x00, and "
         "the next load of result[5] reads 0x00 instead of 0x05: sdc.")
