"""Validation tests for kispice.emi (Biot-Savart, thin sheet FFT, piecewise-linear phasors)."""

from __future__ import annotations

import cmath
import math
import random
import time
import unittest

from kispice.emi.field import MU0, Segment, loop_average, moment, segment_field
from kispice.emi.sheet import (
    COPPER_RHO,
    SheetGrid,
    fft,
    fft2,
    ifft,
    ifft2,
    make_grid,
    sheet_current,
    sheet_field,
    sheet_resistance,
)
from kispice.emi.spectrum import kirchhoff_error, phasors


def _dft(values):
    n = len(values)
    out = []
    for k in range(n):
        s = 0j
        for m, v in enumerate(values):
            s += v * cmath.exp(-2j * math.pi * k * m / n)
        out.append(s)
    return out


def _square_loop(side, z, current):
    half = 0.5 * side
    p0 = (-half, -half, z)
    p1 = (half, -half, z)
    p2 = (half, half, z)
    p3 = (-half, half, z)
    return [
        Segment(p0, p1, current),
        Segment(p1, p2, current),
        Segment(p2, p3, current),
        Segment(p3, p0, current),
    ]


def _simpson(func, a, b, n):
    """Composite Simpson rule with even n."""
    h = (b - a) / n
    total = func(a) + func(b)
    for i in range(1, n):
        x = a + i * h
        total += (4.0 if i % 2 == 1 else 2.0) * func(x)
    return total * h / 3.0


def _exact_line_sheet_1d(xs, h, rs, freq, z_probe=None):
    """Numerically integrate the exact 1D wavenumber solution for an infinite line at height h.

    K(k) = -I * exp(-|k| * h) * j*w / (j*w + 2*Rs*|k|/mu0), with I = 1 A.
    Because K(-k) = K(k) (even), the inverse Fourier transform simplifies to:
        K_y(x) = (1 / pi) * integral_0^inf K(k) * cos(k * x) dk
    And at plane z > 0 above the sheet:
        H_x(x, z) = (1 / (2*pi)) * integral_0^inf K(k) * exp(-k * z) * cos(k * x) dk
        H_z(x, z) = -(1 / (2*pi)) * integral_0^inf K(k) * exp(-k * z) * sin(k * x) dk
    """
    omega = 2.0 * math.pi * freq
    jw = 1j * omega
    two_rs_mu0 = 2.0 * rs / MU0
    # Upper limit where exp(-k * h) < 1e-12 (h * k_max ~ 28).
    k_max = 30.0 / h
    n_int = 2000
    dk = k_max / n_int
    # Precompute K(k) at midpoint/Simpson nodes (use midpoint rule over fine grid).
    ks = [(i + 0.5) * dk for i in range(n_int)]
    kk = [-cmath.exp(-k * h) * jw / (jw + two_rs_mu0 * k) for k in ks]

    ky = []
    hx = []
    hz = []
    for x in xs:
        s_ky = 0j
        s_hx = 0j
        s_hz = 0j
        for k, kv in zip(ks, kk):
            c = math.cos(k * x)
            s_ky += kv * c
            if z_probe is not None:
                ekz = kv * math.exp(-k * z_probe)
                s_hx += ekz * c
                s_hz += -ekz * math.sin(k * x)
        ky.append(s_ky * (dk / math.pi))
        if z_probe is not None:
            hx.append(s_hx * (dk / (2.0 * math.pi)))
            hz.append(s_hz * (dk / (2.0 * math.pi)))
    return ky, hx, hz


def _db_diff(a, b):
    return 20.0 * math.log10(abs(a) / abs(b))


