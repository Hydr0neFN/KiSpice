"""Tests for kispice.sim.loop and kispice.features.loop."""

from __future__ import annotations

import cmath
import math
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import bench as benchmod
from kispice.__main__ import parser
from kispice.kicad.design import Component, Design, Pin
from kispice.kicad.spicefile import KicadNetlist
from kispice.expr import unwrap_degrees
from kispice.ngspice.deck import Builder, DeckError, _zero_ac
from kispice.parts import attach
from kispice.parts.model import Block, Model, Param
from kispice.sim.analysis import Simulator, operating_point
from kispice.sim.loop import loop_csv, loop_gain, margins
from tests import ngrun


def _fake_project(design: Design, models: dict, b: dict) -> SimpleNamespace:
    proj = SimpleNamespace(
        design=design,
        models=models,
        bench=b,
        netlist=KicadNetlist(),
        library=[],
        folder=Path("."),
        lock=threading.RLock(),
        _setting=lambda bench: None,
        choose_models=lambda bench: models,
    )

    def make_deck(analysis=None, sense=None, changes=None, float_test=False, options="", bench=None, models=None,
                  lifted=(), bridges=(), probe=None, heat=None):
        used_b = bench or proj.bench
        used_m = models or proj.models
        what = benchmod.normalize({"analysis": dict(analysis or used_b["analysis"])})["analysis"]
        return Builder(proj.design, used_m, used_b, proj.netlist, proj.library, proj.folder, lifted, bridges, None, heat).build(what, sense, float_test, options, probe)

    proj.deck = make_deck
    return proj


def _wire_nets(design: Design) -> None:
    design.nets = {}
    for comp in design.components.values():
        for pin in comp.pins.values():
            if pin.net:
                design.nets.setdefault(pin.net, []).append(pin)


def _two_pole_amp(ref: str, a0: float, p1: float, p2: float, rout: float = 10.0) -> Model:
    c1 = 1.0 / (2.0 * math.pi * 1000.0 * p1)
    c2 = 1.0 / (2.0 * math.pi * 1000.0 * p2)
    block = Block("twopole_%g_%g_%g_%g" % (a0, p1, p2, rout), "twopole", [
        ".subckt twopole inp inm out gnd",
        "E_a n0 gnd inp inm %g" % a0,
        "R_1 n0 n1 1k",
        "C_1 n1 gnd %.12g" % c1,
        "E_b n2 gnd n1 gnd 1",
        "R_2 n2 n3 1k",
        "C_2 n3 gnd %.12g" % c2,
        "E_o n4 gnd n3 gnd 1",
        "R_o n4 out %g" % rout,
        ".ends twopole",
    ])
    m = Model(ref, "opamp", "user", pins=("1", "2", "3", "4"))
    m.write = lambda w, mm: w.add("X", "", "%s %s %s %s %s" % (w.node("1"), w.node("2"), w.node("3"), w.node("4"), w.use(block)))
    return m


def _res(ref: str, ohms: float) -> Model:
    m = Model(ref, "R", "ideal", two_pin=True, pins=("1", "2"))
    m.params["R"] = Param(ohms, "ohm", 1.0, 1e9, True, "R")
    m.write = lambda w, mm: w.add("R", "", "%s %s %s" % (w.node("1"), w.node("2"), ohms))
    return m


def _analytic_t(f: float, a0: float, p1: float, p2: float, beta: float) -> complex:
    return a0 * beta / ((1.0 + 1j * f / p1) * (1.0 + 1j * f / p2))


def _amp_project(a0: float = 1000.0, p1: float = 100.0, p2: float = 100e3, rf: float = 1000.0, rg: float = 1000.0, rout: float = 10.0) -> SimpleNamespace:
    design = Design("loop")
    u1 = Component("U1", "OPAMP", part="OPAMP")
    u1.pins = {
        "1": Pin("U1", "1", "IN+", net="IN"),
        "2": Pin("U1", "2", "IN-", net="FB"),
        "3": Pin("U1", "3", "OUT", net="OUT"),
        "4": Pin("U1", "4", "GND", net="GND"),
        "5": Pin("U1", "5", "NC", net=None),
    }
    r1 = Component("R1", "1k", part="R")
    r1.pins = {"1": Pin("R1", "1", "1", net="OUT"), "2": Pin("R1", "2", "2", net="FB")}
    r2 = Component("R2", "1k", part="R")
    r2.pins = {"1": Pin("R2", "1", "1", net="FB"), "2": Pin("R2", "2", "2", net="GND")}
    design.components = {"U1": u1, "R1": r1, "R2": r2}
    _wire_nets(design)
    design.set_ground("GND")
    b = benchmod.normalize({
        "sources": [{"id": "PSU1", "type": "psu", "plus": "IN", "volts": 1.0, "rout": 0.01}],
    })
    return _fake_project(design, {"U1": _two_pole_amp("U1", a0, p1, p2, rout), "R1": _res("R1", rf), "R2": _res("R2", rg)}, b)


