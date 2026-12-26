"""Find the highest ambient temperature or the furthest tunable value before any part hits its limit."""

from __future__ import annotations

import copy
import math
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .. import bench as benchmod
from ..expr import number
from ..ngspice.engine import Cancelled
from ..project import Project
from ..values import with_unit
from .analysis import Simulator
from .heat import BOUNDS, HeatResult, work_out

Progress = Callable[[str, float], None]

AMBIENT_LOW = -55.0
AMBIENT_HIGH = 200.0
AMBIENT_TOL = 1.0  # K
MAX_AMBIENT_TRIALS = 10
PARAM_TOL = 0.01  # 1 %
MAX_PARAM_TRIALS = 16
EPS = 1e-9

ASSUMPTION = "Assumption: more is always worse in one direction."
_UNITS = {
    "volts": "V", "limit": "A", "rout": "ohm", "ramp": "s", "offset": "V", "amplitude": "V", "frequency": "Hz",
    "phase": "deg", "duty": "", "edge": "s", "delay": "s", "ohms": "ohm", "amps": "A", "low": "A", "high": "A",
    "width": "s", "period": "s",
}
_MAIN = {"psu": "volts", "battery": "volts", "generator": "amplitude", "r": "ohms", "cc": "amps", "step": "high"}


@dataclass
class _Trial:
    value: float
    good: bool
    state: str
    worst: Optional[str]
    temperature: Optional[float]
    limit: Optional[float]
    limit_typical: bool
    clearance: Optional[float]
    complete: bool

    def row(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "state": self.state,
            "worst": self.worst,
            "temperature": self.temperature,
            "limit": self.limit,
        }


def _describe_target(project: Project, what: str, low: Optional[float], high: Optional[float]) -> Tuple[float, str, bool, float, float]:
    """Return (start, unit, log, low, high) for ambient or a tunable path matching bench.get_value."""
    with project.lock:
        bench = project.bench
        models = project.models
        if what == "ambient":
            known = benchmod.values(bench)
            setting = bench.get("heat") or {}
            raw = setting.get("ambient")
            if raw in (None, ""):
                raw = bench["temperature"]
            start = number(raw, known)
            lo = AMBIENT_LOW if low is None else float(low)
            hi = AMBIENT_HIGH if high is None else float(high)
            b_lo, b_hi = BOUNDS["ambient"]
            if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi):
                raise ValueError("ambient range needs low < high")
            if lo < b_lo or hi > b_hi:
                raise ValueError("ambient range must be between %g and %g degC" % (b_lo, b_hi))
            return start, "degC", False, lo, hi

        start = benchmod.get_value(bench, what, models)
        ref = what if what in models else what.rpartition(".")[0]
        model = models.get(ref)
        param_name = what[len(ref) + 1:] if ref != what else (next(iter(model.params), "") if model else "")
        param = model.params.get(param_name) if model else None
        log = bool(param.log) if param else start > 0
        lo = (start / 100.0 if log else (param.low if param and param.low is not None else min(0.0, 2.0 * start))) if low is None else float(low)
        hi = (start * 100.0 if log else (param.high if param and param.high is not None else max(2.0 * start, 1.0))) if high is None else float(high)
        if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi) or (log and lo <= 0):
            raise ValueError("range needs low < high (and low > 0 for a logarithmic value)")
        unit = _unit_of(bench, what, param)
        return start, unit, log, lo, hi


def _unit_of(bench: Dict[str, Any], path: str, param: Any) -> str:
    if path in ("temp", "temperature"):
        return "degC"
    if param is not None:
        return param.unit
    for item in bench.get("vars") or []:
        if item.get("name") == path:
            return str(item.get("unit") or "")
    name, _, key = path.partition(".")
    for group in ("sources", "loads"):
        for item in bench.get(group) or []:
            if item.get("id") == name:
                return _UNITS.get(key or _MAIN.get(item.get("type", ""), ""), "")
    return ""


