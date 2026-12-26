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
from unittest import mock

from tests import ngrun
from kispice.__main__ import main
from kispice.features.heat_reach import HeatReach, summary_line
from kispice.ngspice.engine import Cancelled
from kispice.project import Project
from kispice.sim.analysis import Simulator
from kispice.sim.heat import HeatResult, PartHeat
from kispice.sim.heat_reach import reach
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

        def fake_work_out(_sim, clone, _progress=None, _cancel=None):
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

        def not_settled(_sim, clone, _progress=None, _cancel=None):
            amb = float(clone.bench["heat"]["ambient"])
            state = "settled" if amb <= 50.0 else "not settled"
            return _fake_result(amb, amb + 20.0, limit=125.0, state=state)

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=not_settled):
            answer = reach(None, p, "ambient")

        self.assertTrue(answer["good"])
        self.assertAlmostEqual(answer["value"], 50.0, delta=1.0)
        self.assertEqual(next(t for t in answer["trials"] if t["value"] == answer["first_bad"])["state"], "not settled")

        def runaway(_sim, clone, _progress=None, _cancel=None):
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

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=lambda _s, c, _p=None, _c=None: _fake_result(float(c.bench["heat"]["ambient"]), float(c.bench["heat"]["ambient"]) + 30.0, unknown=["Q1"])):
            answer = reach(None, p, "ambient")
        self.assertFalse(answer["complete"])

        with mock.patch("kispice.sim.heat_reach.work_out", side_effect=lambda _s, c, _p=None, _c=None: _fake_result(float(c.bench["heat"]["ambient"]), float(c.bench["heat"]["ambient"]) + 30.0, blind=["Q2"])):
            answer = reach(None, p, "ambient")
        self.assertFalse(answer["complete"])

    def test_cancel_stops_search(self):
        p = self._project()
        cancel = threading.Event()
        calls = []

        def slow_work_out(_sim, clone, _progress=None, _cancel=None):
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

        def clean_work_out(_sim, clone, _progress=None, _cancel=None):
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


if __name__ == "__main__":
    unittest.main()
