"""What a project takes from KiCad: the analysis and the traces of the KiCad simulator, numbers in SPICE style, and the places of the texts."""
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import ngrun
from kispice.kicad.design import Component, Pin, load_xml
from kispice.kicad.schematic import Schematic, find_root, page_svg
from kispice.parts.attach import LtspiceLibrary, bind
from kispice.parts.choose import choose
from kispice.project import Project, spice_number
from kispice.session import _text_boxes

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "sensor-board"

KICAD = ngrun.installed()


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

    @unittest.skipUnless(KICAD, "KiCad is not installed")
    def test_readme_describes_fuse_and_bead_models(self):
        fuse = Project(EXAMPLE).models["F1"]
        self.assertEqual((fuse.origin, fuse.p("R")), ("generic", 0.05))

        pins = {n: Pin("FB1", n, "", net=net) for n, net in (("1", "/IN"), ("2", "/OUT"))}
        specified = choose(Component("FB1", "120 ohm", pins=pins))
        guessed = choose(Component("FB1", "Ferrite bead", pins=pins))
        for model, impedance, has_guess in ((specified, 120, False), (guessed, 600, True)):
            with self.subTest(impedance=impedance):
                self.assertEqual((model.origin, model.p("DCR"), model.p("Z")), ("generic", 0.1, impedance))
                self.assertEqual(any("is a guess" in note for note in model.notes), has_guess)

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        models = readme.split("## Models\n", 1)[1].split("\n## ", 1)[0]
        rows = re.findall(r"^\| ([^|\n]+) \| ([^|\n]+) \|$", models, re.M)
        fuse_details = (f"{fuse.p('R') * 1000:g} mΩ in series",)
        bead_details = (specified.params["DCR"].label, specified.params["Z"].label, f"{guessed.p('Z'):g} Ω guess")
        for names, model, details in (({"fuse"}, fuse, fuse_details), ({"ferrite", "ferrite bead"}, guessed, bead_details)):
            with self.subTest(ref=model.ref):
                descriptions = [text for parts, text in rows if names.intersection(parts.lower().split(", "))]
                self.assertEqual(len(descriptions), 1)
                self.assertRegex(descriptions[0], rf"(?i)^{model.origin}\b.*shown as typical")
                for detail in details:
                    self.assertIn(detail.lower(), descriptions[0].lower())


class PageDocs(unittest.TestCase):
    def test_page_docs_match_web_files_and_styles(self):
        web = ROOT / "kispice" / "web"
        page = (ROOT / "docs" / "PAGE.md").read_text(encoding="utf-8")
        files = page.split("## Files\n", 1)[1].split("\n## ", 1)[0]
        css = (web / "css" / "style.css").read_text(encoding="utf-8")

        with self.subTest("JS files"):
            self.assertEqual(set(re.findall(r"js/(\w+\.js)", files)), {p.name for p in (web / "js").glob("*.js")})
        with self.subTest("dark line"):
            dark_line = re.search(r"--line: light-dark\(#[\da-f]+, (#[\da-f]+)\)", css).group(1)
            self.assertRegex(page, rf"(?im)^\| Line \| #[\da-f]+ \| {dark_line} \|")

        sizes = page.split("### Type\n", 1)[1].split("\n### ", 1)[0]
        for selector, role in (("body", "body text"), ("table", "tables and hints"), (".hint", "tables and hints"),
                               ("h3", "panel titles"), ("#reading", "numeric meter")):
            with self.subTest(selector=selector):
                size = re.search(rf"^{re.escape(selector)} \{{[^}}]*?\bfont(?:-size)?:[^;]*?\b(\d+)px", css, re.M).group(1)
                self.assertRegex(sizes, rf"\b{size} px (?:for the )?{role}\b")


