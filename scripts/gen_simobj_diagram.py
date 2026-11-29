#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""Generate a containment box-diagram SVG from a gem5 config.json.

Usage:
    python3 scripts/gen_simobj_diagram.py <config.json> [-o out.svg] [--title T]

Every SimObject in the tree becomes a nested box; every scalar parameter is
listed inside its owning box. Port connections (cpu_side / mem_side / port
references) are rendered as labelled edges between boxes after layout.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Anonymize server-absolute paths that leak through campaign config.json.
# Replaces `/srv/fm/users/<user>/...` and `/home/<user>/...` with a stable
# placeholder so published diagrams stay informative without exposing
# server layout or user accounts.
_ANON_PATH_RE = re.compile(
    r"(/srv/hfim?/users/[^/\"\'\s\]]+|/home/[^/\"\'\s\]]+)(/[^\"\'\s\]]*)?"
)


def anonymize_path(s: str) -> str:
    return _ANON_PATH_RE.sub(lambda m: "<workspace>" + (m.group(2) or ""), s)

# ── tunables ────────────────────────────────────────────────────────────────
PAD_X = 12
PAD_TOP = 38        # space for title + class line
PAD_BOTTOM = 10
GAP_Y = 90          # vertical gap between sibling rows (room for port labels/arcs)
GAP_X = 24
LINE_H = 12         # height of one param line
HEADER_H = 32       # bg header strip inside a box
MIN_BOX_W = 180
MAX_BOX_W = 320
CHAR_W = 6.2        # approx monospace char width @ 10px
MAX_ROW_W = 5400    # wrap children into multiple rows after this width

PALETTE = {
    "Root":        ("#0f172a", "#1e293b"),
    "System":      ("#3730a3", "#4338ca"),
    "Cache":       ("#15803d", "#16a34a"),
    "MemCtrl":     ("#c2410c", "#ea580c"),
    "DRAMInterface": ("#9a3412", "#c2410c"),
    "CoherentXBar": ("#0369a1", "#0ea5e9"),
    "SystemXBar":  ("#0369a1", "#0ea5e9"),
    "L2XBar":      ("#0369a1", "#0ea5e9"),
    "MMU":         ("#a16207", "#ca8a04"),
    "TLB":         ("#a16207", "#ca8a04"),
    "Process":     ("#6d28d9", "#7c3aed"),
    "Workload":    ("#6d28d9", "#7c3aed"),
    "CPU":         ("#4f46e5", "#6366f1"),
    "Controller":  ("#be185d", "#db2777"),
    "default":     ("#475569", "#64748b"),
}


def color_for(typ: str) -> tuple[str, str]:
    for key, val in PALETTE.items():
        if key.lower() in typ.lower():
            return val
    return PALETTE["default"]


def is_simobj(v) -> bool:
    return isinstance(v, dict) and "type" in v and "path" in v


def children(node: dict) -> list[tuple[str, dict]]:
    out = []
    for k, v in node.items():
        if is_simobj(v):
            out.append((k, v))
        elif isinstance(v, list):
            for it in v:
                if is_simobj(it):
                    out.append((k, it))
    return out


def scalar_params(node: dict) -> list[tuple[str, str]]:
    skip = {"type", "cxx_class", "name", "path", "eventq_index", "power_model"}
    out = []
    for k, v in sorted(node.items()):
        if k.startswith("_"):
            continue  # layout metadata stashed by measure()
        if k in skip:
            continue
        if isinstance(v, dict):
            continue
        if isinstance(v, list) and v and isinstance(v[0], dict):
            continue
        if isinstance(v, list):
            val = "[" + ", ".join(str(x) for x in v) + "]"
        elif v is None:
            val = "None"
        elif isinstance(v, bool):
            val = "True" if v else "False"
        elif isinstance(v, int) and k == "size":
            val = f"{v}  // {human_bytes(v)}"
        else:
            val = repr(v) if isinstance(v, str) else str(v)
        val = anonymize_path(val)
        out.append((k, val))
    return out


def human_bytes(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n}{unit}"
        n //= 1024
    return f"{n}TiB"


