"""Run an analysis and read voltages, currents and powers with KiCad names."""

from __future__ import annotations

import math
import re
import threading
import time
from itertools import repeat
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from .. import bench as benchmod
from ..expr import Env, ExprError, Value, Wave, evaluate, parse, signals
from ..kicad.design import Design
from ..ngspice.deck import Builder, Deck, describe
from ..ngspice.engine import Cancelled, EngineError, Pool, Run, Worker
from ..ngspice.warm import Heat
from ..parts.model import Model
from ..project import Project
from .checks import blockers

# Name, options and settings of the start-up run that ngspice uses when all other methods fail (optran: step, stop time and ramp in seconds).
_START, _LONG, _MORE = "optran 1 1 1 1e-7 1e-5 0", "optran 1 1 1 2e-6 2e-2 0", "itl1=1000 itl2=500 itl4=200 "
# With gmin=1e-10 the last step does not find the operating point of some varistor models.
LADDER = (
    ("", "", _START),
    ("more iterations", _MORE + "rshunt=1e12", _LONG),
    ("a larger gmin and tolerance", "method=gear itl1=2000 itl2=1000 itl4=500 gmin=1e-9 reltol=5e-3 abstol=1e-9 vntol=1e-5 trtol=1 rshunt=1e12 cshunt=1e-12", _LONG),
)
# pivrel=0.1 let all of 108 variants of the example board run, the normal settings 94. It is not the first step, because the methods for the operating
# point then fail more often. Two LTspice models that stop at the first step give the right result with trtol=7. A capacitor on each node inside the
# models lets more circuits run, but a model can then be wrong by 10 % or more. Gear integration damps a resonance too much, so it comes late.
# With this list, 390 of 392 op-amps of LTspice run, 386 of them at the first step.
TRAN_LADDER = (
    ("", "", _START),
    ("a stricter pivot rule", "pivrel=0.1", _START),
    ("more iterations and looser time steps", _MORE + "trtol=70", _START),
    ("0.1 pF on each node inside the models", _MORE + "rshunt=1e12 cshunt=1e-13", _START),
    ("Gear integration and 1 pF on each node inside the models", _MORE + "method=gear rshunt=1e12 cshunt=1e-12", _START),
    LADDER[-1],
)
OP_TIMEOUT = 20.0
# The pivot rule of one more run when ngspice lost the digits of a net, see misfit(). A transient does not start with it, because more of them then stop.
OTHER_PIVOT = {"tran": "pivrel=0.002", "ac": "pivrel=0.1", "dc": "pivrel=0.1"}


class NotMeasured(ExprError):
    """The run did not save this current. A new run saves it when it is a probe of the bench."""


