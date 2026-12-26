"""Find the hot switching loops of a circuit from simulated pin currents."""

from __future__ import annotations

import bisect
import math
import re
from array import array
from dataclasses import dataclass
from typing import Collection, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

_NAT_RE = re.compile(r"(\d+)")
_MAX_LOOPS_PER_EDGE = 20
_DEFAULT_EDGE_LEAST = 0.2
_DEFAULT_EDGE_LIMIT = 40
_KCL_TOLERANCE = 0.05
_LEVELS = (0.05, 0.1, 0.2, 0.4)  # of the peak-to-peak current: smaller moves are left out, so the ringing disappears at one of these levels
_STEEP = 3.3  # an edge is this much steeper than the mean slope around it. A sine wave gets 1.6, half a sine wave with a pause 3.1, edges of a tenth of the period 3 to 5
_GROW = 2.0  # as _STEEP, for the first search of the steep part
_FLANK = 0.25  # of the slope in the steepest half of the edge: the edge ends where the current is slower
_BACK = 2.5  # of the move before: a move back that is not larger, without a pause between them, is no new edge. The first half swing of a ringing is up to twice the quarter swing before it, and the edge hides a part of that
_BEFORE = 1.5  # lengths of the edge: the time before it in which that move is searched
_PAUSE = 0.3  # of the length of an edge: a shorter time to the next edge is no pause
_STEP_FLOOR = 0.05  # of the peak-to-peak current of a pin: a smaller step is no edge
_LEAST_FLOOR = 0.005  # of the largest peak-to-peak current, also in a quiet part of the run
_NEXT_PART = 4  # the end of the run is searched again in parts that are this much shorter, when the current there is much smaller
_LEAST_POINTS = 16  # shortest part of the run
_TOUCH = 0.1  # of the length of a slow edge: a fast edge that is nearer shows that the slow one is only the ramp between two edges
_FASTER = 0.2  # of the length of a slow edge: length of a fast edge
_SNAP = 0.8  # of the step of a slow edge: a fast edge right after it that is smaller belongs to it
_NO_STEP = 0.1  # of the largest step of an edge: when an inductor has a larger one, the levels before and after the edge are wrong
_THROUGH = 0.5  # of the step of a steep part: when more of it goes through an inductor, it is a ramp
_SLOW = 1.2  # times as long as the fastest current at its nets: an inductor needs this time for a move. A faster one is the wiring of a hot loop
_SMALL = 0.2  # of the peak-to-peak current of an inductor: a smaller current at its nets says nothing about it
_SERIES = 0.05  # of the ripple of an inductor (RMS): a part with a smaller difference in current is in series with it
_ABOVE_RAMP = 1.5  # of the slope of an inductor: the edge ends where the current is slower
_RETURN = 0.25  # of a move after the edge: with a smaller move back it is no ringing but a ramp that ends, as in a diode that stops to conduct
_RING = 0.1  # of the step: a smaller move after the edge is no ringing
_LOOK = 3.0  # lengths of the edge, before and after it, for the levels. More would take in an edge that was not found
_MOST_SAMPLES = 1500000  # samples of all currents together. A longer run is searched only at its end
_RINGING_NOTE = "The current rings after the edges, so the steps and the rise times are less exact: a step can be wrong by 40 %, and the order of the loops can be wrong."
_FAST_CHOKE_NOTE = "The current of %s changes nearly as fast as the edges, so it counts as the wiring of a loop. If it is the inductor of a converter, the order of the loops can be wrong."
_KCL_MISSING_NOTE = "the currents do not add up at %d edges: a part has pins without a current"


@dataclass(frozen=True)
class Edge:
    """A switching edge detected from pin current waveforms."""

    time: float               # s, middle of the step
    rise: float               # s, 10 % to 90 % time of the pin with the largest step
    steps: Dict[str, float]   # A, step of the current INTO the part at each pin
    clear: bool = True        # False: the next edge is so near that the level before or after this one is not sure


@dataclass(frozen=True)
class Loop:
    """A circulating hot loop extracted from switching edge current steps."""

    parts: Tuple[str, ...]            # in the order of the current, starts with the first name in natural order
    pins: Tuple[Tuple[str, str], ...] # for each part: the pin where the step current enters, and the pin where it leaves
    nets: Tuple[str, ...]             # nets[i] joins parts[i] to parts[i + 1]; the last one joins the last part to the first
    step: float                       # A, the largest step of all its edges
    rise: float                       # s, the shortest rise of its edges with at least half of the largest step
    count: int                        # number of edges with this loop
    share: float                      # step / largest pin step of that edge, 0 to 1


@dataclass
class LoopReport:
    """Result of hot-loop analysis over a transient waveform."""

    loops: List[Loop]        # the largest step / rise first
    edges: List[Edge]
    notes: List[str]


def _natural_key(name: str) -> Tuple[Tuple[int, object], ...]:
    parts = _NAT_RE.split(name)
    return tuple((0, int(p)) if i % 2 else (1, p) for i, p in enumerate(parts))


