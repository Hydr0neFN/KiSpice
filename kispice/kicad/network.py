"""Refuse a project that makes kicad-cli open a file on another computer.

Windows sends the login of the user to the computer in a file name such as //server/share/a.lib, so a project from another person could collect it.
kicad-cli opens these files (measured with 10.0.8): the sheets, the model file of a symbol with the files that it includes, the drawing sheet,
and the symbol library table with the tables in it. It reads files and names in more ways than a program expects.
So KiSpice permits only the forms that KiCad and usual projects write, and refuses all others.
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

from .. import safety
from ..safety import Refused
from . import sexpr
from .sexpr import child, children, properties, value

_VARIABLE = re.compile(r"\$\{(\w+)\}")
_START = re.compile(r"\$\{(\w+)\}(?:[\\/](?![\\/])|$)")
_PLAIN = re.compile(r"(?:[A-Za-z]:)?[^$%@{}<>|\"*?:\0-\x1f]*")  # KiCad also reads $X, $(X), %X, @{...}, {slash} and \$, and HOST:/x is a path too
_EMBEDDED = re.compile(r"kicad-embed://[^$%@{}<>|\"*?:/\\\0-\x1f]*")
_TWO = re.compile(r"[\\/]{2}")
_DOTS = re.compile(r"(?:^|[\\/])\s*\.{1,2}\s*(?:[\\/]|$)")
_OF_KICAD = re.compile(  # KiCad gives these a value from the schematic
    r"(?:ISSUE_|CURRENT_)?DATE|REVISION|TITLE|COMPANY|COMMENT\d+|PAPER|LAYER|SHEET\w*|FILE\w*|PROJECT\w*|VARIANT\w*|VCS\w*|\w*REFERENCE|VALUE|FOOTPRINT\w*"
    r"|DATASHEET|DESCRIPTION|KEYWORDS|UNIT|SYMBOL\w*|\w*NET_\w+|PIN_\w+|EXCLUDE_\w+|DNP|OP|CONNECTION_TYPE", re.I)
_COMMENT = re.compile(r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*.*?\*/', re.S)
_CONTROL = re.compile(r"[\0-\x08\x0b\x0c\x0e-\x1f]")
_INCLUDE = re.compile(r"\.inc\w*(.*)", re.I)  # also in a comment
_NO_CODE = re.compile(r"[ \t]*(?:\*|$)")  # an empty line or a comment. The line after it can continue the line before it
_MORE = re.compile(r"[ \t(),=]*\+")
_FIRST = re.compile(r"[\s(),=+]*(?:\"([^\"]*)\"|'([^']*)'|([^\s(),=]*)(\S*))")
_OLD_SHEETS = 20200310  # up to this version of the file format, KiCad takes the second field of a sheet for its file name


def read_settings(root: Path) -> Dict[str, Any]:
    """Return the project file. KiCad permits comments in it."""
    path = root.with_suffix(".kicad_pro")
    if not path.exists():
        return {}
    text = safety.read_text(path).lstrip("\ufeff")
    if _CONTROL.search(text):
        raise ValueError("%s has a control character" % path.name)
    try:
        data = json.loads(_COMMENT.sub(lambda m: m.group(1) or " ", text), object_pairs_hook=_once) if text.strip() else {}
    except RecursionError as exc:
        raise ValueError("%s has too many levels" % path.name) from exc
    if not isinstance(data, dict):
        raise ValueError("%s is not a KiCad project" % path.name)
    return data


def _once(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("a key is there two times")
    return out


def read_tree(path: Path) -> List[Any]:
    """Return the content of a sheet or a library table. A file that KiCad did not write can mean another thing to KiCad than to KiSpice."""
    safety.check_file(path)
    with open(str(path), encoding="utf-8", newline="") as file:  # KiCad does not take a single \\r for the end of a line
        text = file.read()
    if safety.guarded() and not sexpr.is_usual(text):
        raise Refused(
            "KiSpice cannot be sure how KiCad reads %s: the file has text in a form that KiCad does not write. A file like this can lead to another computer, and Windows would send your login to it. "
            "Open the file in KiCad and save it, or set KISPICE_NETWORK_FILES=1 when you trust the project." % path.name
        )
    return sexpr.parse(text) if re.search(r"^[^\S\n]*[^\s#]", text, re.M) else []


def _paths_of_kicad() -> Dict[str, str]:
    """Return the paths that the user gave in KiCad (Preferences > Configure Paths). A path that is not the same in each version of KiCad is ""."""
    given = os.environ.get("KICAD_CONFIG_HOME")
    base = Path(given or os.path.join(os.environ.get("APPDATA", ""), "kicad"))
    out: Dict[str, str] = {}
    for file in [base / "kicad_common.json"] + sorted(base.glob("*/kicad_common.json")):
        try:
            found = json.loads(file.read_text("utf-8"))["environment"]["vars"]
            for key, path in ((str(k).upper(), str(v)) for k, v in found.items() if v):
                out[key] = path if out.get(key, path) == path else ""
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
        found = os.environ.get(name) or self._paths.get(name.upper())
        if found is None:
            return "" if name.upper().startswith("KICAD") else None
        if re.search(r"[$%@{]", found):  # it has other variables in it, and the project can give them a value
            return None if set(re.findall(r"\w+", found)) & set(self.variables) else ""
        return found

    def _unsure(self, name: str) -> bool:
        return name.lower() in self.fields or name in sexpr.NAMES or bool(_OF_KICAD.fullmatch(name))

    def expand(self, name: str) -> str:
        """Put in the text variables of the project. A name that can have two meanings stays."""
        def text_of(m: "re.Match[str]") -> str:
            key = m.group(1)
            clear = key in self.variables and not self._unsure(key) and self._outside(key) is None
            return self.variables[key] if clear else m.group()

        return _VARIABLE.sub(text_of, name)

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
        text = self.expand(name)
        if _EMBEDDED.fullmatch(text):
            return
        start, rest = self._start(text)
        if start is None:
            safety.refuse_network(text)
            if safety.network_host(text):  # a computer that the user named
                rest = text.strip()[2:]
        elif safety.network_host(start + "/" + rest) != safety.network_host(start):
            start, rest = None, "?"
        dots = _DOTS.search(rest)
        if not _PLAIN.fullmatch(rest) or (dots and (start == "" or _TWO.search(rest))):
            raise Refused(
                "KiSpice cannot work out the file name %s in the project. A name like this can lead to another computer, and Windows would send your login to it. "
                "Write the name in full, or set KISPICE_NETWORK_FILES=1 when you trust the project." % name
            )

    def path(self, name: str) -> str:
        """Return the name of a sheet file with the values of its variables."""
        text = self.expand(name)
        start, rest = self._start(text)
        return os.path.join(start, rest) if start else text

    def files(self, name: str, *folders: Path) -> List[Path]:
        """Return the files on this computer that a checked name can mean."""
        start, rest = self._start(self.expand(name))
        if start == "":
            return []
        places = [Path(start)] if start else list(folders) + [Path(p) for p in (self._outside("SPICE_LIB_DIR"),) if p]
        out = [place / text for place in places for text in (rest, rest.strip())]
        return [path for path in dict.fromkeys(out) if os.path.isfile(str(path))]


def _symbols(tree: List[Any]) -> List[List[Any]]:
    return children(tree, "symbol") + [symbol for part in children(tree, "lib_symbols") for symbol in children(part, "symbol")]


def _fields(node: List[Any]) -> List[Tuple[str, str]]:
    """Return the fields of a symbol or a sheet. KiCad takes "private" in quotes for the name of a field, and private for a mark before the name."""
    both = [part for p in children(node, "property") for part in ((p[1:], p[2:]) if p[1:2] == ["private"] else (p[1:],))]
    return [(p[0], p[1]) for p in both if len(p) > 1 and type(p[0]) is str and type(p[1]) is str]


def sheet_files(tree: List[Any], sheet: List[Any]) -> List[str]:
    """Return each text that KiCad can take for the file name of a sheet. A good sheet has one."""
    fields = _fields(sheet)
    out = [text for name, text in fields if name.replace(" ", "").lower() == "sheetfile"]
    versions = [str(v) for node in children(tree, "version") for v in node[1:]]
    if not versions or not all(v.isdigit() and int(v) > _OLD_SHEETS for v in versions):
        out += [text for _, text in fields[1:]]
    return list(dict.fromkeys(out))


def _values(data: Any, key: str) -> Iterator[Any]:
    """Yield each value of key at all depths of the project file."""
    todo = [data]
    while todo:
        item = todo.pop()
        if isinstance(item, dict):
            if key in item:
                yield item[key]
            todo += item.values()
        elif isinstance(item, list):
            todo += item


def _decode(data: bytes) -> str:
    """Return the text of a model file. KiCad guesses the encoding of a file with zero bytes, so the text then comes once for each encoding."""
    codecs = ("utf-8", "utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be") if b"\0" in data else ("utf-8",)
    return "\n".join(data.decode(codec, "replace").lstrip("\ufeff") for codec in codecs).replace("\r\n", "\n").replace("\r", "\n")


def _includes(data: bytes) -> List[str]:
    """Return the names in the .include lines of a model file."""
    content = _decode(data)
    if not re.search(r"\.inc", content, re.I):
        return []
    found: List[Tuple[bool, List[str]]] = []  # for each .include: is it in a comment, and its text with the lines that continue it
    code: Optional[List[str]] = None  # the text of the .include that the next line can continue
    comment: Optional[List[str]] = None
    for line in content.split("\n"):
        remark = bool(_NO_CODE.match(line))
        include = _INCLUDE.search(line)
        text = [include.group(1)] if include else None
        if text:
            found.append((remark, text))
        if remark:
            comment = text or comment
        elif _MORE.match(line) and (code or comment):
            if code:
                code.append(line)
            if comment:
                comment.append(line)
                found.append((True, [line]))  # it can also continue an earlier comment
        else:
            code, comment = text, None
    out: List[str] = []
    for remark, lines in found:
        whole = "\n".join(lines)
        a, b, word, end = _FIRST.match(whole).groups()  # type: ignore[union-attr]  # it also matches no text
        names = [a or b or "", word or "", (word or "") + (end or "")] + re.findall(r'"([^"]*)"', whole)
        out += [name for name in names if name and (not remark or _TWO.match(name.strip()))]
    return list(dict.fromkeys(out))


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


def _new(paths: Iterable[Path], seen: Set[str]) -> Iterator[Path]:
    """Yield the paths that are not in seen, without the "a/.." parts: a file that names itself in this way gives a longer name each time."""
    for path in map(os.path.normpath, paths):
        if os.path.normcase(path) not in seen:
            seen.add(os.path.normcase(path))
            yield Path(path)


def _check_table(names: Names, table: Path) -> None:
    """Test each row of a library table, and the tables in it."""
    seen: Set[str] = set()
    todo = list(_new([table], seen))
    while todo:
        path = todo.pop()
        for row in children(read_tree(path), "lib"):
            nested = any(str(t).lower() == "table" for node in children(row, "type") for t in node[1:])
            for uri in (str(text) for node in children(row, "uri") for text in node[1:]):
                names.check(uri)
                if nested:
                    todo += _new(names.files(uri, path.parent, names.folder), seen)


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
            if "$" in str(name) and safety.guarded():
                raise Refused("The project file has a variable in the file name %s of a top-level sheet. KiCad does not write such a name, so KiSpice does not start it." % name)
    todo: List[Tuple[str, Path]] = []
    for tree in trees:
        for sheet in children(tree, "sheet"):
            for name in sheet_files(tree, sheet):
                names.check(name)
        todo += [(text, folder) for node in _symbols(tree) for name, text in _fields(node) if name.lower() in ("sim.library", "spice_lib_file") and text]
    seen: Set[str] = set()
    unpacked = False
    while todo:
        name, beside = todo.pop()
        names.check(name)
        if not unpacked and _EMBEDDED.match(names.expand(name)):
            unpacked = True
            todo += [(found, folder) for tree in trees for data in _packed(tree, programs) for found in _includes(data)]
        for path in _new(names.files(name, beside, folder), seen):
            safety.check_file(path)
            todo += [(found, path.parent) for found in _includes(path.read_bytes())]
    table = folder / "sym-lib-table"
    if table.exists():
        try:
            _check_table(names, table)
        except Refused:
            raise
        except (OSError, ValueError) as exc:
            raise Refused("KiSpice cannot read the library table sym-lib-table: %s" % exc) from exc
