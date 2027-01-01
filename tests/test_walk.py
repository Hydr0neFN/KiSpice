"""Regression tests for the first-time user walk fixes (F2, F7, F8, F11, M3, M4, M6, M7, M9, M10, M11)."""

from __future__ import annotations

import io
import json
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import __main__ as cli
from kispice import bench, terminal, values
from kispice.kicad.design import Component, Pin
from kispice.ltspice.library import Entry
from kispice.parts import attach, chip, ibis, touchstone
from kispice.project import Project
from tests import ngrun

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "sensor-board"


def _cli(*argv: str):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def _bead_s2p() -> str:
    """Small 2-port Touchstone file for a ferrite bead starting at 1 MHz."""
    import math
    rows = ["# MHZ S RI R 50"]
    for i in range(16):
        f = 1e6 * 10 ** (i / 6)
        x = 2 * math.pi * f * 1.5e-6
        under = 600 ** 2 + x ** 2
        re_, im = 0.15 + 600 * x ** 2 / under, 600 ** 2 * x / under
        size = (re_ + 100) ** 2 + im ** 2
        s11 = ((re_ * (re_ + 100) + im ** 2) / size, 100 * im / size)
        s21 = (100 * (re_ + 100) / size, -100 * im / size)
        rows.append(" ".join("%.6g" % v for v in (f / 1e6, s11[0], s11[1], s21[0], s21[1], s21[0], s21[1], s11[0], s11[1])))
    return "\n".join(rows) + "\n"


def _minimal_ibis(package: bool = True, pin_rlc: bool = False) -> str:
    pkg = ["[Package]", "R_pkg 0.1 NA NA", "L_pkg 2nH NA NA", "C_pkg 1pF NA NA"] if package else []
    pin_head = "[Pin] signal_name model_name R_pin L_pin C_pin" if pin_rlc else "[Pin] signal_name model_name"
    pin_tail = " 0.1 2nH 1pF" if pin_rlc else ""
    return "\n".join([
        "[IBIS Ver] 3.2",
        "[File Name] tiny.ibs",
        "[File Rev] 1",
        "[Component] TINY",
        "[Manufacturer] test",
        *pkg,
        pin_head,
        "1 A IN" + pin_tail,
        "2 Y OUT" + pin_tail,
        "3 GND GND",
        "4 VCC POWER",
        "[Model] IN",
        "Model_type Input",
        "Vinl = 0.8",
        "Vinh = 2.0",
        "C_comp 3pF NA NA",
        "[Voltage Range] 5 4.5 5.5",
        "[Model] OUT",
        "Model_type Output",
        "C_comp 5pF NA NA",
        "[Voltage Range] 5 4.5 5.5",
        "[Pulldown]",
        "-1 -0.02 -0.01 -0.03",
        "0 0 0 0",
        "5 0.02 0.01 0.03",
        "[Pullup]",
        "-1 0.02 0.01 0.03",
        "0 0 0 0",
        "5 -0.02 -0.01 -0.03",
        "[Ramp]",
        "dV/dt_r 3/1n 2/1.5n 4/0.8n",
        "dV/dt_f 3/1n 2/1.5n 4/0.8n",
        "[End]",
    ]) + "\n"


