"""Temperature checks: format validation, physics, status rules, CLI/JUnit, exit codes and resistor derating."""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import os
import shutil
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import __main__ as cli
from kispice import bench as benchmod
from kispice.expr import Wave
from kispice.ngspice.engine import Cancelled
from kispice.parts.model import Model
from kispice.project import Project
from kispice.session import Session
from kispice.sim import checks as checksmod
from kispice.sim import heat as heatmod
from kispice.sim import heat_checks
from kispice.sim.analysis import Simulator
from kispice.terminal import ERROR, FAIL, PASS, UNVERIFIED
from tests import ngrun

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()


def _copy_example(folder: Path, with_board: bool = True) -> None:
    pattern = "*.kicad_*" if with_board else "*.kicad_sch"
    for f in EXAMPLE.glob(pattern):
        shutil.copy(str(f), str(folder))
    if not with_board:
        for f in EXAMPLE.glob("*.kicad_pro"):
            shutil.copy(str(f), str(folder))


def _part(ref: str, high=None, limit=125.0, source="typed", typical=False, limit_typical=False,
          blind=False, top=None, state="ok", power=1.0) -> heatmod.PartHeat:
    return heatmod.PartHeat(
        ref=ref, power=power, source=source, high=high, low=high, top=top,
        limit=limit, limit_typical=limit_typical, typical=typical, blind=blind, state=state,
    )


def _fake_project(bench=None, components=None, models=None) -> SimpleNamespace:
    b = benchmod.normalize(bench or {})
    comps = components or {}
    mdls = models or {}
    design = SimpleNamespace(components=comps, nets={}, ground="GND", resolve_net=lambda n: n, find_pin=lambda n: None)
    return SimpleNamespace(bench=b, design=design, models=mdls, lock=threading.RLock(), name="demo")


class BenchFormat(unittest.TestCase):
    def test_valid_heat_checks(self) -> None:
        raw = {
            "vars": [{"name": "M", "value": 15}],
            "checks": [
                {"name": "Temperatures", "heat": "*", "margin": 20},
                {"name": "Q1", "heat": "Q1", "max": 110, "margin": 0, "analysis": {"type": "tran", "stop": "5m"}},
                {"name": "Q2", "heat": "Q2", "max": "{100+M}", "margin": "{M}"},
                {"name": "5 V rail", "expr": "V(+5V)", "min": 4.8, "max": 5.2},
            ],
        }
        norm = benchmod.normalize(raw)
        self.assertEqual(benchmod.check_values(norm), [])
        self.assertEqual(len(norm["checks"]), 4)

    def test_invalid_heat_checks(self) -> None:
        bad = [
            ({"expr": "V(+5V)", "heat": "Q1"}, "both expr and heat"),
            ({"heat": "Q1", "min": 10}, "min"),
            ({"heat": "Q1", "margin": -5}, "margin"),
            ({"heat": "Q1", "margin": "-1"}, "margin"),
            ({"expr": "V(+5V)", "margin": 5}, "margin"),
            ({"heat": ""}, "heat"),
            ({"heat": 123}, "heat"),
            ({"heat": "Q1", "max": True}, "max"),
            ({"heat": "Q1", "margin": True}, "margin"),
            ({"heat": "Q1", "analysis": {"type": "bad"}}, "analysis"),
        ]
        for check, word in bad:
            with self.assertRaises(benchmod.BenchError, msg=repr(check)) as ctx:
                benchmod.normalize({"checks": [check]})
            self.assertIn(word, str(ctx.exception).lower(), repr(check))

    def test_check_values_reports_bad_expressions_and_negative_var_margin(self) -> None:
        raw = {
            "vars": [{"name": "M", "value": 10}],
            "checks": [
                {"name": "Bad max", "heat": "Q1", "max": "{NOPE}"},
                {"name": "Neg margin", "heat": "Q1", "margin": "{-M}"},
            ],
        }
        norm = benchmod.normalize(raw)
        problems = benchmod.check_values(norm)
        self.assertTrue(any("Bad max" in p for p in problems), problems)
        self.assertTrue(any("margin must be 0 or more" in p for p in problems), problems)


