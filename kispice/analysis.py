"""Run an analysis and read voltages, currents and powers with KiCad names."""

from __future__ import annotations

import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import bench as benchmod
from .checks import blockers
from .deck import Deck, describe
from .design import Design
from .engine import Cancelled, EngineError, Pool, Run, Worker
from .expr import Env, ExprError, Value, Wave, evaluate, parse, signals
from .model import Model
from .project import Project

# Name, options and settings of the start-up run that ngspice uses when all other methods fail (optran: step, stop time and ramp).
_START, _MORE = "optran 1 1 1 100n 10u 0", "itl1=1000 itl2=500 itl4=200 "
LADDER = (
    ("", "", _START),
    ("more iterations", _MORE + "rshunt=1e12", _START),
    ("a larger gmin and tolerance", "method=gear itl1=2000 itl2=1000 itl4=500 gmin=1e-10 reltol=5e-3 abstol=1e-9 vntol=1e-5 rshunt=1e12 cshunt=1e-12", "optran 1 1 1 2u 20m 0"),
)
# The LTspice models that need the second step of a transient give the right result there. A capacitor on each node inside the models lets more
# circuits run, but a model can then be wrong by 10 % or more. Gear integration damps a resonance too much, so it comes late.
TRAN_LADDER = (
    ("", "", _START),
    ("more iterations and looser time steps", _MORE + "trtol=7", _START),
    ("0.1 pF on each node inside the models", _MORE + "rshunt=1e12 cshunt=1e-13", _START),
    ("Gear integration and 1 pF on each node inside the models", _MORE + "method=gear rshunt=1e12 cshunt=1e-12", _START),
    LADDER[-1],
)
OP_TIMEOUT = 20.0


class NotMeasured(ExprError):
    """The run did not save this current. A new run saves it when it is a probe of the bench."""


