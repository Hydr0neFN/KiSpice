"""Unit tests for kispice.features.emi (HTTP routes and command "emi")."""

from __future__ import annotations

import contextlib
import csv
import http.client
import io
import json
import math
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from kispice.__main__ import parser
from kispice.api import Problem, Raw
from kispice.expr import Wave
from kispice.features import emi as emi_feature
from kispice.kicad import cli as kicad
from kispice.kicad.board import Board
from kispice.kicad.design import Component, Design, Pin
from kispice.parts.model import rise
from kispice.server import Server
from kispice.session import RunSet, Session
from kispice.sim.emi_compare import level
from kispice.sim.studies import Step
from tests import ngrun
from tests.test_currents import _pad_fp, _rect_edge

BUCK = Path(__file__).resolve().parent.parent / "examples" / "buck-converter"


def _board_text(pad_x: float = 10.0, pad_y: float = 10.0, trace_end_x: float = 20.0, shift_x: float = 0.0, shift_y: float = 0.0) -> str:
    px = pad_x + shift_x
    py = pad_y + shift_y
    tx = trace_end_x + shift_x
    edge = (
        f'  (gr_rect (start {shift_x} {shift_y}) (end {shift_x + 30.0} {shift_y + 30.0})'
        ' (stroke (width 0.1) (type default)) (fill none) (layer "Edge.Cuts"))\n'
    ) if (shift_x or shift_y) else _rect_edge(30.0, 30.0)
    body = (
        _pad_fp("R1", "1", px, py, 1.0, 1.0, net='1 "N1"')
        + _pad_fp("R1", "2", tx, py, 1.0, 1.0, net='2 "GND"')
        + _pad_fp("C1", "1", px, py + 10.0, 1.0, 1.0, net='1 "N1"')
        + _pad_fp("C1", "2", tx, py + 10.0, 1.0, 1.0, net='2 "GND"')
        + f'  (segment (start {px} {py}) (end {px} {py + 10.0}) (width 0.5) (layer "F.Cu") (net 1))\n'
        + f'  (segment (start {tx} {py}) (end {tx} {py + 10.0}) (width 0.5) (layer "F.Cu") (net 2))\n'
    )
    return (
        '(kicad_pcb (version 20221018) (generator pcbnew)\n'
        '  (general (thickness 1.6))\n'
        '  (layers\n'
        '    (0 "F.Cu" signal)\n'
        '    (31 "B.Cu" signal)\n'
        '    (44 "Edge.Cuts" user)\n'
        '  )\n'
        '  (net 0 "")\n'
        '  (net 1 "N1")\n'
        '  (net 2 "GND")\n'
        + edge
        + body
        + ')\n'
    )


def _design() -> Design:
    d = Design(name="test", ground="GND")
    for ref, pins in (("R1", [("1", "N1"), ("2", "GND")]), ("C1", [("1", "N1"), ("2", "GND")])):
        comp = Component(ref=ref, value="")
        d.components[ref] = comp
        for num, net in pins:
            pin = Pin(ref=ref, number=num, name="", type="passive", net=net)
            comp.pins[num] = pin
            d.nets.setdefault(net, []).append(pin)
    return d


def _square_wave_currents(f0: float = 500e3, amp: float = 1.0, periods: int = 5):
    period = 1.0 / f0
    t_end = periods * period
    n = periods * 32
    ts = [i * t_end / n for i in range(n + 1)]
    r_vals = [amp * math.sin(2.0 * math.pi * f0 * t) for t in ts]
    c_vals = [-v for v in r_vals]
    return {
        "R1.1": Wave(ts, r_vals),
        "R1.2": Wave(ts, c_vals),
        "C1.1": Wave(ts, c_vals),
        "C1.2": Wave(ts, r_vals),
    }


class _FakeProject:
    def __init__(self, folder: Path, has_board: bool = True):
        self.folder = folder
        self.name = "testproj"
        self.root = folder / "testproj.kicad_sch"
        self.bench_path = folder / "testproj.kispice.json"
        self.bench_mark = kicad.fingerprint([self.bench_path])
        self.board_path = folder / "testproj.kicad_pcb"
        self.lock = threading.RLock()
        self.design = _design()
        self.bench = {"vars": {}, "heat": {"pads": {}}, "sources": [], "loads": []}
        self._board_cache = None
        if has_board:
            self.board_path.write_text(_board_text(), encoding="utf-8")

    def board(self):
        if not self.board_path.exists():
            return None
        return Board(self.board_path)


class _FakeResult:
    def __init__(self, design: Design, kind: str = "tran", currents=None, lines=()):
        self.design = design
        self.kind = kind
        self._currents = dict(currents if currents is not None else _square_wave_currents())
        self.deck = SimpleNamespace(
            currents={k: (k, 1.0) for k in self._currents},
            supplies={},
            loads=[],
            generators=[],
            instruments={},
            lines=list(lines),
            sense=None,
        )
        self.models = {}
        self.run = SimpleNamespace(delete=lambda: None)
        self.ok = True

    def trace(self, expr: str) -> Wave:
        key = expr[2:-1]
        return self._currents[key]


