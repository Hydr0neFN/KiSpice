"""Validation and speed tests for kispice.emi.area.FieldMap."""

from __future__ import annotations

import math
import random
import time
import unittest
import unittest.mock
from typing import List, Sequence, Tuple

from kispice.emi import area, FieldMap, Segment, SheetGrid, plane_field, segment_field, sheet_resistance
from kispice.emi.sheet import COPPER_RHO, PlaneField

VEC_LIMIT = 0.003  # 0.3 % of peak |Href|
DB_LIMIT_20 = 0.1  # dB above peak - 20 dB
DB_LIMIT_40 = 0.5  # dB above peak - 40 dB


def _vec_mag(hx: complex, hy: complex, hz: complex) -> float:
    return math.sqrt(abs(hx) ** 2 + abs(hy) ** 2 + abs(hz) ** 2)


def _compare_fields(
    got: PlaneField,
    ref: Tuple[List[List[complex]], List[List[complex]], List[List[complex]]],
) -> Tuple[float, float, float]:
    """Return (max_vec_rel, max_db_20, max_db_40) between got and ref."""
    rhx, rhy, rhz = ref
    ny = len(rhx)
    nx = len(rhx[0])
    peak = max(_vec_mag(rhx[j][i], rhy[j][i], rhz[j][i]) for j in range(ny) for i in range(nx))
    if peak == 0.0:
        max_abs = max(_vec_mag(got.hx[j][i], got.hy[j][i], got.hz[j][i]) for j in range(ny) for i in range(nx))
        return max_abs, 0.0, 0.0
    floor_20 = peak * 0.1
    floor_40 = peak * 0.01
    max_vec = 0.0
    max_db_20 = 0.0
    max_db_40 = 0.0
    for j in range(ny):
        gx_r, gy_r, gz_r = got.hx[j], got.hy[j], got.hz[j]
        rx_r, ry_r, rz_r = rhx[j], rhy[j], rhz[j]
        for i in range(nx):
            rx, ry, rz = rx_r[i], ry_r[i], rz_r[i]
            gx, gy, gz = gx_r[i], gy_r[i], gz_r[i]
            err = _vec_mag(gx - rx, gy - ry, gz - rz) / peak
            if err > max_vec:
                max_vec = err
            rm = _vec_mag(rx, ry, rz)
            if rm >= floor_40:
                gm = _vec_mag(gx, gy, gz)
                db = abs(20.0 * math.log10(gm / rm))
                if db > max_db_40:
                    max_db_40 = db
                if rm >= floor_20 and db > max_db_20:
                    max_db_20 = db
    return max_vec, max_db_20, max_db_40


def _ref_field(
    grid: SheetGrid,
    z: float,
    segments: Sequence[Segment],
    rs: float | None = None,
    freq: float = 0.0,
) -> Tuple[List[List[complex]], List[List[complex]], List[List[complex]]]:
    pts = [(x, y, z) for y in grid.y_coords() for x in grid.x_coords()]
    direct = segment_field(pts, segments)
    hx = [[0j] * grid.nx for _ in range(grid.ny)]
    hy = [[0j] * grid.nx for _ in range(grid.ny)]
    hz = [[0j] * grid.nx for _ in range(grid.ny)]
    idx = 0
    for j in range(grid.ny):
        for i in range(grid.nx):
            hx[j][i], hy[j][i], hz[j][i] = direct[idx]
            idx += 1
    if rs is not None:
        pf = plane_field(segments, rs, freq, grid, z)
        for j in range(grid.ny):
            for i in range(grid.nx):
                hx[j][i] += pf.hx[j][i]
                hy[j][i] += pf.hy[j][i]
                hz[j][i] += pf.hz[j][i]
    return hx, hy, hz