class Result(Env):
    """The result of one run. It knows the KiCad names."""

    def __init__(self, design: Design, models: Dict[str, Model], deck: Deck, run: Run, values: Dict[str, float], plot: int = 0):
        super().__init__(values)
        self.design, self.models, self.deck, self.run = design, models, deck, run
        self.plot = run.plots[plot] if run.plots else None
        self.attempt = ""
        self.kind = deck.commands[0].split()[0]
        self._axis: Optional[Tuple[str, List[float]]] = None

    @property
    def ok(self) -> bool:
        return self.run.ok

    def axis(self) -> Tuple[str, List[float]]:
        """Return the name and the values of the x axis."""
        if self._axis is None:
            if self.plot is None:
                raise ExprError("the run has no result")
            for name, label in (("time", "time"), ("frequency", "frequency"), ("v-sweep", "sweep"), ("i-sweep", "sweep"), ("temp-sweep", "sweep"), ("res-sweep", "sweep")):
                if name in self.plot:
                    data = self.plot.read(name)
                    self._axis = (label, [v.real for v in data] if data and isinstance(data[0], complex) else list(data))
                    break
            else:
                self._axis = ("point", [0.0])
        return self._axis

    def _vector(self, name: str) -> Value:
        assert self.plot is not None
        if name not in self.plot:
            raise ExprError("the run has no vector %s" % name)
        data = self.plot.read(name)
        if self.kind == "op":
            return data[0].real if isinstance(data[0], complex) else data[0]
        label, x = self.axis()
        return Wave(x, data, label)

    # ---- names ---------------------------------------------------------------------------------------------------------------

    def node_voltage(self, net: str) -> Value:
        """Return the voltage of a net."""
        node = self.deck.nodes[net]
        return 0.0 if node == "0" else self._vector(node)

    def _voltage(self, name: str) -> Value:
        if name in self.deck.nodes:
            return self.node_voltage(name)
        pin = self.design.find_pin(name)
        if pin is not None:
            if pin.net:
                return self.node_voltage(pin.net)
            if pin.id in self.deck.loose:
                return self._vector(self.deck.loose[pin.id])
            raise ExprError("%s is not connected" % name)
        comp = self.design.components.get(name)
        if comp is not None:
            ends = self.models[name].pins or tuple(comp.pins)[:2]
            if len(ends) == 2:
                return _subtract(self._voltage("%s.%s" % (name, ends[0])), self._voltage("%s.%s" % (name, ends[1])))
            raise ExprError("%s has more than two pins. Give the pin, for example V(%s.1)" % (name, name))
        try:
            return self.node_voltage(self.design.resolve_net(name))
        except KeyError as exc:
            raise ExprError(exc.args[0]) from exc

    def _current(self, name: str) -> Value:
        if name in self.deck.supplies:
            return self._vector(self.deck.supplies[name][0])
        found_pin = self.design.find_pin(name)
        pin = self.deck.first.get(name) or (found_pin.id if found_pin else None)
        if pin is None:
            if name in self.design.components:
                model = self.models[name]
                raise ExprError("%s has no model, so it has no current" % name if model.write is None else "%s has more than two pins. Give the pin, for example I(%s.1)" % (name, name))
            raise ExprError("no part or pin %r" % name)
        found = self.deck.currents.get(pin)
        if found is None:
            raise NotMeasured("the current of %s was not measured in this run" % name)
        value = self._vector(found[0])
        return value if found[1] > 0 else _negate(value)

    def _power(self, name: str) -> Value:
        """Return the power that a part takes, or that a bench supply gives."""
        if name in self.deck.supplies:
            vector, plus, minus = self.deck.supplies[name]
            return _multiply(_subtract(self.node_voltage(plus), self.node_voltage(minus)), self._vector(vector))
        comp = self.design.components.get(name)
        if comp is None:
            raise ExprError("no part %r" % name)
        pins = [p.id for p in comp.pins.values() if p.id in self.deck.currents]
        if not pins:
            if self.models[name].write is None:
                raise ExprError("%s has no model, so it has no power" % name)
            raise NotMeasured("the currents of %s were not measured in this run" % name)
        total: Value = 0.0
        for pin in pins:
            total = _add(total, _multiply(self._voltage(pin), self._current(pin)))
        return total

    def signal(self, kind: str, names: Tuple[str, ...]) -> Value:
        if kind == "V":
            return self._voltage(names[0]) if len(names) == 1 else _subtract(self._voltage(names[0]), self._voltage(names[1]))
        if len(names) != 1:
            raise ExprError("%s() takes one name" % kind)
        if kind == "P" and self.kind == "ac":
            raise ExprError("P() has no meaning in an AC analysis")
        return self._current(names[0]) if kind == "I" else self._power(names[0])

    def variable(self, name: str) -> Value:
        low = name.lower()
        if low in ("time", "freq", "frequency", "sweep") and self.kind != "op":
            label, x = self.axis()
            if label == low or label == "frequency" and low == "freq":
                return Wave(x, x, label)
        return super().variable(name)

    def value(self, text: str) -> Value:
        """Calculate an expression."""
        return evaluate(text, self)

    def trace(self, text: str) -> Wave:
        """Return an expression as a trace."""
        v = self.value(text)
        if isinstance(v, Wave):
            return v
        label, x = self.axis()
        return Wave(x, [v] * len(x), label)


def _pair(f: Callable[[Any, Any], Any], a: Value, b: Value) -> Value:
    from .expr import _map2

    return _map2(f, a, b)


def _add(a: Value, b: Value) -> Value:
    return _pair(lambda p, q: p + q, a, b)


def _subtract(a: Value, b: Value) -> Value:
    return _pair(lambda p, q: p - q, a, b)


def _multiply(a: Value, b: Value) -> Value:
    return _pair(lambda p, q: p * q, a, b)


def _negate(a: Value) -> Value:
    return Wave(a.x, [-v for v in a.y], a.axis) if isinstance(a, Wave) else -a


# ---- runs ------------------------------------------------------------------------------------------------------------------------

def sense_for(project: Project, expressions: Sequence[str], small: int = 150) -> Optional[Set[str]]:
    """Return the pins and parts whose currents the expressions need. None means all pins (small designs)."""
    pins = sum(len(project.design.components[r].pins) for r, m in project.models.items() if m.write is not None)
    if pins <= small:
        return None
    out: Set[str] = set()
    for text in expressions:
        try:
            for kind, names in signals(parse(text)):
                if kind in ("I", "P"):
                    out.update(names)
        except ExprError:
            continue
    for name in list(out):
        pin = project.design.find_pin(name)
        if pin is not None:
            out.add(pin.id)
    return out


