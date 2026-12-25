"""A project of a stranger must not start a program, and KiSpice must not refuse a correct circuit.

Each attack tries to start a program that makes the file MARKER. They are real: without kispice/safety.py ngspice starts the program.
"""
import dataclasses
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import ngrun
from kispice import safety
from kispice.ngspice.deck import Deck
from kispice.ngspice.engine import EngineError, Worker
from kispice.project import Project
from kispice.sim.analysis import Simulator

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"

KICAD = ngrun.installed()

GOOD = """
R1 a b 4.7k
a1 [in] [out] inv
E1 out 0 VALUE = { V(a,b)*2 }
xu1 a b c opamp params: gain=1e5
.model D1N4148 D(Is=2.52n Rs=.568 N=1.752)
.MODEL Q2N3904 NPN (BF=300 IS=1e-14)
.model 2N7002 VDMOS(Rg=3 Vto=1.6)
.model qnew ako:Q2N3904 NPN (BF=60)
.model inv d_inverter
.model BAT54/A d ( is=1u )
.subckt opamp 1 2 3 params: gain=1
.ends opamp
.param x = {2*3}
.func limit(x,a,b) {min(max(x,a),b)}
.ic V(out)=0
.options reltol=1e-3 abstol = 1e-9 method=gear klu savecurrents numdgt=7 noinit maxwarns=10
.option temp=27
.if (x > 1)
.endif
""".strip().split("\n")

BAD = """
.control
.endc
.include bad.lib
.inc bad.lib
.incl bad.lib
.INCLUDE_x bad.lib
.lib bad.lib tt
.libsave bad.lib
.csparam x=1
.title x
.end
.meas tran x max v(a)
.model p d_process(process_file="x")
.MODEL p D_PROCESS (process_file="x")
.model p=d_process d(process_file="x")
.model p(d_process process_file="x")
.model p,d_process d(process_file="x")
.model p d_cosim(simulation="x.so")
.model "p d" d_process(process_file="x")
.model 'p d' d_process(process_file="x")
.model p {t}(process_file="x")
.model {t} d(process_file="x")
.model p ako:q d_process(process_file="x")
.model p ako: q d_process(process_file="x")
.model p filesource(file="x")
.model p d_state(state_file="x")
.model p
.model
.options measoutfile="x"
.options reltol=1e-3 auto_bridge_d_out=1
.options reltol=1e-3,rawfile=x
u1=d_process inv dpwr dgnd a b t io
e1(d_process) a 0 table {v(b)} = (0,0) (1,1)
e1,d_process a 0 b 0 1
*#shell x
shell\x0bx
_x a b 1
{t} a b 1
"r1" a b 1
.model p\x0bd_process d(process_file="x")
.model p\xa0d_process d(process_file="x")
.model p\x85d_process d(process_file="x")
R1 a b 1k \\\\
""".strip().split("\n")
BAD = [line.replace("\\x0b", "\x0b").replace("\\xa0", "\xa0").replace("\\x85", "\x85") for line in BAD]