def _validate_waveforms(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
) -> Tuple[List[float], Dict[str, List[float]]]:
    t = [float(x) for x in times]
    n = len(t)
    if not all(map(math.isfinite, t)):
        raise ValueError("a time is not a finite number.")
    for k in range(n - 1):
        if t[k + 1] < t[k]:
            raise ValueError("times must be non-decreasing.")
    # Equal times at an end make a piece without a length. In the middle they are an ideal step.
    first, last = 0, n
    while last - first > 1 and t[first + 1] == t[first]:
        first += 1
    while last - first > 1 and t[last - 2] == t[last - 1]:
        last -= 1
    cur: Dict[str, List[float]] = {}
    for pin, vals in currents.items():
        if len(vals) != n:
            raise ValueError("current for pin %s has length %d, expected %d." % (pin, len(vals), n))
        cur[pin] = [float(v) for v in vals[first:last]]
        if not all(map(math.isfinite, cur[pin])):
            raise ValueError("current for pin %s has a value that is not a finite number." % pin)
    return t[first:last], cur


class _Steep(NamedTuple):
    """The steep part of one current: samples first to last."""

    first: int
    last: int
    step: float  # A, without a sign
    weight: float  # step times slope: the order in which edges are taken


def _spread(vals: Sequence[float]) -> float:
    return max(vals) - min(vals)


def _turns(vals: Sequence[float], places: Sequence[int], least: float) -> List[int]:
    """Return the first place, the extremes between moves larger than `least`, and the last place."""
    out = [places[0]]
    low = high = vals[places[0]]
    at_low = at_high = places[0]
    up = down = True  # both: the direction of the first move is not known
    for i in places:
        v = vals[i]
        if v >= high:
            high, at_high = v, i
        if v <= low:
            low, at_low = v, i
        if up and high - v > least:
            out.append(at_high)
            up, down = False, True
            low, at_low = v, i
        elif down and v - low > least:
            out.append(at_low)
            up, down = True, False
            high, at_high = v, i
    if up != down:
        out.append(at_high if up else at_low)
    out.append(places[-1])
    return [i for k, i in enumerate(out) if not k or i > out[k - 1]]


def _steepest(times: Sequence[float], vals: Sequence[float], sign: float, first: int, last: int, slope: float) -> Tuple[int, int]:
    """Return the part with the largest (move in the direction of sign) - slope * time. An empty part: no part is steeper than slope."""
    best = total = 0.0
    a = b = start = first
    t0, v0 = times[first], vals[first]
    for i in range(first + 1, last + 1):
        t1, v1 = times[i], vals[i]
        total += sign * (v1 - v0) - slope * (t1 - t0)
        if total <= 0.0:
            total = 0.0
            start = i
        elif total > best:
            best, a, b = total, start, i
        t0, v0 = t1, v1
    return a, b


def _half_time(times: Sequence[float], vals: Sequence[float], sign: float, first: int, last: int) -> float:
    """Return the shortest time in which the current makes half of its move from first to last."""
    half = 0.5 * sign * (vals[last] - vals[first])
    best = times[last] - times[first]
    i = first
    for j in range(first + 1, last + 1):
        move = sign * (vals[j] - vals[j - 1])
        if move >= half:
            best = min(best, (times[j] - times[j - 1]) * half / move)
            continue
        while i + 1 < j and sign * (vals[j] - vals[i + 1]) >= half:
            i += 1
        if sign * (vals[j] - vals[i]) >= half:
            best = min(best, times[j] - times[i])
    return best


class _Circuit(NamedTuple):
    """How the pins are connected."""

    nets: Mapping[str, str]
    parts: Mapping[str, str]
    pins_by_net: Mapping[str, List[str]]
    pins_by_part: Mapping[str, List[str]]
    chokes: Collection[str]  # parts


