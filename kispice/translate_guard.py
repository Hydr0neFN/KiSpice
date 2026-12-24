"""Remove SPICE lines that can start a program or write a file.

ngspice runs the commands of a .control block. A model file from the internet must not do that.
"""

from __future__ import annotations

import re
from typing import List, Tuple

_BAD = re.compile(r"^\s*\.(control|endc|exec|save|probe|print|plot|write|wave|backanno|inc\w*|lib|end|options?|temp|tran|ac|dc|op|noise|four|step|meas\w*|tf|sens|pz|disto)\b", re.I)


def join_lines(text: str) -> List[str]:
    """Return logical lines: continuation lines are joined and comments are removed."""
    out: List[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line or line.startswith("*"):
            continue
        line = re.split(r"(?:\s|^);|;", line)[0].rstrip()
        if not line:
            continue
        if line.startswith("+") and out:
            out[-1] += " " + line[1:].strip()
        else:
            out.append(line)
    return out


def safe_lines(text: str) -> Tuple[List[str], List[str]]:
    """Return the lines that define a circuit, and the lines that were removed."""
    keep: List[str] = []
    dropped: List[str] = []
    control = False
    for line in join_lines(text):
        low = line.lower()
        if low.startswith(".control"):
            control = True
        if control or _BAD.match(line) or not re.match(r"[A-Za-z.]", line):
            dropped.append(line[:80])
        else:
            keep.append(line)
        if low.startswith(".endc"):
            control = False
    return keep, dropped
