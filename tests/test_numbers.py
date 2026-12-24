"""Regression tests for numeric defects in deck, expr, ics, studies, values, checks and bench."""

from __future__ import annotations

import copy
import csv
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import bench, values
from kispice.expr import ExprError, Wave, evaluate, parse
from kispice.kicad.design import Component, Design, Pin
from kispice.ngspice.deck import Builder, Deck
from kispice.parts import ics
from kispice.parts.model import Model, Param, smooth_positive
from kispice.project import Project
from kispice.sim import checks, studies
from tests import ngrun


def _simple_design(with_ground: bool = True) -> Design:
    design = Design("test")
    r1 = Component("R1", "1k", part="R")
    r1.pins = {"1": Pin("R1", "1", "1", net="/VIN"), "2": Pin("R1", "2", "2", net="GND")}
    design.components["R1"] = r1
    design.nets["/VIN"] = [r1.pins["1"]]
    design.nets["GND"] = [r1.pins["2"]]
    if with_ground:
        design.set_ground("GND")
    return design


def _resistor_model(ref: str, ohms: float, watts: float = 0.25) -> Model:
    m = Model(ref, "R", "ideal", two_pin=True, pins=("1", "2"))
    m.params["R"] = Param(ohms, "ohm", 1.0, 1e6, True, "Resistance")
    m.limits["watts"] = watts
    m.write = lambda w, mm: w.add("R", "", "%s %s %s" % (w.node("1"), w.node("2"), ohms))
    return m


class _Env:
    def __init__(self, vars_: dict):
        self._vars = vars_

    def variable(self, name: str):
        return self._vars[name]

    def signal(self, kind: str, names):
        raise KeyError(names)


def _eval(text: str, vars_: dict):
    return evaluate(parse(text), _Env(vars_))


def _fake_project(design: Design, models: dict, b: dict) -> SimpleNamespace:
    return SimpleNamespace(design=design, models=models, bench=b, folder=Path("."), netlist=None)