class _Ramps:
    """The inductors of the circuit. The current of an inductor has no step, so a move that goes through one is a ramp."""

    def __init__(self, times: Sequence[float], currents: Mapping[str, Sequence[float]], circuit: _Circuit):
        self.times, self.currents, self.circuit = times, currents, circuit
        self.waves: Dict[str, Sequence[float]] = {}  # of the inductors, by part
        self._through: Dict[Tuple[int, int], Dict[str, float]] = {}
        halves: Dict[str, float] = {}

        def half_time(pin: str) -> float:
            if pin not in halves:
                vals = currents[pin]
                least = 0.5 * _spread(vals)
                turns = _turns(vals, range(len(vals)), 0.4 * least)
                halves[pin] = min((
                    _half_time(times, vals, 1.0 if vals[b] > vals[a] else -1.0, a, b)
                    for a, b in zip(turns, turns[1:]) if abs(vals[b] - vals[a]) >= least > 0.0), default=math.inf)
            return halves[pin]

        for part in circuit.chokes:
            pins = circuit.pins_by_part.get(part, [])
            if len(pins) == 2:
                least = _SMALL * _spread(currents[pins[0]])
                near = [pin for pin in self._beside(part, pins) if _spread(currents[pin]) >= least]
                if half_time(pins[0]) >= _SLOW * min(map(half_time, near), default=math.inf):
                    self.waves[part] = currents[pins[0]]

    def _beside(self, part: str, pins: Sequence[str]) -> List[str]:
        """Return the pins at both ends of an inductor. A part in series with it, such as the resistance of its winding or a sense resistor, belongs to it."""
        c, times = self.circuit, self.times
        own = self.currents[pins[0]]
        weights = [0.5 * (b - a) for a, b in zip(times, times[1:])]
        mean = sum(h * (a + b) for h, a, b in zip(weights, own, own[1:])) / (times[-1] - times[0])
        limit = _SERIES * _SERIES * sum(h * ((a - mean) ** 2 + (b - mean) ** 2) for h, a, b in zip(weights, own, own[1:]))

        def in_series(start: str, pin: str) -> bool:
            total = 0.0
            before = self.currents[start][0] + self.currents[pin][0]
            for h, a, b in zip(weights, self.currents[start][1:], self.currents[pin][1:]):
                here = a + b
                total += h * (before * before + here * here)
                if total > limit:
                    return False
                before = here
            return True

        chain, out = {part}, []
        for start in pins:
            net: Optional[str] = c.nets[start]
            while net is not None:
                here = [pin for pin in c.pins_by_net[net] if c.parts[pin] not in chain]
                out += here
                net = None
                for pin in here:
                    both = c.pins_by_part[c.parts[pin]]
                    if len(both) == 2 and in_series(start, pin):
                        chain.add(c.parts[pin])
                        net = c.nets[both[0] if both[1] == pin else both[1]]
                        break
        return out

    def slope(self, first: int, last: int, least: float) -> float:
        """Return the slope of the fastest inductor that moves by `least` or more."""
        best = 0.0
        for vals in self.waves.values():
            move = vals[last] - vals[first]
            if abs(move) >= least:
                half = _half_time(self.times, vals, 1.0 if move > 0.0 else -1.0, first, last)
                if half > 0.0:
                    best = max(best, 0.5 * abs(move) / half)
        return best

    def carry(self, pin: str, first: int, last: int) -> bool:
        """Return True when the move of the pin goes through an inductor."""
        most = _THROUGH * abs(self.currents[pin][last] - self.currents[pin][first])
        if sum(abs(vals[last] - vals[first]) for vals in self.waves.values()) < most:
            return False
        return abs(self.through(first, last)[pin]) >= most

    def through(self, first: int, last: int) -> Dict[str, float]:
        """Return the part of the move of each pin that goes through an inductor."""
        out = self._through.get((first, last))
        if out is None:
            c = self.circuit
            flow = {p: self.currents[p][last] - self.currents[p][first] for p in c.parts}
            top = max(map(abs, flow.values()))
            _balance_kcl(flow, c.pins_by_net, c.pins_by_part, top)
            out = self._through[first, last] = dict.fromkeys(flow, 0.0)
            for parts, pins, _, step in _decompose_edge(flow, c.nets, c.parts, c.pins_by_net, c.pins_by_part, top, 0.01):
                if not self.waves.keys().isdisjoint(parts):
                    for enters, leaves in pins:
                        out[enters] += step
                        out[leaves] -= step
        return out

    def steps(self, first: int, last: int) -> Dict[str, float]:
        """Return the move of each pin without the part that goes through an inductor."""
        ramp = self.through(first, last)
        return {p: self.currents[p][last] - self.currents[p][first] - ramp[p] for p in ramp}


def _steep_parts(times: Sequence[float], vals: Sequence[float], start: int, floor: float, tiny: float, pin: str = "", ramps: Optional[_Ramps] = None) -> List[_Steep]:
    """Find the edges of one current after the sample start.

    The current is cut into swings from one extreme to the next. An edge is a part of a swing that is much steeper than
    the mean slope of this swing and the two beside it. So each edge has its own time scale: a short pulse, a slow edge
    and two converters with different periods need no common window. Ringing hides an edge, because the swings beside it are
    as steep. So the search runs again with larger swings only. A short pulse has a steep ramp too: `ramps` tells it from an edge.
    """
    span = _spread(vals[start:]) if start else _spread(vals)
    floor = max(floor, _STEP_FLOOR * span)
    out: Dict[Tuple[int, int], _Steep] = {}
    if span < floor or span <= 0.0:
        return []
    turns: Sequence[int] = range(start, len(vals))
    for level in _LEVELS:
        turns = _turns(vals, turns, level * span)
        for k in range(len(turns) - 1):
            i0, i1 = turns[k], turns[k + 1]
            if abs(vals[i1] - vals[i0]) < floor:
                continue
            sign = 1.0 if vals[i1] > vals[i0] else -1.0
            near = turns[max(0, k - 1):k + 3]
            mean = sum(abs(vals[b] - vals[a]) for a, b in zip(near, near[1:])) / (times[near[-1]] - times[near[0]] + tiny)
            rest = [(i0, i1)]
            here: List[_Steep] = []
            while rest:
                lo, hi = rest.pop()
                a, b = _steepest(times, vals, sign, lo, hi, _GROW * mean)
                step = sign * (vals[b] - vals[a])
                if step < floor:
                    continue
                slope = 0.5 * step / (_half_time(times, vals, sign, a, b) + tiny)
                flank = _FLANK * slope
                if ramps:
                    flank = max(flank, min(0.6 * slope, _ABOVE_RAMP * ramps.slope(a, b, 0.2 * step)))
                if flank > _GROW * mean:
                    a, b = _steepest(times, vals, sign, a, b, flank)
                    step = sign * (vals[b] - vals[a])
                if b <= a:
                    continue
                rest += [(lo, a), (b, hi)]
                length = times[b] - times[a]
                slope = step / (length + tiny)
                if step < floor or slope < _STEEP * mean:
                    continue
                if min(sign * (vals[b] - vals[lo]), sign * (vals[hi] - vals[a])) < 0.5 * step:
                    continue  # it only takes back what the ringing did before it
                back = a
                while back and times[a] - times[back - 1] <= _BEFORE * length:
                    back -= 1
                before = vals[back:a + 1]
                move = max(sign * (v - vals[a]) for v in before)
                if step <= _BACK * move or (move >= 0.2 * step and step <= 1.1 * _spread(before)):
                    continue  # the current comes back from a fast move without a pause: ringing or a spike
                if any(old.first == b or old.last == a for old in here):
                    continue  # the slower end of an edge, or the ramp beside it
                if ramps and ramps.carry(pin, a, b):
                    continue
                here.append(_Steep(a, b, step, step * slope))
            for part in here:
                out[part.first, part.last] = part
    return list(out.values())


