"""Problems before a run, limits after a run, and parts under stress."""

from __future__ import annotations

import json
import math
from threading import Event
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .. import bench as benchmod
from ..expr import ExprError, Value, Wave, number, parse, signals, unit_of
from ..kicad.design import is_ground_name, is_unconnected_net
from ..ngspice.deck import DeckError, describe
from ..ngspice.engine import Cancelled, EngineError
from ..parts.ics import TIMER_ASTABLE_HINT, amplifiers, supply_pins, timer_astable_nets
from ..parts.model import first_pin, norm
from ..project import Project
from ..values import with_unit

if TYPE_CHECKING:
    from .analysis import Point, Result, Simulator

_HARMLESS = ("connector", "dnp", "excluded", "open", "switch", "jumper", "protection", "crystal", "tvs")
_CONTACTS = ("fuse", "bead", "nettie", "jumper", "switch", "short")


# ---- parts that a result depends on ----------------------------------------------------------------------------------------------

def nets_of(project: Project, names: Iterable[str]) -> Tuple[Set[str], Set[str]]:
    """Return the nets and the parts that the names in V(), I() and P() stand for."""
    nets: Set[str] = set()
    refs: Set[str] = set()
    design = project.design
    for name in names:
        comp = design.components.get(name)
        pin = design.find_pin(name)
        if name in design.nets:
            nets.add(name)
        elif comp is not None:
            refs.add(name)
            nets.update(p.net for p in comp.pins.values() if p.net)
        elif pin is not None:
            refs.add(pin.ref)
            if pin.net:
                nets.add(pin.net)
        else:
            for item in project.bench["sources"] + project.bench["loads"]:
                if item["id"] == name:
                    for end in ("plus", "minus"):
                        try:
                            nets.add(design.resolve_net(item.get(end) or design.ground or ""))
                        except KeyError:
                            pass
                    break
            else:
                try:
                    nets.add(design.resolve_net(name))
                except KeyError:
                    pass
    return nets, refs


def influences(project: Project, nets: Iterable[str], through: Iterable[str] = ()) -> Set[str]:
    """Return the parts that set the voltage of the nets.

    The search stops at the ground and at nets that a bench source holds. At the output of a part it goes on with that part only.
    From the nets in through it goes to all parts: use it for the current of a bench source.
    """
    design, models = project.design, project.models
    stop = {design.ground}
    for item in project.bench["sources"]:
        if item.get("on", True):
            for end in ("plus", "minus"):
                try:
                    stop.add(design.resolve_net(item.get(end) or design.ground or ""))
                except KeyError:
                    pass
    out: Set[str] = set()
    seen: Set[Optional[str]] = set()
    visited: Set[Tuple[str, str]] = set()
    todo = list(nets)
    for net in through:
        if net != design.ground:
            seen.add(net)
            out.update(p.ref for p in design.nets.get(net, []) if models[p.ref].write is not None or p.type != "input")
    todo += [p.net for ref in out if models[ref].write is not None for p in design.components[ref].pins.values() if p.net]
    while todo:
        net = todo.pop()
        if net in seen or net in stop:
            continue
        seen.add(net)
        pins = design.nets.get(net, [])
        drivers = [p for p in pins if models[p.ref].kind not in _HARMLESS and (p.type in ("output", "power_out") or p.number in models[p.ref].outputs)]
        for p in drivers or [p for p in pins if models[p.ref].write is not None or p.type != "input"]:
            out.add(p.ref)
            if models[p.ref].write is None or (p.ref, p.unit) in visited:
                continue
            visited.add((p.ref, p.unit))
            todo += [q.net for q in design.components[p.ref].pins.values() if q.net and (q.unit == p.unit or q.type == "power_in")]
    return out


def influences_of(project: Project, expression: str) -> Set[str]:
    """Return the parts that the value of an expression depends on."""
    voltage: Set[str] = set()
    current: Set[str] = set()
    out: Set[str] = set()
    for kind, names in signals(parse(expression)):
        nets, refs = nets_of(project, names)
        bench_item = kind != "V" and names[0] not in project.design.components and project.design.find_pin(names[0]) is None
        (current if bench_item else voltage).update(nets)
        out |= refs
    return out | influences(project, voltage, current)


