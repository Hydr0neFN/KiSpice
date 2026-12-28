"""Runs with many values: sweep, sensitivity, Monte Carlo, worst case and goal seek."""

from __future__ import annotations

import math
import random
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .. import bench as benchmod
from ..expr import ExprError, number
from ..ngspice.deck import DeckError
from ..ngspice.engine import EngineError, Worker
from ..parts.model import Model
from ..project import Project
from ..values import series as decade
from .analysis import Result, Simulator, failure
from .checks import influences_of, one_number

Progress = Callable[[int, int], None]


class Step:
    """One run of a study."""

    def __init__(self, changes: Dict[str, float]):
        self.changes = changes
        self.result: Optional[Result] = None
        self.error = ""
        self.values: List[Optional[float]] = []
        self.problems: List[str] = []

    @property
    def ok(self) -> bool:
        return self.result is not None and self.result.ok


def batch(sim: Simulator, project: Project, jobs: Sequence[Dict[str, float]], expressions: Sequence[str] = (), analysis: Optional[Dict[str, Any]] = None,
          folder: Optional[Callable[[int], Optional[Path]]] = None, cancel: Optional[threading.Event] = None, progress: Optional[Progress] = None) -> List[Step]:
    """Run the analysis once for each set of changed values. Results stay open only when folder gives them a place."""

    def work(worker: Worker, job: Tuple[int, Dict[str, float]]) -> Step:
        i, changes = job
        step = Step(changes)
        place = folder(i) if folder else None
        try:
            step.result = sim.run_on(worker, project, analysis, expressions, changes, place, cancel=cancel)
        except (EngineError, DeckError, benchmod.BenchError) as exc:
            step.error = str(exc)
            step.values = [None] * len(expressions)
            step.problems = [step.error] * len(expressions)
            return step
        if not step.result.ok:
            step.error = str(failure("ngspice stopped before the end", project, step.result.deck, step.result.run))
        for text in expressions if step.result.ok else ():
            try:
                step.values.append(one_number(step.result.value(text)))
                step.problems.append("")
            except ExprError as exc:
                step.values.append(None)
                step.problems.append(str(exc))
        if not step.result.ok:  # a part of a transient gives wrong averages and peaks
            step.values, step.problems = [None] * len(expressions), [step.error] * len(expressions)
        if place is None:
            step.result.run.close()
        return step

    out: List[Step] = []
    for found, job in zip(sim.pool.map(list(enumerate(jobs)), work, cancel, progress), jobs):
        if isinstance(found, Exception):
            step = Step(job)
            step.error = str(found)
            step.values, step.problems = [None] * len(expressions), [step.error] * len(expressions)
            found = step
        out.append(found)
    return out


# ---- sweep -----------------------------------------------------------------------------------------------------------------------

def points(low: float, high: float, count: int, log: bool = False, series: str = "") -> List[float]:
    """Return the values of a sweep. series gives only the values of an E-series between low and high."""
    if series:
        if low <= 0 or high <= 0 or low == high:
            raise DeckError("A sweep over standard values needs 0 < start and 0 < stop, with start different from stop.")
        from ..values import series as decade

        reverse = low > high
        lo, hi = (high, low) if reverse else (low, high)
        first, last = math.floor(math.log10(lo)), math.floor(math.log10(hi))
        out = [float("%.6g" % (v * 10.0 ** d)) for d in range(first, last + 1) for v in decade(series)]
        out = [v for v in out if lo * 0.999999 <= v <= hi * 1.000001]
        if len(out) > 400:
            raise DeckError("This sweep has %d steps. The limit is 400." % len(out))
        return list(reversed(out)) if reverse else out
    if not 2 <= count <= 400:
        raise DeckError("A sweep needs 2 to 400 steps.")
    if log:
        if low <= 0 or high <= 0:
            raise DeckError("A logarithmic sweep needs values above 0.")
        return [float("%.9g" % (low * (high / low) ** (i / (count - 1)))) for i in range(count)]
    return [float("%.9g" % (low + (high - low) * i / (count - 1))) for i in range(count)]


