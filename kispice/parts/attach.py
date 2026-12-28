"""Connect model files to parts: find the text, translate it, and match the pins."""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from ..kicad import cache_dir, fingerprint
from ..kicad.design import Component, letters_of
from ..kicad.spicefile import KicadNetlist
from ..ltspice import library
from ..ltspice.translate import ANALYSES, LOGIC_SUPPLY, NOTES, needs_device, number, param_name, safe_name, translate
from ..safety import Refused, first_fault, full_paths, normalize, refuse_network, safe_lines
from . import chip, ibis, ics, touchstone
from .model import Block, Model, Param, Writer, norm, num, open_model

# The endings of the SPICE files that KiSpice reads. S-parameters and IBIS files have endings of their own.
SPICE_ENDINGS = (".lib", ".sub", ".mod", ".cir", ".mdl", ".spice", ".spi", ".sp", ".ckt", ".inc", ".txt", ".bjt", ".mos", ".jft", ".dio")
MODEL_ENDINGS = SPICE_ENDINGS + tuple(".s%dp" % n for n in range(1, touchstone.MOST_PORTS + 1)) + (".ts", ".ibs", ".ibis")

_LETTER = {"d": "D", "npn": "Q", "pnp": "Q", "lpnp": "Q", "nmos": "M", "pmos": "M", "vdmos": "M", "njf": "J", "pjf": "J", "sw": "S", "csw": "W"}
_MODEL_PINS = {"D": ["A", "K"], "Q": ["C", "B", "E"], "M": ["D", "G", "S"], "J": ["D", "G", "S"]}

# Names with the same meaning. The first group that holds the name of the model pin and the name of the KiCad pin joins them.
_SAME = [
    {"+", "IN+", "+IN", "INP", "IN_P", "NONINV", "NON-INV", "VIN+", "INPLUS", "PLUS", "P", "VP_IN", "INPOS", "+INA", "INA+"},
    {"-", "IN-", "-IN", "INN", "IN_N", "INM", "IN_M", "INV", "VIN-", "INMINUS", "MINUS", "N", "VN_IN", "INNEG", "-INA", "INA-"},
    {"V+", "VCC", "VDD", "VS+", "+VS", "VS", "VCC+", "VPOS", "VPLUS", "AVDD", "VP", "+V", "VPWR", "99"},
    {"V-", "VEE", "VSS", "VS-", "-VS", "VCC-", "VNEG", "VMINUS", "VN", "-V", "GND", "50"},
    {"OUT", "VOUT", "O", "OUTPUT", "VO", "OUTA", "Q", "OUT1"},
    {"GND", "0", "GROUND", "VSS", "COM", "COMMON", "V-", "AGND", "PGND", "EP", "PAD", "GND/EP", "EXPOSED"},
    {"IN", "VIN", "VI", "INPUT", "VCC", "PVIN", "VS"},
    {"ADJ", "FB", "VFB", "SET", "ADJUST", "SENSE"},
    {"EN", "SHDN", "ENABLE", "ON/OFF", "CE", "RUN", "EN/UVLO", "SD"},
    {"SW", "LX", "PH", "SWITCH"}, {"BOOST", "BST", "BOOT", "CB"}, {"VC", "COMP", "ITH"}, {"RT", "ROSC", "RT/CLK"}, {"SS", "TR/SS", "SS/TR", "TRACK"}, {"PG", "PGOOD", "POK", "PWRGD"},
    {"A", "ANODE", "1A"}, {"K", "C", "CATHODE", "KA"}, {"C", "COLLECTOR", "COL"}, {"B", "BASE"}, {"E", "EMITTER"},
    {"D", "DRAIN"}, {"G", "GATE"}, {"S", "SOURCE"}, {"REF", "VREF", "R"},
]
_BOYLE = ("IN+", "IN-", "V+", "V-", "OUT")
_CONDUCTS = {"C": False, "R": True, "L": True, "FB": True}  # by the letters of the reference: does the part conduct DC
_GROUNDS = {"GND", "0", "GROUND", "COM", "COMMON", "AGND", "PGND", "RFGND", "RF_GND", "EP", "PAD", "GND/EP", "SHIELD", "SH", "E", "EMITTER", "S", "SOURCE"}
_PORTS = [{"IN", "RFIN", "RF_IN", "RF-IN", "INPUT", "B", "BASE", "G", "GATE"}, {"OUT", "RFOUT", "RF_OUT", "RF-OUT", "OUTPUT", "C", "COLLECTOR", "D", "DRAIN"}]
_BRACES = re.compile(r"\{([^{}]+)\}")
_TITLES = {"ltspice": "LTspice model", "file": "File model", "spice": "SPICE text"}


@dataclass
class Found:
    """The text of a model with the pins in SPICE order."""

    name: str
    letter: str
    pins: List[str]
    block: Block
    params: Dict[str, str] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)
    problem: str = ""
    path: str = ""
    files: List[Path] = field(default_factory=list)  # the text comes from them. A missing file counts too, because it can come later
    whole: bool = True  # False when a file or a model is missing
    order_is_guess: bool = False
    idle: List[str] = field(default_factory=list)  # the parameters of .model lines that have no effect
    tuned: Optional[Callable[[Dict[str, float]], Block]] = None  # returns a .model line with other values. A subcircuit gets them from its element line
    ground: str = ""  # the pin of the model that is on the ground of the circuit when it has no pin of the part
    labels: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # the unit and the label of a parameter
    both_ways: bool = False  # two pins that can change places, as those of a resistor
    made: Optional[chip.Made] = None  # the chip of an IBIS file


