"""The filled copper of a net on one layer as nodes and links.

Each cell of the raster gives one node for each separate piece of copper in it, so a gap that is
narrower than a cell still keeps the two sides apart.
"""

from __future__ import annotations

from operator import add, and_
from typing import Dict, Iterable, List, Optional, Set, Tuple

from kispice.thermal.raster import Raster, links_face

Pieces = Tuple[int, bytes]  # number of pieces, and for each sample its piece + 1, or 0


def _pieces(cell: bytes, n: int) -> Pieces:
    """Number the connected pieces of one cell with n x n samples."""
    mark = bytearray(n * n)
    count = 0
    for start, filled in enumerate(cell):
        if not filled or mark[start]:
            continue
        count += 1
        mark[start] = count
        todo = [start]
        while todo:
            i = todo.pop()
            c = i % n
            for j, near in ((i - 1, c > 0), (i + 1, c < n - 1), (i - n, i >= n), (i + n, i < n * n - n)):
                if near and cell[j] and not mark[j]:
                    mark[j] = count
                    todo.append(j)
    return count, bytes(mark)


class Plane:
    """Nodes k + piece * cells, where k is the cell. links holds [node, node, width], with the width as a part of the cell side."""

    def __init__(self, ras: Raster) -> None:
        self.ras = ras
        n, nx, ny = ras.n, ras.nx, ras.ny
        self.cells = nx * ny
        self._area: Optional[Dict[int, int]] = None  # for each node the first node of its piece of copper
        self._seen: Set[int] = set()
        self.split: Dict[int, bytes] = {}  # the cells with two pieces or more
        rows = ras.rows
        known: Dict[bytes, Pieces] = {}
        for k, part in enumerate(ras.share()):
            if 0.0 < part < 1.0 - 0.5 / (n * n):
                jc, a = k // nx, k % nx * n
                cell = b"".join([rows[r][a:a + n] for r in range(jc * n, jc * n + n)])
                got = known.get(cell)
                if got is None:
                    got = known[cell] = _pieces(cell, n)
                if got[0] > 1:
                    self.split[k] = got[1]

        self.links: List[Tuple[int, int, float]] = []
        gx, gy = links_face(ras, 1.0)
        last, first = n - 1, n * n - n
        for jc in range(ny):
            both = [0] * nx
            for r in rows[jc * n:jc * n + n]:
                both = list(map(add, both, map(and_, r[last::n], r[n::n] + b"\x00")))
            self._faces(jc * nx, both, 1, gx, [(last + i * n, i * n) for i in range(n)])
            if jc + 1 < ny:
                line = list(map(and_, rows[jc * n + last], rows[jc * n + n]))
                both = line[::n]
                for i in range(1, n):
                    both = list(map(add, both, line[i::n]))
                self._faces(jc * nx, both, nx, gy, [(first + i, i) for i in range(n)])
        self.near: Dict[int, List[int]] = {}  # node -> its links
        for at, (a, b, _w) in enumerate(self.links):
            self.near.setdefault(a, []).append(at)
            self.near.setdefault(b, []).append(at)

    def _faces(self, base: int, both: List[int], step: int, g: List[float], pairs: List[Tuple[int, int]]) -> None:
        """Add the links from one row of cells. both counts the samples of each face that have copper on its two sides."""
        n, split, links = self.ras.n, self.split, self.links
        for k, count in enumerate(both, base):
            if not count:
                continue
            m = k + step
            if k not in split and m not in split:
                links.append((k, m, max(g[k], count / n)))
                continue
            here, there = split.get(k), split.get(m)
            a0 = self._cell(k) if here is None else here
            b0 = self._cell(m) if there is None else there
            found: Dict[Tuple[int, int], int] = {}
            for i, j in pairs:
                if a0[i] and b0[j]:
                    key = (k + (a0[i] - 1) * self.cells, m + (b0[j] - 1) * self.cells)
                    found[key] = found.get(key, 0) + 1
            links.extend((a, b, c / n) for (a, b), c in found.items())

    def _cell(self, k: int) -> bytes:
        n, nx = self.ras.n, self.ras.nx
        jc, a = k // nx, k % nx * n
        return b"".join([self.ras.rows[r][a:a + n] for r in range(jc * n, jc * n + n)])

    def sample(self, sr: int, sc: int) -> Optional[int]:
        """The node of one sample, or None where there is no copper."""
        ras = self.ras
        if not ras.rows[sr][sc]:
            return None
        n = ras.n
        k = sr // n * ras.nx + sc // n
        marks = self.split.get(k)
        return k if marks is None else k + (marks[sr % n * n + sc % n] - 1) * self.cells

    def node(self, x: float, y: float) -> Optional[int]:
        """The node of the copper at a point in mm."""
        ras = self.ras
        sc, sr = int((x - ras.x0) // ras.d), int((y - ras.y0) // ras.d)
        return self.sample(sr, sc) if 0 <= sc < ras.w and 0 <= sr < ras.h else None

    def joined(self, some: Iterable[int], others: Iterable[int]) -> bool:
        """Tell whether a node of the one group and a node of the other are in one piece of copper."""
        if self._area is None:
            self._area = area = {k: k for k in self.near}
            for start in self.near:
                if area[start] != start or start in self._seen:
                    continue
                todo = [start]
                self._seen.add(start)
                while todo:
                    k = todo.pop()
                    area[k] = start
                    for link in self.near[k]:
                        a, b, _w = self.links[link]
                        other = b if a == k else a
                        if other not in self._seen:
                            self._seen.add(other)
                            todo.append(other)
        area = self._area
        return not {area.get(k) for k in some}.isdisjoint({area.get(k, -1) for k in others})

    def middle(self, node: int) -> Tuple[float, float]:
        ras, k = self.ras, node % self.cells
        return ras.x0 + (k % ras.nx + 0.5) * ras.cell, ras.y0 + (k // ras.nx + 0.5) * ras.cell
