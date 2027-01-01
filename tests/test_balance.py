"""Tests for kispice.sim.balance and kispice.features.balance."""

from __future__ import annotations

import math
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice import bench as benchmod
from kispice.__main__ import parser
from kispice.expr import ExprError
from kispice.kicad.design import Component, Design, Pin
from kispice.kicad.spicefile import KicadNetlist
from kispice.ngspice.deck import Builder
from kispice.parts.attach import LtspiceLibrary, bind
from kispice.parts.model import Model, Param
from kispice.sim.analysis import NotMeasured, Simulator, operating_point
from kispice.sim import balance, heat
from kispice.sim.balance import power_balance
from tests import ngrun


def _wire_nets(design: Design) -> None:
    design.nets = {}
    for comp in design.components.values():
        for pin in comp.pins.values():
            if pin.net:
                design.nets.setdefault(pin.net, []).append(pin)


def _res(ref: str, ohms: float) -> Model:
    m = Model(ref, "R", "ideal", two_pin=True, pins=("1", "2"))
    m.params["R"] = Param(ohms, "ohm", 1.0, 1e9, True, "R")
    m.write = lambda w, mm: w.add("R", "", "%s %s %s" % (w.node("1"), w.node("2"), ohms))
    return m


def _cap(ref: str, farads: float) -> Model:
    m = Model(ref, "C", "ideal", two_pin=True, capacitor=True, pins=("1", "2"))
    m.params["C"] = Param(farads, "F", 1e-15, 1.0, True, "C")
    m.write = lambda w, mm: w.add("C", "", "%s %s %s" % (w.node("1"), w.node("2"), farads))
    return m


def _fake_project(design: Design, models: dict, b: dict) -> SimpleNamespace:
    proj = SimpleNamespace(
        design=design,
        models=models,
        bench=b,
        netlist=KicadNetlist(),
        library=[],
        folder=Path("."),
        lock=threading.RLock(),
        _setting=lambda bench: None,
        choose_models=lambda bench: models,
    )

    def make_deck(analysis=None, sense=None, changes=None, float_test=False, options="", bench=None, models=None,
                  lifted=(), bridges=(), probe=None, heat=None):
        used_b = bench or proj.bench
        used_m = models or proj.models
        what = benchmod.normalize({"analysis": dict(analysis or used_b["analysis"])})["analysis"]
        return Builder(proj.design, used_m, used_b, proj.netlist, proj.library, proj.folder, lifted, bridges, None, heat).build(what, sense, float_test, options, probe)

    proj.deck = make_deck
    return proj


class StorageNoteTest(unittest.TestCase):
    def test_opposite_storage_changes_do_not_cancel_the_note(self) -> None:
        watts = {"PSU1": 9.0, "LOAD1": 8.75, "L1": 0.5, "C1": -0.25}
        result = SimpleNamespace(
            kind="tran",
            deck=SimpleNamespace(sense=None, supplies=["PSU1"], loads=["LOAD1"]),
            design=SimpleNamespace(components={"L1": Component("L1", "10u"), "C1": Component("C1", "100u")}),
            models={ref: Model(ref, ref[0], "ideal", write=lambda w, m: None) for ref in ("L1", "C1")},
            axis=lambda: ("time", [0.0, 1e-3]),
            _power=watts.__getitem__,
        )
        stored = {"L1": 0.338, "C1": -0.355}
        with mock.patch.object(balance, "_stored", side_effect=lambda run, ref, *args: stored[ref]):
            answer = power_balance(result)
        self.assertEqual(answer.notes, ["Stored energy changed; use a settled window covering whole cycles before treating these powers as losses. "
                                        "Largest change: C1 (-0.355 W)."])
        self.assertEqual({p["ref"]: p["watts"] for p in answer.parts}, {"L1": 0.5, "C1": -0.25})
        self.assertEqual((answer.input, answer.loads, answer.losses, answer.error), (9.0, 8.75, 0.25, 0.0))
        self.assertAlmostEqual(answer.efficiency, 8.75 / 9.0)

        watts["LOAD1"] = 9.9  # the coil and the capacitor gave energy back: more came out than went in
        with mock.patch.object(balance, "_stored", side_effect=lambda run, ref, *args: stored[ref]):
            answer = power_balance(result, ["LOAD1", "X9"])
        self.assertIsNone(answer.efficiency)
        self.assertTrue(any("--from" in n for n in answer.notes), answer.notes)
        self.assertTrue(any(n.startswith("LOAD1 is a load of the bench.") for n in answer.notes), answer.notes)
        self.assertTrue(any(n.startswith("X9 is no part") for n in answer.notes), answer.notes)
        self.assertFalse(any(n.startswith("LOAD1 is no part") for n in answer.notes), answer.notes)


