"""Electrical current, voltage drop, resistance and Joule loss in board copper."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from kispice.kicad.board import Board
from kispice.thermal.grid import Settings, _pad_place, _pts, stackup
from kispice.thermal.graph import Island, NoConvergence
from kispice.thermal.plane import Plane
from kispice.thermal.raster import Raster
from kispice.thermal.solve import Cancelled

RHO_20 = 1.724e-8  # ohm m at 20 degC (annealed copper)
ALPHA = 0.00393    # 1/K
RES_TOL = 1e-9
FINE = 0.25  # mm, the cell of the filled copper
SUB = 0.05  # mm, the samples in a cell
ACROSS = tuple((k + 0.5) / 10 - 0.5 for k in range(10))  # places across a track, as a part of its width
MOST_CELLS = 3000000  # of a net. A larger one gets a cell of twice the size, and a note

Point = Tuple[float, float]
TempFunc = Callable[[int, float, float], float]


class CopperError(Exception):
    """Raised when a net cannot be solved, for example when it is open."""

    def __init__(self, message: str, kind: str = "open", islands: Optional[List[List[str]]] = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.islands: List[List[str]] = islands or []


@dataclass
class TrackCurrent:
    """RMS current, density and loss of one track or arc piece."""

    layer: int
    ax: float
    ay: float
    bx: float
    by: float
    width: float
    thickness: float
    current: float
    density: float
    loss: float


@dataclass
class ViaCurrent:
    """RMS current, density and loss of one via (largest layer pair)."""

    x: float
    y: float
    drill: float
    layers: Tuple[int, int]
    current: float
    density: float
    loss: float


@dataclass
class Balance:
    """Largest relative node residual and relative power error."""

    node: float
    power: float


@dataclass
class NetCurrents:
    """Solution for currents, losses and drops in the copper of one net."""

    net: str
    layers: List[str]
    loss: float
    loss_map: Dict[Tuple[int, float, float], float]
    tracks: List[TrackCurrent]
    vias: List[ViaCurrent]
    zone: Dict[Tuple[int, float, float], float]
    drop: Dict[str, float]
    balance: Balance
    notes: List[str] = field(default_factory=list)
    joined: List[str] = field(default_factory=list)
    _resist: Optional[Callable[[str, str], float]] = field(default=None, repr=False, compare=False)

    def resistance(self, a: str, b: str) -> float:
        """Return the resistance in ohms between two pins of this net."""
        if self._resist is None:
            raise CopperError("Net %s has no solver for resistance." % self.net, kind="open")
        return self._resist(a, b)


def _rho(temp_c: float) -> float:
    return RHO_20 * (1.0 + ALPHA * (temp_c - 20.0))


def _check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


# ---------------------------------------------------------------------------
# Transient pin modes (exact piecewise-linear covariance + Jacobi eigen)
# ---------------------------------------------------------------------------

def _interp(xs: Sequence[float], ys: Sequence[float], t: float, idx: int) -> Tuple[float, int]:
    """Return value at t in sorted xs starting search at idx."""
    n = len(xs)
    if t <= xs[0]:
        return float(ys[0]), 0
    if t >= xs[-1]:
        return float(ys[-1]), n - 1
    while idx + 1 < n and xs[idx + 1] < t:
        idx += 1
    x0, x1 = xs[idx], xs[idx + 1]
    if x1 == x0:
        return float(ys[idx]), idx
    frac = (t - x0) / (x1 - x0)
    return float(ys[idx]) + frac * (float(ys[idx + 1]) - float(ys[idx])), idx


def _jacobi(mat: List[List[float]]) -> Tuple[List[float], List[List[float]]]:
    """Eigenvalues and eigenvectors (columns) of a real symmetric matrix."""
    m = len(mat)
    a = [row[:] for row in mat]
    v = [[1.0 if i == j else 0.0 for j in range(m)] for i in range(m)]
    if m <= 1:
        return [a[0][0]] if m == 1 else [], v
    trace = sum(abs(a[i][i]) for i in range(m))
    limit = 1e-15 * max(trace, 1e-30)
    max_iter = max(50, 15 * m * m)
    for _ in range(max_iter):
        p = 0
        q = 1
        best = 0.0
        for i in range(m):
            ai = a[i]
            for j in range(i + 1, m):
                val = abs(ai[j])
                if val > best:
                    best = val
                    p = i
                    q = j
        if best <= limit:
            break
        apq = a[p][q]
        tau = (a[q][q] - a[p][p]) / (2.0 * apq)
        t = math.copysign(1.0 / (abs(tau) + math.sqrt(1.0 + tau * tau)), tau)
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c
        app = a[p][p]
        aqq = a[q][q]
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = 0.0
        a[q][p] = 0.0
        for k in range(m):
            if k != p and k != q:
                akp = a[k][p]
                akq = a[k][q]
                a[k][p] = c * akp - s * akq
                a[p][k] = a[k][p]
                a[k][q] = s * akp + c * akq
                a[q][k] = a[k][q]
        for k in range(m):
            vkp = v[k][p]
            vkq = v[k][q]
            v[k][p] = c * vkp - s * vkq
            v[k][q] = s * vkp + c * vkq
    return [a[i][i] for i in range(m)], v


def pin_modes(waves: Mapping[str, Any], start: Optional[float] = None) -> List[Dict[str, float]]:
    """Build orthogonal current modes from transient pin current waveforms.

    Each waveform has .x (ascending times in s) and .y (current in A).
    The matrix M[i][j] = mean(i_i(t) * i_j(t)) over [start, end] is integrated
    exactly for piecewise-linear waves, then factored by Jacobi eigendecomposition.
    Modes below 1e-6 of the trace are omitted.
    """
    pins = list(waves.keys())
    m = len(pins)
    if m == 0:
        return []
    ws = [waves[p] for p in pins]
    if any(len(w.x) == 0 or len(w.y) == 0 for w in ws):
        return []
    t0 = max(float(w.x[0]) for w in ws) if start is None else max(float(start), max(float(w.x[0]) for w in ws))
    t1 = min(float(w.x[-1]) for w in ws)
    if t1 <= t0:
        return []
    # Build sorted, deduplicated union of time knots inside [t0, t1].
    knot_set: Set[float] = {t0, t1}
    for w in ws:
        for t in w.x:
            tf = float(t)
            if t0 < tf < t1:
                knot_set.add(tf)
    knots = sorted(knot_set)
    # Interpolate each wave onto the shared knots.
    vals: List[List[float]] = []
    for w in ws:
        idx = 0
        row: List[float] = []
        for t in knots:
            y, idx = _interp(w.x, w.y, t, idx)
            row.append(y)
        vals.append(row)
    # Exact integral of products of linear pieces over each sub-interval.
    cov = [[0.0] * m for _ in range(m)]
    span = t1 - t0
    for k in range(len(knots) - 1):
        dt = knots[k + 1] - knots[k]
        if dt <= 0.0:
            continue
        w6 = dt / 6.0
        for i in range(m):
            a0 = vals[i][k]
            a1 = vals[i][k + 1]
            c_i = cov[i]
            for j in range(i, m):
                b0 = vals[j][k]
                b1 = vals[j][k + 1]
                inc = w6 * (2.0 * a0 * b0 + a0 * b1 + a1 * b0 + 2.0 * a1 * b1)
                c_i[j] += inc
    for i in range(m):
        cov[i][i] /= span
        for j in range(i + 1, m):
            v = cov[i][j] / span
            cov[i][j] = v
            cov[j][i] = v
    evals, evecs = _jacobi(cov)
    trace = sum(max(0.0, e) for e in evals)
    if trace <= 0.0:
        return []
    order = sorted(range(m), key=lambda k: evals[k], reverse=True)
    modes: List[Dict[str, float]] = []
    cutoff = 1e-6 * trace
    for k in order:
        ev = evals[k]
        if ev < cutoff:
            continue
        scale = math.sqrt(ev)
        modes.append({pins[i]: scale * evecs[i][k] for i in range(m)})
    return modes


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _arc_chord_factors(pts: Sequence[Point]) -> List[float]:
    """Return arc_length / chord_length for each segment of a circular arc polyline."""
    m = len(pts) - 1
    if m <= 0:
        return []
    if m == 1:
        return [1.0]
    ax, ay = pts[0]
    bx, by = pts[len(pts) // 2]
    cx, cy = pts[-1]
    d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-9:
        return [1.0] * m
    ux = ((ax * ax + ay * ay) * (by - cy) + (bx * bx + by * by) * (cy - ay) + (cx * cx + cy * cy) * (ay - by)) / d
    uy = ((ax * ax + ay * ay) * (cx - bx) + (bx * bx + by * by) * (ax - cx) + (cx * cx + cy * cy) * (bx - ax)) / d
    r = math.hypot(ax - ux, ay - uy)
    if r <= 0.0:
        return [1.0] * m
    out: List[float] = []
    for p, q in zip(pts, pts[1:]):
        chord = math.hypot(q[0] - p[0], q[1] - p[1])
        if chord <= 1e-12:
            out.append(1.0)
        else:
            ratio = chord / (2.0 * r)
            if ratio >= 1.0:
                out.append(1.0)
            else:
                out.append((2.0 * r * math.asin(ratio)) / chord)
    return out


def _closest_point_t(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> Tuple[float, float]:
    """Return (t in [0, 1], distance) from point (px, py) to segment (a, b)."""
    dx = bx - ax
    dy = by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-24:
        return 0.0, math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / l2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    return t, math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _segment_cross_t(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> Optional[Tuple[float, float]]:
    """Return (t, u) in [0, 1] if two non-parallel segments intersect."""
    rx, ry = bx - ax, by - ay
    sx, sy = dx - cx, dy - cy
    denom = rx * sy - ry * sx
    if abs(denom) < 1e-12:
        return None
    qpx, qpy = cx - ax, cy - ay
    t = (qpx * sy - qpy * sx) / denom
    u = (qpx * ry - qpy * rx) / denom
    eps = 1e-6
    if -eps <= t <= 1.0 + eps and -eps <= u <= 1.0 + eps:
        return max(0.0, min(1.0, t)), max(0.0, min(1.0, u))
    return None


def _pad_to_local(pad: Mapping[str, Any]) -> Callable[[float, float], Point]:
    """Return a transform from board coordinates (mm) to pad-local coordinates (mm)."""
    cos = math.cos(math.radians(pad["rot"]))
    sin = math.sin(math.radians(pad["rot"]))
    ox, oy = pad.get("off", (0.0, 0.0))[:2]
    px, py = pad["x"], pad["y"]
    return lambda x, y: ((x - px) * cos - (y - py) * sin - ox, (x - px) * sin + (y - py) * cos - oy)


def _point_in_poly(poly: Sequence[Point], x: float, y: float) -> bool:
    """Even-odd point-in-polygon test."""
    inside = False
    px, py = poly[-1]
    for qx, qy in poly:
        if (qy > y) != (py > y):
            if x < px + (qx - px) * (y - py) / (qy - py):
                inside = not inside
        px, py = qx, qy
    return inside


def _point_in_pad_local(pad: Mapping[str, Any], u: float, v: float, tol: float = 1e-3) -> bool:
    """Return True if local point (u, v) is inside the pad copper."""
    w, h = float(pad["w"]), float(pad["h"])
    shape = pad["shape"]
    if shape in ("circle", "oval"):
        r = min(w, h) / 2.0
        if r <= 0.0:
            return False
        ax, ay = -(w / 2.0 - r), -(h / 2.0 - r)
        bx, by = w / 2.0 - r, h / 2.0 - r
        if w >= h:
            ay = by = 0.0
        else:
            ax = bx = 0.0
        _, d = _closest_point_t(ax, ay, bx, by, u, v)
        return d <= r + tol
    if abs(u) <= w / 2.0 + tol and abs(v) <= h / 2.0 + tol:
        return True
    prims = pad.get("prims")
    if prims:
        ox, oy = pad.get("off", (0.0, 0.0))[:2]
        for width, fill, f in prims:
            pp = [(pu - ox, pv - oy) for pu, pv in _pts(f)]
            if fill and len(pp) >= 3 and _point_in_poly(pp, u, v):
                return True
            if width > 0.0 and len(pp) >= 2:
                hr = width / 2.0 + tol
                for p0, p1 in zip(pp, pp[1:]):
                    if _closest_point_t(p0[0], p0[1], p1[0], p1[1], u, v)[1] <= hr:
                        return True
    return False


def _pad_span(pad: Mapping[str, Any], to_local: Callable[[float, float], Point], seg: Sequence[float], t: float) -> Tuple[float, float]:
    """Return the part of a segment around t that is in the pad."""
    ax, ay, bx, by = seg[:4]

    def edge(end: float) -> float:
        def inside(m: float) -> bool:
            return _point_in_pad_local(pad, *to_local(ax + m * (bx - ax), ay + m * (by - ay)))

        if inside(end):
            return end
        inner, outer = t, end
        for _ in range(24):
            m = (inner + outer) * 0.5
            inner, outer = (m, outer) if inside(m) else (inner, m)
        return inner

    return edge(0.0), edge(1.0)


def _pad_bbox(pad: Mapping[str, Any]) -> Tuple[float, float, float, float]:
    """Return axis-aligned bounding box (x0, y0, x1, y1) of a pad in board mm."""
    put = _pad_place(pad)
    w, h = float(pad["w"]), float(pad["h"])
    xs: List[float] = []
    ys: List[float] = []
    for u, v in ((-w / 2.0, -h / 2.0), (w / 2.0, -h / 2.0), (w / 2.0, h / 2.0), (-w / 2.0, h / 2.0)):
        px, py = put(u, v)
        xs.append(px)
        ys.append(py)
    ox, oy = pad.get("off", (0.0, 0.0))[:2]
    for _width, _fill, f in pad.get("prims", []):
        for pu, pv in _pts(f):
            px, py = put(pu - ox, pv - oy)
            xs.append(px)
            ys.append(py)
    return min(xs), min(ys), max(xs), max(ys)


def _point_in_raster(ras: Raster, x: float, y: float) -> Optional[int]:
    """Return zone cell index if (x, y) lies on a filled sub-cell, else None."""
    si = int((x - ras.x0) / ras.d)
    sj = int((y - ras.y0) / ras.d)
    if 0 <= si < ras.w and 0 <= sj < ras.h and ras.rows[sj][si]:
        return (sj // ras.n) * ras.nx + (si // ras.n)
    return None


def _qualifying_drawn_copper(
    board: Board,
    net_id: int,
    layer_name: str,
    layer_idx: int,
    notes: List[str],
) -> List[List[Point]]:
    """Return filled drawn copper polygons that touch this net and no other net."""
    polys: List[List[Point]] = []
    for lay, _w, filled, f in board.copper:
        if lay != layer_name or not filled or len(f) < 6:
            continue
        pts = _pts(f)
        if len(pts) < 3:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        bx0, by0, bx1, by1 = min(xs), min(ys), max(xs), max(ys)

        def hits(x: float, y: float) -> bool:
            return bx0 <= x <= bx1 and by0 <= y <= by1 and _point_in_poly(pts, x, y)

        touches_this = False
        touches_other = False
        for tlay, tnid, _tw, ax, ay, bx, by in board.tracks:
            if tlay != layer_name or tnid < 0:
                continue
            if hits(ax, ay) or hits(bx, by) or hits((ax + bx) * 0.5, (ay + by) * 0.5):
                if tnid == net_id:
                    touches_this = True
                else:
                    touches_other = True
        for p, lidx in zip(board.pads, board.pad_layers):
            if p["net"] < 0 or layer_idx not in lidx:
                continue
            if hits(p["x"], p["y"]):
                if p["net"] == net_id:
                    touches_this = True
                else:
                    touches_other = True
        for (vnid, vx, vy, _vs, _vd), (va, vz) in zip(board.vias, board.via_layers):
            if vnid < 0 or not (va <= layer_idx <= vz):
                continue
            if hits(vx, vy):
                if vnid == net_id:
                    touches_this = True
                else:
                    touches_other = True
        if touches_this and not touches_other:
            polys.append(pts)
        elif touches_this and touches_other:
            note = "Skipped drawn copper on %s touching multiple nets." % layer_name
            if note not in notes:
                notes.append(note)
    return polys


# ---------------------------------------------------------------------------
# Disjoint-set union
# ---------------------------------------------------------------------------

class _DSU:
    def __init__(self) -> None:
        self.parent: List[int] = []

    def add(self) -> int:
        i = len(self.parent)
        self.parent.append(i)
        return i

    def find(self, x: int) -> int:
        p = self.parent
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> int:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra
        return ra


# ---------------------------------------------------------------------------
# Sparse island solver: exact deg 1/2 elimination + Cholesky or MG-PCG
# ---------------------------------------------------------------------------

def _pads_touch(p: Mapping[str, Any], q: Mapping[str, Any]) -> bool:
    """Tell whether the copper of two pads overlaps."""
    a, b = _pad_bbox(p), _pad_bbox(q)
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    if x1 < x0 or y1 < y0:
        return False
    in_p, in_q = _pad_to_local(p), _pad_to_local(q)
    nx, ny = min(60, math.ceil((x1 - x0) / SUB) + 1), min(60, math.ceil((y1 - y0) / SUB) + 1)
    return any(
        _point_in_pad_local(p, *in_p(x, y)) and _point_in_pad_local(q, *in_q(x, y))
        for x in (x0 + (x1 - x0) * i / nx for i in range(nx + 1))
        for y in (y0 + (y1 - y0) * j / ny for j in range(ny + 1))
    )


def _fill_pads(ras: Raster, li: int, pads: Sequence[Tuple[Dict[str, Any], List[int]]], vias: Sequence[Tuple[float, float, float, float, int, int]]) -> None:
    """Add each pad and via ring that touches the zone to its copper. A spoke that ends below a pad then reaches the pad in each cell size."""
    shapes: List[Tuple[Tuple[float, float, float, float], Callable[[float, float], bool]]] = []
    for p, valid in pads:
        if li in valid:
            to_local = _pad_to_local(p)
            shapes.append((_pad_bbox(p), lambda x, y, p=p, to_local=to_local: _point_in_pad_local(p, *to_local(x, y), tol=0.0)))
    for vx, vy, size, _drill, va, vz in vias:
        if va <= li <= vz:
            r = size * 0.5
            shapes.append(((vx - r, vy - r, vx + r, vy + r), lambda x, y, vx=vx, vy=vy, r=r: math.hypot(x - vx, y - vy) <= r))
    d, rows = ras.d, ras.rows
    fills: List[List[Tuple[int, int]]] = []
    for box, inside in shapes:
        spots = [
            (sr, sc)
            for sr in range(max(0, int((box[1] - ras.y0) / d)), min(ras.h, int((box[3] - ras.y0) / d) + 1))
            for sc in range(max(0, int((box[0] - ras.x0) / d)), min(ras.w, int((box[2] - ras.x0) / d) + 1))
            if inside(ras.x0 + (sc + 0.5) * d, ras.y0 + (sr + 0.5) * d)
        ]
        if any(rows[sr][sc] for sr, sc in spots):
            fills.append(spots)
    for spots in fills:
        for sr, sc in spots:
            rows[sr][sc] = 1


def _empty_result(net: str, layers: List[str], notes: List[str], joined: List[str]) -> NetCurrents:
    return NetCurrents(
        net=net,
        layers=layers,
        loss=0.0,
        loss_map={},
        tracks=[],
        vias=[],
        zone={},
        drop={},
        balance=Balance(node=0.0, power=0.0),
        notes=notes,
        joined=joined,
    )


def _add_loss(loss_map: Dict[Tuple[int, float, float], float], layer: int, x: float, y: float, watts: float) -> None:
    if watts == 0.0:
        return
    key = (layer, round(x, 6), round(y, 6))
    loss_map[key] = loss_map.get(key, 0.0) + watts


def solve_net(
    board: Board,
    net: str,
    modes: Sequence[Mapping[str, float]],
    settings: Optional[Settings] = None,
    temperature: Optional[TempFunc] = None,
    cancel: Optional[threading.Event] = None,
    mean: Optional[Mapping[str, float]] = None,
) -> NetCurrents:
    """Solve currents, voltage drops, resistance and Joule loss for one net.

    modes is a list of dicts {REF.NUMBER: A} (positive = into the copper).
    temperature, when given, is called as temperature(layer_index, x_mm, y_mm) -> degC.
    """
    _check_cancel(cancel)
    cfg = settings if settings is not None else Settings()
    cell = min(FINE, float(cfg.cell))
    layers = list(board.stack)
    nl = len(layers)
    at = {name: i for i, name in enumerate(layers)}
    t_cu, gaps, _total_m, notes = stackup(board, cfg)
    plating_m = cfg.plating * 1e-3

    if net not in board.nets:
        if any(v for m in modes for v in m.values()):
            raise CopperError("Net %s is not in the board." % net)
        notes.append("Net %s is not in the board." % net)
        return _empty_result(net, layers, notes, [])
    net_id = board.nets.index(net)

    def temp_at(layer: int, x_mm: float, y_mm: float) -> float:
        return 20.0 if temperature is None else float(temperature(layer, x_mm, y_mm))

    # 1. Collect net geometry.
    raw_segs: List[List[Tuple[float, float, float, float, float, float]]] = [[] for _ in range(nl)]
    for lay, nid, w, ax, ay, bx, by in board.tracks:
        if nid == net_id and lay in at and w > 0.0:
            if math.hypot(bx - ax, by - ay) > 1e-9:
                raw_segs[at[lay]].append((ax, ay, bx, by, w, 1.0))
    for lay, nid, w, flat in board.arcs:
        if nid == net_id and lay in at and w > 0.0:
            pts = _pts(flat)
            factors = _arc_chord_factors(pts)
            li = at[lay]
            for (ax, ay), (bx, by), fac in zip(pts, pts[1:], factors):
                if math.hypot(bx - ax, by - ay) > 1e-9:
                    raw_segs[li].append((ax, ay, bx, by, w, fac))

    zone_polys: List[List[List[Point]]] = [[] for _ in range(nl)]
    for lay, nid, flat in board.zones:
        if nid == net_id and lay in at and len(flat) >= 6:
            zone_polys[at[lay]].append(_pts(flat))
    for li, lname in enumerate(layers):
        drawn = _qualifying_drawn_copper(board, net_id, lname, li, notes)
        zone_polys[li].extend(drawn)

    net_vias: List[Tuple[float, float, float, float, int, int]] = []
    for (nid, vx, vy, size, drill), (a, z) in zip(board.vias, board.via_layers):
        if nid == net_id:
            a = max(0, min(nl - 1, a))
            z = max(a, min(nl - 1, z))
            net_vias.append((vx, vy, float(size), float(drill), a, z))

    net_pads: List[Tuple[Dict[str, Any], List[int]]] = []
    for p, lidx in zip(board.pads, board.pad_layers):
        if p["net"] == net_id:
            valid = [idx for idx in lidx if 0 <= idx < nl]
            if valid:
                net_pads.append((p, valid))

    if not any(raw_segs) and not any(zone_polys) and not net_vias and not net_pads:
        notes.append("Net %s has no copper." % net)
        return _empty_result(net, layers, notes, [])

    if board.unfilled:
        notes.append("%d copper zones are unfilled; press B in the PCB editor to fill." % board.unfilled)
    if board.zones_cut:
        notes.append("The board has too much zone copper to read all of it. The resistance can be too high.")

    # 2. Build the filled copper of this net.
    zone_ras: List[Optional[Raster]] = [None] * nl
    planes: List[Optional[Plane]] = [None] * nl
    zone_g: List[List[float]] = [[] for _ in range(nl)]  # the conductance of each link of the plane
    zone_nx = 0
    zone_ny = 0
    zx0 = zy0 = 0.0
    sub_n = 2
    if any(zone_polys):
        xs: List[float] = []
        ys: List[float] = []
        for polys in zone_polys:
            for poly in polys:
                for x, y in poly:
                    xs.append(x)
                    ys.append(y)
        for p, _valid in net_pads:
            px0, py0, px1, py1 = _pad_bbox(p)
            xs.extend((px0, px1))
            ys.extend((py0, py1))
        while (max(xs) - min(xs)) * (max(ys) - min(ys)) / cell**2 * sum(map(bool, zone_polys)) > MOST_CELLS:
            cell *= 2.0
        if cell > min(FINE, float(cfg.cell)):
            notes.append("Net %s is very large: cells of %.2g mm. The resistance of its zones is less exact." % (net, cell))
        zx0 = math.floor(min(xs) / cell) * cell
        zy0 = math.floor(min(ys) / cell) * cell
        zx1 = math.ceil(max(xs) / cell) * cell
        zy1 = math.ceil(max(ys) / cell) * cell
        zone_nx = max(1, math.ceil((zx1 - zx0) / cell - 1e-6))
        zone_ny = max(1, math.ceil((zy1 - zy0) / cell - 1e-6))
        sub_n = max(2, math.ceil(cell / SUB - 1e-9))
        sub_n += sub_n & 1
        for li in range(nl):
            _check_cancel(cancel)
            if not zone_polys[li]:
                continue
            ras = Raster(zx0, zy0, zone_nx, zone_ny, cell, sub_n)
            for poly in zone_polys[li]:  # one by one: in one call, two areas that overlap make a hole
                ras.edges([poly])
            _fill_pads(ras, li, net_pads, net_vias)
            plane = Plane(ras)
            if temperature is None:
                scu = t_cu[li] / RHO_20
                zone_g[li] = [w * scu for _a, _b, w in plane.links]
            else:
                for a, b, w in plane.links:
                    (x1, y1), (x2, y2) = plane.middle(a), plane.middle(b)
                    zone_g[li].append(w * t_cu[li] / _rho(temp_at(li, 0.5 * (x1 + x2), 0.5 * (y1 + y2))))
            zone_ras[li] = ras
            planes[li] = plane

    # 3. Allocate raw nodes in DSU.
    dsu = _DSU()
    pin_node: Dict[str, int] = {}
    pin_counts: Dict[str, int] = {}
    pad_raw: List[int] = []
    for p, _valid in net_pads:
        ref = p.get("ref", "")
        num = p.get("num", "")
        if ref and num:
            pname = "%s.%s" % (ref, num)
            pin_counts[pname] = pin_counts.get(pname, 0) + 1
            if pname not in pin_node:
                pin_node[pname] = dsu.add()
            pad_raw.append(pin_node[pname])
        else:
            pad_raw.append(dsu.add())
    joined = sorted(pname for pname, cnt in pin_counts.items() if cnt > 1)

    zone_node: List[Dict[int, int]] = [{} if plane is None else {k: dsu.add() for k in plane.near} for plane in planes]

    def attach(li: int, node: int, box: Tuple[float, float, float, float], inside: Callable[[float, float], bool]) -> None:
        """Join a pad to the zone cells under it. The links around it get the distance from its edge, not from the middle of a cell."""
        plane, zn, g = planes[li], zone_node[li], zone_g[li]
        if plane is None:
            return
        ras = plane.ras
        count: Dict[int, List[int]] = {}
        for sr in range(max(0, int((box[1] - zy0) / cell)) * sub_n, min(zone_ny, int((box[3] - zy0) / cell) + 1) * sub_n):
            y = zy0 + (sr + 0.5) * ras.d
            for sc in range(max(0, int((box[0] - zx0) / cell)) * sub_n, min(zone_nx, int((box[2] - zx0) / cell) + 1) * sub_n):
                k = plane.sample(sr, sc)
                if k is not None:
                    c = count.setdefault(k, [0, 0])
                    c[0] += 1
                    c[1] += inside(zx0 + (sc + 0.5) * ras.d, y)
        part = {k: hit / all_ for k, (all_, hit) in count.items() if hit and k in zn}
        held: Set[int] = set()
        cells: Set[int] = set()
        for k in sorted(part, key=lambda c: -part[c]):
            # A cell with less than half of its area counts only alone, as at the spoke of a thermal relief.
            kc = k % plane.cells
            if part[k] >= 0.5 or not any(kc + a + b * zone_nx in cells for a in (-1, 0, 1) for b in (-1, 0, 1)):
                held.add(k)
                cells.add(kc)
                dsu.union(node, zn[k])
        for k in held:
            for link in plane.near[k]:
                a, b, _w = plane.links[link]
                other = b if a == k else a
                if other not in held:
                    g[link] /= max(0.1, 1.5 - part[k] - part.get(other, 0.0))

    for (p, valid), pr in zip(net_pads, pad_raw):
        to_local = _pad_to_local(p)
        for li in valid:
            attach(li, pr, _pad_bbox(p), lambda x, y: _point_in_pad_local(p, *to_local(x, y), tol=0.0))

    # Vias: a node on each of their layers.
    via_nodes: List[Dict[int, int]] = []
    for vx, vy, size, _drill, va, vz in net_vias:
        vn: Dict[int, int] = {li: dsu.add() for li in range(va, vz + 1)}
        r_via = size * 0.5
        for li, node in vn.items():
            attach(li, node, (vx - r_via, vy - r_via, vx + r_via, vy + r_via), lambda x, y: math.hypot(x - vx, y - vy) <= r_via)
        via_nodes.append(vn)

    # Pads that overlap, and vias at one place, are one piece of copper.
    for i, ((p, valid), pr) in enumerate(zip(net_pads, pad_raw)):
        for (q, others), qr in zip(net_pads[:i], pad_raw):
            if set(valid) & set(others) and _pads_touch(p, q):
                dsu.union(pr, qr)
    for i, (vx, vy, size, _drill, va, vz) in enumerate(net_vias):
        for j, (ux, uy, other_size, _d, ua, uz) in enumerate(net_vias[:i]):
            if math.hypot(vx - ux, vy - uy) <= 0.5 * (size + other_size):
                for li in range(max(va, ua), min(vz, uz) + 1):
                    dsu.union(via_nodes[i][li], via_nodes[j][li])

    # Connect pads directly to vias on shared layers (via-in-pad).
    for (p, valid), pr in zip(net_pads, pad_raw):
        px0, py0, px1, py1 = _pad_bbox(p)
        to_local = _pad_to_local(p)
        for v_idx, (vx, vy, size, _drill, va, vz) in enumerate(net_vias):
            vr = max(size * 0.5, 1e-3)
            if vx < px0 - vr or vx > px1 + vr or vy < py0 - vr or vy > py1 + vr:
                continue
            lu, lv = to_local(vx, vy)
            if _point_in_pad_local(p, lu, lv, tol=vr):
                for li in valid:
                    if va <= li <= vz:
                        dsu.union(pr, via_nodes[v_idx][li])

    # 4. Split tracks at intersections, T-junctions, vias, pads, and zone cells.
    track_raw_nodes: Dict[Tuple[int, int, int], int] = {}

    def get_track_node(li: int, x: float, y: float) -> int:
        key = (li, round(x * 10000), round(y * 10000))
        node = track_raw_nodes.get(key)
        if node is None:
            node = dsu.add()
            track_raw_nodes[key] = node
        return node

    track_pieces: List[Tuple[int, float, float, float, float, float, float, int, int]] = []
    # (layer, ax, ay, bx, by, width, conductance, raw_u, raw_v)
    for li in range(nl):
        segs = raw_segs[li]
        if not segs:
            continue
        ns = len(segs)
        splits: List[List[float]] = [[0.0, 1.0] for _ in range(ns)]
        bboxes = [
            (min(s[0], s[2]), min(s[1], s[3]), max(s[0], s[2]), max(s[1], s[3]))
            for s in segs
        ]

        group = _DSU()  # the segments, pads and vias that are joined on this layer
        for _k in range(ns + len(net_pads) + len(net_vias)):
            group.add()
        close: List[Tuple[int, int]] = []

        # Track-track intersections and endpoint-on-segment touches (x-sorted sweep).
        order = sorted(range(ns), key=lambda idx: bboxes[idx][0] - segs[idx][4] * 0.5)
        for oi in range(ns):
            i = order[oi]
            ax, ay, bx, by, w1, _f1 = segs[i]
            bx0, by0, bx1, by1 = bboxes[i]
            pad1 = max(w1 * 0.5, 1e-3)
            for oj in range(oi + 1, ns):
                j = order[oj]
                cx, cy, dx, dy, w2, _f2 = segs[j]
                cx0, cy0, cx1, cy1 = bboxes[j]
                pad2 = max(w2 * 0.5, 1e-3)
                if cx0 - pad2 > bx1 + pad1:
                    break
                if cy0 - pad2 > by1 + pad1 or cy1 + pad2 < by0 - pad1:
                    continue
                hit = _segment_cross_t(ax, ay, bx, by, cx, cy, dx, dy)
                if hit is not None:
                    ti, tj = hit
                    group.union(i, j)
                    splits[i].append(ti)
                    splits[j].append(tj)
                    dsu.union(
                        get_track_node(li, ax + ti * (bx - ax), ay + ti * (by - ay)),
                        get_track_node(li, cx + tj * (dx - cx), cy + tj * (dy - cy)),
                    )
                else:
                    # T-junction check: endpoint of j near segment i, or vice versa.
                    close.append((i, j))
                    for ex, ey in ((cx, cy), (dx, dy)):
                        ti, dist = _closest_point_t(ax, ay, bx, by, ex, ey)
                        if dist <= pad1:
                            group.union(i, j)
                            splits[i].append(ti)
                            dsu.union(
                                get_track_node(li, ax + ti * (bx - ax), ay + ti * (by - ay)),
                                get_track_node(li, ex, ey),
                            )
                    for ex, ey in ((ax, ay), (bx, by)):
                        tj, dist = _closest_point_t(cx, cy, dx, dy, ex, ey)
                        if dist <= pad2:
                            group.union(i, j)
                            splits[j].append(tj)
                            dsu.union(
                                get_track_node(li, cx + tj * (dx - cx), cy + tj * (dy - cy)),
                                get_track_node(li, ex, ey),
                            )

        # Vias touching tracks on this layer.
        for v_idx, (vx, vy, size, _drill, va, vz) in enumerate(net_vias):
            if not (va <= li <= vz):
                continue
            vr = max(size * 0.5, 1e-3)
            vnode = via_nodes[v_idx][li]
            for i, (ax, ay, bx, by, w, _f) in enumerate(segs):
                bx0, by0, bx1, by1 = bboxes[i]
                reach = vr + w * 0.5  # the copper of the track touches the ring, also when its centre line does not
                if vx < bx0 - reach or vx > bx1 + reach or vy < by0 - reach or vy > by1 + reach:
                    continue
                ti, dist = _closest_point_t(ax, ay, bx, by, vx, vy)
                if dist < reach - 1e-3:
                    group.union(i, ns + len(net_pads) + v_idx)
                    splits[i].append(ti)
                    dsu.union(
                        get_track_node(li, ax + ti * (bx - ax), ay + ti * (by - ay)),
                        vnode,
                    )

        # Pads touching tracks on this layer. The metal of a pad has one potential, so the track starts at its edge.
        spans: List[List[Tuple[float, float, int]]] = [[] for _ in range(ns)]
        for p_idx, ((p, valid), pr) in enumerate(zip(net_pads, pad_raw)):
            if li not in valid:
                continue
            px0, py0, px1, py1 = _pad_bbox(p)
            to_local = _pad_to_local(p)
            cx_p, cy_p = p["x"], p["y"]
            for i, (ax, ay, bx, by, w, _f) in enumerate(segs):
                bx0, by0, bx1, by1 = bboxes[i]
                reach = max(w * 0.5, 1e-3)
                if bx1 < px0 - reach or bx0 > px1 + reach or by1 < py0 - reach or by0 > py1 + reach:
                    continue
                # The point nearest to the pad centre comes first, then the ends, then the points between them.
                ti, _dist = _closest_point_t(ax, ay, bx, by, cx_p, cy_p)
                steps = max(1, math.ceil(math.hypot(bx - ax, by - ay) / 0.1))
                spots = [ti, 0.0, 1.0]
                for k in range(1, steps):
                    x, y = ax + (bx - ax) * k / steps, ay + (by - ay) * k / steps
                    if px0 - reach <= x <= px1 + reach and py0 - reach <= y <= py1 + reach:
                        spots.append(k / steps)
                local = [to_local(ax + te * (bx - ax), ay + te * (by - ay)) for te in spots]
                te = next((t for t, uv in zip(spots, local) if _point_in_pad_local(p, *uv)), None)
                if te is not None:
                    t0, t1 = _pad_span(p, to_local, segs[i], te)
                    splits[i] += [t0, te, t1]
                    spans[i].append((t0, t1, pr))
                else:
                    # The centre line stays outside, but the copper of the track can touch the pad.
                    te = next((t for t, uv in zip(spots, local) if _point_in_pad_local(p, *uv, tol=reach - 1e-3)), None)
                    if te is None:
                        continue
                    splits[i].append(te)
                group.union(i, ns + p_idx)
                dsu.union(get_track_node(li, ax + te * (bx - ax), ay + te * (by - ay)), pr)

        # Two tracks that touch only with their width. Join them when nothing else on the layer does.
        for i, j in close:
            if group.find(i) == group.find(j):
                continue
            ax, ay, bx, by, w1, _f1 = segs[i]
            cx, cy, dx, dy, w2, _f2 = segs[j]
            ways = []
            for tj, ex, ey in ((0.0, cx, cy), (1.0, dx, dy)):
                ti, dist = _closest_point_t(ax, ay, bx, by, ex, ey)
                ways.append((dist, ti, tj))
            for ti, ex, ey in ((0.0, ax, ay), (1.0, bx, by)):
                tj, dist = _closest_point_t(cx, cy, dx, dy, ex, ey)
                ways.append((dist, ti, tj))
            dist, ti, tj = min(ways)
            if dist < 0.5 * (w1 + w2) - 1e-3:
                group.union(i, j)
                splits[i].append(ti)
                splits[j].append(tj)
                dsu.union(
                    get_track_node(li, ax + ti * (bx - ax), ay + ti * (by - ay)),
                    get_track_node(li, cx + tj * (dx - cx), cy + tj * (dy - cy)),
                )

        # Subdivide tracks inside a filled zone at cell spacing and link to zone cells.
        plane = planes[li]
        zn = zone_node[li]
        t_m = t_cu[li]

        def touch(x: float, y: float, ux: float, uy: float, out: float) -> Optional[int]:
            """The zone node below a track at (x, y). (ux, uy) is its width across, out is 1 or -1 at an end with a round cap."""
            assert plane is not None
            k = plane.node(x, y)
            if k in zn:
                return k
            spots = [(o, 0.0) for o in sorted(ACROSS, key=abs)]
            if out:
                spots += [(0.48 * math.sin(q * math.pi / 8), 0.48 * math.cos(q * math.pi / 8)) for q in (0, 1, -1, 2, -2, 3, -3)]
            for across, along in spots:
                k = plane.node(x + ux * across + uy * along * out, y + uy * across - ux * along * out)
                if k in zn:
                    return k
            return None

        for i, (ax, ay, bx, by, w, fac) in enumerate(segs):
            seg_len = math.hypot(bx - ax, by - ay)
            ux, uy = -(by - ay) / seg_len * w, (bx - ax) / seg_len * w
            if plane is not None and zn:
                n_steps = max(1, math.ceil(seg_len / cell))
                for st in range(n_steps + 1):
                    ts = st / n_steps
                    sx = ax + ts * (bx - ax)
                    sy = ay + ts * (by - ay)
                    if touch(sx, sy, ux, uy, 0.0) is not None:
                        splits[i].append(ts)
            ts_sorted = sorted(splits[i])
            dedup: List[float] = [ts_sorted[0]]
            for t in ts_sorted[1:]:
                if t - dedup[-1] > 1e-6:
                    dedup.append(t)
            for ta, tb in zip(dedup, dedup[1:]):
                pa_x, pa_y = ax + ta * (bx - ax), ay + ta * (by - ay)
                pb_x, pb_y = ax + tb * (bx - ax), ay + tb * (by - ay)
                piece_len = math.hypot(pb_x - pa_x, pb_y - pa_y) * fac
                if piece_len <= 1e-9:
                    continue
                na = get_track_node(li, pa_x, pa_y)
                nb = get_track_node(li, pb_x, pb_y)
                tm = (ta + tb) * 0.5
                owner = next((pr for t0, t1, pr in spans[i] if t0 - 1e-9 <= tm <= t1 + 1e-9), None)
                if owner is not None:
                    dsu.union(na, owner)
                    dsu.union(nb, owner)
                    continue
                mx, my = (pa_x + pb_x) * 0.5, (pa_y + pb_y) * 0.5
                free = w
                if plane is not None and zn:
                    za = touch(pa_x, pa_y, ux, uy, -1.0 if ta == 0.0 else 0.0)
                    zb = touch(pb_x, pb_y, ux, uy, 1.0 if tb == 1.0 else 0.0)
                    if za is not None:
                        dsu.union(na, zn[za])
                    if zb is not None:
                        dsu.union(nb, zn[zb])
                    if za is not None and zb is not None:
                        # A track in a zone is the same copper, so it counts only where the zone does not cover it.
                        n_cut = max(1, math.ceil(piece_len / SUB))
                        cover = []
                        for q in range(n_cut):
                            f = (q + 0.5) / n_cut
                            x, y = pa_x + f * (pb_x - pa_x), pa_y + f * (pb_y - pa_y)
                            cover.append(sum(plane.node(x + ux * o, y + uy * o) is not None for o in ACROSS) / len(ACROSS))
                        if min(cover) == 1.0:
                            continue
                        if min(cover) > 0.0:  # else the track is the only copper over a gap
                            free = w * (1.0 - sum(cover) / n_cut)
                rho = _rho(temp_at(li, mx, my))
                g = (free * 1e-3 * t_m) / (rho * piece_len * 1e-3)
                track_pieces.append((li, pa_x, pa_y, pb_x, pb_y, free, g, na, nb))

    # Two segments of one track can lie on each other. The copper counts once, with the larger width.
    single: Dict[Tuple[int, int, int], List[int]] = {}
    keep: List[Tuple[int, float, float, float, float, float, float, int, int]] = []
    for piece in track_pieces:
        li, x1, y1, x2, y2, w, _g, na, nb = piece
        ca, cb = dsu.find(na), dsu.find(nb)
        same = single.setdefault((li, min(ca, cb), max(ca, cb)), [])
        for at_ in same:
            old = keep[at_]
            if math.hypot(old[1] + old[3] - x1 - x2, old[2] + old[4] - y1 - y2) < 0.01 and abs(math.hypot(old[3] - old[1], old[4] - old[2]) - math.hypot(x2 - x1, y2 - y1)) < 0.01:
                if w > old[5]:
                    keep[at_] = piece
                break
        else:
            same.append(len(keep))
            keep.append(piece)
    track_pieces = keep

    # 5. Collect via barrel elements (one per neighbouring layer pair).
    via_edges: List[Tuple[int, int, int, float, int, int]] = []
    # (via_idx, layer_top, layer_bot, conductance, raw_u, raw_v)
    for v_idx, (vx, vy, _size, drill, va, vz) in enumerate(net_vias):
        if vz <= va:
            continue
        if drill <= 0.0:
            notes.append("Skipped via at (%.3f, %.3f) with zero drill." % (vx, vy))
            continue
        area_m2 = math.pi * (drill * 1e-3 + plating_m) * plating_m
        for li in range(va, vz):
            h = gaps[li]
            if h <= 0.0:
                continue
            rho = _rho(temp_at(li, vx, vy))
            g = area_m2 / (rho * h)
            via_edges.append((v_idx, li, li + 1, g, via_nodes[v_idx][li], via_nodes[v_idx][li + 1]))

    # 6. Collect canonical nodes, edges, and zone links.
    all_edges: List[Tuple[int, int, float]] = []
    active_nodes: Set[int] = set()

    for _li, _ax, _ay, _bx, _by, _w, g, na, nb in track_pieces:
        ca, cb = dsu.find(na), dsu.find(nb)
        active_nodes.add(ca)
        active_nodes.add(cb)
        if ca != cb:
            all_edges.append((ca, cb, g))

    for _vi, _la, _lb, g, na, nb in via_edges:
        ca, cb = dsu.find(na), dsu.find(nb)
        active_nodes.add(ca)
        active_nodes.add(cb)
        if ca != cb:
            all_edges.append((ca, cb, g))

    zone_cell_links: List[Tuple[int, int, int, float, int, int, float]] = []
    # (layer, node, node, g, raw_u, raw_v, width as a part of the cell side)
    pin_canon: Dict[str, int] = {p: dsu.find(n) for p, n in pin_node.items()}
    pin_canon_set = set(pin_canon.values())

    for li, plane in enumerate(planes):
        if plane is None:
            continue
        zn = zone_node[li]
        for (a, b, w), g in zip(plane.links, zone_g[li]):
            na, nb = zn[a], zn[b]
            ca, cb = dsu.find(na), dsu.find(nb)
            active_nodes.add(ca)
            active_nodes.add(cb)
            zone_cell_links.append((li, a, b, g, na, nb, w))
            if ca != cb:
                all_edges.append((ca, cb, g))

    for cn in pin_canon_set:
        active_nodes.add(cn)

    # 7. Partition into connected islands.
    comp_dsu = _DSU()
    node_to_cd: Dict[int, int] = {}
    for cn in active_nodes:
        node_to_cd[cn] = comp_dsu.add()
    for ca, cb, _g in all_edges:
        comp_dsu.union(node_to_cd[ca], node_to_cd[cb])

    island_nodes_map: Dict[int, List[int]] = {}
    for cn in active_nodes:
        root = comp_dsu.find(node_to_cd[cn])
        island_nodes_map.setdefault(root, []).append(cn)
    island_roots = list(island_nodes_map.keys())
    island_of: Dict[int, int] = {}
    for idx, root in enumerate(island_roots):
        for cn in island_nodes_map[root]:
            island_of[cn] = idx
    island_edges: List[List[Tuple[int, int, float]]] = [[] for _ in island_roots]
    for ca, cb, g in all_edges:
        island_edges[island_of[ca]].append((ca, cb, g))

    island_pins: List[List[str]] = [[] for _ in island_roots]
    for pname, cn in sorted(pin_canon.items()):
        island_pins[island_of[cn]].append(pname)

    # 8. Validate injected currents (open net check).
    def check_currents(cur_map: Mapping[str, float]) -> None:
        if not cur_map:
            return
        if not all(map(math.isfinite, cur_map.values())):
            raise CopperError("A current into net %s is not a number." % net, kind="currents")
        i_max = max((abs(v) for v in cur_map.values()), default=0.0)
        if i_max == 0.0:
            return
        tol = 1e-6 * i_max
        missing = [p for p, v in cur_map.items() if p not in pin_canon and abs(v) > tol]
        if missing:
            raise CopperError(
                "Net %s is open: missing pins %s." % (net, ", ".join(sorted(missing))),
                kind="open",
                islands=island_pins,
            )
        if abs(math.fsum(cur_map.values())) > tol:
            raise CopperError("The currents into net %s do not add up to zero." % net, kind="currents")
        per_island = [0.0] * len(island_roots)
        for p, v in cur_map.items():
            if p in pin_canon:
                per_island[island_of[pin_canon[p]]] += v
        if any(abs(s) > tol for s in per_island):
            desc = ", ".join("[" + ", ".join(ps) + "]" for ps in island_pins if ps)
            raise CopperError(
                "Net %s is open: island currents do not balance (islands: %s)." % (net, desc),
                kind="open",
                islands=island_pins,
            )

    for mode in modes:
        check_currents(mode)
    if mean is not None:
        check_currents(mean)

    # 9. Build per-island solvers lazily or once for all islands that receive currents.
    solvers: List[Optional[Island]] = [None] * len(island_roots)

    def solve_island(idx: int, amps: Mapping[int, float]) -> Dict[int, float]:
        try:
            s = solvers[idx]
            if s is None:
                s = solvers[idx] = Island(island_nodes_map[island_roots[idx]], island_edges[idx], cancel)
            return dict(zip(s.nodes, s.solve(amps, RES_TOL, cancel)))
        except NoConvergence as exc:
            raise CopperError("KiSpice cannot solve the currents of net %s. %s" % (net, exc), kind="solver") from exc

    def solve_vector(cur_map: Mapping[str, float]) -> Tuple[Dict[int, float], Dict[int, float]]:
        volts: Dict[int, float] = {}
        inj: Dict[int, float] = {}
        per_island_cur: Dict[int, Dict[int, float]] = {}
        for p, v in cur_map.items():
            if p in pin_canon and v != 0.0:
                cn = pin_canon[p]
                inj[cn] = inj.get(cn, 0.0) + v
                idx = island_of[cn]
                per_island_cur.setdefault(idx, {})[cn] = per_island_cur.get(idx, {}).get(cn, 0.0) + v
        for idx, cmap in per_island_cur.items():
            volts.update(solve_island(idx, cmap))
        return volts, inj

    # 10. Solve all modes and accumulate RMS currents, losses, and balance.
    track_i2 = [0.0] * len(track_pieces)
    track_loss = [0.0] * len(track_pieces)
    via_i2 = [0.0] * len(via_edges)
    via_loss = [0.0] * len(via_edges)
    zone_loss_map: Dict[Tuple[int, float, float], float] = {}
    zone_jx2: Dict[Tuple[int, int], float] = {}
    zone_jy2: Dict[Tuple[int, int], float] = {}
    total_loss = 0.0
    total_p_in = 0.0
    max_node_res = 0.0
    i_ref_global = 0.0
    last_mode_volts: Dict[int, float] = {}
    last_mode_cur: Optional[Mapping[str, float]] = None

    for mode in modes:
        _check_cancel(cancel)
        volts, inj = solve_vector(mode)
        last_mode_volts = volts
        last_mode_cur = mode
        if not inj:
            continue
        p_in = sum(val * volts.get(cn, 0.0) for cn, val in inj.items())
        total_p_in += p_in
        mode_loss = 0.0
        node_res: Dict[int, float] = {cn: -val for cn, val in inj.items()}
        i_ref = max((abs(val) for val in inj.values()), default=0.0)

        for idx, (_li, _ax, _ay, _bx, _by, _w, g, na, nb) in enumerate(track_pieces):
            ca, cb = dsu.find(na), dsu.find(nb)
            if ca == cb:
                continue
            cur = g * (volts.get(ca, 0.0) - volts.get(cb, 0.0))
            p = cur * cur / g
            track_i2[idx] += cur * cur
            track_loss[idx] += p
            mode_loss += p
            node_res[ca] = node_res.get(ca, 0.0) + cur
            node_res[cb] = node_res.get(cb, 0.0) - cur
            if abs(cur) > i_ref:
                i_ref = abs(cur)

        for idx, (_vi, _la, _lb, g, na, nb) in enumerate(via_edges):
            ca, cb = dsu.find(na), dsu.find(nb)
            if ca == cb:
                continue
            cur = g * (volts.get(ca, 0.0) - volts.get(cb, 0.0))
            p = cur * cur / g
            via_i2[idx] += cur * cur
            via_loss[idx] += p
            mode_loss += p
            node_res[ca] = node_res.get(ca, 0.0) + cur
            node_res[cb] = node_res.get(cb, 0.0) - cur
            if abs(cur) > i_ref:
                i_ref = abs(cur)

        # Accumulate zone cell link currents for density and loss map.
        cell_ix: Dict[Tuple[int, int], float] = {}
        cell_iy: Dict[Tuple[int, int], float] = {}
        for li, k1, k2, g, na, nb, w in zone_cell_links:
            ca, cb = dsu.find(na), dsu.find(nb)
            if ca == cb:
                continue
            cur = g * (volts.get(ca, 0.0) - volts.get(cb, 0.0))
            if cur == 0.0:
                continue
            p = cur * cur / g
            mode_loss += p
            node_res[ca] = node_res.get(ca, 0.0) + cur
            node_res[cb] = node_res.get(cb, 0.0) - cur
            if abs(cur) > i_ref:
                i_ref = abs(cur)
            plane = planes[li]
            assert plane is not None
            x1, y1 = plane.middle(k1)
            x2, y2 = plane.middle(k2)
            _add_loss(zone_loss_map, li, x1, y1, 0.5 * p)
            _add_loss(zone_loss_map, li, x2, y2, 0.5 * p)
            half = 0.5 * cur / w  # the density comes from the open width between the two cells
            into = cell_ix if y1 == y2 else cell_iy
            into[(li, k1)] = into.get((li, k1), 0.0) + half
            into[(li, k2)] = into.get((li, k2), 0.0) + half

        for key, ix in cell_ix.items():
            area_mm2 = cell * (t_cu[key[0]] * 1e3)
            j = ix / area_mm2
            zone_jx2[key] = zone_jx2.get(key, 0.0) + j * j
        for key, iy in cell_iy.items():
            area_mm2 = cell * (t_cu[key[0]] * 1e3)
            j = iy / area_mm2
            zone_jy2[key] = zone_jy2.get(key, 0.0) + j * j

        total_loss += mode_loss
        if i_ref > i_ref_global:
            i_ref_global = i_ref
        if node_res:
            mr = max(abs(r) for r in node_res.values())
            if mr > max_node_res:
                max_node_res = mr

    # 11. Build track, via, zone outputs and loss map (sum == total_loss).
    loss_map: Dict[Tuple[int, float, float], float] = dict(zone_loss_map)
    tracks_out: List[TrackCurrent] = []
    for idx, (li, ax, ay, bx, by, w, _g, _na, _nb) in enumerate(track_pieces):
        irms = math.sqrt(track_i2[idx])
        t_mm = t_cu[li] * 1e3
        dens = irms / (w * t_mm)
        p = track_loss[idx]
        tracks_out.append(TrackCurrent(
            layer=li, ax=ax, ay=ay, bx=bx, by=by,
            width=w, thickness=t_mm, current=irms, density=dens, loss=p,
        ))
        seg_len = math.hypot(bx - ax, by - ay)
        if p > 0.0:
            n_pts = max(1, math.ceil(seg_len / cell))
            share = p / n_pts
            for k in range(n_pts):
                frac = (k + 0.5) / n_pts
                _add_loss(loss_map, li, ax + frac * (bx - ax), ay + frac * (by - ay), share)

    via_i_max = [0.0] * len(net_vias)
    via_p_sum = [0.0] * len(net_vias)
    for idx, (vi, la, lb, _g, _na, _nb) in enumerate(via_edges):
        vx, vy, _size, _drill, _va, _vz = net_vias[vi]
        irms = math.sqrt(via_i2[idx])
        p = via_loss[idx]
        if irms > via_i_max[vi]:
            via_i_max[vi] = irms
        via_p_sum[vi] += p
        if p > 0.0:
            _add_loss(loss_map, la, vx, vy, 0.5 * p)
            _add_loss(loss_map, lb, vx, vy, 0.5 * p)

    vias_out: List[ViaCurrent] = []
    for vi, (vx, vy, _size, drill, va, vz) in enumerate(net_vias):
        area_mm2 = math.pi * (drill + cfg.plating) * cfg.plating if drill > 0.0 else 0.0
        cur = via_i_max[vi]
        dens = cur / area_mm2 if area_mm2 > 0.0 else 0.0
        vias_out.append(ViaCurrent(
            x=vx, y=vy, drill=drill, layers=(va, vz),
            current=cur, density=dens, loss=via_p_sum[vi],
        ))

    zone_out: Dict[Tuple[int, float, float], float] = {}
    for key in set(zone_jx2.keys()) | set(zone_jy2.keys()):
        li, k = key
        jx2 = zone_jx2.get(key, 0.0)
        jy2 = zone_jy2.get(key, 0.0)
        plane = planes[li]
        assert plane is not None
        cx, cy = plane.middle(k)
        spot = (li, round(cx, 6), round(cy, 6))
        zone_out[spot] = max(zone_out.get(spot, 0.0), math.sqrt(jx2 + jy2))

    # 12. Voltage drop (from mean currents if given, else from the only mode).
    drop: Dict[str, float] = {}
    drop_volts: Optional[Dict[int, float]] = None
    drop_cur: Optional[Mapping[str, float]] = None
    if mean is not None:
        drop_volts, _ = solve_vector(mean)
        drop_cur = mean
    elif len(modes) == 1:
        drop_volts = last_mode_volts
        drop_cur = last_mode_cur
    if drop_volts is not None and drop_cur:
        for idx in range(len(island_roots)):
            pins_here = [p for p in island_pins[idx] if p in drop_cur]
            if not pins_here:
                continue
            ref_pin = max(pins_here, key=lambda p: drop_cur[p])
            ref_v = drop_volts.get(pin_canon[ref_pin], 0.0)
            for p in island_pins[idx]:
                cn = pin_canon[p]
                if cn in drop_volts:
                    drop[p] = drop_volts[cn] - ref_v

    # 13. Pin-to-pin resistance helper reusing the solvers.
    def resistance(a: str, b: str) -> float:
        if a not in pin_canon:
            raise ValueError("Pin %s is not on net %s" % (a, net))
        if b not in pin_canon:
            raise ValueError("Pin %s is not on net %s" % (b, net))
        ca, cb = pin_canon[a], pin_canon[b]
        if ca == cb:
            return 0.0
        ia, ib = island_of[ca], island_of[cb]
        if ia != ib:
            raise CopperError(
                "Net %s is open between %s and %s." % (net, a, b),
                kind="open",
                islands=island_pins,
            )
        vmap = solve_island(ia, {ca: 1.0, cb: -1.0})
        return vmap[ca] - vmap[cb]

    bal_node = max_node_res / i_ref_global if i_ref_global > 0.0 else 0.0
    bal_power = (total_p_in - total_loss) / total_p_in if total_p_in > 0.0 else 0.0
    return NetCurrents(
        net=net,
        layers=layers,
        loss=total_loss,
        loss_map=loss_map,
        tracks=tracks_out,
        vias=vias_out,
        zone=zone_out,
        drop=drop,
        balance=Balance(node=bal_node, power=bal_power),
        notes=notes,
        joined=joined,
        _resist=resistance,
    )
