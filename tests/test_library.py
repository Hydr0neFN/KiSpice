"""Tests of library.py with synthetic files in a temporary folder."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kispice.ltspice import library

TEXT = """* amplifier\n.param gain=5\n.subckt amp in+ in- out params: k=2\nR1 in+ in-\n+ 10k ; load\nX1 out stage\nD1 out 0 dd\n.ends amp
.subckt stage a\nR1 a 0 1k\n.ends\n.model dd D(Is=1e-14\n+ N=1.5)\n"""
SYMBOL = """Version 4\nSymbolType CELL\nLINE Normal 0 0 32 32\nWINDOW 0 0 0 Left 2\nSYMATTR Value AMP\nSYMATTR Prefix X
SYMATTR SpiceModel my\\amp.lib\nSYMATTR Description Test amplifier\nPIN 0 0 LEFT 8\nPINATTR PinName In+\nPINATTR SpiceOrder 1
PIN 0 32 LEFT 8\nPINATTR PinName In-\nPINATTR SpiceOrder 2\nPIN 64 16 RIGHT 8\nPINATTR PinName Out\nPINATTR SpiceOrder 3\n"""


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

    def test_symbol(self):
        symbol = library.read_asy(self.root / "sym" / "AMP.asy")
        self.assertEqual([p[0] for p in sorted(symbol.pins, key=lambda p: p[1])], ["In+", "In-", "Out"])
        self.assertTrue(symbol.graphics)

    def test_index_and_cache(self):
        cache = self.root / "index.json"
        for _ in range(2):
            index = library.LtIndex(self.root, cache)
            self.assertEqual(index.get("amp").kind, "subckt")
            self.assertTrue(index.search("amplifier") or index.search("amp"))
        self.assertTrue(cache.exists())

    def test_extract(self):
        got = library.extract("AMP", [library.load(self.lib)], [])
        names = [d.name.lower() for d in got.defs]
        self.assertEqual((sorted(names), names[-1], got.missing), (["amp", "dd", "stage"], "amp", []))
        self.lib.write_text(TEXT.replace("X1 out stage", "X1 out nothere"))
        self.assertEqual([m.lower() for m in library.extract("amp", [library.load(self.lib)], []).missing], ["nothere"])

    def test_include_with_backslash_and_other_case(self):
        path = self.root / "sub" / "top.lib"
        path.write_text(".include MY\\AMP.LIB\n.subckt top a b c\nX1 a b c amp\n.ends\n")
        got = library.extract("top", [library.load(path)], [str(self.root / "sub")])
        self.assertEqual((got.defs[-1].name.lower(), len(got.defs), got.missing), ("top", 4, []))


if __name__ == "__main__":
    unittest.main()
