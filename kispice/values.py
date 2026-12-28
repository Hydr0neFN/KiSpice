"""Numbers with engineering prefixes, part values, ratings, tolerances and E-series."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

_EXPONENT = {"f": -15, "p": -12, "n": -9, "u": -6, "m": -3, "k": 3, "K": 3, "M": 6, "g": 9, "G": 9, "T": 12}
_NUM = r"(?:\d+\.?\d*|\.\d+)"
_PRE = r"(?:[mM][eE][gG]|[fpnumkKMGT])"
_PLAIN = re.compile(r"^\s*([+-]?" + _NUM + r"(?:[eE][+-]?\d+)?)\s*(" + _PRE + r")?\s*([A-Za-z%/]*)\s*$")
_INFIX = re.compile(r"^\s*([+-]?)(\d+)(" + _PRE + r"|[RrVEFHA])(\d+)\s*([A-Za-z]*)\s*$")
_UNIT_WORDS = {
    "", "v", "a", "w", "hz", "s", "f", "h", "ohm", "ohms", "r", "c", "degc", "%", "va", "vdc", "vpp", "vrms", "v/us", "v/s", "db", "deg", "wb",
}
_UNIT_KIND = {
    "ohm": "ohm", "ohms": "ohm", "r": "ohm",
    "f": "F", "h": "H",
    "v": "V", "vdc": "V", "vpp": "V", "vrms": "V",
    "a": "A", "s": "s", "hz": "Hz",
}
_UNIT_NAME = {
    "ohm": "a resistance", "F": "a capacitance", "H": "an inductance",
    "V": "a voltage", "A": "a current", "s": "a time", "Hz": "a frequency",
}
_UNIT_EXAMPLE = {
    "ohm": "4.7k", "F": "100n", "H": "10u",
    "V": "3.3", "A": "10m", "s": "1m", "Hz": "1k",
}


def unit_of_number(text: object) -> str:
    """Return the canonical unit (ohm, F, H, V, A, s, Hz) written in a number text, or empty string."""
    if not isinstance(text, str):
        return ""
    s = normalize(text).strip()
    s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    m = _PLAIN.match(s)
    if m and m.group(3).lower() in _UNIT_WORDS:
        return _UNIT_KIND.get(m.group(3).lower(), "")
    m = _INFIX.match(s)
    if m and m.group(5).lower() in _UNIT_WORDS:
        raw = m.group(5).lower() or (m.group(3).lower() if m.group(3) in "RrVFHA" else "")
        return _UNIT_KIND.get(raw, "")
    return ""


def check_unit(name: str, text: object, expected: str) -> None:
    """Raise ValueError when a number text carries the unit letter of another quantity."""
    want = _UNIT_KIND.get(expected.lower(), "") if expected else ""
    if not want:
        return
    got = unit_of_number(text)
    if got and got != want:
        raw = str(text).strip()
        raise ValueError("%s=%s: %s is %s. %s needs %s, for example %s." % (name, raw, raw, _UNIT_NAME[got], name, want, _UNIT_EXAMPLE[want]))


_FULLWIDTH = str.maketrans({c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)})
_REPLACE = {
    "\u00b5": "u", "\u03bc": "u", "\u2126": "ohm", "\u03a9": "ohm",
    "\u00a0": " ", "\u202f": " ", "\u2212": "-", "\u00b1": "+-", "\u00b0": "deg",
}


def normalize(text: str) -> str:
    """Replace full-width ASCII, micro, ohm and other special characters with ASCII."""
    text = text.translate(_FULLWIDTH)
    for old, new in _REPLACE.items():
        text = text.replace(old, new)
    return text


def _normalize_map(text: str) -> Tuple[str, List[int]]:
    """Like normalize(text), plus an index map from each normalized character back to text."""
    text = text.translate(_FULLWIDTH)
    parts: List[str] = []
    pos: List[int] = []
    for i, ch in enumerate(text):
        rep = _REPLACE.get(ch, ch)
        parts.append(rep)
        pos.extend([i] * len(rep))
    pos.append(len(text))
    return "".join(parts), pos


def _scaled(number: str, prefix: Optional[str]) -> float:
    """Return number times the prefix without a rounding error in the last digit."""
    if not prefix or prefix in "RrVEFHA":
        return float(number)
    exponent = 6 if prefix.lower() == "meg" else _EXPONENT[prefix]
    mantissa, _, given = number.lower().partition("e")
    return float("%se%d" % (mantissa, int(given or 0) + exponent))


def parse_number(text: object) -> float:
    """Return the number in text such as 4.7k, 4k7, 100n, 1M (mega), 10 mV or 1e-3."""
    if isinstance(text, bool):
        raise ValueError("a number is expected")
    if isinstance(text, (int, float)):
        out = float(text)
    else:
        s = normalize(str(text)).strip()
        s = re.sub(r"(?<=\d),(?=\d)", ".", s)
        m = _PLAIN.match(s)
        if m and m.group(3).lower() in _UNIT_WORDS:
            out = _scaled(m.group(1), m.group(2))
            if m.group(3) == "%":
                out /= 100.0
        else:
            m = _INFIX.match(s)
            if not m or m.group(5).lower() not in _UNIT_WORDS:
                raise ValueError("not a number: %r" % str(text))
            out = _scaled("%s%s.%s" % (m.group(1), m.group(2), m.group(4)), m.group(3))
    if math.isnan(out) or math.isinf(out):
        raise ValueError("not a finite number: %r" % str(text))
    return out


def format_eng(x: float, digits: int = 4) -> str:
    """Return x with an engineering prefix, for example 4.7k. parse_number() reads the result back."""
    if x == 0 or x != x or x in (math.inf, -math.inf):
        return "0" if x == 0 else str(x)
    exp = int(math.floor(math.log10(abs(x)) / 3.0 + 1e-9)) * 3
    exp = max(-15, min(12, exp))
    mant = x / 10.0 ** exp
    text = "%.*g" % (digits, mant)
    if abs(float(text)) >= 1000 and exp < 12:
        exp += 3
        text = "%.*g" % (digits, x / 10.0 ** exp)
    if "e" in text:
        text = "%.0f" % float(text)
    names = {-15: "f", -12: "p", -9: "n", -6: "u", -3: "m", 0: "", 3: "k", 6: "M", 9: "G", 12: "T"}
    return text + names[exp]


_SIGNS = {"ohm": "Ω", "degC": "°C", "deg": "°", "V/us": "V/µs"}


def with_unit(x: float, unit: str, digits: int = 4) -> str:
    """Return x as text for a reader, for example 4.7 kΩ. parse_number() does not read all of these texts back."""
    sign = _SIGNS.get(unit, unit)
    if sign in ("°C", "°", "%", "dB", "V/µs"):
        return "%.*g%s%s" % (digits, x, "" if sign == "°" else " ", sign)
    m = re.match(r"(-?[\d.]+)([fpnumkMGT]?)$", format_eng(x, digits))
    if not m or not sign:
        return format_eng(x, digits)
    return "%s %s%s" % (m.group(1), "µ" if m.group(2) == "u" else m.group(2), sign)


@dataclass
class PartValue:
    """The value of a resistor, capacitor or inductor as read from its Value field."""

    text: str
    value: Optional[float] = None
    status: str = "unset"  # exact, extracted, ambiguous, unset
    volts: Optional[float] = None
    tolerance: Optional[float] = None
    watts: Optional[float] = None
    amps: Optional[float] = None
    note: str = ""
    span: Tuple[int, int] = field(default=(0, 0), repr=False)


_UNFITTED = re.compile(r"\b(dnp|dnf|dni|n\.?c\.?|nofit|not? (?:fit|fitted|mounted|populated)|do not (?:fit|place|populate)|unpopulated)\b", re.I)


def is_unfitted(text: str) -> bool:
    """Return True when a Value text says that the part is not fitted."""
    return bool(_UNFITTED.search(text or ""))


def _value_patterns(kind: str) -> List["re.Pattern[str]"]:
    num = r"(?P<num>" + _NUM + r"(?:[eE][+-]?\d+)?)"
    spaced = r"(?P<num>(?!(?:201|402|603|805) (?!000))[1-9]\d{0,2}(?: \d{3})+)"  # 603 100n: a package code before the value
    if kind == "R":
        pre = r"(?P<pre>[mM][eE][gG]|[mkKMGu]|(?<!\s)g)"
        unit_r = r"(?P<unit>[oO][hH][mM][sS]?|R|r|E)"
        return [
            re.compile(r"(?<![\w.])(?P<int>\d+)(?P<pre>[mM][eE][gG]|[mkKMGRrE])(?P<frac>\d+)(?:ohms?)?(?![\w.])"),
            re.compile(r"(?<![\w.])(?P<lead>[Rr])(?P<frac>\d+)(?![\w.])"),
            re.compile(r"(?<![\w.,])" + spaced + r"(?:\s*" + pre + r")?(?:\s*" + unit_r + r")?(?![\w.%])"),
            re.compile(r"(?<![\w.])" + num + r"(?:\s*" + pre + r")?(?:\s*" + unit_r + r")?(?![\w.%])"),
        ]
    unit = {"C": "[fF]", "L": "[hH]"}[kind]
    return [
        re.compile(r"(?<![\w.])(?P<int>\d+)(?P<pre>[fpnumk])(?P<frac>\d+)(?P<unit>" + unit + r")?(?![\w.])"),
        re.compile(r"(?<![\w.])(?P<int>\d+)(?P<pre>[PNU])(?P<frac>\d{1,2})(?P<unit>" + unit + r")?(?![\w.])"),
        re.compile(r"(?<![\w.])" + num + r"\s*(?P<pre>[PNU])(?P<unit>" + unit + r")?(?![\w.%])"),
        re.compile(r"(?<![\w.,])" + spaced + r"(?:\s*(?P<pre>[fpnumkKMPNU]))?(?:\s*(?P<unit>" + unit + r"))?(?![\w.%])"),
        re.compile(r"(?<![\w.])" + num + r"(?:\s*(?P<pre>[fpnumkKM]))?(?:\s*(?P<unit>" + unit + r"))?(?![\w.%])"),
    ]


_PATTERNS = {k: _value_patterns(k) for k in "RCL"}
_THOUSANDS = re.compile(r"(?<![\d,.])([1-9]\d{0,2},\d{3})(?![\d.,]|\s*[vVwW%])")
_BAD_SEP = re.compile(r"(?<=\d)[\u00b7\u02d9\u066b\u066c\u2022\u2024\u2027\u22c5\u3001\u3002\u30fb\uff61\uff64\uff65](?=\d)")
_VOLTS = re.compile(r"(?<![\w.])(?:(?P<a>\d+)[vV](?P<b>\d+)|(?P<n>" + _NUM + r")\s*(?P<k>k)?[vV](?:dc|DC|ac|AC)?)(?![\w])")
_TOL = re.compile(r"(?:\+-|\+/-)?\s*(?P<n>" + _NUM + r")\s*%")
_PPM = re.compile(_NUM + r"\s*ppm", re.I)
_WATTS = re.compile(r"(?<![\w.])(?:(?P<a>\d+)/(?P<b>\d+)|(?P<n>" + _NUM + r")\s*(?P<m>m)?)\s*[wW](?![\w])")
_AMPS = re.compile(r"(?<![\w.])(?P<n>" + _NUM + r")\s*(?P<m>m)?A(?![\w])")


def parse_part_value(kind: str, text: str) -> PartValue:
    """Read the Value field of a part. kind is R, C or L."""
    out = PartValue(text)
    s = normalize(text or "")
    unclear = _THOUSANDS.search(s)
    s = re.sub(r"(?<=\d),(?=\d)", ".", s)
    masked = s
    m = _VOLTS.search(masked)
    if m:
        out.volts = float("%s.%s" % (m.group("a"), m.group("b"))) if m.group("a") else float(m.group("n")) * (1e3 if m.group("k") else 1.0)
    m = _TOL.search(masked)
    if m:
        out.tolerance = float(m.group("n")) / 100.0
    m = _WATTS.search(masked)
    if m:
        out.watts = float(m.group("a")) / float(m.group("b")) if m.group("a") else float(m.group("n")) * (1e-3 if m.group("m") else 1.0)
    m = _AMPS.search(masked)
    if m:
        out.amps = float(m.group("n")) * (1e-3 if m.group("m") else 1.0)
    for pattern in (_VOLTS, _WATTS, _AMPS):
        masked = pattern.sub(lambda q: " " * len(q.group()), masked)
    for pattern in (_TOL, _PPM):
        masked = pattern.sub(lambda q: " " * len(q.group()), masked)
    if unclear:
        out.status = "ambiguous"
        out.note = "%s: a comma for thousands or a decimal comma?" % unclear.group(1)
        return out
    if _BAD_SEP.search(masked):
        out.status = "ambiguous"
        out.note = "%r uses an unsupported decimal separator. Use a dot." % text.strip()
        return out
    masked = masked.replace("_", " ")  # C_0805_100nF
    if kind in "CL":
        masked = re.sub(r"(?<![A-Za-z0-9])[%s](?=\d)" % kind, " ", masked)  # C100nF. R47 is 0.47 ohm.

    best = None
    for pattern in _PATTERNS[kind]:
        for m in pattern.finditer(masked):
            groups = m.groupdict()
            has_unit = bool(groups.get("pre") or groups.get("unit") or groups.get("lead"))
            rank = (0 if has_unit else 1, m.start())
            if best is None or rank < best[0]:
                best = (rank, m)
    if best is None:
        return out
    (rank, m) = best
    g = m.groupdict()
    pre = g.get("pre") or ""
    if g.get("lead"):
        number = "0." + g["frac"]
    elif g.get("int"):
        number = "%s.%s" % (g["int"], g["frac"])
    else:
        number = g["num"].replace(" ", "")
    out.span = m.span()
    if rank[0] and kind in "CL" and float(number) != 0 and not re.search(r"[eE]-", number):
        out.status = "ambiguous"
        out.note = "The value %r has no unit prefix." % text.strip()
        return out
    if kind == "R" and pre == "E":
        exp_val = _scaled("%sE%s" % (g["int"], g["frac"]), "")
        dec_val = float(number)
        if exp_val != dec_val:
            out.status = "ambiguous"
            out.note = "%s is not clear: %s (E as decimal point) or %s (scientific notation, as KiCad reads it)?" % (
                m.group(0), with_unit(dec_val, "ohm"), with_unit(exp_val, "ohm"),
            )
            return out
    if kind == "C" and pre == "M":
        out.status = "ambiguous"
        out.note = "The unit MF is not clear: mF or uF?"
        return out
    if kind == "C" and pre in ("k", "K") and not g.get("unit"):
        out.status = "ambiguous"
        out.note = "The value %r is not clear: %s can mean a capacitor code tolerance or kilofarads." % (m.group(0), pre)
        return out
    if kind in "CL":
        pre = pre.lower()  # 100NF, 10UH, 10MH
    out.value = _scaled(number, pre)
    if kind == "R" and pre == "m":
        out.note = "m is read as milliohm."
    if m.start() > 0 and masked[m.start() - 1] == "-" and (m.start() == 1 or masked[m.start() - 2] in " \t,;(["):
        minus_note = "The minus sign was ignored: %r is read as %s." % (text.strip(), format_eng(out.value))
        out.note = "%s %s" % (out.note, minus_note) if out.note else minus_note
    rest = (s[: m.start()] + s[m.end():]).strip(" ,;/()[]")
    out.status = "extracted" if rest else "exact"
    return out


def restyle(kind: str, text: str, new: float) -> str:
    """Put a new number into a Value text and keep the rest: 10uF 50V with 22e-6 gives 22uF 50V."""
    old = parse_part_value(kind, text)
    plain = format_eng(new)
    if old.value is None:
        return plain + {"C": "F", "L": "H"}.get(kind, "")
    s, pos = _normalize_map(text)
    start, end = pos[old.span[0]], pos[old.span[1]]
    token = s[old.span[0]:old.span[1]]
    raw_token = text[start:end]
    unit = re.search(r"\s*(ohms?|[FfHh]|R|E)$", token) if re.search(r"[A-Za-z]$", token) else None
    raw_unit = re.search(r"\s*([\u03a9\u2126]|ohms?|[FfHh]|R|E)$", raw_token)
    infix = re.match(r"^\d+([A-Za-z])\d+", token)
    m = re.match(r"^([\d.]+)([A-Za-z]?)$", plain)
    if infix and m:
        letter = m.group(2) or ("R" if kind == "R" else "")
        whole, _, frac = m.group(1).partition(".")
        if letter:
            plain = whole + letter + (frac or ("0" if not m.group(2) else ""))
    if infix:
        suffix = token[-1] if token[-1] in "FH" else ""
    elif raw_unit:
        suffix = raw_unit.group()
    elif unit:
        suffix = unit.group()
    else:
        suffix = ""
    if suffix.strip() in ("R", "E") and m and m.group(2):
        suffix = ""
    if "\u00b5" in text or "\u03bc" in text:
        plain = plain.replace("u", "\u00b5" if "\u00b5" in text else "\u03bc")
    return text[:start] + plain + suffix + text[end:]


_E24 = [1.0, 1.1, 1.2, 1.3, 1.5, 1.6, 1.8, 2.0, 2.2, 2.4, 2.7, 3.0, 3.3, 3.6, 3.9, 4.3, 4.7, 5.1, 5.6, 6.2, 6.8, 7.5, 8.2, 9.1]


def series(name: str) -> List[float]:
    """Return one decade of an E-series: E6, E12, E24, E48 or E96."""
    n = int(name.strip().upper().lstrip("E"))
    if n in (3, 6, 12, 24):
        return _E24[:: 24 // n]
    if n in (48, 96, 192):
        out = [round(10 ** (i / float(n)), 2) for i in range(n)]
        return [9.20 if n == 192 and v == 9.19 else v for v in out]
    raise ValueError("unknown E-series: %s" % name)


def nearest(x: float, name: str = "E24") -> float:
    """Return the E-series value that is nearest to x on a log scale."""
    if x <= 0:
        return x
    dec = math.floor(math.log10(x))
    candidates = [v * 10.0 ** d for d in (dec - 1, dec, dec + 1) for v in series(name)]
    best = min(candidates, key=lambda v: abs(math.log(v / x)))
    return float("%.6g" % best)


def net_voltage(name: str) -> Optional[float]:
    """Return the voltage in a net name such as +5V, 3V3, VCC_1V8 or -12V."""
    s = re.sub(r"(?<=\d),(?=\d+V)", ".", name.rsplit("/", 1)[-1].upper())
    m = re.search(r"(?:^|[^A-Z0-9.])([+-]?)P?(\d+)V(\d+)(?![0-9])", s) or re.search(r"(?:^|[_ A-Z])([+-]?)(\d+)V(\d+)(?![0-9])", s)
    if m:
        v = float("%s.%s" % (m.group(2), m.group(3)))
    else:
        m = re.search(r"(?:^|[^A-Z0-9.]|VCC|VDD|VIN|VOUT|VBUS)([+-]?)(\d+(?:\.\d+)?)V(?![0-9])", s)
        if not m:
            return None
        v = float(m.group(2))
    before = s[: m.end(1)] if m.group(1) else s[: m.start(2)]
    negative = before.endswith("-") and (len(before) == 1 or not before[-2].isalnum())
    return -v if negative else v
