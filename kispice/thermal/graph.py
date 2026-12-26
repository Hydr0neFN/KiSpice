"""Solver for a network of conductances with any shape: planes, tracks, vias and pads.

Nodes with one or two links are removed exactly. The rest is solved by conjugate gradients
with an algebraic multigrid (aggregates of about four nodes, K-cycle) as the preconditioner.
"""

from __future__ import annotations

import math
import threading
from operator import add, itemgetter, mul, sub
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from kispice.thermal.solve import Cancelled

DIRECT = 150  # nodes that the Cholesky factor solves
WIDE = 8  # links of a node. A node with more is solved alone
MOST_STEPS = 200
SLACK = 100.0  # a residual up to this many times the tolerance is still a result

Links = List[Dict[int, float]]


class NoConvergence(Exception):
    """The solver did not reach the tolerance."""


def cholesky_factor(mat: List[List[float]]) -> List[List[float]]:
    """Return the rows of the lower Cholesky factor. Row i has i + 1 items."""
    low: List[List[float]] = []
    for i, row in enumerate(mat):
        out: List[float] = []
        for j in range(i):
            other = low[j]
            out.append((row[j] - sum(map(mul, out, other))) / other[j])
        pivot = row[i] - sum(map(mul, out, out))
        if not pivot > 0.0:
            raise NoConvergence("The matrix is not positive definite.")
        out.append(math.sqrt(pivot))
        low.append(out)
    return low


def cholesky_solve(low: List[List[float]], rhs: Sequence[float]) -> List[float]:
    y: List[float] = []
    for row, b in zip(low, rhs):
        y.append((b - sum(map(mul, row, y))) / row[-1])
    for i in range(len(low) - 1, -1, -1):
        row = low[i]
        v = y[i] = y[i] / row[i]
        for k in range(i):
            y[k] -= row[k] * v
    return y


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(map(mul, a, b))


def _pick(index: Sequence[int]) -> Any:
    """itemgetter that returns a sequence also for one index."""
    if len(index) == 1:
        k = index[0]
        return lambda x: (x[k],)
    return itemgetter(*index)


def _pair(links: Links) -> Tuple[List[int], int]:
    """Join each node with its strongest free neighbour. A node without one joins its strongest neighbour."""
    group = [-1] * len(links)
    count = 0
    for u in sorted(range(len(links)), key=lambda i: len(links[i])):
        if group[u] >= 0 or not links[u]:
            continue
        best, g_best, top = -1, 0.0, 0.0
        for v, g in links[u].items():
            top = max(top, g)
            if group[v] < 0 and g > g_best:
                best, g_best = v, g
        if best >= 0 and g_best >= 0.25 * top:
            group[u] = group[best] = count
            count += 1
    for u, near in enumerate(links):
        if group[u] < 0:
            v = max(near, key=lambda k: near[k], default=-1)
            if v >= 0 and group[v] >= 0:
                group[u] = group[v]
            else:
                group[u] = count
                count += 1
    return group, count


def _merge(links: Links, ground: List[float], group: List[int], count: int) -> Tuple[Links, List[float]]:
    out: Links = [{} for _ in range(count)]
    base = [0.0] * count
    for u, near in enumerate(links):
        a = group[u]
        base[a] += ground[u]
        row = out[a]
        for v, g in near.items():
            b = group[v]
            if a != b:
                row[b] = row.get(b, 0.0) + g
    return out, base


