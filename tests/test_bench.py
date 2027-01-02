"""The bench: values with variables, and what a wrong bench gives."""
import copy
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice import __main__ as cli_main, bench
from kispice.expr import ExprError, number
from kispice.kicad.design import Component, Design, Pin
from kispice.parts.choose import choose
from kispice.parts.model import Model
from kispice.project import Project
from kispice.session import Session
from kispice.sim.faults import unknown_drivers
from kispice.terminal import ERROR

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

KICAD = ngrun.installed()


class Formulas(unittest.TestCase):
    def test_with_and_without_braces(self):
        for text, value in (("{12*K}", 24.0), ("12*K", 24.0), (" { 4.7k * K } ", 9400.0), ("{K}", 2.0), ("{4.7k}", 4700.0), ("4k7", 4700.0), ("{-K/4}", -0.5)):
            self.assertAlmostEqual(number(text, {"K": 2.0}), value, 9, text)

    def test_wrong_formulas(self):
        for text in ("{}", "{K", "{K}}", "{2*NO}", "", "{1/0}"):
            with self.assertRaises(ExprError, msg=text):
                number(text, {"K": 2.0})

    def test_a_variable_uses_the_variables_before_it(self):
        self.assertEqual(bench.values({"vars": [{"name": "A", "value": 2}, {"name": "B", "value": "{3*A}"}]}), {"A": 2.0, "B": 6.0})

    def test_variable_bounds_use_bench_values_and_si_numbers(self):
        scale = {"name": "Scale", "value": "10k"}
        with self.assertRaisesRegex(bench.BenchError, "^vars: K1: low must be below high$"):
            bench.normalize({"vars": [{"name": "K1", "low": "{2*Scale}", "high": "1k"}, scale]})
        for bounds in ({"low": "900", "high": "1k"}, {"low": "{Scale/2}", "high": "10k"},
                       {"low": "{Scale}", "high": "10k"}, {"low": "100k"}, {"low": None, "high": "1k"},
                       {"low": "100k", "high": ""}, {"low": "{Missing}", "high": "1k"}, {}):
            with self.subTest(bounds=bounds):
                entry = dict(bounds, name="K1", value=1)
                self.assertEqual(bench.normalize({"vars": [entry, scale]})["vars"][0], entry)

    def test_literal_bounds_are_checked_even_with_an_invalid_variable_value(self):
        invalid = {"name": "Scale", "value": "{Missing}"}
        with self.assertRaisesRegex(bench.BenchError, "^vars: K1: low must be below high$"):
            bench.normalize({"vars": [invalid, {"name": "K1", "low": "100k", "high": "1k"}]})
        normal = bench.normalize({"vars": [invalid, {"name": "K1", "low": "{Scale}", "high": "1k"}]})
        self.assertIn("Scale: the name 'Missing' is not known", bench.check_values(normal))

    def test_generator_keys_follow_the_schema_not_the_shape(self):
        generator = {"id": "SIG1", "type": "generator", "plus": "/VIN", "shape": "dc", "duty": 0.6}
        self.assertEqual(bench.normalize({"sources": [generator]})["sources"][0]["duty"], 0.6)
        with self.assertRaisesRegex(bench.BenchError, "^sources SIG1: unknown key 'freq'\\.$"):
            bench.normalize({"sources": [dict(generator, freq=100)]})

    def test_ac_default_points_and_saved_value(self):
        self.assertEqual(bench.normalize({"analysis": {"type": "ac"}})["analysis"]["points"], 50)
        self.assertEqual(bench.normalize({"analysis": {"type": "ac", "points": 20}})["analysis"]["points"], 20)

    def test_cli_run_ac_points_validation(self):
        for argv in (
            ["run", "proj", "--tran", "1m", "--points", "10"],
            ["run", "proj", "--dc", "PSU1", "0", "5", "1", "--points", "10"],
            ["run", "proj", "--points", "10"],
            ["run", "proj", "--ac", "10", "1M", "--points", "0"],
            ["run", "proj", "--ac", "10", "1M", "--points", "1001"],
        ):
            with self.subTest(argv=argv), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(cli_main.main(argv), ERROR)
        args = cli_main.parser().parse_args(["run", "proj", "--ac", "10", "1M", "--points", "100"])
        self.assertEqual(args.points, 100)
        seen = []

        class FakeSession:
            def __init__(self, project, watch=False):
                pass

            def analysis_of(self, given):
                seen.append(given)
                raise ValueError("stop")

            def close(self):
                pass

        with mock.patch.object(cli_main, "open_project", return_value=SimpleNamespace(bench={"analysis": {"type": "op"}})), \
             mock.patch.object(cli_main, "Session", FakeSession):
            with self.assertRaisesRegex(ValueError, "stop"):
                cli_main.run(args)
        self.assertEqual(seen[0]["points"], 100)


