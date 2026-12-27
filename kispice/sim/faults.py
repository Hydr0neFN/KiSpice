"""Compare meter readings of a real board with the simulation, and find the fault that explains them.

KiSpice puts one fault at a time into the circuit and calculates the operating point. The faults that agree with all readings are the
candidates. Then KiSpice proposes the point that divides the candidates best. One fault at a time: two faults together are not found.
"""

from __future__ import annotations

import json
import math
import random
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from .. import bench as benchmod
from ..expr import Env, ExprError, Value, evaluate, number, parse, signals
from ..kicad.board import natural_key
from ..kicad.design import Pin, is_ground_name
from ..ngspice.deck import DeckError, generator_levels
from ..ngspice.engine import Cancelled, EngineError, Worker
from ..parts.model import Model, Writer, open_model, terminals
from ..project import Project
from ..values import with_unit
from . import studies
from .analysis import LADDER, Point, Simulator, operating_point

_CONTACT = ("short", "fuse", "bead", "nettie", "jumper", "switch")
_SERIES = _CONTACT + ("R", "L", "diode", "led", "zener", "thermistor", "pot")
_DRIVES = ("output", "bidirectional", "tri_state", "power_out", "open_collector", "open_emitter", "unspecified")
_ABSENT = ("dnp", "excluded", "connector", "protection", "crystal", "open", "tvs")
_POINTS = ("TP", "J", "P", "CN", "CON", "X", "K", "BT")
_MOVING = ("square", "triangle", "pwl", "csv")
_TRIES = 3  # a bench whose runs fail is calculated again on the next calls, but not for ever
_PULL = 100e3  # ohm. A floating input has a weak pull at most. A stiff one would push its supply through the input protection.
# How far typical values of a generic model are from a real part: added to the value, or a factor.
_LOOSE = {"Vf": 0.1, "Vbe": 0.05, "beta": 2.0, "Vth": 1.3, "Ron": 2.0, "Vp": 1.5, "Idss": 1.5, "Iq": 2.0, "Ib": 2.0, "VOH": 1.5, "VOL": 1.5, "CTR": 1.5, "Vdrop": 1.3, "Vz": 1.05}
FLOATING = 0.3  # V. A meter pulls a net without a DC path to ground. Bias currents leave some 0.1 V.
MISS = 25.0  # largest penalty of one reading


# ---- readings and tolerance ------------------------------------------------------------------------------------------------------

def tolerance(kind: str, value: Optional[float], extra: float = 0.0) -> float:
    """Return how far a reading can be from the simulation without a fault. extra holds the part tolerances and the load of the meter."""
    if kind == "I":
        return max(0.1 * abs(value or 0.0), 1e-3) + abs(extra)
    if value is None:
        return FLOATING
    return max(0.01 * abs(value), 0.02) + abs(extra)


def variations(project: Project) -> List[Tuple[str, float, float]]:
    """Return (path, low, high) for each value that differs from board to board: part tolerances and typical values of generic models."""
    out = []
    for path, nominal, spread, relative in studies.spreads(project)[0]:
        d = abs(nominal) * spread if relative else spread
        out.append((path, nominal - d, nominal + d))
    done = {path for path, _, _ in out}
    for ref, m in project.models.items():
        if m.write is None or m.origin != "generic":
            continue
        for name, loose in _LOOSE.items():
            path = "%s.%s" % (ref, name)
            if name in m.params and path not in done:
                v = m.p(name)
                d = 0.2 if m.kind == "led" else loose
                low, high = (v - d, v + d) if loose < 1 else (min(v / loose, v * loose), max(v / loose, v * loose))
                out.append((path, low, high))
    return out


@dataclass
class Prediction:
    """What a meter shows on a board with one fault."""

    volts: Dict[str, Optional[float]] = field(default_factory=dict)
    amps: Dict[str, float] = field(default_factory=dict)
    problem: str = ""

    @classmethod
    def of(cls, point: Point) -> "Prediction":
        return cls(point.voltages, {k: v["amps"] for k, v in point.supplies.items()})


class _Reader(Env):
    """Calculates a reading from a prediction. A floating net counts as 0 V because the meter pulls it to ground."""

    def __init__(self, project: Project, prediction: Prediction):
        super().__init__(benchmod.values(project.bench))
        self.project, self.prediction, self.floating = project, prediction, False

    def signal(self, kind: str, names: Tuple[str, ...]) -> Value:
        if kind == "V":
            v = [self._volts(n) for n in names]
            return v[0] - v[1] if len(v) == 2 else v[0]
        if kind == "I" and names[0] in self.prediction.amps:
            return self.prediction.amps[names[0]]
        raise ExprError("a reading can be a voltage, or the current of a bench supply: %s(%s)" % (kind, ",".join(names)))

    def _volts(self, name: str) -> float:
        try:
            net = self.project.design.resolve_net(name)
        except KeyError as exc:
            raise ExprError(str(exc.args[0])) from exc
        v = self.prediction.volts.get(net)
        self.floating = self.floating or v is None
        return v or 0.0


def predicted(project: Project, prediction: Prediction, expression: str) -> Tuple[float, bool]:
    """Return the value that a meter shows, and True when the net floats."""
    env = _Reader(project, prediction)
    value = evaluate(expression, env)
    return float(value), env.floating  # type: ignore[arg-type]