# ---- tolerances ------------------------------------------------------------------------------------------------------------------

def spreads(project: Project, refs: Optional[Sequence[str]] = None) -> Tuple[List[Tuple[str, float, float, bool]], List[str]]:
    """Return (path, nominal, spread, relative) for each value with a tolerance, and the parts that KiSpice cannot vary."""
    out: List[Tuple[str, float, float, bool]] = []
    fixed: List[str] = []
    for ref, m in project.models.items():
        if refs is not None and ref not in refs or m.write is None:
            continue
        tolerance = project.bench["parts"].get(ref, {}).get("tolerance")
        if tolerance in (None, ""):
            tolerance = m.limits.get("tolerance")
        name = next(iter(m.params), "")
        if tolerance is not None and name and m.p(name) != 0:
            out.append(("%s.%s" % (ref, name), m.p(name), number(tolerance), True))
        if m.limits.get("vos_max") and "Vos" in m.params:
            out.append(("%s.Vos" % ref, m.p("Vos"), m.limits["vos_max"], False))
        elif tolerance is None and m.kind in ("kicad", "file", "ltspice", "spice"):
            fixed.append(ref)
    return [s for s in out if s[2] > 0], fixed


def _involved(project: Project, expressions: Sequence[str]) -> List[str]:
    return sorted({ref for text in expressions for ref in influences_of(project, text)})


def _shifted(entry: Tuple[str, float, float, bool], amount: float) -> float:
    """Return the value at a part of its spread: amount -1 is the lowest and +1 the highest value."""
    _, nominal, spread, relative = entry
    return nominal * (1 + spread * amount) if relative else nominal + spread * amount


def sensitivity(sim: Simulator, project: Project, expression: str, analysis: Optional[Dict[str, Any]] = None, cancel: Optional[threading.Event] = None,
                progress: Optional[Progress] = None) -> Dict[str, Any]:
    """Return how much each tolerance moves a measurement, and the worst case.

    Each value goes up by a tenth of its tolerance (1 % at most). The worst case then runs all values at the ends that push the result the same way.
    """
    entries, fixed = spreads(project, _involved(project, [expression]))
    steps = [min(0.1, 0.01 / e[2]) if e[3] else 0.1 for e in entries]
    jobs: List[Dict[str, float]] = [{}] + [{e[0]: _shifted(e, s)} for e, s in zip(entries, steps)]
    runs = batch(sim, project, jobs, [expression], analysis, None, cancel, progress)
    base = runs[0].values[0]
    if base is None:
        raise ExprError(runs[0].problems[0] or runs[0].error)
    rows = []
    for e, s, run in zip(entries, steps, runs[1:]):
        v = run.values[0]
        effect = None if v is None else (v - base) / s
        rows.append({"path": e[0], "nominal": e[1], "spread": e[2], "relative": e[3], "effect": effect, "error": run.problems[0]})
    known = [r["effect"] or 0.0 for r in rows]
    rows.sort(key=lambda r: -abs(r["effect"] or 0.0))
    out = {"expr": expression, "nominal": base, "rows": rows, "fixed": fixed, "rss": math.sqrt(sum(x * x for x in known)), "linear": sum(abs(x) for x in known), "worst": None, "worst_ok": None}
    if entries:
        up = {e[0]: _shifted(e, 1.0 if k >= 0 else -1.0) for e, k in zip(entries, known)}
        down = {e[0]: _shifted(e, -1.0 if k >= 0 else 1.0) for e, k in zip(entries, known)}
        ends = [r.values[0] for r in batch(sim, project, [down, up], [expression], analysis, None, cancel)]
        if None not in ends:
            low_end, high_end = min(ends), max(ends)  # type: ignore[type-var]
            out["worst"] = [min(low_end, base), max(high_end, base)]
            out["worst_ok"] = low_end <= base <= high_end
    return out


