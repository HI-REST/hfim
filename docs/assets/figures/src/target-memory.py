# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The fibonacci ELF memory map and the windows a memory campaign can draw from.

Addresses are the template benchmark's: result[64] (8-byte elements, 512
bytes) at 0x800001e0, which is all of .bss, then the 16 KB stack reservation
(__stack_bottom to __stack_top, 0x4000 bytes in the template linker script).
Segment widths are not to scale.
"""
from figlib import save, baseline_for

X0, X1 = 240, 696                       # the map, left (low address) to right
TEXT_END, BSS_END = 370, 520            # segment edges in px (not to scale)
LIVE_START = 610                        # sp_min, schematic


def bss_x(offset):
    """x of a byte offset inside result[] (512 bytes)."""
    return TEXT_END + (BSS_END - TEXT_END) * offset / 512


def build(fig):
    fig.caption("fibonacci ELF, low address to high (not to scale)", 24, 30)

    # Address ticks above the map.
    top = 70
    for x, s, a in [(X0, "0x80000000", "start"), (TEXT_END, "0x800001e0", "middle"),
                    (BSS_END, "0x800003e0", "middle"), (X1, "0x800043e0", "end")]:
        fig.mono(s, x, top - 10, "sub", anchor=a, size=12)

    # The map: one strip, three segments.
    h = 40
    segs = [(X0, TEXT_END, ".text", "code"), (TEXT_END, BSS_END, ".bss", "result[64]"),
            (BSS_END, X1, "stack", "16 KB reservation")]
    for a, b, nm, sub in segs:
        fig.rect(a, top, b - a, h, fill="group", stroke="border")
        fig.mono(nm, a + 10, top + 17, bold=True)
        fig.label(sub, a + 10, top + 34)
    fig.name("memory", 24, baseline_for(top + h / 2, "demi", 16))

    # Linker symbols under the stack.
    fig.mono("__stack_bottom", BSS_END, top + h + 18, "sub", anchor="middle", size=12)
    fig.mono("__stack_top", X1, top + h + 18, "sub", anchor="end", size=12)

    # One row per way of choosing the window.
    rows = [
        ("target_symbol: result", "one variable", TEXT_END, BSS_END, None),
        ("section: .bss", "one section", TEXT_END, BSS_END, None),
        ("memory_start, memory_end", "0x80000200 to 0x80000300", bss_x(32), bss_x(288), None),
        ("section: .stack", "the whole reservation", BSS_END, X1, None),
        ("section: .stack-live", "the part in use", LIVE_START, X1, "sp_min"),
    ]
    y = top + h + 44
    row_h = 52
    guide_bottom = y + row_h * len(rows) - 14
    for x in (X0, TEXT_END, BSS_END, X1):
        fig.line([(x, top + h + 26), (x, guide_bottom)], stroke="border", sw=1, layer="back")
    for key, sub, a, b, left_label in rows:
        fig.mono(key, 24, y + 4)
        fig.label(sub, 24, y + 22)
        bar_y, bar_h = y - 8, 22
        fig.rect(a, bar_y, b - a, bar_h, fill="node", stroke="main", sw=1.5, r=3)
        if left_label:
            fig.mono(left_label, a - 8, baseline_for(bar_y + bar_h / 2, "mono", 12), "sub",
                     anchor="end", size=12)
        y += row_h


save("target-memory", build, "Memory target windows",
     "The fibonacci memory map from 0x80000000: .text, then .bss holding result[64] "
     "from 0x800001e0, then the 16 KB stack up to __stack_top at 0x800043e0. "
     "Below it, one bar per way of choosing where a fault lands: target_symbol: result "
     "and section: .bss cover the same 512 bytes, memory_start and memory_end cover "
     "0x80000200 to 0x80000300, section: .stack covers the whole reservation, and "
     "section: .stack-live covers only the part from sp_min up to __stack_top.")