class Simulator:
    """Runs decks of a project."""

    def __init__(self, pool: Optional[Pool] = None):
        self.pool = pool or Pool()

    def close(self) -> None:
        self.pool.close()

    def run(self, project: Project, analysis: Optional[Dict[str, Any]] = None, expressions: Sequence[str] = (), changes: Optional[Dict[str, Any]] = None,
            folder: Optional[Path] = None, timeout: float = 120.0, progress: Optional[Callable[[str], None]] = None,
            cancel: Optional[threading.Event] = None, ladder: bool = True) -> Result:
        """Run one analysis. When ngspice stops, try again with more robust settings."""
        worker = self.pool.take()
        try:
            return self.run_on(worker, project, analysis, expressions, changes, folder, timeout, progress, cancel, ladder)
        finally:
            self.pool.give(worker)

    def run_on(self, worker: Worker, project: Project, analysis: Optional[Dict[str, Any]] = None, expressions: Sequence[str] = (),
               changes: Optional[Dict[str, Any]] = None, folder: Optional[Path] = None, timeout: float = 120.0,
               progress: Optional[Callable[[str], None]] = None, cancel: Optional[threading.Event] = None, ladder: bool = True) -> Result:
        """Run one analysis on a given worker."""
        analysis = dict(analysis or project.bench["analysis"])
        with project.lock:
            bench = benchmod.with_values(project.bench, changes, project.models) if changes else project.bench
            models = project.choose_models(bench) if changes else project.models
            design, values = project.design, benchmod.values(bench)
            sense = sense_for(project, list(expressions) + list(bench["probes"])) if analysis["type"] != "op" else None
        best: Optional[Result] = None
        point = analysis["type"] == "op"
        steps = (TRAN_LADDER if analysis["type"] == "tran" else LADDER)[:None if ladder else 1]
        end = time.monotonic() + min(timeout, OP_TIMEOUT)
        trouble: Optional[EngineError] = None
        for i, (name, options, start) in enumerate(steps):
            deck = project.deck(analysis, sense, options=options, bench=bench, models=models)
            place = folder / ("try%d" % (i + 1)) if folder is not None else None  # a later try must not write over the data of the best one
            try:
                run = worker.run(deck.to_worker(), [start] + deck.commands, place, _share(end, len(steps) - i) if point else timeout, progress, cancel, project.folder)
            except EngineError as exc:
                if not point or isinstance(exc, Cancelled):
                    raise
                trouble = exc
                continue
            result = Result(design, models, deck, run, values)
            result.attempt = name
            if run.ok and analysis["type"] == "op" and not settled(result):
                run.ok, run.error = False, UNSETTLED
            if run.ok:
                if best is not None:
                    best.run.delete()
                if "cshunt" in options and not point:
                    deck.warnings.append("ngspice stopped with the normal settings. This result needs %s, so fast signals can be wrong." % name)
                return result
            if best is None or _length(result) >= _length(best):
                if best is not None:
                    best.run.delete()
                best = result
            else:
                run.delete()
        if best is None:
            raise trouble or EngineError("ngspice gave no result")
        return best


def _share(end: float, steps: int) -> float:
    """Return the time limit of a step: half of the time that is left, or all of it for the last step."""
    left = max(end - time.monotonic(), 0.5)
    return left if steps <= 1 else max(left / 2, 0.5)


UNSETTLED = "The circuit has no steady state, or it needs more time to settle. Use a transient analysis"


def settled(result: Result) -> bool:
    """Return False for a false operating point.

    When all methods fail, ngspice simulates the start-up for a short time and gives its last state. Capacitors that still charge show it.
    """
    if not any("Transient op" in line for line in result.run.log):
        return True
    top = max([abs(float(result._vector(s[0]))) for s in result.deck.supplies.values()] + [0.0])  # type: ignore[arg-type]
    for ref, m in result.models.items():
        found = result.deck.currents.get("%s.%s" % (ref, m.pins[0])) if m.kind == "C" and m.pins else None
        if found and abs(float(result._vector(found[0]))) > 1e-6 + 1e-3 * top:  # type: ignore[arg-type]
            return False
    return all(abs(float(result._vector(node))) < 1e6 for node in result.deck.nodes.values() if node != "0")  # type: ignore[arg-type]


