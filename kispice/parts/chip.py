"""Make the model of a whole chip from an IBIS file: its supplies, its package, the buffer behind each pin, and logic between the pins.

An IBIS file has only the electrical side of the pins. What a chip does comes from the number in its name when it is a gate of the 74 family, or from the user.
"""

from __future__ import annotations

import re
import sys
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from ..kicad.design import Component, is_ground_name
from ..kicad.design import Pin as PartPin
from ..ltspice.translate import safe_name
from ..values import net_voltage
from . import buffers, ibis
from .model import norm, num, part_names

CORNERS = ("typical", "slow", "fast")
STATES = ("off", "low", "high", "clock", "opposite")
_KINDS = {"i/o": "I/O", "3-state": "3-state output", "open_drain": "open drain", "open_sink": "open drain", "open_source": "open source"}
_RAILS = (("pullup", 1), ("pulldown", 0), ("power clamp", 3), ("gnd clamp", 2))  # in the order of the nodes of a buffer, with the column of [Pin Mapping]

# The functions of the 74 family, by the number in the name.
_NUMBERS = [re.compile(text + r"(\d{2,6})(?!\d)") for text in (r"(?:74|54)[A-Z]{0,5}(?:\d[GT]U?)?", r"^[A-Z]{2,5}\d[GT]U?", r"^(?:NC|NL1?|TC)7S[A-Z]?")]
_GATES = {
    "": "07 17 34 125 126 241 244 541", "!": "04 05 06 14 240 540", "&": "08 09 11 21", "!&": "00 01 03 10 12 20 22 30 37 38 132", "|": "32", "!|": "02 27", "^": "86",
}
_WITH_ENABLE = ("125", "126", "240", "241", "244", "540", "541")
_SCHMITT = ("14", "17", "132")  # their inputs switch at two voltages
_STAGES = 6  # of the delay from input to output
_ENABLE = re.compile(r"(\d*)N?(?:OE|EN|G)(?:NOT|BAR|N|Z|B)?\d*")
_POSITIVE = re.compile(r"(?:^|[/_+])[A-Z]{0,4}(?:VCC|VDD|VPP)[A-Z0-9_]*$|(?:^|[/_])V\+$", re.I)
_COUNT = re.compile(r"(?<!\d)\d{1,6}(?!\d)")  # a number in a name, for example 12 in A12 or 0 in OUT0+
_INVERTED = re.compile(r"^[~/!\\]|~\{|[#/\\]$")  # the signs of an inverted pin, for example ~{Q}, /Q or Q#
_SUPPLY_TYPES = ("power_in", "power_out")  # the kinds of a pin in KiCad
_OUTPUT_TYPES = ("output", "tri_state", "open_collector", "open_emitter")
_SIGNAL_TYPES = _OUTPUT_TYPES + ("input", "bidirectional")
_LONGEST = 2000  # the characters that the logic of an output can have


class Place(NamedTuple):
    """A connected pin of the part, with its pin of the chip."""

    number: str
    net: str
    pin: ibis.Pin

    @property
    def tag(self) -> str:
        if re.fullmatch(r"[A-Za-z0-9_]+", self.number):
            return self.number.lower()
        return re.sub(r"[^A-Za-z0-9_]", "_", self.number).lower() + "_%08x" % zlib.crc32(self.number.encode())

    @property
    def text(self) -> str:
        return "%s (%s)" % (self.number, self.pin.signal)


class Drive(NamedTuple):
    """What an output does: a word of STATES, or logic. value and enable are texts for a source that go from 0 to 1."""

    state: str
    value: str = ""
    enable: str = ""


class Wrong(LookupError):
    """A setting of a pin that the chip cannot have. key is its table in the model entry of the bench: states, buffers or supplies."""

    def __init__(self, text: str, key: str, pin: str) -> None:
        super().__init__(text)
        self.key, self.pin = key, pin


@dataclass
class Made:
    """The circuit of a chip, and what the page shows of it."""

    name: str
    pins: List[str] = field(default_factory=list)  # the pins of the part in the order of the nodes
    lines: List[str] = field(default_factory=list)
    params: Dict[str, str] = field(default_factory=dict)
    labels: Dict[str, Tuple[str, str]] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    problem: str = ""
    outputs: List[str] = field(default_factory=list)  # the pins that drive their net
    table: Dict[str, Any] = field(default_factory=dict)


# ---- the pins --------------------------------------------------------------------------------------------------------------------

def _plain(name: str) -> str:
    return re.sub(r"[^A-Z0-9+-]", "", norm(name))


def _positive(name: str) -> bool:
    text = norm(name)
    if not text or is_ground_name(text):
        return False
    if _POSITIVE.search(text):
        return True
    volts = net_voltage(text)
    return volts is not None and volts > 0


def _supply_mismatch(pin: ibis.Pin, other: PartPin) -> bool:
    """Tell if only one of a pin of the chip and a pin of the part is a supply. A part can leave the kind of its pin open."""
    return other.type in _SUPPLY_TYPES + _SIGNAL_TYPES and (other.type in _SUPPLY_TYPES) != (pin.model.upper() in ("POWER", "GND"))


def _label(pin: PartPin) -> str:
    """Return the name of a pin of the part, or "". KiCad writes "~" for a pin without a name."""
    return "" if pin.name in ("~", pin.number) else pin.name


def _comparable(raw: Mapping[str, str]) -> Dict[str, str]:
    """Return the names of pins in a form that can be compared. Two numbers stay apart, as in P1.0, and an inverted pin with a twin, for example ~{Q} beside Q, keeps a mark."""
    plain = {n: ".".join(map(_plain, re.split(r"(?<=\d)[^A-Z0-9+-]+(?=\d)", norm(text)))) for n, text in raw.items()}
    twins = {plain[n] for n, text in raw.items() if not _INVERTED.search(text)}
    return {n: name + "~" if name and name in twins and _INVERTED.search(raw[n]) else name for n, name in plain.items()}


