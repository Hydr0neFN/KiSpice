"""Read the SPICE netlist that kicad-cli exports, and give its parts back to the KiCad pins."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from ..ltspice.library import include_target
from ..safety import fault, join_lines, normalize, split_options
from .design import Component, Design

# Statements that hold other lines, and their last lines.
_BLOCKS = {".control": ".endc", ".if": ".endif", ".subckt": ".ends"}


@dataclass
class KicadPart:
    """One element line of the export. pins holds the KiCad pin number of each node, in SPICE order."""

    ref: str
    element: str
    pins: List[str]
    tail: str
    bare_diode: bool = False
    notes: List[str] = field(default_factory=list)


@dataclass
class KicadNetlist:
    parts: Dict[str, KicadPart] = field(default_factory=dict)
    models: List[str] = field(default_factory=list)  # .model lines, and .subckt blocks from a text of the schematic
    includes: List[str] = field(default_factory=list)
    params: List[str] = field(default_factory=list)
    options: List[str] = field(default_factory=list)
    couplings: List[str] = field(default_factory=list)
    analyses: List[str] = field(default_factory=list)
    other: List[str] = field(default_factory=list)
    dropped: List[str] = field(default_factory=list)  # what KiSpice leaves out, for the user
    files: List[Path] = field(default_factory=list)  # the model files of the schematic. A missing file counts too


def spice_net_name(net: str) -> str:
    """Return the node name that the KiCad exporter writes for a net."""
    s = re.sub(r"~\{([^{}]*)\}", r"~\1", normalize(net))
    s = re.sub(r"[_^]\{([^{}]*)\}", r"\1", s)
    s = re.sub(r"[%(),\[\]<>~ ]", "_", s)
    if s.endswith("/0") and not s.endswith("//0"):
        return "0"
    if s.lower() == "/gnd":
        return s[1:]
    if s.startswith("//"):
        s = "/root/" + s[2:]
    return s


def _pins(comp: Component, tokens: List[str]) -> List[str]:
    """Give each node token the pin of the part that is on this net."""
    free: Dict[str, List[str]] = {}
    for p in comp.pins.values():
        if p.net:
            free.setdefault(spice_net_name(p.net).lower(), []).append(p.number)
    out = []
    for t in tokens:
        options = free.get(t.lower(), [])
        out.append(options.pop(0) if len(options) > 1 else options[0] if options else "")
    return out


def no_package(models: List[str]) -> List[str]:
    """Return the names of the package values that an IBIS file does not have. KiCad 9 then writes -1 into the circuit, KiCad 10 refuses the file."""
    lines = {("rpin", "1", "pin"): "R_pkg", ("lpin", "die0", "1"): "L_pkg", ("cpin", "pin", "gnd"): "C_pkg"}
    found = {lines.get(tuple(t[:3])) for t in (line.lower().split() for line in models) if len(t) == 4 and t[3] == "-1.000000e+00"}
    return [name for name in lines.values() if name in found]


def read_netlist(path: Path, design: Design) -> KicadNetlist:
    """Read the exported netlist. Only parts with an explicit model are used."""
    out = KicadNetlist()
    explicit = {c.ref.lower(): c for c in design.components.values() if c.explicit_model()}
    refs = {c.ref.lower() for c in design.components.values()}
    blocks: List[str] = []
    for line in join_lines(normalize(path.read_text(encoding="utf-8", errors="replace"))):
        word = line.split(None, 1)[0].lower()
        if word in _BLOCKS and blocks[-1:] != [".control"]:
            blocks.append(word)
            if blocks == [word] and word != ".subckt":
                out.dropped.append("%s to %s" % (line, _BLOCKS[word]))
        if blocks:
            if blocks[0] == ".subckt":
                out.models.append(line)
            if word == _BLOCKS[blocks[-1]]:
                blocks.pop()
            continue
        if word[0] == ".":
            if word == ".model":
                out.models.append(line)
            elif word in (".include", ".incl", ".inc", ".lib"):
                out.includes.append(include_target(line))
            elif word in (".param", ".params", ".func"):
                out.params.append(line)
            elif word in (".option", ".options"):
                good, bad = split_options(line)
                out.options += [".options " + " ".join(good)] if good else []
                out.dropped += [".options " + " ".join(bad)] if bad else []
            elif word in (".ic", ".nodeset", ".temp", ".global"):
                out.options.append(line)
            elif word in (".tran", ".ac", ".dc", ".op", ".noise"):
                out.analyses.append(line)
            elif word not in (".title", ".end", ".save", ".probe", ".backanno"):
                out.dropped.append(line)
            continue
        tokens = line.split()
        name = tokens[0].lower()
        comp: Optional[Component] = explicit.get(name) or explicit.get(name[1:])
        if comp is None:
            if name not in refs and (name[0] == "k" or name[1:] not in refs):
                (out.dropped if fault(line) else out.couplings if name[0] == "k" else out.other).append(line)
            continue
        nets = {spice_net_name(p.net).lower() for p in comp.pins.values() if p.net}
        count = 0
        for t in tokens[1:]:
            if t.lower() not in nets or count >= len(comp.pins):
                break
            count += 1
        node_tokens = tokens[1:1 + count]
        pins = _pins(comp, node_tokens)
        notes: List[str] = []
        raw_seq = comp.fields.get("Spice_Node_Sequence", "").strip()
        if raw_seq and not comp.fields.get("Sim.Pins", "").strip():
            seq = raw_seq.split()
            if len(seq) < len(node_tokens):
                reused = [p for p in dict.fromkeys(pins) if p and pins.count(p) > 1]
                if reused:
                    pin = reused[0]
                    entries = "entry" if len(seq) == 1 else "entries"
                    times = "twice" if pins.count(pin) == 2 else "%d times" % pins.count(pin)
                    notes.append("%s: Spice_Node_Sequence has %d %s for %d model terminals; KiCad maps pin %s %s. Check the pin sequence." % (
                        comp.ref, len(seq), entries, len(node_tokens), pin, times))
        out.parts[comp.ref] = KicadPart(comp.ref, tokens[0], pins, _tail(line, 1 + count), notes=notes)
    return out


def _tail(line: str, skip: int) -> str:
    return line.split(None, skip)[skip] if len(line.split(None, skip)) > skip else ""
