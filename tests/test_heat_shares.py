"""Tests for heat shares (kispice.sim.heat_shares and HeatStudy integration)."""

from __future__ import annotations

import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests import ngrun
from kispice import thermal
from kispice.features.heat import _heat_table
from kispice.kicad.board import Board
from kispice.kicad.design import Component, Design, Pin
from kispice.project import Project
from kispice.sim import heat_shares
from kispice.sim.heat import HeatStudy, Loop, PartHeat, WAY
from kispice.thermal.data import Range
from kispice.thermal.grid import Grid, Settings

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"


def _plain_board(parts) -> Board:
    """Return a 40 x 30 mm 2-layer board with plain 2 x 2 mm SMD footprints at given (ref, x, y)."""
    fps = []
    for ref, x, y in parts:
        fps.append(
            f'  (footprint "Test:Part" (layer "F.Cu") (at {x} {y})\n'
            f'    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))\n'
            f'    (pad "1" smd rect (at -0.7 0) (size 0.8 1.2) (layers "F.Cu") (net 1 "VCC"))\n'
            f'    (pad "2" smd rect (at 0.7 0) (size 0.8 1.2) (layers "F.Cu") (net 0 ""))\n'
            f'  )\n'
        )
    text = (
        '(kicad_pcb (version 20221018) (generator pcbnew)\n'
        '  (general (thickness 1.6))\n'
        '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n'
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "core") (thickness 1.53))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
        '  (net 0 "") (net 1 "VCC")\n'
        '  (gr_line (start 0 0) (end 40 0) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 0) (end 40 30) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 30) (end 0 30) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 0 30) (end 0 0) (width 0.1) (layer "Edge.Cuts"))\n'
        + "".join(fps)
        + ')\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "plain.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return Board(path)


def _design(refs) -> Design:
    d = Design(name="test")
    for ref in refs:
        comp = Component(ref=ref, value="")
        d.components[ref] = comp
        comp.pins["1"] = Pin(ref=ref, number="1", name="", type="passive", net="VCC")
    return d


def _by_key(shares):
    out = {}
    for row in shares:
        key = row["ref"] or row["what"]
        out[key] = row["kelvin"]
    return out