class Result(Env):
    """The result of one run. It knows the KiCad names."""

    def __init__(self, design: Design, models: Dict[str, Model], deck: Deck, run: Run, values: Dict[str, float], plot: int = 0):
        super().__init__(values)
        self.design, self.models, self.deck, self.run = design, models, deck, run
        self.plot = run.plots[plot] if run.plots else None
        self.attempt = ""
        self.gap = ("", 0.0)  # a net whose voltage can be wrong, and by how many volts, see misfit()
        self.lost: Set[str] = set()  # nets without a defined voltage at the operating point
        self.unsure: Set[str] = set()  # pins, parts and supplies without a defined current at the operating point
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
        sense = self.deck.sense
        if not pins and self.models[name].write is None:
            raise ExprError("%s has no model, so it has no power" % name)
        if not pins or sense is not None and name not in sense and not self.models[name].two_pin:  # the current of one pin gives no power
            raise NotMeasured("the currents of %s were not measured in this run" % name)
        total: Value = 0.0
        for pin in pins:
            total = _add(total, _multiply(self._voltage(pin), self._current(pin)))
        return total

    def signal(self, kind: str, names: Tuple[str, ...]) -> Value:
        self._refuse_lost(kind, names)
        if kind == "V":
            return self._voltage(names[0]) if len(names) == 1 else _subtract(self._voltage(names[0]), self._voltage(names[1]))
        if len(names) != 1:
            raise ExprError("%s() takes one name" % kind)
        if kind == "P" and self.kind == "ac":
            raise ExprError("P() has no meaning in an AC analysis")
        return self._current(names[0]) if kind == "I" else self._power(names[0])

    def _refuse_lost(self, kind: str, names: Tuple[str, ...]) -> None:
        """Raise an error for a signal without a defined value. A number would look like a result."""
        for name in names if self.lost else ():
            pin, comp = self.design.find_pin(name), self.design.components.get(name)
            if kind != "V":
                bad = (name if kind == "P" or name in self.deck.supplies else self.deck.first.get(name) or (pin.id if pin else name)) in self.unsure
            elif name in self.design.nets or not (pin or comp):
                try:
                    bad = self.design.resolve_net(name) in self.lost
                except KeyError:
                    continue  # _voltage() gives the message
            else:
                bad = any(p.net in self.lost for p in ([pin] if pin else comp.pins.values()))  # type: ignore[union-attr]
            if bad:
                raise ExprError("%s(%s) has no defined value, because a net floats" % (kind, name))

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
    from ..expr import _map2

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

def sense_for(project: Project, expressions: Optional[Sequence[str]], small: int = 150) -> Optional[Set[str]]:
    """Return the pins and parts whose currents the expressions and the probes of the bench need. None means all pins: for small designs, or when expressions is None."""
    pins = sum(len(project.design.components[r].pins) for r, m in project.models.items() if m.write is not None)
    if expressions is None or pins <= small:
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

    def run(self, project: Project, analysis: Optional[Dict[str, Any]] = None, expressions: Optional[Sequence[str]] = (), changes: Optional[Dict[str, Any]] = None,
            folder: Optional[Path] = None, timeout: float = 120.0, progress: Optional[Callable[[str], None]] = None,
            cancel: Optional[threading.Event] = None, heat: Optional[Heat] = None) -> Result:
        """Run one analysis. When ngspice stops, try again with more robust settings. expressions: what the caller reads later. None: the currents of all pins."""
        worker = self.pool.take()
        try:
            return self.run_on(worker, project, analysis, expressions, changes, folder, timeout, progress, cancel, heat=heat)
        finally:
            self.pool.give(worker)

    def run_on(self, worker: Worker, project: Project, analysis: Optional[Dict[str, Any]] = None, expressions: Optional[Sequence[str]] = (),
               changes: Optional[Dict[str, Any]] = None, folder: Optional[Path] = None, timeout: float = 120.0,
               progress: Optional[Callable[[str], None]] = None, cancel: Optional[threading.Event] = None,
               only: Optional[Tuple[str, str, str]] = None, heat: Optional[Heat] = None) -> Result:
        """Run one analysis on a given worker. heat: the temperatures of the parts. only: the name, the options and the start-up command of the one step to use instead of the ladder."""
        analysis = dict(analysis or project.bench["analysis"])
        with project.lock:
            bench = benchmod.with_values(project.bench, changes, project.models) if changes else project.bench
            models = project.choose_models(bench) if changes else project.models
            design, values = project.design, benchmod.values(bench)
            sense = sense_for(project, None if expressions is None else list(expressions) + list(bench["probes"])) if analysis["type"] != "op" else None
        best: Optional[Result] = None
        point = analysis["type"] == "op"
        steps = (only,) if only else TRAN_LADDER if analysis["type"] == "tran" else LADDER
        end = time.monotonic() + min(timeout, OP_TIMEOUT)
        trouble: Optional[EngineError] = None
        for i, (name, options, start) in enumerate(steps):
            deck = project.deck(analysis, sense, options=options, bench=bench, models=models, float_test=point, heat=heat)
            place = folder / ("try%d" % (i + 1)) if folder is not None else None  # a later try must not write over the data of the best one
            try:
                run = worker.run(deck.to_worker(), [start] + deck.commands, place, _share(end, len(steps) - i) if point else timeout, progress, cancel)
            except EngineError as exc:
                if not point or isinstance(exc, Cancelled):
                    if best is not None:
                        best.run.close()
                    raise
                trouble = exc
                continue
            result = Result(design, models, deck, run, values)
            result.attempt = name
            if run.ok and started_up(run) and not steady(worker, project, {"bench": bench, "models": models, "heat": heat}, options, start,
                                                         _share(end, len(steps) - i) if point else timeout, cancel):
                if analysis["type"] == "tran":
                    deck.warnings.append("ngspice found no operating point. The transient starts while the circuit still settles, so the first part of the curves can be wrong.")
                else:
                    run.refuse(UNSETTLED)
            if run.ok:
                result.gap = misfit(deck, run)
                if point and result.gap[0]:
                    run.refuse(LOST % result.gap)
            # The operating point marks the signals of the result that have no defined value.
            if run.ok and point and find_lost(result, Result(design, models, deck, run, values, 1), worker, start, _share(end, len(steps) - i), cancel) is None:
                run.refuse(UNSETTLED)
            if run.ok:
                if best is not None:
                    best.run.delete()
                if result.gap[0] and not only:
                    again = name, options + " " + OTHER_PIVOT[analysis["type"]], start
                    result = _better(result, lambda: self.run_on(worker, project, analysis, expressions, changes, folder and folder / "again", timeout, progress, cancel, again, heat))
                    if result.gap[0]:
                        result.deck.warnings.append(LOST % result.gap)
                if "cshunt" in options and not point and not only:
                    result.deck.warnings.append("ngspice stopped with the normal settings. This result needs %s, so fast signals can be wrong." % name)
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


