"""Magnetic near-field map of a board from simulated transient currents."""

from __future__ import annotations

import copy
import math
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..emi import (
    FieldMap,
    Loop,
    Segment,
    SheetGrid,
    cut,
    find_loops,
    find_other_frequencies,
    find_rhythm,
    loop_area,
    mismatch_ratio,
    phasors,
    pin_crossings,
    sheet_resistance,
)
from ..emi.sheet import LOW_FREQUENCY_NOTE
from ..expr import ExprError
from ..kicad.board import Board
from ..layout.currents import (
    BoardCurrents,
    Source,
    Terminal,
    board_segments,
    layer_heights,
)
from ..layout.gaps import GapReport, find_gaps
from ..layout.planes import Plane, board_box, layer_plane, nearest_plane
from ..ngspice.engine import Cancelled
from ..thermal.grid import Settings
from ..thermal.solve import Cancelled as ThermalCancelled
from .copper import CONNECTORS, SMALL_PART, _bench_ends, _bench_pad

LEAST_PERIODS = 3        # fewest steady periods when the user gives no frequency
MOST_PERIODS = 10        # most trailing periods used for phasors and hot loops
REST = 0.02              # largest net KCL residual / max pin current before refusing a line
REST_BOARD = 0.05        # largest BoardCurrents.rest before refusing a line or loop
POINTS = 128             # grid points along the longer side of the field map
MARGIN = 5.0             # mm added on each side of board_box for the default map area
HEIGHT = 5.0             # mm default height above the viewer copper
LOOPS = 3                # most hot loops kept in the result
TARGETS = (5e6, 30e6)    # Hz target frequencies above 3 * f0 when lines is None
MOST_TARGET_H = 3000     # highest harmonic for automatic targets: a 100 Hz circuit has only error at 5 MHz
MOST_LINES = 6           # most spectrum lines allowed
STRONGEST = 8            # highest multiple of f0 checked for the strongest line of the board
WIRING = 50e-9           # H, a smaller inductor in the circuit is the wiring of a loop
SETTLED = 0.05           # largest change of a fundamental current / the largest one before the circuit is "not settled"
BENCH_SHARE = 0.1        # share of max pin current above which a bench item gets a note

_C = 299792458.0         # m/s speed of light in vacuum
_Z_NEED_RE = re.compile(r"use z >= ([0-9.eE+-]+) m")
_SIN_RE = re.compile(r"\bSIN\s*\(([^)]+)\)", re.IGNORECASE)
_PULSE_RE = re.compile(r"\bPULSE\s*\(([^)]+)\)", re.IGNORECASE)

ProgressFunc = Callable[[str, float], None]


@dataclass(frozen=True)
class Line:
    """One spectrum line requested for the magnetic field map."""

    harmonic: int
    freq: float
    refused: str = ""


@dataclass
class Capture:
    """Everything read from a transient result before it closes."""

    f0: float
    periods: int
    pin: str
    drift: float
    cap: float
    lines: List[Line]
    sources: List[Source]
    loops: List[Loop]
    open: List[Dict[str, Any]]
    pads: List[Dict[str, Any]]
    notes: List[str]
    _bench_items: Set[str] = field(default_factory=set, repr=False)
    _pad_map: Dict[str, str] = field(default_factory=dict, repr=False)
    _net_line_max: Dict[str, List[float]] = field(default_factory=dict, repr=False)
    _line_max: List[float] = field(default_factory=list, repr=False)
    _loop_steps: List[int] = field(default_factory=list, repr=False)


def _check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")


_FREQ_UNITS = ((1.0, "Hz"), (1e3, "kHz"), (1e6, "MHz"), (1e9, "GHz"))


def _fmt_freq(freq: float, digits: int = 3) -> str:
    idx = 0
    for i, (size, _unit) in enumerate(_FREQ_UNITS):
        if abs(freq) >= size:
            idx = i
    text = "%.*g" % (digits, freq / _FREQ_UNITS[idx][0])
    if idx + 1 < len(_FREQ_UNITS) and abs(float(text)) >= 1000.0:
        idx += 1
        text = "%.*g" % (digits, freq / _FREQ_UNITS[idx][0])
    return "%s %s" % (text, _FREQ_UNITS[idx][1])


def _ac_rms(tx: Sequence[float], vy: Sequence[float]) -> float:
    if len(tx) < 2:
        return 0.0
    span = tx[-1] - tx[0]
    if span <= 0.0:
        return 0.0
    mean_v = sum(0.5 * (tx[i + 1] - tx[i]) * (vy[i] + vy[i + 1]) for i in range(len(tx) - 1)) / span
    mean_sq = sum(0.5 * (tx[i + 1] - tx[i]) * ((vy[i] - mean_v) ** 2 + (vy[i + 1] - mean_v) ** 2) for i in range(len(tx) - 1)) / span
    return math.sqrt(max(0.0, mean_sq))


def _fmt_time(t: float) -> str:
    at = abs(t)
    if at == 0.0:
        return "0 s"
    if at >= 1.0:
        return "%.3g s" % t
    if at >= 1e-3:
        return "%.3g ms" % (t * 1e3)
    if at >= 1e-6:
        return "%.3g us" % (t * 1e6)
    return "%.3g ns" % (t * 1e9)


def _bench_generator_freqs(result: Any, bench: Optional[Any] = None) -> List[float]:
    """Return fixed frequencies (Hz) of signal generators found in bench or result.deck."""
    freqs: List[float] = []

    def add_freq(val: Any) -> None:
        try:
            f = float(val)
        except (TypeError, ValueError):
            return
        if math.isfinite(f) and f > 0.0 and f not in freqs:
            freqs.append(f)

    if bench is not None:
        items = bench.get("items", ()) if isinstance(bench, Mapping) else bench
        for item in items:
            if not isinstance(item, Mapping):
                continue
            if item.get("type") == "generator" or "frequency" in item:
                if item.get("shape", "") not in ("dc", "pwl", "csv"):
                    add_freq(item.get("frequency"))

    deck = getattr(result, "deck", None)
    if deck is not None:
        generators = set(getattr(deck, "generators", ()) or ())
        tags = getattr(deck, "tags", None) or {}
        lines = getattr(deck, "lines", None) or ()
        gen_sources = {
            ("v_%s_set" % str(tags[name])).lower()
            for name in generators
            if name in tags
        }
        if gen_sources and lines:
            for line in lines:
                parts = line.strip().split(None, 1)
                if not parts or parts[0].lower() not in gen_sources:
                    continue
                m_sin = _SIN_RE.search(line)
                if m_sin:
                    nums = m_sin.group(1).replace(",", " ").split()
                    if len(nums) >= 3:
                        add_freq(nums[2])
                    continue
                m_pulse = _PULSE_RE.search(line)
                if m_pulse:
                    nums = m_pulse.group(1).replace(",", " ").split()
                    if len(nums) >= 7:
                        try:
                            per = float(nums[6])
                        except ValueError:
                            continue
                        if math.isfinite(per) and per > 0.0:
                            add_freq(1.0 / per)
    return freqs


def _generator_near(freq: float, result: Any, bench: Optional[Any] = None, share: float = 0.02) -> Optional[float]:
    """Return the frequency of the bench generator that is nearest to freq, or None when it is more than share away."""
    best = min(_bench_generator_freqs(result, bench=bench), key=lambda f: abs(freq - f) / f, default=None)
    return best if best is not None and abs(freq - best) <= share * best else None


