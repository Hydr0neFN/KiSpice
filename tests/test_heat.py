"""The heat of a project: the loop of power and temperature, and the answer for each part."""
import contextlib
import copy
import io
import json
import math
import random
import shutil
import struct
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice import bench as benchmod
from kispice import thermal
from kispice.__main__ import main
from kispice.features import heat as heat_feature, heat_compare as compare_feature, heat_reach as reach_feature
from kispice.features.heat import Heat, network
from kispice.ngspice.engine import Cancelled, EngineError, Worker
from kispice.project import Project
from kispice.sim.analysis import Simulator, operating_point
from kispice.session import Session
from kispice.sim.heat import HeatStudy, _mean, _short, iterate
from kispice.expr import ExprError, Wave
from kispice.parts.model import Param
from kispice.thermal.picture import png

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()
TA = 25.0


def board(matrix):
    return lambda watts: [TA + sum(a * p for a, p in zip(row, watts)) for row in matrix]


def solve(power, matrix, ceiling=250.0):
    return iterate(power, board(matrix), len(matrix), ceiling)


def lowest(power, k, top=250.0):
    """Return the lowest temperature at which one part and its board agree, found by a scan, or None."""
    f = lambda t: TA + k * power([t])[0] - t
    steps = 20000
    for i in range(steps):
        a, b = (TA + (top - TA) * j / steps for j in (i, i + 1))
        if f(a) >= 0 > f(b):
            return (a + b) / 2
    return None


