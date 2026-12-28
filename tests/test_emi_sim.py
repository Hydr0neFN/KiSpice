"""Tests for kispice.layout.planes and kispice.sim.emi (frozen limits P1, S1-S8)."""

from __future__ import annotations

import cmath
import json
import math
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import List, Sequence, Tuple
from unittest import mock

from kispice.emi import Segment, find_rhythm, loop_area
from kispice.expr import ExprError, Wave
from kispice.kicad.board import Board
from kispice.kicad.design import Component, Design, Pin
from kispice.layout.gaps import GapReport
from kispice.layout.planes import board_area, board_box, layer_plane, nearest_plane
from kispice.ngspice.engine import Cancelled
from kispice.parts.model import Model, Param
from kispice.sim import emi as emi_sim
from kispice.sim.emi_compare import compare
from kispice.thermal.grid import Settings
from tests.test_currents import _pad_fp, _wrap_board, _zone_poly
from tests.test_emi_core import _exact_line_total_1d


def _board_from_text(text: str) -> Board:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return Board(path)


def _design(specs):
    """Build a minimal Design from {ref: [(pin_num, net), ...]}."""
    d = Design(name="test")
    for ref, pin_list in specs.items():
        comp = Component(ref=ref, value="")
        d.components[ref] = comp
        for num, net in pin_list:
            pin = Pin(ref=ref, number=num, name="", type="passive", net=net)
            comp.pins[num] = pin
            d.nets.setdefault(net, []).append(pin)
    return d


class _FakeResult:
    """Minimal transient stand-in for Result supporting capture()."""

    def __init__(self, design, currents, kind="tran", supplies=None, loads=(), bench=None, generators=(), tags=None, lines=()):
        self.design = design
        self.kind = kind
        self._currents = dict(currents)  # positive INTO the part
        self.deck = SimpleNamespace(
            currents={k: (k, 1.0) for k in currents},
            supplies=dict(supplies or {}),
            loads=list(loads),
            generators=list(generators),
            tags=dict(tags or {}),
            lines=list(lines),
            instruments={},
        )
        self._currents.update(bench or {})
        self.models = {}
        self.unsure = set()
        self.lost = set()

    def trace(self, text):
        assert text.startswith("I(") and text.endswith(")")
        key = text[2:-1]
        if key not in self._currents:
            raise ExprError("missing %s" % key)
        return self._currents[key]


def _biot_savart_wire(
    pt: Tuple[float, float, float],
    segs: Sequence[Tuple[Tuple[float, float, float], Tuple[float, float, float], complex]],
) -> Tuple[complex, complex, complex]:
    """Independent finite straight-wire Biot-Savart formula in A/m."""
    px, py, pz = pt
    hx = hy = hz = 0j
    inv_4pi = 1.0 / (4.0 * math.pi)
    for (x1, y1, z1), (x2, y2, z2), cur in segs:
        lx, ly, lz = x2 - x1, y2 - y1, z2 - z1
        length = math.sqrt(lx * lx + ly * ly + lz * lz)
        if length == 0.0 or cur == 0j:
            continue
        ux, uy, uz = lx / length, ly / length, lz / length
        ax, ay, az = px - x1, py - y1, pz - z1
        bx, by, bz = px - x2, py - y2, pz - z2
        cx = uy * az - uz * ay
        cy = uz * ax - ux * az
        cz = ux * ay - uy * ax
        d2 = cx * cx + cy * cy + cz * cz
        if d2 == 0.0:
            continue
        s1 = ax * ux + ay * uy + az * uz
        s2 = bx * ux + by * uy + bz * uz
        r1 = math.sqrt(s1 * s1 + d2)
        r2 = math.sqrt(s2 * s2 + d2)
        s = cur * inv_4pi * (s1 / r1 - s2 / r2) / d2
        hx += s * cx
        hy += s * cy
        hz += s * cz
    return hx, hy, hz


def _trapezoid_wave(
    f0: float,
    amp: float = 1.0,
    periods: int = 6,
    pts_per_period: int = 64,
    tr_frac: float = 0.05,
    duty: float = 0.5,
) -> Tuple[List[float], List[float]]:
    period = 1.0 / f0
    tr = tr_frac * period
    w = duty * period
    t_end = periods * period
    ts = sorted({
        0.0,
        t_end,
        *[k * period + dt for k in range(periods) for dt in (0.0, tr, w, w + tr) if k * period + dt <= t_end],
        *[i * t_end / (periods * pts_per_period) for i in range(periods * pts_per_period)],
    })
    vs: List[float] = []
    for t in ts:
        u = t % period
        if u < tr:
            vs.append(amp * u / tr)
        elif u < w:
            vs.append(amp)
        elif u < w + tr:
            vs.append(amp * (1.0 - (u - w) / tr))
        else:
            vs.append(0.0)
    return ts, vs


def _wave_line(ts: Sequence[float], vs: Sequence[float], freq: float, period: float) -> float:
    """Peak of one harmonic of the last period, by a fine midpoint sum over the samples."""
    end = ts[-1]
    n = 20000
    total = 0j
    at = 0
    for i in range(n):
        t = end - period + (i + 0.5) * period / n
        while at + 2 < len(ts) and ts[at + 1] < t:
            at += 1
        v = vs[at] + (vs[at + 1] - vs[at]) * (t - ts[at]) / (ts[at + 1] - ts[at])
        total += v * cmath.exp(-2j * math.pi * freq * t)
    return 2.0 * abs(total) / n


def _rect_loop_board(layer: str = "F.Cu", x0: float = 10.0, y0: float = 10.0, w: float = 20.0, h: float = 10.0, board_w: float = 40.0, board_h: float = 30.0) -> Board:
    """Two parts, two tracks forming a 20 x 10 mm rectangle on `layer`."""
    x1 = x0 + w
    y1 = y0 + h
    layers_attr = f'"{layer}"'
    body = (
        _pad_fp("U1", "1", x0, y0, 0.2, 0.2, layer=layer, layers=layers_attr, net='1 "N1"')
        + _pad_fp("U1", "2", x0, y1, 0.2, 0.2, layer=layer, layers=layers_attr, net='2 "N2"')
        + _pad_fp("U2", "1", x1, y0, 0.2, 0.2, layer=layer, layers=layers_attr, net='1 "N1"')
        + _pad_fp("U2", "2", x1, y1, 0.2, 0.2, layer=layer, layers=layers_attr, net='2 "N2"')
        + f'  (segment (start {x0} {y0}) (end {x1} {y0}) (width 0.3) (layer "{layer}") (net 1))\n'
        + f'  (segment (start {x0} {y1}) (end {x1} {y1}) (width 0.3) (layer "{layer}") (net 2))\n'
    )
    stackup = (
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "core") (thickness 1.5))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
    )
    return _wrap_board(body, w=board_w, h=board_h, stackup=stackup)


def _rect_plane_board(board_w: float = 40.0, board_h: float = 30.0) -> Board:
    """20 x 10 mm signal over a solid GND plane on B.Cu 1.5 mm below."""
    nets = '  (net 0 "")\n  (net 1 "SIG")\n  (net 2 "GND")\n'
    pts = [(1.0, 1.0), (board_w - 1.0, 1.0), (board_w - 1.0, board_h - 1.0), (1.0, board_h - 1.0)]
    body = (
        _zone_poly("B.Cu", pts, net=2, net_name="GND")
        + _pad_fp("U1", "1", 10.0, 15.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"', net='1 "SIG"')
        + _pad_fp("U1", "2", 10.0, 15.0, 0.8, 0.8, shape="circle", layer="F.Cu", layers='"*.Cu"', net='2 "GND"', drill="0.4")
        + _pad_fp("U2", "1", 30.0, 15.0, 0.5, 0.5, layer="F.Cu", layers='"F.Cu"', net='1 "SIG"')
        + _pad_fp("U2", "2", 30.0, 15.0, 0.8, 0.8, shape="circle", layer="F.Cu", layers='"*.Cu"', net='2 "GND"', drill="0.4")
        + '  (segment (start 10 15) (end 30 15) (width 0.3) (layer "F.Cu") (net 1))\n'
    )
    stackup = (
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "core") (thickness 1.5))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
    )
    return _wrap_board(body, w=board_w, h=board_h, stackup=stackup, nets=nets)


