"""Unit tests and validation cases L1-L9 for kispice.thermal.copper."""

from __future__ import annotations

import math
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from kispice.expr import Wave
from kispice.kicad.board import Board
from kispice.thermal import copper
from kispice.thermal.copper import (
    ALPHA,
    RHO_20,
    CopperError,
    pin_modes,
    solve_net,
)
from kispice.thermal.grid import Settings
from kispice.thermal.solve import Cancelled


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


def _wrap_board(body: str, w: float = 40.0, h: float = 40.0, stackup: str = "", layers: str = "") -> Board:
    if not layers:
        layers = (
            '    (0 "F.Cu" signal)\n'
            '    (31 "B.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
        )
    text = (
        '(kicad_pcb (version 20221018) (generator pcbnew)\n'
        '  (general (thickness 1.6))\n'
        '  (layers\n' + layers + '  )\n'
        + stackup
        + '  (net 0 "")\n'
        '  (net 1 "N1")\n'
        '  (net 2 "N2")\n'
        + _rect_edge(w, h)
        + body
        + ')\n'
    )
    return _board_from_text(text)


def _pad_fp(ref: str, num: str, x: float, y: float, w: float, h: float, shape: str = "rect",
            layer: str = "F.Cu", layers: str = '"F.Cu"', net: str = '1 "N1"', drill: str = "") -> str:
    drill_str = f" (drill {drill})" if drill else ""
    kind = "thru_hole" if drill else "smd"
    return (
        f'  (footprint "Test:P" (layer "{layer}") (at {x} {y})\n'
        f'    (property "Reference" "{ref}" (at 0 0) (layer "F.SilkS"))\n'
        f'    (pad "{num}" {kind} {shape} (at 0 0) (size {w} {h}){drill_str} (layers {layers}) (net {net}))\n'
        f'  )\n'
    )


def _zone_poly(layer: str, pts: list, net: int = 1, net_name: str = "N1") -> str:
    coords = " ".join(f"(xy {x:.4f} {y:.4f})" for x, y in pts)
    return (
        f'  (zone (net {net}) (net_name "{net_name}") (layer "{layer}")\n'
        f'    (filled_polygon (layer "{layer}") (pts {coords}))\n'
        f'  )\n'
    )