class Part(NamedTuple):
    """What a symbol of LTspice adds to a model: a name, pins, and values for the parameters of the model."""

    name: str
    pins: List[library.Pin]
    params: str


LTSPICE_NOT_FOUND = "LTspice was not found on this computer. Set KISPICE_LTSPICE to its lib folder or LTspiceLib.db."
LTSPICE_SET_HINT = "Set KISPICE_LTSPICE to its lib folder or LTspiceLib.db."
LTSPICE_RETRY = 5.0  # seconds before KiSpice reads a database again that it could not read


class LtspiceLibrary:
    """The model library of the LTspice installation of the user."""

    def __init__(self) -> None:
        self._index: Optional[library.LtIndex] = None
        self._lock = threading.RLock()
        self._folders: Optional[List[Path]] = None
        self._symbols: Optional[Dict[str, Path]] = None
        self._trouble = ""  # why the database cannot be read now, for example because LTspice writes it
        self._retry_at = 0.0

    @property
    def path(self) -> Optional[Path]:
        """Return the LTspice lib folder or database path without unpacking. It never waits for an unpack in another thread."""
        folders = self._folders  # no lock: an unpack holds it for many seconds
        if folders and folders[0].is_dir():
            return folders[0]
        return library.find_ltspice_path()

    @property
    def folder(self) -> Optional[Path]:
        with self._lock:
            if self._folders is not None and self._folders and not self._folders[0].is_dir():
                self._folders = None
                self._index = None
                self._symbols = None
            if self._folders is None and time.monotonic() >= self._retry_at:
                found = library.find_ltspice()
                info = library.database_info()
                self._trouble = info.reason if info is not None and not found else ""
                if self._trouble:
                    self._retry_at = time.monotonic() + LTSPICE_RETRY  # the reason can go away, so the empty answer is not the last one
                else:
                    self._folders = found
            return self._folders[0] if self._folders else None

    def missing(self) -> str:
        """Return why there is no library."""
        return "KiSpice cannot read the LTspice library. %s" % self._trouble if self._trouble else LTSPICE_NOT_FOUND

    def index(self) -> Optional[library.LtIndex]:
        """Return the index. The first call builds it and can take some seconds."""
        with self._lock:
            folder = self.folder
            if self._index is None and folder is not None:
                self._index = library.LtIndex(folder, cache_dir() / "ltspice-index.json")
            return self._index

    def symbol(self, name: str) -> Optional[Path]:
        """Return the file of a symbol. name is in lower case, and it can have folders before it."""
        with self._lock:
            folder = self.folder
            if self._symbols is None:
                table: Dict[str, Path] = {}
                for path in sorted((folder / "sym").rglob("*.asy")) if folder else []:
                    if path.name.startswith("._"):
                        continue
                    key = path.relative_to(folder / "sym").as_posix().lower()[:-4]  # type: ignore[operator]
                    table[key] = path
                    table.setdefault(key.rsplit("/", 1)[-1], path)
                if folder is None:
                    return None
                self._symbols = table
            return self._symbols.get(name) or self._symbols.get(name.rsplit("/", 1)[-1])

    def search(self, query: str, limit: int = 50) -> List[Any]:
        found = self.index()
        return found.search(query, limit) if found else []

    def find(self, name: str) -> Found:
        """Read and translate the model of one part. Raise LookupError when that is not possible."""
        with self._lock:
            index = self.index()
            folder = self.folder
            if index is None or folder is None:
                raise LookupError(self.missing())
            entry = index.get(name)
            if entry is None:
                raise LookupError("The LTspice library has no model %r." % name)
            return self._read(entry, folder)

    def problem(self, entry: library.Entry) -> str:
        """Return why KiSpice cannot use a part that the search found, or an empty text."""
        with self._lock:
            try:
                folder = self.folder
                return self._read(entry, folder).problem if folder else ""
            except LookupError as exc:
                return str(exc)

    @staticmethod
    def _read(entry: library.Entry, folder: Path) -> Found:
        if entry.status == "missing":
            raise LookupError("The LTspice library has a symbol for %s, but not its model %s." % (entry.name, entry.model))
        if entry.status == "encrypted":
            raise LookupError("The model %s is encrypted by its owner. Only LTspice can run it. KiSpice does not decrypt it." % entry.name)
        if entry.status == "binary":
            raise LookupError("The model %s is a compiled LTspice file. Only LTspice can run it." % entry.name)
        symbol = library.read_asy(entry.symbol) if entry.symbol else None
        part = Part(entry.name, symbol.pins, entry.params) if symbol else None
        found = read_model(Path(entry.file), entry.model, [folder / "sub", folder / "cmp", folder], part)
        own = re.split(r"[\\/]", library.symbol_call(symbol)[2])[-1] if symbol else ""
        if own and own.lower() != Path(entry.file).name.lower():
            found = replace(found, notes=found.notes + ["LTspice uses the file %s for this part. KiSpice cannot read it and uses %s." % (own, Path(entry.file).name)])
        return found


