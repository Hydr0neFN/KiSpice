"""The options of a transient: no false ringing after an edge, a resonance that keeps its frequency and its height, and models that stay as they are."""
import math
import re
import unittest
from pathlib import Path

from kispice import kicad
from kispice.analysis import TRAN_LADDER, Simulator
from kispice.deck import OPTIONS, TRAN_OPTIONS
from kispice.engine import Worker
from kispice.expr import Wave
from kispice.models import _kicad_model
from kispice.project import Project
from kispice.spicefile import KicadPart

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
        options = ".options temp=27 %s %s" % (OPTIONS[preset], TRAN_OPTIONS[preset])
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

    def test_the_doubtful_steps_come_late(self):
        self.assertEqual([("cshunt" in options) for _, options, _ in TRAN_LADDER], [False, False, False, True, True, True])
        self.assertEqual([("gear" in options) for _, options, _ in TRAN_LADDER], [False, False, False, False, True, True])

    def test_only_the_nets_get_a_stray_capacitor(self):
        # The options rshunt and cshunt also act inside a model. 0.1 pF there makes many LTspice models wrong.
        project = Project(EXAMPLE)
        nodes = set(project.design.nodes.values()) - {"0"}
        for kind, wanted in (("tran", nodes), ("op", set())):
            deck = project.deck({"type": kind})
            self.assertNotRegex(" ".join(x for x in deck.lines if x.startswith(".options")), "shunt")
            self.assertEqual({x.split()[1] for x in deck.lines if x.startswith("R__")} - set(deck.loose.values()), nodes)
            self.assertEqual({x.split()[1] for x in deck.lines if x.startswith("C__")} - set(deck.loose.values()), wanted)

    def test_a_net_on_a_voltage_source_of_the_schematic_has_no_capacitor(self):
        project = Project(EXAMPLE)
        part = KicadPart("J1", "VJ1", ["1", "2"], "TRRANDOM(1 100n 10n 1 0)")
        project.netlist.parts["J1"] = part
        comp = project.design.components["J1"]
        node = project.design.nodes[comp.pins["1"].net]
        self.assertTrue(any(re.match(r"C__\d+ %s " % node, x) for x in project.deck({"type": "tran"}).lines))
        lines = project.deck({"type": "tran"}, models=dict(project.models, J1=_kicad_model(comp, part))).lines
        self.assertFalse(any(re.match(r"C__\d+ %s " % node, x) for x in lines))


if __name__ == "__main__":
    unittest.main()