def _four_layer_board() -> Board:
    pts = [(2.0, 2.0), (38.0, 2.0), (38.0, 28.0), (2.0, 28.0)]  # 36 x 26 = 936 mm2
    # Wait: 40 x 30 = 1200 mm2; 90% = 1080 mm2 -> use (1.0, 1.0) to (39.0, 29.0) = 38 x 28 = 1064 ~ 88.7%
    # Use (1.0, 1.0) to (39.0, 29.4) -> 38 * 28.4 = 1079.2 mm2 ~ 89.93 %
    pts = [(1.0, 1.0), (39.0, 1.0), (39.0, 29.4), (1.0, 29.4)]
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
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "prepreg") (thickness 0.2))\n'
        '    (layer "In1.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 2" (type "core") (thickness 1.06))\n'
        '    (layer "In2.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 3" (type "prepreg") (thickness 0.2))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
        '  (net 0 "")\n'
        '  (net 1 "GND")\n'
        '  (gr_line (start 0 0) (end 40 0) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 0) (end 40 30) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 40 30) (end 0 30) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 0 30) (end 0 0) (width 0.1) (layer "Edge.Cuts"))\n'
        + _zone_poly("In1.Cu", pts, net=1, net_name="GND")
        + ')\n'
    )
    return _board_from_text(text)


def _check_no_forbidden_words(tc: unittest.TestCase, ans: dict) -> None:
    texts = list(ans["notes"])
    for ln in ans["lines"]:
        if ln["refused"]:
            texts.append(ln["refused"])
    for lp in ans["loops"]:
        if lp["refused"]:
            texts.append(lp["refused"])
    for word in (" pass ", " fail ", " good ", " bad "):
        for text in texts:
            padded = " %s " % text.lower().replace(".", " ").replace(",", " ").replace(":", " ")
            tc.assertNotIn(word, padded, f"Forbidden word {word!r} in {text!r}")


class TestPlanes(unittest.TestCase):
    def test_p1_nearest_plane_four_and_two_layer(self) -> None:
        # P1: 4 layers, GND zone on In1.Cu with ~90 % of board; front and back both find In1.Cu.
        b4 = _four_layer_board()
        self.assertEqual(board_box(b4), (0.0, 0.0, 40.0, 30.0))
        self.assertAlmostEqual(board_area(b4), 1200.0, delta=12.0)

        p_front = nearest_plane(b4, side="front")
        self.assertIsNotNone(p_front)
        self.assertEqual(p_front.layer, "In1.Cu")
        self.assertEqual(p_front.net, "GND")
        self.assertAlmostEqual(p_front.share, 0.9, delta=0.02)
        self.assertAlmostEqual(p_front.thickness, 0.035e-3, places=9)

        p_back = nearest_plane(b4, side="back")
        self.assertIsNotNone(p_back)
        self.assertEqual(p_back.layer, "In1.Cu")
        self.assertAlmostEqual(p_back.share, 0.9, delta=0.02)

        # 2-layer board with 30 % filled zone on B.Cu: default least=0.6 -> None.
        nets = '  (net 0 "")\n  (net 1 "GND")\n'
        pts_30 = [(0.0, 0.0), (12.0, 0.0), (12.0, 30.0), (0.0, 30.0)]  # 360 / 1200 = 30 %
        b2 = _wrap_board(_zone_poly("B.Cu", pts_30, net=1, net_name="GND"), w=40.0, h=30.0, nets=nets)
        self.assertIsNone(nearest_plane(b2, side="front", least=0.6))
        lp = layer_plane(b2, "B.Cu")
        self.assertIsNotNone(lp)
        self.assertAlmostEqual(lp.share, 0.3, delta=0.02)