class UnitCheckTest(unittest.TestCase):
    """F2: reject mismatched unit letters on known parameter units."""

    def test_unit_of_number_and_check_unit(self):
        self.assertEqual(values.unit_of_number("10F"), "F")
        self.assertEqual(values.unit_of_number("100nF"), "F")
        self.assertEqual(values.unit_of_number("10uH"), "H")
        self.assertEqual(values.unit_of_number("4R7"), "ohm")
        self.assertEqual(values.unit_of_number("4F7"), "F")
        self.assertEqual(values.unit_of_number("4.7k"), "")
        self.assertEqual(values.unit_of_number("10f"), "")  # femto prefix
        self.assertEqual(values.unit_of_number("{10k*K}"), "")
        values.check_unit("C1", "10F", "F")
        values.check_unit("R4", "4.7k", "ohm")
        values.check_unit("R4", "10f", "ohm")
        with self.assertRaises(ValueError) as raised:
            values.check_unit("R4", "10F", "ohm")
        self.assertEqual(str(raised.exception), "R4=10F: 10F is a capacitance. R4 needs ohm, for example 4.7k.")

    @unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
    def test_bench_set_value_checks_unit_same_as_cli(self):
        project = Project(EXAMPLE)
        with self.assertRaises(bench.BenchError) as raised:
            bench.set_value(project.bench, "R4", "10F", project.models)
        self.assertEqual(str(raised.exception), "R4=10F: 10F is a capacitance. R4 needs ohm, for example 4.7k.")
        cap = next(ref for ref, m in project.models.items() if m.params and next(iter(m.params.values())).unit == "F")
        bench.set_value(project.bench, cap, "10F", project.models)
        self.assertEqual(values.parse_number(project.bench["parts"][cap]["params"][next(iter(project.models[cap].params))]), 10.0)

    @unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
    def test_cli_set_wrong_unit_refused(self):
        rc, _, err = _cli("run", str(EXAMPLE), "--set", "R4=10F", "--measure", "pp(V(/OUT))")
        self.assertEqual(rc, terminal.ERROR)
        self.assertIn("R4=10F: 10F is a capacitance. R4 needs ohm, for example 4.7k.", err)


@unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
class CliValueErrorsTest(unittest.TestCase):
    """F7: plain CLI errors for bad --set values; braces keep expressions."""

    def test_bad_set_messages(self):
        for bad in ("R4=abc", "R4="):
            with self.subTest(bad=bad):
                rc, _, err = _cli("run", str(EXAMPLE), "--set", bad, "--measure", "pp(V(/OUT))")
                self.assertEqual(rc, terminal.ERROR)
                name, _, val = bad.partition("=")
                self.assertIn("%s=%r is not a number. Examples: 4.7k, 100n, 1M." % (name, val), err)

    def test_a_word_stays_a_word(self):
        rc, out, err = _cli("run", str(EXAMPLE), "--set", "SIG1.shape=square", "--measure", "pp(V(/OUT))")
        self.assertEqual(rc, terminal.PASS, err)
        rc, _, err = _cli("run", str(EXAMPLE), "--set", "SIG1.shape=round", "--measure", "pp(V(/OUT))")
        self.assertEqual(rc, terminal.ERROR)
        self.assertIn("square", err)  # the shapes that KiSpice has

    def test_expression_in_braces_kept(self):
        self.assertEqual(terminal.changes_in(["R4={10k*K}"]), {"R4": "{10k*K}"})
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(ngrun.copy_project(EXAMPLE, Path(folder) / "board"))
            file = next(copy.glob("*.kispice.json"))
            data = json.loads(file.read_text(encoding="utf-8"))
            data["vars"] = [{"name": "K", "value": 2}]
            file.write_text(json.dumps(data), encoding="utf-8")
            for text in ("K*20k", "{K*20k}"):  # an expression with a variable of the bench needs no braces
                rc, _, err = _cli("run", str(copy), "--set", "R4=" + text, "--measure", "pp(V(/OUT))")
                self.assertEqual(rc, terminal.PASS, err)


