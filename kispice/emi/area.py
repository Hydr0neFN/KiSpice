"""Fast magnetic field map over a rectangular grid using zero-padded FFT convolution."""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Sequence, Tuple

from .field import Segment, segment_field
from .sheet import (
    MAX_GRID_SIZE,
    PlaneField,
    SheetGrid,
    _next_power_of_two,
    _plane_rest_part,
    _split_at_sheet,
    fft2,
    ifft,
)

_INV_4PI = 1.0 / (4.0 * math.pi)
_MAX_KERNEL_GROUPS = 24
CELLS_PER_GAP = 0.2  # largest cell as a part of the distance between the copper and the map
_HEIGHT_ROUND = 12
_KERNEL_BYTES = 800e6  # memory for kept kernels; the kernels that do not fit are built again for each line
_CELL_BYTES = 40  # one complex number in a list


def _divisor_for_cell(d_pt: float, cell_max: float) -> int:
    """Return the smallest integer m >= 1 such that d_pt / m <= cell_max (within float rounding)."""
    tol = cell_max * 1e-12
    m = max(1, int(math.ceil(d_pt / cell_max - 1e-12)))
    while m > 1 and d_pt / (m - 1) <= cell_max + tol:
        m -= 1
    while d_pt / m > cell_max + tol:
        m += 1
    return m


def _min_zmin_for_axis(span_map: float, span_src: float, d_pt: float, max_size: int) -> Tuple[float, int]:
    """Estimate the smallest Zmin (and largest divisor m, or 0) that fits max_size."""
    usable = max(1, max_size - 6)
    cell_needed = max(span_map + span_src, d_pt) / usable
    if d_pt < cell_needed:
        return cell_needed / CELLS_PER_GAP, 0
    m_max = max(1, int(math.floor(d_pt / cell_needed)))
    return d_pt / m_max / CELLS_PER_GAP, m_max


def _ifft2_columns(grid: Sequence[Sequence[complex]], columns: Sequence[int]) -> List[List[complex]]:
    """Return only the named columns of ifft2(grid)."""
    rows = [ifft(row) for row in grid]
    return [list(row) for row in zip(*(ifft([row[c] for row in rows]) for c in columns))]


def _unpack_real_pair_fft(
    f_ab: List[List[complex]],
    nx: int,
    ny: int,
) -> Tuple[List[List[complex]], List[List[complex]]]:
    """Recover FFTs of real arrays A and B from fft2(A + 1j * B)."""
    fa: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    fb: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    for j in range(ny):
        mj = (ny - j) if j else 0
        row = f_ab[j]
        mrow = f_ab[mj]
        oa = fa[j]
        ob = fb[j]
        a0 = row[0]
        b0 = mrow[0].conjugate()
        oa[0] = 0.5 * (a0 + b0)
        ob[0] = -0.5j * (a0 - b0)
        for i in range(1, nx):
            u = row[i]
            v = mrow[nx - i].conjugate()
            oa[i] = 0.5 * (u + v)
            ob[i] = -0.5j * (u - v)
    return fa, fb


