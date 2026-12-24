"""A net without a DC path floats. The nets that depend on it, and their currents, have no defined value: KiSpice must not show a number for them."""
import copy
import unittest
from pathlib import Path
from unittest import mock

from kispice import kicad
from kispice.expr import ExprError
from kispice.project import Project
from kispice.sim import analysis
from kispice.sim.analysis import Simulator, find_lost, operating_point
from kispice.sim.checks import judge, preflight, run_checks

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None


@unittest.skipUnless(KICAD, "KiCad is not installed")
class FloatingNets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sim = Simulator()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def project(self, signal):
        """The example with its signal source on or off. The bench stays in memory."""
        project = Project(EXAMPLE)
        project.bench = copy.deepcopy(project.bench)
        for source in project.bench["sources"]:
            source["on"] = signal or source["id"] != "SIG1"
        return project

    def test_only_the_nets_without_a_path_float(self):
        project = self.project(False)
        point = operating_point(self.sim, project, causes=True)
        self.assertEqual(point.floating, {"/SENSE_IN", "/SENSE_F"})
        # R8 pulls /ALARM up, and the op-amp drives /OUT. Both follow the input that floats.
        for net in ("/OUT", "/AMP_OUT", "/ALARM"):
            self.assertEqual(point.depends[net], ["/SENSE_F", "/SENSE_IN"], net)
            self.assertIsNone(point.voltages[net])
        self.assertEqual(point.lost, point.floating | set(point.depends))
        self.assertAlmostEqual(point.voltages["+5V"], 5.0, delta=0.05)
        rows = {r["code"]: r for r in preflight(project, point)}
        self.assertEqual((rows["floating"]["level"], rows["floating"]["nets"]), ("warning", ["/SENSE_F", "/SENSE_IN"]))
        self.assertIn("/OUT", rows["floating"]["text"])

    def test_currents_that_depend_on_a_floating_net_have_no_value(self):
        answer = operating_point(self.sim, self.project(False), causes=True).answer()
        self.assertIsNone(answer["currents"]["R8.1"])
        self.assertIsNone(answer["powers"]["R8"])
        self.assertIsNone(answer["supplies"]["PSU1"]["amps"])
        self.assertAlmostEqual(answer["supplies"]["PSU1"]["volts"], 12.0, delta=0.01)
        self.assertAlmostEqual(answer["currents"]["R2.1"], 0.0, delta=1e-9)  # no current flows into the input, whatever its voltage is

    def test_a_normal_board_has_a_value_for_all(self):
        answer = operating_point(self.sim, self.project(True), causes=True).answer()
        self.assertEqual((answer["floating"], answer["depends"]), ([], {}))
        for kind in ("voltages", "currents", "powers"):
            self.assertNotIn(None, answer[kind].values(), kind)

    def test_a_second_operating_point_in_another_state(self):
        """ngspice can find another state, or none, when it searches the operating point with the test current. No driven net floats because of it."""
        start = analysis.LADDER[0][2]
        for signal, floating in ((True, set()), (False, {"/SENSE_IN", "/SENSE_F"})):
            project = self.project(signal)
            deck = project.deck({"type": "op"}, None, float_test=True)
            worker = self.sim.pool.take()
            self.addCleanup(self.sim.pool.give, worker)
            with worker.run(deck.to_worker(), [start] + deck.commands) as run:
                self.assertTrue(run.ok, run.messages())
                first, second = (analysis.Result(project.design, project.models, deck, run, {}, k) for k in (0, 1))
                right = second.node_voltage
                second.node_voltage = lambda net: 0.0 if net == "+5V" else right(net)
                lost = find_lost(first, second, worker, start, 20.0).lost
                self.assertEqual({n for n in lost if n in floating or n == "+5V"}, floating | ({"+5V"} if floating else set()))
                with mock.patch.multiple(analysis, started_up=lambda run: True, settled=lambda result, start: False):
                    point = find_lost(first, second, worker, start, 20.0)
                self.assertEqual(point is None, bool(floating))  # with a net that floats, the next method must give the second operating point

    def test_a_large_capacitor_is_no_path(self):
        project = self.project(False)
        self.assertEqual(operating_point(self.sim, project, {"C5": 0.01}).floating & {"/SENSE_IN", "/SENSE_F"}, {"/SENSE_IN", "/SENSE_F"})

    def test_a_check_of_such_a_net_does_not_pass(self):
        project = self.project(False)
        check = {"name": "output", "expr": "V(/OUT)", "min": -20, "max": 20, "analysis": {"type": "op"}}
        project.bench["checks"] = [check, dict(check, expr="I(R8)"), dict(check, expr="V(+5V)")]
        rows = run_checks(self.sim, project)
        self.assertEqual([r["status"] for r in rows[:2]], ["error", "error"])
        self.assertIn("no defined value", rows[0]["text"])
        self.assertIn(rows[2]["status"], ("pass", "unverified"))
        result = operating_point(self.sim, project).result
        self.assertEqual(judge(project, result, check)["status"], "error")
        for text in ("V(/OUT)", "V(U2.1)", "V(R8)", "V(+5V,/OUT)", "I(R8)", "I(R8.1)", "I(PSU1)", "P(R8)"):
            with self.assertRaises(ExprError, msg=text) as caught:
                result.value(text)
            self.assertIn("no defined value", str(caught.exception))
        self.assertAlmostEqual(result.value("V(U1.1)") if project.design.find_pin("U1.1").net == "+5V" else 5.0, 5.0, delta=0.05)


if __name__ == "__main__":
    unittest.main()
