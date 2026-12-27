"""Make a KiCad symbol with a simulation model from an LTspice model or a SPICE file.

The project gets three things: the translated model (kispice-models/NAME.lib), the symbol (kispice.kicad_sym) and an entry in the symbol
library table of the project. The symbol works in KiSpice and in the simulator of KiCad. The drawing is made here, not copied from LTspice.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple

from ..kicad.design import letters_of
from ..kicad.sexpr import children, parse, quote, value
from ..kicad.writeback import write_file
from ..parts.attach import Found, LtspiceLibrary, _role, read_model
from ..safety import read_text
from . import library

LIBRARY = "KiSpice"
SYMBOLS = "kispice.kicad_sym"
MODELS = library.MODEL_FOLDER
STEP = 2.54
_FONT = "(effects (font (size 1.27 1.27))%s)"
_OUTPUTS = re.compile(r"(V?OUT|O|Q|SW|LX|PH|PG|PGOOD|FLAG|FAULT)[AB\d_+-]*$", re.I)
_TOP = re.compile(r"(V\+|\+V|VCC|VDD|VS\+|VPOS|VIN|IN)$", re.I)
_BOTTOM = re.compile(r"(V-|-V|VEE|VSS|VS-|VNEG|GND|AGND|PGND|COM|EP|0)$", re.I)


class SymbolProblem(ValueError):
    """The part cannot become a symbol. The text is for the user."""


class Leg(NamedTuple):
    """A pin of the new symbol. node is the name of the pin in the model."""

    number: str
    name: str
    node: str
    side: str
    place: int
    kind: str


def add_part(folder: Path, ltspice: LtspiceLibrary, name: str = "", file: str = "", symbol: str = "", ref: str = "") -> Dict[str, Any]:
    """Put a model into the project as a symbol. Give the name of an LTspice model, or a model file (and the name when it holds more than one).

    ref gives the letters of the references that KiCad makes for the symbol, for example FB. A file with S-parameters also needs them, see read_model().
    """
    folder = Path(folder)
    entry = None
    if file:
        path = Path(file).expanduser()
        found = read_model(path if path.is_absolute() else folder / path, name, ref=ref)
    else:
        found = ltspice.find(name)
        index = ltspice.index()
        entry = index.get(name) if index else None
    if found.problem:
        raise SymbolProblem(found.problem)
    drawing = symbol or (entry.symbol if entry else None)
    shape, fields, legs = describe(found, library.read_asy(drawing) if drawing else None)
    safe = re.sub(r"[^\w.+-]+", "_", found.name).strip("_") or "part"
    inside = safe.replace(".", "_")  # ngspice cuts the name of a subcircuit at a dot
    models = folder / MODELS
    models.mkdir(exist_ok=True)
    model = models / (safe + ".lib")
    source = " ".join(Path(found.path).name.split())
    head = ["%s for ngspice, translated by KiSpice from %s." % (found.name, source), "The license of the original model applies to this file."] + found.notes
    # A name can hold a line break, and the text after it would be a command.
    write_file(model, "\n".join(["* " + " ".join(text.split()) for text in head] + found.block.renamed(inside)) + "\n")
    fields = dict({"Sim.Library": "${KIPRJMOD}/%s/%s" % (MODELS, model.name), "Sim.Name": inside}, **fields)
    text = draw(safe, shape, legs, fields, entry.description if entry else "Model from %s" % source, letters_of(ref))
    _put_symbol(folder / SYMBOLS, safe, text)
    nickname, changed = _put_table(folder / "sym-lib-table")
    files = [model, folder / SYMBOLS] + ([folder / "sym-lib-table"] if changed else [])
    return {"symbol": "%s:%s" % (nickname, safe), "pins": [{"number": g.number, "name": g.name, "model": g.node} for g in legs],
            "files": [str(f.relative_to(folder)) for f in files], "notes": list(found.notes), "new_library": changed}


# ---- pins ------------------------------------------------------------------------------------------------------------------------

def describe(found: Found, asy: Optional[library.Symbol] = None) -> Tuple[str, Dict[str, str], List[Leg]]:
    """Return the shape, the simulation fields and the pins of the new symbol."""
    first = found.block.lines[0]
    if found.letter == "X":
        nodes = library.parse_subckt(next(ln for ln in found.block.lines if ln.lower().startswith(".subckt")))[1]
        fields = {"Sim.Device": "SUBCKT"}
        names = list(found.pins)
        roles = [_role(n) for n in names]
        if len(names) == 5 and sorted(roles) == sorted(["+", "-", "V+", "V-", "O"]):
            kinds = {"+": "input", "-": "input", "V+": "power_in", "V-": "power_in", "O": "output"}
            shown = {"+": "+", "-": "-", "O": "~"}  # the triangle has no space for longer names
            return "opamp", _with_pins(fields, nodes), [Leg(str(i + 1), shown.get(roles[i], n), nodes[i], roles[i], i, kinds[roles[i]]) for i, n in enumerate(names)]
        legs = [Leg(str(i + 1), n, nodes[i], *_side(n, i, len(names)), "passive") for i, n in enumerate(names)]
        drawn = asy.pins if asy else []  # in SPICE order
        if len(drawn) == len(names):
            legs = [g._replace(side=p.side, place=p.y if p.side in ("left", "right") else p.x) for g, p in zip(legs, drawn)]
        return "box", _with_pins(fields, nodes), legs
    mtype = library.parse_model(next(ln for ln in found.block.lines if ln.lower().startswith(".model %s" % found.block.name.lower())))[1].lower() if found.block.lines else ""
    text = " ".join(found.block.lines).lower()
    if found.letter == "D":
        return "D", {"Sim.Device": "D", "Sim.Pins": "1=K 2=A"}, [Leg("1", "K", "K", "left", 0, "passive"), Leg("2", "A", "A", "right", 0, "passive")]
    if found.letter == "Q":
        kind = "NPN" if mtype == "npn" else "PNP"
        return kind, {"Sim.Device": kind, "Sim.Pins": "1=C 2=B 3=E"}, [Leg("1", "C", "C", "top", 0, "passive"), Leg("2", "B", "B", "left", 0, "input"), Leg("3", "E", "E", "bottom", 0, "passive")]
    if found.letter in ("M", "J"):
        negative = mtype in ("pmos", "pjf") or (mtype == "vdmos" and re.search(r"\bpchan\b", text) is not None)
        kind = ("P" if negative else "N") + ("MOS" if found.letter == "M" else "JFET")
        fields = {"Sim.Device": kind, "Sim.Pins": "1=D 2=G 3=S"}
        if mtype == "vdmos":
            fields["Sim.Type"] = "VDMOS"
        return kind, fields, [Leg("1", "D", "D", "top", 0, "passive"), Leg("2", "G", "G", "left", 0, "input"), Leg("3", "S", "S", "bottom", 0, "passive")]
    raise SymbolProblem("KiSpice cannot draw a part from this model: %s" % first[:60])


def _with_pins(fields: Dict[str, str], nodes: Sequence[str]) -> Dict[str, str]:
    return dict(fields, **{"Sim.Pins": " ".join("%d=%s" % (i + 1, n) for i, n in enumerate(nodes))})


def _side(name: str, i: int, count: int) -> Tuple[str, int]:
    """Choose a side for a pin of a model without a drawing."""
    if count > 3 and _TOP.match(name) and not name.upper().endswith("IN"):
        return "top", i
    if _BOTTOM.match(name):
        return "bottom", i
    if _OUTPUTS.match(name):
        return "right", i
    if all(c.isdigit() for c in name) and i >= (count + 1) // 2:
        return "right", i
    return "left", i


# ---- drawing (mm, y goes up) -----------------------------------------------------------------------------------------------------

def _xy(points: Sequence[Tuple[float, float]]) -> str:
    return " ".join("(xy %g %g)" % p for p in points)


def _line(*points: Tuple[float, float], fill: str = "none") -> str:
    return "(polyline (pts %s) (stroke (width 0.254) (type default)) (fill (type %s)))" % (_xy(points), fill)


def _pin(leg: Leg, x: float, y: float, turn: int, length: float) -> str:
    return "(pin %s line (at %g %g %d) (length %g) (name %s %s) (number %s %s))" % (leg.kind, x, y, turn, length, quote(leg.name), _FONT % "", quote(leg.number), _FONT % "")


_ARROWS = {
    "NPN": [(1.27, -1.778), (1.778, -1.27), (2.286, -2.286), (1.27, -1.778)], "PNP": [(2.286, -1.778), (1.778, -2.286), (1.27, -1.27), (2.286, -1.778)],
    "NMOS": [(1.016, 0.0), (2.032, 0.381), (2.032, -0.381), (1.016, 0.0)], "PMOS": [(2.286, 0.0), (1.27, 0.381), (1.27, -0.381), (2.286, 0.0)],
    "NJFET": [(0.127, 0.0), (-0.889, 0.381), (-0.889, -0.381), (0.127, 0.0)], "PJFET": [(-1.016, 0.0), (0.0, 0.381), (0.0, -0.381), (-1.016, 0.0)],
}


def _picture(shape: str, legs: Sequence[Leg]) -> Tuple[List[str], List[str], float, float, bool]:
    """Return the lines, the pins, the top of the body, its right side, and True when the pin names are visible."""
    if shape == "D":
        lines = [_line((-1.27, 1.27), (-1.27, -1.27)), _line((1.27, 1.27), (1.27, -1.27), (-1.27, 0.0), (1.27, 1.27)), _line((1.27, 0.0), (-1.27, 0.0))]
        return lines, [_pin(legs[0], -3.81, 0, 0, 2.54), _pin(legs[1], 3.81, 0, 180, 2.54)], 1.27, 1.27, False
    if shape in _ARROWS:
        if shape in ("NPN", "PNP"):
            lines = [_line((0.635, 1.905), (0.635, -1.905)), _line((0.635, 0.635), (2.54, 2.54)), _line((0.635, -0.635), (2.54, -2.54))]
        elif shape in ("NMOS", "PMOS"):
            lines = [_line((0.254, 1.905), (0.254, -1.905)), _line((0.762, 2.286), (0.762, 1.27)), _line((0.762, 0.508), (0.762, -0.508)), _line((0.762, -1.27), (0.762, -2.286)),
                     _line((0.762, 1.778), (2.54, 1.778), (2.54, 2.54)), _line((0.762, -1.778), (2.54, -1.778), (2.54, -2.54)), _line((0.762, 0.0), (2.54, 0.0), (2.54, -1.778))]
        else:
            lines = [_line((0.254, 1.905), (0.254, -1.905)), _line((0.254, 1.27), (2.54, 1.27), (2.54, 2.54)), _line((0.254, -1.27), (2.54, -1.27), (2.54, -2.54))]
        lines.append(_line(*_ARROWS[shape], fill="outline"))
        reach = 5.715 if shape in ("NPN", "PNP") else 5.334
        return lines, [_pin(legs[0], 2.54, 5.08, 270, 2.54), _pin(legs[1], -5.08, 0, 0, reach), _pin(legs[2], 2.54, -5.08, 90, 2.54)], 2.54, 3.81, False
    if shape == "opamp":
        at = {"+": (-7.62, 2.54, 0, 2.54), "-": (-7.62, -2.54, 0, 2.54), "V+": (-2.54, 7.62, 270, 3.81), "V-": (-2.54, -7.62, 90, 3.81), "O": (7.62, 0, 180, 2.54)}
        return [_line((5.08, 0.0), (-5.08, 5.08), (-5.08, -5.08), (5.08, 0.0), fill="background")], [_pin(g, *at[g.side]) for g in legs], 5.08, 2.54, True
    return _box(legs)


def _box(legs: Sequence[Leg]) -> Tuple[List[str], List[str], float, float, bool]:
    sides: Dict[str, List[Leg]] = {s: sorted((g for g in legs if g.side == s), key=lambda g: g.place) for s in ("left", "right", "top", "bottom")}

    def longest(*names: str) -> int:
        return max([len(g.name) for s in names for g in sides[s]] or [0])

    def steps(mm: float) -> int:
        return int(mm / STEP + 0.999)

    rows, columns = max(len(sides["left"]), len(sides["right"])), max(len(sides["top"]), len(sides["bottom"]))
    half_width = STEP * max(2, steps((longest("left") + longest("right")) * 1.1 / 2 + 1.5), (columns + 2) // 2)
    upper, lower = (steps(longest(s) * 1.1 + 1.0) if sides[s] else 0 for s in ("top", "bottom"))
    top, bottom = STEP * ((rows - 1) // 2 + 1 + upper), -STEP * (rows - 1 - (rows - 1) // 2 + 1 + lower)
    pins = []
    for i, g in enumerate(sides["left"]):
        pins.append(_pin(g, -half_width - STEP, STEP * ((rows - 1) // 2 - i), 0, STEP))
    for i, g in enumerate(sides["right"]):
        pins.append(_pin(g, half_width + STEP, STEP * ((rows - 1) // 2 - i), 180, STEP))
    for i, g in enumerate(sides["top"]):
        pins.append(_pin(g, STEP * (i - (len(sides["top"]) - 1) // 2), top + STEP, 270, STEP))
    for i, g in enumerate(sides["bottom"]):
        pins.append(_pin(g, STEP * (i - (len(sides["bottom"]) - 1) // 2), bottom - STEP, 90, STEP))
    body = "(rectangle (start %g %g) (end %g %g) (stroke (width 0.254) (type default)) (fill (type background)))" % (-half_width, top, half_width, bottom)
    return [body], pins, top, half_width, True


def draw(name: str, shape: str, legs: Sequence[Leg], fields: Dict[str, str], description: str, letter: str = "") -> str:
    """Return the text of the symbol. letter is the start of its references. Without one, the shape decides."""
    lines, pins, top, right, names = _picture(shape, legs)
    letter = letter or {"D": "D", "NPN": "Q", "PNP": "Q", "NMOS": "Q", "PMOS": "Q", "NJFET": "Q", "PJFET": "Q"}.get(shape, "U")
    rows = [("Reference", letter, right, top + STEP, False), ("Value", name, right, top + STEP / 4, False)] if shape in ("box", "opamp") else [
        ("Reference", letter, right + 1.27, 1.27, False), ("Value", name, right + 1.27, -1.27, False)]
    if shape == "D":
        rows = [("Reference", letter, -1.27, 2.54, False), ("Value", name, -1.27, -2.54, False)]
    rows += [("Footprint", "", 0.0, 0.0, True), ("Datasheet", "", 0.0, 0.0, True), ("Description", description, 0.0, 0.0, True)]
    rows += [(key, text, 0.0, 0.0, True) for key, text in fields.items()]
    out = ["\t(symbol %s" % quote(name)]
    if not names:
        out.append("\t\t(pin_numbers (hide yes))")
    out.append("\t\t(pin_names (offset %s)%s)" % (("0.508", "") if names else ("0", " (hide yes)")))
    out += ["\t\t(exclude_from_sim no)", "\t\t(in_bom yes)", "\t\t(on_board yes)"]
    for key, text, x, y, hidden in rows:
        out.append("\t\t(property %s %s (at %g %g 0) %s)" % (quote(key), quote(text), round(x, 3), round(y, 3), _FONT % (" (hide yes)" if hidden else " (justify left)")))
    out.append("\t\t(symbol %s" % quote(name + "_0_1"))
    out += ["\t\t\t" + ln for ln in lines] + ["\t\t)", "\t\t(symbol %s" % quote(name + "_1_1")]
    out += ["\t\t\t" + ln for ln in pins] + ["\t\t)", "\t\t(embedded_fonts no)", "\t)"]
    return "\n".join(out)


# ---- files -----------------------------------------------------------------------------------------------------------------------

def _lists(text: str) -> Iterator[Tuple[int, int]]:
    """Yield the start and the end of each list inside the outer list."""
    depth, start, i = 0, 0, 0
    while i < len(text):
        c = text[i]
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
        elif c == "(":
            depth += 1
            if depth == 2:
                start = i
        elif c == ")":
            depth -= 1
            if depth == 1:
                yield start, i + 1
        i += 1


def _put_symbol(path: Path, name: str, text: str) -> None:
    """Add the symbol to the library file, or replace the symbol with the same name."""
    if not path.exists():
        write_file(path, '(kicad_symbol_lib\n\t(version 20241209)\n\t(generator "kispice")\n\t(generator_version "9.0")\n%s\n)\n' % text)
        return
    old = read_text(path)
    head = "(symbol %s" % quote(name)
    for start, end in _lists(old):
        if old.startswith(head, start) and old[start + len(head)] in " \t\r\n)":
            write_file(path, old[:start] + text.lstrip("\t") + old[end:])
            return
    place = old.rstrip().rfind(")")
    if place < 0:
        raise SymbolProblem("%s is not a symbol library." % path.name)
    write_file(path, old[:place].rstrip() + "\n" + text + "\n)\n")


def _put_table(path: Path) -> Tuple[str, bool]:
    """Add the library to the table of the project. Return its name, and True when the table changed."""
    uri = "${KIPRJMOD}/" + SYMBOLS
    old = read_text(path) if path.exists() else ""
    names = set()
    if old.strip():
        for row in children(parse(old), "lib"):
            if value(row, "uri") == uri:
                return str(value(row, "name")), False
            names.add(str(value(row, "name")))
    nickname = next(n for n in [LIBRARY] + ["%s%d" % (LIBRARY, i) for i in range(2, 99)] if n not in names)
    line = '  (lib (name "%s")(type "KiCad")(uri "%s")(options "")(descr "Parts with simulation models, made by KiSpice"))' % (nickname, uri)
    if old.strip():
        place = old.rstrip().rfind(")")
        write_file(path, old[:place].rstrip() + "\n" + line + "\n)\n")
    else:
        write_file(path, "(sym_lib_table\n  (version 7)\n%s\n)\n" % line)
    return nickname, True
