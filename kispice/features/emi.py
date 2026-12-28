"""Magnetic near-field map of a board: session state, HTTP routes and the command "emi"."""

from __future__ import annotations

import argparse
import copy
import csv
import io
import math
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import kicad
from ..api import Problem, Query, Raw, Route, as_object, one
from ..bench import values as bench_values
from ..expr import number
from ..kicad.board import Board
from ..layout.planes import board_box
from ..parts.model import rise
from ..ngspice.engine import Cancelled
from ..session import RUN_LIMIT, Job, Session
from ..sim.analysis import Simulator, failure
from ..sim.emi import HEIGHT, MARGIN, MOST_LINES, EmiModel, _fmt_freq, capture, model
from ..sim.emi_compare import GRID_TOL, compare, level
from ..terminal import PASS, UNVERIFIED, Command, open_project, show, table, unit_text, write_text_out
from ..thermal.grid import Settings
from ..thermal.picture import png
from .heat import _check_pads, _pads_in

_REF_CONFLICT = "The reference has another height or side. Remove the reference first."
_NO_BOARD = "This project has no board file."
_DISCLAIMER = "The map compares two layouts of one circuit. It is not an EMC test."
_BOX_TOL = 2.0
_BOX_NOTE = "The two boards do not have the same outline or place. Compare the largest values: the change map compares the same place on both boards."
_CIRCUIT_NOTE = "The circuit, or a name in it, changed after the reference was kept. So the change can have another cause than the layout."


# The rise that "startup" adds ends at the DC value of the source, also when an AC value stands between them. Another end is a source of the user.
_VALUE = r"(?:\{[^{}]*\}|[^\s={}]+)"
_STARTUP = re.compile(r"((?:^|[\s=])(%s)(?:\s+ac[\s=]+%s(?:\s+%s)?)?)\s+%s$" % (_VALUE, _VALUE, _VALUE, re.escape(rise("#")).replace(re.escape("#"), r"\2")), re.I)


def _circuit_key(lines: Sequence[str]) -> str:
    """Return a text that changes with the simulated circuit.

    The lines of the deck hold the values, the models and the nets of the schematic and the bench. What is saved and the settings of ngspice are not the circuit.
    The run setting "startup" is no change of the circuit either: it only adds a rise from 0 to each DC source.
    """
    kept: List[str] = []
    for line in lines:
        words = line.split()
        word = words[0].lower() if words else ""
        if word in ("", ".save", ".nodeset"):
            continue
        if word == ".options":
            line = " ".join(w for w in words if w.lower().startswith("temp="))
        kept.append(_STARTUP.sub(r"\1", line))
    return "\n".join(sorted(kept))


def _boxes_differ(a: Optional[Sequence[float]], b: Optional[Sequence[float]]) -> bool:
    if a is None or b is None or len(a) != 4 or len(b) != 4:
        return False
    return any(abs(float(a[i]) - float(b[i])) > _BOX_TOL for i in range(4))


def _append_unique(items: List[str], text: str) -> None:
    if text not in items:
        items.append(text)


def _union_area(
    ref_area: Tuple[float, float, float, float],
    box: Tuple[float, float, float, float],
) -> Tuple[float, float, float, float]:
    return (
        min(ref_area[0], box[0] - MARGIN),
        min(ref_area[1], box[1] - MARGIN),
        max(ref_area[2], box[2] + MARGIN),
        max(ref_area[3], box[3] + MARGIN),
    )


def _area_bigger(
    area: Tuple[float, float, float, float],
    ref_area: Tuple[float, float, float, float],
) -> bool:
    return (
        area[0] < ref_area[0] - GRID_TOL
        or area[1] < ref_area[1] - GRID_TOL
        or area[2] > ref_area[2] + GRID_TOL
        or area[3] > ref_area[3] + GRID_TOL
    )


