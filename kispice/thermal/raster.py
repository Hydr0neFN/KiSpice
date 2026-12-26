"""Sub-cell rasterizer and anisotropic conductance link builders."""

from __future__ import annotations

import math
from operator import add
from typing import Dict, List, Sequence, Tuple

Point = Tuple[float, float]


class Raster:
    """One byte per sub-cell; n sub-cells per cell side."""

    def __init__(self, x0: float, y0: float, nx: int, ny: int, cell: float, n: int) -> None:
        self.x0 = x0
        self.y0 = y0
        self.nx = nx
        self.ny = ny
        self.cell = cell
        self.n = n
        self.d = cell / n
        self.w = nx * n
        self.h = ny * n
        self.rows: List[bytearray] = [bytearray(self.w) for _ in range(self.h)]
        self.ones = b"\x01" * self.w

    def edges(self, polys: Sequence[Sequence[Point]], close: bool = True) -> None:
        """Fill by the even-odd rule.

        polys holds lists of (x, y) points. Pass close=False for loose outline pieces in any order.
        """
        d, y0, h = self.d, self.y0, self.h
        cross: Dict[int, List[float]] = {}
        for pts in polys:
            px, py = pts[-1] if close else pts[0]
            for qx, qy in pts:
                if qy != py:
                    (ax, ay, bx, by) = (px, py, qx, qy) if py < qy else (qx, qy, px, py)
                    j0 = max(0, math.ceil((ay - y0) / d - 0.5))
                    j1 = min(h - 1, math.ceil((by - y0) / d - 0.5) - 1)
                    if j1 >= j0:
                        s = (bx - ax) / (by - ay)
                        x = ax + s * (y0 + (j0 + 0.5) * d - ay)
                        s *= d
                        for j in range(j0, j1 + 1):
                            cross.setdefault(j, []).append(x)
                            x += s
                px, py = qx, qy
        x0, w, ones, rows = self.x0, self.w, self.ones, self.rows
        for j, xs in cross.items():
            xs.sort()
            row = rows[j]
            for a, b in zip(xs[::2], xs[1::2]):
                i0 = max(0, math.ceil((a - x0) / d - 0.5))
                i1 = min(w, math.ceil((b - x0) / d - 0.5))
                if i1 > i0:
                    row[i0:i1] = ones[: i1 - i0]

    def capsule(self, ax: float, ay: float, bx: float, by: float, width: float) -> None:
        """Fill a straight trace segment with rounded ends."""
        r = width / 2
        t = math.atan2(by - ay, bx - ax)
        p = [
            (ax + r * math.cos(t + math.pi / 2 + k * math.pi / 8), ay + r * math.sin(t + math.pi / 2 + k * math.pi / 8))
            for k in range(9)
        ]
        p += [
            (bx + r * math.cos(t - math.pi / 2 + k * math.pi / 8), by + r * math.sin(t - math.pi / 2 + k * math.pi / 8))
            for k in range(9)
        ]
        self.edges([p])

    def clip(self, mask: Raster) -> None:
        """Keep only sub-cells that are set in mask."""
        w = self.w
        for j, r in enumerate(self.rows):
            self.rows[j] = bytearray((int.from_bytes(r, "little") & int.from_bytes(mask.rows[j], "little")).to_bytes(w, "little"))

    def share(self) -> List[float]:
        """Return the filled area fraction of each cell."""
        n, out = self.n, []
        f = 1.0 / (n * n)
        for jc in range(self.ny):
            rr = self.rows[jc * n : (jc + 1) * n]
            tot = [0] * self.w
            for r in rr:
                tot = list(map(add, tot, r))
            acc = tot[::n]
            for k in range(1, n):
                acc = list(map(add, acc, tot[k::n]))
            out += [v * f for v in acc]
        return out