class _Names:
    """The names of the pins of a chip or of a part. bus has each name with # for its numbers, and counts has the numbers: OUT0+ to OUT3+ give ("OUT#+", 0) with 0 to 3."""

    def __init__(self, raw: Mapping[str, str]) -> None:
        self.full = _comparable(raw)
        self.short = {n: name.replace(".", "") for n, name in self.full.items()}
        self.bus = {n: sys.intern(_COUNT.sub("#", name)) for n, name in self.full.items()}  # one object for equal names: a name can have 480000 characters and 240000 numbers
        self.counts: Dict[Tuple[str, int], Set[int]] = {}
        for n, name in self.full.items():
            for i, number in enumerate(_COUNT.findall(name)):
                self.counts.setdefault((self.bus[n], i), set()).add(int(number))

    def without(self, odd: Set[Tuple[str, int]]) -> Dict[str, str]:
        """Return the names with # in the place of the odd numbers."""
        def change(n: str) -> str:
            places = iter([(self.bus[n], i) in odd for i in range(self.bus[n].count("#"))])
            return _COUNT.sub(lambda m: "#" if next(places) else m.group(), self.full[n]).replace(".", "")

        buses = {bus for bus, _ in odd}
        return {n: change(n) if self.bus[n] in buses else name for n, name in self.short.items()} if odd else self.short


def _names_of(comp: Component) -> _Names:
    return _Names({n: _label(p) for n, p in comp.pins.items()})


class _Look:
    """Compares the pins of a chip with the pins of a part, by their kinds and by their names. mine has the names of the part: a file can have thousands of chips."""

    def __init__(self, file: ibis.File, chip: ibis.Chip, comp: Component, mine: _Names) -> None:
        self.file, self.chip, self.comp = file, chip, comp
        its = _Names({n: p.signal for n, p in chip.pins.items()})
        # Many files count a bus from 1, where KiCad counts it from 0. Then the number in a name does not tell which pin it is.
        a, b = its.counts, mine.counts
        odd = {bus for bus in a if bus in b and a[bus] - b[bus] and b[bus] - a[bus] and abs(min(a[bus]) - min(b[bus])) == 1}
        self.its, self.mine = its.without(odd), mine.without(odd)
        self.where: Dict[str, List[str]] = {}  # the pins of the chip with each name
        for n, name in self.its.items():
            if name:
                self.where.setdefault(name, []).append(n)

    def cost(self, n: str, q: str) -> int:
        """Tell how much the pin n of the part and the pin q of the chip disagree: 3 for a supply, 1 for the direction, and 1 for the name."""
        pin, other, name = self.chip.pins[q], self.comp.pins[n], self.mine[n]
        model, text = pin.model.upper(), _label(other) or other.net or ""
        # The name counts when the chip has it at another pin, unless the part has it there too.
        out = int(name != self.its[q] and name in self.where and all(self.mine.get(w) != name for w in self.where[name]))
        if _supply_mismatch(pin, other) or model == "GND" and _positive(text) or model == "POWER" and is_ground_name(text):
            return out + 3
        wrong = ("output", "3-state", "open_") if other.type == "input" else ("input",) if other.type in _OUTPUT_TYPES else ()
        kinds = self.file.kinds(pin.model) if wrong else set()
        return out + int(bool(kinds) and all(kind.startswith(wrong) for kind in kinds))

    def total(self, pins: Mapping[str, str], free: Sequence[str]) -> int:
        lost = set(lost_pins(self.chip, self.comp, pins))
        return sum(2 if n in lost else self.cost(n, pins[n]) if pins[n] else 0 for n in free)

    def by_name(self) -> Dict[str, str]:
        """Return the pin of the chip with the name of each pin of the part, or "". Only supply pins of the part can share a pin of the chip."""
        left = {name: list(pins) for name, pins in self.where.items() if "#" not in name}
        out = {n: n for n, name in self.mine.items() if n in left.get(name, ())}
        for n in out:
            left[self.mine[n]].remove(n)
        for n, name in self.mine.items():
            if n not in out:
                same = left.get(name, [])
                out[n] = same.pop(0) if same else next((q for q in self.where.get(name, ()) if self.chip.pins[q].model.upper() in ("POWER", "GND")), "")
        return out


def best_chip(file: ibis.File, comp: Component) -> ibis.Chip:
    """Return the chip of a file whose pins fit a part best. A file often has one chip for each package."""
    mine = _names_of(comp)

    def score(chip: ibis.Chip) -> int:
        look, same = _Look(file, chip, comp, mine), [n for n in chip.pins if n in comp.pins]
        return sum(1 + 2 * (look.its[n] == look.mine[n]) - 2 * look.cost(n, n) for n in same) - (len(comp.pins) - len(same)) - abs(len(chip.pins) - len(comp.pins))

    return max(file.chips.values(), key=score) if len(file.chips) > 1 else next(iter(file.chips.values()))


def match(file: ibis.File, chip: ibis.Chip, comp: Component, given: Mapping[str, str], mine: Optional[_Names] = None) -> Tuple[Dict[str, str], bool, List[str]]:
    """Return the pin of the chip for each pin of the part, or "". Tell if the numbers of the pins decide, and which connected pins do not agree.

    The names decide when they fit better, for example because the file is for another package.
    """
    look = _Look(file, chip, comp, mine or _names_of(comp))
    free = [n for n, p in comp.pins.items() if n not in given and _connected(p)]
    numbers, names = {n: n if n in chip.pins else "" for n in comp.pins}, look.by_name()
    fits = any(numbers.values()) and not any(numbers[n] and n not in given and _supply_mismatch(chip.pins[n], p) for n, p in comp.pins.items())
    fits = fits and look.total(numbers, free) <= look.total(names, free)
    pins = {n: (given[n] if given[n] in chip.pins else "") if n in given else (numbers if fits else names)[n] for n in comp.pins}
    return pins, fits, [n for n in free if pins[n] and look.cost(n, pins[n])]


def own_supplies(chip: ibis.Chip, comp: Component, pins: Mapping[str, str]) -> Dict[str, ibis.Pin]:
    """Return the supply pins of the part that the file leaves out: many files have only the signal pins, or no ground pin. When the chip has a supply pin that is still free, the user must choose."""
    used = set(pins.values())
    if any(n not in used and p.model.upper() in ("POWER", "GND") for n, p in chip.pins.items()):
        return {}
    return {n: ibis.Pin(n, p.name, "GND" if is_ground_name(p.net or "") or is_ground_name(p.name) else "POWER") for n, p in comp.pins.items()
            if _connected(p) and not pins[n] and p.type in ("power_in", "power_out")}


