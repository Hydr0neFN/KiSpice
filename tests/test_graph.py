"""The solver for a network of conductances."""

from __future__ import annotations

import random
import threading
import unittest
from typing import Dict, List, Tuple
from unittest import mock

from kispice.kicad.board import Board
from kispice.thermal import graph
from kispice.thermal.copper import CopperError, solve_net
from kispice.thermal.grid import Settings
from kispice.thermal.solve import Cancelled
from tests.test_copper import _pad_fp, _wrap_board, _zone_poly

Edges = List[Tuple[int, int, float]]


def _plane(n: int, seed: int, spread: float) -> Tuple[List[int], Edges]:
    """A plane with holes, a pad on many cells, and long links as tracks make them."""
    rnd = random.Random(seed)
    hole = {(x, y) for x in range(n) for y in range(n) if rnd.random() < 0.2}
    edges: Edges = []
    for y in range(n):
        for x in range(n):
            for a, b in ((x + 1, y), (x, y + 1)):
                if a < n and b < n and (x, y) not in hole and (a, b) not in hole:
                    edges.append((y * n + x, b * n + a, 10.0 ** rnd.uniform(-spread, spread)))
    pad = n * n
    edges += [(pad, rnd.randrange(n * n), 50.0) for _ in range(60)]
    edges += [(rnd.randrange(n * n), rnd.randrange(n * n), 5.0) for _ in range(30)]
    near: Dict[int, List[int]] = {}
    for u, v, _g in edges:
        near.setdefault(u, []).append(v)
        near.setdefault(v, []).append(u)
    seen, todo = {pad}, [pad]
    while todo:
        for v in near[todo.pop()]:
            if v not in seen:
                seen.add(v)
                todo.append(v)
    return sorted(seen), [e for e in edges if e[0] in seen]


class GraphTests(unittest.TestCase):
    def residual(self, nodes: List[int], edges: Edges, amps: Dict[int, float]) -> float:
        island = graph.Island(nodes, edges)
        volts = dict(zip(nodes, island.solve(amps, 1e-9)))
        left = {n: -amps.get(n, 0.0) for n in nodes}
        for u, v, g in edges:
            i = g * (volts[u] - volts[v])
            left[u] += i
            left[v] -= i
        return max(map(abs, left.values()))

    def test_a_plane_with_holes_pads_and_long_links(self) -> None:
        for spread in (0.0, 1.0, 2.5):
            with self.subTest(spread=spread):
                nodes, edges = _plane(70, 3, spread)
                self.assertLess(self.residual(nodes, edges, {nodes[0]: 1.0, nodes[-1]: -1.0}), 1e-7)

    def test_a_ladder_and_a_tree(self) -> None:
        # The exact removal of nodes solves both without the multigrid.
        ladder = [(k, k + 1, 1.0 + k % 3) for k in range(500)] + [(0, 500, 2.0)]
        tree = [((k - 1) // 2, k, 0.5 + k % 5) for k in range(1, 600)]
        for edges in (ladder, tree):
            nodes = sorted({n for e in edges for n in e[:2]})
            self.assertLess(self.residual(nodes, edges, {nodes[3]: 1.0, nodes[-1]: -1.0}), 1e-9)

    def test_two_links_in_parallel(self) -> None:
        volts = graph.Island([7, 9], [(7, 9, 1.0), (9, 7, 3.0)]).solve({7: 2.0, 9: -2.0}, 1e-9)
        self.assertAlmostEqual(volts[0] - volts[1], 0.5)

    def test_no_convergence_is_an_error(self) -> None:
        nodes, edges = _plane(40, 1, 1.0)
        with mock.patch.object(graph, "MOST_STEPS", 2), self.assertRaises(graph.NoConvergence):
            graph.Island(nodes, edges).solve({nodes[0]: 1.0, nodes[-1]: -1.0}, 1e-9)

    def test_no_convergence_of_a_net_is_a_solver_error(self) -> None:
        body = _zone_poly("F.Cu", [(1, 1), (29, 1), (29, 29), (1, 29)]) + _pad_fp("A", "1", 3.0, 3.0, 1.0, 1.0) + _pad_fp("B", "1", 27.0, 27.0, 1.0, 1.0)
        board = _wrap_board(body, w=30.0, h=30.0)
        self.assertIsInstance(board, Board)
        with mock.patch.object(graph, "MOST_STEPS", 1), self.assertRaises(CopperError) as caught:
            solve_net(board, "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5))
        self.assertEqual(caught.exception.kind, "solver")

    def test_cancel(self) -> None:
        nodes, edges = _plane(40, 1, 1.0)
        island = graph.Island(nodes, edges)
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Cancelled):
            island.solve({nodes[0]: 1.0, nodes[-1]: -1.0}, 1e-9, stop)


if __name__ == "__main__":
    unittest.main()
