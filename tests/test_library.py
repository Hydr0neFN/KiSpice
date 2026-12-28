"""Tests of library.py with synthetic files in a temporary folder."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kispice.kicad.design import Component, Pin
from kispice.ltspice import library
from kispice.ltspice.symgen import add_part
from kispice.parts.attach import LtspiceLibrary, Part, bind, guess_pins, list_models, read_model
from tests import ngrun

TEXT = """* amplifier\n.param gain=5\n.subckt amp in+ in- out params: k=2\nR1 in+ in-\n+ 10k ; load\nX1 out stage\nD1 out 0 dd\n.ends amp
.subckt stage a\nR1 a 0 1k\n.ends\n.model dd D(Is=1e-14\n+ N=1.5)\n"""
SYMBOL = """Version 4\nSymbolType CELL\nLINE Normal 0 0 32 32\nWINDOW 0 0 0 Left 2\nSYMATTR Value AMP\nSYMATTR Prefix X
SYMATTR SpiceModel my\\amp.lib\nSYMATTR Description Test amplifier\nPIN 0 0 LEFT 8\nPINATTR PinName In+\nPINATTR SpiceOrder 1
PIN 0 32 LEFT 8\nPINATTR PinName In-\nPINATTR SpiceOrder 2\nPIN 64 16 RIGHT 8\nPINATTR PinName Out\nPINATTR SpiceOrder 3\n"""

REGULATOR = """* a model for many parts: pin 2 is not connected in the package, and no .subckt line names the parameter
.subckt reg 1 2 3 4\n.param Vref=9\nE1 4 3 value={min(V(1,3),Vref)}\nR1 1 3 1Meg\nC1 2 3 1p\n.ends\n"""


def asy(attributes, orders, names="ABCDEFGH"):
    """Return the text of an LTspice symbol."""
    lines = ["Version 4", "SymbolType CELL"] + ["SYMATTR %s %s" % pair for pair in attributes.items()]
    for i, order in enumerate(orders):
        lines += ["PIN 0 %d LEFT 8" % (16 * i), "PINATTR PinName %s" % names[i], "PINATTR SpiceOrder %d" % order]
    return "\n".join(lines) + "\n"


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name in ("sub/my", "sym", "cmp"):
            (self.root / name).mkdir(parents=True)
        self.lib = self.root / "sub" / "my" / "amp.lib"
        self.lib.write_text(TEXT)
        (self.root / "sym" / "AMP.asy").write_text(SYMBOL)

    def test_encodings(self):
        for coding in ("cp1252", "utf-16", "utf-8"):
            path = self.root / "x.lib"
            path.write_bytes("C1 a 0 1µ\n".encode(coding))
            self.assertIn("1µ", library.read_text(path)[0], coding)

    def test_load(self):
        lib = library.load(self.lib)
        self.assertEqual(lib.status, "text")
        amp = lib.defs["amp"]
        self.assertEqual((amp.kind, amp.pins, amp.params), ("subckt", ["in+", "in-", "out"], {"k": "2"}))
        self.assertTrue(any(" ".join(l.split()) == "R1 in+ in- 10k" for l in amp.lines), amp.lines)
        self.assertEqual((lib.defs["dd"].kind, lib.defs["dd"].mtype), ("model", "D"))
        self.assertEqual(len(lib.globals), 1)
        self.assertIs(library.load(self.lib), lib)

    def test_missing_and_binary(self):
        self.assertEqual(library.load(self.root / "no.lib").status, "missing")
        path = self.root / "b.lib"
        path.write_bytes(bytes(range(256)) * 20)
        self.assertNotEqual(library.load(path).status, "text")

    def test_list_models_explains_unusable_files(self):
        for name, text, reason in (
            ("vendor.lib", "* Synthetic encrypted model\n", "This model file is encrypted and KiSpice cannot use it."),
            ("page.lib", "<!doctype html><p>No download available.</p>\n", "This file holds no SPICE model (.model or .subckt)."),
            ("binary.lib", "<Binary File>\n", "This model file is binary and KiSpice cannot use it."),
            ("missing.lib", None, "This model file is missing."),
        ):
            with self.subTest(name=name):
                path = self.root / name
                if text is not None:
                    path.write_text(text)
                with self.assertRaises(LookupError) as caught:
                    list_models(path)
                self.assertEqual(str(caught.exception), reason)
        good = self.root / "good.lib"
        good.write_text(".model test_diode D(Is=1e-14)\n")
        self.assertEqual(list_models(good), [{"name": "test_diode", "kind": "model", "mtype": "D", "pins": []}])

    def test_cdnencstart_behind_long_header_is_encrypted(self):
        header = "* " + ("License notice line.\n* " * 25) + "\n"
        path = self.root / "cdn.lib"
        path.write_text(header + "$CDNENCSTART\nABCDEF\n$CDNENCFINISH\n", encoding="utf-8")
        self.assertEqual(library.load(path).status, "encrypted")
        with self.assertRaises(LookupError) as caught:
            list_models(path)
        self.assertEqual(str(caught.exception), "This model file is encrypted and KiSpice cannot use it.")

    def test_legacy_non_ascii_model_names_are_refused(self):
        from kispice.parts.attach import read_model

        # Big5 (cp950) file with a non-ASCII subckt name and an ASCII diode.
        raw_big5 = ("* 測試註解\n.subckt 測試分壓 1 2 3\nR1 1 2 1k\nR2 2 3 1k\n.ends 測試分壓\n.model MY_TW_DIODE D(Is=1e-14)\n").encode("cp950")
        p_big5 = self.root / "big5_tw.lib"
        p_big5.write_bytes(raw_big5)
        listed = list_models(p_big5)
        self.assertEqual([m["name"] for m in listed], ["MY_TW_DIODE"])
        # The ASCII diode in the same file is still usable.
        found = read_model(p_big5, "MY_TW_DIODE")
        self.assertEqual(found.name, "MY_TW_DIODE")
        # Attempting to read the legacy-decoded non-ASCII name fails cleanly.
        garbled = next(d.name for d in library.load(p_big5).defs.values() if not d.name.isascii())
        with self.assertRaises(LookupError) as caught:
            read_model(p_big5, garbled)
        self.assertEqual(str(caught.exception), "Cannot determine the encoding of model names in big5_tw.lib. Convert to UTF-8 and retry.")

        # A file containing only a legacy-encoded non-ASCII model fails on list_models too.
        p_only = self.root / "only_big5.lib"
        p_only.write_bytes(".subckt 測試分壓 1 2 3\nR1 1 2 1k\n.ends 測試分壓\n".encode("cp950"))
        with self.assertRaises(LookupError) as caught:
            list_models(p_only)
        self.assertEqual(str(caught.exception), "Cannot determine the encoding of model names in only_big5.lib. Convert to UTF-8 and retry.")

        # UTF-8 preserves and lists the original name.
        p_utf8 = self.root / "utf8_tw.lib"
        p_utf8.write_text(".subckt 測試分壓 1 2 3\nR1 1 2 1k\nR2 2 3 1k\n.ends 測試分壓\n", encoding="utf-8")
        self.assertEqual([m["name"] for m in list_models(p_utf8)], ["測試分壓"])

    def test_top_level_include_with_only_param_and_missing_include(self):
        # Top-level .include with only .param must be loaded and its globals kept.
        nested = self.root / "nested.inc"
        nested.write_text(".param R2VAL=3k\n", encoding="utf-8")
        params = self.root / "params.inc"
        params.write_text(".include nested.inc\n.param RVAL=2k\n", encoding="utf-8")
        top = self.root / "top_param.lib"
        top.write_text(".include params.inc\n.subckt top a b\nR1 a b {RVAL}\n.ends top\n", encoding="utf-8")
        got = library.extract("top", [library.load(top)], [])
        self.assertEqual(got.missing, [])
        self.assertIn(".param RVAL=2k", got.globals)
        self.assertIn(".param R2VAL=3k", got.globals)
        self.assertIn(str(params), got.files)
        self.assertIn(str(nested), got.files)

        # A missing top-level .include is a note when the model itself is complete. A part that needs a definition of it is refused.
        miss = self.root / "top_miss.lib"
        miss.write_text(".include nowhere.inc\n.subckt top a b\nR1 a b 1k\n.ends top\n", encoding="utf-8")
        got_miss = library.extract("top", [library.load(miss)], [])
        self.assertEqual((got_miss.missing, got_miss.absent), ([], []))
        self.assertIn("nowhere.inc", " ".join(got_miss.notes))
        self.assertTrue(any(Path(f).name == "nowhere.inc" for f in got_miss.files))  # it can come later
        part = Component("U1", "TOP", part="TOP")
        part.pins = {n: Pin("U1", n, name, "passive", name) for n, name in (("1", "A"), ("2", "B"))}
        model = bind(part, {"type": "file", "path": str(miss), "name": "top"}, self.root, LtspiceLibrary())
        self.assertEqual(model.issue, "")
        self.assertIn("nowhere.inc", " ".join(model.notes))
        miss.write_text(".include nowhere.inc\n.subckt top a b\nX1 a b other\n.ends top\n", encoding="utf-8")
        got_miss = library.extract("top", [library.load(miss)], [])
        self.assertIn("other", got_miss.missing)
        self.assertIn("nowhere.inc", got_miss.absent)

    def test_symbol(self):
        symbol = library.read_asy(self.root / "sym" / "AMP.asy")
        self.assertEqual([p[0] for p in sorted(symbol.pins, key=lambda p: p[1])], ["In+", "In-", "Out"])
        self.assertTrue(symbol.graphics)

    def test_amplifier_binding_keeps_named_supply_and_enable_pins(self):
        amp = Component("U1", "OPAMP", part="OPAMP")
        amp.pins = {
            "1": Pin("U1", "1", "OUT", "output", "OUT"),
            "2": Pin("U1", "2", "IN-", "input", "FB"),
            "3": Pin("U1", "3", "IN+", "input", "IN"),
            "4": Pin("U1", "4", "VEE", "power_in", "VEE"),
            "5": Pin("U1", "5", "VDD", "power_in", "VDD"),
            "6": Pin("U1", "6", "AVDD", "power_in", "AVDD"),
            "7": Pin("U1", "7", "EN", "input", "EN"),
        }
        ltspice = LtspiceLibrary()
        for minus in ("inm", "in_m"):
            for extra, pins in (("avdd", ["6"]), ("en", ["7"]), ("avdd en", ["6", "7"])):
                with self.subTest(minus=minus, extra=extra):
                    text = f".subckt amp inp {minus} out vee vdd {extra}\nE1 out vee inp {minus} 1000\n.ends amp\n"
                    model = bind(amp, {"type": "spice", "text": text}, self.root, ltspice)
                    self.assertEqual(model.mapping["rows"], [["3", "2", "1", "4", "5"] + pins])
                    self.assertEqual(model.issue, "")

    def test_dual_amplifier_keeps_both_units_with_unknown_pins(self):
        amp = Component("U1", "DUAL", part="DUAL")
        names = {"1": "OUT", "2": "-", "3": "+", "4": "V-", "5": "+", "6": "-", "7": "OUT", "8": "V+", "9": "EN"}
        amp.pins = {n: Pin("U1", n, name, "output" if name == "OUT" else "power_in" if name[0] == "V" else "input", "N" + n) for n, name in names.items()}
        amp.units = [("A", ["1", "2", "3"]), ("B", ["5", "6", "7"]), ("C", ["4", "8", "9"])]
        for pins, rows in (
            ("INP INN VCCP VCCN OUT", [["3", "2", "", "", "1"], ["5", "6", "", "", "7"]]),
            ("+IN -IN VCC VEE OUT EN", [["3", "2", "8", "4", "1", "9"], ["5", "6", "8", "4", "7", "9"]]),
            ("+IN -IN +VS -VS OUT PD", [["3", "2", "8", "4", "1", ""], ["5", "6", "8", "4", "7", ""]]),
            ("INP INN VCC VEE OUT GND", [["3", "2", "8", "4", "1", ""], ["5", "6", "8", "4", "7", ""]]),
        ):
            with self.subTest(pins=pins):
                self.assertEqual(guess_pins(amp, pins.split()), rows)

    def test_index_and_cache(self):
        cache = self.root / "index.json"
        for _ in range(2):
            index = library.LtIndex(self.root, cache)
            self.assertEqual(index.get("amp").kind, "subckt")
            self.assertTrue(index.search("amplifier") or index.search("amp"))
        self.assertTrue(cache.exists())

    def test_call_of_a_symbol(self):
        """The rule comes from the netlists that LTspice 26 writes for its own symbols."""
        for attributes, call in (
            ({"Value": "LT1", "Value2": "LT2", "SpiceModel": "LTC.lib", "SpiceLine": "a=1"}, ("LT2", "", "LTC.lib")),
            ({"Value": "LT1", "SpiceModel": "Sub\\LT1.SUB"}, ("LT1", "", "Sub\\LT1.SUB")),
            ({"Value": "ADP1", "SpiceLine": "Vref=3.3  K =2", "ModelFile": "ADP.lib"}, ("ADP1", "Vref=3.3  K =2", "ADP.lib")),
            ({"Value": "ADP1", "Value2": "Vref=3.3", "ModelFile": "ADP.lib"}, ("ADP1", "Vref=3.3", "ADP.lib")),
            ({"Value": "ADP1", "Value2": "Vref = 3.3"}, ("ADP1", "Vref = 3.3", "")),
            ({"Value": "Shown", "Value2": "Real a=1", "SpiceLine": "b=2", "SpiceLine2": "c=3"}, ("Real", "a=1 b=2 c=3", "")),
            ({"Value": "temp = 25", "Value2": "n=1", "SpiceModel": "coil", "ModelFile": "w.lib"}, ("coil", "temp = 25 n=1", "w.lib")),
            ({"Prefix": "X"}, ("", "", "")),
        ):
            symbol = library.Symbol("x.asy")
            symbol.attrs.update(attributes)
            self.assertEqual(library.symbol_call(symbol), call)

    def parts(self):
        """Return a library with one regulator model and the symbols of two parts that use it."""
        (self.root / "sub" / "reg.lib").write_text(REGULATOR)
        call = {"Prefix": "X", "Value": "REG", "ModelFile": "reg.lib", "Description": "Regulator"}
        (self.root / "sym" / "REG-3.3.asy").write_text(asy(dict(call, SpiceLine="Vref=3.3"), [1, 3, 4], ["IN", "GND", "OUT"]))
        (self.root / "sym" / "REG-1M.asy").write_text(asy(dict(call, SpiceLine="Vref=1M"), [1, 2, 3, 4], ["IN", "NC", "GND", "OUT"]))
        (self.root / "sym" / "LOCKED.asy").write_text(asy({"Prefix": "X", "Value": "LOCKED", "ModelFile": "locked.sub"}, [1, 2]))
        (self.root / "sub" / "locked.sub").write_bytes(b"* LTspice Encrypted File\n" + bytes(range(200)))
        lib = LtspiceLibrary()
        lib._folders, lib._index = [self.root], library.LtIndex(self.root)
        return lib

    def test_parts_with_the_name_of_their_symbol(self):
        lib = self.parts()
        entry = lib.index().get("reg-3.3")
        self.assertEqual((entry.name, entry.model, entry.params, entry.status, entry.pins), ("REG-3.3", "reg", "Vref=3.3", "text", ["IN", "GND", "OUT"]))
        self.assertEqual(lib.index().get("reg").description, "Model of REG-1M, REG-3.3")
        self.assertEqual({e.name for e in lib.search("reg")}, {"REG-3.3", "REG-1M", "reg"})
        found = lib.find("REG-3.3")
        self.assertEqual((found.name, found.pins, found.params, found.order_is_guess, found.problem), ("REG-3.3", ["IN", "GND", "OUT"], {"Vref": "3.3"}, False, ""))
        self.assertIn("LTspice uses the model reg with Vref=3.3 for this part.", found.notes)
        self.assertEqual(lib.find("REG-1M").pins, ["IN", "NC", "GND", "OUT"])
        self.assertEqual([e.status for e in lib.search("locked")], ["encrypted"])
        self.assertIn("encrypted by its owner", lib.problem(lib.search("locked")[0]))
        self.assertEqual([lib.problem(e) for e in lib.search("reg")], ["", "", ""])
        (self.root / "sub" / "open.lib").write_text(".subckt filt a b\nR1 a b {R*H}\n.ends\n")
        lib._index = library.LtIndex(self.root)
        self.assertRegex(lib.problem(lib.search("filt")[0]), r"cannot translate 1 line.*missing")
        with self.assertRaisesRegex(LookupError, "encrypted by its owner"):
            lib.find("LOCKED")

    @unittest.skipUnless(ngrun.available(), "ngspice is not installed")
    def test_parts_have_the_parameters_of_their_symbol(self):
        lib = self.parts()
        for name, volts in (("REG-3.3", 3.3), ("REG-1M", 1e-3)):
            block = lib.find(name).block
            nodes = "in 0 out" if name == "REG-3.3" else "in nc 0 out"
            deck = ["* t"] + block.renamed("part") + ["V1 in 0 12", "X1 %s part" % nodes, "R1 out 0 1k", "R2 nc 0 1k", ".op", ".end", ""]
            got, log, ok = ngrun.run("\n".join(deck))
            self.assertTrue(ok, log)
            self.assertAlmostEqual(got["out"][-1], volts, places=6)

    def test_symbol_for_kicad(self):
        folder = self.root / "project"
        folder.mkdir()
        made = add_part(folder, self.parts(), "REG-3.3")
        self.assertEqual((made["symbol"], [p["name"] for p in made["pins"]]), ("KiSpice:REG-3.3", ["IN", "GND", "OUT"]))
        self.assertIn('(property "Sim.Name" "REG-3_3"', (folder / "kispice.kicad_sym").read_text(encoding="utf-8"))
        self.assertIn(".subckt REG-3_3 1 3 4 params: vref=3.3", (folder / "kispice-models" / "REG-3.3.lib").read_text(encoding="utf-8"))

    def test_symbol_with_the_name_of_its_model(self):
        """The shell gets another name than the model, else it calls itself."""
        found = read_model(self.lib, "amp", (), Part("AMP", [library.Pin("A", 1, 0, 0, "left"), library.Pin("B", 3, 0, 0, "left")], ""))
        self.assertEqual((found.name, found.block.name, found.pins), ("AMP", "amp_part", ["A", "B"]))

    @unittest.skipUnless(ngrun.available(), "ngspice is not installed")
    def test_a_diode_that_is_more_than_its_model_line(self):
        path = self.root / "diodes.lib"
        path.write_text(".model ideal D(Ron=1k Roff=1G Vfwd=0.4)\n.model zener D(Is=0 Bv=5.1 Ibv=1m)\n.model plain D(Is=1e-14 Bv=5.1 Ibv=1m)\n")
        for name, letter, volts, wanted in (("ideal", "X", 1.4, 0.9), ("zener", "X", -10, -5.141), ("zener", "X", 10, 10), ("plain", "D", -10, -5.141)):
            with self.subTest(name=name, volts=volts):
                found = read_model(path, name)
                self.assertEqual((found.name, found.letter, found.pins, found.problem), (name, letter, ["A", "K"], ""))
                deck = ["* t"] + found.block.renamed("part") + ["V1 a 0 %g" % volts, "R1 a out 1k", "%s1 out 0 part" % letter, ".op", ".end", ""]
                got, log, ok = ngrun.run("\n".join(deck))
                self.assertTrue(ok, log)
                self.assertAlmostEqual(got["out"][-1], wanted, delta=2e-3)

    def test_extract(self):
        got = library.extract("AMP", [library.load(self.lib)], [])
        names = [d.name.lower() for d in got.defs]
        self.assertEqual((sorted(names), names[-1], got.missing), (["amp", "dd", "stage"], "amp", []))
        self.lib.write_text(TEXT.replace("X1 out stage", "X1 out nothere"))
        self.assertEqual([m.lower() for m in library.extract("amp", [library.load(self.lib)], []).missing], ["nothere"])

    def test_the_name_of_a_missing_model(self):
        path = self.root / "names.lib"
        cases = (("X1 a b {die} die={die}", "{die}"), ("X1 a b 741", "741"), ("D1 a b {dm}", "{dm}"), ("D1 a b {dm} {area}", "{dm}"), ("D1 a b dmod 2 off", "dmod"),
                 ("Q1 a b 0 2222", "2222"), ("M1 a b 0 0 nch l=1u w=1u", "nch"), ("M1 a b 0 0 {mm}", "{mm}"), ("M1 a b 0 nch", "nch"))
        for line, wanted in cases:
            with self.subTest(line=line):
                path.write_text(".subckt top a b die=1\n%s\n.ends\n" % line)
                self.assertEqual(library.extract("top", [library.load(path)], []).missing, [wanted])

    def test_include_with_backslash_and_other_case(self):
        path = self.root / "sub" / "top.lib"
        path.write_text(".include MY\\AMP.LIB\n.subckt top a b c\nX1 a b c amp\n.ends\n")
        got = library.extract("top", [library.load(path)], [str(self.root / "sub")])
        self.assertEqual((got.defs[-1].name.lower(), len(got.defs), got.missing), ("top", 4, []))

    def test_two_files_that_include_each_other_through_the_folder_above(self):
        for name, other in (("a", "b"), ("b", "a")):
            (self.root / name).mkdir()
            (self.root / name / (name + ".lib")).write_text(".include ../%s/%s.lib\n" % (other, other))
        path = self.root / "a" / "a.lib"
        with path.open("a") as out:
            out.write(".subckt top x y\nX1 x y nowhere\n.ends\n")
        found = library.extract("top", [library.load(path)])
        self.assertEqual(found.missing, ["nowhere"])

    def test_a_symbol_with_a_number_that_is_too_large(self):
        path = self.root / "HUGE.asy"
        path.write_text("Version 4\nSymbolType CELL\nPIN 1e309 0 LEFT 8\nPINATTR PinName A\nPINATTR SpiceOrder 1e309\n")
        self.assertEqual([p.name for p in library.read_asy(path).pins], ["A"])

    def test_a_change_of_an_included_file_is_seen(self):
        path = self.root / "top.lib"
        path.write_text(".include part.lib\n.subckt top a b\nX1 a b part\n.ends\n")
        self.assertIn("The model needs part", read_model(path, "").problem)
        for ohms in ("1000", "22000"):
            (self.root / "part.lib").write_text(".subckt part a b\nR1 a b %s\n.ends\n" % ohms)
            found = read_model(path, "top")
            self.assertEqual((found.problem, [ln for ln in found.block.lines if ln[0] == "R"]), ("", ["R1 a b %s" % ohms]))

    def test_duplicate_subckt_warns_only_when_used_and_different(self):
        text = (
            ".subckt dup a b\nR1 a b 1k\n.ends dup\n"
            ".subckt dup a b\nR1 a b 2k\n.ends\n"
            ".subckt same a b\nR1 a b 3k\n.ends same\n"
            ".subckt same a b\nR1 a b 3k\n.ends\n"
        )
        lib = library.parse_text(text, "dup.lib")
        got = library.extract("dup", [lib], [])
        self.assertTrue(any("1k" in ln for ln in got.defs[-1].lines))
        self.assertTrue(any("dup" in n and "more than once" in n for n in got.notes), got.notes)

        got_same = library.extract("same", [lib], [])
        self.assertEqual(got_same.notes, [])


class EmptyFile(unittest.TestCase):
    def test_a_file_without_a_model(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "empty.lib"
            for text in ("", "* only a comment\n"):
                path.write_text(text)
                with self.subTest(text=text), self.assertRaisesRegex(LookupError, "holds no model"):
                    read_model(path, "")


if __name__ == "__main__":
    unittest.main()