def _better(result: Result, again: Callable[[], Result]) -> Result:
    """Run a circuit that lost digits again, and return the better one of the two results."""
    try:
        second = again()
    except Cancelled:
        result.run.close()
        raise
    except EngineError:
        return result
    if second.run.ok and second.gap[1] < result.gap[1]:
        result, second = second, result
    second.run.delete()
    return result


def _share(end: float, steps: int) -> float:
    """Return the time limit of a step: half of the time that is left, or all of it for the last step."""
    left = max(end - time.monotonic(), 0.5)
    return left if steps <= 1 else max(left / 2, 0.5)


UNSETTLED = "The circuit has no steady state, or it needs more time to settle. Use a transient analysis"
LOST = "ngspice lost digits in its equations: the voltage of %s can be wrong by %.2g V"


def misfit(deck: Deck, run: Run) -> Tuple[str, float]:
    """Return the net whose voltage can be wrong and by how many volts, or ("", 0.0).

    ngspice can lose the digits of a net and report no error. A 0 V source that measures a current then has a voltage. A long run is tested at
    200 points or more. A sweep and a transient may have 0.01 % and 0.1 mV, because their own tolerance is not smaller.
    """
    kind = deck.commands[0].split()[0]
    relative, absolute = {"op": (1e-6, 1e-6), "ac": (1e-4, 1e-9)}.get(kind, (1e-4, 1e-4))
    worst = "", 0.0
    for plot in run.plots:
        volts = plot.sample(sorted({n for pair in deck.meters.values() for n in pair} - {"0"}), 200)
        for a, b in deck.meters.values():
            for u, v in zip(volts.get(a, repeat(0.0)), volts.get(b, repeat(0.0))):
                gap = abs(u - v)
                if not gap <= max(worst[1], absolute + relative * abs(u)):
                    worst = a, gap if gap == gap else math.inf  # not a number: no digit is left
    names = {node: net for net, node in deck.nodes.items()}
    return names.get(worst[0], worst[0]), worst[1]


