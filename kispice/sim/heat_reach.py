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

ASSUMPTION = "Assumption: more is always worse in one direction."
_UNITS = {
    "volts": "V", "limit": "A", "rout": "ohm", "ramp": "s", "offset": "V", "amplitude": "V", "frequency": "Hz",
    "phase": "deg", "duty": "", "edge": "s", "delay": "s", "ohms": "ohm", "amps": "A", "low": "A", "high": "A",
    "width": "s", "period": "s",
}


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
            "typical": self.limit_typical,
        }


def _possible_targets(bench: Dict[str, Any], models: Any) -> List[str]:
    """Return selectable target names for reach(): ambient, active sources/loads, vars and tunable parts."""
    names: List[str] = ["ambient"]
    for group in ("sources", "loads"):
        for item in bench.get(group) or []:
            if item.get("on", True) and item.get("id"):
                main = benchmod._MAIN.get(item.get("type", ""), "")
                if main:
                    names.append("%s.%s" % (item["id"], main))
                else:
                    names.append(str(item["id"]))
    for item in bench.get("vars") or []:
        if item.get("name"):
            names.append(str(item["name"]))
    for ref, model in models.items():
        if getattr(model, "params", None):
            names.append(ref)
    return list(dict.fromkeys(names))


def _describe_target(bench: Dict[str, Any], models: Any, what: str, low: Optional[float], high: Optional[float]) -> Tuple[float, str, bool, float, float]:
    """Return (start, unit, log, low, high) for ambient or a tunable path matching bench.get_value."""
    if what == "ambient":
        known = benchmod.values(bench)
        setting = bench.get("heat") or {}
        raw = setting.get("ambient")
        if raw in (None, ""):
            raw = bench["temperature"]
        start = number(raw, known)
        lo = min(AMBIENT_LOW, start) if low is None else float(low)
        hi = max(AMBIENT_HIGH, start) if high is None else float(high)
        b_lo, b_hi = BOUNDS["ambient"]
        if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi):
            raise ValueError("ambient range needs low < high")
        if lo < b_lo or hi > b_hi:
            raise ValueError("ambient range must be between %g and %g degC" % (b_lo, b_hi))
        if not lo <= start <= hi:
            raise ValueError("the ambient of the bench (%g degC) is outside of the range %g degC to %g degC" % (start, lo, hi))
        return start, "degC", False, lo, hi

    try:
        start = benchmod.get_value(bench, what, models)
    except benchmod.BenchError:
        choices = _possible_targets(bench, models)
        shown = ", ".join(choices[:16]) + (", ..." if len(choices) > 16 else "")
        raise ValueError("Unknown name %r. Possible names: %s." % (what, shown)) from None
    ref = what if what in models else what.rpartition(".")[0]
    model = models.get(ref)
    param_name = what[len(ref) + 1:] if ref != what else (next(iter(model.params), "") if model else "")
    param = model.params.get(param_name) if model else None
    log = bool(param.log) if param else start > 0
    # The usual range of a parameter does not stop the user from a value outside of it, so the range then goes to that value.
    lo = (start / 100.0 if log else (min(param.low, start) if param and param.low is not None else min(0.0, 2.0 * start))) if low is None else float(low)
    hi = (start * 100.0 if log else (max(param.high, start) if param and param.high is not None else max(2.0 * start, 1.0))) if high is None else float(high)
    if not (math.isfinite(lo) and math.isfinite(hi) and lo < hi) or (log and lo <= 0):
        raise ValueError("range needs low < high (and low > 0 for a logarithmic value)")
    unit = _unit_of(bench, what, param)
    if not lo <= start <= hi:
        raise ValueError("the value of %s now (%s) is outside of the range %s to %s" % (what, _fmt_val(start, unit), _fmt_val(lo, unit), _fmt_val(hi, unit)))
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
                return _UNITS.get(key or benchmod._MAIN.get(item.get("type", ""), ""), "")
    return ""