_known: Dict[Tuple[str, ...], Tuple[Found, str]] = {}  # the models that were read, and the state of their files


def _keep(key: Tuple[str, ...], read: Callable[[], Found]) -> Found:
    """Return a model. Read it only when it is new, or when one of its files changed."""
    old = _known.get(key)
    if old and old[1] == fingerprint(old[0].files):
        return old[0]
    found = read()
    if found.whole:
        if len(_known) > 999:  # each change of a chip makes a new model
            _known.clear()
        _known[key] = found, fingerprint(found.files)
    return found


def _is_legacy_non_ascii(lib: library.LibFile, name: str) -> bool:
    return lib.encoding in ("cp1252", "latin-1") and not name.isascii()


def _legacy_encoding_error(path: Path) -> LookupError:
    return LookupError("Cannot determine the encoding of model names in %s. Convert to UTF-8 and retry." % path.name)


def list_models(path: Path, comp: Optional[Component] = None) -> List[Dict[str, Any]]:
    """Return the names, kinds and pins of the models in a file. best marks the chips of an IBIS file whose pins fit a part, and they are first."""
    if touchstone.is_touchstone(path):
        return touchstone.choices(path)
    if ibis.is_ibis(path):
        file = ibis.read(path)
        best = set(chip.fitting(file, comp)) if comp is not None else set()
        rows = [{"name": c.name, "kind": "chip", "mtype": "", "pins": [p.signal for p in c.pins.values()], "best": c.name in best} for c in file.chips.values()]
        return sorted(rows, key=lambda row: not row["best"])
    lib = library.load(path)
    if lib.status in ("encrypted", "binary"):
        raise LookupError("This model file is %s and KiSpice cannot use it." % lib.status)
    if lib.status != "text":
        raise LookupError("This model file is missing.")
    if not lib.defs:
        raise LookupError("This file holds no SPICE model (.model or .subckt).")
    usable = [d for d in lib.defs.values() if not _is_legacy_non_ascii(lib, d.name)]
    if not usable:
        raise _legacy_encoding_error(path)
    return [{"name": d.name, "kind": d.kind, "mtype": d.mtype, "pins": d.pins} for d in usable]


def read_model(path: Path, name: str, folders: Sequence[Path] = (), part: Optional[Part] = None, comp: Optional[Component] = None, ref: str = "") -> Found:
    """Read one model with everything it needs, and translate it to ngspice. A part gives it the pins and the parameters of a symbol.

    comp is the part of the schematic. Without one, ref can give the letters of a reference. A file with S-parameters needs them: the number of pins
    tells how to use the file when name does not, and the letters tell if the part conducts DC.
    """
    if ibis.is_ibis(path):
        raise LookupError("KiSpice does not make a symbol from the IBIS file %s. Choose the file as the model of a part that has the pins of the chip." % path.name)
    if touchstone.is_touchstone(path):
        pins, conducts = len(comp.pins) if comp else 0, _CONDUCTS.get(letters_of(comp.ref if comp else ref))
        return _keep((str(path), name.lower(), "pins", str(pins), str(conducts)), lambda: _network(path, name.lower(), pins, conducts))
    key = (str(path), name.lower(), part.name.lower() if part else "") + tuple(map(str, folders))

    def read() -> Found:
        lib = library.load(path)
        if lib.status != "text":
            raise LookupError("The model file %s is %s." % (path.name, lib.status))
        names = [name] if name else outer_models(lib)
        if not names:
            raise LookupError("The file %s holds no model." % path.name)
        if len(names) != 1:
            raise LookupError("The file %s holds %d models. Choose one of them." % (path.name, len(names)))
        if _is_legacy_non_ascii(lib, names[0]):
            raise _legacy_encoding_error(path)
        if names[0].lower() not in lib.defs:
            raise LookupError("The file %s has no model %r." % (path.name, name))
        return _take(lib, names[0], path, folders, part, "|".join(key), lambda: library.read_text(path)[0])

    return _keep(key, read)


def _network(path: Path, name: str, pins: int, conducts: Optional[bool]) -> Found:
    """Make a model from S-parameters."""
    ways = [str(row["name"]) for row in touchstone.choices(path)] if name else []
    if name and name not in ways:
        raise LookupError("The file %s cannot be used as %r. Use it as: %s." % (path.name, name, ", ".join(ways)))
    made = touchstone.build(path, name, pins, cache_dir() / "fits", conducts)
    main = made.lines[0].split()[1]
    return Found(path.stem, "X", made.pins, Block("%s|%s" % (path, made.how), main, made.lines), dict(made.params), ["S-parameters as %s." % touchstone.WAYS[made.how]] + made.notes, made.problem,
                 str(path), [path], ground="GND" if made.how == "ports" else "", labels={"RDC": ("ohm", "DC resistance")}, both_ways=made.how != "ports")


