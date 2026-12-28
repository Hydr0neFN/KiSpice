"""LTspice schematics that KiCad imported: their parts and SPICE texts, the parts that KiCad makes empty sheets of, and the name of the ground net."""
import math
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests import ngrun
from kispice import bench as benchmod
from kispice.kicad.design import Component, Design, Pin, load_xml
from kispice.kicad.schematic import Label, Page, Schematic
from kispice.ngspice.deck import Builder, DeckError
from kispice.parts.imported import Imported, restore_blocks
from kispice.parts.model import Writer
from kispice.project import Project
from kispice.sim.analysis import Simulator
from kispice.sim.checks import preflight

KICAD = ngrun.installed()

NO_LTSPICE = SimpleNamespace(symbol=lambda name: None, folder=None, index=lambda: None)
ROOT = "11111111-0000-4000-8000-000000000001"
EMPTY = '(kicad_sch (version 20260306) (generator "eeschema") (uuid "11111111-0000-4000-8000-00000000000%d") (paper "A4") (lib_symbols))'
PIN = '(pin %s line (at 0 %g 270) (length 0) (name "%s") (number "%s"))'
PART = """  (symbol (lib_id "ltspice:%(lib)s") (at %(x)g %(y)g 0) (unit 1) (uuid "22222222-0000-4000-8000-00000000000%(n)d")
    (property "Reference" "%(ref)s" (at 0 0 0)) (property "Value" "%(value)s" (at 0 0 0))
    (instances (project "main" (path "/%(root)s" (reference "%(ref)s") (unit 1)))))
"""
# V1 feeds R1. R1 ends at the pin VCC of the sheet, and the pin VEE is on the ground. The file of the symbol lists the pins in another order than SPICE.
MAIN = """(kicad_sch (version 20260306) (generator "eeschema") (uuid "%s") (paper "A4")
  (lib_symbols
    (symbol "ltspice:res" (symbol "res_1_1" %s %s))
    (symbol "ltspice:voltage" (symbol "voltage_1_1" %s %s))
    (symbol "ltspice:GND" (power) (symbol "GND_1_1" %s)))
""" % (ROOT, PIN % ("passive", 2.54, "A", 1), PIN % ("passive", -2.54, "B", 2), PIN % ("passive", 2.54, "+", 1), PIN % ("passive", -2.54, "-", 2),
       PIN % ("power_in", 0, "", 1)) + "".join(PART % dict(lib=lib, x=x, y=y, n=n, ref=ref, value=value, root=ROOT) for n, (lib, x, y, ref, value) in enumerate((
           ("res", 50.8, 50.8, "R1", "1k"), ("voltage", 30.48, 50.8, "V1", "10"), ("GND", 50.8, 76.2, "#GND1", "0"), ("GND", 30.48, 53.34, "#GND2", "0")))) + """
  (wire (pts (xy 30.48 48.26) (xy 50.8 48.26)) (uuid "33333333-0000-4000-8000-000000000001"))
  (wire (pts (xy 50.8 53.34) (xy 50.8 60.96)) (uuid "33333333-0000-4000-8000-000000000002"))
  (wire (pts (xy 50.8 71.12) (xy 50.8 76.2)) (uuid "33333333-0000-4000-8000-000000000003"))
  %s
  (sheet (at 45.72 60.96) (size 10.16 10.16) (uuid "44444444-0000-4000-8000-000000000001")
    (property "Sheetname" "References_MyRef:U2" (at 0 0 0)) (property "Sheetfile" "myref.kicad_sch" (at 0 0 0)) (property "LT_InstName" "u2" (at 0 0 0))
    (pin "VEE" input (at 50.8 71.12 270) (uuid "55555555-0000-4000-8000-000000000001"))
    (pin "VCC" input (at 50.8 60.96 90) (uuid "55555555-0000-4000-8000-000000000002"))
    (pin "ADJ" input (at 55.88 66.04 0) (uuid "55555555-0000-4000-8000-000000000003"))
    (instances (project "main" (path "/%s" (page "2")))))
  (sheet_instances (path "/" (page "1"))))
"""
ASY = """Version 4
SymbolType BLOCK
SYMATTR Value MyRef
SYMATTR Prefix X
SYMATTR SpiceModel myref.lib
SYMATTR Value2 MyRef
PIN 0 32 NONE 8
PINATTR PinName VEE
PINATTR SpiceOrder 2
PIN 0 -32 NONE 8
PINATTR PinName VCC
PINATTR SpiceOrder 1
PIN 32 0 NONE 8
PINATTR PinName ADJ
PINATTR SpiceOrder 3
"""
MODEL = ".subckt MyRef 1 2 3\nV1 1 2 2.5\nR1 3 2 1k\n.ends\n"