class NegativeSupplyTest(unittest.TestCase):
    def _psu_deck(self, volts: float, limit: float, load_ohms: float, analysis: dict) -> Deck:
        design = _simple_design()
        models = {"R1": _resistor_model("R1", load_ohms)}
        b = bench.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "/VIN", "volts": volts, "limit": limit}], "analysis": analysis})
        return Builder(design, models, b).build(analysis)

    def test_deck_uses_tanh_sign_and_ngspice_limits_negative_and_sweep(self) -> None:
        deck = self._psu_deck(-5.0, 1.0, 1000.0, {"type": "op"})
        b_lines = [line for line in deck.lines if line.startswith("B_")]
        self.assertEqual(len(b_lines), 1)
        self.assertIn("tanh(V(psu1_set)/0.01)", b_lines[0])
        if not ngrun.available():
            self.skipTest("ngspice is not installed")

        # Negative voltage unloaded/1k: -5.000 V
        vec, log, ok = ngrun.run(deck.text())
        self.assertTrue(ok, log)
        node = deck.nodes["/VIN"].lower()
        key = "v(%s)" % node if "v(%s)" % node in vec else node
        vin = vec[key][-1]
        self.assertAlmostEqual(vin, -5.0, delta=0.02)

        # Negative voltage current limit: 1 ohm load, 1.0 A limit -> ~ -1 V
        lim_deck = self._psu_deck(-5.0, 1.0, 1.0, {"type": "op"})
        vec, log, ok = ngrun.run(lim_deck.text())
        self.assertTrue(ok, log)
        self.assertAlmostEqual(vec[key][-1], -1.0, delta=0.05)

        # Positive voltage must match old formula within relative 1e-6
        pos_deck = self._psu_deck(5.0, 1.0, 1.0, {"type": "op"})
        old_lines = []
        for line in pos_deck.lines:
            if line.startswith("B_"):
                old_lines.append("B_psu1 psu1_e 0 V=V(psu1_set)-1000*(%s)+1e6*(%s)" % (
                    smooth_positive("i(V_s_psu1)-1", 1e-4),
                    smooth_positive("-i(V_s_psu1)-0.001", 1e-6),
                ))
            else:
                old_lines.append(line)
        old_text = "\n".join(["* old"] + old_lines + [".op", ".end", ""])
        vec_new, log_new, ok_new = ngrun.run(pos_deck.text())
        vec_old, log_old, ok_old = ngrun.run(old_text)
        self.assertTrue(ok_new and ok_old, log_new + "\n" + log_old)
        v_new, v_old = vec_new[key][-1], vec_old[key][-1]
        self.assertLessEqual(abs(v_new - v_old) / abs(v_old), 1e-6)

        # DC sweep crossing 0 V
        sw_deck = self._psu_deck(0.0, 0.5, 10.0, {"type": "dc", "source": "PSU1", "start": -6.0, "stop": 6.0, "step": 0.5})
        vec, log, ok = ngrun.run(sw_deck.text())
        self.assertTrue(ok, log)
        self.assertAlmostEqual(vec[key][0], -5.0, delta=0.05)
        self.assertAlmostEqual(vec[key][-1], 5.0, delta=0.05)
        self.assertAlmostEqual(vec[key][len(vec[key]) // 2], 0.0, delta=0.05)

    def test_stress_limit_alarm_uses_peak_for_negative_current(self) -> None:
        design = _simple_design()
        b = bench.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "/VIN", "volts": -5.0, "limit": 1.0}]})
        project = _fake_project(design, {"R1": _resistor_model("R1", 1000.0)}, b)
        result = SimpleNamespace(
            kind="op",
            design=design,
            models={},
            values={},
            deck=SimpleNamespace(supplies={"PSU1": ("v_s_psu1#branch", "/VIN", "GND")}),
            _current=lambda name: -1.0,
        )
        rows = checks.stress(project, result)  # type: ignore[arg-type]
        self.assertTrue(any(r["ref"] == "PSU1" and r["what"] == "current limit" for r in rows))