def monte_carlo(sim: Simulator, project: Project, expressions: Sequence[str], count: int = 100, seed: int = 1, gauss: bool = False, analysis: Optional[Dict[str, Any]] = None,
                folder: Optional[Callable[[int], Optional[Path]]] = None, cancel: Optional[threading.Event] = None, progress: Optional[Progress] = None) -> Dict[str, Any]:
    """Run with random part values inside their tolerances. The first run has the nominal values. gauss: the tolerance is 3 sigma."""
    if not 2 <= count <= 2000:
        raise DeckError("Monte Carlo needs 2 to 2000 runs.")
    entries, fixed = spreads(project, _involved(project, expressions) if expressions else None)
    if not entries:
        raise DeckError("No part value with a tolerance has an effect on this measurement.")
    jobs: List[Dict[str, float]] = [{}]
    for i in range(1, count):
        rng = random.Random(seed * 1000003 + i)
        jobs.append({e[0]: _shifted(e, max(-1.0, min(1.0, rng.gauss(0, 1 / 3.0))) if gauss else rng.uniform(-1, 1)) for e in entries})
    steps = batch(sim, project, jobs, expressions, analysis, folder, cancel, progress)
    stats = []
    for k, text in enumerate(expressions):
        good = [s.values[k] for s in steps if s.values[k] is not None]
        stats.append(dict(statistics(good), expr=text, failed=len(steps) - len(good), problem=next((s.problems[k] for s in steps if s.problems[k]), "")))  # type: ignore[arg-type]
    return {"steps": steps, "stats": stats, "varied": [e[0] for e in entries], "fixed": fixed, "seed": seed}


def statistics(numbers: Sequence[float]) -> Dict[str, Any]:
    """Return the usual numbers of a set of results."""
    if not numbers:
        return {"count": 0, "mean": None, "sigma": None, "low": None, "high": None, "p05": None, "p95": None}
    mean = math.fsum(numbers) / len(numbers)
    order = sorted(numbers)

    def part(q: float) -> float:
        at = q * (len(order) - 1)
        i = min(int(at), len(order) - 2) if len(order) > 1 else 0
        return order[i] + (order[min(i + 1, len(order) - 1)] - order[i]) * (at - i)

    sigma = math.sqrt(math.fsum((v - mean) ** 2 for v in numbers) / (len(numbers) - 1)) if len(numbers) > 1 else 0.0
    return {"count": len(numbers), "mean": mean, "sigma": sigma, "low": order[0], "high": order[-1], "p05": part(0.05), "p95": part(0.95)}


# ---- goal seek -------------------------------------------------------------------------------------------------------------------