def _project_at(project: Project, what: str, value: float) -> Project:
    """Return a shallow copy of project with one value changed, leaving the saved bench untouched."""
    with project.lock:
        bench = copy.deepcopy(project.bench)
        if what == "ambient":
            bench.setdefault("heat", {})["ambient"] = float(value)
            models = project.models
        else:
            benchmod.set_value(bench, what, float(value), project.models)
            models = project.choose_models(bench)
        board = project.board()
    clone = copy.copy(project)
    clone.lock = threading.RLock()
    clone.bench = bench
    clone.models = models
    clone._board = board
    return clone


def _evaluate(value: float, result: HeatResult, margin: float) -> _Trial:
    """Evaluate one HeatResult against limit - margin for every part with a known temperature."""
    rows: List[Tuple[float, str, Optional[float], float, bool]] = []
    runaway_ref: Optional[Tuple[str, Optional[float], bool]] = None
    for part in result.parts.values():
        if part.source == "none":
            continue
        if part.state == "runaway" and runaway_ref is None:
            runaway_ref = (part.ref, part.limit, part.limit_typical)
        if part.high is None or part.limit is None:
            continue
        temp = max(part.high, part.top if part.top is not None else part.high)
        rows.append(((part.limit - margin) - temp, part.ref, temp, part.limit, part.limit_typical))

    worst_ref: Optional[str] = None
    worst_temp: Optional[float] = None
    worst_limit: Optional[float] = None
    worst_typical = False
    clearance: Optional[float] = None

    if rows:
        clearance, worst_ref, worst_temp, worst_limit, worst_typical = min(rows, key=lambda r: (r[0], r[1]))
    if result.state == "runaway" and runaway_ref is not None:
        worst_ref, worst_limit, worst_typical = runaway_ref
        worst_temp = None

    within_margin = all(r[0] >= -EPS for r in rows)
    good = result.state not in ("runaway", "too hot", "not settled") and within_margin
    if result.state in ("runaway", "too hot", "not settled"):
        state = result.state
    elif not within_margin:
        state = "over margin"
    else:
        state = result.state
    complete = not result.unknown and not result.blind
    return _Trial(value, good, state, worst_ref, worst_temp, worst_limit, worst_typical, clearance, complete)


def _fmt_val(value: float, unit: str) -> str:
    return with_unit(value, unit) if unit else "%g" % value


def _close_rel(a: float, b: float) -> bool:
    hi = max(abs(a), abs(b))
    return hi == 0.0 or abs(b - a) <= PARAM_TOL * hi


def _bisect(a: float, b: float, log: bool) -> float:
    return math.sqrt(a * b) if log and a > 0 and b > 0 else 0.5 * (a + b)


def _key(value: float) -> float:
    return 0.0 if value == 0.0 else float("%.12g" % value)


def _same(a: float, b: float) -> bool:
    return _key(a) == _key(b)


