"""Tests for tests/from_report.py."""

import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from tests import from_report

GOOD_DECK = "* divider\nV1 a 0 5\nR1 a b 1k\nR2 b 0 1k\n.op\n.end\n"
OMITTED_DECK = (
    "* circuit\n"
    "* omitted model OPA999 from opa999.lib (sha256: deadbeef)\n"
    "XU1 a b 0 OPA999\n"
    ".op\n"
    ".end\n"
)


def _write_zip(path: Path, entries) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.external_attr = mode << 16
            zf.writestr(info, data)
    return path


class FromReport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="kispice-from-report-")
        self.tmp = Path(self._tmp.name)
        self.dest = self.tmp / "reports"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_good_zip(self) -> None:
        archive = _write_zip(self.tmp / "good.zip", [
            ("report.txt", b"KiSpice test\n", 0o100644),
            ("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644),
            ("bench.json", b"{}\n", 0o100644),
        ])
        out = from_report.import_report(archive, "good-case", dest_root=self.dest)
        self.assertEqual(out, self.dest / "good-case")
        self.assertTrue((out / "report.txt").is_file())
        self.assertEqual((out / "deck.cir").read_text(encoding="utf-8"), GOOD_DECK)

    def test_refuses_dot_dot(self) -> None:
        archive = _write_zip(self.tmp / "dotdot.zip", [
            ("../escape.txt", b"bad", 0o100644),
        ])
        with self.assertRaises(from_report.ReportError):
            from_report.import_report(archive, "bad-dotdot", dest_root=self.dest)
        self.assertFalse((self.dest / "bad-dotdot").exists())
        self.assertFalse((self.dest / "escape.txt").exists())

    def test_refuses_absolute_path(self) -> None:
        for raw in ("/etc/passwd", "C:\\Windows\\System32\\cmd.exe"):
            with self.subTest(path=raw):
                archive = _write_zip(self.tmp / "abs.zip", [(raw, b"bad", 0o100644)])
                with self.assertRaises(from_report.ReportError):
                    from_report.import_report(archive, "bad-abs", dest_root=self.dest)
                self.assertFalse((self.dest / "bad-abs").exists())

    def test_refuses_symlink(self) -> None:
        archive = _write_zip(self.tmp / "link.zip", [
            ("evil", b"/etc/passwd", stat.S_IFLNK | 0o777),
        ])
        with self.assertRaises(from_report.ReportError):
            from_report.import_report(archive, "bad-link", dest_root=self.dest)
        self.assertFalse((self.dest / "bad-link").exists())

    def test_refuses_too_large(self) -> None:
        # Compress 21 MB of zeros cleanly (tiny zip on disk, > 20 MB unpacked).
        big = b"0" * (21 * 1024 * 1024)
        archive = _write_zip(self.tmp / "big.zip", [("big.txt", big, 0o100644)])
        with self.assertRaises(from_report.ReportError) as ctx:
            from_report.import_report(archive, "bad-size", dest_root=self.dest)
        self.assertIn("20 MB", str(ctx.exception))
        self.assertFalse((self.dest / "bad-size").exists())

    def test_refuses_omitted_models_and_explains(self) -> None:
        archive = _write_zip(self.tmp / "omitted.zip", [
            ("report.txt", b"KiSpice test\n", 0o100644),
            ("deck.cir", OMITTED_DECK.encode("utf-8"), 0o100644),
        ])
        with self.assertRaises(from_report.ReportError) as ctx:
            from_report.import_report(archive, "missing-model", dest_root=self.dest)
        msg = str(ctx.exception)
        self.assertIn("OPA999", msg)
        self.assertIn("--files", msg)
        self.assertIn("--models", msg)
        self.assertFalse((self.dest / "missing-model").exists())

    def test_refuses_invalid_name(self) -> None:
        archive = _write_zip(self.tmp / "ok.zip", [("report.txt", b"ok\n", 0o100644)])
        for name in ("../evil", "a/b", "", ".."):
            with self.subTest(name=name):
                with self.assertRaises(from_report.ReportError):
                    from_report.import_report(archive, name, dest_root=self.dest)

    def test_cli_reports_omitted_models(self) -> None:
        archive = _write_zip(self.tmp / "cli-omitted.zip", [
            ("deck.cir", OMITTED_DECK.encode("utf-8"), 0o100644),
        ])
        done = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parent / "from_report.py"), str(archive), "cli-missing"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("OPA999", done.stderr)
        self.assertIn("--files", done.stderr)
        self.assertIn("--models", done.stderr)

    def test_allows_report_build_names_including_cleaned_user(self) -> None:
        archive = _write_zip(self.tmp / "full.zip", [
            ("report.txt", b"ok\n", 0o100644),
            ("log.txt", b"ok\n", 0o100644),
            ("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644),
            ("ngspice.txt", b"ok\n", 0o100644),
            ("bench.json", b"{}\n", 0o100644),
            ("files/error.txt", b"err\n", 0o100644),
            ("files/sub/_user_-board.kicad_sch", b"(kicad_sch)\n", 0o100644),
            ("files/board.kicad_pcb", b"(kicad_pcb)\n", 0o100644),
            ("files/board.kicad_pro", b"{}\n", 0o100644),
        ])
        out = from_report.import_report(archive, "full-case", dest_root=self.dest)
        self.assertTrue((out / "files" / "sub" / "_user_-board.kicad_sch").is_file())
        self.assertTrue((out / "files" / "error.txt").is_file())

    def test_refuses_unexpected_hidden_colon_ctrl_win_device_and_trailing(self) -> None:
        bad_names = [
            ".git/config",
            "files/.hidden.kicad_sch",
            "files/a.txt:ads",
            "files/C:/x.kicad_sch",
            "files/a\x1bb.kicad_sch",
            "files/NUL",
            "files/nul.kicad_sch",
            "files/CON.kicad_pro",
            "files/AUX.kicad_pcb",
            "files/PRN.kicad_sch",
            "files/COM1.kicad_sch",
            "files/LPT9.kicad_pro",
            "files/dot. ",
            "files/CONIN$.kicad_sch",
            "files/a<b>.kicad_sch",
            "files/what?.kicad_sch",
            "files/other.txt",
            "extra.txt",
            "DECK.CIR",
        ]
        for idx, bad in enumerate(bad_names):
            with self.subTest(name=bad):
                archive = _write_zip(self.tmp / ("bad-%d.zip" % idx), [
                    ("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644),
                    (bad, b"x", 0o100644),
                ])
                case = "bad-name-%d" % idx
                with self.assertRaises(from_report.ReportError):
                    from_report.import_report(archive, case, dest_root=self.dest)
                self.assertFalse((self.dest / case).exists())
                self.assertEqual(list(self.dest.glob(".report-*")) if self.dest.exists() else [], [])

    def test_refuses_too_many_entries(self) -> None:
        entries = [("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644)]
        entries.extend(("files/s%d.kicad_sch" % i, b"", 0o100644) for i in range(from_report.MAX_ENTRIES))
        archive = _write_zip(self.tmp / "many.zip", entries)
        with self.assertRaises(from_report.ReportError):
            from_report.import_report(archive, "many-case", dest_root=self.dest)
        self.assertFalse((self.dest / "many-case").exists())

    def test_refuses_case_insensitive_duplicates_and_file_dir_clash(self) -> None:
        dup = _write_zip(self.tmp / "dup.zip", [
            ("files/Board.kicad_sch", b"(kicad_sch)\n", 0o100644),
            ("files/board.kicad_sch", b"(kicad_sch)\n", 0o100644),
        ])
        with self.assertRaises(from_report.ReportError):
            from_report.import_report(dup, "dup-case", dest_root=self.dest)
        self.assertFalse((self.dest / "dup-case").exists())

        clash = _write_zip(self.tmp / "clash.zip", [
            ("files/sub.kicad_sch", b"x", 0o100644),
            ("files/sub.kicad_sch/inner.kicad_sch", b"y", 0o100644),
        ])
        with self.assertRaises(from_report.ReportError):
            from_report.import_report(clash, "clash-case", dest_root=self.dest)
        self.assertFalse((self.dest / "clash-case").exists())

    def test_refuses_omitted_models_in_bench_json(self) -> None:
        bench = b'{"parts": {"R1": {"model": {"type": "spice", "text": {"omitted": "MKOWN", "sha256": "abcd"}}}}}\n'
        archive = _write_zip(self.tmp / "bench-omitted.zip", [
            ("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644),
            ("bench.json", bench, 0o100644),
        ])
        with self.assertRaises(from_report.ReportError) as ctx:
            from_report.import_report(archive, "bench-missing", dest_root=self.dest)
        self.assertIn("MKOWN", str(ctx.exception))
        self.assertIn("--models", str(ctx.exception))
        self.assertFalse((self.dest / "bench-missing").exists())

    def test_refuses_archives_that_python_cannot_read(self) -> None:
        deep = _write_zip(self.tmp / "deep.zip", [("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644), ("bench.json", b"[" * 200000, 0o100644)])
        locked = _write_zip(self.tmp / "locked.zip", [("deck.cir", GOOD_DECK.encode("utf-8"), 0o100644)])
        data = bytearray(locked.read_bytes())
        data[6] |= 1  # the flag "encrypted" in the local header and in the directory
        data[data.index(b"PK\x01\x02") + 8] |= 1
        locked.write_bytes(bytes(data))
        packed = self.tmp / "lzma.zip"
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_LZMA) as zf:
            zf.writestr("deck.cir", GOOD_DECK)
        for archive in (deep, locked, packed):
            with self.subTest(archive=archive.name):
                with self.assertRaises(from_report.ReportError):
                    from_report.import_report(archive, "unreadable", dest_root=self.dest)
                self.assertFalse((self.dest / "unreadable").exists())


if __name__ == "__main__":
    unittest.main()