def _rectifier_circuit(source_tail="SIN(0 12 50)", tr_dnp=False, bridge_dnp=False, clamp_only=False, out_net="/rect"):
    design = Design("rect", ground="GND")
    v1 = Component("V1", "VSIN", part="VSIN", fields={"Sim.Device": "V"}, pins={
        "1": Pin("V1", "1", "+", "passive", "/ac_in"),
        "2": Pin("V1", "2", "-", "passive", "GND"),
    })
    comps = {"V1": v1}
    models = {
        "V1": Model("V1", "kicad", "kicad", "SPICE model of the schematic: " + source_tail, element="V", two_pin=True, pins=("1", "2"), write=lambda w, m: None),
    }
    if clamp_only:
        d1 = Component("D1", "1N4148", lib="Diode", part="D", pins={
            "1": Pin("D1", "1", "K", "passive", out_net),
            "2": Pin("D1", "2", "A", "passive", "/ac_in"),
        })
        comps["D1"] = d1
        models["D1"] = choose(d1, {}, None)
    else:
        tr = Component("T1", "12V", lib="Device", part="Transformer_1P_1S", dnp=tr_dnp, pins={
            "1": Pin("T1", "1", "P1", "passive", "/ac_in"),
            "2": Pin("T1", "2", "P2", "passive", "GND"),
            "3": Pin("T1", "3", "S1", "passive", "/sec1"),
            "4": Pin("T1", "4", "S2", "passive", "/sec2"),
        })
        br = Component("D1", "MB6S", lib="Diode_Bridge", part="D_Bridge_+AA-", dnp=bridge_dnp, pins={
            "1": Pin("D1", "1", "+", "passive", out_net),
            "2": Pin("D1", "2", "~", "passive", "/sec1"),
            "3": Pin("D1", "3", "~", "passive", "/sec2"),
            "4": Pin("D1", "4", "-", "passive", "GND"),
        })
        comps.update({"T1": tr, "D1": br})
        models.update({"T1": choose(tr, {}, None), "D1": choose(br, {}, None)})
    u1 = Component("U1", "LM7805", lib="Regulator_Linear", part="LM7805_TO220", pins={
        "1": Pin("U1", "1", "VI", "power_in", out_net),
        "2": Pin("U1", "2", "GND", "power_in", "GND"),
        "3": Pin("U1", "3", "VO", "power_out", "+5V"),
    })
    comps["U1"] = u1
    models["U1"] = choose(u1, {}, None)
    design.components = comps
    for c in comps.values():
        for p in c.pins.values():
            if p.net:
                design.nets.setdefault(p.net, []).append(p)
    return design, models, bench.empty()