class ReadmeCommandsTest(unittest.TestCase):
    """F8: README command line examples all parse with PROJECT replaced."""

    def test_readme_command_line_examples_parse(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        section = text.split("## Command line", 1)[1].split("\n## ", 1)[0]
        block = re.search(r"```\n(.*?)\n```", section, re.S).group(1)
        lines = [ln.split("#", 1)[0].strip() for ln in block.splitlines() if ln.strip().startswith("kispice ")]
        self.assertGreaterEqual(len(lines), 10)
        parser = cli.parser()
        for line in lines:
            with self.subTest(line=line):
                self.assertIn("PROJECT", line) if not line.startswith("kispice search ") else None
                parts = [w.strip('"') for w in re.findall(r'"[^"]*"|\S+', line.replace("PROJECT", str(EXAMPLE)))[1:]]
                args = parser.parse_args(parts)
                self.assertTrue(args.command)
        first = text.split("## First steps", 1)[1].split("\n## ", 1)[0]
        self.assertNotIn("python3 -m kispice", first)
        self.assertIn("KiSpice-examples.zip", first)  # no Git is needed for the first steps
        for name in re.findall(r"`kispice open ([\w-]+)`", first):
            self.assertTrue((ROOT / "examples" / name).is_dir(), name)


class SearchStateTextTest(unittest.TestCase):
    """F11: kispice search explains every status value."""

    def test_search_status_labels(self):
        rows = [
            Entry("LT1013", "subckt", "", "binary", "", None, [], "Dual Op Amp", "LT1013", ""),
            Entry("LT9999", "subckt", "", "encrypted", "", None, [], "Encrypted", "LT9999", ""),
            Entry("MISS1", "subckt", "", "missing", "", None, [], "Missing", "MISS1", ""),
            Entry("BADT", "subckt", "", "text", "", None, [], "Bad text", "BADT", ""),
            Entry("GOOD1", "subckt", "", "text", "", None, [], "Good model", "GOOD1", ""),
        ]
        fake = mock.Mock()
        fake.folder = Path(".")
        fake.search.return_value = rows
        fake.problem.side_effect = lambda r: "unsupported" if r.name == "BADT" else ""
        with mock.patch.object(cli, "LTSPICE", fake):
            rc, out, _ = _cli("search", "X")
        self.assertEqual(rc, 0)
        for wanted in ("compiled, only for LTspice", "encrypted, only for LTspice", "no model file", "no translation", "usable"):
            self.assertIn(wanted, out)


class TouchstonePortsTest(unittest.TestCase):
    """M3: port mismatch reports counts per frequency and mentions extension."""

    def test_one_port_data_as_s2p(self):
        text = "# GHz S MA R 50\n1 0.5 0\n2 0.4 -10\n3 0.3 -20\n"
        with self.assertRaises(LookupError) as raised:
            touchstone.parse(text, 2)
        self.assertEqual(str(raised.exception), "The file has 3 numbers for each frequency, but 2 ports need 9. The file extension gives the number of ports.")

    def test_two_port_data_as_s1p(self):
        text = "# GHz S RI R 50\n" + "\n".join("%d 0.1 0 0.9 0 0.9 0 0.1 0" % f for f in (1, 2, 3))
        with self.assertRaises(LookupError) as raised:
            touchstone.parse(text, 1)
        self.assertEqual(str(raised.exception), "The file has 9 numbers for each frequency, but 1 port needs 3. The file extension gives the number of ports.")


class IbisPackageNoteTest(unittest.TestCase):
    """M4: IBIS file without [Package] warns once per chip."""

    def test_missing_package_warns_once(self):
        parsed = ibis.parse(_minimal_ibis(package=False, pin_rlc=False))
        notes = parsed.chips["TINY"].notes
        want = "The file has no [Package] values, so KiSpice uses 0 for R, L and C of the pins."
        self.assertEqual(notes.count(want), 1)

    def test_with_package_or_pin_rlc_no_warning(self):
        for pkg, pin_rlc in ((True, False), (False, True)):
            with self.subTest(pkg=pkg, pin_rlc=pin_rlc):
                parsed = ibis.parse(_minimal_ibis(package=pkg, pin_rlc=pin_rlc))
                self.assertFalse(any("no [Package]" in n for n in parsed.chips["TINY"].notes))


class IbisLogicCharsTest(unittest.TestCase):
    """M11: invalid characters in IBIS logic expression give a syntax error."""

    def test_invalid_chars_in_logic(self):
        parsed = ibis.parse(_minimal_ibis())
        comp = SimpleNamespace(ref="U1", value="TINY", part="TINY", pins={
            "1": SimpleNamespace(number="1", name="A", type="input", net="N1"),
            "2": SimpleNamespace(number="2", name="Y", type="output", net="N2"),
            "3": SimpleNamespace(number="3", name="GND", type="power_in", net="GND"),
            "4": SimpleNamespace(number="4", name="VCC", type="power_in", net="+5V"),
        })
        made = chip.build(parsed, comp, {"name": "TINY", "states": {"2": "???"}}, {"+5V": 5.0})
        self.assertIn("cannot read", made.problem)
        self.assertIn("!", made.problem)
        self.assertIn("if", made.problem)
        self.assertNotIn("no connected signal pin", made.problem)


@unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
class RegulatorSubcktBannerTest(unittest.TestCase):
    """M6: replacing L7805 with a user .subckt hides the false +5V supply suggestion."""

    def test_user_subckt_on_regulator_holds_power_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "board"
            ngrun.copy_project(EXAMPLE, folder)
            models_dir = folder / "kispice-models"
            models_dir.mkdir(exist_ok=True)
            (models_dir / "reg.lib").write_text(
                ".subckt MYREG 1 2 3\nR1 1 2 10k\nV1 3 2 5\n.ends MYREG\n",
                encoding="utf-8",
            )
            project = Project(folder)
            b = bench.empty()
            b["parts"]["U1"] = {"model": {"type": "file", "path": "kispice-models/reg.lib", "name": "MYREG", "pins": [["1", "2", "3"]]}}
            project.set_bench(b, save=False)
            self.assertFalse(project.models["U1"].is_open)
            suggested = [s["plus"] for s in bench.suggest_sources(project.design, project.models, project.bench)]
            self.assertNotIn("+5V", suggested)
            b["parts"]["U1"] = {"model": {"type": "open"}}
            project.set_bench(b, save=False)
            suggested_open = [s["plus"] for s in bench.suggest_sources(project.design, project.models, project.bench)]
            self.assertIn("+5V", suggested_open)


class MissingIncludeAndImportTest(unittest.TestCase):
    """M9, M7/M10: missing include names kispice-models/ + Add a file; import always prints next steps."""

    def test_missing_include_names_folder_and_button(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            lib = folder / "bad.lib"
            lib.write_text(".include missing_helper_cells.lib\n.subckt BADREG 1 2 3\nX1 1 2 3 HELPER_REG\n.ends BADREG\n", encoding="utf-8")
            found = attach.read_model(lib, "BADREG", [folder / "kispice-models"])
            self.assertIn("kispice-models/", found.problem)
            self.assertIn("Add a file", found.problem)
            other = attach.read_model(lib, "BADREG")  # this search does not include kispice-models/, so a file there does not help
            self.assertIn("missing_helper_cells.lib", other.problem)
            self.assertNotIn("kispice-models/", other.problem)
            comp = Component("U1", "x", pins={n: Pin("U1", n, "", "passive", "n" + n) for n in "123"})
            read = lambda: attach.bind(comp, {"type": "file", "path": "bad.lib", "name": "BADREG"}, folder, attach.LtspiceLibrary())  # noqa: E731
            self.assertIn("kispice-models/", read().issue)
            (folder / "kispice-models").mkdir()
            (folder / "kispice-models" / "missing_helper_cells.lib").write_text(".subckt HELPER_REG 1 2 3\nR1 1 2 1k\nR2 2 3 1k\n.ends\n", encoding="utf-8")
            self.assertNotIn("cannot find", read().issue)

    def test_import_prints_next_steps_and_ref_prefix_and_rdc_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "board"
            ngrun.copy_project(EXAMPLE, folder)
            bead = Path(tmp) / "bead.s2p"
            bead.write_text(_bead_s2p(), encoding="utf-8")
            reg = Path(tmp) / "reg.lib"
            reg.write_text(".subckt MYREG IN GND OUT\nR1 IN GND 10k\nV1 OUT GND 5\n.ends MYREG\n", encoding="utf-8")
            rc1, out1, err1 = _cli("import", str(bead), str(folder), "--ref", "FB")
            self.assertEqual(rc1, 0, err1)
            self.assertIn("Place KiSpice:bead in KiCad and check the pin order against the data sheet.", out1)
            self.assertIn("tab Parts", out1)
            self.assertIn("Sim.Params", out1)
            self.assertNotIn("Reference prefix:", out1)

            rc2, out2, err2 = _cli("import", str(reg), str(folder))
            self.assertEqual(rc2, 0, err2)
            self.assertIn("Reference prefix: U. Use --ref LETTERS to choose another", out2)
            self.assertIn("Place KiSpice:MYREG in KiCad and check the pin order against the data sheet.", out2)


if __name__ == "__main__":
    unittest.main()
