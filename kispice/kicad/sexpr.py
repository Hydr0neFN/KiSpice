"""Reader for the S-expression files of KiCad (.kicad_sch, .kicad_pcb, .kicad_sym)."""

from __future__ import annotations

import re
from typing import Any, List, NamedTuple, Optional, Tuple

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[()]|[^\s()"]+', re.S)
_ESCAPE = re.compile(r"\\(x[0-9a-fA-F]{1,2}|[0-7]{1,3}|.)", re.S)
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "a": "\a", "b": "\b", "f": "\f", "v": "\v"}
_HASH = re.compile(r"^[ \t\r\0\v\f]*#.*$", re.M)  # KiCad skips a line that starts with #


class Atom(NamedTuple):
    """A token with its position in the source text."""

    value: str
    start: int
    end: int


def _unquote(token: str) -> str:
    body = token[1:-1]
    if "\\" in body:
        body = _ESCAPE.sub(_character, body)
    return body


def _character(m: "re.Match[str]") -> str:
    code = m.group(1)
    if code[0] == "x" and len(code) > 1:
        return chr(int(code[1:], 16))
    if code[0] in "01234567":
        return chr(int(code, 8) & 255)
    return _ESCAPES.get(code, code)


NAMES = {
    "dblquote": '"', "quote": "'", "lt": "<", "gt": ">", "backslash": "\\", "slash": "/", "bar": "|", "colon": ":", "space": " ",
    "tab": "\t", "return": "\n", "brace": "{",
}
_NAMED = re.compile(r"\{(" + "|".join(NAMES) + r")\}")


def unescape(name: str) -> str:
    """Replace the {slash} style names that KiCad puts into labels and net names."""
    return _NAMED.sub(lambda m: NAMES[m.group(1)], name) if "{" in name else name


def quote(text: str) -> str:
    """Return text as a quoted KiCad string."""
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + text.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'


_USUAL = re.compile(r'"(?:[^"\\\n]|\\[^\n])*"(?=[\s()])|[()]|[^\s()"|]+(?=[\s()|])|\|[A-Za-z0-9+/=\s]*\||[ \t\r\n]+|(.)', re.S)


def is_usual(text: str) -> bool:
    """Return whether each token has the form that KiCad writes. KiCad and parse() can read other text in different ways."""
    text = _HASH.sub("", text) if "#" in text else text
    return not re.search(r"\r(?!\n)|[\0-\x08\x0b\x0c\x0e-\x1f]", text) and not any(m.group(1) for m in _USUAL.finditer(text))


def parse(text: str) -> List[Any]:
    """Return the first expression as nested lists of strings."""
    text = _HASH.sub("", text) if "#" in text else text
    text = text.replace("\0", " ")  # KiCad reads it as a space
    root: List[Any] = []
    stack: List[List[Any]] = []
    current = root
    for token in _TOKEN.findall(text):
        if token == "(":
            child: List[Any] = []
            current.append(child)
            stack.append(current)
            current = child
        elif token == ")":
            if not stack:
                raise ValueError("unbalanced ')' in S-expression")
            current = stack.pop()
        elif token[0] == '"':
            current.append(_unquote(token))
        else:
            current.append(token)
    if stack or not root:
        raise ValueError("incomplete S-expression")
    return root[0]


def parse_spans(text: str) -> List[Any]:
    """Like parse(), but each leaf is an Atom with its source position."""
    root: List[Any] = []
    stack: List[List[Any]] = []
    current = root
    for match in _TOKEN.finditer(text):
        token = match.group()
        if token == "(":
            child: List[Any] = []
            current.append(child)
            stack.append(current)
            current = child
        elif token == ")":
            if not stack:
                raise ValueError("unbalanced ')' in S-expression")
            current = stack.pop()
        else:
            value = _unquote(token) if token[0] == '"' else token
            current.append(Atom(value, match.start(), match.end()))
    if stack or not root:
        raise ValueError("incomplete S-expression")
    return root[0]


def children(node: List[Any], key: str) -> List[List[Any]]:
    """Return all child lists whose first element is key."""
    return [c for c in node if type(c) is list and c and c[0] == key]


def child(node: Optional[List[Any]], key: str) -> Optional[List[Any]]:
    """Return the first child list whose first element is key."""
    for c in node or ():
        if type(c) is list and c and c[0] == key:
            return c
    return None


def properties(node: List[Any]) -> List[Tuple[str, str]]:
    """Return the name and the text of each field: (property "NAME" "TEXT") or (property private "NAME" "TEXT")."""
    found = [p[2:] if p[1:2] == ["private"] else p[1:] for p in children(node, "property")]
    return [(p[0], p[1]) for p in found if len(p) > 1 and type(p[0]) is str and type(p[1]) is str]


def value(node: Optional[List[Any]], key: str, default: Any = None) -> Any:
    """Return the first argument of the child list key."""
    c = child(node, key)
    return c[1] if c is not None and len(c) > 1 else default


def flag(node: List[Any], key: str) -> bool:
    """Return the state of a KiCad flag: (key yes), (key) or the bare word key."""
    c = child(node, key)
    if c is not None:
        return len(c) == 1 or c[1] == "yes"
    return key in node


def numbers(node: Optional[List[Any]]) -> List[float]:
    """Return the numeric arguments of a list such as (at 1 2 90)."""
    out = []
    for c in (node or [])[1:]:
        if type(c) is str:
            try:
                out.append(float(c))
            except ValueError:
                pass
    return out
