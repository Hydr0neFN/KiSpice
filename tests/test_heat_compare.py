"""Tests for comparing temperatures of two boards (kispice.sim.heat_compare & feature)."""

from __future__ import annotations

import os
import re
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests import ngrun
from kispice import server
from kispice.__main__ import parser
from kispice.api import Problem
from kispice.features.heat_compare import _compare, _revisions
from kispice.kicad.revision import export_revision
from kispice.project import Project
from kispice.sim.analysis import Simulator
from kispice.sim.heat import HeatResult, PartHeat
from kispice.sim.heat_compare import compare, compare_png, compare_results

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()
GIT = shutil.which("git")


def _png_size(data: bytes) -> tuple[int, int]:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    w, h = struct.unpack(">II", data[16:24])
    return w, h


def _git(repo: Path, *args: str) -> None:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })
    subprocess.run([GIT, *args], cwd=str(repo), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def _strip_zones(pcb: Path) -> None:
    """Remove filled zone polygons from a KiCad PCB so copper area decreases clearly."""
    text = pcb.read_text(encoding="utf-8")
    out = []
    i = 0
    while i < len(text):
        idx = text.find("\t(zone", i)
        if idx < 0:
            idx = text.find("\n(zone", i)
        if idx < 0:
            out.append(text[i:])
            break
        out.append(text[i:idx])
        depth = 0
        j = text.find("(", idx)
        while j < len(text):
            if text[j] == "(":
                depth += 1
            elif text[j] == ")":
                depth -= 1
                if depth == 0:
                    j += 1
                    break
            j += 1
        i = j
    pcb.write_text("".join(out), encoding="utf-8")


class CompareLogic(unittest.TestCase):
    def test_rows_sorting_only_parts_and_notes(self) -> None:
        a = HeatResult(
            state="settled",
            ambient=27.0,
            parts={
                "Q1": PartHeat(ref="Q1", power=1.0, source="typed", high=91.0, low=91.0, state="ok"),
                "U1": PartHeat(ref="U1", power=0.5, source="typed", high=60.0, low=60.0, state="ok"),
                "R_OLD": PartHeat(ref="R_OLD", power=0.1, source="simulation", high=35.0, low=35.0, state="ok"),
            },
        )
        b = HeatResult(
            state="too hot",
            ambient=27.0,
            parts={
                "Q1": PartHeat(ref="Q1", power=1.0, source="typed", high=74.0, low=74.0, state="ok"),
                "U1": PartHeat(ref="U1", power=0.5, source="typed", high=130.0, low=130.0, state="too hot"),
                "R_NEW": PartHeat(ref="R_NEW", power=0.2, source="simulation", high=40.0, low=40.0, state="ok"),
            },
        )
        comps_a = {
            "Q1": SimpleNamespace(footprint="TO-252", value="2N7002"),
            "U1": SimpleNamespace(footprint="SOT-23", value="1117-5"),
        }
        comps_b = {
            "Q1": SimpleNamespace(footprint="SO-8", value="2N7002"),
            "U1": SimpleNamespace(footprint="SOT-23", value="1117-3.3"),
        }
        ans = compare_results(a, b, comps_a, comps_b, label_a="rev1", label_b="now").answer()
        self.assertEqual((ans["state_a"], ans["state_b"]), ("settled", "too hot"))
        # U1 |+70| > Q1 |-17|; then only parts (R_NEW, R_OLD).
        self.assertEqual([r["ref"] for r in ans["rows"]], ["U1", "Q1", "R_NEW", "R_OLD"])
        by_ref = {r["ref"]: r for r in ans["rows"]}
        self.assertAlmostEqual(by_ref["Q1"]["change"], -17.0)
        self.assertAlmostEqual(by_ref["U1"]["change"], 70.0)
        self.assertEqual(by_ref["R_OLD"]["only"], "a")
        self.assertEqual(by_ref["R_NEW"]["only"], "b")
        self.assertIsNone(by_ref["R_OLD"]["change"])
        self.assertIn("footprint", by_ref["Q1"]["note"])
        self.assertIn("value", by_ref["U1"]["note"])
        self.assertEqual(len(ans["notes"]), 2)

    def test_compare_png_uses_shared_scale_and_pads_sizes(self) -> None:
        answer = {
            "low": 25.0,
            "high": 75.0,
            "map_a": {"nx": 4, "ny": 3, "layers": [{"name": "F.Cu", "values": [25.0] * 12}]},
            "map_b": {"nx": 6, "ny": 5, "layers": [{"name": "F.Cu", "values": [75.0] * 30}]},
        }
        data = compare_png(answer)
        w, h = _png_size(data)
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)
        # Side by side with 4-cell gap: (6 + 4 + 6) = 16 cells wide, 5 cells high.
        self.assertEqual(w * 5, h * 16)

    def test_cli_parser_and_route_validation(self) -> None:
        args = parser().parse_args(["heat-compare", "proj", "--rev", "HEAD~1", "--own-bench", "--png", "out.png", "--tran", "1m", "--json"])
        self.assertEqual(args.work.__module__, "kispice.features.heat_compare")
        self.assertEqual((args.rev, args.own_bench, args.png, args.tran, args.json), ("HEAD~1", True, "out.png", "1m", True))

        with tempfile.TemporaryDirectory() as tmp:
            txt = Path(tmp) / "not_a_project.txt"
            txt.write_text("hi", encoding="utf-8")
            fake_session = SimpleNamespace(project=SimpleNamespace(folder=Path(tmp)))
            with self.assertRaises(Problem):
                _compare(fake_session, None, {}, {})
            with self.assertRaises(Problem):
                _compare(fake_session, None, {}, {"rev": "HEAD", "project": str(txt)})
            with self.assertRaises(Problem):
                _compare(fake_session, None, {}, {"rev": "--help"})
            with self.assertRaises(Problem):
                _compare(fake_session, None, {}, {"project": str(txt)})
            self.assertEqual(_revisions(fake_session, None, {}, {}), [])


