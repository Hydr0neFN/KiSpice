"""The bench: values with variables, and what a wrong bench gives."""
import copy
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import ngrun
from kispice import __main__ as cli_main, bench
from kispice.expr import ExprError, number
from kispice.project import Project
from kispice.session import Session
from kispice.terminal import ERROR

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

KICAD = ngrun.installed()


class Formulas(unittest.TestCase):
    def test_with_and_without_braces(self):
        for text, value in (("{12*K}", 24.0), ("12*K", 24.0), (" { 4.7k * K } ", 9400.0), ("{K}", 2.0), ("{4.7k}", 4700.0), ("4k7", 4700.0), ("{-K/4}", -0.5)):
            self.assertAlmostEqual(number(text, {"K": 2.0}), value, 9, text)

    def test_wrong_formulas(self):
        for text in ("{}", "{K", "{K}}", "{2*NO}", "", "{1/0}"):
            with self.assertRaises(ExprError, msg=text):
                number(text, {"K": 2.0})

    def test_a_variable_uses_the_variables_before_it(self):
        self.assertEqual(bench.values({"vars": [{"name": "A", "value": 2}, {"name": "B", "value": "{3*A}"}]}), {"A": 2.0, "B": 6.0})

    def test_ac_default_points_and_saved_value(self):
        self.assertEqual(bench.normalize({"analysis": {"type": "ac"}})["analysis"]["points"], 50)
        self.assertEqual(bench.normalize({"analysis": {"type": "ac", "points": 20}})["analysis"]["points"], 20)

    def test_cli_run_ac_points_validation(self):
        for argv in (
            ["run", "proj", "--tran", "1m", "--points", "10"],
            ["run", "proj", "--dc", "PSU1", "0", "5", "1", "--points", "10"],
            ["run", "proj", "--points", "10"],
            ["run", "proj", "--ac", "10", "1M", "--points", "0"],
            ["run", "proj", "--ac", "10", "1M", "--points", "1001"],
        ):
            with self.subTest(argv=argv), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main.main(argv), ERROR)
        args = cli_main.parser().parse_args(["run", "proj", "--ac", "10", "1M", "--points", "100"])
        self.assertEqual(args.points, 100)
        seen = []

        class FakeSession:
            def __init__(self, project, watch=False):
                pass

            def analysis_of(self, given):
                seen.append(given)
                raise ValueError("stop")

            def close(self):
                pass

        with mock.patch.object(cli_main, "open_project", return_value=None), \
             mock.patch.object(cli_main, "Session", FakeSession):
            with self.assertRaisesRegex(ValueError, "stop"):
                cli_main.run(args)
        self.assertEqual(seen[0]["points"], 100)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class InTheProject(unittest.TestCase):
    def project(self):
        """Return the example in a new folder, without its bench file."""
        folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("*.kicad_*"):
            shutil.copy(str(f), str(folder))
        return Project(folder)

    def test_one_variable_moves_a_source_and_a_part(self):
        project = self.project()
        new = copy.deepcopy(project.bench)
        new["vars"].append({"name": "K", "value": 2})
        bench.set_value(new, "PSU1.volts", "{4*K}", project.models)
        bench.set_value(new, "R4", "{10k*K}", project.models)
        project.set_bench(new)
        lines = project.deck().text().lower().splitlines()
        self.assertEqual([line.split()[-1] for line in lines if line.split()[0] in ("v_psu1_set", "r_r4")], ["20000", "8"])

    def test_a_rule_for_a_value_shows_in_each_part(self):
        session = Session(self.project(), watch=False)
        self.addCleanup(session.close)
        parts = session.project.design.components
        twins = [ref for ref, c in parts.items() if (c.value, c.part) == (parts["C2"].value, parts["C2"].part)]
        self.assertGreater(len(twins), 1)
        session.set_part("C2", {"model": {"type": "open"}}, everywhere=True)
        rows = {p["ref"]: p for p in session.state()["parts"]}
        self.assertEqual([(rows[r]["origin"], rows[r]["rule"], rows[r]["entry"]) for r in twins], [("open", True, {"model": {"type": "open"}})] * len(twins))
        self.assertFalse(rows["R4"]["rule"])
        session.set_part(twins[0], {"model": {"type": "short"}})
        self.assertEqual({r: p["rule"] for r, p in ((r["ref"], r) for r in session.state()["parts"]) if r in twins}, {r: r != twins[0] for r in twins})
        session.set_part(twins[1], {"model": None}, everywhere=True)
        self.assertEqual([r["ref"] for r in session.state()["parts"] if r["rule"]], [])


if __name__ == "__main__":
    unittest.main()
