"""The bench: supplies, loads, tuned values, model choices, checks and readings of one project.

The bench is a JSON file next to the KiCad project (<name>.kispice.json). Numbers can be numbers, text such as 4.7k, or expressions with
the variables of the bench. KiSpice never changes the schematic for these settings.
"""

from __future__ import annotations

from collections import deque
import copy
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Container, Dict, Iterable, List, Optional, Set, Tuple

from .expr import ExprError, number, parse, variables
from .kicad.design import Component, Design, is_ground_name, is_unconnected_net
from .parts.model import Model, first_pin, norm
from .safety import read_text
from .values import check_unit, net_voltage

SCHEMA = 1

SOURCES: Dict[str, Dict[str, Any]] = {
    "psu": {"volts": 5.0, "limit": 1.0, "rout": 0.01, "ramp": 0.0},
    "battery": {"volts": 3.7, "limit": 0.0, "rout": 0.1, "ramp": 0.0},
    "generator": {"shape": "sine", "offset": 0.0, "amplitude": 1.0, "frequency": 1e3, "phase": 0.0, "duty": 0.5, "edge": 0.0, "delay": 0.0, "rout": 50.0, "points": [], "file": ""},
}
LOADS: Dict[str, Dict[str, Any]] = {
    "r": {"ohms": 100.0},
    "cc": {"amps": 0.1},
    "step": {"low": 0.0, "high": 0.1, "delay": 1e-3, "width": 1e-3, "period": 0.0, "edge": 1e-6},
}
INSTRUMENTS: Dict[str, Tuple[str, float, float]] = {
    "dmm": ("Multimeter, 10 Mohm", 10e6, 0.0),
    "scope10": ("Oscilloscope with x10 probe, 10 Mohm and 12 pF", 10e6, 12e-12),
    "scope1": ("Oscilloscope with x1 probe, 1 Mohm and 100 pF", 1e6, 100e-12),
}
SHAPES = ("dc", "sine", "square", "triangle", "pwl", "csv")
ANALYSES: Dict[str, Dict[str, Any]] = {
    "op": {},
    "tran": {"stop": 10e-3, "step": None, "start": 0.0, "max_step": None, "uic": False, "startup": False},
    "ac": {"start": 10.0, "stop": 1e6, "points": 50, "source": ""},
    "dc": {"source": "", "start": 0.0, "stop": 5.0, "step": 0.05},
}
PRESETS = ("fast", "normal", "precise")
HEAT = ("ambient", "h", "copper", "thickness", "air", "plate", "plate_h", "box", "box_u")  # numbers of the heat study. Without a value KiSpice takes its own
PART_HEAT = ("power", "ja", "jb", "jc", "limit", "tc", "sink", "rcs", "jct")  # W, K/W, degC and 1/K
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}$")


class BenchError(ValueError):
    """The bench file is not correct."""


def empty() -> Dict[str, Any]:
    """Return a bench without settings."""
    return {
        "kispice": SCHEMA, "ground": None, "temperature": 27.0, "sources": [], "loads": [], "instruments": [], "parts": {}, "models": [], "vars": [],
        "analysis": {"type": "op"}, "probes": [], "checks": [], "readings": {}, "options": {"preset": "normal", "fit_dnp": False}, "heat": {},
    }


def _one_of(value: Any, names: Iterable[str]) -> bool:
    return isinstance(value, str) and value in names


def _pairs(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(p, list) and len(p) == 2 for p in value)