class RectifiedFeed(unittest.TestCase):
    def test_ac_transformer_bridge_regulator_has_no_warning(self):
        design, models, b = _rectifier_circuit()
        self.assertEqual(bench.unpowered(design, models, b), [])
        self.assertEqual(bench.suggest_sources(design, models, b), [])

    def test_voltage_named_net_behind_rectifier_gets_no_auto_supply(self):
        design, models, b = _rectifier_circuit(out_net="+12V")
        self.assertEqual(bench.unpowered(design, models, b), [])
        self.assertEqual(bench.suggest_sources(design, models, b), [])

    def test_warning_stays_for_dc_unfitted_and_clamp(self):
        for name, kwargs in (
            ("dc_only", {"source_tail": "DC 12"}),
            ("tr_dnp", {"tr_dnp": True}),
            ("bridge_dnp", {"bridge_dnp": True}),
            ("clamp_only", {"clamp_only": True}),
        ):
            with self.subTest(case=name):
                design, models, b = _rectifier_circuit(**kwargs)
                self.assertEqual([u["net"] for u in bench.unpowered(design, models, b)], ["/rect"])

    def test_negative_voltage_net_walk(self):
        design = Design("neg", ground="GND")
        tr = Component("T1", "12V", part="TR_AUX", pins={
            "1": Pin("T1", "1", "1", "passive", "/ac_in"),
            "2": Pin("T1", "2", "2", "passive", "GND"),
            "3": Pin("T1", "3", "3", "passive", "/sec1"),
            "4": Pin("T1", "4", "4", "passive", "GND"),
        })
        br = Component("D1", "MB6S", lib="Diode_Bridge", part="D_Bridge_+AA-", pins={
            "1": Pin("D1", "1", "+", "passive", "GND"),
            "2": Pin("D1", "2", "~", "passive", "/sec1"),
            "3": Pin("D1", "3", "~", "passive", "GND"),
            "4": Pin("D1", "4", "-", "passive", "-12V"),
        })
        u1 = Component("U1", "LM7905", lib="old", part="7905", pins={
            "1": Pin("U1", "1", "GND", "power_in", "GND"),
            "2": Pin("U1", "2", "VI", "power_in", "-12V"),
            "3": Pin("U1", "3", "VO", "power_out", "-5V"),
        })
        design.components = {"T1": tr, "D1": br, "U1": u1}
        for c in design.components.values():
            for p in c.pins.values():
                if p.net:
                    design.nets.setdefault(p.net, []).append(p)
        models = {ref: choose(c, {}, None) for ref, c in design.components.items()}
        b = bench.normalize({"sources": [{"id": "SIG1", "type": "generator", "plus": "/ac_in", "shape": "sine", "on": True}]})
        self.assertEqual(bench.unpowered(design, models, b), [])
        self.assertEqual(bench.suggest_sources(design, models, b), [])
        b["sources"][0]["shape"] = "dc"
        self.assertEqual([u["net"] for u in bench.unpowered(design, models, b)], ["-12V"])
        self.assertEqual(len(bench.suggest_sources(design, models, b)), 1)
        suggested = bench.suggest_sources(design, models, b)[0]
        self.assertIs(bench.normalize({"sources": [suggested]})["sources"][0]["auto"], True)


class BatteryReturn(unittest.TestCase):
    def test_negative_battery_terminal_stays_visible_to_faults_only(self):
        bt = Component("BT1", "3V", lib="Device", part="Battery_Cell", pins={
            "1": Pin("BT1", "1", "+", "passive", "BOOST"),
            "2": Pin("BT1", "2", "-", "passive", "BIAS"),
        })
        u1 = Component("U1", "DRV", lib="Custom", part="DRV", pins={
            "1": Pin("U1", "1", "OUT", "output", "BIAS"),
            "2": Pin("U1", "2", "GND", "power_in", "GND"),
        })
        design = Design("batt", components={"BT1": bt, "U1": u1}, ground="GND")
        for c in design.components.values():
            for p in c.pins.values():
                if p.net:
                    design.nets.setdefault(p.net, []).append(p)
        models = {
            "BT1": choose(bt, {}, None),
            "U1": choose(u1, {}, None),
        }
        b = bench.empty()
        self.assertEqual(bench.held_nets(design, models, b), {"BOOST"})
        self.assertEqual(bench.held_nets(design, models, b, include_battery_return=True), {"BOOST", "BIAS"})
        self.assertEqual(unknown_drivers(SimpleNamespace(design=design, models=models, bench=b), ["BIAS"]), ["U1"])

        # Voltage-named return net with a power_in pin must not trigger redundant supply suggestions.
        bt_neg = Component("BT1", "3V", lib="Device", part="Battery_Cell", pins={
            "1": Pin("BT1", "1", "+", "passive", "GND"),
            "2": Pin("BT1", "2", "-", "passive", "-3V"),
        })
        load = Component("U2", "IC", lib="Custom", part="IC", pins={
            "1": Pin("U2", "1", "VSS", "power_in", "-3V"),
            "2": Pin("U2", "2", "GND", "power_in", "GND"),
        })
        design_neg = Design("batt-neg", components={"BT1": bt_neg, "U2": load}, ground="GND")
        for c in design_neg.components.values():
            for p in c.pins.values():
                if p.net:
                    design_neg.nets.setdefault(p.net, []).append(p)
        models_neg = {ref: choose(c, {}, None) for ref, c in design_neg.components.items()}
        self.assertEqual(bench.suggest_sources(design_neg, models_neg, b), [])
        self.assertEqual(bench.unpowered(design_neg, models_neg, b), [])


