"""Tests for command-line output options, stderr errors, and help texts."""

from __future__ import annotations

import contextlib
import csv
import errno
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import __main__ as cli
from kispice import server as servermod
from kispice.features import emi as emi_feature
from kispice.terminal import analysis_in
from tests import ngrun
from tests.test_emi_feature import _FakeProject, _FakeResult

SENSOR = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
KICAD = ngrun.installed()

CIRCUIT_SOURCES = [{"id": "PSU1", "type": "psu", "plus": "/VCC", "volts": 12},
                   {"id": "PSU2", "type": "psu", "plus": "/IN", "volts": 5}]
POWER_HINT = "Place the power unit or check its wiring."
PARALLEL_WARNING = "BAT1 and BT1 drive the same nets at different voltages; one can feed the other."
CELL_DNP = '(dnp no)\n\t\t(uuid "bd511c00-32ed-4aba-b4f7-200442819110")'


def _copy_example(name: str, with_bench: bool = True) -> Path:
    src = Path(__file__).resolve().parent.parent / "examples" / name
    folder = Path(tempfile.mkdtemp(prefix="kispice-cli-"))
    for pattern in ("*.kicad_*", "*.kispice.json") if with_bench else ("*.kicad_*",):
        for f in src.glob(pattern):
            shutil.copy(str(f), str(folder))
    return folder


@contextlib.contextmanager
def _in_dir(folder: Path):
    old = Path.cwd()
    os.chdir(str(folder))
    try:
        yield
    finally:
        os.chdir(str(old))


def _run_cli(argv, cwd: Path):
    out = io.StringIO()
    err = io.StringIO()
    with _in_dir(cwd), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