def started_up(run: Run) -> bool:
    """Return True when all methods for the operating point failed. ngspice then simulates the start-up for a short time and takes its last state."""
    return any("Transient op" in line for line in run.log)


def settled(result: Result, start: str) -> bool:
    """Return False when the last state of a start-up run is no operating point.

    A capacitor or an inductor still charges when its value would change by more than 0.1 % in a second run of the same length.
    """
    seconds = float(start.split()[5])
    for ref, m in result.models.items():
        if m.kind not in ("C", "L") or m.write is None or not m.two_pin:
            continue
        try:
            volts, amps = abs(float(result._voltage(ref))), abs(float(result._current(ref))) / m.count  # type: ignore[arg-type]
        except ExprError:
            continue
        if m.kind == "C" and amps > 1e-8 and amps * seconds > (1e-3 * volts + 1e-6) * m.p("C"):
            return False
        if m.kind == "L" and volts - amps * m.p("DCR") > 1e-5 and (volts - amps * m.p("DCR")) * seconds > (1e-3 * amps + 1e-6) * m.p("L"):
            return False
    return all(abs(float(result._vector(node))) < 1e6 for node in result.deck.nodes.values() if node != "0")  # type: ignore[arg-type]


def steady(worker: Worker, project: Project, board: Dict[str, Any], options: str, start: str, timeout: float, cancel: Optional[threading.Event]) -> bool:
    """Return True when the circuit is settled at the end of the start-up run.

    A second run is ten times as long. A voltage that changes by more than 5 % in it still settles, also when it is inside a model. The start-up run
    does not hold the capacitor of an LTspice model at its IC= voltage, so its result is wrong for such a model.
    """
    words = start.replace("1 1 1", "0 0 0", 1).split()
    volts: List[Dict[str, float]] = []
    for times in (1, 10):
        command = " ".join(words[:4] + ["%g" % (times * float(w)) for w in words[4:6]] + words[6:])
        deck = project.deck({"type": "op"}, None, options=options, **board)
        lines = deck.to_worker()
        if any("_ich " in line for line in lines):
            return False
        try:
            run = worker.run(lines, [command] + deck.commands, timeout=timeout, cancel=cancel)
        except Cancelled:
            raise
        except EngineError:
            return False
        try:
            if not run.ok or times == 1 and not settled(Result(project.design, board["models"], deck, run, {}), command):
                return False
            volts.append({name: run.plots[0].read(name)[0] for name in run.plots[0].names if "#" not in name})
        finally:
            run.close()
    return all(abs(a - b) <= 0.05 * max(abs(a), abs(b)) + 1e-5 for a, b in ((v, volts[1].get(k, v)) for k, v in volts[0].items()))


_STEPPING = re.compile(r"Warning: .* stepping failed")  # ngspice tries another way after it


def solver_messages(run: Run) -> List[str]:
    """Return the messages of a run that worked, each one once."""
    return list(dict.fromkeys(m.removeprefix("Warning: ") for m in run.messages() if not _STEPPING.match(m)))


def failure(text: str, project: Project, deck: Deck, run: Run) -> EngineError:
    """Return the error for a run that failed. It gives the errors of the bench, or else the parts that ngspice has trouble with."""
    messages = [m for m in run.messages() if not _STEPPING.match(m) and not m.endswith("simulation(s) aborted")] or run.messages() or [run.error]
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


# Parts with two pins that let a direct current through. The nets on both sides then float together.
JOINS = frozenset(("R", "L", "bead", "fuse", "nettie", "short", "jumper", "switch", "thermistor", "battery", "diode", "led", "zener"))
TEST_CURRENT, MOVED = 1e-12, 0.3  # A, and V: 1 pA times the 1 Tohm that deck.py puts on each net gives 1 V