def _project_at(project: Project, base_bench: Dict[str, Any], base_models: Any, base_board: Any, what: str, value: float) -> Project:
    """Return a shallow copy of project with one value changed, starting from base_bench."""
    bench = copy.deepcopy(base_bench)
    if what == "ambient":
        bench.setdefault("heat", {})["ambient"] = float(value)
        models = base_models
    else:
        benchmod.set_value(bench, what, float(value), base_models)
        models = project.choose_models(bench)
    clone = copy.copy(project)
    clone.lock = threading.RLock()
    clone.bench = bench
    clone.models = models
    clone._board = base_board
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

    within_margin = all(r[0] >= -1e-9 * max(1.0, abs(r[3])) for r in rows)
    good = result.state not in ("runaway", "too hot", "not settled") and within_margin
    if result.state in ("runaway", "too hot", "not settled"):
        state = result.state
    elif not within_margin:
        state = "over margin"
    else:
        state = result.state
    complete = not result.unknown and not result.blind and not (good and result.doubts)
    return _Trial(value, good, state, worst_ref, worst_temp, worst_limit, worst_typical, clearance, complete)


def _fmt_val(value: float, unit: str) -> str:
    return with_unit(value, unit) if unit else "%g" % value


def _close_rel(a: float, b: float) -> bool:
    hi = max(abs(a), abs(b))
    return hi == 0.0 or abs(b - a) <= PARAM_TOL * hi


def _bisect(a: float, b: float, log: bool) -> float:
    return math.sqrt(a) * math.sqrt(b) if log and a > 0 and b > 0 else 0.5 * (a + b)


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

    with project.lock:
        base_bench = copy.deepcopy(project.bench)
        base_models = project.models
        base_board = project.board()

    start, unit, log, lo, hi = _describe_target(base_bench, base_models, what, low, high)
    max_trials = MAX_AMBIENT_TRIALS if what == "ambient" else MAX_PARAM_TRIALS
    trials: List[_Trial] = []
    seen: Dict[float, _Trial] = {}
    notes: List[str] = [ASSUMPTION]
    unknown_parts: Set[str] = set()
    blind_parts: Set[str] = set()
    doubts: Set[str] = set()
    said: List[List[str]] = []  # the notes of each study: what it assumed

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
        clone = _project_at(project, base_bench, base_models, base_board, what, val)
        try:
            result = work_out(sim, clone, sub_progress, cancel, shares=False)
        except Cancelled:
            raise
        except Exception as exc:
            if not trials:
                raise  # the bench as it is now cannot be studied, so this is an error and not a limit
            notes.append("Trial at %s failed: %s" % (_fmt_val(val, unit), exc))
            trial = _Trial(val, False, "error", None, None, None, False, None, False)
            trials.append(trial)
            seen[key] = trial
            return trial
        unknown_parts.update(result.unknown)
        blind_parts.update(result.blind)
        said.append(list(dict.fromkeys(result.notes)))
        trial = _evaluate(val, result, margin)
        doubts.update(result.doubts if trial.good else ())
        trials.append(trial)
        seen[key] = trial
        return trial

    if what == "ambient":
        best_good, best_bad, all_good, stopped = _search_ambient(run_trial, start, lo, hi, notes)
    else:
        best_good, best_bad, all_good, stopped = _search_param(run_trial, start, lo, hi, log, notes)

    start_trial = seen[_key(float(start))]
    limits_by = None
    if best_bad is not None and best_bad.worst is not None:
        limits_by = {
            "ref": best_bad.worst,
            "temperature": best_bad.temperature,
            "limit": best_bad.limit,
            "typical": best_bad.limit_typical,
        }

    if all_good:
        end = "all_good"
        if what == "ambient":
            notes.append("No limit was found up to %s, the end of the range." % _fmt_val(best_good.value, unit))
        else:
            notes.append("Both directions stay good inside %s to %s." % (_fmt_val(lo, unit), _fmt_val(hi, unit)))
    elif stopped:
        end = "stopped"
        if best_good is not None and best_bad is not None:
            notes.append("Stopped after %d trials. The border is known between %s and %s." % (len(trials), _fmt_val(best_good.value, unit), _fmt_val(best_bad.value, unit)))
        elif best_good is not None:
            notes.append("Stopped after %d trials. Furthest good value reached was %s." % (len(trials), _fmt_val(best_good.value, unit)))
        else:
            notes.append("Stopped after %d trials. No good value was found inside %s to %s." % (len(trials), _fmt_val(lo, unit), _fmt_val(hi, unit)))
    elif best_good is None:
        end = "border"
        notes.append("No good value was found inside %s to %s." % (_fmt_val(lo, unit), _fmt_val(hi, unit)))
    else:
        end = "border"

    notes += [n if all(n in other for other in said) else "At %s: %s" % (_fmt_val(start, unit), n) for n in said[0]]
    if unknown_parts:
        notes.append("Not complete: unknown parts: %s." % ", ".join(sorted(unknown_parts)))
    if blind_parts:
        notes.append("Not complete: blind parts: %s." % ", ".join(sorted(blind_parts)))
    if doubts:
        notes.append("Not certain: %s." % "; ".join(sorted(doubts)))

    if progress is not None:
        progress("Done", 1.0)

    ordered = sorted(trials, key=lambda t: t.value)
    return {
        "what": what,
        "unit": unit,
        "start": start,
        "value": None if best_good is None or (all_good and what != "ambient") else best_good.value,
        "first_bad": None if best_bad is None else best_bad.value,
        "good": start_trial.good,
        "limits_by": limits_by,
        "trials": [t.row() for t in ordered],
        "complete": all(t.complete for t in trials),
        "end": end,
        "stopped": stopped,
        "notes": notes,
    }


