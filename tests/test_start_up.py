"""When all methods for the operating point fail, ngspice simulates the start-up and takes its last state. A state that still settles is no result.

These tests skip the other methods (optran 0 0 0), so ngspice always takes the last state of the start-up.
"""
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice.parts.model import Model, Param
from kispice.project import Project
from kispice.sim import analysis
from kispice.sim.analysis import Simulator, settled

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
SHORT, LONG = "optran 0 0 0 1e-7 1e-5 0", "optran 0 0 0 2e-6 2e-2 0"
AC = {"type": "ac", "start": 10, "stop": "100k", "source": "SIG1"}

KICAD = ngrun.installed()


class Settled(unittest.TestCase):
    def state(self, kind, value, volts, amps):
        params = {kind: Param(value, "", 0.0, 1.0, True, ""), "DCR": Param(1e-3, "", 0.0, 1.0, False, "")}
        part = Model("X1", kind, "ideal", params=params, two_pin=True, write=lambda w, m: None)
        return settled(SimpleNamespace(models={"X1": part}, deck=SimpleNamespace(nodes={}), _voltage=lambda ref: volts, _current=lambda ref: amps), SHORT)

    def test_a_capacitor_that_charges(self):
        self.assertFalse(self.state("C", 1e-5, 0.02, 0.02))
        self.assertFalse(self.state("C", 1e-6, 5e-5, 5e-6))  # 5 V through 1 Mohm: a small current, but only 1 s later the voltage is right
        self.assertTrue(self.state("C", 1e-5, 5.0, 1e-9))

    def test_the_coil_of_a_relay(self):
        self.assertFalse(self.state("L", 0.1, 11.9, 1.2e-3))
        self.assertTrue(self.state("L", 0.1, 1.2e-4, 0.12))


class Steady(unittest.TestCase):
    """A second start-up run, ten times as long, shows what still settles."""

    def check(self, first, second, lines=("R1 a 0 1k",)):
        volts = iter([first, second])

        def run(*args, **more):
            got = next(volts)
            return SimpleNamespace(ok=True, plots=[SimpleNamespace(names=list(got), read=lambda name: [got[name]])], close=lambda: None)

        project = SimpleNamespace(design=None, deck=lambda *args, **more: SimpleNamespace(to_worker=lambda: list(lines), commands=["op"]))
        with mock.patch.multiple(analysis, settled=lambda result, start: True, Result=lambda *args: None):
            return analysis.steady(SimpleNamespace(run=run), project, {"models": {}}, "", SHORT, 1.0, None)

    def test_a_node_inside_a_model(self):
        self.assertTrue(self.check({"out": 5.0, "x1.t": 25.0}, {"out": 5.0, "x1.t": 25.1}))
        self.assertFalse(self.check({"out": 5.0, "x1.t": 2.5e-4}, {"out": 5.0, "x1.t": 2.5e-3}))  # 25 V, but only after 1 s

    def test_a_capacitor_with_an_initial_voltage(self):
        self.assertFalse(self.check({"out": 5.0}, {"out": 5.0}, ["Bc1_ich 0 c1_ich I=0"]))


@unittest.skipUnless(KICAD, "KiCad is not installed")
class StartUp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sim, cls.project = Simulator(), Project(EXAMPLE)

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def run_with(self, start, what, changes=None):
        steps = {name: (("", "", start),) + getattr(analysis, name)[1:] for name in ("LADDER", "TRAN_LADDER")}
        with mock.patch.multiple(analysis, OP_TIMEOUT=1200, **steps):  # on a busy computer, the second start-up run takes long
            result = self.sim.run(self.project, what, changes=changes, timeout=1200)
        self.addCleanup(result.run.delete)
        self.assertTrue(result.ok, result.run.messages())
        return result

    def test_a_short_start_up_is_not_enough_for_the_example(self):
        result = self.run_with(SHORT, AC)
        self.assertNotEqual(result.attempt, "")
        self.assertAlmostEqual(result.value("bw(V(/OUT))"), 159.5, delta=2)
        result = self.run_with(SHORT, {"type": "op"})
        self.assertNotEqual(result.attempt, "")
        self.assertAlmostEqual(result.value("V(/OUT)"), 2.2, delta=0.01)
        with mock.patch.object(analysis, "started_up", return_value=True):  # ngspice finds the first point of this sweep without a start-up
            self.assertNotEqual(self.run_with(SHORT, {"type": "dc", "source": "PSU1", "start": 8, "stop": 12, "step": 1}).attempt, "")

    def test_a_long_start_up_is_enough(self):
        result = self.run_with(LONG, AC)
        self.assertEqual(result.attempt, "")
        self.assertAlmostEqual(result.value("bw(V(/OUT))"), 159.5, delta=2)
        self.assertEqual(self.run_with(LONG, {"type": "op"}).attempt, "")

    def test_a_slow_filter_with_a_small_current(self):
        slow = {"R2": 1e6, "C5": 1e-6}
        right = self.run_with("optran 1 1 1 1e-7 1e-5 0", {"type": "op"}, slow)
        self.assertEqual(right.attempt, "")
        result = self.run_with(LONG, {"type": "op"}, slow)
        self.assertNotEqual(result.attempt, "")
        self.assertAlmostEqual(result.value("V(/SENSE_F)"), right.value("V(/SENSE_F)"), delta=1e-3)

    def test_a_transient_gives_a_warning(self):
        what = {"type": "tran", "stop": "5m"}
        self.assertIn("no operating point", " ".join(self.run_with(SHORT, what).deck.warnings))
        self.assertNotIn("no operating point", " ".join(self.run_with(LONG, what).deck.warnings))


if __name__ == "__main__":
    unittest.main()