class CliParserAndRefusalTests(unittest.TestCase):
    def test_every_json_option_has_help_text(self) -> None:
        top = cli.parser()
        subparsers = next(a for a in top._actions if a.choices).choices
        checked = 0
        for name, sub in subparsers.items():
            for action in sub._actions:
                if "--json" in action.option_strings:
                    checked += 1
                    self.assertTrue(action.help, "%s --json is missing help text" % name)
        self.assertGreater(checked, 0)

    def test_help_texts(self) -> None:
        top = cli.parser()
        subparsers = next(a for a in top._actions if a.choices).choices
        self.assertIn("Exit code: 0 done, 2 error, 3 not complete.", subparsers["emi"].description)
        search_actions = {a.dest: a for a in subparsers["search"]._actions}
        self.assertEqual(search_actions["text"].help, "words to search for")
        port = next(a for a in subparsers["open"]._actions if "--port" in a.option_strings)
        self.assertEqual(port.help, "port on 127.0.0.1 (0: try 17431–17440, then a free port)")
        self.assertEqual(search_actions["limit"].help, "most results to show (default: 50)")
        for name in ("run", "noise", "loop", "spectrum", "emi"):
            csv_action = next(a for a in subparsers[name]._actions if "--csv" in a.option_strings)
            self.assertIn(", or - for the terminal", csv_action.help, "%s --csv help" % name)

    def test_dash_refusals_before_work(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-refuse-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        csv_json_msg = "error: --csv - and --json both write to the terminal. Give --csv a file name."
        cases = [
            (["run", "--tran", "1m", "--csv", "-", "--json"], csv_json_msg),
            (["noise", "/OUT", "--source", "SIG1", "--band", "10", "100k", "--csv", "-", "--json"], csv_json_msg),
            (["loop", "U2.1", "--band", "10", "10M", "--csv", "-", "--json"], csv_json_msg),
            (["spectrum", "V(/OUT)", "--tran", "10m", "--csv", "-", "--json"], csv_json_msg),
            (["emi", "--tran", "10u", "--csv", "-", "--json"], csv_json_msg),
            (["check", "--junit", "-"], "error: --junit needs a file name, not -"),
            (["heat", "--png", "-"], "error: --png needs a file name, not -"),
            (["heat-compare", "--with", "other.kicad_pro", "--png", "-"], "error: --png needs a file name, not -"),
            (["emi", "--tran", "10u", "--png", "-"], "error: --png needs a file name, not -"),
            (["heat", "--html", "-"], "error: --html needs a file name, not -"),
            (["report", "-o", "-"], "error: --out needs a file name, not -"),
            (["report", "--out", "-"], "error: --out needs a file name, not -"),
            (["report", "--show", "--out", "-"], "error: --out needs a file name, not -"),
        ]
        for argv, want in cases:
            with self.subTest(argv=argv):
                code, out, err = _run_cli(argv, tmp)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn(want, err)
                self.assertFalse((tmp / "-").exists())

    def test_emi_csv_dash_only_writes_csv(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-emi-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        proj_dir = Path(tempfile.mkdtemp(prefix="kispice-cli-emiproj-"))
        self.addCleanup(shutil.rmtree, str(proj_dir), True)
        project = _FakeProject(proj_dir)
        fake_sim = SimpleNamespace(
            run=lambda proj, analysis, expressions: _FakeResult(proj.design, kind="tran"),
            close=lambda: None,
        )
        with (
            mock.patch.object(emi_feature, "open_project", return_value=project),
            mock.patch.object(emi_feature, "Simulator", return_value=fake_sim),
        ):
            code, out, err = _run_cli(
                ["emi", str(proj_dir), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--csv", "-"],
                tmp,
            )
        self.assertEqual(code, 0)
        self.assertNotIn("\r", out)
        self.assertTrue(out.startswith("x_mm,"))
        self.assertNotIn("not an EMC test", out)
        rows = list(csv.reader(io.StringIO(out)))
        self.assertGreater(len(rows), 1)
        widths = {len(r) for r in rows}
        self.assertEqual(len(widths), 1)
        self.assertFalse((tmp / "-").exists())


class CliOpenTests(unittest.TestCase):
    def test_open_tries_preferred_ports_and_reports_bind_failures(self) -> None:
        occupied = OSError(errno.EADDRINUSE, "address in use")
        denied = OSError(errno.EACCES, "permission denied")
        winsock_occupied = OSError(10048, "address in use")
        winsock_denied = OSError(10013, "permission denied")
        unexpected = OSError(errno.EIO, "bind failed")
        preferred = list(range(17431, 17441))
        cases = [
            ("first", [], [], [17431], ""),
            ("skip occupied", ["--port", "0"], [occupied], [17431, 17432], ""),
            ("fallback", [], [denied, winsock_occupied, winsock_denied] + [occupied] * 7, preferred + [0], ""),
            ("explicit", ["--port", "18000"], [occupied], [18000], "address in use"),
            ("unexpected", [], [unexpected], [17431], "bind failed"),
            ("fallback fails", [], [occupied] * 10 + [denied], preferred + [0], "permission denied"),
        ]
        for name, options, failures, ports, error in cases:
            with self.subTest(name=name):
                session = mock.Mock(project=SimpleNamespace(name="board"))
                place = mock.Mock(**{"find.return_value": ""})
                server = mock.Mock(url="http://127.0.0.1:17431/")
                with mock.patch.object(cli, "find_root", return_value=Path("board.kicad_sch")), \
                     mock.patch.object(cli, "_ENDS", ()), \
                     mock.patch.object(cli, "Project"), \
                     mock.patch.object(cli, "Session", return_value=session), \
                     mock.patch.object(servermod, "OpenProject", return_value=place), \
                     mock.patch.object(servermod, "Server", side_effect=[*failures, server]) as bind:
                    code, out, err = _run_cli(["open", "board", "--no-browser", "--no-link", *options], Path.cwd())
                self.assertEqual(bind.call_args_list, [mock.call(session, p, False, 0.0) for p in ports])
                place.find.assert_called_once()
                session.close.assert_called_once()
                if error:
                    self.assertEqual((code, out), (2, ""))
                    self.assertEqual(err, "error: KiSpice cannot use port %d: %s\n" % (ports[-1], error))
                    server.run.assert_not_called()
                else:
                    self.assertEqual((code, err), (0, ""))
                    self.assertIn(server.url, out)
                    server.run.assert_called_once()


@unittest.skipUnless(KICAD, "KiCad is not installed")
class CliIntegrationTests(unittest.TestCase):
    def _fixture(self, name: str) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        folder = tmp / name
        shutil.copytree(FIXTURES / name, folder)
        return folder

    def _op(self, folder, *, plain=False, **bench):
        if bench:
            (folder / (folder.name + ".kispice.json")).write_text(json.dumps(bench), encoding="utf-8")
        code, out, err = _run_cli(["op"] + ([] if plain else ["--json"]), folder)
        return code, out if plain else json.loads(out), err

    def test_op_schematic_battery_and_parallel_bench_sources(self):
        folder = self._fixture("schematic-battery")
        code, data, err = self._op(folder)
        self.assertEqual(code, 0, err)
        self.assertAlmostEqual(data["voltages"]["/VBAT"], 2.999994, delta=1e-6)
        self.assertEqual(data["supplies"], {})
        self.assertFalse({"no-source", "parallel-battery"} & {r["code"] for r in data["warnings"]})

        battery = {"id": "BAT1", "type": "battery", "plus": "BT1.1", "volts": "{SET}", "rout": 0.1}
        bench = {"sources": [battery], "vars": [{"name": "SET", "value": 3.7}]}
        code, _, err = self._op(folder, plain=True, **bench)
        self.assertEqual(code, 0, err)
        self.assertIn("warning: " + PARALLEL_WARNING, err.splitlines())
        code, data, err = self._op(folder)
        self.assertEqual(code, 0, err)
        self.assertAlmostEqual(data["voltages"]["/VBAT"], 3.35, delta=1e-5)
        self.assertAlmostEqual(data["supplies"]["BAT1"]["amps"], 3.5, delta=0.001)
        self.assertEqual([r for r in data["warnings"] if r["code"] == "parallel-battery"], [
            {"level": "warning", "code": "parallel-battery", "text": PARALLEL_WARNING, "refs": ["BT1"], "nets": ["/VBAT", "/GND"]},
        ])

        for edit, warned in (({"on": False}, False), ({"volts": 3}, False), ({"volts": 3.000000002}, False),
                             ({"plus": "0", "minus": "vbat", "volts": 3.7}, True),
                             ({"plus": "0", "minus": "vbat", "volts": -3}, False)):
            with self.subTest(edit=edit):
                code, data, err = self._op(folder, sources=[dict(battery, **edit)], vars=bench["vars"])
                self.assertEqual(code, 0, err)
                self.assertEqual([r["text"] for r in data["warnings"] if r["code"] == "parallel-battery"], [PARALLEL_WARNING] if warned else [])

        # Put the load on a separate return so the PSU shares only one terminal with the cell.
        path = folder / "schematic-battery.kicad_sch"
        sch = path.read_text(encoding="utf-8")
        path.write_text(sch.replace('"GND" (at 76.2 53.34', '"RETURN" (at 76.2 53.34'), encoding="utf-8")
        code, data, err = self._op(folder, sources=[{"id": "PSU1", "type": "psu", "plus": "RETURN", "volts": 1}])
        self.assertEqual(code, 0, err)
        self.assertNotIn("parallel-battery", [r["code"] for r in data["warnings"]])

    def test_op_does_not_add_a_supply_at_the_negative_battery_terminal(self):
        folder = self._fixture("schematic-battery")
        path = folder / "schematic-battery.kicad_sch"
        sch = path.read_text(encoding="utf-8")
        path.write_text(sch.replace('"GND"', '"-3V"').replace('"VBAT"', '"GND"'), encoding="utf-8")
        code, data, err = self._op(folder)
        self.assertEqual(code, 0, err)
        self.assertEqual(data["supplies"], {})
        self.assertAlmostEqual(data["voltages"]["/-3V"], -2.999994, delta=1e-6)

    def test_op_invalid_schematic_batteries_do_not_supply_the_circuit(self):
        folder = self._fixture("schematic-battery")
        path = folder / "schematic-battery.kicad_sch"
        sch = path.read_text(encoding="utf-8")
        dnp = sch.replace(CELL_DNP, CELL_DNP.replace("dnp no", "dnp yes"))
        for case, variant, parts in (
            ("open", sch, {"BT1": {"model": {"type": "open"}}}),
            ("DNP", dnp, {}),
            ("excluded", sch.replace('Battery_Cell") (at 50.8 50.8 0) (unit 1)\n\t\t(exclude_from_sim no)',
                                      'Battery_Cell") (at 50.8 50.8 0) (unit 1)\n\t\t(exclude_from_sim yes)'), {}),
            ("disconnected", re.sub(r'\t\(label "GND" \(at 50\.8 53\.34[^\n]*\n', '', sch), {}),
            ("shorted", sch.replace('"GND" (at 50.8 53.34', '"VBAT" (at 50.8 53.34'), {}),
        ):
            with self.subTest(case=case):
                path.write_text(variant, encoding="utf-8")
                code, data, err = self._op(folder, sources=[], parts=parts)
                self.assertEqual(code, 2, err)
                self.assertIn("no-source", [r["code"] for r in data["warnings"]])

        path.write_text(sch.replace('(label "VBAT"', '(global_label "unconnected-rail"'), encoding="utf-8")
        code, data, err = self._op(folder, sources=[])
        self.assertEqual(code, 0, err)
        self.assertNotIn("no-source", [r["code"] for r in data["warnings"]])
        self.assertAlmostEqual(data["voltages"]["unconnected-rail"], 3, delta=1e-3)

        path.write_text(dnp, encoding="utf-8")
        parts = {"BT1": {"fitted": True, "model": {"type": "generic", "kind": "battery"}, "params": {"V": 4}}}
        code, data, err = self._op(folder, sources=[], parts=parts)
        self.assertEqual(code, 0, err)
        self.assertAlmostEqual(data["voltages"]["/VBAT"], 4, delta=1e-5)
        code, data, err = self._op(folder, sources=[{"id": "PSU1", "type": "psu", "plus": "VBAT", "volts": 4}], parts=parts)
        self.assertEqual(code, 0, err)
        self.assertNotIn("parallel-battery", [r["code"] for r in data["warnings"]])

    def test_op_reports_only_missing_power_pins_of_the_power_unit(self):
        folder = self._fixture("circuit-checks")
        path = folder / "circuit-checks.kicad_sch"
        sch = path.read_text(encoding="utf-8")
        absent = re.sub(r'\t\(symbol \(lib_id "Amplifier_Operational:LM324"\) \(at 83\.82 50\.8 0\) \(unit 5\)\n.*?\n\t\)\n', '', sch, flags=re.S)
        one = re.sub(r'\t\(label "GND" \(at 83\.82 58\.42[^\n]*\n', '', sch)
        for variant, message in ((absent, "U1: power pins 4 (V+) and 11 (V-) are not connected. " + POWER_HINT),
                                 (one, "U1: power pin 11 (V-) is not connected. " + POWER_HINT), (sch, "")):
            with self.subTest(message=message):
                path.write_text(variant, encoding="utf-8")
                code, data, err = self._op(folder, sources=CIRCUIT_SOURCES)
                self.assertEqual(code, 0, err)
                rows = [r for r in data["warnings"] if r["code"] == "missing-power-pins"]
                if message:
                    self.assertEqual(rows, [{"level": "warning", "code": "missing-power-pins", "text": message, "refs": ["U1"], "nets": []}])
                    code, _, err = self._op(folder, plain=True)
                    self.assertEqual(code, 0, err)
                    self.assertIn("warning: " + message, err.splitlines())
                else:
                    self.assertEqual(rows, [])
                    self.assertAlmostEqual(data["voltages"]["/OUT"], 5, delta=0.01)

        path.write_text(sch.replace('(label "VCC"', '(global_label "unconnected-rail"'), encoding="utf-8")
        sources = [dict(CIRCUIT_SOURCES[0], plus="unconnected-rail"), CIRCUIT_SOURCES[1]]
        code, data, err = self._op(folder, sources=sources)
        self.assertEqual(code, 0, err)
        self.assertNotIn("missing-power-pins", [r["code"] for r in data["warnings"]])
        self.assertAlmostEqual(data["voltages"]["/OUT"], 5, delta=0.01)

    def test_op_lists_excluded_parts_until_overridden(self):
        folder = self._fixture("circuit-checks")
        text = "Excluded from simulation: R25"
        code, _, err = self._op(folder, plain=True, sources=CIRCUIT_SOURCES)
        self.assertEqual(code, 0, err)
        self.assertIn("info: " + text, err.splitlines())
        for parts, volts in (({}, 12), ({"R25": {"model": {"type": "generic", "kind": "R"}}}, 6)):
            with self.subTest(volts=volts):
                code, data, err = self._op(folder, sources=CIRCUIT_SOURCES, parts=parts)
                self.assertEqual(code, 0, err)
                self.assertAlmostEqual(data["voltages"]["/TAP"], volts, delta=0.001)
                rows = [r for r in data["warnings"] if r["code"] == "excluded"]
                self.assertEqual(rows, [] if parts else [{"level": "info", "code": "excluded", "text": text, "refs": ["R25"], "nets": []}])
                self.assertIn(("unfitted", "info", ["R24"]), [(r["code"], r["level"], r["refs"]) for r in data["warnings"]])
                self.assertIn(("model", "warning", ["U9"]), [(r["code"], r["level"], r["refs"]) for r in data["warnings"]])

    def test_check_prints_an_error_for_an_inverted_electrical_range(self):
        folder = self._fixture("schematic-battery")
        bench = {"sources": [], "checks": [{"name": "Inverted range", "expr": "V(/VBAT)", "min": 4, "max": 3}]}
        (folder / "schematic-battery.kispice.json").write_text(json.dumps(bench), encoding="utf-8")
        code, out, err = _run_cli(["check"], folder)
        self.assertEqual(code, 2, err)
        self.assertRegex(out, r"^ERROR\s+Inverted range: the minimum is above the maximum\n$")

    def _assert_csv(self, text: str, prefix: str) -> None:
        self.assertNotIn("\r", text)
        self.assertTrue(text.startswith(prefix), repr(text[:80]))
        rows = list(csv.reader(io.StringIO(text)))
        self.assertGreater(len(rows), 1)
        self.assertEqual(len({len(r) for r in rows}), 1)

    def test_csv_dash_commands(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-csv-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        cases = [
            (["noise", str(SENSOR), "/OUT", "--source", "SIG1", "--band", "10", "100k", "--csv", "-"], "frequency,"),
            (["loop", str(SENSOR), "U2.1", "--band", "10", "10M", "--csv", "-"], "frequency,"),
            (["spectrum", str(SENSOR), "V(/OUT)", "--tran", "50m", "--csv", "-"], "frequency,"),
            (["run", str(SENSOR), "--tran", "10m", "--measure", "max(V(/OUT))", "--trace", "V(/OUT)", "--csv", "-"], "time,"),
        ]
        for argv, prefix in cases:
            with self.subTest(cmd=argv[0]):
                code, out, err = _run_cli(argv, tmp)
                self.assertEqual(code, 0, err)
                self._assert_csv(out, prefix)
                self.assertFalse((tmp / "-").exists())
                if argv[0] == "run":
                    self.assertIn("max(V(/OUT)) =", err)
                    self.assertNotIn("max(V(/OUT)) =", out)

    def test_run_csv_with_measure_has_the_probes_of_the_bench(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-probes-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        probes = json.loads((SENSOR / "sensor-board.kispice.json").read_text(encoding="utf-8"))["probes"]
        code, out, err = _run_cli(["run", str(SENSOR), "--tran", "1m", "--measure", "max(V(/OUT))", "--measure", "V(/NO_SUCH_NET)", "--csv", "-"], tmp)
        self.assertEqual(code, 2)
        self.assertEqual(out.splitlines()[0], ",".join(["time"] + probes))
        self.assertIn("max(V(/OUT)) =", err)
        self.assertIn("error: V(/NO_SUCH_NET): no net", err)

    def test_run_without_a_source_ends_with_an_error(self) -> None:
        folder = _copy_example("sensor-board")
        self.addCleanup(shutil.rmtree, str(folder), True)
        path = folder / "sensor-board.kispice.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text(encoding="utf-8")), sources=[])), encoding="utf-8")
        code, _out, err = _run_cli(["run", str(folder), "--tran", "1m", "--measure", "max(V(/OUT))"], folder)
        self.assertIn("error: No power source is connected", err)
        self.assertEqual(code, 2)

    def test_run_csv_without_probes_is_refused(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-none-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        board = tmp / "board"
        shutil.copytree(str(SENSOR), str(board))
        path = board / "sensor-board.kispice.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text(encoding="utf-8")), probes=[])), encoding="utf-8")
        for more in ([], ["--measure", "max(V(/OUT))"]):
            code, out, err = _run_cli(["run", str(board), "--tran", "1m", "--csv", str(tmp / "run.csv")] + more, tmp)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("The bench has no probes. Use --trace EXPR.", err)
            self.assertFalse((tmp / "run.csv").exists())

    def test_run_wrong_net_error_goes_to_stderr(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-err-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)

        code, out, err = _run_cli(
            ["run", str(SENSOR), "--tran", "1m", "--measure", "V(/NO_SUCH_NET)", "--measure", "max(V(/OUT))"],
            tmp,
        )
        self.assertEqual(code, 2)
        self.assertIn("error: V(/NO_SUCH_NET): no net '/NO_SUCH_NET'", err)
        self.assertNotIn("V(/NO_SUCH_NET)", out)
        self.assertIn("max(V(/OUT)) =", out)

        code_j, out_j, err_j = _run_cli(
            ["run", str(SENSOR), "--tran", "1m", "--measure", "V(/NO_SUCH_NET)", "--measure", "max(V(/OUT))", "--json"],
            tmp,
        )
        self.assertEqual(code_j, 2)
        self.assertIn("error: V(/NO_SUCH_NET): no net '/NO_SUCH_NET'", err_j)
        data = json.loads(out_j)
        self.assertEqual(len(data["values"]), 2)

    def test_op_json_without_source_prints_error_to_stderr(self) -> None:
        folder = _copy_example("sensor-board", with_bench=True)
        self.addCleanup(shutil.rmtree, str(folder), True)
        bench_path = folder / "sensor-board.kispice.json"
        bench = json.loads(bench_path.read_text(encoding="utf-8"))
        bench["sources"] = []
        bench_path.write_text(json.dumps(bench), encoding="utf-8")
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-op-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)

        code, out, err = _run_cli(["op", str(folder), "--json"], tmp)
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("error:"), repr(err))
        data = json.loads(out)
        self.assertTrue(any(w["level"] == "error" for w in data["warnings"]))

    def test_op_does_not_report_a_back_driven_psu_as_overloaded(self) -> None:
        folder = _copy_example("sensor-board")
        self.addCleanup(shutil.rmtree, str(folder), True)
        path = folder / "sensor-board.kispice.json"
        bench = json.loads(path.read_text(encoding="utf-8"))
        bench["sources"] = [
            {"id": "PSU1", "type": "psu", "plus": "/VIN", "volts": 5, "limit": "100u"},
            {"id": "PSU2", "type": "psu", "plus": "/VIN", "volts": 6},
        ]
        path.write_text(json.dumps(bench), encoding="utf-8")
        code, out, err = _run_cli(["op", str(folder), "--json"], folder)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertLess(data["supplies"]["PSU1"]["amps"], -97e-6)
        self.assertFalse(any(row["ref"] == "PSU1" and row["what"] == "current limit" for row in data["stress"]), data["stress"])

    def test_report_show_ignores_missing_output_folder(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kispice-cli-report-") as tmp:
            folder = Path(tmp)
            args = ["report", str(SENSOR), "--out", "missing/report.zip"]
            code, out, err = _run_cli(args + ["--show"], folder)
            self.assertEqual(code, 0, err)
            self.assertIn("=== report.txt ===", out)
            self.assertEqual(list(folder.iterdir()), [])

            code, out, err = _run_cli(args, folder)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("missing does not exist", err)
            self.assertEqual(list(folder.iterdir()), [])

    def test_legacy_spice_netlist_enabled_n_excludes_part(self) -> None:
        from kispice.kicad.design import load_xml
        from kispice.parts import choose as choosemod

        xml_tpl = """<?xml version="1.0" encoding="UTF-8"?>
<export version="E"><components>
  <comp ref="R1"><value>1k</value><fields>%s</fields><libsource lib="Device" part="R"/></comp>
</components><libparts><libpart lib="Device" part="R"><pins>
  <pin num="1" name="" type="passive"/><pin num="2" name="" type="passive"/>
</pins></libpart></libparts><nets>
  <net code="1" name="/IN"><node ref="R1" pin="1"/></net>
  <net code="2" name="/OUT"><node ref="R1" pin="2"/></net>
</nets></export>"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "legacy.xml"
            for val, excluded, title in (("N", True, "Excluded"), ("Y", False, "Resistor 1k"), ("", False, "Resistor 1k")):
                field = '<field name="Spice_Netlist_Enabled">%s</field>' % val if val else ""
                p.write_text(xml_tpl % field, encoding="utf-8")
                comp = load_xml(p).components["R1"]
                self.assertEqual((comp.exclude_from_sim, comp.dnp), (excluded, False))
                m = choosemod.choose(comp)
                self.assertEqual(m.title, title)

    def test_cjk_table_columns_align_by_display_width(self) -> None:
        from kispice import terminal

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            terminal.table(["Part", "Voltage"], [["R1", "5 V"], ["R甲1", "5 V"], ["R甲乙", "5 V"]])
        lines = buf.getvalue().splitlines()
        cols = []
        for line in (lines[0], lines[2], lines[3], lines[4]):
            prefix = line.split("Voltage" if line is lines[0] else "5 V")[0]
            cols.append(terminal._cell_width(prefix))
        self.assertEqual(len(set(cols)), 1, lines)

    def test_tran_drops_a_saved_start_after_the_new_stop(self) -> None:
        saved = {"type": "tran", "stop": "100m", "start": "50m", "max_step": 1e-6}
        for stop, start in (("20m", None), ("50m", None), ("80m", "50m")):
            with self.subTest(stop=stop):
                got = analysis_in(SimpleNamespace(tran=stop, step=None), saved)
                self.assertEqual((got["stop"], got.get("start"), got["max_step"]), (stop, start, 1e-6))
        self.assertEqual(saved["start"], "50m")

    def test_run_tran_keeps_saved_step_and_accepts_step_flag(self) -> None:
        folder = _copy_example("buck-converter")
        self.addCleanup(shutil.rmtree, str(folder), True)
        path = folder / "buck-converter.kispice.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["analysis"] = {"type": "tran", "stop": "1m", "max_step": 5e-9}
        path.write_text(json.dumps(saved), encoding="utf-8")

        # Same explicit stop preserves saved max_step.
        code, out, err = _run_cli(["run", str(folder), "--tran", "1m", "--json"], folder)
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual(data["analysis"]["max_step"], 5e-9)

        # Changed stop preserves saved max_step too.
        code, out, err = _run_cli(["run", str(folder), "--tran", "20u", "--json"], folder)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["analysis"]["max_step"], 5e-9)

        # Explicit --step overrides max_step.
        code, out, err = _run_cli(["run", str(folder), "--tran", "20u", "--step", "10n", "--json"], folder)
        self.assertEqual(code, 0, err)
        self.assertAlmostEqual(json.loads(out)["analysis"]["max_step"], 10e-9)

        # Non-transient bench gets transient defaults.
        saved["analysis"] = {"type": "op"}
        path.write_text(json.dumps(saved), encoding="utf-8")
        code, out, err = _run_cli(["run", str(folder), "--tran", "20u", "--json"], folder)
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["analysis"]["max_step"])

        # Bad --step and --step without --tran exit 2.
        for bad in (
            ["run", str(folder), "--step", "1u"],
            ["run", str(folder), "--tran", "20u", "--step", "0"],
            ["run", str(folder), "--tran", "20u", "--step=-1u"],
            ["run", str(folder), "--tran", "20u", "--step", "abc"],
            ["run", str(folder), "--tran", "20u", "--step", "inf"],
        ):
            with self.subTest(argv=bad):
                code, _, err = _run_cli(bad, folder)
                self.assertEqual(code, 2, err)
                self.assertTrue(err.startswith("error:"), repr(err))

        # Help text documents --step on run.
        subparsers = next(a for a in cli.parser()._actions if a.choices).choices
        step_action = next(a for a in subparsers["run"]._actions if "--step" in a.option_strings)
        self.assertEqual(step_action.help, "Longest time step for --tran, for example 1u.")

    def test_csv_rewrite_preserves_existing_file_on_write_failure(self) -> None:
        from kispice.terminal import write_text_out

        with tempfile.TemporaryDirectory(prefix="kispice-atomic-") as tmp:
            folder = Path(tmp)
            target = folder / "out.csv"
            original = "time,V(/OUT)\n" + ("0.0,1.23456789\n" * 4000)
            target.write_text(original, encoding="utf-8", newline="")
            original_bytes = target.read_bytes()

            real_fdopen = os.fdopen

            class _FailingWriter:
                def __init__(self, inner):
                    self._inner = inner

                def write(self, data):
                    self._inner.write(data[:1024])
                    self._inner.flush()
                    raise OSError(errno.EFBIG, "File too large")

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

            def failing_fdopen(fd, *args, **kwargs):
                return _FailingWriter(real_fdopen(fd, *args, **kwargs))

            with mock.patch("kispice.terminal.os.fdopen", side_effect=failing_fdopen):
                with self.assertRaises(OSError) as caught:
                    write_text_out(str(target), "x" * 70000)
            self.assertEqual(caught.exception.errno, errno.EFBIG)
            self.assertEqual(target.read_bytes(), original_bytes)
            self.assertEqual([p.name for p in folder.iterdir()], ["out.csv"])

            # '-' still streams to stdout.
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                write_text_out("-", "a,b\n1,2\n")
            self.assertEqual(buf.getvalue(), "a,b\n1,2\n")

    def test_run_reports_deck_attempt_and_ngspice_warnings(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from types import SimpleNamespace
        from unittest import mock
        from kispice import __main__ as cli_main

        fake_result = SimpleNamespace(
            deck=SimpleNamespace(warnings=["PWL reduced"]),
            attempt="gminstep",
            run=SimpleNamespace(messages=lambda: ["Warning: singular matrix"]),
        )
        fake_job = SimpleNamespace(status="done", text="", log=[], result={"run": 1, "error": ""}, finished=SimpleNamespace(wait=lambda: None))
        fake_session = SimpleNamespace(
            project=SimpleNamespace(bench={"probes": ["V(/OUT)"], "analysis": {"type": "op"}}),
            analysis_of=lambda g: {"type": "tran", "stop": "1m"},
            start_run=lambda a: fake_job,
            values=lambda n, e: [],
            _run=lambda n: SimpleNamespace(steps=[SimpleNamespace(result=fake_result)]),
            close=lambda: None,
        )
        args = cli_main.parser().parse_args(["run", "proj", "--tran", "1m"])
        err = io.StringIO()
        with mock.patch.object(cli_main, "open_project", return_value=fake_session.project), \
             mock.patch.object(cli_main, "Session", return_value=fake_session), \
             mock.patch.object(cli_main, "preflight", return_value=[]), \
             redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = cli_main.run(args)
        self.assertEqual(code, 0)
        self.assertIn("warning: PWL reduced", err.getvalue())
        self.assertIn("gminstep", err.getvalue())
        self.assertIn("warning: ngspice: singular matrix", err.getvalue())

        args_j = cli_main.parser().parse_args(["run", "proj", "--tran", "1m", "--json"])
        out_j = io.StringIO()
        with mock.patch.object(cli_main, "open_project", return_value=fake_session.project), \
             mock.patch.object(cli_main, "Session", return_value=fake_session), \
             mock.patch.object(cli_main, "preflight", return_value=[]), \
             redirect_stdout(out_j), redirect_stderr(io.StringIO()):
            code_j = cli_main.run(args_j)
        self.assertEqual(code_j, 0)
        data = json.loads(out_j.getvalue())
        self.assertTrue(any("PWL reduced" in w["text"] for w in data["warnings"]))
        self.assertEqual(data["attempt"], "gminstep")
        self.assertEqual(data["log"], ["singular matrix"])

    def test_run_py_isolates_kispice_cache(self) -> None:
        from tests import run as test_run

        with tempfile.TemporaryDirectory(prefix="kispice-user-cache-") as user_cache:
            seen = {}

            def fake_subproc(cmd, cwd=None, stdout=None, stderr=None, env=None):
                seen["cache"] = (env or {}).get("KISPICE_CACHE")
                seen["exists_during"] = bool(seen["cache"] and Path(seen["cache"]).is_dir())
                return SimpleNamespace(returncode=0, stdout=b"OK\n")

            with mock.patch.dict(os.environ, {"KISPICE_CACHE": user_cache}), \
                 mock.patch.object(test_run.subprocess, "run", side_effect=fake_subproc):
                name, code, _, _ = test_run.run("test_fake")
            self.assertEqual((name, code), ("test_fake", 0))
            self.assertTrue(seen["exists_during"])
            self.assertNotEqual(seen["cache"], user_cache)
            self.assertFalse(Path(seen["cache"]).exists())


if __name__ == "__main__":
    unittest.main()
