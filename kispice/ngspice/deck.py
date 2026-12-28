"""Write the ngspice deck of a design with its bench, and keep the map from nets and pins to ngspice vectors."""

from __future__ import annotations

import csv
import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .. import bench as benchmod
from ..expr import ExprError, number
from ..kicad.design import Component, Design
from ..kicad.spicefile import KicadNetlist, spice_net_name
from ..ltspice.translate import number as spice_number
from ..parts.ics import TIMER_ASTABLE_HINT, timer_astable_nets
from ..parts.model import Block, Model, Writer, num, rise, sink, smooth_positive
from ..safety import check_deck, check_file, full_paths, join_lines, normalize, refuse_network
from ..values import net_voltage, with_unit
from .warm import Heat, Warmer

# ngspice accepts a solution when the last step changed no voltage by more than reltol. With 1e-3 that is too early for some op-amp models: of 384
# LTspice parts, 5 then had a wrong operating point, by up to 11 V. With 1e-4 it was 2, and no part got worse.
OPTIONS = {
    "fast": "reltol=1e-4 abstol=1e-10 vntol=1e-5",
    "normal": "reltol=1e-4 abstol=1e-11 vntol=1e-6",
    "precise": "reltol=1e-4 abstol=1e-12 vntol=1e-7",
}

# These options replace those of OPTIONS in a transient. The time steps follow the product of reltol and trtol. With the 7e-3 of ngspice itself the
# trapezoidal method rings after an edge, and a resonance grows that has to decay. A current tolerance far below 1 nA stops ngspice at small time
# steps, because the rounding error of a capacitor current is larger.
TRAN_OPTIONS = {
    "fast": "reltol=3e-4 abstol=1e-9 trtol=30 itl4=40",
    "normal": "abstol=1e-9 trtol=10 itl4=40",
    "precise": "abstol=1e-9 vntol=1e-6 trtol=1 itl4=40",
}

# This option comes in addition in all other analyses. ngspice chooses the order of its equations at the first step and keeps it. At that step, the
# methods for the operating point put up to 10 mS on each net. With the normal pivrel=1e-3 such a net can then come first. At the end it has only the
# 1 Tohm below, and its voltage is wrong without any error.
POINT_OPTIONS = "pivrel=0.01"

# Ohm and farad (in a transient) from each net to ground. A net without a DC path then has a voltage, and a net without any capacitance cannot jump:
# ngspice stops there with "timestep too small". The options rshunt and cshunt would do the same, but they also act on the nodes inside a model.
# There 0.1 pF makes the models of many op-amps and regulators wrong or stops them. LTspice adds nothing, and 0.1 pF already changes some of its
# examples. An imported schematic gets less for this reason. For the others that is too little: circuits with fast switches take twice the time or stop.
LEAK, STRAY, STRAY_IMPORTED = "1e12", "1e-13", "1e-15"
_AC = re.compile(r"[VI]\S*\s.*\sAC[\s=]+(?![\s=]|0(\.0*)?(\s|$))", re.IGNORECASE)  # a source with an AC signal
# The name and the nodes of a source, then the text up to its AC magnitude. A bare AC means 1, and a net can have the name "ac".
_AC_TERM = re.compile(r"([VI]\S*\s+\S+\s+\S+(?:\s.*?)??\sAC)(?:(?:\s*=\s*|\s+)(?:\{[^{}]*\}|'[^']*'|[-+.\d][^\s(){}]*))?(?=[\s)]|$)", re.IGNORECASE)
_VI_LINE = re.compile(r"[VI]\S*\s", re.IGNORECASE)
_SWITCH = re.compile(r"\.model\s+(\S+)\s+c?sw\b(.*)", re.IGNORECASE)
_SETTING = re.compile(r"(\w+)\s*=\s*(\{[^{}]*\}|'[^']*'|[^\s,(){}]+)")
_CLOCK = re.compile(r"(V\S*_beat\d+ \S+ 0) PULSE\(0 1 \S+ \S+ \S+ \S+ (\S+?)(?: (\S+))?\)")  # it only gives time points, see random() and source() of the translator
_SINE = re.compile(r"[VI]\S*\s.*?\sSIN\s*\(\s*\S+\s+\S+\s+([^\s(){}]+)", re.IGNORECASE)
_EXP = re.compile(r"[VI]\S*\s.*?\sEXP\s*\(([^(){}]*)\)", re.IGNORECASE)
PERIODS = 20000  # the most periods of a source that get their own time points: 16 or more in each period
CLOCKS = 5000  # the periods of a clock in a chip from which there is a warning. Each one takes 100 time steps or more

# A lossless line takes a time step for each of its delays, see lossless() of the translator. LTspice has this limit for element T, but not for its
# function delay(). A run that is much longer than the delay does not show it: four RC filters then have the same mean delay without the limit.
_DELAY = re.compile(r"\.model (\S+)_(line|late) ltra\(g=0 r=0 l=(\S+) c=(\S+) len=1 ")
DELAYS, MANY_DELAYS = 100000, 200000  # the delays in one run from which delay() gets the filters, and from which there is a warning for a line


# The elements of an imported schematic that the user wrote with a formula or a value. The other model text can come from a library of LTspice.
_OWN = re.compile(r"[ABEFGHT](?![a-z0-9])", re.IGNORECASE)

MAX_FREQUENCIES = 50000  # points of one AC or noise sweep


class DeckError(ValueError):
    """The bench or the design does not give a circuit."""


def _count_points(low: float, high: float, points: int) -> None:
    """Refuse a frequency sweep that would run for minutes and fill the memory."""
    if points * math.log10(high / low) > MAX_FREQUENCIES:
        raise DeckError("This sweep has more than %d frequencies. Use fewer points per decade or a smaller band." % MAX_FREQUENCIES)


def options_line(*groups: str) -> str:
    """Return the statement for groups of options. A value of a later group counts: ngspice takes the first one when an option stands twice in a line."""
    values: Dict[str, str] = {}
    for word in " ".join(groups).split():
        values[word.split("=")[0].lower()] = word
    return ".options " + " ".join(values.values())


