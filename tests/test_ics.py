"""The generic models of ICs: the delay of a comparator, and an output that sinks a constant current."""
import unittest
from types import SimpleNamespace

from kispice import kicad
from kispice.expr import Wave
from kispice.kicad.design import Component, Pin
from kispice.ngspice.deck import OPTIONS, TRAN_OPTIONS, options_line
from kispice.ngspice.engine import Worker
from kispice.parts import ics
from kispice.parts.model import Writer, sink
from kispice.sim.checks import _reversed_supplies

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None

PINS = {"1": ("", "output"), "2": ("-", "input"), "3": ("+", "input"), "4": ("V-", "power_in"), "8": ("V+", "power_in")}


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Ics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = Worker(KICAD)

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()

    def run_deck(self, lines, command):
        run = self.worker.run(["* test", options_line("temp=27", OPTIONS["normal"], TRAN_OPTIONS["normal"])] + lines + [".end"], [command])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())
        return run

    def comparator(self, name, **values):
        """Return the model and its lines. The nodes are o, m, p, 0 and vcc."""
        comp = Component("U1", name, part=name, pins={n: Pin("U1", n, text, kind, "net") for n, (text, kind) in PINS.items()}, units=[("A", list(PINS))])
        model = ics.comparator(comp, {})
        for key, value in values.items():
            model.params[key].value = value
        lines = []
        model.write(Writer("U1", "u1", dict(zip("12348", ("o", "m", "p", "0", "vcc"))).__getitem__, lines, lambda block: ""), model)
        return model, lines

    def test_both_edges_have_the_delay_of_the_data_sheet(self):
        for name, pull_up in (("LM393", "1k"), ("LM393", "10k"), ("LM393", "100k"), ("LMV762", "1meg")):
            with self.subTest(name=name, pull_up=pull_up):
                model, lines = self.comparator(name)
                delay = model.p("Delay")
                edge, half = 0.01 * delay, 40 * delay
                lines += ["Vcc vcc 0 5", "Rp vcc o " + pull_up, "Vm m 0 1", "Vp p 0 PULSE(0.9 1.1 %g %g %g %g 1)" % (half, edge, edge, half)]
                run = self.run_deck(lines, "tran %g %g 0 %g" % (delay / 50, 3 * half, delay / 50))
                wave = Wave(list(run.plots[0].read("time")), [v - 2.5 for v in run.plots[0].read("o")], "time")
                times = [x for x, y, z in zip(wave.x, wave.y, wave.y[1:]) if (y < 0) != (z < 0)]
                self.assertEqual(len(times), 2)
                for time, start in zip(times, (half, 2 * half)):
                    self.assertTrue(0.8 < (time - start) / delay < 1.25, "%g of the delay" % ((time - start) / delay))

    def test_an_open_collector_with_a_pull_up_converges_from_a_wrong_start(self):
        # The current of tanh() does not change at 100 V: Newton then goes from -195 V to 205 V and back.
        run = self.run_deck(["Vcc vcc 0 5", "Rp vcc o 10k", "Bo o 0 I=0.02*%s" % sink("V(o)", "0.8"), ".nodeset v(o)=100"], "op")
        self.assertAlmostEqual(run.plots[0].read("o")[0], 0.02, delta=0.001)
        self.assertNotIn("stepping", " ".join(run.log))

    def test_the_output_of_a_comparator(self):
        for plus, volts in ((1.1, 5.0), (0.9, 0.0)):
            for name in ("LM393", "LMV762"):
                _, lines = self.comparator(name)
                run = self.run_deck(lines + ["Vcc vcc 0 5", "Rp vcc o 10k", "Vm m 0 1", "Vp p 0 %g" % plus], "op")
                self.assertAlmostEqual(run.plots[0].read("o")[0], volts, delta=0.03, msg=name)


class SupplyPins(unittest.TestCase):
    def test_an_input_is_no_supply(self):
        for names, wanted in (("VS- VCC FIL VEE OUT A2 A4 VS+", "VCC VEE"),  # current monitor
                              ("BW VIN V- OUT V+", "V+ V-"), ("V+ V- I+ I- VCC GND", "VCC GND"), ("VIN GND EN OUT", "VIN GND"),
                              ("OUT - + VS- VS+", "VS+ VS-"), ("OUT IN- IN+ V- V+", "V+ V-"), ("A B", "None None"),
                              ("VIN VS+ VS- GND VOUT", "VIN GND"), ("VS+ VS- GND OUT", "VS+ GND")):  # VS+ and VS- measure the output, or a shunt
            pins = {str(i): Pin("U1", str(i), name, "passive", "net") for i, name in enumerate(names.split(), 1)}
            found = ics.supply_pins(Component("U1", "X", pins=pins))
            self.assertEqual(" ".join(str(p and p.name) for p in found), wanted, names)

    def test_a_reversed_supply_of_a_regulator(self):
        def find(names, **volts):
            pins = {str(i): Pin("U1", str(i), name, "passive", name) for i, name in enumerate(names.split(), 1)}
            project = SimpleNamespace(models={"U1": SimpleNamespace(write=print, kind="ltspice")}, design=SimpleNamespace(components={"U1": Component("U1", "X", pins=pins)}))
            return [row["nets"] for row in _reversed_supplies(project, SimpleNamespace(voltages=volts))]
        self.assertEqual(find("VCC VIN SW GND", VIN=-12.0, GND=0.0), [["VIN", "GND"]])  # VCC is the output of its own LDO
        self.assertEqual(find("VCC VIN SW GND", VIN=12.0, VCC=5.0, GND=0.0), [])
        self.assertEqual(find("VCC VIN SW GND", VIN=-12.0, VCC=-5.0, GND=0.0), [["VCC", "GND"]])
        self.assertEqual(find("BW VIN V- OUT V+", **{"VIN": -13.0, "V+": 12.0, "V-": -12.0}), [])  # an input


if __name__ == "__main__":
    unittest.main()
