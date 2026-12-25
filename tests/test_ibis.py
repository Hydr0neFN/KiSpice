"""IBIS files: read .ibs text, build one buffer and whole chips, and compare them with hand values and MOSFETs.

Every .ibs text is made inside this file. Expected values come from the table data, from algebra, or from a MOSFET stage in ngspice.
"""
import json
import math
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tests import ngrun
from tests.test_own_text import part
from kispice.parts import buffers, chip, ibis
from kispice.parts.attach import LtspiceLibrary, bind, list_models, read_model
from kispice.parts.model import Writer
from kispice.project import Project
from kispice.session import Session
from kispice.sim.analysis import Simulator


def _pd_i(v):
    return 0.05 * math.tanh(v / 1.2) + 0.004 * v


def _pu_i(v):
    return -_pd_i(v)


def _gc_i(v):
    return -0.04 * (abs(v) - 0.5) ** 2 if v < -0.5 else 0.0


def _pc_i(v):
    return 0.04 * (abs(v) - 0.5) ** 2 if v < -0.5 else 0.0


def _sample(fn, start=-3.3, stop=6.6, count=34):
    step = (stop - start) / (count - 1)
    rows = []
    for i in range(count):
        v = start + i * step
        y = fn(v)
        rows.append((v, (y, 0.75 * y, 1.25 * y)))
    return rows


def _interp(points, x):
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / (x1 - x0)
    return points[-1][1]


def _fmt(val):
    return "NA" if val is None else "%.6g" % val


def _format_table(rows, sep=" ", unit_x=False, unit_y=False):
    ux, uy = ("V" if unit_x else ""), ("A" if unit_y else "")
    out = []
    for x, three in rows:
        cols = [("%.6g" % x) + ux] + [_fmt(y) + (uy if y is not None else "") for y in three]
        out.append(sep.join(cols))
    return out


def _edge_wave(rising, r_fix, v_fix, vcc=3.3, c_comp=2e-12, t_start=0.5e-9, duration=1.0e-9, steps=400, settle=1.5e-9, slow=0.0):
    """Integrate the synthetic CMOS buffer into one fixture load to make an IBIS waveform table. slow is the time that the last 2 % of the strength take."""
    def k_up(t):
        u = min(max((t - t_start) / duration, 0.0), 1.0)
        s = 0.5 - 0.5 * math.cos(math.pi * u)
        if slow:
            s = 0.98 * s + 0.02 * min(max((t - t_start - duration) / slow, 0.0), 1.0)
        return s if rising else 1.0 - s

    def k_dn(t):
        return 1.0 - k_up(t)

    def current(t, v):
        return k_up(t) * _pu_i(vcc - v) + k_dn(t) * _pd_i(v) + _gc_i(v) + _pc_i(vcc - v) + (v - v_fix) / r_fix

    def steady(t):
        lo, hi = -2.0, vcc + 2.0
        for _ in range(80):
            mid = 0.5 * (lo + hi)
            if current(t, mid) < 0:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    t_end = t_start + duration + slow + settle
    dt = t_end / steps
    v = steady(0.0)
    points = []
    for i in range(steps + 1):
        t = i * dt
        if i % 8 == 0 or i == steps:
            points.append((t, (v, None, None)))
        f1 = -current(t, v) / c_comp
        f2 = -current(t + 0.5 * dt, v + 0.5 * dt * f1) / c_comp
        f3 = -current(t + 0.5 * dt, v + 0.5 * dt * f2) / c_comp
        f4 = -current(t + dt, v + dt * f3) / c_comp
        v += dt * (f1 + 2 * f2 + 2 * f3 + f4) / 6.0
    return points


def _default_models():
    pd_rows = _sample(_pd_i)
    pu_rows = _sample(_pu_i)
    gc_rows = _sample(_gc_i)
    pc_rows = _sample(_pc_i)
    return {
        "IO33": {
            "model_type": "I/O",
            "vinl": "0.8V",
            "vinh": "2.0V",
            "c_comp": "= 2.0pF 1.5pF 2.5pF",  # some files have this "=", the rules have none
            "voltage_range": (3.3, 3.0, 3.6),
            "pulldown": pd_rows,
            "pullup": pu_rows,
            "gnd_clamp": gc_rows,
            "power_clamp": pc_rows,
            "ramp": ("2.0V/0.6ns NA NA", "2.0V/0.6ns NA NA"),
            "waves": [
                (True, 50.0, 0.0, 0.0, _edge_wave(True, 50.0, 0.0)),
                (True, 50.0, 3.3, 0.0, _edge_wave(True, 50.0, 3.3)),
                (False, 50.0, 0.0, 0.0, _edge_wave(False, 50.0, 0.0)),
                (False, 50.0, 3.3, 0.0, _edge_wave(False, 50.0, 3.3)),
            ],
        }
    }


def ibs_text(
    component="TEST_CHIP",
    manufacturer="Test Inc",
    package=None,
    pins=None,
    pin_header="signal_name model_name R_pin L_pin C_pin",
    pin_mapping=None,
    diff_pins=None,
    selectors=None,
    models=None,
    comment_char=None,
    ibis_ver="3.2",
    extra_components="",
    sep=" ",
    include_header=True,
    include_end=True,
    next_line_values=False,
    extra_model_lines=None,
):
    """Build an IBIS file text from keyword options."""
    lines = []
    if include_header:
        if comment_char:
            lines.append("[Comment Char] %s_char" % comment_char)
        mark = comment_char or "|"
        lines += ["[IBIS Ver] %s" % ibis_ver, "%s made by tests/test_ibis.py" % mark, "[File Name] test.ibs", "[File Rev] 1.0"]
    if component:
        lines += ["[Component] %s" % component, "[Manufacturer] %s" % manufacturer]
        if package:
            lines.append("[Package]")
            for k, three in package.items():
                lines.append(sep.join([k] + [_fmt(v) for v in three]))
        if pins is not None:
            lines.append("[Pin] %s" % pin_header)
            for row in pins:
                lines.append(sep.join(str(x) for x in row))
        if pin_mapping:
            lines.append("[Pin Mapping] pulldown_ref pullup_ref gnd_clamp_ref power_clamp_ref")
            for row in pin_mapping:
                lines.append(sep.join(str(x) for x in row))
        if diff_pins:
            lines.append("[Diff Pin] inv_pin vdiff tdelay_typ tdelay_min tdelay_max")
            for row in diff_pins:
                lines.append(sep.join(str(x) for x in row))
    if extra_components:
        lines.append(extra_components)
    for sel_name, rows in (selectors or {}).items():
        lines.append("[Model Selector] %s" % sel_name)
        for mname, desc in rows:
            lines.append("%s%s%s" % (mname, sep, desc))
    if models is None:
        models = _default_models()
    for mname, spec in models.items():
        lines.append("[Model] %s" % mname)
        lines.append("Model_type %s" % spec.get("model_type", "I/O"))
        for key in ("vinl", "vinh", "c_comp"):
            if key in spec:
                lines.append("%s = %s" % (key.title(), spec[key]) if key != "c_comp" else "C_comp %s" % spec[key])
        if "voltage_range" in spec:
            vr = sep.join(_fmt(x) for x in spec["voltage_range"])
            lines += (["[Voltage Range]", vr] if next_line_values else ["[Voltage Range] %s" % vr])
        for ref_key, label in (("pullup_ref", "Pullup Reference"), ("pulldown_ref", "Pulldown Reference"),
                               ("gnd_clamp_ref", "GND Clamp Reference"), ("power_clamp_ref", "Power Clamp Reference")):
            if ref_key in spec:
                rv = sep.join(_fmt(x) for x in spec[ref_key])
                lines += (["[%s]" % label, rv] if next_line_values else ["[%s] %s" % (label, rv)])
        for tkey, label in (("pulldown", "Pulldown"), ("pullup", "Pullup"), ("gnd_clamp", "GND Clamp"), ("power_clamp", "Power Clamp")):
            if spec.get(tkey):
                lines.append("[%s]" % label)
                lines += _format_table(spec[tkey], sep=sep)
        if "ramp" in spec:
            rv_r, rv_f = spec["ramp"]
            lines += ["[Ramp]", "dV/dt_r %s" % rv_r, "dV/dt_f %s" % rv_f]
        for key, label in (("rgnd", "Rgnd"), ("rpower", "Rpower"), ("rac", "Rac"), ("cac", "Cac")):
            if key in spec:
                val = sep.join(_fmt(x) for x in spec[key])
                lines += (["[%s]" % label, val] if next_line_values else ["[%s] %s" % (label, val)])
        for rising, r_fix, v_fix, c_fix, pts in spec.get("waves", ()):
            lines.append("[Rising Waveform]" if rising else "[Falling Waveform]")
            lines.append("R_fixture = %g" % r_fix)
            if isinstance(v_fix, tuple):
                lines.append("V_fixture = %s" % _fmt(v_fix[0]))
                lines.append("V_fixture_min = %s" % _fmt(v_fix[1]))
                lines.append("V_fixture_max = %s" % _fmt(v_fix[2]))
            else:
                lines.append("V_fixture = %g" % v_fix)
            if c_fix:
                lines.append("C_fixture = %g" % c_fix)
            lines += _format_table(pts, sep=sep)
        if extra_model_lines and mname in extra_model_lines:
            lines += extra_model_lines[mname]
    if include_end:
        lines.append("[End]")
    return "\n".join(lines) + "\n"


def _simple_model(model_type="I/O", vcc=3.3, vinl=0.8, vinh=2.0):
    return {
        "model_type": model_type,
        "vinl": "%gV" % vinl,
        "vinh": "%gV" % vinh,
        "c_comp": "2pF NA NA",
        "voltage_range": (vcc, 0.9 * vcc, 1.1 * vcc),
        "pulldown": _sample(lambda v: 0.05 * math.tanh(v / 1.2) + 0.004 * v, -vcc, 2 * vcc, 25),
        "pullup": _sample(lambda v: -(0.05 * math.tanh(v / 1.2) + 0.004 * v), -vcc, 2 * vcc, 25),
        "gnd_clamp": _sample(_gc_i, -vcc, vcc, 19),
        "power_clamp": _sample(_pc_i, -vcc, vcc, 19),
        "ramp": ("%.2gV/0.4ns NA NA" % (0.6 * vcc), "%.2gV/0.4ns NA NA" % (0.6 * vcc)),
    }


