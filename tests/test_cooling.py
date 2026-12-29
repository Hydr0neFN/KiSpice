"""Heatsink, air speed, cold plate and sealed box, each against a number worked out by hand or from a formula."""
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice import bench as benchmod
from kispice import thermal
from kispice.__main__ import main
from kispice.ngspice.engine import Cancelled, EngineError
from kispice.project import Project
from kispice.sim import cooling, heat_checks, heat_compare, heat_reach, heat_shares
from kispice.sim.analysis import Simulator, operating_point
from kispice.sim.cooling import AIR_K, AIR_NU, AIR_PR, Cooling, forced_h
from kispice.sim.heat import WAY, HeatResult, HeatStudy, PartHeat

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()
TO220 = "Package_TO_SOT_THT:TO-220-3_Vertical"


class Formulas(unittest.TestCase):
    def test_h_of_2_m_per_s_along_100_mm(self):
        re = 2 * 0.1 / AIR_NU
        nu = 0.664 * re ** 0.5 * AIR_PR ** (1 / 3)
        self.assertEqual((round(re), round(nu, 1), round(forced_h(2, 0.1), 1)), (11173, 62.3, 17.3))
        self.assertAlmostEqual(forced_h(2, 0.1), nu * AIR_K / 0.1, places=9)
        self.assertAlmostEqual(forced_h(2, 0.1 * 5e5 / re * 1.000001), forced_h(2, 0.1 * 5e5 / re * 0.999999), delta=0.05)  # the two laws meet

    def test_the_moving_air_mixes_with_the_free_convection_as_cubes(self):
        free = 1.42 * (10 / 0.1) ** 0.25
        still, moving = (thermal.h_air(25, eps=0, forced=f)(10) for f in (0.0, 17.3))
        self.assertAlmostEqual(still, free, places=9)
        self.assertAlmostEqual(moving, (free ** 3 + 17.3 ** 3) ** (1 / 3), places=9)

    def plate(self, degc):
        """A uniform board of 10 x 10 mm with 0.5 W spread over the face on the plate, and no other loss."""
        n = 100
        study = SimpleNamespace(setting={"plate": degc}, ambient=25.0, notes=[], _number=lambda v, d: float(v))
        cooling = Cooling(study)
        q = [[0.5 / n] * n]
        area = [1e-6] * n
        flat = [[0.01 if (i + 1) % 10 else 0.0 for i in range(n)]], [[0.01] * 90 + [0.0] * 10]
        problem = cooling.source(thermal.Problem(10, 10, 1.0, flat[0], flat[1], [], q, area))
        top, bottom = cooling.faces(thermal.h_const(0.0), thermal.h_const(0.0), object())
        return thermal.solve(problem, top, bottom)

    def test_a_cold_plate_under_uniform_power_gives_p_over_h_a_above_the_plate(self):
        for degc in (40.0, -10.0):  # the second is colder than the air, so the rise above ambient is negative
            field = self.plate(degc)
            above = 0.5 / (1000 * 100 * 1e-6)  # 5 K
            for rise in field.rise[0]:
                self.assertAlmostEqual(25 + rise, degc + above, places=2)
            self.assertLess(abs(field.balance), 1e-3)

    def test_the_bench_checks_the_new_keys(self):
        self.assertEqual(benchmod._check_heat({"air": 2, "plate": 20, "plate_side": "top", "box": 0.06, "parts": {"U1": {"sink": 10, "rcs": 1, "jct": 3}}}), [])
        self.assertIn("plate_side", benchmod._check_heat({"plate_side": "left"})[0])

    def test_forced_rejects_degenerate_board_and_non_positive_length(self):
        with self.assertRaises(ValueError):
            forced_h(2.0, 0.0)
        with self.assertRaises(ValueError):
            forced_h(2.0, -0.1)
        study = SimpleNamespace(setting={"air": 2.0}, ambient=25.0, notes=[], _number=lambda v, d: float(v))
        c = Cooling(study)
        self.assertEqual(c.forced(SimpleNamespace(bbox=(0, 0, 0, 0))), 0.0)
        self.assertIn("no effect without a board", study.notes[-1])


