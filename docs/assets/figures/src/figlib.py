# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""figlib: the shared figure library for the HFIM docs.

Every docs figure is a short script ``docs/assets/figures/src/<slug>.py``
that imports this module and calls ``save(slug, build, title, alt)``. The
library draws one visual grammar, in a light and a dark theme, and writes
``docs/assets/figures/<slug>-light.svg`` and ``<slug>-dark.svg``.

Rules the library enforces or makes the default
------------------------------------------------
* Width 720 px (``width="720"``), 24 px margins, height grows with content
  (a warning is printed above 480 px or when a mark leaves the canvas).
* All text is converted to SVG paths (Avenir Next and Menlo, read from
  ``/System/Library/Fonts`` at generation time). The output contains only
  ``<svg>``, ``<title>`` and ``<path>`` elements: no ``<text>``, no fonts, no
  ``<defs>`` or ids. Text smaller than 12 px raises ``ValueError``.
* Colors are named roles, never hex literals. Figure scripts pass role
  names (``"ink"``, ``"sub"``, ``"main"``, ``"masked"`` ...). Unknown names
  raise ``KeyError``.
* Hue encodes only two things: HFIM's injection action (``main``, teal)
  and the outcome (``masked`` green, ``sdc`` gold, ``detected`` blue,
  ``crash`` red-orange, ``timeout`` grey). Fault state is encoded by form:
  inverted cell (faulted), double border (stuck-at, held), 45 degree hatch
  (differs from golden), dashed grey frame (golden reference).
* Gold (``sdc``) and timeout grey only ever appear as the 3 px bar of an
  outcome chip, never as text or a thin line.
* One arrow style: 1.75 px stroke, 8 x 9 px chevron, 3 px gap before the
  target. Edges default to ``sub``; pass ``color="main"`` only for the edge
  that is HFIM's own action. Dashed edges (``dashed=True``) are grey and
  mean golden or reference only.

Type scale (``Fig`` helpers)
----------------------------
==========================  ====================  ======
use                         helper                size
==========================  ====================  ======
structure or node name      ``fig.name``          Demi 16
labels, sub text            ``fig.label``         Medium 14
column captions             ``fig.caption``       Demi 13, tracking 0.08, upper case
config names, hex, digits   ``fig.mono``          Menlo 14
bit indices, axis numbers   ``fig.mono(size=12)`` Menlo 12
outcome names               ``outcome_chip``      Menlo Bold 14
==========================  ====================  ======

Running a figure script
-----------------------
Use the FIM venv (it has fontTools)::

    /Users/heavenlydev/Desktop/UA/FIM/.venv/bin/python3 docs/assets/figures/src/<slug>.py

Set ``FIGLIB_OUT_DIR`` to write somewhere else (for trying the examples
below without touching the figures folder). Render to check::

    rsvg-convert -w 1440 docs/assets/figures/<slug>-light.svg -o /tmp/x.png

Examples, one per primitive
---------------------------
Each block is a complete script (run it from ``docs/assets/figures/src``).

Canvas, text, nodes and the one arrow style::

    from figlib import save, node, arrow, edge_label
    def build(fig):
        fig.caption("controller", 24, 30)
        a = node(fig, 24, 44, 160, 64, "Inject", "flip, multi-bit", focal=True)
        b = node(fig, 300, 44, 160, 64, "Backend", "QEMU")
        arrow(fig, [(a.x1, a.cy), (b.x0, b.cy)], color="main")
        edge_label(fig, "stop, corrupt, resume", (a.x1 + b.x0) / 2, a.cy - 9)
    save("demo-arrow", build, "Inject to backend",
         "HFIM's inject step stops the backend, corrupts the target and resumes it.")

Bit strip (single_bit_flip, stuck-at, hatch, golden, zoom)::

    from figlib import save, bits, zoom
    def build(fig):
        w = bits(fig, 24, 40, 0x22, 64, faulted=[3], name="a0")   # 10 px cells
        f = bits(fig, 24, 140, 0x22, 8, faulted=[3], marker=(3, "XOR (1 << 3)"))
        zoom(fig, w.span(7, 0, "bottom"), f.span(7, 0, "top"))  # the faulted byte
        bits(fig, 24, 210, 0x2a, 8, golden=True, name="golden")
        bits(fig, 24, 270, 0x2b, 8, held=[0], name="stuck_at_1")
        bits(fig, 24, 330, 0x22, 8, hatched=[3], name="loaded")
    save("demo-bits", build, "Bit flip in a0",
         "Register a0 holds 0x2a; HFIM flips bit 3, giving 0x22.")

Multi-bit with independent positions::

    from figlib import save, multibit
    def build(fig):
        multibit(fig, 24, 40, 0x0000000002000248, 64, [3, 6, 9, 25])
    save("demo-multibit", build, "Multi-bit fault",
         "Four bits at independently drawn positions 3, 6, 9 and 25 flip.")

Memory byte row::

    from figlib import save, mem_row, bits, zoom
    def build(fig):
        m = mem_row(fig, 24, 50, 0x80001040, [0x2a, 0, 0, 0], target=0)
        b = bits(fig, 24, 120, 0x22, 8, faulted=[3])
        zoom(fig, m.byte_span(0), b.span(7, 0, "top"))
    save("demo-mem", build, "Memory byte fault",
         "HFIM flips bit 3 of the byte at 0x80001040, so 0x2a becomes 0x22.")

Cache grid and one expanded line::

    from figlib import save, cache_grid, cache_line
    def build(fig):
        g = cache_grid(fig, 80, 50, sets=4, ways=2, target=(1, 0),
                       contents={(1, 0): "tag 0x1f3"})
        cache_line(fig, 24, g.y1 + 60, valid=1, dirty=0, tag="0x1f3",
                   data=[(0, "2a"), (1, "00"), (2, "00"), (63, "00")],
                   ecc=[1, 0, 1, 1], faulted=("data", 0), leader_from=g.cell(1, 0),
                   leader_y=g.bottom)
    save("demo-cache", build, "Cache line fault",
         "HFIM flips one data byte of the line in set 1, way 0.")

DRAM bank, row and column::

    from figlib import save, dram_bank
    def build(fig):
        dram_bank(fig, 80, 60, rows=6, cols=16, row=2, col=5, faulted=[(2, 5)])
    save("demo-dram", build, "DRAM cell fault",
         "One cell in bank 0, row 2, column 5 flips.")

Pipeline structure tables (ROB, LSQ, rename map, physical registers,
return-address stack, TLB entry)::

    from figlib import save, rob, lsq, rename_map, ras, tlb_entry, entries
    def build(fig):
        rob(fig, 80, 24, [("add a0,a1,a2", "p12", 1, 1), ("lw a3,0(a0)", "p13", 1, 0)],
            head=0, tail=1, faulted=[(1, 4)])
        ras(fig, 480, 24, ["0x80000a14", "0x80000c40", "0x80000100"], struck=1)
        lsq(fig, 80, 190, [("store", "0x80001040", "0x2a")], target=0)
        tlb_entry(fig, 80, 300, {"V": "1", "ASID": "0", "VPN": "0x80001",
                                 "PPN": "0x80001", "perm": "rwx"}, faulted="V")
    save("demo-tables", build, "Pipeline structures", "...")

    def build_rename(fig):    # rename map plus physical registers, one figure
        rename_map(fig, 24, 24, [("a0", "p12"), ("a1", "p7")],
                   ["p7", "p12", "p30"], wrong=("a0", "p30"), values=["", "0x2a", "0x0"])
        # any other structure: entries(fig, x, y, header, rows, widths, ...)
    save("demo-rename", build_rename, "Rename map redirect", "...")

MESI badge::

    from figlib import save, mesi_badge
    def build(fig):
        mesi_badge(fig, 24, 40, "S")
        mesi_badge(fig, 60, 40, "M", faulted=True)
    save("demo-mesi", build, "Coherence state flip", "A line in S reads as M.")

Before / at injection / after triptych::

    from figlib import save, triptych, bits
    def build(fig):
        def panel(fig, i, x, y, w):
            v = [0x2a, 0x22, 0x22][i]
            r = bits(fig, x, y + 20, v, 8, faulted=[3] if i == 1 else [],
                     hatched=[3] if i == 2 else [],
                     marker=(3, "flip b=3") if i == 1 else None, value_pos="below")
            return r.bottom
        triptych(fig, 24, panel)
    save("demo-triptych", build, "Before and after", "...")

