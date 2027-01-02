"""Tests for server, session, engine, write-back and input checks."""

from __future__ import annotations

import copy
import csv
import ctypes
import http.client
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from tests import ngrun
from kispice import bench as benchmod
from kispice import kicad
from kispice.expr import ExprError, parse
from kispice.features.studies import start_sweep
from kispice.kicad import writeback
from kispice.kicad.board import Board
from kispice.kicad.schematic import Page, PlacedSymbol
from kispice.ltspice import library
from kispice.ngspice.deck import DeckError, _read_points
from kispice.ngspice.engine import EngineError, Pool, Worker
from kispice.parts.model import Model, Param
from kispice.project import Project
from kispice.server import Server
from kispice.session import Conflict, Session
from kispice.sim import checks
from kispice.sim.faults import list_faults

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
LONG_DECK = [
    "* long transient",
    "V1 a 0 PULSE(0 5 0 1n 1n 1u 2u)",
    "R1 a b 1k",
    "C1 b 0 1n",
    ".end",
]
LONG_CMD = ["tran 1u 2"]

KICAD = ngrun.installed()


def _copy_example(dest: Path) -> Path:
    for f in EXAMPLE.glob("[!~]*.kicad_*"):
        shutil.copy(str(f), str(dest))
    return dest


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":  # there os.kill(pid, 0) sends Ctrl+C
        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x100000, False, pid)  # with the right to wait for its end
        if not handle:
            return False
        ended = kernel.WaitForSingleObject(ctypes.c_void_p(handle), 0) == 0
        kernel.CloseHandle(ctypes.c_void_p(handle))
        return not ended
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:  # in a container, a process that ended can stay in the list of the processes
        return Path("/proc/%d/stat" % pid).read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return not os.path.isdir("/proc/self")


def _wait_dead(pid: int, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _request(server: Server, method: str, path: str, body: object = None, token: bool = True, raw_body: bytes = b"") -> tuple:
    headers = {"Host": "127.0.0.1:%d" % server.port}
    if token:
        headers["X-KiSpice-Token"] = server.token
    data = None
    if raw_body:
        data = raw_body
        headers["Content-Type"] = "application/json"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


def _api_section(heading: str) -> str:
    docs = (EXAMPLE.parents[1] / "docs" / "API.md").read_text(encoding="utf-8")
    return next((section for section in re.split(r"^#{2,3} ", docs, flags=re.M)[1:]
                 if section.startswith((heading + "\n", heading + " "))), "")


def _call(address: str, path: str, body: object = None) -> None:
    """Send a POST to the program that printed the address."""
    url = urlsplit(address)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        conn.request("POST", path, json.dumps(body or {}), {"Content-Type": "application/json", "X-KiSpice-Token": parse_qs(url.query)["token"][0]})
        answer = conn.getresponse()
        text = answer.read()
        assert answer.status == 200, text
    finally:
        conn.close()


class EngineAndWorkerTests(unittest.TestCase):
    @unittest.skipUnless(KICAD and KICAD.ngspice, "ngspice is not installed")
    def test_m1_pool_close_kills_busy_worker_and_stdin_eof_exits(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="kispice-worker-")
        self.addCleanup(folder.cleanup)
        data = os.path.join(folder.name, "data.bin")
        pool = Pool(size=1, info=KICAD)
        worker = pool.take()
        started = threading.Event()
        result: list = []

        def run_long() -> None:
            try:
                worker._start()
                started.set()
                worker._ask({"do": "run", "deck": LONG_DECK, "commands": LONG_CMD, "path": data}, 60.0, None, None)
            except BaseException as exc:
                result.append(exc)

        t = threading.Thread(target=run_long, daemon=True)
        t.start()
        self.assertTrue(started.wait(5.0))
        proc = worker._proc
        self.assertIsNotNone(proc)
        pid = proc.pid
        time.sleep(0.1)
        t0 = time.monotonic()
        pool.close()
        t.join(3.0)
        self.assertFalse(t.is_alive())
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertTrue(_wait_dead(pid, 3.0), "busy worker stayed alive after pool.close()")
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], EngineError)
        with self.assertRaisesRegex(EngineError, "KiSpice is closing"):
            pool.take()
        extra = Worker(KICAD)
        extra._start()
        extra_pid = extra._proc.pid
        pool.give(extra)
        self.assertTrue(_wait_dead(extra_pid, 3.0), "give() after close did not stop worker")

        # Closing stdin while ngspice runs must also terminate the worker.
        w2 = Worker(KICAD)
        w2._start()
        self.addCleanup(w2.stop)
        p2 = w2._proc
        self.assertIsNotNone(p2)
        p2.stdin.write((json.dumps({"do": "run", "deck": LONG_DECK, "commands": LONG_CMD, "path": data}) + "\n").encode("utf-8"))
        p2.stdin.flush()
        time.sleep(0.1)
        p2.stdin.close()
        code = p2.wait(timeout=3.0)
        self.assertEqual(code, 0)

    def test_a_second_stop_waits_for_the_end_of_the_process(self) -> None:
        """A cancelled run and the end of the program stop the same worker. The one that deletes the files must not be too early."""
        killed, ended = threading.Event(), threading.Event()
        proc = mock.Mock(stdin=None, stdout=None, stderr=None)
        proc.kill.side_effect = killed.set
        proc.wait.side_effect = lambda limit: ended.wait(limit)
        worker = Worker(kicad.KiCad([], "10.0.9", "ngspice.dll", ""))
        worker._proc = proc
        first = threading.Thread(target=worker.stop, daemon=True)
        first.start()
        self.assertTrue(killed.wait(5.0))
        second = threading.Thread(target=worker.close, daemon=True)
        second.start()
        second.join(0.2)
        self.assertTrue(second.is_alive(), "close() did not wait for the process")
        ended.set()
        for t in (first, second):
            t.join(5.0)
            self.assertFalse(t.is_alive())
        proc.kill.assert_called_once()

    @unittest.skipUnless(KICAD and KICAD.ngspice, "ngspice is not installed")
    def test_a_small_first_number_of_tran_is_not_the_step_of_the_run(self) -> None:
        # ngspice on Windows estimates 2 s / 1 ns = 48 GB for this run of about 500 points
        worker = Worker(KICAD)
        self.addCleanup(worker.stop)
        run = worker.run(["* t", "V1 a 0 SIN(0 1 5)", "R1 a 0 1k", ".end"], ["tran 1n 2 0 4m"])
        self.addCleanup(run.close)
        self.assertTrue(run.ok, run.messages())
        self.assertLess(len(run.plots[0].read("time")), 2000)

    def test_a_run_without_memory_gives_the_reason(self) -> None:
        for line in ("stderr realloc: Internal Error: can't allocate 8000000000 bytes.", "stderr Error: memory required (59.605 GB), made of"):
            worker = Worker(kicad.KiCad([], "10.0.9", "ngspice.dll", ""))
            answer = {"ok": False, "fatal": True, "error": "ngspice stopped (status 1)", "log": ["stdout Circuit: * t", line]}
            with mock.patch.object(worker, "_start"), mock.patch.object(worker, "_ask", return_value=answer), self.assertRaisesRegex(EngineError, "more memory than this computer has free"):
                worker.run(["* t", "R1 a 0 1k", ".end"], ["tran 1u 1"])


