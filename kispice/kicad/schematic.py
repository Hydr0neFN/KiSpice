"""Pages of a KiCad schematic: pins, wires, labels and symbol boxes in sheet coordinates (mm)."""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from ..safety import Refused, guarded, refuse_network, trust
from . import network, sexpr
from .cli import file_stat
from .design import Component, Design
from .sexpr import child, children, flag, numbers, unescape, value

Point = Tuple[float, float]
_NO_UUID = "00000000-0000-0000-0000-000000000000"
_UNIT = re.compile(r".*_(\d+)_(\d+)$", re.S)


@dataclass
class LibPin:
    unit: int
    style: int
    number: str
    name: str
    x: float
    y: float
    angle: float
    length: float
    hidden: bool


@dataclass
class LibSymbol:
    pins: List[LibPin] = field(default_factory=list)
    shapes: List[Tuple[int, int, List[Point]]] = field(default_factory=list)
    power: bool = False
    local: bool = False  # a power symbol that names a net of its own sheet only
    unit_names: Dict[int, str] = field(default_factory=dict)

    def units(self) -> List[Tuple[str, List[str]]]:
        """Return the name and the pin numbers of each unit, as KiCad 10 writes them into its netlist: from left to right, then from top to bottom."""
        out = []
        for unit in range(1, max([1] + [p.unit for p in self.pins]) + 1):
            pins = sorted((p for p in self.pins if p.unit in (0, unit)), key=lambda p: (p.x, -p.y))
            out.append((self.unit_names.get(unit) or _letters(unit), list(dict.fromkeys(p.number for p in pins if p.number))))
        return out


@dataclass
class PlacedPin:
    ref: str
    number: str
    name: str
    x: float
    y: float
    hidden: bool = False
    net: Optional[str] = None


@dataclass
class PlacedSymbol:
    ref: str
    unit: int
    uuid: str
    lib_id: str
    value: str
    x: float
    y: float
    box: Tuple[float, float, float, float]
    power: bool = False
    dnp: bool = False
    exclude_from_sim: bool = False
    path: str = ""


@dataclass
class Wire:
    x1: float
    y1: float
    x2: float
    y2: float
    group: int = -1


@dataclass
class Label:
    kind: str  # local, global, hier, sheet, power
    text: str
    x: float
    y: float
    group: int = -1
    target: str = ""
    net: Optional[str] = None


@dataclass
class Block:
    """A sheet symbol without a circuit. KiCad 10 makes one of each LTspice symbol of the type BLOCK, also when the symbol is an IC with a model."""

    ref: str
    name: str  # the name of the symbol, from the name of the sheet file
    uuid: str
    box: Tuple[float, float, float, float]
    pins: List[Tuple[str, float, float]] = field(default_factory=list)
    dnp: bool = False
    exclude_from_sim: bool = False


@dataclass
class SheetBox:
    """A child sheet rectangle placed on a parent sheet, keyed by its full instance path."""

    name: str
    path: str
    box: Tuple[float, float, float, float]


@dataclass
class Page:
    """One sheet instance."""

    name: str
    path: str
    file: Path
    number: str = ""
    picture: str = ""  # the name that kicad-cli gives the SVG of this sheet
    symbols: List[PlacedSymbol] = field(default_factory=list)
    pins: List[PlacedPin] = field(default_factory=list)
    wires: List[Wire] = field(default_factory=list)
    labels: List[Label] = field(default_factory=list)
    powers: List[Label] = field(default_factory=list)  # the pins of the power symbols
    blocks: List[Block] = field(default_factory=list)
    sheets: List[SheetBox] = field(default_factory=list)
    junctions: List[Point] = field(default_factory=list)
    texts: List[str] = field(default_factory=list)
    group_nets: List[Optional[str]] = field(default_factory=list)
    instance: str = ""  # the LTspice name of its sheet symbol, for a sheet that comes from LTspice
    suffix: str = ""  # KiCad adds it to the LTspice name of each part on the sheet


