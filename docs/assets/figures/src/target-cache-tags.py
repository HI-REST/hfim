# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache tag fault: one flipped tag bit turns a hit into a miss, or a miss
into a hit on the wrong line.

Geometry is the gem5 template's L1D: 32 kB, 4-way, 64 B lines, so 128 sets
and the tag is address bits 13 and up. The line at 0x80008140 sits in set 5
with tag 0x40004. Flipping tag bit 1 makes it read 0x40006, the tag of
0x8000c140, which maps to the same set. The values are a worked example of
that geometry, not a campaign row.
"""
from figlib import save, small_multiples, entries, bits, arrow, outcome_chip, baseline_for

PANELS = [
    # lookup address, its tag, verdict text, outcome, chip sub line
    ("0x80008140", "0x40004", "golden: hit", "0x40006 != 0x40004: miss",
     "tag_false_miss", "line fetched again"),
    ("0x8000c140", "0x40006", "golden: miss", "0x40006 == 0x40006: hit",
     "tag_false_hit", "reads 0x80008140's data"),
]


def build(fig):
    def panel(fig, i, x, y, w):
        addr, tag, golden, verdict, outcome, sub = PANELS[i]
        fig.label("lookup", x, y + 14)
        fig.mono(addr, x + 56, y + 14)
        t = entries(fig, x, y + 22, ["tag", "set", "offset"],
                    [(tag, "5", "0x00")], [92, 44, 64])
        fig.label(golden, t.x1 + 12, baseline_for(t.row_cy(0), "medium", 14))

        fig.label("set 5, way 1: tag 0x40004, low 8 bits", x, t.y1 + 30)
        by = t.y1 + 84
        r = bits(fig, x, by, 0x06, 8, faulted=[1], marker=(1, "flip b=1"),
                 indices="ends", show_hex=False, target=True)
        fig.label("reads as", r.x1 + 12, baseline_for(r.cy - 9, "medium", 14))
        fig.mono("0x40006", r.x1 + 12, baseline_for(r.cy + 10, "mono", 14))

        vy = r.bottom + 40
        fig.mono(verdict, x, vy)
        cy = vy + 40
        arrow(fig, [(x + 40, vy + 8), (x + 40, cy)])
        c = outcome_chip(fig, x, cy, outcome, sub=sub, counts_as="its own outcome")
        return c.y1

    small_multiples(fig, 24, ["a hit becomes a miss", "a miss becomes a hit"], panel)


if __name__ == "__main__":
    save("target-cache-tags", build, "Cache tag fault",
         "The L1D line of address 0x80008140 sits in set 5 with tag 0x40004. HFIM flips "
         "tag bit 1, so the tag reads 0x40006. A lookup of 0x80008140 does not match "
         "and misses (tag_false_miss); a lookup of 0x8000c140, which golden misses, now "
         "matches and reads the other line's data (tag_false_hit).")
