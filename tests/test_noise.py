"""Tests for kispice.sim.noise and kispice.features.noise."""

from __future__ import annotations

import math
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from kispice import bench as benchmod
from kispice.__main__ import parser
from kispice.kicad.design import Component, Design, Pin
from kispice.kicad.spicefile import KicadNetlist
from kispice.ngspice.deck import DeckError
from kispice.parts.model import Block, Model, Param
from kispice.sim.analysis import Simulator, build_deck
from kispice.sim.noise import _whole_devices, noise, noise_csv
from tests import ngrun

K_B = 1.380649e-23


def _fake_project(design: Design, models: dict, b: dict) -> SimpleNamespace:
    return SimpleNamespace(
        design=design,
        models=models,
        bench=b,
        netlist=KicadNetlist(),
        library=[],
        folder=Path("."),
        lock=threading.RLock(),
        _setting=lambda bench: None,
    )


def _res_model(ref: str, ohms: float) -> Model:
    m = Model(ref, "R", "ideal", two_pin=True, pins=("1", "2"))
    m.params["R"] = Param(ohms, "ohm", 1.0, 1e9, True, "R")
    m.write = lambda w, mm: w.add("R", "", "%s %s %s" % (w.node("1"), w.node("2"), ohms))
    return m


def _cap_model(ref: str, farads: float) -> Model:
    m = Model(ref, "C", "ideal", two_pin=True, capacitor=True, pins=("1", "2"))
    m.params["C"] = Param(farads, "F", 1e-15, 1.0, True, "C")
    m.write = lambda w, mm: w.add("C", "", "%s %s %s" % (w.node("1"), w.node("2"), farads))
    return m


def _wire_nets(design: Design) -> None:
    design.nets = {}
    for comp in design.components.values():
        for pin in comp.pins.values():
            if pin.net:
                design.nets.setdefault(pin.net, []).append(pin)


