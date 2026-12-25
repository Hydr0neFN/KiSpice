"""Fit measured frequency responses with a rational function, keep it passive, and write it as a circuit.

The method is vector fitting with common poles: B. Gustavsen and A. Semlyen, IEEE Trans. Power Delivery 14 (1999), with the relaxed condition of
B. Gustavsen (2006). It is plain Python, because KiSpice needs no other package. Each response has the form

    H(s) = H0 + s * rise + the sum over the poles p of c * s / (s - p)

H0 is the value at DC, and all other terms are exactly 0 there. A pole with an imaginary part stands for the pair, and has two factors.
"""

from __future__ import annotations

import cmath
import math
from dataclasses import dataclass
from operator import mul
from typing import Callable, Dict, List, Optional, Sequence, Tuple

Column = List[float]
GOAL = 1e-3  # the weighted error of a good fit
_OUTSIDE = 0.01  # how much a change outside the samples counts, against one at a sample
_SEARCH = 12  # the responses that the search of the poles uses: an 8 port has 36 or 64, and it would take minutes


@dataclass
class Fit:
    """The common poles (rad/s), and for each response H0, the factors of the poles, and the rise."""

    poles: List[complex]
    rows: List[List[float]]
    rms: float = 0.0
    worst: float = 0.0

    def value(self, row: int, w: float) -> complex:
        """Return a response at the angular frequency w."""
        return complex(sum(map(mul, self.rows[row], _terms(self.poles, 1j * w))))


def _dot(a: Column, b: Column) -> float:
    return sum(map(mul, a, b))


def _orthonormal(columns: Sequence[Column], q: List[Column], passes: int = 1, least: float = 0.0) -> List[Column]:
    """Add the columns to the orthonormal columns q. Return the factors of q that make each column.

    least: a column of which no more than this share is left counts as made by the others, and adds 0.
    """
    out = []
    for col in columns:
        factors = [0.0] * len(q)
        whole = math.sqrt(_dot(col, col))
        for _ in range(passes):
            for i, u in enumerate(q):
                k = _dot(u, col)
                factors[i] += k
                col = [x - k * y for x, y in zip(col, u)]
        size = math.sqrt(_dot(col, col))
        size = size if size > least * whole else 0.0
        factors.append(size)
        q.append([x / size for x in col] if size > 1e-300 else [0.0] * len(col))
        out.append(factors)
    return out


def _back(r: Sequence[Column], b: Sequence[float]) -> Column:
    """Solve R x = b. r holds the columns of the upper triangle R."""
    x = list(b)
    top = max((abs(c[-1]) for c in r), default=0.0)
    for j in reversed(range(len(r))):
        x[j] = x[j] / r[j][j] if abs(r[j][j]) > 1e-14 * top else 0.0
        for i in range(j):
            x[i] -= r[j][i] * x[j]
    return x


def _forward(r: Sequence[Column], b: Sequence[float]) -> Column:
    """Solve R' x = b."""
    x: Column = []
    top = max((abs(c[-1]) for c in r), default=0.0)
    for j, col in enumerate(r):
        x.append((b[j] - _dot(col[:j], x)) / col[j] if abs(col[j]) > 1e-14 * top else 0.0)
    return x


def _terms(poles: Sequence[complex], s: complex) -> List[complex]:
    """Return the terms of a row at the frequency s."""
    out: List[complex] = [1.0]
    for p in poles:
        a = s / (s - p)
        if p.imag:
            b = s / (s - p.conjugate())
            out += [a + b, 1j * (a - b)]
        else:
            out.append(a)
    return out + [s]


def _real(values: Sequence[complex]) -> Column:
    return [v.real for v in values] + [v.imag for v in values]