def _add_run(session: Session, run_id: int, kind: str = "tran", ok: bool = True, circuit: int = 1) -> RunSet:
    rs = RunSet(run_id, "run", "Transient", {"type": kind}, circuit)
    res = _FakeResult(session.project.design, kind=kind) if ok else None
    step = Step({})
    step.result = res
    rs.steps.append(step)
    session.runs[run_id] = rs
    return rs


def _fake_model(scale_ref):
    class FakeModel:
        def answer(self, height=5.0, area=None, cancel=None, progress=None):
            s = scale_ref["scale"]
            x0, y0 = (area[0], area[1]) if area is not None else (-5.0, -5.0)
            x1, y1 = (area[2], area[3]) if area is not None else (35.0, 35.0)
            dx = (x1 - x0) / 1.0
            dy = (y1 - y0) / 1.0
            peak = round(1.0 * s, 4)
            return {
                "frequency": 500e3,
                "periods": 5,
                "drift": 0.0,
                "side": "front",
                "height": float(height),
                "cap": 3e8,
                "plane": {"layer": "B.Cu", "net": "GND", "share": 0.9, "gap": 1.6},
                "grid": {"nx": 2, "ny": 2, "x0": x0, "y0": y0, "dx": dx, "dy": dy},
                "lines": [
                    {
                        "harmonic": 1,
                        "freq": 500e3,
                        "refused": "",
                        "h": [[peak, peak / 2.0], [peak / 2.0, 0.0]],
                        "hz": [[peak / 2.0, 0.0], [0.0, 0.0]],
                        "peak": peak,
                        "at": [x0, y0],
                        "rest": 0.001,
                    }
                ],
                "loops": [
                    {
                        "parts": ["R1", "C1"],
                        "pins": [["R1.1", "R1.2"], ["C1.1", "C1.2"]],
                        "nets": ["N1", "GND"],
                        "step": 1.0,
                        "rise": 1e-8,
                        "count": 5,
                        "share": 1.0,
                        "knee": 3e7,
                        "area": 10.0 * s,
                        "peak": peak,
                        "at": [x0, y0],
                        "path": [],
                        "refused": "",
                    }
                ],
                "gaps": [],
                "bare": [],
                "open": [],
                "pads": [],
                "notes": [],
            }

    return FakeModel()


def _wait_job(session: Session, job_view: dict) -> dict:
    job = session.jobs[job_view["id"]]
    self_ok = job.finished.wait(timeout=5.0)
    assert self_ok, "job did not finish"
    return job.view(full=True)


def _http(srv: Server, method: str, path: str, body=None):
    headers = {"Host": "127.0.0.1:%d" % srv.port, "X-KiSpice-Token": srv.token}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    return resp.status, resp.getheader("Content-Type"), raw


class TestEmiRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.project = _FakeProject(self.folder)
        self.sim = SimpleNamespace(close=lambda: None)
        self.session = Session(self.project, sim=self.sim, watch=False)

    def tearDown(self):
        self.session.close()
        self.tmp.cleanup()

    def test_validation_and_error_statuses(self):
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        _add_run(self.session, 2, kind="ac", ok=True, circuit=1)
        _add_run(self.session, 3, kind="tran", ok=False, circuit=1)
        _add_run(self.session, 4, kind="tran", ok=True, circuit=0)  # out of date

        bad_bodies = [
            None,
            {},
            {"run": True},
            {"run": "1"},
            {"run": 1, "frequency": -100},
            {"run": 1, "frequency": "500k"},
            {"run": 1, "lines": "bad"},
            {"run": 1, "lines": []},
            {"run": 1, "lines": [100] * 7},
            {"run": 1, "lines": [-1]},
            {"run": 1, "plane": ""},
            {"run": 1, "plane": 123},
            {"run": 1, "side": "top"},
            {"run": 1, "height": 0.5},
            {"run": 1, "height": 51},
            {"run": 1, "height": True},
        ]
        for body in bad_bodies:
            with self.subTest(body=body):
                with self.assertRaises(Problem) as ctx:
                    emi_feature._post_emi(self.session, None, {}, body)
                self.assertEqual(ctx.exception.status, 400)

        with self.assertRaises(Problem) as ctx:
            emi_feature._post_emi(self.session, None, {}, {"run": 99})
        self.assertEqual(ctx.exception.status, 404)

        for rid in (2, 3, 4):
            with self.subTest(run_id=rid):
                with self.assertRaises(Problem) as ctx:
                    emi_feature._post_emi(self.session, None, {}, {"run": rid})
                self.assertEqual(ctx.exception.status, 409)

        # No board file -> 400 with exact text
        self.project.board_path.unlink()
        with self.assertRaises(Problem) as ctx:
            emi_feature._post_emi(self.session, None, {}, {"run": 1})
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(str(ctx.exception), "This project has no board file.")

    def test_defaults_cache_reference_stale_and_csv(self):
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        scale_ref = {"scale": 1.0}
        calls = {"capture": 0, "model": 0, "capture_args": [], "model_args": []}

        def fake_capture(result, board, frequency=None, lines=None, pads=None, cancel=None):
            calls["capture"] += 1
            calls["capture_args"].append((frequency, lines, pads))
            return SimpleNamespace(f0=500e3)

        def fake_model(captured, board, plane="auto", side="front", settings=None, cancel=None, progress=None):
            calls["model"] += 1
            calls["model_args"].append((plane, side))
            return _fake_model(scale_ref)

        with mock.patch.object(emi_feature, "capture", side_effect=fake_capture), mock.patch.object(
            emi_feature, "model", side_effect=fake_model
        ):
            # GET before any run
            self.assertEqual(emi_feature._get_emi(self.session, None, {}, None), {"ready": False})
            # Reference keep without answer -> 404
            with self.assertRaises(Problem) as ctx:
                emi_feature._reference(self.session, None, {}, {"keep": True})
            self.assertEqual(ctx.exception.status, 404)

            # First run with defaults
            jv1 = emi_feature._post_emi(self.session, None, {}, {"run": 1})
            self.assertEqual(jv1["kind"], "emi")
            self.assertEqual(jv1["title"], "Magnetic field")
            done1 = _wait_job(self.session, jv1)
            self.assertEqual(done1["status"], "done")
            self.assertEqual(calls["capture"], 1)
            self.assertEqual(calls["model"], 1)
            self.assertEqual(calls["model_args"][0], ("auto", "front"))

            ans1 = emi_feature._get_emi(self.session, None, {}, None)
            self.assertTrue(ans1["ready"])
            self.assertFalse(ans1["stale"])
            self.assertEqual(ans1["height"], 5.0)
            self.assertEqual(ans1["side"], "front")
            self.assertEqual(ans1["run"], 1)
            self.assertEqual(ans1["board"], "testproj.kicad_pcb")
            self.assertIsNone(ans1["reference"])
            self.assertIsNone(ans1["change"])

            # Second request differing only in height reuses cached model
            jv2 = emi_feature._post_emi(self.session, None, {}, {"run": 1, "height": 10})
            done2 = _wait_job(self.session, jv2)
            self.assertEqual(done2["status"], "done")
            self.assertEqual(calls["capture"], 1)
            self.assertEqual(calls["model"], 1)
            ans2 = emi_feature._get_emi(self.session, None, {}, None)
            self.assertEqual(ans2["height"], 10.0)

            # Keep reference at height=10, side=front
            kept = emi_feature._reference(self.session, None, {}, {"keep": True})
            self.assertIsNotNone(kept["reference"])
            self.assertEqual(kept["reference"]["board"], "testproj.kicad_pcb")
            self.assertEqual(kept["change"]["lines"][0]["change"], 0.0)

            # Different height or side while reference kept -> 409 exact message
            for bad in ({"run": 1, "height": 5}, {"run": 1, "side": "back"}):
                with self.subTest(bad=bad):
                    with self.assertRaises(Problem) as ctx:
                        emi_feature._post_emi(self.session, None, {}, bad)
                    self.assertEqual(ctx.exception.status, 409)
                    self.assertEqual(
                        str(ctx.exception),
                        "The reference has another height or side. Remove the reference first.",
                    )

            # Change a setting that the currents in the copper use, then the board file -> stale becomes True
            for key, value in (("copper", 70), ("thickness", "0.8"), ("pads", {"PSU1+": "J1.1"})):
                with self.subTest(changed=key), mock.patch.dict(self.project.bench["heat"], {key: value}):
                    self.assertTrue(emi_feature._get_emi(self.session, None, {}, None)["stale"])
            self.assertFalse(emi_feature._get_emi(self.session, None, {}, None)["stale"])
            self.project.board_path.write_text(_board_text(pad_x=12.0), encoding="utf-8")
            stale_ans = emi_feature._get_emi(self.session, None, {}, None)
            self.assertTrue(stale_ans["stale"])

            # Re-run omitting height/side/lines -> inherits reference height/side/lines and detects new board
            scale_ref["scale"] = 2.0
            jv3 = emi_feature._post_emi(self.session, None, {}, {"run": 1})
            done3 = _wait_job(self.session, jv3)
            self.assertEqual(done3["status"], "done")
            self.assertEqual(calls["capture"], 2)
            self.assertEqual(calls["model"], 2)
            # lines inherited from reference
            self.assertEqual(calls["capture_args"][1][1], [500e3])

            ans3 = emi_feature._get_emi(self.session, None, {}, None)
            self.assertFalse(ans3["stale"])
            self.assertEqual(ans3["height"], 10.0)
            self.assertEqual(ans3["side"], "front")
            self.assertEqual(ans3["change"]["lines"][0]["change"], round(20.0 * math.log10(2.0), 2))

            # CSV export
            raw_csv = emi_feature._emi_csv(self.session, None, {"line": ["1"]}, None)
            self.assertIsInstance(raw_csv, Raw)
            rows = list(csv.reader(io.StringIO(raw_csv.data.decode("utf-8"))))
            self.assertEqual(rows[0], ["x_mm", "y_mm", "h_a_per_m", "hz_a_per_m", "level_dbua_per_m", "freq_hz"])
            self.assertEqual(len(rows), 5)  # header + 2x2 grid
            self.assertAlmostEqual(float(rows[1][2]), 2.0, places=6)
            self.assertAlmostEqual(float(rows[1][4]), level(2.0), places=2)
            self.assertEqual(rows[4][4], "")  # 0 A/m -> empty level
            self.assertEqual([float(row[-1]) for row in rows[1:]], [ans3["lines"][0]["freq"]] * 4)

            # CSV error cases
            with self.assertRaises(Problem) as ctx:
                emi_feature._emi_csv(self.session, None, {}, None)
            self.assertEqual(ctx.exception.status, 400)
            with self.assertRaises(Problem) as ctx:
                emi_feature._emi_csv(self.session, None, {"line": ["9"]}, None)
            self.assertEqual(ctx.exception.status, 404)

            # Remove reference
            cleared = emi_feature._reference(self.session, None, {}, {"keep": False})
            self.assertIsNone(cleared["reference"])
            self.assertIsNone(cleared["change"])

    def test_a_run_without_all_currents_runs_again(self):
        run = _add_run(self.session, 1)
        run.steps[0].result.deck.sense = {"L1"}  # a circuit with more than 150 pins
        run.steps[0].changes = {"R1": 4700.0}
        again, calls, gone, seen = _FakeResult(self.project.design), [], [], []
        again.run = SimpleNamespace(delete=lambda: gone.append(True))

        def fake_run(project, analysis, expressions, changes, **more):
            calls.append((project, analysis, expressions, changes))
            return again

        def fake_capture(result, *args, **more):
            self.assertFalse(gone)
            seen.append(result)
            return SimpleNamespace(f0=500e3)

        self.sim.run = fake_run
        with mock.patch.object(emi_feature, "capture", side_effect=fake_capture), mock.patch.object(
            emi_feature, "model", side_effect=lambda *args, **more: _fake_model({"scale": 1.0})
        ):
            for height in (5.0, 8.0):  # another height needs no new currents
                done = _wait_job(self.session, emi_feature._post_emi(self.session, None, {}, {"run": 1, "height": height}))
                self.assertEqual(done["status"], "done", done)
        self.assertEqual(calls, [(self.project, run.analysis, None, {"R1": 4700.0})])
        self.assertEqual(seen, [again])
        self.assertEqual(gone, [True])

    def test_http_server_roundtrip(self):
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        model = _fake_model({"scale": 1.0})
        answer = model.answer()
        answer["lines"].append(dict(answer["lines"][0], harmonic=2, freq=1e6,
                                    h=[[1.0, 0.5], [0.5, None]], hz=[[0.5, 0.0], [0.0, None]]))
        srv = Server(self.session, port=0)
        t = threading.Thread(target=srv.run, daemon=True)
        t.start()
        try:
            status, _, raw = _http(srv, "GET", "/api/emi")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw.decode("utf-8")), {"ready": False})

            with mock.patch.object(
                emi_feature, "capture", return_value=SimpleNamespace(f0=500e3)
            ), mock.patch.object(emi_feature, "model", return_value=model), mock.patch.object(model, "answer", return_value=answer):
                status, _, raw = _http(srv, "POST", "/api/emi", {"run": 1})
                self.assertEqual(status, 200)
                jv = json.loads(raw.decode("utf-8"))
                result = _wait_job(self.session, jv)["result"]
                frequency = next(line["freq"] for line in result["lines"] if line["harmonic"] == 2)

            status, _, raw = _http(srv, "POST", "/api/emi/reference", {"keep": True})
            self.assertEqual(status, 200)
            self.assertIsNotNone(json.loads(raw.decode("utf-8"))["reference"])

            status, ctype, raw = _http(srv, "GET", "/api/emi/csv?line=2")
            self.assertEqual(status, 200)
            self.assertIn("text/csv", ctype or "")
            rows = list(csv.reader(io.StringIO(raw.decode("utf-8"))))
            self.assertEqual(rows[0], ["x_mm", "y_mm", "h_a_per_m", "hz_a_per_m", "level_dbua_per_m", "freq_hz"])
            self.assertEqual([float(row[-1]) for row in rows[1:]], [frequency] * 4)
            self.assertEqual(rows[-1][2:5], ["", "", ""])
        finally:
            srv.quit()
            t.join(timeout=2.0)

    def test_m1_huge_numbers_and_bad_heat_settings_return_400(self):
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        huge = 10 ** 400
        for body in (
            {"run": 1, "frequency": huge},
            {"run": 1, "height": huge},
            {"run": 1, "lines": [huge]},
        ):
            with self.subTest(body=body):
                with self.assertRaises(Problem) as ctx:
                    emi_feature._post_emi(self.session, None, {}, body)
                self.assertEqual(ctx.exception.status, 400)

        with mock.patch.dict(self.project.bench["heat"], {"copper": "not-a-number"}):
            with self.assertRaises(Problem) as ctx:
                emi_feature._post_emi(self.session, None, {}, {"run": 1})
            self.assertEqual(ctx.exception.status, 400)

    def test_b1_shifted_board_recomputes_reference_on_union_and_adds_note(self):
        # Shifting the entire board by 60 mm keeps every relative geometry and current identical,
        # so the change of the largest field is 20 * log10(1) = 0.0 dB.
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        jv1 = emi_feature._post_emi(self.session, None, {}, {"run": 1, "frequency": 500e3, "lines": [500e3]})
        self.assertEqual(_wait_job(self.session, jv1)["status"], "done")
        kept = emi_feature._reference(self.session, None, {}, {"keep": True})
        self.assertEqual(kept["change"]["lines"][0]["change"], 0.0)
        self.assertNotIn(emi_feature._BOX_NOTE, kept["change"]["notes"])

        self.project.board_path.write_text(_board_text(shift_x=60.0), encoding="utf-8")
        jv2 = emi_feature._post_emi(self.session, None, {}, {"run": 1, "frequency": 500e3, "lines": [500e3]})
        self.assertEqual(_wait_job(self.session, jv2)["status"], "done")
        ans2 = emi_feature._get_emi(self.session, None, {}, None)
        self.assertIsNotNone(ans2["change"])
        self.assertNotIn("refused", ans2["change"])
        self.assertAlmostEqual(ans2["change"]["lines"][0]["change"], 0.0, delta=0.1)
        self.assertIn(emi_feature._BOX_NOTE, ans2["change"]["notes"])

    def test_m6_non_harmonic_line_adds_note_only_above_1_percent(self):
        # 250 kHz / 500 kHz = 0.5 -> nearest harmonic h=1 (500 kHz). |500-250|/250 = 100% > 1% -> note.
        # 502 kHz / 500 kHz = 1.004 -> nearest harmonic h=1 (500 kHz). |500-502|/502 = 0.4% <= 1% -> no note.
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        with mock.patch.object(emi_feature, "capture", return_value=SimpleNamespace(f0=500e3)), mock.patch.object(
            emi_feature, "model", return_value=_fake_model({"scale": 1.0})
        ):
            jv1 = emi_feature._post_emi(self.session, None, {}, {"run": 1, "lines": [250e3]})
            self.assertEqual(_wait_job(self.session, jv1)["status"], "done")
            ans1 = emi_feature._get_emi(self.session, None, {}, None)
            self.assertIn("250 kHz is not a multiple of 500 kHz. The map shows 500 kHz.", ans1["notes"])

            jv2 = emi_feature._post_emi(self.session, None, {}, {"run": 1, "lines": [502e3]})
            self.assertEqual(_wait_job(self.session, jv2)["status"], "done")
            ans2 = emi_feature._get_emi(self.session, None, {}, None)
            self.assertFalse(any("is not a multiple of" in n for n in ans2["notes"]))

    def test_n1_newer_run_badge_flag(self):
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        with mock.patch.object(emi_feature, "capture", return_value=SimpleNamespace(f0=500e3)), mock.patch.object(
            emi_feature, "model", return_value=_fake_model({"scale": 1.0})
        ):
            jv = emi_feature._post_emi(self.session, None, {}, {"run": 1})
            self.assertEqual(_wait_job(self.session, jv)["status"], "done")

        self.assertFalse(emi_feature._get_emi(self.session, None, {}, None)["newer_run"])
        _add_run(self.session, 2, kind="ac", ok=True, circuit=1)
        _add_run(self.session, 3, kind="tran", ok=False, circuit=1)
        self.assertFalse(emi_feature._get_emi(self.session, None, {}, None)["newer_run"])
        _add_run(self.session, 4, kind="tran", ok=True, circuit=1)
        self.assertTrue(emi_feature._get_emi(self.session, None, {}, None)["newer_run"])

    def test_n2_circuit_change_adds_note(self):
        _add_run(self.session, 1, kind="tran", ok=True, circuit=1)
        with mock.patch.object(emi_feature, "capture", return_value=SimpleNamespace(f0=500e3)), mock.patch.object(
            emi_feature, "model", return_value=_fake_model({"scale": 1.0})
        ):
            self._calculate()
            kept = emi_feature._reference(self.session, None, {}, {"keep": True})
            self.assertNotIn(emi_feature._CIRCUIT_NOTE, kept["change"]["notes"])

            base = [".options temp=27 reltol=1e-4", "L_l1 l1_e vout 1e-05", ".save v(vout)", ".nodeset v(vout)=3", "V_s1 s1_e 0 DC 12"]
            self._set_deck(base)
            self._calculate_and_keep()
            for number, (lines, note) in enumerate((
                ([".save v(vout) v(sw)", ".nodeset v(vout)=3.3", base[1], ".options temp=27 reltol=1e-5 itl4=99", base[4]], False),
                ([base[0], "L_l1 l1_e vout 2.2e-06"] + base[2:], True),
                ([".options temp=60 reltol=1e-4"] + base[1:], True),
                (base + ["R_r9 vout 0 10"], True),
                (base[:4] + ["V_s1 s1_e 0 DC 12 PWL(0 0 20u 12)"], False),  # the run setting "startup"
                (base[:4] + ["V_s1 s1_e 0 DC 13 PWL(0 0 20u 13)"], True),
                (base[:4] + ["V_s1 s1_e 0 DC 12 PWL(0 0 20u 5)"], True),  # a rise of the user
            )):
                with self.subTest(number=number):
                    self._set_deck(lines)
                    ans = self._calculate()
                    self.assertEqual(emi_feature._CIRCUIT_NOTE in ans["change"]["notes"], note)

    def test_the_run_setting_startup_is_no_other_circuit(self):
        for source, value in (("DC 12", "12"), ("12", "12"), ("DC 12 AC 1", "12"), ("dc=12 ac=1", "12"), ("{vin} AC 1 0", "{vin}"), ("DC {2 * v} AC {k}", "{2 * v}")):
            with self.subTest(source):
                line = "V_s1 s1_e 0 " + source
                self.assertEqual(emi_feature._circuit_key([line + " " + rise(value)]), emi_feature._circuit_key([line]))
                self.assertNotEqual(emi_feature._circuit_key([line + " " + rise("5")]), emi_feature._circuit_key([line]))

    def _set_deck(self, lines):
        run = _add_run(self.session, max(self.session.runs) + 1)  # another circuit needs another run
        run.steps[0].result.deck.lines = list(lines)

    def _calculate(self):
        job = emi_feature._post_emi(self.session, None, {}, {"run": max(self.session.runs)})
        self.assertEqual(_wait_job(self.session, job)["status"], "done")
        return emi_feature._get_emi(self.session, None, {}, None)

    def _calculate_and_keep(self):
        self._calculate()
        emi_feature._reference(self.session, None, {}, {"keep": True})