class JudgeHeatRules(unittest.TestCase):
    def test_margin_turns_pass_into_fail(self) -> None:
        # T = ambient + P * RthJA = 25 + 1.2 * 50 = 85 degC.
        temp = 25.0 + 1.2 * 50.0
        p = _fake_project()
        res = heatmod.HeatResult("settled", {"Q1": _part("Q1", high=temp, limit=100.0)}, ambient=25.0)
        ok_row = heat_checks.judge_heat(p, res, {"name": "Q1", "heat": "Q1", "max": 100, "margin": 0})
        self.assertEqual(ok_row["status"], "pass")
        self.assertEqual(ok_row["unit"], "degC")
        self.assertEqual(ok_row["expr"], "T(Q1)")
        self.assertEqual(ok_row["heat"], "Q1")
        self.assertAlmostEqual(ok_row["value"], 85.0)
        self.assertAlmostEqual(ok_row["max"], 100.0)
        self.assertIn("docs/HEAT.md", ok_row["text"])
        self.assertIn("accuracy", ok_row["text"].lower())

        fail_row = heat_checks.judge_heat(p, res, {"name": "Q1", "heat": "Q1", "max": 100, "margin": 20})
        self.assertEqual(fail_row["status"], "fail")
        self.assertAlmostEqual(fail_row["value"], 85.0)
        self.assertAlmostEqual(fail_row["max"], 80.0)
        self.assertIn("Q1", fail_row["text"])
        self.assertIn("85.0 degC", fail_row["text"])
        self.assertIn("80.0 degC", fail_row["text"])

    def test_lower_of_max_and_limit_handles_typical_limit(self) -> None:
        p = _fake_project()
        # Typical limit is 150 degC. Typed max 110 is lower -> no typical-limit doubt -> pass.
        res = heatmod.HeatResult("settled", {"Q1": _part("Q1", high=85.0, limit=150.0, limit_typical=True)}, ambient=25.0)
        row_lower = heat_checks.judge_heat(p, res, {"heat": "Q1", "max": 110})
        self.assertEqual(row_lower["status"], "pass")
        self.assertAlmostEqual(row_lower["max"], 110.0)

        # Typed max 200 is higher than typical limit 150 -> uses 150 -> unverified due to typical limit.
        row_higher = heat_checks.judge_heat(p, res, {"heat": "Q1", "max": 200})
        self.assertEqual(row_higher["status"], "unverified")
        self.assertAlmostEqual(row_higher["max"], 150.0)
        self.assertIn("typical limit", row_higher["text"])

    def test_star_finds_worst_part_and_truncates_over_8(self) -> None:
        p = _fake_project()
        parts = {
            "R1": _part("R1", high=70.0, limit=155.0),
            "Q1": _part("Q1", high=108.0, limit=110.0),  # headroom 2 K (worst)
            "U1": _part("U1", high=100.0, limit=125.0),  # headroom 25 K
            "J1": _part("J1", high=None, limit=125.0, source="none"),  # excluded
        }
        res = heatmod.HeatResult("settled", parts, ambient=25.0)
        row = heat_checks.judge_heat(p, res, {"name": "All", "heat": "*"})
        self.assertEqual(row["expr"], "T(all parts)")
        self.assertEqual(row["status"], "pass")
        self.assertAlmostEqual(row["value"], 108.0)
        self.assertAlmostEqual(row["max"], 110.0)

        # 10 parts over limit: worst first, at most 8 named, then "and 2 more".
        many = {f"R{i}": _part(f"R{i}", high=100.0 + i * 2.0, limit=100.0) for i in range(1, 11)}
        row_many = heat_checks.judge_heat(p, heatmod.HeatResult("too hot", many, ambient=25.0), {"name": "Many", "heat": "*"})
        self.assertEqual(row_many["status"], "fail")
        self.assertAlmostEqual(row_many["value"], 120.0)
        self.assertTrue(row_many["text"].startswith("R10 120.0 degC (limit 100.0 degC)"), row_many["text"])
        self.assertIn("R3 106.0 degC", row_many["text"])
        self.assertNotIn("R2 104.0 degC", row_many["text"])
        self.assertIn("and 2 more", row_many["text"])

    def test_top_temperature_beats_high(self) -> None:
        p = _fake_project()
        res = heatmod.HeatResult("settled", {"Q1": _part("Q1", high=90.0, top=118.0, limit=110.0)}, ambient=25.0)
        row = heat_checks.judge_heat(p, res, {"heat": "Q1"})
        self.assertEqual(row["status"], "fail")
        self.assertAlmostEqual(row["value"], 118.0)

    def test_unknown_reference_and_no_temperature_give_error(self) -> None:
        p = _fake_project()
        res = heatmod.HeatResult("settled", {"Q1": _part("Q1", high=80.0)}, ambient=25.0)
        bad = heat_checks.judge_heat(p, res, {"heat": "NOPE"})
        self.assertEqual(bad["status"], "error")
        self.assertIn("NOPE", bad["text"])

        empty_res = heatmod.HeatResult("settled", {"J1": _part("J1", high=None, source="none")}, ambient=25.0)
        no_temp = heat_checks.judge_heat(p, empty_res, {"heat": "*"})
        self.assertEqual(no_temp["status"], "error")
        self.assertIn("no part in scope has a temperature", no_temp["text"])

    def test_runaway_gives_fail(self) -> None:
        p = _fake_project()
        res = heatmod.HeatResult("runaway", {"Q1": _part("Q1", high=None, limit=150.0, state="runaway")}, ambient=25.0)
        row = heat_checks.judge_heat(p, res, {"name": "All", "heat": "*"})
        self.assertEqual(row["status"], "fail")
        self.assertIsNone(row["value"])
        self.assertIn("thermal runaway", row["text"])

    def test_a_board_temperature_is_no_pass_when_the_junction_can_be_above_the_max(self) -> None:
        # The worst package has 500 K/W: 50.8 degC on the board and 0.1 W give up to 100.8 degC. The limit of the part (125) is above that, the max of the check is not.
        p = _fake_project()
        part = _part("F1", high=50.8, power=0.1)
        part.how = "board"
        res = heatmod.HeatResult("settled", {"F1": part}, ambient=40.0)
        for top, status in ((70, "unverified"), (100, "unverified"), (101, "pass"), (45, "fail")):
            row = heat_checks.judge_heat(p, res, {"heat": "F1", "max": top})
            self.assertEqual(row["status"], status, (top, row))
        self.assertIn("no thermal resistance", heat_checks.judge_heat(p, res, {"heat": "F1", "max": 70})["text"])
        part.how = "junction"
        self.assertEqual(heat_checks.judge_heat(p, res, {"heat": "F1", "max": 70})["status"], "pass")
        # Without any temperature the same holds from the ambient, in a box from its air: 40 + 50 and 60 + 50.
        res = heatmod.HeatResult("settled", {"F1": _part("F1", power=0.1), "R1": _part("R1", high=45.0)}, ambient=40.0)
        self.assertEqual([heat_checks.judge_heat(p, res, {"heat": "*", "max": top})["status"] for top in (80, 100)], ["unverified", "pass"])
        res.inside = 60.0
        self.assertEqual(heat_checks.judge_heat(p, res, {"heat": "*", "max": 100})["status"], "unverified")

    def test_doubts_of_the_study_give_unverified(self) -> None:
        res = heatmod.HeatResult("too hot", {"R1": _part("R1", high=45.0)}, ambient=25.0, doubts=["the copper got too hot, so its loss is higher than here"])
        row = heat_checks.judge_heat(_fake_project(), res, {"heat": "R1", "max": 100})
        self.assertEqual((row["status"], "copper got too hot" in row["text"]), ("unverified", True))
        res.parts["R1"].high = 101.0
        self.assertEqual(heat_checks.judge_heat(_fake_project(), res, {"heat": "R1", "max": 100})["status"], "fail")

    def test_not_settled_unknown_blind_typical_give_unverified(self) -> None:
        p = _fake_project()
        res = heatmod.HeatResult(
            "not settled",
            {
                "Q1": _part("Q1", high=80.0, limit=150.0, typical=True, limit_typical=True),
                "U1": _part("U1", high=None, source="unknown", limit=125.0),
                "U2": _part("U2", high=70.0, blind=True, limit=125.0),
            },
            ambient=25.0,
            unknown=["U1"],
            blind=["U2"],
        )
        row = heat_checks.judge_heat(p, res, {"heat": "*"})
        self.assertEqual(row["status"], "unverified")
        self.assertIn("did not settle", row["text"])
        self.assertIn("unknown power", row["text"])
        self.assertIn("no thermal resistance", row["text"])
        self.assertIn("typical thermal resistance", row["text"])
        self.assertIn("typical limit", row["text"])


