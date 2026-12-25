"""The options of a transient: no false ringing after an edge, a resonance that keeps its frequency and its height, and models that stay as they are."""
import math
import re
import unittest
from pathlib import Path

from tests import ngrun
from kispice.expr import Wave
from kispice.kicad.spicefile import KicadPart
from kispice.ltspice.translate import translate_lines
from kispice.ngspice.deck import OPTIONS, TRAN_OPTIONS, DeckError, options_line
from kispice.ngspice.engine import Worker
from kispice.parts.choose import _kicad_model
from kispice.project import Project
from kispice.sim.analysis import LADDER, TRAN_LADDER, Simulator

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

KICAD = ngrun.installed()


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
            self.assertLessEqual({x.split()[3] for x in deck.lines if x.startswith("C__")}, {"1e-13"})

    @staticmethod
    def tran(stop, *lines, **more):
        """Return the longest time step and the deck of the example with these lines in addition."""
        project = Project(EXAMPLE)
        comp = project.design.components["J1"]
        model = _kicad_model(comp, KicadPart("J1", "VJ1", ["1", "2"], "DC 0"))
        write = model.write
        model.write = lambda w, m: (write(w, m), w.lines.extend(lines))
        deck = project.deck(dict({"type": "tran", "stop": stop}, **more), models=dict(project.models, J1=model))
        return float(deck.commands[0].split()[4]), deck

    def test_the_time_step_shows_each_period_of_a_source(self):
        # LTspice looks at the period of a source. ngspice does not: with 500 points for 10000 periods the trace shows a wave that does not exist.
        tran = self.tran
        self.assertAlmostEqual(tran("10m", "V9 a 0 SIN(0 1 100)")[0], 2e-5)
        self.assertAlmostEqual(tran("10m", "V9 a 0 DC 0 AC 1 SIN(0 1 1Meg)")[0], 1e-6 / 16)
        self.assertAlmostEqual(tran("10m", "V9 a 0 SIN(0 1 1Meg)", max_step="10n")[0], 1e-8)
        step, deck = tran("1", "V9 a 0 SIN(0 1 1Meg)", "V9_beat1 9_beat1 0 PULSE(0 1 0 1n 1n 1u 2u)")
        self.assertAlmostEqual(step, 1 / 1600)  # the generator of the example has 100 Hz
        self.assertEqual([w for w in deck.warnings if "20000 periods" in w], deck.warnings[-1:])
        self.assertIn("V9_beat1 9_beat1 0 0", deck.lines)
        step, deck = tran("10m", "V9 a 0 EXP(0 1 1m 1u 5m 2u)")
        self.assertEqual([x for x in deck.lines if x.startswith("V__points")], ["V__points _points 0 PWL(0 0 0.001 1 0.001001 0 0.005 1 0.005002 0)"])

        self.assertAlmostEqual(tran("10m", "V9 a 0 SIN(0 1 1M)")[0], 2e-5)  # 1M is 1 mHz here

    def test_a_run_has_a_limit_of_time_steps(self):
        # Without the limit such a run fills the memory for ten minutes, and then it ends without a result
        self.assertAlmostEqual(self.tran("10m", max_step="1n")[0], 1e-9)
        with self.assertRaisesRegex(DeckError, "more than 100 million time steps"):
            self.tran("2", max_step="1n")

    def test_a_long_run_replaces_a_short_delay(self):
        # A lossless line needs a time step for each of its delays. LTspice has no such limit for delay().
        lines = translate_lines(["V1 a 0 PULSE(0 1 100u 1u 1u 200u 400u)", "R1 a 0 1k", "B1 out 0 V=delay(V(a),1n)", "B2 o2 0 V=V(a)-0.5*delay(V(o2),2n)", "R2 out 0 1k", "R3 o2 0 1k"]).lines
        _, deck = self.tran("10u", *lines)
        self.assertEqual((sum("ltra(" in x for x in deck.lines), [w for w in deck.warnings if "delay" in w]), (2, []))
        _, deck = self.tran("1m", *lines)
        self.assertEqual((sum("ltra(" in x for x in deck.lines), sum("a delay of 1 ns" in w for w in deck.warnings)), (0, 1))
        lines = [x for x in deck.lines[1:] if not x.startswith(".save")]
        a, out, loop = (self.trace("normal", lines, deck.commands[0], node) for node in ("a", "out", "o2"))
        self.assertLess(len(a.x), 5000)
        self.assertLess(max(abs(p - q) for p, q in zip(a.y, out.y)), 2e-3)
        self.assertAlmostEqual(next(y for x, y in zip(loop.x, loop.y) if x > 200e-6), 1 / 1.5, delta=1e-3)

    def test_a_line_with_a_short_delay_has_a_warning(self):
        lines = translate_lines(["V1 a 0 1", "T1 a 0 out 0 Td=1n Z0=50", "R1 out 0 50"]).lines
        for stop, count in (("10u", 0), ("1m", 1)):
            _, deck = self.tran(stop, *lines)
            self.assertEqual((sum("ltra(" in x for x in deck.lines), sum("The line t1 has a delay of 1 ns" in w for w in deck.warnings)), (1, count))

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
