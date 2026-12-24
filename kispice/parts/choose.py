"""Choose a simulation model for each part."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from ..kicad.design import Component
from ..kicad.spicefile import KicadPart
from ..values import is_unfitted, parse_number, parse_part_value
from . import discrete, ics
from .model import Model, Param, Writer, first_pin, norm, num, open_model, part_names, rise, terminals

_LEVEL = re.compile(r"\s*(?:dc\s*=?\s*)?(\{[^{}]*\}|[-+.\d]\S*)(?!.*\b(?:pulse|sine?|exp|pwl|sffm|am|trnoise|trrandom|external)\b)", re.I)  # a source without a waveform
_PLAIN_C = re.compile(r"[\d.]+(e[+-]?\d+)?[a-z]*( +(ic|m) *= *\S+)*", re.I)  # not a formula: ngspice makes other devices from it
_NO_MODEL_LIBS = re.compile(r"^(Connector|Mechanical|Graphic|TestPoint|MountingHole|Auxiliary)", re.I)


@dataclass
class Context:
    """What choose() needs besides the part."""

    kicad: Dict[str, KicadPart] = field(default_factory=dict)
    fit_dnp: bool = False
    bind: Optional[Callable[[Component, Dict[str, Any]], Model]] = None
    imported: Optional[Callable[[Component, Dict[str, Any]], Optional[Model]]] = None  # the model of a part that KiCad imported from LTspice


def _kicad_model(comp: Component, part: KicadPart) -> Model:
    m = Model(comp.ref, "kicad", "kicad", "SPICE model of the schematic: %s" % " ".join(part.tail.split())[:80], two_pin=len(part.pins) == 2)
    m.pins = tuple(part.pins)
    m.element = part.element[:1].upper()
    if m.element == "V":
        m.outputs = m.stiff = tuple(p for p in part.pins if p)
    m.capacitor = m.two_pin and m.element == "C" and bool(_PLAIN_C.fullmatch(part.tail.strip()))

    def write(w: Writer, mm: Model) -> None:
        letter, tail = part.element[0].upper(), part.tail
        level = _LEVEL.match(tail) if w.startup and letter in "VI" else None
        if level:
            tail += " " + rise(level.group(1))
        w.lines.append("%s_%s %s %s" % (letter, w.tag, " ".join(w.node(p) if p else "0" for p in part.pins), tail))

    m.write = write
    return m


def _stub(comp: Component, amps: float) -> Model:
    pins = [p for p in comp.pins.values() if p.type == "power_in" and p.net]
    minus = [p for p in pins if norm(p.name) in ("GND", "VSS", "GNDA", "AGND", "DGND", "PGND", "VEE", "V-", "EP", "PAD")]
    plus = [p for p in pins if p not in minus]
    if not plus or not minus:
        return open_model(comp, "KiSpice cannot find the supply pins of this part.", "stub", True, "Supply load")
    m = Model(comp.ref, "stub", "stub", "Supply load only", notes=["The part takes a constant supply current. Its other pins are open."])
    m.params["I"] = Param(amps, "A", 0.0, max(10 * amps, 0.1), False, "Supply current")
    nets: Dict[str, str] = {}
    for p in plus:
        nets.setdefault(p.net or "", p.number)

    def write(w: Writer, mm: Model) -> None:
        for i, number in enumerate(nets.values()):
            a, b = w.node(number), w.node(minus[0].number)
            w.add("B", str(i + 1), "%s %s I=%s*tanh(V(%s,%s)/0.5)" % (a, b, num(mm.p("I") / len(nets)), a, b))

    m.write = write
    return m


def _user_text(comp: Component, text: str) -> Model:
    """SPICE lines of the user. {1} or {VCC} stands for a pin, other names in braces are internal nodes."""
    from ..safety import safe_lines

    m = Model(comp.ref, "spice", "user", "SPICE lines of the bench")
    lines, dropped = safe_lines(text)
    m.notes += ["Removed: %s" % d for d in dropped]
    by_name: Dict[str, str] = {}
    for p in comp.pins.values():
        by_name.setdefault(norm(p.name), p.number)

    def write(w: Writer, mm: Model) -> None:
        def node(match: "re.Match[str]") -> str:
            key = match.group(1).strip()
            if key in comp.pins:
                return w.node(key)
            if norm(key) in by_name:
                return w.node(by_name[norm(key)])
            return w.local(re.sub(r"\W+", "_", key.lower()))

        for line in lines:
            head, _, rest = line.partition(" ")
            rest = re.sub(r"\{([^{}=*/+]+)\}", node, rest)
            if head.startswith("."):
                w.lines.append("%s %s" % (head, rest))
            else:
                w.lines.append("%s_%s_%s %s" % (head[0], w.tag, head[1:], rest))

    m.write = write
    return m


def _switch(comp: Component, state: str) -> Model:
    text = " ".join((comp.part, comp.description)).lower()
    name = comp.part.upper()
    pins = {norm(p.name): p.number for p in comp.pins.values()}
    numbers = sorted(comp.pins, key=lambda n: (len(n), n))
    units = [[comp.pins[n] for n in nums if n in comp.pins] for _, nums in comp.units] or [list(comp.pins.values())]
    if all({"A", "B", "C"} <= {norm(p.name) for p in u} for u in units):
        states = ["A", "C", "open"]
        state = state if state in states else "A"
        pairs = []
        for u in units:
            named: Dict[str, List[str]] = {}
            for p in u:
                named.setdefault(norm(p.name), []).append(p.number)
            if state != "open":
                pairs += list(zip(named["B"], named[state]))
        m = discrete.short(comp, "Switch, %s" % ("open" if state == "open" else "B to %s" % state), pairs, 0.05)
    elif "DIP" in name and len(numbers) % 2 == 0:
        count = len(numbers) // 2
        states = ["open", "closed"]
        bits = state if re.fullmatch(r"[01]{%d}" % count, state) else ("1" * count if state == "closed" else "0" * count)
        pairs = [(numbers[i], numbers[-1 - i]) for i in range(count) if bits[i] == "1"]
        m = discrete.short(comp, "DIP switch %s" % bits, pairs, 0.05)
        state = bits
    else:
        ends = terminals(comp)
        if ends is None:
            return open_model(comp, "Switch with %d pins: no model. Write SPICE lines to connect its pins." % len(numbers), "switch", False, "Switch")
        states = ["open", "closed"]
        normally_closed = bool(re.search(r"normally.closed|_NC\b|_NC_", text + " " + comp.part, re.I))
        state = state if state in states else ("closed" if normally_closed else "open")
        m = discrete.short(comp, "Switch, %s" % state, [ends] if state == "closed" else [], 0.05)
    m.kind, m.states, m.state = "switch", states, state
    if not pins:
        m.notes.append("The part has no pins.")
    return m


def _jumper(comp: Component, state: str) -> Model:
    name = comp.part
    numbers = sorted(comp.pins, key=lambda n: (len(n), n))
    if len(numbers) == 2:
        default = "closed" if re.search(r"bridged|_NC|closed", name + comp.description.replace("open", ""), re.I) else "open"
        state = state if state in ("open", "closed") else default
        m = discrete.short(comp, "Jumper, %s" % state, [(numbers[0], numbers[1])] if state == "closed" else [])
        m.states = ["open", "closed"]
    elif len(numbers) == 3:
        found = re.search(r"Bridged(\d+)", name)
        states = ["open", "12", "23", "123"]
        state = state if state in states else (found.group(1) if found else "open")
        pairs = {"open": [], "12": [("1", "2")], "23": [("2", "3")], "123": [("1", "2"), ("2", "3")]}.get(state, [])
        m = discrete.short(comp, "Jumper, %s" % (state if state == "open" else "pins %s" % "+".join(state)), pairs)
        m.states = states
    else:
        return open_model(comp, "Jumper with %d pins: no model." % len(numbers), "jumper", False, "Jumper")
    m.kind, m.state = "jumper", state
    return m


def _battery(comp: Component, override: Dict[str, Any]) -> Model:
    plus, minus = first_pin(comp, "+"), first_pin(comp, "-")
    text = str(override.get("value") or comp.value)
    volts = re.search(r"(\d+(?:\.\d+)?)\s*V", text, re.I)
    v = float(volts.group(1)) if volts else 3.0 if re.search(r"CR\d{4}|BR\d{4}", text, re.I) else 3.7 if re.search(r"li.?(ion|po)|18650|14500", text, re.I) else None
    if plus is None or minus is None or v is None:
        return open_model(comp, "The battery voltage is not in the value %r. Enter a value such as 3.7V." % text, "battery", True, "Battery")
    m = Model(comp.ref, "battery", "generic", "Battery %s V" % num(v), two_pin=True)
    m.params = {"V": Param(v, "V", 0.0, v * 1.5, False, "Voltage"), "Ri": Param(0.1, "ohm", 1e-3, 100.0, True, "Internal resistance")}
    m.pins, m.outputs = (plus.number, minus.number), (plus.number,)

    def write(w: Writer, mm: Model) -> None:
        w.add("V", "", "%s %s DC %s" % (w.local("e"), w.node(minus.number), num(mm.p("V"))))
        w.add("R", "i", "%s %s %s" % (w.local("e"), w.node(plus.number), num(max(mm.p("Ri"), 1e-4))))

    m.write = write
    return m


def _kind(comp: Component) -> str:
    """Return the class of a part from its library name, its description and its reference."""
    lib, part, prefix = comp.lib, comp.part.upper(), comp.prefix
    text = " ".join((comp.part, comp.description, comp.keywords)).lower()
    count = len(comp.pins)
    if _NO_MODEL_LIBS.match(lib) or prefix in ("J", "P", "CN", "CON", "TP", "H", "MH", "FID", "LOGO", "MK", "SH", "X", "Y") and "crystal" not in text:
        return "connector"
    if lib == "Jumper" or prefix in ("JP", "SJ") or "solderjumper" in part.lower():
        return "jumper"
    if "nettie" in part.lower() or prefix == "NT":
        return "nettie"
    if re.match(r"CRYSTAL|RESONATOR", part) or "crystal" in text and count <= 4:
        return "crystal"
    if re.match(r"(POLY)?FUSE|CIRCUITBREAKER|AMMETER", part) or prefix == "F":
        return "fuse"
    if re.match(r"BATTERY", part) or prefix in ("BT", "BAT"):
        return "battery"
    if re.match(r"(L_)?FERRITE|FERRITEBEAD", part) or prefix == "FB" or "ferrite bead" in text:
        return "bead"
    if lib == "Switch" or prefix == "SW" or re.match(r"SW_", part):
        return "switch"
    if re.match(r"THERMISTOR", part) or prefix in ("TH", "NTC", "PTC") or "thermistor" in text:
        return "ptc" if "ptc" in text else "ntc"
    if re.match(r"R_POT|R_TRIM", part) or prefix == "RV" and count == 3 or "potentiometer" in text and count == 3 and "digital" not in text:
        return "pot"
    if re.match(r"VARISTOR|SPARKGAP", part) or "varistor" in text:
        return "protection"
    if re.match(r"R_(PACK|NETWORK|ARRAY)", part) or prefix in ("RN", "RP"):
        return "rarray"
    if lib == "Diode_Bridge" or re.match(r"D_BRIDGE", part) or "bridge rectifier" in text:
        return "bridge"
    if lib == "LED" or re.match(r"LED", part) or prefix == "LED" or re.match(r"light emitting", text):
        return "led"
    if re.match(r"D_TVS|TVS", part) or "tvs" in text or "transient voltage" in text or "esd" in text and prefix == "D":
        return "tvs"
    if re.match(r"D_ZENER", part) or "zener" in text:
        return "zener"
    if lib == "Transistor_BJT" or re.match(r"Q_(NPN|PNP|DUAL_NPN|DUAL_PNP)", part) or re.search(r"\b(npn|pnp)\b", text) and count <= 8 and prefix in ("Q", "T", "TR", "U"):
        return "bjt"
    if "jfet" in text or re.match(r"Q_[NP]JFET", part):
        return "jfet"
    if lib == "Transistor_FET" or re.match(r"Q_[NP]MOS", part) or re.search(r"[np]-?(ch|channel)\b.*(fet|mos)|[np]mos\b|mosfet", text) and count <= 9 and prefix in ("Q", "T", "TR", "M", "U"):
        return "mosfet"
    if lib == "Comparator" or "comparator" in text and "op amp" not in text:
        return "comparator"
    if lib == "Amplifier_Operational" or re.search(r"op.?amp|operational amplifier", text):
        return "opamp"
    if lib == "Regulator_Linear" or re.search(r"linear (voltage )?regulator|low.?drop.?out|\bldo\b", text):
        return "regulator"
    if lib == "Reference_Voltage" or re.search(r"voltage reference|shunt (regulator|reference)", text):
        return "shunt" if first_pin(comp, "K", "CATHODE") and first_pin(comp, "A", "ANODE") else "reference"
    if lib == "Timer" and re.search(r"555|556", text) or re.search(r"\b(ne|lm|tlc|icm7|lmc|sa|se)555", text):
        return "timer"
    if lib.startswith("Isolator") or prefix in ("OK", "OC") or "optocoupler" in text:
        return "optocoupler"
    if lib == "Diode" or re.match(r"D(_|$)", part) or prefix in ("D", "CR") and count <= 6:
        return "diode"
    if count >= 2 and (re.match(r"R(_|$)", part) or prefix == "R" and count <= 4):
        return "R"
    if count >= 2 and (re.match(r"C(P?)(_|$)", part) or prefix == "C" and count <= 3):
        return "C"
    if count >= 2 and (re.match(r"L(_|$)", part) or prefix == "L" and count <= 4):
        return "L"
    return "unknown"


def _by_table(comp: Component, override: Dict[str, Any]) -> Optional[Model]:
    """Recognise a part with an unknown library by its part number."""
    from . import partdb

    names = part_names(comp, override)
    if partdb.opamp(names) and ics.amplifiers(comp):
        return ics.opamp(comp, override)
    if partdb.comparator(names) and ics.amplifiers(comp):
        return ics.comparator(comp, override)
    if partdb.adjustable(names) and first_pin(comp, "ADJ", "FB", "VFB"):
        return ics.regulator(comp, override)
    return None


def generic(comp: Component, override: Dict[str, Any], kind: str = "") -> Model:
    """Return the ideal or generic model of a part."""
    kind = kind or _kind(comp)
    state = str(override.get("state") or "")
    if kind in ("R", "C", "L"):
        return discrete.passive(comp, kind, override)
    if kind == "connector":
        return open_model(comp, "Connector or mechanical part: open.", "connector", False, "Connector")
    if kind == "jumper":
        return _jumper(comp, state)
    if kind == "switch":
        return _switch(comp, state)
    if kind == "nettie":
        numbers = sorted(comp.pins, key=lambda n: (len(n), n))
        m = discrete.short(comp, "Net tie", [(numbers[0], n) for n in numbers[1:]])
        m.kind = "nettie"
        return m
    if kind == "fuse":
        ends = terminals(comp)
        m = discrete.short(comp, "Fuse %s" % comp.value, [ends] if ends else [], 0.05, "generic")
        m.kind = "fuse"
        rating = re.search(r"(\d+(?:\.\d+)?)\s*(m)?A", comp.value)
        if rating:
            m.limits["amps"] = float(rating.group(1)) * (1e-3 if rating.group(2) else 1.0)
        return m
    if kind == "bead":
        ends = terminals(comp)
        if ends is None:
            return open_model(comp, "Ferrite bead with unknown pins.", "bead", True, "Ferrite bead")
        ohms = re.search(r"(\d+(?:\.\d+)?)\s*(k)?\s*(?:R|ohms?|@)", str(override.get("value") or comp.value).replace("\u03a9", "ohm").replace("\u2126", "ohm"), re.I)
        z = float(ohms.group(1)) * (1e3 if ohms.group(2) else 1.0) if ohms else 600.0
        m = Model(comp.ref, "bead", "generic", "Ferrite bead %s ohm at 100 MHz" % num(z), two_pin=True, pins=ends, write=discrete.write_bead)
        m.params = {"Z": Param(z, "ohm", z / 10, z * 10, True, "Impedance at 100 MHz"), "DCR": Param(0.1, "ohm", 1e-3, 5.0, True, "DC resistance")}
        if not ohms:
            m.notes.append("The impedance is not in the value: 600 ohm is a guess.")
        return m
    if kind == "battery":
        return _battery(comp, override)
    if kind == "pot":
        return discrete.pot(comp, override)
    if kind == "rarray":
        return discrete.resistor_array(comp, override) or open_model(comp, "KiSpice cannot read this resistor array. Write SPICE lines.", "rarray", True, "Resistor array")
    if kind in ("ntc", "ptc"):
        return discrete.thermistor(comp, override, kind == "ntc")
    if kind in ("diode", "led", "zener", "tvs"):
        return discrete.diode(comp, override, kind)
    if kind == "bridge":
        return discrete.bridge(comp)
    if kind == "bjt":
        return discrete.bjt(comp, override)
    if kind == "mosfet":
        return discrete.mosfet(comp, override)
    if kind == "jfet":
        return discrete.jfet(comp)
    if kind == "opamp":
        return ics.opamp(comp, override)
    if kind == "comparator":
        return ics.comparator(comp, override)
    if kind in ("regulator", "reference"):
        return ics.regulator(comp, override, kind == "reference")
    if kind == "shunt":
        return ics.shunt_reference(comp, override)
    if kind == "timer":
        return ics.timer555(comp, override)
    if kind == "optocoupler":
        found = ics.optocoupler(comp, override)
        if found:
            return found
    if kind == "crystal":
        return open_model(comp, "Crystal: open. An oscillator does not start in this simulation.", "crystal", False, "Crystal")
    if kind == "protection":
        return open_model(comp, "Surge protection: open in normal operation.", "protection", False, "Surge protection")
    found = _by_table(comp, override)
    if found:
        return found
    m = open_model(comp, "KiSpice has no model for this part. Its pins are open.", "unknown", True, "No model")
    return m


def choose(comp: Component, override: Optional[Dict[str, Any]] = None, context: Optional[Context] = None) -> Model:
    """Return the model of a part. override is the entry of the part in the bench file."""
    override, context = override or {}, context or Context()
    m = _choose(comp, override, context)
    for name, value in (override.get("params") or {}).items():
        if name in m.params:
            m.params[name].value = parse_number(value)
        else:
            m.notes.append("The bench sets %s, but this model has no such parameter." % name)
    if override.get("accept"):
        m.limits["accepted"] = 1.0
    return m


def _choose(comp: Component, override: Dict[str, Any], context: Context) -> Model:
    spec = override.get("model") or {}
    kind = spec.get("type", "")
    fitted = override.get("fitted")
    if fitted is False:
        return open_model(comp, "Not fitted (set in the bench).", "dnp", False, "Not fitted")
    if fitted is not True and not context.fit_dnp:
        if comp.dnp:
            return open_model(comp, "Not fitted (DNP in the schematic).", "dnp", False, "Not fitted")
        if is_unfitted(comp.value) and not override.get("value"):
            return open_model(comp, "Not fitted (the value says so).", "dnp", False, "Not fitted")
    if kind == "open":
        return open_model(comp, "Open (set in the bench).", "open", False, "Open")
    if kind == "short":
        ends = terminals(comp)
        return discrete.short(comp, "Short circuit (set in the bench)", [ends], origin="user") if ends else open_model(comp, "Only a part with two terminals can be a short circuit.", "short", True)
    if kind == "stub":
        return _stub(comp, parse_number(spec.get("amps", 0.0)))
    if kind == "spice":
        return _user_text(comp, str(spec.get("text", "")))
    if kind in ("file", "ltspice"):
        if context.bind is None:
            return open_model(comp, "Model files are not available here.", kind, True)
        return context.bind(comp, spec)
    if kind == "generic":
        return generic(comp, override, spec.get("kind", ""))
    if comp.exclude_from_sim:
        return open_model(comp, "Excluded from simulation in the schematic.", "excluded", False, "Excluded")
    found = context.imported(comp, override) if context.imported else None
    if found is not None:
        return found
    if comp.explicit_model():
        part = context.kicad.get(comp.ref)
        if part is not None and re.match(r"[A-Za-z]", part.element) and any(part.pins):
            return _kicad_model(comp, part)
        fallback = generic(comp, override)
        fallback.notes.insert(0, "The SPICE model of the schematic did not load. KiSpice uses its own model.")
        return fallback
    return generic(comp, override)