def _second_freq_notes(others: Sequence[Tuple[str, float]], f0: float) -> List[str]:
    """Build one note per part whose pin repeats at a frequency not fitting f0."""
    out: List[str] = []
    seen_parts: Set[str] = set()
    for opin, ofreq in others:
        part = opin.rsplit(".", 1)[0]
        if part in seen_parts:
            continue
        seen_parts.add(part)
        out.append(
            "The current of %s repeats at %s, not at a multiple of %s; the map does not show it correctly."
            % (opin, _fmt_freq(ofreq), _fmt_freq(f0))
        )
    return out


def _mean_level(wave: Tuple[Sequence[float], Sequence[float]], f0: float, periods: int, end: float) -> float:
    """Return |I1| of the last whole periods before end."""
    t, v = cut(wave[0], wave[1], end - periods / f0, end)
    return abs(phasors(t, v, f0, [1]).amplitudes[1]) if len(t) >= 2 else 0.0


def _settling_check(
    pin_waves: Mapping[str, Tuple[List[float], List[float]]],
    f0: float,
    periods: int,
    t_first: float,
    t_win_end: float,
    skip: Sequence[str] = (),
) -> Tuple[float, str, float, float, int]:
    """Check fundamental |I1| across each period of the window and one window length before it.

    Return (change / largest |I1| of all checked pins, pin, lowest |I1|, highest |I1|, periods checked) for the pin with
    the largest change. skip has the pins that repeat at another frequency.
    """
    nothing = (0.0, "", 0.0, 0.0, 0)
    if f0 <= 0.0 or periods < 1:
        return nothing
    period = 1.0 / f0
    t_check_start = max(t_first, t_win_end - 2.0 * periods * period)
    n_check = int(math.floor((t_win_end - t_check_start) / period + 1e-9))
    if n_check < 2:
        return nothing

    # Rank pins by AC RMS in the first and the last checked period, so that a slow load current does not hide the switching.
    ranked: List[Tuple[float, str, List[float], List[float]]] = []
    for pid, (tx, vy) in pin_waves.items():
        if pid in skip:
            continue
        th, vh = cut(tx, vy, t_win_end - n_check * period, t_win_end)
        if len(th) >= 2:
            ends = (t_win_end, t_win_end - (n_check - 1) * period)
            rms = max(_ac_rms_wave(*cut(th, vh, tp_b - period, tp_b)) for tp_b in ends)
            ranked.append((rms, pid, th, vh))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    if not ranked or ranked[0][0] <= 0.0:
        return nothing

    found: List[Tuple[float, str, float, float]] = []
    for rms, pid, tx, vy in ranked:
        if rms < 0.1 * ranked[0][0]:
            break
        mags: List[float] = []
        for m in range(n_check):
            tp_b = t_win_end - m * period
            tw, vw = cut(tx, vy, tp_b - period, tp_b)
            if len(tw) >= 2:
                mags.append(abs(phasors(tw, vw, f0, [1]).amplitudes[1]))
        if len(mags) >= 2:
            found.append((max(mags) - min(mags), pid, min(mags), max(mags)))
    largest = max((item[3] for item in found), default=0.0)
    if largest <= 1e-9 * ranked[0][0]:
        return nothing
    change, worst_pin, lo, hi = max(found, key=lambda item: item[0])
    return change / largest, worst_pin, lo, hi, n_check


def _refine_f0_and_uncertainty(
    crossings: Sequence[float],
    f0: float,
    t_win_start: float,
    t_win_end: float,
    periods: int,
    harmonics: Sequence[int],
    cap: float,
) -> Tuple[float, Dict[int, float]]:
    """Refine f0 by linear fit of window crossings when phase error exceeds 0.1 cycle."""
    if f0 <= 0.0 or periods < 1 or not crossings:
        return f0, {}
    period = 1.0 / f0
    win_cross = [
        t for t in crossings
        if t_win_start - 0.25 * period <= t <= t_win_end + 0.25 * period
    ]
    n = len(win_cross)
    if n < 3:
        return f0, {}
    ks = [round((t - win_cross[0]) / period) for t in win_cross]
    span_k = ks[-1] - ks[0]
    if span_k <= 0:
        return f0, {}
    k_bar = sum(ks) / n
    t_bar = sum(win_cross) / n
    s_kk = sum((k - k_bar) ** 2 for k in ks)
    if s_kk <= 0.0:
        return f0, {}
    b = sum((k - k_bar) * (t - t_bar) for k, t in zip(ks, win_cross)) / s_kk
    if b <= 0.0:
        return f0, {}
    a = t_bar - b * k_bar
    ss_res = sum((t - (a + b * k)) ** 2 for k, t in zip(ks, win_cross))
    s = math.sqrt(ss_res / (n - 2))

    active = [h for h in harmonics if h * f0 <= cap]
    if not active:
        return f0, {}
    h_max = max(active)
    se_end = math.sqrt(2.0) * s / span_k
    if (se_end / period) * periods * h_max <= 0.1:
        return f0, {}

    # Refine f0 if the fitted period is within 2 % of the initial period.
    f_fit = 1.0 / b
    t_use = b if abs(b - period) <= 0.02 * period else period
    f_use = f_fit if t_use == b else f0
    se_fit = math.sqrt(ss_res / ((n - 2) * s_kk))
    unc: Dict[int, float] = {}
    for h in active:
        if h * f_use > cap:
            continue
        cycles = (se_fit / t_use) * periods * h
        if cycles > 0.1:
            unc[h] = cycles
    return f_use, unc


def _sig4(value: float) -> float:
    if not math.isfinite(value) or value == 0.0:
        return 0.0
    return float("%.4g" % value)