def _r(v: float) -> float:
    return round(v, 4)


def _place(px: float, py: float, at: List[float], mirror: Optional[str]) -> Point:
    """Move a library point (y up) to the sheet (y down)."""
    x, y = px, -py
    for _ in range(int(round((at[2] if len(at) > 2 else 0) / 90.0)) % 4):
        x, y = y, -x
    if mirror == "x":
        y = -y
    elif mirror == "y":
        x = -x
    return (_r(at[0] + x), _r(at[1] + y))


def _letters(unit: int) -> str:
    """Return A for 1, Z for 26 and AA for 27."""
    text = ""
    while unit > 0:
        unit, rest = divmod(unit - 1, 26)
        text = chr(65 + rest) + text
    return text


def _read_lib(node: List[Any]) -> LibSymbol:
    power = child(node, "power")
    out = LibSymbol(power=power is not None, local="local" in (power or []))
    for part in children(node, "symbol"):
        m = _UNIT.match(part[1])
        unit, style = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
        if value(part, "unit_name"):
            out.unit_names[unit] = value(part, "unit_name", "")
        for p in children(part, "pin"):
            at = numbers(child(p, "at")) + [0.0, 0.0, 0.0]
            length = numbers(child(p, "length"))
            out.pins.append(LibPin(unit, style, value(p, "number", ""), value(p, "name", ""), at[0], at[1], at[2], length[0] if length else 0.0,
                                   flag(p, "hide")))
        for key in ("rectangle", "polyline", "circle", "arc", "bezier"):
            for g in children(part, key):
                pts: List[Point] = []
                for k in ("start", "mid", "end"):
                    n = numbers(child(g, k))
                    if len(n) >= 2:
                        pts.append((n[0], n[1]))
                for xy in children(child(g, "pts") or [], "xy"):
                    n = numbers(xy)
                    pts.append((n[0], n[1]))
                center, radius = numbers(child(g, "center")), numbers(child(g, "radius"))
                if key == "circle" and len(center) >= 2 and radius:
                    pts += [(center[0] - radius[0], center[1] - radius[0]), (center[0] + radius[0], center[1] + radius[0])]
                if pts:
                    out.shapes.append((unit, style, pts))
    return out


def _box(points: Iterable[Point], pad: float = 0.0) -> Tuple[float, float, float, float]:
    pts = list(points)
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (_r(min(xs) - pad), _r(min(ys) - pad), _r(max(xs) + pad), _r(max(ys) + pad))