class Point:
    """The operating point: voltage of each net, current of each pin and power of each part.

    lost holds the nets without a defined voltage: a test current of 1 pA into each net changes it. floating holds those without a DC path.
    depends gives for each other lost net the floating nets that change it. unsure holds the pins, parts and supplies whose current changes too.
    second is the operating point with the test current.
    """

    def __init__(self, result: Result, second: Result):
        self.result = result
        d, deck = result.design, result.deck
        self.lost: Set[str] = {n for n in d.nets if n != d.ground and abs(_finite(second.node_voltage(n)) - _finite(result.node_voltage(n))) > MOVED}
        self.floating, self.depends = set(self.lost), {}  # type: Set[str], Dict[str, List[str]]
        self.voltages: Dict[str, Optional[float]] = {n: None if n in self.lost else _finite(result.node_voltage(n)) for n in d.nets}
        self.currents, self.powers, self.supplies = self._flows(result)
        self.unsure: Set[str] = set()
        if any(n in self.lost for ref, nets in _active(result.design, result.models) for n in nets):  # else no current depends on a lost net
            currents, powers, supplies = self._flows(second)
            self.unsure = {k for k, v in self.currents.items() if abs(v - currents[k]) > 1e-8 + 0.05 * abs(v)}
            self.unsure |= {k for k, v in self.powers.items() if abs(v - powers[k]) > 1e-7 + 0.1 * abs(v)
                            and any(p.id in self.unsure or p.net in self.lost for p in d.components[k].pins.values())}
            self.unsure |= {k for k, v in self.supplies.items() if abs(v["amps"] - supplies[k]["amps"]) > 1e-8 + 0.05 * abs(v["amps"])}
        result.lost, result.unsure = self.lost, self.unsure

    @staticmethod
    def _flows(result: Result) -> Tuple[Dict[str, float], Dict[str, float], Dict[str, Dict[str, float]]]:
        """Return the current of each pin, the power of each part, and the values of each bench supply."""
        deck = result.deck
        currents = {pin: _finite(result._vector(vector)) * sign for pin, (vector, sign) in deck.currents.items()}
        powers = {ref: float(result._power(ref)) for ref, c in result.design.components.items() if any(p.id in currents for p in c.pins.values())}  # type: ignore[arg-type]
        supplies = {}
        for name, (vector, plus, minus) in deck.supplies.items():
            volts = float(result.node_voltage(plus)) - float(result.node_voltage(minus))  # type: ignore[arg-type]
            amps = float(result._vector(vector))  # type: ignore[arg-type]
            supplies[name] = {"volts": volts, "amps": amps, "watts": volts * amps}
        return currents, powers, supplies

    def answer(self) -> Dict[str, Any]:
        """Return the values for the page and for scripts. null is a value that is not defined, because a net floats."""
        def sure(values: Dict[str, float]) -> Dict[str, Optional[float]]:
            return {k: None if k in self.unsure else v for k, v in values.items()}

        supplies = {k: dict(s, amps=None, watts=None) if k in self.unsure else s for k, s in self.supplies.items()}
        return {"voltages": self.voltages, "currents": sure(self.currents), "powers": sure(self.powers), "supplies": supplies,
                "floating": sorted(self.floating), "depends": {n: sorted(r) for n, r in sorted(self.depends.items())}}


def find_lost(result: Result, tested: Result, worker: Worker, start: str, timeout: float, cancel: Optional[threading.Event] = None) -> Optional[Point]:
    """Return the operating point with its lost nets. tested is the second operating point of the run. Return None when it does not show them.

    ngspice searches the second operating point from the start. In a circuit with more than one state it can find another state, or no state, and then
    also the net of a supply seems to float. The small-signal response to the test current cannot do this, so it decides if there is a floating net.
    It does not decide which nets are lost: the response of an op-amp at its limit is 0, also when its input floats. The frequency is so low that a
    capacitor of 1 F is open.
    """
    point = Point(result, tested) if not started_up(tested.run) or settled(tested, start) else None
    if point is not None and not point.lost:
        return point
    try:
        with worker.run(result.deck.to_worker(True), [start, "ac lin 1 1e-15 1e-15"], timeout=timeout, cancel=cancel) as run:
            held = run.ok and all(abs(run.plots[0].read(node)[0]) <= MOVED for node in set(result.deck.nodes.values()) - {"0"})
    except EngineError as exc:
        if isinstance(exc, Cancelled):
            raise
        held = False
    return Point(result, result) if held else point