class _Level:
    """One matrix. Its nodes are in the order of their colours, so that one colour is one slice."""

    def __init__(self, links: Links, ground: List[float]) -> None:
        n = self.n = len(links)
        colour = [-1] * n
        lists: List[List[int]] = []
        wide: List[int] = []
        for u, near in enumerate(links):
            if len(near) > WIDE:
                wide.append(u)
                continue
            used = {colour[v] for v in near}
            c = 0
            while c in used:
                c += 1
            colour[u] = c
            if c == len(lists):
                lists.append([])
            lists[c].append(u)
        order = [u for part in lists for u in part] + wide
        place = [0] * n
        for k, u in enumerate(order):
            place[u] = k
        self.place = place
        # (start, end, 1 / diagonal, diagonal, [(pick, conductances)])
        self.blocks: List[Tuple[int, int, List[float], List[float], List[Tuple[Any, List[float]]]]] = []
        a = 0
        for part in lists:
            rows = [list(links[u].items()) for u in part]
            slots = []
            for s in range(max(map(len, rows))):
                slots.append((
                    _pick([place[r[s][0]] if s < len(r) else 0 for r in rows]),
                    [r[s][1] if s < len(r) else 0.0 for r in rows],
                ))
            diag = [ground[u] + sum(links[u].values()) for u in part]
            self.blocks.append((a, a + len(part), [1.0 / d for d in diag], diag, slots))
            a += len(part)
        self.alone: List[Tuple[int, float, float, Any, List[float]]] = []
        for k, u in enumerate(wide):
            d = ground[u] + sum(links[u].values())
            self.alone.append((a + k, 1.0 / d, d, _pick([place[v] for v in links[u]]), list(links[u].values())))

    def _block(self, x: List[float], b: List[float], block: Any) -> None:
        i, j, inv, _diag, slots = block
        acc: Any = b[i:j]
        for pick, g in slots:
            acc = map(add, acc, map(mul, g, pick(x)))
        x[i:j] = list(map(mul, acc, inv))

    def forward(self, x: List[float], b: List[float]) -> None:
        for block in self.blocks:
            self._block(x, b, block)
        for i, inv, _d, pick, g in self.alone:
            x[i] = (b[i] + _dot(g, pick(x))) * inv

    def backward(self, x: List[float], b: List[float]) -> None:
        for i, inv, _d, pick, g in reversed(self.alone):
            x[i] = (b[i] + _dot(g, pick(x))) * inv
        for block in reversed(self.blocks):
            self._block(x, b, block)

    def apply(self, x: List[float]) -> List[float]:
        out: List[float] = []
        for i, j, _inv, diag, slots in self.blocks:
            acc: Any = map(mul, diag, x[i:j])
            for pick, g in slots:
                acc = map(sub, acc, map(mul, g, pick(x)))
            out.extend(acc)
        for i, _inv, d, pick, g in self.alone:
            out.append(d * x[i] - _dot(g, pick(x)))
        return out


class Multigrid:
    """The levels of one matrix: links between the nodes, and ground for the links to the node at 0 V."""

    def __init__(self, links: Links, ground: List[float], cancel: Optional[threading.Event] = None) -> None:
        self.levels: List[_Level] = []
        self.up: List[Any] = []  # picks the coarse value of each fine node
        self.group: List[List[int]] = []
        self.size: List[int] = []
        while len(links) > DIRECT:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            level = _Level(links, ground)
            first, n1 = _pair(links)
            mid, mid_ground = _merge(links, ground, first, n1)
            second, n2 = _pair(mid)
            if n2 >= len(links):
                raise NoConvergence("The network does not get smaller.")
            links, ground = _merge(mid, mid_ground, second, n2)
            group = [0] * level.n
            for u, a in enumerate(first):
                group[level.place[u]] = second[a]
            self.levels.append(level)
            self.group.append(group)
            self.up.append(_pick(group))
            self.size.append(n2)
        # The next level numbers its nodes by colour: change the groups to that order.
        for k in range(len(self.levels) - 1):
            place = self.levels[k + 1].place
            self.group[k] = [place[a] for a in self.group[k]]
            self.up[k] = _pick(self.group[k])
        mat = [[0.0] * len(links) for _ in links]
        for u, near in enumerate(links):
            mat[u][u] = ground[u] + sum(near.values())
            for v, g in near.items():
                mat[u][v] = -g
        self.low = cholesky_factor(mat)

    def cycle(self, k: int, b: List[float]) -> List[float]:
        """Approximate solution on level k."""
        if k == len(self.levels):
            return cholesky_solve(self.low, b)
        level = self.levels[k]
        x = [0.0] * level.n
        level.forward(x, b)
        r = map(sub, b, level.apply(x))
        coarse = [0.0] * self.size[k]
        for a, v in zip(self.group[k], r):
            coarse[a] += v
        x = list(map(add, x, self.up[k](self._inner(k + 1, coarse))))
        level.backward(x, b)
        return x

    def _inner(self, k: int, b: List[float]) -> List[float]:
        """One or two steps of conjugate gradients on level k (K-cycle)."""
        c = self.cycle(k, b)
        if k == len(self.levels):
            return c
        level = self.levels[k]
        v = level.apply(c)
        rho = _dot(c, v)
        if not rho > 0.0:
            return c
        alpha = _dot(c, b)
        t = alpha / rho
        r = [p - t * q for p, q in zip(b, v)]
        if _dot(r, r) <= 0.0625 * _dot(b, b):
            return [t * p for p in c]
        d = self.cycle(k, r)
        w = level.apply(d)
        gamma, beta, alpha2 = _dot(d, v), _dot(d, w), _dot(d, r)
        rho2 = beta - gamma * gamma / rho
        if not rho2 > 0.0:
            return [t * p for p in c]
        s, q2 = t - gamma * alpha2 / (rho * rho2), alpha2 / rho2
        return [s * p + q2 * q for p, q in zip(c, d)]

    def solve(self, rhs: Sequence[float], tol: float, cancel: Optional[threading.Event] = None) -> List[float]:
        """Flexible conjugate gradients down to a residual of tol times the norm of rhs. Above SLACK * tol there is no result."""
        if not self.levels:
            return cholesky_solve(self.low, rhs)
        top = self.levels[0]
        b = [0.0] * top.n
        for u, k in enumerate(top.place):
            b[k] = rhs[u]
        x = [0.0] * top.n
        limit = tol * math.sqrt(_dot(b, b))
        r = b
        p: List[float] = []
        ap: List[float] = []
        pap = 1.0
        if limit > 0.0:
            for _step in range(MOST_STEPS):
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                z = self.cycle(0, r)
                if p:
                    beta = -_dot(z, ap) / pap
                    p = [u + beta * v for u, v in zip(z, p)]
                else:
                    p = z
                ap = top.apply(p)
                pap = _dot(p, ap)
                if not pap > 0.0:
                    break
                alpha = _dot(p, r) / pap
                x = [u + alpha * v for u, v in zip(x, p)]
                r = [u - alpha * v for u, v in zip(r, ap)]
                if math.sqrt(_dot(r, r)) <= limit:
                    r = list(map(sub, b, top.apply(x)))  # the true residual: the sum in r can drift
                    if math.sqrt(_dot(r, r)) <= 2.0 * limit:
                        break
                    p = []
            r = list(map(sub, b, top.apply(x)))
            if not math.sqrt(_dot(r, r)) <= SLACK * limit:
                raise NoConvergence("The solver stopped at a residual of %.1e." % (math.sqrt(_dot(r, r)) * tol / limit))
        return [x[k] for k in top.place]


