"""Expressions with traces and measurements, for example V(out)/V(in) or max(I(R1)).

V, I and P take the text up to the closing parenthesis as names of nets, pins or parts. So V(Net-(U1-Pad3)) works without quotes.
"""

from __future__ import annotations

import cmath
import math
import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .values import format_eng, normalize, parse_number


class ExprError(ValueError):
    """The expression is not correct or has no result."""


class Wave:
    """Values y over an axis x (time, frequency or a swept value)."""

    __slots__ = ("x", "y", "axis")

    def __init__(self, x: Sequence[float], y: Sequence[Any], axis: str = "time"):
        self.x, self.y, self.axis = x, y, axis

    def __len__(self) -> int:
        return len(self.y)

    @property
    def is_complex(self) -> bool:
        return bool(self.y) and isinstance(self.y[0], complex)


Value = Union[float, complex, Wave]
Node = Tuple[Any, ...]

_NUMBER = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?(?:[A-Za-z\u00b5\u03bc\u2126\u03a9%]+\d*)?")
_NAME = re.compile(r"[A-Za-z_]\w*(?:\.\w+)*")
_SIGNALS = ("V", "I", "P")
_NOTES: ContextVar[Optional[List[str]]] = ContextVar("expr_notes", default=None)


@contextmanager
def collect_notes() -> Iterator[List[str]]:
    """Collect measurement notes produced while evaluating expressions in this block."""
    notes: List[str] = []
    token = _NOTES.set(notes)
    try:
        yield notes
    finally:
        _NOTES.reset(token)


def _note(text: str) -> None:
    sink = _NOTES.get()
    if sink is not None and text not in sink:
        sink.append(text)


class _Parser:
    def __init__(self, text: str):
        self.text, self.pos, self.depth = text, 0, 0

    def fail(self, message: str) -> ExprError:
        return ExprError("%s at position %d of %r" % (message, self.pos + 1, self.text))

    def peek(self) -> str:
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def take(self, symbol: str) -> bool:
        if self.peek() and self.text.startswith(symbol, self.pos):
            self.pos += len(symbol)
            return True
        return False

    def sum(self) -> Node:
        left = self.product()
        while True:
            if self.take("+"):
                left = ("+", left, self.product())
            elif self.take("-"):
                left = ("-", left, self.product())
            else:
                return left

    def product(self) -> Node:
        left = self.unary()
        while True:
            if self.peek() == "*" and not self.text.startswith("**", self.pos):
                self.pos += 1
                left = ("*", left, self.unary())
            elif self.take("/"):
                left = ("/", left, self.unary())
            else:
                return left

    def unary(self) -> Node:
        if self.take("-"):
            return ("neg", self.unary())
        if self.take("+"):
            return self.unary()
        base = self.atom()
        if self.take("^") or self.take("**"):
            return ("^", base, self.unary())
        return base

    def atom(self) -> Node:
        c = self.peek()
        if not c:
            raise self.fail("the expression ends too early")
        if self.take("("):
            self.depth += 1
            if self.depth > 100:
                raise ExprError("too many brackets")
            try:
                inner = self.sum()
            finally:
                self.depth -= 1
            if not self.take(")"):
                raise self.fail("a ')' is missing")
            return inner
        m = _NUMBER.match(self.text, self.pos)
        if m:
            try:
                number = parse_number(m.group())
            except ValueError:
                raise self.fail("%r is not a number" % m.group()) from None
            self.pos = m.end()
            return ("num", number)
        m = _NAME.match(self.text, self.pos)
        if not m:
            raise self.fail("%r is not expected" % c)
        self.pos = m.end()
        name = m.group()
        if self.peek() != "(":
            return ("var", name)
        self.pos += 1
        if name.upper() in _SIGNALS:
            return ("sig", name.upper(), tuple(self.names()))
        self.depth += 1
        if self.depth > 100:
            raise ExprError("too many brackets")
        try:
            args = []
            if not self.take(")"):
                while True:
                    args.append(self.sum())
                    if self.take(")"):
                        break
                    if not self.take(","):
                        raise self.fail("',' or ')' is missing")
        finally:
            self.depth -= 1
        if name.lower() not in FUNCTIONS:
            raise self.fail("the function %s() is not known" % name)
        return ("call", name.lower(), tuple(args))

    def names(self) -> List[str]:
        """Read names up to the closing parenthesis. Parentheses and quotes in a name are allowed."""
        out, current, depth = [], "", 0
        while self.pos < len(self.text):
            c = self.text[self.pos]
            self.pos += 1
            if c == '"' and not current.strip():
                end = self.text.find('"', self.pos)
                if end < 0:
                    raise self.fail("a quote is missing")
                current = self.text[self.pos:end]
                self.pos = end + 1
                continue
            if c == ")" and depth == 0:
                out.append(current.strip())
                if not all(out) or len(out) > 2:
                    raise self.fail("one or two names are expected")
                return out
            if c == "," and depth == 0:
                out.append(current.strip())
                current = ""
                continue
            depth += (c == "(") - (c == ")")
            current += c
        raise self.fail("a ')' is missing")


