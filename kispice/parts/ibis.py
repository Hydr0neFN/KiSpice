"""Read IBIS files (.ibs): the pins of a chip, and the measured behaviour of their input and output buffers.

The format: "I/O Buffer Information Specification", version 1.1 to 7.2 of the IBIS Open Forum.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple, TypeVar

from ..ltspice.library import read_text
from ..safety import check_file

Three = Tuple[Optional[float], Optional[float], Optional[float]]  # the typical value, and those of the slow and of the fast chip
Table = List[Tuple[float, Three]]
_T = TypeVar("_T")

SUFFIX = re.compile(r"\.(?:ibs|ibis)$", re.I)
NO_BUFFER = ("POWER", "GND", "NC", "CIRCUITCALL", "TERMINATOR_NC")
_SCALE = {"T": 1e12, "G": 1e9, "M": 1e6, "k": 1e3, "K": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
_NUMBER = re.compile(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)([A-Za-z]?)")
_KEYWORD = re.compile(r"\[([^\]]+)\]\s*(.*)$")
_NOTHING: Three = (None, None, None)
_TABLES = {"pulldown": "pulldown", "pullup": "pullup", "gnd clamp": "gnd clamp", "power clamp": "power clamp"}
_NEW_PART = {"component", "model selector", "model", "submodel", "external circuit", "define package model", "test data", "test load", "end"}


class Section(NamedTuple):
    """A keyword with the text after it, and the lines below it."""

    key: str
    text: str
    lines: List[str]


@dataclass
class Pin:
    """A pin of a chip. model is the name of a buffer or of a selector, or it is POWER, GND or NC."""

    number: str
    signal: str
    model: str
    ohms: Optional[float] = None
    henry: Optional[float] = None
    farad: Optional[float] = None


@dataclass
class Chip:
    """A [Component]: one chip in one package."""

    name: str
    maker: str = ""
    package: Dict[str, Three] = field(default_factory=dict)  # R, L and C of a pin that has no values of its own
    pins: Dict[str, Pin] = field(default_factory=dict)
    buses: Dict[str, List[str]] = field(default_factory=dict)  # for a pin: the names of the supplies of its pulldown, pullup, ground clamp and power clamp
    opposite: Dict[str, str] = field(default_factory=dict)  # the second pin of a differential pair, with its first pin
    joined: List[Tuple[str, str, str]] = field(default_factory=list)  # two pins and the model between them
    notes: List[str] = field(default_factory=list)


@dataclass
class Wave:
    """The voltage of a buffer during one edge, with a resistor from its output to a voltage."""

    rising: bool
    ohms: float = 50.0
    volts: Three = _NOTHING
    farad: float = 0.0
    points: Table = field(default_factory=list)


@dataclass
class Buffer:
    """A [Model]: the measured behaviour of one kind of pin."""

    name: str
    kind: str = ""  # the Model_type in lower case
    c_comp: Three = _NOTHING
    supply: Three = _NOTHING
    refs: Dict[str, Three] = field(default_factory=dict)  # the voltages of the supplies when they are not 0 and the voltage range
    tables: Dict[str, Table] = field(default_factory=dict)
    ramps: Dict[bool, List[Optional[Tuple[float, float]]]] = field(default_factory=dict)  # for a rising and a falling edge: volts and seconds, three times
    waves: List[Wave] = field(default_factory=list)
    levels: Dict[str, Three] = field(default_factory=dict)  # vinl, vinh and the other thresholds
    ends: Dict[str, Three] = field(default_factory=dict)  # the parts of a terminator: rgnd, rpower, rac, cac
    extra: List[Tuple[str, str]] = field(default_factory=list)  # the submodels, with their mode
    unread: List[str] = field(default_factory=list)  # keywords that change the behaviour, and that KiSpice does not use
    notes: List[str] = field(default_factory=list)

    @property
    def drives(self) -> bool:
        return bool(self.tables.get("pulldown") or self.tables.get("pullup"))


class Names(Dict[str, _T]):
    """A table by name. When only the case of the letters differs, it is the same name too."""

    def __init__(self) -> None:
        super().__init__()
        self._lower: Dict[str, str] = {}

    def find(self, wanted: str) -> str:
        """Return the name as the table writes it, or "". The table must be complete."""
        if wanted in self:
            return wanted
        if not self._lower:  # set it in one step: a second thread can be here too
            self._lower = {name.lower(): name for name in reversed(list(self))}
        return self._lower.get(wanted.lower(), "")


@dataclass
class File:
    """An IBIS file."""

    chips: Dict[str, Chip] = field(default_factory=dict)
    selectors: Names[List[Tuple[str, str]]] = field(default_factory=Names)  # the buffers that a pin can have, with a text for each
    raw: Names[List[Section]] = field(default_factory=Names)  # the text of each buffer
    raw_extra: Names[List[Section]] = field(default_factory=Names)  # the text of each submodel
    known: Dict[Tuple[str, str], Any] = field(default_factory=dict)  # what was looked up before: a chip can have thousands of pins with one model

    def _once(self, what: str, name: str, make: Callable[[], _T]) -> _T:
        key = what, name
        if key not in self.known:
            self.known[key] = make()
        return self.known[key]

    def _group(self, model: str) -> Tuple[Optional[str], str]:
        """Return the selector for the model name of a pin, or None, and the buffer that the pin has itself. Some files give a pin one buffer of a selector."""
        group = self.selectors.find(model)
        if group:
            return group, ""
        name = self.raw.find(model)
        first = self._once("first", "", lambda: {m: group for group, rows in reversed(list(self.selectors.items())) for m, _ in rows})
        return first.get(name) if name else None, name

    def choices(self, model: str) -> List[Tuple[str, str]]:
        """Return the buffers for the model name of a pin. The first one is the usual one."""
        group, name = self._group(model)
        if group is None:
            return [(name, "")] if name else []
        rows = self._once("rows", group, lambda: [row for row in self.selectors[group] if self.raw.find(row[0])])
        return sorted(rows, key=lambda row: row[0] != name) if name else rows

    def buffer(self, name: str) -> Buffer:
        found = self.raw.find(name)
        if not found:
            raise LookupError("The IBIS file has no model %r." % name)
        return _buffer(found, self.raw[found])

    def supply(self, name: str) -> Optional[float]:
        """Return the usual supply voltage of a buffer. It does not read the tables."""
        def read() -> Optional[float]:
            texts = [" ".join([part.text] + part.lines) for part in self.raw[self.raw.find(name)] if part.key == "voltage range"]
            return _three(texts[0])[0] if texts else None

        return self._once("supply", name, read)

    def kinds(self, model: str) -> Set[str]:
        """Return the kinds of the buffers that a pin with this model can have, for example input or 3-state. It does not read the tables."""
        def read() -> Set[str]:
            parts = [part for name in {self.raw.find(name) for name, _ in self.choices(model)} for part in self.raw[name] if part.key == "model"]
            return {_pairs(part.lines).get("model_type", "").strip().lower() for part in parts} - {""}

        group, name = self._group(model)
        return self._once("kinds", group or name, read)

    def submodel(self, name: str) -> Optional[Buffer]:
        found = self.raw_extra.find(name)
        return _buffer(found, self.raw_extra[found]) if found else None


def is_ibis(path: Path) -> bool:
    return bool(SUFFIX.search(Path(path).name))


_files: Dict[Tuple[str, int, int], File] = {}  # the files that were read last


def read(path: Path) -> File:
    """Read a file. Raise LookupError with the reason when it cannot be used."""
    info = check_file(path)
    key = (str(path), info.st_mtime_ns, info.st_size)
    found = _files.get(key)
    if found is None:
        found = parse(read_text(path)[0])
        if len(_files) > 7:
            _files.clear()
        _files[key] = found
    return found


def value(word: str) -> Optional[float]:
    """Read a number with a suffix, for example 5.0pF. Letters behind the suffix are the unit. NA gives None."""
    m = _NUMBER.match(word)
    if not m:
        return None
    found = float(m.group(1)) * _SCALE.get(m.group(2), 1.0)
    return found if math.isfinite(found) else None


def _nonneg(three: Three, notes: List[str], what: str) -> Three:
    """Leave out negative values, which no resistance, inductance or capacitance has, and write a note."""
    if any(v is not None and v < 0 for v in three):
        notes.append("The file has a negative %s. KiSpice ignores it." % what)
    return tuple(None if v is None or v < 0 else v for v in three)  # type: ignore


def _three(text: str) -> Three:
    found = [value(w) for w in text.replace("=", " ").split()[:3]] + [None] * 3
    return found[0], found[1], found[2]


def _sections(text: str) -> List[Section]:
    out: List[Section] = []
    mark = "|"
    for raw in text.splitlines():
        found = _KEYWORD.match(raw.strip())
        if found and re.sub(r"[\s_]+", " ", found.group(1)).strip().lower() == "comment char" and found.group(2):
            mark = found.group(2)[0]
            continue
        line = raw.split(mark, 1)[0].strip().replace("\0", "")
        if not line:
            continue
        found = _KEYWORD.match(line)
        if found:
            out.append(Section(re.sub(r"[\s_]+", " ", found.group(1)).strip().lower(), found.group(2).strip(), []))
        elif out:
            out[-1].lines.append(line)
    return out


def parse(text: str) -> File:
    """Read the text of a file. The buffers stay text until they are used, because a file can have hundreds."""
    out = File()
    chip: Optional[Chip] = None
    group: Optional[List[Section]] = None
    known = ended = False
    for part in _sections(text):
        known, ended = known or part.key in ("ibis ver", "component", "model"), ended or part.key == "end"
        if part.key in _NEW_PART:
            chip, group = None, None
        if part.key == "component":
            chip = out.chips.setdefault(part.text, Chip(part.text))
        elif part.key == "model selector":
            out.selectors[part.text] = [(words[0], words[1] if len(words) > 1 else "") for words in (ln.split(None, 1) for ln in part.lines)]
        elif part.key in ("model", "submodel"):
            group = (out.raw if part.key == "model" else out.raw_extra).setdefault(part.text.split(None, 1)[0] if part.text else "", [])
            group.append(part)
        elif group is not None:
            group.append(part)
        elif chip is not None:
            _of_chip(chip, part)
    if not known:
        raise LookupError("This is not an IBIS file: it has no [IBIS Ver].")
    if not out.chips:
        raise LookupError("The IBIS file has no [Component], so it does not tell which pin has which buffer.")
    if not ended:
        for chip in out.chips.values():
            chip.notes.append("The file has no [End], so its last part can be missing. Get the file again from the maker of the chip.")
    for chip in out.chips.values():
        if not chip.package and not any(p.ohms is not None or p.henry is not None or p.farad is not None for p in chip.pins.values()):
            chip.notes.append("The file has no [Package] values, so KiSpice uses 0 for R, L and C of the pins.")
    return out


def _of_chip(chip: Chip, part: Section) -> None:
    rows = [ln.split() for ln in part.lines]
    if part.key == "manufacturer":
        chip.maker = part.text
    elif part.key == "package":
        for row in rows:
            if row[0].lower() in ("r_pkg", "l_pkg", "c_pkg"):
                chip.package[row[0][0].upper()] = _nonneg(_three(" ".join(row[1:])), chip.notes, row[0] + " of the package")
    elif part.key == "pin":
        order, bad = [w.lower() for w in part.text.split()][2:] or ["r_pin", "l_pin", "c_pin"], []
        for row in rows:
            if len(row) >= 3:
                own = dict(zip(order, (value(w) for w in row[3:])))
                found = [own.get(key) for key in ("r_pin", "l_pin", "c_pin")]
                if any(v is not None and v < 0 for v in found):
                    bad.append(row[0])
                chip.pins[row[0]] = Pin(row[0], row[1], row[2], *(None if v is None or v < 0 else v for v in found))
        if bad:
            chip.notes.append("The file has negative package values for %d pins, for example %s. KiSpice ignores them." % (len(bad), bad[0]))
    elif part.key == "pin mapping":
        chip.buses.update((row[0], [w if w.upper() != "NC" else "" for w in row[1:5]] + [""] * (5 - len(row))) for row in rows if len(row) >= 3)
    elif part.key == "diff pin":
        chip.opposite.update((row[1], row[0]) for row in rows if len(row) >= 2)
    elif part.key == "series pin mapping":
        chip.joined += [(row[0], row[1], row[2]) for row in rows if len(row) >= 3]


def _rows(lines: Iterable[str]) -> Table:
    """Read a table. Its first column rises, as in the specification. A file with falling values is turned."""
    out: Table = []
    for line in lines:
        words = line.split()
        x = value(words[0])
        if x is not None and len(words) > 1:
            out.append((x, _three(" ".join(words[1:]))))
    if len(out) > 1 and out[0][0] > out[-1][0]:
        out.reverse()
    return [row for i, row in enumerate(out) if not i or row[0] > max(r[0] for r in out[max(0, i - 3):i])]


def _pairs(lines: Iterable[str]) -> Dict[str, str]:
    """Read lines such as "Vinl = 0.8V"."""
    found = (re.match(r"([A-Za-z][\w/+-]*)\s*=?\s*(.*)$", ln) for ln in lines)
    return {m.group(1).lower(): m.group(2) for m in found if m}


def _buffer(name: str, parts: List[Section]) -> Buffer:
    out = Buffer(name)
    for part in parts:
        if part.key in ("model", "submodel"):
            own = _pairs(part.lines)
            out.kind = own.get("model_type", own.get("submodel_type", "")).strip().lower()
            out.c_comp = _nonneg(_three(own.get("c_comp", "")), out.notes, "C_comp of the buffer %s" % name)
            pieces = [_nonneg(_three(own[k]), out.notes, "%s of the buffer %s" % (k, name)) for k in ("c_comp_pullup", "c_comp_pulldown", "c_comp_power_clamp", "c_comp_gnd_clamp") if k in own]
            if out.c_comp[0] is None and pieces:
                out.c_comp = tuple(sum(p[i] or 0.0 for p in pieces) if all(p[i] is not None for p in pieces) else None for i in range(3))  # type: ignore
            out.levels.update((k, (value(v), None, None)) for k, v in own.items() if k in ("vinl", "vinh"))
        elif part.key == "model spec" or part.key == "receiver thresholds":
            out.levels.update((k, _three(v)) for k, v in _pairs(part.lines).items() if k in ("vinl", "vinh", "vinh+", "vinh-", "vinl+", "vinl-", "vth"))
        elif part.key == "voltage range":
            out.supply = _three(" ".join([part.text] + part.lines))
        elif part.key.endswith(" reference"):
            out.refs[part.key[:-10]] = _three(" ".join([part.text] + part.lines))
        elif part.key in _TABLES:
            out.tables[_TABLES[part.key]] = _rows(part.lines)
        elif part.key in ("rgnd", "rpower", "rac", "cac"):
            out.ends[part.key] = _three(" ".join([part.text] + part.lines))
        elif part.key == "ramp":
            for key, text in _pairs(part.lines).items():
                if key in ("dv/dt_r", "dv/dt_f"):
                    out.ramps[key[-1] == "r"] = [_slope(w) for w in (re.sub(r" ?/ ?", "/", " ".join(text.split())).split() + ["NA"] * 3)[:3]]
        elif part.key in ("rising waveform", "falling waveform"):
            out.waves.append(_wave(part))
        elif part.key == "add submodel":
            out.extra += [(row[0], row[1] if len(row) > 1 else "All") for row in (ln.split() for ln in part.lines)]
        elif part.key in ("external model", "driver schedule", "series current", "series mosfet", "r series", "l series", "c series", "gnd pulse table", "power pulse table"):
            out.unread.append(part.key)
    return out


def _slope(word: str) -> Optional[Tuple[float, float]]:
    volts, _, time = word.partition("/")
    v, t = value(volts), value(time)
    return (abs(v), abs(t)) if v and t else None


def _wave(part: Section) -> Wave:
    names = [ln for ln in part.lines if ln[0].isalpha()]
    own = _pairs(names)
    volts = tuple(value(own[k]) if k in own else None for k in ("v_fixture", "v_fixture_min", "v_fixture_max"))
    ohms = value(own.get("r_fixture", ""))
    return Wave(part.key == "rising waveform", ohms if ohms else 50.0, volts, value(own.get("c_fixture", "")) or 0.0, _rows(ln for ln in part.lines if not ln[0].isalpha()))  # type: ignore


def of_corner(three: Three, corner: int) -> Optional[float]:
    """Return the value for a corner, or the typical value when the file gives none."""
    return three[corner] if three[corner] is not None else three[0]


def curve(table: Table, corner: int) -> List[Tuple[float, float]]:
    """Return the points of a table for a corner. A corner without values has those of the typical chip."""
    column = corner if sum(row[1][corner] is not None for row in table) > 1 else 0
    return [(x, y[column]) for x, y in table if y[column] is not None]  # type: ignore
