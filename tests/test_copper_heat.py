"""Tests for copper Joule loss in heat studies (kispice.sim.copper and integration)."""

from __future__ import annotations

import math
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice import thermal
from kispice.expr import ExprError, Wave
from kispice.kicad.board import Board
from kispice.kicad.design import Component, Design, Pin
from kispice.ngspice.engine import Cancelled
from kispice.parts.model import Model
from kispice.project import Project
from kispice.sim import copper as copper_sim
from kispice.sim.analysis import Simulator, operating_point
from kispice.bench import _check_heat
from kispice.sim.heat import CEILING, COPPER_TURNS, HeatStudy, Loop
from kispice.thermal.copper import ALPHA, RHO_20, Balance, CopperError, NetCurrents, TrackCurrent, ViaCurrent, solve_net
from kispice.thermal.grid import Grid, Settings

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()


def _board_from_text(text: str) -> Board:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return Board(path)


def _strip_board(extra_body: str = "", width_mm: float = 1.0, length_mm: float = 20.0) -> Board:
    """Return a single-layer board with a straight copper strip on VCC from J1.1 to R1.1."""
    x_end = 5.0 + length_mm
    text = (
        '(kicad_pcb (version 20221018) (generator pcbnew)\n'
        '  (general (thickness 1.6))\n'
        '  (layers\n'
        '    (0 "F.Cu" signal)\n'
        '    (31 "B.Cu" signal)\n'
        '    (44 "Edge.Cuts" user)\n'
        '  )\n'
        '  (setup (stackup\n'
        '    (layer "F.Cu" (type "copper") (thickness 0.035))\n'
        '    (layer "dielectric 1" (type "core") (thickness 1.53))\n'
        '    (layer "B.Cu" (type "copper") (thickness 0.035))\n'
        '  ))\n'
        '  (net 0 "")\n'
        '  (net 1 "VCC")\n'
        '  (net 2 "N2")\n'
        f'  (gr_line (start 0 0) (end {x_end + 15.0} 0) (width 0.1) (layer "Edge.Cuts"))\n'
        f'  (gr_line (start {x_end + 15.0} 0) (end {x_end + 15.0} 20) (width 0.1) (layer "Edge.Cuts"))\n'
        f'  (gr_line (start {x_end + 15.0} 20) (end 0 20) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (gr_line (start 0 20) (end 0 0) (width 0.1) (layer "Edge.Cuts"))\n'
        '  (footprint "Test:Conn" (layer "F.Cu") (at 5 10)\n'
        '    (property "Reference" "J1" (at 0 0) (layer "F.SilkS"))\n'
        '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
        '  )\n'
        f'  (footprint "Test:Load" (layer "F.Cu") (at {x_end} 10)\n'
        '    (property "Reference" "R1" (at 0 0) (layer "F.SilkS"))\n'
        '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
        '  )\n'
        f'  (segment (start 5 10) (end {x_end} 10) (width {width_mm}) (layer "F.Cu") (net 1))\n'
        + extra_body
        + ')\n'
    )
    return _board_from_text(text)


def _design(specs):
    """Build a minimal Design from {ref: (prefix, [(pin_num, net), ...])}."""
    d = Design(name="test")
    for ref, (_prefix, pin_list) in specs.items():
        comp = Component(ref=ref, value="")
        d.components[ref] = comp
        for num, net in pin_list:
            pin = Pin(ref=ref, number=num, name="", type="passive", net=net)
            comp.pins[num] = pin
            d.nets.setdefault(net, []).append(pin)
    return d


def _models(modeled_refs):
    """Return a dict mapping each ref to a stub Model (modeled if in modeled_refs)."""
    writer = lambda w, m: None
    return {
        ref: Model(ref=ref, kind="R" if ref in modeled_refs else "connector", origin="ideal", write=writer if ref in modeled_refs else None)
        for ref in modeled_refs
    }


class _FakeResult:
    """Minimal stand-in for Result supporting net_modes() and snapshot()."""

    def __init__(self, design, currents, kind="op", voltages=None, supplies=None, unsure=None, lost=None, loads=(), bench=None, instruments=None):
        self.design = design
        self.kind = kind
        self._currents = dict(currents)  # positive INTO the part (same as deck.currents)
        self._voltages = dict(voltages or {})
        self.deck = SimpleNamespace(currents={k: (k, 1.0) for k in currents}, supplies=dict(supplies or {}), loads=list(loads), instruments=dict(instruments or {}))
        for name, (_vector, plus, _minus) in self.deck.supplies.items():  # one supply gives what the parts on its net take
            if bench is None:
                taken = [self._currents[p.id] for p in design.nets.get(plus, ()) if p.id in currents]
                wave = next((w for w in taken if isinstance(w, Wave)), None)
                self._currents[name] = sum(taken) if wave is None else Wave(wave.x, [sum(v) for v in zip(*(w.y for w in taken))], wave.axis)
        self._currents.update(bench or {})
        self.unsure = set(unsure or ())
        self.lost = set(lost or ())

    def _current(self, pin_id):
        if pin_id not in self._currents:
            raise ExprError("missing %s" % pin_id)
        return self._currents[pin_id]

    def trace(self, text):
        assert text.startswith("I(") and text.endswith(")")
        pin_id = text[2:-1]
        if pin_id not in self._currents:
            raise ExprError("missing %s" % pin_id)
        return self._currents[pin_id]

    def node_voltage(self, net):
        return self._voltages.get(net, 0.0)