class Rules(unittest.TestCase):
    def test_correct_lines(self):
        for line in GOOD:
            self.assertEqual(safety.fault(line), "", line)

    def test_lines_that_could_start_a_program_or_read_a_file(self):
        for line in BAD:
            self.assertNotEqual(safety.fault(line), "", line)
            with self.assertRaises(safety.Refused, msg=line):
                safety.check_deck(["* title", line, "R1 a 0 1k", ".end"]) if line[0] != "*" else safety.check_deck(["* title", "r1 a 0 1\n.control\n" + line, ".end"])

    def test_the_deck_has_a_fixed_title_and_no_comment(self):
        got = safety.check_deck(["*ng_script\nshell x", "* note", "*#shell x", "R1 a 0", "+ 1k ; note", "", ".model d1 d(is=1)", ".END"])
        self.assertEqual(got, ["* KiSpice", "R1 a 0 1k", ".model d1 d (is=1)", ".end"])

    def test_a_line_in_a_line_is_tested_too(self):
        for text in ("R1 a 0 1k\n.control", "R1 a 0 1k\r.control", "R1 a 0 1k\r\n+ 5\n.include x", ".model p\n+ d_process(process_file=x)", ".mo\n+del"):
            with self.assertRaises(safety.Refused, msg=text):
                safety.check_deck(["", text])

    def test_commands(self):
        good = [
            "op", "tran 1e-06 0.001 0 1e-05 uic", "ac dec 20 1 1e+06", "dc V_x -5 5 0.1", "optran 0 0 0 1e-7 1e-5 0", "alter r_r1 = 4700",
            "noise v(out) v_in dec 20 10 1e+06 1", "noise v(a,b) i_sig dec 10 1 1000 1", "noise v(out) v1 oct 5 100 10000", "noise v(out) v1 lin 10 1 100",
        ]
        self.assertEqual(safety.check_commands(good), good)
        bad = (
            "shell x", "op; shell x", "op\nshell x", "op `x`", "tran $x 1", "op > x", "source x", "OP", " op", "ops", "", "alter @r1[r]=1", "!!",
            "noise", "noise v(out)", "noise v(out) r1 dec 10 1 1e6 1", "noise v(out) v1 dec 0 1 1e6 1", "noise v(out) v1 dec 10 abc 1e6 1",
            "noise v(a,b,c) v1 dec 10 1 1e6 1", "noise i(out) v1 dec 10 1 1e6 1", "noise v(out) v1 dec 10 1 1e6 1; shell x",
            "noise v(out) v1 bad 10 1 1e6 1", "noise v(OUT) v1 dec 10 1 1e6 1", "noise v(out) v1 dec 10 1 1e6 0",
        )
        for text in bad:
            with self.assertRaises(safety.Refused, msg=text):
                safety.check_commands([text])

    def test_model_text_keeps_only_what_defines_a_circuit(self):
        text = ".subckt x a b\n.control\nshell x\n.endc\nR1 a b 1\n.meas x\n*#shell x\n.ends\n.include y"
        self.assertEqual(safety.safe_lines(text), ([".subckt x a b", "R1 a b 1", ".ends"], [".control", "shell x", ".endc", ".meas x", ".include y"]))

    def test_the_exported_deck_has_one_title_line(self):
        text = Deck(title="a\n.control\nshell x\n.endc", lines=["R1 a 0 1k"], commands=["op", "alter r1 = 1"]).text()
        self.assertEqual(text, "* a .control shell x .endc\nR1 a 0 1k\n.op\n.end\n")
        with self.assertRaises(safety.Refused):
            Deck(title="a", lines=[".control"]).text()


@unittest.skipUnless(hasattr(os, "mkfifo"), "Windows has no such files")
class Files(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(self.folder), True)
        os.mkfifo(str(self.folder / "pipe"))
        os.symlink("/dev/zero", str(self.folder / "zero"))
        with open(str(self.folder / "large"), "wb") as f:
            f.truncate(safety.MAX_FILE + 1)
        self.names = ("pipe", "zero", "large", ".")

    def test_a_code_model_may_read_a_normal_file(self):
        (self.folder / "Data 1.txt").write_text("0 5\n1 5\n", encoding="utf-8")
        line = '.model m filesource (file = "%s" amploffset=[0] amplscale=[1] timeoffset=0 timescale=1 timerelative=false amplstep=false)'
        good = safety.full_paths(line % "Data 1.txt", self.folder)
        self.assertEqual(good, line % (self.folder / "Data 1.txt").as_posix())
        self.assertEqual((safety.fault(good), safety.full_paths(good, Path("/x"))), ("", good))
        for name in self.names + ("missing",):
            self.assertNotEqual(safety.fault(safety.full_paths(line % name, self.folder)), "", name)
        for text in ('.model m filesource (file "/dev/zero")', ".model m d_state(state_file=/dev/zero)", '.model m d_state(state_file="{t}")', '.model m d_state(state_file="%s" file)' % (self.folder / "Data 1.txt")):
            self.assertNotEqual(safety.fault(text), "", text)
        self.assertEqual(safety.full_paths('.model p d_process(process_file="x")', self.folder), '.model p d_process(process_file="x")')
        if KICAD:
            worker = Worker(KICAD)
            self.addCleanup(worker.stop)
            shutil.copy(str(self.folder / "Data 1.txt"), str(self.folder / "data 2.txt"))  # ngspice 39 opens only names without capitals
            run = worker.run(["* t", "a1 %v([a]) m", line % (self.folder / "data 2.txt").as_posix(), "R1 a 0 1k", ".end"], ["op"])
            self.addCleanup(run.close)
            self.assertAlmostEqual(run.plots[-1].scalar("a"), 5.0)

    def test_only_normal_files_are_read(self):
        for name in self.names:
            with self.assertRaises(ValueError, msg=name):
                safety.read_text(self.folder / name)
        (self.folder / "good").write_text("x", encoding="utf-8")
        self.assertEqual(safety.read_text(self.folder / "good"), "x")

    @unittest.skipUnless(KICAD, "KiCad is not installed")
    def test_a_project_that_names_them_opens(self):
        for f in EXAMPLE.glob("*.kicad_*"):
            shutil.copy(str(f), str(self.folder))
        sheet, settings = self.folder / "sensor-board.kicad_sch", self.folder / "sensor-board.kicad_pro"
        add_text(sheet, "\n".join('.include "%s"' % name for name in self.names))
        for name in self.names:
            data = json.loads(settings.read_text(encoding="utf-8"))
            data.setdefault("schematic", {})["ngspice"] = {"workbook_filename": name}
            settings.write_text(json.dumps(data), encoding="utf-8")
            notes = " ".join(Project(self.folder).notes)
            for text in ("pipe is not a file", "zero is not a file", "large is larger than 64 MB"):
                self.assertIn(text, notes)