class FileSafetyTests(unittest.TestCase):
    def test_l1_special_and_large_files_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fifo = folder / "pipe.lib"
            csv_fifo = folder / "pipe.csv"
            if hasattr(os, "mkfifo"):
                os.mkfifo(str(fifo))
                os.mkfifo(str(csv_fifo))
                with self.assertRaisesRegex(ValueError, r"pipe\.lib is not a file\."):
                    library.load(fifo)
                with self.assertRaisesRegex(DeckError, r"pipe\.csv is not a file\."):
                    _read_points({"id": "SIG1", "shape": "csv", "file": "pipe.csv"}, {}, folder)

            big_lib = folder / "huge.lib"
            big_lib.write_text("* dummy\n")
            big_csv = folder / "huge.csv"
            big_csv.write_text("0,0\n1,1\n")
            real_stat = os.stat
            big_size = 64 * 1024 * 1024 + 1

            def fake_stat(p, *args, **kwargs):
                st = real_stat(p, *args, **kwargs)
                if str(p).endswith(("huge.lib", "huge.csv")):
                    return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, big_size, st.st_atime, st.st_mtime, st.st_ctime))
                return st

            with mock.patch("os.stat", side_effect=fake_stat):
                with self.assertRaisesRegex(ValueError, r"huge\.lib is larger than 64 MiB\."):
                    library.load(big_lib)
                with self.assertRaisesRegex(DeckError, r"huge\.csv is larger than 64 MiB\."):
                    _read_points({"id": "SIG1", "shape": "csv", "file": "huge.csv"}, {}, folder)

    def test_board_size_refusal_is_not_a_parse_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pcb = Path(tmp) / "vme-wren.kicad_pcb"
            with pcb.open("wb") as f:
                f.truncate(64 * 1024 * 1024 + 1)
            with self.assertRaises(ValueError) as oversized:
                Board(pcb)

            pcb.write_text("(kicad_pcb", encoding="utf-8")
            with self.assertRaises(ValueError) as malformed:
                Board(pcb)

            self.assertEqual(str(oversized.exception), "vme-wren.kicad_pcb is larger than 64 MiB.")
            self.assertEqual(str(malformed.exception), "KiSpice cannot read vme-wren.kicad_pcb: incomplete S-expression. Open it in KiCad and save it again.")

    def test_l7_expr_bracket_depth_limit(self) -> None:
        self.assertEqual(parse("(" * 100 + "1" + ")" * 100)[0], "num")
        for text in ("(" * 101 + "1" + ")" * 101, "(" * 3000):
            with self.assertRaisesRegex(ExprError, "too many brackets"):
                parse(text)

    def test_s2_backup_keeps_same_name_files_outside_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj_dir = root / "proj"
            proj_dir.mkdir()
            d1 = root / "a"
            d2 = root / "b"
            d1.mkdir()
            d2.mkdir()
            f1 = d1 / "sheet.kicad_sch"
            f2 = d2 / "sheet.kicad_sch"
            f1.write_text("one")
            f2.write_text("two")
            project = SimpleNamespace(folder=proj_dir)
            folder, saved = writeback._backup(project, [f1, f2])  # type: ignore[arg-type]
            self.assertNotEqual(saved[f1], saved[f2])
            self.assertEqual(saved[f1].read_text(), "one")
            self.assertEqual(saved[f2].read_text(), "two")
            self.assertTrue(folder.is_dir())


