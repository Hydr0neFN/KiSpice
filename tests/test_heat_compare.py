"""Tests for comparing temperatures of two boards (kispice.sim.heat_compare & feature)."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests import ngrun
from kispice.__main__ import parser
from kispice.api import Problem
from kispice.features.heat_compare import _compare, _compare_table, _missing_library_notes, _outside_files, _revisions, _revision_notes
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
        self.assertEqual((ans["state_a"], ans["state_b"], ans["doubts"]), ("settled", "too hot", []))
        # "settled" is the normal case and stays out of the text: next to "Not complete" it looks like a contradiction.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _compare_table(ans)
        self.assertEqual(out.getvalue().splitlines()[0], "Before: rev1  Now: now (too hot)")
        self.assertNotIn("settled", out.getvalue())
        # A doubt of one side is a doubt of the change.
        a.doubts, b.doubts = ["short", "copper"], ["short"]
        self.assertEqual(compare_results(a, b, comps_a, comps_b, label_a="rev1", label_b="now").answer()["doubts"], ["short", "copper"])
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

    def test_missing_library_file_adds_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            fake_before = SimpleNamespace(
                folder=folder,
                design=SimpleNamespace(
                    components={
                        "D1": SimpleNamespace(fields={"Sim.Library": "../lib/missing.lib"}),
                        "D2": SimpleNamespace(fields={"Sim.Library": "present.lib"}),
                        "R1": SimpleNamespace(fields={}),
                    }
                ),
            )
            (folder / "present.lib").write_text(".model DOK D()\n", encoding="utf-8")
            notes = _missing_library_notes(fake_before, "HEAD")
            self.assertEqual(notes, ["Revision HEAD: the library file ../lib/missing.lib of D1 was not found."])

            # At most 8 files are listed.
            many_comps = {
                f"D{i}": SimpleNamespace(fields={"Sim.Library": f"m{i}.lib"})
                for i in range(10)
            }
            fake_many = SimpleNamespace(folder=folder, design=SimpleNamespace(components=many_comps))
            self.assertEqual(len(_missing_library_notes(fake_many, "abc1234")), 8)


@unittest.skipUnless(KICAD, "KiCad is not installed")
class CompareBoard(unittest.TestCase):
    def _copy_example(self, dest: Path) -> Path:
        ngrun.copy_project(EXAMPLE, dest)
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

    @unittest.skipUnless(GIT, "git is not installed")
    def test_outside_model_file_is_preserved_in_git_compare(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "board"
            lib = base / "lib"
            lib.mkdir()
            model_text = ".model D_EXT D(Is=1e-9 Rs=2 N=1.5)\n"
            (lib / "m.lib").write_text(model_text, encoding="utf-8")

            pro = self._copy_example(repo)
            sch = repo / "sensor-board.kicad_sch"
            text = sch.read_text(encoding="utf-8")
            anchor = '(property "Reference" "D1" (at 54.61 35.306 0) (effects (font (size 1.27 1.27))))'
            self.assertIn(anchor, text)
            props = (
                '\n\t\t(property "Sim.Device" "D" (at 54.61 38.1 0) (hide yes) (effects (font (size 1.27 1.27))))'
                '\n\t\t(property "Sim.Library" "../lib/m.lib" (at 54.61 38.1 0) (hide yes) (effects (font (size 1.27 1.27))))'
                '\n\t\t(property "Sim.Name" "D_EXT" (at 54.61 38.1 0) (hide yes) (effects (font (size 1.27 1.27))))'
                '\n\t\t(property "Sim.Pins" "1=K 2=A" (at 54.61 38.1 0) (hide yes) (effects (font (size 1.27 1.27))))'
            )
            sch.write_text(text.replace(anchor, anchor + props, 1), encoding="utf-8")

            _git(repo, "init", "-b", "main")
            _git(repo, "config", "core.autocrlf", "false")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "with external model")

            pb = Project(pro)
            bench = dict(pb.bench)
            bench["analysis"] = {"type": "op"}
            bench["heat"] = {"cell": 2, "traces": False, "parts": {"U1": {"power": 0.8}}}
            pb.set_bench(bench, save=False)

            sim = Simulator()
            try:
                with export_revision(pro, "HEAD", outside=_outside_files(pb)) as exp:
                    pa = Project(exp.root, info=pb.info, use_bench=False)
                    notes = _revision_notes(pb, exp) + _missing_library_notes(pa, exp.rev)
                    ans = compare(sim, pa, pb, label_a="HEAD", label_b="now", notes=notes).answer()
            finally:
                sim.close()

            self.assertEqual(pa.library, pb.library)
            self.assertIn(
                "Files outside the project folder are the present ones: ../lib/m.lib.",
                ans["notes"],
            )
            for row in ans["rows"]:
                if row["change"] is not None:
                    self.assertAlmostEqual(row["change"], 0.0, places=6)

    def test_equal_labels_include_folder_names_and_missing_pro(self):
        from kispice.features.heat_compare import _find_other
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pro_a = self._copy_example(base / "board-a")
            pro_b = self._copy_example(base / "board-b")
            pa = Project(pro_a)
            pb = Project(pro_b)
            bench = dict(pb.bench)
            bench["analysis"] = {"type": "op"}
            bench["heat"] = {"cell": 2, "traces": False, "parts": {"U1": {"power": 0.5}}}
            pb.set_bench(bench, save=False)
            sim = Simulator()
            try:
                ans = compare(sim, pa, pb).answer()
            finally:
                sim.close()
            self.assertEqual(ans["label_a"], "board-a/sensor-board")
            self.assertEqual(ans["label_b"], "board-b/sensor-board")
            missing = base / "no-such-file.kicad_pro"
            with self.assertRaises(ValueError) as ctx:
                _find_other(str(missing))
            self.assertIn("no-such-file.kicad_pro", str(ctx.exception))

    def test_compare_with_bare_kicad_pcb_uses_project_schematic(self):
        # share P1: --with b.kicad_pcb (no b.kicad_sch) uses PROJECT's schematic + b.kicad_pcb.
        import contextlib, io, json, shutil
        from kispice.__main__ import main
        from kispice.features.heat_compare import _check_project_path
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pro = self._copy_example(base / "proj")
            pcb = pro.with_suffix(".kicad_pcb")
            second = base / "proj" / "b.kicad_pcb"
            shutil.copy2(pcb, second)

            # API path validator accepts the bare .kicad_pcb.
            self.assertEqual(_check_project_path(str(second)), second.resolve())

            out_cmp, err_cmp = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_cmp), contextlib.redirect_stderr(err_cmp):
                rc_cmp = main(["heat-compare", str(pro), "--with", str(second), "--cell", "2", "--no-traces", "--power", "U1=0.5", "--json"])
            out_heat, err_heat = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_heat), contextlib.redirect_stderr(err_heat):
                rc_heat = main(["heat", str(pro), "--cell", "2", "--no-traces", "--power", "U1=0.5", "--json"])
            self.assertEqual(rc_cmp, rc_heat)
            ans = json.loads(out_cmp.getvalue())
            self.assertEqual(ans["label_a"], "b")
            for row in ans["rows"]:
                if row["change"] is not None:
                    self.assertAlmostEqual(row["change"], 0.0, places=6)


if __name__ == "__main__":
    unittest.main()
