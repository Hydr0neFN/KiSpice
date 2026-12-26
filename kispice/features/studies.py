"""Studies that run the circuit many times: sweep, Monte Carlo, sensitivity, goal seek."""

from __future__ import annotations

import copy
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import bench as benchmod
from ..api import Problem, Query, Route, analysis_in, as_list, as_object, integer, need, real
from ..expr import number, parse, unit_of
from ..project import Project
from ..session import Job, RunSet, Session
from ..sim.analysis import title
from ..sim.studies import batch, monte_carlo, points, sensitivity, solve
from ..values import format_eng


def _own(s: Session) -> Project:
    """Return the project with the bench of now: all runs of a study use it, also when the user changes the bench in the middle."""
    with s.project.lock:
        return s.project.snapshot(copy.deepcopy(s.project.bench))


def _new_run(s: Session, kind: str, text: str, what: Dict[str, Any]) -> Tuple[RunSet, Project, List[str]]:
    """Return a new run, the project for it and the expressions of its bench."""
    with s.project.lock:  # so that the mark of the run belongs to this bench
        return s.new_run(kind, text, what), _own(s), s.expressions()


def start_sweep(s: Session, path: str, low: float, high: float, count: int = 10, log: bool = False, series: str = "", values: Sequence[float] = (),
                analysis: Optional[Dict[str, Any]] = None) -> Job:
    """Run the analysis for some values of a part, a source, a variable or the temperature."""
    what = s.analysis_of(analysis)
    with s.project.lock:
        benchmod.get_value(s.project.bench, path, s.project.models)
    steps = list(values) or points(low, high, count, log, series)
    text = "%s, %s = %s to %s" % (title(what), path, format_eng(steps[0]), format_eng(steps[-1]))

    def work(job: Job) -> Dict[str, Any]:
        run, project, expressions = _new_run(s, "sweep", text, what)
        run.path, run.log_axis = path, log or bool(series)
        with s.kept(run):
            run.steps = batch(s.sim, project, [{path: v} for v in steps], expressions, what, lambda i: s.place(run, i), job.cancel, job.progress)
            return s.finish(run)

    return s.start("study", text, work)


def start_monte_carlo(s: Session, expressions: Sequence[str], count: int = 100, seed: int = 1, gauss: bool = False, analysis: Optional[Dict[str, Any]] = None) -> Job:
    """Run with random part values inside their tolerances."""
    what = s.analysis_of(analysis)
    for e in expressions:
        parse(e)
    text = "Monte Carlo, %d runs, %s" % (count, title(what))

    def work(job: Job) -> Dict[str, Any]:
        run, project, _ = _new_run(s, "montecarlo", text, what)
        with s.kept(run):
            # Many long transients need much disk space, so only the first 100 runs keep their traces.
            found = monte_carlo(s.sim, project, expressions, count, seed, gauss, what, lambda i: s.place(run, i) if i < 100 else None, job.cancel, job.progress)
            run.steps, run.stats = found["steps"], [dict(row, unit=unit_of(row["expr"], what["type"] == "ac")) for row in found["stats"]]
            for step in run.steps[100:]:
                step.result = None
            out = s.finish(run)
            out.update({k: found[k] for k in ("varied", "fixed", "seed")}, stats=run.stats)
            return out

    return s.start("study", text, work)


def start_sensitivity(s: Session, expression: str, analysis: Optional[Dict[str, Any]] = None) -> Job:
    """Find the parts whose tolerances move a measurement most."""
    what = s.analysis_of(analysis)
    unit = unit_of(expression, what["type"] == "ac")
    parse(expression)
    return s.start("study", "Sensitivity of %s" % expression,
                   lambda job: dict(sensitivity(s.sim, _own(s), expression, what, job.cancel, job.progress), unit=unit, analysis=title(what)))


def start_solve(s: Session, path: str, expression: str, target: float, low: Optional[float] = None, high: Optional[float] = None, analysis: Optional[Dict[str, Any]] = None) -> Job:
    """Find the value that brings a measurement to a target."""
    what = s.analysis_of(analysis)
    unit = unit_of(expression, what["type"] == "ac")
    parse(expression)
    return s.start("study", "%s for %s = %s" % (path, expression, format_eng(target)),
                   lambda job: dict(solve(s.sim, _own(s), path, expression, target, low, high, what, job.cancel), unit=unit, analysis=title(what)))


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _sweep(s: Session, m: Any, q: Query, b: Any) -> Any:
    (path,) = need(b, "path")
    analysis = analysis_in(b)
    if b.get("values") is not None:
        values = as_list(b["values"], "values")
        if values:
            steps = [number(v) for v in values]
            return start_sweep(s, str(path), 0.0, 0.0, values=steps, analysis=analysis).view()
    low, high = need(b, "low", "high")
    return start_sweep(s, str(path), real(b, "low") or 0.0, real(b, "high") or 0.0, integer(b, "count", 10), bool(b.get("log")), str(b.get("series") or ""), (), analysis).view()


def _monte_carlo(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = as_object(b)
    exprs = [] if b.get("exprs") is None else as_list(b["exprs"], "exprs")
    return start_monte_carlo(s, [str(e) for e in exprs], integer(b, "count", 100), integer(b, "seed", 1), bool(b.get("gauss")), analysis_in(b)).view()


def _sensitivity(s: Session, m: Any, q: Query, b: Any) -> Any:
    (expr,) = need(b, "expr")
    return start_sensitivity(s, str(expr), analysis_in(b)).view()


def _solve(s: Session, m: Any, q: Query, b: Any) -> Any:
    path, expr, _ = need(b, "path", "expr", "target")
    target = real(b, "target")
    if target is None:
        raise Problem(400, "the target is empty")
    return start_solve(s, str(path), str(expr), target, real(b, "low"), real(b, "high"), analysis_in(b)).view()


ROUTES: List[Route] = [
    ("POST", r"/api/sweep", _sweep),
    ("POST", r"/api/montecarlo", _monte_carlo),
    ("POST", r"/api/sensitivity", _sensitivity),
    ("POST", r"/api/solve", _solve),
]