class RunAllAndGrouping(unittest.TestCase):
    def test_groups_by_analysis_and_rejects_ac_dc(self) -> None:
        p = _fake_project({
            "checks": [
                {"name": "All op", "heat": "*", "analysis": {"type": "op"}},
                {"name": "Q1 op", "heat": "Q1", "max": 100, "analysis": {"type": "op"}},
                {"name": "AC heat", "heat": "Q1", "analysis": {"type": "ac", "start": 10, "stop": 1000}},
                {"name": "DC heat", "heat": "Q1", "analysis": {"type": "dc", "source": "PSU1", "start": 0, "stop": 5, "step": 1}},
                {"name": "Tran heat", "heat": "Q1", "max": 100, "analysis": {"type": "tran", "stop": "5m"}},
            ]
        })
        seen = []

        def fake_work_out(sim, project, progress=None, cancel=None, analysis=None):
            seen.append(dict(analysis))
            return heatmod.HeatResult("settled", {"Q1": _part("Q1", high=75.0, limit=100.0)}, ambient=25.0)

        with mock.patch.object(heat_checks, "work_out", side_effect=fake_work_out):
            rows = heat_checks.run_all_checks(SimpleNamespace(), p)
        self.assertEqual([a["type"] for a in seen], ["op", "tran"])
        self.assertEqual([r["name"] for r in rows], ["All op", "Q1 op", "AC heat", "DC heat", "Tran heat"])
        self.assertEqual(rows[0]["status"], "pass")
        self.assertEqual(rows[1]["status"], "pass")
        self.assertEqual(rows[2]["status"], "error")
        self.assertIn("ac", rows[2]["text"])
        self.assertEqual(rows[3]["status"], "error")
        self.assertIn("dc", rows[3]["text"])
        self.assertEqual(rows[4]["status"], "pass")
        self.assertEqual(p.bench["analysis"]["type"], "op")

    def test_cancel_stops_before_heat_study(self) -> None:
        p = _fake_project({"checks": [{"name": "All", "heat": "*"}]})
        cancel = threading.Event()
        cancel.set()
        with mock.patch.object(heat_checks, "work_out", side_effect=AssertionError("must not run")):
            with self.assertRaises(Cancelled):
                heat_checks.run_all_checks(SimpleNamespace(), p, cancel=cancel)


