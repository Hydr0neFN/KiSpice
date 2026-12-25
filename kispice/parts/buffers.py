"""Turn the measured data of an IBIS buffer into a circuit for ngspice.

An output has two transistors. The IBIS file gives the current of each one when it is on, and the voltage of the pin during an edge with known loads.
From these voltages comes the strength of both transistors at each moment of an edge, from 0 (off) to 1 (on).
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .ibis import Buffer, Wave, curve, of_corner
from .rational import num

Points = List[Tuple[float, float]]
TYPICAL, SLOW, FAST = 0, 1, 2
_STEPS = 100  # of an edge, next to the times of the file
_WEAK = 0.02  # the weight of "one transistor takes over from the other" against the measured voltages
RUNS = "V(run)*time>0"  # true in a transient. The node run has 0 V in the other analyses, where time can be the value of the sweep
_LEAST, _MOST = -0.5, 1.5  # the strength of a transistor. Values outside 0 to 1 stand for the charge that its gate moves to the output
_SETTLED, _STILL = 0.05, 0.01  # how far a strength is from its last value when an edge has settled, and when it is over


class Curve:
    """A current over a voltage, with straight lines between the points and beyond the ends."""

    def __init__(self, points: Points):
        self.x, self.y = [p[0] for p in points], [p[1] for p in points]

    def __call__(self, v: float) -> float:
        if len(self.x) < 2:
            return self.y[0] if self.y else 0.0
        i = min(max(bisect_right(self.x, v), 1), len(self.x) - 1)
        x0, y0 = self.x[i - 1], self.y[i - 1]
        return y0 + (self.y[i] - y0) * (v - x0) / (self.x[i] - x0)


def thin(points: Points, allowed: Callable[[float], float]) -> Points:
    """Leave out the points that a straight line between their neighbours replaces. allowed gives the largest error for a value."""
    if len(points) < 3:
        return points
    keep = {0, len(points) - 1}
    todo = [(0, len(points) - 1)]
    while todo:
        a, b = todo.pop()
        (xa, ya), (xb, yb) = points[a], points[b]
        worst, at = 1.0, 0
        for i in range(a + 1, b):
            x, y = points[i]
            error = abs(ya + (yb - ya) * (x - xa) / (xb - xa) - y) / allowed(y)
            if error > worst:
                worst, at = error, i
        if at:
            keep.add(at)
            todo += [(a, at), (at, b)]
    return [points[i] for i in sorted(keep)]


@dataclass
class Edge:
    """The strength of both transistors during an edge. The edge settles in this many seconds: the time of the points runs from 0 to 1, and on to the end of the edge."""

    seconds: float
    up: Points
    down: Points

    @property
    def end(self) -> float:
        return self.up[-1][0]


@dataclass
class Data:
    """A buffer for one corner: currents into the pin over the voltage, and the two edges."""

    supply: float
    c_comp: float
    refs: Dict[str, float]
    curves: Dict[str, Points]
    rise: Edge
    fall: Edge
    begin: float = 0.0  # the time in the tables of the file at which both edges start
    delay: float = 0.0  # from the start of an edge until the output passes the middle, as the mean of both edges
    ecl: bool = False
    notes: List[str] = field(default_factory=list)
    ends: Dict[str, float] = field(default_factory=dict)  # the parts of a terminator: rgnd, rpower, rac and cac


def _straight(seconds: float, rising: bool) -> Edge:
    up = [(0.0, 0.0), (1.0, 1.0)] if rising else [(0.0, 1.0), (1.0, 0.0)]
    return Edge(seconds, up, [(t, 1.0 - k) for t, k in up])


def _window(points: Points) -> Tuple[float, float]:
    """Return the times between which the voltage changes."""
    first, last = points[0][1], points[-1][1]
    small = 0.005 * (max(v for _, v in points) - min(v for _, v in points))
    begin = next((points[i - 1][0] for i, (_, v) in enumerate(points) if i and abs(v - first) > small), points[0][0])
    end = next((points[i + 1][0] for i in range(len(points) - 2, -1, -1) if abs(points[i][1] - last) > small), points[-1][0])
    return begin, end


def _solve(rows: Sequence[Tuple[float, float, float]], both: bool, only_up: bool, guess: float) -> Tuple[float, float]:
    """Return the strength of the pullup and of the pulldown from equations: strength times current of both transistors = current of the load.

    The method is least squares. The weak rows keep the result usual where the measured voltages say little.
    """
    if not both:
        a = [(r[0] if only_up else r[1], r[2]) for r in rows] + [(_WEAK, _WEAK * (guess if only_up else 1.0 - guess))]
        k = sum(x * y for x, y in a) / sum(x * x for x, _ in a)
        return (k, 0.0) if only_up else (0.0, k)
    lines = list(rows) + [(_WEAK, _WEAK, _WEAK), (_WEAK / 10, 0.0, _WEAK / 10 * guess), (0.0, _WEAK / 10, _WEAK / 10 * (1.0 - guess))]
    uu, dd, ud = sum(u * u for u, _, _ in lines), sum(d * d for _, d, _ in lines), sum(u * d for u, d, _ in lines)
    ur, dr = sum(u * r for u, _, r in lines), sum(d * r for _, d, r in lines)
    det = uu * dd - ud * ud
    return (ur * dd - dr * ud) / det, (dr * uu - ur * ud) / det


def _edge(waves: Sequence[Tuple[Wave, Curve, float]], data: "Data", begin: float, end: float, rising: bool) -> Optional[Edge]:
    """Return the strength of both transistors that gives the measured voltages of one edge. None: the voltages do not fit the currents."""
    nothing = Curve([])
    pullup, pulldown, low, high = (Curve(data.curves[k]) if k in data.curves else nothing for k in ("pullup", "pulldown", "gnd clamp", "power clamp"))
    both, only_up = bool(pullup.x and pulldown.x), not pulldown.x
    given = sorted({t for _, shape, _ in waves for t in shape.x if begin < t < end} | {begin + (end - begin) * i / _STEPS for i in range(_STEPS + 1)})
    times = given[:1]
    for t in given[1:]:
        if t - times[-1] > (end - begin) / 500:
            times.append(t)
    times[-1] = end
    part = [(t - begin) / (end - begin) for t in times]

    def row(wave: Wave, source: float, v: float, slope: float) -> Tuple[float, float, float]:
        rest = low(v - data.refs["gnd clamp"]) + high(data.refs["power clamp"] - v) + (data.c_comp + wave.farad) * slope + (v - source) / wave.ohms
        return pullup(data.refs["pullup"] - v), pulldown(data.refs["pullup"] - v if data.ecl else v - data.refs["pulldown"]), -rest

    moving, still = [], []
    for before, t, after in zip([begin] + times, times, times[1:] + [end]):
        now = []
        for wave, shape, source in waves:
            a, b = max((before + t) / 2, shape.x[0]), min((t + after) / 2, shape.x[-1])
            now.append(row(wave, source, shape(min(max(t, shape.x[0]), shape.x[-1])), (shape(b) - shape(a)) / (b - a) if b > a else 0.0))
        moving.append(now)
    for at in (0, -1):
        still.append([row(wave, source, shape.y[at], 0.0) for wave, shape, source in waves])
    size = max(abs(x) for now in moving + still for r in now for x in r[:2])
    if not size:
        return None

    def solve(now: Sequence[Tuple[float, float, float]], x: float) -> Tuple[float, float]:
        return _solve([(u / size, d / size, r / size) for u, d, r in now], both, only_up, x if rising else 1.0 - x)

    values = [solve(now, x) for now, x in zip(moving, part)]
    first, last = solve(still[0], 0.0), solve(still[1], 1.0)
    out = []
    for k, curve_ in enumerate((pullup, pulldown)):
        begins = float(rising == bool(k))
        if not curve_.x:
            out.append([(0.0, 0.0), (1.0, 0.0)])
            continue
        change = (last[k] - first[k]) * (1.0 - 2.0 * begins)
        points = [v[k] for v in values]
        if 0.7 < change < 1.4:  # the currents and the voltages of a file agree only roughly
            points = [begins + (v - first[k]) / change for v in points]
        elif change < 0.05:
            return None
        points = [min(max(v, _LEAST if both else 0.0), _MOST) for v in points]
        points[0] = begins
        made = list(zip(part, points))
        if abs(points[-1] - 1.0 + begins) > 0.02:  # the table ends before the transistor is fully on or off
            made.append((1.1, 1.0 - begins))
        made[-1] = made[-1][0], 1.0 - begins
        out.append(made)
    settled, over = (max(_settle(p, near) for p in out) for near in (_SETTLED, _STILL))
    out = [[(x / settled, y) for x, y in p if x < over] + [(over / settled, p[-1][1])] for p in out]
    return Edge((end - begin) * settled, *(thin(p, lambda y: 0.005) for p in out))


def _settle(points: Points, near: float) -> float:
    """Return the time from which the strength stays this near to its last value."""
    last = points[-1][1]
    for i in range(len(points) - 1, 0, -1):
        (a, u), (b, v) = points[i - 1], points[i]
        if abs(u - last) > near:
            return a + (b - a) * min((abs(u - last) - near) / abs(u - v), 1.0)
    return 0.0


def _middle(data: Data, edge: Edge, way: int) -> float:
    """Return the seconds until both transistors have the same strength. The only transistor of an open drain has half of its strength then. way is 1 for a rising edge, else -1."""
    up, down = (Curve(points if name in data.curves else [(0.0, 0.5)]) for name, points in (("pullup", edge.up), ("pulldown", edge.down)))
    return edge.seconds * next((i / 100 for i in range(100) if way * (up(i / 100) - down(i / 100)) >= 0), 1.0)


def prepare(buffer: Buffer, corner: int = TYPICAL) -> Data:
    """Return the data of a buffer for a corner. A slow chip has large capacitances, which the file lists as the maximum."""
    notes: List[str] = list(buffer.notes)
    supply = of_corner(buffer.supply, corner)
    c_comp = of_corner(buffer.c_comp, {TYPICAL: TYPICAL, SLOW: FAST, FAST: SLOW}[corner]) or 0.0
    if supply is None:
        found = of_corner(buffer.refs.get("pullup", (None, None, None)), corner)
        supply = found if found is not None else 3.3
        if found is None:
            notes.append("The file gives no supply voltage for %s: KiSpice uses 3.3 V." % buffer.name)
    refs = {"pullup": supply, "power clamp": supply, "pulldown": 0.0, "gnd clamp": 0.0}
    refs.update((k, of_corner(v, corner)) for k, v in buffer.refs.items() if k in refs and v[0] is not None)  # type: ignore
    curves = {name: curve(table, corner) for name, table in buffer.tables.items()}
    data = Data(supply, c_comp, refs, {name: points for name, points in curves.items() if len(points) > 1}, _straight(1e-9, True), _straight(1e-9, False), ecl="ecl" in buffer.kind, notes=notes)
    data.ends = {k: x for k, x in ((k, of_corner(v, corner)) for k, v in buffer.ends.items()) if x is not None}
    if not buffer.drives:
        return data
    sets: Dict[bool, List[Tuple[Wave, Curve, float]]] = {True: [], False: []}
    spans: Dict[bool, List[Tuple[float, float]]] = {True: [], False: []}
    for wave in buffer.waves:
        points, source = curve(wave.points, corner), of_corner(wave.volts, corner)
        if len(points) > 2 and source is not None and abs(points[-1][1] - points[0][1]) > 0.02 * abs(supply or 1.0):
            sets[wave.rising].append((wave, Curve(points), source))
            spans[wave.rising].append(_window(points))
    data.begin = min((s[0] for both in spans.values() for s in both), default=0.0)  # one time for both edges, so that the difference of their delays stays
    edges = {}
    for rising in (True, False):
        word = "rising" if rising else "falling"
        found = _edge(sets[rising], data, data.begin, max(s[1] for s in spans[rising]), rising) if sets[rising] else None
        if sets[rising] and not found:
            notes.append("The %s waveforms of %s do not fit its currents: KiSpice uses the slope." % (word, buffer.name))
        if not found:
            slopes = buffer.ramps.get(rising, [])
            slope = next((s for s in slopes[corner:corner + 1] + slopes[:1] if s), None)
            found = _straight(slope[1] / 0.6 if slope else 1e-9, rising)
            if not slope:
                notes.append("The file gives no time for the %s edge of %s: KiSpice uses 1 ns." % (word, buffer.name))
        edges[rising] = found
    data.rise, data.fall = edges[True], edges[False]
    data.delay = (_middle(data, data.rise, 1) + _middle(data, data.fall, -1)) / 2
    return data


# ---- the circuit -----------------------------------------------------------------------------------------------------------------

def _pwl(x: str, points: Points) -> str:
    return "pwl(%s,%s)" % (x, ",".join("%s,%s" % (num(a), num(b)) for a, b in points))


def _current(points: Points, falls: bool = False) -> Points:
    """Return the points of a current for a circuit. Behind the ends the line goes on, but never so that more voltage gives less current: that has no end."""
    out = thin(points, lambda y: 0.005 * abs(y) + 1e-7)
    sign = -1.0 if falls else 1.0
    if sign * (out[1][1] - out[0][1]) < 0:
        out.insert(0, (out[0][0] - 1.0, out[0][1]))
    if sign * (out[-1][1] - out[-2][1]) < 0:
        out.append((out[-1][0] + 1.0, out[-1][1]))
    return out


def _motion(data: Data) -> Tuple[List[str], bool]:
    """Return the circuit that moves the nodes x and y of a buffer, and True when it has a node y. s is 1 from the start of a rising edge to the start of a falling edge.

    x goes from 0 to 1 while a rising edge settles, and back while a falling edge settles. So an edge that begins too early begins in the middle.
    Then the node a is 1, and y counts the time of the rest of the edge. The tables of a file are often much longer than its edges, and the next edge does not wait for the rest.
    """
    ratio, most = num(data.rise.seconds / data.fall.seconds), max(data.rise.end, data.fall.end) - 1.0
    out = ["C3 x 0 %s" % num(data.rise.seconds), "R5 x 0 1k",
           "B7 0 x I=%s ? V(s)*min(1,(1-V(x))*100)-(1-V(s))*%s*min(1,V(x)*100) : (V(s)-V(x))*100" % (RUNS, ratio)]
    if most > 0:
        out += ["B8 a 0 V=%s ? V(s)*min(max(V(x)*100-98,0),1)+(1-V(s))*min(max(2-V(x)*100,0),1) : 1" % RUNS, "C4 y 0 %s" % num(data.rise.seconds), "R6 y 0 1k",
                "B9 0 y I=V(a)*(V(s)+(1-V(s))*%s)*min(1,(%s-V(y))*100)-(1-V(a))*V(y)*100" % (ratio, num(most))]
    return out, most > 0


def _strength(points: Points, rising: bool, rest: bool) -> str:
    """Return the strength of a transistor during an edge as a text for a source."""
    at = Curve(points)(1.0)
    edge = [p for p in points if p[0] < 1.0] + [(1.0, at)]
    text = _pwl("V(x)", edge if rising else [(1.0 - t, y) for t, y in reversed(edge)])
    tail = [(t - 1.0, y - at) for t, y in points if t > 1.0]
    return "(%s+V(a)*%s)" % (text, _pwl("V(y)", [(0.0, 0.0)] + tail + [(tail[-1][0] + 1.0, tail[-1][1])])) if rest and tail else text


def subcircuit(name: str, data: Data, state: str, gated: bool = False) -> List[str]:
    """Return the circuit of a buffer from its die to its supplies. The state is off, low, high or moves.

    Nodes: die, then the supplies of the pullup, the pulldown, the power clamp and the ground clamp. A buffer that moves has two more, run and s, see _motion().
    The waveforms count in a transient only, see RUNS. Else a transistor has the strength of s, so that a loop of gates has an operating point.
    A gated buffer has one more node, e: it drives when e is 1, and it is off when e is 0.
    """
    out = [".subckt %s die up down high low%s%s" % (name, " s run" if state == "moves" else "", " e" if gated else ""), "C1 die low %s" % num(max(data.c_comp, 1e-14)), "R1 die low 1G"]
    if "rgnd" in data.ends:
        out.append("R2 die low %s" % num(max(data.ends["rgnd"], 1e-3)))
    if "rpower" in data.ends:
        out.append("R3 die high %s" % num(max(data.ends["rpower"], 1e-3)))
    if "rac" in data.ends and "cac" in data.ends:
        out += ["R4 die ac %s" % num(max(data.ends["rac"], 1e-3)), "C2 ac low %s" % num(data.ends["cac"])]
    if "gnd clamp" in data.curves:
        out.append("B1 die low I=%s" % _pwl("V(die,low)", _current(data.curves["gnd clamp"])))
    if "power clamp" in data.curves:
        out.append("B2 die high I=%s" % _pwl("V(high,die)", _current(data.curves["power clamp"], True)))
    across = {"pullup": "V(up,die)", "pulldown": "V(up,die)" if data.ecl else "V(die,down)"}
    moving, rest = _motion(data) if state == "moves" else ([], False)
    out += moving
    alive = "pwl(V(up,low),0,0,%s,0,%s,1,%s,1)" % tuple(num(k * abs(data.refs["pullup"] - data.refs["gnd clamp"] or 1.0)) for k in (0.2, 0.6, 1.0))
    for i, (part, rail, on) in enumerate((("pullup", "up", "high"), ("pulldown", "down", "low")), 3):
        if part not in data.curves or state not in (on, "moves"):
            continue
        strength, volts = alive, across[part]
        if state == "moves":
            rise, fall = ((e.up if part == "pullup" else e.down) for e in (data.rise, data.fall))
            # ngspice does not read pwl() before a "?".
            out.append("B%d k%d 0 V=(%s ? V(s)*%s+(1-V(s))*%s : %s)*%s%s" % (
                i + 2, i, RUNS, _strength(rise, True, rest), _strength(fall, False, rest), "V(s)" if part == "pullup" else "1-V(s)", alive, "*V(e)" if gated else ""))
            strength = "V(k%d)" % i
            volts = "V(k%d)<0 ? min(max(%s,0),%s) : %s" % (i, volts, num(abs(data.supply)), volts)  # a transistor with a strength below 0 gives energy: keep it small
        out.append("B%d die %s I=%s*%s" % (i, rail, strength, _pwl(volts, _current(data.curves[part], "up" in volts))))
    return out + [".ends " + name]
