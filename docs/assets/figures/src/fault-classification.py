# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Fault classification: the decision path from a finished injection to its outcome.

The checks and their order are OutcomeClassifier.classify() in
fim/analysis/classifier.py: a framework marker in the error message
(infrastructure_failure), then crash_patterns on the console, then the time
or instruction limit, then the crash verdict (decide_crash, exit code
above 1 or an error in a run that did not complete), then fim_exit(1) or
detection_string, then the observable state compared with the golden run.
The first check that holds decides the outcome.
"""
from figlib import save, arrow, edge_label, outcome_chip, baseline_for

X = 24              # decision column
NW = 330            # decision node width
NH = 40             # decision node height
TOP = 52            # first node top
PITCH = 60          # node to node
CHIP_X = 424        # outcome column

STEPS = [
    ("Framework failure reported", "infrastructure_failure"),
    ("Crash pattern on the console", "crash"),
    ("Time or instruction limit hit", "timeout"),
    ("Backend crash verdict, or run cut short", "crash"),
    ("fim_exit(1) or detection string", "detected"),
    ("Result equals the golden run", "masked"),
]


def decision(fig, i, y, text):
    fig.rect(X, y, NW, NH, fill="node", stroke="border", sw=1, r=10)
    by = baseline_for(y + NH / 2, "demi", 16)
    fig.mono(str(i + 1), X + 16, baseline_for(y + NH / 2, "mono", 14), "sub")
    fig.name(text, X + 38, by)


def build(fig):
    fig.caption("a finished injection", X, 26)
    arrow(fig, [(X + NW / 2, 32), (X + NW / 2, TOP)])
    cx = X + NW / 2
    for i, (text, outcome) in enumerate(STEPS):
        y = TOP + i * PITCH
        decision(fig, i, y, text)
        cy = y + NH / 2
        chip_h = 60 if outcome == "infrastructure_failure" else 40
        outcome_chip(fig, CHIP_X, cy - chip_h / 2, outcome,
                     counts_as="none" if outcome == "infrastructure_failure" else None)
        arrow(fig, [(X + NW, cy), (CHIP_X, cy)])
        edge_label(fig, "yes", (X + NW + CHIP_X) / 2, cy + 5)
        # "no" leads down to the next check, or to sdc after the last one
        y_next = y + PITCH
        arrow(fig, [(cx, y + NH), (cx, y_next)])
        fig.label("no", cx + 10, y + NH + 15)
    sdc_y = TOP + len(STEPS) * PITCH
    outcome_chip(fig, cx - 40, sdc_y, "sdc", w=80)


if __name__ == "__main__":
    save("fault-classification", build, "Outcome decision order",
         "A finished injection goes through six checks in order, and the first that holds "
         "decides the outcome: a framework failure gives infrastructure_failure, a crash "
         "pattern on the console gives crash, a time or instruction limit gives timeout, "
         "the backend's crash verdict or a run cut short with an error gives crash, fim_exit(1) "
         "or the detection string gives detected, and a result equal to the golden run gives "
         "masked; "
         "otherwise the outcome is sdc.")