def parse(text: str) -> Node:
    """Return the syntax tree of an expression."""
    p = _Parser(normalize(str(text)).strip().lstrip("="))
    tree = p.sum()
    if p.peek():
        raise p.fail("%r is not expected" % p.peek())
    return tree


def walk(tree: Node) -> Iterator[Node]:
    """Yield every node of the tree."""
    yield tree
    for item in tree[1:]:
        if isinstance(item, tuple) and item and isinstance(item[0], (str, tuple)):
            if isinstance(item[0], tuple):
                for sub in item:
                    yield from walk(sub)
            elif tree[0] != "sig":
                yield from walk(item)


def signals(tree: Node) -> List[Tuple[str, Tuple[str, ...]]]:
    """Return the V, I and P terms, for example ("I", ("R1",))."""
    return [(n[1], n[2]) for n in walk(tree) if n[0] == "sig"]


def variables(tree: Node) -> List[str]:
    return [n[1] for n in walk(tree) if n[0] == "var"]


class Env:
    """Gives the values of names. analysis.py has the version with simulation results."""

    def __init__(self, values: Optional[Dict[str, float]] = None):
        self.values = values or {}

    def signal(self, kind: str, names: Tuple[str, ...]) -> Value:
        raise ExprError("%s(%s) needs a simulation result" % (kind, ",".join(names)))

    def variable(self, name: str) -> Value:
        if name in self.values:
            return self.values[name]
        if name.lower() == "pi":
            return math.pi
        raise ExprError("the name %r is not known" % name)


def evaluate(tree: Union[Node, str], env: Env) -> Value:
    """Calculate an expression."""
    if isinstance(tree, str):
        tree = parse(tree)
    op = tree[0]
    if op == "num":
        return tree[1]
    if op == "var":
        return env.variable(tree[1])
    if op == "sig":
        return env.signal(tree[1], tree[2])
    if op == "neg":
        return _map(lambda a: -a, evaluate(tree[1], env))
    if op == "call":
        low, high, function = FUNCTIONS[tree[1]]
        args = [evaluate(a, env) for a in tree[2]]
        if not low <= len(args) <= high:
            raise ExprError("%s() takes %s" % (tree[1], "%d argument%s" % (low, "" if low == 1 else "s") if low == high else "%d to %d arguments" % (low, high)))
        try:
            return function(*args)
        except ExprError:
            raise
        except (ValueError, ZeroDivisionError, OverflowError, IndexError, TypeError) as exc:
            raise ExprError("%s() has no result: %s" % (tree[1], exc)) from exc
    return _map2(_OPERATORS[op], evaluate(tree[1], env), evaluate(tree[2], env))