def fixed_switches(lines: Iterable[str]) -> List[str]:
    """Return the lines for an AC analysis: a B source with the same law takes the place of each switch.

    ngspice reads the state of a switch for this analysis from the last step of a transient. Without a transient every switch is open there, also a
    switch that is closed at the operating point.
    """
    lines = join_lines("\n".join(lines))
    laws: Dict[Tuple[Tuple[int, ...], str], Dict[str, str]] = {}
    scopes: List[Tuple[int, ...]] = []
    scope: Tuple[int, ...] = ()
    for i, line in enumerate(lines):
        word = line.split(None, 1)[0].lower()
        if word == ".subckt":
            scope += (i,)
        scopes.append(scope)
        if word == ".ends":
            scope = scope[:-1]
        found = _SWITCH.match(line)
        if found:
            laws[scope, found.group(1).lower()] = {k.lower(): v for k, v in _SETTING.findall(found.group(2))}

    def fixed(line: str, scope: Tuple[int, ...]) -> str:
        words = line.split()
        at = {"s": 5, "w": 4}.get(line[0].lower(), len(words))
        names = [(scope[:n], w.lower()) for w in words[at:at + 1] for n in range(len(scope), -1, -1)]
        law = next((laws[name] for name in names if name in laws), None)
        if law is None:
            return line
        control = "V(%s,%s)" % (words[3], words[4]) if at == 5 else "I(%s)" % words[3]
        level, width = law.get("vt", law.get("it", "0")), law.get("vh", law.get("ih", "0"))
        # Between its two levels a switch has the state of its start: open, or closed with the word ON.
        level = ("(%s)-abs(%s)" if "on" in map(str.lower, words[at + 1:]) else "(%s)+(%s)") % (level, width)
        text = "B_%s %s %s I=V(%s,%s)*((%s>%s)?(1/(%s)):(1/(%s)))" % (words[0], words[1], words[2], words[1], words[2], control, level, law.get("ron", "1"), law.get("roff", "1e12"))
        return re.sub(r"'([^']*)'", r"{\1}", text)

    return [fixed(line, scope) for line, scope in zip(lines, scopes)]


@dataclass
class Deck:
    """A circuit for ngspice."""

    title: str = ""
    lines: List[str] = field(default_factory=list)
    commands: List[str] = field(default_factory=list)
    nodes: Dict[str, str] = field(default_factory=dict)
    loose: Dict[str, str] = field(default_factory=dict)
    currents: Dict[str, Tuple[str, float]] = field(default_factory=dict)
    supplies: Dict[str, Tuple[str, str, str]] = field(default_factory=dict)
    loads: List[str] = field(default_factory=list)  # the names in supplies that are loads of the bench
    generators: List[str] = field(default_factory=list)  # the names in supplies that are signal generators
    instruments: Dict[str, Tuple[str, str, float, float]] = field(default_factory=dict)  # the two nets, ohms and farads
    first: Dict[str, str] = field(default_factory=dict)
    meters: Dict[str, Tuple[str, str]] = field(default_factory=dict)  # for a pin or a bench device: the two nodes of the 0 V source that measures its current
    tags: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    acts: Dict[str, str] = field(default_factory=dict)  # for a part with its own temperature: "", or why the temperature does not act on it
    left_out: List[str] = field(default_factory=list)  # bench devices that are not in the circuit
    sweep: str = ""
    loop_node: str = ""
    external: Dict[str, Tuple[str, str, str]] = field(default_factory=dict)  # deck name -> (model name, file name, sha256)
    external_lines: List[str] = field(default_factory=list)  # normalized top-level lines from external model files
    part_lines: Dict[str, List[str]] = field(default_factory=dict)  # emitted lines for each part (without current meters)
    sense: Optional[Set[str]] = None  # the pins and parts whose currents are measured. None: all

    def text(self) -> str:
        """Return a deck that ngspice can run alone. It holds only lines that KiSpice gives to ngspice, so a user can run it without risk."""
        body = ["* " + " ".join(self.title.split())] + check_deck(self.to_worker())[1:-1]
        return "\n".join(body + ["." + c for c in self.commands if c.split()[0] in ("op", "tran", "ac", "dc")] + [".end", ""])

    def to_worker(self, small_signal: bool = False) -> List[str]:
        """Return the lines for ngspice. small_signal: an AC analysis follows on a deck for another analysis."""
        return ["* " + self.title] + (fixed_switches(self.lines) if small_signal else self.lines) + [".end"]

    def blame(self, messages: Iterable[str]) -> List[str]:
        """Return the parts that the messages of ngspice name, in the order of the messages."""
        by_tag = {tag: ref for ref, tag in self.tags.items()}
        nets = {node: net for net, node in self.nodes.items() if node != "0"}
        out: List[str] = []
        for text in messages:
            for word in re.findall(r"[a-z0-9_.:#]+", text.lower()):
                for piece in re.split(r"[.:#]", word):
                    if piece in nets:
                        continue
                    tail = re.sub(r"^(?:[a-z]_)+", "", piece)
                    while tail and tail not in by_tag:
                        tail = tail.rpartition("_")[0]
                    if tail and piece != tail and by_tag[tail] not in out:
                        out.append(by_tag[tail])
        return out


def make_tag(ref: str, used: Set[str]) -> str:
    """Return a unique name of a part for SPICE element names."""
    base = re.sub(r"[^a-z0-9]+", "_", ref.lower()).strip("_") or "part"
    tag, n = base, 2
    while tag in used:
        tag, n = "%s_%d" % (base, n), n + 1
    used.add(tag)
    return tag


def _read_number(value: Any, known: Dict[str, float], what: str) -> float:
    try:
        return number(value, known)
    except ExprError as exc:
        raise DeckError("%s: %s" % (what, exc)) from exc


_TIME_UNITS = {"s": 1.0, "ms": 1e-3, "us": 1e-6, "\u00b5s": 1e-6, "\u03bcs": 1e-6, "ns": 1e-9}
_VOLT_UNITS = {"V": 1.0, "mV": 1e-3, "uV": 1e-6, "\u00b5V": 1e-6, "\u03bcV": 1e-6, "kV": 1e3}
_TIME_UNIT_RE = re.compile(r"[\(\[]\s*(s|ms|us|[\u00b5\u03bc]s|ns)\s*[\)\]]")
_VOLT_UNIT_RE = re.compile(r"[\(\[]\s*(V|mV|uV|[\u00b5\u03bc]V|kV)\s*[\)\]]")


def _header_scales(line: str, delim: str) -> Tuple[float, float]:
    """Return (time_scale, value_scale) from a CSV header line."""
    if not line:
        return 1.0, 1.0
    cells = next(csv.reader([line], delimiter=delim), [])
    t_scale = 1.0
    v_scale = 1.0
    if len(cells) >= 1:
        m = _TIME_UNIT_RE.search(cells[0])
        if m:
            t_scale = _TIME_UNITS[m.group(1)]
    if len(cells) >= 2:
        m = _VOLT_UNIT_RE.search(cells[1])
        if m:
            v_scale = _VOLT_UNITS[m.group(1)]
    return t_scale, v_scale


def _step_columns(line: str, delim: str) -> Optional[Tuple[int, int]]:
    """Return the columns of Start and Increment when a scope file counts samples in place of a time."""
    cells = {cell.strip().lower(): i for i, cell in enumerate(next(csv.reader([line], delimiter=delim), [])) if i >= 2}
    return (cells["start"], cells["increment"]) if "start" in cells and "increment" in cells else None


def _start_and_increment(line: str, delim: str, dec_comma: bool, cols: Tuple[int, int]) -> Optional[Tuple[float, float]]:
    row = next(csv.reader([line], delimiter=delim), [])
    try:
        start, step = (float(row[i].strip().replace(",", ".") if dec_comma else row[i]) for i in cols)
    except (ValueError, IndexError):
        return None
    return (start, step) if math.isfinite(start) and math.isfinite(step) else None