class MarginTest(unittest.TestCase):
    def _margins(self, gain: float, start: float):
        freqs = [start * 10 ** (k / 50.0) for k in range(301)]
        t = [gain / ((1 + 1j * f / 100) * (1 + 1j * f / 1e3) * (1 + 1j * f / 1e4)) for f in freqs]
        return margins(freqs, [20 * math.log10(abs(v)) for v in t], unwrap_degrees(t))

    def test_the_start_of_the_band_does_not_change_the_margin(self) -> None:
        full, half, notes = self._margins(5e4, 1.0)
        self.assertAlmostEqual(full[0]["margin"], -72.9, delta=0.5)
        self.assertLess(half[0]["margin"], -50)
        self.assertEqual(len(notes), 1)
        late, _, notes = self._margins(5e4, 5e3)
        self.assertAlmostEqual(late[0]["margin"], full[0]["margin"], delta=0.5)
        self.assertTrue(any("not stable" in n for n in notes))
        self.assertTrue(any("lower frequency" in n for n in notes))
        self.assertEqual(self._margins(5.0, 1.0)[2], [])

    def _notes(self, t_of, start: float = 0.01):
        freqs = [start * 10 ** (k / 50.0) for k in range(501)]
        t = [t_of(1j * f) for f in freqs]
        return margins(freqs, [20 * math.log10(abs(v)) for v in t], unwrap_degrees(t))

    def test_a_loop_with_ac_coupling(self) -> None:
        low_pass = lambda s: 1 / ((1 + s / 1e3) * (1 + s / 1e5))
        unity, _, notes = self._notes(lambda s: 100 * (s / 10) / (1 + s / 10) * low_pass(s))
        self.assertEqual(len(unity), 2)
        self.assertAlmostEqual(unity[0]["margin"], 90, delta=2)
        self.assertGreater(unity[1]["margin"], 0)
        self.assertEqual(notes, [])
        three = self._notes(lambda s: 100 * ((s / 10) / (1 + s / 10)) ** 3 * low_pass(s))[2]  # three RC sections in a row oscillate at a low frequency
        self.assertTrue(any("around" in n for n in three))

    def test_a_lag_at_the_start_or_a_conditionally_stable_loop_has_no_note(self) -> None:
        self.assertEqual(self._notes(lambda s: 1e3 / (s * (1 + s)) * (1 + s / 10), 1.0)[2], [])
        turns = lambda s: 1e8 * (1 + s / 100) ** 2 / ((1 + s) ** 3 * (1 + s / 1e7))  # below -180 deg and back before 0 dB
        _, half, notes = self._notes(turns)
        self.assertEqual((len(half), notes), (2, []))

    def test_a_lag_of_more_than_one_turn_has_a_note(self) -> None:
        unity, _, notes = self._notes(lambda s: 1e3 / (1 + s / 100) ** 5)  # two closed-loop poles in the right half plane
        self.assertGreater(unity[0]["margin"], 100)
        self.assertTrue(any("around" in n for n in notes))

    def test_a_band_that_stops_above_0_db_asks_for_more(self) -> None:
        loop = lambda s: 100 * s / ((1 + s) * (1 + s / 1e3) ** 3)  # not stable; the gain is still above 1 at 3 kHz
        for points, want in ((325, "higher stop frequency"), (451, "not stable")):
            freqs = [1e-3 * 10 ** (k / 50.0) for k in range(points)]
            t = [loop(1j * f) for f in freqs]
            notes = margins(freqs, [20 * math.log10(abs(v)) for v in t], unwrap_degrees(t))[2]
            self.assertTrue(any(want in n for n in notes), notes)

    def test_a_late_start_with_a_phase_lead(self) -> None:
        lead = lambda s: 1e3 * (1 + s) / ((1 + s / 10) * (1 + s / 100) ** 5)  # not stable; the band starts at +36 deg and 63 dB
        for start in (0.01, 1.0):
            unity, _, notes = self._notes(lead, start)
            self.assertGreater(unity[0]["margin"], 100)
            self.assertTrue(any("around" in n for n in notes), (start, notes))
        peak = 210.0
        late = lambda s: 1761.87 / ((1 + s / 36.2) * (1 + s / 17.83) * (1 + s / peak / 3.65 + (s / peak) ** 2))  # the band starts above the peak
        unity, _, notes = self._notes(late, 304.0)
        self.assertLess(unity[0]["margin"], 0)
        self.assertTrue(any("margin is negative" in n for n in notes), notes)

    def test_a_stable_loop_has_no_false_note(self) -> None:
        stage = lambda s: (s / 0.1) / (1 + s / 0.1) * 1e8 * (1 + s / 100) ** 2 / ((1 + s) ** 3 * (1 + s / 1e7))
        freqs = [1e-9 * 10 ** (k / 50.0) for k in range(525)]  # the band stops at 30 Hz, where the gain is above 1
        t = [stage(1j * f) for f in freqs]
        self.assertGreater(abs(t[-1]), 1)
        notes = margins(freqs, [20 * math.log10(abs(v)) for v in t], unwrap_degrees(t))[2]
        self.assertEqual(len(notes), 1)
        self.assertIn("higher stop frequency", notes[0])
        peak = lambda s: 170.33 / ((1 + s / 19.23) * (1 + s / 690.35) * (1 + s / 4163.86 / 12.56 + (s / 4163.86) ** 2))
        self.assertEqual(self._notes(peak)[2], [])  # a sharp peak above the crossover, all closed-loop poles in the left half plane

    def test_positive_feedback_has_a_note(self) -> None:
        unity, _, notes = self._margins(-5.0, 10.0)
        self.assertLess(unity[0]["margin"], 0)
        self.assertTrue(any("positive" in n for n in notes))

    def test_gain_margin_ignores_noise_floor_crossings(self) -> None:
        # Crossings below -120 dB are solver noise (e.g. a pin in no loop).
        _, half_noise, _ = margins([10.0, 100.0, 1e3], [-150.0, -160.0, -170.0], [-160.0, -180.0, -200.0])
        self.assertEqual(half_noise, [])
        # A crossing above -120 dB is kept as a real gain margin.
        _, half_real, _ = margins([10.0, 100.0, 1e3], [-110.0, -119.0, -130.0], [-160.0, -180.0, -200.0])
        self.assertEqual(len(half_real), 1)
        self.assertAlmostEqual(half_real[0]["margin"], 119.0)

    def test_loop_csv_uses_lf_line_endings(self) -> None:
        text = loop_csv({"f": [10.0, 100.0], "db": [20.0, 0.0], "phase": [-45.0, -135.0]})
        self.assertNotIn("\r", text)
        self.assertTrue(text.startswith("frequency,magnitude_db,phase_deg\n"))

    def test_each_ac_magnitude_becomes_zero(self) -> None:
        for line, want in (("V1 a b DC 1 AC 1 90", "V1 a b DC 1 AC 0 90"), ("V1 a b AC {x} SIN(0 1 1k)", "V1 a b AC 0 SIN(0 1 1k)"), ("V1 a b AC SIN(0 1 1k)", "V1 a b AC 0 SIN(0 1 1k)"),
                           ("I1 a b 1 ac", "I1 a b 1 ac 0"), ("V1 ac n2 5", "V1 ac n2 5"), ("V1 a b AC=2", "V1 a b AC 0"), ("V__loop a b AC 1", "V__loop a b AC 1"), ("R1 a ac 1", "R1 a ac 1")):
            lines = [line]
            _zero_ac(lines, ("v__loop",))
            self.assertEqual(lines, [want])
        lines = ["V1 a b DC 1", "+ AC 1", "R1 a b 1", "+ ac 1"]
        _zero_ac(lines, ())
        self.assertEqual(lines, ["V1 a b DC 1", "+ AC 0", "R1 a b 1", "+ ac 1"])


