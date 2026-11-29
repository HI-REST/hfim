# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Stuck-at fault model: two figures from one script.

model-stuck-at              one bit forced to 1 or to 0, and the case where
                            the bit already holds the stuck value (no change)
model-stuck-at-persistence  the same stuck-at-1 fault, transient versus
                            permanent, while the program writes the register

Values are from real OVP runs of a small test program that loads t0 with 1,
then writes 2, 4 and 7 to it and stores each value it reads:

* stuck_at_1, bit 0 of t0: 0x4 -> 0x5 (row 2) and 0x1 -> 0x1 (row 1, already
  1), outcome sdc with fault_persistence: permanent, masked with transient.
  The permanent run's evidence records the re-applications: the program's 2
  is stored as 3, its 4 as 5, and its 7 is kept (bit 0 already set).
* stuck_at_0, bit 0 of t5: 0x1 -> 0x0 (outcome sdc).
"""
from figlib import save, bits, outcome_chip, measure

X = 24


def panel_force(fig, i, x, y, w):
    before, after, note, held = [
        (0x04, 0x05, "OR (1 << 0)", [0]),
        (0x01, 0x00, "AND NOT (1 << 0)", [0]),
        (0x01, 0x01, "already 1: no change", [0]),
    ][i]
    reg = "t5" if i == 1 else "t0"
    r1 = bits(fig, x, y + 22, before, 8, golden=True, show_hex=False)
    fig.mono(f"{reg} = 0x{before:02x}", x, r1.bottom + 18)
    fig.label(note, x, r1.bottom + 44)
    r2 = bits(fig, x, r1.bottom + 64, after, 8, held=held, indices=None, show_hex=False)
    fig.mono(f"{reg} = 0x{after:02x}", x, r2.bottom + 22)
    return r2.bottom + 28


def build_force(fig):
    from figlib import small_multiples
    small_multiples(fig, 16, ["stuck_at_1, bit 0", "stuck_at_0, bit 0",
                              "stuck_at_1, bit 0"], panel_force)


# columns: the fault's instant, then the program's three writes to t0
COLS = ["at the fault", "writes 2", "writes 4", "writes 7"]
GOLDEN = [0x1, 0x2, 0x4, 0x7]
ROWS = [
    # name, values, held per column, HFIM writes per column, note per column, outcome
    ("golden", GOLDEN, [[], [], [], []], [False] * 4, ["", "", "", ""], None),
    ("transient", [0x1, 0x2, 0x4, 0x7], [[0], [], [], []], [True, False, False, False],
     ["forced", "overwritten", "", ""], "masked"),
    ("permanent", [0x1, 0x3, 0x5, 0x7], [[0], [0], [0], [0]], [True, True, True, False],
     ["forced", "re-applied", "re-applied", "kept"], "sdc"),
]
COL_X = 128
PITCH = 124
CHIP_X = 612


def build_persist(fig):
    fig.caption("low 4 bits of t0, stuck_at_1 on bit 0", X, 30)
    hy = 64
    for j, c in enumerate(COLS):
        fig.caption(c, COL_X + j * PITCH, hy)
    y = hy + 22
    for name, vals, held, acts, notes, outcome in ROWS:
        fig.name(name, X, y + 18)
        for j, v in enumerate(vals):
            x = COL_X + j * PITCH
            r = bits(fig, x, y, v, 4, held=held[j], golden=(name == "golden"),
                     target=0 if acts[j] else None, indices=None, show_hex=False)
            hx = f"0x{v:x}"
            fig.mono(hx, x, r.bottom + 21)
            if notes[j]:
                fig.label(notes[j], x + measure(hx, "mono", 14) + 10, r.bottom + 21)
        if outcome:
            outcome_chip(fig, CHIP_X, y - 8, outcome, w=720 - 24 - CHIP_X)
        y += 72


if __name__ == "__main__":
    save("model-stuck-at", build_force, "Stuck-at bit forcing",
         "Stuck-at-1 on bit 0 turns t0 = 0x04 into 0x05, and stuck-at-0 on bit 0 turns "
         "t5 = 0x01 into 0x00. When bit 0 of t0 already holds 1, stuck-at-1 leaves 0x01 "
         "unchanged.")
    save("model-stuck-at-persistence", build_persist, "Transient versus permanent",
         "Stuck-at-1 on bit 0 of t0, then the program writes 2, 4 and 7. A transient fault "
         "is overwritten, so t0 holds 2, 4, 7 as in the golden run: masked. A permanent "
         "fault is re-applied after each write, so t0 holds 3, 5, 7: sdc.")