def lost_pins(chip: ibis.Chip, comp: Component, pins: Mapping[str, str]) -> List[str]:
    """Return the connected pins of the part that have no pin in the chip. A pin on the net of a supply pin, for example a thermal pad, is not lost."""
    own = own_supplies(chip, comp, pins)
    rails = {comp.pins[n].net for n, q in pins.items() if n in own or q and chip.pins[q].model.upper() in ("POWER", "GND")}
    return [n for n, p in comp.pins.items() if _connected(p) and not pins[n] and p.net not in rails]


def fitting(file: ibis.File, comp: Component) -> List[str]:
    """Return the chips whose pin numbers fit: the chip has each connected pin of the part, the part has each pin that the chip uses, and no pin disagrees."""
    mine = _names_of(comp)

    def fits(chip: ibis.Chip) -> bool:
        if not all(n in comp.pins for n, p in chip.pins.items() if p.model.upper() != "NC") or lost_pins(chip, comp, {n: n if n in chip.pins else "" for n in comp.pins}):
            return False
        _, decide, odd = match(file, chip, comp, {}, mine)
        return decide and not odd

    return [name for name, chip in file.chips.items() if fits(chip)]


# ---- logic -----------------------------------------------------------------------------------------------------------------------

def family_number(name: str) -> str:
    """Return the number of a part of the 74 family, for example 08 for SN74LVC1G08DBVR. "": it is no such part."""
    number = next((m.group(1) for m in (pattern.search(name.upper()) for pattern in _NUMBERS) if m), "")
    return number[-3:] if len(number) > 4 else number  # 16245 is a 245 with 16 bits


def usual_logic(name: str, signals: Sequence[str]) -> Dict[str, str]:
    """Return what the outputs of a gate do, from the number in its name: for the signal of each output an expression of other signals."""
    number = family_number(name)
    gate = next((g for g, numbers in _GATES.items() if number in numbers.split()), None)
    out: Dict[str, str] = {}
    for signal in signals:
        m = re.fullmatch(r"(\d*)([YAB])(\d*)", signal)
        if not m:
            continue
        bank, letter, tail = m.groups()
        enables = [("" if number == "126" or number == "241" and bank == "2" else "!") + e for e in signals for f in [_ENABLE.fullmatch(e)] if f and f.group(1) in ("", bank)]
        if letter == "Y" and gate is not None and bool(enables) == (number in _WITH_ENABLE):
            inputs = [bank + c + tail for c in "ABCDEFGH" if bank + c + tail in signals]
            if len(inputs) == 1 if gate in ("", "!") else len(inputs) > 1:
                text = gate[-1:].join(inputs) if len(inputs) > 1 else inputs[0]
                out[signal] = ("!(%s)" % text if gate[:1] == "!" and len(inputs) > 1 else "!" + text if gate == "!" else text) + (" if " + "&".join(enables) if enables else "")
        elif letter in "AB" and number in ("245", "45"):  # both sides are outputs, and DIR tells which one is active
            other = bank + ("B" if letter == "A" else "A") + tail
            way = next((d for d in (bank + "DIR", "DIR") if d in signals), "")
            if way and other in signals:
                out[signal] = "%s if %s" % (other, "&".join([("!" if letter == "A" else "") + way] + enables))
    return out


def translate(text: str, level: Callable[[str], str]) -> Tuple[str, str]:
    """Translate an expression of pins, such as "!(1&2) if 3", for a source of ngspice. Return its value and the text after "if". Both go from 0 to 1.

    The operators are ! (not), & (and), ^ (one of both) and | (or), with brackets. level gives the text for a pin.
    """
    if len(text) > _LONGEST:
        raise LookupError("The logic of a pin has %d characters. KiSpice reads up to %d." % (len(text), _LONGEST))
    words = re.findall(r"[!&|^()]|[^\s!&|^()]+", text)

    def part(depth: int) -> str:
        if depth == 3:
            word = words.pop(0) if words else ""
            if word == "!":
                return "(1-%s)" % part(3)
            if word == "(":
                inner = part(0)
                if not words or words.pop(0) != ")":
                    raise LookupError("A bracket is missing in %r." % text)
                return inner
            if not word or word in "&|^)" or word.lower() == "if":
                raise LookupError("KiSpice cannot read %r. Write off, low, high, clock, or logic of other pins such as !2, 1&2 or 2 if !1." % text)
            return level(word)
        out = part(depth + 1)
        while words and words[0] == "|^&"[depth]:
            words.pop(0)
            out = ("max(%s,%s)", "abs(%s-%s)", "min(%s,%s)")[depth] % (out, part(depth + 1))
        return out

    value, enable = part(0), ""
    if words and words[0].lower() == "if":
        words.pop(0)
        enable = part(0)
    if words:
        raise LookupError("KiSpice cannot read %r after %r." % (words[0], text[:text.rfind(words[0])].strip()))
    return value, enable


def _sharp(text: str) -> str:
    """Return a value that goes from 0 to 1 when the text passes 0.5."""
    return "0.5*(1+tanh((%s-0.5)*20))" % text


# ---- the circuit -----------------------------------------------------------------------------------------------------------------

def build(file: ibis.File, comp: Component, spec: Mapping[str, Any], volts: Mapping[str, float]) -> Made:
    """Return the circuit of the connected pins of a chip. spec is the model entry of the bench, and volts has the voltages of the nets that the bench supplies.

    A setting that the chip cannot have is left out, and the problem tells it. So the circuit still runs, and the user can repair the setting in the table.
    """
    name = str(spec.get("name") or "")
    if name and name not in file.chips:
        raise LookupError("The IBIS file has no chip %r. It has: %s." % (name, ", ".join(list(file.chips)[:8])))
    chip = file.chips[name] if name else best_chip(file, comp)
    corner = str(spec.get("corner") or CORNERS[0])
    if corner not in CORNERS:
        raise LookupError("The chip must be one of: %s." % ", ".join(CORNERS))
    given = {key: {str(k): str(v) for k, v in spec[key].items()} if isinstance(spec.get(key), dict) else {} for key in ("states", "buffers", "supplies", "pins")}
    asked = dict(given["states"])
    wrong: List[Wrong] = []
    while True:
        try:
            made = _Circuit(file, chip, comp, given, volts, CORNERS.index(corner)).made
            break
        except Wrong as exc:
            if given[exc.key].pop(exc.pin, None) is None:
                raise
            wrong.append(exc)
    for exc in reversed(wrong):
        made.problem = str(exc)
        for row in made.table["rows"]:
            if row["pin"] == exc.pin and exc.key == "states":
                row.update(state=asked[exc.pin], wrong=str(exc))
    return made


