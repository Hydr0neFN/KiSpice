"""The options of a transient: no false ringing after an edge, and a resonance that keeps its frequency and its height."""
import math
import unittest
from pathlib import Path

from kispice import kicad
from kispice.analysis import TRAN_LADDER, Simulator
from kispice.deck import OPTIONS, STRAY, TRAN_OPTIONS
from kispice.engine import Worker
from kispice.expr import Wave
from kispice.project import Project

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None


@unittest.skipUnless(KICAD, "KiCad is not installed")
class TransientOptions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = Worker(KICAD)

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()

    def trace(self, preset, lines, command, node):
        options = ".options rshunt=1e12 temp=27 %s cshunt=%s %s" % (OPTIONS[preset], STRAY, TRAN_OPTIONS[preset])
        run = self.worker.run(["* test", options] + lines + [".end"], [command])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())
        return Wave(list(run.plots[0].read("time")), list(run.plots[0].read(node)), "time")

    @staticmethod
    def rising(wave, level):
        return [x1 + (level - y1) * (x2 - x1) / (y2 - y1) for x1, x2, y1, y2 in zip(wave.x, wave.x[1:], wave.y, wave.y[1:]) if y1 < level <= y2]

    def test_a_resonance_keeps_its_frequency_and_its_height(self):
        # 1 mH and 1 uF: 5032.9 Hz. The loss of 0.632 ohm gives Q = 50 and a decay time of 3.16 ms. 50 cycles.
        tank = ["L1 a b 1m IC=0", "R1 b 0 0.632", "C1 a 0 1u IC=1"]
        for preset, shift, rise in (("normal", 0.012, 0.12), ("precise", 0.002, 0.04)):
            wave = self.trace(preset, tank, "tran 10u 10m 0 20u uic", "a")
            times = self.rising(wave, 0.0)
            frequency = (len(times) - 1) / (times[-1] - times[0])
            self.assertAlmostEqual(frequency / 5032.9, 1.0, delta=shift, msg=preset)
            late = max(y for x, y in zip(wave.x, wave.y) if x > 9.7e-3)
            self.assertAlmostEqual(late / math.exp(-9.8e-3 / 3.165e-3), 1.0, delta=rise, msg=preset)

    def test_the_comparator_of_the_example_does_not_ring(self):
        sim = Simulator()
        self.addCleanup(sim.close)
        result = sim.run(Project(EXAMPLE), {"type": "tran", "stop": "50m"})
        self.assertTrue(result.ok, result.run.messages())
        self.assertAlmostEqual(result.value("freq(V(/ALARM))"), 100.0, delta=1.5)
        self.assertLess(result.value("max(V(/ALARM))"), 2.3)

    def test_gear_comes_late(self):
        self.assertEqual([("gear" in options) for _, options, _ in TRAN_LADDER], [False, False, True, True])


if __name__ == "__main__":
    unittest.main()
