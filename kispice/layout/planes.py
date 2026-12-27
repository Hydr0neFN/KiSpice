"""Reference plane coverage and board outline area helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Optional, Sequence, Tuple

from kispice.kicad.board import Board
from kispice.thermal.grid import Settings, _board_bbox, stackup
from kispice.thermal.raster import Raster

_CELL = 0.5         # mm, default raster cell for the board outline
_SUB = 0.125        # mm, target sub-cell size
_MAX_SUB_N = 4      # cap sub-cells per side so large boards stay fast
_MAX_CELLS = 400000


@dataclass(frozen=True)
class Plane:
    """Best filled copper net on one board layer."""

    layer: str
    net: str
    share: float      # filled area of this net on the layer / area of the board
    thickness: float  # m of copper


def _poly_area(flat: Sequence[float]) -> float:
    """Return the absolute polygon area in mm2 using the shoelace formula."""
    n = len(flat) // 2
    if n < 3:
        return 0.0
    xs = flat[::2]
    ys = flat[1::2]
    total = 0.0
    x0, y0 = xs[-1], ys[-1]
    for x1, y1 in zip(xs, ys):
        total += x0 * y1 - x1 * y0
        x0, y0 = x1, y1
    return 0.5 * abs(total)


def board_box(board: Board) -> Tuple[float, float, float, float]:
    """Return (x0, y0, x1, y1) in mm for the board outline as _board_bbox gives it."""
    x0, y0, x1, y1, _has_outline = _board_bbox(board)
    return x0, y0, x1, y1


def board_area(board: Board) -> float:
    """Return the area in mm2 inside the outline, or the box area without a closed outline."""
    x0, y0, x1, y1, has_outline = _board_bbox(board)
    w = max(0.0, x1 - x0)
    h = max(0.0, y1 - y0)
    box_area = w * h
    if not has_outline or box_area <= 0.0:
        return box_area
    cell = _CELL
    nx = max(1, math.ceil(w / cell - 1e-6))
    ny = max(1, math.ceil(h / cell - 1e-6))
    if nx * ny > _MAX_CELLS:
        cell = math.sqrt(box_area / _MAX_CELLS)
        while True:
            nx = max(1, math.ceil(w / cell - 1e-6))
            ny = max(1, math.ceil(h / cell - 1e-6))
            if nx * ny <= _MAX_CELLS:
                break
            cell *= 1.05
    n = min(_MAX_SUB_N, max(2, round(cell / _SUB)))
    n += n & 1
    mask = Raster(x0, y0, nx, ny, cell, n)
    mask.edges(board.edges, close=False)
    area = sum(mask.share()) * cell * cell
    return area if area > 0.0 else box_area


def layer_plane(
    board: Board,
    layer: str,
    settings: Optional[Settings] = None,
) -> Optional[Plane]:
    """Return the net with the largest filled copper share on layer, or None."""
    if layer not in board.stack:
        return None
    area = board_area(board)
    if area <= 0.0:
        return None
    totals: Dict[str, float] = {}
    for lay, net_id, flat in board.zones:
        if lay != layer or net_id < 0 or net_id >= len(board.nets):
            continue
        net_name = board.nets[net_id]
        if not net_name:
            continue
        poly_a = _poly_area(flat)
        if poly_a > 0.0:
            totals[net_name] = totals.get(net_name, 0.0) + poly_a
    if not totals:
        return None
    best_net = max(totals, key=lambda name: (totals[name], name))
    best_area = totals[best_net]
    t_cu, _gaps, _total_m, _notes = stackup(board, settings)
    idx = board.stack.index(layer)
    thickness = t_cu[idx] if idx < len(t_cu) else 0.035e-3
    return Plane(
        layer=layer,
        net=best_net,
        share=best_area / area,
        thickness=thickness,
    )


def nearest_plane(
    board: Board,
    side: str = "front",
    least: float = 0.6,
    settings: Optional[Settings] = None,
) -> Optional[Plane]:
    """Return the nearest copper layer behind the viewer side with best share >= least."""
    if side not in ("front", "back"):
        raise ValueError("side must be 'front' or 'back'.")
    if len(board.stack) < 2:
        return None
    order = board.stack[1:] if side == "front" else list(reversed(board.stack[:-1]))
    for layer in order:
        plane = layer_plane(board, layer, settings=settings)
        if plane is not None and plane.share >= least:
            return plane
    return None