def _check_heat(heat: Dict[str, Any]) -> List[str]:
    problems = ["heat: unknown key %r" % k for k in heat if k not in HEAT + ("position", "plate_side", "cell", "parts", "traces", "pads")]
    problems += ["heat: %s must be a number or an expression" % k for k in HEAT if not _numeric(heat.get(k))]
    if heat.get("position") is not None and not _one_of(heat["position"], ("upright", "flat")):
        problems.append("heat: the position must be upright or flat")
    if heat.get("plate_side") is not None and not _one_of(heat["plate_side"], ("bottom", "top")):
        problems.append("heat: plate_side must be bottom or top")
    cell = heat.get("cell")
    if cell not in (None, "auto") and (isinstance(cell, bool) or not isinstance(cell, (int, float)) or not 0.1 <= cell <= 5):
        problems.append("heat: the cell must be auto or 0.1 to 5 mm")
    if heat.get("traces") is not None and not isinstance(heat["traces"], bool):
        problems.append("heat: traces must be true or false")
    pads = heat.get("pads", {})
    if not isinstance(pads, dict) or not all(isinstance(v, str) for v in pads.values()):
        problems.append("heat: pads must give a pad such as J1.1 for each bench terminal or net")
    parts = heat.get("parts", {})
    if not isinstance(parts, dict):
        return problems + ["heat: parts must be an object"]
    part_keys = PART_HEAT + ("pairs",)
    for ref, entry in parts.items():
        if not isinstance(entry, dict):
            problems.append("heat: the entry of %s is not correct" % ref)
            continue
        problems += ["heat: %s: unknown key %r. Allowed heat part keys: %s." % (ref, k, ", ".join(part_keys)) for k in entry if k not in part_keys]
        problems += ["heat: %s: %s must be a number or an expression" % (ref, k) for k in PART_HEAT if not _numeric(entry.get(k))]
        pairs = entry.get("pairs") or []
        if not _pairs(pairs) or len(pairs) > 20 or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and 0 < x < 1e12 for p in pairs for x in p):
            problems.append("heat: %s: the pairs must be at most 20 pairs of K/W and seconds above 0" % ref)
    return problems


def _numeric(value: Any) -> bool:
    return value is None or isinstance(value, (int, float, str)) and not isinstance(value, bool)


