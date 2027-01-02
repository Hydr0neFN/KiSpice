"""Tests for log/error codes, problem reports, the report feature, ._* files and API docs."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import tempfile
import threading
import time
import types
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

from kispice import __main__ as cli
from kispice import bench as benchmod
from kispice import features, log, report, server
from kispice.kicad import cli as kicad, sexpr
from kispice.kicad.design import Design
from kispice.kicad.schematic import Page, find_root, page_svg
from kispice.ltspice import library
from kispice.ngspice.deck import Builder, Deck
from kispice.parts.attach import LtspiceLibrary
from kispice.parts.model import Block, Model
from kispice.server import Server
from kispice.session import Session

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "sensor-board"


def _copy_example(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    for f in EXAMPLE.glob("[!~]*.kicad_*"):
        shutil.copy(str(f), str(dest))
    return dest


def _http(srv: Server, method: str, path: str, token: bool = True):
    headers = {"Host": "127.0.0.1:%d" % srv.port}
    if token:
        headers["X-KiSpice-Token"] = srv.token
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    try:
        conn.request(method, path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.getheader("Content-Type") or "", resp.read()
    finally:
        conn.close()


def _fake_project(folder: Path, deck: Deck = None) -> SimpleNamespace:
    folder.mkdir(parents=True, exist_ok=True)
    root = folder / "board.kicad_sch"
    pro = folder / "board.kicad_pro"
    pcb = folder / "board.kicad_pcb"
    root.write_text("(kicad_sch (version 20230121) (comment \"%s\"))\n" % folder, encoding="utf-8")
    pro.write_text(json.dumps({"path": str(folder)}), encoding="utf-8")
    pcb.write_text("(kicad_pcb (general))\n", encoding="utf-8")
    built = deck if deck is not None else Deck(title="board", lines=["* deck in %s" % folder, "R1 a 0 1k"])
    bench_path = folder / "board.kispice.json"
    return SimpleNamespace(
        name="board",
        root=root,
        folder=folder,
        board_path=pcb,
        bench_path=bench_path,
        bench_mark=kicad.fingerprint([bench_path]),
        lock=threading.RLock(),
        bench={"kispice": 1, "sources": [], "note": str(folder)},
        models={},
        schematic=SimpleNamespace(files=[root]),
        deck=lambda models=None: built,
    )


class LogTests(unittest.TestCase):
    def setUp(self):
        log.clear()

    def tearDown(self):
        log.clear()

    def test_keeps_last_200_lines_thread_safe(self):
        def worker(tag):
            for i in range(100):
                log.note("%s-%d" % (tag, i))

        threads = [threading.Thread(target=worker, args=("t%d" % n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        kept = log.lines()
        self.assertEqual(len(kept), log.LIMIT)

    def test_failed_prints_logs_and_returns_stable_code(self):
        def boom_a(msg):
            raise RuntimeError(msg)

        def boom_b(msg):
            # Different line number and message, same module & function.
            raise RuntimeError(msg)

        def capture(fn, msg):
            stderr = io.StringIO()
            try:
                fn(msg)
            except Exception as exc:
                with contextlib.redirect_stderr(stderr):
                    code = log.failed(exc)
                return code, stderr.getvalue()
            raise AssertionError("did not raise")

        with mock.patch.object(log, "_module_name", return_value="kispice.fake"):
            code1, err1 = capture(boom_a, "first secret message")
            code2, err2 = capture(boom_a, "completely different message")
            code3, _ = capture(boom_b, "another message")
        self.assertRegex(code1, r"^E-[0-9a-f]{6}$")
        self.assertEqual(code1, code2)
        self.assertNotEqual(code1, code3)
        self.assertIn("first secret message", err1)
        self.assertIn("completely different message", err2)
        self.assertIn(code1, log.text())
        self.assertTrue(any(c == code1 for _, c, _ in log.codes()))

    def test_error_code_ignores_non_kispice_frames_and_messages(self):
        # Compile two snippets pretending to be in different external paths with different line numbers.
        ns1, ns2 = {}, {}
        exec("\n\ndef caller():\n    raise KeyError('msg-one')\n", ns1)
        exec("\n\n\n\ndef caller():\n    raise KeyError('msg-two')\n", ns2)
        try:
            ns1["caller"]()
        except KeyError as e1:
            c1 = log.error_code(e1)
        try:
            ns2["caller"]()
        except KeyError as e2:
            c2 = log.error_code(e2)
        self.assertEqual(c1, c2)

    def test_ngspice_buffer_keeps_failed_runs(self):
        log.ngspice(["line 1", "line 2"], ok=True, stage="run")
        log.ngspice(["bad node", "aborted"], error="ngspice stopped", ok=False, stage="load")
        text = log.ngspice_text()
        self.assertIn("ok (run)", text)
        self.assertIn("failed (load): ngspice stopped", text)
        self.assertIn("bad node", text)

    def test_unexpected_cli_error_gets_code_and_user_error_does_not(self):
        def bad_crash(args):
            raise RuntimeError("surprise bug")

        def bad_user(args):
            raise ValueError("bad input")

        stderr_crash = io.StringIO()
        stderr_user = io.StringIO()
        with mock.patch.object(cli, "parser") as fake_parser:
            fake_parser.return_value.parse_args.return_value = SimpleNamespace(command="x", work=bad_crash)
            with contextlib.redirect_stderr(stderr_crash):
                rc1 = cli.main(["x"])
            fake_parser.return_value.parse_args.return_value = SimpleNamespace(command="x", work=bad_user)
            with contextlib.redirect_stderr(stderr_user):
                rc2 = cli.main(["x"])
        self.assertEqual(rc1, 2)
        self.assertEqual(rc2, 2)
        self.assertRegex(stderr_crash.getvalue(), r"E-[0-9a-f]{6}")
        self.assertIn("kispice report", stderr_crash.getvalue())
        self.assertNotRegex(stderr_user.getvalue(), r"E-[0-9a-f]{6}")

    def test_session_job_and_server_faults_get_codes(self):
        tmp = Path(tempfile.mkdtemp(prefix="kispice-fault-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        proj = _fake_project(tmp)
        session = Session(proj, watch=False)
        self.addCleanup(session.close)

        def fail_job(job):
            raise RuntimeError("job exploded")

        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            job = session.start("t", "Test", fail_job)
            self.assertTrue(job.finished.wait(5))
        self.assertEqual(job.status, "failed")
        self.assertRegex(job.text, r"E-[0-9a-f]{6}")
        self.assertIn("kispice report", job.text)

        # Server unexpected fault + request log without verbose, token or query text.
        log.clear()
        srv = Server(session, port=0, verbose=False)
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.quit(), thread.join(3)))

        def explode(s, m, q, b):
            raise ZeroDivisionError("boom")

        srv.routes = list(srv.routes) + [("GET", re.compile(r"/api/boom\Z"), explode)]
        with contextlib.redirect_stderr(stderr):
            status, _, body = _http(srv, "GET", "/api/boom?secret=queryval")
        self.assertEqual(status, 500)
        data = json.loads(body.decode("utf-8"))
        self.assertRegex(data["error"], r"E-[0-9a-f]{6}")
        self.assertIn("kispice report", data["error"])
        # Request with token in query enters via /?token=...
        status_enter, _, _ = _http(srv, "GET", "/?token=" + srv.token, token=False)
        self.assertEqual(status_enter, 303)
        kept = log.text()
        self.assertIn("GET /api/boom", kept)
        self.assertNotIn("secret=queryval", kept)
        self.assertNotIn(srv.token, kept)
        self.assertIn(srv.token, log.secrets())


class ReportTests(unittest.TestCase):
    def setUp(self):
        log.clear()

    def tearDown(self):
        log.clear()

    def test_doctor_rows_and_cli_output(self):
        rows = [(True, "kicad-cli", "10.0.0 (/bin/kicad-cli)"), (False, "simulation", "boom"), (None, "cache", "/tmp/cache")]
        out = io.StringIO()
        with mock.patch.object(report, "doctor_rows", return_value=rows), contextlib.redirect_stdout(out):
            rc = cli.doctor(SimpleNamespace())
        self.assertEqual(rc, 2)
        text = out.getvalue()
        self.assertIn("KiSpice ", text)
        self.assertIn("ok    kicad-cli", text)
        self.assertIn("FAIL  simulation", text)
        self.assertIn("-     cache", text)

    def test_build_without_project_and_with_broken_part(self):
        with mock.patch.object(report, "doctor_rows", return_value=[(True, "kicad-cli", "ok")]):
            parts = report.build(None, error="cannot open project")
        self.assertEqual(list(parts.keys()), ["report.txt", "log.txt", "deck.cir", "ngspice.txt", "bench.json"])
        self.assertIn("cannot open project", parts["report.txt"])
        self.assertIn("cannot open project", parts["deck.cir"])

        tmp = Path(tempfile.mkdtemp(prefix="kispice-badpart-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)

        def broken_write(w, m):
            raise RuntimeError("bad pin")

        def good_write(w, m):
            w.lines.append("R1 a 0 1k")

        proj = _fake_project(tmp)
        proj.models = {
            "U1": Model("U1", "ic", "generic", write=broken_write),
            "R1": Model("R1", "R", "ideal", write=good_write),
        }

        def fake_deck(models=None):
            if models is None:
                for ref, m in proj.models.items():
                    m.write(SimpleNamespace(lines=[]), m)
            lines = []
            w = SimpleNamespace(lines=lines)
            for ref, m in models.items():
                m.write(w, m)
            return Deck(title="board", lines=lines)

        proj.deck = fake_deck
        with mock.patch.object(report, "doctor_rows", return_value=[(True, "kicad-cli", "ok")]):
            parts = report.build(proj)
        self.assertIn("U1 failed to build", parts["deck.cir"])
        self.assertIn("message left out", parts["deck.cir"])
        self.assertIn("R1 a 0 1k", parts["deck.cir"])

    def test_cleaning_hides_user_home_project_host_and_token(self):
        tmp = Path(tempfile.mkdtemp(prefix="kispice-clean-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        real_home = tmp / "realhome" / "ZoraUser"
        real_home.mkdir(parents=True)
        link_home = tmp / "homelink"
        os.symlink(str(real_home), str(link_home))
        proj_dir = real_home / "projects" / "ZoraUser-board"
        proj_dir.mkdir(parents=True)
        fake_host = "StudioBox99"
        fake_token = "tok_SuperSecret_1234567890"
        log.hide(fake_token)

        sch = proj_dir / "ZoraUser-board.kicad_sch"
        pcb = proj_dir / "ZoraUser-board.kicad_pcb"
        pro = proj_dir / "ZoraUser-board.kicad_pro"
        back_home = str(real_home).replace("/", "\\")
        dbl_home = back_home.replace("\\", "\\\\")
        url_home = quote(str(real_home), safe="")
        sch.write_text(
            "\n".join([
                "(kicad_sch",
                "home=%s" % real_home,
                "link=%s" % link_home,
                "back=%s" % back_home,
                "dbl=%s" % dbl_home,
                "url=%s" % url_home,
                "proj=%s" % proj_dir,
                "user=zorauser ZORAUSER",
                "keep=myzorauser",
                '(property "Sheetfile" "ZoraUser-child.kicad_sch")',
                "host=%s studiobox99.local" % fake_host,
                "tok=%s" % fake_token,
                ")",
            ]),
            encoding="utf-8",
        )
        pcb.write_text("(kicad_pcb host %s user zorauser)" % fake_host, encoding="utf-8")
        pro.write_text(json.dumps({"root": str(proj_dir), "token": fake_token}), encoding="utf-8")
        log.note("failed path %s on %s with %s" % (proj_dir, fake_host, fake_token))
        log.ngspice(["error in %s for zorauser on %s" % (proj_dir, fake_host)], error="failed", ok=False)

        proj = SimpleNamespace(
            name="ZoraUser-board",
            root=sch,
            folder=proj_dir,
            board_path=pcb,
            bench_path=proj_dir / "ZoraUser-board.kispice.json",
            lock=threading.RLock(),
            bench={"dir": str(proj_dir), "user": "ZoraUser"},
            models={},
            schematic=SimpleNamespace(files=[sch]),
            deck=lambda models=None: Deck(title="ZoraUser-board", lines=["* %s %s" % (proj_dir, fake_host)]),
        )
        env = {"HOME": str(link_home), "USER": "ZoraUser", "LOGNAME": "ZoraUser", "USERNAME": "ZoraUser"}
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("getpass.getuser", return_value="ZoraUser"),
            mock.patch("socket.gethostname", return_value=fake_host + ".local"),
            mock.patch("socket.getfqdn", return_value=fake_host + ".local"),
            mock.patch.object(report, "doctor_rows", return_value=[(None, "cache", str(real_home / "cache"))]),
        ):
            parts = report.build(proj, files=True)

        # File names and contents must not leak user, home, resolved home, host or token.
        self.assertTrue(any("_user_-board.kicad_sch" in name for name in parts))
        for name in parts:
            self.assertNotRegex(name, r'[<>:"|?*]', "Windows cannot make this file")
        for name, text in parts.items():
            for secret in ("zorauser", fake_host.lower(), str(real_home).lower(), str(link_home).lower(), back_home.lower(), dbl_home.lower(), url_home.lower(), fake_token.lower()):
                self.assertNotIn(secret, name.lower(), "leaked %r in name %r" % (secret, name))
                haystack = text.lower().replace("my<user>", "").replace("myzorauser", "")
                self.assertNotIn(secret, haystack, "leaked %r in %r" % (secret, name))
        sch_text = next(v for k, v in parts.items() if k.endswith(".kicad_sch"))
        self.assertIn("<home>", sch_text)
        self.assertIn("<project>", sch_text)
        self.assertIn("<user>", sch_text)
        self.assertIn("<host>", sch_text)
        self.assertIn("<token>", sch_text)
        self.assertIn('"Sheetfile" "_user_-child.kicad_sch"', sch_text)  # the name that the zip gives the child sheet
        self.assertIn("keep=myzorauser", sch_text)  # substring, not a whole word

    def test_paths_of_other_people_and_shares_are_cut(self):
        with mock.patch.dict(os.environ, {"USER": "zorauser"}), mock.patch("getpass.getuser", return_value="zorauser"):
            cleaner = report.Cleaner()
        for text in (
            r'(text "Drawn by\nzorauser")', r'(text "see:\n/Volumes/Work/ACMESECRET/x.lib")', r'(text "a\tC:\\Users\\alice\\ACMESECRET\\x.lib")',
            "\"/Volumes/Al's Disk/ACMESECRET/x.lib\"", "\"C:/Users/O'Brien/ACMESECRET/x.lib\"", "/run/media/alice/USB/ACMESECRET/x.lib",
            r"\\nas01\My Share\ACMESECRET\x.lib", r'"\\\\nas01\\My Share\\ACMESECRET\\x.lib"', "smb://nas01/ACMESECRET/x.lib", "//nas01/share/ACMESECRET/x.lib",
            "%2FVolumes%2FWork%2FACMESECRET%2Fx.lib", "C%3A%5CUsers%5Calice%5CACMESECRET%5Cx.lib", "/data/alice/ACMESECRET/x.lib",
            "/System/Volumes/Data/Users/alice/ACMESECRET/x.lib",
        ):
            with self.subTest(text=text):
                self.assertNotRegex(cleaner.clean(text), r"(?i)zorauser|ACMESECRET|alice|Al's|Brien|nas01")

    def test_a_cut_path_keeps_the_escaped_quote_after_it(self):
        for value in ('C:\\Spice64\\bin\\ngspice "%I"', "C:\\Users\\alice\\", '/Volumes/Work/x "%I"'):
            with self.subTest(value=value):
                out = json.loads(report.Cleaner().clean(json.dumps({"a": value, "b": "c"})))
                self.assertEqual(out["b"], "c")
                self.assertNotRegex(out["a"], "Spice64|alice|Work")

    def test_nets_and_program_paths_stay(self):
        cleaner = report.Cleaner()
        for text in ('(net 1 "/VIN")', "/Sheet1/OUT", "/Media/OUT", "/Home/VOUT", "/data/D0", "/work/OUT", '(data "aGVsbG8+//abcD/Efgh/ijkl+" "//abcD/Efgh/ijkl")', "Device:R", "https://example.com/Users/x/y", "https://www.ti.com/lit/ds/home/x.pdf",
                     "/Applications/KiCad/KiCad.app/Contents/x.dylib", r"C:\Program Files\KiCad\9.0\bin\x.dll", '(5 "F.SilkS" user)', "V(/data/D0)-V(/data/D1)"):
            with self.subTest(text=text):
                self.assertEqual(cleaner.clean(text), text)

    def test_user_with_the_name_user_keeps_the_layers(self):
        with mock.patch.dict(os.environ, {"USER": "user", "LOGNAME": "user", "USERNAME": "user"}), mock.patch("getpass.getuser", return_value="user"):
            self.assertEqual(report.Cleaner().clean('(17 "Dwgs.User" user)'), '(17 "Dwgs.User" user)')

    def test_bench_paths_keep_only_the_file_name(self):
        bench = {"parts": {"R1": {"model": {"path": "/odd/ACMESECRET/x.lib"}}, "R2": {"model": {"path": "models/x.lib"}}}, "sources": [{"plus": "/VIN"}]}
        out = report._short_paths(bench, report.Cleaner())
        self.assertEqual(out["parts"]["R1"]["model"]["path"], "<path>/x.lib")
        self.assertEqual(out["parts"]["R2"]["model"]["path"], "models/x.lib")
        self.assertEqual(out["sources"], [{"plus": "/VIN"}])

    def test_model_text_goes_from_every_string_of_the_project_files(self):
        model = ".model CANARY D(Is=1.2345n)"
        for item in ('(gr_text "%s" (at 0 0))' % model, '(footprint "R" (property "Spice_Model" "%s"))' % model, '(table (cells (table_cell "%s")))' % model,
                     '(text "*%s")' % model, '(text "* model CANARY D(Is=1.2345n)")', '(text "!%s")' % model, r'(text "note\n.subckt CANARY a b\n.ends")', '(text "+ Is=1.2345n CANARY=3")',
                     '(symbol (property "Spice_Model" "D(Is=1.2345n CANARY=3)"))', '(symbol (property "Sim.Device" "D") (property "Sim.Params" "is=1.2345n canary=1"))',
                     '(symbol (property "Sim.Params" "is=1.2345n canary=1"))', r'(symbol (property "Sim.Device" "R") (property "Sim.Params" "model=\"CANARY\" is=1.2345n"))'):
            with self.subTest(item=item):
                out = report._redact_kicad_sexp("(kicad_sch %s)\n" % item)
                self.assertNotRegex(out, "(?i)canary|1[.]2345")
                sexpr.parse(out)
        for item in ('(text "Model: %s")' % model, '(text "- %s")' % model, '(property "Value" "1k %s")' % model, '(symbol (property "Sim.Device" "R") (property "Sim.Params" "r=1k %s"))' % model,
                     '(symbol (property "Sim.Device" "D") (property private "Sim.Params" "is=1.2345n"))', '(symbol (property private "Spice_Model" "D(Is=1.2345n)"))',
                     '(symbol (property "Sim.Device" "D") (property "Sim.Params" "is=1.2345n") (property "sim.device" "R"))'):
            with self.subTest(item=item):
                self.assertNotRegex(report._redact_kicad_sexp("(kicad_sch %s)\n" % item), "CANARY|1[.]2345")
        self.assertNotIn("CANARY", report._redact_kicad_sexp('(kicad_sch) (text "%s")' % model))
        plain = '(kicad_sch (symbol (property "Sim.Device" "V") (property "Sim.Params" "dc=5")) (text "gain + 3 = 5"))\n'
        self.assertEqual(report._redact_kicad_sexp(plain), plain)
        old = r'(kicad_sch (symbol (property "Sim.Device" "SPICE") (property "Sim.Params" "type=\"%s\" model=\"%s\" lib=\"\"")))'
        for kind, value in (("R", "1k"), ("X", "OPAMP"), ("V", "pulse(0 5 1u)")):
            self.assertEqual(report._redact_kicad_sexp(old % (kind, value)), old % (kind, value))
        self.assertNotIn("1.2345", report._redact_kicad_sexp(old % ("D", "D(1.2345n)")))
        pro = json.dumps({"text_variables": {"M": "a\n" + model, "N": "rev 2"}}, indent=2)
        self.assertEqual(json.loads(report._redact_kicad_json(pro)), {"text_variables": {"M": "omitted model text", "N": "rev 2"}})

    def test_short_user_name_is_not_replaced(self):
        with (
            mock.patch.dict(os.environ, {"USER": "ab", "LOGNAME": "ab", "USERNAME": "ab"}, clear=False),
            mock.patch("getpass.getuser", return_value="ab"),
            mock.patch("socket.gethostname", return_value="xy"),
            mock.patch("socket.getfqdn", return_value="xy"),
        ):
            cleaner = report.Cleaner(project_folder=None)
            self.assertEqual(cleaner.clean("ab xy"), "ab xy")

    def test_third_party_model_text_omitted_by_default_and_included_with_flag(self):
        block_lines = [".subckt OPA123 in+ in- out", "R_secret in+ out 1k", ".ends OPA123"]
        digest = hashlib.sha256("\n".join(block_lines).encode("utf-8")).hexdigest()
        deck = Deck(
            title="t",
            lines=[
                ".subckt k1_opa123 in+ in- out",
                "R_secret in+ out 1k",
                ".ends k1_opa123",
                "X1 a b c k1_opa123",
            ],
            external={"k1_opa123": ("OPA123", "opa123.lib", digest)},
        )
        omitted = report.redact_deck(deck, include_models=False)
        self.assertNotIn("R_secret", omitted)
        self.assertIn("OPA123", omitted)
        self.assertIn("opa123.lib", omitted)
        self.assertIn(digest, omitted)
        self.assertIn("X1 a b c k1_opa123", omitted)

        included = report.redact_deck(deck, include_models=True)
        self.assertIn("R_secret", included)
        self.assertIn("licence of the maker may not permit publishing", included)

    def test_continuation_lines_go_with_their_model(self):
        deck = Deck(title="t", lines=[".model k1_d D(is=1n", "+ rs=0.123)", "R1 a 0 1k"], external={"k1_d": ("1N4148", "", "abc")})
        text = report.redact_deck(deck)
        self.assertNotIn("0.123", text)
        self.assertIn("R1 a 0 1k", text)

    def test_which_model_text_can_come_from_a_maker(self):
        def external(origin, name, files=()):
            builder = Builder(Design("t"), {}, benchmod.empty())
            builder._model = Model("U1", "ic", origin, files=list(files)) if origin else None
            builder._use(Block(name, name, [".subckt %s a b" % name.split()[0], ".ends"]))
            return bool(builder.deck.external)
        for name in ("D 1N4148", "Q 2N3904", "J U309", "M BSS123", "X LT1001", "S MYSW", "texts"):
            self.assertTrue(external("kicad", name), name)
        for name in ("B I=V(a)*1m", "E 10", "G 1m", "A AND", "T td=50n"):  # the user wrote them in the schematic
            self.assertFalse(external("kicad", name), name)
        self.assertTrue(external("ltspice", "E 10"))
        self.assertTrue(external("kicad", "E 10", [Path("a.lib")]))
        self.assertTrue(external("", "texts"))

    def test_deck_omits_the_helpers_of_a_model_block(self):
        builder = Builder(Design("t"), {}, benchmod.empty())
        builder._model = Model("D1", "diode", "file", files=[Path("mk.lib")])
        builder._use(Block("MKA", "MKA", [".model CANBASE D(Is=1.2345n CJO=7.77p)", ".subckt CANHELP a b", "R1 a b 54.321", ".ends", ".model MKA ako:CANBASE D(Rs=0.0432)"]))
        text = report.redact_deck(builder.deck)
        for secret in ("1.2345", "7.77", "54.321", "0.0432"):
            self.assertNotIn(secret, text)
        self.assertIn("mk.lib", text)

    def test_deck_omits_a_model_in_the_value_of_a_resistor(self):
        for value in (".model CANARY D (Is=1.2345n)", "D(Is=1.2345n CANARY=3)", ".model CANARY D (Is=1.2345n\n+ N=1.777)"):
            text = report.redact_deck(Deck(title="t", lines=["R_r1 a b " + value, "R_r2 a b 1k", "R_r3 a b R={V(a)*2}"]))
            self.assertNotRegex(text, "CANARY|1.2345|1.777")
            self.assertIn("* omitted model", text)
            self.assertIn("R_r2 a b 1k\nR_r3 a b R={V(a)*2}", text)

    def test_deck_omits_a_model_in_the_value_of_each_element(self):
        for line in ("V_v1 a b D(Is=1.2345n)", "Q_q1 c b e NPN(Is=1.2345n)", "I_i1 a b .model CANARY D(Is=1.2345n)", "R_r1 a b 1k .model CANARY D(Is=1.2345n)", "C_c1 a b 1u D(Is=1.2345n)"):
            self.assertNotRegex(report.redact_deck(Deck(title="t", lines=[line])), "CANARY|1.2345", line)
        plain = ["V_v1 a b dc 5 ac 1 PWL(0 0 1 5) r=0", "V_v2 a b SIN(0 1 1k)", "R_r1 a b r={if(V(a)==1, 1, 2)}", "L_l1 a b 1u ic=0", "Q_q1 c b e q1_mod area=2", "B_b1 a b V=min(V(a), 1)"]
        self.assertIn("\n".join(plain), report.redact_deck(Deck(title="t", lines=plain)))

    def test_long_files_are_cleaned_in_a_short_time(self):
        start = time.monotonic()
        report._redact_kicad_sexp('(kicad_sch (text "%s"))' % ("\n" * 40000))
        report.Cleaner().clean(" /data/" * 6000)
        self.assertNotIn("alice", report.Cleaner().clean("/data/alice/" + "folder/" * 200 + "x.lib"))
        report._redact_kicad_sexp("(kicad_sch %s)" % ('(property "Spice_Model" "D(Is=1)")' * 20000))
        self.assertLess(time.monotonic() - start, 20)

    def test_model_text_from_kicad_is_left_out(self):
        builder = Builder(Design("t"), {}, benchmod.empty(), library=[".SUBCKT U6.Virtual GND PIN", "RPIN 1 PIN 0.055", ".ends U6.Virtual"])
        builder.deck.lines += builder.library
        builder._record_library()
        self.assertNotIn("0.055", report.redact_deck(builder.deck))

    def test_an_underscore_ends_a_name(self):
        with mock.patch.object(report, "_safe_users", return_value=["zora"]), mock.patch.object(report, "_safe_hosts", return_value=["studio"]):
            self.assertEqual(report.Cleaner().clean("zora_board studio_1 zora2 azora"), "<user>_board <host>_1 zora2 azora")

    def test_unicode_nfc_nfd_and_url_encoded_forms(self):
        import unicodedata as U

        nfc_proj = U.normalize("NFC", "/Volumes/資料碟/Zoé Büro/board")
        nfd_proj = U.normalize("NFD", nfc_proj)
        nfc_user = U.normalize("NFC", "zoé.müller")
        nfd_user = U.normalize("NFD", nfc_user)
        nfc_host = U.normalize("NFC", "bürobox")
        nfd_host = U.normalize("NFD", nfc_host)
        with (
            mock.patch.object(report, "_safe_home_paths", return_value=[U.normalize("NFC", "/Users/" + nfc_user)]),
            mock.patch.object(report, "_safe_users", return_value=[nfc_user]),
            mock.patch.object(report, "_safe_hosts", return_value=[nfc_host]),
        ):
            cleaner = report.Cleaner(Path(nfc_proj))
            for sample in (nfc_proj, nfd_proj, quote(nfc_proj, safe="/"), quote(nfd_proj, safe="/")):
                self.assertEqual(cleaner.clean(sample), "<project>")
            self.assertEqual(cleaner.clean(nfd_user), "<user>")
            self.assertEqual(cleaner.clean(quote(nfd_user, safe="")), "<user>")
            self.assertEqual(cleaner.clean(nfd_host), "<host>")
            self.assertEqual(cleaner.clean(quote(nfd_host, safe="")), "<host>")

    def test_url_escape_left_border_and_format_words(self):
        with (
            mock.patch.object(report, "_safe_home_paths", return_value=["/home/kicad"]),
            mock.patch.object(report, "_safe_users", return_value=["ZoraUser", "kicad", "kispice", "ngspice", "spice"]),
            mock.patch.object(report, "_safe_hosts", return_value=["zorauser", "kicad"]),
        ):
            cleaner = report.Cleaner()
            self.assertEqual(cleaner.clean("%5CZoraUser %2Fzorauser"), "%5C<user> %2F<user>")
            self.assertEqual(cleaner.clean("board.kicad_sch kispice ngspice spice"), "board.kicad_sch kispice ngspice spice")
            self.assertEqual(cleaner.clean("/home/kicad/proj/board.kicad_sch"), "<home>/proj/board.kicad_sch")

    def test_windows_prefix_short_and_long_paths_and_short_home_user(self):
        self.assertEqual(report._strip_win_prefix(r"\\?\C:\Users\runneradmin\proj"), r"C:\Users\runneradmin\proj")
        self.assertEqual(report._strip_win_prefix(r"\\?\UNC\server\share\proj"), r"\\server\share\proj")
        with (
            mock.patch.object(report, "_safe_home_paths", return_value=[r"C:\Users\RUNNER~1"]),
            mock.patch.object(report, "_safe_users", return_value=["runneradmin", "RUNNER~1"]),
            mock.patch.object(report, "_safe_hosts", return_value=[]),
        ):
            cleaner = report.Cleaner()
            self.assertEqual(cleaner.clean(r"C:\Users\RUNNER~1\AppData\x"), r"<home>\AppData\x")
            self.assertEqual(cleaner.clean("owner RUNNER~1"), "owner <user>")
        with (
            mock.patch.object(report.sys, "platform", "win32"),
            mock.patch.object(report, "_win_path_forms", return_value=[r"C:\Users\RUNNER~1"]),
            mock.patch.object(report, "_safe_home_paths", return_value=[r"C:\Users\runneradmin"]),
            mock.patch.object(report, "_safe_users", return_value=["runneradmin"]),
            mock.patch.object(report, "_safe_hosts", return_value=[]),
            mock.patch.object(report, "_win_short_path", return_value=r"C:\Users\RUNNER~1"),
        ):
            cleaner = report.Cleaner()
            self.assertEqual(cleaner.clean(r"\\?\C:\Users\RUNNER~1\x"), r"<home>\x")
            self.assertEqual(cleaner.clean(r"C:\Users\RUNNER~1\x"), r"<home>\x")
            self.assertEqual(cleaner.clean(r"C:\Users\runneradmin\x"), r"<home>\x")
        with mock.patch.object(report, "_win_short_path", return_value=r"C:\Users\RUNNER~1"):
            with mock.patch.object(report, "_safe_home_paths", return_value=[r"C:\Users\runneradmin"]):
                self.assertIn("RUNNER~1", report._short_home_users())

    def test_reduces_other_absolute_paths_and_keeps_program_and_net_names(self):
        with (
            mock.patch.object(report, "_safe_home_paths", return_value=[]),
            mock.patch.object(report, "_safe_users", return_value=[]),
            mock.patch.object(report, "_safe_hosts", return_value=[]),
        ):
            cleaner = report.Cleaner()
            self.assertEqual(cleaner.clean('"/Volumes/Work/ACME Secret/libs/x.lib"'), '"<path>/x.lib"')
            self.assertEqual(cleaner.clean("C:/Users/alice.wang/libs/x.lib"), "<path>/x.lib")
            self.assertEqual(cleaner.clean(r"C:\Users\alice\My Libs\x.step"), "<path>/x.step")
            self.assertEqual(cleaner.clean(r"C:\\Users\\alice\\x.step"), "<path>/x.step")
            self.assertEqual(cleaner.clean(r"\\server\share\dir\x.lib"), "<path>/x.lib")
            self.assertEqual(cleaner.clean("file:///Volumes/Work/ACME/x.lib"), "file://<path>/x.lib")
            self.assertEqual(cleaner.clean("/tmp/secret dir/a.lib"), "<path>/a.lib")
            self.assertEqual(cleaner.clean("/var/folders/ab/cd/x"), "<path>/x")
            self.assertEqual(cleaner.clean("/Applications/KiCad/KiCad.app"), "/Applications/KiCad/KiCad.app")
            self.assertEqual(cleaner.clean("/usr/local/bin/ngspice"), "/usr/local/bin/ngspice")
            self.assertEqual(cleaner.clean("/opt/homebrew/bin/ngspice"), "/opt/homebrew/bin/ngspice")
            self.assertEqual(cleaner.clean("/Library/Application Support/kicad"), "/Library/Application Support/kicad")
            self.assertEqual(cleaner.clean(r"C:\Program Files\KiCad\bin\kicad-cli.exe"), r"C:\Program Files\KiCad\bin\kicad-cli.exe")
            self.assertEqual(cleaner.clean("<home>/libs/x.lib <project>/x.lib"), "<home>/libs/x.lib <project>/x.lib")
            self.assertEqual(cleaner.clean("/VIN /Sheet1/OUT Device:R https://example.org/tmp/a"), "/VIN /Sheet1/OUT Device:R https://example.org/tmp/a")

    def test_getfqdn_timeout_and_cache(self):
        import time

        report._fqdn_cache.clear()
        calls = []

        def slow_fqdn():
            calls.append(1)
            time.sleep(3.0)
            return "slow.example"

        with mock.patch("socket.gethostname", return_value="timeout-host-1"), mock.patch("socket.getfqdn", side_effect=slow_fqdn):
            t0 = time.monotonic()
            self.assertEqual(report._cached_fqdn("timeout-host-1"), "")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            # Second call is cached and instant.
            t1 = time.monotonic()
            self.assertEqual(report._cached_fqdn("timeout-host-1"), "")
            self.assertLess(time.monotonic() - t1, 0.1)
            self.assertEqual(len(calls), 1)

    def test_bench_json_omits_model_text_without_mutating_live_bench(self):
        own = ".subckt MKOWN a b\nR_CANOWN a b 12.345k\n.ends"
        ibis_text = "[IBIS Ver] 3.2\n[Component] SECRET_CHIP\n"
        ts_text = "# GHz S MA R 50\n1.0 0.5 0\n"
        live = {
            "kispice": 1,
            "sources": [],
            "parts": {
                "R1": {"model": {"type": "spice", "text": own, "pins": [["1", "2"]]}},
                "U1": {"model": {"type": "ibis", "text": ibis_text}},
            },
            "models": [{"match": {}, "model": {"type": "touchstone", "text": ts_text}}],
            "note": "plain note",
        }
        snapshot = json.loads(json.dumps(live))
        proj = SimpleNamespace(lock=threading.RLock(), bench=live)
        redacted = json.loads(report._bench_txt(proj, "", False, report.Cleaner()))
        self.assertEqual(live, snapshot)  # live bench untouched
        self.assertNotIn("CANOWN", json.dumps(redacted))
        self.assertNotIn("[IBIS Ver]", json.dumps(redacted))
        self.assertNotIn("GHz S MA", json.dumps(redacted))
        self.assertEqual(redacted["parts"]["R1"]["model"]["text"]["omitted"], "MKOWN")
        self.assertEqual(redacted["parts"]["R1"]["model"]["text"]["sha256"], hashlib.sha256(own.encode("utf-8")).hexdigest())
        self.assertEqual(redacted["parts"]["U1"]["model"]["text"]["omitted"], "SECRET_CHIP")
        self.assertEqual(redacted["models"][0]["model"]["text"]["omitted"], "touchstone")
        self.assertEqual(redacted["note"], "plain note")
        included = json.loads(report._bench_txt(proj, "", True, report.Cleaner()))
        self.assertIn("CANOWN", json.dumps(included))

        plain = {"kispice": 1, "sources": [], "note": "no models"}
        self.assertEqual(json.loads(report._bench_txt(SimpleNamespace(lock=threading.RLock(), bench=plain), "", False, report.Cleaner())), plain)

    def test_ngspice_txt_filters_lines_and_masks_subcircuit_names(self):
        log.ngspice(
            [
                "stderr Error on line 39 or its substitute: d_canq a b canqm",
                "stderr r.x_r1.r_canq s_r1_1 d2_a inf",
                "stderr Error: circuit not parsed.",
                "stderr doAnalyses: OP:  Timestep too small; trouble with x_r1:s_canq_m-instance s.x_r1.s_canq",
                "stderr Fatal error: k.x_r1.k_canq: coupling to non-existent inductor l.x_r1.l1.",
                "stdout No. of Data Rows : 1",
                "stderr d_canq a b canqm",
            ],
            error="bad model line R_CANQ a b 1k",
            ok=False,
            stage="run",
        )
        session = SimpleNamespace(
            op={"log": ["stderr m.x_r1.m_canq a b c d", "Note: Starting dynamic gmin stepping"]},
            jobs={"j1": SimpleNamespace(id="j1", title="OP", status="failed", log=["stderr SECRET_JOB_LINE", "Warning: singular matrix: check node x_r1.n1"])},
        )
        filtered = report._ngspice_txt(session, models=False)
        self.assertNotIn("canq", filtered.lower())
        self.assertNotIn("SECRET_JOB_LINE", filtered)
        self.assertIn("Error on line 39 or its substitute:", filtered)
        self.assertIn("Error: circuit not parsed.", filtered)
        self.assertIn("Timestep too small; trouble with <inside a model>", filtered)
        self.assertIn("Fatal error: <inside a model>: coupling to non-existent inductor <inside a model>.", filtered)
        self.assertIn("No. of Data Rows : 1", filtered)
        self.assertIn("left out: they can quote a model", filtered)
        self.assertIn("(error left out: it can quote a model)", filtered)
        self.assertIn("check node <inside a model>", filtered)

        raw = report._ngspice_txt(session, models=True)
        self.assertIn("canq", raw.lower())
        self.assertIn("SECRET_JOB_LINE", raw)

    def test_try_circuit_and_log_filter_external_model_lines(self):
        fake_proj = SimpleNamespace(lock=threading.RLock(), bench={}, library=["R_SECRET_CANARY a b 12.345k"])
        with mock.patch.object(report, "Simulator"), mock.patch.object(
            report, "operating_point", side_effect=ValueError("ngspice did not find an operating point. ngspice says: Fatal error: k.x_r1.k_canq: coupling to non-existent inductor l.x_r1.l1.")
        ):
            report.try_circuit(fake_proj)
        self.assertIn("operating point failed, see ngspice.txt", log.text())
        self.assertNotIn("canq", log.text().lower())
        self.assertIn("<inside a model>", log.text())

        log.note("leaked line:   r_secret_canary   a   b   12.345k  ")
        log.note("safe diagnostic line")
        forbidden = report._external_model_lines(fake_proj, None)
        cleaned = report._filter_log_txt(log.text(), forbidden)
        self.assertNotIn("r_secret_canary", cleaned.lower())
        self.assertIn("safe diagnostic line", cleaned)
        self.assertIn("left out: they can quote a model", cleaned)

    def test_deck_omits_top_level_external_lines(self):
        builder = Builder(
            Design("t"),
            {},
            benchmod.empty(),
            library=[
                ".param CANPAR=1.2345",
                ".func canfun(x) {x*6.789}",
                ".SUBCKT MKD K A",
                "R_CANSUB K A {CANPAR*1k}",
                ".ends MKD",
            ],
        )
        builder.deck.lines += builder.library
        builder._record_library()
        omitted = report.redact_deck(builder.deck, include_models=False)
        self.assertNotIn("CANPAR", omitted)
        self.assertNotIn("canfun", omitted)
        self.assertNotIn("CANSUB", omitted)
        self.assertIn("* omitted 2 lines of model files", omitted)
        # Simulator deck stays unchanged.
        worker_text = "\n".join(builder.deck.to_worker())
        self.assertIn("CANPAR", worker_text)
        self.assertIn("canfun", worker_text)
        # With models=True everything stays.
        included = report.redact_deck(builder.deck, include_models=True)
        self.assertIn("CANPAR", included)
        self.assertIn("canfun", included)

    def test_kicad_sch_and_pcb_redaction_keeps_valid_sexp(self):
        from kispice.kicad import sexpr

        sch = (
            '(kicad_sch (version 20230121)\n'
            '  (text ".model CANSCH D(Is=1.2345n)" (at 10 10 0))\n'
            '  (text ".subckt MKS a b\\nR1 a b 1k\\n.ends" (at 10 20 0))\n'
            '  (text "plain note" (at 10 30 0))\n'
            '  (symbol (lib_id "Device:D")\n'
            '    (property "Sim.Params" "Is=1n" (at 0 0 0))\n'
            '    (property "CustomModel" ".model BAD D(Is=2n)" (at 0 0 0))\n'
            '  )\n'
            '  (embedded_files (file (name "secret.lib") (data "AAA")))\n'
            ')\n'
        )
        out_sch = report._redact_kicad_sexp(sch)
        sexpr.parse(out_sch)  # must stay valid
        self.assertNotIn("CANSCH", out_sch)
        self.assertNotIn("MKS", out_sch)
        self.assertNotIn("BAD", out_sch)
        self.assertNotIn("embedded_files", out_sch)
        self.assertNotIn("secret.lib", out_sch)
        self.assertIn("omitted model text", out_sch)
        self.assertIn("plain note", out_sch)
        self.assertIn('property "Sim.Params" ""', out_sch)

        pcb = '(kicad_pcb (general) (embedded_files (file (name "secret.pdf") (data "BBB"))))\n'
        out_pcb = report._redact_kicad_sexp(pcb)
        sexpr.parse(out_pcb)
        self.assertNotIn("embedded_files", out_pcb)
        self.assertNotIn("secret.pdf", out_pcb)

    def test_doctor_trial_run_is_not_recorded_in_log_ngspice(self):
        fake_result = SimpleNamespace(plots=[SimpleNamespace(scalar=lambda n: 2.5)], close=lambda: None)
        fake_worker = SimpleNamespace(run=mock.Mock(return_value=fake_result), stop=mock.Mock())
        with mock.patch("kispice.ngspice.engine.Worker", return_value=fake_worker):
            self.assertEqual(report._trial(SimpleNamespace()), 2.5)
        self.assertEqual(fake_worker.run.call_args.kwargs.get("record"), False)
        self.assertEqual(log.ngspice_runs(), [])

    def test_cli_report_zip_show_and_force(self):
        tmp = Path(tempfile.mkdtemp(prefix="kispice-cli-report-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        proj = _fake_project(tmp / "proj")
        zip_path = tmp / "out.zip"
        with (
            mock.patch("kispice.features.report.Project", return_value=proj),
            mock.patch("kispice.features.report.try_circuit"),
            mock.patch.object(report, "doctor_rows", return_value=[(True, "kicad-cli", "ok")]),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["report", str(proj.folder), "--show"])
            self.assertEqual(rc, 0)
            self.assertIn("=== report.txt ===", out.getvalue())
            self.assertFalse(zip_path.exists())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["report", str(proj.folder), "-o", str(zip_path)])
            self.assertEqual(rc, 0)
            self.assertTrue(zip_path.exists())
            self.assertIn("report.txt", out.getvalue())
            self.assertIn("Nothing was sent", out.getvalue())
            self.assertIn("before you publish", out.getvalue())
            with zipfile.ZipFile(str(zip_path)) as zf:
                self.assertIn("report.txt", zf.namelist())
                self.assertIn("deck.cir", zf.namelist())

            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = cli.main(["report", str(proj.folder), "-o", str(zip_path)])
            self.assertEqual(rc, 2)
            self.assertIn("--force", err.getvalue())

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = cli.main(["report", str(proj.folder), "-o", str(zip_path), "--force", "--files"])
            self.assertEqual(rc, 0)
            with zipfile.ZipFile(str(zip_path)) as zf:
                self.assertTrue(any(n.startswith("files/") for n in zf.namelist()))

    def test_http_report_routes(self):
        tmp = Path(tempfile.mkdtemp(prefix="kispice-http-report-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        proj = _fake_project(tmp)
        session = Session(proj, watch=False)
        self.addCleanup(session.close)
        srv = Server(session, port=0, verbose=False)
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        self.addCleanup(lambda: (srv.quit(), thread.join(3)))
        with mock.patch.object(report, "doctor_rows", return_value=[(True, "kicad-cli", "ok")]):
            status, ctype, raw = _http(srv, "GET", "/api/report?files=1&models=1")
            self.assertEqual(status, 200)
            self.assertIn("application/json", ctype)
            data = json.loads(raw.decode("utf-8"))
            names = [row["name"] for row in data["files"]]
            self.assertIn("report.txt", names)
            self.assertTrue(any(n.startswith("files/") for n in names))
            report_text = next(row["text"] for row in data["files"] if row["name"] == "report.txt")
            self.assertIn("models=yes", report_text)

            status, ctype, zdata = _http(srv, "GET", "/api/report/zip?files=0")
            self.assertEqual(status, 200)
            self.assertEqual(ctype, "application/zip")
            with zipfile.ZipFile(io.BytesIO(zdata)) as zf:
                self.assertIn("report.txt", zf.namelist())
                self.assertFalse(any(n.startswith("files/") for n in zf.namelist()))


class DotUnderscoreTests(unittest.TestCase):
    def test_ignores_macos_dot_underscore_files(self):
        bad = b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \xff\xfe\x80\x81"
        tmp = Path(tempfile.mkdtemp(prefix="kispice-dot_-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        proj_dir = _copy_example(tmp / "proj")
        (proj_dir / "._sensor-board.kicad_sch").write_bytes(bad)
        (proj_dir / "._sensor-board.kicad_pro").write_bytes(bad)
        (proj_dir / "._sensor-board.kicad_pcb").write_bytes(bad)
        models = proj_dir / "kispice-models"
        models.mkdir()
        (models / "._opa.lib").write_bytes(bad)
        (models / "._cap.s2p").write_bytes(bad)
        (models / "._chip.ibs").write_bytes(bad)
        (models / "real.lib").write_text(".subckt REAL 1 2\nR1 1 2 1k\n.ends\n", encoding="utf-8")
        # find_root ignores ._*
        self.assertEqual(find_root(proj_dir), (proj_dir / "sensor-board.kicad_sch").resolve())
        # Session.model_files ignores ._*
        fake_proj = SimpleNamespace(folder=proj_dir, design=SimpleNamespace(components={}), lock=threading.RLock())
        session = Session.__new__(Session)
        session.project = fake_proj
        listed = session.model_files()
        self.assertEqual([row["path"] for row in listed], ["kispice-models/real.lib"])
        # page_svg ignores ._*.svg
        svg_dir = tmp / "svg"
        svg_dir.mkdir()
        (svg_dir / "._root.svg").write_bytes(bad)
        real_svg = svg_dir / "root.svg"
        real_svg.write_text("<svg/>", encoding="utf-8")
        self.assertEqual(page_svg(svg_dir, Page("/", "/", proj_dir / "sensor-board.kicad_sch", "1", "root")), real_svg)
        # LtIndex and LtspiceLibrary.symbol ignore ._*.lib and ._*.asy
        lt = tmp / "lt"
        (lt / "sub").mkdir(parents=True)
        (lt / "cmp").mkdir(parents=True)
        (lt / "sym").mkdir(parents=True)
        (lt / "sub" / "._foo.lib").write_bytes(bad)
        (lt / "cmp" / "._standard.dio").write_bytes(bad)
        (lt / "sym" / "._foo.asy").write_bytes(bad)
        idx = library.LtIndex(lt, tmp / "idx.json")
        self.assertEqual(idx.entries, [])
        lib = LtspiceLibrary()
        lib._folders = [lt]
        self.assertIsNone(lib.symbol("._foo"))


class AcceptanceTests(unittest.TestCase):
    def test_dummy_feature_adds_route_command_and_job(self):
        dummy = types.ModuleType("kispice.features.dummy_test")

        def dummy_route(s, m, q, b):
            job = s.start("dummy", "Dummy job", lambda j: {"ok": True, "echo": "hello"})
            self.assertTrue(job.finished.wait(5))
            return job.view(full=True)

        def dummy_cmd(args):
            return 0 if args.flag else 1

        def add_commands(command):
            p = command("dummy", dummy_cmd, "Dummy test command.", project=False)
            p.add_argument("--flag", action="store_true")

        dummy.ROUTES = [("GET", r"/api/dummy", dummy_route)]
        dummy.add_commands = add_commands

        tmp = Path(tempfile.mkdtemp(prefix="kispice-dummy-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        proj = _fake_project(tmp)
        session = Session(proj, watch=False)
        self.addCleanup(session.close)

        with mock.patch.object(features, "FEATURES", features.FEATURES + (dummy,)):
            # 1. Command
            args = cli.parser().parse_args(["dummy", "--flag"])
            self.assertEqual(args.work(args), 0)
            # 2. Route and 3. Job
            srv = Server(session, port=0, verbose=False)
            thread = threading.Thread(target=srv.run, daemon=True)
            thread.start()
            self.addCleanup(lambda: (srv.quit(), thread.join(3)))
            status, _, body = _http(srv, "GET", "/api/dummy")
            self.assertEqual(status, 200)
            data = json.loads(body.decode("utf-8"))
            self.assertEqual(data["kind"], "dummy")
            self.assertEqual(data["status"], "done")
            self.assertEqual(data["result"], {"ok": True, "echo": "hello"})

    def test_api_doc_matches_server_routes_both_ways(self):
        text = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
        doc = {(m, re.sub(r"/(?:ID|N)\b", "/{x}", p)) for m, p in re.findall(r"\b(GET|POST|PUT|DELETE)\s+(/api/[a-zA-Z0-9_/]+)", text)}
        srv = {("GET", "/api/events"), ("POST", "/api/quit"), ("POST", "/api/remove")}
        for method, pattern, _ in server._COMPILED:
            pat = pattern.pattern[:-2]  # strip \Z
            if pat == "/api/(undo|redo)":
                srv.add((method, "/api/undo"))
                srv.add((method, "/api/redo"))
            else:
                srv.add((method, re.sub(r"\([^)]+\)", "{x}", pat)))
        self.assertEqual(sorted(doc - srv), [], "routes in docs/API.md but not in server")
        self.assertEqual(sorted(srv - doc), [], "routes in server but not in docs/API.md")

    def test_home_of_another_user_and_a_broken_schematic_stay_out(self) -> None:
        for path in ("/Users/alice.wang", "/home/alice.wang", "C:\\Users\\alice.wang", "C:/Users/alice.wang", "file:///Users/alice.wang"):
            with self.subTest(path=path):
                self.assertNotIn("alice", report._reduce_other_paths("dir=%s" % path))
        broken = '(kicad_sch (text ".model CANSCH D(Is=1.2345n)"'
        self.assertNotIn("CANSCH", report._redact_kicad_sexp(broken))



if __name__ == "__main__":
    unittest.main()