def _parse_csv_pair(line: str, delim: str, dec_comma: bool) -> Tuple[float, float]:
    row = next(csv.reader([line], delimiter=delim))
    a, b = row[0].strip(), row[1].strip()
    if dec_comma:
        a, b = a.replace(",", "."), b.replace(",", ".")
    return float(a), float(b)


def _value_at_zero(points: List[Tuple[float, float]]) -> float:
    """Return the PWL value at t = 0 by linear interpolation, clamping outside the range."""
    if points[0][0] >= 0.0:
        return points[0][1]
    if points[-1][0] <= 0.0:
        return points[-1][1]
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if t0 <= 0.0 <= t1:
            if t1 == t0:
                return v1
            return v0 + (v1 - v0) * (-t0 / (t1 - t0))
    return points[-1][1]


def _read_points(item: Dict[str, Any], known: Dict[str, float], folder: Optional[Path],
                 warnings: Optional[List[str]] = None) -> List[Tuple[float, float]]:
    points: List[Tuple[float, float]] = []
    line_nos: List[int] = []
    if item["shape"] == "csv":
        raw = item.get("file") or ""
        if not str(raw).strip():
            raise DeckError("%s: choose a CSV file." % item["id"])
        path = Path(raw)
        skipped = 0
        first_skipped = 0
        try:
            refuse_network(raw)
            path = path if path.is_absolute() else (folder or Path(".")) / path
            check_file(path)
            delim: Optional[str] = None
            dec_comma = False
            header_raw = ""
            t_scale, v_scale = 1.0, 1.0
            steps: Optional[Tuple[float, float]] = None
            step_cols: Optional[Tuple[int, int]] = None
            with open(str(path), newline="", encoding="utf-8-sig") as f:
                for lineno, raw_line in enumerate(f, 1):
                    if not raw_line.strip():
                        continue
                    if delim is None:
                        if ";" in raw_line:
                            cand_delim, cand_dec = ";", True
                        elif "\t" in raw_line:
                            cand_delim, cand_dec = "\t", False
                        else:
                            cand_delim, cand_dec = ",", False
                        if step_cols is not None:
                            steps, step_cols = _start_and_increment(raw_line, cand_delim, cand_dec, step_cols), None
                        elif steps is None:
                            step_cols = _step_columns(raw_line, cand_delim)
                        try:
                            t, v = _parse_csv_pair(raw_line, cand_delim, cand_dec)
                        except (ValueError, IndexError):
                            header_raw = raw_line
                            continue
                        delim, dec_comma = cand_delim, cand_dec
                        t_scale, v_scale = _header_scales(header_raw, delim)
                    else:
                        try:
                            t, v = _parse_csv_pair(raw_line, delim, dec_comma)
                        except (ValueError, IndexError):
                            if not skipped:
                                first_skipped = lineno
                            skipped += 1
                            continue
                    t, v = (steps[0] + t * steps[1] if steps else t * t_scale), v * v_scale
                    if not (math.isfinite(t) and math.isfinite(v)):
                        raise DeckError("%s: line %d has a value that is not a number." % (item["id"], lineno))
                    points.append((t, v))
                    line_nos.append(lineno)
        except DeckError:
            raise
        except OSError as exc:
            raise DeckError("%s: the file %s cannot be read: %s" % (item["id"], path.name, exc.strerror)) from exc
        except ValueError as exc:
            raise DeckError("%s: %s" % (item["id"], exc)) from exc
        if not points:
            raise DeckError("%s: no line with two numbers in %s (comma, semicolon or tab; decimal point or comma)" % (item["id"], path.name))
        if skipped and warnings is not None:
            warnings.append("%s: %d rows of the file were skipped (first: line %d)" % (item["id"], skipped, first_skipped))
    else:
        points = [(_read_number(p[0], known, item["id"]), _read_number(p[1], known, item["id"])) for p in item["points"]]
        line_nos = list(range(1, len(points) + 1))
    if len(points) < 2:
        raise DeckError("%s needs at least two points (time, voltage)." % item["id"])
    for idx in range(1, len(points)):
        if points[idx][0] <= points[idx - 1][0]:
            raise DeckError("%s: line %d: time %s is not after the line before." % (item["id"], line_nos[idx], num(points[idx][0])))
    if len(points) < 10000:
        return points
    size = len(points) // 2500
    keep = {0, len(points) - 1}
    for start in range(0, len(points), size):
        part = range(start, min(start + size, len(points)))
        keep |= {min(part, key=lambda i: points[i][1]), max(part, key=lambda i: points[i][1])}
    if warnings is not None:
        warnings.append("%s has %d points. KiSpice uses %d of them: the peaks stay, the shape between them can differ." % (item["id"], len(points), len(keep)))
    return [points[i] for i in sorted(keep)]


def generator_levels(item: Dict[str, Any], values: Optional[Dict[str, float]] = None, folder: Optional[Path] = None) -> Tuple[float, float]:
    """Return the lowest and the highest level of a generator."""
    known = values or {}
    shape = item["shape"]
    if shape in ("pwl", "csv"):
        volts = [v for _, v in _read_points(item, known, folder)]
        return min(volts), max(volts)
    name = item["id"]
    offset = _read_number(item["offset"], known, "%s offset" % name)
    if shape == "dc":
        return offset, offset
    amp = abs(_read_number(item["amplitude"], known, "%s amplitude" % name))
    return offset - amp, offset + amp


