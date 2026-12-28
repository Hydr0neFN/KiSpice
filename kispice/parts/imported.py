"""Parts and SPICE texts of an LTspice schematic that KiCad imported.

KiCad keeps the symbols, the nets and the texts of an .asc file, but it writes wrong SPICE lines for many of the parts. For each part this module
builds the line that LTspice writes into its netlist, and translates it to ngspice.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from ..kicad.design import Component, Design, Pin
from ..kicad.schematic import Page, Schematic
from ..kicad.spicefile import spice_net_name
from ..ltspice import library
from ..ltspice.schematic import Placed, Sheet, read_asc
from ..ltspice.translate import (WAVES, Node, Scope, Unsupported, first_level, fmt, in_order, node_name, num as constant, parse_expr, pulse_times, read_params,
                                 read_source, rebuild, source_fields)
from ..safety import Refused, normalize, split_options
from . import discrete
from .attach import Found, LtspiceLibrary, Part, connect, finish, shell
from .choose import generic
from .model import Block, Model, Param, Writer, num, open_model, rise

# The basic symbols of LTspice, for a computer without LTspice.
_SYMBOLS = {name: letter for letter, names in {
    "R": "res res2 europeanresistor", "C": "cap polcap europeancap europeanpolcap xtal", "L": "ind ind2 fixedind ferritebead ferritebead2",
    "D": "diode led schottky zener tvsdiode varactor", "Q": "npn npn2 npn3 npn4 pnp pnp2 pnp4 lpnp", "M": "nmos nmos4 pmos pmos4", "J": "njf pjf",
    "Z": "mesfet nigbt pigbt", "V": "voltage battery cell signal", "I": "current load load2", "B": "bv bi bi2", "E": "e e2 epoly", "F": "f",
    "G": "g g2 gpoly", "H": "h", "S": "sw", "W": "csw", "T": "tline", "O": "ltline", "U": "urc urc2",
}.items() for name in names.split()}
_DEVICES = {name: device for device, names in {
    "AND": "and", "BUF": "buf buf1 inv", "OR": "or", "XOR": "xor", "COUNTER": "counter", "DFLOP": "dflop", "SRFLOP": "srflop", "PHASEDET": "phidet",
    "SCHMITT": "schmitt schmtbuf schmtinv diffschmitt diffschmtbuf diffschmtinv", "MODULATOR": "modulate modulate2", "OTA": "ota ota2 mota mota2 mota3 mota8",
    "SAMPLEHOLD": "sample", "VARISTOR": "varistor",
}.items() for name in names.split()}
_KICAD = {"R": "R", "C": "C", "L": "L", "V": "V", "I": "I", "E": "E", "F": "F", "G": "G", "H": "H", "TLINE": "T", "SUBCKT": "X", "D": "D", "SW": "S",
          "NPN": "Q", "PNP": "Q", "NMOS": "M", "PMOS": "M", "NJFET": "J", "PJFET": "J", "NMES": "Z", "PMES": "Z"}
_LETTERS = "RCLVIBDQMJZSWTOUEFGHA"
# LTspice knows these model names without a .model line.
_DEFAULTS = library.parse_text("\n".join(".model %s %s" % (n, n) for n in "D NPN PNP LPNP NMOS PMOS NJF PJF NMF PMF NIGBT PIGBT SW CSW LTRA URC".split()))

_WHAT = {"R": ("Resistor", "ohm", 0.01), "C": ("Capacitor", "F", 0.10), "L": ("Inductor", "H", 0.20)}  # with the usual tolerance
_EXTRA = {
    "R": {},
    "C": {"rser": ("ESR", "ohm", "Series resistance"), "lser": ("ESL", "H", "Series inductance"), "rpar": ("Rpar", "ohm", "Parallel resistance"),
          "cpar": ("Cpar", "F", "Parallel capacitance")},
    "L": {"rser": ("DCR", "ohm", "Winding resistance"), "rpar": ("Rpar", "ohm", "Parallel resistance"), "cpar": ("Cpar", "F", "Parallel capacitance")},
}
_LIMITS = {"tol": ("tolerance", 0.01), "pwr": ("watts", 1.0), "v": ("volts", 1.0), "ipk": ("amps", 1.0), "irms": ("amps", 1.0)}
_LABELS = {"mfg", "pn", "type", "noiseless"}
_ARGS = {  # the numbers of each waveform: name, unit, label. A name in lower case gets the letter V or I, and it has the unit of the source.
    "PULSE": (("initial", "", "First level"), ("on", "", "Second level"), ("Tdelay", "s", "Delay"), ("Trise", "s", "Rise time"), ("Tfall", "s", "Fall time"),
              ("Ton", "s", "On time"), ("Tperiod", "s", "Period"), ("Ncycles", "", "Number of cycles")),
    "SIN": (("offset", "", "Offset"), ("amp", "", "Amplitude"), ("Freq", "Hz", "Frequency"), ("Tdelay", "s", "Delay"), ("Theta", "1/s", "Damping"),
            ("Phi", "deg", "Phase")),
    "EXP": (("initial", "", "First level"), ("pulsed", "", "Second level"), ("Td1", "s", "Rise delay"), ("Tau1", "s", "Rise time constant"),
            ("Td2", "s", "Fall delay"), ("Tau2", "s", "Fall time constant")),
}
_QUIET = {".backanno", ".end", ".save", ".probe", ".title", ".wave", ".text", ".print", ".plot"}
# LTspice does not use these lines on a sheet below the first one.
_FIRST_ONLY = set(".option .options .temp .tran .ac .dc .op .step .noise .tf .meas .measure .four .fourier .net .fra .global".split())
_LTSPICE_OPTIONS = {"plotwinsize", "numdgt", "measdgt", "nomarch", "fastaccess", "baudrate", "topologycheck", "meascplxfmt", "logparams", "plotreltol", "plotvntol",
                    "plotabstol", "accuratemodels", "thev_induc", "ptrantau", "ptranmax", "sstol", "dfile"}  # they do not change a result of KiSpice
_VOLTS = re.compile(r"(?i)\bv\(\s*([^\s(),]+)\s*(?:,\s*([^\s(),]+)\s*)?\)")
_AMPS = re.compile(r"(?i)\bi([a-z]?)\(\s*([^\s(),]+)\s*\)")
_START = re.compile(r"(?i)\bv\(\s*([^\s(),]+)\s*\)\s*=?\s*(\{[^}]*\}|[^\s,]+)[\s,]*")
_POLY = re.compile(r"(?i)\bpoly\s*\(\s*(\d+)\s*\)\s*(.*)$")
_MILLI = re.compile(r"(?<![\w.])\d+\.?\d*M(?![A-Za-z])")
_MANY = re.compile(r"\[(\d+):(\d+)\]$")  # LTspice draws parallel parts as one symbol, for example C1[1:4]
_MOST = 1000  # parallel parts of one symbol
_BUS = re.compile(r"(?!Net-\(|unconnected-\().*\[\d+(?::|\.\.)\d+\]")  # KiCad puts the names of parts into the automatic names of nets
_NODES = {"A": 8, "E": 4, "G": 4, "M": 4, "O": 4, "S": 4, "T": 4, "J": 3, "Q": 3, "U": 3, "Z": 3}  # of an element line. The other letters have two.


def is_imported(comp: Component) -> bool:
    """Return True for a part that KiCad made from a symbol of LTspice. The importer puts all of them in one library."""
    return comp.lib.lower() == "ltspice"


def _symbol_file(name: str, root: Path, ltspice: LtspiceLibrary) -> Optional[Path]:
    """Return the file of a symbol. name is in lower case, and it can have folders before it. A file beside the project wins."""
    try:
        near = library.find_file(name.rsplit("/", 1)[-1] + ".asy", str(root), [])
    except Refused:
        return None
    return Path(near) if near else ltspice.symbol(name)


def restore_blocks(schematic: Schematic, design: Design, root: Path, ltspice: LtspiceLibrary) -> List[str]:
    """Make a part of each empty sheet that KiCad 10 makes of an LTspice symbol of the type BLOCK. Return notes for the user. Call it before attach()."""
    good, notes = [], []
    for page in schematic.pages:
        for block in page.blocks:
            path = _symbol_file(block.name, root, ltspice)
            try:
                symbol = library.read_asy(path) if path else library.Symbol("")
            except (OSError, ValueError):
                symbol = library.Symbol("")
            names = [text for text, _, _ in block.pins]
            found = symbol.written if [p.name for p in symbol.written] == names else [p for n in names for p in symbol.pins if p.name == n]
            if len(found) != len(names) or len({p.spice_order for p in found}) != len(names) or not names:
                notes.append("KiCad made an empty sheet of the LTspice part %s (%s), so this part is missing in the simulation. KiSpice needs its symbol file %s.asy. "
                             "Install LTspice, or copy this file into the folder of the project." % (block.ref, block.name, block.name))
                continue
            ref = block.ref
            while ref in design.components:
                ref += "_"
            comp = Component(ref, symbol.attrs.get("Value", block.name), "ltspice", block.name, symbol.attrs.get("Description", ""), sheet=page.name,
                             fields={"LT_InstName": block.ref}, uuids=[block.uuid], pins={str(p.spice_order): Pin(ref, str(p.spice_order), p.name) for p in found})
            comp.set_units([("A", list(comp.pins))])
            schematic.add_part(page, block, comp, list(comp.pins))
            good.append("%s (%s)" % (ref, comp.value))
    if good:
        notes.append("KiCad made empty sheets of these LTspice parts: %s. KiSpice simulates them as parts, but the netlist and the board of KiCad do not have them." % ", ".join(good))
    return notes


def _same(a: str, b: str) -> bool:
    return " ".join(normalize(a).split()).lower() == " ".join(normalize(b).split()).lower()


def _range(x: float) -> Tuple[Optional[float], Optional[float], bool]:
    return (x / 10, x * 10, True) if x > 0 else (2 * x, 0.0, False) if x < 0 else (None, None, False)


def _function_name(line: str) -> str:
    return re.split(r"[\s(]+", line.lower())[1]


def _nodes(line: str) -> List[str]:
    """Return the nodes of an element line."""
    letter, words = line[0].upper(), library.parse_fields(library.plain_call(line))[0]
    count = _NODES.get(letter, 2)
    if letter == "X":
        return words[1:-1]
    if letter in "EG" and (len(words) < 6 or re.match(r"(?i)(value|poly|table|laplace)\b", words[3])):
        count = 2
    return words[1:min(count, len(words) - 2 if letter == "M" else count) + 1]


class Values:
    """The numbers of the .param lines of a sheet. fixed holds the variables of the bench, or what the symbol of the sheet gives. They win over a .param line.

    first has the values of the first sheet, for a sheet below it. The .param lines of the sheet win over them.
    """

    def __init__(self, lines: Sequence[str], fixed: Dict[str, float], temperature: float, first: Optional["Values"] = None) -> None:
        self.functions = [ln for ln in lines if re.match(r"(?i)\.(func|params?)\s+\w+\s*\(", ln)]
        if first:
            own = {_function_name(ln) for ln in self.functions}
            more = [ln for ln in first.functions if _function_name(ln) not in own]
            self.functions, lines = self.functions + more, list(lines) + more
        self.scope = scope = Scope()
        texts = read_params(lines, scope)
        fixed = {k.lower(): v for k, v in fixed.items() if k.lower() not in ("time", "temp")}
        fixed = dict({k: v for k, v in first.numbers.items() if k not in texts}, **fixed) if first else fixed
        scope.params |= set(texts) | set(fixed)
        scope.const.update({k: constant(v) for k, v in fixed.items()})
        scope.const["temp"] = constant(temperature)
        self.own: Dict[str, float] = {}  # the parameters that are a number in the text itself
        trees: Dict[str, Node] = {}
        self.faults: Dict[str, str] = {}
        for key, text in texts.items():
            try:
                tree = parse_expr(text)
                if tree[0] == "n":
                    self.own[key] = tree[1]
                if key not in fixed:
                    trees[key] = tree
            except (Unsupported, ValueError) as exc:
                self.faults[key] = str(exc)
        for key in in_order(trees):
            value = self._value(trees[key])
            if value is None:
                self.faults[key] = "it is not a number"
            else:
                scope.const[key] = constant(value)
        self.numbers = {k: v[1] for k, v in scope.const.items() if v[0] == "n" and k != "temp"}

    def _value(self, tree: Node) -> Optional[float]:
        def nominal(node: Node) -> Optional[Node]:
            """The functions with a random result give their middle."""
            if node[0] == "f" and node[1] in ("mc", "gauss", "flat"):
                return node[2][0] if node[1] == "mc" else constant(0.0)
            return None

        try:
            value = self.scope.value(self.scope.resolve(rebuild(tree, nominal)))
        except (Unsupported, ValueError, OverflowError):
            return None
        return value if value is not None and math.isfinite(value) else None

    def number(self, text: str) -> Optional[float]:
        """Return the number of an expression, or None when it depends on the circuit."""
        try:
            return self._value(parse_expr(text)) if text.strip() else None
        except (Unsupported, ValueError):
            return None

    def lines(self, texts: Iterable[str]) -> List[str]:
        """Return .param and .func lines for the names in the texts."""
        words = set(re.findall(r"[a-z_]\w*", "\n".join(texts).lower()))
        functions: List[str] = []
        while True:  # a function can use another one
            more = [ln for ln in self.functions if _function_name(ln) in words]
            if len(more) == len(functions):
                break
            functions = more
            words |= set(re.findall(r"[a-z_]\w*", "\n".join(functions).lower()))
        return [".param %s=%s" % (k, fmt(v)) for k, v in self.numbers.items() if k in words] + functions


class Line(NamedTuple):
    """What LTspice writes after the nodes of a part. For a subcircuit, model is its name, tail has its parameters and file is its model file."""

    letter: str
    tail: str
    model: str = ""
    file: str = ""


class Step(NamedTuple):
    """A .step line for a parameter: the first value, and the lowest and the highest one."""

    name: str
    first: float
    low: float
    high: float


@dataclass
class _Texts:
    """The SPICE lines of a sheet, sorted by their use."""

    params: List[str] = field(default_factory=list)
    options: List[str] = field(default_factory=list)
    starts: List[str] = field(default_factory=list)  # .ic and .nodeset
    analyses: List[str] = field(default_factory=list)
    steps: List[str] = field(default_factory=list)
    couplings: List[str] = field(default_factory=list)
    elements: List[str] = field(default_factory=list)
    joined: List[str] = field(default_factory=list)  # .global
    temperature: str = ""
    temperatures: List[str] = field(default_factory=list)  # of .temp
    max_step: str = ""
    dropped: List[str] = field(default_factory=list)

    def read(self, text: str, first: bool) -> None:
        """Read a text of the first sheet, or of a sheet below it."""
        depth = 0
        for _, line in library.logical_lines(normalize(text)):
            word = line.split(None, 1)[0].lower()
            if word == ".subckt":
                depth += 1
            elif word.startswith(".ends"):
                depth = max(0, depth - 1)
            elif depth or word in (".model", ".lib", ".include", ".inc") or word in _QUIET or not first and word in _FIRST_ONLY:
                continue
            elif word in (".option", ".options"):
                words, pairs = library.parse_fields(line)
                rest = words[1:]
                for key, value in pairs:
                    if key.lower() == "temp":
                        self.temperature = value
                    elif key.lower() == "maxstep":
                        self.max_step = value
                    elif key.lower() not in _LTSPICE_OPTIONS:
                        rest.append("%s=%s" % (key, value))
                good, bad = split_options(" ".join([".options"] + rest))
                self.options += [".options " + " ".join(good)] if good else []
                self.dropped += [".options " + " ".join(bad)] if bad else []
            elif word == ".temp":
                self.temperatures = line.split()[1:]
                self.temperature = (self.temperatures + [""])[0]
            elif word in (".param", ".params"):
                self.params.append(line)
                self.dropped += [".param %s=" % key for key, value in library.parse_fields(line)[1] if not value]  # the bench can still have its old number
            elif word[0] == ".":
                {".func": self.params, ".ic": self.starts, ".nodeset": self.starts, ".tran": self.analyses,
                 ".ac": self.analyses, ".dc": self.analyses, ".op": self.analyses, ".step": self.steps, ".global": self.joined}.get(word, self.dropped).append(line)
            else:
                (self.couplings if word[0] == "k" else self.elements).append(line)


class Place:
    """The SPICE lines of a sheet, and the names that they can use. LTspice makes a subcircuit of each sheet below the first one, so each has its own names."""

    def __init__(self, page: Page, above: Optional["Place"], number: int) -> None:
        self.page, self.above, self.number = page, above, number
        self.pages = [page]
        self.asc: Optional[Sheet] = None  # its .asc file
        self.lib = library.LibFile("")
        self.texts = _Texts()
        self.refs: Dict[str, str] = {}  # the parts by their names in LTspice, in lower case
        self.nets: Dict[str, str] = {}  # the nets by their labels, in lower case
        self.given: List[Tuple[str, str]] = []  # the parameters that the symbol of the sheet gives

    def name(self, ref: str) -> str:
        """Return the name of a part in LTspice, or "". KiCad adds the names of the sheets to it."""
        end = self.page.suffix
        return ref[:len(ref) - len(end)] if ref.upper().endswith(end.upper()) else ""


class Imported:
    """The imported parts and the SPICE texts of one schematic."""

    def __init__(self, design: Design, pages: Sequence[Page], root: Path, ltspice: LtspiceLibrary) -> None:
        self.design, self.root, self.ltspice = design, root, ltspice
        self.parts = {ref: c for ref, c in design.components.items() if is_imported(c)}
        self.notes: List[str] = []
        self.warnings: List[str] = []  # for each run
        self.refs = {ref.lower(): ref for ref in design.components}
        self.places: List[Place] = []
        self._place_of: Dict[str, Place] = {}
        self._files: Set[Path] = set()
        self._find_places(pages)
        self.first = self.places[0]
        self._read_sheets()
        for comp in self.parts.values():  # KiCad does not keep the value of a part that it made a sheet of
            placed = self._in_asc(comp) if "LT_InstName" in comp.fields else None
            comp.value = placed.attrs.get("Value", comp.value) if placed else comp.value
        used: List[str] = []
        others: List[Tuple[Place, str]] = []
        for place in self.places:
            texts = []
            for text in dict.fromkeys(t for page in place.pages for t in page.texts):
                found = self._is_directive(place, text)
                if found:
                    texts.append(text)
                elif found is None:
                    others.append((place, text))
            place.lib = library.parse_text("\n".join(texts), str(root))
            for text in texts:
                place.texts.read(text, place is self.first)
            used += texts
        t = self.first.texts
        t.analyses = [self._whole(line) for line in t.analyses]
        self._find_nets()
        self._read_elements(others)
        self._check_nodes()
        self._name_ranges()
        self.coupled = {p.refs.get(w.lower(), "").lower() for p in self.places for line in p.texts.couplings for w in line.split()[1:-1]}
        self.cache: Dict[Tuple[Any, ...], Tuple[library.Extract, Found]] = {}
        lines = t.options + t.analyses + t.steps + [t.temperature, t.max_step]
        for p in self.places:
            lines += p.texts.params + p.texts.starts + p.texts.couplings + p.texts.elements + [value for _, value in p.given]
        self.words = set(re.findall(r"[a-z_]\w*", "\n".join(lines + used + [self.line(c).tail for c in self.parts.values()]).lower()))
        std_missing: List[str] = []
        for target in dict.fromkeys(target for p in self.places for target in p.lib.includes):
            try:
                found = library.find_file(target, str(root), self.folders())
            except Refused as exc:
                self.notes.append(str(exc))
                continue
            if found is None:
                self._files.update(map(Path, library.expected(target, str(root), self.folders())))
                if Path(target.replace("\\", "/")).name.lower() in ("standard.dio", "standard.bjt", "standard.jft", "standard.mos"):
                    std_missing.append(target)
                else:
                    self.notes.append("KiSpice cannot find the file %s that the schematic includes. Put it into the folder of the project." % target)
        if std_missing:
            self.notes.append("KiSpice cannot find LTspice's standard model files (standard.dio, .bjt, .jft, .mos). Only parts that take their model from them need them.")
        out = list(dict.fromkeys(line for p in self.places for line in p.texts.dropped))
        if out:
            self.notes.append("KiSpice does not use this text of the schematic: %s%s." % ("; ".join(out[:6]), "" if len(out) < 7 else "; and %d more lines" % (len(out) - 6)))

    def _find_places(self, pages: Sequence[Page]) -> None:
        """Make a place for each sheet of LTspice. Another sheet belongs to the place above it, because KiCad reads the SPICE lines of all sheets together."""
        found: Dict[str, Place] = {}
        for page in pages:
            above = found.get(page.path.rpartition("/")[0], self.places[0] if self.places else None)
            if above is None or page.instance:
                self.places.append(Place(page, above, len(self.places)))
                found[page.path] = self.places[-1]
            else:
                above.pages.append(page)
                found[page.path] = above
            self._place_of.update((s.ref, found[page.path]) for s in page.symbols)

    def place(self, comp: Component) -> Place:
        return self._place_of.get(comp.ref, self.first)

    # ---- the .asc files --------------------------------------------------------------------------------------------------------

    def _read_sheets(self) -> None:
        """Read the .asc file of each sheet, and the parameters that the symbols of the sheets give."""
        lost = []
        for place in self.places:
            names = {place.name(ref).upper() for ref, comp in self.parts.items() if self.place(comp) is place}
            names = (names | {p.page.instance.upper() for p in self.places if p.above is place}) - {""}
            place.asc = self._read_asc(place, names)
            if place.asc is None and (names or place is self.first):
                lost.append(place.page.file.stem + ".asc")
            placed = place.above.asc.parts.get(place.page.instance.upper()) if place.above and place.above.asc else None
            if placed:
                attrs = dict(self._attributes(placed.symbol), **placed.attrs)
                place.given = library.parse_fields(" ".join(attrs.get(k, "") for k in ("Value", "Value2", "SpiceLine", "SpiceLine2")))[1]
        if lost and len(self.places) > 1:
            self.notes.append("KiCad does not keep some values of an LTspice schematic, for example the series resistance of a source and the parameters of a sheet. "
                              "Copy these files into the folder of the project, then KiSpice reads them from there: %s." % ", ".join(dict.fromkeys(lost)))
        elif lost:
            self.notes.append("KiCad does not keep some values of an LTspice schematic, for example the series resistance of a source. "
                              "Copy the .asc file into the folder of the project, then KiSpice reads them from it.")

    def _read_asc(self, place: Place, names: Set[str]) -> Optional[Sheet]:
        """Read the .asc file of a sheet in the folder of the project. For the first sheet, a file with another name counts when it has all the parts."""
        folder = self.root.parent
        same = Path(library.find_file(place.page.file.stem + ".asc", str(self.root), []) or folder / (place.page.file.stem + ".asc"))
        others = {p.page.file.stem.lower() for p in self.places}
        more = [p for p in sorted(folder.glob("*.asc")) if not p.name.startswith("._")][:20] if place is self.first and names else []
        more = [p for p in more if p.stem.lower() not in others]
        for path in [same] + more:
            try:
                sheet = read_asc(path)
            except (OSError, ValueError):
                continue
            found = names & set(sheet.parts)
            if len(found) == len(names) or path == same and found:
                return sheet
        return None

    def _in_asc(self, comp: Component) -> Optional[Placed]:
        """Return a part of the .asc file by its name."""
        place = self.place(comp)
        return place.asc.parts.get(place.name(comp.ref).upper()) if place.asc else None

    def _find_nets(self) -> None:
        """Find the names of the parts and the nets of each sheet."""
        joined = {name.lower() for line in self.first.texts.joined for name in line.split()[1:]}
        apart: Dict[str, Set[str]] = {}
        for place in self.places:
            for page in place.pages:
                for label in page.labels:
                    if label.net and label.kind != "sheet":  # the pin of a sheet has a name of the other sheet
                        place.nets.setdefault(label.text.lower(), label.net)
                        if label.text.lower().startswith("$g_") or label.text.lower() in joined:
                            apart.setdefault(label.text, set()).add(label.net)
        for ref, place in self._place_of.items():
            place.refs[(place.name(ref) or ref).lower()] = ref
        self.first.refs = self.refs
        for net in self.design.nets:
            for name in (spice_net_name(net).lower(), net.lower()):
                self.first.nets.setdefault(name, net)
        for net in self.design.nets:  # a local label of the first sheet
            self.first.nets.setdefault(spice_net_name(net).lower().lstrip("/"), net)
        names = [name for name, nets in apart.items() if len(nets) > 1]
        if names:
            self.notes.append("LTspice joins the nets with the name %s on all sheets. KiCad made local labels of this name, so these nets are not connected. "
                              "Replace these labels by global labels." % " or ".join(sorted(names)))

    def _is_directive(self, place: Place, text: str) -> Optional[bool]:
        """KiCad makes a plain text from a comment of LTspice, also when the comment is a SPICE line that is switched off.

        None: the .asc file does not have this text, and it has no line that starts with a dot.
        """
        if place.asc is not None:
            if any(_same(text, t) for t in place.asc.directives):
                return True
            if any(_same(text, t) for t in place.asc.comments):
                return False
        return True if any(re.match(r"\s*(\.[a-z]|k\w*\s+l\w*\s+l)", ln, re.I) for ln in text.splitlines()) else None

    def _read_elements(self, texts: Iterable[Tuple[Place, str]]) -> None:
        """Take the element lines from texts that are new or different in KiCad, or that have no .asc file. The nodes of such a line are nets of its sheet."""
        taken, lost = [], []
        for place, text in texts:
            own = {ln.split()[0].lower() for t in (place.asc.directives if place.asc else []) for _, ln in library.logical_lines(normalize(t))}
            for _, line in library.logical_lines(normalize(text)):
                name, letter, rest = line.split()[0], line[0].upper(), line.split(None, 3)[3:]
                number = bool(rest and re.match(r"[-+.]?\d|\{", rest[0]))
                named = re.match(r"[A-Za-z]+\d", name) or name.lower() in own
                if not rest or name.lower() in place.refs or letter not in _LETTERS + "X" or not (named or number and letter in "RCLVI"):
                    continue
                nets = [n for n in _nodes(line) if self._is_net(place, n)]
                if len(nets) > 1:
                    place.texts.elements.append(line)
                    taken.append(line)
                elif nets and named and (number or re.search(r"[=(]", rest[0]) or any(line.split()[-1].lower() in lib.defs for lib in (place.lib, self.first.lib))):
                    lost.append(line)
        if taken:
            self.notes.append("KiSpice reads these texts of the schematic as SPICE lines: %s." % "; ".join(taken))
        if lost:
            self.notes.append("KiSpice does not use this text of the schematic, because only one of its nodes is a net with a name: %s. Put a label on the other nets." % "; ".join(lost))

    def _is_net(self, place: Place, name: str) -> bool:
        return name.lower() in place.nets or name.lower() in ("0", "gnd")

    def _check_nodes(self) -> None:
        """Find the nodes of element lines that nothing else uses. KiCad does not keep the names that LTspice gives to nets without a label."""
        for place in self.places:
            lines = place.texts.elements
            for line in lines:
                for node in dict.fromkeys(n for n in _nodes(line) if not self._is_net(place, n)):
                    if re.fullmatch(r"(?i)[np]\d{3,}", node):
                        self.warnings.append("The line %s uses the net %s. LTspice gives such a name to a net without a label, and KiCad does not keep it, so the line is not "
                                             "connected there. Put a label on this net, and use the label in the line." % (line, node))
                    elif line[0].upper() in "BEHV" and node in _nodes(line)[:2]:  # a voltage only to look at
                        continue
                    elif sum(bool(re.search(r"(?i)(?<![\w.])%s(?![\w.])" % re.escape(node), ln)) for ln in lines) == 1:
                        self.warnings.append("The node %s of the line %s is open: the schematic has no net with this name." % (node, line))

    def _name_ranges(self) -> None:
        """Add a note for each line that LTspice runs with more than one value. KiSpice has one value at a time."""
        texts = self.first.texts
        values = Values(texts.params, {}, 27.0)
        for line in texts.steps:
            step = _read_step(line, values)
            if step:
                self.notes.append("KiSpice runs one value at a time. It starts with %s = %s of %s. Sweep this variable for the others." % (step.name, num(step.first), line))
            else:
                self.notes.append("KiSpice does not use %s. Sweep the value in KiSpice." % line)
        if len(texts.temperatures) > 1:
            self.notes.append("KiSpice runs one temperature at a time. It starts with %s of .temp %s. Sweep the temperature for the others." % (texts.temperature, " ".join(texts.temperatures)))
        for line in texts.analyses:
            words = [w.lower() for w in library.split_top(line) if w.lower() not in ("dec", "oct", "lin")]
            if words[0] == ".dc" and "list" in words:
                self.notes.append("KiSpice sweeps from the lowest to the highest value of %s." % line)
            elif words[0] == ".dc" and len(words) > 5:
                self.notes.append("KiSpice sweeps one source at a time, so it uses only the first sweep of %s." % line)

    def _whole(self, line: str) -> str:
        """Return an analysis line with the words that KiCad 10 loses. It keeps four words after .tran, so .tran 0 1 0 1u startup has no startup."""
        words, asc = normalize(line).lower().split(), self.first.asc
        for text in asc.directives if asc and words[0] == ".tran" and len(words) == 5 else []:
            for own in normalize(text).splitlines():
                there = own.split()
                if len(there) > 5 and [w.lower() for w in there[:1] + there[2:5]] == words[:1] + words[2:]:
                    return " ".join([line] + there[5:])
        return line

    def _attributes(self, name: str) -> Dict[str, str]:
        """Return the attributes that LTspice reads from a symbol."""
        path = _symbol_file(name.lower(), self.root, self.ltspice)
        try:
            return dict(library.read_asy(path).attrs) if path else {}
        except (OSError, ValueError):
            return {}

    def _symbol(self, name: str) -> Dict[str, str]:
        """Return the attributes of the symbol of a part, also without its file."""
        base = name.lower().rsplit("/", 1)[-1]
        return self._attributes(name) or ({"Prefix": "A", "SpiceModel": _DEVICES[base]} if base in _DEVICES else {"Prefix": _SYMBOLS[base]} if base in _SYMBOLS else {})

    def line(self, comp: Component, value: str = "") -> Line:
        """Return what LTspice writes for a part. value is the value from the bench, if there is one."""
        fields, params = comp.fields, comp.fields.get("Sim.Params", "").strip()
        placed = self._in_asc(comp)
        if placed and placed.symbol.rsplit("/", 1)[-1].lower() != comp.part.lower():
            placed = None
        attrs = self._symbol(placed.symbol if placed else comp.part)
        if placed:
            attrs.update(placed.attrs)
        elif fields.get("Value2"):
            attrs["Value2"] = fields["Value2"]
        letter = self._letter(comp, attrs)
        attrs = {k: v for k, v in attrs.items() if v.strip() != '""'}  # an empty value
        shown = "Value2" if attrs.get("Value2") and not attrs.get("Value") else "Value"  # KiCad shows the second value of a part without a first one
        text = value or comp.value
        if text.strip() == '""':
            text = attrs.get(shown, "")
        if letter == "A" and _same(text, comp.part) and not attrs.get(shown):
            text = ""
        if not _same(text, attrs.get(shown, "")):
            attrs[shown] = text
        if params and (letter == "X" or not placed and letter not in "RCLVIBTEFGH" and not params.lower().startswith("model=")):
            attrs["SpiceLine"] = params
        if fields.get("Sim.Library"):
            attrs["ModelFile"] = fields["Sim.Library"]
        attrs = {k: normalize(v) for k, v in attrs.items()}
        if letter == "X":
            symbol = library.Symbol("")
            symbol.attrs = attrs
            model, tail, file = library.symbol_call(symbol)
            return Line(letter, tail, model, file)
        return Line(letter, " ".join(filter(None, (attrs.get(k, "").strip() for k in ("SpiceModel", "Value", "Value2", "SpiceLine", "SpiceLine2")))), "",
                    attrs.get("ModelFile", ""))

    def _letter(self, comp: Component, attrs: Dict[str, str]) -> str:
        """Return the letter of the element line."""
        if attrs.get("Prefix"):
            return attrs["Prefix"][0].upper()
        device, kind = comp.fields.get("Sim.Device", "").upper(), comp.fields.get("Sim.Type", "")
        if device in _KICAD:
            return "B" if kind == "=" and device in ("V", "I") else _KICAD[device]
        found = re.match(r'(?i)type="([a-z])', comp.fields.get("Sim.Params", ""))
        return (found.group(1) if found else comp.ref[:1]).upper()

    # ---- pins and models ---------------------------------------------------------------------------------------------------------

    def pins(self, comp: Component) -> List[str]:
        """Return the pins in the order of LTspice. The importer uses this order as the pin number."""
        return sorted(comp.pins, key=lambda n: (int(n) if n.isdigit() else 0, n))

    def count(self, comp: Component) -> int:
        """Return how many parallel parts a symbol stands for."""
        found = _MANY.search(self.place(comp).name(comp.ref) or comp.ref)
        return abs(int(found.group(2)) - int(found.group(1))) + 1 if found else 1

    def is_loose(self, pin: Pin) -> bool:
        """Return True for a pin without a connection, or on the ground."""
        return pin.net is None or pin.net.startswith("unconnected-(") or pin.net == self.design.ground

    def folders(self) -> List[Path]:
        lib = self.ltspice.folder
        return [self.root.parent, self.root.parent / "lib", self.root.parent / library.MODEL_FOLDER] + ([lib / "sub", lib / "cmp", lib] if lib else [])

    def collect(self, place: Place, name: str, file: str = "", more: Optional[library.Definition] = None) -> library.Extract:
        """Return a definition and all that it needs. LTspice looks in the texts of the sheet and of the first sheet, in the files that they name, and in the model file of the symbol."""
        pool = [place.lib] + ([self.first.lib] if place is not self.first else [])
        if file:
            pool.append(library.LibFile(str(self.root)))
            pool[-1].includes = [file]
        if more is not None:
            pool.insert(0, library.LibFile(""))
            pool[0].defs[more.name.lower()] = more
        got = library.extract(name, pool, self.folders())
        if any(n.lower() in _DEFAULTS.defs for n in got.missing):
            got = library.extract(name, pool + [_DEFAULTS], self.folders())
        if set(got.missing) <= {target for lib in pool for target in lib.includes}:  # a file is missing, but nothing from it
            got.missing = []
        self._files.update(map(Path, got.files))
        return got

    def files(self) -> List[Path]:
        """Return the .asc files of the project, and the files of the models that were used until now. A missing file counts too, because it can come later."""
        folder = self.root.parent
        return sorted(self._files | {folder / (p.page.file.stem + ".asc") for p in self.places} | {p for p in folder.glob("*.asc") if not p.name.startswith("._")})

    def at(self, known: Dict[str, float], temperature: float) -> "Setting":
        """Return the schematic with the variables of a bench."""
        return Setting(self, known, temperature)


class Setting:
    """An imported schematic with the values of one bench."""

    def __init__(self, owner: Imported, known: Dict[str, float], temperature: float) -> None:
        self.owner = owner
        self.steps: List[Step] = []
        self.warnings = list(owner.warnings)
        texts = owner.first.texts
        plain = Values(texts.params, known, temperature)
        first: Dict[str, float] = {}
        for line in texts.steps:
            step = _read_step(line, plain)
            if step is None:
                continue
            self.steps.append(step)
            if step.name.lower() not in {k.lower() for k in known}:
                first[step.name] = step.first
        self.values = Values(texts.params, dict(first, **known), temperature) if first else plain
        self.sheets: List[_SheetSetting] = []
        for place in owner.places:  # a sheet comes after the sheet above it
            values, given = self.values, {}
            if place.above:
                for name, text in place.given:
                    x = self.sheets[place.above.number].values.number(text)
                    if x is None:
                        self.warnings.append("KiSpice does not use %s=%s of the sheet %s, because it is not a number." % (name, text, place.page.name))
                    else:
                        given[name] = x
                values = Values(place.texts.params, given, temperature, self.values)
            self.sheets.append(_SheetSetting(owner, place, values))

    def model(self, comp: Component, override: Dict[str, Any]) -> Optional[Model]:
        """Return the model of an imported part, and None for another part."""
        return self.sheets[self.owner.place(comp).number].model(comp, override) if comp.ref in self.owner.parts else None

    def write(self, w: Writer) -> None:
        """Write the couplings, the start values and the element lines of the schematic."""
        w.lines += self.owner.first.texts.options
        for sheet in self.sheets:
            sheet.write(w)

    # ---- first bench -------------------------------------------------------------------------------------------------------------

    def analysis(self) -> Optional[Dict[str, Any]]:
        """Return the analysis of the schematic for a bench."""
        most = self.values.number(self.owner.first.texts.max_step)
        for line in self.owner.first.texts.analyses:
            found = self._read_analysis(line)
            if found:
                if found["type"] == "tran" and most and not found["max_step"]:
                    found["max_step"] = most
                return found
        return None

    def _read_analysis(self, line: str) -> Optional[Dict[str, Any]]:
        words = library.split_top(line)
        kind, flags = words[0].lower(), {w.lower() for w in words[1:]}
        n = [x for x in (self.values.number(w) for w in words[1:]) if x is not None]
        if kind == ".op":
            return {"type": "op"}
        if kind == ".tran" and n:
            stop, start = n[0] if len(n) == 1 else n[1], n[2] if len(n) > 2 else 0.0
            # LTspice does not use the first of two numbers for its time steps, KiSpice does.
            return {"type": "tran", "step": None, "stop": stop, "start": start, "max_step": n[3] if len(n) > 3 and n[3] > 0 else None,
                    "uic": "uic" in flags, "startup": "startup" in flags}
        if kind == ".ac" and len(n) > 1:
            low, high = (n[1], n[2]) if len(n) > 2 and "list" not in flags else (min(n), max(n))
            points = n[0] if "list" not in flags else 20.0
            if "oct" in flags:
                points *= math.log2(10)
            elif "lin" in flags and 0 < low < high:
                points /= math.log10(high / low)
            if not 0 < low < high:
                return None
            return {"type": "ac", "points": int(min(max(math.ceil(points - 1e-9), 1), 1000)), "start": low, "stop": high, "source": ""}
        if kind == ".dc" and len(words) > 3:
            words = [w for w in words if w.lower() not in ("dec", "oct", "lin", "list")]
            source = self.owner.refs.get(words[1].lower(), words[1])
            n = [x for x in map(self.values.number, words[2:] if "list" in flags else words[2:5]) if x is not None]
            n = [min(n), max(n)] if n and "list" in flags else n
            if len(n) > 1 and n[0] != n[1]:
                step = abs(n[2]) if len(n) > 2 and not flags & {"dec", "oct"} else 0
                return {"type": "dc", "source": "temp" if source.lower() == "temp" else source, "start": n[0], "stop": n[1], "step": step or abs(n[1] - n[0]) / 200}
        return None

    def variables(self) -> List[Dict[str, Any]]:
        """Return a variable of the bench for each .param line with a number, and for each .step line."""
        out: Dict[str, Dict[str, Any]] = {}
        names = {k.lower(): k for ln in self.owner.first.texts.params for k, _ in library.parse_fields(ln)[1]}  # as the schematic writes them
        for key, x in self.values.own.items():
            low, high, log = _range(x)
            out[key] = {"name": names.get(key, key), "value": x, "low": low, "high": high, "log": log}
        for step in self.steps:
            key = step.name.lower()
            out[key] = {"name": names.get(key, step.name), "value": step.first, "low": step.low, "high": step.high, "log": step.low > 0 and step.high > 20 * step.low}
        return [v for k, v in out.items() if k not in self.owner.refs][:40]

    def temperature(self) -> Optional[float]:
        return self.values.number(self.owner.first.texts.temperature)

class _SheetSetting:
    """The parts and the texts of one sheet with the values of one bench."""

    def __init__(self, owner: Imported, place: Place, values: Values) -> None:
        self.owner, self.place, self.values = owner, place, values

    def model(self, comp: Component, override: Dict[str, Any]) -> Model:
        count, bus = self.owner.count(comp), [p for p in comp.pins.values() if p.net and _BUS.match(p.net)]
        if bus or count > _MOST:
            why = "Pin %s is on the bus %s. KiSpice cannot connect a part to a bus." % (bus[0].number, bus[0].net) if bus else "KiSpice simulates up to %d parallel parts." % _MOST
            return open_model(comp, why, "kicad", True, "LTspice part")
        m = self._model(comp, override)
        if count > 1 and m.write is not None:
            m.count, m.title = count, "%s, %d in parallel" % (m.title, count)
            if m.element not in _WHAT and m.kind != "short":
                _repeat(m)
        return m

    def _model(self, comp: Component, override: Dict[str, Any]) -> Model:
        """Return the model of one part."""
        if not comp.pins:
            placed = self.owner._in_asc(comp)
            return open_model(comp, "This part has no pins, because KiCad did not find its symbol file%s at the import. Put this file beside the .asc file, "
                              "and import the schematic again." % (" %s.asy" % placed.symbol.rsplit("/", 1)[-1] if placed else " (.asy)"), "kicad", True, "LTspice part")
        line = self.owner.line(comp, str(override.get("value") or ""))
        if comp.part.lower() == "jumper" and len(comp.pins) == 2:
            return discrete.short(comp, "Jumper", [tuple(self.owner.pins(comp))])  # type: ignore[list-item]
        try:
            found = self._passive(comp, line) if line.letter in ("R", "C", "L") else self._source(comp, line) if line.letter in ("V", "I") else None
            if found is None:
                found = self._subcircuit(comp, line) if line.letter == "X" else self._general(comp, line)
        except (Unsupported, ValueError, OSError, RecursionError) as exc:
            found = open_model(comp, "KiSpice cannot read this part: %s" % exc, "kicad", True, "LTspice part")
        if found.write is None and line.letter in ("X", "D", "Q", "M", "J"):
            other = generic(comp, override)
            if other.write is not None and other.origin == "generic":
                other.notes.insert(0, "KiSpice uses its own model, because the model of LTspice does not run: %s" % found.issue)
                return other
        if _MILLI.search(" ".join((line.tail, comp.value))):
            found.notes.append("LTspice reads M as milli, so 1M is 0.001. A million is 1Meg.")
        return found

    def _passive(self, comp: Component, line: Line) -> Optional[Model]:
        """Return a resistor, capacitor or inductor with numbers. None: it needs a subcircuit."""
        letter, pins = line.letter, self.owner.pins(comp)
        words, pairs = library.parse_fields(line.tail)
        keys = {k.lower(): v for k, v in pairs}
        text = words[0] if words else keys.pop(letter.lower(), "")
        extra = _EXTRA[letter]
        if len(pins) != 2 or any(k not in extra and k not in _LIMITS and k not in _LABELS for k in keys) or any(w.lower() not in _LABELS for w in words[1:]):
            return None
        what, unit, tolerance = _WHAT[letter]
        if not text or text.lower() == letter.lower() and letter.lower() not in self.values.numbers:
            return open_model(comp, "The part has no value. Enter the value.", letter, True, what)
        value = self.values.number(text)
        others = {k: self.values.number(v) for k, v in keys.items() if k in extra}
        if value is None or None in others.values():
            return None
        m = Model(comp.ref, letter, "ideal", "%s %s" % (what, text), two_pin=True, pins=(pins[0], pins[1]), element=letter)
        m.params[letter] = Param(value, unit, *_range(value), what)
        if letter == "C":
            m.params["ESR"] = Param(0.0, "ohm", 0.0, 1.0, False, "Series resistance")
        elif letter == "L":  # LTspice adds this resistance to an inductor that has no other value for it and no coupling
            m.params["DCR"] = Param(0.0 if comp.ref.lower() in self.owner.coupled else 1e-3, "ohm", 0.0, 1.0, False, "Winding resistance")
        for key, number_ in others.items():
            name, unit, label = extra[key]
            assert number_ is not None
            m.params[name] = Param(number_, unit, *(_range(number_) if number_ else (0.0, 1.0, False)), label)
        m.capacitor = letter == "C" and "Rpar" not in m.params and "Cpar" not in m.params
        m.limits["tolerance"] = tolerance
        for key, text in keys.items():
            limit = self.values.number(text) if key in _LIMITS else None
            if limit:
                m.limits[_LIMITS[key][0]] = limit * _LIMITS[key][1]

        def write(w: Writer, mm: Model) -> None:
            def value(name: str) -> float:
                """One element stands for all parallel parts."""
                x = mm.p(name) if name in mm.params else 0.0
                return x * mm.count if name in ("C", "Cpar") else x / mm.count

            a, b = w.node(pins[0]), w.node(pins[1])
            inner = a
            for name, kind in (("ESR", "R"), ("ESL", "L"), ("DCR", "R")):
                if value(name):
                    w.add(kind, name.lower(), "%s %s %s" % (inner, w.local(name.lower()), num(value(name))))
                    inner = w.local(name.lower())
            w.add(letter, "", "%s %s %s" % (inner, b, num(value(letter) or (1e-4 if letter == "R" else 0.0))))
            for name, kind in (("Rpar", "R"), ("Cpar", "C")):
                if value(name):
                    w.add(kind, name.lower(), "%s %s %s" % (a, b, num(value(name))))

        m.write = write
        return m

    def _source(self, comp: Component, line: Line) -> Optional[Model]:
        """Return a voltage or current source with numbers. None: it needs a subcircuit."""
        letter, pins = line.letter, self.owner.pins(comp)
        words, keys = source_fields(line.tail)
        if len(pins) != 2 or any(k not in ("ac", "dc", "tripdv", "tripdt") + (("rser", "cpar") if letter == "V" else ()) for k in keys):
            return None
        try:
            parts = read_source(words, keys)
        except Unsupported:
            return None
        shape, unit = WAVES.get(parts.shape, ""), "V" if letter == "V" else "A"
        what = "Voltage source" if letter == "V" else "Current source"
        if not line.tail or parts.level.upper() == letter and letter.lower() not in self.values.numbers:
            return open_model(comp, "The source has no value. Enter the value.", "kicad", True, what)
        given = [self.values.number(a) for a in parts.args]
        level = self.values.number(parts.level) if parts.level else None
        small = [self.values.number(a) for a in parts.small or []]
        extra = {k: self.values.number(keys[k]) for k in ("rser", "cpar") if k in keys}
        if None in given or None in small or None in extra.values() or parts.level and level is None or shape in ("AM", "SFFM"):
            return None
        args = [a for a in given if a is not None]
        if shape == "SIN" and len(args) > 6 and args[6]:  # a sine that stops
            return None
        if shape == "PULSE" and len(args) < 4:
            return open_model(comp, "PULSE() needs four numbers or more.", "kicad", True, what)
        m = Model(comp.ref, "kicad", "kicad", "%s %s" % (what, " ".join(line.tail.split()))[:80], two_pin=True, pins=(pins[0], pins[1]), element=letter)
        if level is not None or not args:
            m.params[letter] = Param(level or 0.0, unit, *_range(level or 0.0), "DC value")
        shown = []
        for (name, own, label), x in zip(_ARGS.get(shape, ()), args):
            shown.append(letter + name if name[0].islower() else name)
            m.params[shown[-1]] = Param(x, own or (unit if name[0].islower() else ""), *((-180.0, 180.0, False) if own == "deg" else _range(x)), label)
        if parts.small is not None:
            m.params["AC"] = Param(small[0] if small else 1.0, unit, *_range(small[0] if small else 1.0), "AC amplitude")  # type: ignore[arg-type]
        if len(small) > 1:
            m.params["ACphase"] = Param(small[1] or 0.0, "deg", -180.0, 180.0, False, "AC phase")
        for key, name, own, label in (("rser", "Rser", "ohm", "Series resistance"), ("cpar", "Cpar", "F", "Parallel capacitance")):
            if extra.get(key):
                m.params[name] = Param(extra[key] or 0.0, own, *_range(extra[key] or 0.0), label)
        if letter == "V":
            m.outputs = m.pins
            m.stiff = () if extra.get("rser") else m.pins

        def write(w: Writer, mm: Model) -> None:
            value = lambda name: mm.params[name].value if name in mm.params else 0.0  # noqa: E731
            a, b = w.node(pins[0]), w.node(pins[1])
            inner = a
            if value("Rser"):
                inner = w.local("rser")
                w.add("R", "rser", "%s %s %s" % (a, inner, num(value("Rser"))))
            if value("Cpar"):
                w.add("C", "cpar", "%s %s %s" % (a, b, num(value("Cpar"))))
            numbers = [value(n) for n in shown] + args[len(shown):]
            wave = _wave(shape, numbers)
            base = value(letter) if letter in mm.params else first_level(shape, [constant(n) for n in numbers], lambda n: n[1])[1]
            if not wave and w.startup:
                wave = " " + rise(num(base))
            ac = " AC %s %s" % (num(value("AC")), num(value("ACphase"))) if "AC" in mm.params else ""
            w.add(letter, "", "%s %s DC %s%s%s" % (inner, b, num(base), ac, wave))

        m.write = write
        return m

    def _general(self, comp: Component, line: Line) -> Model:
        """Return a part as a subcircuit with its line. The translator changes the line there as it does in a model of LTspice."""
        letter, pins = line.letter, self.owner.pins(comp)
        if letter not in _LETTERS:
            return open_model(comp, "KiSpice has no model for the LTspice symbol %s." % comp.part, "kicad", True, "LTspice part")
        own = "p"
        while re.search(r"(?i)(?<![\w.])%s\d" % own, line.tail):  # the line reads a net with the name P1
            own += "_"
        if letter == "A":  # these parts always have eight nodes. LTspice writes 0 for an open pin.
            places = {int(n): n for n in pins if n.isdigit() and not self.owner.is_loose(comp.pins[n])}
            nodes = ["%s%d" % (own, i) if i in places else "0" for i in range(1, 9)]
            pins = [places[i] for i in range(1, 9) if i in places]
        else:
            nodes = ["%s%d" % (own, i + 1) for i in range(len(pins))]
        names = [n for n in nodes if n != "0"]
        if letter == "M" and len(nodes) == 3:
            nodes.append(nodes[2])  # the bulk of a symbol with three pins is on the source
        text = "%s1 %s %s" % (letter, " ".join(nodes), line.tail)
        found, nets, sources = self._compile(re.sub(r"\W+", "_", "%s_%s" % (letter, line.tail))[:24].strip("_"), names, [text], line.file)
        m = Model(comp.ref, "kicad", "kicad", "LTspice part %s" % " ".join(line.tail.split())[:70], notes=list(found.notes),
                  two_pin=len(pins) == 2 and len(comp.pins) == 2, leaks=letter == "X", pins=tuple(pins))
        if found.problem:
            m.issue = found.problem
            return m
        if letter in "VEH" or letter == "B" and re.match(r"(?i)\s*v\s*=", line.tail):
            m.stiff = tuple(pins[:2])

        def write(w: Writer, mm: Model) -> None:
            _call(w, found, [w.node(p) for p in pins], nets, sources)

        m.write = write
        return m

    def _subcircuit(self, comp: Component, line: Line) -> Model:
        """Return the model of a part with a subcircuit."""
        got, why = self._definition(comp, line)
        if why:
            return open_model(comp, "The model %s %s." % (line.model or comp.value or comp.part, why), "ltspice", True, "LTspice model")
        main = got.defs[-1]
        if main.kind != "subckt":
            return open_model(comp, "The model %s is not a subcircuit." % main.name, "ltspice", True, "LTspice model")
        places = {int(n): n for n in comp.pins if n.isdigit()}
        orders = [i for i in sorted(places) if i <= len(main.pins)]
        params = []
        for key, text in library.parse_fields(line.tail)[1]:
            x = self.values.number(text)
            params.append("%s=%s" % (key, text if x is None else fmt(x)))
        known = library.LibFile("")
        known.defs = {d.name.lower(): d for d in got.defs}
        whole = shell(Part(main.name, [library.Pin(comp.pins[places[i]].name, i, 0, 0, "") for i in orders], " ".join(params)), main, known)
        got.defs.append(whole)
        found = self._translate(got, Found(main.name, "X", [comp.pins[places[i]].name for i in orders], Block("", "", []), dict(whole.params)))
        return connect(comp, found, [[places[i] for i in orders]], "ltspice")

    def _definition(self, comp: Component, line: Line) -> Tuple[library.Extract, str]:
        """Return the definition of a subcircuit, or why there is none."""
        owner, name = self.owner, line.model or comp.part

        def has(got: library.Extract) -> bool:
            return bool(got.defs) and got.defs[-1].name.lower() == name.lower()

        got = owner.collect(self.place, name, line.file)
        if has(got):
            return got, ""
        index = owner.ltspice.index()
        entry, symbol = (index.get(name), index.get(comp.part)) if index else (None, None)
        if entry is not None and entry.status == "text":
            got = owner.collect(self.place, entry.model, entry.file)
            return got, "" if got.defs else "was not found"
        if symbol is not None and symbol.status == "text":  # the file of a symbol can have more than one model, for example AD8040 beside AD8030
            got = owner.collect(self.place, name, symbol.file)
            if has(got):
                return got, ""
        reason = {"encrypted": "is encrypted by its owner. Only LTspice can run it", "binary": "is a compiled LTspice file. Only LTspice can run it"}
        found = entry or symbol
        return got, reason.get(found.status if found else "", "was not found. Put its model file into the folder of the project")

    # ---- text ------------------------------------------------------------------------------------------------------------------

    def _translate(self, got: library.Extract, found: Found) -> Found:
        """Translate definitions with the parameters of the schematic. The result is kept, because the bench changes often."""
        params = self.values.lines(ln for d in got.defs for ln in d.lines)
        key = (tuple(id(d) for d in got.defs[:-1]), tuple(got.defs[-1].lines), tuple(params), tuple(got.missing))
        if key not in self.owner.cache:
            found.path = str(self.owner.root)
            finish(got, found, params)
            lines = found.block.lines
            for i in range(len(lines) - 1, 0, -1):  # a number of the schematic is in the text already
                name = re.match(r"(?i)\.param\s+(\w+)\s*=", lines[i])
                if name and name.group(1).lower() in self.values.numbers and not any(re.search(r"(?i)(?<![\w.])%s(?![\w.])" % re.escape(name.group(1)), ln) for ln in lines[:i] + lines[i + 1:]):
                    del lines[i]
            found.block.key = "imported\n" + "\n".join(lines)
            self.owner.cache[key] = (got, found)  # got keeps its definitions alive, so their ids stay different
        return self.owner.cache[key][1]

    def _compile(self, name: str, pins: List[str], lines: List[str], file: str = "") -> Tuple[Found, List[str], List[str]]:
        """Return a subcircuit with these lines, the nets that join its pins, and the voltage sources whose currents it reads."""
        owner, place = self.owner, self.place
        nets: Dict[str, str] = {}
        sources: Dict[str, str] = {}
        faults: List[str] = []

        def use_net(text: str) -> None:
            low = text.lower()
            if low in ("0", "gnd") or low in pins or low in nets:
                return
            net = place.nets.get(low) or (owner.first.nets.get(low) if low.startswith("$g_") else None)
            if net is None:
                faults.append("It reads the voltage of the net %s, and %s has no net with this name. Put a label on the net." % (text, "its sheet" if place.above else "the schematic"))
            elif net != owner.design.ground:
                nets[low] = net

        def use_source(text: str, terminal: str = "") -> None:
            ref = place.refs.get(text.lower())
            if text.lower() in sources:
                return
            if ref is None or terminal or text[:1].upper() != "V":
                faults.append("It reads the current of %s. KiSpice can do that only for a voltage source." % text)
            else:
                sources[text.lower()] = ref

        for line in lines:
            tail = line.split(None, 3)[3] if len(line.split(None, 3)) > 3 else ""
            poly = _POLY.search(line) if line[0] in "EFGHefgh" else None
            if poly:
                count, words = int(poly.group(1)), poly.group(2).split()
                for word in words[:count * (1 if line[0] in "FHfh" else 2)]:
                    (use_source if line[0] in "FHfh" else use_net)(word.strip("(),"))
            elif line[0] in "FHWfhw" and tail and "=" not in tail.split()[0]:
                use_source(tail.split()[0])
            for m in _VOLTS.finditer(line):
                for word in filter(None, m.groups()):
                    use_net(word)
            for m in _AMPS.finditer(line):
                use_source(m.group(2), m.group(1))
        ends = pins + list(nets) + ["amps_" + s for s in sources]
        inner = [ln for s in sources for ln in ("G_%s 0 at_%s amps_%s 0 1" % (s, s, s), "%s at_%s 0 0" % (s, s))]
        while name.lower() in place.lib.defs or name.lower() in owner.first.lib.defs:
            name += "_part"
        whole = library.Definition(name, "subckt", "", "", 0, ends, {}, [".subckt %s %s" % (name, " ".join(ends))] + lines + inner + [".ends " + name])
        found = self._translate(owner.collect(place, name, file, whole), Found(name, "X", ends, Block("", "", [])))
        if faults:
            found = Found(name, "X", ends, found.block, notes=found.notes, problem=faults[0])
        return found, list(nets.values()), list(sources.values())

    def write(self, w: Writer) -> None:
        """Write the couplings, the start values and the element lines of the sheet."""
        texts, nets, mark = self.place.texts, self.place.nets, str(self.place.number or "")
        for k, line in enumerate(texts.couplings):
            words = library.split_top(line)
            coils, factor = [w.element(self.place.refs.get(c.lower(), ""), "L") for c in words[1:-1]], self.values.number(words[-1])
            if factor is None or "" in coils or len(coils) < 2:
                why = "its value is not a number" if factor is None else "one of its inductors is not in the circuit as a plain inductor"
                w.warnings.append("KiSpice does not use the coupling %s: %s." % (line, why))
                continue
            for i, first in enumerate(coils):
                for j in range(i + 1, len(coils)):
                    w.add("K", "_".join(filter(None, (mark, "%d_%d_%d" % (k, i, j)))), "%s %s %s" % (first, coils[j], num(factor)))
        chosen: Dict[str, str] = {}  # one line for each net. As in LTspice, the last .ic wins, and .ic wins over .nodeset.
        for line in sorted(texts.starts, key=lambda ln: ln.lower().startswith(".ic")):
            word = line.split(None, 1)[0]
            for name, text in _START.findall(line):
                if name.lower() in nets:
                    chosen[nets[name.lower()]] = "%s V(%s)=%s" % (word, name, text)
                else:
                    w.warnings.append("KiSpice does not use %s V(%s): the schematic has no net with this name." % (word, name))
            if _START.sub("", line.split(None, 1)[-1]).strip():
                w.warnings.append("KiSpice uses only the voltages of %s." % line)
        starts = [line for net, line in chosen.items() if net != self.owner.design.ground]
        if starts or texts.elements:
            words = [x for ln in texts.elements for x in ln.split()[1:]] + [n for ln in starts for n, _ in _START.findall(ln)]
            used = {x.lower(): nets[x.lower()] for x in words if x.lower() in nets}
            used = {k: n for k, n in used.items() if n != self.owner.design.ground}
            found, more, sources = self._compile("texts", list(used), texts.elements + starts)
            if found.problem:
                w.warnings.append("KiSpice does not use the element lines of the schematic. %s" % found.problem)
            else:
                _call(w, found, [w.net(n) for n in used.values()], more, sources, mark)


def _call(w: Writer, found: Found, nodes: List[str], nets: Sequence[str], sources: Sequence[str], mark: str = "") -> None:
    """Write the line that uses a subcircuit from _compile(). A source of the volts of a current goes in front of it. mark makes the names different."""
    name = w.use(found.block)
    nodes = nodes + [w.net(n) for n in nets]
    for i, ref in enumerate(sources):
        name_ = "amps" + "_".join(filter(None, (mark, str(i))))
        node, source = w.local(name_), w.element(ref, "V")
        if source:
            w.add("H", name_, "%s 0 %s 1" % (node, source))
        else:
            w.add("R", name_, "%s 0 1" % node)
            w.warnings.append("%s reads the current of %s, but this source is not in the circuit." % (w.ref or "A text", ref))
        nodes.append(node)
    w.add("X", mark, "%s %s" % (" ".join(nodes), name))


def _repeat(m: Model) -> None:
    """Write the lines of a model once for each parallel part."""
    one = m.write
    assert one is not None

    def write(w: Writer, mm: Model) -> None:
        tag = w.tag
        for i in range(mm.count):
            w.tag = "%s_%d" % (tag, i + 1)
            one(w, mm)
        w.tag = tag

    m.write, m.element, m.capacitor = write, "", False


def _wave(shape: str, args: List[float]) -> str:
    """Return the time function of a source with the waveform of LTspice."""
    if shape == "PULSE":
        period = args[6] if len(args) > 6 else 0.0
        rise, fall, on = pulse_times(args[3], args[4] if len(args) > 4 else 0.0, args[5] if len(args) > 5 else None, period)
        args = args[:2] + [max(args[2], 0.0), rise, fall] + ([] if on is None else [on]) + ([period] + [n for n in args[7:8] if n > 0] if period > 0 else [])
    elif shape == "SIN":
        if len(args) < 3 or not args[2]:  # LTspice gives a constant, ngspice takes 1/stop time
            return ""
        args = args[:6]
    return " %s(%s)" % (shape, " ".join(map(num, args))) if shape else ""


def _read_step(line: str, values: Values) -> Optional[Step]:
    found = re.match(r"(?i)\.step\s+(?:(?:oct|dec|lin)\s+)?param\s+(\w+)\s*=?\s+(list\s+)?(.+)$", line)
    if found is None:
        return None
    n = [values.number(w) for w in library.split_top(found.group(3), " \t,")]
    n = n if found.group(2) else n[:2]
    good = [x for x in n if x is not None]
    return Step(found.group(1), good[0], min(good), max(good)) if good and len(good) == len(n) else None
