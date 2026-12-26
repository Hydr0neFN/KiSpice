"""Pure-Python 1D/2D FFT and thin conductive sheet current and field solver."""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple

from .field import MU0, Segment

COPPER_RHO = 1.72e-8  # ohm m at 20 degC
MAX_GRID_SIZE = 1024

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
    rows = [_fft_1d(row, False) for row in grid]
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

    horiz: List[Tuple[float, float, float, float, float, float, float, float, complex]] = []
    vias: List[Tuple[float, float, complex]] = []
    for seg in segments:
        x1, y1, z1 = seg.start
        x2, y2, z2 = seg.end
        cur = complex(seg.current)
        if cur == 0.0:
            continue
        lx = x2 - x1
        ly = y2 - y1
        if lx != 0.0 or ly != 0.0:
            # Shift origin to (grid.x0, grid.y0) so DFT phase aligns with grid indices.
            horiz.append((x1 - grid.x0, y1 - grid.y0, abs(z1), x2 - grid.x0, y2 - grid.y0, abs(z2), lx, ly, cur))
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
                for x1, y1, z1, x2, y2, z2, lx, ly, cur in horiz:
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