def _search_ambient(run_trial: Callable[[float], Optional[_Trial]], start: float, lo: float, hi: float,
                    notes: List[str]) -> Tuple[Optional[_Trial], Optional[_Trial], bool, bool]:
    t0 = run_trial(start)
    assert t0 is not None
    best_good: Optional[_Trial] = None
    best_bad: Optional[_Trial] = None
    step = AMBIENT_TOL
    stopped = False

    if t0.good:
        best_good = t0
        if start >= hi or _same(start, hi):
            return best_good, None, True, False
        if t0.clearance is not None and t0.clearance > 0:
            guess = min(hi, max(lo, start + t0.clearance))
            if _same(guess, start):
                guess = min(hi, start + AMBIENT_TOL)
        else:
            guess = hi

        while True:
            if best_bad is not None and best_bad.value - best_good.value <= AMBIENT_TOL:
                break
            if best_bad is None and (best_good.value >= hi or _same(best_good.value, hi)):
                break
            t = run_trial(guess)
            if t is None:
                stopped = True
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
                if best_good.value >= hi or _same(best_good.value, hi):
                    break
                if t.clearance is not None and t.clearance > AMBIENT_TOL:
                    cand = min(hi, t.value + t.clearance)
                    next_guess = cand if cand > best_good.value and not _same(cand, best_good.value) else min(hi, best_good.value + step)
                else:
                    next_guess = min(hi, best_good.value + step)
                    step *= 2.0
            if _same(next_guess, guess):
                break
            guess = next_guess
        no_limit = best_bad is None and (best_good.value >= hi or _same(best_good.value, hi))
        return best_good, best_bad, no_limit, stopped and not no_limit

    best_bad = t0
    notes.append("The bench as it is now is not good. Searched in the good direction.")
    if start <= lo or _same(start, lo):
        return None, best_bad, False, False
    if t0.clearance is not None and t0.clearance < 0 and t0.state not in ("runaway", "not settled"):
        guess = max(lo, start + t0.clearance)
        if guess >= start or _same(guess, start):
            guess = max(lo, start - AMBIENT_TOL)
    else:
        guess = lo

    while True:
        if best_good is not None and best_bad.value - best_good.value <= AMBIENT_TOL:
            break
        if best_good is None and (best_bad.value <= lo or _same(best_bad.value, lo)):
            break
        t = run_trial(guess)
        if t is None:
            stopped = True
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
            if best_bad.value <= lo or _same(best_bad.value, lo):
                break
            if t.clearance is not None and t.clearance < -AMBIENT_TOL and t.state not in ("runaway", "not settled"):
                cand = max(lo, t.value + t.clearance)
                next_guess = cand if cand < best_bad.value and not _same(cand, best_bad.value) else lo
            else:
                next_guess = lo
        if _same(next_guess, guess):
            break
        guess = next_guess
    return best_good, best_bad, False, stopped


