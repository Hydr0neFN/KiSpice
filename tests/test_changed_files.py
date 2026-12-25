"""KiSpice reads the files of a circuit again when they change: models, tables and .asc files."""
import copy
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import ngrun
from tests.test_server import _copy_example
from kispice import bench as benchmod
from kispice.project import Project
from kispice.session import Session

LOAD = ".subckt load a b params: r=2k\nR1 a b {r}\n.ends\n"


@unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
class ChangedFiles(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="kispice-test-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.folder), True)
        _copy_example(self.folder)
        self.session = Session(Project(self.folder), watch=False)
        self.addCleanup(self.session.close)
        self.project = self.session.project

    def look(self):
        """Look at the files as KiSpice does it each second. Return the new messages, and True when the results so far are old."""
        circuit, count = self.session.circuit, len(self.session.messages)
        for _ in range(3):
            self.session.check_files()
        return [m["text"] for m in self.session.messages[count:]], self.session.circuit != circuit

    def use(self, ref, **spec):
        bench = copy.deepcopy(self.project.bench)
        bench["parts"].setdefault(ref, {})["model"] = spec
        self.session.set_bench(bench)

    def write(self, name, text):
        (self.folder / name).write_text(text, encoding="utf-8")

    def ohms(self, ref="R1"):
        return self.project.models[ref].params["r"].value

    def test_a_model_file(self):
        self.use("R1", type="file", path="my.lib")
        self.assertIn("my.lib", self.project.models["R1"].issue)
        self.assertEqual(self.look(), ([], False))
        for text, ohms in ((LOAD, 2000), (LOAD.replace("2k", "33k"), 33000)):  # it comes, and it changes
            self.write("my.lib", text)
            self.assertEqual(self.look(), (["The file my.lib changed. KiSpice read the circuit again."], True))
            self.assertEqual((self.ohms(), self.project.models["R1"].issue), (ohms, ""))
            self.assertEqual(self.look(), ([], False))
        (self.folder / "my.lib").unlink()
        self.assertEqual(self.look()[1], True)
        self.assertIn("my.lib", self.project.models["R1"].issue)

    def test_a_file_that_another_one_includes(self):
        self.write("my.lib", '.include "lib/inner.lib"\n.subckt outer a b\nX1 a b load r=5k\n.ends\n')
        self.use("R1", type="file", path="my.lib", name="outer")
        self.assertIn("inner.lib", self.project.models["R1"].issue)
        (self.folder / "lib").mkdir()
        self.write("lib/inner.lib", LOAD)
        self.assertEqual(self.look(), (["The file inner.lib changed. KiSpice read the circuit again."], True))
        self.assertEqual(self.project.models["R1"].issue, "")
        self.write("lib/inner.lib", LOAD.replace("a b params", "a b c params"))
        self.assertTrue(self.look()[1])

    def test_a_change_of_the_bench_does_not_hide_a_change_of_a_file(self):
        self.write("my.lib", LOAD)
        self.use("R1", type="file", path="my.lib")
        self.write("my.lib", LOAD.replace("2k", "33k"))
        bench = copy.deepcopy(self.project.bench)
        bench["probes"] = bench["probes"] + ["V(VBAT)"] if "V(VBAT)" not in bench["probes"] else bench["probes"][1:]
        self.session.set_bench(bench)
        self.assertEqual(self.look(), (["The file my.lib changed. KiSpice read the circuit again."], True))
        # A bench that KiSpice cannot save changes nothing.
        bench["parts"]["R1"] = {}
        with mock.patch.object(benchmod, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.session.set_bench(bench)
        self.assertEqual((self.look(), self.ohms()), (([], False), 33000))

    def test_the_table_of_a_source(self):
        self.write("wave.csv", "0,0\n1,1\n")
        bench = copy.deepcopy(self.project.bench)
        bench["sources"].append({"type": "generator", "id": "G9", "plus": "OUT", "shape": "csv", "file": "wave.csv"})
        self.session.set_bench(bench)
        self.assertEqual(self.look(), ([], False))
        self.write("wave.csv", "0,0\n1,2\n2,0\n")
        self.assertEqual(self.look(), (["The file wave.csv changed. KiSpice read the circuit again."], True))

    def test_a_file_that_nothing_uses(self):
        for name in ("my.lib", "sheet.asc", "wave.csv", "text"):
            self.write(name, LOAD)
        self.assertEqual(self.look(), ([], False))

    def test_a_model_file_of_the_schematic(self):
        path = self.folder / "sensor-board.kicad_sch"
        text = path.read_text(encoding="utf-8")
        start = text.index('(property "Reference" "R1"')
        fields = "".join('(property "%s" "%s" (at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes)))\n' % pair for pair in (
            ("Sim.Library", "part.lib"), ("Sim.Name", "load"), ("Sim.Device", "SUBCKT"), ("Sim.Pins", "1=a 2=b")))
        self.write("part.lib", LOAD)
        path.write_text(text[:start] + fields + text[start:], encoding="utf-8")
        self.assertEqual(self.look(), (["The schematic changed. KiSpice read the circuit again."], True))
        self.assertEqual(self.project.models["R1"].origin, "kicad", self.project.notes)
        self.assertIn("R1 a b {r}", self.project.library)
        self.write("part.lib", LOAD.replace("R1 a b {r}", "R1 a b {r*2}"))
        self.assertEqual(self.look(), (["The file part.lib changed. KiSpice read the circuit again."], True))
        self.assertIn("R1 a b {r*2}", self.project.library)
        (self.folder / "part.lib").unlink()
        self.assertTrue(self.look()[1])
        self.write("part.lib", LOAD)
        self.assertEqual(self.look()[1], True)
        self.assertEqual(self.project.models["R1"].origin, "kicad", self.project.notes)


if __name__ == "__main__":
    unittest.main()