class Schematic:
    """All pages of a schematic. settings is what project_settings() returned."""

    def __init__(self, root: Path, settings: Optional[Dict[str, Any]] = None):
        self.root = Path(root).resolve()
        self.pages: List[Page] = []
        self.files: List[Path] = []
        self.marks: Dict[Path, Optional[Tuple[int, int]]] = {}
        self.warnings: List[str] = []
        self._trees: Dict[Path, List[Any]] = {}
        self._libs: Dict[Path, Dict[str, LibSymbol]] = {}
        self._symbols: Dict[str, LibSymbol] = {}  # by the uuid of the placed symbol
        self._added: List[Component] = []
        settings = project_settings(self.root) if settings is None else settings
        variants = settings.get("schematic", {}).get("variants") if isinstance(settings.get("schematic"), dict) else None
        if isinstance(variants, list):
            variant_names = [str(v.get("name", "")).strip() if isinstance(v, dict) else str(v).strip() for v in variants]
            variant_names = [n for n in variant_names if n]
            if variant_names:
                self.warnings.append("This project defines design variants (%s). KiSpice simulates the default variant only." % ", ".join(variant_names))
        self._names = network.Names(self.root.parent, settings)
        tree = self._tree(self.root)
        self._old_instances = {
            p[1]: (value(p, "reference", "?"), int(value(p, "unit", "1")))
            for p in children(child(tree, "symbol_instances") or [], "path")
        }
        for i, (file, name, uuid) in enumerate(self._tops(settings)):
            tree = self._tree(file)
            numbers_ = {p[1]: value(p, "page", "") for p in children(child(tree, "sheet_instances") or [], "path")}
            self._load(file, "/" + (uuid or value(tree, "uuid", "")), "/%s/" % name if name else "/", numbers_.get("/", str(i + 1)), 0, file.stem)
        for page in self.pages:
            _group_wires(page)

    @property
    def trees(self) -> List[List[Any]]:
        """Return what is in each of the files."""
        return list(self._trees.values())

    def _tops(self, settings: Dict[str, Any]) -> List[Tuple[Path, str, str]]:
        """Return the file, the name and the uuid of each top-level sheet. Only a schematic with more than one uses the names, as KiCad does."""
        tops = top_sheets(self.root.parent, settings)
        return tops if len(tops) > 1 and any(t[0] == self.root for t in tops) else [(self.root, "", "")]

    def _tree(self, path: Path) -> List[Any]:
        if path not in self._trees:
            # Take the mark before reading so a save during reload is noticed.
            self.marks[path] = file_stat(path)
            tree = network.read_tree(path)
            if not tree or tree[0] != "kicad_sch":
                raise ValueError("%s is not a KiCad schematic" % path.name)
            self._names.add(tree)
            self._trees[path] = tree
            self.files.append(path)
            self._libs[path] = {s[1]: _read_lib(s) for s in children(child(tree, "lib_symbols") or [], "symbol")}
        return self._trees[path]

    def _instance(self, sym: List[Any], path: str) -> Optional[Tuple[str, int]]:
        for project in children(child(sym, "instances") or [], "project"):
            for p in children(project, "path"):
                if p[1] == path:
                    return value(p, "reference", "?"), int(value(p, "unit", "1"))
        return self._old_instances.get("/" + "/".join((path + "/" + value(sym, "uuid", "")).split("/")[2:]))

    def _load(self, file: Path, path: str, name: str, number: str, depth: int, picture: str, suffix: str = "", instance: str = "") -> None:
        tree, libs = self._tree(file), self._libs[file]
        page = Page(name, path, file, number, picture, instance=instance, suffix=suffix)
        self.pages.append(page)
        for s in children(tree, "symbol"):
            lib = value(s, "lib_name") or value(s, "lib_id", "")
            at, mirror = numbers(child(s, "at")), value(s, "mirror")
            props = {p[1]: p[2] for p in children(s, "property") if len(p) > 2}
            style = int(value(s, "body_style") or value(s, "convert") or 1)
            found = self._instance(s, path)
            ref, unit = found if found else (props.get("Reference", "?"), int(value(s, "unit", "1")))
            symbol = self._symbols[value(s, "uuid", "")] = libs.get(lib) or LibSymbol()
            outline, ends = [], []
            for p in symbol.pins:
                if p.unit in (0, unit) and p.style in (0, style):
                    x, y = _place(p.x, p.y, at, mirror)
                    ends.append((x, y))
                    page.pins.append(PlacedPin(ref, p.number, p.name, x, y, p.hidden))
                    if symbol.power and not symbol.local:
                        page.powers.append(Label("power", props.get("Value", ""), x, y))
            for u, st, pts in symbol.shapes:
                if u in (0, unit) and st in (0, style):
                    outline += [_place(px, py, at, mirror) for px, py in pts]
            box = _box(outline or ends or [(at[0], at[1])], 0.0 if outline else 0.6)
            page.symbols.append(PlacedSymbol(ref, unit, value(s, "uuid", ""), value(s, "lib_id", ""), props.get("Value", ""), at[0], at[1], box,
                                             symbol.power, flag(s, "dnp"), flag(s, "exclude_from_sim"), path))
        for w in children(tree, "wire"):
            pts = [numbers(q) for q in children(child(w, "pts") or [], "xy")]
            for a, b in zip(pts, pts[1:]):
                page.wires.append(Wire(_r(a[0]), _r(a[1]), _r(b[0]), _r(b[1])))
        for key, kind in (("label", "local"), ("global_label", "global"), ("hierarchical_label", "hier")):
            for l in children(tree, key):
                at = numbers(child(l, "at"))
                page.labels.append(Label(kind, unescape(l[1]), _r(at[0]), _r(at[1])))
        for j in children(tree, "junction"):
            at = numbers(child(j, "at"))
            page.junctions.append((_r(at[0]), _r(at[1])))
        for key in ("text", "text_box"):
            page.texts += [unescape(t[1]) for t in children(tree, key) if not flag(t, "exclude_from_sim")]
        for sh in children(tree, "sheet"):
            props = {p[1]: p[2] for p in children(sh, "property") if len(p) > 2}
            names = network.sheet_files(tree, sh)
            sub = props.get("Sheetfile") or props.get("Sheet file") or next(iter(names), None)
            title = unescape(props.get("Sheetname") or props.get("Sheet name") or "sheet")
            sub_path = path + "/" + value(sh, "uuid", "")
            pins = [(unescape(p[1]), numbers(child(p, "at"))) for p in children(sh, "pin")]
            if len(names) > 1 and guarded():
                raise Refused("The sheet %s%s has more than one file name: %s. KiCad can open another one than KiSpice, so KiSpice does not start it." % (name, title, ", ".join(names)))
            if sub:
                self._names.check(sub)
                sub = self._names.path(sub)
            target = (file.parent / sub.replace("\\", "/")).resolve() if sub else None
            instance = props.get("LT_InstName", "")  # KiCad gives it to a sheet that comes from LTspice
            if instance and target is not None and target.exists() and self._is_empty(target):
                at, size = numbers(child(sh, "at")), numbers(child(sh, "size"))
                page.blocks.append(Block(instance.upper() + suffix, target.stem, value(sh, "uuid", ""), _box([(at[0], at[1]), (at[0] + size[0], at[1] + size[1])]),
                                         [(text, _r(xy[0]), _r(xy[1])) for text, xy in pins], flag(sh, "dnp"), flag(sh, "exclude_from_sim")))
                continue
            for text, xy in pins:
                page.labels.append(Label("sheet", text, _r(xy[0]), _r(xy[1]), target=sub_path))
            if target is None or not target.exists():
                self.warnings.append("Sheet file %s is missing (sheet %s%s)." % (sub, name, title))
                continue
            if depth > 30:
                raise ValueError("the sheet hierarchy is recursive at %s" % target.name)
            sub_number = ""
            for project in children(child(sh, "instances") or [], "project"):
                for p in children(project, "path"):
                    if p[1] == path:
                        sub_number = value(p, "page", "")
            self._load(target, sub_path, name + title + "/", sub_number, depth + 1, "%s-%s" % (picture, title),
                       suffix + ("_" + instance if instance else ""), instance)
            at_node, size_node = child(sh, "at"), child(sh, "size")
            if at_node is not None and size_node is not None:
                at, size = numbers(at_node), numbers(size_node)
                page.sheets.append(SheetBox(title, sub_path, _box([(at[0], at[1]), (at[0] + size[0], at[1] + size[1])])))

    def _is_empty(self, file: Path) -> bool:
        tree = self._tree(file)
        return not any(child(tree, key) for key in ("symbol", "sheet", "wire", "label", "global_label", "hierarchical_label"))

    def add_part(self, page: Page, block: Block, comp: Component, numbers_: List[str]) -> None:
        """Show a block as a part. numbers_ are the pin numbers in the order of the pins of the block. Do this before attach()."""
        x1, y1, x2, y2 = block.box
        page.symbols.append(PlacedSymbol(comp.ref, 1, block.uuid, "%s:%s" % (comp.lib, comp.part), comp.value, _r((x1 + x2) / 2), _r((y1 + y2) / 2), block.box,
                                         dnp=block.dnp, exclude_from_sim=block.exclude_from_sim, path=page.path))
        page.pins += [PlacedPin(comp.ref, number, text, x, y) for number, (text, x, y) in zip(numbers_, block.pins)]
        self._added.append(comp)

    def attach(self, design: Design) -> None:
        """Give each pin and each wire group its net."""
        net_of = {(p.ref, p.number): net for net, pins in design.nets.items() for p in pins}
        for page in self.pages:
            for pin in page.pins:
                pin.net = net_of.get((pin.ref, pin.number))
        design.components.update((c.ref, c) for c in self._added)
        _name_groups(self.pages, design, {c.ref for c in self._added})
        if self._added or design.earth not in (None, design.ground):
            design.set_ground()
        by_uuid = {u: c for c in design.components.values() for u in c.uuids}
        for page in self.pages:
            for s in page.symbols:
                comp = design.components.get(s.ref) or by_uuid.get(s.uuid)
                if comp is not None:
                    comp.dnp = comp.dnp or s.dnp
                    comp.exclude_from_sim = comp.exclude_from_sim or s.exclude_from_sim
                    if not comp.units:  # the netlist of KiCad 9 does not have them
                        comp.set_units(self._symbols[s.uuid].units())