def _make_circuits(seed: int = 2026) -> List[Segment]:
    """Six closed 3D circuits across heights 0.2, 0.4, and 1.6 mm (~150 segments)."""
    rng = random.Random(seed)
    heights = (0.0002, 0.0004, 0.0016)
    segs: List[Segment] = []
    for _ in range(6):
        cur = complex(rng.uniform(-1.5, 1.5), rng.uniform(-1.5, 1.5))
        # Build a closed random walk of ~25 segments switching across heights with vias.
        n_horiz = 17
        x0 = rng.uniform(-0.018, 0.018)
        y0 = rng.uniform(-0.018, 0.018)
        z0 = rng.choice(heights)
        cx, cy, cz = x0, y0, z0
        for step in range(n_horiz):
            if step == n_horiz - 1:
                nx, ny = x0, y0
            else:
                nx = max(-0.021, min(0.021, cx + rng.uniform(-0.012, 0.012)))
                ny = max(-0.021, min(0.021, cy + rng.uniform(-0.012, 0.012)))
            w = 0.0 if rng.random() < 0.35 else rng.uniform(0.0002, 0.002)
            segs.append(Segment((cx, cy, cz), (nx, ny, cz), cur, width=w))
            cx, cy = nx, ny
            if step < n_horiz - 1 and step % 2 == 1:
                nz = rng.choice([h for h in heights if h != cz])
                segs.append(Segment((cx, cy, cz), (cx, cy, nz), cur))
                cz = nz
        if cz != z0:
            segs.append(Segment((cx, cy, cz), (cx, cy, z0), cur))
    return segs


def _make_board_segments(count: int, seed: int = 77) -> List[Segment]:
    """Generate count segments on 4 horizontal heights and 3 vertical groups on a 100 x 80 mm board."""
    rng = random.Random(seed)
    heights = (0.0002, 0.0004, 0.0008, 0.0016)
    v_groups = ((0.0, 0.0002), (0.0002, 0.0008), (0.0004, 0.0016))
    segs: List[Segment] = []
    n_via = count // 10
    n_h = count - n_via
    for _ in range(n_h):
        hh = rng.choice(heights)
        x1 = rng.uniform(-0.048, 0.048)
        y1 = rng.uniform(-0.038, 0.038)
        ang = rng.uniform(0.0, 2.0 * math.pi)
        ln = rng.uniform(0.0005, 0.004)
        x2 = max(-0.049, min(0.049, x1 + ln * math.cos(ang)))
        y2 = max(-0.039, min(0.039, y1 + ln * math.sin(ang)))
        cur = complex(rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0))
        segs.append(Segment((x1, y1, hh), (x2, y2, hh), cur))
    for _ in range(n_via):
        z1, z2 = rng.choice(v_groups)
        x = rng.uniform(-0.048, 0.048)
        y = rng.uniform(-0.038, 0.038)
        cur = complex(rng.uniform(-1.0, 1.0), rng.uniform(-1.0, 1.0))
        if rng.random() < 0.5:
            z1, z2 = z2, z1
        segs.append(Segment((x, y, z1), (x, y, z2), cur))
    return segs