@unittest.skipUnless(KICAD, "no ngspice of KiCad")
class Study(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sim = Simulator()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def project(self, heat, bare=False, footprint=None):
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(folder), True)
        ngrun.copy_project(EXAMPLE, folder / "b")
        if bare:
            for f in (folder / "b").glob("*.kicad_pcb"):
                f.unlink()
        p = Project(folder / "b")
        p.set_bench(dict(p.bench, heat=heat, analysis={"type": "op"}), save=False)
        if footprint:
            p.design.components["U1"].footprint = footprint
        return p

    def run_study(self, heat, **more):
        p = self.project(heat, **more)
        return p, HeatStudy(self.sim, p).run()

    def only(self, p, watts, **u1):
        """A bench in which U1 is the only part with power."""
        parts = {ref: {"power": 0} for ref in p.design.components}
        parts["U1"] = dict(u1, power=watts)
        return parts

    def test_a_heatsink_beside_a_typed_rthja_is_two_resistances_in_parallel(self):
        # standing TO-220: 50 K/W to the air beside 3 + 0.5 + 10 = 13.5 K/W through the heatsink
        _, r = self.run_study({"cell": 2, "parts": {"U1": {"power": 2, "ja": 50, "jc": 3, "sink": 10}}}, footprint=TO220)
        u1 = r.parts["U1"]
        self.assertAlmostEqual(u1.high, r.ambient + 2 * 50 * 13.5 / 63.5, places=2)
        self.assertAlmostEqual(u1.sink_power, 2 * 50 / 63.5, places=3)
        self.assertFalse(any("RthJC does not count" in n or "do not count" in n for n in u1.notes))
        self.assertTrue(any("case to heatsink 0.5 K/W (assumed)" in n for n in r.notes))

    def test_a_heatsink_without_any_other_way_takes_all_the_power(self):
        _, r = self.run_study({"cell": 2, "parts": {"U1": {"power": 2, "jc": 3, "rcs": 1, "sink": 10}}}, bare=True, footprint="Lib:Odd")
        self.assertAlmostEqual(r.parts["U1"].high, r.ambient + 2 * 14, places=6)
        self.assertAlmostEqual(r.parts["U1"].sink_power, 2, places=6)

    def test_a_heatsink_on_the_board_and_the_energy_balance(self):
        p, r = self.run_study({"cell": 2, "traces": False, "parts": {"U1": {"power": 3, "jb": 20, "jct": 5, "sink": 10}}})
        u1, total = r.parts["U1"], sum(x.power or 0.0 for x in r.parts.values() if x.board is not None)
        self.assertEqual(r.state, "settled")
        s = u1.sink_power
        self.assertAlmostEqual(u1.high, r.ambient + 15.5 * s, places=6)  # junction - air = (5 + 0.5 + 10) K/W x the heat of the heatsink
        self.assertAlmostEqual(u1.high, u1.board + 20 * (3 - s), delta=0.05)  # and the rest goes into the board
        self.assertAlmostEqual(r.field.loss + s, total, delta=0.005)
        _, plain = self.run_study({"cell": 2, "traces": False, "parts": {"U1": {"power": 3, "jb": 20}}})
        self.assertLess(u1.high, plain.parts["U1"].high - 10)

    def test_the_heat_of_a_heatsink_takes_the_typical_range_with_it(self):
        _, r = self.run_study({"cell": 2, "traces": False, "parts": {"U1": {"power": 3, "jct": 5, "sink": 10}}})  # typical RthJC to the board
        u1 = r.parts["U1"]
        self.assertLess(u1.low, u1.high - 1)
        _, low = self.run_study({"cell": 2, "traces": False, "parts": {"U1": {"power": 3, "jc": 1.3, "jct": 5, "sink": 10}}})
        self.assertAlmostEqual(u1.low, low.parts["U1"].high, delta=0.3)  # 1.3 K/W is the low end of the typical DPAK; the low end is a linear step from the high end

    def test_a_soldered_pad_needs_rthjc_to_the_top(self):
        for extra in ({}, {"jc": 3}):
            _, plain = self.run_study({"cell": 2, "parts": {"U1": dict(extra, power=1)}})
            _, r = self.run_study({"cell": 2, "parts": {"U1": dict(extra, power=1, sink=10)}})
            self.assertIsNone(r.parts["U1"].sink_power)
            self.assertAlmostEqual(r.parts["U1"].high, plain.parts["U1"].high, places=6)
            self.assertTrue(any("U1: the heatsink has no effect" in n and "RthJC to the top" in n for n in r.notes))
        _, r = self.run_study({"cell": 2, "parts": {"Q1": {"power": 0.2, "sink": 10}}})
        self.assertTrue(any("Q1: the heatsink has no effect. Enter RthJC" in n for n in r.notes))

    def test_the_loop_of_circuit_and_heat_goes_through_a_heatsink(self):
        for bare in (True, False):
            own = {"ja": 4000} if bare else {"jb": 4000}
            p, r = self.run_study({"cell": 2, "traces": False, "parts": {"R1": dict(own, jc=100, sink=2000, tc=0.004)}}, bare=bare)
            part = r.parts["R1"]
            self.assertEqual(r.state, "settled")
            again = operating_point(self.sim, p, heat=({"R1": part.high}, {"R1": 0.004})).powers["R1"]
            s = (part.high - r.ambient) / 2100.5
            self.assertAlmostEqual(part.sink_power, s, places=6)
            self.assertAlmostEqual(part.high, (r.ambient if bare else part.board) + 4000 * (again - s), delta=1.0)

    def test_moving_air_cools_and_a_typed_h_wins(self):
        still, fast, typed, both = (self.run_study({"cell": 2, **more, "parts": {"U1": {"power": 1, "jb": 10}}})[1]
                                    for more in ({}, {"air": 5}, {"h": 8}, {"h": 8, "air": 5}))
        self.assertLess(fast.parts["U1"].high, still.parts["U1"].high - 3)
        self.assertTrue(any("Air at 5 m/s" in n and "estimate" in n for n in fast.notes))
        self.assertAlmostEqual(both.parts["U1"].high, typed.parts["U1"].high, places=6)
        self.assertTrue(any("typed h wins" in n for n in both.notes))

    def test_a_cold_plate_takes_the_heat_and_the_energy_balance(self):
        p, r = self.run_study({"cell": 2, "traces": False, "plate": 5, "parts": {"U1": {"power": 3, "jb": 10, "jct": 5, "sink": 10}}})
        total = sum(x.power or 0.0 for x in r.parts.values() if x.board is not None)
        rise_top, rise_bottom = r.field.rise[0], r.field.rise[-1]
        h = thermal.h_air(r.ambient, c=1.42)
        air = sum(a * h(v) * v for a, v in zip(r.grid.area, rise_top))
        plate = sum(a * 1000 * (r.ambient + v - 5) for a, v in zip(r.grid.area, rise_bottom))
        self.assertAlmostEqual(r.parts["U1"].sink_power + air + plate, total, delta=0.01)
        self.assertGreater(plate, 1)
        self.assertLess(r.parts["U2"].board, r.ambient)  # the plate is colder than the air
        self.assertGreaterEqual(r.answer()["map"]["low"], 5)
        self.assertNotIn("The heat of the board did not settle. Do not use these numbers.", r.notes)

    def test_a_sealed_box_warms_its_air_by_p_over_u_a(self):
        p = self.project({"cell": 2, "traces": False, "box": 0.06})
        p.set_bench(dict(p.bench, heat=dict(p.bench["heat"], parts=self.only(p, 5, jb=10))), save=False)
        r = HeatStudy(self.sim, p).run()
        self.assertAlmostEqual(r.inside - r.ambient, 5 / (5.5 * 0.06), places=2)  # 15.2 K
        self.assertEqual(r.answer()["inside"], r.inside)
        self.assertTrue(any("5.5 W/m2K (assumed)" in n for n in r.notes))
        u1 = r.parts["U1"]
        self.assertAlmostEqual(u1.high, u1.board + 50, places=6)
        self.assertAlmostEqual(r.faces()[0][r.grid.inside.index(True)], r.inside + r.field.rise[0][r.grid.inside.index(True)], delta=0.051)

    def test_a_box_with_a_cold_plate_gets_only_the_heat_that_goes_into_its_air(self):
        p = self.project({"cell": 2, "traces": False, "box": 0.01, "box_u": 3.5, "plate": 20})
        p.set_bench(dict(p.bench, heat=dict(p.bench["heat"], parts=self.only(p, 1, jb=10))), save=False)
        r = HeatStudy(self.sim, p).run()
        plate = sum(a * 1000 * (r.inside + v - 20) for a, v in zip(r.grid.area, r.field.rise[-1]))
        self.assertEqual(r.state, "settled")
        self.assertAlmostEqual(r.inside, r.ambient + (1 - plate) / (3.5 * 0.01), delta=0.5)
        self.assertGreater(plate, 0.5)

    def test_the_shares_add_up_with_a_box_a_plate_and_a_heatsink(self):
        """Rise = own way + board of each part + copper + plate + air of the box. Each net power counts: P less what the heatsink takes."""
        for more, what in (({"box": 0.06}, "box"), ({"plate": 5, "plate_h": 200}, "plate"), ({"plate": 60, "plate_side": "top", "box": 0.03}, "plate"), ({}, "")):
            with mock.patch.multiple(heat_shares, MAX_PARTS=99, MIN_BUDGET=60.0):  # U2 with its heatsink is not one of the 12 hottest parts
                _, r = self.run_study({"cell": 2, **more, "parts": {"U1": {"power": 2, "jb": 10}, "U2": {"power": 0.3, "jb": 20, "jct": 3, "sink": 5}, "Q1": {"power": 0.4, "ja": 150}}})
            shared = [p for p in r.parts.values() if p.shares]
            self.assertIn("U1", [p.ref for p in shared])
            self.assertIn("U2", [p.ref for p in shared])
            for p in shared:
                found = sum(s["kelvin"] for s in p.shares)
                self.assertAlmostEqual(found, p.high - r.ambient, delta=0.02 + 0.01 * abs(p.high - r.ambient), msg="%s %s" % (p.ref, more))
            own = {s["ref"] or s["what"]: s["kelvin"] for s in r.parts["U1"].shares}
            if what:
                self.assertIn(what, own)
            if "box" in own:
                self.assertAlmostEqual(own["box"], r.inside - r.ambient, places=9)
            if more.get("plate") == 5:
                self.assertLess(own["plate"], 0)
            if not more:  # the heatsink of the small U2 also takes heat of U1 out of the board
                self.assertGreater(r.parts["U2"].sink_power, 0.3)
                self.assertLess(own["U2"], 0)

    def test_an_assumed_number_keeps_a_check_from_passing(self):
        typed = {"cell": 2, "traces": False, "plate": 20, "plate_h": 500, "box": 0.06, "box_u": 5}
        sink = {"power": 1, "jb": 10, "jct": 5, "sink": 10}
        for change, own, why in (({}, {"rcs": 0.3}, ""), ({"plate_h": None}, {"rcs": 0.3}, "assumed gap to the cold plate"), ({"box_u": None}, {"rcs": 0.3}, "assumed wall of the box"), ({}, {}, "assumed case to heatsink")):
            p, r = self.run_study({**typed, **change, "parts": {"U1": {**sink, **own}}})
            row = heat_checks.judge_heat(p, r, {"heat": "U1", "max": 120})
            self.assertEqual((row["status"], why in row["text"]), ("unverified" if why else "pass", True), row)
        _, r = self.run_study({"cell": 2, "traces": False, "parts": {"U1": sink}})
        self.assertEqual(r.assumed, {"U1": ["assumed case to heatsink"]})

    def test_a_box_that_is_too_small_is_too_hot(self):
        _, r = self.run_study({"cell": 2, "box": 0.001, "parts": {"U1": {"power": 5, "jb": 10}}})
        self.assertEqual(r.state, "too hot")

    def test_a_box_above_the_ceiling_never_passes_a_check(self):
        """By hand: 27 + 0.82 W / (0.3 W/m2K x 0.01 m2) = 302 degC inside. The numbers are for 250 degC then, so they are too low."""
        for limit, status in ((125, "fail"), (400, "unverified")):
            p, r = self.run_study({"cell": 2, "traces": False, "box": 0.01, "box_u": 0.3, "parts": {"U1": {"power": 0.8, "jb": 10, "limit": limit}}})
            self.assertEqual((r.state, r.inside), ("too hot", 250.0))
            self.assertGreater(r.parts["U1"].high, 250)
            self.assertEqual(heat_checks.judge_heat(p, r, {"heat": "U1"})["status"], status)
            self.assertIn("the air in the box gets hotter than here", r.doubts)
            self.assertFalse([x.ref for x in r.parts.values() if x.shares])

    def test_a_cold_plate_keeps_an_insulated_box_below_the_ceiling(self):
        """The first guess is far above 250 degC, but the plate takes the heat as soon as the air gets warm. A search by halves gave 46.5 and 23.1 degC."""
        for more, u1, air, part in (({"plate": 40, "plate_h": 1000, "box": 0.01, "box_u": 0.2}, {"power": 3, "jb": 1}, 46.5, 106.5),
                                    ({"plate": 20, "box": 0.0005, "box_u": 5.5}, {"power": 1, "jb": 10}, 23.1, 51.4)):
            p = self.project({"cell": 2, "traces": False, **more, "parts": {"U1": u1}})
            study = HeatStudy(self.sim, p)
            r = study.run()
            self.assertEqual(r.state, "settled")
            self.assertAlmostEqual(r.inside, air, delta=0.5)
            self.assertAlmostEqual(r.parts["U1"].high, part, delta=0.5)
            self.assertAlmostEqual((r.inside - r.ambient) * more["box_u"] * more["box"], study.cooling._into_air(r), delta=0.005)  # W through the wall
            self.assertGreaterEqual(r.inside, min(more["plate"], r.ambient))

    def test_a_box_colder_than_the_ambient_has_its_share(self):
        _, r = self.run_study({"cell": 2, "traces": False, "plate": 5, "air": 1, "box": 0.02, "parts": {"U1": {"power": 1, "jb": 10, "jct": 5, "sink": 10}}})
        u1 = r.parts["U1"]
        self.assertLess(r.inside, r.ambient - 3)
        self.assertAlmostEqual(sum(s["kelvin"] for s in u1.shares), u1.high - r.ambient, delta=0.05)
        self.assertLess(next(s["kelvin"] for s in u1.shares if s.get("what") == "box"), -3)

    def test_a_box_that_does_not_settle_says_so(self):
        with mock.patch.object(cooling, "BOX_TURNS", 1):
            p, r = self.run_study({"cell": 2, "traces": False, "box": 0.06, "box_u": 5, "parts": {"U1": {"power": 1, "jb": 10, "limit": 150}}})
        self.assertEqual(r.state, "not settled")
        self.assertIn("The air in the box did not settle.", r.notes)
        self.assertEqual(heat_checks.judge_heat(p, r, {"heat": "U1"})["status"], "unverified")

    def test_a_circuit_that_fails_in_hot_air_ends_the_search(self):
        study = HeatStudy(self.sim, self.project({"cell": 2, "box": 0.01, "box_u": 0.3}))
        seen = []

        def once():
            seen.append(study.ambient)
            if study.ambient > 100:
                raise EngineError("ngspice did not find an operating point")
            return HeatResult("settled", {"U1": PartHeat("U1", 0.8, "typed")}, study.ambient)

        r = study.cooling.enclose(once, 250.0)
        self.assertEqual((r.state, r.inside), ("too hot", max(t for t in seen if t <= 100)))
        self.assertLessEqual(len(seen), cooling.BOX_TURNS)
        self.assertTrue(r.doubts)
        with self.assertRaises(EngineError):
            study.cooling.enclose(mock.Mock(side_effect=EngineError("no")), 250.0)
        with self.assertRaises(Cancelled):
            study.cooling.enclose(mock.Mock(side_effect=Cancelled("cancelled")), 250.0)

    def test_a_weak_cold_plate_does_not_hide_a_box_that_is_too_hot(self):
        """The heat grows faster than the wall takes it, so no air settles. Steps of 20 K ended at 220 degC with "not settled"."""
        study = HeatStudy(self.sim, self.project({"cell": 2, "plate": 40, "box": 0.00056, "box_u": 12}))
        with mock.patch.object(study.cooling, "_into_air", side_effect=lambda _r: 5 + 0.1 * study.ambient):
            r = study.cooling.enclose(lambda: HeatResult("settled", {"U1": PartHeat("U1", 5.0, "typed")}, study.ambient), 250.0)
        self.assertEqual((r.state, r.inside), ("too hot", 250.0))

    def test_the_loss_of_the_copper_goes_into_the_box(self):
        study = HeatStudy(self.sim, self.project({"cell": 2, "box": 0.01}))
        study.solved_loss = {(0, 1.0, 1.0): 0.25, (0, 2.0, 1.0): 0.5}
        found = SimpleNamespace(parts={"U1": PartHeat("U1", 2.0, "typed"), "U2": PartHeat("U2")}, grid=object(), field=object())
        self.assertAlmostEqual(study.cooling._into_air(found), 2.75)

    def test_a_comparison_and_a_search_say_what_the_cooling_assumed(self):
        p = self.project({"cell": 2, "traces": False, "plate": 20, "box": 0.02, "parts": {"U1": {"power": 1, "jb": 10, "jct": 5, "sink": 10}}})
        both = heat_compare.compare(self.sim, p, p).notes
        found = heat_reach.reach(self.sim, p, "ambient", high=60)["notes"]
        for notes in (both, found):
            for text in ("plate", "Sealed box", "case to heatsink"):
                self.assertTrue([n for n in notes if "(assumed)" in n and text in n], (text, notes))
            self.assertEqual(len(notes), len(set(notes)))

    def test_without_the_new_keys_nothing_changes(self):
        p, r = self.run_study({"cell": 2, "traces": False, "parts": {"U1": {"power": 1, "jb": 10}}})
        watts = {ref: x.power for ref, x in r.parts.items() if x.board is not None and x.power}
        h = thermal.h_air(r.ambient, c=1.42)
        direct = thermal.solve(r.grid.problem(watts, WAY), h, h)
        for one, two in zip(r.field.rise, direct.rise):
            for a, b in zip(one, two):
                self.assertAlmostEqual(a, b, delta=0.02)
        self.assertEqual((r.inside, [x.sink_power for x in r.parts.values() if x.sink_power is not None]), (None, []))
        self.assertEqual(r.parts["U1"].basis, "RthJB typed")
        answer = r.answer()  # a page or a script gets the same keys as without cooling
        self.assertNotIn("inside", answer)
        self.assertFalse([row for row in answer["parts"] if "sink_power" in row])

    def test_the_command(self):
        p = self.project({})
        p.set_bench(dict(p.bench, heat={"parts": {"U1": {"jct": 5}}}))  # on disk, for the command
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["heat", str(p.folder), "--cell", "2", "--power", "U1=1", "--sink", "U1=10", "--air", "2", "--box", "0.06", "--plate", "20", "--plate-side", "top"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("Air in the box:", out.getvalue())
        self.assertIn("heatsink takes", out.getvalue())
        for text in ("Air at 2 m/s", "on the top face", "U1: heatsink 10 K/W"):
            self.assertIn(text, err.getvalue())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(["heat", str(p.folder), "--air", "50"]), 2)
        self.assertIn("air must be between", err.getvalue())
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(["heat", str(p.folder), "--sink", "U1"]), 2)
        self.assertIn("--sink needs REF=K/W", err.getvalue())

    def test_the_comparison_cools_both_boards_with_the_same_options(self):
        p = self.project({"cell": 2, "traces": False, "parts": {"U1": {"power": 1, "jb": 10, "jct": 5}}})
        p.set_bench(p.bench)  # on disk, for the command
        other = p.folder.parent / "other"
        shutil.copytree(str(p.folder), str(other))

        def u1(*more):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                main(["heat-compare", str(p.folder), "--with", str(other), "--json", *more])
            return next(r for r in json.loads(out.getvalue())["rows"] if r["ref"] == "U1")

        still, cooled = u1(), u1("--air", "3", "--sink", "U1=10")
        self.assertLess(cooled["high_b"], still["high_b"] - 5)
        self.assertAlmostEqual(cooled["change"], 0, places=6)
        self.assertLess(u1("--air", "3", "--own-bench")["change"], -5)  # only the present board has the moving air


if __name__ == "__main__":
    unittest.main()