def _horizontal_kernel_ffts(
    nx: int,
    ny: int,
    dx: float,
    dy: float,
    kx_min: int,
    kx_max: int,
    ky_min: int,
    ky_max: int,
    z: float,
    h: float,
    with_sheet: bool,
) -> Tuple[List[List[complex]], List[List[complex]], List[List[complex]]]:
    """Build FFTs of the real-space horizontal Biot-Savart kernels (Kx, Ky, Kz)."""
    kxy_grid: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    kz_grid: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    zm = z - h
    zm2 = zm * zm
    inv_4pi = _INV_4PI
    sqrt = math.sqrt
    xs = [kx * dx for kx in range(kx_min, kx_max + 1)]
    x_idx = [kx % nx for kx in range(kx_min, kx_max + 1)]
    x_sq = [x * x for x in xs]

    if with_sheet:
        zp = z + h
        zp2 = zp * zp
        for ky in range(ky_min, ky_max + 1):
            y = ky * dy
            y2 = y * y
            ym2 = y2 + zm2
            yp2 = y2 + zp2
            r_xy = kxy_grid[ky % ny]
            r_z = kz_grid[ky % ny]
            for ix, x, x2 in zip(x_idx, xs, x_sq):
                rm = sqrt(x2 + ym2)
                sm = inv_4pi / (x2 + ym2) / rm
                rp = sqrt(x2 + yp2)
                sp = inv_4pi / (x2 + yp2) / rp
                diff = sm - sp
                r_xy[ix] = complex(x * diff, y * diff)
                r_z[ix] = zm * sm - zp * sp
    else:
        for ky in range(ky_min, ky_max + 1):
            y = ky * dy
            ym2 = y * y + zm2
            r_xy = kxy_grid[ky % ny]
            r_z = kz_grid[ky % ny]
            for ix, x, x2 in zip(x_idx, xs, x_sq):
                rm2 = x2 + ym2
                sm = inv_4pi / (rm2 * sqrt(rm2))
                r_xy[ix] = complex(x * sm, y * sm)
                r_z[ix] = zm * sm

    fk_x, fk_y = _unpack_real_pair_fft(fft2(kxy_grid), nx, ny)
    fk_z = fft2(kz_grid)
    return fk_x, fk_y, fk_z


def _vertical_kernel_ffts(
    nx: int,
    ny: int,
    dx: float,
    dy: float,
    kx_min: int,
    kx_max: int,
    ky_min: int,
    ky_max: int,
    z: float,
    z1: float,
    z2: float,
    with_sheet: bool,
) -> Tuple[List[List[complex]], List[List[complex]]]:
    """Build FFTs of the real-space vertical Biot-Savart kernels (Kvx, Kvy) for z1 <= z2 < z."""
    kxy_grid: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    d1 = z - z1
    d2 = z - z2
    d1_sq = d1 * d1
    d2_sq = d2 * d2
    diff_num = d1_sq - d2_sq
    inv_4pi = _INV_4PI
    sqrt = math.sqrt
    xs = [kx * dx for kx in range(kx_min, kx_max + 1)]
    x_idx = [kx % nx for kx in range(kx_min, kx_max + 1)]
    x_sq = [x * x for x in xs]

    if with_sheet:
        # Image runs from -z1 to -z2 with -I, equal to -z2 to -z1 with +I.
        e1 = z + z2
        e2 = z + z1
        e1_sq = e1 * e1
        e2_sq = e2 * e2
        ediff_num = e1_sq - e2_sq
        for ky in range(ky_min, ky_max + 1):
            y = ky * dy
            y2 = y * y
            r_xy = kxy_grid[ky % ny]
            for ix, x, x2 in zip(x_idx, xs, x_sq):
                rho2 = x2 + y2
                if rho2 == 0.0:
                    continue
                # Cancellation-free form: (1/rho^2)*(d1/R1 - d2/R2) = (d1^2 - d2^2) / (R1 R2 (d1 R2 + d2 R1)).
                ra = sqrt(rho2 + d1_sq)
                rb = sqrt(rho2 + d2_sq)
                g = diff_num / (ra * rb * (d1 * rb + d2 * ra))
                ea = sqrt(rho2 + e1_sq)
                eb = sqrt(rho2 + e2_sq)
                g += ediff_num / (ea * eb * (e1 * eb + e2 * ea))
                s = g * inv_4pi
                r_xy[ix] = complex(-y * s, x * s)
    else:
        for ky in range(ky_min, ky_max + 1):
            y = ky * dy
            y2 = y * y
            r_xy = kxy_grid[ky % ny]
            for ix, x, x2 in zip(x_idx, xs, x_sq):
                rho2 = x2 + y2
                if rho2 == 0.0:
                    continue
                ra = sqrt(rho2 + d1_sq)
                rb = sqrt(rho2 + d2_sq)
                s = (diff_num / (ra * rb * (d1 * rb + d2 * ra))) * inv_4pi
                r_xy[ix] = complex(-y * s, x * s)

    return _unpack_real_pair_fft(fft2(kxy_grid), nx, ny)


