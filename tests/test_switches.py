"""The state of a switch in an AC analysis. ngspice reads it from the last step of a transient: without one, all its switches are open."""
import unittest
from pathlib import Path

from kispice import kicad
from kispice.ngspice.deck import Deck, fixed_switches
from kispice.ngspice.engine import Worker
from kispice.project import Project
from kispice.sim.analysis import Simulator, operating_point

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None

# The lines of the switch, the control voltages (or 1 mA per volt) and the state that belongs to each of them.
CASES = {
    "level": (["S1 a out c 0 sm", ".model sm sw(vt=1 ron=1 roff=1e12)"], {0.9: 0, 1.1: 1}),
    "hysteresis": (["S1 a out c 0 sm", ".model SM SW vt=1 vh=200m ron=1 roff=1T"], {0.7: 0, 0.9: 0, 1.1: 0, 1.3: 1}),
    "closed at the start": (["S1 a out c 0 sm ON", ".model sm sw(vt=1 vh=0.2 ron=1 roff=1e12)"], {0.7: 0, 0.9: 1, 1.1: 1, 1.3: 1}),
    "current": (["W1 a out Vs sm", "Vs c s 0", "Rs s 0 1k", ".model sm csw(it=1m ih=0.1m ron=1 roff=1e12)"], {0.8: 0, 1.2: 1, -2: 0}),
    "model of the subcircuit": ([".subckt sw2 p n in+ in-", "S1 p n in+ in-", "+ sm", ".model sm sw(vt={level} ron='rs/2' roff=1e12)", ".param level=2 rs=2", ".ends", "X1 a out c 0 sw2",
                                 ".model sm sw(vt=0)"], {1: 0, 3: 1}),
    "model outside": ([".subckt sw2 p n c", "S1 p n c 0 sm", ".ends", "X1 a out c sw2", ".model sm sw(vt=1 ron=1 roff=1e12)"], {0: 0, 2: 1}),
}


class Text(unittest.TestCase):
    def test_other_lines_stay(self):
        lines = ["R1 a 0 1k", ".subckt s a b", "S1 a b a b other", ".model other vswitch(ron=1 roff=1e6 von=1 voff=0)", ".ends s", "Xsw a b s", "S2 a b a"]
        self.assertEqual(fixed_switches(lines), lines)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class States(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = Worker(KICAD)

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()

    def value(self, lines, control, command, small_signal):
        deck = Deck("t", ["V1 a 0 DC 1 AC 1", "Vc c 0 %g" % control, "R1 out 0 1k"] + lines)
        with self.worker.run(deck.to_worker(small_signal), [command], timeout=20) as run:
            self.assertTrue(run.ok, run.messages())
            return abs(run.plots[0].read("out")[0])

    def test_a_switch_keeps_the_state_of_the_operating_point(self):
        for name, (lines, states) in CASES.items():
            for control, closed in states.items():
                with self.subTest(name, control=control):
                    for command, small_signal in (("op", False), ("op", True), ("ac lin 1 1k 1k", True)):
                        self.assertAlmostEqual(self.value(lines, control, command, small_signal), closed / 1.001, delta=1e-6, msg=command)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Board(unittest.TestCase):
    """The example with a switch from its filtered signal to ground."""

    def setUp(self):
        self.sim, self.project = Simulator(), Project(EXAMPLE)
        self.addCleanup(self.sim.close)
        self.project.library = self.project.library + [".model sm sw(vt=1 ron=1 roff=1e12)"]

    def switch(self, control):
        self.project.netlist.other = ["S1 /SENSE_F 0 %s 0 sm" % control]

    def test_the_gain_of_a_board_with_a_closed_switch(self):
        what = {"type": "ac", "start": 10, "stop": "1k", "source": "SIG1"}
        for control, low, high in (("0", 0.5, 2.0), ("+5V", 0.0, 1e-2)):
            self.switch(control)
            result = self.sim.run(self.project, what)
            self.addCleanup(result.run.close)
            gain = abs(result.value("V(/SENSE_F)").y[0])
            self.assertTrue(low <= gain <= high, "%s: %g" % (control, gain))

    def test_a_closed_switch_is_a_path(self):
        for source in self.project.bench["sources"]:
            source["on"] = source["id"] != "SIG1"
        for control, floating in (("0", {"/SENSE_IN", "/SENSE_F"}), ("+5V", set())):
            self.switch(control)
            self.assertEqual(operating_point(self.sim, self.project, causes=True).floating, floating, control)


if __name__ == "__main__":
    unittest.main()
