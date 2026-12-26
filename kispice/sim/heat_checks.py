"""Temperature checks of the bench: compare the heat study of each analysis with the limits."""

from __future__ import annotations

import json
import math
from threading import Event
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Set, Tuple

from .. import bench as benchmod
from ..expr import ExprError, number
from ..ngspice.deck import DeckError
from ..ngspice.engine import Cancelled, EngineError
from ..project import Project
from ..thermal.grid import GridError
from .checks import assumptions, empty_row, influences_of, reasons, run_checks
from .heat import SMALL, WORST, HeatResult, PartHeat, Progress, work_out

if TYPE_CHECKING:
    from .analysis import Result, Simulator

ESTIMATE_NOTE = 'Estimated temperature only; see docs/HEAT.md (accuracy, "How good it is").'
MOST_NAMED = 8


def _part_temp(part: PartHeat) -> Optional[float]:
    """Return the hottest temperature of a part in degC, or None when it is unknown."""
    if part.high is None:
        return None
    if part.top is not None and part.top > part.high:
        return part.top
    return part.high


def _eval_bounds(check: Mapping[str, Any], known: Dict[str, float]) -> Tuple[Optional[float], float]:
    """Return (max_degC_or_None, margin_K) evaluated with the variables of the bench."""
    user_max = None if check.get("max") in (None, "") else number(check["max"], known)
    margin = 0.0 if check.get("margin") in (None, "") else number(check["margin"], known)
    if not math.isfinite(margin) or margin < 0:
        raise ExprError("margin must be 0 or more")
    if user_max is not None and not math.isfinite(user_max):
        raise ExprError("max must be a finite number")
    return user_max, margin


def _limit_of(part: PartHeat, user_max: Optional[float], margin: float) -> Tuple[Optional[float], bool]:
    """Return (limit_after_margin, limit_is_typical) for one part."""
    if user_max is not None and (part.limit is None or user_max <= part.limit):
        return user_max - margin, False
    if part.limit is None:
        return None, part.limit_typical
    return part.limit - margin, part.limit_typical


def _can_be_hotter(part: PartHeat, limit: Optional[float], air: float) -> bool:
    """Is the junction not known, and can it be above this limit? The study asks the same for the limit of the part."""
    if limit is None or (part.power or 0.0) < SMALL or part.high is not None and part.how != "board":
        return False
    return (air if part.high is None else part.high) + WORST * (part.power or 0.0) > limit


