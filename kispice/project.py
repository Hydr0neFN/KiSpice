"""One KiCad project with its design, board, models and bench."""

from __future__ import annotations

import copy
import json
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from xml.etree.ElementTree import ParseError

from . import bench as benchmod
from . import kicad
from .expr import ExprError
from .kicad.board import Board
from .kicad.design import Component, Design, load_xml
from .kicad.schematic import Schematic, find_root, project_settings
from .kicad.spicefile import KicadNetlist, no_package, read_netlist, spice_net_name
from .ngspice.deck import Builder, Deck
from .ngspice.warm import Heat
from .parts.attach import LtspiceLibrary, bind, schematic_models
from .parts.choose import Context, choose
from .parts.imported import Imported, Setting, is_imported, restore_blocks
from .parts.model import Model, num
from .safety import Refused, normalize, read_text, refuse_network, trust


LTSPICE = LtspiceLibrary()
_SIM_PARAM_LIB = re.compile(r'(?:^|\s)lib=(?:"([^"]*)"|\'([^\']*)\'|(\S+))')


def _declared_library(comp: Component) -> str:
    """Return a part's effective SPICE library field: Sim.Library, Spice_Lib_File, or lib= in Sim.Params."""
    fields = comp.fields
    direct = (fields.get("Sim.Library", "") or "").strip() or (fields.get("Spice_Lib_File", "") or "").strip()
    if direct:
        return direct
    match = _SIM_PARAM_LIB.search(fields.get("Sim.Params", "") or "")
    if not match:
        return ""
    return (match.group(1) or match.group(2) or match.group(3) or "").strip()