class TestFieldV1(unittest.TestCase):
    def test_finite_segment_formula(self):
        # B = mu0 * I / (4 * pi * d) * (cos t1 - cos t2)
        seg = Segment((0.0, -0.03, 0.0), (0.0, 0.07, 0.0), 2.5)
        d = 0.015
        pt = (d, 0.01, 0.0)
        hx, hy, hz = segment_field([pt], [seg])[0]
        by = MU0 * hy
        bx = MU0 * hx
        bz = MU0 * hz
        cos_t1 = (0.01 - (-0.03)) / math.hypot(d, 0.04)
        cos_t2 = (0.01 - 0.07) / math.hypot(d, -0.06)
        b_exact = MU0 * 2.5 / (4.0 * math.pi * d) * (cos_t1 - cos_t2)
        self.assertAlmostEqual(abs(bx), 0.0, places=15)
        self.assertAlmostEqual(abs(by), 0.0, places=15)
        # Current along +y at x < pt.x gives B along -z by right-hand rule.
        self.assertAlmostEqual(bz.real, -b_exact, delta=abs(b_exact) * 1e-12)

    def test_square_loop_centre_and_axis(self):
        a = 0.1
        cur = 1.0
        loop = _square_loop(a, 0.0, cur)
        # Centre: B = 2 * sqrt(2) * mu0 * I / (pi * a)
        b_centre_exact = 2.0 * math.sqrt(2.0) * MU0 * cur / (math.pi * a)
        _, _, hz = segment_field([(0.0, 0.0, 0.0)], loop)[0]
        self.assertAlmostEqual(MU0 * hz.real, b_centre_exact, delta=b_centre_exact * 1e-12)

        # On axis: B(z) = 4 * mu0 * I * a^2 / (pi * (4 z^2 + a^2) * sqrt(4 z^2 + 2 a^2))
        for z in (0.01, 0.05, 0.2, 0.5):
            b_axis_exact = (
                4.0 * MU0 * cur * a * a
                / (math.pi * (4.0 * z * z + a * a) * math.sqrt(4.0 * z * z + 2.0 * a * a))
            )
            hx, hy, hz = segment_field([(0.0, 0.0, z)], loop)[0]
            self.assertAlmostEqual(abs(hx), 0.0, places=15)
            self.assertAlmostEqual(abs(hy), 0.0, places=15)
            self.assertAlmostEqual(MU0 * hz.real, b_axis_exact, delta=b_axis_exact * 1e-12)

    def test_two_long_parallel_tracks(self):
        # Two antiparallel tracks at x = -s/2 and x = +s/2 carrying +I and -I along y.
        # Infinite-line exact field at (0, 0, z): Hx = 0, Hz = -I * s / (2 * pi * (z^2 + (s/2)^2)).
        s = 0.004
        half_len = 1.0
        cur = 1.0
        segs = [
            Segment((-0.5 * s, -half_len, 0.0), (-0.5 * s, half_len, 0.0), cur),
            Segment((0.5 * s, -half_len, 0.0), (0.5 * s, half_len, 0.0), -cur),
        ]
        for z in (0.002, 0.005, 0.01, 0.02):
            hx, hy, hz = segment_field([(0.0, 0.0, z)], segs)[0]
            h_exact = cur * s / (2.0 * math.pi * (z * z + 0.25 * s * s))
            err = abs(abs(hz) - h_exact) / h_exact
            self.assertLess(err, 1e-3, msg=f"z={z}: err={err:.4%}")
            self.assertAlmostEqual(abs(hx), 0.0, places=15)
            self.assertAlmostEqual(abs(hy), 0.0, places=15)

    def test_flat_strip_width_accuracy(self):
        # Compare strip of width w at distance >= 3 w against Simpson integral across width.
        w = 0.002
        half_len = 0.5
        cur = 1.0
        seg = Segment((0.0, -half_len, 0.0), (0.0, half_len, 0.0), cur, width=w)
        pts = [(0.0, 0.0, 3.0 * w), (2.0 * w, 0.0, 3.0 * w), (3.0 * w, 0.0, 0.0)]
        got = segment_field(pts, [seg])
        for pt, (hx, hy, hz) in zip(pts, got):
            px, py, pz = pt
            ex_x = _simpson(
                lambda u: segment_field([pt], [Segment((u, -half_len, 0.0), (u, half_len, 0.0), 1.0 / w)])[0][0].real,
                -0.5 * w,
                0.5 * w,
                200,
            )
            ex_z = _simpson(
                lambda u: segment_field([pt], [Segment((u, -half_len, 0.0), (u, half_len, 0.0), 1.0 / w)])[0][2].real,
                -0.5 * w,
                0.5 * w,
                200,
            )
            mag_exact = math.hypot(ex_x, ex_z)
            err = math.hypot(hx.real - ex_x, hz.real - ex_z) / mag_exact
            self.assertLess(err, 0.01, msg=f"pt={pt}: err={err:.4%}")

    def test_r0_clamping_no_div_by_zero(self):
        seg = Segment((0.0, -0.05, 0.0), (0.0, 0.05, 0.0), 1.0, r0=0.001)
        # Right on the wire axis and right on the endpoint: finite, no ZeroDivisionError.
        res = segment_field([(0.0, 0.0, 0.0), (0.0, 0.05, 0.0), (0.0005, 0.0, 0.0)], [seg])
        for vec in res:
            for c in vec:
                self.assertTrue(math.isfinite(c.real) and math.isfinite(c.imag))
        # At d = r0, matches unclamped field.
        h_r0 = segment_field([(0.001, 0.0, 0.0)], [seg])[0][2]
        h_unclamped = segment_field([(0.001, 0.0, 0.0)], [Segment((0.0, -0.05, 0.0), (0.0, 0.05, 0.0), 1.0)])[0][2]
        self.assertAlmostEqual(abs(h_r0), abs(h_unclamped), delta=1e-12)

    def test_loop_average(self):
        uniform = lambda pts: [(1.0 + 2j, -3.0, 4.0) for _ in pts]
        avg = loop_average(uniform, (0.0, 0.0, 0.0), (0.0, 0.0, 1.0), 0.01)
        self.assertAlmostEqual(avg, 4.0 + 0j, places=12)

        # For H_z(x, y) = x^2 + y^2 over disk of radius R, mean is R^2 / 2.
        radius = 0.02
        quad = lambda pts: [(0.0, 0.0, x * x + y * y) for x, y, _ in pts]
        avg_q = loop_average(quad, (0.0, 0.0, 0.0), (0.0, 0.0, 1.0), 2.0 * radius)
        self.assertAlmostEqual(avg_q.real, 0.5 * radius * radius, places=12)

    def test_moment_square_loop(self):
        a = 0.08
        cur = 2.0 + 1j
        loop = _square_loop(a, 0.05, cur)
        mx, my, mz = moment(loop)
        self.assertAlmostEqual(abs(mx), 0.0, places=15)
        self.assertAlmostEqual(abs(my), 0.0, places=15)
        self.assertAlmostEqual(mz, cur * a * a, places=12)


