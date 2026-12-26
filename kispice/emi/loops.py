"""Find the hot switching loops of a circuit from simulated pin currents."""

from __future__ import annotations

import bisect
import math
import re
from array import array
from dataclasses import dataclass
from typing import Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

_NAT_RE = re.compile(r"(\d+)")
_MAX_LOOPS_PER_EDGE = 20
_DEFAULT_EDGE_LEAST = 0.2
_DEFAULT_EDGE_LIMIT = 40
_KCL_TOLERANCE = 0.05
_GUARD = 0.25  # part of the window on each side of an edge that is left out: the edge itself and a short spike on it
_PER_WINDOW = 8  # grid points for each window. _GUARD * _PER_WINDOW must be a whole number
_STEP_FLOOR = 0.05  # of the largest peak-to-peak current: a smaller step is no edge. A sine wave stays below it
_APART = 5  # shortest distance of two edges in windows. A sine wave gives false edges that are nearer, and an edge that rings gives some behind it
_SAME_COUNT = 3  # windows in a row, each 1.5 times shorter, that must find the same number of edges
_LONGEST_RISE = 0.4  # of the window: an edge with a longer rise time needs a longer window
_LEAST_KEPT = 0.8  # of the step: a window 1.5 times shorter must still find this part, or both windows lie on the edge itself
_STEEPER = 0.6  # the slope before or after an edge is at most this part of the slope of the edge. More: a piece of a ramp or a corner, no edge
_NEAR = 1.5  # as _APART, for a current without ringing. The false steps beside an edge end at 1.25 windows
_CALM = 0.5  # of the largest step: a current without ringing changes at most this much more than its own step, in both windows and between them
_LOOK = 10.0  # rise times on each side of the edge, up to half the way to the next edge: a current that rings there is not calm, also when the window is shorter
_FINER = 1.2  # ratio of two windows in the search for a current without ringing
_PULSE = 0.2  # of the largest step times the window: a larger area between the two windows is a pulse. Ringing has almost no area
_MOST_CALM = 0.8  # of the edges: this part must be calm, or the current rings
_MOST_GRID = 20000  # grid points for one window in the search for the best one
_MOST_SCAN = 200000  # grid points for the last scan with the best window
_NEXT_PART = 8  # each search looks at a part of the run that is this much shorter, for shorter windows
_LEAST_POINTS = 16  # shortest part of the run
_LEAST_EDGES = 4  # a shorter part must have this number of edges
_BETTER = 1.5  # and they must be this much steeper
_UNCLEAR, _CLEAR_EDGES, _SINGLE_EDGES, _CALM_EDGES = range(4)  # how good a window is: most of its places are clear edges, have no pulse between the two windows, are in a calm current
_RINGING_NOTE = "The current rings after the edges, so the steps are less exact: they can be wrong by 40 %."
_KCL_MISSING_NOTE = "the currents do not add up at %d edges: a part has pins without a current"


@dataclass(frozen=True)
class Edge:
    """A switching edge detected from pin current waveforms."""

    time: float               # s, middle of the step
    rise: float               # s, 10 % to 90 % time of the pin with the largest step
    steps: Dict[str, float]   # A, step of the current INTO the part at each pin
    clear: bool = True        # False: no window holds the whole edge, so the steps can be too small


@dataclass(frozen=True)
class Loop:
    """A circulating hot loop extracted from switching edge current steps."""

    parts: Tuple[str, ...]            # in the order of the current, starts with the first name in natural order
    pins: Tuple[Tuple[str, str], ...] # for each part: the pin where the step current enters, and the pin where it leaves
    nets: Tuple[str, ...]             # nets[i] joins parts[i] to parts[i + 1]; the last one joins the last part to the first
    step: float                       # A, the largest step of all its edges
    rise: float                       # s, the shortest rise of all its edges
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


def _running_integrals(times: Sequence[float], vals: Sequence[float]) -> Tuple[List[float], List[float]]:
    """Return the integrals of i and of t * i from the start to each time of a piecewise-linear wave."""
    area = [0.0]
    moment = [0.0]
    a = m = 0.0
    for t0, t1, v0, v1 in zip(times, times[1:], vals, vals[1:]):
        h = t1 - t0
        part = 0.5 * h * (v0 + v1)
        a += part
        m += t0 * part + h * h * (v0 + 2.0 * v1) / 6.0
        area.append(a)
        moment.append(m)
    return area, moment


