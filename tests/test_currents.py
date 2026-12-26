"""Unit tests for signed copper flows (kispice.thermal.copper) and kispice.layout.currents."""

from __future__ import annotations

import math
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Dict, List, Mapping, Sequence, Tuple

from kispice.emi import moment, segment_field
from kispice.kicad.board import Board
from kispice.layout.currents import (
    Source,
    Terminal,
    board_segments,
    layer_heights,
)
from kispice.thermal.copper import (
    CopperError,
    Flow,
    Place,
    solve_net,
)
from kispice.thermal.grid import Settings
from kispice.thermal.solve import Cancelled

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


def _wrap_board(
    body: str,
    w: float = 40.0,
    h: float = 40.0,
    stackup: str = "",
    nets: str = "",
) -> Board:
    layers = (
        '    (0 "F.Cu" signal)\n'
        '    (31 "B.Cu" signal)\n'
        '    (44 "Edge.Cuts" user)\n'
    )
    if not nets:
        nets = '  (net 0 "")\n  (net 1 "N1")\n  (net 2 "N2")\n'
    text = (
        '(kicad_pcb (version 20221018) (generator pcbnew)\n'
        '  (general (thickness 1.6))\n'
        '  (layers\n' + layers + '  )\n'
        + stackup
        + nets
        + _rect_edge(w, h)
        + body
        + ')\n'
    )
    return _board_from_text(text)


def _pad_fp(
    ref: str,
    num: str,
    x: float,
    y: float,
    w: float,
    h: float,
    shape: str = "rect",
    layer: str = "F.Cu",
    layers: str = '"F.Cu"',
    net: str = '1 "N1"',
    drill: str = "",
) -> str:
    drill_str = f" (drill {drill})" if drill else ""
    kind = "thru_hole" if drill else "smd"
    return (
        f'  (footprint "Test:P" (layer "{layer}") (at {x} {y})\n'
        f'    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))\n'
        f'    (pad "{num}" {kind} {shape} (at 0 0) (size {w} {h}){drill_str} (layers {layers}) (net {net}))\n'
        f'  )\n'
    )


def _zone_poly(layer: str, pts: Sequence[Tuple[float, float]], net: int = 1, net_name: str = "N1") -> str:
    coords = " ".join(f"(xy {x:.4f} {y:.4f})" for x, y in pts)
    return (
        f'  (zone (net {net}) (net_name "{net_name}") (layer "{layer}")\n'
        f'    (filled_polygon (layer "{layer}") (pts {coords}))\n'
        f'  )\n'
    )


def _kirchhoff_residual(flows: Sequence[Flow], mode: Mapping[str, float], places: Mapping[str, Place]) -> float:
    """Return max |sum(out) - sum(in) - pin_in| / max(|pin_in|) over all places."""
    bal: Dict[Place, float] = {}
    for fl in flows:
        bal[fl.a] = bal.get(fl.a, 0.0) + fl.current
        bal[fl.b] = bal.get(fl.b, 0.0) - fl.current
    i_max = max((abs(v) for v in mode.values()), default=0.0)
    if i_max == 0.0:
        return 0.0
    for pin, cur in mode.items():
        if cur != 0.0:
            p = places[pin]
            bal[p] = bal.get(p, 0.0) - cur
    return max((abs(v) for v in bal.values()), default=0.0) / i_max


def _moment_error(
    flows: Sequence[Flow],
    mode: Mapping[str, float],
    places: Mapping[str, Place],
    board: Board,
) -> Tuple[float, float]:
    """Return (err_x, err_y) normalized by max(|I|) * board_size."""
    i_max = max((abs(v) for v in mode.values()), default=0.0)
    if i_max == 0.0:
        return (0.0, 0.0)
    x0, y0, x1, y1 = board.bbox
    size = max(x1 - x0, y1 - y0, 1.0)
    fx = sum(fl.current * (fl.b[0] - fl.a[0]) for fl in flows)
    fy = sum(fl.current * (fl.b[1] - fl.a[1]) for fl in flows)
    px = -sum(cur * places[pin][0] for pin, cur in mode.items() if cur != 0.0)
    py = -sum(cur * places[pin][1] for pin, cur in mode.items() if cur != 0.0)
    return abs(fx - px) / (i_max * size), abs(fy - py) / (i_max * size)