class _Event(NamedTuple):
    first: int  # sample where the first current starts to move
    last: int
    step: float
    whole: bool = True  # False: the run starts or ends on this edge
    joined: bool = False  # True: two edges without a pause between them, with their net step


def _events(times: Sequence[float], waves: Sequence[Sequence[float]], parts: Sequence[_Steep], least: float, floor: float, limit: int) -> List[_Event]:
    """Join the steep parts of all currents that belong to the same switching edge. A pulse without a pause in it counts as one edge with its net step."""
    firsts: List[int] = []  # sorted, with the cores and the events at the same places
    cores: List[Tuple[int, int]] = []
    weights: List[float] = []
    events: List[_Event] = []
    for p in sorted(parts, key=lambda p: (-p.weight, p.first, p.last)):
        at = bisect.bisect_left(firsts, p.last)
        k = at - 1
        joined = False
        while k >= 0 and k >= at - 2:
            a, b = cores[k]
            if a < p.last and p.first < b:
                e = events[k]
                if not joined and times[p.last] - times[p.first] <= 1.5 * (times[b] - times[a]) and 4.0 * p.weight >= weights[k]:
                    events[k] = _Event(min(e.first, p.first), max(e.last, p.last), max(e.step, p.step))
                joined = True
            k -= 1
        # A long part can hold several short ones.
        if joined or bisect.bisect_left(firsts, p.first) < at:
            continue
        firsts.insert(at, p.first)
        cores.insert(at, (p.first, p.last))
        weights.insert(at, p.weight)
        events.insert(at, _Event(p.first, p.last, p.step))
    # The parts of other currents can reach into the next edge.
    for k in range(len(events) - 1):
        if events[k].last > events[k + 1].first:
            cut = max(cores[k][1], min(events[k].last, cores[k + 1][0]))
            events[k] = events[k]._replace(last=cut)
            events[k + 1] = events[k + 1]._replace(first=max(cut, events[k + 1].first))
    keep: List[_Event] = []
    for new in events:
        while keep:
            old = keep[-1]
            gap, len_old, len_new = times[new.first] - times[old.last], times[old.last] - times[old.first], times[new.last] - times[new.first]
            if gap > _TOUCH * max(len_old, len_new) or min(len_old, len_new) > _FASTER * max(len_old, len_new):
                break
            if len_new < len_old and new.step < _SNAP * old.step:  # a diode that stops to conduct: the current overshoots, then a part of it comes back very fast
                new = _Event(old.first, new.last, old.step, old.whole and new.whole)
            elif len_new > len_old:
                new = old  # the new one is only the ramp after an edge
            keep.pop()
        keep.append(new)
    if any(e.first > 0 and e.last < len(times) - 1 for e in keep):
        keep = [e._replace(whole=e.first > 0 and e.last < len(times) - 1) for e in keep]
    joined_up: List[_Event] = []
    for e in keep:
        last = joined_up[-1] if joined_up else None
        if last and times[e.first] - times[last.last] <= _PAUSE * min(times[e.last] - times[e.first], times[last.last] - times[last.first]):
            joined_up[-1] = _Event(last.first, e.last, max(abs(v[e.last] - v[last.first]) for v in waves), last.whole and e.whole, True)
        else:
            joined_up.append(e)
    keep = [e for e in joined_up if e.step >= floor or not e.whole]
    most = max((e.step for e in keep[-2 * max(limit, 1):]), default=0.0)  # the inrush at the start can be much larger than the edges
    return [e for e in keep if e.step >= least * most or not e.whole]


class _Line(NamedTuple):
    """Weights of the samples from `first` for the mean of a current in a window and for its slope (least squares)."""

    first: int
    mean: List[float]
    slope: List[float]
    middle: float

    def at(self, vals: Sequence[float], t: float) -> float:
        far = t - self.middle
        return sum(vals[i] * (m + far * s) for i, (m, s) in enumerate(zip(self.mean, self.slope), self.first))


def _fit(times: Sequence[float], first: int, last: int, sloped: bool) -> _Line:
    """Make the weights for the samples first to last. All pins get the same weights, so the steps of a net or of a part add up to zero when its currents do."""
    length = times[last] - times[first]
    middle = 0.5 * (times[first] + times[last])
    if length <= 0.0:
        return _Line(first, [1.0], [0.0], middle)
    mean = [0.0] * (last - first + 1)
    slope = [0.0] * (last - first + 1)
    lever = 12.0 / (length * length * length) if sloped else 0.0
    for k in range(last - first):
        h = times[first + k + 1] - times[first + k]
        far = times[first + k] - middle
        mean[k] += 0.5 * h / length
        mean[k + 1] += 0.5 * h / length
        slope[k] += lever * h * (0.5 * far + h / 6.0)
        slope[k + 1] += lever * h * (0.5 * far + h / 3.0)
    return _Line(first, mean, slope, middle)


class _Rest(NamedTuple):
    """What the current does between two edges."""

    calm: int  # sample where the ringing or the spike after the edge ends
    swings: int  # number of half waves of the ringing


