"""Give each part its own temperature in a deck.

ngspice takes temp= on the line of a device, but not on the line of a subcircuit. In addition, "temper" in an expression is always the temperature of
the whole circuit. So a part with a subcircuit gets its own copy of the text, with the temperature on the lines inside.
"""

from __future__ import annotations

import re
from typing import Dict, List, Mapping, Optional, Set, Tuple

from ..parts.model import num
from ..safety import join_lines

FIXED = "the model does not depend on the temperature"
OWN = "the model calculates its own temperature"
MISSING = "the text of the model is in another file"

_TEMPER = re.compile(r"(?<![\w.])temper(?![\w.])", re.IGNORECASE)
_SET = re.compile(r"\s(?:d?temp)\s*=", re.IGNORECASE)
_THERMAL = re.compile(r"\sthermal\b", re.IGNORECASE)
_TC = re.compile(r"\stc[12]?\s*=", re.IGNORECASE)
_HEAD = re.compile(r"(.*?)(?:\s+params:|\s+[^\s=]+\s*=|$)", re.IGNORECASE)
_HEAT_PINS = {"tj", "tc", "tcase", "tjunction", "tpad", "tjunc"}


def _words(line: str) -> List[str]:
    """Return the words of a line before its parameters."""
    found = _HEAD.match(line)
    return found.group(1).split() if found else []


class Warmer:
    """Writes the temperatures into the lines of the parts. deck is the list of lines of the deck: copies of subcircuits go to its end."""

    def __init__(self, deck: List[str], temperatures: Mapping[str, float], coefficients: Optional[Mapping[str, float]] = None):
        self.deck, self.temperatures, self.coefficients = deck, temperatures, coefficients or {}
        self.why: Dict[str, str] = {}  # for each part: "" when the temperature acts on it, or the reason why not
        self._texts: Dict[str, List[str]] = {}
        self._read = 0

    def _find(self, name: str) -> Optional[List[str]]:
        """Return the text of a subcircuit that is not inside another one."""
        body: List[str] = []
        depth = 0
        new, self._read = self.deck[self._read:], len(self.deck)
        for line in join_lines("\n".join(new)):
            word = line.split(None, 1)[0].lower()
            depth += word == ".subckt"
            if depth:
                body.append(line)
            if word == ".ends" and depth:
                depth -= 1
                if not depth:
                    self._texts.setdefault((body[0].split() + [""])[1].lower(), body)
                    body = []
        return self._texts.get(name.lower())

    def part(self, ref: str, tag: str, lines: List[str], resistor: bool = False) -> List[str]:
        """Return the lines of a part at its temperature. resistor: a coefficient of the user counts for its R lines."""
        if ref not in self.temperatures:
            return lines
        given, end = lines, len(self.deck)
        lines = join_lines("\n".join(lines))
        slope = self.coefficients.get(ref, 0.0) if resistor else 0.0
        if slope:
            lines = [line + " tc1=" + num(slope) if line[0] in "Rr" and not _TC.search(line) else line for line in lines]
        acts: Set[str] = set()
        out = self._heat(tag, lines, num(self.temperatures[ref]), set(), {}, acts)
        self.why[ref] = "" if "" in acts else OWN if OWN in acts else MISSING if MISSING in acts else FIXED
        if self.why[ref]:
            del self.deck[end:]  # the copies of a subcircuit would change nothing
            self._read = min(self._read, end)
            return given
        return out

    def _heat(self, tag: str, lines: List[str], value: str, inside: Set[str], made: Dict[str, str], acts: Set[str]) -> List[str]:
        """Return lines with a temperature. inside holds the subcircuits that the text itself defines, and made the copies of this part."""
        out = []
        for line in lines:
            letter = line[0].lower()
            if letter == "x":
                line = self._copy(tag, line, value, inside, made, acts)
            elif letter in "dqmj" and _THERMAL.search(line):
                acts.add(OWN)
            elif letter in "dqmj" or letter == "r" and self._varies(line):
                if not _SET.search(line):
                    found = _TC.search(line) if letter == "r" else None  # ngspice takes the word after "tc=x" as the second coefficient
                    at = found.start() if found else len(line)
                    line = line[:at] + " temp=" + value + line[at:]
                    acts.add("")
            if _TEMPER.search(line):
                line = _TEMPER.sub(lambda m: "(%s)" % value, line)
                acts.add("")
            out.append(line)
        return out

    @staticmethod
    def _varies(line: str) -> bool:
        """Return True for a resistor with a temperature coefficient or with a model."""
        words = _words(line)
        return bool(_TC.search(line)) or len(words) > 3 and any(re.match(r"[A-Za-z_]", w) for w in words[3:5])

    def _copy(self, tag: str, line: str, value: str, inside: Set[str], made: Dict[str, str], acts: Set[str]) -> str:
        """Return the line of a subcircuit that uses a warm copy of the text."""
        head = _words(line)
        name = head[-1] if len(head) > 1 else ""
        if name.lower() in inside:
            return line
        text = self._find(name)
        if text is None:
            acts.add(MISSING)
            return line
        if _HEAT_PINS & {w.lower() for w in _words(text[0])[2:]}:
            acts.add(OWN)
            return line
        if name.lower() not in made:
            made[name.lower()] = new = "h_%s_%s" % (tag, name)
            nested = {(t.split() + [""])[1].lower() for t in text[1:] if t.split(None, 1)[0].lower() == ".subckt"}
            body = self._heat(tag, text[1:-1], value, nested, made, acts)
            self.deck += [re.sub(r"^(\S+\s+)\S+", lambda m: m.group(1) + new, text[0])] + body + [".ends " + new]
        at = line.index(name, len(" ".join(head[:-1])) if line.startswith(" ".join(head[:-1])) else 0)
        return line[:at] + made[name.lower()] + line[at + len(name):]


Heat = Tuple[Mapping[str, float], Mapping[str, float]]  # the temperature of each part in degC, and the temperature coefficients of resistors in 1/K