def _bisect_load(state, r_load, v_load, vcc=3.3, column=0):
    """Find the voltage where the current of the tables and the current of the load resistor are equal. column: 0 typical, 1 slow, 2 fast."""
    gc, pc, pu, pd = ([(v, three[column]) for v, three in _sample(fn)] for fn in (_gc_i, _pc_i, _pu_i, _pd_i))

    def residual(v):
        i = 0.0
        i += _interp(gc, v) + _interp(pc, vcc - v)
        if state == "high":
            i += _interp(pu, vcc - v)
        if state == "low":
            i += _interp(pd, v)
        return i + (v - v_load) / r_load

    lo, hi = -3.3, 6.6
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if residual(mid) < 0:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _crossing(times, volts, level, rising=True, start=0.0):
    for i in range(1, len(times)):
        if times[i] <= start:
            continue
        v0, v1 = volts[i - 1], volts[i]
        hit = (v0 <= level <= v1 and v1 > v0) if rising else (v0 >= level >= v1 and v1 < v0)
        if hit:
            return times[i - 1] + (times[i] - times[i - 1]) * (level - v0) / (v1 - v0)
    return None


def _all_crossings(times, volts, level, rising=True, start=0.0):
    out = []
    for i in range(1, len(times)):
        if times[i] <= start:
            continue
        v0, v1 = volts[i - 1], volts[i]
        hit = (v0 <= level <= v1 and v1 > v0) if rising else (v0 >= level >= v1 and v1 < v0)
        if hit:
            out.append(times[i - 1] + (times[i] - times[i - 1]) * (level - v0) / (v1 - v0))
    return out


class Files(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="kispice-ibis-"))
        self.addCleanup(shutil.rmtree, str(self.folder), True)
        self.library = LtspiceLibrary()
        self.library._folders = []  # not the LTspice of this computer

    def put(self, name, text):
        path = self.folder / name
        path.write_text(text, encoding="utf-8")
        return path

    def bind_ibis(self, comp, path, volts=None, **more):
        return bind(comp, dict(more, type="file", path=path.name if isinstance(path, Path) else path), self.folder, self.library, volts)

    def render(self, comp, model):
        lines, blocks = [], []
        model.write(Writer(comp.ref, comp.ref, lambda n: comp.pins[n].net or "nc" + n, lines, lambda block: blocks.extend(block.lines) or block.name), model)
        return blocks + lines


class Reader(Files):
    def test_numbers_with_units_and_na(self):
        cases = [
            ("5.0pF", 5e-12), ("1.2mA", 1.2e-3), ("3.3V", 3.3), ("2.5ns", 2.5e-9), ("50ohm", 50.0),
            ("4.7kOhm", 4.7e3), ("2K", 2e3), ("1.5M", 1.5e6), ("10uA", 10e-6), ("3.0fF", 3e-15),
            ("1.0GHz", 1e9), ("2.0T", 2e12), ("-1.5e-3A", -1.5e-3), ("+0.25", 0.25), (".5V", 0.5),
            ("NA", None), ("na", None), ("not_a_number", None),
        ]
        for word, want in cases:
            with self.subTest(word=word):
                got = ibis.value(word)
                if want is None:
                    self.assertIsNone(got)
                else:
                    self.assertAlmostEqual(got, want, delta=abs(want) * 1e-12)  # binary float scaling error

    def test_typ_min_max_columns_and_corner_fallback(self):
        rows = [(0.0, (0.0, 0.0, 0.0)), (1.0, (1.0e-3, 0.7e-3, None)), (2.0, (2.0e-3, 1.4e-3, None))]
        text = ibs_text(
            pins=[("1", "DQ", "IO33")],
            models={"IO33": {
                "model_type": "I/O", "c_comp": "2pF NA 3pF", "voltage_range": (3.3, 3.0, 3.6),
                "pulldown": rows, "ramp": ("1.0V/0.5ns 0.8V/0.8ns NA", "1.0V/0.4ns NA NA"),
            }},
        )
        parsed = ibis.parse(text)
        buf = parsed.buffer("IO33")
        self.assertEqual(buf.c_comp, (2e-12, None, 3e-12))
        self.assertEqual(ibis.of_corner(buf.c_comp, 0), 2e-12)
        self.assertEqual(ibis.of_corner(buf.c_comp, 1), 2e-12)  # missing min falls back to typ
        self.assertEqual(ibis.of_corner(buf.c_comp, 2), 3e-12)
        self.assertEqual(ibis.curve(buf.tables["pulldown"], 0), [(0.0, 0.0), (1.0, 1e-3), (2.0, 2e-3)])
        self.assertEqual(ibis.curve(buf.tables["pulldown"], 1), [(0.0, 0.0), (1.0, 0.7e-3), (2.0, 1.4e-3)])
        self.assertEqual(ibis.curve(buf.tables["pulldown"], 2), [(0.0, 0.0), (1.0, 1e-3), (2.0, 2e-3)])  # max has only 1 point, falls back to typ
        self.assertEqual(buf.ramps[True][0], (1.0, 0.5e-9))
        self.assertAlmostEqual(buf.ramps[True][1][0], 0.8, delta=1e-12)
        self.assertAlmostEqual(buf.ramps[True][1][1], 0.8e-9, delta=1e-21)  # binary float scaling of 0.8*1e-9
        self.assertIsNone(buf.ramps[True][2])
        self.assertAlmostEqual(buf.ramps[False][0][0], 1.0, delta=1e-12)
        self.assertAlmostEqual(buf.ramps[False][0][1], 0.4e-9, delta=1e-21)  # binary float scaling of 0.4*1e-9
        self.assertEqual(buf.ramps[False][1:], [None, None])

    def test_a_slow_chip_has_the_large_capacitance(self):
        buf = ibis.parse(ibs_text(pins=[("1", "DQ", "IO33")])).buffer("IO33")  # C_comp is 2.0 pF 1.5 pF 2.5 pF: typ min max
        self.assertEqual([buffers.prepare(buf, i).c_comp for i in range(len(chip.CORNERS))], [2e-12, 2.5e-12, 1.5e-12])

    def test_comment_char_tabs_and_values_on_the_next_line(self):
        text = ibs_text(
            comment_char=";",
            sep="\t",
            next_line_values=True,
            package={"R_pkg": (0.1, 0.05, 0.2), "L_pkg": (2e-9, 1e-9, 3e-9), "C_pkg": (1e-12, 0.5e-12, 1.5e-12)},
            pins=[("1", "A", "IO33", "0.2ohm", "NA", "2pF"), ("2", "GND", "GND")],
            models={"IO33": {
                "model_type": "Input", "voltage_range": (3.3, 3.0, 3.6),
                "pullup_ref": (3.3, 3.0, 3.6), "gnd_clamp_ref": (0.0, 0.0, 0.0),
                "rgnd": (50.0, 45.0, 55.0),
            }},
        )
        text = text.replace("[Voltage Range]\n", "[Voltage Range]\n; comment with ; and | pipe\n")
        parsed = ibis.parse(text)
        buf = parsed.buffer("io33")  # case-insensitive
        self.assertEqual(buf.supply, (3.3, 3.0, 3.6))
        self.assertEqual(buf.refs["pullup"], (3.3, 3.0, 3.6))
        self.assertEqual(buf.refs["gnd clamp"], (0.0, 0.0, 0.0))
        self.assertEqual(buf.ends["rgnd"], (50.0, 45.0, 55.0))
        self.assertAlmostEqual(parsed.chips["TEST_CHIP"].pins["1"].ohms, 0.2, delta=1e-12)
        self.assertIsNone(parsed.chips["TEST_CHIP"].pins["1"].henry)
        self.assertAlmostEqual(parsed.chips["TEST_CHIP"].pins["1"].farad, 2e-12, delta=1e-22)

    def test_model_selector_and_choices_and_supply_and_buffer(self):
        text = ibs_text(
            pins=[("1", "IO", "SEL"), ("2", "VCC", "POWER"), ("3", "GND", "GND")],
            selectors={"SEL": [("BUF_33", "3.3V driver"), ("BUF_18", "1.8V driver"), ("MISSING", "not in file")]},
            models={"BUF_33": _simple_model(vcc=3.3), "BUF_18": _simple_model(vcc=1.8)},
        )
        parsed = ibis.parse(text)
        self.assertEqual(parsed.choices("SEL"), [("BUF_33", "3.3V driver"), ("BUF_18", "1.8V driver")])
        self.assertEqual(parsed.choices("sel"), [("BUF_33", "3.3V driver"), ("BUF_18", "1.8V driver")])
        # Giving one buffer name from a selector still offers the others, with the named one first.
        self.assertEqual([n for n, _ in parsed.choices("BUF_18")], ["BUF_18", "BUF_33"])
        self.assertEqual(parsed.supply("BUF_33"), 3.3)
        self.assertEqual(parsed.supply("buf_18"), 1.8)
        self.assertEqual(parsed.buffer("BUF_33").kind, "i/o")
        self.assertEqual(parsed.choices("NOPE"), [])
        with self.assertRaises(LookupError):
            parsed.buffer("NOPE")

    def test_diff_pin_and_pin_mapping_and_package_vs_pin_rlc(self):
        text = ibs_text(
            package={"R_pkg": (0.1, 0.05, 0.2), "L_pkg": (2e-9, 1e-9, 3e-9), "C_pkg": (1e-12, 0.5e-12, 1.5e-12)},
            pin_header="signal_name model_name C_pin R_pin L_pin",
            pins=[
                ("1", "OUT_P", "IO33", "3pF", "0.5ohm", "4nH"),
                ("2", "OUT_N", "IO33", "NA", "NA", "NA"),
                ("3", "VCC", "POWER"),
                ("4", "GND", "GND"),
            ],
            pin_mapping=[("1", "GNDBUS", "VCCBUS", "GNDBUS", "NC"), ("3", "NC", "VCCBUS", "NC", "VCCBUS"), ("4", "GNDBUS", "NC", "GNDBUS", "NC")],
            diff_pins=[("1", "2", "0.2V", "0ns", "0ns", "0ns")],
            models={"IO33": _simple_model()},
        )
        chip_ = ibis.parse(text).chips["TEST_CHIP"]
        self.assertEqual(chip_.package["R"], (0.1, 0.05, 0.2))
        self.assertEqual(chip_.package["L"], (2e-9, 1e-9, 3e-9))
        self.assertEqual(chip_.package["C"], (1e-12, 0.5e-12, 1.5e-12))
        p1, p2 = chip_.pins["1"], chip_.pins["2"]
        self.assertEqual((p1.ohms, p1.henry, p1.farad), (0.5, 4e-9, 3e-12))  # reordered header columns
        self.assertEqual((p2.ohms, p2.henry, p2.farad), (None, None, None))
        self.assertEqual(chip_.opposite, {"2": "1"})
        self.assertEqual(chip_.buses["1"], ["GNDBUS", "VCCBUS", "GNDBUS", ""])
        self.assertEqual(chip_.buses["3"], ["", "VCCBUS", "", "VCCBUS"])

    def test_two_components_in_one_file(self):
        second = "[Component] OTHER_CHIP\n[Manufacturer] Second Inc\n[Pin] signal_name model_name\n1 X IO33\n2 Y IO33\n"
        text = ibs_text(pins=[("1", "A", "IO33")], extra_components=second, models={"IO33": _simple_model()})
        parsed = ibis.parse(text)
        self.assertEqual(list(parsed.chips), ["TEST_CHIP", "OTHER_CHIP"])
        self.assertEqual(parsed.chips["TEST_CHIP"].maker, "Test Inc")
        self.assertEqual(parsed.chips["OTHER_CHIP"].maker, "Second Inc")
        self.assertEqual(list(parsed.chips["OTHER_CHIP"].pins), ["1", "2"])

    def test_errors_and_wrong_table_lines(self):
        with self.assertRaisesRegex(LookupError, "no \\[IBIS Ver\\]"):
            ibis.parse("just some text\nnothing here\n")
        with self.assertRaisesRegex(LookupError, "no \\[Component\\]"):
            ibis.parse("[IBIS Ver] 3.2\n[Model] M\nModel_type Input\n[End]\n")
        # A file cut in the middle of a table still parses what arrived before the cut.
        full = ibs_text(pins=[("1", "A", "IO33")], models={"IO33": _simple_model()})
        cut = full[:full.index("[Pulldown]") + len("[Pulldown]") + 1]
        parsed_cut = ibis.parse(cut)
        self.assertIn("TEST_CHIP", parsed_cut.chips)
        self.assertEqual(parsed_cut.buffer("IO33").tables.get("pulldown", []), [])
        # Wrong table lines (garbage text, single column) are skipped while valid lines survive.
        bad_rows = [
            "0.0 0.0 0.0 0.0",
            "garbage line here",
            "0.5",
            "1.0 10mA 8mA 12mA",
            "NA 1mA 1mA 1mA",
            "2.0 20mA 16mA 24mA",
        ]
        bad_head = "[IBIS Ver] 3.2\n[Component] C\n[Pin] s m\n1 A M\n[Model] M\nModel_type Output\n[Voltage Range] 3.3 NA NA\n[Pulldown]\n"
        bad_text = bad_head + "\n".join(bad_rows) + "\n[End]\n"
        self.assertEqual(ibis.parse(bad_text).buffer("M").tables["pulldown"], [
            (0.0, (0.0, 0.0, 0.0)), (1.0, (0.01, 0.008, 0.012)), (2.0, (0.02, 0.016, 0.024)),
        ])


