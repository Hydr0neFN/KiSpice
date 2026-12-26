"""Windows network paths named by a project must not be opened or handed to kicad-cli."""

import base64
import builtins
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kispice import bench as benchmod
from kispice import kicad, safety
from kispice.kicad import cli, network, sexpr
from kispice.kicad.design import Component, Design, Pin
from kispice.kicad.schematic import Schematic, find_root
from kispice.kicad.spicefile import KicadNetlist
from kispice.ltspice import library
from kispice.ngspice.deck import Builder, DeckError
from kispice.parts import attach

HOST = "server.invalid"
UNC_PATHS = (
    r"\\server.invalid\share\x.lib",
    "//server.invalid/share/x.lib",
    r"\/server.invalid\share\x.lib",
    r"/\server.invalid/share/x.lib",
    r"\\?\UNC\server.invalid\share\x.lib",
    r"\\.\pipe\server.invalid",
)
MSG_PART = "is on another computer. KiSpice does not open it, because Windows would send your login to that computer."


def _is_network_arg(value) -> bool:
    text = str(value)
    if HOST in text.lower():
        return True
    if text.startswith("\\\\?\\C:"):
        return False
    if text.startswith((r"\\", "//", r"\/", "/\\")):
        return True
    return False


def _minimal_sch(extra: str = "") -> str:
    return (
        '(kicad_sch (version 20231120) (generator "eeschema")\n'
        '  (uuid "00000000-0000-0000-0000-000000000001")\n'
        "  (paper \"A4\")\n"
        "  (lib_symbols)\n"
        "%s"
        ")\n" % extra
    )


NET = "//server.invalid/s"
ROW = '(sym_lib_table (version 7) (lib (name "N")(type "%s")(uri "%s")(options "")(descr "")))'


class Case:
    """A small project in a folder of its own."""

    def __init__(self, test: unittest.TestCase, version: int = 20250114):
        self.test = test
        self.folder = Path(tempfile.mkdtemp(prefix="kispice-net-"))
        test.addCleanup(shutil.rmtree, str(self.folder), True)
        self.root = self.folder / "p.kicad_sch"
        self.text = '(kicad_sch (version %d) (uuid "1") (lib_symbols)' % version
        self.settings = {}
        self.project = None

    def write(self, name: str, text: str) -> None:
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode())

    def symbol(self, *fields) -> None:
        quoted = "".join('(property "%s" "%s")' % (n, v.replace("\\", "\\\\").replace('"', '\\"')) for n, v in fields)
        self.text += '(symbol (lib_id "Device:R") (at 0 0 0) (uuid "4") (property "Reference" "R1")%s)' % quoted

    def sheet(self, name: str) -> None:
        self.text += '(sheet (uuid "2") (property "Sheetname" "s") (property "Sheetfile" "%s"))' % name.replace("\\", "\\\\")

    def save(self) -> None:
        self.write("p.kicad_sch", self.text + ")")
        self.write("p.kicad_pro", json.dumps(self.settings) if self.project is None else self.project)

    def allowed(self) -> None:
        self.save()
        schematic = Schematic(self.root)
        for trees in (schematic.trees, None):
            kicad.Exports(self.root, schematic.files, kicad=kicad.KiCad(cli=["kicad-cli"]), trees=trees)._test_names()

    def refused(self, reason: str = "another computer") -> None:
        with self.test.assertRaises(safety.Refused) as found:
            self.allowed()
        self.test.assertIn(reason, str(found.exception))


