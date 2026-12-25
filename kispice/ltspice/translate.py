"""Translate LTspice model text to text for ngspice 45 (ngbehavior=ltpsa).

Every line is parsed and written again from its parsed form. Text that no rule
knows never reaches the output, so .control blocks, shell commands and file
writes cannot pass.
"""
from __future__ import annotations

import math
import re
from contextvars import ContextVar
from typing import Callable, Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from ..safety import CODE_MODELS
from .library import LOGIC, Definition, normalize, optional_nodes, parse_fields, parse_model, parse_subckt, plain_call, split_logic, split_top

Node = Tuple
Maker = Callable[[str], str]


class Change(NamedTuple):
    """One difference between the LTspice text and the ngspice text."""

    where: str
    rule: str
    before: str
    after: str
    level: str


class Translation:
    """The result: deck lines, the changes and what has no translation."""

    def __init__(self) -> None:
        self.lines: List[str] = []
        self.changes: List[Change] = []
        self.unsupported: List[Change] = []
        self.digital = False


class Unsupported(Exception):
    """An LTspice construct without a translation."""


# ngspice joins digital nodes with analog nodes itself. An output is then 0 V or the value of this parameter, and an input switches at half of it.
# ngspice finds the parameter only in the circuit, or in a subcircuit that the circuit calls itself.
LOGIC_SUPPLY = "vcc"
_LOGIC_MODELS = {"UGATE", "UTGATE", "UEFF", "UGFF", "UDLY", "UIO", "DINPUT", "DOUTPUT"}
CONSTANTS = {"pi": math.pi, "boltz": 1.38065e-23, "planck": 6.6262e-34, "echarge": 1.602176e-19, "kelvin": -273.15}
_SUFFIX = {"meg": 1e6, "mil": 25.4e-6, "t": 1e12, "g": 1e9, "k": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
_NUMBER = re.compile(r"(\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)(meg|mil|[tgkmunpf])?(\d+)?[a-z_]*", re.I)
_TOKEN = re.compile(r"\s*(?:(\*\*|&&|\|\||==|!=|<>|>=|<=|[-+*/%^|&!~<>?:(),={}\[\]'\"])|([A-Za-z_][\w.:#$@]*))")
_COMPARE = {">", "<", ">=", "<=", "==", "!="}
_BOOL_OPS = _COMPARE | {"&", "|", "^"}
ZERO: Node = ("n", 0.0)
ONE: Node = ("n", 1.0)
GMIN: Node = ("n", 1e-12)
_RESERVED = set("""and or not div mod if else end while macro funct defined include for to downto is var sqr sqrt sin cos
exp ln log arctan abs pow pwr max min int log10 sinh cosh tanh ternary_fcn agauss gauss unif aunif limit ceil floor asin
acos atan asinh acosh atanh tan sgn nint v i time temper hertz pi e c kelvin echarge boltz planck temp ddt pwl u stp uramp
true false no yes vec const tc""".split())
# ngspice looks for these words in the whole text of a line. It replaces a diode by its own ideal diode of 1 ohm when the model has one of the first nine,
# also as a parameter in an expression, and it stops at the next two. It puts functions of the temperature in the place of temp and vt. On the line of a transistor
# it takes the last three for a flag.
_TRAPS = frozenset("ron roff rrev vfwd vrev revepsilon epsilon revilimit ilimit temper value temp vt off thermal tnodeout".split())
_OWN_TEMP = "p_temp"  # a parameter temp of a subcircuit: for LTspice it is not the temperature
_LEVELS = re.compile(r"(?i)(?<![\w.])(ac|dc)\s*=\s*(\{[^{}]*\}|'[^']*'|[^\s,={}()']+)(?:\s*,\s*(\{[^{}]*\}|'[^']*'|[^\s,={}()']+))?")


def number(text: str) -> Optional[float]:
    """Read a number with an LTspice suffix. Return None when it is not one."""
    text = text.strip()
    sign = 1.0
    if text[:1] in ("+", "-"):
        sign = -1.0 if text[0] == "-" else 1.0
        text = text[1:]
    match = _NUMBER.fullmatch(text)
    return sign * _scaled(match) if match else None


def _scaled(match) -> float:
    suffix = (match.group(2) or "").lower()
    digits = match.group(1)
    if match.group(3) and suffix:
        digits = digits + ("" if "." in digits else ".") + match.group(3)
    return float(digits) * _SUFFIX.get(suffix, 1.0)


def fmt(value: float) -> str:
    """Shortest text of a number that ngspice reads back exactly."""
    if value != value or value in (math.inf, -math.inf):
        raise Unsupported("a constant expression is not finite")
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


class Parser:
    """Parse an LTspice expression with LTspice operator precedence."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def peek(self) -> str:
        match = _TOKEN.match(self.text, self.pos)
        return match.group(1) or "" if match else ""

    def take(self, *ops: str) -> str:
        match = _TOKEN.match(self.text, self.pos)
        if match and match.group(1) in ops:
            self.pos = match.end()
            return match.group(1)
        return ""

    def expect(self, op: str) -> None:
        if not self.take(op):
            raise Unsupported("expression: expected %s in %s" % (op, self.text[:80]))

    def parse(self) -> Node:
        node = self.ternary()
        if self.text[self.pos:].strip():
            raise Unsupported("expression: cannot read %s" % self.text[self.pos:][:60])
        return node

    def ternary(self) -> Node:
        node = self.logic()
        if self.take("?"):
            yes = self.ternary()
            self.expect(":")
            return iif(node, yes, self.ternary())
        return node

    def logic(self) -> Node:
        node = self.compare()
        while True:
            op = self.take("&&", "||", "&", "|", "^")
            if not op:
                return node
            node = op2(op[0], node, self.compare())

    def compare(self) -> Node:
        node = self.sum()
        while True:
            op = self.take(">=", "<=", "==", "!=", "<>", ">", "<", "=")
            if not op:
                return node
            node = op2({"<>": "!=", "=": "=="}.get(op, op), node, self.sum())

    def sum(self) -> Node:
        node = self.product()
        while True:
            op = self.take("+", "-")
            if not op:
                return node
            node = op2(op, node, self.product())

    def product(self) -> Node:
        node = self.power()
        while True:
            op = self.take("*", "/", "%")
            if not op:
                return node
            node = op2(op, node, self.power())

    def power(self) -> Node:
        node = self.unary()
        if self.take("**"):
            return op2("**", node, self.power())
        return node

    def unary(self) -> Node:
        op = self.take("-", "+", "!", "~")
        if op == "-":
            return neg(self.unary())
        if op in ("!", "~"):
            return iif(self.unary(), ZERO, ONE)
        return self.unary() if op else self.atom()

    def atom(self) -> Node:
        for left, right in (("(", ")"), ("{", "}"), ("[", "]"), ("'", "'"), ('"', '"')):
            if self.take(left):
                node = self.ternary()
                self.expect(right)
                return node
        while self.pos < len(self.text) and self.text[self.pos].isspace():
            self.pos += 1
        match = _NUMBER.match(self.text, self.pos)
        if match:
            self.pos = match.end()
            return ("n", _scaled(match))
        match = _TOKEN.match(self.text, self.pos)
        if not match or not match.group(2):
            raise Unsupported("expression: cannot read %s" % (self.text[self.pos:][:60] or "the end"))
        self.pos = match.end()
        name = match.group(2).lower()
        rest = self.text[self.pos:]
        end = "}" if rest.startswith("{") else ")"  # IsSpice also writes limit{a,b,c}
        if end == ")" and not rest.lstrip().startswith("("):
            return ("id", name)
        # The name of a part can hold + and /. For ib(a+b) and others, only a + at the end is sure to belong to a name.
        part = r"\s*\(\s*%s\s*\)" % (r"[^\s(),]+" if name == "i" else r"[^\s(),*/+]+\+*")
        if name == "v" or re.fullmatch(r"i[a-z]{0,2}", name) and name not in ("if", "int", "inv", "idt") and re.match(part, rest):
            self.pos += len(rest) - len(rest.lstrip()) + 1
            return self.probe(name)
        self.pos += len(rest) - len(rest.lstrip()) + 1
        args = []
        while not self.take(end):
            args.append(self.ternary())
            if not self.take(",") and (name != "table" or self.peek() == end):  # LTspice also takes a space in a table
                self.expect(end)
                break
        return call(name, args)

    def probe(self, name: str) -> Node:
        end = self.text.find(")", self.pos)
        if end < 0:
            raise Unsupported("expression: missing )")
        inner = [w for w in re.split(r"[,\s]+", self.text[self.pos:end].strip()) if w]
        self.pos = end + 1
        if name == "v" and inner:
            return ("v", node_name(inner[0]), node_name(inner[1]) if len(inner) > 1 else "0")
        if not inner:
            raise Unsupported("expression: empty probe")
        return ("i", name, inner[0].lower())


def parse_expr(text: str) -> Node:
    """Parse expression text."""
    return Parser(text).parse()


def _power(a: float, b: float) -> float:
    if a < 0 and b != int(b):
        return 0.0
    return a ** b


def _remainder(a: str, b: str) -> str:
    return "(%s-%s*sgn(%s/%s)*floor(abs(%s/%s)))" % (a, b, a, b, a, b)


def _sgn(x: float) -> float:
    return (x > 0) - (x < 0)


_EXP_END = 230.1249  # above this argument exp() of LTspice is a straight line


def _exp(x: float) -> float:
    return math.exp(min(x, _EXP_END)) * (1 + max(x - _EXP_END, 0))


_FOLD1: Dict[str, Callable[[float], float]] = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": lambda x: math.asin(x) if abs(x) < 1 else 0.0,
    "acos": lambda x: math.acos(x) if abs(x) < 1 else 0.0, "atan": math.atan, "sinh": math.sinh, "cosh": math.cosh,
    "tanh": math.tanh, "asinh": math.asinh, "acosh": lambda x: math.acosh(max(1, x)), "atanh": math.atanh, "exp": _exp,
    "ln": lambda x: math.log(abs(x) or 1e-100), "log10": lambda x: math.log10(abs(x) or 1e-100),
    "sqrt": lambda x: math.sqrt(max(x, 0)), "abs": abs, "int": lambda x: float(int(x)), "floor": math.floor,
    "ceil": math.ceil, "sgn": _sgn,
}


def neg(a: Node) -> Node:
    return ("n", -a[1]) if a[0] == "n" else a[1] if a[0] == "neg" else ("neg", a)


def op2(op: str, a: Node, b: Node) -> Node:
    """Build a binary operation and fold constants."""
    if a[0] == "n" and b[0] == "n":
        value = _fold2(op, a[1], b[1])
        if value is not None:
            return ("n", value)
    if op == "*":
        if a == ONE:
            return b
        if b == ONE:
            return a
        if a == ZERO or b == ZERO:
            return ZERO
    elif op == "+":
        if a == ZERO:
            return b
        if b == ZERO:
            return a
    elif op == "-":
        if b == ZERO:
            return a
        if a == ZERO:
            return neg(b)
    elif op == "/" and b == ONE:
        return a
    return ("op", op, a, b)


def _fold2(op: str, a: float, b: float) -> Optional[float]:
    try:
        if op in ("&", "|", "^"):
            p, q = a > 0.5, b > 0.5
            return float(p and q if op == "&" else p or q if op == "|" else p != q)
        if op in _COMPARE:
            return float({">": a > b, "<": a < b, ">=": a >= b, "<=": a <= b, "==": a == b, "!=": a != b}[op])
        value = {"+": lambda: a + b, "-": lambda: a - b, "*": lambda: a * b, "/": lambda: a / b,
                 "%": lambda: math.fmod(a, b), "**": lambda: _power(a, b)}[op]()
    except (ZeroDivisionError, OverflowError, ValueError):
        return None
    return value if math.isfinite(value) else None


def add(*items: Node) -> Node:
    out = items[0]
    for item in items[1:]:
        out = op2("+", out, item)
    return out


def sub(a: Node, b: Node) -> Node:
    return op2("-", a, b)


def mul(*items: Node) -> Node:
    out = items[0]
    for item in items[1:]:
        out = op2("*", out, item)
    return out


def div(a: Node, b: Node) -> Node:
    return op2("/", a, b)


def num(value: float) -> Node:
    return ("n", float(value))


def is_bool(node: Node) -> bool:
    return node[0] == "op" and node[1] in _BOOL_OPS or node[0] == "?" and node[2] in (ZERO, ONE) and node[3] in (ZERO, ONE)


def iif(cond: Node, yes: Node, no: Node) -> Node:
    if cond[0] == "n":
        return yes if cond[1] > 0.5 else no
    return ("?", cond if is_bool(cond) else op2(">", cond, num(0.5)), yes, no)


def fmin(a: Node, b: Node) -> Node:
    return num(min(a[1], b[1])) if a[0] == b[0] == "n" else ("f", "min", (a, b))


def fmax(a: Node, b: Node) -> Node:
    return num(max(a[1], b[1])) if a[0] == b[0] == "n" else ("f", "max", (a, b))


def fn(name: str, a: Node) -> Node:
    if a[0] == "n" and name in _FOLD1:
        try:
            value = float(_FOLD1[name](a[1]))
            if math.isfinite(value):
                return ("n", value)
        except (ValueError, OverflowError):
            pass
    return ("f", name, (a,))


def clamp(x: Node, low: Node, high: Node) -> Node:
    return fmin(fmax(x, low), high)


_ALIAS = {"arctan": "atan", "arcsin": "asin", "arccos": "acos", "log": "ln", "fabs": "abs", "ceiling": "ceil", "m": "abs"}


def call(name: str, args: List[Node]) -> Node:
    """Build a function call. LTspice functions become plain arithmetic."""
    name = _ALIAS.get(name, name)
    count = len(args)
    if name == "int" and count == 1 and args[0][0] != "n":  # the int() of ngspice 39 calls a function that ngspice 39 does not have
        return mul(fn("sgn", args[0]), fn("floor", fn("abs", args[0])))
    if name in _FOLD1 and count == 1:
        return fn(name, args[0])
    if count == 0:
        if name == "smallsig":
            return ZERO
        if name in ("rand", "random", "white", "flat", "gauss"):
            return ("f", name, ())
        return ("f", name, ())
    a = args[0]
    if count == 1:
        if name == "buf":
            return iif(a, ONE, ZERO)
        if name == "inv":
            return iif(a, ZERO, ONE)
        if name in ("u", "stp"):
            return iif(op2(">", a, ZERO), ONE, ZERO)
        if name == "uramp":
            return fmax(a, ZERO)
        if name == "square":
            return mul(a, a)
        if name == "round":
            return mul(fn("sgn", a), fn("floor", add(fn("abs", a), num(0.5))))
        if name == "cbrt":
            return mul(fn("sgn", a), op2("**", fn("abs", a), num(1 / 3)))
        if name == "db":
            return mul(num(20), fn("log10", fn("abs", a)))
        if name == "smallsig":
            return ZERO
        if name in ("min", "max"):
            return a
    if name in ("min", "max") and count >= 2:
        for b in args[1:]:
            a = fmin(a, b) if name == "min" else fmax(a, b)
        return a
    if count == 2:
        b = args[1]
        if name == "pow":
            return op2("**", a, b)
        if name == "pwr":
            return op2("**", fn("abs", a), b)
        if name == "pwrs":
            return mul(fn("sgn", a), op2("**", fn("abs", a), b))
        if name == "hypot":
            return fn("sqrt", add(mul(a, a), mul(b, b)))
        if name == "atan2":
            return mul(num(2), fn("atan", div(a, add(fn("sqrt", add(mul(a, a), mul(b, b), num(1e-300))), b, num(1e-150)))))
        if name in ("fmod", "mod"):
            return op2("%", a, b)
        if name == "xor":
            return op2("^", a, b)
        if name == "mc":
            return a
    if name in ("if", "ternary_fcn") and count == 3:
        return iif(a, args[1], args[2])
    if name == "limit" and count == 3:
        b, c = args[1], args[2]
        if b[0] == c[0] == "n":
            return clamp(a, num(min(b[1], c[1])), num(max(b[1], c[1])))
        return clamp(a, fmin(b, c), fmax(b, c))
    if name in ("uplim", "dnlim") and count == 3:
        return _soft_limit(name, a, args[1], args[2])
    if name in ("table", "tbl") and count >= 3 and count % 2 == 1:
        return table(a, list(zip(args[1::2], args[2::2])))
    return ("f", name, tuple(args))


def _soft_limit(name: str, x: Node, y: Node, z: Node) -> Node:
    if z[0] == "n" and z[1] <= 0:
        return fmin(x, y) if name == "uplim" else fmax(x, y)
    z = z if z[0] == "n" else fmax(z, num(1e-12))
    if name == "uplim":
        over = sub(x, sub(y, z))
        return add(sub(y, mul(z, fn("exp", neg(div(fmax(over, ZERO), z))))), fmin(over, ZERO))
    over = sub(add(y, z), x)
    return sub(add(y, mul(z, fn("exp", neg(div(fmax(over, ZERO), z))))), fmin(over, ZERO))


def table(x: Node, points: List[Tuple[Node, Node]]) -> Node:
    """Interpolate linearly between points and hold the end values."""
    if all(p[0][0] == "n" for p in points):
        points = sorted(points, key=lambda p: p[0][1])
        span = max(abs(points[-1][0][1] - points[0][0][1]), 1e-9)
        fixed: List[Tuple[Node, Node]] = []
        for px, py in points:
            if fixed and px[1] <= fixed[-1][0][1]:
                if py == fixed[-1][1]:
                    continue
                px = num(fixed[-1][0][1] + span * 1e-9)
            fixed.append((px, py))
        points = fixed
        if x[0] == "n" and all(p[1][0] == "n" for p in points):
            return num(_interpolate(x[1], [(p[0][1], p[1][1]) for p in points]))
    if len(points) == 1:
        return points[0][1]
    return ("table", x, tuple(points))


def _interpolate(x: float, points: List[Tuple[float, float]]) -> float:
    if x <= points[0][0]:
        return points[0][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def children(node: Node) -> List[Node]:
    kind = node[0]
    if kind == "op":
        return [node[2], node[3]]
    if kind == "neg":
        return [node[1]]
    if kind == "?":
        return [node[1], node[2], node[3]]
    if kind == "f":
        return list(node[2])
    if kind == "table":
        return [node[1]] + [n for p in node[2] for n in p]
    return []


def rebuild(node: Node, change: Callable[[Node], Optional[Node]]) -> Node:
    """Copy a tree, replacing the nodes for which change returns a tree."""
    new = change(node)
    if new is not None:
        return new
    kind = node[0]
    if kind == "op":
        return op2(node[1], rebuild(node[2], change), rebuild(node[3], change))
    if kind == "neg":
        return neg(rebuild(node[1], change))
    if kind == "?":
        return iif(*[rebuild(n, change) for n in node[1:]])
    if kind == "f":
        args = [rebuild(n, change) for n in node[2]]
        if node[1] in ("min", "max"):
            return (fmin if node[1] == "min" else fmax)(*args)
        return call(node[1], args)
    if kind == "table":
        return table(rebuild(node[1], change), [(rebuild(a, change), rebuild(b, change)) for a, b in node[2]])
    return node


def walk(node: Node) -> Iterable[Node]:
    todo = [node]
    while todo:
        item = todo.pop()
        yield item
        todo.extend(children(item))


_DYNAMIC = {"idt", "sdt", "idtmod", "ddt", "delay", "absdelay", "white", "rand", "random"}


def is_dynamic(node: Node) -> bool:
    """True when the value depends on the circuit or on time."""
    return any(n[0] in ("v", "i") or n == ("id", "time") or n[0] == "f" and n[1] in _DYNAMIC for n in walk(node))


def off(words: Sequence[str]) -> str:
    """Return the flag of a device that starts switched off when the simulator looks for the operating point."""
    return " off" if any(w.lower() == "off" for w in words) else ""


def _plain(name: str) -> str:
    """Replace characters that ngspice reads as syntax by their code, so that two names stay different."""
    name = re.sub(r"[^\w.+\-]", lambda m: "_x%02x" % ord(m.group()), name.strip().lower(), flags=re.ASCII)
    return name + "_" if name in _TRAPS else name


# The names 0 and gnd that are pins of the subcircuit. There they are nodes like all others, and the other name is still the ground.
_ground_pins: ContextVar[FrozenSet[str]] = ContextVar("ground_pins", default=frozenset())


def node_name(name: str) -> str:
    """Return a node name that ngspice reads as one word."""
    name = _plain(name)
    if name in ("0", "gnd"):
        return "pin_" + name if name in _ground_pins.get() else "0"
    return name


def safe_name(name: str) -> str:
    """Return an element, model or subcircuit name without special characters.

    ngspice cuts the name of a subcircuit with parameters at a dot.
    """
    return _plain(name).replace(".", "_x2e")


def param_name(name: str) -> str:
    """Return a parameter name that is not an ngspice function or keyword."""
    name = re.sub(r"\W", "_", name.lower(), flags=re.ASCII)
    return "p_" + name if name in _RESERVED or name in _TRAPS else name


class Scope:
    """Parameters, functions and models that are visible in one subcircuit."""

    def __init__(self, parent: Optional["Scope"] = None) -> None:
        self.parent = parent
        self.params: Set[str] = set(parent.params) if parent else set()
        self.const: Dict[str, Node] = dict(parent.const) if parent else {}
        self.funcs: Dict[str, Tuple[List[str], str]] = dict(parent.funcs) if parent else {}
        self.models: Dict[str, "Model"] = dict(parent.models) if parent else {}
        self.names: Dict[Tuple[str, str], str] = dict(parent.names) if parent else {}
        self.default: Dict[str, Node] = dict(parent.default) if parent else {}
        self.texts: Dict[str, str] = dict(parent.texts) if parent else {}
        self.optional: Dict[str, Tuple[int, List[str]]] = parent.optional if parent else {}  # the number of pins and the usual supply of each optional node
        self.local: Set[str] = set()

    def model_name(self, letter: str, name: str) -> str:
        """Return the name in models. LTspice has a list of names for each type of device, so a transistor and a MOSFET can both use a model N."""
        return self.names.get((letter, name.lower()), name)

    def resolve(self, node: Node, bound: Optional[Dict[str, Node]] = None, depth: int = 0) -> Node:
        """Insert .func bodies and LTspice constants."""
        if depth > 40:
            raise Unsupported(".func calls itself")
        if bound is None and not any(n[0] in ("id", "f") for n in walk(node)):
            return node

        def change(item: Node) -> Optional[Node]:
            if item[0] == "id":
                name = item[1]
                if bound is not None and name in bound:
                    return bound[name]
                if name == "temp" and _OWN_TEMP in self.params:
                    name, item = _OWN_TEMP, ("id", _OWN_TEMP)
                if name in self.const and name not in self.local:
                    return self.const[name]
                if name in self.params or name in ("time", "temp", "temper", "x", "s"):
                    return item
                return num(CONSTANTS[name]) if name in CONSTANTS else item
            if item[0] == "f" and item[1] in self.funcs:
                names, body = self.funcs[item[1]]
                if len(names) != len(item[2]):
                    raise Unsupported("function %s: wrong number of arguments" % item[1])
                args = {n: self.resolve(a, bound, depth + 1) for n, a in zip(names, item[2])}
                return self.resolve(parse_expr(body), args, depth + 1)
            return None

        return rebuild(node, change)

    def check(self, node: Node) -> None:
        """Refuse a tree with a name that has no value."""
        for item in walk(node):
            if item[0] == "id" and item[1] not in self.params and item[1] not in ("time", "temp", "temper", "x", "s"):
                raise Unsupported("missing parameter %s" % item[1])

    def value(self, node: Node) -> Optional[float]:
        """Return the number when it does not depend on a call parameter."""
        def change(item: Node) -> Optional[Node]:
            return self.const.get(item[1]) if item[0] == "id" else None

        result = rebuild(node, change)
        return result[1] if result[0] == "n" else None


class Model:
    """A parsed .model line."""

    def __init__(self, name: str, mtype: str, params: Dict[str, str], flags: List[str]) -> None:
        self.name = name
        self.mtype = mtype
        self.params = params
        self.flags = flags


def write_param(node: Node) -> str:
    """Write a tree for a .param line or a brace expression."""
    kind = node[0]
    if kind == "n":
        return fmt(node[1]) if node[1] >= 0 else "(%s)" % fmt(node[1])
    if kind == "id":
        if node[1] in ("temp", "temper"):
            return "27"
        return param_name(node[1])
    if kind == "neg":
        return "(0-%s)" % write_param(node[1])
    if kind == "op":
        op, a, b = node[1], write_param(node[2]), write_param(node[3])
        if op == "**":
            return "pow(%s,%s)" % (a, b)
        if op == "%":
            return _remainder(a, b)
        if op in ("&", "|", "^"):
            a, b = write_cond(node[2], write_param), write_cond(node[3], write_param)
            return "((%s%s%s)?1:0)" % (a, {"&": "&&", "|": "||", "^": "!="}[op], b)
        return "(%s%s%s)" % (a, op, b)
    if kind == "?":
        return "((%s)?(%s):(%s))" % (write_cond(node[1], write_param), write_param(node[2]), write_param(node[3]))
    if kind == "table":
        return write_param(_table_tree(node))
    if kind == "f":
        name, args = node[1], [write_param(a) for a in node[2]]
        if name == "sqrt":
            return "sqrt(max(%s,0))" % args[0]
        if name in _FOLD1 or name in ("min", "max"):
            return "%s(%s)" % (name, ",".join(args))
        raise Unsupported("function %s in a parameter" % name)
    raise Unsupported("a parameter depends on a node voltage or a current")


def _table_tree(node: Node) -> Node:
    x, points = node[1], node[2]
    out = points[-1][1]
    for (x0, y0), (x1, y1) in reversed(list(zip(points, points[1:]))):
        out = iif(op2("<", x, x1), add(y0, div(mul(sub(y1, y0), sub(x, x0)), sub(x1, x0))), out)
    return iif(op2("<", x, points[0][0]), points[0][1], out)


def write_cond(node: Node, write: Maker) -> str:
    """Write a tree as a condition. LTspice calls a value above 0.5 true."""
    text = write(node)
    return text if is_bool(node) else "(%s>0.5)" % text


def brace(node: Node) -> str:
    """Write a value: a number, or an expression in braces."""
    return fmt(node[1]) if node[0] == "n" else "{%s}" % write_param(node)



def _quadratic_knee(x: Node, g: Node, eps: Node, limit: Optional[Node], low: Node = ZERO) -> Node:
    """Current of one ideal-diode branch for the voltage x past its knee.

    Without epsilon: g*x, or limit*tanh(g*x/limit). With epsilon the current
    starts as a parabola and joins the straight line or the tanh smoothly.
    The slope of the parabola starts at low, the conductance before the knee.
    LTspice takes a negative epsilon as 0.
    """
    on = fmax(x, ZERO)
    if eps[0] == "n" and eps[1] <= 0:
        return mul(g, on) if limit is None else mul(limit, fn("tanh", div(mul(g, on), limit)))
    if eps[0] != "n":
        eps = fmax(eps, num(1e-12))
    slope = g  # at the end of the parabola
    past = mul(g, sub(x, eps))
    knee = div(mul(add(g, low), eps), num(2))
    if limit is None:
        line = add(knee, past)
    else:
        root = fn("sqrt", add(mul(limit, limit), mul(num(2), g, eps, knee)))
        part = div(mul(num(2), knee), add(limit, root))
        slope = mul(g, sub(ONE, mul(part, part)))
        shift = mul(num(0.5), fn("ln", div(add(ONE, part), sub(ONE, part))))
        line = mul(limit, fn("tanh", add(shift, div(past, limit))))
    return iif(op2("<", x, eps), add(mul(low, on), div(mul(sub(slope, low), on, on), mul(num(2), eps))), line)


_IDEAL = {"ron", "roff", "vfwd", "vrev", "rrev", "ilimit", "revilimit", "epsilon", "revepsilon"}
NOTES = {"mfg", "manufacturer", "type", "vds", "vceo", "icrating", "iave", "irms", "vpk", "qg", "date", "part", "diss",
          "vgs", "vces", "package", "lot", "source", "note"}
_COMMANDS = set("""alias alter altermod cd circbyline codemodel codemodels destroy echo edit exec fopen fread fclose hardcopy history load
option osdi pre_osdi print quit rusage run save set setcs shell snload snsave source strcmp system unset use version while wrdata wrnodev
wrs2p write xgraph""".split())
_SQUARE = set("""vto kp lambda rd rs rg rds cgs cgdmin cgdmax a cjo vj m is n bv ibv nbv rb tt eg xti fc tnom
mtriode subthres ksubthres nchan pchan t_abs""".split())
# Each model type with the first letter of its devices.
_MODEL_TYPES = {"D": "d", "NPN": "q", "PNP": "q", "LPNP": "q", "NMOS": "m", "PMOS": "m", "VDMOS": "m", "NJF": "j", "PJF": "j", "NMF": "z", "PMF": "z",
                "SW": "s", "VSWITCH": "s", "CSW": "w", "ISWITCH": "w", "RES": "r", "R": "r", "CAP": "c", "C": "c", "IND": "l", "L": "l", "LTRA": "o",
                "URC": "u"}
WAVES = {"pulse": "PULSE", "sine": "SIN", "sin": "SIN", "exp": "EXP", "sffm": "SFFM", "pwl": "PWL", "am": "AM"}
ANALYSES = {".tran", ".ac", ".dc", ".op", ".noise", ".tf", ".four", ".step", ".temp", ".meas", ".measure", ".save", ".probe",
            ".print", ".plot", ".backanno", ".end", ".options", ".option", ".wave", ".net", ".sens", ".pz", ".disto", ".title",
            ".lib", ".include", ".inc", ".text", ".width", ".savestate", ".savebias", ".loadbias", ".loadstate", ".ferret"}  # they define no circuit
_GATES = {"buf", "inv", "and", "or", "xor"}
_LINE = ".model %s ltra(g=0 %s lininterp rel=0.5)"  # with rel below 1 ngspice puts a time step where a corner of the signal comes out
_LAW_KS = [(2e-5, 0.02722), (2e-4, 0.02722), (2e-3, 0.05969), (2e-2, 0.17115), (0.2, 0.4549)]


class SourceText(NamedTuple):
    """The parts of a V or I source: the DC value or "", the AC values or None, and the waveform with its arguments."""

    level: str
    small: Optional[List[str]]
    shape: str
    args: List[str]


def source_fields(text: str) -> Tuple[List[str], Dict[str, str]]:
    """Split a source line. DC=5 and AC=2,90 become DC 5 and AC 2 90, because a value without a name can follow them."""
    words, pairs = parse_fields(_LEVELS.sub(lambda m: " ".join(p for p in m.groups() if p), text))
    return words, {k.lower(): v for k, v in pairs}


def read_source(words: Sequence[str], keys: Dict[str, str]) -> SourceText:
    """Read the words after the nodes of a V or I source. The parts can stand in any order."""
    level, shape = keys.get("dc") or "", ""
    small: Optional[List[str]] = None
    args: List[str] = []
    items: List[str] = []
    for word in words:
        match = re.match(r"(?i)([a-z]+)\((.*)\)$", word, re.S)
        items.extend([match.group(1), "(" + match.group(2) + ")"] if match and match.group(1).lower() in WAVES else [word])
    index = 0
    while index < len(items):
        low = items[index].lower()
        if low in WAVES:
            end = next((k for k in range(index, len(items)) if items[k].lower() in ("ac", "dc")), len(items))
            body, index = " ".join(items[index + 1:end]).strip(), end
            match = re.match(r"\((.*?)\)$", body, re.S)
            body = match.group(1) if match else body
            if "=" in body or re.search(r"(?i)\b(repeat|file|trigger)\b", body):
                raise Unsupported("waveform option")
            shape, args = low, split_top(body, " ,\t")
            if low == "pwl":
                for i in range(2, len(args), 2):
                    if args[i][0] == "+":  # a time after the one before it
                        args[i] = "{(%s)+(%s)}" % (args[i - 2].strip("{}"), args[i][1:].strip("{}"))
        elif low == "ac":
            index, small = index + 1, []
            for item in items[index:index + 2]:
                if number(item) is None and item[0] not in "{'":
                    break
                small.append(item)
                index += 1
        else:
            index += low == "dc" and index + 1 < len(items)
            if level:
                raise Unsupported("second value of a source")
            level = items[index]
            index += 1
    if keys.get("ac"):
        small = split_top(keys["ac"], " ,")[:2]
    return SourceText(level, small, shape, args)


def first_level(shape: str, args: Sequence[Node], value: Callable[[Node], Optional[float]]) -> Node:
    """Return the value of a waveform at time 0. LTspice takes it as the DC value too."""
    if not args:
        return ZERO
    if shape != "SIN" or len(args) < 4:
        return args[1 if shape == "PWL" else 0]
    wait, damping, phase = (list(args[3:6]) + [ZERO, ZERO])[:3]
    known = value(wait)
    early = ZERO if known is not None and known >= 0 else fmin(wait, ZERO)
    angle = mul(num(math.pi / 180), phase)
    if early == ZERO:
        return args[0] if value(phase) == 0 else add(args[0], mul(args[1], fn("sin", angle)))
    return add(args[0], mul(args[1], fn("exp", mul(early, damping)), fn("sin", sub(angle, mul(num(2 * math.pi), args[2], early)))))


def rest_of_wave(shape: str, args: Sequence[Node], start: Node) -> Optional[Node]:
    """Return what comes on top of the first level of a waveform that ngspice does not have: its sine does not stop, and its SFFM has other numbers."""
    now, turn = ("id", "time"), num(2 * math.pi)
    if shape == "SFFM":
        offset, size, carrier, index, signal = (list(args) + [ZERO] * 5)[:5]
        total = add(offset, mul(size, fn("sin", add(mul(turn, carrier, now), mul(index, fn("sin", mul(turn, signal, now)))))))
    elif shape == "SIN" and len(args) > 6:
        offset, size, rate, wait, damping, phase, cycles = args[:7]
        t, angle = sub(now, wait), mul(num(math.pi / 180), phase)
        swing = mul(size, fn("exp", neg(mul(t, damping))), fn("sin", add(mul(turn, rate, t), angle)))
        on = op2("&", op2(">", t, ZERO), op2("<", t, iif(op2(">", cycles, ZERO), div(cycles, rate), num(1e30))))  # a parameter can give no end
        total = add(offset, iif(on, swing, mul(size, fn("sin", angle))))
    else:
        return None
    return iif(op2(">", now, ZERO), sub(total, start), ZERO)


def pulse_times(rise: float, fall: float = 0.0, on: Optional[float] = None, period: float = 0.0) -> Tuple[float, float, Optional[float]]:
    """Return the rise, fall and on time with which PULSE() of ngspice gives the waveform of LTspice. No on time: the source stays on.

    For a rise or fall time of 0 LTspice takes a tenth of the on time or of the off time, the shorter one, and 10 ns without them. ngspice takes its
    time step. For an on time of 0 LTspice gives a short pulse, and ngspice stays on.
    """
    spans = [s for s in (on or 0.0, period - (on or 0.0)) if s > 0]
    edge = min(spans) / 10 if spans else 1e-8
    rise, fall = rise or edge, fall or edge
    return rise, fall, on if on is None or on > 0 else min(rise, fall) / 1000


def _polynomials(node: Node) -> Tuple[List[Node], List[Node], Node]:
    """Return numerator, denominator (constant term first) and delay of a function of s."""
    if not any(n == ("id", "s") for n in walk(node)):
        return [node], [ONE], ZERO
    kind = node[0]
    if kind == "id":
        return [ZERO, ONE], [ONE], ZERO
    if kind == "neg":
        top, low, wait = _polynomials(node[1])
        return [neg(c) for c in top], low, wait
    if kind == "f" and node[1] == "exp":
        top, low, _ = _polynomials(node[2][0])
        if low == [ONE] and len(top) == 2 and top[0] == ZERO:
            return [ONE], [ONE], neg(top[1])
    if kind == "op":
        op, a, b = node[1:]
        if op == "**" and b[0] == "n" and b[1] == int(b[1]) and 0 <= b[1] <= 12:
            top, low, wait = _polynomials(a)
            out: Tuple[List[Node], List[Node], Node] = ([ONE], [ONE], ZERO)
            for _ in range(int(b[1])):
                out = (_poly_mul(out[0], top), _poly_mul(out[1], low), add(out[2], wait))
            return out
        left, right = _polynomials(a), _polynomials(b)
        if op == "*":
            return _poly_mul(left[0], right[0]), _poly_mul(left[1], right[1]), add(left[2], right[2])
        if op == "/":
            return _poly_mul(left[0], right[1]), _poly_mul(left[1], right[0]), sub(left[2], right[2])
        if op in "+-" and left[2] == right[2] == ZERO:
            if left[1] == right[1]:
                return _poly_add(left[0], right[0], op), left[1], ZERO
            return (_poly_add(_poly_mul(left[0], right[1]), _poly_mul(right[0], left[1]), op),
                    _poly_mul(left[1], right[1]), ZERO)
    raise Unsupported("LAPLACE expression is not a ratio of polynomials in s")


def _poly_mul(a: List[Node], b: List[Node]) -> List[Node]:
    out = [ZERO] * (len(a) + len(b) - 1)
    for i, x in enumerate(a):
        for j, y in enumerate(b):
            out[i + j] = add(out[i + j], mul(x, y))
    return out


def _poly_add(a: List[Node], b: List[Node], op: str) -> List[Node]:
    size = max(len(a), len(b))
    a, b = a + [ZERO] * (size - len(a)), b + [ZERO] * (size - len(b))
    return [op2(op, x, y) for x, y in zip(a, b)]


def _open_pairs(text: str, count: int) -> str:
    """Write node pairs such as (a,b) without brackets."""
    words = split_top(text, " \t")
    out = words[:1]
    for index, word in enumerate(words[1:], 1):
        pair = re.fullmatch(r"\(\s*([^\s(),]+)\s*[\s,]\s*([^\s(),]+)\s*\)", word)
        if len(out) > count or not pair and not re.fullmatch(r"[^\s(){}=]+", word):
            return " ".join(out + words[index:])
        out.extend(pair.groups() if pair else [word])
    return " ".join(out)


def _first_group(text: str) -> Tuple[str, str]:
    """Split text after its first bracketed group or word."""
    depth = 0
    for index, ch in enumerate(text):
        depth += (ch in "({[") - (ch in ")}]")
        if depth == 0 and (ch in ")}]" and index + 1 < len(text) or ch in " =" and index):
            end = index + (ch in ")}]")
            if ch in " =" or text[0] in "({[":
                return text[:end], text[end:]
    return text, ""


class Translator:
    """Translate the lines of one circuit level."""

    def __init__(self, result: Translation, scope: Scope, where: str, body: Sequence[str]) -> None:
        self.out = result
        self.scope = scope
        self.where = where
        self.counter = 0
        self.lines: List[str] = []
        self.elem = ""
        text = "\n".join(body).lower()
        self.sensed: Dict[str, Set[str]] = {}
        for kind, name in re.findall(r"\bi([a-z]{0,2})\(\s*([^\s()]+)\s*\)", text):
            if name[0] not in "v0123456789" and "i" + kind not in ("int", "inv", "idt", "if"):
                self.sensed.setdefault(name, set()).add(kind)
        for line in body:
            if line[:1] in "FfHhWw":
                words = line.split()
                if len(words) > 3 and words[3][0] not in "vV({":
                    self.sensed.setdefault(words[3].lower(), set()).add("")
        self.coupled = {w.lower() for line in body if line[:1] in "Kk" for w in line.split()[1:-1]}
        self.joined: Dict[str, str] = {}  # the optional nodes of this subcircuit, each with the node that it usually joins

    def note(self, rule: str, before: str, after: str, level: str = "exact") -> None:
        self.out.changes.append(Change(self.where, rule, before[:200], after[:200], level))

    def refuse(self, rule: str, line: str, reason: str) -> None:
        self.out.unsupported.append(Change(self.where, rule, line[:200], reason, "dropped"))

    def emit(self, *lines: str) -> None:
        self.lines.extend(lines)

    def fresh(self, tag: str) -> str:
        self.counter += 1
        return "%s_%s%d" % (self.elem, tag, self.counter)

    def expr(self, text: str) -> Node:
        node = self.scope.resolve(parse_expr(text))
        self.scope.check(node)
        return node

    def const(self, node: Node) -> Optional[float]:
        return self.scope.value(node)

    def write(self, node: Node) -> str:
        """Write a tree for a B source. State functions become extra elements."""
        kind = node[0]
        if kind == "n":
            return fmt(node[1]) if node[1] >= 0 else "(0%s)" % fmt(node[1])
        if kind == "id":
            if node[1] == "time":
                return "time"
            if node[1] in ("temp", "temper"):
                return "temper"
            if node[1] not in self.scope.params:
                raise Unsupported("unknown name %s" % node[1])
            return "({%s})" % param_name(node[1])
        if kind == "v":
            return "v(%s)" % node[1] if node[2] == "0" else "v(%s,%s)" % (node[1], node[2])
        if kind == "i":
            return "i(%s)" % self.sense_name(node[1], node[2])
        if kind == "neg":
            return "(0-%s)" % self.write(node[1])
        if kind == "op":
            op, a, b = node[1:]
            if op == "**":
                if a[0] != "n" and b[0] == "n" and b[1] != int(b[1]) and not (a[0] == "f" and a[1] == "abs"):
                    a = fmax(a, ZERO)
                return "pow(%s,%s)" % (self.write(a), self.write(b))
            if op == "%":
                return _remainder(self.write(a), self.write(b))
            if op in ("&", "|", "^"):
                return "(%s%s%s)" % (write_cond(a, self.write), {"&": "&&", "|": "||", "^": "!="}[op], write_cond(b, self.write))
            return "(%s%s%s)" % (self.write(a), op, self.write(b))
        if kind == "?":
            return "((%s)?(%s):(%s))" % (write_cond(node[1], self.write), self.write(node[2]), self.write(node[3]))
        if kind == "table":
            return self.write_table(node)
        return self.write_call(node[1], list(node[2]))

    def write_table(self, node: Node) -> str:
        x, points = node[1], node[2]
        if any(is_dynamic(n) for p in points for n in p):
            return self.write(_table_tree(node))
        ends = clamp(x, points[0][0], points[-1][0])
        flat = ",".join(brace(n) for p in points for n in p)
        return "pwl(%s,%s)" % (self.write(ends), flat)

    def write_call(self, name: str, args: List[Node]) -> str:
        if name in ("min", "max"):
            return "%s(%s,%s)" % (name, self.write(args[0]), self.write(args[1]))
        if name in _FOLD1 and len(args) == 1:
            a = args[0]
            if name in ("asin", "acos"):
                inside = "%s(%s)" % (name, self.write(clamp(a, num(-1), ONE)))
                return "((abs(%s)<1)?(%s):(0))" % (self.write(a), inside)
            if name == "sqrt":
                a = fmax(a, ZERO)
            if name in ("ln", "log10"):
                a = fmax(a, num(1e-100))
            if name == "acosh":
                return self.write(fn("ln", add(a, fn("sqrt", sub(mul(a, a), ONE)))))
            if name == "exp" and not (a[0] == "neg" and a[1][0] == "op" and a[1][2][:2] == ("f", "max")):
                text = self.write(a)  # in the mode ps, exp() of ngspice is a straight line above 14
                return "(pow(%s,min(%s,%s))+%s*max(%s-%s,0))" % (fmt(math.e), text, fmt(_EXP_END), fmt(_exp(_EXP_END)), text, fmt(_EXP_END))
            if name in ("sinh", "cosh"):
                a = clamp(a, num(-_EXP_END), num(_EXP_END))
            return "%s(%s)" % (name, self.write(a))
        if name == "ddt" and len(args) == 1:
            return self.write(mul(num(1e9), self.slope(self.fresh("c"), args[0], "1n")))
        if name in ("idt", "sdt") and 1 <= len(args) <= 2:
            return "v(%s)" % self.integral(args[0], args[1] if len(args) > 1 else ZERO)
        if name == "idtmod" and 2 <= len(args) <= 4:
            start = args[1]
            total = ("v", self.integral(args[0], start), "0")
            if len(args) < 3:
                return self.write(total)
            offset = args[3] if len(args) > 3 else ZERO
            total = sub(total, offset)
            turns = fn("floor", div(total, args[2]))
            return self.write(add(sub(total, mul(args[2], turns)), offset))
        if name in ("delay", "absdelay") and len(args) >= 2:
            return "v(%s)" % self.delayed(self.hoist(args[0]), args[1])
        if name in ("white", "rand", "random") and len(args) == 1:
            return self.random(name, args[0])
        raise Unsupported("function %s" % name)

    def random(self, name: str, x: Node) -> str:
        """Write a function that has a random number for each whole number of x. The steps are those of LTspice, the numbers are not."""
        self.note("random numbers", name, "KiSpice has other random numbers than LTspice", "approx")
        values = [self.scope.value(rebuild(x, lambda n: num(t) if n == ("id", "time") else None)) for t in (0, 1, 2)]
        start, one, two = [math.nan if v is None else v for v in values]
        rate = one - start
        if rate > 0 and abs(two - one - rate) <= 1e-6 * rate:  # x grows with the time: a source gives a time point at each step
            clock, late = self.fresh("beat"), (1 - start % 1 - 1e-6) / rate
            self.emit("V%s %s 0 PULSE(0 1 %s)" % (clock, clock, " ".join(fmt(n / rate) for n in (late * rate, 1e-3, 1e-3, 0.999, 2))))
        else:
            x = ("v", self.hoist(x), "0")
        whole = fn("floor", x)

        def number_at(n: Node) -> Node:
            long = add(num(0.5), mul(num(43758.5453), fn("sin", mul(num(12.9898), n))))
            return sub(long, fn("floor", long))

        low = number_at(whole)
        if name == "rand":
            return self.write(low)
        part = sub(x, whole)
        if name == "random":  # its value stays for the first and the last eighth
            part = clamp(mul(num(4 / 3), sub(part, num(0.125))), ZERO, ONE)
        curve = mul(part, part, sub(num(3), mul(num(2), part)))
        value = add(low, mul(sub(number_at(add(whole, ONE)), low), curve))
        return self.write(sub(value, num(0.5)) if name == "white" else value)

    def hoist(self, node: Node) -> str:
        """Put an expression on its own node."""
        name = self.fresh("h")
        self.emit("B%s %s 0 V=%s" % (name, name, self.write(node)))
        return name

    def integral(self, node: Node, start: Node) -> str:
        source, name = self.hoist(node), self.fresh("n")
        self.emit("A%s %s %s %s_m" % (name, source, name, name),
                  ".model %s_m int(in_offset=0 gain=1 out_lower_limit=-1e30 out_upper_limit=1e30 limit_range=1e-9 out_ic=%s)"
                  % (name, brace(start)))
        return name

    def delayed(self, source: str, wait: Node) -> str:
        if is_dynamic(wait):
            raise Unsupported("delay time is not constant")
        value = self.const(wait)
        if value is not None and value <= 0:
            return source
        name, some = self.fresh("d"), op2(">", wait, ZERO)
        self.lossless(name, "%s 0 %s 0" % (source, name), num(50), wait if value else iif(some, wait, ONE), "late")
        self.emit("R%s %s 0 50" % (name, name))
        return name if value else self.hoist(iif(some, ("v", name, "0"), ("v", source, "0")))  # a parameter can give the delay 0, and a line cannot have it

    def lossless(self, name: str, nodes: str, z0: Node, wait: Node, kind: str = "line") -> None:
        """A line without loss. Element T of ngspice gives wrong values after a step that is longer than its delay. Element O does not take such a step.

        The deck looks for the names of these models, see _pace() there. The kind "late" is for the function delay().
        """
        name_ = "%s_%s" % (name, kind)
        self.emit("O%s %s %s" % (name, nodes, name_), _LINE % (name_, "r=0 l=%s c=%s len=1" % (brace(mul(z0, wait)), brace(div(wait, z0)))))

    def sense_name(self, kind: str, target: str) -> str:
        tail = kind[1:]
        if target[0] == "v" and not tail:
            return safe_name(target)
        if target[0] == "x":
            raise Unsupported("current into a subcircuit pin")
        return "v%s_s%s" % (safe_name(target), tail)

    def pins(self, name: str, nodes: List[str]) -> List[str]:
        """Read element nodes. Put a 0 V source in series where a current is read."""
        nodes = [node_name(n) for n in nodes]
        letters = {"d": "ak", "q": "cbes", "m": "dgsb", "j": "dgs", "z": "dgs", "s": "", "w": ""}.get(name[:1].lower(), "")
        for tail in sorted(self.sensed.get(name.lower(), ())):
            index = letters.find(tail[-1]) if tail and letters else 0
            if index < 0 or index >= len(nodes) or name[0].lower() == "v":
                continue
            inner = "%s_s%s" % (self.elem, tail)
            self.emit("V%s %s %s 0" % (inner, nodes[index], inner))
            nodes[index] = inner
        return nodes

    def line(self, text: str) -> None:
        """Translate one element line."""
        text = re.sub(r"^[^\x00-\x7f]+", "", text) if re.match(r"[^\x00-\x7f]+[A-Za-z]", text) else text
        self.elem = safe_name(text.split()[0])
        mark = len(self.lines)
        letter = text[0].lower()
        if letter in "egfhsw":
            text = _open_pairs(text, 2 if letter in "fhw" else 4)
        if self.elem.lower() in _COMMANDS:
            if self.elem.lower() != "cd":
                self.refuse("element", text, "a command of ngspice")
                return
            text, self.elem = "%s_%s" % (text[0], text[1:]), "%s_%s" % (self.elem[0], self.elem[1:])
        handler = getattr(self, "do_" + letter, None) if "a" <= letter <= "z" else None
        if handler is None:
            self.refuse("element", text, "unknown element letter")
            return
        try:
            handler(text)
        except Unsupported as error:
            del self.lines[mark:]
            self.refuse("element " + letter.upper(), text, str(error))
        except (IndexError, ValueError, OverflowError, RecursionError) as error:
            del self.lines[mark:]
            self.refuse("element " + letter.upper(), text, "the line is too short" if isinstance(error, IndexError) else "cannot read the line (%s)" % error)

    def split(self, text: str) -> Tuple[List[str], Dict[str, str]]:
        words, pairs = parse_fields(text)
        return words, {k.lower(): v for k, v in pairs}

    def extras(self, text: str, words: Sequence[str], keys: Iterable[str], known: Iterable[str]) -> None:
        """Record words and keys that no rule reads."""
        left = [k for k in keys if k not in set(known)] + [w for w in words if w.lower() != "noiseless"]
        if left:
            self.note("ignored option", " ".join(left), "", "approx")

    def opt(self, keys: Dict[str, str], name: str) -> Optional[Node]:
        """Read an option. A constant zero counts as absent."""
        if name not in keys or keys[name] == "":
            return None
        node = self.expr(keys[name])
        return None if self.const(node) == 0 else node

    def behave(self, a: str, b: str, kind: str, node: Node, tag: str = "") -> None:
        self.emit("B%s%s %s %s %s=%s" % (self.elem, tag, a, b, kind, self.write(node)))

    def across(self, a: str, b: str, keys: Dict[str, str], scale: Node = ONE) -> None:
        """Add Rpar and Cpar over two nodes."""
        for key, letter in (("rpar", "R"), ("cpar", "C")):
            node = self.opt(keys, key)
            if node is not None:
                node = div(node, scale) if letter == "R" else mul(node, scale)
                self.emit("%s%s_%s %s %s %s" % (letter, self.elem, key, a, b, brace(node)))
                self.note("parasitic " + key, key + "=" + keys[key], "parallel element")

    def series(self, a: str, node: Optional[Node], letter: str, tag: str) -> str:
        if node is None:
            return a
        name = "%s_%s" % (self.elem, tag)
        self.emit("%s%s %s %s %s" % (letter, name, a, name, brace(node)))
        self.note("parasitic " + tag, tag, "series element")
        return name

    def scale(self, keys: Dict[str, str]) -> Node:
        return self.expr(keys["m"]) if keys.get("m") else ONE

    def do_r(self, text: str) -> None:
        words, keys = self.split(text)
        a, b = self.pins(words[0], words[1:3])
        rest, model, factor = self.modelled(words[3:], keys, "r")
        heat = self.const(self.expr(keys["temp"])) if keys.get("temp") else None
        silent = heat is not None and heat <= -273  # a resistor at 0 K has no noise
        noise = " noisy=0" if silent or any(w.lower() == "noiseless" for w in rest) else ""
        rest = [w for w in rest if w.lower() != "noiseless"]
        value = keys.get("r") or (rest.pop(0) if rest else None)
        tail = self.drift(keys) + self.numbers(keys, ("m", "l", "w"))
        self.extras(text, rest, keys, ("r", "tc", "tc1", "tc2", "temp", "m", "l", "w", "rpar", "cpar"))
        if value is None and not model:
            raise Unsupported("resistor without a value")
        self.across(a, b, keys)
        if value is None:
            self.emit("R%s %s %s%s%s%s" % (self.elem[1:], a, b, model, tail, noise))
            return
        node = mul(self.expr(value), factor)
        if is_dynamic(node):
            self.note("behavioural resistor", value, "B source")
            self.behave(a, b, "I", div(mul(("v", a, b), self.scale(keys)), node))
            return
        self.emit("R%s %s %s%s %s%s%s" % (self.elem[1:], a, b, model, brace(node), tail, noise))

    def drift(self, keys: Dict[str, str]) -> str:
        """Write the temperature and the temperature coefficients of a resistor, a capacitor or an inductor."""
        parts = split_top(keys["tc"], " ,")[:2] if keys.get("tc") else []
        return "".join(" tc%d=%s" % (i, brace(self.expr(part))) for i, part in enumerate(parts, 1)) + self.numbers(keys, ("tc1", "tc2", "temp"))

    def modelled(self, words: List[str], keys: Dict[str, str], key: str) -> Tuple[List[str], str, Node]:
        """Split the words of a resistor, a capacitor or an inductor into the plain words and its model. The model can multiply the value, with R=2 for example.

        Write the model before the value: with the value first, ngspice removes the model as not used.
        """
        name = next((w for w in words if w.lower() in self.scope.models), "")
        if not name:
            return words, "", ONE
        params = self.scope.models[name.lower()].params
        if params.get("t_abs"):
            keys.setdefault("temp", params["t_abs"])
        factor = params.get(key)
        return [w for w in words if w != name], " " + safe_name(name), self.expr(factor) if factor else ONE

    def do_c(self, text: str) -> None:
        words, keys = self.split(text)
        a, b = self.pins(words[0], words[1:3])
        rest, model, factor = self.modelled(words[3:], keys, "c")
        many = self.scale(keys)
        self.extras(text, rest[1:] if "c" not in keys and "q" not in keys else rest, keys,
                    ("c", "q", "m", "ic", "temp", "tc", "tc1", "tc2", "rser", "lser", "rpar", "cpar", "rlshunt", "irms", "v", "mfg", "pn", "type"))
        if keys.get("q"):
            charge = rebuild(self.expr(keys["q"]), lambda n: ("v", a, b) if n == ("id", "x") else None)
            self.note("charge expression", "Q=" + keys["q"], "I=dQ/dt")
            self.displacement(a, b, mul(num(1e12), charge, many), "1p", ONE)
            return
        value = keys.get("c") or (rest[0] if rest else None)
        self.across(a, b, keys, many)
        if value is None:
            if not model:
                raise Unsupported("capacitor without a value")
            self.emit("C%s %s %s%s%s" % (self.elem[1:], a, b, model, self.drift(keys)))
            return
        node = mul(self.expr(value), factor)
        inner = self.series(a, self._over(self.opt(keys, "rser"), many), "R", "rser")
        coil = self._over(self.opt(keys, "lser"), many)
        before, inner = inner, self.series(inner, coil, "L", "lser")
        shunt = self.opt(keys, "rlshunt")
        if coil is not None and shunt is not None:
            self.emit("R%s_shunt %s %s %s" % (self.elem, before, inner, brace(div(shunt, many))))
        if is_dynamic(node):
            self.note("voltage dependent capacitor", value, "I=C*dV/dt")
            self.displacement(inner, b, ("v", inner, b), "1n", mul(num(1e9), node, many))
            return
        start = " ic=%s" % brace(self.expr(keys["ic"])) if keys.get("ic") else ""
        self.emit("C%s %s %s%s %s%s%s" % (self.elem[1:], inner, b, model, brace(mul(node, many)), self.drift(keys), start))
        if start:
            self.hold(self.elem, inner, b, self.expr(keys["ic"]))

    def slope(self, name: str, volts: Node, size: str) -> Node:
        """Return the current of a capacitor over a copy of volts. The ddt() of ngspice lags by a time step, stops many transients and is 0 in an AC analysis."""
        self.emit("B%s %s 0 V=%s" % (name, name, self.write(volts)), "C%s %s %s_s %s" % (name, name, name, size), "V%s %s_s 0 0" % (name, name))
        return ("i", "i", "v" + name)

    def displacement(self, a: str, b: str, volts: Node, size: str, gain: Node) -> None:
        """Drive gain times the current of a capacitor over a copy of volts."""
        self.behave(a, b, "I", mul(gain, self.slope(self.elem + "_d", volts, size)), "_d_i")

    def hold(self, name: str, a: str, b: str, volts: Node) -> None:
        """Fix a voltage in the operating point only. LTspice applies initial conditions there, ngspice does not.

        The low-pass takes the conductance out of the AC analysis. The word hertz can not do that: with it ngspice finds
        a new operating point at each frequency, and there the voltage is free.
        """
        self.note("initial condition", "ic", "conductance of 1e6 while time is 0, behind a low-pass that blocks it in the AC analysis")
        copy = name + "_ich"
        self.emit("B%s 0 %s I=(time<=0)?(%s):0" % (copy, copy, self.write(sub(("v", a, b), volts))), "R%s %s 0 1 noisy=0" % (copy, copy),
                  "C%s %s 0 1e18" % (copy, copy), "B%s_ic %s %s I=(time<=0)?(1e6*v(%s)):0" % (name, a, b, copy))

    def force(self, a: str, amps: Node, stiff: Node) -> str:
        """Fix the current of an inductor in the operating point only, as hold() does it for a voltage. Return the node after this part."""
        self.note("initial condition", "ic", "resistance of %s ohm to another current while time is 0" % self.write(stiff))
        name = self.elem + "_ic"
        copy = name + "h"
        self.emit("V%s %s %s_1 0" % (name, a, name), "B%s 0 %s I=(time<=0)?(%s):0" % (copy, copy, self.write(mul(stiff, sub(("i", "i", "v" + name), amps)))),
                  "R%s %s 0 1 noisy=0" % (copy, copy), "C%s %s 0 1e18" % (copy, copy), "B%s %s_1 %s_2 V=(time<=0)?v(%s):0" % (name, name, name, copy))
        return name + "_2"

    @staticmethod
    def _over(node: Optional[Node], many: Node) -> Optional[Node]:
        return None if node is None else div(node, many)

    def do_l(self, text: str) -> None:
        words, keys = self.split(text)
        a, b = self.pins(words[0], words[1:3])
        rest, model, factor = self.modelled(words[3:], keys, "l")
        if any(k in keys for k in ("hc", "bs", "br")):
            raise Unsupported("magnetic core inductor")
        many = self.scale(keys)
        self.extras(text, rest[1:] if "l" not in keys and "flux" not in keys else rest, keys,
                    ("l", "flux", "m", "ic", "temp", "tc", "tc1", "tc2", "rser", "rpar", "cpar", "ipk", "irms", "mfg", "pn", "rdc"))
        self.across(a, b, keys, many)
        loss = self.opt(keys, "rser")
        if "rser" not in keys and "flux" not in keys and words[0].lower() not in self.coupled:
            loss = num(1e-3)
            self.note("default Rser", text, "1 mOhm in series, as LTspice adds it")
        inner = self.series(a, self._over(loss, many), "R", "rser")
        if keys.get("ic"):
            # LTspice has 1e5 ohm here for a coupled or a Flux inductor and 1e9 ohm for the others. With 1e9 ngspice finds no operating
            # point for some op-amps of TI (OPA170), with 1e6 it finds that of LTspice. The current is that of all m parts together.
            stiff = 1e5 if keys.get("flux") or words[0].lower() in self.coupled else 1e6
            inner = self.force(inner, self.expr(keys["ic"]), div(num(stiff), many))
        if keys.get("flux"):
            probe = self.elem + "_f"
            self.emit("V%s %s %s 0" % (probe, inner, probe))
            current = div(("i", "i", "v" + probe), many)
            flux = rebuild(self.expr(keys["flux"]), lambda n: current if n == ("id", "x") else None)
            self.note("flux expression", "Flux=" + keys["flux"], "V=ddt(flux)")
            self.behave(probe, b, "V", ("f", "ddt", (flux,)))
            return
        self.emit("%s %s %s%s %s%s" % (self.elem, inner, b, model, brace(div(mul(self.expr(keys.get("l") or rest[0]), factor), many)), self.drift(keys)))

    def do_k(self, text: str) -> None:
        words = text.split(None, 1)[1]
        parts = split_top(words)
        coils, value = [safe_name(p) for p in parts[:-1]], brace(self.expr(parts[-1]))
        if len(coils) == 2:
            self.emit("%s %s %s %s" % (self.elem, coils[0], coils[1], value))
            return
        self.note("coupling of %d coils" % len(coils), text, "one K line for each pair")
        for i, first in enumerate(coils):
            for j in range(i + 1, len(coils)):
                self.emit("%s_%d_%d %s %s %s" % (self.elem, i, j, first, coils[j], value))

    def source(self, kind: str, a: str, b: str, words: List[str], keys: Dict[str, str]) -> None:
        """Write a V or I source with its DC, AC and waveform parts."""
        parts = read_source(words, keys)
        args = [self.expr(a) for a in parts.args]
        shape = WAVES.get(parts.shape, "")
        if shape == "SIN" and len(args) > 6 and self.scope.value(args[6]) == 0:
            args = args[:6]
        steady = shape == "SIN" and (len(args) < 3 or self.scope.value(args[2]) == 0)
        start = first_level(shape, args, self.scope.value)
        level = self.expr(parts.level) if parts.level else start
        rest, wave = None if steady else rest_of_wave(shape, args, start), ""
        if rest is not None:
            self.note("waveform", "%s(%s)" % (parts.shape, " ".join(parts.args)), "B source")
            clock, inner = self.fresh("beat"), self.fresh("w") if kind == "V" else b
            if shape == "SFFM":  # this sine sets the longest time step, see _pace() of the deck
                self.emit("V%s %s 0 SIN(0 1 %s)" % (clock, clock, brace(add(args[2], mul(args[3], args[4])) if len(args) > 4 else args[2])))
            else:  # four time points in each period, from the start of the sine to its end
                quarter = brace(div(num(0.25), args[2]))
                self.emit("V%s %s 0 PULSE(0 1 %s %s %s %s %s %s)" % (clock, clock, brace(args[3]), quarter, quarter, quarter, brace(div(ONE, args[2])), brace(args[6])))
            self.behave(inner, b, kind, rest, "_w") if kind == "V" else self.behave(a, b, kind, rest, "_w")
            wave = "" if level == start else " PULSE(%s %s)" % (brace(start), brace(start))  # a transient does not start from the DC value
            shape, b = "", inner
        elif steady:  # ngspice takes 1/stop time for no frequency
            shape = ""
        elif shape == "PULSE" and len(args) > 3:
            if (self.scope.value(args[2]) or 0) < 0:  # LTspice does not start in the middle of a pulse
                args[2] = ZERO
            times = [self.scope.value(a) for a in args[3:7]]
            if None not in times:
                rise, fall, on = pulse_times(*times)  # type: ignore[arg-type]
                args[3:6] = [num(rise), num(fall)] + ([] if on is None else [num(on)])
                if times[3:] == [0.0]:
                    args = args[:6]
        small = "" if parts.small is None else " ".join([" AC"] + [brace(self.expr(p)) for p in parts.small])
        self.emit("%s %s %s %s%s%s" % (self.elem, a, b, brace(level), small, " %s(%s)" % (shape, " ".join(map(brace, args))) if shape else wave))

    def do_v(self, text: str) -> None:
        words, keys = source_fields(text)
        a, b = [node_name(n) for n in words[1:3]]
        self.extras(text, [], keys, ("v", "value", "rser", "cpar", "ac", "dc", "tripdv", "tripdt"))
        if any(k in keys for k in ("wavefile", "file")):
            raise Unsupported("source reads a file")
        self.across(a, b, {k: v for k, v in keys.items() if k == "cpar"})
        inner = self.series(a, self.opt(keys, "rser"), "R", "rser")
        formula = keys.get("v") or keys.get("value")
        if formula or len(words) == 4 and not re.match(r"(?i)[a-z]+(\(|$)", words[3]) and is_dynamic(self.expr(words[3])):
            self.behave(inner, b, "V", self.expr(formula or words[3]))
            return
        self.source("V", inner, b, words[3:], keys)

    def do_i(self, text: str) -> None:
        words, keys = source_fields(text)
        a, b = self.pins(words[0], words[1:3])
        rest = [w for w in words[3:] if w.lower() != "load"]
        self.extras(text, [], keys, ("i", "value", "ac", "dc", "tbl", "table", "r", "load"))
        across = ("v", a, b)
        curve = keys.get("tbl") or keys.get("table")
        if curve:
            self.behave(a, b, "I", table(across, self.points(curve)))
        elif keys.get("r"):
            self.behave(a, b, "I", div(across, self.expr(keys["r"])))
        elif keys.get("i") or keys.get("value"):
            self.behave(a, b, "I", self.expr(keys.get("i") or keys["value"]))
        elif len(rest) < len(words) - 3 or "load" in keys:
            level = self.expr(next((w for w in rest if w.lower() != "dc"), "0"))
            self.note("load current source", text, "B source that falls to 0 below 0.5 V")
            edge = sub(ONE, mul(num(2), across))
            knee = mul(level, sub(ONE, mul(edge, edge)))
            self.behave(a, b, "I", iif(op2("<", across, ZERO), mul(num(4), level, across),
                                       iif(op2("<", across, num(0.5)), knee, level)))
        elif len(rest) == 1 and not re.match(r"(?i)[a-z]+(\(|$)", rest[0]) and is_dynamic(self.expr(rest[0])):
            self.behave(a, b, "I", self.expr(rest[0]))
        else:
            self.source("I", a, b, rest, keys)

    def points(self, text: str) -> List[Tuple[Node, Node]]:
        """Read table points in any of the LTspice notations."""
        flat: List[Node] = []

        def read(part: str) -> None:
            part = part.strip()
            for item in split_top(part, " ,\t"):
                if item[0] == "(" and item[-1] == ")" and len(split_top(item[1:-1], " ,\t")) > 1:
                    read(item[1:-1])
                else:
                    flat.append(self.expr(item))

        if text.count("(") != text.count(")"):  # LTspice and PSpice take the numbers also when a bracket is missing
            text = re.sub(r"[()]", " ", text)
        read(re.sub(r"([)}])\s*(?=[({])", r"\1 ", text))
        if len(flat) < 2 or len(flat) % 2:
            raise Unsupported("table points")
        return list(zip(flat[::2], flat[1::2]))

    def do_e(self, text: str) -> None:
        self.controlled(text, "V")

    def do_g(self, text: str) -> None:
        self.controlled(text, "I")

    def do_f(self, text: str) -> None:
        self.controlled(text, "I")

    def do_h(self, text: str) -> None:
        self.controlled(text, "V")

    def controlled(self, text: str, kind: str) -> None:
        """Translate E, G, F and H."""
        head = split_top(text, " \t")
        rest = text.split(None, 3)[3] if len(head) > 3 else ""
        words, keys = self.split(text)
        letter = text[0].lower()
        a, b = self.pins(words[0], words[1:3])
        low = rest.lower()
        by_current = letter in "fh"
        if kind == "I":
            self.across(a, b, keys)
        many, own = (self.scale(keys), ("m", "rpar", "cpar")) if kind == "I" else (ONE, ())
        formula = keys.get("value") or keys.get("v" if kind == "V" else "i") or keys.get("vol" if kind == "V" else "cur")
        match = re.match(r"(?i)value\s*([{'\"].*)$", rest, re.S)
        if match and formula is None:
            formula = split_top(match.group(1))[0]
        if formula:
            self.extras(text, [], keys, ("value", "v", "i", "vol", "cur", "laplace") + own)
            node = mul(self.expr(formula), many)
            if keys.get("laplace"):
                node = self.laplace(node, keys["laplace"])
            self.behave(a, b, kind, node)
            return
        match = re.match(r"(?i)(table|laplace|freq)\s*=?\s*([{('\"v].*)$", rest, re.S)
        if match:
            first, tail = _first_group(match.group(2))
            source = self.expr(first)
            tail = tail.lstrip("= ")
            if match.group(1).lower() == "freq":
                raise Unsupported("FREQ table")
            if match.group(1).lower() == "table":
                self.behave(a, b, kind, table(source, self.points(tail)))
            else:
                self.behave(a, b, kind, self.laplace(source, tail))
            return
        match = re.match(r"(?i)poly\s*\(\s*(\d+)\s*\)\s*(.*)$", rest, re.S)
        if match:
            self.note("POLY", text, "B source")
            self.behave(a, b, kind, self.poly(int(match.group(1)), split_top(match.group(2), " ,\t()"), by_current))
            return
        if by_current:
            self.extras(text, words[5:], keys, own)
            self.emit("%s %s %s %s %s" % (self.elem, a, b, self.control(words[3]), brace(mul(self.expr(words[4]), many))))
            return
        if len(words) < 5:
            self.extras(text, [], keys, own)
            self.behave(a, b, kind, mul(self.expr(words[3]), many))
            return
        source = ("v", node_name(words[3]), node_name(words[4]))
        if len(words) > 5 and re.match(r"(?i)table\s*\(", words[5]):
            keys["table"] = words[5][5:]
            del words[5]
        elif len(words) > 6 and words[5].lower() == "table":
            keys["table"] = " ".join(words[6:])
            del words[5:]
        gain_text = words[5] if len(words) > 5 else keys.get("g") or keys.get("gain")
        gain = mul(self.expr(gain_text) if gain_text else ONE, many)
        self.extras(text, words[6:], keys, ("table", "laplace", "vto", "dir", "g", "gain") + own)
        if keys.get("table"):
            self.behave(a, b, kind, mul(gain, table(source, self.points(keys["table"]))))
        elif keys.get("laplace"):
            self.behave(a, b, kind, mul(gain, self.laplace(source, keys["laplace"])))
        elif keys.get("dir") and self.const(self.expr(keys["dir"])) != 0:
            start = self.expr(keys["vto"]) if keys.get("vto") else ZERO
            over = fmax(mul(self.expr(keys["dir"]), sub(source, start)), ZERO)
            self.note("square law G", text, "I=g*max(dir*(V-vto),0)**2")
            self.behave(a, b, kind, mul(gain, over, over))
        elif is_dynamic(gain):
            self.behave(a, b, kind, mul(gain, source))
        else:
            self.emit("%s %s %s %s %s %s" % (self.elem, a, b, source[1], source[2], brace(gain)))

    def control(self, name: str) -> str:
        if name[0] in "xX":
            raise Unsupported("current into a subcircuit pin")
        return safe_name(name) if name[0] in "vV" else "v%s_s" % safe_name(name)

    def poly(self, size: int, parts: List[str], by_current: bool) -> Node:
        """Expand POLY in the SPICE order of coefficients."""
        inputs: List[Node] = []
        if by_current:
            inputs = [("i", "i", p.lower()) for p in parts[:size]]
            parts = parts[size:]
        else:
            for index in range(size):
                inputs.append(("v", node_name(parts[2 * index]), node_name(parts[2 * index + 1])))
            parts = parts[2 * size:]
        factors = [self.expr(p) for p in parts]
        if len(factors) == 1:
            return mul(factors[0], inputs[0])
        total: Node = ZERO
        terms: List[Tuple[int, ...]] = [()]
        used = 0
        while used < len(factors):
            for term in terms:
                if used >= len(factors):
                    break
                total = add(total, mul(factors[used], *[inputs[i] for i in term]))
                used += 1
            terms = [t + (i,) for t in terms for i in range(t[-1] if t else 0, size)]
        return total

    def laplace(self, source: Node, text: str) -> Node:
        """Build a transfer function from equal low-pass sections, and a delay line.

        The code model s_xfer of ngspice is not good here: its operating point is wrong, and its transient starts at zero. With the time constant T
        and q = 1/(1+s*T), a polynomial of the degree n in s is a polynomial of the same degree in q, divided by q**n.
        """
        top, low, wait = _polynomials(self.scope.resolve(parse_expr(text.replace("^", "**"))))
        for part in (top, low):
            while len(part) > 1 and self.const(part[-1]) == 0:
                part.pop()
        while len(top) > 1 and len(low) > 1 and self.const(top[0]) == self.const(low[0]) == 0:
            top, low = top[1:], low[1:]
        self.note("LAPLACE", text, "low-pass sections")
        drive: Node = ("v", self.hoist(source), "0")
        while len(low) > 1 and self.const(low[0]) == 0:  # 1/s is an integral that starts at zero
            drive, low = ("v", self.integral(drive, ZERO), "0"), low[1:]
        slopes: List[Node] = []  # the factors of the first, second, ... derivative of the input
        while len(top) > len(low):
            gap, factor = len(top) - len(low), div(top[-1], low[-1])
            top = [sub(c, mul(factor, low[k - gap])) if k >= gap else c for k, c in enumerate(top[:-1])]
            slopes.insert(0, factor)
        result: Node = mul(div(top[0], low[0]), drive)
        size = len(low) - 1
        if size:
            ratio = div(low[size], low[0])
            value = self.const(ratio)
            span = num(abs(value) ** (1 / size)) if value else op2("**", fn("abs", ratio), num(1 / size))

            def in_q(part: List[Node]) -> List[Node]:
                part = [div(c, op2("**", span, num(k))) for k, c in enumerate(part)] + [ZERO] * (size + 1 - len(part))
                return [add(*[mul(num((-1) ** i * math.comb(i + size - k, i)), part[i + size - k]) for i in range(k + 1)]) for k in range(size + 1)]

            up, down = in_q(top), in_q(low)
            name = self.fresh("s")
            nodes = [name] + ["%s_%d" % (name, k) for k in range(1, size + 1)]
            for left, right in zip(nodes, nodes[1:]):
                self.emit("G%s 0 %s %s 0 1m" % (right, right, left), "R%s %s 0 1k noisy=0" % (right, right), "C%s %s 0 %s" % (right, right, brace(mul(num(1e-3), span))))
            back = add(ZERO, *[mul(c, ("v", node, "0")) for c, node in zip(down[1:], nodes[1:])])
            self.emit("B%s %s 0 V=%s" % (name, name, self.write(div(sub(drive, back), down[0]))))
            result = add(ZERO, *[mul(c, ("v", node, "0")) for c, node in zip(up, nodes)])
        for factor in slopes:
            drive = mul(num(1e9), self.slope(self.fresh("c"), drive, "1n"))
            result = add(result, mul(factor, drive))
        if wait != ZERO:
            result = ("v", self.delayed(self.hoist(result), wait), "0")
        return result

    def do_b(self, text: str) -> None:
        words, keys = self.split(re.sub(r"(?i)\s+nojacob\b", " ", text))
        a, b = self.pins(words[0], words[1:3])
        self.extras(text, words[3:], keys, ("v", "i", "r", "p", "rpar", "cpar", "laplace", "ic", "tripdv", "tripdt", "nfft", "window", "mtol"))
        if keys.get("laplace"):
            keys["laplace"] = re.split(r"(?i)\s+(?:window|nfft|mtol)\b", keys["laplace"])[0]
        for key in ("v", "i", "r"):
            if keys.get(key):
                node = self.expr(keys[key])
                break
        else:
            raise Unsupported("B source without V=, I= or R=")
        if keys.get("laplace"):
            node = self.laplace(node, keys["laplace"])
        if key == "r":
            node = div(("v", a, b), node)
        if key != "v":
            self.across(a, b, keys)
        self.emit("%s %s %s %s=%s" % (self.elem, a, b, "V" if key == "v" else "I", self.write(node)))

    def model_of(self, name: str) -> Optional[Model]:
        return self.scope.models.get(name.lower())

    def device(self, text: str, first: int, limit: int) -> Tuple[List[str], str, List[str], Dict[str, str]]:
        """Split a device line at its model name."""
        words, keys = self.split(text)
        for index in range(first, min(limit, len(words))):
            name = self.scope.model_name(words[0][0].lower(), words[index])
            if name.lower() in self.scope.models:
                own = self.scope.models[name.lower()].params.get("t_abs")
                if own:
                    keys.setdefault("temp", own)
                return words[1:index], name, words[index + 1:], keys
        self.refuse("missing model", text, "no .model %s" % words[min(first, len(words) - 1)])
        return words[1:first], words[first], words[first + 1:], keys

    def numbers(self, keys: Dict[str, str], names: Iterable[str]) -> str:
        return "".join(" %s=%s" % (k, brace(self.expr(keys[k]))) for k in names if keys.get(k))

    def do_d(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 3, 4)
        a, k = self.pins(text.split()[0], nodes)
        model = self.model_of(name)
        flags = [w for w in rest if w.lower() != "off"]
        area = keys.get("area") or (flags.pop(0) if flags else None)
        self.extras(text, flags, keys, ("area", "m", "n", "temp", "ic"))
        if model and _IDEAL & set(model.params):
            self.ideal_diode(a, k, model, keys)
            return
        serial = self.const(self.expr(keys["n"])) if keys.get("n") else 1
        if model and serial is not None and serial != int(serial) and 0 < serial <= 200:
            model, serial = self.stretched_diode(model, serial), 1
            name = model.name
            self.note("diodes in series", text, "one diode with the parameters of %s in series" % keys["n"])
        if serial is None or serial != int(serial) or not 1 <= serial <= 200:
            raise Unsupported("diodes in series with n=")
        tail = " " + brace(self.expr(area)) if area else ""
        tail += self.numbers(keys, ("m", "temp", "ic") if serial == 1 else ("m", "temp")) + off(rest)
        if serial > 1:
            self.note("diodes in series", text, "%d diodes" % serial)
        chain = [a] + ["%s_%d" % (self.elem, i) for i in range(1, int(serial))] + [k]
        for i, (top, low) in enumerate(zip(chain, chain[1:])):
            own = self.elem + ("_%d" % i if i else "")
            self.emit("%s %s %s %s%s" % (own, top, low, safe_name(name), tail))
            if model:
                self.breakdown(own, top, low, model, (" " + brace(self.expr(area)) if area else "") + self.numbers(keys, ("m", "temp")))

    def stretched_diode(self, model: Model, serial: float) -> Model:
        """Write one diode model that has the voltage of a number of diodes in series, also when the number is not an integer."""
        params = {"n": "1", "eg": "1.11", "xti": "3", "vj": "1", **model.params}
        if params.get("bv"):
            params.setdefault("nbv", "1")
        for key in ("n", "eg", "xti", "vj", "rs", "bv", "nbv"):
            if params.get(key):
                params[key] = "(%s)*%.12g" % (params[key], serial)
        if params.get("cjo"):
            params["cjo"] = "(%s)/%.12g" % (params["cjo"], serial)
        out = Model("%s_%s" % (safe_name(model.name), self.fresh("n")), "D", params, model.flags)
        self.model(out)
        return out

    def model_value(self, model: Model, key: str, default: Optional[Node]) -> Optional[Node]:
        return self.expr(model.params[key]) if model.params.get(key) else default

    def ideal_diode(self, a: str, k: str, model: Model, keys: Dict[str, str]) -> None:
        """Write the LTspice region-wise linear diode as a B source."""
        get = lambda key, default: self.model_value(model, key, default)
        volts: Node = ("v", a, k)
        if keys.get("n"):
            volts = div(volts, self.expr(keys["n"]))
        ron, off = get("ron", num(1e-3)), div(ONE, get("roff", num(1e12)))
        vfwd, vrev = get("vfwd", ZERO), get("vrev", None)
        current = _quadratic_knee(sub(volts, vfwd), div(ONE, ron), get("epsilon", ZERO), self._limit(get("ilimit", None)), off)
        leak = fmin(volts, vfwd)
        if vrev is not None:
            if self.const(vrev) == 0:
                vrev = ZERO
            leak = fmax(leak, neg(vrev))
            back = _quadratic_knee(sub(neg(volts), vrev), div(ONE, get("rrev", ron)), get("revepsilon", ZERO), self._limit(get("revilimit", None)), off)
            current = sub(current, back)
        current = add(current, mul(off, leak), mul(GMIN, volts))
        self.note("ideal diode", "D model %s" % model.name, "B source")
        self.behave(a, k, "I", mul(self.scale(keys), current))

    def _limit(self, node: Optional[Node]) -> Optional[Node]:
        value = None if node is None else self.const(node)
        return None if node is None or value is not None and (value >= 1e30 or value <= 0) else node

    def do_q(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 4, 6)
        nodes = self.pins(text.split()[0], nodes)
        flags = [w for w in rest if w.lower() != "off"]
        area = keys.get("area") or (flags.pop(0) if flags else None)
        self.extras(text, flags, keys, ("area", "m", "temp", "ic"))
        many = self.scale(keys)
        if area:
            many = mul(many, self.expr(area))
        tail = " m=%s" % brace(many) if many != ONE else ""
        self.emit("%s %s %s%s%s%s" % (self.elem, " ".join(nodes), safe_name(name), tail, self.numbers(keys, ("temp",)), off(rest)))

    def do_m(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 4, 6)
        nodes = self.pins(text.split()[0], nodes)
        model = self.model_of(name)
        self.extras(text, [w for w in rest if w.lower() != "off"], keys,
                    ("l", "w", "ad", "as", "pd", "ps", "nrd", "nrs", "m", "temp", "ic"))
        if model and self.square_law(model):
            drain, gate, source = nodes[:3]
            size, body = self.numbers(keys, ("m", "temp")) + off(rest), self.elem + "_body"
            if model.params.get("rg"):
                gate = self.elem + "_g"
                self.emit("R%s_g %s %s %s%s" % (self.elem, nodes[1], gate, brace(self.expr(model.params["rg"])), self.numbers(keys, ("m",))))
            if model.params.get("rds"):
                self.emit("R%s_ds %s %s %s%s" % (self.elem, drain, source, brace(self.expr(model.params["rds"])), self.numbers(keys, ("m",))))
            ends = (drain, source) if self.pchannel(model) else (source, drain)
            self.emit("%s %s %s %s %s %s w=1 l=1%s" % (self.elem, drain, gate, source, source, safe_name(name), size),
                      "D%s %s %s %s_body%s" % (body, ends[0], ends[1], safe_name(name), size))
            return
        if model and model.mtype == "VDMOS":
            self.emit("%s %s %s%s%s" % (self.elem, " ".join(nodes[:3]), safe_name(name), self.numbers(keys, ("m", "temp")), off(rest)))
            return
        if len(nodes) == 3:
            nodes.append(nodes[2])
        for key in ("l", "w"):
            if model and model.params.get(key) and not keys.get(key):
                keys[key] = model.params[key]
        self.emit("%s %s %s%s%s" % (self.elem, " ".join(nodes), safe_name(name),
                                    self.numbers(keys, ("l", "w", "ad", "as", "pd", "ps", "nrd", "nrs", "m", "temp")), off(rest)))

    def do_j(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 4, 5)
        nodes = self.pins(text.split()[0], nodes)
        flags = [w for w in rest if w.lower() != "off"]
        if flags:
            keys["area"] = flags.pop(0)  # ngspice does not read the area of a MESFET without its name
        known = ("area", "m") if text[0] in "zZ" else ("area", "m", "temp")
        self.extras(text, flags, keys, known + ("ic",))
        self.emit("%s %s %s%s%s" % (self.elem, " ".join(nodes), safe_name(name), self.numbers(keys, known), off(rest)))

    do_z = do_j

    def do_t(self, text: str) -> None:
        words, keys = self.split(text)
        nodes, name = [node_name(n) for n in words[1:5]], self.elem + "_line"
        if keys.get("len"):  # the line of PSpice with losses
            self.extras(text, words[5:], keys, ("len", "r", "l", "c"))
            self.emit("O%s %s %s" % (self.elem, " ".join(nodes), name), _LINE % (name, self.numbers(dict({"r": "0", "l": "0"}, **keys), ("r", "l", "c", "len")).strip()))
            return
        self.extras(text, words[5:], keys, ("z0", "zo", "td", "f", "nl"))
        z0, wait, tone = self.opt(keys, "z0") or self.opt(keys, "zo"), self.opt(keys, "td"), self.opt(keys, "f")  # some files write the letter O
        if wait is None:  # LTspice takes 1 GHz when the line has no frequency
            wait = div(self.option(keys, "nl", num(0.25)), tone or num(1e9))
        if z0 is None or self.const(wait) == 0:
            raise Unsupported("line without an impedance or a delay")
        inner = self.elem + "_a"
        # LTspice has this resistance at the operating point. Without it, two lines in parallel have none. Element R would hide the small conductances at the node.
        self.emit("H%s %s %s H%s %s" % (inner, nodes[0], inner, inner, brace(mul(GMIN, z0))))
        self.lossless(self.elem, " ".join([inner] + nodes[1:]), z0, wait)

    def do_o(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 5, 6)
        self.extras(text, rest, keys, ("temp",))
        self.emit("%s %s %s" % (self.elem, " ".join(node_name(n) for n in nodes), safe_name(name)))

    def do_u(self, text: str) -> None:
        logic = LOGIC.match(text)
        if logic:
            self.logic(text, *logic.groups())
            return
        nodes, name, rest, keys = self.device(text, 4, 5)
        self.extras(text, rest, keys, ("l", "n", "temp"))
        self.emit("%s %s %s%s" % (self.elem, " ".join(node_name(n) for n in nodes), safe_name(name), self.numbers(keys, ("l", "n"))))

    def logic(self, text: str, kind: str, size: Optional[str], power: str, ground: str, rest: str) -> None:
        """Give a digital part of PSpice to ngspice. ngspice converts it when its subcircuit holds nothing else."""
        if kind.lower() == "constraint":
            self.note("digital timing check", text, "")
            return
        nodes, models, function = split_logic(rest, kind)
        lines = [" ".join(["U1", kind + (size or ""), power, ground] + nodes + models + [function]).strip()]
        timing = self.scope.models.get(models[0].lower())
        if timing is not None and timing.mtype in _LOGIC_MODELS:
            lines.append(".model %s %s (%s)" % (models[0], timing.mtype, " ".join("%s=%s" % kv for kv in timing.params.items())))
        self.note("digital part", text, "ngspice converts it")
        self.digital({n: node_name(n) for n in nodes if not n.lower().startswith("$d_")}, lines)

    def code_model(self, text: str, model: Model) -> None:
        """Keep a line that uses a code model of ngspice."""
        nodes: Dict[str, str] = {}

        def name(match) -> str:
            node = node_name(match.group())
            if node not in ("null", "0"):
                nodes[node] = node
            return node

        body = re.sub(r"(?<![%\w])[^\s\[\](),~%]+", name, text.split(None, 1)[1].rsplit(None, 1)[0])
        params = " ".join("%s=%s" % (k, brace(self.expr(v)) if v[:1] in ("{", "'") else v) for k, v in model.params.items())
        self.digital(nodes, ["A1 %s %s" % (body, safe_name(model.name)), ".model %s %s(%s)" % (safe_name(model.name), model.mtype.lower(), params)])

    def digital(self, nodes: Dict[str, str], lines: List[str]) -> None:
        """Write lines into a subcircuit of their own."""
        name = self.elem + "_dig"
        self.out.digital = True
        self.emit("X%s %s %s" % (name, " ".join(nodes.values()), name), ".subckt %s %s" % (name, " ".join(nodes)), *lines, ".ends " + name)

    def do_w(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 4, 5)
        state = [w.lower() for w in rest if w.lower() in ("on", "off")]
        self.extras(text, [w for w in rest if w.lower() not in ("on", "off")], keys, ("temp",))
        model = self.model_of(name)
        if model is not None and model.mtype == "ISWITCH":
            self.switch(*self.pins(text.split()[0], nodes[:2]), ("i", "i", nodes[2].lower()), model, "on" in state)
            return
        self.emit(" ".join([self.elem, node_name(nodes[0]), node_name(nodes[1]), self.control(nodes[2]), safe_name(name)] + state[:1]))

    def do_x(self, text: str) -> None:
        words, keys = self.split(plain_call(text))
        nodes = [node_name(n) for n in words[1:-1]]
        name = words[-1]
        if name[0] in "{'":
            name = self.scope.texts.get(name.strip("{}' ").lower(), "").strip("{}\"' ")
            if not re.fullmatch(r"[\w.\-]+", name):
                raise Unsupported("subcircuit name from a parameter")
            self.note("subcircuit name from a parameter", text, name, "approx")
        if name.lower() in self.scope.optional:
            count, usual = self.scope.optional[name.lower()]
            if any(_supply(self.joined.get(n.lower(), n)) != supply for n, supply in zip(words[1 + count:-1], usual)):
                self.note("optional node", text, "%s keeps its supply from the parameter %s to ground" % (name, LOGIC_SUPPLY), "approx")
            nodes = nodes[:count]
        tail = ""
        for key, value in keys.items():
            tail += " %s=%s" % (param_name(key), brace(self.expr(value)))
        self.emit("%s %s %s%s" % (self.elem, " ".join(nodes), safe_name(name), tail))

    def do_s(self, text: str) -> None:
        nodes, name, rest, keys = self.device(text, 5, 6)
        self.extras(text, [w for w in rest if w.lower() not in ("on", "off")], keys, ("temp",))
        a, b = self.pins(text.split()[0], nodes[:2])
        c, d = [node_name(n) for n in nodes[2:4]]
        model = self.model_of(name)
        if model is None:
            raise Unsupported("no switch model %s" % name)
        self.switch(a, b, ("v", c, d), model, any(w.lower() == "on" for w in rest))

    def switch(self, a: str, b: str, drive: Node, model: Model, start_on: bool) -> None:
        """Write a voltage controlled switch in one of the LTspice levels."""
        get = lambda key, default: self.model_value(model, key, default)
        a = self.series(a, self.nonzero(get("lser", None)), "L", "lser")
        ron, roff = get("ron", ONE), get("roff", num(1e12 if model.mtype == "SW" else 1e6))
        limit = self._limit(get("ilimit", None))
        push = self.nonzero(get("vser", None))
        volts: Node = ("v", a, b)
        middle = mul(num(0.5), fn("ln", mul(ron, roff)))
        smooth = model.mtype in ("VSWITCH", "ISWITCH")
        if smooth:
            von, voff = (get("von", ONE), get("voff", ZERO)) if model.mtype == "VSWITCH" else (get("ion", num(1e-3)), get("ioff", ZERO))
            centre, half = mul(num(0.5), add(von, voff)), mul(num(0.5), sub(von, voff))
        else:
            centre, half = get("vt", ZERO), get("vh", ZERO)
            level = self.guess(get("level", ONE))
            if level == 2:
                self.note("switch level 2", "SW model %s" % model.name, "B source")
                slope = div(fn("ln", div(roff, ron)), num(math.pi))
                angle = fn("atan", div(sub(drive, centre), fn("abs", half)))
                g = fn("exp", sub(mul(slope, angle), middle))
                knee = self.nonzero(get("epsilon", None))
                if push is None and knee is None and "oneway" not in (f.lower() for f in model.flags):
                    current = mul(g, volts) if limit is None else mul(limit, fn("tanh", div(mul(g, volts), limit)))
                else:
                    current = iif(op2("<", volts, ZERO),
                                  neg(_quadratic_knee(sub(neg(volts), push or ZERO), g, knee or ZERO, limit)),
                                  ZERO)
                    current = add(current, mul(GMIN, volts))
                self.behave(a, b, "I", current)
                return
        size = self.guess(half)
        if not smooth and (size is None or size >= 0):
            control = "%s %s" % (drive[1], drive[2])
            flag = " on" if start_on else ""
            if limit is None and push is None:
                own = self.elem + "_m"
                while own in self.scope.models:
                    own += "_"
                self.emit("S%s %s %s %s %s%s" % (self.elem[1:], a, b, control, own, flag),
                          ".model %s sw(vt=%s vh=%s ron=%s roff=%s)" % (own, brace(centre), brace(half), brace(ron), brace(roff)))
                return
            self.note("switch with Ilimit or Vser", "SW model %s" % model.name, "S and B source")
            state = self.latch(control, centre, half, start_on)
            g = add(div(ONE, roff), mul(state, sub(div(ONE, ron), div(ONE, roff))))
            current = mul(g, add(volts, push or ZERO))
        else:
            self.note("smooth switch", "%s model %s" % (model.mtype, model.name), "B source")
            z = clamp(div(sub(drive, centre), half if smooth else fn("abs", half)), num(-1), ONE)
            shape = sub(mul(num(0.75), z), mul(num(0.25), z, z, z))
            g = fn("exp", neg(add(middle, mul(fn("ln", div(ron, roff)), shape))))
            current = mul(g, volts)
            if push is not None:
                total = add(volts, push)
                current = iif(op2("<", total, ZERO), mul(g, total), div(total, roff))
        if limit is not None:
            current = clamp(current, neg(limit), limit)
        self.behave(a, b, "I", current)

    def latch(self, control: str, centre: Node, half: Node, start_on: bool) -> Node:
        """Return a 0 to 1 voltage that switches with hysteresis."""
        name = self.fresh("k")
        self.emit("V%s %s_1 0 1" % (name, name),
                  "S%s %s_1 %s %s %s_m%s" % (name, name, name, control, name, " on" if start_on else ""),
                  "R%s %s 0 1k" % (name, name),
                  ".model %s_m sw(vt=%s vh=%s ron=1m roff=1e12)" % (name, brace(centre), brace(half)))
        return ("v", name, "0")

    def nonzero(self, node: Optional[Node]) -> Optional[Node]:
        return None if node is None or self.const(node) == 0 else node

    def guess(self, node: Node) -> Optional[float]:
        """Evaluate with the default values of the subcircuit parameters."""
        def change(item: Node) -> Optional[Node]:
            if item[0] == "id":
                return self.scope.const.get(item[1]) or self.scope.default.get(item[1])
            return None

        result = rebuild(node, change)
        return result[1] if result[0] == "n" else None

    def do_a(self, text: str) -> None:
        model = self.scope.models.get(text.split()[-1].lower())
        if model is not None and model.mtype.lower() in CODE_MODELS:
            self.code_model(text, model)
            return
        if model is not None and model.mtype == "VSWITCH":  # IsSpice writes an A before the name of such a switch
            self.do_s(text)
            return
        flags = r"(?i)(?<=\s)(linear|asym|noiseless)(?=\s|$)"
        words, keys = self.split(re.sub(flags, "", text))
        keys.update((w.lower(), "1") for w in re.findall(flags, text))
        if len(words) < 10:
            raise Unsupported("A-device without 8 nodes")
        kind = words[9].lower()
        nodes = [node_name(n) for n in words[1:9]]
        table_ = {"ota": self.ota, "varistor": self.varistor, "schmitt": self.schmitt, "dflop": self.dflop,
                  "srflop": self.srflop, "modulator": self.modulator, "samplehold": self.samplehold}
        if kind in _GATES:
            table_[kind] = lambda n, k: self.gate(kind, n, k)
        if kind not in table_:
            raise Unsupported("A-device %s" % words[9])
        curve = next((w for w in words[10:] if w.lower().startswith("table(") and kind == "varistor"), "")
        if curve:
            words.remove(curve)
            keys["table"] = curve[6:].rstrip(")")
        self.extras(text, words[10:], keys, _A_KEYS)
        self.note("A-device " + kind.upper(), text, "behavioural circuit")
        table_[kind](nodes, keys)

    def option(self, keys: Dict[str, str], name: str, default: Node) -> Node:
        return self.expr(keys[name]) if keys.get(name) else default

    def levels(self, keys: Dict[str, str]) -> Tuple[Node, Node, Node]:
        """Return high level, low level and input threshold."""
        high, low = self.option(keys, "vhigh", ONE), self.option(keys, "vlow", ZERO)
        middle = mul(num(0.5), add(high, low))
        return high, low, self.option(keys, "ref", middle)

    def step(self, volts: Node, level: Node) -> Node:
        """A 0 to 1 decision with a finite slope, so that the solver can follow it."""
        return clamp(add(num(0.5), mul(num(1e4), sub(volts, level))), ZERO, ONE)

    def gate(self, kind: str, nodes: List[str], keys: Dict[str, str]) -> None:
        com = nodes[7]
        level = self.levels(keys)[2]
        bits = [self.step(("v", n, com), level) for n in nodes[:5] if n != com]
        if kind == "xor":
            total = add(*bits) if bits else ZERO
            state = fn("abs", sub(*bits)) if len(bits) == 2 else fmax(sub(ONE, fn("abs", sub(total, ONE))), ZERO)
        else:
            state = bits[0] if bits else num(1 if kind == "and" else 0)
            for bit in bits[1:]:
                state = fmin(state, bit) if kind == "and" else fmax(state, bit)
        if kind == "inv":
            nodes = nodes[:5] + [nodes[6], nodes[5], com]
        self.drive(nodes, keys, state)

    def schmitt(self, nodes: List[str], keys: Dict[str, str]) -> None:
        level, half = self.option(keys, "vt", self.levels(keys)[2]), self.option(keys, "vh", ZERO)
        if self.guess(half) == 0:
            self.drive(nodes, keys, self.step(("v", nodes[0], nodes[1]), level))
        else:
            self.drive(nodes, keys, self.latch("%s %s" % (nodes[0], nodes[1]), level, half, self.initial(keys)))

    def initial(self, keys: Dict[str, str]) -> bool:
        """LTspice compares the initial state with the threshold of the inputs."""
        if not keys.get("ic"):
            return False
        return (self.guess(self.expr(keys["ic"])) or 0) > (self.guess(self.levels(keys)[2]) or 0)

    def srflop(self, nodes: List[str], keys: Dict[str, str]) -> None:
        level, com = self.levels(keys)[2], nodes[7]
        high = lambda n: op2(">", ("v", n, com), level) if n != com else ZERO
        start = self.initial(keys)
        control = self.hoist(self.at_start(num(1 if start else -1), iif(high(nodes[1]), num(-1), iif(high(nodes[0]), ONE, ZERO))))
        soft = self.fresh("s")
        self.emit("R%s %s %s 1k" % (soft, control, soft), "C%s %s 0 1p" % (soft, soft))
        self.drive(nodes, keys, self.latch(soft + " 0", ZERO, num(0.5), start))

    @staticmethod
    def at_start(first: Node, later: Node) -> Node:
        """In the operating point a flip-flop of LTspice has its initial state. Set, reset, preset and clear work after it."""
        return iif(op2("<=", ("id", "time"), ZERO), first, later)

    def dflop(self, nodes: List[str], keys: Dict[str, str]) -> None:
        level, com = self.levels(keys)[2], nodes[7]
        bit = lambda n: self.step(("v", n, com), level) if n != com else ZERO
        clear = bit(nodes[4])
        data = bit(nodes[0]) if nodes[0] != com else ONE  # an open D is high: such a flip-flop makes one pulse per edge
        inputs = [data, bit(nodes[2])] + [self.at_start(ZERO, n) if n != ZERO else n for n in (fmin(bit(nodes[3]), sub(ONE, clear)), clear)]
        analog = [self.hoist(n) for n in inputs]
        name = self.fresh("f")
        digital = " ".join("%s_i%d" % (name, i) for i in range(4))
        self.sample(name, analog, digital)
        self.emit("A%s_f %s %s_q %s_n %s_f" % (name, digital, name, name, name),
                  ".model %s_f d_dff(clk_delay=1e-12 set_delay=1e-12 reset_delay=1e-12 ic=%d)" % (name, self.initial(keys)))
        self.leave(name, name + "_q", keys)
        self.drive(nodes, keys, ("v", name, "0"), True)

    def sample(self, name: str, analog: List[str], digital: str, level: float = 0.5) -> None:
        """Take 0 to 1 voltages into the digital part of ngspice."""
        self.emit("A%s_a [%s] [%s] %s_a" % (name, " ".join(analog), digital, name),
                  ".model %s_a adc_bridge(in_low=%s in_high=%s rise_delay=1e-12 fall_delay=1e-12)" % (name, fmt(level), fmt(level)))

    def leave(self, name: str, bit: str, keys: Dict[str, str]) -> None:
        """Bring a digital node to the 0 to 1 voltage of the node with this name, with Td and with a rise and a fall time below 1 µs.

        In LTspice a pulse that is shorter than Td does not come out.
        """
        wait = self.opt(keys, "td")
        if wait is not None:
            if is_dynamic(wait):
                raise Unsupported("delay time is not constant")
            self.emit("A%s_b %s %s_o %s_b" % (name, bit, name, name),
                      ".model %s_b d_buffer(rise_delay=%s fall_delay=%s inertial_delay=true)" % (name, brace(wait), brace(wait)))
            bit = name + "_o"
        rise, fall = self.edges(keys)
        if rise is None or fall is None or self.slow(rise, fall):
            rise = fall = num(1e-10)
        self.emit("A%s_d [%s] [%s] %s_d" % (name, bit, name, name),
                  ".model %s_d dac_bridge(out_low=0 out_high=1 out_undef=0 t_rise=%s t_fall=%s)"
                  % (name, brace(fmax(rise, num(1e-12))), brace(fmax(fall, num(1e-12)))))

    def drive(self, nodes: List[str], keys: Dict[str, str], state: Node, timed: bool = False) -> None:
        """Turn a 0 to 1 state into the two output pins with timing and impedance. A timed state comes from leave()."""
        com = nodes[7]
        if nodes[5] == com and nodes[6] == com:
            return
        rise, fall = self.edges(keys)
        slow = self.slow(rise, fall)
        if not timed and self.opt(keys, "td") is not None:
            source, name = self.hoist(state), self.fresh("d")
            # In the operating point the gates of a ring are exactly between 0 and 1. The level depends on the number of the part,
            # so that the ring starts with one edge, and rounding does not decide.
            self.sample(name, [source], name + "_i", 0.6 if int(re.search(r"\d*$", self.elem).group() or 0) % 2 else 0.4)
            self.leave(name, name + "_i", keys)
            # gates in a ring have no digital operating point
            state = iif(op2("<=", ("id", "time"), ZERO), ("v", source, "0"), ("v", name, "0"))
        elif not timed and rise is not None and fall is not None and not slow:
            source, name = self.hoist(state), self.fresh("r")
            self.emit("A%s %s %s %s_m" % (name, source, name, name),
                      ".model %s_m slew(rise_slope=%s fall_slope=%s)" % (name, brace(div(ONE, rise)), brace(div(ONE, fall))))
            state = ("v", name, "0")
        high, low, _ = self.levels(keys)
        rout = self.option(keys, "rout", ONE)
        up, down = self.option(keys, "rhigh", rout), self.option(keys, "rlow", rout)
        tau, cout = self.opt(keys, "tau"), self.opt(keys, "cout")
        for tag, node, bit in (("q", nodes[6], state), ("n", nodes[5], sub(ONE, state))):
            if node == com:
                continue
            level = add(low, mul(sub(high, low), bit))
            if rise is not None and fall is not None:
                self.ramp(node, com, tag, level, fn("abs", sub(high, low)), rise, fall, slow)
                if any(k in keys for k in ("rout", "rhigh", "rlow")):
                    g = add(div(ONE, down), mul(bit, sub(div(ONE, up), div(ONE, down))))
                    self.behave(node, com, "I", mul(g, ("v", node, com)), "_r" + tag)
                continue
            if up == down and self.guess(up) != 0:
                inner = "%s_%s" % (self.elem, tag)
                self.behave(inner, com, "V", level, "_" + tag)
                self.emit("R%s %s %s %s" % (inner, inner, node, brace(up)))
            else:
                g = add(div(ONE, down), mul(bit, sub(div(ONE, up), div(ONE, down))))
                self.behave(node, com, "I", mul(g, sub(("v", node, com), level)), "_" + tag)
            if tau is not None:
                size = mul(num(0.5), tau, add(div(ONE, up), div(ONE, down)))
                self.emit("C%s_t%s %s %s %s" % (self.elem, tag, node, com, brace(size)))
            if cout is not None:
                self.emit("C%s_c%s %s %s %s" % (self.elem, tag, node, com, brace(cout)))

    def edges(self, keys: Dict[str, str]) -> Tuple[Optional[Node], Optional[Node]]:
        rise, fall = self.opt(keys, "trise"), self.opt(keys, "tfall")
        return rise or fall, fall or rise

    def slow(self, rise: Optional[Node], fall: Optional[Node]) -> bool:
        return rise is not None and fall is not None and max(self.guess(rise) or 0, self.guess(fall) or 0) >= 1e-6

    def ramp(self, node: str, com: str, tag: str, level: Node, span: Node, rise: Node, fall: Node, slow: bool) -> None:
        """Drive an output that has a rise and a fall time, as LTspice does (measured with LTspice 26).

        A current of 100 nF * span / time charges 100 nF at the pin, so a slow output is a weak one. In the last 5 % the
        source is a resistor. LTspice puts Rout from the pin to the common terminal and does not use Cout.
        """
        inner = "%s_%s" % (self.elem, tag)
        if not slow:
            self.behave(inner, com, "V", level, "_" + tag)
            self.emit("R%s %s %s 1" % (inner, inner, node))
            return
        size = num(1e-7)
        up, down = div(mul(size, span), rise), div(mul(size, span), fall)
        ohms = div(mul(num(1e6), rise, fall), add(rise, fall))
        load: Node = ("i", "i", "v" + inner)
        # the limit is a large resistor: a solver that starts from any current finds the only solution
        over = add(fmax(sub(load, up), ZERO), fmin(add(load, down), ZERO))
        self.behave(inner, com, "V", sub(level, mul(num(1e5), ohms, over)), "_" + tag)
        self.emit("V%s %s %s_r 0" % (inner, inner, inner), "R%s %s_r %s %s" % (inner, inner, node, brace(ohms)),
                  "C%s %s %s %s" % (inner, node, com, brace(size)))

    def ota(self, nodes: List[str], keys: Dict[str, str]) -> None:
        com = nodes[7]
        x: Node = add(("v", nodes[1], nodes[0]) if nodes[0] != nodes[1] else ZERO, self.option(keys, "ref", ZERO))
        if nodes[2] != nodes[3]:
            x = mul(x, ("v", nodes[2], nodes[3]))
        signal = mul(self.option(keys, "g", num(1e-5)), x)
        if "linear" not in keys:
            limit = self.option(keys, "iout", self.option(keys, "isrc", num(1e-5)))
            top, low = self.option(keys, "isource", limit), self.option(keys, "isink", neg(limit))
            if "asym" in keys:
                low = fn("abs", low)
                signal = iif(op2(">", x, ZERO), mul(top, fn("tanh", div(signal, top))), mul(low, fn("tanh", div(signal, low))))
            else:
                centre, half = mul(num(0.5), add(top, low)), mul(num(0.5), sub(top, low))
                signal = add(centre, mul(half, fn("tanh", div(signal, half))))
        rclamp, eps = self.option(keys, "rclamp", ONE), self.option(keys, "epsilon", ZERO)
        high, low = self.option(keys, "vhigh", num(2)), self.option(keys, "vlow", ZERO)
        for tag, node in (("q", nodes[6]), ("n", nodes[5])):
            if node == com:
                continue
            volts: Node = ("v", node, com)
            total = signal
            for bound, over in ((high, sub(volts, high)), (low, sub(low, volts))):
                size = self.guess(bound)
                if size is None or abs(size) < 1e30:
                    knee = _quadratic_knee(over, div(ONE, rclamp), eps, None)
                    total = sub(total, knee) if bound is high else add(total, knee)
            self.behave(com, node, "I", total, "_" + tag)
            for letter, part in (("R", self.option(keys, "rout", num(1e12))), ("C", self.opt(keys, "cout"))):
                if part is not None:
                    self.emit("%s%s_%s %s %s %s" % (letter, self.elem, tag, node, com, brace(part)))
        if any(k in keys for k in ("en", "enk", "in", "ink", "incm", "incmk")):
            self.note("OTA noise", "en in", "", "approx")

    def varistor(self, nodes: List[str], keys: Dict[str, str]) -> None:
        a, com = nodes[6], nodes[7]
        volts: Node = ("v", a, com)
        limit = fn("abs", ("v", nodes[0], nodes[1]))
        if keys.get("table"):
            limit = table(limit, self.points(keys["table"]))
        g = div(ONE, self.option(keys, "rclamp", ONE))
        self.behave(a, com, "I", mul(g, sub(fmax(sub(volts, limit), ZERO), fmax(sub(neg(volts), limit), ZERO))))

    def modulator(self, nodes: List[str], keys: Dict[str, str]) -> None:
        com = nodes[7]
        mark, space = self.option(keys, "mark", ONE), self.option(keys, "space", ZERO)
        speed = add(space, mul(("v", nodes[0], com) if nodes[0] != com else ZERO, sub(mark, space)))
        phase = ("v", self.integral(speed, ZERO), "0")
        size: Node = ("v", nodes[1], com) if nodes[1] != com else ONE
        wave = mul(size, fn("sin", mul(num(2 * math.pi), phase)))
        for tag, node, sign in (("q", nodes[6], ONE), ("n", nodes[5], num(-1))):
            if node != com:
                self.behave("%s_%s" % (self.elem, tag), com, "V", mul(sign, wave), "_" + tag)
                self.emit("R%s_%s %s_%s %s %s" % (self.elem, tag, self.elem, tag, node, brace(self.option(keys, "rout", ONE))))

    def samplehold(self, nodes: List[str], keys: Dict[str, str]) -> None:
        """The output follows the input while S/H is high, or it takes the input at each rising edge of CLK."""
        clock, follow, out, com = nodes[2], nodes[3], nodes[6], nodes[7]
        edge = clock not in (com, "0")
        if edge and follow not in (com, "0"):
            raise Unsupported("SAMPLEHOLD with CLK and S/H")
        level, start = self.option(keys, "ref", num(0.5)), self.option(keys, "ic", ZERO)

        def keep(source: str, plus: str, minus: str, limit: Node) -> str:
            """A capacitor that follows the source while V(plus,minus) is above the limit. It starts with the value ic."""
            name = self.fresh("w")
            self.emit("S%s %s %s %s %s %s_m" % (name, source, name, plus, minus, name), ".model %s_m sw(vt=%s vh=0 ron=1 roff=1e15)" % (name, brace(limit)),
                      "C%s %s 0 100p" % (name, name), "B%s %s 0 I=(time<=0)?(1e-6*(v(%s)-%s)):0" % (name, name, name, self.write(start)))
            return name

        value = source = self.hoist(("v", nodes[0], nodes[1]))
        if edge:
            before = self.hoist(("v", keep(source, com, clock, mul(num(-1), level)), "0"))
            state: Node = ("v", keep(before, clock, com, level), "0")
        else:
            state = iif(op2(">", ("v", follow, com), level), ("v", value, "0"), ("v", keep(source, follow, com, level), "0"))
        inside = clamp(state, self.option(keys, "vlow", num(-10)), self.option(keys, "vhigh", num(10)))
        inner = self.elem + "_q"
        self.behave(inner, com, "V", add(inside, mul(num(1e-3), sub(state, inside))), "_q")
        self.emit("R%s %s %s %s" % (inner, inner, out, brace(self.option(keys, "rout", num(1000)))))
        if keys.get("cout"):
            self.emit("C%s %s %s %s" % (inner, out, com, brace(self.option(keys, "cout", ZERO))))

    @staticmethod
    def pchannel(model: Model) -> bool:
        return "pchan" in [f.lower() for f in model.flags] or "pchan" in model.params

    def square_law(self, model: Model) -> bool:
        """True for a VDMOS without a subthreshold region and without a variable gate-drain charge."""
        if model.mtype != "VDMOS" or set(model.params) - _SQUARE - set(NOTES):
            return False
        value = lambda key, other: self.guess(self.expr(model.params[key])) if model.params.get(key) else other
        strength, most = value("kp", 1.0), value("cgdmax", 0.0)
        soft, leak = value("ksubthres", 0.0), value("subthres", 0.0)
        if None in (strength, most, soft, leak):
            return False
        return most == 0 and soft < 0.01 and leak <= 5e-6 * strength and value("mtriode", 1.0) == 1

    def square_model(self, model: Model) -> None:
        """Write a VDMOS as a level 1 MOSFET and a body diode."""
        params, name = model.params, safe_name(model.name)
        pick = lambda pairs: "".join(" %s=%s" % (new, brace(self.expr(params[old]))) for old, new in pairs if params.get(old))
        channel = pick((("vto", "vto"), ("lambda", "lambda"), ("rd", "rd"), ("rs", "rs"), ("cgs", "cgso"), ("tnom", "tnom")))
        self.emit(".model %s %s(level=1 kp=%s%s is=0)"
                  % (name, "PMOS" if self.pchannel(model) else "NMOS", brace(self.expr(params.get("kp") or "1")), channel))
        none = self.guess(self.expr(params.get("is") or "1e-14")) == 0
        body = pick([("rb", "rs")] + [(k, k) for k in ("n", "bv", "ibv", "nbv", "cjo", "vj", "m", "tt", "eg", "xti", "fc", "tnom") if not none or k not in ("n", "bv", "ibv", "nbv")])
        if params.get("bv") and not none:
            body += "".join(" %s=%s" % (k, v) for k, v in (("ibv", "1e-10"), ("nbv", "1")) if not params.get(k))
        self.emit(".model %s_body D(is=%s%s)" % (name, "1e-30 n=200" if none else brace(self.expr(params.get("is") or "1e-14")), body))
        small = [k for k in ("subthres", "ksubthres") if params.get(k)]
        if small:
            self.note("VDMOS subthres", ".model %s: %s" % (model.name, " ".join(small)), "no subthreshold current", "approx")
        self.note("VDMOS square law", ".model %s VDMOS" % model.name, "level 1 MOSFET and body diode", "exact")

    def model(self, model: Model) -> None:
        """Write a .model line for a device that ngspice has."""
        kind = {"RES": "R", "CAP": "C", "IND": "L", "LPNP": "PNP"}.get(model.mtype, model.mtype)
        shown = ".model %s %s" % (model.name, model.mtype)
        params = dict(model.params)
        params.pop("t_abs", None)  # the lines of the devices have it
        if kind in ("SW", "VSWITCH", "ISWITCH") or kind == "D" and _IDEAL & set(params):
            return
        if model.mtype == "LPNP":
            params.setdefault("subs", "-1")
        if self.square_law(model):
            self.square_model(model)
            return
        level = params.get("level")
        if kind == "D" and params.get("bv"):
            params.setdefault("ibv", "1e-10")
            params.setdefault("nbv", "1")
        if kind == "D" and params.get("ikf") and self.guess(self.expr(params["ikf"])) != 0:
            self.note("diode IKF", shown + ": ikf", "ngspice uses its own high-current formula, up to 0.48*n*Vt more voltage", "approx")
        flags = ""
        if kind == "D":
            self.open_junction(params)
        if kind == "VDMOS":
            flags = self.vdmos(model, params)
        allowed = _MODEL_KEYS.get(kind) or set(params)
        if level and kind in ("NMOS", "PMOS") and (number(level) or 0) > 6:
            if number(level) in (8, 49):  # LTspice has BSIM3v3.3 for every version number. The code of ngspice for 3.1 can stop at a wrong point.
                params["version"] = "3.3"
            allowed = set(params)
        used = {"NMOS": {"l", "w"}, "PMOS": {"l", "w"}, "C": {"c"}, "L": {"l"}}.get(kind, set())
        lost = sorted(k for k in params if k not in allowed and k not in NOTES and k not in used)
        if lost:
            self.note("model parameter", shown + ": " + " ".join(lost), "", "approx")
        body = "".join(" %s=%s" % (k, brace(self.expr(v))) for k, v in params.items() if k in allowed and v)
        self.emit(".model %s %s(%s)" % (safe_name(model.name), kind, (flags + body).strip()))

    def open_junction(self, params: Dict[str, str]) -> None:
        """Keep a junction without a saturation current open. ngspice takes at least 1e-28 A, and that conducts from 1.6 V. For its breakdown, see breakdown()."""
        if params.get("is") and self.guess(self.expr(params["is"])) == 0:
            params["is"], params["n"] = "1e-30", "200"
            for key in ("bv", "ibv", "nbv"):
                params.pop(key, None)

    def breakdown(self, name: str, a: str, k: str, model: Model, size: str) -> None:
        """Write the breakdown of a diode without a saturation current as a second diode and a source. In LTspice such a diode has it, and a VDMOS does not."""
        params = model.params
        if not params.get("bv") or self.guess(self.expr(params.get("is") or "1e-14")) != 0:
            return
        slope, start = self.expr(params.get("nbv") or "1"), self.expr(params.get("ibv") or "1e-10")
        drop = mul(num(0.0258649), slope, fn("ln", add(ONE, div(start, num(1e-14)))))
        self.emit("D%s_z %s %s_z %s_z%s" % (name, k, name, name, size), "V%s_z %s_z %s %s" % (name, name, a, brace(sub(self.expr(params["bv"]), drop))),
                  ".model %s_z D(is=1e-14 n=%s eg=%s xti=0%s)" % (name, brace(slope), brace(drop), " rs=" + brace(self.expr(params["rs"])) if params.get("rs") else ""))

    def vdmos(self, model: Model, params: Dict[str, str]) -> str:
        """Set the LTspice defaults of VDMOS parameters."""
        shown = ".model %s VDMOS" % model.name
        channel = "pchan" if "pchan" in [f.lower() for f in model.flags] else "nchan"
        params.pop("pchan", None)
        params.pop("nchan", None)
        params.setdefault("kp", "1")
        params.setdefault("vto", "0")
        if "cgdmax" not in params:
            params["cgdmax"] = params["cgdmin"] = "0"
        for key, value in (("cgdmin", "0"), ("cgs", "0"), ("cjo", "0"), ("vj", "1")):
            params.setdefault(key, value)
        self.open_junction(params)
        power = (number(params["cgs"]) or 0) > 1e-10
        least = 0.03 if power else 0.01
        if "ksubthres" not in params:
            soft = least
            if "subthres" in params:
                level = self.guess(self.expr(params["subthres"])) or 0
                strength = self.guess(self.expr(params["kp"])) or 1
                ratio = level / strength
                if ratio > 5e-6:
                    points = [(math.log(r), math.log(k)) for r, k in _LAW_KS]
                    soft = math.exp(_interpolate(math.log(ratio), points))
                    soft = max(soft, least)
                self.note("VDMOS subthres", shown, "ksubthres=%.4g" % soft, "approx")
            else:
                self.note("VDMOS threshold", "no subthreshold current", "ksubthres=%.4g, smaller values overflow exp" % soft, "approx")
            params["ksubthres"] = "%.4g" % soft
        elif (self.guess(self.expr(params["ksubthres"])) or least) < 0.01:
            self.note("VDMOS threshold", "ksubthres=" + params["ksubthres"], "ksubthres=0.01, smaller values overflow exp", "approx")
            params["ksubthres"] = "0.01"
        params.pop("subthres", None)
        return channel


_A_KEYS = {"vhigh", "vlow", "ref", "vt", "vh", "trise", "tfall", "td", "tau", "cout", "rout", "rhigh", "rlow", "ic", "g", "iout",
           "isource", "isrc", "isink", "asym", "linear", "rclamp", "epsilon", "en", "enk", "in", "ink", "incm", "incmk", "mark", "space",
           "tripdt", "tripdv", "temp", "noiseless", "table"}
_MOS = """level vto vt0 kp gamma phi lambda rd rs cbd cbs is pb cgso cgdo cgbo rsh cj mj cjsw mjsw js tox ld u0 uo fc nsub tpg nss tnom
kf af nlev gdsnoi xl wd xw delvto delvt0 vmax xj nfs xd alpha eta delta theta kappa ucrit uexp utra neff"""
_BJT = """subs tnom tref is ibe ibc bf nf vaf va ikf ik ise c2 ne br nr var vb ikr isc c4 nc rb irb rbm re rc cje vje pe mje me tf xtf vtf
itf ptf cjc vjc pc mjc mc xcjc tr cjs csub ccs vjs ps mjs ms xtb eg xti fc kf af iss ns rco vo gamma qco tlev tlevc trb1 trb2 trc1 trc2 tre1
tre2 trm1 trm2 nkf nk ctc cte cts quasimod vg cn d level"""
_JFET = "vt0 vto beta lambda rd rs cgs cgd pb is n fc b tnom tcv vtotc bex betatce xti eg kf af nlev gdsnoi level"
_MODEL_KEYS: Dict[str, Set[str]] = {
    "D": set("""level is js jsw isw tnom tref rs trs trs1 trs2 n ns tt ttt1 ttt2 cjo cj0 cj vj pb m mj tm1 tm2 cjp cjsw php vjsw mjsw
ikf ik ikr nbv nz area pj tlev tlevc eg gap1 gap2 xti cta ctc ctp tpb tvj tphp kf af fc fcs bv vb vrb var ibv ib tcv tbv1 isr nr""".split()),
    "NPN": set(_BJT.split()), "PNP": set(_BJT.split()), "NMOS": set(_MOS.split()), "PMOS": set(_MOS.split()),
    "NJF": set(_JFET.split()), "PJF": set(_JFET.split()),
    "VDMOS": set("""vto vth0 kp phi lambda theta rd rs rg tnom kf af rq vq mtriode tcvth vtotc mu bex texp0 texp1 trd1 trd2 trg1 trg2 trs1
trs2 trb1 trb2 subshift ksubthres tksubthres1 tksubthres2 bv ibv nbv rds rb n tt eg xti is vj cjo m fc cgdmin cgdmax a cgs""".split()),
    "R": set("rsh narrow dw short dlr tc1 tc1r tc2 tc2r tce defw w l kf af tnom r res lf wf ef".split()),
    "C": set("cap cj cox cjsw capsw defw w defl l narrow short del tc1 tc2 tnom di thick".split()),
    "L": set("ind tc1 tc2 tnom csect dia length nt mu".split()),
    "CSW": set("it ih ron roff".split()), "LTRA": set("r l g c len rel abs".split()),
    "URC": set("k fmax rperl cperl isperl rsperl".split()),
}


def _split_blocks(lines: Sequence[str]) -> Tuple[List[str], List[List[str]], int]:
    """Separate nested subcircuits and remove .control blocks."""
    body: List[str] = []
    blocks: List[List[str]] = []
    depth = control = removed = 0
    for line in lines:
        word = line.split(None, 1)[0].lower() if line.strip() else ""
        if word == ".control":
            control = 1
            removed += 1
        elif word == ".endc":
            control = 0
        elif control or not word:
            continue
        elif word == ".subckt":
            if depth == 0:
                blocks.append([])
            blocks[-1].append(line)
            depth += 1
        elif word == ".ends":
            depth -= 1
            blocks[-1].append(line)
        elif depth:
            blocks[-1].append(line)
        else:
            body.append(line)
    return body, blocks, removed


def _read_functions(line: str, scope: Scope) -> bool:
    match = re.match(r"(?i)\.(?:func|params?)\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*=?\s*(.+)$", line)
    if match:
        names = [n.strip().lower() for n in match.group(2).split(",") if n.strip()]
        scope.funcs[match.group(1).lower()] = (names, match.group(3))
    return bool(match)


def read_params(lines: Iterable[str], scope: Scope) -> Dict[str, str]:
    """Collect .param values and .func bodies."""
    found: Dict[str, str] = {}
    for line in lines:
        word = line.split(None, 1)[0].lower()
        if word in (".param", ".params", ".func") and not _read_functions(line, scope) and word != ".func":
            words, pairs = parse_fields(line)
            if not pairs and len(words) == 3:
                pairs = [(words[1], words[2])]
            found.update((k.lower(), v) for k, v in pairs)
    return found


def _read_models(lines: Iterable[str], scope: Scope) -> List[Tuple[str, Model]]:
    """Collect .model lines, each with its name in LTspice. An AKO model gets the parameters of its base."""
    out: List[Tuple[str, Model]] = []
    for line in lines:
        if line.split(None, 1)[0].lower() != ".model":
            continue
        name, mtype, params, flags, base = parse_model(line)
        if not name:
            continue
        if params.get("t_measured"):
            params.setdefault("tnom", params.pop("t_measured"))
        parent = scope.models.get(scope.model_name(_MODEL_TYPES.get(mtype, ""), base).lower())
        if parent is not None:
            params, mtype, flags = {**parent.params, **params}, mtype or parent.mtype, flags + parent.flags
        letter, own = _MODEL_TYPES.get(mtype, "x"), name
        while own.lower() in scope.models and _MODEL_TYPES.get(scope.models[own.lower()].mtype, "x") != letter:
            own += "_" + letter  # ngspice has one list of names
        scope.names[letter, name.lower()] = own
        scope.models[own.lower()] = model = Model(own, mtype, params, flags)
        out.append((name, model))
    return out


def _calls(lines: Iterable[str], found: Dict[str, Set[str]]) -> None:
    """Record which parameters the X lines give to each subcircuit."""
    for line in lines:
        if line[:1] in "Xx":
            words, pairs = parse_fields(plain_call(line))
            found.setdefault(words[-1].lower(), set()).update(k.lower() for k, _ in pairs)


def in_order(values: Dict[str, Node]) -> List[str]:
    """Sort parameters so that each follows the ones it uses."""
    out: List[str] = []
    state: Dict[str, int] = {}

    def visit(name: str) -> None:
        if name in state:
            return
        state[name] = 1
        for node in walk(values[name]):
            if node[0] == "id" and node[1] in values:
                visit(node[1])
        out.append(name)

    for name in values:
        visit(name)
    return out


def _directive(worker: Translator, line: str) -> None:
    word = line.split(None, 1)[0].lower()
    if word in (".param", ".params", ".func", ".model"):
        return
    if word in (".ic", ".nodeset"):
        pattern = r"(?i)\bv\(\s*([^\s(),]+)\s*\)\s*=?\s*(\{[^}]*\}|[^\s,]+)[\s,]*"
        for node, value in re.findall(pattern, line):
            name, volts = node_name(node), worker.expr(value)
            worker.emit("%s v(%s)=%s" % (word, name, brace(volts)))
            if word == ".ic":
                worker.hold(re.sub(r"\W", "_", name) + "_n", name, "0", volts)
        rest = re.sub(pattern, "", line.split(None, 1)[-1]).strip()
        if rest:
            worker.refuse("initial condition", line, "only V(node)=value is translated: " + rest)
    elif word == ".global":
        worker.emit(".global " + " ".join(node_name(n) for n in line.split()[1:]))
    elif word in ANALYSES:
        worker.note("directive", line, "", "dropped")
    else:
        worker.refuse("directive", line, "no translation for %s" % word)


def _used_words(lines: Iterable[str]) -> Set[str]:
    return {w.lower() for line in lines if line[0] != "." for w in re.split(r"[\s=,]+", line)}


def _translate_level(result: Translation, scope: Scope, where: str, lines: Sequence[str], calls: Dict[str, Set[str]],
                     head: Optional[str]) -> List[str]:
    """Translate one subcircuit, or the top level when head is None."""
    token = _ground_pins.set(frozenset(p.lower() for p in (parse_subckt(head)[1] if head else ())))
    try:
        return _translate_body(result, scope, where, lines, calls, head)
    finally:
        _ground_pins.reset(token)


def _translate_body(result: Translation, scope: Scope, where: str, lines: Sequence[str], calls: Dict[str, Set[str]], head: Optional[str]) -> List[str]:
    scope = Scope(scope)
    body, blocks, removed = _split_blocks(lines)
    worker = Translator(result, scope, where, body)
    if removed:
        worker.note("security", ".control", "", "dropped")
    worker.joined = {node.lower(): joined for node, joined in optional_nodes(head)} if head else {}
    texts = read_params(body, scope)
    name, pins, defaults = parse_subckt(head) if head else ("", [], {})
    formal = {k.lower(): v for k, v in defaults.items()}
    for key in sorted(calls.get(name.lower(), ())) if head else ():
        if key not in formal:
            formal[key] = texts.get(key, key if key in scope.params else "0")
    for key in formal:
        texts.pop(key, None)
    for own in (formal, texts):
        if "temp" in own:
            own[_OWN_TEMP] = own.pop("temp")
    scope.local = set(formal) | set(texts)
    if "temper" in scope.local:
        worker.refuse("parameter", "temper", "ngspice uses this name for the temperature")
    scope.params |= scope.local
    scope.texts.update(texts)
    scope.texts.update(formal)
    for key in scope.local:
        scope.const.pop(key, None)
    _read_models(body, scope)
    values: Dict[str, Node] = {}
    for key, text in list(formal.items()) + list(texts.items()):
        try:
            values[key] = scope.resolve(parse_expr(text)) if text else ZERO
            scope.check(values[key])
            if any(n[0] == "id" and n[1] in ("temp", "temper") for n in walk(values[key])):
                worker.note("temperature in a parameter", "%s=%s" % (key, text), "27", "approx")
            write_param(values[key])
        except Unsupported as error:
            values.pop(key, None)
            if not re.fullmatch(r"[{\"']?[A-Za-z_][\w.\-]*[}\"']?", text):
                worker.refuse("parameter", "%s=%s" % (key, text), str(error))
    first: List[str] = []
    shown: List[str] = []
    order = in_order(values)
    needed = {n[1] for key in formal if key in values for n in walk(values[key]) if n[0] == "id"}
    for key in reversed(order):
        if key in needed and key not in formal:
            formal[key] = ""
            needed |= {n[1] for n in walk(values[key]) if n[0] == "id"}
    for key in order:
        number_ = worker.guess(values[key])
        if number_ is not None:
            scope.default[key] = num(number_)
        if key in formal:
            shown.append("%s=%s" % (param_name(key), brace(values[key])))
            continue
        fixed = scope.value(values[key])
        if fixed is not None:
            scope.const[key] = values[key] = num(fixed)
        first.append(".param %s=%s" % (param_name(key), brace(values[key])))
    for line in body:
        if line[0] == ".":
            try:
                _directive(worker, line)
            except Unsupported as error:
                worker.refuse("directive", line, str(error))
    for block in blocks:
        inner = parse_subckt(block[0])[0]
        worker.emit(*_translate_level(result, scope, where + ":" + inner if where else inner, block[1:-1], calls, block[0]))
    for line in body:
        if line[0] != ".":
            worker.line(line)
    used = _used_words(line for block in [body] + blocks for line in block)
    for given, model in _read_models(body, Scope(scope)):
        if given.lower() in used or head is None:
            _write_model(worker, model)
    text = first + worker.lines
    if head is None:
        return text
    outside, _, _ = _split_blocks(text)
    words = {w for line in outside for w in re.split(r"[\s(),]+", line.lower())}
    for node, joined in optional_nodes(head):
        if node.lower() in words:
            supply = _supply(joined)
            if not supply:
                worker.refuse("optional node", head, "KiSpice does not know the node %s" % joined)
            result.digital |= supply == LOGIC_SUPPLY
            text.append("V_opt_%s %s 0 %s" % (safe_name(node), node_name(node), "{%s}" % supply if supply == LOGIC_SUPPLY else "0"))
    loose = _floating(text, [node_name(p) for p in pins])
    if loose:
        worker.note("floating node", " ".join(loose), "1e12 ohm to ground")
        text += ["Rfloat_%d %s 0 1e+12" % (i, node) for i, node in enumerate(loose, 1)]
    nodes = [node_name(p) for p in pins]
    for i, node in enumerate(nodes):
        if node in nodes[i + 1:]:  # LTspice connects the last one of the pins with the same name, ngspice the first one
            worker.note("two pins with the same name", "pin %d and a later pin have the name %s" % (i + 1, pins[i]), "pin %d has no connection, as in LTspice" % (i + 1), "approx")
            nodes[i] = "%s_open%d" % (node, i + 1)
    top = ".subckt %s %s" % (safe_name(name), " ".join(nodes))
    return [top + (" params: " + " ".join(shown) if shown else "")] + text + [".ends " + safe_name(name)]


def _supply(node: str) -> str:
    """Return "0" or LOGIC_SUPPLY for a global node of the digital parts of PSpice, and "" for another node."""
    if re.fullmatch(r"(?i)\$g_\w*(pwr|vdd|vcc)", node):
        return LOGIC_SUPPLY
    return "0" if re.fullmatch(r"(?i)0|gnd|\$g_\w*(gnd|vss)", node) else ""


def _floating(lines: Sequence[str], pins: Sequence[str]) -> List[str]:
    """Return one node of each group that has no DC path. LTspice connects gmin there."""
    root: Dict[str, str] = {}

    def find(node: str) -> str:
        root.setdefault(node, node)
        while root[node] != node:
            node = root[node]
        return node

    for pin in list(pins) + ["gnd"]:
        root[find(pin.lower())] = find("0")
    depth = 0
    for line in lines:
        words = line.lower().split() or ["*"]
        if words[0] == ".subckt":
            depth += 1
        elif words[0] == ".ends":
            depth -= 1
        if depth or words[0][0] in ".*k+":
            continue
        kind, nodes = words[0][0], words[1:3]
        own = words[0][:2] in ("bd", "bs") and "v(%s)" % ",".join(nodes) in line.lower()
        if kind in "cigf" or (kind == "b" and len(words) > 3 and words[3].startswith("i=") and not own):
            for node in nodes + (words[3:5] if kind == "g" else []):
                find(node)
            continue
        if kind == "m":
            find(words[2])
            nodes = [words[1], words[3]]
        elif kind in "qj":
            nodes = words[1:4]
        elif kind not in "rlvebhdsw":
            nodes = words[1:] + ["0"]
        for node in nodes[1:]:
            root[find(node)] = find(nodes[0])
    loose: Dict[str, str] = {}
    for node in root:
        if find(node) != find("0"):
            loose.setdefault(find(node), node)
    return list(loose.values())


def _write_model(worker: Translator, model: Model) -> None:
    shown = ".model %s %s" % (model.name, model.mtype)
    worker.elem = safe_name(model.name)
    if model.mtype in _LOGIC_MODELS or model.mtype.lower() in CODE_MODELS:
        return  # the part that uses it has a copy
    try:
        if model.mtype not in _MODEL_TYPES:
            raise Unsupported("model type %s" % (model.mtype or "missing"))
        worker.model(model)
    except Unsupported as error:
        worker.refuse("model", shown, str(error))


def needs_device(params: Dict[str, str]) -> bool:
    """Return whether a diode is more than its .model line. do_d() writes the ideal diode of LTspice, and the breakdown of a diode without a saturation current."""
    return bool(_IDEAL & set(params)) or bool(params.get("bv")) and number(params.get("is") or "1") == 0


def translate(defs: Sequence[Definition], globals: Sequence[str] = (), calls: Sequence[str] = ()) -> Translation:
    """Translate definitions for a deck that runs with ngbehavior=ltpsa.

    calls holds the X lines of the deck that uses the result. LTspice lets them
    set any .param of the subcircuit, so those names become formal parameters.
    """
    lines: List[str] = list(globals)
    for definition in defs:
        lines.extend(definition.lines)
    return translate_lines(lines, calls)


def translate_lines(lines: Sequence[str], calls: Sequence[str] = ()) -> Translation:
    """Translate logical lines: elements, directives, models and subcircuits."""
    result = Translation()
    lines = [normalize(line).strip() for line in lines]
    lines = [line for line in lines if line and line[0] not in "*;"]
    found: Dict[str, Set[str]] = {}
    _calls(list(calls) + lines, found)
    scope = Scope()
    for line in lines:
        if line[:7].lower() == ".subckt" and optional_nodes(line):
            name, pins, _ = parse_subckt(line)
            scope.optional[name.lower()] = len(pins), [_supply(joined) for _, joined in optional_nodes(line)]
    result.lines = _translate_level(result, scope, "", lines, found, None)
    return result