class Project:
    """A project that KiSpice has open."""

    def __init__(self, path: Path, info: Optional[kicad.KiCad] = None, use_bench: bool = True, board_file: Optional[Path] = None):
        self.root = find_root(Path(path))
        self.board_file: Optional[Path] = Path(board_file).expanduser().resolve() if board_file is not None else None
        if self.board_file is not None:
            trust(self.board_file)
        self.info = info or kicad.find()
        self.lock = threading.RLock()
        self.schematic: Schematic
        self.design: Design
        self.netlist = KicadNetlist()
        self.imported: Optional[Imported] = None
        self.exports: kicad.Exports
        self.notes: List[str] = []
        self._board: Optional[Board] = None
        self._board_mark = ""
        self._mark = ""
        self._seen: Dict[Path, Optional[Tuple[int, int]]] = {}  # the other files of the circuit, with the size and the time that they had when KiSpice read them
        self.bench_path = benchmod.path_for(self.root)
        self.bench = benchmod.empty()
        self.bench_is_new = True
        self.models: Dict[str, Model] = {}
        self.library: List[str] = []
        self.given: Dict[str, Any] = {}  # what the texts of an imported schematic give to a new bench: vars, analysis and temperature
        self.reload()
        self.bench_mark = kicad.fingerprint([self.bench_path])  # the bench file as read or written
        if use_bench and self.bench_path.exists():
            self.bench = benchmod.load(self.bench_path)
            self.bench_is_new = False
        self.apply_bench()
        if self.bench_is_new and use_bench:
            self._first_bench()

    @property
    def name(self) -> str:
        return self.root.stem

    @property
    def folder(self) -> Path:
        return self.root.parent

    @property
    def board_path(self) -> Path:
        return self.board_file if self.board_file is not None else self.root.with_suffix(".kicad_pcb")

    def mark(self) -> str:
        """Return a text that changes with the files of the schematic and with the settings of the project."""
        return kicad.fingerprint(self.schematic.files, json.dumps(project_settings(self.root), sort_keys=True))

    def other_files(self) -> List[Path]:
        """Return the files that the circuit comes from beside the schematic: models, .asc files and tables. A missing file counts too, because it can come later."""
        out = self.netlist.files + (self.imported.files() if self.imported else [])
        out += [self.folder / (b.name.rsplit("/", 1)[-1] + ".asy") for page in self.schematic.pages for b in page.blocks]
        out += [path for m in self.models.values() for path in m.files]
        for item in self.bench["sources"]:
            if item.get("shape") == "csv" and item.get("file"):
                try:
                    refuse_network(item["file"])
                except Refused:
                    continue
                out.append(self.folder / item["file"])
        return list(dict.fromkeys(out))

    def changed_files(self) -> List[Path]:
        """Return the other files of the circuit that are not the ones that KiSpice read."""
        with self.lock:
            return [path for path in self.other_files() if kicad.file_stat(path) != self._seen.get(path)]

    def reload(self) -> bool:
        """Read the schematic and the files of the models again when one of them changed. Return True when it did."""
        with self.lock:
            if self._mark and not self.changed() and not self.changed_files():
                return False
            settings = project_settings(self.root)  # before the sheets are read, so a save during the reload is noticed
            schematic = Schematic(self.root, settings)
            text = json.dumps(settings, sort_keys=True)
            read_mark = kicad.fingerprint(schematic.files, text, schematic.marks)
            exports = kicad.Exports(self.root, schematic.files, self.info, schematic.marks, text, schematic.trees)
            cached = exports.netlist_path.exists()
            xml = exports.netlist()
            try:
                design = load_xml(xml, self.root.stem)
            except ParseError:
                if not cached:
                    raise kicad.KiCadError("KiCad exported an unreadable netlist for %s." % self.root) from None
                try:
                    design = exports.replace_netlist(lambda fresh: load_xml(fresh, self.root.stem))
                except ParseError:
                    raise kicad.KiCadError("KiCad exported an unreadable netlist for %s." % self.root) from None
            notes = restore_blocks(schematic, design, self.root, LTSPICE)
            schematic.attach(design)
            self.schematic, self.exports, self.design = schematic, exports, design
            self._mark, self._seen = read_mark, {}
            self.notes = list(schematic.warnings) + notes
            self.netlist, self.library, self.imported = KicadNetlist(), [], None
            own = [c for c in design.components.values() if not is_imported(c)]
            if len(own) < len(design.components):  # the export of KiCad has wrong lines for these parts
                self.imported = Imported(design, schematic.pages, self.root, LTSPICE)
                self.notes += self.imported.notes
            if any(c.explicit_model() for c in own) or self.imported is None and self._has_directives():
                files: List[Path] = []
                seen_files: Set[Path] = set()
                for c in own:
                    raw = _declared_library(c)
                    if not raw:
                        continue
                    expanded = raw.replace("${KIPRJMOD}", str(self.folder))
                    if re.search(r"\$|://", expanded):
                        continue
                    refuse_network(expanded)
                    path = self.folder / expanded
                    if path not in seen_files:
                        seen_files.add(path)
                        files.append(path)
                    if not path.exists():
                        self.notes.append("%s: declared SPICE library %s was not found." % (c.ref, raw))
                try:
                    spice = exports.spice(files)
                except kicad.KiCadError as exc:
                    if self.imported is not None:
                        self.notes.append("KiCad could not export the SPICE netlist. No models from KiCad's SPICE export were loaded. "
                                          "Imported LTspice models and bench overrides are still available. %s" % exc)
                    else:
                        self.notes.append("KiCad could not export the SPICE netlist. No schematic SPICE models were loaded; "
                                          "KiSpice is using its own models where available. %s" % exc)
                else:
                    try:
                        netlist = read_netlist(spice, design)
                        absent = no_package(netlist.models)
                        if absent:
                            raise kicad.KiCadError("An IBIS file of the schematic has no value for %s. No schematic SPICE models were loaded; "
                                                   "KiSpice is using its own models where available." % ", ".join(absent))
                        self.netlist = netlist
                        if self.imported:  # it reads the texts itself
                            parts = {ref: p for ref, p in self.netlist.parts.items() if not is_imported(design.components[ref])}
                            self.netlist = KicadNetlist(parts, self.netlist.models, self.netlist.includes, self.netlist.params)
                        self._check_library()
                    except kicad.KiCadError as exc:
                        self.notes.append(str(exc))
                self.netlist.files += files
            before, self.given = self.given, self._given()
            self._follow(before)
            return True

    def changed(self) -> bool:
        """Return True when a schematic file or the settings of the project are not the ones that KiSpice read."""
        return self.mark() != self._mark

    def _check_library(self) -> None:
        """Read the model files of the schematic. Parts without a model text fall back to the models of KiSpice."""
        self.library, missing = schematic_models(self.netlist, self.folder)
        for ref, text in missing.items():
            del self.netlist.parts[ref]
            self.notes.append("%s: %s" % (ref, text))
        for part in self.netlist.parts.values():
            self.notes.extend(part.notes)
        out = self.netlist.dropped
        if out:
            self.notes.append("KiSpice does not use this text of the schematic: %s%s." % ("; ".join(out[:6]), "" if len(out) < 7 else "; and %d more lines" % (len(out) - 6)))

    def _texts(self) -> List[str]:
        """Return the texts of the sheets, each once."""
        return list(dict.fromkeys(t for page in self.schematic.pages for t in page.texts))

    def _has_directives(self) -> bool:
        return any(re.match(r"\s*[.*]", t) for t in self._texts())

    def _setting(self, bench: Dict[str, Any]) -> Optional[Setting]:
        """Return the imported part of the schematic with the variables of a bench."""
        if self.imported is None:
            return None
        known = benchmod.values(bench)
        return self.imported.at(known, _resolve(bench["temperature"], known))

    def snapshot(self, bench: Dict[str, Any]) -> "Project":
        """Return this project with a bench of its own, so that a long study does not see what the user changes after its start."""
        with self.lock:
            try:
                self.board()  # read it here, so that the next study does not read it again
            except (OSError, ValueError):
                pass  # only a study that needs the board stops, when it reads it
            out = copy.copy(self)
            out.lock = threading.RLock()
            out.bench = bench
            out.design = copy.copy(self.design)  # a new ground net changes the design in place
            return out

    def board(self) -> Optional[Board]:
        """Return the PCB, or None when the project has no board file."""
        with self.lock:
            if not self.board_path.exists():
                return None
            mark = kicad.fingerprint([self.board_path])
            if self._board is None or mark != self._board_mark:
                try:
                    self._board = Board(self.board_path)
                except (AttributeError, IndexError, KeyError, TypeError) as exc:  # the text is a tree, but a value in it is missing or wrong
                    raise ValueError("KiSpice cannot read %s: the file is damaged" % self.board_path.name) from exc
                self._board_mark = mark
            return self._board

    # ---- bench ---------------------------------------------------------------------------------------------------------------

    def _first_bench(self) -> None:
        """Fill a new bench: the analysis and the traces of the KiCad simulator, and a supply for each net with a voltage in its name."""
        lines, traces = self._workbook()
        given = self.given
        analysis = given.get("analysis")
        for line in self.netlist.analyses + lines:
            analysis = analysis or read_directive(line)
        if analysis:
            self.bench["analysis"] = analysis
        self.bench["probes"] += [t for t in traces if t not in self.bench["probes"]]
        if given:
            for item in given["vars"]:
                self.bench = _with_variable(self.bench, item)
            self.bench["temperature"] = given["temperature"]
        else:
            self.bench["sources"] += benchmod.suggest_sources(self.design, self.models, self.bench)
        self.bench = benchmod.normalize(self.bench)
        if given:
            self.apply_bench()

    def _given(self) -> Dict[str, Any]:
        """Read self.given. It is empty for a schematic that is not from LTspice."""
        new = benchmod.empty()
        setting = self._setting(new)
        if setting is None:
            return {}
        heat = setting.temperature()
        return {"vars": setting.variables(), "analysis": setting.analysis(), "temperature": new["temperature"] if heat is None else heat}

    def _follow(self, before: Dict[str, Any]) -> None:
        """After a change of an imported schematic, give the bench the new values where it still has the old ones. before is what the schematic gave until now."""
        now, known = self.given, _numbers(self.bench)
        if not before or not now or known is None:
            return
        bench = copy.deepcopy(self.bench)
        old, own = ({v["name"].lower(): v for v in items} for items in (before["vars"], bench["vars"]))
        for item in now["vars"]:
            key = item["name"].lower()
            if key in own and key in old and known[own[key]["name"]] == old[key]["value"]:
                own[key].update(item, name=own[key]["name"])
            elif key not in own and key not in old:
                bench = _with_variable(bench, item)
        if now["analysis"] and bench["analysis"] == _whole(before["analysis"]):
            bench["analysis"] = _whole(now["analysis"])
        if bench["temperature"] == before["temperature"]:
            bench["temperature"] = now["temperature"]
        if bench != self.bench:
            self.bench = bench

    def other_numbers(self) -> List[str]:
        """Return the variables of the bench that have another number than in an imported schematic."""
        given, known = {v["name"].lower(): v["value"] for v in self.given.get("vars", [])}, _numbers(self.bench) or {}
        return ["%s = %s (%s in the schematic)" % (name, num(x), num(given[name.lower()])) for name, x in known.items() if given.get(name.lower(), x) != x]

    def _workbook(self) -> Tuple[List[str], List[str]]:
        """Return the analysis lines and the traces in the first tab of the KiCad simulator (the .wbk file of the project)."""
        try:
            name = json.loads(read_text(self.root.with_suffix(".kicad_pro")))["schematic"]["ngspice"]["workbook_filename"]
            refuse_network(str(name))
            tab = json.loads(read_text(self.folder / name))["tabs"][0]
            lines, signals = [str(c) for c in tab["commands"]], [str(t["signal"]) for t in tab.get("traces", [])]
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return [], []
        nets = {spice_net_name(n).lower(): n for n in self.design.nets}
        refs = {r.lower(): r for r in self.design.components}
        out: List[str] = []
        for signal in signals:
            m = re.match(r"([VIP])\(([^()]*)\)", signal, re.I)
            found = (nets if m.group(1).upper() == "V" else refs).get(m.group(2).strip().lower()) if m else None
            text = "%s(%s)" % (m.group(1).upper(), found) if m and found else ""
            if text and text not in out:
                out.append(text)
        return lines, out

    def context(self, bench: Dict[str, Any]) -> Context:
        setting = self._setting(bench)
        volts = benchmod.source_voltages(self.design, bench)
        return Context(self.netlist.parts, bool(bench["options"].get("fit_dnp")), lambda comp, spec: bind(comp, spec, self.folder, LTSPICE, volts),
                       setting.model if setting else None)

    def settings_of(self, bench: Dict[str, Any], ref: str) -> Dict[str, Any]:
        """Return the settings of a part in a bench: the settings of the rule for its value, and its own settings over them."""
        return dict(_match(bench["models"], self.design.components[ref]), **bench["parts"].get(ref, {}))

    def choose_models(self, bench: Dict[str, Any]) -> Dict[str, Model]:
        """Return the model of each part for a bench."""
        known = benchmod.values(bench)
        context = self.context(bench)
        out: Dict[str, Model] = {}
        for ref, comp in self.design.components.items():
            entry = self.settings_of(bench, ref)
            params = entry.get("params")
            if params:
                entry["params"] = {k: _resolve(v, known) for k, v in params.items()}
            out[ref] = choose(comp, entry, context)
        return out

    def apply_bench(self) -> None:
        """Use the ground, the variables and the model choices of the bench."""
        with self.lock:
            try:
                self.design.set_ground(self.bench["ground"])
            except KeyError as exc:
                self.design.set_ground()
                self.notes.append("The ground net of the bench does not exist: %s. KiSpice uses %s as the ground." % (str(exc.args[0]).rstrip("."), self.design.ground))
            self.models = self.choose_models(self.bench)
            self._seen = {path: self._seen[path] if path in self._seen else kicad.file_stat(path) for path in self.other_files()}

    def set_bench(self, raw: Dict[str, Any], save: bool = True) -> None:
        """Replace the bench."""
        new = benchmod.normalize(raw)
        with self.lock:
            old = self.bench
            old_is_new = self.bench_is_new
            old_models, old_seen = self.models, self._seen
            old_ground = self.design.ground
            old_notes = list(self.notes)
            self.bench = new
            try:
                self.apply_bench()
                if save:
                    benchmod.save(self.bench_path, new)
                    self.bench_mark = kicad.fingerprint([self.bench_path])
                    self.bench_is_new = False
            except Exception:
                self.bench = old
                self.bench_is_new = old_is_new
                self.models, self._seen = old_models, old_seen
                self.design.set_ground(old_ground)
                self.notes = old_notes
                raise

    # ---- deck ----------------------------------------------------------------------------------------------------------------

    def deck(self, analysis: Optional[Dict[str, Any]] = None, sense: Optional[Set[str]] = None, changes: Optional[Dict[str, Any]] = None,
             float_test: bool = False, options: str = "", bench: Optional[Dict[str, Any]] = None, models: Optional[Dict[str, Model]] = None,
             lifted: Iterable[str] = (), bridges: Iterable[Tuple[str, str]] = (), probe: Optional[Dict[str, float]] = None,
             heat: Optional[Heat] = None) -> Deck:
        """Return the deck of the project.

        changes holds other values for this deck only, for example {"R1": 4700}. lifted pins have no contact, and bridges join two nets.
        float_test and probe: see Builder.build. heat: the temperatures of the parts, see Warmer.
        """
        with self.lock:
            bench = bench or self.bench
            if changes:
                bench = benchmod.with_values(bench, changes, self.models)
                models = self.choose_models(bench)
            what = benchmod.normalize({"analysis": dict(analysis or bench["analysis"])})["analysis"]
            used = models or self.models
            setting = self._setting(bench)
            deck = Builder(self.design, used, bench, self.netlist, self.library, self.folder, lifted, bridges, setting.write if setting else None, heat)
            out = deck.build(what, sense, float_test, options, probe)
            out.warnings += setting.warnings if setting else []
            return out


