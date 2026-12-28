"""Loop gain analysis with Tian's method (two AC runs, unchanged operating point)."""

from __future__ import annotations

import csv
import io
import math
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..expr import number, unwrap_degrees
from ..ngspice.deck import DeckError
from ..project import Project
from .analysis import Simulator, small_signal


@dataclass
class LoopResult:
    """Result of a Tian loop gain analysis."""

    pin: str
    frequency: List[float]
    T: List[complex]
    db: List[float]
    phase: List[float]
    crossover: Optional[float]
    phase_margin: Optional[float]
    gain_margin: Optional[float]
    unity_crossings: List[Dict[str, float]] = field(default_factory=list)
    phase_crossings: List[Dict[str, float]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def answer(self) -> Dict[str, Any]:
        return {
            "pin": self.pin,
            "f": self.frequency,
            "db": self.db,
            "phase": self.phase,
            "crossover": self.crossover,
            "phase_margin": self.phase_margin,
            "gain_margin": self.gain_margin,
            "unity_crossings": self.unity_crossings,
            "phase_crossings": self.phase_crossings,
            "notes": self.notes,
        }


def tian_ratio(v1: complex, i1: complex, v2: complex, i2: complex) -> complex:
    """Compute loop gain T from Tian's two AC injections.

    With V_loop from x (pin side) to net and I_loop from 0 to x:
    run 1 sets V_loop AC 1, run 2 sets I_loop AC 1.
    Positive T at low frequency means negative feedback, closed loop ~ 1/(1+T).
    """
    denom = 2.0 * (i1 * v2 - v1 * i2) + v1 + i2
    if denom == 0.0:
        return complex(0.0, 0.0)
    inner = 1.0 - 1.0 / denom
    if inner == 0.0:
        return complex(1e30, 0.0)
    return -1.0 / inner


def _crossings(freqs: Sequence[float], y: Sequence[float], level: float, other: Sequence[float]) -> List[Tuple[float, float, bool]]:
    """Return (frequency, other_value, rises) at every crossing of level using log-frequency interpolation."""
    out: List[Tuple[float, float, bool]] = []
    for k in range(len(freqs) - 1):
        a, b = y[k] - level, y[k + 1] - level
        if a == b:
            continue
        if not ((a > 0.0 >= b) or (a < 0.0 <= b)):
            continue
        frac = a / (a - b)
        f0, f1 = freqs[k], freqs[k + 1]
        fc = f0 * (f1 / f0) ** frac if f0 > 0.0 and f1 > 0.0 else f0 + (f1 - f0) * frac
        oc = other[k] + (other[k + 1] - other[k]) * frac
        out.append((fc, oc, b > a))
    return out


def _turn(degrees: float) -> float:
    """Return the same angle between -180 and 180."""
    return (degrees + 180.0) % 360.0 - 180.0


def margins(freqs: Sequence[float], db: Sequence[float], phase: Sequence[float]) -> Tuple[List[Dict[str, float]], List[Dict[str, float]], List[str]]:
    """Return the crossings of 0 dB with their phase margins, the crossings of -180 deg with their gain margins, and notes.

    The first phase can be off by full turns, because a band that starts late does not show the turns before it. So each margin counts to the nearest -180 deg.
    Where the gain rises through 0 dB, as in a loop with AC coupling, a phase lead is normal and the margin is only the distance to 180 deg.
    """
    unity = [{"f": f, "phase": p, "margin": 180.0 - abs(_turn(p)) if rises else _turn(180.0 + p)} for f, p, rises in _crossings(freqs, db, 0.0, phase)]
    turns = range(math.floor((min(phase) + 180.0) / 360.0), math.ceil((max(phase) + 180.0) / 360.0) + 1) if phase else range(0)
    # Ignore -180 deg crossings below -120 dB (numerical noise on a pin that is in no loop).
    half = sorted(c for k in turns for c in _crossings(freqs, phase, 360.0 * k - 180.0, db) if c[1] >= -120.0)
    notes = []
    around = sum(1 if rises else -1 for _, m, rises in half if m > 0.0)  # how often T goes around -1 (Nyquist)
    # The count is complete when the band shows the whole curve: it starts at low gain or near the DC phase, and it ends at low gain.
    # A phase lead of 10 to 45 deg at the start can also come from a late start: then the count can add a note, but it cannot remove the note of a negative margin.
    begins = bool(phase) and (db[0] <= 0.0 or -100.0 < _turn(phase[0]) < 45.0)
    whole = begins and db[-1] <= 0.0
    sure = whole and (db[0] <= 0.0 or _turn(phase[0]) < 10.0)
    if any(c["margin"] < 0.0 for c in unity) and (around or not sure):
        notes.append("The phase margin is negative: the closed loop is probably not stable.")
    elif around and whole:
        notes.append("The loop gain goes around the point -1: the closed loop is probably not stable.")
    elif around and begins:
        notes.append("The loop gain goes around the point -1, but it is still above 1 at the end of the band. The band does not show if the closed loop is stable: use a higher stop frequency.")
    if phase and db[0] > 0.0 and not -179.0 < _turn(phase[0]) < 100.0:
        notes.append("At the start of the band the loop gain is above 1 and its phase is %.0f deg. The feedback is positive there, or the band starts too late: start at a lower frequency." % _turn(phase[0]))
    return unity, [{"f": f, "db": m, "margin": -m} for f, m, _ in half], notes


def loop_gain(sim: Simulator, project: Project, pin: str, start: Any, stop: Any,
              points: int = 40, cancel: Optional[threading.Event] = None) -> LoopResult:
    """Measure the loop gain at one pin using Tian's method."""
    f_start = number(start) if not isinstance(start, (int, float)) else float(start)
    f_stop = number(stop) if not isinstance(stop, (int, float)) else float(stop)
    pts = int(points)
    if not 0 < f_start < f_stop or pts < 1:
        raise DeckError("Loop gain needs 0 < start < stop and 1 point or more per decade.")
    analysis = {
        "type": "ac",
        "start": f_start,
        "stop": f_stop,
        "points": pts,
    }
    found_pin = project.design.find_pin(pin)
    if found_pin is None:
        raise DeckError("No pin %r in this design." % pin)
    pin_id = found_pin.id

    worker = sim.pool.take()
    try:
        deck, run = small_signal(worker, project, analysis, cancel, pin_id)
        try:
            p1, p2 = run.plots[0], run.plots[1]
            node = deck.loop_node.lower()
            branch = "v__loop#branch"
            freqs = [float(v.real if isinstance(v, complex) else v) for v in p1.read("frequency")]
            v1 = [complex(v) for v in p1.read(node)]
            i1 = [complex(v) for v in p1.read(branch)]
            v2 = [complex(v) for v in p2.read(node)]
            i2 = [complex(v) for v in p2.read(branch)]
        finally:
            run.close()
        t_vals = [tian_ratio(a, b, c, d) for a, b, c, d in zip(v1, i1, v2, i2)]
        mags = [abs(z) for z in t_vals]
        db = [20.0 * math.log10(m) if m > 0.0 else -400.0 for m in mags]
        phase = unwrap_degrees(t_vals)
        if phase and phase[0] > 180.0:
            shift = 360.0 * round(phase[0] / 360.0)
            phase = [p - shift for p in phase]
        elif phase and phase[0] < -180.0:
            shift = 360.0 * round(phase[0] / 360.0)
            phase = [p - shift for p in phase]

        unity, ph_cross, warnings = margins(freqs, db, phase)
        if unity:
            worst_pm = min(unity, key=lambda c: c["margin"])
            crossover: Optional[float] = worst_pm["f"]
            phase_margin: Optional[float] = worst_pm["margin"]
        else:
            crossover, phase_margin = None, None
        if ph_cross:
            worst_gm = min(ph_cross, key=lambda c: c["margin"])
            gain_margin: Optional[float] = worst_gm["margin"]
        else:
            gain_margin = None

        notes: List[str] = list(deck.warnings) + warnings
        if len(unity) > 1:
            notes.append("%d crossings of 0 dB in the band: the lowest phase margin is shown." % len(unity))
        if gain_margin is not None and gain_margin < 0.0 and not warnings:
            notes.append("The gain margin is negative, but the loop gain does not go around -1 in the band. A filter or a conditionally stable loop can be stable with a negative gain margin.")
        if max(mags, default=0.0) < 1.0:
            notes.append("|T| is below 1 across the band: this pin may not be in a feedback loop.")
        elif not unity:
            notes.append("No unity-gain crossing in the band.")
        if not ph_cross:
            notes.append("No -180 deg phase crossing in the band.")
        notes.append("If this part has more than one loop, the result covers only the loops through %s." % pin_id)

        return LoopResult(
            pin=pin_id,
            frequency=freqs,
            T=t_vals,
            db=db,
            phase=phase,
            crossover=crossover,
            phase_margin=phase_margin,
            gain_margin=gain_margin,
            unity_crossings=unity,
            phase_crossings=ph_cross,
            notes=notes,
        )
    finally:
        sim.pool.give(worker)


def loop_csv(result: Dict[str, Any]) -> str:
    """Format loop gain magnitude and phase as CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["frequency", "magnitude_db", "phase_deg"])
    for f, m, p in zip(result["f"], result["db"], result["phase"]):
        writer.writerow(["%.12g" % f, "%.12g" % m, "%.12g" % p])
    return buf.getvalue()
