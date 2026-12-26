"""Tests for kispice.sim.heat_reach and kispice.features.heat_reach."""

import contextlib
import copy
import io
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice.__main__ import main
from kispice.features.heat_reach import HeatReach, summary_line
from kispice.ngspice.engine import Cancelled
from kispice.parts.model import Param
from kispice.project import Project
from kispice.sim.analysis import Simulator
from kispice.sim.heat import HeatResult, PartHeat
from kispice.sim.heat_reach import _bisect, _describe_target, _search_param, _Trial, reach
from kispice.terminal import FAIL, PASS, UNVERIFIED

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()


def _make_bare_project(cleanup, heat, analysis=None, loads=None):
    """Copy the example project without its .kicad_pcb file."""
    folder = Path(tempfile.mkdtemp())
    cleanup(shutil.rmtree, str(folder), True)
    dst = folder / "b"
    shutil.copytree(str(EXAMPLE), str(dst))
    for pcb in dst.glob("*.kicad_pcb"):
        pcb.unlink()
    p = Project(dst)
    new = copy.deepcopy(p.bench)
    new["heat"] = heat
    new["analysis"] = analysis or {"type": "op"}
    if loads is not None:
        new["loads"] = loads
    p.set_bench(new, save=True)
    return p, dst


def _fake_result(ambient, temp, limit=125.0, state="settled", ref="U1", typical=False, unknown=(), blind=()):
    part = PartHeat(
        ref=ref,
        power=0.5,
        source="typed",
        high=temp,
        low=temp,
        board=None,
        how="junction",
        basis="RthJA typed",
        typical=False,
        limit=limit,
        limit_typical=typical,
        state="runaway" if state == "runaway" else ("too hot" if temp is not None and temp > limit else "ok"),
    )
    return HeatResult(state, {ref: part}, ambient, unknown=list(unknown), blind=list(blind))