class TestEmiCommand(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)
        self.project = _FakeProject(self.folder)
        self.other_path = self.folder / "other.kicad_pcb"
        self.other_path.write_text(_board_text(pad_x=10.0, trace_end_x=24.0), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def _run_cmd(self, argv):
        args = parser().parse_args(["emi"] + argv)
        fake_sim = SimpleNamespace(
            run=lambda proj, analysis, expressions: _FakeResult(proj.design, kind="tran"),
            close=lambda: None,
        )
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.object(emi_feature, "open_project", return_value=self.project), mock.patch.object(
            emi_feature, "Simulator", return_value=fake_sim
        ), contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = emi_feature.emi_cmd(args)
        return code, out_buf.getvalue(), err_buf.getvalue()

    def test_command_json_text_with_png_csv(self):
        png_path = self.folder / "emi.png"
        csv_path = self.folder / "emi.csv"

        code, out, err = self._run_cmd(
            [
                str(self.folder),
                "--tran",
                "10u",
                "--frequency",
                "500k",
                "--line",
                "500k",
                "--with",
                str(self.other_path),
                "--png",
                str(png_path),
                "--csv",
                str(csv_path),
            ]
        )
        self.assertEqual(code, 0)
        self.assertIn("Switching frequency 500 kHz", out)
        self.assertIn("Before", out)
        self.assertIn("Change dB", out)
        self.assertTrue(
            out.strip().endswith("The map compares two layouts of one circuit. It is not an EMC test.")
        )
        self.assertIn("dBuA/m", out)

        png_bytes = png_path.read_bytes()
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))
        csv_text = csv_path.read_text(encoding="utf-8")
        self.assertTrue(csv_text.startswith("x_mm,y_mm,h_a_per_m,hz_a_per_m,level_dbua_per_m,freq_hz\n"))
        rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertGreater(len(rows), 10)

        code_j, out_j, _ = self._run_cmd(
            [
                str(self.folder),
                "--tran",
                "10u",
                "--frequency",
                "500k",
                "--line",
                "500k",
                "--with",
                str(self.other_path),
                "--json",
            ]
        )
        self.assertEqual(code_j, 0)
        data = json.loads(out_j)
        self.assertEqual(data["frequency"], 500e3)
        self.assertEqual({float(row[-1]) for row in rows[1:]}, {data["lines"][0]["freq"]})
        self.assertIn("change", data)
        self.assertEqual(data["change"]["lines"][0]["harmonic"], 1)

    def test_command_names_the_other_board_file_that_it_cannot_read(self):
        cut = self.folder / "cut.kicad_pcb"
        cut.write_text(self.other_path.read_text(encoding="utf-8")[:-40], encoding="utf-8")
        for path, text in ((self.folder / "none.kicad_pcb", "none.kicad_pcb does not exist"), (cut, "KiSpice cannot read cut.kicad_pcb: .* save it again")):
            with self.assertRaisesRegex(ValueError, text):
                self._run_cmd([str(self.folder), "--tran", "10u", "--with", str(path)])

    def test_command_csv_to_stdout_tells_the_line(self):
        code, out, err = self._run_cmd([
            str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--line", "2G", "--csv", "-",
        ])
        self.assertEqual(code, 3)
        self.assertTrue(out.startswith("x_mm,y_mm,"))
        rows = list(csv.reader(io.StringIO(out)))
        self.assertEqual(rows[0][-1], "freq_hz")
        self.assertEqual({float(row[-1]) for row in rows[1:]}, {500e3})
        self.assertNotIn("note:", out)
        self.assertIn("note: the CSV is the map of 500 kHz", err)
        self.assertIn("note: 2 GHz refused: ", err)

    def test_command_exit_3_for_refused_line(self):
        # Line at 1 GHz is above the board-size cap (~1 GHz for 30 mm -> 1e10 Hz is well above)
        code, out, err = self._run_cmd(
            [
                str(self.folder),
                "--tran",
                "10u",
                "--frequency",
                "500k",
                "--line",
                "500k",
                "--line",
                "10G",
            ]
        )
        self.assertEqual(code, 3)
        self.assertIn("refused", out)
        self.assertTrue(
            out.strip().endswith("The map compares two layouts of one circuit. It is not an EMC test.")
        )

    def test_command_exit_3_for_a_line_without_a_comparison(self):
        bare = self.folder / "bare.kicad_pcb"  # placed, but without tracks
        bare.write_text("".join(ln for ln in _board_text().splitlines(True) if "(segment " not in ln), encoding="utf-8")
        code, out, _ = self._run_cmd([str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--with", str(bare)])
        self.assertEqual(code, 3)
        self.assertIn("500 kHz: Refused in before: Net N1 is open", out)

    def test_command_b1_with_shifted_board_adds_note(self):
        shifted = self.folder / "shifted.kicad_pcb"
        shifted.write_text(_board_text(shift_x=60.0), encoding="utf-8")
        code, out, err = self._run_cmd(
            [str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--with", str(shifted), "--json"]
        )
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertAlmostEqual(data["change"]["lines"][0]["change"], 0.0, delta=0.1)
        self.assertIn(emi_feature._BOX_NOTE, data["change"]["notes"])

        same = self.folder / "same.kicad_pcb"
        same.write_text(_board_text(), encoding="utf-8")
        code_s, out_s, _ = self._run_cmd(
            [str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--with", str(same), "--json"]
        )
        self.assertEqual(code_s, 0)
        self.assertNotIn(emi_feature._BOX_NOTE, json.loads(out_s)["change"]["notes"])

    def test_command_m6_non_harmonic_line_note(self):
        code, out, err = self._run_cmd(
            [str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "250k"]
        )
        self.assertEqual(code, 0)
        self.assertIn("250 kHz is not a multiple of 500 kHz. The map shows 500 kHz.", err)

        code2, out2, err2 = self._run_cmd(
            [str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "502k"]
        )
        self.assertEqual(code2, 0)
        self.assertNotIn("is not a multiple of", err2)

    def test_command_n3_missing_output_folder_fails_before_sim(self):
        missing = self.folder / "no_such_dir"
        for flag in ("--png", "--csv"):
            with self.subTest(flag=flag):
                args = parser().parse_args(["emi", str(self.folder), "--tran", "10u", flag, str(missing / "out.bin")])
                with mock.patch.object(emi_feature, "open_project", return_value=self.project), mock.patch.object(
                    emi_feature, "Simulator", side_effect=AssertionError("Simulator must not start")
                ):
                    with self.assertRaisesRegex(ValueError, "no_such_dir does not exist"):
                        emi_feature.emi_cmd(args)

    def test_command_step_passes_max_step(self):
        seen = []

        def fake_run(proj, analysis, expressions):
            self.assertIsNone(expressions)  # the currents of all pins, also in a large circuit
            seen.append(dict(analysis))
            return _FakeResult(proj.design, kind="tran")

        args = parser().parse_args(["emi", str(self.folder), "--tran", "10u", "--step", "2n", "--frequency", "500k", "--line", "500k"])
        fake_sim = SimpleNamespace(run=fake_run, close=lambda: None)
        with mock.patch.object(emi_feature, "open_project", return_value=self.project), mock.patch.object(
            emi_feature, "Simulator", return_value=fake_sim
        ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = emi_feature.emi_cmd(args)
        self.assertEqual(code, 0)
        self.assertEqual(seen, [{"type": "tran", "stop": "10u", "max_step": 2e-9}])

        bad_args = parser().parse_args(["emi", str(self.folder), "--tran", "10u", "--step", "0"])
        with mock.patch.object(emi_feature, "open_project", return_value=self.project):
            with self.assertRaisesRegex(ValueError, "step must be positive"):
                emi_feature.emi_cmd(bad_args)

    def test_command_prints_left_and_chosen_pads(self):
        out_buf = io.StringIO()
        fake_answer = {
            "frequency": 500e3,
            "periods": 5,
            "plane": None,
            "lines": [{"harmonic": 1, "freq": 500e3, "peak": 1.0, "at": [10.0, 10.0], "refused": ""}],
            "loops": [],
            "gaps": [],
            "pads": [
                {"end": "PSU1+", "net": "+5V", "pad": "U1.3"},
                {"end": "PSU1-", "net": "GND", "pad": "J1.2"},
            ],
            "open": [],
        }
        fake_change = {
            "lines": [{"harmonic": 1, "freq": 500e3, "before": 1.0, "now": 1.0, "change": 0.0}],
            "left": [{"harmonic": 60, "freq": 30e6, "side": "now", "reason": "Refused in now: Time step too coarse."}],
        }
        with contextlib.redirect_stdout(out_buf):
            emi_feature._print_emi(fake_answer, "F.Cu", change=fake_change)
        text = out_buf.getvalue()
        self.assertIn("Not compared:", text)
        self.assertIn("30 MHz: Refused in now: Time step too coarse.", text)
        self.assertIn("--pad END=PAD", text)
        self.assertIn("PSU1+ (+5V): U1.3", text)
        self.assertIn("PSU1- (GND): J1.2", text)

    def test_command_csv_prints_path_and_frequency(self):
        csv_path = self.folder / "map.csv"
        code, out, _ = self._run_cmd([
            str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--csv", str(csv_path),
        ])
        self.assertEqual(code, 0)
        self.assertTrue(csv_path.is_file())
        self.assertIn(f"{csv_path}: 500 kHz", out)

    def test_command_option_errors_name_the_flag(self):
        for argv, flag in (
            (["--height", "abc"], "--height"),
            (["--frequency", "abc"], "--frequency"),
            (["--line", "abc"], "--line"),
            (["--line", "500k", "--line", "abc"], "--line"),
            (["--step", "abc"], "--step"),
        ):
            with self.subTest(argv=argv):
                with self.assertRaises(ValueError) as ctx:
                    self._run_cmd([str(self.folder), "--tran", "10u"] + argv)
                self.assertTrue(str(ctx.exception).startswith(f"{flag}: "), ctx.exception)

    def test_command_all_refused_csv_and_png_report_reason_and_return_3(self):
        refused_ans = {
            "frequency": 500e3,
            "periods": 5,
            "height": 5.0,
            "side": "front",
            "grid": {"x0": 0.0, "y0": 0.0, "dx": 1.0, "dy": 1.0, "nx": 2, "ny": 2},
            "lines": [{"harmonic": 1000, "freq": 500e6, "refused": "500 MHz is above the limit of this method for a board of this size (424 MHz).", "h": None, "hz": None}],
            "open": [],
            "loops": [],
            "notes": [],
        }
        png_path = self.folder / "refused.png"
        csv_path = self.folder / "refused.csv"
        fake_mod = SimpleNamespace(answer=lambda **kw: refused_ans)
        with mock.patch.object(emi_feature, "capture", return_value=SimpleNamespace(notes=[])), mock.patch.object(
            emi_feature, "model", return_value=fake_mod
        ):
            for extra, target in ((["--csv", "-"], None), (["--csv", str(csv_path)], csv_path), (["--png", str(png_path)], png_path)):
                with self.subTest(extra=extra):
                    code, out, err = self._run_cmd([str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500M"] + extra)
                    self.assertEqual(code, 3)
                    self.assertEqual(out, "")
                    self.assertIn("500 MHz refused:", err)
                    self.assertIn("above the limit", err)
                    if target is not None:
                        self.assertFalse(target.exists())
            code, out, err = self._run_cmd([str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500M", "--png", str(png_path), "--json"])
            self.assertEqual((code, json.loads(out)["lines"][0]["harmonic"], png_path.exists()), (3, 1000, False))
            self.assertIn("500 MHz refused:", err)

        mixed_ans = dict(refused_ans, lines=[
            {"harmonic": 1, "freq": 500e3, "refused": "", "h": [[1.0, 2.0], [3.0, 4.0]], "hz": [[0.5, 1.0], [1.5, 2.0]]},
            refused_ans["lines"][0],
        ])
        mixed_csv = self.folder / "mixed.csv"
        with mock.patch.object(emi_feature, "capture", return_value=SimpleNamespace(notes=[])), mock.patch.object(
            emi_feature, "model", return_value=SimpleNamespace(answer=lambda **kw: mixed_ans)
        ):
            code, out, _err = self._run_cmd([str(self.folder), "--tran", "10u", "--frequency", "500k", "--line", "500k", "--line", "500M", "--csv", str(mixed_csv)])
        self.assertEqual(code, 3)
        self.assertTrue(mixed_csv.is_file())
        self.assertIn("500 kHz", out)


@unittest.skipUnless(ngrun.installed(), "KiCad is not installed")
class TestBuckExample(unittest.TestCase):
    def test_the_wide_layout_has_the_larger_field(self):
        # The example of docs/EMI.md: one circuit, two layouts. 400 us is long enough for a settled output.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = emi_feature.emi_cmd(parser().parse_args([
                "emi", str(BUCK), "--tran", "400u", "--line", "500k", "--with", str(BUCK / "buck-converter-wide.kicad_pcb"), "--json",
            ]))
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["frequency"], 500e3)
        self.assertFalse([n for n in data["notes"] if "not settled" in n], data["notes"])
        self.assertEqual(data["open"], [])
        self.assertAlmostEqual(data["change"]["lines"][0]["change"], -6.4, delta=1.0)
        hot = data["change"]["loops"][0]
        self.assertEqual(hot["parts"], ["C1", "D1", "Q1"])
        self.assertGreater(hot["area_before"], 2.0 * hot["area_now"])


if __name__ == "__main__":
    unittest.main()