# ── layout: bottom-up sizing, top-down placement (children laid out in a row) ─
def measure(node: dict) -> tuple[float, float]:
    params = scalar_params(node)
    kids = children(node)

    label = node.get("name") or "root"
    cls = node.get("type", "?")
    own_text_w = max(
        len(f"{label}  ({cls})") * 7,
        max((len(f"{k} = {v}") * CHAR_W for k, v in params), default=0),
    )
    own_w = max(MIN_BOX_W, min(MAX_BOX_W, own_text_w + 2 * PAD_X))
    params_h = LINE_H * len(params) + (4 if params else 0)
    own_block_h = PAD_TOP + params_h + PAD_BOTTOM   # height of this node's own param block

    # children placed in wrapped rows (left → right, wrap when exceeds MAX_ROW_W)
    kid_objs = [c for _, c in kids]
    for c in kid_objs:
        measure(c)

    if kid_objs:
        # depth-aware wrap budget: outer boxes get more room than inner ones
        rows, cur_row, cur_w = [], [], 0.0
        for c in kid_objs:
            cw = c["_w"]
            if cur_row and cur_w + GAP_X + cw > MAX_ROW_W:
                rows.append(cur_row)
                cur_row, cur_w = [c], cw
            else:
                cur_row.append(c)
                cur_w = (cur_w + GAP_X + cw) if cur_row[:-1] else cw
        if cur_row:
            rows.append(cur_row)

        row_widths = [sum(c["_w"] for c in r) + GAP_X * (len(r) - 1) for r in rows]
        row_heights = [max(c["_h"] for c in r) for r in rows]
        kids_total_w = max(row_widths)
        kids_total_h = sum(row_heights) + GAP_Y * (len(rows) - 1)
        node["_rows"] = rows
        node["_row_heights"] = row_heights
    else:
        kids_total_w = 0
        kids_total_h = 0
        node["_rows"] = []
        node["_row_heights"] = []

    inner_w = max(own_w - 2 * PAD_X, kids_total_w)
    width = inner_w + 2 * PAD_X
    height = own_block_h + (GAP_Y + kids_total_h if kids else 0)

    node["_w"] = width
    node["_h"] = height
    node["_own_block_h"] = own_block_h
    return width, height


def place(node: dict, x: float, y: float, out: list, abs_x: float = 0, abs_y: float = 0):
    w, h = node["_w"], node["_h"]
    typ = node.get("type", "?")
    name = node.get("name") or "root"
    stroke, fill = color_for(typ)

    # record absolute position for the port-edge pass
    node["_abs_x"] = abs_x + x
    node["_abs_y"] = abs_y + y

    out.append(f'  <g transform="translate({x:.1f},{y:.1f})">')
    out.append(f'    <rect width="{w:.1f}" height="{h:.1f}" rx="8" '
               f'fill="#fff" stroke="{stroke}" stroke-width="1.5" filter="url(#shadow)"/>')
    out.append(f'    <rect width="{w:.1f}" height="{HEADER_H}" rx="8" fill="{fill}"/>')
    out.append(f'    <rect y="{HEADER_H-8}" width="{w:.1f}" height="8" fill="{fill}"/>')
    out.append(f'    <text x="{PAD_X}" y="14" class="objname">{escape(name)}</text>')
    out.append(f'    <text x="{PAD_X}" y="27" class="objclass">{escape(typ)}</text>')

    params = scalar_params(node)
    cur_y = PAD_TOP + 2
    for k, v in params:
        out.append(f'    <text x="{PAD_X}" y="{cur_y:.1f}" class="pkey">{escape(k)}</text>'
                   f'<text x="{PAD_X + len(k) * CHAR_W + 4:.1f}" y="{cur_y:.1f}" class="pval">= {escape(str(v))}</text>')
        cur_y += LINE_H

    rows = node.get("_rows") or []
    row_heights = node.get("_row_heights") or []
    if rows:
        row_y = node["_own_block_h"] + GAP_Y / 2
        for row, rh in zip(rows, row_heights):
            cx = PAD_X
            for child in row:
                place(child, cx, row_y, out, abs_x=node["_abs_x"], abs_y=node["_abs_y"])
                cx += child["_w"] + GAP_X
            row_y += rh + GAP_Y
    out.append('  </g>')


def escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def collect_ports(node: dict, owner_path: str, edges: list):
    """Walk the tree; for every dict value that has 'peer', record an edge."""
    for k, v in node.items():
        if isinstance(v, dict) and "peer" in v and "role" in v:
            peer = v["peer"]
            peers = peer if isinstance(peer, list) else [peer]
            for p in peers:
                if not isinstance(p, str):
                    continue
                edges.append({
                    "from": owner_path,
                    "from_port": k,
                    "peer": p,
                    "role": v.get("role", ""),
                    "is_source": v.get("is_source") == "True",
                })
        elif isinstance(v, dict) and "type" in v and "path" in v:
            collect_ports(v, v["path"], edges)
        elif isinstance(v, list):
            for it in v:
                if isinstance(it, dict) and "type" in it and "path" in it:
                    collect_ports(it, it["path"], edges)


def index_nodes_by_path(node: dict, idx: dict):
    if "path" in node:
        idx[node["path"]] = node
    for v in node.values():
        if isinstance(v, dict) and "type" in v and "path" in v:
            index_nodes_by_path(v, idx)
        elif isinstance(v, list):
            for it in v:
                if isinstance(it, dict) and "type" in it and "path" in it:
                    index_nodes_by_path(it, idx)


def resolve_peer(peer: str, idx: dict) -> dict | None:
    """The peer string is `<simobj_path>.<port_name>[idx]`. Walk back to the SimObject."""
    parts = peer.split(".")
    while parts:
        candidate = ".".join(parts)
        # strip trailing [idx]
        candidate = candidate.split("[")[0]
        if candidate in idx:
            return idx[candidate]
        parts.pop()
    return None


def render_edges(root: dict, out: list):
    idx = {}
    index_nodes_by_path(root, idx)
    edges = []
    collect_ports(root, root.get("path", ""), edges)

    # First pass: resolve every drawable edge, compute geometry, bucket by lane.
    resolved = []
    seen = set()
    for e in edges:
        if not e["is_source"]:
            continue
        src = idx.get(e["from"])
        dst = resolve_peer(e["peer"], idx)
        if not src or not dst or "_abs_x" not in src or "_abs_x" not in dst:
            continue
        key = (e["from"], e["peer"])
        if key in seen:
            continue
        seen.add(key)
        sx_c = src["_abs_x"] + src["_w"] / 2
        dx_c = dst["_abs_x"] + dst["_w"] / 2
        sy_top = src["_abs_y"]
        sy_bot = src["_abs_y"] + src["_h"]
        dy_top = dst["_abs_y"]
        same_row = abs(sy_top - dy_top) < 4
        resolved.append({
            "e": e, "src": src, "dst": dst,
            "sx": sx_c, "dx": dx_c,
            "sy_top": sy_top, "sy_bot": sy_bot, "dy_top": dy_top,
            "same_row": same_row,
            "row_key": round(sy_top, 0) if same_row else round(sy_bot, 0),
        })

    # Group edges by lane (row_key) and assign each an index → stagger height.
    from collections import defaultdict
    lane_edges = defaultdict(list)
    for r in resolved:
        lane_edges[(r["same_row"], r["row_key"])].append(r)
    for lane, items in lane_edges.items():
        # sort by horizontal span so longer edges go higher (clearer hierarchy)
        items.sort(key=lambda r: abs(r["dx"] - r["sx"]))
        for i, r in enumerate(items):
            r["lane_idx"] = i
            r["lane_count"] = len(items)

    out.append('  <g id="port-edges" opacity="0.85">')
    for r in resolved:
        e = r["e"]
        sx, dx = r["sx"], r["dx"]
        if r["same_row"]:
            # arc up over both boxes; lane_idx stacks parallel arcs
            base_arc = 50
            lane_step = 22
            arc_h = base_arc + r["lane_idx"] * lane_step + abs(dx - sx) * 0.04
            mid_y = r["sy_top"] - arc_h
            sy, dy = r["sy_top"], r["dy_top"]
        else:
            # cross-row: drop into the gutter; lane_idx slides arcs vertically
            gutter_top = r["sy_bot"]
            gutter_bot = r["dy_top"]
            lane_n = max(1, r["lane_count"])
            frac = (r["lane_idx"] + 1) / (lane_n + 1)
            mid_y = gutter_top + (gutter_bot - gutter_top) * frac
            sy, dy = r["sy_bot"], r["dy_top"]

        path = (f"M{sx:.1f},{sy:.1f} "
                f"C{sx:.1f},{mid_y:.1f} {dx:.1f},{mid_y:.1f} {dx:.1f},{dy:.1f}")
        out.append(f'    <path d="{path}" fill="none" stroke="#0369a1" stroke-width="1.2" '
                   f'stroke-dasharray="4,3" marker-end="url(#portArrow)"/>')
        label = f'{e["from_port"]} → {e["peer"].split(".")[-1]}'
        # label x: offset along the curve to avoid stacking
        lx_frac = 0.3 + 0.4 * (r["lane_idx"] / max(1, r["lane_count"] - 1)) if r["lane_count"] > 1 else 0.5
        lx = sx + (dx - sx) * lx_frac
        out.append(f'    <text x="{lx:.1f}" y="{mid_y - 4:.1f}" class="portlabel" '
                   f'text-anchor="middle">{escape(label)}</text>')
    out.append('  </g>')