class _Points:
    """Points of a page with fast lookup along horizontal and vertical lines."""

    def __init__(self, points: Iterable[Point]):
        self.all = sorted(set(points))
        self.rows: Dict[float, List[float]] = {}
        self.cols: Dict[float, List[float]] = {}
        for x, y in self.all:
            self.rows.setdefault(y, []).append(x)
            self.cols.setdefault(x, []).append(y)
        for table in (self.rows, self.cols):
            for v in table.values():
                v.sort()

    def on(self, w: Wire) -> List[Point]:
        eps = 1e-3
        if w.y1 == w.y2:
            row = self.rows.get(w.y1, [])
            lo, hi = min(w.x1, w.x2) - eps, max(w.x1, w.x2) + eps
            return [(x, w.y1) for x in row[bisect_left(row, lo):bisect_right(row, hi)]]
        if w.x1 == w.x2:
            col = self.cols.get(w.x1, [])
            lo, hi = min(w.y1, w.y2) - eps, max(w.y1, w.y2) + eps
            return [(w.x1, y) for y in col[bisect_left(col, lo):bisect_right(col, hi)]]
        x1, x2, y1, y2 = min(w.x1, w.x2) - eps, max(w.x1, w.x2) + eps, min(w.y1, w.y2) - eps, max(w.y1, w.y2) + eps
        return [(x, y) for x, y in self.all if x1 <= x <= x2 and y1 <= y <= y2
                and abs((w.x2 - w.x1) * (y - w.y1) - (w.y2 - w.y1) * (x - w.x1)) < 1e-2]