@unittest.skipUnless(KICAD, "KiCad is not installed")
class InTheProject(unittest.TestCase):
    def test_deck_rejects_unknown_step_current_keys_before_defaults(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / "buck-converter"
            ngrun.copy_project(EXAMPLE.parent / project.name, project)
            path = project / "buck-converter.kispice.json"
            raw = json.loads(path.read_text(encoding="utf-8"))
            step = {"id": "LOAD1", "type": "step", "plus": raw["loads"][0]["plus"]}
            for settings, pulse in (({"from_amps": 0.5}, None), ({"to_amps": 1.5}, None),
                                    ({"low": 0.5, "high": 1.5}, "PULSE(0.5 1.5 "), ({}, "PULSE(0 0.1 ")):
                with self.subTest(settings=settings), mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
                    raw["loads"][0] = dict(step, **settings)
                    path.write_text(json.dumps(raw), encoding="utf-8")
                    status = cli_main.main(["deck", str(project)])
                    if pulse is None:
                        self.assertEqual(status, 2)
                        self.assertIn("loads LOAD1: unknown key %r; use low/high for step current." % next(iter(settings)), err.getvalue())
                        self.assertEqual(out.getvalue(), "")
                    else:
                        self.assertEqual(status, 0, err.getvalue())
                        self.assertIn(pulse, out.getvalue())

    def test_battery_deck_with_and_without_ramp_and_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / EXAMPLE.name
            ngrun.copy_project(EXAMPLE, project)
            path = project / "sensor-board.kispice.json"
            battery = {"id": "BAT1", "type": "battery", "plus": "/VIN"}
            for settings in ({"volts": 9, "rout": 0.1, "ramp": "2m", "limit": 0.2}, {}, {"frequency": 100}):
                with self.subTest(settings=settings), mock.patch("sys.stdout", io.StringIO()) as out, mock.patch("sys.stderr", io.StringIO()) as err:
                    path.write_text(json.dumps({"sources": [dict(battery, **settings)]}), encoding="utf-8")
                    status = cli_main.main(["deck", str(project), "--tran", "5m"])
                    if "frequency" in settings:
                        self.assertEqual(status, 2)
                        self.assertIn("sources BAT1: unknown key 'frequency'", err.getvalue())
                        self.assertEqual(out.getvalue(), "")
                    else:
                        self.assertEqual(status, 0, err.getvalue())
                        lines = out.getvalue().lower().splitlines()
                        source = next(line for line in lines if line.startswith("v_bat1_set "))
                        if settings:
                            self.assertTrue(source.endswith(" dc 9 pwl(0 0 0.002 9)"), source)
                            limiter = next(line for line in lines if line.startswith("b_bat1 "))
                            self.assertIn("i(v_s_bat1)-0.2", limiter)
                        else:
                            self.assertTrue(source.endswith(" dc 3.7"), source)
                            self.assertFalse(any(line.startswith("b_bat1 ") for line in lines))

    def project(self):
        """Return the example in a new folder, without its bench file."""
        folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("[!~]*.kicad_*"):
            shutil.copy(str(f), str(folder))
        return Project(folder)

    def test_one_variable_moves_a_source_and_a_part(self):
        project = self.project()
        new = copy.deepcopy(project.bench)
        new["vars"].append({"name": "K", "value": 2})
        bench.set_value(new, "PSU1.volts", "{4*K}", project.models)
        bench.set_value(new, "R4", "{10k*K}", project.models)
        project.set_bench(new)
        lines = project.deck().text().lower().splitlines()
        self.assertEqual([line.split()[-1] for line in lines if line.split()[0] in ("v_psu1_set", "r_r4")], ["20000", "8"])

    def test_a_rule_for_a_value_shows_in_each_part(self):
        session = Session(self.project(), watch=False)
        self.addCleanup(session.close)
        parts = session.project.design.components
        twins = [ref for ref, c in parts.items() if (c.value, c.part) == (parts["C2"].value, parts["C2"].part)]
        self.assertGreater(len(twins), 1)
        session.set_part("C2", {"model": {"type": "open"}}, everywhere=True)
        rows = {p["ref"]: p for p in session.state()["parts"]}
        self.assertEqual([(rows[r]["origin"], rows[r]["rule"], rows[r]["entry"]) for r in twins], [("open", True, {"model": {"type": "open"}})] * len(twins))
        self.assertFalse(rows["R4"]["rule"])
        session.set_part(twins[0], {"model": {"type": "short"}})
        self.assertEqual({r: p["rule"] for r, p in ((r["ref"], r) for r in session.state()["parts"]) if r in twins}, {r: r != twins[0] for r in twins})
        session.set_part(twins[1], {"model": None}, everywhere=True)
        self.assertEqual([r["ref"] for r in session.state()["parts"] if r["rule"]], [])


class ScopeCsvTest(unittest.TestCase):
    def _build_source(self, folder: Path, item: dict) -> tuple:
        from kispice.kicad.design import Design
        from kispice.ngspice.deck import Builder
        design = Design(name="scope", components={}, nets={"IN": [], "GND": []}, ground="GND", nodes={"IN": "in", "GND": "0"})
        b = bench.normalize({"sources": [item]})
        deck = Builder(design, {}, b, folder=folder).build({"type": "op"})
        return deck, next(line for line in deck.lines if line.startswith("V_") and "_set " in line)

    def test_header_units_scale_points(self):
        import math
        from kispice.ngspice.deck import _read_points
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Time (ms), Voltage (mV): 1 V 1 kHz sine over 0..5 ms
            f = folder / "sine_ms_mv.csv"
            lines = ["Oscilloscope capture", "Time (ms),Voltage (mV)"]
            for i in range(101):
                t_ms = i * 0.05
                v_mv = 1000.0 * math.sin(2.0 * math.pi * 1.0 * t_ms)
                lines.append("%.4f,%.4f" % (t_ms, v_mv))
            f.write_text("\n".join(lines) + "\n", encoding="utf-8")
            pts = _read_points({"id": "SIG1", "shape": "csv", "file": "sine_ms_mv.csv"}, {}, folder)
            self.assertAlmostEqual(pts[-1][0], 0.005, places=9)
            self.assertAlmostEqual(max(v for _, v in pts), 1.0, delta=0.01)

            # Square brackets + micro sign + kV
            f2 = folder / "us_uv.csv"
            f2.write_text("Time [µs],CH1 [µV]\n0,0\n100,500000\n", encoding="utf-8")
            pts2 = _read_points({"id": "SIG1", "shape": "csv", "file": "us_uv.csv"}, {}, folder)
            self.assertAlmostEqual(pts2[1][0], 1e-4, places=12)
            self.assertAlmostEqual(pts2[1][1], 0.5, places=9)

            # Plain Time(s),Volt(V) unchanged
            f3 = folder / "sv.csv"
            f3.write_text("Time(s),Volt(V)\n0,0\n0.001,2.5\n", encoding="utf-8")
            pts3 = _read_points({"id": "SIG1", "shape": "csv", "file": "sv.csv"}, {}, folder)
            self.assertEqual(pts3, [(0.0, 0.0), (0.001, 2.5)])

    def test_op_dc_value_interpolates_at_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Negative start crossing zero
            (folder / "cross.csv").write_text("Time(ms),Volt(V)\n-2,4\n0,0\n2,2\n", encoding="utf-8")
            _, line = self._build_source(folder, {"id": "SIG1", "type": "generator", "plus": "IN", "shape": "csv", "file": "cross.csv"})
            self.assertIn("DC 0 ", line)

            # Interpolates between -1 ms (0 V) and +1 ms (4 V) -> 2 V
            (folder / "mid.csv").write_text("Time(ms),Volt(V)\n-1,0\n1,4\n", encoding="utf-8")
            _, line_mid = self._build_source(folder, {"id": "SIG1", "type": "generator", "plus": "IN", "shape": "csv", "file": "mid.csv"})
            self.assertIn("DC 2 ", line_mid)

            # All-negative file uses its last value
            (folder / "neg.csv").write_text("Time(ms),Volt(V)\n-3,1\n-1,5\n", encoding="utf-8")
            _, line_neg = self._build_source(folder, {"id": "SIG1", "type": "generator", "plus": "IN", "shape": "csv", "file": "neg.csv"})
            self.assertIn("DC 5 ", line_neg)

    def test_semicolon_tab_and_bad_file_message(self):
        from kispice.ngspice.deck import DeckError, _read_points
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Semicolon with decimal comma
            (folder / "de.csv").write_text("Time (ms);Volt (mV)\n0,0;0,0\n1,5;500,5\n", encoding="utf-8")
            pts_de = _read_points({"id": "SIG1", "shape": "csv", "file": "de.csv"}, {}, folder)
            self.assertAlmostEqual(pts_de[1][0], 0.0015, places=9)
            self.assertAlmostEqual(pts_de[1][1], 0.5005, places=9)

            # Semicolon with decimal dot
            (folder / "semi.csv").write_text("0.0;0.0\n0.002;3.3\n", encoding="utf-8")
            pts_semi = _read_points({"id": "SIG1", "shape": "csv", "file": "semi.csv"}, {}, folder)
            self.assertEqual(pts_semi, [(0.0, 0.0), (0.002, 3.3)])

            # Tab-separated
            (folder / "tab.csv").write_text("Time (s)\tCH1 (V)\n0.0\t1.0\n0.001\t2.0\n", encoding="utf-8")
            (folder / "tabcomma.csv").write_text("0\t0\n0,001\t5\n0,002\t0\n", encoding="utf-8")
            self.assertEqual(_read_points({"id": "SIG1", "shape": "csv", "file": "tabcomma.csv"}, {}, folder), [(0.0, 0.0), (0.001, 5.0), (0.002, 0.0)])
            pts_tab = _read_points({"id": "SIG1", "shape": "csv", "file": "tab.csv"}, {}, folder)
            self.assertEqual(pts_tab, [(0.0, 1.0), (0.001, 2.0)])

            # No numeric row: clear message
            (folder / "bad.csv").write_text("foo,bar\nbaz,qux\n", encoding="utf-8")
            with self.assertRaisesRegex(DeckError, r"SIG1: no line with two numbers in bad\.csv \(comma, semicolon or tab; decimal point or comma\)"):
                _read_points({"id": "SIG1", "shape": "csv", "file": "bad.csv"}, {}, folder)

    def test_pwl_and_csv_delay(self):
        from kispice.session import _SHAPE_KEYS
        self.assertIn("delay", _SHAPE_KEYS["pwl"])
        self.assertIn("delay", _SHAPE_KEYS["csv"])
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # PWL knots 0/1m/2m with delay 2m -> shifted to 2m/3m/4m (peak at 3 ms), DC value holds first knot (0 V)
            _, pwl_line = self._build_source(folder, {
                "id": "SIG1", "type": "generator", "plus": "IN", "shape": "pwl",
                "points": [[0, 0], [1e-3, 5], [2e-3, 0]], "delay": 2e-3,
            })
            self.assertIn("DC 0 ", pwl_line)
            self.assertIn("PWL(0.002 0 0.003 5 0.004 0)", pwl_line)
            # CSV with same knots and delay 2m
            (folder / "pulse.csv").write_text("Time(ms),Volt(V)\n0,1\n1,5\n2,1\n", encoding="utf-8")
            _, csv_line = self._build_source(folder, {
                "id": "SIG1", "type": "generator", "plus": "IN", "shape": "csv",
                "file": "pulse.csv", "delay": 2e-3,
            })
            self.assertIn("DC 1 ", csv_line)
            self.assertIn("PWL(0.002 1 0.003 5 0.004 1)", csv_line)

    def test_skipped_rows_warning(self):
        from kispice.ngspice.deck import _read_points
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            # Header lines must NOT trigger warning; blank cell mid-file MUST warn
            (folder / "gap.csv").write_text("Scope export\nTime(s),Volt(V)\n0,0\n0.001,\n0.002,2\n0.003,bad\n0.004,4\n", encoding="utf-8")
            warnings = []
            pts = _read_points({"id": "SIG1", "shape": "csv", "file": "gap.csv"}, {}, folder, warnings)
            self.assertEqual(len(pts), 3)
            self.assertEqual(warnings, ["SIG1: 2 rows of the file were skipped (first: line 4)"])

            # Clean file with headers stays silent
            (folder / "clean.csv").write_text("Scope export\nTime(s),Volt(V)\n0,0\n0.001,1\n", encoding="utf-8")
            clean_warnings = []
            _read_points({"id": "SIG1", "shape": "csv", "file": "clean.csv"}, {}, folder, clean_warnings)
            self.assertEqual(clean_warnings, [])

    def test_unsorted_time_reports_line_and_value(self):
        from kispice.ngspice.deck import DeckError, _read_points
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "unsorted.csv").write_text("Time(s),Volt(V)\n0,0\n0.002,1\n0.001,2\n", encoding="utf-8")
            with self.assertRaisesRegex(DeckError, r"SIG1: line 4: time 0\.001 is not after the line before\."):
                _read_points({"id": "SIG1", "shape": "csv", "file": "unsorted.csv"}, {}, folder)

            (folder / "repeat.csv").write_text("0,0\n0.002,1\n0.002,2\n", encoding="utf-8")
            with self.assertRaisesRegex(DeckError, r"SIG1: line 3: time 0\.002 is not after the line before\."):
                _read_points({"id": "SIG1", "shape": "csv", "file": "repeat.csv"}, {}, folder)


if __name__ == "__main__":
    unittest.main()