def _dedupe(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
    seen: Set[Tuple[str, str]] = set()
    out: List[Dict[str, str]] = []
    for item in items:
        key = (item["ref"], item["why"])
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def judge_heat(project: Project, result: HeatResult, check: Dict[str, Any]) -> Dict[str, Any]:
    """Compare one temperature check with a finished HeatResult."""
    row = empty_row(project, check)
    target = str(check["heat"])
    with project.lock:
        try:
            known = benchmod.values(project.bench)
            user_max, margin = _eval_bounds(check, known)
        except ExprError as exc:
            row["text"] = str(exc)
            return row

    if target == "*":
        scope = [p for p in result.parts.values() if p.source != "none"]
    else:
        if target not in result.parts:
            row["text"] = "unknown part %s" % target
            return row
        scope = [result.parts[target]]

    measured: List[Tuple[float, float, float, PartHeat, bool]] = []
    over: List[Tuple[float, float, float, PartHeat]] = []
    for part in scope:
        temp = _part_temp(part)
        eff, lim_typical = _limit_of(part, user_max, margin)
        if temp is None or eff is None:
            continue
        headroom = eff - temp
        measured.append((headroom, temp, eff, part, lim_typical))
        if temp > eff:
            over.append((headroom, temp, eff, part))

    measured.sort(key=lambda item: (item[0], -item[1], item[3].ref))
    over.sort(key=lambda item: (item[0], -item[1], item[3].ref))
    runaway = result.state == "runaway"
    away = sorted(p.ref for p in scope if p.state == "runaway")

    if measured:
        row["value"] = measured[0][1]
        row["max"] = measured[0][2]
    elif runaway and len(scope) == 1:
        eff, _ = _limit_of(scope[0], user_max, margin)
        row["max"] = eff

    if over or runaway:
        row["status"] = "fail"
        notes: List[str] = []
        if runaway:
            notes.append("thermal runaway (%s)" % ", ".join(away) if away else "thermal runaway")
        if over:
            shown = ["%s %.1f degC (limit %.1f degC)" % (p.ref, temp, eff) for _, temp, eff, p in over[:MOST_NAMED]]
            if len(over) > MOST_NAMED:
                shown.append("and %d more" % (len(over) - MOST_NAMED))
            notes.append(", ".join(shown))
        row["text"] = "; ".join(notes)
        return row

    if not measured:
        row["text"] = "no part in scope has a temperature" if target == "*" else "%s has no temperature" % target
        return row

    guesses: List[Dict[str, str]] = []
    unknown_set = set(result.unknown)
    blind_set = set(result.blind)
    dep_refs: Set[str] = set()
    air = result.ambient if result.inside is None else result.inside
    for part in scope:
        eff, lim_typical = _limit_of(part, user_max, margin)
        if part.source == "unknown" or part.ref in unknown_set:
            guesses.append({"ref": part.ref, "why": "unknown power"})
        if part.blind or part.ref in blind_set or _can_be_hotter(part, eff, air):
            guesses.append({"ref": part.ref, "why": "no thermal resistance"})
        if part.typical:
            guesses.append({"ref": part.ref, "why": "typical thermal resistance"})
        if lim_typical:
            guesses.append({"ref": part.ref, "why": "typical limit"})
        if part.high is not None:
            guesses += [{"ref": part.ref, "why": why} for why in result.assumed.get("", []) + result.assumed.get(part.ref, [])]
        if part.source == "simulation" and part.ref in project.design.components:
            try:
                dep_refs |= influences_of(project, "P(%s)" % part.ref)
            except ExprError:
                pass
    if dep_refs:
        with project.lock:
            guesses += assumptions(project, dep_refs)
    guesses = _dedupe(guesses)

    doubts: List[str] = list(result.doubts)
    if result.state == "not settled":
        doubts.append("the heat study did not settle")
    if guesses:
        doubts.append(reasons(guesses))
    if doubts:
        row["status"] = "unverified"
        row["assumes"] = guesses
        row["text"] = "; ".join(doubts)
        return row

    row["status"] = "pass"
    row["text"] = ESTIMATE_NOTE
    return row


def _norm_analysis(project: Project, check: Mapping[str, Any]) -> Dict[str, Any]:
    with project.lock:
        raw = dict(check.get("analysis") or project.bench["analysis"])
    return benchmod.normalize({"analysis": raw})["analysis"]


def run_all_checks(sim: "Simulator", project: Project, changes: Optional[Dict[str, Any]] = None, first: Optional["Result"] = None,
                   cancel: Optional[Event] = None, progress: Optional[Progress] = None) -> List[Dict[str, Any]]:
    """Run expression checks and temperature checks and return one row per check in bench order."""
    with project.lock:
        checks = list(project.bench["checks"])
    rows = run_checks(sim, project, changes, first, cancel=cancel)
    groups: Dict[str, Tuple[Dict[str, Any], List[int]]] = {}
    for i, check in enumerate(checks):
        if not check.get("heat"):
            continue
        try:
            analysis = _norm_analysis(project, check)
        except benchmod.BenchError as exc:
            rows[i] = dict(empty_row(project, check), text=str(exc))
            continue
        key = json.dumps(analysis, sort_keys=True)
        if key not in groups:
            groups[key] = (analysis, [])
        groups[key][1].append(i)

    total = len(groups)
    for idx, (analysis, members) in enumerate(groups.values()):
        if cancel is not None and cancel.is_set():
            raise Cancelled("the run was stopped")
        kind = analysis.get("type", "")
        if kind not in ("op", "tran"):
            text = "temperature checks need an operating point or a transient analysis, not %s" % kind
            for i in members:
                rows[i] = dict(empty_row(project, checks[i]), text=text)
            continue
        step_progress: Optional[Progress] = None
        if progress is not None:
            def step_progress(text: str, share: float, _idx: int = idx, _total: int = total) -> None:
                progress(text, (_idx + share) / _total)
        try:
            heat_result = work_out(sim, project, progress=step_progress, cancel=cancel, analysis=analysis)
            for i in members:
                rows[i] = judge_heat(project, heat_result, checks[i])
        except Cancelled:
            raise
        except (EngineError, DeckError, benchmod.BenchError, ExprError, ValueError, GridError) as exc:
            for i in members:
                rows[i] = dict(empty_row(project, checks[i]), text=str(exc))
    return rows