@unittest.skipUnless(ngrun.available(), "ngspice is not installed")
class NoiseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.sim = Simulator()
        self.addCleanup(self.sim.close)

    def test_resistor_thermal_noise_density(self) -> None:
        ohms = 10000.0
        temp_c = 27.0
        design = Design("rnoise")
        r1 = Component("R1", "10k", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="OUT"), "2": Pin("R1", "2", "2", net="GND")}
        design.components["R1"] = r1
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({
            "temperature": temp_c,
            "sources": [{"id": "SIG1", "type": "generator", "plus": "OUT", "shape": "dc", "offset": 0, "rout": 1e9}],
        })
        proj = _fake_project(design, {"R1": _res_model("R1", ohms)}, b)
        res = noise(self.sim, proj, "OUT", "SIG1", 100.0, 100e3, 10)
        expected = math.sqrt(4.0 * K_B * (temp_c + 273.15) * ohms)
        for density in res.onoise:
            self.assertLess(abs(density - expected) / expected, 0.005)
        self.assertEqual(res.input_unit, "V/sqrt(Hz)")
        self.assertEqual(res.silent, [])
        # RMS sum of shares matches total within 1 %.
        rss = math.sqrt(sum(p["rms"] ** 2 for p in res.parts))
        self.assertLess(abs(rss - res.onoise_total) / res.onoise_total, 0.01)
        self.assertEqual(res.parts[0]["ref"], "R1")
        self.assertAlmostEqual(sum(p["share"] for p in res.parts), 1.0, delta=0.02)
        self.assertFalse(any(p["ref"].startswith("r__") for p in res.parts))

    def test_rc_lowpass_kt_over_c(self) -> None:
        ohms = 1000.0
        farads = 1e-6
        temp_c = 40.0
        design = Design("rcnoise")
        r1 = Component("R1", "1k", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="OUT")}
        c1 = Component("C1", "1u", part="C")
        c1.pins = {"1": Pin("C1", "1", "1", net="OUT"), "2": Pin("C1", "2", "2", net="GND")}
        design.components = {"R1": r1, "C1": c1}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({
            "temperature": temp_c,
            "sources": [{"id": "V1", "type": "generator", "plus": "IN", "shape": "dc", "offset": 0, "rout": 1e-3}],
        })
        proj = _fake_project(design, {"R1": _res_model("R1", ohms), "C1": _cap_model("C1", farads)}, b)
        res = noise(self.sim, proj, "OUT", "V1", 0.1, 10e6, 20)
        expected = math.sqrt(K_B * (temp_c + 273.15) / farads)
        self.assertLess(abs(res.onoise_total - expected) / expected, 0.02)
        rss = math.sqrt(sum(p["rms"] ** 2 for p in res.parts))
        self.assertLess(abs(rss - res.onoise_total) / res.onoise_total, 0.01)

    def test_noise_band_error_names_start_or_stop(self) -> None:
        from kispice.ngspice.deck import DeckError
        design = Design("badband")
        b = benchmod.normalize({})
        proj = _fake_project(design, {}, b)
        with self.assertRaises(DeckError) as cm:
            noise(self.sim, proj, "OUT", "V1", "abc", "100k")
        self.assertIn("start", str(cm.exception))
        self.assertIn("abc", str(cm.exception))
        with self.assertRaises(DeckError) as cm:
            noise(self.sim, proj, "OUT", "V1", "10", "xyz")
        self.assertIn("stop", str(cm.exception))
        self.assertIn("xyz", str(cm.exception))

    def test_a_part_with_the_name_of_a_noise_kind_keeps_its_share(self) -> None:
        design = Design("names")
        for ref in ("R1", "R1_TH"):
            comp = design.components[ref] = Component(ref, "10k", part="R")
            comp.pins = {"1": Pin(ref, "1", "1", net="OUT"), "2": Pin(ref, "2", "2", net="GND")}
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({"sources": [{"id": "SIG1", "type": "generator", "plus": "OUT", "shape": "dc", "offset": 0, "rout": 1e9}]})
        proj = _fake_project(design, {ref: _res_model(ref, 10000.0) for ref in design.components}, b)
        shares = {p["ref"]: p["share"] for p in noise(self.sim, proj, "OUT", "SIG1", 100.0, 100e3, 10).parts}
        self.assertAlmostEqual(shares["R1"], 0.5, delta=0.01)
        self.assertAlmostEqual(shares["R1_TH"], 0.5, delta=0.01)

    def test_subcircuit_mapping_and_current_source_and_silent(self) -> None:
        design = Design("subnoise")
        u1 = Component("U1", "SUBR", part="SUBR")
        u1.pins = {"1": Pin("U1", "1", "1", net="IN"), "2": Pin("U1", "2", "2", net="OUT"), "3": Pin("U1", "3", "3", net="GND")}
        u2 = Component("U2", "BUF", part="BUF")
        u2.pins = {"1": Pin("U2", "1", "1", net="OUT"), "2": Pin("U2", "2", "2", net="BUF"), "3": Pin("U2", "3", "3", net="GND")}
        i1 = Component("I1", "0", part="I")
        i1.pins = {"1": Pin("I1", "1", "1", net="IN"), "2": Pin("I1", "2", "2", net="GND")}
        design.components = {"U1": u1, "U2": u2, "I1": i1}
        _wire_nets(design)
        design.set_ground("GND")

        m_u1 = Model("U1", "ic", "user", pins=("1", "2", "3"))
        block = Block("subr_1", "subr", [".subckt subr a b g", "R_in a b 2k", "R_sh b g 10k", ".ends subr"])
        m_u1.write = lambda w, mm: w.add("X", "", "%s %s %s %s" % (w.node("1"), w.node("2"), w.node("3"), w.use(block)))

        m_u2 = Model("U2", "ic", "generic", pins=("1", "2", "3"))
        m_u2.write = lambda w, mm: w.add("B", "out", "%s %s V=V(%s,%s)" % (w.node("2"), w.node("3"), w.node("1"), w.node("3")))

        m_i1 = Model("I1", "I", "user", two_pin=True, pins=("1", "2"), element="I")
        m_i1.write = lambda w, mm: w.add("I", "", "%s %s DC 0" % (w.node("1"), w.node("2")))

        b = benchmod.normalize({"temperature": 27.0})
        proj = _fake_project(design, {"U1": m_u1, "U2": m_u2, "I1": m_i1}, b)
        res = noise(self.sim, proj, "BUF", "I1", 10.0, 100e3, 10)
        self.assertEqual(res.input_unit, "A/sqrt(Hz)")
        self.assertEqual(res.parts[0]["ref"], "U1")
        self.assertIn("U2", res.silent)
        self.assertNotIn("U1", res.silent)
        self.assertTrue(any("higher" in note for note in res.notes))
        m_u1.origin = "generic"  # the resistors of a generic IC are not the noise of the real part
        self.assertEqual(noise(self.sim, proj, "BUF", "I1", 10.0, 100e3, 10).silent, ["U1", "U2"])

    def test_rlc_noise_totals_match_analytic(self) -> None:
        # Series RLC with default points per decade (200): exact output RMS is sqrt(kT/C),
        # exact input RMS over [f_start, f_stop] is sqrt(4kTR*(f_stop - f_start)).
        temp_c = 27.0
        temp_k = temp_c + 273.15
        ind = 10e-3
        f0 = 10.23e3
        cap = 1.0 / ((2.0 * math.pi * f0) ** 2 * ind)
        f_start, f_stop = 10.0, 1e6
        expected_out = math.sqrt(K_B * temp_k / cap)
        for q, tol_out in ((0.7, 0.01), (5.0, 0.01), (20.0, 0.01), (100.0, 0.05)):
            ohms = (2.0 * math.pi * f0 * ind) / q
            design = Design("rlc")
            r1 = Component("R1", str(ohms), part="R")
            r1.pins = {"1": Pin("R1", "1", "1", net="IN"), "2": Pin("R1", "2", "2", net="N1")}
            l1 = Component("L1", str(ind), part="L")
            l1.pins = {"1": Pin("L1", "1", "1", net="N1"), "2": Pin("L1", "2", "2", net="OUT")}
            c1 = Component("C1", str(cap), part="C")
            c1.pins = {"1": Pin("C1", "1", "1", net="OUT"), "2": Pin("C1", "2", "2", net="GND")}
            design.components = {"R1": r1, "L1": l1, "C1": c1}
            _wire_nets(design)
            design.set_ground("GND")
            m_l = Model("L1", "L", "ideal", two_pin=True, pins=("1", "2"))
            m_l.write = lambda w, mm, val=ind: w.add("L", "", "%s %s %s" % (w.node("1"), w.node("2"), val))
            b = benchmod.normalize({
                "temperature": temp_c,
                "sources": [{"id": "V1", "type": "generator", "plus": "IN", "shape": "dc", "offset": 0, "rout": 1e-3}],
            })
            proj = _fake_project(design, {"R1": _res_model("R1", ohms), "L1": m_l, "C1": _cap_model("C1", cap)}, b)
            res = noise(self.sim, proj, "OUT", "V1", f_start, f_stop)
            expected_in = math.sqrt(4.0 * K_B * temp_k * ohms * (f_stop - f_start))
            self.assertLess(abs(res.onoise_total - expected_out) / expected_out, tol_out, "Q=%s output" % q)
            self.assertLess(abs(res.inoise_total - expected_in) / expected_in, 0.01, "Q=%s input" % q)
            rss = math.sqrt(sum(p["rms"] ** 2 for p in res.parts))
            self.assertLess(abs(rss - res.onoise_total) / res.onoise_total, 0.01, "Q=%s parts rss" % q)

    def test_shares_at_a_sharp_resonance_do_not_depend_on_the_points(self) -> None:
        """The noise of R1 has a sharp peak, the noise of R2 is flat: both need the same integration."""
        design = Design("rlc")
        r1, r2 = Component("R1", "6.4", part="R"), Component("R2", "200", part="R")
        l1, c1, c2 = Component("L1", "10m", part="L"), Component("C1", "24.2n", part="C"), Component("C2", "10p", part="C")
        for comp, a, b in ((r1, "IN", "N1"), (l1, "N1", "OUT"), (c1, "OUT", "GND"), (r2, "OUT", "FAR"), (c2, "FAR", "GND")):
            comp.pins = {"1": Pin(comp.ref, "1", "1", net=a), "2": Pin(comp.ref, "2", "2", net=b)}
            design.components[comp.ref] = comp
        _wire_nets(design)
        design.set_ground("GND")
        coil = Model("L1", "L", "ideal", two_pin=True, pins=("1", "2"))
        coil.write = lambda w, mm: w.add("L", "", "%s %s 10m" % (w.node("1"), w.node("2")))
        b = benchmod.normalize({"sources": [{"id": "V1", "type": "generator", "plus": "IN", "shape": "dc", "offset": 0, "rout": 1e-3}]})
        proj = _fake_project(design, {"R1": _res_model("R1", 6.4), "R2": _res_model("R2", 200.0), "L1": coil,
                                      "C1": _cap_model("C1", 24.2e-9), "C2": _cap_model("C2", 10e-12)}, b)
        few, coarse, fine = ({p["ref"]: p["share"] for p in noise(self.sim, proj, "FAR", "V1", 100.0, 1e5, points=n).parts} for n in (2, 200, 5000))
        self.assertAlmostEqual(sum(few.values()), 1.0, delta=0.001)  # also with few points, the shares give the whole
        self.assertGreater(fine["R1"], 0.1)
        self.assertGreater(fine["R2"], 0.1)
        for ref in ("R1", "R2"):
            self.assertAlmostEqual(coarse[ref], fine[ref], delta=0.03)
        self.assertAlmostEqual(sum(coarse.values()), 1.0, delta=0.001)

    def test_a_bsim_mosfet_is_in_the_table(self) -> None:
        """ngspice writes onoise.m_q1 for BSIM3 and BSIM4, but onoise_m_q1 for the other models."""
        cards = {1: "VTO=1 KP=2e-2 RD=10 RS=5 KF=1e-25 AF=1", 8: "VTH0=1 RSH=10 KF=1e-25 AF=1",
                 14: "VTH0=1 RSH=10 RBODYMOD=1 RGATEMOD=1 FNOIMOD=1 TNOIMOD=1 KF=1e-25"}
        for level, values in cards.items():
            for inside in (False, True):
                with self.subTest(level=level, subcircuit=inside):
                    design = Design("stage")
                    for ref, nets in (("R1", ("IN", "G")), ("R2", ("VCC", "OUT")), ("Q1", ("OUT", "G", "GND"))):
                        comp = Component(ref, ref, part=ref[0])
                        comp.pins = {str(i): Pin(ref, str(i), str(i), net=net) for i, net in enumerate(nets, 1)}
                        design.components[ref] = comp
                    _wire_nets(design)
                    design.set_ground("GND")
                    card = ".model MM NMOS(LEVEL=%d %s)" % (level, values)
                    mosfet = Model("Q1", "mosfet", "user", pins=("1", "2", "3"))

                    def write(w, mm, card=card, inside=inside):
                        d, g, s = w.node("1"), w.node("2"), w.node("3")
                        if inside:
                            block = Block("stage", "stage", [".subckt stage d g s", "M1 d g s s MM L=1u W=100u", card, ".ends stage"])
                            w.add("X", "", "%s %s %s %s" % (d, g, s, w.use(block)))
                        else:
                            w.add("M", "", "%s %s %s %s %s L=1u W=100u" % (d, g, s, s, w.use(Block("MM", "MM", [card]))))
                    mosfet.write = write
                    b = benchmod.normalize({"sources": [
                        {"id": "V1", "type": "generator", "plus": "IN", "shape": "dc", "offset": 1.5, "rout": 1e-3},
                        {"id": "V2", "type": "generator", "plus": "VCC", "shape": "dc", "offset": 10.0, "rout": 1e-3}]})
                    proj = _fake_project(design, {"R1": _res_model("R1", 10e3), "R2": _res_model("R2", 1e3), "Q1": mosfet}, b)
                    result = noise(self.sim, proj, "OUT", "V1", 10.0, 1e6)
                    shares = {p["ref"]: p["share"] for p in result.parts}
                    self.assertGreater(shares.get("Q1", 0.0), 0.05, shares)
                    self.assertAlmostEqual(sum(shares.values()), 1.0, delta=0.001, msg=shares)

    def test_the_sidewall_of_a_diode_counts_one_time(self) -> None:
        """ngspice has separate names for the sidewall. Without a sidewall their values are not set and can be any number."""
        design = Design("diode")
        for ref, nets in (("R1", ("IN", "OUT")), ("D1", ("OUT", "GND"))):
            comp = Component(ref, ref, part=ref[0])
            comp.pins = {str(i): Pin(ref, str(i), str(i), net=net) for i, net in enumerate(nets, 1)}
            design.components[ref] = comp
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({"sources": [{"id": "V1", "type": "generator", "plus": "IN", "shape": "dc", "offset": 5, "rout": 1e-3}]})
        for sidewall in ("", " JSW=1e-12 NS=1 RSW=5"):
            with self.subTest(sidewall=sidewall):
                diode = Model("D1", "diode", "user", pins=("1", "2"))
                diode.write = lambda w, mm, card=".model DS D(IS=1e-14 RS=1%s)" % sidewall: w.add(
                    "D", "", "%s %s %s PJ=1" % (w.node("1"), w.node("2"), w.use(Block("DS", "DS", [card]))))
                result = noise(self.sim, _fake_project(design, {"R1": _res_model("R1", 1e3), "D1": diode}, b), "OUT", "V1", 10.0, 1e5)
                shares = {p["ref"]: p["share"] for p in result.parts}
                self.assertGreater(shares["D1"], 0.1, shares)
                self.assertAlmostEqual(sum(shares.values()), 1.0, delta=0.001, msg=shares)

    def test_noise_sources_are_not_devices(self) -> None:
        def names(device: str, mark: str, *sources: str) -> list:
            return [device] + [device + mark + source for source in sources]

        flat = (names("d_d1_1", "_", "1overfsw", "idsw", "rsw", "1overf", "id", "rs") + names("r_r1", "_", "1overf", "thermal")
                + names("r_r1_th", "_", "1overf", "thermal") + names("r_c1_esr", "_", "1overf", "thermal")
                + names("m.x_q1.m1", "_", "id", "rd") + ["s_k1", "s_k1_2"])
        self.assertEqual(_whole_devices(flat, "_"), ["d_d1_1", "r_r1", "r_r1_th", "r_c1_esr", "m.x_q1.m1", "s_k1", "s_k1_2"])
        dotted = names("m_q2", ".", "corl", "rbdb", "id") + names("m.x_q1.m1", ".", "id") + names("m.x_q1.m10", ".", "id")
        self.assertEqual(_whole_devices(dotted, "."), ["m_q2", "m.x_q1.m1", "m.x_q1.m10"])

    def test_too_many_frequencies_are_refused(self) -> None:
        design = Design("many")
        r1 = Component("R1", "10k", part="R")
        r1.pins = {"1": Pin("R1", "1", "1", net="OUT"), "2": Pin("R1", "2", "2", net="GND")}
        design.components["R1"] = r1
        _wire_nets(design)
        design.set_ground("GND")
        b = benchmod.normalize({"sources": [{"id": "SIG1", "type": "generator", "plus": "OUT", "shape": "dc", "offset": 0, "rout": 1e9}]})
        proj = _fake_project(design, {"R1": _res_model("R1", 10e3)}, b)
        with self.assertRaisesRegex(DeckError, "50000 frequencies"):
            noise(self.sim, proj, "OUT", "SIG1", 1.0, 1e12, 1000000)
        with self.assertRaisesRegex(DeckError, "50000 frequencies"):
            build_deck(proj, {"type": "ac", "start": 1.0, "stop": 1e12, "points": 1000000, "source": "SIG1"})

    def test_cli_parser(self) -> None:
        args = parser().parse_args(["noise", "proj", "/OUT", "--source", "SIG1", "--band", "10", "100k", "--points", "30", "--csv", "n.csv", "--json"])
        self.assertEqual((args.work.__module__, args.output, args.source, args.band, args.points, args.csv, args.json),
                         ("kispice.features.noise", "/OUT", "SIG1", ["10", "100k"], 30, "n.csv", True))
        self.assertEqual(parser().parse_args(["noise", "proj", "/OUT", "--source", "SIG1", "--band", "10", "100k"]).points, 200)