def _check(raw: Dict[str, Any]) -> List[str]:
    problems: List[str] = []
    base = empty()
    if raw.get("kispice", SCHEMA) != SCHEMA:
        return ["the file has schema %r and this version reads schema %d" % (raw.get("kispice"), SCHEMA)]
    for key, value in raw.items():
        if key not in base:
            problems.append("unknown key %r" % key)
        elif key == "ground":
            if value is not None and not isinstance(value, str):
                problems.append("ground must be the name of a net")
        elif key != "temperature" and not isinstance(value, type(base[key])):
            problems.append("%s must be %s" % (key, {list: "a list", dict: "an object"}.get(type(base[key]), "a number")))
    if problems:
        return problems
    seen: Set[str] = set()
    for group, kinds in (("sources", SOURCES), ("loads", LOADS), ("instruments", INSTRUMENTS)):
        for item in raw.get(group, []):
            if not isinstance(item, dict):
                problems.append("each entry of %s must be an object" % group)
                continue
            name = item.get("id", "")
            if not isinstance(name, str) or not _ID.match(name):
                problems.append("%s: the id %r is not correct" % (group, name))
                continue
            if name.lower() in seen:
                problems.append("%s: the id %r is used twice" % (group, name))
            seen.add(name.lower())
            kind = item.get("type")
            if not _one_of(kind, kinds):
                problems.append("%s %s: the type must be one of %s" % (group, name, ", ".join(kinds)))
            elif group != "instruments":
                for key in item:
                    if key in ("id", "type", "plus", "minus", "on") or key in kinds[kind] or (kind == "psu" and key == "auto"):
                        continue
                    hint = "; use low/high for step current." if kind == "step" and key in ("from_amps", "to_amps") else "."
                    problems.append("%s %s: unknown key %r%s" % (group, name, key, hint))
            if not item.get("plus") or not isinstance(item["plus"], str) or not isinstance(item.get("minus") or "", str):
                problems.append("%s %s: the net (plus) is missing or is not a name" % (group, name))
            if group == "sources" and kind == "generator":
                if not _one_of(item.get("shape", "sine"), SHAPES):
                    problems.append("%s: the shape must be one of %s" % (name, ", ".join(SHAPES)))
                if not _pairs(item.get("points", [])):
                    problems.append("%s: the points must be pairs of time and voltage" % name)
                if not isinstance(item.get("file") or "", str):
                    problems.append("%s: the file must be a path" % name)
    for ref, entry in raw.get("parts", {}).items():
        if not isinstance(entry, dict) or not isinstance(entry.get("params", {}), dict) or not isinstance(entry.get("model") or {}, dict):
            problems.append("parts: the entry of %s is not correct" % ref)
    for item in raw.get("models", []):
        if not isinstance(item, dict) or not isinstance(item.get("match") or {}, dict) or not isinstance(item.get("params") or {}, dict) or not isinstance(item.get("model") or {}, dict):
            problems.append("models: a rule is not correct")
    if not all(isinstance(text, str) for text in raw.get("probes", [])):
        problems.append("probes: each entry must be an expression")
    names: Set[str] = set()
    entries = raw.get("vars", [])
    bounded = []
    for item in entries:
        name = item.get("name", "") if isinstance(item, dict) else ""
        if not isinstance(name, str) or not re.match(r"[A-Za-z_]\w{0,31}$", name) or name in names:
            problems.append("vars: the name %r is not correct or is used twice" % name)
            continue
        names.add(name)
        if item.get("low") not in (None, "") and item.get("high") not in (None, ""):
            bounded.append(item)
    known: Dict[str, float] = {}
    if bounded and len(names) == len(entries):
        try:
            known = values(raw)
        except ExprError:
            pass  # still check bounds that do not need variables
    for item in bounded:
        try:
            low, high = number(item["low"], known), number(item["high"], known)
        except ExprError:
            continue
        if low > high:
            problems.append("vars: %s: low must be below high" % item["name"])
    if not _one_of(raw.get("analysis", {}).get("type", "op"), ANALYSES):
        problems.append("analysis: the type must be one of %s" % ", ".join(ANALYSES))
    for item in raw.get("checks", []):
        if not isinstance(item, dict):
            problems.append("checks: each check must be an object")
            continue
        has_expr = item.get("expr") not in (None, "")
        has_heat = "heat" in item and item.get("heat") is not None
        if has_expr and has_heat:
            problems.append("checks: a check cannot have both expr and heat")
            continue
        if has_heat:
            target = item["heat"]
            if not isinstance(target, str) or not target.strip():
                problems.append("checks: heat must be \"*\" or a part reference")
            if item.get("min") not in (None, ""):
                problems.append("checks: a temperature check cannot have min")
            if not _numeric(item.get("max")):
                problems.append("checks: max must be a number or an expression")
            margin = item.get("margin")
            if not _numeric(margin):
                problems.append("checks: margin must be a number or an expression")
            elif margin not in (None, ""):
                try:
                    if number(margin, {}) < 0:
                        problems.append("checks: margin must be 0 or more")
                except ExprError:
                    pass
        elif has_expr:
            if item.get("margin") not in (None, ""):
                problems.append("checks: margin is only for temperature checks")
            try:
                parse(item["expr"])
            except ExprError as exc:
                problems.append("checks: %s" % exc)
        else:
            problems.append("checks: each check needs an expression or heat")
            continue
        if "analysis" in item and item["analysis"] is not None:
            if not isinstance(item["analysis"], dict):
                problems.append("checks: analysis must be an object")
            elif not _one_of(item["analysis"].get("type", "op"), ANALYSES):
                problems.append("checks: analysis: the type must be one of %s" % ", ".join(ANALYSES))
    if not _one_of(raw.get("options", {}).get("preset", "normal"), PRESETS):
        problems.append("options: the preset must be one of %s" % ", ".join(PRESETS))
    return problems + _check_heat(raw.get("heat", {}))


def normalize(raw: Any) -> Dict[str, Any]:
    """Return a complete bench. Raise BenchError when the content is not correct."""
    if not isinstance(raw, dict):
        raise BenchError("the bench must be a JSON object")
    problems = _check(raw)
    if problems:
        raise BenchError("; ".join(problems[:8]))
    out = empty()
    for key, value in copy.deepcopy(raw).items():
        if isinstance(out[key], dict) and key == "options":
            out[key].update(value)
        else:
            out[key] = value
    for group, kinds in (("sources", SOURCES), ("loads", LOADS)):
        for item in out[group]:
            for k, v in kinds[item["type"]].items():
                item.setdefault(k, copy.copy(v))
            item.setdefault("on", True)
            item.setdefault("minus", "")
    for item in out["instruments"]:
        item.setdefault("minus", "")
        item.setdefault("on", True)
    kind = out["analysis"].setdefault("type", "op")
    for k, v in ANALYSES[kind].items():
        out["analysis"].setdefault(k, v)
    return out


