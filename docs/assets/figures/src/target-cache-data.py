# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache data fault: one byte of one valid line flips, and what happens next
depends on whether the CPU reads the byte or the line leaves the cache first.

Geometry is the gem5 template's L1D: 32 kB, 4-way, 64 B lines, so 128 sets.
The tags and the byte value are a worked example of that geometry, not a
campaign row. Empty cells are invalid lines: the seeded draw never picks
them. With cache ECC off (the default) the flip is written into the line's
data array itself (fim_controller.cc, injectCacheFault, the eccOff branch).
"""
from figlib import save, cache_grid, cache_line, bits, zoom, arrow, outcome_chip, wrap

RIGHT_X = 446          # left edge of the three consequence panels
RIGHT_W = 234


def build(fig):
    fig.caption("cache_l1d: 32 kB, 4-way, 64 B lines, 128 sets", 24, 30)

    contents = {(0, 0): "0x40000", (0, 2): "0x40031",
                (1, 0): "0x40001", (1, 2): "0x40004", (1, 3): "0x40020",
                (2, 1): "0x40002",
                (3, 0): "0x40003", (3, 1): "0x40033"}
    g = cache_grid(fig, 80, 44, sets=4, ways=4, cell_w=80, target=(1, 2),
                   contents=contents)

    ln = cache_line(fig, 24, g.bottom + 34, valid=1, dirty=0, tag="0x40004",
                    data=[(0, "00"), (1, "00"), (2, "22"), (3, "00"), (63, "00")],
                    ecc=None, faulted=("data", 2), leader_from=g.cell(1, 2),
                    leader_y=g.bottom)

    b = bits(fig, 24, ln.bottom + 70, 0x22, 8, faulted=[3],
             marker=(3, "XOR (1 << 3)"), show_hex=False)
    zoom(fig, ln.data_span(2), b.span(7, 0, "top"))
    fig.label("byte 2: 0x2a becomes 0x22", 24, b.bottom + 20, "ink")

    # Three things can happen to the line next.
    panels = [
        ("read by the CPU", "a load returns 0x22", 0x22, "hatched", None),
        ("evicted clean", "dropped; memory keeps 0x2a", 0x2a, "golden",
         "masked"),
        ("evicted dirty", "after a store to the line, the next level gets 0x22", 0x22,
         "hatched", None),
    ]
    y = 44
    trunk_x = b.x1 + 16
    src_y = b.cy
    targets = []
    for cap, text, val, kind, chip in panels:
        fig.caption(cap, RIGHT_X, y + 13)
        lines = wrap(text, "medium", 14, RIGHT_W)
        for k, s in enumerate(lines):
            fig.label(s, RIGHT_X, y + 34 + 18 * k, "ink")
        ry = y + 34 + 18 * (len(lines) - 1) + 14
        r = bits(fig, RIGHT_X + 8, ry, val, 8, hatched=[3] if kind == "hatched" else [],
                 golden=(kind == "golden"), indices=None, show_hex=False)
        fig.mono(f"0x{val:02x}", r.x1 + 12, r.cy + 5)
        targets.append(r.cy)
        y = r.bottom + 12
        if chip:
            c = outcome_chip(fig, RIGHT_X + 8, y, chip, sub="if never read first")
            y = c.y1 + 4
        y += 22

    for ty in targets:
        if abs(ty - src_y) < 1:
            arrow(fig, [(trunk_x, src_y), (RIGHT_X + 3, src_y)])
        else:
            arrow(fig, [(trunk_x, src_y), (RIGHT_X - 24, src_y), (RIGHT_X - 24, ty),
                        (RIGHT_X + 3, ty)])


if __name__ == "__main__":
    save("target-cache-data", build, "Cache data fault",
         "An L1D of 128 sets and 4 ways; HFIM picks one valid line, set 1 way 2 with tag "
         "0x40004, and flips bit 3 of its byte 2, so 0x2a becomes 0x22. "
         "If the CPU reads the byte, the program gets 0x22. If the line is evicted clean, "
         "the fault is dropped and the run is masked. If a store made the line dirty, its "
         "eviction writes 0x22 to the next level.")
