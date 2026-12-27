"""Joule loss, voltage drop and current density in the copper of a design."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..expr import ExprError, Wave
from ..kicad.board import Board
from ..kicad.design import Design
from ..ngspice.engine import Cancelled
from ..parts.model import Model
from ..thermal.copper import CopperError, TrackCurrent, ViaCurrent, pin_modes, solve_net
from ..thermal.grid import Settings
from ..thermal.solve import Cancelled as ThermalCancelled

MIN_CURRENT = 0.05  # A RMS. Leave out nets below this on every pin
BAL_TOL = 5e-3  # of the largest current of the net: ngspice stops at a rest. Measured on a buck converter: up to 5e-5
DROP_NOTE = 0.01  # warn when a voltage drop exceeds this share of the net voltage
MIN_VOLTAGE = 0.1  # V. Below this (e.g. ground), skip the relative drop note
SMALL_PART = 0.01  # of the largest current of the net: a bench terminal below it needs no pad of its own
TOP_MOST = 20  # tracks and vias with the most loss kept per net in the answer
CONNECTORS = ("J", "P", "CN", "X")

TempFunc = Callable[[int, float, float], float]


@dataclass
class NetSnapshot:
    """Pin current modes, mean currents, voltages and bench nets from one circuit run."""

    modes: Dict[str, List[Dict[str, float]]]
    voltages: Dict[str, Optional[float]]
    ends: Dict[str, List[str]] = field(default_factory=dict)  # the bench terminals on each net, for example "PSU1+". They have a current but no pad
    small: Set[str] = field(default_factory=set)  # nets of a transient that stay below MIN_CURRENT at all times
    unsure: Set[str] = field(default_factory=set)  # nets without any defined current
    stray: Dict[str, float] = field(default_factory=dict)  # A RMS that the instruments of the bench take from or give to each net


@dataclass
class NetHeat:
    """Copper heat summary for one net."""

    net: str
    loss: float
    drop: float  # largest RMS drop between two pins in V
    density: float  # hottest current density in A/mm2
    via_current: float  # highest via RMS current in A
    tracks: List[Dict[str, Any]] = field(default_factory=list)
    vias: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def answer(self) -> Dict[str, Any]:
        return {
            "net": self.net,
            "loss": self.loss,
            "drop": self.drop,
            "density": self.density,
            "via_current": self.via_current,
            "tracks": self.tracks,
            "vias": self.vias,
            "notes": list(self.notes),
        }


@dataclass
class CopperResult:
    """Copper Joule loss and summaries for all solved nets."""

    loss: float
    loss_map: Dict[Tuple[int, float, float], float]
    nets: List[NetHeat] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    skipped_small: int = 0
    state: str = "settled"  # settled, too hot or not settled
    turns: int = 0
    open: List[Dict[str, Any]] = field(default_factory=list)
    pads: List[Dict[str, Any]] = field(default_factory=list)

    def answer(self) -> Dict[str, Any]:
        return {
            "loss": self.loss,
            "state": self.state,
            "turns": self.turns,
            "skipped_small": self.skipped_small,
            "nets": [n.answer() for n in self.nets],
            "notes": list(self.notes),
            "open": list(self.open),
            "pads": list(self.pads),
        }


def _mean_wave(wave: Wave, start: Optional[float]) -> float:
    """Return the piecewise-linear mean of wave from start to its end."""
    if not wave.x or not wave.y:
        return 0.0
    t0 = float(wave.x[0]) if start is None else max(float(start), float(wave.x[0]))
    area = span = 0.0
    for x0, x1, y0, y1 in zip(wave.x, wave.x[1:], wave.y, wave.y[1:]):
        if x1 <= t0 or x1 <= x0:
            continue
        if x0 < t0:
            y0, x0 = y0 + (y1 - y0) * (t0 - x0) / (x1 - x0), t0
        area += (x1 - x0) * (y0 + y1) / 2.0
        span += x1 - x0
    return area / span if span > 0.0 else float(wave.y[-1])


def _bench_ends(result: Any) -> Dict[str, List[Tuple[str, str, float]]]:
    """Return for each net its bench terminals: (terminal, bench item, sign of the current into the copper)."""
    out: Dict[str, List[Tuple[str, str, float]]] = {}
    for name, (_vector, plus, minus) in result.deck.supplies.items():
        way = -1.0 if name in result.deck.loads else 1.0  # the current of a supply leaves its plus terminal, that of a load enters it
        out.setdefault(plus, []).append((name + "+", name, way))
        out.setdefault(minus, []).append((name + "-", name, -way))
    return out


def _extract(result: Any, start: Optional[float] = None, cancel: Optional[threading.Event] = None) -> Tuple[Dict[str, List[Dict[str, float]]], Set[str], Set[str]]:
    """Return for each net the current modes of its pins and bench terminals, positive into the copper. Then the small nets and the nets without a defined current.

    deck.currents is positive into the part, so a pin has the other sign here.
    """
    modes_by_net: Dict[str, List[Dict[str, float]]] = {}
    small: Set[str] = set()
    unsure: Set[str] = set()
    ends = _bench_ends(result)
    for net, pins in result.design.nets.items():
        _stop(cancel)
        sources = [(pin.id, pin.id, -1.0) for pin in pins if pin.id in result.deck.currents] + ends.get(net, [])
        if result.kind != "tran":
            now: Dict[str, float] = {}
            for key, name, way in sources:
                if name in result.unsure:
                    continue
                try:
                    now[key] = way * float(result._current(name))
                except ExprError:
                    continue
            modes_by_net[net] = [now] if now else []
            if sources and not now:
                unsure.add(net)
            continue
        waves: Dict[str, Wave] = {}
        for key, name, way in sources:
            try:
                w = result.trace("I(%s)" % name)
            except ExprError:
                continue
            waves[key] = Wave(w.x, [way * float(y) for y in w.y], w.axis)
        if waves and max((abs(y) for w in waves.values() for y in w.y), default=0.0) < MIN_CURRENT:  # the modes of a large net take seconds
            small.add(net)
            modes_by_net[net] = []
            continue
        modes_by_net[net] = pin_modes(waves, start=start) if waves else []
        if sources and not waves:
            unsure.add(net)
    return modes_by_net, small, unsure


def _strays(result: Any, start: Optional[float]) -> Dict[str, float]:
    """Return the RMS current of the bench instruments on each net. They have no pin, so this current is missing in the sum of the net."""
    out: Dict[str, float] = {}
    for plus, minus, ohms, farads in result.deck.instruments.values():
        try:
            a, b = result.node_voltage(plus), result.node_voltage(minus)
        except ExprError:
            continue
        if isinstance(a, Wave) or isinstance(b, Wave):
            x = a.x if isinstance(a, Wave) else b.x
            high, low = (v.y if isinstance(v, Wave) else [float(v)] * len(x) for v in (a, b))
            amps = _instrument_rms(x, [float(p) - float(q) for p, q in zip(high, low)], ohms, farads, start)
        else:
            amps = abs(float(a) - float(b)) / ohms
        for net in (plus, minus):
            out[net] = out.get(net, 0.0) + amps
    return out


def _instrument_rms(x: Sequence[float], volts: Sequence[float], ohms: float, farads: float, start: Optional[float]) -> float:
    area = span = 0.0
    for x0, x1, v0, v1 in zip(x, x[1:], volts, volts[1:]):
        if x1 <= x0 or start is not None and x1 <= start:
            continue
        edge = farads * (v1 - v0) / (x1 - x0)
        i0, i1 = v0 / ohms + edge, v1 / ohms + edge
        area += (x1 - x0) * (i0 * i0 + i0 * i1 + i1 * i1) / 3.0
        span += x1 - x0
    return math.sqrt(area / span) if span > 0.0 else 0.0


def net_modes(result: Any, start: Optional[float] = None) -> Dict[str, List[Dict[str, float]]]:
    """Return signed pin current modes per net (positive = from the part into the copper).

    Operating point: one mode. Transient: orthogonal pin_modes from start to end.
    """
    return _extract(result, start)[0]


def snapshot(result: Any, start: Optional[float] = None, cancel: Optional[threading.Event] = None) -> NetSnapshot:
    """Capture net current modes, voltages and bench nets before result closes."""
    modes, small, unsure = _extract(result, start, cancel)
    voltages: Dict[str, Optional[float]] = {}
    for net in result.design.nets:
        if result.kind != "tran":
            if net in result.lost:
                voltages[net] = None
            else:
                try:
                    voltages[net] = float(result.node_voltage(net))
                except ExprError:
                    voltages[net] = None
        else:
            try:
                v = result.node_voltage(net)
                voltages[net] = _mean_wave(v, start) if isinstance(v, Wave) else float(v)
            except ExprError:
                voltages[net] = None
    ends = {net: [key for key, _name, _way in found] for net, found in _bench_ends(result).items()}
    return NetSnapshot(modes=modes, voltages=voltages, ends=ends, small=small, unsure=unsure, stray=_strays(result, start))


def _rms(modes: Sequence[Mapping[str, float]], pin: str) -> float:
    return math.sqrt(math.fsum(m.get(pin, 0.0) ** 2 for m in modes))


def moved(old: NetSnapshot, new: NetSnapshot) -> float:
    """Return the largest change of the RMS current of a pin from one run to another, as a share of the largest current of its net."""
    worst = 0.0
    for net in set(old.modes) | set(new.modes):
        a, b = ({k: _rms(s.modes.get(net) or (), k) for m in s.modes.get(net) or () for k in m} for s in (old, new))
        most = max([*a.values(), *b.values()], default=0.0)
        if most >= MIN_CURRENT:
            worst = max(worst, max(abs(a.get(k, 0.0) - b.get(k, 0.0)) for k in {*a, *b}) / most)
    return worst


def _closed(modes: Sequence[Dict[str, float]], stray: float = 0.0) -> bool:
    """Tell whether the currents of each mode add up to zero. A small rest of the simulation goes to the largest current of the mode.

    stray is the current of the instruments. Below SMALL_PART of the largest current it can be missing too.
    """
    most = max((abs(v) for m in modes for v in m.values()), default=0.0)
    allowed = BAL_TOL * most + (1.1 * stray if stray <= SMALL_PART * most else 0.0)
    for m in modes:
        rest = math.fsum(m.values())
        if abs(rest) > allowed:
            return False
        if m and rest:
            m[max(m, key=lambda k: abs(m[k]))] -= rest
    return True


def _net_pads(net: str, design: Design, board: Board) -> Tuple[List[str], List[str], List[str]]:
    """Return (all_choices, connectors, pins) for a net on the board. Connector pads come first."""
    on_board = {"%s.%s" % (p["ref"], p["num"]) for p in board.pads if 0 <= p["net"] < len(board.nets) and board.nets[p["net"]] == net}
    pins = sorted({p.id for p in design.nets.get(net, ()) if p.id in on_board})
    connectors = [p for p in pins if design.components[p.rsplit(".", 1)[0]].prefix in CONNECTORS]
    others = [p for p in pins if p not in connectors]
    return connectors + others, connectors, pins


def _bench_pad(
    net: str, end: str, design: Design, board: Board, named: Mapping[str, str], nets: Optional[Mapping[str, str]] = None
) -> Tuple[Optional[str], str, List[str], bool]:
    """Return (pad or None, reason, all_choices, is_named) for a bench terminal.

    The user names it for the terminal ("PSU1+") or for the net. Without a name it is the connector pad of the net when there is only one.
    nets gives the net of each terminal. With it, PSU1- goes to the connector of PSU1+ when that connector has one pad on the net.
    """
    all_choices, choices, pins = _net_pads(net, design, board)
    pick = str(named.get(end) or "").strip() or str(named.get(net) or "").strip()
    if pick:
        return (pick, "", all_choices, True) if pick in pins else (None, "the pad %s for %s is not on this net" % (pick, end), all_choices, False)
    if len(choices) == 1:
        return choices[0], "", all_choices, False
    other = end[:-1] + ("-" if end.endswith("+") else "+")
    if choices and nets and other in nets:
        beside = _bench_pad(nets[other], other, design, board, named)[0]
        same = [p for p in choices if beside and p.rsplit(".", 1)[0] == beside.rsplit(".", 1)[0]]
        if len(same) == 1:
            return same[0], "", all_choices, False
    if choices:
        return None, "%s can be at %s. Name the pad" % (end, ", ".join(choices[:12])), all_choices, False
    return None, "it has no connector for %s. Name the pad: %s" % (end, ", ".join(pins[:12])), all_choices, False


def _place(
    net: str,
    modes: Sequence[Dict[str, float]],
    ends: Sequence[str],
    design: Design,
    board: Board,
    named: Mapping[str, str],
    tell: Callable[[str], None],
    open_out: Optional[List[Dict[str, Any]]] = None,
    pads_out: Optional[List[Dict[str, Any]]] = None,
    nets: Optional[Mapping[str, str]] = None,
) -> str:
    """Move the current of each bench terminal to its pad. Return the reason when that is not possible."""
    placed: List[Tuple[str, str, List[float]]] = []  # terminal, pad and its current in each mode
    peak = max((_rms(modes, k) for m in modes for k in m), default=0.0)
    last = ""
    first_why = ""
    open_rows: List[Dict[str, Any]] = []
    pad_rows: List[Dict[str, Any]] = []
    small: List[str] = []
    for end in sorted(ends, key=lambda k: -_rms(modes, k)):
        amps = _rms(modes, end)
        if amps:
            pad, why, all_choices, is_named = _bench_pad(net, end, design, board, named, nets)
            if pad is None and last and amps <= SMALL_PART * peak:  # a signal source on a supply net: its place changes nothing
                if named.get(end) or named.get(net):
                    small.append("Net %s: %s. Its current is small, so KiSpice uses %s." % (net, why, last))
                pad, is_named = last, False
            if pad is None:
                first_why = first_why or why
                if not open_rows or amps > SMALL_PART * peak:  # a small one follows the first terminal with a pad
                    open_rows.append({"net": net, "end": end, "choices": all_choices})
            else:
                last = last or pad
                pad_rows.append({"net": net, "end": end, "pad": pad, "choices": all_choices, "named": is_named})
                own = [m.get(end, 0.0) for m in modes]
                placed.append((end, pad, own))
                if not first_why:
                    for m in modes:
                        m[pad] = m.get(pad, 0.0) + m.get(end, 0.0)
        if not first_why:
            for m in modes:
                m.pop(end, None)
    if open_out is not None:
        open_out.extend(open_rows)
    if pads_out is not None:
        pads_out.extend(pad_rows)
    if first_why:
        return first_why  # the net is left out, so a note about the pad of a small terminal would be wrong
    for note in small:
        tell(note)
    _tell_meeting(net, placed, named, tell)
    return ""


def _tell_meeting(net: str, placed: Sequence[Tuple[str, str, List[float]]], named: Mapping[str, str], tell: Callable[[str], None]) -> None:
    """Tell where terminals at one pad cancel: the copper does not see the current between them. Many small terminals count together."""
    told: Set[str] = set()
    for i, (lead, pad, own) in enumerate(placed):  # the largest terminal first
        against = [(end, amps) for end, spot, amps in placed[i + 1:]
                   if spot == pad and math.fsum(a * b for a, b in zip(own, amps)) < -1e-9 * math.hypot(*own) * math.hypot(*amps) and not (named.get(lead) and named.get(end))]
        total = math.sqrt(math.fsum(math.fsum(column) ** 2 for column in zip(*(amps for _end, amps in against))))
        if pad in told or total < MIN_CURRENT:
            continue
        told.add(pad)
        names = ", ".join(end for end, _amps in against[:6]) + (" (and %d more)" % (len(against) - 6) if len(against) > 6 else "")
        tell("Net %s: the currents of %s and %s meet at the pad %s, so the copper does not see them. If one of them is at another place, name its pad." % (net, lead, names, pad))


def _most(items: Sequence[Any], *keys: Callable[[Any], Any]) -> List[Any]:
    """Return the TOP_MOST items of the first key, plus the largest item of each other key."""
    top = sorted(items, key=keys[0], reverse=True)[:TOP_MOST]
    for key in keys[1:]:
        best = max(items, key=key, default=None)
        if best is not None and not any(key(t) >= key(best) for t in top):
            top.append(best)
    return top


def _track_dict(t: TrackCurrent, layers: Sequence[str]) -> Dict[str, Any]:
    return {
        "layer": layers[t.layer] if 0 <= t.layer < len(layers) else str(t.layer),
        "ax": round(t.ax, 4),
        "ay": round(t.ay, 4),
        "bx": round(t.bx, 4),
        "by": round(t.by, 4),
        "width": round(t.width, 4),
        "current": t.current,
        "density": t.density,
        "loss": t.loss,
    }


def _via_dict(v: ViaCurrent, layers: Sequence[str]) -> Dict[str, Any]:
    a, b = v.layers
    return {
        "x": round(v.x, 4),
        "y": round(v.y, 4),
        "drill": round(v.drill, 4),
        "layers": [layers[a] if 0 <= a < len(layers) else str(a), layers[b] if 0 <= b < len(layers) else str(b)],
        "current": v.current,
        "density": v.density,
        "loss": v.loss,
    }


def _stop(cancel: Optional[threading.Event]) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled("cancelled")


def solve_copper(
    board: Board,
    design: Design,
    models: Mapping[str, Model],
    snap: NetSnapshot,
    settings: Optional[Settings] = None,
    pads: Optional[Mapping[str, str]] = None,
    temperature: Optional[TempFunc] = None,
    cancel: Optional[threading.Event] = None,
    tell: Optional[Callable[[str], None]] = None,
) -> CopperResult:
    """Solve copper Joule loss for all nets that pass current and balance rules. A net with a plane takes seconds, so tell gets the name of each net."""
    named = dict(pads or {})
    loss_map: Dict[Tuple[int, float, float], float] = {}
    nets_out: List[NetHeat] = []
    notes: List[str] = []
    seen_notes: Set[str] = set()
    open_out: List[Dict[str, Any]] = []
    pads_out: List[Dict[str, Any]] = []
    skipped_small = len(snap.small)
    undefined: List[str] = []
    total_loss = 0.0

    def add_note(text: str) -> None:
        if text not in seen_notes:
            seen_notes.add(text)
            notes.append(text)

    end_nets = {end: net for net, ends in snap.ends.items() for end in ends}
    terminals = sorted(end_nets)
    for key in sorted(named):
        if key not in terminals and key not in design.nets:
            add_note("The pad for %s has no effect: no active bench terminal or net has this name. Terminals: %s." % (key, ", ".join(terminals[:12]) or "none"))

    for net in sorted(snap.modes):
        _stop(cancel)
        raw_modes = snap.modes[net]
        if not raw_modes:
            if net in snap.unsure and net in board.nets:
                undefined.append(net)
            continue
        if max(_rms(raw_modes, k) for m in raw_modes for k in m) < MIN_CURRENT:
            skipped_small += 1
            continue
        if net not in board.nets:
            add_note("Net %s was left out of the copper heat: the board has no net of this name. Update the PCB from the schematic." % net)
            continue
        modes, stray = [dict(m) for m in raw_modes], snap.stray.get(net, 0.0)
        if not _closed(modes, stray):
            unknown = sorted({p.ref for p in design.nets.get(net, ())
                              if (models.get(p.ref) is None or models[p.ref].write is None) and design.components[p.ref].prefix not in CONNECTORS and len(design.components[p.ref].pins) > 1})
            rest = max(abs(math.fsum(m.values())) for m in raw_modes)
            why = " (no model for %s)" % ", ".join(unknown[:6]) if unknown else " (the instruments take %.2g A)" % stray if rest <= 1.1 * stray else ""
            add_note("Net %s was left out of the copper heat: its currents do not add up to zero%s." % (net, why))
            continue
        place_notes: List[str] = []
        why = _place(net, modes, snap.ends.get(net, ()), design, board, named, place_notes.append, open_out, pads_out, end_nets)
        if why:
            add_note("Net %s was left out of the copper heat: %s." % (net, why))
            continue
        if tell is not None:
            tell("Copper currents of %s" % net)
        try:
            res = solve_net(
                board,
                net,
                modes,
                settings=settings,
                temperature=temperature,
                cancel=cancel,
            )
        except ThermalCancelled as exc:
            raise Cancelled("cancelled") from exc
        except Cancelled:
            raise
        except CopperError as exc:
            add_note("Net %s was left out of the copper heat: %s" % (net, exc))
            continue

        for text in place_notes:
            add_note(text)
        total_loss += res.loss
        for key, watts in res.loss_map.items():
            loss_map[key] = loss_map.get(key, 0.0) + watts

        max_drop = res.drop_rms
        hot_density = max(
            [t.density for t in res.tracks] + [v.density for v in res.vias] + list(res.zone.values()),
            default=0.0,
        )
        max_via = max((v.current for v in res.vias), default=0.0)

        net_notes = list(res.notes)
        for text in res.notes:
            add_note(text)

        volts = snap.voltages.get(net)
        if volts is not None and abs(volts) >= MIN_VOLTAGE and max_drop > DROP_NOTE * abs(volts):
            msg = (
                "Net %s drops %.3g V (%.1f %% of %.3g V). The circuit does not see the resistance of the copper."
                % (net, max_drop, 100.0 * max_drop / abs(volts), volts)
            )
            net_notes.append(msg)
            add_note(msg)

        top_tracks = _most(res.tracks, lambda t: (t.loss, t.density, t.current), lambda t: t.density)
        top_vias = _most(res.vias, lambda v: (v.loss, v.current, v.density), lambda v: v.density, lambda v: v.current)
        nets_out.append(NetHeat(
            net=net,
            loss=res.loss,
            drop=max_drop,
            density=hot_density,
            via_current=max_via,
            tracks=[_track_dict(t, res.layers) for t in top_tracks],
            vias=[_via_dict(v, res.layers) for v in top_vias],
            notes=net_notes,
        ))

    if len(undefined) == 1:
        add_note("Net %s was left out of the copper heat: its currents have no defined value." % undefined[0])
    elif undefined:
        more = ", and %d more" % (len(undefined) - 12) if len(undefined) > 12 else ""
        add_note("%d nets were left out of the copper heat: their currents have no defined value (%s%s)." % (len(undefined), ", ".join(undefined[:12]), more))
    if skipped_small:
        word = "net was" if skipped_small == 1 else "nets were"
        notes.append("%d %s left out of the copper heat (below %.0f mA RMS on every pin)." % (skipped_small, word, MIN_CURRENT * 1000.0))

    nets_out.sort(key=lambda n: (-n.loss, -n.density, n.net))
    return CopperResult(loss=total_loss, loss_map=loss_map, nets=nets_out, notes=notes, skipped_small=skipped_small, open=open_out, pads=pads_out)
