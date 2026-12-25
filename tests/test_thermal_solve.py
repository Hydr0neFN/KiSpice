"""Unit tests for kispice.thermal."""

from __future__ import annotations

import math
import threading
import unittest
from typing import List, Tuple

from kispice.thermal import (
    Cancelled,
    Field,
    Problem,
    Raster,
    Solver,
    h_air,
    h_const,
    links_dir,
    links_low,
    links_mean,
    respond,
    solve,
)

S_DEFAULT = 385 * 35e-6 + 0.8 * 0.8e-3


def _k0(x: float) -> float:
    """Modified Bessel function K0(x) by midpoint quadrature."""
    n, dt = 400, 12.0 / 400
    s = 0.5 * math.exp(-x)
    for i in range(1, n + 1):
        a = x * math.cosh(i * dt)
        if a > 700:
            break
        s += math.exp(-a)
    return s * dt


def _plate(
    w: float,
    h: float,
    cell: float,
    s_sheet: float,
    gz_m2: float,
    src: Tuple[float, float, float, float],
    power: float,
    layers: int,
) -> Problem:
    nx, ny = round(w / cell), round(h / cell)
    n = nx * ny
    area = (cell * 1e-3) ** 2
    gx = [s_sheet if (i + 1) % nx else 0.0 for i in range(n)]
    gy = [s_sheet] * (n - nx) + [0.0] * nx
    q = [0.0] * n
    x0, y0, x1, y1 = src

    def cov(a: float, b: float, idx: int) -> float:
        return max(0.0, min(b, (idx + 1) * cell) - max(a, idx * cell)) / (b - a)

    for j in range(ny):
        for i in range(nx):
            q[j * nx + i] = power * cov(x0, x1, i) * cov(y0, y1, j)
    return Problem(
        nx,
        ny,
        cell,
        [gx] * layers,
        [gy] * layers,
        [[gz_m2 * area] * n] * (layers - 1),
        [q] + [[0.0] * n] * (layers - 1),
        [area] * n,
    )


def _fourier(
    w: float,
    h: float,
    s_sheet: float,
    h_tot: float,
    src: Tuple[float, float, float, float],
    power: float,
    x: float,
    y: float,
    terms: int = 400,
) -> float:
    """Exact rise of an insulated-edge plate with a uniform rectangular source."""
    a, b = w * 1e-3, h * 1e-3
    x0, y0, x1, y1 = (v * 1e-3 for v in src)
    xm, ym = x * 1e-3, y * 1e-3
    fx: List[Tuple[float, float]] = []
    fy: List[Tuple[float, float]] = []
    for f, length, p0, p1, z in ((fx, a, x0, x1, xm), (fy, b, y0, y1, ym)):
        for m in range(terms):
            k = m * math.pi / length
            coeff = 1.0 if m == 0 else 2 * math.cos(k * z) * (math.sin(k * p1) - math.sin(k * p0)) / (k * (p1 - p0))
            f.append((k, coeff))
    return power / (a * b) * sum(u * v / (s_sheet * (kx * kx + ky * ky) + h_tot) for kx, u in fx for ky, v in fy)