def _check_rules(tc: unittest.TestCase, board: Board, net: str, modes: List[Dict[str, float]], block: float = 1.0, settings: Settings = None) -> None:
    res = solve_net(board, net, modes, settings=settings or Settings(cell=0.5, copper=0.035), flow=block)
    tc.assertEqual(len(res.flows), len(modes))
    for mode, flows in zip(modes, res.flows):
        for fl in flows:
            tc.assertNotEqual(fl.a, fl.b)
        k_err = _kirchhoff_residual(flows, mode, res.places)
        tc.assertLess(k_err, 1e-6, f"Kirchhoff err={k_err:.3e} on {net}")
        mx_err, my_err = _moment_error(flows, mode, res.places, board)
        tc.assertLess(mx_err, 1e-6, f"moment x err={mx_err:.3e} on {net}")
        tc.assertLess(my_err, 1e-6, f"moment y err={my_err:.3e} on {net}")


def _mixed_l8_board() -> Board:
    pts = [(2.0, 2.0), (18.0, 2.0), (18.0, 12.0), (2.0, 12.0)]
    body = (
        _zone_poly("B.Cu", pts)
        + _pad_fp("U1", "1", 4.0, 4.0, 1.0, 1.0, layer="F.Cu", layers='"F.Cu"')
        + _pad_fp("U2", "1", 16.0, 4.0, 1.0, 1.0, layer="F.Cu", layers='"F.Cu"')
        + _pad_fp("U3", "1", 10.0, 10.0, 1.0, 1.0, layer="B.Cu", layers='"B.Cu"')
        + '  (segment (start 4 4) (end 10 4) (width 0.6) (layer "F.Cu") (net 1))\n'
        + '  (segment (start 10 4) (end 16 4) (width 0.4) (layer "F.Cu") (net 1))\n'
        + '  (via (at 10 4) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
    )
    return _wrap_board(body, w=20.0, h=14.0)


def _four_vias_l3_board() -> Board:
    pts = [(2.0, 2.0), (22.0, 2.0), (22.0, 22.0), (2.0, 22.0)]
    body = (
        _zone_poly("F.Cu", pts)
        + _zone_poly("B.Cu", pts)
        + _pad_fp("P1", "1", 12.0, 12.0, 1.0, 1.0, layer="F.Cu", layers='"F.Cu"')
        + _pad_fp("P2", "1", 12.0, 12.0, 1.0, 1.0, layer="B.Cu", layers='"B.Cu"')
        + '  (via (at 8 8) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
        + '  (via (at 16 8) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
        + '  (via (at 8 16) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
        + '  (via (at 16 16) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
    )
    return _wrap_board(body, w=24.0, h=24.0)


