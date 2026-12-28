"""The electrical design: components, pins and nets."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

_GROUND_LIKE = re.compile(r"(^|[/_+-])([A-Z]{0,4}GND[A-Z0-9]{0,4}|VSS[A-Z]?|0V|EARTH|COM)$", re.I)
_UNCONNECTED_NET = re.compile(r"^unconnected-\(.*\)$")
_RESERVED = {"time", "temper", "hertz", "gnd", "null", "pi", "e", "c", "i", "yes", "no", "true", "false", "all", "boltz", "echarge", "kelvin", "planck"}
_STOCK_SIM_DEVICES = frozenset({"D", "NPN", "PNP"})
_EXPLICIT_MODEL_FIELDS = ("Sim.Library", "Sim.Name", "Sim.Params", "Spice_Primitive", "Spice_Model", "Spice_Lib_File")


def letters_of(ref: str) -> str:
    """Return the letters of a reference, for example FB for FB12."""
    m = re.match(r"[^\d?]*", ref.strip())
    return (m.group() if m else "").upper()


@dataclass
class Pin:
    """A pin of a component."""

    ref: str
    number: str
    name: str
    type: str = "passive"
    net: Optional[str] = None
    unit: str = "A"

    @property
    def id(self) -> str:
        return "%s.%s" % (self.ref, self.number)


@dataclass
class Component:
    """A part of the schematic."""

    ref: str
    value: str
    lib: str = ""
    part: str = ""
    description: str = ""
    keywords: str = ""
    footprint: str = ""
    datasheet: str = ""
    fields: Dict[str, str] = field(default_factory=dict)
    dnp: bool = False
    exclude_from_sim: bool = False
    sheet: str = "/"
    uuids: List[str] = field(default_factory=list)
    pins: Dict[str, Pin] = field(default_factory=dict)
    units: List[Tuple[str, List[str]]] = field(default_factory=list)

    @property
    def prefix(self) -> str:
        return letters_of(self.ref)

    def set_units(self, units: List[Tuple[str, List[str]]]) -> None:
        """Take the units, each with its name and pin numbers. A pin of more than one unit belongs to the first."""
        self.units = units
        for name, numbers in reversed(units):
            for n in numbers:
                if n in self.pins:
                    self.pins[n].unit = name

    def explicit_model(self) -> bool:
        """Return True when the schematic gives this part a SPICE model."""
        f = self.fields
        if any(f.get(k, "").strip() for k in _EXPLICIT_MODEL_FIELDS):
            return True
        device = f.get("Sim.Device", "").strip().upper()
        return bool(device) and device not in _STOCK_SIM_DEVICES


@dataclass
class Design:
    """Components and nets of one schematic."""

    name: str
    components: Dict[str, Component] = field(default_factory=dict)
    nets: Dict[str, List[Pin]] = field(default_factory=dict)
    ground: Optional[str] = None
    earth: Optional[str] = None  # the net of the ground symbols. A label on this net gives it another name
    nodes: Dict[str, str] = field(default_factory=dict)
    source: str = "kicad"

    def pin(self, pin_id: str) -> Pin:
        """Return the pin with the id REF.NUMBER."""
        ref, _, number = pin_id.rpartition(".")
        comp = self.components.get(ref)
        if comp is None or number not in comp.pins:
            raise KeyError("no pin %s" % pin_id)
        return comp.pins[number]

    def find_pin(self, name: str) -> Optional[Pin]:
        """Return the pin for REF.NUMBER or REF.NAME, for example U1.8 or U1.VCC. A name that stands for more than one net gives None."""
        ref, _, key = name.rpartition(".")
        comp = self.components.get(ref)
        if comp is None:
            return None
        if key in comp.pins:
            return comp.pins[key]
        wanted = _plain(key)
        same = [p for p in comp.pins.values() if _plain(p.name) == wanted]
        return same[0] if len({p.net for p in same}) == 1 else None

    def resolve_net(self, name: str) -> str:
        """Return the net for a net name, a short net name or a pin id."""
        if name in self.nets:
            return name
        pin = self.find_pin(name)
        if pin is not None and pin.net:
            return pin.net
        if name in ("0", "GND") and self.ground:
            return self.ground
        low = name.lower()
        same = [n for n in self.nets if n.lower() == low]
        if len(same) == 1:
            return same[0]
        tail = [n for n in self.nets if n.rsplit("/", 1)[-1].lower() == low.lstrip("/")]
        if len(tail) == 1:
            return tail[0]
        raise KeyError(("more than one net matches %r: %s" % (name, ", ".join(sorted(tail)[:5]))) if tail else "no net %r" % name)

    def set_ground(self, name: Optional[str] = None) -> None:
        """Choose the reference net and give each net a node name."""
        self.ground = self.resolve_net(name) if name else choose_ground(self)
        self.nodes = make_nodes(self.nets, self.ground)

    def node(self, net: str) -> str:
        return self.nodes[net]

    def grounds(self) -> List[str]:
        """Return the nets whose names look like a ground."""
        return [n for n in self.nets if is_ground_name(n)]


def _plain(name: str) -> str:
    """Return a pin name without markup and in capitals: ~{RST} gives RST."""
    return re.sub(r"[~_^]?\{([^{}]*)\}", r"\1", name).strip().upper()


def is_ground_name(net: str) -> bool:
    """Return True for names such as GND, AGND, GNDA, VSS and 0V."""
    return net == "0" or bool(_GROUND_LIKE.search(net))


def is_unconnected_net(design: Design, net: str) -> bool:
    """Return True for KiCad's generated unconnected-(...) placeholder on a single-pin net."""
    return bool(_UNCONNECTED_NET.match(net)) and len(design.nets.get(net, ())) <= 1