class TestFFT(unittest.TestCase):
    def test_fft_matches_dft_16_and_64(self):
        rng = random.Random(42)
        for n in (16, 64):
            x = [complex(rng.uniform(-1, 1), rng.uniform(-1, 1)) for _ in range(n)]
            got = fft(x)
            ref = _dft(x)
            for a, b in zip(got, ref):
                self.assertLess(abs(a - b), 1e-11)
            inv = ifft(got)
            for a, b in zip(inv, x):
                self.assertLess(abs(a - b), 1e-12)
            # Parseval: sum |x|^2 == (1/N) sum |X|^2
            e_time = sum(abs(v) ** 2 for v in x)
            e_freq = sum(abs(v) ** 2 for v in got) / n
            self.assertAlmostEqual(e_time, e_freq, delta=e_time * 1e-12)

    def test_fft2_roundtrip_and_speed_256(self):
        rng = random.Random(7)
        n = 256
        grid = [[complex(rng.uniform(-1, 1), rng.uniform(-1, 1)) for _ in range(n)] for _ in range(n)]
        t0 = time.perf_counter()
        spec = fft2(grid)
        dt = time.perf_counter() - t0
        self.assertLess(dt, 0.5, msg=f"256x256 fft2 took {dt:.3f} s (limit 0.5 s)")
        back = ifft2(spec)
        max_err = max(abs(back[j][i] - grid[j][i]) for j in range(0, n, 17) for i in range(0, n, 19))
        self.assertLess(max_err, 1e-12)


