"""Models of passive parts, diodes and transistors."""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..kicad.design import Component
from ..values import normalize, parse_part_value, with_unit
from . import partdb
from .model import VT, Model, Param, Writer, devices, first_pin, norm, num, open_model, part_names, terminals


def diode_parameters(points: Sequence[Tuple[float, float]]) -> Tuple[float, float, float]:
    """Return IS, N and RS of a diode that passes three (current, voltage) points."""
    (i1, v1), (i2, v2), (i3, v3) = points
    a1, b1, c1 = math.log(i2 / i1), i2 - i1, v2 - v1
    a2, b2, c2 = math.log(i3 / i2), i3 - i2, v3 - v2
    det = a1 * b2 - a2 * b1
    nvt, rs = (c1 * b2 - c2 * b1) / det, (a1 * c2 - a2 * c1) / det
    if rs < 0 or nvt < 0.6 * VT:
        rs, nvt = 0.0, max((v3 - v1) / math.log(i3 / i1), 0.6 * VT)
    return i2 / math.exp((v2 - i2 * rs) / nvt), nvt / VT, rs


# ---- passive parts ---------------------------------------------------------------------------------------------------------------

def _write_r(w: Writer, m: Model) -> None:
    a, b = m.pins
    r = m.p("R")
    w.add("R", "", "%s %s %s" % (w.node(a), w.node(b), num(1e-3 if r <= 0 else max(r, 1e-6))))


def _write_c(w: Writer, m: Model) -> None:
    a, b = m.pins
    esr = m.p("ESR")
    if esr > 0:
        w.add("R", "esr", "%s %s %s" % (w.node(a), w.local("e"), num(esr)))
        w.add("C", "", "%s %s %s" % (w.local("e"), w.node(b), num(m.p("C"))))
    else:
        w.add("C", "", "%s %s %s" % (w.node(a), w.node(b), num(m.p("C"))))


def _write_l(w: Writer, m: Model) -> None:
    a, b = m.pins
    w.add("R", "dcr", "%s %s %s" % (w.node(a), w.local("e"), num(max(m.p("DCR"), 1e-4))))
    w.add("L", "", "%s %s %s" % (w.local("e"), w.node(b), num(m.p("L"))))


def write_bead(w: Writer, m: Model) -> None:
    a, b = m.pins
    w.add("R", "dcr", "%s %s %s" % (w.node(a), w.local("e"), num(max(m.p("DCR"), 1e-4))))
    w.add("R", "ac", "%s %s %s" % (w.local("e"), w.node(b), num(max(m.p("Z"), 0.1))))
    w.add("L", "", "%s %s %s" % (w.local("e"), w.node(b), num(max(m.p("Z"), 0.1) / (2 * math.pi * 40e6))))


def passive(comp: Component, kind: str, override: Dict[str, Any]) -> Model:
    text = str(override.get("value") or comp.value)
    value = parse_part_value(kind, text)
    what = {"R": "Resistor", "C": "Capacitor", "L": "Inductor"}[kind]
    m = Model(comp.ref, kind, "ideal", "%s %s" % (what, text), two_pin=True)
    pins = terminals(comp)
    if pins is None:
        return open_model(comp, "%s with %d pins: no model. Choose a model or write SPICE lines." % (what, len(comp.pins)), issue=True)
    if value.value is None:
        m.origin = "open"
        m.issue = (value.note or "The value %r is not a number." % text) + " Enter the value."
        return m
    m.pins = pins
    v = value.value
    unit = {"R": "ohm", "C": "F", "L": "H"}[kind]
    m.params[kind] = Param(v, unit, v / 10 if v else 0.0, v * 10 if v else 1e3, v > 0, what)
    if value.note:
        m.notes.append(value.note)
    default = {"R": 0.01, "C": 0.10, "L": 0.20}[kind]
    m.limits["tolerance"] = value.tolerance if value.tolerance is not None else default
    if value.volts:
        m.limits["volts"] = value.volts
    if kind == "R":
        m.limits["watts"] = value.watts or _package_watts(comp.footprint)
        m.write = _write_r
    elif kind == "C":
        m.params["ESR"] = Param(0.0, "ohm", 0.0, 1.0, False, "Series resistance")
        m.write, m.capacitor = _write_c, True
    else:
        m.params["DCR"] = Param(1e-3, "ohm", 0.0, 1.0, False, "Winding resistance")
        if value.amps:
            m.limits["amps"] = value.amps
        m.write = _write_l
    return m


