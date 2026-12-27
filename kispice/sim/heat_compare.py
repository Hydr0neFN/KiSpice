"""Compare temperatures of two KiCad boards side by side."""

from __future__ import annotations

import copy
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple

from ..thermal.picture import png
from .analysis import Simulator
from .heat import HeatResult, Progress, work_out

if TYPE_CHECKING:
    from ..project import Project


@dataclass
class HeatCompareResult:
    """Comparison of board A (before) and board B (now, the target project)."""

    answer_a: Dict[str, Any]
    answer_b: Dict[str, Any]
    label_a: str
    label_b: str
    rows: List[Dict[str, Any]]
    notes: List[str] = field(default_factory=list)
    low: Optional[float] = None
    high: Optional[float] = None

    def answer(self) -> Dict[str, Any]:
        """Return the comparison as plain data with one shared map scale."""
        map_a = copy.deepcopy(self.answer_a.get("map"))
        map_b = copy.deepcopy(self.answer_b.get("map"))
        if self.low is not None and self.high is not None:
            for m in (map_a, map_b):
                if m is not None:
                    m["low"] = self.low
                    m["high"] = self.high
        copper_a = self.answer_a.get("copper")
        copper_b = self.answer_b.get("copper")
        return {
            "label_a": self.label_a,
            "label_b": self.label_b,
            "state_a": self.answer_a.get("state"),
            "state_b": self.answer_b.get("state"),
            "ambient_a": self.answer_a.get("ambient"),
            "ambient_b": self.answer_b.get("ambient"),
            "hottest_a": _hottest_cell(map_a),
            "hottest_b": _hottest_cell(map_b),
            "copper_loss_a": None if copper_a is None else copper_a.get("loss"),
            "copper_loss_b": None if copper_b is None else copper_b.get("loss"),
            "copper_state_a": None if copper_a is None else copper_a.get("state"),
            "copper_state_b": None if copper_b is None else copper_b.get("state"),
            "unknown": list(self.answer_b.get("unknown") or []),
            "blind": list(self.answer_b.get("blind") or []),
            "doubts": list(dict.fromkeys((self.answer_b.get("doubts") or []) + (self.answer_a.get("doubts") or []))),  # one doubtful side makes the change doubtful
            "notes": list(self.notes),
            "rows": list(self.rows),
            "low": self.low,
            "high": self.high,
            "map_a": map_a,
            "map_b": map_b,
        }


def _hottest_cell(map_data: Optional[Dict[str, Any]]) -> Optional[float]:
    if not map_data:
        return None
    values = [v for layer in map_data.get("layers") or [] for v in layer.get("values") or [] if v is not None]
    return max(values) if values else None


def _shared_scale(map_a: Optional[Dict[str, Any]], map_b: Optional[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float]]:
    lows = [m["low"] for m in (map_a, map_b) if m is not None and m.get("low") is not None]
    highs = [m["high"] for m in (map_a, map_b) if m is not None and m.get("high") is not None]
    if not lows or not highs:
        return None, None
    return min(lows), max(highs)


def _part_high(row: Optional[Dict[str, Any]]) -> Optional[float]:
    if row is None:
        return None
    high = row.get("high")
    top = row.get("top")
    if top is not None and (high is None or top > high):
        return top
    return high


def _diff_note(ref: str, comp_a: Any, comp_b: Any) -> str:
    changes: List[str] = []
    fp_a = getattr(comp_a, "footprint", "") or ""
    fp_b = getattr(comp_b, "footprint", "") or ""
    val_a = getattr(comp_a, "value", "") or ""
    val_b = getattr(comp_b, "value", "") or ""
    if fp_a != fp_b:
        changes.append("footprint %s -> %s" % (fp_a or "(none)", fp_b or "(none)"))
    if val_a != val_b:
        changes.append("value %s -> %s" % (val_a or "(none)", val_b or "(none)"))
    if not changes:
        return ""
    return "%s changed %s." % (ref, " and ".join(changes))