def add_text(sheet, text):
    """Put a text into a schematic. KiCad gives a text that looks like SPICE to the simulation."""
    old = sheet.read_text(encoding="utf-8")
    text = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    end = old.rindex(")")
    sheet.write_text(old[:end] + '(text "%s" (exclude_from_sim no) (at 20 20 0) (effects (font (size 1.27 1.27))) (uuid "0b4e4f52-3c0a-4e53-9a55-0d5c3ab1f0aa"))\n)\n' % text, encoding="utf-8")


@unittest.skipUnless(KICAD and os.name != "nt", "KiCad is not installed")
class Attacks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.mkdtemp(prefix="kispice-test-")).resolve()
        cls.marker, cls.program = cls.folder / "MARKER", cls.folder / "program"
        cls.program.write_text("#!/bin/sh\n/usr/bin/touch '%s'\n" % cls.marker, encoding="utf-8")
        cls.program.chmod(0o755)
        (cls.folder / ".spiceinit").write_text("shell %s\n" % cls.program, encoding="utf-8")
        cls.old = os.getcwd()
        os.chdir(str(cls.folder))  # the start folder of KiSpice is the project
        cls.worker = Worker(KICAD)
        cls.process = ['a1 [d0] clk null [d1] p', '.model p d_process(process_file="%s")' % cls.program, "a2 [a] [d0 clk] adc", ".model adc adc_bridge"]

    @classmethod
    def tearDownClass(cls):
        cls.worker.stop()
        os.chdir(cls.old)
        shutil.rmtree(str(cls.folder), True)

    def tearDown(self):
        self.assertFalse(self.marker.exists(), "a program was started")

    def test_a_start_file_in_the_project_is_not_read(self):
        run = self.worker.run(["* t", "V1 a 0 1", "R1 a 0 1k", ".end"], ["op"])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())

    def test_ngspice_does_not_get_a_bad_line(self):
        for line in BAD + ["R1 a 0 1k\n.control\nshell %s\n.endc" % self.program] + self.process[1:2]:
            if line[0] != "*":
                with self.assertRaises(EngineError, msg=line):
                    self.worker.run(["* t", "V1 a 0 1", line, ".end"], ["op"])
        with self.assertRaises(EngineError):
            self.worker.run(["* t", "V1 a 0 1", ".end"], ["op", "shell %s" % self.program])

    @unittest.skipIf(getattr(os, "geteuid", lambda: 1)() == 0, "Linux has no limit of processes for root")
    def test_the_worker_cannot_start_a_program(self):
        """The second wall: these requests go around the gate."""
        run = self.worker.run(["* t", "V1 a 0 1", ".end"], ["op"])
        run.close()
        bad = [["*ng_script", "shell %s" % self.program], ["* t", "V1 a 0 1", "*#shell %s" % self.program, ".end"], ["* t", "V1 a 0 1"] + self.process + [".end"]]
        for deck in bad:
            worker = Worker(KICAD)
            try:
                worker.run(["* t", "V1 a 0 1", ".end"], ["op"]).close()
                worker._ask({"do": "run", "deck": deck, "commands": ["shell %s" % self.program, "op"], "path": str(self.folder / "data.bin")}, 20.0, None, None)
            except EngineError:
                pass
            finally:
                worker.stop()
            self.assertFalse(self.marker.exists(), deck)

    def test_code_models_in_a_folder_with_a_quote(self):
        folder = self.folder / "o'b x"
        shutil.copytree(KICAD.codemodels, str(folder))
        worker = Worker(dataclasses.replace(KICAD, codemodels=str(folder)))
        self.addCleanup(worker.stop)
        run = worker.run(["* t", "V1 a 0 1", "a1 a b g", ".model g gain(gain=2)", "R1 b 0 1", ".end"], ["op"])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())
        self.assertAlmostEqual(run.plots[-1].scalar("b"), 2.0)

    def test_a_transistor_model_with_threads_runs(self):
        """The second wall also stops new threads on Linux. ngspice must not need one."""
        run = self.worker.run(["* t", "Vd d 0 1.2", "Vg g 0 1.2", "M1 d g 0 0 n L=0.1u W=1u", "M2 d g 0 0 n L=0.1u W=2u", ".model n nmos (level=14 version=4.8.1)", ".end"], ["op"])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())

    def open(self, name, text, models="", fields=()):
        """Open a copy of the example in a new folder. text goes into the schematic, and fields gives models of the file bad.lib to parts."""
        folder = self.folder / name
        shutil.copytree(str(EXAMPLE), str(folder))
        shutil.copy(str(self.folder / ".spiceinit"), str(folder))
        (folder / "bad.lib").write_text(models, encoding="utf-8")
        (folder / "bridge_x_d_in.subcir").write_text(".control\nshell %s\n.endc\n" % self.program, encoding="utf-8")
        sheet = folder / "sensor-board.kicad_sch"
        add_text(sheet, text)
        data = sheet.read_text(encoding="utf-8")
        for ref, model in fields:
            rows = (("Device", "SUBCKT"), ("Library", "bad.lib"), ("Name", model), ("Pins", "1=a 2=b"))
            place = data.index('(property "Reference" "%s"' % ref)
            data = data[:place] + "".join('(property "Sim.%s" "%s" (at 0 0 0) (hide yes) (effects (font (size 1.27 1.27))))\n' % row for row in rows) + data[place:]
        sheet.write_text(data, encoding="utf-8")
        return Project(folder)

    def run_op(self, project):
        sim = Simulator()
        self.addCleanup(sim.close)
        result = sim.run(project, {"type": "op"}, ["V(+5V)"])
        self.addCleanup(result.run.delete)
        self.assertTrue(result.ok, result.run.messages())
        self.assertAlmostEqual(result.value("V(+5V)"), 5.0, delta=0.1)

    def test_a_schematic_and_a_model_file_with_all_routes(self):
        attack = ".control\nshell %s\n.endc\n*#shell %s\n" % (self.program, self.program)
        evil = ".subckt evil a b\nR1 a b 1k\n%s\n.ends\n" % "\n".join(self.process)
        half = ".subckt half a b\n%sR1 a b 1k\n.ends\n" % attack
        text = attack + '.incl "bad.lib"\n.param family="x"\n.csparam y=1\n.options reltol=1e-4 measoutfile=x\n.meas op x max v(a)\n' + self.process[1]
        project = self.open("routes", text, attack + evil + half, [("R1", "evil"), ("R2", "half")])
        notes = "\n".join(project.notes)
        for part in ("R1: KiSpice does not use the model evil of the schematic: a model of the type d_process can start a program.",
                     "KiSpice does not use this text of the schematic: .control to .endc; .csparam y=1; .options measoutfile=x; .meas op x max v(a); .model p d_process("):
            self.assertIn(part, notes)
        self.assertNotIn("R2", notes)
        self.assertEqual((project.models["R1"].kind, project.models["R2"].kind), ("R", "kicad"))
        self.run_op(project)

    def test_a_folder_name_with_lines(self):
        self.run_op(self.open("a\n.control\nshell x", ".param x=1", ".subckt half a b\nR1 a b 1k\n.ends\n", [("R2", "half")]))

    def test_spice_lines_of_the_bench(self):
        project = self.open("bench", ".param x=1")
        project.bench["parts"]["R1"] = {"model": {"type": "spice", "text": "R1 {1} {2} 1k\n.control\nshell %s\n.endc" % self.program}}
        project.apply_bench()
        self.run_op(project)
        project.bench["parts"]["R1"] = {"model": {"type": "spice", "text": "\n".join(["R1 {1} {2} 1k"] + self.process)}}
        project.apply_bench()
        self.assertIn("model type D_PROCESS", project.models["R1"].issue)
        self.run_op(project)


if __name__ == "__main__":
    unittest.main()