def _dedupe(items: Sequence[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for text in items:
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _interp_to(src_t: Sequence[float], src_v: Sequence[float], dst_t: Sequence[float]) -> List[float]:
    """Linearly interpolate (src_t, src_v) onto dst_t."""
    if len(src_t) == len(dst_t) and all(a == b for a, b in zip(src_t, dst_t)):
        return [float(v) for v in src_v]
    out: List[float] = []
    j = 0
    last = len(src_t) - 2
    for t in dst_t:
        if t <= src_t[0]:
            out.append(float(src_v[0]))
            continue
        if t >= src_t[-1]:
            out.append(float(src_v[-1]))
            continue
        while j < last and src_t[j + 1] < t:
            j += 1
        t0, t1 = src_t[j], src_t[j + 1]
        if t1 <= t0:
            out.append(float(src_v[j + 1]))
        else:
            frac = (t - t0) / (t1 - t0)
            out.append(float(src_v[j]) + frac * (float(src_v[j + 1]) - float(src_v[j])))
    return out


def _ac_rms_wave(times: Sequence[float], values: Sequence[float]) -> float:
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


def _from_m(pt: Tuple[float, float, float], side: str) -> Tuple[float, float]:
    sx = -1.0 if side == "back" else 1.0
    return sx * pt[0] * 1e3, -pt[1] * 1e3


def _inductors(result: Any) -> Set[str]:
    """Return the inductors and beads with two pins. Their current has no step. A small inductor stands for the wiring of a hot loop, and its current can have one."""
    out: Set[str] = set()
    for ref, comp in result.design.components.items():
        model = result.models.get(ref)
        if len(comp.pins) == 2 and (comp.prefix in ("L", "FB") or model and model.kind in ("L", "bead")):
            if not (model and "L" in model.params and model.p("L") < WIRING):
                out.add(ref)
    return out


def capture(
    result: Any,
    board: Board,
    frequency: Optional[float] = None,
    lines: Optional[Sequence[float]] = None,
    pads: Optional[Mapping[str, str]] = None,
    cancel: Optional[threading.Event] = None,
    bench: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Capture:
    """Read currents, switching frequency, spectrum lines and hot loops from a transient result."""
    _check_cancel(cancel)
    if result.kind != "tran":
        raise ValueError("The magnetic field needs a transient.")

    ends_by_net = _bench_ends(result)
    pin_waves: Dict[str, Tuple[List[float], List[float]]] = {}  # positive INTO THE PART
    pin_net: Dict[str, str] = {}
    bench_waves: Dict[str, Tuple[str, str, float, List[float], List[float]]] = {}  # end -> (item, net, way, t, v raw)
    bench_items: Set[str] = set()
    missing_pins: Dict[str, List[str]] = {}
    active_nets: List[str] = []
    net_pins: Dict[str, List[str]] = {}
    net_ends: Dict[str, List[str]] = {}

    for net, pins in result.design.nets.items():
        _check_cancel(cancel)
        got_pins: List[str] = []
        miss: List[str] = []
        for pin in pins:
            if pin.id in result.deck.currents:
                try:
                    w = result.trace("I(%s)" % pin.id)
                except ExprError:
                    miss.append(pin.id)
                    continue
                tx = [float(x) for x in w.x]
                vy = [float(y) for y in w.y]
                if len(tx) >= 2:
                    pin_waves[pin.id] = (tx, vy)
                    pin_net[pin.id] = net
                    got_pins.append(pin.id)
                else:
                    miss.append(pin.id)
            else:
                miss.append(pin.id)

        got_ends: List[str] = []
        for end, item, way in ends_by_net.get(net, ()):
            try:
                w = result.trace("I(%s)" % item)
            except ExprError:
                continue
            tx = [float(x) for x in w.x]
            vy = [float(y) for y in w.y]
            if len(tx) >= 2:
                bench_waves[end] = (item, net, float(way), tx, vy)
                bench_items.add(item)
                got_ends.append(end)

        if got_pins or got_ends:
            active_nets.append(net)
            net_pins[net] = got_pins
            net_ends[net] = got_ends
            if miss:
                missing_pins[net] = miss

    if not pin_waves and not bench_waves:
        raise ValueError("No transient currents are available for the magnetic field.")

    # Reference time grid from the first pin wave (or bench wave if no pins exist).
    if pin_waves:
        ref_t = next(iter(pin_waves.values()))[0]
    else:
        ref_t = next(iter(bench_waves.values()))[3]
    t_first = ref_t[0]
    t_end = ref_t[-1]
    notes: List[str] = []
    t_win_end = t_end
    pause: Optional[Tuple[float, float]] = None
    refine = False
    rhythm_pin = ""
    drift = 0.0

    pin_interp: Dict[str, List[float]] = {}
    if pin_waves:
        pin_interp = {pid: _interp_to(tx, vy, ref_t) for pid, (tx, vy) in pin_waves.items()}

    if frequency is None and not pin_waves:
        raise ValueError(
            "KiSpice finds no steady switching period in the currents. "
            "Give the switching frequency, or simulate longer."
        )
    f_user = None
    if frequency is not None:
        f_user = float(frequency)
        if not math.isfinite(f_user) or f_user <= 0.0:
            raise ValueError("The switching frequency must be positive.")

    rhythm = None
    if pin_interp:
        try:
            rhythm = find_rhythm(ref_t, pin_interp, least=LEAST_PERIODS)
        except ValueError:
            if f_user is None:
                raise

    f0 = 0.0
    exact = False  # f0 is the frequency of a generator of the bench
    f_edges = 0.0  # the frequency that the edges show, when KiSpice uses the generator instead
    t_run = t_first  # start of the time with switching that the map can use
    if rhythm is not None:
        rhythm_pin = rhythm.pin
        pause = rhythm.pause
        t_win_end = rhythm.end if rhythm.end > t_first else t_end
        if pause:
            t_run = max(t_first, rhythm.last - (rhythm.periods + 0.1) / rhythm.f0)
        # The strongest pin can repeat at a multiple of the given frequency (converter with 2 phases).
        mult = max(1, round(rhythm.f0 / f_user)) if f_user else 1
        f0 = rhythm.f0 / mult
        # While a circuit settles, its strongest current can repeat some percent beside the generator that drives it.
        f_gen = _generator_near(f0, result, bench, share=0.1)
        if f_gen is not None:
            steady = rhythm.periods // mult
            ratio = mismatch_ratio(ref_t, pin_interp[rhythm.pin], f0, f_gen, steady, rhythm.last)
            exact = ratio > 0.8
            if 0.25 < ratio <= 0.8:
                exact = _settling_check(pin_waves, f_gen, min(MOST_PERIODS, steady), t_run, t_win_end)[0] > SETTLED
            if exact:
                f_edges, f0 = f0, f_gen
        refine = mult == 1 and not exact
        if f_user is not None and abs(f0 - f_user) > 0.02 * f_user:
            f0 = 0.0
        elif f_gen is not None and exact and abs(f_edges - f_gen) > 0.001 * f_gen:
            notes.append("The currents repeat near %s, but not exactly. KiSpice uses the %s of the generator." % (_fmt_freq(f_edges, 5), _fmt_freq(f_gen, 5)))
        elif f_gen is not None and not exact and "%.5g" % f_gen != "%.5g" % f0:
            notes.append(
                "The bench has a generator of %s, but the strongest currents repeat at %s. "
                "KiSpice uses %s. The map does not show the currents of this generator correctly."
                % (_fmt_freq(f_gen, 5), _fmt_freq(f0, 5), _fmt_freq(f0, 5))
            )
    if f0 == 0.0:
        # The user gave a frequency, and the currents do not show it.
        refine, f_edges = False, 0.0
        f_gen = _generator_near(f_user, result, bench)
        exact = f_gen is not None
        f0 = f_gen or f_user
        if rhythm is not None:
            notes.append(
                "The currents show a switching frequency of %s, not %s. "
                "KiSpice keeps %s as given."
                % (_fmt_freq(rhythm.f0), _fmt_freq(f_user), _fmt_freq(f_user))
            )
    if f_user is not None and _fmt_freq(f0) != _fmt_freq(f_user):
        text = "The generator of the bench has %s, not the given %s. KiSpice uses %s." if exact else "The currents repeat at %s, not at the given %s. KiSpice uses %s."
        notes.append(text % (_fmt_freq(f0), _fmt_freq(f_user), _fmt_freq(f0)))

    period = 1.0 / f0
    whole = int(math.floor((t_win_end - t_run) / period + 1e-9))
    if whole < 1:
        t_win_end = t_end
        t_run = t_first
        whole = int(math.floor((t_end - t_first) / period + 1e-9))
        if whole < 1:
            msg = "The run of %s is shorter than one period of %s." % (_fmt_time(t_end - t_first), _fmt_freq(f0))
            if f_user is not None:
                msg += " Is a k or M missing in the switching frequency?"
            raise ValueError(msg)
    periods = min(MOST_PERIODS, whole)
    if f_user is None:
        periods = max(1, min(periods, rhythm.periods))

    others: Sequence[Tuple[str, float]] = ()
    if pin_interp:
        others = find_other_frequencies(ref_t, pin_interp, f0, least=LEAST_PERIODS)
        notes.extend(_second_freq_notes(others, f0))

    if pause:
        notes.append(
            "The switching pauses from %s to %s: the current moves by less than 5 %% of its swing while it switches. "
            "Switching with a much smaller load can look like a pause too. The map shows the time with switching. "
            "The emission of a burst also has lines at the repeat rate of the burst: this map does not show them."
            % (_fmt_time(pause[0]), _fmt_time(pause[1]))
        )

    if pause and rhythm is not None and rhythm.before:
        now, then = (_mean_level(pin_waves[rhythm_pin], f0, min(periods, rhythm.before), stop) for stop in (t_win_end, pause[0]))
        if abs(now - then) > SETTLED * max(now, then):
            notes.append(
                "The fundamental current of %s is %.3g A before the last pause and %.3g A after it. The map shows the time after it."
                % (rhythm_pin, then, now)
            )

    drift, settle_pin, settle_lo, settle_hi, settle_periods = _settling_check(
        pin_waves, f0, periods, t_run, t_win_end, [pin for pin, _freq in others]
    )
    if drift > SETTLED:
        notes.append(
            "The circuit is not settled: in the last %d periods%s, the fundamental current of %s changes between "
            "%.3g A and %.3g A (%.0f %%). Run the transient longer%s."
            % (
                settle_periods,
                " with switching" if pause else "",
                settle_pin,
                settle_lo,
                settle_hi,
                100.0 * (settle_hi - settle_lo) / settle_hi,
                ", or ignore this note when the converter works in bursts" if pause else "",
            )
        )

    t_win_start = max(t_first, t_win_end - periods * period)

    x0, y0, x1, y1 = board_box(board)
    diag_m = math.hypot(x1 - x0, y1 - y0) * 1e-3
    cap = _C / (10.0 * diag_m) if diag_m > 0.0 else math.inf

    # Choose spectrum harmonics.
    if lines is not None:
        if len(lines) > MOST_LINES:
            raise ValueError("At most %d frequencies are allowed." % MOST_LINES)
        harmonics: List[int] = []
        seen_h: Set[int] = set()
        for f_req in lines:
            f_val = float(f_req)
            if not math.isfinite(f_val) or f_val <= 0.0:
                raise ValueError("Frequency must be positive.")
            h = max(1, round(f_val / f0))
            if h not in seen_h:
                seen_h.add(h)
                harmonics.append(h)
    else:
        harmonics = [1]
        seen_h = {1}
        # With a second, slower converter, the strongest current of the board can be at a multiple of f0.
        low = [h for h in range(1, STRONGEST + 1) if h * f0 <= cap]
        if len(low) > 1:
            tops = {h: 0.0 for h in low}
            for tx, vy in pin_waves.values():
                tw, vw = cut(tx, vy, t_win_start, t_win_end)
                if len(tw) >= 2:
                    ph = phasors(tw, vw, f0, low).amplitudes
                    tops = {h: max(tops[h], abs(ph[h])) for h in low}
            strongest = max(low, key=lambda h: tops[h])
            if tops[strongest] > 1.1 * tops[1]:
                seen_h.add(strongest)
                harmonics.append(strongest)
        cand_set: Set[int] = set()
        target_groups: List[List[int]] = []
        for target in TARGETS:
            if target > 3.0 * f0 and target <= cap:
                hc = max(1, round(target / f0))
                if hc > MOST_TARGET_H:
                    continue
                group = [h for h in (hc - 1, hc, hc + 1) if h >= 1 and h <= MOST_TARGET_H and h * f0 <= cap]
                if group:
                    target_groups.append(group)
                    cand_set.update(group)
        if cand_set and pin_waves:
            sorted_cands = sorted(cand_set)
            cand_max: Dict[int, float] = {h: 0.0 for h in sorted_cands}
            for tx, vy in pin_waves.values():
                tw, vw = cut(tx, vy, t_win_start, t_win_end)
                if len(tw) < 2:
                    continue
                ph = phasors(tw, vw, f0, sorted_cands).amplitudes
                for h in sorted_cands:
                    mag = abs(ph[h])
                    if mag > cand_max[h]:
                        cand_max[h] = mag
            for group in target_groups:
                best_h = max(group, key=lambda h: cand_max.get(h, 0.0))
                if best_h not in seen_h:
                    seen_h.add(best_h)
                    harmonics.append(best_h)

    if (refine or f_edges) and rhythm_pin in pin_waves:
        r_tx, r_vy = pin_waves[rhythm_pin]
        r_cross = pin_crossings(r_tx, r_vy)
        f_ref, unc_lines = _refine_f0_and_uncertainty(
            r_cross, f_edges or f0, t_win_start, t_win_end, periods, harmonics, cap
        )
        if refine and f_ref != f0:
            f0 = f_ref
            period = 1.0 / f0
            while periods > 1 and t_win_end - periods * period < t_first - 1e-12 * period:
                periods -= 1
            t_win_start = max(t_first, t_win_end - periods * period)
        for h_unc, cycles in sorted(unc_lines.items()):
            notes.append(
                "At %s (harmonic %d), the uncertainty of the switching frequency adds %.2f cycles "
                "over the window; the level of this line may be wrong."
                % (_fmt_freq(h_unc * f0), h_unc, cycles)
            )

    _check_cancel(cancel)

    # Phasors of all waves at all harmonics, positive INTO THE COPPER.
    max_ac_rms = 0.0
    pin_phasors: Dict[str, List[complex]] = {}
    for pid, (tx, vy) in pin_waves.items():
        tw, vw = cut(tx, [-v for v in vy], t_win_start, t_win_end)
        max_ac_rms = max(max_ac_rms, _ac_rms(tw, vw))
        ph = phasors(tw, vw, f0, harmonics).amplitudes if len(tw) >= 2 else {}
        pin_phasors[pid] = [ph.get(h, 0j) for h in harmonics]

    bench_phasors: Dict[str, List[complex]] = {}
    for end, (_item, _net, way, tx, vy) in bench_waves.items():
        tw, vw = cut(tx, [way * v for v in vy], t_win_start, t_win_end)
        max_ac_rms = max(max_ac_rms, _ac_rms(tw, vw))
        ph = phasors(tw, vw, f0, harmonics).amplitudes if len(tw) >= 2 else {}
        bench_phasors[end] = [ph.get(h, 0j) for h in harmonics]

    n_lines = len(harmonics)
    line_max: List[float] = []
    net_line_max: Dict[str, List[float]] = {}
    for net in active_nets:
        net_line_max[net] = [
            max((abs(pin_phasors[pid][k]) for pid in net_pins[net]), default=0.0)
            for k in range(n_lines)
        ]
    for k in range(n_lines):
        m_pin = max((abs(pin_phasors[pid][k]) for pid in pin_phasors), default=0.0)
        if m_pin == 0.0:
            m_pin = max((abs(bench_phasors[end][k]) for end in bench_phasors), default=0.0)
        line_max.append(m_pin)

    # Resolve pads for bench terminals.
    named = dict(pads or {})
    end_nets = {end: net for net, found in ends_by_net.items() for end, _item, _way in found}
    open_out: List[Dict[str, Any]] = []
    pads_out: List[Dict[str, Any]] = []
    pad_map: Dict[str, str] = {}
    placed_ends: Dict[str, List[Tuple[str, str]]] = {}  # net -> [(end, pad)]
    unpadded_ends: Dict[str, List[str]] = {}  # net -> why its bench terminals have no pad

    for net in active_nets:
        ends = net_ends[net]
        if not ends:
            continue
        info: Dict[str, Tuple[Optional[str], List[str], bool]] = {}
        wrong: Dict[str, str] = {}  # terminal -> the pad that the user named, when it is not on the net
        first_pad = ""
        for end in ends:
            pad, why, choices, is_named = _bench_pad(net, end, result.design, board, named, end_nets)
            info[end] = (pad, choices, is_named)
            if why.startswith("the pad "):
                wrong[end] = why[0].upper() + why[1:]
            if pad is not None and not first_pad:
                first_pad = pad
        for end in ends:
            pad, choices, is_named = info[end]
            if pad is None and first_pad:
                ev = bench_phasors[end]
                pmax = net_line_max[net]
                if all(pmax[k] > 0.0 and abs(ev[k]) <= SMALL_PART * pmax[k] for k in range(n_lines)):
                    pad = first_pad
                    is_named = False
            if pad is None:
                open_out.append({"net": net, "end": end, "choices": choices})
                unpadded_ends.setdefault(net, []).append(wrong.get(end, "%s has no pad on net %s. Name the pad" % (end, net)))
            else:
                pad_map[end] = pad
                pads_out.append({"net": net, "end": end, "pad": pad, "choices": choices, "named": is_named})
                placed_ends.setdefault(net, []).append((end, pad))

    # Build mutable current lists per net and terminal for KCL check & adjustment.
    # key is ("pin", pid, pid) or ("bench", end, pad)
    net_terms: Dict[str, List[Tuple[str, str, str, List[complex]]]] = {}
    for net in active_nets:
        rows: List[Tuple[str, str, str, List[complex]]] = []
        for pid in net_pins[net]:
            rows.append(("pin", pid, pid, list(pin_phasors[pid])))
        for end, pad in placed_ends.get(net, ()):
            rows.append(("bench", end, pad, list(bench_phasors[end])))
        net_terms[net] = rows

    line_objs: List[Line] = []
    for k, h in enumerate(harmonics):
        freq = h * f0
        if freq > cap:
            reason = "%s is above the limit of this method for a board of this size (%s)." % (
                _fmt_freq(freq),
                _fmt_freq(cap),
            )
            line_objs.append(Line(harmonic=h, freq=freq, refused=reason))
            continue

        failed: List[Tuple[float, str]] = []
        for net in active_nets:
            rows = net_terms[net]
            if not rows:
                continue
            total = sum((r[3][k] for r in rows), 0j)
            rest = abs(total)
            if line_max[k] > 0.0 and rest > REST * line_max[k]:
                pct = 100.0 * rest / line_max[k]
                why_parts: List[str] = []
                why_parts.extend(unpadded_ends.get(net, ()))
                miss = [p for p in missing_pins.get(net, []) if result.design.components[p.rsplit(".", 1)[0]].prefix not in CONNECTORS]
                if miss:
                    why_parts.append("no current for %s" % ", ".join(miss[:3]))
                if why_parts:
                    failed.append((rest, "net %s (%.1f %%): %s" % (net, pct, "; ".join(why_parts))))
                else:
                    failed.append((rest, "net %s (%.1f %%)" % (net, pct)))
            elif rows and total != 0j:
                biggest = max(rows, key=lambda r: abs(r[3][k]))
                biggest[3][k] -= total

        if failed:
            line_peak = max(
                [abs(pin_phasors[pid][k]) for pid in pin_phasors]
                + [abs(bench_phasors[end][k]) for end in bench_phasors],
                default=0.0,
            )
            if max_ac_rms > 0.0 and line_peak < 1e-6 * max_ac_rms:
                line_objs.append(Line(harmonic=h, freq=freq, refused="No measurable current at this frequency (below the numerical floor)."))
            else:
                failed.sort(key=lambda item: -item[0])
                msg = "Currents do not add up: %s." % "; ".join(text for _r, text in failed[:3])
                line_objs.append(Line(harmonic=h, freq=freq, refused=msg))
        else:
            line_objs.append(Line(harmonic=h, freq=freq, refused=""))

    # Group terminals into Source objects.
    part_terms: Dict[str, List[Terminal]] = {}
    bench_terms: Dict[str, List[Terminal]] = {}
    for net in active_nets:
        for kind, name, pad, cur in net_terms[net]:
            term = Terminal(net=net, pad=pad, currents=tuple(cur))
            if kind == "pin":
                ref = name.rsplit(".", 1)[0]
                part_terms.setdefault(ref, []).append(term)
            else:
                item = bench_waves[name][0]
                bench_terms.setdefault(item, []).append(term)

    sources: List[Source] = [
        Source(name=ref, terminals=tuple(terms), bench=False)
        for ref, terms in part_terms.items()
    ] + [
        Source(name=item, terminals=tuple(terms), bench=True)
        for item, terms in bench_terms.items()
    ]

    # Bench share note for lines above 1.5 * f0. A generator and a load are signals of the test, not a supply.
    for item, terms in bench_terms.items():
        if item in result.deck.loads or item in result.deck.generators:
            continue
        best_share = 0.0
        best_freq = 0.0
        for k, ln in enumerate(line_objs):
            if ln.refused or ln.freq <= 1.5 * f0 or line_max[k] <= 0.0:
                continue
            item_max = max((abs(t.currents[k]) for t in terms), default=0.0)
            share = item_max / line_max[k]
            if share > BENCH_SHARE and share > best_share:
                best_share = share
                best_freq = ln.freq
        if best_share > 0.0:
            notes.append(
                "At %s, %.0f %% of the largest current goes through the bench supply %s. "
                "A real supply behind a cable takes less. Put the input capacitors into the circuit, "
                "or raise its output resistance." % (_fmt_freq(best_freq), 100.0 * best_share, item)
            )

    # Hot loops on the same window, positive INTO THE PART.
    win_t, _ = cut(ref_t, [0.0] * len(ref_t), t_win_start, t_win_end)
    loops: List[Loop] = []
    loop_steps: List[int] = []
    if len(win_t) >= 2:
        loop_currents: Dict[str, List[float]] = {}
        loop_nets: Dict[str, str] = {}
        loop_parts: Dict[str, str] = {}
        for pid, (tx, vy) in pin_waves.items():
            tw, vw = cut(tx, vy, t_win_start, t_win_end)
            if len(tw) >= 2:
                loop_currents[pid] = _interp_to(tw, vw, win_t)
                loop_nets[pid] = pin_net[pid]
                loop_parts[pid] = pid.rsplit(".", 1)[0]
        for end, (item, net, way, tx, vy) in bench_waves.items():
            tw, vw = cut(tx, [-way * v for v in vy], t_win_start, t_win_end)
            if len(tw) >= 2:
                loop_currents[end] = _interp_to(tw, vw, win_t)
                loop_nets[end] = net
                loop_parts[end] = item
        report = find_loops(win_t, loop_currents, loop_nets, loop_parts, chokes=_inductors(result))
        loops = report.loops[:LOOPS]
        notes.extend(report.notes)
        for lp in loops:
            matching = [
                e for e in report.edges
                if all(p_in in e.steps and p_out in e.steps for p_in, p_out in lp.pins)
            ]
            edge = min(matching or report.edges, key=lambda e: e.rise) if report.edges else None
            if edge is not None and edge.rise > 0.0:
                t0_e = edge.time - 0.5 * edge.rise
                t1_e = edge.time + 0.5 * edge.rise
                count = sum(1 for t in win_t if t0_e <= t <= t1_e)
            elif edge is not None:
                count = 0
            else:
                count = 0
            loop_steps.append(count)
            if count < 3:
                word = "step" if count == 1 else "steps"
                notes.append(
                    "The edge of the loop %s has only %d time %s. "
                    "Set a smaller Longest step (settings of the run, or --step) for a better field at high frequencies."
                    % (" - ".join(lp.parts), count, word)
                )

    return Capture(
        f0=f0,
        periods=periods,
        pin=rhythm_pin,
        drift=drift,
        cap=cap,
        lines=line_objs,
        sources=sources,
        loops=loops,
        open=open_out,
        pads=pads_out,
        notes=_dedupe(notes),
        _bench_items=bench_items,
        _pad_map=pad_map,
        _net_line_max=net_line_max,
        _line_max=line_max,
        _loop_steps=loop_steps,
    )


def _pick_side(short_span: float, pitch: float) -> int:
    for n in (32, 64, 128):
        if short_span / (n - 1) <= pitch + 1e-12:
            return n
    return 128


def _grid_dims(area: Tuple[float, float, float, float]) -> Tuple[int, int, float, float]:
    x0, y0, x1, y1 = area
    span_x = x1 - x0
    span_y = y1 - y0
    if span_x <= 0.0 or span_y <= 0.0:
        raise ValueError("Map area must have positive width and height.")
    if span_x >= span_y:
        nx = POINTS
        dx = span_x / (nx - 1)
        ny = _pick_side(span_y, dx)
        dy = span_y / (ny - 1)
    else:
        ny = POINTS
        dy = span_y / (ny - 1)
        nx = _pick_side(span_x, dy)
        dx = span_x / (nx - 1)
    return nx, ny, dx, dy


def _close_in_plane(segs: Sequence[Segment], step: float) -> List[Segment]:
    """Close segments ending on z = 0 with straight pieces to their weighted centre."""
    bal: Dict[Tuple[float, float, float], complex] = {}
    for seg in segs:
        bal[seg.start] = bal.get(seg.start, 0j) + seg.current
        bal[seg.end] = bal.get(seg.end, 0j) - seg.current
    tol = 1e-12 * max(step, 1e-12)
    pts = [(pt, cur) for pt, cur in bal.items() if abs(pt[2]) < 1e-12 and abs(cur) > tol]
    if not pts:
        return list(segs)
    wsum = sum(abs(cur) for _pt, cur in pts)
    if wsum <= 0.0:
        return list(segs)
    cx = sum(pt[0] * abs(cur) for pt, cur in pts) / wsum
    cy = sum(pt[1] * abs(cur) for pt, cur in pts) / wsum
    centre = (cx, cy, 0.0)
    extra = [Segment(centre, pt, cur) for pt, cur in pts if pt != centre]
    return list(segs) + extra


def _format_net_reason(net: str, why: str) -> str:
    if why.lower().startswith("net %s " % net.lower()):
        return why
    return "Net %s: %s" % (net, why)


def _left_out_reason(
    bc: BoardCurrents,
    net_currents: Mapping[str, float],
    rest: float,
) -> str:
    bad = [net for net, why in bc.left_out.items() if why != "small"]
    if bad:
        chosen = max(bad, key=lambda n: net_currents.get(n, 0.0))
        return _format_net_reason(chosen, bc.left_out[chosen])
    return "The currents of the copper do not add up (%.0f %% is missing), so there is no map for this frequency." % (rest * 100.0)


class EmiModel:
    """Solved copper currents and reference plane ready for field map queries."""

    def __init__(
        self,
        captured: Capture,
        board: Board,
        side: str,
        plane: Optional[Plane],
        plane_gap_mm: Optional[float],
        z_viewer: float,
        rs: Optional[float],
        bc: BoardCurrents,
        lines: List[Line],
        line_cols: Dict[int, int],
        loop_cols: Dict[int, int],
        loop_refused: Dict[int, str],
        gaps: GapReport,
        notes: List[str],
    ) -> None:
        self._captured = captured
        self._board = board
        self.side = side
        self.plane = plane
        self._plane_gap_mm = plane_gap_mm
        self._z_viewer = z_viewer
        self._rs = rs
        self._bc = bc
        self._lines = lines
        self._line_cols = line_cols
        self._loop_cols = loop_cols
        self._loop_refused = loop_refused
        self._gaps = gaps
        self._notes = notes
        self._map_key: Optional[Tuple[Tuple[float, float, float, float], float]] = None
        self._fmap: Optional[FieldMap] = None
        self._last_answer: Optional[Dict[str, Any]] = None

    def _highest_net_current(self, net: str) -> Optional[float]:
        """Return the largest pin current of the net at the highest solved line, or None when no line is solved."""
        vals = self._captured._net_line_max.get(net)
        if not vals:
            return 0.0
        best_idx = -1
        best_freq = -1.0
        for idx, ln in enumerate(self._lines):
            if not ln.refused and ln.freq > best_freq:
                best_freq = ln.freq
                best_idx = idx
        if best_idx < 0 or best_idx >= len(vals):
            return None
        return vals[best_idx]

    def _box(self) -> Tuple[float, float, float, float]:
        """Return the map area of this board alone."""
        x0, y0, x1, y1 = board_box(self._board)
        return x0 - MARGIN, y0 - MARGIN, x1 + MARGIN, y1 + MARGIN

    def _points(self, box: Tuple[float, float, float, float]) -> SheetGrid:
        """Return the points of the map over a box of the board file, in the axes of the solver."""
        nx, ny, dx, dy = _grid_dims(box)
        x0 = -box[2] if self.side == "back" else box[0]
        return SheetGrid(nx=nx, ny=ny, dx=dx * 1e-3, dy=dy * 1e-3, x0=x0 * 1e-3, y0=-box[3] * 1e-3)

    def _height(self, z_need: float) -> float:
        """Return the height above the viewer copper in mm for this distance from the plane, rounded up to 0.1 mm."""
        return math.ceil(max(0.1, (z_need - self._z_viewer) * 1e3) * 10.0 - 1e-9) / 10.0

    def _height_alone(self, fmap: FieldMap, segs: Sequence[Segment], freq: float) -> float:
        """Return the smallest height in mm for a map of this board alone, or 0 when the height of fmap is enough."""
        try:
            FieldMap(self._points(self._box()), fmap.z, fmap.rs).field(segs, freq)
        except ValueError as exc:
            match = _Z_NEED_RE.search(str(exc))
            return self._height(float(match.group(1))) if match else math.inf
        return 0.0

    def _call_field(self, fmap: FieldMap, segs: Sequence[Segment], freq: float):
        try:
            return fmap.field(segs, freq)
        except ValueError as exc:
            match = _Z_NEED_RE.search(str(exc))
            if match:
                h_up = self._height(float(match.group(1)))
                if self._height_alone(fmap, segs, freq) < h_up:
                    raise ValueError("The two boards are far apart on the sheet, so one map of both needs a height of at least %.1f mm. "
                                     "Put both boards at the same place on the sheet, or calculate both with a larger height." % h_up) from exc
                raise ValueError("For this board the height must be at least %.1f mm." % h_up) from exc
            raise

    def answer(
        self,
        height: float = HEIGHT,
        area: Optional[Tuple[float, float, float, float]] = None,
        cancel: Optional[threading.Event] = None,
        progress: Optional[ProgressFunc] = None,
    ) -> Dict[str, Any]:
        """Compute and return a JSON-ready magnetic field map dictionary."""
        _check_cancel(cancel)
        h_val = float(height)
        if not math.isfinite(h_val) or h_val < 1.0 or h_val > 50.0:
            raise ValueError("Height must be between 1 and 50 mm.")

        if area is None:
            box = self._box()
        else:
            box = (float(area[0]), float(area[1]), float(area[2]), float(area[3]))
        nx, ny, dx, dy = _grid_dims(box)
        x0, y0, x1, y1 = box

        key = (box, h_val)
        if self._map_key == key and self._last_answer is not None:
            if progress is not None:
                progress("Done.", 1.0)
            return copy.deepcopy(self._last_answer)

        if self._map_key != key or self._fmap is None:
            z_map = self._z_viewer + h_val * 1e-3
            self._fmap = FieldMap(self._points(box), z_map, self._rs)
            self._map_key = key

        fmap = self._fmap
        total_work = max(1, len(self._line_cols) + len(self._loop_cols))
        done_work = 0

        # Evaluate spectrum lines.
        low: List[str] = []
        lines_out: List[Dict[str, Any]] = []
        for idx, ln in enumerate(self._lines):
            _check_cancel(cancel)
            if ln.refused or idx not in self._line_cols:
                lines_out.append({
                    "harmonic": ln.harmonic,
                    "freq": _sig4(ln.freq),
                    "refused": ln.refused or "Not solved.",
                    "h": None,
                    "hz": None,
                    "peak": None,
                    "at": None,
                    "rest": None,
                })
                continue
            col = self._line_cols[idx]
            segs = self._bc.lines[col]
            if progress is not None:
                progress("Computing field at %s." % _fmt_freq(ln.freq), done_work / total_work)
            pf = self._call_field(fmap, segs, ln.freq)
            if LOW_FREQUENCY_NOTE in pf.note:
                low.append(_fmt_freq(ln.freq))
            done_work += 1
            hx, hy, hz = pf.hx, pf.hy, pf.hz
            h_rows: List[List[float]] = []
            hz_rows: List[List[float]] = []
            peak = -1.0
            at_x = x0
            at_y = y0
            is_back = self.side == "back"
            for iy in range(ny):
                j = ny - 1 - iy
                rx = hx[j]
                ry = hy[j]
                rz = hz[j]
                row_h: List[float] = []
                row_hz: List[float] = []
                by = y0 + iy * dy
                for ix in range(nx):
                    i = (nx - 1 - ix) if is_back else ix
                    ax = abs(rx[i])
                    ay = abs(ry[i])
                    az = abs(rz[i])
                    mag = math.sqrt(ax * ax + ay * ay + az * az)
                    if mag > peak:
                        peak = mag
                        at_x = x0 + ix * dx
                        at_y = by
                    row_h.append(_sig4(mag))
                    row_hz.append(_sig4(az))
                h_rows.append(row_h)
                hz_rows.append(row_hz)
            if peak < 0.0:
                peak = 0.0
            lines_out.append({
                "harmonic": ln.harmonic,
                "freq": _sig4(ln.freq),
                "refused": "",
                "h": h_rows,
                "hz": hz_rows,
                "peak": _sig4(peak),
                "at": [_sig4(at_x), _sig4(at_y)],
                "rest": _sig4(self._bc.rest[col]),
            })

        # Evaluate hot loops (peak and position only).
        loops_out: List[Dict[str, Any]] = []
        for li, lp in enumerate(self._captured.loops):
            _check_cancel(cancel)
            knee = min(1.0 / (math.pi * lp.rise), self._captured.cap) if lp.rise > 0.0 else self._captured.cap
            base_row: Dict[str, Any] = {
                "parts": list(lp.parts),
                "pins": [list(pair) for pair in lp.pins],
                "nets": list(lp.nets),
                "step": _sig4(lp.step),
                "rise": _sig4(lp.rise),
                "count": lp.count,
                "share": _sig4(lp.share),
                "knee": _sig4(knee),
                "area": None,
                "peak": None,
                "at": None,
                "path": [],
                "refused": self._loop_refused.get(li, ""),
            }
            if li not in self._loop_cols or base_row["refused"]:
                if not base_row["refused"]:
                    base_row["refused"] = "Not solved."
                loops_out.append(base_row)
                continue
            col = self._loop_cols[li]
            segs = self._bc.lines[col]
            if progress is not None:
                progress("Computing field for loop %s." % " - ".join(lp.parts), done_work / total_work)
            pf = self._call_field(fmap, segs, knee)
            done_work += 1
            hx, hy, hz = pf.hx, pf.hy, pf.hz
            peak = -1.0
            at_x = x0
            at_y = y0
            is_back = self.side == "back"
            for iy in range(ny):
                j = ny - 1 - iy
                rx = hx[j]
                ry = hy[j]
                rz = hz[j]
                by = y0 + iy * dy
                for ix in range(nx):
                    i = (nx - 1 - ix) if is_back else ix
                    ax = abs(rx[i])
                    ay = abs(ry[i])
                    az = abs(rz[i])
                    mag = math.sqrt(ax * ax + ay * ay + az * az)
                    if mag > peak:
                        peak = mag
                        at_x = x0 + ix * dx
                        at_y = by
            if peak < 0.0:
                peak = 0.0

            closed = _close_in_plane(segs, lp.step) if self.plane is not None else segs
            area_mm2 = loop_area(closed, lp.step) * 1e6 if lp.step > 0.0 else 0.0

            pieces: List[List[float]] = []
            if lp.step > 0.0:
                for seg in segs:
                    share = abs(seg.current) / lp.step
                    if share < 0.05:
                        continue
                    p1x, p1y = _from_m(seg.start, self.side)
                    p2x, p2y = _from_m(seg.end, self.side)
                    if math.hypot(p2x - p1x, p2y - p1y) <= 1e-6:
                        continue
                    pieces.append([_sig4(p1x), _sig4(p1y), _sig4(p2x), _sig4(p2y), _sig4(share)])
                pieces.sort(key=lambda item: -item[4])
                pieces = pieces[:400]

            base_row["area"] = _sig4(area_mm2)
            base_row["peak"] = _sig4(peak)
            base_row["at"] = [_sig4(at_x), _sig4(at_y)]
            base_row["path"] = pieces
            loops_out.append(base_row)

        gaps_out: List[Dict[str, Any]] = []
        for c in self._gaps.crossings:
            cur = self._highest_net_current(c.net)
            gaps_out.append({
                "kind": c.kind,
                "net": c.net,
                "layer": c.layer,
                "plane": c.plane,
                "x": _sig4(c.x),
                "y": _sig4(c.y),
                "length": _sig4(c.length),
                "detour": _sig4(c.detour) if c.detour is not None else None,
                "path": [[_sig4(px), _sig4(py)] for px, py in c.path],
                "current": None if cur is None else _sig4(cur),
            })
        gaps_out.sort(key=lambda g: -(g["current"] or 0.0))

        plane_out: Optional[Dict[str, Any]] = None
        if self.plane is not None:
            plane_out = {
                "layer": self.plane.layer,
                "net": self.plane.net,
                "share": _sig4(self.plane.share),
                "gap": _sig4(self._plane_gap_mm or 0.0),
            }

        ans: Dict[str, Any] = {
            "frequency": _sig4(self._captured.f0),
            "periods": self._captured.periods,
            "drift": _sig4(self._captured.drift),
            "side": self.side,
            "height": _sig4(h_val),
            "cap": _sig4(self._captured.cap) if math.isfinite(self._captured.cap) else None,
            "plane": plane_out,
            "grid": {
                "nx": nx,
                "ny": ny,
                "x0": _sig4(x0),
                "y0": _sig4(y0),
                "dx": _sig4(dx),
                "dy": _sig4(dy),
            },
            "lines": lines_out,
            "loops": loops_out,
            "gaps": gaps_out,
            "bare": list(self._gaps.bare),
            "open": copy.deepcopy(self._captured.open),
            "pads": copy.deepcopy(self._captured.pads),
            "notes": list(self._notes) + (["At %s the field over the plane is about 1 %% exact." % ", ".join(low)] if low else []),
        }
        self._last_answer = ans
        if progress is not None:
            progress("Done.", 1.0)
        return copy.deepcopy(ans)


def model(
    captured: Capture,
    board: Board,
    plane: Optional[str] = "auto",
    side: str = "front",
    settings: Optional[Settings] = None,
    cancel: Optional[threading.Event] = None,
    progress: Optional[ProgressFunc] = None,
) -> EmiModel:
    """Solve copper currents once for all active lines and hot loops on a board."""
    _check_cancel(cancel)
    if side not in ("front", "back"):
        raise ValueError("side must be 'front' or 'back'.")
    if not board.stack:
        raise ValueError("Board has no copper layers.")

    viewer_layer = board.stack[0] if side == "front" else board.stack[-1]
    if plane == "auto":
        pl = nearest_plane(board, side=side, settings=settings)
    elif plane is None or plane == "none":
        pl = None
    else:
        if plane not in board.stack:
            raise ValueError("Layer %s is not in the board." % plane)
        if plane == viewer_layer:
            raise ValueError("The plane cannot be on the viewer layer %s." % plane)
        pl = layer_plane(board, plane, settings=settings)
        if pl is None:
            raise ValueError("Layer %s has no filled zone." % plane)

    active_line_indices = [i for i, ln in enumerate(captured.lines) if not ln.refused]
    n_line_cols = len(active_line_indices)
    line_cols: Dict[int, int] = {idx: col for col, idx in enumerate(active_line_indices)}

    # Check which hot loops have pads for all bench ends.
    loop_cols: Dict[int, int] = {}
    loop_refused: Dict[int, str] = {}
    active_loops: List[Tuple[int, Loop]] = []
    for li, lp in enumerate(captured.loops):
        missing_end = ""
        missing_net = ""
        for part_idx, (pin_in, pin_out) in enumerate(lp.pins):
            net_in = lp.nets[part_idx - 1]
            net_out = lp.nets[part_idx]
            for pin_name, net_name in ((pin_in, net_in), (pin_out, net_out)):
                if pin_name in captured._pad_map:
                    continue
                if "." not in pin_name:
                    missing_end = pin_name
                    missing_net = net_name
                    break
            if missing_end:
                break
        if missing_end:
            loop_refused[li] = "%s has no pad on net %s. Name the pad." % (missing_end, missing_net)
        else:
            loop_cols[li] = n_line_cols + len(active_loops)
            active_loops.append((li, lp))

    total_cols = n_line_cols + len(active_loops)
    sources: List[Source] = []
    if total_cols > 0:
        for src in captured.sources:
            new_terms: List[Terminal] = []
            for term in src.terminals:
                cur = [term.currents[idx] for idx in active_line_indices] + [0j] * len(active_loops)
                new_terms.append(Terminal(net=term.net, pad=term.pad, currents=tuple(cur)))
            sources.append(Source(name=src.name, terminals=tuple(new_terms), bench=src.bench))

        for pos, (_li, lp) in enumerate(active_loops):
            col = n_line_cols + pos
            step = complex(lp.step)
            for i, part_name in enumerate(lp.parts):
                pin_in, pin_out = lp.pins[i]
                net_in = lp.nets[i - 1]
                net_out = lp.nets[i]
                pad_in = captured._pad_map.get(pin_in, pin_in)
                pad_out = captured._pad_map.get(pin_out, pin_out)
                cur_in = [0j] * total_cols
                cur_out = [0j] * total_cols
                cur_in[col] = -step
                cur_out[col] = step
                sources.append(
                    Source(
                        name=part_name,
                        terminals=(
                            Terminal(net=net_in, pad=pad_in, currents=tuple(cur_in)),
                            Terminal(net=net_out, pad=pad_out, currents=tuple(cur_out)),
                        ),
                        bench=part_name in captured._bench_items,
                    )
                )

        if progress is not None:
            progress("Solving currents in the copper.", 0.2)
        try:
            bc = board_segments(
                board,
                sources,
                plane=(pl.layer, pl.net) if pl is not None else None,
                side=side,
                settings=settings,
                cancel=cancel,
            )
        except ThermalCancelled as exc:
            raise Cancelled("cancelled") from exc
    else:
        bc = BoardCurrents(lines=[], parts=[], left_out={}, rest=[], notes=[])

    # Apply left-out net and REST_BOARD checks to lines and loops.
    non_small = {net: why for net, why in bc.left_out.items() if why != "small"}
    refused_nets: Set[str] = set()
    lines_out = list(captured.lines)
    for idx in list(line_cols.keys()):
        col = line_cols[idx]
        net_cur = {
            net: (vals[idx] if idx < len(vals) else 0.0)
            for net, vals in captured._net_line_max.items()
        }
        line_max_cur = (
            captured._line_max[idx]
            if idx < len(captured._line_max)
            else max(net_cur.values(), default=0.0)
        )
        over = [
            (net_cur.get(net, 0.0), net)
            for net in non_small
            if line_max_cur > 0.0 and net_cur.get(net, 0.0) > REST_BOARD * line_max_cur
        ]
        if over:
            chosen = max(over, key=lambda item: item[0])[1]
            refused_nets.add(chosen)
            ln = lines_out[idx]
            lines_out[idx] = Line(
                harmonic=ln.harmonic,
                freq=ln.freq,
                refused=_format_net_reason(chosen, non_small[chosen]),
            )
            del line_cols[idx]
            continue
        if col < len(bc.rest) and bc.rest[col] > REST_BOARD:
            why = _left_out_reason(bc, net_cur, bc.rest[col])
            ln = lines_out[idx]
            lines_out[idx] = Line(harmonic=ln.harmonic, freq=ln.freq, refused=why)
            del line_cols[idx]
            continue
        if line_max_cur > 0.0 and (col >= len(bc.lines) or not bc.lines[col]):
            ln = lines_out[idx]
            lines_out[idx] = Line(
                harmonic=ln.harmonic,
                freq=ln.freq,
                refused="No copper current paths were solved for this line.",
            )
            del line_cols[idx]

    for li, lp in active_loops:
        col = loop_cols[li]
        bad_loop = [n for n in lp.nets if n in non_small]
        if bad_loop:
            chosen = bad_loop[0]
            refused_nets.add(chosen)
            loop_refused[li] = _format_net_reason(chosen, non_small[chosen])
            del loop_cols[li]
            continue
        if col < len(bc.rest) and bc.rest[col] > REST_BOARD:
            net_cur = {net: lp.step for net in lp.nets}
            loop_refused[li] = _left_out_reason(bc, net_cur, bc.rest[col])
            del loop_cols[li]
            continue
        if lp.step > 0.0 and (col >= len(bc.lines) or not bc.lines[col]):
            loop_refused[li] = "No copper current paths were solved for this loop."
            del loop_cols[li]

    extra_notes: List[str] = []
    other_left = sorted(n for n in non_small if n not in refused_nets)
    if other_left:
        if len(other_left) <= 6:
            extra_notes.append("Other nets left out: %s." % ", ".join(other_left))
        else:
            extra_notes.append(
                "Other nets left out: %s, and %d more."
                % (", ".join(other_left[:6]), len(other_left) - 6)
            )

    heights = layer_heights(
        board,
        settings=settings,
        plane=pl.layer if pl is not None else None,
        side=side,
    )
    viewer_idx = 0 if side == "front" else max(0, len(board.stack) - 1)
    z_viewer = heights[viewer_idx]
    plane_gap_mm = abs(z_viewer) * 1e3 if pl is not None else None
    rs = sheet_resistance(pl.thickness) if pl is not None else None

    gap_nets = {
        term.net
        for src in captured.sources
        for term in src.terminals
        if any(c != 0j for c in term.currents)
    }
    if progress is not None:
        progress("Checking gaps in the reference plane.", 0.7)
    try:
        gaps = find_gaps(board, gap_nets, cancel=cancel) if gap_nets else GapReport([], {}, [], [])
    except ThermalCancelled as exc:
        raise Cancelled("cancelled") from exc

    notes = _dedupe(list(captured.notes) + list(bc.notes) + extra_notes + list(gaps.notes))
    if progress is not None:
        progress("Done.", 1.0)

    return EmiModel(
        captured=captured,
        board=board,
        side=side,
        plane=pl,
        plane_gap_mm=plane_gap_mm,
        z_viewer=z_viewer,
        rs=rs,
        bc=bc,
        lines=lines_out,
        line_cols=line_cols,
        loop_cols=loop_cols,
        loop_refused=loop_refused,
        gaps=gaps,
        notes=notes,
    )