@unittest.skipUnless(ngrun.available(), "needs ngspice")
class OneBuffer(Files):
    def _buf_deck(self, buf, state, extra_lines, analysis):
        lines = buffers.subcircuit("mybuf", buffers.prepare(buf, buffers.TYPICAL), state)
        return "\n".join(["* buffer test"] + lines + ["Vup up 0 3.3", "Vdn dn 0 0", "X1 die up dn up dn mybuf"] + extra_lines + [analysis, ".end"])

    def test_high_and_low_match_table_bisection_with_a_resistor(self):
        buf = ibis.parse(ibs_text(pins=[("1", "DQ", "IO33")])).buffer("IO33")
        cases = [("high", 50.0, 0.0), ("high", 100.0, 1.65), ("low", 50.0, 3.3), ("low", 100.0, 1.65)]
        for state, r_load, v_load in cases:
            with self.subTest(state=state, r=r_load, v=v_load):
                vec, log, ok = ngrun.run(self._buf_deck(buf, state, ["Rload die ref %g" % r_load, "Vref ref 0 %g" % v_load], ".op"))
                self.assertTrue(ok, log)
                want = _bisect_load(state, r_load, v_load)
                # thin() allows 0.5% current error; at ~50 ohm that stays well within 15 mV.
                self.assertAlmostEqual(vec["die"][0], want, delta=0.015)

    def test_off_buffer_conducts_only_through_the_clamps(self):
        buf = ibis.parse(ibs_text(pins=[("1", "DQ", "IO33")])).buffer("IO33")
        for r_load, v_load in ((10.0, -2.0), (1000.0, 1.65), (10.0, 5.5)):
            with self.subTest(r=r_load, v=v_load):
                vec, log, ok = ngrun.run(self._buf_deck(buf, "off", ["Rload die ref %g" % r_load, "Vref ref 0 %g" % v_load], ".op"))
                self.assertTrue(ok, log)
                want = _bisect_load("off", r_load, v_load)
                # Clamp curve thinning tolerance (0.5%) plus 1G leakage resistance gives < 20 mV error.
                self.assertAlmostEqual(vec["die"][0], want, delta=0.020)

    def test_rising_and_falling_edges_reproduce_the_waveform_tables(self):
        parsed = ibis.parse(ibs_text(pins=[("1", "DQ", "IO33")]))
        buf = parsed.buffer("IO33")
        data = buffers.prepare(buf, buffers.TYPICAL)
        sub = buffers.subcircuit("mybuf", data, "moves")
        for wave in buf.waves:
            rising, r_fix, v_fix = wave.rising, wave.ohms, wave.volts[0]
            with self.subTest(rising=rising, v_fix=v_fix):
                s_init, s_final = (0.0, 1.0) if rising else (1.0, 0.0)
                t0 = data.begin
                deck = "\n".join(["* edge check"] + sub + [
                    "Vup up 0 3.3", "Vrun run 0 1",
                    "Vs s 0 PWL(0 %g %g %g %g %g 10n %g)" % (s_init, t0, s_init, t0 + 1e-12, s_final, s_final),
                    "X1 die up 0 up 0 s run mybuf",
                    "Rfix die ref %g" % r_fix, "Vfix ref 0 %g" % v_fix,
                    ".ic V(die)=%g" % wave.points[0][1][0],
                    ".tran 0.01n 3n 0 0.01n",
                    ".end",
                ])
                vec, log, ok = ngrun.run(deck)
                self.assertTrue(ok, log)
                sim_t, sim_v = vec["time"], vec["die"]
                pts = [(t, y[0]) for t, y in wave.points]
                swing = max(y for _, y in pts) - min(y for _, y in pts)
                worst = max(abs(_interp(list(zip(sim_t, sim_v)), t) - y) for t, y in pts)
                # Spec allows 3% of the swing (thinning and discrete derivative error).
                self.assertLess(worst, 0.03 * swing, "worst error %.4g V on swing %.4g V" % (worst, swing))

    def test_mosfet_inverter_matches_its_own_ibis_model_on_a_new_load(self):
        vcc = 3.3
        cmos = [
            ".model nch NMOS (LEVEL=1 VTO=0.7 KP=100u W=100u L=1u LAMBDA=0.04)",
            ".model pch PMOS (LEVEL=1 VTO=-0.7 KP=50u W=200u L=1u LAMBDA=0.04)",
            "Vdd vdd 0 %g" % vcc,
            "M1 out in vdd vdd pch",
            "M2 out in 0 0 nch",
            "Ccomp out 0 2p",
        ]
        # 1. Measure Pulldown (in=3.3V) and Pullup (in=0V) DC sweeps from -3.3 V to 6.6 V.
        iv_tables = {}
        for label, vin, key in (("pd", vcc, "pulldown"), ("pu", 0.0, "pullup")):
            deck = "\n".join(["* iv " + label] + cmos + [
                "Vin in 0 %g" % vin, "Vout out 0 0",
                ".dc Vout -3.3 6.6 0.15", ".end",
            ])
            vec, log, ok = ngrun.run(deck)
            self.assertTrue(ok, log)
            # In ngspice, i(Vout) is positive flowing from out through Vout to GND, which is -I_into_pin.
            # Flip sign so IBIS positive current flows into the pin from the external source.
            vs, cur = vec["v-sweep"], vec["vout#branch"]
            if key == "pulldown":
                iv_tables[key] = [(v, (-i, None, None)) for v, i in zip(vs, cur)]
            else:
                # Pullup table is keyed by V_table = VDD - V_out, sorted ascending.
                rows = [(vcc - v, (-i, None, None)) for v, i in zip(vs, cur)]
                iv_tables[key] = sorted(rows, key=lambda r: r[0])

        # 2. Measure C_comp in ngspice from a slow voltage ramp while both gates are held off (Vgs=0).
        c_deck = "\n".join([
            "* measure C_comp",
            ".model nch NMOS (LEVEL=1 VTO=0.7 KP=100u W=100u L=1u LAMBDA=0.04)",
            ".model pch PMOS (LEVEL=1 VTO=-0.7 KP=50u W=200u L=1u LAMBDA=0.04)",
            "Vdd vdd 0 %g" % vcc,
            "M1 out vdd vdd vdd pch",
            "M2 out 0 0 0 nch",
            "Ccomp out 0 2p",
            "Vout out 0 PWL(0 1.0 10n 2.0)",
            ".tran 0.5n 10n 0 0.5n",
            ".end",
        ])
        vec, log, ok = ngrun.run(c_deck)
        self.assertTrue(ok, log)
        # Slope dV/dt = 1V / 10ns = 1e8 V/s; I(out<-Vout) = -vout#branch.
        c_comp = -vec["vout#branch"][len(vec["time"]) // 2] / 1e8
        self.assertAlmostEqual(c_comp, 2e-12, delta=0.2e-12)  # parasitic MOS capacitances are negligible

        # 3. Measure the four IBIS waveforms on 50 ohm to 0 V and to 3.3 V with a 1 ns gate ramp.
        waves = []
        for rising in (True, False):
            in0, in1 = (vcc, 0.0) if rising else (0.0, vcc)
            for v_fix in (0.0, vcc):
                deck = "\n".join(["* wave"] + cmos + [
                    "Vin in 0 PWL(0 %g 0.5n %g 1.5n %g 5n %g)" % (in0, in0, in1, in1),
                    "Rfix out ref 50", "Vfix ref 0 %g" % v_fix,
                    ".tran 0.02n 4n 0 0.02n", ".end",
                ])
                vec, log, ok = ngrun.run(deck)
                self.assertTrue(ok, log)
                pts = [(t, (v, None, None)) for t, v in zip(vec["time"][::2], vec["out"][::2])]
                waves.append((rising, 50.0, v_fix, 0.0, pts))

        # 4. Write the .ibs file from the measurements and build the IBIS buffer model.
        text = ibs_text(
            pins=[("1", "OUT", "CMOS33")],
            models={"CMOS33": {
                "model_type": "Output",
                "c_comp": "%.4g NA NA" % c_comp,
                "voltage_range": (vcc, None, None),
                "pulldown": iv_tables["pulldown"],
                "pullup": iv_tables["pullup"],
                "waves": waves,
            }},
        )
        buf = ibis.parse(text).buffer("CMOS33")
        data = buffers.prepare(buf, buffers.TYPICAL)
        sub = buffers.subcircuit("cmos_ibis", data, "moves")

        # 5. Compare real MOSFET stage vs IBIS model on a load NOT in the file: 100 ohm to 1.65 V and 10 pF.
        for rising in (True, False):
            in0, in1 = (vcc, 0.0) if rising else (0.0, vcc)
            s0, s1 = (0.0, 1.0) if rising else (1.0, 0.0)
            t0 = data.begin
            mos_deck = "\n".join(["* mos new load"] + cmos + [
                "Vin in 0 PWL(0 %g 0.5n %g 1.5n %g 6n %g)" % (in0, in0, in1, in1),
                "Rnew out mid 100", "Vmid mid 0 1.65", "Cnew out 0 10p",
                ".tran 0.01n 5n 0 0.01n", ".end",
            ])
            ibis_deck = "\n".join(["* ibis new load"] + sub + [
                "Vup up 0 %g" % vcc, "Vrun run 0 1",
                "Vs s 0 PWL(0 %g %g %g %g %g 6n %g)" % (s0, t0, s0, t0 + 1e-12, s1, s1),
                "X1 out up 0 up 0 s run cmos_ibis",
                "Rnew out mid 100", "Vmid mid 0 1.65", "Cnew out 0 10p",
                ".tran 0.01n 5n 0 0.01n", ".end",
            ])
            mvec, mlog, mok = ngrun.run(mos_deck)
            ivec, ilog, iok = ngrun.run(ibis_deck)
            self.assertTrue(mok, mlog)
            self.assertTrue(iok, ilog)
            mt, mv = mvec["time"], mvec["out"]
            it, iv = ivec["time"], ivec["out"]
            with self.subTest(rising=rising):
                # DC levels before and after the edge within 2% of 3.3 V.
                self.assertAlmostEqual(iv[0], mv[0], delta=0.02 * vcc)
                self.assertAlmostEqual(iv[-1], mv[-1], delta=0.02 * vcc)
                lo, hi = min(mv[0], mv[-1]), max(mv[0], mv[-1])
                for frac in (0.2, 0.5, 0.8):
                    lvl = lo + frac * (hi - lo)
                    tm = _crossing(mt, mv, lvl, rising=rising)
                    ti = _crossing(it, iv, lvl, rising=rising)
                    self.assertIsNotNone(tm)
                    self.assertIsNotNone(ti)
                    # Requirement: edges at 20, 50 and 80 % agree within 100 ps.
                    self.assertAlmostEqual(ti, tm, delta=100e-12)


class Logic(unittest.TestCase):
    def test_family_number_and_usual_logic(self):
        cases = [
            ("SN74LVC1G08DBVR", "08", ["A", "B", "Y"], {"Y": "A&B"}),
            ("74HC14", "14", ["A", "Y"], {"Y": "!A"}),
            ("74AHC1G125", "125", ["OE", "A", "Y"], {"Y": "A if !OE"}),
            ("SN74LVC16245ADGG", "245", ["1DIR", "1OE", "1A1", "1B1"], {"1A1": "1B1 if !1DIR&!1OE", "1B1": "1A1 if 1DIR&!1OE"}),
            ("74HC74", "74", ["D", "CLK", "Q"], {}),
            ("LM358", "", ["IN+", "IN-", "OUT"], {}),
        ]
        for name, number, signals, want in cases:
            with self.subTest(name=name):
                self.assertEqual(chip.family_number(name), number)
                self.assertEqual(chip.usual_logic(name, signals), want)

    def test_translate_operators_brackets_and_if(self):
        lv = lambda w: "V(%s)" % w
        cases = [
            ("!A", ("(1-V(A))", "")),
            ("A&B", ("min(V(A),V(B))", "")),
            ("A^B", ("abs(V(A)-V(B))", "")),
            ("A|B", ("max(V(A),V(B))", "")),
            ("!(A&B)", ("(1-min(V(A),V(B)))", "")),
            ("A|B&C", ("max(V(A),min(V(B),V(C)))", "")),  # & binds tighter than |
            ("(A|B)&C", ("min(max(V(A),V(B)),V(C))", "")),
            ("A if !OE", ("V(A)", "(1-V(OE))")),
            ("!(1&2) if 3|4", ("(1-min(V(1),V(2)))", "max(V(3),V(4))")),
        ]
        for expr, want in cases:
            with self.subTest(expr=expr):
                self.assertEqual(chip.translate(expr, lv), want)

    def test_translate_rejects_bad_expressions(self):
        lv = lambda w: "V(%s)" % w
        bad = [
            ("!(A&B", "bracket is missing"),
            ("", "cannot read"),
            ("&A", "cannot read"),
            ("A&", "cannot read"),
            ("A|)", "cannot read"),
            ("if A", "cannot read"),
            ("A B", "after"),
            ("A)", "after"),
            ("A if B if C", "after"),
        ]
        for expr, needle in bad:
            with self.subTest(expr=expr):
                with self.assertRaisesRegex(LookupError, needle):
                    chip.translate(expr, lv)


@unittest.skipUnless(ngrun.available(), "needs ngspice")
class Chips(Files):
    def _gate_deck(self, comp, model, extras, analysis):
        return "\n".join(["* chip test"] + self.render(comp, model) + extras + [analysis, ".end"])

    def test_and_gate_truth_table_and_delay(self):
        path = self.put("and.ibs", ibs_text(
            component="SN74LVC1G08",
            pins=[("1", "A", "IO33"), ("2", "B", "IO33"), ("3", "GND", "GND"), ("4", "Y", "IO33"), ("5", "VCC", "POWER")],
            models={"IO33": _simple_model()},
        ))
        comp = part(["A", "B", "GND", "Y", "VCC"], ["input", "input", "power_in", "output", "power_in"])
        model = self.bind_ibis(comp, path, volts={"n4": 3.3})
        self.assertEqual(model.issue, "")
        model.params["td"].value = 5e-9
        # Drive A and B through all four combinations (00, 01, 10, 11) in one transient.
        extras = [
            "Vdd n4 0 3.3", "Vgnd n2 0 0",
            "Va n0 0 PWL(0 0 10n 0 10.1n 3.3 25n 3.3 25.1n 0 40n 0 40.1n 3.3 60n 3.3)",
            "Vb n1 0 PWL(0 0 25n 0 25.1n 3.3 60n 3.3)",
            "Rload n3 0 10k",
        ]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".tran 0.1n 60n 0 0.1n"))
        self.assertTrue(ok, log)
        t, y = vec["time"], vec["n3"]
        for at, want in ((5e-9, 0.0), (20e-9, 0.0), (35e-9, 0.0), (55e-9, 3.3)):
            self.assertAlmostEqual(_interp(list(zip(t, y)), at), want, delta=0.15)
        # Y passes the middle TD after A passes its threshold.
        t_in = _crossing(t, vec["n0"], 1.4, rising=True, start=38e-9)
        t_out = _crossing(t, y, 1.65, rising=True, start=38e-9)
        self.assertIsNotNone(t_in)
        self.assertIsNotNone(t_out)
        self.assertAlmostEqual(t_out - t_in, 5e-9, delta=0.25e-9)

    def test_the_delay_is_also_right_for_pulses_that_are_only_as_long(self):
        comp = part(["NC", "A", "GND", "Y", "VCC"], ["no_connect", "input", "power_in", "output", "power_in"])
        for label, buffer in (("slope", _simple_model()), ("waveforms", _default_models()["IO33"])):
            with self.subTest(label):
                path = self.put("inv-%s.ibs" % label, ibs_text(component="SN74LVC1G04", models={"IO33": buffer},
                                                               pins=[("2", "A", "IO33"), ("3", "GND", "GND"), ("4", "Y", "IO33"), ("5", "VCC", "POWER")]))
                m = self.bind_ibis(comp, path, volts={"n4": 3.3})
                self.assertEqual(m.issue, "")
                m.params["td"].value = 5e-9
                extras = ["Vdd n4 0 3.3", "Vgnd n2 0 0", "Va n1 0 PULSE(0 3.3 5n 0.1n 0.1n 4.9n 10n)", "Rload n3 0 10k"]
                vec, log, ok = ngrun.run(self._gate_deck(comp, m, extras, ".tran 0.1n 80n 0 0.1n"))
                self.assertTrue(ok, log)
                for rising in (True, False):
                    ins = _all_crossings(vec["time"], vec["n1"], 1.4, rising=rising)
                    outs = _all_crossings(vec["time"], vec["n3"], 1.65, rising=not rising)
                    self.assertGreaterEqual(len(outs), 6)
                    for before, after in zip(ins, outs):
                        self.assertAlmostEqual(after - before, 5e-9, delta=0.25e-9)

    def test_three_state_buffer_lets_go_of_its_pin(self):
        path = self.put("buf125.ibs", ibs_text(
            component="74AHC1G125",
            pins=[("1", "OE", "IN33"), ("2", "A", "IN33"), ("3", "GND", "GND"), ("4", "Y", "TS33"), ("5", "VCC", "POWER")],
            models={"IN33": _simple_model("Input"), "TS33": _simple_model("3-state")},
        ))
        comp = part(["OE", "A", "GND", "Y", "VCC"], ["input", "input", "power_in", "tri_state", "power_in"])
        model = self.bind_ibis(comp, path, volts={"n4": 3.3})
        self.assertEqual(model.issue, "")
        # Pull Y toward 1.65 V with 1k (RC = 2 ns with 2 pF C_comp, still >> ~40 ohm output):
        # enabled drives near the rail, disabled decays cleanly to 1.65 V within 15 ns.
        extras = [
            "Vdd n4 0 3.3", "Vgnd n2 0 0",
            "Voe n0 0 PWL(0 0 15n 0 15.1n 3.3 35n 3.3)",
            "Va n1 0 3.3",
            "Rpull n3 mid 1k", "Vmid mid 0 1.65",
        ]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".tran 0.2n 35n 0 0.2n"))
        self.assertTrue(ok, log)
        pts = list(zip(vec["time"], vec["n3"]))
        self.assertGreater(_interp(pts, 10e-9), 3.1)  # enabled drives high
        self.assertAlmostEqual(_interp(pts, 30e-9), 1.65, delta=0.05)  # disabled lets go to pull resistor

    def test_transceiver_245_works_in_both_directions(self):
        path = self.put("t245.ibs", ibs_text(
            component="SN74LVC16245ADGG",
            pins=[("1", "1DIR", "IN33"), ("2", "1OE", "IN33"), ("3", "1A1", "IO33"), ("4", "1B1", "IO33"), ("5", "GND", "GND"), ("6", "VCC", "POWER")],
            models={"IN33": _simple_model("Input"), "IO33": _simple_model("I/O")},
        ))
        comp = part(["1DIR", "1OE", "1A1", "1B1", "GND", "VCC"], ["input", "input", "bidirectional", "bidirectional", "power_in", "power_in"])
        model = self.bind_ibis(comp, path, volts={"n5": 3.3})
        self.assertEqual(model.issue, "")
        # Direction A->B (1DIR=3.3): drive 1A1 high, measure 1B1 high (weakly pulled low).
        deck_ab = self._gate_deck(comp, model, [
            "Vdd n5 0 3.3", "Vgnd n4 0 0", "Vdir n0 0 3.3", "Voe n1 0 0",
            "Va n2 0 3.3", "Rb n3 0 10k",
        ], ".tran 0.2n 15n 0 0.2n")
        # Direction B->A (1DIR=0): drive 1B1 high, measure 1A1 high (weakly pulled low).
        deck_ba = self._gate_deck(comp, model, [
            "Vdd n5 0 3.3", "Vgnd n4 0 0", "Vdir n0 0 0", "Voe n1 0 0",
            "Vb n3 0 3.3", "Ra n2 0 10k",
        ], ".tran 0.2n 15n 0 0.2n")
        for label, deck, node in (("A->B", deck_ab, "n3"), ("B->A", deck_ba, "n2")):
            with self.subTest(direction=label):
                vec, log, ok = ngrun.run(deck)
                self.assertTrue(ok, log)
                self.assertGreater(vec[node][-1], 3.1)

    def test_differential_pair_clock_and_opposite(self):
        path = self.put("diff.ibs", ibs_text(
            component="CLK_PAIR",
            pins=[("1", "CLK_P", "OUT33"), ("2", "CLK_N", "OUT33"), ("3", "GND", "GND"), ("4", "VCC", "POWER")],
            diff_pins=[("1", "2", "0.2V", "0ns", "0ns", "0ns")],
            models={"OUT33": _simple_model("Output")},
        ))
        comp = part(["CLK_P", "CLK_N", "GND", "VCC"], ["output", "output", "power_in", "power_in"])
        model = self.bind_ibis(comp, path, volts={"n3": 3.3}, states={"1": "clock"})
        self.assertEqual(model.issue, "")
        self.assertEqual(model.clocks, ("f_1",))
        model.params["f_1"].value = 50e6  # 20 ns period
        extras = ["Vdd n3 0 3.3", "Vgnd n2 0 0", "Rp n0 0 10k", "Rn n1 0 10k"]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".tran 0.2n 40n 0 0.2n"))
        self.assertTrue(ok, log)
        pts_p = list(zip(vec["time"], vec["n0"]))
        pts_n = list(zip(vec["time"], vec["n1"]))
        # P and N stay complementary (sum close to 3.3 V) when settled low and high.
        for t in (5e-9, 15e-9, 25e-9, 35e-9):
            self.assertAlmostEqual(_interp(pts_p, t) + _interp(pts_n, t), 3.3, delta=0.25)
        self.assertGreater(max(v for _, v in pts_p) - min(v for _, v in pts_p), 2.8)
        self.assertGreater(max(v for _, v in pts_n) - min(v for _, v in pts_n), 2.8)

    def test_clock_uses_custom_frequency_and_duty_cycle(self):
        path = self.put("clk.ibs", ibs_text(
            component="CLK_ONE",
            pins=[("1", "CLK", "OUT33"), ("2", "GND", "GND"), ("3", "VCC", "POWER")],
            models={"OUT33": _simple_model("Output")},
        ))
        comp = part(["CLK", "GND", "VCC"], ["output", "power_in", "power_in"])
        model = self.bind_ibis(comp, path, volts={"n2": 3.3}, states={"1": "clock"})
        self.assertEqual(model.issue, "")
        model.params["f_1"].value = 20e6  # 50 ns period
        model.params["d_1"].value = 0.25  # 12.5 ns high time
        extras = ["Vdd n2 0 3.3", "Vgnd n1 0 0", "Rload n0 0 10k"]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".tran 0.2n 150n 0 0.2n"))
        self.assertTrue(ok, log)
        rises = _all_crossings(vec["time"], vec["n0"], 1.65, rising=True)
        falls = _all_crossings(vec["time"], vec["n0"], 1.65, rising=False)
        self.assertGreaterEqual(len(rises), 2)
        period = rises[1] - rises[0]
        first_fall = next(t for t in falls if t > rises[0])
        duty = (first_fall - rises[0]) / period
        self.assertAlmostEqual(period, 50e-9, delta=2e-9)  # 0.2 ns step + ~0.4 ns edge
        self.assertAlmostEqual(duty, 0.25, delta=0.05)

    def test_a_clock_can_be_faster_than_the_tables_of_the_file(self):
        waves = [(rising, 50.0, v, 0.0, _edge_wave(rising, 50.0, v, steps=4000, slow=20e-9)) for rising in (True, False) for v in (0.0, 3.3)]
        path = self.put("fast.ibs", ibs_text(
            component="CLK_ONE",
            pins=[("1", "CLK", "OUT33"), ("2", "GND", "GND"), ("3", "VCC", "POWER")],
            models={"OUT33": dict(_default_models()["IO33"], model_type="Output", waves=waves)},
        ))
        comp = part(["CLK", "GND", "VCC"], ["output", "power_in", "power_in"])
        model = self.bind_ibis(comp, path, volts={"n2": 3.3}, states={"1": "clock"})
        self.assertEqual(model.issue, "")
        model.params["f_1"].value = 100e6  # an edge takes 1 ns, but its table has 23 ns, and the next edge comes after 5 ns
        extras = ["Vdd n2 0 3.3", "Vgnd n1 0 0", "Rload n0 0 1k"]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".tran 0.05n 60n 0 0.05n"))
        self.assertTrue(ok, log)
        rises = _all_crossings(vec["time"], vec["n0"], 1.65, rising=True)
        falls = _all_crossings(vec["time"], vec["n0"], 1.65, rising=False)
        self.assertGreaterEqual(len(rises), 5)
        for up, down, after in zip(rises, falls, rises[1:]):
            self.assertAlmostEqual(down - up, 5e-9, delta=0.1e-9)
            self.assertAlmostEqual(after - down, 5e-9, delta=0.1e-9)

    def _schmitt_setup(self, state=None):
        path = self.put("hc14.ibs", ibs_text(
            component="74HC14",
            pins=[("1", "A", "IN33"), ("2", "Y", "OUT33"), ("3", "GND", "GND"), ("4", "VCC", "POWER")],
            models={"IN33": _simple_model("Input", vinl=0.8, vinh=2.0), "OUT33": _simple_model("Output")},
        ))
        comp = part(["A", "Y", "GND", "VCC"], ["input", "output", "power_in", "power_in"])
        more = {"states": {"2": state}} if state else {}
        model = self.bind_ibis(comp, path, volts={"n3": 3.3}, **more)
        return comp, model

    def test_schmitt_trigger_notes_and_triangle_thresholds(self):
        comp, model = self._schmitt_setup()
        self.assertEqual(model.issue, "")
        self.assertIn("vt_up", model.params)
        self.assertIn("vt_down", model.params)
        # From chip._thresholds for Vinl=0.8, Vinh=2.0: width=1.2, up=0.8+0.6*1.2=1.52, down=0.8+0.2*1.2=1.04.
        self.assertAlmostEqual(model.params["vt_up"].value, 1.52, delta=1e-9)
        self.assertAlmostEqual(model.params["vt_down"].value, 1.04, delta=1e-9)
        self.assertTrue(any("VT_UP and VT_DOWN" in n for n in model.notes), model.notes)
        extras = [
            "Vdd n3 0 3.3", "Vgnd n2 0 0",
            "Vin n0 0 PWL(0 0 1u 3.3 2u 0)",  # slow triangle: 3.3 V/us
            "Rload n1 0 10k",
        ]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".tran 2n 2u 0 2n"))
        self.assertTrue(ok, log)
        t_up = _crossing(vec["time"], vec["n1"], 1.65, rising=False)
        t_dn = _crossing(vec["time"], vec["n1"], 1.65, rising=True)
        self.assertIsNotNone(t_up)
        self.assertIsNotNone(t_dn)
        v_up = _interp(list(zip(vec["time"], vec["n0"])), t_up)
        v_dn = _interp(list(zip(vec["time"], vec["n0"])), t_dn)
        # Requirement: switches within 20 mV of VT_UP and VT_DOWN on a slow triangle.
        self.assertAlmostEqual(v_up, 1.52, delta=0.020)
        self.assertAlmostEqual(v_dn, 1.04, delta=0.020)

    def test_rc_oscillator_op_and_period(self):
        comp, model = self._schmitt_setup(state="!A")
        self.assertEqual(model.issue, "")
        r_val, c_val, v_sup = 10e3, 1e-9, 3.3
        up, down = model.params["vt_up"].value, model.params["vt_down"].value
        expected_period = r_val * c_val * (math.log((v_sup - down) / (v_sup - up)) + math.log(up / down))
        extras = ["Vdd n3 0 %g" % v_sup, "Vgnd n2 0 0", "Rosc n1 n0 %g" % r_val, "Cosc n0 0 %g" % c_val]
        t0 = time.monotonic()
        _, op_log, op_ok = ngrun.run(self._gate_deck(comp, model, extras, ".op"))
        op_time = time.monotonic() - t0
        self.assertTrue(op_ok, op_log)
        self.assertLess(op_time, 5.0)
        vec, tr_log, tr_ok = ngrun.run(self._gate_deck(comp, model, extras + [".ic V(n0)=0"], ".tran 0.05u 30u 0 0.05u"))
        self.assertTrue(tr_ok, tr_log)
        rises = _all_crossings(vec["time"], vec["n1"], 1.65, rising=True, start=2e-6)
        self.assertGreaterEqual(len(rises), 2, "oscillator did not oscillate")
        period = rises[1] - rises[0]
        # Requirement: period agrees with RC*(ln((V-down)/(V-up))+ln(up/down)) within 10 %.
        self.assertAlmostEqual(period, expected_period, delta=0.10 * expected_period)

    def test_dc_sweep_of_schmitt_gate_switches_at_vt_up(self):
        comp, model = self._schmitt_setup()
        extras = ["Vdd n3 0 3.3", "Vgnd n2 0 0", "Vin n0 0 0", "Rload n1 0 10k"]
        vec, log, ok = ngrun.run(self._gate_deck(comp, model, extras, ".dc Vin 0 3.3 0.01"))
        self.assertTrue(ok, log)
        sw = _crossing(vec["v-sweep"], vec["n1"], 1.65, rising=False)
        self.assertIsNotNone(sw)
        # In DC analysis hysteresis is disabled so the input switches at VT_UP (softened by 8*width).
        self.assertAlmostEqual(sw, model.params["vt_up"].value, delta=0.05)

    def test_selector_follows_bench_voltage_and_user_choice_wins(self):
        path = self.put("sel.ibs", ibs_text(
            component="SEL_GATE",
            pins=[("1", "Y", "SEL"), ("2", "GND", "GND"), ("3", "VCC", "POWER")],
            selectors={"SEL": [("BUF_18", "1.8V output"), ("BUF_33", "3.3V output")]},
            models={"BUF_18": _simple_model("Output", vcc=1.8), "BUF_33": _simple_model("Output", vcc=3.3)},
        ))
        comp = part(["Y", "GND", "VCC"], ["output", "power_in", "power_in"])
        for volts, want in ((1.8, "BUF_18"), (3.3, "BUF_33")):
            with self.subTest(volts=volts):
                m = self.bind_ibis(comp, path, volts={"n2": volts}, states={"1": "high"})
                self.assertEqual(m.mapping["chip"]["rows"][0]["buffer"], want)
        # User's explicit "buffers" choice overrides the bench supply voltage.
        m_user = self.bind_ibis(comp, path, volts={"n2": 3.3}, states={"1": "high"}, buffers={"1": "BUF_18"})
        self.assertEqual(m_user.mapping["chip"]["rows"][0]["buffer"], "BUF_18")


    def test_the_corner_scales_the_currents_and_the_package(self):
        path = self.put("corner.ibs", ibs_text(component="DRIVER", package={"R_pkg": (5, 2, 10), "L_pkg": (0, 0, 0), "C_pkg": (0, 0, 0)}, pins=[("1", "Y", "IO33"), ("2", "GND", "GND"), ("3", "VCC", "POWER")]))
        comp = part(["Y", "GND", "VCC"], ["output", "power_in", "power_in"])
        for column, (corner, ohms) in enumerate((("typical", 5.0), ("slow", 10.0), ("fast", 2.0))):  # a slow chip has the largest package
            with self.subTest(corner):
                m = self.bind_ibis(comp, path, volts={"n2": 3.3}, states={"1": "high"}, corner=corner)
                self.assertEqual(m.issue, "")
                vec, log, ok = ngrun.run(self._gate_deck(comp, m, ["Vdd n2 0 3.3", "Vgnd n1 0 0", "Rload n0 0 50"], ".op"))
                self.assertTrue(ok, log)
                # The three columns of the tables are 1, 0.75 and 1.25 times the current. It passes two pins: VCC and Y. The thin tables can be 0.5 % off.
                around = 50.0 + 2 * ohms
                self.assertAlmostEqual(vec["n0"][0], _bisect_load("high", around, 0.0, column=column) * 50.0 / around, delta=0.015)

    def test_an_open_drain_output_only_pulls_down(self):
        drain = {k: v for k, v in _simple_model("Open_drain").items() if k != "pullup"}
        path = self.put("od.ibs", ibs_text(component="74LVC1G07", pins=[("2", "A", "IN33"), ("3", "GND", "GND"), ("4", "Y", "OD33"), ("5", "VCC", "POWER")],
                                           models={"IN33": _simple_model("Input"), "OD33": drain}))
        comp = part(["NC", "A", "GND", "Y", "VCC"], ["no_connect", "input", "power_in", "open_collector", "power_in"])
        m = self.bind_ibis(comp, path, volts={"n4": 3.3})
        self.assertEqual((m.issue, m.mapping["chip"]["rows"][1]["type"], m.mapping["chip"]["rows"][1]["state"]), ("", "open drain", "A"))
        for level, want in ((3.3, 1.65), (0.0, 0.0)):  # the resistor goes to 1.65 V, so that an output that drives high shows
            with self.subTest(level):
                vec, log, ok = ngrun.run(self._gate_deck(comp, m, ["Vdd n4 0 3.3", "Vgnd n2 0 0", "Va n1 0 %g" % level, "Vmid mid 0 1.65", "Rmid mid n3 10k"], ".op"))
                self.assertTrue(ok, log)
                self.assertAlmostEqual(vec["n3"][0], want, delta=0.01)  # low: 0.165 mA in about 22 ohm

    def test_each_output_has_its_own_supply(self):
        names = ["A1", "B1", "VCCA", "VCCB", "GND"]
        comp = part(names, ["bidirectional", "bidirectional", "power_in", "power_in", "power_in"])
        crossed = [("1", "G", "TWO", "G", "TWO"), ("2", "G", "ONE", "G", "ONE"), ("3", "NC", "ONE", "NC", "NC"), ("4", "NC", "TWO", "NC", "NC"), ("5", "G", "NC", "NC", "NC")]
        cases = [("the letter of the names", None, {}, (3.3, 5.0)), ("the choice of the user", None, {"1": "n3"}, (5.0, 5.0)), ("[Pin Mapping]", crossed, {}, (5.0, 3.3))]
        for label, mapping, supplies, want in cases:
            with self.subTest(label):
                rows = [(str(i), n, {"V": "POWER", "G": "GND"}.get(n[0], "IO33")) for i, n in enumerate(names, 1)]
                path = self.put("two-%d.ibs" % len(label), ibs_text(component="SHIFTER", pins=rows, pin_mapping=mapping, models={"IO33": _simple_model()}))
                m = self.bind_ibis(comp, path, volts={"n2": 3.3, "n3": 5.0}, states={"1": "high", "2": "high"}, supplies=supplies)
                self.assertEqual(m.issue, "")
                vec, log, ok = ngrun.run(self._gate_deck(comp, m, ["Va n2 0 3.3", "Vb n3 0 5", "Vgnd n4 0 0", "R1 n0 0 10k", "R2 n1 0 10k"], ".op"))
                self.assertTrue(ok, log)
                for node, volts in zip(("n0", "n1"), want):
                    self.assertAlmostEqual(vec[node][0], volts, delta=0.02)  # 0.5 mA in about 22 ohm


