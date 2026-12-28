"""The generic models of ICs: the delay of a comparator, and an output that sinks a constant current."""
import unittest
from types import SimpleNamespace

from tests import ngrun
from kispice import bench
from kispice.expr import Wave
from kispice.kicad.design import Component, Design, Pin
from kispice.ngspice.deck import OPTIONS, TRAN_OPTIONS, options_line
from kispice.ngspice.engine import Worker
from kispice.parts import choose, discrete, ics
from kispice.parts.model import Writer, sink
from kispice.sim.checks import _reversed_supplies, preflight

KICAD = ngrun.installed()

PINS = {"1": ("", "output"), "2": ("-", "input"), "3": ("+", "input"), "4": ("V-", "power_in"), "8": ("V+", "power_in")}


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Ics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.worker = Worker(KICAD)

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()

    def run_deck(self, lines, command):
        run = self.worker.run(["* test", options_line("temp=27", OPTIONS["normal"], TRAN_OPTIONS["normal"])] + lines + [".end"], [command])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())
        return run

    def comparator(self, name, **values):
        """Return the model and its lines. The nodes are o, m, p, 0 and vcc."""
        comp = Component("U1", name, part=name, pins={n: Pin("U1", n, text, kind, "net") for n, (text, kind) in PINS.items()}, units=[("A", list(PINS))])
        model = ics.comparator(comp, {})
        for key, value in values.items():
            model.params[key].value = value
        lines = []
        model.write(Writer("U1", "u1", dict(zip("12348", ("o", "m", "p", "0", "vcc"))).__getitem__, lines, lambda block: ""), model)
        return model, lines

    def test_both_edges_have_the_delay_of_the_data_sheet(self):
        for name, pull_up in (("LM393", "1k"), ("LM393", "10k"), ("LM393", "100k"), ("LMV762", "1meg")):
            with self.subTest(name=name, pull_up=pull_up):
                model, lines = self.comparator(name)
                delay = model.p("Delay")
                edge, half = 0.01 * delay, 40 * delay
                lines += ["Vcc vcc 0 5", "Rp vcc o " + pull_up, "Vm m 0 1", "Vp p 0 PULSE(0.9 1.1 %g %g %g %g 1)" % (half, edge, edge, half)]
                run = self.run_deck(lines, "tran %g %g 0 %g" % (delay / 50, 3 * half, delay / 50))
                wave = Wave(list(run.plots[0].read("time")), [v - 2.5 for v in run.plots[0].read("o")], "time")
                times = [x for x, y, z in zip(wave.x, wave.y, wave.y[1:]) if (y < 0) != (z < 0)]
                self.assertEqual(len(times), 2)
                for time, start in zip(times, (half, 2 * half)):
                    self.assertTrue(0.8 < (time - start) / delay < 1.25, "%g of the delay" % ((time - start) / delay))

    def test_an_open_collector_with_a_pull_up_converges_from_a_wrong_start(self):
        # The current of tanh() does not change at 100 V: Newton then goes from -195 V to 205 V and back.
        run = self.run_deck(["Vcc vcc 0 5", "Rp vcc o 10k", "Bo o 0 I=0.02*%s" % sink("V(o)", "0.8"), ".nodeset v(o)=100"], "op")
        self.assertAlmostEqual(run.plots[0].read("o")[0], 0.02, delta=0.001)
        self.assertNotIn("stepping", " ".join(run.log))

    def test_the_output_of_a_comparator(self):
        for plus, volts in ((1.1, 5.0), (0.9, 0.0)):
            for name in ("LM393", "LMV762"):
                _, lines = self.comparator(name)
                run = self.run_deck(lines + ["Vcc vcc 0 5", "Rp vcc o 10k", "Vm m 0 1", "Vp p 0 %g" % plus], "op")
                self.assertAlmostEqual(run.plots[0].read("o")[0], volts, delta=0.03, msg=name)

    def test_jfet_input_opamps_as_followers(self):
        # These five stock symbols inherit their pins from LM741.
        pins = {"1": ("NULL", "input", "nc1"), "2": ("-", "input", "out"), "3": ("+", "input", "in"),
                "4": ("V-", "power_in", "vee"), "5": ("NULL", "input", "nc5"), "6": ("", "output", "out"),
                "7": ("V+", "power_in", "vcc"), "8": ("NC", "no_connect", "nc8")}
        for name in ("LF355", "LF356", "LF357", "TL071", "TL081"):
            with self.subTest(name=name):
                comp = Component("U1", name, lib="Amplifier_Operational", part=name, description="Single JFET-input operational amplifier",
                                 pins={n: Pin("U1", n, text, kind, net) for n, (text, kind, net) in pins.items()})
                model = choose.choose(comp)
                self.assertEqual((model.kind, model.origin), ("opamp", "generic"))
                self.assertTrue(model.title.startswith("Op-amp, "))
                self.assertIsNotNone(model.write)
                self.assertFalse(model.issue)
                if name == "LF355":
                    self.assertEqual(model.title, "Op-amp, typical values of LF355")
                    self.assertEqual((model.p("GBW"), model.p("SR")), (2.5e6, 5))
                lines = ["Vpos vcc 0 12", "Vneg vee 0 -12", "Vin in 0 5", "Rload out 0 100k"]
                model.write(Writer("U1", "u1", lambda n: pins[n][2], lines, lambda block: ""), model)
                run = self.run_deck(lines, "op")
                self.assertAlmostEqual(run.plots[0].read("out")[0], 5.0, delta=0.01)