class ExprEdgesAndCyclesTest(unittest.TestCase):
    def _rc_pulse_train(self) -> Wave:
        tau = 50e-6
        period = 1e-3
        dt = 0.5e-6
        xs = [i * dt for i in range(int(2e-3 / dt) + 1)]
        ys = []
        v = 0.0
        for t in xs:
            target = 1.0 if (t % period) < 0.5 * period else 0.0
            v += (target - v) * (1.0 - math.exp(-dt / tau))
            ys.append(v)
        ys[-1] = 0.02  # small residual at end
        return Wave(xs, ys, "time")

    def test_rise_fall_overshoot_settle_on_pulse_train(self) -> None:
        w = self._rc_pulse_train()
        rise = _eval("rise(x)", {"x": w})
        fall = _eval("fall(x)", {"x": w})
        expected = 50e-6 * math.log(9.0)  # ~109.86 us
        self.assertAlmostEqual(rise, expected, delta=0.05 * expected)
        self.assertAlmostEqual(fall, expected, delta=0.05 * expected)
        with self.assertRaises(ExprError) as cm:
            _eval("overshoot(x)", {"x": w})
        self.assertIn("overshoot() needs a trace that ends at a new level", str(cm.exception))
        with self.assertRaises(ExprError) as cm:
            _eval("settle(x)", {"x": w})
        self.assertIn("settle() needs a trace that ends at a new level", str(cm.exception))

    def test_window_and_at_bounds_and_descending_axis(self) -> None:
        xs = [i * 1e-4 for i in range(21)]  # 0 to 2m
        ramp = Wave(xs, [x / 1e-3 for x in xs], "time")
        with self.assertRaises(ExprError) as cm:
            _eval("avg(a, 5m, 9m)", {"a": ramp})
        self.assertEqual(str(cm.exception), "the window 5m to 9m is outside the data (0 to 2m)")
        for expr in ("max(a, 5m, 9m)", "min(a, 5m, 9m)", "rms(a, 5m, 9m)", "pp(a, 5m, 9m)", "at(a, 10m)"):
            with self.assertRaises(ExprError, msg=expr):
                _eval(expr, {"a": ramp})
        self.assertAlmostEqual(_eval("avg(a, 2m, 0)", {"a": ramp}), _eval("avg(a, 0, 2m)", {"a": ramp}), places=9)
        self.assertAlmostEqual(_eval("at(a, 0.002000000001)", {"a": ramp}), 2.0, places=9)

        # Descending DC sweep equals ascending
        asc_x = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
        asc_y = [x * x for x in asc_x]
        desc_x = list(reversed(asc_x))
        desc_y = list(reversed(asc_y))
        asc = Wave(asc_x, asc_y, "sweep")
        desc = Wave(desc_x, desc_y, "sweep")
        self.assertAlmostEqual(_eval("avg(a, 1, 4)", {"a": desc}), _eval("avg(a, 1, 4)", {"a": asc}), places=9)
        self.assertAlmostEqual(_eval("rms(a, 1, 4)", {"a": desc}), _eval("rms(a, 1, 4)", {"a": asc}), places=9)

    def test_freq_period_duty_hysteresis_and_flat_error(self) -> None:
        # 200 Hz sine with deterministic +/-2% noise
        n = 4000
        xs = [i * 25e-3 / n for i in range(n + 1)]
        ys = [math.sin(2 * math.pi * 200.0 * t) + 0.02 * math.sin(2 * math.pi * 9700.0 * t) for t in xs]
        noisy = Wave(xs, ys, "time")
        self.assertAlmostEqual(_eval("freq(x)", {"x": noisy}), 200.0, delta=5.0)
        self.assertAlmostEqual(_eval("period(x)", {"x": noisy}), 5e-3, delta=0.15e-3)
        self.assertAlmostEqual(_eval("duty(x)", {"x": noisy}), 0.5, delta=0.05)

        # 3.3 V DC with 1e-12 ripple
        flat = Wave([0.0, 1e-3, 2e-3, 3e-3, 4e-3], [3.3, 3.3 + 1e-12, 3.3 - 1e-12, 3.3 + 1e-12, 3.3], "time")
        for fn in ("freq(x)", "period(x)", "duty(x)"):
            with self.assertRaises(ExprError, msg=fn) as cm:
                _eval(fn, {"x": flat})
            self.assertEqual(str(cm.exception), "the trace does not change")

        # A pulse that only just passes the middle is no pulse. The duty cycle must not pair its rise with the next fall.
        levels = [0, 0, 1, 1, 0, 0, 0.52, 0, 0, 1, 1, 0, 0, 1, 1, 0]
        runt = Wave([i * 1e-3 for i in range(len(levels))], [float(v) for v in levels], "time")
        self.assertAlmostEqual(_eval("period(x)", {"x": runt}), 5.5e-3, places=9)
        self.assertAlmostEqual(_eval("duty(x)", {"x": runt}), 4 / 11, places=9)

    def test_bw_and_unity_reject_negative_values(self) -> None:
        freqs = [10.0 * (10.0 ** (i / 50.0)) for i in range(251)]
        gain = Wave(freqs, [1.0 / (1.0 + 1j * f / 1000.0) for f in freqs], "frequency")
        self.assertAlmostEqual(_eval("bw(a)", {"a": gain}), 1000.0, delta=25.0)
        with self.assertRaises(ExprError) as cm:
            _eval("bw(db(a))", {"a": gain})
        self.assertEqual(str(cm.exception), "bw() needs a ratio, not dB: use bw(V(OUT)/V(IN)) without db()")
        with self.assertRaises(ExprError) as cm:
            _eval("unity(db(a))", {"a": gain})
        self.assertIn("needs a ratio, not dB", str(cm.exception))