class HeatSharesTests(unittest.TestCase):
    def _setup_board(self, specs, powers, paths, extra=None, way=WAY, h=12.0, ambient=25.0):
        board = _plain_board(specs)
        grid = Grid(board, Settings(cell=2.0))
        top = bottom = thermal.h_const(h)
        on_board = [ref for ref, _x, _y in specs]
        watts = {r: powers[r] for r in on_board if powers.get(r)}
        base = thermal.solve(grid.problem(watts, way, extra=extra), top, bottom)
        solver = HeatStudy._linear(grid, base, top, bottom)
        others = {}
        parts = {}
        for ref in on_board:
            p_way, k, _basis = paths[ref]
            own_r = k.high if k else 0.0
            p = PartHeat(ref=ref, power=powers.get(ref, 0.0), source="typed", board=ambient + grid.under(ref, base))
            if p_way == "air":
                if powers.get(ref, 0.0) > 0:
                    own = thermal.respond(solver, [grid.heat({ref: powers[ref]}, way)])[0]
                    others[ref] = max(0.0, grid.under(ref, base) - grid.under(ref, own))
                p.high = max(ambient + own_r * powers.get(ref, 0.0) + others.get(ref, grid.under(ref, base)), p.board)
            else:
                p.high = p.board + own_r * powers.get(ref, 0.0)
            parts[ref] = p
        return grid, base, solver, on_board, others, parts, ambient

    def test_two_parts_match_separate_linear_solves(self) -> None:
        # With frozen h, T_i - T_amb = R_i * P_i + sum_j P_j * u_i(j) + u_i(loss),
        # where each P_j * u_i(j) equals the board rise under i from solving with only part j.
        specs = [("U1", 12, 15), ("Q1", 20, 15)]
        powers = {"U1": 1.2, "Q1": 0.8}
        paths = {
            "U1": ("board", Range(10.0, 10.0, "typed"), "RthJB typed"),
            "Q1": ("board", Range(15.0, 15.0, "typed"), "RthJB typed"),
        }
        grid, base, solver, on_board, others, parts, ambient = self._setup_board(specs, powers, paths)
        done = heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, way=WAY)
        self.assertEqual(done, 2)

        only_u1 = thermal.respond(solver, [grid.heat({"U1": powers["U1"]}, WAY)])[0]
        only_q1 = thermal.respond(solver, [grid.heat({"Q1": powers["Q1"]}, WAY)])[0]

        u1_shares = _by_key(parts["U1"].shares)
        u1_rise = parts["U1"].high - ambient
        # Total shares add up to the rise within 1 %.
        self.assertAlmostEqual(sum(u1_shares.values()), u1_rise, delta=0.01 * u1_rise)
        # Each share matches a separate linear solve with only that part within 1 %.
        exp_u1_self = 10.0 * powers["U1"] + grid.under("U1", only_u1)
        exp_u1_q1 = grid.under("U1", only_q1)
        self.assertAlmostEqual(u1_shares["self"], exp_u1_self, delta=0.01 * exp_u1_self)
        self.assertAlmostEqual(u1_shares["Q1"], exp_u1_q1, delta=0.01 * exp_u1_q1)

        q1_shares = _by_key(parts["Q1"].shares)
        q1_rise = parts["Q1"].high - ambient
        self.assertAlmostEqual(sum(q1_shares.values()), q1_rise, delta=0.01 * q1_rise)
        exp_q1_self = 15.0 * powers["Q1"] + grid.under("Q1", only_q1)
        exp_q1_u1 = grid.under("Q1", only_u1)
        self.assertAlmostEqual(q1_shares["self"], exp_q1_self, delta=0.01 * exp_q1_self)
        self.assertAlmostEqual(q1_shares["U1"], exp_q1_u1, delta=0.01 * exp_q1_u1)

    def test_zero_power_part_has_no_share(self) -> None:
        specs = [("U1", 12, 15), ("R1", 18, 15)]
        powers = {"U1": 1.0, "R1": 0.0}
        paths = {
            "U1": ("board", Range(5.0, 5.0, "typed"), "RthJB typed"),
            "R1": ("board", Range(5.0, 5.0, "typed"), "RthJB typed"),
        }
        grid, _base, solver, on_board, others, parts, ambient = self._setup_board(specs, powers, paths)
        heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, way=WAY)

        u1_shares = _by_key(parts["U1"].shares)
        self.assertNotIn("R1", u1_shares)
        # R1 takes no power, so it has no self share, only U1's heat.
        r1_shares = _by_key(parts["R1"].shares)
        self.assertNotIn("self", r1_shares)
        self.assertIn("U1", r1_shares)
        self.assertAlmostEqual(r1_shares["U1"], parts["R1"].high - ambient, delta=0.01 * (parts["R1"].high - ambient))

    def test_copper_loss_share(self) -> None:
        specs = [("U1", 12, 15), ("Q1", 26, 15)]
        powers = {"U1": 0.6, "Q1": 0.4}
        paths = {
            "U1": ("board", Range(8.0, 8.0, "typed"), "RthJB typed"),
            "Q1": ("board", Range(8.0, 8.0, "typed"), "RthJB typed"),
        }
        extra = {(0, 14.0, 15.0): 0.75}
        grid, _base, solver, on_board, others, parts, ambient = self._setup_board(specs, powers, paths, extra=extra)
        heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, extra=extra, way=WAY)

        only_cu = thermal.respond(solver, [grid.heat({}, WAY, extra=extra)])[0]
        u1_shares = _by_key(parts["U1"].shares)
        exp_cu = grid.under("U1", only_cu)
        self.assertGreater(exp_cu, 0.5)
        self.assertAlmostEqual(u1_shares["copper"], exp_cu, delta=0.01 * exp_cu)
        u1_rise = parts["U1"].high - ambient
        self.assertAlmostEqual(sum(u1_shares.values()), u1_rise, delta=0.01 * u1_rise)

    def test_rthja_part_uses_own_and_others(self) -> None:
        # On a bare FR-4 board with no copper pour, the pad-to-ambient resistance is ~350 K/W.
        # Test both RthJA > R_board (self = RthJA * P) and RthJA < R_board (self = board_own).
        specs = [("U1", 12, 15), ("Q1", 20, 15)]
        powers = {"U1": 0.2, "Q1": 1.0}
        paths = {
            "U1": ("air", Range(500.0, 500.0, "typed"), "RthJA typed"),
            "Q1": ("board", Range(10.0, 10.0, "typed"), "RthJB typed"),
        }
        grid, _base, solver, on_board, others, parts, ambient = self._setup_board(specs, powers, paths)
        heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, way=WAY)

        u1_shares = _by_key(parts["U1"].shares)
        exp_self = 500.0 * 0.2  # RthJA * P = 100.0 K (above pad board rise)
        exp_other = others["U1"]
        self.assertAlmostEqual(u1_shares["self"], exp_self, delta=0.01 * exp_self)
        self.assertAlmostEqual(u1_shares["Q1"], exp_other, delta=0.01 * exp_other)
        u1_rise = parts["U1"].high - ambient
        self.assertAlmostEqual(sum(u1_shares.values()), u1_rise, delta=0.01 * u1_rise)

        paths_low = {
            "U1": ("air", Range(60.0, 60.0, "typed"), "RthJA typed"),
            "Q1": ("board", Range(10.0, 10.0, "typed"), "RthJB typed"),
        }
        grid2, _base2, solver2, on_board2, others2, parts2, ambient2 = self._setup_board(specs, powers, paths_low)
        heat_shares.fill(parts2, paths_low, on_board2, others2, powers, grid2, solver2, way=WAY)
        only_u1 = thermal.respond(solver2, [grid2.heat({"U1": powers["U1"]}, WAY)])[0]
        u1_low = _by_key(parts2["U1"].shares)
        self.assertAlmostEqual(u1_low["self"], grid2.under("U1", only_u1), delta=0.01 * grid2.under("U1", only_u1))
        self.assertAlmostEqual(sum(u1_low.values()), parts2["U1"].high - ambient2, delta=0.01 * (parts2["U1"].high - ambient2))

    def test_body_way_matches_under_pads_reciprocity(self) -> None:
        # When grid.heat() uses "body" and grid.under() uses "pads", the adjoint unit source must be "pads"
        # so that shares still add up to under(ref, base) + R_j * P_i.
        specs = [("U1", 12, 15), ("Q1", 20, 15)]
        powers = {"U1": 1.0, "Q1": 0.7}
        paths = {
            "U1": ("board", Range(5.0, 5.0, "typed"), "RthJB typed"),
            "Q1": ("board", Range(5.0, 5.0, "typed"), "RthJB typed"),
        }
        grid, _base, solver, on_board, others, parts, ambient = self._setup_board(specs, powers, paths, way="body")
        heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, way="body")
        u1_shares = _by_key(parts["U1"].shares)
        u1_rise = parts["U1"].high - ambient
        self.assertAlmostEqual(sum(u1_shares.values()), u1_rise, delta=0.01 * u1_rise)

    def test_limits_to_12_parts_and_5_shares_plus_rest(self) -> None:
        specs = [(f"R{i}", 4 + (i % 7) * 5, 6 + (i // 7) * 8) for i in range(14)]
        powers = {ref: 0.1 + 0.05 * i for i, (ref, _x, _y) in enumerate(specs)}
        paths = {ref: ("board", Range(2.0, 2.0, "typed"), "RthJB typed") for ref, _x, _y in specs}
        grid, _base, solver, on_board, others, parts, ambient = self._setup_board(specs, powers, paths)
        done = heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, way=WAY)
        self.assertEqual(done, heat_shares.MAX_PARTS)
        with_shares = [r for r, p in parts.items() if p.shares]
        self.assertEqual(len(with_shares), 12)
        hottest = max(with_shares, key=lambda r: parts[r].high)
        rows = parts[hottest].shares
        self.assertEqual(len(rows), heat_shares.MAX_SHARES + 1)
        self.assertEqual(rows[-1]["ref"], "")
        self.assertEqual(rows[-1]["what"], "rest")
        rise = parts[hottest].high - ambient
        self.assertAlmostEqual(sum(r["kelvin"] for r in rows), rise, delta=0.01 * rise)

    def test_budget_stops_early_with_note(self) -> None:
        specs = [("U1", 10, 15), ("U2", 20, 15), ("U3", 30, 15)]
        powers = {"U1": 1.0, "U2": 0.9, "U3": 0.8}
        paths = {r: ("board", Range(5.0, 5.0, "typed"), "RthJB typed") for r in powers}
        grid, _base, solver, on_board, others, parts, _ambient = self._setup_board(specs, powers, paths)
        notes = []
        with mock.patch.object(heat_shares.time, "monotonic", side_effect=[0.0, 1.5]):
            done = heat_shares.fill(parts, paths, on_board, others, powers, grid, solver, way=WAY, notes=notes, budget=1.0)
        self.assertEqual(done, 1)
        self.assertTrue(any("time limit" in n for n in notes), notes)

    @unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
    def test_no_shares_when_runaway_or_not_settled(self) -> None:
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(folder), True)
        shutil.copytree(str(EXAMPLE), str(folder / "b"))
        p = Project(folder / "b")
        p.bench["heat"] = {"cell": 2.0, "traces": False, "parts": {"U1": {"power": 1.0, "jb": 5.0}}}
        study = HeatStudy(None, p)  # type: ignore[arg-type]
        grid = study._grid()
        assert grid is not None
        top, bottom = study._faces(grid)
        sources = {ref: bool(grid.source(ref, WAY)) if ref in {r for r in p.design.components if r in grid._parts} else False for ref in p.design.components}
        paths = {ref: study._path(ref, on) for ref, on in sources.items()}
        study.on_board = [r for r, on in sources.items() if on and study._in_air(r) != "standing"]
        power = {"U1": 1.0}
        base = thermal.solve(grid.problem(power, WAY), top, bottom)
        for bad_state in ("runaway", "not settled"):
            with mock.patch.object(heat_shares, "fill") as spy:
                res = study._answer(Loop(bad_state, [300.0], [1.0], 2.0, 3), power, paths, grid, base, top, bottom, {"U1": 300.0})
            spy.assert_not_called()
            self.assertEqual(res.state, bad_state)
            self.assertTrue(all(ph.shares == [] for ph in res.parts.values()))

    def test_cli_shares_table(self) -> None:
        ans = {
            "state": "settled",
            "ambient": 25.0,
            "window": "at the operating point",
            "unknown": [],
            "blind": [],
            "doubts": [],
            "parts": [{
                "ref": "U1",
                "power": 1.0,
                "source": "typed",
                "board": 50.0,
                "low": 60.0,
                "high": 60.0,
                "top": None,
                "limit": 125.0,
                "limit_typical": True,
                "state": "ok",
                "basis": "RthJB typed",
                "shares": [
                    {"ref": "", "what": "self", "kelvin": 28.0},
                    {"ref": "Q2", "kelvin": 5.5},
                    {"ref": "", "what": "copper", "kelvin": 1.5},
                ],
            }],
        }
        buf = io.StringIO()
        with redirect_stdout(buf):
            _heat_table(ans, shares=True)
        out = buf.getvalue()
        self.assertIn("Where the heat comes from:", out)
        self.assertIn("35.0 K", out)
        self.assertIn("self 28.0 K, Q2 5.5 K, copper 1.5 K", out)

        buf_off = io.StringIO()
        with redirect_stdout(buf_off):
            _heat_table(ans, shares=False)
        self.assertNotIn("Where the heat comes from:", buf_off.getvalue())


if __name__ == "__main__":
    unittest.main()