def reading_nets(project: Project, expression: str) -> List[str]:
    out = []
    for kind, names in signals(parse(expression)):
        if kind == "V":
            for n in names:
                try:
                    out.append(project.design.resolve_net(n))
                except KeyError:
                    pass
    return out


def unknown_drivers(project: Project, nets: Iterable[str]) -> List[str]:
    """Return the parts without a model that can drive the nets, directly or through resistors and other series parts."""
    design, models = project.design, project.models
    held = benchmod.held_nets(design, models, project.bench) | benchmod.amplifier_nets(design, models) | {design.ground or ""}
    todo, seen, out = [n for n in nets if n not in held], set(held), set()
    while todo:
        net = todo.pop()
        if net in seen:
            continue
        seen.add(net)
        for p in design.nets.get(net, []):
            m = models[p.ref]
            if m.write is None or m.kind == "stub":
                if p.type in _DRIVES and m.kind not in _ABSENT:
                    out.add(p.ref)
            elif m.kind in _SERIES:
                todo += [q.net for q in design.components[p.ref].pins.values() if q.net]
    return sorted(out, key=natural_key)


# ---- faults ----------------------------------------------------------------------------------------------------------------------

@dataclass
class Fault:
    """One change of the board."""

    id: str
    kind: str
    text: str
    causes: List[str]
    refs: List[str]
    nets: List[str]
    pads: List[str] = field(default_factory=list)
    prior: float = 0.0
    models: Dict[str, Model] = field(default_factory=dict)
    lifted: Tuple[str, ...] = ()
    bridges: Tuple[Tuple[str, str], ...] = ()
    changes: Dict[str, Any] = field(default_factory=dict)


def _with_param(m: Model, name: str, value: float) -> Model:
    return replace(m, params=dict(m.params, **{name: replace(m.params[name], value=value)}))


def _turned(m: Model, a: str, b: str) -> Model:
    """Return the model of a two-pin part that is soldered the wrong way round."""
    swap = {a: b, b: a}

    def write(w: Writer, mm: Model) -> None:
        normal = w.node
        w.node = lambda number_: normal(swap.get(number_, number_))
        try:
            m.write(w, mm)  # type: ignore[misc]
        finally:
            w.node = normal

    return replace(m, write=write)


def _live(project: Project, ref: str) -> List[Pin]:
    """Return the pins of a part that connect to another pin."""
    design = project.design
    return [p for p in design.components[ref].pins.values() if p.net and len(design.nets[p.net]) > 1]


def _name(net: str) -> str:
    return net[1:] if net.startswith("/") and net.count("/") == 1 else net


def list_faults(project: Project) -> List[Fault]:
    """Return the single faults that a DC measurement can show: opens, shorts, wrong values, turned diodes, dead parts and missing supplies."""
    design, models = project.design, project.models
    out: Dict[str, Fault] = {}

    def add(f: Fault) -> None:
        if f.id in out:
            out[f.id].causes += [c for c in f.causes if c not in out[f.id].causes]
            out[f.id].refs += [r for r in f.refs if r not in out[f.id].refs]
            out[f.id].pads += [p for p in f.pads if p not in out[f.id].pads]
            out[f.id].prior = min(out[f.id].prior, f.prior)
        else:
            out[f.id] = f

    def short(a: Optional[str], b: Optional[str], cause: str, refs: List[str], pads: List[str], prior: float) -> None:
        if not a or not b or a == b:
            return
        a, b = sorted((a, b), key=lambda n: (n == design.ground, natural_key(n)))
        add(Fault("short %s %s" % (a, b), "short", "%s is shorted to %s" % (_name(a), _name(b)), [cause], refs, [a, b], pads, prior, bridges=((a, b),)))

    for item in project.bench["sources"]:
        if item.get("on", True) and item["type"] in ("psu", "battery"):
            nets = [n for n in (item.get("plus"), item.get("minus")) if n and n in design.nets and n != design.ground]
            add(Fault("off " + item["id"], "supply", "%s does not reach the board" % item["id"], ["%s is off, or its wire is open" % item["id"]], [], nets,
                      changes={item["id"] + ".volts": 0.0}))
    for ref in sorted(design.components, key=natural_key):
        comp, m = design.components[ref], models[ref]
        live = _live(project, ref)
        nets = sorted({p.net for p in live if p.net})
        if m.write is None or len(nets) < 2:
            continue
        pads = ["%s.%s" % (ref, p.number) for p in live]
        ends = terminals(comp)
        if ends:
            a, b = (comp.pins[n].net for n in ends)
            if m.kind not in _CONTACT:
                short(a, b, "%s is shorted" % ref, [ref], pads, 0.3)
            if m.kind == "C":
                continue
            add(Fault("open " + ref, "open", "%s is open" % ref, ["%s is open, missing or has a bad solder joint" % ref], [ref], nets, pads,
                      models={ref: open_model(comp, "Fault")}))
            if m.kind == "R" and "R" in m.params:
                value = m.p("R")
                for factor, word in ((10.0, "too high"), (0.1, "too low")):
                    add(Fault("%s %s" % (word, ref), "value", "%s is %s" % (ref, word), ["%s has %s instead of %s" % (ref, with_unit(value * factor, "ohm"), with_unit(value, "ohm"))],
                              [ref], nets, pads, 0.5, models={ref: _with_param(m, "R", value * factor)}))
            if m.kind in ("diode", "led", "zener") and m.origin == "generic":
                add(Fault("turned " + ref, "turned", "%s is the wrong way round" % ref, ["%s is the wrong way round" % ref], [ref], nets, pads,
                          models={ref: _turned(m, *ends)}))
        else:
            if m.kind not in _CONTACT:
                add(Fault("dead " + ref, "dead", "%s is missing or dead" % ref, ["%s is missing, dead, or has no contact" % ref], [ref], nets, pads, 0.2,
                          models={ref: open_model(comp, "Fault")}))
            for p in live:
                label = "%s (%s)" % (p.id, p.name) if p.name and p.name not in ("~", p.number) else p.id
                add(Fault("lifted " + p.id, "open", "Pin %s has no contact" % label, ["pin %s has a bad solder joint" % label], [ref], [p.net or ""], [p.id], 0.0, lifted=(p.id,)))
            named = {p.name.upper(): p for p in live}
            for one, two in (("C", "E"), ("D", "S"), ("G", "S"), ("B", "E")):
                if one in named and two in named:
                    short(named[one].net, named[two].net, "%s is shorted from %s to %s" % (ref, one, two), [ref], [named[one].id, named[two].id], 0.3)
        if m.kind in ("jumper", "switch"):
            for state in m.states:
                if state != m.state:
                    entry = dict(project.bench["parts"].get(ref, {}), state=state)
                    other = project.choose_models(dict(project.bench, parts=dict(project.bench["parts"], **{ref: entry})))[ref]
                    add(Fault("state %s %s" % (ref, state), "state", "%s is in the position %s" % (ref, state), ["%s is in the position %s" % (ref, state)], [ref], nets, pads, 0.0,
                              models={ref: other}))
    for one_, two_, net1, net2 in _neighbours(project):
        if net1 in design.nets and net2 in design.nets and min(len(design.nets[net1]), len(design.nets[net2])) > 1:
            short(net1, net2, "solder bridge between %s and %s" % (one_, two_), sorted({one_.split(".")[0], two_.split(".")[0]}, key=natural_key), [one_, two_], 0.1)
    return list(out.values())