def _search_param(run_trial: Callable[[float], Optional[_Trial]], start: float, lo: float, hi: float, log: bool,
                  notes: List[str]) -> Tuple[Optional[_Trial], Optional[_Trial], bool, bool]:
    """Return (best_good, best_bad, all_good, stopped)."""
    base_step = 0.1 * abs(start) if start != 0.0 else 0.1 * max(abs(hi - lo), 1.0)

    def step_at(direction: int, power: int) -> float:
        factor = 2 ** power
        if log and start > 0:
            raw = start * ((1.1 if direction > 0 else 0.9) ** min(factor, 1024))  # 1.1 ** 1024 is 2e42: the step after it is the end of the range
        else:
            raw = start + direction * base_step * factor
        return min(hi, max(lo, raw))

    def bisect_between(good_t: _Trial, bad_t: _Trial) -> Tuple[_Trial, _Trial, bool]:
        while not _close_rel(good_t.value, bad_t.value):
            mid = _bisect(good_t.value, bad_t.value, log)
            if _key(mid) in (_key(good_t.value), _key(bad_t.value)):
                break
            t = run_trial(mid)
            if t is None:
                return good_t, bad_t, True
            if t.good:
                good_t = t
            else:
                bad_t = t
        return good_t, bad_t, False

    t0 = run_trial(start)
    assert t0 is not None
    seek_good = not t0.good
    if seek_good:
        notes.append("The bench as it is now is not good. Searched in the good direction.")

    first_for: Dict[int, Optional[_Trial]] = {}
    for direction in (1, -1):
        val = step_at(direction, 0)
        first_for[direction] = None if _same(val, start) else run_trial(val)

    crossed = [t for t in first_for.values() if t is not None and t.good == seek_good]
    if crossed:
        if len(crossed) == 2 and not seek_good:
            notes.append("Both directions fail within 10 % of the start value.")
            chosen = min(crossed, key=lambda t: t.clearance if t.clearance is not None else -math.inf)
        elif len(crossed) == 2:
            chosen = max(crossed, key=lambda t: t.clearance if t.clearance is not None else -math.inf)
        else:
            chosen = crossed[0]
        g, b, cut = bisect_between(chosen, t0) if seek_good else bisect_between(t0, chosen)
        return g, b, False, cut

    order = _direction_order(first_for[1], first_for[-1], worse=not seek_good)
    reached: Set[int] = {d for d in (1, -1) if first_for[d] is None}
    furthest = t0
    stopped = False

    for direction in order:
        last = first_for[direction]
        if last is None:
            reached.add(direction)
            continue
        if not seek_good and abs(last.value - start) > abs(furthest.value - start):
            furthest = last
        bound = hi if direction > 0 else lo
        power = 1
        hit: Optional[_Trial] = None
        while True:
            if _same(last.value, bound):
                reached.add(direction)
                break
            nxt = step_at(direction, power)
            if _same(nxt, last.value):
                nxt = bound
            t = run_trial(nxt)
            if t is None:
                stopped = True
                break
            if t.good == seek_good:
                hit = t
                break
            last = t
            if not seek_good and abs(last.value - start) > abs(furthest.value - start):
                furthest = last
            power += 1
        if hit is not None:
            g, b, cut = bisect_between(hit, last) if seek_good else bisect_between(last, hit)
            return g, b, False, cut
        if stopped:
            break

    if seek_good:
        return None, t0, False, stopped
    if {1, -1} <= reached:
        return t0, None, True, False
    return furthest, None, False, True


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
            return [1, -1] if cu <= cd else [-1, 1]
        return [1, -1] if cu >= cd else [-1, 1]
    return [1, -1]