Propagation strip ending in an outcome chip::

    from figlib import save, propagation
    def build(fig):
        propagation(fig, 40, [("flip bit 3 in a0", 1200, "inject"),
                              ("first read: loop bound", 1206, "read"),
                              ("result[2] differs", 1840, "value")], "sdc")
    save("demo-prop", build, "Fault reaches output", "...")

Outcome chip (also standalone)::

    from figlib import save, outcome_chip
    def build(fig):
        outcome_chip(fig, 24, 40, "masked", sub="same as golden")
        outcome_chip(fig, 200, 40, "latent_dirty", counts_as="masked")
    save("demo-chip", build, "Outcome chips", "...")

Small multiples (any number of equal panels, same geometry)::

    from figlib import save, small_multiples, dram_bank
    def build(fig):
        def panel(fig, i, x, y, w):
            return dram_bank(fig, x + 4, y + 20, rows=5, cols=8,
                             faulted=[[(2, 3)], [(2, 3), (4, 6)], [], []][i],
                             hatched_rows=[[], [], [2], []][i], name=None).bottom
        small_multiples(fig, 24, ["single_bit", "multi_bit", "row", "retention"], panel)
    save("demo-sm", build, "DRAM error models", "...")

See ``example.py`` in this folder for one script that uses every primitive.
"""
from __future__ import annotations

import math
import os
import sys
import warnings
from functools import lru_cache

from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTCollection

FIG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# --------------------------------------------------------------------- tokens
THEMES = {
    "light": dict(bg="#ffffff", node="#ffffff", group="#f6f8fa", border="#d0d7de",
                  ink="#0e283c", sub="#57606a", main="#128595", grey="#8c959f",
                  masked="#2f8f4e", sdc="#e0a21b", detected="#0a5068",
                  crash="#c8553d", timeout="#8a94a3"),
    "dark": dict(bg="#0d1117", node="#161b22", group="#11161d", border="#30363d",
                 ink="#e6edf3", sub="#8b949e", main="#1fa6b8", grey="#6e7681",
                 masked="#4fb872", sdc="#f8c23a", detected="#5aa9d6",
                 crash="#e0705a", timeout="#8b95a5"),
}
OUTCOMES = ("masked", "sdc", "detected", "crash", "timeout")
EXTENDED_OUTCOMES = ("latent_clean", "latent_dirty", "tag_false_hit", "tag_false_miss",
                     "tag_latent", "ecc_false_correct", "stuck_after_wear",
                     "infrastructure_failure")

WIDTH = 720
MARGIN = 24
GUTTER = 24
EDGE_W = 1.75
MIN_TEXT = 12
CELL = 24          # bit cell with a digit
CELL_SMALL = 10    # bit cell without a digit


def f(v):
    s = ("%.2f" % v).rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


# ------------------------------------------------------------- text to paths
# Copied from svg-out/src/textpath.py so the library is self-contained.
AVENIR = "/System/Library/Fonts/Avenir Next.ttc"
MENLO = "/System/Library/Fonts/Menlo.ttc"
FACES = {"bold": 0, "bolditalic": 1, "demi": 2, "demiitalic": 3, "italic": 4,
         "medium": 5, "mediumitalic": 6, "regular": 7, "heavy": 8, "heavyitalic": 9}


@lru_cache(None)
def _font(face):
    if face == "mono":
        return TTCollection(MENLO).fonts[0]
    if face == "monobold":
        return TTCollection(MENLO).fonts[1]
    return TTCollection(AVENIR).fonts[FACES[face]]


@lru_cache(None)
def _kern(face):
    font = _font(face)
    pairs, classes = {}, []
    if "GPOS" not in font:
        return pairs, classes
    g = font["GPOS"].table
    idx = set()
    for fr in g.FeatureList.FeatureRecord:
        if fr.FeatureTag == "kern":
            idx.update(fr.Feature.LookupListIndex)
    for i in sorted(idx):
        lk = g.LookupList.Lookup[i]
        for st in lk.SubTable:
            if lk.LookupType == 9:
                st = st.ExtSubTable
            if lk.LookupType not in (2, 9) or not hasattr(st, "Format"):
                continue
            cov = st.Coverage.glyphs
            if st.Format == 1:
                for gi, ps in zip(cov, st.PairSet):
                    for pv in ps.PairValueRecord:
                        v = pv.Value1.XAdvance if pv.Value1 and hasattr(pv.Value1, "XAdvance") else 0
                        if v and (gi, pv.SecondGlyph) not in pairs:
                            pairs[(gi, pv.SecondGlyph)] = v
            elif st.Format == 2:
                classes.append((set(cov), st.ClassDef1.classDefs, st.ClassDef2.classDefs,
                                st.Class1Record))
    return pairs, classes


def _kern_value(face, a, b):
    pairs, classes = _kern(face)
    if (a, b) in pairs:
        return pairs[(a, b)]
    for cov, cd1, cd2, recs in classes:
        if a in cov:
            c1 = cd1.get(a, 0)
            c2 = cd2.get(b, 0)
            try:
                v = recs[c1].Class2Record[c2].Value1
            except (IndexError, AttributeError):
                continue
            if v is not None and getattr(v, "XAdvance", 0):
                return v.XAdvance
    return 0


def _layout(text, face, size, x, y, anchor="start", tracking=0.0):
    """Return (path_d, width). y is the baseline. tracking in em units."""
    font = _font(face)
    upm = font["head"].unitsPerEm
    cmap = font.getBestCmap()
    gs = font.getGlyphSet()
    hmtx = font["hmtx"]
    names = [cmap.get(ord(ch), ".notdef") for ch in text]
    adv = []
    for i, n in enumerate(names):
        a = hmtx[n][0] + tracking * upm
        if i + 1 < len(names):
            a += _kern_value(face, n, names[i + 1])
        adv.append(a)
    width_u = sum(adv) - (tracking * upm if adv else 0)
    s = size / upm
    width = width_u * s
    if anchor == "middle":
        x -= width / 2
    elif anchor == "end":
        x -= width
    pen = SVGPathPen(gs, ntos=lambda v: ("%.1f" % v).rstrip("0").rstrip("."))
    cx = 0
    for n, a in zip(names, adv):
        gs[n].draw(TransformPen(pen, (s, 0, 0, -s, x + cx * s, y)))
        cx += a
    return pen.getCommands(), width


def measure(text, face="medium", size=14, tracking=0.0):
    """Width in px of ``text`` set in ``face`` at ``size``."""
    return _layout(text, face, size, 0, 0, tracking=tracking)[1]


@lru_cache(None)
def _cap(face):
    font = _font(face)
    os2 = font["OS/2"]
    cap = getattr(os2, "sCapHeight", 0) or 0.7 * font["head"].unitsPerEm
    return cap / font["head"].unitsPerEm


def baseline_for(cy, face, size):
    """Baseline that vertically centers capitals and digits on ``cy``."""
    return cy + _cap(face) * size / 2


def wrap(text, face, size, width):
    """Greedy word wrap; returns a list of lines no wider than ``width``."""
    words, lines, cur = text.split(" "), [], ""
    for w in words:
        cand = (cur + " " + w).strip()
        if cur and measure(cand, face, size) > width:
            lines.append(cur)
            cur = w
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return lines


# ------------------------------------------------------------------- canvas
class Box:
    """Geometry of a drawn element: x0, y0, x1, y1 plus helpers."""

    def __init__(self, x0, y0, x1, y1, **extra):
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        self.__dict__.update(extra)

    @property
    def w(self):
        return self.x1 - self.x0

    @property
    def h(self):
        return self.y1 - self.y0

    @property
    def cx(self):
        return (self.x0 + self.x1) / 2

    @property
    def cy(self):
        return (self.y0 + self.y1) / 2

    @property
    def bottom(self):
        return getattr(self, "_bottom", self.y1)

    def rect(self):
        return (self.x0, self.y0, self.w, self.h)


class Fig:
    """One theme's canvas. ``save`` creates it and passes it to ``build``.

    Coordinates are px in a ``width``-wide viewBox; the height is the lowest
    mark plus the margin unless ``fig.height`` is set by the build function.
    """

    def __init__(self, theme="light", width=WIDTH):
        self.theme = theme
        self.P = THEMES[theme]
        self.W = width
        self.M = MARGIN
        self.height = None
        self.layers = {"back": [], "mid": [], "front": []}
        self.bbox = [math.inf, math.inf, -math.inf, -math.inf]

    # -- colors and bookkeeping
    def c(self, role):
        if role not in self.P:
            raise KeyError(f"unknown color role {role!r}; use one of {sorted(self.P)}")
        return self.P[role]

    def _track(self, x0, y0, x1, y1):
        b = self.bbox
        b[0], b[1] = min(b[0], x0), min(b[1], y0)
        b[2], b[3] = max(b[2], x1), max(b[3], y1)

    def _add(self, layer, s):
        self.layers[layer].append(s)

    # -- shapes (all emitted as <path>)
    def rect(self, x, y, w, h, fill=None, stroke=None, sw=1.0, r=0.0, dash=None,
             layer="mid", inset_stroke=False):
        """Rectangle. fill/stroke are role names. ``inset_stroke`` keeps the
        stroke inside x, y, w, h."""
        if inset_stroke and stroke:
            x, y, w, h = x + sw / 2, y + sw / 2, w - sw, h - sw
        r = min(r, w / 2, h / 2)
        if r > 0:
            d = (f"M{f(x+r)},{f(y)}H{f(x+w-r)}A{f(r)},{f(r)} 0 0 1 {f(x+w)},{f(y+r)}"
                 f"V{f(y+h-r)}A{f(r)},{f(r)} 0 0 1 {f(x+w-r)},{f(y+h)}H{f(x+r)}"
                 f"A{f(r)},{f(r)} 0 0 1 {f(x)},{f(y+h-r)}V{f(y+r)}A{f(r)},{f(r)} 0 0 1 {f(x+r)},{f(y)}Z")
        else:
            d = f"M{f(x)},{f(y)}H{f(x+w)}V{f(y+h)}H{f(x)}Z"
        attrs = f' fill="{self.c(fill)}"' if fill else ' fill="none"'
        if stroke:
            attrs += f' stroke="{self.c(stroke)}" stroke-width="{f(sw)}"'
            if dash:
                attrs += f' stroke-dasharray="{dash}"'
        self._add(layer, f'<path{attrs} d="{d}"/>')
        self._track(x, y, x + w, y + h)

    def line(self, pts, stroke="border", sw=1.0, dash=None, layer="mid", cap="butt",
             opacity=None):
        d = "M" + " L".join(f"{f(x)},{f(y)}" for x, y in pts)
        a = f' stroke-dasharray="{dash}"' if dash else ""
        if opacity is not None:
            a += f' stroke-opacity="{f(opacity)}"'
        self._add(layer, f'<path d="{d}" fill="none" stroke="{self.c(stroke)}" '
                         f'stroke-width="{f(sw)}" stroke-linecap="{cap}"{a}/>')
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        self._track(min(xs), min(ys), max(xs), max(ys))

    def path(self, d, fill=None, stroke=None, sw=1.0, dash=None, layer="mid",
             bounds=None, extra=""):
        a = f' fill="{self.c(fill)}"' if fill else ' fill="none"'
        if stroke:
            a += f' stroke="{self.c(stroke)}" stroke-width="{f(sw)}" stroke-linejoin="round" stroke-linecap="round"'
        if dash:
            a += f' stroke-dasharray="{dash}"'
        self._add(layer, f'<path{a}{extra} d="{d}"/>')
        if bounds:
            self._track(*bounds)

    def hatch(self, x, y, w, h, layer="mid", inset=1.0):
        """45 degree hatch, 1 px ink lines at 35% opacity, 5 px pitch, clipped
        to the rectangle. Marks a value that differs from golden."""
        x0, y0, x1, y1 = x + inset, y + inset, x + w - inset, y + h - inset
        step = 5 * math.sqrt(2)
        segs = []
        c = x0 + y0 + step / 2
        while c < x1 + y1:
            ax, bx = max(x0, c - y1), min(x1, c - y0)
            if bx > ax:
                segs.append(f"M{f(ax)},{f(c-ax)}L{f(bx)},{f(c-bx)}")
            c += step
        if segs:
            self._add(layer, f'<path d="{"".join(segs)}" fill="none" stroke="{self.c("ink")}" '
                             f'stroke-opacity="0.35" stroke-width="1"/>')

    def plate(self, s, cx, cy, face="mono", size=14, pad=3):
        """A node-colored plate behind text that sits on a hatch, so the text
        stays readable. Call it after ``hatch`` and before the text."""
        w = measure(s, face, size) + 2 * pad
        h = size + 2 * pad - 4
        self.rect(cx - w / 2, cy - h / 2, w, h, fill="node", r=2, layer="mid")

    def chevron(self, x, y, dirn="right", color="sub", layer="back"):
        """The house 8 x 9 px arrowhead with its tip at (x, y)."""
        if dirn == "right":
            d = f"M{f(x-8)},{f(y-4.5)}L{f(x)},{f(y)}L{f(x-8)},{f(y+4.5)}Z"
        elif dirn == "left":
            d = f"M{f(x+8)},{f(y-4.5)}L{f(x)},{f(y)}L{f(x+8)},{f(y+4.5)}Z"
        elif dirn == "down":
            d = f"M{f(x-4.5)},{f(y-8)}L{f(x)},{f(y)}L{f(x+4.5)},{f(y-8)}Z"
        else:
            d = f"M{f(x-4.5)},{f(y+8)}L{f(x)},{f(y)}L{f(x+4.5)},{f(y+8)}Z"
        col = self.c(color)
        self._add(layer, f'<path d="{d}" fill="{col}" stroke="{col}" stroke-width="1" stroke-linejoin="round"/>')
        self._track(x - 9, y - 9, x + 9, y + 9)

    # -- text
    def text(self, s, x, y, size=14, face="medium", color="ink", anchor="start",
             tracking=0.0, layer="front"):
        """Set ``s`` as paths; y is the baseline. Returns the width."""
        if size < MIN_TEXT:
            raise ValueError(f"text {s!r} at {size}px is under the {MIN_TEXT}px minimum")
        if "\u2014" in s:
            raise ValueError(f"em dash in figure text {s!r}")
        d, w = _layout(s, face, size, x, y, anchor, tracking)
        if d:
            self._add(layer, f'<path fill="{self.c(color)}" d="{d}"/>')
        x0 = x - w / 2 if anchor == "middle" else (x - w if anchor == "end" else x)
        self._track(x0, y - size * 0.76, x0 + w, y + size * 0.24)
        return w

    def name(self, s, x, y, color="ink", anchor="start"):
        """Structure or node name: Avenir Demi 16."""
        return self.text(s, x, y, 16, "demi", color, anchor)

    def label(self, s, x, y, color="sub", anchor="start", size=14):
        """Label or sub text: Avenir Medium 14."""
        return self.text(s, x, y, size, "medium", color, anchor)

    def mono(self, s, x, y, color="ink", anchor="start", size=14, bold=False):
        """Literal config, CSV or register text: Menlo 14 (12 for indices)."""
        return self.text(s, x, y, size, "monobold" if bold else "mono", color, anchor)

    def caption(self, s, x, y, anchor="start"):
        """Column caption: Avenir Demi 13, tracking 0.08, upper case, sub."""
        return self.text(s.upper(), x, y, 13, "demi", "sub", anchor, tracking=0.08)

    def centered(self, s, cx, cy, face="mono", size=14, color="ink"):
        """Text centered on (cx, cy) by cap height."""
        return self.text(s, cx, baseline_for(cy, face, size), size, face, color, "middle")

    # -- output
    def svg(self, title, alt, slug=""):
        b = self.bbox
        if b[0] < -0.5 or b[2] > self.W + 0.5:
            warnings.warn(f"{slug}: marks leave the {self.W}px canvas: x from {b[0]:.0f} to {b[2]:.0f}")
        H = self.height or int(math.ceil(b[3] + self.M))
        if H > 480:
            warnings.warn(f"{slug}: figure is {H}px tall; above about 480px, split it")
        bg = f'<path fill="{self.c("bg")}" d="M0,0H{self.W}V{H}H0Z"/>'
        esc = alt.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        t = title.replace("&", "&amp;").replace("<", "&lt;")
        body = "\n".join(self.layers["back"] + self.layers["mid"] + self.layers["front"])
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.W} {H}" '
                f'width="{self.W}" height="{H}" role="img" aria-label="{esc}">'
                f"<title>{t}</title>\n{bg}\n{body}\n</svg>\n")


def save(slug, build, title, alt, width=WIDTH, out_dir=None):
    """Call ``build(fig)`` once per theme and write ``<slug>-light.svg`` and
    ``<slug>-dark.svg``. ``title`` is 2 to 4 words; ``alt`` is the one or two
    sentence alt text (also the Markdown alt). Returns the two paths."""
    out_dir = out_dir or os.environ.get("FIGLIB_OUT_DIR") or FIG_DIR
    n = len(title.split())
    if not 2 <= n <= 4:
        warnings.warn(f"{slug}: title {title!r} should be 2 to 4 words")
    if "diagram of" in alt.lower():
        warnings.warn(f"{slug}: alt text should not say 'diagram of'")
    paths = []
    for theme in ("light", "dark"):
        fig = Fig(theme, width)
        build(fig)
        p = os.path.join(out_dir, f"{slug}-{theme}.svg")
        with open(p, "w") as fh:
            fh.write(fig.svg(title, alt, f"{slug}-{theme}"))
        paths.append(p)
    print(" ".join(paths), file=sys.stderr)
    return paths


# --------------------------------------------------------------- the arrow
def arrow(fig, pts, color="sub", dashed=False, radius=10, axis=None):
    """The one edge style. ``pts`` is [(x, y), ...] from source to target.

    Two points on one axis: a straight edge. Two points off-axis: an S-curve
    along the dominant axis. Three or more points: an orthogonal polyline
    with rounded corners. The chevron tip stops 3 px before the last point.
    ``dashed=True`` draws the grey dashed golden or reference edge.
    ``axis="h"`` or ``"v"`` forces the S-curve direction (the edge then
    enters the target horizontally or vertically)."""
    if dashed and color == "sub":
        color = "grey"
    dash = "4 4" if dashed else None
    pts = [tuple(map(float, p)) for p in pts]
    (x0, y0), (x1, y1) = pts[0], pts[-1]
    if len(pts) == 2 and abs(x1 - x0) > 0.5 and abs(y1 - y0) > 0.5:
        horiz = axis == "h" if axis else abs(x1 - x0) >= abs(y1 - y0)
        if horiz:
            s = 1 if x1 > x0 else -1
            tip = x1 - 3 * s
            e = tip - 8 * s
            k = s * max(14.0, abs(e - x0) * 0.5)
            d = (f"M{f(x0)},{f(y0)} C{f(x0+k)},{f(y0)} {f(e-k)},{f(y1)} {f(e)},{f(y1)} "
                 f"L{f(e+s)},{f(y1)}")
            fig.path(d, stroke=color, sw=EDGE_W, dash=dash, layer="back",
                     bounds=(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
            fig.chevron(tip, y1, "right" if s > 0 else "left", color)
        else:
            s = 1 if y1 > y0 else -1
            tip = y1 - 3 * s
            e = tip - 8 * s
            k = s * max(14.0, abs(e - y0) * 0.5)
            d = (f"M{f(x0)},{f(y0)} C{f(x0)},{f(y0+k)} {f(x1)},{f(e-k)} {f(x1)},{f(e)} "
                 f"L{f(x1)},{f(e+s)}")
            fig.path(d, stroke=color, sw=EDGE_W, dash=dash, layer="back",
                     bounds=(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
            fig.chevron(x1, tip, "down" if s > 0 else "up", color)
        return
    # straight or orthogonal polyline
    px, py = pts[-2]
    L = math.hypot(x1 - px, y1 - py)
    ux, uy = (x1 - px) / L, (y1 - py) / L
    tip = (x1 - 3 * ux, y1 - 3 * uy)
    end = (tip[0] - 7 * ux, tip[1] - 7 * uy)
    seq = pts[:-1] + [end]
    d = f"M{f(seq[0][0])},{f(seq[0][1])}"
    for i in range(1, len(seq) - 1):
        ax, ay = seq[i - 1]
        bx, by = seq[i]
        cx, cy = seq[i + 1]
        l1, l2 = math.hypot(bx - ax, by - ay), math.hypot(cx - bx, cy - by)
        r = min(radius, l1 / 2, l2 / 2)
        p1 = (bx - (bx - ax) / l1 * r, by - (by - ay) / l1 * r)
        p2 = (bx + (cx - bx) / l2 * r, by + (cy - by) / l2 * r)
        d += f" L{f(p1[0])},{f(p1[1])} Q{f(bx)},{f(by)} {f(p2[0])},{f(p2[1])}"
    d += f" L{f(end[0])},{f(end[1])}"
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    fig.path(d, stroke=color, sw=EDGE_W, dash=dash, layer="back",
             bounds=(min(xs), min(ys), max(xs), max(ys)))
    dirn = ("right" if ux > 0.5 else "left" if ux < -0.5 else "down" if uy > 0 else "up")
    fig.chevron(tip[0], tip[1], dirn, color)


def edge_label(fig, s, x, y, color="sub", anchor="middle"):
    """A 14 px label on an edge, knocked out of the line with a bg plate.
    y is the baseline."""
    w = measure(s, "medium", 14)
    bx = x - w / 2 if anchor == "middle" else (x - w if anchor == "end" else x)
    fig.rect(bx - 5, y - 14, w + 10, 19, fill="bg", r=4, layer="front")
    fig.label(s, x, y, color, anchor)
    return w


def node(fig, x, y, w, h, name, sub=None, focal=False, fill="node", mono_name=False):
    """A structure or step card: Demi 16 name, Medium 14 sub line. ``focal``
    gives the 1.5 px main outline (use at most twice per figure)."""
    fig.rect(x, y, w, h, fill=fill, stroke="main" if focal else "border",
             sw=1.5 if focal else 1, r=10)
    if sub:
        if mono_name:
            fig.mono(name, x + 16, y + h / 2 - 4, bold=True)
        else:
            fig.name(name, x + 16, y + h / 2 - 3)
        fig.label(sub, x + 16, y + h / 2 + 17)
    else:
        if mono_name:
            fig.mono(name, x + 16, baseline_for(y + h / 2, "monobold", 14), bold=True)
        else:
            fig.name(name, x + 16, baseline_for(y + h / 2, "demi", 16))
    return Box(x, y, x + w, y + h)


def inject_marker(fig, x, y, label=None):
    """HFIM's injection event: a main chevron pointing down with its tip 3 px
    above ``y`` (the top of the target), and an optional sub label above."""
    fig.line([(x, y - 22), (x, y - 10)], stroke="main", sw=EDGE_W, layer="front", cap="round")
    fig.chevron(x, y - 3, "down", "main", layer="front")
    if label:
        fig.label(label, x, y - 28, anchor="middle")


# ---------------------------------------------------------------- bit strip
def bits(fig, x, y, value, width=8, faulted=(), held=(), hatched=(), golden=False,
         target=None, digits=None, indices="ends", name=None, show_hex=True,
         marker=None, cell=None, value_pos="auto", hex_digits=None):
    """One word as a row of cells, MSB on the left, bit 0 on the right.

    value      the value shown (pass the value after the fault on fault rows)
    faulted    bits drawn as inverted cells (the faulted bit)
    held       bits drawn inverted with a double border (stuck-at, permanent)
    hatched    bits that now differ from golden (45 degree hatch)
    golden     dashed grey frame around the row (golden reference)
    target     True outlines the row in main, an int outlines that bit
    digits     draw 0/1 digits; default when width <= 16 (24 px cells)
    indices    "ends" (bit N-1 and bit 0 above), "all" (index under each
               cell, 24 px cells only), "marked" (ends plus faulted/held
               indices under the row), or None
    name       register or variable name shown with the hex value
    marker     (bit, label) draws the injection chevron above that bit
    value_pos  "right", "above" (centered between the end indices),
               "below", None, or "auto" (right if it fits, else above,
               else below)

    Returns a Box with cx(bit), span(hi, lo, edge) and bottom."""
    if digits is None:
        digits = width <= 16
    if digits and width > 16:
        raise ValueError("draw digits only on rows of at most 16 cells")
    c = cell or (CELL if digits else CELL_SMALL)
    faulted, held, hatched = set(faulted), set(held), set(hatched)
    for b in faulted | held | hatched:
        if not 0 <= b < width:
            raise ValueError(f"bit {b} outside a {width}-bit row")
    x1 = x + width * c

    def left(b):
        return x + (width - 1 - b) * c

    # cells
    fig.rect(x, y, width * c, c, fill="node", layer="mid")
    for b in hatched - faulted - held:
        fig.hatch(left(b), y, c, c)
    for b in range(width):
        v = (value >> b) & 1
        lx = left(b)
        if b in held:
            fig.rect(lx + 0.5, y + 0.5, c - 1, c - 1, fill="bg", stroke="ink", sw=1.5, layer="mid")
            ins = 3.5 if c >= 16 else 2.5
            fig.rect(lx + ins, y + ins, c - 2 * ins, c - 2 * ins, fill="ink", layer="mid")
        elif b in faulted:
            fig.rect(lx, y, c, c, fill="ink", layer="mid")
        if digits:
            col = "bg" if (b in faulted or b in held) else "ink"
            if b in hatched and col == "ink":
                fig.plate(str(v), lx + c / 2, y + c / 2, "mono", 14 if c >= 20 else 12, pad=1)
            fig.centered(str(v), lx + c / 2, y + c / 2, "mono", 14 if c >= 20 else 12, col)
    # grid
    grid = [f"M{f(x)},{f(y+0.5)}H{f(x1)}", f"M{f(x)},{f(y+c-0.5)}H{f(x1)}"]
    for i in range(width + 1):
        gx = x + i * c
        if i == 0:
            gx += 0.5
        elif i == width:
            gx -= 0.5
        grid.append(f"M{f(gx)},{f(y)}V{f(y+c)}")
    fig.path("".join(grid), stroke="border", sw=1, layer="mid",
             bounds=(x, y, x1, y + c), extra="")
    # re-stroke held cells and byte ticks over the grid
    for b in held:
        fig.rect(left(b) + 0.75, y + 0.75, c - 1.5, c - 1.5, stroke="ink", sw=1.5, layer="mid")
    bottom = y + c
    if width > 16 and width % 8 == 0:
        ticks = "".join(f"M{f(x + i * 8 * c)},{f(y + c)}V{f(y + c + 5)}" for i in range(width // 8 + 1))
        fig.path(ticks, stroke="sub", sw=1, layer="mid", bounds=(x, y, x1, y + c + 5))
        bottom = y + c + 5
    # target / golden frames
    if target is True:
        fig.rect(x - 2.5, y - 2.5, width * c + 5, c + 5, stroke="main", sw=1.5, r=3, layer="front")
    elif isinstance(target, int) and not isinstance(target, bool):
        fig.rect(left(target) - 1.5, y - 1.5, c + 3, c + 3, stroke="main", sw=1.5, r=2, layer="front")
    if golden:
        fig.rect(x - 5, y - 5, width * c + 10, c + 10, stroke="grey", sw=1, r=4, dash="4 4", layer="front")
    # marker
    top = y - (5 if golden else 0)
    mk_range = None
    if marker:
        mb, ml = marker
        mx = left(mb) + c / 2
        inject_marker(fig, mx, y - (6 if golden else 0), ml)
        top = y - (6 if golden else 0) - (42 if ml else 24)
        lw = measure(ml, "medium", 14) if ml else 0
        mk_range = (min(mx - 6, mx - lw / 2), max(mx + 6, mx + lw / 2))
    # indices
    ends_y, ends_above = y - (10 if golden else 6), True
    if indices in ("ends", "marked"):
        a, z = f"bit {width - 1}", "bit 0"
        wa, wz = measure(a, "mono", 12), measure(z, "mono", 12)
        above = mk_range is None or not (mk_range[0] < x + wa + 2 or mk_range[1] > x1 - wz - 2)
        iy = (y - (10 if golden else 6)) if above else bottom + 16
        ends_y, ends_above = iy, above
        fig.mono(a, x, iy, "sub", size=12)
        fig.mono(z, x1, iy, "sub", "end", size=12)
        if not above:
            bottom = iy + 4
        else:
            top = min(top, iy - 13)
    if indices == "all":
        if c < 20:
            raise ValueError('indices="all" needs 24 px cells')
        for b in range(width):
            fig.mono(str(b), left(b) + c / 2, bottom + 16, "sub", "middle", size=12)
        bottom += 20
    if indices == "marked":
        last = -math.inf
        iy = bottom + 16
        for b in sorted(faulted | held, reverse=True):
            s = str(b)
            cx = left(b) + c / 2
            w = measure(s, "mono", 12)
            if cx - w / 2 > last + 3:
                fig.mono(s, cx, iy, "sub", "middle", size=12)
                last = cx + w / 2
        bottom = iy + 4
    labels_bottom = bottom
    # value
    if show_hex:
        nd = hex_digits or max(2, (width + 3) // 4)
        s = f"0x{value:0{nd}x}"
        if name:
            s = f"{name} = {s}"
        w = measure(s, "mono", 14)
        pos = value_pos
        if pos == "auto":
            if x1 + 14 + w <= fig.W - fig.M:
                pos = "right"
            elif ends_above and width * c >= w + 140 and (
                    mk_range is None or mk_range[1] < (x + x1 - w) / 2 - 8
                    or mk_range[0] > (x + x1 + w) / 2 + 8):
                pos = "above"
            else:
                pos = "below"
        if pos == "above":
            fig.mono(s, (x + x1) / 2, ends_y, anchor="middle")
            top = min(top, ends_y - 14)
        elif pos == "right":
            fig.mono(s, x1 + 14, baseline_for(y + c / 2, "mono", 14))
        elif pos == "below":
            fig.mono(s, x1, bottom + 20, anchor="end")
            bottom += 26
    box = Box(x, y, x1, y + c, cell=c, width=width, _bottom=bottom + (6 if golden else 0), top=top)
    box.left = left
    box.cx_bit = lambda b: left(b) + c / 2

    cells_bottom = max(labels_bottom, y + c + (5 if golden else 0))

    def span(hi, lo, edge="bottom"):
        """(x0, x1, y) of bits hi..lo for ``zoom``: edge "bottom" is under the
        cells and ticks, "top" is above every label of the row."""
        yy = cells_bottom if edge == "bottom" else top - 2
        return (left(hi), left(lo) + c, yy)
    box.span = span
    return box


def multibit(fig, x, y, value, width, positions, name=None, **kw):
    """multi_bit_count N: N inverted cells at independently drawn positions,
    with ``bit_positions: 3;6;9;25`` in mono under the row. Warns if the
    positions form one contiguous cluster (that teaches the wrong physics)."""
    pos = sorted(set(positions))
    if len(pos) >= 2 and pos[-1] - pos[0] == len(pos) - 1:
        warnings.warn(f"multi-bit positions {pos} form an adjacent cluster; HFIM draws "
                      "positions independently, pick a real row with spread positions")
    kw.setdefault("indices", "marked")
    r = bits(fig, x, y, value, width, faulted=pos, name=name, **kw)
    by = r.bottom + 20
    fig.mono("bit_positions: " + ";".join(str(p) for p in pos), x, by)
    r._bottom = by + 6
    return r


def zoom(fig, src, dst):
    """Zoom bracket from a span (x0, x1, y_bottom) of one row to a span
    (x0, x1, y_top) of another (the Ciechanowski build-up)."""
    sx0, sx1, sy = src
    dx0, dx1, dy = dst
    fig.path(f"M{f(sx0)},{f(sy+2)}V{f(sy+6)}H{f(sx1)}V{f(sy+2)}", stroke="grey", sw=1, layer="back")
    fig.line([(sx0, sy + 6), (dx0, dy - 4)], stroke="grey", sw=1, layer="back")
    fig.line([(sx1, sy + 6), (dx1, dy - 4)], stroke="grey", sw=1, layer="back")


def mem_row(fig, x, y, addr, data, target=None, faulted=(), hatched=(), byte_w=32):
    """A short memory row: ``0x80001040:`` then one cell per byte (hex).
    ``target`` outlines one byte index in main; faulted bytes are inverted.
    Returns a Box with byte_span(i) for ``zoom``."""
    a = f"0x{addr:08x}:"
    aw = fig.mono(a, x, baseline_for(y + 14, "mono", 14), "sub")
    bx = x + aw + 12
    for i, v in enumerate(data):
        lx = bx + i * byte_w
        inv = i in faulted
        fig.rect(lx, y, byte_w, 28, fill="ink" if inv else "node", stroke="border", layer="mid")
        if i in hatched and not inv:
            fig.hatch(lx, y, byte_w, 28)
            fig.plate(f"{v:02x}", lx + byte_w / 2, y + 14)
        fig.centered(f"{v:02x}", lx + byte_w / 2, y + 14, "mono", 14, "bg" if inv else "ink")
    if target is not None:
        lx = bx + target * byte_w
        fig.rect(lx - 1.5, y - 1.5, byte_w + 3, 31, stroke="main", sw=1.5, r=2, layer="front")
    box = Box(x, y, bx + len(data) * byte_w, y + 28)
    yb = y + 28 + (2 if target is not None else 0)
    box.byte_span = lambda i: (bx + i * byte_w, bx + (i + 1) * byte_w, yb)
    return box


# --------------------------------------------------------------- cache
def cache_grid(fig, x, y, sets=4, ways=2, cell_w=112, cell_h=30, set_labels=None,
               target=None, faulted=(), hatched=(), contents=None, ellipsis=True,
               name=None):
    """Cache as sets (rows) x ways (columns), with ``set i`` labels on the
    left, ``way j`` headers on top and a ``...`` row for the remaining sets.
    ``target`` (set, way) gets the main outline; ``faulted``/``hatched`` are
    lists of (set, way); ``contents`` maps (set, way) to a short mono string.
    ``x`` is the left edge of the grid (labels sit to its left).
    Returns a Box with cell(s, w) -> (x, y, w, h)."""
    contents = contents or {}
    set_labels = set_labels or [str(i) for i in range(sets)]
    hy = y
    if name:
        fig.name(name, x, y + 12)
        hy = y + 26
    for w in range(ways):
        fig.label(f"way {w}", x + w * cell_w + cell_w / 2, hy + 12, anchor="middle")
    gy = hy + 22

    def cell(s, w):
        return (x + w * cell_w, gy + s * cell_h, cell_w, cell_h)
    for s in range(sets):
        cy = gy + s * cell_h
        fig.label(f"set {set_labels[s]}", x - 12, baseline_for(cy + cell_h / 2, "medium", 14), anchor="end")
        for w in range(ways):
            cx, _, _, _ = cell(s, w)
            inv = (s, w) in faulted
            fig.rect(cx, cy, cell_w, cell_h, fill="ink" if inv else "node", stroke="border", layer="mid")
            if (s, w) in hatched and not inv:
                fig.hatch(cx, cy, cell_w, cell_h)
            if (s, w) in contents:
                fig.centered(contents[(s, w)], cx + cell_w / 2, cy + cell_h / 2, "mono", 14,
                             "bg" if inv else "ink")
    y1 = gy + sets * cell_h
    if ellipsis:
        for w in range(ways):
            fig.text("...", x + w * cell_w + cell_w / 2, y1 + 18, 14, "mono", "sub", "middle")
        fig.text("...", x - 12, y1 + 18, 14, "mono", "sub", "end")
    if target is not None:
        tx, ty, tw, th = cell(*target)
        fig.rect(tx - 1, ty - 1, tw + 2, th + 2, stroke="main", sw=1.5, r=2, layer="front")
    box = Box(x, y, x + ways * cell_w, y1, _bottom=y1 + (24 if ellipsis else 0))
    box.cell = cell
    return box


def cache_line(fig, x, y, valid=1, dirty=0, tag="0x1f3", data=((0, "2a"), (63, "00")),
               ecc=(1, 0, 1, 1), faulted=None, target=None, hatched=(), leader_from=None,
               data_bytes=64, byte_w=32, leader_y=None):
    """One expanded cache line: ``V | D | tag | data bytes 0 ... 63 | ECC``.

    data        list of (byte_index, "hex") to draw; a gap in the indices is
                drawn as ``...``
    ecc         check bits as 0/1 cells after a dotted divider, or None
    faulted     the faulted field: "valid", "dirty", "tag", ("data", i) or
                ("ecc", k); drawn inverted
    target      same keys, outlined in main
    hatched     same keys, hatched (differs from golden)
    leader_from (x, y, w, h) of a grid cell: grey zoom lines from it to
                this line
    leader_y    y where the zoom lines leave the grid (pass the grid's
                ``bottom``) so they do not cross the set labels

    Field widths are schematic, and the figure says "not to scale".
    Returns a Box with field(key) -> (x, y, w, h) and data_span(i)."""
    H = 30
    fields = {}
    cx = x
    hdr_y = y + 14
    top = y + 24

    def key_inv(k):
        return faulted == k

    def put(k, w, s, face="mono"):
        nonlocal cx
        inv = key_inv(k)
        fig.rect(cx, top, w, H, fill="ink" if inv else "node", stroke="border", layer="mid")
        if k in hatched and not inv:
            fig.hatch(cx, top, w, H)
            if s:
                fig.plate(s, cx + w / 2, top + H / 2, face)
        if s:
            fig.centered(s, cx + w / 2, top + H / 2, face, 14, "bg" if inv else "ink")
        fields[k] = (cx, top, w, H)
        cx += w
    fig.label("V", cx + 12, hdr_y, anchor="middle")
    put("valid", 24, str(valid))
    fig.label("D", cx + 12, hdr_y, anchor="middle")
    put("dirty", 24, str(dirty))
    tw = max(72, measure(tag, "mono", 14) + 20)
    fig.label("tag", cx + tw / 2, hdr_y, anchor="middle")
    put("tag", tw, tag)
    dx0 = cx
    prev = None
    for i, v in data:
        if prev is not None and i - prev > 1:
            fields[("gap", prev)] = (cx, top, 36, H)
            fig.rect(cx, top, 36, H, fill="node", stroke="border", layer="mid")
            fig.centered("...", cx + 18, top + H / 2, "mono", 14, "sub")
            cx += 36
        put(("data", i), byte_w, v)
        prev = i
    fig.label(f"data bytes 0 ... {data_bytes - 1}", (dx0 + cx) / 2, hdr_y, anchor="middle")
    if ecc:
        ex0 = cx + 6
        cx = ex0
        fig.label("ECC", ex0 + len(ecc) * 12, hdr_y, anchor="middle")
        for k, b in enumerate(ecc):
            put(("ecc", k), 24, str(b))
        # dotted divider between data and check bits
        fig.line([(ex0 - 3, top - 4), (ex0 - 3, top + H + 4)], stroke="sub", sw=1, dash="1 3",
                 layer="front", cap="round")
    for k in [target] if target is not None else []:
        fx, fy, fw, fh = fields[k]
        fig.rect(fx - 1.5, fy - 1.5, fw + 3, fh + 3, stroke="main", sw=1.5, r=2, layer="front")
    fig.label("not to scale", cx, top + H + 20, anchor="end")
    if leader_from:
        # two grey lines from the cell's lower corners to the line's ends,
        # drawn behind the grid so they emerge under the cell's column
        lx, ly, lw, lh = leader_from
        sy = max(leader_y or 0, ly + lh)
        fig.line([(lx, ly + lh), (lx, sy), (x, top - 24)], stroke="grey", sw=1, layer="back")
        fig.line([(lx + lw, ly + lh), (lx + lw, sy), (cx, top - 24)], stroke="grey", sw=1,
                 layer="back")
    box = Box(x, top, cx, top + H, _bottom=top + H + 24)
    box.field = lambda k: fields[k]
    box.data_span = lambda i: (fields[("data", i)][0], fields[("data", i)][0] + byte_w, top + H)
    return box


# --------------------------------------------------------------- DRAM
def dram_bank(fig, x, y, rows=6, cols=16, cell_w=16, cell_h=14, row=None, col=None,
              faulted=(), hatched_rows=(), target_row=None, row_buffer=True, bank=0,
              name="auto", row_labels=True):
    """A DRAM bank as a stack of row strips (Mutlu's model, simplified), with
    column ticks on top and a row buffer strip under it.

    row, col      row and column to label (``row r`` at the left, ``col c``
                  above); either may be None
    faulted       list of (row, col) cells drawn inverted
    hatched_rows  rows drawn hatched (a whole-row error)
    target_row    row outlined in main
    name          "auto" -> ``bank <bank>``, None for no name
    Returns a Box with cell(r, c) -> (x, y, w, h) and bottom."""
    faulted = set(faulted)
    ty = y
    if name:
        fig.name(f"bank {bank}" if name == "auto" else name, x, y + 12)
        ty = y + 24
    lbl_y = ty + 12
    tick_y = ty + (20 if col is not None else 0)
    gy = tick_y + 6
    W = cols * cell_w

    def cell(r, c):
        return (x + c * cell_w, gy + r * cell_h, cell_w, cell_h)
    ticks = "".join(f"M{f(x + c * cell_w + cell_w / 2)},{f(tick_y)}V{f(tick_y + 4)}" for c in range(cols))
    fig.path(ticks, stroke="sub", sw=1, layer="mid", bounds=(x, tick_y, x + W, tick_y + 4))
    if col is not None:
        fig.mono(f"col {col}", x + col * cell_w + cell_w / 2, lbl_y, "sub", "middle", size=12)
    fig.rect(x, gy, W, rows * cell_h, fill="node", layer="mid")
    for r in hatched_rows:
        fig.hatch(x, gy + r * cell_h, W, cell_h)
    for (r, c) in faulted:
        cx, cy, cw, ch = cell(r, c)
        fig.rect(cx, cy, cw, ch, fill="ink", layer="mid")
    grid = []
    for r in range(rows + 1):
        grid.append(f"M{f(x)},{f(gy + r * cell_h)}H{f(x + W)}")
    grid.append(f"M{f(x)},{f(gy)}V{f(gy + rows * cell_h)}M{f(x + W)},{f(gy)}V{f(gy + rows * cell_h)}")
    fig.path("".join(grid), stroke="border", sw=1, layer="mid", bounds=(x, gy, x + W, gy + rows * cell_h))
    # faint column dividers so cells read as cells
    cdiv = "".join(f"M{f(x + c * cell_w)},{f(gy)}V{f(gy + rows * cell_h)}" for c in range(1, cols))
    fig._add("mid", f'<path d="{cdiv}" fill="none" stroke="{fig.c("border")}" stroke-width="1" stroke-opacity="0.6"/>')
    if row is not None and row_labels:
        fig.mono(f"row {row}", x - 8, baseline_for(gy + row * cell_h + cell_h / 2, "mono", 12),
                 "sub", "end", size=12)
    if target_row is not None:
        fig.rect(x - 1.5, gy + target_row * cell_h - 1.5, W + 3, cell_h + 3, stroke="main", sw=1.5,
                 r=2, layer="front")
    bottom = gy + rows * cell_h
    if row_buffer:
        by = bottom + 10
        fig.rect(x, by, W, cell_h, fill="group", stroke="border", layer="mid")
        fig.label("row buffer", x + W / 2, by + cell_h + 17, anchor="middle")
        bottom = by + cell_h + 22
    box = Box(x, y, x + W, gy + rows * cell_h, _bottom=bottom)
    box.cell = cell
    return box


# ------------------------------------------------------- structure tables
def entries(fig, x, y, header, rows, widths, name=None, faulted=(), hatched=(),
            target=None, struck=(), pointers=None, mono_cols=None, row_h=28):
    """A hardware structure as a table of entries (one structure per figure).

    header    column names (Medium 14, sub)
    rows      list of row tuples (strings or ints, Menlo 14)
    widths    column widths in px
    faulted   (row, col) cells drawn inverted
    hatched   (row, col) cells hatched (differs from golden)
    target    row index outlined in main
    struck    row indices struck off (grey text and a line through)
    pointers  {"head": row, "tail": row}: labels with a short arrow at the left
    Returns a Box with cell(r, c) -> (x, y, w, h) and row_cy(r)."""
    faulted, hatched, struck = set(faulted), set(hatched), set(struck)
    ty = y
    if name:
        fig.name(name, x, y + 12)
        ty = y + 26
    hb = ty + 16
    xs = [x]
    for w in widths:
        xs.append(xs[-1] + w)
    for c, hname in enumerate(header):
        fig.label(hname, xs[c] + 10, hb)
    gy = hb + 10

    def cell(r, c):
        return (xs[c], gy + r * row_h, widths[c], row_h)
    for r, row in enumerate(rows):
        ry = gy + r * row_h
        fig.rect(x, ry, xs[-1] - x, row_h, fill="node", stroke="border", layer="mid")
        for c, v in enumerate(row):
            cx, cy, cw, ch = cell(r, c)
            inv = (r, c) in faulted
            if inv:
                fig.rect(cx, cy, cw, ch, fill="ink", layer="mid")
            elif (r, c) in hatched:
                fig.hatch(cx, cy, cw, ch)
                tw = measure(str(v), "mono", 14)
                fig.plate(str(v), cx + 10 + tw / 2, cy + ch / 2)
            if c:
                fig.line([(cx, cy), (cx, cy + ch)], stroke="border", layer="mid")
            col = "bg" if inv else ("grey" if r in struck else "ink")
            fig.mono(str(v), cx + 10, baseline_for(cy + ch / 2, "mono", 14), col)
        if r in struck:
            fig.line([(x + 6, ry + row_h / 2), (xs[-1] - 6, ry + row_h / 2)], stroke="ink", sw=1.5,
                     layer="front")
    if target is not None:
        ry = gy + target * row_h
        fig.rect(x - 1.5, ry - 1.5, xs[-1] - x + 3, row_h + 3, stroke="main", sw=1.5, r=2, layer="front")
    for pname, r in (pointers or {}).items():
        cy = gy + r * row_h + row_h / 2
        w = measure(pname, "mono", 12)
        fig.mono(pname, x - 34 - w, baseline_for(cy, "mono", 12), "sub", size=12)
        arrow(fig, [(x - 30, cy), (x, cy)])
    box = Box(x, y, xs[-1], gy + len(rows) * row_h)
    box.cell = cell
    box.row_cy = lambda r: gy + r * row_h + row_h / 2
    return box


def rob(fig, x, y, rows, head=None, tail=None, faulted=(), hatched=(), target=None,
        name="reorder buffer (ROB)"):
    """ROB as a linear buffer with ``head`` and ``tail`` pointers. ``rows``
    are (instruction, dst, src1_ready, src2_ready); the entry number is
    added as the first column. A faulted ready bit is (row, 3) or (row, 4)."""
    data = [(i,) + tuple(r) for i, r in enumerate(rows)]
    ptr = {}
    if head is not None:
        ptr["head"] = head
    if tail is not None and tail != head:
        ptr["tail"] = tail
    return entries(fig, x, y, ["#", "instruction", "dst", "rdy1", "rdy2"], data,
                   [36, 136, 52, 52, 52], name, faulted, hatched, target, pointers=ptr)


def lsq(fig, x, y, rows, faulted=(), hatched=(), target=None, name="load/store queue (LSQ)"):
    """LSQ entries as (kind, address, data). Add a ``bits`` strip under it
    for the 64-bit data of the faulted store."""
    return entries(fig, x, y, ["kind", "address", "data"], rows, [72, 120, 120], name,
                   faulted, hatched, target)


def phys_regs(fig, x, y, regs, values=None, faulted=(), hatched=(), target=None,
              name="physical registers"):
    """Physical register file column: (phys, value) rows."""
    values = values or [""] * len(regs)
    return entries(fig, x, y, ["phys", "value"], list(zip(regs, values)), [56, 96], name,
                   faulted, hatched, target)


def rename_map(fig, x, y, mapping, regs, wrong=None, values=None, gap=96,
               name="rename map"):
    """Rename map ``arch -> phys`` next to the physical registers.
    ``wrong=(arch, new_phys)``: that entry's phys field is inverted, a solid
    ink arrow goes to the wrong register and the old target stays as a dashed
    grey ghost arrow. Returns (map_box, regs_box)."""
    shown = []
    old = None
    for a, p in mapping:
        if wrong and a == wrong[0]:
            old = p
            shown.append((a, wrong[1]))
        else:
            shown.append((a, p))
    fr = [i for i, (a, _) in enumerate(shown) if wrong and a == wrong[0]]
    m = entries(fig, x, y, ["arch", "phys"], shown, [56, 56], name, faulted=[(r, 1) for r in fr])
    px = m.x1 + gap
    p = phys_regs(fig, px, y, regs, values, name="physical registers" if name else None)
    if wrong:
        r = fr[0]
        sy = m.row_cy(r)
        new_y = p.row_cy(regs.index(wrong[1]))
        old_y = p.row_cy(regs.index(old))
        for ty, kw in ((old_y, dict(dashed=True)), (new_y, dict(color="ink"))):
            if abs(ty - sy) < 0.5:
                arrow(fig, [(m.x1 + 2, sy), (px, ty)], **kw)
            else:
                arrow(fig, [(m.x1 + 2, sy), (px, ty)], axis="h", **kw)
    return m, p


def ras(fig, x, y, stack, struck=0, name="return-address stack"):
    """Return-address stack, top entry first, with a ``top`` pointer.
    ``struck`` entries are struck off the top. This is not a bit flip:
    say so in the caption."""
    return entries(fig, x, y, ["return address"], [(s,) for s in stack], [140], name,
                   struck=range(struck), pointers={"top": 0})


def tlb_entry(fig, x, y, fields, faulted=None, hatched=(), name="TLB entry", widths=None):
    """One TLB entry as a single row whose header is the field names.
    Note: in syscall-emulation (SE) mode a ``tlb`` injection finds no valid
    entry and has no effect; never draw an effect there."""
    keys = list(fields)
    widths = widths or [max(40, measure(str(fields[k]), "mono", 14) + 24, measure(k, "medium", 14) + 22)
                        for k in keys]
    fi = [(0, keys.index(faulted))] if faulted else []
    hi = [(0, keys.index(k)) for k in hatched]
    return entries(fig, x, y, keys, [tuple(fields[k] for k in keys)], widths, name, fi, hi)


# --------------------------------------------------------------- coherence
def mesi_badge(fig, x, y, state, faulted=False, target=False, size=CELL):
    """A coherence state (M, E, S, I, or any short state) in Menlo Bold 14
    inside a 24 px cell. ``faulted`` inverts it."""
    fig.rect(x, y, size, size, fill="ink" if faulted else "node", stroke="ink" if faulted else "border",
             layer="mid")
    fig.text(state, x + size / 2, baseline_for(y + size / 2, "monobold", 14), 14, "monobold",
             "bg" if faulted else "ink", "middle")
    if target:
        fig.rect(x - 1.5, y - 1.5, size + 3, size + 3, stroke="main", sw=1.5, r=2, layer="front")
    return Box(x, y, x + size, y + size)


# ---------------------------------------------------------- outcomes
def outcome_chip(fig, x, y, outcome, w=None, sub=None, counts_as=None):
    """The architecture outcome chip: card, 3 px left bar in the outcome
    color, Menlo Bold 14 name, optional Medium 14 sub line. Extended
    outcomes get the timeout grey bar and a ``counts as ...`` line
    (``counts_as`` is one of the five outcomes, or "none")."""
    if outcome in OUTCOMES:
        bar = outcome
    elif outcome in EXTENDED_OUTCOMES:
        bar = "timeout"
    else:
        raise ValueError(f"unknown outcome {outcome!r}")
    lines = []
    if sub:
        lines.append(sub)
    if outcome in EXTENDED_OUTCOMES:
        lines.append("counts as " + (counts_as or "none") if counts_as != "none" else "counts as no outcome")
    if w is None:
        w = max([measure(outcome, "monobold", 14)] + [measure(s, "medium", 14) for s in lines]) + 30
    h = 40 + 20 * len(lines)
    fig.rect(x, y, w, h, fill="node", stroke="border", r=10, layer="mid")
    fig.line([(x + 1.5, y + 9), (x + 1.5, y + h - 9)], stroke=bar, sw=3, layer="mid", cap="round")
    first = y + (h / 2 + 5 if not lines else 25)
    fig.mono(outcome, x + 14, first, bold=True)
    for i, s in enumerate(lines):
        fig.label(s, x + 14, first + 20 * (i + 1))
    return Box(x, y, x + w, y + h)


# ------------------------------------------------------ small multiples
def small_multiples(fig, y, captions, draw, x=None, w=None, gutter=GUTTER, frames=None, pad=8):
    """Equal panels side by side with the same geometry. ``draw(fig, i, x, y,
    w)`` draws panel i inside (x, y, w) and returns its bottom y. ``frames``
    is a list with "golden" (dashed grey frame) or None per panel.
    Returns the bottom y of the row."""
    x = fig.M if x is None else x
    w = (fig.W - 2 * fig.M) if w is None else w
    n = len(captions)
    pw = (w - (n - 1) * gutter) / n
    frames = frames or [None] * n
    bottoms = []
    for i, cap in enumerate(captions):
        px = x + i * (pw + gutter)
        fig.caption(cap, px, y + 13)
        bottoms.append(draw(fig, i, px + pad, y + 24 + pad, pw - 2 * pad))
    yb = max(bottoms) + pad
    for i in range(n):
        px = x + i * (pw + gutter)
        if frames[i] == "golden":
            fig.rect(px, y + 24, pw, yb - (y + 24), stroke="grey", sw=1, r=6, dash="4 4", layer="back")
    return yb


def triptych(fig, y, draw, captions=("golden", "at injection", "after"), **kw):
    """Before / at injection / after: three panels with the same geometry,
    the golden one in a dashed grey frame. ``draw(fig, i, x, y, w)`` as in
    ``small_multiples``; stage 0 is golden, 1 at injection, 2 after."""
    return small_multiples(fig, y, list(captions), draw, frames=["golden", None, None], **kw)


# --------------------------------------------------------- propagation
def propagation(fig, y, events, outcome, x=None, w=None, chip_w=None, outcome_sub=None,
                axis="icount"):
    """A propagation strip on an icount axis, ending in one outcome chip.

    events   list of (label, icount, kind); kind is "inject" (HFIM's action,
             main outline and chevron), "read" or "value" (a value that now
             differs from golden, hatched), or "erase" (the event that erased
             the fault, plain; use it before a masked chip)
    outcome  one of the outcome names
    The axis is ordinal (not to scale); the icount numbers are the labels.
    Returns the bottom y."""
    x = fig.M if x is None else x
    w = (fig.W - 2 * fig.M) if w is None else w
    n = len(events)
    if not 1 <= n <= 5:
        raise ValueError("a propagation strip holds 1 to 5 events")
    gap = 40
    chip_w = chip_w or max(112, measure(outcome, "monobold", 14) + 30,
                           measure(outcome_sub or "", "medium", 14) + 30)
    nw = (w - chip_w - n * gap) / n
    wrapped = [wrap(lbl, "medium", 14, nw - 20) for lbl, _, _ in events]
    nl = max(len(l) for l in wrapped)
    nh = 24 + 18 * nl
    ny = y + 30   # room for the inject chevron
    centers = []
    for i, ((lbl, ic, kind), lines) in enumerate(zip(events, wrapped)):
        nx = x + i * (nw + gap)
        focal = kind == "inject"
        fig.rect(nx, ny, nw, nh, fill="node", layer="mid", r=8)
        if kind in ("read", "value"):
            fig.hatch(nx, ny, nw, nh, inset=2)
        fig.rect(nx, ny, nw, nh, stroke="main" if focal else "border", sw=1.5 if focal else 1,
                 r=8, layer="mid")
        ty = ny + nh / 2 - 9 * (len(lines) - 1) + 5
        for k, s in enumerate(lines):
            if kind in ("read", "value"):
                tw = measure(s, "medium", 14)
                fig.rect(nx + nw / 2 - tw / 2 - 3, ty + 18 * k - 13, tw + 6, 17, fill="node", r=3,
                         layer="mid")
            fig.label(s, nx + nw / 2, ty + 18 * k, "ink", "middle")
        if focal:
            inject_marker(fig, nx + nw / 2, ny)
        if i:
            arrow(fig, [(nx - gap, ny + nh / 2), (nx, ny + nh / 2)])
        centers.append((nx + nw / 2, ic))
    # outcome chip
    cx0 = x + n * (nw + gap)
    ch =40 + (20 if outcome_sub else 0)
    cy = ny + nh / 2 - ch / 2
    outcome_chip(fig, cx0, cy, outcome, chip_w, sub=outcome_sub)
    arrow(fig, [(cx0 - gap, ny + nh / 2), (cx0, ny + nh / 2)])
    # axis
    ay = max(ny + nh, cy + ch) + 16
    fig.line([(centers[0][0], ay), (centers[-1][0], ay)], stroke="border", sw=1)
    for k, (cx, ic) in enumerate(centers):
        fig.line([(cx, ay - 3), (cx, ay + 3)], stroke="sub", sw=1)
        fig.mono(f"{axis} {ic}" if k == 0 else str(ic), cx, ay + 18, "sub", "middle", size=12)
    return ay + 22