class CliAndJunit(unittest.TestCase):
    def test_junit_and_check_line(self) -> None:
        rows = [
            {
                "name": "Temps",
                "expr": "T(all parts)",
                "heat": "*",
                "value": 130.0,
                "min": None,
                "max": 110.0,
                "unit": "degC",
                "status": "fail",
                "text": "Q1 130.0 degC (limit 110.0 degC), Q2 120.0 degC (limit 100.0 degC)",
                "assumes": [],
                "analysis": "Operating point",
            },
            {
                "name": "Q3",
                "expr": "T(Q3)",
                "heat": "Q3",
                "value": 80.0,
                "min": None,
                "max": 110.0,
                "unit": "degC",
                "status": "pass",
                "text": heat_checks.ESTIMATE_NOTE,
                "assumes": [],
                "analysis": "Operating point",
            },
        ]
        line = cli.check_line(rows[0])
        self.assertIn("FAIL", line)
        self.assertIn("Q1 130.0 degC", line)
        self.assertIn("Q2 120.0 degC", line)

        xml_text = cli.junit("demo", rows, 0.5, allow_generic=False)
        root = ET.fromstring(xml_text)
        suite = root.find("testsuite")
        self.assertEqual(suite.attrib["tests"], "2")
        self.assertEqual(suite.attrib["failures"], "1")
        cases = suite.findall("testcase")
        self.assertEqual(len(cases), 2)
        failure = cases[0].find("failure")
        self.assertIn("Q1 130.0 degC (limit 110.0 degC)", failure.attrib["message"])
        self.assertIn("Q2 120.0 degC (limit 100.0 degC)", failure.attrib["message"])

    def test_exit_codes(self) -> None:
        fake_project = _fake_project({"checks": [{"name": "All", "heat": "*"}]})
        for status, allow, expected in (
            ("pass", False, PASS),
            ("fail", False, FAIL),
            ("error", False, ERROR),
            ("unverified", False, UNVERIFIED),
            ("unverified", True, PASS),
        ):
            row = {
                "name": "All", "expr": "T(all parts)", "heat": "*", "value": 80.0, "min": None, "max": 100.0,
                "unit": "degC", "status": status, "text": status, "assumes": [], "analysis": "Operating point",
            }
            args = argparse.Namespace(project="demo", set=[], junit=None, json=False, allow_generic=allow)
            out = io.StringIO()
            with mock.patch.object(cli, "open_project", return_value=fake_project), \
                 mock.patch.object(cli, "Simulator", return_value=SimpleNamespace(close=lambda: None)), \
                 mock.patch.object(cli, "run_all_checks", return_value=[row]), \
                 contextlib.redirect_stdout(out):
                code = cli.check(args)
            self.assertEqual(code, expected, (status, allow))