def _line_move_notes(asked: Optional[Sequence[float]], answer: Mapping[str, Any]) -> List[str]:
    if not asked:
        return []
    f0 = answer.get("frequency")
    lines = answer.get("lines") or []
    if not _is_real(f0) or float(f0) <= 0.0 or not lines:
        return []
    f0_val = float(f0)
    by_h: Dict[int, float] = {}
    for ln in lines:
        if ln.get("harmonic") is not None and _is_real(ln.get("freq")):
            by_h[int(ln["harmonic"])] = float(ln["freq"])
    out: List[str] = []
    for f_req in asked:
        req = float(f_req)
        h = max(1, round(req / f0_val))
        shown = by_h.get(h, h * f0_val)
        if abs(shown - req) > 0.01 * req:
            _append_unique(
                out,
                "%s is not a multiple of %s. The map shows %s."
                % (_fmt_freq(req), _fmt_freq(f0_val), _fmt_freq(shown)),
            )
    return out


def _is_real(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except OverflowError:
        return False


def _heat_settings(bench: Mapping[str, Any]) -> Tuple[Optional[float], Optional[float], Dict[str, str]]:
    """Return (copper_mm, thickness_mm, pads) from bench['heat'] without cell."""
    heat = bench.get("heat") or {}
    known = bench_values(dict(bench))
    copper_raw = heat.get("copper")
    thick_raw = heat.get("thickness")
    copper = None if copper_raw in (None, "") else number(copper_raw, known) / 1000.0
    thickness = None if thick_raw in (None, "") else number(thick_raw, known)
    pads = {str(k): str(v) for k, v in (heat.get("pads") or {}).items()}
    return copper, thickness, pads


def _area_from_answer(answer: Mapping[str, Any]) -> Tuple[float, float, float, float]:
    grid = answer["grid"]
    x0 = float(grid["x0"])
    y0 = float(grid["y0"])
    nx = int(grid["nx"])
    ny = int(grid["ny"])
    dx = float(grid["dx"])
    dy = float(grid["dy"])
    return x0, y0, x0 + (nx - 1) * dx, y0 + (ny - 1) * dy


def _lines_from_answer(answer: Mapping[str, Any]) -> List[float]:
    freqs: List[float] = []
    for ln in answer.get("lines") or []:
        freq = ln.get("freq")
        if freq is not None and float(freq) > 0.0:
            freqs.append(float(freq))
    return freqs


def line_csv(answer: Mapping[str, Any], line: Mapping[str, Any]) -> str:
    """Format one magnetic field map line as CSV."""
    grid = answer["grid"]
    nx = int(grid["nx"])
    ny = int(grid["ny"])
    x0 = float(grid["x0"])
    y0 = float(grid["y0"])
    dx = float(grid["dx"])
    dy = float(grid["dy"])
    h_rows = line["h"]
    hz_rows = line["hz"]
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["x_mm", "y_mm", "h_a_per_m", "hz_a_per_m", "level_dbua_per_m", "freq_hz"])
    for iy in range(ny):
        y_mm = y0 + iy * dy
        rh = h_rows[iy]
        rz = hz_rows[iy]
        for ix in range(nx):
            x_mm = x0 + ix * dx
            hv = rh[ix]
            hzv = rz[ix]
            lvl = level(hv)
            writer.writerow([
                "%.4g" % x_mm,
                "%.4g" % y_mm,
                "" if hv is None else hv,
                "" if hzv is None else hzv,
                "" if lvl is None else "%.2f" % lvl,
                line["freq"],
            ])
    return buf.getvalue()


def _field_png(answer: Mapping[str, Any]) -> Tuple[bytes, List[Dict[str, Any]], float, float]:
    valid = [ln for ln in answer.get("lines") or [] if not ln.get("refused") and ln.get("h") is not None]
    if not valid:
        raise ValueError("No magnetic field map to draw.")
    hi: Optional[float] = None
    for ln in valid:
        for row in ln["h"]:
            for v in row:
                lvl = level(v)
                if lvl is not None and (hi is None or lvl > hi):
                    hi = lvl
    if hi is None:
        raise ValueError("No magnetic field map to draw.")
    low = hi - 40.0
    grid = answer["grid"]
    nx, ny = int(grid["nx"]), int(grid["ny"])
    faces: List[List[Optional[float]]] = []
    for ln in valid:
        face: List[Optional[float]] = []
        for row in ln["h"]:
            for v in row:
                lvl = level(v)
                face.append(low if lvl is None else max(low, lvl))
        faces.append(face)
    zoom = max(1, round(600 / max(nx, ny)))
    return png(faces, nx, ny, low, hi, zoom), valid, low, hi