@unittest.skipUnless(KICAD, "KiCad is not installed")
class ReachReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sim = Simulator()

    @classmethod
    def tearDownClass(cls):
        cls.sim.close()

    def test_ambient_typed_power_and_rthja(self):
        # T = ambient + P * RthJA
        # Highest ambient = limit - margin - P * RthJA = 125 - 10 - 0.5 * 60 = 85 degC.
        power, ja, limit, margin = 0.5, 60.0, 125.0, 10.0
        expected = limit - margin - power * ja
        p, _ = _make_bare_project(self.addCleanup, {
            "ambient": 25.0,
            "parts": {"U1": {"power": power, "ja": ja, "limit": limit}},
        })
        saved_disk = p.bench_path.read_text(encoding="utf-8")
        saved_mem = copy.deepcopy(p.bench)

        answer = reach(self.sim, p, "ambient", margin=margin)

        self.assertEqual(p.bench, saved_mem)
        self.assertEqual(p.bench_path.read_text(encoding="utf-8"), saved_disk)
        self.assertEqual(answer["what"], "ambient")
        self.assertEqual(answer["unit"], "degC")
        self.assertEqual(answer["start"], 25.0)
        self.assertTrue(answer["good"])
        self.assertLessEqual(len(answer["trials"]), 10)
        self.assertIsNotNone(answer["value"])
        self.assertIsNotNone(answer["first_bad"])
        self.assertAlmostEqual(answer["value"], expected, delta=1.0)
        self.assertLessEqual(answer["first_bad"] - answer["value"], 1.0 + 1e-9)
        self.assertEqual(answer["limits_by"]["ref"], "U1")
        self.assertFalse(answer["limits_by"]["typical"])
        self.assertTrue(any("one direction" in n.lower() for n in answer["notes"]))

    def test_ambient_already_too_hot(self):
        # T(110) = 110 + 0.5 * 60 = 140 > 125 degC -> present bench is not good.
        # Highest good ambient = 125 - 0 - 0.5 * 60 = 95 degC.
        p, _ = _make_bare_project(self.addCleanup, {
            "ambient": 110.0,
            "parts": {"U1": {"power": 0.5, "ja": 60.0, "limit": 125.0}},
        })
        saved_disk = p.bench_path.read_text(encoding="utf-8")
        saved_mem = copy.deepcopy(p.bench)

        answer = reach(self.sim, p, "ambient", margin=0.0)

        self.assertEqual(p.bench, saved_mem)
        self.assertEqual(p.bench_path.read_text(encoding="utf-8"), saved_disk)
        self.assertFalse(answer["good"])
        self.assertIsNotNone(answer["value"])
        self.assertAlmostEqual(answer["value"], 95.0, delta=1.0)
        self.assertTrue(any("not good" in n.lower() for n in answer["notes"]))

    def test_resistor_load_power_depends_on_value(self):
        # Bench resistor LOAD1 across +5V heats U1 (linear regulator).
        # Lower ohms -> higher current -> higher P(U1) -> hotter U1.
        loads = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "", "ohms": 200.0, "on": True}]
        p, _ = _make_bare_project(
            self.addCleanup,
            {"ambient": 25.0, "parts": {"U1": {"ja": 50.0, "limit": 60.0}}},
            loads=loads,
        )
        saved_disk = p.bench_path.read_text(encoding="utf-8")
        saved_mem = copy.deepcopy(p.bench)

        answer = reach(self.sim, p, "LOAD1.ohms", low=5.0, high=1000.0)

        self.assertEqual(p.bench, saved_mem)
        self.assertEqual(p.bench_path.read_text(encoding="utf-8"), saved_disk)
        self.assertEqual(answer["what"], "LOAD1.ohms")
        self.assertEqual(answer["unit"], "ohm")
        self.assertTrue(answer["good"])
        self.assertLessEqual(len(answer["trials"]), 16)
        self.assertIsNotNone(answer["value"])
        self.assertIsNotNone(answer["first_bad"])
        self.assertLess(answer["value"], 200.0)
        self.assertLess(answer["first_bad"], answer["value"])
        self.assertLessEqual(abs(answer["value"] - answer["first_bad"]) / answer["value"], 0.01 + 1e-6)
        self.assertEqual(answer["limits_by"]["ref"], "U1")
        good_trial = next(t for t in answer["trials"] if t["value"] == answer["value"])
        bad_trial = next(t for t in answer["trials"] if t["value"] == answer["first_bad"])
        self.assertLessEqual(good_trial["temperature"], 60.0)
        self.assertGreater(bad_trial["temperature"], 60.0)

    def test_cli_output_and_exit_codes(self):
        # Case 1: already too hot -> FAIL (1)
        _, dst_bad = _make_bare_project(self.addCleanup, {
            "ambient": 110.0,
            "parts": {"U1": {"power": 0.5, "ja": 60.0, "limit": 125.0}},
        })
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["heat-reach", str(dst_bad)])
        self.assertEqual(code, FAIL)
        self.assertIn("not good", out.getvalue().lower())
        self.assertIn("U1", out.getvalue())

        # Case 2: good start, typical limit -> UNVERIFIED (3)
        _, dst_typ = _make_bare_project(self.addCleanup, {
            "ambient": 25.0,
            "parts": {"U1": {"power": 0.5, "ja": 60.0}},
        })
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["heat-reach", str(dst_typ)])
        self.assertEqual(code, UNVERIFIED)
        self.assertIn("typical", out.getvalue().lower())
        self.assertIn("Value", out.getvalue())

        # Case 3: JSON output keeps the saved bench untouched
        bench_path = dst_typ / "sensor-board.kispice.json"
        before = bench_path.read_text(encoding="utf-8")
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main(["heat-reach", str(dst_typ), "--json"])
        data = json.loads(out.getvalue())
        self.assertEqual(data["what"], "ambient")
        self.assertEqual(bench_path.read_text(encoding="utf-8"), before)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class ReachMocked(unittest.TestCase):
    def _project(self, loads=None, heat=None):
        p, _ = _make_bare_project(
            self.addCleanup,
            heat or {"ambient": 25.0, "parts": {"U1": {"power": 0.5, "ja": 60.0, "limit": 125.0}}},
            loads=loads,
        )
        return p

    def test_both_directions_good(self):
        loads = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "", "ohms": 100.0, "on": True}]
        p = self._project(loads=loads)

        def fake_work_out(_sim, clone, _progress=None, _cancel=None, **_kw):
            ohms = float(clone.bench["loads"][0]["ohms"])
            # Peak heating is 50 degC, well below 125 degC across 10..1000 ohm.
            return _fake_result(25.0, 40.0 + 10.0 / (ohms / 100.0 + 1.0), limit=125.0)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=fake_work_out):
            answer = reach(None, p, "LOAD1.ohms", low=10.0, high=1000.0)

        self.assertTrue(answer["good"])
        self.assertIsNone(answer["value"])
        self.assertIsNone(answer["first_bad"])
        self.assertIsNone(answer["limits_by"])
        self.assertTrue(answer["complete"])
        self.assertTrue(any("both directions stay good" in n.lower() for n in answer["notes"]))
        self.assertLessEqual(len(answer["trials"]), 16)

    def test_not_settled_and_runaway_are_not_good(self):
        p = self._project()

        def not_settled(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            state = "settled" if amb <= 50.0 else "not settled"
            return _fake_result(amb, amb + 20.0, limit=125.0, state=state)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=not_settled):
            answer = reach(None, p, "ambient")

        self.assertTrue(answer["good"])
        self.assertAlmostEqual(answer["value"], 50.0, delta=1.0)
        self.assertEqual(next(t for t in answer["trials"] if t["value"] == answer["first_bad"])["state"], "not settled")

        def runaway(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            state = "settled" if amb <= 60.0 else "runaway"
            return _fake_result(amb, None if state == "runaway" else amb + 20.0, limit=125.0, state=state)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=runaway):
            answer = reach(None, p, "ambient")

        self.assertTrue(answer["good"])
        self.assertAlmostEqual(answer["value"], 60.0, delta=1.0)
        self.assertEqual(next(t for t in answer["trials"] if t["value"] == answer["first_bad"])["state"], "runaway")

    def test_complete_false_when_unknown_or_blind(self):
        p = self._project()

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=lambda _s, c, _p=None, _c=None, **_kw: _fake_result(float(c.bench["heat"]["ambient"]), float(c.bench["heat"]["ambient"]) + 30.0, unknown=["Q1"])):
            answer = reach(None, p, "ambient")
        self.assertFalse(answer["complete"])

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=lambda _s, c, _p=None, _c=None, **_kw: _fake_result(float(c.bench["heat"]["ambient"]), float(c.bench["heat"]["ambient"]) + 30.0, blind=["Q2"])):
            answer = reach(None, p, "ambient")
        self.assertFalse(answer["complete"])

    def test_cancel_stops_search(self):
        p = self._project()
        cancel = threading.Event()
        calls = []

        def slow_work_out(_sim, clone, _progress=None, _cancel=None, **_kw):
            calls.append(float(clone.bench["heat"]["ambient"]))
            cancel.set()
            return _fake_result(float(clone.bench["heat"]["ambient"]), float(clone.bench["heat"]["ambient"]) + 30.0)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=slow_work_out):
            with self.assertRaises(Cancelled):
                reach(None, p, "ambient", cancel=cancel)
        self.assertEqual(len(calls), 1)

    def test_cli_pass_exit_code_and_summary(self):
        _, dst = _make_bare_project(self.addCleanup, {
            "ambient": 25.0,
            "parts": {"U1": {"power": 0.5, "ja": 60.0, "limit": 125.0}},
        })

        def clean_work_out(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            return _fake_result(amb, amb + 30.0, limit=125.0, typical=False)

        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=clean_work_out), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["heat-reach", str(dst)])
        self.assertEqual(code, PASS)
        self.assertIn("95 degC", out.getvalue())

        line = summary_line({
            "what": "ambient",
            "unit": "degC",
            "start": 25.0,
            "value": 63.0,
            "first_bad": 64.0,
            "good": True,
            "limits_by": {"ref": "Q1", "temperature": 151.0, "limit": 150.0, "typical": True},
        })
        self.assertEqual(line, "All parts stay below their limits up to 63 degC ambient. Q1 is the first at its limit (150 degC typical).")

    def test_b1_direction_from_first_bad(self):
        amb_line = summary_line({
            "what": "ambient",
            "unit": "degC",
            "start": 110.0,
            "value": 95.0,
            "first_bad": 96.0,
            "good": False,
            "limits_by": {"ref": "U1", "temperature": 126.0, "limit": 125.0, "typical": False},
        })
        self.assertIn("up to 95 degC ambient", amb_line)
        self.assertNotIn("down to", amb_line)

        param_line = summary_line({
            "what": "LOAD1.ohms",
            "unit": "ohm",
            "start": 10.0,
            "value": 40.1,
            "first_bad": 39.7,
            "good": False,
            "limits_by": {"ref": "U1", "temperature": 126.0, "limit": 125.0, "typical": False},
        })
        self.assertIn("down to 40.1", param_line)
        self.assertNotIn("up to", param_line)

    def test_b2_small_values_use_relative_tolerance(self):
        loads = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "", "ohms": 1e-10, "on": True}]
        p = self._project(loads=loads)

        def small_work_out(_sim, clone, _progress=None, _cancel=None, **_kw):
            val = float(clone.bench["loads"][0]["ohms"])
            temp = 130.0 if val < 1.33e-11 else 50.0
            return _fake_result(25.0, temp, limit=125.0)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=small_work_out):
            answer = reach(None, p, "LOAD1.ohms", low=1e-12, high=1e-8)

        self.assertNotEqual(answer["end"], "all_good")
        self.assertIsNotNone(answer["value"])
        self.assertIsNotNone(answer["first_bad"])
        self.assertGreaterEqual(answer["value"], 1.33e-11)
        self.assertLess(answer["first_bad"], 1.33e-11)
        self.assertTrue(any(t["value"] < 9e-11 for t in answer["trials"]))

    def test_b3_all_good_and_stopped_are_distinct(self):
        loads_zero = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "", "ohms": 0.0, "on": True}]
        p_zero = self._project(loads=loads_zero)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=lambda _s, c, _p=None, _c=None, **_kw: _fake_result(25.0, 34.0, limit=125.0)):
            all_good = reach(None, p_zero, "LOAD1.ohms", low=0.0, high=1.0)

        self.assertEqual(all_good["end"], "all_good")
        self.assertFalse(all_good["stopped"])
        self.assertIsNone(all_good["value"])
        self.assertIsNone(all_good["first_bad"])
        self.assertIn("across the whole range", summary_line(all_good))

        loads_neg = [{"id": "LOAD1", "type": "r", "plus": "+5V", "minus": "", "ohms": -0.001, "on": True}]
        p_neg = self._project(loads=loads_neg)

        def linear_border(_sim, clone, _progress=None, _cancel=None, **_kw):
            val = float(clone.bench["loads"][0]["ohms"])
            temp = 40.0 + 10.0 * val  # crosses 115 degC at val = 7.5
            return _fake_result(25.0, temp, limit=115.0)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=linear_border):
            stopped = reach(None, p_neg, "LOAD1.ohms", low=-10.0, high=10.0)

        self.assertEqual(stopped["end"], "stopped")
        self.assertTrue(stopped["stopped"])
        self.assertIsNone(stopped["first_bad"])
        self.assertGreater(stopped["value"], 0.5)
        self.assertIn("Stopped", summary_line(stopped))
        self.assertTrue(any("Stopped" in n for n in stopped["notes"]))

    def test_b4_incomplete_sentence_and_notes_name_parts(self):
        p = self._project()

        def blind_work_out(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            return _fake_result(amb, amb + 30.0, limit=125.0, blind=["Q1"])

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=blind_work_out):
            answer = reach(None, p, "ambient")

        self.assertFalse(answer["complete"])
        line = summary_line(answer)
        self.assertTrue(line.startswith("Not complete:"))
        self.assertTrue(any("Q1" in n for n in answer["notes"]))

    def test_b5_typical_limit_returns_unverified_when_nothing_limits(self):
        _, dst = _make_bare_project(self.addCleanup, {
            "ambient": 25.0,
            "parts": {"U1": {"power": 0.5, "ja": 60.0}},
        })

        def typical_all_good(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            return _fake_result(amb, 40.0, limit=125.0, typical=True)

        out = io.StringIO()
        err = io.StringIO()
        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=typical_all_good), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["heat-reach", str(dst), "--json"])
        data = json.loads(out.getvalue())
        self.assertIsNone(data["limits_by"])
        self.assertTrue(all(t["typical"] for t in data["trials"]))
        self.assertEqual(code, UNVERIFIED)

    def test_b6_raising_trial_records_error_and_continues(self):
        p = self._project()

        def fail_above_60(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            if amb > 60.0:
                raise ValueError("solver blew up")
            # Low temp at start makes the first ambient jump land at 67.5 > 60.
            temp = 10.0 if amb == 25.0 else amb + 6.5
            return _fake_result(amb, temp, limit=52.5)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=fail_above_60):
            answer = reach(None, p, "ambient")

        self.assertTrue(answer["good"])
        self.assertIsNotNone(answer["value"])
        self.assertLessEqual(answer["value"], 46.5)
        self.assertGreaterEqual(answer["value"], 45.0)
        self.assertTrue(any(t["state"] == "error" for t in answer["trials"]))
        self.assertTrue(any("solver blew up" in n for n in answer["notes"]))
        self.assertFalse(answer["complete"])
        self.assertTrue(summary_line(answer).startswith("Not complete: "))

    def test_a_bench_that_cannot_be_studied_is_an_error(self):
        """The first trial is the bench as it is. When it fails, no temperature limit was looked for."""
        p = self._project(heat={"ambient": 25.0, "parts": {"U1": {"power": "2*nothing", "ja": 60.0, "limit": 125.0}}})
        with self.assertRaisesRegex(ValueError, "nothing"):
            reach(None, p, "ambient")
        with self.assertRaises(ValueError) as ctx:
            reach(None, p, "NOPE")
        self.assertIn("Unknown name 'NOPE'", str(ctx.exception))
        self.assertIn("ambient", str(ctx.exception))

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=ValueError("solver blew up")), self.assertRaisesRegex(ValueError, "blew up"):
            reach(None, p, "ambient")

    def test_an_ambient_without_a_limit_says_so(self):
        p = self._project()
        for start, high in ((25.0, 60.0), (60.0, 60.0)):
            p.bench["heat"]["ambient"] = start
            with mock.patch("kispice.sim.heat_reach.work_out", side_effect=lambda _s, clone, _p=None, _c=None, **_kw: _fake_result(float(clone.bench["heat"]["ambient"]), float(clone.bench["heat"]["ambient"]) + 5.0)):
                answer = reach(None, p, "ambient", high=high)
            self.assertEqual((answer["end"], answer["value"], answer["first_bad"]), ("all_good", 60.0, None))
            self.assertEqual(summary_line(answer), "All parts stay below their limits up to 60 degC ambient, the end of the range. No limit was found.")

    def test_a_start_outside_of_the_range_is_an_error(self):
        p = self._project()
        p.bench["heat"]["ambient"] = 100.0
        with self.assertRaisesRegex(ValueError, "100 degC.* outside of the range 20 degC to 80 degC"):
            reach(None, p, "ambient", low=20, high=80)
        p.bench["heat"]["ambient"] = -10.0
        with self.assertRaisesRegex(ValueError, "-10 degC.* outside of the range 20 degC to 80 degC"):
            reach(None, p, "ambient", low=20, high=80)
        with self.assertRaisesRegex(ValueError, "the value of temp now .* is outside of the range"):
            reach(None, p, "temp", low=200, high=300)

    def test_the_usual_range_includes_the_present_value(self):
        p = self._project()
        p.bench["heat"]["ambient"] = 210.0
        self.assertEqual(_describe_target(p.bench, p.models, "ambient", None, None)[3:], (-55.0, 210.0))
        self.assertEqual(_describe_target(p.bench, p.models, "ambient", None, 220.0)[3:], (-55.0, 220.0))
        model = SimpleNamespace(params={"ESR": Param(0.01, "ohm", low=0.0, high=1.0, log=False)})
        for now, wanted in ((0.5, (0.0, 1.0)), (2.0, (0.0, 2.0)), (-3.0, (-3.0, 1.0))):
            with self.subTest(now), mock.patch("kispice.sim.heat_reach.benchmod.get_value", return_value=now):
                self.assertEqual(_describe_target(p.bench, {"C1": model}, "C1.ESR", None, None)[3:], wanted)
        with mock.patch("kispice.sim.heat_reach.benchmod.get_value", return_value=2.0), self.assertRaisesRegex(ValueError, "outside of the range"):
            _describe_target(p.bench, {"C1": model}, "C1.ESR", None, 1.0)

    def test_a_range_with_very_large_numbers_ends(self):
        self.assertAlmostEqual(_bisect(1e160, 1e200, True) / 1e180, 1.0)
        tried = []

        def good(value):
            tried.append(value)
            return _Trial(value, True, "ok", None, None, None, False, 1.0, True) if len(tried) < 40 else None
        _search_param(good, 1.0, 1e-300, 1e300, True, [])
        self.assertEqual((min(tried), max(tried)), (1e-300, 1e300))

    def test_b7_single_snapshot_ignores_live_bench_mutation(self):
        p = self._project()
        seen_powers = []

        def mutate_after_first(_sim, clone, _progress=None, _cancel=None, **_kw):
            amb = float(clone.bench["heat"]["ambient"])
            power = float(clone.bench["heat"]["parts"]["U1"]["power"])
            seen_powers.append(power)
            if len(seen_powers) == 1:
                p.bench["heat"]["parts"]["U1"]["power"] = 1.0
            return _fake_result(amb, amb + power * 60.0, limit=125.0)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=mutate_after_first):
            reach(None, p, "ambient")

        self.assertGreater(len(seen_powers), 1)
        self.assertEqual(set(seen_powers), {0.5})


if __name__ == "__main__":
    unittest.main()