def reach(sim: Simulator, project: Project, what: str, margin: float = 0.0, low: Optional[float] = None, high: Optional[float] = None,
          progress: Optional[Progress] = None, cancel: Optional[threading.Event] = None) -> Dict[str, Any]:
    """Find the highest ambient temperature or furthest tunable value where every part stays within limit - margin."""
    what = str(what or "").strip()
    if not what:
        raise ValueError("what must be 'ambient' or a tunable name")
    margin = float(margin)
    if not math.isfinite(margin) or margin < 0:
        raise ValueError("margin must be a non-negative finite number")

    start, unit, log, lo, hi = _describe_target(project, what, low, high)
    max_trials = MAX_AMBIENT_TRIALS if what == "ambient" else MAX_PARAM_TRIALS
    trials: List[_Trial] = []
    seen: Dict[float, _Trial] = {}
    notes: List[str] = [ASSUMPTION]

    def run_trial(value: float) -> Optional[_Trial]:
        val = float(value)
        key = _key(val)
        if key in seen:
            return seen[key]
        if len(trials) >= max_trials:
            return None
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        idx = len(trials)
        if progress is not None:
            progress("Trial %d of %d at %s" % (idx + 1, max_trials, _fmt_val(val, unit)), idx / max_trials)
        sub_progress = None
        if progress is not None:
            def sub_progress(text: str, share: float, _i: int = idx) -> None:
                progress("%s (%s)" % (text, _fmt_val(val, unit)), (_i + share) / max_trials)
        clone = _project_at(project, what, val)
        result = work_out(sim, clone, sub_progress, cancel)
        trial = _evaluate(val, result, margin)
        trials.append(trial)
        seen[key] = trial
        return trial

    if what == "ambient":
        best_good, best_bad, both_good = _search_ambient(run_trial, start, lo, hi, notes)
    else:
        best_good, best_bad, both_good = _search_param(run_trial, start, lo, hi, log, notes)

    start_trial = seen[_key(float(start))]
    limits_by = None
    if best_bad is not None and best_bad.worst is not None:
        limits_by = {
            "ref": best_bad.worst,
            "temperature": best_bad.temperature,
            "limit": best_bad.limit,
            "typical": best_bad.limit_typical,
        }

    if both_good:
        notes.append("Both directions stay good inside %s to %s." % (_fmt_val(lo, unit), _fmt_val(hi, unit)))
    elif best_good is None:
        notes.append("No good value was found inside %s to %s." % (_fmt_val(lo, unit), _fmt_val(hi, unit)))
    elif best_bad is not None:
        if what == "ambient" and abs(best_bad.value - best_good.value) > AMBIENT_TOL:
            notes.append("Stopped after %d trials. The border is known between %s and %s." % (len(trials), _fmt_val(best_good.value, unit), _fmt_val(best_bad.value, unit)))
        elif what != "ambient" and not _close_rel(best_good.value, best_bad.value):
            notes.append("Stopped after %d trials. The border is known between %s and %s." % (len(trials), _fmt_val(best_good.value, unit), _fmt_val(best_bad.value, unit)))

    if progress is not None:
        progress("Done", 1.0)

    ordered = sorted(trials, key=lambda t: t.value)
    return {
        "what": what,
        "unit": unit,
        "start": start,
        "value": None if (both_good or best_good is None) else best_good.value,
        "first_bad": None if best_bad is None else best_bad.value,
        "good": start_trial.good,
        "limits_by": limits_by,
        "trials": [t.row() for t in ordered],
        "complete": all(t.complete for t in trials),
        "notes": notes,
    }


