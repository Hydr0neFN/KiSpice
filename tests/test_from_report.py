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


if __name__ == "__main__":
    unittest.main()
