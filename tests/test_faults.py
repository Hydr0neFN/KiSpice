"""Unit and integration tests for the fault finder, margins cache, and first power-on table."""

import csv
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import ngrun
from kispice.features.faults import Finder, first_power
from kispice.ngspice.deck import generator_levels
from kispice.project import Project
from kispice.session import Session
from kispice.sim.analysis import operating_point
from kispice.ngspice.engine import EngineError
from kispice.sim.faults import Prediction, bring_up

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
KICAD = ngrun.installed()


def _copy_example(name: str, with_bench: bool = True) -> Path:
    src = EXAMPLES / name
    folder = Path(tempfile.mkdtemp(prefix="kispice-faults-"))
    for pattern in ("*.kicad_*", "*.kispice.json") if with_bench else ("*.kicad_*",):
        for f in src.glob(pattern):
            shutil.copy(str(f), str(folder))
    return folder


class GeneratorLevels(unittest.TestCase):
    def test_levels_for_all_shapes(self):
        self.assertEqual(generator_levels({"id": "G1", "shape": "dc", "offset": 3.3, "amplitude": 2}), (3.3, 3.3))
        self.assertEqual(generator_levels({"id": "G1", "shape": "square", "offset": 6, "amplitude": 6}), (0.0, 12.0))
        self.assertEqual(generator_levels({"id": "G1", "shape": "triangle", "offset": 1.0, "amplitude": -2.5}), (-1.5, 3.5))
        self.assertEqual(generator_levels({"id": "G1", "shape": "pwl", "points": [[0, 1.0], [1e-3, -0.5], [2e-3, 4.2]]}), (-0.5, 4.2))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "wave.csv"
            with open(str(path), "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(["t", "v"])
                w.writerow([0, 2.0])
                w.writerow([1e-3, 5.5])
                w.writerow([2e-3, -1.25])
            self.assertEqual(generator_levels({"id": "G1", "shape": "csv", "file": path.name}, folder=Path(tmp)), (-1.25, 5.5))


@unittest.skipUnless(KICAD, "KiCad is not installed")
class FaultFinderTests(unittest.TestCase):
    def _session(self, name: str, with_bench: bool = True) -> Session:
        folder = _copy_example(name, with_bench=with_bench)
        self.addCleanup(shutil.rmtree, str(folder), True)
        s = Session(Project(folder), watch=False)
        self.addCleanup(s.close)
        return s

    def _set_point(self, s: Session) -> None:
        point = operating_point(s.sim, s.project, causes=True)
        with s.project.lock:
            s.point = point

    def test_buck_converter_moving_generator_marks_readings_unsure(self):
        s = self._session("buck-converter")
        self._set_point(s)
        bench = dict(s.project.bench, readings={"V(/VOUT)": 5.0, "V(/VIN)": 12.0})
        s.project.bench = bench
        finder = s.part(Finder).finder
        m = finder.margins()
        self.assertIn("SIG1", m.moves.get("/VOUT", []))
        self.assertIn("SIG1", m.moves.get("/VIN", []))
        self.assertIn("SIG1", m.moves.get("I(PSU1)", []))

        rows = bring_up(s.project, s.point, m)
        by_expr = {r["expr"]: r for r in rows}
        self.assertEqual(by_expr["V(/VOUT)"]["moves"], ["SIG1"])
        self.assertEqual(by_expr["I(PSU1)"]["group"], "Supply currents")
        self.assertEqual(by_expr["I(PSU1)"]["moves"], ["SIG1"])

        res = finder.search(seconds=10.0)
        by_reading = {r["expr"]: r for r in res["readings"]}
        self.assertEqual(by_reading["V(/VOUT)"]["status"], "unsure")
        self.assertEqual(
            by_reading["V(/VOUT)"]["text"],
            "This net moves with SIG1. KiSpice compares a circuit that stands still, so this reading does not count. To compare it, set SIG1 to DC.",
        )
        self.assertEqual(by_reading["V(/VIN)"]["status"], "unsure")
        self.assertEqual(res["groups"], [])
        self.assertEqual(res["status"], "empty")
        self.assertIsNone(res["coverage"])
        self.assertEqual(res["text"], "None of the readings counts.")
        self.assertIn("/VOUT", finder.blind)
        self.assertIn("/VIN", finder.blind)
        self.assertNotIn("I(PSU1)", [item["expr"] for item in res["next"]])

        # Moving supply current reading gets "This current moves ..."
        s.project.bench = dict(bench, readings={"I(PSU1)": 0.5})
        cur_res = finder.search(seconds=5.0)
        self.assertEqual(cur_res["readings"][0]["status"], "unsure")
        self.assertTrue(cur_res["readings"][0]["text"].startswith("This current moves with SIG1."))

        # Same bench with SIG1 set to dc: readings count.
        dc_sources = [dict(src, shape="dc") if src["id"] == "SIG1" else src for src in bench["sources"]]
        s.project.bench = dict(bench, sources=dc_sources, readings={"V(/VOUT)": 5.0, "V(/VIN)": 12.0})
        dc_res = finder.search(seconds=10.0)
        dc_by = {r["expr"]: r for r in dc_res["readings"]}
        self.assertIn(dc_by["V(/VOUT)"]["status"], ("ok", "off"))
        self.assertIn(dc_by["V(/VIN)"]["status"], ("ok", "off"))

    def test_floating_input_leaves_the_supplies_known(self):
        s = self._session("sensor-board")
        s.project.bench = dict(s.project.bench, sources=[x for x in s.project.bench["sources"] if x["id"] != "SIG1"])
        self._set_point(s)
        rows = {r["expr"]: r for r in first_power(s)}
        for net, most in (("+5V", 0.2), ("+12V", 0.4), ("/VIN", 0.2), ("/VTH", 0.1)):  # no input protection carries the supply to them
            row = rows["V(%s)" % net]
            self.assertEqual(row["depends"], [], net)
            self.assertLess(row["tolerance"], most, net)

    def test_net_behind_a_floating_input_has_no_value(self):
        s = self._session("buck-converter")
        s.project.bench = dict(s.project.bench, sources=[x for x in s.project.bench["sources"] if x["id"] != "SIG1"])
        self._set_point(s)
        rows = {r["expr"]: r for r in first_power(s)}
        self.assertEqual(rows["V(/VOUT)"]["depends"], ["/GATE"])
        self.assertEqual(rows["I(PSU1)"]["depends"], ["/GATE"])
        self.assertLess(rows["V(/VOUT)"]["tolerance"], 1.0)
        s.project.bench = dict(s.project.bench, readings={"V(/VOUT)": 0.0, "I(PSU1)": 0.0})
        res = s.part(Finder).finder.search(seconds=10.0)
        self.assertEqual([r["status"] for r in res["readings"]], ["unsure", "unsure"])
        self.assertTrue(res["readings"][0]["text"].startswith("This net depends on GATE, and that net floats."))
        self.assertTrue(res["readings"][1]["text"].startswith("This current depends on GATE, and that net floats."))
        self.assertEqual(res["left"], 0)

    def test_only_the_open_input_is_the_reason(self):
        s = self._session("sensor-board")
        s.project.bench = dict(s.project.bench, sources=[x for x in s.project.bench["sources"] if x["id"] != "SIG1"])
        self.assertEqual(s.part(Finder).finder.margins().loose, ["/SENSE_F"])  # not the outputs that follow it

    def test_failed_pull_leaves_no_silent_number(self):
        s = self._session("buck-converter")
        s.project.bench = dict(s.project.bench, sources=[x for x in s.project.bench["sources"] if x["id"] != "SIG1"])
        self._set_point(s)
        finder = s.part(Finder).finder
        real, calls = operating_point, []

        def busy(*args, bench=None, **more):
            if any(x["id"].startswith("_PULL") for x in (bench or {}).get("loads", [])):
                calls.append(more["timeout"])
                raise EngineError("too slow")
            return real(*args, bench=bench, **more)

        with mock.patch("kispice.sim.faults.operating_point", side_effect=busy):
            rows = {r["expr"]: r for r in first_power(s)}
            self.assertEqual(sorted(calls), [6.0, 6.0, 20.0, 20.0])
            self.assertEqual(rows["V(/VOUT)"]["depends"], ["/GATE"])
            self.assertEqual(rows["I(PSU1)"]["depends"], ["/GATE"])
            self.assertEqual(rows["V(/VIN)"]["depends"], [])
            for _ in range(4):
                finder.margins()
            self.assertEqual(len(calls), 12)  # three tries, not for ever
        finder._margins.tries = 1
        self.assertTrue(finder.margins().whole)  # the next call tries again
        finder._prepare(None)
        self.assertIs(finder._taken, finder.margins())

    def test_search_without_time_tells_what_is_left(self):
        s = self._session("sensor-board")
        self._set_point(s)
        s.project.bench = dict(s.project.bench, readings={"V(+5V)": 5.0})
        finder = s.part(Finder).finder
        first = finder.search(seconds=0.0)
        self.assertGreater(first["left"], 0)
        self.assertEqual(finder.search(seconds=30.0)["left"], 0)

    def _moves(self, answer, fails=()):
        """Return the result of _find_moves for two square waves A and B. answer(high) gives the voltage of /VOUT."""
        s = self._session("buck-converter")
        finder = s.part(Finder).finder
        square = dict(next(x for x in s.project.bench["sources"] if x["id"] == "SIG1"))
        bench = dict(s.project.bench, sources=[dict(square, id="A"), dict(square, id="B")])
        fails = list(fails)

        def fake(sim, project, changes=None, worker=None, models=None, bench=None, **more):
            high = {x["id"] for x in bench["sources"] if x["offset"] > 6}
            if fails and high == fails[0]:
                fails.pop(0)
                raise EngineError("too slow")
            return mock.Mock(volts={"/VOUT": answer(high)}, amps={})

        with mock.patch("kispice.sim.faults.operating_point", side_effect=fake), mock.patch("kispice.sim.faults.Prediction.of", side_effect=lambda p: Prediction(volts=p.volts, amps=p.amps)):
            return finder._find_moves(bench, None)[0]

    def test_net_that_needs_two_generators_moves(self):
        self.assertEqual(self._moves(lambda high: 5.0 if high == {"A", "B"} else 0.0), {"/VOUT": ["A", "B"]})
        self.assertEqual(self._moves(lambda high: 5.0 if high else 0.0), {"/VOUT": ["A", "B"]})
        self.assertEqual(self._moves(lambda high: 5.0 if "B" in high else 0.0), {"/VOUT": ["B"]})
        self.assertEqual(self._moves(lambda high: 5.0), {})

    def test_failed_run_gets_a_second_chance(self):
        self.assertEqual(self._moves(lambda high: 5.0 if "A" in high else 0.0, [set(), {"A"}]), {"/VOUT": ["A"]})

    def test_sensor_board_sine_has_no_moving_nets_and_keeps_results(self):
        s = self._session("sensor-board")
        self._set_point(s)
        finder = s.part(Finder).finder
        m = finder.margins()
        self.assertEqual(m.moves, {})
        s.project.bench = dict(s.project.bench, readings={"V(+5V)": 5.0, "V(/AMP_OUT)": 0.2})
        res = finder.search(seconds=30.0)
        self.assertEqual(res["status"], "found")
        self.assertTrue(len(res["groups"]) >= 1)
        self.assertTrue(all(g["fits"] and g["missed"] == [] for g in res["groups"]))

    def test_sensor_board_neighbours_and_soic8_short(self):
        s = self._session("sensor-board")
        self._set_point(s)
        board = s.project.board()
        self.assertIsNotNone(board)
        pairs = {tuple(sorted((a, b))) for a, b, _, _, _ in board.neighbours()}
        self.assertIn(("U3.1", "U3.2"), pairs)
        s.project.bench = dict(s.project.bench, readings={"V(/ALARM)": 2.2, "V(/VTH)": 2.2})
        res = s.part(Finder).finder.search(seconds=30.0)
        all_texts = [g["text"] for g in res["groups"]] + [c for g in res["groups"] for c in g["causes"]]
        self.assertTrue(any("ALARM is shorted to VTH" in t for t in all_texts), f"expected ALARM shorted to VTH in {all_texts}")

    def test_first_power_margins_cache_and_non_blocking_lock(self):
        s = self._session("sensor-board")
        self._set_point(s)
        finder = s.part(Finder).finder

        rows1 = first_power(s)
        by_expr = {r["expr"]: r for r in rows1}
        plus5 = by_expr["V(+5V)"]
        self.assertAlmostEqual(plus5["tolerance"], 0.15, delta=0.05)
        self.assertEqual(plus5["moves"], [])
        self.assertIn("I(PSU1)", by_expr)
        self.assertEqual(by_expr["I(PSU1)"]["group"], "Supply currents")
        self.assertEqual(by_expr["I(PSU1)"]["net"], "")
        self.assertEqual(by_expr["I(PSU1)"]["pad"], "")
        self.assertEqual(by_expr["I(PSU1)"]["pads"], [])
        self.assertFalse(by_expr["I(PSU1)"]["floating"])
        self.assertEqual(by_expr["I(PSU1)"]["unsure"], [])

        # Same tolerance as finder, less the load of the meter.
        s.project.bench = dict(s.project.bench, readings={"V(+5V)": 5.0})
        res = finder.search(seconds=5.0)
        r5 = res["readings"][0]
        meter_load = abs(finder._loading("+5V"))
        self.assertAlmostEqual(plus5["tolerance"], r5["tolerance"] - meter_load, delta=1e-6)

        # Second call without bench change starts no simulation.
        with mock.patch("kispice.sim.faults.operating_point", side_effect=AssertionError("should not simulate")):
            rows2 = first_power(s)
        self.assertEqual(
            [{k: v for k, v in r.items() if k != "reading"} for r in rows1],
            [{k: v for k, v in r.items() if k != "reading"} for r in rows2],
        )
        self.assertEqual({r["expr"]: r for r in rows2}["V(+5V)"]["reading"], 5.0)

        # Returns while search holds finder.lock.
        done = threading.Event()
        errors = []

        def call_fp():
            try:
                first_power(s)
            except Exception as exc:
                errors.append(exc)
            finally:
                done.set()

        with finder.lock:
            t = threading.Thread(target=call_fp)
            t.start()
            self.assertTrue(done.wait(2.0), "first_power blocked on finder.lock")
            t.join()
        self.assertEqual(errors, [])

    def test_unexplained_group_reports_missed_expressions(self):
        s = self._session("sensor-board")
        self._set_point(s)
        s.project.bench = dict(s.project.bench, readings={"V(+5V)": 5.0, "V(/VIN)": 2.0, "V(/AMP_OUT)": 0.2})
        res = s.part(Finder).finder.search(seconds=30.0)
        self.assertEqual(res["status"], "unexplained")
        self.assertTrue(len(res["groups"]) >= 1)
        for g in res["groups"]:
            self.assertFalse(g["fits"])
            self.assertEqual(len(g["missed"]), g["misses"])
            self.assertIn("V(/VIN)", g["missed"])

    def test_no_counting_readings_reports_none_counts(self):
        s = self._session("sensor-board", with_bench=False)
        self._set_point(s)
        s.project.bench = dict(s.project.bench, readings={"V(/AMP_OUT)": 0.2})
        res = s.part(Finder).finder.search(seconds=10.0)
        self.assertEqual(res["status"], "empty")
        self.assertIsNone(res["coverage"])
        self.assertEqual(res["text"], "None of the readings counts.")
        self.assertEqual(res["readings"][0]["status"], "unsure")


if __name__ == "__main__":
    unittest.main()