class TestFlows(unittest.TestCase):
    def test_f1_single_straight_track_and_reverse(self) -> None:
        # F1: one straight track between two pads, 1 A; reverse flips sign.
        body = (
            _pad_fp("R1", "1", 2.0, 10.0, 0.02, 0.02)
            + _pad_fp("R2", "1", 12.0, 10.0, 0.02, 0.02)
            + '  (segment (start 2 10) (end 12 10) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=15.0, h=20.0)
        fwd = solve_net(board, "N1", [{"R1.1": 1.0, "R2.1": -1.0}], Settings(cell=0.5, copper=0.035), flow=1.0)
        rev = solve_net(board, "N1", [{"R1.1": -1.0, "R2.1": 1.0}], Settings(cell=0.5, copper=0.035), flow=1.0)

        tf = [f for f in fwd.flows[0] if f.kind == "track"]
        tr = [f for f in rev.flows[0] if f.kind == "track"]
        self.assertEqual(len(tf), 1)
        self.assertEqual(len(tr), 1)
        # Positive direction goes from low x toward high x: sign * (bx - ax) == +1 A.
        sf = tf[0].current if tf[0].b[0] > tf[0].a[0] else -tf[0].current
        sr = tr[0].current if tr[0].b[0] > tr[0].a[0] else -tr[0].current
        self.assertAlmostEqual(sf, 1.0, delta=1e-6)
        self.assertAlmostEqual(sr, -1.0, delta=1e-6)
        self.assertAlmostEqual(tf[0].width, 0.5, places=6)

    def test_f2_two_parallel_tracks(self) -> None:
        # F2: 1 mm and 2 mm wide parallel tracks -> I1 = 1/3 A, I2 = 2/3 A within 1e-6.
        body = (
            _pad_fp("J1", "1", 5.0, 10.0, 0.02, 10.0)
            + _pad_fp("J2", "1", 25.0, 10.0, 0.02, 10.0)
            + '  (segment (start 5 7) (end 25 7) (width 1.0) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 5 13) (end 25 13) (width 2.0) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=30.0, h=20.0)
        res = solve_net(board, "N1", [{"J1.1": 1.0, "J2.1": -1.0}], Settings(cell=0.5, copper=0.035), flow=1.0)
        tracks = {round(f.width, 3): f for f in res.flows[0] if f.kind == "track"}
        self.assertEqual(len(tracks), 2)
        i1 = tracks[1.0].current if tracks[1.0].b[0] > tracks[1.0].a[0] else -tracks[1.0].current
        i2 = tracks[2.0].current if tracks[2.0].b[0] > tracks[2.0].a[0] else -tracks[2.0].current
        self.assertLess(abs(i1 - 1.0 / 3.0), 1e-6)
        self.assertLess(abs(i2 - 2.0 / 3.0), 1e-6)

    def test_f3_f4_kirchhoff_and_moment_all_cases(self) -> None:
        # F3 + F4: Kirchhoff at each place and moment rule on all required geometries.
        with self.subTest("mixed_l8"):
            _check_rules(self, _mixed_l8_board(), "N1", [{"U1.1": 1.5, "U2.1": 0.5, "U3.1": -2.0}])

        with self.subTest("four_vias_l3"):
            _check_rules(self, _four_vias_l3_board(), "N1", [{"P1.1": 4.0, "P2.1": -4.0}])

        with self.subTest("thru_hole_tracks_both_layers"):
            body = (
                _pad_fp("H1", "1", 10.0, 10.0, 1.6, 1.6, shape="circle", layer="F.Cu", layers='"*.Cu"', drill="0.8")
                + _pad_fp("P1", "1", 2.0, 10.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"')
                + _pad_fp("P2", "1", 18.0, 10.0, 0.5, 0.5, layer="B.Cu", layers='"B.Cu"')
                + '  (segment (start 2 10) (end 10 10) (width 0.5) (layer "F.Cu") (net 1))\n'
                + '  (segment (start 10 10) (end 18 10) (width 0.5) (layer "B.Cu") (net 1))\n'
            )
            _check_rules(self, _wrap_board(body, w=20.0, h=20.0), "N1", [{"P1.1": 1.0, "H1.1": -0.4, "P2.1": -0.6}])

        with self.subTest("via_in_pad"):
            body = (
                _pad_fp("A1", "1", 6.0, 6.0, 1.5, 1.5, layer="F.Cu", layers='"F.Cu"')
                + _pad_fp("B1", "1", 16.0, 6.0, 1.5, 1.5, layer="B.Cu", layers='"B.Cu"')
                + '  (via (at 6 6) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
                + '  (segment (start 6 6) (end 16 6) (width 0.6) (layer "B.Cu") (net 1))\n'
            )
            _check_rules(self, _wrap_board(body, w=22.0, h=12.0), "N1", [{"A1.1": 1.0, "B1.1": -1.0}])

        with self.subTest("t_joint"):
            body = (
                _pad_fp("P1", "1", 2.0, 5.0, 0.5, 0.5)
                + _pad_fp("P2", "1", 12.0, 5.0, 0.5, 0.5)
                + _pad_fp("P3", "1", 7.0, 10.0, 0.5, 0.5)
                + '  (segment (start 2 5) (end 12 5) (width 0.5) (layer "F.Cu") (net 1))\n'
                + '  (segment (start 7 5) (end 7 10) (width 0.5) (layer "F.Cu") (net 1))\n'
            )
            _check_rules(self, _wrap_board(body, w=15.0, h=15.0), "N1", [{"P1.1": 1.0, "P2.1": -0.3, "P3.1": -0.7}])

        with self.subTest("thermal_relief"):
            plane = [(4, 4), (36, 4), (36, 36), (4, 36), (4, 4), (18.5, 18.5), (18.5, 21.5), (21.5, 21.5), (21.5, 18.5), (18.5, 18.5)]
            sides = {"E": (20.9, 19.75, 21.6, 20.25), "W": (18.4, 19.75, 19.1, 20.25), "S": (19.75, 20.9, 20.25, 21.6), "N": (19.75, 18.4, 20.25, 19.1)}
            body = _zone_poly("F.Cu", plane) + "".join(_zone_poly("F.Cu", [(a, b), (c, b), (c, d), (a, d)]) for a, b, c, d in sides.values())
            body += _pad_fp("P1", "1", 20.0, 20.0, 2.0, 2.0) + _pad_fp("P2", "1", 5.0, 20.0, 2.0, 32.0)
            _check_rules(self, _wrap_board(body, w=40.0, h=40.0), "N1", [{"P1.1": 1.0, "P2.1": -1.0}])

    @unittest.skipUnless(SENSOR_BOARD.is_file(), "examples/sensor-board missing")
    def test_f3_f4_sensor_board_gnd_and_5v(self) -> None:
        board = Board(SENSOR_BOARD)
        _check_rules(self, board, "GND", [{"J1.2": 1.0, "U1.2": -0.5, "U2.4": -0.5}], block=1.0, settings=Settings(cell=0.5))
        _check_rules(self, board, "+5V", [{"U1.3": 1.0, "U2.8": -0.6, "U3.8": -0.4}], block=1.0, settings=Settings(cell=0.5))

    def test_f5_zone_strip_12x40_block_1mm(self) -> None:
        # F5: 12 mm x 40 mm strip, block 1 mm: mid cross-section sums to 1 A within 1e-6, each block within 3% of 1/12 A.
        length = 40.0
        width = 12.0
        pts = [(1.0, 2.0), (43.0, 2.0), (43.0, 2.0 + width), (1.0, 2.0 + width)]
        body = (
            _zone_poly("F.Cu", pts)
            + _pad_fp("P1", "1", 1.5, 2.0 + width / 2.0, 1.0, width)
            + _pad_fp("P2", "1", 42.5, 2.0 + width / 2.0, 1.0, width)
        )
        board = _wrap_board(body, w=45.0, h=16.0)
        res = solve_net(board, "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=0.5, copper=0.035), flow=1.0)
        x_cut = 22.0
        crossing = [
            f for f in res.flows[0]
            if f.kind == "zone" and ((f.a[0] < x_cut < f.b[0]) or (f.b[0] < x_cut < f.a[0]))
        ]
        self.assertEqual(len(crossing), 12)
        signed = [f.current if f.b[0] > f.a[0] else -f.current for f in crossing]
        self.assertLess(abs(sum(signed) - 1.0), 1e-6)
        expected = 1.0 / 12.0
        for i_blk in signed:
            self.assertLess(abs(i_blk - expected) / expected, 0.03, f"block current={i_blk:.6f}, expected={expected:.6f}")

    def test_f6_rms_matches_track_current(self) -> None:
        # F6: sum over modes of Flow.current^2 == TrackCurrent.current^2 for each track.
        body = (
            _pad_fp("A", "1", 2.0, 10.0, 0.02, 0.02)
            + _pad_fp("B", "1", 2.0, 20.0, 0.02, 0.02)
            + _pad_fp("C", "1", 17.0, 15.0, 0.02, 0.02)
            + '  (segment (start 2 10) (end 12 10) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 2 20) (end 12 20) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 12 10) (end 12 15) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 12 20) (end 12 15) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 12 15) (end 17 15) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=20.0, h=25.0)
        modes = [
            {"A.1": 2.0, "B.1": 0.0, "C.1": -2.0},
            {"A.1": 0.0, "B.1": 1.0, "C.1": -1.0},
        ]
        res = solve_net(board, "N1", modes, Settings(cell=0.5, copper=0.035), flow=1.0)
        flow_i2: Dict[Tuple[int, Tuple[float, float], Tuple[float, float]], float] = {}
        for mf in res.flows:
            for fl in mf:
                if fl.kind == "track":
                    pa = (fl.a[0], fl.a[1])
                    pb = (fl.b[0], fl.b[1])
                    key = (fl.a[2], min(pa, pb), max(pa, pb))
                    flow_i2[key] = flow_i2.get(key, 0.0) + fl.current * fl.current
        for tr in res.tracks:
            pa = (round(tr.ax, 6), round(tr.ay, 6))
            pb = (round(tr.bx, 6), round(tr.by, 6))
            key = (tr.layer, min(pa, pb), max(pa, pb))
            self.assertAlmostEqual(flow_i2.get(key, 0.0), tr.current * tr.current, places=12)

    def test_f7_flow_none_unchanged(self) -> None:
        # F7: flow=None gives flows == [] and identical NetCurrents values.
        board = _mixed_l8_board()
        modes = [{"U1.1": 1.5, "U2.1": 0.5, "U3.1": -2.0}]
        r_default = solve_net(board, "N1", modes, Settings(cell=0.5, copper=0.035))
        r_none = solve_net(board, "N1", modes, Settings(cell=0.5, copper=0.035), flow=None)
        self.assertEqual(r_default.flows, [])
        self.assertEqual(r_default.places, {})
        self.assertEqual(r_none.flows, [])
        self.assertEqual(r_none.places, {})
        self.assertEqual(r_default.loss, r_none.loss)
        self.assertEqual(r_default.tracks, r_none.tracks)
        self.assertEqual(r_default.vias, r_none.vias)
        self.assertEqual(r_default.drop, r_none.drop)


class TestBoardCurrents(unittest.TestCase):
    def _loop_board(self) -> Board:
        # Two parallel tracks on F.Cu: 30 mm long (x=5..35), 10 mm apart (y=5 and y=15).
        body = (
            _pad_fp("R1", "1", 5.0, 5.0, 0.02, 0.02, net='1 "N1"')
            + _pad_fp("R1", "2", 5.0, 15.0, 0.02, 0.02, net='2 "N2"')
            + _pad_fp("R2", "1", 35.0, 5.0, 0.02, 0.02, net='1 "N1"')
            + _pad_fp("R2", "2", 35.0, 15.0, 0.02, 0.02, net='2 "N2"')
            + '  (segment (start 5 5) (end 35 5) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 5 15) (end 35 15) (width 0.5) (layer "F.Cu") (net 2))\n'
        )
        return _wrap_board(body, w=40.0, h=20.0)

    def test_c1_moment_and_sign_front_and_back(self) -> None:
        # C1: 30 mm x 10 mm loop, 1 A. CCW from front:
        # (5,15) -> (35,15) on N2, up in R2 to (35,5), (35,5) -> (5,5) on N1, down in R1 to (5,15).
        # In KiCad (y down), Y = -y, so (5,-15) -> (35,-15) -> (35,-5) -> (5,-5) -> (5,-15) is CCW.
        board = self._loop_board()
        # N1 flows from R2.1 (35,5) to R1.1 (5,5) -> R2.1 into copper = +1, R1.1 into copper = -1.
        sources = [
            Source("R1", (Terminal("N1", "R1.1", (-1.0 + 0j,)), Terminal("N2", "R1.2", (1.0 + 0j,)))),
            Source("R2", (Terminal("N1", "R2.1", (1.0 + 0j,)), Terminal("N2", "R2.2", (-1.0 + 0j,)))),
        ]
        res_f = board_segments(board, sources, side="front", settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(res_f.left_out, {})
        self.assertLess(res_f.rest[0], 1e-6)
        mx, my, mz = moment(res_f.lines[0])
        expected_mz = 30e-3 * 10e-3 * 1.0  # 300 mm^2 * 1 A = 300e-6 A m^2
        self.assertLess(abs(abs(mz) - expected_mz) / expected_mz, 1e-6)
        self.assertGreater(mz.real, 0.0)
        self.assertLess(abs(mx), 1e-9)
        self.assertLess(abs(my), 1e-9)

        z_f = layer_heights(board, settings=Settings(cell=0.5, copper=0.035), side="front")[0]
        hz = segment_field([(20e-3, -10e-3, z_f + 5e-3)], res_f.lines[0])[0][2]
        self.assertGreater(hz.real, 0.0)

        res_b = board_segments(board, sources, side="back", settings=Settings(cell=0.5, copper=0.035))
        self.assertLess(res_b.rest[0], 1e-6)
        _mxb, _myb, mzb = moment(res_b.lines[0])
        self.assertLess(abs(mzb + mz), 1e-9)
        self.assertLess(mzb.real, 0.0)

    def test_c2_plane_layer_removed_and_vertical_currents_cancel(self) -> None:
        # C2: return is GND zone on B.Cu with plane=("B.Cu", "GND").
        nets = '  (net 0 "")\n  (net 1 "SIG")\n  (net 2 "GND")\n'
        pts = [(2.0, 2.0), (22.0, 2.0), (22.0, 14.0), (2.0, 14.0)]
        body = (
            _zone_poly("B.Cu", pts, net=2, net_name="GND")
            + _pad_fp("U1", "1", 5.0, 8.0, 0.8, 0.8, layer="F.Cu", layers='"F.Cu"', net='1 "SIG"')
            + _pad_fp("U1", "2", 5.0, 10.0, 1.2, 1.2, shape="circle", layer="F.Cu", layers='"*.Cu"', net='2 "GND"', drill="0.6")
            + _pad_fp("U2", "1", 19.0, 8.0, 0.8, 0.8, layer="F.Cu", layers='"F.Cu"', net='1 "SIG"')
            + _pad_fp("U2", "2", 19.0, 10.0, 0.8, 0.8, layer="F.Cu", layers='"F.Cu"', net='2 "GND"')
            + '  (via (at 19 10) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 2))\n'
            + '  (segment (start 5 8) (end 19 8) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=24.0, h=16.0, nets=nets)
        sources = [
            Source("U1", (Terminal("SIG", "U1.1", (1.0 + 0j,)), Terminal("GND", "U1.2", (-1.0 + 0j,)))),
            Source("U2", (Terminal("SIG", "U2.1", (-1.0 + 0j,)), Terminal("GND", "U2.2", (1.0 + 0j,)))),
        ]
        res = board_segments(board, sources, plane=("B.Cu", "GND"), side="front", settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(res.left_out, {})
        self.assertLess(res.rest[0], 1e-6)
        segs = res.lines[0]
        # No segment with both ends at height 0.
        self.assertEqual([s for s in segs if s.start[2] == 0.0 and s.end[2] == 0.0], [])
        # Vertical currents ending at height 0 sum to 0 within 1e-6.
        at_zero = 0j
        for s in segs:
            if s.end[2] == 0.0:
                at_zero += s.current
            if s.start[2] == 0.0:
                at_zero -= s.current
        self.assertLess(abs(at_zero), 1e-6)
        # Via r0 is half its drill (0.4 mm / 2 = 0.2 mm).
        via_segs = [s for s in segs if s.end[2] == 0.0 and abs(s.end[0] - 19e-3) < 1e-6]
        self.assertTrue(via_segs)
        self.assertAlmostEqual(via_segs[0].r0, 0.2e-3, places=9)

    def test_c3_multiple_lines_factor_2j(self) -> None:
        # C3: currents (1, 2j) give segments with factor 2j between lines 0 and 1.
        board = self._loop_board()
        sources = [
            Source("R1", (Terminal("N1", "R1.1", (1.0, 2j)), Terminal("N2", "R1.2", (-1.0, -2j)))),
            Source("R2", (Terminal("N1", "R2.1", (-1.0, -2j)), Terminal("N2", "R2.2", (1.0, 2j)))),
        ]
        res = board_segments(board, sources, side="front", settings=Settings(cell=0.5, copper=0.035))
        s0 = {(s.start, s.end): s.current for s in res.lines[0]}
        s1 = {(s.start, s.end): s.current for s in res.lines[1]}
        self.assertEqual(set(s0.keys()), set(s1.keys()))
        for key, c0 in s0.items():
            self.assertAlmostEqual(s1[key], 2j * c0, delta=1e-9)

    def test_c4_kirchhoff_error_10pct_left_out_1pct_kept(self) -> None:
        # C4: 10% error left out with reason mentioning percent; 1% kept with rest < 0.02.
        board = self._loop_board()
        src_10 = [
            Source("R1", (Terminal("N1", "R1.1", (1.0 + 0j,)),)),
            Source("R2", (Terminal("N1", "R2.1", (-0.9 + 0j,)),)),
        ]
        r10 = board_segments(board, src_10, settings=Settings(cell=0.5, copper=0.035))
        self.assertIn("N1", r10.left_out)
        self.assertIn("%", r10.left_out["N1"])
        self.assertEqual(r10.lines[0], [])

        src_1 = [
            Source("R1", (Terminal("N1", "R1.1", (1.0 + 0j,)), Terminal("N2", "R1.2", (-1.0 + 0j,)))),
            Source("R2", (Terminal("N1", "R2.1", (-0.99 + 0j,)), Terminal("N2", "R2.2", (0.99 + 0j,)))),
        ]
        r1 = board_segments(board, src_1, settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(r1.left_out, {})
        self.assertLess(r1.rest[0], 0.02)

    def test_line_with_only_rounding_noise_has_no_current(self) -> None:
        # The even harmonic of a 50 % square wave is about 1e-17 A at each pin and does not balance.
        board = self._loop_board()
        sources = [
            Source("R1", (Terminal("N1", "R1.1", (0.637, 6.9e-17, 0.212)), Terminal("N2", "R1.2", (-0.637, 2.1e-17, -0.212)))),
            Source("R2", (Terminal("N1", "R2.1", (-0.637, -2.1e-17, -0.212)), Terminal("N2", "R2.2", (0.637, -6.9e-17, 0.212)))),
        ]
        res = board_segments(board, sources, settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(res.left_out, {})
        self.assertTrue(res.lines[0] and res.parts[0])
        self.assertEqual((res.lines[1], res.parts[1], res.rest[1]), ([], [], 0.0))
        self.assertTrue(res.lines[2])

        # A net with noise on that line and little current on the others is still small.
        tiny = [Source(s.name, tuple(
            Terminal(t.net, t.pad, tuple(c * 1e-4 if t.net == "N2" and k != 1 else c for k, c in enumerate(t.currents)))
            for t in s.terminals)) for s in sources]
        self.assertEqual(board_segments(board, tiny, settings=Settings(cell=0.5, copper=0.035)).left_out, {"N2": "small"})

    def test_net_without_copper_gives_no_segments(self) -> None:
        board = _wrap_board("", nets='  (net 0 "")\n  (net 1 "N1")\n')
        res = solve_net(board, "N1", [{}, {}], Settings(cell=0.5), flow=1.0)
        self.assertEqual(res.flows, [[], []])
        self.assertEqual(solve_net(board, "N1", [{}, {}], Settings(cell=0.5)).flows, [])

    def test_c5_bench_source_closed_with_note(self) -> None:
        # C5: bench source V1 with plus on J1 and minus on TP1: closed, with exact note.
        body = (
            _pad_fp("J1", "1", 5.0, 5.0, 1.0, 1.0, net='1 "N1"')
            + _pad_fp("TP1", "1", 5.0, 15.0, 1.0, 1.0, net='2 "N2"')
            + _pad_fp("R1", "1", 25.0, 5.0, 1.0, 1.0, net='1 "N1"')
            + _pad_fp("R1", "2", 25.0, 15.0, 1.0, 1.0, net='2 "N2"')
            + '  (segment (start 5 5) (end 25 5) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 5 15) (end 25 15) (width 0.5) (layer "F.Cu") (net 2))\n'
        )
        board = _wrap_board(body, w=30.0, h=20.0)
        sources = [
            Source("V1", (Terminal("N1", "J1.1", (1.0 + 0j,)), Terminal("N2", "TP1.1", (-1.0 + 0j,))), bench=True),
            Source("R1", (Terminal("N1", "R1.1", (-1.0 + 0j,)), Terminal("N2", "R1.2", (1.0 + 0j,)))),
        ]
        res = board_segments(board, sources, settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(res.left_out, {})
        self.assertLess(res.rest[0], 1e-6)
        self.assertTrue(res.parts[0])
        expected_note = "Bench equipment (V1): the current goes in and out right at the pads. The cables are not in the field."
        self.assertIn(expected_note, res.notes)

        # Two bench items share one note.
        two = [sources[0], Source("LOAD1", sources[1].terminals, bench=True), sources[0], Source("R1", sources[1].terminals)]
        notes = [n for n in board_segments(board, two, settings=Settings(cell=0.5, copper=0.035)).notes if "Bench" in n]
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("(V1, LOAD1)", notes[0])

    def test_c6_open_net_left_out_other_net_kept(self) -> None:
        # C6: N1 missing track (open), N2 intact: N1 left out with CopperError text, N2 still gives segments.
        body = (
            _pad_fp("A1", "1", 5.0, 5.0, 0.5, 0.5, net='1 "N1"')
            + _pad_fp("B1", "1", 20.0, 5.0, 0.5, 0.5, net='1 "N1"')
            + _pad_fp("A2", "1", 5.0, 12.0, 0.5, 0.5, net='2 "N2"')
            + _pad_fp("B2", "1", 20.0, 12.0, 0.5, 0.5, net='2 "N2"')
            + '  (segment (start 5 12) (end 20 12) (width 0.5) (layer "F.Cu") (net 2))\n'
        )
        board = _wrap_board(body, w=25.0, h=18.0)
        try:
            solve_net(board, "N1", [{"A1.1": 1.0, "B1.1": -1.0}], Settings(cell=0.5))
            self.fail("Expected CopperError for open net N1")
        except CopperError as exc:
            err_text = str(exc)
        sources = [
            Source("A", (Terminal("N1", "A1.1", (1.0 + 0j,)), Terminal("N2", "A2.1", (-1.0 + 0j,)))),
            Source("B", (Terminal("N1", "B1.1", (-1.0 + 0j,)), Terminal("N2", "B2.1", (1.0 + 0j,)))),
        ]
        res = board_segments(board, sources, settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(res.left_out.get("N1"), err_text)
        self.assertNotIn("N2", res.left_out)
        self.assertTrue(res.lines[0])

    def test_other_net_on_plane_layer_and_small_net_and_cancel(self) -> None:
        nets = '  (net 0 "")\n  (net 1 "SIG")\n  (net 2 "GND")\n  (net 3 "TINY")\n'
        pts = [(2.0, 2.0), (22.0, 2.0), (22.0, 14.0), (2.0, 14.0)]
        body = (
            _zone_poly("B.Cu", pts, net=2, net_name="GND")
            + _pad_fp("S1", "1", 4.0, 6.0, 0.5, 0.5, layer="B.Cu", layers='"B.Cu"', net='1 "SIG"')
            + _pad_fp("S2", "1", 16.3, 6.0, 0.5, 0.5, layer="B.Cu", layers='"B.Cu"', net='1 "SIG"')
            + _pad_fp("T1", "1", 4.0, 10.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"', net='3 "TINY"')
            + _pad_fp("T2", "1", 14.0, 10.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"', net='3 "TINY"')
            + '  (segment (start 4 6) (end 16.3 6) (width 0.5) (layer "B.Cu") (net 1))\n'
            + '  (segment (start 4 10) (end 14 10) (width 0.5) (layer "F.Cu") (net 3))\n'
        )
        board = _wrap_board(body, w=24.0, h=16.0, nets=nets)
        sources = [
            Source("S1", (Terminal("SIG", "S1.1", (1.0 + 0j,)), Terminal("TINY", "T1.1", (1e-5 + 0j,)))),
            Source("S2", (Terminal("SIG", "S2.1", (-1.0 + 0j,)), Terminal("TINY", "T2.1", (-1e-5 + 0j,)))),
        ]
        res = board_segments(board, sources, plane=("B.Cu", "GND"), settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(res.left_out.get("TINY"), "small")
        self.assertTrue(any("12.3 mm of net SIG lie in the plane layer" in n for n in res.notes), res.notes)
        self.assertTrue(any("left out" in n for n in res.notes), res.notes)

        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            board_segments(board, sources, cancel=ev)

    @unittest.skipUnless(SENSOR_BOARD.is_file(), "examples/sensor-board missing")
    def test_c7_sensor_board_closed_fast(self) -> None:
        # C7: +5V, GND and Net-(D2-A) on sensor-board: rest < 1e-6, under 20 s.
        board = Board(SENSOR_BOARD)
        sources = [
            Source("U1", (Terminal("+5V", "U1.3", (1.0 + 0j,)), Terminal("GND", "U1.2", (-1.0 + 0j,)))),
            Source("U2", (Terminal("+5V", "U2.8", (-0.5 + 0j,)), Terminal("GND", "U2.4", (0.5 + 0j,)))),
            Source("U3", (Terminal("+5V", "U3.8", (-0.3 + 0j,)), Terminal("GND", "U3.4", (0.3 + 0j,)))),
            Source("R1", (Terminal("+5V", "R1.1", (-0.2 + 0j,)), Terminal("Net-(D2-A)", "R1.2", (0.2 + 0j,)))),
            Source("D2", (Terminal("Net-(D2-A)", "D2.2", (-0.2 + 0j,)), Terminal("GND", "D2.1", (0.2 + 0j,)))),
        ]
        t0 = time.monotonic()
        res = board_segments(board, sources, side="front", settings=Settings(cell=0.5), block=1.0)
        elapsed = time.monotonic() - t0
        self.assertEqual(res.left_out, {})
        self.assertLess(res.rest[0], 1e-6)
        self.assertLess(elapsed, 20.0, f"elapsed={elapsed:.2f}s")


if __name__ == "__main__":
    unittest.main()
