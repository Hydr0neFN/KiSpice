"""The code models of ngspice are files of their own (*.cm). On some Linux systems they are in another package than the library."""
import dataclasses
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import ngrun
from kispice.kicad.cli import KiCad, KiCadError, _find_codemodels
from kispice.ngspice.engine import EngineError, Worker


class Place(unittest.TestCase):
    def test_a_folder_counts_only_with_a_code_model(self):
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as name:
            root = Path(name).resolve()
            library, folder = root / "lib" / "libngspice.so.0", root / "lib" / "ngspice"
            folder.mkdir(parents=True)
            library.write_text("")
            with mock.patch.dict(os.environ):
                os.environ.pop("KISPICE_CODEMODELS", None)
                self.assertIsNone(_find_codemodels(str(library)))
                self.assertIsNone(_find_codemodels(None))
                os.environ["KISPICE_CODEMODELS"] = str(folder)
                self.assertIsNone(_find_codemodels(None))
                (folder / "analog.cm").write_text("")
                self.assertEqual(_find_codemodels(None), str(folder))
                del os.environ["KISPICE_CODEMODELS"]
                self.assertEqual(_find_codemodels(str(library)), str(folder))


class Refused(unittest.TestCase):
    def test_a_warning_about_a_lock_file_does_not_hide_the_reason(self):
        """Two kicad-cli that start together: the warning goes to stderr, the reason to stdout."""
        fake = "import sys; print('03:41:26: Warning: Invalid lock file \"/tmp/org.kicad.kicad/instances/kicad-cli-10.0\".', file=sys.stderr); print('%s'); sys.exit(2)"
        for reason, text in (("R_pkg is missing", "R_pkg is missing"), ("", "03:41:26: Warning: Invalid lock file")):
            with self.subTest(reason), self.assertRaises(KiCadError) as caught:
                KiCad(cli=[sys.executable, "-c", fake % reason]).run("sch", "export")
            self.assertIn("failed (exit 2): " + text, str(caught.exception))
            self.assertEqual("lock file" in str(caught.exception), not reason)


@unittest.skipUnless(ngrun.NGLIB, "ngspice is not installed")
class Missing(unittest.TestCase):
    def test_a_circuit_that_needs_them_says_which_package_to_install(self):
        worker = Worker(dataclasses.replace(ngrun.KICAD, codemodels=None))
        self.addCleanup(worker.stop)
        ends = ["V1 b 0 1", "R1 a 0 1k", ".end"]
        # The file spinit of a Linux package loads the code models too, so ngspice looks for that file in an empty folder.
        with tempfile.TemporaryDirectory(prefix="kispice-test-") as empty, mock.patch.dict(os.environ, SPICE_SCRIPTS=empty):
            for lines in (["A1 b a g", ".model g gain(gain=2)"], ["E1 a 0 POLY(1) b 0 0 2"]):
                with self.subTest(lines=lines), self.assertRaisesRegex(EngineError, "needs the code models of ngspice.* sudo apt install ngspice"):
                    worker.run(["* t"] + lines + ends, ["op"])
                run = worker.run(["* t", "E1 a 0 b 0 2"] + ends, ["op"])  # the next circuit runs
                self.addCleanup(run.close)
                self.assertAlmostEqual(run.plots[-1].scalar("a"), 2.0)


if __name__ == "__main__":
    unittest.main()
