"""2.5D steady board temperature solver using multigrid-preconditioned CG.

Unknown: temperature rise above ambient (K) of each cell of each copper layer.
Units: SI inside (W, K, m); mm only in the geometry input.
"""

from __future__ import annotations

import array
import math
import struct
import threading
from dataclasses import dataclass
from operator import add, mul
from typing import Callable, List, Optional, Sequence, Tuple

SIGMA = 5.670374419e-8

Grid = List[List[float]]
HFunc = Callable[[float], float]
ProgressFunc = Callable[[float], None]


class Cancelled(Exception):
    """Raised when a solve is cancelled via its cancel event."""


@dataclass
class Field:
    """Result of a steady-state temperature solve."""

    rise: Grid
    outer: int
    iterations: int
    power: float
    loss: float
    balance: float
    settled: bool


class Problem:
    """Discrete board thermal problem.

    gx[l] and gy[l] hold links to the next cell in x and y; gz[l] links layer l to l+1.
    q[l] is power in W per cell, and area is the surface area in m2 of each face cell.
    """

    def __init__(
        self,
        nx: int,
        ny: int,
        cell_mm: float,
        gx: Grid,
        gy: Grid,
        gz: Grid,
        q: Grid,
        area: List[float],
        cap: Optional[Grid] = None,
    ) -> None:
        self.nx = nx
        self.ny = ny
        self.cell = cell_mm
        self.L = len(gx)
        self.gx = gx
        self.gy = gy
        self.gz = gz
        self.q = q
        self.area = area
        self.cap = cap

    def save(self, path: str) -> None:
        """Write the problem arrays to a binary file."""
        with open(path, "wb") as f:
            f.write(struct.pack("<4d", self.nx, self.ny, self.L, self.cell))
            for part in (self.gx, self.gy, self.gz, self.q, [self.area], self.cap or []):
                for a in part:
                    array.array("d", a).tofile(f)


