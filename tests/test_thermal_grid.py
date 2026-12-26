"""Unit tests for kispice.thermal.grid."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from kispice.kicad.board import Board
from kispice.thermal.grid import Grid, GridError, Settings
from kispice.thermal.solve import h_air, h_const, solve

SENSOR_BOARD = Path(__file__).resolve().parent.parent / "examples" / "sensor-board" / "sensor-board.kicad_pcb"


def _board_from_text(text: str) -> Board:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return Board(path)


def _rect_edge(w: float, h: float) -> str:
    return (
        f'  (gr_line (start 0 0) (end {w} 0) (width 0.1) (layer "Edge.Cuts"))\n'
        f'  (gr_line (start {w} 0) (end {w} {h}) (width 0.1) (layer "Edge.Cuts"))\n'
        f'  (gr_line (start {w} {h}) (end 0 {h}) (width 0.1) (layer "Edge.Cuts"))\n'
        f'  (gr_line (start 0 {h}) (end 0 0) (width 0.1) (layer "Edge.Cuts"))\n'
    )


def _basic_board_text() -> str:
    return (
        '(kicad_pcb (version 20221018) (generator pcbnew)\n'
        '  (general (thickness 1.6))\n'
        '  (layers\n'
        '    (0 "F.Cu" signal)\n'
        '    (31 "B.Cu" signal)\n'
        '    (44 "Edge.Cuts" user)\n'
        '  )\n'
        '  (net 0 "")\n'
        '  (net 1 "GND")\n'
        + _rect_edge(20, 20)
        + '  (footprint "Test:Pad" (layer "F.Cu") (at 4 4)\n'
        '    (property "Reference" "R1" (at 0 0) (layer "F.SilkS"))\n'
        '    (pad "1" smd rect (at 0 0) (size 4 2) (layers "F.Cu") (net 1 "GND"))\n'
        '  )\n'
        '  (segment (start 6 4) (end 14 4) (width 1.0) (layer "F.Cu") (net 1))\n'
        '  (via (at 10 10) (size 1.0) (drill 0.5) (layers "F.Cu" "B.Cu") (net 1))\n'
        '  (zone (net 1) (net_name "GND") (layer "B.Cu")\n'
        '    (filled_polygon (layer "B.Cu")\n'
        '      (pts (xy 2 2) (xy 12 2) (xy 12 12) (xy 2 12))\n'
        '    )\n'
        '  )\n'
        ')\n'
    )


class TestThermalGrid(unittest.TestCase):
    def test_copper_share_pad_track_via_zone(self) -> None:
        board = _board_from_text(_basic_board_text())
        grid = Grid(board, Settings(cell=0.5))

        # Board is 20x20 = 400 mm^2.
        # F.Cu: pad 4x2 (8) + track len 8 width 1 with round ends (8*1 + pi*0.5^2 = 8.785) + via disk pi*0.5^2 (0.785)
        f_expected = (4.0 * 2.0 + 8.0 * 1.0 + math.pi * 0.5 * 0.5 + math.pi * 0.5 * 0.5) / 400.0
        # B.Cu: zone 10x10 (100); via (10,10) is inside the zone.
        b_expected = (10.0 * 10.0) / 400.0

        f_actual = sum(grid.share[0]) / len(grid.share[0])
        b_actual = sum(grid.share[1]) / len(grid.share[1])
        self.assertAlmostEqual(f_actual, f_expected, delta=0.02 * f_expected + 0.005)
        self.assertAlmostEqual(b_actual, b_expected, delta=0.02 * b_expected)
        self.assertEqual(grid.layers, ["F.Cu", "B.Cu"])

    def test_blind_via_only_links_its_layers(self) -> None:
        text = (
            '(kicad_pcb (version 20221018) (generator pcbnew)\n'
            '  (general (thickness 1.6))\n'
            '  (layers\n'
            '    (0 "F.Cu" signal)\n'
            '    (1 "In1.Cu" signal)\n'
            '    (2 "In2.Cu" signal)\n'
            '    (31 "B.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
            '  )\n'
            '  (net 0 "")\n'
            '  (net 1 "SIG")\n'
            + _rect_edge(10, 10)
            + '  (via (at 5 5) (size 0.8) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 1))\n'
            ')\n'
        )
        board = _board_from_text(text)
        grid = Grid(board, Settings(cell=0.5))
        idx = int(5.0 / 0.5) * grid.nx + int(5.0 / 0.5)
        other = 0
        # Between F.Cu (0) and In1.Cu (1) the via adds conductance.
        self.assertGreater(grid.gz[0][idx], grid.gz[0][other])
        # Between In1.Cu (1) and In2.Cu (2), and In2.Cu (2) and B.Cu (3), no via link.
        self.assertAlmostEqual(grid.gz[1][idx], grid.gz[1][other], places=12)
        self.assertAlmostEqual(grid.gz[2][idx], grid.gz[2][other], places=12)

    def test_edge_sliver_no_hot_spot(self) -> None:
        text = (
            '(kicad_pcb (version 20221018) (generator pcbnew)\n'
            '  (general (thickness 1.6))\n'
            '  (layers\n'
            '    (0 "F.Cu" signal)\n'
            '    (31 "B.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
            '  )\n'
            '  (net 0 "")\n'
            '  (net 1 "PWR")\n'
            + _rect_edge(20.1, 20.1)
            + '  (footprint "Test:Edge" (layer "F.Cu") (at 19.3 10.0)\n'
            '    (property "Reference" "U1" (at 0 0) (layer "F.SilkS"))\n'
            '    (fp_rect (start -0.8 -1.0) (end 0.8 1.0) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1.2 1.6) (layers "F.Cu") (net 1 "PWR"))\n'
            '  )\n'
            ')\n'
        )
        board = _board_from_text(text)
        g05 = Grid(board, Settings(cell=0.5))
        g10 = Grid(board, Settings(cell=1.0))
        f05 = solve(g05.problem({"U1": 0.5}, way="body"), h_const(15.0), h_const(15.0))
        f10 = solve(g10.problem({"U1": 0.5}, way="body"), h_const(15.0), h_const(15.0))
        p05 = max(max(layer) for layer in f05.rise)
        p10 = max(max(layer) for layer in f10.rise)
        self.assertLess(abs(p05 - p10) / p10, 0.15)

    def test_source_weights_rotated_back_part(self) -> None:
        text = (
            '(kicad_pcb (version 20221018) (generator pcbnew)\n'
            '  (general (thickness 1.6))\n'
            '  (layers\n'
            '    (0 "F.Cu" signal)\n'
            '    (31 "B.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
            '  )\n'
            '  (net 0 "")\n'
            '  (net 1 "N1")\n'
            + _rect_edge(20, 20)
            + '  (footprint "Test:Back" (layer "B.Cu") (at 10 10 37)\n'
            '    (property "Reference" "Q1" (at 0 0) (layer "B.SilkS"))\n'
            '    (fp_rect (start -2 -1) (end 2 1) (layer "B.Fab"))\n'
            '    (pad "1" smd rect (at -1 0 15) (size 1.0 0.8) (layers "B.Cu") (net 1 "N1"))\n'
            '    (pad "2" smd rect (at 1 0 15) (size 1.0 0.8) (layers "B.Cu") (net 1 "N1"))\n'
            '  )\n'
            '  (footprint "Test:THT" (layer "F.Cu") (at 5 5)\n'
            '    (property "Reference" "J1" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" thru_hole circle (at 0 0) (size 2 2) (drill 1) (layers "*.Cu") (net 1 "N1"))\n'
            '    (pad "" np_thru_hole circle (at 2 0) (size 1 1) (drill 1) (layers "*.Mask"))\n'
            '  )\n'
            ')\n'
        )
        board = _board_from_text(text)
        grid = Grid(board, Settings(cell=0.5))

        for way in ("body", "pads"):
            w = grid.source("Q1", way)
            self.assertAlmostEqual(sum(w.values()), 1.0, places=12)
            # Back side part heats B.Cu (layer 1).
            self.assertTrue(all(layer == 1 for layer, _k in w))

        wt = grid.source("J1", "pads")
        self.assertAlmostEqual(sum(wt.values()), 1.0, places=12)
        f_sum = sum(v for (layer, _k), v in wt.items() if layer == 0)
        b_sum = sum(v for (layer, _k), v in wt.items() if layer == 1)
        self.assertAlmostEqual(f_sum, 0.5, places=12)
        self.assertAlmostEqual(b_sum, 0.5, places=12)

    def test_sensor_board_u1(self) -> None:
        board = Board(SENSOR_BOARD)
        grid = Grid(board, Settings(cell=1.0))
        prob = grid.problem({"U1": 1.0}, way="body")
        field = solve(prob, h_air(), h_air())
        peak = max(max(layer) for layer in field.rise)
        self.assertTrue(field.settled)
        self.assertLess(abs(field.balance), 1e-3)
        self.assertAlmostEqual(peak, 43.5, delta=1.0)
        self.assertTrue(any("stackup" in n.lower() for n in grid.notes))
        self.assertGreaterEqual(grid.peak("U1", field), grid.under("U1", field))

    def test_unknown_part_raises(self) -> None:
        board = _board_from_text(_basic_board_text())
        grid = Grid(board, Settings(cell=1.0))
        with self.assertRaises(GridError) as ctx:
            grid.source("NO_SUCH_PART", "pads")
        self.assertIn("NO_SUCH_PART", str(ctx.exception))

        with self.assertRaises(GridError) as ctx2:
            grid.heat({"MISSING": 0.5})
        self.assertIn("MISSING", str(ctx2.exception))

    def test_one_layer_board_solves(self) -> None:
        text = (
            '(kicad_pcb (version 20221018) (generator pcbnew)\n'
            '  (general (thickness 1.6))\n'
            '  (layers\n'
            '    (0 "F.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
            '  )\n'
            '  (net 0 "")\n'
            '  (net 1 "N1")\n'
            + _rect_edge(20, 20)
            + '  (footprint "Test:R" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 2 2) (layers "F.Cu") (net 1 "N1"))\n'
            '  )\n'
            ')\n'
        )
        board = _board_from_text(text)
        grid = Grid(board, Settings(cell=1.0))
        self.assertEqual(grid.layers, ["F.Cu"])
        prob = grid.problem({"R1": 0.25}, way="body")
        field = solve(prob, h_const(10.0), h_const(10.0))
        self.assertTrue(field.settled)
        self.assertLess(abs(field.balance), 1e-3)
        self.assertGreater(grid.under("R1", field), 0.0)
        # Note for missing body outline on R1 when heated with way="body".
        self.assertTrue(any("R1" in n for n in grid.notes))

    def test_typed_thickness_keeps_the_copper_of_the_file(self) -> None:
        text = """(kicad_pcb (version 20240108) (generator test) (general (thickness 1.6))
        (layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (2 "In2.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))
        (setup (stackup (layer "F.Cu" (type "copper") (thickness 0.07)) (layer "d1" (type "prepreg") (thickness 0.2))
        (layer "In1.Cu" (type "copper") (thickness 0.035)) (layer "d2" (type "core") (thickness 1.0))
        (layer "In2.Cu" (type "copper") (thickness 0.035)) (layer "d3" (type "prepreg") (thickness 0.2))
        (layer "B.Cu" (type "copper") (thickness 0.07))))
        """ + _rect_edge(10, 10) + ")"
        board = _board_from_text(text)
        for settings, copper, total in ((Settings(thickness=0.8), [0.07, 0.035, 0.035, 0.07], 0.8), (Settings(copper=0.105), [0.105] * 4, 1.61)):
            grid = Grid(board, settings)
            t_cu, gaps, height = grid._stackup(board, 4)
            self.assertEqual([round(c * 1e3, 6) for c in t_cu], copper)
            self.assertAlmostEqual((sum(t_cu) + sum(gaps)) * 1e3, total, 6)
            self.assertAlmostEqual(height * 1e3, total, 6)
            self.assertAlmostEqual(gaps[1] / gaps[0], 5.0, 6)
            self.assertFalse([n for n in grid.notes if "stackup" in n])

    def test_notes_and_helpers(self) -> None:
        text = (
            '(kicad_pcb (version 20221018) (generator pcbnew)\n'
            '  (general (thickness 1.6))\n'
            '  (layers\n'
            '    (0 "F.Cu" signal)\n'
            '    (31 "B.Cu" signal)\n'
            '  )\n'
            '  (net 0 "")\n'
            '  (net 1 "N1")\n'
            '  (gr_line (start 2 2) (end 8 2) (width 0.5) (layer "F.Cu"))\n'
            '  (gr_poly (pts (xy 4 4) (xy 6 4) (xy 6 6) (xy 4 6)) (fill solid) (layer "F.Cu"))\n'
            '  (zone (net 1) (net_name "N1") (layer "B.Cu"))\n'
            '  (footprint "Test:P" (layer "F.Cu") (at 5 5)\n'
            '    (property "Reference" "P1" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd custom (at 0 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "N1")\n'
            '      (primitives\n'
            '        (gr_poly (pts (xy -1 -1) (xy 1 -1) (xy 1 1) (xy -1 1)) (width 0) (fill yes))\n'
            '        (gr_line (start 1 0) (end 3 0) (width 0.4))\n'
            '      )\n'
            '    )\n'
            '  )\n'
            ')\n'
        )
        board = _board_from_text(text)
        grid = Grid(board, Settings(cell=0.5))
        joined = " ".join(grid.notes).lower()
        self.assertIn("outline", joined)
        self.assertIn("unfilled", joined)
        self.assertIn("press b", joined)
        self.assertGreater(Grid.cells(board, 0.5), 0)
        self.assertEqual(Grid.auto_cell(board), 0.5)

    def test_extra_loss_map_conserves_watts(self) -> None:
        board = _board_from_text(_basic_board_text())
        grid = Grid(board, Settings(cell=1.0))
        extra = {
            (0, 5.2, 5.2): 0.4,       # inside board
            (1, -5.0, 10.0): 0.3,     # outside left edge
            (0, 25.0, 25.0): 0.2,     # outside bottom-right corner
            ("B.Cu", 10.0, 5.0): 0.1, # named layer
        }
        q = grid.heat({}, extra=extra)
        self.assertAlmostEqual(sum(v for layer in q for v in layer), 1.0, places=12)
        prob = grid.problem({"R1": 0.5}, extra=extra)
        self.assertAlmostEqual(sum(v for layer in prob.q for v in layer), 1.5, places=12)
        field = solve(prob, h_const(10.0), h_const(10.0))
        self.assertGreater(grid.at(0, 5.2, 5.2, field), 0.0)
        self.assertGreater(grid.at(1, -5.0, 10.0, field), 0.0)


class TestMeasuredBoards(unittest.TestCase):
    """The method against values that Texas Instruments measured: LM1117 data sheet, SOT-223, layouts 3, 4 and 6 (board of AN-1028).

    The copper is on the top side: a neck under the part and an area on each side of it. The other layouts of the board are left out.
    """

    def _theta(self, x: float, y: float, width: float, above: float, below: float, power: float) -> float:
        n, half = 3.25, width / 2
        shape = [(-half, -n - above), (half, -n - above), (half, -n), (3.9, -n), (3.9, n), (half, n), (half, n + below), (-half, n + below), (-half, n), (-3.9, n), (-3.9, -n), (-half, -n)]
        pads = "".join('    (pad "%d" smd rect (at -3.1 %g) (size 1.5 0.95) (layers "F.Cu") (net 1 "OUT"))\n' % (i + 1, 2.3 * (i - 1)) for i in range(3))
        board = _board_from_text(
            '(kicad_pcb (version 20221018) (generator pcbnew)\n  (general (thickness 1.575))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))\n  (net 0 "")\n  (net 1 "OUT")\n'
            + _rect_edge(114.3, 127)
            + f'  (footprint "Test:SOT-223" (layer "F.Cu") (at {x} {y})\n    (property "Reference" "U1" (at 0 0) (layer "F.SilkS"))\n'
            + pads
            + '    (pad "2" smd rect (at 3.1 0) (size 1.6 3.5) (layers "F.Cu") (net 1 "OUT"))\n  )\n'
            + '  (zone (net 1) (net_name "OUT") (layer "F.Cu")\n    (filled_polygon (layer "F.Cu")\n      (pts '
            + " ".join(f"(xy {x + a} {y + b})" for a, b in shape)
            + ")))\n)\n"
        )
        grid = Grid(board, Settings(cell=1.0, copper=0.035))
        field = solve(grid.problem({"U1": power}, "pads"), h_air(25.0), h_air(25.0))
        return grid.under("U1", field) / power + 10.4  # RthJB of the same data sheet

    def test_sot_223_on_three_copper_areas(self) -> None:
        cases = [(84.0, 13.9, 39.5, 10.4, 7.2, 7.2), (75.0, 13.9, 67.2, 15.2, 10.2, 9.0), (66.0, 98.6, 103.0, 24.8, 12.8, 11.2)]
        found = [self._theta(*where, 100.0 / measured) for measured, *where in cases]
        for value, (measured, *_) in zip(found, cases):
            self.assertLess(abs(value / measured - 1), 0.15, "%.1f K/W, measured %.1f" % (value, measured))
        self.assertGreater(found[0], found[1])
        self.assertGreater(found[1], found[2])


if __name__ == "__main__":
    unittest.main()