class ResistorDerating(unittest.TestCase):
    def _stress_at(self, ambient: float, watts: float):
        # Resistor R1 = 100 ohm, rated 0.1 W at 70 degC. V = sqrt(P * R).
        volts = (watts * 100.0) ** 0.5
        comp = SimpleNamespace(pins={"1": SimpleNamespace(net="a"), "2": SimpleNamespace(net="0")})
        model = Model(ref="R1", kind="R", title="R", origin="ideal", write="r", two_pin=True, params={"R": SimpleNamespace(value=100.0)}, limits={"watts": 0.1})
        model.p = lambda k: 100.0  # type: ignore[assignment]
        project = _fake_project({"temperature": ambient})
        result = SimpleNamespace(
            kind="op",
            values={},
            design=SimpleNamespace(components={"R1": comp}),
            models={"R1": model},
            deck=SimpleNamespace(supplies=set()),
            _voltage=lambda ref: volts,
        )
        return checksmod.stress(project, result)

    def test_iec_60115_8_derating_at_70_100_155(self) -> None:
        # Formula: P_rated(T) = P_70 * (155 - T) / (155 - 70) for 70 < T < 155.
        self.assertAlmostEqual(checksmod.resistor_limit(0.1, 70.0), 0.1, places=9)
        self.assertAlmostEqual(checksmod.resistor_limit(0.1, 100.0), 0.1 * 55.0 / 85.0, places=9)
        self.assertAlmostEqual(checksmod.resistor_limit(0.1, 155.0), 0.0, places=9)

        # At 70 degC: 0.06 W is 60% of 0.1 W -> no warning, and 0.08 W text has no "ambient".
        self.assertEqual(self._stress_at(70.0, 0.06), [])
        r70 = self._stress_at(70.0, 0.08)
        self.assertEqual(r70[0]["level"], "warn")
        self.assertNotIn("ambient", r70[0]["text"])

        # At 100 degC: rated limit is 0.1 * 55 / 85 = 0.0647059 W -> 0.07 W fails!
        r100 = self._stress_at(100.0, 0.07)
        self.assertEqual(r100[0]["level"], "bad")
        self.assertAlmostEqual(r100[0]["limit"], 0.1 * 55.0 / 85.0, places=6)
        self.assertIn("at 100 degC ambient", r100[0]["text"])

        # At 155 degC: rated limit is 0 W -> 0.001 W fails, 0 W does not.
        self.assertEqual(self._stress_at(155.0, 0.0), [])
        r155 = self._stress_at(155.0, 0.001)
        self.assertEqual(r155[0]["level"], "bad")
        self.assertEqual(r155[0]["limit"], 0.0)
        self.assertIn("at 155 degC ambient", r155[0]["text"])