class NoiseCsvTest(unittest.TestCase):
    def test_noise_csv_uses_lf_line_endings(self) -> None:
        text = noise_csv({
            "frequency": [10.0, 100.0],
            "onoise": [1e-9, 2e-9],
            "inoise": [3e-9, 4e-9],
            "output_unit": "V/sqrt(Hz)",
            "input_unit": "V/sqrt(Hz)",
        })
        self.assertNotIn("\r", text)
        self.assertTrue(text.startswith("frequency,onoise_V/sqrt(Hz),inoise_V/sqrt(Hz)\n"))



class InputNoiseBandTest(unittest.TestCase):
    def test_a_note_when_the_stop_band_makes_the_input_noise(self) -> None:
        from kispice.sim.noise import _input_noise_is_out_of_band as outside

        freq = [10.0 ** (1 + i / 20.0) for i in range(81)]  # 10 Hz to 100 kHz
        flat = [1e-8] * len(freq)
        gain = [1.0 / (1.0 + (f / 160.0) ** 2) for f in freq]  # a low pass of the second order at 160 Hz
        self.assertTrue(outside(freq, flat, [o / g for o, g in zip(flat, gain)]))
        low = [i for i, f in enumerate(freq) if f <= 160.0]
        self.assertFalse(outside([freq[i] for i in low], [flat[i] for i in low], [flat[i] / gain[i] for i in low]))
        self.assertFalse(outside(freq, flat, flat))
        self.assertFalse(outside([], [], []))


if __name__ == "__main__":
    unittest.main()
