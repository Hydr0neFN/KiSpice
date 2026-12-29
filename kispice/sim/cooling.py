"""Cooling besides still air: a heatsink on a part, moving air, a cold plate on one face and a sealed box. Each of them is an estimate.

The study of heat.py calls in here. Without the keys of cooling it does exactly what it did before.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from .. import thermal
from ..ngspice.engine import Cancelled, EngineError
from ..thermal.data import Range, typical

RCS = 0.5  # K/W from the case to the heatsink: a thin layer of paste
PLATE_H = 1000.0  # W/m2K of the gap to a cold plate: a pad of 1 mm with 1 W/mK
BOX_U = 5.5  # W/m2K through the wall of a painted sheet steel box with still air on both sides
AIR_K, AIR_NU, AIR_PR = 0.0278, 1.79e-5, 0.70  # air at 50 degC: W/mK, m2/s and the Prandtl number
SOLDERED = re.compile(r"(?i)\dEP(?![a-z])|TO-252|TO-263|TO-268|DPAK|D2PAK|SOT-89|SOT-223|PowerPAK|PowerSO|tabdown")  # the case is soldered to the board
SHARE_TURNS, SHARE_SETTLED = 20, 0.001  # the most turns for the heat of the heatsinks, and the relative change at which it stays
BOX_TURNS, BOX_SETTLED = 12, 0.5  # the most runs for the air of a box, and the K at which it stays
BOX_PROBE, BOX_NEAR = 20.0, 0.05  # K: the first step beside a cold plate, and how near its air must be to the point that settles
BOX_FAILS = 3  # the most runs of the circuit that may fail in too hot air


def forced_h(speed: float, length: float) -> float:
    """Return h in W/m2K of air at speed m/s along a flat plate of this length in m. Laminar up to Re 5e5, else turbulent after a laminar start."""
    if length <= 0:
        raise ValueError("plate length must be positive")
    if speed < 0:
        raise ValueError("air speed must be non-negative")
    re_length = speed * length / AIR_NU
    nu = 0.664 * re_length ** 0.5 if re_length <= 5e5 else 0.037 * re_length ** 0.8 - 871
    return nu * AIR_PR ** (1 / 3) * AIR_K / length


def _eliminate(a: Sequence[Sequence[float]], b: Sequence[float]) -> List[float]:
    """Solve a small dense system by elimination with row pivots."""
    rows = [list(row) + [v] for row, v in zip(a, b)]
    n = len(rows)
    for i in range(n):
        p = max(range(i, n), key=lambda k: abs(rows[k][i]))
        rows[i], rows[p] = rows[p], rows[i]
        for k in range(i + 1, n):
            f = rows[k][i] / rows[i][i]
            rows[k] = [x - f * y for x, y in zip(rows[k], rows[i])]
    out = [0.0] * n
    for i in reversed(range(n)):
        out[i] = (rows[i][n] - sum(rows[i][j] * out[j] for j in range(i + 1, n))) / rows[i][i]
    return out


class Cooling:
    """The cooling of one study. study is the HeatStudy."""

    def __init__(self, study: Any):
        self.study = study
        setting = study.setting
        self.air, self.plate, self.box = (self._value(setting, k) for k in ("air", "plate", "box"))
        self.plate_h, self.box_u = self._value(setting, "plate_h"), self._value(setting, "box_u")
        self.side = setting.get("plate_side") or "bottom"
        self.sinks: Dict[str, Range] = {}  # K/W from the junction through the heatsink to the air
        self.beside: Set[str] = set()  # the parts whose heat has a second way, into the board or through RthJA
        self.jc: Set[str] = set()  # the parts whose typed RthJC leads to the heatsink
        self.sunk: Dict[str, float] = {}  # W that each of these heatsinks takes
        self.own_rise: Dict[str, float] = {}  # K at the part for 1 W that it gives into the board
        self.unsettled = False  # the last solve did not find what the heatsinks take
        self.beyond = False  # the air of the box gets hotter than the study can follow

    def _value(self, entry: Mapping[str, Any], key: str) -> Optional[float]:
        return None if entry.get(key) in (None, "") else self.study._number(entry[key], 0.0)

    def _say(self, text: str) -> None:
        if text not in self.study.notes:
            self.study.notes.append(text)

    # ---- the faces of the board ----------------------------------------------------------------------------------------------

    def forced(self, board: Any) -> float:
        """Return h of the moving air in W/m2K, or 0 for still air."""
        if self.air is None:
            return 0.0
        if self.study.setting.get("h") not in (None, ""):
            self._say("The typed h wins over the air speed.")
        elif board is None:
            self._say("The air speed has no effect without a board.")
        else:
            length = max(board.bbox[2] - board.bbox[0], board.bbox[3] - board.bbox[1]) / 1000
            if length <= 0:
                self._say("The air speed has no effect without a board.")
                return 0.0
            h = forced_h(self.air, length)
            self._say("Air at %g m/s: h = %.1f W/m2K along a flat plate of %.0f mm (estimate). A board with parts differs by a factor, tall parts shade others."
                      " RthJA and heatsink K/W stay as for still air." % (self.air, h, 1000 * length))
            return h
        return 0.0

    def faces(self, top: thermal.HFunc, bottom: thermal.HFunc, board: Any) -> Tuple[thermal.HFunc, thermal.HFunc]:
        """Put the cold plate on its face."""
        if self.plate is None:
            return top, bottom
        if board is None:
            self._say("The cold plate has no effect without a board.")
            return top, bottom
        gap = self.plate_h or PLATE_H
        self._say("Cold plate at %g degC on the %s face with %g W/m2K%s. Estimate: the whole face touches it here, but solder joints and parts on that side stop the contact."
                  % (self.plate, self.side, gap, "" if self.plate_h else " (assumed)"))
        h = thermal.h_const(gap)
        return (h, bottom) if self.side == "top" else (top, h)

    def plate_heat(self, area: Sequence[float]) -> List[Tuple[int, int, float]]:
        """A face loses h * rise. The plate face loses h * (rise - plate + ambient), so its cells get h * area * (plate - ambient) in W: (layer, cell, W)."""
        if self.plate is None:
            return []
        flux = (self.plate_h or PLATE_H) * (self.plate - self.study.ambient)
        return [(0 if self.side == "top" else -1, c, flux * a) for c, a in enumerate(area)]

    def source(self, problem: Any) -> Any:
        for layer, c, watts in self.plate_heat(problem.area):
            problem.q[layer][c] += watts
        return problem

    def assumed(self, board: bool) -> Dict[str, List[str]]:
        """Return the numbers that nobody typed: for each part, and under "" those that count for all parts."""
        out: Dict[str, List[str]] = {}
        if self.plate is not None and board and not self.plate_h:
            out.setdefault("", []).append("assumed gap to the cold plate")
        if self.box is not None and not self.box_u:
            out.setdefault("", []).append("assumed wall of the box")
        for ref, case in self.sinks.items():
            if self._value(self.study.own[ref], "rcs") is None:
                out.setdefault(ref, []).append("assumed case to heatsink")
            if case.source != "typed":
                out.setdefault(ref, []).append("typical RthJC to the heatsink")
        return out

    # ---- heatsinks -----------------------------------------------------------------------------------------------------------

    def _case(self, ref: str, basis: str) -> Tuple[Optional[Range], str]:
        """Return the resistance from the junction to the face under the heatsink, or what to enter."""
        own = self.study.own[ref]
        jct = self._value(own, "jct")
        if jct is not None:
            return Range(jct, jct, "typed"), ""
        footprint = self.study.design.components[ref].footprint
        known = typical(footprint)
        # The typical RthJC of a package with an exposed pad or a soldered tab is to that pad. It says nothing about the top.
        if SOLDERED.search(footprint) or known is not None and known.jc is not None and not self.study._in_air(ref) or basis == "RthJC typed":
            return None, "Its RthJC is to the side on the board. Enter RthJC to the top (K/W)."
        jc = self._value(own, "jc")
        if jc is not None:
            self.jc.add(ref)
            return Range(jc, jc, "typed"), ""
        if known is not None and known.jc:
            return known.jc, ""
        return None, "Enter RthJC."

    def paths(self, paths: Dict[str, Tuple[str, Optional[Range], str]]) -> None:
        """Add the way through each heatsink: beside the way in paths, or as the only way."""
        self.sinks, self.beside, self.jc = {}, set(), set()
        for ref, entry in self.study.own.items():
            sink = self._value(entry, "sink")
            if sink is None or ref not in paths:
                continue
            way, k, basis = paths[ref]
            case, why = self._case(ref, basis)
            if case is None or way == "board" and k is None:
                self._say("%s: the heatsink has no effect. %s" % (ref, why or "Enter RthJB."))
                continue
            rcs = self._value(entry, "rcs")
            rest = sink + (RCS if rcs is None else rcs)
            total = self.sinks[ref] = Range(case.low + rest, case.high + rest, case.source)
            self._say("%s: heatsink %g K/W, case to heatsink %g K/W%s, RthJC %s K/W%s (estimate)." % (
                ref, sink, rest - sink, " (assumed)" if rcs is None else "",
                "%g" % case.low if case.low == case.high else "%g to %g" % (case.low, case.high), "" if case.source == "typed" else " (typical)"))
            if way:
                self.beside.add(ref)
                paths[ref] = way, k, basis + ", heatsink"
            else:
                paths[ref] = "air", total, "heatsink"
            if ref in self.study.networks:
                self._say("%s: the thermal network does not cover the heatsink. Its heat capacity is missing, and each pulse goes through the package in full." % ref)

    def share(self, grid: Any, power: Mapping[str, float], top: thermal.HFunc, bottom: thermal.HFunc, last: Optional[thermal.Field]) -> Optional[thermal.Field]:
        """Solve the board and find what each heatsink takes: (junction - air) / resistance. The rest of the power heats the board.

        Newton steps with the rise of the parts per watt. A step that does not shrink makes the next ones shorter.
        """
        study = self.study
        names = [r for r in self.sinks if r in self.beside and r in power]
        self.sunk = {r: self.sunk.get(r, power[r] * study.paths[r][1].high / (study.paths[r][1].high + self.sinks[r].high)) for r in names}
        slope: List[List[float]] = []
        step, before, field = 1.0, float("inf"), last
        self.unsettled = False
        for _ in range(SHARE_TURNS):
            study._stop()
            field = study._solve_board(grid, power, top, bottom, field)
            if not names:
                return field
            miss = [study._at(r, study.paths[r], grid, field, power) - study.ambient - self.sinks[r].high * self.sunk[r] for r in names]
            slope = slope or self._slope(names, grid, field, top, bottom)
            change = _eliminate(slope, miss)
            if all(abs(d) <= SHARE_SETTLED * max(abs(self.sunk[r]), 1e-3) for r, d in zip(names, change)):
                return field
            size = max(map(abs, change))
            step, before = step * 0.5 if size >= before else step, size
            for r, d in zip(names, change):
                self.sunk[r] += step * d
        self.unsettled = True
        self._say("The heat of the heatsinks did not settle. Do not use the numbers of %s." % ", ".join(names[:6]))
        return field

    def _slope(self, names: Sequence[str], grid: Any, field: Optional[thermal.Field], top: thermal.HFunc, bottom: thermal.HFunc) -> List[List[float]]:
        """Return how much (junction - air - resistance * sunk) falls for 1 W more into each heatsink."""
        study = self.study
        rise = [[0.0] * len(names) for _ in names]
        if grid is not None and field is not None:
            solver = study._linear(grid, field, top, bottom)
            for j, r in enumerate(names):
                if r in study.on_board:
                    one = thermal.respond(solver, [grid.heat({r: 1.0}, "pads")])[0]
                    for i, other in enumerate(names):
                        if other in study.on_board:
                            rise[i][j] = grid.under(other, one)
        for i, r in enumerate(names):
            self.own_rise[r] = rise[i][i]
            rise[i][i] = self._down(r, study.paths[r][1].high) + self.sinks[r].high
        return rise

    def _down(self, ref: str, k: float) -> float:
        """The rise of the junction per W that goes its other way."""
        return max(k, self.own_rise[ref]) if ref in self.study.by_air else k + self.own_rise[ref] if self.study.paths[ref][0] == "board" else k

    def low(self, ref: str, cold: float) -> float:
        """Return the junction at the low end of a typical range. cold is the junction there with the share of the high end."""
        air, case, down = self.study.ambient, self.sinks[ref].low, self._down(ref, self.study.paths[ref][1].low)
        return air + case * (cold - air + down * self.sunk[ref]) / (case + down)

    def closed(self, names: Sequence[str], matrix: Sequence[Sequence[float]], fixed: Sequence[float]) -> Callable[[List[float]], List[float]]:
        """Return the temperatures for the power of the parts in the loop. A heatsink takes (T - air) / R of it, so T is on both sides."""
        take = [1 / self.sinks[r].high if r in self.sunk else 0.0 for r in names]
        air = self.study.ambient

        def board(watts: List[float]) -> List[float]:
            out = [f + sum(a * p for a, p in zip(row, watts)) for f, row in zip(fixed, matrix)]
            if not any(take):
                return out
            left = [[(i == j) + a * d for j, (a, d) in enumerate(zip(row, take))] for i, row in enumerate(matrix)]
            return _eliminate(left, [t + air * sum(a * d for a, d in zip(row, take)) for t, row in zip(out, matrix)])

        return board

    # ---- the box -------------------------------------------------------------------------------------------------------------

    def enclose(self, once: Callable[[], Any], ceiling: float) -> Any:
        """Run the study with the air of the box as its ambient, until that air agrees with the heat that goes into it.

        The air that settles lies between the colder one of the plate and the outer air, and the ceiling. Each run makes this range smaller.
        """
        study = self.study
        outer, notes = study.ambient, list(study.notes)
        wall = (self.box_u or BOX_U) * self.box
        low, high = outer if self.plate is None else min(outer, self.plate), ceiling
        inside, end, fails, probe = outer, "not settled", 0, BOX_PROBE
        last: Optional[Tuple[float, float]] = None
        best: Optional[Tuple[Any, float, float, List[str]]] = None  # the last run that gave an answer: result, heat, air and notes
        tried: Set[float] = set()
        for _ in range(BOX_TURNS):
            study.ambient, study.notes, self.sunk = inside, list(notes), {}
            tried.add(inside)
            try:
                result = once()
            except Cancelled:
                raise
            except EngineError:
                fails += 1
                if best is None or fails > BOX_FAILS:
                    if best is None:
                        raise
                    break
                high, inside = inside, 0.5 * (low + inside)  # the circuit does not work in air this hot
                continue
            heat = self._into_air(result)
            best = result, heat, inside, study.notes
            miss = outer + heat / wall - inside
            if result.state == "runaway":
                if self.plate is None or inside - low < BOX_SETTLED:
                    end = "runaway"
                    break
                high, inside = inside, 0.5 * (low + inside)  # beside a cold plate, the air can settle below this trial
                continue
            slope = (miss - last[1]) / (inside - last[0]) if last else 0.0
            if abs(miss) < (BOX_SETTLED if last else 0.01) or slope < -0.05 and abs(miss / slope) < BOX_NEAR:
                end = ""
                break
            if miss > 0 and inside >= ceiling:
                end = "too hot"
                break
            if last and miss > 0 and slope >= -0.05:
                probe *= 2  # hotter air does not bring the answer nearer: reach the ceiling before the runs end
            last = inside, miss
            if miss > 0:
                low = inside
            else:
                high = inside
            step = -miss / slope if slope < -0.05 else miss if self.plate is None else max(-probe, min(probe, miss))
            guess = max(low, min(high, inside + step))
            inside = 0.5 * (low + high) if guess in tried else guess
        assert best is not None
        result, heat, study.ambient, study.notes = best
        if end == "not settled" and self.plate is None and outer + heat / wall > ceiling:
            end = "too hot"  # the circuit gave no answer in hotter air
        result.state = end or result.state
        result.ambient, result.inside, result.notes = outer, study.ambient, study.notes
        wall_text = "Sealed box of %g m2 with U = %g W/m2K%s" % (self.box, self.box_u or BOX_U, "" if self.box_u else " (assumed)")
        if end == "too hot":
            self.beyond = True
            self._say("%s: the air in the box goes above %.0f degC. The numbers here are for %.1f degC inside, so the parts get hotter." % (wall_text, ceiling, study.ambient))
            result.doubts.append("the air in the box gets hotter than here")
        else:
            if end == "not settled":
                self._say("The air in the box did not settle.")
            self._say("%s: %.2f W into its air give %.1f degC inside (estimate). All the air in the box has one temperature here." % (wall_text, heat, study.ambient))
        if result.unknown:
            self._say("The box counts only the known power.")
        return result

    def _into_air(self, result: Any) -> float:
        """Return the W that go into the air of the box: all the power, less what goes into a cold plate."""
        heat = sum(p.power for p in result.parts.values() if p.power is not None)
        if result.grid is not None and result.field is not None:
            heat += sum((self.study.solved_loss or {}).values())
            if self.plate is not None:
                rise = result.field.rise[0 if self.side == "top" else -1]
                heat -= (self.plate_h or PLATE_H) * sum(a * (self.study.ambient + r - self.plate) for a, r in zip(result.grid.area, rise))
        return heat