class Builder:
    """Builds one deck."""

    def __init__(self, design: Design, models: Dict[str, Model], bench: Dict[str, Any], netlist: Optional[KicadNetlist] = None,
                 library: Iterable[str] = (), folder: Optional[Path] = None, lifted: Iterable[str] = (), bridges: Iterable[Tuple[str, str]] = (),
                 texts: Optional[Callable[[Writer], None]] = None, heat: Optional[Heat] = None):
        self.design, self.models, self.bench, self.netlist = design, models, bench, netlist or KicadNetlist()
        self.library, self.folder, self.texts = list(library), folder, texts
        self.startup = False
        self.lifted, self.bridges = set(lifted), list(bridges)
        self.known = benchmod.values(bench)
        self.deck = Deck(design.name)
        self.warmer = Warmer(self.deck.lines, *heat) if heat else None
        self.tags = self.deck.tags
        self.used: Set[str] = set(design.nodes.values()) | {"flt"}
        self.blocks: Dict[str, str] = {}
        self._model: Optional[Model] = None
        self.loop_pin = ""
        self.loop_node = ""
        self.loop_inserted = False

    def number(self, value: Any, what: str) -> float:
        return _read_number(value, self.known, what)

    # ---- parts ---------------------------------------------------------------------------------------------------------------

    def _use(self, block: Block) -> str:
        """Add model text once, under a name that no other model has. Return the name."""
        if block.key not in self.blocks:
            name = "k%d_%s" % (len(self.blocks) + 1, re.sub(r"[^a-z0-9]+", "_", block.name.lower()))
            renamed = block.renamed(name)
            self.deck.lines += renamed
            self.blocks[block.key] = name
            model = self._model
            if model is None or model.origin != "kicad" or model.files or not _OWN.match(block.name):
                digest = hashlib.sha256("\n".join(block.lines).encode("utf-8")).hexdigest()
                file_name = model.files[0].name if model is not None and model.files else ""
                self.deck.external[name.lower()] = (block.name, file_name, digest)
                self._mark_external_top(renamed, file_name)
        return self.blocks[block.key]

    def _mark_external_top(self, raw_lines: Iterable[str], file_name: str = "") -> None:
        """Record the top level of external model text: each .subckt and .model by its name (a block can bring helpers), the other lines as they are."""
        joined = join_lines(normalize("\n".join(raw_lines)))
        depth = 0
        for line in joined:
            low = line.lower()
            if depth == 0 and low.startswith((".subckt ", ".model ")):
                name = line.split()[1].split("(")[0]
                self.deck.external.setdefault(name.lower(), (name, file_name, hashlib.sha256(line.encode("utf-8")).hexdigest()))
            if low.startswith(".subckt "):
                depth += 1
            elif low.startswith(".ends"):
                if depth > 0:
                    depth -= 1
            elif depth == 0 and not low.startswith(".model "):
                expanded = full_paths(line, self.folder) if self.folder is not None else line
                self.deck.external_lines.append(" ".join(expanded.lower().split()))

    def _writer(self, ref: str, tag: str, node: Callable[[str], str], lines: List[str]) -> Writer:
        w = Writer(ref, tag, node, lines, self._use)
        w.net, w.element, w.startup = self.design.nodes.__getitem__, self._element, self.startup
        return w

    def _element(self, ref: str, letter: str) -> str:
        """Return the name of the element line of a part, or "" when the deck has no such line."""
        model = self.models.get(ref)
        return "%s_%s" % (letter, self.tags[ref]) if model is not None and model.write is not None and model.element == letter else ""

    def _part(self, comp: Component, model: Model, sense: Optional[Set[str]], tran: bool) -> None:
        tag = self.tags[comp.ref]
        deck, design = self.deck, self.design
        lines: List[str] = []
        sensed: Dict[str, str] = {}
        ends: List[str] = []

        def node(pin_number: str) -> str:
            if pin_number in sensed:
                return sensed[pin_number]
            pin = comp.pins[pin_number]
            index = re.sub(r"\W+", "_", pin_number.lower())
            if pin.net is None or pin.id in self.lifted:
                base = deck.loose.setdefault(pin.id, "nc_%s_%s" % (tag, index))
            else:
                base = design.nodes[pin.net]
            if self.loop_pin and pin.id == self.loop_pin:
                x = self.loop_node
                deck.lines.append("V__loop %s %s DC 0 AC 0" % (x, base))
                deck.lines.append("I__loop 0 %s DC 0 AC 0" % x)
                self.loop_inserted = True
                base = x
            if pin_number not in ends:
                ends.append(pin_number)
            other = model.two_pin and not model.leaks and len(ends) == 2 and pin_number == ends[1]
            wanted = sense is None or pin.id in sense or comp.ref in sense or model.two_pin and any("%s.%s" % (comp.ref, n) in sense for n in comp.pins)
            if other:
                sensed[pin_number] = base
                first = deck.currents.get("%s.%s" % (comp.ref, ends[0]))
                if first:
                    deck.currents[pin.id] = (first[0], -first[1])
                return base
            if not wanted:
                sensed[pin_number] = base
                return base
            if tran and model.capacitor:
                # A 0 V source in series with a capacitor stops many transients. ngspice compares the current of the source from step to step, and the
                # rounding error of a capacitor current grows when the time step gets shorter.
                deck.currents[pin.id] = ("@c_%s[i]" % tag, 1.0)
                sensed[pin_number] = base
                return base
            inner = "s_%s_%s" % (tag, index)
            deck.lines.append("V_s_%s_%s %s %s 0" % (tag, index, base, inner))
            deck.meters[pin.id] = (base, inner)
            deck.currents[pin.id] = ("v_s_%s_%s#branch" % (tag, index), 1.0)
            sensed[pin_number] = inner
            return inner

        assert model.write is not None
        writer = self._writer(comp.ref, tag, node, lines)
        old_model = self._model
        self._model = model
        try:
            model.write(writer, model)
        finally:
            self._model = old_model
        if self.warmer is not None:
            lines = self.warmer.part(comp.ref, tag, lines, model.kind == "R")
            deck.acts = self.warmer.why
        deck.part_lines[comp.ref] = list(lines)
        deck.lines += lines
        deck.warnings += writer.warnings
        first_pin = next(iter(model.pins), "") if model.pins else (ends[0] if ends else "")
        if len(ends) == 2 or model.two_pin:
            deck.first[comp.ref] = "%s.%s" % (comp.ref, first_pin)

    # ---- bench equipment -----------------------------------------------------------------------------------------------------

    def _ends(self, item: Dict[str, Any]) -> Optional[Tuple[str, str, str, str]]:
        """Return the nets and nodes of the two terminals of a bench device."""
        try:
            plus = self.design.resolve_net(item["plus"])
            minus = self.design.resolve_net(item["minus"]) if item.get("minus") else (self.design.ground or "")
        except KeyError as exc:
            self.deck.left_out.append("%s is not in the circuit: %s" % (item["id"], exc.args[0]))
            self.deck.warnings.append(self.deck.left_out[-1])
            return None
        if not minus:
            raise DeckError("The design has no ground net. Choose the ground net.")
        if plus == minus:
            self.deck.warnings.append("%s has both terminals on %s." % (item["id"], plus))
            return None
        return plus, minus, self.design.nodes[plus], self.design.nodes[minus]

    def _wave(self, item: Dict[str, Any], stop: float) -> Tuple[float, str]:
        """Return the DC value and the time function of a generator."""
        name = item["id"]
        n = {k: self.number(item[k], "%s %s" % (name, k)) for k in ("offset", "amplitude", "frequency", "phase", "duty", "edge", "delay")}
        low, high = n["offset"] - n["amplitude"], n["offset"] + n["amplitude"]
        shape = item["shape"]
        if shape == "dc":
            return n["offset"], ""
        if shape in ("pwl", "csv"):
            points = self._points(item)
            delay = n["delay"]
            if delay:
                points = [(t + delay, v) for t, v in points]
            return _value_at_zero(points), "PWL(%s)" % " ".join("%s %s" % (num(t), num(v)) for t, v in points)
        if n["frequency"] <= 0:
            raise DeckError("%s: the frequency must be more than 0." % name)
        period = 1 / n["frequency"]
        if shape == "sine":
            return n["offset"], "SIN(%s)" % " ".join(num(v) for v in (n["offset"], n["amplitude"], n["frequency"], n["delay"], 0.0, n["phase"]))
        if shape == "triangle":
            edge = period / 2
            return low, "PULSE(%s)" % " ".join(num(v) for v in (low, high, n["delay"], edge * 0.9999, edge * 0.9999, period * 1e-4, period))
        edge = n["edge"] or min(period / 1000, 1e-6)
        width = max(min(max(n["duty"], 0.0), 1.0) * period - edge, edge)
        return low, "PULSE(%s)" % " ".join(num(v) for v in (low, high, n["delay"], edge, edge, width, period))

    def _points(self, item: Dict[str, Any]) -> List[Tuple[float, float]]:
        return _read_points(item, self.known, self.folder, self.deck.warnings)

    def _source(self, item: Dict[str, Any], analysis: Dict[str, Any]) -> None:
        ends = self._ends(item)
        if ends is None:
            return
        plus, minus, p, m = ends
        name, deck = item["id"], self.deck
        tag = self.tags[name]
        out, level = "%s_o" % tag, "%s_set" % tag
        ac = " AC 1" if analysis["type"] in ("ac", "noise") and not self.loop_pin and analysis.get("source") == name else ""
        meter = out, p
        rout = max(self.number(item["rout"], name + " rout"), 1e-6)
        if item["type"] == "generator":
            deck.generators.append(name)
            dc, wave = self._wave(item, self.number(analysis.get("stop") or 0.0, "analysis stop") if analysis["type"] == "tran" else 0.0)
            wave = wave or (rise(num(dc)) if self.startup else "")
            deck.lines.append("V_%s %s %s DC %s%s%s" % (level, level, m, num(dc), ac, " " + wave if wave else ""))
            deck.lines.append("R_%s %s %s %s" % (tag, level, out, num(rout)))
        else:
            volts = self.number(item["volts"], name + " volts")
            ramp = self.number(item.get("ramp") or 0.0, name + " ramp")
            wave = " PWL(0 0 %s %s)" % (num(ramp), num(volts)) if ramp > 0 else " " + rise(num(volts)) if self.startup else ""
            limit = item.get("limit")
            high, low = "%s_e" % tag, m
            if p == "0":  # the resistor and the meter stand at the net, not at ground
                high, low, meter = p, high, (m, out)
            deck.lines.append("V_%s %s 0 DC %s%s%s" % (level, level, num(volts), ac, wave))
            if limit in (None, "", 0):
                deck.lines.append("E_%s %s %s %s 0 1" % (tag, high, low, level))
            else:
                top = self.number(limit, name + " limit")
                if top <= 0:
                    raise DeckError("%s: the current limit must be more than 0." % name)
                # Voltage as a function of the current. Above the limit the voltage falls, and the supply takes 1 mA at most.
                s = "tanh(V(%s)/0.01)" % level
                i, steep, sink = "(%s)*i(V_s_%s)" % (s, tag), 1e3 / top, min(1e-3, top)
                deck.lines.append("B_%s %s %s V=V(%s)-(%s)*(%s*(%s)-%s*(%s))" % (tag, high, low, level, s, num(steep), smooth_positive("%s-%s" % (i, num(top)), top * 1e-4),
                                                                               num(1e3 / sink), smooth_positive("-%s-%s" % (i, num(sink)), sink * 1e-3)))
            deck.lines.append("R_%s %s_e %s %s" % (tag, tag, out, num(rout)))
            if m == "0" or p == "0":
                # Not on the net: ngspice puts 1e10 S on this node at the first step, with the effect that POINT_OPTIONS describes.
                deck.lines.append(".nodeset v(%s)=%s" % (out, num(volts if m == "0" else -volts)))
        deck.lines.append("V_s_%s %s %s 0" % ((tag,) + meter))
        deck.meters[name] = meter
        deck.supplies[name] = ("v_s_%s#branch" % tag, plus, minus)

    def _load(self, item: Dict[str, Any]) -> None:
        ends = self._ends(item)
        if ends is None:
            return
        plus, minus, p, m = ends
        name, deck = item["id"], self.deck
        tag = self.tags[name]
        i = "%s_i" % tag
        deck.lines.append("V_s_%s %s %s 0" % (tag, p, i))
        deck.meters[name] = (p, i)
        deck.supplies[name] = ("v_s_%s#branch" % tag, plus, minus)
        deck.loads.append(name)
        if item["type"] == "r":
            ohms = self.number(item["ohms"], name + " ohms")
            if ohms <= 0:
                raise DeckError("%s: the resistance must be more than 0." % name)
            deck.lines.append("R_%s %s %s %s" % (tag, i, m, num(ohms)))
            return
        level = "%s_set" % tag
        if item["type"] == "cc":
            deck.lines.append("V_%s %s 0 DC %s" % (level, level, num(self.number(item["amps"], name + " amps"))))
        else:
            n = {k: self.number(item[k], "%s %s" % (name, k)) for k in ("low", "high", "delay", "width", "period", "edge")}
            edge = max(n["edge"], 1e-9)
            text = " ".join(num(v) for v in (n["low"], n["high"], n["delay"], edge, edge, n["width"]) + ((n["period"],) if n["period"] > 0 else ()))
            deck.lines.append("V_%s %s 0 DC %s PULSE(%s)" % (level, level, num(n["low"]), text))
        deck.lines.append("B_%s %s %s I=V(%s)*%s" % (tag, i, m, level, sink("V(%s,%s)" % (i, m), "0.05")))

    def _instrument(self, item: Dict[str, Any]) -> None:
        ends = self._ends(item)
        if ends is None:
            return
        tag = self.tags[item["id"]]
        _, ohms, farads = benchmod.INSTRUMENTS[item["type"]]
        self.deck.instruments[item["id"]] = (ends[0], ends[1], ohms, farads)
        self.deck.lines.append("R_%s %s %s %s" % (tag, ends[2], ends[3], num(ohms)))
        if farads:
            self.deck.lines.append("C_%s %s %s %s" % (tag, ends[2], ends[3], num(farads)))

    # ---- text of the schematic -------------------------------------------------------------------------------------------------

    def _record_library(self) -> None:
        """Record the .subckt, .model and top-level lines that KiCad gave. Nobody can tell which of them a part maker wrote, so all of them count."""
        file_name = ", ".join(Path(p).name for p in self.netlist.includes)
        depth, start, current = 0, -1, ""
        joined = join_lines(normalize("\n".join(self.library)))
        for i, line in enumerate(joined):
            low = line.lower()
            if low.startswith(".subckt "):
                if depth == 0:
                    parts = line.split()
                    current, start = (parts[1] if len(parts) > 1 else ""), i
                depth += 1
            elif low.startswith(".ends"):
                if depth > 0:
                    depth -= 1
                    if depth == 0 and current:
                        digest = hashlib.sha256("\n".join(joined[start:i + 1]).encode("utf-8")).hexdigest()
                        self.deck.external[current.lower()] = (current, file_name, digest)
                        current = ""
            elif depth == 0 and low.startswith(".model "):
                parts = line.split()
                if len(parts) > 1:
                    name = parts[1].split("(")[0]
                    digest = hashlib.sha256(line.encode("utf-8")).hexdigest()
                    self.deck.external[name.lower()] = (name, file_name, digest)
            elif depth == 0:
                expanded = full_paths(line, self.folder) if self.folder is not None else line
                self.deck.external_lines.append(" ".join(expanded.lower().split()))

    def _schematic_text(self) -> None:
        """Add the parameters, initial conditions and couplings of the schematic with our node names."""
        if self.texts is not None:
            lines: List[str] = []
            w = self._writer("", make_tag("texts", self.used), lambda pin: "0", lines)
            self.texts(w)
            self.deck.lines += lines
            self.deck.warnings += w.warnings
        n = self.netlist
        names = {spice_net_name(net).lower(): node for net, node in self.design.nodes.items()}

        def nodes(text: str) -> str:
            def swap(m: "re.Match[str]") -> str:
                inner = ",".join(names.get(a.strip().lower(), a.strip()) for a in m.group(1).split(","))
                return "V(%s)" % inner
            return re.sub(r"\bv\(([^()]*)\)", swap, text, flags=re.I)

        self.deck.lines += n.params + [nodes(o) for o in n.options]
        for line in n.couplings:
            words = line.split()
            for i, w in enumerate(words[1:-1], 1):
                for ref, tag in self.tags.items():
                    if ref.lower() == w.lower():
                        words[i] = "L_%s" % tag
            self.deck.lines.append(" ".join(words))
        for line in n.other:
            name, _, rest = " ".join(line.split()).partition(" ")
            self.deck.lines.append("%s %s" % (name, re.sub(r"[^\s\[\]]+", lambda m: names.get(m.group().lower(), m.group()), nodes(rest))))

    def _held(self) -> Set[str]:
        """Return the nodes on an ideal voltage source of the schematic. ngspice stops at a jump of such a source when a capacitor is on it."""
        nets = [self.design.components[ref].pins[number].net for ref, m in self.models.items() if m.write is not None for number in m.stiff]
        return {self.design.nodes[net] for net in nets if net}

    # ---- analysis --------------------------------------------------------------------------------------------------------------

    def _commands(self, analysis: Dict[str, Any]) -> None:
        kind = analysis["type"]
        n = lambda key: self.number(analysis[key], "analysis " + key)  # noqa: E731
        deck = self.deck
        if kind == "op":
            deck.commands = ["op"]
        elif kind == "tran":
            stop, start = n("stop"), n("start")
            if stop <= start or start < 0:
                raise DeckError("The stop time must be more than the start time.")
            step = n("step") if analysis.get("step") else (stop - start) / 1000
            sine_steps = max(16, int(analysis["sine_steps"])) if analysis.get("sine_steps") else 16
            top = self._pace(stop, n("max_step") if analysis.get("max_step") else max((stop - start) / 500, step), sine_steps)
            if stop / top > 1e8:
                raise DeckError("This run has more than 100 million time steps. Make it shorter or its longest step larger.")
            self._delays(stop)
            deck.commands = ["tran %s %s %s %s%s" % (num(step), num(stop), num(start), num(top), " uic" if analysis.get("uic") else "")]
        elif kind == "ac":
            low, high, points = n("start"), n("stop"), int(n("points"))
            if not 0 < low < high or points < 1:
                raise DeckError("The AC analysis needs 0 < start < stop and 1 point or more per decade.")
            _count_points(low, high, points)
            if self.loop_pin:
                ac_cmd = "ac dec %d %s %s" % (points, num(low), num(high))
                deck.commands = ["alter v__loop acmag = 1", "alter i__loop acmag = 0", ac_cmd,
                                 "alter v__loop acmag = 0", "alter i__loop acmag = 1", ac_cmd]
            else:
                if not any(map(_AC.match, deck.lines)):
                    name = analysis.get("source")
                    raise DeckError("The AC analysis needs the source %s, but it is off or not on the bench." % name if name else "The AC analysis needs a source. Add a generator or a supply to the bench.")
                deck.commands = ["ac dec %d %s %s" % (points, num(low), num(high))]
        elif kind == "noise":
            low, high, points = n("start"), n("stop"), int(n("points"))
            if not 0 < low < high or points < 1:
                raise DeckError("The noise analysis needs 0 < start < stop and 1 point or more per decade.")
            _count_points(low, high, points)
            output = self._noise_output(str(analysis.get("output") or "").strip())
            source = str(analysis.get("source") or "").strip()
            if not source:
                raise DeckError("The noise analysis needs a reference source.")
            src_name, is_bench = self._noise_source_name(source)
            if not is_bench:
                _set_ac_on_line(deck.lines, src_name, "1")
            deck.commands = ["noise %s %s dec %d %s %s 1" % (output, src_name.lower(), points, num(low), num(high))]
        elif kind == "dc":
            source, low, high, step = str(analysis.get("source") or ""), n("start"), n("stop"), abs(n("step"))
            if step == 0 or low == high:
                raise DeckError("The DC sweep needs a step, and a stop value that differs from the start value.")
            if (abs(high - low) / step) > 20000:
                raise DeckError("The DC sweep has more than 20000 points.")
            step = step if high > low else -step
            name = self._sweep_name(source)
            deck.commands = ["dc %s %s %s %s" % (name.lower(), num(low), num(high), num(step))]  # ngspice keeps the names in lower case
            deck.sweep = source

    def _pace(self, stop: float, top: float, sine_steps: int = 16) -> float:
        """Return the longest time step that shows each period of the sources. LTspice looks at their periods, ngspice does not."""
        def number(text: str) -> float:
            value = spice_number(text)  # the text of an element has the numbers of SPICE: M is milli
            if value is None:
                raise ExprError("%r is not a number" % text)
            return value

        lines, missed, points = self.deck.lines, False, set()
        for i, line in enumerate(lines):
            clock, sine, curve = _CLOCK.match(line), _SINE.match(line), _EXP.match(line)
            try:
                if clock and min(stop / number(clock.group(2)), number(clock.group(3) or "1e99")) > PERIODS:
                    missed, lines[i] = True, clock.group(1) + " 0"
                elif sine and number(sine.group(1)) * stop > PERIODS:
                    missed = True
                elif sine and number(sine.group(1)) > 0:
                    top = min(top, 1 / (sine_steps * number(sine.group(1))))
                elif curve:  # ngspice has no time point at the start of the two curves
                    times = [number(t) for t in curve.group(1).replace(",", " ").split()[2:]]
                    points |= {t for pair in zip(times[::2], times[1::2]) for t in (pair[0], sum(pair)) if 0 < t < stop}
            except ExprError:
                continue
        if missed:
            self.deck.warnings.append("A source has more than %d periods in this run. KiSpice does not show all of them. Choose a shorter stop time." % PERIODS)
        for ref, m in self.models.items():
            count = max([stop * m.p(name) for name in m.clocks], default=0.0) if m.write is not None else 0.0
            if count > CLOCKS:
                self.deck.warnings.append("The clock of %s has %d periods in this run, which takes long. Choose a shorter stop time." % (ref, count))
        if points:
            spots: List[float] = []
            for t in sorted(points):
                if not spots or t - spots[-1] > 1e-9 * stop:
                    spots.append(t)
            lines.append("V__points _points 0 PWL(0 0 %s)" % " ".join("%s %d" % (num(t), 1 - k % 2) for k, t in enumerate(spots)))
        return top

    def _delays(self, stop: float) -> None:
        """Replace the lines of the function delay() by RC filters in a run that is very long for them. Warn when another line needs very many time steps."""
        lines: List[str] = []
        soft, slow, load = [], [], None
        for line in self.deck.lines:
            if load and line.startswith(load):
                continue
            match = _DELAY.match(line)
            sizes = [spice_number(text) for text in match.group(3, 4)] if match else []
            if not match or None in sizes:  # the delay of a subcircuit can have a parameter
                lines.append(line)
                continue
            name, delay = match.group(1), math.sqrt(sizes[0] * sizes[1])
            if match.group(2) == "late" and stop > DELAYS * delay:
                _, start, _, end = lines.pop().split()[:4]
                nodes = [start] + ["%s_%d" % (name, k) for k in (1, 2, 3)] + [end]
                for k, ohm in enumerate((1, 100, 1e4, 1e6)):
                    lines += ["R%s_%d %s %s %s" % (name, k, nodes[k], nodes[k + 1], num(ohm)), "C%s_%d %s 0 %s" % (name, k, nodes[k + 1], num(delay / 4 / ohm))]
                soft.append(delay)
                load = "R%s " % name  # the resistor at the end of the line
                continue
            lines.append(line)
            if stop > MANY_DELAYS * delay:
                slow.append((delay, name))
        self.deck.lines = lines
        if soft:
            self.deck.warnings.append("The stop time is more than %d times a delay of %s. KiSpice uses RC filters for this delay. Choose a shorter stop time to see it."
                                      % (DELAYS, with_unit(min(soft), "s")))
        if slow:
            delay, name = min(slow)
            self.deck.warnings.append("The line %s has a delay of %s. ngspice needs about %d time steps for this run. Choose a shorter stop time."
                                      % (name, with_unit(delay, "s"), stop / delay))

    def _sweep_name(self, source: str) -> str:
        if source in ("temp", "temperature"):
            return "temp"
        for item in self.bench["sources"]:
            if item["id"] == source and item.get("on", True):
                return "V_%s_set" % self.tags[source]
        for item in self.bench["loads"]:
            if item["id"] == source and item["type"] == "cc" and item.get("on", True):
                return "V_%s_set" % self.tags[source]
        model = self.models.get(source)
        if model is not None and model.write is not None and model.count == 1 and (model.kind == "R" or model.element in ("V", "I", "R")):
            return "%s_%s" % (model.element or "R", self.tags[source])
        if model is not None and model.count > 1:
            raise DeckError("The DC sweep cannot change %s, because it stands for %d parallel parts." % (source, model.count))
        raise DeckError("The DC sweep needs a source, a constant current load, a resistor or temp. %r is none of these." % source)

    def _noise_node(self, name: str) -> str:
        name = name.strip()
        if not name:
            raise DeckError("The noise analysis needs an output net or pin.")
        if name in self.deck.nodes:
            return self.deck.nodes[name]
        pin = self.design.find_pin(name)
        if pin is not None:
            if pin.net:
                return self.deck.nodes[pin.net]
            if pin.id in self.deck.loose:
                return self.deck.loose[pin.id]
            raise DeckError("%s is not connected" % name)
        try:
            return self.deck.nodes[self.design.resolve_net(name)]
        except KeyError as exc:
            raise DeckError(exc.args[0]) from exc

    def _noise_output(self, raw: str) -> str:
        text = raw.strip()
        if not text:
            raise DeckError("The noise analysis needs an output net, pin or pair of nets.")
        if text.lower().startswith("v(") and text.endswith(")"):
            text = text[2:-1].strip()
        parts = [p.strip() for p in text.split(",")]
        if len(parts) > 2 or any(not p for p in parts):
            raise DeckError("The noise output %r must be a net, a pin or a pair of nets." % raw)
        n1 = self._noise_node(parts[0])
        if len(parts) == 1:
            if n1 == "0":
                raise DeckError("The noise output cannot be ground.")
            return "v(%s)" % n1
        n2 = self._noise_node(parts[1])
        if n1 == "0" and n2 == "0":
            raise DeckError("The noise output cannot be ground.")
        if n2 == "0":
            return "v(%s)" % n1
        if n1 == "0":
            return "v(%s)" % n2
        return "v(%s,%s)" % (n1, n2)

    def _noise_source_name(self, source: str) -> Tuple[str, bool]:
        for item in self.bench["sources"]:
            if item["id"] == source and item.get("on", True):
                return "V_%s_set" % self.tags[source], True
        model = self.models.get(source)
        if model is not None and model.write is not None and model.element in ("V", "I"):
            return "%s_%s" % (model.element, self.tags[source]), False
        tag = self.tags.get(source, "")
        if tag:
            for line in self.deck.lines:
                word = line.split(None, 1)[0]
                if word.lower() in ("v_%s" % tag, "i_%s" % tag):
                    return word, False
        raise DeckError("The noise reference source %r must be an active bench source or a voltage or current source of the schematic." % source)

    def _check_loop_pin(self, pin_name: str) -> str:
        pin = self.design.find_pin(pin_name)
        if pin is None:
            raise DeckError("No pin %r in this design." % pin_name)
        if pin.net is None:
            raise DeckError("%s is not connected to a net." % pin.id)
        if pin.net == self.design.ground:
            raise DeckError("%s is on ground (%s). Choose a pin in a feedback loop." % (pin.id, pin.net))
        model = self.models.get(pin.ref)
        if model is None or model.write is None:
            raise DeckError("%s has no model." % pin.id)
        node = self.design.nodes[pin.net]
        if node in self._held():
            raise DeckError("%s is on an ideal supply (%s)." % (pin.id, pin.net))
        for item in self.bench["sources"]:
            if item["type"] == "psu" and item.get("on", True):
                ends = self._ends(item)
                if ends is not None and (pin.net == ends[0] or (pin.net == ends[1] and ends[3] != "0")):
                    raise DeckError("%s is on the supply %s (%s)." % (pin.id, item["id"], pin.net))
        return pin.id

    def build(self, analysis: Dict[str, Any], sense: Optional[Set[str]] = None, float_test: bool = False, options: str = "",
              probe: Optional[Dict[str, float]] = None, loop_pin: str = "") -> Deck:
        """Return the deck. sense is a set of pins and parts whose currents are measured. None measures all pins.

        float_test adds a second operating point with 1 pA into each net. probe holds a test current for some nets: a sweep puts them in one after the other.
        loop_pin breaks the wire between this pin and its net for Tian loop gain AC runs.
        """
        deck, bench = self.deck, self.bench
        deck.sense = sense
        if self.design.ground is None:
            raise DeckError("The design has no ground net. Choose the ground net.")
        deck.nodes = dict(self.design.nodes)
        for ref in self.design.components:
            self.tags[ref] = make_tag(ref, self.used)
        for group in ("sources", "loads", "instruments"):
            for item in bench[group]:
                self.tags[item["id"]] = make_tag(item["id"], self.used)
        if loop_pin:
            self.loop_pin = self._check_loop_pin(loop_pin)
            x, k = "loop_x", 2
            while x in self.used:
                x, k = "loop_x_%d" % k, k + 1
            self.used.add(x)
            self.loop_node = x
            deck.loop_node = x
        temperature = self.number(bench["temperature"], "temperature")
        preset = bench["options"]["preset"]
        self.startup = analysis["type"] == "tran" and bool(analysis.get("startup"))
        special = TRAN_OPTIONS[preset] if analysis["type"] == "tran" else POINT_OPTIONS
        deck.lines.append(options_line("temp=" + num(temperature), OPTIONS[preset], special, options))
        self._schematic_text()
        deck.lines += self.library
        self._record_library()
        for ref, comp in self.design.components.items():
            model = self.models[ref]
            if model.write is not None:
                self._part(comp, model, sense, analysis["type"] == "tran")
                pin = comp.pins[model.outputs[0]] if model.outputs and "Vout" in model.params else None
                if pin is not None and pin.net is not None and self.design.nodes[pin.net] != "0":
                    sign = -1 if (net_voltage(pin.net) or 1) < 0 else 1
                    node = deck.meters.get(pin.id, ("", self.design.nodes[pin.net]))[1]  # not on the net, see _source()
                    deck.lines.append(".nodeset v(%s)=%s" % (node, num(sign * model.p("Vout"))))
        if analysis["type"] == "tran" and not self.startup:
            flat_psus = set()
            for item in bench["sources"]:
                if not item.get("on", True) or item.get("type") != "psu":
                    continue
                try:
                    ramp = self.number(item.get("ramp") or 0.0, item["id"] + " ramp")
                    if ramp <= 0:
                        flat_psus.add(self.design.resolve_net(item["plus"]))
                except (KeyError, DeckError):
                    continue
            if timer_astable_nets(self.design, self.models, flat_psus)[0]:
                deck.warnings.append(TIMER_ASTABLE_HINT)
        if self.loop_pin and not self.loop_inserted:
            raise DeckError("Could not insert the loop probe at %s: the model of %s does not use this pin." % (self.loop_pin, self.loop_pin.rsplit(".", 1)[0]))
        if analysis["type"] == "ac" and not self.loop_pin and not analysis.get("source") and not any(map(_AC.match, deck.lines)):
            on = [s for s in bench["sources"] if s.get("on", True)]
            on.sort(key=lambda s: s["type"] != "generator")
            analysis = dict(analysis, source=on[0]["id"] if on else "")  # the first generator, or the first supply
        for item in bench["sources"]:
            if item.get("on", True):
                self._source(item, analysis)
        for item in bench["loads"]:
            if item.get("on", True):
                self._load(item)
        for item in bench["instruments"]:
            if item.get("on", True):
                self._instrument(item)
        for i, (a, b) in enumerate(self.bridges):
            deck.lines.append("R_bridge_%d %s %s 0.1" % (i, self.design.nodes[a], self.design.nodes[b]))
        held = self._held()
        for i, node in enumerate(sorted(set(deck.nodes.values()) - {"0"}) + sorted(deck.loose.values())):
            deck.lines.append("R__%d %s 0 %s" % (i, node, LEAK))  # no part has a tag that starts with "_"
            if analysis["type"] == "tran" and node not in held:
                deck.lines.append("C__%d %s 0 %s" % (i, node, STRAY_IMPORTED if self.texts else STRAY))
        if self.loop_pin:
            _zero_ac(deck.lines, ("v__loop", "i__loop"))
        self._commands(analysis)
        if float_test:
            deck.lines.append("V_flt flt 0 DC 0 AC 1")
            for i, node in enumerate(sorted(set(deck.nodes.values()) - {"0"})):
                deck.lines.append("G_flt_%d 0 %s flt 0 1p" % (i, node))
            deck.commands = ["op", "alter v_flt dc = 1", "op"]
        elif probe:
            # The points 0 and 1 have no test current: point 1 removes the error that point 0 can have. The first net has its current at point 2.
            deck.lines.append("V_flt flt 0 DC 0")
            for i, (net, amps) in enumerate(probe.items(), 2):
                deck.lines.append("B_flt_%d 0 %s I = %s * max(0, 1 - abs(v(flt) - %d))" % (i, deck.nodes[net], num(amps), i))
                deck.lines.append(".save v(%s)" % deck.nodes[net])
            deck.commands = ["dc v_flt 0 %d 1" % (len(probe) + 1)]
        elif self.loop_pin:
            deck.lines.append(".save v(%s) i(v__loop)" % self.loop_node)
        elif analysis["type"] not in ("op", "noise"):
            nodes = sorted((set(deck.nodes.values()) | set(deck.loose.values()) | {n for pair in deck.meters.values() for n in pair}) - {"0"})
            keep = ["v(%s)" % n for n in nodes] + [v if v[0] == "@" else "i(%s)" % v[:-7] for v in sorted({c[0] for c in deck.currents.values()} | {s[0] for s in deck.supplies.values()})]
            for i in range(0, len(keep), 40):
                deck.lines.append(".save " + " ".join(keep[i:i + 40]))
        if self.folder is not None:
            deck.lines = [full_paths(line, self.folder) for line in deck.lines]
        if analysis["type"] in ("ac", "noise"):
            deck.lines = fixed_switches(deck.lines)
        return deck