def render(root: dict, title: str) -> str:
    w, h = measure(root)
    canvas_w = max(int(w) + 80, 980)
    canvas_h = int(h) + 100

    out = []
    out.append(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {canvas_w} {canvas_h}" '
               f'font-family="Inter, -apple-system, sans-serif">')
    out.append('  <defs>')
    out.append('    <style>')
    out.append('      .title { font-size: 18px; font-weight: 700; fill: #0f172a; }')
    out.append('      .subtitle { font-size: 11px; fill: #64748b; }')
    out.append('      .objname { font-size: 13px; font-weight: 700; fill: #fff; '
               "font-family: 'JetBrains Mono', Menlo, monospace; }")
    out.append('      .objclass { font-size: 10px; fill: rgba(255,255,255,0.78); '
               "font-family: 'JetBrains Mono', Menlo, monospace; font-style: italic; }")
    out.append('      .pkey { font-size: 10px; fill: #4338ca; '
               "font-family: 'JetBrains Mono', Menlo, monospace; font-weight: 600; }")
    out.append('      .pval { font-size: 10px; fill: #1e293b; '
               "font-family: 'JetBrains Mono', Menlo, monospace; }")
    out.append('      .portlabel { font-size: 9px; fill: #0369a1; '
               "font-family: 'JetBrains Mono', Menlo, monospace; font-style: italic; }")
    out.append('    </style>')
    out.append('    <filter id="shadow"><feDropShadow dx="0" dy="2" stdDeviation="3" '
               'flood-opacity="0.08"/></filter>')
    out.append('    <marker id="portArrow" markerWidth="8" markerHeight="6" refX="8" refY="3" orient="auto">')
    out.append('      <path d="M0,0 L8,3 L0,6 Z" fill="#0369a1"/>')
    out.append('    </marker>')
    out.append('  </defs>')
    out.append(f'  <rect width="{canvas_w}" height="{canvas_h}" fill="#f8fafc"/>')
    out.append(f'  <text x="32" y="32" class="title">{escape(title)}</text>')
    out.append(f'  <text x="32" y="48" class="subtitle">'
               'Generated from gem5 config.json - every SimObject, every scalar param</text>')
    place(root, 32, 60, out, abs_x=0, abs_y=0)
    render_edges(root, out)
    out.append('</svg>')
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("config", type=Path, help="gem5 m5out/config.json")
    ap.add_argument("-o", "--out", type=Path, default=None)
    ap.add_argument("--title", default=None)
    args = ap.parse_args()

    root = json.loads(args.config.read_text())
    if not root.get("name"):
        root["name"] = "root"

    title = args.title or f"gem5 SimObject tree - {args.config.parent.name}"
    svg = render(root, title)

    out = args.out or args.config.with_suffix(".svg")
    out.write_text(svg)
    print(f"Wrote {out}  ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