class _Data:
    """The samples: frequencies as s, and the responses with their weights."""

    def __init__(self, omega: Sequence[float], responses: Sequence[Sequence[complex]], weights: Sequence[Sequence[float]], rise: bool, still: bool, floor: float):
        self.s = [1j * w for w in omega]
        self.responses, self.weights, self.rise, self.still = responses, weights, rise, still
        self.search = _strongest(responses, _SEARCH) if len(responses) > _SEARCH and all(w is weights[0] for w in weights) else responses
        self.unit = max(omega)
        self.low = floor * min(w for w in omega if w > 0)

    def columns(self, poles: Sequence[complex]) -> List[List[complex]]:
        """Return the values of each term: 1, the poles, s. The last one has a scale."""
        rows = [_terms(poles, s) for s in self.s]
        table = [list(c) for c in zip(*rows)]
        table[-1] = [v / self.unit for v in table[-1]]
        return table

    def base(self, table: List[List[complex]], weight: Sequence[float]) -> List[Column]:
        used = table[1 if self.still else 0:len(table) if self.rise else -1]
        return [_real([w * v for w, v in zip(weight, col)]) for col in used]


def _strongest(responses: Sequence[Sequence[complex]], most: int) -> List[List[complex]]:
    """Return a few sums of many responses that hold nearly all of them. The poles are the same, and so is the best place for them."""
    left = [_real(h) for h in responses]
    factors: List[Column] = []
    for _ in range(most):
        size, col = max((_dot(c, c), c) for c in left)
        if size > 0:
            unit = [x / math.sqrt(size) for x in col]
            factors.append([_dot(unit, c) for c in left])
            left = [[x - k * y for x, y in zip(c, unit)] for k, c in zip(factors[-1], left)]
    rows: List[Column] = []
    _orthonormal(factors, rows, 2)
    return [[sum(map(mul, row, at)) for at in zip(*responses)] for row in rows]


def _relocate(data: _Data, poles: List[complex]) -> List[complex]:
    """Return better poles: the zeros of a function sigma for which sigma * H has the old poles."""
    table = data.columns(poles)
    inner = table[1:-1] + [table[0]]
    count = len(inner)
    stacked: List[Column] = [[] for _ in inner]
    shared: Dict[int, List[Column]] = {}
    scale = 0.0
    for h, weight in zip(data.search, data.weights):
        if id(weight) not in shared:
            q: List[Column] = []
            _orthonormal(data.base(table, weight), q)
            shared[id(weight)] = q
        q = list(shared[id(weight)])
        size = len(q)
        wh = [w * v for w, v in zip(weight, h)]
        scale += sum(abs(v) ** 2 for v in wh)
        r = _orthonormal([_real([a * b for a, b in zip(wh, col)]) for col in inner], q)
        for j, col in enumerate(r):
            stacked[j] += col[size:] + [0.0] * (count - 1 - j)
    pull = math.sqrt(scale) / len(data.s)
    for col, values in zip(stacked, inner):
        col.append(pull * sum(v.real for v in values))
    rhs = [0.0] * (len(stacked[0]) - 1) + [pull * len(data.s)]
    q = []
    r = _orthonormal(stacked, q)
    c = _back(r, [_dot(u, rhs) for u in q])
    top = max(map(abs, c)) or 1.0
    if abs(c[-1]) < 1e-9 * top:
        c[-1] = 1e-9 * top
    # The samples say nothing about a pole that is far from them. It could only make the model wrong there.
    return [p * min(max(1.0, data.low / abs(p)), 4 * data.unit / abs(p)) for p in _zeros(poles, c[:-1], c[-1])]