class RegulatorVoltageTest(unittest.TestCase):
    def test_fixed_voltage_rules(self) -> None:
        cases = {
            "LM2940CT-12": 12.0,
            "LM2937-15": 15.0,
            "LM1085-12": 12.0,
            "L4940-12": 12.0,
            "LM340T-12": 12.0,
            "LM2576-24": 24.0,
            "MIC29300-18": 18.0,
            "LM2940-10": 10.0,
            "LM78-12": 12.0,
            "7805": 5.0,
            "7912": -12.0,
            "LM7812": 12.0,
            "LM7912": -12.0,
            "L7805": 5.0,
            "MC7812": 12.0,
            "UA7805": 5.0,
            "LM2576-5.0": 5.0,
            "LM2596-3.3": 3.3,
            "LM2940-05": 5.0,
            "AMS1117-15": 1.5,
            "AP1117-18": 1.8,
            "LD1117-33": 3.3,
            "AMS1117-12": 1.2,
            "LD1117-12V": 12.0,
            "MCP1700-33": 3.3,
            "UNKNOWN-10": None,
            "REG-12": None,
            "FOO-15": None,
            "BAR-18": None,
            "MCP1700-24": None,
        }
        for name, expected in cases.items():
            got = ics.fixed_voltage(name, True)
            self.assertEqual(got, expected, "%s -> %r != %r" % (name, got, expected))

    def test_the_typed_type_then_the_description_then_the_symbol(self) -> None:
        for value, part, description, volts in (
            ("LM7812", "LM7805", "Positive 1A Linear Regulator, Fixed Output 5V, TO-220", 12.0),
            ("LM2940CT-12", "LM2940CT-5", "Fixed Output 5V", 12.0),
            ("LM2940CT", "LM2940CT", "Fixed Output 5V", 5.0),
            ("5 V supply", "XC1234-12", "Fixed Output 1.2V", 1.2),
            ("XC1234-12", "LM7805", "Fixed Output 5V", None),  # 12 V or 1.2 V: KiSpice asks
        ):
            comp = Component("U1", value, part=part, description=description)
            comp.pins = {"1": Pin("U1", "1", "VI", net="/VIN"), "2": Pin("U1", "2", "GND", net="GND"), "3": Pin("U1", "3", "VO", net="/VOUT")}
            model = ics.regulator(comp, {})
            self.assertEqual(model.p("Vout") if volts else model.issue != "", volts or True, value)


class GoalSeekJumpTest(unittest.TestCase):
    def _solve_fn(self, fn, target: float, low: float = 0.01, high: float = 2.0):
        design = _simple_design()
        b = bench.normalize({"vars": [{"name": "X", "value": 1.0}]})
        project = _fake_project(design, {"R1": _resistor_model("R1", 1000.0)}, b)

        def fake_batch(sim, proj, jobs, expressions, analysis=None, folder=None, cancel=None, progress=None):
            return [SimpleNamespace(values=[fn(j["X"])], problems=[""]) for j in jobs]

        with mock.patch.object(studies, "batch", side_effect=fake_batch):
            return studies.solve(None, project, "X", "V(/VIN)", target, low=low, high=high)  # type: ignore[arg-type]

    def test_step_function_reports_jump(self) -> None:
        res = self._solve_fn(lambda x: 0.0 if x < 0.7 else 5.0, 2.5)
        self.assertFalse(res["found"])
        self.assertIsNotNone(res["jump"])
        a, b = res["jump"]
        self.assertLess(a, b)
        self.assertLess(a, 0.7)
        self.assertGreaterEqual(b, 0.7)
        self.assertIn(res["value"], (a, b))

    def test_a_target_of_zero_is_found(self) -> None:
        res = self._solve_fn(lambda x: 5.0 * x - 3.0, 0.0)
        self.assertTrue(res["found"])
        self.assertIsNone(res["jump"])
        self.assertAlmostEqual(res["value"], 0.6, delta=1e-3)
        self.assertFalse(self._solve_fn(lambda x: -1.0 if x < 0.7 else 5.0, 0.0)["found"])

    def test_continuous_function_found_and_no_jump(self) -> None:
        res = self._solve_fn(lambda x: 5.0 * x, 2.5)
        self.assertTrue(res["found"])
        self.assertIsNone(res["jump"])
        self.assertAlmostEqual(res["value"], 0.5, delta=1e-3)

    def test_out_of_range_target_has_no_jump(self) -> None:
        res = self._solve_fn(lambda x: 5.0 * x, 20.0)
        self.assertFalse(res["found"])
        self.assertIsNone(res["jump"])
        self.assertAlmostEqual(res["value"], 2.0, delta=1e-9)