def _active(design: Design, models: Dict[str, Model]) -> List[Tuple[str, List[str]]]:
    """Return the parts that can set the voltage of a net from the voltage of another net, with their nets."""
    return [(ref, [p.net for p in design.components[ref].pins.values() if p.net]) for ref, m in models.items()
            if m.write is not None and not (m.two_pin and m.kind in JOINS | {"C"})]


def _finite(v: Any) -> float:
    out = float(v)
    if not math.isfinite(out):
        raise EngineError("the operating point has a value that is not a number")
    return out


def operating_point(sim: Simulator, project: Project, changes: Optional[Dict[str, Any]] = None, worker: Optional[Worker] = None,
                    models: Optional[Dict[str, Model]] = None, lifted: Sequence[str] = (), bridges: Sequence[Tuple[str, str]] = (),
                    timeout: float = OP_TIMEOUT, cancel: Optional[threading.Event] = None, causes: bool = False, heat: Optional[Heat] = None,
                    bench: Optional[Dict[str, Any]] = None) -> Point:
    """Calculate the operating point and find the nets without a defined voltage.

    The second run puts 1 pA into each net. A net without a DC path then moves by about 1 V (1 pA times the 1 Tohm of rshunt).
    models, lifted pins and bridges between nets describe a board with faults. causes: tell the floating nets from the nets that depend on them.
    """
    own = worker or sim.pool.take()
    try:
        last: Optional[Run] = None
        trouble: Optional[EngineError] = None
        end = time.monotonic() + timeout
        with project.lock:
            base = project.bench if bench is None else bench
            bench = benchmod.with_values(base, changes, project.models) if changes else base
            models = models or (project.choose_models(bench) if changes or base is not project.bench else project.models)
            design, values = project.design, benchmod.values(bench)
        board = {"bench": bench, "models": models, "lifted": lifted, "bridges": bridges, "heat": heat}
        for i, (name, options, start) in enumerate(LADDER):
            deck = project.deck({"type": "op"}, None, options=options, float_test=True, **board)
            try:
                run = own.run(deck.to_worker(), [start] + deck.commands, timeout=_share(end, len(LADDER) - i), cancel=cancel)
            except EngineError as exc:
                if isinstance(exc, Cancelled):
                    raise
                trouble = exc
                continue
            first = Result(design, models, deck, run, values, 0) if run.ok else None
            if first is not None and started_up(run) and not steady(own, project, board, options, start, _share(end, len(LADDER) - i), cancel):
                run.refuse(UNSETTLED)
            gap = misfit(deck, run) if run.ok else ("", 0.0)
            if gap[0]:
                run.refuse(LOST % gap)
            point = None
            if run.ok and first is not None:
                first.attempt = name
                point = find_lost(first, Result(design, models, deck, run, values, 1), own, start, _share(end, len(LADDER) - i), cancel)
                if point is None:
                    run.refuse(UNSETTLED)
            if point is not None:
                run.close()
                if causes and point.lost:
                    loose = (options + " rshunt=1e12").strip()  # the sweep is much faster with it, and with no sources that measure a current
                    _find_causes(point, own, lambda probe: project.deck({"type": "op"}, set(), options=loose, probe=probe, **board), start, _share(end, 1), cancel)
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