def assumptions(project: Project, refs: Iterable[str]) -> List[Dict[str, str]]:
    """Return the parts whose model is a guess, or that have no model. Fuses, beads and switches do not count."""
    out = []
    for ref in sorted(refs):
        m = project.models[ref]
        if m.limits.get("accepted") or m.kind in _CONTACTS and not m.issue:
            continue
        if m.write is None:
            if m.kind not in _HARMLESS or m.issue:
                out.append({"ref": ref, "why": "no model"})
        elif m.issue:
            out.append({"ref": ref, "why": m.issue})
        elif m.origin in ("generic", "stub"):
            out.append({"ref": ref, "why": "typical numbers" if m.origin == "generic" else "supply load only"})
    return out


def reasons(guesses: Sequence[Dict[str, str]]) -> str:
    """Return assumptions() as text, for example: D1, U1 (typical numbers), U4 (no model)."""
    groups: Dict[str, List[str]] = {}
    for g in guesses:
        groups.setdefault(g["why"], []).append(g["ref"])
    return ", ".join("%s (%s)" % (_some(refs, 8), why) for why, refs in groups.items())


# ---- checks of the bench ---------------------------------------------------------------------------------------------------------

def one_number(value: Value) -> float:
    """Return a result as one real number."""
    if isinstance(value, Wave):
        if len(value) != 1:
            raise ExprError("the expression gives a trace. Use max(), min(), avg(), at() or last() to get one number")
        value = value.y[0]
    if isinstance(value, complex):
        value = abs(value)
    if not math.isfinite(value):
        raise ExprError("the result is not a finite number")
    return float(value)


def empty_row(project: Project, check: Dict[str, Any]) -> Dict[str, Any]:
    """Return the row of a check that has no result yet."""
    analysis = dict(check.get("analysis") or project.bench["analysis"])
    try:
        name = describe(benchmod.normalize({"analysis": analysis})["analysis"])
    except benchmod.BenchError:
        name = str(analysis.get("type"))
    if check.get("heat"):
        target = str(check["heat"])
        expr = "T(all parts)" if target == "*" else "T(%s)" % target
        return {"name": check.get("name") or expr, "expr": expr, "heat": target, "value": None, "min": None, "max": None, "unit": "degC",
                "status": "error", "text": "", "assumes": [], "analysis": name}
    return {"name": check.get("name") or check["expr"], "expr": check["expr"], "value": None, "min": None, "max": None, "unit": unit_of(check["expr"], analysis.get("type") == "ac"),
            "status": "error", "text": "", "assumes": [], "analysis": name}


def limits_text(row: Dict[str, Any]) -> str:
    """Return the limits of a check as text, for example 4.8 V to 5.2 V."""
    low, high = ("" if row[k] is None else with_unit(row[k], row["unit"]) for k in ("min", "max"))
    if low and high:
        return "%s to %s" % (low, high)
    return "%s or more" % low if low else "%s or less" % high if high else "none"


def judge(project: Project, result: "Result", check: Dict[str, Any]) -> Dict[str, Any]:
    """Compare one check with a result."""
    row = empty_row(project, check)
    try:
        for key in ("min", "max"):
            if check.get(key) not in (None, ""):
                row[key] = number(check[key], result.values)
        if row["min"] is None and row["max"] is None:
            raise ExprError("the check has no limit. Give min, max or both")
        if row["min"] is not None and row["max"] is not None and row["min"] > row["max"]:
            raise ExprError("the minimum is above the maximum")
        row["value"] = v = one_number(result.value(check["expr"]))
    except ExprError as exc:
        row["text"] = str(exc)
        return row
    if not result.ok:
        row["text"] = "the run stopped early: %s" % (result.run.error or "ngspice failed")
        return row
    if row["min"] is not None and v < row["min"] or row["max"] is not None and v > row["max"]:
        row["status"] = "fail"
        row["text"] = "%s, but the limit is %s" % (with_unit(v, row["unit"]), limits_text(row))
        return row
    row["assumes"] = assumptions(project, influences_of(project, check["expr"]))
    doubts = (["it depends on %s" % reasons(row["assumes"])] if row["assumes"] else []) + result.deck.left_out
    row["status"] = "unverified" if doubts else "pass"
    if doubts:
        row["text"] = "in range, but " + "; ".join(doubts)
    return row


