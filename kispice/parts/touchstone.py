"""Read Touchstone files (.s1p, .s2p, .ts), and make a circuit from the measured S-parameters.

The formats: "Touchstone File Format Specification" version 1.1 and 2.0 of the IBIS Open Forum.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ..ltspice.library import read_text
from ..safety import check_file
from . import rational
from .rational import num

Matrix = List[List[complex]]

SUFFIX = re.compile(r"\.(?:s(\d+)p|ts)$", re.I)
MOST_PORTS = 8
MOST_POINTS = 240
GOOD, BAD = 0.04, 0.2  # the difference between a model and its file
_LOW = 2 * math.pi * 2e3  # a file that starts below this frequency also says what the part does at DC
_UNITS = {"HZ": 1.0, "KHZ": 1e3, "MHZ": 1e6, "GHZ": 1e9}
VERSION = 1  # of the circuits. After a change that gives other circuits, count it up: then KiSpice does not use the old ones on the disk
WAYS = {"series": "a part between the two ports", "shunt": "a part from the line to ground", "ports": "all ports, and their common ground"}


@dataclass
class Network:
    """S-parameters: for each angular frequency a matrix, with the reference resistance of each port."""

    ports: int
    omega: List[float] = field(default_factory=list)
    s: List[Matrix] = field(default_factory=list)
    z0: List[float] = field(default_factory=list)


def is_touchstone(path: Path) -> bool:
    return bool(SUFFIX.search(Path(path).name))


def read(path: Path) -> Network:
    """Read a file. Raise LookupError with the reason when it cannot be used."""
    check_file(path)
    return parse(read_text(path)[0], _ports_of_name(path))


def _ports_of_name(path: Path) -> int:
    found = SUFFIX.search(Path(path).name)
    return int(found.group(1)) if found and found.group(1) else 0


def parse(text: str, ports: int = 0) -> Network:
    """Read the text of a file. ports is the number in the name of the file. A file of version 2 says it itself."""
    unit, kind, form, refs = 1e9, "S", "MA", [50.0]
    option = False
    second = False
    order, shape = "", "full"
    numbers: List[float] = []
    where = "data"
    count = 0
    for raw in text.splitlines():
        line = raw.split("!", 1)[0].strip()
        if not line:
            continue
        if line[0] == "[":
            word, _, rest = line[1:].partition("]")
            word, rest = word.strip().lower(), rest.strip()
            if where == "information" and word != "end information":
                continue
            where = "data"
            if word == "version":
                second = True
            elif word == "number of ports":
                ports = _whole(rest)
            elif word == "two-port data order" or word == "two-port order":
                order = rest
            elif word == "number of frequencies":
                count = _whole(rest)
            elif word == "matrix format":
                shape = rest.lower()
            elif word == "reference":
                refs, where = [float(v) for v in rest.split()], "reference"
            elif word == "mixed-mode order":
                raise LookupError("The file has mixed-mode parameters. KiSpice reads single-ended parameters.")
            elif word == "begin information":
                where = "information"
            elif word in ("noise data", "end"):
                break
            continue
        if where == "information":
            continue
        if line[0] == "#":
            if not option:
                unit, kind, form, given = _options(line)
                refs = given or refs
                option = True
            continue
        try:
            values = [float(v) for v in line.split()]
        except ValueError:
            raise LookupError("KiSpice cannot read this line of the file: %s" % line[:60]) from None
        if where == "reference" and len(refs) < ports:
            refs += values
        else:
            numbers += values
    if not 1 <= ports <= MOST_PORTS:
        raise LookupError("The file has %d ports. KiSpice reads files with 1 to %d ports." % (ports, MOST_PORTS))
    cells = ports * ports if shape == "full" else ports * (ports + 1) // 2
    size = 1 + 2 * cells
    refs = (refs * ports)[:ports] if len(refs) < ports else refs[:ports]
    out = Network(ports, z0=refs)
    last = -1.0
    for at in range(0, len(numbers) - size + 1, size):
        f = numbers[at] * unit
        if f <= last or (count and len(out.omega) >= count):
            break  # the noise data of a 2-port starts at a lower frequency
        last = f
        pairs = [_complex(form, numbers[at + i], numbers[at + i + 1]) for i in range(1, size, 2)]
        out.omega.append(2 * math.pi * f)
        out.s.append(_to_s(_matrix(pairs, ports, shape, order), kind, refs, not second))
    if len(out.omega) < 3 or min(refs) <= 0:
        raise LookupError("The file has too few frequencies: %d. KiSpice needs 3 or more." % len(out.omega))
    return out


def _whole(text: str) -> int:
    try:
        return int(text.split()[0])
    except (ValueError, IndexError):
        return 0


def _options(line: str) -> Tuple[float, str, str, List[float]]:
    unit, kind, form, refs = 1e9, "S", "MA", []  # type: Tuple[float, str, str, List[float]]
    words = line[1:].upper().split()
    for i, word in enumerate(words):
        if word in _UNITS:
            unit = _UNITS[word]
        elif word in ("S", "Y", "Z", "H", "G"):
            kind = word
        elif word in ("MA", "DB", "RI"):
            form = word
        elif word == "R":
            for v in words[i + 1:]:
                try:
                    refs.append(float(v))
                except ValueError:
                    break
    return unit, kind, form, refs


def _complex(form: str, a: float, b: float) -> complex:
    if form == "RI":
        return complex(a, b)
    size = 10 ** (a / 20) if form == "DB" else a
    return complex(size * math.cos(math.radians(b)), size * math.sin(math.radians(b)))


def _matrix(v: Sequence[complex], n: int, shape: str, order: str) -> Matrix:
    if shape != "full":
        out = [[0j] * n for _ in range(n)]
        places = [(i, j) for i in range(n) for j in (range(i + 1) if shape == "lower" else range(i, n))]
        for (i, j), x in zip(places, v):
            out[i][j] = out[j][i] = x
        return out
    if n == 2 and order != "12_21":
        return [[v[0], v[2]], [v[1], v[3]]]
    return [list(v[i * n:(i + 1) * n]) for i in range(n)]


def _to_s(m: Matrix, kind: str, z0: Sequence[float], normal: bool) -> Matrix:
    """Turn Y, Z, H or G parameters into S-parameters. In version 1 they are divided by the reference resistance."""
    n = len(m)
    if kind == "S":
        return m
    if kind in "HG":
        if n != 2:
            raise LookupError("The file has %s-parameters with %d ports. They exist for 2 ports only." % (kind, n))
        scale = z0[0] if normal else 1.0
        up, down = (scale, 1 / scale) if kind == "H" else (1 / scale, scale)
        (a, b), (c, d) = m
        a, d = a * up, d * down
        m, kind, normal = [[1 / a, -b / a], [c / a, (a * d - b * c) / a]], "Y" if kind == "H" else "Z", False
    if normal:
        m = [[v * z0[0] if kind == "Z" else v / z0[0] for v in row] for row in m]
    eye = [[complex(i == j) for j in range(n)] for i in range(n)]
    if kind == "Z":
        less, more = [[m[i][j] - z0[i] * eye[i][j] for j in range(n)] for i in range(n)], [[m[i][j] + z0[i] * eye[i][j] for j in range(n)] for i in range(n)]
    else:
        less, more = [[eye[i][j] - z0[i] * m[i][j] for j in range(n)] for i in range(n)], [[eye[i][j] + z0[i] * m[i][j] for j in range(n)] for i in range(n)]
    # S = F less more^-1 F^-1 with F = 1 / sqrt(z0). Solve X more = less by its transpose.
    x = _solve([list(c) for c in zip(*more)], [list(c) for c in zip(*less)])
    return [[x[j][i] * math.sqrt(z0[j] / z0[i]) for j in range(n)] for i in range(n)]


def _solve(a: Matrix, b: Matrix) -> Matrix:
    n = len(a)
    rows = [list(p) + list(q) for p, q in zip(a, b)]
    for i in range(n):
        best = max(range(i, n), key=lambda k: abs(rows[k][i]))
        if not abs(rows[best][i]):
            raise LookupError("The file holds a matrix that KiSpice cannot turn into S-parameters.")
        rows[i], rows[best] = rows[best], rows[i]
        rows[i] = [v / rows[i][i] for v in rows[i]]
        for k in range(n):
            if k != i and rows[k][i]:
                rows[k] = [x - rows[k][i] * y for x, y in zip(rows[k], rows[i])]
    return [row[n:] for row in rows]


# ---- two terminals ---------------------------------------------------------------------------------------------------------------

def _middle(values: Sequence[float]) -> float:
    return sorted(values)[len(values) // 2]


def way(net: Network) -> str:
    """Return how a file with 2 ports measured a part: "series", "shunt", or "ports" when it is no part with two terminals."""
    if net.ports == 1:
        return "series"
    if net.ports != 2:
        return "ports"
    a, b = math.sqrt(net.z0[1] / net.z0[0]), math.sqrt(net.z0[0] / net.z0[1])
    series = _middle([max(abs(m[0][0] + m[1][0] * a - 1), abs(m[1][1] + m[0][1] * b - 1)) for m in net.s])
    shunt = _middle([max(abs(m[1][0] / a - m[0][0] - 1), abs(m[0][1] / b - m[1][1] - 1)) for m in net.s])
    if min(series, shunt) > 0.15:
        return "ports"
    return "series" if series <= shunt else "shunt"


def impedance(net: Network, how: str) -> List[complex]:
    """Return the impedance of a part with two terminals."""
    out = []
    root = math.sqrt(net.z0[0] * net.z0[-1])
    for m in net.s:
        if net.ports == 1:
            up, down = net.z0[0] * (1 + m[0][0]), 1 - m[0][0]
        else:
            through = (m[0][1] + m[1][0]) / 2
            if how == "series":
                up, down = root * ((1 + m[0][0]) * (1 + m[1][1]) - m[0][1] * m[1][0]), 2 * through
            else:
                up, down = 2 * root * through, (1 - m[0][0]) * (1 - m[1][1]) - m[0][1] * m[1][0]
        out.append(up / (down or 1e-12))
    return out


def _thin(omega: Sequence[float], rows: Sequence[Sequence[complex]], most: int = MOST_POINTS) -> List[int]:
    """Choose the samples for the fit: more of them where the response changes, and some in each decade."""
    if len(omega) <= most:
        return list(range(len(omega)))
    size = max(max(map(abs, r)) for r in rows) or 1.0
    way_ = [0.0]
    for i in range(1, len(omega)):
        change = max(abs(a - b) for a, b in zip(rows[i], rows[i - 1])) / size
        way_.append(way_[-1] + change + (math.log(omega[i] / omega[i - 1]) * 0.3 if omega[i - 1] > 0 else 0.1) + 2.0 / len(omega))
    keep = [0]
    for i in range(1, len(omega)):
        if way_[i] >= way_[-1] * len(keep) / (most - 1):
            keep.append(i)
    return keep if keep[-1] == len(omega) - 1 else keep + [len(omega) - 1]


@dataclass
class Circuit:
    """The text of a model, and what the user must know about it."""

    pins: List[str]
    lines: List[str]
    params: Dict[str, str]
    notes: List[str]
    how: str
    error: float  # the largest difference between the model and the file. 1 is the whole value
    top: float  # the angular frequency up to which the model was made
    problem: str = ""
    fit: Optional[rational.Fit] = None


def _frequency(w: float) -> str:
    f = w / (2 * math.pi)
    for unit, size in (("GHz", 1e9), ("MHz", 1e6), ("kHz", 1e3)):
        if f >= size * 0.9995:
            return "%.4g %s" % (f / size, unit)
    return "%.4g Hz" % f


def _bands(omega: Sequence[float]) -> List[float]:
    """Return the highest frequency of each try. A model of a smaller band can be good when one of the whole file is not."""
    return [omega[-1]] + [omega[-1] * share for share in (0.5, 0.25, 0.12, 0.06) if omega[-1] * share > 10 * omega[0] and sum(w <= omega[-1] * share for w in omega) >= 12]


def _choose(tries: Iterable[Circuit]) -> Circuit:
    """Return the first good circuit, or the one with the smallest error."""
    best: Optional[Circuit] = None
    for circuit in tries:
        if best is None or circuit.error < 0.7 * best.error:
            best = circuit
        if best.error < GOOD:
            break
    assert best is not None
    if best.error > BAD:
        best.problem = "KiSpice finds no good model for this file. The best one differs from it by up to %s." % _percent(best.error)
    elif best.error > GOOD:
        best.notes.append("The model differs from the file by up to %s." % _percent(best.error))
    return best


def _percent(error: float) -> str:
    return ("%.0f %%" if error >= 0.1 else "%.2g %%") % (100 * error)


def two_terminals(net: Network, how: str, name: str, conducts: Optional[bool] = None) -> Circuit:
    """Make a part with two pins from the impedance that was measured. conducts is True for a part that conducts DC, as a coil does, and None when nobody knows."""
    z = impedance(net, how)
    keep = [i for i in range(len(z)) if net.omega[i] > 0 and 0 < abs(z[i]) < 1e12]
    omega, z = [net.omega[i] for i in keep], [z[i] for i in keep]
    if len(omega) < 3:
        raise LookupError("The file has too few usable frequencies: %d. KiSpice needs 3 or more." % len(omega))
    low = z[:max(1, len(z) // 50)]
    blocks = _middle([v.imag for v in low]) < 0 and _middle([abs(v.imag) / (abs(v.real) + 1e-30) for v in low]) > 1
    notes = []
    if blocks and conducts:
        nano = _series_capacitor(omega, z) * 1e9
        if nano > 0:
            z, blocks = [v + 1j / (w * nano * 1e-9) for w, v in zip(omega, z)], False
            notes.append("The file has a capacitor of %.3g nF in series with the part. The model leaves it out, because the part conducts DC." % nano)
    if blocks and conducts is not False and omega[0] > _LOW:
        notes.append("At its lowest frequency, %s, the file has the impedance of a capacitor, so the model blocks DC." % _frequency(omega[0]))
        if conducts is None:
            notes[-1] += " For a part that conducts DC, use the reference FB, L or R."
    scatter = _scatter(omega, z)
    unit = net.z0[0]

    def judged(circuit: Circuit, value: Callable[[complex], complex]) -> Circuit:
        """Measure the error as a share of the impedance. What the scatter of the numbers explains does not count."""
        assert circuit.fit is not None
        rows = [(abs(value(circuit.fit.value(0, w)) / v - 1), s, w) for w, v, s in zip(omega, z, scatter) if w <= circuit.top]
        circuit.error = max(_middle([s for _, s, _ in rows]), max(off - 3 * s for off, s, _ in rows))
        rough, w = max((min(off, s), w) for off, s, w in rows)
        if rough > GOOD:
            circuit.notes.append("The impedance in the file scatters by %s near %s. The model follows its trend." % (_percent(rough), _frequency(w)))
        return circuit

    def tries() -> Iterable[Circuit]:
        for top in _bands(omega):
            count = sum(w <= top for w in omega)
            circuit = _branch(omega[:count], z[:count], scatter, name, blocks)
            yield judged(circuit, (lambda v: v) if circuit.params else (lambda v: 1 / v))
            circuit = _ports(Network(1, omega[:count], [[[(v - unit) / (v + unit)]] for v in z[:count]], [unit]), name)
            circuit.pins = ["1", "2"]
            yield judged(circuit, lambda v: unit * (1 + v) / (1 - v))

    best = _choose(tries())
    best.how, best.notes = how, notes + best.notes
    return best


def _series_capacitor(omega: Sequence[float], z: Sequence[complex]) -> float:
    """Return the capacitor that is in series with a coil in the file, or 0. The makers measure some beads through one."""
    end = next((i for i, v in enumerate(z) if v.imag >= 0), 0)  # the resonance of the two
    if end < 3:
        return 0.0
    x, y = [w * w for w in omega[:end]], [w * v.imag for w, v in zip(omega[:end], z)]  # a straight line: w * X = L * w^2 - 1 / C
    mx, my = sum(x) / end, sum(y) / end
    start = my - mx * sum((a - mx) * (b - my) for a, b in zip(x, y)) / sum((a - mx) ** 2 for a in x)
    return -1 / start if start < 0 else 0.0


def _scatter(omega: Sequence[float], z: Sequence[complex]) -> List[float]:
    """Return how much the values scatter, as a share of the value: the distance from a smooth curve through the neighbours, as the median of some samples.

    The noise of the measurement is about the same impedance at all small values, and the same admittance at all large ones.
    """
    if len(z) < 17:
        return [0.0] * len(z)
    x = [math.log(w) for w in omega]
    off = []
    for i in range(2, len(z) - 2):
        near = (i - 2, i - 1, i + 1, i + 2)
        guess = sum(z[a] * math.prod((x[i] - x[b]) / (x[a] - x[b]) for b in near if b != a) for a in near)
        off.append((abs(z[i] - guess), abs(z[i])))
    out = []
    for i, v in enumerate(z):
        some = off[max(0, min(i - 8, len(off) - 13)):max(13, i + 5)]
        out.append(max(_middle([d / m * (abs(v) / m) ** k for d, m in some]) for k in (-1, 0, 1)))
    return out


def _branch(omega: List[float], z: List[complex], scatter: Sequence[float], name: str, blocks: bool) -> Circuit:
    h = [1 / v for v in z] if blocks else z
    chosen = _thin(omega, [[complex(math.log(abs(v)), math.atan2(v.imag, v.real))] for v in h])
    first = omega[0]
    omega, h = [omega[i] for i in chosen], [h[i] for i in chosen]
    weight = [1 / abs(v) / math.hypot(1, scatter[i] / rational.GOAL) for i, v in zip(chosen, h)]
    fitted, triangles, data = rational.fit(omega, [h], [weight], rise=True, still=blocks)
    if fitted.rows[0][-1] < 0 or fitted.rows[0][0] < 0:
        fitted, triangles, data = rational.fit(omega, [h], [weight], rise=fitted.rows[0][-1] >= 0, still=blocks or fitted.rows[0][0] < 0)
    rational.make_passive(fitted, triangles, data)
    row = fitted.rows[0]
    notes, params = [], {}
    if not blocks:
        row[0] = float("%.6g" % row[0])
        params["RDC"] = num(row[0])
        if first > _LOW:
            notes.append("The data of the file starts at %s, so the DC resistance (RDC) is a guess. Set it to the value of the data sheet." % _frequency(first))
    lines = _admittance(name, fitted) if blocks else _impedance(name, fitted, max(map(abs, h)))
    return Circuit(["1", "2"], lines, params, notes, "", 0.0, omega[-1], fit=fitted)


def _admittance(name: str, fitted: rational.Fit) -> List[str]:
    row = fitted.rows[0]
    lines = [".subckt %s 1 2" % name]
    if row[0] > 0:
        lines.append("Rleak 1 2 %s" % num(1 / row[0]))
    if row[-1] > 0:
        lines.append("Crise 1 2 %s" % num(row[-1]))
    lines.append("Edrive u 0 1 2 1")
    more, nodes = rational.states(fitted.poles, "u")
    lines += more
    for n, (c, (node, k)) in enumerate(zip(row[1:-1], nodes), 1):
        lines.append("Gout%d 1 2 %s 0 %s" % (n, node, num(c * k)))
    return lines + [".ends " + name]


def _impedance(name: str, fitted: rational.Fit, size: float) -> List[str]:
    row = fitted.rows[0]
    lines = [".subckt %s 1 2 params: RDC=%s" % (name, num(row[0])), "Vsense 1 a 0", "Rdc a b {max(RDC,1u)}"]
    end = "b"
    if row[-1] > 0:
        lines.append("Lrise b c %s" % num(row[-1]))
        end = "c"
    lines += ["Eout %s 2 sum 0 1" % end, "Hdrive u 0 Vsense %s" % num(size)]
    more, nodes = rational.states(fitted.poles, "u")
    lines += more + ["Rsum sum 0 1"]
    for n, (c, (node, k)) in enumerate(zip(row[1:-1], nodes), 1):
        lines.append("Gout%d 0 sum %s 0 %s" % (n, node, num(c * k / size)))
    return lines + [".ends " + name]


# ---- ports -----------------------------------------------------------------------------------------------------------------------

def all_ports(net: Network, name: str) -> Circuit:
    """Make a circuit with a pin for each port, and one for their common return."""
    def tries() -> Iterable[Circuit]:
        for top in _bands(net.omega):
            count = sum(w <= top for w in net.omega)
            yield _ports(Network(net.ports, net.omega[:count], net.s[:count], net.z0), name)

    best = _choose(tries())
    best.how = "ports"
    return best


def _ports(net: Network, name: str) -> Circuit:
    n = net.ports
    top = max(abs(v) for m in net.s for row in m for v in row)
    equal = all(abs(m[i][j] - m[j][i]) < 0.02 * top for m in net.s for i in range(n) for j in range(i))
    place: Dict[Tuple[int, int], int] = {}
    for i in range(n):
        for j in range(n):
            place[i, j] = place[j, i] if equal and j < i else len(set(place.values()))
    count = len(set(place.values()))
    seen = {q: [ij for ij in place if place[ij] == q] for q in range(count)}
    rows = [[sum(m[i][j] for i, j in seen[q]) / len(seen[q]) for q in range(count)] for m in net.s]
    chosen = _thin(net.omega, rows)
    omega, rows = [net.omega[i] for i in chosen], [rows[i] for i in chosen]
    first = omega[0]
    guess = 0 < first < 0.05 * omega[-1]
    if guess:
        omega, rows = [0.0] + omega, [_at_dc(omega, rows)] + rows
    weight = [1.0] * len(omega)
    fitted, triangles, data = rational.fit(omega, [list(c) for c in zip(*rows)], [weight] * count, most=40)
    notes = []
    if max(rational.singular(m)[0][0] for m in net.s) > 1.01:
        notes.append("The part gives more power than it takes, as an amplifier does. The model has the gain of the file at all signal levels, and no supply current.")
    else:
        rational.make_bounded(fitted, triangles, data, lambda i, j: place[i, j], n)
    if first > 0.02 * omega[-1]:
        notes.append("The data of the file starts at %s. What the model does at DC and in a transient is a guess." % _frequency(first))
    pins = [str(i + 1) for i in range(n)]
    lines = [".subckt %s %s GND" % (name, " ".join("p" + p for p in pins))]
    for i, p in enumerate(pins):
        z = net.z0[i]
        lines += ["Vs%s p%s n%s 0" % (p, p, p), "Rs%s n%s GND %s" % (p, p, num(z)), "Ea%s a%s m%s n%s GND 0.5" % (p, p, p, p), "Ha%s m%s 0 Vs%s %s" % (p, p, p, num(z / 2))]
        more, nodes = rational.states(fitted.poles, "a" + p, p + "_")
        lines += more
        for k, q in enumerate(pins):
            row = fitted.rows[place[k, i]]
            factor = -2 / math.sqrt(net.z0[k] * z)
            terms = [(row[0], "a" + p, 1.0)] + [(c, node, sign) for c, (node, sign) in zip(row[1:-1], nodes)]
            lines += ["G%s_%s_%d n%s GND %s 0 %s" % (q, p, m, q, node, num(c * sign * factor)) for m, (c, node, sign) in enumerate(terms) if c]
    error = max(abs(fitted.value(q, w) - v) for w, line in zip(omega[guess:], rows[guess:]) for q, v in enumerate(line))
    return Circuit(pins + ["GND"], lines + [".ends " + name], {}, notes, "", error, omega[-1], fit=fitted)


def _at_dc(omega: Sequence[float], rows: Sequence[Sequence[complex]]) -> List[complex]:
    """Guess the value at DC: the real part is an even function of the frequency, so it is flat there."""
    a, b = omega[0] ** 2, omega[min(3, len(omega) - 1)] ** 2
    out = []
    for first, later in zip(rows[0], rows[min(3, len(rows) - 1)]):
        slope = (later.real - first.real) / (b - a)
        out.append(complex(max(-1.0, min(1.0, first.real - slope * a))))
    return out


def choices(path: Path) -> List[Dict[str, Any]]:
    """Return the ways to use a file, as list_models() does for the models of a SPICE file. best is the way in which the file was measured."""
    net = read(path)
    best = way(net)
    rows = []
    for how in ("series", "shunt", "ports"):
        if how == "ports" or net.ports == 2 or net.ports == 1 and how == "series":
            pins = ["1", "2"] if how != "ports" else [str(i + 1) for i in range(net.ports)] + ["GND"]
            text = "a part on the port" if net.ports == 1 and how == "series" else WAYS[how]
            rows.append({"name": how, "kind": "touchstone", "mtype": "", "pins": pins, "text": text, "best": how == best})
    return sorted(rows, key=lambda row: not row["best"])


def build(path: Path, how: str = "", pins: int = 0, store: Optional[Path] = None, conducts: Optional[bool] = None) -> Circuit:
    """Make the circuit. how is one of the names of choices(), or empty for the one that fits a part with this number of pins (0: any part).
    conducts tells if the part conducts DC: True for a coil, False for a capacitor, None for a part that nobody knows.

    A fit can take some seconds, so the folder store keeps the circuits.
    """
    check_file(path)
    text = read_text(path)[0]
    name = "sp_" + (re.sub(r"\W+", "_", Path(path).stem, flags=re.A).strip("_") or "file")
    how = how if how in WAYS else "two" if pins in (0, 2) else "ports"
    key = "\n".join([str(VERSION), name, how, str(conducts), str(_ports_of_name(path)), text])
    kept = store / (hashlib.sha256(key.encode("utf-8", "replace")).hexdigest() + ".json") if store else None
    old = _load(kept) if kept else None
    if old:
        return old
    net = parse(text, _ports_of_name(path))
    if how == "two":
        how = way(net)
    if how != "ports" and net.ports > 2:
        raise LookupError("The file has %d ports, so it is no part with two pins." % net.ports)
    wrong = "" if how in ("ports", way(net)) else "The data of the file do not have the form of %s. Use it as: %s." % (WAYS[how], WAYS[way(net)])
    try:
        made = all_ports(net, name) if how == "ports" else two_terminals(net, how, name, conducts)
    except LookupError as exc:
        raise LookupError(wrong or str(exc)) from None
    if made.problem and wrong:
        made.problem = wrong
    elif made.top < 0.98 * net.omega[-1] and not made.problem:
        made.notes.append("The model follows the file up to %s. The file ends at %s." % (_frequency(made.top), _frequency(net.omega[-1])))
    if kept:
        _save(kept, made)
    return made


def _load(path: Path) -> Optional[Circuit]:
    try:
        return Circuit(**json.loads(path.read_text("utf-8")))
    except (OSError, ValueError, TypeError):
        return None


def _save(path: Path, circuit: Circuit) -> None:
    part = path.with_name("%s.%d.part" % (path.name, os.getpid()))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        part.write_text(json.dumps({k: v for k, v in vars(circuit).items() if k != "fit"}), "utf-8")
        os.replace(str(part), str(path))
    except OSError:
        pass  # without the store, the next start takes a little longer
