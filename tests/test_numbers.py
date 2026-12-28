"""Regression tests for numeric defects in deck, expr, ics, studies, values, checks and bench."""

from __future__ import annotations

import copy
import csv
import io
import json
import math
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import __main__ as cli_main, bench, values
from kispice.expr import ExprError, Wave, evaluate, parse
from kispice.kicad import cli as kicad_cli
from kispice.kicad.design import Component, Design, Pin
from kispice.ngspice.deck import Builder, Deck
from kispice.ngspice.engine import Run
from kispice.parts import discrete, ics
from kispice.parts.model import Model, Param, Writer, smooth_positive
from kispice.project import Project
from kispice.sim import checks, studies
from kispice.sim.analysis import Point, Result
from kispice.terminal import ERROR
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
        # High-pass trace rises through -3 dB and never falls above its peak
        hp = Wave(freqs, [1j * f / 1000.0 / (1.0 + 1j * f / 1000.0) for f in freqs], "frequency")
        with self.assertRaises(ExprError) as cm:
            _eval("bw(a)", {"a": hp})
        self.assertIn("high-pass", str(cm.exception))

    def test_rise_fall_first_complete_pair(self) -> None:
        # Sine starting at 0 (middle of -1..+1): crosses +0.8 (90 %) before it ever crosses -0.8 (10 %).
        n = 4000
        period = 1e-3
        xs = [i * 2.5 * period / n for i in range(n + 1)]
        up_wave = Wave(xs, [math.sin(2.0 * math.pi * t / period) for t in xs], "time")
        down_wave = Wave(xs, [-math.sin(2.0 * math.pi * t / period) for t in xs], "time")
        expected = math.asin(0.8) / math.pi * period
        self.assertAlmostEqual(_eval("rise(x)", {"x": up_wave}), expected, delta=0.01 * expected)
        self.assertAlmostEqual(_eval("fall(x)", {"x": down_wave}), expected, delta=0.01 * expected)

        # No complete 10 % -> 90 % pair at all keeps the existing error text.
        partial = Wave([0.0, 1e-3, 2e-3, 3e-3], [0.5, 1.0, 0.0, 0.5], "time")
        with self.assertRaises(ExprError) as cm:
            _eval("rise(x)", {"x": partial})
        self.assertEqual(str(cm.exception), "the trace has no 10 % point before the 90 % point")

    def test_step_metrics_reject_near_flat_and_keep_small_step(self) -> None:
        # drawsim P5 + stress P1: exact DC, 3.333 V roundoff (4.31e-14 V) and 5 V noisy rail (111.9 fV).
        xs = [i * 1e-3 for i in range(11)]
        exact = Wave(xs, [5.0] * len(xs), "time")
        noisy_3333 = Wave(xs, [3.333 + (2.155e-14 if i % 2 else -2.155e-14) for i in range(len(xs))], "time")
        noisy_5 = Wave(xs, [5.0 + (5.595e-14 if i % 2 else -5.595e-14) for i in range(len(xs))], "time")
        for label, wave in (("exact", exact), ("3.333V roundoff", noisy_3333), ("5V noisy rail", noisy_5)):
            for fn in ("rise(x)", "fall(x)", "overshoot(x)", "settle(x)"):
                with self.assertRaises(ExprError, msg="%s %s" % (label, fn)) as cm:
                    _eval(fn, {"x": wave})
                self.assertEqual(str(cm.exception), "the trace does not change")

        # Genuine small steps must still measure: 1 uV on 5 V and zero-referenced 1 uV step.
        step_on_5 = Wave([i * 1e-3 for i in range(11)], [5.0] * 3 + [5.0 + 1e-6 * (1.0 - math.exp(-i)) for i in range(8)], "time")
        self.assertGreater(_eval("rise(x)", {"x": step_on_5}), 0.0)
        self.assertGreater(_eval("settle(x)", {"x": step_on_5}), 0.0)
        self.assertGreaterEqual(_eval("overshoot(x)", {"x": step_on_5}), 0.0)
        fall_on_5 = Wave([i * 1e-3 for i in range(11)], [5.0 + 1e-6] * 3 + [5.0 + 1e-6 * math.exp(-i) for i in range(8)], "time")
        self.assertGreater(_eval("fall(x)", {"x": fall_on_5}), 0.0)
        zero_step = Wave([i * 1e-3 for i in range(11)], [0.0] * 3 + [1e-6 * (1.0 - math.exp(-i)) for i in range(8)], "time")
        self.assertGreater(_eval("rise(x)", {"x": zero_step}), 0.0)

    def test_complex_interpolation_uses_magnitude_and_phase(self) -> None:
        # randac P1: two AC points of magnitude 21 separated by 150 degrees must stay at 21 V between them.
        import cmath
        w = Wave(
            [100.0, 1000.0],
            [cmath.rect(21.0, math.radians(-75.0)), cmath.rect(21.0, math.radians(75.0))],
            "frequency",
        )
        mid = _eval("at(a, 316.22776601683796)", {"a": w})  # sqrt(100 * 1000)
        self.assertAlmostEqual(abs(mid), 21.0, places=9)
        self.assertAlmostEqual(abs(mid), _eval("at(abs(a), 316.22776601683796)", {"a": w}), places=9)
        self.assertAlmostEqual(cmath.phase(mid), 0.0, places=6)

        # Wrap across +/-180 degrees uses the shorter arc.
        wrap = Wave([100.0, 1000.0], [cmath.rect(10.0, math.radians(170.0)), cmath.rect(10.0, math.radians(-170.0))], "frequency")
        wmid = _eval("at(a, 316.22776601683796)", {"a": wrap})
        self.assertAlmostEqual(abs(wmid), 10.0, places=9)
        self.assertAlmostEqual(abs(math.degrees(cmath.phase(wmid))), 180.0, places=6)

    def test_bw_notes_when_few_points_in_band(self) -> None:
        # randac P3: coarse sweep with fewer than 5 points in the -3 dB band produces a note; fine sweep does not.
        from kispice.expr import collect_notes
        coarse_f = [100.0, 1000.0, 10000.0]
        coarse_g = Wave(coarse_f, [1.0 / (1.0 + 1j * f / 1000.0) for f in coarse_f], "frequency")
        with collect_notes() as notes:
            bw = _eval("bw(a)", {"a": coarse_g})
        self.assertGreater(bw, 0.0)
        self.assertEqual(len(notes), 1)
        self.assertIn("point", notes[0])
        self.assertIn("band", notes[0])

        fine_f = [10.0 * (10.0 ** (i / 50.0)) for i in range(251)]
        fine_g = Wave(fine_f, [1.0 / (1.0 + 1j * f / 1000.0) for f in fine_f], "frequency")
        with collect_notes() as fine_notes:
            _eval("bw(a)", {"a": fine_g})
        self.assertEqual(fine_notes, [])

    def test_freq_period_duty_accept_optional_window(self) -> None:
        # buckloss P7: startup at 100 Hz (0..50 ms, 30% duty), steady at 500 Hz (50..100 ms, 60% duty).
        xs = [i * 1e-5 for i in range(10001)]
        ys = []
        for t in xs:
            if t < 50e-3:
                ys.append(1.0 if (t % 10e-3) < 3e-3 else 0.0)
            else:
                ys.append(1.0 if ((t - 50e-3) % 2e-3) < 1.2e-3 else 0.0)
        wave = Wave(xs, ys, "time")
        self.assertAlmostEqual(_eval("freq(x, 0, 50m)", {"x": wave}), 100.0, delta=2.0)
        self.assertAlmostEqual(_eval("period(x, 0, 50m)", {"x": wave}), 10e-3, delta=0.2e-3)
        self.assertAlmostEqual(_eval("duty(x, 0, 50m)", {"x": wave}), 0.3, delta=0.03)
        self.assertAlmostEqual(_eval("freq(x, 60m, 90m)", {"x": wave}), 500.0, delta=10.0)
        self.assertAlmostEqual(_eval("period(x, 60m, 90m)", {"x": wave}), 2e-3, delta=0.05e-3)
        self.assertAlmostEqual(_eval("duty(x, 60m, 90m)", {"x": wave}), 0.6, delta=0.03)
        # Single-argument compatibility still works.
        self.assertGreater(_eval("freq(x)", {"x": wave}), 0.0)
        # Window with too few crossings refuses cleanly.
        for fn in ("freq(x, 60m, 63m)", "period(x, 60m, 63m)", "duty(x, 60m, 63m)"):
            with self.assertRaises(ExprError, msg=fn) as cm:
                _eval(fn, {"x": wave})
            self.assertIn("less than two full periods", str(cm.exception))

    def test_period_freq_damped_step_and_duty(self) -> None:
        # Step from 0 to 1 V with ringing peaking near 1.73 V and settling toward 1 V.
        f0 = 1000.0
        w0 = 2.0 * math.pi * f0
        zeta = 0.1
        wd = w0 * math.sqrt(1.0 - zeta * zeta)
        fd = wd / (2.0 * math.pi)
        xs = [i * 10e-3 / 10000 for i in range(10001)]
        ys = [1.0 - math.exp(-zeta * w0 * t) * (math.cos(wd * t) + (zeta / math.sqrt(1.0 - zeta * zeta)) * math.sin(wd * t)) for t in xs]
        self.assertAlmostEqual(max(ys), 1.73, delta=0.02)
        damped = Wave(xs, ys, "time")
        self.assertAlmostEqual(_eval("freq(x)", {"x": damped}), fd, delta=0.005 * fd)
        self.assertAlmostEqual(_eval("period(x)", {"x": damped}), 1.0 / fd, delta=0.005 / fd)

        # _duty() keeps the (min + max) / 2 middle.
        levels = [0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 0.7]
        w_duty = Wave([i * 1e-3 for i in range(len(levels))], levels, "time")
        self.assertAlmostEqual(_eval("duty(x)", {"x": w_duty}), 0.5, delta=0.01)

        # Sine and square ending at arbitrary phases keep the same period within 0.1 %.
        for phase in (0.0, 0.7, 1.9, 3.3, 4.8):
            st = [i * (5.0 + phase / (2.0 * math.pi)) * 1e-3 / 5000 for i in range(5001)]
            sw = Wave(st, [math.sin(2.0 * math.pi * 1000.0 * t + phase) for t in st], "time")
            self.assertAlmostEqual(_eval("period(x)", {"x": sw}), 1e-3, delta=1e-6)
            qw = Wave(st, [1.0 if math.sin(2.0 * math.pi * 1000.0 * t + phase) >= 0 else 0.0 for t in st], "time")
            self.assertAlmostEqual(_eval("period(x)", {"x": qw}), 1e-3, delta=1e-6)

        # A square wave with ringing edges, and with its end on the high level: the ringing is no period.
        def step(t: float, f: float, z: float) -> float:
            w, r = 2.0 * math.pi * f, math.sqrt(1.0 - z * z)
            return 1.0 - math.exp(-z * w * t) * (math.cos(w * r * t) + z / r * math.sin(w * r * t)) if t > 0 else 0.0

        for f, z in ((12e3, 0.22), (5e3, 0.25), (20e3, 0.3)):
            st = [i * 5.45e-3 / 20000 for i in range(20001)]
            ring = [sum((-1) ** k * step(t - k * 0.5e-3, f, z) for k in range(11)) for t in st]
            self.assertAlmostEqual(_eval("period(x)", {"x": Wave(st, ring, "time")}), 1e-3, delta=1e-5)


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

    def test_unreachable_low_target_is_not_found(self) -> None:
        # Mimics rclp bw(V(/OUT)) ranging from 21.3 Hz to 21.3 kHz over C1 = 10 nF..10 uF.
        fn = lambda c: 1.0 / (2.0 * math.pi * 747.0 * c)
        for target in (2.0, 5.0):
            with self.subTest(target=target):
                res = self._solve_fn(fn, target, low=10e-9, high=10e-6)
                self.assertFalse(res["found"])
                self.assertIsNone(res["jump"])
        res50 = self._solve_fn(fn, 50.0, low=10e-9, high=10e-6)
        self.assertTrue(res50["found"])
        self.assertLess(abs(res50["result"] - 50.0) / 50.0, 0.01)

    def test_sensitivity_worst_case_includes_nominal_and_flags_interior_peak(self) -> None:
        design = _simple_design()
        b = bench.normalize({"vars": [{"name": "X", "value": 1.0}]})
        m1 = _resistor_model("R1", 1000.0)
        m2 = _resistor_model("R2", 1000.0)
        b["parts"] = {"R1": {"tolerance": "10%"}, "R2": {"tolerance": "10%"}}
        project = _fake_project(design, {"R1": m1, "R2": m2}, b)

        # Bandpass peak at nominal: nominal=1.0, both corners < 1.0.
        def peak_batch(sim, proj, jobs, expressions, analysis=None, folder=None, cancel=None, progress=None):
            def val(job):
                x = job.get("R1.R", 1000.0) / 1000.0
                y = job.get("R2.R", 1000.0) / 1000.0
                return 1.0 / (1.0 + 10.0 * ((x * y - 1.0) ** 2))
            return [SimpleNamespace(values=[val(j)], problems=[""]) for j in jobs]

        with mock.patch.object(studies, "batch", side_effect=peak_batch), mock.patch.object(
            studies, "influences_of", return_value=["R1", "R2"]
        ):
            res = studies.sensitivity(None, project, "V(/OUT)")  # type: ignore[arg-type]
        self.assertFalse(res["worst_ok"])
        self.assertEqual(res["worst"][1], 1.0)
        self.assertLess(res["worst"][0], 1.0)

        # Monotonic divider: nominal is inside [low_end, high_end].
        def mono_batch(sim, proj, jobs, expressions, analysis=None, folder=None, cancel=None, progress=None):
            def val(job):
                r1 = job.get("R1.R", 1000.0)
                r2 = job.get("R2.R", 1000.0)
                return r2 / (r1 + r2)
            return [SimpleNamespace(values=[val(j)], problems=[""]) for j in jobs]

        with mock.patch.object(studies, "batch", side_effect=mono_batch), mock.patch.object(
            studies, "influences_of", return_value=["R1", "R2"]
        ):
            res = studies.sensitivity(None, project, "V(/OUT)")  # type: ignore[arg-type]
        self.assertTrue(res["worst_ok"])
        self.assertLessEqual(res["worst"][0], res["nominal"])
        self.assertGreaterEqual(res["worst"][1], res["nominal"])

    def test_goal_seek_reports_other_crossing(self) -> None:
        # Parabola crossing 0.707 twice in [0.1, 3.0]: near 0.667 and near 2.0.
        fn = lambda x: 1.0 - 0.293 * ((x - 1.3335) / 0.6665) ** 2
        res = self._solve_fn(fn, 0.707, low=0.1, high=3.0)
        self.assertTrue(res["found"])
        self.assertEqual(len(res["others"]), 1)
        crossings = sorted([res["value"], res["others"][0]])
        self.assertAlmostEqual(crossings[0], 0.667, delta=0.08)
        self.assertAlmostEqual(crossings[1], 2.0, delta=0.08)

        # Monotonic crossing has no other crossings.
        mono = self._solve_fn(lambda x: 5.0 * x, 2.5)
        self.assertEqual(mono["others"], [])

    def test_reversed_e_series_sweep_matches_reversed_forward(self) -> None:
        fwd = studies.points(1e3, 10e3, 0, series="E12")
        rev = studies.points(10e3, 1e3, 0, series="E12")
        self.assertEqual(rev, list(reversed(fwd)))
        with self.assertRaises(Exception):
            studies.points(1e3, 1e3, 0, series="E12")
        with self.assertRaises(Exception):
            studies.points(0.0, 1e3, 0, series="E12")

    def test_e_series_picks_closest_result(self) -> None:
        # 10 V divider with fixed 10k lower leg: target 9.162 V gives R ~= 109.1k.
        # E12 100k -> 9.091 V (err 71 mV), E12 120k -> 9.231 V (err 69 mV).
        design = _simple_design()
        b = bench.normalize({"parts": {"R1": {"params": {"R": 100000.0}}}})
        project = _fake_project(design, {"R1": _resistor_model("R1", 100000.0)}, b)

        def fake_batch(sim, proj, jobs, expressions, analysis=None, folder=None, cancel=None, progress=None):
            return [SimpleNamespace(values=[10.0 * j["R1.R"] / (j["R1.R"] + 10e3)], problems=[""]) for j in jobs]

        with mock.patch.object(studies, "batch", side_effect=fake_batch):
            res = studies.solve(None, project, "R1.R", "V(/OUT)", 9.162, low=1e4, high=1e6)  # type: ignore[arg-type]
        self.assertTrue(res["found"])
        by_series = {row["series"]: row["value"] for row in res["standard"]}
        self.assertEqual(by_series["E12"], 120000.0)
        self.assertEqual(by_series["E24"], 110000.0)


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

        neg = values.parse_part_value("R", "-10k")
        self.assertAlmostEqual(neg.value, 10000.0)
        self.assertIn("minus sign", neg.note.lower())
        neg_m = values.parse_part_value("R", "-10m")
        self.assertAlmostEqual(neg_m.value, 0.01)
        self.assertIn("milliohm", neg_m.note)
        self.assertIn("minus sign", neg_m.note.lower())
        self.assertEqual(values.parse_part_value("R", "10k").note, "")
        self.assertEqual(values.parse_part_value("R", "10k -1%").note, "")
        self.assertEqual(values.parse_part_value("R", "R-10k").note, "")

    def test_spaced_digit_groups(self) -> None:
        # (a) whole value with groups of 3 digits, including non-breaking and thin spaces
        for kind, text, expected in (
            ("R", "1 000", 1000.0),
            ("R", "10 000 000", 10e6),
            ("C", "1 000p", 1e-9),
            ("C", "4 700 pF", 4.7e-9),
            ("R", "1 000 ohm", 1000.0),
            ("R", "402 000", 402e3),
            ("R", "1\u00a0000", 1000.0),
            ("C", "4\u202f700\u00a0pF", 4.7e-9),
        ):
            got = values.parse_part_value(kind, text)
            self.assertEqual(got.status, "exact", text)
            self.assertAlmostEqual(got.value, expected, delta=expected * 1e-9, msg=text)

        # (b) inside longer text
        r1 = values.parse_part_value("R", "1 000 5%")
        self.assertEqual((r1.value, r1.tolerance, r1.status), (1000.0, 0.05, "extracted"))
        r2 = values.parse_part_value("R", "10 000 1/4W")
        self.assertEqual((r2.value, r2.watts, r2.status), (10000.0, 0.25, "extracted"))
        c_no_unit = values.parse_part_value("C", "1 000")
        self.assertEqual((c_no_unit.status, c_no_unit.value), ("ambiguous", None))

        # (c) texts that must never change
        for kind, text, expected in (
            ("R", "10k 0603", 10000.0),
            ("R", "100 0603", 100.0),
            ("C", "100n 50V", 100e-9),
            ("C", "0805 100n", 100e-9),
            ("C", "2x 100n", 100e-9),
            ("C", "603 100n", 100e-9),
            ("R", "10k 1%", 10000.0),
            ("R", "10 100 ppm", 10.0),
            ("R", "10 100ppm/K", 10.0),
        ):
            got = values.parse_part_value(kind, text)
            self.assertEqual(got.status, "extracted", text)
            self.assertAlmostEqual(got.value, expected, delta=expected * 1e-9, msg=text)

    def test_lowercase_g_resistor_prefix(self) -> None:
        self.assertAlmostEqual(values.parse_part_value("R", "1g").value, 1e9)
        self.assertEqual(values.parse_part_value("R", "1g").status, "exact")
        self.assertAlmostEqual(values.parse_part_value("R", "1G").value, 1e9)
        self.assertAlmostEqual(values.parse_part_value("R", "2.2g").value, 2.2e9)
        self.assertAlmostEqual(values.parse_part_value("R", "1g ohm").value, 1e9)
        g_tol = values.parse_part_value("R", "1g 5%")
        self.assertAlmostEqual(g_tol.value, 1e9)
        self.assertEqual(g_tol.tolerance, 0.05)
        # Only directly attached to the number (not after a space) and only for R
        spaced = values.parse_part_value("R", "1 g")
        self.assertAlmostEqual(spaced.value, 1.0)
        self.assertEqual(spaced.status, "extracted")
        self.assertIsNone(values.parse_part_value("R", "1gHz").value)
        self.assertIsNone(values.parse_part_value("C", "1g").value)
        self.assertIsNone(values.parse_part_value("L", "1g").value)

    def test_fullwidth_values_and_unsupported_separators(self) -> None:
        # taiwan P4 & N1: full-width ASCII folds 1-to-1; invalid units and bad separators never match fragments.
        self.assertAlmostEqual(values.parse_number("１０ｋ"), 10000.0)
        self.assertAlmostEqual(values.parse_number("１０ｋΩ"), 10000.0)
        self.assertAlmostEqual(values.parse_number("４．７ｋ"), 4700.0)
        self.assertAlmostEqual(values.parse_number("４．７µF"), 4.7e-6)
        self.assertAlmostEqual(values.parse_part_value("R", "４．７ｋ").value, 4700.0)
        self.assertAlmostEqual(values.parse_part_value("C", "４．７µF").value, 4.7e-6)
        self.assertAlmostEqual(values.parse_part_value("R", "１０ｋΩ").value, 10000.0)
        with self.assertRaises(ValueError):
            values.parse_number("10ｋＯ")
        self.assertIsNone(values.parse_part_value("R", "10ｋＯ").value)
        for bad in ("4·7k", "4。7k", "4․7k", "4٫7k", "0402 4·7k"):
            with self.subTest(bad=bad):
                pv = values.parse_part_value("R", bad)
                self.assertIsNone(pv.value)
                self.assertEqual(pv.status, "ambiguous")
        self.assertIsNone(values.parse_part_value("C", "4·7µF").value)

    def test_restyle_keeps_ratings_and_omega(self) -> None:
        # values P9: restyle preserves ratings, tolerances, omega and length-changing chars before the token.
        self.assertEqual(values.restyle("R", "10kΩ 0.1W 1%", 22000.0), "22kΩ 0.1W 1%")
        self.assertEqual(values.restyle("R", "10k\u2126 1%", 22000.0), "22k\u2126 1%")
        self.assertEqual(values.restyle("R", "±1% 10kΩ", 22000.0), "±1% 22kΩ")
        self.assertEqual(values.restyle("R", "10k±1% 0.25W", 4700.0), "4.7k±1% 0.25W")
        self.assertEqual(values.restyle("C", "10µF 50V", 22e-6), "22µF 50V")
        self.assertEqual(values.restyle("R", "4k7 0.25W", 2200.0), "2k2 0.25W")
        self.assertEqual(values.restyle("R", "10Ω 1%", 22000.0), "22kΩ 1%")
        self.assertEqual(values.restyle("R", "100 Ω 0.25W", 22000.0), "22k Ω 0.25W")

    def test_set_rejects_ratings_and_tolerances(self) -> None:
        # values P3, P4, N1: --set must not evaluate ratings or ± tolerances as arithmetic.
        from kispice import terminal
        design = _simple_design()
        design.components["C1"] = Component("C1", "0.1uF", part="C")
        b = bench.normalize({})
        project = _fake_project(design, {"R1": _resistor_model("R1", 10000.0), "C1": Model("C1", "C", "ideal", "C", params={"C": Param(1e-7, "F")})}, b)
        project.set_bench = lambda new_bench, save=False: setattr(project, "bench", new_bench)
        with mock.patch.object(terminal, "Project", return_value=project):
            for bad in ("C1=0.1uF/50V", "R1=4k7/0.25W", "R1=10k±1%", "R1=10k+/-1%", "R1=10k+1%", "R1=10k/1/4W", "C1=０．１ｕＦ／５０Ｖ", "R1=10ｋＯ"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        terminal.open_project(SimpleNamespace(project="p", set=[bad]))
            # Plain math expressions and full-width valid values still work.
            for good in ("R1=10k/2", "R1=１０ｋ", "R1=１０ｋΩ", "R1=４．７ｋ"):
                with self.subTest(good=good):
                    terminal.open_project(SimpleNamespace(project="p", set=[good]))

    def test_resistor_uppercase_e_is_ambiguous_with_note(self) -> None:
        for text, dec_text, exp_text in (("1E3", "1.3", "1 k"), ("4E7", "4.7", "40 M")):
            got = values.parse_part_value("R", text)
            self.assertEqual(got.status, "ambiguous", text)
            self.assertIsNone(got.value, text)
            self.assertIn(dec_text, got.note, text)
            self.assertIn(exp_text, got.note, text)
            self.assertIn("KiCad", got.note, text)
        # Clear scientific notation and explicit ohm unit are unchanged without a note
        for text, expected in (("1e3", 1000.0), ("1E+3", 1000.0), ("1E-3", 0.001), ("100E", 100.0), ("4R7", 4.7), ("4E0", 4.0)):
            got = values.parse_part_value("R", text)
            self.assertEqual(got.status, "exact", text)
            self.assertAlmostEqual(got.value, expected, msg=text)
            self.assertEqual(got.note, "", text)

    def test_capacitor_code_with_k_is_ambiguous_with_note(self) -> None:
        for text in ("104K", "103K", "472k"):
            got = values.parse_part_value("C", text)
            self.assertEqual(got.status, "ambiguous", text)
            self.assertIsNone(got.value, text)
            self.assertIn("kilofarads", got.note, text)
        # Explicit unit F stays valid
        cap = values.parse_part_value("C", "10kF")
        self.assertEqual(cap.status, "exact")
        self.assertAlmostEqual(cap.value, 10000.0)
        # Resistors still accept k/K
        self.assertAlmostEqual(values.parse_part_value("R", "10K").value, 10000.0)

    def test_scientific_negative_exponent_accepted_for_c_and_l(self) -> None:
        for kind, text, expected in (("C", "1e-7", 1e-7), ("L", "4.7e-6", 4.7e-6), ("C", "2.2E-12", 2.2e-12)):
            got = values.parse_part_value(kind, text)
            self.assertEqual(got.status, "exact", text)
            self.assertAlmostEqual(got.value, expected, msg=text)
            self.assertEqual(got.note, "", text)
        # Bare numbers without exponent or prefix stay ambiguous
        bare = values.parse_part_value("C", "104")
        self.assertEqual(bare.status, "ambiguous")
        self.assertIsNone(bare.value)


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

    def test_zener_power_stress_op_dc_tran(self) -> None:
        design = Design("zener")
        d1 = Component("D1", "BZX84C5V1", lib="Device", part="D_Zener")
        d1.pins = {"1": Pin("D1", "1", "K", net="/V"), "2": Pin("D1", "2", "A", net="GND")}
        design.components = {"D1": d1}
        design.nets = {"/V": [d1.pins["1"]], "GND": [d1.pins["2"]]}
        design.set_ground("GND")

        zm = Model("D1", "zener", "generic", two_pin=True, pins=("2", "1"), limits={"watts": 0.25}, write=lambda w, mm: None)
        project = _fake_project(design, {"D1": zm}, bench.normalize({}))
        # Reverse overload in OP: 5.1 V * 0.1 A = 0.51 W > 0.25 W
        op_bad = SimpleNamespace(kind="op", design=design, models={"D1": zm}, values={}, deck=SimpleNamespace(supplies={}),
                                 _voltage=lambda ref: -5.1, _current=lambda ref: -0.1)
        rows = checks.stress(project, op_bad)  # type: ignore[arg-type]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["ref"], rows[0]["what"], rows[0]["level"]), ("D1", "power", "bad"))
        self.assertIn("D1 power: 510 mW, limit 250 mW", rows[0]["text"])

        # Below limit: 5.1 V * 0.02 A = 0.102 W < 0.25 W
        op_ok = SimpleNamespace(kind="op", design=design, models={"D1": zm}, values={}, deck=SimpleNamespace(supplies={}),
                                _voltage=lambda ref: -5.1, _current=lambda ref: -0.02)
        self.assertEqual(checks.stress(project, op_ok), [])  # type: ignore[arg-type]

        # Package estimate label
        zm_est = Model("D1", "zener", "generic", two_pin=True, pins=("2", "1"), limits={"watts": 0.2, "watts_estimate": 1.0}, write=lambda w, mm: None)
        est_res = SimpleNamespace(kind="op", design=design, models={"D1": zm_est}, values={}, deck=SimpleNamespace(supplies={}),
                                  _voltage=lambda ref: -5.1, _current=lambda ref: -0.1)
        est_rows = checks.stress(_fake_project(design, {"D1": zm_est}, bench.normalize({})), est_res)  # type: ignore[arg-type]
        self.assertIn("(package estimate)", est_rows[0]["text"])

        # DC sweep uses max, transient uses time-average
        v_wave = Wave([0.0, 1.0, 2.0], [-5.0, -5.0, -5.0], "sweep")
        i_wave = Wave([0.0, 1.0, 2.0], [0.0, -0.02, -0.1], "sweep")
        dc_res = SimpleNamespace(kind="dc", design=design, models={"D1": zm}, values={}, deck=SimpleNamespace(supplies={}),
                                 _voltage=lambda ref: v_wave, _current=lambda ref: i_wave)
        self.assertAlmostEqual(checks.stress(project, dc_res)[0]["value"], 0.5, delta=1e-6)  # type: ignore[arg-type]
        tran_res = SimpleNamespace(kind="tran", design=design, models={"D1": zm}, values={}, deck=SimpleNamespace(supplies={}),
                                   _voltage=lambda ref: v_wave, _current=lambda ref: i_wave)
        self.assertEqual(checks.stress(project, tran_res), [])  # type: ignore[arg-type]  # mean = 0.175 W < 0.8 * 0.25 W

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

    def test_check_rejects_inverted_bounds_after_evaluating_them(self) -> None:
        project = _fake_project(_simple_design(), {"R1": _resistor_model("R1", 1000.0)}, bench.normalize({}))
        result = SimpleNamespace(ok=True, values={"CAP": 5.0}, deck=SimpleNamespace(left_out=[]), value=lambda expr: 5.0)
        for low, high in ((6, 5), ("{CAP + 1}", "{CAP}")):
            with self.subTest(low=low, high=high):
                row = checks.judge(project, result, {"expr": "V(/VIN)", "min": low, "max": high})
                self.assertEqual((row["status"], row["text"], row["value"]), ("error", "the minimum is above the maximum", None))
        for low, high in ((5, 5), (5, None), (None, 5)):
            with self.subTest(low=low, high=high):
                row = checks.judge(project, result, {"expr": "V(/VIN)", "min": low, "max": high})
                self.assertEqual((row["status"], row["value"]), ("pass", 5.0))


class ResistorFloorAndCliTest(unittest.TestCase):
    def _written_r(self, ohms: float) -> str:
        comp = Component("R1", str(ohms), part="R")
        comp.pins = {"1": Pin("R1", "1", "1", net="/A"), "2": Pin("R1", "2", "2", net="GND")}
        m = discrete.passive(comp, "R", {"value": str(ohms)})
        lines = []
        w = Writer("R1", "r1", lambda pin: {"1": "a", "2": "0"}[pin], lines, lambda block: "")
        discrete._write_r(w, m)
        return lines[0].split()[-1]

    def test_write_r_shunt_floor_and_ngspice_drop(self) -> None:
        self.assertEqual(float(self._written_r(0.0)), 1e-3)
        self.assertAlmostEqual(float(self._written_r(0.5e-3)), 0.5e-3, places=12)
        self.assertAlmostEqual(float(self._written_r(0.2e-3)), 0.2e-3, places=12)
        self.assertAlmostEqual(float(self._written_r(1e-7)), 1e-6, places=12)
        if not ngrun.available():
            self.skipTest("ngspice is not installed")
        r_text = self._written_r(0.5e-3)
        deck = "\n".join(["* shunt", "I1 0 a 10", "R1 a 0 %s" % r_text, ".op", ".end", ""])
        vec, log, ok = ngrun.run(deck)
        self.assertTrue(ok, log)
        key = "v(a)" if "v(a)" in vec else "a"
        self.assertAlmostEqual(vec[key][-1], 5e-3, delta=1e-5)

    def _op_point(self, volts, attempt="", log=()):
        design = _simple_design()
        design.components["R1"].value = "1"
        models = {"R1": _resistor_model("R1", 1.0)}
        b = bench.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "/VIN", "volts": volts, "limit": 40.0}]})
        project = _fake_project(design, models, b)
        project.notes, project.other_numbers, project.imported = [], lambda: [], None
        deck = Builder(design, models, b).build({"type": "op"})
        # A 1 ohm load draws the same number of amps as volts.
        vectors = {deck.nodes["/VIN"]: volts, deck.supplies["PSU1"][0]: volts}
        for pin, (name, sign) in deck.currents.items():
            vectors[name] = volts * sign * (1 if pin == "R1.1" else -1)
        run = Run(Path("."), {"ok": True, "log": log})
        plot = mock.MagicMock()
        plot.__contains__.side_effect = vectors.__contains__
        plot.read.side_effect = lambda name: [vectors[name]]
        run.plots = [plot]
        result = Result(design, models, deck, run, {})
        result.attempt = attempt
        return project, Point(result, result)

    def _op_output(self, project, point, *options):
        args = cli_main.parser().parse_args(["op", "proj", *options])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli_main, "open_project", return_value=project), \
             mock.patch.object(cli_main, "Simulator"), \
             mock.patch.object(cli_main, "operating_point", return_value=point) as op, \
             mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = cli_main.op(args)
        op.assert_called_once()
        return rc, out.getvalue(), err.getvalue()

    def test_op_reports_stress_and_solver_diagnostics(self) -> None:
        message = "Warning: test warning from accepted run"
        project, point = self._op_point(40.0, "more iterations", [
            "stdout No. of Data Rows : 1", "stderr Warning: rshunt ignored", "stderr " + message, "stdout " + message,
            "stderr Warning: singular matrix, gmin stepping failed",
        ])
        project.notes.append("Check the schematic note")
        resistor = "R1 power: 1.6 kW, limit 250 mW"
        supply = "PSU1 is in current limit at the DC operating point: 40 A. A net is overloaded or shorted"
        rc, out, err = self._op_output(project, point)
        self.assertEqual(rc, 0)
        self.assertCountEqual(err.splitlines(), [
            "warning: Check the schematic note", "warning: " + resistor, "warning: " + supply,
            "warning: ngspice stopped with the normal settings. It ran with more iterations.",
            "warning: ngspice: test warning from accepted run",
        ])
        rows = [line.split() for line in out.splitlines()]
        self.assertIn(["/VIN", "40", "V"], rows)
        self.assertIn(["PSU1", "40", "V", "40", "A", "1.6", "kW"], rows)
        self.assertIn(["R1", "1", "1.6", "kW"], rows)

        rc, out, err = self._op_output(project, point, "--json")
        self.assertEqual((rc, err), (0, ""))
        data = json.loads(out)
        self.assertEqual(data["warnings"], [{"level": "warning", "code": "schematic", "text": "Check the schematic note", "refs": [], "nets": []}])
        self.assertCountEqual(data["stress"], [
            {"ref": "R1", "what": "power", "value": 1600.0, "limit": 0.25, "unit": "W", "level": "bad", "text": resistor},
            {"ref": "PSU1", "what": "current limit", "value": 40.0, "limit": 40.0, "unit": "A", "level": "bad", "text": supply},
        ])
        self.assertEqual(data["attempt"], "more iterations")
        self.assertEqual(data["log"], [message, "Warning: singular matrix, gmin stepping failed"])
        self.assertEqual(data["voltages"]["/VIN"], 40.0)
        self.assertEqual(data["supplies"]["PSU1"], {"volts": 40.0, "amps": 40.0, "watts": 1600.0})
        self.assertEqual(data["powers"]["R1"], 1600.0)

    def test_op_reports_advisory_stress_without_retry(self) -> None:
        project, point = self._op_point(0.44, log=["stderr test solver warning"])
        rc, _, err = self._op_output(project, point)
        self.assertEqual(rc, 0)
        self.assertCountEqual(err.splitlines(), [
            "warning: R1 power: 194 mW, limit 250 mW", "warning: ngspice: test solver warning",
        ])

    def test_op_without_diagnostics_is_quiet(self) -> None:
        project, point = self._op_point(0.1)
        rc, out, err = self._op_output(project, point)
        self.assertEqual((rc, err), (0, ""))
        self.assertIn(["/VIN", "100", "mV"], [line.split() for line in out.splitlines()])
        rc, out, err = self._op_output(project, point, "--json")
        self.assertEqual((rc, err), (0, ""))
        data = json.loads(out)
        self.assertEqual((data["warnings"], data["stress"], data["attempt"], data["log"]), ([], [], "", []))

    def test_op_error_exit_code_and_small_voltage_format(self) -> None:
        answer = {
            "voltages": {"/ZERO": 1.738e-18, "/NEG": -0.0, "/TINY": 5e-13, "/POS": 1e-12},
            "supplies": {"PSU1": {"volts": 1e-15, "amps": 0.0, "watts": 0.0}},
            "powers": {},
        }
        warnings = [{"level": "error", "text": "No power source"}]
        proj = SimpleNamespace(design=SimpleNamespace(components={}), bench=bench.normalize({}))
        result = SimpleNamespace(kind="op", design=proj.design, models={}, values={}, deck=Deck(), attempt="", run=Run(Path("."), {"ok": True}))
        point = SimpleNamespace(floating=set(), lost=set(), result=result, answer=lambda: answer)
        args_text = cli_main.parser().parse_args(["op", "proj"])
        args_json = cli_main.parser().parse_args(["op", "proj", "--json"])
        with mock.patch.object(cli_main, "open_project", return_value=proj), \
             mock.patch.object(cli_main, "Simulator", return_value=SimpleNamespace(close=lambda: None)), \
             mock.patch.object(cli_main, "operating_point", return_value=point), \
             mock.patch.object(cli_main, "preflight", return_value=warnings):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                rc = cli_main.op(args_text)
            self.assertEqual(rc, ERROR)
            self.assertIn("error: No power source", err.getvalue())
            self.assertIn("/ZERO  0 V", out.getvalue())
            self.assertIn("/NEG   0 V", out.getvalue())
            self.assertIn("/TINY  0 V", out.getvalue())
            self.assertIn("/POS   1 pV", out.getvalue())
            self.assertIn("PSU1    0 V", out.getvalue())

            out_j, err_j = io.StringIO(), io.StringIO()
            with mock.patch("sys.stdout", out_j), mock.patch("sys.stderr", err_j):
                rc_j = cli_main.op(args_json)
            self.assertEqual(rc_j, ERROR)
            data = json.loads(out_j.getvalue())
            self.assertEqual(data["voltages"]["/ZERO"], 1.738e-18)
            self.assertEqual(data["warnings"], warnings)

    def test_exports_make_concurrent_and_permission_retry(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "board.kicad_sch"
            root.write_text("(kicad_sch)", encoding="utf-8")

            class FakeKiCad:
                cli = ["fake-kicad-cli"]
                version = "9.0.0"

                def run(self, *args, cache=None, cwd=None):
                    out = Path(args[args.index("-o") + 1])
                    out.write_text("<export/>", encoding="utf-8")

            with mock.patch.object(kicad_cli, "cache_dir", return_value=Path(folder) / "cache"):
                for round_idx in range(30):
                    errors = []
                    exp = kicad_cli.Exports(root, [root], kicad=FakeKiCad(), settings="r%d" % round_idx)
                    barrier = threading.Barrier(2)

                    def worker() -> None:
                        try:
                            barrier.wait()
                            path = exp.netlist()
                            self.assertEqual(path.read_text(encoding="utf-8"), "<export/>")
                        except Exception as exc:
                            errors.append(exc)

                    t1 = threading.Thread(target=worker)
                    t2 = threading.Thread(target=worker)
                    t1.start()
                    t2.start()
                    t1.join()
                    t2.join()
                    self.assertEqual(errors, [], "round %d" % round_idx)

                # Retry on PermissionError while target does not exist yet
                exp_retry = kicad_cli.Exports(root, [root], kicad=FakeKiCad(), settings="retry")
                real_rename = kicad_cli.os.rename
                calls = [0]

                def flaky_rename(src, dst):
                    calls[0] += 1
                    if calls[0] <= 3:
                        raise PermissionError("held by scanner")
                    return real_rename(src, dst)

                with mock.patch.object(kicad_cli.os, "rename", side_effect=flaky_rename), \
                     mock.patch.object(kicad_cli.time, "sleep") as sleep_mock:
                    target = exp_retry.netlist()
                self.assertEqual(calls[0], 4)
                self.assertEqual(sleep_mock.call_count, 3)
                self.assertEqual(target.read_text(encoding="utf-8"), "<export/>")

                exp_fail = kicad_cli.Exports(root, [root], kicad=FakeKiCad(), settings="fail")
                with mock.patch.object(kicad_cli.os, "rename", side_effect=PermissionError("locked")), \
                     mock.patch.object(kicad_cli.time, "sleep") as sleep_mock:
                    with self.assertRaises(PermissionError):
                        exp_fail.netlist()
                self.assertEqual(sleep_mock.call_count, 5)


if __name__ == "__main__":
    unittest.main()
