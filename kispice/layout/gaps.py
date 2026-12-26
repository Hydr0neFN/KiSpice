"""Find places where a track crosses a gap in its reference plane."""

from __future__ import annotations

import heapq
import math
import threading
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from kispice.kicad.board import Board, natural_key
from kispice.thermal.plane import Plane
from kispice.thermal.raster import Raster
from kispice.thermal.solve import Cancelled

Point = Tuple[float, float]
Seg = Tuple[float, float, float, float, float]  # ax, ay, bx, by, length

CELL = 0.5         # mm, raster cell size
SUB_N = 8          # sub-cells per cell side
MAX_CELL = 2.0     # mm, largest raster cell size
MAX_CELLS = 250000
COARSE_STEP = 1.0  # mm, step for plane-layer selection
SAMPLE_STEP = 0.1  # mm, step along each track segment
JOIN_TOL = 0.01    # mm, distance for joining ends and T joints
MAX_PATH = 400.0   # mm, longest detour path search
MIN_END = 1.0      # mm, shortest "end" crossing to report
VIA_MARGIN = 0.6   # mm, extra clearance around size/2 of own via
NEAR_LAYER_SHARE = 0.1  # fraction of track length to note a skipped nearer layer

_OPEN = 0
_COVERED = 1
_NEUTRAL = 2


@dataclass(frozen=True)
class Crossing:
    """One place where a track runs without its reference plane below it."""

    kind: str            # "gap" or "end"
    net: str
    layer: str
    plane: str
    plane_nets: Tuple[str, ...]
    x: float
    y: float
    length: float
    detour: Optional[float]
    height: float
    path: Tuple[Tuple[float, float], ...]


@dataclass
class GapReport:
    """Result of find_gaps() for a board."""

    crossings: List[Crossing]
    planes: Dict[str, str]
    bare: List[str]
    notes: List[str]


def _check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _pts(flat: Sequence[float]) -> List[Point]:
    return list(zip(flat[::2], flat[1::2]))


def _layer_height(stackup: Mapping[str, Sequence[float]], a: int, b: int) -> float:
    lo, hi = (a, b) if a < b else (b, a)
    gaps = stackup["gaps"]
    copper = stackup["copper"]
    return sum(gaps[lo:hi]) + sum(copper[lo + 1 : hi])


