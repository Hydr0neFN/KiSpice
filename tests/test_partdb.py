"""Tests for the per-part data sheet corrections in kispice.parts.partdb."""

import unittest
from pathlib import Path

from kispice.parts import partdb

# (function name, part name, field, expected value)
CORRECTIONS = [
    # Op-amps
    ("opamp", "OPA1602", "ib", 20e-9),
    ("opamp", "OPA1604", "ib", 20e-9),
    ("opamp", "OPA1678", "vcmh", 2.0),
    ("opamp", "OPA1678", "vcml", 0.5),
    ("opamp", "OPA1679", "vcmh", 2.0),
    ("opamp", "OPA1679", "vcml", 0.5),
    ("opamp", "OPA191", "vs_min", 4.5),
    ("opamp", "OPA196", "vs_min", 4.5),
    ("opamp", "OPA196", "vos_max", 100e-6),
    ("opamp", "RC4558", "ib", 80e-9),
    ("opamp", "MC4558", "ib", 80e-9),
    ("opamp", "LM833", "ib", 300e-9),
    ("opamp", "LM837", "gbw", 25e6),
    ("opamp", "MC33171", "imax", 5e-3),
    ("opamp", "MC33172", "imax", 5e-3),
    ("opamp", "MC33174", "imax", 5e-3),
    ("opamp", "OPA134", "vos_max", 3.5e-3),
    ("opamp", "LF355", "gbw", 2.5e6),
    ("opamp", "LF355", "sr", 5.0),
    ("opamp", "MCP6231", "gbw", 300e3),
    ("opamp", "MCP6231", "sr", 0.15),
    ("opamp", "MCP6231", "iq", 20e-6),
    ("opamp", "MCP6234", "gbw", 300e3),
    ("opamp", "MCP6234", "sr", 0.15),
    ("opamp", "MCP6234", "iq", 20e-6),
    ("opamp", "LM321", "ib", -45e-9),
    # Comparators
    ("comparator", "LM393", "iq", 0.2e-3),
    ("comparator", "LM339", "iq", 0.2e-3),
    ("comparator", "LM2903", "iq", 0.2e-3),
    ("comparator", "LM2901", "iq", 0.2e-3),
    ("comparator", "LMV331", "iq", 40e-6),
    ("comparator", "LMV331", "ib", 1e-9),
    ("comparator", "LMV393", "iq", 40e-6),
    ("comparator", "LMV393", "ib", 1e-9),
    ("comparator", "LMV339", "iq", 40e-6),
    ("comparator", "LMV339", "ib", 1e-9),
    ("comparator", "TS391", "iq", 0.2e-3),
    ("comparator", "TS391", "delay", 1.3e-6),
    ("comparator", "LMV762", "out", "pp"),
    ("comparator", "LMV762", "iq", 0.27e-3),
    ("comparator", "LMV762", "ib", 0.2e-12),
    ("comparator", "LMV762", "delay", 0.12e-6),
    ("comparator", "MCP6546", "out", "oc"),
    ("comparator", "MCP6547", "out", "oc"),
    ("comparator", "MCP6548", "out", "oc"),
    ("comparator", "MCP6549", "out", "oc"),
    ("comparator", "MCP6547", "delay", 4e-6),
    ("comparator", "TLV7041", "out", "oc"),
    ("comparator", "TLV7041", "delay", 3e-6),
    ("comparator", "TLV7041", "iq", 0.315e-6),
    ("comparator", "LMV7239", "delay", 96e-9),
    ("comparator", "LMV7239", "ib", 30e-9),
    ("comparator", "LMV7239", "iq", 65e-6),
    ("comparator", "LMV7235", "out", "oc"),
    ("comparator", "LMV7235", "delay", 96e-9),
    ("comparator", "LMV7235", "ib", 30e-9),
    ("comparator", "LMV7235", "iq", 65e-6),
    ("comparator", "TLC393", "iq", 11e-6),
    ("comparator", "TLC393", "delay", 1.1e-6),
    # Adjustable regulators
    ("adjustable", "LM317M", "imax", 0.5),
    ("adjustable", "LM317L", "imax", 0.1),
    ("adjustable", "TL317", "imax", 0.1),
    ("adjustable", "LD1117ADJ", "imax", 0.8),
    ("adjustable", "LD1117ADJ", "drop", 1.1),
    ("adjustable", "LM350", "imax", 3.0),
    ("adjustable", "LM1117", "imax", 0.8),
    ("adjustable", "TLV1117", "imax", 0.8),
    ("adjustable", "LM1086", "imax", 1.5),
    ("adjustable", "LM1084", "imax", 5.0),
    ("adjustable", "TPS7A30", "drop", 0.325),
    ("adjustable", "TPS7A02", "imax", 0.2),
    ("adjustable", "TPS7A02", "iq", 25e-9),
    ("adjustable", "TPS7A02", "drop", 0.27),
    ("adjustable", "TPS7A20", "iq", 6.5e-6),
    ("adjustable", "TPS795", "drop", 0.11),
    ("adjustable", "TPS796", "imax", 1.0),
    ("adjustable", "LT3045", "imax", 0.5),
    ("adjustable", "AP2127", "imax", 0.3),
    ("adjustable", "MIC29302", "imax", 3.0),
    ("adjustable", "MIC5219", "imax", 0.5),
    ("adjustable", "MIC5219", "drop", 0.35),
    ("adjustable", "MIC5209", "imax", 0.5),
    ("adjustable", "MIC5209", "drop", 0.35),
    # Diodes (per-part corrections and reverse voltage rules)
    ("diode", "1N4150", "bv", 50.0),
    ("diode", "BAW56", "bv", 70.0),
    ("diode", "BAV19", "bv", 120.0),
    ("diode", "BAV20", "bv", 200.0),
    ("diode", "BAV21", "bv", 250.0),
    ("diode", "BAV19", "tt", 50e-9),
    ("diode", "BAV20", "tt", 50e-9),
    ("diode", "BAV21", "tt", 50e-9),
    ("diode", "1N4001", "bv", 50.0),
    ("diode", "1N4004", "bv", 400.0),
    ("diode", "UF4001", "bv", 50.0),
    ("diode", "UF4007", "bv", 1000.0),
    ("diode", "UF4001", "tt", 50e-9),
    ("diode", "UF4004", "tt", 50e-9),
    ("diode", "UF4005", "tt", 75e-9),
    ("diode", "M1", "bv", 50.0),
    ("diode", "M7", "bv", 1000.0),
    ("diode", "FR101", "bv", 50.0),
    ("diode", "FR107", "bv", 1000.0),
    ("diode", "1N4933", "bv", 50.0),
    ("diode", "1N4937", "bv", 600.0),
    ("diode", "S1A", "bv", 50.0),
    ("diode", "S1B", "bv", 100.0),
    ("diode", "S1D", "bv", 200.0),
    ("diode", "S1M", "bv", 1000.0),
    ("diode", "S1A", "tt", 1.8e-6),
    ("diode", "GF1A", "bv", 50.0),
    ("diode", "GF1D", "bv", 200.0),
    ("diode", "US1A", "bv", 50.0),
    ("diode", "US1M", "bv", 1000.0),
    ("diode", "ES1A", "bv", 50.0),
    ("diode", "ES1C", "bv", 150.0),
    ("diode", "ES1D", "bv", 200.0),
    ("diode", "ES1A", "tt", 25e-9),
    ("diode", "ES1D", "cj", 10e-12),
    ("diode", "ES3C", "bv", 150.0),
    ("diode", "ES3G", "bv", 400.0),
    ("diode", "RS1A", "bv", 50.0),
    ("diode", "RS1A", "tt", 150e-9),
    ("diode", "RS1J", "bv", 600.0),
    ("diode", "RS1J", "tt", 250e-9),
    ("diode", "RS1K", "tt", 500e-9),
    ("diode", "RS1M", "tt", 500e-9),
    ("diode", "S3B", "bv", 100.0),
    ("diode", "S3M", "bv", 1000.0),
    ("diode", "1N5400", "bv", 50.0),
    ("diode", "1N5401", "bv", 100.0),
    ("diode", "1N5402", "bv", 200.0),
    ("diode", "1N5408", "bv", 1000.0),
    ("diode", "MUR105", "bv", 50.0),
    ("diode", "MUR110", "bv", 100.0),
    ("diode", "MUR120", "bv", 200.0),
    ("diode", "MUR160", "bv", 600.0),
    ("diode", "MUR1100", "bv", 1000.0),
    ("diode", "1N5817", "bv", 20.0),
    ("diode", "1N5818", "bv", 30.0),
    ("diode", "1N5817", "points", ((10e-3, 0.23), (100e-3, 0.32), (1.0, 0.45))),
    ("diode", "1N5820", "bv", 20.0),
    ("diode", "1N5821", "bv", 30.0),
    ("diode", "B5817W", "bv", 20.0),
    ("diode", "B5819W", "bv", 40.0),
    ("diode", "SS12", "bv", 20.0),
    ("diode", "SS13", "bv", 30.0),
    ("diode", "SS16", "bv", 60.0),
    ("diode", "SS110", "bv", 100.0),
    ("diode", "SS32", "bv", 20.0),
    ("diode", "SS36", "bv", 60.0),
    ("diode", "SK14", "bv", 40.0),
    ("diode", "SK310G", "bv", 100.0),
    ("diode", "B160", "bv", 60.0),
    ("diode", "B340", "bv", 40.0),
    ("diode", "SR140", "bv", 40.0),
    ("diode", "SR360", "bv", 60.0),
    ("diode", "SB340", "bv", 40.0),
    ("diode", "SB560", "bv", 60.0),
    ("diode", "MBR120", "bv", 20.0),
    ("diode", "MBR120VLSF", "bv", 20.0),
    ("diode", "MBR120VLSF", "points", ((10e-3, 0.23), (100e-3, 0.32), (1.0, 0.34))),
    ("diode", "MBRS340", "bv", 40.0),
    ("diode", "MBR0520", "bv", 20.0),
    ("diode", "MBR0530", "bv", 30.0),
    ("diode", "MBR0540", "bv", 40.0),
    ("diode", "STPS1L30", "bv", 30.0),
    ("diode", "STPS340", "bv", 40.0),
    ("diode", "BAT20J", "bv", 23.0),
    ("diode", "BAT20J", "cj", 20e-12),
    ("diode", "BAT20J", "points", ((0.1e-3, 0.13), (10e-3, 0.27), (100e-3, 0.35))),
    ("diode", "BAT46", "bv", 100.0),
    ("diode", "BAT85", "bv", 30.0),
    ("diode", "BAT85", "cj", 10e-12),
    ("diode", "BAT85", "tt", 5e-9),
    ("diode", "SD103A", "bv", 40.0),
    ("diode", "SD103B", "bv", 30.0),
    ("diode", "SD103C", "bv", 20.0),
    ("diode", "SD103A", "cj", 50e-12),
    ("diode", "SD103A", "tt", 10e-9),
    ("diode", "SD103A", "points", ((0.1e-3, 0.16), (1e-3, 0.24), (20e-3, 0.37))),
    ("diode", "1N5711", "bv", 70.0),
    ("diode", "1N6263", "bv", 60.0),
    ("diode", "BAR42", "bv", 30.0),
    ("diode", "BAR43", "bv", 30.0),
    ("diode", "BAS70", "bv", 70.0),
    ("diode", "RB751", "bv", 30.0),
    # BJTs
    ("bjt", "MJE340", "ic_max", 0.5),
    ("bjt", "MJE350", "ic_max", 0.5),
    ("bjt", "BCP56", "ic_max", 1.0),
    ("bjt", "BCP68", "ic_max", 1.0),
    ("bjt", "BCX56", "ic_max", 1.0),
    ("bjt", "BD243", "ic_max", 6.0),
    ("bjt", "MJD243", "ic_max", 4.0),
    ("bjt", "TIP31", "ic_max", 3.0),
    ("bjt", "MJD31", "ic_max", 3.0),
    ("bjt", "MJD44H11", "ic_max", 8.0),
    ("bjt", "D44H", "ic_max", 10.0),
    ("bjt", "MJE3055", "ic_max", 10.0),
    ("bjt", "S9012", "ic_max", 0.5),
    ("bjt", "S9014", "ic_max", 0.1),
    ("bjt", "BC327", "ic_max", 0.8),
    # MOSFETs
    ("mosfet", "BSS138", "vds_max", 50.0),
    ("mosfet", "BSS138", "ron", 0.7),
    ("mosfet", "BSS123", "vds_max", 100.0),
    ("mosfet", "BSS123", "ron", 1.2),
    ("mosfet", "BSS84", "ron", 1.2),
    ("mosfet", "BS250", "vds_max", 45.0),
    ("mosfet", "SI2302", "vds_max", 20.0),
    ("mosfet", "DMG2302UK", "vds_max", 20.0),
    ("mosfet", "IRLML2502", "vds_max", 20.0),
    ("mosfet", "IRLML6244", "vds_max", 20.0),
    ("mosfet", "DMN2041L", "vds_max", 20.0),
    ("mosfet", "AO3400", "ron", 0.019),
    ("mosfet", "FDN337N", "ron", 0.054),
    ("mosfet", "IRLML6244", "ron", 0.016),
    ("mosfet", "IRLML6344", "ron", 0.022),
    ("mosfet", "DMG2302UK", "ron", 0.061),
    ("mosfet", "DMN2041L", "ron", 0.020),
    ("mosfet", "SI2300", "ron", 0.055),
    ("mosfet", "IRLML0030", "vds_max", 30.0),
    ("mosfet", "IRLML2030", "vds_max", 30.0),
    ("mosfet", "SI2304", "vds_max", 30.0),
    ("mosfet", "AO3422", "vds_max", 55.0),
    ("mosfet", "AO3422", "ron", 0.125),
    ("mosfet", "AO3422", "vgs", 4.5),
    ("mosfet", "IRLML0030", "ron", 0.022),
    ("mosfet", "IRLML2030", "ron", 0.08),
    ("mosfet", "IRLML0060", "ron", 0.092),
    ("mosfet", "SI2308", "ron", 0.125),
    ("mosfet", "DMN6075S", "ron", 0.069),
    ("mosfet", "IRLML6401", "vds_max", 12.0),
    ("mosfet", "IRLML6401", "ron", 0.05),
    ("mosfet", "SI2333", "vds_max", 12.0),
    ("mosfet", "SI2333", "ron", 0.0285),
    ("mosfet", "SI2301", "ron", 0.09),
    ("mosfet", "DMG3415U", "ron", 0.031),
    ("mosfet", "DMP2035U", "ron", 0.023),
    ("mosfet", "AO3415", "ron", 0.034),
    ("mosfet", "AO3401A", "vds_max", 30.0),
    ("mosfet", "IRF520", "ron", 0.27),
    ("mosfet", "IRF520", "qg", 16e-9),
    ("mosfet", "IRF540", "ron", 0.077),
    ("mosfet", "IRF640", "vds_max", 200.0),
    ("mosfet", "IRF640", "ron", 0.18),
    ("mosfet", "IRF830", "ron", 1.5),
    ("mosfet", "IRLZ34", "ron", 0.05),
    ("mosfet", "IRL540", "ron", 0.077),
    ("mosfet", "IRL530", "ron", 0.16),
    ("mosfet", "IRL530", "qg", 28e-9),
    ("mosfet", "IRF9540", "ron", 0.20),
    ("mosfet", "IRF9520", "ron", 0.6),
]


