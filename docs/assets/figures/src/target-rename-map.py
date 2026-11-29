# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Figure for manual/fault-targets/rename-map.md.

One claim: HFIM rewrites one entry of the committed rename map, so the
architectural register now names a different physical register; the old
physical register still holds the right value, but reads through this map
no longer reach it.

The a0 entry (x10, physical register 174 rewritten to 126) is the pair a
real gem5 injection report recorded. The other entries and all register
values are schematic.
"""
from figlib import save, rename_map, arrow


def build(fig):
    top = 24
    m, p = rename_map(
        fig, 24, top,
        [("a1", "p40"), ("a2", "p93"), ("a0", "p174")],
        ["p40", "p93", "p126", "p174"],
        wrong=("a0", "p126"),
        values=["0x15", "0x0", "0x3", "0x2a"],
        gap=120,
        name="committed rename map",
    )

    # HFIM's action: a teal arrow up onto the rewritten phys field
    cx, cy, cw, ch = m.cell(2, 1)
    fx = cx + cw / 2
    arrow(fig, [(fx, cy + ch + 44), (fx, cy + ch)], color="main")
    fig.label("HFIM rewrites the entry", fx, cy + ch + 66, anchor="middle")

    # what each physical register now means for a0
    lx = p.x1 + 18
    fig.label("a0 reads this now", lx, p.row_cy(2) + 5, color="ink")
    fig.label("still holds a0's right value", lx, p.row_cy(3) + 5)


save("target-rename-map", build, "Rename map redirect",
     "The committed rename map sends a0 to physical register p174, which holds "
     "a0's value. HFIM rewrites the entry to p126, so reads of a0 through this "
     "map now return p126's contents while p174 keeps the right value.")
