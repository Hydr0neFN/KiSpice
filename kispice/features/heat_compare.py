"""Compare the temperatures of two boards: session state, HTTP routes and the command "heat-compare"."""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import kicad
from ..api import Problem, Query, Route, as_object
from ..kicad.revision import RevisionError, export_revision, list_revisions, missing_files
from ..kicad.schematic import find_root
from ..ngspice.engine import Cancelled
from ..project import Project
from ..session import Job, Session
from ..sim.analysis import Simulator
from ..sim.heat_compare import compare, compare_png
from ..terminal import FAIL, PASS, UNVERIFIED, Command, add_analysis, analysis_in, changes_in, open_project, show, table, unit_text
from .heat import _check_pads, _pads_in


def _check_project_path(raw: Any) -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise Problem(400, "project must be a path of a KiCad project")
    try:
        return find_root(Path(raw.strip()))
    except (ValueError, OSError) as exc:
        raise Problem(400, str(exc)) from None


def _check_rev_arg(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise Problem(400, "rev must be a git revision")
    text = raw.strip()
    if text.startswith("-"):
        raise Problem(400, "git revision must not start with '-'")
    return text


def _outside_files(project: Project) -> List[Path]:
    """Return the files outside the project folder that the project names by a relative path. An absolute path works from any folder."""
    base = os.path.normcase(os.path.realpath(str(project.folder)))
    expected = list(project.schematic.files) + [project.board_path] + [path for path in project.other_files() if ".." in path.parts]
    out: List[Path] = []
    for path in expected:
        real = os.path.normcase(os.path.realpath(str(path)))
        try:
            if os.path.commonpath([real, base]) == base:
                continue
        except ValueError:
            continue
        out.append(path)
    return out


def _missing_library_notes(before: Project, rev: str) -> List[str]:
    """Report parts in the exported revision whose Sim.Library file does not exist."""
    missing: Dict[str, List[str]] = {}
    for ref, comp in sorted(before.design.components.items()):
        raw = comp.fields.get("Sim.Library", "").strip()
        if not raw:
            continue
        expanded = raw.replace("${KIPRJMOD}", str(before.folder))
        if re.search(r"\$|://", expanded):
            continue
        if not (before.folder / expanded).is_file():
            missing.setdefault(raw, []).append(ref)
    notes: List[str] = []
    for name, refs in list(missing.items())[:8]:
        notes.append("Revision %s: the library file %s of %s was not found." % (rev, name, ", ".join(refs)))
    return notes


def _revision_notes(project: Project, exported: Any) -> List[str]:
    notes = list(exported.notes)
    expected = list(project.schematic.files) + [project.board_path] + list(project.other_files())
    missing = missing_files(project.folder, exported.files, expected)
    if missing:
        shown = ", ".join(missing[:8])
        more = "" if len(missing) <= 8 else " and %d more" % (len(missing) - 8)
        notes.append("Revision %s does not have: %s%s." % (exported.rev, shown, more))
    return notes


class HeatCompare:
    """The last temperature comparison of a session."""

    def __init__(self, session: Session):
        self.session = session
        self._last: Optional[Tuple[Dict[str, Any], Any]] = None

    def _mark(self) -> Any:
        p = self.session.project
        return (
            self.session.circuit,
            copy.deepcopy(p.bench["heat"]),
            copy.deepcopy(p.bench["analysis"]),
            kicad.fingerprint([p.board_path]) if p.board_path.exists() else "",
        )

    def start(self, rev: Optional[str] = None, other: Optional[Path] = None, own_bench: bool = False) -> Job:
        """Compare the current project against a git revision or another KiCad project."""
        with self.session.project.lock:
            mark = self._mark()
            target = self.session.project

        def work(job: Job) -> Dict[str, Any]:
            def tell(text: str, share: float) -> None:
                job.text = text
                job.progress(share, 1.0)

            if rev is not None:
                with export_revision(target.root, rev, outside=_outside_files(target)) as exported:
                    before = Project(exported.root, info=target.info, use_bench=own_bench)
                    notes = _revision_notes(target, exported) + _missing_library_notes(before, exported.rev)
                    label = exported.commit[:7] if len(exported.commit) >= 7 else exported.rev
                    found = compare(self.session.sim, before, target, own_bench=own_bench, progress=tell, cancel=job.cancel, label_a=label, label_b=target.name, notes=notes).answer()
            else:
                assert other is not None
                before = Project(other, info=target.info, use_bench=own_bench)
                found = compare(self.session.sim, before, target, own_bench=own_bench, progress=tell, cancel=job.cancel, label_a=before.name, label_b=target.name).answer()

            with self.session.project.lock:
                if job.cancel.is_set() or mark[0] != self.session.circuit:
                    raise Cancelled("a newer bench is in use")
                self._last = found, mark
            job.text = ""
            return {k: found[k] for k in ("label_a", "label_b", "state_a", "state_b", "hottest_a", "hottest_b", "copper_loss_a", "copper_loss_b", "notes")}

        title = "Compare with %s" % (rev if rev is not None else other.stem)  # type: ignore[union-attr]
        return self.session.start("heat_compare", title, work)

    def answer(self) -> Dict[str, Any]:
        """Return the last comparison. stale: the bench or the board changed after it."""
        with self.session.project.lock:
            if self._last is None:
                return {"ready": False}
            found, mark = self._last
            return dict(found, ready=True, stale=mark != self._mark())


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _compare(s: Session, m: Any, q: Query, b: Any) -> Any:
    body = as_object(b)
    has_rev = body.get("rev") is not None and body.get("rev") != ""
    has_proj = body.get("project") is not None and body.get("project") != ""
    if has_rev == has_proj:
        raise Problem(400, "give either rev or project")
    own_bench = bool(body.get("own_bench", False))
    if has_rev:
        rev = _check_rev_arg(body["rev"])
        return s.part(HeatCompare).start(rev=rev, own_bench=own_bench).view()
    other = _check_project_path(body["project"])
    return s.part(HeatCompare).start(other=other, own_bench=own_bench).view()


def _get_compare(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.part(HeatCompare).answer()


def _revisions(s: Session, m: Any, q: Query, b: Any) -> Any:
    return list_revisions(s.project.folder, limit=30)


ROUTES: List[Route] = [
    ("POST", r"/api/heat/compare", _compare),
    ("GET", r"/api/heat/compare", _get_compare),
    ("GET", r"/api/heat/revisions", _revisions),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def _apply_heat_args(project: Project, args: argparse.Namespace) -> None:
    new = json.loads(json.dumps(project.bench))
    setting, own = new["heat"], new["heat"].setdefault("parts", {})
    for key in ("ambient", "cell"):
        if getattr(args, key) is not None:
            setting[key] = getattr(args, key)
    if args.flat:
        setting["position"] = "flat"
    if args.no_traces:
        setting["traces"] = False
    if args.pad:
        cli_pads = _pads_in(args.pad)
        terminals = _check_pads(project, cli_pads)
        saved = setting.get("pads") or {}
        setting["pads"] = {**{end: pad for end, pad in saved.items() if terminals.get(end) not in cli_pads}, **cli_pads}
    for ref, watts in changes_in(args.power or []).items():
        if ref not in project.design.components:
            raise ValueError("no part has the name %r" % ref)
        own.setdefault(ref, {})["power"] = watts
    new["analysis"] = analysis_in(args) or new["analysis"]
    project.set_bench(new, save=False)


def _signed_deg(value: Optional[float]) -> str:
    if value is None:
        return "-"
    if abs(value) < 0.05:
        return "0.0"
    return "%+.1f" % value


def _deg(value: Optional[float]) -> str:
    return "-" if value is None else "%.1f" % value


def _compare_table(answer: Dict[str, Any]) -> None:
    print("Before: %s (%s)  Now: %s (%s)" % (answer["label_a"], answer["state_a"], answer["label_b"], answer["state_b"]))
    hot_a = _deg(answer.get("hottest_a"))
    hot_b = _deg(answer.get("hottest_b"))
    if answer.get("hottest_a") is not None or answer.get("hottest_b") is not None:
        print("Hottest cell: %s degC before, %s degC now" % (hot_a, hot_b))
    cu_a = answer.get("copper_loss_a")
    cu_b = answer.get("copper_loss_b")
    if cu_a is not None or cu_b is not None:
        fmt_cu = lambda v, st: "-" if v is None else "%s (%s)" % (unit_text(v if v >= 1e-9 else 0.0, "W"), st or "settled")  # noqa: E731
        print("Copper loss: %s before, %s now" % (fmt_cu(cu_a, answer.get("copper_state_a")), fmt_cu(cu_b, answer.get("copper_state_b"))))
    print()
    rows = []
    for r in answer["rows"]:
        only = r.get("only")
        if only == "a":
            state = "only before"
        elif only == "b":
            state = "only now"
        else:
            sa = r.get("state_a") or "-"
            sb = r.get("state_b") or "-"
            state = sb if sa == sb else "%s -> %s" % (sa, sb)
        rows.append([r["ref"], _deg(r.get("high_a")), _deg(r.get("high_b")), _signed_deg(r.get("change")), state])
    table(["Part", "Before degC", "Now degC", "Change", "State"], rows)


def heat_compare(args: argparse.Namespace) -> int:
    project = open_project(args)
    _apply_heat_args(project, args)
    sim = Simulator()
    try:
        if args.rev is not None:
            with export_revision(project.root, args.rev, outside=_outside_files(project)) as exported:
                before = Project(exported.root, info=project.info, use_bench=args.own_bench)
                notes = _revision_notes(project, exported) + _missing_library_notes(before, exported.rev)
                label = exported.commit[:7] if len(exported.commit) >= 7 else exported.rev
                found = compare(sim, before, project, own_bench=args.own_bench, label_a=label, label_b=project.name, notes=notes)
        else:
            other = find_root(Path(args.other))
            before = Project(other, info=project.info, use_bench=args.own_bench)
            found = compare(sim, before, project, own_bench=args.own_bench, label_a=before.name, label_b=project.name)
    except RevisionError as exc:
        raise ValueError(str(exc)) from None
    finally:
        sim.close()
    answer = found.answer()
    if args.png:
        Path(args.png).write_bytes(compare_png(answer))
    if args.json:
        show(answer)
    else:
        _compare_table(answer)
        if args.png and answer.get("low") is not None and answer.get("high") is not None:
            print("\n%s: %s and %s, from %.1f degC (dark) to %.1f degC (light)" % (args.png, answer["label_a"], answer["label_b"], answer["low"], answer["high"]))
        for text in answer["notes"]:
            print("note: %s" % text, file=sys.stderr)
    if answer["state_b"] in ("too hot", "runaway"):
        return FAIL
    return UNVERIFIED if answer["state_b"] == "not settled" or answer["unknown"] or answer["blind"] else PASS


def add_commands(command: Command) -> None:
    p = command("heat-compare", heat_compare, "Compare temperatures of two boards side by side. Exit code: as heat for PROJECT.")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--with", dest="other", metavar="PATH", help="another KiCad project, .kicad_pro, .kicad_pcb or folder")
    target.add_argument("--rev", metavar="REV", help="an older git revision of PROJECT")
    p.add_argument("--own-bench", action="store_true", help="the other board uses its own bench file (default: both use the bench of PROJECT)")
    add_analysis(p)
    p.add_argument("--ambient", metavar="DEGC", help="temperature of the air (default: the bench)")
    p.add_argument("--flat", action="store_true", help="the board lies flat (default: the bench, else upright)")
    p.add_argument("--cell", type=float, metavar="MM", help="size of a cell of the board (default: 0.5, or 1 for a large board)")
    p.add_argument("--power", action="append", metavar="REF=W", help="power of a part, for example U1=0.8")
    p.add_argument("--no-traces", action="store_true", help="do not work out currents and loss in the copper")
    p.add_argument("--pad", action="append", metavar="END=PAD", help="pad where a bench terminal or net enters the copper, for example PSU1+=J1.1")
    p.add_argument("--png", metavar="FILE", help="write a picture of both boards with one shared colour scale")
    p.add_argument("--json", action="store_true")
