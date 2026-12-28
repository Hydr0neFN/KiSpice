"""Copper, pads and outline of a KiCad board in board coordinates (mm)."""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..safety import read_text
from . import sexpr
from .sexpr import child, children, numbers, value

Point = Tuple[float, float]


def _r(v: float) -> float:
    return round(v, 3)


def arc_points(start: Sequence[float], mid: Sequence[float], end: Sequence[float], step: float = 12.0) -> List[Point]:
    """Return a polyline for the arc through three points."""
    ax, ay, bx, by, cx, cy = start[0], start[1], mid[0], mid[1], end[0], end[1]
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [(ax, ay), (cx, cy)]
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    a0, a1, a2 = (math.atan2(y - uy, x - ux) for x, y in ((ax, ay), (bx, by), (cx, cy)))
    sweep = (a2 - a0) % (2 * math.pi)
    if (a1 - a0) % (2 * math.pi) > sweep:
        sweep -= 2 * math.pi
    n = max(2, int(math.ceil(abs(math.degrees(sweep)) / step)))
    return [(ux + r * math.cos(a0 + sweep * i / n), uy + r * math.sin(a0 + sweep * i / n)) for i in range(n + 1)]


def _bezier(p: List[Point], n: int = 12) -> List[Point]:
    out = []
    for i in range(n + 1):
        t, u = i / n, 1 - i / n
        out.append(tuple(u ** 3 * p[0][k] + 3 * u * u * t * p[1][k] + 3 * u * t * t * p[2][k] + t ** 3 * p[3][k] for k in (0, 1)))
    return out  # type: ignore[return-value]


def _shape(kind: str, g: List[Any]) -> List[List[Point]]:
    """Return the polylines of a drawing item."""
    start, mid, end = (numbers(child(g, k)) for k in ("start", "mid", "end"))
    if kind == "line":
        return [[(start[0], start[1]), (end[0], end[1])]]
    if kind == "rect":
        return [[(start[0], start[1]), (end[0], start[1]), (end[0], end[1]), (start[0], end[1]), (start[0], start[1])]]
    if kind == "arc":
        if len(mid) >= 2:
            return [arc_points(start, mid, end)]
        angle = numbers(child(g, "angle"))
        if angle:  # old files: start is the centre
            a0, r = math.atan2(end[1] - start[1], end[0] - start[0]), math.hypot(end[0] - start[0], end[1] - start[1])
            n = max(2, int(abs(angle[0]) / 12) + 1)
            return [[(start[0] + r * math.cos(a0 + math.radians(angle[0]) * i / n), start[1] + r * math.sin(a0 + math.radians(angle[0]) * i / n)) for i in range(n + 1)]]
        return []
    if kind == "circle":
        c = numbers(child(g, "center"))
        r = math.hypot(end[0] - c[0], end[1] - c[1])
        return [[(c[0] + r * math.cos(math.pi * i / 16), c[1] + r * math.sin(math.pi * i / 16)) for i in range(33)]]
    if kind in ("poly", "curve"):
        pts = _pts(child(g, "pts"))
        if kind == "curve":
            return [_bezier(pts)] if len(pts) == 4 else []
        return [pts + pts[:1]] if pts else []
    return []


def _pts(node: Optional[List[Any]]) -> List[Point]:
    out: List[Point] = []
    for c in (node or [])[1:]:
        if type(c) is list and c[0] == "xy":
            out.append((float(c[1]), float(c[2])))
        elif type(c) is list and c[0] == "arc":
            out += arc_points(numbers(child(c, "start")), numbers(child(c, "mid")), numbers(child(c, "end")))
    return out


def _physical_order(layers: List[str]) -> List[str]:
    """Return copper layers in physical order: F.Cu, In1.Cu, In2.Cu ..., B.Cu."""
    def key(name: str) -> Tuple[int, List[Any]]:
        if name == "F.Cu":
            return (0, [])
        if name == "B.Cu":
            return (2, [])
        return (1, natural_key(name))
    return sorted(layers, key=key)


