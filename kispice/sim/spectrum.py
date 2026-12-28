"""FFT spectrum of a transient trace with uneven time steps."""

from __future__ import annotations

import cmath
import csv
import io
import math
import statistics
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..expr import ExprError, Wave, _window

WINDOWS = ("rect", "hann", "blackman", "flattop")
MIN_SAMPLES = 16
MIN_POINTS = 1024
MAX_POINTS = 65536


@dataclass
class Spectrum:
    """Result of a spectrum calculation."""

    frequencies: List[float]
    amplitudes: List[complex]
    resolution: float
    top: float
    peaks: List[Dict[str, float]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    window: str = "hann"

    @property
    def magnitudes(self) -> List[float]:
        return [abs(v) for v in self.amplitudes]

    def answer(self, label: str = "") -> Dict[str, Any]:
        return {
            "label": label,
            "x": self.frequencies,
            "y": self.magnitudes,
            "resolution": self.resolution,
            "top": self.top,
            "peaks": self.peaks,
            "notes": self.notes,
        }


_WINDOW_COEFFS: Dict[str, Tuple[float, ...]] = {
    "rect": (1.0,),
    "hann": (0.5, 0.5),
    "blackman": (0.42, 0.5, 0.08),
    "flattop": (0.21557895, 0.41663158, 0.277263158, 0.083578947, 0.006947368),
}


def _window_weights(name: str, n: int) -> List[float]:
    coeffs = _WINDOW_COEFFS.get(name.lower())
    if coeffs is None:
        raise ExprError("Unknown window %r. Choose one of %s." % (name, ", ".join(WINDOWS)))
    if len(coeffs) == 1:
        return [coeffs[0]] * n
    two_pi = 2.0 * math.pi / n
    return [sum((-a if j % 2 else a) * math.cos(j * two_pi * k) for j, a in enumerate(coeffs)) for k in range(n)]


def _window_response(coeffs: Sequence[float], d: float) -> float:
    """Magnitude (up to a common factor) of a cosine-sum window's transform at d bins from the peak."""
    nearest = round(d)
    if abs(d - nearest) < 1e-12:
        idx = abs(nearest)
        if idx == 0:
            return abs(math.pi * coeffs[0])
        return abs(0.5 * math.pi * coeffs[idx]) if idx < len(coeffs) else 0.0
    total = sum((-a if j % 2 else a) * d / (d * d - j * j) for j, a in enumerate(coeffs))
    return abs(math.sin(math.pi * d) * total)


def _estimate_shift(coeffs: Sequence[float], ratio: float) -> float:
    """Find d in [0, 0.5] where W(1 - d) / W(d) = ratio, by bisection."""
    r_low = _window_response(coeffs, 1.0) / _window_response(coeffs, 0.0)
    if ratio <= r_low:
        return 0.0
    if ratio >= 1.0:
        return 0.5
    lo, hi = 0.0, 0.5
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if _window_response(coeffs, 1.0 - mid) / _window_response(coeffs, mid) < ratio:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _choose_points(x: Sequence[float], points: int) -> int:
    if points:
        if points < MIN_SAMPLES or points > MAX_POINTS or (points & (points - 1)) != 0:
            raise ExprError("points must be 0 or a power of 2 between %d and %d." % (MIN_SAMPLES, MAX_POINTS))
        return points
    steps = [b - a for a, b in zip(x, x[1:]) if b > a]
    if not steps:
        raise ExprError("The time axis does not advance.")
    median_step = statistics.median(steps)
    duration = x[-1] - x[0]
    needed = max(MIN_POINTS, int(math.ceil(duration / median_step)))
    n = MIN_POINTS
    while n < needed and n < MAX_POINTS:
        n <<= 1
    return min(n, MAX_POINTS)


def _resample(x: Sequence[float], y: Sequence[float], n: int) -> Tuple[List[float], float]:
    """Resample onto n evenly spaced points covering [x[0], x[-1]) with linear interpolation."""
    t0 = x[0]
    dt = (x[-1] - t0) / n
    out = [0.0] * n
    j = 0
    last = len(x) - 1
    for k in range(n):
        t = t0 + k * dt
        while j < last - 1 and x[j + 1] < t:
            j += 1
        x0, x1 = x[j], x[j + 1]
        if x1 <= x0:
            out[k] = float(y[j + 1])
        else:
            frac = (t - x0) / (x1 - x0)
            out[k] = float(y[j]) + (float(y[j + 1]) - float(y[j])) * min(max(frac, 0.0), 1.0)
    return out, dt


def fft(values: Sequence[complex]) -> List[complex]:
    """Iterative radix-2 Cooley-Tukey FFT. len(values) must be a power of 2."""
    n = len(values)
    if n <= 1:
        return list(values)
    if (n & (n - 1)) != 0:
        raise ExprError("FFT length must be a power of 2.")
    data = [complex(v) for v in values]
    # Bit-reversal permutation.
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            data[i], data[j] = data[j], data[i]
    # Iterative butterfly stages.
    size = 2
    while size <= n:
        half = size >> 1
        step_angle = -2.0 * math.pi / size
        w_step = cmath.exp(1j * step_angle)
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                u = data[start + k]
                t = w * data[start + k + half]
                data[start + k] = u + t
                data[start + k + half] = u - t
                w *= w_step
        size <<= 1
    return data


def _find_peaks(freqs: Sequence[float], mags: Sequence[float], resolution: float, window: str = "hann", limit: int = 10) -> List[Dict[str, float]]:
    coeffs = _WINDOW_COEFFS.get(window.lower())
    if coeffs is None:
        raise ExprError("Unknown window %r. Choose one of %s." % (window, ", ".join(WINDOWS)))
    w0 = _window_response(coeffs, 0.0)
    use_bin_amp = window.lower() == "flattop"
    peaks: List[Dict[str, float]] = []
    for k in range(1, len(mags) - 1):
        m = mags[k]
        if m <= 0.0 or m < mags[k - 1] or m <= mags[k + 1]:
            continue
        left, right = mags[k - 1], mags[k + 1]
        if right >= left:
            d = _estimate_shift(coeffs, right / m)
            shift = d
        else:
            d = _estimate_shift(coeffs, left / m)
            shift = -d
        # One line gives a fixed value on the other side too. Another value there means a second line close to it: keep the value of the point.
        other = _window_response(coeffs, 1.0 + d) / _window_response(coeffs, d)
        if abs(min(left, right) / m - other) > 0.15:
            shift = d = 0.0
        f_peak = (k + shift) * resolution
        val_peak = m if use_bin_amp else m * (w0 / _window_response(coeffs, d))
        peaks.append({"f": f_peak, "value": val_peak})
    peaks.sort(key=lambda p: -p["value"])
    floor = 1e-6 * max(mags, default=0.0)  # below it is the rounding of the solver
    return [p for p in peaks[:limit] if p["value"] > floor]


def spectrum(wave: Wave, low: Optional[float] = None, high: Optional[float] = None,
             window: str = "hann", points: int = 0) -> Spectrum:
    """Compute the single-sided FFT spectrum of a transient Wave."""
    if not isinstance(wave, Wave) or wave.axis != "time":
        raise ExprError("Spectrum needs a transient trace.")
    if wave.is_complex:
        raise ExprError("Spectrum needs a real transient trace.")
    if len(wave) < MIN_SAMPLES:
        raise ExprError("Spectrum needs at least %d samples (got %d)." % (MIN_SAMPLES, len(wave)))
    if low is not None and high is not None and low >= high:
        raise ExprError("Spectrum start time must be less than end time.")
    part = _window(wave, low, high) if low is not None or high is not None else wave
    if len(part) < MIN_SAMPLES:
        raise ExprError("Spectrum needs at least %d samples in the window (got %d)." % (MIN_SAMPLES, len(part)))
    if part.x[-1] <= part.x[0]:
        raise ExprError("Spectrum needs a time window wider than 0.")
    key = window.lower()
    n = _choose_points(part.x, int(points))
    weights = _window_weights(key, n)
    gain = math.fsum(weights) / n
    samples, dt = _resample(part.x, part.y, n)
    mean = math.fsum(samples) / n
    windowed = [(v - mean) * w for v, w in zip(samples, weights)]
    raw = fft(windowed)
    resolution = 1.0 / (n * dt)
    half = n // 2
    scale = 2.0 / (n * gain)
    freqs = [k * resolution for k in range(half + 1)]
    amps = [complex(mean, 0.0)] + [raw[k] * scale for k in range(1, half)] + [raw[half] * (scale * 0.5)]
    mags = [abs(v) for v in amps]
    top = freqs[-1]
    peaks = _find_peaks(freqs, mags, resolution, key)
    notes: List[str] = []
    steps = statistics.median(b - a for a, b in zip(part.x, part.x[1:]) if b > a)
    if len(part) - 1 > n and part.x[-1] - part.x[0] > 1.01 * n * steps:
        notes.append("The window has more time steps than the %d points of the spectrum. Signals above %.3g Hz can show as false peaks: use a shorter window%s." % (n, top, "" if n == MAX_POINTS else " or more points"))
    elif peaks:
        largest = peaks[0]["value"]
        cutoff = 0.9 * top
        high_band = max((m for f, m in zip(freqs, mags) if f >= cutoff), default=0.0)
        if largest > 0.0 and high_band > 0.01 * largest:
            notes.append("The largest value in the top tenth of the band is above 1 % of the largest peak: the time steps are too coarse.")
        if peaks[0]["f"] * steps > 1.0 / 32.0:
            notes.append("Fewer than 32 transient samples per cycle of the strongest peak. Small peaks may be sampling artifacts. Reduce Longest step and rerun.")
    return Spectrum(freqs, amps, resolution, top, peaks, notes, key)


def spectrum_csv(traces: Sequence[Dict[str, Any]], *, line_end: str = "\n") -> str:
    """Format one or more spectrum traces as CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator=line_end)
    head = ["frequency"]
    for i, tr in enumerate(traces):
        name = tr.get("label") or ("step%d" % (i + 1) if len(traces) > 1 else "magnitude")
        head.append(name)
    writer.writerow(head)
    if traces:
        x = traces[0]["x"]
        for k, freq in enumerate(x):
            row = ["%.12g" % freq]
            for tr in traces:
                ys = tr["y"]
                row.append("%.12g" % ys[k] if k < len(ys) else "")
            writer.writerow(row)
    return buf.getvalue()