@unittest.skipUnless(KICAD, "KiCad is not installed")
class ServerAndSessionTests(unittest.TestCase):
    def _make_session(self) -> tuple:
        folder = Path(tempfile.mkdtemp(prefix="kispice-srvtest-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        _copy_example(folder)
        session = Session(Project(folder), watch=False)
        self.addCleanup(session.close)
        return folder, session

    def _start_server(self, session: Session, idle: float = 0.0) -> Server:
        server = Server(session, port=0, verbose=False, idle=idle)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.quit(), thread.join(5.0)))
        return server

    def _start_example_server(self) -> Server:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name) / "sensor-board"
        ngrun.copy_project(EXAMPLE, folder)
        session = Session(Project(folder), watch=False)
        self.addCleanup(session.close)
        return self._start_server(session)

    def _poll_job(self, server: Server, job_id: str, timeout: float = 15.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            status, job = _request(server, "GET", "/api/jobs/" + job_id)
            self.assertEqual(status, 200, job)
            if job["status"] != "running":
                self.assertEqual(job["status"], "done", job)
                return job
            time.sleep(0.05)
        self.fail("Job %s did not finish" % job_id)

    def test_checks_job_and_current_rows(self) -> None:
        server = self._start_example_server()
        status, started = _request(server, "POST", "/api/checks", {})
        self.assertEqual(status, 200, started)
        self.assertIsInstance(started, dict)
        self.assertEqual(started["kind"], "checks")
        self.assertTrue(started["id"])
        result = self._poll_job(server, started["id"])["result"]
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), 5)

        status, rows = _request(server, "GET", "/api/checks")
        self.assertEqual(status, 200, rows)
        self.assertIsInstance(rows, list)
        self.assertEqual([(row["name"], row["status"]) for row in rows],
                         [(row["name"], row["status"]) for row in result])
        for row in rows:
            self.assertIs(row["stale"], False)

        post_doc = _api_section("POST /api/checks")
        get_doc = _api_section("GET /api/checks")
        self.assertIn("`GET /api/jobs/ID`", post_doc)
        self.assertNotIn("```json\n[", post_doc)
        self.assertIn("```json\n[", get_doc)
        self.assertIn("`stale`", get_doc)

    def test_json_body_needs_length_but_bodyless_post_does_not(self) -> None:
        server = self._start_example_server()
        body = b'{"changes": {"R4": "47k"}}'
        headers = {"Content-Type": "application/json", "X-KiSpice-Token": server.token}
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            conn.request("POST", "/api/set", body, {**headers, "Content-Length": str(len(body))})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200, resp.read())

            chunked = (
                "POST /api/set HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nX-KiSpice-Token: %s\r\n"
                "Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n"
                % (server.port, server.token, len(body))
            ).encode("ascii") + body + b"\r\n0\r\n\r\n"
            # Send it at once: the server can refuse the headers before reading the chunks.
            with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
                sock.sendall(chunked)
                with http.client.HTTPResponse(sock) as refused:
                    refused.begin()
                    self.assertEqual(refused.status, 400)
                    self.assertEqual(json.loads(refused.read())["error"], "the request needs a Content-Length")

            # request() would add Content-Length: 0 even without a body.
            conn.putrequest("POST", "/api/checks")
            conn.putheader("X-KiSpice-Token", server.token)
            conn.endheaders()
            resp = conn.getresponse()
            data = json.loads(resp.read())
            self.assertEqual(resp.status, 200, data)
            self.assertEqual(data["kind"], "checks")
            self.assertTrue(data["id"])
        finally:
            conn.close()
        self._poll_job(server, data["id"])

        access = _api_section("Access")
        self.assertIn("`Content-Length` in bytes", access)
        self.assertIn("Chunked transfer is not supported.", access)
        self.assertIn("Bodyless calls do not need these headers.", access)

    def test_fault_finder_example_counts(self) -> None:
        server = self._start_example_server()
        session = server.session
        bench = copy.deepcopy(session.project.bench)
        bench["readings"] = {"V(+5V)": 5.0, "V(/AMP_OUT)": 0.2}
        status, state = _request(server, "PUT", "/api/bench", {"rev": session.rev, "bench": bench})
        self.assertEqual(status, 200, state)
        faults = list_faults(session.project)
        self.assertEqual(Counter(fault.kind for fault in faults),
                         {"dead": 5, "open": 38, "short": 27, "supply": 1, "turned": 3, "value": 20})
        self.assertEqual(len(faults), 94)

        status, started = _request(server, "POST", "/api/debug/find", {"seconds": 60})
        self.assertEqual(status, 200, started)
        job = self._poll_job(server, started["id"], timeout=75.0)
        self.assertEqual(job["kind"], "find")
        result = job["result"]
        counts = (job["done"], job["total"], result["searched"], result["total"])
        self.assertEqual(counts, (len(faults),) * 4)
        self.assertEqual(result["left"], 0)
        self.assertEqual(result["failed"], [])

        docs = _api_section("POST /api/debug/find")
        example = json.loads(docs.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual((example["done"], example["total"], example["result"]["searched"], example["result"]["total"]), counts)
        self.assertIn("shipped sensor-board example", docs)

    def test_op_refresh_does_not_save_a_run(self) -> None:
        server = self._start_example_server()
        body = {"analysis": {"type": "tran", "stop": "1m"}, "live": False, "currents": True}
        status, runs = _request(server, "GET", "/api/runs")
        self.assertEqual(status, 200, runs)
        before = {run["id"] for run in runs}

        status, started = _request(server, "POST", "/api/op", body)
        self.assertEqual(status, 200, started)
        job = self._poll_job(server, started["id"])
        self.assertEqual(job["kind"], "op")
        self.assertNotIn("run", job["result"] or {})
        status, op = _request(server, "GET", "/api/op")
        self.assertEqual(status, 200, op)
        self.assertIs(op["ok"], True, op)
        self.assertAlmostEqual(op["voltages"]["+5V"], 5.0, delta=0.05)
        status, runs = _request(server, "GET", "/api/runs")
        self.assertEqual(status, 200, runs)
        self.assertEqual({run["id"] for run in runs}, before)

        status, started = _request(server, "POST", "/api/run", body)
        self.assertEqual(status, 200, started)
        job = self._poll_job(server, started["id"])
        self.assertEqual(job["kind"], "run")
        status, runs = _request(server, "GET", "/api/runs")
        self.assertEqual(status, 200, runs)
        new_runs = [(run["id"], run["analysis"]["type"]) for run in runs if run["id"] not in before]
        self.assertEqual(new_runs, [(job["result"]["run"], "tran")])

        op_doc = _api_section("POST /api/op")
        run_doc = _api_section("POST /api/run")
        self.assertIn("`GET /api/op`", op_doc)
        for field in ('"analysis"', '"live"', '"currents"', '"result": {"run":'):
            self.assertNotIn(field, op_doc)
            self.assertIn(field, run_doc)

    def test_spectrum_csv_names_unstepped_trace(self) -> None:
        server = self._start_example_server()
        status, started = _request(server, "POST", "/api/run", {"analysis": {"type": "tran", "stop": "1m"}})
        self.assertEqual(status, 200, started)
        run_id = self._poll_job(server, started["id"])["result"]["run"]
        path = "/api/runs/%d/spectrum" % run_id
        body = {"expr": "V(/OUT)"}
        status, spectrum = _request(server, "POST", path, body)
        self.assertEqual(status, 200, spectrum)
        self.assertEqual([trace["label"] for trace in spectrum["traces"]], [""])

        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json", "X-KiSpice-Token": server.token}
            conn.request("POST", path + "/csv", json.dumps(body).encode("utf-8"), headers)
            resp = conn.getresponse()
            text = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200, text)
            self.assertEqual(resp.getheader("Content-Type"), "text/csv; charset=utf-8")
            head, *rows = text.splitlines()
            self.assertEqual(head, "frequency,V(/OUT)")
            self.assertAlmostEqual(max(float(row.split(",")[1]) for row in rows), max(spectrum["traces"][0]["y"]))
        finally:
            conn.close()

    def test_spectrum_csv_writes_arithmetic_headers_as_text(self) -> None:
        server = self._start_example_server()
        status, started = _request(server, "POST", "/api/run", {"analysis": {"type": "tran", "stop": "1m"}})
        self.assertEqual(status, 200, started)
        run_id = self._poll_job(server, started["id"])["result"]["run"]
        path = "/api/runs/%d/spectrum/csv" % run_id
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        try:
            headers = {"Content-Type": "application/json", "X-KiSpice-Token": server.token}
            for expr in ("  =1+2", "+1+2", "-1+2", "\t1+2", "\n1+2", "\r=1+2"):
                with self.subTest(expr=expr):
                    conn.request("POST", path, json.dumps({"expr": expr}).encode("utf-8"), headers)
                    resp = conn.getresponse()
                    text = resp.read().decode("utf-8")
                    self.assertEqual(resp.status, 200, text)
                    rows = csv.reader(io.StringIO(text, newline=""))
                    self.assertEqual(next(rows), ["frequency", "'" + expr])
                    self.assertEqual(len(next(rows)), 2)
        finally:
            conn.close()

    def test_m2_checks_stop_when_cancelled(self) -> None:
        _, session = self._make_session()
        bench = copy.deepcopy(session.project.bench)
        bench["checks"] = [
            {"name": "Slow", "expr": "V(/OUT)", "min": 0, "analysis": {"type": "tran", "stop": "5", "step": "1u", "max_step": "1u"}},
            {"name": "Fast", "expr": "V(+5V)", "min": 4, "analysis": {"type": "op"}},
        ]
        session.set_bench(bench, session.rev)
        job = session.start_checks()
        time.sleep(0.3)
        session.stop(job.id)
        self.assertTrue(job.finished.wait(5.0))
        self.assertEqual(job.status, "stopped")

        # Also check run_checks skips remaining groups once cancel is set.
        calls: list = []
        cancel = threading.Event()
        cancel.set()

        def fake_run(*args, **kwargs):
            calls.append(args)
            raise AssertionError("should not run")

        with self.assertRaises(EngineError):
            checks.run_checks(SimpleNamespace(run=fake_run), session.project, cancel=cancel)  # type: ignore[arg-type]
        self.assertEqual(calls, [])

    def test_m3_save_during_reload_marks_changed(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="kispice-m3-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        _copy_example(folder)
        sch = folder / "sensor-board.kicad_sch"
        original_netlist = kicad.Exports.netlist
        calls = [0]

        def wrapped_netlist(self_exp):
            out = original_netlist(self_exp)
            calls[0] += 1
            text = sch.read_text(encoding="utf-8")
            updated = text.replace('"100k"', '"220k"', 1)
            self.assertNotEqual(text, updated)
            sch.write_text(updated, encoding="utf-8")
            st = os.stat(str(sch))
            os.utime(str(sch), ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            return out

        with mock.patch.object(kicad.Exports, "netlist", wrapped_netlist):
            project = Project(folder)
        self.assertEqual(calls[0], 1)
        self.assertTrue(project.changed(), "save during reload was not noticed")

    def test_m4_writeback_rolls_back_on_second_replace_failure(self) -> None:
        folder, session = self._make_session()
        project = session.project
        main_sch = project.root
        sub_sch = folder / "sub.kicad_sch"
        sub_uid = "11111111-2222-3333-4444-555555555555"
        sub_text = '(kicad_sch (version 20231120) (symbol (uuid "%s") (property "Value" "1k")))\n' % sub_uid
        sub_sch.write_text(sub_text, encoding="utf-8")
        main_before = main_sch.read_text(encoding="utf-8")

        project.schematic.pages.append(Page("/sub/", "/sub", sub_sch, "2", symbols=[PlacedSymbol("R99", 1, sub_uid, "Device:R", "1k", 0, 0, (0, 0, 1, 1))]))
        project.schematic.files.append(sub_sch)
        project._mark = project.mark()
        project.design.components["R99"] = SimpleNamespace(ref="R99", value="1k")  # type: ignore[assignment]
        project.models["R4"].params["R"].value = 220000.0
        project.models["R99"] = Model("R99", "R", "resistor", "test", params={"R": Param(2200.0, "ohm")})
        project.bench["parts"]["R4"] = {"params": {"R": 220000.0}}
        project.bench["parts"]["R99"] = {"params": {"R": 2200.0}}
        bench_before = copy.deepcopy(project.bench)

        real_replace = os.replace
        count = [0]

        def fail_second(src, dst):
            count[0] += 1
            if count[0] == 2:
                raise OSError("simulated failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=fail_second):
            with self.assertRaises(writeback.WriteBackError) as ctx:
                writeback.apply(project, ["R4", "R99"])

        self.assertEqual(count[0], 2)
        msg = str(ctx.exception)
        self.assertIn("nothing changed", msg.lower())
        self.assertIn(writeback.BACKUPS, msg)
        self.assertEqual(main_sch.read_text(encoding="utf-8"), main_before)
        self.assertEqual(sub_sch.read_text(encoding="utf-8"), sub_text)
        self.assertEqual(project.bench, bench_before)
        self.assertEqual(list(folder.glob(".kispice-*")), [])

    def test_writeback_refuses_legacy_root_with_child_sheet(self) -> None:
        # oldfiles P1: KiCad 6 symbol_instances on root disables child write-back and refuses apply without backup.
        folder, session = self._make_session()
        project = session.project
        main_sch = project.root
        legacy_root = '(kicad_sch (version 20211123) (symbol_instances (path "/")))\n'
        main_sch.write_text(legacy_root, encoding="utf-8")
        sub_sch = folder / "channel.kicad_sch"
        sub_uid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        sub_text = '(kicad_sch (version 20231120) (symbol (uuid "%s") (property "Value" "10k")))\n' % sub_uid
        sub_sch.write_text(sub_text, encoding="utf-8")
        project.schematic.pages.append(Page("/ch1/", "/ch1", sub_sch, "2", symbols=[PlacedSymbol("R101", 1, sub_uid, "Device:R", "10k", 0, 0, (0, 0, 1, 1))]))
        project.schematic.files.append(sub_sch)
        project._mark = project.mark()
        project.design.components["R101"] = SimpleNamespace(ref="R101", value="10k")  # type: ignore[assignment]
        project.models["R101"] = Model("R101", "R", "resistor", "test", params={"R": Param(22000.0, "ohm")})
        project.bench["parts"]["R101"] = {"params": {"R": 22000.0}}

        rows = writeback.plan(project, ["R101"])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["problem"], "This schematic has the file format of KiCad 6. Open it in KiCad and save it once.")
        with self.assertRaises(writeback.WriteBackError) as ctx:
            writeback.apply(project, ["R101"])
        self.assertIn("KiCad 6", str(ctx.exception))
        self.assertEqual(main_sch.read_text(encoding="utf-8"), legacy_root)
        self.assertEqual(sub_sch.read_text(encoding="utf-8"), sub_text)
        self.assertFalse((folder / writeback.BACKUPS).exists())

    def test_writeback_shared_sheet_conflict_and_also(self) -> None:
        # oldfiles N1 & P2: conflicting edits on one shared UUID are rejected; identical edits succeed; also lists sibling refs.
        folder, session = self._make_session()
        project = session.project
        sub_sch = folder / "channel.kicad_sch"
        sub_uid = "12345678-1234-1234-1234-1234567890ab"
        sub_text = '(kicad_sch (version 20231120) (symbol (uuid "%s") (property "Value" "10k")))\n' % sub_uid
        sub_sch.write_text(sub_text, encoding="utf-8")
        project.schematic.pages.append(Page("/ch1/", "/ch1", sub_sch, "2", symbols=[PlacedSymbol("R101", 1, sub_uid, "Device:R", "10k", 0, 0, (0, 0, 1, 1))]))
        project.schematic.pages.append(Page("/ch2/", "/ch2", sub_sch, "3", symbols=[PlacedSymbol("R201", 1, sub_uid, "Device:R", "10k", 0, 0, (0, 0, 1, 1))]))
        project.schematic.files.append(sub_sch)
        project._mark = project.mark()
        for ref, val in (("R101", 33000.0), ("R201", 47000.0)):
            project.design.components[ref] = SimpleNamespace(ref=ref, value="10k")  # type: ignore[assignment]
            project.models[ref] = Model(ref, "R", "resistor", "test", params={"R": Param(val, "ohm")})
            project.bench["parts"][ref] = {"params": {"R": val}}
        bench_before = copy.deepcopy(project.bench)

        single = writeback.plan(project, ["R101"])
        self.assertEqual(single[0]["also"], ["R201"])
        with self.assertRaises(writeback.WriteBackError) as ctx:
            writeback.apply(project, ["R101", "R201"])
        self.assertEqual(str(ctx.exception), "R101 and R201 share a symbol in channel.kicad_sch. Select one value to write, or give both the same value.")
        self.assertEqual(sub_sch.read_text(encoding="utf-8"), sub_text)
        self.assertEqual(project.bench, bench_before)
        self.assertFalse((folder / writeback.BACKUPS).exists())

        # Identical values on the shared UUID are allowed.
        project.models["R201"].params["R"].value = 33000.0
        project.bench["parts"]["R201"]["params"]["R"] = 33000.0
        res = writeback.apply(project, ["R101", "R201"])
        self.assertIn('"33k"', sub_sch.read_text(encoding="utf-8"))
        self.assertEqual(len(res["changes"]), 2)

    def test_sheets_writeback_shared_symbol_conflict_and_alias(self) -> None:
        folder, session = self._make_session()
        project = session.project
        ch_sch = folder / "channel.kicad_sch"
        uid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        ch_text = '(kicad_sch (version 20231120) (symbol (uuid "%s") (property "Value" "1k")))\n' % uid
        ch_sch.write_text(ch_text, encoding="utf-8")

        project.schematic.pages.append(Page("/ch1/", "/ch1", ch_sch, "2", symbols=[PlacedSymbol("R98", 1, uid, "Device:R", "1k", 0, 0, (0, 0, 1, 1))]))
        project.schematic.pages.append(Page("/ch2/", "/ch2", ch_sch, "3", symbols=[PlacedSymbol("R99", 1, uid, "Device:R", "1k", 0, 0, (0, 0, 1, 1))]))
        project.schematic.files.append(ch_sch)
        project._mark = project.mark()
        for ref in ("R98", "R99"):
            comp = copy.copy(project.design.components["R4"])
            comp.ref = ref
            comp.value = "1k"
            project.design.components[ref] = comp
        project.models["R98"] = Model("R98", "R", "resistor", "test", params={"R": Param(3000.0, "ohm")})
        project.models["R99"] = Model("R99", "R", "resistor", "test", params={"R": Param(4000.0, "ohm")})
        project.bench["parts"] = {"R98": {"params": {"R": 3000.0}}, "R99": {"params": {"R": 4000.0}}}
        bench_before = copy.deepcopy(project.bench)

        planned = {c["ref"]: c for c in writeback.plan(project)}
        self.assertEqual(planned["R98"]["also"], ["R99"])
        self.assertEqual(planned["R99"]["also"], ["R98"])

        with self.assertRaises(writeback.WriteBackError) as ctx:
            writeback.apply(project, ["R98", "R99"])
        self.assertEqual(
            str(ctx.exception),
            "R98 and R99 share a symbol in channel.kicad_sch. Select one value to write, or give both the same value.",
        )
        self.assertEqual(ch_sch.read_text(encoding="utf-8"), ch_text)
        self.assertFalse((folder / writeback.BACKUPS).exists())
        self.assertEqual(project.bench, bench_before)

        def fake_reload() -> None:
            project._mark = project.mark()

        with mock.patch.object(project, "reload", side_effect=fake_reload):
            writeback.apply(project, ["R98"])
        self.assertIn('(property "Value" "3k")', ch_sch.read_text(encoding="utf-8"))
        self.assertNotIn("R98", project.bench["parts"])
        self.assertIn("R99", project.bench["parts"])

        ch_sch.write_text(ch_text, encoding="utf-8")
        project._mark = project.mark()
        project.models["R98"].params["R"].value = 3000.0
        project.models["R99"].params["R"].value = 3000.0
        project.bench["parts"] = {"R98": {"params": {"R": 3000.0}}, "R99": {"params": {"R": 3000.0}}}
        with mock.patch.object(project, "reload", side_effect=fake_reload):
            writeback.apply(project, ["R98", "R99"])
        self.assertIn('(property "Value" "3k")', ch_sch.read_text(encoding="utf-8"))
        self.assertEqual(project.bench["parts"], {})

    def test_l2_upload_does_not_follow_dangling_link(self) -> None:
        folder, session = self._make_session()
        outside = Path(tempfile.mkdtemp(prefix="kispice-outside-"))
        self.addCleanup(shutil.rmtree, str(outside), True)
        target_outside = outside / "created.lib"
        models_dir = folder / "kispice-models"
        models_dir.mkdir(exist_ok=True)
        link = models_dir / "ln.lib"
        os.symlink(str(target_outside), str(link))

        res = session.upload("ln.lib", b"* safe model\n")
        self.assertFalse(target_outside.exists(), "upload followed dangling symlink")
        self.assertEqual(res["path"], "kispice-models/ln-2.lib")
        self.assertEqual((models_dir / "ln-2.lib").read_bytes(), b"* safe model\n")

    def test_upload_gives_the_models_of_the_file_or_the_reason(self) -> None:
        _, session = self._make_session()
        rows = b"# GHz S RI R 50\n" + b"\n".join(b"%d 0 0 1 0 1 0 0 0" % f for f in (1, 2, 3))
        good = session.upload("a b.s2p", rows)
        self.assertEqual((good["path"], [m["name"] for m in good["models"]], good["error"]), ("kispice-models/a_b.s2p", ["series", "shunt", "ports"], ""))
        bad = session.upload("bad.S2P", b"# GHz S RI R 50\n1 0 0 what")
        self.assertEqual(bad, {"path": "kispice-models/bad.S2P", "models": [], "error": "KiSpice cannot read this line of the file: 1 0 0 what"})
        self.assertEqual(session.upload("table.csv", b"0,1\n1,2\n"), {"path": "kispice-models/table.csv", "models": [], "error": ""})
        self.assertEqual(session.model_files(), [good, bad])
        self.assertEqual(session.model_files("NO SUCH PART"), [good, bad])
        with self.assertRaisesRegex(ValueError, "KiSpice reads the files"):
            session.upload("a.osdi", b"")

    def test_l3_failed_bench_save_keeps_state(self) -> None:
        _, session = self._make_session()
        session.set_values({"R4": "47k"})
        rev = session.rev
        undo_len = len(session._undo)
        redo_len = len(session._redo)
        bench_before = copy.deepcopy(session.project.bench)

        with mock.patch.object(benchmod, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                session.undo()
        self.assertEqual(session.rev, rev)
        self.assertEqual(len(session._undo), undo_len)
        self.assertEqual(len(session._redo), redo_len)
        self.assertEqual(session.project.bench, bench_before)

        with mock.patch.object(benchmod, "save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                session.set_values({"R4": "22k"})
        self.assertEqual(session.rev, rev)
        self.assertEqual(len(session._undo), undo_len)
        self.assertEqual(len(session._redo), redo_len)
        self.assertEqual(session.project.bench, bench_before)

    def test_a_deleted_bench_file_is_written_again(self) -> None:
        _, session = self._make_session()
        path = session.project.bench_path
        session.set_bench(session.project.bench)
        path.unlink()
        session.check_files()
        session.check_files()
        page = copy.deepcopy(session.project.bench)
        page["temperature"] = 42
        session.set_bench(page, rev=session.rev)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["temperature"], 42)

    def test_failed_bench_reload_blocks_stale_page_save(self) -> None:
        _, session = self._make_session()
        path = session.project.bench_path
        session.set_bench(session.project.bench)
        rev = session.rev
        page = copy.deepcopy(session.project.bench)
        page["probes"].append("V(/VIN)")
        external = dict(session.project.bench, temperature=42, vars=[{"name": "K1", "value": "10k", "low": "100k", "high": "1k"}])
        edited = (json.dumps(external, indent=4) + "\n").encode("utf-8")
        path.write_bytes(edited)

        session.check_files()
        session.check_files()
        self.assertEqual(session.rev, rev)
        self.assertIn("K1: low must be below high", session.messages[-1]["text"])
        with self.assertRaises(Conflict):
            session.set_bench(page, rev=rev)
        self.assertEqual(path.read_bytes(), edited)

        external["vars"][0]["high"] = "200k"
        path.write_bytes(json.dumps(external).encode("utf-8"))
        with self.assertRaises(Conflict):
            session.set_bench(page, rev=rev)
        with mock.patch.object(session, "refresh"):
            session.check_files()
            session.check_files()
        page = copy.deepcopy(session.project.bench)
        page["probes"].append("V(/VIN)")
        session.set_bench(page, rev=session.rev)
        saved = benchmod.load(path)
        self.assertEqual(saved["temperature"], 42)
        self.assertEqual(saved["vars"], external["vars"])
        self.assertEqual(saved["probes"], page["probes"])

    def test_l4_refused_request_closes_connection(self) -> None:
        _, session = self._make_session()
        server = self._start_server(session)
        body = ("GET / HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % server.port).encode("ascii")
        req = (
            "POST /api/info HTTP/1.1\r\n"
            "Host: 127.0.0.1:%d\r\n"
            "Origin: http://evil.example\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: %d\r\n\r\n" % (server.port, len(body))
        ).encode("ascii") + body
        with socket.create_connection(("127.0.0.1", server.port), timeout=5) as sock:
            sock.sendall(req)
            chunks = []
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                chunks.append(part)
        raw = b"".join(chunks)
        self.assertEqual(raw.count(b"HTTP/1.1 "), 1, raw)
        self.assertTrue(raw.startswith(b"HTTP/1.1 403 "))
        self.assertIn(b"connection: close", raw.lower())

    def test_l5_stopped_run_and_study_delete_their_folder(self) -> None:
        _, session = self._make_session()
        long = {"type": "tran", "stop": "5", "step": "1u", "max_step": "1u"}
        for start in (lambda: session.start_run(long), lambda: start_sweep(session, "R4", 1e4, 1e5, 3, analysis=long)):
            job = start()
            end = time.monotonic() + 5
            while not list(session.folder.glob("run*")) and time.monotonic() < end:
                time.sleep(0.02)
            self.assertNotEqual(list(session.folder.glob("run*")), [])
            session.stop(job.id)
            self.assertTrue(job.finished.wait(5.0))
            self.assertEqual(job.status, "stopped")
            self.assertEqual(list(session.folder.glob("run*")), [])

    def _open(self, cache: Path, folder: Path) -> "tuple[subprocess.Popen, str]":
        """Start the program. Return the process and the first line."""
        proc = subprocess.Popen([sys.executable, "-m", "kispice", "open", "--no-browser", "--no-link", str(folder)], cwd=str(EXAMPLE.parent.parent),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, KISPICE_CACHE=str(cache)), text=True)
        self.addCleanup(lambda: (proc.poll() is None and proc.kill(), proc.communicate()))
        return proc, proc.stdout.readline().strip()

    def _folders(self) -> "list[Path]":
        """Return a new cache and a copy of the example."""
        cache, folder = (Path(tempfile.mkdtemp(prefix="kispice-end-")) for _ in range(2))
        for path in (cache, folder):
            self.addCleanup(shutil.rmtree, str(path), True)
        return [cache, _copy_example(folder)]

    def test_a_project_opens_once(self) -> None:
        cache, folder = self._folders()
        first, line = self._open(cache, folder)
        address = line.split()[-1]
        self.assertIn("KiSpice shows sensor-board at http://127.0.0.1:", line)
        (note,) = (cache / "open").iterdir()
        if os.name != "nt":
            self.assertEqual(note.stat().st_mode & 0o777, 0o600)
        second, line = self._open(cache, folder / "sensor-board.kicad_pcb")
        self.assertEqual((line, second.wait(timeout=10.0)), ("KiSpice already shows sensor-board at " + address, 0))
        old = note.read_text(encoding="utf-8")
        _call(address, "/api/quit")
        first.wait(timeout=5.0)
        self.assertFalse(note.exists())
        note.write_text(old, encoding="utf-8")  # the note of a program that did not end well
        third, line = self._open(cache, folder)
        self.assertIn("KiSpice shows sensor-board at ", line)
        self.assertNotIn(address, line)
        _call(line.split()[-1], "/api/quit")
        third.wait(timeout=5.0)

    def _end_during_run(self, end: "Callable[[subprocess.Popen, str], None]") -> None:
        """Start the program, start a run of many seconds, and end the program. Nothing may stay: no process and no folder."""
        cache, folder = self._folders()
        proc, line = self._open(cache, folder)
        address = line.split()[-1]
        self.assertTrue(address.startswith("http://127.0.0.1:"), address)
        self.assertEqual(len(list((cache / "runs").glob("session-*"))), 1)
        _call(address, "/api/run", {"analysis": {"type": "tran", "stop": "5", "step": "1u", "max_step": "1u"}})
        workers: list = []
        limit = time.monotonic() + 5
        while not list((cache / "runs").glob("session-*/run*/*/data.bin")) and time.monotonic() < limit:
            time.sleep(0.02)
        if shutil.which("pgrep"):
            workers = [int(n) for n in subprocess.run(["pgrep", "-P", str(proc.pid)], capture_output=True, text=True).stdout.split()]
            self.assertNotEqual(workers, [])
        end(proc, address)
        proc.wait(timeout=5.0)
        self.assertEqual(list((cache / "runs").glob("session-*")), [])
        for pid in workers:
            self.assertTrue(_wait_dead(pid), "a worker stayed alive")

    def test_l5_quit_during_a_run(self) -> None:
        self._end_during_run(lambda proc, address: _call(address, "/api/quit"))

    @unittest.skipIf(os.name == "nt", "Windows has no signals")
    def test_l5_signal_during_a_run(self) -> None:
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=number):
                self._end_during_run(lambda proc, address: proc.send_signal(number))

    def test_l6_full_event_queue_closes_stream_and_idle_waits(self) -> None:
        _, session = self._make_session()
        server = self._start_server(session, idle=0.5)
        req = (
            "GET /api/events HTTP/1.1\r\n"
            "Host: 127.0.0.1:%d\r\n"
            "X-KiSpice-Token: %s\r\n\r\n" % (server.port, server.token)
        ).encode("ascii")
        sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
        try:
            sock.sendall(req)
            head = b""
            while b"event: hello" not in head:
                part = sock.recv(4096)
                if not part:
                    break
                head += part
            self.assertIn(b"event: hello", head)
            # Server must not stop for idle while the page stream is open.
            time.sleep(5.3)
            self.assertFalse(server._ending.is_set(), "idle ended server while a page was open")
            # Overflow the listener queue (2000 events) while not reading the socket. The buffers of a socket can take 10 MB, that is 1000 more events.
            for i in range(8000):
                session.emit("note", {"i": i, "text": "x" * 10000})
            sock.settimeout(3.0)
            while sock.recv(65536):
                pass
        finally:
            sock.close()

    def test_l7_bad_input_gives_a_text(self) -> None:
        _, session = self._make_session()
        server = self._start_server(session)
        cases = [
            (400, "GET", "/api/trace?run=1&expr=V(/OUT)&n=inf", None, b""),
            (400, "GET", "/api/trace?run=1&expr=V(/OUT)&from=nan", None, b""),
            (400, "GET", "/api/at?run=1&expr=V(/OUT)&x=inf", None, b""),
            (400, "POST", "/api/run", {"analysis": 5}, b""),
            (400, "POST", "/api/values", {"run": 1, "exprs": 5}, b""),
            (400, "POST", "/api/writeback", {"refs": 5}, b""),
            (400, "POST", "/api/sweep", {"path": "R4", "values": 5}, b""),
            (400, "POST", "/api/run", None, b'{"analysis": NaN}'),
            (400, "PUT", "/api/bench", None, b'{"bench": {"kispice": 1, "analysis": {"type": "tran", "stop": 1e309}}}'),
            (400, "POST", "/api/heat/compare", None, b'{"rev": "HEAD", "own_bench": "false"}'),
            (400, "POST", "/api/run", None, b"[" * 100000),
        ]
        psu = {"id": "PSU1", "type": "psu", "plus": "+12V"}
        for bench in ({"sources": [5]}, {"probes": [5]}, {"analysis": 5}, {"analysis": {"type": []}}, {"ground": 5}, {"models": [5]}, {"models": [{"match": 5}]}, {"vars": [{"name": 5}]},
                      {"sources": [dict(psu, id=None)]}, {"sources": [dict(psu, type=[])]}, {"sources": [dict(psu, plus=[5])]}, {"sources": [dict(psu, type="generator", points=[5])]},
                      {"sources": [dict(psu, type="generator", file=5)]}, {"sources": [dict(psu, volts=10 ** 400)]}):
            cases.append((422, "PUT", "/api/bench", {"bench": bench, "rev": session.rev}, b""))
        cases.append((400, "PUT", "/api/bench", None, b'{"bench": {"temperature": 1e999}, "rev": %d}' % session.rev))
        for wanted, method, path, body, raw in cases:
            with self.subTest(path=path, body=str(body)[:80], raw=raw[:80]):
                status, data = _request(server, method, path, body=body, raw_body=raw)
                self.assertEqual((status, bool(data.get("error"))), (wanted, True))

    def test_download_of_a_project_with_a_chinese_name(self) -> None:
        folder = Path(tempfile.mkdtemp(prefix="kispice-name-"))
        self.addCleanup(shutil.rmtree, str(folder), True)
        for f in EXAMPLE.glob("[!~]*.kicad_*"):
            shutil.copy(str(f), str(folder / f.name.replace("sensor-board", "測試板")))
        session = Session(Project(folder), watch=False)
        self.addCleanup(session.close)
        server = self._start_server(session)
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/deck", headers={"Host": "127.0.0.1:%d" % server.port, "X-KiSpice-Token": server.token})
        answer = conn.getresponse()
        self.assertEqual(answer.status, 200)
        self.assertEqual(answer.getheader("Content-Disposition"), "attachment; filename=\"_.cir\"; filename*=UTF-8''%E6%B8%AC%E8%A9%A6%E6%9D%BF.cir")
        self.assertIn(b".end", answer.read().lower())

    def test_csv_rigol_scale_nan_and_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            rigol = folder / "rigol.csv"
            rigol.write_text("X,CH1,Start,Increment,\nSecond,Volt,-0.001,0.0005,\n0,1.0,,\n1,2.0,,\n2,3.0,,\n", encoding="utf-8")
            pts = _read_points({"id": "SIG1", "shape": "csv", "file": "rigol.csv"}, {}, folder)
            self.assertEqual(len(pts), 3)
            self.assertAlmostEqual(pts[0][0], -0.001, places=9)
            self.assertAlmostEqual(pts[1][0], -0.0005, places=9)
            self.assertAlmostEqual(pts[2][0], 0.0, places=9)

            bad = folder / "nan.csv"
            for val in ("NaN", "inf", "-inf"):
                bad.write_text("0,1.0\n1,%s\n" % val, encoding="utf-8")
                with self.assertRaises(DeckError) as ctx:
                    _read_points({"id": "SIG1", "shape": "csv", "file": "nan.csv"}, {}, folder)
                self.assertEqual(str(ctx.exception), "SIG1: line 2 has a value that is not a number.")

            for raw in ("", "   "):
                with self.assertRaises(DeckError) as ctx:
                    _read_points({"id": "SIG1", "shape": "csv", "file": raw}, {}, folder)
                self.assertEqual(str(ctx.exception), "SIG1: choose a CSV file.")


if __name__ == "__main__":
    unittest.main()
