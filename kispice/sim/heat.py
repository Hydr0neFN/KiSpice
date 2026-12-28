"""How hot the parts get, and what the heat does to the circuit.

The circuit gives the power of each part, the board gives the temperature for the power, and the temperature changes the circuit. The loop starts cold
and repeats this until the temperatures stay. When the change grows from step to step, no such point exists: that is a thermal runaway.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import thermal
from ..expr import ExprError, Wave
from ..ngspice.engine import Cancelled, EngineError
from ..thermal.copper import ALPHA
from ..thermal.data import Foster, Range, typical
from ..thermal.grid import Grid, GridError, Settings
from ..values import with_unit
from . import copper as copper_heat
from . import heat_shares
from .analysis import Result, Simulator, operating_point
from .cooling import Cooling

if TYPE_CHECKING:
    from ..project import Project

CEILING = 250.0  # degC. The device models mean nothing above it, so the loop stops there
STEPS = 60  # the most runs of the circuit in a loop
SETTLED = 0.5  # K
TURNS = 5  # the most new runs of a transient with new temperatures
COPPER_TURNS = 4  # the most updates of the copper loss with new temperatures
COPPER_SETTLED = 0.01  # relative change of total copper loss
MOVED = 2.0  # K. A smaller change of a temperature needs no new run
WARM = 5.0  # K above the ambient temperature from which a part without power can start to leak
WORST = 500.0  # K/W from the junction to the board. No common package has more
MOST_CELLS = 400000  # with a typed cell size
COLUMNS, SMALL, VISIBLE = 40, 1e-3, 1e-2  # the most parts whose power can change the board in the loop, the power in W from which a part counts, and from which a change gets a note
AIR = {"upright": (1.42, 1.42), "flat": (1.32, 0.59)}  # the factor of the free convection for the top and the bottom face
WAY = "pads"
LEAST_DCR = 1e-4  # ohm. The model of a coil has no smaller resistance
NEAR = 10.0  # K below the limit
LIMITS = {"R": 155.0, "D": 150.0, "Q": 150.0}  # degC, typical for the letters of the reference
IC_LIMIT = 125.0
BOUNDS = {"ambient": (-100.0, CEILING), "h": (0.1, 1e5), "copper": (1.0, 1000.0), "thickness": (0.1, 10.0),  # degC, W/m2K, um and mm
          "power": (0.0, 1e6), "ja": (0.0, 1e6), "jb": (0.0, 1e6), "jc": (0.0, 1e6), "limit": (-100.0, 1000.0), "tc": (-1.0, 1.0),
          "air": (0.1, 20.0), "plate": (-100.0, CEILING), "plate_h": (1.0, 1e5), "box": (1e-4, 100.0), "box_u": (0.1, 100.0),  # m/s, degC, W/m2K and m2
          "sink": (0.01, 1e6), "rcs": (0.0, 1e6), "jct": (0.0, 1e6)}  # K/W
SILENT = {"connector", "dnp", "open", "jumper", "testpoint"}  # the kinds of parts that take no power

Progress = Callable[[str, float], None]


@dataclass
class PartHeat:
    """The heat of one part. low and high are temperatures in degC: they differ when the thermal resistance is a typical range."""

    ref: str
    power: Optional[float] = None
    source: str = "unknown"  # of the power: simulation, typed, unknown or none
    peak: Optional[float] = None
    top: Optional[float] = None  # the highest temperature of the junction in the transient, with a thermal network
    curve: Tuple[List[float], List[float]] = ([], [])  # the time in s and the temperature of the junction
    board: Optional[float] = None
    low: Optional[float] = None
    high: Optional[float] = None
    how: str = ""  # junction, board or ""
    basis: str = ""
    typical: bool = False
    limit: Optional[float] = None
    limit_typical: bool = False
    state: str = "no data"  # ok, near limit, too hot, runaway, none (takes no power) or no data
    acts: str = ""
    notes: List[str] = field(default_factory=list)
    blind: bool = False  # only the board under the part is known, and the junction can be above the limit
    shares: List[Dict[str, Any]] = field(default_factory=list)  # who heats this part: [{"ref", "kelvin"}] or {"ref": "", "what", "kelvin"}
    sink_power: Optional[float] = None  # the W that its heatsink takes

    @property
    def margin(self) -> Optional[float]:
        return None if self.high is None or self.limit is None or self.blind else self.limit - max(self.high, self.top or self.high)


@dataclass
class HeatResult:
    """The answer for a design. state: settled, too hot, runaway or not settled."""

    state: str
    parts: Dict[str, PartHeat]
    ambient: float
    notes: List[str] = field(default_factory=list)
    unknown: List[str] = field(default_factory=list)
    blind: List[str] = field(default_factory=list)  # the parts whose junction can be too hot, but nobody knows
    runs: int = 0
    gain: float = 0.0
    assumed: Dict[str, List[str]] = field(default_factory=dict)  # cooling numbers that nobody typed, for each part, and under "" for all
    doubts: List[str] = field(default_factory=list)  # why the numbers can be wrong although the state is settled or too hot
    grid: Optional[Grid] = None
    field: Optional[thermal.Field] = None
    window: str = ""
    copper: Optional[copper_heat.CopperResult] = None
    inside: Optional[float] = None  # degC of the air in a sealed box. ambient is the air outside of it

    def faces(self) -> List[List[Optional[float]]]:
        """Return the temperature of each cell in degC for each copper layer. None is a cell outside the board."""
        if self.grid is None or self.field is None:
            return []
        air = self.ambient if self.inside is None else self.inside
        return [[round(air + r, 1) if inside else None for r, inside in zip(layer, self.grid.inside)] for layer in self.field.rise]

    def answer(self, points: int = 600) -> Dict[str, Any]:
        """Return the result as plain data. A curve gets about this number of points and keeps its peaks."""
        parts = []
        for p in self.parts.values():
            row = asdict(p)
            row.update(margin=p.margin, curve=_short(p.curve, points) if p.curve[0] else None)
            if p.sink_power is None:
                del row["sink_power"]
            parts.append(row)
        parts.sort(key=lambda r: (r["source"] == "none", r["state"] != "runaway", -(r["top"] or r["high"] or -1e9), r["ref"]))
        out = {k: getattr(self, k) for k in ("state", "ambient", "notes", "unknown", "blind", "doubts", "runs", "gain", "window")}
        if self.inside is not None:
            out["inside"] = self.inside
        g, faces = self.grid, self.faces()
        values = [v for face in faces for v in face if v is not None]
        out["parts"] = parts
        out["map"] = None if g is None or not values else {"x": g.x0, "y": g.y0, "nx": g.nx, "ny": g.ny, "cell": g.cell, "low": min(values), "high": max(values),
                                                           "layers": [{"name": n, "values": v} for n, v in zip(g.layers, faces)]}
        out["copper"] = None if self.copper is None else self.copper.answer()
        return out


def _short(curve: Tuple[List[float], List[float]], points: int) -> List[List[float]]:
    """Return fewer points of a curve: the lowest and the highest one of each piece."""
    x, y = curve
    size = max(1, math.ceil(2 * len(x) / points))
    keep = {0, len(x) - 1}
    for a in range(0, len(x), size):
        piece = range(a, min(a + size, len(x)))
        keep |= {min(piece, key=y.__getitem__), max(piece, key=y.__getitem__)}
    return [[x[i] for i in sorted(keep)], [round(y[i], 3) for i in sorted(keep)]]


@dataclass
class Loop:
    """The end of a loop."""

    state: str
    rise: List[float]
    power: List[float]
    gain: float
    runs: int
    trouble: str = ""


def iterate(power: Callable[[List[float]], List[float]], warm: Callable[[List[float]], List[float]], count: int, ceiling: float,
            first: Optional[List[float]] = None) -> Loop:
    """Find the temperatures at which the circuit and the board agree. power gives W for temperatures, warm gives temperatures for W.

    The gain is the change of the new temperature for a change of the old one, along the last step. A step is longer for a small gain above 0 and shorter
    for a gain below 0. For a gain near 1 it stays: a jump could pass the lowest solution.
    """
    t = first or warm([0.0] * count)
    last: Optional[Tuple[List[float], List[float]]] = None
    gain, cap, watts = 0.0, 1.0, [0.0] * count
    for run in range(1, STEPS + 1):
        try:
            watts = power(t)
        except Cancelled:
            raise
        except EngineError as exc:
            return Loop("not settled", t, watts, gain, run, str(exc))
        new = warm(watts)
        d = [a - b for a, b in zip(new, t)]
        size = max(map(abs, d), default=0.0)
        if last is not None:
            step = [a - b for a, b in zip(t, last[0])]
            gain = 1 + sum((a - b) * s for a, b, s in zip(d, last[1], step)) / (sum(s * s for s in step) or 1.0)
        if size < 1e-9 or run > 1 and gain < 1 and size < SETTLED * min(1.0, 1 - gain):
            return Loop("settled", new, watts, gain, run)
        if max(new) > ceiling and run > 1 and gain >= 0:
            return Loop("runaway" if gain >= 1 else "too hot", new, watts, gain, run)
        if last is not None:  # an overshoot that does not shrink makes the steps shorter for good
            turn = sum(a * b for a, b in zip(d, last[1])) < 0 and size > 0.3 * max(map(abs, last[1]))
            cap = cap * 0.5 if turn else min(1.0, cap * 1.1)
        last = t, d
        w = 1 / (1 - gain) if run > 1 and gain < 0.5 else 1.0
        w = min(w, cap) if cap < 1 else w
        t = [min(a + w * b, ceiling + 50.0) for a, b in zip(t, d)]
    return Loop("not settled", t, watts, gain, STEPS)


def _mean(wave: Wave, start: float, end: float = math.inf, square: bool = False) -> float:
    """Return the mean of the wave, or of its square, from start to end. The wave is a straight line from point to point."""
    area = span = 0.0
    for x0, x1, y0, y1 in zip(wave.x, wave.x[1:], wave.y, wave.y[1:]):
        if x1 <= start or x1 <= x0 or x0 >= end:
            continue
        slope = (y1 - y0) / (x1 - x0)
        if x1 > end:
            y1, x1 = y0 + slope * (end - x0), end
        if x0 < start:
            y0, x0 = y0 + slope * (start - x0), start
        area, span = area + (x1 - x0) * ((y0 * y0 + y0 * y1 + y1 * y1) / 3 if square else (y0 + y1) / 2), span + x1 - x0
    last = wave.y[-1] if len(wave) else 0.0
    return area / span if span else last * last if square else last


class HeatStudy:
    """Works out the heat of one project."""

    def __init__(self, sim: Simulator, project: "Project", progress: Optional[Progress] = None, cancel: Optional[threading.Event] = None,
                 analysis: Optional[Dict[str, Any]] = None, shares: bool = True):
        self.sim, self.project, self.cancel = sim, project, cancel
        self.shares = shares
        self.tell: Progress = progress or (lambda text, share: None)
        with project.lock:
            self.bench, self.models, self.design = project.bench, project.models, project.design
            self.analysis: Dict[str, Any] = dict(analysis) if analysis is not None else dict(self.bench["analysis"])
        kind = self.analysis.get("type")
        if kind not in ("op", "tran"):
            raise ValueError("The temperatures need the operating point or a transient analysis, not %s. Choose one of the two (command line: --tran STOP)." % (kind or "an unknown one"))
        self.setting: Dict[str, Any] = dict(self.bench.get("heat") or {})
        self.own: Dict[str, Dict[str, Any]] = dict(self.setting.get("parts") or {})
        self.values = _values(self.bench)
        self._bounds("heat", self.setting)
        for ref, entry in self.own.items():
            self._bounds(ref, entry)
        self.ambient = self._number(self.setting.get("ambient"), _number(self.bench["temperature"], self.values))
        self.notes: List[str] = []
        self.runs = 0
        self.by_air: List[str] = []  # the parts on the board that use RthJA
        self.others: Dict[str, float] = {}  # for these parts: the rise that the other parts bring to their place
        self.peaks: Dict[str, float] = {}
        self.networks = {ref: Foster(*map(tuple, zip(*p["pairs"]))) for ref, p in self.own.items() if p.get("pairs")}
        self.waves: Dict[str, Tuple[List[float], List[float], float]] = {}  # time, power and the start of the mean
        self.window = ""
        self.half = 0.0  # s, the whole periods in one half of the time for the mean. 0: the run has no periods to compare
        self.short = False  # the run has less than 4 periods, too few to compare
        self.drift: Optional[Tuple[str, float, float]] = None  # the part whose power still changed in the last run, and its power in both halves
        self.acts: Dict[str, str] = {}
        self.slopes = {ref: self._number(p["tc"], 0.0) for ref, p in self.own.items() if p.get("tc") not in (None, "")}
        self.typed = {ref: self._number(p["power"], 0.0) for ref, p in self.own.items() if p.get("power") not in (None, "")}
        self.traces = self.setting.get("traces") is not False
        self.copper_pads: Dict[str, str] = dict(self.setting.get("pads") or {})
        self.copper_snap: Optional[copper_heat.NetSnapshot] = None
        self.copper_loss: Optional[Dict[Tuple[int, float, float], float]] = None
        self.copper_result: Optional[copper_heat.CopperResult] = None
        self.solved_loss: Optional[Dict[Tuple[int, float, float], float]] = None  # the copper loss in the last field of the board
        self.cold: Dict[str, float] = {}  # the power at the first run of the circuit
        self._started = time.monotonic()
        self.paths: Dict[str, Tuple[str, Optional[Range], str]] = {}
        self.cooling = Cooling(self)
        self.last: Tuple[Dict[str, float], thermal.HFunc, thermal.HFunc] = {}, thermal.h_const(0.0), thermal.h_const(0.0)  # power and faces of the answer

    def _number(self, value: Any, default: float) -> float:
        return default if value is None or value == "" else _number(value, self.values)

    def _bounds(self, name: str, entry: Mapping[str, Any]) -> None:
        for key, (low, high) in BOUNDS.items():
            if entry.get(key) in (None, ""):
                continue
            try:
                value = self._number(entry[key], 0.0)
            except ExprError as exc:
                raise ExprError("%s: %s: %s" % (name, key, exc)) from exc
            if key == "ja" and value <= 0:
                raise ValueError("%s: RthJA must be above 0. Leave blank for auto." % name)
            if not low <= value <= high:
                raise ValueError("%s: %s must be between %g and %g" % (name, key, low, high))

    # ---- power ---------------------------------------------------------------------------------------------------------------

    def _circuit(self, temperatures: Mapping[str, float]) -> Dict[str, Optional[float]]:
        """Run the circuit with these temperatures. Return the power of each part. None is a power without a defined value."""
        self.runs += 1
        heat = (temperatures, self.slopes)
        analysis = self.analysis
        out: Dict[str, Optional[float]] = {}
        if analysis["type"] != "tran":
            point = operating_point(self.sim, self.project, cancel=self.cancel, heat=heat)
            self.acts = dict(point.result.deck.acts)
            out = {ref: None if ref in point.unsure else watts for ref, watts in point.powers.items()}
            self.window = "at the operating point"
            if self.traces:
                self.copper_snap = copper_heat.snapshot(point.result, cancel=self.cancel)
        else:
            refs = [r for r, m in self.models.items() if m.write is not None]
            result = self.sim.run(self.project, analysis, ["P(%s)" % r for r in refs], cancel=self.cancel, heat=heat)
            try:
                if not result.ok:
                    raise EngineError("the transient did not reach its end, so it gives no mean power")
                self.acts = dict(result.deck.acts)
                x = result.axis()[1]
                start = self._window(x[0], x[-1])
                for ref in refs:
                    try:
                        wave, r = self._loss(result, ref)
                        out[ref] = _mean(wave, start) if r is None else r * _mean(wave, start, square=True)
                        watts = wave.y if r is None else [r * i * i for i in wave.y]
                        self.peaks[ref] = max(y for t, y in zip(wave.x, watts) if t >= start)
                        if ref in self.networks:
                            self.waves[ref] = list(wave.x), list(watts), start
                    except ExprError:
                        out[ref] = None
                self.drift = self._drift(result, out, start, x[-1])
                if self.traces:
                    self.copper_snap = copper_heat.snapshot(result, start, self.cancel)
            finally:
                result.run.close()
        return {ref: None if w is None else max(0.0, w) for ref, w in out.items()}

    def _loss(self, result: Result, ref: str) -> Tuple[Wave, Optional[float]]:
        """Return the power of a part, or the current and the resistance of a coil or a capacitor.

        The power of these two is mostly energy that they store and give back. In a run that is not settled, its mean is not zero and looks like heat.
        """
        m = self.models[ref]
        name = {"C": "ESR", "L": "DCR"}.get(m.kind)
        if name is None or set(m.params) != {m.kind, name}:
            return result.trace("P(%s)" % ref), None
        r = m.p(name) / m.count
        return result.trace("I(%s)" % ref), r if m.kind == "C" or m.element else max(r, LEAST_DCR)

    def _drift(self, result: Result, found: Mapping[str, Optional[float]], start: float, end: float) -> Optional[Tuple[str, float, float]]:
        """Compare the first and the last periods of the time for the mean. Return the part whose power changed the most, when that counts."""
        watts = {ref: w for ref, w in found.items() if w is not None and w > 0 and ref not in self.typed}
        least, worst = max(VISIBLE, 0.1 * sum(watts.values())), None
        for ref in (r for r, w in watts.items() if w >= least and self.half):
            wave, r = self._loss(result, ref)
            a, b = (_mean(wave, t, t + self.half, r is not None) * (1.0 if r is None else r) for t in (start, end - self.half))
            if abs(b - a) > 0.1 * max(abs(a), abs(b)) and (worst is None or abs(b - a) > abs(worst[2] - worst[1])):
                worst = ref, a, b
        return worst

    def _window(self, first: float, end: float) -> float:
        """Return the start of the time for the mean: the last whole periods when the generators have one period, else the whole run."""
        self.half = 0.0
        self.short = False
        waves = [s for s in self.bench["sources"] if s.get("on", True) and s["type"] == "generator" and s.get("shape") not in ("dc", "pwl", "csv")]
        periods = {1 / f for f in (self._number(s.get("frequency"), 0.0) for s in waves) if f > 0}
        if len(periods) == 1:
            period = periods.pop()
            count = math.floor((end - first) / 2 / period + 1e-6)
            self.short = count < 2
            if count >= 1:
                self.window = "mean of the last %d periods" % count
                self.half = count // 2 * period
                return end - count * period
        self.window = "mean of the whole run"
        return first

    # ---- paths of the heat ---------------------------------------------------------------------------------------------------

    def _in_air(self, ref: str) -> str:
        """Return "standing" for a part that gives no heat to the board, "lying" for one with its tab on the board but not soldered, else an empty text."""
        footprint = self.design.components[ref].footprint
        known = typical(footprint)
        if known is None or known.ja is None or "free air" not in known.ja.note:
            return ""
        return "lying" if "tabdown" in footprint.lower() else "standing"

    def _path(self, ref: str, on_board: bool) -> Tuple[str, Optional[Range], str]:
        """Return the way from the part to the reference (board or air), its thermal resistance and what it is based on."""
        own, known = self.own.get(ref, {}), typical(self.design.components[ref].footprint)

        def mine(key: str) -> Optional[Range]:
            value = own.get(key)
            if value in (None, ""):
                return None
            k = self._number(value, 0.0)
            return Range(k, k, "typed")

        place = self._in_air(ref)
        on_board = on_board and place != "standing"
        # A part with an exposed pad or a tab gives its heat to the board there. RthJB then counts a part of the board twice.
        order = (("jb", "RthJB"), ("jc", "RthJC"))
        if known is not None:
            order = order[::-1] if known.jc and not place else order[:1]
        if on_board:
            for key, name in order:
                found = mine(key)
                if found:
                    return "board", found, name + " typed"
            if ref in self.networks and not place:
                total = self.networks[ref].total()
                if known is not None and not known.jc and known.jb and total < known.jb.high:  # the network ends at the case, but the heat leaves through the pins
                    return "board", known.jb, "typical RthJB, %s: %s" % (known.package, known.jb.source)
                return "board", Range(total, total, "typed"), "thermal network typed"
        found = mine("ja")
        if found:
            return "air", found, "RthJA typed"
        on_board = on_board and not place  # the footprint of a lying part has no copper under the tab, so RthJA is the only typical value that fits
        if known is not None and on_board:
            for key, name in order:
                value: Optional[Range] = getattr(known, key)
                if value:
                    return "board", value, "typical %s, %s: %s" % (name, known.package, value.source)
        if on_board:
            return "board", None, "board under the part"
        if known is not None and known.ja:
            return "air", known.ja, "typical RthJA, %s: %s" % (known.package, known.ja.source)
        return "", None, "no thermal resistance. Enter RthJA"

    # ---- the study -----------------------------------------------------------------------------------------------------------

    def run(self) -> HeatResult:
        result = self._once() if self.cooling.box is None else self.cooling.enclose(self._once, CEILING)
        if self.shares:
            try:
                self._who_heats(result)
            except thermal.Cancelled as exc:
                raise Cancelled("cancelled") from exc
        self.tell("Done", 1.0)
        return result

    def _once(self) -> HeatResult:
        self.tell("Circuit at the ambient temperature", 0.0)
        cold = {ref: self.ambient for ref, m in self.models.items() if m.write is not None}
        power = self._power(self._circuit(cold))
        try:
            return self._work(power)
        except thermal.Cancelled as exc:
            raise Cancelled("cancelled") from exc

    def _power(self, found: Mapping[str, Optional[float]]) -> Dict[str, float]:
        out = {ref: w for ref, w in found.items() if w is not None}
        out.update(self.typed)
        return out

    def _faces(self, grid: Optional[Grid]) -> Tuple[thermal.HFunc, thermal.HFunc]:
        board = None if grid is None else self.board
        h, forced = self.setting.get("h"), self.cooling.forced(board)
        if h not in (None, ""):
            both = thermal.h_const(self._number(h, 10.0))
            return self.cooling.faces(both, both, board)
        top, bottom = AIR[self.setting.get("position") or "upright"]
        return self.cooling.faces(thermal.h_air(self.ambient, c=top, forced=forced), thermal.h_air(self.ambient, c=bottom, forced=forced), board)

    def _grid(self) -> Optional[Grid]:
        board = self.project.board()
        if board is None:
            self.notes.append("The project has no board file. The temperatures use RthJA only.")
            return None
        cell = self.setting.get("cell")
        size = Grid.auto_cell(board) if cell in (None, "", "auto") else float(cell)
        if cell not in (None, "", "auto") and Grid.cells(board, size) > MOST_CELLS:
            raise ValueError("heat: a cell of %g mm gives too many cells for this board. Choose a larger cell" % size)
        given = {k: None if self.setting.get(k) in (None, "") else self._number(self.setting[k], 0.0) for k in ("copper", "thickness")}
        self.board, self.settings = board, Settings(cell=size, copper=None if given["copper"] is None else given["copper"] / 1000, thickness=given["thickness"])
        return Grid(board, self.settings, lambda x: self.tell("Copper of the board", 0.05 + 0.1 * x), self.cancel)

    def _work(self, power: Dict[str, float]) -> HeatResult:
        grid = self._grid()
        sources: Dict[str, bool] = {}  # for each part with a path: is it on the board
        for ref in self.design.components:
            try:
                sources[ref] = grid is not None and bool(grid.source(ref, WAY))
            except GridError:
                sources[ref] = False
        paths = self.paths = {ref: self._path(ref, on) for ref, on in sources.items()}
        self.cooling.paths(paths)
        self.on_board = [r for r, on in sources.items() if on and self._in_air(r) != "standing"]
        self.by_air = [r for r in self.on_board if paths[r][0] == "air"]
        top, bottom = self._faces(grid)
        use_copper = self.traces and grid is not None and self.copper_snap is not None
        if use_copper:
            self.copper_result = copper_heat.solve_copper(
                self.board, self.design, self.models, self.copper_snap,  # type: ignore[arg-type]
                settings=self.settings, pads=self.copper_pads,
                temperature=lambda _li, _x, _y: self.ambient,
                cancel=self.cancel,
                tell=lambda text: self.tell(text, 0.14),
            )
            self.copper_loss = self.copper_result.loss_map or None
        turns = COPPER_TURNS if use_copper and self.copper_loss else 1
        base: Optional[thermal.Field] = None
        loop = Loop("settled", [], [], 0.0, 0)
        acting: List[str] = []
        moved = 0.0
        told = len(self.notes)
        self.cold = dict(power)
        seen: Dict[Tuple[int, float, float], float] = {}  # the temperature of each place at the last solution of the copper. The first one was at the ambient
        solved = self.copper_snap  # the currents of that solution
        for cturn in range(turns):
            del self.notes[told:]  # each turn tells its own notes again
            base, loop, power, acting = self._study_turn(power, paths, grid, base, top, bottom)
            if not (use_copper and self.copper_loss and grid is not None and base is not None and self.copper_snap is not None and self.copper_result is not None):
                break
            temp_fn = lambda li, x, y, _g=grid, _b=base: self.ambient + _g.at(li, x, y, _b)  # noqa: E731
            now = {place: temp_fn(*place) for place in self.copper_loss}
            hot_cu = max(now.values(), default=self.ambient)
            if hot_cu > CEILING:
                self.copper_result.state = "too hot"
                self.copper_result.turns = cturn + 1
                self.notes.append("The copper reached %.0f degC (above %.0f degC). Stopped updating copper loss." % (hot_cu, CEILING))
                break
            if loop.state in ("runaway", "too hot"):
                self.copper_result.turns = cturn + 1
                self.copper_result.state = "not settled"
                self.notes.append("The copper loss is the one before the parts got too hot. The real loss is higher.")
                break
            assert solved is not None
            if ALPHA * max(abs(t - seen.get(place, self.ambient)) for place, t in now.items()) + 2 * copper_heat.moved(solved, self.copper_snap) < COPPER_SETTLED:
                self.copper_result.turns = cturn + 1  # the loss is the resistance times the square of the current: it changes by less than this
                self.copper_result.state = "settled"
                break
            seen, solved, prev_loss = now, self.copper_snap, self.copper_result.loss
            self.copper_result = copper_heat.solve_copper(
                self.board, self.design, self.models, self.copper_snap,
                settings=self.settings, pads=self.copper_pads,
                temperature=temp_fn,
                cancel=self.cancel,
                tell=lambda text: self.tell(text, 0.65),
            )
            self.copper_result.turns = cturn + 1
            self.copper_loss = self.copper_result.loss_map or None
            moved = abs(self.copper_result.loss - prev_loss) / max(abs(self.copper_result.loss), abs(prev_loss), 1e-12)
            if moved < COPPER_SETTLED:
                self.copper_result.state = "settled"
                break
        else:
            if use_copper and self.copper_result is not None and moved >= COPPER_SETTLED:
                self.copper_result.state = "not settled"
                self.notes.append("The copper loss still moved by %.1f %% after %d runs." % (100.0 * moved, COPPER_TURNS))
        return self._answer(loop, power, paths, grid, base, top, bottom, dict(zip(acting, loop.rise)))

    def _study_turn(self, power: Dict[str, float], paths: Mapping[str, Tuple[str, Optional[Range], str]], grid: Optional[Grid],
                    base: Optional[thermal.Field], top: thermal.HFunc, bottom: thermal.HFunc) -> Tuple[Optional[thermal.Field], Loop, Dict[str, float], List[str]]:
        base = self._solve(grid, power, top, bottom, base)
        loop = Loop("settled", [], [], 0.0, 0)
        hot = {ref: self._at(ref, paths[ref], grid, base, power) for ref in paths}
        able = [r for r, why in self.acts.items() if not why and r in power and paths[r][0]]
        acting = [r for r in able if power[r] >= SMALL]
        leaky = [r for r in able if power[r] < SMALL and (hot[r] or self.ambient) - self.ambient > WARM]
        if leaky and self.analysis["type"] != "tran":  # does the heat of the other parts wake them up?
            self.tell("Circuit at the new temperatures", 0.45)
            snap = self.copper_snap
            warm = self._power(self._circuit(_known(hot, self.ambient)))
            self.copper_snap = snap  # this run is only a trial: the answer keeps the power and the currents of one run
            leaky = [r for r in leaky if warm.get(r, 0.0) >= SMALL]
        acting = sorted(acting + leaky, key=lambda r: -power[r])
        if len(acting) > COLUMNS:
            self.notes.append("The heat acts on %d parts. The loop uses the %d with the most power." % (len(acting), COLUMNS))
            acting = acting[:COLUMNS]
        if self.analysis["type"] == "tran":
            if acting:
                loop, power, base = self._again(acting, power, paths, grid, base, top, bottom, hot)
        elif acting:
            for turn in range(2):
                loop, power = self._loop(acting, power, paths, grid, base, top, bottom, hot)
                if loop.state in ("runaway", "not settled") or max(loop.rise, default=0.0) > CEILING:
                    break
                before = dict(zip(acting, loop.rise))
                base = self._solve(grid, power, top, bottom, base)
                hot = {ref: self._at(ref, paths[ref], grid, base, power) for ref in paths}
                if all(abs((hot[r] or 0.0) - before[r]) <= 2.0 for r in acting):
                    break
        return base, loop, power, acting

    def _again(self, acting: Sequence[str], power: Dict[str, float], paths: Mapping[str, Tuple[str, Optional[Range], str]], grid: Optional[Grid], base: Optional[thermal.Field],
               top: thermal.HFunc, bottom: thermal.HFunc, hot: Dict[str, Optional[float]]) -> Tuple[Loop, Dict[str, float], Optional[thermal.Field]]:
        """Run the transient again with the new temperatures until they stay."""
        cold, step, state = self.cold, 0.0, "not settled"
        for turn in range(TURNS):
            self.tell("Transient with the new temperatures, run %d" % (turn + 2), 0.6)
            power = self._power(self._circuit(_known(hot, self.ambient)))
            base = self._solve(grid, power, top, bottom, base)
            new = {ref: self._at(ref, paths[ref], grid, base, power) for ref in paths}
            last, step = step, max(abs((new[r] or self.ambient) - (hot[r] or self.ambient)) for r in acting)
            hot = new
            if step <= MOVED:
                state = "settled"
                break
            if max(hot[r] or self.ambient for r in acting) > CEILING:
                state = "runaway" if turn and step >= last else "too hot"
                if state == "runaway" or turn:
                    break
        moved = [r for r in acting if max(cold.get(r, 0.0), power.get(r, 0.0)) >= VISIBLE and abs(cold.get(r, 0.0) - power.get(r, 0.0)) > 0.1 * power.get(r, 0.0)]
        if moved:
            self.notes.append("The power of %s moved by more than 10 %% when the parts got warm. The table shows the last run." % ", ".join(moved[:6]))
        if state == "not settled":
            self.notes.append("The temperatures still changed by %.0f K after %d runs of the transient." % (step, TURNS + 1))
        return Loop(state, [hot[r] or self.ambient for r in acting], [power.get(r, 0.0) for r in acting], 0.0, self.runs), power, base

    def _solve(self, grid: Optional[Grid], power: Mapping[str, float], top: thermal.HFunc, bottom: thermal.HFunc, last: Optional[thermal.Field]) -> Optional[thermal.Field]:
        if self.cooling.sinks:
            return self.cooling.share(grid, power, top, bottom, last)
        return self._solve_board(grid, power, top, bottom, last)

    def _board_power(self, power: Mapping[str, float]) -> Dict[str, float]:
        """Return the W of each part that go into the board or its RthJA: its power less what its heatsink takes."""
        sunk = self.cooling.sunk
        return {r: power.get(r, 0.0) - sunk.get(r, 0.0) for r in self.on_board if power.get(r) or r in sunk}

    def _solve_board(self, grid: Optional[Grid], power: Mapping[str, float], top: thermal.HFunc, bottom: thermal.HFunc, last: Optional[thermal.Field]) -> Optional[thermal.Field]:
        if grid is None:
            return None
        watts = self._board_power(power)
        extra = self.solved_loss = self.copper_loss if self.traces else None
        base = thermal.solve(self.cooling.source(grid.problem(watts, WAY, extra=extra)), top, bottom, start=last.rise if last else None,
                             progress=lambda x: self.tell("Heat in the board", 0.15 + 0.3 * x), cancel=self.cancel)
        self.others = {}
        warm = [r for r in self.by_air if abs(watts.get(r, 0.0)) >= SMALL]
        if warm:
            solver = self._linear(grid, base, top, bottom)
            for r in warm:
                self._stop()
                own = thermal.respond(solver, [grid.heat({r: watts[r]}, WAY)])[0]
                self.others[r] = max(0.0, grid.under(r, base) - grid.under(r, own))
        return base

    def _stop(self) -> None:
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("cancelled")

    @staticmethod
    def _linear(grid: Grid, base: thermal.Field, top: thermal.HFunc, bottom: thermal.HFunc) -> thermal.Solver:
        """Return a solver in which the loss of each cell stays as in the field base. The heat of the parts then adds up."""
        solver = thermal.Solver(grid.problem({}, WAY))
        solver.set_loss([a * top(v) for a, v in zip(grid.area, base.rise[0])], [a * bottom(v) for a, v in zip(grid.area, base.rise[-1])])
        return solver

    def _at(self, ref: str, path: Tuple[str, Optional[Range], str], grid: Optional[Grid], base: Optional[thermal.Field], power: Mapping[str, float],
            low: bool = False) -> Optional[float]:
        """Return the temperature of a part. A typical range gives its hot end, or its cold end with low."""
        way, k, _ = path
        watts = power.get(ref)
        if watts is not None:
            watts -= self.cooling.sunk.get(ref, 0.0)
        own = (k.low if low else k.high) if k else 0.0
        if way == "board" and grid is not None and base is not None:
            return self.ambient + grid.under(ref, base) + own * (watts or 0.0)
        if way != "air" or watts is None:
            return None
        air = self.ambient + own * watts
        if grid is not None and base is not None and ref in self.on_board:  # RthJA knows nothing of the other parts on the board
            board = grid.under(ref, base)
            return max(air + self.others.get(ref, board), self.ambient + board)
        return air

    def _loop(self, acting: Sequence[str], power: Dict[str, float], paths: Mapping[str, Tuple[str, Optional[Range], str]], grid: Optional[Grid],
              base: Optional[thermal.Field], top: thermal.HFunc, bottom: thermal.HFunc, hot: Mapping[str, Optional[float]]) -> Tuple[Loop, Dict[str, float]]:
        """Run the loop around a solved board. The board is linear in it: the loss of each cell stays as in the field base."""
        index = list(acting) + [r for r in self.cooling.sunk if r not in acting]  # a heatsink makes its part change with every temperature
        n = len(index)
        matrix = [[0.0] * n for _ in range(n)]
        columns = [j for j, r in enumerate(index) if r in self.on_board]
        if grid is not None and base is not None and columns:
            solver = self._linear(grid, base, top, bottom)
            for done, j in enumerate(columns):
                self.tell("Heat from part to part", 0.45 + 0.2 * done / len(columns))
                self._stop()
                answer = thermal.respond(solver, [grid.heat({index[j]: 1.0}, WAY)])[0]
                for i, r in enumerate(index):
                    if paths[r][0] == "board" or i != j and r in self.by_air:
                        matrix[i][j] = grid.under(r, answer)
        for i, r in enumerate(index):
            k = paths[r][1]
            matrix[i][i] += k.high if k else 0.0
        into = [power[r] - self.cooling.sunk.get(r, 0.0) for r in index]
        fixed = [(hot[r] or self.ambient) - sum(a * p for a, p in zip(row, into)) for r, row in zip(index, matrix)]
        board = self.cooling.closed(index, matrix, fixed)
        if max(board([0.0] * n)) > CEILING:  # the other parts alone make it too hot, so the loop has nothing to add
            return Loop("too hot", [hot[r] or self.ambient for r in acting], [power[r] for r in acting], 0.0, 0), power
        others = _known(hot, self.ambient)
        latest = dict(power)

        def circuit(t: List[float]) -> List[float]:
            nonlocal latest
            self.tell("Circuit and heat, run %d" % (self.runs + 1), 0.7)
            latest = self._power(self._circuit({**others, **dict(zip(index, t))}))
            return [latest.get(r, 0.0) for r in index]

        return iterate(circuit, board, n, CEILING), latest

    def _answer(self, loop: Loop, power: Mapping[str, float], paths: Mapping[str, Tuple[str, Optional[Range], str]], grid: Optional[Grid],
                base: Optional[thermal.Field], top: thermal.HFunc, bottom: thermal.HFunc, looped: Mapping[str, float]) -> HeatResult:
        parts: Dict[str, PartHeat] = {}
        failed = loop.state != "settled"
        away = {r for r, t in looped.items() if t > CEILING or t == max(looped.values())} if loop.state == "runaway" else set()
        for ref, comp in self.design.components.items():
            m, own = self.models.get(ref), self.own.get(ref, {})
            p = parts[ref] = PartHeat(ref, basis=paths[ref][2], acts=self.acts.get(ref, "the part has no model"))
            p.power, p.source = power.get(ref), "typed" if ref in self.typed else "simulation" if ref in power else "unknown"
            if p.power is None and m is not None and (m.kind in SILENT or m.kind == "excluded" and len(comp.pins) < 2):
                p.source = "none"
            way, k, _ = paths[ref]
            p.typical = k is not None and k.source != "typed"
            p.low, p.high = (self._at(ref, paths[ref], grid, base, power, low) for low in (True, False))
            if ref in self.cooling.sunk and p.low is not None:
                p.low = self.cooling.low(ref, p.low)
            if failed and ref in looped:
                p.low = p.high = None if loop.state == "runaway" else looped[ref]
            if ref in self.cooling.sinks and p.power is not None and p.high is not None:
                p.sink_power = (p.high - self.ambient) / self.cooling.sinks[ref].high
            if (way == "board" or ref in self.on_board) and grid is not None and base is not None:
                p.board = self.ambient + grid.under(ref, base)
            p.how = "" if p.high is None else "junction" if k is not None else "board"
            p.limit_typical = own.get("limit") in (None, "")
            default_limit = LIMITS["R"] if m is not None and m.kind == "R" else LIMITS.get(comp.prefix, IC_LIMIT)
            p.limit = self._number(own.get("limit"), default_limit)
            p.peak = None if ref in self.typed else self.peaks.get(ref)
            if ref in self.waves and p.high is not None and ref not in self.typed:
                self._curve(p, ref)
            elif p.peak is not None and p.power and p.peak > 3 * p.power and p.power >= SMALL:
                p.notes.append("The peak power is %.0f times the mean. The junction can be hotter than shown for a short time." % (p.peak / p.power))
            if p.how == "board" and (p.power or 0.0) >= SMALL:
                p.notes.append("This is the board under the part. The junction is hotter. Enter RthJB.")
                p.blind = 0 <= (p.margin or 0.0) < WORST * (p.power or 0.0)
            elif not way and (p.power or 0.0) >= SMALL and self.ambient + WORST * (p.power or 0.0) > p.limit:
                p.notes.append("The part has a power but no thermal resistance. Enter RthJA.")
                p.blind = True
            if self.others.get(ref, 0.0) >= 1.0:
                p.notes.append("RthJA knows nothing of the other parts. They add %.0f K here." % self.others[ref])
            if way == "air" and k is not None and p.power is not None and not failed and grid is not None and base is not None and ref in self.on_board:
                watts = p.power - self.cooling.sunk.get(ref, 0.0)
                board = grid.under(ref, base)
                floor = self.ambient + board
                other = self.others.get(ref, board)
                clamped = []
                if floor > self.ambient + k.low * watts + other:
                    clamped.append("lower")
                if floor > self.ambient + k.high * watts + other:
                    clamped.append("upper")
                if clamped:
                    ends = "both ends" if len(clamped) == 2 else "the %s end" % clamped[0]
                    p.notes.append("Board under this part is %.1f °C; it sets %s of the reported range instead of the RthJA estimate." % (floor, ends))
            place = self._in_air(ref)
            if ref in self.networks and (way == "board" and p.typical or place == "lying"):
                p.notes.append("The thermal network ends at the case, so it counts for the pulses only.")
            if place == "lying" and way == "air" and p.typical and (p.power or 0.0) >= SMALL:
                p.notes.append("The tab lies on the board, but the footprint has no copper for it. With the tab on copper, the part is cooler. Enter RthJB then.")
            board_jc = own.get("jc") not in (None, "") and ref not in self.cooling.jc  # a RthJC that no heatsink uses
            if place == "standing" and (ref in self.networks or own.get("jb") not in (None, "") or board_jc):
                p.notes.append("This part stands in the air, so its temperature comes from RthJA. RthJB and RthJC do not count here.")
            elif (way == "board" or place == "lying") and board_jc and "RthJC" not in p.basis:
                p.notes.append("RthJC does not count here: this package gives its heat to the board through its pins. Enter RthJB.")
            if p.source == "none":
                p.state = "none"
            if p.source == "unknown":
                p.notes.append("The power is unknown. Enter it.")
            elif ref in away:
                p.state = "runaway"
            elif p.margin is not None and p.source != "none":
                p.state = "too hot" if p.margin < 0 else "near limit" if p.margin < NEAR else "ok"
        unknown = sorted(r for r, p in parts.items() if p.source == "unknown")
        if unknown:
            self.notes.append("Partial result: %d parts have an unknown power." % len(unknown))
        blind = sorted(r for r, p in parts.items() if p.blind)
        if blind:
            self.notes.append("%s can be too hot: the thermal resistance is not known. Enter RthJB or RthJA." % ", ".join(blind[:6]))
        if loop.trouble:
            self.notes.append("The circuit stopped in the loop: %s" % loop.trouble)
        if self.copper_result is not None:
            for text in self.copper_result.notes:
                if text not in self.notes:
                    self.notes.append(text)
        doubts = []
        if self.drift is not None:
            self.notes.append("The circuit did not settle in this run: the power of %s still changed from %s to %s. Make the run longer." % (
                self.drift[0], with_unit(self.drift[1], "W", 3), with_unit(self.drift[2], "W", 3)))
            doubts.append("the circuit did not settle in the run")
        elif self.short:
            self.notes.append("The run has less than 4 periods of the generator, so KiSpice cannot check that the circuit settled. Make the run longer.")
            doubts.append("the run is too short to check that the circuit settled")
        if grid is not None and base is not None:
            self.notes += [n for n in grid.notes if n not in self.notes]
            if not base.settled or abs(base.balance) > 1e-3:
                self.notes.append("The heat of the board did not settle. Do not use these numbers.")
                doubts.append("the heat of the board did not settle")
            self._second(grid, base, power, top, bottom)
        cop_state = self.copper_result.state if self.copper_result is not None else "settled"
        if cop_state == "too hot":
            doubts.append("the copper got too hot, so its loss is higher than here")
        if cop_state == "too hot" and loop.state != "runaway":
            state = "too hot"
        elif failed:
            state = loop.state
        elif cop_state == "not settled" or self.cooling.unsettled:
            state = "not settled"
        else:
            state = "too hot" if any(p.state == "too hot" for p in parts.values()) else "settled"
        self.last = power, top, bottom
        return HeatResult(state, parts, self.ambient, self.notes, unknown, blind, self.runs, loop.gain, self.cooling.assumed(grid is not None), doubts,
                          grid, base, self.window, self.copper_result)

    def _who_heats(self, result: HeatResult) -> None:
        """Give each of the hottest parts its shares."""
        grid, base = result.grid, result.field
        if grid is None or base is None or result.state in ("runaway", "not settled") or self.cooling.beyond:
            return
        self.tell("Heat shares", 0.95)
        power, top, bottom = self.last
        budget = max(heat_shares.MIN_BUDGET, heat_shares.SHARE_BUDGET * (time.monotonic() - self._started))
        heat_shares.fill(result.parts, self.paths, self.on_board, self.others, {**power, **self._board_power(power)}, grid, self._linear(grid, base, top, bottom),
                         extra=self.solved_loss, way=WAY, notes=result.notes, cancel=self.cancel, budget=budget,
                         plate=self.cooling.plate_heat(grid.area), box=0.0 if result.inside is None else result.inside - result.ambient)

    def _curve(self, p: PartHeat, ref: str) -> None:
        """Work out the temperature of the junction over the time. The run counts as a part of a longer, steady operation: its mean is already in p.high."""
        x, y, start = self.waves[ref]
        mean, middle = p.power or 0.0, p.high or 0.0
        rise = self.networks[ref].rise(x, [w - mean for w in y])
        p.curve = x, [middle + r for r in rise]
        p.top = max((t for a, t in zip(x, p.curve[1]) if a >= start), default=None)

    def _second(self, grid: Grid, base: thermal.Field, power: Mapping[str, float], top: thermal.HFunc, bottom: thermal.HFunc) -> None:
        """Compare with a grid of twice the cell. A good balance of the energy does not show a wrong field, but this does."""
        self.tell("Check with a second grid", 0.9)
        s = self.settings
        other = Grid(self.board, Settings(cell=2 * s.cell, copper=s.copper, thickness=s.thickness), cancel=self.cancel)
        watts = self._board_power(power)
        coarse = thermal.solve(self.cooling.source(other.problem(watts, WAY, extra=self.solved_loss)), top, bottom, cancel=self.cancel)
        bad = []
        for ref in watts:
            a, b = grid.under(ref, base), other.under(ref, coarse)
            if abs(a - b) > 2.0 and abs(a - b) > 0.1 * abs(a):
                bad.append(ref)
        if bad:
            self.notes.append("The temperature at %s depends on the cell size. Choose a smaller cell." % ", ".join(bad[:6]))


def _known(hot: Mapping[str, Optional[float]], ambient: float) -> Dict[str, float]:
    return {r: ambient if t is None else min(t, CEILING) for r, t in hot.items()}


def _values(bench: Dict[str, Any]) -> Dict[str, float]:
    from ..bench import values

    return values(bench)


def _number(value: Any, known: Mapping[str, float]) -> float:
    from ..expr import number

    return number(value, dict(known))


def work_out(sim: Simulator, project: "Project", progress: Optional[Progress] = None, cancel: Optional[threading.Event] = None,
             analysis: Optional[Dict[str, Any]] = None, shares: bool = True) -> HeatResult:
    """Work out the heat of a project with the settings of its bench, or another analysis."""
    return HeatStudy(sim, project, progress, cancel, analysis, shares=shares).run()