@unittest.skipUnless(KICAD, "KiCad is not installed")
class WithProject(unittest.TestCase):
    def _project(self, with_board: bool = True) -> Project:
        folder = Path(tempfile.mkdtemp(prefix="kispice-hchk-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        _copy_example(folder, with_board=with_board)
        return Project(folder)

    def test_typed_power_and_ja_without_board_matches_hand_formula(self) -> None:
        # T = ambient + P * RthJA = 25 + 1.2 * 50 = 85 degC.
        project = self._project(with_board=False)
        b = copy.deepcopy(project.bench)
        b["heat"] = {"ambient": 25.0, "parts": {"R1": {"power": 1.2, "ja": 50.0, "limit": 125.0}}}
        b["checks"] = [
            {"name": "R1 cool", "heat": "R1", "max": 100, "margin": 0},
            {"name": "R1 margin", "heat": "R1", "max": 100, "margin": 20},
        ]
        project.set_bench(b, save=False)
        sim = Simulator()
        self.addCleanup(sim.close)
        rows = heat_checks.run_all_checks(sim, project)
        self.assertEqual(rows[0]["status"], "pass")
        self.assertAlmostEqual(rows[0]["value"], 25.0 + 1.2 * 50.0, delta=0.1)
        self.assertEqual(rows[1]["status"], "fail")
        self.assertAlmostEqual(rows[1]["value"], 85.0, delta=0.1)
        self.assertAlmostEqual(rows[1]["max"], 80.0, delta=0.1)

    def test_session_judge_skips_heat_and_tracks_stale(self) -> None:
        project = self._project(with_board=False)
        b = copy.deepcopy(project.bench)
        b["heat"] = {"ambient": 25.0, "parts": {"R1": {"power": 1.0, "ja": 50.0, "limit": 125.0}}}
        b["checks"] = [{"name": "R1 temp", "heat": "R1", "max": 100, "margin": 0}]
        project.set_bench(b, save=True)
        session = Session(project, watch=False)
        self.addCleanup(session.close)

        with mock.patch.object(heat_checks, "work_out", side_effect=AssertionError("live judge must not run heat")):
            session._judge(SimpleNamespace(), project.bench["analysis"], session.circuit)

        # Populate a heat check row via start_checks and verify stale triggers on heat setting change.
        job = session.start_checks()
        self.assertTrue(job.finished.wait(30.0))
        self.assertEqual(job.status, "done")
        rows = session.check_rows()
        self.assertEqual(rows[0]["status"], "pass")
        self.assertFalse(rows[0]["stale"])

        b2 = copy.deepcopy(session.project.bench)
        b2["heat"]["ambient"] = 30.0
        session.set_bench(b2, session.rev)
        rows2 = session.check_rows()
        self.assertEqual(rows2[0]["status"], "pass")
        self.assertTrue(rows2[0]["stale"])

        # Re-run to clear stale, then verify circuit change marks stale too.
        job2 = session.start_checks()
        self.assertTrue(job2.finished.wait(30.0))
        self.assertFalse(session.check_rows()[0]["stale"])
        b3 = copy.deepcopy(session.project.bench)
        b3["temperature"] = 35.0
        session.set_bench(b3, session.rev)
        self.assertTrue(session.check_rows()[0]["stale"])

    def test_simulated_part_with_typical_dependency_is_unverified(self) -> None:
        project = self._project(with_board=False)
        # Copy the example bench so PSU1 powers U1; U1 is a generic regulator model.
        # Give U1 typed RthJA and limit so only the typical model origin causes unverified.
        shutil.copy(str(EXAMPLE / "sensor-board.kispice.json"), str(project.bench_path))
        project = Project(project.root)
        b = copy.deepcopy(project.bench)
        b["analysis"] = {"type": "op"}
        b["heat"] = {"ambient": 25.0, "parts": {"U1": {"ja": 50.0, "limit": 125.0}}}
        b["checks"] = [{"name": "U1 temp", "heat": "U1", "max": 120, "margin": 0}]
        project.set_bench(b, save=False)
        sim = Simulator()
        self.addCleanup(sim.close)
        rows = heat_checks.run_all_checks(sim, project)
        self.assertEqual(rows[0]["status"], "unverified", rows[0])
        self.assertIn("typical", rows[0]["text"])

    def test_board_file_change_marks_heat_check_stale(self) -> None:
        project = self._project(with_board=True)
        b = copy.deepcopy(project.bench)
        b["heat"] = {"ambient": 25.0, "cell": 2, "traces": False, "parts": {"R1": {"power": 1.0, "ja": 50.0, "limit": 125.0}}}
        b["checks"] = [{"name": "R1 temp", "heat": "R1", "max": 120, "margin": 0}]
        project.set_bench(b, save=True)
        session = Session(project, watch=False)
        self.addCleanup(session.close)
        job = session.start_checks()
        self.assertTrue(job.finished.wait(60.0))
        self.assertEqual(job.status, "done")
        self.assertFalse(session.check_rows()[0]["stale"])
        st = os.stat(str(project.board_path))
        os.utime(str(project.board_path), ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
        self.assertTrue(session.check_rows()[0]["stale"])


if __name__ == "__main__":
    unittest.main()
