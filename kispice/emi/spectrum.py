"""Exact piecewise-linear harmonic phasors and Kirchhoff current check."""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Sequence, Tuple, Union


@dataclass(frozen=True)
class Phasors:
    """Harmonic peak phasors extracted from a waveform over an integer number of periods."""

    amplitudes: Dict[int, complex]
    mean: float
    periods: int
    f0: float


def _window_points(
    times: Sequence[float],
    values: Sequence[float],
    t_start: float,
    t_end: float,
) -> List[Tuple[float, float]]:
    """Extract piecewise-linear (t, v) knots covering [t_start, t_end] exactly."""
    pts: List[Tuple[float, float]] = []
    n = len(times)
    # Locate the segment containing t_start.
    for i in range(n - 1):
        t0, t1 = times[i], times[i + 1]
        if t1 < t_start:
            continue
        if not pts:
            if t0 >= t_start:
                pts.append((t0, values[i]))
            else:
                frac = (t_start - t0) / (t1 - t0)
                pts.append((t_start, values[i] + frac * (values[i + 1] - values[i])))
        if t1 >= t_end:
            if t1 == t_end:
                pts.append((t1, values[i + 1]))
            else:
                frac = (t_end - t0) / (t1 - t0)
                pts.append((t_end, values[i] + frac * (values[i + 1] - values[i])))
            break
        pts.append((t1, values[i + 1]))
    return pts


def _segment_integral(ta: float, va: float, tb: float, vb: float, omega: float, t_ref: float) -> complex:
    """Exact integral of (va + slope*(t-ta)) * exp(-j*omega*(t-t_ref)) over [ta, tb]."""
    dt = tb - ta
    if dt <= 0.0:
        return 0j
    theta = omega * dt
    lead = cmath.exp(-1j * omega * (ta - t_ref))
    if abs(theta) < 1e-4:
        t2 = theta * theta
        t3 = t2 * theta
        poly = (
            0.5 * (va + vb)
            - 1j * theta * (va + 2.0 * vb) / 6.0
            - t2 * (va + 3.0 * vb) / 24.0
            + 1j * t3 * (va + 4.0 * vb) / 120.0
        )
        return lead * dt * poly
    e = cmath.exp(-1j * theta)
    slope = (vb - va) / dt
    return lead * (1j * (vb * e - va) / omega + slope * (e - 1.0) / (omega * omega))


def phasors(
    times: Sequence[float],
    values: Sequence[float],
    f0: float,
    harmonics: Union[int, Iterable[int]],
) -> Phasors:
    """Compute peak complex phasors of a piecewise-linear waveform with uneven time steps.

    Uses the largest integer number of periods 1/f0 ending at times[-1].
    Raises ValueError if the record is shorter than one period.
    """
    if len(times) != len(values):
        raise ValueError("times and values must have the same length.")
    if len(times) < 2:
        raise ValueError("Need at least two samples.")
    if f0 <= 0.0:
        raise ValueError("Fundamental frequency f0 must be positive.")
    for t0, t1 in zip(times, times[1:]):
        if t1 < t0:
            raise ValueError("times must be non-decreasing.")

    period = 1.0 / f0
    t_end = float(times[-1])
    duration = t_end - float(times[0])
    # Small tolerance so an exact integer-period record is not rounded down.
    periods = int(math.floor(duration / period + 1e-9))
    if periods < 1:
        raise ValueError("Record duration %.6g s is shorter than one period %.6g s." % (duration, period))
    t_start = max(float(times[0]), t_end - periods * period)
    window = periods * period

    if isinstance(harmonics, int):
        if harmonics < 0:
            raise ValueError("harmonics must be non-negative.")
        h_list = list(range(1, harmonics + 1))
    else:
        h_list = [int(h) for h in harmonics]

    pts = _window_points(
        [float(t) for t in times],
        [float(v) for v in values],
        t_start,
        t_end,
    )

    area = 0.0
    for (ta, va), (tb, vb) in zip(pts, pts[1:]):
        area += 0.5 * (va + vb) * (tb - ta)
    mean = area / window

    amplitudes: Dict[int, complex] = {}
    two_over_w = 2.0 / window
    for h in h_list:
        if h == 0:
            amplitudes[0] = complex(mean)
            continue
        omega = 2.0 * math.pi * h * f0
        total = 0j
        for (ta, va), (tb, vb) in zip(pts, pts[1:]):
            total += _segment_integral(ta, va, tb, vb, omega, t_start)
        amplitudes[h] = two_over_w * total

    return Phasors(amplitudes=amplitudes, mean=mean, periods=periods, f0=float(f0))


def kirchhoff_error(currents: Sequence[complex]) -> float:
    """Return |sum(currents)| / max(|I|) for a list of pin phasors, or 0.0 if empty/all zero."""
    if not currents:
        return 0.0
    largest = max(abs(c) for c in currents)
    if largest == 0.0:
        return 0.0
    return abs(sum(currents)) / largest