class SupplyPins(unittest.TestCase):
    def test_only_a_fitted_comparator_warns_about_missing_power(self):
        pins = {n: Pin("U1", n, text, kind, "GND" if n == "4" else None) for n, (text, kind) in PINS.items()}
        comp = Component("U1", "LM393", lib="Comparator", part="LM393", pins=pins)
        design = Design("comparator", components={"U1": comp}, nets={"GND": [pins["4"]]}, ground="GND")
        project = SimpleNamespace(design=design, bench=bench.empty(), notes=[], other_numbers=lambda: [], imported=None)
        project.models = {"U1": choose.choose(comp)}
        self.assertEqual([r for r in preflight(project) if r["code"] == "missing-power-pins"], [
            {"level": "warning", "code": "missing-power-pins", "text": "U1: power pin 8 (V+) is not connected. Place the power unit or check its wiring.", "refs": ["U1"], "nets": []},
        ])
        for override in ({"model": {"type": "open"}}, {"fitted": False}):
            project.models = {"U1": choose.choose(comp, override)}
            self.assertNotIn("missing-power-pins", [r["code"] for r in preflight(project)])

    def test_an_input_is_no_supply(self):
        for names, wanted in (("VS- VCC FIL VEE OUT A2 A4 VS+", "VCC VEE"),  # current monitor
                              ("BW VIN V- OUT V+", "V+ V-"), ("V+ V- I+ I- VCC GND", "VCC GND"), ("VIN GND EN OUT", "VIN GND"),
                              ("OUT - + VS- VS+", "VS+ VS-"), ("OUT IN- IN+ V- V+", "V+ V-"), ("A B", "None None"),
                              ("VIN VS+ VS- GND VOUT", "VIN GND"), ("VS+ VS- GND OUT", "VS+ GND")):  # VS+ and VS- measure the output, or a shunt
            pins = {str(i): Pin("U1", str(i), name, "passive", "net") for i, name in enumerate(names.split(), 1)}
            found = ics.supply_pins(Component("U1", "X", pins=pins))
            self.assertEqual(" ".join(str(p and p.name) for p in found), wanted, names)

    def test_a_reversed_supply_of_a_regulator(self):
        def find(names, **volts):
            pins = {str(i): Pin("U1", str(i), name, "passive", name) for i, name in enumerate(names.split(), 1)}
            project = SimpleNamespace(models={"U1": SimpleNamespace(write=print, kind="ltspice")}, design=SimpleNamespace(components={"U1": Component("U1", "X", pins=pins)}))
            return [row["nets"] for row in _reversed_supplies(project, SimpleNamespace(voltages=volts))]
        self.assertEqual(find("VCC VIN SW GND", VIN=-12.0, GND=0.0), [["VIN", "GND"]])  # VCC is the output of its own LDO
        self.assertEqual(find("VCC VIN SW GND", VIN=12.0, VCC=5.0, GND=0.0), [])
        self.assertEqual(find("VCC VIN SW GND", VIN=-12.0, VCC=-5.0, GND=0.0), [["VCC", "GND"]])
        self.assertEqual(find("BW VIN V- OUT V+", **{"VIN": -13.0, "V+": 12.0, "V-": -12.0}), [])  # an input


