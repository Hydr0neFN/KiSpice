"""Finite-segment Biot-Savart field, loop probe averaging, and magnetic dipole moment."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, List, Sequence, Tuple

MU0 = 4.0 * math.pi * 1e-7  # H/m

Point = Tuple[float, float, float]
FieldVector = Tuple[complex, complex, complex]


@dataclass(frozen=True)
class Segment:
    """A straight current segment carrying complex peak current I (A) from start to end (m)."""

    start: Point
    end: Point
    current: complex
    r0: float = 0.0
    width: float = 0.0


def _strip_filaments(seg: Segment, min_filaments: int = 8) -> List[Tuple[Point, Point, complex]]:
    """Split a flat strip in the xy plane into equal-current filaments."""
    if seg.width <= 0.0:
        return [(seg.start, seg.end, seg.current)]
    lx = seg.end[0] - seg.start[0]
    ly = seg.end[1] - seg.start[1]
    l_xy = math.hypot(lx, ly)
    if l_xy == 0.0:
        return [(seg.start, seg.end, seg.current)]
    nx = -ly / l_xy
    ny = lx / l_xy
    n = max(1, int(min_filaments))
    cur = seg.current / n
    out = []
    for i in range(n):
        offset = ((i + 0.5) / n - 0.5) * seg.width
        dx = nx * offset
        dy = ny * offset
        s = (seg.start[0] + dx, seg.start[1] + dy, seg.start[2])
        e = (seg.end[0] + dx, seg.end[1] + dy, seg.end[2])
        out.append((s, e, cur))
    return out


def segment_field(points: Sequence[Point], segments: Sequence[Segment]) -> List[FieldVector]:
    """Return complex H = (Hx, Hy, Hz) in A/m at each point for straight finite segments.

    Uses the finite-segment Biot-Savart law. Points nearer than r0 to the wire axis
    use r0 as the effective perpendicular distance so no division by zero occurs.
    A segment with width > 0 is modelled as a flat strip in the xy plane split into
    equal-current filaments.
    """
    expanded: List[Tuple[float, float, float, float, float, float, float, float, float, float, complex, float]] = []
    inv_4pi = 1.0 / (4.0 * math.pi)
    for seg in segments:
        r0 = max(float(seg.r0), 0.0)
        r0_sq = r0 * r0
        for s, e, cur in _strip_filaments(seg):
            lx = e[0] - s[0]
            ly = e[1] - s[1]
            lz = e[2] - s[2]
            length = math.sqrt(lx * lx + ly * ly + lz * lz)
            if length == 0.0 or cur == 0.0:
                continue
            inv_l = 1.0 / length
            ux = lx * inv_l
            uy = ly * inv_l
            uz = lz * inv_l
            expanded.append((s[0], s[1], s[2], e[0], e[1], e[2], ux, uy, uz, r0_sq, complex(cur) * inv_4pi, 0.0))

    out: List[FieldVector] = []
    for px, py, pz in points:
        hx = 0j
        hy = 0j
        hz = 0j
        for sx, sy, sz, ex, ey, ez, ux, uy, uz, r0_sq, factor, _ in expanded:
            ax = px - sx
            ay = py - sy
            az = pz - sz
            bx = px - ex
            by = py - ey
            bz = pz - ez
            # u x a gives the direction and magnitude d = |u x a| of the perpendicular vector.
            cx = uy * az - uz * ay
            cy = uz * ax - ux * az
            cz = ux * ay - uy * ax
            d_sq = cx * cx + cy * cy + cz * cz
            d_eff_sq = d_sq if d_sq > r0_sq else r0_sq
            if d_eff_sq == 0.0:
                continue
            s1 = ax * ux + ay * uy + az * uz
            s2 = bx * ux + by * uy + bz * uz
            r1 = math.sqrt(s1 * s1 + d_eff_sq)
            r2 = math.sqrt(s2 * s2 + d_eff_sq)
            scale = factor * (s1 / r1 - s2 / r2) / d_eff_sq
            hx += scale * cx
            hy += scale * cy
            hz += scale * cz
        out.append((hx, hy, hz))
    return out


# 4-point Gauss-Legendre nodes and weights on [-1, 1] for radial integration over r^2.
_GL4_NODES = (
    -0.8611363115940526,
    -0.3399810435848563,
    0.3399810435848563,
    0.8611363115940526,
)
_GL4_WEIGHTS = (
    0.3478548451374538,
    0.6521451548625461,
    0.6521451548625461,
    0.3478548451374538,
)
_LOOP_ANGLES = 16


def _orthonormal_basis(normal: Point) -> Tuple[Point, Point, Point]:
    nx, ny, nz = normal
    mag = math.sqrt(nx * nx + ny * ny + nz * nz)
    if mag == 0.0:
        raise ValueError("Normal vector must be non-zero.")
    nx, ny, nz = nx / mag, ny / mag, nz / mag
    # Pick a helper vector not parallel to normal.
    if abs(nx) < 0.9:
        hx, hy, hz = 1.0, 0.0, 0.0
    else:
        hx, hy, hz = 0.0, 1.0, 0.0
    # u = normalize(h x n)
    ux = hy * nz - hz * ny
    uy = hz * nx - hx * nz
    uz = hx * ny - hy * nx
    umag = math.sqrt(ux * ux + uy * uy + uz * uz)
    ux, uy, uz = ux / umag, uy / umag, uz / umag
    # v = n x u
    vx = ny * uz - nz * uy
    vy = nz * ux - nx * uz
    vz = nx * uy - ny * ux
    return (ux, uy, uz), (vx, vy, vz), (nx, ny, nz)


def loop_average(
    field_function: Callable[[Sequence[Point]], Sequence[FieldVector]],
    centre: Point,
    normal: Point,
    diameter: float,
) -> complex:
    """Return the mean normal component of H over a round probe head of the given diameter.

    field_function(points) must return a sequence of (Hx, Hy, Hz) complex vectors.
    Uses a fixed 4 x 16 polar Gauss-Legendre / uniform-angle quadrature rule over the disk.
    """
    if diameter < 0.0:
        raise ValueError("Diameter must be non-negative.")
    (ux, uy, uz), (vx, vx_y, vz), (nx, ny, nz) = _orthonormal_basis(normal)
    if diameter == 0.0:
        hx, hy, hz = field_function([centre])[0]
        return hx * nx + hy * ny + hz * nz
    radius = 0.5 * diameter
    cx, cy, cz = centre
    pts: List[Point] = []
    weights: List[float] = []
    dtheta = 2.0 * math.pi / _LOOP_ANGLES
    for node, w_r in zip(_GL4_NODES, _GL4_WEIGHTS):
        r = radius * math.sqrt(0.5 * (node + 1.0))
        w = 0.5 * w_r / _LOOP_ANGLES
        for j in range(_LOOP_ANGLES):
            angle = j * dtheta
            ca = r * math.cos(angle)
            sa = r * math.sin(angle)
            pts.append((cx + ca * ux + sa * vx, cy + ca * uy + sa * vx_y, cz + ca * uz + sa * vz))
            weights.append(w)
    fields = field_function(pts)
    total = 0j
    for (hx, hy, hz), w in zip(fields, weights):
        total += w * (hx * nx + hy * ny + hz * nz)
    return total


def moment(segments: Sequence[Segment]) -> FieldVector:
    """Return the complex magnetic dipole moment 1/2 sum (r x I dl) in A m2 about the centroid."""
    if not segments:
        return (0j, 0j, 0j)
    cx = 0.0
    cy = 0.0
    cz = 0.0
    count = len(segments)
    for seg in segments:
        cx += 0.5 * (seg.start[0] + seg.end[0])
        cy += 0.5 * (seg.start[1] + seg.end[1])
        cz += 0.5 * (seg.start[2] + seg.end[2])
    cx /= count
    cy /= count
    cz /= count

    mx = 0j
    my = 0j
    mz = 0j
    for seg in segments:
        rx = 0.5 * (seg.start[0] + seg.end[0]) - cx
        ry = 0.5 * (seg.start[1] + seg.end[1]) - cy
        rz = 0.5 * (seg.start[2] + seg.end[2]) - cz
        lx = seg.end[0] - seg.start[0]
        ly = seg.end[1] - seg.start[1]
        lz = seg.end[2] - seg.start[2]
        cur = 0.5 * complex(seg.current)
        mx += cur * (ry * lz - rz * ly)
        my += cur * (rz * lx - rx * lz)
        mz += cur * (rx * ly - ry * lx)
    return (mx, my, mz)


def loop_area(segments: Sequence[Segment], step: float, dy: float = 0.1e-3) -> float:
    """Return the effective loop area in m2 as integral(|psi(x, y)|) dx dy / step.

    psi(x, y) is the net current encircled around (x, y) viewed from above across all layers.
    Unlike |mz| / step, opposite-sense lobes add instead of cancelling.
    """
    if step <= 0.0 or dy <= 0.0 or not segments:
        return 0.0
    slanted: List[Tuple[float, float, float, float, float, complex]] = []
    y_min = math.inf
    y_max = -math.inf
    for seg in segments:
        cur = complex(seg.current)
        if cur == 0j:
            continue
        x1, y1 = float(seg.start[0]), float(seg.start[1])
        x2, y2 = float(seg.end[0]), float(seg.end[1])
        if y1 == y2:
            continue
        if y2 > y1:
            y_lo, y_hi = y1, y2
            signed = cur
        else:
            y_lo, y_hi = y2, y1
            signed = -cur
        if y_lo < y_min:
            y_min = y_lo
        if y_hi > y_max:
            y_max = y_hi
        slanted.append((x1, y1, (x2 - x1) / (y2 - y1), y_lo, y_hi, signed))
    if not slanted or y_max <= y_min:
        return 0.0

    span_y = y_max - y_min
    n_rows = max(1, int(math.ceil(span_y / dy)))
    row_dy = span_y / n_rows
    inv_dy = 1.0 / row_dy
    buckets: List[List[Tuple[float, complex]]] = [[] for _ in range(n_rows)]

    for x1, y1, dx_dy, y_lo, y_hi, signed in slanted:
        r_lo = max(0, int(math.floor((y_lo - y_min) * inv_dy - 0.5)))
        r_hi = min(n_rows - 1, int(math.ceil((y_hi - y_min) * inv_dy - 0.5)))
        for r in range(r_lo, r_hi + 1):
            yr = y_min + (r + 0.5) * row_dy
            if y_lo <= yr < y_hi:
                x = x1 + (yr - y1) * dx_dy
                buckets[r].append((x, signed))

    total = 0.0
    for events in buckets:
        if not events:
            continue
        events.sort(key=lambda item: item[0])
        psi = 0j
        n_ev = len(events)
        i = 0
        while i < n_ev - 1:
            x_cur = events[i][0]
            psi += events[i][1]
            i += 1
            while i < n_ev and events[i][0] == x_cur:
                psi += events[i][1]
                i += 1
            if i < n_ev:
                total += abs(psi) * (events[i][0] - x_cur)
    return (total * row_dy) / float(step)