class CopperPure(unittest.TestCase):
    def test_the_study_shows_an_unfilled_zone_once(self) -> None:
        zone = '  (zone (net 1) (net_name "VCC") (layer "B.Cu") (hatch edge 0.5) (polygon (pts (xy 1 1) (xy 9 1) (xy 9 9))))\n'
        for count, text in ((1, "1 copper zone is unfilled; press B in the PCB editor to fill."), (2, "2 copper zones are unfilled; press B in the PCB editor to fill.")):
            with self.subTest(count=count):
                board = _strip_board(zone * count)
                settings = Settings(cell=0.5, copper=0.035)
                copper = solve_net(board, "VCC", [{"J1.1": 1.0, "R1.1": -1.0}], settings=settings).notes
                self.assertEqual([n for n in copper if "unfilled" in n], [text])
                self.assertEqual([n for n in Grid(board, settings).notes if "unfilled" in n], [text])

    def test_strip_loss_matches_i2r_and_enters_grid(self) -> None:
        board = _strip_board(width_mm=1.0, length_mm=40.0)
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        current = 2.0  # A flowing from bench supply at J1.1 into R1.1
        # In deck convention, current INTO R1.1 is +2.0 A -> into copper is -2.0 A.
        result = _FakeResult(
            design,
            currents={"R1.1": current},
            voltages={"VCC": 5.0},
            supplies={"V1": ("v_s_v1#branch", "VCC", "GND")},
        )
        snap = copper_sim.snapshot(result)
        self.assertEqual(snap.modes["VCC"], [{"R1.1": -current, "V1+": current}])

        cfg = Settings(cell=0.5, copper=0.035)
        cop = copper_sim.solve_copper(board, design, models, snap, settings=cfg, temperature=lambda _l, _x, _y: 20.0)
        self.assertEqual(len(cop.nets), 1)
        expected_r = RHO_20 * (40e-3) / (1.0e-3 * 0.035e-3)
        expected_loss = current ** 2 * expected_r
        self.assertAlmostEqual(cop.loss, expected_loss, delta=0.05 * expected_loss)
        self.assertAlmostEqual(cop.nets[0].loss, cop.loss, places=12)
        self.assertGreater(cop.nets[0].drop, 0.0)
        self.assertGreater(cop.nets[0].density, 0.0)

        grid = Grid(board, cfg)
        q = grid.heat({}, extra=cop.loss_map)
        power_in_grid = sum(val for layer in q for val in layer)
        self.assertAlmostEqual(power_in_grid, cop.loss, places=10)

    def test_triangle_and_pulse_use_rms_not_mean(self) -> None:
        board = _strip_board(width_mm=1.0, length_mm=40.0)
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        cfg = Settings(cell=0.5, copper=0.035)
        expected_r = RHO_20 * (40e-3) / (1.0e-3 * 0.035e-3)

        # Triangle wave 0 -> 2 -> 0 over [0, 1] s: mean = 1 A, RMS = 2/sqrt(3) A.
        tri = Wave([0.0, 0.5, 1.0], [0.0, 2.0, 0.0], "time")
        res_tri = _FakeResult(design, {"R1.1": tri}, kind="tran", voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        modes_tri = copper_sim.net_modes(res_tri, start=0.0)
        self.assertAlmostEqual(abs(modes_tri["VCC"][0]["R1.1"]), 2.0 / math.sqrt(3.0), places=6)
        cop_tri = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res_tri, 0.0), settings=cfg, temperature=lambda _l, _x, _y: 20.0)
        tri_rms_loss = (4.0 / 3.0) * expected_r
        tri_mean_loss = 1.0 * expected_r
        self.assertAlmostEqual(cop_tri.loss, tri_rms_loss, delta=0.05 * tri_rms_loss)
        self.assertGreater(abs(cop_tri.loss - tri_mean_loss), 0.2 * tri_mean_loss)

        # Pulse wave: 4 A for 25% of period, 0 A for 75%: mean = 1 A, RMS = 2 A.
        pulse = Wave([0.0, 0.25, 0.250001, 1.0], [4.0, 4.0, 0.0, 0.0], "time")
        res_pulse = _FakeResult(design, {"R1.1": pulse}, kind="tran", voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        modes_pulse = copper_sim.net_modes(res_pulse, start=0.0)
        self.assertAlmostEqual(abs(modes_pulse["VCC"][0]["R1.1"]), 2.0, delta=1e-3)
        cop_pulse = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res_pulse, 0.0), settings=cfg, temperature=lambda _l, _x, _y: 20.0)
        pulse_rms_loss = 4.0 * expected_r
        self.assertAlmostEqual(cop_pulse.loss, pulse_rms_loss, delta=0.05 * pulse_rms_loss)

    def test_net_modes_uses_start_window(self) -> None:
        design = _design({"R1": ("R", [("1", "N1")])})
        # High current before start (t < 0.5), 1 A constant after start.
        wave = Wave([0.0, 0.49, 0.5, 1.0], [10.0, 10.0, 1.0, 1.0], "time")
        res = _FakeResult(design, {"R1.1": wave}, kind="tran")
        modes = copper_sim.net_modes(res, start=0.5)
        snap = copper_sim.snapshot(res, start=0.5)
        self.assertAlmostEqual(abs(modes["N1"][0]["R1.1"]), 1.0, places=6)
        self.assertAlmostEqual(snap.modes["N1"][0]["R1.1"] ** 2, 1.0, places=6)

    def test_two_connector_pads_left_out_then_named_pad_solved(self) -> None:
        extra = (
            '  (footprint "Test:Conn2" (layer "F.Cu") (at 5 14)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
            '  )\n'
            '  (segment (start 5 14) (end 5 10) (width 1.0) (layer "F.Cu") (net 1))\n'
        )
        board = _strip_board(extra_body=extra)
        design = _design({
            "J1": ("J", [("1", "VCC")]),
            "J2": ("J", [("1", "VCC")]),
            "R1": ("R", [("1", "VCC")]),
        })
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        models["J2"] = Model(ref="J2", kind="connector", origin="open", write=None)
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        snap = copper_sim.snapshot(res)

        skipped = copper_sim.solve_copper(board, design, models, snap, settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(skipped.nets, [])
        self.assertEqual(skipped.loss, 0.0)
        self.assertTrue(any("VCC" in n and "J1.1" in n and "J2.1" in n for n in skipped.notes), skipped.notes)

        solved = copper_sim.solve_copper(board, design, models, snap, settings=Settings(cell=0.5, copper=0.035), pads={"VCC": "J1.1"})
        self.assertEqual(len(solved.nets), 1)
        self.assertEqual(solved.nets[0].net, "VCC")
        self.assertGreater(solved.loss, 0.0)

    def test_a_supply_and_a_load_at_two_connectors_of_one_net(self) -> None:
        # The parts take nothing here. The current of the load goes from J1 to J2 through the copper, and the sum over the bench is zero.
        extra = (
            '  (footprint "Test:Conn2" (layer "F.Cu") (at 25 10)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
            '  )\n'
        )
        board = _strip_board(width_mm=1.0, length_mm=40.0, extra_body=extra)
        design = _design({"J1": ("J", [("1", "VCC")]), "J2": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        res = _FakeResult(design, {"R1.1": 0.0}, voltages={"VCC": 5.0}, supplies={"PSU1": ("p", "VCC", "GND"), "LOAD1": ("l", "VCC", "GND")},
                          loads=("LOAD1",), bench={"PSU1": 2.0, "LOAD1": 2.0})
        snap, cfg = copper_sim.snapshot(res), Settings(cell=0.5, copper=0.035)

        def solve(pads):
            return copper_sim.solve_copper(board, design, models, snap, settings=cfg, pads=pads, temperature=lambda _l, _x, _y: 20.0)

        unnamed = solve({})
        self.assertEqual(unnamed.nets, [])
        self.assertTrue(any("VCC" in n and "J1.1" in n and "J2.1" in n for n in unnamed.notes), unnamed.notes)
        named = solve({"PSU1+": "J1.1", "LOAD1+": "J2.1"})
        want = 4.0 * RHO_20 * 20e-3 / (1.0e-3 * 0.035e-3)
        self.assertAlmostEqual(named.loss, want, delta=0.06 * want)

    def test_a_small_source_needs_no_pad_of_its_own(self) -> None:
        extra = (
            '  (footprint "Test:Conn2" (layer "F.Cu") (at 25 10)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
            '  )\n'
        )
        design = _design({"J1": ("J", [("1", "VCC")]), "J2": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        for amps, solved in ((0.005, 1), (0.2, 0)):
            res = _FakeResult(design, {"R1.1": 1.0 + amps}, voltages={"VCC": 5.0}, supplies={"PSU1": ("p", "VCC", "GND"), "SIG1": ("s", "VCC", "GND")},
                              bench={"PSU1": 1.0, "SIG1": amps})
            cop = copper_sim.solve_copper(_strip_board(extra_body=extra), design, _models({"R1"}), copper_sim.snapshot(res), settings=Settings(cell=0.5), pads={"PSU1+": "J1.1"})
            with self.subTest(amps=amps):
                self.assertEqual(len(cop.nets), solved, cop.notes)

    def test_unmodeled_part_in_net_is_left_out(self) -> None:
        board = _strip_board()
        design = _design({
            "U1": ("U", [("1", "VCC"), ("2", "GND")]),  # no model -> missing current
            "R1": ("R", [("1", "VCC")]),
        })
        models = _models({"R1"})
        models["U1"] = Model(ref="U1", kind="open", origin="open", write=None)
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={})
        snap = copper_sim.snapshot(res)
        cop = copper_sim.solve_copper(board, design, models, snap, settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual(cop.nets, [])
        self.assertEqual(cop.loss, 0.0)
        self.assertTrue(any("VCC" in n and "U1" in n for n in cop.notes), cop.notes)

    def test_resistance_temperature_alpha_scaling(self) -> None:
        board = _strip_board(width_mm=1.0, length_mm=20.0)
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        res = _FakeResult(design, {"R1.1": 2.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        snap = copper_sim.snapshot(res)
        cfg = Settings(cell=0.5, copper=0.035)
        cold = copper_sim.solve_copper(board, design, models, snap, settings=cfg, temperature=lambda _l, _x, _y: 20.0)
        hot = copper_sim.solve_copper(board, design, models, snap, settings=cfg, temperature=lambda _l, _x, _y: 120.0)
        expected_ratio = 1.0 + ALPHA * (120.0 - 20.0)
        self.assertAlmostEqual(hot.loss / cold.loss, expected_ratio, delta=0.01 * expected_ratio)

    def test_small_nets_below_50ma_are_skipped_and_counted(self) -> None:
        board = _strip_board()
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        res = _FakeResult(design, {"R1.1": 0.049}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        cop = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res), settings=Settings(cell=0.5))
        self.assertEqual(cop.nets, [])
        self.assertEqual(cop.skipped_small, 1)
        self.assertTrue(any("50 mA" in n and "1 net" in n for n in cop.notes), cop.notes)

    def test_copper_error_skips_one_net_and_keeps_others(self) -> None:
        extra = (
            '  (footprint "Test:Conn2" (layer "F.Cu") (at 5 15)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "N2"))\n'
            '  )\n'
            '  (footprint "Test:Load2" (layer "F.Cu") (at 25 15)\n'
            '    (property "Reference" "R2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 2 "N2"))\n'
            '  )\n'
            '  (segment (start 5 15) (end 25 15) (width 1.0) (layer "F.Cu") (net 2))\n'
        )
        board = _strip_board(extra_body=extra)
        design = _design({
            "J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")]),
            "J2": ("J", [("1", "N2")]), "R2": ("R", [("1", "N2")]),
        })
        models = _models({"R1", "R2"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        models["J2"] = Model(ref="J2", kind="connector", origin="open", write=None)
        res = _FakeResult(
            design,
            {"R1.1": 1.0, "R2.1": 1.0},
            voltages={"VCC": 5.0, "N2": 5.0},
            supplies={"V1": ("v1", "VCC", "GND"), "V2": ("v2", "N2", "GND")},
        )
        real_solve = copper_sim.solve_net

        def fail_n2(b, net, *args, **kwargs):
            if net == "N2":
                raise CopperError("broken trace")
            return real_solve(b, net, *args, **kwargs)

        with mock.patch.object(copper_sim, "solve_net", side_effect=fail_n2):
            cop = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res), settings=Settings(cell=0.5, copper=0.035))
        self.assertEqual([n.net for n in cop.nets], ["VCC"])
        self.assertTrue(any("N2" in n and "broken trace" in n for n in cop.notes), cop.notes)

    def test_drop_note_and_top_20_limit_and_passed_notes(self) -> None:
        board = _strip_board()
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})

        tracks = [TrackCurrent(0, float(i), 0.0, float(i + 1), 0.0, 0.5, 0.035, 1.0, 50.0 + i, 0.001 * (i + 1)) for i in range(30)]
        vias = [ViaCurrent(float(i), 0.0, 0.3, (0, 1), 0.5 + 0.1 * i, 10.0, 0.0001 * (i + 1)) for i in range(25)]
        fake_nc = NetCurrents(
            net="VCC",
            layers=["F.Cu", "B.Cu"],
            loss=0.5,
            loss_map={(0, 10.0, 10.0): 0.5},
            tracks=tracks,
            vias=vias,
            zone={(0, 10.0, 10.0): 5.0},
            drop={},
            drop_rms=0.2,  # 4 % of 5 V
            balance=Balance(0.0, 0.0),
            notes=["J1.1 has 2 pads."],
        )
        with mock.patch.object(copper_sim, "solve_net", return_value=fake_nc):
            cop = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res), settings=Settings(cell=0.5))
        ans = cop.answer()
        net = ans["nets"][0]
        self.assertEqual(len(net["tracks"]), 20)
        self.assertEqual(len(net["vias"]), 20)
        self.assertAlmostEqual(net["drop"], 0.2, places=6)
        self.assertAlmostEqual(net["density"], 79.0, places=6)
        self.assertAlmostEqual(net["via_current"], 2.9, places=6)
        self.assertIn("J1.1 has 2 pads.", ans["notes"])
        self.assertTrue(any("does not see the resistance of the copper" in n for n in ans["notes"]), ans["notes"])

    def test_a_supply_and_a_load_at_one_pad_get_a_note(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        res = _FakeResult(design, {"R1.1": 0.1}, voltages={"VCC": 5.0}, supplies={"PSU1": ("p", "VCC", "GND"), "LOAD1": ("l", "VCC", "GND")},
                          loads=("LOAD1",), bench={"PSU1": 1.1, "LOAD1": 1.0})
        snap = copper_sim.snapshot(res)
        for pads, told in (({}, True), ({"VCC": "J1.1"}, True), ({"PSU1+": "J1.1", "LOAD1+": "J1.1"}, False), ({"LOAD1+": "R1.1"}, False)):
            cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), snap, settings=Settings(cell=0.5), pads=pads)
            with self.subTest(pads=pads):
                self.assertEqual(len(cop.nets), 1)
                self.assertEqual(any("PSU1+" in n and "LOAD1+" in n and "J1.1" in n for n in cop.notes), told, cop.notes)

    def test_many_small_loads_at_the_pad_of_the_supply_get_a_note(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        for amps, count, told in ((0.04, 3, True), (0.04, 8, True), (0.01, 3, False)):
            loads = {"LOAD%d" % (i + 1): amps for i in range(count)}
            res = _FakeResult(design, {"R1.1": 0.1}, voltages={"VCC": 5.0}, supplies={n: ("v", "VCC", "GND") for n in ("PSU1", *loads)},
                              loads=tuple(loads), bench={"PSU1": 0.1 + amps * count, **loads})
            snap = copper_sim.snapshot(res)
            for pads in ({}, {"PSU1+": "J1.1", **{n + "+": "J1.1" for n in loads}}):
                cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), snap, settings=Settings(cell=0.5), pads=pads)
                notes = [n for n in cop.notes if "meet at the pad J1.1" in n]
                with self.subTest(amps=amps, count=count, pads=len(pads)):
                    self.assertEqual(len(cop.nets), 1, cop.notes)
                    self.assertEqual(len(notes), int(told and not pads), cop.notes)
                    if notes:
                        self.assertIn("PSU1+", notes[0])
                        self.assertIn("LOAD1+", notes[0])
                        self.assertEqual("(and 2 more)" in notes[0], count == 8)

    def test_loads_that_never_run_together_do_not_meet(self) -> None:
        notes = []
        placed = [("LOAD1+", "J1.1", [0.3, 0.1]), ("LOAD2+", "J1.1", [-0.1, 0.3 - 1e-16])]  # a right angle with the noise of the rounding
        copper_sim._tell_meeting("VCC", placed, {}, notes.append)
        self.assertEqual(notes, [])
        copper_sim._tell_meeting("VCC", [placed[0], ("LOAD2+", "J1.1", [-0.1, 0.2])], {}, notes.append)
        self.assertEqual(len(notes), 1)

    def test_the_rest_of_the_simulation_goes_to_the_largest_current(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        for amps, solved in ((1.0 - 5e-5, True), (1.0 + 4e-3, True), (0.98, False)):
            with self.subTest(amps=amps):
                res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")}, bench={"V1": amps})
                cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), copper_sim.snapshot(res), settings=Settings(cell=0.5))
                self.assertEqual(any("do not add up to zero" in n for n in cop.notes), not solved, cop.notes)
                self.assertEqual([n.net for n in cop.nets], ["VCC"][:solved])

    def test_a_larger_error_is_not_put_on_the_instruments(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        res = _FakeResult(design, {"R1.1": 0.5}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")}, bench={"V1": 0.8},
                          instruments={"SC1": ("VCC", "GND", 1e6, 0.0)})
        cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), copper_sim.snapshot(res), settings=Settings(cell=0.5))
        self.assertTrue(any("do not add up to zero" in n for n in cop.notes), cop.notes)
        self.assertFalse(any("instruments" in n for n in cop.notes), cop.notes)

    def test_the_trial_run_keeps_the_currents_of_the_answer(self) -> None:
        study = HeatStudy.__new__(HeatStudy)
        study.ambient, study.notes, study.copper_snap = 25.0, [], "first"  # type: ignore[assignment]
        study.acts, study.bench = {"Q1": ""}, {"analysis": {"type": "op"}}
        study.analysis = {"type": "op"}
        study.tell = lambda *_a: None  # type: ignore[assignment]
        runs = []

        def trial(_temperatures):
            runs.append(1)
            study.copper_snap = "trial"  # type: ignore[assignment]
            return {"Q1": 0.0}

        with mock.patch.object(study, "_solve", return_value=None), mock.patch.object(study, "_at", return_value=200.0), \
                mock.patch.object(study, "_circuit", side_effect=trial), mock.patch.object(study, "_power", side_effect=lambda p: p):
            _base, _loop, _power, acting = study._study_turn({"Q1": 0.0}, {"Q1": ("theta", (0.0, 1.0), "")}, None, None, None, None)  # type: ignore[arg-type]
        self.assertEqual((runs, acting, study.copper_snap), ([1], [], "first"))

    def test_a_net_that_the_board_does_not_have_gets_a_note(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC_NEW")]), "R1": ("R", [("1", "VCC_NEW")])})
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC_NEW": 5.0}, supplies={"V1": ("v", "VCC_NEW", "GND")})
        cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), copper_sim.snapshot(res), settings=Settings(cell=0.5))
        self.assertTrue(any("VCC_NEW" in n and "no net of this name" in n for n in cop.notes), cop.notes)

    def test_a_net_without_a_defined_current_gets_a_note(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        res = _FakeResult(design, {"R1.1": 1.0}, unsure={"R1.1"})
        cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), copper_sim.snapshot(res), settings=Settings(cell=0.5))
        self.assertTrue(any("VCC" in n and "no defined value" in n for n in cop.notes), cop.notes)

    def test_many_nets_without_a_defined_current_share_one_note(self) -> None:
        board = _strip_board()
        for count, end in ((3, "(N00, N01, N02)."), (15, "N11, and 3 more).")):
            names = ["N%02d" % i for i in range(count)]
            board.nets = names  # type: ignore[assignment]
            snap = copper_sim.NetSnapshot(modes={n: [] for n in names}, voltages={}, unsure=set(names))
            notes = copper_sim.solve_copper(board, _design({}), {}, snap).notes
            self.assertEqual(len(notes), 1, notes)
            self.assertTrue(notes[0].startswith("%d nets were left out" % count) and notes[0].endswith(end), notes)

    def test_a_pad_for_an_unknown_name_gets_a_note(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        for key, told in (("V1", True), ("V1+", False), ("VCC", False)):
            cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), copper_sim.snapshot(res), settings=Settings(cell=0.5), pads={key: "J1.1"})
            with self.subTest(key=key):
                self.assertEqual(any("The pad for %s has no effect" % key in n and "V1+" in n for n in cop.notes), told, cop.notes)

    def test_an_instrument_does_not_leave_out_the_net(self) -> None:
        # The supply also gives the current of the instrument, which has no pin.
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")]), "TP1": ("TP", [("1", "VCC")])})
        models = _models({"R1"})
        x = [0.0, 0.5, 1.0]
        for amps, solved in ((5e-6, 1), (0.05, 0)):
            meter = {"SC1": ("VCC", "GND", 5.0 / amps, 0.0)}
            for kind in ("op", "tran"):
                wave = (lambda v: Wave(x, [v] * 3, "time")) if kind == "tran" else (lambda v: v)
                res = _FakeResult(design, {"R1.1": wave(0.5)}, kind=kind, voltages={"VCC": wave(5.0)}, supplies={"V1": ("v", "VCC", "GND")},
                                  bench={"V1": wave(0.5 + amps)}, instruments=meter)
                cop = copper_sim.solve_copper(_strip_board(), design, models, copper_sim.snapshot(res), settings=Settings(cell=0.5))
                with self.subTest(amps=amps, kind=kind):
                    self.assertEqual(len(cop.nets), solved, cop.notes)
                    self.assertFalse(any("TP1" in n for n in cop.notes), cop.notes)
                    self.assertEqual(any("instruments" in n for n in cop.notes), not solved, cop.notes)

    def test_the_current_of_a_probe_at_an_edge(self) -> None:
        # 100 pF, 1 V in 10 ns = 10 mA for 10 ns of 1 us, plus 1 V at 1 Mohm.
        got = copper_sim._instrument_rms([0.0, 0.5e-6, 0.51e-6, 1e-6], [0.0, 0.0, 1.0, 1.0], 1e6, 100e-12, None)
        self.assertAlmostEqual(got, 1e-3, delta=1e-5)

    def test_the_drop_is_rms_for_one_and_for_several_modes(self) -> None:
        board = _strip_board(width_mm=1.0, length_mm=20.0)
        r = RHO_20 * 20e-3 / (1.0e-3 * 0.035e-3)
        one = solve_net(board, "VCC", [{"J1.1": 1.0, "R1.1": -1.0}], settings=Settings(cell=0.5, copper=0.035), temperature=lambda _l, _x, _y: 20.0)
        two = solve_net(board, "VCC", [{"J1.1": 0.6, "R1.1": -0.6}, {"J1.1": 0.8, "R1.1": -0.8}], settings=Settings(cell=0.5, copper=0.035), temperature=lambda _l, _x, _y: 20.0)
        self.assertAlmostEqual(one.drop_rms, r, delta=0.06 * r)
        self.assertAlmostEqual(one.drop_rms, max(one.drop.values()) - min(one.drop.values()), places=12)
        self.assertAlmostEqual(two.drop_rms, one.drop_rms, places=9)

    def test_small_nets_of_a_transient_need_no_modes(self) -> None:
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        res = _FakeResult(design, {"R1.1": Wave([0.0, 1.0], [0.0, 0.049], "time")}, kind="tran", supplies={"V1": ("v", "VCC", "GND")})
        with mock.patch.object(copper_sim, "pin_modes", side_effect=AssertionError("not needed")):
            snap = copper_sim.snapshot(res)
        cop = copper_sim.solve_copper(_strip_board(), design, _models({"R1"}), snap, settings=Settings(cell=0.5))
        self.assertEqual(cop.skipped_small, 1)

    def test_cancel_stops_the_snapshot(self) -> None:
        design = _design({"R1": ("R", [("1", "VCC")])})
        stop = threading.Event()
        stop.set()
        with self.assertRaises(Cancelled):
            copper_sim.snapshot(_FakeResult(design, {"R1.1": 1.0}), None, stop)

    def test_cancel_during_copper_solve(self) -> None:
        board = _strip_board()
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        res = _FakeResult(design, {"R1.1": 2.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        snap = copper_sim.snapshot(res)
        stop = threading.Event()
        real_solve = copper_sim.solve_net

        def cancel_inside(b, net, *args, **kwargs):
            stop.set()
            return real_solve(b, net, *args, **kwargs)

        with mock.patch.object(copper_sim, "solve_net", side_effect=cancel_inside), self.assertRaises(Cancelled):
            copper_sim.solve_copper(board, design, models, snap, settings=Settings(cell=0.5), cancel=stop)

    def test_heat_study_copper_ceiling_and_not_settled(self) -> None:
        board = _strip_board()
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        models["J1"] = Model(ref="J1", kind="connector", origin="open", write=None)
        snap = copper_sim.snapshot(_FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")}))

        fake_proj = SimpleNamespace(
            lock=threading.RLock(),
            bench={"heat": {"cell": 1.0, "ambient": 25.0}, "temperature": 25.0, "analysis": {"type": "op"}, "sources": [], "loads": [], "parts": {}, "vars": []},
            models=models,
            design=design,
            board=lambda: board,
        )

        # Case 1: copper temperature exceeds CEILING -> "too hot", 1 turn only.
        study = HeatStudy(None, fake_proj)  # type: ignore[arg-type]
        study.copper_snap = snap
        study._circuit = lambda t: {"R1": 0.0}  # type: ignore[assignment]
        calls = []

        def fake_copper(*args, **kwargs):
            calls.append(1)
            return copper_sim.CopperResult(loss=1.0, loss_map={(0, 10.0, 10.0): 1.0}, nets=[], notes=[])

        hot_field = thermal.Field(rise=[[CEILING + 10.0] * 800, [CEILING + 10.0] * 800], outer=1, iterations=1, power=1.0, loss=1.0, balance=0.0, settled=True)
        with mock.patch.object(copper_sim, "solve_copper", side_effect=fake_copper), mock.patch.object(thermal, "solve", return_value=hot_field):
            r = study.run()
        self.assertEqual(r.state, "too hot")
        self.assertEqual(r.copper.state, "too hot")
        self.assertEqual(len(calls), 1)

        # Case 2: loss moves > 1% on every turn -> stops after COPPER_TURNS with "not settled".
        study2 = HeatStudy(None, fake_proj)  # type: ignore[arg-type]
        study2.copper_snap = snap
        study2._circuit = lambda t: {"R1": 0.0}  # type: ignore[assignment]
        seq = [1.0, 1.2, 1.4, 1.6, 1.8]
        idx = [0]

        def drifting(*args, **kwargs):
            val = seq[idx[0]]
            idx[0] += 1
            return copper_sim.CopperResult(loss=val, loss_map={(0, 10.0, 10.0): val}, nets=[], notes=[])

        warmer = [thermal.Field(rise=[[t] * 800, [t] * 800], outer=1, iterations=1, power=1.0, loss=1.0, balance=0.0, settled=True) for t in (20.0, 30.0, 40.0, 50.0, 60.0)]
        with mock.patch.object(copper_sim, "solve_copper", side_effect=drifting), mock.patch.object(thermal, "solve", side_effect=warmer):
            r2 = study2.run()
        self.assertEqual(r2.state, "not settled")
        self.assertEqual(r2.copper.state, "not settled")
        self.assertEqual(r2.copper.turns, COPPER_TURNS)
        self.assertEqual(idx[0], COPPER_TURNS + 1)  # 1 ambient + COPPER_TURNS updates
        self.assertTrue(any("copper loss still moved" in n.lower() for n in r2.notes), r2.notes)

        # Case 3: the board has the same temperature after the second turn -> the copper is not solved a third time.
        study3, idx[0] = HeatStudy(None, fake_proj), 0  # type: ignore[arg-type]
        study3.copper_snap = snap
        study3._circuit = lambda t: {"R1": 0.0}  # type: ignore[assignment]
        with mock.patch.object(copper_sim, "solve_copper", side_effect=drifting), mock.patch.object(thermal, "solve", return_value=warmer[0]):
            r3 = study3.run()
        self.assertEqual((r3.state, r3.copper.state, r3.copper.turns, idx[0]), ("settled", "settled", 2, 2))

        # The same, but the currents change with the second turn -> a third solution.
        study4, idx[0], runs = HeatStudy(None, fake_proj), 0, [0]  # type: ignore[arg-type]
        study4.copper_snap = snap
        study4._circuit = lambda t: {"R1": 0.0}  # type: ignore[assignment]
        more = copper_sim.NetSnapshot(**{**vars(snap), "modes": {net: [{pin: 1.02 * i for pin, i in m.items()} for m in modes] for net, modes in snap.modes.items()}})
        self.assertAlmostEqual(copper_sim.moved(snap, more), 0.02 / 1.02)
        turn = study4._study_turn

        def study_turn(*args):
            runs[0] += 1
            study4.copper_snap = more if runs[0] >= 2 else snap
            return turn(*args)
        study4._study_turn = study_turn  # type: ignore[method-assign]
        with mock.patch.object(copper_sim, "solve_copper", side_effect=drifting), mock.patch.object(thermal, "solve", return_value=warmer[0]):
            r4 = study4.run()
        self.assertEqual((r4.copper.state, r4.copper.turns, idx[0]), ("settled", 3, 3))

        # Case 3: the loop of the parts fails, so the copper loss is not worked out again.
        for failed, copper_rise, want in (("too hot", 20.0, "too hot"), ("runaway", 20.0, "runaway"), ("runaway", CEILING + 10.0, "runaway")):
            study3 = HeatStudy(None, fake_proj)  # type: ignore[arg-type]
            study3.copper_snap = snap
            study3._circuit = lambda t: {"R1": 0.0}  # type: ignore[assignment]
            field = thermal.Field(rise=[[copper_rise] * 800, [copper_rise] * 800], outer=1, iterations=1, power=1.0, loss=1.0, balance=0.0, settled=True)
            turn = lambda power, *_a, _f=field, _s=failed: (_f, Loop(_s, [300.0], [0.0], 0.0, 1), power, ["R1"])  # noqa: E731
            with mock.patch.object(copper_sim, "solve_copper", side_effect=fake_copper), mock.patch.object(thermal, "solve", return_value=field), \
                    mock.patch.object(study3, "_study_turn", side_effect=turn):
                r3 = study3.run()
            with self.subTest(failed=failed, rise=copper_rise):
                self.assertEqual(r3.state, want)
                self.assertNotEqual(r3.copper.state, "settled")
                if copper_rise < CEILING:
                    self.assertTrue(any("real loss is higher" in n for n in r3.notes), r3.notes)

    def test_traces_must_be_true_or_false(self) -> None:
        self.assertEqual([bool(_check_heat({"traces": v})) for v in (True, False, None, 0, 1, "off")], [False, False, False, True, True, True])

    def test_open_and_named_pads(self) -> None:
        extra = (
            '  (footprint "Test:Conn2" (layer "F.Cu") (at 5 14)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
            '  )\n'
            '  (segment (start 5 14) (end 5 10) (width 1.0) (layer "F.Cu") (net 1))\n'
        )
        board = _strip_board(extra_body=extra)
        design = _design({
            "J1": ("J", [("1", "VCC")]),
            "J2": ("J", [("1", "VCC")]),
            "R1": ("R", [("1", "VCC")]),
        })
        models = _models({"R1"})
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        snap = copper_sim.snapshot(res)

        skipped = copper_sim.solve_copper(board, design, models, snap, settings=Settings(cell=0.5, copper=0.035)).answer()
        self.assertEqual(skipped["open"], [{"net": "VCC", "end": "V1+", "choices": ["J1.1", "J2.1", "R1.1"]}])
        self.assertEqual(skipped["pads"], [])

        solved = copper_sim.solve_copper(board, design, models, snap, settings=Settings(cell=0.5, copper=0.035), pads={"V1+": "J1.1"}).answer()
        self.assertEqual(solved["open"], [])
        self.assertEqual(solved["pads"], [{"net": "VCC", "end": "V1+", "pad": "J1.1", "choices": ["J1.1", "J2.1", "R1.1"], "named": True}])

        # Two terminals on one net: naming only one keeps it in "pads" while the other is in "open".
        res2 = _FakeResult(design, {"R1.1": 0.0}, voltages={"VCC": 5.0}, supplies={"PSU1": ("p", "VCC", "GND"), "LOAD1": ("l", "VCC", "GND")},
                           loads=("LOAD1",), bench={"PSU1": 1.0, "LOAD1": 1.0})
        half = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res2), settings=Settings(cell=0.5, copper=0.035), pads={"PSU1+": "J1.1"}).answer()
        self.assertEqual(len(half["open"]), 1)
        self.assertEqual(half["open"][0]["end"], "LOAD1+")
        self.assertEqual(half["open"][0]["choices"], ["J1.1", "J2.1", "R1.1"])
        self.assertEqual(half["pads"], [{"net": "VCC", "end": "PSU1+", "pad": "J1.1", "choices": ["J1.1", "J2.1", "R1.1"], "named": True}])

    def test_automatic_pad_in_pads_named_false(self) -> None:
        board = _strip_board()
        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        models = _models({"R1"})
        res = _FakeResult(design, {"R1.1": 1.0}, voltages={"VCC": 5.0}, supplies={"V1": ("v", "VCC", "GND")})
        solved = copper_sim.solve_copper(board, design, models, copper_sim.snapshot(res), settings=Settings(cell=0.5, copper=0.035)).answer()
        self.assertEqual(solved["open"], [])
        self.assertEqual(solved["pads"], [{"net": "VCC", "end": "V1+", "pad": "J1.1", "choices": ["J1.1", "R1.1"], "named": False}])

    def test_traces_off_answer_unchanged(self) -> None:
        from kispice.sim.heat import HeatResult

        ans = HeatResult(state="settled", parts={}, ambient=27.0, copper=None).answer()
        self.assertEqual(
            set(ans.keys()),
            {"state", "ambient", "notes", "unknown", "blind", "doubts", "runs", "gain", "window", "parts", "map", "copper"},
        )
        self.assertIsNone(ans["copper"])

    def test_cli_no_traces_and_wrong_pad(self) -> None:
        import io
        import json
        from contextlib import redirect_stderr, redirect_stdout
        from kispice.__main__ import main
        from kispice.features import heat as heat_feat
        from kispice.sim.heat import HeatResult

        extra = (
            '  (footprint "Test:Conn2" (layer "F.Cu") (at 5 14)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
            '  )\n'
        )
        board = _strip_board(extra_body=extra)
        design = _design({"J1": ("J", [("1", "VCC")]), "J2": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        design.ground = "GND"

        def fake_proj():
            bench = {
                "sources": [{"id": "PSU1", "type": "psu", "plus": "VCC", "minus": "", "on": True}],
                "loads": [],
                "analysis": {"type": "op"},
                "heat": {},
            }
            proj = SimpleNamespace(design=design, board=lambda: board, bench=bench)
            proj.set_bench = lambda b, save=False: setattr(proj, "bench", b)
            return proj

        fake_result = HeatResult(state="settled", parts={}, ambient=27.0, copper=None)
        p1 = fake_proj()
        out = io.StringIO()
        with mock.patch.object(heat_feat, "open_project", return_value=p1), \
                mock.patch.object(heat_feat, "Simulator", return_value=SimpleNamespace(close=lambda: None)), \
                mock.patch.object(heat_feat, "work_out", return_value=fake_result), \
                redirect_stdout(out):
            code = main(["heat", "x", "--no-traces", "--json"])
        self.assertEqual(code, 0)
        self.assertIs(p1.bench["heat"]["traces"], False)
        self.assertIsNone(json.loads(out.getvalue())["copper"])

        # Wrong pad on a valid terminal -> exit code 2 naming choices.
        err = io.StringIO()
        with mock.patch.object(heat_feat, "open_project", return_value=fake_proj()), redirect_stderr(err):
            code = main(["heat", "x", "--pad", "PSU1+=J99.1"])
        self.assertEqual(code, 2)
        for pad in ("J1.1", "J2.1", "R1.1"):
            self.assertIn(pad, err.getvalue())

        # Wrong terminal/net -> exit code 2 naming terminals.
        err2 = io.StringIO()
        with mock.patch.object(heat_feat, "open_project", return_value=fake_proj()), redirect_stderr(err2):
            code = main(["heat", "x", "--pad", "NOPE+=J1.1"])
        self.assertEqual(code, 2)
        self.assertIn("PSU1+", err2.getvalue())

        # Repeat --pad accepted.
        p2 = fake_proj()
        with mock.patch.object(heat_feat, "open_project", return_value=p2), \
                mock.patch.object(heat_feat, "Simulator", return_value=SimpleNamespace(close=lambda: None)), \
                mock.patch.object(heat_feat, "work_out", return_value=fake_result), \
                redirect_stdout(io.StringIO()):
            code = main(["heat", "x", "--pad", "PSU1+=J1.1", "--pad", "VCC=J2.1"])
        self.assertEqual(code, 0)
        self.assertEqual(p2.bench["heat"]["pads"], {"PSU1+": "J1.1", "VCC": "J2.1"})

        # A pad for the net replaces the saved pad of a terminal on that net, not the others.
        p3 = fake_proj()
        p3.bench["heat"]["pads"] = {"PSU1+": "J1.1", "X9+": "R1.1"}
        with mock.patch.object(heat_feat, "open_project", return_value=p3), \
                mock.patch.object(heat_feat, "Simulator", return_value=SimpleNamespace(close=lambda: None)), \
                mock.patch.object(heat_feat, "work_out", return_value=fake_result), \
                redirect_stdout(io.StringIO()):
            code = main(["heat", "x", "--pad", "VCC=J2.1"])
        self.assertEqual(code, 0)
        self.assertEqual(p3.bench["heat"]["pads"], {"X9+": "R1.1", "VCC": "J2.1"})

    def test_cli_pad_name_with_equals(self) -> None:
        from kispice.features.heat import _pads_in

        self.assertEqual(_pads_in(["A=B=J1.1", "PSU1+ = J2.1"]), {"A=B": "J1.1", "PSU1+": "J2.1"})
        for bad in ("J1.1", "=J1.1", "PSU1+="):
            with self.assertRaises(ValueError):
                _pads_in([bad])

    def test_wrong_pad_of_a_small_terminal_has_a_note(self) -> None:
        from kispice.sim.copper import _place

        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        for named, count in (({"E2-": "Z9.9"}, 1), ({}, 0)):
            told, pads = [], []
            why = _place("VCC", [{"PSU1+": 1.0, "E2-": 0.001}], ["PSU1+", "E2-"], design, _strip_board(), named, told.append, [], pads)
            self.assertEqual(why, "")
            self.assertEqual([p["pad"] for p in pads], ["J1.1", "J1.1"])
            self.assertEqual(len(told), count, told)
        self.assertEqual(told, [])

    def test_no_note_about_a_small_terminal_when_the_net_is_left_out(self) -> None:
        from kispice.sim.copper import _place

        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        told, rows, named = [], [], {"PSU1+": "J1.1", "L+": "Q9.9", "E2-": "Z9.9"}
        why = _place("VCC", [{"PSU1+": 1.0, "L+": 0.9, "E2-": 0.001}], ["PSU1+", "L+", "E2-"], design, _strip_board(), named, told.append, rows)
        self.assertIn("Q9.9 for L+", why)
        self.assertEqual([r["end"] for r in rows], ["L+"])
        self.assertEqual(told, [])

    def test_no_place_notes_when_solve_net_leaves_the_net_out(self) -> None:
        extra = (
            '  (footprint "Test:Unrouted" (layer "F.Cu") (at 30 5)\n'
            '    (property "Reference" "J2" (at 0 0) (layer "F.SilkS"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "VCC"))\n'
            '  )\n'
        )
        board = _strip_board(extra_body=extra)
        design = _design({"J1": ("J", [("1", "VCC")]), "J2": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        snap = copper_sim.NetSnapshot(
            modes={"VCC": [{"PSU1+": 1.0, "E2-": 0.001, "R1.1": -1.001}]},
            voltages={"VCC": 5.0},
            ends={"VCC": ["PSU1+", "E2-"]},
        )
        res = copper_sim.solve_copper(board, design, _models(["R1"]), snap, pads={"PSU1+": "J2.1", "E2-": "Z9.9"})
        self.assertEqual(res.nets, [])
        self.assertTrue(any("was left out of the copper heat" in n for n in res.notes), res.notes)
        self.assertFalse(any("KiSpice uses J2.1" in n for n in res.notes), res.notes)

    def test_blank_terminal_pad_falls_back_to_net_pad(self) -> None:
        from kispice.sim.copper import _bench_pad

        design = _design({"J1": ("J", [("1", "VCC")]), "R1": ("R", [("1", "VCC")])})
        pad, why, _choices, is_named = _bench_pad("VCC", "PSU1+", design, _strip_board(), {"PSU1+": "  ", "VCC": "R1.1"})
        self.assertEqual((pad, why, is_named), ("R1.1", "", True))

    def test_other_terminal_goes_to_the_same_connector(self) -> None:
        from kispice.sim.copper import _bench_pad
        from tests.test_currents import _pad_fp, _wrap_board

        body = "".join(_pad_fp(ref, num, x, y, 1.0, 1.0, net=net) for ref, num, x, y, net in (
            ("J1", "1", 5.0, 5.0, '1 "VCC"'), ("J1", "2", 5.0, 15.0, '2 "GND"'), ("J2", "1", 25.0, 5.0, '3 "OUT"'), ("J2", "2", 25.0, 15.0, '2 "GND"'), ("J2", "3", 25.0, 18.0, '2 "GND"')))
        board = _wrap_board(body, w=30.0, h=20.0, nets='  (net 0 "")\n  (net 1 "VCC")\n  (net 2 "GND")\n  (net 3 "OUT")\n')
        design = _design({"J1": ("J", [("1", "VCC"), ("2", "GND")]), "J2": ("J", [("1", "OUT"), ("2", "GND"), ("3", "GND")])})
        nets = {"PSU1+": "VCC", "PSU1-": "GND", "LOAD1+": "OUT", "LOAD1-": "GND"}
        self.assertEqual(_bench_pad("GND", "PSU1-", design, board, {}, nets)[0], "J1.2")
        self.assertEqual(_bench_pad("GND", "PSU1-", design, board, {})[0], None)
        self.assertEqual(_bench_pad("GND", "LOAD1-", design, board, {}, nets)[0], None)  # J2 has two pads on GND
        self.assertEqual(_bench_pad("GND", "PSU1-", design, board, {"PSU1-": "J2.3"}, nets)[0], "J2.3")

    def test_top_list_keeps_the_densest_track(self) -> None:
        from kispice.sim.copper import TOP_MOST, _most

        items = [SimpleNamespace(loss=100.0 - i, density=1.0) for i in range(30)] + [SimpleNamespace(loss=0.1, density=9.0)]
        top = _most(items, lambda t: t.loss, lambda t: t.density)
        self.assertEqual(len(top), TOP_MOST + 1)
        self.assertIs(top[-1], items[-1])
        self.assertEqual(len(_most(items[:30], lambda t: t.loss, lambda t: t.density)), TOP_MOST)
        self.assertEqual(_most([], lambda t: t.loss, lambda t: t.density), [])

    def test_cli_copper_table_and_open(self) -> None:
        import io
        from contextlib import redirect_stdout
        from kispice.features.heat import _heat_table

        ans = {
            "state": "settled",
            "ambient": 27.0,
            "window": "at the operating point",
            "unknown": [],
            "blind": [],
            "doubts": [],
            "parts": [],
            "copper": {
                "loss": 0.125,
                "state": "settled",
                "nets": [{
                    "net": "VCC",
                    "loss": 0.125,
                    "drop": 0.05,
                    "density": 12.3,
                    "via_current": 0.5,
                    "vias": [{"x": 1, "y": 1}],
                }],
                "open": [{"net": "GND", "end": "PSU1-", "choices": ["J1.2", "J2.1"]}],
            },
        }
        buf = io.StringIO()
        with redirect_stdout(buf):
            _heat_table(ans)
        text = buf.getvalue()
        self.assertIn("Copper:", text)
        self.assertIn("VCC", text)
        self.assertIn("PSU1- (GND): J1.2, J2.1", text)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class CopperIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sim = Simulator()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.sim.close()

    def project(self, heat):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(folder), True)
        shutil.copytree(str(EXAMPLE), str(folder / "b"))
        p = Project(folder / "b")
        p.bench["heat"] = dict(heat)
        return p

    def test_pin_current_sign_convention_on_known_circuit(self) -> None:
        p = self.project({"cell": 1.0, "traces": False})
        pt = operating_point(self.sim, p)
        modes = copper_sim.net_modes(pt.result)
        # Pick a resistor with a nonzero voltage drop between its two pins.
        found = None
        for ref, comp in p.design.components.items():
            if comp.prefix == "R" and len(comp.pins) == 2:
                p1, p2 = sorted(comp.pins.values(), key=lambda x: x.number)
                if p1.net and p2.net and p1.net != p2.net:
                    v1, v2 = pt.voltages.get(p1.net), pt.voltages.get(p2.net)
                    if v1 is not None and v2 is not None and abs(v1 - v2) > 0.1:
                        found = (ref, p1, p2, v1, v2)
                        break
        self.assertIsNotNone(found, "Expected a resistor with > 0.1 V across it")
        ref, p1, p2, v1, v2 = found
        hi, lo = (p1, p2) if v1 > v2 else (p2, p1)
        # Current flows inside the resistor from hi to lo:
        # leaves hi's copper (negative into copper) and enters lo's copper (positive into copper).
        i_hi = modes[hi.net][0][hi.id]
        i_lo = modes[lo.net][0][lo.id]
        self.assertLess(i_hi, 0.0)
        self.assertGreater(i_lo, 0.0)
        self.assertAlmostEqual(i_hi, -i_lo, places=9)

    def test_a_supply_and_a_load_on_the_example(self) -> None:
        # The currents of a net add up to zero only when pins, supplies and loads have the right signs. Else the net is left out.
        p = self.project({"cell": 1.0})
        p.bench["analysis"] = {"type": "op"}
        p.bench["sources"][0].update(volts=9, limit=3)
        load = {"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "GND", "ohms": 10, "on": True}
        p.bench["loads"] = [load]
        r = HeatStudy(self.sim, p).run()
        assert r.copper is not None
        nets = {n.net: n for n in r.copper.nets}
        self.assertEqual(set(nets), {"+5V", "+12V", "GND", "/VIN", "Net-(D1-A)"})
        self.assertGreater(nets["+5V"].density, 0.45 / (0.5 * 0.035) * 0.9)  # about 0.5 A in a track of 0.5 mm
        self.assertAlmostEqual(nets["GND"].loss / nets["GND"].drop, 0.5, delta=0.05)  # the same 0.5 A flows back
        self.assertEqual({q["end"]: q["pad"] for q in r.copper.pads if q["net"] == "GND"}, {"PSU1-": "J1.2", "LOAD1-": "J2.3", "SIG1-": "J2.3"})
        self.assertFalse(any("PSU1-" in n for n in r.notes), r.notes)

        # +12V has no connector: both ends of LOAD2 stay open, and their nets are left out.
        p.bench["loads"] = [load, {"id": "LOAD2", "type": "r", "plus": "+12V", "minus": "GND", "ohms": 100, "on": True}]
        r = HeatStudy(self.sim, p).run()
        self.assertEqual({n.net for n in r.copper.nets}, {"+5V", "/VIN", "Net-(D1-A)"})
        self.assertTrue(any("GND" in n and "LOAD2-" in n and "J1.2" in n for n in r.notes), r.notes)
        self.assertEqual(len(r.notes), len(set(r.notes)), r.notes)
        self.assertEqual((r.state, r.copper.state), ("settled", "settled"))

    def test_traces_off_matches_no_copper(self) -> None:
        p = self.project({"cell": 1.0, "ambient": 30.0, "traces": False, "parts": {"U1": {"power": 1.0, "jb": 10.0}}})
        with mock.patch.object(copper_sim, "solve_copper", side_effect=AssertionError("should not solve copper")):
            r_off = HeatStudy(self.sim, p).run()
        self.assertIsNone(r_off.copper)
        self.assertEqual(r_off.state, "settled")
        self.assertAlmostEqual(r_off.parts["U1"].high, r_off.parts["U1"].board + 10.0, places=9)

        self.assertFalse(any("copper heat" in n for n in r_off.notes), r_off.notes)

        # Only the power of the parts goes into the board.
        seen = []
        real = Grid.problem

        def spy(grid, watts, way="pads", extra=None):
            seen.append(extra)
            return real(grid, watts, way, extra=extra)

        with mock.patch.object(Grid, "problem", spy):
            r_ref = HeatStudy(self.sim, p).run()
        self.assertTrue(seen)
        self.assertEqual([e for e in seen if e], [])

        def _without_shares(answer):
            out = dict(answer)
            out["notes"] = [n for n in answer.get("notes", ()) if not n.startswith("Heat shares were worked out for the ")]
            out["parts"] = [{k: v for k, v in part.items() if k != "shares"} for part in answer.get("parts", ())]
            return out

        self.assertEqual(_without_shares(r_off.answer()), _without_shares(r_ref.answer()))

    def test_a_probe_on_the_example_changes_nothing(self) -> None:
        nets = []
        for probe in (False, True):
            p = self.project({"cell": 1.0})
            p.bench["analysis"] = {"type": "op"}
            p.bench["sources"][0].update(volts=9, limit=3)
            p.bench["loads"] = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "GND", "ohms": 10, "on": True}]
            p.bench["instruments"] = [{"id": "SC1", "type": "scope1", "plus": "+5V", "minus": "GND", "on": True}] if probe else []
            r = HeatStudy(self.sim, p).run()
            nets.append({n.net: n.loss for n in r.copper.nets})
        self.assertEqual(set(nets[0]), set(nets[1]))
        for net, loss in nets[0].items():
            self.assertAlmostEqual(nets[1][net], loss, delta=1e-3 * loss)

    def test_the_note_of_a_moved_power_stays(self) -> None:
        # The second turn of the copper starts with the warm power. The note compares with the cold power.
        def study(traces):
            p = self.project({"cell": 1.0, "traces": traces, "parts": {"U1": {"power": 2, "jb": 1}, "R1": {"jb": 20000, "tc": 0.005}}})
            p.bench["analysis"] = {"type": "tran", "stop": "20m"}
            p.bench["sources"][0].update(volts=9, limit=3)
            p.bench["loads"] = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "GND", "ohms": 10, "on": True}]
            return HeatStudy(self.sim, p).run()

        off, on = study(False), study(True)
        self.assertTrue(any("moved by more than 10 %" in n for n in off.notes), off.notes)
        self.assertGreater(on.copper.turns, 1)
        self.assertTrue(any("moved by more than 10 %" in n for n in on.notes), on.notes)

    def test_others_and_second_grid_include_copper_loss(self) -> None:
        p = self.project({"cell": 1.0, "ambient": 25.0, "parts": {"U1": {"power": 0.5, "ja": 100.0, "limit": 200.0}}})
        study = HeatStudy(self.sim, p)
        seen_problems = []
        real_solve = thermal.solve

        def spy_solve(prob, *args, **kwargs):
            seen_problems.append(sum(v for layer in prob.q for v in layer))
            return real_solve(prob, *args, **kwargs)

        fake_cop = copper_sim.CopperResult(loss=2.0, loss_map={(0, 20.0, 20.0): 2.0}, nets=[], notes=[])
        # First copper run gives 2.0 W, second run gives 2.0 W (settled).
        with mock.patch.object(copper_sim, "solve_copper", return_value=fake_cop), mock.patch.object(thermal, "solve", side_effect=spy_solve):
            r = study.run()
        # Both _solve and _second coarse grid must include the 2.0 W copper loss.
        self.assertGreaterEqual(len(seen_problems), 2)
        for total_q in seen_problems:
            self.assertGreaterEqual(total_q, 2.0 - 1e-9)
        # U1 uses RthJA, so `others` must reflect the 2.0 W copper loss on the board.
        self.assertGreater(study.others.get("U1", 0.0), 1.0)
        self.assertIsNotNone(r.copper)


if __name__ == "__main__":
    unittest.main()