class LegacyLibraryParts(unittest.TestCase):
    def make(self, ref, value, pin_names, part="", lib="pic_programmer", description=""):
        pins = {str(i): Pin(ref, str(i), name, "passive", "n%d" % i) for i, name in enumerate(pin_names, 1)}
        comp = Component(ref, value, lib=lib, part=part or value, description=description, pins=pins)
        return choose.choose(comp, {}, None)

    def test_a_discrete_jfet_still_uses_a_jfet_model(self):
        model = self.make("Q1", "J113", ("D", "G", "S"), lib="Transistor_FET", description="N-channel JFET")
        self.assertEqual((model.kind, model.origin), ("jfet", "generic"))
        self.assertIsNotNone(model.write)

    def test_bjts_and_mosfets_by_pin_names(self):
        bc237 = self.make("Q1", "BC237", ("C", "B", "E"))
        self.assertEqual((bc237.kind, bc237.origin), ("bjt", "generic"))
        self.assertTrue(bc237.title.startswith("NPN transistor, typical values of BC237"))
        bc307 = self.make("Q2", "BC307", ("C", "B", "E"))
        self.assertEqual((bc307.kind, bc307.origin), ("bjt", "generic"))
        self.assertTrue(bc307.title.startswith("PNP transistor, typical values of BC307"))
        t3704 = self.make("Q3", "2N3704", ("C", "B", "E"))
        self.assertTrue(t3704.title.startswith("NPN transistor, generic"))
        self.assertTrue(any("Generic transistor." in n for n in t3704.notes))
        t3702 = self.make("Q4", "2N3702", ("C", "B", "E"))
        self.assertTrue(t3702.title.startswith("PNP transistor, generic"))
        bd679 = self.make("Q5", "BD679", ("C", "B", "E"))
        self.assertTrue(bd679.title.startswith("NPN transistor"))
        self.assertEqual(bd679.p("beta"), 2000)
        bd680 = self.make("Q6", "BD680", ("C", "B", "E"))
        self.assertTrue(bd680.title.startswith("PNP transistor"))
        self.assertEqual(bd680.p("beta"), 2000)
        for value in ("BC847BPN", "BC846UPN", "BC847BPDW1T1G", "BC847BPDXV6T1G", "BC847BVN", "BC817DPN", "BC847QAPN", "BC817RAPN"):  # one NPN and one PNP
            self.assertEqual(self.make("Q9", value, ("C1", "B1", "E1", "C2", "B2", "E2")).origin, "open", value)
        self.assertTrue(self.make("Q9", "BC847BDW1T1G", ("C1", "B1", "E1", "C2", "B2", "E2")).title.startswith("NPN transistor"))  # two NPN
        m_n = self.make("Q7", "2N7000", ("D", "G", "S"))
        self.assertEqual((m_n.kind, m_n.origin), ("mosfet", "generic"))
        self.assertTrue(m_n.title.startswith("N-channel MOSFET"))
        m_p = self.make("Q8", "BSS84", ("D", "G", "S"))
        self.assertEqual((m_p.kind, m_p.origin), ("mosfet", "generic"))
        self.assertTrue(m_p.title.startswith("P-channel MOSFET"))

    def test_fixed_and_adj_regulators(self):
        r7805 = self.make("U1", "7805", ("VI", "GND", "VO"))
        self.assertEqual((r7805.kind, r7805.title, r7805.p("Vout"), r7805.p("Imax")), ("regulator", "Linear regulator 5 V", 5.0, 1.5))
        r78l05 = self.make("U2", "78L05", ("IN", "GND", "OUT"))
        self.assertEqual((r78l05.p("Vout"), r78l05.p("Imax")), (5.0, 0.1))
        r78m05 = self.make("U3", "78M05", ("IN", "GND", "OUT"))
        self.assertEqual((r78m05.p("Vout"), r78m05.p("Imax")), (5.0, 0.5))
        r78s05 = self.make("U4", "78S05", ("IN", "GND", "OUT"))
        self.assertEqual((r78s05.p("Vout"), r78s05.p("Imax")), (5.0, 2.0))
        r7905 = self.make("U5", "7905", ("VI", "GND", "VO"))
        self.assertEqual((r7905.kind, r7905.title, r7905.p("Vout"), r7905.p("Imax")), ("regulator", "Linear regulator -5 V", 5.0, 1.5))
        r78_std = self.make("U6", "L7805", ("VI", "GND", "VO"), lib="Regulator_Linear", description="Positive 1A 35V Linear Regulator, Fixed Output 5V")
        self.assertEqual((r78_std.p("Vout"), r78_std.p("Imax")), (5.0, 1.5))
        for val, volts in (("LM340T-5", 5.0), ("LM340T-12", 12.0), ("LM340T-15", 15.0)):
            r = self.make("U7", val, ("IN", "GND", "OUT"))
            self.assertEqual((r.kind, r.p("Vout"), r.p("Imax")), ("regulator", volts, 1.5), val)
        self.assertEqual(ics.fixed_voltage("LM320-5", True), -5.0)
        self.assertEqual(ics.fixed_voltage("LM320-12", True), -12.0)
        for pin in ("ADJUST", "VADJ"):
            adj = self.make("U8", "LM317", ("IN", pin, "OUT"))
            self.assertEqual(adj.kind, "regulator", pin)
            self.assertIn("Vref", adj.params)

    def test_numbered_pins_only_stay_no_model(self):
        for ref, val in (("Q1", "BC237"), ("U1", "7805"), ("Q2", "2N7000")):
            m = self.make(ref, val, ("1", "2", "3"))
            self.assertEqual((m.origin, m.title), ("open", "No model"), val)

    def test_astable_555_warns_without_supply_ramp_and_runs_with_ramp(self):
        from kispice.expr import crossings
        from kispice.ngspice.deck import Builder
        from kispice.sim.analysis import Simulator

        pin_defs = [
            ("1", "GND", "power_in", "GND"),
            ("2", "TRIG", "input", "TIM"),
            ("3", "OUT", "output", "OUT"),
            ("4", "RST", "input", "VCC"),
            ("5", "CONT", "input", "CONT"),
            ("6", "THRES", "input", "TIM"),
            ("7", "DISCH", "open_collector", "DIS"),
            ("8", "VCC", "power_in", "VCC"),
        ]
        u1_pins = {num: Pin("U1", num, name, kind, net) for num, name, kind, net in pin_defs}
        ra_pins = {"1": Pin("R1", "1", "1", "passive", "VCC"), "2": Pin("R1", "2", "2", "passive", "DIS")}
        rb_pins = {"1": Pin("R2", "1", "1", "passive", "DIS"), "2": Pin("R2", "2", "2", "passive", "TIM")}
        ct_pins = {"1": Pin("C1", "1", "1", "passive", "TIM"), "2": Pin("C1", "2", "2", "passive", "GND")}
        cc_pins = {"1": Pin("C2", "1", "1", "passive", "CONT"), "2": Pin("C2", "2", "2", "passive", "GND")}
        comps = {
            "U1": Component("U1", "NE555", lib="Timer", part="NE555", pins=u1_pins),
            "R1": Component("R1", "10k", lib="Device", part="R", pins=ra_pins),
            "R2": Component("R2", "68k", lib="Device", part="R", pins=rb_pins),
            "C1": Component("C1", "1u", lib="Device", part="C", pins=ct_pins),
            "C2": Component("C2", "10n", lib="Device", part="C", pins=cc_pins),
        }
        nets = {}
        for comp in comps.values():
            for pin in comp.pins.values():
                nets.setdefault(pin.net, []).append(pin)
        design = Design("astable555", components=comps, nets=nets, ground="GND")
        design.set_ground("GND")
        models = {ref: choose.choose(comp) for ref, comp in comps.items()}
        hint = "A DC start can leave this 555 at equilibrium. To test power-up, set the supply ramp (try 1 ms)."

        import threading

        def make_bench(ramp):
            b = bench.empty()
            b["analysis"] = {"type": "tran", "start": 0.0, "stop": 0.5, "step": 0.0, "startup": False}
            b["sources"] = [{"id": "PSU1", "type": "psu", "plus": "VCC", "minus": "GND", "volts": 5.0, "limit": 1.0, "rout": 0.01, "ramp": ramp, "on": True}]
            return b

        def make_project(b):
            return SimpleNamespace(
                design=design, models=models, bench=b, notes=[], other_numbers=lambda: [], imported=None,
                lock=threading.RLock(), choose_models=lambda _: models,
                deck=lambda analysis, sense=None, options="", bench=b, models=models, float_test=False, heat=None:
                    Builder(design, models, bench, heat=heat).build(analysis, sense=sense, options=options, float_test=float_test),
            )

        # Ramp off: hint in preflight and deck warnings; no hint on OP.
        b_flat = make_bench(0.0)
        p_flat = make_project(b_flat)
        self.assertIn(hint, [r["text"] for r in preflight(p_flat)])
        self.assertNotIn(hint, [r["text"] for r in preflight(p_flat, analysis={"type": "op"})])
        deck_flat = Builder(design, models, b_flat).build(b_flat["analysis"])
        self.assertIn(hint, deck_flat.warnings)

        # Ramp 1 ms: no hint and at least three rising edges over 500 ms.
        b_ramp = make_bench(1e-3)
        p_ramp = make_project(b_ramp)
        self.assertNotIn(hint, [r["text"] for r in preflight(p_ramp)])
        deck_ramp = Builder(design, models, b_ramp).build(b_ramp["analysis"])
        self.assertNotIn(hint, deck_ramp.warnings)

        if not KICAD:
            self.skipTest("KiCad is not installed: the hints are checked, the run is not")
        sim = Simulator()
        try:
            res = sim.run(p_ramp, b_ramp["analysis"], expressions=("V(OUT)",))
        finally:
            sim.close()
        edges = crossings(res.trace("V(OUT)"), 2.5, 1)
        self.assertGreaterEqual(len(edges), 3, edges)


