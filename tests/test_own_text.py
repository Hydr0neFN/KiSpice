"""The SPICE text that the user writes for a part: lines that name the pins of the part, or a whole model as in a file."""
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import ngrun
from kispice.kicad.design import Component, Pin
from kispice.ngspice.engine import Worker
from kispice.parts.attach import LtspiceLibrary, bind
from kispice.parts.model import Writer

TWO = ".subckt two a b\nR1 a b 2k\n.ends\n"


def part(names, types=(), units=()):
    """Return a part with the pins 1, 2, 3, ... and these names."""
    comp = Component("X1", "x", pins={str(i + 1): Pin("X1", str(i + 1), name, types[i] if types else "passive", "n%d" % i) for i, name in enumerate(names)})
    comp.set_units(list(units))
    return comp


RESISTOR, DIODE, NPN, ANY = part(["", ""]), part(["K", "A"]), part(["B", "E", "C"]), part(["", "", ""])
AMPLIFIER = part(["", "-", "+", "V-", "+", "-", "", "V+"], ["output", "input", "input", "power_in", "input", "input", "output", "power_in"],
                 [("A", ["3", "2", "1"]), ("B", ["5", "6", "7"]), ("C", ["8", "4"])])


class OwnText(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(self.folder), True)
        self.library = LtspiceLibrary()
        self.library._folders = []  # not the LTspice of this computer

    def model(self, comp, text, **more):
        return bind(comp, dict(more, type="spice", text=text), self.folder, self.library)

    def test_a_whole_model_has_a_pin_table(self):
        op = ".subckt op 1 2 3 4 5\nE1 5 0 value={limit(1e4*v(1,2),v(4),v(3))}\n.ends"
        both = [["3", "2", "8", "4", "1"], ["5", "6", "8", "4", "7"]]
        check = "The model has pin numbers without names. Check the pin table."
        for comp, text, pins, rows, issue in (
                (DIODE, ".model my D(Is=1e-14 N=2)", ["A", "K"], [["2", "1"]], ""),
                (NPN, "* a comment\n.model my NPN(Bf=100\n+ Is=1e-15)", ["C", "B", "E"], [["3", "1", "2"]], ""),
                (RESISTOR, TWO, ["a", "b"], [["1", "2"]], ""),
                (RESISTOR, ".subckt a 1 2\nX1 1 2 b\n.ends\n.subckt b 1 2\nR1 1 2 2k\n.ends", ["1", "2"], [["1", "2"]], check),
                (ANY, ".subckt x 1 2 3\nR1 1 2 1k\nR2 2 3 1k\n.ends", ["1", "2", "3"], [["1", "2", "3"]], check),
                (AMPLIFIER, "* PINOUT ORDER +IN -IN V+ V- OUT\n" + op, ["+IN", "-IN", "V+", "V-", "OUT"], both, ""),
                (AMPLIFIER, op, ["IN+", "IN-", "V+", "V-", "OUT"], both, check)):
            with self.subTest(text=text):
                model = self.model(comp, text)
                self.assertEqual((model.mapping, model.issue), ({"pins": pins, "rows": rows, "guess": True}, issue))
                self.assertEqual((model.origin, model.is_open), ("user", False))
                mine = self.model(comp, text, pins=rows)
                self.assertEqual((mine.mapping["guess"], mine.issue), (False, ""))

    def test_the_numbers_of_a_model_line_can_be_tuned(self):
        self.assertEqual({k: p.value for k, p in self.model(DIODE, ".model my D(Is=1e-14 N=2)").params.items()}, {"is": 1e-14, "n": 2.0})

    def test_each_problem_has_a_name(self):
        for comp, text, issue in (
                (RESISTOR, "R1 1 2 2k", "No line of the text is on a pin of the part. Write {1} for the pin 1."),
                (RESISTOR, "NOT VALID SPICE {{{", "No line of the text is on a pin of the part. Write {1} for the pin 1."),
                (RESISTOR, "R1 {1} {VCC} 2k", "The part has no pin VCC."),
                (NPN, "R1 {B} {D} 2k\nR2 {S} {E} 1k", "The part has no pin D, S."),
                (RESISTOR, "", "The text has no model, and no line of a circuit such as R1 {1} 0 1k."),
                (RESISTOR, ".tran 1m", "The text has no model, and no line of a circuit such as R1 {1} 0 1k."),
                (RESISTOR, TWO + TWO.replace("two", "second"), "The text has the models two, second. Write a line that uses one of them, for example X1 {1} 0 two."),
                (RESISTOR, "X1 {1} {2} nowhere", "The model needs nowhere, which KiSpice cannot find. Add its .subckt or .model lines, or a line .include with the name of its file."),
                (RESISTOR, TWO.replace("R1", ".machine\n.endmachine\nR1"), "KiSpice cannot translate 2 lines. .endmachine: no translation for .endmachine; .machine"),
                (RESISTOR, "R1 {1} {2} 2k\n.machine", "KiSpice cannot translate 1 line. .machine: no translation for .machine"),
                (RESISTOR, "R1 {1} {2} 2k\nA1 [{1}] c c [q] p\n.model p d_process(process_file=x)", "KiSpice cannot translate 2 lines. .model p d_process")):
            with self.subTest(text=text):
                model = self.model(comp, text)
                self.assertTrue(model.issue.lower().startswith(issue.lower()), model.issue)
                self.assertTrue(model.is_open)

    def test_a_file_that_the_text_names_can_come_later_and_change(self):
        read = lambda: self.model(RESISTOR, "X1 {1} {2} two\n.include two.lib")  # noqa: E731
        self.assertEqual(read().issue, "The model needs two.lib, which KiSpice cannot find. Put the file in kispice-models/ or click Add a file.")
        (self.folder / "kispice-models").mkdir()
        for ohms in ("2000", "33000"):
            (self.folder / "kispice-models" / "two.lib").write_text(TWO.replace("2k", ohms), encoding="utf-8")
            model, blocks = read(), []
            self.assertEqual(model.issue, "")
            model.write(Writer("X1", "x1", str, [], lambda block: blocks.extend(block.lines) or "own"), model)
            self.assertIn("R1 a b %s" % ohms, blocks)

    def test_a_file_beside_the_schematic_wins(self):
        (self.folder / "kispice-models").mkdir()
        for place, ohms in (("kispice-models/two.lib", "2000"), ("two.lib", "4000")):
            (self.folder / place).write_text(TWO.replace("2k", ohms), encoding="utf-8")
        model, blocks = self.model(RESISTOR, "X1 {1} {2} two\n.include two.lib"), []
        model.write(Writer("X1", "x1", str, [], lambda block: blocks.extend(block.lines) or "own"), model)
        self.assertIn("R1 a b 4000", blocks)

    @unittest.skipUnless(ngrun.available(), "ngspice is not installed")
    def test_the_circuit_of_the_text(self):
        """Each text makes 2 kohm between the two pins. With 3 V and 1 kohm in series, 1 V is left."""
        (self.folder / "two.lib").write_text(TWO, encoding="utf-8")
        worker = Worker(ngrun.KICAD)
        self.addCleanup(worker.stop)
        for text, notes in (
                ("R1 {1} {2} 2k", []), ("R1 {1} mid 1k ; a comment\r\nR2 mid {2}\r\n+ 1k\r\n", []), (".param R=2k\nR1 {1} {2} {R}", []),
                (".param R=1k\nR1 {1} {2} {2*R}", []), (".subckt b 1 2 R=5k\nR1 1 2 {R}\n.ends\nX1 {1} {2} b R=2k", []), ("X1 {1} {2} two\n.include two.lib", []),
                (".model sw SW(Ron=2k Roff=1G Vt=1 Vh=0)\nS1 {1} {2} {1} 0 sw", []), ("A1 {1} 0 0 0 0 0 q 0 BUF Ref=0.1\nR3 q 0 1k\nR1 {1} {2} 2k", []),
                ("R1 {1} {2} 2k\n.control\nshell x\n.endc", ["Removed: .control", "Removed: shell x", "Removed: .endc"]), (TWO, []),
                ("R1 {1} {2} 2k\n.tran 1m\n.end", ["Removed: .tran 1m", "Removed: .end"]), (".macro two a b\nR1 a b 2k\n.eom\n.end", ["Removed: .end"])):
            with self.subTest(text=text):
                model, lines, blocks = self.model(RESISTOR, text), [], []
                self.assertEqual((model.issue, model.notes), ("", notes))
                model.write(Writer("X1", "x1", {"1": "a", "2": "b"}.__getitem__, lines, lambda block: blocks.extend(block.renamed("own")) or "own"), model)
                run = worker.run(["* t"] + blocks + lines + ["V1 a 0 3", "R9 b 0 1k", ".end"], ["op"])
                self.addCleanup(run.close)
                self.assertTrue(run.ok, run.messages())
                self.assertAlmostEqual(run.plots[-1].scalar("b"), 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