class NetworkPathRules(unittest.TestCase):
    def setUp(self):
        self._old_win = safety.IS_WINDOWS
        self._old_env = os.environ.pop("KISPICE_NETWORK_FILES", None)
        safety.IS_WINDOWS = True
        trusted = mock.patch.object(safety, "_trusted", set())
        trusted.start()
        self.addCleanup(trusted.stop)

        self._real_stat = os.stat
        self._real_isfile = os.path.isfile
        self._real_exists = os.path.exists
        self._real_open = builtins.open
        self._real_resolve = Path.resolve

        def guard(fn, name):
            def wrapped(path, *args, **kwargs):
                if _is_network_arg(path):
                    raise AssertionError("%s was called on network path %r" % (name, path))
                return fn(path, *args, **kwargs)
            return wrapped

        self._patches = [
            mock.patch("os.stat", side_effect=guard(self._real_stat, "os.stat")),
            mock.patch("os.path.isfile", side_effect=guard(self._real_isfile, "os.path.isfile")),
            mock.patch("os.path.exists", side_effect=guard(self._real_exists, "os.path.exists")),
            mock.patch("builtins.open", side_effect=guard(self._real_open, "open")),
            mock.patch.object(Path, "resolve", autospec=True, side_effect=guard(self._real_resolve, "Path.resolve")),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        safety.IS_WINDOWS = self._old_win
        if self._old_env is None:
            os.environ.pop("KISPICE_NETWORK_FILES", None)
        else:
            os.environ["KISPICE_NETWORK_FILES"] = self._old_env

    def test_separator_mixes_and_device_forms(self):
        for path in UNC_PATHS:
            with self.subTest(path=path):
                self.assertTrue(safety.network_host(path))
                with self.assertRaises(safety.Refused) as ctx:
                    safety.refuse_network(path)
                self.assertIn(MSG_PART, str(ctx.exception))
        self.assertEqual(safety.network_host(r"\\?\UNC\server.invalid\share\x.lib"), HOST)
        self.assertEqual(safety.network_host(r"C:\project\x.lib"), "")
        self.assertEqual(safety.network_host(r"\\?\C:\project\x.lib"), "")

        self.assertEqual(safety.network_host("\\\\?\\UNC\\\\"), "?")
        self.assertEqual(safety.network_host("\0" + NET), HOST)

    def test_a_computer_that_the_user_named_and_the_switch(self):
        for given in (r"C:\project", "", r"\\?\GLOBALROOT\Device\x", r"\\.\pipe\x", "\\\\?\\UNC\\\\"):
            safety.trust(given)
        self.assertEqual(safety._trusted, set())
        safety.trust(r"\\SERVER.INVALID\project")
        for path in UNC_PATHS[:5] + (r"\\?\UNC\Server.Invalid\share\x.lib",):
            safety.refuse_network(path)
        for path in (r"\\other.invalid\share\x.lib", r"\\server.invalid@80\x.lib", r"\\.\pipe\server.invalid", r"\\?\GLOBALROOT\Device\LanmanRedirector\server.invalid\s\x.lib"):
            with self.assertRaises(safety.Refused):
                safety.refuse_network(path)
        os.environ["KISPICE_NETWORK_FILES"] = "1"
        safety.refuse_network(r"\\other.invalid\share\x.lib")

    def test_a_project_on_a_file_server(self):
        p = Case(self)
        p.save()
        full = Path(r"\\server.invalid\s\p.kicad_sch")  # Windows gives this name for Z:\p.kicad_sch
        with mock.patch.object(Path, "resolve", lambda *a: full), mock.patch.object(Path, "is_dir", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):  # find_root() goes on to look at the file
                find_root(p.root)
        self.assertEqual(safety._trusted, {HOST})
        p.symbol(("Sim.Library", NET + "/a.lib"))
        with mock.patch.object(network.Names, "files", lambda *a: []):
            p.allowed()
        p.symbol(("Sim.Library", "//other.invalid/s/a.lib"))
        p.refused()

    def test_linux_has_no_effect(self):
        safety.IS_WINDOWS = False
        for path in UNC_PATHS:
            self.assertEqual(safety.network_host(path), "")
            safety.refuse_network(path)

    def test_safety_full_paths_and_file_fault(self):
        folder = Path(tempfile.mkdtemp(prefix="kispice-net-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        line = '.model m filesource (file="%s" amploffset=[0] amplscale=[1] timeoffset=0 timescale=1)'
        for path in UNC_PATHS[:5]:
            full = safety.full_paths(line % path, folder)
            self.assertEqual(full, line % path)
            problem = safety.fault(full)
            self.assertIn(MSG_PART, problem)

    def test_a_sheet_on_another_computer_is_refused_before_kispice_opens_it(self):
        for path in UNC_PATHS:
            with self.subTest(path=path):
                p = Case(self)
                p.sheet(path)
                p.save()
                with self.assertRaises(safety.Refused) as ctx:
                    Schematic(p.root)
                self.assertIn(MSG_PART, str(ctx.exception))

    def test_datasheet_url_allowed(self):
        folder = Path(tempfile.mkdtemp(prefix="kispice-net-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        sch = folder / "ds.kicad_sch"
        sch.write_text(_minimal_sch(
            '  (symbol (lib_id "Device:R") (at 0 0 0) (unit 1)\n'
            '    (uuid "00000000-0000-0000-0000-000000000004")\n'
            '    (property "Reference" "R1" (at 0 0 0))\n'
            '    (property "Value" "1k" (at 0 0 0))\n'
            '    (property "Datasheet" "//www.example.com/x.pdf" (at 0 0 0))\n'
            '  )\n'
        ), encoding="utf-8")
        self.assertEqual(len(Schematic(sch).pages), 1)

    def test_no_export_starts_kicad_cli(self):
        p = Case(self)
        p.settings["schematic"] = {"page_layout_descr_file": NET + "/a.kicad_wks"}
        p.save()
        fake = kicad.KiCad(cli=["kicad-cli"], version="9.0.0")
        exports = kicad.Exports(p.root, [p.root], kicad=fake)
        with mock.patch.object(fake, "run", side_effect=AssertionError("kicad-cli should not run")):
            for method in (exports.netlist, exports.spice, exports.svg_dir):
                with self.assertRaises(safety.Refused):
                    method()

    def test_kispice_opens_no_file_that_the_netlist_of_kicad_includes(self):
        p = Case(self)
        text = '.include "%s"\n.include "%s/m.cache"\n' % (UNC_PATHS[0], p.folder.as_posix())
        p.write("new.cir", text)
        p.write("m.cache", "* the model")
        cli._take_includes(p.folder / "new.cir", p.folder)
        self.assertEqual((p.folder / "new.cir").read_text("utf-8").split("\n"), ['.include "%s"' % UNC_PATHS[0], "* the model", ""])

    # Each of these names made kicad-cli 10.0.8 open a connection, or it is one step away from a name that did.

    def test_the_model_file_of_a_symbol(self):
        x = {"X": NET, "": NET, "S": "/", "B": "{slash}", "brace": "{", "TITLE": "a", "KICAD9_SYMBOL_DIR": NET, "USERPROFILE": "a"}
        for name in UNC_PATHS + (
            "\\??\\UNC\\server.invalid\\s\\a.lib", " " + NET + "/a.lib", "${X}/a.lib", "${S}${S}server.invalid/s/a.lib", "${B}${B}server.invalid/s/a.lib",
            "{slash}{slash}server.invalid{slash}s{slash}a.lib", "{brace}slash}{brace}slash}server.invalid/s/a.lib", "$(X)/a.lib", "$X/a.lib", "%X%/a.lib", "%/%/server.invalid/s/a.lib", "%A-B%/a.lib", "%p/a.lib", "50% a.lib", "a$.lib", "\0" + NET + "/a.lib", "%X/a.lib", "$/a.lib", "\\$-a.lib", "{space}a.lib",
            "//./C:/../UNC/server.invalid/s/a.lib", "//?/C:/../UNC/server.invalid/s/a.lib", "\\\\?\\C:\\models\\a.lib", "server.invalid:/s/a.lib", "file:" + NET + "/a.lib",
            "a/..//server.invalid/s/a.lib", ".//server.invalid/s/a.lib", "${KICAD9_3RD_PARTY}/../a.lib", "${SLASH_OF_USER}/server.invalid/s/a.lib", "${TWO_STEPS}/a.lib", "kicad-embed://a/../../b.lib",
            '@{"' + NET + '/a.lib"}', "${Foo}", "${R5:Foo}", "${foo}/a.lib", "${brace}X}/a.lib", "${TITLE}/a.lib", "${KICAD9_SYMBOL_DIR}/a.lib", "${USERPROFILE}/a.lib",
            "${KIPRJMOD}.server.invalid/a.lib", "${KIPRJMOD}//server.invalid/a.lib", "${unknown}/a.lib",
        ):
            for field in ("Sim.Library", "Spice_Lib_File", "sim.library"):
                with self.subTest(name=name, field=field), mock.patch.dict(os.environ, {"USERPROFILE": "C:/Users/a", "SLASH_OF_USER": "\\", "TWO_STEPS": "C:/a%X%"}):
                    p = Case(self)
                    p.settings["text_variables"] = x
                    p.symbol((field, name), ("Foo", NET))
                    p.refused()

    def test_the_text_of_the_schematic_is_read_as_kicad_reads_it(self):
        sheet = '(sheet (uuid "2") (property "Sheetname" "s") (property "Sheetfile" "%s"))' % (NET + "/a.kicad_sch")
        for text in (
            '(symbol (at 0 0 0) (property "Sim.Library" "\\x2f\\x2Fserver.invalid/s/a.lib"))', '(symbol (at 0 0 0) (property "Sim.Library" "\\057\\57server.invalid/s/a.lib"))',
            '(symbol (at 0 0 0) (property private "Sim.Library" "%s/a.lib"))' % NET, '(symbol (at 0 0 0) (property "Sim.Library"\0"%s/a.lib"))' % NET,
            '(generator \r#x) %s\n' % sheet, '(generator x") %s (generator_version "y")' % sheet, sheet.replace('"Sheetfile"', '"private" "Sheetfile"'), '(lib_symbols (symbol "a" (property "Sim.Library" "%s/a.lib")))' % NET,
            '\n# "\n%s\n# "\n' % sheet, sheet.replace("Sheetfile", "Sheet file"), sheet.replace("Sheetfile", "sheetfile"),
        ):
            with self.subTest(text=text):
                p = Case(self)
                p.text += text
                p.refused()

    def test_a_sheet_with_two_file_names(self):
        p = Case(self)
        p.text += '(sheet (uuid "2") (property "Sheetname" "s") (property "Sheetfile" "a.kicad_sch") (property "Sheetfile" "b.kicad_sch"))'
        p.refused("more than one file name")

    def test_an_old_sheet_takes_its_second_field(self):
        p = Case(self, version=20200310)
        p.text += '(sheet (uuid "2") (property "Sheet name" "s") (property "Foo" "%s/a.kicad_sch"))' % NET
        p.refused()
        p = Case(self)
        p.text += '(version 20200310) (sheet (uuid "2") (property "Sheet name" "s") (property "private" "%s/a.kicad_sch"))' % NET
        p.refused()

    def test_a_sheet_behind_a_variable_is_read_too(self):
        for name in ("${D}/sub.kicad_sch", "${KIPRJMOD}/in/sub.kicad_sch"):
            p = Case(self)
            p.settings["text_variables"] = {"D": "in"}
            p.sheet(name)
            p.write("in/sub.kicad_sch", '(kicad_sch (version 20250114) (uuid "3") (symbol (at 0 0 0) (property "Sim.Library" "a.lib")))')
            p.save()
            self.assertEqual([page.file.name for page in Schematic(p.root).pages], ["p.kicad_sch", "sub.kicad_sch"])
            p.allowed()
            p.write("in/sub.kicad_sch", '(kicad_sch (version 20250114) (uuid "3") (symbol (at 0 0 0) (property "Sim.Library" "%s/a.lib")))' % NET)
            p.refused()

    def test_the_second_top_level_sheet(self):
        p = Case(self)
        p.write("evil.kicad_sch", '(kicad_sch (version 20250114) (uuid "3") (symbol (at 0 0 0) (property "Sim.Library" "%s/a.lib")))' % NET)
        p.settings["schematic"] = {"top_level_sheets": [{"filename": n + ".kicad_sch", "name": n, "uuid": n} for n in ("evil", "p")]}
        p.refused()
        p.settings["schematic"]["top_level_sheets"][0]["filename"] = "${KIPRJMOD}/evil.kicad_sch"
        p.refused("a variable in the file name")

    def test_the_files_that_a_model_file_includes(self):
        for line in ('.include "%s/b.lib"', ".include '%s/b.lib'", ".inc %s/b.lib", '.INCLUDE "%s/b.lib"', '.includexyz "%s/b.lib"', '.include\n+ "%s/b.lib"', '* c\r.include "%s/b.lib"',
                     '(.include "%s/b.lib"', ',.include "%s/b.lib"', '=.include "%s/b.lib"', '.include\n* c\n\n(+ "%s/b.lib"', '.include "b.lib" "%s/b.lib"', '.include "%s/b.lib', '* c\n+ .include "%s/b.lib"'):
            with self.subTest(line=line):
                p = Case(self)
                p.write("a.lib", line % NET + "\n.subckt m 1 2\nR1 1 2 1k\n.ends\n")
                p.symbol(("Sim.Library", "a.lib"))
                p.refused()
        text = '.include "%s/b.lib"\n' % NET
        for data in [(mark + text).encode(codec) for mark in ("", "\ufeff") for codec in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be")] + [b'.include "b.lib"\n']:
            p = Case(self)
            (p.folder / "a.lib").write_bytes(data)
            p.write("b.lib", '.include "a.lib"\n.include "${X}/c.lib"\n')
            p.settings["text_variables"] = {"X": NET}
            p.symbol(("Sim.Library", "${KIPRJMOD}/a.lib"))
            p.refused()

    def test_the_lines_that_continue_an_include(self):
        evil = NET + "/b.lib"
        for text, names in (
            (".include\n+ %s" % evil, [evil]), (".include\n* c\n\n+ %s" % evil, [evil]), (".include a.lib\n+ .include %s" % evil, ["a.lib", evil]),
            ("* .include\n+ %s" % evil, [evil]), ("* .include\n* .include x\n\n+ %s" % evil, [evil]), (".include\n* .include %s\n+ a.lib" % evil, ["a.lib", evil]),
            ("* .include x\n+ y", []), (".include a.lib\nR1 1 2 1k\n+ %s" % evil, ["a.lib"]), ("* .include x\nR1 1 2 1k\n+ %s" % evil, []),
        ):
            with self.subTest(text=text):
                self.assertEqual(sorted(network._includes(text.encode())), sorted(names))

    def test_a_large_or_damaged_file_takes_no_long_time(self):
        """Some of these took minutes, because the time rose with the square of the length."""
        p = Case(self)
        p.write("sym-lib-table", "\n" * 300000 + "#")
        start = time.perf_counter()
        for text in ("* see x.include\n" * 20000, ".include a.lib\n" + "\n" * 300000, ".include\n" + "+ .include a.lib\n" * 20000, "* .include\n" + "+ .include a.lib\n" * 20000, ".inc" * 80000):
            network._includes(text.encode())
        for text in ('(a %s"x")' % ("a" * 300000), '(a "%s' % ('\\"' * 150000), "(a " + "|" * 300001):
            self.assertFalse(sexpr.is_usual(text))
        self.assertEqual(network.read_tree(p.folder / "sym-lib-table"), [])
        self.assertLess(time.perf_counter() - start, 20)

    def test_files_that_name_themselves_in_a_longer_way_each_time(self):
        p = Case(self)
        for name in ("a", "b"):
            p.write(name + "/x", "")
        p.write("a.lib", '.include "a/../a.lib"\n.include "b/../a.lib"\n')
        p.symbol(("Sim.Library", "a.lib"))
        p.write("sym-lib-table", ROW % ("Table", "a/../sym-lib-table") + "\n")
        with mock.patch.object(network, "_includes", side_effect=network._includes) as read:
            p.allowed()
        self.assertEqual(read.call_count, 2)  # one for each way that allowed() makes an export
        p.write("a.lib", '.include "b/../a.lib"\n.include "%s/b.lib"\n' % NET)
        p.refused()

    def test_a_table_with_only_a_comment_and_a_very_deep_project_file(self):
        p = Case(self)
        p.write("sym-lib-table", "# nothing\n\n  # here\n")
        p.allowed()
        p.write("sym-lib-table", "# a table\n" + ROW % ("KiCad", NET + "/a.kicad_sym"))
        p.refused()
        p = Case(self)
        for depth in (500, 100000):
            p.project = '{"a": ' + "[" * depth + "]" * depth + "}"
            try:
                p.allowed()
            except safety.Refused as exc:
                self.assertIn("cannot read p.kicad_pro", str(exc))

    def test_a_model_file_in_the_schematic(self):
        bad, good = ('.include "%s/b.lib"\n' % NET).encode(), b"* https://example.com\n.subckt m 1 2\n.ends\n"
        for data, inside in ((bad, True), (good, True), (bad, False)):
            p = Case(self)
            p.symbol(("Sim.Library", "kicad-embed://a.lib" if inside else "a.lib"))
            p.text += '(embedded_files (file (name "a.lib") (type other) (data |%s|) (checksum "0")))' % base64.b64encode(data).decode()
            with mock.patch.object(network, "_unpack", lambda data, programs: data):
                if data is bad and inside:
                    p.refused()
                else:
                    p.allowed()
        p = Case(self)
        p.symbol(("Sim.Library", "b.lib"))
        p.write("b.lib", '.include "kicad-embed://a.lib"\n')
        p.text += '(embedded_files (file (name "a.lib") (type other) (data |%s|) (checksum "0")))' % base64.b64encode(bad).decode()
        with mock.patch.object(network, "_unpack", lambda data, programs: data):
            p.refused()
        p = Case(self)
        p.symbol(("Sim.Library", "kicad-embed://a.lib"))
        p.text += '(embedded_files (file (name "a.lib") (type other) (data |AAAA|) (checksum "0")))'
        p.refused("cannot read the file a.lib")

    def test_the_library_of_kicad_unpacks_a_model_file(self):
        found = kicad.find().cli
        programs = Path(found[0]).resolve().parent if found else Path()
        if os.name != "nt" or not (programs / "zstd.dll").is_file():
            self.skipTest("needs KiCad on Windows")
        packed = base64.b64decode("KLUv/SAjGQEAKiBtYWRlIGZvciBhIHRlc3QKLmluY2x1ZGUgImIubGliIgo=")
        self.assertEqual(network._unpack(packed, programs), b'* made for a test\n.include "b.lib"\n')
        for wrong in (packed[:-3], b"", b"abc"):
            with self.assertRaises(ValueError):
                network._unpack(wrong, programs)

    def test_the_drawing_sheet(self):
        for text in (
            '{"schematic": {"page_layout_descr_file": "%s/a.kicad_wks"}}', '// c\n{"schematic": /* c */ {"page_layout_descr_file": "%s/a.kicad_wks"}}',
            '{"text_variables": {"X": "%s"}, "schematic": {"page_layout_descr_file": "${X}/a.kicad_wks"}}',
        ):
            p = Case(self)
            p.project = text % NET
            p.refused()
        for text, reason in (('{"schematic": ', "Expecting value"), ('// \0{"schematic": {}}', "control character"), ('{"schematic": {}, "schematic": {}}', "two times")):
            p = Case(self)
            p.project = text
            p.refused(reason)

    def test_the_table_of_symbol_libraries(self):
        for uri in (NET + "/t", "${X}/t", "${KIPRJMOD}/nest"):
            for kind in ("Table", "KiCad"):
                p = Case(self)
                p.settings["text_variables"] = {"X": NET}
                p.write("sym-lib-table", ROW % ("Table", uri))
                p.write("nest", ROW % (kind, NET + "/x"))
                p.refused()
        p = Case(self)
        p.write("sym-lib-table", (ROW % ("KiCad", "nest")).replace('(uri', '(type "Table")(uri'))
        p.write("nest", ROW % ("KiCad", NET + "/x"))
        p.refused()
        p.write("sym-lib-table", "(sym_lib_table (lib ")
        p.refused("cannot read the library table")
        p.write("sym-lib-table", '(sym_lib_table (lib x"))')
        p.refused("KiSpice cannot be sure how KiCad reads sym-lib-table")

    def test_usual_projects_are_allowed(self):
        with mock.patch.dict(os.environ, {"MY_MODELS": self.id()}):
            for name in ("a.lib", "models/a.lib", "../a.lib", "${KIPRJMOD}/a.lib", "${KICAD9_SYMBOL_DIR}/a.lib", "${MY_MODELS}/a.lib", "${D}/a.lib", "C:/models/a.lib", "C:\\\\models\\\\a.lib", "模型 (1)/a&b+c,d;e='f'~!#.lib", ""):
                with self.subTest(name=name):
                    p = Case(self)
                    p.settings["text_variables"] = {"D": "models", "NOTE": "see //here", "COST": "$5"}
                    p.symbol(("Sim.Library", name), ("Datasheet", "//www.example.com/x.pdf"), ("Note", "${X} costs $5"))
                    p.write("a.lib", '* .include <path>/b.lib or .INC "$X" is a comment\n.include "b.lib" ; the user\'s 5 %, isn\'t it?\n.lib "c.lib" tt\n')
                    p.write("b.lib", '.include "a.lib"\n')
                    p.write("sym-lib-table", ROW % ("KiCad", "${KIPRJMOD}/x.kicad_sym") + "\n")
                    p.allowed()
        p = Case(self)
        p.project = ""
        p.write("sym-lib-table", "")
        p.allowed()
        p.project = "\ufeff{}"
        p.allowed()
        (p.folder / "p.kicad_pro").unlink()
        kicad.Exports(p.root, [p.root], kicad=kicad.KiCad(cli=["kicad-cli"]))._test_names()

    def test_a_path_that_the_user_gave_in_kicad(self):
        p = Case(self)
        p.symbol(("Sim.Library", "${LIBS_OF_USER}/a.lib"))
        p.refused("cannot work out")
        p.write("config/10.0/kicad_common.json", json.dumps({"environment": {"vars": {"LIBS_OF_USER": str(p.folder / "libs")}}}))
        with mock.patch.dict(os.environ, {"KICAD_CONFIG_HOME": str(p.folder / "config")}):
            p.allowed()
            p.write("libs/a.lib", '.include "%s/b.lib"' % NET)
            p.refused()

    def test_the_user_can_switch_the_guard_off(self):
        p = Case(self)
        p.symbol(("Sim.Library", NET + "/a.lib"))
        p.refused()
        with mock.patch.dict(os.environ, {"KISPICE_NETWORK_FILES": "1"}):
            p.allowed()
        safety.IS_WINDOWS = False
        p.allowed()

    def test_library_include_and_attach_refused(self):
        folder = Path(tempfile.mkdtemp(prefix="kispice-net-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        with self.assertRaises(safety.Refused):
            library.find_file(UNC_PATHS[0], str(folder / "root.kicad_sch"), [])
        with self.assertRaises(safety.Refused):
            library.load(UNC_PATHS[1])

        top = library.parse_text('.subckt s 1 2\n.include "%s"\nR1 1 2 1k\n.ends s\n' % UNC_PATHS[0], str(folder / "top.lib"))
        got = library.extract("s", [top], [])
        self.assertTrue(any(MSG_PART in m for m in got.missing))

        netlist = KicadNetlist(includes=[UNC_PATHS[0]])
        attach.schematic_models(netlist, folder)
        self.assertTrue(any(MSG_PART in d for d in netlist.dropped))
        self.assertEqual(netlist.files, [])

        comp = Component("U1", "X", "lib", "part", pins={"1": Pin("U1", "1", "A", "n1")})
        model = attach.bind(comp, {"type": "file", "path": UNC_PATHS[0]}, folder, attach.LtspiceLibrary())
        self.assertIn(MSG_PART, model.issue)
        self.assertEqual(model.files, [])

    def test_csv_source_and_file_stat_refused(self):
        folder = Path(tempfile.mkdtemp(prefix="kispice-net-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        design = Design(name="t", components={}, nets={"GND": [], "IN": []}, ground="GND", nodes={"GND": "0", "IN": "in"})
        bench = benchmod.empty()
        bench["sources"] = [{
            "id": "V1", "type": "generator", "plus": "IN", "minus": "GND", "shape": "csv",
            "file": UNC_PATHS[0], "on": True, "rout": 1.0,
            "offset": 0.0, "amplitude": 1.0, "frequency": 1.0, "phase": 0.0, "duty": 0.5, "edge": 0.0, "delay": 0.0,
        }]
        builder = Builder(design, {}, bench, folder=folder)
        with self.assertRaises(DeckError) as ctx:
            builder._points(bench["sources"][0])
        self.assertIn(MSG_PART, str(ctx.exception))
        self.assertIsNone(kicad.file_stat(Path(UNC_PATHS[1])))


if __name__ == "__main__":
    unittest.main()