def outer_models(lib: library.LibFile) -> List[str]:
    """Return the names of the subcircuits that no other subcircuit of the text uses. A text without a subcircuit gives the names of its .model lines."""
    subs = [d for d in lib.defs.values() if d.kind == "subckt"]
    inner = {n.lower() for d in subs for line in d.lines[1:] if line[0] != "." for n in library.references(line)[1]}
    return [d.name for d in subs if d.name.lower() not in inner] if subs else [d.name for d in lib.defs.values()]


def _take(lib: library.LibFile, name: str, path: Path, folders: Sequence[Path], part: Optional[Part], key: str, text: Callable[[], str]) -> Found:
    """Translate one model of a text. path is the place of the text, and text() returns it with its comments."""
    main = lib.defs[name.lower()]
    letter = "X" if main.kind == "subckt" else _LETTER.get(main.mtype.lower(), "")
    pins = list(main.pins) if letter == "X" else list(_MODEL_PINS.get(letter, []))
    notes = []
    files, title, source = [lib], main.name, main
    if letter == "D" and needs_device(main.params):
        while title.lower() in lib.defs:
            title += "_part"
        letter, lines = "X", [".subckt %s A K" % title, "D1 A K %s" % main.name, ".ends " + title]
        files.insert(0, library.LibFile(""))
        title, main = main.name, library.Definition(title, "subckt", "", "", 0, pins, {}, lines)
        files[0].defs[main.name.lower()] = main
    if part and letter == "X":
        drawn = {p.spice_order: p.name for p in part.pins if p.spice_order <= len(pins)}
        if part.name.lower() != main.name.lower() or part.params or len(drawn) < len(pins):
            notes.append("LTspice uses the model %s%s for this part." % (main.name, " with %s" % part.params if part.params else ""))
            main = shell(part, main, lib)
            files.insert(0, library.LibFile(""))
            files[0].defs[main.name.lower()] = main
        pins = [drawn[i] for i in sorted(drawn)]
    got = library.extract(main.name, files, [path.parent] + list(folders))
    found = finish(got, Found(part.name if part else title, letter, pins, Block(key, "", []), dict((main if source.kind == "subckt" else source).params), notes,
                              path=str(path), files=[Path(p) for p in got.files], whole=not got.missing),
                   own=any(Path(f).name == library.MODEL_FOLDER for f in folders))
    if source.kind == "model":
        found.params = {k: v for k, v in found.params.items() if k not in NOTES and k not in found.idle}
        found.tuned = lambda values: _tuned(got, source, found, values)
    if letter == "X" and not part and all(p.isdigit() for p in pins):
        named = _pin_comment(text(), main.line, len(pins))
        found.order_is_guess = named is None
        if named:
            found.pins = named
        elif len(pins) == 5:
            found.pins = list(_BOYLE)
    if not letter and not got.missing:
        found.problem = "KiSpice cannot use a model of the type %s." % main.mtype
    return found


def read_own_text(comp: Component, text: str, folder: Path, folders: Sequence[Path] = ()) -> Tuple[Found, List[str]]:
    """Translate the SPICE text that the user wrote for a part. Return the model, and the pins of the part when the text names them.

    The text holds lines in which {1} or {VCC} is a pin of the part. Or it holds one model, as a file does: then the list of the pins is empty.
    """
    lines = [line for _, line in library.logical_lines(normalize(text))]
    known = {word for word in (line.split(None, 1)[0].lower() for line in lines) if word[0] == "."} - ANALYSES  # translate() names the others
    lines, dropped = safe_lines("\n".join(lines), known | {".lib", ".inc", ".include"})
    numbers = {norm(p.name): p.number for p in reversed(list(comp.pins.values()))}
    numbers.update((n.upper(), n) for n in comp.pins)
    values = {n.lower() for line in lines if line.lower().startswith(".param") for n in re.findall(r"([A-Za-z_]\w*)\s*=", line)}
    nodes: Dict[str, str] = {}
    strange: List[str] = []

    def node(match: "re.Match[str]") -> str:
        key = match.group(1).strip()
        pin = numbers.get(norm(key))
        if key.strip("+-").lower() in values or pin is None:
            if key.strip("+-").lower() not in values and re.fullmatch(r"[+-]?[A-Za-z_]\w*[+-]?", key):
                strange.append(key)
            return match.group()
        return nodes.setdefault(pin, "pin_" + re.sub(r"\W", lambda m: "_%d_" % ord(m.group()), pin))

    depth, elements = 0, 0
    for i, line in enumerate(lines):
        word = line.split(None, 1)[0].lower()
        depth += (word == ".subckt") - (word == ".ends")
        if depth == 0 and (word[0] != "." or word in (".ic", ".nodeset")):
            elements += word[0] != "."
            lines[i] = _BRACES.sub(node, line)
    if elements and strange:
        raise LookupError("The part has no pin %s." % ", ".join(sorted(set(strange))))
    pin = min(comp.pins, key=lambda n: (len(n), n), default="1")
    if elements and not nodes:
        raise LookupError("No line of the text is on a pin of the part. Write {%s} for the pin %s." % (pin, pin))
    if elements:
        lines = [".subckt own_text " + " ".join(nodes.values())] + lines + [".ends"]
    path = folder / "text"
    key = (str(path), "\n".join(lines), text)

    def read() -> Found:
        lib = library.parse_text(key[1], str(path))
        names = outer_models(lib)
        if not names:
            raise LookupError("The text has no model, and no line of a circuit such as R1 {%s} 0 1k." % pin)
        if len(names) != 1:
            raise LookupError("The text has the models %s. Write a line that uses one of them, for example X1 {%s} 0 %s." % (", ".join(names[:4]), pin, names[0]))
        return _take(lib, names[0], path, folders, None, "|".join(key), lambda: text)

    found = _keep(key, read)
    return replace(found, notes=["Removed: %s" % d for d in dropped] + found.notes, files=[f for f in found.files if f != path]), list(nodes)