class FindRoot(unittest.TestCase):
    def test_the_extra_files_of_macos_do_not_count(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            for name in ("._board.kicad_pro", "board.kicad_pro", "board.kicad_sch"):
                (Path(folder) / name).write_text("")
            self.assertEqual(find_root(Path(folder)).name, "board.kicad_sch")


SHEET = """(kicad_sch (version 20250114) (generator "eeschema") (uuid "%(uuid)s") (paper "A4")
  (lib_symbols (symbol "R" (symbol "R_1_1"
    (pin passive line (at 0 3.81 270) (length 1.27) (name "") (number "1")) (pin passive line (at 0 -3.81 90) (length 1.27) (name "") (number "2")))))
  (wire (pts (xy 50 53.81) (xy 50 60)) (uuid "%(uuid)s1"))
  (label "NODE" (at 50 60 0) (uuid "%(uuid)s2"))
  (global_label "SHARED" (at 50 46.19 0) (uuid "%(uuid)s3"))
  (symbol (lib_id "R") (at 50 50 0) (unit 1) (uuid "%(uuid)s4") (property "Reference" "R?") (property "Value" "1k")
    (instances (project "flat" (path "/%(top)s" (reference "%(ref)s") (unit 1)))))
  (sheet_instances (path "/" (page "%(page)s"))))
"""


class TopLevelSheets(unittest.TestCase):
    """KiCad 10 can have more than one top-level sheet. The project file lists them."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kispice-test-")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        first, second = ("%d%d%d%d%d%d%d%d-0000-4000-8000-00000000000%d" % ((n,) * 9) for n in (1, 2))
        self.sheets = [{"filename": "flat.kicad_sch", "name": "Supply", "uuid": first}, {"filename": "more.kicad_sch", "name": "Load side", "uuid": second}]
        self.write_project(self.sheets)
        # The uuid in the project file is the one that counts for a symbol. The file of the sheet can have another.
        (self.folder / "flat.kicad_sch").write_text(SHEET % {"uuid": first, "top": first, "ref": "R1", "page": 1})
        (self.folder / "more.kicad_sch").write_text(SHEET % {"uuid": second.replace("2", "7"), "top": second, "ref": "R2", "page": 2})

    def write_project(self, sheets):
        (self.folder / "flat.kicad_pro").write_text(json.dumps({"schematic": {"top_level_sheets": sheets}, "meta": {"filename": "flat.kicad_pro", "version": 3}}))

    def pages(self):
        return [(p.name, p.number, p.picture, [s.ref for s in p.symbols]) for p in Schematic(self.folder / "flat.kicad_sch").pages]

    def test_all_are_read(self):
        self.assertEqual(self.pages(), [("/Supply/", "1", "flat", ["R1"]), ("/Load side/", "2", "more", ["R2"])])
        self.assertEqual(find_root(self.folder / "more.kicad_sch").name, "flat.kicad_sch")

    def test_one_top_level_sheet_has_no_name(self):
        for sheets in (self.sheets[:1], [], None, [{"filename": "gone.kicad_sch"}, self.sheets[0]]):
            self.write_project(sheets)
            self.assertEqual(self.pages(), [("/", "1", "flat", ["R1"])], sheets)

    def test_no_sheet_has_the_name_of_the_project(self):
        (self.folder / "flat.kicad_sch").rename(self.folder / "main.kicad_sch")
        self.write_project([dict(self.sheets[0], filename="main.kicad_sch"), self.sheets[1]])
        for name in ("", "flat.kicad_pro", "flat.kicad_pcb", "more.kicad_sch"):
            with self.assertRaisesRegex(ValueError, "2 top-level sheets"):
                find_root(self.folder / name)
        self.write_project([dict(self.sheets[0], filename="main.kicad_sch")])
        for name in ("flat.kicad_pro", "flat.kicad_pcb", "main.kicad_sch"):
            self.assertEqual(find_root(self.folder / name).name, "main.kicad_sch")

    @unittest.skipUnless(KICAD and int(KICAD.version.split(".")[0] or 0) >= 10, "KiCad 10 is not installed")
    def test_names_and_pictures_are_those_of_kicad(self):
        project = Project(self.folder)
        self.assertEqual({n: sorted(p.ref for p in pins) for n, pins in project.design.nets.items()}, {"/Supply/NODE": ["R1"], "/Load side/NODE": ["R2"], "SHARED": ["R1", "R2"]})
        self.assertEqual([p.group_nets for p in project.schematic.pages], [["/Supply/NODE"], ["/Load side/NODE"]])
        self.assertEqual([page_svg(project.exports.svg_dir(), p).name for p in project.schematic.pages], ["flat.svg", "more.svg"])
        # A new name changes only the project file.
        self.write_project([self.sheets[0], dict(self.sheets[1], name="Output")])
        self.assertTrue(project.changed())
        self.assertTrue(project.reload())
        self.assertIn("/Output/NODE", project.design.nets)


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


class DnpProperty(unittest.TestCase):
    def test_only_valueless_dnp_property_marks_component_dnp(self):
        xml = """<export version="E"><components>
            <comp ref="R1"><value>10k</value><property name="dnp"/></comp>
            <comp ref="R2"><value>10k</value><property name="dnp" value="true"/></comp>
            <comp ref="R3"><value>10k</value><property name="dnp" value="false"/></comp>
            <comp ref="R4"><value>10k</value><property name="dnp" value=""/></comp>
        </components><libparts/><nets/></export>"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "net.xml"
            path.write_text(xml, encoding="utf-8")
            design = load_xml(path)
        self.assertTrue(design.components["R1"].dnp)
        self.assertFalse(design.components["R2"].dnp)
        self.assertFalse(design.components["R3"].dnp)
        self.assertFalse(design.components["R4"].dnp)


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
        for f in EXAMPLE.glob("[!~]*.kicad_*"):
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


@unittest.skipUnless(KICAD, "KiCad is not installed")
class TunedModels(unittest.TestCase):
    """A number of a model that the user tunes reaches ngspice: a subcircuit gets it from its element line, and a .model line has to change."""

    def test_the_deck_has_the_new_value(self):
        project = Project(EXAMPLE)
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            path = Path(folder) / "parts.lib"
            path.write_text(".model base D(Is=1e-14 Rs=2)\n.model zener AKO:base D(Bv=5.1 Iave=1 mfg=me)\n.model ideal D(Ron=1k Vfwd=0.4 Vpk=9)\n.subckt load a k params: r=1k\nR1 a k {r}\n.ends\n")
            for name, key, element, wanted in (("zener", "bv", "D_c1", " bv=10.2 "), ("ideal", "ron", "X_c1", "0.0005*max("), ("load", "r", "X_c1", " r=2000")):
                with self.subTest(name=name):
                    model = bind(project.design.components["C1"], {"type": "file", "path": str(path), "name": name}, Path(folder), LtspiceLibrary())
                    self.assertEqual((model.issue, {"iave", "vpk"} & set(model.params)), ("", set()))
                    before = project.deck({"type": "op"}, models=dict(project.models, C1=model)).lines
                    model.params[key].value *= 2
                    after = project.deck({"type": "op"}, models=dict(project.models, C1=model)).lines
                    changed = [new for old, new in zip(before, after) if old != new]
                    self.assertEqual((len(before), len(changed)), (len(after), 1))
                    self.assertIn(wanted, changed[0])
                    self.assertEqual([len(x.split()) for x in after if x.startswith(element + " ")], [4 + (name == "load")])


class LegacySchematicHint(unittest.TestCase):
    HINT = "Legacy KiCad schematic. Open and save it in KiCad 6 or newer to convert it to .kicad_sch, then retry."

    def test_legacy_schematic_hint(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            (d / "old.sch").write_text("EESchema Schematic File Version 4\n$EndSCHEMATC\n", encoding="utf-8")
            (d / "old.pro").write_text("update=2020\n", encoding="utf-8")
            for target in (d, d / "old.sch", d / "old.pro"):
                with self.subTest(target=target.name), self.assertRaisesRegex(ValueError, re.escape(self.HINT)):
                    find_root(target)

            # Non-KiCad .sch keeps the generic error
            (d / "other.sch").write_text("not a kicad file\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "is not a KiCad schematic or project"):
                find_root(d / "other.sch")

            # A folder that also has a modern project picks the modern project
            (d / "modern.kicad_pro").write_text("{}", encoding="utf-8")
            (d / "modern.kicad_sch").write_text("", encoding="utf-8")
            self.assertEqual(find_root(d).name, "modern.kicad_sch")


class DesignVariantsNote(unittest.TestCase):
    def test_design_variants_warning(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            uid = "11111111-0000-4000-8000-000000000001"
            (d / "flat.kicad_sch").write_text(SHEET % {"uuid": uid, "top": uid, "ref": "R1", "page": 1}, encoding="utf-8")
            for variants, expected in (
                (None, []),
                ([], []),
                ([{"name": "Lite"}], ["This project defines design variants (Lite). KiSpice simulates the default variant only."]),
            ):
                with self.subTest(variants=variants):
                    sch_cfg = {} if variants is None else {"variants": variants}
                    (d / "flat.kicad_pro").write_text(json.dumps({"schematic": sch_cfg}), encoding="utf-8")
                    sch = Schematic(d / "flat.kicad_sch")
                    self.assertEqual(sch.warnings, expected)


class SharedSheetBoxes(unittest.TestCase):
    def test_shared_child_sheet_boxes_keyed_by_instance_path(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            child_uuid = "cccccccc-0000-4000-8000-000000000001"
            low_uuid = "aaaaaaaa-0000-4000-8000-000000000001"
            high_uuid = "bbbbbbbb-0000-4000-8000-000000000002"
            root_uuid = "11111111-0000-4000-8000-000000000000"
            (d / "sub.kicad_sch").write_text(SHEET % {"uuid": child_uuid, "top": root_uuid, "ref": "R1", "page": 2}, encoding="utf-8")
            root = """(kicad_sch (version 20250114) (generator "eeschema") (uuid "%s") (paper "A4")
              (sheet (at 20 30) (size 40 20) (uuid "%s") (property "Sheetname" "Low") (property "Sheetfile" "sub.kicad_sch"))
              (sheet (at 80 30) (size 40 20) (uuid "%s") (property "Sheetname" "High") (property "Sheetfile" "sub.kicad_sch"))
              (sheet_instances (path "/" (page "1"))))
            """ % (root_uuid, low_uuid, high_uuid)
            (d / "root.kicad_sch").write_text(root, encoding="utf-8")
            sch = Schematic(d / "root.kicad_sch")
            self.assertEqual(len(sch.pages), 3)
            boxes = {sb.name: sb for sb in sch.pages[0].sheets}
            self.assertEqual(set(boxes), {"Low", "High"})
            self.assertNotEqual(boxes["Low"].path, boxes["High"].path)
            self.assertEqual(boxes["Low"].path, "/%s/%s" % (root_uuid, low_uuid))
            self.assertEqual(boxes["High"].path, "/%s/%s" % (root_uuid, high_uuid))
            self.assertEqual(boxes["Low"].box, (20.0, 30.0, 60.0, 50.0))
            self.assertEqual(boxes["High"].box, (80.0, 30.0, 120.0, 50.0))
            by_path = {pg.path: i for i, pg in enumerate(sch.pages)}
            self.assertNotEqual(by_path[boxes["Low"].path], by_path[boxes["High"].path])


@unittest.skipUnless(KICAD, "KiCad is not installed")
class LegacySpiceLibrary(unittest.TestCase):
    def make_project(self, folder: Path, fields: str, include_custom: bool, include_missing: bool) -> Project:
        sch = """(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-0000-4000-8000-000000000001") (paper "A4")
          (lib_symbols
            (symbol "R" (symbol "R_1_1"
              (pin passive line (at 0 3.81 270) (length 1.27) (name "1") (number "1"))
              (pin passive line (at 0 -3.81 90) (length 1.27) (name "2") (number "2"))))
            (symbol "GND" (power) (symbol "GND_0_1"
              (pin power_in line (at 0 0 270) (length 0) (name "GND") (number "1")))))
          (symbol (lib_id "R") (at 50 50 0) (unit 1) (uuid "22222222-0000-4000-8000-000000000002")
            (property "Reference" "U2") (property "Value" "MYASYM") %s
            (instances (project "p" (path "/11111111-0000-4000-8000-000000000001" (reference "U2") (unit 1)))))
          (symbol (lib_id "GND") (at 50 60 0) (unit 1) (uuid "33333333-0000-4000-8000-000000000003")
            (property "Reference" "#PWR01") (property "Value" "GND")
            (instances (project "p" (path "/11111111-0000-4000-8000-000000000001" (reference "#PWR01") (unit 1)))))
          (wire (pts (xy 50 53.81) (xy 50 60)) (uuid "44444444-0000-4000-8000-000000000004"))
          %s
          (sheet_instances (path "/" (page "1"))))
        """ % (fields, '(text ".include custom.lib" (at 20 20 0) (uuid "55555555-0000-4000-8000-000000000005"))' if include_custom else "")
        (folder / "p.kicad_sch").write_text(sch, encoding="utf-8")
        (folder / "p.kicad_pro").write_text("{}", encoding="utf-8")
        if include_custom:
            (folder / "custom.lib").write_text(".subckt MYASYM 1 2\nR1 1 2 1k\n.ends\n", encoding="utf-8")
        if include_missing:
            (folder / "missing_old.lib").write_text(".subckt MYASYM 1 2\nR1 1 2 2k\n.ends\n", encoding="utf-8")
        return Project(folder)

    def test_legacy_spice_lib_file_warning_and_tracking(self):
        legacy_fields = '(property "Spice_Primitive" "X") (property "Spice_Model" "MYASYM") (property "Spice_Lib_File" "missing_old.lib")'
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            p = self.make_project(d, legacy_fields, include_custom=True, include_missing=False)
            self.assertIn("U2: declared SPICE library missing_old.lib was not found.", p.notes, (p.design.components["U2"].fields, p.notes, p.netlist.includes, p.other_files()))
            self.assertTrue(any(f.name == "missing_old.lib" for f in p.other_files()))

        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            p = self.make_project(d, legacy_fields, include_custom=False, include_missing=False)
            self.assertIn("U2: declared SPICE library missing_old.lib was not found.", p.notes, (p.design.components["U2"].fields, p.notes, p.netlist.includes, p.other_files()))
            self.assertTrue(any(f.name == "missing_old.lib" for f in p.other_files()))

        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            p = self.make_project(d, legacy_fields, include_custom=False, include_missing=True)
            self.assertFalse(any("missing_old.lib was not found" in n for n in p.notes), p.notes)

        modern_wins = legacy_fields + ' (property "Sim.Library" "custom.lib")'
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
            d = Path(folder)
            p = self.make_project(d, modern_wins, include_custom=True, include_missing=False)
            self.assertFalse(any("missing_old.lib was not found" in n for n in p.notes), p.notes)


if __name__ == "__main__":
    unittest.main()