class RegulatorPartData(unittest.TestCase):
    def _fixed(self, value, part, description):
        comp = Component("U1", value, part=part, lib="Regulator_Linear", description=description)
        comp.pins = {
            "1": Pin("U1", "1", "VI", "power_in", "/IN"),
            "2": Pin("U1", "2", "GND", "power_in", "GND"),
            "3": Pin("U1", "3", "VO", "power_out", "/OUT"),
        }
        return ics.regulator(comp, {})

    def _adj(self, value, part="LM317_TO-220", description="1.5A 35V Adjustable Linear Regulator"):
        comp = Component("U1", value, part=part, lib="Regulator_Linear", description=description)
        comp.pins = {
            "1": Pin("U1", "1", "ADJ", "input", "/ADJ"),
            "2": Pin("U1", "2", "VO", "power_out", "/OUT"),
            "3": Pin("U1", "3", "VI", "power_in", "/IN"),
        }
        return ics.regulator(comp, {})

    def _op_run(self, worker, model, vin, rload, r_top=None, r_bot=None):
        nodes = {"1": "adj", "2": "out", "3": "in"} if r_top else {"1": "in", "2": "0", "3": "out"}
        wlines = []
        model.write(Writer("U1", "u1", nodes.__getitem__, wlines, lambda block: ""), model)
        lines = ["* regulator", options_line("temp=27", OPTIONS["normal"], TRAN_OPTIONS["normal"]), "V1 in 0 %s" % vin] + wlines
        if rload is not None:
            lines.append("Rload out 0 %s" % rload)
        if r_top is not None:
            lines.append("Rtop out adj %s" % r_top)
            lines.append("Rbot adj 0 %s" % r_bot)
        lines.append(".end")
        run = worker.run(lines, ["op"])
        try:
            self.assertTrue(run.ok, run.messages())
            plot = run.plots[0]
            return float(plot.read("out")[0]), float(plot.read("v1#branch")[0])
        finally:
            run.close()

    def test_tps7a_voltage_codes_and_bare_family(self):
        self.assertEqual(ics.fixed_voltage("TPS7A0233", True), 3.3)
        self.assertEqual(ics.fixed_voltage("TPS7A0233PDBVR", True), 3.3)
        self.assertEqual(ics.fixed_voltage("TPS7A2033", True), 3.3)
        self.assertEqual(ics.fixed_voltage("TPS7A2033DQNR", True), 3.3)
        self.assertEqual(ics.fixed_voltage("TPS7A20185", True), 1.85)
        self.assertEqual(ics.fixed_voltage("TPS7A021P8", True), 1.8)
        self.assertIsNone(ics.fixed_voltage("TPS7A02", True))
        self.assertIsNone(ics.fixed_voltage("TPS7A20", True))

        for part, desc in (
            ("AP2112K-5.0", "5V Fixed Output 600mA LDO"),
            ("AP2112K-3.3", "3.3V Fixed Output 600mA LDO"),
        ):
            for val in ("TPS7A0233", "TPS7A2033", "TPS7A0233DBVR", "TPS7A2033PDBVR"):
                m = self._fixed(val, part, desc)
                self.assertEqual((m.kind, m.p("Vout")), ("regulator", 3.3), (val, part))
            for bare in ("TPS7A02", "TPS7A20"):
                m = self._fixed(bare, part, desc)
                self.assertEqual(m.origin, "open", (bare, part))
                self.assertEqual(m.issue, "Output voltage unknown; use a full part number or choose a model.")

    def test_adj_per_part_imax_overrides_symbol_description(self):
        for val, imax in (("LM317L", 0.1), ("LM317M", 0.5), ("TL317", 0.1), ("LM317", 1.5)):
            m = self._adj(val)
            self.assertAlmostEqual(m.p("Imax"), imax, msg=val)
        # Changing Value back to plain LM317 on an LM317L symbol must not inherit LM317L's 100 mA cap.
        plain = self._adj("LM317", part="LM317L_TO-92", description="100mA Adjustable Linear Regulator")
        self.assertAlmostEqual(plain.p("Imax"), 1.5)

    def test_fixed_regulators_apply_sourced_part_fields(self):
        m02 = self._fixed("TPS7A0233", "AP2112K-5.0", "5V Fixed Output 800mA LDO")
        self.assertAlmostEqual(m02.p("Vdrop"), 0.27)
        self.assertAlmostEqual(m02.p("Imax"), 0.2)
        self.assertAlmostEqual(m02.p("Iq"), 25e-9)
        self.assertLessEqual(m02.params["Iq"].low, 25e-9)

        m20 = self._fixed("TPS7A2033", "AP2112K-5.0", "5V Fixed Output 800mA LDO")
        self.assertAlmostEqual(m20.p("Iq"), 6.5e-6)
        self.assertAlmostEqual(m20.p("Vdrop"), 0.3)
        self.assertAlmostEqual(m20.p("Imax"), 0.8)

        m1117 = self._fixed("LD1117S33", "AMS1117-3.3", "1A Low Dropout regulator, 3.3V fixed output")
        self.assertAlmostEqual(m1117.p("Vdrop"), 1.1)
        self.assertAlmostEqual(m1117.p("Imax"), 0.8)

    @unittest.skipUnless(KICAD, "KiCad is not installed")
    def test_regulator_op_matches_part_limits(self):
        worker = Worker(KICAD)
        self.addCleanup(worker.stop)
        # P1: LM317L / LM317M / TL317 / LM317 at 9 V into 2 ohm load.
        for val, target in (("LM317L", 0.2), ("LM317M", 1.0), ("TL317", 0.2), ("LM317", 3.0)):
            m = self._adj(val)
            vout, _ = self._op_run(worker, m, 9.0, 2.0, r_top=240.0, r_bot=720.0)
            self.assertAlmostEqual(vout, target, delta=0.08, msg=val)
        # N1 + P2: TPS7A0233 and TPS7A2033 on 5 V placeholder give 3.3 V into 1 kohm.
        for val, iq_target in (("TPS7A0233", 25e-9), ("TPS7A2033", 6.5e-6)):
            m = self._fixed(val, "AP2112K-5.0", "5V Fixed Output 800mA LDO")
            vout, _ = self._op_run(worker, m, 5.5, 1000.0)
            self.assertAlmostEqual(vout, 3.3, delta=0.02, msg=val)
            _, ivin = self._op_run(worker, m, 5.5, None)
            self.assertAlmostEqual(-ivin, iq_target, delta=max(iq_target * 0.2, 1e-8), msg=val)
        # P2: TPS7A0233 into 5 ohm clamps near 200 mA * 5 = 1 V.
        m02 = self._fixed("TPS7A0233", "AP2112K-5.0", "5V Fixed Output 800mA LDO")
        vout02, _ = self._op_run(worker, m02, 5.5, 5.0)
        self.assertAlmostEqual(vout02, 1.0, delta=0.08)
        # P2: LD1117S33 dropout at 3.7 V in, 4.125 ohm load (~800 mA -> Vdrop 1.1 V).
        m1117 = self._fixed("LD1117S33", "AMS1117-3.3", "1A Low Dropout regulator, 3.3V fixed output")
        vout1117, _ = self._op_run(worker, m1117, 3.7, 4.125)
        self.assertAlmostEqual(vout1117, 2.59, delta=0.05)


if __name__ == "__main__":
    unittest.main()
