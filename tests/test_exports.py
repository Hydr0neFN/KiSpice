"""KiCad exports with different locales, a damaged cache or a bad model."""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from kispice import __main__ as terminal
from kispice.kicad import cli
from kispice.project import Project
from tests import ngrun


SENSOR = Path(__file__).resolve().parents[1] / "examples" / "sensor-board"
SPICE = ("sch", "export", "netlist", "--format", "spice")
XML = ("sch", "export", "netlist", "--format", "kicadxml")
FALLBACK = "KiCad could not export the SPICE netlist. No schematic SPICE models were loaded; KiSpice is using its own models where available."


class ChildLocale(unittest.TestCase):
    def test_effective_locale_and_parent_environment(self):
        def run(command, *, env, timeout, **kwargs):
            if command == ["/usr/bin/locale", "charmap"]:
                self.assertGreater(timeout, 0)
                self.assertLess(timeout, 10)
                effective = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG")
                if effective == "zh_TW.UTF-8":
                    return subprocess.CompletedProcess(command, 0, b"UTF-8\n", b"locale: Cannot set LC_CTYPE\n")
                if effective == "C.UTF-8":
                    return subprocess.CompletedProcess(command, 1, b"UTF-8\n", b"")
                return subprocess.CompletedProcess(command, 0, b"ANSI_X3.4-1968\n" if effective == "C" else b"UTF-8\n", b"")
            started.append(dict(env))
            return subprocess.CompletedProcess(command, 0, b"", b"")

        for values, expected, probes in (
            ({"LANG": "en_US.utf8"}, None, 1),
            ({"LANG": "C", "LC_CTYPE": "en_US.utf8"}, None, 1),
            ({"LANG": "en_US.utf8", "LC_CTYPE": "C"}, "C.utf8", 3),
            ({"LANG": "C", "LC_CTYPE": "C", "LC_ALL": "en_US.utf8"}, "en_US.utf8", 1),
            ({"LANG": "en_US.utf8", "LC_CTYPE": "en_US.utf8", "LC_ALL": "zh_TW.UTF-8"}, "C.utf8", 3),
        ):
            with self.subTest(values=values), mock.patch.dict(os.environ, dict(values, PATH="."), clear=True), \
                 mock.patch.object(cli.os, "name", "posix"), mock.patch.object(cli.shutil, "which", return_value="/usr/bin/locale") as which, \
                 mock.patch.object(cli.subprocess, "run", side_effect=run) as invoke:
                started = []
                before = dict(os.environ)
                cli.KiCad(["kicad-cli"]).run(*XML, "-o", "temp.xml", "電路.kicad_sch")
                which.assert_called_once_with("locale", path=os.defpath)
                self.assertEqual(invoke.call_count, probes + 1)
                self.assertEqual(dict(os.environ), before)
                self.assertEqual(started, [dict(before, LC_ALL=expected) if expected else before])

    def test_unavailable_probe_and_windows_leave_environment_alone(self):
        for platform, locale in (("posix", None), ("posix", "/usr/bin/locale"), ("nt", "/usr/bin/locale")):
            with self.subTest(platform=platform, locale=locale), mock.patch.dict(os.environ, {"LANG": "C"}, clear=True), \
                 mock.patch.object(cli.os, "name", platform), mock.patch.object(cli.shutil, "which", return_value=locale) as which:
                done = subprocess.CompletedProcess(["kicad-cli"], 0, b"", b"")
                timeouts = [subprocess.TimeoutExpired([locale, "charmap"], 2)] * 3 if locale and platform == "posix" else []
                with mock.patch.object(cli.subprocess, "run", side_effect=timeouts + [done]) as invoke:
                    cli.KiCad(["kicad-cli"]).run(*XML, "-o", "temp.xml", "電路.kicad_sch")
                self.assertEqual(invoke.call_count, len(timeouts) + 1)
                self.assertEqual(invoke.call_args.kwargs["env"], {"LANG": "C"})
                self.assertEqual(dict(os.environ), {"LANG": "C"})
                self.assertEqual(which.call_count, int(platform == "posix"))

    def test_lock_retry_keeps_the_locale_and_working_directory(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as name:
            folder = Path(name)
            with mock.patch.dict(os.environ, {"LANG": "C"}, clear=True), mock.patch.object(cli.os, "name", "posix"), \
                 mock.patch.object(cli.shutil, "which", return_value="/usr/bin/locale"), mock.patch.object(cli.subprocess, "run") as run, \
                 mock.patch.object(cli.KiCad, "_start") as start:
                run.side_effect = [subprocess.CompletedProcess([], 0, charmap, b"") for charmap in (b"US-ASCII\n", b"UTF-8\n")]
                start.side_effect = [subprocess.CompletedProcess([], 1, b"", b"/tmp/instances/kicad-cli-10.0"),
                                     subprocess.CompletedProcess([], 0, b"", b"")]
                cli.KiCad(["kicad-cli"]).run(*XML, "-o", "temp.xml", "電路.kicad_sch", cache=folder, cwd=folder)
            self.assertEqual(run.call_count, 2)
            first, retry = start.call_args_list
            self.assertEqual(first.args[2], {"LANG": "C", "LC_ALL": "C.UTF-8", "KICAD_CACHE_HOME": str(folder)})
            env = retry.args[2].copy()
            self.assertFalse(Path(env.pop("TMPDIR")).exists())
            self.assertEqual(env, first.args[2])
            self.assertEqual((first.args[3], retry.args[3]), (folder, folder))

    def test_spice_timeout_names_the_input_and_format(self):
        args = (*SPICE, "-o", "temp.cir", "電路.kicad_sch")
        with mock.patch.object(cli.shutil, "which", return_value=None), \
             mock.patch.object(cli.subprocess, "run", side_effect=subprocess.TimeoutExpired(args, 7)), \
             self.assertRaises(cli.KiCadError) as caught:
            cli.KiCad(["kicad-cli"]).run(*args, timeout=7)
        self.assertEqual(str(caught.exception), "KiCad could not export 電路.kicad_sch in 7 s: kicad-cli sch export netlist --format spice")


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="kispice-exports-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        self.cache = self.folder / "cache"
        env = mock.patch.dict(os.environ, KISPICE_CACHE=str(self.cache))
        env.start()
        self.addCleanup(env.stop)

    def sensor(self, folder="sensor-board", name="sensor-board"):
        target = self.folder / folder
        target.mkdir()
        for suffix in (".kicad_sch", ".kicad_pro", ".kispice.json"):
            shutil.copyfile(SENSOR / ("sensor-board" + suffix), target / (name + suffix))
        return target / (name + ".kicad_sch")

    def op(self, root, env=None):
        done = subprocess.run([sys.executable, "-m", "kispice", "op", str(root), "--json"], capture_output=True, timeout=180, env=env)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", "replace") + done.stdout.decode("utf-8", "replace")[:1000])
        return json.loads(done.stdout), done.stderr.decode("utf-8", "replace")


class Unreadable(Files):
    def test_invalid_exports_fail_cleanly_without_looping(self):
        root = self.sensor()

        def export(*args, **kwargs):
            Path(args[args.index("-o") + 1]).write_bytes(b"<export>")

        info = cli.KiCad(["fake-kicad-cli"], version="10.0.0")
        with mock.patch("kispice.kicad.find", return_value=info), mock.patch.object(info, "run", side_effect=export) as run, \
             mock.patch.object(terminal.log, "failed", wraps=terminal.log.failed) as fault:
            for warm in (False, True):
                with self.subTest(warm=warm):
                    if warm:
                        cached, = self.cache.glob("exports/*/*/netlist.xml")
                        cached.write_bytes(b"garbage")
                    out, err = io.StringIO(), io.StringIO()
                    run.reset_mock()
                    with redirect_stdout(out), redirect_stderr(err):
                        code = terminal.main(["op", str(root), "--json"])
                    self.assertEqual(code, 2)
                    self.assertEqual(err.getvalue(), "error: KiCad exported an unreadable netlist for %s.\n" % root)
                    self.assertEqual(out.getvalue(), "")
                    self.assertEqual(run.call_count, 1)
                    fault.assert_not_called()


@unittest.skipUnless(ngrun.installed(), "KiCad and ngspice are needed")
class RealExports(Files):
    @unittest.skipUnless(os.name == "posix" and shutil.which("locale", path=os.defpath), "a POSIX locale command is needed")
    def test_unicode_project_runs_in_three_cold_caches(self):
        root = self.sensor("感測器", "電路板")
        locale = shutil.which("locale", path=os.defpath)
        env = dict(os.environ, PYTHONCOERCECLOCALE="0", PYTHONUTF8="1")
        for name in ("LC_ALL", "LC_CTYPE"):
            env.pop(name, None)
        installed = subprocess.check_output([locale, "-a"], env=dict(env, LANG="C"), timeout=5).decode().splitlines()
        alias = next((name for name in installed if name.lower().replace("-", "") == "c.utf8"), None)
        if alias is None:
            self.skipTest("no UTF-8 C locale is installed")
        for index, lang in enumerate(("C", "zh_TW.UTF-8", alias)):
            cache = self.folder / ("locale-%d" % index)
            self.assertFalse(cache.exists())
            child = dict(env, LANG=lang, KISPICE_CACHE=str(cache))
            if lang == "zh_TW.UTF-8":
                probe = subprocess.run([locale, "charmap"], env=child, capture_output=True, timeout=5)
                if probe.returncode == 0 and not probe.stderr and probe.stdout.strip().lower() in (b"utf-8", b"utf8"):
                    lang = "kispice_missing.UTF-8"
                    child = dict(env, LANG=lang, KISPICE_CACHE=str(cache))
                    probe = subprocess.run([locale, "charmap"], env=child, capture_output=True, timeout=5)
                    self.assertFalse(probe.returncode == 0 and not probe.stderr and probe.stdout.strip().lower() in (b"utf-8", b"utf8"))
            with self.subTest(lang=lang):
                data, err = self.op(root, child)
                self.assertAlmostEqual(data["voltages"]["/OUT"], 2.2, delta=0.01)
                self.assertEqual(err, "")
                self.assertFalse(any("locale" in warning["text"].lower() for warning in data["warnings"]))
                self.assertEqual(len(list(cache.glob("exports/*/*/netlist.xml"))), 1)

    def test_failed_export_names_the_unicode_input_and_reason(self):
        root = self.folder / "電路板.kicad_sch"
        output = self.folder / "temp.xml"
        with self.assertRaises(cli.KiCadError) as caught:
            ngrun.KICAD.run(*XML, "-o", str(output), str(root), cwd=self.folder)
        self.assertRegex(str(caught.exception), r"^KiCad could not export " + re.escape(str(root))
                         + r" \(exit [1-9]\d*\): Schematic file does not exist or is not accessible \[kicad-cli sch export netlist --format kicadxml\]$")

    def test_bad_cached_xml_is_replaced_without_touching_other_exports(self):
        root = self.sensor()
        control, err = self.op(root)
        self.assertEqual(err, "")
        self.assertAlmostEqual(control["voltages"]["/OUT"], 2.2, delta=0.01)
        exports = Project(root).exports
        cached = exports.netlist()
        spice = exports.spice()
        svg = list(exports.svg_dir().glob("*.svg"))
        self.assertTrue(svg)
        old = cached.parent.parent / "old-key" / "netlist.xml"
        other = cached.parents[2] / "different-project" / "key" / "netlist.xml"
        for path in (old, other):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"<export/>")
        siblings = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in [spice, *svg, old, other]}
        for corrupt in (b"", b"<export><components>", b"not an XML file"):
            with self.subTest(corrupt=corrupt):
                cached.write_bytes(corrupt)
                data, err = self.op(root)
                self.assertEqual(err, "")
                self.assertEqual(data["warnings"], control["warnings"])
                self.assertAlmostEqual(data["voltages"]["/OUT"], control["voltages"]["/OUT"], delta=1e-6)
                self.assertEqual(ET.parse(cached).getroot().tag, "export")
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in siblings}, siblings)

    def test_bad_legacy_pin_order_drops_all_schematic_models(self):
        root = self.folder / "models.kicad_sch"
        text = _legacy_schematic()
        root.write_text(text, encoding="utf-8")
        (self.folder / "load.lib").write_text(".subckt LOAD1 a b c d\nR1 a b 1k\nR2 c d 2k\n.ends LOAD1\n"
                                              ".subckt LOAD3 a b c d\nR1 a b 3k\nR2 c d 4k\n.ends LOAD3\n", encoding="utf-8")
        root.with_suffix(".kispice.json").write_text(json.dumps({"kispice": 1, "sources": [{"id": "PSU1", "type": "psu", "plus": "DRIVE", "volts": 5}]}), encoding="utf-8")
        good = Project(root)
        self.assertEqual([good.models[ref].origin for ref in ("U1", "U3")], ["kicad", "kicad"], good.notes)
        self.assertFalse(any("SPICE netlist" in note for note in good.notes), good.notes)
        control, _ = self.op(root)
        self.assertAlmostEqual(control["voltages"]["DRIVE"], 5, delta=0.01)
        self.assertFalse(any(w["text"].startswith(FALLBACK) for w in control["warnings"]))

        before, after = text.split('(property "Reference" "U3")')
        root.write_text(before + '(property "Reference" "U3")' + after.replace('"Spice_Node_Sequence" "1 2 3 4"', '"Spice_Node_Sequence" " 2  3  1 "', 1), encoding="utf-8")
        data, _ = self.op(root)
        self.assertAlmostEqual(data["voltages"]["DRIVE"], control["voltages"]["DRIVE"], delta=1e-6)
        note, = [w for w in data["warnings"] if w["text"].startswith(FALLBACK)]
        self.assertEqual(note["level"], "warning")
        warning = note["text"]
        self.assertIn("KiCad could not export %s (exit 2):" % root, warning)
        self.assertIn("Unknown simulation model pin", warning)
        self.assertTrue(warning.endswith("[kicad-cli sch export netlist --format spice]"), warning)
        bad = Project(root)
        self.assertFalse(bad.netlist.parts)
        self.assertEqual([bad.models[ref].origin for ref in ("U1", "U3")], ["open", "open"])

    def test_recovery_disables_pruning_for_later_spice_export(self):
        root = self.folder / "models.kicad_sch"
        root.write_text(_legacy_schematic(), encoding="utf-8")
        (self.folder / "load.lib").write_text(".subckt LOAD1 a b c d\nR1 a b 1k\nR2 c d 2k\n.ends LOAD1\n"
                                              ".subckt LOAD3 a b c d\nR1 a b 3k\nR2 c d 4k\n.ends LOAD3\n", encoding="utf-8")
        first = Project(root)
        self.assertEqual(first.models["U1"].origin, "kicad", first.notes)
        cached = first.exports.netlist_path
        for spice in cached.parent.glob("spice-*.cir"):
            spice.unlink()
        sentinel = cached.parent.parent / "old-key" / "svg" / "schematic.svg"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"<svg/>")
        before = (sentinel.read_bytes(), sentinel.stat().st_mtime_ns)
        cached.write_bytes(b"")

        reopened = Project(root)
        self.assertEqual(reopened.models["U1"].origin, "kicad", reopened.notes)
        self.assertTrue(list(cached.parent.glob("spice-*.cir")))
        self.assertTrue(sentinel.exists())
        self.assertEqual((sentinel.read_bytes(), sentinel.stat().st_mtime_ns), before)

    def test_concurrent_opener_during_xml_recovery_does_not_hit_enoent(self):
        from kispice import project as project_mod

        root = self.folder / "concurrent.kicad_sch"
        text = _legacy_schematic().replace('(project "models"', '(project "concurrent"')
        root.write_text(text, encoding="utf-8")
        (self.folder / "load.lib").write_text(".subckt LOAD1 a b c d\nR1 a b 1k\nR2 c d 2k\n.ends LOAD1\n"
                                              ".subckt LOAD3 a b c d\nR1 a b 3k\nR2 c d 4k\n.ends LOAD3\n", encoding="utf-8")
        cached = Project(root).exports.netlist_path
        cached.write_bytes(b"")

        real_load = project_mod.load_xml
        paused = threading.Event()
        resume = threading.Event()
        first_seen = []
        errors = []
        lock = threading.Lock()

        def gated_load(path, name=""):
            with lock:
                is_first = not first_seen and Path(path) == cached
                if is_first:
                    first_seen.append(path)
            if is_first:
                paused.set()
                resume.wait(timeout=10)
            return real_load(path, name)

        def open_first():
            try:
                Project(root)
            except BaseException as exc:
                errors.append(exc)

        with mock.patch.object(project_mod, "load_xml", side_effect=gated_load):
            t = threading.Thread(target=open_first)
            t.start()
            self.assertTrue(paused.wait(timeout=10))
            second = Project(root)
            self.assertEqual(second.models["U1"].origin, "kicad", second.notes)
            resume.set()
            t.join(timeout=10)
        self.assertFalse(errors, errors)
        self.assertEqual(ET.parse(cached).getroot().tag, "export")

    def test_mixed_project_spice_failure_keeps_ltspice_models(self):
        from tests.test_imported import ASY, EMPTY, MAIN, MODEL, ROOT

        root = self.folder / "main.kicad_sch"
        native_lib = (
            '    (symbol "Load" (symbol "Load_1_1"'
            ' (pin passive line (at 0 2 0) (length 0) (name "") (number "1"))'
            ' (pin passive line (at 0 4 0) (length 0) (name "") (number "2"))'
            ' (pin passive line (at 0 6 0) (length 0) (name "") (number "3"))'
            ' (pin passive line (at 0 8 0) (length 0) (name "") (number "4"))))'
        )
        native_part = (
            '  (symbol (lib_id "Load") (at 90 50 0) (unit 1) (uuid "66666666-0000-4000-8000-000000000001")'
            ' (property "Reference" "U3") (property "Value" "LOAD3")'
            ' (property "Spice_Primitive" "X") (property "Spice_Model" "LOAD3")'
            ' (property "Spice_Lib_File" "load.lib") (property "Spice_Node_Sequence" " 2  3  1 ")'
            ' (instances (project "main" (path "/%s" (reference "U3") (unit 1)))))\n' % ROOT
        )
        text = MAIN % ("", ROOT)
        text = text.replace('    (symbol "ltspice:GND"', native_lib + '\n    (symbol "ltspice:GND"', 1)
        text = text.replace('  (sheet (at 45.72', native_part + '  (sheet (at 45.72', 1)
        root.write_text(text, encoding="utf-8")
        (self.folder / "main.kicad_pro").write_text("{}", encoding="utf-8")
        (self.folder / "myref.kicad_sch").write_text(EMPTY % 9, encoding="utf-8")
        (self.folder / "myref.asy").write_text(ASY, encoding="utf-8")
        (self.folder / "myref.lib").write_text(MODEL, encoding="utf-8")
        (self.folder / "load.lib").write_text(".subckt LOAD3 a b c d\nR1 a b 3k\nR2 c d 4k\n.ends LOAD3\n", encoding="utf-8")

        project = Project(root)
        notes = " ".join(project.notes)
        self.assertIn("No models from KiCad's SPICE export were loaded. Imported LTspice models and bench overrides are still available.", notes)
        self.assertIn("Unknown simulation model pin", notes)
        self.assertEqual(project.models["U2"].origin, "ltspice")
        self.assertEqual(project.models["U2"].title, "LTspice model MyRef")

    def test_short_legacy_node_sequence_warns_only_when_pin_reused(self) -> None:
        from kispice.kicad.design import Component, Design, Pin
        from kispice.kicad.spicefile import read_netlist

        def build_design(seq: str, pin1_net: str = "GND", sim_pins: str = "") -> Design:
            fields = {"Spice_Primitive": "X", "Spice_Model": "DIV3", "Spice_Lib_File": "div.lib"}
            if seq:
                fields["Spice_Node_Sequence"] = seq
            if sim_pins:
                fields["Sim.Pins"] = sim_pins
            pins = {
                "1": Pin("U1", "1", "", "passive", pin1_net),
                "2": Pin("U1", "2", "", "passive", "VIN"),
                "3": Pin("U1", "3", "", "passive", "OUT_BADSEQ"),
            }
            return Design("seq", components={"U1": Component(ref="U1", value="DIV3", fields=fields, pins=pins)}, ground="GND")

        with tempfile.TemporaryDirectory(prefix="kispice-seq-") as tmp:
            net = Path(tmp) / "export.cir"
            net.write_text(".title t\nXU1 VIN OUT_BADSEQ OUT_BADSEQ DIV3\n.end\n", encoding="utf-8")

            # Short legacy sequence reusing pin 3 twice -> exact warning.
            parsed = read_netlist(net, build_design("2 3"))
            self.assertEqual(parsed.parts["U1"].pins, ["2", "3", "3"])
            self.assertEqual(parsed.parts["U1"].notes, [
                "U1: Spice_Node_Sequence has 2 entries for 3 model terminals; KiCad maps pin 3 twice. Check the pin sequence."
            ])

            # Corrected 3-entry sequence -> no warning.
            net.write_text(".title t\nXU1 VIN OUT_BADSEQ GND DIV3\n.end\n", encoding="utf-8")
            parsed_ok = read_netlist(net, build_design("2 3 1"))
            self.assertEqual(parsed_ok.parts["U1"].pins, ["2", "3", "1"])
            self.assertEqual(parsed_ok.parts["U1"].notes, [])

            # Distinct pins tied to the same net -> no warning even with repeated net tokens.
            net.write_text(".title t\nXU1 VIN OUT_BADSEQ OUT_BADSEQ DIV3\n.end\n", encoding="utf-8")
            parsed_tied = read_netlist(net, build_design("2 3 1", pin1_net="OUT_BADSEQ"))
            self.assertEqual(parsed_tied.parts["U1"].notes, [])
            parsed_short_tied = read_netlist(net, build_design("2 3", pin1_net="OUT_BADSEQ"))
            self.assertEqual(parsed_short_tied.parts["U1"].notes, [])

            # Sim.Pins overrides legacy Spice_Node_Sequence -> no warning.
            parsed_sim_pins = read_netlist(net, build_design("2 3", sim_pins="1=a 2=b 3=c"))
            self.assertEqual(parsed_sim_pins.parts["U1"].notes, [])


