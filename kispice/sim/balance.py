"""Power balance for an operating point or a finished transient."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..expr import ExprError, Wave, _window, integral
from .analysis import NotMeasured, Result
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


def _stored(result: Result, ref: str, watts: float, low: float, high: float) -> float:
    """Return the power that goes into the store of a coil or a capacitor (negative: it gives energy back). Its resistance takes the rest.

    A capacitor: the charge that stays in it, times its mean voltage. A coil: the same with its flux and its current. In a settled circuit both are 0.
    """
    model, comp = result.models[ref], result.design.components[ref]
    kind = model.kind if model.kind in ("C", "L") else comp.prefix if len(comp.pins) == 2 else ""  # a model of the user has another kind
    if kind not in ("C", "L") or "R" in (model.kind, model.element):
        return 0.0
    pins = [p.id for p in comp.pins.values() if p.net]
    measured = [p for p in pins if p in result.deck.currents]
    if len(pins) != 2 or not measured:
        return min(watts, 0.0)
    one, other = measured[0], pins[1 - pins.index(measured[0])]
    volts, amps = result.trace("V(%s, %s)" % (one, other)), result.trace("I(%s)" % one)
    name = "ESR" if kind == "C" else "DCR"
    ohms = model.p(name) / model.count if name in model.params else 0.0
    if kind == "C":
        leak = model.count * _mean_value(volts, low, high) / model.p("Rpar") if "Rpar" in model.params and model.p("Rpar") else 0.0  # amperes
        return (_mean_value(amps, low, high) - leak) * (_middle(volts, low, high) - ohms * _middle(amps, low, high))
    if name not in model.params and model.element != "L":  # the coil of a user model can have any resistance
        return min(watts, 0.0)
    return (_mean_value(volts, low, high) - ohms * _mean_value(amps, low, high)) * _middle(amps, low, high)


def _middle(wave: Wave, low: float, high: float) -> float:
    """Return the value in the middle between the start and the end of the window."""
    part = _window(wave, low, high)
    return 0.5 * (float(part.y[0]) + float(part.y[-1]))


def _instrument_power(result: Result, plus: str, minus: str, ohms: float, farads: float,
                      low: Optional[float], high: Optional[float]) -> Tuple[float, float]:
    """Return (resistive, stored) watts for a bench instrument across (plus, minus)."""
    vp = result.node_voltage(plus)
    vm = result.node_voltage(minus)
    if isinstance(vp, Wave) or isinstance(vm, Wave):
        wave = vp if isinstance(vp, Wave) else vm
        if len(wave) < 2:
            v0 = float(vp.y[0] if isinstance(vp, Wave) else vp) - float(vm.y[0] if isinstance(vm, Wave) else vm)
            return ((v0 * v0) / ohms if ohms else 0.0), 0.0
        vp_y = [float(y) for y in vp.y] if isinstance(vp, Wave) else [float(vp)] * len(wave)
        vm_y = [float(y) for y in vm.y] if isinstance(vm, Wave) else [float(vm)] * len(wave)
        dv = Wave(wave.x, [a - b for a, b in zip(vp_y, vm_y)], wave.axis)
        part = _window(dv, low, high) if low is not None or high is not None else dv
        span = part.x[-1] - part.x[0]
        if span <= 0.0:
            raise ExprError("The window must be wider than 0.")
        ys = [float(y) for y in part.y]
        resistive = integral(part.x, [y * y for y in ys]) / (span * ohms) if ohms else 0.0
        cap = 0.5 * farads * (ys[-1] * ys[-1] - ys[0] * ys[0]) / span if farads else 0.0
        return resistive, cap
    v0 = float(vp) - float(vm)
    return ((v0 * v0) / ohms if ohms else 0.0), 0.0


def power_balance(result: Result, load_refs: Iterable[str] = (),
                  low: Optional[float] = None, high: Optional[float] = None) -> BalanceResult:
    """Compute the power balance from an operating point or transient Result.

    The sources, loads and parts are those of the run. The project can be different by now.
    """
    if result.kind not in ("op", "tran"):
        raise ExprError("Power balance needs an operating point or a transient result.")
    if result.deck.sense is not None:
        raise NotMeasured("The circuit is large, so this run holds only the currents that its traces need. The power balance needs the currents of all parts.")
    if result.kind == "tran" and (low is not None or high is not None):
        _, x = result.axis()
        first, last = float(x[0]), float(x[-1])
        ends = sorted((first if low is None else low, last if high is None else high))
        slack = 1e-9 * (last - first)
        if ends[0] < first - slack or ends[1] > last + slack or not ends[0] < ends[1]:  # else each part looks unknown and the sums are 0
            raise ExprError("The window %g s to %g s is outside the run (%g s to %g s) or empty." % (ends[0], ends[1], first, last))
        low, high = max(ends[0], first), min(ends[1], last)
        if not low < high:
            raise ExprError("The window starts at the end of the run (%g s)." % last)
        win: Optional[List[float]] = [low, high]
    elif result.kind == "tran":
        _, x = result.axis()
        win = [x[0], x[-1]]
    else:
        win = None

    load_set = {r.strip() for r in load_refs if r and r.strip()}

    supplies: List[Dict[str, Any]] = []
    bench_loads: List[Dict[str, Any]] = []
    parts: List[Dict[str, Any]] = []
    unknown: List[str] = []
    notes: List[str] = []

    charged = False
    input_power = 0.0
    load_power = 0.0
    all_taken = 0.0
    stored: Dict[str, float] = {}

    for name in result.deck.supplies:
        if name in result.deck.loads:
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

    for name in result.deck.loads:
        try:
            watts = _mean_value(result._power(name), low, high)
        except ExprError:
            unknown.append(name)
            continue
        load_power += watts
        all_taken += watts
        bench_loads.append({"id": name, "watts": watts})

    for ref, comp in result.design.components.items():
        model = result.models.get(ref)
        if model is None or model.write is None:
            if model is None or model.kind not in SILENT and not (model.kind == "excluded" and len(comp.pins) < 2):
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
        if win is not None and abs(watts) >= MIN_INPUT:
            stored[ref] = _stored(result, ref, watts, win[0], win[1])
        parts.append({"ref": ref, "watts": watts, "load": is_load})

    for name, (plus, minus, ohms, farads) in getattr(result.deck, "instruments", {}).items():
        try:
            resistive, cap = _instrument_power(result, plus, minus, ohms, farads, low, high)
        except ExprError:
            unknown.append(name)
            continue
        watts = resistive + cap
        all_taken += watts
        if win is not None and cap:
            stored[name] = cap
        parts.append({"ref": name, "watts": watts, "load": False})

    marked = bool(bench_loads) or any(p["load"] for p in parts) or charged
    counted = {item["id"] for item in bench_loads}
    for ref in sorted(load_set - {p["ref"] for p in parts}):
        if ref in counted:
            notes.append("%s is a load of the bench. It counts always, also without --load." % ref)
        else:
            notes.append("%s is no part with a known power, so it does not count as a load." % ref)
    if not marked:
        notes.append("No load is known, so there is no efficiency. Tick the parts that count as loads. On the command line, use --load REF.")
    parts.sort(key=lambda r: -r["watts"])
    unknown.sort()
    losses = input_power - load_power
    error = input_power - all_taken
    efficiency: Optional[float] = None if input_power < MIN_INPUT or not marked else load_power / input_power

    if result.kind == "tran" and input_power >= MIN_INPUT and abs(error) > 0.02 * input_power:
        notes.append("The balance error is above 2 %% of input: %s." % ("the power of some parts is unknown" if unknown else "set a smaller largest time step"))
    if sum(abs(w) for w in stored.values()) > 0.02 * max(input_power, load_power, MIN_INPUT):
        most = max(stored, key=lambda ref: abs(stored[ref]))
        notes.append(
            "Stored energy changed; use a settled window covering whole cycles before treating these powers as losses. "
            "Largest change: %s (%+.3g W)." % (most, stored[most]))
        if efficiency is not None and efficiency > 1.0:  # the parts gave back energy from before the window
            efficiency = None
            notes.append("The loads got more power than the supplies gave, so there is no efficiency for this window. Start it later, when the circuit has settled: on the command line, use --from and --to.")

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
