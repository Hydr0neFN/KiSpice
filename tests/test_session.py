"""A session: the values at the cursors of the plot, and a crash of ngspice."""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice import kicad
from kispice.expr import ExprError
from kispice.features.studies import start_monte_carlo, start_sensitivity, start_solve, start_sweep
from kispice.ngspice.engine import EngineError, Worker
from kispice.project import Project
from kispice.session import Job, Session

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
SOURCE = {"id": "SIG1", "type": "generator", "plus": "/SENSE_IN", "minus": "", "on": True, "shape": "sine", "offset": 0.2, "amplitude": 0.05, "frequency": 100}

KICAD = ngrun.installed()


@unittest.skipUnless(KICAD, "KiCad is not installed")
class CursorValues(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        cls.addClassCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("[!~]*.kicad_*"):
            shutil.copy(str(f), str(folder))
        cls.session = Session(Project(folder), watch=False)
        cls.addClassCleanup(cls.session.close)
        bench = dict(cls.session.project.bench, sources=list(cls.session.project.bench["sources"]) + [SOURCE])
        cls.session.set_bench(bench, cls.session.rev)

    def finish(self, job):
        self.assertTrue(job.finished.wait(120))
        self.assertEqual((job.status, job.text), ("done", ""))
        return job.result["run"]

    def test_a_transient_gives_the_value_between_two_points(self):
        run = self.finish(self.session.start_run({"type": "tran", "stop": "20m"}))
        wave = self.session.waves(run, "V(/OUT)")[1][0][1]
        i = len(wave) // 2
        middle = (wave.x[i] + wave.x[i + 1]) / 2
        (row,) = self.session.at(run, ["V(/OUT)"], [wave.x[i], middle, 0.02, 0.021])
        self.assertAlmostEqual(row["steps"][0]["y"][0], wave.y[i], delta=1e-9)
        self.assertAlmostEqual(row["steps"][0]["y"][1], (wave.y[i] + wave.y[i + 1]) / 2, delta=1e-9)
        self.assertAlmostEqual(row["steps"][0]["y"][2], wave.y[-1], delta=1e-9)
        self.assertIsNone(row["steps"][0]["y"][3])
        with self.assertRaises(ExprError):
            self.session.at(run, ["V(/NOPE)"], [0.01])

    def test_an_ac_run_gives_db_and_degrees(self):
        run = self.finish(self.session.start_run({"type": "ac", "source": "SIG1", "start": 10, "stop": "1M", "points": 20}))
        (row,) = self.session.at(run, ["V(/OUT)"], [10.0, 1e6])
        shown = self.session.trace(run, "V(/OUT)")["steps"][0]
        for key, ends in (("y", shown["y"]), ("phase", shown["phase"])):
            self.assertAlmostEqual(row["steps"][0][key][0], ends[0], delta=1e-3)
            self.assertAlmostEqual(row["steps"][0][key][1], ends[-1], delta=1e-3)
        self.assertAlmostEqual(row["steps"][0]["y"][0], 20.8, delta=0.3)  # a gain of 11

    def test_an_ac_run_without_a_source_uses_the_generator(self):
        run = self.finish(self.session.start_run({"type": "ac", "start": 10, "stop": "10k"}))
        (row,) = self.session.at(run, ["V(/OUT)"], [10.0])
        self.assertAlmostEqual(row["steps"][0]["y"][0], 20.8, delta=0.3)

    def test_an_ac_run_with_a_wrong_source_stops(self):
        job = self.session.start_run({"type": "ac", "source": "SIG9", "start": 10, "stop": "10k"})
        self.assertTrue(job.finished.wait(120))
        self.assertEqual(job.status, "failed")
        self.assertIn("SIG9", job.text)

    def test_a_sweep_of_operating_points_is_a_trace_over_the_value(self):
        run = self.finish(start_sweep(self.session, "R4", 10e3, 100e3, 4, analysis={"type": "op"}))
        (row,) = self.session.at(run, ["V(/OUT)"], [10e3, 25e3, 100e3])
        first, between, last = row["steps"][0]["y"]
        self.assertAlmostEqual(last / first, 11 / 2, delta=0.05)
        self.assertTrue(first < between < last)



@unittest.skipUnless(KICAD, "KiCad is not installed")
class StudyBench(unittest.TestCase):
    """All runs of a study use the bench of its start, also when the user changes the supply and the ground net in the middle."""

    def setUp(self):
        folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("[!~]*.kicad_*"):
            shutil.copy(str(f), str(folder))
        self.session = Session(Project(folder), watch=False)
        self.addCleanup(self.session.close)
        bench = self.session.project.bench
        self.session.set_bench(dict(bench, sources=list(bench["sources"]) + [SOURCE], probes=["V(/VIN)", "V(/OUT)"], checks=[]), self.session.rev)

    def _answer(self, start, change):
        """Run a study. change: another supply and ground net after its first run."""
        real, lock, volts = self.session.sim.run_on, threading.Lock(), self.session.project.bench["sources"]
        todo = [change]

        def run_on(*args, **kw):
            with lock:
                out = real(*args, **kw)
                if todo.pop() if todo else False:
                    bench = dict(self.session.project.bench, ground="/VIN", sources=[dict(v, volts=6) if v["type"] == "psu" else v for v in volts])
                    self.session.set_bench(bench, self.session.rev)
                return out

        with mock.patch.object(self.session.sim, "run_on", side_effect=run_on):
            job = start()
            self.assertTrue(job.finished.wait(120))
        self.assertEqual(job.status, "done", job.text)
        if "run" not in job.result:
            return job.result, None
        run = self.session.runs[job.result["run"]]
        return [s.values for s in run.steps], run.circuit

    def test_a_damaged_board_file_stops_no_study_of_the_circuit(self):
        board = self.session.project.board_path
        text = board.read_text("utf-8")
        no_start = re.sub(r"(\(segment\s*\(start )[^)]*", r"\1", text, count=1)
        self.assertNotEqual(no_start, text)
        for damaged in ("", text[:len(text) // 2], "<<<<<<< HEAD\n" + text, no_start):
            board.write_text(damaged, "utf-8")
            found, _ = self._answer(lambda: start_sweep(self.session, "R4", 1e4, 1e5, 2, analysis={"type": "op"}), False)
            self.assertEqual(len(found), 2)
            with self.assertRaises(ValueError):
                self.session.project.snapshot(self.session.project.bench).board()

    def test_a_change_during_a_study_has_no_effect_on_it(self):
        op = {"type": "op"}
        for name, start in (
            ("sweep", lambda: start_sweep(self.session, "R4", 1e4, 1e5, 6, analysis=op)),
            ("Monte Carlo", lambda: start_monte_carlo(self.session, ["V(/VIN)", "V(/OUT)"], 6, analysis=op)),
            ("sensitivity", lambda: start_sensitivity(self.session, "V(/OUT)", op)),
            ("solve", lambda: start_solve(self.session, "R4", "V(/OUT)", 1.0, analysis=op)),
        ):
            with self.subTest(name):
                bench = self.session.project.bench
                wanted, _ = self._answer(start, False)
                found, circuit = self._answer(start, True)
                self.assertEqual(self.session.project.bench["ground"], "/VIN")
                self.assertEqual(repr(found), repr(wanted))
                if circuit is not None:
                    self.assertLess(circuit, self.session.circuit)  # the page marks the run as old
                self.session.set_bench(bench, self.session.rev)


@unittest.skipIf(os.name == "nt", "Windows has no signals")
class Crash(unittest.TestCase):
    """A crash of ngspice must not open the crash window of the system: its process ends with a number, and not with the signal."""

    def test_the_end_of_the_process(self):
        folder = str(Path(kicad.__file__).resolve().parent.parent / "ngspice")
        for crash, number in (("ctypes.string_at(8)", signal.SIGSEGV), ("ctypes.CDLL(None).abort()", signal.SIGABRT)):
            with self.subTest(crash=crash):
                code = "import ctypes, sys; sys.path.insert(0, %r); import worker; worker.quiet_crash(); %s" % (folder, crash)
                self.assertEqual(subprocess.run([sys.executable, "-I", "-c", code], timeout=60).returncode, int(number))

    @unittest.skipUnless(KICAD, "KiCad is not installed")
    def test_the_next_run_works(self):
        worker = Worker(KICAD)
        self.addCleanup(worker.close)
        deck = ["* t", "V1 a 0 SIN(0 1 1k)", "R1 a b 1k", "C1 b 0 1u", ".end"]
        worker.run(deck, ["op"])
        process, ended = worker._proc, []

        def crash():
            time.sleep(0.5)
            process.send_signal(signal.SIGSEGV)
            ended.append(process.wait(10))

        thread = threading.Thread(target=crash)
        thread.start()
        with self.assertRaisesRegex(EngineError, "ngspice crashed during the run"):
            worker.run(deck, ["tran 1u 10"])
        thread.join()
        self.assertEqual(ended, [int(signal.SIGSEGV)])
        self.assertTrue(worker.run(deck, ["op"]).ok)


class Progress(unittest.TestCase):
    def test_the_text_of_a_new_step_is_sent_at_once(self):
        """A step can take many seconds. Its text came right after the one before, and was lost."""
        said = []
        job = Job(SimpleNamespace(emit=lambda kind, view: said.append((view["text"], view["done"]))), 1, "heat", "Temperature")
        for text, done in (("a", 0.1), ("a", 0.2), ("b", 0.3), ("b", 0.4)):
            job.text = text
            job.progress(done, 1.0)
        self.assertEqual(said, [("a", 0.1), ("b", 0.3)])


if __name__ == "__main__":
    unittest.main()
