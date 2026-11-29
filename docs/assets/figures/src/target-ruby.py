# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Figure for manual/fault-targets/ruby-controllers.md.

One claim: Ruby holds the line of pingpong_var in four kinds of controller
state, and a ruby_* fault corrupts one byte of it in one place. The values
come from a real run of the nezha-c906-gem5 template's ruby_tbe campaign
(seed 7, injection 4): L1Cache-0 had no valid copy, so the injector took
L1Cache-1's copy of physical line 0x67440 and flipped bit 3 of byte 0,
0x9c -> 0x94.
"""
from figlib import save, node, arrow, entries, bits, zoom


def build(fig):
    ny, nh, nw = 56, 56, 136
    l1a = node(fig, 24, ny, nw, nh, "L1Cache-0", "no valid copy", mono_name=True)
    l2 = node(fig, 292, ny, nw, nh, "L2Cache-0", "shared L2", mono_name=True)
    l1b = node(fig, 560, ny, nw, nh, "L1Cache-1", "holds the line", mono_name=True)
    cy = l1a.cy

    # ruby_message_buffer: a message for the line, in flight from L1Cache-0
    mw = 84
    mx = (l1a.x1 + l2.x0) / 2 - mw / 2
    m = entries(fig, mx, cy - 40, ["message"], [("0x67440",)], [mw])
    arrow(fig, [(l1a.x1, cy), (m.x0, cy)])
    arrow(fig, [(m.x1, cy), (l2.x0, cy)])
    fig.mono("ruby_message_buffer", (l1a.x1 + l2.x0) / 2, m.y0 - 8, anchor="middle")

    # L1Cache-1 talks to the L2 directly
    arrow(fig, [(l1b.x0, cy), (l2.x1, cy)])

    # ruby_directory: the directory's copy of the line, in memory
    d = node(fig, 292, 192, nw, nh, "Directory-0", "memory copy", mono_name=True)
    arrow(fig, [(l2.cx, l2.y1), (d.cx, d.y0)])
    fig.mono("ruby_directory", d.cx, d.y1 + 22, anchor="middle")

    # ruby_tbe / ruby_mshr: the cache controller's TBE, or its cache entry
    fig.mono("ruby_tbe, ruby_mshr", 696, l1b.y1 + 26, anchor="end")
    t = entries(fig, 696 - 150, l1b.y1 + 32, ["line", "byte 0"], [("0x67440", "0x94")],
                [86, 64], faulted=[(0, 1)], target=0)

    # zoom: byte 0 of that copy, golden and after the flip
    y = 334
    bits(fig, 264, y, 0x9c, 8, golden=True, name="golden", value_pos="below")
    b = bits(fig, 504, y, 0x94, 8, faulted=[3], marker=(3, "flip bit 3"),
             name="byte 0", value_pos="below")
    cx, cyy, cw, ch = t.cell(0, 1)
    zoom(fig, (cx, cx + cw, t.y1 + 2), b.span(7, 0, "top"))


save("target-ruby", build, "Ruby controller state",
     "Ruby holds the line of pingpong_var, physical address 0x67440, in a cache "
     "controller's TBE or cache entry (ruby_tbe, ruby_mshr), in messages in flight "
     "(ruby_message_buffer) and in the directory's memory copy (ruby_directory). "
     "L1Cache-0 has no valid copy, so HFIM flips bit 3 of byte 0 in L1Cache-1's copy: "
     "0x9c becomes 0x94.")
