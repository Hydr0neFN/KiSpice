"""Exact piecewise-linear harmonic phasors and Kirchhoff current check."""

from __future__ import annotations

import bisect
import cmath
import math
import statistics
from collections import deque
from dataclasses import dataclass, replace
from typing import Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

_NO_RHYTHM = (
    "KiSpice finds no steady switching period in the currents. "
    "Give the switching frequency, or simulate longer."
)


@dataclass(frozen=True)
class Rhythm:
    """The switching frequency that the pin currents show."""

    f0: float       # Hz
    periods: int    # number of whole periods in the record that have this length, counted from the end
    pin: str        # the pin that shows it
    drift: float    # |I1 of the last period - I1 of the period before| / the larger one, at the strongest pin
    others: Tuple[Tuple[str, float], ...]  # (pin, Hz) of pins with a frequency that does not fit f0
    end: float = 0.0       # end of the time that the map can use: the end of the record, or the last edge before a pause (0 if unset)
    last: float = 0.0      # time of the last rising crossing of `pin` (0 if unset)
    pause: Optional[Tuple[float, float]] = None  # start and end of a pause of the switching in the second half of the record
    before: int = 0        # number of steady periods right before this pause, when the time in use comes after it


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
    start_i = max(0, bisect.bisect_left(times, t_start) - 1)
    # Locate the segment containing t_start.
    for i in range(start_i, n - 1):
        t0, t1 = times[i], times[i + 1]
        if t1 < t_start or (t1 == t_start and t1 < t_end):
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


def cut(
    times: Sequence[float],
    values: Sequence[float],
    start: float,
    stop: float,
) -> Tuple[List[float], List[float]]:
    """Cut a piecewise-linear waveform to [start, stop] with linear interpolation at the ends."""
    if len(times) != len(values):
        raise ValueError("times and values must have the same length.")
    if len(times) < 2 or stop < start:
        return [], []
    ft = [float(t) for t in times]
    fv = [float(v) for v in values]
    t_start = max(float(start), ft[0])
    t_end = min(float(stop), ft[-1])
    if t_end < t_start:
        return [], []
    pts = _window_points(ft, fv, t_start, t_end)
    if not pts:
        return [], []
    if t_end == t_start:
        return [pts[0][0]], [pts[0][1]]
    return [p[0] for p in pts], [p[1] for p in pts]


def _ac_rms(times: Sequence[float], values: Sequence[float]) -> float:
    """Return the time-weighted RMS of the AC part of a piecewise-linear waveform."""
    if len(times) < 2 or times[-1] <= times[0]:
        return 0.0
    span = times[-1] - times[0]
    area = 0.0
    for t0, t1, v0, v1 in zip(times, times[1:], values, values[1:]):
        if t1 > t0:
            area += 0.5 * (v0 + v1) * (t1 - t0)
    mean = area / span
    sq = 0.0
    for t0, t1, v0, v1 in zip(times, times[1:], values, values[1:]):
        if t1 > t0:
            a = v0 - mean
            b = v1 - mean
            sq += (t1 - t0) * (a * a + a * b + b * b) / 3.0
    return math.sqrt(max(0.0, sq / span))


def _crossings(
    times: Sequence[float],
    values: Sequence[float],
    low_th: float,
    high_th: float,
) -> List[float]:
    """Return rising crossing times through high_th after going below low_th."""
    armed = values[0] < low_th
    crossings: List[float] = []
    for t0, t1, v0, v1 in zip(times, times[1:], values, values[1:]):
        if armed and t1 > t0 and v0 < high_th <= v1:
            crossings.append(t0 + (high_th - v0) / (v1 - v0) * (t1 - t0))
            armed = False
        elif v1 < low_th:
            armed = True
    return crossings


def _walk_back(crossings: Sequence[float], least: int) -> Tuple[float, int]:
    """Walk back from the last crossing keeping intervals within 2 % of their median."""
    if len(crossings) < least + 1:
        return 0.0, 0
    dts = [b - a for a, b in zip(crossings, crossings[1:])]
    if dts[-1] <= 0.0:
        return 0.0, 0
    kept = [dts[-1]]
    for dt in reversed(dts[:-1]):
        med = statistics.median(kept)
        if med <= 0.0 or abs(dt - med) > 0.02 * med:
            break
        kept.append(dt)
    if len(kept) < least:
        return 0.0, 0
    count = len(kept)
    period = (crossings[-1] - crossings[-1 - count]) / count
    if period <= 0.0:
        return 0.0, 0
    return period, count


