"""Read an LTspice schematic (.asc).

KiCad imports the symbols, wires and texts of such a file, but it loses some attributes of the parts, and it makes plain texts from the comments.
"""

from __future__ import annotations

import re
from typing import Dict, List, NamedTuple

from .library import read_text

_SYMBOL = re.compile(r"SYMBOL\s+(.+?)\s+-?\d+\s+-?\d+\s+[RM]\d+\s*$")
_TEXT = re.compile(r"TEXT\s+-?\d+\s+-?\d+\s+\S+\s+\d+\s*([!;])(.*)$")


class Placed(NamedTuple):
    """A part of the schematic: the name of its symbol with its folders, and the attributes that it does not take from the symbol."""

    symbol: str
    attrs: Dict[str, str]


class Sheet(NamedTuple):
    """What KiSpice reads from an .asc file. The keys of parts are in upper case."""

    parts: Dict[str, Placed]
    directives: List[str]
    comments: List[str]


def _lines(text: str) -> str:
    """Return a text of the file with its line breaks. The file holds them as \\n."""
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) == "n" else m.group(1), text)


def read_asc(path) -> Sheet:
    """Read an .asc file."""
    sheet = Sheet({}, [], [])
    current = Placed("", {})
    for line in read_text(path)[0].splitlines():
        found = _SYMBOL.match(line)
        if found:
            current = Placed(re.sub(r"\\+", "/", found.group(1)), {})
            continue
        words = line.split(None, 2)
        if words[:1] == ["SYMATTR"] and len(words) == 3:
            current.attrs[words[1]] = words[2].strip()
            if words[1] == "InstName":
                sheet.parts[words[2].strip().upper()] = current
            continue
        found = _TEXT.match(line)
        if found:
            (sheet.directives if found.group(1) == "!" else sheet.comments).append(_lines(found.group(2)))
    return sheet