class ValuesParsingTest(unittest.TestCase):
    def test_ambiguous_thousands_comma(self) -> None:
        for kind, text, token in (
            ("C", "1,000pF", "1,000"),
            ("C", "4,700pF", "4,700"),
            ("R", "4,700", "4,700"),
            ("R", "10,000", "10,000"),
            ("R", "1,000 1%", "1,000"),
        ):
            got = values.parse_part_value(kind, text)
            self.assertEqual(got.status, "ambiguous", text)
            self.assertIsNone(got.value, text)
            self.assertEqual(got.note, "%s: a comma for thousands or a decimal comma?" % token, text)
        self.assertEqual(values.parse_part_value("R", "1,000 1%").tolerance, 0.01)

        # Decimal commas remain valid
        self.assertAlmostEqual(values.parse_part_value("R", "1,5k").value, 1500.0)
        self.assertAlmostEqual(values.parse_part_value("C", "4,7uF").value, 4.7e-6)
        self.assertAlmostEqual(values.parse_part_value("C", "0,100uF").value, 0.1e-6)

    def test_uppercase_units_infix_and_voltage_ratings(self) -> None:
        self.assertAlmostEqual(values.parse_part_value("C", "100NF").value, 100e-9)
        self.assertAlmostEqual(values.parse_part_value("C", "10UF").value, 10e-6)
        self.assertAlmostEqual(values.parse_part_value("C", "22PF").value, 22e-12)
        self.assertAlmostEqual(values.parse_part_value("C", "100N").value, 100e-9)
        self.assertAlmostEqual(values.parse_part_value("C", "C_0805_10U_16V").value, 10e-6)
        mf = values.parse_part_value("C", "10MF")
        self.assertEqual(mf.status, "ambiguous")
        self.assertIsNone(mf.value)

        self.assertAlmostEqual(values.parse_part_value("L", "10UH").value, 10e-6)
        self.assertAlmostEqual(values.parse_part_value("L", "10NH").value, 10e-9)
        self.assertAlmostEqual(values.parse_part_value("L", "10MH").value, 10e-3)

        for kind in ("C", "L"):
            self.assertAlmostEqual(values.parse_part_value(kind, "4U7").value, 4.7e-6, msg=kind)
            self.assertAlmostEqual(values.parse_part_value(kind, "2N2").value, 2.2e-9, msg=kind)
            self.assertAlmostEqual(values.parse_part_value(kind, "3P3").value, 3.3e-12, msg=kind)

        self.assertAlmostEqual(values.parse_part_value("C", "6V3").volts, 6.3)
        self.assertAlmostEqual(values.parse_part_value("C", "16V0").volts, 16.0)
        self.assertAlmostEqual(values.parse_part_value("C", "2V5").volts, 2.5)
        cap = values.parse_part_value("C", "22uF 6V3")
        self.assertAlmostEqual(cap.value, 22e-6)
        self.assertAlmostEqual(cap.volts, 6.3)

        for part in ("1N4148", "74HC00", "LM358", "2N7002"):
            for kind in ("R", "C", "L"):
                self.assertIsNone(values.parse_part_value(kind, part).value, "%s as %s" % (part, kind))