def _zeros(poles: Sequence[complex], c: Sequence[float], d: float) -> List[complex]:
    """Return the zeros of d + the sum of the terms, in the left half plane (method of Ehrlich and Aberth)."""
    places: List[complex] = []
    parts: List[complex] = []
    i = 0
    for p in poles:
        if p.imag:
            d += 2 * c[i]
            k = p * complex(c[i], c[i + 1])
            places += [p, p.conjugate()]
            parts += [k, k.conjugate()]
            i += 2
        else:
            d += c[i]
            places.append(complex(p.real))
            parts.append(complex(p.real * c[i]))
            i += 1
    if not d:
        d = 1e-12 * max(map(abs, c))
    z = [p * (1 + 0.004 * (n % 7 + 1)) + 1j * abs(p) * 0.003 * (n % 5 + 1) for n, p in enumerate(places)]
    done = [False] * len(z)
    for _ in range(200):
        for n, x in enumerate(z):
            if done[n]:
                continue
            f, slope, poly = complex(d), 0j, 0j
            for p, k in zip(places, parts):
                gap = 1 / (x - p) if x != p else complex(1e30)
                f += k * gap
                slope -= k * gap * gap
                poly += gap
            others = sum(1 / (x - y) for m, y in enumerate(z) if m != n and x != y)
            try:
                step = 1 / (slope / f + poly - others)
            except ZeroDivisionError:
                step = 0j
            if abs(step) > 0.5 * abs(x):
                step *= 0.5 * abs(x) / abs(step)
            z[n] = x - step
            done[n] = abs(step) <= 1e-11 * abs(x)
        if all(done):
            break
    pairs = [x for x in z if x.imag > 1e-7 * abs(x)]
    single = sorted((x.real for x in z if abs(x.imag) <= 1e-7 * abs(x)), key=abs)
    lower = len(z) - len(pairs) - len(single)
    pairs = sorted(pairs, key=abs)[:len(pairs) if lower >= len(pairs) else lower]
    single += [-abs(x) for x in sorted((x for x in z if x.imag < -1e-7 * abs(x)), key=abs)[len(pairs):]]
    out: List[complex] = [complex(-abs(x.real) or -1e-6 * abs(x), x.imag) for x in pairs]
    return out + [complex(-abs(x) or -1.0) for x in single]


def _factors(data: _Data, poles: Sequence[complex]) -> Tuple[Fit, List[List[Column]]]:
    """Return the best factors for the poles, and for each response the triangle R of its equations."""
    table = data.columns(poles)
    rows, triangles = [], []
    total, worst = 0.0, 0.0
    shared: Dict[int, Tuple[List[Column], List[Column]]] = {}
    for h, weight in zip(data.responses, data.weights):
        if id(weight) not in shared:
            q: List[Column] = []
            r = _orthonormal(data.base(table, weight), q, 2, 1e-9)  # two equal poles would get huge factors that cancel each other
            shared[id(weight)] = q, r
        q, r = shared[id(weight)]
        rhs = _real([w * v for w, v in zip(weight, h)])
        x = _back(r, [_dot(u, rhs) for u in q])
        rows.append(([0.0] if data.still else []) + (x if data.rise else x + [0.0]))
        rows[-1][-1] /= data.unit
        triangles.append(r)
        scaled = rows[-1][:-1] + [rows[-1][-1] * data.unit]
        for i, (w, v) in enumerate(zip(weight, h)):
            e = abs(w * (v - sum(k * col[i] for k, col in zip(scaled, table))))
            total += e * e
            worst = max(worst, e)
    return Fit(list(poles), rows, math.sqrt(total / (len(rows) * len(data.s))), worst), triangles


def _errors(data: _Data, fit: Fit) -> List[float]:
    """Return the error at each frequency, for all responses together."""
    table = data.columns(fit.poles)
    out = [0.0] * len(data.s)
    for h, weight, row in zip(data.responses, data.weights, fit.rows):
        scaled = row[:-1] + [row[-1] * data.unit]
        for i, (w, v) in enumerate(zip(weight, h)):
            out[i] += abs(w * (v - sum(k * col[i] for k, col in zip(scaled, table)))) ** 2
    return out


def _turns(responses: Sequence[Sequence[complex]]) -> float:
    """Return how often the phase of a response turns around. A long line turns it often."""
    most = 0.0
    for h in responses:
        top = max(map(abs, h))
        large = [v for v in h if abs(v) > 0.1 * top]
        most = max(most, abs(sum(cmath.phase(b / a) for a, b in zip(large, large[1:]))) / (2 * math.pi) if top else 0.0)
    return most