@unittest.skipUnless(ngrun.available(), "ngspice is not installed")
class BalanceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = Simulator()
        self.addCleanup(self.sim.close)

    def test_divider_at_5v_and_unknown_part(self) -> None:
        design = Design("div")
        r1 = Component("R1", "1k", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="VIN"), "2": Pin("R1", "2", "2", net="MID")}
        r2 = Component("R2", "4k", part="R")
        r2.pins = {"1": Pin("R2", "1", "1", net="MID"), "2": Pin("R2", "2", "2", net="GND")}
        u9 = Component("U9", "MYSTERY", part="MYSTERY")
        u9.pins = {"1": Pin("U9", "1", "1", net="MID"), "2": Pin("U9", "2", "2", net="GND")}
        design.components = {"R1": r1, "R2": r2, "U9": u9}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "VIN", "volts": 5.0, "rout": 1e-6}]})
        m_open = Model("U9", "unknown", "open", pins=("1", "2"))
        proj = _fake_project(design, {"R1": _res("R1", 1000.0), "R2": _res("R2", 4000.0), "U9": m_open}, b)

        point = operating_point(self.sim, proj)
        bal = power_balance(point.result, load_refs=["R2"])
        expected_in = 5.0 ** 2 / 5000.0
        self.assertLess(abs(bal.input - expected_in) / expected_in, 0.001)
        self.assertLess(abs(bal.error) / bal.input, 0.001)
        self.assertEqual(bal.parts[0]["ref"], "R2")
        self.assertAlmostEqual(bal.efficiency, 0.8, delta=0.001)
        self.assertEqual(bal.unknown, ["U9"])
        no_load = power_balance(point.result, load_refs=["U9"])
        self.assertIsNone(no_load.efficiency)
        self.assertTrue(any("U9" in note for note in no_load.notes))
        self.assertTrue(any("No load is known" in note and "Tick the parts that count as loads." in note for note in no_load.notes))
        m_open.kind = "connector"
        self.assertEqual(power_balance(point.result).unknown, [])

    def test_a_source_of_the_schematic_gives_the_input(self) -> None:
        design = Design("src")
        v1 = Component("V1", "10", part="V")
        v1.pins = {"1": Pin("V1", "1", "1", net="A"), "2": Pin("V1", "2", "2", net="GND")}
        r1 = Component("R1", "100", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="A"), "2": Pin("R1", "2", "2", net="GND")}
        design.components = {"V1": v1, "R1": r1}
        _wire_nets(design)
        design.set_ground("GND")
        source = Model("V1", "kicad", "kicad", two_pin=True, pins=("1", "2"), element="V")
        source.write = lambda w, mm: w.add("V", "", "%s %s DC 10" % (w.node("1"), w.node("2")))
        proj = _fake_project(design, {"V1": source, "R1": _res("R1", 100.0)}, benchmod.normalize({}))
        bal = power_balance(operating_point(self.sim, proj).result, load_refs=["R1"])
        self.assertAlmostEqual(bal.input, 1.0, delta=1e-3)
        self.assertAlmostEqual(bal.efficiency, 1.0, delta=1e-3)
        self.assertEqual([s["id"] for s in bal.supplies], ["V1"])

    def test_linear_regulator_efficiency(self) -> None:
        design = Design("ldo")
        u1 = Component("U1", "LDO3V3", part="LDO")
        u1.pins = {
            "1": Pin("U1", "1", "IN", net="VIN"),
            "2": Pin("U1", "2", "GND", net="GND"),
            "3": Pin("U1", "3", "OUT", net="VOUT"),
        }
        design.components = {"U1": u1}
        _wire_nets(design)
        design.set_ground("GND")
        m_ldo = Model("U1", "regulator", "generic", pins=("1", "2", "3"))

        def write_ldo(w, mm):
            i_pin, g_pin, o_pin = w.node("1"), w.node("2"), w.node("3")
            w.add("V", "reg", "%s %s 3.3" % (o_pin, g_pin))
            w.add("B", "pass", "%s %s I=-i(V_%s_reg)+1e-3" % (i_pin, g_pin, w.tag))

        m_ldo.write = write_ldo
        b = benchmod.normalize({
            "sources": [{"id": "PSU1", "type": "psu", "plus": "VIN", "volts": 5.0, "rout": 1e-6}],
            "loads": [{"id": "LOAD1", "type": "r", "plus": "VOUT", "ohms": 33.0}],
        })
        proj = _fake_project(design, {"U1": m_ldo}, b)
        point = operating_point(self.sim, proj)
        bal = power_balance(point.result)
        vin = point.voltages["VIN"]
        vout = point.voltages["VOUT"]
        iin = point.supplies["PSU1"]["amps"]
        iout = point.supplies["LOAD1"]["amps"]
        expected_eff = (vout * iout) / (vin * iin)
        self.assertLess(abs(bal.efficiency - expected_eff), 0.001)
        self.assertLess(abs(bal.error) / bal.input, 0.001)

    def test_transient_sine_and_resistor(self) -> None:
        design = Design("sine")
        r1 = Component("R1", "100", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="GND")}
        design.components = {"R1": r1}
        _wire_nets(design)
        design.nets["GND"] = []
        design.set_ground("GND")
        b = benchmod.normalize({
            "sources": [{"id": "SIG1", "type": "generator", "plus": "IN", "shape": "sine", "offset": 0, "amplitude": 2.0, "frequency": 1000.0, "rout": 1e-6}],
        })
        proj = _fake_project(design, {"R1": _res("R1", 100.0)}, b)
        res = self.sim.run(proj, {"type": "tran", "stop": "5m"})
        self.addCleanup(res.run.delete)
        bal = power_balance(res, load_refs=["R1"], low=0.001, high=0.005)
        expected = (2.0 / math.sqrt(2.0)) ** 2 / 100.0
        self.assertLess(abs(bal.input - expected) / expected, 0.01)
        self.assertLess(abs(bal.error) / bal.input, 0.01)
        self.assertAlmostEqual(bal.efficiency, 1.0, delta=0.005)
        self.assertEqual(power_balance(res, low=0.005, high=0.001).window, bal.window)
        for low, high in ((0.006, None), (1.0, 0.0), (0.002, 0.002)):
            with self.assertRaisesRegex(ExprError, "outside the run"):
                power_balance(res, low=low, high=high)

    def test_transient_energy_storage_note(self) -> None:
        from kispice.expr import Wave

        design = Design("rc")
        r1 = Component("R1", "1k", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="MID")}
        c1 = Component("C1", "1u", part="C")
        c1.pins = {"1": Pin("C1", "1", "1", net="MID"), "2": Pin("C1", "2", "2", net="GND")}
        design.components = {"R1": r1, "C1": c1}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({
            "sources": [{"id": "SIG1", "type": "generator", "plus": "IN", "shape": "sine", "offset": 0, "amplitude": 5.0, "frequency": 1000.0, "rout": 1e-3}],
        })
        proj = _fake_project(design, {"R1": _res("R1", 1000.0), "C1": _cap("C1", 1e-6)}, b)
        res = self.sim.run(proj, {"type": "tran", "stop": "0.5m"})
        self.addCleanup(res.run.delete)
        bal = power_balance(res, low=0.0, high=0.00025)
        self.assertLess(abs(bal.error) / bal.input, 0.01)

        # Verify the > 2 % transient balance error note triggers when input != taken.
        fake_res = SimpleNamespace(
            kind="tran",
            models=proj.models,
            design=design,
            deck=SimpleNamespace(supplies={"SIG1": ("v_s_sig1#branch", "IN", "GND")}, loads=[], sense=None, currents={}),
            axis=lambda: ("time", [0.0, 1e-3]),
            _power=lambda name: Wave([0.0, 1e-3], [1.0, 1.0], "time") if name == "SIG1" else Wave([0.0, 1e-3], [0.4, 0.4], "time"),
        )
        bal_err = power_balance(fake_res)
        self.assertGreater(abs(bal_err.error), 0.02 * bal_err.input)
        self.assertTrue(any("2 %" in note for note in bal_err.notes))

    def test_note_when_the_circuit_is_not_settled(self) -> None:
        design = Design("settle")
        r1, c1 = Component("R1", "100", part="R"), Component("C1", "1u", part="C")
        r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="OUT")}
        c1.pins = {"1": Pin("C1", "1", "1", net="OUT"), "2": Pin("C1", "2", "2", net="GND")}
        design.components = {"R1": r1, "C1": c1}
        _wire_nets(design)
        design.set_ground("GND")
        bench = benchmod.normalize({"sources": [{"id": "SIG1", "type": "generator", "plus": "IN", "shape": "sine", "offset": 0, "amplitude": 5.0, "frequency": 1000.0, "rout": 1e-3}]})
        cap = _cap("C1", 1e-6)
        cap.params["ESR"] = Param(50.0, "ohm", 0.0, 1e3, True, "ESR")
        cap.write = lambda w, mm: (w.add("C", "", "%s esr 1u" % w.node("1")), w.add("R", "e", "esr %s 50" % w.node("2")))

        def note(run, low, high):
            answer = power_balance(run, low=low, high=high)
            self.assertLess(abs(answer.error), 1e-3 * max(answer.input, answer.loads))
            return " ".join(n for n in answer.notes if n.startswith("Stored energy changed;"))

        for name in ("ESR", "ESR and Rpar", "file"):  # a model of the user has another kind and no parameters
            if name == "ESR and Rpar":
                cap.params["Rpar"] = Param(1e6, "ohm", 0.0, 1e12, True, "Rpar")
            elif name == "file":
                cap.kind, cap.params, cap.capacitor = "file", {}, False
            with self.subTest(model=name):
                run = self.sim.run(_fake_project(design, {"R1": _res("R1", 100.0), "C1": cap}, bench), {"type": "tran", "stop": "4m", "step": "2u"})
                self.addCleanup(run.run.delete)
                self.assertIn("Largest change: C1 (+", note(run, 0.0, 0.25e-3))
                self.assertIn("Largest change: C1 (-", note(run, 3.4e-3, 3.5e-3))
                # Whole periods of the settled circuit: the capacitor takes a third of the input, all of it in its ESR.
                self.assertEqual(note(run, 2e-3, 4e-3), "")
                parts = {p["ref"]: p["watts"] for p in power_balance(run, low=2e-3, high=4e-3).parts}
                self.assertAlmostEqual(parts["C1"] / parts["R1"], 0.5, delta=0.01)
                self._check_store(run, "C1", 50.0, 0.4 if name == "file" else 0.05)  # the ESR of a file is not known, and it is large here
                with self.assertRaisesRegex(ExprError, "end of the run"):
                    power_balance(run, low=run.axis()[1][-1] + 1e-15)

        # The same with a coil. Its model has a resistance, or it is a plain line of the schematic.
        for name, ohms in (("DCR", 20.0), ("plain", 0.0)):
            coil = Model("C1", "L" if ohms else "kicad", "ideal", two_pin=True, pins=("1", "2"), element="" if ohms else "L")
            if ohms:
                coil.params = {"L": Param(10e-3, "H", 1e-12, 1.0, True, "L"), "DCR": Param(ohms, "ohm", 0.0, 1e3, True, "DCR")}
                coil.write = lambda w, mm: (w.add("L", "", "%s dcr 10m" % w.node("1")), w.add("R", "e", "dcr %s 20" % w.node("2")))
            else:
                coil.write = lambda w, mm: w.add("L", "", "%s %s 10m" % (w.node("1"), w.node("2")))
            with self.subTest(coil=name), mock.patch.object(Component, "prefix", "L"):
                run = self.sim.run(_fake_project(design, {"R1": _res("R1", 100.0), "C1": coil}, bench), {"type": "tran", "stop": "4m", "step": "2u"})
                self.addCleanup(run.run.delete)
                self.assertIn("Largest change: C1 (+", note(run, 0.0, 0.25e-3))
                self.assertEqual(note(run, 2e-3, 4e-3), "")
                self._check_store(run, "C1", ohms)

    def test_a_leak_is_not_stored(self) -> None:
        """A capacitor with a leak on 10 V, and a part with the name C1 that is a resistor: nothing changes, so there is no note."""
        design = Design("leak")
        r1, c1 = Component("R1", "100", part="R"), Component("C1", "1u", part="C")
        for comp in (r1, c1):
            comp.pins = {"1": Pin(comp.ref, "1", "1", net="IN"), "2": Pin(comp.ref, "2", "2", net="GND")}
        design.components = {"R1": r1, "C1": c1}
        _wire_nets(design)
        design.set_ground("GND")
        bench = benchmod.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "IN", "volts": 10.0, "rout": 1e-3}]})
        leaky = _cap("C1", 1e-6)
        leaky.count = 2
        leaky.capacitor = False  # as a real part with a leak: the meter reads the C and the resistor
        leaky.params["Rpar"] = Param(2000.0, "ohm", 0.0, 1e12, True, "Rpar")
        leaky.write = lambda w, mm: (w.add("C", "", "%s %s 2u" % (w.node("1"), w.node("2"))), w.add("R", "rpar", "%s %s 1k" % (w.node("1"), w.node("2"))))
        for name, model in (("leak", leaky), ("resistor", _res("C1", 1000.0))):
            with self.subTest(name):
                run = self.sim.run(_fake_project(design, {"R1": _res("R1", 100.0), "C1": model}, bench), {"type": "tran", "stop": "1m", "step": "2u"})
                self.addCleanup(run.run.delete)
                answer = power_balance(run)
                self.assertAlmostEqual(answer.input, 1.1, delta=0.001)
                self.assertEqual([n for n in answer.notes if n.startswith("Stored energy changed;")], [])

    def _check_store(self, run, ref, ohms, share=0.05):
        """The stored power and the loss of the resistance are the whole power of the part."""
        for low, high in ((0.0, 0.25e-3), (3.4e-3, 3.5e-3), (0.0, 0.8e-3)):
            whole = balance._mean_value(run.trace("P(%s)" % ref), low, high)
            loss = ohms * heat._mean(run.trace("I(%s)" % ref), low, high, True)
            self.assertAlmostEqual(balance._stored(run, ref, whole, low, high), whole - loss, delta=share * abs(whole) + 1e-6)

    def test_charging_supply_and_low_power_efficiency(self) -> None:
        design = Design("chg")
        r1 = Component("R1", "10", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="A"), "2": Pin("R1", "2", "2", net="B")}
        design.components = {"R1": r1}
        _wire_nets(design)
        design.nets["GND"] = []
        design.set_ground("GND")
        b = benchmod.normalize({
            "sources": [
                {"id": "PSU1", "type": "psu", "plus": "A", "volts": 10.0, "rout": 1e-6},
                {"id": "BAT1", "type": "psu", "plus": "B", "volts": 5.0, "limit": 0, "rout": 1e-6},
            ],
        })
        proj = _fake_project(design, {"R1": _res("R1", 10.0)}, b)
        point = operating_point(self.sim, proj)
        bal = power_balance(point.result)
        self.assertTrue(any(s["id"] == "BAT1" and s["charging"] for s in bal.supplies))
        self.assertTrue(any("BAT1" in n and "load" in n for n in bal.notes))
        self.assertAlmostEqual(bal.efficiency, 0.5, delta=0.001)
        self.assertLess(abs(bal.error) / bal.input, 0.001)

        # A source that takes less than 1 uW is no load, so there is no efficiency.
        r2 = Component("R2", "1k", part="R")
        r2.pins = {"1": Pin("R2", "1", "1", net="A"), "2": Pin("R2", "2", "2", net="GND")}
        design.components["R2"] = r2
        _wire_nets(design)
        design.set_ground("GND")
        proj_leak = _fake_project(design, {"R1": _res("R1", 1e8), "R2": _res("R2", 1e3)}, b)
        bal_leak = power_balance(operating_point(self.sim, proj_leak).result)
        self.assertTrue(any(s["id"] == "BAT1" and s["charging"] for s in bal_leak.supplies))
        self.assertIsNone(bal_leak.efficiency)
        self.assertFalse(any("BAT1" in n for n in bal_leak.notes))
        del design.components["R2"]
        _wire_nets(design)
        design.nets["GND"] = []
        design.set_ground("GND")

        # Input below 1 uW -> efficiency is None.
        b_tiny = benchmod.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "A", "volts": 1e-4, "rout": 1e-6}]})
        proj_tiny = _fake_project(design, {"R1": _res("R1", 1e6)}, b_tiny)
        point_tiny = operating_point(self.sim, proj_tiny)
        bal_tiny = power_balance(point_tiny.result)
        self.assertLess(bal_tiny.input, 1e-6)
        self.assertIsNone(bal_tiny.efficiency)

    def test_a_changed_bench_does_not_change_an_old_run(self) -> None:
        design = Design("old")
        r1 = Component("R1", "1", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="OUT")}
        design.components = {"R1": r1}
        _wire_nets(design)
        design.nets["GND"] = []
        design.set_ground("GND")
        b = benchmod.normalize({
            "sources": [{"id": "PSU1", "type": "psu", "plus": "IN", "volts": 5.0, "rout": 1e-6}],
            "loads": [{"id": "LOAD1", "type": "r", "plus": "OUT", "ohms": 9.0}, {"id": "LOAD2", "type": "r", "plus": "OUT", "ohms": 9.0}],
        })
        proj = _fake_project(design, {"R1": _res("R1", 1.0)}, b)
        point = operating_point(self.sim, proj)
        before = power_balance(point.result).answer()
        self.assertAlmostEqual(before["efficiency"], 4.5 / 5.5, delta=0.001)
        b["loads"].pop()
        b["loads"][0]["on"] = False
        b["sources"].clear()
        self.assertEqual(power_balance(point.result).answer(), before)

    def test_a_block_with_two_pins_and_an_inner_ground(self) -> None:
        # 1 kohm from the first pin to the second, and 1 kohm from the second pin to ground inside the block: the two currents are not the same.
        design = Design("halver", nodes={"GND": "0", "IN": "in", "OUT": "out"}, ground="GND")
        for ref, nets in (("X1", ("IN", "OUT")), ("R1", ("OUT", "GND"))):
            design.components[ref] = Component(ref=ref, value="", pins={str(i): Pin(ref, str(i), "", "passive", net) for i, net in enumerate(nets, 1)})
        _wire_nets(design)
        text = ".subckt halver a b\nR1 a b 1k\nR2 b 0 1k\n.ends"
        models = {"X1": bind(design.components["X1"], {"type": "spice", "text": text}, Path("."), LtspiceLibrary()), "R1": _res("R1", 10e3)}
        self.assertTrue(models["X1"].two_pin and models["X1"].leaks)
        bench = benchmod.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "IN", "minus": "GND", "volts": 10.0, "rout": 0}]})
        proj = _fake_project(design, models, bench)
        point = operating_point(self.sim, proj)
        self.assertAlmostEqual(point.powers["X1"], 50.11e-3, delta=2e-5)
        for signals in (None, ["I(X1.2)", "P(X1)"], ["I(X1)", "P(X1)"]):
            run = self.sim.run(proj, {"type": "tran", "stop": "1m"}, signals)
            with self.subTest(signals=signals):
                self.assertAlmostEqual(run.trace("I(X1.2)").y[-1], -0.4762e-3, delta=1e-6)
                self.assertAlmostEqual(run.trace("I(X1)").y[-1], 5.2381e-3, delta=1e-6)
                self.assertAlmostEqual(run.trace("P(X1)").y[-1], 50.11e-3, delta=2e-5)
            run.run.delete()

    def test_a_large_circuit_needs_the_currents_of_all_parts(self) -> None:
        design = Design("large", nodes={"GND": "0", "IN": "in"}, ground="GND")
        models = {}
        for i in range(80):  # 160 pins: a run measures only what its traces need
            ref = "R%d" % (i + 1)
            design.components[ref] = Component(ref=ref, value="8k", pins={"1": Pin(ref, "1", "", "passive", "IN"), "2": Pin(ref, "2", "", "passive", "GND")})
            models[ref] = _res(ref, 8000.0)
        _wire_nets(design)
        bench = benchmod.normalize({"sources": [{"id": "PSU1", "type": "psu", "plus": "IN", "minus": "GND", "volts": 10.0, "rout": 0}], "probes": ["I(R1)"]})
        proj = _fake_project(design, models, bench)
        some = self.sim.run(proj, {"type": "tran", "stop": "1m"})
        self.assertAlmostEqual(some.trace("I(R1)").y[-1], 1.25e-3, delta=1e-6)
        with self.assertRaises(NotMeasured):
            power_balance(some)
        some.run.delete()
        whole = self.sim.run(proj, {"type": "tran", "stop": "1m"}, None)
        bal = power_balance(whole)
        whole.run.delete()
        self.assertAlmostEqual(bal.input, 1.0, delta=1e-3)
        self.assertEqual(len(bal.parts), 80)
        self.assertEqual(bal.unknown, [])

    def test_cli_parser(self) -> None:
        args = parser().parse_args(["power", "proj", "--tran", "5m", "--from", "1m", "--to", "5m", "--load", "R1", "--load", "R2", "--json"])
        self.assertEqual((args.work.__module__, args.tran, args.low, args.high, args.load, args.json),
                         ("kispice.features.balance", "5m", "1m", "5m", ["R1", "R2"], True))

    def test_power_help_mentions_solver_shunts(self) -> None:
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                parser().parse_args(["power", "--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("Error is unaccounted power. It can include 1 TΩ solver shunts that give nodes a DC path.", " ".join(buf.getvalue().split()))

    def test_meters_accounted_at_op(self) -> None:
        design = Design("low_iq")
        r1 = Component("R1", "1M", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="VBAT"), "2": Pin("R1", "2", "2", net="MID1")}
        r2 = Component("R2", "1M", part="R")
        r2.pins = {"1": Pin("R2", "1", "1", net="MID1"), "2": Pin("R2", "2", "2", net="GND")}
        r3 = Component("R3", "2M", part="R")
        r3.pins = {"1": Pin("R3", "1", "1", net="VBAT"), "2": Pin("R3", "2", "2", net="MID2")}
        r4 = Component("R4", "1M", part="R")
        r4.pins = {"1": Pin("R4", "1", "1", net="MID2"), "2": Pin("R4", "2", "2", net="GND")}
        design.components = {"R1": r1, "R2": r2, "R3": r3, "R4": r4}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({
            "sources": [{"id": "PSU1", "type": "psu", "plus": "VBAT", "volts": 3.0, "rout": 1e-6}],
            "instruments": [
                {"id": "M1", "type": "dmm", "plus": "MID1", "minus": "GND"},
                {"id": "M2", "type": "dmm", "plus": "MID2", "minus": "GND"},
            ],
        })
        proj = _fake_project(design, {r: _res(r, ohms) for r, ohms in (("R1", 1e6), ("R2", 1e6), ("R3", 2e6), ("R4", 1e6))}, b)
        point = operating_point(self.sim, proj)
        bal = power_balance(point.result, load_refs=["R2", "R4"])
        by_ref = {p["ref"]: p for p in bal.parts}
        self.assertIn("M1", by_ref)
        self.assertIn("M2", by_ref)
        self.assertFalse(by_ref["M1"]["load"])
        self.assertFalse(by_ref["M2"]["load"])
        expected_m1 = point.voltages["MID1"] ** 2 / 10e6
        expected_m2 = point.voltages["MID2"] ** 2 / 10e6
        self.assertAlmostEqual(by_ref["M1"]["watts"], expected_m1, delta=1e-12)
        self.assertAlmostEqual(by_ref["M2"]["watts"], expected_m2, delta=1e-12)
        self.assertLess(abs(bal.error), 1e-9)
        self.assertAlmostEqual(bal.losses, bal.input - bal.loads, delta=1e-15)

    def test_capacitive_probe_in_transient(self) -> None:
        design = Design("probe_tran")
        r1 = Component("R1", "100", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="OUT")}
        r2 = Component("R2", "1k", part="R")
        r2.pins = {"1": Pin("R2", "1", "1", net="OUT"), "2": Pin("R2", "2", "2", net="GND")}
        design.components = {"R1": r1, "R2": r2}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({
            "sources": [{"id": "SIG1", "type": "generator", "plus": "IN", "shape": "sine", "offset": 0, "amplitude": 5.0, "frequency": 250000.0, "rout": 1e-3}],
            "instruments": [
                {"id": "P1", "type": "scope1", "plus": "OUT", "minus": "GND"},
            ],
        })
        proj = _fake_project(design, {"R1": _res("R1", 100.0), "R2": _res("R2", 1000.0)}, b)
        res = self.sim.run(proj, {"type": "tran", "stop": "2u", "step": "10n"})
        self.addCleanup(res.run.delete)
        # Window 0 to 1 us: sine goes from 0 V to peak (~4.55 V), unequal endpoints
        bal = power_balance(res, load_refs=["R2"], low=0.0, high=1e-6)
        by_ref = {p["ref"]: p for p in bal.parts}
        self.assertIn("P1", by_ref)
        self.assertFalse(by_ref["P1"]["load"])
        # Compute expected mean(V^2/R) and C*(V_end^2 - V_start^2)/(2*dt)
        from kispice.expr import _window, integral
        part = _window(res.trace("V(OUT)"), 0.0, 1e-6)
        span = part.x[-1] - part.x[0]
        ys = [float(y) for y in part.y]
        exp_r = integral(part.x, [y * y for y in ys]) / (span * 1e6)
        exp_c = 0.5 * 100e-12 * (ys[-1] ** 2 - ys[0] ** 2) / span
        self.assertAlmostEqual(by_ref["P1"]["watts"], exp_r + exp_c, delta=1e-6)
        self.assertGreater(abs(exp_c), 1e-4)  # ensure capacitive term is non-trivial
        self.assertLess(abs(bal.error), 1e-3 * bal.input)
        self.assertAlmostEqual(bal.losses, bal.input - bal.loads, delta=1e-12)
        self.assertTrue(any("P1" in n and "Stored energy changed;" in n for n in bal.notes), bal.notes)

    def test_power_tran_preserves_saved_max_step(self) -> None:
        import contextlib
        import io
        from kispice.features import balance as balance_feature

        seen = []
        fake_answer = {"input": 1.0, "loads": 0.9, "losses": 0.1, "efficiency": 0.9, "error": 0.0, "parts": [], "unknown": [], "notes": []}

        def fake_run(proj, analysis, expressions):
            seen.append(dict(analysis))
            return SimpleNamespace(ok=True, run=SimpleNamespace(delete=lambda: None))

        fake_sim = SimpleNamespace(run=fake_run, close=lambda: None)
        proj_tran = SimpleNamespace(bench={"analysis": {"type": "tran", "stop": 1e-3, "max_step": 5e-9, "start": 0.0, "step": None, "uic": False, "startup": False}, "vars": []})
        proj_op = SimpleNamespace(bench={"analysis": {"type": "op"}, "vars": []})
        fake_bal = SimpleNamespace(answer=lambda: fake_answer)

        for proj, stop, expected in (
            (proj_tran, "1m", {"type": "tran", "stop": "1m", "max_step": 5e-9, "start": 0.0, "step": None, "uic": False, "startup": False}),
            (proj_tran, "2m", {"type": "tran", "stop": "2m", "max_step": 5e-9, "start": 0.0, "step": None, "uic": False, "startup": False}),
            (proj_op, "1m", {"type": "tran", "stop": "1m"}),
        ):
            seen.clear()
            args = parser().parse_args(["power", "proj", "--tran", stop])
            with mock.patch.object(balance_feature, "open_project", return_value=proj), mock.patch.object(
                balance_feature, "Simulator", return_value=fake_sim
            ), mock.patch.object(balance_feature, "power_balance", return_value=fake_bal), contextlib.redirect_stdout(io.StringIO()):
                balance_feature.power_cmd(args)
            self.assertEqual(seen, [expected])

    def test_power_cmd_tran_bench_note_and_window_refusal(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock
        from kispice.features import balance as bal_feat

        proj_tran = SimpleNamespace(bench=benchmod.normalize({"analysis": {"type": "tran", "stop": "1m"}}))
        proj_op = SimpleNamespace(bench=benchmod.normalize({"analysis": {"type": "op"}}))
        fake_answer = {"input": 1.0, "loads": 0.9, "losses": 0.1, "efficiency": 0.9, "error": 0.0, "parts": [], "unknown": [], "notes": []}
        fake_bal = SimpleNamespace(answer=lambda: dict(fake_answer, notes=[]))
        fake_point = SimpleNamespace(result=SimpleNamespace())
        fake_sim = SimpleNamespace(close=lambda: None)

        for flag in (["--from", "0.2m"], ["--to", "1m"]):
            args = parser().parse_args(["power", "proj"] + flag)
            with mock.patch.object(bal_feat, "open_project", return_value=proj_tran):
                with self.assertRaises(ValueError) as cm:
                    bal_feat.power_cmd(args)
            self.assertIn("--tran", str(cm.exception))

        args = parser().parse_args(["power", "proj"])
        err_tran, err_op = io.StringIO(), io.StringIO()
        with mock.patch.object(bal_feat, "Simulator", return_value=fake_sim), \
             mock.patch.object(bal_feat, "operating_point", return_value=fake_point), \
             mock.patch.object(bal_feat, "power_balance", return_value=fake_bal), \
             redirect_stdout(io.StringIO()):
            with mock.patch.object(bal_feat, "open_project", return_value=proj_tran), redirect_stderr(err_tran):
                bal_feat.power_cmd(args)
            with mock.patch.object(bal_feat, "open_project", return_value=proj_op), redirect_stderr(err_op):
                bal_feat.power_cmd(args)
        self.assertIn("DC operating point", err_tran.getvalue())
        self.assertIn("--tran", err_tran.getvalue())
        self.assertEqual(err_op.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