class TestSheetV2AndVia(unittest.TestCase):
    def _run_line_case(self, h, rs, freq):
        # Cell size <= h / 3 so there are at least 3 cells per height.
        # Use a grid centered at x = 0 with ny = 8 (because the line fills the full y-span ly,
        # sinc(ky * ly / 2) = 0 for all ky != 0, so ny does not affect the 1D physics).
        # A far return line at x = lx / 2 makes the net current zero so the dropped k = 0 mode
        # matches the physics of a closed circuit.
        dx = h / 3.0
        nx = 1024
        ny = 8
        dy = 0.02
        grid = SheetGrid(nx=nx, ny=ny, dx=dx, dy=dy, x0=-0.5 * nx * dx, y0=-0.5 * ny * dy)
        # Line length equals the periodic y-span ly = ny * dy so ends connect seamlessly.
        line = [Segment((0.0, grid.y0, h), (0.0, grid.y0 + grid.ly, h), 1.0)]
        ret = [Segment((0.5 * grid.lx, grid.y0, h), (0.5 * grid.lx, grid.y0 + grid.ly, h), -1.0)]
        kx, ky = sheet_current(line + ret, rs, freq, grid)
        z_probe = h + 0.002
        hx_s, hy_s, hz_s = sheet_field((kx, ky), grid, z_probe)
        xs = grid.x_coords()
        j_mid = ny // 2
        return xs, ky[j_mid], hx_s[j_mid], hz_s[j_mid], line, z_probe, grid

    def test_v2_high_frequency_image_limit(self):
        rs = sheet_resistance(35e-6, COPPER_RHO)
        freq = 10e9
        for h in (0.0002, 0.0015):
            with self.subTest(h=h):
                xs, ky_row, hx_s, hz_s, line, z_probe, grid = self._run_line_case(h, rs, freq)
                j0 = 1.0 / (math.pi * h)
                max_j_err = 0.0
                for x, ky_val in zip(xs, ky_row):
                    if abs(x) < 10.0 * h:
                        j_exact = -1.0 * h / (math.pi * (x * x + h * h))
                        err = abs(ky_val - j_exact) / j0
                        max_j_err = max(max_j_err, err)
                self.assertLess(max_j_err, 0.02, msg=f"h={h}: max J err={max_j_err:.4%}")

                # Compare |H| at z = h + 2 mm against line + image down to peak - 20 dB
                # (within |x| < 10 h when the 1024-cell periodic grid width is small relative to z_probe).
                image = [Segment((0.0, line[0].start[1], -h), (0.0, line[0].end[1], -h), -1.0)]
                pts = [(x, 0.0, z_probe) for x in xs]
                h_line = segment_field(pts, line)
                h_img = segment_field(pts, image)
                ref_mags = [math.sqrt(abs(a[0] + b[0]) ** 2 + abs(a[2] + b[2]) ** 2) for a, b in zip(h_line, h_img)]
                peak = max(ref_mags)
                floor = peak * 0.1  # -20 dB
                x_limit = 10.0 * h if grid.lx < 0.2 else 0.25 * grid.lx
                max_db = 0.0
                for i, (x, hl, ref_m) in enumerate(zip(xs, h_line, ref_mags)):
                    if ref_m < floor or abs(x) >= x_limit:
                        continue
                    tot_x = hl[0] + hx_s[i]
                    tot_z = hl[2] + hz_s[i]
                    tot_m = math.hypot(abs(tot_x), abs(tot_z))
                    db = abs(_db_diff(tot_m, ref_m))
                    max_db = max(max_db, db)
                self.assertLess(max_db, 0.5, msg=f"h={h}: max |H| diff={max_db:.4f} dB")

    def test_v2_finite_frequency_exact_wavenumber(self):
        rs = sheet_resistance(35e-6, COPPER_RHO)
        for h in (0.0002, 0.0015):
            f_h = rs / (math.pi * MU0 * h)
            for mult in (1.0, 10.0):
                freq = mult * f_h
                with self.subTest(h=h, mult=mult):
                    xs, ky_row, hx_s, hz_s, line, z_probe, _ = self._run_line_case(h, rs, freq)
                    sel_idx = [i for i, x in enumerate(xs) if abs(x) < 10.0 * h]
                    sel_x = [xs[i] for i in sel_idx]
                    ex_ky, ex_hx, ex_hz = _exact_line_sheet_1d(sel_x, h, rs, freq, z_probe=z_probe)
                    # Find J(0) from exact solution at x = 0.
                    j0_exact = abs(_exact_line_sheet_1d([0.0], h, rs, freq)[0][0])
                    max_j_err = max(abs(ky_row[i] - ek) / j0_exact for i, ek in zip(sel_idx, ex_ky))
                    self.assertLess(max_j_err, 0.02, msg=f"h={h}, mult={mult}: max J err={max_j_err:.4%}")

                    # Compare total |H| at z = h + 2 mm against line + exact 1D sheet field.
                    pts = [(x, 0.0, z_probe) for x in sel_x]
                    h_line = segment_field(pts, line)
                    max_db = 0.0
                    for i, hl, ehx, ehz in zip(sel_idx, h_line, ex_hx, ex_hz):
                        ref_m = math.hypot(abs(hl[0] + ehx), abs(hl[2] + ehz))
                        tot_m = math.hypot(abs(hl[0] + hx_s[i]), abs(hl[2] + hz_s[i]))
                        max_db = max(max_db, abs(_db_diff(tot_m, ref_m)))
                    self.assertLess(max_db, 0.5, msg=f"h={h}, mult={mult}: max |H| diff={max_db:.4f} dB")

    def test_v6_horizontal_loop_over_perfect_sheet(self):
        # 10 x 10 cm loop (1 A) over a perfect sheet (opposite image at z = -d).
        # At vertical distance R = 0.5 m >> d, |H_total| / |H_no_sheet| ~ 6 * d / R.
        side = 0.1
        cur = 1.0
        r_obs = 0.5
        pt = [(0.0, 0.0, r_obs)]

        h_no_sheet = abs(segment_field(pt, _square_loop(side, 0.0, cur))[0][2])
        hs = []
        for d in (0.00012, 0.0005, 0.0015):
            loop = _square_loop(side, d, cur)
            image = _square_loop(side, -d, -cur)
            h_tot = abs(segment_field([(0.0, 0.0, r_obs)], loop + image)[0][2])
            hs.append(h_tot)
            ratio = h_tot / h_no_sheet
            approx = 6.0 * d / r_obs
            err = abs(ratio - approx) / approx
            self.assertLess(err, 0.05, msg=f"d={d}: ratio={ratio:.6g}, 6d/R={approx:.6g}, err={err:.4%}")

        self.assertLess(hs[0], hs[1])
        self.assertLess(hs[1], hs[2])
        self.assertLess(hs[2], h_no_sheet)

    def test_via_injection_flux_and_decay(self):
        # Single vertical via injecting I = 1 A at grid centre (0, 0, 0).
        n = 256
        d = 0.001
        grid = SheetGrid(nx=n, ny=n, dx=d, dy=d, x0=-0.5 * n * d, y0=-0.5 * n * d)
        via = [Segment((0.0, 0.0, 0.002), (0.0, 0.0, 0.0), 1.0)]
        kx, ky = sheet_current(via, rs=0.0, freq=0.0, grid=grid)

        # Flux through a square perimeter of half-width m cells around the via (trapezoidal rule).
        m = 10
        i0 = n // 2
        j0 = n // 2
        flux = 0j
        for k in range(-m, m + 1):
            w = 0.5 if abs(k) == m else 1.0
            # Top (+y) and bottom (-y) edges
            flux += w * (ky[j0 + m][i0 + k] - ky[j0 - m][i0 + k]) * d
            # Right (+x) and left (-x) edges
            flux += w * (kx[j0 + k][i0 + m] - kx[j0 + k][i0 - m]) * d
        self.assertLess(abs(flux - 1.0), 0.01, msg=f"via flux={flux}")

        # At 10 cells from the via along +x and +y, K_L should be 1 / (2 pi r) within 2 %.
        r = 10 * d
        expected = 1.0 / (2.0 * math.pi * r)
        for got in (kx[j0][i0 + 10], ky[j0 + 10][i0], -kx[j0][i0 - 10], -ky[j0 - 10][i0]):
            err = abs(got - expected) / expected
            self.assertLess(err, 0.02, msg=f"got={got}, expected={expected}, err={err:.4%}")

    def test_make_grid_limits_and_padding(self):
        segs = [Segment((-0.01, -0.01, 0.001), (0.01, 0.01, 0.001), 1.0)]
        g = make_grid(segs, (-0.01, 0.01, -0.01, 0.01))
        self.assertLessEqual(g.dx, 0.001 / 3.0 + 1e-15)
        self.assertGreaterEqual(g.lx, 2.0 * 0.02)
        with self.assertRaises(ValueError):
            make_grid([Segment((-0.5, -0.5, 0.0001), (0.5, 0.5, 0.0001), 1.0)], (-0.5, 0.5, -0.5, 0.5))