def _after(times: Sequence[float], vals: Sequence[float], edge: _Event, end: int, pin: str = "", ramps: Optional[_Ramps] = None) -> _Rest:
    """Follow the largest current after an edge, up to the sample end. It is the current of `pin`."""
    step = vals[edge.last] - vals[edge.first]
    length = times[edge.last] - times[edge.first]
    turns = _turns(vals, range(edge.last, end + 1), _RING * abs(step))
    calm, swings = edge.last, 0
    for i, after in zip(turns[1:], turns[2:]):
        if i < end and calm == edge.last and times[i] - times[calm] <= 2.0 * length and abs(vals[i] - vals[calm]) < _RING * abs(step):
            calm = i  # the slow end of the edge
            continue
        if i >= end or abs(vals[i] - vals[calm]) < _RING * abs(step):
            break  # a ramp starts here
        if abs(vals[after] - vals[i]) < _RETURN * abs(vals[i] - vals[calm]):
            break
        if ramps and ramps.carry(pin, calm, i):
            break  # an inductor whose current changes its direction
        calm, swings = i, swings + 1
    sign = -1.0 if vals[end] < vals[calm] else 1.0
    if step:
        a, b = _steepest(times, vals, sign, calm, end, _FLANK * abs(step) / length if length > 0.0 else math.inf)
        if abs(vals[b] - vals[a]) >= _RING * abs(step) and times[a] - times[calm] <= 2.0 * length and not (ramps and ramps.carry(pin, a, b)):
            calm = b  # the end of a spike
    return _Rest(calm, swings)


def _crossings(times: Sequence[float], vals: Sequence[float], first: int, last: int, before: float, step: float) -> Optional[Tuple[float, float]]:
    """Return when the wave leaves 10 % of the step for the last time before it first gets to 90 %."""
    t10: Optional[float] = None
    for i in range(first, last):
        u0 = (vals[i] - before) / step
        u1 = (vals[i + 1] - before) / step
        h = times[i + 1] - times[i]
        if u0 <= 0.1 < u1:
            t10 = times[i] + h * (0.1 - u0) / (u1 - u0)
        if t10 is not None and u0 < 0.9 <= u1:
            return t10, times[i] + h * (0.9 - u0) / (u1 - u0)
    return None


class _Found(NamedTuple):
    edges: List[Edge]
    total: int  # before the limit
    since: Optional[float]  # s, start of the part of the run that was searched, None: all of it
    rings: bool
    inductors: Collection[str] = ()  # parts whose current counts as a ramp


def _measure(times: Sequence[float], currents: Mapping[str, Sequence[float]], events: Sequence[_Event], limit: int, ramps: Optional[_Ramps]) -> Tuple[List[Edge], int]:
    """Measure the last whole edges, at most `limit`. Return them and the number of edges with ringing."""

    def largest(e: _Event) -> str:
        return max(currents, key=lambda p: (abs(currents[p][e.last] - currents[p][e.first]), _natural_key(p)))

    wanted = [k for k, e in enumerate(events) if e.whole][-limit:] if limit else []
    begin = wanted[0] if wanted else len(events)
    rests: Dict[int, _Rest] = {}
    for k in range(max(0, begin - 1), len(events)):
        end = events[k + 1].first if k + 1 < len(events) else len(times) - 1
        pin = largest(events[k])
        rests[k] = _after(times, currents[pin], events[k], end, pin, ramps)
    edges: List[Edge] = []
    ringing = 0
    for k in wanted:
        e = events[k]
        length = times[e.last] - times[e.first]
        clear = not e.joined
        lines: List[_Line] = []
        for gap in (k - 1, k):  # the time before the edge, and after it
            lo = events[gap].last if gap >= 0 else 0
            hi = events[gap + 1].first if gap + 1 < len(events) else len(times) - 1
            calm = rests[gap].calm if gap >= 0 else lo
            unrest = times[calm] - times[lo]
            free = times[hi] - times[calm]
            if free >= 2.0 * unrest + length and free > 0.0:
                look = min(free, max(_LOOK * length, 2.0 * unrest, free / 16.0))
                if gap < k:
                    lo = min(max(bisect.bisect_right(times, times[hi] - look) - 1, calm), hi - 1)
                else:
                    lo, hi = calm, max(calm + 1, min(bisect.bisect_left(times, times[calm] + look), hi))
                lines.append(_fit(times, lo, hi, True))
            else:  # the ringing lasts until the next edge, or the next edge is very near
                clear = False
                lines.append(_fit(times, lo, hi, unrest > 0.0))
        before, after = lines
        ringing += rests[k].swings >= 2
        t = 0.5 * (times[e.first] + times[e.last])
        rise = 0.8 * length
        steps: Dict[str, float] = {}
        for _ in range(3):  # move to the middle of the edge
            steps = {pin: after.at(vals, t) - before.at(vals, t) for pin, vals in currents.items()}
            top = max(steps, key=lambda p: (abs(steps[p]), _natural_key(p)))
            ends = _crossings(times, currents[top], max(0, e.first - 1), min(len(times) - 1, e.last + 1), before.at(currents[top], t), steps[top]) if steps[top] else None
            if ends is None:
                break
            rise = ends[1] - ends[0]
            t = 0.5 * (ends[0] + ends[1])
        if ramps:
            calm_edge = not clear and not rests[k].swings and not (k and rests[k - 1].swings)
            if calm_edge or max(abs(steps[ramps.circuit.pins_by_part[part][0]]) for part in ramps.waves) > _NO_STEP * max(map(abs, steps.values())):
                # The lines do not fit: an inductor has no step.
                steps = ramps.steps(e.first, e.last)
                top = max(steps, key=lambda p: (abs(steps[p]), _natural_key(p)))
                vals = currents[top]
                ends = _crossings(times, vals, e.first, e.last, vals[e.first], vals[e.last] - vals[e.first]) if vals[e.last] != vals[e.first] else None
                if ends:
                    rise, t = ends[1] - ends[0], 0.5 * (ends[0] + ends[1])
        pin = largest(e)
        if abs(steps[pin]) < 0.3 * abs(currents[pin][e.last] - currents[pin][e.first]):
            clear = False  # a pulse that is too short: the current is back at the level before it
        edges.append(Edge(time=t, rise=rise, steps=steps, clear=clear))
    return edges, ringing