def _tuned(got: library.Extract, source: library.Definition, found: Found, values: Dict[str, float]) -> Block:
    """Return the text of a model with other values for some parameters of its .model line."""
    name, mtype, params, flags, base = library.parse_model(source.lines[0])
    params.update((k, num(v)) for k, v in values.items())
    line = ".model %s %s%s(%s)" % (name, "ako:%s " % base if base else "", mtype, " ".join(flags + ["%s=%s" % pair for pair in params.items()]))
    new = library.Extract()
    new.globals, new.missing, new.absent = got.globals, got.missing, got.absent
    new.defs = [library.Definition(name, "model", mtype, source.path, source.line, [], params, [line]) if d.kind == "model" and d.name == name else d for d in got.defs]
    return finish(new, replace(found, notes=[], block=Block("%s|%s" % (found.block.key, sorted(values.items())), "", []))).block


def finish(got: library.Extract, found: Found, params: Sequence[str] = (), own: bool = True) -> Found:
    """Translate the definitions of a model for ngspice, and put them into found. The last definition is the model. params holds .param and .func lines.

    own is False when the search for files does not include the model folder of the project.
    """
    main = got.defs[-1]
    done = translate(got.defs, list(params) + got.globals)
    lines = [full_paths(ln, Path(found.path).parent) for ln in done.lines]
    known = safe_name(main.name)
    found.block = Block(found.block.key, known, _nest(lines, known))
    found.notes.extend(got.notes)
    if found.letter == "X" and done.digital:
        head = found.block.lines[0]
        if not any(re.search(r"\b%s=" % LOGIC_SUPPLY, ln) for ln in found.block.lines if ln.startswith((head, ".param"))):
            found.block.lines[0] = head + "%s %s=5" % ("" if " params: " in head else " params:", LOGIC_SUPPLY)
            found.params[LOGIC_SUPPLY] = "5"
        found.notes.append("Digital outputs are 0 V or %s, and digital inputs switch at half of it. Set this parameter to the supply voltage." % LOGIC_SUPPLY)
    lost = sorted({word for c in done.changes if c.rule == "model parameter" for word in c.before.rsplit(": ", 1)[-1].split()})
    found.idle = lost
    if lost:
        found.notes.append("These model parameters have no effect in ngspice: %s." % ", ".join(lost[:12]))
    changes = sorted({
        "%s: %s" % (c.rule, c.before) if c.rule == "ignored option" and c.before else c.rule
        for c in done.changes if c.level == "approx" and c.rule != "model parameter"
    })
    if changes:
        found.notes.append("Approximate translation: %s." % ", ".join(changes[:6]))
    if got.missing:
        found.problem = "The model needs %s, which KiSpice cannot find." % ", ".join((got.absent or got.missing)[:4])
        if got.absent:
            if own:
                found.problem += " Put the file%s in %s/ or click Add a file." % ("s"[:len(got.absent) > 1], library.MODEL_FOLDER)
        elif all(re.fullmatch(r"[^\s()]+", name) for name in got.missing):  # the others give their own reason
            found.problem += " Add its .subckt or .model lines, or a line .include with the name of its file."
    elif done.unsupported:
        reasons = sorted({"%s: %s" % (c.before[:40].strip(), c.after or c.rule) for c in done.unsupported})
        found.problem = "KiSpice cannot translate %d line%s. %s" % (len(done.unsupported), "s"[:len(done.unsupported) > 1], "; ".join(reasons[:3]))
    elif first_fault(lines):
        found.problem = "KiSpice does not use this model: %s." % first_fault(lines)
    return found


def shell(part: Part, model: library.Definition, lib: library.LibFile) -> library.Definition:
    """Return a subcircuit that uses the model as LTspice does for the symbol: with its parameters, and with open nodes for the pins that it does not have."""
    name = re.sub(r"[^\w.+-]", "_", part.name)
    while name.lower() in lib.defs:
        name += "_part"
    values = {k.lower(): (k, v) for k, v in model.params.items() if number(v) is not None}
    values.update((k.lower(), (k, v)) for k, v in library.parse_fields(part.params)[1])
    orders = {p.spice_order for p in part.pins}
    pins = [n for i, n in enumerate(model.pins, 1) if i in orders]
    head = ".subckt %s %s" % (name, " ".join(pins)) + (" params: " + " ".join("%s=%s" % kv for kv in values.values()) if values else "")
    call = "X1 %s %s" % (" ".join(model.pins), model.name) + "".join(" %s={%s}" % (k, k) for k, _ in values.values())
    leaks = ["R%d %s 0 1T" % (i, n) for i, n in enumerate(model.pins, 1) if i not in orders]
    return library.Definition(name, "subckt", "", "", 0, pins, dict(values.values()), [head, call] + leaks + [".ends " + name])


