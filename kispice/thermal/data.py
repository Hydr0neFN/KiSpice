"""Typical package thermal resistance ranges and thermal network models.

Units: K/W for thermal resistance, s for time constants, J/K for thermal capacitance.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

MAX_NETWORK_TERMS = 20
_MAX_XML_BYTES = 5 * 1024 * 1024
_ENTITY_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

_SUFFIX = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "\u00b5": 1e-6,
    "\u03bc": 1e-6,
    "m": 1e-3,
    "k": 1e3,
}

_VAL_PAT = (
    r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    r"(?:\s*(K/W|k/w)|"
    r"(?:\s*([fpnu\u00b5\u03bcmk]))?(?:\s*(K/W|k/w|[sS]))?)"
)
_PAIR_RE = re.compile(r"^" + _VAL_PAT + r"(?:\s*[,/]\s*|\s+)" + _VAL_PAT + r"$")
_NONFINITE_RE = re.compile(r"^(?:[+-]?(?:inf|infinity|nan))", re.IGNORECASE)


class Range(NamedTuple):
    """Thermal resistance range in K/W from maker datasheets."""

    low: float
    high: float
    source: str
    note: str = ""


class Typical(NamedTuple):
    """Typical thermal resistance values for a package."""

    package: str
    ja: Optional[Range]
    jb: Optional[Range]
    jc: Optional[Range]


# Reference documents for the table below:
# - ti.com/lit/ds/symlink/lm1117.pdf
# - vishay.com/docs/28844/tmismra.pdf
# - vishay.com/docs/20045/crcw37e3.pdf
# The ja values belong to the test board of the maker.
_TABLE: Tuple[Tuple[re.Pattern[str], Typical], ...] = (
    (
        re.compile(r"^(?:SOT-23(?:-3)?(?:$|_)|TO-236AB(?:$|_))"),
        Typical(
            package="SOT-23",
            ja=Range(357.0, 556.0, "onsemi and Diodes MMBT3904"),
            jb=None,
            jc=None,
        ),
    ),
    (
        re.compile(r"^SOT-223(?:-3)?(?:$|_)"),
        Typical(
            package="SOT-223",
            ja=Range(59.6, 160.0, "TI LM1117, TI LM317, onsemi NCP1117"),
            jb=Range(8.4, 16.9, "TI LM1117, TI LM317"),
            jc=None,
        ),
    ),
    (
        re.compile(r"^(?:SOIC-8|SO-8)(?:$|_(?!.*1EP))"),
        Typical(
            package="SOIC-8",
            ja=Range(124.7, 212.0, "TI LM358B, onsemi LM358, ST LM358"),
            jb=Range(67.9, 74.0, "TI LM358B, onsemi LM358"),
            jc=None,
        ),
    ),
    (
        re.compile(r"^TSSOP-8(?:$|_)"),
        Typical(
            package="TSSOP-8",
            ja=Range(120.0, 171.7, "TI LM358B, ST LM358"),
            jb=Range(99.2, 99.2, "TI LM358B", "one source"),
            jc=None,
        ),
    ),
    (
        re.compile(r"^V?QFN-16-1EP_3x3mm(?:$|_)"),
        Typical(
            package="QFN-16 3x3",
            ja=Range(45.0, 45.0, "TI TPS62130", "one source"),
            jb=Range(17.4, 17.4, "TI TPS62130", "one source"),
            jc=Range(4.5, 4.5, "TI TPS62130", "one source"),
        ),
    ),
    (
        re.compile(r"^(?:TO-252-(?:2|3)|DPAK)(?:$|_)"),
        Typical(
            package="DPAK",
            ja=Range(45.1, 100.0, "TI LM1117, onsemi NCP1117, onsemi MC7800, ST L78"),
            jb=Range(29.8, 29.8, "TI LM1117", "one source"),
            jc=Range(1.3, 8.0, "TI LM1117, onsemi NCP1117, onsemi MC7800, ST L78"),
        ),
    ),
    (
        re.compile(r"^(?:TO-263-(?:2|3)|D2PAK)(?:$|_)"),
        Typical(
            package="D2PAK",
            ja=Range(38.0, 62.5, "TI LM1117, TI LM317, ST L78"),
            jb=Range(18.9, 24.2, "TI LM1117, TI LM317"),
            jc=Range(0.9, 5.0, "TI LM1117, TI LM317, ST L78, onsemi MC7800"),
        ),
    ),
    (
        re.compile(r"^(?:TO-220-(?:2|3)(?:$|_)|TO-220AB(?:$|_))"),
        Typical(
            package="TO-220",
            ja=Range(50.0, 65.0, "onsemi MC7800, ST L78, Vishay IRF540", "free air, no heatsink"),
            jb=None,
            jc=Range(0.1, 5.0, "TI LM317, TI LM1117, Vishay IRF540, onsemi MC7800, ST L78"),
        ),
    ),
    (
        re.compile(r"^TO-247-3(?:$|_)"),
        Typical(
            package="TO-247",
            ja=Range(40.0, 40.0, "Vishay IRFP240", "free air, no heatsink; one source"),
            jb=None,
            jc=Range(0.83, 0.83, "Vishay IRFP240", "one source"),
        ),
    ),
    (
        re.compile(r"^R_0402(?:$|_)"),
        Typical(
            package="R 0402",
            ja=None,
            jb=Range(90.0, 90.0, "Vishay thin film", "one source"),
            jc=None,
        ),
    ),
    (
        re.compile(r"^R_0603(?:$|_)"),
        Typical(
            package="R 0603",
            ja=Range(250.0, 250.0, "Vishay thin film", "one source"),
            jb=Range(63.0, 63.0, "Vishay thin film", "one source"),
            jc=None,
        ),
    ),
    (
        re.compile(r"^R_0805(?:$|_)"),
        Typical(
            package="R 0805",
            ja=None,
            jb=Range(38.0, 38.0, "Vishay thin film", "one source"),
            jc=None,
        ),
    ),
    (
        re.compile(r"^R_1206(?:$|_)"),
        Typical(
            package="R 1206",
            ja=Range(157.0, 220.0, "Vishay thin film, Vishay CRCW"),
            jb=Range(32.0, 32.0, "Vishay thin film", "one source"),
            jc=None,
        ),
    ),
)


def typical(footprint: str) -> Optional[Typical]:
    """Return typical thermal resistance ranges for a KiCad footprint id."""
    if not footprint:
        return None
    name = footprint.split(":")[-1].strip()
    if not name:
        return None
    for pat, entry in _TABLE:
        if pat.match(name):
            return entry
    return None


class Foster(NamedTuple):
    """Foster thermal network of parallel (R, tau) stages in series."""

    r: Tuple[float, ...]
    tau: Tuple[float, ...]

    def total(self) -> float:
        """Return total steady-state thermal resistance in K/W."""
        return sum(self.r)

    def zth(self, t: float) -> float:
        """Return transient thermal impedance in K/W at time t (s)."""
        if t <= 0.0:
            return 0.0
        return sum(-r * math.expm1(-t / tau) for r, tau in zip(self.r, self.tau))

    def rise(self, times: Sequence[float], powers: Sequence[float]) -> List[float]:
        """Return junction temperature rise in K for piecewise-linear power."""
        if len(times) != len(powers):
            raise ValueError("times and powers must have the same length")
        if not times:
            return []
        n_terms = len(self.r)
        state = [0.0] * n_terms
        out: List[float] = [0.0]
        t_prev = float(times[0])
        p_prev = float(powers[0])
        for idx in range(1, len(times)):
            t_cur = float(times[idx])
            p_cur = float(powers[idx])
            dt = t_cur - t_prev
            if dt < 0.0:
                raise ValueError("times must be non-decreasing")
            if dt > 0.0:
                dp = p_cur - p_prev
                for k in range(n_terms):
                    x = dt / self.tau[k]
                    em = -math.expm1(-x)
                    decay = 1.0 - em
                    if x < 1e-5:
                        ramp = x * (0.5 - x * (1.0 / 6.0 - x / 24.0))
                    else:
                        ramp = 1.0 - em / x
                    state[k] = state[k] * decay + self.r[k] * (p_prev * em + dp * ramp)
            out.append(sum(state))
            t_prev = t_cur
            p_prev = p_cur
        return out


def _scale_value(num_s: str, suffix: Optional[str], line_no: int, label: str) -> float:
    """Parse a positive finite float with an optional SI suffix."""
    val = float(num_s) * _SUFFIX.get(suffix or "", 1.0)
    if not math.isfinite(val):
        raise ValueError(f"line {line_no}: {label} is not finite")
    if val <= 0.0:
        raise ValueError(f"line {line_no}: {label} must be above 0")
    return val


def foster_text(text: str) -> Foster:
    """Parse user-entered Foster (R, tau) pairs into a Foster network."""
    rs: List[float] = []
    taus: List[float] = []
    for line_no, raw_line in enumerate(text.splitlines(), 1):
        for part in raw_line.split(";"):
            entry = part.strip()
            if not entry:
                continue
            m = _PAIR_RE.match(entry)
            if m is None:
                if _NONFINITE_RE.match(entry):
                    raise ValueError(f"line {line_no}: value is not finite")
                raise ValueError(f"line {line_no}: expected 'R tau' pair, got {entry!r}")
            r_val = _scale_value(m.group(1), m.group(3), line_no, "R")
            tau_val = _scale_value(m.group(5), m.group(7), line_no, "tau")
            rs.append(r_val)
            taus.append(tau_val)
            if len(rs) > MAX_NETWORK_TERMS:
                raise ValueError(f"line {line_no}: at most {MAX_NETWORK_TERMS} pairs allowed")
    if not rs:
        raise ValueError("no Foster pairs found")
    return Foster(tuple(rs), tuple(taus))


def _jacobi_eigen(mat: List[List[float]]) -> Tuple[List[float], List[List[float]]]:
    """Compute eigenvalues and eigenvectors of a real symmetric matrix by Jacobi rotations."""
    n = len(mat)
    a = [row[:] for row in mat]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    max_sweeps = 200
    for _ in range(max_sweeps):
        changed = False
        for p in range(n - 1):
            for q in range(p + 1, n):
                apq = a[p][q]
                app = a[p][p]
                aqq = a[q][q]
                if abs(apq) <= 1e-15 * (abs(app) + abs(aqq)):
                    continue
                changed = True
                tau_j = (aqq - app) / (2.0 * apq)
                t = math.copysign(1.0 / (abs(tau_j) + math.hypot(1.0, tau_j)), tau_j)
                c = 1.0 / math.hypot(1.0, t)
                s = t * c
                a[p][p] = app - t * apq
                a[q][q] = aqq + t * apq
                a[p][q] = 0.0
                a[q][p] = 0.0
                for k in range(n):
                    if k != p and k != q:
                        akp = a[k][p]
                        akq = a[k][q]
                        a[k][p] = c * akp - s * akq
                        a[p][k] = a[k][p]
                        a[k][q] = s * akp + c * akq
                        a[q][k] = a[k][q]
                for k in range(n):
                    vkp = v[k][p]
                    vkq = v[k][q]
                    v[k][p] = c * vkp - s * vkq
                    v[k][q] = s * vkp + c * vkq
        if not changed:
            break
    return [a[i][i] for i in range(n)], v


def cauer(r: Sequence[float], c: Sequence[float]) -> Foster:
    """Convert a Cauer thermal ladder into its exact Foster equivalent."""
    n = len(r)
    if n != len(c):
        raise ValueError("r and c must have the same length")
    if n < 1:
        raise ValueError("Cauer network must have at least 1 stage")
    if n > MAX_NETWORK_TERMS:
        raise ValueError(f"Cauer network allows at most {MAX_NETWORK_TERMS} stages")
    rv = [float(x) for x in r]
    cv = [float(x) for x in c]
    for i in range(n):
        if not (math.isfinite(rv[i]) and rv[i] > 0.0):
            raise ValueError(f"r[{i}] must be finite and above 0")
        if not (math.isfinite(cv[i]) and cv[i] > 0.0):
            raise ValueError(f"c[{i}] must be finite and above 0")
    if n == 1:
        return Foster((rv[0],), (rv[0] * cv[0],))

    g = [1.0 / x for x in rv]
    sqrt_c = [math.sqrt(x) for x in cv]
    mat = [[0.0] * n for _ in range(n)]
    for i in range(n):
        diag = g[i] + (g[i - 1] if i > 0 else 0.0)
        mat[i][i] = diag / cv[i]
        if i + 1 < n:
            off = -g[i] / (sqrt_c[i] * sqrt_c[i + 1])
            mat[i][i + 1] = off
            mat[i + 1][i] = off

    eigvals, eigvecs = _jacobi_eigen(mat)
    pairs: List[Tuple[float, float]] = []
    c0 = cv[0]
    for k in range(n):
        lam = eigvals[k]
        if not (math.isfinite(lam) and lam > 0.0):
            raise ValueError("Cauer matrix produced a non-positive eigenvalue")
        tau_k = 1.0 / lam
        q0 = eigvecs[0][k]
        r_k = (q0 * q0) / (lam * c0)
        pairs.append((tau_k, r_k))
    pairs.sort(key=lambda item: item[0])
    return Foster(tuple(r_k for _, r_k in pairs), tuple(tau_k for tau_k, _ in pairs))


def _local_tag(tag: str) -> str:
    """Return an XML tag name without its namespace prefix."""
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _attr_ci(elem: ET.Element) -> Dict[str, str]:
    """Return element attributes keyed by lower-case name."""
    return {k.lower(): v for k, v in elem.attrib.items()}


def _parse_pos_float(raw: str, name: str) -> float:
    """Parse a positive finite float attribute."""
    try:
        val = float(raw)
    except ValueError as exc:
        raise ValueError(f"bad number for {name}: {raw!r}") from exc
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"{name} must be finite and above 0, got {raw!r}")
    return val


def plecs(text: str) -> Foster:
    """Read the first thermal branch of a PLECS XML file as a Foster network."""
    if len(text) > _MAX_XML_BYTES or len(text.encode("utf-8")) > _MAX_XML_BYTES:
        raise ValueError("PLECS XML exceeds 5 MB limit")
    if _ENTITY_RE.search(text):
        raise ValueError("DOCTYPE and ENTITY declarations are not allowed")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"invalid XML: {exc}") from exc

    model: Optional[ET.Element] = None
    for elem in root.iter():
        if _local_tag(elem.tag) == "ThermalModel":
            model = elem
            break
    if model is None:
        raise ValueError("no ThermalModel found in PLECS XML")

    branch: Optional[ET.Element] = None
    for elem in model:
        if _local_tag(elem.tag) == "Branch":
            branch = elem
            break
    if branch is None:
        raise ValueError("no thermal branch found in ThermalModel")

    branch_type = _attr_ci(branch).get("type", "").strip().lower()
    if branch_type == "foster":
        rs: List[float] = []
        taus: List[float] = []
        for elem in branch:
            attrs = _attr_ci(elem)
            if "r" not in attrs or "tau" not in attrs:
                raise ValueError("Foster element must have R and Tau attributes")
            rs.append(_parse_pos_float(attrs["r"], "R"))
            taus.append(_parse_pos_float(attrs["tau"], "Tau"))
        if not rs:
            raise ValueError("Foster branch has no elements")
        if len(rs) > MAX_NETWORK_TERMS:
            raise ValueError(f"at most {MAX_NETWORK_TERMS} thermal elements allowed")
        return Foster(tuple(rs), tuple(taus))

    if branch_type == "cauer":
        rs = []
        cs: List[float] = []
        for elem in branch:
            attrs = _attr_ci(elem)
            if "r" not in attrs or "c" not in attrs:
                raise ValueError("Cauer element must have R and C attributes")
            rs.append(_parse_pos_float(attrs["r"], "R"))
            cs.append(_parse_pos_float(attrs["c"], "C"))
        if not rs:
            raise ValueError("Cauer branch has no elements")
        return cauer(rs, cs)

    raise ValueError(f"unknown thermal branch type: {branch_type!r}")