def number(text: Any, values: Optional[Dict[str, float]] = None) -> float:
    """Return a real number from a number, a text such as 4.7k, or an expression with variables: 2*K or, as in SPICE, {2*K}."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        try:
            value = float(text)
        except OverflowError:
            value = math.inf
        if not math.isfinite(value):
            raise ExprError("a number is too large")
        return value
    text = str(text).strip()
    if text.startswith("{") and text.endswith("}"):
        text = text[1:-1].strip()
    try:
        return parse_number(text)
    except ValueError:
        out = evaluate(str(text), Env(values))
        if isinstance(out, float) and math.isfinite(out):
            return out
        raise ExprError("%r is not a real number" % text) from None


def _divide(a: Any, b: Any) -> Any:
    if b == 0:
        return math.nan if a == 0 else math.copysign(math.inf, a.real if isinstance(a, complex) else a)
    return a / b


def _power(a: Any, b: Any) -> Any:
    try:
        out = a ** b
    except (ZeroDivisionError, OverflowError):
        return math.inf
    return math.nan if isinstance(out, complex) and not isinstance(a, complex) else out


_OPERATORS: Dict[str, Callable[[Any, Any], Any]] = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b, "/": _divide, "^": _power}


def _map(f: Callable[[Any], Any], a: Value) -> Value:
    return Wave(a.x, [f(v) for v in a.y], a.axis) if isinstance(a, Wave) else f(a)


def _map2(f: Callable[[Any, Any], Any], a: Value, b: Value) -> Value:
    if isinstance(a, Wave) and isinstance(b, Wave):
        other = b.y if b.x is a.x or len(b.x) == len(a.x) and list(b.x) == list(a.x) else [interpolate(b, x) for x in a.x]
        return Wave(a.x, [f(p, q) for p, q in zip(a.y, other)], a.axis)
    if isinstance(a, Wave):
        return Wave(a.x, [f(p, b) for p in a.y], a.axis)
    if isinstance(b, Wave):
        return Wave(b.x, [f(a, q) for q in b.y], b.axis)
    return f(a, b)


def _find(x: Sequence[float], at: float) -> int:
    """Return i with x[i] <= at < x[i+1]. The axis can go up or down."""
    low, high, up = 0, len(x) - 1, x[-1] >= x[0]
    while high - low > 1:
        mid = (low + high) // 2
        if (x[mid] <= at) == up:
            low = mid
        else:
            high = mid
    return low


def interpolate(w: Wave, at: float) -> Any:
    """Return the value at one position. Outside the axis the end value holds."""
    if len(w.x) == 1:
        return w.y[0]
    i = _find(w.x, at)
    x0, x1 = w.x[i], w.x[i + 1]
    if x1 == x0:
        return w.y[i + 1]
    if w.axis == "frequency" and min(x0, x1, at) > 0:
        k = math.log(at / x0) / math.log(x1 / x0)
    else:
        k = (at - x0) / (x1 - x0)
    k = min(max(k, 0.0), 1.0)
    y0, y1 = w.y[i], w.y[i + 1]
    if isinstance(y0, complex) or isinstance(y1, complex):
        m0, m1 = abs(y0), abs(y1)
        p0 = cmath.phase(y1) if m0 == 0 else cmath.phase(y0)
        p1 = p0 if m1 == 0 else cmath.phase(y1)
        dp = (p1 - p0 + math.pi) % (2 * math.pi) - math.pi
        return cmath.rect(m0 + (m1 - m0) * k, p0 + dp * k)
    return y0 + (y1 - y0) * k


# ---- functions of traces ---------------------------------------------------------------------------------------------------------

def _need_wave(a: Value, name: str) -> Wave:
    if not isinstance(a, Wave):
        raise ExprError("%s() needs a trace, and an analysis with more than one point" % name)
    if len(a) < 2:
        raise ExprError("%s() needs more than one point" % name)
    return a


def _real(a: Value, name: str) -> Wave:
    w = _need_wave(a, name)
    return Wave(w.x, [abs(v) for v in w.y], w.axis) if w.is_complex else w


def _sorted(w: Wave) -> Wave:
    """Return the trace with an axis that goes up. A DC sweep can go down."""
    if len(w.x) < 2 or w.x[-1] >= w.x[0]:
        return w
    pairs = sorted(zip(w.x, w.y), key=lambda p: p[0])
    return Wave([p[0] for p in pairs], [p[1] for p in pairs], w.axis)


def _window(w: Wave, low: Optional[Value], high: Optional[Value]) -> Wave:
    w = _sorted(w)
    if low is None and high is None:
        return w
    x_min, x_max = w.x[0], w.x[-1]
    slack = 1e-9 * (x_max - x_min)
    a = float(low) if low is not None else x_min  # type: ignore[arg-type]
    b = float(high) if high is not None else x_max  # type: ignore[arg-type]
    if a > b:
        a, b = b, a
    if a < x_min - slack or b > x_max + slack:
        raise ExprError("the window %s to %s is outside the data (%s to %s)" % (format_eng(a), format_eng(b), format_eng(x_min), format_eng(x_max)))
    inner = [(x, y) for x, y in zip(w.x, w.y) if a < x < b]
    points = [(a, interpolate(w, a))] + inner + [(b, interpolate(w, b))]
    return Wave([p[0] for p in points], [p[1] for p in points], w.axis)


def integral(x: Sequence[float], y: Sequence[float]) -> float:
    return sum((x[i + 1] - x[i]) * (y[i] + y[i + 1]) for i in range(len(x) - 1)) / 2


def _extreme(pick: Callable[..., Any], name: str) -> Callable[..., Value]:
    def f(a: Value, b: Optional[Value] = None, c: Optional[Value] = None) -> Value:
        if b is not None and c is None and (isinstance(b, Wave) or not isinstance(a, Wave)):
            return _map2(lambda p, q: pick(p, q), a, b)
        return float(pick(_window(_real(a, name), b, c).y))
    return f


def _average(a: Value, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    w = _window(_real(a, "avg"), low, high)
    return integral(w.x, w.y) / (w.x[-1] - w.x[0])


def _rms(a: Value, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    w = _window(_real(a, "rms"), low, high)
    return math.sqrt(sum((w.x[i + 1] - w.x[i]) * (w.y[i] ** 2 + w.y[i] * w.y[i + 1] + w.y[i + 1] ** 2) for i in range(len(w.x) - 1)) / 3 / (w.x[-1] - w.x[0]))


def _pp(a: Value, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    w = _window(_real(a, "pp"), low, high)
    return max(w.y) - min(w.y)


def crossings(w: Wave, level: float, direction: int = 0) -> List[float]:
    """Return the positions where the trace goes through a level. direction: 1 up, -1 down, 0 both."""
    out = []
    for i in range(len(w.y) - 1):
        a, b = w.y[i] - level, w.y[i + 1] - level
        if a == b or not (a < 0 <= b or a >= 0 > b) or direction and (b > a) != (direction > 0):
            continue
        out.append(_between(w, i, a / (a - b)))
    return out


def _between(w: Wave, i: int, k: float) -> float:
    """Return the position a part k of the way from point i to the next point."""
    a, b = w.x[i], w.x[i + 1]
    return a * (b / a) ** k if w.axis == "frequency" and min(a, b) > 0 else a + (b - a) * k


def _cross(direction: int) -> Callable[..., float]:
    def f(a: Value, level: Value, n: Value = 1.0) -> float:
        found = crossings(_real(a, "cross"), float(level), direction)  # type: ignore[arg-type]
        k = int(n)  # type: ignore[arg-type]
        if not found or not 1 <= abs(k) <= len(found):
            raise ExprError("the trace goes through the level %g only %d times" % (level, len(found)))
        return found[k - 1] if k > 0 else found[k]
    return f


def _check_change(w: Wave, tol: float = 1e-12) -> Tuple[float, float]:
    """Return (min, max), or refuse a flat or roundoff-only trace."""
    low, high = min(w.y), max(w.y)
    if high - low <= tol * max(abs(low), abs(high)):
        raise ExprError("the trace does not change")
    return low, high


def _edge(a: Value, name: str, up: bool, low: float = 0.1, high: float = 0.9) -> float:
    w = _real(a, name)
    lo, hi = _check_change(w)
    first, last = w.y[0], w.y[-1]
    if (last > first) != up or abs(last - first) < 0.5 * (hi - lo):
        first, last = (lo, hi) if up else (hi, lo)
    span = last - first
    if span == 0:
        raise ExprError("the trace does not change")
    ends = crossings(w, first + high * span, 1 if up else -1)
    if not ends:
        raise ExprError("the trace does not reach 90 %")
    all_starts = crossings(w, first + low * span, 1 if up else -1)
    prev = -math.inf
    for end in ends:
        starts = [x for x in all_starts if prev < x <= end]
        if starts:
            return end - starts[-1]
        prev = end
    raise ExprError("the trace has no 10 % point before the 90 % point")


def _settle(a: Value, band: Value = 0.02) -> float:
    w = _real(a, "settle")
    lo, hi = _check_change(w)
    last = w.y[-1]
    if abs(last - w.y[0]) < 0.5 * (hi - lo):
        raise ExprError("settle() needs a trace that ends at a new level")
    limit = abs(float(band) * (last - w.y[0])) or abs(float(band) * last)  # type: ignore[arg-type]
    for i in range(len(w.y) - 1, -1, -1):
        if abs(w.y[i] - last) > limit:
            return w.x[min(i + 1, len(w.x) - 1)] - w.x[0]
    return 0.0


def _overshoot(a: Value) -> float:
    w = _real(a, "overshoot")
    lo, hi = _check_change(w)
    span = w.y[-1] - w.y[0]
    if span == 0:
        raise ExprError("the trace ends at its start value")
    if abs(span) < 0.5 * (hi - lo):
        raise ExprError("overshoot() needs a trace that ends at a new level")
    peak = hi if span > 0 else lo
    return max(0.0, (peak - w.y[-1]) / span)


def _cycles(w: Wave, middle: Optional[float] = None) -> Tuple[List[float], List[float]]:
    """Return the places where a trace goes up and down through its middle. It counts only when the trace also leaves a band of 5 % around the middle."""
    low, high = _check_change(w, 1e-6)
    middle, band = (low + high) / 2 if middle is None else middle, 0.05 * (high - low)
    places: Dict[bool, List[float]] = {True: [], False: []}
    above: Optional[bool] = None
    at = 0.0
    for i in range(len(w.y) - 1):
        a, b = w.y[i] - middle, w.y[i + 1] - middle
        if (a < 0) != (b < 0):
            at = _between(w, i, a / (a - b))
        if abs(b) > band and (b > 0) != above:
            if above is not None or (a < 0) != (b < 0):
                places[b > 0].append(at)
            above = b > 0
    return places[True], places[False]


def _rings_around_its_end(w: Wave) -> bool:
    """Return True for a step that rings around its last value. A square wave that ends on its high level is none: it goes back by the whole step."""
    low, high, first, last = min(w.y), max(w.y), w.y[0], w.y[-1]
    step, edge = last - first, 0.1 * (high - low)
    if abs(step) < 0.5 * (high - low) or not low + edge < last < high - edge:
        return False
    there = next(i for i, v in enumerate(w.y) if (v - last) * step >= 0)
    return all(abs(w.y[i] - last) < 0.9 * abs(step) for i in range(there, len(w.y)))


def _period_of(a: Value, name: str, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    w = _window(_real(a, name), low, high)
    ups, _ = _cycles(w, w.y[-1] if _rings_around_its_end(w) else None)
    if len(ups) < 2:
        raise ExprError("the trace has less than two full periods")
    return (ups[-1] - ups[0]) / (len(ups) - 1)


def _period(a: Value, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    return _period_of(a, "period", low, high)


def _freq(a: Value, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    return 1 / _period_of(a, "freq", low, high)


def _duty(a: Value, low: Optional[Value] = None, high: Optional[Value] = None) -> float:
    ups, all_downs = _cycles(_window(_real(a, "duty"), low, high))
    if len(ups) < 2:
        raise ExprError("the trace has less than two full periods")
    downs = [x for x in all_downs if ups[0] < x < ups[-1]]
    return sum(d - u for u, d in zip(ups, downs)) / (ups[-1] - ups[0])


def _bandwidth(a: Value, drop: Value = 3.0103) -> float:
    w = _real(a, "bw")
    if any(v < 0 for v in w.y):
        raise ExprError("bw() needs a ratio, not dB: use bw(V(OUT)/V(IN)) without db()")
    peak = max(w.y)
    level = peak * 10 ** (-float(drop) / 20)  # type: ignore[arg-type]
    at = w.y.index(peak) if isinstance(w.y, list) else list(w.y).index(peak)
    high = [x for x in crossings(w, level, -1) if x >= w.x[at]]
    low = [x for x in crossings(w, level, 1) if x <= w.x[at]]
    if not high:
        if low:
            raise ExprError("the trace does not fall by %g dB above its peak in this frequency range (for a high-pass filter, widen the range or use cross())" % drop)
        raise ExprError("the trace does not fall by %g dB in this frequency range" % drop)
    f_low, f_high = low[-1] if low else 0.0, high[0]
    in_band = sum(1 for x in w.x if f_low <= x <= f_high)
    if in_band < 5:
        _note("bw(): only %d %s in the band. Use more points per decade." % (in_band, "point is" if in_band == 1 else "points are"))
    return f_high - f_low


def _unity(a: Value) -> float:
    w = _real(a, "unity")
    if any(v < 0 for v in w.y):
        raise ExprError("unity() needs a ratio, not dB: use unity(V(OUT)/V(IN)) without db()")
    found = crossings(w, 1.0, -1)
    if not found:
        raise ExprError("the gain does not fall below 1 in this frequency range")
    return found[0]


def unwrap_degrees(values: Sequence[Any]) -> List[float]:
    out: List[float] = []
    turn = 0.0
    for v in values:
        d = math.degrees(cmath.phase(v)) if isinstance(v, complex) else (0.0 if v >= 0 else 180.0)
        if out:
            while d + turn - out[-1] > 180:
                turn -= 360
            while d + turn - out[-1] < -180:
                turn += 360
        out.append(d + turn)
    return out


def _phase(a: Value) -> Value:
    return Wave(a.x, unwrap_degrees(a.y), a.axis) if isinstance(a, Wave) else math.degrees(cmath.phase(a))


def _phase_margin(a: Value) -> float:
    w = _need_wave(a, "pm")
    p = interpolate(Wave(w.x, unwrap_degrees(w.y), w.axis), _unity(a))
    return 180.0 - -p % 360.0  # 180 degrees + p, between -180 and 180


def _db(v: Any) -> float:
    m = abs(v)
    return 20 * math.log10(m) if m > 0 else -400.0


def _derivative(a: Value) -> Wave:
    w = _need_wave(a, "deriv")
    n, x, y = len(w.x), w.x, w.y
    out = []
    for i in range(n):
        p, q = max(i - 1, 0), min(i + 1, n - 1)
        out.append((y[q] - y[p]) / (x[q] - x[p]) if x[q] != x[p] else 0.0)
    return Wave(x, out, w.axis)


def _running_integral(a: Value) -> Wave:
    w = _need_wave(a, "integ")
    out = [0.0]
    for i in range(1, len(w.x)):
        out.append(out[-1] + (w.x[i] - w.x[i - 1]) * (w.y[i] + w.y[i - 1]) / 2)
    return Wave(w.x, out, w.axis)


def _harmonic(w: Wave, f: float) -> complex:
    """Return the Fourier term at f. Each segment of the trace is integrated exactly."""
    s = -2j * math.pi * f
    total = 0j
    for i in range(len(w.x) - 1):
        a, b = w.x[i], w.x[i + 1]
        if b == a:
            continue
        m = (w.y[i + 1] - w.y[i]) / (b - a)
        ea, eb = cmath.exp(s * a), cmath.exp(s * b)
        total += (w.y[i + 1] * eb - w.y[i] * ea) / s - m * (eb - ea) / (s * s)
    return 2 * total / (w.x[-1] - w.x[0])


def _thd(a: Value, f0: Optional[Value] = None, count: Value = 9.0) -> float:
    w = _real(a, "thd")
    f = float(f0) if f0 is not None else 1 / _period(a)  # type: ignore[arg-type]
    periods = math.floor((w.x[-1] - w.x[0]) * f + 1e-6)
    if periods < 1:
        raise ExprError("the trace is shorter than one period")
    part = _window(w, w.x[-1] - min(periods, max(1, periods // 2)) / f, w.x[-1])
    base = abs(_harmonic(part, f))
    if base == 0:
        raise ExprError("the trace has no signal at %g Hz" % f)
    return math.sqrt(sum(abs(_harmonic(part, k * f)) ** 2 for k in range(2, int(count) + 1))) / base  # type: ignore[arg-type]


def _at(a: Value, x: Value) -> Any:
    if not isinstance(a, Wave):
        return a
    t = float(x)  # type: ignore[arg-type]
    x_min, x_max = min(a.x[0], a.x[-1]), max(a.x[0], a.x[-1])
    slack = 1e-9 * (x_max - x_min)
    if t < x_min - slack or t > x_max + slack:
        raise ExprError("the position %s is outside the data (%s to %s)" % (format_eng(t), format_eng(x_min), format_eng(x_max)))
    return interpolate(a, t)


def _place(pick: Callable[..., float], name: str) -> Callable[[Value], float]:
    def f(a: Value) -> float:
        w = _real(a, name)
        best = pick(range(len(w.y)), key=lambda i: w.y[i])
        return w.x[int(best)]
    return f


def _each(f: Callable[[Any], Any]) -> Callable[[Value], Value]:
    return lambda a: _map(f, a)


def _guard(f: Callable[[float], float], bad: float = math.nan) -> Callable[[Value], Value]:
    def g(v: Any) -> float:
        try:
            return f(abs(v) if isinstance(v, complex) else v)
        except (ValueError, OverflowError):
            return bad
    return _each(g)


FUNCTIONS: Dict[str, Tuple[int, int, Callable[..., Value]]] = {
    # point by point
    "abs": (1, 1, _each(abs)), "mag": (1, 1, _each(abs)), "db": (1, 1, _each(_db)), "phase": (1, 1, _phase),
    "re": (1, 1, _each(lambda v: v.real)), "im": (1, 1, _each(lambda v: v.imag)),
    "sqrt": (1, 1, _guard(math.sqrt)), "exp": (1, 1, _guard(math.exp, math.inf)), "ln": (1, 1, _guard(math.log)), "log10": (1, 1, _guard(math.log10)),
    "sin": (1, 1, _guard(math.sin)), "cos": (1, 1, _guard(math.cos)), "tan": (1, 1, _guard(math.tan)), "atan": (1, 1, _guard(math.atan)), "tanh": (1, 1, _guard(math.tanh)),
    "deriv": (1, 1, _derivative), "integ": (1, 1, _running_integral),
    # one number
    "max": (1, 3, _extreme(max, "max")), "min": (1, 3, _extreme(min, "min")), "avg": (1, 3, _average), "rms": (1, 3, _rms), "pp": (1, 3, _pp),
    "first": (1, 1, lambda a: a.y[0] if isinstance(a, Wave) else a), "last": (1, 1, lambda a: a.y[-1] if isinstance(a, Wave) else a), "at": (2, 2, _at),
    "xmax": (1, 1, _place(max, "xmax")), "xmin": (1, 1, _place(min, "xmin")),
    "cross": (2, 3, _cross(0)), "up": (2, 3, _cross(1)), "down": (2, 3, _cross(-1)),
    "rise": (1, 1, lambda a: _edge(a, "rise", True)), "fall": (1, 1, lambda a: _edge(a, "fall", False)), "settle": (1, 2, _settle), "overshoot": (1, 1, _overshoot),
    "period": (1, 3, _period), "freq": (1, 3, _freq), "duty": (1, 3, _duty), "thd": (1, 3, _thd),
    "bw": (1, 2, _bandwidth), "unity": (1, 1, _unity), "pm": (1, 1, _phase_margin),
}


# ---- units -----------------------------------------------------------------------------------------------------------------------

_Dims = Tuple[float, float, float]  # powers of volt, ampere and second
_UNITS: Dict[_Dims, str] = {
    (1, 0, 0): "V", (0, 1, 0): "A", (1, 1, 0): "W", (1, -1, 0): "ohm", (-1, 1, 0): "S", (0, 0, 1): "s", (0, 0, -1): "Hz", (0, 1, 1): "C", (1, 1, 1): "J",
    (1, 0, 1): "Vs", (1, 0, -1): "V/s", (0, 1, -1): "A/s", (2, 0, 0): "V^2", (0, 2, 0): "A^2",
}
_TIMES = ("xmax", "xmin", "cross", "up", "down", "rise", "fall", "settle", "period")
_KEEP = ("abs", "mag", "re", "im", "max", "min", "avg", "rms", "pp", "first", "last", "at")


def _dims(tree: Node, ac: bool) -> Union[_Dims, str, None]:
    """Return the powers of V, A and s, a unit text such as dB, or None when the unit is not clear."""
    op = tree[0]
    if op == "num":
        return (0, 0, 0)
    if op == "var":
        low = tree[1].lower()
        return (0, 0, 1) if low == "time" else (0, 0, -1) if low in ("freq", "frequency") else (0, 0, 0)
    if op == "sig":
        return {"V": (1, 0, 0), "I": (0, 1, 0), "P": (1, 1, 0)}[tree[1]]  # type: ignore[return-value]
    if op == "neg":
        return _dims(tree[1], ac)
    if op == "call":
        name = tree[1]
        first = _dims(tree[2][0], ac) if tree[2] else None
        if name in _KEEP:
            return first
        if name in _TIMES:
            return (0, 0, -1) if ac else (0, 0, 1)
        if name in ("freq", "bw", "unity"):
            return (0, 0, -1)
        if name in ("db", "phase", "pm"):
            return "dB" if name == "db" else "deg"
        if name in ("deriv", "integ", "sqrt") and isinstance(first, tuple):
            if name == "sqrt":
                return (first[0] / 2, first[1] / 2, first[2] / 2)
            return (first[0], first[1], first[2] + (1 if name == "integ" else -1))
        return (0, 0, 0)
    a, b = _dims(tree[1], ac), _dims(tree[2], ac)
    if op in ("+", "-"):
        return b if a == (0, 0, 0) else a if b in ((0, 0, 0), a) else None
    if not isinstance(a, tuple) or not isinstance(b, tuple):
        return a if op in ("*", "/") and b == (0, 0, 0) else b if op == "*" and a == (0, 0, 0) else None
    if op == "^":
        power = tree[2][1] if tree[2][0] == "num" else None
        return None if power is None else (a[0] * power, a[1] * power, a[2] * power)
    k = 1 if op == "*" else -1
    return (a[0] + k * b[0], a[1] + k * b[1], a[2] + k * b[2])


def unit_of(text: str, ac: bool = False) -> str:
    """Return the unit of an expression, for example V or ohm. The text is empty for a plain number and for an unusual unit."""
    try:
        found = _dims(parse(text), ac)
    except ExprError:
        return ""
    return found if isinstance(found, str) else _UNITS.get(found, "") if found else ""