def _pin_comment(text: str, line: int, count: int) -> Optional[List[str]]:
    """Read pin names from the comment of a vendor file: 'PINOUT ORDER +IN -IN +V -V OUT', or the 'connections:' table of Boyle models."""
    near = text.splitlines()[max(0, line - 25): line + 15]
    for raw in near:
        m = re.search(r"(?:pin\s*out\s*order|node\s*assignments?|pin\s*order|pins?)\s*[:=]?\s+(.+)$", raw.lstrip("*").strip(), re.I)
        if m:
            words = m.group(1).replace(",", " ").split()
            if len(words) == count and not all(w.isdigit() for w in words):
                return [w.upper() for w in words]
    for i, raw in enumerate(near):
        if re.search(r"connections\s*:", raw, re.I):
            out = []
            for row in near[i:i + count + 2]:
                low = row.lower()
                for words, name in ((("non-inverting", "noninverting"), "IN+"), (("inverting",), "IN-"), (("positive", "vcc", "vdd"), "V+"), (("negative", "vee", "vss", "ground"), "V-"), (("output",), "OUT")):
                    if any(w in low for w in words) and name not in out:
                        out.append(name)
                        break
            if len(out) == count:
                return out
    return None


def _nest(lines: Sequence[str], name: str) -> List[str]:
    """Move all helper definitions into the main definition, so two model files can use the same helper names."""
    blocks: List[List[str]] = []
    depth = 0
    for line in lines:
        low = line.lower()
        if depth == 0:
            blocks.append([])
        blocks[-1].append(line)
        if low.startswith(".subckt"):
            depth += 1
        elif low.startswith(".ends"):
            depth -= 1
    main = [b for b in blocks if b and re.match(r"\.(subckt|model)\s+%s(\s|\(|$)" % re.escape(name), b[0], re.I)]
    if len(main) != 1 or not main[0][0].lower().startswith(".subckt"):
        return [ln for b in blocks for ln in b]
    rest = [ln for b in blocks if b is not main[0] for ln in b]
    return [main[0][0]] + rest + main[0][1:]


# ---- pins ------------------------------------------------------------------------------------------------------------------------

def _score(model_pin: str, pin_name: str) -> int:
    a, b = norm(model_pin), norm(pin_name)
    if not a or not b:
        return 0
    if a == b:
        return 3
    for group in _SAME:
        if a in group and b in group:
            return 2
    plain = re.sub(r"[^A-Z0-9]", "", a), re.sub(r"[^A-Z0-9]", "", b)
    return 1 if plain[0] and plain[0] == plain[1] else 0


def _assign(pins: Sequence[str], comp: Component, numbers: Iterable[str]) -> List[str]:
    """Give each model pin the best KiCad pin. Each KiCad pin is used once."""
    free = [comp.pins[n] for n in numbers if n in comp.pins and comp.pins[n].type != "no_connect"]
    out = [""] * len(pins)
    pairs = sorted(((_score(m, p.name), p.net is not None, -i, -j) for i, m in enumerate(pins) for j, p in enumerate(free)), reverse=True)
    taken = set()
    for score, _, i, j in pairs:
        if score > 0 and not out[-i] and -j not in taken:
            out[-i] = free[-j].number
            taken.add(-j)
    return out


def guess_pins(comp: Component, pins: Sequence[str]) -> List[List[str]]:
    """Return the KiCad pins of each instance of the model, in the pin order of the model."""
    amps = ics.amplifiers(comp)
    roles = [_role(p) for p in pins]
    if amps and all(roles.count(r) == 1 for r in "+-O"):
        vp, vn = ics.supply_pins(comp)
        supply = {r: p.number if p else "" for r, p in (("V+", vp), ("V-", vn)) if roles.count(r) == 1}
        rest = [i for i, r in enumerate(roles) if r not in ("+", "-", "O") and r not in supply]  # an enable pin, or two pins such as VDD and AVDD
        used = {n for amp in amps for n in amp} | set(supply.values())
        units = [numbers for _, numbers in comp.units if any(plus in numbers for plus, _, _ in amps)]
        rows = []
        for plus, minus, out in amps:
            names = dict(supply, **{"+": plus, "-": minus, "O": out})
            row = [names.get(r, "") for r in roles]
            other = {n for numbers in units if plus not in numbers for n in numbers}
            for i, number in zip(rest, _assign([pins[i] for i in rest], comp, [n for n in comp.pins if n not in used and n not in other])):
                row[i] = number
            rows.append(row)
        return rows
    if len(comp.pins) == 2 and len(pins) == 2:
        both = _assign(pins, comp, comp.pins)
        return [both if all(both) else sorted(comp.pins, key=lambda n: (len(n), n))]
    if len(comp.units) > 1:
        rows = [_assign(pins, comp, numbers) for _, numbers in comp.units]
        rows = [r for r in rows if all(r)]
        if rows:
            return rows
    row = _assign(pins, comp, comp.pins)
    return [row if any(row) or not all(p in comp.pins for p in pins) else list(pins)]  # the last way: the same numbers