class TestEmiSim(unittest.TestCase):
    def _loop_result(self, f0: float = 1e6, amp: float = 1.0, periods: int = 6):
        ts, vs = _trapezoid_wave(f0, amp=amp, periods=periods, tr_frac=0.05)
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        # Current flows clockwise: U1.1 -> U2.1 on N1, U2.2 -> U1.2 on N2.
        # Into the part: U1.1 = -i, U2.1 = +i, U2.2 = -i, U1.2 = +i.
        w_pos = Wave(ts, vs, "time")
        w_neg = Wave(ts, [-v for v in vs], "time")
        return _FakeResult(design, {"U1.1": w_neg, "U1.2": w_pos, "U2.1": w_pos, "U2.2": w_neg})

    def test_s1_field_matches_finite_wire_sum(self) -> None:
        # S1: 20 x 10 mm rectangle on F.Cu, no plane, trapezoid 1 A, 1 MHz; |H| near middle within 2 %.
        board = _rect_loop_board(layer="F.Cu", x0=10.0, y0=10.0, w=20.0, h=10.0)
        res = self._loop_result(f0=1e6, amp=1.0, periods=6)
        cap = emi_sim.capture(res, board, lines=[1e6])
        mod = emi_sim.model(cap, board, plane="none", side="front", settings=Settings(cell=0.5, copper=0.035))
        ans = mod.answer(height=5.0)
        json.dumps(ans, allow_nan=False)
        _check_no_forbidden_words(self, ans)

        ln = ans["lines"][0]
        self.assertEqual(ln["refused"], "")
        g = ans["grid"]
        # Pick the grid point closest to the middle of the rectangle (20, 15) mm.
        ix = round((20.0 - g["x0"]) / g["dx"])
        iy = round((15.0 - g["y0"]) / g["dy"])
        xb = g["x0"] + ix * g["dx"]
        yb = g["y0"] + iy * g["dy"]
        got_h = ln["h"][iy][ix]

        # Independent Biot-Savart sum over the actual 3D wires (tracks + part leads).
        z_probe = mod._z_viewer + 5.0e-3
        pt_m = (xb * 1e-3, -yb * 1e-3, z_probe)
        raw_segs = [(s.start, s.end, s.current) for s in mod._bc.lines[0]]
        hx, hy, hz = _biot_savart_wire(pt_m, raw_segs)
        expected_h = math.sqrt(abs(hx) ** 2 + abs(hy) ** 2 + abs(hz) ** 2)
        rel_err = abs(got_h - expected_h) / expected_h
        self.assertLess(rel_err, 0.02, f"got={got_h:.4g}, expected={expected_h:.4g}, err={rel_err:.4%}")

    def test_s2_plane_reduces_30mhz_and_matches_images(self) -> None:
        # S2: 30 MHz with GND plane on B.Cu (1.5 mm below) falls >= 2x vs no plane, and within 3 % of images.
        f0 = 1e6
        # Use duty=0.43 so even harmonic 30 has real non-zero amplitude (not zero by symmetry).
        ts, vs = _trapezoid_wave(f0, amp=1.0, periods=6, tr_frac=0.05, duty=0.43)
        w_pos = Wave(ts, vs, "time")
        w_neg = Wave(ts, [-v for v in vs], "time")

        # Without plane (20 x 10 mm open loop).
        b_open = _rect_loop_board(layer="F.Cu", x0=10.0, y0=10.0, w=20.0, h=10.0)
        d_open = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        r_open = _FakeResult(d_open, {"U1.1": w_neg, "U1.2": w_pos, "U2.1": w_pos, "U2.2": w_neg})
        m_open = emi_sim.model(
            emi_sim.capture(r_open, b_open, lines=[30e6]),
            b_open,
            plane="none",
            side="front",
            settings=Settings(cell=0.5, copper=0.035),
        )
        a_open = m_open.answer(height=5.0)
        peak_open = a_open["lines"][0]["peak"]

        # With solid GND plane on B.Cu (1.5 mm below).
        b_plane = _rect_plane_board()
        d_plane = _design({"U1": [("1", "SIG"), ("2", "GND")], "U2": [("1", "SIG"), ("2", "GND")]})
        r_plane = _FakeResult(d_plane, {"U1.1": w_neg, "U1.2": w_pos, "U2.1": w_pos, "U2.2": w_neg})
        m_plane = emi_sim.model(
            emi_sim.capture(r_plane, b_plane, lines=[30e6]),
            b_plane,
            plane="auto",
            side="front",
            settings=Settings(cell=0.5, copper=0.035),
        )
        self.assertIsNotNone(m_plane.plane)
        a_plane = m_plane.answer(height=5.0)
        json.dumps(a_plane, allow_nan=False)
        ln = a_plane["lines"][0]
        self.assertEqual(ln["refused"], "")
        peak_plane = ln["peak"]
        self.assertLessEqual(peak_plane * 2.0, peak_open, f"open={peak_open}, plane={peak_plane}")

        # Independent Biot-Savart sum with perfect image plane at z = 0.
        z_probe = m_plane._z_viewer + 5.0e-3
        at_x, at_y = ln["at"]
        pt_m = (at_x * 1e-3, -at_y * 1e-3, z_probe)
        img_segs = []
        for s in m_plane._bc.lines[0]:
            img_segs.append((s.start, s.end, s.current))
            img_segs.append(((s.start[0], s.start[1], -s.start[2]), (s.end[0], s.end[1], -s.end[2]), -s.current))
        hx, hy, hz = _biot_savart_wire(pt_m, img_segs)
        expected = math.sqrt(abs(hx) ** 2 + abs(hy) ** 2 + abs(hz) ** 2)
        rel_err = abs(peak_plane - expected) / expected
        self.assertLess(rel_err, 0.03, f"got={peak_plane:.4g}, expected={expected:.4g}, err={rel_err:.4%}")

    def test_low_frequency_over_a_plane_gives_a_note(self) -> None:
        design = _design({"U1": [("1", "SIG"), ("2", "GND")], "U2": [("1", "SIG"), ("2", "GND")]})
        for f0, low in ((5e3, True), (1e6, False)):
            with self.subTest(f0=f0):
                ts, vs = _trapezoid_wave(f0, amp=1.0, periods=6, tr_frac=0.05)
                w_pos, w_neg = Wave(ts, vs, "time"), Wave(ts, [-v for v in vs], "time")
                res = _FakeResult(design, {"U1.1": w_neg, "U1.2": w_pos, "U2.1": w_pos, "U2.2": w_neg})
                board = _rect_plane_board()
                notes = emi_sim.model(emi_sim.capture(res, board, lines=[f0]), board, settings=Settings(cell=0.5, copper=0.035)).answer()["notes"]
                self.assertEqual(any(n.startswith("At 5 kHz the field over the plane is about 1 % exact") for n in notes), low, notes)

    def test_s3_hot_loop_area_matches_rectangle(self) -> None:
        # S3: area of the hot loop of S1 within 2 % of 20 * 10 = 200 mm2.
        board = _rect_loop_board(layer="F.Cu", x0=10.0, y0=10.0, w=20.0, h=10.0)
        res = self._loop_result(f0=1e6, amp=1.0, periods=6)
        cap = emi_sim.capture(res, board, lines=[1e6])
        mod = emi_sim.model(cap, board, plane="none", side="front", settings=Settings(cell=0.5, copper=0.035))
        ans = mod.answer(height=5.0)
        self.assertTrue(ans["loops"], "expected at least one hot loop")
        lp = ans["loops"][0]
        self.assertEqual(lp["refused"], "")
        expected_area = 200.0
        rel_err = abs(lp["area"] - expected_area) / expected_area
        self.assertLess(rel_err, 0.02, f"area={lp['area']}, expected={expected_area}")

    def test_the_loop_search_gets_the_inductors(self) -> None:
        """Not the 5 nH of a lead, a coupled inductor or a part with another kind."""
        res = self._loop_result()
        for ref, count, kind, params in (("L1", 2, "L", {"L": Param(10e-6)}), ("L2", 2, "L", {"L": Param(5e-9)}), ("L3", 4, "spice", {}), ("L4", 2, "spice", {}), ("FB1", 2, "bead", {}), ("X9", 2, "L", {"L": Param(1e-3)})):
            comp = res.design.components[ref] = Component(ref=ref, value="")
            comp.pins = {str(n): Pin(ref=ref, number=str(n), name="", type="passive", net="N%d" % n) for n in range(count)}
            res.models[ref] = Model(ref, kind, "", params=params)
        self.assertEqual(emi_sim._inductors(res), {"L1", "L4", "FB1", "X9"})
        with mock.patch.object(emi_sim, "find_loops", wraps=emi_sim.find_loops) as search:
            emi_sim.capture(res, _rect_loop_board(), lines=[1e6])
        self.assertEqual(search.call_args.kwargs["chokes"], {"L1", "L4", "FB1", "X9"})

    def test_s4_back_side_same_peak_and_board_coords(self) -> None:
        # S4: same current on B.Cu seen from back gives same peak (within 1 %) and board-coord position (within 1 pitch).
        f0 = 1e6
        b_front = _rect_loop_board(layer="F.Cu", x0=5.0, y0=8.0, w=20.0, h=10.0, board_w=40.0, board_h=30.0)
        b_back = _rect_loop_board(layer="B.Cu", x0=5.0, y0=8.0, w=20.0, h=10.0, board_w=40.0, board_h=30.0)
        res = self._loop_result(f0=f0, amp=1.0, periods=6)

        a_front = emi_sim.model(emi_sim.capture(res, b_front, lines=[f0]), b_front, plane="none", side="front", settings=Settings(cell=0.5, copper=0.035)).answer(height=5.0)
        a_back = emi_sim.model(emi_sim.capture(res, b_back, lines=[f0]), b_back, plane="none", side="back", settings=Settings(cell=0.5, copper=0.035)).answer(height=5.0)

        pf = a_front["lines"][0]["peak"]
        pb = a_back["lines"][0]["peak"]
        self.assertLess(abs(pb - pf) / pf, 0.01)

        pitch = max(a_front["grid"]["dx"], a_front["grid"]["dy"])
        fx, fy = a_front["lines"][0]["at"]
        bx, by = a_back["lines"][0]["at"]
        self.assertLessEqual(abs(bx - fx), pitch + 1e-6)
        self.assertLessEqual(abs(by - fy), pitch + 1e-6)

        # Also check mirrored geometry on B.Cu: x0 shifted to 15.0 (40 - 25).
        b_back_mir = _rect_loop_board(layer="B.Cu", x0=15.0, y0=8.0, w=20.0, h=10.0, board_w=40.0, board_h=30.0)
        a_mir = emi_sim.model(emi_sim.capture(res, b_back_mir, lines=[f0]), b_back_mir, plane="none", side="back", settings=Settings(cell=0.5, copper=0.035)).answer(height=5.0)
        mx, my = a_mir["lines"][0]["at"]
        self.assertLessEqual(abs(mx - (40.0 - fx)), pitch + 1e-6)
        self.assertLessEqual(abs(my - fy), pitch + 1e-6)

    def test_s5_missing_pin_current_5pct_vs_1pct(self) -> None:
        # S5: missing pin current of 5 % -> refused naming net and pin; 1 % -> not refused.
        board = _rect_loop_board(layer="F.Cu", x0=10.0, y0=10.0, w=20.0, h=10.0)
        ts, vs = _trapezoid_wave(1e6, amp=1.0, periods=6, tr_frac=0.05)
        design = _design({
            "U1": [("1", "N1"), ("2", "N2")],
            "U2": [("1", "N1"), ("2", "N2")],
            "U3": [("4", "N1")],
        })
        for frac, refused in ((0.05, True), (0.01, False)):
            w_u1 = Wave(ts, [-v for v in vs], "time")
            w_u2 = Wave(ts, [(1.0 - frac) * v for v in vs], "time")
            w_ret = Wave(ts, vs, "time")
            res = _FakeResult(design, {"U1.1": w_u1, "U1.2": w_ret, "U2.1": w_u2, "U2.2": w_u1})
            cap = emi_sim.capture(res, board, lines=[1e6])
            with self.subTest(frac=frac):
                if refused:
                    self.assertTrue(cap.lines[0].refused)
                    self.assertIn("N1", cap.lines[0].refused)
                    self.assertIn("U3.4", cap.lines[0].refused)
                else:
                    self.assertEqual(cap.lines[0].refused, "")

    def test_s6_bench_supply_pad_open_and_named(self) -> None:
        # S6: bench supply without a pad -> open has the row and lines refused; with pads={"PSU1+": "J1.1"} -> works.
        body = (
            _pad_fp("J1", "1", 5.0, 10.0, 1.0, 1.0, net='1 "VIN"')
            + _pad_fp("J1", "2", 5.0, 20.0, 1.0, 1.0, net='2 "GND"')
            + _pad_fp("R1", "1", 25.0, 10.0, 1.0, 1.0, net='1 "VIN"')
            + _pad_fp("R1", "2", 25.0, 20.0, 1.0, 1.0, net='2 "GND"')
            + '  (segment (start 5 10) (end 25 10) (width 0.5) (layer "F.Cu") (net 1))\n'
            + '  (segment (start 5 20) (end 25 20) (width 0.5) (layer "F.Cu") (net 2))\n'
        )
        # Two connectors have the net VIN, so PSU1+ has no automatic pad.
        nets = '  (net 0 "")\n  (net 1 "VIN")\n  (net 2 "GND")\n'
        body2 = body + (
            _pad_fp("J2", "1", 10.0, 10.0, 1.0, 1.0, net='1 "VIN"')
            + _pad_fp("J2", "2", 10.0, 20.0, 1.0, 1.0, net='2 "GND"')
        )
        board2 = _wrap_board(body2, w=35.0, h=30.0, nets=nets)
        design2 = _design({
            "J1": [("1", "VIN"), ("2", "GND")],
            "J2": [("1", "VIN"), ("2", "GND")],
            "R1": [("1", "VIN"), ("2", "GND")],
        })
        ts, vs = _trapezoid_wave(1e6, amp=1.0, periods=6, tr_frac=0.05)
        w_pos = Wave(ts, vs, "time")
        w_neg = Wave(ts, [-v for v in vs], "time")
        res = _FakeResult(
            design2,
            {"R1.1": w_pos, "R1.2": w_neg},
            supplies={"PSU1": ("v", "VIN", "GND")},
            bench={"PSU1": w_pos},
        )

        cap_open = emi_sim.capture(res, board2, lines=[1e6])
        self.assertTrue(any(r["end"] == "PSU1+" and r["net"] == "VIN" for r in cap_open.open), cap_open.open)
        self.assertTrue(cap_open.lines[0].refused)
        self.assertIn("PSU1+", cap_open.lines[0].refused)

        cap_named = emi_sim.capture(res, board2, lines=[1e6], pads={"PSU1+": "J1.1", "PSU1-": "J1.2"})
        self.assertEqual(cap_named.open, [])
        self.assertEqual(cap_named.lines[0].refused, "")
        self.assertTrue(any(p["end"] == "PSU1+" and p["pad"] == "J1.1" and p["named"] for p in cap_named.pads))

        # With a name for PSU1+ only, PSU1- goes to the same connector.
        cap_one = emi_sim.capture(res, board2, lines=[1e6], pads={"PSU1+": "J1.1"})
        self.assertEqual((cap_one.open, cap_one.lines[0].refused), ([], ""))
        self.assertEqual({p["end"]: (p["pad"], p["named"]) for p in cap_one.pads}, {"PSU1+": ("J1.1", True), "PSU1-": ("J1.2", False)})

        # A wrong name is told as such. The connectors have no current of their own, so they are not a reason.
        cap_wrong = emi_sim.capture(res, board2, lines=[1e6], pads={"PSU1+": "J9.1"})
        self.assertIn("The pad J9.1 for PSU1+ is not on this net", cap_wrong.lines[0].refused)
        self.assertNotIn("no current for", cap_wrong.lines[0].refused)

        # Only a supply gets the warning about the current at high frequencies.
        for kind, warned in (({}, True), ({"generators": ("PSU1",)}, False), ({"loads": ("PSU1",)}, False)):
            with self.subTest(kind=kind):
                wave = w_neg if "loads" in kind else w_pos
                got = _FakeResult(design2, {"R1.1": w_pos, "R1.2": w_neg}, supplies={"PSU1": ("v", "VIN", "GND")}, bench={"PSU1": wave}, **kind)
                notes = emi_sim.capture(got, board2, lines=[1e6, 3e6], pads={"PSU1+": "J1.1"}).notes
                self.assertEqual(any("goes through the bench supply PSU1" in n for n in notes), warned, notes)

    def test_s7_limits_and_refusals(self) -> None:
        # S7: line above cap, height 0.5, area too large for height, 7 lines -> error or reason.
        board = _rect_loop_board(layer="F.Cu", x0=10.0, y0=10.0, w=20.0, h=10.0, board_w=40.0, board_h=30.0)
        res = self._loop_result(f0=1e6, amp=1.0, periods=6)

        # Line above cap: diag = 0.05 m -> cap = c / 0.5 ~ 600 MHz.
        cap_high = emi_sim.capture(res, board, lines=[1e9])
        self.assertIn("above the limit", cap_high.lines[0].refused)

        # Without a solved line, a track over a gap has no current to show (None, not 0 A).
        over = SimpleNamespace(kind="gap", net="N1", layer="F.Cu", plane="B.Cu", x=20.0, y=10.0, length=1.0, detour=None, path=())
        for asked, known in (([1e9], False), ([1e6, 1e9], True)):
            with self.subTest(lines=asked):
                got = emi_sim.model(emi_sim.capture(res, board, lines=asked), board, plane="none", settings=Settings(cell=0.5, copper=0.035))
                got._gaps = GapReport([over], {}, [], [])
                current = got.answer(height=5.0)["gaps"][0]["current"]
                self.assertEqual(current is not None and current > 0.0, known, current)

        # 7 lines -> ValueError.
        with self.assertRaises(ValueError):
            emi_sim.capture(res, board, lines=[1e6, 2e6, 3e6, 4e6, 5e6, 6e6, 7e6])

        # height 0.5 -> ValueError.
        cap_ok = emi_sim.capture(res, board, lines=[1e6])
        mod = emi_sim.model(cap_ok, board, plane="none", side="front", settings=Settings(cell=0.5, copper=0.035))
        with self.assertRaises(ValueError):
            mod.answer(height=0.5)

        # Area too large for height -> ValueError naming minimum height in mm.
        with self.assertRaises(ValueError) as ctx:
            mod.answer(height=1.0, area=(0.0, 0.0, 2000.0, 2000.0))
        self.assertRegex(str(ctx.exception), r"^The two boards are far apart on the sheet, so one map of both needs a height of at least [\d.]+ mm\. ")

        # The height is not enough for the board alone -> the text names the board.
        with mock.patch.object(mod, "_box", return_value=(0.0, 0.0, 2000.0, 2000.0)), self.assertRaises(ValueError) as ctx:
            mod.answer(height=1.0)
        self.assertRegex(str(ctx.exception), r"^For this board the height must be at least [\d.]+ mm\.$")

        # The height is too small for the board alone too, but both boards need more -> the text names the two boards.
        with mock.patch.object(mod, "_box", return_value=(0.0, 0.0, 1000.0, 1000.0)), self.assertRaises(ValueError) as ctx:
            mod.answer(height=1.0, area=(0.0, 0.0, 2000.0, 2000.0))
        self.assertRegex(str(ctx.exception), r"^The two boards are far apart")

        # Non-transient result -> ValueError.
        op_res = _FakeResult(res.design, res._currents, kind="op")
        with self.assertRaises(ValueError) as ctx2:
            emi_sim.capture(op_res, board)
        self.assertEqual(str(ctx2.exception), "The magnetic field needs a transient.")

    def test_s8_second_answer_reuses_cache_and_single_board_segments(self) -> None:
        # S8: board_segments called once; second answer() with same height is much faster.
        board = _rect_loop_board(layer="F.Cu", x0=10.0, y0=10.0, w=20.0, h=10.0)
        res = self._loop_result(f0=1e6, amp=1.0, periods=6)
        cap = emi_sim.capture(res, board, lines=[1e6, 5e6])

        real_bs = emi_sim.board_segments
        calls = []

        def counted(*args, **kwargs):
            calls.append(1)
            return real_bs(*args, **kwargs)

        with mock.patch.object(emi_sim, "board_segments", side_effect=counted):
            mod = emi_sim.model(cap, board, plane="none", side="front", settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(len(calls), 1)

        t0 = time.monotonic()
        a1 = mod.answer(height=5.0)
        dt1 = time.monotonic() - t0

        t1 = time.monotonic()
        a2 = mod.answer(height=5.0)
        dt2 = time.monotonic() - t1

        self.assertEqual(a1["lines"][0]["peak"], a2["lines"][0]["peak"])
        self.assertLessEqual(dt2 * 2.0, dt1, f"first={dt1:.4f}s, second={dt2:.4f}s")

    def test_cancel_raises_ngspice_cancelled(self) -> None:
        board = _rect_loop_board()
        res = self._loop_result()
        ev = threading.Event()
        ev.set()
        with self.assertRaises(Cancelled):
            emi_sim.capture(res, board, cancel=ev)

    def test_b1_pause_note_and_switching_window_level(self) -> None:
        f0 = 500e3
        period = 1.0 / f0
        pts = 40
        ts = [i * period / pts for i in range(pts * 25 + 1)]
        vs = [
            1.0 if (i <= pts * 10 and (i % pts) < pts // 2) else 0.0
            for i in range(len(ts))
        ]
        # Reference continuous switching wave with the same period and amplitude.
        ts_c = [i * period / pts for i in range(pts * 10 + 1)]
        vs_c = [1.0 if (i % pts) < pts // 2 else 0.0 for i in range(len(ts_c))]
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        res_p = _FakeResult(design, {
            "U1.1": Wave(ts, [-v for v in vs], "time"),
            "U1.2": Wave(ts, vs, "time"),
            "U2.1": Wave(ts, vs, "time"),
            "U2.2": Wave(ts, [-v for v in vs], "time"),
        })
        res_c = _FakeResult(design, {
            "U1.1": Wave(ts_c, [-v for v in vs_c], "time"),
            "U1.2": Wave(ts_c, vs_c, "time"),
            "U2.1": Wave(ts_c, vs_c, "time"),
            "U2.2": Wave(ts_c, [-v for v in vs_c], "time"),
        })
        board = _rect_loop_board()
        cap_p = emi_sim.capture(res_p, board, lines=[f0])
        cap_c = emi_sim.capture(res_c, board, lines=[f0])
        self.assertTrue(any(
            "The switching pauses from 20 us to 50 us:" in n  # the rising edge at 10 periods, and the end of the run
            and "The map shows the time with switching." in n
            and "repeat rate of the burst" in n
            for n in cap_p.notes
        ), cap_p.notes)
        self.assertEqual(cap_c.notes, [n for n in cap_c.notes if "switching pauses" not in n])
        # Fundamental current must match the switching interval, not be diluted by the pause.
        ip = abs(cap_p.sources[0].terminals[0].currents[0])
        ic = abs(cap_c.sources[0].terminals[0].currents[0])
        self.assertLess(abs(ip - ic) / ic, 0.02, f"paused={ip:.4g}, cont={ic:.4g}")

    def test_a_load_step_down_after_skipped_periods(self) -> None:
        # The load falls from 1 A to 0.3 A at 60 us, and the converter skips 3 periods first. The smaller pulses count.
        f0 = 500e3
        ts, vs = _trapezoid_wave(f0, periods=50, duty=0.3)
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})

        def captured(size):
            now = [size(t) * v for t, v in zip(ts, vs)]
            plus, minus = Wave(ts, now, "time"), Wave(ts, [-v for v in now], "time")
            return emi_sim.capture(_FakeResult(design, {"U1.1": minus, "U1.2": plus, "U2.1": plus, "U2.2": minus}), _rect_loop_board(), lines=[f0])

        right = abs(captured(lambda t: 0.3).sources[0].terminals[0].currents[0])
        cap = captured(lambda t: 1.0 if t < 59.9e-6 else 0.0 if t < 65.9e-6 else 0.3)
        self.assertAlmostEqual(abs(cap.sources[0].terminals[0].currents[0]) / right, 1.0, delta=0.01)
        self.assertTrue(any("pauses from 58" in n and "to 66 us" in n for n in cap.notes), cap.notes)
        self.assertTrue(any("before the last pause" in n for n in cap.notes), cap.notes)
        # The same step, and the converter stops for good at 90 us.
        cap = captured(lambda t: 1.0 if t < 59.9e-6 else 0.0 if t < 65.9e-6 else 0.3 if t < 89.9e-6 else 0.0)
        self.assertAlmostEqual(abs(cap.sources[0].terminals[0].currents[0]) / right, 1.0, delta=0.01)
        self.assertTrue(any("pauses from 88" in n and "to 100 us" in n for n in cap.notes), cap.notes)

    def test_b2_settling_note_for_slow_envelope(self) -> None:
        f0 = 500e3
        period = 1.0 / f0
        ts = [i * period / 40.0 for i in range(40 * 20 + 1)]
        # Adjacent periods differ by ~1.6 %, whole window varies from ~0.80 A to ~0.99 A (~20 %).
        vs = [(0.9 + 0.1 * math.cos(2.0 * math.pi * t / (20.0 * period))) * math.sin(2.0 * math.pi * f0 * t) for t in ts]
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        res = _FakeResult(design, {
            "U1.1": Wave(ts, [-v for v in vs], "time"),
            "U1.2": Wave(ts, vs, "time"),
            "U2.1": Wave(ts, vs, "time"),
            "U2.2": Wave(ts, [-v for v in vs], "time"),
        })
        cap = emi_sim.capture(res, _rect_loop_board(), lines=[f0])
        self.assertGreater(cap.drift, 0.05)
        self.assertTrue(any(
            "The circuit is not settled" in n and "Run the transient longer." in n
            for n in cap.notes
        ), cap.notes)

        # Steady wave has no "not settled" note.
        cap_ok = emi_sim.capture(self._loop_result(f0=f0, periods=12), _rect_loop_board(), lines=[f0])
        self.assertFalse(any("not settled" in n for n in cap_ok.notes), cap_ok.notes)

    def test_b2_generator_frequency_exact_from_deck_and_bench(self) -> None:
        board = _rect_loop_board()
        # The current of a circuit that settles: a triangle of 500 kHz on a slow ramp. The ramp moves each crossing, so the
        # crossings repeat at 524 kHz, but the edges stay on the generator.
        period = 2e-6
        ts = [i * period / 40.0 for i in range(40 * 10 + 1)]
        vs = []
        for i, t in enumerate(ts):
            p = (i % 40) / 40.0
            vs.append((p / 0.9 if p < 0.9 else (1.0 - p) / 0.1) + 0.05 * t / period)
        found = find_rhythm(ts, {"U1.1": vs})
        self.assertAlmostEqual(found.f0, 523.6e3, delta=3e3)
        waves = self._loop_waves(ts, vs)
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        deck = dict(generators=("G1",), tags={"G1": "g1"}, lines=["V_g1_set g1_set 0 DC 0 SIN(0 1 500000 0 0 0)"])
        bench = [{"type": "generator", "shape": "sine", "frequency": 500e3}]
        for res, kw in ((_FakeResult(design, waves, **deck), {}), (_FakeResult(design, waves), {"bench": bench})):
            cap = emi_sim.capture(res, board, lines=[500e3], **kw)
            self.assertEqual(cap.f0, 500e3)
            self.assertFalse(any("repeats at" in n for n in cap.notes), cap.notes)
            self.assertTrue(any("not exactly. KiSpice uses the 500 kHz of the generator" in n for n in cap.notes), cap.notes)
            cap_moved = emi_sim.capture(res, board, frequency=495e3, lines=[500e3], **kw)
            self.assertEqual(cap_moved.f0, 500e3)
            self.assertTrue(any("has 500 kHz, not the given 495 kHz" in n for n in cap_moved.notes), cap_moved.notes)
            cap_far = emi_sim.capture(res, board, frequency=430e3, lines=[430e3], **kw)
            self.assertEqual(cap_far.f0, 430e3)
            self.assertFalse(any("KiSpice uses the 500 kHz" in n for n in cap_far.notes), cap_far.notes)

    @staticmethod
    def _loop_waves(ts, vs, a="U1", b="U2"):
        down = [-v for v in vs]
        return {a + ".1": Wave(ts, down, "time"), a + ".2": Wave(ts, vs, "time"), b + ".1": Wave(ts, vs, "time"), b + ".2": Wave(ts, down, "time")}

    def test_n2_converter_beside_a_generator_keeps_its_own_frequency(self) -> None:
        bench = [{"type": "generator", "shape": "sine", "frequency": 500e3}]
        design = _design({ref: [("1", "N1"), ("2", "N2")] for ref in ("U1", "U2")} | {ref: [("1", "M1"), ("2", "M2")] for ref in ("R1", "J2")})
        for f_own, given in ((499e3, None), (495e3, None), (495e3, 495e3), (495e3, 500e3), (520e3, None)):
            ts, vs = _trapezoid_wave(f_own, amp=1.0, periods=40, tr_frac=0.05)
            load = [0.1 * math.sin(2.0 * math.pi * 500e3 * t) for t in ts]
            res = _FakeResult(design, {**self._loop_waves(ts, vs), **self._loop_waves(ts, load, "R1", "J2")})
            cap = emi_sim.capture(res, _rect_loop_board(), frequency=given, bench=bench)
            alone = emi_sim.capture(_FakeResult(design, self._loop_waves(ts, vs)), _rect_loop_board())
            self.assertAlmostEqual(cap.f0, f_own, delta=1.0, msg="%g %s" % (f_own, given))
            for k in range(len(cap.lines)):
                self.assertAlmostEqual(cap._line_max[k], alone._line_max[k], delta=0.01 * alone._line_max[k])
            self.assertTrue(any("generator of 500 kHz, but the strongest currents repeat at %.3g kHz" % (f_own / 1e3) in n for n in cap.notes), cap.notes)
            self.assertFalse(any("not settled" in n for n in cap.notes), cap.notes)
            self.assertEqual(any("not at the given 500 kHz" in n for n in cap.notes), given == 500e3)

    def test_n3_load_step_down_late_in_the_run(self) -> None:
        # The pulses after the step stay below the thresholds, so the last crossing is at the step.
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        ts, vs = _trapezoid_wave(500e3, amp=1.0, periods=50, tr_frac=0.05)
        full = emi_sim.capture(_FakeResult(design, self._loop_waves(ts, vs)), _rect_loop_board())._line_max[0]
        for step, low, level, noted in ((30, 0.5, 0.5, False), (37, 0.3, 0.3, True), (45, 0.3, None, True)):
            after = [v if t < step * 2e-6 else low * v for t, v in zip(ts, vs)]
            cap = emi_sim.capture(_FakeResult(design, self._loop_waves(ts, after)), _rect_loop_board())
            if level is not None:
                self.assertAlmostEqual(cap._line_max[0], level * full, delta=0.01 * full)
            self.assertEqual(any("not settled" in n for n in cap.notes), noted, cap.notes)
            self.assertFalse(any("pauses" in n for n in cap.notes), cap.notes)

    def test_n1_no_settling_note_for_a_small_change(self) -> None:
        design = _design({ref: [("1", "N1"), ("2", "N2")] for ref in ("U1", "U2")} | {ref: [("1", "M1"), ("2", "M2")] for ref in ("R1", "J2")})
        ts, vs = _trapezoid_wave(500e3, amp=1.0, periods=50, tr_frac=0.05)
        # A slow load current of 1 A: its share of 500 kHz changes by 20 %, but it is 200 times smaller than the converter.
        slow = [1.0 + math.sin(2.0 * math.pi * 1e3 * t) for t in ts]
        cap = emi_sim.capture(_FakeResult(design, {**self._loop_waves(ts, vs), **self._loop_waves(ts, slow, "R1", "J2")}), _rect_loop_board())
        self.assertFalse(any("not settled" in n for n in cap.notes), cap.notes)
        # The slow current must not hide a converter that is not settled.
        grow = [v * (0.5 + 0.5 * t / ts[-1]) for t, v in zip(ts, vs)]
        fast = [20.0 * v for v in slow]
        cap = emi_sim.capture(_FakeResult(design, {**self._loop_waves(ts, grow), **self._loop_waves(ts, fast, "R1", "J2")}), _rect_loop_board())
        self.assertTrue(any("not settled" in n and "current of U" in n for n in cap.notes), cap.notes)
        # A converter in steady bursts: only the note about the pause.
        burst = [v if int(t / 2e-6 + 1e-9) % 15 < 8 else 0.0 for t, v in zip(ts, vs)]
        cap = emi_sim.capture(_FakeResult(design, self._loop_waves(ts, burst)), _rect_loop_board())
        self.assertTrue(any("switching pauses" in n for n in cap.notes), cap.notes)
        self.assertFalse(any("not settled" in n for n in cap.notes), cap.notes)
        # Bursts with a growing current: the note also says that bursts are a reason.
        ts, vs = _trapezoid_wave(500e3, amp=1.0, periods=53, tr_frac=0.05)
        rise = [v * (0.7 + 0.3 * (t / 2e-6 % 15) / 8.0) if int(t / 2e-6 + 1e-9) % 15 < 8 else 0.0 for t, v in zip(ts, vs)]
        cap = emi_sim.capture(_FakeResult(design, self._loop_waves(ts, rise)), _rect_loop_board())
        self.assertTrue(any("periods with switching" in n and "works in bursts" in n for n in cap.notes), cap.notes)

    def test_n4_the_strongest_line_is_in_the_map(self) -> None:
        design = _design({ref: [("1", "N1"), ("2", "N2")] for ref in ("U1", "U2")} | {ref: [("1", "M1"), ("2", "M2")] for ref in ("R1", "J2")})
        ts, vs = _trapezoid_wave(500e3, amp=1.0, periods=50, tr_frac=0.05)
        for f_slow in (250e3, 100e3):
            t2, v2 = _trapezoid_wave(f_slow, amp=0.4, periods=int(f_slow * 100e-6 + 0.5), tr_frac=0.05)
            cap = emi_sim.capture(_FakeResult(design, {**self._loop_waves(ts, vs), **self._loop_waves(t2, v2, "R1", "J2")}), _rect_loop_board())
            self.assertAlmostEqual(cap.f0, f_slow, delta=1.0)
            self.assertEqual([round(ln.freq / 1e3) for ln in cap.lines[:2]], [round(f_slow / 1e3), 500])
        one = emi_sim.capture(_FakeResult(design, self._loop_waves(ts, vs)), _rect_loop_board())
        self.assertGreater(one.lines[1].freq, 3e6)

    def test_b2_crossing_fit_refinement_and_uncertainty_note(self) -> None:
        # Hand calculation: crossings at k*T + (-1)^k * 0.01*T, n=11 (k=0..10).
        # Linear fit gives b = T_fit ~ T, residuals s ~ 0.01*T.
        # For h=20 and periods=10: se_end/T * 10 * 20 = sqrt(2)*0.01*20 = 0.283 > 0.1.
        # With OLS: S_kk = sum_{k=-5}^{5} k^2 = 110, se_fit = s / sqrt(110),
        # cycles = (0.01 / sqrt(110)) * 10 * 20 ~ 0.19 > 0.1.
        period = 2e-6
        f0 = 1.0 / period
        cross = [k * period + (0.01 if k % 2 else -0.01) * period for k in range(11)]
        f_use, unc = emi_sim._refine_f0_and_uncertainty(cross, f0, 0.0, 10.0 * period, 10, [1, 20], 100e6)
        self.assertAlmostEqual(f_use, f0, delta=0.005 * f0)
        self.assertNotIn(1, unc)
        self.assertIn(20, unc)
        self.assertGreater(unc[20], 0.1)

    def test_m1_user_frequency_within_and_outside_2pct(self) -> None:
        board = _rect_loop_board()
        res = self._loop_result(f0=500e3, amp=1.0, periods=10)

        # Within 2 %: uses found 500 kHz, note names both.
        cap_in = emi_sim.capture(res, board, frequency=497e3, lines=[500e3])
        self.assertAlmostEqual(cap_in.f0, 500e3, delta=50.0)
        self.assertTrue(any("497 kHz" in n and "500 kHz" in n for n in cap_in.notes), cap_in.notes)

        # The found frequency is 2 * 250 kHz (converter with 2 phases): 250 kHz stays, no note.
        cap_mult = emi_sim.capture(res, board, frequency=250e3, lines=[500e3])
        self.assertAlmostEqual(cap_mult.f0, 250e3, delta=25.0)
        self.assertEqual(cap_mult.lines[0].harmonic, 2)
        self.assertFalse(any("given" in n for n in cap_mult.notes), cap_mult.notes)

        # 2 * 248 kHz = 496 kHz is within 2 % of 500 kHz: half of the found frequency, with a note.
        cap_half = emi_sim.capture(res, board, frequency=248e3, lines=[500e3])
        self.assertAlmostEqual(cap_half.f0, 250e3, delta=25.0)
        self.assertTrue(any("248 kHz" in n and "250 kHz" in n for n in cap_half.notes), cap_half.notes)

        # Outside 2 %: keeps user 400 kHz, note names found 500 kHz.
        cap_out = emi_sim.capture(res, board, frequency=400e3, lines=[400e3])
        self.assertEqual(cap_out.f0, 400e3)
        self.assertTrue(any("500 kHz" in n and "400 kHz" in n for n in cap_out.notes), cap_out.notes)

    def test_b3_user_frequency_second_converter_note(self) -> None:
        f0 = 500e3
        t_end = 12.0 / f0
        n = 600
        ts = [i * t_end / n for i in range(n + 1)]
        specs = {f"U{i}": [("1", f"N{i}"), ("2", f"M{i}")] for i in range(1, 15)}
        design = _design(specs)
        waves = {}
        for i in range(1, 13):
            v = [math.sin(2.0 * math.pi * f0 * t) for t in ts]
            waves[f"U{i}.1"] = Wave(ts, v, "time")
            waves[f"U{i}.2"] = Wave(ts, [-x for x in v], "time")
        v13 = [0.1 * math.sin(2.0 * math.pi * 330e3 * t) for t in ts]
        waves["U13.1"] = Wave(ts, v13, "time")
        waves["U13.2"] = Wave(ts, [-x for x in v13], "time")
        v14 = [0.1 * math.sin(2.0 * math.pi * 250e3 * t) for t in ts]
        waves["U14.1"] = Wave(ts, v14, "time")
        waves["U14.2"] = Wave(ts, [-x for x in v14], "time")
        res = _FakeResult(design, waves)
        cap = emi_sim.capture(res, _rect_loop_board(), frequency=f0, lines=[f0])
        self.assertTrue(any("U13" in note and "330 kHz" in note for note in cap.notes), cap.notes)
        self.assertTrue(any("U14" in note and "250 kHz" in note for note in cap.notes), cap.notes)

    def test_b4_no_tracks_refused_and_other_left_out_note(self) -> None:
        body_no_tracks = (
            _pad_fp("U1", "1", 10.0, 10.0, 0.5, 0.5, net='1 "N1"')
            + _pad_fp("U1", "2", 10.0, 20.0, 0.5, 0.5, net='2 "N2"')
            + _pad_fp("U2", "1", 30.0, 10.0, 0.5, 0.5, net='1 "N1"')
            + _pad_fp("U2", "2", 30.0, 20.0, 0.5, 0.5, net='2 "N2"')
        )
        board_empty = _wrap_board(body_no_tracks, w=40.0, h=30.0)
        res = self._loop_result(f0=1e6, amp=1.0, periods=6)
        cap = emi_sim.capture(res, board_empty, lines=[1e6])
        mod = emi_sim.model(cap, board_empty, plane="none", settings=Settings(cell=0.5, copper=0.035))
        ans = mod.answer()
        self.assertTrue(ans["lines"][0]["refused"])
        self.assertIn("open", ans["lines"][0]["refused"])
        self.assertIsNone(ans["lines"][0]["peak"])
        self.assertTrue(ans["loops"])
        self.assertTrue(ans["loops"][0]["refused"])
        self.assertIsNone(ans["loops"][0]["peak"])
        # compare() puts refused lines into "left" with the reason.
        board_ok = _rect_loop_board()
        ans_ok = emi_sim.model(emi_sim.capture(res, board_ok, lines=[1e6]), board_ok, plane="none", settings=Settings(cell=0.5, copper=0.035)).answer()
        cmp_out = compare(ans_ok, ans)
        self.assertEqual(cmp_out["lines"], [])
        self.assertEqual(len(cmp_out["left"]), 1)
        self.assertIn("open", cmp_out["left"][0]["reason"])

        # More than 6 other left-out nets: at most 6 names plus remaining count.
        extra_left = {f"X{i}": f"Net X{i} is open." for i in range(9)}
        fake_bc = emi_sim.BoardCurrents(lines=[[Segment((0, 0, 0), (0.01, 0, 0), 1.0)], [Segment((0, 0, 0), (0.01, 0, 0), 1.0)]], parts=[[], []], left_out=extra_left, rest=[0.0, 0.0], notes=[])
        with mock.patch.object(emi_sim, "board_segments", return_value=fake_bc):
            mod_extra = emi_sim.model(emi_sim.capture(res, board_ok, lines=[1e6]), board_ok, plane="none", settings=Settings(cell=0.5, copper=0.035))
        ans_extra = mod_extra.answer()
        note = next(n for n in ans_extra["notes"] if "Other nets left out:" in n)
        self.assertIn("and 3 more", note)

    def test_m2_loop_area_figure_eight_and_rectangle(self) -> None:
        # Rectangle: 20 mm x 10 mm = 200 mm2.
        rect = [
            Segment((0.0, 0.0, 0.0), (0.02, 0.0, 0.0), 1.0),
            Segment((0.02, 0.0, 0.0), (0.02, 0.01, 0.0), 1.0),
            Segment((0.02, 0.01, 0.0), (0.0, 0.01, 0.0), 1.0),
            Segment((0.0, 0.01, 0.0), (0.0, 0.0, 0.0), 1.0),
        ]
        self.assertAlmostEqual(loop_area(rect, 1.0) * 1e6, 200.0, delta=0.5)

        # Figure-eight: two equal 10 x 10 mm lobes of opposite sense -> sum = 200 mm2, not 0.
        fig8 = [
            Segment((0.0, 0.0, 0.0), (0.0, 0.01, 0.0), 1.0),
            Segment((0.0, 0.01, 0.0), (0.01, 0.01, 0.0), 1.0),
            Segment((0.01, 0.01, 0.0), (0.01, 0.0, 0.0), 1.0),
            Segment((0.01, 0.0, 0.0), (0.0, 0.0, 0.0), 1.0),
            Segment((0.01, 0.0, 0.0), (0.02, 0.0, 0.0), 1.0),
            Segment((0.02, 0.0, 0.0), (0.02, 0.01, 0.0), 1.0),
            Segment((0.02, 0.01, 0.0), (0.01, 0.01, 0.0), 1.0),
            Segment((0.01, 0.01, 0.0), (0.01, 0.0, 0.0), 1.0),
        ]
        self.assertAlmostEqual(loop_area(fig8, 1.0) * 1e6, 200.0, delta=0.5)

    def test_m1_edge_time_steps_singular_and_advice(self) -> None:
        # Force a loop whose edge spans exactly 1 sample in win_t.
        ts, vs = _trapezoid_wave(1e6, amp=1.0, periods=6, pts_per_period=20, tr_frac=0.05)
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        res = _FakeResult(design, {
            "U1.1": Wave(ts, [-v for v in vs], "time"),
            "U1.2": Wave(ts, vs, "time"),
            "U2.1": Wave(ts, vs, "time"),
            "U2.2": Wave(ts, [-v for v in vs], "time"),
        })
        from kispice.emi.loops import Edge, Loop, LoopReport
        fake_edge = Edge(time=ts[len(ts) // 2], rise=1e-12, steps={"U1.1": -1.0, "U1.2": 1.0, "U2.1": 1.0, "U2.2": -1.0})
        fake_loop = Loop(parts=("U1", "U2"), pins=(("U1.1", "U1.2"), ("U2.1", "U2.2")), nets=("N1", "N2"), step=1.0, rise=1e-12, count=6, share=1.0)
        with mock.patch.object(emi_sim, "find_loops", return_value=LoopReport(loops=[fake_loop], edges=[fake_edge], notes=[])):
            # Place fake_edge.time exactly on a sample so count == 1.
            cap = emi_sim.capture(res, _rect_loop_board(), lines=[1e6])
        self.assertTrue(any(
            "has only 1 time step. Set a smaller Longest step (settings of the run, or --step)" in n
            for n in cap.notes
        ), cap.notes)

    def test_short_record_error_says_run_and_frequency(self) -> None:
        ts, vs = _trapezoid_wave(1e6, amp=1.0, periods=4, pts_per_period=10, tr_frac=0.05)
        ts = [t * 100.0 for t in ts]  # 400 us total
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        res = _FakeResult(design, {
            "U1.1": Wave(ts, [-v for v in vs], "time"),
            "U1.2": Wave(ts, vs, "time"),
            "U2.1": Wave(ts, vs, "time"),
            "U2.2": Wave(ts, [-v for v in vs], "time"),
        })
        with self.assertRaises(ValueError) as ctx:
            emi_sim.capture(res, _rect_loop_board(), frequency=500.0)
        self.assertEqual(
            str(ctx.exception),
            "The run of 400 us is shorter than one period of 500 Hz. Is a k or M missing in the switching frequency?",
        )

    def test_short_record_error_without_user_freq_has_no_hint(self) -> None:
        ts, vs = _trapezoid_wave(1e6, amp=1.0, periods=4, pts_per_period=10, tr_frac=0.05)
        ts = [t * 100.0 for t in ts]  # 400 us total
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        res = _FakeResult(design, {
            "U1.1": Wave(ts, [-v for v in vs], "time"),
            "U1.2": Wave(ts, vs, "time"),
            "U2.1": Wave(ts, vs, "time"),
            "U2.2": Wave(ts, [-v for v in vs], "time"),
        })
        rhythm = SimpleNamespace(f0=500.0, periods=4, drift=0.0, pin="U1.1", pause=None, end=ts[-1], last=ts[-1])
        with mock.patch.object(emi_sim, "find_rhythm", return_value=rhythm):
            with self.assertRaises(ValueError) as ctx:
                emi_sim.capture(res, _rect_loop_board())
        self.assertEqual(str(ctx.exception), "The run of 400 us is shorter than one period of 500 Hz.")

    def test_auto_targets_stop_at_harmonic_3000(self) -> None:
        f0 = 100.0
        ts, vs = _trapezoid_wave(f0, amp=1.0, periods=6, pts_per_period=20, tr_frac=0.05)
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        res = _FakeResult(design, {
            "U1.1": Wave(ts, [-v for v in vs], "time"),
            "U1.2": Wave(ts, vs, "time"),
            "U2.1": Wave(ts, vs, "time"),
            "U2.2": Wave(ts, [-v for v in vs], "time"),
        })
        board = _rect_loop_board()
        cap_auto = emi_sim.capture(res, board, frequency=f0)
        self.assertTrue(all(ln.harmonic <= 3000 for ln in cap_auto.lines), cap_auto.lines)
        self.assertFalse(any(abs(ln.freq - 5e6) < 1e3 for ln in cap_auto.lines), cap_auto.lines)

        cap_asked = emi_sim.capture(res, board, frequency=f0, lines=[5e6])
        self.assertTrue(any(ln.harmonic == round(5e6 / f0) for ln in cap_asked.lines), cap_asked.lines)

    def test_left_out_reason_text(self) -> None:
        bc = SimpleNamespace(left_out={})
        self.assertEqual(
            emi_sim._left_out_reason(bc, {}, 0.12),
            "The currents of the copper do not add up (12 % is missing), so there is no map for this frequency.",
        )


class TestStraightTrackEndToEnd(unittest.TestCase):
    def test_track_over_a_plane_matches_the_exact_line(self) -> None:
        # The whole chain (board file, transient, copper, field) against the exact line over a thin sheet: 2 %.
        # The track is 120 mm long, so its ends change the field in the middle by less than 0.4 %.
        f0 = 1e6
        ts, vs = _trapezoid_wave(f0, amp=1.0, periods=6, tr_frac=0.05)
        w_pos = Wave(ts, vs, "time")
        w_neg = Wave(ts, [-v for v in vs], "time")
        bw, bh, y0 = 130.0, 24.0, 12.0
        body = _zone_poly("B.Cu", [(1.0, 1.0), (bw - 1.0, 1.0), (bw - 1.0, bh - 1.0), (1.0, bh - 1.0)], net=2, net_name="GND")
        for ref, x in (("U1", 5.0), ("U2", 125.0)):
            body += _pad_fp(ref, "1", x, y0, 0.3, 0.3, net='1 "SIG"')
            body += _pad_fp(ref, "2", x, y0, 0.8, 0.8, shape="circle", layers='"*.Cu"', net='2 "GND"', drill="0.4")
        body += '  (segment (start 5 12) (end 125 12) (width 0.3) (layer "F.Cu") (net 1))\n'
        stackup = (
            '  (setup (stackup\n'
            '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
            '    (layer "dielectric 1" (type "core") (thickness 1.5))\n'
            '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
            '  ))\n'
        )
        board = _wrap_board(body, w=bw, h=bh, stackup=stackup, nets='  (net 0 "")\n  (net 1 "SIG")\n  (net 2 "GND")\n')
        design = _design({"U1": [("1", "SIG"), ("2", "GND")], "U2": [("1", "SIG"), ("2", "GND")]})
        res = _FakeResult(design, {"U1.1": w_neg, "U1.2": w_pos, "U2.1": w_pos, "U2.2": w_neg})
        cap = emi_sim.capture(res, board, lines=[f0, 5e6])
        mod = emi_sim.model(cap, board, plane="auto", side="front", settings=Settings(cell=0.5, copper=0.035))
        ans = mod.answer(height=2.0)
        g = ans["grid"]
        self.assertEqual([ln["refused"] for ln in ans["lines"]], ["", ""])

        ix = round((65.0 - g["x0"]) / g["dx"])
        ys = [(g["y0"] + iy * g["dy"] - y0) * 1e-3 for iy in range(len(ans["lines"][0]["h"]))]
        h_track = max(max(s.start[2], s.end[2]) for s in mod._bc.lines[0])
        z_probe = mod._z_viewer + 2.0e-3
        for ln in ans["lines"]:
            k = ln["harmonic"]
            # Fourier coefficient of the wave of the test, straight from its samples.
            amp = _wave_line(ts, vs, k * f0, 1.0 / f0)
            exact = [amp * math.hypot(abs(a), abs(b)) for a, b in _exact_line_total_1d(ys, h_track, mod._rs, k * f0, z_probe)]
            got = [row[ix] for row in ln["h"]]
            top = max(exact)
            worst = max(abs(a - b) / b for a, b in zip(got, exact) if b >= 0.1 * top)
            self.assertGreater(sum(b >= 0.1 * top for b in exact), 15)
            self.assertLess(worst, 0.02, "harmonic %d: %.2f %%" % (k, worst * 100.0))

    def test_fmt_freq_promotes_unit_on_rounding_to_1000(self) -> None:
        self.assertEqual(emi_sim._fmt_freq(999999.0), "1 MHz")
        self.assertEqual(emi_sim._fmt_freq(999400.0), "999 kHz")
        self.assertEqual(emi_sim._fmt_freq(999.9), "1 kHz")
        self.assertEqual(emi_sim._fmt_freq(999999999.0), "1 GHz")

    def test_below_floor_kcl_failure_reports_no_measurable_current(self) -> None:
        design = _design({"U1": [("1", "N1"), ("2", "N2")], "U2": [("1", "N1"), ("2", "N2")]})
        board = _rect_loop_board()
        ts, vs = _trapezoid_wave(1e6, amp=1.0, periods=10, tr_frac=0.05)
        # Tiny numerical imbalance at the even harmonic (2 MHz) where current is zero
        w_pos = Wave(ts, vs, "time")
        w1 = Wave(ts, [-v for v in vs], "time")
        w2 = Wave(ts, [v + 1e-10 * math.sin(2.0 * math.pi * 2e6 * t) for t, v in zip(ts, vs)], "time")
        res = _FakeResult(design, {"U1.1": w1, "U1.2": w_pos, "U2.1": w2, "U2.2": w1})
        cap = emi_sim.capture(res, board, frequency=1e6, lines=[2e6])
        self.assertEqual(cap.lines[0].refused, "No measurable current at this frequency (below the numerical floor).")

        # Together with fundamental (1 MHz): 1 MHz valid, 2 MHz below floor
        cap2 = emi_sim.capture(res, board, frequency=1e6, lines=[1e6, 2e6])
        self.assertEqual(cap2.lines[0].refused, "")
        self.assertEqual(cap2.lines[1].refused, "No measurable current at this frequency (below the numerical floor).")

        # Real imbalance at 1 MHz still reports KCL mismatch
        w_bad = Wave(ts, [v + 0.5 * math.sin(2.0 * math.pi * 1e6 * t) for t, v in zip(ts, vs)], "time")
        res_bad = _FakeResult(design, {"U1.1": w1, "U1.2": w_pos, "U2.1": w_bad, "U2.2": w1})
        cap_bad = emi_sim.capture(res_bad, board, frequency=1e6, lines=[1e6])
        self.assertIn("Currents do not add up:", cap_bad.lines[0].refused)


if __name__ == "__main__":
    unittest.main()
