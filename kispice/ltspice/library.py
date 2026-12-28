"""Read an LTspice model library: files, definitions, symbols and an index.

Nothing here decodes encrypted or binary files. They are listed by name only.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from ..safety import Refused, check_file, foreign_host, normalize, refuse_network, trust

_OPEN = {"(": ")", "{": "}", "[": "]"}
_HSPICE = {"macro": ".subckt", "eom": ".ends"}
_KEY = re.compile(r"([A-Za-z_][\w.\[\]]*)\s*=(?!=)")
_EXPR_KEYS = {"v", "i", "r", "q", "flux", "value", "table", "tbl", "laplace", "freq", "g", "p"}
_MODEL_PREFIX = "dqmjzsownau"
# The digital parts of PSpice that ngspice can convert, as "U1 nand(2) DPWR DGND nodes timing-model io-model".
LOGIC = re.compile(r"u\S*\s+((?:and|nand|or|nor|xor|nxor|buf|inv)(?:3a|3|a)?|aoi?|oai?|dff|jkff|srff|dltch|dlyline|pullup|pulldn|logicexp|pindly|constraint)"
                   r"\s*(\([^)]*\))?\s+(\S+)\s+(\S+)\s+(.*)$", re.I | re.S)
_OPTIONAL = re.compile(r"\boptional\s*:(.*?)(?=\bparams\s*:|\btext\s*:|$)", re.I)
CACHE_VERSION = 4
MODEL_FOLDER = "kispice-models"  # the folder of a project for the model files that the user adds


class Definition:
    """One .subckt or .model with its complete text in logical lines."""

    __slots__ = ("name", "kind", "mtype", "path", "line", "pins", "params", "lines")

    def __init__(self, name: str, kind: str, mtype: str = "", path: str = "", line: int = 0,
                 pins: Optional[List[str]] = None, params: Optional[Dict[str, str]] = None,
                 lines: Optional[List[str]] = None) -> None:
        self.name = name
        self.kind = kind
        self.mtype = mtype
        self.path = path
        self.line = line
        self.pins = pins if pins is not None else []
        self.params = params if params is not None else {}
        self.lines = lines if lines is not None else []

    def __repr__(self) -> str:
        return "Definition(%r, %r, %r, pins=%r)" % (self.name, self.kind, self.mtype, self.pins)


class LibFile:
    """A model file and what it defines."""

    __slots__ = ("path", "status", "encoding", "defs", "includes", "globals", "duplicates")

    def __init__(self, path: str, status: str = "text", encoding: str = "") -> None:
        self.path = path
        self.status = status
        self.encoding = encoding
        self.defs: Dict[str, Definition] = {}
        self.includes: List[str] = []
        self.globals: List[str] = []
        self.duplicates: Set[str] = set()


class Entry(NamedTuple):
    """One part in the index: a symbol of LTspice, or a model without a symbol.

    model is the definition that the part uses, and params are the values that its symbol gives to the model.
    """

    name: str
    kind: str
    mtype: str
    status: str
    file: str
    symbol: Optional[str]
    pins: List[str]
    description: str
    model: str
    params: str


class Pin(NamedTuple):
    name: str
    spice_order: int
    x: int
    y: int
    side: str


class Symbol:
    """An LTspice symbol: pins, attributes and raw graphics. pins has the order of SPICE, written the order of the file."""

    __slots__ = ("path", "pins", "written", "attrs", "graphics")

    def __init__(self, path: str) -> None:
        self.path = path
        self.pins: List[Pin] = []
        self.written: List[Pin] = []
        self.attrs: Dict[str, str] = {}
        self.graphics: List[Tuple] = []


class Extract:
    """The definitions a name needs, dependencies first. files are the files that were read, and the places at which the missing ones can come.

    missing has the names of all that was not found, and absent only the files of them.
    """

    __slots__ = ("defs", "missing", "absent", "globals", "files", "notes")

    def __init__(self) -> None:
        self.defs: List[Definition] = []
        self.missing: List[str] = []
        self.absent: List[str] = []
        self.globals: List[str] = []
        self.files: List[str] = []
        self.notes: List[str] = []


def decode(data: bytes) -> Tuple[str, str]:
    """Decode bytes as UTF-16, UTF-8 or cp1252."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace"), "utf-16"
    head = data[:400]
    if head and head[1::2].count(0) > len(head) // 4:
        return data.decode("utf-16-le", "replace"), "utf-16-le"
    if head and head[0::2].count(0) > len(head) // 4:
        return data.decode("utf-16-be", "replace"), "utf-16-be"
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", "replace"), "utf-8"
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return data.decode("cp1252"), "cp1252"
        except UnicodeDecodeError:
            return data.decode("latin-1"), "latin-1"
    return text, "ascii" if len(text) == len(data) else "utf-8"


