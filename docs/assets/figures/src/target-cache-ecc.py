# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Cache ECC check-bit fault: one check bit flips, the decoder miscorrects.

The line address, byte offset and mask are the ones gem5 logged for a real
ecc_parity_l1d injection on the fibonacci benchmark (blkAddr=0x6e740,
offset=12, mask=0x08; injection_report.json: set=29, way=0,
original_value=0x00). The miscorrected data bit follows the model in
BaseCache::applyFimEccDecode: (offset + mask) & 7 = (12 + 8) & 7 = 4, so
the CPU reads 0x10. Check-bit values are not modelled, so they carry no
digits.
"""
from figlib import (save, node, arrow, edge_label, bits, zoom, cache_line,
                    outcome_chip)

BLANK8 = 0  # check bits: positions only, no values


def build(fig):
    fig.caption("l1d line 0x6e740, set 29", 24, 30)
    ln = cache_line(fig, 24, 40, valid=1, dirty=1, tag="0x37",
                    data=[(0, ""), (12, ""), (63, "")],
                    ecc=["", "", "", ""], target=("data", 12))

    # zoom 1: data byte 12; zoom 2: the check bits stored for it
    row_y = ln.bottom + 58
    d = bits(fig, 24, row_y, 0x00, 8, indices="all", value_pos="right")
    fig.label("data byte 12", 24, row_y + 62)
    zoom(fig, ln.data_span(12), d.span(7, 0, "top"))

    cx0 = 300
    c = bits(fig, cx0, row_y, BLANK8, 8, digits=False, cell=24, show_hex=False,
             faulted=[3], marker=(3, "flip check bit 3"), indices="all")
    fig.label("its check bits", cx0, row_y + 62)
    ex, ey, ew, eh = ln.field(("ecc", 0))
    ex1 = ln.field(("ecc", 3))[0] + 24
    zoom(fig, (ex, ex1, ey + eh), c.span(7, 0, "top"))

    # the decoder on the read path
    dec_y = row_y + 104
    dec = node(fig, 24, dec_y, 468, 56, "SECDED decoder", "next read of byte 12")
    arrow(fig, [(d.x0 + 150, row_y + 70), (d.x0 + 150, dec.y0)])
    arrow(fig, [(c.x0 + 150, row_y + 70), (c.x0 + 150, dec.y0)])

    # what the CPU receives: data bit 4 changed by the decoder
    out_y = dec.y1 + 48
    o = bits(fig, 24, out_y, 0x10, 8, hatched=[4], indices="all", value_pos="right")
    fig.label("byte 12 as the CPU reads it", 24, out_y + 62)
    arrow(fig, [(o.x0 + 150, dec.y1), (o.x0 + 150, out_y)])
    edge_label(fig, "decoder flips data bit 4", o.x0 + 162, (dec.y1 + out_y) / 2 + 5,
               anchor="start")

    chip = outcome_chip(fig, cx0 + 36, out_y - 4, "ecc_false_correct", counts_as="none")
    arrow(fig, [(o.x1 + 64, out_y + 12), (chip.x0, out_y + 12)])


save("target-cache-ecc", build, "Check-bit fault miscorrects",
     "An L1D line at 0x6e740 holds data byte 12, value 0x00, and the check bits that "
     "protect it. HFIM flips check bit 3 (mask 0x08); the data is untouched. On the next "
     "read the SECDED decoder takes the wrong check bit for a data error and flips data "
     "bit 4, so the CPU reads 0x10: ecc_false_correct.")