def _closest_t(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> Tuple[float, float]:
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


def _point_in_poly(poly: Sequence[Point], x: float, y: float) -> bool:
    inside = False
    px, py = poly[-1]
    for qx, qy in poly:
        if (qy > y) != (py > y) and x < px + (qx - px) * (y - py) / (qy - py):
            inside = not inside
        px, py = qx, qy
    return inside


def _point_in_pad(pad: Mapping[str, object], x: float, y: float, tol: float = 1e-3) -> bool:
    rot = math.radians(float(pad["rot"]))  # type: ignore[arg-type]
    cos = math.cos(rot)
    sin = math.sin(rot)
    off = pad.get("off") or (0.0, 0.0)
    ox, oy = float(off[0]), float(off[1])  # type: ignore[index]
    px, py = float(pad["x"]), float(pad["y"])  # type: ignore[arg-type]
    u = (x - px) * cos - (y - py) * sin - ox
    v = (x - px) * sin + (y - py) * cos - oy
    w = float(pad["w"])  # type: ignore[arg-type]
    h = float(pad["h"])  # type: ignore[arg-type]
    shape = pad["shape"]
    if shape in ("circle", "oval"):
        r = min(w, h) * 0.5
        if r <= 0.0:
            return False
        if w >= h:
            ax, ay, bx, by = -(w * 0.5 - r), 0.0, w * 0.5 - r, 0.0
        else:
            ax, ay, bx, by = 0.0, -(h * 0.5 - r), 0.0, h * 0.5 - r
        return _closest_t(ax, ay, bx, by, u, v)[1] <= r + tol
    if abs(u) <= w * 0.5 + tol and abs(v) <= h * 0.5 + tol:
        return True
    prims = pad.get("prims")
    if prims:
        for width, fill, flat in prims:  # type: ignore[union-attr]
            pp = [(pu - ox, pv - oy) for pu, pv in _pts(flat)]
            if fill and len(pp) >= 3 and _point_in_poly(pp, u, v):
                return True
            if width > 0.0 and len(pp) >= 2:
                hr = float(width) * 0.5 + tol
                for p0, p1 in zip(pp, pp[1:]):
                    if _closest_t(p0[0], p0[1], p1[0], p1[1], u, v)[1] <= hr:
                        return True
    return False


def _pad_bbox(pad: Mapping[str, object]) -> Tuple[float, float, float, float]:
    rot = math.radians(float(pad["rot"]))  # type: ignore[arg-type]
    cos = math.cos(rot)
    sin = math.sin(rot)
    off = pad.get("off") or (0.0, 0.0)
    ox, oy = float(off[0]), float(off[1])  # type: ignore[index]
    px, py = float(pad["x"]), float(pad["y"])  # type: ignore[arg-type]
    w = float(pad["w"])  # type: ignore[arg-type]
    h = float(pad["h"])  # type: ignore[arg-type]
    xs: List[float] = []
    ys: List[float] = []
    for u, v in ((-w * 0.5, -h * 0.5), (w * 0.5, -h * 0.5), (w * 0.5, h * 0.5), (-w * 0.5, h * 0.5)):
        xs.append(px + (u + ox) * cos + (v + oy) * sin)
        ys.append(py - (u + ox) * sin + (v + oy) * cos)
    for _width, _fill, flat in pad.get("prims", ()):  # type: ignore[union-attr]
        for pu, pv in _pts(flat):
            xs.append(px + pu * cos + pv * sin)
            ys.append(py - pu * sin + pv * cos)
    return min(xs), min(ys), max(xs), max(ys)


def _build_raster(polys: Sequence[Sequence[Point]]) -> Tuple[Raster, float, bool]:
    min_x = min(x for poly in polys for x, _y in poly)
    min_y = min(y for poly in polys for _x, y in poly)
    max_x = max(x for poly in polys for x, _y in poly)
    max_y = max(y for poly in polys for _x, y in poly)
    cell = CELL
    while True:
        x0 = math.floor((min_x - cell) / cell) * cell
        y0 = math.floor((min_y - cell) / cell) * cell
        x1 = math.ceil((max_x + cell) / cell) * cell
        y1 = math.ceil((max_y + cell) / cell) * cell
        nx = max(1, math.ceil((x1 - x0) / cell - 1e-6))
        ny = max(1, math.ceil((y1 - y0) / cell - 1e-6))
        if nx * ny <= MAX_CELLS or cell >= MAX_CELL:
            break
        cell = min(MAX_CELL, cell * 2.0)
    ras = Raster(x0, y0, nx, ny, cell, SUB_N)
    # Fill one polygon at a time so overlapping islands do not XOR into holes.
    for poly in polys:
        if len(poly) >= 3:
            ras.edges([poly])
    return ras, cell, cell > CELL


def _raster_has(ras: Raster, x: float, y: float) -> bool:
    sc = int((x - ras.x0) // ras.d)
    sr = int((y - ras.y0) // ras.d)
    return 0 <= sc < ras.w and 0 <= sr < ras.h and bool(ras.rows[sr][sc])


def _plane_net_at(
    rasters: Sequence[Tuple[int, str, Raster]],
    x: float,
    y: float,
    prefer: int = -1,
) -> Optional[int]:
    if 0 <= prefer < len(rasters) and _raster_has(rasters[prefer][2], x, y):
        return prefer
    for idx, (_nid, _name, ras) in enumerate(rasters):
        if idx == prefer:
            continue
        if _raster_has(ras, x, y):
            return idx
    return None


def _make_neutral(
    pads: Sequence[Mapping[str, object]],
    pad_layers: Sequence[Sequence[int]],
    vias: Sequence[Sequence[object]],
    via_layers: Sequence[Tuple[int, int]],
    net_id: int,
    track_idx: int,
    plane_idx: int,
) -> Optional[Callable[[float, float], bool]]:
    grid_size = 4.0
    pad_grid: Dict[Tuple[int, int], List[Mapping[str, object]]] = {}
    via_grid: Dict[Tuple[int, int], List[Tuple[float, float, float]]] = {}
    for pad, layers in zip(pads, pad_layers):
        if pad["net"] != net_id or track_idx not in layers:
            continue
        bx0, by0, bx1, by1 = _pad_bbox(pad)
        for gx in range(int(math.floor(bx0 / grid_size)), int(math.floor(bx1 / grid_size)) + 1):
            for gy in range(int(math.floor(by0 / grid_size)), int(math.floor(by1 / grid_size)) + 1):
                pad_grid.setdefault((gx, gy), []).append(pad)
    for via, (vlo, vhi) in zip(vias, via_layers):
        if via[0] != net_id:
            continue
        if not (vlo <= track_idx <= vhi or vlo <= plane_idx <= vhi):
            continue
        vx, vy, size = float(via[1]), float(via[2]), float(via[3])  # type: ignore[arg-type]
        r = size * 0.5 + VIA_MARGIN
        r2 = r * r
        for gx in range(int(math.floor((vx - r) / grid_size)), int(math.floor((vx + r) / grid_size)) + 1):
            for gy in range(int(math.floor((vy - r) / grid_size)), int(math.floor((vy + r) / grid_size)) + 1):
                via_grid.setdefault((gx, gy), []).append((vx, vy, r2))
    if not pad_grid and not via_grid:
        return None

    def is_neutral(x: float, y: float) -> bool:
        key = (int(math.floor(x / grid_size)), int(math.floor(y / grid_size)))
        vs = via_grid.get(key)
        if vs:
            for vx, vy, r2 in vs:
                dx = x - vx
                dy = y - vy
                if dx * dx + dy * dy <= r2:
                    return True
        ps = pad_grid.get(key)
        if ps:
            for pad in ps:
                if _point_in_pad(pad, x, y):
                    return True
        return False

    return is_neutral


def _covered_length(segs: Sequence[Seg], rasters: Sequence[Tuple[int, str, Raster]]) -> float:
    covered = 0.0
    for ax, ay, bx, by, length in segs:
        m = max(1, math.ceil(length / COARSE_STEP))
        dx = (bx - ax) / m
        dy = (by - ay) / m
        weight = length / m
        for k in range(m):
            t = k + 0.5
            x = ax + dx * t
            y = ay + dy * t
            if _plane_net_at(rasters, x, y) is not None:
                covered += weight
    return covered


class _SampleGraph:
    """Samples along the segments of one (net, layer) joined at ends and T joints."""

    def __init__(self) -> None:
        self.xs: List[float] = []
        self.ys: List[float] = []
        self.state: List[int] = []
        self.cov_net: List[int] = []
        self.adj: List[List[Tuple[int, float]]] = []

    def add_node(self, x: float, y: float, state: int, cov_net: int) -> int:
        nid = len(self.xs)
        self.xs.append(x)
        self.ys.append(y)
        self.state.append(state)
        self.cov_net.append(cov_net)
        self.adj.append([])
        return nid

    def add_edge(self, a: int, b: int, dist: float) -> None:
        if a == b:
            return
        self.adj[a].append((b, dist))
        self.adj[b].append((a, dist))


def _build_graph(
    segs: Sequence[Seg],
    rasters: Sequence[Tuple[int, str, Raster]],
    is_neutral: Optional[Callable[[float, float], bool]],
    cancel: Optional[threading.Event],
) -> _SampleGraph:
    g = _SampleGraph()
    n_seg = len(segs)

    # Spatial grid over segments to detect T joints in O(1) expected time.
    sgrid_size = 2.0
    sgrid: Dict[Tuple[int, int], List[int]] = {}
    for i, (ax, ay, bx, by, _length) in enumerate(segs):
        x0 = min(ax, bx) - JOIN_TOL
        x1 = max(ax, bx) + JOIN_TOL
        y0 = min(ay, by) - JOIN_TOL
        y1 = max(ay, by) + JOIN_TOL
        for gx in range(int(math.floor(x0 / sgrid_size)), int(math.floor(x1 / sgrid_size)) + 1):
            for gy in range(int(math.floor(y0 / sgrid_size)), int(math.floor(y1 / sgrid_size)) + 1):
                sgrid.setdefault((gx, gy), []).append(i)

    extra_ts: Dict[int, Dict[float, List[Tuple[int, int]]]] = {}
    t_joins: List[Tuple[int, int, int, float, float]] = []  # seg_a, end_idx, seg_b, t_b, dist
    for i, (ax, ay, bx, by, _length) in enumerate(segs):
        if i % 256 == 0:
            _check_cancel(cancel)
        for end_idx, (px, py) in ((0, (ax, ay)), (1, (bx, by))):
            key = (int(math.floor(px / sgrid_size)), int(math.floor(py / sgrid_size)))
            for j in sgrid.get(key, ()):
                if j == i:
                    continue
                cx, cy, dx, dy, _lj = segs[j]
                t, dist = _closest_t(cx, cy, dx, dy, px, py)
                if dist < JOIN_TOL and 1e-6 < t < 1.0 - 1e-6:
                    t_key = round(t, 6)
                    extra_ts.setdefault(j, {}).setdefault(t_key, []).append((i, end_idx))
                    t_joins.append((i, end_idx, j, t_key, dist))

    # Sample every segment at <= SAMPLE_STEP plus any T-joint split points.
    end_nodes: List[List[int]] = [[0, 0] for _ in range(n_seg)]
    split_nodes: Dict[Tuple[int, float], int] = {}
    for i, (ax, ay, bx, by, length) in enumerate(segs):
        if i % 256 == 0:
            _check_cancel(cancel)
        steps = max(1, math.ceil(length / SAMPLE_STEP))
        ts = {k / steps for k in range(steps + 1)}
        extras = extra_ts.get(i)
        if extras:
            ts.update(extras.keys())
        sorted_ts = sorted(ts)
        prev = -1
        dx = bx - ax
        dy = by - ay
        first_node = -1
        last_node = -1
        for k, t in enumerate(sorted_ts):
            x = ax + dx * t
            y = ay + dy * t
            if is_neutral is not None and is_neutral(x, y):
                state, cov = _NEUTRAL, -1
            else:
                pref = g.cov_net[prev] if prev >= 0 and g.state[prev] == _COVERED else -1
                cov_idx = _plane_net_at(rasters, x, y, pref)
                if cov_idx is not None:
                    state, cov = _COVERED, cov_idx
                else:
                    state, cov = _OPEN, -1
            nid = g.add_node(x, y, state, cov)
            if k == 0:
                first_node = nid
            last_node = nid
            if prev >= 0:
                g.add_edge(prev, nid, math.hypot(x - g.xs[prev], y - g.ys[prev]))
            prev = nid
            if extras:
                rt = round(t, 6)
                if rt in extras:
                    split_nodes[(i, rt)] = nid
        end_nodes[i][0] = first_node
        end_nodes[i][1] = last_node

    def align_cov(u: int, v: int) -> None:
        if g.state[u] == _COVERED and g.state[v] == _COVERED and g.cov_net[u] != g.cov_net[v]:
            nu, nv = g.cov_net[u], g.cov_net[v]
            if _raster_has(rasters[nv][2], g.xs[u], g.ys[u]):
                g.cov_net[u] = nv
            elif _raster_has(rasters[nu][2], g.xs[v], g.ys[v]):
                g.cov_net[v] = nu

    # Join endpoints closer than JOIN_TOL.
    egrid_size = JOIN_TOL * 2.0
    egrid: Dict[Tuple[int, int], List[int]] = {}
    tol2 = JOIN_TOL * JOIN_TOL
    for i in range(n_seg):
        for end_idx in (0, 1):
            u = end_nodes[i][end_idx]
            ux, uy = g.xs[u], g.ys[u]
            gx = int(math.floor(ux / egrid_size))
            gy = int(math.floor(uy / egrid_size))
            for nx in (gx - 1, gx, gx + 1):
                for ny in (gy - 1, gy, gy + 1):
                    for v in egrid.get((nx, ny), ()):
                        dx = ux - g.xs[v]
                        dy = uy - g.ys[v]
                        if dx * dx + dy * dy < tol2:
                            align_cov(u, v)
                            g.add_edge(u, v, math.sqrt(dx * dx + dy * dy))
            egrid.setdefault((gx, gy), []).append(u)

    # Join T-joint endpoints to the exact split sample on the host segment.
    for seg_a, end_idx, seg_b, t_key, dist in t_joins:
        u = end_nodes[seg_a][end_idx]
        v = split_nodes.get((seg_b, t_key))
        if v is not None:
            align_cov(u, v)
            g.add_edge(u, v, dist)

    return g


def _dijkstra_in_comp(
    g: _SampleGraph,
    start: int,
    comp: Set[int],
) -> Tuple[Dict[int, float], Dict[int, int]]:
    dist: Dict[int, float] = {start: 0.0}
    prev: Dict[int, int] = {}
    heap: List[Tuple[float, int]] = [(0.0, start)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist.get(u, math.inf):
            continue
        if u != start and u not in comp:
            continue
        for v, w in g.adj[u]:
            if v not in comp and g.state[v] != _COVERED:
                continue
            nd = d + w
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                prev[v] = u
                heapq.heappush(heap, (nd, v))
    return dist, prev


def _path_midpoint(g: _SampleGraph, prev: Mapping[int, int], start: int, end: int, total: float) -> Point:
    nodes: List[int] = [end]
    cur = end
    while cur != start:
        cur = prev[cur]
        nodes.append(cur)
    nodes.reverse()
    half = total * 0.5
    acc = 0.0
    for a, b in zip(nodes, nodes[1:]):
        step = math.hypot(g.xs[b] - g.xs[a], g.ys[b] - g.ys[a])
        if acc + step >= half and step > 0.0:
            frac = (half - acc) / step
            return (g.xs[a] + (g.xs[b] - g.xs[a]) * frac, g.ys[a] + (g.ys[b] - g.ys[a]) * frac)
        acc += step
    mid = nodes[len(nodes) // 2]
    return (g.xs[mid], g.ys[mid])


def _line_in_copper(plane: Plane, p0: Point, p1: Point) -> bool:
    ras = plane.ras
    d = ras.d
    step = d * 0.5
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    length = math.hypot(dx, dy)
    if length <= step:
        return True
    steps = math.ceil(length / step)
    inv = 1.0 / steps
    x0_ras, y0_ras = ras.x0, ras.y0
    w, h = ras.w, ras.h
    sample = plane.sample
    for k in range(1, steps):
        t = k * inv
        sc = int((p0[0] + dx * t - x0_ras) // d)
        sr = int((p0[1] + dy * t - y0_ras) // d)
        if sc < 0 or sc >= w or sr < 0 or sr >= h or sample(sr, sc) is None:
            return False
    return True


def _pull_string(plane: Plane, pts: List[Point]) -> List[Point]:
    if len(pts) <= 2:
        return pts
    if _line_in_copper(plane, pts[0], pts[-1]):
        return [pts[0], pts[-1]]
    out = [pts[0]]
    for j in range(1, len(pts) - 1):
        if not _line_in_copper(plane, out[-1], pts[j + 1]):
            out.append(pts[j])
    out.append(pts[-1])
    return out


def _make_plane_neighbors(plane: Plane) -> Callable[[int], List[Tuple[int, float]]]:
    cells = plane.cells
    nx = plane.ras.nx
    links = plane.links
    near = plane.near
    cell = plane.ras.cell
    cell_diag = cell * math.sqrt(2.0)
    ortho_cache: Dict[int, List[int]] = {}

    def ortho(u: int) -> List[int]:
        got = ortho_cache.get(u)
        if got is not None:
            return got
        out: List[int] = []
        for idx in near.get(u, ()):
            a, b, _w = links[idx]
            out.append(b if a == u else a)
        ortho_cache[u] = out
        return out

    def neighbors(u: int) -> List[Tuple[int, float]]:
        uk = u % cells
        uc = uk % nx
        ur = uk // nx
        res: List[Tuple[int, float]] = []
        left: List[int] = []
        right: List[int] = []
        down: List[int] = []
        up: List[int] = []
        for v in ortho(u):
            res.append((v, cell))
            vk = v % cells
            vc = vk % nx
            vr = vk // nx
            if vr == ur:
                if vc == uc - 1:
                    left.append(v)
                elif vc == uc + 1:
                    right.append(v)
            elif vc == uc:
                if vr == ur - 1:
                    down.append(v)
                elif vr == ur + 1:
                    up.append(v)
        # Diagonal move only when both intermediate cells are linked to both ends.
        for side_h, side_v, dc, dr in (
            (left, down, -1, -1),
            (right, down, 1, -1),
            (left, up, -1, 1),
            (right, up, 1, 1),
        ):
            if not side_h or not side_v:
                continue
            target_col = uc + dc
            target_row = ur + dr
            for a in side_h:
                ao = ortho(a)
                for b in side_v:
                    bo = ortho(b)
                    for m in ao:
                        mk = m % cells
                        if mk % nx == target_col and mk // nx == target_row and m in bo:
                            res.append((m, cell_diag))
        return res

    return neighbors


def _detour_on_plane(
    plane: Plane,
    p1: Point,
    p2: Point,
    cancel: Optional[threading.Event],
) -> Tuple[Optional[float], Tuple[Point, ...], bool]:
    """Return (detour_mm, path, hit_limit)."""
    start = plane.node(p1[0], p1[1])
    goal = plane.node(p2[0], p2[1])
    if start is None or goal is None:
        return None, (), False
    straight = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    if start == goal:
        return 0.0, (p1, p2), False
    if not plane.joined((start,), (goal,)):
        return None, (), False

    middle = plane.middle
    gx_m, gy_m = middle(goal)
    neighbors = _make_plane_neighbors(plane)

    sx_m, sy_m = middle(start)
    dist: Dict[int, float] = {start: 0.0}
    prev: Dict[int, int] = {}
    heap: List[Tuple[float, float, int]] = [(math.hypot(gx_m - sx_m, gy_m - sy_m), 0.0, start)]
    popped = 0
    found = False
    while heap:
        _f, g_u, u = heapq.heappop(heap)
        if g_u > dist.get(u, math.inf):
            continue
        if u == goal:
            found = True
            break
        popped += 1
        if popped % 4096 == 0:
            _check_cancel(cancel)
        for v, w in neighbors(u):
            g_v = g_u + w
            if g_v > MAX_PATH or g_v >= dist.get(v, math.inf):
                continue
            dist[v] = g_v
            prev[v] = u
            vx_m, vy_m = middle(v)
            heapq.heappush(heap, (g_v + math.hypot(gx_m - vx_m, gy_m - vy_m), g_v, v))

    if not found:
        return None, (), True

    nodes: List[int] = [goal]
    cur = goal
    while cur != start:
        cur = prev[cur]
        nodes.append(cur)
    nodes.reverse()
    pts: List[Point] = [p1] + [middle(n) for n in nodes] + [p2]
    pulled = _pull_string(plane, pts)
    pulled_len = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pulled, pulled[1:]))
    return max(0.0, pulled_len - straight), tuple(pulled), False


def _detour_multi_target(
    plane: Plane,
    start: int,
    targets: Sequence[int],
    points: Mapping[int, Point],
    cancel: Optional[threading.Event],
) -> Tuple[int, Optional[float], Tuple[Point, ...], bool]:
    """Search from start to all targets on one connected plane piece.

    Returns (best_target, detour_mm, path, hit_limit).
    If any target is beyond MAX_PATH, returns it with detour_mm=None and hit_limit=True.
    """
    neighbors = _make_plane_neighbors(plane)
    remaining: Set[int] = set(targets)
    dist: Dict[int, float] = {start: 0.0}
    prev: Dict[int, int] = {}
    heap: List[Tuple[float, int]] = [(0.0, start)]
    popped = 0
    while heap:
        g_u, u = heapq.heappop(heap)
        if g_u > dist.get(u, math.inf):
            continue
        if u in remaining:
            remaining.remove(u)
            if not remaining:
                break
        popped += 1
        if popped % 4096 == 0:
            _check_cancel(cancel)
        for v, w in neighbors(u):
            g_v = g_u + w
            if g_v > MAX_PATH or g_v >= dist.get(v, math.inf):
                continue
            dist[v] = g_v
            prev[v] = u
            heapq.heappush(heap, (g_v, v))

    if remaining:
        return min(remaining), None, (), True

    middle = plane.middle
    p1 = points[start]
    msx, msy = middle(start)
    end_s = math.hypot(p1[0] - msx, p1[1] - msy)
    # Upper bound on pulled-string detour by triangle inequality.
    ranked: List[Tuple[float, int, float]] = []
    for t in targets:
        p2 = points[t]
        mtx, mty = middle(t)
        straight = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
        upper = end_s + dist[t] + math.hypot(p2[0] - mtx, p2[1] - mty) - straight
        ranked.append((upper, t, straight))
    ranked.sort(key=lambda item: (-item[0], item[1]))

    best_t = ranked[0][1]
    best_detour = -1.0
    best_path: Tuple[Point, ...] = ()
    for upper, t, straight in ranked:
        if upper + 1e-9 <= best_detour:
            break
        nodes: List[int] = [t]
        cur = t
        while cur != start:
            cur = prev[cur]
            nodes.append(cur)
        nodes.reverse()
        pts: List[Point] = [p1] + [middle(n) for n in nodes] + [points[t]]
        pulled = _pull_string(plane, pts)
        pulled_len = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pulled, pulled[1:]))
        detour = max(0.0, pulled_len - straight)
        if detour > best_detour:
            best_detour = detour
            best_t = t
            best_path = tuple(pulled)

    return best_t, best_detour, best_path, False


def _sort_key(c: Crossing) -> Tuple[int, float, float, float]:
    if c.kind == "gap":
        if c.detour is None:
            return (0, -c.length, c.x, c.y)
        return (1, -c.detour, c.x, c.y)
    return (2, -c.length, c.x, c.y)


def _farthest_pair_filtered(
    graph: _SampleGraph,
    comp: Set[int],
    nodes: Sequence[int],
    same_group: Callable[[int, int], bool],
) -> Optional[Tuple[int, int, float, Dict[int, int]]]:
    """Find a far-apart pair in nodes belonging to different groups in two graph searches."""
    if not nodes:
        return None
    c0 = nodes[0]
    dist0, _prev0 = _dijkstra_in_comp(graph, c0, comp)
    other = [c for c in nodes if not same_group(c0, c) and c in dist0]
    if not other:
        return None
    c2 = max(other, key=lambda c: dist0[c])
    dist2, prev2 = _dijkstra_in_comp(graph, c2, comp)
    back = [c for c in nodes if not same_group(c2, c) and c in dist2]
    if not back:
        return None
    c1 = max(back, key=lambda c: dist2[c])
    return c2, c1, dist2[c1], prev2


def find_gaps(
    board: Board,
    nets: Optional[Iterable[str]] = None,
    least: float = 2.0,
    cancel: Optional[threading.Event] = None,
) -> GapReport:
    """List places where tracks cross a gap in or leave their nearest reference plane.

    A nearer layer with less than 10 % copper under the track is no reference, and no note names it.
    A split of 0.1 mm or less inside one net can still be missed.
    """
    _check_cancel(cancel)
    notes: List[str] = []
    if not board.stackup.get("read", True):
        notes.append("Layer heights are assumed from the board thickness because the file has no stackup.")
    if board.unfilled > 0:
        notes.append("%d zones are not filled in the board file. Fill all zones in KiCad (B) and save." % board.unfilled)
    if board.zones_cut:
        notes.append("The board has too many zone points. Some filled copper was skipped.")

    wanted: Optional[Set[str]] = set(nets) if nets is not None else None
    stack_id = {name: i for i, name in enumerate(board.stack)}

    # 1. Track segments grouped by (net_id, layer).
    track_segs: Dict[Tuple[int, str], List[Seg]] = {}
    for layer, net_id, _width, ax, ay, bx, by in board.tracks:
        if net_id < 0 or layer not in stack_id:
            continue
        net_name = board.nets[net_id]
        if wanted is not None and net_name not in wanted:
            continue
        length = math.hypot(bx - ax, by - ay)
        if length > 1e-9:
            track_segs.setdefault((net_id, layer), []).append((ax, ay, bx, by, length))
    for layer, net_id, _width, flat in board.arcs:
        if net_id < 0 or layer not in stack_id:
            continue
        net_name = board.nets[net_id]
        if wanted is not None and net_name not in wanted:
            continue
        pts = _pts(flat)
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            length = math.hypot(bx - ax, by - ay)
            if length > 1e-9:
                track_segs.setdefault((net_id, layer), []).append((ax, ay, bx, by, length))

    if not track_segs:
        return GapReport([], {}, [], notes)

    # 2. Filled zone polygons grouped by layer -> net_id -> polygons.
    zone_polys: Dict[str, Dict[int, List[List[Point]]]] = {}
    for layer, net_id, flat in board.zones:
        if net_id < 0 or layer not in stack_id:
            continue
        pts = _pts(flat)
        if len(pts) >= 3:
            zone_polys.setdefault(layer, {}).setdefault(net_id, []).append(pts)

    # Build rasters lazily per (layer, net_id); build Plane only when a detour is needed.
    raster_cache: Dict[Tuple[str, int], Raster] = {}
    plane_cache: Dict[Tuple[str, int], Plane] = {}
    enlarged_notes: Set[Tuple[str, int]] = set()

    def get_rasters_for(plane_layer: str, skip_net: int) -> List[Tuple[int, str, Raster]]:
        by_net = zone_polys.get(plane_layer)
        if not by_net:
            return []
        out: List[Tuple[int, str, Raster]] = []
        for nid in sorted(by_net, key=lambda n: board.nets[n]):
            if nid == skip_net:
                continue
            key = (plane_layer, nid)
            ras = raster_cache.get(key)
            if ras is None:
                _check_cancel(cancel)
                ras, cell, enlarged = _build_raster(by_net[nid])
                raster_cache[key] = ras
                if enlarged and key not in enlarged_notes:
                    enlarged_notes.add(key)
                    notes.append("Zone %s on %s is very large: cells of %.2g mm." % (board.nets[nid], plane_layer, cell))
            out.append((nid, board.nets[nid], ras))
        return out

    def get_plane(plane_layer: str, nid: int, ras: Raster) -> Plane:
        key = (plane_layer, nid)
        plane = plane_cache.get(key)
        if plane is None:
            _check_cancel(cancel)
            plane = Plane(ras)
            plane_cache[key] = plane
        return plane

    # 3. Choose the nearest plane layer for each (net_id, layer).
    planes_map: Dict[str, str] = {}
    bare: List[str] = []
    crossings: List[Crossing] = []
    small_count = 0
    long_detour_notes: Set[Tuple[str, str]] = set()
    skipped_groups: Dict[Tuple[str, str, str], Set[str]] = {}
    bare_groups: Dict[Tuple[str, str], List[Tuple[str, int]]] = {}

    for (net_id, layer), segs in sorted(track_segs.items(), key=lambda kv: (board.nets[kv[0][0]], kv[0][1])):
        _check_cancel(cancel)
        net_name = board.nets[net_id]
        label = "%s on %s" % (net_name, layer)
        total_len = sum(s[4] for s in segs)
        track_idx = stack_id[layer]

        # Candidate plane layers ordered by vertical distance to the track layer.
        cands = sorted(
            (
                (_layer_height(board.stackup, track_idx, stack_id[p_layer]), stack_id[p_layer], p_layer)
                for p_layer in zone_polys
                if p_layer != layer
            ),
            key=lambda t: (t[0], t[1]),
        )
        skipped: List[Tuple[str, float]] = []
        chosen: Optional[Tuple[float, int, str, List[Tuple[int, str, Raster]]]] = None
        for height, p_idx, p_layer in cands:
            rasters = get_rasters_for(p_layer, net_id)
            if not rasters:
                continue
            share = _covered_length(segs, rasters) / total_len if total_len > 0.0 else 0.0
            if share >= 0.5:
                chosen = (height, p_idx, p_layer, rasters)
                break
            if share >= NEAR_LAYER_SHARE:
                skipped.append((p_layer, share))

        if chosen is None:
            bare.append(label)
            for nearer_layer, share in skipped:
                bare_groups.setdefault((layer, nearer_layer), []).append((net_name, min(49, round(share * 100.0))))
            continue

        height, plane_idx, plane_layer, rasters = chosen
        planes_map[label] = plane_layer
        for nearer_layer, _share in skipped:
            skipped_groups.setdefault((layer, nearer_layer, plane_layer), set()).add(net_name)

        # 4 & 5. Fine sample graph and connected open components (walking through neutral samples).
        is_neutral = _make_neutral(board.pads, board.pad_layers, board.vias, board.via_layers, net_id, track_idx, plane_idx)
        graph = _build_graph(segs, rasters, is_neutral, cancel)
        n_nodes = len(graph.xs)
        visited = bytearray(n_nodes)

        for start in range(n_nodes):
            if visited[start] or graph.state[start] != _OPEN:
                continue
            _check_cancel(cancel)
            comp: Set[int] = {start}
            visited[start] = 1
            stack = [start]
            covered_nbrs: Set[int] = set()
            while stack:
                u = stack.pop()
                for v, _w in graph.adj[u]:
                    st = graph.state[v]
                    if st == _OPEN or st == _NEUTRAL:
                        if not visited[v]:
                            visited[v] = 1
                            comp.add(v)
                            stack.append(v)
                    elif st == _COVERED:
                        covered_nbrs.add(v)

            if not covered_nbrs:
                continue

            if len(covered_nbrs) == 1:
                c = next(iter(covered_nbrs))
                # Sum unique edges touching at least one open sample (excluding neutral-only pieces).
                length = 0.0
                for u in comp:
                    if graph.state[u] != _OPEN:
                        continue
                    for v, w in graph.adj[u]:
                        if v in comp:
                            if graph.state[v] != _OPEN or u < v:
                                length += w
                        elif v == c:
                            length += w
                if length <= MIN_END:
                    continue
                dist, prev = _dijkstra_in_comp(graph, c, comp)
                far = max(comp, key=lambda n: dist.get(n, -1.0))
                far_len = dist.get(far, 0.0)
                mx, my = _path_midpoint(graph, prev, c, far, far_len) if far != c and far in prev else (graph.xs[far], graph.ys[far])
                pnet_name = rasters[graph.cov_net[c]][1]
                crossings.append(
                    Crossing(
                        kind="end",
                        net=net_name,
                        layer=layer,
                        plane=plane_layer,
                        plane_nets=(pnet_name,),
                        x=round(mx, 3),
                        y=round(my, 3),
                        length=round(length, 3),
                        detour=None,
                        height=height,
                        path=(),
                    )
                )
                continue

            cov_list = sorted(covered_nbrs)
            detour: Optional[float] = None
            path: Tuple[Point, ...] = ()
            hit_limit = False
            best_len = -1.0
            best_prev: Dict[int, int] = {}
            c1 = cov_list[0]
            c2 = cov_list[1]

            if len(cov_list) == 2:
                dist, best_prev = _dijkstra_in_comp(graph, c1, comp)
                best_len = dist.get(c2, -1.0)
                if best_len < 0.0:
                    continue
                net_idx_1 = graph.cov_net[c1]
                net_idx_2 = graph.cov_net[c2]
                nid_1, name_1, ras_1 = rasters[net_idx_1]
                name_2 = rasters[net_idx_2][1]
                plane_nets = (name_1,) if net_idx_1 == net_idx_2 else (name_1, name_2)
                if net_idx_1 == net_idx_2:
                    plane = get_plane(plane_layer, nid_1, ras_1)
                    p1 = (graph.xs[c1], graph.ys[c1])
                    p2 = (graph.xs[c2], graph.ys[c2])
                    detour, path, hit_limit = _detour_on_plane(plane, p1, p2, cancel)
                    if hit_limit and (plane_layer, name_1) not in long_detour_notes:
                        long_detour_notes.add((plane_layer, name_1))
                        notes.append("A detour on %s (%s) is longer than %g mm." % (plane_layer, name_1, MAX_PATH))
            else:
                # More than two covered neighbours: pick the pair with the largest detour
                # (different nets or disconnected pieces take priority with detour=None).
                cov_nets = {graph.cov_net[c] for c in cov_list}
                if len(cov_nets) > 1:
                    found = _farthest_pair_filtered(
                        graph, comp, cov_list, lambda a, b: graph.cov_net[a] == graph.cov_net[b]
                    )
                    if found is None:
                        continue
                    c1, c2, best_len, best_prev = found
                    name_1 = rasters[graph.cov_net[c1]][1]
                    name_2 = rasters[graph.cov_net[c2]][1]
                    plane_nets = (name_1, name_2)
                else:
                    net_idx_1 = graph.cov_net[c1]
                    nid_1, name_1, ras_1 = rasters[net_idx_1]
                    plane_nets = (name_1,)
                    plane = get_plane(plane_layer, nid_1, ras_1)
                    by_pnode: Dict[Optional[int], int] = {}
                    for c in cov_list:
                        pn = plane.node(graph.xs[c], graph.ys[c])
                        if pn not in by_pnode:
                            by_pnode[pn] = c
                    pnodes = list(by_pnode.keys())
                    if None in by_pnode:
                        none_c = by_pnode[None]
                        other_c = next(by_pnode[p] for p in pnodes if p is not None) if len(pnodes) > 1 else c2
                        c1, c2 = none_c, other_c
                        dist, best_prev = _dijkstra_in_comp(graph, c1, comp)
                        best_len = dist.get(c2, -1.0)
                    elif len(pnodes) == 1:
                        if least > 0.0:
                            small_count += 1
                            continue
                        dist, best_prev = _dijkstra_in_comp(graph, c1, comp)
                        best_len = dist.get(c2, -1.0)
                        detour = 0.0
                        path = ((graph.xs[c1], graph.ys[c1]), (graph.xs[c2], graph.ys[c2]))
                    else:
                        valid_pns = [p for p in pnodes if p is not None]
                        first_pn = valid_pns[0]
                        unjoined = [p for p in valid_pns[1:] if not plane.joined((first_pn,), (p,))]
                        if unjoined:
                            rep_nodes = [by_pnode[p] for p in valid_pns]
                            node_to_pn = {by_pnode[p]: p for p in valid_pns}
                            found = _farthest_pair_filtered(
                                graph,
                                comp,
                                rep_nodes,
                                lambda a, b: plane.joined((node_to_pn[a],), (node_to_pn[b],)),
                            )
                            if found is None:
                                continue
                            c1, c2, best_len, best_prev = found
                        else:
                            points = {p: (graph.xs[by_pnode[p]], graph.ys[by_pnode[p]]) for p in valid_pns}
                            # Two-pass multi-target search from first node, then from its farthest target.
                            best_p1, det1, path1, hit1 = _detour_multi_target(
                                plane, first_pn, valid_pns[1:], points, cancel
                            )
                            if hit1:
                                pa, pb, detour, path, hit_limit = first_pn, best_p1, None, (), True
                            else:
                                targets2 = [p for p in valid_pns if p != best_p1]
                                best_p2, det2, path2, hit2 = _detour_multi_target(
                                    plane, best_p1, targets2, points, cancel
                                )
                                if hit2:
                                    pa, pb, detour, path, hit_limit = best_p1, best_p2, None, (), True
                                elif det2 is not None and (det1 is None or det2 >= det1):
                                    pa, pb, detour, path = best_p1, best_p2, det2, path2
                                else:
                                    pa, pb, detour, path = first_pn, best_p1, det1, path1
                            if hit_limit and (plane_layer, name_1) not in long_detour_notes:
                                long_detour_notes.add((plane_layer, name_1))
                                notes.append("A detour on %s (%s) is longer than %g mm." % (plane_layer, name_1, MAX_PATH))
                            if detour is not None and detour < least:
                                small_count += 1
                                continue
                            c1 = by_pnode[pa]
                            c2 = by_pnode[pb]
                            dist, best_prev = _dijkstra_in_comp(graph, c1, comp)
                            best_len = dist.get(c2, -1.0)
                    if best_len < 0.0:
                        continue

            mx, my = _path_midpoint(graph, best_prev, c1, c2, best_len)

            # 7. Keep split planes and detours >= least.
            if detour is not None and detour < least:
                small_count += 1
                continue

            crossings.append(
                Crossing(
                    kind="gap",
                    net=net_name,
                    layer=layer,
                    plane=plane_layer,
                    plane_nets=plane_nets,
                    x=round(mx, 3),
                    y=round(my, 3),
                    length=round(best_len, 3),
                    detour=round(detour, 3) if detour is not None else None,
                    height=height,
                    path=tuple((round(px, 3), round(py, 3)) for px, py in path),
                )
            )

        # Direct split between two covered nets with no open or neutral sample between them.
        split_seen: Set[int] = set()
        for u in range(n_nodes):
            if graph.state[u] != _COVERED:
                continue
            nu = graph.cov_net[u]
            for v, w in graph.adj[u]:
                if v <= u or graph.state[v] != _COVERED:
                    continue
                nv = graph.cov_net[v]
                if nu == nv or u in split_seen or v in split_seen:
                    continue
                split_seen.add(u)
                split_seen.add(v)
                mx = (graph.xs[u] + graph.xs[v]) * 0.5
                my = (graph.ys[u] + graph.ys[v]) * 0.5
                crossings.append(
                    Crossing(
                        kind="gap",
                        net=net_name,
                        layer=layer,
                        plane=plane_layer,
                        plane_nets=(rasters[nu][1], rasters[nv][1]),
                        x=round(mx, 3),
                        y=round(my, 3),
                        length=round(w, 3),
                        detour=None,
                        height=height,
                        path=(),
                    )
                )

    for (track_layer, nearer_layer, used_layer) in sorted(skipped_groups):
        names = sorted(skipped_groups[(track_layer, nearer_layer, used_layer)], key=natural_key)
        if len(names) == 1:
            notes.append(
                "%s is nearer to %s but has copper below less than half of the track of %s. The list uses %s: look at the gaps of %s yourself."
                % (nearer_layer, track_layer, names[0], used_layer, nearer_layer)
            )
        else:
            shown = ", ".join(names[:5])
            if len(names) > 5:
                shown += " and %d more" % (len(names) - 5)
            notes.append(
                "%s is nearer to %s but has copper below less than half of the tracks of %s. The list uses %s: look at the gaps of %s yourself."
                % (nearer_layer, track_layer, shown, used_layer, nearer_layer)
            )

    for (track_layer, nearer_layer), tracks in sorted(bare_groups.items()):
        tracks.sort(key=lambda t: natural_key(t[0]))
        shown = ", ".join("%s (%d %%)" % t for t in tracks[:5])
        if len(tracks) > 5:
            shown += " and %d more" % (len(tracks) - 5)
        notes.append(
            "%s has copper below less than half of the %s of %s on %s. %s gaps are not listed."
            % (nearer_layer, "track" if len(tracks) == 1 else "tracks", shown, track_layer, "Its" if len(tracks) == 1 else "Their")
        )

    if small_count > 0:
        notes.append("%d %s with a detour below %g mm are not listed." % (small_count, "place" if small_count == 1 else "places", least))

    crossings.sort(key=_sort_key)
    return GapReport(crossings=crossings, planes=planes_map, bare=bare, notes=notes)