def _zero_ac(lines: List[str], keep: Tuple[str, ...]) -> None:
    """Set AC magnitude to 0 on every voltage and current source except those in keep."""
    source = False
    for i, line in enumerate(lines):
        if line.startswith("+"):  # the rest of the line above it
            if source:
                lines[i] = "+" + _AC_TERM.sub(r"\g<1> 0", "V a b " + line[1:], count=1)[6:]
            continue
        source = bool(_VI_LINE.match(line)) and line.split(None, 1)[0].lower() not in keep
        if source:
            lines[i] = _AC_TERM.sub(r"\g<1> 0", line, count=1)


def _set_ac_on_line(lines: List[str], target: str, value: str) -> None:
    """Set AC magnitude on a top-level voltage or current source line."""
    want = target.lower()
    depth = 0
    for i, line in enumerate(lines):
        low = line.strip().lower()
        if low.startswith(".subckt "):
            depth += 1
            continue
        if low.startswith(".ends"):
            if depth > 0:
                depth -= 1
            continue
        if depth == 0 and low.startswith(want + " "):
            lines[i] = _AC_TERM.sub(r"\g<1> " + value, line, count=1) if _AC_TERM.match(line) else line + " AC " + value
            return


def describe(analysis: Dict[str, Any]) -> str:
    """Return a short text for an analysis."""
    kind = analysis["type"]

    def show(value: Any, unit: str) -> str:
        try:
            return with_unit(number(value), unit)
        except ExprError:
            return str(value)

    if kind == "tran":
        return "Transient, %s" % show(analysis["stop"], "s")
    if kind == "ac":
        return "AC, %s to %s" % (show(analysis["start"], "Hz"), show(analysis["stop"], "Hz"))
    if kind == "dc":
        return "DC sweep of %s, %s to %s" % (analysis["source"] or "?", show(analysis["start"], ""), show(analysis["stop"], ""))
    return "Operating point"