def _package_watts(footprint: str) -> float:
    m = re.search(r"_(01005|0201|0402|0603|0805|1206|1210|1812|2010|2512)_", footprint + "_")
    table = {"01005": 0.031, "0201": 0.05, "0402": 0.0625, "0603": 0.1, "0805": 0.125, "1206": 0.25, "1210": 0.5, "1812": 0.75, "2010": 0.75, "2512": 1.0}
    return table[m.group(1)] if m else 0.25


def short(comp: Component, title: str, pins: Sequence[Tuple[str, str]], ohms: float = 1e-3, origin: str = "ideal") -> Model:
    m = Model(comp.ref, "short", origin, title, two_pin=len(pins) == 1 and len(comp.pins) == 2)
    m.params["R"] = Param(ohms, "ohm", 1e-3, 10.0, True, "Resistance")

    def write(w: Writer, mm: Model) -> None:
        for i, (a, b) in enumerate(pins):
            w.add("R", str(i + 1), "%s %s %s" % (w.node(a), w.node(b), num(max(mm.p("R"), 1e-4))))

    m.write = write
    return m


def pot(comp: Component, override: Dict[str, Any]) -> Model:
    value = parse_part_value("R", str(override.get("value") or comp.value))
    if value.value is None:
        return open_model(comp, "The value %r is not a resistance. Enter the value." % comp.value, "pot", True, "Potentiometer")
    numbers = sorted(comp.pins, key=lambda n: (len(n), n))
    wiper = next((p.number for p in comp.pins.values() if norm(p.name) in ("W", "WIPER")), numbers[1])
    ends = [n for n in numbers if n != wiper][:2]
    m = Model(comp.ref, "pot", "ideal", "Potentiometer %s" % comp.value)
    m.params["R"] = Param(value.value, "ohm", value.value / 10, value.value * 10, True, "Total resistance")
    m.params["wiper"] = Param(0.5, "", 0.0, 1.0, False, "Wiper (0 = pin %s)" % ends[0])
    m.limits["tolerance"] = value.tolerance or 0.2

    def write(w: Writer, mm: Model) -> None:
        x = min(max(mm.p("wiper"), 0.0), 1.0)
        w.add("R", "a", "%s %s %s" % (w.node(ends[0]), w.node(wiper), num(max(mm.p("R") * x, 0.1))))
        w.add("R", "b", "%s %s %s" % (w.node(wiper), w.node(ends[1]), num(max(mm.p("R") * (1 - x), 0.1))))

    m.write = write
    return m