def _search_ambient(run_trial: Callable[[float], Optional[_Trial]], start: float, lo: float, hi: float,
                    notes: List[str]) -> Tuple[Optional[_Trial], Optional[_Trial], bool]:
    t0 = run_trial(start)
    assert t0 is not None
    best_good: Optional[_Trial] = None
    best_bad: Optional[_Trial] = None
    step = AMBIENT_TOL

    if t0.good:
        best_good = t0
        if start >= hi - EPS:
            return best_good, None, False
        if t0.clearance is not None and t0.clearance > 0:
            guess = min(hi, max(lo, start + t0.clearance))
            if _same(guess, start):
                guess = min(hi, start + AMBIENT_TOL)
        else:
            guess = hi

        while True:
            if best_bad is not None and best_bad.value - best_good.value <= AMBIENT_TOL:
                break
            if best_bad is None and best_good.value >= hi - EPS:
                break
            t = run_trial(guess)
            if t is None:
                break
            if t.good:
                if t.value > best_good.value:
                    best_good = t
            else:
                if best_bad is None or t.value < best_bad.value:
                    best_bad = t
            if best_bad is not None:
                if best_bad.value - best_good.value <= AMBIENT_TOL:
                    break
                next_guess = 0.5 * (best_good.value + best_bad.value)
            else:
                if best_good.value >= hi - EPS:
                    break
                if t.clearance is not None and t.clearance > AMBIENT_TOL:
                    cand = min(hi, t.value + t.clearance)
                    next_guess = cand if cand > best_good.value + EPS else min(hi, best_good.value + step)
                else:
                    next_guess = min(hi, best_good.value + step)
                    step *= 2.0
            if _same(next_guess, guess):
                break
            guess = next_guess
        return best_good, best_bad, False

    best_bad = t0
    notes.append("The bench as it is now is not good. Searched in the good direction.")
    if start <= lo + EPS:
        return None, best_bad, False
    if t0.clearance is not None and t0.clearance < 0 and t0.state not in ("runaway", "not settled"):
        guess = max(lo, start + t0.clearance)
        if guess >= start - EPS:
            guess = max(lo, start - AMBIENT_TOL)
    else:
        guess = lo

    while True:
        if best_good is not None and best_bad.value - best_good.value <= AMBIENT_TOL:
            break
        if best_good is None and best_bad.value <= lo + EPS:
            break
        t = run_trial(guess)
        if t is None:
            break
        if t.good:
            if best_good is None or t.value > best_good.value:
                best_good = t
        else:
            if t.value < best_bad.value:
                best_bad = t
        if best_good is not None:
            if best_bad.value - best_good.value <= AMBIENT_TOL:
                break
            if t.good and t.clearance is not None and 0.0 <= t.clearance <= AMBIENT_TOL and t.value + AMBIENT_TOL < best_bad.value:
                next_guess = t.value + AMBIENT_TOL
            else:
                next_guess = 0.5 * (best_good.value + best_bad.value)
        else:
            if best_bad.value <= lo + EPS:
                break
            if t.clearance is not None and t.clearance < -AMBIENT_TOL and t.state not in ("runaway", "not settled"):
                cand = max(lo, t.value + t.clearance)
                next_guess = cand if cand < best_bad.value - EPS else lo
            else:
                next_guess = lo
        if _same(next_guess, guess):
            break
        guess = next_guess
    return best_good, best_bad, False