class TestPartDB(unittest.TestCase):
    def test_corrections(self):
        for func_name, part_name, field, expected in CORRECTIONS:
            with self.subTest(func=func_name, part=part_name, field=field):
                row = getattr(partdb, func_name)([part_name])
                self.assertIsNotNone(row)
                actual = row[field]
                if isinstance(expected, (int, float)):
                    self.assertAlmostEqual(actual, expected, delta=max(abs(expected) * 1e-9, 1e-30))
                else:
                    self.assertEqual(actual, expected)

    def test_s9014_datasheet_reference(self):
        path = Path(__file__).resolve().parent.parent / "docs" / "PART-DATA.md"
        rows = [line.strip("| ").split(" | ")[2:] for line in path.read_text(encoding="utf-8").splitlines()
                if line.startswith("| S9014 | ic_max | ")]
        self.assertEqual(rows, [["0.1 A", "p2", "onsemi", "https://www.onsemi.com/download/data-sheet/pdf/ss9014-d.pdf"]])

    def test_unchanged_parts(self):
        unchanged = [
            ("opamp", "LM358", "vos_max", 7e-3),
            ("opamp", "LM358", "ib", -20e-9),
            ("opamp", "TL072", "gbw", 3e6),
            ("comparator", "MCP6541", "out", "pp"),
            ("comparator", "MCP6561", "out", "pp"),
            ("comparator", "TLV7011", "out", "pp"),
            ("adjustable", "LM317", "imax", 1.5),
            ("diode", "1N4148", "bv", 100.0),
            ("diode", "1N4007", "bv", 1000.0),
            ("diode", "1N5819", "bv", 40.0),
            ("diode", "SS14", "bv", 40.0),
            ("bjt", "BC547", "ic_max", 0.1),
            ("bjt", "2N3055", "ic_max", 15.0),
            ("mosfet", "2N7002", "vds_max", 60.0),
            ("mosfet", "IRF540N", "ron", 0.044),
            ("mosfet", "IRFZ44N", "ron", 0.0175),
            ("mosfet", "IRLML2502", "ron", 0.035),
        ]
        for func_name, part_name, field, expected in unchanged:
            with self.subTest(func=func_name, part=part_name, field=field):
                row = getattr(partdb, func_name)([part_name])
                self.assertIsNotNone(row)
                actual = row[field]
                if isinstance(expected, (int, float)):
                    self.assertAlmostEqual(actual, expected, delta=max(abs(expected) * 1e-9, 1e-30))
                else:
                    self.assertEqual(actual, expected)

    def test_the_version_of_a_part_counts(self):
        """A letter behind the number can name another part, for example the IRF540N or the TLV7042."""
        self.assertEqual([partdb.mosfet([n])["ron"] for n in ("IRF540", "IRF540PBF", "IRF540NPBF", "IRF540Z", "IRL540NPBF")], [0.077, 0.077, 0.044, 0.044, 0.05])
        self.assertEqual([partdb.comparator([n])["out"] for n in ("TLV7011", "TLV7041", "TLV7042", "MCP6544", "MCP6549")], ["pp", "oc", "oc", "pp", "oc"])
        self.assertEqual([partdb.diode([n])["bv"] for n in ("PMEG4010EGWJ", "PMEG6030EP", "PMEG2005EJ")], [40.0, 60.0, 20.0])

    def test_max96x_comparator_pattern(self):
        self.assertIsNotNone(partdb.comparator(["MAX961"]))
        self.assertIsNotNone(partdb.comparator(["MAX964"]))
        self.assertIsNone(partdb.comparator(["MAX9961"]))

    def test_reverse_volts_helper(self):
        cases = [
            ("SS310", 100.0),
            ("PMEG2010", 20.0),
            ("PMEG4010", 40.0),
            ("PMEG6010", 60.0),
            ("PMEG4010EGWJ", 40.0),
            ("PMEG10010ELR", 100.0),
            ("MUR1100", 1000.0),
            ("MUR1520", 200.0),
            ("MUR1660CT", 600.0),
            ("STPS1H100", 100.0),
            ("STPS1150", 150.0),
            ("1N4148", None),
        ]
        for name, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(partdb._reverse_volts(name), expected)

    def test_stock_sim_placeholders_use_value_model(self):
        from kispice.kicad.design import Component, Pin, load_xml
        from kispice.kicad.spicefile import KicadNetlist, KicadPart
        from kispice.parts import attach, choose as choosemod
        import tempfile

        def diode_comp(fields, pin_names=("K", "A")):
            c = Component("D1", "1N4148WS", lib="Device", part="D", fields=fields)
            c.pins = {"1": Pin("D1", "1", pin_names[0], net="/K"), "2": Pin("D1", "2", pin_names[1], net="/A")}
            return c

        stock = diode_comp({"Sim.Device": "D", "Sim.Pins": "1=K 2=A"})
        easy = diode_comp({})
        self.assertFalse(stock.explicit_model())
        ms, me = choosemod.choose(stock), choosemod.choose(easy)
        self.assertEqual((ms.origin, ms.title, ms.limits["volts_reverse"]), ("generic", me.title, me.limits["volts_reverse"]))
        self.assertEqual(ms.limits["volts_reverse"], 100.0)
        from kispice.parts.model import Writer
        lines = []
        w = Writer("D1", "D1", lambda p: "k" if p == "1" else "a", lines, lambda b: "B")
        ms.write(w, ms)
        self.assertTrue(any("BV=120" in line for line in lines), lines)

        swapped = diode_comp({"Sim.Device": "D", "Sim.Pins": "1=A 2=K"}, pin_names=("1", "2"))
        self.assertEqual(choosemod.choose(swapped).pins, ("1", "2"))

        q1 = Component("Q1", "2N3904", lib="Transistor_BJT", part="2N3904", fields={"Sim.Device": "NPN", "Sim.Pins": "1=C 2=B 3=E"})
        q1.pins = {"1": Pin("Q1", "1", "E", net="GND"), "2": Pin("Q1", "2", "B", net="/B"), "3": Pin("Q1", "3", "C", net="/C")}
        self.assertFalse(q1.explicit_model())
        mq = choosemod.choose(q1)
        self.assertEqual(mq.origin, "generic")
        self.assertIn("2N3904", mq.title)

        inline = diode_comp({"Sim.Device": "D", "Sim.Params": "Is=1e-9 Rs=2", "Sim.Pins": "1=K 2=A"})
        self.assertTrue(inline.explicit_model())
        lib_d = diode_comp({"Sim.Device": "D", "Sim.Library": "missing.lib", "Sim.Name": "D_EXT", "Sim.Pins": "1=K 2=A"})
        self.assertTrue(lib_d.explicit_model())
        with tempfile.TemporaryDirectory() as tmp:
            nl = KicadNetlist(parts={"D1": KicadPart("D1", "D1", ["2", "1"], "D_EXT")}, includes=["missing.lib"])
            _, missing = attach.schematic_models(nl, Path(tmp))
            self.assertIn("D1", missing)

            bare_nl = KicadNetlist(parts={"D1": KicadPart("D1", "D1", ["2", "1"], "MYD")}, models=[".model MYD D"])
            _, missing2 = attach.schematic_models(bare_nl, Path(tmp))
            self.assertEqual(missing2, {})
            self.assertTrue(bare_nl.parts["D1"].bare_diode)
            mb = choosemod.choose(lib_d, context=choosemod.Context(kicad=bare_nl.parts))
            self.assertEqual(mb.origin, "kicad")
            self.assertEqual(mb.title, "Default diode (no breakdown model)")

    def test_zener_watts_ratings_and_estimates(self):
        from kispice.kicad.design import Component, Pin
        from kispice.parts import choose as choosemod

        def zener(val, fp=""):
            c = Component("D1", val, lib="Device", part="D_Zener", footprint=fp)
            c.pins = {"1": Pin("D1", "1", "K", net="/V"), "2": Pin("D1", "2", "A", net="GND")}
            return choosemod.choose(c)

        self.assertEqual((zener("BZX84C5V1").limits["watts"], zener("BZX84C5V1").limits.get("watts_estimate")), (0.25, None))
        self.assertEqual((zener("1N4733A").limits["watts"], zener("1N4733A").limits.get("watts_estimate")), (1.0, None))
        self.assertEqual((zener("MMSZ5231B").limits["watts"], zener("MMSZ5231B").limits.get("watts_estimate")), (0.5, None))
        est = zener("5V1", "Diode_SMD:D_SOD-323")
        self.assertEqual((est.limits["watts"], est.limits.get("watts_estimate")), (0.2, 1.0))
        unknown = zener("5V1", "")
        self.assertNotIn("watts", unknown.limits)

    def test_bat85_forward_voltage_at_10ma(self):
        from kispice.kicad.design import Component, Pin
        from kispice.parts import choose
        from kispice.parts.model import Writer
        from tests import ngrun

        pins = {"1": Pin("D1", "1", "K", "passive", "0"), "2": Pin("D1", "2", "A", "passive", "anode")}
        comp = Component("D1", "BAT85", lib="Diode", part="BAT85", pins=pins)
        model = choose.choose(comp)
        self.assertEqual(model.p("Vf"), 0.227)
        if ngrun.installed():
            from kispice.ngspice.deck import OPTIONS, TRAN_OPTIONS, options_line
            lines = ["* bat85", options_line("temp=27", OPTIONS["normal"], TRAN_OPTIONS["normal"]), "I1 0 anode 10m"]
            model.write(Writer("D1", "d1", lambda n: pins[n].net, lines, lambda block: ""), model)
            lines.append(".op")
            lines.append(".end")
            vec, log, ok = ngrun.run("\n".join(lines))
            self.assertTrue(ok, log)
            vf = vec["anode"][0]
            self.assertAlmostEqual(vf, 0.309, delta=0.02)
            self.assertLessEqual(vf, 0.40)

    def test_match_provenance_titles(self):
        from kispice.kicad.design import Component, Pin
        from kispice.parts import choose

        dpins = {"1": Pin("D1", "1", "K", "passive", "k"), "2": Pin("D1", "2", "A", "passive", "a")}
        opins = {
            "1": Pin("U1", "1", "OUT", "output", "out"),
            "2": Pin("U1", "2", "-", "input", "inm"),
            "3": Pin("U1", "3", "+", "input", "inp"),
            "4": Pin("U1", "4", "V-", "power_in", "vee"),
            "8": Pin("U1", "8", "V+", "power_in", "vcc"),
        }
        cases = [
            (Component("D1", "~", lib="Diode", part="1N4148", pins=dpins), "Value empty; using 1N4148 symbol model"),
            (Component("D1", "", lib="Diode", part="1N4148", pins=dpins), "Value empty; using 1N4148 symbol model"),
            (Component("D1", "DOESNOTEXIST", lib="Diode", part="1N4148", pins=dpins), "Value not recognized; using 1N4148 symbol model"),
            (Component("D1", "1N4148-BAD", lib="Diode", part="1N4148", pins=dpins), "Generic 1N4148-family model"),
            (Component("D1", "1N4148W", lib="Diode", part="1N4148", pins=dpins), "Generic 1N4148-family model"),
            (Component("U1", "LM358XZZ", lib="Amplifier_Operational", part="LM358", pins=opins), "Generic LM358-family model"),
            (Component("U1", "LM358DR", lib="Amplifier_Operational", part="LM358", pins=opins), "Generic LM358-family model"),
        ]
        for comp, expected in cases:
            with self.subTest(value=comp.value, part=comp.part):
                model = choose.choose(comp)
                self.assertIn(expected, model.title)
                self.assertNotIn("typical values of", model.title)
                self.assertIsNotNone(model.write)


if __name__ == "__main__":
    unittest.main()