def netlist(ground, middle="/VCC"):
    """Return what KiCad exports: the sheet is not in it."""
    comp = '<comp ref="%s"><value>%s</value><libsource lib="ltspice" part="%s"/></comp>'
    part = '<libpart lib="ltspice" part="%s"><pins><pin num="1" name="" type="passive"/><pin num="2" name="" type="passive"/></pins></libpart>'
    net = lambda name, *pins: '<net code="1" name="%s">%s</net>' % (name, "".join('<node ref="%s" pin="%s"/>' % p for p in pins))
    return "<export><components>%s</components><libparts>%s</libparts><nets>%s</nets></export>" % (
        comp % ("R1", "1k", "res") + comp % ("V1", "10", "voltage"), part % "res" + part % "voltage",
        net("Net-(R1-A)", ("R1", "1"), ("V1", "1")) + net(middle, ("R1", "2")) + net(ground, ("V1", "2")))


class EmptySheets(unittest.TestCase):
    """KiCad 10 makes a sheet of each LTspice symbol of the type BLOCK. It has no file for the sheet of an IC, so the sheet is empty and the IC is lost."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kispice-test-")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.write("", EMPTY % 9)

    def write(self, extra, sheet, ground="0", **files):
        texts = {"main.kicad_sch": MAIN % (extra, ROOT), "myref.kicad_sch": sheet, "myref.asy": ASY, "net.xml": netlist(ground), "main.kicad_pro": "{}", "myref.lib": MODEL}
        for name, text in texts.items():
            (self.folder / name).write_text(text)

    def load(self):
        schematic, design = Schematic(self.folder / "main.kicad_sch"), load_xml(self.folder / "net.xml")
        notes = restore_blocks(schematic, design, self.folder / "main.kicad_sch", NO_LTSPICE)
        schematic.attach(design)
        return schematic, design, notes

    def nets(self, design, ref="U2"):
        return {n: p.net for n, p in design.components[ref].pins.items()}

    def test_the_part_comes_back_with_the_pins_of_its_symbol(self):
        schematic, design, notes = self.load()
        self.assertEqual(self.nets(design), {"1": "/VCC", "2": "0", "3": "unconnected-(U2-ADJ-Pad3)"})
        self.assertEqual([p.ref for p in design.nets["/VCC"]], ["R1", "U2"])
        comp = design.components["U2"]
        self.assertEqual((comp.lib, comp.part, comp.value), ("ltspice", "myref", "MyRef"))
        self.assertIn("U2 (MyRef)", notes[0])
        self.assertEqual([p.name for p in schematic.pages], ["/"])  # the empty sheet is not a page
        placed = [s for s in schematic.pages[0].symbols if s.ref == "U2"][0]
        self.assertEqual(placed.box, (45.72, 60.96, 55.88, 71.12))
        self.assertEqual({(p.number, p.net) for p in schematic.pages[0].pins if p.ref == "U2"}, set(self.nets(design).items()))
        self.assertEqual(design.nodes["0"], "0")

    def test_a_net_that_only_such_parts_use_gets_a_name(self):
        second = """(sheet (at 71.12 60.96) (size 10.16 10.16) (uuid "44444444-0000-4000-8000-000000000002")
          (property "Sheetname" "x:U3" (at 0 0 0)) (property "Sheetfile" "myref.kicad_sch" (at 0 0 0)) (property "LT_InstName" "U3" (at 0 0 0))
          (pin "VEE" input (at 76.2 71.12 270) (uuid "66666666-0000-4000-8000-000000000001")) (pin "VCC" input (at 76.2 60.96 90) (uuid "66666666-0000-4000-8000-000000000002"))
          (pin "ADJ" input (at 71.12 66.04 180) (uuid "66666666-0000-4000-8000-000000000003")))
          (wire (pts (xy 55.88 66.04) (xy 71.12 66.04)) (uuid "33333333-0000-4000-8000-000000000004"))
          (label "MID" (at 76.2 60.96 0) (uuid "77777777-0000-4000-8000-000000000001"))"""
        self.write(second, EMPTY % 9)
        schematic, design, _ = self.load()
        self.assertEqual(self.nets(design)["3"], "Net-(U2-ADJ)")
        self.assertEqual(self.nets(design, "U3"), {"1": "/MID", "2": "unconnected-(U3-VEE-Pad2)", "3": "Net-(U2-ADJ)"})
        page = schematic.pages[0]
        self.assertEqual([label.net for label in page.labels if label.text == "MID"], ["/MID"])
        wire = [w for w in page.wires if w.x1 == 55.88][0]
        self.assertEqual(page.group_nets[wire.group], "Net-(U2-ADJ)")
        self.assertEqual(len(set(design.nodes.values())), len(design.nets))

    def test_without_the_symbol_file_the_user_gets_a_note(self):
        (self.folder / "myref.asy").unlink()
        _, design, notes = self.load()
        self.assertNotIn("U2", design.components)
        self.assertIn("myref.asy", notes[0])

    def test_a_sheet_with_a_circuit_stays_a_sheet(self):
        self.write("", (EMPTY % 9)[:-1] + ' (hierarchical_label "VCC" (shape input) (at 10 10 0) (uuid "77777777-0000-4000-8000-000000000001")))')
        schematic, design, notes = self.load()
        self.assertEqual([(p.name, p.instance, p.suffix) for p in schematic.pages], [("/", "", ""), ("/References_MyRef:U2/", "u2", "_u2")])
        self.assertEqual((notes, sorted(design.components)), ([], ["R1", "V1"]))

    def test_a_label_can_rename_the_ground(self):
        label = '(global_label "Vee" (at 50.8 76.2 0) (uuid "77777777-0000-4000-8000-000000000001"))'
        self.write(label, EMPTY % 9, ground="Vee")
        _, design, _ = self.load()
        self.assertEqual((design.ground, design.nodes["Vee"], self.nets(design)["2"]), ("Vee", "0", "Vee"))
        design.set_ground()  # the bench does this again
        self.assertEqual(design.ground, "Vee")

    @unittest.skipUnless(KICAD, "KiCad is not installed")
    def test_the_part_is_in_the_simulation(self):
        project, sim = Project(self.folder / "main.kicad_pro"), Simulator()
        self.addCleanup(sim.close)
        self.assertEqual({r: m.issue for r, m in project.models.items() if m.issue}, {})
        self.assertIn("U2 (MyRef)", [row["text"] for row in preflight(project) if row["code"] == "schematic"][0])
        result = sim.run(project, {"type": "op"})
        self.assertTrue(result.ok, result.run.messages())
        self.assertAlmostEqual(float(result.node_voltage(project.design.components["R1"].pins["2"].net)), 2.5, places=3)
        self.assertEqual({x.split()[3] for x in project.deck({"type": "tran", "stop": "1m"}).lines if x.startswith("C__")}, {"1e-15"})  # LTspice adds nothing


class PartsAndTexts(unittest.TestCase):
    """The parts and the SPICE texts of an imported schematic, without KiCad."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kispice-test-")
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()

    def load(self, parts, *texts, known=None, files=(), sheets=(), labels=(), ltspice=NO_LTSPICE):
        """Return the schematic with the variables of a bench. A part has a reference, a symbol, a value, its nets in the order of its pins, and fields.

        sheets are the pages below the first one, and labels are the ones of the first sheet.
        """
        for name, text in dict(files).items():
            (self.folder / name).write_text(text)
        design = Design("main")
        for ref, symbol, value, nets, *more in parts:
            pins = {str(i): Pin(ref, str(i), "", net=net) for i, net in enumerate(nets.split(), 1)}
            comp = design.components[ref] = Component(ref, value, "ltspice", symbol, fields=more[0] if more else {}, pins=pins)
            comp.set_units([("A", list(pins))])
            for pin in pins.values():
                design.nets.setdefault(pin.net, []).append(pin)
        design.nets.setdefault("0", [])
        design.set_ground("0")
        root = self.folder / "main.kicad_sch"
        return Imported(design, [Page("/", "/" + ROOT, root, texts=list(texts), labels=list(labels))] + list(sheets), root, ltspice).at(known or {}, 27.0)

    def part(self, setting, ref):
        return setting.model(setting.owner.design.components[ref], {})

    def lines(self, setting, startup=False):
        """Return what the deck gets for the parts and for the texts."""
        design, out, names = setting.owner.design, [], {}
        tag = lambda ref: re.sub(r"\W+", "_", ref.lower())  # noqa: E731
        models = {ref: self.part(setting, ref) for ref in design.components}
        self.assertEqual({ref: m.issue for ref, m in models.items() if m.issue}, {})

        def use(block):
            if block.key not in names:
                names[block.key] = "k%d" % len(names)
                out.extend(block.renamed(names[block.key]))
            return names[block.key]

        for ref in list(design.components) + [""]:
            own = []
            w = Writer(ref, tag(ref) or "texts", lambda number: design.nodes[design.components[ref].pins[number].net], own, use)  # noqa: B023
            w.net, w.startup = design.nodes.__getitem__, startup
            w.element = lambda other, letter: "%s_%s" % (letter, tag(other)) if models[other].element == letter else ""
            models[ref].write(w, models[ref]) if ref else setting.write(w)
            self.assertEqual(w.warnings, [])
            out += own
        return out

    def run_deck(self, lines, command=".op"):
        vectors, log, good = ngrun.run("\n".join(["* test"] + lines + [command, ".end", ""]))
        self.assertTrue(good, log)
        return vectors

    def test_the_values_of_parts(self):
        setting = self.load([("R1", "res", "{2*R0}", "a 0"), ("R2", "res", "1M", "a 0"), ("R3", "res", "4k7", "a 0"), ("R4", "res", "R", "a 0"), ("L1", "ind", "1m", "a 0"),
                             ("L2", "ind", "2m", "a 0"), ("L3", "ind", "2m", "a 0"), ("C1", "cap", "10µ", "a 0")],
                            ".param R0=1k", "K1 L2 L3 0.5", files={"main.asc": "Version 4\nSYMBOL cap 0 0 R0\nSYMATTR InstName C1\nSYMATTR Value 10µ\nSYMATTR SpiceLine Rser=0.1 Rpar=1Meg V=50\n"})
        wanted = {"R1": {"R": 2000}, "R2": {"R": 1e-3}, "R3": {"R": 4700}, "L1": {"L": 1e-3, "DCR": 1e-3}, "L2": {"L": 2e-3, "DCR": 0}, "C1": {"C": 1e-5, "ESR": 0.1, "Rpar": 1e6}}
        for ref, values in wanted.items():
            self.assertEqual({k: round(p.value, 12) for k, p in self.part(setting, ref).params.items()}, values, ref)
        self.assertIn("milli", self.part(setting, "R2").notes[-1])
        self.assertIn("no value", self.part(setting, "R4").issue)
        self.assertEqual(self.part(setting, "C1").limits["volts"], 50)
        self.assertEqual(self.part(self.load([("R1", "res", "{2*R0}", "a 0")], ".param R0=1k", known={"R0": 5.0}), "R1").params["R"].value, 10)

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_a_source_has_the_waveform_of_ltspice(self):
        turn = 2 * math.pi
        cases = [  # the source, its value in the operating point, its value at a time
            ("5", 5, lambda t: 5), ("PULSE(1 2 1m 0 0 1m 3m)", 1, lambda t: 1 + min(max(min((t - 1e-3) % 3e-3, 1.2e-3 - (t - 1e-3) % 3e-3) * 1e4, 0), 1) if t > 1e-3 else 1),
            ("PULSE(1 2 -1m 1u 1u 2m 5m)", 1, lambda t: 2 if 0 < t % 5e-3 < 2e-3 else 1), ("SINE(1 2 1k 0 0 90)", 3, lambda t: 1 + 2 * math.cos(turn * 1e3 * t)),
            ("SINE(1 2 1k 1m 100 30 3)", 2, lambda t: 1 + 2 * (math.exp(-100 * (t - 1e-3)) * math.sin(turn * 1e3 * (t - 1e-3) + math.pi / 6) if 1e-3 < t < 4e-3 else 0.5)),
            ("SFFM(1 2 1k 3 100)", 1, lambda t: 1 + 2 * math.sin(turn * 1e3 * t + 3 * math.sin(turn * 100 * t))), ("EXP(1 2 1m 1m 9m)", 1, lambda t: 2 - math.exp(min(1e-3 - t, 0) * 1e3)),
            ("PWL(0 1 2m 3)", 1, lambda t: min(1 + t * 1e3, 3)),
        ]
        for text, point, value in cases:
            for ref, nets, load in (("V1", "out 0", "1k"), ("I1", "0 out", "1")):
                with self.subTest(ref=ref, text=text):
                    lines = self.lines(self.load([(ref, "voltage" if ref == "V1" else "current", text, nets), ("R1", "res", load, "out 0")]))
                    self.assertAlmostEqual(self.run_deck(lines)["out"][0], point, places=6)
                    got = self.run_deck(lines, ".tran 10u 8m 0 10u")
                    jumps = (0, 1e-3, 2e-3, 4e-3, 5e-3, 7e-3)
                    self.assertLess(max(abs(y - value(x)) for x, y in zip(got["time"], got["out"]) if all(abs(x - j) > 2e-5 for j in jumps)), 2e-3)

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_the_supplies_rise_with_startup(self):
        parts = [("V1", "voltage", "5", "a 0"), ("R1", "res", "1k", "a 0"), ("V2", "voltage", "SINE(1 1 1k)", "b 0"), ("R2", "res", "1k", "b 0")]
        got = self.run_deck(self.lines(self.load(parts), startup=True), ".tran 1u 40u 0 1u")
        self.assertEqual((got["a"][0], round(got["a"][-1], 6), round(got["b"][0], 6)), (0, 5, 1))

    def test_the_variables_come_from_param_and_step(self):
        parts, texts = [("R1", "res", "{y}", "a 0")], (".param x=2 y={3*x} Gain=10", ".step param x 1 9 2")
        setting = self.load(parts, *texts)
        self.assertEqual([(v["name"], v["value"], v["low"], v["high"]) for v in setting.variables()], [("x", 1, 1, 9), ("Gain", 10, 1, 100)])
        self.assertEqual(self.part(setting, "R1").params["R"].value, 3)
        self.assertEqual(self.part(self.load(parts, *texts, known={"x": 4.0}), "R1").params["R"].value, 12)
        self.assertEqual(self.load(parts, ".step param x list 5 3 8").variables()[0]["value"], 5)

    def test_a_note_names_each_line_that_ltspice_runs_more_than_once(self):
        parts = [("V1", "voltage", "1", "a 0"), ("V2", "voltage", "1", "b 0")]
        for text, wanted in ((".step param x list 1 10", "It starts with x = 1 of .step param x list 1 10"), (".step V1 1 5 1", "does not use .step V1 1 5 1"),
                             (".temp 0 27 100", "It starts with 0 of .temp 0 27 100"), (".dc V1 0 5 .1 V2 1 3 1", "only the first sweep of .dc V1"),
                             (".param H= K=2", "does not use this text of the schematic: .param H=."), (".dc V1 list 5 1 2", "from the lowest to the highest value")):
            setting = self.load(parts, text)
            self.assertIn(wanted, setting.owner.notes[-1])
        self.assertEqual(setting.analysis(), {"type": "dc", "source": "V1", "start": 1, "stop": 5, "step": 0.02})
        self.assertEqual(len(self.load(parts, ".dc V1 0 5 .1", ".temp 30", ".param x=1").owner.notes), 1)  # the one about the .asc file

    def test_the_bench_follows_the_schematic(self):
        project = Project.__new__(Project)
        parts = [("R1", "res", "{H}", "a 0")]
        project.notes, project.imported = [], self.load(parts, ".param H=1 K=2 Old=3", ".tran 1m").owner
        project.bench, project.given = benchmod.empty(), project._given()
        project.netlist, project.root, project.design, project.models = SimpleNamespace(analyses=[]), self.folder / "main.kicad_sch", project.imported.design, {}
        project.apply_bench = lambda: None
        project._first_bench()
        self.assertEqual([(v["name"], v["value"]) for v in project.bench["vars"]], [("H", 1), ("K", 2), ("Old", 3)])
        project.bench["vars"][1]["value"] = "2*5"
        before, saved = project.given, project.bench
        self.assertEqual(project.other_numbers(), ["K = 10 (2 in the schematic)"])
        project.imported = self.load(parts, ".param H=777 K=3 New=5", ".tran 2m", ".temp 50").owner
        project.given = project._given()
        project._follow(before)
        self.assertEqual([(v["name"], v["value"]) for v in project.bench["vars"]], [("H", 777), ("K", "2*5"), ("Old", 3), ("New", 5)])
        self.assertEqual((project.bench["vars"][0]["high"], project.bench["analysis"]["stop"], project.bench["temperature"]), (7770, 2e-3, 50))
        self.assertEqual(project.other_numbers(), ["K = 10 (3 in the schematic)"])
        # A bench from its file: KiSpice does not know the old numbers.
        project.bench = saved
        project._follow({})
        self.assertIs(project.bench, saved)
        self.assertEqual(project.other_numbers(), ["H = 1 (777 in the schematic)", "K = 10 (3 in the schematic)"])

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_a_symbol_can_stand_for_parallel_parts(self):
        setting = self.load([("V1", "voltage", "5", "a 0"), ("R1", "res", "3k", "a Net-(R2[1:3]-Pad1)"), ("R2[1:3]", "res", "3k", "Net-(R2[1:3]-Pad1) 0"), ("C1[1:4]", "cap", "10u", "a 0"), ("I1", "current", "4m", "0 four"),
                             ("D1[4:1]", "diode", "DX", "four 0"), ("I2", "current", "1m", "0 one"), ("D2", "diode", "DX", "one 0"), ("R3[1:2]", "res", "R=2k*(1+0*V(a))", "a 0")], ".model DX D(Is=1e-14)",
                            files={"main.asc": "Version 4\nSYMBOL cap 0 0 R0\nSYMATTR InstName C1[1:4]\nSYMATTR Value 10u\nSYMATTR SpiceLine Rser=4m\n"})
        lines = self.lines(setting)
        got = self.run_deck(lines)
        self.assertAlmostEqual(got[setting.owner.design.nodes["Net-(R2[1:3]-Pad1)"].lower()][0], 1.25, places=5)
        self.assertAlmostEqual(got["four"][0], got["one"][0], places=6)
        self.assertAlmostEqual(got["v_v1#branch"][0], -(3.75 / 3e3 + 5 / 1e3), places=7)
        self.assertEqual([x.split()[-1] for x in lines if "_c1_1_4_" in x.split()[0]], ["0.001", "4e-05"])
        model = self.part(setting, "C1[1:4]")
        self.assertAlmostEqual(model.p("C"), 1e-5)
        self.assertEqual((model.count, model.element, self.part(setting, "D1[4:1]").element), (4, "C", ""))
        self.assertIn("4 in parallel", self.part(setting, "D1[4:1]").title)
        self.assertIn("on the bus D[0:3]", self.part(self.load([("R1", "res", "1k", "D[0:3] 0")]), "R1").issue)
        self.assertIn("up to 1000", self.part(self.load([("R1[1:5000]", "res", "1k", "a 0")]), "R1[1:5000]").issue)
        names = ("V1", "D1[4:1]", "R2[1:3]")
        deck = SimpleNamespace(bench=benchmod.empty(), models={ref: self.part(setting, ref) for ref in names}, tags=dict(zip(names, ("v1", "d1", "r2"))))
        self.assertEqual(Builder._sweep_name(deck, "V1"), "V_v1")
        with self.assertRaisesRegex(DeckError, "R2.1:3., because it stands for 3 parallel parts"):
            Builder._sweep_name(deck, "R2[1:3]")

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_the_names_of_the_schematic_do_not_mix(self):
        for net in ("P1", "p2", "P_1"):  # KiSpice calls the pins p1, p2, ...
            got = self.run_deck(self.lines(self.load([("V1", "voltage", "5", net + " 0"), ("B1", "bv", "V=2*V(%s)" % net, "out 0"), ("R1", "res", "1k", "out 0")])))
            self.assertAlmostEqual(got["out"][0], 10, msg=net)
        chain = (".func f(x) {g(x)}", ".func g(x) {h(x)}", ".func h(x) {k*x}", ".param k=3")
        got = self.run_deck(self.lines(self.load([("V1", "voltage", "5", "a 0"), ("B1", "bv", "V=f(V(a))", "out 0"), ("R1", "res", "1k", "out 0")], *chain)))
        self.assertAlmostEqual(got["out"][0], 15)

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_a_symbol_gives_only_the_file_of_another_model(self):
        # The symbol AMP1 with the value AMP2: the file has both. An unknown name does not become the model of the symbol.
        (self.folder / "amps.lib").write_text(".subckt AMP1 a b\nR1 a b 1k\n.ends\n.subckt AMP2 a b\nR1 a b 2k\n.ends\n")
        entry = SimpleNamespace(status="text", model="AMP1", file=str(self.folder / "amps.lib"))
        ltspice = SimpleNamespace(symbol=lambda name: None, folder=None, index=lambda: SimpleNamespace(get=lambda name: entry if name.lower() == "amp1" else None))
        part = lambda value: [("I1", "current", "1m", "0 a"), ("U1", "AMP1", value, "a 0", {"Sim.Device": "SUBCKT"})]  # noqa: E731
        for value, volts in (("AMP1", 1), ("AMP2", 2)):
            self.assertAlmostEqual(self.run_deck(self.lines(self.load(part(value), ltspice=ltspice)))["a"][0], volts, places=6)
        self.assertIn("The model AMP3 was not found", self.part(self.load(part("AMP3"), ltspice=ltspice), "U1").issue)

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_element_lines_in_the_texts(self):
        parts = [("V1", "voltage", "5", "a 0"), ("R1", "res", "1k", "a mid"), ("R2", "res", "1k", "mid 0")]
        asc = "Version 4\nSYMBOL res 0 0 R0\nSYMATTR InstName R1\n" + "".join("TEXT 0 0 Left 2 %s\n" % t for t in ("!R9 mid 0 1k", ";R8 mid 0 1k", "!R7 N001 0 1k", "!R6 x 0 1k", "!B1 z 0 V=2*V(a)", "!R5 y 0 1k\\nR4 mid y 1k"))
        for text, volts, word in (  # the text in KiCad. It is new or changed when the .asc file does not have it.
                ("R9 mid 0 1k", 5 / 3, ""), ("R9 mid 0 10k", 50 / 21, "reads these texts of the schematic as SPICE lines: R9 mid 0 10k."), ("R8 mid 0 1k", 2.5, ""),
                ("R9 N001 0 10k", 2.5, "only one of its nodes is a net with a name: R9 N001 0 10k."), ("Rise 0 to 5V", 2.5, ""), ("R1 and R2 are 1k", 2.5, ""), ("R1 a mid 1", 2.5, ""), ("R5 y 0 1k\nR4 mid y 1k", 2, "")):
            setting = self.load(parts, text, files={"main.asc": asc})
            self.assertAlmostEqual(self.run_deck(self.lines(setting))["mid"][0], volts, places=5, msg=text)
            self.assertEqual((bool(setting.owner.notes), setting.warnings), (bool(word), []), text)
            self.assertIn(word, "".join(setting.owner.notes))
        self.assertIn("LTspice gives such a name", self.load(parts, "R7 N001 0 1k").warnings[0])
        self.assertIn("The node x of the line R6 x 0 1k is open", self.load(parts, "R6 x 0 1k").warnings[0])
        self.assertEqual(self.load(parts, "B1 z 0 V=2*V(a)").warnings, [])  # a voltage only to look at
        (self.folder / "main.asc").unlink()
        self.assertAlmostEqual(self.run_deck(self.lines(self.load(parts, "R9 mid 0 1k")))["mid"][0], 5 / 3, places=5)

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_a_net_has_one_start_value(self):
        parts = [("C1", "cap", "1u", "a 0"), ("R1", "res", "1k", "a 0")]
        for texts, volts in (((".ic V(a)=2", ".ic V(a)=3"), 3), ((".ic V(a)=2 V(A)=3",), 3), ((".ic V(a)=2", ".nodeset V(a)=3"), 2)):  # as LTspice 26
            self.assertAlmostEqual(self.run_deck(self.lines(self.load(parts, *texts)), ".tran 1u 10u 0 1u")["a"][0], volts, places=2, msg=texts)

    def test_an_empty_value_and_a_missing_model(self):
        asc = 'Version 4\nSYMBOL voltage 0 0 R0\nSYMATTR InstName V1\nSYMATTR Value ""\nSYMATTR Value2 5\n'
        for value in ("5", '""'):
            self.assertEqual(self.part(self.load([("V1", "voltage", value, "a 0")], files={"main.asc": asc}), "V1").params["V"].value, 5)
        for part in (("M1", "nmos", "NOPE", "d g 0"), ("M1", "nmos4", "NOPE", "d g 0 b"), ("Q1", "npn", "NOPE 2 off", "c b 0"), ("D1", "diode", "NOPE", "a 0")):
            self.assertIn("needs NOPE,", " ".join([m.issue] + m.notes) if (m := self.part(self.load([part]), part[0])) else "")

    def test_the_analysis_of_the_schematic(self):
        tran = {"type": "tran", "step": None, "stop": 5e-3, "start": 0.0, "max_step": None, "uic": False, "startup": False}
        for text, wanted in (
                (".tran 5m", tran), (".tran 0 5m 1m 10u uic", dict(tran, start=1e-3, max_step=1e-5, uic=True)), (".tran 5m startup", dict(tran, startup=True)), (".op", {"type": "op"}),
                (".tran {3*T}\n.param T=5m/3", tran), (".tran 5m\n.options maxstep=1u", dict(tran, max_step=1e-6)),
                (".ac dec 50 1 1Meg", {"type": "ac", "points": 50, "start": 1, "stop": 1e6, "source": ""}), (".ac oct 10 1 1k", {"type": "ac", "points": 34, "start": 1, "stop": 1e3, "source": ""}),
                (".ac list 100 1 10", {"type": "ac", "points": 20, "start": 1, "stop": 100, "source": ""}), (".dc V1 0 5 .1", {"type": "dc", "source": "V1", "start": 0, "stop": 5, "step": 0.1}),
                (".dc temp -40 125 5", {"type": "dc", "source": "temp", "start": -40, "stop": 125, "step": 5}), (".noise V(a) V1 dec 10 1 1k", None)):
            got = self.load([("V1", "voltage", "1", "a 0")], text).analysis()
            self.assertEqual({k: round(v, 12) if isinstance(v, float) else v for k, v in got.items()} if got else got, wanted, text)
        self.assertEqual(self.load([], ".temp 85").temperature(), 85)
        self.assertEqual(self.load([], ".options temp=50 reltol=1m").temperature(), 50)

    def test_the_asc_file_has_what_kicad_loses(self):
        # KiCad 10 keeps only four words after .tran. It also makes a plain text of a comment, and the series resistance of a source is lost.
        asc = "Version 4\nSYMBOL voltage 0 0 R0\nSYMATTR InstName V1\nSYMATTR Value 5\nSYMATTR SpiceLine Rser=10\nTEXT 0 0 Left 2 !.tran 0 1 0 1u startup uic\nTEXT 0 0 Left 2 ;.op\n"
        parts = [("V1", "voltage", "5", "a 0")]
        texts = (".op", ".tran 100u 1 0 1u")
        setting = self.load(parts, *texts, files={"main.asc": asc})
        self.assertEqual(setting.analysis(), {"type": "tran", "step": None, "stop": 1, "start": 0, "max_step": 1e-6, "uic": True, "startup": True})
        self.assertEqual(self.part(setting, "V1").params["Rser"].value, 10)
        self.assertFalse(self.load(parts, ".tran 100u 2 0 1u").analysis()["startup"])  # the user changed the line in KiCad
        (self.folder / "main.asc").unlink()
        setting = self.load(parts, *texts)
        self.assertEqual(setting.analysis(), {"type": "op"})
        self.assertIn(".asc", setting.owner.notes[0])

    def test_a_part_without_pins_has_an_issue(self):
        # KiCad makes such a part when it does not find the symbol file.
        parts = [("Q9", "", "TIP121", "")]
        self.assertIn("its symbol file (.asy)", self.part(self.load(parts), "Q9").issue)
        asc = "Version 4\nSYMBOL power\\\\darlington 0 0 R0\nSYMATTR InstName Q9\n"
        self.assertIn("darlington.asy", self.part(self.load(parts, files={"main.asc": asc}), "Q9").issue)

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_models_and_subcircuits_of_the_texts(self):
        asy = "Version 4\nSymbolType CELL\nSYMATTR Prefix X\nSYMATTR Value twice\nPIN 0 0 LEFT 8\nPINATTR PinName in\nPINATTR SpiceOrder 1\nPIN 0 9 LEFT 8\nPINATTR PinName out\nPINATTR SpiceOrder 2\n"
        setting = self.load([("V1", "voltage", "5", "vcc 0"), ("I1", "current", "10u", "0 base"), ("R1", "res", "1k", "vcc col"), ("Q1", "npn", "NX", "col base 0"),
                             ("U1", "twice", "twice", "col two", {"Sim.Params": "gain=3"}), ("B1", "bv", "V=V(vcc)*I(V1)*1k", "power 0")],
                            ".model NX NPN(BF=50)", ".subckt twice in out\nE1 out 0 in 0 {gain}\n.param gain=2\n.ends", "R9 two 0 1k", files={"twice.asy": asy})
        got = self.run_deck(self.lines(setting))
        self.assertAlmostEqual(got["col"][0], 4.5, places=3)
        self.assertAlmostEqual(got["two"][0], 13.5, places=2)
        self.assertAlmostEqual(got["power"][0], -5 * 0.5, places=3)
        self.assertIn("no net with this name", self.part(self.load([("B1", "bv", "V=V(nowhere)", "power 0")]), "B1").issue)
        self.assertIn("was not found", self.part(self.load([("U1", "twice", "other", "col two")]), "U1").issue)
        jfet = self.part(self.load([("J1", "njf", "JX", "col base 0")], ".model JX NJF(Beta=1m Vto=-2 Alpha=20u Vk=100)"), "J1")
        self.assertIn("have no effect in ngspice: alpha, vk.", jfet.notes[0])

    @unittest.skipUnless(ngrun.available(), "libngspice not found")
    def test_each_sheet_has_its_own_names(self):
        # LTspice makes a subcircuit of a sheet: the values that its symbol gives win over its .param lines, and these win over the ones of the first sheet.
        files = {"main.asc": "Version 4\nSYMBOL amp 0 0 R0\nSYMATTR InstName X1\nSYMATTR SpiceLine gain={2*g}\nSYMBOL amp 9 0 R0\nSYMATTR InstName X2\n",
                 "amp.asc": "Version 4\nSYMBOL voltage 0 0 R0\nSYMATTR InstName V1\nSYMATTR Value 1\nSYMATTR SpiceLine Rser=1k\nTEXT 0 0 Left 2 !R9 c 0 1k\n"}
        texts = [".param Rx=1k gain=3", ".model DX D(Is=1e-12)", "K1 L1 L2 .5", "R9 c 0 1k", ".tran 7m", ".options temp=99"]
        parts, sheets = [("I1", "current", "1m", "0 d0"), ("D1", "diode", "DX", "d0 0")], []
        for i in (1, 2):
            own = [("V1", "voltage", "1", "c{0} 0"), ("R1", "res", "{Rx}", "c{0} 0"), ("B1", "bv", "V=V(c)*gain*h", "out{0} 0"), ("I1", "current", "1m", "0 d{0}"), ("D1", "diode", "DX", "d{0} 0"),
                   ("L1", "ind", "1m", "c{0} 0"), ("L2", "ind", "1m", "d{0} 0")][:5 if i == 1 else 7]
            parts += [("%s_X%d" % (ref, i), symbol, value, nets.format(i)) for ref, symbol, value, nets in own]
            page = Page("/amp:X%d/" % i, "/%s/%d" % (ROOT, i), self.folder / "amp.kicad_sch", texts=texts if i == 2 else [t for t in texts if t[0] != "K"], instance="X%d" % i, suffix="_X%d" % i)
            page.symbols = [SimpleNamespace(ref="%s_X%d" % (part[0], i)) for part in own]
            page.labels = [Label("local", "c", 0, 0, net="c%d" % i), Label("local", "$G_V", 0, 0, net="g%d" % i)]
            sheets.append(page)
        setting = self.load(parts, ".param g=2 Rx=3k h=1", ".model DX D(Is=1e-15)", files=files, sheets=sheets)
        self.assertEqual((setting.analysis(), setting.temperature(), setting.warnings), (None, None, []))
        self.assertEqual([v["name"] for v in setting.variables()], ["g", "Rx", "h"])
        self.assertIn("$G_V on all sheets", setting.owner.notes[0])
        lines = self.lines(setting)
        self.assertEqual([x.split(None, 1)[1] for x in lines if x[0] == "K"], ["L_l1_x2 L_l2_x2 0.5"])
        got = self.run_deck([x for x in lines if x[0] not in "KL"])
        self.assertAlmostEqual(got["c1"][0], 1 / 3, places=5)  # the source with 1k, R1 with 1k and the line R9
        self.assertAlmostEqual(got["out1"][0], 4 / 3, places=5)
        self.assertAlmostEqual(got["out2"][0], 1, places=5)
        self.assertAlmostEqual(got["d0"][0] - got["d1"][0], 0.025865 * math.log(1000), places=3)
        (self.folder / "main.asc").unlink()
        setting = self.load(parts, ".param g=2 Rx=3k h=1", sheets=sheets)
        self.assertIn("the parameters of a sheet. Copy these files into the folder of the project, then KiSpice reads them from there: main.asc.", setting.owner.notes[0])

    def test_the_couplings_and_the_start_values(self):
        parts = [("L1", "ind", "1m", "a 0"), ("L2", "ind", "4m", "b 0"), ("L3", "ind", "4m", "c 0")]
        out = self.lines(self.load(parts, "K1 L1 L2 L3 {k}", ".param k=.9", ".ic V(a)=2 V(b)={k}"))
        self.assertEqual([x.split(None, 1)[1] for x in out if x[0] == "K"], ["L_l1 L_l2 0.9", "L_l1 L_l3 0.9", "L_l2 L_l3 0.9"])
        self.assertTrue(any("2" in x and "ic" in x.lower() for x in out), out)
        setting = self.load(parts, "K1 L1 L9 1")
        w = Writer("", "texts", None, [], None)
        setting.write(w)
        self.assertIn("not in the circuit", w.warnings[0])

    def test_missing_standard_ltspice_files_give_one_note(self):
        # ltspice P9: four missing standard.* files produce one combined note; custom missing files keep their own.
        parts = [("R1", "res", "1k", "a 0")]
        inc = ".include standard.dio\n.include standard.bjt\n.include standard.jft\n.include standard.mos\n.include missing_custom.lib"
        setting = self.load(parts, inc)
        std_notes = [n for n in setting.owner.notes if "standard model files" in n]
        self.assertEqual(std_notes, ["KiSpice cannot find LTspice's standard model files (standard.dio, .bjt, .jft, .mos). Only parts that take their model from them need them."])
        self.assertTrue(any("missing_custom.lib" in n for n in setting.owner.notes), setting.owner.notes)


if __name__ == "__main__":
    unittest.main()