def _quiet_times(times: Sequence[float], values: Sequence[float], flat: float, least: float) -> List[Tuple[float, float]]:
    """Return the times without switching: all windows of the length least in which the current moves less than flat, joined."""
    first, end = times[0], times[-1]
    if least <= 0.0 or flat <= 0.0 or end - first < least:
        return []

    def at(t: float, i: int) -> float:
        """The value at t, with times[i] <= t <= times[i + 1]."""
        wide = times[i + 1] - times[i]
        return values[i] + (values[i + 1] - values[i]) * min(1.0, max(0.0, (t - times[i]) / wide)) if wide > 0.0 else values[i + 1]

    out: List[Tuple[float, float]] = []
    high: Deque[int] = deque()  # samples in the window, with falling values
    low: Deque[int] = deque()
    new = a = b = 0
    last = len(times) - 2
    quiet = False  # the window before this one
    for start in sorted({t for t in times if t <= end - least} | {t - least for t in times if t >= first + least}):
        stop = start + least
        while new < len(times) and times[new] <= stop:
            while high and values[high[-1]] <= values[new]:
                high.pop()
            while low and values[low[-1]] >= values[new]:
                low.pop()
            high.append(new)
            low.append(new)
            new += 1
        while high and times[high[0]] < start:
            high.popleft()
        while low and times[low[0]] < start:
            low.popleft()
        while a < last and times[a + 1] <= start:
            a += 1
        while b < last and times[b + 1] <= stop:
            b += 1
        ends = at(start, a), at(stop, b)
        top = max(ends + ((values[high[0]],) if high else ()))
        bottom = min(ends + ((values[low[0]],) if low else ()))
        before, quiet = quiet, top - bottom < flat
        if quiet and before:  # no sample comes or goes between the two windows, so all windows between them are quiet too
            out[-1] = out[-1][0], stop
        elif quiet and out and start <= out[-1][1]:
            out[-1] = out[-1][0], stop
        elif quiet:
            out.append((start, stop))
    return out


def _pauses(times: Sequence[float], values: Sequence[float], crossings: Sequence[float], period: float) -> List[Tuple[float, float]]:
    """Return the pauses of the switching: the current stays flat for more than a period.

    A gap between crossings alone is no pause: after a load step down, or while a circuit settles, a current can switch below the thresholds.
    """
    if len(crossings) < 2 or period <= 0.0:
        return []
    _t, near = cut(times, values, max(times[0], crossings[-1] - 3.0 * period), crossings[-1])
    flat = 0.05 * (max(near) - min(near))
    end = times[-1]
    out = _quiet_times(times, values, flat, 1.05 * period)
    if (not out or out[-1][1] < end - 1e-6 * period) and end - crossings[-1] > 1.5 * period:
        # At the end of the record the next edge is missing earlier: half a period without a move is enough there.
        top = bottom = values[-1]
        still = end
        for t, v in zip(reversed(times), reversed(values)):
            top, bottom = max(top, v), min(bottom, v)
            if top - bottom >= flat:
                break
            still = t
        if end - still >= 0.5 * period and still - crossings[-1] <= period:
            out.append((still, end))
    return out


def _pin_period_and_crossings(
    times: Sequence[float],
    values: Sequence[float],
    t_half: float,
    least: int,
    th: Optional[Sequence[float]] = None,
    vh: Optional[Sequence[float]] = None,
) -> Tuple[float, int, List[float]]:
    """Return (period_s, count, all_crossings) using 0.3 / 0.7 hysteresis, or (0.0, 0, [])."""
    if th is None or vh is None:
        th, vh = cut(times, values, t_half, times[-1])
    span_all = max(values) - min(values) if values else 0.0
    if span_all <= 0.0:
        return 0.0, 0, []

    if vh:
        lo = min(vh)
        hi = max(vh)
        span_half = hi - lo
        if span_half > 0.1 * span_all:
            low_th = lo + 0.3 * span_half
            high_th = lo + 0.7 * span_half
            half_crossings = _crossings(th, vh, low_th, high_th)
            period, count = _walk_back(half_crossings, least)
            if period > 0.0:
                all_crossings = _crossings(times, values, low_th, high_th)
                total = 0
                for a, b in zip(reversed(all_crossings[:-1]), reversed(all_crossings[1:])):
                    dt = b - a
                    if abs(dt - period) > 0.02 * period:
                        break
                    total += 1
                return period, max(count, total), all_crossings

    # Fallback: use the whole record thresholds (e.g. burst mode that paused before t_half).
    lo = min(values)
    hi = max(values)
    low_th = lo + 0.3 * (hi - lo)
    high_th = lo + 0.7 * (hi - lo)
    all_crossings = _crossings(times, values, low_th, high_th)
    period, count = _walk_back(all_crossings, least)
    return period, count, all_crossings


