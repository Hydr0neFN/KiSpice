"""The bench: values with variables, and what a wrong bench gives."""
import copy
import shutil
import tempfile
import unittest
from pathlib import Path

from kispice import bench, kicad
from kispice.expr import ExprError, number
from kispice.project import Project

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None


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


@unittest.skipUnless(KICAD, "KiCad is not installed")
class InTheProject(unittest.TestCase):
    def test_one_variable_moves_a_source_and_a_part(self):
        folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("*.kicad_*"):
            shutil.copy(str(f), str(folder))
        project = Project(folder)
        new = copy.deepcopy(project.bench)
        new["vars"].append({"name": "K", "value": 2})
        bench.set_value(new, "PSU1.volts", "{4*K}", project.models)
        bench.set_value(new, "R4", "{10k*K}", project.models)
        project.set_bench(new)
        lines = project.deck().text().lower().splitlines()
        self.assertEqual([line.split()[-1] for line in lines if line.split()[0] in ("v_psu1_set", "r_r4")], ["20000", "8"])


if __name__ == "__main__":
    unittest.main()