def _integrals_at(
    times: Sequence[float],
    vals: Sequence[float],
    sums: Tuple[List[float], List[float]],
    places: Sequence[Tuple[int, float]],
) -> Tuple[List[float], List[float]]:
    """Return both running integrals at the given places (segment, time after its start)."""
    area, moment = sums
    out_a: List[float] = []
    out_m: List[float] = []
    for j, u in places:
        t0 = times[j]
        v0 = vals[j]
        slope = (vals[j + 1] - v0) / (times[j + 1] - t0)
        part = u * (v0 + 0.5 * slope * u)
        out_a.append(area[j] + part)
        out_m.append(moment[j] + t0 * part + u * u * (0.5 * v0 + slope * u / 3.0))
    return out_a, out_m


def _place(times: Sequence[float], t: float) -> Tuple[int, float]:
    j = min(max(bisect.bisect_right(times, t) - 1, 0), len(times) - 2)
    return j, min(max(t - times[j], 0.0), times[j + 1] - times[j])


def _line(a0: float, a1: float, m0: float, m1: float, middle: float, window: float, to: float) -> Tuple[float, float]:
    """Fit a line to the wave in one window (least squares). Return its value at the time `to` after the middle, and its slope."""
    area = a1 - a0
    slope = 12.0 * (m1 - m0 - middle * area) / (window * window * window)
    return area / window + slope * to, slope


def _step_at(times: Sequence[float], vals: Sequence[float], sums: Tuple[List[float], List[float]], t: float, window: float) -> Tuple[Tuple[float, float], Tuple[float, float], float]:
    """Return the level and the slope before and after the time t, and the area of what the two windows do not see.

    The area is the difference between the wave in the gap and an ideal step at the time t.

    Both levels are linear in the wave, with the same weights for each pin. So the steps of the pins of a net or
    of a part add up to zero when their currents do, also when the current rings after the edge.
    """
    gap = _GUARD * window
    marks = [_place(times, x) for x in (t - gap - window, t - gap, t + gap, t + gap + window)]
    a, m = _integrals_at(times, vals, sums, marks)
    far = gap + 0.5 * window
    before, after = _line(a[0], a[1], m[0], m[1], t - far, window, far), _line(a[2], a[3], m[2], m[3], t + far, window, -far)
    return before, after, a[2] - a[1] - gap * (before[0] + after[0]) + 0.5 * gap * gap * (before[1] - after[1])


def _scan(
    times: Sequence[float],
    waves: Sequence[Sequence[float]],
    sums: Sequence[Tuple[List[float], List[float]]],
    window: float,
    least: float,
    floor: float,
    distance: float = _APART,
) -> List[Tuple[float, float]]:
    """Return (time, largest step of a pin) for each edge that a window of this length finds."""
    pitch = window / _PER_WINDOW
    count = int((times[-1] - times[0]) / pitch * (1.0 + 1e-12)) + 1
    near = round(_GUARD * _PER_WINDOW)
    wide = near + _PER_WINDOW
    if count <= 2 * wide:
        return []
    grid = [times[0] + k * pitch for k in range(count)]
    places: List[Tuple[int, float]] = []
    j = 0
    last = len(times) - 2
    for t in grid:
        while j < last and times[j + 1] <= t:
            j += 1
        places.append((j, min(t - times[j], times[j + 1] - times[j])))
    score = [0.0] * count
    far = (near + 0.5 * _PER_WINDOW) * pitch
    lever = 12.0 * far / (window * window * window)
    for vals, total in zip(waves, sums):
        a, m = _integrals_at(times, vals, total, places)
        for k in range(wide, count - wide):
            t = grid[k]
            before = a[k - near] - a[k - wide]
            after = a[k + wide] - a[k + near]
            step = (after - before) / window - lever * ((m[k + wide] - m[k + near] - (t + far) * after) + (m[k - near] - m[k - wide] - (t - far) * before))
            if step < 0.0:
                step = -step
            if step > score[k]:
                score[k] = step
    threshold = max(least * max(score), floor)
    if threshold <= 0.0:
        return []
    # The line fit also gives a smaller false step on both sides of an edge: keep only the largest one.
    apart = round(distance * _PER_WINDOW)
    taken = bytearray(count)
    found: List[Tuple[float, float]] = []
    for k in sorted((k for k in range(count) if score[k] >= threshold), key=lambda k: (-score[k], k)):
        if taken[k]:
            continue
        end = k
        while end + 1 < count and score[end + 1] >= score[k] * (1.0 - 1e-9):  # an ideal step gives a flat top
            end += 1
        for i in range(max(0, k - apart), min(count, end + apart + 1)):
            taken[i] = 1
        found.append((0.5 * (grid[k] + grid[end]), score[k]))
    found.sort()
    return found