class Iterate(unittest.TestCase):
    def test_a_resistor_at_a_fixed_current(self):
        power = lambda t: [0.9 * (1 + 0.005 * (t[0] - TA))]
        for k in (50, 100, 150, 180):  # the gain is 0.0045 k
            end = solve(power, [[k]], 5000)
            self.assertEqual(end.state, "settled", k)
            self.assertAlmostEqual(end.rise[0], TA + 0.9 * k / (1 - 0.0045 * k), delta=1.0, msg=k)
            self.assertAlmostEqual(end.gain, 0.0045 * k, delta=0.01)
        self.assertEqual(solve(power, [[230]]).state, "runaway")
        self.assertEqual(solve(power, [[215]]).state, "too hot")  # the end is near 6000 degC, so the loop stops at the ceiling

    def test_a_falling_power_does_not_swing(self):
        power = lambda t: [2 * math.exp(-0.12 * (t[0] - TA))]
        for k in (5, 40, 200, 1000):
            end = solve(power, [[k]])
            self.assertEqual(end.state, "settled", k)
            self.assertLess(end.gain, 0)
            self.assertAlmostEqual(end.rise[0], lowest(power, k), delta=1.0, msg=k)

    def test_two_parts_that_heat_each_other(self):
        power = lambda t: [0.2 * (1 + 0.004 * (x - TA)) for x in t]
        for other in (0, 60, 200):
            a = 0.2 * (250 + other)
            end = solve(power, [[250, other], [other, 250]])
            for t in end.rise:
                self.assertAlmostEqual(t, TA + a / (1 - 0.004 * a), delta=1.0)

    def test_random_laws_end_at_the_lowest_solution(self):
        rng = random.Random(20261225)
        wrong = []
        for _ in range(300):
            p0, slope, k = rng.uniform(0.02, 1), rng.uniform(-0.05, 0.05), rng.uniform(10, 300)
            power = lambda t: [p0 * math.exp(slope * (min(t[0], 400) - TA))]
            truth, end = lowest(power, k), solve(power, [[k]])
            if (truth is None) != (end.state != "settled") or truth is not None and abs(truth - end.rise[0]) > 2:
                near = truth is not None and k * power([truth])[0] * slope > 0.9 or truth is None and lowest(lambda t: [0.95 * power(t)[0]], k) is not None
                if not near:
                    wrong.append((p0, slope, k, truth, end))
        self.assertEqual(wrong, [])

    def test_a_circuit_that_stops_is_not_an_answer(self):
        def power(t):
            raise EngineError("no convergence")
        end = solve(power, [[10]])
        self.assertEqual((end.state, end.trouble), ("not settled", "no convergence"))


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Transistor(unittest.TestCase):
    """A BJT with a fixed base voltage in ngspice."""

    @classmethod
    def setUpClass(cls):
        cls.worker = Worker(KICAD)

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()

    def power(self, volts, emitter=1e-3, collector=1e-3):
        def f(t):
            lines = ["* t", ".options temp=25 tnom=25", "VC s 0 12", "VM s x 0", "RC x c %g" % collector, "VB b 0 %g" % volts, "Q1 c b e qn temp=%.9g" % t[0], "RE e 0 %g" % emitter,
                     ".model qn NPN(IS=1e-14 BF=200 EG=1.11 XTI=3 VAF=100)", ".end"]
            with self.worker.run(lines, ["op"], timeout=20) as run:
                self.assertTrue(run.ok, run.messages())
                c, e, i = (run.plots[0].read(n)[0] for n in ("c", "e", "vm#branch"))
            return [(c - e) * i]
        return f

    def test_runaway_and_what_stops_it(self):
        self.assertEqual(solve(self.power(0.70), [[250]]).state, "runaway")
        for power in (self.power(0.60), self.power(1.70, emitter=100), self.power(0.70, collector=1000)):
            end = solve(power, [[250]])
            self.assertEqual(end.state, "settled")
            self.assertAlmostEqual(end.rise[0], TA + 250 * power(end.rise)[0], delta=1.0)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Study(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sim = Simulator()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def project(self, heat, analysis=None, bare=False):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(folder), True)
        ngrun.copy_project(EXAMPLE, folder / "b")
        if bare:
            for f in (folder / "b").glob("*.kicad_pcb"):
                f.unlink()
        p = Project(folder / "b")
        p.set_bench(dict(p.bench, heat=heat, analysis=analysis or {"type": "op"}), save=False)
        return p

    def run_study(self, *args, **more):
        p = self.project(*args, **more)
        return p, HeatStudy(self.sim, p).run()

    def test_typed_power_on_the_board(self):
        _, r = self.run_study({"cell": 1.0, "ambient": 40, "parts": {"U1": {"power": 1, "jb": 10}, "U2": {"power": 0.1}}})
        u1 = r.parts["U1"]
        self.assertEqual((r.state, r.ambient, u1.source, u1.how, u1.typical), ("settled", 40.0, "typed", "junction", False))
        self.assertAlmostEqual(u1.high, u1.board + 10, places=6)
        self.assertGreater(u1.board, 55)
        self.assertLess(abs(r.field.balance), 1e-3)
        cooler = [p.board for ref, p in r.parts.items() if ref != "U1" and p.board is not None]
        self.assertTrue(cooler and all(40 < t < u1.board for t in cooler))
        self.assertEqual(r.parts["TP1"].state, "none")

    def test_more_air_is_cooler_and_the_limit_counts(self):
        part = {"U1": {"power": 1, "jb": 10}}
        still = self.run_study({"cell": 1.0, "parts": part})[1].parts["U1"].high
        self.assertLess(self.run_study({"cell": 1.0, "h": 50, "parts": part})[1].parts["U1"].high, still - 5)
        part["U1"]["limit"] = still - 1
        r = self.run_study({"cell": 1.0, "parts": part})[1]
        self.assertEqual((r.state, r.parts["U1"].state, r.parts["U1"].limit_typical), ("too hot", "too hot", False))

    def test_a_project_without_a_board_uses_only_rthja(self):
        _, r = self.run_study({"parts": {"U1": {"power": 0.5, "ja": 60}}}, bare=True)
        self.assertIsNone(r.field)
        self.assertAlmostEqual(r.parts["U1"].high, r.ambient + 30, places=6)
        self.assertTrue(any("no board file" in n for n in r.notes))

    def test_the_loop_agrees_with_the_circuit(self):
        p, r = self.run_study({"parts": {"R1": {"ja": 4000, "tc": 0.004}}}, bare=True)
        self.assertEqual(r.state, "settled")
        self.assertGreater(r.runs, 2)
        part = r.parts["R1"]
        self.assertGreater(part.high, r.ambient + 10)
        again = operating_point(self.sim, p, heat=({"R1": part.high}, {"R1": 0.004})).powers["R1"]
        self.assertAlmostEqual(part.high, r.ambient + 4000 * again, delta=1.0)
        cold = operating_point(self.sim, p).powers["R1"]
        self.assertGreater(abs(cold - again), 0.02 * cold)

    def test_a_thermal_network_gives_the_peak_of_the_junction(self):
        what = {"type": "tran", "stop": 20e-3}
        for tau, swing in ((1e-7, True), (1e4, False)):
            _, r = self.run_study({"parts": {"R1": {"pairs": [[500, tau]]}, "C1": {"pairs": [[1000, tau]]}}, "cell": 1.0}, what)
            for ref, k in (("R1", 500), ("C1", 1000)):
                p = r.parts[ref]
                self.assertEqual(len(p.curve[0]), len(p.curve[1]))
                self.assertAlmostEqual(p.high, p.board + k * p.power, places=6)
                want = k * (p.peak - p.power) if swing else 0.0
                self.assertAlmostEqual(p.top - p.high, want, delta=0.05 * abs(want) + 1e-2, msg="%s %g" % (ref, tau))

    def swap(self, p, ref, footprint):
        """Change the package in the design only: the pads on the board stay."""
        p.design.components[ref].footprint = footprint
        return HeatStudy(self.sim, p)

    def with_law(self, heat, laws, analysis=None):
        """Run a study in which laws give the power of some parts for a temperature."""
        study = HeatStudy(self.sim, self.project(heat, analysis))
        plain = study._circuit
        def circuit(t):
            out = plain(t)
            study.acts.update({ref: "" for ref in laws})
            return {**out, **{ref: law(t.get(ref, study.ambient)) for ref, law in laws.items()}}
        study._circuit = circuit
        return study.run()

    def test_only_the_board_under_a_hot_part_is_not_an_ok(self):
        _, r = self.run_study({"cell": 1.0, "parts": {"Q1": {"power": 0.5}}})
        q1 = r.parts["Q1"]
        self.assertEqual((q1.how, q1.state, q1.margin, r.blind), ("board", "no data", None, ["Q1"]))
        _, r = self.run_study({"cell": 1.0, "parts": {"Q1": {"power": 0.002}}})
        self.assertEqual((r.parts["Q1"].state, r.blind), ("ok", []))

    def test_a_power_without_a_thermal_resistance_is_not_an_ok(self):
        r = self.run_study({"parts": {"D1": {"power": 20}}}, bare=True)[1]
        self.assertEqual((r.parts["D1"].state, r.parts["D1"].high), ("no data", None))
        self.assertIn("D1", r.blind)
        self.assertNotIn("D1", self.run_study({"parts": {"D1": {"power": 0.002}}}, bare=True)[1].blind)

    def test_a_tab_on_the_board_heats_the_board(self):
        p = self.project({"cell": 1.0, "ambient": 25, "parts": {"U1": {"jb": 5, "power": 1}}})
        r = self.swap(p, "U1", "Package_TO_SOT_THT:TO-220-3_Horizontal_TabDown").run()
        self.assertGreater(r.parts["U2"].board, 35)
        self.assertIn("RthJB", r.parts["U1"].basis)

    def test_a_tab_without_copper_is_not_cooler_than_in_the_air(self):
        for own in ({}, {"jc": 1}, {"pairs": [[1, 0.01]]}):
            p = self.project({"cell": 1.0, "ambient": 25, "parts": {"U1": dict(own, power=1.8)}})
            r = self.swap(p, "U1", "Package_TO_SOT_THT:TO-220-3_Horizontal_TabDown").run()
            u1 = r.parts["U1"]
            self.assertEqual(r.state, "too hot", own)
            self.assertGreater(u1.high, 140, own)
            self.assertGreater(r.parts["U2"].board, 35, own)
            self.assertEqual(any("RthJC does not count" in n for n in u1.notes), "jc" in own)

    def test_the_heat_of_the_other_parts_adds_to_rthja(self):
        def q1(u1, q1):
            return self.run_study({"cell": 1.0, "ambient": 25, "parts": {"U1": {"power": u1, "limit": 300}, "Q1": {"power": q1, "ja": 200, "limit": 130}}})[1].parts["Q1"]
        off, alone, cold, both = q1(0, 0), q1(0, 0.4), q1(3, 0), q1(3, 0.4)
        self.assertLess(off.board, 26)  # the small parts of the circuit warm the board a little
        self.assertTrue(105 < alone.high <= 105 + off.board - 25, alone.high)  # a warm board loses heat better, so they add less than alone
        self.assertAlmostEqual(both.high - alone.high, cold.board - off.board, delta=4)
        self.assertEqual((alone.state, both.state), ("ok", "too hot"))
        self.assertTrue(any("other parts" in n for n in both.notes))

    def test_a_network_to_the_case_does_not_replace_rthjb(self):
        plain, typed = (self.run_study({"cell": 1.0, "parts": {"U2": dict(more, power=0.5)}})[1].parts["U2"] for more in ({}, {"pairs": [[15, 0.001]]}))
        self.assertAlmostEqual(plain.high, typed.high, places=6)
        self.assertTrue(any("pulses only" in n for n in typed.notes))

    def test_a_typed_rthja_is_not_cooler_than_the_board(self):
        r = self.run_study({"cell": 1.0, "ambient": 25, "parts": {"U1": {"power": 3}, "Q1": {"power": 0.002, "ja": 100, "limit": 50}}})[1]
        q1 = r.parts["Q1"]
        self.assertGreaterEqual(q1.high, q1.board)
        self.assertLess(q1.high, q1.board + 0.5)
        self.assertEqual(q1.state, "too hot")

    def test_rthja_board_floor_note_endpoints_and_no_note_when_standing_or_tie(self):
        # Single typed RthJA cooler than its own board rise: floor sets both ends.
        r_both = self.run_study({"cell": 1.0, "ambient": 25, "parts": {"Q1": {"power": 1.0, "ja": 10, "limit": 200}}})[1]
        q_both = r_both.parts["Q1"]
        self.assertAlmostEqual(q_both.high, q_both.board, places=6)
        expected_both = "Board under this part is %.1f °C; it sets both ends of the reported range instead of the RthJA estimate." % q_both.board
        self.assertIn(expected_both, q_both.notes)

        # Floor between lower and upper endpoints of a lying TO-220 (typical RthJA 50..65 K/W).
        p = self.project({"cell": 1.0, "ambient": 25, "parts": {"U1": {"power": 2}, "Q1": {"power": 0.4, "limit": 200}}})
        r = self.swap(p, "Q1", "Package_TO_SOT_THT:TO-220-3_Horizontal_TabDown").run()
        q1 = r.parts["Q1"]
        clamp_notes = [n for n in q1.notes if "sets" in n and "reported range" in n]
        self.assertGreater(q1.high, q1.low)
        if q1.board > q1.low:
            self.assertEqual(len(clamp_notes), 1)
            self.assertIn("sets the lower end", clamp_notes[0])
        # Standing package never gets a board floor clamp note.
        p_stand = self.project({"cell": 1.0, "ambient": 25, "parts": {"U1": {"power": 3}, "Q1": {"power": 0.002, "ja": 100, "limit": 200}}})
        r_stand = self.swap(p_stand, "Q1", "Package_TO_SOT_THT:TO-220-3_Vertical").run()
        self.assertFalse(any("sets" in n and "reported range" in n for n in r_stand.parts["Q1"].notes))
        # Bare project (no board) gives air estimate only with no clamp note.
        _, r_bare = self.run_study({"ambient": 25, "parts": {"Q1": {"power": 0.5, "ja": 50}}}, bare=True)
        self.assertFalse(any("sets" in n and "reported range" in n for n in r_bare.parts["Q1"].notes))

    def test_rthja_must_be_above_zero(self):
        # thermal P2: literal zero, expression zero, negative and text are refused; small positive and blank work.
        for bad in (0, 0.0, "{2-2}", -5):
            with self.assertRaises(ValueError, msg=repr(bad)) as cm:
                self.run_study({"cell": 1.0, "parts": {"Q1": {"power": 0.5, "ja": bad}}}, bare=True)
            self.assertEqual(str(cm.exception), "Q1: RthJA must be above 0. Leave blank for auto.")
        with self.assertRaises(ExprError):
            self.run_study({"cell": 1.0, "parts": {"Q1": {"power": 0.5, "ja": "abc"}}}, bare=True)
        _, ok_small = self.run_study({"cell": 1.0, "ambient": 25, "parts": {"Q1": {"power": 0.5, "ja": 0.01}}}, bare=True)
        self.assertAlmostEqual(ok_small.parts["Q1"].high, 25.005, places=6)
        _, ok_blank = self.run_study({"cell": 1.0, "ambient": 25, "parts": {"Q1": {"power": 0.5, "ja": ""}}}, bare=True)
        self.assertIsNotNone(ok_blank.parts["Q1"].high)
        # power: 0 still works.
        _, ok_pwr = self.run_study({"cell": 1.0, "ambient": 25, "parts": {"Q1": {"power": 0, "ja": 50}}}, bare=True)
        self.assertAlmostEqual(ok_pwr.parts["Q1"].high, 25.0, places=6)

    def test_heat_cli_text_prints_part_notes_once(self):
        # thermal N1: text output shows per-part notes once after the parts table; JSON stays unchanged.
        from kispice.features.heat import _heat_table
        p = self.project({"cell": 1.0, "ambient": 25, "parts": {"U1": {"power": 1}}})
        answer = self.swap(p, "U1", "Package_TO_SOT_THT:TO-220-3_Horizontal_TabDown").run().answer()
        # Inject a duplicate to prove deduplication per part.
        u1 = next(x for x in answer["parts"] if x["ref"] == "U1")
        msg = next(n for n in u1["notes"] if "The tab lies on the board" in n)
        u1["notes"].append(msg)
        out_txt = io.StringIO()
        with contextlib.redirect_stdout(out_txt):
            _heat_table(answer)
        text = out_txt.getvalue()
        self.assertIn("note: U1: " + msg, text)
        self.assertEqual(text.count("note: U1: " + msg), 1)
        self.assertFalse(any("U1:" in n for n in answer["notes"]))

    def test_a_part_that_stands_in_the_air_does_not_heat_the_board(self):
        for own in ({}, {"jc": 1}, {"ja": 62}, {"pairs": [[1, 0.01]]}):
            p = self.project({"cell": 1.0, "ambient": 25, "parts": {"U1": dict(own, power=1)}})
            r = self.swap(p, "U1", "Package_TO_SOT_THT:TO-220-3_Vertical").run()
            self.assertGreater(r.parts["U1"].high, 80, own)
            self.assertLess(r.parts["U2"].board, 30, own)
            self.assertEqual(any("stands in the air" in n for n in r.parts["U1"].notes), bool(own) and "ja" not in own)

    def test_rthjc_does_not_count_for_a_package_without_a_pad(self):
        plain, typed = (self.run_study({"cell": 1.0, "parts": {"U2": dict(more, power=0.5)}})[1].parts["U2"] for more in ({}, {"jc": 15}))
        self.assertAlmostEqual(plain.high, typed.high, places=6)
        self.assertTrue(any("RthJC does not count" in n for n in typed.notes))

    def study_of_waves(self, waves, periods=10):
        """Return a study at 100 Hz whose transient gives these waves. All other parts take nothing."""
        study = HeatStudy(self.sim, self.project({"traces": False}, {"type": "tran", "stop": periods / 100}, bare=True))
        time = [periods / 100 * k / 1000 for k in range(1001)]
        run = SimpleNamespace(ok=True, deck=SimpleNamespace(acts={}), axis=lambda: ("time", time), run=SimpleNamespace(close=lambda: None),
                              trace=lambda name: Wave(time, [waves.get(name, lambda t: 0.0)(t) for t in time]))
        study.sim = SimpleNamespace(run=lambda *args, **more: run)
        return study

    def test_stored_energy_is_not_heat(self):
        study = self.study_of_waves({"P(C1)": lambda t: 5.0, "I(C1)": lambda t: 2.0, "P(C2)": lambda t: 5.0})
        study.models = {**study.models, "C1": copy.deepcopy(study.models["C1"])}
        study.models["C1"].params["ESR"] = Param(0.01, "ohm", 0.0, 1.0, False, "")
        study.slopes = {"C1": 0.0039}  # a typed tc changes only resistors
        r = study.run()
        self.assertAlmostEqual(r.parts["C1"].power, 0.04, places=9)
        self.assertAlmostEqual(r.parts["C1"].peak, 0.04, places=9)
        self.assertEqual(r.parts["C2"].power, 0.0)
        self.assertEqual(r.doubts, [])

    def test_a_power_that_still_changes_gets_a_note(self):
        r = self.study_of_waves({"P(Q1)": lambda t: 10 * t, "P(R1)": lambda t: 0.5}).run()
        self.assertEqual([n for n in r.notes if "did not settle" in n], ["The circuit did not settle in this run: the power of Q1 still changed from 600 mW to 900 mW. Make the run longer."])
        self.assertEqual(r.doubts, ["the circuit did not settle in the run"])
        for waves in ({"P(Q1)": lambda t: 1 + 0.5 * t, "P(R1)": lambda t: 0.5},  # it changes by 3 %
                      {"P(Q1)": lambda t: 0.05 * t, "P(R1)": lambda t: 0.5},  # it has less than 10 % of the power
                      {"P(Q1)": lambda t: 0.01 * t}):  # it is small
            self.assertEqual(self.study_of_waves(waves).run().doubts, [])
        # A part that gives energy back does not hide the change of the others.
        r = self.study_of_waves({"P(Q1)": lambda t: 10 * t, "P(R1)": lambda t: -20.0}).run()
        self.assertEqual(r.doubts, ["the circuit did not settle in the run"])

    def test_a_run_that_is_too_short_to_compare_gets_a_note(self):
        for periods, short in ((2, True), (3, True), (4, False), (10, False)):  # the mean takes the last half: 4 periods give 2 to compare
            r = self.study_of_waves({"P(Q1)": lambda t: 1.0}, periods=periods).run()
            self.assertEqual(r.doubts, ["the run is too short to check that the circuit settled"] if short else [], periods)
            self.assertEqual(any("less than 4 periods" in n for n in r.notes), short, periods)

    def test_a_generator_without_a_period_does_not_count(self):
        for shape in ("dc", "pwl", "csv"):
            study = self.study_of_waves({"P(Q1)": lambda t: 10 * t})
            wave = next(s for s in study.bench["sources"] if s["type"] == "generator")
            study.bench["sources"].append(dict(wave, id="SIG9", shape=shape, frequency=1e3))
            r = study.run()
            self.assertEqual((r.window, r.doubts), ("mean of the last 5 periods", ["the circuit did not settle in the run"]), shape)

    def test_the_mean_of_a_part_of_a_wave(self):
        wave = Wave([0.0, 1.0, 3.0], [0.0, 2.0, -2.0])
        self.assertAlmostEqual(_mean(wave, 0.0), 1 / 3)
        self.assertAlmostEqual(_mean(wave, 0.5, 2.0), 1.75 / 1.5)
        self.assertAlmostEqual(_mean(wave, 0.0, square=True), (4 / 3 + 8 / 3) / 3)
        self.assertAlmostEqual(_mean(wave, 1.0, 2.0, square=True), 4 / 3)

    def test_a_transient_that_runs_away_is_not_settled(self):
        heat = {"cell": 1.0, "ambient": 25, "parts": {"U1": {"jc": 34}}}
        r = self.with_law(heat, {"U1": lambda t: 0.2 * 2 ** ((t - 25) / 10)}, {"type": "tran", "stop": 1e-3})
        self.assertIn(r.state, ("runaway", "not settled", "too hot"))
        r = self.with_law(heat, {"U1": lambda t: 0.2 * 1.002 ** (t - 25)}, {"type": "tran", "stop": 1e-3})
        self.assertEqual(r.state, "settled")

    def test_a_runaway_names_the_part_that_runs_away(self):
        r = self.with_law({"cell": 1.0, "ambient": 25}, {"U1": lambda t: 0.5 * 2 ** ((t - 25) / 8), "R1": lambda t: 0.02})
        self.assertEqual((r.state, r.parts["U1"].state, r.answer()["parts"][0]["ref"]), ("runaway", "runaway", "U1"))
        self.assertNotEqual(r.parts["R1"].state, "runaway")

    def test_a_part_that_leaks_only_when_it_is_hot(self):
        r = self.with_law({"cell": 1.0, "ambient": 25, "parts": {"U1": {"power": 3}}}, {"Q1": lambda t: 0.9e-3 * 2 ** ((t - 25) / 10)})
        self.assertGreater(r.parts["Q1"].power, 5e-3)

    def test_an_ic_that_the_simulation_leaves_out_has_an_unknown_power(self):
        p = self.project({"cell": 1.0})
        study = HeatStudy(self.sim, p)
        plain, model = study._circuit, study.models["U1"]
        study.models = {**study.models, "U1": study.models["H1"]}
        study._circuit = lambda t: {k: v for k, v in plain(t).items() if k != "U1"}
        r = study.run()
        self.assertEqual((r.parts["U1"].source, r.parts["H1"].source, model.kind != "excluded"), ("unknown", "none", True))

    def test_too_many_cells_are_refused(self):
        with self.assertRaisesRegex(ValueError, "too many cells"):
            self.run_study({"cell": 0.1})

    def test_a_power_that_nobody_knows_stays_unknown(self):
        p = self.project({"cell": 1.0})
        study = HeatStudy(self.sim, p)
        plain = study._circuit
        study._circuit = lambda t: {**plain(t), "R1": None}
        r = study.run()
        self.assertIn("R1", r.unknown)
        self.assertEqual((r.parts["R1"].power, r.parts["R1"].source, r.parts["R1"].state), (None, "unknown", "no data"))

    def test_numbers_that_make_no_sense(self):
        for heat, word in (({"h": 0}, "h must"), ({"h": -5}, "h must"), ({"thickness": 0}, "thickness must"), ({"copper": "1e6"}, "copper must"), ({"parts": {"U1": {"power": -1}}}, "U1: power must")):
            with self.subTest(heat), self.assertRaisesRegex(ValueError, word):
                HeatStudy(self.sim, self.project(heat))

    def test_heat_expression_errors_name_the_scope_and_key(self):
        p = self.project({}, bare=True)
        for heat, scope in (({"parts": {"R1": {"ja": "abc"}}}, "R1: ja"), ({"ambient": "abc"}, "heat: ambient")):
            with self.subTest(scope=scope):
                p.set_bench(dict(p.bench, heat=heat), save=False)
                with self.assertRaisesRegex(ExprError, "^%s: the name 'abc' is not known$" % scope):
                    HeatStudy(self.sim, p)
        notes = None
        for ja in (60, "{2*rth}"):
            p.set_bench(dict(p.bench, heat={"parts": {"R1": {"power": 0.5, "ja": ja}}}, vars=[{"name": "rth", "value": 30}]), save=False)
            result = HeatStudy(self.sim, p).run()
            self.assertAlmostEqual(result.parts["R1"].high, result.ambient + 30, places=6)
            if notes is None:
                notes = result.notes
            self.assertEqual(result.notes, notes)

    def test_a_large_typed_power_is_not_a_runaway(self):
        _, r = self.run_study({"cell": 1.0, "parts": {"U1": {"power": 50}}})
        self.assertEqual((r.state, r.parts["U1"].state), ("too hot", "too hot"))

    def test_thick_copper_is_cooler(self):
        thin, thick = (self.run_study({"cell": 1.0, "copper": um, "parts": {"U1": {"power": 1}}})[1].parts["U1"].board for um in (35, 105))
        self.assertAlmostEqual(thin, self.run_study({"cell": 1.0, "parts": {"U1": {"power": 1}}})[1].parts["U1"].board, places=3)  # 35 um is the assumed value
        self.assertLess(thick, thin - 2)

    def test_cancel(self):
        stop = threading.Event()
        study = HeatStudy(self.sim, self.project({"cell": 0.5}), lambda text, share: stop.set() if share > 0.2 else None, stop)
        with self.assertRaises(Cancelled):
            study.run()

    def test_cancel_between_the_parts_in_the_air(self):
        stop, asked = threading.Event(), []
        study = HeatStudy(self.sim, self.project({"cell": 1.0, "parts": {r: {"power": 0.4, "ja": 200} for r in ("U1", "Q1")}}), None, stop)

        def respond(solver, sources, **more):
            asked.append(1)
            stop.set()
            return found(solver, sources, **more)
        found = thermal.respond
        with mock.patch.object(thermal, "respond", respond), self.assertRaises(Cancelled):
            study.run()
        self.assertEqual(len(asked), 1)


    def test_the_session_keeps_the_answer_until_something_changes(self):
        s = Session(self.project({"cell": 1.0, "parts": {"U1": {"power": 1}}}), self.sim, watch=False)
        self.assertEqual(s.part(Heat).answer(), {"ready": False})
        circuit, job = s.circuit, s.part(Heat).start()
        self.assertTrue(job.finished.wait(60))
        self.assertEqual((job.status, job.result["state"]), ("done", "settled"), job.text)
        found = s.part(Heat).answer()
        self.assertEqual((found["ready"], found["stale"], found["parts"][0]["ref"]), (True, False, "U1"))
        self.assertEqual({len(face["values"]) for face in found["map"]["layers"]}, {found["map"]["nx"] * found["map"]["ny"]})
        s.set_bench(dict(s.project.bench, heat={"cell": 1.0, "ambient": 50}))
        self.assertEqual((s.part(Heat).answer()["stale"], s.circuit), (True, circuit))  # the circuit results stay valid
        with self.assertRaisesRegex(benchmod.BenchError, "nope"):
            s.set_bench(dict(s.project.bench, heat={"h": "nope"}))
        s.set_bench(dict(s.project.bench, heat={"h": 0}))
        job = s.part(Heat).start()
        self.assertTrue(job.finished.wait(60))
        self.assertEqual(job.status, "failed")
        self.assertIn("h must be between", job.text)

    def ambient_of_a_study(self, module, kind, name):
        """Start a study whose function name changes the ambient of the bench from 25 to 80. Return the ambient that the study has after it, and whether its answer is stale."""
        s = Session(self.project({"ambient": 25}), self.sim, watch=False)
        seen = []

        def study(sim, *args, **more):
            s.set_bench(dict(s.project.bench, heat={"ambient": 80}))
            seen.append(args[1 if name == "compare" else 0].bench["heat"]["ambient"])  # the board of now is the second one of a comparison
            answer = {k: None for k in ("what", "start", "value", "first_bad", "unknown", "blind", "runs", "label_a", "label_b", "state_a", "state_b", "hottest_a", "hottest_b", "copper_loss_a", "copper_loss_b")}
            answer.update(state="settled", notes=[])
            return answer if name == "reach" else SimpleNamespace(answer=lambda: answer)
        with mock.patch.object(module, name, study):
            job = s.part(kind).start(**({"other": s.project.root} if name == "compare" else {}))
            self.assertTrue(job.finished.wait(60))
        self.assertEqual(job.status, "done", job.text)
        return seen, s.part(kind).answer()["stale"]

    def test_a_change_during_a_study_does_not_reach_it(self):
        for module, kind, name in ((heat_feature, Heat, "work_out"), (reach_feature, reach_feature.HeatReach, "reach"), (compare_feature, compare_feature.HeatCompare, "compare")):
            with self.subTest(name):
                self.assertEqual(self.ambient_of_a_study(module, kind, name), ([25], True))

    def test_a_network_from_text_or_from_a_plecs_file(self):
        self.assertEqual(network("0.5 1m; 2 100m"), [[0.5, 0.001], [2.0, 0.1]])
        self.assertEqual(network('<x><ThermalModel><Branch type="Foster"><RTauElement R="0.5" Tau="0.01"/></Branch></ThermalModel></x>'), [[0.5, 0.01]])
        with self.assertRaises(ValueError):
            network("0.5")

    def test_the_command(self):
        p = self.project({})
        def run(*args):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["heat", str(p.folder), "--cell", "1"] + list(args))
            return code, out.getvalue(), err.getvalue()
        picture = p.folder / "heat.png"
        code, text, _ = run("--power", "U1=1", "--png", str(picture))
        self.assertEqual(code, 0)
        self.assertIn("typical RthJB", text)
        self.assertEqual(picture.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        code, text, _ = run("--power", "U1=20", "--json")
        self.assertEqual((code, json.loads(text)["state"]), (1, "too hot"))
        code, _, err = run("--power", "U77=1")
        self.assertEqual(code, 2)
        self.assertIn("U77", err)
        # H12: invalid --power value gives a clear message.
        for text, reason in (("abc", "U1='abc' is not a number"), ("{abc}", "'{abc}' is not a valid power in W")):
            code, _, err = run("--power", "U1=" + text)
            self.assertEqual(code, 2)
            self.assertIn(reason, err)
        # H3: --ac and --dc are not offered by heat.
        with self.assertRaises(SystemExit) as cm:
            run("--ac", "10", "1k")
        self.assertEqual(cm.exception.code, 2)
        with self.assertRaises(SystemExit) as cm:
            run("--dc", "PSU1", "0", "5", "1")
        self.assertEqual(cm.exception.code, 2)
        # H3: a saved AC analysis is refused instead of silently running operating point.
        p_ac = self.project({}, analysis={"type": "ac", "start": 10, "stop": "1k"})
        with self.assertRaises(ValueError) as ctx:
            HeatStudy(self.sim, p_ac)
        self.assertIn("operating point or a transient", str(ctx.exception))
        # H11: CLI skips shares unless --shares or --html is passed.
        code, text, _ = run("--power", "U1=1", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(all(not part.get("shares") for part in json.loads(text)["parts"]))
        code, text, _ = run("--power", "U1=1", "--shares", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(any(part.get("shares") for part in json.loads(text)["parts"]))

    def test_chinese_resistor_ref_uses_resistor_temperature_limit(self):
        import copy

        p = self.project({"cell": 1.0})
        design, models = p.design, dict(p.models)
        comp = design.components["R1"]
        orig_ref = comp.ref
        han = copy.deepcopy(comp)
        han.ref = "R甲1"
        han_model = copy.deepcopy(models["R1"])
        han_model.ref = "R甲1"
        design.components["R甲1"] = han
        p.models["R甲1"] = han_model
        r = HeatStudy(self.sim, p).run()
        self.assertEqual(r.parts["R甲1"].limit, 155.0)
        self.assertEqual(r.parts[orig_ref].limit, 155.0)

        p2 = self.project({"cell": 1.0, "parts": {"R甲1": {"limit": 100}}})
        p2.design.components["R甲1"] = copy.deepcopy(han)
        p2.models["R甲1"] = copy.deepcopy(han_model)
        r2 = HeatStudy(self.sim, p2).run()
        self.assertEqual(r2.parts["R甲1"].limit, 100.0)


class Output(unittest.TestCase):
    def test_a_picture_has_the_colours_of_the_cells(self):
        data = png([[0.0, None, 5.0, 10.0]], 2, 2, 0.0, 10.0, zoom=1)
        self.assertEqual(struct.unpack(">II", data[16:24]), (2, 2))
        size = struct.unpack(">I", data[33:37])[0]
        rows = zlib.decompress(data[41:41 + size])
        self.assertEqual((rows[1:5], rows[5:9], rows[14:18]), (bytes((0, 0, 4, 255)), bytes(4), bytes((252, 255, 164, 255))))

    def test_a_short_curve_keeps_its_peak(self):
        y = [0.0] * 10000
        y[4321] = 9.0
        x, short = _short(([float(i) for i in range(10000)], y), 100)
        self.assertLess(len(x), 120)
        self.assertEqual((x[0], x[-1], max(short), x[short.index(9.0)]), (0.0, 9999.0, 9.0, 4321.0))


class Bench(unittest.TestCase):
    def test_unknown_heat_part_key_lists_the_allowed_keys(self):
        with self.assertRaises(benchmod.BenchError) as caught:
            benchmod.normalize({"heat": {"parts": {"R1": {"rthja": 60}}}})
        self.assertEqual(str(caught.exception), "heat: R1: unknown key 'rthja'. Allowed heat part keys: power, ja, jb, jc, limit, tc, sink, rcs, jct, pairs.")

    def test_the_settings_of_the_heat(self):
        good = {"ambient": "40", "position": "flat", "cell": "auto", "h": None, "parts": {"Q1": {"jb": "rth*2", "pairs": [[1, 0.01]]}}}
        self.assertEqual(benchmod.normalize({"heat": good})["heat"], good)
        self.assertEqual(benchmod.normalize({})["heat"], {})
        for bad in ({"x": 1}, {"position": "up"}, {"cell": 0}, {"cell": "big"}, {"ambient": []}, {"h": True}, {"parts": []}, {"parts": {"Q1": 1}}, {"parts": {"Q1": {"rth": 1}}},
                    {"parts": {"Q1": {"pairs": [[1]]}}}, {"parts": {"Q1": {"pairs": [[1, 0]]}}}, {"parts": {"Q1": {"pairs": [[1, "a"]]}}}):
            with self.subTest(bad), self.assertRaises(benchmod.BenchError):
                benchmod.normalize({"heat": bad})
        bench = benchmod.normalize({"heat": good, "vars": [{"name": "rth", "value": 3}]})
        self.assertEqual(benchmod.check_values(bench), [])
        self.assertEqual(benchmod.unused_variables(bench), [])
        bench["vars"] = []
        self.assertEqual(len(benchmod.check_values(bench)), 1)

    def test_a_file_without_heat_stays_readable_for_older_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.kispice.json"
            benchmod.save(path, benchmod.empty())
            self.assertNotIn("heat", path.read_text(encoding="utf-8"))
            self.assertEqual(benchmod.load(path), benchmod.empty())


if __name__ == "__main__":
    unittest.main()