def _neighbours(project: Project) -> List[Tuple[str, str, str, str]]:
    """Return the pads that a solder bridge can join: from the PCB, or the adjacent pins of each part when there is no PCB."""
    board = project.board()
    if board is not None:
        return [n[:4] for n in board.neighbours()]
    out = []
    for ref, comp in project.design.components.items():
        numbers = sorted((n for n in comp.pins if n.isdigit()), key=int)
        for a, b in zip(numbers, numbers[1:]):
            p, q = comp.pins[a], comp.pins[b]
            if len(numbers) > 2 and int(b) == int(a) + 1 and p.net and q.net and p.net != q.net and not (len(numbers) % 2 == 0 and int(a) == len(numbers) // 2):
                out.append((p.id, q.id, p.net, q.net))
    return out


# ---- places to measure -----------------------------------------------------------------------------------------------------------

def access(project: Project, net: str) -> Tuple[int, str]:
    """Return the best place to touch a net, with a rank: 0 test point, 1 connector, 2 part with two pins, 3 other part, 9 none."""
    best = (9, "")
    for p in project.design.nets.get(net, []):
        comp = project.design.components[p.ref]
        prefix = comp.prefix
        if comp.dnp and prefix != "TP":
            continue
        rank = 0 if prefix == "TP" else 1 if prefix in _POINTS else 2 if len(comp.pins) == 2 else 3
        if (rank, natural_key(p.id)) < (best[0], natural_key(best[1])) or not best[1]:
            best = (rank, p.id)
    return best


def _places(project: Project, net: str, limit: int = 6) -> List[str]:
    pins = [p.id for p in project.design.nets.get(net, []) if not project.design.components[p.ref].dnp]
    first = access(project, net)[1]
    return ([first] if first else []) + [p for p in sorted(pins, key=natural_key) if p != first][: limit - 1]


def bring_up(project: Project, point: Point, margins: Optional["Margins"] = None) -> List[Dict[str, Any]]:
    """Return the expected voltage of each net in the order for the first power-up: supplies, regulators, test points, then the rest."""
    design, bench = project.design, project.bench
    healthy = Prediction.of(point)
    slack = margins.slack if margins is not None else {}
    moves = margins.moves if margins is not None else {}
    undefined = margins.undefined if margins is not None else set()
    loose = margins.loose if margins is not None else []
    sources = set()
    for item in bench["sources"]:
        for end in ("plus", "minus"):
            try:
                sources.add(design.resolve_net(item.get(end) or design.ground or ""))
            except KeyError:
                pass
    regulated = {design.components[ref].pins[n].net for ref, m in project.models.items() if m.kind in ("regulator", "reference") for n in m.outputs}
    known = {}
    for text, value in bench["readings"].items():
        nets = reading_nets(project, text) if text.startswith("V(") else []
        if len(nets) == 1:
            known[nets[0]] = value
    rows = []
    for net, pins in design.nets.items():
        if net == design.ground or len(pins) < 2 and net not in known:
            continue
        rank, pad = access(project, net)
        if net in sources:
            group = "Supplies"
        elif net in regulated or any(p.type == "power_in" for p in pins) and not is_ground_name(net):
            group = "Power nets"
        elif rank == 0:
            group = "Test points"
        else:
            group = "Other nets"
        volts = healthy.volts.get(net)
        rows.append({"expr": "V(%s)" % net, "net": net, "group": group, "pad": pad, "pads": _places(project, net), "volts": volts,
                     "tolerance": tolerance("V", volts, slack.get(net, 0.0)), "floating": volts is None, "unsure": unknown_drivers(project, [net]),
                     "moves": list(moves.get(net, [])), "depends": list(loose) if net in undefined else [], "reading": known.get(net)})
    order = {"Supplies": 0, "Power nets": 1, "Test points": 2, "Other nets": 3}
    rows.sort(key=lambda r: (order[r["group"]], bool(r["unsure"]), natural_key(r["pad"] if r["group"] == "Test points" else r["net"])))
    for s in bench["sources"]:
        sid = s["id"]
        if sid not in healthy.amps:
            continue
        expr = "I(%s)" % sid
        amps = None if sid in point.unsure else healthy.amps[sid]
        rows.append({"expr": expr, "net": "", "group": "Supply currents", "pad": "", "pads": [], "amps": amps,
                     "tolerance": tolerance("I", amps, slack.get(expr, 0.0)), "floating": sid in point.unsure, "unsure": [],
                     "moves": list(moves.get(expr, [])), "depends": list(loose) if expr in undefined else [], "reading": bench["readings"].get(expr)})
    return rows


# ---- search ----------------------------------------------------------------------------------------------------------------------

@dataclass
class Reading:
    expr: str
    value: float
    kind: str
    nets: List[str]
    expected: float = 0.0
    tolerance: float = 0.0
    loading: float = 0.0
    status: str = "ok"
    text: str = ""


@dataclass
class Margins:
    """The healthy operating point, its tolerances, and the nets and currents I(ID) that depend on a floating input or move with a generator."""

    mark: str = ""
    healthy: Prediction = field(default_factory=Prediction)
    slack: Dict[str, float] = field(default_factory=dict)
    undefined: Set[str] = field(default_factory=set)
    loose: List[str] = field(default_factory=list)
    moves: Dict[str, List[str]] = field(default_factory=dict)
    tries: int = 1
    whole: bool = True  # False when a run failed: the next call tries again


class FaultFinder:
    """Keeps the predictions for one bench, so a new reading only sorts them again."""

    def __init__(self, sim: Simulator, project: Project):
        self.sim, self.project = sim, project
        self.mark = ""
        self.lock = threading.Lock()
        self._margins_lock = threading.Lock()
        self._margins: Optional[Margins] = None
        self._taken: Optional[Margins] = None
        self.healthy = Prediction()
        self.faults: List[Fault] = []
        self.known: Dict[str, Prediction] = {}
        self.loads: Dict[str, float] = {}
        self.slack: Dict[str, float] = {}
        self.undefined: Set[str] = set()
        self.blind: Set[str] = set()
        self.loose: List[str] = []
        self.moves: Dict[str, List[str]] = {}

    def _signature(self) -> str:
        skip = ("readings", "checks", "probes", "analysis")
        return json.dumps([id(self.project.design), {k: v for k, v in self.project.bench.items() if k not in skip}], sort_keys=True, default=str)

    def margins(self, cancel: Optional[threading.Event] = None) -> Margins:
        """Return the healthy prediction, tolerances and moving signals for the bench, cached by signature."""
        with self._margins_lock:
            with self.project.lock:
                mark = self._signature()
                old = self._margins if self._margins is not None and self._margins.mark == mark else None
                if old is not None and (old.whole or old.tries >= _TRIES):
                    return old
                bench = dict(self.project.bench)
                bench["sources"] = [dict(s) for s in bench["sources"]]
            start = time.monotonic()
            point = operating_point(self.sim, self.project, cancel=cancel, bench=bench, causes=True)
            healthy = Prediction.of(point)
            seconds = time.monotonic() - start
            inputs = self._inputs(healthy)
            slack, undefined, pulled = self._find_slack(healthy, inputs, 16 if seconds < 0.3 else max(4, int(5 / seconds)), cancel, bench)
            moves, moved = self._find_moves(bench, cancel)
            loose = [n for n in inputs if n in point.floating] or inputs  # an output that follows an open input is not the reason
            result = Margins(mark=mark, healthy=healthy, slack=slack, undefined=undefined, loose=loose, moves=moves,
                             tries=old.tries + 1 if old is not None else 1, whole=pulled and moved)
            self._margins = result
            return result

    def _prepare(self, cancel: Optional[threading.Event]) -> None:
        m = self.margins(cancel)
        if m is self._taken:
            return
        self.healthy, self.slack, self.undefined, self.loose, self.moves = m.healthy, m.slack, m.undefined, m.loose, m.moves
        if m.mark != self.mark:
            self.faults, self.known, self.loads = list_faults(self.project), {}, {}
        moving_nets = {k for k in m.moves if k in self.project.design.nets}
        self.blind = self.undefined | moving_nets | {n for n in self.project.design.nets if unknown_drivers(self.project, [n])}
        self.mark, self._taken = m.mark, m

    def _calm(self, boards: Sequence[Dict[str, Any]], cancel: Optional[threading.Event]) -> List[Optional[Prediction]]:
        """Calculate the operating point of each bench, or None. The second round is for the runs that a busy computer stopped."""
        out: List[Optional[Prediction]] = [None] * len(boards)

        def work(worker: Worker, job: Tuple[int, float]) -> Prediction:
            return Prediction.of(operating_point(self.sim, self.project, None, worker, timeout=job[1], cancel=cancel, bench=boards[job[0]]))

        for limit in (6.0, 20.0):
            jobs = [(i, limit) for i, p in enumerate(out) if p is None]
            for (i, _), result in zip(jobs, self.sim.pool.map(jobs, work, cancel) if jobs else ()):
                if isinstance(result, Cancelled):
                    raise result
                if isinstance(result, Prediction):
                    out[i] = result
        return out

    def _find_slack(self, healthy: Prediction, inputs: Sequence[str], count: int, cancel: Optional[threading.Event],
                    bench: Dict[str, Any]) -> Tuple[Dict[str, float], Set[str], bool]:
        """Find how much the part tolerances move each net: run boards where each value is at one end of its range.

        Two more runs pull all floating inputs to the ground and to the highest supply. What follows them has no known value. When such a
        run fails, only the nets of the supplies are sure. The last answer is False then.
        """
        rnd = random.Random(1)
        values = variations(self.project)
        jobs = [{path: rnd.choice((low, high)) for path, low, high in values} for _ in range(count if values else 0)]
        rail = max(healthy.volts, key=lambda n: healthy.volts[n] or 0.0, default="")
        slack: Dict[str, float] = {}
        undefined: Set[str] = set()

        def work(worker: Worker, changes: Dict[str, float]) -> Prediction:
            return Prediction.of(operating_point(self.sim, self.project, changes, worker, timeout=6.0, cancel=cancel, bench=bench))

        def compare(found: Prediction, pulled: bool) -> None:
            rows = [("V", n, v, healthy.volts.get(n)) for n, v in found.volts.items()]
            rows += [("I", "I(%s)" % k, v, healthy.amps[k]) for k, v in found.amps.items() if k in healthy.amps]
            for kind, name, a, b in rows:
                if a is None or b is None and not pulled:
                    continue
                d = abs(a - (b or 0.0))
                if pulled and d > tolerance(kind, b):
                    undefined.add(name)
                else:
                    slack[name] = max(slack.get(name, 0.0), d)

        for result in self.sim.pool.map(jobs, work, cancel):
            if isinstance(result, Cancelled):
                raise result
            if isinstance(result, Prediction):
                compare(result, False)
        boards = []
        for end in (self.project.design.ground, rail) if inputs else ():
            if end:
                pulls = [{"id": "_PULL%d" % i, "type": "r", "plus": n, "minus": end, "ohms": _PULL, "on": True} for i, n in enumerate(inputs) if n != end]
                boards.append(dict(bench, loads=bench["loads"] + pulls))
        ends = self._calm(boards, cancel)
        for found in ends:
            if found is not None:
                compare(found, True)
        whole = all(p is not None for p in ends)
        if not whole:
            undefined |= set(healthy.volts) - benchmod.held_nets(self.project.design, {}, bench)
            undefined |= {"I(%s)" % k for k in healthy.amps}
        return slack, undefined, whole

    def _find_moves(self, bench: Dict[str, Any], cancel: Optional[threading.Event]) -> Tuple[Dict[str, List[str]], bool]:
        """Find the nets and supply currents that move between the lowest and the highest level of each active non-sine generator.

        The second answer is False when a run failed: a net can then move without a mark.
        """
        values = benchmod.values(bench)
        levels: Dict[str, Tuple[float, float]] = {}
        for item in bench["sources"]:
            if not item.get("on", True) or item.get("type") != "generator" or item.get("shape") not in _MOVING:
                continue
            try:
                low, high = generator_levels(item, values, self.project.folder)
            except DeckError:
                continue
            if low != high:
                levels[item["id"]] = (low, high)
        if not levels:
            return {}, True
        none: FrozenSet[str] = frozenset()
        every = frozenset(levels)
        # One generator against all others low, and against all others high: a net can need two of them, as the output of an AND gate does.
        pairs = {g: ((none, frozenset([g])), (every - {g}, every)) for g in levels}
        boards = list(dict.fromkeys(b for pair in pairs.values() for ends in pair for b in ends))

        def still(high: FrozenSet[str]) -> Dict[str, Any]:
            return dict(bench, sources=[dict(s, shape="dc", offset=levels[s["id"]][s["id"] in high]) if s["id"] in levels else s for s in bench["sources"]])

        found = {b: p for b, p in zip(boards, self._calm([still(b) for b in boards], cancel)) if p is not None}

        def differ(kind: str, a: Optional[float], b: Optional[float]) -> bool:
            if a is None or b is None:
                return a is not b
            return abs(a - b) > max(tolerance(kind, a), tolerance(kind, b))

        moves: Dict[str, List[str]] = {}
        for gid, pair in pairs.items():
            moved: Set[str] = set()
            for ends in pair:
                if ends[0] not in found or ends[1] not in found:
                    continue
                a, b = found[ends[0]], found[ends[1]]
                moved |= {n for n in self.project.design.nets if differ("V", a.volts.get(n), b.volts.get(n))}
                moved |= {"I(%s)" % k for k in set(a.amps) | set(b.amps) if differ("I", a.amps.get(k), b.amps.get(k))}
            for name in moved:
                moves.setdefault(name, []).append(gid)
        return moves, len(found) == len(boards)

    def _inputs(self, healthy: Prediction) -> List[str]:
        """Return the floating nets that go into a modelled part. The state of the circuit depends on them."""
        design, models = self.project.design, self.project.models
        out = []
        for net, volts in healthy.volts.items():
            if volts is None and net != design.ground and any(models[p.ref].write is not None and models[p.ref].kind not in _SERIES + ("C",) for p in design.nets[net]):
                out.append(net)
        return sorted(out, key=natural_key)

    def _extra(self, nets: Sequence[str], expr: str = "") -> float:
        return sum(self.slack.get(n, 0.0) for n in nets) if nets else self.slack.get(expr, 0.0)

    def _loading(self, net: str) -> float:
        """Return the voltage change that a 10 Mohm meter makes on a net."""
        if net not in self.loads:
            before = self.healthy.volts.get(net)
            if before is None or net == self.project.design.ground:
                return 0.0
            bench = self.project.bench
            meter = {"id": benchmod.new_id(bench, "DMM"), "type": "dmm", "plus": net, "minus": "", "on": True}
            deck = self.project.deck({"type": "op"}, set(), bench=dict(bench, instruments=bench["instruments"] + [meter]))
            run = None
            try:
                run = self.sim.pool.run(deck.to_worker(), [LADDER[0][2]] + deck.commands, timeout=10.0)
                node = self.project.design.nodes[net]
                self.loads[net] = run.plots[0].scalar(node) - before if run.ok and run.plots else 0.0
            except (EngineError, KeyError):
                self.loads[net] = 0.0
            finally:
                if run is not None:
                    run.close()
        return self.loads[net]

    def _moving_for(self, expr: str, nets: Sequence[str]) -> Tuple[List[str], str]:
        net_gens: List[str] = []
        for net in nets:
            for g in self.moves.get(net, ()):
                if g not in net_gens:
                    net_gens.append(g)
        if net_gens:
            return net_gens, "net"
        cur_gens: List[str] = []
        for kind, names in signals(parse(expr)):
            if kind == "I":
                for g in self.moves.get("I(%s)" % names[0], ()):
                    if g not in cur_gens:
                        cur_gens.append(g)
        return cur_gens, "current"

    def _readings(self) -> List[Reading]:
        out = []
        for text, raw in self.project.bench["readings"].items():
            r = Reading(text, math.nan, "V", [])
            out.append(r)
            try:
                r.value = float(number(raw, benchmod.values(self.project.bench)))
                r.kind = "I" if any(k == "I" for k, _ in signals(parse(text))) else "V"
                r.nets = reading_nets(self.project, text)
                r.expected, floating = predicted(self.project, self.healthy, text)
            except (ExprError, ValueError) as exc:
                r.status, r.text = "error", str(exc)
                continue
            r.loading = sum(abs(self._loading(n)) for n in r.nets) + self._extra(r.nets, r.expr)
            r.tolerance = tolerance(r.kind, None if floating else r.expected, r.loading)
            moving, what = self._moving_for(r.expr, r.nets)
            currents = ["I(%s)" % names[0] for kind, names in signals(parse(r.expr)) if kind == "I"]
            unsure = unknown_drivers(self.project, r.nets)
            unit = "A" if r.kind == "I" else "V"
            if moving:
                gens = ", ".join(moving)
                r.status = "unsure"
                r.text = "This %s moves with %s. KiSpice compares a circuit that stands still, so this reading does not count. To compare it, set %s to DC." % (what, gens, gens)
            elif self.undefined.intersection(r.nets) or self.undefined.intersection(currents):
                r.status = "unsure"
                r.text = "This %s depends on %s, and %s a known voltage, or connect %s to the ground." % (
                    "net" if self.undefined.intersection(r.nets) else "current", _list([_name(n) for n in self.loose]), *(("that net floats. Give it", "it") if len(self.loose) == 1 else ("they float. Give them", "them")))
            elif unsure:
                r.status = "unsure"
                r.text = "%s can drive this net and KiSpice has no model for it. This reading does not count." % ", ".join(unsure[:4])
            elif abs(r.value - r.expected) > r.tolerance:
                r.status = "off"
                r.text = "%s instead of %s" % (with_unit(r.value, unit, 3), with_unit(r.expected, unit, 3))
            elif floating:
                r.text = "The net floats: a meter shows about 0 V."
        return out

    def _order(self, readings: Sequence[Reading]) -> List[Fault]:
        """Return the faults that are not calculated yet, nearest to the wrong readings first."""
        design = self.project.design
        near: Dict[str, int] = {}
        front = [n for r in readings if r.status == "off" for n in r.nets if n != design.ground]
        level = 0
        while front:
            nxt: List[str] = []
            for net in front:
                if net in near or net == design.ground:
                    continue
                near[net] = level
                if len(design.nets[net]) <= 40 or level == 0:
                    for p in design.nets[net]:
                        if self.project.models[p.ref].write is not None:
                            nxt += [q.net for q in design.components[p.ref].pins.values() if q.net and q.net not in near]
            front, level = nxt, level + 1
        far = level + 1
        return sorted((f for f in self.faults if f.id not in self.known), key=lambda f: (min([near.get(n, far) for n in f.nets if n != design.ground] or [far]), f.prior))

    def _calculate(self, jobs: Sequence[Fault], cancel: Optional[threading.Event], progress: Optional[Callable[[int, int], None]], seconds: float) -> None:
        end = time.monotonic() + seconds
        base = self.project.models

        def work(worker: Worker, f: Fault) -> Optional[Prediction]:
            if time.monotonic() > end:
                return None
            models = dict(base, **f.models) if f.models else None
            return Prediction.of(operating_point(self.sim, self.project, f.changes or None, worker, models, f.lifted, f.bridges, timeout=6.0, cancel=cancel))

        for f, result in zip(jobs, self.sim.pool.map(jobs, work, cancel, progress)):
            if isinstance(result, Cancelled):
                raise result
            if isinstance(result, (EngineError, DeckError, ExprError)):
                self.known[f.id] = Prediction(problem=str(result))
            elif isinstance(result, Exception):
                raise result
            elif result is not None:
                self.known[f.id] = result

    def search(self, cancel: Optional[threading.Event] = None, progress: Optional[Callable[[int, int], None]] = None, seconds: float = 60.0) -> Dict[str, Any]:
        """Compare the readings of the bench with the healthy board and with each single fault."""
        with self.lock:
            self._prepare(cancel)
            readings = self._readings()
            todo = self._order(readings)
            if todo:
                self._calculate(todo, cancel, progress, seconds)
            return self._report(readings)

    # ---- ranking -------------------------------------------------------------------------------------------------------------

    def _missed(self, p: Prediction, readings: Sequence[Reading]) -> Tuple[List[str], float]:
        """Return the expressions that a prediction misses, and the sum of the squared differences."""
        missed, total = [], 0.0
        for r in readings:
            value, floating = predicted(self.project, p, r.expr)
            d = abs(r.value - value) / tolerance(r.kind, None if floating else value, r.loading)
            if d > 1:
                missed.append(r.expr)
            total += min(d * d, MISS)
        return missed, total

    def _score(self, p: Prediction, readings: Sequence[Reading]) -> Tuple[int, float]:
        """Return the number of readings that a prediction misses, and the sum of the squared differences."""
        missed, total = self._missed(p, readings)
        return len(missed), total

    def _report(self, readings: List[Reading]) -> Dict[str, Any]:
        used = [r for r in readings if r.status in ("ok", "off")]
        off = [r for r in used if r.status == "off"]
        usable = [f for f in self.faults if f.id in self.known and not self.known[f.id].problem]
        failed = [f.text for f in self.faults if f.id in self.known and self.known[f.id].problem]
        scores = {f.id: self._score(self.known[f.id], used) for f in usable}
        out: Dict[str, Any] = {
            "readings": [{"expr": r.expr, "value": None if math.isnan(r.value) else r.value, "expected": r.expected, "tolerance": r.tolerance, "loading": r.loading,
                          "status": r.status, "text": r.text} for r in readings],
            "searched": len(usable), "total": len(self.faults), "failed": failed[:20], "groups": [], "next": [], "left": len(self.faults) - len(self.known), "coverage": None, "status": "", "text": "", "floating": self.loose,
        }
        visible = [f for f in usable if self._differs(self.known[f.id], self.healthy)]
        if not off:
            out["status"] = "healthy" if used else "empty"
            if used:
                hidden = [f for f in visible if scores[f.id][0] == 0]
                out["coverage"] = {"seen": len(visible) - len(hidden), "of": len(visible)}
                out["text"] = "All readings agree with the simulation. They exclude %d of the %d single faults that a DC measurement can show." % (len(visible) - len(hidden), len(visible))
                out["next"] = self._next(hidden, used, True)
            elif readings:
                out["coverage"] = None
                out["text"] = "None of the readings counts."
            else:
                out["coverage"] = {"seen": 0, "of": len(visible)}
                out["text"] = "Measure the board and enter the first reading."
                out["next"] = self._next(visible, used, True)
            return out
        ranked = sorted(visible, key=lambda f: (scores[f.id][0], scores[f.id][1] + f.prior))
        fits = [f for f in ranked if scores[f.id][0] == 0]
        least = scores[ranked[0].id][0] if ranked else 0
        chosen = fits or [f for f in ranked if scores[f.id][0] == least and least < len(used)][:10]
        merged = self._merge(chosen[:80])
        if fits:
            out["status"] = "found"
            out["next"] = self._next(fits, used, False) if len(merged) > 1 else []
            if not out["next"]:
                merged = [chosen[:80]]
            n = len(merged)
            out["text"] = ("%d different faults explain all readings. Measure the next point to divide them." % n if n > 1
                           else "One fault explains all readings." if len(chosen) == 1 else "The fault is one of these. A DC measurement cannot tell them apart.")
        else:
            out["status"] = "unexplained"
            out["text"] = ("No single fault explains all readings. Look for two faults, a wrong model, or a wrong reading." +
                           (" The list shows the faults that explain most readings." if chosen else ""))
            out["next"] = self._next(chosen, used, False)
        out["groups"] = [self._group(g, used, scores) for g in merged[:20]]
        return out

    def _differs(self, p: Prediction, q: Prediction) -> bool:
        """Return True when a meter can tell two predictions apart at one or more points."""
        for net, a in p.volts.items():
            b = q.volts.get(net)
            if a is b or a is None and b is None or net in self.blind:
                continue
            if abs((a or 0.0) - (b or 0.0)) > max(tolerance("V", a), tolerance("V", b)) + self.slack.get(net, 0.0):
                return True
        return any("I(%s)" % k not in self.moves and "I(%s)" % k not in self.undefined and abs(a - q.amps.get(k, 0.0)) > tolerance("I", max(abs(a), abs(q.amps.get(k, 0.0))), self.slack.get("I(%s)" % k, 0.0))
                   for k, a in p.amps.items())

    def _merge(self, faults: Sequence[Fault]) -> List[List[Fault]]:
        """Put the faults together that no measurement can tell apart."""
        groups: List[List[Fault]] = []
        for f in faults:
            for g in groups:
                if not self._differs(self.known[f.id], self.known[g[0].id]):
                    g.append(f)
                    break
            else:
                groups.append([f])
        return groups

    def _group(self, faults: List[Fault], readings: Sequence[Reading], scores: Dict[str, Tuple[int, float]]) -> Dict[str, Any]:
        def unique(items: Iterable[str]) -> List[str]:
            return list(dict.fromkeys(items))

        p = self.known[faults[0].id]
        missed, total = self._missed(p, readings)
        return {
            "text": faults[0].text, "causes": unique(c for f in faults for c in f.causes)[:24], "faults": [f.id for f in faults], "refs": unique(r for f in faults for r in f.refs),
            "pads": unique(x for f in faults for x in f.pads)[:40], "nets": unique(n for f in faults for n in f.nets), "misses": len(missed), "missed": missed, "score": round(total, 3), "fits": not missed,
            "predicted": {r.expr: predicted(self.project, p, r.expr)[0] for r in readings},
        }

    # ---- next measurement ----------------------------------------------------------------------------------------------------

    def _next(self, faults: Sequence[Fault], readings: Sequence[Reading], healthy: bool, count: int = 5) -> List[Dict[str, Any]]:
        """Return the points that divide the faults best. healthy: look for the point where most faults show."""
        measured = {r.nets[0] for r in readings if len(r.nets) == 1}
        design = self.project.design
        rows: List[Tuple[float, int, str, List[Dict[str, Any]]]] = []
        if not faults:
            return []
        options = [("V(%s)" % n, "V", n) for n in design.nets if n != design.ground and n not in measured and access(self.project, n)[0] < 9 and len(design.nets[n]) > 1]
        options += [("I(%s)" % k, "I", "") for k in self.healthy.amps if not any(r.expr == "I(%s)" % k for r in readings)]
        for expr, kind, net in options:
            if net in self.blind or (kind == "I" and (expr in self.moves or expr in self.undefined)):
                continue
            values = []
            extra = self._extra([net] if net else [], expr)
            for f in faults:
                p = self.known[f.id]
                v = p.volts.get(net) if kind == "V" else p.amps.get(expr[2:-1], 0.0)
                values.append((v or 0.0, tolerance(kind, v, extra), f))
            if healthy:
                ref_ = self.healthy.volts.get(net) if kind == "V" else self.healthy.amps[expr[2:-1]]
                margin = tolerance(kind, ref_, extra)
                seen = sum(abs(v - (ref_ or 0.0)) > max(t, margin) for v, t, _ in values)
                gain = seen / len(values)
                splits = [{"low": (ref_ or 0.0) - margin, "high": (ref_ or 0.0) + margin, "count": len(values) - seen, "faults": []}]
            else:
                splits = _clusters(values)
                gain = 1 - sum((s["count"] / len(values)) ** 2 for s in splits)
            if gain > 1e-9:
                rank = access(self.project, net)[0] if net else 1
                rows.append((gain - 0.02 * rank, rank, expr, splits))
        rows.sort(key=lambda r: (-round(r[0], 4), r[1], natural_key(r[2])))
        out = []
        for gain, _, expr, splits in rows[:count]:
            net = expr[2:-1] if expr.startswith("V") else ""
            out.append({"expr": expr, "net": net, "pad": access(self.project, net)[1] if net else "", "pads": _places(self.project, net) if net else [], "gain": round(max(gain, 0.0), 3),
                        "splits": splits[:8]})
        return out


def _list(names: Sequence[str], count: int = 3) -> str:
    return ", ".join(names[:count]) + (" and %d more" % (len(names) - count) if len(names) > count else "")


def _clusters(values: Sequence[Tuple[float, float, Fault]]) -> List[Dict[str, Any]]:
    """Divide predicted values into groups that a meter can tell apart."""
    out: List[Dict[str, Any]] = []
    last: Tuple[float, float] = (0.0, 0.0)
    for v, t, f in sorted(values, key=lambda x: x[0]):
        if not out or v - last[0] > max(t, last[1]):
            out.append({"low": v, "high": v, "count": 0, "faults": []})
        out[-1]["high"] = v
        out[-1]["count"] += 1
        if len(out[-1]["faults"]) < 6:
            out[-1]["faults"].append(f.text)
        last = (v, t)
    return out
