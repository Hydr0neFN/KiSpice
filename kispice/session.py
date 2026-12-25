"""An open project with its runs, jobs, results and undo steps. The web server is a thin layer on top of it."""

from __future__ import annotations

import base64
import copy
import csv
import io
import json
import math
import queue
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from contextlib import contextmanager
from html import unescape
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from . import bench as benchmod
from . import kicad
from .bench import BenchError
from .expr import FUNCTIONS, ExprError, Wave, _window, evaluate, number, parse, unit_of, unwrap_degrees
from .kicad import KiCadError, writeback
from .kicad.design import Component
from .kicad.link import LinkError
from .kicad.schematic import page_svg
from .kicad.writeback import WriteBackError
from .ngspice.deck import DeckError
from .ngspice.engine import Cancelled, EngineError
from .parts.attach import MODEL_ENDINGS, list_models
from .project import LTSPICE, Project
from .sim.analysis import Point, Result, Simulator, failure, operating_point, title
from .sim.checks import assumptions, empty_row, influences_of, judge, preflight, run_checks, stress
from .sim.faults import FaultFinder, bring_up
from .sim.heat import work_out
from .sim.studies import Step, batch, monte_carlo, points, sensitivity, solve
from .thermal.data import foster_text, plecs
from .values import format_eng

KEEP_RUNS = 30
KEEP_UNDO = 100
KEEP_POINTS = 3000000  # numbers in the cache of calculated traces
RUN_LIMIT = 600.0
UPLOADS = "kispice-models"
MODEL_FILES = MODEL_ENDINGS + (".asy",)
TABLE_FILES = (".csv", ".tsv")
_CIRCUIT = ("ground", "temperature", "sources", "loads", "instruments", "parts", "models", "vars", "options")

# Errors that have a text for the user. All other exceptions are faults of KiSpice.
USER_ERRORS = (EngineError, DeckError, BenchError, ExprError, KiCadError, LinkError, WriteBackError, LookupError, ValueError, OSError)


class Conflict(Exception):
    """The page sent a bench that is older than the bench of the server."""


class Job:
    """Work in a thread: an operating point, a run or a study."""

    def __init__(self, session: "Session", number_: int, kind: str, text: str):
        self.id = "%s%d" % (kind, number_)
        self.kind, self.title = kind, text
        self.status = "running"  # running, done, failed or stopped
        self.done, self.total, self.text = 0.0, 0.0, ""
        self.parts: List[str] = []
        self.log: List[str] = []
        self.result: Any = None
        self.cancel = threading.Event()
        self.started, self.seconds = time.time(), 0.0
        self.finished = threading.Event()
        self._session, self._told = session, 0.0

    def progress(self, done: float, total: float) -> None:
        self.done, self.total = done, total
        self._tell()

    def message(self, text: str) -> None:
        """Take a progress text of ngspice, for example tran: 45.2%."""
        found = re.search(r"([\d.]+)\s*%", text)
        if found:
            self.progress(float(found.group(1)), 100.0)

    def _tell(self) -> None:
        now = time.monotonic()
        if now - self._told > 0.15:
            self._told = now
            self._session.emit("job", self.view())

    def view(self, full: bool = False) -> Dict[str, Any]:
        out = {k: getattr(self, k) for k in ("id", "kind", "title", "status", "done", "total", "text", "parts", "started", "seconds")}
        if full:
            out.update(result=self.result, log=self.log)
        return out


class RunSet:
    """The results of one run or of one study."""

    def __init__(self, number_: int, kind: str, text: str, analysis: Dict[str, Any], circuit: int):
        self.id, self.kind, self.title, self.analysis, self.circuit = number_, kind, text, analysis, circuit
        self.steps: List[Step] = []
        self.path = ""  # the value that a sweep changes
        self.log_axis = False
        self.live = False
        self.pinned = False
        self.created = time.time()
        self.stats: List[Dict[str, Any]] = []
        self.folder: Optional[Path] = None

    def label(self, i: int) -> str:
        if self.kind == "montecarlo":
            return "nominal" if i == 0 else "run %d" % (i + 1)
        return ", ".join("%s = %s" % (k, format_eng(v)) for k, v in self.steps[i].changes.items())

    def view(self) -> Dict[str, Any]:
        first = next((s.result for s in self.steps if s.result is not None), None)
        return {
            "id": self.id, "kind": self.kind, "title": self.title, "analysis": self.analysis, "circuit": self.circuit, "path": self.path, "log": self.log_axis,
            "live": self.live, "pinned": self.pinned, "created": self.created, "stats": self.stats, "attempt": first.attempt if first else "",
            "warnings": first.deck.warnings[:20] if first else [], "seconds": round(sum(s.result.run.run_time for s in self.steps if s.result is not None), 3),
            "steps": [{"label": self.label(i), "changes": s.changes, "ok": s.ok, "error": s.error, "values": s.values} for i, s in enumerate(self.steps)],
        }