class Level:
    """One grid level of the geometric multigrid hierarchy."""

    def __init__(self, nx: int, ny: int, gx: Grid, gy: Grid, gz: Grid) -> None:
        self.nx = nx
        self.ny = ny
        self.L = len(gx)
        self.gx = gx
        self.gy = gy
        self.gz = gz
        self.gw: Grid = [[0.0] + g[:-1] for g in gx]
        self.gn: Grid = [([0.0] * nx + g)[: nx * ny] for g in gy]
        self.base: Grid = []
        for layer in range(self.L):
            d = list(map(add, map(add, gx[layer], self.gw[layer]), map(add, gy[layer], self.gn[layer])))
            if layer:
                d = list(map(add, d, gz[layer - 1]))
            if layer < self.L - 1:
                d = list(map(add, d, gz[layer]))
            self.base.append(d)
        self.zero: List[float] = [0.0] * (nx * ny)

    def set_loss(self, top: List[float], bot: List[float]) -> None:
        """Update top and bottom face loss coefficients and refactorize columns."""
        layers = self.L
        self.top = top
        self.bot = bot
        d = list(self.base)
        d[0] = list(map(add, d[0], top))
        d[-1] = list(map(add, d[-1], bot))
        self.d: Grid = [[v or 1.0 for v in a] for a in d]
        m: Grid = [[1.0 / v for v in self.d[0]]]
        c: Grid = []
        for layer in range(1, layers):
            c.append(list(map(mul, self.gz[layer - 1], m[-1])))
            m.append([1.0 / (v - g * k) for v, g, k in zip(self.d[layer], self.gz[layer - 1], c[-1])])
        self.m = m
        self.c = c
        self.mh = self._half(m)
        self.ch = self._half(c)

    def _half(self, arrs: Grid) -> List[List[List[float]]]:
        """Slices for each colour, row and layer: every second cell of a row."""
        nx = self.nx
        return [[[a[j * nx + ((j + col) & 1) : (j + 1) * nx : 2] for a in arrs] for j in range(self.ny)] for col in (0, 1)]

    def gauss(self, b: Grid, x: Grid, col: int, first: bool = False) -> None:
        """Exact column solve for the cells of one colour, in place.

        x has nx zeros before and nx + 1 zeros after each layer.
        """
        nx, layers = self.nx, self.L
        if not hasattr(self, "fixed"):
            self.fixed = [self._half(a) for a in (self.gx, self.gw, self.gy, self.gn)]
        east, west, south, north = (f[col] for f in self.fixed)
        mh, ch = self.mh[col], self.ch[col]
        for j in range(self.ny):
            s = j * nx + ((j + col) & 1)
            e = (j + 1) * nx
            m, c = mh[j], ch[j]
            y: List[List[float]] = []
            for layer in range(layers):
                if first:
                    r = b[layer][s:e:2]
                else:
                    v = x[layer]
                    r = [
                        q + g1 * v1 + g2 * v2 + g3 * v3 + g4 * v4
                        for q, g1, v1, g2, v2, g3, v3, g4, v4 in zip(
                            b[layer][s:e:2],
                            east[j][layer],
                            v[s + nx + 1 : e + nx + 1 : 2],
                            west[j][layer],
                            v[s + nx - 1 : e + nx - 1 : 2],
                            south[j][layer],
                            v[s + 2 * nx : e + 2 * nx : 2],
                            north[j][layer],
                            v[s:e:2],
                        )
                    ]
                if layer:
                    r = [a + k * p for a, k, p in zip(r, c[layer - 1], y[-1])]
                y.append(r)
            u = list(map(mul, y[-1], m[-1]))
            x[-1][s + nx : e + nx : 2] = u
            for layer in range(layers - 2, -1, -1):
                u = [a * q + k * p for a, q, k, p in zip(y[layer], m[layer], c[layer], u)]
                x[layer][s + nx : e + nx : 2] = u

    def zline(self, r: Grid, w: float) -> Grid:
        """Compute w * T^-1 r with T the through-board column part of A."""
        layers, c, m = self.L, self.c, self.m
        y = [r[0]]
        for layer in range(1, layers):
            y.append([a + k * b for a, k, b in zip(r[layer], c[layer - 1], y[-1])])
        x: List[List[float]] = [[] for _ in range(layers)]
        x[-1] = [w * a * b for a, b in zip(y[-1], m[-1])]
        for layer in range(layers - 2, -1, -1):
            x[layer] = [w * a * b + k * e for a, b, k, e in zip(y[layer], m[layer], c[layer], x[layer + 1])]
        return x

    def apply(self, x: Grid) -> Grid:
        """Apply the system matrix A to vector x."""
        nx, z, out = self.nx, [0.0], []
        zr = [0.0] * nx
        for layer in range(self.L):
            v = x[layer]
            r = [
                d * a - e * b - w * c - s * f - n * g
                for d, a, e, b, w, c, s, f, n, g in zip(
                    self.d[layer],
                    v,
                    self.gx[layer],
                    v[1:] + z,
                    self.gw[layer],
                    z + v,
                    self.gy[layer],
                    v[nx:] + zr,
                    self.gn[layer],
                    zr + v,
                )
            ]
            if layer:
                r = [a - g * b for a, g, b in zip(r, self.gz[layer - 1], x[layer - 1])]
            if layer < self.L - 1:
                r = [a - g * b for a, g, b in zip(r, self.gz[layer], x[layer + 1])]
            out.append(r)
        return out


def _halve(a: List[float], nx: int, ny: int) -> List[float]:
    """Sum over 2 x 2 cells."""
    out: List[float] = []
    odd = nx & 1
    for j in range(0, ny, 2):
        r = a[j * nx : (j + 1) * nx]
        if j + 1 < ny:
            r = list(map(add, r, a[(j + 1) * nx : (j + 2) * nx]))
        out += map(add, r[::2], r[1::2] + ([0.0] if odd else []))
    return out