def guess_ports(comp: Component, pins: Sequence[str]) -> Tuple[List[str], bool]:
    """Return the KiCad pin of each port of a network, and of its ground, which is the last pin. The second value is False when no name of a pin helped."""
    free = [p for p in sorted(comp.pins.values(), key=lambda p: (len(p.number), p.number)) if p.type != "no_connect"]
    ports = len(pins) - 1
    named = [next((p.number for p in free if norm(p.name) in names or norm(p.name) in {word + str(i) for word in ("P", "PORT", "RF")}), "") for i, names in enumerate((_PORTS + [set()] * ports)[:ports], 1)]
    ground = [p for p in free if norm(p.name) in _GROUNDS and p.number not in named]
    earth = min(ground, key=lambda p: p.net is None).number if ground else ""
    if all(named):
        return named + [earth], True
    nets: Dict[str, str] = {}
    for p in free:
        if p not in ground:
            nets.setdefault(p.net or p.number, p.number)
    rest = list(nets.values())
    if not earth and len(rest) == ports + 1:
        earth = rest.pop()
    return (rest + [""] * ports)[:ports] + [earth], len(free) == 2 or bool(ground) and len(rest) == ports and ports <= 2


def _role(pin: str) -> str:
    n = norm(pin)
    for group, role in zip(_SAME[:5], ("+", "-", "V+", "V-", "O")):
        if n in group:
            return role
    return ""


def _chip(comp: Component, spec: Dict[str, Any], path: Path, volts: Mapping[str, float]) -> Model:
    """Return the model of a part that uses a chip of an IBIS file."""
    pins = [(p.number, p.name, p.type, p.net) for p in comp.pins.values()]
    own = {net: v for net, v in sorted(volts.items()) if any(p[3] == net for p in pins)}
    key = (str(path), "chip", json.dumps([spec, comp.value, comp.part, pins, own], sort_keys=True))

    def read() -> Found:
        made = chip.build(ibis.read(path), comp, spec, own)
        return Found(made.name, "X", made.pins, Block("|".join(key), made.lines[0].split()[1], made.lines), made.params, made.notes, path=str(path), files=[path], labels=made.labels, made=made)

    found = _keep(key, read)
    made = found.made
    assert made is not None
    m = connect(comp, found, [found.pins], "file") if found.pins else open_model(comp, made.problem, "file", True)
    m.title, m.mapping = "IBIS model %s" % found.name, {"pins": [], "rows": [], "guess": False, "chip": made.table}
    m.issue, m.files = made.problem, [path]
    m.two_pin, m.pins, m.outputs, m.clocks = False, (), tuple(made.outputs), tuple(name for name in m.params if name[:2] == "f_")
    for name, p in m.params.items():
        if name[:2] == "d_":
            p.low, p.high, p.log = 0.01, 0.99, False
    return m


def bind(comp: Component, spec: Dict[str, Any], folder: Path, ltspice: LtspiceLibrary, volts: Optional[Mapping[str, float]] = None) -> Model:
    """Return the model of a part that uses a model file, the LTspice library or SPICE text of the user. volts has the voltages of the nets that the bench supplies."""
    kind, own, files = spec["type"], [], []
    try:
        if kind == "spice":
            place = ltspice.folder
            found, own = read_own_text(comp, str(spec.get("text") or ""), folder, [folder / library.MODEL_FOLDER] + ([place / "sub", place / "cmp", place] if place else []))
        elif kind == "ltspice":
            found = ltspice.find(str(spec.get("name") or comp.value))
        else:
            raw = str(spec.get("path") or "")
            refuse_network(raw)
            path = folder / raw
            files = [path] if path != folder else []
            if ibis.is_ibis(path):
                return _chip(comp, spec, path, volts or {})
            found = read_model(path, str(spec.get("name") or ""), [folder / library.MODEL_FOLDER], comp=comp)
    except (LookupError, OSError, ValueError, ArithmeticError, RecursionError) as exc:
        text = str(exc)
        if isinstance(exc, OSError) and exc.strerror:
            text = "%s: %s" % (spec.get("path") or Path(str(exc.filename or "")).name or kind, exc.strerror)
        m = open_model(comp, text if isinstance(exc, LookupError) else "KiSpice cannot read this model: %s" % text, kind, True, _TITLES[kind])
        m.files = files
        return m
    if own:
        m = connect(comp, found, [own], kind)
        m.title, m.mapping = _TITLES[kind], None  # the text names the pins
        return m
    rows = [[str(p) for p in row] for row in spec.get("pins") or []]
    if not rows and found.ground:
        row, sure = guess_ports(comp, found.pins)
        return connect(comp, replace(found, order_is_guess=not sure), [row], kind, True)
    return connect(comp, found, rows or guess_pins(comp, found.pins), kind, not rows and not (found.both_ways and len(comp.pins) == 2))


