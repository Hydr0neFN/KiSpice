"""One KiCad project with its design, board, models and bench."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from . import bench as benchmod
from . import kicad
from .kicad.board import Board
from .kicad.design import Component, Design, load_xml
from .kicad.schematic import Schematic, find_root, project_settings
from .kicad.spicefile import KicadNetlist, read_netlist, spice_net_name
from .ngspice.deck import Builder, Deck
from .parts.attach import LtspiceLibrary, bind, schematic_models
from .parts.choose import Context, choose
from .parts.model import Model
from .safety import read_text


LTSPICE = LtspiceLibrary()


class Project:
    """A project that KiSpice has open."""

    def __init__(self, path: Path, info: Optional[kicad.KiCad] = None, use_bench: bool = True):
        self.root = find_root(Path(path))
        self.info = info or kicad.find()
        self.lock = threading.RLock()
        self.schematic: Schematic
        self.design: Design
        self.netlist = KicadNetlist()
        self.exports: kicad.Exports
        self.notes: List[str] = []
        self._board: Optional[Board] = None
        self._board_mark = ""
        self._mark = ""
        self.bench_path = benchmod.path_for(self.root)
        self.bench = benchmod.empty()
        self.bench_is_new = True
        self.models: Dict[str, Model] = {}
        self.library: List[str] = []
        self.reload()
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
        return self.root.with_suffix(".kicad_pcb")

    def mark(self) -> str:
        """Return a text that changes with the files of the schematic and with the settings of the project."""
        return kicad.fingerprint(self.schematic.files, json.dumps(project_settings(self.root), sort_keys=True))

    def reload(self) -> bool:
        """Read the schematic again when a file changed. Return True when it did."""
        with self.lock:
            if self._mark and not self.changed():
                return False
            settings = project_settings(self.root)  # before the sheets are read, so a save during the reload is noticed
            schematic = Schematic(self.root, settings)
            text = json.dumps(settings, sort_keys=True)
            read_mark = kicad.fingerprint(schematic.files, text, schematic.marks)
            exports = kicad.Exports(self.root, schematic.files, self.info, schematic.marks, text)
            design = load_xml(exports.netlist(), self.root.stem)
            schematic.attach(design)
            self.schematic, self.exports, self.design = schematic, exports, design
            self._mark = read_mark
            self.notes = list(schematic.warnings)
            self.netlist, self.library = KicadNetlist(), []
            if any(c.explicit_model() for c in design.components.values()) or self._has_directives():
                try:
                    self.netlist = read_netlist(exports.spice(), design)
                    self._check_library()
                except kicad.KiCadError as exc:
                    self.notes.append("KiCad cannot write the SPICE netlist, so KiSpice uses its own models. %s" % exc)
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
        out = self.netlist.dropped
        if out:
            self.notes.append("KiSpice does not use this text of the schematic: %s%s." % ("; ".join(out[:6]), "" if len(out) < 7 else "; and %d more lines" % (len(out) - 6)))

    def _has_directives(self) -> bool:
        for f in self.schematic.files:
            try:
                if re.search(r'\(text\s+"\s*[.*]', read_text(f, errors="replace")):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def board(self) -> Optional[Board]:
        """Return the PCB, or None when the project has no board file."""
        with self.lock:
            if not self.board_path.exists():
                return None
            mark = kicad.fingerprint([self.board_path])
            if self._board is None or mark != self._board_mark:
                self._board, self._board_mark = Board(self.board_path), mark
            return self._board

    # ---- bench ---------------------------------------------------------------------------------------------------------------

    def _first_bench(self) -> None:
        """Fill a new bench: the analysis and the traces of the KiCad simulator, and a supply for each net with a voltage in its name."""
        lines, traces = self._workbook()
        for line in self.netlist.analyses + lines:
            found = read_directive(line)
            if found:
                self.bench["analysis"] = found
                break
        self.bench["probes"] += [t for t in traces if t not in self.bench["probes"]]
        self.bench["sources"] += benchmod.suggest_sources(self.design, self.models, self.bench)
        self.bench = benchmod.normalize(self.bench)

    def _workbook(self) -> Tuple[List[str], List[str]]:
        """Return the analysis lines and the traces in the first tab of the KiCad simulator (the .wbk file of the project)."""
        try:
            name = json.loads(read_text(self.root.with_suffix(".kicad_pro")))["schematic"]["ngspice"]["workbook_filename"]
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
        return Context(self.netlist.parts, bool(bench["options"].get("fit_dnp")), lambda comp, spec: bind(comp, spec, self.folder, LTSPICE))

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
                self.notes.append("The ground net of the bench does not exist: %s" % exc.args[0])
                self.design.set_ground()
            self.models = self.choose_models(self.bench)

    def set_bench(self, raw: Dict[str, Any], save: bool = True) -> None:
        """Replace the bench."""
        new = benchmod.normalize(raw)
        with self.lock:
            old = self.bench
            old_is_new = self.bench_is_new
            old_models = self.models
            old_ground = self.design.ground
            old_notes = list(self.notes)
            self.bench = new
            try:
                self.apply_bench()
                if save:
                    benchmod.save(self.bench_path, new)
                    self.bench_is_new = False
            except Exception:
                self.bench = old
                self.bench_is_new = old_is_new
                self.models = old_models
                self.design.set_ground(old_ground)
                self.notes = old_notes
                raise

    # ---- deck ----------------------------------------------------------------------------------------------------------------

    def deck(self, analysis: Optional[Dict[str, Any]] = None, sense: Optional[Set[str]] = None, changes: Optional[Dict[str, Any]] = None,
             float_test: bool = False, options: str = "", bench: Optional[Dict[str, Any]] = None, models: Optional[Dict[str, Model]] = None,
             lifted: Iterable[str] = (), bridges: Iterable[Tuple[str, str]] = (), probe: Optional[Dict[str, float]] = None) -> Deck:
        """Return the deck of the project.

        changes holds other values for this deck only, for example {"R1": 4700}. lifted pins have no contact, and bridges join two nets.
        float_test and probe: see Builder.build.
        """
        with self.lock:
            bench = bench or self.bench
            if changes:
                bench = benchmod.with_values(bench, changes, self.models)
                models = self.choose_models(bench)
            what = benchmod.normalize({"analysis": dict(analysis or bench["analysis"])})["analysis"]
            used = models or self.models
            return Builder(self.design, used, bench, self.netlist, self.library, self.folder, lifted, bridges).build(what, sense, float_test, options, probe)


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

    words = line.split()
    kind = words[0].lower().lstrip(".")
    try:
        if kind == "tran":
            uic = any(w.lower() == "uic" for w in words)
            n = [spice_number(w) for w in words[1:] if w.lower() not in ("uic", "startup")]
            if len(n) == 1:
                n = [0.0, n[0]]
            return {"type": "tran", "step": n[0] or None, "stop": n[1], "start": n[2] if len(n) > 2 else 0.0, "max_step": n[3] if len(n) > 3 else None, "uic": uic}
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
