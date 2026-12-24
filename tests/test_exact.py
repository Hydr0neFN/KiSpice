"""ngspice can give a wrong voltage and report no error. The 0 V sources that measure the currents show it."""

import re
import unittest
from pathlib import Path
from unittest import mock

from kispice.analysis import Simulator, exact, operating_point
from kispice.engine import EngineError
from kispice.project import Project

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"


class ExactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project, cls.sim = Project(EXAMPLE), Simulator()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def test_deck_keeps_a_net_from_the_first_place(self):
        point, tran = self.project.deck({"type": "op"}), self.project.deck({"type": "tran", "stop": "1m"})
        self.assertIn("pivrel=0.01", point.lines[0])
        self.assertNotIn("pivrel", tran.lines[0])
        for deck in (point, tran):
            hints = re.findall(r"^\.nodeset v\((\S+)\)", "\n".join(deck.lines), re.M)
            self.assertIn("psu1_o", hints)
            self.assertNotIn(deck.nodes[self.project.bench["sources"][0]["plus"]], hints)

    def test_a_voltage_on_a_meter_is_found(self):
        deck = self.project.deck({"type": "op"})
        worker = self.sim.pool.take()
        try:
            with worker.run(deck.to_worker(), deck.commands, timeout=60) as run:
                self.assertTrue(run.ok)
                self.assertTrue(exact(deck, run))
                deck.meters.append((deck.nodes["+12V"], deck.nodes["+5V"]))
                self.assertFalse(exact(deck, run))
        finally:
            self.sim.pool.give(worker)

    def test_a_wrong_operating_point_is_an_error(self):
        with mock.patch("kispice.analysis.exact", return_value=False):
            with self.assertRaisesRegex(EngineError, "do not fit together"):
                operating_point(self.sim, self.project)


if __name__ == "__main__":
    unittest.main()