def _find_edges_with_total(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    least: float = _DEFAULT_EDGE_LEAST,
    limit: int = _DEFAULT_EDGE_LIMIT,
    circuit: Optional[_Circuit] = None,
) -> _Found:
    """Detect switching edges and also return the total count before applying limit."""
    nothing = _Found([], 0, None, False)
    if len(times) < 2 or not currents:
        return nothing
    if least < 0.0:
        raise ValueError("least must be non-negative.")
    if limit < 0:
        raise ValueError("limit must be non-negative.")

    t, cur = _validate_waveforms(times, currents)
    if t[-1] <= t[0]:
        return nothing
    # The two pins of a part have the same current: search each current one time.
    different = {array("d", map(abs, vals)).tobytes(): pin for pin, vals in cur.items() if max(vals) > min(vals)}
    if not different:
        return nothing
    since = None
    first = len(t) - _MOST_SAMPLES // len(different)
    if first > 0:
        t, since = t[first:], t[first]
        cur = {pin: vals[first:] for pin, vals in cur.items()}
    most = max(_spread(cur[pin]) for pin in different.values())
    if most <= 0.0:  # the end of a long run
        return _Found([], 0, since, False)
    tiny = max(1e-12 * (t[-1] - t[0]), 4e-16 * max(abs(t[0]), abs(t[-1])))  # s, the length of an ideal step
    ramps = _Ramps(t, cur, circuit) if circuit and circuit.chokes else None
    if ramps and not ramps.waves:
        ramps = None
    parts: List[_Steep] = []
    for pin in different.values():
        vals = cur[pin]
        span = _spread(vals)
        if span <= 0.5 * _STEP_FLOOR * most:
            continue
        parts += _steep_parts(t, vals, 0, _LEAST_FLOOR * most, tiny, pin, ramps)
        size = len(t) // _NEXT_PART
        while size >= _LEAST_POINTS:
            start = len(t) - size
            part = _spread(vals[start:])
            if part < 0.5 * span:
                span = part
                parts += _steep_parts(t, vals, start, _LEAST_FLOOR * most, tiny, pin, ramps)
            size //= _NEXT_PART
    events = _events(t, [cur[pin] for pin in different.values()], parts, least, _LEAST_FLOOR * most, limit)
    edges, ringing = _measure(t, cur, events, limit, ramps)
    edges = [e for e in edges if max(map(abs, e.steps.values())) >= _LEAST_FLOOR * most]  # a slow part of a current can have no step at all
    return _Found(edges, sum(e.whole for e in events), since, ringing > 0.2 * len(edges), ramps.waves if ramps else ())


def find_edges(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    least: float = _DEFAULT_EDGE_LEAST,
    limit: int = _DEFAULT_EDGE_LIMIT,
) -> List[Edge]:
    """Find switching edges from piecewise-linear pin current waveforms."""
    return _find_edges_with_total(times, currents, least=least, limit=limit).edges


def _balance_kcl(
    flow: Dict[str, float],
    pins_by_net: Mapping[str, List[str]],
    pins_by_part: Mapping[str, List[str]],
    s_max: float,
) -> None:
    """Distribute small KCL residuals proportionally to |flow| at nets and parts."""
    tol = 1e-12 * s_max
    for _ in range(25):
        max_r = 0.0
        for group in (pins_by_net, pins_by_part):
            for group_pins in group.values():
                residual = sum(flow[p] for p in group_pins)
                ar = abs(residual)
                if ar > max_r:
                    max_r = ar
                if ar <= tol:
                    continue
                weights = [abs(flow[p]) for p in group_pins]
                wsum = sum(weights)
                if wsum > 0.0:
                    for p, wt in zip(group_pins, weights):
                        if wt > 0.0:
                            flow[p] -= residual * (wt / wsum)
                else:
                    corr = residual / len(group_pins)
                    for p in group_pins:
                        flow[p] -= corr
        if max_r <= tol:
            break


def _canonical_cycle(
    cycle_nodes: Sequence[Tuple[str, str]],
    cycle_pins: Sequence[str],
    parts: Mapping[str, str],
) -> Tuple[Tuple[str, ...], Tuple[Tuple[str, str], ...], Tuple[str, ...]]:
    """Convert an alternating node cycle into (parts, pins, nets) starting at first part name."""
    # Ensure index 0 is a part node.
    if cycle_nodes[0][0] != "part":
        nodes = list(cycle_nodes[1:]) + [cycle_nodes[0]]
        cpins = list(cycle_pins[1:]) + [cycle_pins[0]]
    else:
        nodes = list(cycle_nodes)
        cpins = list(cycle_pins)

    half = len(nodes) // 2
    part_names: List[str] = []
    pin_pairs: List[Tuple[str, str]] = []
    net_names: List[str] = []
    for k in range(half):
        p_name = nodes[2 * k][1]
        pin_in = cpins[2 * k - 1]
        pin_out = cpins[2 * k]
        n_name = nodes[2 * k + 1][1]
        # Verify direction matches part ownership; cycle_pins always connects prev net -> part -> next net.
        if parts[pin_in] != p_name or parts[pin_out] != p_name:
            raise AssertionError("cycle pin does not belong to part %s" % p_name)
        part_names.append(p_name)
        pin_pairs.append((pin_in, pin_out))
        net_names.append(n_name)

    start = min(range(half), key=lambda idx: _natural_key(part_names[idx]))
    rot_parts = tuple(part_names[start:] + part_names[:start])
    rot_pins = tuple(pin_pairs[start:] + pin_pairs[:start])
    rot_nets = tuple(net_names[start:] + net_names[:start])
    return rot_parts, rot_pins, rot_nets