def _best_scan(times: Sequence[float], waves: Sequence[Sequence[float]], sums: Sequence[Tuple[List[float], List[float]]], least: float, floor: float) -> Tuple[List[Tuple[float, List[Tuple[float, float]]]], List[Tuple[float, List[Tuple[float, float]]]]]:
    """Find windows that fit the wave. Return them with the edges that they find, the window with the steepest edges first, and then all windows, the longest first.

    A long window averages the ringing, but it must fit between two edges. The number of real edges stays the same for a
    wide range of windows. The number of false edges in a ringing current changes with each window.
    """
    duration = times[-1] - times[0]
    tried: List[Tuple[float, List[Tuple[float, float]]]] = []
    window = duration / 8.0
    while duration / window * _PER_WINDOW <= _MOST_GRID:
        tried.append((window, _scan(times, waves, sums, window, least, floor)))
        window /= 1.5
    fit: List[Tuple[float, float, List[Tuple[float, float]]]] = []
    at = 0
    while at < len(tried):
        first = len(tried[at][1])
        slack = max(1, first // 10) if first > 3 else 0  # at the ends of the wave, a shorter window can find one more edge
        end = at + 1
        while end < len(tried) and abs(len(tried[end][1]) - first) <= slack:
            end += 1
        run = tried[at:end]
        at = end
        if not first or len(run) < _SAME_COUNT:
            continue
        window, found = run[len(run) // 3]  # more to the long side, which averages more
        fit.append((sum(step for _t, step in found) / window, window, found))
    fit.sort(key=lambda f: -f[0])  # a slow ringing between two capacitors also has a range, at longer windows
    return [(window, found) for _speed, window, found in fit], tried


def _crossings(times: Sequence[float], vals: Sequence[float], t0: float, t1: float, before: float, step: float) -> Optional[Tuple[float, float]]:
    """Return when the wave leaves 10 % of the step for the last time before it first gets to 90 %."""
    t10: Optional[float] = None
    for i in range(_place(times, t0)[0], _place(times, t1)[0] + 1):
        u0 = (vals[i] - before) / step
        u1 = (vals[i + 1] - before) / step
        h = times[i + 1] - times[i]
        if u0 <= 0.1 < u1:
            t10 = times[i] + h * (0.1 - u0) / (u1 - u0)
        if t10 is not None and u0 < 0.9 <= u1:
            return t10, times[i] + h * (0.9 - u0) / (u1 - u0)
    return None


class _Measured(NamedTuple):
    edge: Edge
    top: str  # pin with the largest step
    real: bool  # False: a piece of a ramp or a corner of the wave
    calm: bool  # False: a current rings, or has a pulse or a spike, near the edge
    pulse: bool  # True: a current has a whole pulse between the two windows, so this is no single edge


def _measure(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    sums: Mapping[str, Tuple[List[float], List[float]]],
    t: float,
    window: float,
    room: float,
    moves: int = 1,
) -> _Measured:
    """Measure the edge near the time t with one window. Move `moves` times to the middle of the edge. `room` is the way to the next edge."""

    def fits_at(when: float) -> Tuple[Dict[str, Tuple[Tuple[float, float], Tuple[float, float], float]], Dict[str, float], str]:
        fits = {pin: _step_at(times, vals, sums[pin], when, window) for pin, vals in currents.items()}
        steps = {pin: after[0] - before[0] for pin, (before, after, _area) in fits.items()}
        return fits, steps, max(steps, key=lambda p: (abs(steps[p]), _natural_key(p)))

    reach = 2.0 * _GUARD * window
    fits, steps, top = fits_at(t)
    ends: Optional[Tuple[float, float]] = None
    for k in range(moves + 1):
        new = _crossings(times, currents[top], t - reach, t + reach, fits[top][0][0], steps[top]) if steps[top] else None
        ends = new or ends  # the last pass only gets the rise time from the better levels
        if not new or k == moves:
            break
        t = min(max(0.5 * (new[0] + new[1]), times[0] + (1.0 + _GUARD) * window), times[-1] - (1.0 + _GUARD) * window)
        fits, steps, top = fits_at(t)
    rise = ends[1] - ends[0] if ends else 2.0 * reach
    size = abs(steps[top])
    around = max(abs(fits[top][0][1]), abs(fits[top][1][1]))
    real = ends is not None and around * rise <= _STEEPER * 0.8 * size
    # A shorter window finds less of the step when both windows lie on the edge itself, and another step when a window reaches the next edge.
    before, after, _area = _step_at(times, currents[top], sums[top], t, window / 1.5)
    shorter = abs(after[0] - before[0])
    pulse = max(abs(fit[2]) for fit in fits.values()) > _PULSE * size * window
    clear = real and rise <= _LONGEST_RISE * window and _LEAST_KEPT * size <= shorter and _LEAST_KEPT * shorter <= size
    look = max((1.0 + _GUARD) * window, min(_LOOK * rise, 0.5 * room))
    a, b = _place(times, t - look)[0] + 1, _place(times, t + look)[0] + 1
    calm = all(max(vals[a:b]) - min(vals[a:b]) <= abs(steps[pin]) + _CALM * size for pin, vals in currents.items()) if a < b else True
    return _Measured(Edge(time=t, rise=rise, steps=steps, clear=clear), top, real, calm, pulse)


class _Built(NamedTuple):
    edges: List[Edge]
    rest: int  # places before them that were not measured
    rings: bool  # the current is not calm around the edges, so the steps are less exact
    single: int  # number of clear edges without a pulse between the windows
    places: int  # number of measured places. In a ringing current many of them are no edge


def _room(times: Sequence[float], found: Sequence[Tuple[float, float]], i: int) -> float:
    """Return the time from edge i to the nearest other edge, or a little more than to the nearest end of the run."""
    t = found[i][0]
    room = 1.2 * min(t - times[0], times[-1] - t)
    if i > 0:
        room = min(room, t - found[i - 1][0])
    if i + 1 < len(found):
        room = min(room, found[i + 1][0] - t)
    return room


def _build_edges(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    sums: Mapping[str, Tuple[List[float], List[float]]],
    found: Sequence[Tuple[float, float]],
    window: float,
    limit: int,
    grow: bool = True,
    moves: int = 1,
) -> _Built:
    """Measure the last edges, at most `limit`, each with the shortest window that holds the whole edge and stays away from the next one."""
    edges: List[Edge] = []
    calm = single = places = 0
    i = len(found)
    while i > 0 and len(edges) < limit:
        i -= 1
        t = found[i][0]
        room = _room(times, found, i)
        w = window
        got = _measure(times, currents, sums, t, w, room, moves)
        while grow and not got.edge.clear and 1.5 * 1.5 * w <= room:
            w *= 1.5
            got = _measure(times, currents, sums, t, w, room, moves)
        cut = len(found) > 1 and min(t - times[0], times[-1] - t) <= 2.0 * w  # the run starts or ends on this edge
        places += not cut or got.edge.clear
        if got.edge.clear or (got.real and not cut):
            edges.append(got.edge)
            calm += got.calm
            single += got.edge.clear and not got.pulse
    edges.reverse()
    return _Built(edges, i, calm < _MOST_CALM * places, single, places)


def _calm_scan(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    sums: Mapping[str, Tuple[List[float], List[float]]],
    least: float,
    floor: float,
) -> Tuple[float, List[Tuple[float, float]]]:
    """Find the edges of a current that does not ring: it must be calm before and after each edge.

    Then the window can be much longer than in _best_scan() for the same distance of two edges. So this scan also finds short
    pulses and slow edges. Return the window and the edges, or no edges. A sine wave has no calm part.
    """

    waves, areas = list(currents.values()), [sums[p] for p in currents]
    duration = times[-1] - times[0]
    window = duration * _PER_WINDOW / _MOST_GRID
    before = 0
    while window <= duration / 3.0:
        found = _scan(times, waves, areas, window, least, floor, _NEAR)
        last = range(max(0, len(found) - _DEFAULT_EDGE_LIMIT), len(found))
        good = 0
        for i in last:
            got = _measure(times, currents, sums, found[i][0], window, _room(times, found, i), 2)
            good += got.edge.clear and got.calm
        if found and good >= _MOST_CALM * len(last):
            if len(found) == before:
                return window, found
            before = len(found)
        else:
            before = 0
        window *= _FINER
    return 0.0, []


class _Found(NamedTuple):
    edges: List[Edge]
    total: int  # before the limit
    since: Optional[float]  # s, start of the part of the run that was searched, None: all of it
    rings: bool  # the current is not calm around the edges, so the steps are less exact


def _spread(waves: Sequence[Sequence[float]]) -> float:
    return max(max(v) - min(v) for v in waves)


def _choose_window(times: Sequence[float], different: Mapping[str, Sequence[float]], least: float) -> Tuple[float, float, float]:
    """Return the window, the smallest step of an edge and the distance of two edges in windows. A window of 0: no edges.

    The first search looks at the whole run. A long run has more periods than its grid can show, so each next search
    looks at a shorter part at the end, with shorter windows. The part with the best edges wins (see _CALM_EDGES), then the steepest.
    """
    everywhere = _STEP_FLOOR * _spread(list(different.values()))
    best = (0.0, 0.0, 0.0)
    rank = _UNCLEAR
    most = 0.0  # A/s, slope of the edges of the best result
    worse = 0
    span = times[-1] - times[0]
    first = 0
    while len(times) - first >= _LEAST_POINTS or not first:
        t = times[first:]
        cur = {pin: vals[first:] for pin, vals in different.items()}
        floor = max(_STEP_FLOOR * _spread(list(cur.values())), 0.1 * everywhere)  # the inrush at the start can be much larger than the edges
        cur = {pin: vals for pin, vals in cur.items() if max(vals) - min(vals) > 0.5 * floor}
        if not cur:
            break
        sums = {pin: _running_integrals(t, vals) for pin, vals in cur.items()}
        window, found = _calm_scan(t, cur, sums, least, floor)
        level, distance = (_CALM_EDGES, _NEAR) if found else (_UNCLEAR, _APART)
        edges = _build_edges(t, cur, sums, found, window, _DEFAULT_EDGE_LIMIT, moves=2).edges if found else []
        if not found:
            at = 0
            fit, tried = _best_scan(t, list(cur.values()), [sums[p] for p in cur], least, floor)
            for some, places in fit + tried:
                if len(fit) == at and level == _UNCLEAR:
                    break
                at += 1
                if at > len(fit) and (some >= window or len(places) < _LEAST_EDGES):
                    continue  # a long window has whole pulses in its gap: only a shorter one can show their edges
                built = _build_edges(t, cur, sums, places, some, _DEFAULT_EDGE_LIMIT)
                half = 0.5 * built.places
                new = _SINGLE_EDGES if built.single > half else _CLEAR_EDGES if sum(e.clear for e in built.edges) > half else _UNCLEAR
                if new > level:
                    level, window, found, edges = new, some, places, built.edges
                if level == _SINGLE_EDGES:
                    break
        if len(edges) >= (_LEAST_EDGES if first else 1):
            steep = sum(max(map(abs, e.steps.values())) / e.rise if e.rise > 0.0 else math.inf for e in edges) / len(edges)
            # Without a calm current, a short part shows the ringing itself as steep edges. So there the first good result stays.
            if level > rank or (level == rank == _CALM_EDGES and steep > _BETTER * most):
                rank, most = level, steep
                best = (window, max(least * max(s for _t, s in found), floor), distance)
                worse = -1
        if rank >= _SINGLE_EDGES:
            worse += 1
            if worse == 2:
                break
        span /= _NEXT_PART
        first = max(first + 1, bisect.bisect_right(times, times[-1] - span) - 1)
    return best


def _find_edges_with_total(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    window: Optional[float] = None,
    least: float = _DEFAULT_EDGE_LEAST,
    limit: int = _DEFAULT_EDGE_LIMIT,
) -> _Found:
    """Detect switching edges and also return the total count before applying limit."""
    nothing = _Found([], 0, None, False)
    if len(times) < 2 or not currents:
        return nothing
    if least < 0.0:
        raise ValueError("least must be non-negative.")
    if limit < 0:
        raise ValueError("limit must be non-negative.")
    if window is not None and window <= 0.0:
        raise ValueError("window must be positive.")

    t, cur = _validate_waveforms(times, currents)
    if t[-1] <= t[0]:
        return nothing
    floor = _STEP_FLOOR * _spread(list(cur.values()))
    if floor <= 0.0:
        return nothing
    # The two pins of a part have the same current: scan each current one time.
    different = {array("d", map(abs, vals)).tobytes(): pin for pin, vals in cur.items() if max(vals) > min(vals)}
    since = None
    if window is not None:
        used, distance = float(window), _APART
    else:
        used, floor, distance = _choose_window(t, {pin: cur[pin] for pin in different.values()}, least)
        if not used:
            return nothing
        least = 0.0  # the floor is now the smallest step of the best part
        first = bisect.bisect_right(t, t[-1] - _MOST_SCAN * used / _PER_WINDOW) - 1
        if first > 0:
            t, since = t[first:], t[first]
            cur = {pin: vals[first:] for pin, vals in cur.items()}
    sums = {pin: _running_integrals(t, vals) for pin, vals in cur.items()}
    large = [pin for pin in different.values() if max(cur[pin]) - min(cur[pin]) > 0.5 * floor]
    found = _scan(t, [cur[p] for p in large], [sums[p] for p in large], used, least, floor, distance) if large else []
    built = _build_edges(t, cur, sums, found, used, limit, grow=window is None, moves=2 if distance == _NEAR else 1)
    return _Found(built.edges, len(built.edges) + built.rest, since, built.rings)


def find_edges(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    window: Optional[float] = None,
    least: float = _DEFAULT_EDGE_LEAST,
    limit: int = _DEFAULT_EDGE_LIMIT,
) -> List[Edge]:
    """Find switching edges from piecewise-linear pin current waveforms."""
    return _find_edges_with_total(times, currents, window=window, least=least, limit=limit).edges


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
    window: Optional[float] = None,
    least: float = 0.1,
) -> LoopReport:
    """Find the hot loops of a switching circuit from simulated pin currents."""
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

    active_currents = {p: currents[p] for p in active_pins}
    edges, total_edges, since, rings = _find_edges_with_total(times, active_currents, window=window, least=_DEFAULT_EDGE_LEAST, limit=_DEFAULT_EDGE_LIMIT)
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
        notes.append("%d of %d edges are too slow or too near to the next edge for a clear step: their steps can be too small." % (unclear, len(edges)))

    pins_by_net: Dict[str, List[str]] = {}
    pins_by_part: Dict[str, List[str]] = {}
    for p in active_pins:
        pins_by_net.setdefault(nets[p], []).append(p)
        pins_by_part.setdefault(parts[p], []).append(p)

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
                    "rise": edge.rise,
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
                if edge.rise < float(rec["rise"]):  # type: ignore[arg-type]
                    rec["rise"] = edge.rise

    if bad_kcl > 0:
        notes.append(_KCL_MISSING_NOTE % bad_kcl)

    loops = [
        Loop(
            parts=rec["parts"],  # type: ignore[arg-type]
            pins=rec["pins"],  # type: ignore[arg-type]
            nets=rec["nets"],  # type: ignore[arg-type]
            step=float(rec["step"]),  # type: ignore[arg-type]
            rise=float(rec["rise"]),  # type: ignore[arg-type]
            count=len(rec["edge_indices"]),  # type: ignore[arg-type]
            share=float(rec["share"]),  # type: ignore[arg-type]
        )
        for rec in grouped.values()
    ]
    loops.sort(
        key=lambda lp: (
            -(lp.step / lp.rise if lp.rise > 0.0 else math.inf),
            tuple(_natural_key(p) for p in lp.parts),
            tuple(_natural_key(n) for n in lp.nets),
        )
    )
    return LoopReport(loops=loops, edges=edges, notes=notes)