class Island:
    """Solves G V = I for one connected network. Use it again for each set of currents."""

    def __init__(self, nodes: List[int], edges: Sequence[Tuple[int, int, float]], cancel: Optional[threading.Event] = None) -> None:
        self.nodes = nodes
        self.local = {nid: i for i, nid in enumerate(nodes)}
        m = len(nodes)
        adj: Links = [{} for _ in range(m)]
        for u, v, g in edges:
            a, b = self.local[u], self.local[v]
            if a != b and g > 0.0:
                adj[a][b] = adj[a].get(b, 0.0) + g
                adj[b][a] = adj[b].get(a, 0.0) + g
        ref = max(range(m), key=lambda i: len(adj[i]))  # the node at 0 V

        # Exact removal of the nodes with one or two links: (node, neighbour, g, other neighbour or -1, g)
        self._gone: List[Tuple[int, int, float, int, float]] = []
        alive = [True] * m
        alive[ref] = False
        queue = [i for i in range(m) if alive[i] and len(adj[i]) <= 2]
        for v in queue:  # it grows in the loop
            if not alive[v] or not adj[v]:
                continue
            alive[v] = False
            ends = list(adj[v].items())
            adj[v] = {}
            for u, _g in ends:
                del adj[u][v]
            u, g1 = ends[0]
            w, g2 = ends[1] if len(ends) == 2 else (-1, 0.0)
            if w >= 0:
                g = g1 * g2 / (g1 + g2)
                adj[u][w] = adj[u].get(w, 0.0) + g
                adj[w][u] = adj[w].get(u, 0.0) + g
            self._gone.append((v, u, g1, w, g2))
            queue.extend(k for k in (u, w) if k >= 0 and alive[k] and len(adj[k]) <= 2)

        self._free = [i for i in range(m) if alive[i]]
        at = {u: k for k, u in enumerate(self._free)}
        self._grid: Optional[Multigrid] = None
        if self._free:
            links = [{at[v]: g for v, g in adj[u].items() if v != ref} for u in self._free]
            self._grid = Multigrid(links, [adj[u].get(ref, 0.0) for u in self._free], cancel)

    def solve(self, currents: Mapping[int, float], tol: float, cancel: Optional[threading.Event] = None) -> List[float]:
        """Return the voltage of each node. The sum of the currents must be zero."""
        rhs = [0.0] * len(self.nodes)
        for nid, amp in currents.items():
            rhs[self.local[nid]] += amp
        for v, u, g1, w, g2 in self._gone:
            i = rhs[v]
            if i:
                if w < 0:
                    rhs[u] += i
                else:
                    rhs[u] += i * g1 / (g1 + g2)
                    rhs[w] += i * g2 / (g1 + g2)
        volts = [0.0] * len(self.nodes)
        if self._grid is not None:
            for u, x in zip(self._free, self._grid.solve([rhs[u] for u in self._free], tol, cancel)):
                volts[u] = x
        for v, u, g1, w, g2 in reversed(self._gone):
            volts[v] = volts[u] + rhs[v] / g1 if w < 0 else (g1 * volts[u] + g2 * volts[w] + rhs[v]) / (g1 + g2)
        return volts