def _search_param(run_trial: Callable[[float], Optional[_Trial]], start: float, lo: float, hi: float, log: bool,
                  notes: List[str]) -> Tuple[Optional[_Trial], Optional[_Trial], bool]:
    base_step = 0.1 * abs(start) if start != 0.0 else 0.1 * max(abs(hi - lo), 1.0)

    def step_at(direction: int, power: int) -> float:
        factor = 2 ** power
        if log and start > 0:
            raw = start * ((1.1 if direction > 0 else 0.9) ** factor)
        else:
            raw = start + direction * base_step * factor
        return min(hi, max(lo, raw))

    def bisect_between(good_t: _Trial, bad_t: _Trial) -> Tuple[_Trial, _Trial]:
        while not _close_rel(good_t.value, bad_t.value):
            mid = _bisect(good_t.value, bad_t.value, log)
            if _key(mid) in (_key(good_t.value), _key(bad_t.value)):
                break
            t = run_trial(mid)
            if t is None:
                break
            if t.good:
                good_t = t
            else:
                bad_t = t
        return good_t, bad_t

    def march(direction: int, seek_good: bool, last: _Trial) -> Tuple[Optional[_Trial], _Trial, bool]:
        """Step away from start by doubling. Return (hit, last_before_hit, reached_bound)."""
        bound = hi if direction > 0 else lo
        power = 1
        while True:
            if (direction > 0 and last.value >= bound - EPS) or (direction < 0 and last.value <= bound + EPS):
                return None, last, True
            nxt = step_at(direction, power)
            if _same(nxt, last.value):
                nxt = bound
            t = run_trial(nxt)
            if t is None:
                return None, last, False
            if t.good == seek_good:
                return t, last, False
            last = t
            power += 1

    t0 = run_trial(start)
    assert t0 is not None
    up_val = step_at(1, 0)
    down_val = step_at(-1, 0)
    t_up = run_trial(up_val) if not _same(up_val, start) else None
    t_down = run_trial(down_val) if not _same(down_val, start) else None

    if t0.good:
        if t_up is not None and not t_up.good and (t_down is None or t_down.good):
            g, b = bisect_between(t0, t_up)
            return g, b, False
        if t_down is not None and not t_down.good and (t_up is None or t_up.good):
            g, b = bisect_between(t0, t_down)
            return g, b, False
        if t_up is not None and t_down is not None and not t_up.good and not t_down.good:
            notes.append("Both directions fail within 10 % of the start value.")
            bad_t = min((t_up, t_down), key=lambda t: t.clearance if t.clearance is not None else -math.inf)
            g, b = bisect_between(t0, bad_t)
            return g, b, False

        order = _direction_order(t_up, t_down, worse=True)
        reached: Set[int] = set()
        for idx, direction in enumerate(order):
            first = t_up if direction > 0 else t_down
            if first is None:
                reached.add(direction)
                continue
            hit, last, at_bound = march(direction, seek_good=False, last=first)
            if hit is not None:
                g, b = bisect_between(last, hit)
                return g, b, False
            if not at_bound:
                break
            reached.add(direction)
            if idx == 0 and len(order) > 1:
                other = -direction
                other_bound = hi if other > 0 else lo
                other_first = t_up if other > 0 else t_down
                if other_first is None or _same(other_bound, other_first.value):
                    reached.add(other)
                    continue
                probe = run_trial(other_bound)
                if probe is None:
                    break
                if not probe.good:
                    hit2, last2, _ = march(other, seek_good=False, last=other_first)
                    if hit2 is not None:
                        g, b = bisect_between(last2, hit2)
                    else:
                        g, b = bisect_between(last2, probe)
                    return g, b, False
                reached.add(other)
                break
        return t0, None, {1, -1} <= reached

    notes.append("The bench as it is now is not good. Searched in the good direction.")
    if t_up is not None and t_up.good and (t_down is None or not t_down.good):
        g, b = bisect_between(t_up, t0)
        return g, b, False
    if t_down is not None and t_down.good and (t_up is None or not t_up.good):
        g, b = bisect_between(t_down, t0)
        return g, b, False
    if t_up is not None and t_down is not None and t_up.good and t_down.good:
        good_t = max((t_up, t_down), key=lambda t: t.clearance if t.clearance is not None else -math.inf)
        g, b = bisect_between(good_t, t0)
        return g, b, False

    order = _direction_order(t_up, t_down, worse=False)
    for idx, direction in enumerate(order):
        first = t_up if direction > 0 else t_down
        if first is None:
            continue
        hit, last, at_bound = march(direction, seek_good=True, last=first)
        if hit is not None:
            g, b = bisect_between(hit, last)
            return g, b, False
        if not at_bound:
            break
        if idx == 0 and len(order) > 1:
            other = -direction
            other_bound = hi if other > 0 else lo
            other_first = t_up if other > 0 else t_down
            if other_first is not None and not _same(other_bound, other_first.value):
                probe = run_trial(other_bound)
                if probe is None:
                    break
                if probe.good:
                    hit2, last2, _ = march(other, seek_good=True, last=other_first)
                    if hit2 is not None:
                        g, b = bisect_between(hit2, last2)
                    else:
                        g, b = bisect_between(probe, last2)
                    return g, b, False
    return None, t0, False


def _direction_order(t_up: Optional[_Trial], t_down: Optional[_Trial], worse: bool) -> List[int]:
    if t_up is None and t_down is None:
        return []
    if t_up is None:
        return [-1]
    if t_down is None:
        return [1]
    cu, cd = t_up.clearance, t_down.clearance
    if cu is not None and cd is not None:
        if worse:
            return [1, -1] if cu <= cd + EPS else [-1, 1]
        return [1, -1] if cu >= cd - EPS else [-1, 1]
    return [1, -1]