class Session:
    """One project that is open in KiSpice."""

    def __init__(self, project: Project, sim: Optional[Simulator] = None, watch: bool = True):
        self.project = project
        self.sim = sim or Simulator()
        self.rev = 1
        self.circuit = 1  # the rev of the last change that has an effect on the simulation
        self.op: Dict[str, Any] = {"rev": 0, "ok": False, "error": "", "running": True}
        self.point: Optional[Point] = None
        self.jobs: "OrderedDict[str, Job]" = OrderedDict()
        self.runs: "OrderedDict[int, RunSet]" = OrderedDict()
        self.messages: List[Dict[str, Any]] = []
        self.link: Any = None
        self._lock = threading.RLock()
        self._listeners: List["queue.Queue[Tuple[str, Any]]"] = []
        self._count = 0
        self._undo: List[Tuple[Any, float, Dict[str, Any]]] = []
        self._redo: List[Tuple[Any, float, Dict[str, Any]]] = []
        self._rows: Dict[str, Dict[str, Any]] = {}
        self._waves: "OrderedDict[Tuple[int, int, str], Wave]" = OrderedDict()
        self._finder: Optional[FaultFinder] = None
        self._heat: Optional[Tuple[Dict[str, Any], Any]] = None  # the last heat study and what it is based on
        self._board_text: Tuple[str, bytes] = ("", b"")
        self._closed = threading.Event()
        base = kicad.cache_dir() / "runs"
        base.mkdir(parents=True, exist_ok=True)
        _remove_old(base)
        self.folder = Path(tempfile.mkdtemp(prefix="session-", dir=str(base)))
        self._bench_mark = kicad.fingerprint([project.bench_path])
        self._board_mark = kicad.fingerprint([project.board_path])
        self._pending: Dict[str, str] = {}
        self._bad = ""
        if watch:
            threading.Thread(target=self._watch, daemon=True).start()

    def close(self) -> None:
        """Stop all work and delete the results."""
        if self._closed.is_set():
            return
        self._closed.set()
        with self._lock:
            for job in self.jobs.values():
                job.cancel.set()
        self.emit("closed", {})
        self.sim.close()
        shutil.rmtree(str(self.folder), ignore_errors=True)

    # ---- events --------------------------------------------------------------------------------------------------------------

    def listen(self) -> "queue.Queue[Tuple[str, Any]]":
        """Return a queue that gets each event as (name, data)."""
        q: "queue.Queue[Tuple[str, Any]]" = queue.Queue(maxsize=2000)
        with self._lock:
            self._listeners.append(q)
        return q

    def forget(self, q: "queue.Queue[Tuple[str, Any]]") -> None:
        with self._lock:
            if q in self._listeners:
                self._listeners.remove(q)

    @property
    def listeners(self) -> int:
        return len(self._listeners)

    def emit(self, name: str, data: Any) -> None:
        with self._lock:
            for q in self._listeners:
                try:
                    q.put_nowait((name, data))
                except queue.Full:  # the reader is too slow: it gets "lost" as its next event and starts again
                    with q.mutex:
                        q.queue.clear()
                    q.put_nowait(("lost", {}))

    def note(self, level: str, text: str) -> None:
        """Tell the user something. level: info, warning or error."""
        entry = {"level": level, "text": text, "time": time.time()}
        with self._lock:
            self.messages = (self.messages + [entry])[-50:]
        self.emit("note", entry)

    # ---- jobs ----------------------------------------------------------------------------------------------------------------

    def start(self, kind: str, text: str, work: Callable[[Job], Any], replace: bool = True) -> Job:
        """Run work(job) in a thread. A new job stops an older job of the same kind."""
        with self._lock:
            if replace:
                for old in self.jobs.values():
                    if old.kind == kind and old.status == "running":
                        old.cancel.set()
            self._count += 1
            job = Job(self, self._count, kind, text)
            self.jobs[job.id] = job
            for key in [k for k, j in self.jobs.items() if j.status != "running"][:-40]:
                del self.jobs[key]
        threading.Thread(target=self._work, args=(job, work), daemon=True).start()
        return job

    def _work(self, job: Job, work: Callable[[Job], Any]) -> None:
        self.emit("job", job.view())
        status = "done"
        try:
            job.result = work(job)
            if job.cancel.is_set():
                status = "stopped"
        except Cancelled:
            status = "stopped"
        except USER_ERRORS as exc:
            status, job.text = "stopped" if job.cancel.is_set() else "failed", _text(exc)
            job.parts, job.log = list(getattr(exc, "parts", [])), list(getattr(exc, "log", []))[-80:]
        except Exception as exc:
            traceback.print_exc()
            status, job.text = "failed", "KiSpice has a fault in this step (%s: %s). The terminal shows the details." % (type(exc).__name__, exc)
        job.seconds = round(time.time() - job.started, 3)
        job.status = status
        job.finished.set()
        self.emit("job", job.view())

    def stop(self, job_id: str) -> bool:
        """Stop a job. Return False when the job does not exist any more: start() forgets old jobs."""
        job = self.jobs.get(job_id)
        if job is not None:
            job.cancel.set()
        return job is not None

    # ---- bench ---------------------------------------------------------------------------------------------------------------

    def set_bench(self, raw: Any, rev: Optional[int] = None, key: Any = None) -> None:
        """Replace the bench and save it. rev is the state that the page has. key joins the steps of one slider to one undo step."""
        p = self.project
        with p.lock:
            if rev is not None and rev != self.rev:
                raise Conflict("The bench changed in another window.")
            before = copy.deepcopy(p.bench)
            self._apply(raw)
            if any(before[k] != p.bench[k] for k in before if k != "probes"):  # a new trace is not a step for undo
                now = time.monotonic()
                if not (key is not None and self._undo and self._undo[-1][0] == key and now - self._undo[-1][1] < 2.0):
                    self._undo.append((key, now, before))
                else:
                    self._undo[-1] = (key, now, self._undo[-1][2])
                del self._undo[:-KEEP_UNDO]
                self._redo = []

    def _apply(self, raw: Any, save: bool = True) -> None:
        p = self.project
        with p.lock:
            new = benchmod.normalize(raw)
            problems = benchmod.check_values(new)
            if problems:
                raise BenchError("; ".join(problems[:4]))
            before = {k: p.bench[k] for k in _CIRCUIT}
            p.set_bench(new, save)
            self._bench_mark = kicad.fingerprint([p.bench_path])
            self.rev += 1
            changed = any(p.bench[k] != before[k] for k in _CIRCUIT)
            if changed:
                self.circuit = self.rev
        self.emit("state", {"rev": self.rev, "circuit": self.circuit})
        if changed:
            self.refresh()

    def undo(self, redo: bool = False) -> bool:
        """Go one bench change back, or forward again. Return False when there is none."""
        p = self.project
        with p.lock:
            source, target = (self._redo, self._undo) if redo else (self._undo, self._redo)
            if not source:
                return False
            key, _, bench = source[-1]
            before = copy.deepcopy(p.bench)
            self._apply(bench)
            source.pop()
            target.append((key, 0.0, before))
        return True

    def set_values(self, changes: Dict[str, Any]) -> None:
        """Set tunable values, for example {"R1": "4.7k", "PSU1.volts": 3.3}. None gives a part its schematic value again."""
        p = self.project
        with p.lock:
            bench = copy.deepcopy(p.bench)
            for path, value in changes.items():
                if value is None:
                    benchmod.reset_value(bench, path, p.models)
                else:
                    benchmod.set_value(bench, path, value, p.models)
            self.set_bench(bench, key=tuple(sorted(changes)))

    def set_part(self, ref: str, changes: Dict[str, Any], everywhere: bool = False) -> None:
        """Change the settings of a part: model, state, tolerance, params, value. None deletes a setting.

        everywhere puts the model into a rule for all parts with the same value.
        """
        p = self.project
        with p.lock:
            comp = p.design.components.get(ref)
            if comp is None:
                raise LookupError("no part has the name %r" % ref)
            bench = copy.deepcopy(p.bench)
            entry = bench["parts"].setdefault(ref, {})
            if everywhere:
                match = {"value": comp.value, "part": comp.part}
                bench["models"] = [r for r in bench["models"] if r.get("match") != match]
                rule = {k: v for k, v in changes.items() if v is not None}
                if rule:
                    bench["models"].append(dict(rule, match=match))
                for key in changes:
                    entry.pop(key, None)
            else:
                for key, value in changes.items():
                    if value is None:
                        entry.pop(key, None)
                    else:
                        entry[key] = value
            if not entry:
                del bench["parts"][ref]
            self.set_bench(bench)

    def add_supplies(self) -> int:
        """Add a supply for each net whose name holds a voltage and that nothing drives. Return the number of new supplies."""
        p = self.project
        with p.lock:
            found = benchmod.suggest_sources(p.design, p.models, p.bench)
            if found:
                bench = copy.deepcopy(p.bench)
                bench["sources"] += found
                self.set_bench(bench)
            return len(found)

    # ---- operating point -----------------------------------------------------------------------------------------------------

    def refresh(self) -> Job:
        """Calculate the operating point of the present bench in the background."""
        p, circuit = self.project, self.circuit

        def work(job: Job) -> None:
            answer: Dict[str, Any] = {"rev": circuit, "ok": False, "error": "", "parts": [], "log": [], "attempt": "", "stress": [], "running": False}
            point = None
            first = preflight(p)
            if any(r["code"] == "no-ground" for r in first):
                answer["error"] = next(r["text"] for r in first if r["code"] == "no-ground")
            else:
                try:
                    point = operating_point(self.sim, p, cancel=job.cancel, causes=True)
                except Cancelled:
                    raise
                except (EngineError, DeckError, BenchError) as exc:
                    answer.update(error=str(exc), parts=list(getattr(exc, "parts", [])), log=list(getattr(exc, "log", []))[-80:])
            with p.lock:
                if circuit != self.circuit or job.cancel.is_set():
                    raise Cancelled("a newer bench is in use")
                answer["preflight"] = preflight(p, point)
                if point is not None:
                    answer.update(point.answer(), ok=True, attempt=point.result.attempt, stress=stress(p, point.result, point.lost), warnings=point.result.deck.warnings[:20])
                    self._judge(point.result, {"type": "op"}, circuit)
                self.point, self.op = point, answer
            self.emit("op", {"rev": circuit, "ok": answer["ok"]})

        return self.start("op", "Operating point", work)

    # ---- runs ----------------------------------------------------------------------------------------------------------------

    def _new_run(self, kind: str, text: str, analysis: Dict[str, Any]) -> RunSet:
        with self._lock:
            self._count += 1
            run = RunSet(self._count, kind, text, analysis, self.circuit)
            run.folder = self.folder / ("run%d" % run.id)
            return run

    def _add_run(self, run: RunSet) -> None:
        with self._lock:
            if run.live:
                for old in [r for r in self.runs.values() if r.live and not r.pinned]:
                    self._drop(old)
            self.runs[run.id] = run
            for old in [r for r in self.runs.values() if not r.pinned][:-KEEP_RUNS]:
                self._drop(old)
        self.emit("run", {"id": run.id})

    @contextmanager
    def _kept(self, run: RunSet) -> Iterator[None]:
        """Delete the folder of a run that is not in the list at the end, because it failed or the user stopped it."""
        try:
            yield
        finally:
            if run.id not in self.runs:
                shutil.rmtree(str(run.folder), ignore_errors=True)

    def _drop(self, run: RunSet) -> None:
        self.runs.pop(run.id, None)
        for key in [k for k in self._waves if k[0] == run.id]:
            del self._waves[key]
        if run.folder:
            shutil.rmtree(str(run.folder), ignore_errors=True)

    def delete_run(self, run_id: int) -> None:
        with self._lock:
            self._drop(self._run(run_id))
        self.emit("run", {"id": None})

    def pin_run(self, run_id: int, pinned: bool, text: str = "") -> None:
        """Keep a run as a reference for later runs."""
        with self._lock:
            run = self._run(run_id)
            run.pinned = pinned
            run.live = run.live and not pinned
            run.title = text or run.title
        self.emit("run", {"id": run_id})

    def _run(self, run_id: int) -> RunSet:
        run = self.runs.get(run_id)
        if run is None:
            raise LookupError("The run %s does not exist any more." % run_id)
        return run

    def _expressions(self) -> List[str]:
        bench = self.project.bench
        return [str(e) for e in bench["probes"]] + [c["expr"] for c in bench["checks"]]

    def _analysis(self, analysis: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        with self.project.lock:
            return benchmod.normalize({"analysis": dict(analysis or self.project.bench["analysis"])})["analysis"]

    def start_run(self, analysis: Optional[Dict[str, Any]] = None, live: bool = False) -> Job:
        """Run the analysis of the bench. A live run replaces the live run before it."""
        what = self._analysis(analysis)
        if what["type"] == "op":
            return self.refresh()

        def work(job: Job) -> Dict[str, Any]:
            run = self._new_run("run", title(what), what)
            run.live = live
            step = Step({})
            with self._kept(run):
                step.result = result = self.sim.run(self.project, what, self._expressions(), folder=run.folder, timeout=RUN_LIMIT, progress=job.message, cancel=job.cancel)
                if not result.ok:
                    trouble = failure("ngspice stopped before the end", self.project, result.deck, result.run)
                    step.error, job.parts, job.log = str(trouble), trouble.parts, result.run.log[-80:]
                    if result.plot is None:
                        raise trouble
                run.steps.append(step)
                self._add_run(run)
            with self.project.lock:
                self._judge(result, what, run.circuit)
            return {"run": run.id, "error": step.error}

        return self.start("run", title(what), work)

    def start_sweep(self, path: str, low: float, high: float, count: int = 10, log: bool = False, series: str = "", values: Sequence[float] = (),
                    analysis: Optional[Dict[str, Any]] = None) -> Job:
        """Run the analysis for some values of a part, a source, a variable or the temperature."""
        what = self._analysis(analysis)
        with self.project.lock:
            benchmod.get_value(self.project.bench, path, self.project.models)
        steps = list(values) or points(low, high, count, log, series)
        text = "%s, %s = %s to %s" % (title(what), path, format_eng(steps[0]), format_eng(steps[-1]))

        def work(job: Job) -> Dict[str, Any]:
            run = self._new_run("sweep", text, what)
            run.path, run.log_axis = path, log or bool(series)
            with self._kept(run):
                run.steps = batch(self.sim, self.project, [{path: v} for v in steps], self._expressions(), what, lambda i: self._place(run, i), job.cancel, job.progress)
                return self._finish(run)

        return self.start("study", text, work)

    def start_monte_carlo(self, expressions: Sequence[str], count: int = 100, seed: int = 1, gauss: bool = False, analysis: Optional[Dict[str, Any]] = None) -> Job:
        """Run with random part values inside their tolerances."""
        what = self._analysis(analysis)
        for e in expressions:
            parse(e)
        text = "Monte Carlo, %d runs, %s" % (count, title(what))

        def work(job: Job) -> Dict[str, Any]:
            run = self._new_run("montecarlo", text, what)
            with self._kept(run):
                # Many long transients need much disk space, so only the first 100 runs keep their traces.
                found = monte_carlo(self.sim, self.project, expressions, count, seed, gauss, what, lambda i: self._place(run, i) if i < 100 else None, job.cancel, job.progress)
                run.steps, run.stats = found["steps"], [dict(s, unit=unit_of(s["expr"], what["type"] == "ac")) for s in found["stats"]]
                for s in run.steps[100:]:
                    s.result = None
                out = self._finish(run)
                out.update({k: found[k] for k in ("varied", "fixed", "seed")}, stats=run.stats)
                return out

        return self.start("study", text, work)

    @staticmethod
    def _place(run: RunSet, i: int) -> Path:
        assert run.folder is not None
        return run.folder / str(i)

    def _finish(self, run: RunSet) -> Dict[str, Any]:
        """Keep a study when one of its steps has a result."""
        if not any(s.result is not None and s.result.plot is not None for s in run.steps):
            raise EngineError("All steps failed. The first problem: %s" % next((s.error for s in run.steps if s.error), "no result"))
        self._add_run(run)
        return {"run": run.id, "failed": sum(1 for s in run.steps if s.error)}

    def start_sensitivity(self, expression: str, analysis: Optional[Dict[str, Any]] = None) -> Job:
        """Find the parts whose tolerances move a measurement most."""
        what = self._analysis(analysis)
        unit = unit_of(expression, what["type"] == "ac")
        parse(expression)
        return self.start("study", "Sensitivity of %s" % expression,
                          lambda job: dict(sensitivity(self.sim, self.project, expression, what, job.cancel, job.progress), unit=unit, analysis=title(what)))

    def start_solve(self, path: str, expression: str, target: float, low: Optional[float] = None, high: Optional[float] = None, analysis: Optional[Dict[str, Any]] = None) -> Job:
        """Find the value that brings a measurement to a target."""
        what = self._analysis(analysis)
        unit = unit_of(expression, what["type"] == "ac")
        parse(expression)
        return self.start("study", "%s for %s = %s" % (path, expression, format_eng(target)),
                          lambda job: dict(solve(self.sim, self.project, path, expression, target, low, high, what, job.cancel), unit=unit, analysis=title(what)))

    # ---- checks --------------------------------------------------------------------------------------------------------------

    def _judge(self, result: Result, analysis: Dict[str, Any], circuit: int) -> None:
        """Compare a finished run with the checks that use the same analysis."""
        p, changed = self.project, False
        for check in p.bench["checks"]:
            if self._analysis(check.get("analysis")) == benchmod.normalize({"analysis": dict(analysis)})["analysis"]:
                self._rows[_key(check)] = dict(judge(p, result, check), circuit=circuit)
                changed = True
        if changed:
            self.emit("checks", {})

    def start_checks(self) -> Job:
        """Run all checks of the bench."""
        def work(job: Job) -> List[Dict[str, Any]]:
            circuit = self.circuit
            with self.project.lock:
                checks = list(self.project.bench["checks"])
            rows = run_checks(self.sim, self.project, cancel=job.cancel)
            for check, row in zip(checks, rows):
                self._rows[_key(check)] = dict(row, circuit=circuit)
            self.emit("checks", {})
            return rows

        return self.start("checks", "Checks", work)

    def check_rows(self) -> List[Dict[str, Any]]:
        """Return the last result of each check. status is new when a check did not run yet, and stale tells that the bench changed after it."""
        out = []
        for check in self.project.bench["checks"]:
            row = self._rows.get(_key(check))
            out.append(dict(row, stale=row["circuit"] != self.circuit) if row else dict(empty_row(self.project, check), status="new", stale=False))
        return out

    # ---- faults --------------------------------------------------------------------------------------------------------------

    def start_find(self, seconds: float = 60.0) -> Job:
        """Look for a single fault that explains the readings."""
        if self._finder is None:
            self._finder = FaultFinder(self.sim, self.project)
        finder = self._finder
        return self.start("find", "Fault finder", lambda job: finder.search(job.cancel, job.progress, seconds))

    def _heat_mark(self) -> Any:
        """Return all that the heat of the board depends on."""
        p = self.project
        return self.circuit, copy.deepcopy(p.bench["heat"]), copy.deepcopy(p.bench["analysis"]), kicad.fingerprint([p.board_path]) if p.board_path.exists() else ""

    def start_heat(self) -> Job:
        """Work out the temperature of the parts for the analysis of the bench."""
        with self.project.lock:
            mark = self._heat_mark()

        def work(job: Job) -> Dict[str, Any]:
            def tell(text: str, share: float) -> None:
                job.text = text
                job.progress(share, 1.0)

            found = work_out(self.sim, self.project, tell, job.cancel).answer()
            with self.project.lock:
                if job.cancel.is_set() or mark[0] != self.circuit:
                    raise Cancelled("a newer bench is in use")
                self._heat = found, mark
            job.text = ""
            return {k: found[k] for k in ("state", "notes", "unknown", "blind", "runs")}

        return self.start("heat", "Temperature", work)

    @staticmethod
    def network(text: str) -> List[List[float]]:
        """Read a thermal network: pairs of K/W and seconds, or a PLECS XML file."""
        found = plecs(text) if text.lstrip("\ufeff \t\r\n").startswith("<") else foster_text(text)
        return [[r, tau] for r, tau in zip(found.r, found.tau)]

    def heat(self) -> Dict[str, Any]:
        """Return the last heat study. stale: the bench or the board changed after it."""
        with self.project.lock:
            if self._heat is None:
                return {"ready": False}
            found, mark = self._heat
            return dict(found, ready=True, stale=mark != self._heat_mark())

    def bring_up(self) -> List[Dict[str, Any]]:
        """Return the voltages to expect, in the order for a first power-up."""
        with self.project.lock:
            if self.point is None:
                raise EngineError("The list needs an operating point. %s" % self.op.get("error", ""))
            return bring_up(self.project, self.point)

    # ---- traces --------------------------------------------------------------------------------------------------------------

    def _wave(self, run: RunSet, i: int, text: str) -> Wave:
        key = (run.id, i, text)
        with self._lock:
            if key in self._waves:
                self._waves.move_to_end(key)
                return self._waves[key]
        result = run.steps[i].result
        if result is None:
            raise ExprError(run.steps[i].error or "this step has no traces")
        wave = result.trace(text)
        with self._lock:
            if run.id in self.runs:
                self._waves[key] = wave
                size = sum(len(w) for w in self._waves.values())
                while size > KEEP_POINTS and len(self._waves) > 1:
                    size -= len(self._waves.popitem(last=False)[1])
        return wave

    def waves(self, run_id: int, text: str) -> Tuple[RunSet, List[Tuple[str, Optional[Wave], str]]]:
        """Return (label, trace, error) for each step of a run. A sweep of operating points gives one trace over the swept value."""
        run = self._run(run_id)
        parse(text)
        rows: List[Tuple[str, Optional[Wave], str]] = []
        first: Optional[ExprError] = None
        for i, step in enumerate(run.steps):
            try:
                rows.append((run.label(i), self._wave(run, i, text), step.error))
            except ExprError as exc:
                first = first or exc
                rows.append((run.label(i), None, str(exc)))
        if run.path and run.analysis["type"] == "op":
            good = [(s.changes[run.path], w.y[0]) for s, (_, w, _) in zip(run.steps, rows) if w is not None]
            bad = next((e for _, w, e in rows if w is None), "")
            rows = [("", Wave([g[0] for g in good], [g[1] for g in good], run.path) if good else None, bad)]
        if rows and all(w is None for _, w, _ in rows):
            raise first or ExprError(rows[0][2])
        return run, rows

    def trace(self, run_id: int, text: str, low: Optional[float] = None, high: Optional[float] = None, count: int = 1200) -> Dict[str, Any]:
        """Return a trace for a plot that is count pixels wide."""
        run, rows = self.waves(run_id, text)
        ac = run.analysis["type"] == "ac"
        count = max(50, min(count, 4000, max(150, 80000 // max(len(rows), 1))))
        out: Dict[str, Any] = {"run": run_id, "expr": text, "axis": "", "unit": unit_of(text, ac), "log": ac or run.log_axis and run.analysis["type"] == "op", "steps": []}
        for label, wave, error in rows:
            entry: Dict[str, Any] = {"label": label, "error": error, "x": [], "y": []}
            out["steps"].append(entry)
            if wave is None:
                continue
            out["axis"] = wave.axis
            if wave.is_complex:
                size = [abs(v) for v in wave.y]
                entry["x"], entry["y"] = decimate(wave.x, [20 * math.log10(v) if v > 0 else -400.0 for v in size], low, high, count)
                entry["px"], entry["phase"] = decimate(wave.x, unwrap_degrees(wave.y), low, high, count)
                out["complex"] = True
            else:
                entry["x"], entry["y"] = decimate(wave.x, wave.y, low, high, count)
        return out

    def measure(self, run_id: int, text: str, low: Optional[float] = None, high: Optional[float] = None) -> Dict[str, Any]:
        """Return the usual measurements of a trace, for each step of the run. low and high limit the part of the axis that counts."""
        run, rows = self.waves(run_id, text)
        ac = run.analysis["type"] == "ac"
        names = ("max", "min", "xmax", "bw", "unity", "pm") if ac else ("max", "min", "pp", "avg", "rms", "freq", "duty", "rise", "fall", "overshoot", "settle")
        out: Dict[str, Any] = {"run": run_id, "expr": text, "names": list(names), "units": {n: unit_of("%s(%s)" % (n, text), ac) for n in names}, "rows": []}
        for label, wave, error in rows:
            found: Dict[str, Optional[float]] = {}
            if wave is not None and len(wave) > 1:
                part = _window(wave, low, high) if low is not None or high is not None else wave
                for n in names:
                    try:
                        value = FUNCTIONS[n][2](part)
                        found[n] = float(abs(value) if isinstance(value, complex) else value)  # type: ignore[arg-type]
                    except (ExprError, ValueError, ZeroDivisionError, OverflowError, IndexError, TypeError):
                        found[n] = None
            out["rows"].append({"label": label, "error": error, "values": found})
        return out

    def at(self, run_id: int, texts: Sequence[str], places: Sequence[float]) -> List[Dict[str, Any]]:
        """Return each trace at some places of the axis, for each step of the run. An AC trace gives dB, and the phase in degrees."""
        def read(wave: Wave, name: str = "") -> List[Optional[float]]:
            part = FUNCTIONS[name][2](wave) if name else wave
            row: List[Optional[float]] = []
            for x in places:
                try:
                    row.append(FUNCTIONS["at"][2](part, x))  # type: ignore[arg-type]
                except ExprError:
                    row.append(None)
            return row

        out = []
        for text in texts:
            steps: List[Dict[str, Any]] = []
            for label, wave, error in self.waves(run_id, text)[1]:
                if wave is None:
                    steps.append({"label": label, "error": error, "y": [None] * len(places)})
                elif wave.is_complex:
                    steps.append({"label": label, "error": error, "y": read(wave, "db"), "phase": read(wave, "phase")})
                else:
                    steps.append({"label": label, "error": error, "y": read(wave)})
            out.append({"expr": text, "steps": steps})
        return out

    def values(self, run_id: int, texts: Sequence[str]) -> List[Dict[str, Any]]:
        """Return expressions with one number as the result, for each step of the run."""
        run = self._run(run_id)
        out = []
        for text in texts:
            row: Dict[str, Any] = {"expr": text, "unit": unit_of(text, run.analysis["type"] == "ac"), "values": [], "error": ""}
            for step in run.steps:
                try:
                    if step.result is None:
                        raise ExprError(step.error or "this step has no traces")
                    value = step.result.value(text)
                    if isinstance(value, Wave):
                        if len(value) != 1:
                            raise ExprError("The expression gives a trace. Use max(), min(), avg(), at() or last() to get one number.")
                        value = value.y[0]
                    row["values"].append(float(abs(value) if isinstance(value, complex) else value))
                except ExprError as exc:
                    row["values"].append(None)
                    row["error"] = str(exc)
            out.append(row)
        return out

    def csv(self, run_id: int, texts: Sequence[str]) -> str:
        """Return the traces as a CSV table with all points. Steps with their own axis get their own columns."""
        columns: List[Tuple[str, Sequence[Any]]] = []
        for text in texts:
            run, rows = self.waves(run_id, text)
            for label, wave, _ in rows:
                if wave is None:
                    continue
                name = "%s [%s]" % (text, label) if label else text
                if not columns or not any(c[1] is wave.x for c in columns):
                    columns.append(("%s [%s]" % (wave.axis, label) if label else wave.axis, wave.x))
                if wave.is_complex:
                    columns += [("db(%s)" % name, [20 * math.log10(abs(v)) if v else -400.0 for v in wave.y]), ("phase(%s)" % name, unwrap_degrees(wave.y))]
                else:
                    columns.append((name, wave.y))
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow([c[0] for c in columns])
        for i in range(max((len(c[1]) for c in columns), default=0)):
            writer.writerow(["%.9g" % c[1][i] if i < len(c[1]) else "" for c in columns])
        return out.getvalue()

    # ---- what the page shows -------------------------------------------------------------------------------------------------

    def state(self) -> Dict[str, Any]:
        """Return the design, the bench and the models."""
        p = self.project
        with p.lock:
            d = p.design
            return {
                "rev": self.rev, "circuit": self.circuit, "name": p.name, "file": str(p.root), "folder": str(p.folder), "bench_file": p.bench_path.name,
                "kicad": p.info.version, "ltspice": str(LTSPICE.folder) if LTSPICE.folder else None, "link": self.link.view() if self.link else {"status": "off", "text": ""},
                "pages": [{"index": i, "name": g.name, "path": g.path, "number": g.number, "file": Path(g.file).name, "parts": len({s.ref for s in g.symbols if not s.power})}
                          for i, g in enumerate(p.schematic.pages)],
                "board": p.board_path.exists(), "ground": d.ground, "grounds": d.grounds(), "bench": p.bench, "new": p.bench_is_new, "vars": _safe_values(p.bench),
                "tunables": self._tunables(), "parts": [self._part(ref) for ref in d.components], "unpowered": benchmod.unpowered(d, p.models, p.bench),
                "suggested": len(benchmod.suggest_sources(d, p.models, p.bench)), "notes": p.notes, "messages": self.messages[-20:], "undo": len(self._undo), "redo": len(self._redo),
                "runs": [r.view() for r in self.runs.values()], "jobs": [j.view() for j in self.jobs.values() if j.status == "running"], "checks": self.check_rows(),
            }

    def _part(self, ref: str) -> Dict[str, Any]:
        p = self.project
        c, m = p.design.components[ref], p.models[ref]
        entry = p.settings_of(p.bench, ref)
        given = entry.get("params") or {}
        return {
            "ref": ref, "value": c.value, "part": c.part, "lib": c.lib, "description": c.description, "footprint": c.footprint, "sheet": c.sheet, "kind": m.kind, "element": m.element, "origin": m.origin,
            "title": m.title, "notes": m.notes, "issue": m.issue, "states": m.states, "state": m.state, "open": m.is_open, "limits": m.limits, "mapping": m.mapping,
            "two_pin": m.two_pin, "first": str(m.pins[0]) if m.pins else next(iter(c.pins), ""), "entry": entry, "rule": len(entry) > len(p.bench["parts"].get(ref, {})),
            "pins": [{"num": n, "name": q.name, "type": q.type, "net": q.net} for n, q in c.pins.items()],
            "params": [{"name": k, "path": "%s.%s" % (ref, k), "raw": given.get(k, v.value), "value": v.value, "unit": v.unit, "low": v.low, "high": v.high, "log": v.log, "label": v.label, "set": k in given}
                       for k, v in m.params.items()],
        }

    def _tunables(self) -> List[Dict[str, Any]]:
        """Return the sources, loads, variables and the temperature as values for sliders. The parts have their own list."""
        bench = self.project.bench
        known = _safe_values(bench)
        out = [_slider("temperature", "Temperature", bench["temperature"], "degC", known, -40.0, 125.0, False)]
        for v in bench["vars"]:
            x = known.get(v["name"], 0.0)
            log = bool(v.get("log", x > 0))
            out.append(_slider(v["name"], v.get("label") or v["name"], v.get("value", 0.0), v.get("unit", ""), known, v.get("low"), v.get("high"), log))
        for group, kinds in (("sources", benchmod.SOURCES), ("loads", benchmod.LOADS)):
            for item in bench[group]:
                for key in kinds[item["type"]]:
                    unit = _UNITS.get(key)
                    if unit is None or item["type"] == "generator" and key not in _SHAPE_KEYS.get(item.get("shape", "sine"), ()):
                        continue
                    x = _safe(item.get(key), known)
                    if key in ("volts", "amplitude", "offset"):
                        low, high, log = (0.0, 1.5 * x if x > 0 else 5.0, False) if key != "offset" else (-5.0, 5.0, False)
                    elif key == "phase":
                        low, high, log = -180.0, 180.0, False
                    elif key == "duty":
                        low, high, log = 0.01, 0.99, False
                    else:
                        low, high, log = None, None, True
                    out.append(_slider("%s.%s" % (item["id"], key), "%s %s" % (item["id"], key), item.get(key), unit, known, low, high, log))
        return out

    def sheet_svg(self, index: int) -> Path:
        """Return the picture of a sheet."""
        p = self.project
        pages = p.schematic.pages
        if not 0 <= index < len(pages):
            raise LookupError("no sheet has the number %d" % index)
        found = page_svg(p.exports.svg_dir(), pages[index])
        if found is None:
            raise LookupError("KiCad made no picture of the sheet %s." % pages[index].name)
        return found

    def sheet(self, index: int) -> Dict[str, Any]:
        """Return the click targets of a sheet in mm."""
        p = self.project
        with p.lock:
            view = _view_box(self.sheet_svg(index))
            page = p.schematic.pages[index]
            nets = page.group_nets
            net = lambda g: nets[g] if 0 <= g < len(nets) else None
            return {
                "index": index, "name": page.name, "path": page.path, "view": view,
                "symbols": [{"ref": s.ref, "unit": s.unit, "box": s.box, "value": s.value, "power": s.power, "dnp": s.dnp} for s in page.symbols],
                "pins": [{"ref": q.ref, "num": q.number, "name": q.name, "x": q.x, "y": q.y, "net": q.net, "hidden": q.hidden} for q in page.pins],
                "wires": [[w.x1, w.y1, w.x2, w.y2, net(w.group)] for w in page.wires],
                "labels": [{"kind": l.kind, "text": l.text, "x": l.x, "y": l.y, "net": net(l.group)} for l in page.labels],
                "junctions": page.junctions,
                "texts": _text_boxes(self.sheet_svg(index)),
            }

    def board(self) -> bytes:
        """Return the PCB geometry as JSON text."""
        p = self.project
        with p.lock:
            found = p.board()
            if found is None:
                raise LookupError("The project has no PCB file.")
            mark = kicad.fingerprint([p.board_path])
            if self._board_text[0] != mark:
                self._board_text = (mark, to_json(found.geometry()))
            return self._board_text[1]

    def explain(self, text: str) -> Dict[str, Any]:
        """Return the unit of a measurement, the parts that have an effect on it, and those that are not verified models."""
        p = self.project
        parse(text)
        with p.lock:
            refs = sorted(influences_of(p, text))
            return {"expr": text, "unit": unit_of(text, p.bench["analysis"]["type"] == "ac"), "refs": refs, "assumes": assumptions(p, refs)}

    # ---- model files ---------------------------------------------------------------------------------------------------------

    def search_models(self, text: str, limit: int = 60) -> List[Dict[str, Any]]:
        """Search the LTspice library of the user."""
        if LTSPICE.folder is None:
            raise LookupError("LTspice was not found on this computer. Install LTspice, or set KISPICE_LTSPICE to its lib folder.")
        return [dict(e._asdict(), file=Path(e.file).name, symbol=bool(e.symbol), problem=LTSPICE.problem(e)) for e in LTSPICE.search(text, limit)]

    def model_files(self, ref: str = "") -> List[Dict[str, Any]]:
        """Return the model files in the KiSpice folder of the project. With a part, the chips whose pins fit it are marked."""
        folder, comp = self.project.folder / UPLOADS, self.project.design.components.get(ref)
        return [_models_of(f, comp) for f in sorted(folder.glob("*")) if f.suffix.lower() in MODEL_ENDINGS] if folder.is_dir() else []

    def upload(self, name: str, data: bytes) -> Dict[str, Any]:
        """Save a model file or a table in the KiSpice folder of the project."""
        clean = re.sub(r"[^\w.+-]+", "_", name.replace("\\", "/").rpartition("/")[2]).strip("._")
        suffix = Path(clean).suffix.lower()
        if suffix not in MODEL_FILES + TABLE_FILES:
            raise ValueError("KiSpice reads the files %s." % " ".join(MODEL_FILES + TABLE_FILES))
        folder = self.project.folder / UPLOADS
        folder.mkdir(exist_ok=True)
        target, n = folder / clean, 1
        while True:
            if target.is_symlink():
                n += 1
                target = folder / ("%s-%d%s" % (Path(clean).stem, n, Path(clean).suffix))
                continue
            try:
                with open(str(target), "xb") as f:
                    f.write(data)
                break
            except FileExistsError:
                try:
                    if not target.is_symlink() and target.is_file() and target.stat().st_size == len(data) and target.read_bytes() == data:
                        break
                except OSError:
                    pass
                n += 1
                target = folder / ("%s-%d%s" % (Path(clean).stem, n, Path(clean).suffix))
        return _models_of(target)

    # ---- schematic -----------------------------------------------------------------------------------------------------------

    def make_symbol(self, name: str, file: str = "", ref: str = "") -> Dict[str, Any]:
        """Put a model into the project as a KiCad symbol with simulation fields. ref is the reference of a part that the symbol is for."""
        from .ltspice.symgen import add_part

        return add_part(self.project.folder, LTSPICE, name, file, ref=ref)

    def write_back(self, refs: Sequence[str]) -> Dict[str, Any]:
        """Write bench values into the schematic. The bench then uses the schematic value again."""
        p = self.project
        with p.lock:
            done = writeback.apply(p, refs)
            bench = copy.deepcopy(p.bench)
            for change in done["changes"]:
                benchmod.reset_value(bench, change["ref"], p.models)
            self._undo, self._redo = [], []
            self._design_changed(bench)
        return done

    def _design_changed(self, bench: Optional[Dict[str, Any]] = None) -> None:
        p = self.project
        with p.lock:
            old = p.bench
            p.reload()
            p.apply_bench()
            self._apply(bench or p.bench, save=bench is not None or p.bench is not old and not p.bench_is_new)
            self.circuit = self.rev
        self.emit("design", {"rev": self.rev})
        self.refresh()

    # ---- files that change outside KiSpice -----------------------------------------------------------------------------------

    def _watch(self) -> None:
        while not self._closed.wait(1.0):
            try:
                self.check_files()
            except Exception as exc:
                traceback.print_exc()
                self.note("error", "KiSpice cannot read a changed file: %s" % exc)
                self._closed.wait(5.0)

    def _settled(self, name: str, mark: str) -> bool:
        """Return True when a changed file is the same for two looks, so that no program still writes it."""
        same = self._pending.get(name) == mark
        self._pending[name] = mark
        return same

    def check_files(self) -> None:
        """Read the schematic, the files of its models, the PCB or the bench again when another program changed it."""
        p = self.project
        drawn, others = p.changed(), p.changed_files()
        if drawn or others:
            mark = p.mark() + kicad.fingerprint(others)
            if mark != self._bad and self._settled("schematic", mark):
                names = [f.name for f in others]
                what = "The schematic" if drawn else "The file %s" % names[0] if len(names) == 1 else "The files %s%s" % (", ".join(names[:3]), "" if len(names) < 4 else " and %d more" % (len(names) - 3))
                try:
                    self._design_changed()
                    self._bad = ""
                    self.note("info", "%s changed. KiSpice read the circuit again." % what)
                except USER_ERRORS as exc:
                    self._bad = mark
                    self.note("error", "%s changed, and KiSpice cannot read the circuit: %s" % (what, _text(exc)))
        mark = kicad.fingerprint([p.board_path])
        if mark != self._board_mark and self._settled("board", mark):
            self._board_mark = mark
            self.emit("board", {})
        with p.lock:
            mark = kicad.fingerprint([p.bench_path])
            if mark != self._bench_mark and self._settled("bench", mark):
                self._bench_mark = mark
                if p.bench_path.exists():
                    try:
                        self._apply(benchmod.load(p.bench_path), save=False)
                        self.note("info", "The bench file changed. KiSpice read it again.")
                    except USER_ERRORS as exc:
                        self.note("error", "KiSpice cannot read the changed bench file: %s" % _text(exc))


# ---- helpers ---------------------------------------------------------------------------------------------------------------------

_UNITS = {"volts": "V", "limit": "A", "rout": "ohm", "ramp": "s", "offset": "V", "amplitude": "V", "frequency": "Hz", "phase": "deg", "duty": "", "edge": "s", "delay": "s",
          "ohms": "ohm", "amps": "A", "low": "A", "high": "A", "width": "s", "period": "s"}
_SHAPE_KEYS = {"dc": ("offset", "rout"), "sine": ("offset", "amplitude", "frequency", "phase", "delay", "rout"), "square": ("offset", "amplitude", "frequency", "duty", "edge", "delay", "rout"),
               "triangle": ("offset", "amplitude", "frequency", "duty", "delay", "rout"), "pwl": ("rout",), "csv": ("rout",)}


def _safe(value: Any, known: Dict[str, float]) -> float:
    try:
        return number(value if value not in (None, "") else 0.0, known)
    except ExprError:
        return 0.0


def _safe_values(bench: Dict[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for item in bench["vars"]:
        out[item["name"]] = _safe(item.get("value", 0.0), out)
    return out


def _slider(path: str, label: str, raw: Any, unit: str, known: Dict[str, float], low: Any, high: Any, log: bool) -> Dict[str, Any]:
    """Return one value for a slider. A log slider goes from a tenth to ten times the value."""
    x = _safe(raw, known)
    if log and x > 0:
        low = _safe(low, known) if low not in (None, "") else x / 10
        high = _safe(high, known) if high not in (None, "") else x * 10
    else:
        log = False
        low = _safe(low, known) if low not in (None, "") else min(0.0, 2 * x)
        high = _safe(high, known) if high not in (None, "") else max(0.0, 2 * x) or 1.0
    return {"path": path, "label": label, "raw": raw, "value": x, "unit": unit, "low": low, "high": high, "log": log and low > 0}


def _key(check: Dict[str, Any]) -> str:
    return json.dumps(check, sort_keys=True)


def _models_of(file: Path, comp: Optional[Component] = None) -> Dict[str, Any]:
    """Return a file of the KiSpice folder with its models. error is the reason when KiSpice cannot read the file."""
    row: Dict[str, Any] = {"path": "%s/%s" % (UPLOADS, file.name), "models": [], "error": ""}
    if file.suffix.lower() in MODEL_ENDINGS:
        try:
            row["models"] = list_models(file, comp)
        except (LookupError, OSError, ValueError, ArithmeticError, RecursionError) as exc:
            row["error"] = _text(exc)
    return row


def _text(exc: BaseException) -> str:
    """Return the text of an exception. The text of a KeyError has no quotes then."""
    return str(exc.args[0]) if isinstance(exc, KeyError) and exc.args else str(exc) or type(exc).__name__


def _remove_old(base: Path) -> None:
    """Delete the results of sessions that ended without a clean-up more than two days ago."""
    for old in base.glob("session-*"):
        try:
            if time.time() - old.stat().st_mtime > 2 * 86400:
                shutil.rmtree(str(old), ignore_errors=True)
        except OSError:
            continue


def _view_box(svg: Path) -> List[float]:
    """Return x, y, width and height of an SVG in mm."""
    with open(str(svg), "r", encoding="utf-8", errors="replace") as f:
        head = f.read(3000)
    found = re.search(r'viewBox="([-\d.eE]+)[ ,]+([-\d.eE]+)[ ,]+([-\d.eE]+)[ ,]+([-\d.eE]+)"', head)
    return [float(v) for v in found.groups()] if found else [0.0, 0.0, 297.0, 210.0]


_TEXT = re.compile(r'(?:<g transform="rotate\(([-\d.]+) ([-\d.]+) ([-\d.]+)\)">\s*)?<text x="([-\d.]+)" y="([-\d.]+)"\s+textLength="([-\d.]+)" font-size="([-\d.]+)"[^>]*?text-anchor="(\w+)"[^>]*>([^<]*)')


def _text_boxes(svg: Path) -> List[List[Any]]:
    """Return [x1, y1, x2, y2, text] in mm for all texts of a sheet. KiCad writes each text as strokes and also as an invisible text element."""
    out = []
    for m in _TEXT.finditer(Path(svg).read_text(encoding="utf-8", errors="replace")):
        x, y, length, size = (float(v) for v in m.group(4, 5, 6, 7))
        left = x - {"middle": 0.5, "end": 1.0}.get(m.group(8), 0.0) * length
        corners = [(left, y - 0.75 * size), (left + length, y + 0.15 * size)]
        if m.group(1):
            angle, cx, cy = (float(v) for v in m.group(1, 2, 3))
            c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
            corners = [(cx + (a - cx) * c - (b - cy) * s, cy + (a - cx) * s + (b - cy) * c) for a, b in corners]
        (x1, y1), (x2, y2) = corners
        out.append([*(round(v, 2) for v in (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))), unescape(m.group(9))])
    return out


def decimate(x: Sequence[float], y: Sequence[Any], low: Optional[float], high: Optional[float], count: int) -> Tuple[List[float], List[Optional[float]]]:
    """Return the points between low and high that a plot of count pixels shows.

    Each pixel column keeps its first, lowest, highest and last point, so a short pulse stays visible.
    """
    if len(x) > 1 and x[-1] < x[0]:
        x, y = list(reversed(x)), list(reversed(y))
    a = 0 if low is None else max(0, bisect_left(x, low) - 1)
    b = len(x) if high is None else min(len(x), bisect_right(x, high) + 1)
    if b - a <= 4 * count:
        keep: Sequence[int] = range(a, b)
    else:
        picked: List[int] = []
        start, end = x[a], x[b - 1]
        width = (end - start) / count or 1.0
        i = a
        for column in range(count):
            stop = b if column == count - 1 else max(i, bisect_left(x, start + (column + 1) * width, i, b))
            if stop > i:
                part = y[i:stop]
                least, most = min(part), max(part)
                picked += sorted({i, i + _index(part, least), i + _index(part, most), stop - 1})
            i = stop
        keep = picked
    return [float("%.10g" % x[i]) for i in keep], [float("%.6g" % y[i]) if math.isfinite(y[i]) else None for i in keep]


def _index(part: Sequence[Any], value: Any) -> int:
    try:
        return part.index(value)
    except ValueError:
        return 0


def to_json(data: Any) -> bytes:
    """Return JSON text. Numbers that JSON does not know (NaN, infinity) become null."""
    try:
        return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_plain).encode("utf-8")
    except ValueError:
        return json.dumps(_finite(data), ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_plain).encode("utf-8")


def _plain(x: Any) -> Any:
    if isinstance(x, (set, frozenset)):
        return sorted(x)
    if isinstance(x, complex):
        return [x.real, x.imag]
    return str(x)


def _finite(x: Any) -> Any:
    if isinstance(x, float):
        return x if math.isfinite(x) else None
    if isinstance(x, dict):
        return {k: _finite(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_finite(v) for v in x]
    return x
