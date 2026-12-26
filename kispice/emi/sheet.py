"""Pure-Python 1D/2D FFT and thin conductive sheet current and field solver."""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Sequence, Tuple

from .field import MU0, Segment, segment_field

COPPER_RHO = 1.72e-8  # ohm m at 20 degC
MAX_GRID_SIZE = 1024
REST_SKIP_THRESHOLD = 0.002
LOW_FREQUENCY_NOTE = "Low frequency for this plane: the field is about 1 % exact."
LOW_FREQUENCY = 0.25  # |1 + T| at the wavelength of the rest grid; above it the error can pass 0.3 %

_BITREV_CACHE: Dict[int, List[int]] = {}
_TWIDDLE_CACHE: Dict[Tuple[int, bool], List[List[complex]]] = {}


def _is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def _next_power_of_two(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _bitrev_table(n: int) -> List[int]:
    table = _BITREV_CACHE.get(n)
    if table is not None:
        return table
    bits = n.bit_length() - 1
    table = [0] * n
    for i in range(n):
        rev = 0
        x = i
        for _ in range(bits):
            rev = (rev << 1) | (x & 1)
            x >>= 1
        table[i] = rev
    _BITREV_CACHE[n] = table
    return table


def _twiddle_tables(n: int, inverse: bool) -> List[List[complex]]:
    key = (n, inverse)
    cached = _TWIDDLE_CACHE.get(key)
    if cached is not None:
        return cached
    sign = 1.0 if inverse else -1.0
    stages: List[List[complex]] = []
    size = 2
    while size <= n:
        half = size >> 1
        step = sign * 2.0 * math.pi / size
        stages.append([cmath.exp(1j * step * k) for k in range(half)])
        size <<= 1
    _TWIDDLE_CACHE[key] = stages
    return stages


def _fft_1d(values: Sequence[complex], inverse: bool) -> List[complex]:
    n = len(values)
    if not _is_power_of_two(n):
        raise ValueError("FFT length must be a power of 2, got %d." % n)
    if n == 1:
        return [complex(values[0])]
    bitrev = _bitrev_table(n)
    data = [complex(values[i]) for i in bitrev]
    stages = _twiddle_tables(n, inverse)
    size = 2
    for twiddles in stages:
        half = size >> 1
        if half == 1:
            for start in range(0, n, 2):
                u = data[start]
                v = data[start + 1]
                data[start] = u + v
                data[start + 1] = u - v
        elif half == 2:
            w1 = twiddles[1]
            for start in range(0, n, 4):
                u0 = data[start]
                v0 = data[start + 2]
                data[start] = u0 + v0
                data[start + 2] = u0 - v0
                u1 = data[start + 1]
                v1 = w1 * data[start + 3]
                data[start + 1] = u1 + v1
                data[start + 3] = u1 - v1
        else:
            for k in range(half):
                w = twiddles[k]
                for idx in range(k, n, size):
                    j = idx + half
                    u = data[idx]
                    v = w * data[j]
                    data[idx] = u + v
                    data[j] = u - v
        size <<= 1
    if inverse:
        inv_n = 1.0 / n
        return [x * inv_n for x in data]
    return data


def fft(values: Sequence[complex]) -> List[complex]:
    """Iterative radix-2 forward FFT for power-of-two lengths."""
    return _fft_1d(values, False)


def ifft(values: Sequence[complex]) -> List[complex]:
    """Iterative radix-2 inverse FFT for power-of-two lengths."""
    return _fft_1d(values, True)


def fft2(grid: Sequence[Sequence[complex]]) -> List[List[complex]]:
    """Forward 2D FFT of a power-of-two rectangular grid (rows of complex values)."""
    rows = [_fft_1d(row, False) if any(row) else list(row) for row in grid]
    cols = [_fft_1d(col, False) for col in zip(*rows)]
    return [list(row) for row in zip(*cols)]


def ifft2(grid: Sequence[Sequence[complex]]) -> List[List[complex]]:
    """Inverse 2D FFT of a power-of-two rectangular grid (rows of complex values)."""
    rows = [_fft_1d(row, True) for row in grid]
    cols = [_fft_1d(col, True) for col in zip(*rows)]
    return [list(row) for row in zip(*cols)]


def sheet_resistance(thickness: float, rho: float = COPPER_RHO) -> float:
    """Return thin-sheet resistance Rs = rho / thickness in ohm per square."""
    if thickness <= 0.0:
        raise ValueError("Sheet thickness must be positive.")
    return float(rho) / float(thickness)


@dataclass(frozen=True)
class SheetGrid:
    """Uniform 2D grid on z = 0 with cell sizes (dx, dy) and origin (x0, y0) at cell (0, 0)."""

    nx: int
    ny: int
    dx: float
    dy: float
    x0: float = 0.0
    y0: float = 0.0

    def __post_init__(self) -> None:
        if not (_is_power_of_two(self.nx) and _is_power_of_two(self.ny)):
            raise ValueError("Grid dimensions must be powers of 2, got (%d, %d)." % (self.nx, self.ny))
        if self.nx > MAX_GRID_SIZE or self.ny > MAX_GRID_SIZE:
            raise ValueError("Grid size (%d, %d) exceeds maximum %d x %d." % (self.nx, self.ny, MAX_GRID_SIZE, MAX_GRID_SIZE))
        if self.dx <= 0.0 or self.dy <= 0.0:
            raise ValueError("Grid cell sizes must be positive.")

    @property
    def lx(self) -> float:
        return self.nx * self.dx

    @property
    def ly(self) -> float:
        return self.ny * self.dy

    def x_coords(self) -> List[float]:
        return [self.x0 + i * self.dx for i in range(self.nx)]

    def y_coords(self) -> List[float]:
        return [self.y0 + j * self.dy for j in range(self.ny)]


def make_grid(
    segments: Sequence[Segment],
    probe_bounds: Tuple[float, float, float, float],
    height: Optional[float] = None,
    max_size: int = MAX_GRID_SIZE,
) -> SheetGrid:
    """Choose a zero-padded power-of-two grid for segments and probe_bounds (xmin, xmax, ymin, ymax).

    The grid spans at least 2 times the extent of the segments and probe area, with at least
    3 cells per height. Refuses grids larger than max_size x max_size (default 1024 x 1024).
    """
    xmin, xmax, ymin, ymax = probe_bounds
    heights: List[float] = []
    for seg in segments:
        xmin = min(xmin, seg.start[0], seg.end[0])
        xmax = max(xmax, seg.start[0], seg.end[0])
        ymin = min(ymin, seg.start[1], seg.end[1])
        ymax = max(ymax, seg.start[1], seg.end[1])
        if seg.start[2] > 0.0:
            heights.append(seg.start[2])
        if seg.end[2] > 0.0:
            heights.append(seg.end[2])
    if height is None:
        if not heights:
            raise ValueError("Cannot choose cell size without a positive segment height.")
        height = min(heights)
    if height <= 0.0:
        raise ValueError("Height must be positive.")
    cell = height / 3.0
    span_x = max(xmax - xmin, cell) * 2.0
    span_y = max(ymax - ymin, cell) * 2.0
    nx = max(8, _next_power_of_two(int(math.ceil(span_x / cell))))
    ny = max(8, _next_power_of_two(int(math.ceil(span_y / cell))))
    if nx > max_size or ny > max_size:
        raise ValueError(
            "Required grid %d x %d exceeds maximum %d x %d for height %.3g m and span %.3g x %.3g m."
            % (nx, ny, max_size, max_size, height, span_x, span_y)
        )
    cx = 0.5 * (xmin + xmax)
    cy = 0.5 * (ymin + ymax)
    x0 = cx - 0.5 * nx * cell
    y0 = cy - 0.5 * ny * cell
    return SheetGrid(nx=nx, ny=ny, dx=cell, dy=cell, x0=x0, y0=y0)


def _wavenumbers(n: int, d: float) -> List[float]:
    scale = 2.0 * math.pi / (n * d)
    half = n // 2
    return [(i if i < half else i - n) * scale for i in range(n)]


def _segment_exp_integral(z1: float, z2: float, k_mag: float, kdotl: float) -> complex:
    """Compute integral_0^1 exp(-k_mag * (z1 + t*(z2-z1)) - j * t * kdotl) dt."""
    a = complex(k_mag * (z2 - z1), kdotl)
    base = math.exp(-k_mag * min(z1, z2))
    if z1 <= z2:
        start = base
        if abs(a) < 1e-6:
            return start * (1.0 - 0.5 * a + (a * a) / 6.0)
        return start * (1.0 - cmath.exp(-a)) / a
    # Evaluate from the smaller z end to avoid exp(+large).
    b = complex(k_mag * (z1 - z2), -kdotl)
    start = base
    if abs(b) < 1e-6:
        return start * (1.0 - 0.5 * b + (b * b) / 6.0)
    return start * (1.0 - cmath.exp(-b)) / b


def _split_at_sheet(segments: Sequence[Segment]) -> List[Segment]:
    """Cut each segment that goes through z = 0 into the part above and the part below."""
    out: List[Segment] = []
    for seg in segments:
        z1, z2 = seg.start[2], seg.end[2]
        if min(z1, z2) < 0.0 < max(z1, z2):
            part = z1 / (z1 - z2)
            middle = (seg.start[0] + part * (seg.end[0] - seg.start[0]), seg.start[1] + part * (seg.end[1] - seg.start[1]), 0.0)
            out += [replace(seg, end=middle), replace(seg, start=middle)]
        else:
            out.append(seg)
    return out


def sheet_current(
    segments: Sequence[Segment],
    rs: float,
    freq: float,
    grid: SheetGrid,
    via_tol: Optional[float] = None,
) -> Tuple[List[List[complex]], List[List[complex]]]:
    """Compute sheet current density (Kx, Ky) in A/m on grid at z = 0.

    Time factor is exp(+j w t) with w = 2 pi freq.

    Transverse part (from horizontal segments via external vector potential at z = 0):
        K_T(k) = -j w A_ext,T(k) / (Rs + j w mu0 / (2 |k|))
    Longitudinal part (from vertical segments / vias ending on z = 0):
        j k . K_L(k) = J_inj(k), with K_L parallel to k.
    A segment that goes through the sheet brings no current into it: its part above and its part below cancel.

    The k = 0 term is set to 0 because the infinite sheet inductive impedance
    j w mu0 / (2 |k|) diverges at k = 0 (a uniform current spreads over infinite area
    and vanishes), and potential flow determines K_L only up to zero-mean net injection.
    """
    if rs < 0.0:
        raise ValueError("Sheet resistance must be non-negative.")
    if freq < 0.0:
        raise ValueError("Frequency must be non-negative.")
    omega = 2.0 * math.pi * freq
    tol = via_tol if via_tol is not None else max(1e-9, 0.01 * min(grid.dx, grid.dy))

    horiz: List[Tuple[float, float, float, float, float, float, float, float, float, complex]] = []
    vias: List[Tuple[float, float, complex]] = []
    for seg in _split_at_sheet(segments):
        x1, y1, z1 = seg.start
        x2, y2, z2 = seg.end
        cur = complex(seg.current)
        if cur == 0.0:
            continue
        lx = x2 - x1
        ly = y2 - y1
        if lx != 0.0 or ly != 0.0:
            # Shift origin to (grid.x0, grid.y0) so DFT phase aligns with grid indices.
            horiz.append((x1 - grid.x0, y1 - grid.y0, abs(z1), x2 - grid.x0, y2 - grid.y0, abs(z2), lx, ly, 0.5 * seg.width / math.hypot(lx, ly), cur))
        z1_on = abs(z1) <= tol
        z2_on = abs(z2) <= tol
        if z2_on and not z1_on:
            vias.append((x2 - grid.x0, y2 - grid.y0, cur))
        elif z1_on and not z2_on:
            vias.append((x1 - grid.x0, y1 - grid.y0, -cur))

    kxs = _wavenumbers(grid.nx, grid.dx)
    kys = _wavenumbers(grid.ny, grid.dy)
    kx_grid: List[List[complex]] = [[0j] * grid.nx for _ in range(grid.ny)]
    ky_grid: List[List[complex]] = [[0j] * grid.nx for _ in range(grid.ny)]

    jw = 1j * omega
    two_rs_over_mu0 = 2.0 * rs / MU0
    inv_cell_area = 1.0 / (grid.dx * grid.dy)

    for j, ky in enumerate(kys):
        row_kx = kx_grid[j]
        row_ky = ky_grid[j]
        for i, kx in enumerate(kxs):
            k_sq = kx * kx + ky * ky
            if k_sq == 0.0:
                continue  # k = 0 term is intentionally zero (see docstring).
            k_mag = math.sqrt(k_sq)
            sum_kx = 0j
            sum_ky = 0j

            if horiz and omega != 0.0:
                t_factor = -jw / (jw + two_rs_over_mu0 * k_mag)
                # Source current spectrum S = (Sx, Sy) where A_ext = (mu0 / 2|k|) * S.
                sx = 0j
                sy = 0j
                for x1, y1, z1, x2, y2, z2, lx, ly, side, cur in horiz:
                    if z1 == z2:
                        xm = 0.5 * (x1 + x2)
                        ym = 0.5 * (y1 + y2)
                        u = 0.5 * (kx * lx + ky * ly)
                        sinc_u = 1.0 if abs(u) < 1e-12 else math.sin(u) / u
                        phase = cmath.exp(-1j * (kx * xm + ky * ym))
                        amp = cur * math.exp(-k_mag * z1) * sinc_u * phase
                    else:
                        kdotl = kx * lx + ky * ly
                        int_val = _segment_exp_integral(z1, z2, k_mag, kdotl)
                        if z1 <= z2:
                            phase = cmath.exp(-1j * (kx * x1 + ky * y1))
                        else:
                            phase = cmath.exp(-1j * (kx * x2 + ky * y2))
                        amp = cur * int_val * phase
                    across = side * (ky * lx - kx * ly)  # a strip: equal current over its width
                    if abs(across) > 1e-12:
                        amp *= math.sin(across) / across
                    sx += amp * lx
                    sy += amp * ly
                # Transverse projection removes the component parallel to k.
                kdot_s = (kx * sx + ky * sy) / k_sq
                sum_kx += t_factor * (sx - kdot_s * kx)
                sum_ky += t_factor * (sy - kdot_s * ky)

            if vias:
                j_inj = 0j
                for vx, vy, cur in vias:
                    j_inj += cur * cmath.exp(-1j * (kx * vx + ky * vy))
                # Small cell-scale Gaussian filter suppresses Nyquist ringing of a point delta
                # without affecting the 1/(2 pi r) flow away from the via.
                g2 = (kx * grid.dx) ** 2 + (ky * grid.dy) ** 2
                j_inj *= math.exp(-0.5 * g2)  # sigma = 1 cell
                l_scale = -1j * j_inj / k_sq
                sum_kx += l_scale * kx
                sum_ky += l_scale * ky

            row_kx[i] = sum_kx * inv_cell_area
            row_ky[i] = sum_ky * inv_cell_area

    return ifft2(kx_grid), ifft2(ky_grid)


def sheet_field(
    k_xy: Tuple[Sequence[Sequence[complex]], Sequence[Sequence[complex]]],
    grid: SheetGrid,
    z: float,
) -> Tuple[List[List[complex]], List[List[complex]], List[List[complex]]]:
    """Propagate sheet current density (Kx, Ky) on z = 0 to magnetic field (Hx, Hy, Hz) at plane z."""
    kx_real, ky_real = k_xy
    k_fx = fft2(kx_real)
    k_fy = fft2(ky_real)

    kxs = _wavenumbers(grid.nx, grid.dx)
    kys = _wavenumbers(grid.ny, grid.dy)
    hx_f: List[List[complex]] = [[0j] * grid.nx for _ in range(grid.ny)]
    hy_f: List[List[complex]] = [[0j] * grid.nx for _ in range(grid.ny)]
    hz_f: List[List[complex]] = [[0j] * grid.nx for _ in range(grid.ny)]

    sign = 1.0 if z >= 0.0 else -1.0
    abs_z = abs(z)
    for j, ky in enumerate(kys):
        in_x = k_fx[j]
        in_y = k_fy[j]
        out_x = hx_f[j]
        out_y = hy_f[j]
        out_z = hz_f[j]
        for i, kx in enumerate(kxs):
            k_sq = kx * kx + ky * ky
            if k_sq == 0.0:
                continue
            k_mag = math.sqrt(k_sq)
            atten = 0.5 * math.exp(-k_mag * abs_z)
            skx = in_x[i]
            sky = in_y[i]
            out_x[i] = sign * atten * sky
            out_y[i] = -sign * atten * skx
            out_z[i] = 1j * atten * (kx * sky - ky * skx) / k_mag

    return ifft2(hx_f), ifft2(hy_f), ifft2(hz_f)


@dataclass(frozen=True)
class PlaneField:
    """Sheet magnetic field (Hx, Hy, Hz) in A/m on points_grid at height z > 0.

    Unpacks as (hx, hy, hz) while exposing rest_skipped and note.
    """

    hx: List[List[complex]]
    hy: List[List[complex]]
    hz: List[List[complex]]
    rest_skipped: bool
    note: str = ""

    def __iter__(self):
        yield self.hx
        yield self.hy
        yield self.hz


def _group_horizontal_by_height(
    segments: Sequence[Segment],
    cell: float,
) -> Dict[float, List[Tuple[float, float, float, float, complex]]]:
    """Group non-zero horizontal segments by constant height |z| (m).

    Horizontal segments with z1 != z2 are split into midpoint-height pieces so
    each piece has constant height within about 0.25 cell. A wide segment becomes
    lines side by side with equal currents, at most half a cell apart.
    """
    groups: Dict[float, List[Tuple[float, float, float, float, complex]]] = {}
    max_dz = max(0.25 * cell, 1e-12)
    for seg in segments:
        cur = complex(seg.current)
        if cur == 0.0:
            continue
        x1, y1, z1 = seg.start
        x2, y2, z2 = seg.end
        lx = x2 - x1
        ly = y2 - y1
        if lx == 0.0 and ly == 0.0:
            continue
        az1 = abs(z1)
        az2 = abs(z2)
        across = max(1, int(math.ceil(seg.width / (0.5 * cell))))
        if across > 1:
            cur /= across
            side = seg.width / (across * math.hypot(lx, ly))
            starts = [(x1 - ly * side * (q - 0.5 * (across - 1)), y1 + lx * side * (q - 0.5 * (across - 1))) for q in range(across)]
        else:
            starts = [(x1, y1)]
        if az1 == az2:
            h_key = round(az1, 12)
            groups.setdefault(h_key, []).extend((xs, ys, lx, ly, cur) for xs, ys in starts)
        else:
            n = max(2, int(math.ceil(abs(az2 - az1) / max_dz)))
            dlx = lx / n
            dly = ly / n
            dz = (az2 - az1) / n
            for p in range(n):
                h_key = round(az1 + (p + 0.5) * dz, 12)
                groups.setdefault(h_key, []).extend((xs + p * dlx, ys + p * dly, dlx, dly, cur) for xs, ys in starts)
    return groups


def _gridded_source_spectrum(
    segments: Sequence[Segment],
    grid: SheetGrid,
) -> Tuple[List[List[complex]], List[List[complex]]]:
    """Compute horizontal source spectrum (Sx, Sy) including exp(-|k| h) via Gaussian gridding.

    Samples each segment with spacing <= 0.5 cell, spreads each sample with a separable
    Gaussian (sigma = 1 cell, +-5 cells) per height group, runs one 2D FFT per height
    and component, then divides by the Gaussian spectrum 2 pi exp(-0.5 |k * d|^2).
    """
    nx = grid.nx
    ny = grid.ny
    dx = grid.dx
    dy = grid.dy
    x0 = grid.x0
    y0 = grid.y0
    inv_dx = 1.0 / dx
    inv_dy = 1.0 / dy
    half_cell = 0.5 * min(dx, dy)
    groups = _group_horizontal_by_height(segments, min(dx, dy))
    if not groups:
        return [[0j] * nx for _ in range(ny)], [[0j] * nx for _ in range(ny)]

    kxs = _wavenumbers(nx, dx)
    kys = _wavenumbers(ny, dy)
    kxs_sq = [kx * kx for kx in kxs]
    half_gx2 = [0.5 * (kx * dx) ** 2 for kx in kxs]
    inv_2pi = 1.0 / (2.0 * math.pi)
    exp = math.exp
    floor = math.floor

    sx_tot: Optional[List[List[complex]]] = None
    sy_tot: Optional[List[List[complex]]] = None
    offsets = (-5, -4, -3, -2, -1, 0, 1, 2, 3, 4, 5)
    nx_hi = nx - 6
    ny_hi = ny - 6
    hypot = math.hypot
    ceil = math.ceil

    for h, seg_list in groups.items():
        gx: List[List[complex]] = [[0j] * nx for _ in range(ny)]
        gy: List[List[complex]] = [[0j] * nx for _ in range(ny)]
        for x1, y1, lx, ly, cur in seg_list:
            length = hypot(lx, ly)
            m = int(ceil(length / half_cell))
            if m < 1:
                m = 1
            inv_m = 1.0 / m
            wx = cur * (lx * inv_m)
            wy = cur * (ly * inv_m)
            du_step = lx * inv_m * inv_dx
            dv_step = ly * inv_m * inv_dy
            u = (x1 - x0) * inv_dx + 0.5 * du_step
            v = (y1 - y0) * inv_dy + 0.5 * dv_step
            has_x = wx != 0.0
            has_y = wy != 0.0
            for _ in range(m):
                ic = floor(u + 0.5)
                jc = floor(v + 0.5)
                du = ic - u
                dv = jc - v
                d = du - 5.0
                wx0 = exp(-0.5 * d * d)
                d = du - 4.0
                wx1 = exp(-0.5 * d * d)
                d = du - 3.0
                wx2 = exp(-0.5 * d * d)
                d = du - 2.0
                wx3 = exp(-0.5 * d * d)
                d = du - 1.0
                wx4 = exp(-0.5 * d * d)
                wx5 = exp(-0.5 * du * du)
                d = du + 1.0
                wx6 = exp(-0.5 * d * d)
                d = du + 2.0
                wx7 = exp(-0.5 * d * d)
                d = du + 3.0
                wx8 = exp(-0.5 * d * d)
                d = du + 4.0
                wx9 = exp(-0.5 * d * d)
                d = du + 5.0
                wx10 = exp(-0.5 * d * d)

                if 5 <= ic <= nx_hi:
                    i0 = ic - 5
                    i1 = ic - 4
                    i2 = ic - 3
                    i3 = ic - 2
                    i4 = ic - 1
                    i5 = ic
                    i6 = ic + 1
                    i7 = ic + 2
                    i8 = ic + 3
                    i9 = ic + 4
                    i10 = ic + 5
                else:
                    i0 = (ic - 5) % nx
                    i1 = (ic - 4) % nx
                    i2 = (ic - 3) % nx
                    i3 = (ic - 2) % nx
                    i4 = (ic - 1) % nx
                    i5 = ic % nx
                    i6 = (ic + 1) % nx
                    i7 = (ic + 2) % nx
                    i8 = (ic + 3) % nx
                    i9 = (ic + 4) % nx
                    i10 = (ic + 5) % nx

                if 5 <= jc <= ny_hi:
                    j_start = jc - 5
                    y_idx = (
                        j_start, j_start + 1, j_start + 2, j_start + 3, j_start + 4,
                        jc,
                        jc + 1, jc + 2, jc + 3, jc + 4, jc + 5,
                    )
                else:
                    y_idx = tuple((jc + k) % ny for k in offsets)

                y_w = (
                    exp(-0.5 * (dv - 5.0) * (dv - 5.0)),
                    exp(-0.5 * (dv - 4.0) * (dv - 4.0)),
                    exp(-0.5 * (dv - 3.0) * (dv - 3.0)),
                    exp(-0.5 * (dv - 2.0) * (dv - 2.0)),
                    exp(-0.5 * (dv - 1.0) * (dv - 1.0)),
                    exp(-0.5 * dv * dv),
                    exp(-0.5 * (dv + 1.0) * (dv + 1.0)),
                    exp(-0.5 * (dv + 2.0) * (dv + 2.0)),
                    exp(-0.5 * (dv + 3.0) * (dv + 3.0)),
                    exp(-0.5 * (dv + 4.0) * (dv + 4.0)),
                    exp(-0.5 * (dv + 5.0) * (dv + 5.0)),
                )

                if has_x and has_y:
                    for j_idx, wy_g in zip(y_idx, y_w):
                        row_x = gx[j_idx]
                        row_y = gy[j_idx]
                        cx = wx * wy_g
                        cy = wy * wy_g
                        row_x[i0] += cx * wx0
                        row_y[i0] += cy * wx0
                        row_x[i1] += cx * wx1
                        row_y[i1] += cy * wx1
                        row_x[i2] += cx * wx2
                        row_y[i2] += cy * wx2
                        row_x[i3] += cx * wx3
                        row_y[i3] += cy * wx3
                        row_x[i4] += cx * wx4
                        row_y[i4] += cy * wx4
                        row_x[i5] += cx * wx5
                        row_y[i5] += cy * wx5
                        row_x[i6] += cx * wx6
                        row_y[i6] += cy * wx6
                        row_x[i7] += cx * wx7
                        row_y[i7] += cy * wx7
                        row_x[i8] += cx * wx8
                        row_y[i8] += cy * wx8
                        row_x[i9] += cx * wx9
                        row_y[i9] += cy * wx9
                        row_x[i10] += cx * wx10
                        row_y[i10] += cy * wx10
                elif has_x:
                    for j_idx, wy_g in zip(y_idx, y_w):
                        row_x = gx[j_idx]
                        cx = wx * wy_g
                        row_x[i0] += cx * wx0
                        row_x[i1] += cx * wx1
                        row_x[i2] += cx * wx2
                        row_x[i3] += cx * wx3
                        row_x[i4] += cx * wx4
                        row_x[i5] += cx * wx5
                        row_x[i6] += cx * wx6
                        row_x[i7] += cx * wx7
                        row_x[i8] += cx * wx8
                        row_x[i9] += cx * wx9
                        row_x[i10] += cx * wx10
                else:
                    for j_idx, wy_g in zip(y_idx, y_w):
                        row_y = gy[j_idx]
                        cy = wy * wy_g
                        row_y[i0] += cy * wx0
                        row_y[i1] += cy * wx1
                        row_y[i2] += cy * wx2
                        row_y[i3] += cy * wx3
                        row_y[i4] += cy * wx4
                        row_y[i5] += cy * wx5
                        row_y[i6] += cy * wx6
                        row_y[i7] += cy * wx7
                        row_y[i8] += cy * wx8
                        row_y[i9] += cy * wx9
                        row_y[i10] += cy * wx10
                u += du_step
                v += dv_step

        spec_x = fft2(gx)
        spec_y = fft2(gy)
        if sx_tot is None or sy_tot is None:
            sx_tot = spec_x
            sy_tot = spec_y
            for j, ky in enumerate(kys):
                ky_sq = ky * ky
                half_gy2 = 0.5 * (ky * dy) ** 2
                rx = sx_tot[j]
                ry = sy_tot[j]
                for i in range(nx):
                    k_mag = math.sqrt(kxs_sq[i] + ky_sq)
                    factor = inv_2pi * exp(half_gx2[i] + half_gy2 - k_mag * h)
                    rx[i] *= factor
                    ry[i] *= factor
        else:
            for j, ky in enumerate(kys):
                ky_sq = ky * ky
                half_gy2 = 0.5 * (ky * dy) ** 2
                ox = spec_x[j]
                oy = spec_y[j]
                rx = sx_tot[j]
                ry = sy_tot[j]
                for i in range(nx):
                    k_mag = math.sqrt(kxs_sq[i] + ky_sq)
                    factor = inv_2pi * exp(half_gx2[i] + half_gy2 - k_mag * h)
                    rx[i] += ox[i] * factor
                    ry[i] += oy[i] * factor

    assert sx_tot is not None and sy_tot is not None
    return sx_tot, sy_tot


def _plane_rest_field(
    segments: Sequence[Segment],
    rs: float,
    freq: float,
    grid: SheetGrid,
    z: float,
) -> Tuple[List[List[complex]], List[List[complex]], List[List[complex]]]:
    """Compute the FFT rest magnetic field (Hx, Hy, Hz) on grid at height z > 0."""
    sx_f, sy_f = _gridded_source_spectrum(segments, grid)
    nx = grid.nx
    ny = grid.ny
    kxs = _wavenumbers(nx, grid.dx)
    kys = _wavenumbers(ny, grid.dy)
    hx_f: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    hy_f: List[List[complex]] = [[0j] * nx for _ in range(ny)]
    hz_f: List[List[complex]] = [[0j] * nx for _ in range(ny)]

    jw = 1j * (2.0 * math.pi * freq)
    two_rs_over_mu0 = 2.0 * rs / MU0
    inv_cell_area = 1.0 / (grid.dx * grid.dy)
    exp = math.exp

    for j, ky in enumerate(kys):
        in_x = sx_f[j]
        in_y = sy_f[j]
        out_x = hx_f[j]
        out_y = hy_f[j]
        out_z = hz_f[j]
        for i, kx in enumerate(kxs):
            k_sq = kx * kx + ky * ky
            if k_sq == 0.0:
                continue
            k_mag = math.sqrt(k_sq)
            a = two_rs_over_mu0 * k_mag
            one_plus_t = a / (jw + a)
            sx = in_x[i]
            sy = in_y[i]
            kdot_s = (kx * sx + ky * sy) / k_sq
            scale = one_plus_t * inv_cell_area
            kx_r = (sx - kdot_s * kx) * scale
            ky_r = (sy - kdot_s * ky) * scale
            atten = 0.5 * exp(-k_mag * z)
            out_x[i] = atten * ky_r
            out_y[i] = -atten * kx_r
            out_z[i] = 1j * atten * (kx * ky_r - ky * kx_r) / k_mag

    return ifft2(hx_f), ifft2(hy_f), ifft2(hz_f)


def _catmull_rom_axis(u: float, n: int) -> Tuple[Tuple[int, ...], Tuple[float, ...]]:
    i0 = math.floor(u)
    t = u - i0
    if abs(t) < 1e-12:
        return (i0 % n,), (1.0,)
    t2 = t * t
    t3 = t2 * t
    w0 = 0.5 * (-t + 2.0 * t2 - t3)
    w1 = 0.5 * (2.0 - 5.0 * t2 + 3.0 * t3)
    w2 = 0.5 * (t + 4.0 * t2 - 3.0 * t3)
    w3 = 0.5 * (-t2 + t3)
    return ((i0 - 1) % n, i0 % n, (i0 + 1) % n, (i0 + 2) % n), (w0, w1, w2, w3)


def _interpolate_bicubic(
    data: Sequence[Sequence[complex]],
    src_grid: SheetGrid,
    dst_grid: SheetGrid,
) -> List[List[complex]]:
    """Interpolate a periodic 2D complex grid onto dst_grid using Catmull-Rom bicubic weights."""
    x_weights = [_catmull_rom_axis((x - src_grid.x0) / src_grid.dx, src_grid.nx) for x in dst_grid.x_coords()]
    y_weights = [_catmull_rom_axis((y - src_grid.y0) / src_grid.dy, src_grid.ny) for y in dst_grid.y_coords()]

    row_cache: Dict[int, List[complex]] = {}
    out: List[List[complex]] = []
    nx_dst = dst_grid.nx

    for y_idx, y_w in y_weights:
        for rj in y_idx:
            if rj not in row_cache:
                src_row = data[rj]
                interp_row: List[complex] = []
                for x_idx, x_w in x_weights:
                    if len(x_idx) == 1:
                        interp_row.append(src_row[x_idx[0]])
                    else:
                        i0, i1, i2, i3 = x_idx
                        w0, w1, w2, w3 = x_w
                        interp_row.append(w0 * src_row[i0] + w1 * src_row[i1] + w2 * src_row[i2] + w3 * src_row[i3])
                row_cache[rj] = interp_row
        if len(y_idx) == 1:
            out.append(list(row_cache[y_idx[0]]))
        else:
            r0 = row_cache[y_idx[0]]
            r1 = row_cache[y_idx[1]]
            r2 = row_cache[y_idx[2]]
            r3 = row_cache[y_idx[3]]
            w0, w1, w2, w3 = y_w
            out.append([w0 * r0[i] + w1 * r1[i] + w2 * r2[i] + w3 * r3[i] for i in range(nx_dst)])
    return out


def _plane_rest_part(
    segments: Sequence[Segment],
    rs: float,
    freq: float,
    points_grid: SheetGrid,
    z: float,
) -> PlaneField:
    """Compute the FFT rest part of plane_field on points_grid at height z > 0.

    Expects segments already split at z = 0 with _split_at_sheet.
    Returns a PlaneField carrying the rest field (or zero grids when rest_skipped is True).
    """
    nx_p = points_grid.nx
    ny_p = points_grid.ny
    horiz_segs = [
        seg
        for seg in segments
        if seg.current != 0.0 and (seg.end[0] != seg.start[0] or seg.end[1] != seg.start[1])
    ]
    if not horiz_segs:
        return PlaneField(
            hx=[[0j] * nx_p for _ in range(ny_p)],
            hy=[[0j] * nx_p for _ in range(ny_p)],
            hz=[[0j] * nx_p for _ in range(ny_p)],
            rest_skipped=True,
            note="Rest part skipped: no horizontal segments.",
        )

    h_min = min(min(abs(seg.start[2]), abs(seg.end[2])) for seg in horiz_segs)
    k_ref = 3.0 / (h_min + z)
    a_ref = (2.0 * rs / MU0) * k_ref
    omega = 2.0 * math.pi * freq
    one_plus_t_mag = 0.0 if (omega == 0.0 and a_ref == 0.0) else a_ref / math.hypot(omega, a_ref)
    if one_plus_t_mag < REST_SKIP_THRESHOLD:
        return PlaneField(
            hx=[[0j] * nx_p for _ in range(ny_p)],
            hy=[[0j] * nx_p for _ in range(ny_p)],
            hz=[[0j] * nx_p for _ in range(ny_p)],
            rest_skipped=True,
            note="Rest part skipped: |1 + T| = %.4g < %.3g at k = %.4g 1/m." % (one_plus_t_mag, REST_SKIP_THRESHOLD, k_ref),
        )

    px_min = points_grid.x0
    px_max = points_grid.x0 + (nx_p - 1) * points_grid.dx
    py_min = points_grid.y0
    py_max = points_grid.y0 + (ny_p - 1) * points_grid.dy
    rest_grid = make_grid(segments, (px_min, px_max, py_min, py_max), height=h_min + z)
    rest_x, rest_y, rest_z = _plane_rest_field(horiz_segs, rs, freq, rest_grid, z)

    ix = _interpolate_bicubic(rest_x, rest_grid, points_grid)
    iy = _interpolate_bicubic(rest_y, rest_grid, points_grid)
    iz = _interpolate_bicubic(rest_z, rest_grid, points_grid)
    note = "Rest grid %d x %d, cell %.4g m." % (rest_grid.nx, rest_grid.ny, rest_grid.dx)
    # The rest grid repeats. This changes the field when the sheet hardly cancels waves as long as the grid.
    a_far = (2.0 * rs / MU0) * 2.0 * math.pi / (rest_grid.nx * rest_grid.dx)
    if a_far >= LOW_FREQUENCY * math.hypot(omega, a_far):
        note += " " + LOW_FREQUENCY_NOTE
    return PlaneField(
        hx=ix,
        hy=iy,
        hz=iz,
        rest_skipped=False,
        note=note,
    )


def plane_field(
    segments: Sequence[Segment],
    rs: float,
    freq: float,
    points_grid: SheetGrid,
    z: float,
) -> PlaneField:
    """Return sheet-only magnetic field (Hx, Hy, Hz) in A/m on points_grid at height z > 0.

    Splits the sheet response into:
    - Exact image part: segment_field of image segments ((x, y, -|z|), current -I),
      keeping width and r0. This includes the current brought into the sheet by vias.
      A segment above the sheet gives its mirror image. A segment below gives itself with
      the opposite current: a perfect sheet lets no field through. A segment that goes
      through the sheet is cut there.
    - Rest part (FFT): horizontal currents only, with transverse factor
      1 + T = (2 Rs |k| / mu0) / (j w + 2 Rs |k| / mu0).

    Total field is segment_field(points, segments) + plane_field(...).
    At freq = 0, 1 + T = 1 and the rest part cancels the transverse image while
    keeping the via spreading flow. Below about 10 kHz the FFT rest part is less
    exact because of its long range.
    """
    if rs < 0.0:
        raise ValueError("Sheet resistance must be non-negative.")
    if freq < 0.0:
        raise ValueError("Frequency must be non-negative.")
    if z <= 0.0:
        raise ValueError("Probe height z must be positive.")

    xs = points_grid.x_coords()
    ys = points_grid.y_coords()
    nx_p = points_grid.nx
    ny_p = points_grid.ny
    pts = [(x, y, z) for y in ys for x in xs]

    segments = _split_at_sheet(segments)
    images = [
        Segment(
            start=(seg.start[0], seg.start[1], -abs(seg.start[2])),
            end=(seg.end[0], seg.end[1], -abs(seg.end[2])),
            current=-seg.current,
            r0=seg.r0,
            width=seg.width,
        )
        for seg in segments
    ]
    img_vals = segment_field(pts, images)
    hx: List[List[complex]] = [[0j] * nx_p for _ in range(ny_p)]
    hy: List[List[complex]] = [[0j] * nx_p for _ in range(ny_p)]
    hz: List[List[complex]] = [[0j] * nx_p for _ in range(ny_p)]
    idx = 0
    for j in range(ny_p):
        rx = hx[j]
        ry = hy[j]
        rz = hz[j]
        for i in range(nx_p):
            vx, vy, vz = img_vals[idx]
            rx[i] = vx
            ry[i] = vy
            rz[i] = vz
            idx += 1

    rest = _plane_rest_part(segments, rs, freq, points_grid, z)
    if rest.rest_skipped:
        return PlaneField(hx=hx, hy=hy, hz=hz, rest_skipped=True, note=rest.note)

    for j in range(ny_p):
        rx = hx[j]
        ry = hy[j]
        rz = hz[j]
        ax = rest.hx[j]
        ay = rest.hy[j]
        az = rest.hz[j]
        for i in range(nx_p):
            rx[i] += ax[i]
            ry[i] += ay[i]
            rz[i] += az[i]

    return PlaneField(hx=hx, hy=hy, hz=hz, rest_skipped=False, note=rest.note)
