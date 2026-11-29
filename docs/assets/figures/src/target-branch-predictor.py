# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Figure for manual/fault-targets/branch-predictor.md.

One claim: the branch_pred target does not flip a bit. HFIM pops entries
off the top of the return address stack of thread 0, so the top now points
at the return address of an outer caller.

The addresses are schematic. The pop count (2 here) is one of the 1 to 3
values gem5 draws.
"""
from figlib import save, entries, arrow, small_multiples

STACK = ["0x80000a14", "0x80000c40", "0x80000100"]


def build(fig):
    def panel(fig, i, x, y, w):
        if i == 0:
            b = entries(fig, x + 50, y + 4, ["return address"], [(s,) for s in STACK],
                        [140], pointers={"top": 0})
            fig.label("next return predicted to 0x80000a14", x, b.bottom + 24, color="ink")
            return b.bottom + 32
        b = entries(fig, x + 50, y + 4, ["return address"], [(s,) for s in STACK],
                    [140], struck=[0, 1], pointers={"top": 2})
        # HFIM's action: a teal arrow onto the popped entries
        my = (b.row_cy(0) + b.row_cy(1)) / 2
        arrow(fig, [(b.x1 + 34, my), (b.x1, my)], color="main")
        fig.label("HFIM pops", b.x1 + 40, my - 13, color="ink")
        fig.label("1 to 3", b.x1 + 40, my + 5)
        fig.label("entries", b.x1 + 40, my + 23)
        fig.label("next return predicted to 0x80000100", x, b.bottom + 24, color="ink")
        return b.bottom + 32

    small_multiples(fig, 24, ["golden run", "after the fault"], panel,
                    frames=["golden", None])


save("target-branch-predictor", build, "Return address stack pops",
     "Left, the golden run: the return address stack holds three return "
     "addresses and its top, 0x80000a14, predicts the next return. Right, "
     "after the fault: HFIM has popped the top two entries, so the next "
     "return is predicted to the outer caller's address 0x80000100. No bit "
     "is flipped.")