class Emi:
    """The last magnetic field study, its solved model and optional reference of a session."""

    def __init__(self, session: Session):
        self.session = session
        self._model: Optional[EmiModel] = None
        self._model_key: Any = None
        self._model_circuit: str = ""  # the circuit key of the run in the model
        self._last: Optional[Dict[str, Any]] = None
        self._mark: Any = None
        self._run_id: Optional[int] = None
        self._board_name: str = ""
        self._last_box: Optional[Tuple[float, float, float, float]] = None
        self._last_circuit_key: str = ""
        self._reference: Optional[Dict[str, Any]] = None

    def _has_newer_run(self) -> bool:
        if self._run_id is None:
            return False
        for run in self.session.runs.values():
            if run.id <= self._run_id:
                continue
            if run.analysis.get("type") != "tran":
                continue
            if run.steps and run.steps[0].result is not None and run.steps[0].ok:
                if getattr(run.steps[0].result, "kind", "") == "tran":
                    return True
        return False

    def _stale_mark(self) -> Tuple[Any, ...]:
        p = self.session.project
        heat = p.bench.get("heat") or {}
        pads = tuple(sorted((str(k), str(v)) for k, v in (heat.get("pads") or {}).items()))
        board_fp = kicad.fingerprint([p.board_path]) if p.board_path.exists() else ""
        return self.session.circuit, pads, board_fp, str(heat.get("copper")), str(heat.get("thickness"))

    def start(
        self,
        run_id: int,
        frequency: Optional[float],
        lines: Optional[List[float]],
        plane: str,
        side: str,
        height: float,
        has_side: bool,
        has_height: bool,
    ) -> Job:
        """Start a magnetic field job for a finished transient run."""
        p = self.session.project
        if not p.board_path.exists():
            raise Problem(400, _NO_BOARD)

        run = self.session.runs.get(run_id)
        if run is None:
            raise Problem(404, "The run %s does not exist." % run_id)
        if run.analysis.get("type") != "tran":
            raise Problem(409, "The magnetic field needs a transient run.")
        if not run.steps or run.steps[0].result is None or not run.steps[0].ok:
            raise Problem(409, "This run did not finish.")
        result, changes = run.steps[0].result, run.steps[0].changes
        if getattr(result, "kind", "") != "tran":
            raise Problem(409, "The magnetic field needs a transient run.")
        if run.circuit != self.session.circuit:
            raise Problem(409, "This run is out of date. Run the simulation again.")

        with p.lock:
            ref = self._reference
            area: Optional[Tuple[float, float, float, float]] = None
            ref_area: Optional[Tuple[float, float, float, float]] = None
            ref_height = height
            if ref is not None:
                ref_ans = ref["answer"]
                ref_side = str(ref_ans["side"])
                ref_height = float(ref_ans["height"])
                if has_side and side != ref_side:
                    raise Problem(409, _REF_CONFLICT)
                if has_height and abs(height - ref_height) > GRID_TOL:
                    raise Problem(409, _REF_CONFLICT)
                side = ref_side
                height = ref_height
                ref_area = _area_from_answer(ref_ans)
                area = ref_area
                try:
                    cur_board = p.board()
                except Exception:
                    cur_board = None
                if cur_board is not None:
                    area = _union_area(ref_area, board_box(cur_board))
                if lines is None:
                    ref_lines = _lines_from_answer(ref_ans)
                    if ref_lines:
                        lines = ref_lines

            bench = copy.deepcopy(p.bench)
            mark = self._stale_mark()
            board_fp = mark[2]
            board_name = p.board_path.name

        try:
            copper, thickness, pads = _heat_settings(bench)
        except (ValueError, TypeError) as exc:
            raise Problem(400, str(exc)) from None
        settings = Settings(copper=copper, thickness=thickness)
        freq_key = None if frequency is None else float(frequency)
        lines_key = None if lines is None else tuple(float(f) for f in lines)
        model_key = (
            run_id,
            freq_key,
            lines_key,
            plane,
            side,
            tuple(sorted(pads.items())),
            board_fp,
            copper,
            thickness,
        )

        def work(job: Job) -> Dict[str, Any]:
            def tell(text: str, share: float) -> None:
                job.text = text
                job.progress(share, 1.0)

            board = p.board()
            if board is None:
                raise ValueError(_NO_BOARD)
            cur_box = board_box(board)
            run_area = area
            recompute_ref = False
            if ref is not None and ref_area is not None:
                run_area = _union_area(ref_area, cur_box)
                recompute_ref = _area_bigger(run_area, ref_area) and ref.get("model") is not None

            with p.lock:
                cached = self._model if self._model_key == model_key else None
                circuit_key = self._model_circuit

            if cached is None:
                whole = result
                try:
                    if result.deck.sense is not None:  # a large circuit: the run holds only the currents of its probes
                        tell("Simulating again with the currents of all parts.", 0.02)
                        whole = self.session.sim.run(p, run.analysis, None, changes or None, timeout=RUN_LIMIT, cancel=job.cancel)
                        if not whole.ok:
                            raise failure("ngspice stopped before the end", p, whole.deck, whole.run)
                    tell("Reading currents from the transient.", 0.05)
                    captured = capture(whole, board, frequency=frequency, lines=lines, pads=pads, cancel=job.cancel)
                    circuit_key = _circuit_key(whole.deck.lines)
                finally:
                    if whole is not result:
                        whole.run.delete()
                emi_model = model(captured, board, plane=plane, side=side, settings=settings, cancel=job.cancel, progress=tell)
            else:
                emi_model = cached

            ans = emi_model.answer(height=height, area=run_area, cancel=job.cancel, progress=tell)
            for note in _line_move_notes(lines, ans):
                _append_unique(ans["notes"], note)
            new_ref_ans: Optional[Dict[str, Any]] = None
            if recompute_ref and ref is not None and run_area is not None:
                new_ref_ans = ref["model"].answer(height=ref_height, area=run_area, cancel=job.cancel, progress=tell)
            with p.lock:
                if job.cancel.is_set() or mark[0] != self.session.circuit:
                    raise Cancelled("a newer bench is in use")
                if new_ref_ans is not None and self._reference is ref:
                    ref["answer"] = copy.deepcopy(new_ref_ans)
                self._model = emi_model
                self._model_key = model_key
                self._model_circuit = circuit_key
                self._last = ans
                self._last_box = cur_box
                self._last_circuit_key = circuit_key
                self._mark = mark
                self._run_id = run_id
                self._board_name = board_name
            job.text = ""
            return {
                "frequency": ans["frequency"],
                "side": ans["side"],
                "height": ans["height"],
                "plane": ans["plane"],
                "lines": [
                    {k: ln[k] for k in ("harmonic", "freq", "peak", "at", "refused")}
                    for ln in ans["lines"]
                ],
                "open": ans["open"],
                "notes": ans["notes"],
            }

        return self.session.start("emi", "Magnetic field", work)

    def answer(self) -> Dict[str, Any]:
        """Return the last magnetic field answer, or {'ready': False}."""
        with self.session.project.lock:
            if self._last is None:
                return {"ready": False}
            ref_out: Optional[Dict[str, Any]] = None
            change_out: Optional[Dict[str, Any]] = None
            if self._reference is not None:
                ref_out = {
                    "board": self._reference["board"],
                    "time": self._reference["time"],
                    "frequency": self._reference["frequency"],
                }
                try:
                    change_out = compare(self._reference["answer"], self._last)
                    notes = list(change_out.get("notes") or [])
                    if _boxes_differ(self._reference.get("box"), self._last_box):
                        _append_unique(notes, _BOX_NOTE)
                    ref_ck = self._reference.get("circuit_key")
                    if ref_ck is not None and ref_ck != self._last_circuit_key:
                        _append_unique(notes, _CIRCUIT_NOTE)
                    change_out["notes"] = notes
                except ValueError as exc:
                    change_out = {"refused": str(exc)}
            return dict(
                self._last,
                ready=True,
                stale=self._mark != self._stale_mark(),
                newer_run=self._has_newer_run(),
                run=self._run_id,
                board=self._board_name,
                reference=ref_out,
                change=change_out,
            )

    def set_reference(self, keep: bool) -> Dict[str, Any]:
        """Keep the present answer as reference, or clear it."""
        with self.session.project.lock:
            if keep:
                if self._last is None:
                    raise Problem(404, "No magnetic field result yet.")
                self._reference = {
                    "answer": copy.deepcopy(self._last),
                    "model": self._model,
                    "box": self._last_box,
                    "circuit_key": self._last_circuit_key,
                    "board": self._board_name,
                    "time": datetime.now().astimezone().isoformat(),
                    "frequency": self._last.get("frequency"),
                }
            else:
                self._reference = None
        return self.answer()

    def csv(self, harmonic: int) -> Tuple[str, str]:
        """Return (csv_text, filename) for one harmonic map."""
        with self.session.project.lock:
            if self._last is None:
                raise Problem(404, "No magnetic field result yet.")
            ans = self._last
        found = next((ln for ln in ans.get("lines") or [] if int(ln["harmonic"]) == harmonic), None)
        if found is None:
            raise Problem(404, "No line for harmonic %d." % harmonic)
        if found.get("refused") or found.get("h") is None:
            raise Problem(409, found.get("refused") or "This line has no map.")
        name = "%s-emi-h%d.csv" % (self.session.project.name, harmonic)
        return line_csv(ans, found), name


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _post_emi(s: Session, m: Any, q: Query, b: Any) -> Any:
    body = as_object(b)
    if "run" not in body:
        raise Problem(400, "the request has no run")
    raw_run = body["run"]
    if not isinstance(raw_run, int) or isinstance(raw_run, bool):
        raise Problem(400, "run must be an integer")
    run_id = raw_run

    raw_freq = body.get("frequency")
    if raw_freq is None:
        frequency: Optional[float] = None
    elif _is_real(raw_freq) and float(raw_freq) > 0.0:
        frequency = float(raw_freq)
    else:
        raise Problem(400, "frequency must be a positive number or null")

    raw_lines = body.get("lines")
    if raw_lines is None:
        lines: Optional[List[float]] = None
    else:
        if not isinstance(raw_lines, list):
            raise Problem(400, "lines must be a list of positive numbers or null")
        if len(raw_lines) > MOST_LINES:
            raise Problem(400, "At most %d frequencies are allowed." % MOST_LINES)
        if not raw_lines:
            raise Problem(400, "lines must not be empty")
        lines = []
        for item in raw_lines:
            if not _is_real(item) or float(item) <= 0.0:
                raise Problem(400, "lines must contain positive numbers")
            lines.append(float(item))

    if "plane" not in body or body["plane"] is None:
        plane = "auto"
    elif isinstance(body["plane"], str) and body["plane"].strip():
        plane = body["plane"].strip()
    else:
        raise Problem(400, "plane must be 'auto', 'none' or a layer name")

    has_side = "side" in body and body["side"] is not None
    if has_side:
        if body["side"] not in ("front", "back"):
            raise Problem(400, "side must be 'front' or 'back'")
        side = str(body["side"])
    else:
        side = "front"

    has_height = "height" in body and body["height"] is not None
    if has_height:
        if not _is_real(body["height"]) or not (1.0 <= float(body["height"]) <= 50.0):
            raise Problem(400, "height must be a number between 1 and 50 mm")
        height = float(body["height"])
    else:
        height = HEIGHT

    return s.part(Emi).start(run_id, frequency, lines, plane, side, height, has_side, has_height).view()