class _Circuit:
    """Collects the circuit of one chip."""

    def __init__(self, file: ibis.File, chip: ibis.Chip, comp: Component, given: Mapping[str, Dict[str, str]], volts: Mapping[str, float], corner: int) -> None:
        self.file, self.chip, self.comp, self.volts, self.corner = file, chip, comp, volts, corner
        self.states, self.chosen, self.supplies = given["states"], given["buffers"], given["supplies"]  # the settings of the user, by the pin of the part
        self.made = Made(chip.name)
        self.body: List[str] = []
        self.kinds: List[str] = []  # the subcircuits of the buffers
        self.known: Dict[Tuple[str, ...], Any] = {}  # what was made, so that pins with the same buffer share it
        self.uses: Dict[str, Set[str]] = {}  # for an output: the outputs whose value it takes
        self.names = [chip.name] + part_names(comp, {})
        pins, fits, odd = match(file, chip, comp, given["pins"])
        self.odd = odd if fits else []  # the pins that do not agree with the file, when their numbers decide
        self.pins, self.own, self.empty = pins, own_supplies(chip, comp, pins), []  # empty: the pins for which the file has no data
        self.places = {n: Place(n, comp.pins[n].net or "", self.own[n] if n in self.own else chip.pins[q]) for n, q in pins.items() if (q or n in self.own) and comp.pins[n].net}
        self.power, self.ground = ({p.net: [q for q in self.places.values() if q.net == p.net and q.pin.model.upper() == kind] for p in self.places.values() if p.pin.model.upper() == kind}
                                   for kind in ("POWER", "GND"))
        lost = lost_pins(chip, comp, pins)
        self.signals = {n: p for n, p in self.places.items() if self._has_buffer(p)}
        self.buffers = {n: file.buffer(self._choose(p)) for n, p in self.signals.items()}
        self.drives = self._all_drives()
        for place in self.places.values():
            if place.pin.model.upper() in ("POWER", "GND"):
                self._supply(place)
        self._die()
        for place in self.signals.values():
            self._signal(place)
        self._finish(lost, fits, not fits or bool(lost or self.odd or given["pins"]))

    def note(self, text: str) -> None:
        if text not in self.made.notes:
            self.made.notes.append(text)

    def _has_buffer(self, place: Place) -> bool:
        """Tell if a pin needs a circuit. A pin without a net has one only when the user gave it a state."""
        if place.pin.model.upper() in ibis.NO_BUFFER or not _connected(self.comp.pins[place.number]) and place.number not in self.states:
            return False
        if not self.file.choices(place.pin.model):
            text = "The file has no data for the pin %s: its model %s is missing. The pin is open." % (place.text, place.pin.model)
            if self.comp.pins[place.number].type == "input":
                self.note(text)
            else:
                self.empty.append(text)
            return False
        return True

    # ---- supplies ----

    def _volts(self, net: str) -> Optional[float]:
        if net in self.volts:
            return self.volts[net]
        found = net_voltage(net)
        return found if found is not None else (0.0 if is_ground_name(net) else None)

    def _ground_net(self, place: Place) -> str:
        return min(self.ground, key=lambda g: min(_far(place.pin.number, p.pin.number) for p in self.ground[g]), default="")

    def _supply_volts(self, place: Place) -> Optional[float]:
        net = self._power_net(place)
        if not net:
            return None
        high = self._volts(net)
        if high is None:
            return None
        earth = self._ground_net(place)
        low = self._volts(earth) if earth else None
        return high - (low if low is not None else 0.0)

    def _choose(self, place: Place) -> str:
        """Return the name of the buffer of a pin: the choice of the user, or the one for the voltage of its supply, or the first one."""
        choices = [name for name, _ in self.file.choices(place.pin.model)]
        own = self.chosen.get(place.number, "")
        if own and own not in choices:
            raise Wrong("The pin %s has no buffer %r. It can have: %s." % (place.text, own, ", ".join(choices[:8])), "buffers", place.number)
        if own or len(choices) < 2:
            return own or choices[0]
        volts = self._supply_volts(place)
        ranges = [self.file.supply(name) for name in choices]
        if volts is None or None in ranges:
            if len(set(ranges)) > 1:
                self.note("The file has buffers for %s, and the voltage of the supply is not known: KiSpice uses the first one. A supply on the net tells the voltage."
                          % ", ".join("%s V" % num(v) for v in sorted({v for v in ranges if v is not None})))
            return choices[0]
        return min(zip(choices, ranges), key=lambda c: abs(c[1] - volts))[0]  # type: ignore

    def _power_net(self, place: Place) -> str:
        """Return the net of the supply of a pin. "": the part has no pin for it."""
        own = self.supplies.get(place.number, "")
        if own:
            if own not in self.power:
                raise Wrong("The net %s is not on a supply pin of the part. It can be: %s." % (own, ", ".join(self.power)), "supplies", place.number)
            return own
        if len(self.power) < 2:
            return next(iter(self.power), "")
        signal, kind = _plain(place.pin.signal), self._kind(place)
        ends = {net: {_plain(p.pin.signal)[-1:] for p in pins} for net, pins in self.power.items()}
        for letters in (set(re.sub(r"\d", "", signal)[:1]), {"I"} if kind.startswith("input") else {"O"}):  # VCCA is the supply of A1, and VCCO that of an output
            named = [net for net, e in ends.items() if e & letters]
            if len(named) == 1 and len(set().union(*ends.values()) & ({"A", "B"} | {"I", "O"})) > 1:
                return named[0]
        ranges = [v for v in (self.file.supply(name) for name, _ in self.file.choices(place.pin.model)) if v]

        def distance(net: str) -> Tuple[bool, bool, float]:
            v = self._volts(net)
            far = min((abs(v - r) / r for r in ranges), default=0.0) if v is not None else 0.5
            return far > 0.15, not any(re.search(r"IO|Q$|^O", _plain(p.pin.signal)) for p in self.power[net]), min(_far(place.pin.number, p.pin.number) for p in self.power[net])

        return min(self.power, key=distance)

    def _kind(self, place: Place) -> str:
        """Return the type of the first buffer that a pin can have."""
        name = self.file.choices(place.pin.model)[0][0]
        if ("kind", name) not in self.known:
            self.known["kind", name] = self.file.buffer(name).kind
        return self.known["kind", name]

    def _supply(self, place: Place) -> None:
        """Connect a supply pin to its rails in the chip. It has no inductance: the file does not tell how the pins share the current."""
        self._node(place)
        for bus in self._buses(place):
            self.body.append("R%s%s p%s %s %s" % (place.tag, "" if len(self._buses(place)) == 1 else bus, place.tag, bus, num(max(self._package(place.pin, "R"), 1e-3))))

    def _die(self) -> None:
        """Add a small capacitance between the rails, as each die has it. A bench supply takes no current back, so an edge needs a place for it."""
        power, ground = ([b for p in self.places.values() if p.pin.model.upper() == kind for b in self._buses(p)] for kind in ("POWER", "GND"))
        self.body += ["Cdie%d %s %s 20p" % (i, rail, (ground + ["0"])[0]) for i, rail in enumerate(dict.fromkeys(power), 1)]

    def _buses(self, place: Place) -> List[str]:
        """Return the nodes of the rails behind a supply pin."""
        names = [b for b in self.chip.buses.get(place.pin.number, []) if b]
        return ["bus_" + safe_name(b).lower() for b in dict.fromkeys(names)] or [self._rail(place.net)]

    def _rail(self, net: str) -> str:
        nets = list(self.power) + list(self.ground)
        return "rail%d" % (nets.index(net) + 1)

    def _rails(self, place: Place, buffer: ibis.Buffer) -> List[str]:
        """Return the nodes for the pullup, the pulldown, the power clamp and the ground clamp of a buffer."""
        named = self.chip.buses.get(place.pin.number, [""] * 4)
        here = {bus for p in self.places.values() if p.pin.model.upper() in ("POWER", "GND") for bus in self._buses(p)}
        net = self._power_net(place)
        earth = self._ground_net(place)
        ground = self._rail(earth) if earth else "0"
        if not earth:
            self.note("No ground pin of the chip has a net: its buffers use the ground of the project.")
        data = buffers.prepare(self._clean(buffer))
        out = []
        for name, column in _RAILS:
            bus = "bus_" + safe_name(named[column] or named[column % 2]).lower() if named[column] or named[column % 2] else ""
            volts = data.refs[name]
            if bus in here:
                out.append(bus)
            elif abs(volts) < 0.05 * abs(data.supply or 1.0):
                out.append(ground)
            elif abs(volts - data.supply) < 0.05 * abs(data.supply) and net:
                out.append(self._rail(net))
            else:
                other = next((n for n in self.power if abs((self._volts(n) or 0.0) - volts) < 0.1 * abs(volts)), "")
                out.append(self._rail(other) if other else self._ideal(volts, ground, name if net else ""))
        return out

    def _ideal(self, volts: float, ground: str, what: str) -> str:
        """Return the node of an ideal supply in the chip, for a voltage that no pin has."""
        node = "ideal_%s_%s" % (safe_name(num(volts)).lower(), ground)
        if ("ideal", node) not in self.known:
            self.known["ideal", node] = True
            self.body.append("V%s %s %s %s" % (node, node, ground, num(volts)))
            self.note("The %s of a buffer needs %s V, and no supply pin has this voltage: it uses an ideal supply." % (what, num(volts)) if what
                      else "No supply pin of the chip has a net: its buffers use an ideal supply of %s V." % num(volts))
        return node

    def _clean(self, buffer: ibis.Buffer) -> ibis.Buffer:
        """Return a buffer without its waveforms, to read only its voltages."""
        return ibis.Buffer(buffer.name, buffer.kind, buffer.c_comp, buffer.supply, buffer.refs)

    def _package(self, pin: ibis.Pin, key: str) -> float:
        """Return the resistance, the inductance or the capacitance of a pin. A slow chip has the largest values."""
        own = {"R": pin.ohms, "L": pin.henry, "C": pin.farad}[key]
        return (own if own is not None else ibis.of_corner(self.chip.package.get(key, (None, None, None)), (0, 2, 1)[self.corner])) or 0.0

    def _node(self, place: Place) -> None:
        self.made.pins.append(place.number)

    # ---- signals ----

    def _signal(self, place: Place) -> None:
        """Add the package and the buffer of a pin."""
        self._node(place)
        t, buffer, drive = place.tag, self.buffers[place.number], self.drives[place.number]
        rails = self._rails(place, buffer)
        ohms, henry, farad = (self._package(place.pin, k) for k in "RLC")
        if farad > 0:
            self.body.append("C%s p%s %s %s" % (t, t, rails[3], num(farad)))
        self.body.append("R%s p%s %s%s %s" % (t, t, "m" if henry > 0 else "d", t, num(max(ohms, 1e-3))))
        if henry > 0:
            around = 10.0 * (henry / max(farad + (buffer.c_comp[0] or 0.0), 1e-13)) ** 0.5  # more than the pin and the board ever have: it only ends a ringing without losses
            self.body += ["L%s m%s d%s %s" % (t, t, t, num(henry)), "R%sp m%s d%s %s" % (t, t, t, num(around))]
        moves = drive.state not in ("off", "low", "high")
        more = " s%s run" % t if moves else ""
        data = self._data(buffer)
        if moves:
            self._moves(place, drive, data)
            more += " e%s" % t if drive.enable else ""
        state = "moves" if moves else drive.state
        self.body.append("X%s d%s %s%s %s" % (t, t, " ".join(rails), more, self._subcircuit(buffer.name, data, state, bool(drive.enable))))
        for i, (name, mode) in enumerate(buffer.extra):
            extra = self.file.submodel(name)
            if mode.lower().startswith("non") == (drive.state != "off") and mode.lower() != "all" or extra is None:
                continue
            if extra.unread or not {"gnd clamp", "power clamp"} & set(extra.tables):
                self.note("KiSpice does not use the submodel %s (%s) of the buffer %s." % (name, extra.kind.replace("_", " "), buffer.name))
                continue
            extra.supply, extra.refs = buffer.supply, buffer.refs
            self.body.append("X%s_%d d%s %s %s" % (t, i, t, " ".join(rails), self._subcircuit(name, self._data(extra), "off", False)))
        if buffer.unread:
            self.note("KiSpice does not use [%s] of the buffer %s." % ("], [".join(k.title() for k in dict.fromkeys(buffer.unread)), buffer.name))
        if drive.state != "off":
            self.made.outputs.append(place.number)

    def _data(self, buffer: ibis.Buffer) -> buffers.Data:
        key = ("data", buffer.name, buffer.kind)
        if key not in self.known:
            self.known[key] = buffers.prepare(buffer, self.corner)
            for text in self.known[key].notes:
                self.note(text)
        return self.known[key]

    def _subcircuit(self, name: str, data: buffers.Data, state: str, gated: bool) -> str:
        key = ("circuit", name, state, str(gated))
        if key not in self.known:
            self.known[key] = "buffer%d" % (1 + sum(k[0] == "circuit" for k in self.known))
            self.kinds += buffers.subcircuit(self.known[key], data, state, gated)
        return self.known[key]

    def _moves(self, place: Place, drive: Drive, data: buffers.Data) -> None:
        """Add the nodes s and e of a buffer that changes its state."""
        t = place.tag
        if drive.state == "clock":
            f, d, edge = "f_" + t, "d_" + t, num(min(data.rise.seconds, data.fall.seconds) / 1000)
            self.made.params.update({f: "1meg", d: "0.5"})
            self.made.labels.update({f: ("Hz", "Clock of %s" % place.text), d: ("", "Clock of %s: high part" % place.text)})
            self.body.append("V%s s%s 0 PULSE(0 1 {(1-%s)/%s} %s %s {%s/%s-%s} {1/%s})" % (t, t, d, f, edge, edge, d, f, edge, f))
        else:
            self.body.append("B%s s%s 0 V=%s" % (t, t, drive.value if drive.state == "opposite" else _sharp(drive.value)))
        if drive.enable:
            self.body.append("B%se e%s 0 V=%s" % (t, t, _sharp(drive.enable)))

    # ---- states ----

    def _all_drives(self) -> Dict[str, Drive]:
        """Return what each pin does: the state that the user gave it, or the usual one."""
        self.unknown: List[Place] = []
        self.waiting: List[str] = []  # the outputs that are off because an input of their logic is open
        self.texts: Dict[str, str] = {}
        self.numbers = {n.upper(): n for n in self.signals}
        self.called: Tuple[Dict[str, List[str]], Dict[str, List[str]]] = ({}, {})  # the pins with a name of the chip, and the pins with a name of the chip or the part
        for n, place in self.signals.items():
            for names, found in zip(self.called, ({_plain(place.pin.signal)}, {_plain(place.pin.signal), _plain(self.comp.pins[n].name)})):
                for name in found - {""}:
                    names.setdefault(name, []).append(n)
        strange = [n for n in self.states if n not in self.comp.pins]
        if strange:
            raise Wrong("The part has no pin %s." % strange[0], "states", strange[0])
        logic = self._gates()
        first = {b: a for b, a in self.chip.opposite.items() if b != a}
        place_of = {p.pin.number: p for p in self.signals.values()}
        for n, place in self.signals.items():
            buffer = self.buffers[n]
            can = buffer.drives and not re.match(r"input|terminator|series", buffer.kind)
            text = self.states.get(n, "").strip()
            other = place_of.get(first.get(place.pin.number, ""))
            if not can:
                if text and text.lower() != "off":
                    raise Wrong("The pin %s cannot drive: its buffer is of the type %s." % (place.text, self._type(buffer)), "states", n)
                text = "off"
            elif not text:
                text = "opposite" if other and self.buffers[other.number].drives else logic.get(n, "")
                if text and n in logic and text == logic[n]:
                    used = [w for w in re.findall(r"[^\s!&|^()]+", text) if w.lower() != "if"]
                    open_in = list(dict.fromkeys(w for w in used if w not in self.called[0]))
                    if open_in:
                        self.waiting.append("%s needs %s" % (place.text, " and ".join(open_in[:4])))
                    # In a BGA, the signal B2 can be on the ball C2. The number of a pin counts before a name, so the text gets the number.
                    text = "off" if open_in else re.sub(r"[^\s!&|^()]+", lambda m: self.called[0][m.group()][0] if m.group() in self.numbers else m.group(), text)
                elif not text:
                    text = "low" if re.match(r"output", buffer.kind) else "off"
                    self.unknown.append(place)
            if text.lower() == "opposite" and not other:
                raise Wrong("The pin %s is not the second pin of a differential pair." % place.text, "states", n)
            self.texts[n] = text.lower() if text.lower() in STATES else text
        self.pairs = {n: place_of[first[p.pin.number]].number for n, p in self.signals.items() if first.get(p.pin.number) in place_of}
        out = {n: self._drive(n) for n in self.signals}
        self._no_circle()
        return out

    def _gates(self) -> Dict[str, str]:
        """Return the logic of a gate of the 74 family, for each connected output pin of the part."""
        by: Dict[str, List[str]] = {}
        part_of = {q: n for n, q in self.pins.items() if q}
        for q, pin in self.chip.pins.items():
            if pin.model.upper() not in ibis.NO_BUFFER:
                by.setdefault(_plain(pin.signal), []).append(part_of.get(q, ""))
        for name in self.names:
            found = usual_logic(name, [s for s, pins in by.items() if len(pins) == 1])
            found = {by[s][0]: text for s, text in found.items() if by[s][0] in self.signals}
            if found:
                return found
        return {}

    def _drive(self, n: str) -> Drive:
        text = self.texts[n]
        if text == "opposite":
            before = self._drive(self.pairs[n]) if self.pairs[n] != n and self.texts[self.pairs[n]] != "opposite" else Drive("off")
            if before.state in ("off", "low", "high"):
                return Drive({"low": "high", "high": "low"}.get(before.state, "off"))
            return Drive("opposite", "1-V(s%s)" % self.places[self.pairs[n]].tag, before.enable)
        if text in STATES:
            return Drive(text)
        try:
            return Drive("logic", *translate(text, lambda word: self._level(word, n)))
        except (LookupError, RecursionError) as exc:
            raise Wrong(str(exc) if isinstance(exc, LookupError) else "The logic of the pin %s is nested too deeply." % n, "states", n) from None

    def _find(self, word: str, user: str) -> str:
        """Return the pin of the part for a number or a name in the logic of an output. A number counts before a name.

        The logic of KiSpice has the names of the chip. The part can have the same names on other pins, so only the logic of the user can also have the names of the part.
        """
        same = self.called[user in self.states].get(_plain(word), [])
        number = word if word in self.signals else self.numbers.get(word.upper(), "")
        if number:
            if same and number not in same and user in self.states:
                self.note("In the logic of the pin %s, %s is the pin with this number. The pin with the name %s has the number %s." % (self.signals[user].text, word, word, " or ".join(same[:4])))
            return number
        if not same and not re.fullmatch(r"[A-Za-z0-9_~+-]+", word):
            raise LookupError("KiSpice cannot read %r. Use pin names or numbers with ! (not), & (and), | (or), ^ (xor), brackets and if." % word)
        if len(same) != 1:
            raise LookupError(("More than one pin has the name %s: write its number." if same else "The chip has no connected signal pin %s.") % word)
        return same[0]

    def _level(self, word: str, user: str) -> str:
        """Return the logic level of a pin as a text for a source, later by the delay TD. An output that cannot receive has the level that it drives.

        TD counts to the middle of the edge of the output. The delay has several stages. So it is also right for a pulse that is only as long as TD.
        The operating point has soft edges and no hysteresis: the input counts as rising. So a loop of gates, such as an oscillator, has one.
        """
        n = self._find(word, user)
        place, buffer, text = self.signals[n], self.buffers[n], self.texts[n]
        if buffer.drives and not re.match(r"i/o|input|3-state", buffer.kind) and text != "off":
            if text in ("low", "high"):
                return str(int(text == "high"))
            self.uses.setdefault(user, set()).add(n)
            return "V(s%s)" % place.tag
        t = place.tag
        if ("level", t) not in self.known:
            self.made.params["td"] = "0.1n"
            self.made.labels["td"] = ("s", "TD: delay from input to output")
            pair = next((b for a, b in list(self.pairs.items()) + [(b, a) for a, b in self.pairs.items()] if a == n), "")
            if pair:
                volts, switch, width = "V(d%s,d%s)" % (t, self.places[pair].tag), "0", 0.02
            else:
                volts, (up, down, width, given) = "V(d%s,%s)" % (t, self._rails(place, buffer)[3]), _thresholds(buffer, any(family_number(name) in _SCHMITT for name in self.names))
                high, low = (num(up), num(down)) if given else ("{vt_up}", "{vt_down}")
                switch = high if up == down else "(%s-(%s ? (%s-%s)*%s : 0))" % (high, buffers.RUNS, high, low, _sharp("V(q0_%s)" % t))
                if not given:
                    self.made.params.update(vt_up=num(up), vt_down=num(down))
                    self.made.labels.update(vt_up=("V", "VT_UP: a rising input switches"), vt_down=("V", "VT_DOWN: a falling input switches"))
                    self.note("The file does not tell at which voltages the Schmitt trigger switches: KiSpice uses %s V and %s V. Set VT_UP and VT_DOWN to the values of the data sheet." % (num(up), num(down)))
            self.body.append("B%st t%s 0 V=0.5*(1+tanh((%s-%s)/(%s ? %s : %s)))" % (t, t, volts, switch, buffers.RUNS, num(width), num(8 * width)))
            level = "V(t%s)" % t
            # The capacitors of the nodes q and x are large, because ngspice does not look at the error of a very small charge.
            for i in range(_STAGES):
                self.body += ["B%sq%d 0 q%d_%s I=%s-V(q%d_%s)" % (t, i, i, t, level, i, t), "C%sq%d q%d_%s 0 {max(td-%s,0.1n)*%s}" % (t, i, i, t, num(self._data(self.buffers[user]).delay), num(1.4427 / _STAGES))]
                level = "(%s ? %s : V(q%d_%s))" % (buffers.RUNS, _sharp("V(q%d_%s)" % (i, t)), i, t)
            self.known["level", t] = level
        return self.known["level", t]

    def _no_circle(self) -> None:
        """Refuse outputs whose values depend on each other."""
        done: Set[str] = set()
        for start in self.uses:
            way, rest = {start: 0}, [iter(sorted(self.uses[start]))]  # way: the pins from the start to here, in this order
            while rest:
                n = next(rest[-1], None)
                if n is None:
                    done.add(way.popitem()[0])
                    rest.pop()
                elif n in way:
                    circle = list(way)[way[n]:]
                    names = ", ".join(self.signals[w].text for w in circle)
                    raise Wrong("The states of these pins depend on each other: %s." % names if len(circle) > 1 else "The state of the pin %s depends on itself." % names, "states", next((w for w in circle if w in self.states), n))
                elif n not in done:
                    way[n] = len(way)
                    rest.append(iter(sorted(self.uses.get(n, ()))))

    # ---- the result ----

    def _type(self, buffer: ibis.Buffer) -> str:
        base = re.sub(r"_(ecl|diff)$", "", buffer.kind)
        return _KINDS.get(base, "I/O, " + _KINDS.get(base[4:], base[4:]) if base.startswith("i/o_") else base.replace("_", " "))

    def _finish(self, lost: List[str], fits: bool, choose: bool) -> None:
        """Put the circuit together, and make the table for the page. choose: the user can choose the pins of the chip, so the table has each connected pin of the part."""
        made = self.made
        params = " params: " + " ".join("%s=%s" % pair for pair in made.params.items()) if made.params else ""
        name = "ibis_" + safe_name(self.chip.name).lower()
        nodes = ["p" + self.places[n].tag for n in made.pins]
        run = ["Vrun run 0 DC 0 PWL(0 1 1 1)", "Rrun run 0 1k"] if any(re.search(r"\brun\b", line) for line in self.body) else []
        made.lines = [".subckt %s %s%s" % (name, " ".join(nodes), params)] + self.kinds + run + self.body + [".ends " + name]
        several = len(self.power) > 1 and any(not any(self.chip.buses.get(p.pin.number, [])) for p in self.signals.values())
        rows = []
        for n in sorted([n for n, p in self.comp.pins.items() if n in self.signals or choose and _connected(p)], key=lambda n: (len(n), n)):
            row: Dict[str, Any] = {"pin": n, "name": self.comp.pins[n].name, "chip": "", "signal": "", "type": "", "model": "", "buffer": "", "supply": "", "state": "", "drives": False, "pair": "", "wrong": ""}
            if n in self.places:
                place = self.places[n]
                row.update(chip=self.pins[n], signal=place.pin.signal, type={"POWER": "supply", "GND": "ground"}.get(place.pin.model.upper(), "open"))
            if n in self.signals:
                buffer = self.buffers[n]
                drives = buffer.drives and not re.match(r"input|terminator|series", buffer.kind)
                row.update(type=self._type(buffer), model=place.pin.model, buffer=buffer.name, supply=self._power_net(place) if several else "",
                           state=self.texts[n] if drives else "", drives=drives, pair=self.pairs.get(n, ""))
            rows.append(row)
        models = {p.pin.model for p in self.signals.values()}
        made.table = {"name": self.chip.name, "corner": CORNERS[self.corner], "corners": CORNERS, "fits": fits and not self.odd, "rows": rows, "supplies": list(self.power) if several else [],
                      "choices": {m: self.file.choices(m) for m in sorted(models) if len(self.file.choices(m)) > 1}, "pins": [[p.number, p.signal] for p in self.chip.pins.values()] if choose else []}
        self._tell(lost, fits, several)

    def _differs(self, n: str) -> str:
        """Tell how a pin of the part and its pin in the file differ: by their names, or by their kinds when the names are the same."""
        other, pin = self.comp.pins[n], self.chip.pins[self.pins[n]]
        name = _label(other) or other.net or ""
        if _plain(name) != _plain(pin.signal) or bool(_INVERTED.search(name)) != bool(_INVERTED.search(pin.signal)):
            return "%s (%s in the part, %s in the file)" % (n, name, pin.signal)
        here = other.type.replace("_", " ") if other.type in _SIGNAL_TYPES else "ground" if is_ground_name(name) else "supply"
        there = {"POWER": "supply", "GND": "ground"}.get(pin.model.upper()) or (self._type(self.buffers[n]) if n in self.signals else "signal")
        return "%s (%s: %s in the part, %s in the file)" % (n, name, here, there)

    def _tell(self, lost: List[str], fits: bool, several: bool) -> None:
        """Write the notes, and the problem that the user must solve."""
        made = self.made
        if lost:
            made.problem = "The file has no pin for %s. Choose the pins of the chip in the table." % _some([n + (" (%s)" % self.comp.pins[n].name if self.comp.pins[n].name else "") for n in lost])
        elif self.empty:
            made.problem = self.empty[0] + (" %d more pins have no data." % (len(self.empty) - 1) if len(self.empty) > 1 else "")
        elif not self.signals:
            made.problem = "No signal pin of the chip has a net."
        else:
            must = [p for p in self.unknown if self.texts[p.number] == "low"]
            if must:
                made.problem = "An IBIS file does not tell what a chip does. Set the state of these outputs: %s." % _names(must)
        if self.waiting:
            self.note("These outputs are off, because an input of their logic is open: %s. Connect the input, or set the state of the output." % _some(self.waiting))
        idle = [p for p in self.unknown if self.texts[p.number] == "off"]
        if idle:
            self.note("These pins can drive, but they are off: %s. Set their state in the table." % _names(idle))
        if self.own:
            self.note("The file leaves out these supply pins, so KiSpice uses the pins of the part: %s." % _names([p for n, p in self.places.items() if n in self.own]))
        if not fits and not lost:
            self.note("The numbers of the pins do not fit the part, so KiSpice used their names. Compare the table with the data sheet.")
        if self.odd:
            self.note("These pins do not agree with the file: %s. Compare the table with the data sheet."
                      % _some([self._differs(n) for n in self.odd]))
        for text in self.chip.notes:
            self.note(text)
        if several:
            self.note("The file does not tell the supply of each pin. Compare the table with the data sheet.")
        if "td" in made.params:
            self.note("An IBIS file has no delay from input to output. Set TD to the value of the data sheet.")
        joined = [(a, b) for a, b, _ in self.chip.joined if a in {p.pin.number for p in self.places.values()} and b in {p.pin.number for p in self.places.values()}]
        if joined:
            self.note("KiSpice does not use the elements between the pins %s." % ", ".join("%s and %s" % pair for pair in joined[:4]))
        for n, place in self.signals.items():
            volts, wanted = self._supply_volts(place), self.file.supply(self.buffers[n].name)
            if volts is not None and wanted and abs(volts - wanted) > 0.15 * abs(wanted):
                self.note("The buffer %s is measured at %s V, and its supply has %s V." % (self.buffers[n].name, num(wanted), num(volts)))