def compare_results(
    result_a: HeatResult,
    result_b: HeatResult,
    comps_a: Optional[Dict[str, Any]] = None,
    comps_b: Optional[Dict[str, Any]] = None,
    label_a: str = "before",
    label_b: str = "now",
    notes: Optional[Sequence[str]] = None,
) -> HeatCompareResult:
    """Build a side-by-side comparison from two heat results."""
    ans_a = result_a.answer()
    ans_b = result_b.answer()
    parts_a = {r["ref"]: r for r in ans_a.get("parts") or []}
    parts_b = {r["ref"]: r for r in ans_b.get("parts") or []}
    all_notes = list(notes or [])
    rows: List[Dict[str, Any]] = []

    refs = sorted(set(parts_a) | set(parts_b))
    for ref in refs:
        pa = parts_a.get(ref)
        pb = parts_b.get(ref)
        only: Optional[str] = "a" if pb is None else ("b" if pa is None else None)
        src_a = pa.get("source") if pa else "none"
        src_b = pb.get("source") if pb else "none"
        if only is None and src_a == "none" and src_b == "none":
            continue
        high_a = _part_high(pa)
        high_b = _part_high(pb)
        change = None if high_a is None or high_b is None else high_b - high_a
        note = ""
        if only is None and comps_a is not None and comps_b is not None and ref in comps_a and ref in comps_b:
            note = _diff_note(ref, comps_a[ref], comps_b[ref])
            if note:
                all_notes.append(note)
        row: Dict[str, Any] = {
            "ref": ref,
            "power_a": None if pa is None else pa.get("power"),
            "power_b": None if pb is None else pb.get("power"),
            "high_a": high_a,
            "high_b": high_b,
            "change": change,
            "state_a": None if pa is None else pa.get("state"),
            "state_b": None if pb is None else pb.get("state"),
            "only": only,
        }
        if note:
            row["note"] = note
        rows.append(row)

    said_a, said_b = list(dict.fromkeys(ans_a["notes"])), list(dict.fromkeys(ans_b["notes"]))  # what each study assumed, and why it did not settle
    all_notes += [n for n in said_a if n in said_b]
    all_notes += ["Before: %s" % n for n in said_a if n not in said_b] + ["Now: %s" % n for n in said_b if n not in said_a]

    rows.sort(key=lambda r: (
        r["change"] is None,
        -(abs(r["change"]) if r["change"] is not None else 0.0),
        r["only"] is None,
        r["ref"],
    ))
    low, high = _shared_scale(ans_a.get("map"), ans_b.get("map"))
    return HeatCompareResult(
        answer_a=ans_a,
        answer_b=ans_b,
        label_a=label_a,
        label_b=label_b,
        rows=rows,
        notes=all_notes,
        low=low,
        high=high,
    )


def compare(
    sim: Simulator,
    project_a: Project,
    project_b: Project,
    own_bench: bool = False,
    progress: Optional[Progress] = None,
    cancel: Optional[threading.Event] = None,
    label_a: str = "",
    label_b: str = "",
    notes: Optional[Sequence[str]] = None,
) -> HeatCompareResult:
    """Run work_out() on project_a (before) and project_b (now), sharing project_b's bench by default."""
    tell = progress or (lambda _text, _share: None)
    if not own_bench and project_a is not project_b:
        project_a.set_bench(copy.deepcopy(project_b.bench), save=False)

    def tell_a(text: str, share: float) -> None:
        tell("Before: %s" % text, 0.5 * share)

    def tell_b(text: str, share: float) -> None:
        tell("Now: %s" % text, 0.5 + 0.5 * share)

    result_a = work_out(sim, project_a, tell_a, cancel, shares=False)
    result_b = work_out(sim, project_b, tell_b, cancel, shares=False)
    la = label_a or project_a.name
    lb = label_b or project_b.name
    if la == lb:
        fa = project_a.folder.name
        fb = project_b.folder.name
        if fa and fb and fa != fb:
            la = "%s/%s" % (fa, la)
            lb = "%s/%s" % (fb, lb)
        else:
            la = "before (%s)" % la
            lb = "now (%s)" % lb
    return compare_results(
        result_a,
        result_b,
        comps_a=project_a.design.components,
        comps_b=project_b.design.components,
        label_a=la,
        label_b=lb,
        notes=notes,
    )


def _pad_face(values: Sequence[Optional[float]], nx: int, ny: int, width: int, height: int) -> List[Optional[float]]:
    if nx == width and ny == height:
        return list(values)
    out: List[Optional[float]] = []
    for y in range(height):
        if y < ny:
            row = list(values[y * nx:(y + 1) * nx])
            row.extend([None] * (width - nx))
            out.extend(row)
        else:
            out.extend([None] * width)
    return out


def compare_png(answer: Dict[str, Any]) -> bytes:
    """Render the top-layer heat maps of both boards side by side with one shared colour scale."""
    map_a = answer.get("map_a")
    map_b = answer.get("map_b")
    maps = [m for m in (map_a, map_b) if m is not None and m.get("layers")]
    if not maps:
        raise ValueError("a picture needs a board file (.kicad_pcb)")
    low = answer.get("low")
    high = answer.get("high")
    if low is None or high is None:
        low, high = _shared_scale(map_a, map_b)
    if low is None or high is None:
        raise ValueError("no temperature values to draw")
    width = max(m["nx"] for m in maps)
    height = max(m["ny"] for m in maps)
    faces = [_pad_face(m["layers"][0]["values"], m["nx"], m["ny"], width, height) for m in maps]
    zoom = max(1, round(300 / max(width, height)))
    return png(faces, width, height, low, high, zoom)
