"""Build a thermal grid and Problem from a KiCad Board."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from kispice.kicad.board import Board
from kispice.thermal.raster import Raster, links_mean
from kispice.thermal.solve import Cancelled, Field, Problem, ProgressFunc

C_CU = 3.45e6  # J/(m3 K)
C_FR = 1.9e6   # J/(m3 K)

Point = Tuple[float, float]


class GridError(Exception):
    """Raised when a part cannot be placed on the thermal grid."""


@dataclass
class Settings:
    """Parameters that control the thermal grid and material properties."""

    cell: float = 0.5
    copper: Optional[float] = None
    thickness: Optional[float] = None
    k_copper: float = 385.0
    k_plane: float = 0.8
    k_through: float = 0.3
    plating: float = 0.025
    sub: float = 0.125


def _rect(x0: float, y0: float, x1: float, y1: float) -> List[Point]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _pts(flat: Sequence[float]) -> List[Point]:
    return list(zip(flat[::2], flat[1::2]))


def _pad_place(pad: Mapping[str, Any]) -> Callable[[float, float], Point]:
    """Return a transform from pad-local coordinates (mm) to board coordinates."""
    cos = math.cos(math.radians(pad["rot"]))
    sin = math.sin(math.radians(pad["rot"]))
    ox, oy = pad.get("off", (0.0, 0.0))[:2]
    px, py = pad["x"], pad["y"]
    return lambda u, v: (px + (u + ox) * cos + (v + oy) * sin, py - (u + ox) * sin + (v + oy) * cos)


def _board_bbox(board: Board) -> Tuple[float, float, float, float, bool]:
    """Return (x0, y0, x1, y1, has_outline) in mm."""
    if board.edges:
        x0, y0, x1, y1 = board.bbox
        return float(x0), float(y0), float(x1), float(y1), True
    if board.pads:
        xs: List[float] = []
        ys: List[float] = []
        for p in board.pads:
            cos = abs(math.cos(math.radians(p["rot"])))
            sin = abs(math.sin(math.radians(p["rot"])))
            hw = (p["w"] * cos + p["h"] * sin) / 2.0
            hh = (p["w"] * sin + p["h"] * cos) / 2.0
            xs.extend((p["x"] - hw, p["x"] + hw))
            ys.extend((p["y"] - hh, p["y"] + hh))
        return min(xs) - 1.0, min(ys) - 1.0, max(xs) + 1.0, max(ys) + 1.0, False
    x0, y0, x1, y1 = board.bbox
    return float(x0), float(y0), float(x1), float(y1), False


def _box_cover(
    box: Tuple[float, float, float, float],
    x0: float,
    y0: float,
    nx: int,
    ny: int,
    cell: float,
    inside: Sequence[float],
) -> Dict[int, float]:
    """Return fractional overlap of a box with inside cells."""
    bx0, by0, bx1, by1 = box
    u0, u1 = (bx0 - x0) / cell, (bx1 - x0) / cell
    v0, v1 = (by0 - y0) / cell, (by1 - y0) / cell
    cover: Dict[int, float] = {}
    for j in range(max(0, int(v0)), min(ny, math.ceil(v1))):
        dy = min(v1, j + 1) - max(v0, j)
        for i in range(max(0, int(u0)), min(nx, math.ceil(u1))):
            k = j * nx + i
            if inside[k] > 0.0:
                dx = min(u1, i + 1) - max(u0, i)
                c = dx * dy
                if c > 0.0:
                    cover[k] = cover.get(k, 0.0) + c
    return cover


def stackup(board: Board, settings: Optional[Settings] = None) -> Tuple[List[float], List[float], float, List[str]]:
    """Return copper thicknesses, dielectric gaps, total board thickness in metres, and notes."""
    s = settings if settings is not None else Settings()
    nl = len(board.stack)
    st = board.stackup
    copper: List[float] = list(st.get("copper", []))
    gaps: List[float] = list(st.get("gaps", []))
    fits = len(copper) == nl and len(gaps) == max(0, nl - 1)
    if not fits:
        copper, gaps = [0.035] * nl, [1.0] * max(0, nl - 1)
    total = s.thickness
    if total is None:
        total = sum(copper) + sum(gaps) if fits else 1.6
    if s.copper is not None:
        copper = [s.copper] * nl
    # A typed value changes the total: the gaps keep their ratio and fill the rest.
    rest, had = max(1e-3 * nl, total - sum(copper)), sum(gaps)
    gaps = [max(1e-3, g * rest / had) if had > 0.0 else rest / (nl - 1) for g in gaps]
    notes: List[str] = []
    assumed = []
    if not (fits and st.get("read")):
        if s.copper is None:
            assumed.append("%.3g um copper" % (copper[0] * 1000.0))
        if s.thickness is None:
            assumed.append("%.2f mm board thickness" % total)
    if assumed:
        notes.append("No stackup in the file; assumed %s." % " and ".join(assumed))
    return [c * 1e-3 for c in copper], [g * 1e-3 for g in gaps], total * 1e-3, notes


class _Copper:
    """The copper of the board by layer, as shapes in mm."""

    def __init__(self, layers: int) -> None:
        self.areas: List[List[List[List[Point]]]] = [[] for _ in range(layers)]
        self.tracks: List[List[Tuple[float, float, float, float, float]]] = [[] for _ in range(layers)]
        self.vias: List[Tuple[float, float, float, int, int]] = []  # x, y, drill, first and last layer


class Grid:
    """Thermal conductance grid built once from a KiCad Board."""

    def __init__(
        self,
        board: Board,
        settings: Optional[Settings] = None,
        progress: Optional[ProgressFunc] = None,
        cancel: Optional[threading.Event] = None,
    ) -> None:
        self.settings = settings if settings is not None else Settings()
        self.cell = float(self.settings.cell)
        self.layers: List[str] = list(board.stack)
        nl = len(self.layers)
        at = {name: i for i, name in enumerate(self.layers)}
        self.notes: List[str] = []

        self._check_cancel(cancel)
        t_cu, gaps, total_m = self._stackup(board, nl)

        x0, y0, x1, y1, has_outline = _board_bbox(board)
        self.x0 = x0
        self.y0 = y0
        self.nx = max(1, math.ceil((x1 - x0) / self.cell - 1e-6))
        self.ny = max(1, math.ceil((y1 - y0) / self.cell - 1e-6))
        self._area_cell = (self.cell * 1e-3) ** 2
        self._note_board(board, has_outline)
        mask = self._outline(board, (x0, y0, x1, y1), has_outline)

        copper = _Copper(nl)
        self._add_copper(board, copper, at)
        self._add_parts(board, nl)
        self._add_pads(board, copper, nl)

        self.gx: List[List[float]] = []
        self.gy: List[List[float]] = []
        self.share: List[List[float]] = []
        self.cap: List[List[float]] = []
        for layer in range(nl):
            self._check_cancel(cancel)
            if nl == 1:
                own = max(1e-6, total_m - t_cu[0])
            else:
                own = (gaps[layer - 1] / 2.0 if layer else 0.0) + (gaps[layer] / 2.0 if layer < nl - 1 else 0.0)
            self._layer_links(layer, copper, mask, t_cu[layer], own)
            if progress is not None:
                progress((layer + 1) / (nl + 1))
        self._through_links(copper, gaps)
        if progress is not None:
            progress(1.0)

    def _raster(self) -> Raster:
        """Return an empty raster of the grid with an even number of samples per cell."""
        n = max(2, round(self.cell / self.settings.sub))
        n += n & 1
        return Raster(self.x0, self.y0, self.nx, self.ny, self.cell, n)

    def _note_board(self, board: Board, has_outline: bool) -> None:
        """Note what is missing in the board file."""
        if not has_outline:
            if board.pads:
                self.notes.append("No board outline found; using the pad bounds plus 1 mm.")
            else:
                self.notes.append("No board outline found; using the board bounds.")
        if board.unfilled:
            word = "zone is" if board.unfilled == 1 else "zones are"
            self.notes.append("%d copper %s unfilled; press B in the PCB editor to fill." % (board.unfilled, word))
        if board.zones_cut:
            self.notes.append("Filled zones were cut at the point limit.")

    def _outline(self, board: Board, box: Tuple[float, float, float, float], has_outline: bool) -> Raster:
        """Set the board share and area of each cell, and return the raster of the board."""
        mask = self._raster()
        nx, ny = self.nx, self.ny
        if has_outline:
            mask.edges(board.edges, close=False)
        else:
            mask.edges([_rect(*box)], close=True)
        raw = mask.share()
        # A cell less than half full has its material beyond the cell centre: drop it and give its area to a neighbour.
        inside = [m if m >= 0.5 else 0.0 for m in raw]
        for k, m in enumerate(raw):
            if 0.0 < m < 0.5:
                i, j = k % nx, k // nx
                for a, b in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                    if 0 <= i + a < nx and 0 <= j + b < ny and raw[(j + b) * nx + i + a] >= 0.5:
                        inside[(j + b) * nx + i + a] += m
                        break
        self.inside: List[float] = inside
        self.area: List[float] = [self._area_cell * m for m in inside]
        return mask

    def _add_copper(self, board: Board, copper: "_Copper", at: Mapping[str, int]) -> None:
        """Collect zones, tracks, arcs, drawn copper and vias."""
        nl = len(at)
        for lay, _net, f in board.zones:
            if lay in at and len(f) >= 6:
                copper.areas[at[lay]].append([_pts(f)])
        for lay, _net, w, ax, ay, bx, by in board.tracks:
            if lay in at and w > 0.0:
                copper.tracks[at[lay]].append((ax, ay, bx, by, w))
        for lay, _net, w, f in board.arcs:
            if lay in at and w > 0.0:
                p = _pts(f)
                copper.tracks[at[lay]].extend((*u, *v, w) for u, v in zip(p, p[1:]))
        for lay, w, filled, f in board.copper:
            if lay not in at:
                continue
            p = _pts(f)
            if filled and len(p) >= 3:
                copper.areas[at[lay]].append([p])
            elif w > 0.0 and len(p) >= 2:
                copper.tracks[at[lay]].extend((*u, *v, w) for u, v in zip(p, p[1:]))
        for (_net, x, y, size, drill), (a, z) in zip(board.vias, board.via_layers):
            a = max(0, min(nl - 1, a))
            z = max(a, min(nl - 1, z))
            if size > 0.0:
                for layer in range(a, z + 1):
                    copper.tracks[layer].append((x, y, x, y, size))
            if drill > 0.0 and z > a:
                copper.vias.append((x, y, drill, a, z))

    def _add_parts(self, board: Board, nl: int) -> None:
        """Set the place of each footprint, with no pads yet."""
        self._parts: Dict[str, Dict[str, Any]] = {}
        for fp in board.footprints:
            self._parts[fp["ref"]] = {
                "side": 0 if fp["side"] == "F" else nl - 1,
                "box": tuple(fp["box"]),
                "body": tuple(fp["body"]) if fp["body"] is not None else None,
                "pads": [],
            }

    def _add_pads(self, board: Board, copper: "_Copper", nl: int) -> None:
        """Collect the copper and the holes of the pads, and give each part its pads."""
        for p, layer_idx in zip(board.pads, board.pad_layers):
            valid = [idx for idx in layer_idx if 0 <= idx < nl]
            if not valid:
                continue
            put = _pad_place(p)
            ox, oy = p.get("off", (0.0, 0.0))[:2]
            w, h = p["w"], p["h"]
            for layer in valid:
                if p["shape"] in ("circle", "oval"):
                    r = min(w, h) / 2.0
                    if r > 0.0:
                        a_pt = put(-(w / 2.0 - r), -(h / 2.0 - r))
                        z_pt = put(w / 2.0 - r, h / 2.0 - r)
                        copper.tracks[layer].append((*a_pt, *z_pt, 2.0 * r))
                else:
                    if w > 0.0 and h > 0.0:
                        copper.areas[layer].append([[put(u, v) for u, v in _rect(-w / 2.0, -h / 2.0, w / 2.0, h / 2.0)]])
                for width, fill, f in p.get("prims", []):
                    pp = [put(u - ox, v - oy) for u, v in _pts(f)]
                    if fill and len(pp) >= 3:
                        copper.areas[layer].append([pp])
                    elif width > 0.0 and len(pp) >= 2:
                        copper.tracks[layer].extend((*u, *v, width) for u, v in zip(pp, pp[1:]))
            if len(valid) > 1 and p.get("drill"):
                drill = sum(p["drill"]) / len(p["drill"])
                if drill > 0.0:
                    copper.vias.append((p["x"], p["y"], drill, valid[0], valid[-1]))
            part = self._parts.get(p["ref"])
            if part is not None:
                cos = math.cos(math.radians(p["rot"]))
                sin = math.sin(math.radians(p["rot"]))
                cx, cy = put(0.0, 0.0)
                part["pads"].append((cx, cy, w * abs(cos) + h * abs(sin), w * abs(sin) + h * abs(cos), valid))

    def _layer_links(self, layer: int, copper: "_Copper", mask: Raster, t_cu: float, own: float) -> None:
        """Add the links in the plane, the copper share and the heat capacity of one layer.

        own is the thickness in metres of the dielectric that belongs to this layer.
        """
        inside, nx, ny = self.inside, self.nx, self.ny
        ras = self._raster()
        for polys in copper.areas[layer]:
            ras.edges(polys)
        for t in copper.tracks[layer]:
            ras.capsule(*t)
        ras.clip(mask)
        scu = self.settings.k_copper * t_cu
        sfr = self.settings.k_plane * own
        sh = ras.share()
        a, b = links_mean(ras, mask, scu, sfr)
        a = [v if inside[k] and k % nx < nx - 1 and inside[k + 1] else 0.0 for k, v in enumerate(a)]
        b = [v if inside[k] and k + nx < nx * ny and inside[k + nx] else 0.0 for k, v in enumerate(b)]
        self.gx.append(a)
        self.gy.append(b)
        self.share.append(sh)
        self.cap.append([self._area_cell * (C_CU * t_cu * c + C_FR * own * m) for c, m in zip(sh, inside)])

    def _through_links(self, copper: "_Copper", gaps: Sequence[float]) -> None:
        """Set the links between the layers: the dielectric, and the plating of the vias."""
        inside, nx, ny = self.inside, self.nx, self.ny
        self.gz: List[List[float]] = [[self.settings.k_through * self._area_cell * m / d for m in inside] for d in gaps]
        plating_m = self.settings.plating * 1e-3
        for x, y, drill, a, z in copper.vias:
            i, j = int((x - self.x0) / self.cell), int((y - self.y0) / self.cell)
            if 0 <= i < nx and 0 <= j < ny and inside[j * nx + i]:
                ring = self.settings.k_copper * math.pi * drill * 1e-3 * plating_m
                for layer in range(a, z):
                    self.gz[layer][j * nx + i] += ring / gaps[layer]

    def _stackup(self, board: Board, nl: int) -> Tuple[List[float], List[float], float]:
        """Return copper thicknesses, dielectric gaps and total board thickness in metres."""
        t_cu, gaps, total_m, notes = stackup(board, self.settings)
        self.notes.extend(notes)
        return t_cu, gaps, total_m

    @staticmethod
    def _check_cancel(cancel: Optional[threading.Event]) -> None:
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    @staticmethod
    def cells(board: Board, cell: float) -> int:
        """Return the number of unknowns for a board and cell size before building."""
        x0, y0, x1, y1, _has_outline = _board_bbox(board)
        nx = max(1, math.ceil((x1 - x0) / cell - 1e-6))
        ny = max(1, math.ceil((y1 - y0) / cell - 1e-6))
        return nx * ny * len(board.stack)

    @staticmethod
    def auto_cell(board: Board) -> float:
        """Return 0.5 mm when the grid has at most 60000 cells, else 1.0 mm."""
        return 0.5 if Grid.cells(board, 0.5) <= 60000 else 1.0

    def source(self, ref: str, way: str = "pads") -> Dict[Tuple[int, int], float]:
        """Return (layer, cell) weights summing to 1 for a part."""
        if way not in ("body", "pads"):
            raise ValueError("Unknown source way %r" % (way,))
        part = self._parts.get(ref)
        if part is None:
            raise GridError("Part %s is not in the board" % ref)
        pads = part["pads"]
        side = part["side"]
        weights: Dict[Tuple[int, int], float] = {}

        if way == "body" and part["body"] is not None:
            box = part["body"]
            if pads:
                cx = [p[0] for p in pads]
                cy = [p[1] for p in pads]
                box = (min(box[0], *cx), min(box[1], *cy), max(box[2], *cx), max(box[3], *cy))
            cover = _box_cover(box, self.x0, self.y0, self.nx, self.ny, self.cell, self.inside)
            for k, c in cover.items():
                weights[(side, k)] = c
        elif pads:
            for cx, cy, bw, bh, layer_idx in pads:
                pbox = (cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0)
                cover = _box_cover(pbox, self.x0, self.y0, self.nx, self.ny, self.cell, self.inside)
                share = 1.0 / len(layer_idx)
                for layer in layer_idx:
                    for k, c in cover.items():
                        key = (layer, k)
                        weights[key] = weights.get(key, 0.0) + c * share
        else:
            cover = _box_cover(part["box"], self.x0, self.y0, self.nx, self.ny, self.cell, self.inside)
            for k, c in cover.items():
                weights[(side, k)] = c

        total = sum(weights.values())
        if total <= 0.0:
            raise GridError("Part %s is not over the board" % ref)
        return {key: val / total for key, val in weights.items()}

    def _layer_index(self, layer: Any) -> int:
        if isinstance(layer, int) and not isinstance(layer, bool):
            if 0 <= layer < len(self.layers):
                return layer
            raise GridError("Layer index %d is not in the board" % layer)
        try:
            return self.layers.index(layer)
        except ValueError as exc:
            raise GridError("Layer %r is not in the board" % (layer,)) from exc

    def _nearest_inside(self, x_mm: float, y_mm: float) -> int:
        """Return the index of the board cell nearest to (x_mm, y_mm)."""
        nx, ny, x0, y0, cell = self.nx, self.ny, self.x0, self.y0, self.cell
        inside = self.inside
        i = int(math.floor((x_mm - x0) / cell))
        j = int(math.floor((y_mm - y0) / cell))
        if 0 <= i < nx and 0 <= j < ny and inside[j * nx + i] > 0.0:
            return j * nx + i
        ci = min(nx - 1, max(0, i))
        cj = min(ny - 1, max(0, j))
        best_k = -1
        best_d2 = math.inf
        limit = max(ci, nx - 1 - ci, cj, ny - 1 - cj)
        for r in range(limit + 1):
            if best_k >= 0 and (max(0.0, r - 0.5) * cell) ** 2 > best_d2:
                break
            a0, a1 = max(0, ci - r), min(nx - 1, ci + r)
            b0, b1 = max(0, cj - r), min(ny - 1, cj + r)
            for b in range(b0, b1 + 1):
                if b == b0 or b == b1 or r == 0:
                    xs: Sequence[int] = range(a0, a1 + 1)
                else:
                    xs = (a0, a1) if a0 != a1 else (a0,)
                cy = y0 + (b + 0.5) * cell
                dy2 = (cy - y_mm) ** 2
                row = b * nx
                for a in xs:
                    k = row + a
                    if inside[k] > 0.0:
                        cx = x0 + (a + 0.5) * cell
                        d2 = (cx - x_mm) ** 2 + dy2
                        if d2 < best_d2:
                            best_d2 = d2
                            best_k = k
        if best_k < 0:
            raise GridError("Board has no inside cells")
        return best_k

    def at(self, layer: Any, x_mm: float, y_mm: float, field: Field) -> float:
        """Return the temperature rise of the board cell nearest to (x_mm, y_mm) on layer."""
        return field.rise[self._layer_index(layer)][self._nearest_inside(float(x_mm), float(y_mm))]

    def heat(
        self,
        powers: Mapping[str, float],
        way: str = "pads",
        extra: Optional[Mapping[Tuple[Any, float, float], float]] = None,
    ) -> List[List[float]]:
        """Return power arrays q[layer][cell] in W for part powers and optional extra loss map."""
        q = [[0.0] * (self.nx * self.ny) for _ in range(len(self.layers))]
        for ref, watts in powers.items():
            if not watts:
                if ref not in self._parts:
                    raise GridError("Part %s is not in the board" % ref)
                continue
            weights = self.source(ref, way)
            if way == "body" and self._parts[ref]["body"] is None:
                note = "Part %s has no body outline; heat spread over its pads." % ref
                if note not in self.notes:
                    self.notes.append(note)
            for (layer, k), weight in weights.items():
                q[layer][k] += watts * weight
        if extra:
            for (layer, x_mm, y_mm), watts in extra.items():
                if not watts:
                    continue
                li = self._layer_index(layer)
                k = self._nearest_inside(float(x_mm), float(y_mm))
                q[li][k] += float(watts)
        return q

    def problem(
        self,
        powers: Mapping[str, float],
        way: str = "pads",
        extra: Optional[Mapping[Tuple[Any, float, float], float]] = None,
    ) -> Problem:
        """Return a Problem for the given part powers and optional extra loss map."""
        return Problem(self.nx, self.ny, self.cell, self.gx, self.gy, self.gz, self.heat(powers, way, extra), self.area, self.cap)

    def under(self, ref: str, field: Field) -> float:
        """Return the mean temperature rise at the pads of a part."""
        weights = self.source(ref, "pads")
        return sum(w * field.rise[layer][k] for (layer, k), w in weights.items())

    def peak(self, ref: str, field: Field, way: str = "pads") -> float:
        """Return the highest temperature rise in the cells of a part source."""
        weights = self.source(ref, way)
        return max(field.rise[layer][k] for layer, k in weights)