def choose_ground(design: Design) -> Optional[str]:
    """Return the net that becomes node 0."""
    for exact in ("0", "GND", "/GND"):
        if exact in design.nets:
            return exact
    if design.earth:
        return design.earth
    found = design.grounds()
    if not found:
        return None
    return max(found, key=lambda n: (sum(p.type.startswith("power") for p in design.nets[n]), len(design.nets[n]), n))


def make_nodes(nets, ground: Optional[str]) -> Dict[str, str]:
    """Return one unique SPICE node name for each net. SPICE does not see upper and lower case as different."""
    out: Dict[str, str] = {}
    used: Set[str] = {"0"}
    for net in nets:
        if net == ground:
            out[net] = "0"
            continue
        s = net.lower().lstrip("/")
        s = re.sub(r"^net-\((.*)\)$", r"\1", s)
        s = re.sub(r"^unconnected-\((.*)\)$", r"nc_\1", s)
        s = re.sub(r"^\+(?=\w)", "p", s)
        s = re.sub(r"^-(?=\w)", "m", s)
        s = re.sub(r"[^a-z0-9_]+", "_", s).strip("_")[:48] or "net"
        if s[0].isdigit() or s in _RESERVED:
            s = "n" + s
        base, k = s, 2
        while s in used:
            s, k = "%s_%d" % (base, k), k + 1
        used.add(s)
        out[net] = s
    return out


def _text(node, tag: str) -> str:
    return (node.findtext(tag) or "").strip()


def load_xml(path: Path, name: str = "") -> Design:
    """Read the XML netlist of KiCad."""
    root = ET.parse(str(path)).getroot()
    design = Design(name or Path(path).stem)
    libparts: Dict[Tuple[str, str], ET.Element] = {}
    for lp in root.iterfind("libparts/libpart"):
        libparts[(lp.get("lib") or "", lp.get("part") or "")] = lp
    for c in root.iterfind("components/comp"):
        src = c.find("libsource")
        lib, part = (src.get("lib") or "", src.get("part") or "") if src is not None else ("", "")
        comp = Component(
            ref=c.get("ref") or "?", value=_text(c, "value"), lib=lib, part=part,
            description=_text(c, "description") or ((src.get("description") or "") if src is not None else ""),
            footprint=_text(c, "footprint"), datasheet=_text(c, "datasheet"),
        )
        for f in c.iterfind("fields/field"):
            comp.fields[f.get("name") or ""] = (f.text or "").strip()
        for p in c.iterfind("property"):
            key = p.get("name") or ""
            if key == "dnp" and "value" not in p.attrib:
                comp.dnp = True
            elif key == "ki_keywords":
                comp.keywords = p.get("value") or ""
            elif key.startswith(("Sim.", "Spice_")):
                comp.fields.setdefault(key, (p.get("value") or "").strip())
        if comp.fields.get("Spice_Netlist_Enabled", "").strip().upper() == "N":
            comp.exclude_from_sim = True
        sp = c.find("sheetpath")
        if sp is not None:
            comp.sheet = sp.get("names") or "/"
        comp.uuids = _text(c, "tstamps").split()
        lp = libparts.get((lib, part))
        if lp is not None:
            for p in lp.iterfind("pins/pin"):
                num = p.get("num") or ""
                comp.pins[num] = Pin(comp.ref, num, p.get("name") or "", p.get("type") or "passive")
        comp.set_units([(u.get("name") or "A", [p.get("num") or "" for p in u.iterfind("pins/pin")]) for u in c.iterfind("units/unit")])
        design.components[comp.ref] = comp
    for n in root.iterfind("nets/net"):
        net = n.get("name") or ("net-%s" % n.get("code"))
        pins = design.nets.setdefault(net, [])
        for d in n.iterfind("node"):
            ref, num = d.get("ref") or "", d.get("pin") or ""
            comp2 = design.components.get(ref)
            if comp2 is None:
                continue
            pin = comp2.pins.get(num)
            if pin is None:
                pin = comp2.pins[num] = Pin(ref, num, d.get("pinfunction") or "", d.get("pintype") or "passive")
            elif d.get("pintype"):
                pin.type = (d.get("pintype") or "").replace("+no_connect", "")
            pin.net = net
            pins.append(pin)
    design.set_ground()
    return design
