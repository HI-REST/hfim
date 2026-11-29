# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Figure for manual/fault-targets/reorder-buffer.md.

One claim: HFIM inverts the ready-operand counter (gem5's readyRegs) of one
ROB entry. On an instruction still waiting for an operand, the counter can
then never equal its number of sources, so it never issues, commit stops
behind it and the run ends in a timeout.

The instructions, entry numbers and counter values are schematic. The
counter arithmetic (8-bit, inverted with XOR 0xff, one increment per operand
that becomes ready, issue when it equals the number of sources) is gem5's
DynInst::markSrcRegReady and HFIM's UltraInjector::injectROB.
"""
from figlib import save, entries, bits, zoom, node, arrow, outcome_chip


def build(fig):
    top = 24
    t = entries(
        fig, 80, top,
        ["#", "instruction", "sources", "ready"],
        [(0, "div a0, a1, a2", 2, 2),
         (1, "lw a3, 0(a0)", 1, "0xff"),
         (2, "addi a4, a3, 1", 1, 0)],
        [36, 150, 76, 64],
        name="reorder buffer (ROB), thread 0",
        faulted=[(1, 3)], target=1,
        pointers={"head": 0, "tail": 2},
    )

    # the counter of entry 1, golden and after HFIM inverts it
    bx = 452
    bits(fig, bx, top + 34, 0x00, 8, golden=True, name="golden", value_pos="below")
    b = bits(fig, bx, top + 118, 0xff, 8, faulted=list(range(8)), name="ready",
             value_pos="below")
    cx, cy, cw, ch = t.cell(1, 3)
    arrow(fig, [(cx + cw + 2, cy + ch / 2), (bx - 4, b.span(7, 0, "top")[2] + 12)],
          color="main")
    fig.label("HFIM inverts all 8 bits", bx, b.bottom + 26, color="ink")

    # what happens next
    y = max(t.bottom, b.bottom + 26) + 40
    n1 = node(fig, 24, y, 250, 72, "div writes a0",
              "lw's counter: 0xff + 1 = 0x00, not 1")
    n2 = node(fig, 314, y, 210, 72, "lw never issues",
              "nothing after it commits")
    arrow(fig, [(n1.x1, n1.cy), (n2.x0, n2.cy)])
    c = outcome_chip(fig, 564, n2.cy - 30, "timeout", w=132, sub="limit ends run")
    arrow(fig, [(n2.x1, n2.cy), (c.x0, n2.cy)])


save("target-rob", build, "ROB ready-counter fault",
     "Entry 1 of the reorder buffer, lw a3, 0(a0), waits for one source and "
     "its ready counter holds 0. HFIM inverts the counter to 0xff. When div "
     "writes a0 the counter wraps to 0x00 instead of reaching 1, so lw never "
     "issues, nothing after it commits, and the run ends in a timeout.")
