"""Basic types of the part models, and helpers to read the pins of a part.

A model has an origin: ideal, kicad, file, ltspice, user, generic, stub or open. Unknown parts are open. They are never invented.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..kicad.design import Component, Pin

VT = 0.025852  # thermal voltage at 27 C


@dataclass
class Block:
    """Model text that an element line needs. name is the main definition, and key is the same for the same text."""

    key: str
    name: str
    lines: List[str]

    def renamed(self, name: str) -> List[str]:
        """Return the text with another name for the main definition."""
        pattern = re.compile(r"(\.(?:subckt|model|ends)\s+)%s(?=\s|\(|$)" % re.escape(self.name), re.I)
        return [pattern.sub(lambda m: m.group(1) + name, ln) if ln[:1] == "." else ln for ln in self.lines]


@dataclass
class Param:
    """A number that the user can tune."""

    value: float
    unit: str = ""
    low: Optional[float] = None
    high: Optional[float] = None
    log: bool = False
    label: str = ""


@dataclass
class Model:
    """How one part is simulated."""

    ref: str
    kind: str
    origin: str
    title: str = ""
    params: Dict[str, Param] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    issue: str = ""
    states: List[str] = field(default_factory=list)
    state: str = ""
    two_pin: bool = False
    leaks: bool = False  # a block with two pins can have a third way inside, to ground: the current of one pin is not that of the other
    capacitor: bool = False  # the whole current of the part flows through the capacitor C_<tag>
    pins: Tuple[str, ...] = ()
    outputs: Tuple[str, ...] = ()
    clocks: Tuple[str, ...] = ()  # the parameters that are the frequency of a clock in the model
    element: str = ""  # the letter of the element line <letter>_<tag> that stands for the whole part
    stiff: Tuple[str, ...] = ()  # the pins on an ideal voltage source
    write: Optional[Callable[["Writer", "Model"], None]] = field(default=None, repr=False)
    limits: Dict[str, float] = field(default_factory=dict)
    mapping: Optional[Dict[str, Any]] = None
    count: int = 1  # the equal parts in parallel that the symbol stands for. The params are those of one part.
    files: List[Path] = field(default_factory=list)  # the text of the model comes from them. A missing file counts too

    def p(self, name: str) -> float:
        return self.params[name].value

    @property
    def is_open(self) -> bool:
        return self.write is None


class Writer:
    """Collects the SPICE lines of one part. deck.py supplies the node of each pin."""

    def __init__(self, ref: str, tag: str, nodes: Callable[[str], str], lines: List[str], use: Callable[[Block], str]):
        self.ref, self.tag, self.node, self.lines, self.use = ref, tag, nodes, lines, use
        self.unit = ""
        self.startup = False  # True in a transient in which the DC sources rise from 0
        self.warnings: List[str] = []
        self.net: Callable[[str], str] = lambda net: "0"  # the node of a net
        self.element: Callable[[str, str], str] = lambda ref, letter: ""  # the name of the element line of another part, or ""

    def local(self, name: str) -> str:
        """Return the name of an internal node."""
        return "%s%s_%s" % (self.tag, self.unit, name)

    def add(self, letter: str, suffix: str, text: str) -> str:
        """Add an element line and return its name."""
        name = "%s_%s%s%s" % (letter, self.tag, self.unit, "_" + suffix if suffix else "")
        self.lines.append("%s %s" % (name, text))
        return name

    def model(self, suffix: str, text: str) -> str:
        """Add a .model line and return the model name."""
        name = "%s%s_%s" % (self.tag, self.unit, suffix)
        self.lines.append(".model %s %s" % (name, text))
        return name


def num(x: float) -> str:
    return "%.10g" % x


def rise(value: str) -> str:
    """Return the time function of a DC source that starts at 0. The time is the one of ".tran ... startup" in LTspice."""
    return "PWL(0 0 20u %s)" % value


def norm(name: str) -> str:
    s = re.sub(r"_?\{([^{}]*)\}", r"\1", name.replace("~{", "{").replace("_{", "{").replace("^{", "{"))
    return re.sub(r"\s+", "", s).upper()


def part_names(comp: Component, override: Dict[str, Any]) -> List[str]:
    return [n for n in (str(override.get("value") or ""), comp.value, comp.part) if n]


def pins_named(comp: Component, *names: str) -> List[Pin]:
    wanted = {n.upper() for n in names}
    return [p for p in comp.pins.values() if norm(p.name) in wanted]


def first_pin(comp: Component, *names: str) -> Optional[Pin]:
    found = pins_named(comp, *names)
    connected = [p for p in found if p.net]
    return (connected or found or [None])[0]


def smooth_positive(expr: str, width: float) -> str:
    return "0.5*((%s)+sqrt((%s)*(%s)+%s))" % (expr, expr, expr, num(width * width))


def sink(volts: str, knee: str) -> str:
    """Return a factor for a current source that lets a constant current through. It goes from 0 to 1 at the voltage knee.

    It is linear below 0 V. With tanh() on both sides ngspice finds no operating point when such a pin has only a large resistor: the current
    does not change with the voltage, so the voltage jumps between two large values of both signs.
    """
    u = "%s/%s" % (volts, knee)
    return "(%s<0 ? %s : tanh(%s))" % (volts, u, u)


def gate(signal: str, gain: int = 20) -> str:
    """Return a factor that goes from 0 to 1 when the voltage of a node passes 0.5 V. The voltage goes from 0 V to 1 V."""
    return "0.5*(1+tanh((V(%s)-0.5)*%d))" % (signal, gain)


def smooth_min(a: str, b: str, width: float) -> str:
    return "0.5*((%s)+(%s)-sqrt(((%s)-(%s))*((%s)-(%s))+%s))" % (a, b, a, b, a, b, num(width * width))


def terminals(comp: Component) -> Optional[Tuple[str, str]]:
    """Return the two terminals of a part. Pins with the same net count as one terminal."""
    pins = sorted(comp.pins.values(), key=lambda p: (len(p.number), p.number))
    nets: Dict[str, str] = {}
    for p in pins:
        if p.type != "no_connect":
            nets.setdefault(p.net or p.number, p.number)
    if len(pins) == 2:
        return pins[0].number, pins[1].number
    return tuple(nets.values()) if len(nets) == 2 else None  # type: ignore[return-value]


def open_model(comp: Component, note: str, kind: str = "open", issue: bool = False, title: str = "") -> Model:
    m = Model(comp.ref, kind, "open", title or "No model", notes=[] if issue else [note])
    if issue:
        m.issue = note
    return m


def devices(comp: Component, names: Sequence[Sequence[str]]) -> Optional[List[List[str]]]:
    """Return the pin numbers of each device: one device per unit, or devices with numbered pin names (G1, S1, D1)."""
    out: List[List[str]] = []
    for suffix in ("", "1", "2", "3", "4"):
        row = []
        for options in names:
            pin = first_pin(comp, *[o + suffix for o in options])
            row.append(pin.number if pin else "")
        if all(row):
            out.append(row)
    return out or None
