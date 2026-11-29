# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Exercise every figlib primitive. Writes example-*-light/dark.svg.

This is a test sheet for the library, not a docs figure: the values are
illustrative. Run it, render the SVGs, look at them, then delete them.
"""
from figlib import (save, node, arrow, edge_label, inject_marker, bits, multibit, zoom,
                    mem_row, cache_grid, cache_line, dram_bank, entries, rob, lsq,
                    phys_regs, rename_map, ras, tlb_entry, mesi_badge, outcome_chip,
                    small_multiples, triptych, propagation, OUTCOMES)


def bits_sheet(fig):
    fig.caption("single_bit_flip, stuck-at, differs from golden", 24, 30)
    g = bits(fig, 24, 74, 0x2a, 8, golden=True, name="golden")
    f = bits(fig, 24, 150, 0x22, 8, faulted=[3], marker=(3, "XOR (1 << 3)"), name="a0")
    bits(fig, 380, 74, 0x2b, 8, held=[0], name="stuck_at_1")
    bits(fig, 380, 150, 0x22, 8, hatched=[3], name="loaded", indices="all")
    w = bits(fig, 24, 250, 0x22, 64, faulted=[3], name="a0", indices="marked")
    z = bits(fig, 24, 320, 0x22, 8, faulted=[3], target=3, indices=None, show_hex=False)
    zoom(fig, w.span(7, 0, "bottom"), z.span(7, 0, "top"))


def mem_sheet(fig):
    fig.caption("memory byte and node, arrow, edge label", 24, 30)
    m = mem_row(fig, 24, 50, 0x80001040, [0x22, 0x00, 0x00, 0x00], target=0, faulted=[])
    b = bits(fig, 24, 120, 0x22, 8, faulted=[3], indices="ends")
    zoom(fig, m.byte_span(0), b.span(7, 0, "top"))
    a = node(fig, 360, 50, 150, 64, "Inject", "flip, multi-bit", focal=True)
    c = node(fig, 360, 170, 150, 64, "Backend", "QEMU")
    arrow(fig, [(a.cx, a.y1), (c.cx, c.y0)], color="main")
    edge_label(fig, "stop, corrupt, resume", a.cx, (a.y1 + c.y0) / 2 + 5)
    arrow(fig, [(a.x1, a.cy), (620, a.cy), (620, c.cy), (c.x1, c.cy)], dashed=True)
    arrow(fig, [(24, 230), (200, 280)])
    inject_marker(fig, 300, 300, "flip b=3")
    fig.rect(288, 300, 24, 24, fill="ink")
    multibit(fig, 24, 380, 0x0000000002000248, 64, [3, 6, 9, 25])


def cache_sheet(fig):
    fig.caption("cache_l1d: 32 kB, 2-way, 64 B lines", 24, 30)
    g = cache_grid(fig, 80, 44, sets=4, ways=2, target=(1, 0),
                   contents={(1, 0): "tag 0x1f3", (1, 1): "tag 0x044"}, hatched=[(2, 1)])
    ln = cache_line(fig, 24, g.bottom + 30, valid=1, dirty=0, tag="0x1f3",
                    data=[(0, "2a"), (1, "00"), (2, "00"), (3, "00"), (63, "00")],
                    ecc=[1, 0, 1, 1], faulted=("data", 0), leader_from=g.cell(1, 0),
                    leader_y=g.bottom)
    b = bits(fig, 24, ln.bottom + 40, 0x2a, 8, faulted=[3], name="block_offset 0")
    zoom(fig, ln.data_span(0), b.span(7, 0, "top"))
    for i, s in enumerate("MESI"):
        mesi_badge(fig, 400 + i * 34, 70, s, faulted=(s == "S"), target=(s == "E"))
    fig.label("S inverted, E outlined", 400, 120)


def dram_sheet(fig):
    fig.caption("DRAM bank anatomy", 24, 30)
    dram_bank(fig, 80, 44, rows=6, cols=20, row=2, col=5, faulted=[(2, 5)], target_row=2)

    def panel(fig, i, x, y, w):
        return dram_bank(fig, x + 4, y, rows=5, cols=8,
                         faulted=[[(2, 3)], [(2, 3), (4, 6)], [], [(1, 2)]][i],
                         hatched_rows=[[], [], [2], []][i], name=None, row_buffer=False).bottom
    small_multiples(fig, 230, ["single_bit", "multi_bit", "row", "retention"], panel)


def table_sheet(fig):
    rob(fig, 70, 20, [("add a0,a1,a2", "p12", 1, 1), ("lw a3,0(a0)", "p13", 1, 0),
                      ("beq a3,x0,8", "-", 0, 1)], head=0, tail=2, faulted=[(1, 4)])
    ras(fig, 480, 20, ["0x80000a14", "0x80000c40", "0x80000100"], struck=1)
    tlb_entry(fig, 70, 210, {"V": "1", "ASID": "0", "VPN": "0x80001", "PPN": "0x80001",
                             "perm": "rwx"}, faulted="V")


def table_sheet2(fig):
    rename_map(fig, 24, 20, [("a0", "p12"), ("a1", "p7"), ("a2", "p3")],
               ["p3", "p7", "p12", "p30"], wrong=("a0", "p30"), values=["", "", "0x2a", "0x0"])
    lsq(fig, 380, 20, [("store", "0x80001040", "0x2a"), ("load", "0x80001048", "")],
        target=0, hatched=[(0, 2)])
    entries(fig, 24, 230, ["phys", "value"], [("p12", "0x2a")], [56, 96], name=None,
            hatched=[(0, 1)])


def outcome_sheet(fig):
    fig.caption("triptych", 24, 0 + 14)

    def panel(fig, i, x, y, w):
        v = [0x2a, 0x22, 0x22][i]
        r = bits(fig, x, y + 40, v, 8, faulted=[3] if i == 1 else [],
                 hatched=[3] if i == 2 else [], name="a0",
                 marker=(3, "flip b=3") if i == 1 else None, value_pos="below")
        return r.bottom
    yb = triptych(fig, 24, panel)
    x = 24
    for o in OUTCOMES:
        x = outcome_chip(fig, x, yb + 24, o).x1 + 12
    outcome_chip(fig, 24, yb + 84, "latent_dirty", counts_as="masked")
    outcome_chip(fig, 220, yb + 84, "infrastructure_failure", counts_as="none")


def prop_sheet(fig):
    yb = propagation(fig, 24, [("flip bit 3 in a0", 1200, "inject"),
                                    ("first read: loop bound", 1206, "read"),
                                    ("result[2] differs", 1840, "value")], "sdc")
    yb = propagation(fig, yb + 16, [("flip bit 3 in t1", 900, "inject"),
                                    ("overwritten at icount 1840", 1840, "erase")], "masked",
                     outcome_sub="same as golden")


if __name__ == "__main__":
    save("example-bits", bits_sheet, "Bit strip sheet", "Test sheet for the bit strip primitives.")
    save("example-mem", mem_sheet, "Memory and arrows", "Test sheet for memory rows, nodes and arrows.")
    save("example-cache", cache_sheet, "Cache sheet", "Test sheet for the cache primitives.")
    save("example-dram", dram_sheet, "DRAM sheet", "Test sheet for the DRAM bank.")
    save("example-tables", table_sheet, "Structure tables sheet", "Test sheet for pipeline tables.")
    save("example-tables2", table_sheet2, "Rename map sheet", "Test sheet for the rename map and LSQ.")
    save("example-prop", prop_sheet, "Propagation sheet", "Test sheet for propagation strips.")
    save("example-outcomes", outcome_sheet, "Outcome sheet", "Test sheet for triptych, propagation and chips.")
