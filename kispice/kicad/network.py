"""Refuse a project that makes kicad-cli open a file on another computer.

Windows sends the login of the user to the computer in a file name such as //server/share/a.lib, so a project from another person could collect it.
kicad-cli opens these files (measured with 10.0.8): the sheets, the model file of a symbol with the files that it includes, the drawing sheet,
and the symbol library table with the tables in it. It reads a name in more ways than a program expects, so a name that KiSpice cannot work out is refused too.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from .. import safety
from ..safety import Refused
from . import sexpr
from .sexpr import child, children, properties, value

_VARIABLE = re.compile(r"\$\{(\w+)\}")
_START = re.compile(r"\$\{(\w+)\}(?:[\\/](?![\\/])|$)")
_UNKNOWN = re.compile(r"\$[\w({:]|@\{|%[\w:]+%")  # KiCad also reads $X, $(X), %X% and the expression @{...}
_OF_KICAD = re.compile(  # KiCad gives these a value from the schematic
    r"(?:ISSUE_|CURRENT_)?DATE|REVISION|TITLE|COMPANY|COMMENT\d+|PAPER|LAYER|SHEET\w*|FILE\w*|PROJECT\w*|VARIANT\w*|VCS\w*|\w*REFERENCE|VALUE|FOOTPRINT\w*"
    r"|DATASHEET|DESCRIPTION|KEYWORDS|UNIT|SYMBOL\w*|\w*NET_\w+|PIN_\w+|EXCLUDE_\w+|DNP|OP|CONNECTION_TYPE", re.I)
_COMMENT = re.compile(r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*.*?\*/', re.S)
_INCLUDE = re.compile(r"^[^\S\n]*\.inc\w*(.*)$", re.I | re.M)
_QUOTED = re.compile(r"\"([^\"]*)\"|'([^']*)'")
_OLD_SHEETS = 20200310  # up to this version of the file format, KiCad takes the second field of a sheet for its file name


def read_settings(root: Path) -> Dict[str, Any]:
    """Return the project file. KiCad permits comments in it."""
    path = root.with_suffix(".kicad_pro")
    if not path.exists():
        return {}
    text = safety.read_text(path).lstrip("\ufeff")
    data = json.loads(_COMMENT.sub(lambda m: m.group(1) or " ", text)) if text.strip() else {}
    if not isinstance(data, dict):
        raise ValueError("%s is not a KiCad project" % path.name)
    return data


def _paths_of_kicad() -> Dict[str, str]:
    """Return the paths that the user gave in KiCad (Preferences > Configure Paths)."""
    given = os.environ.get("KICAD_CONFIG_HOME")
    base = Path(given or os.path.join(os.environ.get("APPDATA", ""), "kicad"))
    out: Dict[str, str] = {}
    for file in [base / "kicad_common.json"] + sorted(base.glob("*/kicad_common.json")):
        try:
            found = json.loads(file.read_text("utf-8"))["environment"]["vars"]
            out.update((str(k).upper(), str(v)) for k, v in found.items() if v)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return out


class Names:
    """The file names in a project, as KiCad reads them."""

    def __init__(self, folder: Path, settings: Dict[str, Any]):
        self.folder = folder
        given = settings.get("text_variables")
        self.variables = {str(k): str(v) for k, v in given.items()} if isinstance(given, dict) else {}
        self.fields: Set[str] = set()  # a field of a symbol or a sheet comes before a variable with the same name
        self._paths: Optional[Dict[str, str]] = None

    def add(self, tree: List[Any]) -> None:
        """Take the names of the fields in a sheet file."""
        for node in children(tree, "sheet") + _symbols(tree):
            self.fields.update(name.lower() for name, _ in properties(node))

    def _outside(self, name: str) -> Optional[str]:
        """Return the value of a variable that the project cannot change, "" when only KiCad knows the value, or None."""
        if self._paths is None:
            self._paths = _paths_of_kicad()
        if name.upper() == "KIPRJMOD":
            return str(self.folder)
        return os.environ.get(name) or self._paths.get(name.upper()) or ("" if name.upper().startswith("KICAD") else None)

    def _unsure(self, name: str) -> bool:
        return name.lower() in self.fields or name in sexpr.NAMES or bool(_OF_KICAD.fullmatch(name))

    def expand(self, name: str) -> str:
        """Put in the text variables of the project. A name that can have two meanings stays."""
        def text_of(m: "re.Match[str]") -> str:
            key = m.group(1)
            clear = key in self.variables and not self._unsure(key) and self._outside(key) is None
            return self.variables[key] if clear else m.group()

        return _VARIABLE.sub(text_of, name)

    def _forms(self, name: str) -> List[str]:
        """Return the name, and the name without the {slash} forms. KiCad replaces them again and again in some fields, and not at all in others."""
        first = text = self.expand(name)
        while sexpr.unescape(text) != text:
            text = sexpr.unescape(text)
        return list(dict.fromkeys((first, text)))

    def _start(self, text: str) -> Tuple[Optional[str], str]:
        """Return the value of the variable at the start of a name, and the rest of the name."""
        found = _START.match(text)
        if not found or found.group(1) in self.variables or self._unsure(found.group(1)):
            return None, text
        known = self._outside(found.group(1))
        return (None, text) if known is None else (known, text[found.end():])

    def check(self, name: str) -> None:
        """Raise Refused when the name can lead to another computer."""
        if not safety.guarded():
            return
        for text in self._forms(name):
            start, rest = self._start(text)
            if _UNKNOWN.search(rest):
                raise Refused(
                    "KiSpice cannot work out the file name %s in the project. A name like this can lead to another computer, and Windows would send your login to it. "
                    "Write the name in full, or set KISPICE_NETWORK_FILES=1 when you trust the project." % name
                )
            if start is None:
                safety.refuse_network(rest, self.folder)

    def path(self, name: str) -> str:
        """Return the name of a sheet file with the values of its variables."""
        text = self.expand(name)
        start, rest = self._start(text)
        return os.path.join(start, rest) if start else text

    def files(self, name: str, *folders: Path) -> List[Path]:
        """Return the files on this computer that a checked name can mean."""
        out = []
        for text in self._forms(name):
            start, rest = self._start(text.strip())
            if start != "":
                out += [Path(folder) / rest for folder in ((start,) if start else folders)]
        return [path for path in dict.fromkeys(out) if os.path.isfile(str(path))]


def _symbols(tree: List[Any]) -> List[List[Any]]:
    return children(tree, "symbol") + children(child(tree, "lib_symbols") or [], "symbol")


def sheet_files(tree: List[Any], sheet: List[Any]) -> List[str]:
    """Return each text that KiCad can take for the file name of a sheet. A good sheet has one."""
    fields = properties(sheet)
    out = [text for name, text in fields if name.replace(" ", "").lower() == "sheetfile"]
    version = str(value(tree, "version", ""))
    if not version.isdigit() or int(version) <= _OLD_SHEETS:
        out += [text for _, text in fields[1:]]
    return list(dict.fromkeys(out))


def _values(data: Any, key: str) -> Iterator[Any]:
    """Yield each value of key at all depths of the project file."""
    if isinstance(data, dict):
        if key in data:
            yield data[key]
        data = list(data.values())
    if isinstance(data, list):
        for item in data:
            yield from _values(item, key)


def _decode(data: bytes) -> str:
    codec = {b"\xff\xfe": "utf-16-le", b"\xfe\xff": "utf-16-be"}.get(data[:2], "utf-8")
    return data.decode(codec, "replace").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def _includes(data: bytes) -> List[str]:
    """Return the names in the .include lines of a model file."""
    out: List[str] = []
    for line in _INCLUDE.finditer(re.sub(r"\n[^\S\n]*\+", " ", _decode(data))):
        out += [a or b for a, b in _QUOTED.findall(line.group(1))] or line.group(1).split()[:1]
    return out


def _unpack(data: bytes, programs: Optional[Path]) -> bytes:
    """Return the content of a file that KiCad packed into the schematic (zstd). The library of KiCad does it."""
    lib = ctypes.CDLL(str(programs / "zstd.dll")) if programs else None
    if lib is None:
        raise OSError("no zstd.dll")
    lib.ZSTD_getFrameContentSize.restype = ctypes.c_ulonglong
    lib.ZSTD_getFrameContentSize.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.ZSTD_decompress.restype = ctypes.c_size_t
    lib.ZSTD_decompress.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t]
    size = lib.ZSTD_getFrameContentSize(data, len(data))
    if size > safety.MAX_FILE:  # an unknown size is a very large number here
        raise ValueError("the size is wrong")
    out = ctypes.create_string_buffer(max(1, size))
    if lib.ZSTD_decompress(out, size, data, len(data)) != size:
        raise ValueError("the data is damaged")
    return out.raw[:size]


def _packed(tree: List[Any], programs: Optional[Path]) -> Iterator[bytes]:
    """Yield the content of each file in a schematic."""
    for node in [tree] + _symbols(tree):
        for file in (f for part in children(node, "embedded_files") for f in children(part, "file")):
            name = value(file, "name", "?")
            try:
                yield _unpack(base64.b64decode("".join(str(t) for t in (child(file, "data") or [])[1:]).replace("|", ""), validate=True), programs)
            except (OSError, ValueError, AttributeError, binascii.Error) as exc:
                raise Refused(
                    "KiSpice cannot read the file %s in the schematic (%s), so it cannot tell whether the file leads to another computer. "
                    "Set KISPICE_NETWORK_FILES=1 when you trust the project." % (name, exc)
                ) from exc


def _check_table(names: Names, path: Path, seen: Set[str]) -> None:
    """Test each row of a library table, and the tables in it."""
    seen.add(os.path.normcase(str(path)))
    text = safety.read_text(path, "replace")
    for row in children(sexpr.parse(text), "lib") if text.strip() else ():
        for uri in (str(text) for node in children(row, "uri") for text in node[1:]):
            names.check(uri)
            if str(value(row, "type", "")).lower() == "table":
                for file in names.files(uri, path.parent, names.folder):
                    if os.path.normcase(str(file)) not in seen:
                        _check_table(names, file, seen)


def check(root: Path, trees: Sequence[List[Any]], programs: Optional[Path] = None) -> None:
    """Raise Refused when kicad-cli would open a file on another computer for this schematic. trees are its sheet files, programs is the folder of kicad-cli."""
    if not safety.guarded():
        return
    folder = root.parent
    try:
        settings = read_settings(root)
    except Refused:
        raise
    except (OSError, ValueError) as exc:
        raise Refused("KiSpice cannot read %s.kicad_pro: %s" % (root.stem, exc)) from exc
    names = Names(folder, settings)
    for tree in trees:
        names.add(tree)
    for name in _values(settings, "page_layout_descr_file"):
        names.check(str(name))
    for sheets in _values(settings, "top_level_sheets"):
        for name in _values(sheets, "filename"):
            names.check(str(name))
    todo: List[Tuple[str, Path]] = []
    for tree in trees:
        for sheet in children(tree, "sheet"):
            for name in sheet_files(tree, sheet):
                names.check(name)
        todo += [(text, folder) for node in _symbols(tree) for name, text in properties(node) if name.lower() in ("sim.library", "spice_lib_file") and text]
    if any("kicad-embed:" in text.lower() for name, _ in todo for text in names._forms(name)):
        todo += [(name, folder) for tree in trees for data in _packed(tree, programs) for name in _includes(data)]
    seen: Set[str] = set()
    while todo:
        name, beside = todo.pop()
        names.check(name)
        for path in names.files(name, beside, folder):
            mark = os.path.normcase(str(path))
            if mark not in seen:
                seen.add(mark)
                safety.check_file(path, folder)
                todo += [(found, path.parent) for found in _includes(path.read_bytes())]
    table = folder / "sym-lib-table"
    if table.exists():
        try:
            _check_table(names, table, set())
        except Refused:
            raise
        except (OSError, ValueError) as exc:
            raise Refused("KiSpice cannot read the library table sym-lib-table: %s" % exc) from exc