def load(path: Path) -> Dict[str, Any]:
    """Read a bench file."""
    try:
        raw = json.loads(read_text(path))
    except json.JSONDecodeError as exc:
        raise BenchError("%s is not correct JSON: %s" % (Path(path).name, exc)) from exc
    return normalize(raw)


def save(path: Path, bench: Dict[str, Any]) -> None:
    """Write a bench file. A crash cannot leave half a file."""
    path = Path(path)
    if not bench.get("heat"):  # KiSpice before 0.3 does not know this key
        bench = {k: v for k, v in bench.items() if k != "heat"}
    text = json.dumps(bench, indent=2, ensure_ascii=False) + "\n"
    handle, name = tempfile.mkstemp(prefix=".kispice-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        if path.exists():
            os.chmod(name, os.stat(str(path)).st_mode & 0o777)
        else:
            os.chmod(name, 0o644)
        os.replace(name, str(path))
    except OSError:
        if os.path.exists(name):
            os.unlink(name)
        raise


def path_for(root: Path) -> Path:
    """Return the bench file of a schematic."""
    return Path(root).with_suffix(".kispice.json")


def values(bench: Dict[str, Any]) -> Dict[str, float]:
    """Return the variables. A variable can use the variables before it."""
    out: Dict[str, float] = {}
    for item in bench["vars"]:
        out[item["name"]] = number(item.get("value", 0.0), out)
    return out


def new_id(bench: Dict[str, Any], prefix: str) -> str:
    """Return an unused id such as PSU2."""
    used = {str(i["id"]).lower() for g in ("sources", "loads", "instruments") for i in bench[g]}
    n = 1
    while ("%s%d" % (prefix, n)).lower() in used:
        n += 1
    return "%s%d" % (prefix, n)


# ---- tuning ----------------------------------------------------------------------------------------------------------------------

def _entry(bench: Dict[str, Any], name: str) -> Optional[Dict[str, Any]]:
    for group in ("sources", "loads"):
        for item in bench[group]:
            if item["id"] == name:
                return item
    return None


_MAIN = {"psu": "volts", "battery": "volts", "generator": "amplitude", "r": "ohms", "cc": "amps", "step": "high"}
_KEY_UNITS = {
    "volts": "V", "offset": "V", "amplitude": "V",
    "limit": "A", "amps": "A", "low": "A", "high": "A",
    "rout": "ohm", "ohms": "ohm", "frequency": "Hz",
    "ramp": "s", "edge": "s", "delay": "s", "width": "s", "period": "s",
}


def word_values(bench: Dict[str, Any]) -> List[str]:
    """Return the names of the values that are a text and not a number, such as SIG1.shape."""
    return ["%s.%s" % (i["id"], k) for i in bench["sources"] for k, default in SOURCES[i["type"]].items() if isinstance(default, str)]


def set_value(bench: Dict[str, Any], path: str, value: Any, models: Optional[Dict[str, Model]] = None) -> None:
    """Set one tunable value: temperature, a variable, PSU1.volts, R1 or U2.GBW."""
    if path in ("temp", "temperature"):
        bench["temperature"] = value
        return
    for item in bench["vars"]:
        if item["name"] == path:
            item["value"] = value
            return
    name, _, key = path.partition(".")
    item2 = _entry(bench, name)
    if item2 is not None:
        key = key or _MAIN[item2["type"]]
        if key not in item2:
            raise BenchError("%s has no value %r" % (name, key))
        want = _KEY_UNITS.get(key, "")
        if want:
            try:
                check_unit(path, value, want)
            except ValueError as exc:
                raise BenchError(str(exc)) from None
        item2[key] = value
        return
    if models is not None:
        ref = path if path in models else path.rpartition(".")[0]
        model = models.get(ref)
        if model is None:
            raise BenchError("no part, source or variable has the name %r" % path)
        key = path[len(ref) + 1:] if ref != path else next(iter(model.params), "")
        if key not in model.params:
            raise BenchError("%s has no value %r (it has %s)" % (ref, key, ", ".join(model.params) or "none"))
        try:
            check_unit(path, value, model.params[key].unit)
        except ValueError as exc:
            raise BenchError(str(exc)) from None
        name = ref
    elif not key:
        raise BenchError("give the name of the value, for example %s.R" % name)
    bench["parts"].setdefault(name, {}).setdefault("params", {})[key] = value


def reset_value(bench: Dict[str, Any], path: str, models: Dict[str, Model]) -> None:
    """Remove the bench value of a part, so that the value of the schematic counts again."""
    ref = path if path in models else path.rpartition(".")[0]
    entry = bench["parts"].get(ref)
    if ref not in models:
        raise BenchError("no part has the name %r" % path)
    if not entry:
        return
    params = entry.get("params") or {}
    params.pop(path[len(ref) + 1:] if ref != path else next(iter(models[ref].params), ""), None)
    if not params:
        entry.pop("params", None)
    if not entry:
        del bench["parts"][ref]


def check_values(bench: Dict[str, Any]) -> List[str]:
    """Return a text for each number of the bench that KiSpice cannot calculate."""
    problems: List[str] = []
    known: Dict[str, float] = {}

    def test(name: str, value: Any) -> Optional[float]:
        try:
            return number(value, known)
        except ExprError as exc:
            problems.append("%s: %s" % (name, exc))
            return None

    for item in bench["vars"]:
        found = test(item["name"], item.get("value", 0.0))
        known[item["name"]] = found if found is not None else 0.0
    test("temperature", bench["temperature"])
    for group, kinds in (("sources", SOURCES), ("loads", LOADS)):
        for item in bench[group]:
            for key, default in kinds[item["type"]].items():
                if isinstance(default, float) and item.get(key) not in (None, ""):
                    test("%s.%s" % (item["id"], key), item[key])
    for ref, entry in bench["parts"].items():
        for key, value in (entry.get("params") or {}).items():
            test("%s.%s" % (ref, key), value)
    for key, value in bench["readings"].items():
        if value is not None:
            test(key, value)
    for key in HEAT:
        if bench["heat"].get(key) not in (None, ""):
            test("heat: %s" % key, bench["heat"][key])
    for ref, entry in (bench["heat"].get("parts") or {}).items():
        for key in PART_HEAT:
            if entry.get(key) not in (None, ""):
                test("heat: %s.%s" % (ref, key), entry[key])
    for item in bench["checks"]:
        if item.get("heat") not in (None, ""):
            label = item.get("name") or ("T(all parts)" if item["heat"] == "*" else "T(%s)" % item["heat"])
            if item.get("max") not in (None, ""):
                test("check %s: max" % label, item["max"])
            if item.get("margin") not in (None, ""):
                found = test("check %s: margin" % label, item["margin"])
                if found is not None and found < 0:
                    problems.append("check %s: margin must be 0 or more" % label)
    return problems


def get_value(bench: Dict[str, Any], path: str, models: Dict[str, Model]) -> float:
    """Return the present number of a tunable value."""
    known = values(bench)
    if path in ("temp", "temperature"):
        return number(bench["temperature"], known)
    if path in known:
        return known[path]
    name, _, key = path.partition(".")
    item = _entry(bench, name)
    if item is not None:
        return number(item.get(key or _MAIN[item["type"]]) or 0.0, known)
    ref = path if path in models else path.rpartition(".")[0]
    if ref in models:
        key = path[len(ref) + 1:] if ref != path else next(iter(models[ref].params), "")
        if key in models[ref].params:
            return models[ref].params[key].value
    raise BenchError("no part, source or variable has the name %r" % path)


def with_values(bench: Dict[str, Any], changes: Dict[str, Any], models: Optional[Dict[str, Model]] = None) -> Dict[str, Any]:
    """Return a copy of the bench with other values."""
    out = copy.deepcopy(bench)
    for path, value in changes.items():
        set_value(out, path, value, models)
    return out


def unused_variables(bench: Dict[str, Any], words: Container[str] = ()) -> List[str]:
    """Return the variables that no value uses. words has the names in the SPICE texts of the schematic, in lower case."""
    text: List[str] = []

    def collect(x: Any) -> None:
        if isinstance(x, dict):
            for v in x.values():
                collect(v)
        elif isinstance(x, list):
            for v in x:
                collect(v)
        elif isinstance(x, str):
            text.append(x)

    for key in ("sources", "loads", "parts", "vars", "temperature", "analysis", "checks", "heat"):
        collect(bench[key])
    used: Set[str] = set()
    for t in text:
        try:
            used.update(variables(parse(t)))
        except (ExprError, ValueError):
            continue
    return [v["name"] for v in bench["vars"] if v["name"] not in used and v["name"].lower() not in words]


# ---- first power-up --------------------------------------------------------------------------------------------------------------

_SERIES = {"short", "fuse", "bead", "nettie", "L"}
_AC_WAVE = re.compile(r"\b(?:pulse|sine?|exp|pwl|sffm|am)\b", re.I)
_TRANSISTOR_TEXT = re.compile(r"\b(?:transistor|npn|pnp|mosfet|jfet)\b", re.I)
_BRIDGE_AC = ("", "~", "~1", "~2", "AC", "AC1", "AC2")
_RECT, _ISO = 1, 2
_BOTH = _RECT | _ISO


def _is_fitted(m: Model) -> bool:
    return m.kind not in ("dnp", "excluded", "open")


def _is_transformer(comp: Component, m: Model) -> bool:
    if "transformer" in comp.part.lower():
        return True
    return comp.prefix in ("T", "TR") and len(comp.pins) >= 4 and m.kind not in ("bjt", "mosfet", "jfet") and not _TRANSISTOR_TEXT.search(comp.part + " " + comp.description)


def fed_by_rectification(design: Design, models: Dict[str, Model], bench: Dict[str, Any]) -> Set[str]:
    """Return the nets reached from an AC source through isolation and rectification."""
    def non_ground(net: Optional[str]) -> Optional[str]:
        return net if net and net != design.ground and not is_ground_name(net) else None

    starts: Set[str] = set()
    for ref, m in models.items():
        if m.origin == "kicad" and m.element in ("V", "I") and m.write is not None and _is_fitted(m):
            comp = design.components[ref]
            if _AC_WAVE.search(m.title.split(": ", 1)[-1]) or _AC_WAVE.search(comp.fields.get("Sim.Params", "")):
                for p in comp.pins.values():
                    net = non_ground(p.net)
                    if net:
                        starts.add(net)
    for item in (bench or {}).get("sources", []):
        if item.get("on", True) and item.get("type") == "generator" and str(item.get("shape", "sine")).lower() != "dc":
            for end in ("plus", "minus"):
                raw = item.get(end) or ""
                if not raw:
                    continue
                try:
                    net = non_ground(design.resolve_net(raw))
                except KeyError:
                    continue
                if net:
                    starts.add(net)
    if not starts:
        return set()

    def walk(negative: bool) -> Set[str]:
        edges: Dict[str, List[Tuple[str, int]]] = {}

        def add_edge(src: Optional[str], dst: Optional[str], flags: int) -> None:
            if src and dst and src != dst:
                edges.setdefault(src, []).append((dst, flags))

        for ref, m in models.items():
            if not _is_fitted(m):
                continue
            comp = design.components[ref]
            if _is_transformer(comp, m):
                nets = sorted({n for p in comp.pins.values() for n in (non_ground(p.net),) if n})
                for a in nets:
                    for b in nets:
                        add_edge(a, b, _ISO)
                continue
            if m.kind == "bridge":
                out_pin = first_pin(comp, "-" if negative else "+")
                dst = non_ground(out_pin.net) if out_pin else None
                for p in comp.pins.values():
                    if norm(p.name) in _BRIDGE_AC:
                        add_edge(non_ground(p.net), dst, _BOTH)
                continue
            if m.kind == "diode" and len(comp.pins) == 2:
                if len(m.pins) == 2 and m.pins[0] in comp.pins and m.pins[1] in comp.pins:
                    a_pin, k_pin = comp.pins[m.pins[0]], comp.pins[m.pins[1]]
                else:
                    a_pin = first_pin(comp, "A", "+", "ANODE")
                    k_pin = first_pin(comp, "K", "C", "-", "CATHODE")
                if a_pin and k_pin:
                    a_net, k_net = non_ground(a_pin.net), non_ground(k_pin.net)
                    if negative:
                        add_edge(k_net, a_net, _RECT)
                    else:
                        add_edge(a_net, k_net, _RECT)
                continue
            closed = m.kind in ("switch", "jumper") and m.state not in ("open", "")
            if m.write is not None and (m.kind in _SERIES or closed):
                nets = sorted({n for p in comp.pins.values() for n in (non_ground(p.net),) if n})
                if len(nets) == 2:
                    add_edge(nets[0], nets[1], 0)
                    add_edge(nets[1], nets[0], 0)

        seen: Set[Tuple[str, int]] = set()
        queue: deque[Tuple[str, int]] = deque()
        for net in starts:
            state = (net, 0)
            if state not in seen:
                seen.add(state)
                queue.append(state)
        while queue:
            net, flags = queue.popleft()
            for nxt, add in edges.get(net, ()):
                state = (nxt, flags | add)
                if state not in seen:
                    seen.add(state)
                    queue.append(state)
        return {net for net, flags in seen if flags == _BOTH}

    pos = walk(False)
    neg = walk(True)
    return {net for net in design.nets if (net in neg if (net_voltage(net) or 0.0) < 0 else net in pos)}


def _groups(design: Design, models: Dict[str, Model]) -> Dict[str, str]:
    """Join the nets that fuses, beads, net ties, closed switches and diodes connect. Return a group name for each net."""
    parent = {n: n for n in design.nets}

    def find(n: str) -> str:
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for ref, m in models.items():
        closed = m.kind in ("switch", "jumper") and m.state not in ("open", "")
        if m.write is None or not (m.kind in _SERIES or closed or m.kind == "diode"):
            continue
        nets = [p.net for p in design.components[ref].pins.values() if p.net and p.net != design.ground]
        if len(set(nets)) == 2:
            a, b = sorted(set(nets))
            if not is_ground_name(a) and not is_ground_name(b):
                parent[find(a)] = find(b)
    return {n: find(n) for n in design.nets}


def schematic_batteries(design: Design, models: Dict[str, Model]) -> Iterable[Tuple[str, str, str]]:
    """Yield the reference and positive and negative nets of each connected battery."""
    for ref, m in models.items():
        if m.kind != "battery" or m.write is None:
            continue
        plus, minus = (design.components[ref].pins[n].net for n in m.pins)
        if plus and minus and plus != minus and not (is_unconnected_net(design, plus) or is_unconnected_net(design, minus)):
            yield ref, plus, minus


def held_nets(design: Design, models: Dict[str, Model], bench: Optional[Dict[str, Any]] = None, *, include_battery_return: bool = False) -> Set[str]:
    """Return the nets driven by a modelled part or a bench source. Op-amps are in amplifier_nets."""
    out = {net for _, plus, minus in schematic_batteries(design, models) for net in ((plus, minus) if include_battery_return else (plus,))}
    for ref, m in models.items():
        if m.kind == "battery":
            continue
        for number_ in m.outputs if m.kind != "opamp" else ():
            net = design.components[ref].pins[number_].net
            if net:
                out.add(net)
        if m.write is not None and m.kind not in ("opamp", "stub"):
            for pin in design.components[ref].pins.values():
                if pin.type == "power_out" and pin.net:
                    out.add(pin.net)
    for item in (bench or {}).get("sources", []):
        if item.get("on", True):
            for end in ("plus", "minus"):
                try:
                    out.add(design.resolve_net(item.get(end) or design.ground or ""))
                except KeyError:
                    pass
    return out


def source_voltages(design: Design, bench: Dict[str, Any]) -> Dict[str, float]:
    """Return the voltages of the nets that have a supply or a battery of the bench."""
    level: Dict[str, float] = {}
    known = values(bench)
    for item in bench["sources"]:
        if item.get("on", True) and item["type"] in ("psu", "battery"):
            try:
                plus, minus = design.resolve_net(item["plus"]), design.resolve_net(item.get("minus") or design.ground or "")
                volts = number(item["volts"], known)
            except (KeyError, ExprError):
                continue
            if minus == design.ground:
                level[plus] = volts
            elif plus == design.ground:
                level[minus] = -volts
    return level


def supply_voltages(design: Design, models: Dict[str, Model], bench: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Return the voltages that the bench supplies give to nets, also behind fuses, beads and diodes. Drops do not count."""
    groups = _groups(design, models)
    level = {groups[net]: volts for net, volts in source_voltages(design, bench).items()}
    out: Dict[str, Optional[float]] = {net: level[g] for net, g in groups.items() if g in level}
    if design.ground:
        out[design.ground] = 0.0
    return out


def amplifier_nets(design: Design, models: Dict[str, Model]) -> Set[str]:
    """Return the nets that an op-amp output drives. The nets behind a clamp diode do not count."""
    return {design.components[ref].pins[n].net or "" for ref, m in models.items() if m.kind == "opamp" for n in m.outputs}


def _entry_net(design: Design, nets: Iterable[str]) -> Optional[str]:
    """Return the net of the group where power comes in: a net on a connector or battery holder."""
    best: Optional[Tuple[int, str]] = None
    for net in nets:
        for p in design.nets[net]:
            comp = design.components[p.ref]
            if comp.prefix in ("J", "P", "CN", "CON", "X", "BT", "TB") and not comp.dnp:
                text = "%s %s" % (comp.value, comp.description)
                score = 2 * bool(re.search(r"\bin\b|input|power|pwr|supply|batt|vin|barrel|jack|usb|\d\s*V\b", text, re.I)) - 3 * bool(re.search(r"\bout\b|output", text, re.I))
                score -= len(comp.pins) > 6
                if best is None or score > best[0]:
                    best = (score, net)
    return best[1] if best and best[0] > 0 else None


def suggest_sources(design: Design, models: Dict[str, Model], bench: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return a supply for each net whose name holds a voltage and that nothing drives."""
    groups = _groups(design, models)
    held = {groups[n] for n in held_nets(design, models, bench, include_battery_return=True) if n in groups}
    driven = amplifier_nets(design, models)
    fed = fed_by_rectification(design, models, bench)
    wanted: Dict[str, List[Tuple[str, float]]] = {}
    for net in design.nets:
        volts = net_voltage(net)
        if volts and net != design.ground and net not in driven and net not in fed and groups[net] not in held and len(design.nets[net]) > 1:
            wanted.setdefault(groups[net], []).append((net, volts))
    out: List[Dict[str, Any]] = []
    scratch = {"sources": list(bench["sources"]), "loads": bench["loads"], "instruments": bench["instruments"]}
    for group, found in sorted(wanted.items(), key=lambda kv: -max(abs(v) for _, v in kv[1])):
        net, volts = max(found, key=lambda f: (abs(f[1]), len(design.nets[f[0]])))
        entry = _entry_net(design, [n for n, g in groups.items() if g == group])
        item = dict(SOURCES["psu"], id=new_id(scratch, "PSU"), type="psu", plus=entry or net, minus="", on=True, volts=abs(volts), auto=True)
        if volts < 0:
            item["plus"], item["minus"] = "", entry or net
        if not item["plus"]:
            item["plus"] = design.ground or ""
        out.append(item)
        scratch["sources"].append(item)
    return out


def unpowered(design: Design, models: Dict[str, Model], bench: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the nets that feed supply pins but have no supply."""
    groups = _groups(design, models)
    held = {groups[n] for n in held_nets(design, models, bench, include_battery_return=True) if n in groups}
    driven = amplifier_nets(design, models)
    fed = fed_by_rectification(design, models, bench)
    out = []
    for net, pins in design.nets.items():
        if net == design.ground or net in driven or net in fed or groups[net] in held or is_ground_name(net):
            continue
        users = [p.id for p in pins if p.type == "power_in" and models[p.ref].write is not None]
        others = [p.id for p in pins if p.type == "power_in" and models[p.ref].write is None and models[p.ref].kind not in ("dnp", "excluded")]
        if users or others:
            out.append({"net": net, "pins": users + others, "volts": net_voltage(net), "modelled": bool(users)})
    return sorted(out, key=lambda x: (not x["modelled"], -len(x["pins"])))
