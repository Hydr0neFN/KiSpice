"""Find the hot switching loops of a circuit from simulated pin currents."""

from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Set, Tuple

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
_LEAST_GRID = 20000  # grid points that the search for the window may use when the wave has only a few points
_KCL_MISSING_NOTE = "the currents do not add up at %d edges: a part has pins without a current"


@dataclass(frozen=True)
class Edge:
    """A switching edge detected from pin current waveforms."""

    time: float               # s, middle of the step
    rise: float               # s, 10 % to 90 % time of the pin with the largest step
    steps: Dict[str, float]   # A, step of the current INTO the part at each pin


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
    for k in range(n - 1):
        if t[k + 1] < t[k]:
            raise ValueError("times must be non-decreasing.")
    cur: Dict[str, List[float]] = {}
    for pin, vals in currents.items():
        if len(vals) != n:
            raise ValueError("current for pin %s has length %d, expected %d." % (pin, len(vals), n))
        cur[pin] = [float(v) for v in vals]
    return t, cur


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


def _levels(a0: float, a1: float, m0: float, m1: float, middle: float, window: float, to: float) -> float:
    """Fit a line to the wave in one window (least squares) and return its value at the time `to` after the middle."""
    area = a1 - a0
    return area / window + 12.0 * (m1 - m0 - middle * area) / (window * window * window) * to


def _step_at(times: Sequence[float], vals: Sequence[float], sums: Tuple[List[float], List[float]], t: float, window: float) -> Tuple[float, float]:
    """Return the level before and after the time t.

    Both levels are linear in the wave, with the same weights for each pin. So the steps of the pins of a net or
    of a part add up to zero when their currents do, also when the current rings after the edge.
    """
    gap = _GUARD * window
    marks = [_place(times, x) for x in (t - gap - window, t - gap, t + gap, t + gap + window)]
    a, m = _integrals_at(times, vals, sums, marks)
    far = gap + 0.5 * window
    return _levels(a[0], a[1], m[0], m[1], t - far, window, far), _levels(a[2], a[3], m[2], m[3], t + far, window, -far)


def _scan(
    times: Sequence[float],
    waves: Sequence[Sequence[float]],
    sums: Sequence[Tuple[List[float], List[float]]],
    window: float,
    least: float,
    floor: float,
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
    apart = _APART * _PER_WINDOW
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


def _best_scan(times: Sequence[float], waves: Sequence[Sequence[float]], sums: Sequence[Tuple[List[float], List[float]]], least: float, floor: float) -> Tuple[List[Tuple[float, List[Tuple[float, float]]]], int]:
    """Choose the window from the wave. Return a range of windows that find the same edges, the longest first, and the place of the best one.

    A long window averages the ringing, but it must fit between two edges. The number of real edges stays the same for a
    wide range of windows. The number of false edges in a ringing current changes with each window.
    """
    duration = times[-1] - times[0]
    most = max(_LEAST_GRID, len(times))
    tried: List[Tuple[float, List[Tuple[float, float]]]] = []
    window = duration / 8.0
    while duration / window * _PER_WINDOW <= most:
        tried.append((window, _scan(times, waves, sums, window, least, floor)))
        window /= 1.5
    best: List[Tuple[float, List[Tuple[float, float]]]] = []
    fastest = 0.0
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
        speed = sum(step for _t, step in found) / window
        if speed > fastest:  # a slow ringing between two capacitors also has a range, at longer windows
            fastest, best = speed, run
    return best, len(best) // 3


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


def _build_edge(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    sums: Mapping[str, Tuple[List[float], List[float]]],
    t: float,
    window: float,
) -> Edge:
    def steps_at(when: float) -> Tuple[Dict[str, Tuple[float, float]], str]:
        levels = {pin: _step_at(times, vals, sums[pin], when, window) for pin, vals in currents.items()}
        return levels, max(levels, key=lambda p: (abs(levels[p][1] - levels[p][0]), _natural_key(p)))

    reach = 2.0 * _GUARD * window
    levels, top = steps_at(t)
    before, after = levels[top]
    ends = _crossings(times, currents[top], t - reach, t + reach, before, after - before) if after != before else None
    if ends:
        t = min(max(0.5 * (ends[0] + ends[1]), times[0] + (1.0 + _GUARD) * window), times[-1] - (1.0 + _GUARD) * window)
        levels, top = steps_at(t)
    # A step that is slower than the search range gets this range as its rise time, so it never looks faster than it is.
    return Edge(time=t, rise=ends[1] - ends[0] if ends else 2.0 * reach, steps={pin: b - a for pin, (a, b) in levels.items()})


def _find_edges_with_total(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    window: Optional[float] = None,
    least: float = _DEFAULT_EDGE_LEAST,
    limit: int = _DEFAULT_EDGE_LIMIT,
) -> Tuple[List[Edge], int]:
    """Detect switching edges and also return the total count before applying limit."""
    if len(times) < 2 or not currents:
        return [], 0
    if least < 0.0:
        raise ValueError("least must be non-negative.")
    if limit < 0:
        raise ValueError("limit must be non-negative.")
    if window is not None and window <= 0.0:
        raise ValueError("window must be positive.")

    t, cur = _validate_waveforms(times, currents)
    if t[-1] <= t[0]:
        return [], 0
    floor = _STEP_FLOOR * max(max(v) - min(v) for v in cur.values())
    if floor <= 0.0:
        return [], 0
    sums = {pin: _running_integrals(t, vals) for pin, vals in cur.items()}
    # The two pins of a part have the same current, and a small current has no edge: scan each current one time.
    different = {tuple(abs(v) for v in vals[:: max(1, len(t) // 97)]): pin for pin, vals in cur.items() if max(vals) - min(vals) > 0.5 * floor}
    waves, areas = [cur[p] for p in different.values()], [sums[p] for p in different.values()]
    if window is not None:
        levels, at = [(float(window), _scan(t, waves, areas, float(window), least, floor))], 0
    else:
        levels, at = _best_scan(t, waves, areas, least, floor)
    if not levels:
        return [], 0
    while True:
        w, found = levels[at]
        edges = [_build_edge(t, cur, sums, when, w) for when, _score in (found[-limit:] if limit else [])]
        rises = sorted(e.rise for e in edges)
        if not at or not rises or rises[len(rises) // 2] <= _LONGEST_RISE * w:
            return edges, len(found)
        at -= 1  # the edge is longer than the part that the window leaves out, so the step is too small


def find_edges(
    times: Sequence[float],
    currents: Mapping[str, Sequence[float]],
    window: Optional[float] = None,
    least: float = _DEFAULT_EDGE_LEAST,
    limit: int = _DEFAULT_EDGE_LIMIT,
) -> List[Edge]:
    """Find switching edges from piecewise-linear pin current waveforms."""
    edges, _ = _find_edges_with_total(times, currents, window=window, least=least, limit=limit)
    return edges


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
    edges, total_edges = _find_edges_with_total(times, active_currents, window=window, least=_DEFAULT_EDGE_LEAST, limit=_DEFAULT_EDGE_LIMIT)
    if total_edges > _DEFAULT_EDGE_LIMIT:
        notes.append("Found %d switching edges; kept the last %d (limit %d)." % (total_edges, len(edges), _DEFAULT_EDGE_LIMIT))
    if not edges:
        notes.append("No switching edges found.")
        return LoopReport(loops=[], edges=[], notes=notes)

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