def _find_causes(point: Point, worker: Worker, deck_for: Callable[[Dict[str, float]], Deck], start: str, timeout: float, cancel: Optional[threading.Event]) -> None:
    """Tell the floating nets of a point from the nets that depend on them.

    A small current into a floating net moves this net. It does not move a net that a part drives, or that has a DC path. No part drives a net that
    has only resistors, diodes and such parts on it, so only the other nets need the sweep. The current grows with the number of the nets
    that two-pin parts join, because each net has its own 1 Tohm to ground.
    """
    design, models = point.result.design, point.result.models
    parent = {n: n for n in point.lost}

    def top(net: str) -> str:
        while parent[net] != net:
            parent[net] = net = parent[parent[net]]
        return net

    for ref, m in models.items():
        nets = [p.net for p in design.components[ref].pins.values() if p.net in parent]
        if m.write is not None and m.two_pin and m.kind in JOINS and len(nets) == 2:
            parent[top(nets[0])] = top(nets[1])  # type: ignore[arg-type]
    count: Dict[str, int] = {}
    for net in point.lost:
        count[top(net)] = count.get(top(net), 0) + 1
    driven = {top(n) for _, nets in _active(design, models) for n in nets if n in parent}
    test = {n: TEST_CURRENT * count[top(n)] for n in sorted(point.lost) if top(n) in driven}
    point.floating, point.depends = point.lost - set(test), {n: [] for n in test}
    if not test:
        return
    deck = deck_for(test)
    try:
        with worker.run(deck.to_worker(), [start] + deck.commands, timeout=timeout, cancel=cancel) as run:
            if not run.ok:
                return
            volts = {n: list(run.plots[0].read(deck.nodes[n])) for n in test}
    except Cancelled:
        raise
    except EngineError:
        return
    moves = {n: [abs(v - volts[n][1]) > 0.05 for v in volts[n][2:]] for n in test}
    floats = [n for i, n in enumerate(test) if moves[n][i]]
    point.floating |= set(floats)
    point.depends = {n: [m for m, moved in zip(test, moves[n]) if moved and m in floats] for n in test if n not in floats}


def build_deck(project: Project, analysis: Dict[str, Any], sense: Optional[Set[str]] = None, options: str = "",
               loop_pin: str = "") -> Deck:
    """Build a deck directly, including analysis types not in bench.ANALYSES (such as noise or loop gain)."""
    with project.lock:
        bench = project.bench
        used = project.models
        setting = project._setting(bench)
        builder = Builder(project.design, used, bench, project.netlist, project.library, project.folder,
                          texts=setting.write if setting else None)
        out = builder.build(analysis, sense=sense, options=options, loop_pin=loop_pin)
        out.warnings += setting.warnings if setting else []
        return out


def small_signal(worker: Worker, project: Project, analysis: Dict[str, Any], cancel: Optional[threading.Event] = None, loop_pin: str = "") -> Tuple[Deck, Run]:
    """Run a noise analysis or the two AC analyses of a loop gain. The caller closes the run. It has two plots."""
    trouble: Optional[EngineError] = None
    for _, options, start in LADDER:
        deck = build_deck(project, analysis, sense=set(), options=options, loop_pin=loop_pin)
        try:
            run = worker.run(deck.to_worker(small_signal=True), [start] + deck.commands, timeout=120.0, cancel=cancel)
        except Cancelled:
            raise
        except EngineError as exc:
            trouble = exc
            continue
        if run.ok and started_up(run) and not steady(worker, project, {"bench": project.bench, "models": project.models, "heat": None}, options, start, OP_TIMEOUT, cancel):
            run.refuse(UNSETTLED)
        if run.ok and len(run.plots) >= 2:
            return deck, run
        trouble = failure("ngspice did not finish the analysis", project, deck, run)
        run.close()
    raise trouble or EngineError("ngspice gave no result")


def title(analysis: Dict[str, Any]) -> str:
    return describe(benchmod.normalize({"analysis": dict(analysis)})["analysis"])