def _entry_bytes(key: tuple, entry: tuple) -> int:
    """Return the memory of one kept kernel: its key starts with nx, ny and its arrays follow four limits."""
    return key[0] * key[1] * _CELL_BYTES * (len(entry) - 4)


class FieldMap:
    """The field at the height z over a rectangle of points. Keeps its kernels, so the next spectrum line is faster."""

    def __init__(self, points: SheetGrid, z: float, rs: Optional[float] = None) -> None:
        if rs is not None and rs < 0.0:
            raise ValueError("Sheet resistance must be non-negative.")
        if rs is not None and z <= 0.0:
            raise ValueError("Probe height z must be positive.")
        self.points = points
        self.z = float(z)
        self.rs = None if rs is None else float(rs)
        self._h_cache: Dict[
            Tuple[int, int, float, float, bool, float],
            Tuple[int, int, int, int, List[List[complex]], List[List[complex]], List[List[complex]]],
        ] = {}
        self._v_cache: Dict[
            Tuple[int, int, float, float, bool, float, float],
            Tuple[int, int, int, int, List[List[complex]], List[List[complex]]],
        ] = {}

    def _keep(self, cache: dict, key: tuple, entry: tuple) -> None:
        """Keep a kernel when it fits in the memory limit. Kernels of another grid make room first."""
        cache.pop(key, None)
        if self._kernel_bytes() + _entry_bytes(key, entry) > _KERNEL_BYTES:
            for old in (self._h_cache, self._v_cache):
                for k in [k for k in old if k[:4] != key[:4]]:
                    del old[k]
            if self._kernel_bytes() + _entry_bytes(key, entry) > _KERNEL_BYTES:
                return
        cache[key] = entry

    def _kernel_bytes(self) -> int:
        return sum(_entry_bytes(k, e) for cache in (self._h_cache, self._v_cache) for k, e in cache.items())

    def _get_h_kernels(
        self,
        nx: int,
        ny: int,
        dx: float,
        dy: float,
        kx_min: int,
        kx_max: int,
        ky_min: int,
        ky_max: int,
        h: float,
        with_sheet: bool,
    ) -> Tuple[List[List[complex]], List[List[complex]], List[List[complex]]]:
        key = (nx, ny, dx, dy, with_sheet, h)
        cached = self._h_cache.get(key)
        if cached is not None:
            lo_x, hi_x, lo_y, hi_y, fk_x, fk_y, fk_z = cached
            if lo_x <= kx_min and kx_max <= hi_x and lo_y <= ky_min and ky_max <= hi_y:
                return fk_x, fk_y, fk_z
        fk_x, fk_y, fk_z = _horizontal_kernel_ffts(
            nx, ny, dx, dy, kx_min, kx_max, ky_min, ky_max, self.z, h, with_sheet
        )
        self._keep(self._h_cache, key, (kx_min, kx_max, ky_min, ky_max, fk_x, fk_y, fk_z))
        return fk_x, fk_y, fk_z

    def _get_v_kernels(
        self,
        nx: int,
        ny: int,
        dx: float,
        dy: float,
        kx_min: int,
        kx_max: int,
        ky_min: int,
        ky_max: int,
        z1: float,
        z2: float,
        with_sheet: bool,
    ) -> Tuple[List[List[complex]], List[List[complex]]]:
        key = (nx, ny, dx, dy, with_sheet, z1, z2)
        cached = self._v_cache.get(key)
        if cached is not None:
            lo_x, hi_x, lo_y, hi_y, fk_x, fk_y = cached
            if lo_x <= kx_min and kx_max <= hi_x and lo_y <= ky_min and ky_max <= hi_y:
                return fk_x, fk_y
        fk_x, fk_y = _vertical_kernel_ffts(
            nx, ny, dx, dy, kx_min, kx_max, ky_min, ky_max, self.z, z1, z2, with_sheet
        )
        self._keep(self._v_cache, key, (kx_min, kx_max, ky_min, ky_max, fk_x, fk_y))
        return fk_x, fk_y

    def field(self, segments: Sequence[Segment], freq: float = 0.0) -> PlaneField:
        """Return the total magnetic field (Hx, Hy, Hz) in A/m on points at height z."""
        if freq < 0.0:
            raise ValueError("Frequency must be non-negative.")

        pts = self.points
        nx_p = pts.nx
        ny_p = pts.ny
        z_map = self.z
        with_sheet = self.rs is not None

        if with_sheet:
            split_segs = _split_at_sheet(segments)
        else:
            split_segs = list(segments)

        # Every segment must lie strictly below the map plane.
        for seg in split_segs:
            if seg.start[2] >= z_map or seg.end[2] >= z_map:
                raise ValueError("The map must be above all copper and parts.")

        hx_out: List[List[complex]] = [[0j] * nx_p for _ in range(ny_p)]
        hy_out: List[List[complex]] = [[0j] * nx_p for _ in range(ny_p)]
        hz_out: List[List[complex]] = [[0j] * nx_p for _ in range(ny_p)]

        # Group segments for the direct (plus image when rs is set) field.
        h_groups: Dict[float, List[Tuple[float, float, float, float, complex, float]]] = {}
        v_groups: Dict[Tuple[float, float], List[Tuple[float, float, complex]]] = {}
        direct_segs: List[Segment] = []
        max_z_work: Optional[float] = None

        for seg in split_segs:
            cur = complex(seg.current)
            if cur == 0.0:
                continue
            x1, y1, z1 = seg.start
            x2, y2, z2 = seg.end
            # A segment on or below the sheet cancels identically with its image.
            if with_sheet and z1 <= 0.0 and z2 <= 0.0:
                continue
            top = z1 if z1 >= z2 else z2
            if max_z_work is None or top > max_z_work:
                max_z_work = top
            lx = x2 - x1
            ly = y2 - y1
            if z1 == z2:
                if lx == 0.0 and ly == 0.0:
                    continue
                h_key = round(z1, _HEIGHT_ROUND)
                h_groups.setdefault(h_key, []).append((x1, y1, lx, ly, cur, float(seg.width)))
            elif lx == 0.0 and ly == 0.0:
                if z1 < z2:
                    v_key = (round(z1, _HEIGHT_ROUND), round(z2, _HEIGHT_ROUND))
                    v_cur = cur
                else:
                    v_key = (round(z2, _HEIGHT_ROUND), round(z1, _HEIGHT_ROUND))
                    v_cur = -cur
                v_groups.setdefault(v_key, []).append((x1, y1, v_cur))
            else:
                direct_segs.append(seg)

        # Keep at most 24 horizontal heights and 24 vertical groups on the FFT grid.
        if len(h_groups) > _MAX_KERNEL_GROUPS:
            ordered_h = sorted(h_groups.items(), key=lambda kv: len(kv[1]), reverse=True)
            h_groups = dict(ordered_h[:_MAX_KERNEL_GROUPS])
            for h_val, seg_list in ordered_h[_MAX_KERNEL_GROUPS:]:
                for x1, y1, lx, ly, cur, width in seg_list:
                    direct_segs.append(Segment((x1, y1, h_val), (x1 + lx, y1 + ly, h_val), cur, width=width))

        if len(v_groups) > _MAX_KERNEL_GROUPS:
            ordered_v = sorted(v_groups.items(), key=lambda kv: len(kv[1]), reverse=True)
            v_groups = dict(ordered_v[:_MAX_KERNEL_GROUPS])
            for (z1_v, z2_v), seg_list in ordered_v[_MAX_KERNEL_GROUPS:]:
                for x1, y1, cur in seg_list:
                    direct_segs.append(Segment((x1, y1, z1_v), (x1, y1, z2_v), cur))

        note_parts: List[str] = []
        if h_groups or v_groups:
            assert max_z_work is not None
            z_min = z_map - max_z_work
            cell_max = CELLS_PER_GAP * z_min
            m = _divisor_for_cell(pts.dx, cell_max)
            n = _divisor_for_cell(pts.dy, cell_max)
            dx = pts.dx / m
            dy = pts.dy / n
            half_cell = 0.5 * (dx if dx < dy else dy)

            # Source bounding box, including filament spread of wide strips.
            sx_min = math.inf
            sx_max = -math.inf
            sy_min = math.inf
            sy_max = -math.inf
            hypot = math.hypot
            for seg_list in h_groups.values():
                for x1, y1, lx, ly, _cur, width in seg_list:
                    x2 = x1 + lx
                    y2 = y1 + ly
                    if width > half_cell:
                        seg_len = hypot(lx, ly)
                        px_pad = abs(-ly / seg_len) * 0.5 * width
                        py_pad = abs(lx / seg_len) * 0.5 * width
                    else:
                        px_pad = 0.0
                        py_pad = 0.0
                    lo_x = (x1 if x1 < x2 else x2) - px_pad
                    hi_x = (x1 if x1 > x2 else x2) + px_pad
                    lo_y = (y1 if y1 < y2 else y2) - py_pad
                    hi_y = (y1 if y1 > y2 else y2) + py_pad
                    if lo_x < sx_min:
                        sx_min = lo_x
                    if hi_x > sx_max:
                        sx_max = hi_x
                    if lo_y < sy_min:
                        sy_min = lo_y
                    if hi_y > sy_max:
                        sy_max = hi_y
            for seg_list in v_groups.values():
                for x1, y1, _cur in seg_list:
                    if x1 < sx_min:
                        sx_min = x1
                    if x1 > sx_max:
                        sx_max = x1
                    if y1 < sy_min:
                        sy_min = y1
                    if y1 > sy_max:
                        sy_max = y1

            inv_dx = 1.0 / dx
            inv_dy = 1.0 / dy
            floor = math.floor
            is_min = floor((sx_min - pts.x0) * inv_dx) - 2
            is_max = floor((sx_max - pts.x0) * inv_dx) + 2
            js_min = floor((sy_min - pts.y0) * inv_dy) - 2
            js_max = floor((sy_max - pts.y0) * inv_dy) + 2

            map_max_i = (nx_p - 1) * m
            map_max_j = (ny_p - 1) * n
            kx_min = -is_max
            kx_max = map_max_i - is_min
            ky_min = -js_max
            ky_max = map_max_j - js_min
            nx = _next_power_of_two(kx_max - kx_min + 1)
            ny = _next_power_of_two(ky_max - ky_min + 1)

            if nx > MAX_GRID_SIZE or ny > MAX_GRID_SIZE:
                zx_need, mx_max = _min_zmin_for_axis((nx_p - 1) * pts.dx, sx_max - sx_min, pts.dx, MAX_GRID_SIZE)
                zy_need, my_max = _min_zmin_for_axis((ny_p - 1) * pts.dy, sy_max - sy_min, pts.dy, MAX_GRID_SIZE)
                zmin_need = max(zx_need, zy_need)
                z_need = max_z_work + zmin_need
                msg = (
                    "Required convolution grid %d x %d exceeds maximum %d x %d for Zmin = %.4g m; "
                    "use z >= %.4g m (Zmin >= %.4g m)."
                    % (nx, ny, MAX_GRID_SIZE, MAX_GRID_SIZE, z_min, z_need, zmin_need)
                )
                if mx_max == 0 or my_max == 0:
                    msg += " The map spacing dx/dy is also too fine for this span."
                raise ValueError(msg)

            hx_f: List[List[complex]] = [[0j] * nx for _ in range(ny)]
            hy_f: List[List[complex]] = [[0j] * nx for _ in range(ny)]
            hz_f: List[List[complex]] = [[0j] * nx for _ in range(ny)]
            x0 = pts.x0
            y0 = pts.y0
            ceil = math.ceil

            for h, seg_list in h_groups.items():
                jx: List[List[complex]] = [[0j] * nx for _ in range(ny)]
                jy: List[List[complex]] = [[0j] * nx for _ in range(ny)]
                for x1, y1, lx, ly, cur, width in seg_list:
                    seg_len = hypot(lx, ly)
                    ms = int(ceil(seg_len / half_cell))
                    if ms < 1:
                        ms = 1
                    inv_ms = 1.0 / ms
                    du_step = lx * inv_ms * inv_dx
                    dv_step = ly * inv_ms * inv_dy
                    base_u = (x1 - x0) * inv_dx + 0.5 * du_step
                    base_v = (y1 - y0) * inv_dy + 0.5 * dv_step

                    if width > half_cell:
                        nw = int(ceil(width / half_cell))
                        if nw < 2:
                            nw = 2
                        inv_nw = 1.0 / nw
                        f_cur = cur * inv_nw
                        wx = f_cur * (lx * inv_ms)
                        wy = f_cur * (ly * inv_ms)
                        nx_u = (-ly / seg_len) * inv_dx
                        ny_u = (lx / seg_len) * inv_dy
                        filaments = range(nw)
                    else:
                        nw = 1
                        wx = cur * (lx * inv_ms)
                        wy = cur * (ly * inv_ms)
                        nx_u = 0.0
                        ny_u = 0.0
                        filaments = range(1)

                    has_x = wx != 0.0
                    has_y = wy != 0.0
                    for f_idx in filaments:
                        if nw > 1:
                            off = ((f_idx + 0.5) / nw - 0.5) * width
                            u = base_u + nx_u * off
                            v = base_v + ny_u * off
                        else:
                            u = base_u
                            v = base_v
                        for _ in range(ms):
                            i0 = floor(u)
                            j0 = floor(v)
                            fx = u - i0
                            gx = 1.0 - fx
                            fgx = fx * gx
                            wx0 = -0.5 * gx * fgx
                            wx1 = 1.0 - fx * fx * (2.5 - 1.5 * fx)
                            wx2 = 1.0 - gx * gx * (2.5 - 1.5 * gx)
                            wx3 = -0.5 * fx * fgx

                            fy = v - j0
                            gy = 1.0 - fy
                            fgy = fy * gy
                            wy0 = -0.5 * gy * fgy
                            wy1 = 1.0 - fy * fy * (2.5 - 1.5 * fy)
                            wy2 = 1.0 - gy * gy * (2.5 - 1.5 * gy)
                            wy3 = -0.5 * fy * fgy

                            ia = i0 - 1 - is_min
                            ib = ia + 1
                            ic = ia + 2
                            id_ = ia + 3
                            ja = j0 - 1 - js_min

                            if has_x and has_y:
                                rx = jx[ja]
                                ry = jy[ja]
                                cx = wx * wy0
                                cy = wy * wy0
                                rx[ia] += cx * wx0; ry[ia] += cy * wx0
                                rx[ib] += cx * wx1; ry[ib] += cy * wx1
                                rx[ic] += cx * wx2; ry[ic] += cy * wx2
                                rx[id_] += cx * wx3; ry[id_] += cy * wx3

                                rx = jx[ja + 1]
                                ry = jy[ja + 1]
                                cx = wx * wy1
                                cy = wy * wy1
                                rx[ia] += cx * wx0; ry[ia] += cy * wx0
                                rx[ib] += cx * wx1; ry[ib] += cy * wx1
                                rx[ic] += cx * wx2; ry[ic] += cy * wx2
                                rx[id_] += cx * wx3; ry[id_] += cy * wx3

                                rx = jx[ja + 2]
                                ry = jy[ja + 2]
                                cx = wx * wy2
                                cy = wy * wy2
                                rx[ia] += cx * wx0; ry[ia] += cy * wx0
                                rx[ib] += cx * wx1; ry[ib] += cy * wx1
                                rx[ic] += cx * wx2; ry[ic] += cy * wx2
                                rx[id_] += cx * wx3; ry[id_] += cy * wx3

                                rx = jx[ja + 3]
                                ry = jy[ja + 3]
                                cx = wx * wy3
                                cy = wy * wy3
                                rx[ia] += cx * wx0; ry[ia] += cy * wx0
                                rx[ib] += cx * wx1; ry[ib] += cy * wx1
                                rx[ic] += cx * wx2; ry[ic] += cy * wx2
                                rx[id_] += cx * wx3; ry[id_] += cy * wx3
                            elif has_x:
                                for jj, wyg in ((ja, wy0), (ja + 1, wy1), (ja + 2, wy2), (ja + 3, wy3)):
                                    rx = jx[jj]
                                    cx = wx * wyg
                                    rx[ia] += cx * wx0
                                    rx[ib] += cx * wx1
                                    rx[ic] += cx * wx2
                                    rx[id_] += cx * wx3
                            else:
                                for jj, wyg in ((ja, wy0), (ja + 1, wy1), (ja + 2, wy2), (ja + 3, wy3)):
                                    ry = jy[jj]
                                    cy = wy * wyg
                                    ry[ia] += cy * wx0
                                    ry[ib] += cy * wx1
                                    ry[ic] += cy * wx2
                                    ry[id_] += cy * wx3
                            u += du_step
                            v += dv_step

                fk_x, fk_y, fk_z = self._get_h_kernels(
                    nx, ny, dx, dy, kx_min, kx_max, ky_min, ky_max, h, with_sheet
                )
                sjx = fft2(jx)
                sjy = fft2(jy)
                for j in range(ny):
                    ax = hx_f[j]
                    ay = hy_f[j]
                    az = hz_f[j]
                    rx = sjx[j]
                    ry = sjy[j]
                    kx = fk_x[j]
                    ky = fk_y[j]
                    kz = fk_z[j]
                    for i in range(nx):
                        vx = rx[i]
                        vy = ry[i]
                        vz = kz[i]
                        ax[i] += vy * vz
                        ay[i] -= vx * vz
                        az[i] += vx * ky[i] - vy * kx[i]

            for (z1_v, z2_v), seg_list in v_groups.items():
                jv: List[List[complex]] = [[0j] * nx for _ in range(ny)]
                for x1, y1, cur in seg_list:
                    u = (x1 - x0) * inv_dx
                    v = (y1 - y0) * inv_dy
                    i0 = floor(u)
                    j0 = floor(v)
                    fx = u - i0
                    gx = 1.0 - fx
                    fgx = fx * gx
                    wx0 = -0.5 * gx * fgx
                    wx1 = 1.0 - fx * fx * (2.5 - 1.5 * fx)
                    wx2 = 1.0 - gx * gx * (2.5 - 1.5 * gx)
                    wx3 = -0.5 * fx * fgx

                    fy = v - j0
                    gy = 1.0 - fy
                    fgy = fy * gy
                    wy0 = -0.5 * gy * fgy
                    wy1 = 1.0 - fy * fy * (2.5 - 1.5 * fy)
                    wy2 = 1.0 - gy * gy * (2.5 - 1.5 * gy)
                    wy3 = -0.5 * fy * fgy

                    ia = i0 - 1 - is_min
                    ib = ia + 1
                    ic = ia + 2
                    id_ = ia + 3
                    ja = j0 - 1 - js_min
                    for jj, wyg in ((ja, wy0), (ja + 1, wy1), (ja + 2, wy2), (ja + 3, wy3)):
                        rv = jv[jj]
                        cv = cur * wyg
                        rv[ia] += cv * wx0
                        rv[ib] += cv * wx1
                        rv[ic] += cv * wx2
                        rv[id_] += cv * wx3

                fvx, fvy = self._get_v_kernels(
                    nx, ny, dx, dy, kx_min, kx_max, ky_min, ky_max, z1_v, z2_v, with_sheet
                )
                sjv = fft2(jv)
                for j in range(ny):
                    ax = hx_f[j]
                    ay = hy_f[j]
                    rv = sjv[j]
                    kx = fvx[j]
                    ky = fvy[j]
                    for i in range(nx):
                        vv = rv[i]
                        ax[i] += vv * kx[i]
                        ay[i] += vv * ky[i]

            qx_idx = [(ip * m - is_min) % nx for ip in range(nx_p)]
            hx_all = _ifft2_columns(hx_f, qx_idx)
            hy_all = _ifft2_columns(hy_f, qx_idx)
            hz_all = _ifft2_columns(hz_f, qx_idx)
            for jp in range(ny_p):
                qy = (jp * n - js_min) % ny
                src_x = hx_all[qy]
                src_y = hy_all[qy]
                src_z = hz_all[qy]
                dst_x = hx_out[jp]
                dst_y = hy_out[jp]
                dst_z = hz_out[jp]
                dst_x[:] = src_x
                dst_y[:] = src_y
                dst_z[:] = src_z
            note_parts.append("Field grid %d x %d, cell %.4g x %.4g m." % (nx, ny, dx, dy))
        else:
            note_parts.append("Field grid unused.")

        # Direct fallback for slanted segments and rare heights/groups.
        if direct_segs:
            xs = pts.x_coords()
            ys = pts.y_coords()
            map_pts = [(x, y, z_map) for y in ys for x in xs]
            if with_sheet:
                eval_segs = list(direct_segs)
                for seg in direct_segs:
                    eval_segs.append(
                        Segment(
                            start=(seg.start[0], seg.start[1], -abs(seg.start[2])),
                            end=(seg.end[0], seg.end[1], -abs(seg.end[2])),
                            current=-seg.current,
                            r0=seg.r0,
                            width=seg.width,
                        )
                    )
            else:
                eval_segs = direct_segs
            vals = segment_field(map_pts, eval_segs)
            idx = 0
            for jp in range(ny_p):
                dx_row = hx_out[jp]
                dy_row = hy_out[jp]
                dz_row = hz_out[jp]
                for ip in range(nx_p):
                    vx, vy, vz = vals[idx]
                    dx_row[ip] += vx
                    dy_row[ip] += vy
                    dz_row[ip] += vz
                    idx += 1

        rest_skipped = True
        if with_sheet:
            assert self.rs is not None
            rest = _plane_rest_part(split_segs, self.rs, freq, pts, z_map)
            rest_skipped = rest.rest_skipped
            if not rest_skipped:
                for jp in range(ny_p):
                    dx_row = hx_out[jp]
                    dy_row = hy_out[jp]
                    dz_row = hz_out[jp]
                    rx_row = rest.hx[jp]
                    ry_row = rest.hy[jp]
                    rz_row = rest.hz[jp]
                    for ip in range(nx_p):
                        dx_row[ip] += rx_row[ip]
                        dy_row[ip] += ry_row[ip]
                        dz_row[ip] += rz_row[ip]
            if rest.note:
                note_parts.append(rest.note)

        return PlaneField(
            hx=hx_out,
            hy=hy_out,
            hz=hz_out,
            rest_skipped=rest_skipped,
            note=" ".join(note_parts),
        )