class LoopProbeTest(unittest.TestCase):
    def test_probe_at_a_model_inverting_input(self) -> None:
        design = Design("loop")
        amp = Component("U1", "OPAMP", part="OPAMP")
        amp.pins = {
            "1": Pin("U1", "1", "OUT", "output", "OUT"),
            "2": Pin("U1", "2", "IN-", "input", "FB"),
            "3": Pin("U1", "3", "IN+", "input", "IN"),
            "4": Pin("U1", "4", "V-", "power_in", "GND"),
            "5": Pin("U1", "5", "V+", "power_in", "VCC"),
        }
        feedback = Component("R1", "1k", part="R")
        feedback.pins = {"1": Pin("R1", "1", "1", net="OUT"), "2": Pin("R1", "2", "2", net="FB")}
        design.components = {"U1": amp, "R1": feedback}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "VCC", "volts": 5.0}]})
        ltspice = attach.LtspiceLibrary()
        for minus in ("inm", "in_m"):
            with self.subTest(minus=minus):
                text = (f".subckt amp inp {minus} out vcc vee\n"
                        f"E1 out vee inp {minus} 1000\nR1 vcc vee 100k\n.ends amp\n")
                model = attach.bind(amp, {"type": "spice", "text": text}, Path("."), ltspice)
                self.assertEqual(model.mapping["rows"], [["3", "2", "1", "5", "4"]])
                deck = Builder(design, {"U1": model, "R1": _res("R1", 1000)}, b).build({"type": "op"}, sense=set(), loop_pin="U1.2")
                self.assertIn(f"V__loop {deck.loop_node} {deck.nodes['FB']} DC 0 AC 0", deck.lines)