def _with_variable(bench: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
    """Return the bench with one more variable. A name that a bench cannot have changes nothing."""
    try:
        return benchmod.normalize(dict(bench, vars=bench["vars"] + [item]))
    except benchmod.BenchError:
        return bench


def _whole(analysis: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Return an analysis with all its fields, as a bench has it."""
    return dict(benchmod.normalize({"analysis": dict(analysis or {"type": "op"})})["analysis"])


def _numbers(bench: Dict[str, Any]) -> Optional[Dict[str, float]]:
    """Return the variables of a bench, or None when one has an expression that KiSpice cannot calculate."""
    try:
        return benchmod.values(bench)
    except ExprError:
        return None


def _resolve(value: Any, known: Dict[str, float]) -> float:
    from .expr import number

    return number(value, known)


def _match(rules: List[Dict[str, Any]], comp: Component) -> Dict[str, Any]:
    """Return the part settings of the last rule that fits. A rule has match: {"part": .., "value": .., "lib": ..}."""
    out: Dict[str, Any] = {}
    for rule in rules:
        wanted = rule.get("match") or {}
        if wanted and all(re.fullmatch(re.escape(str(v)).replace(r"\*", ".*"), str(getattr(comp, k, "")), re.I) for k, v in wanted.items() if k in ("part", "value", "lib")):
            out = {k: v for k, v in rule.items() if k != "match"}
    return out


def read_directive(line: str) -> Optional[Dict[str, Any]]:
    """Return the analysis of a line such as .tran 1u 10m."""
    from .values import parse_number

    words = normalize(line).split()
    kind = words[0].lower().lstrip(".") if words else ""
    try:
        if kind == "tran":
            flags = {w.lower() for w in words} & {"uic", "startup"}
            n = [spice_number(w) for w in words[1:] if w.lower() not in flags]
            if len(n) == 1:
                n = [0.0, n[0]]
            return {"type": "tran", "step": n[0] or None, "stop": n[1], "start": n[2] if len(n) > 2 else 0.0, "max_step": n[3] if len(n) > 3 else None,
                    "uic": "uic" in flags, "startup": "startup" in flags}
        if kind == "ac" and words[1].lower() == "dec":
            return {"type": "ac", "points": int(parse_number(words[2])), "start": spice_number(words[3]), "stop": spice_number(words[4]), "source": ""}
        if kind == "op":
            return {"type": "op"}
        if kind == "dc" and len(words) >= 5:
            return {"type": "dc", "source": words[1], "start": spice_number(words[2]), "stop": spice_number(words[3]), "step": spice_number(words[4])}
    except (ValueError, IndexError):
        pass
    return None


def spice_number(text: str) -> float:
    """Read a number in SPICE style: M and m are milli, meg is mega."""
    m = re.match(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(meg|mil|[tgkmunpfa])?", text.strip(), re.I)
    if not m:
        raise ValueError("%r is not a number" % text)
    scale = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "mil": 25.4e-6, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15, "a": 1e-18}
    return float("%.12g" % (float(m.group(1)) * scale.get((m.group(2) or "").lower(), 1.0)))