@unittest.skipUnless(KICAD, "KiCad is not installed")
class CompareBoard(unittest.TestCase):
    def _copy_example(self, dest: Path) -> Path:
        shutil.copytree(EXAMPLE, dest)
        return dest / "sensor-board.kicad_pro"

    def test_same_board_gives_zero_change_and_shared_scale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pro_a = self._copy_example(Path(tmp) / "a")
            pro_b = self._copy_example(Path(tmp) / "b")
            pa, pb = Project(pro_a), Project(pro_b)
            bench = dict(pb.bench)
            bench["analysis"] = {"type": "op"}
            bench["heat"] = {"cell": 2, "traces": False, "parts": {"U1": {"power": 0.8}}}
            pb.set_bench(bench, save=False)
            sim = Simulator()
            try:
                ans = compare(sim, pa, pb).answer()
            finally:
                sim.close()
            self.assertEqual(ans["state_a"], ans["state_b"])
            self.assertEqual(ans["map_a"]["low"], ans["low"])
            self.assertEqual(ans["map_b"]["low"], ans["low"])
            self.assertEqual(ans["map_a"]["high"], ans["high"])
            self.assertEqual(ans["map_b"]["high"], ans["high"])
            for row in ans["rows"]:
                if row["change"] is not None:
                    self.assertAlmostEqual(row["change"], 0.0, places=6)

    @unittest.skipUnless(GIT, "git is not installed")
    def test_more_copper_is_colder_across_git_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "board"
            pro = self._copy_example(repo)
            pcb = repo / "sensor-board.kicad_pcb"
            full_pcb = pcb.read_text(encoding="utf-8")

            _git(repo, "init", "-b", "main")
            _git(repo, "config", "core.autocrlf", "false")
            # Revision 1: stripped copper zones (less copper -> hotter).
            _strip_zones(pcb)
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "less copper")

            # Revision 2 (current): restored copper zones (more copper -> colder).
            pcb.write_text(full_pcb, encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "more copper")

            pb = Project(pro)
            bench = dict(pb.bench)
            bench["analysis"] = {"type": "op"}
            bench["heat"] = {"cell": 2, "traces": False, "parts": {"U1": {"power": 1.0}}}
            pb.set_bench(bench, save=False)

            sim = Simulator()
            try:
                with export_revision(pro, "HEAD~1") as exp:
                    pa = Project(exp.root, info=pb.info, use_bench=False)
                    ans = compare(sim, pa, pb, label_a="HEAD~1", label_b="now").answer()
            finally:
                sim.close()

            by_ref = {r["ref"]: r for r in ans["rows"]}
            u1 = by_ref["U1"]
            self.assertIsNotNone(u1["change"])
            self.assertLess(u1["change"], 0.0, f"expected more copper to cool U1, got {u1}")
            self.assertEqual(ans["map_a"]["low"], ans["map_b"]["low"])
            self.assertEqual(ans["map_a"]["high"], ans["map_b"]["high"])
            self.assertGreater(len(compare_png(ans)), 0)


if __name__ == "__main__":
    unittest.main()