def failure(text: str, project: Project, deck: Deck, run: Run) -> EngineError:
    """Return the error for a run that failed. It gives the errors of the bench, or else the parts that ngspice has trouble with."""
    messages = [m for m in run.messages() if not re.match(r"Warning: .* stepping failed", m) and not m.endswith("simulation(s) aborted")] or run.messages() or [run.error]
    out = EngineError(text, run.log)
    out.parts = deck.blame(messages)[:5]
    hint = blockers(project) or ("Look at %s." % ", ".join(out.parts) if out.parts else "")
    out.args = ("%s. %s ngspice says: %s" % (text, hint, "; ".join(messages[:3])) if hint else "%s: %s" % (text, "; ".join(messages[:3])),)
    return out


def _length(result: Result) -> int:
    try:
        return len(result.axis()[1])
    except (ExprError, AssertionError):
        return 0


class Point:
    """The operating point: voltage of each net, current of each pin and power of each part."""

    def __init__(self, result: Result, floating: Set[str]):
        self.result, self.floating = result, floating
        d, deck = result.design, result.deck
        self.voltages: Dict[str, Optional[float]] = {n: None if n in floating else _finite(result.node_voltage(n)) for n in d.nets}
        self.currents: Dict[str, Optional[float]] = {}
        for pin, (vector, sign) in deck.currents.items():
            self.currents[pin] = _finite(result._vector(vector)) * sign  # type: ignore[operator]
        self.powers: Dict[str, float] = {}
        for ref, comp in d.components.items():
            if any(p.id in self.currents for p in comp.pins.values()):
                self.powers[ref] = float(result._power(ref))  # type: ignore[arg-type]
        self.supplies: Dict[str, Dict[str, float]] = {}
        for name, (vector, plus, minus) in deck.supplies.items():
            volts = float(result.node_voltage(plus)) - float(result.node_voltage(minus))  # type: ignore[arg-type]
            amps = float(result._vector(vector))  # type: ignore[arg-type]
            self.supplies[name] = {"volts": volts, "amps": amps, "watts": volts * amps}


def _finite(v: Any) -> float:
    out = float(v)
    if not math.isfinite(out):
        raise EngineError("the operating point has a value that is not a number")
    return out


def operating_point(sim: Simulator, project: Project, changes: Optional[Dict[str, Any]] = None, worker: Optional[Worker] = None,
                    models: Optional[Dict[str, Model]] = None, lifted: Sequence[str] = (), bridges: Sequence[Tuple[str, str]] = (),
                    timeout: float = OP_TIMEOUT, cancel: Optional[threading.Event] = None) -> Point:
    """Calculate the operating point and find the floating nets.

    The second run puts 1 pA into each net. A net without a DC path then moves by about 1 V (1 pA times the 1 Tohm of rshunt).
    models, lifted pins and bridges between nets describe a board with faults.
    """
    own = worker or sim.pool.take()
    try:
        last: Optional[Run] = None
        trouble: Optional[EngineError] = None
        end = time.monotonic() + timeout
        with project.lock:
            bench = benchmod.with_values(project.bench, changes, project.models) if changes else project.bench
            models = models or (project.choose_models(bench) if changes else project.models)
            design, values = project.design, benchmod.values(bench)
        for i, (name, options, start) in enumerate(LADDER):
            deck = project.deck({"type": "op"}, None, options=options, bench=bench, models=models, float_test=True, lifted=lifted, bridges=bridges)
            try:
                run = own.run(deck.to_worker(), [start] + deck.commands, timeout=_share(end, len(LADDER) - i), cancel=cancel, cwd=project.folder)
            except EngineError as exc:
                if isinstance(exc, Cancelled):
                    raise
                trouble = exc
                continue
            first = Result(design, models, deck, run, values, 0) if run.ok else None
            if first is not None and not settled(first):
                run.ok, run.error = False, UNSETTLED
            if run.ok and first is not None:
                second = Result(design, models, deck, run, values, 1)
                first.attempt = name
                floating = {n for n in design.nets if n != design.ground and abs(float(second.node_voltage(n)) - float(first.node_voltage(n))) > 0.3}  # type: ignore[arg-type]
                point = Point(first, floating)
                run.close()
                return point
            if last is not None:
                last.close()
            last = run
        if last is None:
            raise trouble or EngineError("ngspice gave no result")
        last.close()
        raise failure("ngspice did not find an operating point", project, deck, last)
    finally:
        if worker is None:
            sim.pool.give(own)


def title(analysis: Dict[str, Any]) -> str:
    return describe(benchmod.normalize({"analysis": dict(analysis)})["analysis"])
