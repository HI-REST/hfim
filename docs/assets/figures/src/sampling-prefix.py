# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""sampling_prefix: why the stop check reads the contiguous prefix only.

Four workers, one moment of a sampled campaign: injections 1 to 9, 11, 12
and 14 have finished; 10, 13, 15 and 16 are still running (a timeout takes
longer than a masked run). The checkpoint at 10 waits for injection 10: the
decision reads 1 to 10 once 10 finishes, never 11, 12 or 14 in its place
(docs/manual/statistical-sampling.md, "How a campaign stops").
"""
from figlib import save, baseline_for

N = 16
DONE = set(range(1, 10)) | {11, 12, 14}
CELL = 30
GAP = 4
X0 = 146           # left edge of cell 1
LX = 24            # row labels
CHECKPOINT = 10


def cell_x(i):
    return X0 + (i - 1) * (CELL + GAP)


def build(fig):
    fig.caption("injection index", X0, 30)

    y = 56
    for i in range(1, N + 1):
        x = cell_x(i)
        if i in DONE:
            fig.rect(x, y, CELL, CELL, fill="sub", stroke="sub", r=3)
            fig.centered(str(i), x + CELL / 2, y + CELL / 2, color="bg")
        else:
            fig.rect(x, y, CELL, CELL, fill="node", stroke="grey", sw=1.25, r=3, dash="3,3")
            fig.centered(str(i), x + CELL / 2, y + CELL / 2, color="sub")
    fig.label("filled: finished", LX, baseline_for(y + CELL / 2, "medium", 14) - 9, color="ink")
    fig.label("dashed: running", LX, baseline_for(y + CELL / 2, "medium", 14) + 11)

    # The checkpoint: a line after index 10.
    cx = cell_x(CHECKPOINT) + CELL + GAP / 2
    fig.line([(cx, y - 12), (cx, y + CELL + 12)], stroke="main", sw=1.75, cap="round",
             layer="front")
    fig.label(f"checkpoint {CHECKPOINT}", cx + 6, y - 14, color="ink")

    # The contiguous prefix: a bracket under 1..9.
    by = y + CELL + 14
    x1, x9 = cell_x(1), cell_x(9) + CELL
    fig.line([(x1, by - 6), (x1, by), (x9, by), (x9, by - 6)], stroke="main", sw=1.75,
             cap="round")
    fig.label("contiguous prefix: 1 to 9", (x1 + x9) / 2, by + 20, color="ink",
              anchor="middle")

    # What is read, and what waits.
    ty = by + 58
    lines = (
        "The checkpoint at 10 waits until injection 10 finishes, then reads 1 to 10.",
        "Injections 11, 12 and 14 finished first but are not read in its place: a",
        "decision on whichever runs finish first would undercount the slow outcomes.",
    )
    for k, s in enumerate(lines):
        fig.label(s, LX, ty + 22 * k)


if __name__ == "__main__":
    save("sampling-prefix", build, "Contiguous prefix",
         "Injections 1 to 16 at one moment of a sampled campaign with four workers. "
         "Injections 1 to 9, 11, 12 and 14 have finished; 10, 13, 15 and 16 are still "
         "running. The checkpoint at 10 waits for injection 10 and then reads 1 to 10. "
         "Injections 11, 12 and 14 are not read in its place.")