class Binding(Files):
    def test_the_best_chip_has_the_pins_of_the_part(self):
        second = "[Component] GATE_B\n[Pin] signal_name model_name\n1 NC NC\n2 A IN33\n3 GND GND\n4 Y OUT33\n5 VCC POWER\n"
        path = self.put("two.ibs", ibs_text(component="GATE_A", pins=[("1", "VCC", "POWER"), ("2", "A", "IN33"), ("3", "Y", "OUT33"), ("4", "GND", "GND")], extra_components=second,
                                            models={"IN33": _simple_model("Input"), "OUT33": _simple_model("Output")}))
        comp = part(["NC", "A", "GND", "Y", "VCC"], ["no_connect", "input", "power_in", "output", "power_in"])
        self.assertEqual(self.bind_ibis(comp, path).mapping["chip"]["name"], "GATE_B")
        self.assertEqual(self.bind_ibis(comp, path, name="GATE_A").mapping["chip"]["name"], "GATE_A")

    def test_the_list_marks_the_chips_whose_pins_fit_the_part(self):
        usual = ["2 A IN33", "3 GND GND", "4 Y OUT33", "5 VCC POWER"]
        others = {"USUAL": usual, "WITH_NC": ["1 NC NC"] + usual + ["6 NC NC"], "ONE_MORE": usual + ["6 B IN33"], "BALLS": ["A1 A IN33", "A2 GND GND", "B1 Y OUT33", "B2 VCC POWER"]}
        path = self.put("many.ibs", ibs_text(
            component="SIX", pins=[("1", "NC", "NC"), ("2", "A", "IN33"), ("3", "GND", "GND"), ("4", "Y", "OUT33"), ("5", "NC", "NC"), ("6", "VCC", "POWER")],
            extra_components="\n".join("[Component] %s\n[Pin] signal_name model_name\n%s" % (name, "\n".join(pins)) for name, pins in others.items()),
            models={"IN33": _simple_model("Input"), "OUT33": _simple_model("Output")},
        ))

        def marks(comp=None):
            return [(m["name"], m["best"]) for m in list_models(path, comp)]

        names, types = ["NC", "A", "GND", "Y", "VCC"], ["no_connect", "input", "power_in", "output", "power_in"]
        self.assertEqual(marks(part(names, types)), [("USUAL", True), ("WITH_NC", True), ("SIX", False), ("ONE_MORE", False), ("BALLS", False)])
        self.assertEqual(marks(), [("SIX", False), ("USUAL", False), ("WITH_NC", False), ("ONE_MORE", False), ("BALLS", False)])
        self.assertEqual({best for _, best in marks(part(["", ""]))}, {False})
        # The file has no thermal pad. That does not matter when the pad has the net of the ground pin.
        pad = part(names + ["EP"], types + ["passive"])
        self.assertIn(("USUAL", False), marks(pad))
        pad.pins["6"].net = pad.pins["3"].net
        self.assertIn(("USUAL", True), marks(pad))

    def _std_file(self, name="chip.ibs"):
        return self.put(name, ibs_text(
            component="SN74LVC1G08",
            pins=[("1", "A", "IN33"), ("2", "B", "IN33"), ("3", "GND", "GND"), ("4", "Y", "OUT33"), ("5", "VCC", "POWER")],
            models={"IN33": _simple_model("Input"), "OUT33": _simple_model("Output")},
        ))

    def test_part_whose_pin_numbers_fit(self):
        path = self._std_file()
        self.assertEqual(list_models(path), [{"name": "SN74LVC1G08", "kind": "chip", "mtype": "", "pins": ["A", "B", "GND", "Y", "VCC"], "best": False}])
        comp = part(["A", "B", "GND", "Y", "VCC"], ["input", "input", "power_in", "output", "power_in"])
        m = self.bind_ibis(comp, path, volts={"n4": 3.3})
        table = m.mapping["chip"]
        self.assertTrue(table["fits"])
        self.assertEqual(table["pins"], [])
        self.assertEqual(m.issue, "")

    def test_part_whose_numbers_do_not_fit_matches_by_name(self):
        path = self._std_file()
        # Swap VCC and A so pin numbers disagree on supply vs signal, but names match.
        comp = part(["VCC", "B", "GND", "Y", "A"], ["power_in", "input", "power_in", "output", "input"])
        m = self.bind_ibis(comp, path, volts={"n0": 3.3})
        table = m.mapping["chip"]
        self.assertFalse(table["fits"])
        self.assertEqual(table["pins"], [["1", "A"], ["2", "B"], ["3", "GND"], ["4", "Y"], ["5", "VCC"]])
        self.assertTrue(any("used their names" in n for n in m.notes), m.notes)
        # The user must compare all pins, so the table has the supplies too.
        self.assertEqual([(row["pin"], row["chip"], row["type"]) for row in table["rows"]], [("1", "5", "supply"), ("2", "2", "input"), ("3", "3", "ground"), ("4", "4", "output"), ("5", "1", "input")])
        rendered = "\n".join(self.render(comp, m))
        self.assertIn("n0", rendered)
        self.assertIn("n2", rendered)

    def test_a_file_without_supply_pins_uses_those_of_the_part(self):
        pins = [("1", "A", "IN33"), ("2", "B", "IN33"), ("3", "GND", "GND"), ("4", "Y", "OUT33"), ("5", "VCC", "POWER")]
        comp = part(["A", "B", "GND", "Y", "VCC"], ["input", "input", "power_in", "output", "power_in"])
        comp.pins["3"].net = "GND"
        made = {}
        for lost, text in [("", ""), ("3", "3 (GND)"), ("35", "3 (GND), 5 (VCC)")]:
            path = self.put("without_%s.ibs" % lost, ibs_text(component="SN74LVC1G08", pins=[p for p in pins if p[0] not in lost],
                                                              models={"IN33": _simple_model("Input"), "OUT33": _simple_model("Output")}))
            m = self.bind_ibis(comp, path, volts={"n4": 3.3})
            self.assertEqual((m.issue, list_models(path, comp)[0]["best"]), ("", True))
            self.assertEqual([n for n in m.notes if "leaves out" in n], ["The file leaves out these supply pins, so KiSpice uses the pins of the part: %s." % text] if lost else [])
            made[lost] = self.render(comp, m)
        self.assertEqual(made["3"], made[""])
        self.assertEqual(made["35"], made[""])
        table = self.bind_ibis(comp, path, volts={"n4": 3.3}, pins={"1": "1"}).mapping["chip"]
        self.assertEqual([(row["pin"], row["chip"], row["type"]) for row in table["rows"]], [("1", "1", "input"), ("2", "2", "input"), ("3", "", "ground"), ("4", "4", "output"), ("5", "", "supply")])

    def test_a_pin_without_data(self):
        path = self.put("part.ibs", ibs_text(component="SN74LVC1G08", pins=[("1", "A", "IN33"), ("2", "B", "LOST_IN"), ("3", "GND", "GND"), ("4", "Y", "LOST_OUT"), ("5", "VCC", "POWER")],
                                             models={"IN33": _simple_model("Input")}))
        m = self.bind_ibis(part(["A", "B", "GND", "Y", "VCC"], ["input", "input", "power_in", "output", "power_in"]), path)
        self.assertEqual(m.issue, "The file has no data for the pin 4 (Y): its model LOST_OUT is missing. The pin is open.")
        self.assertIn("The file has no data for the pin 2 (B): its model LOST_IN is missing. The pin is open.", m.notes)

    def test_the_user_chooses_the_pins_of_the_chip(self):
        path = self._std_file()
        comp = part(["IN+", "IN-", "", "OUT", "", "V+", "V-"], ["input", "input", "input", "output", "no_connect", "power_in", "power_in"])
        comp.pins["3"].net = "unconnected-(U1-Pad3)"
        shown = lambda m: [(row["pin"], row["chip"], row["type"]) for row in m.mapping["chip"]["rows"]]
        m = self.bind_ibis(comp, path)
        self.assertEqual(m.issue, "The file has no pin for 1 (IN+), 2 (IN-), 4 (OUT), 6 (V+), 7 (V-). Choose the pins of the chip in the table.")
        self.assertEqual(shown(m), [(n, "", "") for n in "12467"])
        # A choice stays in the table, so that the user can change it, also the choice of a supply pin.
        m = self.bind_ibis(comp, path, volts={"n5": 3.3}, pins={"1": "1", "6": "5", "7": "3"})
        self.assertEqual(m.issue, "The file has no pin for 2 (IN-), 4 (OUT). Choose the pins of the chip in the table.")
        self.assertEqual(shown(m), [("1", "1", "input"), ("2", "", ""), ("4", "", ""), ("6", "5", "supply"), ("7", "3", "ground")])
        m = self.bind_ibis(comp, path, volts={"n5": 3.3}, pins={"1": "1", "2": "2", "4": "4", "6": "5", "7": "3"})
        self.assertEqual((m.issue, len(shown(m)), len(m.mapping["chip"]["pins"])), ("", 5, 5))
        # The numbers fit, and one choice is of the user: the table still has the list of the pins.
        comp = part(["A", "B", "GND", "Y", "VCC"], ["input", "input", "power_in", "output", "power_in"])
        m = self.bind_ibis(comp, path, volts={"n4": 3.3}, pins={"1": "2", "2": "1"})
        self.assertEqual((shown(m)[:2], m.issue, len(m.mapping["chip"]["pins"])), ([("1", "2", "input"), ("2", "1", "input")], "", 5))
        # Now A is a name of the pin 1 and of the pin 2. The logic of KiSpice has the names of the chip, and the user must write a number.
        self.assertEqual(m.mapping["chip"]["rows"][3]["state"], "A&B")
        m = self.bind_ibis(comp, path, volts={"n4": 3.3}, pins={"1": "2", "2": "1"}, states={"4": "!A"})
        self.assertEqual((m.issue, m.is_open), ("More than one pin has the name A: write its number.", False))

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_output_with_unknown_state_sets_issue_and_still_runs(self):
        path = self.put("unk.ibs", ibs_text(
            component="MY_ASIC",
            pins=[("1", "OUT1", "OUT33"), ("2", "GND", "GND"), ("3", "VCC", "POWER")],
            models={"OUT33": _simple_model("Output")},
        ))
        comp = part(["OUT1", "GND", "VCC"], ["output", "power_in", "power_in"])
        m = self.bind_ibis(comp, path, volts={"n2": 3.3})
        self.assertIn("Set the state of these outputs", m.issue)
        self.assertFalse(m.is_open)
        deck = "\n".join(["* unknown state"] + self.render(comp, m) + ["Vdd n2 0 3.3", "Vgnd n1 0 0", "Rload n0 0 10k", ".op", ".end"])
        vec, log, ok = ngrun.run(deck)
        self.assertTrue(ok, log)
        self.assertLess(vec["n0"][0], 0.1)  # defaults to driving low so the circuit still runs

    def test_model_reports_clocks_outputs_and_chip_rows(self):
        path = self.put("meta.ibs", ibs_text(
            component="CLK_CHIP",
            pins=[("1", "IN1", "IN33"), ("2", "CLK", "OUT33"), ("3", "OUT", "OUT33"), ("4", "GND", "GND"), ("5", "VCC", "POWER")],
            models={"IN33": _simple_model("Input"), "OUT33": _simple_model("Output")},
        ))
        comp = part(["IN1", "CLK", "OUT", "GND", "VCC"], ["input", "output", "output", "power_in", "power_in"])
        m = self.bind_ibis(comp, path, volts={"n4": 3.3}, states={"2": "clock", "3": "!IN1"})
        self.assertEqual(m.issue, "")
        self.assertEqual(m.clocks, ("f_2",))
        self.assertEqual(m.outputs, ("2", "3"))
        rows = {r["pin"]: r for r in m.mapping["chip"]["rows"]}
        self.assertEqual(set(rows), {"1", "2", "3"})
        self.assertEqual((rows["1"]["drives"], rows["1"]["state"]), (False, ""))
        self.assertEqual((rows["2"]["drives"], rows["2"]["state"]), (True, "clock"))
        self.assertEqual((rows["3"]["drives"], rows["3"]["state"]), (True, "!IN1"))

    def test_binding_errors_explain_what_is_wrong(self):
        path = self.put("errs.ibs", ibs_text(
            component="ERR_CHIP",
            pins=[
                ("1", "A", "IN33"), ("2", "Y1", "OUT33"), ("3", "Y2", "OUT33"),
                ("4", "S", "SEL"), ("5", "GND", "GND"), ("6", "VCC", "POWER"),
            ],
            selectors={"SEL": [("BUF_33", "3.3V"), ("BUF_18", "1.8V")]},
            models={"IN33": _simple_model("Input"), "OUT33": _simple_model("Output"),
                    "BUF_33": _simple_model("Output", 3.3), "BUF_18": _simple_model("Output", 1.8)},
        ))
        comp = part(["A", "Y1", "Y2", "S", "GND", "VCC"], ["input", "output", "output", "output", "power_in", "power_in"])
        for label, opts, needle in (("wrong chip", dict(name="NO_SUCH"), "has no chip 'NO_SUCH'"), ("wrong corner", dict(corner="turbo"), "must be one of: typical, slow, fast")):
            with self.subTest(label):
                m = self.bind_ibis(comp, path, volts={"n5": 3.3}, **opts)
                self.assertTrue(m.is_open)
                self.assertIn(needle, m.issue)
        # A wrong setting of a pin is left out, and the table keeps the text of the user with the reason.
        cases = [
            ("unknown pin in logic", dict(states={"2": "!NO_PIN", "3": "low", "4": "low"}), "no connected signal pin NO_PIN", "2", "!NO_PIN"),
            ("pins depend on each other", dict(states={"2": "!Y2", "3": "!Y1", "4": "low"}), "depend on each other: 2 (Y1), 3 (Y2).", "2", "!Y2"),
            ("a pin depends on itself", dict(states={"2": "!Y1", "3": "low", "4": "low"}), "The state of the pin 2 (Y1) depends on itself.", "2", "!Y1"),
            ("input gets a state", dict(states={"1": "high", "2": "low", "3": "low", "4": "low"}), "cannot drive", "1", "high"),
            ("opposite without a pair", dict(states={"2": "opposite", "3": "low", "4": "low"}), "not the second pin of a differential pair", "2", "opposite"),
            ("unknown pin of the part", dict(states={"9": "high", "2": "low", "3": "low", "4": "low"}), "The part has no pin 9.", "", ""),
            ("missing buffer name", dict(states={"2": "low", "3": "low", "4": "low"}, buffers={"4": "BUF_99"}), "has no buffer 'BUF_99'", "", ""),
            ("supply net not a supply", dict(states={"2": "low", "3": "low", "4": "low"}, supplies={"4": "n0"}), "not on a supply pin", "", ""),
        ]
        for label, opts, needle, pin, text in cases:
            with self.subTest(label):
                m = self.bind_ibis(comp, path, volts={"n5": 3.3}, **opts)
                self.assertFalse(m.is_open)
                self.assertIn(needle, m.issue)
                self.assertEqual([(r["pin"], r["state"], r["wrong"]) for r in m.mapping["chip"]["rows"] if r["wrong"]], [(pin, text, m.issue)] if pin else [])
                self.assertEqual(m.outputs, ("2", "3", "4"))

    def test_read_model_refuses_an_ibis_file(self):
        path = self._std_file()
        with self.assertRaisesRegex(LookupError, "does not make a symbol from the IBIS file"):
            read_model(path, "")


