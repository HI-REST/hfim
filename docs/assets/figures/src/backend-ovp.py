# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""backend-ovp: how one fault is injected on the OVP backend.

A sequence over three lifelines: HFIM's OVP controller, HFIM's driver
process (hfim-ovp-driver) and the OVP RISC-V processor model it runs. The
records are the driver protocol's (PROTOCOL.md in hfim-sim-ovp):
READY, FAULT, STOPPED, WRITE, WRITTEN, RESUME, END/OBS/DONE. HFIM computes
the faulty value (fim/core/fault_models.apply_fault_mask); the driver only
writes it and reads it back. The register and values are illustrative.
"""
from figlib import save, node, arrow, measure

HFIM, DRV, MODEL = 114, 360, 606
NODE_W, NODE_H, TOP = 180, 64, 24


def mono_label(fig, s, x, y):
    """A mono edge label knocked out of the line, baseline y."""
    w = measure(s, "mono", 14)
    fig.rect(x - w / 2 - 5, y - 14, w + 10, 19, fill="bg", r=4, layer="front")
    fig.mono(s, x, y, color="ink", anchor="middle")


def text_label(fig, s, x, y):
    w = measure(s, "medium", 14)
    fig.rect(x - w / 2 - 5, y - 14, w + 10, 19, fill="bg", r=4, layer="front")
    fig.label(s, x, y, anchor="middle")


def build(fig):
    node(fig, HFIM - NODE_W / 2, TOP, NODE_W, NODE_H, "HFIM controller",
         "computes the fault")
    node(fig, DRV - NODE_W / 2, TOP, NODE_W, NODE_H, "hfim-ovp-driver",
         "one process per run", mono_name=True)
    node(fig, MODEL - NODE_W / 2, TOP, NODE_W, NODE_H, "OVP RISC-V model",
         "from your SDK")

    # (from, to, label, literal record?, HFIM's own action?)
    msgs = [
        (DRV, HFIM, "READY", True, False),
        (HFIM, DRV, "FAULT reg=a0 coord=500", True, False),
        (DRV, MODEL, "stop before instruction 500", False, False),
        (DRV, HFIM, "STOPPED original=0x2a", True, False),
        (HFIM, DRV, "WRITE value=0x22", True, True),
        (DRV, MODEL, "write a0, read it back", False, True),
        (DRV, HFIM, "WRITTEN readback=0x22", True, False),
        (HFIM, DRV, "RESUME", True, False),
        (DRV, MODEL, "run to fim_exit", False, False),
        (DRV, HFIM, "END reason=exit, OBS, DONE", True, False),
    ]
    y0, step = 130, 34
    last = y0 + step * (len(msgs) - 1)
    for x in (HFIM, DRV, MODEL):
        fig.line([(x, TOP + NODE_H), (x, last + 18)], stroke="border", sw=1, layer="back")

    for i, (a, b, s, literal, ours) in enumerate(msgs):
        y = y0 + i * step
        arrow(fig, [(a, y), (b, y)], color="main" if ours else "sub")
        mid = (a + b) / 2
        if literal:
            mono_label(fig, s, mid, y - 8)
        else:
            text_label(fig, s, mid, y - 8)
        if s.startswith("WRITE value"):
            # Where the value comes from: HFIM's fault model on the original.
            fig.mono("XOR (1<<3)", HFIM - 8, y - 8, color="sub", anchor="end", size=12)


save("backend-ovp", build, "OVP fault injection",
     "HFIM's controller asks its OVP driver for a fault on a0 before instruction 500. The "
     "driver stops the RISC-V model there and reports a0 = 0x2a; HFIM flips bit 3 and sends "
     "0x22; the driver writes it, reads it back, resumes the program to fim_exit and reports "
     "how the run ended and the observed bytes.")