def _decompose_edge(
    flow: Dict[str, float],
    nets: Mapping[str, str],
    parts: Mapping[str, str],
    pins_by_net: Mapping[str, List[str]],
    pins_by_part: Mapping[str, List[str]],
    s_max: float,
    least: float,
) -> List[Tuple[Tuple[str, ...], Tuple[Tuple[str, str], ...], Tuple[str, ...], float]]:
    """Peel directed cycles from a balanced circulation starting at the largest remaining flow."""
    rem = dict(flow)
    stop = least * s_max
    zero_tol = 1e-12 * s_max
    found: List[Tuple[Tuple[str, ...], Tuple[Tuple[str, str], ...], Tuple[str, ...], float]] = []

    for _ in range(_MAX_LOOPS_PER_EDGE):
        start_pin = max(rem, key=lambda p: (abs(rem[p]), _natural_key(p)))
        start_mag = abs(rem[start_pin])
        if start_mag <= stop or start_mag <= zero_tol:
            break

        if rem[start_pin] > 0.0:
            u = ("net", nets[start_pin])
            v = ("part", parts[start_pin])
        else:
            u = ("part", parts[start_pin])
            v = ("net", nets[start_pin])

        path_nodes: List[Tuple[str, str]] = [u, v]
        path_pins: List[str] = [start_pin]
        seen: Dict[Tuple[str, str], int] = {u: 0, v: 1}
        cycle_nodes: Optional[List[Tuple[str, str]]] = None
        cycle_pins: Optional[List[str]] = None

        while True:
            cur_kind, cur_name = path_nodes[-1]
            best_pin: Optional[str] = None
            best_cap = zero_tol
            if cur_kind == "part":
                for p in pins_by_part[cur_name]:
                    cap = -rem[p]
                    if cap > best_cap or (best_pin is not None and cap == best_cap and _natural_key(p) < _natural_key(best_pin)):
                        best_cap = cap
                        best_pin = p
            else:
                for p in pins_by_net[cur_name]:
                    cap = rem[p]
                    if cap > best_cap or (best_pin is not None and cap == best_cap and _natural_key(p) < _natural_key(best_pin)):
                        best_cap = cap
                        best_pin = p

            if best_pin is None:
                break
            nxt = ("net", nets[best_pin]) if cur_kind == "part" else ("part", parts[best_pin])
            if nxt in seen:
                idx = seen[nxt]
                cycle_nodes = path_nodes[idx:]
                cycle_pins = path_pins[idx:] + [best_pin]
                break
            seen[nxt] = len(path_nodes)
            path_nodes.append(nxt)
            path_pins.append(best_pin)

        if cycle_nodes is None or cycle_pins is None:
            break

        mag = min(abs(rem[p]) for p in cycle_pins)
        if mag <= zero_tol:
            break
        for p in cycle_pins:
            if rem[p] > 0.0:
                rem[p] -= mag
            else:
                rem[p] += mag
            if abs(rem[p]) <= zero_tol:
                rem[p] = 0.0

        c_parts, c_pins, c_nets = _canonical_cycle(cycle_nodes, cycle_pins, parts)
        found.append((c_parts, c_pins, c_nets, mag))

    return found


