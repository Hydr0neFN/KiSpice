"""What a project takes from KiCad: the analysis and the traces of the KiCad simulator, numbers in SPICE style, and the places of the texts."""
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from kispice import kicad
from kispice.kicad.design import load_xml
from kispice.kicad.schematic import find_root
from kispice.project import Project, spice_number
from kispice.session import _text_boxes

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

try:
    KICAD = kicad.find()
except kicad.KiCadError:
    KICAD = None


class Numbers(unittest.TestCase):
    def test_spice_numbers(self):
        for text, value in (("10u", 1e-5), ("150n", 1.5e-7), ("1meg", 1e6), ("5m", 5e-3), ("5M", 5e-3), ("2.2k", 2200.0), ("3", 3.0), ("1e-3", 1e-3), ("4mil", 101.6e-6)):
            self.assertEqual(spice_number(text), value, text)


class ExampleFiles(unittest.TestCase):
    def test_kicad_9_can_open_the_example(self):
        # KiCad 10 saves in a newer format, and KiCad 9 refuses it.
        for name, newest in (("sensor-board.kicad_sch", 20250114), ("sensor-board.kicad_pcb", 20241229)):
            head = (EXAMPLE / name).read_text(encoding="utf-8")[:200]
            self.assertLessEqual(int(re.search(r"\(version (\d+)\)", head).group(1)), newest, name)


class FindRoot(unittest.TestCase):
    def test_the_extra_files_of_macos_do_not_count(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            for name in ("._board.kicad_pro", "board.kicad_pro", "board.kicad_sch"):
                (Path(folder) / name).write_text("")
            self.assertEqual(find_root(Path(folder)).name, "board.kicad_sch")


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Units(unittest.TestCase):
    def test_units_of_a_part_come_from_the_schematic_when_the_netlist_has_none(self):
        project = Project(EXAMPLE)
        design = load_xml(project.exports.netlist())
        for comp in design.components.values():
            comp.set_units([])
        project.schematic.attach(design)
        amplifier = design.components["U2"]
        self.assertEqual(amplifier.units, [("A", ["3", "2", "1"]), ("B", ["5", "6", "7"]), ("C", ["8", "4"])])
        self.assertEqual({n: p.unit for n, p in amplifier.pins.items()}, {"1": "A", "2": "A", "3": "A", "5": "B", "6": "B", "7": "B", "4": "C", "8": "C"})
        self.assertEqual(design.components["R1"].units, [("A", ["1", "2"])])


class SheetTexts(unittest.TestCase):
    def test_boxes_of_level_and_turned_texts(self):
        text = '<text x="%s" y="20"\ntextLength="4" font-size="2" lengthAdjust="spacingAndGlyphs"\ntext-anchor="%s" opacity="0">R&amp;D 1</text>'
        lines = [text % (10, "start"), text % (10, "middle"), text % (10, "end"), '<g transform="rotate(-90.000000 10 20)">\n' + text % (10, "start") + "\n</g>"]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sheet.svg"
            path.write_text("<svg>\n%s\n</svg>" % "\n".join(lines), encoding="utf-8")
            self.assertEqual(_text_boxes(path), [box + ["R&D 1"] for box in ([10.0, 18.5, 14.0, 20.3], [8.0, 18.5, 12.0, 20.3], [6.0, 18.5, 10.0, 20.3], [8.5, 16.0, 10.3, 20.0])])


@unittest.skipUnless(KICAD, "KiCad is not installed")
class FirstBench(unittest.TestCase):
    def open(self, workbook):
        folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("*.kicad_*"):
            shutil.copy(str(f), str(folder))
        settings = json.loads((folder / "sensor-board.kicad_pro").read_text(encoding="utf-8"))
        settings.setdefault("schematic", {})["ngspice"] = {"workbook_filename": "sensor-board.wbk"}
        (folder / "sensor-board.kicad_pro").write_text(json.dumps(settings), encoding="utf-8")
        if workbook is not None:
            (folder / "sensor-board.wbk").write_text(workbook, encoding="utf-8")
        return Project(folder).bench

    def test_the_workbook_gives_the_analysis_and_the_traces(self):
        signals = ["V(/SENSE_IN)", "I(R1)", "P(r7)", "V(/no such net)", "V(/SENSE_IN)", "@q1[ic]"]
        tab = {"analysis": "TRAN", "commands": [".tran 10u 3m", ".kicad adjustpaths", ".save all"], "traces": [{"signal": s} for s in signals]}
        bench = self.open(json.dumps({"tabs": [tab], "version": 6}))
        self.assertEqual((bench["analysis"]["type"], bench["analysis"]["step"], bench["analysis"]["stop"]), ("tran", 1e-5, 3e-3))
        self.assertEqual(bench["probes"], ["V(/SENSE_IN)", "I(R1)", "P(R7)"])

    def test_a_missing_or_broken_workbook_is_no_error(self):
        for text in (None, "", "{", "[]", '{"tabs": []}', '{"tabs": [{"commands": 5}]}', '{"tabs": [{"commands": [], "traces": [1]}]}'):
            bench = self.open(text)
            self.assertEqual((bench["analysis"]["type"], bench["probes"]), ("op", []), text)


if __name__ == "__main__":
    unittest.main()