class StressAndChecksTest(unittest.TestCase):
    def test_dc_sweep_uses_peak_power_and_current_while_tran_uses_mean(self) -> None:
        design = _simple_design()
        r_model = _resistor_model("R1", 100.0, 0.25)
        led = Component("D1", "LED", part="LED")
        led.pins = {"1": Pin("D1", "1", "A", net="/VIN"), "2": Pin("D1", "2", "K", net="GND")}
        design.components["D1"] = led
        d_model = Model("D1", "led", "generic", two_pin=True, pins=("1", "2"))
        d_model.limits["amps"] = 0.02
        d_model.write = lambda w, mm: None
        models = {"R1": r_model, "D1": d_model}
        b = bench.normalize({})
        project = _fake_project(design, models, b)

        xs = [float(i) for i in range(21)]
        v_wave = Wave(xs, xs, "sweep")
        i_wave = Wave(xs, [x * 0.002 for x in xs], "sweep")

        dc_result = SimpleNamespace(
            kind="dc", design=design, models=models, values={}, deck=SimpleNamespace(supplies={}),
            _voltage=lambda ref: v_wave, _current=lambda ref: i_wave,
        )
        dc_rows = {r["ref"]: r for r in checks.stress(project, dc_result)}  # type: ignore[arg-type]
        self.assertAlmostEqual(dc_rows["R1"]["value"], 4.0, delta=1e-6)
        self.assertEqual(dc_rows["R1"]["level"], "bad")
        self.assertAlmostEqual(dc_rows["D1"]["value"], 0.04, delta=1e-6)

        tran_result = SimpleNamespace(
            kind="tran", design=design, models=models, values={}, deck=SimpleNamespace(supplies={}),
            _voltage=lambda ref: v_wave, _current=lambda ref: i_wave,
        )
        tran_rows = {r["ref"]: r for r in checks.stress(project, tran_result)}  # type: ignore[arg-type]
        self.assertLess(tran_rows["R1"]["value"], 1.5)
        self.assertAlmostEqual(tran_rows["D1"]["value"], 0.02, delta=1e-6)

    def test_bjt_volts_ce_and_mosfet_amps_alarms(self) -> None:
        design = Design("semi")
        q1 = Component("Q1", "2N2222", part="Q_NPN_CBE")
        q1.pins = {"1": Pin("Q1", "1", "C", net="/C"), "2": Pin("Q1", "2", "B", net="/B"), "3": Pin("Q1", "3", "E", net="GND")}
        m1 = Component("M1", "IRF540", part="Q_NMOS_GDS")
        m1.pins = {"1": Pin("M1", "1", "D", net="/D"), "2": Pin("M1", "2", "G", net="/G"), "3": Pin("M1", "3", "S", net="GND")}
        design.components = {"Q1": q1, "M1": m1}
        design.nets = {"/C": [q1.pins["1"]], "/B": [q1.pins["2"]], "GND": [q1.pins["3"], m1.pins["3"]], "/D": [m1.pins["1"]], "/G": [m1.pins["2"]]}
        design.set_ground("GND")

        qm = Model("Q1", "bjt", "generic", limits={"volts_ce": 30.0}, write=lambda w, mm: None)
        mm = Model("M1", "mosfet", "generic", limits={"amps": 2.0}, write=lambda w, mm: None)
        project = _fake_project(design, {"Q1": qm, "M1": mm}, bench.normalize({}))
        result = SimpleNamespace(
            kind="op", design=design, models={"Q1": qm, "M1": mm}, values={}, deck=SimpleNamespace(supplies={}),
            signal=lambda kind, pair: 45.0,
            _current=lambda pin_id: 3.5 if pin_id == "M1.1" else 0.0,
        )
        rows = checks.stress(project, result)  # type: ignore[arg-type]
        self.assertTrue(any(r["ref"] == "Q1" and r["what"] == "collector-emitter voltage" and r["level"] == "bad" for r in rows))
        self.assertTrue(any(r["ref"] == "M1" and r["what"] == "drain current" and r["level"] == "bad" for r in rows))

    def test_bench_rejects_bad_check_analysis_and_run_checks_keeps_other_rows(self) -> None:
        with self.assertRaises(bench.BenchError):
            bench.normalize({"checks": [{"expr": "V(/VIN)", "min": 0, "analysis": {"type": "trans"}}]})

        design = _simple_design()
        b = {
            "kispice": 1, "ground": "GND", "temperature": 27.0, "sources": [], "loads": [], "instruments": [],
            "parts": {}, "models": [], "vars": [], "analysis": {"type": "op"}, "probes": [],
            "checks": [
                {"name": "bad", "expr": "V(/VIN)", "min": 0, "analysis": {"type": "trans"}},
                {"name": "good", "expr": "V(/VIN)", "min": 0, "max": 10},
            ],
            "readings": {}, "options": {"preset": "normal", "fit_dnp": False},
        }
        project = _fake_project(design, {"R1": _resistor_model("R1", 1000.0)}, b)

        def fake_run(proj, analysis, exprs, changes=None, cancel=None):
            if analysis.get("type") == "trans":
                raise bench.BenchError("analysis: the type must be one of op, tran, ac, dc")
            return SimpleNamespace(
                ok=True, values={}, deck=SimpleNamespace(left_out=[]),
                value=lambda expr: 5.0,
                run=SimpleNamespace(close=lambda: None, error=""),
            )

        rows = checks.run_checks(SimpleNamespace(run=fake_run), project)  # type: ignore[arg-type]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["status"], "error")
        self.assertEqual(rows[1]["status"], "pass")

    def test_csv_decimation_keeps_peaks_endpoints_and_warns(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            csv_path = Path(folder) / "sig.csv"
            with open(str(csv_path), "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                for i in range(50000):
                    val = 3.0 if i == 12345 else (0.1 if i == 0 else (0.9 if i == 49999 else 0.3))
                    writer.writerow([i * 1e-6, val])
            design = _simple_design()
            b = bench.normalize({"sources": [{"id": "SIG1", "type": "generator", "shape": "csv", "file": "sig.csv", "plus": "/VIN"}]})
            builder = Builder(design, {"R1": _resistor_model("R1", 1000.0)}, b, folder=Path(folder))
            kept = builder._points(b["sources"][0])
            self.assertEqual(kept[0][1], 0.1)
            self.assertEqual(kept[-1][1], 0.9)
            self.assertEqual(max(v for _, v in kept), 3.0)
            self.assertTrue(all(b_[0] > a_[0] for a_, b_ in zip(kept, kept[1:])))
            self.assertLess(len(kept), 6000)
            expected = "SIG1 has 50000 points. KiSpice uses %d of them: the peaks stay, the shape between them can differ." % len(kept)
            self.assertIn(expected, builder.deck.warnings)

    def test_missing_net_warns_and_marks_passing_check_unverified(self) -> None:
        design = _simple_design()
        b = bench.normalize({"sources": [{"id": "SIG1", "type": "generator", "plus": "/X"}]})
        deck = Builder(design, {"R1": _resistor_model("R1", 1000.0)}, b).build({"type": "op"})
        self.assertEqual(deck.warnings, ["SIG1 is not in the circuit: no net '/X'"])

        project = _fake_project(design, {"R1": _resistor_model("R1", 1000.0)}, b)
        result = SimpleNamespace(
            ok=True, values={}, deck=deck, value=lambda expr: 5.0,
            run=SimpleNamespace(error=""),
        )
        row = checks.judge(project, result, {"expr": "V(/VIN)", "min": 0, "max": 10})  # type: ignore[arg-type]
        self.assertEqual(row["status"], "unverified")
        self.assertIn("SIG1", row["text"])
        self.assertIn("/X", row["text"])


if __name__ == "__main__":
    unittest.main()