class Board:
    """The parts of a .kicad_pcb file that KiSpice draws and probes."""

    def __init__(self, path: Path, max_zone_points: int = 400000):
        self.path = Path(path)
        text = read_text(self.path)
        try:
            tree = sexpr.parse(text)
        except ValueError as exc:
            raise ValueError("KiSpice cannot read %s: %s. Open it in KiCad and save it again." % (self.path.name, exc)) from exc
        if tree[0] != "kicad_pcb":
            raise ValueError("%s is not a KiCad board" % self.path.name)
        self._codes = {n[1]: n[2] for n in children(tree, "net") if len(n) > 2}
        self.layers: List[str] = [l[1] for l in (child(tree, "layers") or [])[1:] if type(l) is list and len(l) > 1 and str(l[1]).endswith(".Cu")]
        self.stack: List[str] = _physical_order(self.layers or ["F.Cu", "B.Cu"])
        self._stack_id: Dict[str, int] = {name: i for i, name in enumerate(self.stack)}
        self.stackup: Dict[str, Any] = self._read_stackup(tree)
        self.nets: List[str] = []
        self._net_id: Dict[str, int] = {}
        self.tracks: List[List[Any]] = []
        self.arcs: List[List[Any]] = []
        self.vias: List[List[Any]] = []
        self.via_layers: List[Tuple[int, int]] = []
        self.pads: List[Dict[str, Any]] = []
        self.pad_layers: List[List[int]] = []
        self.zones: List[List[Any]] = []
        self.unfilled: int = 0
        self.edges: List[List[Point]] = []
        self.silk: List[List[Any]] = []
        self.copper: List[List[Any]] = []
        self.footprints: List[Dict[str, Any]] = []
        self.zones_cut = False
        for item in tree:
            if type(item) is not list or not item:
                continue
            kind = item[0]
            if kind == "segment":
                a, b = numbers(child(item, "start")), numbers(child(item, "end"))
                self.tracks.append([value(item, "layer"), self._net(item), float(value(item, "width", 0)), _r(a[0]), _r(a[1]), _r(b[0]), _r(b[1])])
            elif kind == "arc":
                pts = arc_points(numbers(child(item, "start")), numbers(child(item, "mid")), numbers(child(item, "end")))
                self.arcs.append([value(item, "layer"), self._net(item), float(value(item, "width", 0)), self._flat(pts)])
            elif kind == "via":
                at = numbers(child(item, "at"))
                self.vias.append([self._net(item), _r(at[0]), _r(at[1]), float(value(item, "size", 0)), float(value(item, "drill", 0) or 0)])
                vlayers = self._layer_indices((child(item, "layers") or [])[1:])
                self.via_layers.append((vlayers[0], vlayers[-1]) if vlayers else (0, max(0, len(self.stack) - 1)))
            elif kind == "footprint" or kind == "module":
                self._footprint(item)
            elif kind == "zone":
                net = self._zone_net(item)
                polys = children(item, "filled_polygon")
                if not polys and child(item, "keepout") is None:
                    self.unfilled += 1
                for poly in polys:
                    pts = _pts(child(poly, "pts"))
                    max_zone_points -= len(pts)
                    if max_zone_points < 0:
                        self.zones_cut = True
                        break
                    self.zones.append([value(poly, "layer") or value(item, "layer"), net, self._flat(pts)])
            elif kind.startswith("gr_"):
                self._graphic(item, kind[3:], None)
        self.bbox = self._bounds()

    def _layer_indices(self, names: Sequence[Any]) -> List[int]:
        """Return sorted physical indexes for copper layer names."""
        str_names = [str(n) for n in names]
        if any(n.startswith("*") for n in str_names):
            return list(range(len(self.stack)))
        found = set()
        for n in str_names:
            if n == "F&B.Cu":
                found.update(self._stack_id[k] for k in ("F.Cu", "B.Cu") if k in self._stack_id)
            elif n in self._stack_id:
                found.add(self._stack_id[n])
        return sorted(found)

    def _read_stackup(self, tree: List[Any]) -> Dict[str, Any]:
        """Return copper and dielectric thicknesses in physical order."""
        n = len(self.stack)
        copper: List[float] = []
        gaps: List[float] = []
        gap = 0.0
        node = child(child(tree, "setup"), "stackup")
        if node is not None:
            for layer in children(node, "layer"):
                kind = str(value(layer, "type", "")).lower()
                thick = sum(float(t[1]) for t in children(layer, "thickness") if len(t) > 1)
                if kind == "copper":
                    if copper:
                        gaps.append(round(gap, 6))
                        gap = 0.0
                    copper.append(round(thick, 6))
                elif copper:  # between two copper layers there is only dielectric; mask and silk come before the first or after the last
                    gap += thick
        if len(copper) == n and len(gaps) == max(0, n - 1):
            return {"copper": copper, "gaps": gaps, "read": True}
        total = float(value(child(tree, "general"), "thickness", 1.6) or 1.6)
        cu = 0.035
        each = max(0.0, (total - cu * n) / (n - 1)) if n > 1 else 0.0
        return {"copper": [cu] * n, "gaps": [round(each, 6)] * max(0, n - 1), "read": False}

    def net_id(self, name: str) -> int:
        if name not in self._net_id:
            self._net_id[name] = len(self.nets)
            self.nets.append(sexpr.unescape(name))
        return self._net_id[name]

    def _net(self, item: List[Any]) -> int:
        n = child(item, "net")
        if n is None or len(n) < 2:
            return -1
        name = n[2] if len(n) > 2 else (self._codes.get(n[1], "") if self._codes else n[1])
        return self.net_id(name) if name else -1

    def _zone_net(self, item: List[Any]) -> int:
        name = value(item, "net_name")
        return self.net_id(name) if name else self._net(item)

    @staticmethod
    def _flat(pts: List[Point]) -> List[float]:
        return [_r(v) for p in pts for v in p]

    def _graphic(self, g: List[Any], kind: str, place, fab: Optional[List[Point]] = None) -> None:
        layer = value(g, "layer") or ""
        is_copper = layer.endswith(".Cu")
        is_fab = fab is not None and layer in ("F.Fab", "B.Fab")
        if layer not in ("Edge.Cuts", "F.SilkS", "B.SilkS") and not is_copper and not is_fab:
            return
        for line in _shape(kind, g):
            pts = [place(p) for p in line] if place else line
            if layer == "Edge.Cuts":
                self.edges.append([(_r(x), _r(y)) for x, y in pts])
            elif is_copper:
                stroke = child(g, "stroke")
                width = float(value(stroke, "width", 0) or 0) if stroke else float(value(g, "width", 0) or 0)
                fill = value(g, "fill")
                filled = 1 if fill in ("yes", "solid") or (fill is None and kind == "poly") else 0  # old files have no fill for a polygon
                self.copper.append([layer, width, filled, self._flat(pts)])
            elif is_fab:
                fab.extend(pts)  # type: ignore[union-attr]
            else:
                stroke = child(g, "stroke")
                width = float(value(stroke, "width", 0) or 0) if stroke else float(value(g, "width", 0.12) or 0.12)
                self.silk.append([layer, width, self._flat(pts)])

    def _footprint(self, fp: List[Any]) -> None:
        at = numbers(child(fp, "at")) + [0.0, 0.0, 0.0]
        fx, fy, rot = at[0], at[1], math.radians(at[2])
        cos, sin = math.cos(rot), math.sin(rot)

        def place(p: Sequence[float]) -> Point:
            return (fx + p[0] * cos + p[1] * sin, fy - p[0] * sin + p[1] * cos)

        ref = ""
        for p in children(fp, "property"):
            if p[1] == "Reference":
                ref = p[2]
        for t in children(fp, "fp_text"):
            if t[1] == "reference" and not ref:
                ref = t[2]
        side = "B" if value(fp, "layer") == "B.Cu" else "F"
        fitted = not any("dnp" in a[1:] for a in children(fp, "attr"))
        corners: List[Point] = []
        for p in children(fp, "pad"):
            pat = numbers(child(p, "at")) + [0.0, 0.0, 0.0]
            size = numbers(child(p, "size")) or [0.0, 0.0]
            x, y = place(pat)
            layers = child(p, "layers") or []
            copper = [l for l in layers[1:] if l.endswith(".Cu")]
            layer_idx = self._layer_indices(copper)
            on = "*" if any(l.startswith("*") or l == "F&B.Cu" for l in copper) or ("F.Cu" in copper and "B.Cu" in copper) else ("F" if "F.Cu" in copper else "B" if "B.Cu" in copper else "")
            pad: Dict[str, Any] = {"ref": ref, "num": p[1], "net": self._net(p), "x": _r(x), "y": _r(y), "w": size[0], "h": size[-1],
                                   "rot": pat[2] % 360, "shape": p[3], "side": on}
            drill = child(p, "drill")
            if drill is not None:
                pad["drill"] = [v for v in numbers(drill)][:2]
                off = numbers(child(drill, "offset"))
                if off:
                    pad["off"] = off
            ratio = value(p, "roundrect_rratio")
            if ratio:
                pad["rr"] = float(ratio)
            if p[3] == "custom":
                polys = []
                for g in (child(p, "primitives") or [])[1:]:
                    if type(g) is list and g[0].startswith("gr_"):
                        for line in _shape(g[0][3:], g):
                            polys.append([_r(float(value(g, "width", 0) or 0)), 1 if value(g, "fill") in ("yes", "solid") else 0, self._flat(line)])
                pad["prims"] = polys
            if on:
                self.pads.append(pad)
                self.pad_layers.append(layer_idx)
            corners.append((x, y))
        fab: List[Point] = []
        for g in fp:
            if type(g) is list and g and g[0].startswith("fp_") and g[0] != "fp_text":
                self._graphic(g, g[0][3:], place, fab)
        body: Optional[List[float]] = None
        if fab:
            all_pts = fab + corners
            body = [_r(min(p[0] for p in all_pts)), _r(min(p[1] for p in all_pts)), _r(max(p[0] for p in all_pts)), _r(max(p[1] for p in all_pts))]
        xs, ys = [c[0] for c in corners] or [fx], [c[1] for c in corners] or [fy]
        self.footprints.append({"ref": ref, "x": _r(fx), "y": _r(fy), "side": side,
                                "box": [_r(min(xs) - 0.6), _r(min(ys) - 0.6), _r(max(xs) + 0.6), _r(max(ys) + 0.6)],
                                "body": body, "fitted": fitted})

    def _bounds(self) -> List[float]:
        pts = [p for e in self.edges for p in e] or [(p["x"], p["y"]) for p in self.pads] or [(0.0, 0.0), (100.0, 100.0)]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return [min(xs), min(ys), max(xs), max(ys)]

    def geometry(self) -> Dict[str, Any]:
        """Return everything that the web page draws."""
        return {
            "file": self.path.name, "bbox": self.bbox, "layers": self.layers or ["F.Cu", "B.Cu"], "nets": self.nets, "tracks": self.tracks, "arcs": self.arcs,
            "vias": self.vias, "pads": self.pads, "zones": self.zones, "edges": self.edges, "silk": self.silk, "footprints": self.footprints, "zones_cut": self.zones_cut,
        }

    def pad_nets(self) -> Dict[str, str]:
        """Return the net of each pad, keyed by REF.NUMBER."""
        return {"%s.%s" % (p["ref"], p["num"]): self.nets[p["net"]] for p in self.pads if p["net"] >= 0 and p["num"]}

    def neighbours(self, gap: float = 0.7) -> List[Tuple[str, str, str, str, float]]:
        """Return pairs of pads with different nets whose copper is closer than gap mm: (pad, pad, net, net, distance)."""
        cell = 4.0
        grid: Dict[Tuple[int, int], List[int]] = {}
        out: List[Tuple[str, str, str, str, float]] = []
        for i, p in enumerate(self.pads):
            grid.setdefault((int(p["x"] // cell), int(p["y"] // cell)), []).append(i)
        for i, p in enumerate(self.pads):
            if p["net"] < 0:
                continue
            cx, cy = int(p["x"] // cell), int(p["y"] // cell)
            for gx in (cx - 1, cx, cx + 1):
                for gy in (cy - 1, cy, cy + 1):
                    for j in grid.get((gx, gy), ()):
                        q = self.pads[j]
                        if j <= i or q["net"] < 0 or q["net"] == p["net"] or not (p["side"] == "*" or q["side"] == "*" or p["side"] == q["side"]):
                            continue
                        d = _pad_gap(p, q)
                        if d <= gap:
                            out.append(("%s.%s" % (p["ref"], p["num"]), "%s.%s" % (q["ref"], q["num"]), self.nets[p["net"]], self.nets[q["net"]], round(d, 3)))
        return sorted(out, key=lambda t: t[4])


def _pad_gap(p: Dict[str, Any], q: Dict[str, Any]) -> float:
    """Return the distance between the bounding boxes of two pads."""
    def half(a: Dict[str, Any]) -> Tuple[float, float]:
        r = math.radians(a["rot"])
        c, s = abs(math.cos(r)), abs(math.sin(r))
        return ((a["w"] * c + a["h"] * s) / 2, (a["w"] * s + a["h"] * c) / 2)

    (pw, ph), (qw, qh) = half(p), half(q)
    dx, dy = abs(p["x"] - q["x"]) - pw - qw, abs(p["y"] - q["y"]) - ph - qh
    return math.hypot(max(dx, 0.0), max(dy, 0.0))


def natural_key(text: str) -> List[Any]:
    """Return a sort key that puts R2 before R10."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text)]
