"""Regression tests for each report folder in tests/reports/."""

import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

from kispice.ngspice.engine import Worker
from kispice.project import Project
from kispice.sim.analysis import Simulator, operating_point
from tests import ngrun

KICAD = ngrun.installed()
REPORTS_DIR = Path(__file__).resolve().parent / "reports"
_ANALYSIS_RE = re.compile(r"^\.(op|tran|ac|dc)(\s|$)", re.IGNORECASE)


def _report_folders() -> List[Path]:
    if not REPORTS_DIR.is_dir():
        return []
    return sorted(p for p in REPORTS_DIR.iterdir() if p.is_dir() and not p.name.startswith((".", "_")))


def _find_root_schematic(folder: Path) -> Optional[Path]:
    search = folder / "files" if (folder / "files").is_dir() else folder
    schematics = sorted(search.rglob("*.kicad_sch"))
    if not schematics:
        return None
    for sch in schematics:
        if sch.with_suffix(".kicad_pro").is_file():
            return sch
    return schematics[0]


def _split_deck(text: str) -> Tuple[List[str], List[str]]:
    lines: List[str] = []
    commands: List[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.lower() == ".end":
            continue
        if _ANALYSIS_RE.match(stripped):
            commands.append(stripped[1:])
        else:
            lines.append(raw)
    lines.append(".end")
    return lines, commands or ["op"]


@unittest.skipUnless(KICAD, "KiCad is not installed")
class Reports(unittest.TestCase):
    def test_reports(self) -> None:
        folders = _report_folders()
        self.assertGreater(len(folders), 0, "Expected at least one example report in tests/reports/")
        worker = Worker(KICAD)
        try:
            for folder in folders:
                with self.subTest(report=folder.name):
                    root = _find_root_schematic(folder)
                    if root is not None:
                        self._run_project(folder, root)
                    else:
                        self._run_deck(worker, folder)
        finally:
            worker.close()

    def test_report_with_project_files(self) -> None:
        example = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
        with tempfile.TemporaryDirectory(prefix="kispice-report-test-") as tmp:
            folder = Path(tmp) / "with-files"
            ngrun.copy_project(example, folder / "files")
            root = _find_root_schematic(folder)
            assert root is not None
            self._run_project(folder, root)

    def _run_project(self, folder: Path, original_root: Path) -> None:
        rel = original_root.relative_to(folder)
        with tempfile.TemporaryDirectory(prefix="kispice-report-test-") as tmp:
            copy_dir = Path(tmp) / folder.name
            shutil.copytree(folder, copy_dir)
            root = copy_dir / rel
            bench_json = copy_dir / "bench.json"
            bench_target = root.with_suffix(".kispice.json")
            if bench_json.is_file() and not bench_target.exists():
                try:
                    data = json.loads(bench_json.read_text(encoding="utf-8"))
                except ValueError:
                    data = None
                if isinstance(data, dict) and "error" not in data:
                    bench_target.write_text(json.dumps(data, indent=2), encoding="utf-8")
            project = Project(root)
            sim = Simulator()
            try:
                point = operating_point(sim, project)
                self.assertTrue(point.result.ok, point.result.run.error or "operating point failed")
                self.assertEqual(point.result.run.error, "")
            finally:
                sim.close()

    def _run_deck(self, worker: Worker, folder: Path) -> None:
        deck_path = folder / "deck.cir"
        self.assertTrue(deck_path.is_file(), "Report %s has neither project files nor deck.cir" % folder.name)
        lines, commands = _split_deck(deck_path.read_text(encoding="utf-8"))
        run = worker.run(lines, commands)
        try:
            self.assertTrue(run.ok, run.error or "\n".join(run.log[-20:]))
            self.assertEqual(run.error, "")
        finally:
            run.close()


if __name__ == "__main__":
    unittest.main()
