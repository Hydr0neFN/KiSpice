"""The options of a transient: no false ringing after an edge, a resonance that keeps its frequency and its height, and models that stay as they are."""
import math
import re
import unittest
from pathlib import Path

from kispice import kicad
from kispice.expr import Wave
from kispice.kicad.spicefile import KicadPart
from kispice.ngspice.deck import OPTIONS, TRAN_OPTIONS, options_line
from kispice.ngspice.engine import Worker
from kispice.parts.choose import _kicad_model
from kispice.project import Project
from kispice.sim.analysis import LADDER, TRAN_LADDER, Simulator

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
        run = self.worker.run(["* test", options_line("temp=27", OPTIONS[preset], TRAN_OPTIONS[preset])] + lines + [".end"], [command])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())
        return Wave(list(run.plots[0].read("time")), list(run.plots[0].read(node)), "time")

    @staticmethod
    def rising(wave, level):
        return [x1 + (level - y1) * (x2 - x1) / (y2 - y1) for x1, x2, y1, y2 in zip(wave.x, wave.x[1:], wave.y, wave.y[1:]) if y1 < level <= y2]

    def test_a_resonance_keeps_its_frequency_and_its_height(self):
        # 1 mH and 1 uF: 5032.9 Hz. The loss of 0.632 ohm gives Q = 50 and a decay time of 3.16 ms. 50 cycles.
        tank = ["L1 a b 1m IC=0", "R1 b 0 0.632", "C1 a 0 1u IC=1"]
        for preset, shift, rise in (("fast", 0.04, 0.35), ("normal", 0.012, 0.12), ("precise", 0.002, 0.04)):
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
        self.assertEqual((result.attempt, result.deck.warnings), ("", []))  # the first settings are good enough
        result.run.close()

    def test_a_capacitor_gives_its_own_current(self):
        # A 0 V source in series with a capacitor stopped 4 of 81 variants of the example.
        project, sim = Project(EXAMPLE), Simulator()
        self.addCleanup(sim.close)
        result = sim.run(project, {"type": "tran", "stop": "50m"})
        self.addCleanup(result.run.close)
        caps = [ref for ref, m in project.models.items() if m.kind == "C"]
        self.assertGreater(len(caps), 5)
        self.assertFalse([pin for pin in result.deck.meters if pin.split(".")[0] in caps])
        for net in ("+12V", "+5V", "/SENSE_F"):  # the currents of the pins of a net sum to zero, or to the current of its supply
            waves = [result.value("I(%s)" % pin.id).y for pin in project.design.nets[net] if pin.id in result.deck.currents]
            waves += [[-i for i in result.value("I(%s)" % name).y] for name, (_, plus, _) in result.deck.supplies.items() if plus == net]
            self.assertTrue(any(pin.ref in caps for pin in project.design.nets[net]), net)
            worst = max(abs(sum(row)) - 1e-3 * sum(map(abs, row)) for row in zip(*waves))
            self.assertLess(worst, 1e-7, net)

    def test_a_capacitor_of_the_schematic_with_a_formula_keeps_its_source(self):
        comp = Project(EXAMPLE).design.components["C1"]
        for tail, plain in (("100u", True), ("4.7n ic=2 m=2", True), ("1e-6", True), ("C='1u*V(a)'", False), ("{cap}", False), ("cmod l=1u", False)):
            self.assertEqual(_kicad_model(comp, KicadPart("C1", "CC1", ["1", "2"], tail)).capacitor, plain, tail)

    def test_the_doubtful_steps_come_late(self):
        self.assertEqual([("cshunt" in options) for _, options, _ in TRAN_LADDER], [False, False, False, True, True, True])
        self.assertEqual([("gear" in options) for _, options, _ in TRAN_LADDER], [False, False, False, False, True, True])

    def test_each_option_stands_once_with_its_last_value(self):
        # ngspice takes the first value when an option stands twice in a line. The steps of the ladder would then have no effect.
        self.assertEqual(options_line("temp=27 reltol=1e-3 klu", "", "RELTOL=5e-3 itl4=9"), ".options temp=27 RELTOL=5e-3 klu itl4=9")
        project = Project(EXAMPLE)
        for kind, ladder in (("tran", TRAN_LADDER), ("op", LADDER)):
            for name, options, _ in ladder:
                line, = [x for x in project.deck({"type": kind}, options=options).lines if x.startswith(".options")]
                names = [word.split("=")[0] for word in line.split()[1:]]
                self.assertEqual(len(names), len(set(names)), line)
                for word in options.split():
                    self.assertIn(word, line.split(), name)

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