def _get_emi(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.part(Emi).answer()


def _reference(s: Session, m: Any, q: Query, b: Any) -> Any:
    body = as_object(b)
    if "keep" not in body or not isinstance(body["keep"], bool):
        raise Problem(400, "keep must be true or false")
    return s.part(Emi).set_reference(body["keep"])


def _emi_csv(s: Session, m: Any, q: Query, b: Any) -> Any:
    raw = one(q, "line")
    if raw in (None, ""):
        raise Problem(400, "line must be an integer harmonic")
    try:
        harmonic = int(raw)
    except (ValueError, TypeError):
        raise Problem(400, "line must be an integer harmonic") from None
    text, name = s.part(Emi).csv(harmonic)
    return Raw(text.encode("utf-8"), "text/csv; charset=utf-8", name)


ROUTES: List[Route] = [
    ("GET", r"/api/emi", _get_emi),
    ("POST", r"/api/emi", _post_emi),
    ("POST", r"/api/emi/reference", _reference),
    ("GET", r"/api/emi/csv", _emi_csv),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def _fmt_level(peak: Optional[float]) -> str:
    lvl = level(peak)
    return "-" if lvl is None else "%.2f dBuA/m" % lvl


def _fmt_place(at: Optional[Sequence[float]]) -> str:
    return "-" if at is None else "%.1f, %.1f mm" % (at[0], at[1])


def _print_emi(
    answer: Mapping[str, Any],
    viewer_layer: str,
    change: Optional[Mapping[str, Any]] = None,
) -> None:
    pl = answer.get("plane")
    if pl is not None:
        print(
            "Switching frequency %s, %d periods. Reference plane %s on %s (%.0f %% of the board), %.2f mm below %s.\n"
            % (
                _fmt_freq(answer["frequency"]),
                answer["periods"],
                pl["net"],
                pl["layer"],
                pl["share"] * 100.0,
                pl["gap"],
                viewer_layer,
            )
        )
    else:
        print(
            "Switching frequency %s, %d periods. No reference plane.\n"
            % (_fmt_freq(answer["frequency"]), answer["periods"])
        )

    before_by_h: Dict[int, Mapping[str, Any]] = {}
    if change is not None:
        for entry in change.get("lines") or []:
            before_by_h[int(entry["harmonic"])] = entry

    rows: List[List[str]] = []
    if change is not None:
        for ln in answer.get("lines") or []:
            ftxt = _fmt_freq(ln["freq"])
            if ln.get("refused"):
                rows.append([ftxt, "refused", "-", "-", ln["refused"]])
            else:
                ch = before_by_h.get(int(ln["harmonic"]))
                b_txt = _fmt_level(ch["before"]) if ch is not None else "-"
                d_txt = "%+.2f" % ch["change"] if ch is not None and ch.get("change") is not None else "-"
                rows.append([ftxt, _fmt_level(ln.get("peak")), b_txt, d_txt, _fmt_place(ln.get("at"))])
        table(["Frequency", "Largest field", "Before", "Change dB", "Place"], rows)
    else:
        for ln in answer.get("lines") or []:
            ftxt = _fmt_freq(ln["freq"])
            if ln.get("refused"):
                rows.append([ftxt, "refused", ln["refused"]])
            else:
                rows.append([ftxt, _fmt_level(ln.get("peak")), _fmt_place(ln.get("at"))])
        table(["Frequency", "Largest field", "Place"], rows)

    if change is not None:
        left = change.get("left") or []
        if left:
            print("\nNot compared:")
            for entry in left:
                ftxt = _fmt_freq(entry["freq"]) if entry.get("freq") is not None else "h%s" % entry.get("harmonic")
                print("  %s: %s" % (ftxt, entry.get("reason", "")))

    loops = answer.get("loops") or []
    if loops:
        print("\nHot loops:\n")
        lrows = [
            [
                " - ".join(lp["parts"]),
                "%.3g" % lp["step"],
                unit_text(lp["rise"], "s"),
                "-" if lp.get("area") is None else "%.1f" % lp["area"],
                lp["refused"] if lp.get("refused") else _fmt_level(lp.get("peak")),
            ]
            for lp in loops
        ]
        table(["Parts", "Step A", "Rise", "Area mm2", "Largest field"], lrows)

    gaps = answer.get("gaps") or []
    if gaps:
        print("\nGap crossings (%d):\n" % len(gaps))
        grows = [
            [
                g["net"],
                g["layer"],
                "%.2f" % g["length"],
                "%.1f, %.1f mm" % (g["x"], g["y"]),
                "-" if g["current"] is None else unit_text(g["current"], "A"),
            ]
            for g in gaps[:10]
        ]
        table(["Net", "Layer", "Length mm", "Place", "Current"], grows)

    chosen_pads = answer.get("pads") or []
    if chosen_pads:
        print("\nPads used for bench terminals (change with --pad END=PAD):")
        for entry in chosen_pads:
            print("  %s (%s): %s" % (entry["end"], entry["net"], entry["pad"]))

    open_terms = answer.get("open") or []
    if open_terms:
        print("\nChoose a pad for these bench terminals with --pad END=PAD:")
        for entry in open_terms:
            print("  %s (%s): %s" % (entry["end"], entry["net"], ", ".join(entry["choices"]) or "no pads"))


def emi_cmd(args: argparse.Namespace) -> int:
    if not args.tran:
        raise ValueError("emi needs --tran STOP")
    project = open_project(args)
    board = project.board()
    if board is None:
        raise ValueError(_NO_BOARD)

    def opt_number(flag: str, raw: str) -> float:
        try:
            return number(raw)
        except ValueError as exc:
            raise ValueError("%s: %s" % (flag, exc)) from None

    frequency = opt_number("--frequency", args.frequency) if args.frequency is not None else None
    if frequency is not None and frequency <= 0.0:
        raise ValueError("frequency must be positive")
    lines = [opt_number("--line", f) for f in args.line] if args.line else None
    if lines is not None and any(f <= 0.0 for f in lines):
        raise ValueError("line frequency must be positive")
    height = opt_number("--height", args.height) if args.height is not None else HEIGHT
    if not (1.0 <= height <= 50.0):
        raise ValueError("height must be between 1 and 50 mm")
    analysis: Dict[str, Any] = {"type": "tran", "stop": args.tran}
    if args.step is not None:
        max_step = opt_number("--step", args.step)
        if max_step <= 0.0:
            raise ValueError("step must be positive")
        analysis["max_step"] = max_step
    side = str(args.side)
    plane = str(args.plane)

    for out_path in (args.png, args.csv):
        if out_path:
            parent = Path(out_path).parent
            if not parent.is_dir():
                raise ValueError("%s does not exist" % parent)

    copper, thickness, saved_pads = _heat_settings(project.bench)
    if args.pad:
        cli_pads = _pads_in(args.pad)
        terminals = _check_pads(project, cli_pads)
        pads = {**{end: pad for end, pad in saved_pads.items() if terminals.get(end) not in cli_pads}, **cli_pads}
    else:
        pads = dict(saved_pads)
    settings = Settings(copper=copper, thickness=thickness)

    other_board: Optional[Board] = None
    if args.other:
        if not Path(args.other).is_file():
            raise ValueError("%s does not exist" % args.other)
        other_board = Board(Path(args.other))

    def tell(text: str, share: float) -> None:
        if sys.stderr.isatty():
            print("%s (%d%%)" % (text, round(share * 100.0)), file=sys.stderr, flush=True)

    sim = Simulator()
    try:
        result = sim.run(project, analysis, None)
        try:
            if not result.ok:
                raise failure("ngspice stopped before the end", project, result.deck, result.run)
            captured = capture(result, board, frequency=frequency, lines=lines, pads=pads)
            other_captured = (
                capture(result, other_board, frequency=frequency, lines=lines, pads=pads)
                if other_board is not None
                else None
            )
        finally:
            result.run.delete()
    finally:
        sim.close()

    area: Optional[Tuple[float, float, float, float]] = None
    bn: Optional[Tuple[float, float, float, float]] = None
    bo: Optional[Tuple[float, float, float, float]] = None
    if other_board is not None:
        bn = board_box(board)
        bo = board_box(other_board)
        area = (
            min(bn[0], bo[0]) - MARGIN,
            min(bn[1], bo[1]) - MARGIN,
            max(bn[2], bo[2]) + MARGIN,
            max(bn[3], bo[3]) + MARGIN,
        )

    now_model = model(captured, board, plane=plane, side=side, settings=settings, progress=tell)
    ans = now_model.answer(height=height, area=area, progress=tell)
    for note in _line_move_notes(lines, ans):
        _append_unique(ans["notes"], note)

    change: Optional[Dict[str, Any]] = None
    notes = list(ans.get("notes") or [])
    if other_board is not None and other_captured is not None:
        other_model = model(other_captured, other_board, plane=plane, side=side, settings=settings, progress=tell)
        other_ans = other_model.answer(height=height, area=area, progress=tell)
        change = compare(other_ans, ans)
        cnotes = list(change.get("notes") or [])
        if _boxes_differ(bo, bn):
            _append_unique(cnotes, _BOX_NOTE)
        change["notes"] = cnotes
        for note in cnotes:
            _append_unique(notes, note)

    all_lines = list(ans.get("lines") or [])
    valid_export = [ln for ln in all_lines if not ln.get("refused") and ln.get("h") is not None]
    refused_export = [ln for ln in all_lines if ln.get("refused")]
    if (args.png or args.csv) and not valid_export and refused_export:
        for ln in refused_export:
            print("note: %s refused: %s" % (_fmt_freq(ln["freq"]), ln["refused"]), file=sys.stderr)
        for text in notes:
            print("note: %s" % text, file=sys.stderr)
        if args.json:
            show(dict(ans, change=change) if change is not None else dict(ans))
        return UNVERIFIED

    png_info: Optional[Tuple[List[Dict[str, Any]], float, float]] = None
    if args.png:
        data, valid, low, hi = _field_png(ans)
        Path(args.png).write_bytes(data)
        png_info = (valid, low, hi)

    csv_line: Optional[Dict[str, Any]] = None
    if args.csv:
        if not valid_export:
            raise ValueError("No magnetic field map to write.")
        csv_line = valid_export[-1]
        write_text_out(args.csv, line_csv(ans, csv_line))

    if board.stack:
        viewer_layer = board.stack[0] if side == "front" else board.stack[-1]
    else:
        viewer_layer = "F.Cu" if side == "front" else "B.Cu"

    if args.json:
        out = dict(ans)
        if change is not None:
            out["change"] = change
        show(out)
    elif args.csv == "-":
        if csv_line is not None:
            print("note: the CSV is the map of %s" % _fmt_freq(csv_line["freq"]), file=sys.stderr)
        for ln in ans.get("lines") or []:
            if ln.get("refused"):
                print("note: %s refused: %s" % (_fmt_freq(ln["freq"]), ln["refused"]), file=sys.stderr)
        for entry in (change or {}).get("left") or []:
            ftxt = _fmt_freq(entry["freq"]) if entry.get("freq") is not None else "h%s" % entry.get("harmonic")
            print("note: %s not compared: %s" % (ftxt, entry.get("reason", "")), file=sys.stderr)
        for entry in ans.get("open") or []:
            print("note: choose a pad for %s (%s) with --pad END=PAD: %s" % (entry["end"], entry["net"], ", ".join(entry["choices"]) or "no pads"), file=sys.stderr)
        for text in notes:
            print("note: %s" % text, file=sys.stderr)
    else:
        _print_emi(ans, viewer_layer, change=change)
        if png_info is not None:
            valid, low, hi = png_info
            names = ", ".join(_fmt_freq(ln["freq"]) for ln in valid)
            print("\n%s: %s, from %.1f dBuA/m (dark) to %.1f dBuA/m (light)" % (args.png, names, low, hi))
        if csv_line is not None:
            print("%s%s: %s" % ("" if png_info is not None else "\n", args.csv, _fmt_freq(csv_line["freq"])))
        print("\n" + _DISCLAIMER)
        for text in notes:
            print("note: %s" % text, file=sys.stderr)

    has_refused = any(bool(ln.get("refused")) for ln in ans.get("lines") or [])
    return UNVERIFIED if (has_refused or ans.get("open") or (change or {}).get("left")) else PASS


def add_commands(command: Command) -> None:
    p = command("emi", emi_cmd, "Compute the magnetic near-field map of the board from a transient simulation. Exit code: 0 done, 2 error, 3 not complete.")
    p.add_argument("--tran", default="", metavar="STOP", help="transient analysis up to STOP, for example 20u")
    p.add_argument("--step", default=None, metavar="STEP", help="largest time step, for example 2n")
    p.add_argument("--frequency", default=None, metavar="F", help="switching frequency in Hz, for example 500k")
    p.add_argument("--line", action="append", default=None, metavar="F", help="spectrum frequency in Hz (repeatable)")
    p.add_argument("--height", default=None, metavar="MM", help="height above the board copper in mm (default: 5)")
    p.add_argument("--side", default="front", choices=("front", "back"), help="side to view (default: front)")
    p.add_argument("--plane", default="auto", metavar="LAYER", help="reference plane: auto, none or a layer name")
    p.add_argument("--pad", action="append", default=None, metavar="END=PAD", help="pad where a bench terminal or net enters the copper")
    p.add_argument("--with", dest="other", default="", metavar="FILE.kicad_pcb", help="compare with another board file of the same circuit")
    p.add_argument("--png", default="", metavar="FILE", help="write the field maps side by side as a PNG file")
    p.add_argument("--csv", default="", metavar="FILE", help="write the last non-refused map as CSV, or - for the terminal")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