def links_dir(ras: Raster, bmask: Raster, scu: float, sfr: float) -> Tuple[List[float], List[float]]:
    """Directional links: sub-strips in series between two cell centres.

    Sees gaps and thin necks.
    """
    n, nx, ny, w = ras.n, ras.nx, ras.ny, ras.w
    gx: List[float] = []
    gy: List[float] = []
    tab: Dict[Tuple[int, int], float] = {}

    def rho(c: int, b: int) -> float:
        v = tab.get((c, b))
        if v is None:
            s = scu * c / n + sfr * b / n
            v = tab[(c, b)] = 1.0 / s if s else math.inf
        return v

    half = n // 2
    for jc in range(ny):
        c = [0] * w
        b = [0] * w
        for r, m in zip(ras.rows[jc * n : (jc + 1) * n], bmask.rows[jc * n : (jc + 1) * n]):
            c = list(map(add, c, r))
            b = list(map(add, b, m))
        rh = [rho(p, q) for p, q in zip(c, b)]
        rh = rh[half:] + [math.inf] * half
        acc = rh[::n]
        for k in range(1, n):
            acc = list(map(add, acc, rh[k::n]))
        gx += [n / v for v in acc]
    lines: List[List[float]] = []
    for r, m in zip(ras.rows, bmask.rows):
        a = list(r[::n])
        q = list(m[::n])
        for k in range(1, n):
            a = list(map(add, a, r[k::n]))
            q = list(map(add, q, m[k::n]))
        lines.append([rho(u, v) for u, v in zip(a, q)])
    for jc in range(ny - 1):
        acc = list(lines[jc * n + half])
        for k in range(1, n):
            acc = list(map(add, acc, lines[jc * n + half + k]))
        gy += [n / v for v in acc]
    gy += [0.0] * nx
    return gx, gy


def links_face(ras: Raster, s: float) -> Tuple[List[float], List[float]]:
    """Links from the open part of the edge between two cells, and not below links_dir. No link where a gap cuts the cells apart.

    For copper alone, without a carrier. links_dir takes too much resistance at an oblique edge.
    """
    n, nx, ny = ras.n, ras.nx, ras.ny
    dx, dy = links_dir(ras, ras, s, 0.0)
    f = s / (2 * n)
    gx: List[float] = []
    gy: List[float] = []
    for jc in range(ny):
        acc = [0] * nx
        for r in ras.rows[jc * n : (jc + 1) * n]:
            acc = list(map(add, acc, map(add, r[n - 1 :: n], r[n::n] + b"\x00")))
        acc[-1] = 0
        gx += [v * f for v in acc]
    for jc in range(ny - 1):
        both = list(map(add, ras.rows[(jc + 1) * n - 1], ras.rows[(jc + 1) * n]))
        acc = both[::n]
        for k in range(1, n):
            acc = list(map(add, acc, both[k::n]))
        gy += [v * f for v in acc]
    gy += [0.0] * nx
    return [max(a, b) if b else 0.0 for a, b in zip(gx, dx)], [max(a, b) if b else 0.0 for a, b in zip(gy, dy)]


def links_low(ras: Raster, bmask: Raster, scu: float, sfr: float) -> Tuple[List[float], List[float]]:
    """Lower bound: insulated strips from centre to centre, side by side."""
    n, nx, ny, w = ras.n, ras.nx, ras.ny, ras.w
    half = n // 2
    tab: Dict[Tuple[int, int], float] = {}

    def cond(c: int, b: int) -> float:
        """Conductance of one strip with c copper and n - c bare sub-cells in series."""
        v = tab.get((c, b))
        if v is None:
            if b != n:
                v = 0.0
            elif sfr == 0.0:
                v = scu / n if c == n else 0.0
            else:
                v = 1.0 / (c / (scu + sfr) + (n - c) / sfr)
            tab[(c, b)] = v
        return v

    def sums(r: bytearray) -> List[int]:
        s = r[half:] + bytes(half)
        a = list(s[::n])
        for k in range(1, n):
            a = list(map(add, a, s[k::n]))
        return a

    gx: List[float] = []
    gy: List[float] = []
    for jc in range(ny):
        acc = [0.0] * nx
        for r, m in zip(ras.rows[jc * n : (jc + 1) * n], bmask.rows[jc * n : (jc + 1) * n]):
            acc = [q + cond(a, b) for q, a, b in zip(acc, sums(r), sums(m))]
        acc[-1] = 0.0
        gx += acc
    for jc in range(ny - 1):
        a = [0] * w
        b = [0] * w
        for k in range(n):
            a = list(map(add, a, ras.rows[jc * n + half + k]))
            b = list(map(add, b, bmask.rows[jc * n + half + k]))
        c = [cond(p, q) for p, q in zip(a, b)]
        acc = c[::n]
        for k in range(1, n):
            acc = list(map(add, acc, c[k::n]))
        gy += acc
    return gx, gy + [0.0] * nx


def links_mean(ras: Raster, bmask: Raster, scu: float, sfr: float) -> Tuple[List[float], List[float]]:
    """Geometric mean of the upper (links_dir) and lower (links_low) conductance bounds."""
    ux, uy = links_dir(ras, bmask, scu, sfr)
    lx, ly = links_low(ras, bmask, scu, sfr)
    gx = [math.sqrt(u * v) or u for u, v in zip(ux, lx)]
    gy = [math.sqrt(u * v) or u for u, v in zip(uy, ly)]
    return gx, gy