def solve(sim: Simulator, project: Project, path: str, expression: str, target: float, low: Optional[float] = None, high: Optional[float] = None,
          analysis: Optional[Dict[str, Any]] = None, cancel: Optional[threading.Event] = None) -> Dict[str, Any]:
    """Find the value of a part, a source or a variable that brings a measurement to a target, and the standard values near it."""
    now = benchmod.get_value(project.bench, path, project.models)
    ref = path if path in project.models else path.rpartition(".")[0]
    model: Optional[Model] = project.models.get(ref)
    param = model.params.get(path[len(ref) + 1:] if ref != path else next(iter(model.params), "")) if model else None
    log = bool(param.log) if param else now > 0
    if low is None:
        low = now / 100 if log else (param.low if param and param.low is not None else min(0.0, 2 * now))
    if high is None:
        high = now * 100 if log else (param.high if param and param.high is not None else max(2 * now, 1.0))
    if low == high or log and low <= 0:
        raise DeckError("Goal seek needs a range with two different limits.")
    tried: Dict[float, float] = {}
    problem = ""

    def measure(values: Sequence[float]) -> None:
        nonlocal problem
        fresh = [v for v in values if v not in tried]
        for v, step in zip(fresh, batch(sim, project, [{path: v} for v in fresh], [expression], analysis, None, cancel)):
            if step.values[0] is None:
                problem = step.problems[0]
            else:
                tried[v] = step.values[0]

    measure(sorted(set(points(low, high, 13, log) + ([now] if low <= now <= high else []))))
    if len(tried) < 2:
        raise ExprError(problem or "The measurement has no result in this range.")
    # An error counts against the target. For a target near 0 it counts against the range of the results.
    scale = lambda: max(abs(target), 1e-3 * (max(tried.values()) - min(tried.values())), 1e-12)
    best: Optional[Tuple[float, float]] = None
    for _ in range(14):
        order = sorted(tried)
        pairs = [(a, b) for a, b in zip(order, order[1:]) if (tried[a] - target) * (tried[b] - target) <= 0]
        if not pairs:
            break
        a, b = min(pairs, key=lambda p: abs(math.log(p[0] / now)) if log and now > 0 else abs(p[0] - now)) if best is None else min(pairs, key=lambda p: abs(p[1] - p[0]))
        best = (a, b)
        close = min((a, b), key=lambda v: abs(tried[v] - target))
        if abs(tried[close] - target) <= 1e-4 * scale() or abs(b - a) <= 1e-6 * max(abs(a), abs(b)):
            break
        ya, yb = tried[a] - target, tried[b] - target
        k = min(max(ya / (ya - yb), 0.02), 0.98) if ya != yb else 0.5
        spread = (0.5 * k, k, 0.5 + 0.5 * k)
        measure([a * (b / a) ** t if log else a + (b - a) * t for t in spread])
    value = min(tried, key=lambda v: (abs(tried[v] - target), abs(v - best[0]) if best else 0.0))
    found = abs(tried[value] - target) <= 1e-2 * scale()
    others: List[float] = []
    if found and best is not None:
        order = sorted(tried)
        groups: List[List[Tuple[float, float]]] = []
        for a, b in zip(order, order[1:]):
            if (tried[a] - target) * (tried[b] - target) <= 0:
                if groups and a <= groups[-1][-1][1]:
                    groups[-1].append((a, b))
                else:
                    groups.append([(a, b)])
        for group in groups:
            lo, hi = group[0][0], group[-1][1]
            if lo <= value <= hi or (best[0] <= hi and lo <= best[1]):
                continue
            a, b = min(group, key=lambda p: abs(tried[p[0]] - target) + abs(tried[p[1]] - target))
            ya, yb = tried[a] - target, tried[b] - target
            t = ya / (ya - yb) if ya != yb else 0.5
            others.append(a * (b / a) ** t if log and a > 0 and b > 0 else a + (b - a) * t)
    jump = list(best) if best and not found else None
    out: Dict[str, Any] = {"path": path, "expr": expression, "target": target, "value": value, "result": tried[value], "found": found,
                           "jump": jump, "range": [min(tried.values()), max(tried.values())], "others": others, "standard": []}
    if found and log and model is not None and model.kind in ("R", "C", "L"):
        for name in ("E12", "E24", "E96"):
            dec = math.floor(math.log10(value)) if value > 0 else 0
            cands = sorted(float("%.6g" % (c * 10.0 ** d)) for d in (dec - 1, dec, dec + 1) for c in decade(name))
            below = [c for c in cands if c <= value]
            above = [c for c in cands if c >= value]
            pair = sorted({p for p in (below[-1] if below else None, above[0] if above else None) if p is not None})
            measure(pair)
            got = [p for p in pair if p in tried]
            if got:
                v = min(got, key=lambda p: abs(tried[p] - target))
                out["standard"].append({"series": name, "value": v, "result": tried[v]})
    out["tried"] = sorted(tried.items())
    return out
