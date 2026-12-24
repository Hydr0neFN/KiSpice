"""ngspice can lose the digits of a net and report no error. The 0 V sources that measure the currents show it."""

import copy
import re
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from kispice import kicad
from kispice.ngspice.engine import Cancelled, EngineError
from kispice.project import Project
from kispice.sim.analysis import Simulator, misfit, operating_point

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
GOOD, WRONG, WORSE = ("", 0.0), ("+5V", 0.05), ("+5V", 0.07)
TRAN = {"type": "tran", "stop": "1m"}

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None


@unittest.skipUnless(KICAD, "KiCad is not installed")
class ExactTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project, cls.sim = Project(EXAMPLE), Simulator()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def test_no_net_with_a_hint_hangs_on_0_v_sources_alone(self):
        point, tran = self.project.deck({"type": "op"}), self.project.deck(TRAN, set())
        self.assertIn("pivrel=0.01", point.lines[0])
        self.assertNotIn("pivrel", tran.lines[0])
        hints = re.findall(r"^\.nodeset v\((\S+)\)", "\n".join(point.lines), re.M)
        self.assertIn("psu1_o", hints)
        self.assertGreater(len(hints), 1)  # the regulator has one too
        self.assertEqual(set(hints) & set(point.nodes.values()), set())

    def test_misfit_names_the_net(self):
        for what in ({"type": "op"}, TRAN, {"type": "ac", "source": "PSU1", "start": 10, "stop": "10k", "points": 5}, {"type": "dc", "source": "PSU1", "start": 10, "stop": 12, "step": 1}):
            deck = self.project.deck(what)
            with self.sim.pool.run(deck.to_worker(), deck.commands, timeout=60) as run:
                self.assertTrue(run.ok, what)
                self.assertEqual(misfit(deck, run), GOOD, what)
                deck.meters["X"] = (deck.nodes["+12V"], deck.nodes["+5V"])
                net, gap = misfit(deck, run)
                self.assertEqual(net, "+12V", what)
                if what["type"] != "ac":
                    self.assertAlmostEqual(gap, 7, delta=0.5)

    def test_sample_gives_the_values_of_read(self):
        for what in (TRAN, {"type": "ac", "source": "PSU1", "start": 10, "stop": "10k", "points": 50}):
            deck = self.project.deck(what)
            with self.sim.pool.run(deck.to_worker(), deck.commands, timeout=60) as run:
                node = deck.nodes["+5V"]
                every = list(run.plots[0].read(node))
                self.assertEqual(run.plots[0].sample([node], 10**6)[node], every)
                some = run.plots[0].sample([node], 20)[node]
                self.assertEqual(some, every[::len(every) // 20])
                self.assertIn(len(some), range(20, 41))
                self.assertEqual(run.plots[0].sample([], 20), {})

    def test_a_failure_after_many_messages(self):
        # The log is full before ngspice says that it stops. The result has no values.
        lines = ["* test", "V1 a 0 1", "V2 a 0 2"] + ["R%d a 0 0" % i for i in range(4500)] + [".end"]
        with self.sim.pool.run(lines, ["op"], timeout=60) as run:
            self.assertFalse(run.ok)
            self.assertIn("aborted", run.error)

    def test_a_wrong_operating_point_is_an_error(self):
        with mock.patch("kispice.sim.analysis.misfit", return_value=WRONG):
            with self.assertRaisesRegex(EngineError, r"the voltage of \+5V can be wrong by 0\.05 V"):
                operating_point(self.sim, self.project)
            result = self.sim.run(self.project, {"type": "op"})
            self.assertFalse(result.run.ok)
            result.run.close()

    def test_a_wrong_transient_runs_again(self):
        for gaps, pivot, warned in (([GOOD], False, ""), ([WRONG, GOOD], True, ""), ([WRONG, WORSE], False, "0.05 V"), ([WORSE, WRONG], True, "0.05 V")):
            with self.subTest(gaps=gaps), tempfile.TemporaryDirectory() as folder, mock.patch("kispice.sim.analysis.misfit", side_effect=list(gaps)):
                result = self.sim.run(self.project, TRAN, ["V(/OUT)"], folder=Path(folder))
                self.assertTrue(result.ok)
                self.assertEqual("pivrel=0.002" in result.deck.lines[0], pivot)
                self.assertEqual([warned in w for w in result.deck.warnings], [True] if warned else [])
                self.assertEqual(len(list(Path(folder).rglob("data.bin"))), 1)
                self.assertGreater(len(result.trace("V(/OUT)").y), 100)

    def test_a_second_run_that_fails_keeps_the_first(self):
        run_on, calls = self.sim.run_on, []

        def second_fails(*args, **more):
            calls.append(args)
            if len(calls) == 2:
                raise EngineError("the run took more than 1 s and was stopped")
            return run_on(*args, **more)

        with mock.patch("kispice.sim.analysis.misfit", return_value=WRONG), mock.patch.object(self.sim, "run_on", second_fails):
            result = self.sim.run(self.project, TRAN)
        self.assertEqual(len(calls), 2)
        self.assertTrue(result.ok)
        self.assertIn("ngspice lost digits", result.deck.warnings[0])
        result.run.close()

    def test_stop_during_the_second_run(self):
        cancel, folders = threading.Event(), []

        def wrong(deck, run):
            folders.append(run.folder)
            cancel.set()
            return WRONG

        with mock.patch("kispice.sim.analysis.misfit", wrong), self.assertRaises(Cancelled):
            self.sim.run(self.project, TRAN, cancel=cancel)
        self.assertEqual([f.exists() for f in folders], [False])

    def test_a_negative_supply(self):
        for limit in (None, 1):
            project = Project(EXAMPLE)
            project.bench = copy.deepcopy(project.bench)
            supply = next(s for s in project.bench["sources"] if s["id"] == "PSU1")
            supply.update(plus=project.design.ground, minus="+12V", volts=3, limit=limit)
            deck = project.deck({"type": "op"})
            self.assertIn(".nodeset v(psu1_o)=-3", deck.lines)
            point = operating_point(self.sim, project)
            self.assertAlmostEqual(point.voltages["+12V"], -3, delta=0.05)
            self.assertGreater(point.supplies["PSU1"]["watts"], 0)
            into = sum(point.currents[p.id] for p in project.design.nets["+12V"] if p.id in point.currents)
            self.assertAlmostEqual(point.supplies["PSU1"]["amps"], -into, delta=1e-6)


if __name__ == "__main__":
    unittest.main()