class TestCopperValidation(unittest.TestCase):
    def test_l1_straight_track_five_sizes(self) -> None:
        # L1: R = rho L / (w t), limit 0.5%
        cases = [
            (0.2, 5.0, 0.035),
            (0.5, 10.0, 0.035),
            (1.0, 20.0, 0.035),
            (2.0, 15.0, 0.070),
            (0.3, 30.0, 0.0175),
        ]
        for w, length, t_mm in cases:
            with self.subTest(w=w, length=length, t_mm=t_mm):
                body = (
                    _pad_fp("R1", "1", 2.0, 10.0, 0.02, 0.02)
                    + _pad_fp("R2", "1", 2.0 + length, 10.0, 0.02, 0.02)
                    + f'  (segment (start 2 10) (end {2.0 + length} 10) (width {w}) (layer "F.Cu") (net 1))\n'
                )
                board = _wrap_board(body, w=length + 10.0, h=20.0)
                res = solve_net(board, "N1", [{"R1.1": 1.0, "R2.1": -1.0}], Settings(cell=0.5, copper=t_mm))
                r_exact = RHO_20 * (length * 1e-3) / (w * 1e-3 * t_mm * 1e-3)
                r_got = res.resistance("R1.1", "R2.1")
                err = abs(r_got - r_exact) / r_exact
                self.assertLess(err, 0.005, f"err={err:.4%}")
                self.assertAlmostEqual(sum(res.loss_map.values()), res.loss, places=12)
                self.assertAlmostEqual(res.drop["R1.1"], 0.0, places=12)
                self.assertAlmostEqual(res.drop["R2.1"], -r_exact, delta=0.005 * r_exact)
                self.assertLess(res.balance.node, 1e-6)
                self.assertLess(abs(res.balance.power), 0.001)

    def test_l2_parallel_tracks_different_width(self) -> None:
        # L2: two parallel tracks of different width split by conductance, limit 0.5%
        t_mm = 0.035
        w1, w2, length = 0.5, 1.5, 20.0
        body = (
            _pad_fp("J1", "1", 5.0, 10.0, 0.02, 10.0)
            + _pad_fp("J2", "1", 25.0, 10.0, 0.02, 10.0)
            + f'  (segment (start 5 7) (end 25 7) (width {w1}) (layer "F.Cu") (net 1))\n'
            + f'  (segment (start 5 13) (end 25 13) (width {w2}) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=30.0, h=20.0)
        res = solve_net(board, "N1", [{"J1.1": 2.0, "J2.1": -2.0}], Settings(cell=0.5, copper=t_mm))
        i1_expected = 2.0 * w1 / (w1 + w2)
        i2_expected = 2.0 * w2 / (w1 + w2)
        by_width = {round(tr.width, 3): tr.current for tr in res.tracks}
        self.assertLess(abs(by_width[w1] - i1_expected) / i1_expected, 0.005)
        self.assertLess(abs(by_width[w2] - i2_expected) / i2_expected, 0.005)
        r_expected = RHO_20 * (length * 1e-3) / ((w1 + w2) * 1e-3 * t_mm * 1e-3)
        self.assertLess(abs(res.resistance("J1.1", "J2.1") - r_expected) / r_expected, 0.005)

    def test_l3_four_symmetric_vias_between_zones(self) -> None:
        # L3: four equal vias in a symmetric array between two zones, limit 1% between vias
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
        board = _wrap_board(body, w=24.0, h=24.0)
        res = solve_net(board, "N1", [{"P1.1": 4.0, "P2.1": -4.0}], Settings(cell=0.5, copper=0.035, plating=0.025))
        currents = [v.current for v in res.vias]
        self.assertEqual(len(currents), 4)
        mean_i = sum(currents) / 4.0
        self.assertAlmostEqual(sum(currents), 4.0, delta=0.005)
        spread = (max(currents) - min(currents)) / mean_i
        self.assertLess(spread, 0.01, f"spread={spread:.4%}")
        self.assertLess(res.balance.node, 1e-6)
        self.assertLess(abs(res.balance.power), 0.001)

    def test_l4_one_via_with_tracks(self) -> None:
        # L4: R_via = rho h / (pi (d + tp) tp), limit 0.5%
        t_mm = 0.035
        gap_mm = 1.5
        drill_mm = 0.3
        tp_mm = 0.025
        track_w = 1.0
        track_len = 5.0
        stackup = (
            '  (setup (stackup\n'
            f'    (layer "F.Cu" (type "copper") (thickness {t_mm}))\n'
            f'    (layer "d1" (type "core") (thickness {gap_mm}))\n'
            f'    (layer "B.Cu" (type "copper") (thickness {t_mm}))\n'
            '  ))\n'
        )
        body = (
            _pad_fp("P1", "1", 5.0, 10.0, 0.02, 0.02, layer="F.Cu", layers='"F.Cu"')
            + _pad_fp("P2", "1", 15.0, 10.0, 0.02, 0.02, layer="B.Cu", layers='"B.Cu"')
            + f'  (segment (start 5 10) (end 10 10) (width {track_w}) (layer "F.Cu") (net 1))\n'
            + f'  (via (at 10 10) (size 0.8) (drill {drill_mm}) (layers "F.Cu" "B.Cu") (net 1))\n'
            + f'  (segment (start 10 10) (end 15 10) (width {track_w}) (layer "B.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=20.0, h=20.0, stackup=stackup)
        res = solve_net(board, "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=0.5, plating=tp_mm))
        r_tracks = 2.0 * RHO_20 * (track_len * 1e-3) / (track_w * 1e-3 * t_mm * 1e-3)
        r_via = RHO_20 * (gap_mm * 1e-3) / (math.pi * (drill_mm + tp_mm) * 1e-3 * tp_mm * 1e-3)
        r_total_expected = r_tracks + r_via
        r_got = res.resistance("P1.1", "P2.1")
        err_total = abs(r_got - r_total_expected) / r_total_expected
        err_via = abs(res.vias[0].loss - r_via) / r_via
        self.assertLess(err_total, 0.005, f"err_total={err_total:.4%}")
        self.assertLess(err_via, 0.005, f"err_via={err_via:.4%}")
        # Via loss splits half to F.Cu (layer 0) and half to B.Cu (layer 1).
        self.assertAlmostEqual(res.loss_map[(0, 10.0, 10.0)], 0.5 * res.vias[0].loss, places=12)
        self.assertAlmostEqual(res.loss_map[(1, 10.0, 10.0)], 0.5 * res.vias[0].loss, places=12)

    def test_l5_zone_strip_full_width_pads(self) -> None:
        # L5: zone strip, full-width pads at its ends, R = rho L / (w t), limit 2%
        t_mm = 0.035
        length = 40.0
        width = 6.0
        cell = 0.5
        # Pads occupy [1, 2] and [42, 43]; inner gap is 40.0 mm.
        pts = [(1.0, 5.0), (43.0, 5.0), (43.0, 5.0 + width), (1.0, 5.0 + width)]
        body = (
            _zone_poly("F.Cu", pts)
            + _pad_fp("P1", "1", 1.5, 5.0 + width / 2.0, 1.0, width)
            + _pad_fp("P2", "1", 42.5, 5.0 + width / 2.0, 1.0, width)
        )
        board = _wrap_board(body, w=45.0, h=16.0)
        res = solve_net(board, "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=cell, copper=t_mm))
        r_exact = RHO_20 * (length * 1e-3) / (width * 1e-3 * t_mm * 1e-3)
        r_got = res.resistance("P1.1", "P2.1")
        err = abs(r_got - r_exact) / r_exact
        self.assertLess(err, 0.02, f"err={err:.4%}, got={r_got:.6f}, exact={r_exact:.6f}")
        self.assertLess(res.balance.node, 1e-6)
        self.assertLess(abs(res.balance.power), 0.001)

    def test_l6_two_round_pads_in_large_zone(self) -> None:
        # L6: R = rho / (pi t) * acosh(D / 2a), a >= 2 cells, zone >= 20 * D wide, limit 10%
        t_mm = 0.035
        cell = 0.5
        a_mm = 1.0  # 2 cells
        d_mm = 6.0
        size = 120.0  # 20 * D -> 240 x 240 = 57600 cells
        cx, cy = size / 2.0, size / 2.0
        pts = [(0.0, 0.0), (size, 0.0), (size, size), (0.0, size)]
        body = (
            _zone_poly("F.Cu", pts)
            + _pad_fp("P1", "1", cx - d_mm / 2.0, cy, 2.0 * a_mm, 2.0 * a_mm, shape="circle")
            + _pad_fp("P2", "1", cx + d_mm / 2.0, cy, 2.0 * a_mm, 2.0 * a_mm, shape="circle")
        )
        board = _wrap_board(body, w=size, h=size)
        res = solve_net(board, "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=cell, copper=t_mm))
        r_exact = (RHO_20 / (math.pi * t_mm * 1e-3)) * math.acosh(d_mm / (2.0 * a_mm))
        r_got = res.resistance("P1.1", "P2.1")
        err = abs(r_got - r_exact) / r_exact
        self.assertLess(err, 0.10, f"err={err:.4%}, got={r_got:.6f}, exact={r_exact:.6f}")
        self.assertLess(res.balance.node, 1e-6)
        self.assertLess(abs(res.balance.power), 0.001)

    def test_l7_45_deg_track_and_zone_strip(self) -> None:
        # L7: 45 deg track (0.5%) and 45 deg zone strip (5%) vs exact rho L / (w t)
        t_mm = 0.035
        length = 20.0
        s = math.sqrt(0.5)
        dx, dy = length * s, length * s
        # 45 deg track
        w_tr = 0.8
        body_tr = (
            _pad_fp("T1", "1", 5.0, 5.0, 0.02, 0.02)
            + _pad_fp("T2", "1", 5.0 + dx, 5.0 + dy, 0.02, 0.02)
            + f'  (segment (start 5 5) (end {5.0 + dx:.4f} {5.0 + dy:.4f}) (width {w_tr}) (layer "F.Cu") (net 1))\n'
        )
        b_tr = _wrap_board(body_tr, w=30.0, h=30.0)
        res_tr = solve_net(b_tr, "N1", [{"T1.1": 1.0, "T2.1": -1.0}], Settings(cell=0.5, copper=t_mm))
        r_tr_exact = RHO_20 * (length * 1e-3) / (w_tr * 1e-3 * t_mm * 1e-3)
        err_tr = abs(res_tr.resistance("T1.1", "T2.1") - r_tr_exact) / r_tr_exact
        self.assertLess(err_tr, 0.005, f"track err={err_tr:.4%}")

        # 45 deg zone strip
        w_z = 4.0
        cx, cy = 15.0, 15.0
        ux, uy = s, s
        px, py = -s, s
        def pt(u: float, v: float) -> tuple:
            return (cx + u * ux + v * px, cy + u * uy + v * py)
        poly = [pt(-length / 2.0, -w_z / 2.0), pt(length / 2.0, -w_z / 2.0),
                pt(length / 2.0, w_z / 2.0), pt(-length / 2.0, w_z / 2.0)]
        p1x, p1y = pt(-length / 2.0 + 0.25, 0.0)
        p2x, p2y = pt(length / 2.0 - 0.25, 0.0)
        body_z = (
            _zone_poly("F.Cu", poly)
            + f'  (footprint "Test:P1" (layer "F.Cu") (at {p1x:.4f} {p1y:.4f})\n'
              f'    (property "Reference" "Z1" (at 0 0) (layer "F.SilkS"))\n'
              f'    (pad "1" smd rect (at 0 0 -45) (size 0.5 {w_z}) (layers "F.Cu") (net 1 "N1"))\n'
              f'  )\n'
            + f'  (footprint "Test:P2" (layer "F.Cu") (at {p2x:.4f} {p2y:.4f})\n'
              f'    (property "Reference" "Z2" (at 0 0) (layer "F.SilkS"))\n'
              f'    (pad "1" smd rect (at 0 0 -45) (size 0.5 {w_z}) (layers "F.Cu") (net 1 "N1"))\n'
              f'  )\n'
        )
        b_z = _wrap_board(body_z, w=30.0, h=30.0)
        res_z = solve_net(b_z, "N1", [{"Z1.1": 1.0, "Z2.1": -1.0}], Settings(cell=0.5, copper=t_mm))
        r_z_exact = RHO_20 * (length * 1e-3) / (w_z * 1e-3 * t_mm * 1e-3)
        err_z = abs(res_z.resistance("Z1.1", "Z2.1") - r_z_exact) / r_z_exact
        self.assertLess(err_z, 0.05, f"zone err={err_z:.4%}")

    def test_l8_balance_mixed_network(self) -> None:
        # L8: node residual <= 1e-6 of current, power error <= 0.1%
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
        board = _wrap_board(body, w=20.0, h=14.0)
        res = solve_net(board, "N1", [{"U1.1": 1.5, "U2.1": 0.5, "U3.1": -2.0}], Settings(cell=0.5, copper=0.035))
        self.assertLess(res.balance.node, 1e-6)
        self.assertLess(abs(res.balance.power), 0.001)
        self.assertAlmostEqual(sum(res.loss_map.values()), res.loss, places=12)

    def test_l9_transient_quadrature_modes(self) -> None:
        # L9: two pins 90 deg out of phase into a third, limit 0.5%
        t_mm = 0.035
        w_mm = 0.5
        la, lb, lc = 10.0, 15.0, 5.0
        body = (
            _pad_fp("A", "1", 2.0, 10.0, 0.02, 0.02)
            + _pad_fp("B", "1", 2.0, 20.0, 0.02, 0.02)
            + _pad_fp("C", "1", 12.0 + lc, 15.0, 0.02, 0.02)
            + f'  (segment (start 2 10) (end 12 10) (width {w_mm}) (layer "F.Cu") (net 1))\n'
            + f'  (segment (start 2 20) (end 12 20) (width {w_mm}) (layer "F.Cu") (net 1))\n'
            + f'  (segment (start 12 10) (end 12 15) (width {w_mm}) (layer "F.Cu") (net 1))\n'
            + f'  (segment (start 12 20) (end 12 15) (width {w_mm}) (layer "F.Cu") (net 1))\n'
            + f'  (segment (start 12 15) (end {12.0 + lc} 15) (width {w_mm}) (layer "F.Cu") (net 1))\n'
        )
        # One width, so that rho L / (w t) is exact for each branch: where a thin track starts in a wide one, its length counts less.
        r_a = RHO_20 * (la * 1e-3) / (w_mm * 1e-3 * t_mm * 1e-3)
        r_b = RHO_20 * (la * 1e-3) / (w_mm * 1e-3 * t_mm * 1e-3)
        r_s = RHO_20 * (5.0 * 1e-3) / (w_mm * 1e-3 * t_mm * 1e-3)
        r_c = RHO_20 * (lc * 1e-3) / (w_mm * 1e-3 * t_mm * 1e-3)
        # i_a = Ia sin(wt), i_b = Ib cos(wt), i_c = -(i_a + i_b)
        # mean(i_a^2) = Ia^2/2, mean(i_b^2) = Ib^2/2, mean(i_c^2) = (Ia^2 + Ib^2)/2
        ia, ib = 2.0, 1.0
        p_exact = (0.5 * ia * ia) * (r_a + r_s) + (0.5 * ib * ib) * (r_b + r_s) + (0.5 * (ia * ia + ib * ib)) * r_c
        # Uneven time steps over 1 full period.
        n = 400
        ts = [0.0]
        for k in range(1, n + 1):
            frac = k / n
            ts.append(1e-3 * (frac + 0.001 * math.sin(7.0 * frac) * (1.0 - frac)))
        ts[-1] = 1e-3
        wa = Wave(ts, [ia * math.sin(2.0 * math.pi * t / 1e-3) for t in ts])
        wb = Wave(ts, [ib * math.cos(2.0 * math.pi * t / 1e-3) for t in ts])
        wc = Wave(ts, [-(a + b) for a, b in zip(wa.y, wb.y)])
        modes = pin_modes({"A.1": wa, "B.1": wb, "C.1": wc}, start=0.0)
        self.assertEqual(len(modes), 2)
        board = _wrap_board(body, w=25.0, h=25.0)
        res = solve_net(board, "N1", modes, Settings(cell=0.5, copper=t_mm))
        err = abs(res.loss - p_exact) / p_exact
        self.assertLess(err, 0.005, f"err={err:.4%}, got={res.loss:.6f}, exact={p_exact:.6f}")
        self.assertLess(res.balance.node, 1e-6)
        self.assertLess(abs(res.balance.power), 0.001)


class TestCopperTopology(unittest.TestCase):
    def test_open_net_two_islands(self) -> None:
        body = (
            _pad_fp("R1", "1", 2.0, 5.0, 0.5, 0.5)
            + _pad_fp("R2", "1", 8.0, 5.0, 0.5, 0.5)
            + _pad_fp("R3", "1", 15.0, 5.0, 0.5, 0.5)
            + _pad_fp("R4", "1", 20.0, 5.0, 0.5, 0.5)
            + '  (segment (start 2 5) (end 8 5) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 15 5) (end 20 5) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=25.0, h=10.0)
        with self.assertRaises(CopperError) as ctx:
            solve_net(board, "N1", [{"R1.1": 1.0, "R3.1": -1.0}], Settings(cell=0.5))
        self.assertEqual(ctx.exception.kind, "open")
        msg = str(ctx.exception).lower()
        self.assertIn("open", msg)
        self.assertIn("r1.1", msg)
        self.assertIn("r3.1", msg)
        self.assertEqual(len(ctx.exception.islands), 2)

    def test_arc_uses_arc_length(self) -> None:
        t_mm = 0.035
        w_mm = 0.5
        r_mm = 10.0
        # Quarter-circle from (10, 0) through (10*cos45, 10*sin45) to (0, 10), shifted by (+5, +5).
        mid_x = 5.0 + r_mm * math.cos(math.pi / 4.0)
        mid_y = 5.0 + r_mm * math.sin(math.pi / 4.0)
        body = (
            _pad_fp("A1", "1", 15.0, 5.0, 0.02, 0.02)
            + _pad_fp("A2", "1", 5.0, 15.0, 0.02, 0.02)
            + f'  (arc (start 15 5) (mid {mid_x:.4f} {mid_y:.4f}) (end 5 15) (width {w_mm}) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=25.0, h=25.0)
        res = solve_net(board, "N1", [{"A1.1": 1.0, "A2.1": -1.0}], Settings(cell=0.5, copper=t_mm))
        arc_len_m = (0.5 * math.pi * r_mm) * 1e-3
        r_exact = RHO_20 * arc_len_m / (w_mm * 1e-3 * t_mm * 1e-3)
        r_got = res.resistance("A1.1", "A2.1")
        self.assertLess(abs(r_got - r_exact) / r_exact, 0.002)

    def test_t_junction_connects(self) -> None:
        body = (
            _pad_fp("P1", "1", 2.0, 5.0, 0.02, 0.02)
            + _pad_fp("P2", "1", 12.0, 5.0, 0.02, 0.02)
            + _pad_fp("P3", "1", 7.0, 10.0, 0.02, 0.02)
            + '  (segment (start 2 5) (end 12 5) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 7 5) (end 7 10) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=15.0, h=15.0)
        res = solve_net(board, "N1", [{"P1.1": 1.0, "P3.1": -1.0}], Settings(cell=0.5, copper=0.035))
        r_expected = RHO_20 * (9.98 * 1e-3) / (0.5 * 1e-3 * 0.035 * 1e-3)  # from pad edge to pad edge
        self.assertLess(abs(res.resistance("P1.1", "P3.1") - r_expected) / r_expected, 0.001)

    def test_crossing_on_different_layers_not_connected(self) -> None:
        body = (
            _pad_fp("P1", "1", 2.0, 5.0, 0.02, 0.02, layer="F.Cu", layers='"F.Cu"')
            + _pad_fp("P2", "1", 12.0, 5.0, 0.02, 0.02, layer="F.Cu", layers='"F.Cu"')
            + _pad_fp("P3", "1", 7.0, 1.0, 0.02, 0.02, layer="B.Cu", layers='"B.Cu"')
            + _pad_fp("P4", "1", 7.0, 9.0, 0.02, 0.02, layer="B.Cu", layers='"B.Cu"')
            + '  (segment (start 2 5) (end 12 5) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 7 1) (end 7 9) (width 0.5) (layer "B.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=15.0, h=12.0)
        with self.assertRaises(CopperError) as ctx:
            solve_net(board, "N1", [{"P1.1": 1.0, "P3.1": -1.0}], Settings(cell=0.5))
        self.assertEqual(ctx.exception.kind, "open")

    def test_hot_copper_100c_factor(self) -> None:
        body = (
            _pad_fp("R1", "1", 2.0, 5.0, 0.02, 0.02)
            + _pad_fp("R2", "1", 12.0, 5.0, 0.02, 0.02)
            + '  (segment (start 2 5) (end 12 5) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=15.0, h=10.0)
        cold = solve_net(board, "N1", [{"R1.1": 1.0, "R2.1": -1.0}], Settings(cell=0.5, copper=0.035))
        hot = solve_net(
            board, "N1", [{"R1.1": 1.0, "R2.1": -1.0}],
            Settings(cell=0.5, copper=0.035),
            temperature=lambda _l, _x, _y: 100.0,
        )
        expected_factor = 1.0 + ALPHA * (100.0 - 20.0)  # 1.3144
        self.assertAlmostEqual(expected_factor, 1.3144, places=10)
        ratio = hot.resistance("R1.1", "R2.1") / cold.resistance("R1.1", "R2.1")
        self.assertAlmostEqual(ratio, 1.3144, places=10)

    def test_pad_only_net(self) -> None:
        body = _pad_fp("TP1", "1", 5.0, 5.0, 1.0, 1.0)
        board = _wrap_board(body, w=10.0, h=10.0)
        res = solve_net(board, "N1", [], Settings(cell=0.5))
        self.assertEqual(res.loss, 0.0)
        self.assertEqual(res.tracks, [])
        self.assertEqual(res.vias, [])
        self.assertEqual(res.zone, {})
        self.assertEqual(res.resistance("TP1.1", "TP1.1"), 0.0)
        with self.assertRaises(CopperError):
            solve_net(board, "N1", [{"TP1.1": 1.0}], Settings(cell=0.5))

    def test_joined_pads_same_ref_number(self) -> None:
        body = (
            '  (footprint "Test:Dual" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "U1" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at -4 0) (size 1 1) (layers "F.Cu") (net 1 "N1"))\n'
            '    (pad "1" smd rect (at 4 0) (size 1 1) (layers "F.Cu") (net 1 "N1"))\n'
            '  )\n'
            + _pad_fp("R1", "1", 10.0, 16.0, 1.0, 1.0)
            + '  (segment (start 6 10) (end 10 16) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 14 10) (end 10 16) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=20.0, h=20.0)
        res = solve_net(board, "N1", [{"U1.1": 2.0, "R1.1": -2.0}], Settings(cell=0.5, copper=0.035))
        self.assertIn("U1.1", res.joined)
        self.assertEqual(len(res.tracks), 2)
        self.assertAlmostEqual(res.tracks[0].current, 1.0, delta=0.001)
        self.assertAlmostEqual(res.tracks[1].current, 1.0, delta=0.001)

    def test_blind_via_and_track_in_zone(self) -> None:
        layers = (
            '    (0 "F.Cu" signal)\n'
            '    (1 "In1.Cu" signal)\n'
            '    (31 "B.Cu" signal)\n'
            '    (44 "Edge.Cuts" user)\n'
        )
        pts = [(2.0, 2.0), (14.0, 2.0), (14.0, 10.0), (2.0, 10.0)]
        body = (
            _zone_poly("In1.Cu", pts)
            + _pad_fp("P1", "1", 4.0, 6.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"')
            + _pad_fp("P2", "1", 12.0, 6.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"')
            + _pad_fp("P3", "1", 8.0, 6.0, 0.5, 0.5, layer="B.Cu", layers='"B.Cu"')
            + '  (via (at 4 6) (size 0.8) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 1))\n'
            + '  (via (at 12 6) (size 0.8) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 1))\n'
            + '  (segment (start 4 6) (end 12 6) (width 0.5) (layer "In1.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=16.0, h=12.0, layers=layers)
        # P3 on B.Cu is isolated because the via is blind (F.Cu to In1.Cu only).
        with self.assertRaises(CopperError):
            solve_net(board, "N1", [{"P1.1": 1.0, "P3.1": -1.0}], Settings(cell=0.5))
        # P1 to P2 works. The track lies in the zone, so it is no copper of its own.
        res = solve_net(board, "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=0.5, copper=0.035))
        self.assertEqual(res.tracks, [])
        self.assertGreater(len(res.zone), 0)
        self.assertLess(res.balance.node, 1e-6)
        self.assertLess(abs(res.balance.power), 0.001)

    def _strip(self, width: float, extra: str = "", off: float = 0.0) -> float:
        """Return the resistance of a zone strip of 28 mm between two pads, as a part of rho L / (w t)."""
        y = 5.0 + off
        body = (
            _zone_poly("F.Cu", [(5.0, y), (35.0, y), (35.0, y + width), (5.0, y + width)])
            + _pad_fp("P1", "1", 5.5, y + width / 2, 1.0, width)
            + _pad_fp("P2", "1", 34.5, y + width / 2, 1.0, width)
            + extra
        )
        res = solve_net(_wrap_board(body, w=40.0, h=20.0), "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=0.5, copper=0.035))
        return res.loss / (RHO_20 * 28.0 / (width * 0.035) * 1e3)

    def test_a_track_in_a_zone_is_not_counted_twice(self) -> None:
        for y0, y1, w in ((6.5, 6.5, 0.5), (6.53, 6.53, 2.0), (5.4, 7.6, 0.3)):
            track = '  (segment (start 7 %g) (end 32 %g) (width %g) (layer "F.Cu") (net 1))\n' % (y0, y1, w)
            self.assertAlmostEqual(self._strip(3.0, track), 1.0, delta=0.02)

    def test_a_narrow_strip_beside_the_grid(self) -> None:
        for width in (1.2, 2.3, 3.3):
            for off in (0.0, 0.07, 0.17, 0.31):
                self.assertAlmostEqual(self._strip(width, off=off), 1.0, delta=0.03)

    def test_a_track_starts_at_the_edge_of_the_pad(self) -> None:
        body = _pad_fp("P1", "1", 10.0, 10.0, 6.0, 6.0) + _pad_fp("P2", "1", 30.0, 10.0, 6.0, 6.0) + '  (segment (start 10 10) (end 30 10) (width 2) (layer "F.Cu") (net 1))\n'
        res = solve_net(_wrap_board(body, w=40.0, h=20.0), "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=0.5, copper=0.035))
        self.assertAlmostEqual(res.loss / (RHO_20 * 14.0 / (2.0 * 0.035) * 1e3), 1.0, delta=0.001)

    def test_each_spoke_of_a_thermal_relief_connects(self) -> None:
        # A 2 mm pad in a hole of 3 mm. Four spokes of 0.5 mm join it to the plane.
        plane = [(4, 4), (36, 4), (36, 36), (4, 36), (4, 4), (18.5, 18.5), (18.5, 21.5), (21.5, 21.5), (21.5, 18.5), (18.5, 18.5)]
        sides = {"E": (20.9, 19.75, 21.6, 20.25), "W": (18.4, 19.75, 19.1, 20.25), "S": (19.75, 20.9, 20.25, 21.6), "N": (19.75, 18.4, 20.25, 19.1)}

        def ohms(names: str) -> float:
            body = _zone_poly("F.Cu", plane) + "".join(_zone_poly("F.Cu", [(a, b), (c, b), (c, d), (a, d)]) for a, b, c, d in (sides[n] for n in names))
            body += _pad_fp("P1", "1", 20.0, 20.0, 2.0, 2.0) + _pad_fp("P2", "1", 5.0, 20.0, 2.0, 32.0)
            return solve_net(_wrap_board(body, w=40.0, h=40.0), "N1", [{"P1.1": 1.0, "P2.1": -1.0}], Settings(cell=0.5, copper=0.035)).loss

        one, four = ohms("E"), ohms("EWSN")
        self.assertLess(four, 0.55 * one)

    def test_a_track_that_touches_a_pad_or_a_via_only_with_its_round_end(self) -> None:
        # The centre line ends 0.15 mm before the pad and 0.2 mm before the ring of the via.
        body = (
            _pad_fp("A", "1", 5.0, 5.0, 2.0, 2.0)
            + _pad_fp("B", "1", 25.0, 5.0, 2.0, 2.0)
            + '  (segment (start 6.15 5) (end 14.4 5) (width 0.8) (layer "F.Cu") (net 1))\n'
            + '  (via (at 15 5) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net 1))\n'
            + '  (segment (start 15 5) (end 25 5) (width 0.8) (layer "F.Cu") (net 1))\n'
        )
        res = solve_net(_wrap_board(body, w=30.0, h=10.0), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5, copper=0.035))
        self.assertAlmostEqual(res.loss / (RHO_20 * (8.25 + 9.0) / (0.8 * 0.035) * 1e3), 1.0, delta=0.03)

    def _ohms(self, body: str, a: str = "A.1", b: str = "B.1", **size: float) -> float:
        board = _wrap_board(body, w=size.get("w", 40.0), h=size.get("h", 20.0))
        return solve_net(board, "N1", [{a: 1.0, b: -1.0}], Settings(cell=0.5, copper=0.035)).loss * 1e3

    @staticmethod
    def _seg(ax: float, ay: float, bx: float, by: float, w: float) -> str:
        return '  (segment (start %s %s) (end %s %s) (width %s) (layer "F.Cu") (net 1))\n' % (ax, ay, bx, by, w)

    def test_a_narrow_slanted_slot_keeps_two_zones_apart(self) -> None:
        pads = _pad_fp("A", "1", 5.6, 4.0, 0.8, 0.8) + _pad_fp("B", "1", 34.4, 11.4, 0.6, 0.6)
        for gap in (0.1, 0.2):
            zones = _zone_poly("F.Cu", [(5, 3), (35, 3), (35, 9), (5, 6)]) + _zone_poly("F.Cu", [(5, 6 + gap), (35, 9 + gap), (35, 12), (5, 12)])
            with self.subTest(gap=gap), self.assertRaises(CopperError) as caught:
                self._ohms(zones + pads)
            self.assertEqual(caught.exception.kind, "open")

    def test_overlapping_pads_are_joined(self) -> None:
        body = _pad_fp("A", "1", 5.0, 10.0, 1.0, 1.0) + _pad_fp("Q", "1", 20.0, 10.0, 2.0, 2.0) + _pad_fp("B", "1", 21.5, 10.0, 2.0, 2.0)
        self.assertAlmostEqual(self._ohms(body + self._seg(5, 10, 20, 10, 0.5)) / (RHO_20 * 13.5 / (0.5 * 0.035) * 1e6), 1.0, delta=0.005)

    def test_stacked_vias_are_joined(self) -> None:
        layers = '    (0 "F.Cu" signal)\n    (1 "In1.Cu" signal)\n    (2 "In2.Cu" signal)\n    (31 "B.Cu" signal)\n    (44 "Edge.Cuts" user)\n'
        body = _pad_fp("A", "1", 5, 10, 1, 1) + _pad_fp("B", "1", 25, 10, 1, 1, layer="B.Cu", layers='"B.Cu"')
        body += self._seg(5, 10, 15, 10, 0.5) + self._seg(15, 10, 25, 10, 0.5).replace("F.Cu", "B.Cu")
        for a, b in (("F.Cu", "In1.Cu"), ("In1.Cu", "B.Cu")):
            body += '  (via blind (at 15 10) (size 0.6) (drill 0.3) (layers "%s" "%s") (net 1))\n' % (a, b)
        res = solve_net(_wrap_board(body, w=30, h=20, layers=layers), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5))
        self.assertGreater(res.loss, 0.018)

    def test_tracks_that_touch_only_with_their_width(self) -> None:
        pads = _pad_fp("A", "1", 5, 10, 0.6, 0.6) + _pad_fp("B", "1", 25, 10, 0.6, 0.6)
        ends = self._ohms(pads + self._seg(5, 10, 15, 10, 0.5) + self._seg(15.4, 10, 25, 10, 0.5))
        whole = self._ohms(pads + self._seg(5, 10, 25, 10, 0.5))
        self.assertAlmostEqual(ends / whole, 1.0, delta=0.03)
        with self.assertRaises(CopperError):
            self._ohms(pads + self._seg(5, 10, 15, 10, 0.5) + self._seg(15.6, 10, 25, 10, 0.5))

    def test_a_track_that_touches_a_zone_only_with_its_width(self) -> None:
        zone = _zone_poly("F.Cu", [(14, 5), (30, 5), (30, 15), (14, 15)]) + _pad_fp("B", "1", 28, 10, 1, 1)
        for name, y, track in (("end", 10.0, self._seg(5, 10, 13.9, 10, 1.0)), ("side", 4.7, self._seg(5, 4.7, 25, 4.7, 1.0))):
            with self.subTest(name):
                self.assertLess(self._ohms(zone + track + _pad_fp("A", "1", 5, y, 1, 1)), 6.5)

    def test_a_track_over_a_gap_between_two_zones(self) -> None:
        for x in (20.0, 20.03, 20.08, 20.13):
            zones = _zone_poly("F.Cu", [(5, 5), (x, 5), (x, 15), (5, 15)]) + _zone_poly("F.Cu", [(x + 0.1, 5), (35, 5), (35, 15), (x + 0.1, 15)])
            pads = _pad_fp("A", "1", 6, 10, 1, 1) + _pad_fp("B", "1", 34, 10, 1, 1)
            with self.subTest(x=x):
                self.assertLess(self._ohms(zones + pads + self._seg(x - 3, 10, x + 3, 10, 2.0)), 3.0)

    def test_copper_that_is_drawn_twice_counts_once(self) -> None:
        pads = _pad_fp("A", "1", 5, 10, 0.2, 0.2) + _pad_fp("B", "1", 25, 10, 0.2, 0.2)
        one = self._ohms(pads + self._seg(5, 10, 25, 10, 0.5))
        self.assertAlmostEqual(self._ohms(pads + self._seg(5, 10, 25, 10, 0.5) + self._seg(25, 10, 5, 10, 0.5)) / one, 1.0, places=6)
        self.assertAlmostEqual(self._ohms(pads + self._seg(5, 10, 18, 10, 0.5) + self._seg(12, 10, 25, 10, 0.5)) / one, 1.0, places=6)

    def test_a_track_crosses_a_long_pad_near_its_end(self) -> None:
        body = _pad_fp("A", "1", 20, 10, 10, 1) + _pad_fp("B", "1", 35, 17, 1, 1)
        self.assertGreater(self._ohms(body + self._seg(22, 5, 26, 15, 0.3) + self._seg(26, 15, 35, 17, 0.3)), 1.0)

    def test_a_large_net_gets_a_note_when_its_cells_grow(self) -> None:
        body = _zone_poly("F.Cu", [(5, 5), (35, 5), (35, 15), (5, 15)]) + _pad_fp("A", "1", 6, 10, 1, 1) + _pad_fp("B", "1", 34, 10, 1, 1)
        board = _wrap_board(body, w=40, h=20)
        with mock.patch.object(copper, "MOST_CELLS", 2000):
            res = solve_net(board, "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5))
        self.assertTrue(any("very large" in n for n in res.notes), res.notes)
        self.assertFalse(any("very large" in n for n in solve_net(board, "N1", [], Settings(cell=0.5)).notes))

    def test_the_density_of_a_strip_that_is_narrower_than_a_cell(self) -> None:
        body = _zone_poly("F.Cu", [(5, 10), (25, 10), (25, 10.25), (5, 10.25)]) + _pad_fp("A", "1", 5, 10.125, 0.25, 0.25) + _pad_fp("B", "1", 25, 10.125, 0.25, 0.25)
        res = solve_net(_wrap_board(body, w=30, h=20), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5, copper=0.035))
        middle = [j for (_li, x, _y), j in res.zone.items() if 12 < x < 18]
        self.assertAlmostEqual(max(middle) * 0.25 * 0.035, 1.0, delta=0.1)

    def _loss_of_1a(self, body: str, w: float = 40, h: float = 40) -> float:
        res = solve_net(_wrap_board(body, w=w, h=h), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5, copper=0.035))
        self.assertLess(res.balance.node, 1e-6)
        self.assertAlmostEqual(sum(res.loss_map.values()), res.loss, delta=1e-9 * res.loss)
        self.assertAlmostEqual(res.resistance("A.1", "B.1"), res.loss, delta=1e-6 * res.loss)
        return res.loss

    @staticmethod
    def _track(ax: float, ay: float, bx: float, by: float, w: float) -> str:
        return f'  (segment (start {ax:.4f} {ay:.4f}) (end {bx:.4f} {by:.4f}) (width {w}) (layer "F.Cu") (net 1))\n'

    def test_short_segments_and_arcs_keep_their_length(self) -> None:
        for step, w, pad in ((0.4, 1.0, 0.2), (0.2, 3.0, 0.2), (0.4, 2.0, 1.0)):
            count = round(20 / step)
            body = _pad_fp("A", "1", 5, 10, pad, pad) + _pad_fp("B", "1", 25, 10, pad, pad)
            body += "".join(self._track(5 + k * step, 10, 5 + (k + 1) * step, 10, w) for k in range(count))
            with self.subTest(step=step, w=w):
                want = RHO_20 * (20 - pad) / (w * 0.035) * 1e3
                self.assertAlmostEqual(self._loss_of_1a(body, h=20), want, delta=0.01 * want)
        for r, w in ((2.0, 1.0), (5.0, 3.0)):
            body = _pad_fp("A", "1", 20 - r, 24, 0.2, 0.2) + _pad_fp("B", "1", 20 + r, 24, 0.2, 0.2)
            body += self._track(20 - r, 24, 20 - r, 20, w) + self._track(20 + r, 20, 20 + r, 24, w)
            body += f'  (arc (start {20 - r} 20) (mid 20 {20 - r}) (end {20 + r} 20) (width {w}) (layer "F.Cu") (net 1))\n'
            with self.subTest(r=r, w=w):
                want = RHO_20 * (2 * 3.9 + math.pi * r) / (w * 0.035) * 1e3
                self.assertAlmostEqual(self._loss_of_1a(body), want, delta=0.01 * want)

    def test_tracks_that_touch_only_with_their_width_still_join(self) -> None:
        body = _pad_fp("A", "1", 5, 10, 0.2, 0.2) + _pad_fp("B", "1", 25, 10.3, 0.2, 0.2)
        body += self._track(5, 10, 15, 10, 1.0) + self._track(15, 10.3, 25, 10.3, 1.0)
        want = RHO_20 * 19.8 / 0.035 * 1e3
        self.assertAlmostEqual(self._loss_of_1a(body, h=20), want, delta=0.02 * want)
        # a hairpin whose legs overlap: the ends of the legs are one piece of copper
        body = _pad_fp("A", "1", 5, 10, 0.2, 0.2) + _pad_fp("B", "1", 5, 10.3, 0.2, 0.2)
        body += self._track(5, 10, 25, 10, 1.0) + self._track(25, 10, 25, 10.3, 1.0) + self._track(25, 10.3, 5, 10.3, 1.0)
        self.assertLess(self._loss_of_1a(body, h=20), 0.05 * want)

    def test_a_track_over_a_zone_is_the_same_copper_as_a_zone(self) -> None:
        def box(x0: float, y0: float, x1: float, y1: float) -> str:
            return _zone_poly("F.Cu", [(x0, y0), (x1, y0), (x1, y1), (x0, y1)])

        wide = _pad_fp("A", "1", 6, 10, 1, 1) + _pad_fp("B", "1", 34, 10, 1, 1)
        slant = _zone_poly("F.Cu", [(5, 5), (15, 5), (25, 15), (5, 15)]) + _zone_poly("F.Cu", [(15.2, 5), (35, 5), (35, 15), (25.2, 15)])
        corner = _pad_fp("A", "1", 6, 7, 1, 1) + _pad_fp("B", "1", 34, 13, 1, 1)
        cases = {
            "across a gap at 45 degrees": (wide + slant, (17, 10, 23, 10, 4.0), box(17, 8, 23, 12)),
            "along a gap": (corner + box(5, 5, 35, 10) + box(5, 10.2, 35, 15), (10, 10.1, 30, 10.1, 1.0), box(10, 9.6, 30, 10.6)),
            "into a zone": (_pad_fp("A", "1", 10, 10, 0.6, 4) + _pad_fp("B", "1", 34, 10, 1, 4) + box(20, 5, 35, 15), (10, 10, 20.1, 10, 4.0), box(10, 8, 20.1, 12)),
        }
        for name, (body, track, same) in cases.items():
            with self.subTest(name):
                want = self._loss_of_1a(body + same, h=20)
                self.assertAlmostEqual(self._loss_of_1a(body + self._track(*track), h=20), want, delta=0.04 * want)

    def test_a_thin_track_reaches_a_zone(self) -> None:
        zone = _zone_poly("F.Cu", [(20, 5), (35, 5), (35, 15), (20, 15)]) + _pad_fp("B", "1", 34, 10, 1, 4)
        for w in (0.03, 0.1):
            for end in (10.0, 13.33):
                with self.subTest(w=w, end=end):
                    body = _pad_fp("A", "1", 10, 10, 0.2, 0.2) + zone + self._track(10, 10, 20.3, end, w)
                    long = math.hypot(10.3, end - 10) * 10 / 10.3 - 0.1
                    want = RHO_20 * long / (w * 0.035) * 1e3
                    self.assertAlmostEqual(self._loss_of_1a(body, h=20), want, delta=0.06 * want)

    def test_a_pad_that_ends_just_before_a_zone(self) -> None:
        zone = _zone_poly("F.Cu", [(20, 5), (35, 5), (35, 15), (20, 15)]) + _pad_fp("B", "1", 34, 10, 1, 4)
        for w in (0.2, 0.5):
            for k in range(50):
                x = 19.103 + 0.02 * k
                with self.subTest(w=w, x=x):
                    self.assertLess(self._loss_of_1a(_pad_fp("A", "1", x, 10, 0.6, 0.6) + zone + self._track(x, 10, 21, 10, w), h=20), 3e-3)

    def test_a_track_leaves_the_zone_of_a_very_large_board(self) -> None:
        zone = _zone_poly("F.Cu", [(5.013, 5.013), (35.013, 5.013), (35.013, 35.013), (5.013, 35.013)])
        body = zone + _pad_fp("A", "1", 10, 20, 1, 1) + _pad_fp("B", "1", 30, 12, 1, 1, layer="B.Cu", layers='"B.Cu"')
        for w in (0.2, 1.0):
            for out in (1.5, 3.0, 6.0):
                x = 35.013 + out  # the via lies outside the box of the zone and the pads
                board = _wrap_board(body + self._track(34, 20, x, 20, w) + self._track(x, 20, 30, 12, 0.5).replace("F.Cu", "B.Cu")
                                    + f'  (via (at {x} 20) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))\n', w=60, h=60)
                fine = 0.0
                for most in (3000000, 1300, 400):
                    with self.subTest(w=w, out=out, most=most), mock.patch.object(copper, "MOST_CELLS", most):
                        loss = solve_net(board, "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5, copper=0.035)).loss
                        fine = fine or loss
                        self.assertAlmostEqual(loss, fine, delta=0.05 * fine)

    def test_tracks_that_overlap_side_by_side_count_once(self) -> None:
        for off, w in ((0.5, 1.0), (0.05, 1.0), (0.02, 0.5)):
            body = _pad_fp("A", "1", 5, 10, 0.2, 2) + _pad_fp("B", "1", 15, 10, 0.2, 2)
            body += self._track(5, 10, 15, 10, w) + self._track(5, 10 + off, 15, 10 + off, w)
            res = solve_net(_wrap_board(body, h=20), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5, copper=0.035))
            want = RHO_20 * 9.8 / ((w + off) * 0.035) * 1e3
            with self.subTest(off=off, w=w):
                self.assertAlmostEqual(res.loss, want, delta=0.02 * want)
                self.assertIn(copper.BESIDE, res.notes)

    def _mohm(self, body: str, a: str = "A.1", b: str = "B.1") -> float:
        res = solve_net(_wrap_board(body, w=20, h=20), "N1", [{a: 1.0, b: -1.0}], Settings(cell=0.5, copper=0.035))
        return res.resistance(a, b) * 1e3

    # The numbers in the next tests come from finite differences on the union of the copper, with cells of 0.025 mm.
    def test_a_thin_track_on_a_wide_track_that_leaves_a_zone(self) -> None:
        body = _pad_fp("A", "1", 3.6, 4, 0.8, 0.8) + _pad_fp("B", "1", 10.287, 10, 0.8, 0.8)
        for x0, y0, x1, y1 in ((3, 3, 6, 10.566), (6.887, 6.071, 10.887, 11)):
            body += _zone_poly("F.Cu", [(x0, y0), (x1, y0), (x1, y1), (x0, y1)])
        body += self._track(4.084, 7.871, 7.359, 6.937, 0.3) + self._track(7.359, 6.937, 7.051, 7.943, 2)
        self.assertAlmostEqual(self._mohm(body), 2.313, delta=0.08 * 2.313)

    def test_a_thin_track_that_starts_in_a_wide_one(self) -> None:
        cases = (  # wide, thin, end of the thin track, end of the wide track
            (2, 0.25, (12, 10), 10, 3.310), (3, 0.5, (11.75, 10), 10, 1.113), (1, 0.7, (12, 10), 10, 3.351),
            (2, 0.5, (10, 13), 15, 2.990), (2, 0.5, (10, 13), 10, 3.014),
        )
        for wide, thin, (x, y), end, mohm in cases:
            body = _pad_fp("A", "1", 5, 10, wide, wide) + _pad_fp("B", "1", x, y, thin, thin)
            body += self._track(5, 10, end, 10, wide) + self._track(10, 10, x, y, thin)
            with self.subTest(wide=wide, thin=thin, x=x, end=end):
                self.assertAlmostEqual(self._mohm(body), mohm, delta=(0.02 if y == 10 else 0.08) * mohm)

    def test_a_thin_track_that_ends_beside_the_centre_line_of_a_wide_one(self) -> None:
        for wide, thin, x0, x1, mohm in ((5, 0.25, 12.2, 13, 1.717), (3, 0.5, 11.3, 13, 2.346), (1, 0.25, 10.4, 11, 3.461)):
            body = _pad_fp("A", "1", 5, 10, wide, wide) + _pad_fp("B", "1", x1, 10, thin, thin)
            body += self._track(5, 10, 10, 10, wide) + self._track(x0, 10, x1, 10, thin)
            with self.subTest(wide=wide, thin=thin):
                self.assertAlmostEqual(self._mohm(body), mohm, delta=0.02 * mohm)

    def test_a_split_in_the_wide_track_changes_nothing_for_a_thin_one(self) -> None:
        def ohms(cuts: tuple, end: float, thin: str, pad: str) -> float:
            xs = (5.0, *cuts, end)
            wide = "".join(self._track(a, 10, b, 10, 5) for a, b in zip(xs, xs[1:]))
            return self._mohm(_pad_fp("A", "1", 5, 10, 5, 5) + pad + wide + thin)

        off_end = (10.0, self._track(12.2, 10, 13, 10, 0.25), _pad_fp("B", "1", 13, 10, 0.25, 0.25))
        side = (15.0, self._track(10, 12.2, 10, 14, 0.25), _pad_fp("B", "1", 10, 14, 0.25, 0.25))
        for name, place, cuts in (("end", off_end, (9.9,)), ("end", off_end, (8.0, 9.0, 9.5)), ("side", side, (10.0,)), ("side", side, (9.9, 10.1))):
            with self.subTest(name=name, cuts=cuts):
                whole = ohms((), *place)
                self.assertAlmostEqual(ohms(cuts, *place), whole, delta=0.02 * whole)

    def test_a_thin_track_beside_the_end_of_a_step_in_the_width(self) -> None:
        def ohms(thin: str, pad: str, end: float) -> float:
            return self._mohm(_pad_fp("A", "1", 5, 10, 5, 5) + pad + self._track(5, 10, 10, 10, 5) + self._track(10, 10, end, 10, 1) + thin)

        side = ohms(self._track(10.5, 10.3, 10.5, 12.8, 0.25), _pad_fp("B", "1", 10.5, 12.8, 0.25, 0.25), 10.5)
        self.assertAlmostEqual(side, 1.288, delta=0.18 * 1.288)  # from finite differences with cells of 0.0125 mm
        pad = _pad_fp("B", "1", 13, 10, 0.25, 0.25)
        on, past = (ohms(self._track(x, 10, 13, 10, 0.25), pad, 11) for x in (11.0, 11.002))
        self.assertAlmostEqual(past, on, delta=0.02 * on)

    def test_a_third_track_joins_where_two_run_side_by_side(self) -> None:
        body = _pad_fp("A", "1", 5.573, 4.007, 0.6, 0.6) + _pad_fp("B", "1", 11.2, 7.826, 0.6, 0.6)
        body += self._track(5.573, 4.007, 10.34, 5.311, 0.5) + self._track(10.34, 5.311, 7.716, 4.544, 0.8) + self._track(7.716, 4.544, 11.2, 7.826, 0.5)
        self.assertAlmostEqual(self._mohm(body), 5.848, delta=0.08 * 5.848)

    def test_two_tracks_that_go_apart_at_a_small_angle(self) -> None:
        body = _pad_fp("A", "1", 5, 10, 0.6, 0.6) + _pad_fp("B", "1", 15, 10, 0.2, 0.2) + _pad_fp("C", "1", 15, 10.3, 0.2, 0.2)
        body += self._track(5, 10, 15, 10, 0.2) + self._track(5, 10, 15, 10.3, 0.2)
        self.assertAlmostEqual(self._mohm(body), 18.352, delta=0.05 * 18.352)
        self.assertAlmostEqual(self._mohm(body, "B.1", "C.1"), 14.628, delta=0.12 * 14.628)

    def test_an_acute_corner(self) -> None:
        for deg, mohm in ((20, 5.399), (45, 7.090)):
            x, y = 5 + 8 * math.cos(math.radians(deg)), 10 + 8 * math.sin(math.radians(deg))
            body = _pad_fp("A", "1", 13, 10, 0.2, 0.2) + _pad_fp("B", "1", x, y, 0.2, 0.2) + self._track(13, 10, 5, 10, 1) + self._track(5, 10, x, y, 1)
            with self.subTest(deg=deg):
                self.assertAlmostEqual(self._mohm(body), mohm, delta=0.08 * mohm)

    def test_short_segments_side_by_side_count_once(self) -> None:
        for off, mohm in ((0.05, 4.328), (0.5, 3.029)):
            for shift in (0.0, 0.2):
                body = _pad_fp("A", "1", 5.2, 10, 0.4, 2.4) + _pad_fp("B", "1", 14.8, 10, 0.4, 2.4)
                for k in range(25):
                    x = 5 + 0.4 * k
                    body += self._track(x, 10, x + 0.4, 10, 1) + self._track(x + shift, 10 + off, x + shift + 0.4, 10 + off, 1)
                with self.subTest(off=off, shift=shift):
                    self.assertAlmostEqual(self._mohm(body), mohm, delta=0.02 * mohm)

    def test_three_tracks_side_by_side_count_once(self) -> None:
        for offs, mohm in (((0, 0.3, 0.6), 2.840), ((0, 0.6, 0.3), 2.840), ((0, 0.1, 0.2), 3.787)):
            body = _pad_fp("A", "1", 5.2, 10.3, 0.4, 2) + _pad_fp("B", "1", 14.8, 10.3, 0.4, 2)
            body += "".join(self._track(5, 10 + o, 15, 10 + o, 1) for o in offs)
            with self.subTest(offs=offs):
                self.assertAlmostEqual(self._mohm(body), mohm, delta=0.03 * mohm)

    def test_a_track_over_the_tip_of_a_zone(self) -> None:
        body = _zone_poly("F.Cu", [(11.63, 4.896), (12.105, 4.68), (7.312, 9.183)])
        body += _pad_fp("A", "1", 5.503, 9.142, 0.6, 0.6) + _pad_fp("B", "1", 13.701, 9.374, 0.8, 0.8) + self._track(13.701, 9.374, 5.503, 9.142, 0.15)
        self.assertAlmostEqual(self._mohm(body), 24.625, delta=0.03 * 24.625)

    def test_a_thin_track_crosses_the_round_end_of_a_wide_track(self) -> None:
        body = _pad_fp("A", "1", 5, 10, 0.4, 0.4) + _pad_fp("B", "1", 10, 15, 0.4, 0.4)
        body += self._track(5, 10, 14, 10, 0.2) + self._track(10, 10.3, 10, 15, 1)
        self.assertAlmostEqual(self._mohm(body), 13.493, delta=0.06 * 13.493)

    def test_a_thin_track_between_two_zones(self) -> None:
        def box(x0: float, x1: float) -> str:
            return _zone_poly("F.Cu", [(x0, 5), (x1, 5), (x1, 15), (x0, 15)])

        body = _pad_fp("A", "1", 4, 10, 1, 1) + _pad_fp("B", "1", 20, 10, 1, 1) + box(3, 12.013) + box(13.013, 21)
        for w, mohm in ((0.15, 6.676), (0.2, 5.330), (0.5, 2.895)):  # from finite differences with cells of 0.025 mm
            with self.subTest(w=w):
                self.assertAlmostEqual(self._loss_of_1a(body + self._track(8, 8, 16, 14.01, w)) * 1e3, mohm, delta=0.05 * mohm)

    def test_the_density_beside_a_slit(self) -> None:
        for y0 in (5.0, 5.04, 5.11):
            m = y0 + 0.5
            slit = [(20, y0), (20, m - 0.05), (18, m - 0.05), (18, m + 0.05), (22, m + 0.05), (22, m - 0.05), (20, m - 0.05), (20, y0)]
            body = _zone_poly("F.Cu", [(5, y0)] + slit + [(35, y0), (35, y0 + 1), (5, y0 + 1)])
            body += _pad_fp("A", "1", 5.5, m, 1, 1) + _pad_fp("B", "1", 34.5, m, 1, 1)
            res = solve_net(_wrap_board(body, w=40, h=20), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5, copper=0.035))
            with self.subTest(y0=y0):
                self.assertAlmostEqual(max(j for (_l, x, _y), j in res.zone.items() if 16 < x < 24), 1 / (0.9 * 0.035), delta=0.15 / (0.9 * 0.035))

    def test_an_unknown_net_with_currents_is_refused(self) -> None:
        with self.assertRaises(CopperError):
            solve_net(_wrap_board(_pad_fp("A", "1", 5, 5, 1, 1), w=10, h=10), "N9", [{"A.1": 1.0}])

    def test_currents_that_cannot_be_right_are_refused(self) -> None:
        body = _pad_fp("A", "1", 2.0, 5.0, 0.5, 0.5) + _pad_fp("B", "1", 12.0, 5.0, 0.5, 0.5)
        board = _wrap_board(body + '  (segment (start 2 5) (end 12 5) (width 0.5) (layer "F.Cu") (net 1))\n', w=15.0, h=10.0)
        for amps in ({"A.1": 1.0}, {"A.1": float("nan"), "B.1": -1.0}, {"A.1": float("inf"), "B.1": -1.0}):
            with self.subTest(amps=amps), self.assertRaises(CopperError) as caught:
                solve_net(board, "N1", [amps], Settings(cell=0.5))
            self.assertEqual(caught.exception.kind, "currents")

    def test_a_track_beside_a_pad_stays_open(self) -> None:
        body = _pad_fp("A", "1", 5.0, 5.0, 2.0, 2.0) + _pad_fp("B", "1", 25.0, 5.0, 2.0, 2.0)
        body += '  (segment (start 6.45 5) (end 25 5) (width 0.8) (layer "F.Cu") (net 1))\n'
        with self.assertRaises(CopperError) as caught:
            solve_net(_wrap_board(body, w=30.0, h=10.0), "N1", [{"A.1": 1.0, "B.1": -1.0}], Settings(cell=0.5))
        self.assertEqual(caught.exception.kind, "open")

    def test_cancel_event_raises(self) -> None:
        ev = threading.Event()
        ev.set()
        body = (
            _pad_fp("R1", "1", 2.0, 5.0, 0.02, 0.02)
            + _pad_fp("R2", "1", 12.0, 5.0, 0.02, 0.02)
            + '  (segment (start 2 5) (end 12 5) (width 0.5) (layer "F.Cu") (net 1))\n'
        )
        board = _wrap_board(body, w=15.0, h=10.0)
        with self.assertRaises(Cancelled):
            solve_net(board, "N1", [{"R1.1": 1.0, "R2.1": -1.0}], Settings(cell=0.5), cancel=ev)


if __name__ == "__main__":
    unittest.main()
