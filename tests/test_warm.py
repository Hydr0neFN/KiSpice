"""The temperature of single parts in a deck."""
import unittest
from pathlib import Path

from tests import ngrun
from kispice.ngspice.deck import Deck
from kispice.ngspice.engine import Worker
from kispice.ngspice.warm import FIXED, MISSING, OWN, Warmer
from kispice.project import Project
from kispice.sim.analysis import Simulator, operating_point

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()

SUB = [".subckt res p n r=5", "+ k=0.005", "R1 p n {2*r} tc1={k}", ".ends res"]
LAW = [".subckt law p n", "B1 p n I=V(p,n)/(10*(1+0.005*(temper-27)))", ".ends"]
DEEP = SUB + [".subckt deep p n", ".subckt own p n", "R1 p n 10 tc=5m", ".ends own", "X1 p m own", "X2 m n res r = 5", ".ends deep"]


def warm(library, lines, value=127.0, slope=0.0, resistor=False):
    deck = list(library)
    w = Warmer(deck, {"U1": value}, {"U1": slope} if slope else None)
    out = w.part("U1", "u1", list(lines), resistor)
    return deck + out, w.why["U1"]


class Text(unittest.TestCase):
    def test_reasons(self):
        for library, line, why in ((SUB, "X_u1 a 0 res", ""), (LAW, "X_u1 a 0 law", ""), ([], "X_u1 a 0 gone", MISSING), ([], "R_u1 a 0 10", FIXED),
                                   ([], "R_u1 a 0 {r}", FIXED), ([], "R_u1 a 0 10 tc1=1m", ""), ([], "D_u1 a 0 dm", ""), ([], "M_u1 a b 0 tj tc mm thermal", OWN),
                                   ([".subckt fet d g s tj tcase", "R1 d s 1 tc1=1m", ".ends"], "X_u1 a b 0 t1 t2 fet", OWN),
                                   ([".subckt cap p n", "C1 p n 1u", ".ends"], "X_u1 a 0 cap", FIXED), ([], "D_u1 a 0 dm temp=50", FIXED)):
            with self.subTest(line):
                out, found = warm(library, [line])
                self.assertEqual(found, why)
                if why:
                    self.assertEqual(out, list(library) + [line])

    def test_a_part_without_a_temperature_stays(self):
        w = Warmer([], {"U1": 100.0})
        self.assertEqual(w.part("R2", "r2", ["R_r2 a 0 10 tc1=1m"]), ["R_r2 a 0 10 tc1=1m"])
        self.assertEqual(w.why, {})

    def test_other_names_with_temper_stay(self):
        out, why = warm([], ["B_u1 a 0 V=v(temper_x)+mytemper+x.temper"])
        self.assertEqual((out, why), (["B_u1 a 0 V=v(temper_x)+mytemper+x.temper"], FIXED))

    def test_two_parts_get_two_copies(self):
        deck = list(SUB)
        w = Warmer(deck, {"U1": 50.0, "U2": 90.0})
        one, two = w.part("U1", "u1", ["X_u1 a 0 res", "X_u1_b b 0 RES"]), w.part("U2", "u2", ["X_u2 a 0 res"])
        self.assertEqual((one, two), (["X_u1 a 0 h_u1_res", "X_u1_b b 0 h_u1_res"], ["X_u2 a 0 h_u2_res"]))
        self.assertEqual(deck[:4], SUB)
        self.assertEqual([line for line in deck if "temp=" in line], ["R1 p n {2*r} temp=50 tc1={k}", "R1 p n {2*r} temp=90 tc1={k}"])


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Values(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = Worker(KICAD)

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()

    def volts(self, lines):
        with self.worker.run(Deck("t", [".options temp=27", "I1 0 a 1"] + lines).to_worker(), ["op"], timeout=20) as run:
            self.assertTrue(run.ok, run.messages())
            return run.plots[0].read("a")[0]

    def test_the_temperature_reaches_the_device(self):
        # 10 ohm with 0.5 % per K at 1 A: 10 V at 27 degC, 15 V at 127 degC.
        for name, library, line, cold in (("line", [], "R_u1 a 0 10 tc1=5m", 10), ("model", [".model rm r(tc1=5m)"], "R_u1 a 0 rm r=10", 10), ("subcircuit", SUB, "X_u1 a 0 res", 10),
                                          ("parameters", SUB, "X_u1 a 0 res r = 5 k=5m", 10), ("temper", LAW, "X_u1 a 0 law", 10), ("nested", DEEP, "X_u1 a 0 deep", 20)):
            with self.subTest(name):
                self.assertAlmostEqual(self.volts(library + [line]), cold, delta=1e-3)
                self.assertAlmostEqual(self.volts(warm(library, [line])[0]), 1.5 * cold, delta=2e-3)

    def test_the_coefficient_of_the_user(self):
        self.assertAlmostEqual(self.volts(warm([], ["R_u1 a 0 10"], slope=5e-3, resistor=True)[0]), 15, delta=1e-3)

    def test_a_junction_at_its_own_temperature_equals_a_hot_circuit(self):
        for letter, line, model in (("D", "D_u1 a 0 dm", ".model dm d(is=1e-14)"), ("Q", "Q_u1 a a 0 qm", ".model qm npn(is=1e-14 bf=100)"),
                                    ("M", "M_u1 a a 0 0 mm", ".model mm nmos(level=1 vto=2 kp=5)"), ("VDMOS", "M_u1 a a 0 mm", ".model mm vdmos(vto=2 kp=5 rd=10m)"),
                                    ("J", "J_u1 0 a 0 jm", ".model jm njf(vto=-2 beta=1 is=1e-14)")):
            with self.subTest(letter):
                own = self.volts([model] + warm([], [line])[0])
                with self.worker.run(Deck("t", [".options temp=127", "I1 0 a 1", model, line]).to_worker(), ["op"], timeout=20) as run:
                    hot = run.plots[0].read("a")[0]
                self.assertAlmostEqual(own, hot, delta=1e-4 * abs(hot) + 1e-6)
                self.assertGreater(abs(own - self.volts([model, line])), 1e-3)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Board(unittest.TestCase):
    def test_all_parts_at_the_bench_temperature_change_nothing(self):
        sim, project = Simulator(), Project(EXAMPLE)
        try:
            same = {ref: float(project.bench["temperature"]) for ref in project.models}
            plain, warmed = operating_point(sim, project), operating_point(sim, project, heat=(same, {}))
            for net, volts in plain.voltages.items():
                if net not in plain.lost:
                    self.assertAlmostEqual(volts, warmed.voltages[net], delta=1e-4 * abs(volts) + 1e-6, msg=net)
            acts = warmed.result.deck.acts
            self.assertEqual(set(acts), {r for r, m in project.models.items() if m.write is not None})
            hot = operating_point(sim, project, heat=({"R1": 100.0}, {"R1": 0.01}))
            self.assertEqual(hot.result.deck.acts, {"R1": ""})
        finally:
            sim.close()
