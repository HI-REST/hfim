# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""nvm_tags drop mode: one writeback to NVMain is lost.

NVMainMemory::NvmTagFaultInjectDeterministic with an even fault_mask arms
a single-shot drop. RecordTagAccess captures the next write packet that
reaches NVMain; RequestComplete snapshots the old bytes, lets the write
complete, then functionally restores the old bytes. A later read of that
line returns the old value. The byte values are illustrative, not a
campaign row. Toggle mode (odd mask) changes no memory and is only named
in the footnote.
"""
from figlib import save, triptych, entries, inject_marker, outcome_chip, arrow

# stage: (line above the table, byte in main memory, lines below)
STAGES = [
    ("a write of 0x2a", 0x2A, ["a read gets 0x2a"]),
    (None, 0x00, ["the next write (0x2a)", "completes, then the old", "byte is put back"]),
    ("main memory still", 0x00, ["a read gets 0x00"]),
]


def build(fig):
    def panel(fig, i, x, y, w):
        top, value, below = STAGES[i]
        ty = y + 42
        if top:
            fig.label(top, x, y + 14, "ink")
        else:
            inject_marker(fig, x + 75, ty, "HFIM arms the drop")
        t = entries(fig, x, ty, ["main memory byte"], [(f"0x{value:02x}",)], [150],
                    target=0 if i == 1 else None,
                    hatched=[(0, 0)] if i == 2 else ())
        for k, s in enumerate(below):
            fig.label(s, x, t.y1 + 24 + 20 * k)
        yl = t.y1 + 24 + 20 * (len(below) - 1)
        if i == 2:
            cy = yl + 40
            arrow(fig, [(x + 40, yl + 10), (x + 40, cy)])
            return outcome_chip(fig, x, cy, "sdc", sub="if read before exit").y1
        return yl + 10

    yb = triptych(fig, 24, panel)
    fig.label("Odd fault_mask: one line flips between S and M in the tag store;", 24, yb + 30)
    fig.label("main memory is not changed.", 24, yb + 50)


if __name__ == "__main__":
    save("target-nvm-tags", build, "NVM tag store drop",
         "Golden: a write of 0x2a reaches main memory and a later read gets 0x2a. With an "
         "even fault_mask, HFIM arms a drop: the next write to main memory completes, then "
         "NVMain puts the old byte 0x00 back, so a later read gets 0x00 and the run is sdc "
         "if the line is read before the program exits. With an odd fault_mask, one line "
         "flips between S and M in the tag store and main memory is not changed.")