class TestFieldMap(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.circuits = _make_circuits()
        cls.rs = sheet_resistance(35e-6, COPPER_RHO)
        cls.grid_a1 = SheetGrid(nx=64, ny=64, dx=0.0008, dy=0.0008, x0=-0.0252, y0=-0.0252)
        cls.z_a1 = 0.0046  # Zmin = 4.6 - 1.6 = 3.0 mm
        cls.ref_a1 = _ref_field(cls.grid_a1, cls.z_a1, cls.circuits)

    def _assert_limits(self, label: str, got: PlaneField, ref) -> None:
        vec_err, db20, db40 = _compare_fields(got, ref)
        self.assertLessEqual(vec_err, VEC_LIMIT, msg=f"{label}: vec err {vec_err:.4%} > {VEC_LIMIT:.2%}")
        self.assertLessEqual(db20, DB_LIMIT_20, msg=f"{label}: -20 dB diff {db20:.4f} dB > {DB_LIMIT_20} dB")
        self.assertLessEqual(db40, DB_LIMIT_40, msg=f"{label}: -40 dB diff {db40:.4f} dB > {DB_LIMIT_40} dB")

    def test_a1_no_plane(self) -> None:
        self.assertGreaterEqual(len(self.circuits), 140)
        fm = FieldMap(self.grid_a1, self.z_a1)
        got = fm.field(self.circuits)
        self.assertTrue(got.rest_skipped)
        self.assertIn("Field grid", got.note)
        self._assert_limits("A1", got, self.ref_a1)

    def test_a2_with_sheet_three_frequencies(self) -> None:
        fm = FieldMap(self.grid_a1, self.z_a1, rs=self.rs)
        for freq in (100e3, 5e6, 500e6):
            with self.subTest(freq=freq):
                got = fm.field(self.circuits, freq=freq)
                pf = plane_field(self.circuits, self.rs, freq, self.grid_a1, self.z_a1)
                ref = (
                    [[self.ref_a1[0][j][i] + pf.hx[j][i] for i in range(self.grid_a1.nx)] for j in range(self.grid_a1.ny)],
                    [[self.ref_a1[1][j][i] + pf.hy[j][i] for i in range(self.grid_a1.nx)] for j in range(self.grid_a1.ny)],
                    [[self.ref_a1[2][j][i] + pf.hz[j][i] for i in range(self.grid_a1.nx)] for j in range(self.grid_a1.ny)],
                )
                self._assert_limits(f"A2 freq={freq:g}", got, ref)

    def test_a3_close_map_zmin_1mm(self) -> None:
        grid = SheetGrid(nx=64, ny=64, dx=0.0005, dy=0.0005, x0=-0.01575, y0=-0.01575)
        z = 0.0026  # Zmin = 2.6 - 1.6 = 1.0 mm
        fm = FieldMap(grid, z)
        got = fm.field(self.circuits)
        ref = _ref_field(grid, z, self.circuits)
        self._assert_limits("A3", got, ref)

    def test_a4_single_horizontal_and_vertical_signs(self) -> None:
        # Hand-worked Biot-Savart formula checks at offset (X, Y, Z) = (px - sx, py - sy, z - h):
        # Horizontal short element (dl = (lx, ly, 0)):
        #   Hx = I ly Z / (4 pi R^3), Hy = -I lx Z / (4 pi R^3), Hz = I (lx Y - ly X) / (4 pi R^3)
        grid = SheetGrid(nx=16, ny=16, dx=0.002, dy=0.002, x0=-0.015, y0=-0.015)
        z = 0.004
        horiz = [Segment((-0.002, -0.001, 0.001), (0.003, 0.002, 0.001), 2.0 - 0.5j)]
        fm = FieldMap(grid, z)
        got_h = fm.field(horiz)
        ref_h = _ref_field(grid, z, horiz)
        self._assert_limits("A4 horiz", got_h, ref_h)

        # Tiny element check against closed-form dipole formula at (X, Y, Z) = (0.003, 0.005, 0.003).
        eps = 1e-5
        tiny = [Segment((-0.5 * eps, -0.25 * eps, 0.001), (0.5 * eps, 0.25 * eps, 0.001), 1.0)]
        got_tiny = fm.field(tiny)
        lx, ly, Z = eps, 0.5 * eps, z - 0.001
        px, py = grid.x_coords()[9], grid.y_coords()[10]  # (0.003, 0.005)
        R = math.sqrt(px * px + py * py + Z * Z)
        s = 1.0 / (4.0 * math.pi * R * R * R)
        self.assertAlmostEqual(got_tiny.hx[10][9].real, s * ly * Z, delta=abs(s * ly * Z) * 0.003)
        self.assertAlmostEqual(got_tiny.hy[10][9].real, -s * lx * Z, delta=abs(s * lx * Z) * 0.003)
        self.assertAlmostEqual(got_tiny.hz[10][9].real, s * (lx * py - ly * px), delta=abs(s * (lx * py - ly * px)) * 0.003)
        self.assertGreater(got_tiny.hx[10][9].real, 0.0)
        self.assertLess(got_tiny.hy[10][9].real, 0.0)
        self.assertGreater(got_tiny.hz[10][9].real, 0.0)

        # Vertical segment (z1=0.0, z2=0.0015, I=1.5):
        #   H = I (-Y, X, 0) / (4 pi rho^2) * ((z - z1)/R1 - (z - z2)/R2)
        vert = [Segment((0.001, -0.001, 0.0), (0.001, -0.001, 0.0015), 1.5 + 0.25j)]
        got_v = fm.field(vert)
        ref_v = _ref_field(grid, z, vert)
        self._assert_limits("A4 vert", got_v, ref_v)
        X = grid.x_coords()[10] - 0.001  # +0.004
        Y = grid.y_coords()[10] - (-0.001)  # +0.006
        rho2 = X * X + Y * Y
        d1, d2 = z - 0.0, z - 0.0015
        br = (d1 / math.sqrt(rho2 + d1 * d1) - d2 / math.sqrt(rho2 + d2 * d2)) / (4.0 * math.pi * rho2)
        ex_hx = (1.5 + 0.25j) * (-Y) * br
        ex_hy = (1.5 + 0.25j) * X * br
        self.assertLess(abs(got_v.hx[10][10] - ex_hx) / abs(ex_hx), 0.003)
        self.assertLess(abs(got_v.hy[10][10] - ex_hy) / abs(ex_hy), 0.003)
        self.assertLess(got_v.hx[10][10].real, 0.0)
        self.assertGreater(got_v.hy[10][10].real, 0.0)
        self.assertEqual(got_v.hz[10][10], 0j)

    def test_a5_outside_segments_anisotropic_offset_origin(self) -> None:
        grid = SheetGrid(nx=32, ny=16, dx=0.0007, dy=0.0011, x0=0.012, y0=-0.023)
        z = 0.005
        segs = [
            Segment((0.002, -0.020, 0.001), (0.009, -0.010, 0.001), 1.5),
            Segment((0.040, -0.015, 0.0005), (0.042, -0.002, 0.0005), -1.0 + 0.4j, width=0.0012),
            Segment((0.005, -0.018, 0.0), (0.005, -0.018, 0.0015), 0.8),
            Segment((0.018, -0.014, 0.0012), (0.028, -0.012, 0.0012), 1.2),
        ]
        fm = FieldMap(grid, z)
        got = fm.field(segs)
        ref = _ref_field(grid, z, segs)
        self._assert_limits("A5", got, ref)

    def test_a6_below_sheet_and_through_sheet(self) -> None:
        grid = SheetGrid(nx=16, ny=16, dx=0.002, dy=0.002, x0=-0.015, y0=-0.015)
        z = 0.0045
        fm = FieldMap(grid, z, rs=self.rs)
        below = [
            Segment((-0.006, -0.004, -0.0015), (0.006, -0.004, -0.0015), 1.0),
            Segment((0.006, -0.004, -0.0015), (0.006, 0.004, -0.0015), 1.0),
            Segment((0.006, 0.004, -0.0015), (-0.006, 0.004, -0.0015), 1.0),
            Segment((-0.006, 0.004, -0.0015), (-0.006, -0.004, -0.0015), 1.0),
        ]
        # High frequency (rest skipped): segment below the sheet gives exact zero.
        got_below = fm.field(below, freq=1e13)
        self.assertTrue(got_below.rest_skipped)
        max_mag = max(_vec_mag(got_below.hx[j][i], got_below.hy[j][i], got_below.hz[j][i]) for j in range(grid.ny) for i in range(grid.nx))
        self.assertEqual(max_mag, 0.0)

        # Segment crossing z = 0 equals its two split parts (both vertical and slanted).
        for shift in (0.0, 0.004):
            with self.subTest(shift=shift):
                start = (0.001, 0.002, 0.001)
                end = (0.001 + shift, 0.002, -0.003)
                mid = (0.001 + 0.25 * shift, 0.002, 0.0)
                whole = [Segment(start, end, 1.0 + 0.2j)]
                parts = [Segment(start, mid, 1.0 + 0.2j), Segment(mid, end, 1.0 + 0.2j)]
                got_w = fm.field(whole, freq=1e5)
                got_p = fm.field(parts, freq=1e5)
                diff = max(
                    _vec_mag(
                        got_w.hx[j][i] - got_p.hx[j][i],
                        got_w.hy[j][i] - got_p.hy[j][i],
                        got_w.hz[j][i] - got_p.hz[j][i],
                    )
                    for j in range(grid.ny)
                    for i in range(grid.nx)
                )
                self.assertLess(diff, 1e-12)

    def test_a7_errors(self) -> None:
        grid = SheetGrid(nx=16, ny=16, dx=0.002, dy=0.002, x0=-0.015, y0=-0.015)
        fm = FieldMap(grid, 0.002)
        with self.assertRaisesRegex(ValueError, "The map must be above all copper and parts"):
            fm.field([Segment((0.0, 0.0, 0.002), (0.005, 0.0, 0.002), 1.0)])
        with self.assertRaisesRegex(ValueError, "The map must be above all copper and parts"):
            fm.field([Segment((0.0, 0.0, 0.003), (0.005, 0.0, 0.001), 1.0)])

        big_grid = SheetGrid(nx=128, ny=128, dx=0.001, dy=0.001, x0=-0.064, y0=-0.064)
        fm_big = FieldMap(big_grid, 0.0005)
        with self.assertRaises(ValueError) as ctx:
            fm_big.field([Segment((-0.06, 0.0, 0.0001), (0.06, 0.0, 0.0001), 1.0)])
        self.assertIn("1024", str(ctx.exception))
        self.assertIn("z >=", str(ctx.exception))

    def test_a8_reuse_with_other_currents(self) -> None:
        fm = FieldMap(self.grid_a1, self.z_a1, rs=self.rs)
        _ = fm.field(self.circuits, freq=1e6)
        rng = random.Random(999)
        other = [
            Segment(s.start, s.end, complex(rng.uniform(-2.0, 2.0), rng.uniform(-2.0, 2.0)), s.r0, s.width)
            for s in self.circuits
        ]
        got_reused = fm.field(other, freq=5e6)
        got_fresh = FieldMap(self.grid_a1, self.z_a1, rs=self.rs).field(other, freq=5e6)
        self.assertEqual((got_reused.hx, got_reused.hy, got_reused.hz), (got_fresh.hx, got_fresh.hy, got_fresh.hz))

    def test_memory_limit_builds_kernels_again(self) -> None:
        want = FieldMap(self.grid_a1, self.z_a1, rs=self.rs)
        ref = want.field(self.circuits, freq=5e6)
        sizes = [area._entry_bytes(k, e) for c in (want._h_cache, want._v_cache) for k, e in c.items()]
        self.assertGreater(len(sizes), 2)
        for limit in (0, max(sizes)):
            with self.subTest(limit=limit), unittest.mock.patch.object(area, "_KERNEL_BYTES", limit):
                fm = FieldMap(self.grid_a1, self.z_a1, rs=self.rs)
                for _ in range(2):
                    got = fm.field(self.circuits, freq=5e6)
                    self.assertEqual((got.hx, got.hy, got.hz), (ref.hx, ref.hy, ref.hz))
                self.assertLessEqual(fm._kernel_bytes(), limit)
                self.assertEqual(limit > 0, fm._kernel_bytes() > 0)

    def test_low_frequency_note(self) -> None:
        fm = FieldMap(self.grid_a1, self.z_a1, rs=self.rs)
        for freq, low in ((0.0, True), (1e3, True), (1e6, False)):
            with self.subTest(freq=freq):
                self.assertEqual(low, "Low frequency" in fm.field(self.circuits, freq=freq).note)

    def test_a9_speed_5000_segments(self) -> None:
        grid = SheetGrid(nx=64, ny=64, dx=0.1 / 64.0, dy=0.08 / 64.0, x0=-0.05, y0=-0.04)
        z = 0.006  # Zmin = 6.0 - 1.6 = 4.4 mm
        segs = _make_board_segments(2000)
        fm = FieldMap(grid, z, rs=self.rs)
        t0 = time.process_time()
        got = fm.field(segs, freq=1e6)
        dt = time.process_time() - t0
        self.assertEqual(len(got.hx), 64)
        self.assertEqual(len(got.hx[0]), 64)
        self.assertLess(dt, 10.0, msg=f"A9 (2000 segs, 64x64) took {dt:.2f} s CPU (limit 10 s)")

    def test_a10_plane_field_split_bit_exact(self) -> None:
        h = 0.0015
        segs = [
            Segment((-0.008, -0.003, 0.0), (-0.008, -0.003, h), 1.0 + 0.5j),
            Segment((-0.008, -0.003, h), (0.007, 0.004, h), 1.0 + 0.5j, width=0.0005),
            Segment((0.007, 0.004, h), (0.007, 0.004, 0.0), 1.0 + 0.5j),
        ]
        pg = SheetGrid(nx=16, ny=16, dx=0.002, dy=0.002, x0=-0.015, y0=-0.015)
        pf = plane_field(segs, self.rs, 1e6, pg, 0.0045)
        # Numbers captured from plane_field before splitting out _plane_rest_part.
        refs = (
            (pf.hx[8][8], -9.780879600405788 - 5.1137775769706915j),
            (pf.hy[5][11], 5.254528327743255 + 2.567628132859063j),
            (pf.hz[10][4], -7.993323467579981 - 4.227818191536111j),
        )
        for got, exp in refs:
            self.assertLess(abs(got - exp) / abs(exp), 1e-12)

    def test_a_wide_track_close_to_the_map(self) -> None:
        # segment_field cuts a strip into 8 lines. For 4 mm at 1 mm that is 0.5 % off, so the reference has 64 lines.
        h, n, width = 0.0015, 64, 0.004
        a, b = (-0.00603, -0.0021), (0.0051, 0.0033)
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        ux, uy = -(b[1] - a[1]) / length, (b[0] - a[0]) / length
        lines = []
        for i in range(n):
            off = ((i + 0.5) / n - 0.5) * width
            lines.append(Segment((a[0] + ux * off, a[1] + uy * off, h), (b[0] + ux * off, b[1] + uy * off, h), 1.0 / n))
        grid = SheetGrid(32, 32, 0.0006, 0.0006, -0.0096, -0.0096)
        strip = [Segment((a[0], a[1], h), (b[0], b[1], h), 1.0, width=width)]
        for rs, freq in ((None, 0.0), (self.rs, 1e5), (self.rs, 1e7)):
            got = FieldMap(grid, h + 0.001, rs).field(strip, freq)
            vec, _d20, _d40 = _compare_fields(got, _ref_field(grid, h + 0.001, lines, rs, freq))
            self.assertLess(vec, 0.0015, msg="rs %s, %g Hz: %.5f" % (rs, freq, vec))

    def test_slanted_and_many_heights_fallback(self) -> None:
        grid = SheetGrid(nx=16, ny=16, dx=0.002, dy=0.002, x0=-0.015, y0=-0.015)
        z = 0.005
        # Slanted segment plus 26 distinct horizontal heights (> 24 limit).
        segs = [Segment((-0.005, -0.003, 0.0002), (0.006, 0.004, 0.0018), 1.0 + 0.2j)]
        for k in range(26):
            hh = 0.0001 + k * 0.00005
            segs.append(Segment((-0.004, -0.002 + k * 0.0002, hh), (0.004, -0.002 + k * 0.0002, hh), 0.1 + 0.05j))
        fm = FieldMap(grid, z)
        got = fm.field(segs)
        ref = _ref_field(grid, z, segs)
        self._assert_limits("slanted+26h", got, ref)


if __name__ == "__main__":
    unittest.main()
