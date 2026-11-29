# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Figure for manual/fault-targets/physical-registers.md.

One claim: HFIM flips a bit in the physical register that an
architectural register maps to, and a later instruction that reads it
carries the wrong value forward. The values are schematic (a0 = 0x2a,
a1 = 0x15), chosen so the flip of bit 3 is easy to follow.
"""
from figlib import save, entries, node, arrow, edge_label, bits, zoom


def build(fig):
    top = 24
    # rename map: architectural to physical register
    m = entries(fig, 24, top, ["arch", "phys"],
                [("a2", "p30"), ("a1", "p7"), ("a0", "p12")],
                [56, 56], name="rename map")
    # physical register file; p12 holds the flipped value, p30 the consumer's result
    px = 232
    p = entries(fig, px, top, ["phys", "value"],
                [("p30", "0x37"), ("p7", "0x15"), ("p12", "0x22")],
                [56, 112], name="physical registers",
                faulted=[(2, 1)], hatched=[(0, 1)], target=2)
    for r in range(3):
        arrow(fig, [(m.x1 + 2, m.row_cy(r)), (px, p.row_cy(r))])

    # the later instruction that reads p12 through a0 and writes p30
    n = node(fig, 470, p.row_cy(0) - 32, 226, 64, "add a2, a0, a1",
             "writes 0x37, golden 0x3f", mono_name=True)
    arrow(fig, [(n.x0, p.row_cy(0)), (p.x1 + 2, p.row_cy(0))])
    arrow(fig, [(p.x1 + 2, p.row_cy(2)), (n.cx, p.row_cy(2)), (n.cx, n.y1)])
    edge_label(fig, "reads p12", (p.x1 + n.cx) / 2, p.row_cy(2) - 8)

    # zoom: the low byte of p12, golden and at injection
    y = p.bottom + 96
    bits(fig, 24, y, 0x2a, 8, golden=True, name="golden p12")
    b = bits(fig, 400, y, 0x22, 8, faulted=[3], marker=(3, "flip bit 3"), name="p12")
    cx, cy, cw, ch = p.cell(2, 1)
    zoom(fig, (cx, cx + cw, p.bottom + 2), b.span(7, 0, "top"))
    fig.label("bits 7 to 0 of the 64-bit register", 400, b.bottom + 24)


save("target-phys-reg", build, "Physical register fault",
     "The rename map sends a0 to physical register p12. HFIM flips bit 3 of p12, "
     "so 0x2a becomes 0x22; the later add reads p12 through a0 and writes 0x37 "
     "instead of 0x3f to p30.")