def fit(omega: Sequence[float], responses: Sequence[Sequence[complex]], weights: Sequence[Sequence[float]], rise: bool = False, still: bool = False,
        goal: float = GOAL, most: int = 30, floor: float = 0.1) -> Tuple[Fit, List[List[Column]], _Data]:
    """Fit the responses with as few poles as the goal for the weighted error needs. still leaves H0 out, rise adds a term that grows with the frequency.

    floor: the lowest place of a pole, as a share of the lowest frequency that is not 0.
    """
    data = _Data(omega, responses, weights, rise, still, floor)
    low, high = min(w for w in omega if w > 0), max(omega)
    poles: List[complex] = [complex(-math.sqrt(low * high))]
    count = min(int(_turns(responses)) + 1, most // 2 - 2)
    if count > 2:  # a delay needs poles at equal distances
        poles += [complex(-w / 20, w) for w in (low + (high - low) * (i + 0.5) / count for i in range(count))]
    else:
        poles += [complex(-w / 20, w) for w in (low * (high / low) ** 0.3, low * (high / low) ** 0.8)]
    best: Optional[Tuple[Fit, List[List[Column]]]] = None
    stale = 0
    while True:
        now: Optional[Tuple[Fit, List[List[Column]]]] = None
        for _ in range(8):
            poles = _relocate(data, poles)
            new = _factors(data, poles)
            better = now is None or new[0].rms < 0.97 * now[0].rms
            if now is None or new[0].rms < now[0].rms:
                now = new
            if not better or now[0].rms < goal:
                break
        assert now is not None
        size = sum(2 if p.imag else 1 for p in now[0].poles)
        if best is None or now[0].rms < 0.85 * best[0].rms:
            best, stale = now, 0
        else:
            stale += 1
        if best[0].rms < goal or stale >= 3 or size + 2 > min(most, len(omega) - 2):
            return best[0], best[1], data
        poles = list(now[0].poles)
        errors = _errors(data, now[0])
        far = sorted(range(len(errors)), key=lambda i: -errors[i])
        taken = [abs(p) for p in poles if p.imag and -p.real < 0.2 * abs(p)]
        for _ in range(min(1 + (now[0].rms > 4 * goal) + (now[0].rms > 16 * goal), (min(most, len(omega) - 2) - size) // 2)):
            w = next((omega[i] for i in far if omega[i] > 0 and all(abs(omega[i] - t) > 0.02 * t for t in taken)), math.sqrt(low * high))
            taken.append(w)
            poles.append(complex(-0.02 * w, w))


# ---- passivity -------------------------------------------------------------------------------------------------------------------

def _grid(omega: Sequence[float], poles: Sequence[complex]) -> List[float]:
    """Return the frequencies for a test: the samples, 3 decades more on each side, and the neighbourhood of each pole."""
    low, high = min(w for w in omega if w > 0) / 1e3, max(omega) * 1e3
    steps = int(24 * math.log10(high / low)) + 1
    out = set(w for w in omega if w > 0) | {low * (high / low) ** (i / steps) for i in range(steps + 1)}
    for p in poles:
        out |= {abs(abs(p.imag) + k * p.real) or abs(p) for k in (-3, -1.5, -0.7, -0.3, 0, 0.3, 0.7, 1.5, 3)}
    return sorted(w for w in out if w > 0)


def _between(grid: Sequence[float], poles: Sequence[complex], below: Callable[[float, float], bool], limit: float) -> List[float]:
    """Return frequencies between the points of the grid at which a value is above the limit. below(w, x) tells if the value at w is below x.

    Between two points, a value grows by about the square of the step, compared with the distance to the next pole. So divide a step only while this growth can pass the limit."""
    out = []
    for ends in zip(grid, grid[1:]):
        todo = [ends]
        while todo:
            a, c = todo.pop()
            far = min((math.hypot(p.real, max(a - abs(p.imag), abs(p.imag) - c, 0.0)) for p in poles), default=math.inf)
            growth = min(0.1, 0.5 * ((c - a) / far) ** 2)
            if growth < 1e-5 or below(a, limit - growth) and below(c, limit - growth):
                continue
            b = 0.5 * (a + c)
            if not a < b < c:  # the step is as small as a number can be
                continue
            if not below(b, limit):
                out.append(b)
                break
            todo += [(a, b), (b, c)]
    return out


def _correct(rows: List[List[float]], triangles: List[List[Column]], data: _Data, wanted: Sequence[Tuple[Dict[int, Column], float]]) -> None:
    """Change the factors as little as possible, so that each linear condition of them grows by its amount."""
    start = 1 if data.still else 0
    stop = None if data.rise else -1

    def used(col: Column) -> Column:
        scaled = col[:-1] + [col[-1] / data.unit]
        return scaled[start:stop]

    reduced = [{q: _forward(triangles[q], used(col)) for q, col in parts.items()} for parts, _ in wanted]
    matrix = [[sum(_dot(a[q], b[q]) for q in a if q in b) for b in reduced] for a in reduced]
    factors = solve(matrix, [g for _, g in wanted])
    for q, row in enumerate(rows):
        total: Column = []
        for k, parts in zip(factors, reduced):
            if q in parts:
                total = [x + k * y for x, y in zip(total, parts[q])] if total else [k * y for y in parts[q]]
        if total:
            step = _back(triangles[q], total)
            full = [0.0] * start + step + ([0.0] if stop else [])
            full[-1] /= data.unit
            row[:] = [x + y for x, y in zip(row, full)]


def solve(matrix: List[Column], rhs: Sequence[float]) -> Column:
    """Solve a small symmetric system. A row that depends on the others gives 0."""
    n = len(rhs)
    a = [list(row) + [b] for row, b in zip(matrix, rhs)]
    size = [math.sqrt(abs(a[i][i])) or 1.0 for i in range(n)]
    a = [[v / (size[i] * (size[j] if j < n else 1.0)) for j, v in enumerate(row)] for i, row in enumerate(a)]
    kept = []
    for i in range(n):
        if abs(a[i][i]) < 1e-9:
            continue
        kept.append(i)
        for k in range(n):
            if k != i and a[k][i]:
                f = a[k][i] / a[i][i]
                a[k] = [x - f * y for x, y in zip(a[k], a[i])]
    return [a[i][n] / a[i][i] / size[i] if i in kept else 0.0 for i in range(n)]


def _dips(values: Sequence[float], floor: float) -> List[int]:
    """Return the place of the lowest value in each run of values below the floor."""
    out: List[int] = []
    inside = False
    for i, v in enumerate(values):
        if v < floor:
            if inside and v < values[out[-1]]:
                out[-1] = i
            elif not inside:
                out.append(i)
        inside = v < floor
    return out


def make_passive(model: Fit, triangles: List[List[Column]], data: _Data) -> bool:
    """Correct one impedance or admittance, so that its part after H0 has no negative resistance. Return False when H0 had to help."""
    row = model.rows[0]
    row[0], row[-1] = max(row[0], 0.0), max(row[-1], 0.0)
    grid = _grid([s.imag for s in data.s], model.poles)
    terms = [_terms(model.poles, 1j * w) for w in grid]
    real = [[t.real for t in line] for line in terms]

    def loss(line: List[complex]) -> float:
        return (_dot(row, [t.real for t in line]) - row[0]) / (abs(sum(map(mul, row, line))) + 1e-30)

    clean: Column = []  # the factors when the grid had no fault for the first time
    first = 0
    for turn in range(40):
        ratio = [loss(line) for line in terms]
        low = _dips(ratio, -1e-9)
        if not low:
            if not clean:
                clean, first = list(row), turn
            more = _between(grid, model.poles, lambda w, x: -loss(_terms(model.poles, 1j * w)) < x, 1e-9)
            if not more:
                return True
            grid = sorted(set(grid + more))
            terms = [_terms(model.poles, 1j * w) for w in grid]
            real = [[t.real for t in line] for line in terms]
            ratio = [loss(line) for line in terms]
            low = _dips(ratio, -1e-9)
        size = [abs(sum(map(mul, row, line))) + 1e-30 for line in terms]
        keep = row[0]
        margin = min(1e-5 * 2.0 ** (turn - first), 3e-3)
        wanted = []
        for i in low:
            line = [0.0] + real[i][1:-1] + [0.0]
            wanted.append(({0: [v / size[i] for v in line]}, margin - ratio[i]))
        _correct(model.rows, triangles, data, wanted)
        row = model.rows[0]
        row[0], row[-1] = keep, max(row[-1], 0.0)
    if clean:  # what is left is small, and more turns can bend the model
        row[:] = clean
    lift = 0.0

    def lacks(w: float) -> float:
        line = _terms(model.poles, 1j * w)
        return row[0] - _dot(row, [t.real for t in line])

    for _ in range(60):
        lift = max(lift, *map(lacks, grid))
        more = _between(grid, model.poles, lambda w, x: lacks(w) - lift < x * abs(sum(map(mul, row, _terms(model.poles, 1j * w)))), 1e-9)
        if not more:
            break
        grid = sorted(set(grid + more))
    row[0] += lift
    return False


def singular(matrix: Sequence[Sequence[complex]]) -> List[Tuple[float, List[complex], List[complex]]]:
    """Return (value, u, v) for the singular values of a small square matrix, the largest first (method of Jacobi)."""
    n = len(matrix)
    a = [[sum(matrix[k][i].conjugate() * matrix[k][j] for k in range(n)) for j in range(n)] for i in range(n)]
    v = [[complex(i == j) for j in range(n)] for i in range(n)]
    for _ in range(12):
        off = max((abs(a[i][j]) for i in range(n) for j in range(i)), default=0.0)
        if off < 1e-14:
            break
        for i in range(n):
            for j in range(i + 1, n):
                m = abs(a[i][j])
                if m < 1e-16:
                    continue
                phase = a[i][j] / m
                angle = 0.5 * math.atan2(2 * m, a[j][j].real - a[i][i].real)
                c, s = math.cos(angle), math.sin(angle)
                for row in (*a, *v):
                    x, y = row[i], row[j]
                    row[i], row[j] = c * x - s * phase.conjugate() * y, s * phase * x + c * y
                x_row, y_row = a[i], a[j]
                a[i] = [c * x - s * phase * y for x, y in zip(x_row, y_row)]
                a[j] = [s * phase.conjugate() * x + c * y for x, y in zip(x_row, y_row)]
    out = []
    for j in range(n):
        value = math.sqrt(max(a[j][j].real, 0.0))
        right = [v[i][j] for i in range(n)]
        left = [sum(matrix[i][k] * right[k] for k in range(n)) / (value or 1.0) for i in range(n)]
        out.append((value, left, right))
    return sorted(out, key=lambda t: -t[0])


def _below(matrix: Sequence[Sequence[complex]], limit: float) -> bool:
    """Tell if no singular value of a matrix M is above the limit: then limit^2 - M' M has a triangle (method of Cholesky). This takes a small part of the time of singular()."""
    columns = list(zip(*matrix))
    others = [[v.conjugate() for v in col] for col in columns]
    triangle: List[List[complex]] = []
    for i, col in enumerate(columns):
        row: List[complex] = []
        for j, done in enumerate(triangle):
            row.append(-(sum(map(mul, columns[j], others[i])) + sum(map(mul, row, done))) / done[j])
        rest = limit ** 2 - sum(abs(v) ** 2 for v in col) - sum(abs(v) ** 2 for v in row)
        if not rest > 0:  # also for a value that is not a number
            return False
        triangle.append([v.conjugate() for v in row] + [complex(math.sqrt(rest))])
    return True


def make_bounded(model: Fit, data: _Data, place: Callable[[int, int], int], ports: int, limit: float = 1 - 1e-6) -> None:
    """Correct S-parameters so that no port gives more power than the others take."""
    grid = [0.0] + _grid([s.imag for s in data.s], model.poles)
    terms = [_terms(model.poles, 1j * w) for w in grid]
    # A change must also be small where the file has no data. Without this condition, a repair at one frequency there makes a larger error at the next one.
    rows = [_terms(model.poles, s)[:-1] for s in data.s] + [[_OUTSIDE * v for v in line[:-1]] for line in terms]
    triangles = [_orthonormal([_real(col) for col in zip(*rows)], [], 2, 1e-9)] * len(model.rows)

    def matrix(line: List[complex]) -> List[List[complex]]:
        at = [complex(sum(map(mul, row, line))) for row in model.rows]
        return [[at[place(i, j)] for j in range(ports)] for i in range(ports)]

    def look() -> List[List[Tuple[float, List[complex], List[complex]]]]:
        """Return the singular values for each frequency at which one is above the limit, and nothing for the others."""
        nonlocal grid, terms
        found = [matrix(line) for line in terms]
        out = [[] if _below(m, limit + 1e-9) else singular(m) for m in found]
        if any(out):
            return out
        known = dict(zip(grid, found))

        def below(w: float, x: float) -> bool:
            if w not in known:
                known[w] = matrix(_terms(model.poles, 1j * w))
            return _below(known[w], x)

        new = _between(grid, model.poles, below, limit + 1e-9)
        if new:
            both = dict(zip(grid, terms))
            both.update((w, _terms(model.poles, 1j * w)) for w in new)
            grid = sorted(both)
            terms = [both[w] for w in grid]
        return [singular(known[w]) if w in new else [] for w in grid]

    tops: List[float] = []
    for turn in range(40):
        found = look()
        if not any(found):
            return
        tops.append(max(f[0][0] for f in found if f) - limit)
        if turn > 7 and (min(tops) > 1 or min(tops[-8:]) > 0.5 * min(tops[:-8]) and not 1e-3 < tops[-1] < 0.03):
            break  # some files hold numbers that no passive part has
        wanted = []
        margin = min(2e-6 * 2.0 ** turn, 1e-3)
        for rank in range(ports):
            sizes = [f[rank][0] if f else 0.0 for f in found]
            for i in (i for i, size in enumerate(sizes) if size > limit and size >= max(sizes[max(i - 1, 0):i + 2])):
                value, left, right = found[i][rank]
                parts: Dict[int, Column] = {}
                for a in range(ports):
                    for b in range(ports):
                        k = left[a].conjugate() * right[b]
                        col = [(k * t).real for t in terms[i]]
                        q = place(a, b)
                        parts[q] = [x + y for x, y in zip(parts[q], col)] if q in parts else col
                wanted.append((parts, limit - margin - value))
        _correct(model.rows, triangles, data, wanted)
    for _ in range(60):  # after the first time, look() also finds frequencies between the points, but not the highest value at once
        found = look()
        if not any(found):
            break
        top = max(f[0][0] for f in found if f)
        model.rows[:] = [[v * limit / top for v in row] for row in model.rows]


# ---- circuits --------------------------------------------------------------------------------------------------------------------

def num(x: float) -> str:
    return "%.12g" % x


def states(poles: Sequence[complex], drive: str, tag: str = "") -> Tuple[List[str], List[Tuple[str, float]]]:
    """Return the lines that make the terms of all poles from the voltage of the node drive, and for each factor its node with a sign and a size."""
    lines: List[str] = []
    nodes: List[Tuple[str, float]] = []
    for n, p in enumerate(poles, 1):
        size, a = abs(p), "x%s%d" % (tag, n)
        lines += ["C%s %s %s %s" % (a, drive, a, num(1 / size)), "R%s %s 0 %s" % (a, a, num(size / -p.real))]
        if not p.imag:
            nodes.append((a, 1.0))
            continue
        b, turn = "y%s%d" % (tag, n), num(p.imag / size)
        lines += ["G%s %s 0 %s 0 %s" % (a, a, b, turn), "C%s %s 0 %s" % (b, b, num(1 / size)), "R%s %s 0 %s" % (b, b, num(size / -p.real)),
                  "G%s 0 %s %s 0 %s" % (b, b, a, turn)]
        nodes += [(a, 2.0), (b, -2.0)]
    return lines, nodes
