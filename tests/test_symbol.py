"""Tests for the import of a model as a KiCad symbol."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from tests import ngrun
from kispice.kicad.sexpr import children, parse, value
from kispice.ltspice.symgen import add_part
from kispice.project import LTSPICE

MODELS = """* two models
.subckt MYAMP inp inn vcc vee out
E1 out 0 inp inn 1e5
R1 vcc vee 10k
.ends
.model QX NPN(BF=200)
"""

KICAD = ngrun.installed()


class ImportTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="kispice-symbol-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / "my.lib").write_text(MODELS, encoding="utf-8")

    def symbols(self) -> dict:
        return {s[1]: s for s in children(parse((self.folder / "kispice.kicad_sym").read_text(encoding="utf-8")), "symbol")}

    def test_model_becomes_a_symbol(self) -> None:
        made = add_part(self.folder, LTSPICE, "MYAMP", "my.lib")
        self.assertEqual(made["symbol"], "KiSpice:MYAMP")
        self.assertEqual(made["files"], [str(Path("kispice-models/MYAMP.lib")), "kispice.kicad_sym", "sym-lib-table"])
        self.assertTrue(made["new_library"])
        fields = {p[1]: p[2] for p in children(self.symbols()["MYAMP"], "property")}
        self.assertEqual((fields["Sim.Device"], fields["Sim.Name"], fields["Sim.Pins"]), ("SUBCKT", "MYAMP", "1=inp 2=inn 3=vcc 4=vee 5=out"))
        self.assertEqual(fields["Sim.Library"], "${KIPRJMOD}/kispice-models/MYAMP.lib")
        self.assertIn(".subckt myamp inp inn vcc vee out", (self.folder / "kispice-models" / "MYAMP.lib").read_text(encoding="utf-8").lower())

    def test_letters_of_the_references(self) -> None:
        for name, ref, letters in (("MYAMP", "", "U"), ("QX", "", "Q"), ("MYAMP", "ic", "IC"), ("QX", "T12", "T"), ("QX", " ? ", "Q")):
            with self.subTest(name=name, ref=ref):
                add_part(self.folder, LTSPICE, name, "my.lib", ref=ref)
                self.assertEqual(next(p[2] for p in children(self.symbols()[name], "property") if p[1] == "Reference"), letters)

    def test_second_import_replaces_the_symbol_and_keeps_the_others(self) -> None:
        for name in ("MYAMP", "QX", "MYAMP"):
            made = add_part(self.folder, LTSPICE, name, "my.lib")
        self.assertFalse(made["new_library"])
        text = (self.folder / "kispice.kicad_sym").read_text(encoding="utf-8")
        self.assertEqual(sorted(self.symbols()), ["MYAMP", "QX"])
        self.assertEqual(text.count('(symbol "MYAMP"'), 1)
        table = children(parse((self.folder / "sym-lib-table").read_text(encoding="utf-8")), "lib")
        self.assertEqual([value(row, "name") for row in table], ["KiSpice"])

    def test_table_of_the_project_keeps_its_entries(self) -> None:
        row = '(lib (name "KiSpice")(type "KiCad")(uri "/somewhere/else.kicad_sym")(options "")(descr ""))'
        (self.folder / "sym-lib-table").write_text("(sym_lib_table\n  (version 7)\n  %s\n)\n" % row, encoding="utf-8")
        made = add_part(self.folder, LTSPICE, "QX", "my.lib")
        self.assertEqual(made["symbol"], "KiSpice2:QX")
        table = (self.folder / "sym-lib-table").read_text(encoding="utf-8")
        self.assertIn(row, table)
        self.assertEqual(len(children(parse(table), "lib")), 2)

    def test_unknown_model_changes_nothing(self) -> None:
        with self.assertRaisesRegex(LookupError, "has no model 'NIX'"):
            add_part(self.folder, LTSPICE, "NIX", "my.lib")
        self.assertEqual([f.name for f in self.folder.iterdir()], ["my.lib"])

    @unittest.skipUnless(KICAD and KICAD.cli, "KiCad is not installed")
    def test_kicad_reads_the_symbols(self) -> None:
        for name in ("MYAMP", "QX"):
            add_part(self.folder, LTSPICE, name, "my.lib")
        done = subprocess.run(KICAD.cli + ["sym", "export", "svg", "-o", str(self.folder / "svg"), str(self.folder / "kispice.kicad_sym")], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(sorted(f.name for f in (self.folder / "svg").iterdir()), ["MYAMP_unit1.svg", "QX_unit1.svg"])


if __name__ == "__main__":
    unittest.main()