def _double(a: List[float], nx: int, ny: int) -> List[float]:
    """Prolong a coarse grid array by piecewise-constant duplication."""
    cx = (nx + 1) // 2
    out: List[float] = []
    for j in range((ny + 1) // 2):
        r = a[j * cx : (j + 1) * cx]
        f = [0.0] * (2 * cx)
        f[::2] = r
        f[1::2] = r
        del f[nx:]
        out += f
        if 2 * j + 1 < ny:
            out += f
    return out


class Solver:
    """Multigrid-preconditioned conjugate gradient solver for a Problem."""

    def __init__(self, p: Problem) -> None:
        self.p = p
        nx, ny = p.nx, p.ny
        gx, gy, gz = p.gx, p.gy, p.gz
        self.levels: List[Level] = [Level(nx, ny, gx, gy, gz)]
        while nx > 1 or ny > 1:
            cx, cy = (nx + 1) // 2, (ny + 1) // 2
            ngx: Grid = []
            ngy: Grid = []
            for layer in range(p.L):
                g = gx[layer]
                o: List[float] = []
                for j in range(0, ny, 2):
                    r = g[j * nx + 1 : (j + 1) * nx : 2]
                    if j + 1 < ny:
                        r = list(map(add, r, g[(j + 1) * nx + 1 : (j + 2) * nx : 2]))
                    r = [0.5 * v for v in r]
                    o += r + [0.0] * (cx - len(r))
                ngx.append(o)
                g = gy[layer]
                o = []
                for j in range(1, ny, 2):
                    r = g[j * nx : (j + 1) * nx]
                    o += [0.5 * v for v in map(add, r[::2], r[1::2] + ([0.0] if nx & 1 else []))]
                ngy.append(o + [0.0] * (cx * cy - len(o)))
            gz = [_halve(g, nx, ny) for g in gz]
            gx, gy, nx, ny = ngx, ngy, cx, cy
            self.levels.append(Level(nx, ny, gx, gy, gz))
        self.iters = 0
        self.settled = True

    def set_loss(self, top: List[float], bot: List[float]) -> None:
        """Set face loss conductances (W/K per cell) across all multigrid levels."""
        for lv in self.levels:
            lv.set_loss(top, bot)
            top, bot = _halve(top, lv.nx, lv.ny), _halve(bot, lv.nx, lv.ny)

    def cycle(self, k: int, b: Grid) -> Grid:
        """Run one V-cycle at multigrid level k."""
        lv = self.levels[k]
        if k == len(self.levels) - 1:
            return lv.zline(b, 1.0)
        nx, n = lv.nx, lv.nx * lv.ny
        x: Grid = [[0.0] * (n + 2 * nx + 1) for _ in b]
        lv.gauss(b, x, 0, True)
        lv.gauss(b, x, 1)
        x = [a[nx : nx + n] for a in x]
        r = [[p - q for p, q in zip(u, v)] for u, v in zip(b, lv.apply(x))]
        e = self.cycle(k + 1, [_halve(a, nx, lv.ny) for a in r])
        z = [0.0] * nx
        x = [z + list(map(add, a, _double(c, nx, lv.ny))) + z + [0.0] for a, c in zip(x, e)]
        lv.gauss(b, x, 1)
        lv.gauss(b, x, 0)
        return [a[nx : nx + n] for a in x]

    def pcg(
        self,
        b: Grid,
        x: Optional[Grid] = None,
        tol: float = 1e-6,
        maxit: int = 200,
        progress: Optional[ProgressFunc] = None,
        cancel: Optional[threading.Event] = None,
    ) -> Grid:
        """Solve A x = b with multigrid-preconditioned conjugate gradients."""
        lv = self.levels[0]

        def dot(a: Grid, c: Grid) -> float:
            return sum(sum(map(mul, u, v)) for u, v in zip(a, c))

        if x is None:
            x = [[0.0] * len(a) for a in b]
            r = b
        else:
            r = [[p - q for p, q in zip(u, v)] for u, v in zip(b, lv.apply(x))]
        stop = tol * tol * dot(b, b)
        rr = dot(r, r)
        p: Optional[Grid] = None
        old = 0.0
        it = 0
        while rr > stop and it < maxit:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            z = self.cycle(0, r)
            rz = dot(r, z)
            p = z if p is None else [[a + rz / old * c for a, c in zip(u, v)] for u, v in zip(z, p)]
            old = rz
            ap = lv.apply(p)
            al = rz / dot(p, ap)
            x = [[a + al * c for a, c in zip(u, v)] for u, v in zip(x, p)]
            r = [[a - al * c for a, c in zip(u, v)] for u, v in zip(r, ap)]
            rr = dot(r, r)
            it += 1
            if progress is not None:
                progress(min(1.0, it / maxit))
        self.iters += it
        self.settled = rr <= stop
        return x


def h_const(h: float) -> HFunc:
    """Return a constant heat transfer coefficient function (W/m2/K)."""
    return lambda dt: h


def h_air(ta_c: float = 25.0, eps: float = 0.9, length: float = 0.1, c: float = 1.42) -> HFunc:
    """Return free convection c (dT/length)^0.25 plus radiation to ambient."""
    ta = ta_c + 273.15

    def f(dt: float) -> float:
        t = ta + dt
        return c * (abs(dt) / length) ** 0.25 + eps * SIGMA * (t * t + ta * ta) * (t + ta)

    return f


def _balance(top_g: List[float], bot_g: List[float], x: Grid, tot: float) -> Tuple[float, float]:
    """Return (total heat loss in W, relative energy balance error)."""
    out = sum(map(mul, top_g, x[0])) + sum(map(mul, bot_g, x[-1]))
    return out, (out - tot) / tot if tot else 0.0


def solve(
    problem: Problem,
    htop: HFunc,
    hbot: HFunc,
    tol: float = 1e-6,
    dtol: float = 0.01,
    linear: bool = False,
    maxouter: int = 30,
    start: Optional[Grid] = None,
    progress: Optional[ProgressFunc] = None,
    cancel: Optional[threading.Event] = None,
) -> Field:
    """Solve for steady temperature rise above ambient.

    Faces lose h(dT) * area * dT. When cancel is set, raises Cancelled.
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    n = problem.nx * problem.ny
    tot = sum(map(sum, problem.q))
    if tot == 0.0 and not any(v for layer in problem.q for v in layer):
        if progress is not None:
            progress(1.0)
        return Field(
            rise=[[0.0] * n for _ in range(problem.L)],
            outer=0,
            iterations=0,
            power=0.0,
            loss=0.0,
            balance=0.0,
            settled=True,
        )
    s = Solver(problem)
    x: Optional[Grid] = [list(layer) for layer in start] if start is not None else None
    guess = tot / (sum(problem.area) * 20) or 1.0
    limit = 1 if linear else maxouter
    settled = False
    outer = 0
    for outer in range(1, limit + 1):
        if cancel is not None and cancel.is_set():
            raise Cancelled()
        ft = [a * htop(v) for a, v in zip(problem.area, x[0] if x else [guess] * len(problem.area))]
        fb = [a * hbot(v) for a, v in zip(problem.area, x[-1] if x else [guess] * len(problem.area))]
        s.set_loss(ft, fb)
        old = x
        now = tol if linear else max(tol, 10.0 ** (-2 - outer))
        base = (outer - 1) / limit
        span = 1.0 / limit
        cb = (lambda frac, b=base, sp=span: progress(min(1.0, b + sp * frac))) if progress is not None else None
        x = s.pcg(problem.q, x, now, progress=cb, cancel=cancel)
        if linear:
            settled = s.settled
            break
        if old is not None and now <= 1e-5 and max(max(map(abs, map(float.__sub__, u, v))) for u, v in zip(x, old)) < dtol:
            settled = s.settled
            break
    assert x is not None
    ht = [a * htop(v) for a, v in zip(problem.area, x[0])]
    hb = [a * hbot(v) for a, v in zip(problem.area, x[-1])]
    out, bal = _balance(ht, hb, x, tot)
    if progress is not None:
        progress(1.0)
    return Field(
        rise=x,
        outer=outer,
        iterations=s.iters,
        power=tot,
        loss=out,
        balance=bal,
        settled=settled,
    )


def respond(solver: Solver, sources: Sequence[Grid], tol: float = 1e-6) -> List[Field]:
    """Solve for several right-hand sides with the present loss coefficients and one hierarchy."""
    lv = solver.levels[0]
    n = lv.nx * lv.ny
    fields: List[Field] = []
    for q in sources:
        tot = sum(map(sum, q))
        if tot == 0.0 and not any(v for layer in q for v in layer):
            fields.append(
                Field(
                    rise=[[0.0] * n for _ in range(lv.L)],
                    outer=1,
                    iterations=0,
                    power=0.0,
                    loss=0.0,
                    balance=0.0,
                    settled=True,
                )
            )
            continue
        before = solver.iters
        x = solver.pcg(q, tol=tol)
        out, bal = _balance(lv.top, lv.bot, x, tot)
        fields.append(
            Field(
                rise=x,
                outer=1,
                iterations=solver.iters - before,
                power=tot,
                loss=out,
                balance=bal,
                settled=solver.settled,
            )
        )
    return fields
