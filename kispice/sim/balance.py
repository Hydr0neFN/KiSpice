"""Power balance for an operating point or a finished transient."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional

from ..expr import ExprError, Wave, _window, integral
from ..project import Project
from .analysis import Result
from .heat import SILENT

MIN_INPUT = 1e-6  # 1 uW: below this, efficiency is not defined


@dataclass
class BalanceResult:
    """Power balance summary."""

    input: float
    loads: float
    losses: float
    efficiency: Optional[float]
    error: float
    parts: List[Dict[str, Any]] = field(default_factory=list)
    supplies: List[Dict[str, Any]] = field(default_factory=list)
    bench_loads: List[Dict[str, Any]] = field(default_factory=list)
    unknown: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    window: Optional[List[float]] = None

    def answer(self) -> Dict[str, Any]:
        return {
            "input": self.input,
            "loads": self.loads,
            "losses": self.losses,
            "efficiency": self.efficiency,
            "error": self.error,
            "parts": self.parts,
            "supplies": self.supplies,
            "bench_loads": self.bench_loads,
            "unknown": self.unknown,
            "notes": self.notes,
            "window": self.window,
        }


def _mean_value(value: Any, low: Optional[float], high: Optional[float]) -> float:
    if isinstance(value, Wave):
        if len(value) < 2:
            return float(value.y[0])
        part = _window(value, low, high) if low is not None or high is not None else value
        span = part.x[-1] - part.x[0]
        if span <= 0.0:
            raise ExprError("The window must be wider than 0.")
        return integral(part.x, [float(v) for v in part.y]) / span
    return float(value)


def power_balance(project: Project, result: Result, load_refs: Iterable[str] = (),
                  low: Optional[float] = None, high: Optional[float] = None) -> BalanceResult:
    """Compute the power balance from an operating point or transient Result."""
    if result.kind not in ("op", "tran"):
        raise ExprError("Power balance needs an operating point or a transient result.")
    if result.kind == "tran" and (low is not None or high is not None):
        _, x = result.axis()
        first, last = float(x[0]), float(x[-1])
        ends = sorted((first if low is None else low, last if high is None else high))
        slack = 1e-9 * (last - first)
        if ends[0] < first - slack or ends[1] > last + slack or not ends[0] < ends[1]:  # else each part looks unknown and the sums are 0
            raise ExprError("The window %g s to %g s is outside the run (%g s to %g s) or empty." % (ends[0], ends[1], first, last))
        low, high = max(ends[0], first), min(ends[1], last)
        win: Optional[List[float]] = [low, high]
    elif result.kind == "tran":
        _, x = result.axis()
        win = [x[0], x[-1]]
    else:
        win = None

    load_set = {r.strip() for r in load_refs if r and r.strip()}
    source_ids = {s["id"] for s in project.bench["sources"] if s.get("on", True)}
    bench_load_ids = {item["id"] for item in project.bench["loads"] if item.get("on", True)}

    supplies: List[Dict[str, Any]] = []
    bench_loads: List[Dict[str, Any]] = []
    parts: List[Dict[str, Any]] = []
    unknown: List[str] = []
    notes: List[str] = []

    charged = False
    input_power = 0.0
    load_power = 0.0
    all_taken = 0.0

    for item in project.bench["sources"]:
        name = item["id"]
        if name not in source_ids or name not in result.deck.supplies:
            continue
        try:
            watts = _mean_value(result._power(name), low, high)
        except ExprError:
            unknown.append(name)
            continue
        if watts < 0.0:
            taken = -watts
            load_power += taken
            all_taken += taken
            supplies.append({"id": name, "watts": watts, "charging": True})
            if taken >= MIN_INPUT:  # a signal source can take some nW over the window: that is no load
                charged = True
                notes.append("%s takes %.3g W (charging): counted as a load." % (name, taken))
        else:
            input_power += watts
            supplies.append({"id": name, "watts": watts, "charging": False})

    for item in project.bench["loads"]:
        name = item["id"]
        if name not in bench_load_ids or name not in result.deck.supplies:
            continue
        try:
            watts = _mean_value(result._power(name), low, high)
        except ExprError:
            unknown.append(name)
            continue
        load_power += watts
        all_taken += watts
        bench_loads.append({"id": name, "watts": watts})

    for ref in project.design.components:
        model = result.models.get(ref) or project.models.get(ref)
        if model is None or model.write is None:
            if model is None or model.kind not in SILENT and not (model.kind == "excluded" and len(project.design.components[ref].pins) < 2):
                unknown.append(ref)
            continue
        try:
            watts = _mean_value(result._power(ref), low, high)
        except ExprError:
            unknown.append(ref)
            continue
        if watts < 0.0 and (model.element in ("V", "I") or model.kind == "battery"):  # a source of the schematic
            input_power -= watts
            supplies.append({"id": ref, "watts": -watts, "charging": False})
            continue
        is_load = ref in load_set
        if is_load:
            load_power += watts
        all_taken += watts
        parts.append({"ref": ref, "watts": watts, "load": is_load})

    marked = bool(bench_loads) or any(p["load"] for p in parts) or charged
    for ref in sorted(load_set - {p["ref"] for p in parts}):
        notes.append("%s is no part with a known power, so it does not count as a load." % ref)
    if not marked:
        notes.append("No load is known, so there is no efficiency. Name the parts that are the load.")
    parts.sort(key=lambda r: -r["watts"])
    unknown.sort()
    losses = input_power - load_power
    error = input_power - all_taken
    efficiency: Optional[float] = None if input_power < MIN_INPUT or not marked else load_power / input_power

    if result.kind == "tran" and input_power >= MIN_INPUT and abs(error) > 0.02 * input_power:
        notes.append("The balance error is above 2 % of input: the window is not a whole number of periods or the circuit is still settling.")

    return BalanceResult(
        input=input_power,
        loads=load_power,
        losses=losses,
        efficiency=efficiency,
        error=error,
        parts=parts,
        supplies=supplies,
        bench_loads=bench_loads,
        unknown=unknown,
        notes=notes,
        window=win,
    )