KICADS_OWN = """(kicad_sch (version 20250114) (generator "eeschema") (uuid "11111111-0000-4000-8000-000000000001") (paper "A4")
  (lib_symbols
    (symbol "IB" (symbol "IB_1_1"
      (pin power_in line (at 0 -5.08 90) (length 0) (name "GND") (number "1")) (pin bidirectional line (at 0 5.08 270) (length 0) (name "IN/OUT") (number "2"))))
    (symbol "R" (symbol "R_1_1"
      (pin passive line (at 0 -5.08 90) (length 0) (name "") (number "1")) (pin passive line (at 0 5.08 270) (length 0) (name "") (number "2")))))
%s
  (sheet_instances (path "/" (page "1"))))
"""


@unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
class KiCadsOwn(Files):
    """KiCad makes a circuit from one pin of an IBIS file. It keeps these circuits in a folder that all projects share, with the names of the parts."""

    def write_project(self, name, c_comp):
        folder = self.folder / name
        folder.mkdir()
        driver = {"Sim.Library": "${KIPRJMOD}/chip.ibs", "Sim.Name": "TEST_CHIP", "Sim.Device": "IBIS", "Sim.Type": "RECTDRIVER", "Sim.Pins": "1=GND 2=IN/OUT",
                  "Sim.Ibis.Pin": "1", "Sim.Ibis.Model": "IO33", "Sim.Params": "ton=10n toff=10n td=1n n=5"}
        parts = [("IB", "U1", "driver", ("GND", "OUT"), driver), ("IB", "U2", "input", ("GND", "FAR"), dict(driver, **{"Sim.Type": "DEVICE", "Sim.Params": ""})),
                 ("R", "R1", "33", ("OUT", "FAR"), {}), ("R", "R2", "1k", ("FAR", "GND"), {})]
        lines = []
        for i, (symbol, ref, value, nets, fields) in enumerate(parts, 1):
            texts = "".join(' (property "%s" "%s")' % pair for pair in [("Reference", ref), ("Value", value)] + list(fields.items()))
            lines.append('  (symbol (lib_id "%s") (at %d 50 0) (unit 1) (uuid "%d0000000-0000-4000-8000-000000000001")%s' % (symbol, 40 * i, i, texts))
            lines.append('    (instances (project "own" (path "/11111111-0000-4000-8000-000000000001" (reference "%s") (unit 1)))))' % ref)
            lines += ['  (global_label "%s" (at %d %s 0) (uuid "%d0000000-0000-4000-8000-00000000001%d"))' % (net, 40 * i, y, i, k) for k, (net, y) in enumerate(zip(nets, ("55.08", "44.92")))]
        (folder / "own.kicad_sch").write_text(KICADS_OWN % "\n".join(lines), encoding="utf-8")
        (folder / "own.kicad_pro").write_text("{}", encoding="utf-8")
        self.write_chip(folder, c_comp)
        return folder

    def write_chip(self, folder, c_comp):
        (folder / "chip.ibs").write_text(ibs_text(pins=[("1", "DQ", "IO33")], package=self.package, models={"IO33": dict(_simple_model(), c_comp=c_comp)}), encoding="utf-8")

    package = {"R_pkg": (0.1, None, None), "L_pkg": (2e-9, None, None), "C_pkg": (5e-13, None, None)}

    def test_projects_do_not_share_the_models(self):
        folders = {"2.000000e-12": self.write_project("a", "2pF NA NA"), "7.000000e-12": self.write_project("b", "7pF NA NA")}
        for farad, project in [(farad, Project(folder)) for farad, folder in folders.items()]:  # KiCad has made both before the first look
            self.assertEqual([(project.models[ref].origin, project.models[ref].issue) for ref in ("U1", "U2")], [("kicad", "")] * 2, project.notes)
            self.assertEqual(project.netlist.includes, [])
            self.assertEqual([line.split()[-1] for line in project.netlist.models if line.startswith("CCPOMP")], [farad] * 2)

    def test_it_runs_and_follows_a_change_of_the_file(self):
        folder = self.write_project("a", "2pF NA NA")
        session = Session(Project(folder), watch=False)
        self.addCleanup(session.close)
        sim = Simulator()
        self.addCleanup(sim.close)
        result = sim.run(session.project, {"type": "tran", "stop": "90n"})
        self.addCleanup(result.run.close)
        self.assertTrue(result.ok, result.run.messages())
        self.assertAlmostEqual(result.value("freq(V(FAR))") / 50e6, 1.0, delta=0.02)
        self.assertGreater(result.value("max(V(FAR))"), 2.8)
        self.assertLess(result.value("min(V(FAR))"), 0.2)
        self.write_chip(folder, "7pF NA NA")
        for _ in range(3):
            session.check_files()
        self.assertIn("The file chip.ibs changed. KiSpice read the circuit again.", [m["text"] for m in session.messages])
        self.assertIn("CCPOMP DIE0 GND 7.000000e-12", session.project.netlist.models)

    def test_the_reason_when_kicad_refuses_a_file(self):
        self.package = None  # KiCad wants the three values
        notes = " ".join(Project(self.write_project("a", "2pF NA NA")).notes)
        self.assertIn("KiCad cannot write the SPICE netlist", notes)
        self.assertIn("R_pkg", notes)

    def test_the_command_run_tells_that_a_part_has_no_model(self):
        self.package = None
        folder = self.write_project("a", "2pF NA NA")
        for more in ([], ["--json"]):
            done = subprocess.run([sys.executable, "-m", "kispice", "run", str(folder), "--tran", "20n", "--measure", "max(V(FAR))"] + more, cwd=str(Path(__file__).resolve().parents[1]),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            told = " ".join(w["text"] for w in json.loads(done.stdout)["warnings"]) if more else done.stderr
            self.assertIn("R_pkg", told)
            self.assertIn("U1: KiSpice has no model for this part. Its pins are open.", told)


if __name__ == "__main__":
    unittest.main()