def _group_wires(page: Page) -> None:
    """Join the wires that touch. Two wires that only cross stay apart."""
    parent = list(range(len(page.wires)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    ends = [(w.x1, w.y1) for w in page.wires] + [(w.x2, w.y2) for w in page.wires] + page.junctions
    points = _Points(ends)
    owner: Dict[Point, int] = {}
    for i, w in enumerate(page.wires):
        for p in points.on(w):
            if p in owner:
                parent[find(i)] = find(owner[p])
            else:
                owner[p] = i
    ids: Dict[int, int] = {}
    for i, w in enumerate(page.wires):
        w.group = ids.setdefault(find(i), len(ids))
    page.group_nets = [None] * len(ids)
    named = page.labels + page.powers
    labels = _Points([(l.x, l.y) for l in named])
    at: Dict[Point, List[Label]] = {}
    for l in named:
        at.setdefault((l.x, l.y), []).append(l)
    for w in page.wires:
        for p in labels.on(w):
            for l in at[p]:
                l.group = w.group


def _name_groups(pages: List[Page], design: Design, added: Set[str]) -> None:
    """Give each wire group its net. The netlist of KiCad does not know the parts in added: their pins get the net of the wires and labels, or a new one."""
    parent: Dict[Any, Any] = {}

    def find(k: Any) -> Any:
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    nets: Dict[Any, str] = {}
    names: List[Tuple[bool, Any, str]] = []  # of the labels: is it local, its key, the net name that it gives
    for n, page in enumerate(pages):
        placed = _Points([(p.x, p.y) for p in page.pins if p.net])
        net_at = {(p.x, p.y): p.net for p in page.pins if p.net}
        for w in page.wires:
            for p in placed.on(w):
                nets.setdefault(("g", n, w.group), net_at[p])
        own = _Points([(p.x, p.y) for p in page.pins if p.ref in added])
        for w in page.wires if added else []:
            for p in own.on(w):
                parent[find(("p", n, p))] = find(("g", n, w.group))
        for p in own.all:
            if p in net_at:
                nets.setdefault(("p", n, p), net_at[p])
        for l in page.labels + page.powers:
            key = {"local": ("l", page.path, l.text), "hier": ("h", page.path, l.text), "sheet": ("h", l.target, l.text)}.get(l.kind, ("x", l.text))
            names.append((l.kind in ("local", "hier", "sheet"), key, l.text if key[0] == "x" else page.name + l.text))
            if l.group >= 0:
                parent[find(("g", n, l.group))] = find(key)
            elif (l.x, l.y) in net_at:
                nets.setdefault(key, net_at[(l.x, l.y)])
            elif (l.x, l.y) in own.all:
                parent[find(("p", n, (l.x, l.y)))] = find(key)
    resolved: Dict[Any, str] = {}
    for key, net in nets.items():
        resolved.setdefault(find(key), net)
    if added:
        _name_added(pages, design, added, find, names, resolved)
    design.earth = next((resolved[find(key)] for key in (("x", "0"), ("x", "GND")) if find(key) in resolved), None)
    for n, page in enumerate(pages):
        for g in range(len(page.group_nets)):
            page.group_nets[g] = nets.get(("g", n, g)) or resolved.get(find(("g", n, g)))
        at = {(p.x, p.y): p.net for p in page.pins if p.net}
        for l in page.labels:
            if l.group >= 0 and page.group_nets[l.group] is None:
                full = l.text if l.kind == "global" else page.name + l.text
                if full in design.nets:
                    page.group_nets[l.group] = full
            l.net = page.group_nets[l.group] if l.group >= 0 else at.get((l.x, l.y))


def _name_added(pages: List[Page], design: Design, added: Set[str], find: Callable[[Any], Any], names: List[Tuple[bool, Any, str]], resolved: Dict[Any, str]) -> None:
    """Give the pins of the added parts their nets. A net that only such pins use is not in the netlist of KiCad: name it as KiCad does."""
    groups: Dict[Any, List[PlacedPin]] = {}
    for n, page in enumerate(pages):
        for p in page.pins:
            if p.ref in added:
                groups.setdefault(find(("p", n, (p.x, p.y))), []).append(p)
    labels: Dict[Any, str] = {}
    for _, key, text in sorted(names, key=lambda item: item[0]):  # the global ones first
        labels.setdefault(find(key), text)
    for root, pins in groups.items():
        if root not in resolved:
            p = min(pins, key=lambda q: (len(q.ref), q.ref, q.number))
            net = labels.get(root) or ("Net-(%s-%s)" % (p.ref, p.name) if len(pins) > 1 else "unconnected-(%s-%s-Pad%s)" % (p.ref, p.name, p.number))
            while net in design.nets:
                net += "_"
            resolved[root] = net
        for p in pins:
            pin = design.components[p.ref].pins[p.number]
            pin.net = p.net = resolved[root]
            design.nets.setdefault(p.net, []).append(pin)


def page_svg(svg_dir: Path, page: Page) -> Optional[Path]:
    """Return the SVG that kicad-cli made for a page."""
    direct = svg_dir / (page.picture.replace("/", "_") + ".svg")
    if direct.exists():
        return direct
    clean = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    wanted = clean(page.picture)
    for f in sorted(svg_dir.glob("*.svg")):
        if not f.name.startswith("._") and clean(f.stem) == wanted:
            return f
    return None


def project_settings(root: Path) -> Dict[str, Any]:
    """Return the settings in the project file that change what kicad-cli writes for a schematic."""
    try:
        data = network.read_settings(root)
        return {key: data[key] for key in ("schematic", "text_variables") if key in data}
    except (OSError, ValueError, TypeError):
        return {}


def top_sheets(folder: Path, settings: Dict[str, Any]) -> List[Tuple[Path, str, str]]:
    """Return the file, the name and the uuid of each top-level sheet in the project settings. KiCad 10 can have more than one."""
    try:
        raw_sheets = settings["schematic"]["top_level_sheets"]
        sheets = []
        for s in raw_sheets:
            refuse_network(s["filename"])
            sheets.append(((folder / s["filename"]).resolve(), unescape(s.get("name", "")), s.get("uuid", "").replace(_NO_UUID, "")))
    except Refused:
        raise
    except (KeyError, TypeError, AttributeError):
        return []
    return [s for s in sheets if s[0].exists()]


def _files(folder: Path, pattern: str) -> List[Path]:
    """Return the files of a folder. macOS puts a "._" file beside each file on a disk with another file system."""
    return sorted(f for f in folder.glob(pattern) if not f.name.startswith("._"))


_LEGACY_HINT = "Legacy KiCad schematic. Open and save it in KiCad 6 or newer to convert it to .kicad_sch, then retry."


def _is_legacy_schematic(path: Path) -> bool:
    """Return True when path is an existing KiCad 5 or older .sch file."""
    if path.suffix.lower() != ".sch" or not path.is_file():
        return False
    try:
        with path.open("rb") as fh:
            head = fh.read(256)
    except OSError:
        return False
    return head.startswith(b"EESchema Schematic File")


def find_root(path: Path) -> Path:
    """Return the root schematic for a project folder, a .kicad_pro, a .kicad_pcb or a .kicad_sch file."""
    p = Path(path).expanduser().resolve()  # the full name of a mapped drive such as Z: is a network path
    trust(p)
    if p.is_dir():
        projects = _files(p, "*.kicad_pro")
        if len(projects) == 1:
            p = projects[0]
        else:
            sheets = _files(p, "*.kicad_sch")
            if len(sheets) == 1:
                return sheets[0]
            if not projects and not sheets:
                legacy = any(_is_legacy_schematic(f) for f in _files(p, "*.sch")) or any(
                    _is_legacy_schematic(f.with_suffix(".sch")) for f in _files(p, "*.pro")
                )
                if legacy:
                    raise ValueError(_LEGACY_HINT)
            names = ", ".join(f.name for f in (projects or sheets)[:8])
            raise ValueError("%s has %s. Give the file." % (p.name, "more than one project: " + names if names else "no KiCad project"))
    if p.suffix == ".kicad_sch" and not p.with_suffix(".kicad_pro").exists():  # perhaps a top-level sheet of a project with another name
        for project in _files(p.parent, "*.kicad_pro"):
            if any(t[0] == p for t in top_sheets(p.parent, project_settings(project))):
                p = project
                break
    if p.suffix in (".kicad_pro", ".kicad_pcb"):
        p = p.with_suffix(".kicad_sch")
        tops = [] if p.exists() else top_sheets(p.parent, project_settings(p))
        if len(tops) > 1:
            raise ValueError("%s does not exist. The project has %d top-level sheets, and kicad-cli reads them together only when one has the name of the project." % (p, len(tops)))
        if tops:
            p = tops[0][0]
    if not p.exists():
        raise ValueError("%s does not exist" % p)
    if p.suffix.lower() == ".sch" and _is_legacy_schematic(p):
        raise ValueError(_LEGACY_HINT)
    if p.suffix.lower() == ".pro" and _is_legacy_schematic(p.with_suffix(".sch")):
        raise ValueError(_LEGACY_HINT)
    if p.suffix != ".kicad_sch":
        raise ValueError("%s is not a KiCad schematic or project" % p.name)
    return p