def _legacy_schematic():
    root = "11111111-0000-4000-8000-000000000001"
    lines = ['(kicad_sch (version 20250114) (generator "eeschema") (uuid "%s") (paper "A4")' % root, '  (lib_symbols']
    for symbol, count in (("Load", 4), ("R", 2)):
        lines.append('    (symbol "%s" (symbol "%s_1_1"' % (symbol, symbol))
        lines += ['      (pin passive line (at 0 %d 0) (length 0) (name "") (number "%d"))' % (2 * pin, pin) for pin in range(1, count + 1)]
        lines.append('    ))')
    lines.append('  )')
    parts = [("Load", "U1", "LOAD1", ("IN1", "GND", "BIAS1", "GND")), ("Load", "U3", "LOAD3", ("IN3", "GND", "BIAS3", "GND")),
             ("R", "R1", "1k", ("DRIVE", "GND"))]
    for i, (symbol, ref, value, nets) in enumerate(parts, 2):
        fields = [("Reference", ref), ("Value", value)]
        if symbol == "Load":
            fields += [("Spice_Primitive", "X"), ("Spice_Model", value), ("Spice_Lib_File", "load.lib"), ("Spice_Node_Sequence", "1 2 3 4")]
        texts = "".join(' (property "%s" "%s")' % pair for pair in fields)
        x = 20 * i
        lines.append('  (symbol (lib_id "%s") (at %d 50 0) (unit 1) (uuid "%d0000000-0000-4000-8000-000000000001")%s' % (symbol, x, i, texts))
        lines.append('    (instances (project "models" (path "/%s" (reference "%s") (unit 1)))))' % (root, ref))
        lines += ['  (global_label "%s" (at %d %d 0) (uuid "%d0000000-0000-4000-8000-00000000001%d"))' % (net, x, 50 - 2 * pin, i, pin)
                  for pin, net in enumerate(nets, 1)]
    lines.append('  (sheet_instances (path "/" (page "1"))))')
    return "\n".join(lines)


if __name__ == "__main__":
    unittest.main()