def connect(comp: Component, found: Found, rows: List[List[str]], kind: str, guess: bool = False) -> Model:
    """Return the model of a part. Each row holds the pins of the part for one instance of the model, in the pin order of the model."""
    m = Model(comp.ref, kind, "user" if kind == "spice" else kind, "%s %s" % (_TITLES[kind], found.name), notes=list(found.notes), files=list(found.files))
    m.mapping = {"pins": found.pins, "rows": rows, "guess": guess}
    if found.ground:
        m.mapping["ground"] = found.ground
    if found.problem:
        m.issue = found.problem
        return m
    unknown = sorted({p for row in rows for p in row if p and p not in comp.pins})
    if unknown or any(len(row) != len(found.pins) for row in rows):
        m.issue = "The pin table of the model does not fit the part."
        return m
    open_pins = sorted({found.pins[i] for row in rows for i, p in enumerate(row) if not p and found.pins[i] != found.ground})
    if open_pins:
        m.issue = "These pins of the model have no pin of the part: %s. Set them in the pin table." % ", ".join(open_pins)
    elif found.order_is_guess and guess:
        m.issue = "The model has pin numbers without names. Check the pin table."
    for name, text in found.params.items():
        v = number(text)
        if v is None:
            continue
        unit, label = found.labels.get(name, ("", name.upper()))
        m.params[name] = Param(v, unit, v / 10 if v > 0 else None, v * 10 if v > 0 else None, v > 0, label)
    if len(rows) == 1 and len(found.pins) == 2:
        m.two_pin, m.leaks, m.pins = True, found.letter == "X", tuple(rows[0])
    original = {k: p.value for k, p in m.params.items()}

    def write(w: Writer, mm: Model) -> None:
        changed = {k: p.value for k, p in mm.params.items() if p.value != original[k]}
        name = w.use(found.tuned(changed) if changed and found.tuned else found.block)
        extra = "" if found.tuned else "".join(" %s=%s" % (param_name(k), num(v)) for k, v in changed.items())
        for i, row in enumerate(rows):
            nodes = [w.node(p) if p else "0" if found.pins[j] == found.ground else w.local("open%d_%d" % (i, j)) for j, p in enumerate(row)]
            if found.letter == "M" and not _is_vdmos(found.block):
                nodes.append(nodes[2])
            w.add(found.letter, "" if len(rows) == 1 else str(i + 1), "%s %s%s" % (" ".join(nodes), name, extra))

    m.write = write
    return m


def _is_vdmos(block: Block) -> bool:
    return any(re.match(r"\.model\s+\S+\s+vdmos", ln, re.I) for ln in block.lines)


# ---- models of the schematic -----------------------------------------------------------------------------------------------------

def schematic_models(netlist: KicadNetlist, folder: Path) -> Tuple[List[str], Dict[str, str]]:
    """Return the text of the models that the schematic uses, and why KiSpice does not use the models of some parts. Add the model files to netlist.files.

    The text is for ngspice already, so it is not translated. Statements that do not define a circuit are removed.
    """
    own = library.parse_text("\n".join(netlist.models))
    files = [own]
    for p in netlist.includes:
        try:
            refuse_network(p)
        except Refused as exc:
            netlist.dropped.append(".include %s (%s)" % (p, str(exc).rstrip(".")))
            continue
        path = folder / Path(p).expanduser()
        netlist.files.append(path)
        try:
            files.append(library.load(path))
        except ValueError as exc:
            netlist.dropped.append(".include %s (%s)" % (p, str(exc).rstrip(".")))
    lines: List[str] = []
    for f in files:
        lines += safe_lines("\n".join(f.globals))[0]
    faults: Dict[str, str] = {}

    def take(d: library.Definition) -> str:
        """Add a model once, or return why KiSpice does not use it."""
        key = d.name.lower()
        if key not in faults:
            text = [full_paths(ln, folder) for ln in safe_lines("\n".join(d.lines))[0]]
            faults[key] = first_fault(text)
            if not faults[key]:
                lines.extend(text)
        return faults[key]

    missing: Dict[str, str] = {}
    told = set()
    for ref, part in netlist.parts.items():
        kind, names = library.references("%s %s %s" % (part.element, " ".join("n%d" % i for i in range(len(part.pins))), part.tail))
        if part.element[:1].upper() == "A":
            kind, names = "model", part.tail.split()[-1:]
        if kind not in ("subckt", "model") or not names:
            continue
        name = next((n for n in names if any(n.lower() in f.defs for f in files)), "")
        got = library.extract(name, files, []) if name else None
        netlist.files += [Path(f) for f in got.files] if got else []
        if got is None or got.missing:
            missing[ref] = "the schematic uses the model %s, and its text was not found." % ", ".join(got.missing if got else names[:1])
            continue
        reason = next(filter(None, map(take, got.defs)), "")
        if reason:
            missing[ref] = "KiSpice does not use the model %s of the schematic: %s." % (name, reason)
            told.add(name.lower())
        elif kind == "model" and len(got.defs) == 1 and re.fullmatch(r"\.model\s+\S+\s+d(?:\s*\(\s*\))?", " ".join(got.defs[0].lines).strip(), re.I):
            part.bare_diode = True
    for key, d in own.defs.items():  # a text of the schematic can use them
        if take(d) and key not in told:
            netlist.dropped.append("%s (%s)" % (d.lines[0][:80], take(d)))
    return lines, missing