@unittest.skipUnless(ngrun.available(), "ngspice is not installed")
class LoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = Simulator()
        self.addCleanup(self.sim.close)

    def test_two_pole_amp_matches_formula_at_three_break_points(self) -> None:
        a0, p1, p2, rf, rg, rout = 1000.0, 100.0, 100e3, 1000.0, 1000.0, 10.0
        beta = rg / (rg + rf + rout)
        proj = _amp_project(a0, p1, p2, rf, rg, rout)

        results = [loop_gain(self.sim, proj, pin, 10.0, 10e6, 20) for pin in ("U1.3", "U1.2", "R1.1")]
        ref = results[0]
        self.assertAlmostEqual(ref.phase[0], math.degrees(cmath.phase(_analytic_t(ref.frequency[0], a0, p1, p2, beta))), delta=1.0)
        for f, t in zip(ref.frequency, ref.T):
            exp = _analytic_t(f, a0, p1, p2, beta)
            self.assertLess(abs(abs(t) - abs(exp)) / abs(exp), 0.01, "mag at %.1f Hz" % f)
            diff = (math.degrees(cmath.phase(t)) - math.degrees(cmath.phase(exp)) + 180.0) % 360.0 - 180.0
            self.assertLess(abs(diff), 1.0, "phase at %.1f Hz" % f)

        # Same T for break at output, feedback pin and divider resistor.
        for other in results[1:]:
            for t_ref, t_other in zip(ref.T, other.T):
                self.assertLess(abs(abs(t_ref) - abs(t_other)) / abs(t_ref), 0.005)
                diff = (math.degrees(cmath.phase(t_ref)) - math.degrees(cmath.phase(t_other)) + 180.0) % 360.0 - 180.0
                self.assertLess(abs(diff), 0.5)

        # Analytic crossover: solve |A0*beta|^2 = (1+(f/p1)^2)*(1+(f/p2)^2).
        k = (a0 * beta) ** 2
        b_coef = p1 ** 2 + p2 ** 2
        c_coef = (1.0 - k) * (p1 ** 2) * (p2 ** 2)
        f_cross_exp = math.sqrt((-b_coef + math.sqrt(b_coef ** 2 - 4.0 * c_coef)) / 2.0)
        ph_exp = -math.degrees(math.atan(f_cross_exp / p1) + math.atan(f_cross_exp / p2))
        pm_exp = 180.0 + ph_exp
        self.assertIsNotNone(ref.crossover)
        self.assertLess(abs(ref.crossover - f_cross_exp) / f_cross_exp, 0.01)
        self.assertAlmostEqual(ref.phase_margin, pm_exp, delta=1.0)

    def test_operating_point_unchanged_with_probe(self) -> None:
        from kispice.sim.analysis import build_deck

        proj = _amp_project()
        base = operating_point(self.sim, proj)
        deck = build_deck(proj, {"type": "op"}, sense=set(), loop_pin="U1.3")
        worker = self.sim.pool.take()
        try:
            lines = [line for line in deck.to_worker(small_signal=True) if not line.lower().startswith(".save ")]
            with worker.run(lines, ["op"], timeout=30.0) as run:
                self.assertTrue(run.ok, run.messages())
                for net in ("IN", "FB", "OUT"):
                    node = deck.nodes[net]
                    self.assertAlmostEqual(run.plots[0].scalar(node), base.voltages[net], delta=1e-6)
                self.assertAlmostEqual(run.plots[0].scalar(deck.loop_node), base.voltages["OUT"], delta=1e-6)
        finally:
            self.sim.pool.give(worker)

    def test_invalid_pins_refused(self) -> None:
        proj = _amp_project()
        with self.assertRaisesRegex(DeckError, "not connected"):
            loop_gain(self.sim, proj, "U1.5", 10.0, 1e6, 10)
        with self.assertRaisesRegex(DeckError, "ground"):
            loop_gain(self.sim, proj, "U1.4", 10.0, 1e6, 10)
        with self.assertRaisesRegex(DeckError, "supply"):
            loop_gain(self.sim, proj, "U1.1", 10.0, 1e6, 10)

    def test_loop_notes_for_multiple_crossings_negative_gm_and_unmodeled_pin(self) -> None:
        proj = _amp_project()
        # Mock a loop whose AC ratio produces two 0 dB crossings and negative GM without encircling -1.
        freqs = [1e-3 * 10.0 ** (k / 20.0) for k in range(221)]
        turns = lambda s: 1e8 * (1 + s / 100) ** 2 / ((1 + s) ** 3 * (1 + s / 1e7))
        ac_couple = lambda s: 100 * (s / 10) / (1 + s / 10) / ((1 + s / 1e3) * (1 + s / 1e5))

        def run_with_ratio(fn):
            class FakePlot:
                def __init__(self, vals):
                    self._vals = vals
                def read(self, name):
                    return self._vals[name]
            class FakeRun:
                def __init__(self, plots):
                    self.plots = plots
                def close(self):
                    pass
            class FakeDeck:
                loop_node = "x_loop"
                warnings = []
            # With v1=-1, i1=0, v2=0, i2=t/(1+t): tian_ratio returns t.
            # Solve denom = 2*(i1*v2 - v1*i2) + v1 + i2 = -1 + 3*i2; inner = 1 - 1/denom; T = -1/inner
            # Simpler: mock tian_ratio directly to return fn(1j * f).
            p = FakePlot({"frequency": freqs, "x_loop": [0j] * len(freqs), "v__loop#branch": [0j] * len(freqs)})
            with mock.patch("kispice.sim.loop.small_signal", return_value=(FakeDeck(), FakeRun([p, p]))), \
                 mock.patch("kispice.sim.loop.tian_ratio", side_effect=[fn(1j * f) for f in freqs]):
                return loop_gain(self.sim, proj, "U1.3", 10.0, 1e8, 20)

        res_multi = run_with_ratio(ac_couple)
        self.assertGreater(len(res_multi.unity_crossings), 1)
        self.assertTrue(any("2 crossings of 0 dB" in n for n in res_multi.notes), res_multi.notes)

        res_gm = run_with_ratio(turns)
        self.assertLess(res_gm.gain_margin, 0.0)
        self.assertTrue(any("gain margin is negative" in n.lower() for n in res_gm.notes), res_gm.notes)

        # Unmodeled pin whose write() does not touch that pin explains why the probe could not be inserted.
        orig_write = proj.models["U1"].write
        proj.models["U1"].write = lambda w, m: None
        try:
            with self.assertRaisesRegex(DeckError, "does not use this pin"):
                loop_gain(self.sim, proj, "U1.3", 10.0, 1e6, 10)
        finally:
            proj.models["U1"].write = orig_write

    def test_cli_parser(self) -> None:
        args = parser().parse_args(["loop", "proj", "U1.3", "--band", "10", "10M", "--points", "50", "--csv", "l.csv", "--json"])
        self.assertEqual((args.work.__module__, args.pin, args.band, args.points, args.csv, args.json),
                         ("kispice.features.loop", "U1.3", ["10", "10M"], 50, "l.csv", True))


if __name__ == "__main__":
    unittest.main()