def run_checks(sim: "Simulator", project: Project, changes: Optional[Dict[str, Any]] = None, first: Optional["Result"] = None,
               cancel: Optional[Event] = None) -> List[Dict[str, Any]]:
    """Run the analyses that the checks need and return one row for each check. first is a finished run of the bench analysis."""
    checks = project.bench["checks"]
    groups: Dict[str, List[int]] = {}
    rows: List[Dict[str, Any]] = [{}] * len(checks)
    for i, c in enumerate(checks):
        if c.get("heat"):
            rows[i] = dict(empty_row(project, c), status="new", text="")
            continue
        groups.setdefault(json.dumps(c.get("analysis") or project.bench["analysis"], sort_keys=True), []).append(i)
    for key, members in groups.items():
        if cancel is not None and cancel.is_set():
            raise Cancelled("the run was stopped")
        result = first if first is not None and key == json.dumps(project.bench["analysis"], sort_keys=True) else None
        own = result is None
        try:
            if result is None:
                result = sim.run(project, json.loads(key), [checks[i]["expr"] for i in members], changes, cancel=cancel)
            for i in members:
                try:
                    rows[i] = judge(project, result, checks[i])
                except (EngineError, DeckError, benchmod.BenchError) as exc:
                    rows[i] = dict(empty_row(project, checks[i]), text=str(exc))
        except Cancelled:
            raise
        except (EngineError, DeckError, benchmod.BenchError) as exc:
            for i in members:
                rows[i] = dict(empty_row(project, checks[i]), text=str(exc))
        finally:
            if own and result is not None:
                result.run.close()
    return rows


# ---- stress ----------------------------------------------------------------------------------------------------------------------

def _mean(v: Value) -> float:
    if not isinstance(v, Wave):
        return float(v)  # type: ignore[arg-type]
    width = v.x[-1] - v.x[0]
    return sum((v.x[i + 1] - v.x[i]) * (v.y[i] + v.y[i + 1]) for i in range(len(v.x) - 1)) / 2 / width if width else float(v.y[-1])


def _high(v: Value) -> float:
    return float(max(v.y)) if isinstance(v, Wave) else float(v)  # type: ignore[arg-type]


def _low(v: Value) -> float:
    return float(min(v.y)) if isinstance(v, Wave) else float(v)  # type: ignore[arg-type]


def _peak(v: Value) -> float:
    return max(abs(_high(v)), abs(_low(v)))


def resistor_limit(watts: float, ambient: float) -> float:
    """Return the power rating of a thick film chip resistor at this ambient temperature (IEC 60115-8: 100 % up to 70 degC, 0 at 155 degC)."""
    if ambient <= 70.0:
        return watts
    if ambient >= 155.0:
        return 0.0
    return watts * (155.0 - ambient) / 85.0