def find_loops(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    nets: Mapping[str, str],
    parts: Mapping[str, str],
    least: float = 0.1,
    chokes: Collection[str] = (),
) -> LoopReport:
    """Find the hot loops of a switching circuit from simulated pin currents.

    chokes: the parts that are inductors, without transformers and coupled inductors. Their current has no step. Without
    them, the ramp of a short pulse can look like an edge.

    An edge can take up to 8 % of the period. The pulse and the pause must be 5 times as long as an edge, and also the time
    in which an inductor gets empty. The steps are right within 10 % then, and within 20 % when that time is 3 edges. A slower
    edge or a shorter pulse can be missed. An inductor current that goes as far below zero as above it needs an edge below
    7 % of the period. A converter with less than a fifth of the largest step is left out. Ringing after the edges gets a
    note: a step can be wrong by 40 % then.
    """
    notes: List[str] = []
    if len(times) < 2 or not currents or not nets or not parts:
        return LoopReport(loops=[], edges=[], notes=notes)
    if least < 0.0:
        raise ValueError("least must be non-negative.")

    all_pins = sorted(set(nets) | set(parts), key=_natural_key)
    pins_of_part_all: Dict[str, List[str]] = {}
    for p in all_pins:
        if p in parts:
            pins_of_part_all.setdefault(parts[p], []).append(p)

    # Leave out parts that have missing net/part mapping, missing current, or only one pin.
    dropped_parts: Set[str] = set()
    for part_name in sorted(pins_of_part_all, key=_natural_key):
        part_pins = pins_of_part_all[part_name]
        missing_cur = [p for p in part_pins if p not in currents]
        missing_net = [p for p in part_pins if p not in nets]
        if missing_cur:
            dropped_parts.add(part_name)
            notes.append("Part %s left out: pin %s has no current." % (part_name, ", ".join(missing_cur)))
        elif missing_net:
            dropped_parts.add(part_name)
            notes.append("Part %s left out: pin %s has no net." % (part_name, ", ".join(missing_net)))
        elif len(part_pins) < 2:
            dropped_parts.add(part_name)
            notes.append("Part %s left out: only one pin." % part_name)

    active_pins = [p for p in all_pins if p in parts and p in nets and p in currents and parts[p] not in dropped_parts]
    if not active_pins:
        return LoopReport(loops=[], edges=[], notes=notes)

    pins_by_net: Dict[str, List[str]] = {}
    pins_by_part: Dict[str, List[str]] = {}
    for p in active_pins:
        pins_by_net.setdefault(nets[p], []).append(p)
        pins_by_part.setdefault(parts[p], []).append(p)

    circuit = _Circuit({p: nets[p] for p in active_pins}, {p: parts[p] for p in active_pins}, pins_by_net, pins_by_part, chokes)
    active_currents = {p: currents[p] for p in active_pins}
    edges, total_edges, since, rings, inductors = _find_edges_with_total(times, active_currents, _DEFAULT_EDGE_LEAST, _DEFAULT_EDGE_LIMIT, circuit)
    if total_edges > _DEFAULT_EDGE_LIMIT:
        notes.append("Found %d switching edges; kept the last %d (limit %d)." % (total_edges, len(edges), _DEFAULT_EDGE_LIMIT))
    if since is not None:
        notes.append("The run is long: only the part after %.6g ms was searched for edges." % (since * 1e3))
    if not edges:
        notes.append("No switching edges found.")
        return LoopReport(loops=[], edges=[], notes=notes)
    unclear = sum(not e.clear for e in edges)
    if rings:
        notes.append(_RINGING_NOTE)
    elif unclear:
        notes.append("%d of %d edges are too near to the next edge for a clear step: their steps are less exact." % (unclear, len(edges)))

    # Group loops across edges by (set of parts, set of nets).
    grouped: Dict[Tuple[frozenset[str], frozenset[str]], Dict[str, object]] = {}
    bad_kcl = 0

    for edge_idx, edge in enumerate(edges):
        flow = {p: edge.steps[p] for p in active_pins}
        s_max = max((abs(v) for v in flow.values()), default=0.0)
        if s_max <= 0.0:
            continue

        net_err = max((abs(sum(flow[p] for p in net_pins)) for net_pins in pins_by_net.values()), default=0.0)
        part_err = max((abs(sum(flow[p] for p in part_pins)) for part_pins in pins_by_part.values()), default=0.0)
        if net_err > _KCL_TOLERANCE * s_max or part_err > _KCL_TOLERANCE * s_max:
            bad_kcl += 1
            continue

        _balance_kcl(flow, pins_by_net, pins_by_part, s_max)
        s_max_bal = max((abs(v) for v in flow.values()), default=0.0)
        if s_max_bal <= 0.0:
            continue

        cycles = _decompose_edge(flow, nets, parts, pins_by_net, pins_by_part, s_max_bal, least)
        for c_parts, c_pins, c_nets, mag in cycles:
            key = (frozenset(c_parts), frozenset(c_nets))
            share = min(1.0, max(0.0, mag / s_max_bal))
            rec = grouped.get(key)
            if rec is None:
                grouped[key] = {
                    "parts": c_parts,
                    "pins": c_pins,
                    "nets": c_nets,
                    "step": mag,
                    "rises": [(mag, edge.rise)],
                    "share": share,
                    "edge_indices": {edge_idx},
                }
            else:
                edge_indices: Set[int] = rec["edge_indices"]  # type: ignore[assignment]
                edge_indices.add(edge_idx)
                if mag > float(rec["step"]):  # type: ignore[arg-type]
                    rec["parts"] = c_parts
                    rec["pins"] = c_pins
                    rec["nets"] = c_nets
                    rec["step"] = mag
                    rec["share"] = share
                rec["rises"].append((mag, edge.rise))  # type: ignore[attr-defined]

    if bad_kcl > 0:
        notes.append(_KCL_MISSING_NOTE % bad_kcl)

    loops = [
        Loop(
            parts=rec["parts"],  # type: ignore[arg-type]
            pins=rec["pins"],  # type: ignore[arg-type]
            nets=rec["nets"],  # type: ignore[arg-type]
            step=float(rec["step"]),  # type: ignore[arg-type]
            rise=min(rise for mag, rise in rec["rises"] if mag >= 0.5 * float(rec["step"])),  # type: ignore[attr-defined, arg-type]
            count=len(rec["edge_indices"]),  # type: ignore[arg-type]
            share=float(rec["share"]),  # type: ignore[arg-type]
        )
        for rec in grouped.values()
    ]
    fast = sorted({p for lp in loops for p in lp.parts if p in chokes and p not in inductors}, key=_natural_key)
    if fast:
        notes.append(_FAST_CHOKE_NOTE % ", ".join(fast))
    loops.sort(
        key=lambda lp: (
            -(lp.step / lp.rise if lp.rise > 0.0 else math.inf),
            tuple(_natural_key(p) for p in lp.parts),
            tuple(_natural_key(n) for n in lp.nets),
        )
    )
    return LoopReport(loops=loops, edges=edges, notes=notes)