def _connected(pin: PartPin) -> bool:
    """Tell if a pin of the part has a net. KiCad gives a pin with a no-connect flag a net with the name "unconnected-(U1-Pad7)"."""
    return bool(pin.net) and pin.type != "no_connect" and not str(pin.net).lower().startswith("unconnected-")


def _some(words: Sequence[str]) -> str:
    return ", ".join(words[:8]) + (" and %d more" % (len(words) - 8) if len(words) > 8 else "")


def _names(places: Sequence[Place]) -> str:
    return _some([p.text for p in places])


def _far(a: str, b: str) -> float:
    """Return the distance of two pins from their numbers, such as 12 or AB7."""
    place = []
    for text in (a, b):
        m = re.fullmatch(r"([A-Za-z]{0,3})(\d{0,6})", text)
        row = 0
        for c in m.group(1).upper() if m else "":
            row = 26 * row + ord(c) - 64
        place.append((row, int(m.group(2) or 0) if m else 0))
    return ((place[0][0] - place[1][0]) ** 2 + (place[0][1] - place[1][1]) ** 2) ** 0.5


def _thresholds(buffer: ibis.Buffer, schmitt: bool) -> Tuple[float, float, float, bool]:
    """Return the voltages at which a rising and a falling input change the level, the width of the change, and if the file has these voltages.

    Only a Schmitt trigger has two voltages. schmitt tells that the chip has one. Its file often gives only the limits Vinl and Vinh.
    """
    given = {k: v[0] for k, v in buffer.levels.items() if v[0] is not None}

    def middle(*names: str) -> Optional[float]:
        found = [given[n] for n in names if n in given]
        return sum(found) / len(found) if found else None

    up, down = middle("vinh+", "vinh-"), middle("vinl+", "vinl-")
    if up is not None and down is not None and up > down:
        return up, down, max((up - down) / 16, 0.005), True
    low, high, supply = given.get("vinl"), given.get("vinh"), buffer.supply[0]
    if low is None or high is None or high <= low:
        low, high = (0.8, 2.0) if supply is None or supply > 2.9 else (0.3 * supply, 0.7 * supply)
    width = high - low
    if schmitt:
        return low + 0.6 * width, low + 0.2 * width, max(0.4 * width / 16, 0.005), False
    return (low + high) / 2, (low + high) / 2, max(width / 16, 0.005), True