class TestSpectrum(unittest.TestCase):
    def _uneven_times(self, t_end, count, seed=123):
        rng = random.Random(seed)
        steps = [rng.uniform(0.3, 2.0) for _ in range(count)]
        scale = t_end / sum(steps)
        times = [0.0]
        acc = 0.0
        for s in steps[:-1]:
            acc += s * scale
            times.append(acc)
        times.append(t_end)
        return times

    def test_sum_of_sines_uneven(self):
        f0 = 1000.0
        t_end = 3.25 / f0  # extra 0.25 period at the start; last 3 full periods used
        times = self._uneven_times(t_end, 4000, seed=1)
        values = [
            0.5
            + 2.0 * math.cos(2.0 * math.pi * f0 * t + 0.3)
            + 0.8 * math.sin(2.0 * math.pi * 3 * f0 * t - 0.5)
            for t in times
        ]
        res = phasors(times, values, f0, 5)
        self.assertEqual(res.periods, 3)
        self.assertAlmostEqual(res.mean, 0.5, delta=0.005)
        self.assertLess(abs(abs(res.amplitudes[1]) - 2.0) / 2.0, 0.001)
        self.assertLess(abs(abs(res.amplitudes[3]) - 0.8) / 0.8, 0.001)
        self.assertLess(abs(res.amplitudes[2]), 0.002)
        self.assertLess(abs(res.amplitudes[4]), 0.002)

    def test_square_wave_closed_form(self):
        f0 = 500.0
        period = 1.0 / f0
        # Piecewise-linear square wave with exact corner knots and uneven interior points.
        times = []
        values = []
        eps = 1e-9 * period
        for p in range(2):
            t0 = p * period
            times.extend([
                t0,
                t0 + 0.13 * period,
                t0 + 0.5 * period - eps,
                t0 + 0.5 * period + eps,
                t0 + 0.81 * period,
                t0 + period - eps,
            ])
            values.extend([1.0, 1.0, 1.0, -1.0, -1.0, -1.0])
        times.append(2.0 * period)
        values.append(1.0)
        res = phasors(times, values, f0, 7)
        self.assertEqual(res.periods, 2)
        self.assertAlmostEqual(res.mean, 0.0, places=6)
        for h in (1, 3, 5, 7):
            exact = 4.0 / (math.pi * h)
            err = abs(abs(res.amplitudes[h]) - exact) / exact
            self.assertLess(err, 0.001, msg=f"h={h}: err={err:.4%}")
        for h in (2, 4, 6):
            self.assertLess(abs(res.amplitudes[h]), 1e-5)

    def test_triangle_wave_closed_form(self):
        f0 = 250.0
        period = 1.0 / f0
        # Triangle wave of amplitude 1 (peaks at 0 and 0.5 T, uneven intermediate knots).
        times = []
        values = []
        for p in range(2):
            t0 = p * period
            times.extend([
                t0,
                t0 + 0.17 * period,
                t0 + 0.5 * period,
                t0 + 0.73 * period,
            ])
            values.extend([
                1.0,
                1.0 - 4.0 * 0.17,
                -1.0,
                -1.0 + 4.0 * (0.73 - 0.5),
            ])
        times.append(2.0 * period)
        values.append(1.0)
        res = phasors(times, values, f0, 7)
        self.assertEqual(res.periods, 2)
        self.assertAlmostEqual(res.mean, 0.0, places=12)
        for h in (1, 3, 5, 7):
            exact = 8.0 / (math.pi * math.pi * h * h)
            err = abs(abs(res.amplitudes[h]) - exact) / exact
            self.assertLess(err, 0.001, msg=f"h={h}: err={err:.4%}")
        for h in (2, 4, 6):
            self.assertLess(abs(res.amplitudes[h]), 1e-12)

    def test_refuses_short_record(self):
        with self.assertRaises(ValueError):
            phasors([0.0, 0.5, 0.99], [0.0, 1.0, 0.0], 1.0, 3)

    def test_kirchhoff_error(self):
        self.assertEqual(kirchhoff_error([]), 0.0)
        self.assertEqual(kirchhoff_error([0j, 0j]), 0.0)
        self.assertAlmostEqual(kirchhoff_error([1.0, -1.0]), 0.0, places=15)
        self.assertAlmostEqual(kirchhoff_error([2.0, -1.5, -0.4]), 0.1 / 2.0, places=15)


if __name__ == "__main__":
    unittest.main()