def pin_crossings(times: Sequence[float], values: Sequence[float]) -> List[float]:
    """Return rising crossing times of one pin waveform using 0.3 / 0.7 hysteresis."""
    if len(times) < 2 or len(times) != len(values):
        return []
    t_half = 0.5 * (float(times[0]) + float(times[-1]))
    _period, _count, cross = _pin_period_and_crossings(times, values, t_half, 1)
    return cross


def _mismatch(times: Sequence[float], values: Sequence[float], lag: float, start: float, stop: float) -> float:
    """Return the variance of values(t) - values(t - lag) from start to stop. A constant difference (a slow ramp) does not count."""
    ta, va = cut(times, values, start, stop)
    tb, vb = cut(times, values, start - lag, stop - lag)
    tb = [t + lag for t in tb]
    if len(ta) < 2 or len(tb) < 2:
        return 0.0
    grid = sorted(set(ta) | set(tb))
    diff: List[float] = []
    ia = ib = 0
    for t in grid:
        while ia < len(ta) - 2 and ta[ia + 1] < t:
            ia += 1
        while ib < len(tb) - 2 and tb[ib + 1] < t:
            ib += 1
        pair = []
        for tx, vx, i in ((ta, va, ia), (tb, vb, ib)):
            wide = tx[i + 1] - tx[i]
            part = min(1.0, max(0.0, (t - tx[i]) / wide)) if wide > 0.0 else 1.0
            pair.append(vx[i] + part * (vx[i + 1] - vx[i]))
        diff.append(pair[0] - pair[1])
    return _ac_rms(grid, diff) ** 2