class TestThermalSolve(unittest.TestCase):
    def test_uniform_plate_constant_h(self) -> None:
        p = _plate(50, 50, 1.0, S_DEFAULT, 0.3 / 1.5e-3, (0, 0, 50, 50), 1.0, 1)
        field = solve(p, h_const(10.0), h_const(10.0), linear=True)
        exact = 1.0 / (20.0 * 0.0025)
        self.assertIsInstance(field, Field)
        self.assertTrue(field.settled)
        self.assertLess(abs(field.balance), 1e-4)
        self.assertAlmostEqual(max(field.rise[0]), exact, delta=exact * 1e-5)

    def test_uniform_plate_convection_radiation(self) -> None:
        p = _plate(50, 50, 1.0, S_DEFAULT, 0.3 / 1.5e-3, (0, 0, 50, 50), 1.0, 1)
        f = h_air()
        field = solve(p, f, f)
        lo, hi = 0.0, 500.0
        for _ in range(60):
            mid = (lo + hi) / 2
            lo, hi = (mid, hi) if 2 * f(mid) * mid * 0.0025 < 1.0 else (lo, mid)
        rel_err = abs(max(field.rise[0]) - lo) / lo
        self.assertTrue(field.settled)
        self.assertLess(rel_err, 1e-4)
        self.assertLess(abs(field.balance), 1e-4)

    def test_fr4_drop_between_two_layers(self) -> None:
        p = _plate(50, 50, 1.0, S_DEFAULT, 0.3 / 1.5e-3, (0, 0, 50, 50), 1.0, 2)
        field = solve(p, h_const(0.0), h_const(20.0), linear=True)
        exact_drop = 1.5e-3 / (0.3 * 0.0025)
        self.assertTrue(field.settled)
        self.assertLess(abs(field.balance), 1e-4)
        self.assertAlmostEqual(field.rise[0][0] - field.rise[1][0], exact_drop, delta=exact_drop * 1e-5)

    def test_rectangular_source_double_cosine(self) -> None:
        src = (15.0, 20.0, 25.0, 28.0)
        p = _plate(50, 50, 1.0, S_DEFAULT, 0.3 / 1.5e-3, src, 1.0, 1)
        field = solve(p, h_const(10.0), h_const(10.0), linear=True, tol=1e-9)
        self.assertTrue(field.settled)
        self.assertLess(abs(field.balance), 1e-4)
        k = max(range(len(field.rise[0])), key=field.rise[0].__getitem__)
        px, py = (k % p.nx + 0.5) * 1.0, (k // p.nx + 0.5) * 1.0
        exact = _fourier(50, 50, S_DEFAULT, 20.0, src, 1.0, px, py)
        rel_err = abs(field.rise[0][k] - exact) / exact
        self.assertLess(rel_err, 0.005)

    def test_point_source_k0(self) -> None:
        w = 101.0
        c = w / 2
        cell = 1.0
        lam = math.sqrt(S_DEFAULT / 20.0)
        p = _plate(w, w, cell, S_DEFAULT, 0.0, (c - 0.5, c - 0.5, c + 0.5, c + 0.5), 1.0, 1)
        field = solve(p, h_const(10.0), h_const(10.0), linear=True, tol=1e-9)
        self.assertTrue(field.settled)
        self.assertLess(abs(field.balance), 1e-4)
        ii = int((c + 3.0) / cell)
        jj = int(c / cell)
        px, py = (ii + 0.5) * cell, (jj + 0.5) * cell
        ex = 0.0
        for m in range(-3, 4):
            for n in range(-3, 4):
                xm = m * w + (c if m % 2 == 0 else w - c)
                ym = n * w + (c if n % 2 == 0 else w - c)
                ex += _k0(math.hypot(px - xm, py - ym) * 1e-3 / lam)
        exact = ex / (2 * math.pi * S_DEFAULT)
        rel_err = abs(field.rise[0][jj * p.nx + ii] - exact) / exact
        self.assertLess(rel_err, 0.01)

    def test_respond_superposition_and_symmetry(self) -> None:
        p = _plate(20, 20, 2.0, S_DEFAULT, 0.3 / 1.5e-3, (0, 0, 20, 20), 0.0, 1)
        n = p.nx * p.ny
        s = Solver(p)
        loss = [a * 20.0 for a in p.area]
        s.set_loss(loss, loss)
        idx_a = 2 * p.nx + 3
        idx_b = 7 * p.nx + 6
        q1 = [[0.0] * n]
        q2 = [[0.0] * n]
        q12 = [[0.0] * n]
        q1[0][idx_a] = 1.0
        q2[0][idx_b] = 1.0
        q12[0][idx_a] = 1.0
        q12[0][idx_b] = 1.0
        f1, f2, f12 = respond(s, [q1, q2, q12], tol=1e-9)
        for f in (f1, f2, f12):
            self.assertTrue(f.settled)
            self.assertLess(abs(f.balance), 1e-4)
        # Symmetry of the coupling matrix: T_a due to b == T_b due to a.
        self.assertLess(abs(f2.rise[0][idx_a] - f1.rise[0][idx_b]) / max(f1.rise[0][idx_b], 1e-12), 1e-4)
        # Superposition: T(q1 + q2) == T(q1) + T(q2).
        max_sup = max(abs(c - (a + b)) for a, b, c in zip(f1.rise[0], f2.rise[0], f12.rise[0]))
        peak = max(f12.rise[0])
        self.assertLess(max_sup / peak, 1e-4)

    def test_zero_power_returns_zero_field(self) -> None:
        p = _plate(20, 20, 2.0, S_DEFAULT, 0.3 / 1.5e-3, (0, 0, 20, 20), 0.0, 2)
        field = solve(p, h_air(), h_air())
        self.assertTrue(field.settled)
        self.assertEqual(field.outer, 0)
        self.assertEqual(field.iterations, 0)
        self.assertEqual(field.power, 0.0)
        self.assertEqual(field.loss, 0.0)
        self.assertEqual(field.balance, 0.0)
        self.assertTrue(all(v == 0.0 for layer in field.rise for v in layer))

    def test_cancel_raises(self) -> None:
        p = _plate(50, 50, 1.0, S_DEFAULT, 0.3 / 1.5e-3, (15, 20, 25, 28), 1.0, 1)
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            solve(p, h_const(10.0), h_const(10.0), linear=True, cancel=ev)

    def test_progress_and_unsettled_flag(self) -> None:
        p = _plate(20, 20, 2.0, S_DEFAULT, 0.3 / 1.5e-3, (4, 4, 10, 10), 1.0, 1)
        seen: List[float] = []
        field = solve(p, h_air(), h_air(), maxouter=1, progress=seen.append)
        self.assertFalse(field.settled)
        self.assertTrue(len(seen) >= 1)
        self.assertTrue(all(0.0 <= v <= 1.0 for v in seen))

    def test_raster_share_hole_and_capsule(self) -> None:
        # Share of a rectangle covering half the grid.
        r = Raster(0.0, 0.0, 4, 4, 1.0, 8)
        r.edges([[(0.0, 0.0), (2.0, 0.0), (2.0, 4.0), (0.0, 4.0)]])
        sh = r.share()
        self.assertAlmostEqual(sum(sh), 8.0, delta=1e-9)
        self.assertEqual(sh[0], 1.0)
        self.assertEqual(sh[3], 0.0)

        # Even-odd hole inside a square.
        rh = Raster(0.0, 0.0, 4, 4, 1.0, 8)
        outer = [(0.0, 0.0), (4.0, 0.0), (4.0, 4.0), (0.0, 4.0)]
        hole = [(1.0, 1.0), (3.0, 1.0), (3.0, 3.0), (1.0, 3.0)]
        rh.edges([outer, hole])
        self.assertAlmostEqual(sum(rh.share()), 12.0, delta=1e-9)

        # Capsule area: straight length * width + pi * (width/2)^2.
        rc = Raster(0.0, 0.0, 10, 6, 1.0, 16)
        length = 4.0
        width = 2.0
        rc.capsule(3.0, 3.0, 3.0 + length, 3.0, width)
        exact_area = length * width + math.pi * (width / 2) ** 2
        self.assertAlmostEqual(sum(rc.share()), exact_area, delta=exact_area * 0.03)

    def test_links_mean_sees_gap(self) -> None:
        # Two copper areas separated by a diagonal 0.25 mm gap inside the link region.
        # Every column contains copper, so links_dir misses the gap while links_low sees it.
        n = 16
        bmask = Raster(0.0, 0.0, 2, 1, 1.0, n)
        bmask.edges([[(0.0, 0.0), (2.0, 0.0), (2.0, 1.0), (0.0, 1.0)]])
        cu = Raster(0.0, 0.0, 2, 1, 1.0, n)
        left = [(0.0, 0.0), (0.5, 0.0), (1.125, 1.0), (0.0, 1.0)]
        right = [(0.75, 0.0), (2.0, 0.0), (2.0, 1.0), (1.375, 1.0)]
        cu.edges([left, right])
        scu = 385 * 35e-6
        sfr = 0.8 * 0.8e-3
        gx_dir, _ = links_dir(cu, bmask, scu, sfr)
        gx_low, _ = links_low(cu, bmask, scu, sfr)
        gx_mean, _ = links_mean(cu, bmask, scu, sfr)
        self.assertGreater(gx_dir[0], 0.0)
        self.assertLess(gx_low[0], gx_dir[0])
        self.assertAlmostEqual(gx_mean[0], math.sqrt(gx_dir[0] * gx_low[0]), delta=1e-12)
        self.assertLess(gx_mean[0], gx_dir[0] * 0.5)


if __name__ == "__main__":
    unittest.main()