def stress(project: Project, result: "Result", floating: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Return the parts that work outside or near their limits. Limits come from the value text, the package or typical data."""
    loose = set(floating)
    rows: List[Dict[str, Any]] = []
    if result.kind not in ("op", "tran", "dc"):
        return rows
    design = result.design
    try:
        ambient = number(project.bench["temperature"], result.values)
    except ExprError:
        ambient = 27.0

    def add(ref: str, what: str, value: float, limit: float, unit: str, level: str, text: str) -> None:
        rows.append({"ref": ref, "what": what, "value": value, "limit": limit, "unit": unit, "level": level, "text": text})

    def compare(ref: str, what: str, value: float, limit: float, unit: str, near: float = 0.8) -> None:
        if limit > 0 and value > limit * near:
            over = value > limit
            add(ref, what, value, limit, unit, "bad" if over else "warn", "%s %s: %s, limit %s" % (ref, what, with_unit(value, unit, 3), with_unit(limit, unit, 3)))

    def between(ref: str, plus: Sequence[str], minus: Sequence[str]) -> Optional[Value]:
        comp = design.components[ref]
        a, b = first_pin(comp, *plus), first_pin(comp, *minus)
        if a is None or b is None or a.net is None or b.net is None:
            return None
        return result.signal("V", (a.net, b.net))

    for ref, m in result.models.items():
        comp = design.components[ref]
        if m.write is None or m.two_pin and any(p.net is None or p.net in loose for p in comp.pins.values()):
            continue
        lim = m.limits
        try:
            level = _peak if result.kind == "dc" else _mean  # the points of a sweep are not a time
            if m.kind == "R" and lim.get("watts") and m.two_pin and m.p("R") > 0:
                v = result._voltage(ref)
                watts = level(Wave(v.x, [y * y for y in v.y], v.axis) if isinstance(v, Wave) else v * v) / m.p("R")
                if ambient <= 70.0:
                    compare(ref, "power", watts, lim["watts"], "W", 0.7)
                else:
                    rated = resistor_limit(lim["watts"], ambient)
                    if watts > (rated * 0.7 if rated > 0 else 1e-12):
                        over = watts > rated
                        add(ref, "power", watts, rated, "W", "bad" if over else "warn",
                            "%s power: %s, limit %s at %g degC ambient" % (ref, with_unit(watts, "W", 3), with_unit(rated, "W", 3), ambient))
            elif m.kind == "C" and m.two_pin:
                v = result._voltage(ref)
                if lim.get("volts"):
                    compare(ref, "voltage", _peak(v), lim["volts"], "V")
                plus = first_pin(comp, "+")
                if plus is not None or "polarized" in comp.part.lower() and "un" not in comp.part.lower():
                    lowest = _low(v) if plus is None or plus.number == m.pins[0] else -_high(v)
                    if lowest < -0.5:
                        add(ref, "polarity", lowest, 0.0, "V", "bad", "%s is reversed: %s across a polarised capacitor" % (ref, with_unit(lowest, "V", 3)))
            elif m.kind in ("L", "fuse", "led") and lim.get("amps"):
                compare(ref, "current", (_peak(result._current(ref)) if m.kind != "led" else level(result._current(ref))) / m.count, lim["amps"], "A")
            elif m.kind == "diode" and lim.get("volts_reverse"):
                compare(ref, "reverse voltage", -_low(result._voltage(ref)), lim["volts_reverse"], "V")
            elif m.kind == "zener" and lim.get("watts") and m.two_pin:
                v, cur = result._voltage(ref), result._current(ref)
                power = Wave(v.x, [abs(float(vy) * float(iy)) for vy, iy in zip(v.y, cur.y)], v.axis) if isinstance(v, Wave) and isinstance(cur, Wave) else abs(float(v) * float(cur))
                watts = level(power)
                limit = lim["watts"]
                if limit > 0 and watts > limit * 0.8:
                    suffix = " (package estimate)" if lim.get("watts_estimate") else ""
                    add(ref, "power", watts, limit, "W", "bad" if watts > limit else "warn",
                        "%s power: %s, limit %s%s" % (ref, with_unit(watts, "W", 3), with_unit(limit, "W", 3), suffix))
            elif m.kind == "mosfet":
                if lim.get("volts_ds"):
                    v2 = between(ref, ("D", "D1", "DRAIN"), ("S", "S1", "SOURCE"))
                    if v2 is not None:
                        compare(ref, "drain voltage", _peak(v2), lim["volts_ds"], "V")
                if lim.get("amps"):
                    d = first_pin(comp, "D", "D1", "DRAIN")
                    if d is not None and d.net:
                        compare(ref, "drain current", _peak(result._current(d.id)) / m.count, lim["amps"], "A")
            elif m.kind == "bjt":
                if lim.get("amps"):
                    c = first_pin(comp, "C", "C1", "COLLECTOR")
                    if c is not None and c.net:
                        compare(ref, "collector current", _peak(result._current(c.id)) / m.count, lim["amps"], "A")
                if lim.get("volts_ce"):
                    v2 = between(ref, ("C", "C1", "COLLECTOR"), ("E", "E1", "EMITTER"))
                    if v2 is not None:
                        compare(ref, "collector-emitter voltage", _peak(v2), lim["volts_ce"], "V")
            elif m.kind in ("opamp", "comparator"):
                rows += _amplifier(result, ref, m, loose)
            elif m.kind in ("regulator", "reference"):
                rows += _regulator(result, ref, m)
        except (ExprError, KeyError):
            continue
    for item in project.bench["sources"]:
        name = item["id"]
        if name in result.deck.supplies and item["type"] == "psu" and item.get("limit") not in (None, "", 0):
            limit, current = number(item["limit"], result.values), result._current(name)
            amps = _peak(current)
            output = amps
            if result.kind == "op":
                volts = number(item["volts"], result.values)
                output = math.tanh(volts / 0.01) * _mean(current)  # the output branch of the PSU model
            if output > 0.97 * limit:
                add(name, "current limit", amps, limit, "A", "bad", "%s is in current limit%s: %s. A net is overloaded or shorted" % (name, " at the DC operating point" if result.kind == "op" else "", with_unit(amps, "A", 3)))
    return sorted(rows, key=lambda r: (r["level"] != "bad", r["ref"]))


def _amplifier(result: "Result", ref: str, m: Any, loose: Set[str]) -> List[Dict[str, Any]]:
    comp, out = result.design.components[ref], []
    vp, vn = supply_pins(comp)
    if vp is None or vn is None or vp.net is None or vn.net is None:
        return out
    high, low = result.node_voltage(vp.net), result.node_voltage(vn.net)
    span = _high(result.signal("V", (vp.net, vn.net)))
    if m.limits.get("supply_max") and span > m.limits["supply_max"]:
        out.append({"ref": ref, "what": "supply", "value": span, "limit": m.limits["supply_max"], "unit": "V", "level": "bad",
                    "text": "%s has %s supply, limit %s" % (ref, with_unit(span, "V", 3), with_unit(m.limits["supply_max"], "V", 3))})
    elif 0.1 < span < 0.95 * m.limits.get("supply_min", 0):
        out.append({"ref": ref, "what": "supply", "value": span, "limit": m.limits["supply_min"], "unit": "V", "level": "warn",
                    "text": "%s has %s supply, but it needs %s" % (ref, with_unit(span, "V", 3), with_unit(m.limits["supply_min"], "V", 3))})
    if m.kind != "opamp" or result.kind != "op" or span < 0.5:
        return out
    for plus, minus, output in amplifiers(comp):
        nets = [comp.pins[n].net if n in comp.pins else None for n in (plus, minus, output)]
        if None in nets or loose.intersection(nets):  # type: ignore[arg-type]
            continue
        a, b, o = (float(result.node_voltage(n)) for n in nets)  # type: ignore[arg-type]
        if abs(a - b) > 0.02 and min(float(high) - o, o - float(low)) < 0.35 * span:  # type: ignore[arg-type]
            out.append({"ref": ref, "what": "saturation", "value": o, "limit": 0.0, "unit": "V", "level": "warn",
                        "text": "%s output (pin %s) is at its limit: the inputs differ by %s, so the feedback does not work" % (ref, output, with_unit(a - b, "V", 3))})
    return out


def _regulator(result: "Result", ref: str, m: Any) -> List[Dict[str, Any]]:
    comp, out = result.design.components[ref], []
    number_ = m.outputs[0] if m.outputs else ""
    net = comp.pins[number_].net if number_ in comp.pins else None
    if net is None:
        return out
    try:
        watts = (_peak if result.kind == "dc" else _mean)(result._power(ref))
        if watts > m.limits.get("watts", 1.0):
            out.append({"ref": ref, "what": "power", "value": watts, "limit": m.limits.get("watts", 1.0), "unit": "W", "level": "warn",
                        "text": "%s turns %s into heat. Check its cooling" % (ref, with_unit(watts, "W", 3))})
    except ExprError:
        pass
    if "Vout" in m.params and result.kind == "op":
        v, wanted = abs(float(result.node_voltage(net))), m.p("Vout")  # type: ignore[arg-type]
        if v < 0.97 * wanted:
            out.append({"ref": ref, "what": "regulation", "value": v, "limit": wanted, "unit": "V", "level": "bad" if v < 0.9 * wanted else "warn",
                        "text": "%s gives %s instead of %s: input too low, disabled or overloaded" % (ref, with_unit(v, "V", 3), with_unit(wanted, "V", 3))})
    return out


# ---- problems before a run -------------------------------------------------------------------------------------------------------

def preflight(project: Project, point: Optional["Point"] = None, analysis: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    """Return what can make a simulation wrong: missing ground, power or models. point adds what the operating point shows."""
    design, models, bench = project.design, project.models, project.bench
    out: List[Dict[str, Any]] = []

    def add(level: str, code: str, text: str, refs: Sequence[str] = (), nets: Sequence[str] = ()) -> None:
        out.append({"level": level, "code": code, "text": text, "refs": list(refs), "nets": list(nets)})

    if design.ground is None:
        add("error", "no-ground", "The design has no ground net. Choose the net that is 0 V.")
        return out
    for note in project.notes:
        add("warning", "schematic", note)
    if project.other_numbers():
        add("info", "other-number", "The bench has other numbers than the schematic, and KiSpice uses the bench: %s" % _some(project.other_numbers()))
    for item in bench["sources"] + bench["loads"] + bench["instruments"]:
        for end in ("plus", "minus"):
            if item.get(end):
                try:
                    design.resolve_net(item[end])
                except KeyError as exc:
                    add("error", "no-net", "%s: %s" % (item["id"], exc.args[0]))
    batteries = list(benchmod.schematic_batteries(design, models))
    if not batteries and not any(s.get("on", True) for s in bench["sources"]) and not any(m.origin == "kicad" for m in models.values()):
        add("error", "no-source", "No power source is connected. Add a supply to a power net.")
    if batteries:
        try:
            known = benchmod.values(bench)
        except ExprError:
            known = None
        for s in bench["sources"]:
            if known is None or not s.get("on", True) or s["type"] not in ("psu", "battery"):
                continue
            try:
                plus = design.resolve_net(s["plus"])
                minus = design.resolve_net(s["minus"]) if s.get("minus") else design.ground
                volts = number(s["volts"], known)
            except (KeyError, ExprError):
                continue
            for ref, p, n in batteries:
                if (plus, minus) not in ((p, n), (n, p)):
                    continue
                if not math.isclose(volts if plus == p else -volts, models[ref].p("V"), rel_tol=1e-9, abs_tol=1e-9):
                    add("warning", "parallel-battery", "%s and %s drive the same nets at different voltages; one can feed the other." % (s["id"], ref), [ref], [p, n])
    for u in benchmod.unpowered(design, models, bench):
        text = "%s feeds %s, but no supply drives it" % (u["net"], _some(u["pins"]))
        add("warning" if u["modelled"] else "info", "unpowered", text, sorted({p.rpartition(".")[0] for p in u["pins"]}), [u["net"]])
    others = [n for n in design.grounds() if n != design.ground and len(design.nets[n]) > 1]
    if others and point is not None:
        lost = [n for n in others if n in point.lost or abs(point.voltages.get(n) or 0.0) > 0.05]
        if lost:
            add("warning", "ground-split", "%s has no low-resistance path to %s. Connect the grounds, or add a 0 V source" % (_some(lost), design.ground), (), lost)
    for ref, m in models.items():
        if m.issue:
            add("warning", "model", "%s: %s" % (ref, m.issue), [ref])
        if m.write is not None and m.origin == "generic" and m.kind in ("opamp", "comparator"):
            missing = ["%s (%s)" % (p.number, p.name) for p in supply_pins(design.components[ref])
                       if p is not None and (not p.net or is_unconnected_net(design, p.net))]
            if missing:
                pins = "pins %s are" % " and ".join(missing) if len(missing) > 1 else "pin %s is" % missing[0]
                add("warning", "missing-power-pins", "%s: power %s not connected. Place the power unit or check its wiring." % (ref, pins), [ref])
    unfitted = [ref for ref, m in models.items() if m.kind == "dnp"]
    if unfitted:
        add("info", "unfitted", "Not fitted: %s" % _some(unfitted, 8), unfitted)
    excluded = [ref for ref, m in models.items() if m.kind == "excluded"]
    if excluded:
        add("info", "excluded", "Excluded from simulation: %s" % _some(excluded, 8), excluded)
    unused = benchmod.unused_variables(bench, project.imported.words if project.imported else ())
    if unused:
        add("info", "unused-variable", "No value uses the variable %s" % _some(unused))
    run_analysis = analysis or bench["analysis"]
    if run_analysis["type"] == "tran" and not run_analysis.get("startup"):
        try:
            known = benchmod.values(bench)
        except ExprError:
            known = None
        if known is not None:
            flat_psus: Set[str] = set()
            for s in bench["sources"]:
                if not s.get("on", True) or s.get("type") != "psu":
                    continue
                try:
                    if number(s.get("ramp") or 0.0, known) <= 0:
                        flat_psus.add(design.resolve_net(s["plus"]))
                except (KeyError, ExprError):
                    continue
            refs, nets = timer_astable_nets(design, models, flat_psus)
            if refs:
                add("warning", "timer-dc-start", TIMER_ASTABLE_HINT, refs, nets)
    out += _reversed_supplies(project, point)
    if point is not None:
        nets = sorted(n for n in point.floating if len(design.nets[n]) > 1 and not is_ground_name(n)
                      and any(models[p.ref].write is not None for p in design.nets[n]))
        led = sorted(n for n, roots in point.depends.items() if roots)
        if nets:
            text = "These nets and the nets that depend on them have no defined voltage: %s" % _some(led, 6) if led else "These nets have no defined voltage"
            add("warning" if led else "info", "floating", "Without a DC path: %s. %s" % (_some(nets, 6), text), (), nets)
        restless = sorted(n for n, roots in point.depends.items() if not roots)
        if restless:
            add("warning", "undefined", "No defined voltage: %s. A current of 1 pA changes it, because a gain is very high or the circuit has more than one state" % _some(restless, 6), (), restless)
    order = {"error": 0, "warning": 1, "info": 2}
    return sorted(out, key=lambda r: order[r["level"]])


def blockers(project: Project) -> str:
    """Return the errors of the bench that can stop ngspice, as one text. It is empty when there are none."""
    found = [r["text"] for r in preflight(project) if r["level"] == "error"]
    return "Correct this first: %s." % ("; ".join(found[:2]) + ("; and %d more" % (len(found) - 2) if len(found) > 2 else "")) if found else ""


def _reversed_supplies(project: Project, point: Optional["Point"]) -> List[Dict[str, Any]]:
    """Find op-amps and other parts with V+ below V-. Without an operating point the bench supplies give the voltages."""
    volts = point.voltages if point is not None else benchmod.supply_voltages(project.design, project.models, project.bench)
    out = []
    for ref, m in project.models.items():
        if m.write is None or m.kind not in ("opamp", "comparator", "timer", "kicad", "file", "ltspice", "spice"):
            continue
        comp = project.design.components[ref]
        vp, vn = supply_pins(comp)
        b = volts.get(vn.net) if vn is not None and vn.net else None
        vin = first_pin(comp, "VIN") if vn is not None and "GND" in norm(vn.name) else None  # VCC of a regulator is often the output of its own LDO
        for pin in (vp, vin):
            a = volts.get(pin.net) if pin is not None and pin.net else None
            if a is not None and b is not None and a < b - 0.3:
                out.append({"level": "error", "code": "reversed-supply", "refs": [ref], "nets": [pin.net, vn.net],
                            "text": "%s has its supply reversed: pin %s (%s) is at %s and pin %s (%s) at %s" % (ref, pin.number, pin.name, with_unit(a, "V", 3), vn.number, vn.name, with_unit(b, "V", 3))})
                break
    return out


def _some(names: Sequence[str], count: int = 4) -> str:
    return ", ".join(names[:count]) + (" and %d more" % (len(names) - count) if len(names) > count else "")