def mismatch_ratio(
    times: Sequence[float],
    values: Sequence[float],
    found: float,
    other: float,
    periods: int,
    end: float,
) -> float:
    """Return how badly a current repeats at the frequency found, as a share of how badly it repeats at the frequency other.

    While a circuit settles, its current can cross a threshold some percent beside the frequency that drives it, but its
    edges keep the driving frequency. So compare the wave with itself some periods earlier, once for each frequency.
    Near 0: the current repeats at found. 1 or more: it repeats at other, or the two are too close to tell.
    periods is the number of steady periods before end.
    """
    if found <= 0.0 or other <= 0.0 or periods < 2 or found == other:
        return 1.0
    p_found, p_other = 1.0 / found, 1.0 / other
    apart = abs(p_found - p_other) / min(p_found, p_other)
    # More than half a period apart, the two would meet again.
    lag = max(1, min(periods // 2, int(0.5 / apart)))
    first = max(times[0] + lag * max(p_found, p_other), end - min(10, periods - lag) * p_found)
    if first >= end:
        return 1.0
    size = _ac_rms(*cut(times, values, first, end)) ** 2
    miss_found = _mismatch(times, values, lag * p_found, first, end)
    miss_other = _mismatch(times, values, lag * p_other, first, end)
    return miss_found / miss_other if miss_other > 1e-4 * size else 1.0


def _fits_frequency(f_pin: float, f0: float) -> bool:
    """Return True if f_pin is k * f0 with whole k >= 1 and |f_pin / f0 - k| <= 0.02."""
    if f_pin <= 0.0 or f0 <= 0.0:
        return False
    ratio = f_pin / f0
    k = round(ratio)
    return k >= 1 and abs(ratio - k) <= 0.02


def _is_other(times: Sequence[float], values: Sequence[float], period: float, count: int, last: float, f0: float) -> bool:
    """Return True when a pin that shows this period does not repeat at a multiple of f0.

    Slow changes of a current move its crossings, so the period alone is no proof: its edges can still follow f0.
    """
    f_pin = 1.0 / period
    if _fits_frequency(f_pin, f0):
        return False
    return mismatch_ratio(times, values, f_pin, max(1, round(f_pin / f0)) * f0, count, last) <= 0.8


def _rank_pins(
    ft: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    t_half: float,
) -> List[Tuple[float, str, List[float], List[float], List[float]]]:
    """Rank pins by AC RMS over the second half, keeping the cut second-half wave."""
    n = len(ft)
    t_end = ft[-1]
    ranked: List[Tuple[float, str, List[float], List[float], List[float]]] = []
    for pin, vals in currents.items():
        if len(vals) != n:
            raise ValueError("current for pin %s has length %d, expected %d." % (pin, len(vals), n))
        fv = [float(v) for v in vals]
        th, vh = cut(ft, fv, t_half, t_end)
        rms = _ac_rms(th, vh)
        ranked.append((rms, pin, fv, th, vh))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    # Fallback to full-record RMS if the second half is completely quiet (e.g. burst pause).
    if ranked and ranked[0][0] <= 0.0:
        ranked = [(_ac_rms(ft, fv), pin, fv, th, vh) for _rms, pin, fv, th, vh in ranked]
        ranked.sort(key=lambda item: (-item[0], item[1]))
    return ranked


def find_other_frequencies(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    f0: float,
    least: int = 3,
) -> Tuple[Tuple[str, float], ...]:
    """Return (pin, Hz) for every pin with AC RMS >= 1 % of strongest whose frequency does not fit f0."""
    if len(times) < 2 or not currents or f0 <= 0.0:
        return ()
    ft = [float(t) for t in times]
    if ft[-1] <= ft[0]:
        return ()
    t_half = 0.5 * (ft[0] + ft[-1])
    ranked = _rank_pins(ft, currents, t_half)
    top_rms = ranked[0][0]
    if top_rms <= 0.0:
        return ()
    others: List[Tuple[str, float]] = []
    for rms, pin, fv, th, vh in ranked:
        if rms < 0.01 * top_rms:
            break
        period, count, cross = _pin_period_and_crossings(ft, fv, t_half, least, th=th, vh=vh)
        if period > 0.0 and count >= least and _is_other(ft, fv, period, count, cross[-1], f0):
            others.append((pin, 1.0 / period))
    return tuple(others)


def _last_drift(times: Sequence[float], values: Sequence[float], f0: float, end: float, rms: float) -> float:
    """Return the change of the fundamental between the last two periods before end, as a share of the larger one."""
    period = 1.0 / f0
    if end - 2.0 * period < times[0] - 1e-12 * period:
        return 0.0
    mags = []
    for stop in (end, end - period):
        t, v = cut(times, values, stop - period, stop)
        if len(t) < 2:
            return 0.0
        mags.append(phasors(t, v, f0, [1]).amplitudes[1])
    denom = max(map(abs, mags))
    return abs(mags[0] - mags[1]) / denom if denom > 1e-9 * rms else 0.0


def _steady_rhythm(ft: Sequence[float], currents: Mapping[str, Sequence[float]], least: int) -> Tuple[Rhythm, str, List[float], float]:
    """Return the rhythm of a record, and its strongest pin with the crossings and the period of this pin."""
    ranked = _rank_pins(ft, currents, 0.5 * (ft[0] + ft[-1]))
    top_rms = ranked[0][0]
    if top_rms <= 0.0:
        raise ValueError(_NO_RHYTHM)

    candidates = [item for item in ranked if item[0] >= 0.01 * top_rms]
    found: List[Tuple[float, str, List[float], float, int, List[float]]] = []
    for rms, pin, fv, th, vh in candidates:
        period, count, cross = _pin_period_and_crossings(ft, fv, 0.5 * (ft[0] + ft[-1]), least, th=th, vh=vh)
        if period > 0.0 and count >= least:
            found.append((rms, pin, fv, period, count, cross))

    if not found:
        raise ValueError(_NO_RHYTHM)

    strong_rms, strong_pin, strong_vals, best_period, best_count, strong_cross = found[0]
    best_pin = strong_pin
    best_cross = strong_cross
    for rms, pin, _fv, period, count, cross in found[1:]:
        if period <= best_period or rms < 0.2 * strong_rms:
            continue
        ratio = period / best_period
        mult = round(ratio)
        if 2 <= mult <= 8 and abs(ratio - mult) <= 0.02 * mult:
            best_period = period
            best_count = count
            best_pin = pin
            best_cross = cross

    f0 = 1.0 / best_period
    others: List[Tuple[str, float]] = []
    for _rms, pin, fv, period, count, cross in found:
        if _is_other(ft, fv, period, count, cross[-1], f0):
            others.append((pin, 1.0 / period))
    rhythm = Rhythm(
        f0=f0,
        periods=best_count,
        pin=best_pin,
        drift=_last_drift(ft, strong_vals, f0, ft[-1], strong_rms),
        others=tuple(others),
        end=ft[-1],
        last=best_cross[-1],
    )
    return rhythm, strong_pin, strong_cross, found[0][3]


def _starts_like(ft: Sequence[float], values: Sequence[float], burst: Sequence[float], other: Sequence[float], tol: float) -> bool:
    """Whether a burst has the edge distances and the current (within 10 %) of the start of another burst."""
    if not 2 <= len(burst) <= len(other):
        return False
    if any(abs((b - a) - (d - c)) > tol for a, b, c, d in zip(burst, burst[1:], other, other[1:])):
        return False
    now, then = (_ac_rms(*cut(ft, values, e[0], e[len(burst) - 1])) for e in (burst, other))
    return abs(now - then) <= 0.10 * max(now, then)  # the ripple of the load can change it from burst to burst


def find_rhythm(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    least: int = 3,
) -> Rhythm:
    """Find the steady switching frequency shown by simulated pin currents.

    When the switching pauses in the second half of the record, the answer describes the last time with switching.
    """
    if len(times) < 2 or not currents:
        raise ValueError(_NO_RHYTHM)
    ft = [float(t) for t in times]
    for t0, t1 in zip(ft, ft[1:]):
        if t1 < t0:
            raise ValueError("times must be non-decreasing.")
    if ft[-1] <= ft[0]:
        raise ValueError(_NO_RHYTHM)

    whole: Optional[Rhythm] = None
    try:
        whole, strong, cross, period = _steady_rhythm(ft, currents, least)
        values = [float(v) for v in currents[strong]]
    except ValueError:
        # The record can end less than `least` periods after a pause. Then the usual distance of the edges is the period.
        _rms, strong, values, _th, _vh = _rank_pins(ft, currents, 0.5 * (ft[0] + ft[-1]))[0]
        cross = pin_crossings(ft, values)
        if len(cross) <= least:
            raise
        period = statistics.median(b - a for a, b in zip(cross, cross[1:]))
    t_end = ft[-1]
    near_end = 1e-6 * period
    # The first half does not count, because a converter that starts can stop for some time.
    pauses = _pauses(ft, values, cross, period)
    if not pauses or pauses[-1][1] <= 0.5 * (ft[0] + t_end):
        if whole is None:
            raise ValueError(_NO_RHYTHM)
        return whole

    # The times with switching between the pauses, the last one first.
    begins = [ft[0]] + [stop for _start, stop in pauses]
    stops = [start for start, _stop in pauses] + [t_end]
    parts = [(a, b) for a, b in zip(begins, stops) if b - a > near_end][::-1]

    def edges(start: float, stop: float) -> List[float]:
        return [c for c in cross if start - near_end <= c <= stop + near_end]

    for start, stop in parts + [(ft[0], pauses[-1][0])]:
        if whole is None and sum(c > stop + near_end for c in cross) > least:
            # The switching after this time is not steady. A burst that starts like this one is the same state, cut by the end of
            # the record. For all else, an older state would be a wrong answer.
            later = [edges(a, b) for a, b in parts if a >= stop - near_end]
            if not all(_starts_like(ft, values, burst, edges(start, stop), 0.02 * period) for burst in later if burst):
                break
        if stop - start < least * period:
            continue
        piece: Dict[str, List[float]] = {}
        t_piece: List[float] = []
        for pin, vals in currents.items():
            t_piece, piece[pin] = cut(ft, vals, start, stop)
        try:
            part, pin, part_cross, _period = _steady_rhythm(t_piece, piece, least)
        except ValueError:
            continue
        # The last pulse before a pause is no full period: end at its first edge.
        done = part_cross[-1] if stop - part_cross[-1] <= 1.5 * period else stop
        pause = next((p for p in pauses if p[0] >= stop - near_end), pauses[-1])
        before = [c for c in (part_cross if pause[0] >= stop - near_end else cross) if c <= pause[0]]
        shown = before[-1] if before and pause[0] - before[-1] <= period else pause[0]
        count = _walk_back(before, 1)[1] if pause[1] <= start + near_end and before and shown == before[-1] else 0
        return replace(part, end=done, drift=_last_drift(t_piece, piece[pin], part.f0, done, _ac_rms(t_piece, piece[pin])), pause=(shown, pause[1]), before=count)
    if whole is None:
        raise ValueError(_NO_RHYTHM)
    return whole


def kirchhoff_error(currents: Sequence[complex]) -> float:
    """Return |sum(currents)| / max(|I|) for a list of pin phasors, or 0.0 if empty/all zero."""
    if not currents:
        return 0.0
    largest = max(abs(c) for c in currents)
    if largest == 0.0:
        return 0.0
    return abs(sum(currents)) / largest
