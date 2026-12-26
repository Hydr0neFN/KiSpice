"""Who heats whom: break the temperature rise of the hottest parts into shares.

With the cooling h of every cell frozen at the end state, the board thermal network is symmetric and linear.
One adjoint solve with a unit source at the pads of part i gives the share of every other part and of the copper loss.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .. import thermal
from ..ngspice.engine import Cancelled
from ..thermal.grid import Grid

MAX_PARTS = 12  # the hottest parts with a temperature on the board
MAX_SHARES = 5  # largest shares kept per part before grouping the rest
SHARE_BUDGET = 0.25  # fraction of the study time allowed for shares
MIN_BUDGET = 2.0  # seconds, so quick boards finish all 12 parts consistently without clock jitter
TOL = 1e-4  # linear solve tolerance for shares (well below 0.01 K)
EPS = 1e-12  # K, ignore floating-point noise below this


def _split(
    ref: str,
    rise: List[List[float]],
    active: Sequence[str],
    src_items: Mapping[str, Tuple[float, List[Tuple[Tuple[int, int], float]]]],
    fixed: Sequence[Tuple[str, Sequence[Tuple[int, int, float]]]],
    way: str,
    own_r: float,
    own_p: float,
    in_others: bool,
    box: float = 0.0,
) -> List[Dict[str, Any]]:
    """Return sorted share rows for one part from its adjoint field."""
    rows: List[Dict[str, Any]] = []
    board_own = 0.0
    for other in active:
        watts, items = src_items[other]
        share = watts * sum(w * rise[layer][k] for (layer, k), w in items)
        if other == ref:
            board_own = share
        elif abs(share) > EPS:
            rows.append({"ref": other, "kelvin": share})
    for what, cells in fixed:
        share = sum(watts * rise[layer][k] for layer, k, watts in cells)
        if abs(share) > EPS:
            rows.append({"ref": "", "what": what, "kelvin": share})
    if in_others and sum(r["kelvin"] for r in rows) < 0:
        rows = []  # the study does not let a cold plate cool a part below its RthJA
    if way == "air":
        own_air = own_r * own_p
        # _at() uses max(air + others, ambient + board): with self.others set, others excludes board_own.
        self_share = max(own_air, board_own) if in_others else own_air + board_own
    else:
        self_share = board_own + own_r * own_p
    if abs(self_share) > EPS:
        rows.append({"ref": "", "what": "self", "kelvin": self_share})
    if abs(box) > EPS:  # beside a cold plate, the air of the box can be colder than the ambient
        rows.append({"ref": "", "what": "box", "kelvin": box})
    rows.sort(key=lambda r: (-abs(r["kelvin"]), r["ref"], r.get("what", "")))
    if len(rows) > MAX_SHARES:
        rest = sum(r["kelvin"] for r in rows[MAX_SHARES:])
        rows = rows[:MAX_SHARES]
        if abs(rest) > EPS:
            rows.append({"ref": "", "what": "rest", "kelvin": rest})
    return rows


def fill(
    parts: Mapping[str, Any],
    paths: Mapping[str, Tuple[str, Any, str]],
    on_board: Sequence[str],
    others: Mapping[str, float],
    power: Mapping[str, float],
    grid: Grid,
    solver: thermal.Solver,
    extra: Optional[Mapping[Tuple[Any, float, float], float]] = None,
    way: str = "pads",
    notes: Optional[List[str]] = None,
    cancel: Optional[threading.Event] = None,
    budget: Optional[float] = None,
    plate: Sequence[Tuple[int, int, float]] = (),
    box: float = 0.0,
) -> int:
    """Populate PartHeat.shares for the hottest parts on the board. Return how many parts were solved.

    power: the W that each part gives into the board or its RthJA, without what its heatsink takes.
    plate: the heat of a cold plate as (layer, cell, W). box: the K of the air in a sealed box above the ambient.
    """
    candidates = [r for r, p in parts.items() if p.board is not None and p.source != "none"]
    candidates.sort(key=lambda r: (-(parts[r].high if parts[r].high is not None else parts[r].board), -parts[r].board, r))
    targets = candidates[:MAX_PARTS]

    active = [r for r in on_board if power.get(r)]  # a heatsink can take more than the power of its part: then it cools the others
    cu_nonzero: List[Tuple[int, int, float]] = []
    if extra:
        cu_q = grid.heat({}, way, extra=extra)
        cu_nonzero = [(li, k, w) for li, row in enumerate(cu_q) for k, w in enumerate(row) if w]
    if not targets or (not active and not cu_nonzero and not plate and not box):
        return 0

    src_items = {r: (float(power[r]), list(grid.source(r, way).items())) for r in active}
    t0 = time.monotonic()
    done = 0
    for ref in targets:
        if cancel is not None and cancel.is_set():
            raise Cancelled("cancelled")
        if budget is not None and done > 0 and time.monotonic() - t0 > budget:
            if notes is not None:
                notes.append("Heat shares were worked out for the %d hottest parts only (time limit)." % done)
            break
        # grid.under(ref, field) always weights by pads, so the adjoint unit source uses "pads" for exact reciprocity.
        field = thermal.respond(solver, [grid.heat({ref: 1.0}, "pads")], tol=TOL)[0]
        p_way, k, _ = paths[ref]
        own_r = k.high if k else 0.0
        own_p = float(power.get(ref) or 0.0)
        parts[ref].shares = _split(ref, field.rise, active, src_items, (("copper", cu_nonzero), ("plate", plate)), p_way, own_r, own_p, ref in others, box)
        done += 1
    return done