def resistor_array(comp: Component, override: Dict[str, Any]) -> Optional[Model]:
    value = parse_part_value("R", str(override.get("value") or comp.value))
    pairs: List[Tuple[str, str]] = []
    common = [p.number for p in comp.pins.values() if norm(p.name) == "COMMON"]
    groups: Dict[str, List[str]] = {}
    for p in comp.pins.values():
        g = re.match(r"R(\d+)\.(\d)$", norm(p.name))
        if g:
            groups.setdefault(g.group(1), []).append(p.number)
    if common:
        pairs = [(common[0], p.number) for p in comp.pins.values() if re.match(r"R\d+$", norm(p.name))]
    elif groups:
        pairs = [(v[0], v[1]) for v in groups.values() if len(v) == 2]
    else:
        numbers = sorted(comp.pins, key=lambda n: (len(n), n))
        if len(numbers) % 2 == 0 and all(n.isdigit() for n in numbers):
            pairs = [(numbers[i], numbers[-1 - i]) for i in range(len(numbers) // 2)]
    if not pairs or value.value is None:
        return None
    m = short(comp, "Resistor array %s" % comp.value, pairs, value.value)
    m.kind = "R array"
    m.params["R"] = Param(value.value, "ohm", value.value / 10, value.value * 10, True, "Resistance of each element")
    m.limits["tolerance"] = value.tolerance or 0.05
    return m


def thermistor(comp: Component, override: Dict[str, Any], ntc: bool) -> Model:
    value = parse_part_value("R", str(override.get("value") or comp.value))
    pins = terminals(comp)
    if value.value is None or pins is None:
        return open_model(comp, "The value %r is not a resistance. Enter the value." % comp.value, "thermistor", True, "Thermistor")
    m = Model(comp.ref, "thermistor", "generic", "%s thermistor %s" % ("NTC" if ntc else "PTC", comp.value), two_pin=True)
    m.params["R25"] = Param(value.value, "ohm", value.value / 10, value.value * 10, True, "Resistance at 25 C")
    m.params["T"] = Param(25.0, "C", -40.0, 125.0, False, "Temperature of the thermistor")
    if ntc:
        m.params["B"] = Param(3950.0, "K", 2500.0, 4800.0, False, "B value")
    m.notes.append("The thermistor has its own temperature. It does not follow the circuit temperature.")

    def write(w: Writer, mm: Model) -> None:
        t = mm.p("T") + 273.15
        r = mm.p("R25") * (math.exp(mm.p("B") * (1 / t - 1 / 298.15)) if ntc else 1.0)
        w.add("R", "", "%s %s %s" % (w.node(pins[0]), w.node(pins[1]), num(max(r, 1e-3))))

    m.write = write
    return m


# ---- diodes and transistors ------------------------------------------------------------------------------------------------------

_ZENER_PACKAGE_WATTS = [
    (r"SOD[-_]?523|SC[-_]?79", 0.15),
    (r"SOD[-_]?323|SC[-_]?76", 0.2),
    (r"SOT[-_]?23|TO[-_]?236", 0.25),
    (r"SOD[-_]?123|SOD[-_]?80|MINIMELF|DO[-_]?35", 0.5),
    (r"DO[-_]?41|DO[-_]?214AC|(?<![A-Z0-9])SMA(?![A-Z0-9])", 1.0),
    (r"DO[-_]?214AA|(?<![A-Z0-9])SMB(?![A-Z0-9])", 2.0),
    (r"DO[-_]?214AB|(?<![A-Z0-9])SMC(?![A-Z0-9])|DO[-_]?201", 3.0),
]


def _zener_watts(comp: Component, names: Sequence[str]) -> Tuple[Optional[float], bool]:
    """Return (watts, is_estimate) from value/description, known part family, or package footprint."""
    for text in list(names) + [comp.description]:
        found = re.search(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(m)?W(?![A-Za-z0-9])", text, re.I)
        if found:
            w = float(found.group(1)) * (1e-3 if found.group(2) else 1.0)
            if w > 0:
                return w, False
    known = partdb.zener_watts(list(names))
    if known is not None:
        return known, False
    fp = comp.footprint.upper()
    for pattern, watts in _ZENER_PACKAGE_WATTS:
        if re.search(pattern, fp):
            return watts, True
    return None, False


def _diode_card(points: Sequence[Tuple[float, float]], cj: float, tt: float, bv: float, ibv: float = 1e-6, extra_rs: float = 0.0) -> str:
    is_, n, rs = diode_parameters(points)
    return "D(IS=%s N=%s RS=%s CJO=%s TT=%s BV=%s IBV=%s)" % tuple(num(v) for v in (is_, n, rs + extra_rs, cj, tt, bv, ibv))


def _sim_pin_map(comp: Component) -> Dict[str, str]:
    """Return {SPICE_PIN_NAME: pin_number} from Sim.Pins when all named pins exist on the part."""
    raw = comp.fields.get("Sim.Pins", "").strip()
    if not raw:
        return {}
    out: Dict[str, str] = {}
    for item in raw.split():
        if "=" not in item:
            continue
        num_str, name = item.split("=", 1)
        num_str, key = num_str.strip(), norm(name)
        if num_str in comp.pins and key:
            out[key] = num_str
    return out


def _diode_pairs(comp: Component) -> Optional[List[Tuple[str, str]]]:
    """Return (anode, cathode) pin pairs."""
    pins = [p for p in comp.pins.values() if p.type != "no_connect"]
    sim = _sim_pin_map(comp)
    if len(comp.pins) == 2 and sim:
        a = next((sim[k] for k in ("A", "ANODE", "+") if k in sim), None)
        k = next((sim[k] for k in ("K", "C", "CATHODE", "-") if k in sim), None)
        if a and k and a != k:
            return [(a, k)]
    by = {norm(p.name): p for p in pins}
    text = " ".join((comp.part, comp.description, comp.value)).lower()
    an = [p.number for p in pins if norm(p.name) in ("A", "+", "ANODE")]
    ca = [p.number for p in pins if norm(p.name) in ("K", "C", "-", "CATHODE")]
    mid = [p.number for p in pins if norm(p.name) in ("COMMON", "COM", "AK", "KA", "A/K", "K/A")]
    if mid and len(an) == 1 and len(ca) == 1:
        return [(an[0], mid[0]), (mid[0], ca[0])]
    if len(comp.units) > 1:
        pairs = []
        for _, numbers in comp.units:
            a, k = [n for n in numbers if n in an], [n for n in numbers if n in ca]
            if len(a) == 1 and len(k) == 1:
                pairs.append((a[0], k[0]))
        if pairs:
            return pairs
    if an and ca and (len(an) == 1 or len(ca) == 1):
        return [(a, k) for a in an for k in ca]
    if len(an) == len(ca) and len(an) > 1:
        return list(zip(sorted(an), sorted(ca)))
    two = terminals(comp)
    if two and not an and not ca and "A1" not in by:
        return [(two[1], two[0])]
    numbers = sorted(p.number for p in pins)
    if numbers == ["1", "2", "3"]:
        if "common anode" in text or re.search(r"(BAT54A|BAW56|-06\b|BAT160A)", comp.part):
            return [("3", "1"), ("3", "2")]
        if "common cathode" in text or re.search(r"(BAT54C|BAV70|-05\b|BAT160C)", comp.part):
            return [("1", "3"), ("2", "3")]
        if "series" in text or re.search(r"(BAT54S|BAV99|-04\b|BAT160S)", comp.part):
            return [("1", "3"), ("3", "2")]
    return None


def diode(comp: Component, override: Dict[str, Any], sort: str) -> Model:
    names = part_names(comp, override)
    text = " ".join(names + [comp.description, comp.keywords])
    pairs = _diode_pairs(comp)
    m = Model(comp.ref, sort, "generic", two_pin=len(comp.pins) == 2)
    if pairs is None:
        return open_model(comp, "KiSpice does not know which pins are the anodes and cathodes. Choose a model.", sort, True, "Diode")
    m.notes.append("Generic diode. Check the forward voltage with the datasheet.")
    if sort == "led":
        colour = partdb.led_colour(" ".join(n for n in names if n.upper() != "LED")) or partdb.led_colour(comp.description)
        vf = colour[1] if colour else 2.0
        m.title = "LED, %s" % (colour[0] if colour else "colour unknown")
        if not colour:
            m.notes.append("The colour is unknown: 2.0 V is a guess.")
        m.params["Vf"] = Param(vf, "V", 1.0, 4.0, False, "Forward voltage at 10 mA")
        m.limits["amps"] = 0.03

        def card(mm: Model) -> str:
            nvt, rs = 2.0 * VT, 8.0
            return "D(IS=%s N=2 RS=8 CJO=20p TT=50n BV=20 IBV=1u)" % num(0.01 / math.exp((mm.p("Vf") - 0.01 * rs) / nvt))
    elif sort == "zener":
        vz = partdb.zener_voltage(names) or partdb.zener_voltage([comp.description])
        if vz is None:
            return open_model(comp, "The Zener voltage is not in the value %r. Enter a value such as 5V1." % comp.value, sort, True, "Zener diode")
        m.title = "Zener diode %s V" % num(vz)
        m.params["Vz"] = Param(vz, "V", vz * 0.5, vz * 2, False, "Zener voltage")
        m.params["Iz"] = Param(5e-3, "A", 1e-4, 0.1, True, "Current at the Zener voltage")
        m.params["Rz"] = Param(8.0 if vz < 20 else 25.0, "ohm", 0.1, 100.0, True, "Dynamic resistance")
        m.limits["tolerance"] = 0.05
        zwatts, is_est = _zener_watts(comp, names)
        if zwatts is not None:
            m.limits["watts"] = zwatts
            if is_est:
                m.limits["watts_estimate"] = 1.0

        def card(mm: Model) -> str:
            return "D(IS=1e-14 N=1.05 RS=%s CJO=80p TT=10n BV=%s IBV=%s)" % (num(mm.p("Rz")), num(mm.p("Vz") - mm.p("Iz") * mm.p("Rz")), num(mm.p("Iz")))
    elif sort == "tvs":
        stand = partdb.tvs_standoff(names)
        if stand is None:
            return open_model(comp, "ESD or surge protection. It is open in normal operation.", sort, False, "Protection diode")
        m.title = "TVS diode, stand-off %s V" % num(stand)
        m.params["Vbr"] = Param(stand * 1.17 if stand > 5.5 else 6.7, "V", stand, stand * 2, False, "Breakdown voltage at 1 mA")

        def card(mm: Model) -> str:
            return "D(IS=1e-13 N=1.1 RS=0.3 CJO=500p TT=10n BV=%s IBV=1m)" % num(mm.p("Vbr"))
    else:
        data = partdb.diode(names)
        schottky = bool(re.search(r"schottky", text, re.I))
        rectifier = bool(re.search(r"rectif|power", text, re.I))
        if data is None:
            points = ((10e-3, 0.24), (100e-3, 0.33), (1.0, 0.48)) if schottky else ((1e-3, 0.60), (10e-3, 0.70), (100e-3, 0.82)) if not rectifier else ((10e-3, 0.67), (0.1, 0.77), (1.0, 0.93))
            bv = re.search(r"(\d+(?:\.\d+)?)\s*V", comp.description)
            data = {"points": points, "cj": 50e-12 if schottky or rectifier else 4e-12, "tt": 5e-9 if schottky else 1e-6 if rectifier else 10e-9, "bv": float(bv.group(1)) if bv else 100.0}
            m.title = "Schottky diode, generic" if schottky else "Rectifier diode, generic" if rectifier else "Silicon diode, generic"
        else:
            info = partdb.match_info("diode", str(override.get("value") or "") or comp.value, comp.part)
            if info and info["kind"] == "exact":
                m.title = "Diode with %s" % info["text"]
            elif info:
                m.title = "Diode: %s" % info["text"]
                m.notes.append(info["text"])
            else:
                m.title = "Diode with typical values of %s" % names[0]
        mid = data["points"][1]
        m.params["Vf"] = Param(mid[1], "V", 0.1, 1.5, False, "Forward voltage at %s" % with_unit(mid[0], "A"))
        m.limits["volts_reverse"] = data["bv"]

        def card(mm: Model) -> str:
            shift = mm.p("Vf") - mid[1]
            return _diode_card([(i, v + shift) for i, v in data["points"]], data["cj"], data["tt"], data["bv"] * 1.2)
    if len(pairs) == 1:
        m.pins = pairs[0]
    both = sort == "tvs" and (any(re.search(r"\dCA?$", n.upper()) and n.upper().endswith("CA") for n in names) or "bidirectional" in text.lower())

    def write(w: Writer, mm: Model) -> None:
        name = w.model("d", card(mm))
        for i, (a, k) in enumerate(pairs):
            if both:
                w.add("D", "a%d" % i, "%s %s %s" % (w.local("m%d" % i), w.node(a), name))
                w.add("D", "b%d" % i, "%s %s %s" % (w.local("m%d" % i), w.node(k), name))
            else:
                w.add("D", str(i + 1), "%s %s %s" % (w.node(a), w.node(k), name))

    m.write = write
    return m


def bridge(comp: Component) -> Model:
    plus, minus = first_pin(comp, "+"), first_pin(comp, "-")
    ac = [p.number for p in comp.pins.values() if norm(p.name) in ("", "~", "AC", "AC1", "AC2")]
    if plus is None or minus is None or len(ac) < 2:
        return open_model(comp, "Bridge rectifier with unknown pins. Choose a model.", "bridge", True, "Bridge rectifier")
    m = Model(comp.ref, "bridge", "generic", "Bridge rectifier, generic", notes=["Four generic silicon diodes."])
    m.params["Vf"] = Param(0.85, "V", 0.3, 1.2, False, "Forward voltage of one diode at 1 A")

    def write(w: Writer, mm: Model) -> None:
        s = mm.p("Vf") - 0.85
        name = w.model("d", _diode_card([(10e-3, 0.62 + s), (0.1, 0.72 + s), (1.0, 0.85 + s)], 25e-12, 2e-6, 1000.0))
        for i, a in enumerate(ac):
            w.add("D", "p%d" % i, "%s %s %s" % (w.node(a), w.node(plus.number), name))
            w.add("D", "n%d" % i, "%s %s %s" % (w.node(minus.number), w.node(a), name))

    m.write = write
    return m


_NPN_BJT = re.compile(
    r"^(BC(1(0[789]|4[01]|6[789]|7[1234]|8[234])|23[789]|33[78]|368|517|54[6-9]|550|63[579]|81[78]|84\d|850)"
    r"|BD(13[579]|23[357]|24[13]|679)|BF(199|494)"
    r"|2N(1613|1711|2219|2222|2369|3019|3053|3055|3439|3440|3704|390[34]|412[34]|440[01]|5088|5089|5109|5210|5551|6292|377[13])"
    r"|MPSA(06|42)|TIP(31|41|12[012])|S8050|S901[348]|MJE340)(?!\d)",
    re.I,
)
_PNP_BJT = re.compile(
    r"^(BC(1(5[789]|6[01]|7[789])|21[234]|30[789]|32[78]|369|516|55[6-9]|560|63[68]|640|80[78]|85[6-9]|860)"
    r"|BD(13[68]|140|23[468]|24[24]|680)"
    r"|2N(290[4-7]|3702|390[56]|4033|4126|440[23]|5087|5401|6107)"
    r"|MPSA(56|92)|TIP(32|42|12[567])|S8550|S901[25]|MJE350|MJ2955)(?!\d)",
    re.I,
)


def bjt_polarity(names: Sequence[str]) -> Optional[int]:
    """Return 1 for NPN, -1 for PNP, or None when the part number is not known."""
    for name in names:
        clean = re.sub(r"[\s_]+", "", name)
        if re.match(r"BC8\d\d[A-C]?(U?PN|DPN|[QR]APN|PD[WX]|VN)", clean, re.I):
            return None  # one NPN and one PNP transistor
        if _NPN_BJT.match(clean):
            return 1
        if _PNP_BJT.match(clean):
            return -1
    return None


def _polarity(comp: Component, text: str, positive: str, negative: str) -> Optional[List[int]]:
    found = [1 if m.group().lower() == positive else -1 for m in re.finditer(positive + "|" + negative, text, re.I)]
    return found or None


def bjt(comp: Component, override: Dict[str, Any]) -> Model:
    names = part_names(comp, override)
    text = " ".join([comp.part, comp.description, comp.keywords])
    rows = None
    sim = _sim_pin_map(comp)
    if len(comp.pins) == 3 and sim:
        c = next((sim[k] for k in ("C", "COLLECTOR") if k in sim), None)
        b = next((sim[k] for k in ("B", "BASE") if k in sim), None)
        e = next((sim[k] for k in ("E", "EMITTER") if k in sim), None)
        if c and b and e and len({c, b, e}) == 3:
            rows = [[c, b, e]]
    if rows is None:
        rows = devices(comp, (("C", "COLLECTOR"), ("B", "BASE"), ("E", "EMITTER")))
    signs = _polarity(comp, text, "npn", "pnp")
    if signs is None:
        pol = bjt_polarity(names)
        signs = [pol] if pol is not None else None
    if rows is None or signs is None:
        return open_model(comp, "KiSpice cannot read the type or the pins of this transistor. Choose a model.", "bjt", True, "Transistor")
    signs = (signs + signs[-1:] * len(rows))[: len(rows)] if len(rows) > 1 else signs[:1]
    data = partdb.bjt(names)
    info = partdb.match_info("bjt", str(override.get("value") or "") or comp.value, comp.part) if data is not None else None
    if data is None:
        data = {"bf": 150, "vaf": 80, "vbe": 0.68, "cje": 15e-12, "cjc": 5e-12, "tf": 0.5e-9, "ic_max": 0.5}
    bjt_label = info["text"] if info else "generic"
    m = Model(comp.ref, "bjt", "generic", "%s transistor, %s" % ("NPN" if signs[0] > 0 else "PNP", bjt_label))
    if info and info["kind"] != "exact":
        m.notes.append(info["text"])
    m.params["beta"] = Param(data["bf"], "", 10, 1000, True, "Current gain")
    m.params["Vbe"] = Param(data["vbe"], "V", 0.5, 0.9, False, "Base-emitter voltage at 10 mA")
    m.limits["amps"] = data["ic_max"]
    limit = re.search(r"(\d+(?:\.\d+)?)\s*(m)?A\s*I[Cc]", comp.description)
    if limit:
        m.limits["amps"] = float(limit.group(1)) * (1e-3 if limit.group(2) else 1.0)
    limit = re.search(r"(\d+(?:\.\d+)?)\s*V\s*V[Cc][Ee]", comp.description)
    if limit:
        m.limits["volts_ce"] = float(limit.group(1))
    m.notes.append("Generic transistor. The real current gain differs from part to part.")
    darlington = bool(re.search(r"darlington", text, re.I)) or bool(re.match(r"TIP1[0-4]\d|BC51[67]|BD6[78]\d|MPSA1[34]", names[0].upper()))
    bias = re.search(r"(\d+(?:\.\d+)?)\s*k(?:ohm)?\s*/\s*(\d+(?:\.\d+)?|NONE|-)\s*k?", normalize(comp.description), re.I) if re.search(r"digital|resistor|BRT", text, re.I) else None
    if bias:
        m.params["R1"] = Param(float(bias.group(1)) * 1e3, "ohm", 1e2, 1e6, True, "Built-in base resistor")
        if bias.group(2)[0].isdigit():
            m.params["R2"] = Param(float(bias.group(2)) * 1e3, "ohm", 1e2, 1e6, True, "Built-in base-emitter resistor")
    if darlington:
        m.params["beta"] = Param(2000, "", 100, 20000, True, "Current gain of the pair")

    def write(w: Writer, mm: Model) -> None:
        for i, (c, b, e) in enumerate(rows):
            w.unit = "" if len(rows) == 1 else "_%d" % (i + 1)
            beta = mm.p("beta") if not darlington else math.sqrt(mm.p("beta"))
            is_ = 0.01 / math.exp(mm.p("Vbe") / VT)
            name = w.model("q", "%s(IS=%s BF=%s VAF=%s IKF=%s RB=10 RC=%s CJE=%s CJC=%s TF=%s BR=4 TR=50n)" % (
                ("NPN" if signs[i] > 0 else "PNP",) + tuple(num(v) for v in (is_, beta, data["vaf"], data["ic_max"] * 1.5, 0.15 / data["ic_max"], data["cje"], data["cjc"], data["tf"]))))
            base, col, emi = w.node(b), w.node(c), w.node(e)
            if "R1" in mm.params:
                w.add("R", "b1", "%s %s %s" % (base, w.local("b"), num(mm.p("R1"))))
                base = w.local("b")
                if "R2" in mm.params:
                    w.add("R", "b2", "%s %s %s" % (base, emi, num(mm.p("R2"))))
            if darlington:
                w.add("Q", "1", "%s %s %s %s" % (col, base, w.local("d"), name))
                w.add("Q", "2", "%s %s %s %s" % (col, w.local("d"), emi, name))
                w.add("R", "be", "%s %s 10k" % (w.local("d"), emi))
            else:
                w.add("Q", "", "%s %s %s %s" % (col, base, emi, name))
        w.unit = ""

    m.write = write
    return m


def mosfet(comp: Component, override: Dict[str, Any]) -> Model:
    names = part_names(comp, override)
    text = normalize(" ".join([comp.part, comp.description, comp.keywords]))
    rows = devices(comp, (("D", "DRAIN"), ("G", "GATE"), ("S", "SOURCE")))
    signs = _polarity(comp, text.replace("NMOS", "N-CH").replace("PMOS", "P-CH").replace("_", "-"), "n-ch", "p-ch")
    found = partdb.mosfet(names)
    if signs is None and found is not None:
        signs = [1 if found["vth"] >= 0 else -1]
    if rows is None or signs is None:
        return open_model(comp, "KiSpice cannot read the type or the pins of this MOSFET. Choose a model.", "mosfet", True, "MOSFET")
    if re.search(r"n and p|n/p|p/n", text, re.I) and len(rows) == 2:
        signs = [1, -1]
    signs = (signs + signs[-1:] * len(rows))[: len(rows)] if len(rows) > 1 else signs[:1]
    data = found or {"vth": 2.0 * signs[0], "ron": 0.05, "vgs": 10.0, "qg": 10e-9, "vds_max": 60.0}
    amps = re.search(r"(\d+(?:\.\d+)?)\s*(m)?A\s*I[dD]", comp.description)
    volts = re.search(r"(\d+(?:\.\d+)?)\s*V\s*V[dD][sS]", comp.description)
    ron = re.search(r"(\d+(?:\.\d+)?)\s*(m)?ohm", text, re.I)
    info = partdb.match_info("mosfet", str(override.get("value") or "") or comp.value, comp.part) if found else None
    m = Model(comp.ref, "mosfet", "generic", "%s-channel MOSFET, %s" % ("N" if signs[0] > 0 else "P", info["text"] if info else "generic"))
    if info and info["kind"] != "exact":
        m.notes.append(info["text"])
    if amps:
        m.limits["amps"] = float(amps.group(1)) * (1e-3 if amps.group(2) else 1.0)
        if not found:
            data["ron"] = 0.15 / max(m.limits["amps"], 0.01)
            data["qg"] = min(max(2e-9 * m.limits["amps"], 0.5e-9), 150e-9)
    if volts:
        data["vds_max"] = float(volts.group(1))
    if ron and not found:
        data["ron"] = float(ron.group(1)) * (1e-3 if ron.group(2) else 1.0)
    m.limits["volts_ds"] = data["vds_max"]
    m.params["Vth"] = Param(abs(data["vth"]), "V", 0.4, 5.0, False, "Gate threshold voltage")
    m.params["Ron"] = Param(data["ron"], "ohm", data["ron"] / 10, data["ron"] * 10, True, "On resistance at %s V gate drive" % num(data["vgs"]))
    m.notes.append("Generic MOSFET. Check the threshold and the on resistance with the datasheet.")

    def write(w: Writer, mm: Model) -> None:
        for i, (d, g, s) in enumerate(rows):
            w.unit = "" if len(rows) == 1 else "_%d" % (i + 1)
            vth, r = mm.p("Vth"), mm.p("Ron")
            kp = 1.0 / (0.6 * r * max(data["vgs"] - vth, 0.5))
            cg = data["qg"] / data["vgs"]
            name = w.model("m", "VDMOS(%s VTO=%s KP=%s RD=%s RS=%s RG=3 CGS=%s CGDMAX=%s CGDMIN=%s CJO=%s IS=1e-12 N=1.1 RB=%s TT=50n BV=%s)" % (
                ("NCHAN" if signs[i] > 0 else "PCHAN",) + tuple(num(v) for v in (vth * signs[i], kp, 0.3 * r, 0.1 * r, 0.5 * cg, 0.6 * cg, 0.05 * cg, 0.4 * cg, 0.5 * r, data["vds_max"] * 1.2))))
            w.add("M", "", "%s %s %s %s" % (w.node(d), w.node(g), w.node(s), name))
        w.unit = ""

    m.write = write
    return m


def jfet(comp: Component) -> Model:
    text = comp.part + " " + comp.description
    rows = devices(comp, (("D",), ("G",), ("S",)))
    if rows is None:
        return open_model(comp, "KiSpice cannot read the pins of this JFET. Choose a model.", "jfet", True, "JFET")
    sign = -1 if re.search(r"p-?ch|pjf|p-jf", text, re.I) else 1
    m = Model(comp.ref, "jfet", "generic", "%s-channel JFET, generic" % ("N" if sign > 0 else "P"), notes=["Generic JFET. IDSS and the pinch-off voltage differ much from part to part."])
    m.params["Vp"] = Param(2.0, "V", 0.3, 10.0, False, "Pinch-off voltage")
    m.params["Idss"] = Param(5e-3, "A", 1e-4, 0.2, True, "Saturation current")

    def write(w: Writer, mm: Model) -> None:
        for i, (d, g, s) in enumerate(rows):
            w.unit = "" if len(rows) == 1 else "_%d" % (i + 1)
            name = w.model("j", "%s(VTO=%s BETA=%s LAMBDA=10m CGS=4p CGD=2p IS=1e-14)" % ("NJF" if sign > 0 else "PJF", num(-mm.p("Vp")), num(mm.p("Idss") / mm.p("Vp") ** 2)))
            w.add("J", "", "%s %s %s %s" % (w.node(d), w.node(g), w.node(s), name))
        w.unit = ""

    m.write = write
    return m
