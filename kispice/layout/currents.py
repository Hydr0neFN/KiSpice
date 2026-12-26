"""Turn solved net currents into closed 3D current segments for magnetic field calculations."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from kispice.emi import Segment, kirchhoff_error
from kispice.kicad.board import Board
from kispice.thermal.copper import CopperError, Place, solve_net
from kispice.thermal.grid import Settings, stackup
from kispice.thermal.solve import Cancelled

Point3 = Tuple[float, float, float]
DEFAULT_R0 = 0.1e-3  # m, default core radius for joins and part leads
KIRCHHOFF_LIMIT = 0.05
NOISE_FLOOR = 1e-9  # part of the largest current of all lines; below it a line of a net is rounding noise


@dataclass(frozen=True)
class Terminal:
    """One pin connection of a source, with complex peak current into the copper."""

    net: str
    pad: str                       # "REF.NUMBER"
    currents: Tuple[complex, ...]  # A peak, positive INTO THE COPPER, one for each spectrum line


@dataclass(frozen=True)
class Source:
    """A part, or a supply or load of the bench, with the current at each of its terminals."""

    name: str
    terminals: Tuple[Terminal, ...]
    bench: bool = False


@dataclass
class BoardCurrents:
    """Closed 3D current segments for each spectrum line, in metres."""

    lines: List[List[Segment]]        # emi.Segment for each spectrum line, in metres
    parts: List[List[Segment]]        # the pieces of "lines" that are inside a part or a bench source
    left_out: Dict[str, str]          # net -> reason, a net whose currents are missing
    rest: List[float]                 # for each line: largest current without a way back, as part of largest
    notes: List[str]


def _check_cancel(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _r6(v: float) -> float:
    r = round(float(v), 6)
    return 0.0 if r == 0.0 else r


def _zero(v: float) -> float:
    return 0.0 if v == 0.0 else v


def _to_m(x_mm: float, y_mm: float, z_m: float, side: str) -> Point3:
    sx = -1.0 if side == "back" else 1.0
    return (_zero(sx * x_mm * 1e-3), _zero(-y_mm * 1e-3), _zero(z_m))


def layer_heights(
    board: Board,
    settings: Optional[Settings] = None,
    plane: Optional[str] = None,
    side: str = "front",
) -> List[float]:
    """Return the height in metres of the middle of each copper layer."""
    if side not in ("front", "back"):
        raise ValueError("side must be 'front' or 'back'.")
    nl = len(board.stack)
    if nl == 0:
        return []
    t_cu, gaps, _total_m, _notes = stackup(board, settings)
    depth = [0.0] * nl
    for i in range(1, nl):
        depth[i] = depth[i - 1] + 0.5 * t_cu[i - 1] + gaps[i - 1] + 0.5 * t_cu[i]
    raw = [-d for d in depth] if side == "front" else depth
    if plane is not None:
        if plane not in board.stack:
            raise ValueError("Plane layer %s is not in the board stack." % plane)
        ref = board.stack.index(plane)
    else:
        ref = nl - 1 if side == "front" else 0
    base = raw[ref]
    return [_zero(h - base) for h in raw]


def _via_drills(board: Board) -> Dict[Tuple[int, float, float, int], float]:
    """Map (net_id, x_mm, y_mm, layer_idx) to via drill diameter in mm."""
    nl = len(board.stack)
    out: Dict[Tuple[int, float, float, int], float] = {}
    for (nid, vx, vy, _size, drill), (va, vz) in zip(board.vias, board.via_layers):
        d = float(drill)
        if d <= 0.0:
            continue
        rx, ry = _r6(vx), _r6(vy)
        lo = max(0, min(nl - 1, va))
        hi = max(lo, min(nl - 1, vz))
        for li in range(lo, hi + 1):
            key = (nid, rx, ry, li)
            if d > out.get(key, 0.0):
                out[key] = d
    return out


def _pad_viewer_flags(board: Board, viewer_idx: int) -> Dict[Tuple[str, str], bool]:
    """Map (net_name, 'REF.NUMBER') to True if any pad of that pin touches viewer_idx."""
    flags: Dict[Tuple[str, str], bool] = {}
    for p, lidx in zip(board.pads, board.pad_layers):
        ref = p.get("ref", "")
        num = p.get("num", "")
        nid = p.get("net", -1)
        if not ref or not num or nid < 0 or nid >= len(board.nets):
            continue
        key = (board.nets[nid], "%s.%s" % (ref, num))
        flags[key] = flags.get(key, False) or (viewer_idx in lidx)
    return flags


def board_segments(
    board: Board,
    sources: Sequence[Source],
    plane: Optional[Tuple[str, str]] = None,
    side: str = "front",
    settings: Optional[Settings] = None,
    block: float = 1.0,
    lift: float = 0.5,
    least: float = 1e-3,
    cancel: Optional[threading.Event] = None,
) -> BoardCurrents:
    """Solve all active nets and return closed 3D current segments for each spectrum line."""
    _check_cancel(cancel)
    if side not in ("front", "back"):
        raise ValueError("side must be 'front' or 'back'.")
    plane_layer: Optional[str] = None
    plane_net: Optional[str] = None
    plane_idx = -1
    if plane is not None:
        plane_layer, plane_net = plane
        if plane_layer not in board.stack:
            raise ValueError("Plane layer %s is not in the board stack." % plane_layer)
        plane_idx = board.stack.index(plane_layer)

    heights = layer_heights(board, settings=settings, plane=plane_layer, side=side)
    nl = len(board.stack)
    viewer_idx = 0 if side == "front" else max(0, nl - 1)
    lift_m = lift * 1e-3

    # Determine number of spectrum lines and validate terminal lengths.
    n_lines: Optional[int] = None
    pad_cur: Dict[str, Dict[str, List[complex]]] = {}
    net_order: List[str] = []
    for src in sources:
        for term in src.terminals:
            if n_lines is None:
                n_lines = len(term.currents)
            elif len(term.currents) != n_lines:
                raise ValueError("All terminals must have the same number of spectrum lines.")
            if term.net not in pad_cur:
                pad_cur[term.net] = {}
                net_order.append(term.net)
            row = pad_cur[term.net].get(term.pad)
            if row is None:
                pad_cur[term.net][term.pad] = [complex(c) for c in term.currents]
            else:
                for k, c in enumerate(term.currents):
                    row[k] += complex(c)

    if not n_lines:
        return BoardCurrents(lines=[], parts=[], left_out={}, rest=[], notes=[])

    left_out: Dict[str, str] = {}
    notes: List[str] = []

    # Largest current on each line across all nets and pads.
    line_max = [0.0] * n_lines
    for net in net_order:
        for vals in pad_cur[net].values():
            for k, c in enumerate(vals):
                a = abs(c)
                if a > line_max[k]:
                    line_max[k] = a

    # A line at or below this current holds only rounding noise (an even harmonic of a 50 % square wave).
    noise = NOISE_FLOOR * max(line_max)

    # Rule 4: leave out nets that are small in every line.
    small_count = 0
    for net in net_order:
        net_max = [max((abs(vals[k]) for vals in pad_cur[net].values()), default=0.0) for k in range(n_lines)]
        if all(line_max[k] <= noise or net_max[k] < least * line_max[k] for k in range(n_lines)):
            left_out[net] = "small"
            small_count += 1
    if small_count:
        word = "net" if small_count == 1 else "nets"
        notes.append("%d %s left out (current below %.3g of largest)." % (small_count, word, least))

    # Rule 3: Kirchhoff check per net and line; distribute small residuals to largest terminal.
    # A net gets no current on a line where it has only noise.
    silent: Set[Tuple[str, int]] = set()
    active_nets: List[str] = []
    for net in net_order:
        if net in left_out:
            continue
        pads = list(pad_cur[net].keys())
        bad = False
        for k in range(n_lines):
            vals = [pad_cur[net][p][k] for p in pads]
            if max(map(abs, vals), default=0.0) <= noise:
                silent.add((net, k))
                for p in pads:
                    pad_cur[net][p][k] = 0j
                continue
            err = kirchhoff_error(vals)
            if err > KIRCHHOFF_LIMIT:
                left_out[net] = "Kirchhoff error of %.1f%% on line %d." % (err * 100.0, k)
                bad = True
                break
            if vals:
                total = sum(vals)
                if total != 0j:
                    biggest = max(pads, key=lambda p: abs(pad_cur[net][p][k]))
                    pad_cur[net][biggest][k] -= total
        if not bad:
            active_nets.append(net)

    # Rules 5 and 6: solve each active net and build copper segments.
    drills = _via_drills(board)
    net_ids = {name: i for i, name in enumerate(board.nets)}
    net_places: Dict[str, Dict[str, Place]] = {}
    lines: List[List[Segment]] = [[] for _ in range(n_lines)]
    parts: List[List[Segment]] = [[] for _ in range(n_lines)]
    plane_places: List[Set[Point3]] = [set() for _ in range(n_lines)]

    for net in active_nets:
        _check_cancel(cancel)
        pads = list(pad_cur[net].keys())
        modes: List[Dict[str, float]] = []
        for k in range(n_lines):
            modes.append({p: pad_cur[net][p][k].real for p in pads})
            modes.append({p: pad_cur[net][p][k].imag for p in pads})
        try:
            res = solve_net(board, net, modes, settings=settings, cancel=cancel, flow=block)
        except CopperError as exc:
            left_out[net] = str(exc)
            continue
        net_places[net] = res.places
        nid = net_ids.get(net, -1)
        is_plane_net = plane_net is not None and net == plane_net
        other_plane_segs: Dict[Tuple[str, Place, Place], float] = {}

        for k in range(n_lines):
            combined: Dict[Tuple[str, Place, Place], List[float]] = {}
            for fl in res.flows[2 * k]:
                key = (fl.kind, fl.a, fl.b)
                entry = combined.get(key)
                if entry is None:
                    combined[key] = [fl.current, 0.0, fl.width]
                else:
                    entry[0] += fl.current
            for fl in res.flows[2 * k + 1]:
                key = (fl.kind, fl.a, fl.b)
                entry = combined.get(key)
                if entry is None:
                    combined[key] = [0.0, fl.current, fl.width]
                else:
                    entry[1] += fl.current

            for (kind, pa, pb), (re, im, width_mm) in combined.items():
                cur = complex(re, im)
                if cur == 0j:
                    continue
                if plane_idx >= 0 and pa[2] == plane_idx and pb[2] == plane_idx:
                    if is_plane_net:
                        continue
                    if (kind, pa, pb) not in other_plane_segs:
                        other_plane_segs[(kind, pa, pb)] = math.hypot(pb[0] - pa[0], pb[1] - pa[1])
                start = _to_m(pa[0], pa[1], heights[pa[2]], side)
                end = _to_m(pb[0], pb[1], heights[pb[2]], side)
                if is_plane_net and plane_idx >= 0:
                    if pa[2] == plane_idx:
                        plane_places[k].add(start)
                    if pb[2] == plane_idx:
                        plane_places[k].add(end)
                if kind in ("track", "zone"):
                    seg_w = width_mm * 1e-3
                    seg_r0 = 0.25 * seg_w if seg_w > 0.0 else DEFAULT_R0
                elif kind == "via":
                    seg_w = 0.0
                    drill_mm = drills.get((nid, pa[0], pa[1], pa[2]), 0.0)
                    seg_r0 = 0.5 * drill_mm * 1e-3 if drill_mm > 0.0 else DEFAULT_R0
                else:
                    seg_w = 0.0
                    seg_r0 = DEFAULT_R0
                lines[k].append(Segment(start, end, cur, r0=seg_r0, width=seg_w))

        if other_plane_segs:
            length_mm = sum(other_plane_segs.values())
            if length_mm > 0.0:
                notes.append("%.1f mm of net %s lie in the plane layer." % (length_mm, net))

    # Rule 7: close current paths inside parts and bench sources.
    on_viewer_map = _pad_viewer_flags(board, viewer_idx)
    bench_names: List[str] = []
    for src in sources:
        has_current = False
        for k in range(n_lines):
            grouped: Dict[Place, complex] = {}
            meta: Dict[Place, Tuple[bool, bool]] = {}  # (on_viewer, is_plane_net)
            order_places: List[Place] = []
            for term in src.terminals:
                if term.net in left_out or (term.net, k) in silent:
                    continue
                cur = complex(term.currents[k])
                if cur == 0j:
                    continue
                place = net_places.get(term.net, {}).get(term.pad)
                if place is None:
                    continue
                if place not in grouped:
                    grouped[place] = cur
                    meta[place] = (
                        on_viewer_map.get((term.net, term.pad), True),
                        plane_net is not None and term.net == plane_net,
                    )
                    order_places.append(place)
                else:
                    grouped[place] += cur
            active_places = [p for p in order_places if grouped[p] != 0j]
            if not active_places:
                continue
            has_current = True
            z_parts = [
                heights[viewer_idx] + lift_m if meta[p][0] else heights[p[2]] - lift_m
                for p in active_places
            ]
            z_mid = _zero(z_parts[0])
            mean_x = sum(p[0] for p in active_places) / len(active_places)
            mean_y = sum(p[1] for p in active_places) / len(active_places)
            mid = _to_m(mean_x, mean_y, z_mid, side)
            for p in active_places:
                cur = grouped[p]
                pad_pt = _to_m(p[0], p[1], heights[p[2]], side)
                over_pt = (pad_pt[0], pad_pt[1], z_mid)
                if meta[p][1] and plane_idx >= 0 and p[2] == plane_idx:
                    plane_places[k].add(pad_pt)
                if mid != over_pt:
                    seg = Segment(mid, over_pt, cur, r0=DEFAULT_R0, width=0.0)
                    parts[k].append(seg)
                    lines[k].append(seg)
                if over_pt != pad_pt:
                    seg = Segment(over_pt, pad_pt, cur, r0=DEFAULT_R0, width=0.0)
                    parts[k].append(seg)
                    lines[k].append(seg)
        if src.bench and has_current and src.name not in bench_names:
            bench_names.append(src.name)
    if bench_names:
        notes.append(
            "Bench equipment (%s): the current goes in and out right at the pads. The cables are not in the field."
            % ", ".join(bench_names)
        )

    # Rule 8: largest residual current not on the plane net at height 0, relative to largest current.
    rest: List[float] = []
    for k in range(n_lines):
        bal: Dict[Point3, complex] = {}
        i_max = 0.0
        for seg in lines[k]:
            bal[seg.start] = bal.get(seg.start, 0j) + seg.current
            bal[seg.end] = bal.get(seg.end, 0j) - seg.current
            a = abs(seg.current)
            if a > i_max:
                i_max = a
        if i_max == 0.0:
            rest.append(0.0)
        else:
            skip = plane_places[k]
            worst = max((abs(v) for pt, v in bal.items() if pt not in skip), default=0.0)
            rest.append(worst / i_max)

    return BoardCurrents(lines=lines, parts=parts, left_out=left_out, rest=rest, notes=notes)
