"""Generic models of op-amps, comparators, regulators, references, timers and optocouplers.

All pin currents of a generic model flow between the pins of the part. So the supply current is right and the currents sum to zero.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..kicad.design import Component, Pin
from ..values import normalize
from . import partdb
from .model import VT, Model, Param, Writer, first_pin, gate, norm, num, open_model, part_names, sink, smooth_min, smooth_positive

_VPLUS = ("VCC", "VCC+", "+VCC", "VDD", "V+", "+V", "+VS", "VS", "AVDD", "AVCC", "VDDA", "VIN", "VS+", "V_S+", "VP")  # the first one that a part has is its supply
_VMINUS = ("VEE", "VSS", "VCC-", "-VCC", "VDD-", "V-", "-V", "-VS", "GND", "VS-", "AVSS", "AGND", "GNDA", "VN")


def supply_pins(comp: Component) -> Tuple[Optional[Pin], Optional[Pin]]:
    """Return the positive and the negative supply pin. VIN of a buffer with V+ is an input, and so are VS+ and VS- of a current monitor with VCC."""
    def choose(names: Sequence[str]) -> Optional[Pin]:
        found = [p for p in (first_pin(comp, n) for n in names) if p is not None]
        return next((p for p in found if p.net), found[0] if found else None)

    vp = choose(_VPLUS)
    return vp, choose([n for n in _VMINUS if "-" not in n or first_pin(comp, n.replace("-", "+")) in (None, vp)])


def amplifiers(comp: Component) -> List[Tuple[str, str, str]]:
    """Return the pins (plus, minus, out) of each amplifier or comparator in the part."""
    out: List[Tuple[str, str, str]] = []
    units = comp.units or [("A", list(comp.pins))]
    for _, numbers in units:
        pins = [comp.pins[n] for n in numbers if n in comp.pins]
        plus = [p for p in pins if norm(p.name) in ("+", "+IN", "IN+", "INP", "+INA", "+INB", "IN+A", "IN+B", "VIN+", "NON-INV")]
        minus = [p for p in pins if norm(p.name) in ("-", "-IN", "IN-", "INN", "-INA", "-INB", "IN-A", "IN-B", "VIN-", "INV")]
        outs = [p for p in pins if p.type in ("output", "open_collector", "tri_state")] or [p for p in pins if norm(p.name) in ("OUT", "OUTPUT", "VOUT", "OUTA", "OUTB")]
        if len(plus) == 1 and len(minus) == 1 and outs:
            out.append((plus[0].number, minus[0].number, outs[0].number))
    if out:
        return out
    for tail in ("1", "2", "3", "4", "A", "B", "C", "D"):
        plus_, minus_ = first_pin(comp, "IN" + tail + "+", "+IN" + tail, "IN+" + tail), first_pin(comp, "IN" + tail + "-", "-IN" + tail, "IN-" + tail)
        out_ = first_pin(comp, "OUT" + tail, "OUTPUT" + tail)
        if plus_ and minus_ and out_:
            out.append((plus_.number, minus_.number, out_.number))
    return out


def _alive(vp: str, vn: str, volts: float) -> str:
    """Return a factor that goes from 0 to 1 when the supply voltage goes through volts."""
    return "0.5*(1+tanh((V(%s,%s)-%s)*5))" % (vp, vn, num(volts))


def _supply_factor(vp: str, vn: str) -> str:
    return "tanh(V(%s,%s)/0.5)" % (vp, vn)


def _push_pull(w: Writer, out: str, vp: str, vn: str, target: str, imax: float, ro: float) -> None:
    """Drive the pin out to the voltage of the node target. The current comes from the supply pins. Without supply the output is weak.

    The equation gives a voltage for a current. ngspice finds the operating point of this form at once. A current source that saturates makes it fail.
    """
    i = "i(%s)" % w.add("V", "om", "%s %s 0" % (w.local("od"), out))
    over = smooth_positive("%s-%s" % (i, num(imax)), imax * 3e-4)
    under = smooth_positive("-%s-%s" % (i, num(imax)), imax * 3e-4)
    w.add("B", "od", "%s 0 V=V(%s)-%s*(%s+1e6*(1-%s))-%s*((%s)-(%s))" % (w.local("od"), target, i, num(ro), _alive(vp, vn, 0.7), num(1e3 / imax), over, under))
    w.add("B", "src", "%s 0 I=%s" % (vp, smooth_positive(i, imax * 1e-6)))
    w.add("B", "snk", "0 %s I=%s" % (vn, smooth_positive("-" + i, imax * 1e-6)))


def _gain(w: Writer, x: str, error: str, gm: float, ohms: float, cap: float, high: str, low: str, slew: float = 0.0) -> None:
    """Add a gain stage with the output x. Diodes keep x between the voltages high and low.

    The stage is linear for the operating point, so ngspice solves a feedback loop in one step. The slew rate limit works only when time runs.
    """
    text = "%s*(%s)" % (num(gm), error)
    if slew > 0:
        text = "time>0 ? %s*tanh((%s)*%s) : %s" % (num(slew), error, num(gm / slew), text)
    clamp = w.model("clamp", "D(IS=1e-15 N=0.2)")
    w.add("B", "gm", "0 %s I=%s" % (x, text))
    w.add("R", "x", "%s 0 %s" % (x, num(ohms)))
    w.add("C", "x", "%s 0 %s" % (x, num(cap)))
    w.add("B", "hi", "%s 0 V=%s" % (w.local("hi"), high))
    w.add("B", "lo", "%s 0 V=%s" % (w.local("lo"), low))
    w.add("D", "hi", "%s %s %s temp=27" % (x, w.local("hi"), clamp))
    w.add("D", "lo", "%s %s %s temp=27" % (w.local("lo"), x, clamp))


def opamp(comp: Component, override: Dict[str, Any]) -> Model:
    names = part_names(comp, override)
    units = amplifiers(comp)
    vp, vn = supply_pins(comp)
    if not units or vp is None or vn is None:
        return open_model(comp, "KiSpice cannot read the pins of this op-amp. Choose a model.", "opamp", True, "Op-amp")
    data = partdb.opamp(names)
    known = data is not None
    if data is None:
        data = {"gbw": 3e6, "sr": 3.0, "ib": 1e-9, "iq": 1e-3, "voh": 0.1, "vol": 0.1, "vcmh": 0.0, "vcml": 0.0, "imax": 30e-3, "vos_max": 5e-3, "vs_min": 2.7, "vs_max": 36.0}
        found = re.search(r"(\d+(?:\.\d+)?)\s*(k|M|G)Hz", comp.description)
        if found:
            data["gbw"] = float(found.group(1)) * {"k": 1e3, "M": 1e6, "G": 1e9}[found.group(2)]
            data["sr"] = data["gbw"] * 1e-6
    info = partdb.match_info("opamp", str(override.get("value") or "") or comp.value, comp.part) if known else None
    m = Model(comp.ref, "opamp", "generic", "Op-amp, %s" % (info["text"] if info else "generic"))
    m.params = {
        "GBW": Param(data["gbw"], "Hz", data["gbw"] / 10, data["gbw"] * 10, True, "Gain-bandwidth product"),
        "SR": Param(data["sr"], "V/us", data["sr"] / 10, data["sr"] * 10, True, "Slew rate"),
        "Vos": Param(0.0, "V", -10e-3, 10e-3, False, "Input offset voltage"),
        "Ib": Param(data["ib"], "A", -1e-6, 1e-6, False, "Input bias current"),
        "Iq": Param(data["iq"], "A", 1e-6, 20e-3, True, "Supply current of one amplifier"),
        "Imax": Param(data["imax"], "A", 1e-3, 0.2, True, "Highest output current"),
        "VOH": Param(data["voh"], "V", 0.0, 3.0, False, "Output stops this far below V+"),
        "VOL": Param(data["vol"], "V", 0.0, 3.0, False, "Output stops this far above V-"),
        "Aol": Param(2e5, "", 1e3, 1e7, True, "Open-loop gain"),
        "Ro": Param(100.0, "ohm", 1.0, 1e3, True, "Open-loop output resistance"),
    }
    m.limits.update({"vos_max": data["vos_max"], "vcm_high": data["vcmh"], "vcm_low": data["vcml"], "supply_min": data["vs_min"], "supply_max": data["vs_max"]})
    m.notes.append("Generic op-amp%s. No noise, no phase margin data and no input range limit in the model." % ("" if known else " with default values: the part number is unknown"))
    if info and info["kind"] != "exact":
        m.notes.append(info["text"])

    m.outputs = tuple(out for _, _, out in units)

    def write(w: Writer, mm: Model) -> None:
        p, n = w.node(vp.number), w.node(vn.number)
        cap = 10e-12
        gm = 2 * math.pi * mm.p("GBW") * cap
        slew = mm.p("SR") * 1e6 * cap
        shift = 0.2 * VT * math.log(max(slew, 1e-12) / 1e-15)
        for i, (plus, minus, out) in enumerate(units):
            w.unit = "" if len(units) == 1 else "_%d" % (i + 1)
            a, b, o = w.node(plus), w.node(minus), w.node(out)
            x, y = w.local("x"), w.local("y")
            _gain(w, x, "V(%s)-V(%s)+(%s)" % (a, b, num(mm.p("Vos"))), gm, mm.p("Aol") / gm, cap, "0.5*(V(%s)-V(%s))-%s" % (p, n, num(mm.p("VOH") + shift)),
                  "-0.5*(V(%s)-V(%s))+%s" % (p, n, num(mm.p("VOL") + shift)), slew)
            w.add("B", "y", "%s 0 V=V(%s)+0.5*(V(%s)+V(%s))" % (y, x, p, n))
            _push_pull(w, o, p, n, y, mm.p("Imax"), mm.p("Ro"))
            w.add("B", "iq", "%s %s I=%s*%s" % (p, n, num(mm.p("Iq")), _supply_factor(p, n)))
            w.add("B", "iba", "%s %s I=%s*%s" % (a, n, num(mm.p("Ib")), _supply_factor(p, n)))
            w.add("B", "ibb", "%s %s I=%s*%s" % (b, n, num(mm.p("Ib")), _supply_factor(p, n)))
            w.add("C", "in", "%s %s 2p" % (a, b))
        w.unit = ""

    m.write = write
    return m


def comparator(comp: Component, override: Dict[str, Any]) -> Model:
    names = part_names(comp, override)
    units = amplifiers(comp)
    vp, vn = supply_pins(comp)
    if not units or vp is None or vn is None:
        return open_model(comp, "KiSpice cannot read the pins of this comparator. Choose a model.", "comparator", True, "Comparator")
    data = partdb.comparator(names)
    known = data is not None
    if data is None:
        oc = any(comp.pins[u[2]].type == "open_collector" for u in units) or bool(re.search(r"open.?(collector|drain)", comp.description, re.I))
        data = {"out": "oc" if oc else "pp", "delay": 0.3e-6, "ib": 1e-9, "iq": 0.2e-3, "imax": 20e-3, "voh": 0.05, "vcmh": 0.0, "vcml": 0.0, "vos_max": 5e-3}
    open_collector = data["out"] == "oc"
    info = partdb.match_info("comparator", str(override.get("value") or "") or comp.value, comp.part) if known else None
    m = Model(comp.ref, "comparator", "generic", "Comparator, %s, %s output" % (info["text"] if info else "generic", "open-collector" if open_collector else "push-pull"))
    m.params = {
        "Delay": Param(data["delay"], "s", 1e-9, 1e-4, True, "Propagation delay"),
        "Vos": Param(0.0, "V", -10e-3, 10e-3, False, "Input offset voltage"),
        "Vhys": Param(0.0, "V", 0.0, 50e-3, False, "Built-in hysteresis"),
        "Ib": Param(data["ib"], "A", -1e-6, 1e-6, False, "Input bias current"),
        "Iq": Param(data["iq"], "A", 1e-6, 20e-3, True, "Supply current of one comparator"),
        "Imax": Param(data["imax"], "A", 1e-3, 0.2, True, "Highest output current"),
        "Ron": Param(40.0, "ohm", 1.0, 500.0, True, "On resistance of the output"),
    }
    m.limits.update({"vos_max": data["vos_max"], "vcm_high": data["vcmh"], "vcm_low": data["vcml"]})
    m.notes.append("Generic comparator%s." % ("" if known else " with default values: the part number is unknown"))
    if info and info["kind"] != "exact":
        m.notes.append(info["text"])
    ground = first_pin(comp, "GND") if first_pin(comp, "V-", "VEE", "VSS") else None

    def write(w: Writer, mm: Model) -> None:
        p, n = w.node(vp.number), w.node(vn.number)
        low = w.node(ground.number) if ground is not None and ground.number != vn.number else n
        for i, (plus, minus, out) in enumerate(units):
            w.unit = "" if len(units) == 1 else "_%d" % (i + 1)
            a, b, o, y, z = w.node(plus), w.node(minus), w.node(out), w.local("y"), w.local("z")
            alive = _alive(p, n, 1.0)
            w.add("B", "y", "%s 0 V=0.5*(1+tanh((V(%s)-V(%s)+(%s)+%s*(V(%s)-0.5))*5e3))" % (y, a, b, num(mm.p("Vos")), num(mm.p("Vhys")), z))
            w.add("R", "z", "%s %s 1k" % (y, z))
            w.add("C", "z", "%s 0 %s" % (z, num(mm.p("Delay") / 0.7e3)))
            if open_collector:
                w.add("B", "out", "%s %s I=(1-%s)*%s*%s*%s" % (o, low, gate(z, 50), alive, num(mm.p("Imax")), sink("V(%s,%s)" % (o, low), num(mm.p("Ron") * mm.p("Imax")))))
            else:
                t = w.local("t")
                w.add("B", "t", "%s 0 V=V(%s)+%s*(V(%s)-V(%s))" % (t, low, gate(z, 50), p, low))
                _push_pull(w, o, p, low, t, mm.p("Imax"), mm.p("Ron"))
            w.add("B", "iq", "%s %s I=%s*%s" % (p, n, num(mm.p("Iq")), _supply_factor(p, n)))
            w.add("B", "iba", "%s %s I=%s*%s" % (a, n, num(mm.p("Ib")), _supply_factor(p, n)))
            w.add("B", "ibb", "%s %s I=%s*%s" % (b, n, num(mm.p("Ib")), _supply_factor(p, n)))
        w.unit = ""

    m.write = write
    return m


# "-12" is 12 V in the name of one regulator and 1.2 V in the name of another one.
_UNCLEAR_VOLTS = re.compile(r"-(10|12|15|18|24)(V?)(?!\d)")
_WHOLE_VOLTS = ("LM29", "LM320", "LM340", "LM108", "LM25", "L49", "MIC29", "78", "79", "LM78", "LM79", "L78", "L79", "MC78", "MC79", "UA78", "UA79")
_REG_7879 = re.compile(r"^(?:L|LM|MC|UA|KA|NJM|UPC|TA)?7[89]([LMS]?)\d\d(?![0-9])", re.I)
_REG_340 = re.compile(r"^LM340T-(?:5|12|15)(?![0-9])", re.I)
_TPS7A_FAMILY = re.compile(r"^TPS7A(?:02|20)", re.I)


def is_fixed_regulator(name: str) -> bool:
    """Return True for 78xx, 79xx and LM340T fixed linear regulator names."""
    s = re.sub(r"[\s_]+", "", name)
    return bool(_REG_7879.match(s) or _REG_340.match(s))


def _7879_imax(names: Sequence[str]) -> Optional[float]:
    for name in names:
        clean = re.sub(r"[\s_]+", "", name)
        if _REG_340.match(clean):
            return 1.5
        m = _REG_7879.match(clean)
        if m:
            return {"L": 0.1, "M": 0.5, "S": 2.0}.get(m.group(1).upper(), 1.5)
    return None


def fixed_voltage(text: str, is_name: bool) -> Optional[float]:
    """Return the output voltage in a part name or in a description of the KiCad library."""
    s = normalize(text)
    if not is_name:
        for pattern in (r"fixed output(?: voltage)?:?\s*(-?\d+(?:\.\d+)?)\s*V", r"(-?\d+(?:\.\d+)?)\s*V\s*(?:fixed|output)", r"fixed\s*(-?\d+(?:\.\d+)?)\s*V", r"^(-?\d+(?:\.\d+)?)\s*V\b",
                        r",\s*(-?\d+(?:\.\d+)?)\s*V(?:,|$)"):
            m = re.search(pattern, s, re.I)
            if m:
                return float(m.group(1))
        return None
    s = s.upper()
    neg = bool(re.match(r"LM320(?![0-9])", s))
    sign = -1.0 if neg else 1.0
    if _TPS7A_FAMILY.match(s):
        m = re.match(r"TPS7A(?:02|20)[-_]?(\d)[.VP]?(\d{1,2})(?![0-9])", s)
        if m:
            volts = float("%s.%s" % m.groups())
            if 0.8 <= volts <= 6.0:
                return sign * volts
        return None
    m = re.search(r"78[A-Z]{0,2}(\d\d)(?!\d)", s)
    if m and 3 <= int(m.group(1)) <= 24:
        return 3.3 if m.group(1) == "33" else float(m.group(1))
    m = re.search(r"79[A-Z]{0,2}(\d\d)(?!\d)", s)
    if m and 3 <= int(m.group(1)) <= 24:
        return -float(m.group(1))
    m = re.search(r"(?<!\d)(\d{1,2})[.VP](\d{1,2})(?!\d)", s)
    if m:
        return sign * float("%s.%s" % (m.group(1), m.group(2)))
    m = _UNCLEAR_VOLTS.search(s)
    if m:
        if m.group(2) or s.startswith(_WHOLE_VOLTS):
            return sign * float(m.group(1))
        return sign * (int(m.group(1)) / 10.0) if "1117" in s else None
    m = re.search(r"[-_](\d)(\d)(?!\d)", s) or re.search(r"[A-Z](\d)(\d)(?:[A-Z]|$)", s)
    if m and 0.8 <= float("%s.%s" % m.groups()) <= 6.0:
        return sign * float("%s.%s" % m.groups())
    m = re.search(r"-(\d{1,2})(?!\d)", s)
    if m and int(m.group(1)) in (3, 5, 6, 8, 9, 10, 12, 15, 18, 24):
        return sign * float(m.group(1))
    m = re.search(r"(?<!\d)(\d{2})\d2", s)
    if m and 1.0 <= int(m.group(1)) / 10.0 <= 6.0:
        return sign * (int(m.group(1)) / 10.0)
    return None


_VIN = ("VI", "IN", "VIN", "V_{IN}", "INPUT", "VCC", "VDD", "+VIN", "VS", "V+")
_VOUT = ("VO", "OUT", "VOUT", "V_{OUT}", "OUTPUT", "OUTF", "VREF", "VOUTF", "OUT_F")
_ENABLE = ("EN", "ENABLE", "ON/OFF", "SHDN", "SD", "CE", "ON", "STBY", "INH", "INHIBIT", "CTRL")


def _low_enables(name: str) -> bool:
    """Return True when a low level switches the part on."""
    s = name.upper().replace(" ", "")
    if re.match(r"~\{(EN|ENABLE|ON|CE)\}", s):
        return True
    return s in ("INH", "INHIBIT", "SHDN", "SD", "STBY")


def regulator(comp: Component, override: Dict[str, Any], reference: bool = False) -> Model:
    names = part_names(comp, override)
    text = normalize(comp.description)
    vin, vout = first_pin(comp, *_VIN), first_pin(comp, *_VOUT)
    adj = first_pin(comp, "ADJ", "FB", "VFB", "SET", "VADJ", "SENSE/ADJ", "ADJUST")
    gnd = first_pin(comp, "GND", "VSS", "GROUND", "AGND", "GNDF", "COM", "PGND", "V-")
    title = "Voltage reference" if reference else "Linear regulator"
    if vin is None or vout is None or (gnd is None and adj is None):
        return open_model(comp, "KiSpice cannot read the pins of this regulator. Choose a model, or attach a supply to its output net.", "regulator", True, title)
    # A type that the user wrote into the Value field counts more than the description, which belongs to the symbol.
    changed = names[0].upper() != comp.part.upper()
    fixed = fixed_voltage(names[0], True) if changed else None
    if changed and fixed is None and not (adj is not None and adj.net is not None) and _TPS7A_FAMILY.match(normalize(names[0])):
        return open_model(comp, "Output voltage unknown; use a full part number or choose a model.", "regulator", True, title)
    if fixed is None and not (changed and _UNCLEAR_VOLTS.search(names[0].upper())):
        fixed = fixed_voltage(text, False) or next((v for v in (fixed_voltage(n, True) for n in names) if v), None)
    table = partdb.adjustable(names) or (partdb.adjustable([re.sub(r"[-_]?ADJ.*", "", n) for n in names]) if adj else None)
    patch = partdb.adjustable_patch(names)
    amps = re.search(r"(\d+(?:\.\d+)?)\s*(m|u)?A\b", text)
    letter_imax = None if reference else _7879_imax(names)
    if letter_imax is not None:
        imax = letter_imax
    elif amps:
        imax = float(amps.group(1)) * {"m": 1e-3, "u": 1e-6}.get(amps.group(2) or "", 1.0)
    else:
        imax = 0.02 if reference else 0.5
    low_drop = bool(re.search(r"low.?drop|LDO", text, re.I)) or reference
    m = Model(comp.ref, "reference" if reference else "regulator", "generic")
    if adj is not None and adj.net is not None and (table is not None or fixed is None):
        if table is None or table["vref"] == 0.0:
            m.issue = "The reference voltage of this adjustable regulator is not known. Enter Vref."
            table = table or {"vref": 1.25 if gnd is None else 1.2, "ref_to": "out" if gnd is None else "gnd", "iadj": 0.0, "drop": 0.4 if low_drop else 2.0, "imax": imax, "iq": 1e-3}
        m.title = "Adjustable %s" % title.lower()
        m.params = {"Vref": Param(table["vref"], "V", table["vref"] * 0.9, table["vref"] * 1.1, False, "Reference voltage"),
                    "Iadj": Param(table["iadj"], "A", 0.0, 200e-6, False, "Current of the adjust pin")}
        drop, iq = table["drop"], table["iq"]
        imax = patch["imax"] if "imax" in patch else (table["imax"] if changed else (imax if amps else table["imax"]))
        ref_to_out = table["ref_to"] == "out"
        sign = -1.0 if table["vref"] < 0 else 1.0
        adjustable = True
    elif fixed is not None and gnd is not None:
        if re.search(r"negative", text, re.I) and fixed > 0:
            fixed = -fixed
        m.title = "%s %s V" % (title, num(fixed))
        m.params = {"Vout": Param(abs(fixed), "V", abs(fixed) * 0.9, abs(fixed) * 1.1, False, "Output voltage")}
        drop, iq, ref_to_out, adjustable = (0.3 if low_drop else 2.0), (5e-3 if not low_drop else 60e-6), False, False
        if "drop" in patch:
            drop = patch["drop"]
        if "iq" in patch:
            iq = patch["iq"]
        if "imax" in patch:
            imax = patch["imax"]
        sign = -1.0 if fixed < 0 else 1.0
    else:
        return open_model(comp, "The output voltage is not in the part name or the description. Choose a model, or attach a supply to the output net.", "regulator", True, title)
    m.params.update({
        "Vdrop": Param(drop, "V", 0.05, 3.0, False, "Dropout voltage"),
        "Imax": Param(imax, "A", 1e-3, 10.0, True, "Current limit"),
        "Iq": Param(iq, "A", 1e-9, 20e-3, True, "Supply current"),
        "Ro": Param(0.02 if imax > 0.05 else 0.5, "ohm", 1e-3, 10.0, True, "Output resistance"),
    })
    m.limits.update({"tolerance": 0.02 if not reference else 0.002, "watts": 1.0})
    m.outputs = (vout.number,)
    m.notes.append("Generic regulator: constant dropout voltage, current limit, no thermal shutdown and no loop dynamics.")
    enable = first_pin(comp, *_ENABLE)
    active_low = enable is not None and _low_enables(enable.name)
    if enable is not None and enable.net is None:
        enable = None
    if enable is not None:
        m.params["Ven"] = Param(1.2, "V", 0.3, 5.0, False, "Threshold of the enable pin")

    def write(w: Writer, mm: Model) -> None:
        i, o = w.node(vin.number), w.node(vout.number)
        g = w.node(gnd.number) if gnd is not None else o
        t, limit, ro = w.local("t"), mm.p("Imax"), mm.p("Ro")
        s = "" if sign > 0 else "-"
        common = w.node(adj.number) if adjustable and ref_to_out else g
        room = "%s(V(%s)-V(%s))-%s" % (s, i, common, num(mm.p("Vdrop")))
        if adjustable and not ref_to_out:
            x = w.local("x")
            _gain(w, x, "%s-(%sV(%s,%s))" % (num(abs(mm.p("Vref"))), s, w.node(adj.number), g), 1e-5, 1e9, 1e-10, smooth_positive("%s-0.14" % room, 1e-3), "0.14")
            target = "(V(%s)-0.14*(1-tanh(V(%s))))" % (x, x)
        else:
            target = smooth_positive(smooth_min(num(abs(mm.p("Vref" if adjustable else "Vout"))), room, 10e-3), 1e-3)
        if enable is not None:
            level = "V(%s,%s)" % (w.node(enable.number), g)
            target = "(%s)*0.5*(1%stanh((%s-%s)*20))" % (target, "-" if active_low else "+", level, num(mm.p("Ven")))
        w.add("B", "t", "%s 0 V=%s" % (t, target))
        d = w.local("d")
        amps = "%si(%s)" % (s, w.add("V", "om", "%s %s 0" % (i, d)))
        # The output follows the target. More than Imax lowers it, and current cannot flow back into the regulator.
        level = "V(%s)-(%s)*%s-%s*(%s)+1e5*(%s)" % (t, amps, num(ro), num(1e3 / limit), smooth_positive("%s-%s" % (amps, num(limit)), limit * 1e-4), smooth_positive("-(%s)" % amps, 1e-8))
        w.add("B", "out", "%s %s V=V(%s)-V(%s)-(%s(%s))" % (d, o, d, common, s, level))
        w.add("B", "iq", "%s %s I=%s*tanh(V(%s,%s)/0.5)" % (i, g, num(mm.p("Iq")), i, g))
        if adjustable and mm.p("Iadj"):
            w.add("B", "adj", "%s %s I=%s%s*tanh(abs(V(%s,%s))/0.5)" % (i, w.node(adj.number), s, num(mm.p("Iadj")), i, o))

    m.write = write
    return m


def shunt_reference(comp: Component, override: Dict[str, Any]) -> Model:
    """TL431 and two-pin shunt references."""
    names = part_names(comp, override)
    k, a, ref = first_pin(comp, "K", "C", "CATHODE", "+"), first_pin(comp, "A", "ANODE", "-", "GND"), first_pin(comp, "REF", "R", "FB", "ADJ")
    if k is None or a is None:
        return open_model(comp, "KiSpice cannot read the pins of this shunt reference. Choose a model.", "shunt", True, "Shunt reference")
    if ref is not None and re.search(r"431|432", " ".join(names)):
        vref = 1.24 if re.search(r"TLV43[12]|LMV43[12]", " ".join(names).upper()) else 2.495
        m = Model(comp.ref, "shunt", "generic", "Adjustable shunt reference, %s V" % num(vref))
    else:
        found = fixed_voltage(comp.description, False) or next((v for v in (fixed_voltage(n, True) for n in names) if v), None)
        if found is None:
            return open_model(comp, "The voltage of this shunt reference is not known. Choose a model.", "shunt", True, "Shunt reference")
        vref, ref = found, None
        m = Model(comp.ref, "shunt", "generic", "Shunt reference %s V" % num(vref))
    m.params = {"Vref": Param(vref, "V", vref * 0.95, vref * 1.05, False, "Reference voltage"), "Imax": Param(0.1, "A", 1e-3, 0.5, True, "Highest cathode current"),
                "Rz": Param(0.2, "ohm", 0.01, 5.0, True, "Dynamic resistance")}
    m.limits["tolerance"] = 0.01
    m.notes.append("Generic shunt reference without loop dynamics.")

    def write(w: Writer, mm: Model) -> None:
        kk, aa = w.node(k.number), w.node(a.number)
        sense = "V(%s,%s)" % (w.node(ref.number) if ref is not None else kk, aa)
        limit = mm.p("Imax")
        drive = smooth_positive("%s*tanh((%s-%s)/%s)" % (num(limit), sense, num(mm.p("Vref")), num(mm.p("Rz") * limit)), 2e-6)
        room = "0.5*(1+tanh((V(%s,%s)-%s)*10))" % (kk, aa, "1.6" if ref is not None else "0.2")
        w.add("B", "k", "%s %s I=(%s)*%s" % (kk, aa, drive, room))
        w.add("D", "", "%s %s %s" % (aa, kk, w.model("d", "D(IS=1e-13 N=1.1 RS=1)")))
        if ref is not None:
            w.add("B", "ref", "%s %s I=2e-6*tanh(%s)" % (w.node(ref.number), aa, sense))

    m.write = write
    return m


TIMER_ASTABLE_HINT = "A DC start can leave this 555 at equilibrium. To test power-up, set the supply ramp (try 1 ms)."


def timer555_pins(comp: Component) -> Dict[str, Optional[Pin]]:
    """Return the named pins of a 555 timer."""
    return {k: first_pin(comp, *v) for k, v in {
        "trig": ("TRIG", "TR", "{TRIG}", "TRIGGER"), "out": ("OUT", "Q", "OUTPUT"), "rst": ("{RST}", "R", "RESET", "{RESET}", "RST"), "cont": ("CONT", "CV", "CTRL", "CTL"),
        "thr": ("THRES", "THR", "THRESHOLD"), "dis": ("DISCH", "DIS", "DISCHARGE"), "vcc": ("VCC", "VDD", "V+"), "gnd": ("GND", "VSS", "V-")}.items()}


def timer_astable_nets(design: Any, models: Dict[str, Model], flat_psu_nets: Iterable[str]) -> Tuple[List[str], List[str]]:
    """Return (refs, vcc_nets) of built-in 555 timers with TRIG and THRES tied and a constant PSU on VCC."""
    flat = set(flat_psu_nets)
    if not flat:
        return [], []
    refs: List[str] = []
    nets: List[str] = []
    for ref, m in models.items():
        if m.write is None or m.kind != "timer" or m.origin != "generic":
            continue
        pins = timer555_pins(design.components[ref])
        trig, thr, vcc = pins["trig"], pins["thr"], pins["vcc"]
        if trig is None or thr is None or vcc is None or not trig.net or trig.net != thr.net or vcc.net not in flat:
            continue
        refs.append(ref)
        if vcc.net not in nets:
            nets.append(vcc.net)
    return refs, nets


def timer555(comp: Component, override: Dict[str, Any]) -> Model:
    p = timer555_pins(comp)
    if any(v is None for v in p.values()):
        return open_model(comp, "KiSpice cannot read the pins of this timer. Choose a model.", "timer", True, "Timer 555")
    cmos = bool(re.search(r"CMOS|TLC555|7555|LMC555", comp.description + " ".join(part_names(comp, override)), re.I))
    m = Model(comp.ref, "timer", "generic", "Timer 555, %s" % ("CMOS" if cmos else "bipolar"))
    m.params = {"Rdiv": Param(100e3 if cmos else 5e3, "ohm", 1e3, 1e6, True, "Resistors of the internal divider"), "Imax": Param(0.05 if cmos else 0.2, "A", 1e-3, 0.3, True, "Highest output current"),
                "Drop": Param(0.1 if cmos else 1.3, "V", 0.0, 2.0, False, "Output stops this far below V+"), "Iq": Param(0.2e-3 if cmos else 3e-3, "A", 1e-6, 20e-3, True, "Supply current")}
    m.notes.append("Generic 555: divider, two comparators, latch and discharge switch.")

    def write(w: Writer, mm: Model) -> None:
        n = {k: w.node(v.number) for k, v in p.items()}
        g, v, q, lo = n["gnd"], n["vcc"], w.local("q"), w.local("lo")
        r = num(mm.p("Rdiv"))
        w.add("R", "1", "%s %s %s" % (v, n["cont"], r))
        w.add("R", "2", "%s %s %s" % (n["cont"], lo, r))
        w.add("R", "3", "%s %s %s" % (lo, g, r))
        set_ = "0.5*(1+tanh((V(%s)-V(%s))*500))" % (lo, n["trig"])
        reset = "0.5*(1+tanh((V(%s)-V(%s))*500))" % (n["thr"], n["cont"])
        clear = "0.5*(1+tanh((V(%s,%s)-0.7)*50))" % (n["rst"], g)
        w.add("B", "q", "%s 0 V=(%s)*((%s)+(1-(%s))*(1-(%s))*0.5*(1+tanh((V(%s)-0.5)*20)))" % (w.local("d"), clear, set_, set_, reset, q))
        w.add("R", "q", "%s %s 1k" % (w.local("d"), q))
        w.add("C", "q", "%s 0 100p" % q)
        t = w.local("t")
        w.add("B", "t", "%s 0 V=V(%s)+%s*max(V(%s,%s)-%s,0)" % (t, g, gate(q), v, g, num(mm.p("Drop"))))
        _push_pull(w, n["out"], v, g, t, mm.p("Imax"), 10.0)
        w.add("B", "dis", "%s %s I=(1-%s)*0.1*%s" % (n["dis"], g, gate(q), sink("V(%s,%s)" % (n["dis"], g), "1.5")))
        w.add("B", "iq", "%s %s I=%s*%s" % (v, g, num(mm.p("Iq")), _supply_factor(v, g)))

    m.write = write
    return m


def optocoupler(comp: Component, override: Dict[str, Any]) -> Optional[Model]:
    """Optocouplers with a phototransistor output in 4 or 6 pins."""
    text = normalize(comp.description)
    if not re.search(r"optocoupler|phototransistor", text, re.I) or re.search(r"darlington|triac|logic|high.?speed|dual|quad|AC/DC", text, re.I):
        return None
    numbers = sorted(n for n in comp.pins if n.isdigit())
    if numbers == ["1", "2", "3", "4"]:
        a, k, e, c = "1", "2", "3", "4"
    elif numbers == ["1", "2", "3", "4", "5", "6"]:
        a, k, e, c = "1", "2", "4", "5"
    else:
        return None
    ctr = re.search(r"CTR\s*(\d+)(?:\s*-\s*(\d+))?\s*%", text)
    low = float(ctr.group(1)) / 100 if ctr else 1.0
    value = math.sqrt(low * float(ctr.group(2)) / 100) if ctr and ctr.group(2) else low
    m = Model(comp.ref, "optocoupler", "generic", "Optocoupler, transistor output")
    m.params = {"CTR": Param(value, "", 0.1, 10.0, True, "Current transfer ratio"), "Vf": Param(1.2, "V", 0.9, 1.8, False, "LED voltage at 10 mA"), "Tr": Param(4e-6, "s", 1e-7, 1e-4, True, "Rise time")}
    m.notes.append("Generic optocoupler%s." % (" with the current transfer ratio of the library description" if ctr else ": the current transfer ratio of 100 % is a guess"))

    def write(w: Writer, mm: Model) -> None:
        led = w.model("d", "D(IS=%s N=1.8 RS=5 CJO=30p)" % num(0.01 / math.exp((mm.p("Vf") - 0.05) / (1.8 * VT))))
        s, y = w.local("s"), w.local("y")
        w.add("D", "", "%s %s %s" % (w.node(a), s, led))
        w.add("V", "s", "%s %s 0" % (s, w.node(k)))
        w.add("B", "y", "%s 0 V=1000*I(V_%s_s)" % (w.local("i"), w.tag))
        w.add("R", "y", "%s %s 1k" % (w.local("i"), y))
        w.add("C", "y", "%s 0 %s" % (y, num(mm.p("Tr") / 2.2e3)))
        cc, ee = w.node(c), w.node(e)
        w.add("B", "c", "%s %s I=%s*max(V(%s),0)*1e-3*%s" % (cc, ee, num(mm.p("CTR")), y, sink("V(%s,%s)" % (cc, ee), "0.1")))

    m.write = write
    return m