def read_text(path) -> Tuple[str, str]:
    """Return (text, encoding) of a file."""
    check_file(path)
    return decode(Path(path).read_bytes())


def logical_lines(text: str) -> List[Tuple[int, str]]:
    """Join continuation lines and remove comments. Return (line number, text)."""
    out: List[Tuple[int, str]] = []
    for number, raw in enumerate(re.split(r"\r\n|\n|\r", text), 1):
        line = raw.split(";", 1)[0].strip().replace("\0", "")
        if not line or line[0] == "*":
            continue
        if line[0] == "+" and out:
            out[-1] = (out[-1][0], out[-1][1] + " " + line[1:].strip())
        elif line[0] != "+":
            out.append((number, re.sub(r"(?i)^\.(macro|eom)\b", lambda m: _HSPICE[m.group(1).lower()], line)))
    return out


def split_top(text: str, seps: str = " \t") -> List[str]:
    """Split at separators outside brackets and quotes."""
    out: List[str] = []
    stack: List[str] = []
    word: List[str] = []
    quote = ""
    for ch in text:
        if quote:
            word.append(ch)
            if ch == quote:
                quote = ""
            continue
        if not stack and ch in seps:
            if word:
                out.append("".join(word))
                word = []
            continue
        if ch in "\"'":
            quote = ch
        elif ch in _OPEN:
            stack.append(_OPEN[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
        word.append(ch)
    if word:
        out.append("".join(word))
    return out


def _depth_map(text: str) -> List[bool]:
    flags: List[bool] = []
    stack: List[str] = []
    quote = ""
    for ch in text:
        flags.append(not stack and not quote)
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in _OPEN:
            stack.append(_OPEN[ch])
        elif stack and ch == stack[-1]:
            stack.pop()
    return flags


def parse_fields(text: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """Split a line into positional words and (key, value) pairs.

    A value that is an expression keeps its spaces. Words after a plain value
    count as positional words.
    """
    top = _depth_map(text)
    keys = []
    last = -1
    for match in _KEY.finditer(text):
        start = match.start()
        if start <= last or not top[start]:
            continue
        if start and not (text[start - 1] in " \t,)}'\""):
            continue
        keys.append(match)
        last = match.end() - 1
    first = keys[0].start() if keys else len(text)
    words = split_top(text[:first], " \t,")
    pairs: List[Tuple[str, str]] = []
    for index, match in enumerate(keys):
        end = keys[index + 1].start() if index + 1 < len(keys) else len(text)
        value = text[match.end():end].strip().rstrip(",").strip()
        key = match.group(1)
        if key.lower() not in _EXPR_KEYS and value:
            parts = split_top(value)
            if len(parts) > 1 and not _is_expression(parts):
                value = parts[0]
                words.extend(p for p in parts[1:] if p != ",")
        pairs.append((key, value))
    return words, pairs


def _is_expression(parts: Sequence[str]) -> bool:
    operators = "+-*/^|&<>=?:"
    return any(a[-1] in operators + "," or b[0] in operators + "(," for a, b in zip(parts, parts[1:]))


def plain_call(line: str) -> str:
    """Return an X or .subckt line without the word "params:", and without the braces that IsSpice writes around all parameters."""
    line = re.sub(r"(?i)\bparams\s*:", " ", line)
    return re.sub(r"(?<![=\s])\s*\{\s*([A-Za-z_]\w*\s*=(?!=)[^{}]*)\}\s*$", r" \1", line)


def parse_subckt(line: str) -> Tuple[str, List[str], Dict[str, str]]:
    """Return name, pins and default parameters of a .subckt line. The optional nodes of PSpice are not among the pins."""
    line = plain_call(_OPTIONAL.sub(" ", line))
    body = line.split(None, 1)[1] if " " in line or "\t" in line else ""
    words, pairs = parse_fields(body)
    if not words:
        return "", [], {}
    return words[0], words[1:], {k: v for k, v in pairs}


def optional_nodes(line: str) -> List[Tuple[str, str]]:
    """Return the optional nodes of a .subckt line of PSpice, each with the node that it joins when a call does not give it."""
    found = _OPTIONAL.search(line)
    return parse_fields(found.group(1))[1] if found else []


def split_logic(rest: str, kind: str) -> Tuple[List[str], List[str], str]:
    """Split the end of a digital line into its nodes, its models and the text of its function, as "LOGIC: y = {~a}"."""
    head = re.split(r"\b\w+\s*:", rest, maxsplit=1)[0]
    words = parse_fields(head)[0]
    count = 1 if kind.lower() in ("pullup", "pulldn", "pindly") else 2
    return words[:-count], words[-count:], rest[len(head):]


def parse_model(line: str) -> Tuple[str, str, Dict[str, str], List[str], str]:
    """Return name, type, parameters, flags and AKO base of a .model line."""
    parts = line.split(None, 2)
    if len(parts) < 3:
        return (parts[1] if len(parts) > 1 else ""), "", {}, [], ""
    name, rest = parts[1], parts[2].strip()
    base = ""
    match = re.match(r"(?i)ako\s*:\s*(\S+)\s*(.*)$", rest)
    if match:
        base, rest = match.group(1), match.group(2)
    match = re.match(r"([A-Za-z_]\w*)\s*(.*)$", rest, re.S)
    if not match:
        return name, "", {}, [], base
    mtype, body = match.group(1), match.group(2).strip()
    if body.startswith("("):
        body = body[1:]
        flags = _depth_map(body)
        for index, ch in enumerate(body):
            if ch == ")" and flags[index]:
                body = body[:index] + " " + body[index + 1:]
                break
    while body.endswith(")") and body.count(")") > body.count("("):
        body = body[:-1].rstrip()
    words, pairs = parse_fields(body.replace(",", " ") if "(" not in body and "{" not in body else body)
    return name, mtype.upper(), {k.lower(): v for k, v in pairs}, words, base


def parse_text(text: str, path: str = "") -> LibFile:
    """Parse model text."""
    lib = LibFile(path)
    stack: List[Definition] = []
    for number, line in logical_lines(normalize(text)):
        low = line.lower()
        word = low.split(None, 1)[0]
        if word == ".subckt":
            name, pins, params = parse_subckt(line)
            stack.append(Definition(name, "subckt", "", path, number, pins, params, [line]))
            continue
        if word.startswith(".ends"):
            if stack:
                _close(lib, stack, line)
            continue
        if stack:
            stack[-1].lines.append(line)
            continue
        if word == ".model":
            name, mtype, params, _, _ = parse_model(line)
            if name:
                lib.defs.setdefault(name.lower(), Definition(name, "model", mtype, path, number, [], params, [line]))
        elif word in (".lib", ".include", ".inc"):
            target = include_target(line)
            if target:
                lib.includes.append(target)
        elif word in (".param", ".params", ".func", ".option", ".options"):
            lib.globals.append(line)
    while stack:
        _close(lib, stack, ".ends")
    return lib


def _norm_body(definition: Definition) -> List[str]:
    return [" ".join(ln.lower().split()) for ln in definition.lines[:-1]]


def _close(lib: LibFile, stack: List[Definition], line: str) -> None:
    done = stack.pop()
    done.lines.append(".ends " + done.name)
    if stack:
        stack[-1].lines.extend(done.lines)
    else:
        key = done.name.lower()
        old = lib.defs.get(key)
        if old is not None:
            if _norm_body(old) != _norm_body(done):
                lib.duplicates.add(key)
            return
        lib.defs[key] = done


def include_target(line: str) -> str:
    """File name of a .lib or .include line. A name in quotes can have the name of a section after it."""
    parts = line.split(None, 1)
    quoted = re.match(r"([\"'])(.*?)\1", parts[1]) if len(parts) > 1 else None
    return quoted.group(2).strip() if quoted else parts[1].strip().strip("\"'").strip() if len(parts) > 1 else ""


_loaded: Dict[Tuple[str, int, int], LibFile] = {}


def _status(data: bytes) -> str:
    head = data[:200]
    if b"<Binary File>" in head:
        return "binary"
    if re.search(rb"(?i)encrypted", head) or re.search(rb"(?i)\$cdnencstart", data):
        return "encrypted"
    plain = head.replace(b"\0", b"")
    if plain and sum(b < 9 or 13 < b < 32 for b in plain) > len(plain) // 10:
        return "binary"
    return "text"


def load(path) -> LibFile:
    """Read one file. The result is cached by path, time and size."""
    path = str(path)
    target = Path(path)
    try:
        info = check_file(path)
    except OSError:
        return LibFile(path, "missing")
    key = (path, info.st_mtime_ns, info.st_size)
    if key in _loaded:
        return _loaded[key]
    try:
        data = target.read_bytes()
    except OSError:
        return LibFile(path, "missing")
    status = _status(data)
    if status == "text":
        text, encoding = decode(data)
        lib = parse_text(text, path)
        lib.encoding = encoding
    else:
        lib = LibFile(path, status)
    _loaded[key] = lib
    return lib


_last_database = None


def database_info():
    """Return the database unpack info from the last find_ltspice() call, or None."""
    return _last_database


def _lib_roots() -> List[Path]:
    home = Path.home()
    roots: List[Path] = []
    if sys.platform == "darwin":
        support = home / "Library" / "Application Support" / "LTspice"
        roots.append(support / "lib")
        roots.extend(sorted((support / "Bottles").glob("*/drive_c/users/*/AppData/Local/LTspice/lib")))
        roots.append(home / "Documents" / "LTspiceXVII" / "lib")
    elif sys.platform == "win32":
        for name in ("LOCALAPPDATA", "USERPROFILE", "ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(name)
            if not base:
                continue
            if name == "USERPROFILE":
                roots.append(Path(base) / "Documents" / "LTspiceXVII" / "lib")
            else:
                roots.extend(Path(base) / p / "lib" for p in ("LTspice", "ADI/LTspice", "LTC/LTspiceXVII", "LTC/LTspiceIV"))
    else:
        prefix = Path(os.environ.get("WINEPREFIX") or home / ".wine")
        for pattern in ("users/*/AppData/Local/LTspice/lib", "users/*/Documents/LTspiceXVII/lib",
                        "users/*/My Documents/LTspiceXVII/lib", "Program Files*/LTC/*/lib", "Program Files/ADI/LTspice/lib"):
            roots.extend(sorted((prefix / "drive_c").glob(pattern)))
    return [p for p in roots if (p / "sub").is_dir() or (p / "cmp").is_dir()]


def find_ltspice_path() -> Optional[Path]:
    """Return the path of the LTspice lib folder or LTspiceLib.db without unpacking."""
    from . import database

    override = os.environ.get("KISPICE_LTSPICE")
    if override:
        for raw in override.split(os.pathsep):
            if not raw:
                continue
            trust(raw)
            p = Path(raw)
            if p.is_file():
                return p
            if p.is_dir():
                if (p / "lib" / "sub").is_dir():
                    return p / "lib"
                if (p / "sub").is_dir() or (p / "cmp").is_dir():
                    return p
                if (p / database.DB_NAME).is_file():
                    return p / database.DB_NAME
                return p
        return None
    folders = _lib_roots()
    if folders:
        return folders[0]
    dbs = database.find_databases()
    return dbs[0] if dbs else None


def find_ltspice() -> List[Path]:
    """Return the LTspice lib folders on this machine, unpacking LTspiceLib.db if needed."""
    global _last_database
    _last_database = None
    override = os.environ.get("KISPICE_LTSPICE")
    if override:
        from dataclasses import replace as _replace
        from . import database
        from ..kicad.cli import cache_dir

        out: List[Path] = []
        failed = None
        for raw in override.split(os.pathsep):
            if not raw:
                continue
            trust(raw)
            p = Path(raw)
            if p.is_file():
                info = database.unpack_info(p, cache_dir())
                if info.folder is not None and info.files > 0:
                    _last_database = info
                    out.append(info.folder)
                elif failed is None:
                    reason = info.reason or "Database contains no usable library files."
                    failed = _replace(info, folder=None, reason=reason)
            elif p.is_dir():
                if (p / "lib" / "sub").is_dir():
                    out.append(p / "lib")
                elif (p / "sub").is_dir() or (p / "cmp").is_dir():
                    out.append(p)
                elif (p / database.DB_NAME).is_file():
                    info = database.unpack_info(p / database.DB_NAME, cache_dir())
                    if info.folder is not None and info.files > 0:
                        _last_database = info
                        out.append(info.folder)
                    elif failed is None:
                        reason = info.reason or "Database contains no usable library files."
                        failed = _replace(info, folder=None, reason=reason)
                else:
                    out.append(p)
        if not out and failed is not None:
            _last_database = failed
        return out
    folders = _lib_roots()
    if folders:
        return folders
    from dataclasses import replace as _replace
    from . import database

    dbs = database.find_databases()
    if dbs:
        from ..kicad.cli import cache_dir

        cache = cache_dir()
        for db in dbs:
            info = database.unpack_info(db, cache)
            if info.folder is not None and info.files > 0:
                _last_database = info
                return [info.folder]
            if _last_database is None:
                reason = info.reason or "Database contains no usable library files."
                _last_database = _replace(info, folder=None, reason=reason)
    return []


def _side(x: int, y: int, justify: str) -> str:
    for word, side in (("LEFT", "left"), ("RIGHT", "right"), ("TOP", "top"), ("BOTTOM", "bottom")):
        if word in justify.upper():
            return side
    if abs(x) >= abs(y):
        return "left" if x < 0 else "right"
    return "top" if y < 0 else "bottom"


def _numbers(words: Iterable[str]) -> List[int]:
    out = []
    for word in words:
        try:
            out.append(int(float(word)))
        except (ValueError, OverflowError):
            break
    return out


def read_asy(path) -> Symbol:
    """Read an LTspice symbol file."""
    symbol = Symbol(str(path))
    current: Optional[Dict] = None
    pins: List[Dict] = []
    text = read_text(path)[0].translate({0xA0: " "})
    for line in text.splitlines():
        words = line.split()
        if not words:
            continue
        kind = words[0]
        if kind == "PIN":
            xy = _numbers(words[1:3])
            current = {"x": xy[0] if xy else 0, "y": xy[1] if len(xy) > 1 else 0,
                       "just": words[3] if len(words) > 3 else "", "name": "", "order": len(pins) + 1}
            pins.append(current)
        elif kind == "PINATTR" and current is not None and len(words) > 1:
            value = line.split(None, 2)[2].strip() if len(words) > 2 else ""
            if words[1] == "PinName":
                current["name"] = value
            elif words[1] == "SpiceOrder" and _numbers([value]):
                current["order"] = _numbers([value])[0]
        elif kind == "SYMATTR" and len(words) > 2:
            symbol.attrs[words[1]] = line.split(None, 2)[2].strip()
        elif kind == "SymbolType" and len(words) > 1:
            symbol.attrs["SymbolType"] = words[1]
        elif kind in ("LINE", "RECTANGLE", "CIRCLE", "ARC"):
            symbol.graphics.append((kind, words[1] if len(words) > 1 else "Normal", _numbers(words[2:])))
        elif kind == "TEXT" and len(words) > 4:
            symbol.graphics.append((kind, words[3], _numbers(words[1:3]) + _numbers(words[4:5]),
                                    line.split(None, 5)[5] if len(words) > 5 else ""))
    symbol.written = [Pin(p["name"], p["order"], p["x"], p["y"], _side(p["x"], p["y"], p["just"])) for p in pins]
    symbol.pins = sorted(symbol.written, key=lambda p: p.spice_order)
    return symbol


def symbol_call(symbol: Symbol) -> Tuple[str, str, str]:
    """Return the model, the parameters and the model file that LTspice writes into its netlist for a symbol of a subcircuit."""
    get = lambda key: symbol.attrs.get(key, "").strip()
    file, second = get("SpiceModel"), get("Value2")
    if re.search(r"(?i)\.(lib|sub)$", file):
        text = second or get("Value")
    else:
        alone = second and not file and not re.match(r"\S+\s*=", second)
        words = [second] if alone else [file, get("Value"), second]
        text, file = " ".join(words + [get("SpiceLine"), get("SpiceLine2")]), get("ModelFile")
    model, params = (text.split(None, 1) + ["", ""])[:2]
    return model, params.strip(), file


def _base(name: str) -> str:
    return re.split(r"[\\/]", name)[-1]


class LtIndex:
    """Search the parts of one LTspice lib folder."""

    def __init__(self, libdir, cache_file=None) -> None:
        self.libdir = Path(libdir)
        self.entries: List[Entry] = []
        stamp = self._stamp()
        if cache_file is None or not self._restore(Path(cache_file), stamp):
            self._build()
            if cache_file is not None:
                self._store(Path(cache_file), stamp)
        self._by_name: Dict[str, Entry] = {}
        for entry in self.entries:
            old = self._by_name.get(entry.name.lower())
            if old is None or (old.status != "text" and entry.status == "text"):
                self._by_name[entry.name.lower()] = entry

    def _stamp(self) -> str:
        stamps = [str(CACHE_VERSION), str(self.libdir)]
        for part in ("sub", "cmp", "sym"):
            for folder, _, files in os.walk(self.libdir / part):
                stamps.append("%s:%d:%d" % (folder, os.stat(folder).st_mtime_ns, sum(1 for n in files if not n.startswith("._"))))
        for path in sorted((self.libdir / "cmp").glob("*")):
            if path.name.startswith("._"):
                continue
            stat = path.stat()
            stamps.append("%s:%d:%d" % (path.name, stat.st_mtime_ns, stat.st_size))
        return "|".join(stamps)

    def _restore(self, cache: Path, stamp: str) -> bool:
        try:
            data = json.loads(cache.read_text("utf-8"))
            if data["stamp"] != stamp:
                return False
            self.entries = [Entry(*row) for row in data["entries"]]
            return True
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def _store(self, cache: Path, stamp: str) -> None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        part = cache.with_name(cache.name + ".part")
        part.write_text(json.dumps({"stamp": stamp, "entries": self.entries}), "utf-8")
        os.replace(part, cache)

    def _build(self) -> None:
        symbols: List[Tuple[str, Symbol]] = []
        for path in self._files("sym", (".asy",)):
            try:
                symbols.append((path, read_asy(path)))
            except (OSError, ValueError):
                continue
        libs: Dict[str, LibFile] = {}
        place: Dict[str, str] = {}
        first: Dict[str, Definition] = {}
        for part, endings in (("sub", (".lib", ".sub", ".mod", ".cir", ".inc")), ("cmp", ("",))):
            for path in self._files(part, endings):
                libs[path] = lib = self._peek(path)
                place[os.path.relpath(path, self.libdir / part).replace("\\", "/").lower()] = path
                place.setdefault(os.path.basename(path).lower(), path)
                for definition in lib.defs.values():
                    first.setdefault(definition.name.lower(), definition)
        users: Dict[str, List[Tuple[str, Symbol]]] = {}
        done: Set[str] = set()
        for path, symbol in symbols:
            model, params, target = symbol_call(symbol)
            if symbol.attrs.get("Prefix", "")[:1].upper() != "X" or not model:
                continue
            source = place.get(target.replace("\\", "/").lower()) or place.get(_base(target).lower(), "")
            lib = libs.get(source) or LibFile(source, "missing")
            found = lib.defs.get(model.lower()) or first.get(model.lower())
            status = "text" if found else "missing" if lib.status == "text" else lib.status
            name = os.path.basename(path)[:-4]
            self.entries.append(Entry(name, found.kind if found else "subckt", found.mtype if found else "", status, found.path if found else source, path,
                                      [p.name for p in symbol.pins], symbol.attrs.get("Description", ""), found.name if found else model, params))
            users.setdefault(model.lower(), []).append((path, symbol))
            done.update((source, name.lower()) if found else (source,))
        for path, lib in libs.items():
            if lib.status != "text" and path not in done:
                stem = os.path.splitext(os.path.basename(path))[0]
                self.entries.append(Entry(stem, "subckt", "", lib.status, path, None, [], "", stem, ""))
            for definition in lib.defs.values():
                if definition.name.lower() in done:
                    continue
                using = users.get(definition.name.lower(), [])
                drawn = next((p for p, s in using if [q.spice_order for q in s.pins] == list(range(1, len(definition.pins) + 1))), None)
                names = [os.path.basename(p)[:-4] for p, _ in using]
                text = "Model of %s%s" % (", ".join(names[:3]), " and %d more" % (len(names) - 3) if len(names) > 3 else "") if names else ""
                self.entries.append(Entry(definition.name, definition.kind, definition.mtype, "text", path, drawn, definition.pins, text, definition.name, ""))

    def _files(self, part: str, endings: Tuple[str, ...]) -> Iterable[str]:
        for folder, dirs, files in os.walk(self.libdir / part):
            dirs.sort()
            for name in sorted(files):
                if not name.startswith("._") and name.lower().endswith(endings):
                    yield os.path.join(folder, name)

    @staticmethod
    def _peek(path: str) -> LibFile:
        """Classify by the first bytes, then parse only text."""
        try:
            check_file(path)
            with open(path, "rb") as handle:
                status = _status(handle.read(200))
        except (OSError, ValueError):
            return LibFile(path, "missing")
        return load(path) if status == "text" else LibFile(path, status)

    def get(self, name: str) -> Optional[Entry]:
        """Return the entry with this name. Text wins over encrypted."""
        return self._by_name.get(name.lower())

    def search(self, query: str, limit: int = 50) -> List[Entry]:
        """Find parts whose name or description holds every word of the query."""
        words = query.lower().split()
        ranked = []
        for index, entry in enumerate(self.entries):
            name = entry.name.lower()
            text = " ".join((name, entry.model.lower(), entry.description.lower()))
            if words and not all(w in text for w in words):
                continue
            first = words[0] if words else ""
            rank = 0 if name == query.lower() else 1 if name.startswith(first) else 2 if first in name else 3
            ranked.append((rank, entry.status != "text", len(name), index))
        ranked.sort()
        return [self.entries[row[3]] for row in ranked[:limit]]


def _places(target: str, base: str, search_dirs: Sequence) -> List[Tuple[str, List[str]]]:
    """Return where LTspice looks for a file: folders, each with the parts of the path in it."""
    parts = [p for p in re.split(r"[\\/]+", target) if p not in ("", ".")]
    folders = ([os.path.dirname(base)] if base else []) + [str(d) for d in search_dirs]
    return [(folder, tail) for folder in folders for tail in (parts, parts[-1:])] if parts else []


def _is_full(target: str) -> bool:
    return re.match(r"^([A-Za-z]:)?[\\/]", target) is not None


def find_file(target: str, base: str, search_dirs: Sequence) -> Optional[str]:
    refuse_network(target)
    if _is_full(target) and os.path.isfile(target):
        return target
    return next(filter(None, (_walk_nocase(folder, tail) for folder, tail in _places(target, base, search_dirs))), None)


def expected(target: str, base: str, search_dirs: Sequence) -> List[str]:
    """Return the paths at which a missing file can come."""
    return ([target] if _is_full(target) else []) + list(dict.fromkeys(os.path.join(folder, *tail) for folder, tail in _places(target, base, search_dirs)))


def _walk_nocase(folder: str, parts: Sequence[str]) -> Optional[str]:
    if foreign_host(folder):
        return None
    for part in parts:
        direct = os.path.join(folder, part)
        if not os.path.exists(direct):
            try:
                names = [n for n in os.listdir(folder) if n.lower() == part.lower()]
            except OSError:
                return None
            if not names:
                return None
            direct = os.path.join(folder, names[0])
        folder = direct
    return folder if os.path.isfile(folder) else None


_AFTER_MODEL = re.compile(r"(?i)[-+]?(\d+\.?\d*|\.\d+)(e[-+]?\d+)?[a-z]?|\{.*\}|on|off")  # the area of a device, and its first state


def references(line: str) -> Tuple[str, List[str]]:
    """Return the kind and the candidate names one element line refers to."""
    prefix = line[0].lower()
    if prefix == "x":
        words, _ = parse_fields(plain_call(line))
        return "subckt", words[-1:] if len(words) > 1 else []
    logic = LOGIC.match(line) if prefix == "u" else None
    if logic:
        return "maybe", split_logic(logic.group(5), logic.group(1))[1][:1]
    if prefix == "a":
        return "maybe", parse_fields(line)[0][-1:]
    if prefix in _MODEL_PREFIX:
        first = {"d": 3, "q": 4, "j": 4, "z": 4, "m": 4, "s": 5, "w": 4, "o": 5, "u": 4}.get(prefix, 3)
        words, _ = parse_fields(line)
        return "model", words[first:first + 3]
    if prefix in "rcl":
        words, _ = parse_fields(line)
        return "maybe", [w for w in words[3:4] if re.match(r"[A-Za-z_]", w)]
    return "", []


def extract(name: str, files: Sequence[LibFile], search_dirs: Sequence = ()) -> Extract:
    """Collect a definition and everything it needs."""
    result = Extract()
    pool: List[LibFile] = list(files)
    known = {os.path.realpath(f.path) for f in pool if f.path and not foreign_host(f.path)}  # two files that include each other through ".." get a longer name each time
    lost: List[str] = []
    done: Dict[str, bool] = {}

    def include(target: str, base: str) -> Optional[str]:
        try:
            path = find_file(target, base, search_dirs)
        except Refused as exc:
            if str(exc) not in result.missing:
                result.missing.append(str(exc))
            return None
        if path is None:
            lost.extend(expected(target, base, search_dirs))
            if target not in result.missing:
                result.missing.append(target)
                result.absent.append(target)
            return None
        if os.path.realpath(path) not in known:
            known.add(os.path.realpath(path))
            try:
                lib = load(path)
            except Refused as exc:
                if str(exc) not in result.missing:
                    result.missing.append(str(exc))
                return None
            if lib.status == "text":
                pool.append(lib)
            else:
                lost.append(path)
                result.missing.append("%s (%s)" % (target, lib.status))
                return None
        return path

    def lookup(key: str) -> Tuple[Optional[Definition], Optional[LibFile]]:
        index = 0
        while index < len(pool):
            lib = pool[index]
            if key in lib.defs:
                return lib.defs[key], lib
            pending, lib_includes = lib.includes, []
            for target in pending:
                include(target, lib.path)
            index += 1
        return None, None

    def need(key: str, shown: str, strict: bool) -> bool:
        if key in done:
            return done[key]
        definition, owner = lookup(key)
        if definition is None:
            if strict and shown not in result.missing:
                result.missing.append(shown)
            return False
        if owner is not None and definition.kind == "subckt" and key in owner.duplicates:
            note = "The file defines .subckt %s more than once with different content. KiSpice uses the first definition." % definition.name
            if note not in result.notes:
                result.notes.append(note)
        done[key] = True
        scan(definition)
        result.defs.append(definition)
        return True

    def scan(definition: Definition) -> None:
        if definition.kind == "model":
            base = parse_model(definition.lines[0])[4]
            if base:
                need(base.lower(), base, True)
            return
        local: Set[str] = set()
        for line in definition.lines[1:]:
            words = line.split(None, 2)
            if words[0].lower() in (".model", ".subckt") and len(words) > 1:
                local.add(words[1].lower())
        for line in definition.lines[1:]:
            low = line.lower()
            if low.startswith((".lib", ".inc")):
                include(include_target(line), definition.path)
            elif low.startswith(".model"):
                base = parse_model(line)[4]
                if base and base.lower() not in local:
                    need(base.lower(), base, True)
        for line in definition.lines[1:]:
            if line[0] == ".":
                continue
            kind, names = references(line)
            found = [n for n in names if n.lower() in local or need(n.lower(), n, False)]
            if names and not found and kind in ("subckt", "model"):
                named = [n for n in names if kind == "subckt" or not _AFTER_MODEL.fullmatch(n)]  # the fourth node of a MOSFET can be in front of the model
                shown = named[-1] if named else next((n for n in names if n[0] == "{"), names[0])
                if shown not in result.missing:
                    result.missing.append(shown)

    need(name.lower(), name, True)
    complete = not result.missing
    used = {d.path for d in result.defs}
    # Follow top-level .include lines of used files so param-only includes load and missing ones are reported.
    expanded: Set[str] = set()
    queue = [lib for lib in pool if lib.path in used]
    while queue:
        lib = queue.pop(0)
        if lib.path in expanded:
            continue
        expanded.add(lib.path)
        for target in lib.includes:
            path = include(target, lib.path)
            if path and not foreign_host(path):
                real = os.path.realpath(path)
                inc = next((f for f in pool if f.path and not foreign_host(f.path) and os.path.realpath(f.path) == real), None)
                if inc is not None and not inc.defs:
                    used.add(inc.path)
                    queue.append(inc)
    if complete and result.missing:  # the model does not need them, or only a parameter of them, and ngspice names an unknown parameter
        result.notes.append("KiSpice cannot read these files that the model file includes: %s. It found all parts of the model without them." % ", ".join(t.rstrip(".") for t in result.missing[:4]))
        result.missing, result.absent = [], []
    for lib in pool:
        if lib.path in used or not lib.path:
            result.globals.extend(g for g in lib.globals if g not in result.globals)
    result.files = list(dict.fromkeys([lib.path for lib in pool if lib.path] + lost))
    return result
