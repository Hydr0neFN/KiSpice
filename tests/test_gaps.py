"""Tests for kispice.layout.gaps."""

from __future__ import annotations

import math
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

from kispice.kicad.board import Board
from kispice.layout.gaps import GapReport, find_gaps
from kispice.thermal.solve import Cancelled

Point = Tuple[float, float]


def _poly_text(pts: Sequence[Point]) -> str:
    return " ".join("(xy %g %g)" % (x, y) for x, y in pts)


def _rect(x0: float, y0: float, x1: float, y1: float) -> List[Point]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _pcb_text(
    *,
    layers: Sequence[str] = ("F.Cu", "B.Cu"),
    nets: Sequence[Tuple[int, str]] = ((1, "SIG"), (2, "GND")),
    edges: Optional[Tuple[float, float, float, float]] = (0.0, 0.0, 200.0, 200.0),
    stackup_gaps: Optional[Sequence[float]] = None,
    copper: float = 0.035,
    thickness: float = 1.6,
    segments: Sequence[Tuple[str, int, float, float, float, float, float]] = (),
    arcs: Sequence[Tuple[str, int, float, Point, Point, Point]] = (),
    vias: Sequence[Tuple[int, float, float, float, float]] = (),
    pads: Sequence[Tuple[str, str, int, float, float, float, float, str, Sequence[str]]] = (),
    zones: Sequence[Tuple[str, int, str, Sequence[Sequence[Point]]]] = (),
) -> str:
    lines = ['(kicad_pcb (version 20240108) (generator "test")']
    lines.append("  (general (thickness %g))" % thickness)
    lines.append("  (layers")
    for idx, name in enumerate(layers):
        lid = 0 if name == "F.Cu" else 31 if name == "B.Cu" else idx
        lines.append('    (%d "%s" signal)' % (lid, name))
    lines.append("  )")
    if stackup_gaps is not None:
        lines.append("  (setup (stackup")
        for idx, name in enumerate(layers):
            lines.append('    (layer "%s" (type "copper") (thickness %g))' % (name, copper))
            if idx < len(stackup_gaps):
                lines.append('    (layer "dielectric %d" (type "core") (thickness %g))' % (idx + 1, stackup_gaps[idx]))
        lines.append("  ))")
    for nid, name in nets:
        lines.append('  (net %d "%s")' % (nid, name))
    if edges is not None:
        x0, y0, x1, y1 = edges
        lines.append('  (gr_rect (start %g %g) (end %g %g) (stroke (width 0.1)) (fill none) (layer "Edge.Cuts"))' % (x0, y0, x1, y1))
    for layer, nid, width, ax, ay, bx, by in segments:
        lines.append('  (segment (start %g %g) (end %g %g) (width %g) (layer "%s") (net %d))' % (ax, ay, bx, by, width, layer, nid))
    for layer, nid, width, start, mid, end in arcs:
        lines.append(
            '  (arc (start %g %g) (mid %g %g) (end %g %g) (width %g) (layer "%s") (net %d))'
            % (start[0], start[1], mid[0], mid[1], end[0], end[1], width, layer, nid)
        )
    for nid, x, y, size, drill in vias:
        lines.append('  (via (at %g %g) (size %g) (drill %g) (layers "F.Cu" "B.Cu") (net %d))' % (x, y, size, drill, nid))
    net_names = dict(nets)
    for ref, num, nid, x, y, w, h, shape, pad_layers in pads:
        pl = " ".join('"%s"' % p for p in pad_layers)
        lines.append(
            '  (footprint "Test:FP" (layer "F.Cu") (at %g %g) (property "Reference" "%s")'
            ' (pad "%s" smd %s (at 0 0) (size %g %g) (layers %s) (net %d "%s")))'
            % (x, y, ref, num, shape, w, h, pl, nid, net_names.get(nid, ""))
        )
    for layer, nid, net_name, polys in zones:
        lines.append('  (zone (net %d) (net_name "%s") (layer "%s")' % (nid, net_name, layer))
        for poly in polys:
            lines.append('    (filled_polygon (layer "%s") (pts %s))' % (layer, _poly_text(poly)))
        lines.append("  )")
    lines.append(")")
    return "\n".join(lines)


def _load_board(tmp: str, text: str, name: str = "board.kicad_pcb") -> Board:
    path = Path(tmp) / name
    path.write_text(text, encoding="utf-8")
    return Board(path)


def _britt_poly(gap_len: float, width: float = 200.0, height: float = 200.0, gap_w: float = 2.0) -> List[List[Point]]:
    gx0 = width * 0.5 - gap_w * 0.5
    gx1 = width * 0.5 + gap_w * 0.5
    if gap_len >= height:
        return [_rect(0.0, 0.0, gx0, height), _rect(gx1, 0.0, width, height)]
    return [[(0.0, 0.0), (gx0, 0.0), (gx0, gap_len), (gx1, gap_len), (gx1, 0.0), (width, 0.0), (width, height), (0.0, height)]]


def _run_britt(gap_len: float) -> GapReport:
    with tempfile.TemporaryDirectory() as tmp:
        text = _pcb_text(
            edges=(0.0, 0.0, 200.0, 200.0),
            stackup_gaps=[1.64],
            segments=[("F.Cu", 1, 5.0, 10.0, 100.0, 190.0, 100.0)],
            zones=[("B.Cu", 2, "GND", _britt_poly(gap_len))],
        )
        return find_gaps(_load_board(tmp, text))


def _slotted_plane(width: float, height: float, slot_x0: float, slot_x1: float, slot_y0: float, slot_y1: float) -> List[Point]:
    # Keyhole cut from the bottom edge to carve an interior rectangular slot.
    mid = 0.5 * (slot_x0 + slot_x1)
    return [
        (0.0, 0.0),
        (mid, 0.0),
        (mid, slot_y0),
        (slot_x0, slot_y0),
        (slot_x0, slot_y1),
        (slot_x1, slot_y1),
        (slot_x1, slot_y0),
        (mid, slot_y0),
        (mid, 0.0),
        (width, 0.0),
        (width, height),
        (0.0, height),
    ]


class GapTests(unittest.TestCase):
    def test_britt_no_crossing_before_track(self) -> None:
        for gap_len in (50.0, 95.0):
            with self.subTest(gap_len=gap_len):
                report = _run_britt(gap_len)
                self.assertEqual(report.crossings, [])
                self.assertEqual(report.planes, {"SIG on F.Cu": "B.Cu"})

    def test_britt_gap_105(self) -> None:
        # Detour around a notch ending 5 mm past the track is 2 * (105 - 100) = 10 mm.
        report = _run_britt(105.0)
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        self.assertEqual(c.net, "SIG")
        self.assertEqual(c.layer, "F.Cu")
        self.assertEqual(c.plane, "B.Cu")
        self.assertEqual(c.plane_nets, ("GND",))
        self.assertAlmostEqual(c.height, 1.64, places=3)
        expected = 2.0 * (105.0 - 100.0)
        self.assertIsNotNone(c.detour)
        self.assertAlmostEqual(c.detour, expected, delta=1.5)
        self.assertGreater(len(c.path), 2)

    def test_britt_gap_195(self) -> None:
        # Detour around a notch ending 95 mm past the track is 2 * (195 - 100) = 190 mm.
        report = _run_britt(195.0)
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        expected = 2.0 * (195.0 - 100.0)
        self.assertIsNotNone(c.detour)
        self.assertAlmostEqual(c.detour, expected, delta=1.5)
        self.assertGreater(len(c.path), 2)

    def test_britt_split_plane(self) -> None:
        report = _run_britt(200.0)
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        self.assertIsNone(c.detour)
        self.assertEqual(c.plane_nets, ("GND",))
        self.assertEqual(c.path, ())

    def test_narrow_slot_below_cell_size(self) -> None:
        # 0.2 mm slot at x in [29.9, 30.1], y in [20, 40], track crosses at y = 30.
        # Shortest path goes to y = 20 or y = 40: detour = 2 * 10 = 20 mm.
        with tempfile.TemporaryDirectory() as tmp:
            poly = _slotted_plane(60.0, 60.0, 29.9, 30.1, 20.0, 40.0)
            text = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[("B.Cu", 2, "GND", [poly])],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        self.assertIsNotNone(c.detour)
        self.assertAlmostEqual(c.detour, 20.0, delta=1.5)
        self.assertAlmostEqual(c.x, 30.0, delta=0.2)
        self.assertAlmostEqual(c.y, 30.0, delta=0.2)

    def test_single_via_hole_and_row_of_holes(self) -> None:
        # Single 1 mm round hole (diameter 1 mm, r = 0.5 mm): detour is pi*r - 2*r ~ 0.57 mm < 2 mm.
        with tempfile.TemporaryDirectory() as tmp:
            # Start circle at -pi/2 so the keyhole slit from (30, 0) to (30, 29.5) touches the bottom cleanly.
            hole = [(30.0 + 0.5 * math.cos(-math.pi * 0.5 - 2.0 * math.pi * i / 24), 30.0 + 0.5 * math.sin(-math.pi * 0.5 - 2.0 * math.pi * i / 24)) for i in range(25)]
            kh = [(0.0, 0.0), (30.0, 0.0)] + hole + [(30.0, 0.0), (60.0, 0.0), (60.0, 60.0), (0.0, 60.0)]
            text_one = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[("B.Cu", 2, "GND", [kh])],
            )
            report_one = find_gaps(_load_board(tmp, text_one, "one.kicad_pcb"))
        self.assertEqual(report_one.crossings, [])
        self.assertTrue(any("below 2 mm" in n and "1 " in n for n in report_one.notes), report_one.notes)

        # Row of 10 overlapping 1 mm holes spanning y = 26.35..33.65 (step 0.7 mm, r = 0.5 mm).
        with tempfile.TemporaryDirectory() as tmp:
            y_centers = [26.85 + 0.7 * i for i in range(10)]
            slit_poly: List[Point] = [(0.0, 0.0), (30.0, 0.0), (30.0, y_centers[0] - 0.5)]
            dy_step = 0.7
            r = 0.5
            ang = math.asin((dy_step * 0.5) / r)
            # Right arc of each circle from -ang to +ang (bottom circle starts at -pi/2).
            for idx, yc in enumerate(y_centers):
                a0 = -math.pi * 0.5 if idx == 0 else -ang
                a1 = math.pi * 0.5 if idx == len(y_centers) - 1 else ang
                for s in range(7):
                    a = a0 + (a1 - a0) * s / 6.0
                    slit_poly.append((30.0 + r * math.cos(a), yc + r * math.sin(a)))
            for idx in range(len(y_centers) - 1, -1, -1):
                yc = y_centers[idx]
                a0 = math.pi * 0.5 if idx == len(y_centers) - 1 else math.pi - ang
                a1 = math.pi * 1.5 if idx == 0 else math.pi + ang
                for s in range(7):
                    a = a0 + (a1 - a0) * s / 6.0
                    slit_poly.append((30.0 + r * math.cos(a), yc + r * math.sin(a)))
            slit_poly += [(30.0, 0.0), (60.0, 0.0), (60.0, 60.0), (0.0, 60.0)]
            text_ten = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[("B.Cu", 2, "GND", [slit_poly])],
            )
            report_ten = find_gaps(_load_board(tmp, text_ten, "ten.kicad_pcb"))
        self.assertEqual(len(report_ten.crossings), 1)
        c = report_ten.crossings[0]
        self.assertEqual(c.kind, "gap")
        # Distance around top/bottom of row: 2 * ((33.15 + 0.5) - 30.0) = 7.3 mm.
        expected = 2.0 * (y_centers[-1] + r - 30.0)
        self.assertIsNotNone(c.detour)
        self.assertAlmostEqual(c.detour, expected, delta=1.5)

    def test_own_via_and_pad_are_neutral(self) -> None:
        # Hole of own via at (20, 30) and hole under own pad at (40, 30) produce no crossings.
        with tempfile.TemporaryDirectory() as tmp:
            combined = [
                (0.0, 0.0),
                (20.0, 0.0), (20.0, 29.3), (19.3, 29.3), (19.3, 30.7), (20.7, 30.7), (20.7, 29.3), (20.0, 29.3), (20.0, 0.0),
                (40.0, 0.0), (40.0, 29.2), (39.2, 29.2), (39.2, 30.8), (40.8, 30.8), (40.8, 29.2), (40.0, 29.2), (40.0, 0.0),
                (60.0, 0.0), (60.0, 60.0), (0.0, 60.0),
            ]
            text = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                vias=[(1, 20.0, 30.0, 0.6, 0.3)],
                pads=[("R1", "1", 1, 40.0, 30.0, 2.0, 2.0, "rect", ["F.Cu"])],
                zones=[("B.Cu", 2, "GND", [combined])],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(report.crossings, [])
        self.assertFalse(any("below 2 mm" in n for n in report.notes), report.notes)

    def test_two_planes_side_by_side(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                nets=((1, "SIG"), (2, "GND"), (3, "+5V")),
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[
                    ("B.Cu", 2, "GND", [_rect(0.0, 0.0, 29.0, 60.0)]),
                    ("B.Cu", 3, "+5V", [_rect(31.0, 0.0, 60.0, 60.0)]),
                ],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        self.assertIsNone(c.detour)
        self.assertEqual(set(c.plane_nets), {"GND", "+5V"})
        self.assertEqual(c.path, ())

    def test_track_end_leaving_and_entering_plane(self) -> None:
        # Track 1 leaves plane at x = 40 and continues to x = 55 (15 mm off plane).
        # Track 2 starts outside on a pad at x = 5 (2 mm wide) and enters plane at x = 20 (14 mm off plane).
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[
                    ("F.Cu", 1, 0.2, 25.0, 20.0, 55.0, 20.0),
                    ("F.Cu", 1, 0.2, 5.0, 40.0, 35.0, 40.0),
                ],
                pads=[("J1", "1", 1, 5.0, 40.0, 2.0, 2.0, "rect", ["F.Cu"])],
                zones=[("B.Cu", 2, "GND", [_rect(20.0, 0.0, 40.0, 60.0)])],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(len(report.crossings), 2)
        for c in report.crossings:
            self.assertEqual(c.kind, "end")
            self.assertIsNone(c.detour)
            self.assertEqual(c.path, ())
            self.assertEqual(c.plane_nets, ("GND",))
            self.assertGreater(c.length, 10.0)

    def test_corner_and_t_joint_over_slot(self) -> None:
        # Corner of two segments meeting right inside the slot at (30, 20).
        with tempfile.TemporaryDirectory() as tmp:
            poly = _slotted_plane(60.0, 60.0, 29.5, 30.5, 5.0, 55.0)
            text_corner = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[
                    ("F.Cu", 1, 0.2, 10.0, 20.0, 30.0, 20.0),
                    ("F.Cu", 1, 0.2, 30.0, 20.0, 50.0, 25.0),
                ],
                zones=[("B.Cu", 2, "GND", [poly])],
            )
            report_corner = find_gaps(_load_board(tmp, text_corner, "corner.kicad_pcb"))
        self.assertEqual(len(report_corner.crossings), 1)
        self.assertEqual(report_corner.crossings[0].kind, "gap")

        # T joint right inside the slot at (30, 30).
        with tempfile.TemporaryDirectory() as tmp:
            poly = _slotted_plane(60.0, 60.0, 29.5, 30.5, 5.0, 55.0)
            text_t = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[
                    ("F.Cu", 1, 0.2, 10.0, 30.0, 50.0, 30.0),
                    ("F.Cu", 1, 0.2, 30.0, 30.0, 30.0, 50.0),
                ],
                zones=[("B.Cu", 2, "GND", [poly])],
            )
            report_t = find_gaps(_load_board(tmp, text_t, "tjoint.kicad_pcb"))
        self.assertEqual(len(report_t.crossings), 1)
        self.assertEqual(report_t.crossings[0].kind, "gap")

    def test_four_layers_nearest_plane_with_half_coverage(self) -> None:
        # In1.Cu has only a small zone (< half of track length), In2.Cu has a full zone with a slot.
        # Expected height F.Cu -> In2.Cu = gap(0.2) + copper(0.035) + gap(1.0) = 1.235 mm.
        with tempfile.TemporaryDirectory() as tmp:
            poly_in2 = _slotted_plane(60.0, 60.0, 29.5, 30.5, 10.0, 45.0)
            text = _pcb_text(
                layers=("F.Cu", "In1.Cu", "In2.Cu", "B.Cu"),
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2, 1.0, 0.2],
                copper=0.035,
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[
                    ("In1.Cu", 2, "GND", [_rect(5.0, 25.0, 20.0, 35.0)]),
                    ("In2.Cu", 2, "GND", [poly_in2]),
                    ("B.Cu", 2, "GND", [_rect(0.0, 0.0, 60.0, 60.0)]),
                ],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(report.planes, {"SIG on F.Cu": "In2.Cu"})
        self.assertEqual(len(report.crossings), 1)
        self.assertEqual(report.crossings[0].plane, "In2.Cu")
        self.assertAlmostEqual(report.crossings[0].height, 0.2 + 0.035 + 1.0, places=4)

    def test_bare_and_unfilled_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[("B.Cu", 2, "GND", ())],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(report.crossings, [])
        self.assertEqual(report.bare, ["SIG on F.Cu"])
        self.assertTrue(any("1 zones are not filled in the board file. Fill all zones in KiCad (B) and save." in n for n in report.notes), report.notes)
        self.assertTrue(any("assumed" in n.lower() for n in report.notes), report.notes)

    def test_cancel_event(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[("B.Cu", 2, "GND", [_rect(0.0, 0.0, 60.0, 60.0)])],
            )
            board = _load_board(tmp, text)
            ev = threading.Event()
            ev.set()
            with self.assertRaises(Cancelled):
                find_gaps(board, cancel=ev)

    def test_sensor_board_runs_fast(self) -> None:
        path = Path(__file__).resolve().parent.parent / "examples" / "sensor-board" / "sensor-board.kicad_pcb"
        board = Board(path)
        t0 = time.process_time()
        report = find_gaps(board)
        dt = time.process_time() - t0
        self.assertLess(dt, 5.0)
        self.assertIsInstance(report, GapReport)

    def _check_slot_with_stubs(self, name: str, stubs: Sequence[Tuple[float, float, float, float]]) -> None:
        # Slot x 60..140, y 95..105 in 200 x 200 plane; trunk at y = 100.
        # Shortest path around slot goes via y = 95 or y = 105: detour = 2 * (105 - 100) = 10 mm.
        poly = _slotted_plane(200.0, 200.0, 60.0, 140.0, 95.0, 105.0)
        segs = [("F.Cu", 1, 0.2, 10.0, 100.0, 190.0, 100.0)]
        segs.extend(("F.Cu", 1, 0.2, ax, ay, bx, by) for ax, ay, bx, by in stubs)
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                edges=(0.0, 0.0, 200.0, 200.0),
                stackup_gaps=[0.2],
                segments=segs,
                zones=[("B.Cu", 2, "GND", [poly])],
            )
            report = find_gaps(_load_board(tmp, text, name + ".kicad_pcb"))
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        self.assertIsNotNone(c.detour)
        self.assertAlmostEqual(c.detour, 2.0 * (105.0 - 100.0), delta=1.5)
        self.assertAlmostEqual(c.y, 100.0, delta=0.5)

    def test_branches_two_stubs(self) -> None:
        self._check_slot_with_stubs("two_stubs", [(61.0, 100.0, 61.0, 110.0), (139.0, 100.0, 139.0, 110.0)])

    def test_branches_three_stubs(self) -> None:
        self._check_slot_with_stubs(
            "three_stubs",
            [(61.0, 100.0, 61.0, 110.0), (100.0, 100.0, 100.0, 110.0), (139.0, 100.0, 139.0, 110.0)],
        )

    def test_branches_stub_in_slot(self) -> None:
        self._check_slot_with_stubs(
            "stub_in_slot",
            [(61.0, 100.0, 61.0, 110.0), (100.0, 100.0, 100.0, 103.0), (139.0, 100.0, 139.0, 110.0)],
        )

    def test_branches_many_stubs_fast(self) -> None:
        # 200 stubs of 3 mm crossing the bottom edge of a slot (y 90..101.5) with trunk at y = 100.
        # Half of each stub (1.5 mm) is over copper, so > 50 % of the track is covered.
        # Shortest detour goes around y = 101.5: 2 * (101.5 - 100) = 3 mm.
        poly = _slotted_plane(200.0, 200.0, 60.0, 140.0, 90.0, 101.5)
        segs = [("F.Cu", 1, 0.2, 10.0, 100.0, 190.0, 100.0)]
        for i in range(200):
            x = round(61.0 + 0.39 * i, 3)
            segs.append(("F.Cu", 1, 0.2, x, 100.0, x, 103.0))
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                edges=(0.0, 0.0, 200.0, 200.0),
                stackup_gaps=[0.2],
                segments=segs,
                zones=[("B.Cu", 2, "GND", [poly])],
            )
            board = _load_board(tmp, text)
            t0 = time.process_time()
            report = find_gaps(board)
            dt = time.process_time() - t0
        self.assertLess(dt, 15.0)
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "gap")
        self.assertIsNotNone(c.detour)
        self.assertAlmostEqual(c.detour, 2.0 * (101.5 - 100.0), delta=1.5)

    def test_own_via_in_slot_keeps_gap(self) -> None:
        # Slot y = 5..55, track at y = 30: detour = 2 * (55 - 30) = 50 mm.
        expected = 2.0 * (55.0 - 30.0)
        with tempfile.TemporaryDirectory() as tmp:
            for slot_w, name in ((3.4, "slot34"), (8.0, "slot80")):
                with self.subTest(slot_w=slot_w):
                    poly = _slotted_plane(60.0, 60.0, 30.0 - slot_w * 0.5, 30.0 + slot_w * 0.5, 5.0, 55.0)
                    text = _pcb_text(
                        edges=(0.0, 0.0, 60.0, 60.0),
                        stackup_gaps=[0.2],
                        segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                        vias=[(1, 30.0, 30.0, 0.6, 0.3)],
                        zones=[("B.Cu", 2, "GND", [poly])],
                    )
                    report = find_gaps(_load_board(tmp, text, name + ".kicad_pcb"))
                    self.assertEqual(len(report.crossings), 1)
                    c = report.crossings[0]
                    self.assertEqual(c.kind, "gap")
                    self.assertIsNotNone(c.detour)
                    self.assertAlmostEqual(c.detour, expected, delta=1.5)

    def test_end_length_excludes_neutral_via(self) -> None:
        # Plane covers x = 0..40; track runs x = 25..45; own via at x = 42 has neutral radius 0.3 + 0.6 = 0.9 mm.
        # Neutral covers [41.1, 42.9]; open pieces are [40.0, 41.1] (1.1 mm) and [42.9, 45.0] (2.1 mm) = 3.2 mm.
        with tempfile.TemporaryDirectory() as tmp:
            text = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 25.0, 30.0, 45.0, 30.0)],
                vias=[(1, 42.0, 30.0, 0.6, 0.3)],
                zones=[("B.Cu", 2, "GND", [_rect(0.0, 0.0, 40.0, 60.0)])],
            )
            report = find_gaps(_load_board(tmp, text))
        self.assertEqual(len(report.crossings), 1)
        c = report.crossings[0]
        self.assertEqual(c.kind, "end")
        expected = (41.1 - 40.0) + (45.0 - 42.9)
        self.assertAlmostEqual(c.length, expected, delta=0.2)

    def test_skipped_near_plane_notes(self) -> None:
        # Singular note when one net has 30% on In1.Cu and falls back to B.Cu.
        with tempfile.TemporaryDirectory() as tmp:
            text_one = _pcb_text(
                layers=("F.Cu", "In1.Cu", "B.Cu"),
                nets=((1, "A"), (2, "GND")),
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2, 1.0],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[
                    ("In1.Cu", 2, "GND", [_rect(5.0, 25.0, 20.0, 35.0)]),
                    ("B.Cu", 2, "GND", [_rect(0.0, 0.0, 60.0, 60.0)]),
                ],
            )
            rep_one = find_gaps(_load_board(tmp, text_one, "one.kicad_pcb"))
        self.assertIn(
            "In1.Cu is nearer to F.Cu but has copper below less than half of the track of A. The list uses B.Cu: look at the gaps of In1.Cu yourself.",
            rep_one.notes,
        )

        # Grouped note with natural order and 5-name cap for 7 nets.
        net_names = ["N10", "N2", "N1", "N6", "N3", "N5", "N4"]
        nets_7 = tuple((i + 1, name) for i, name in enumerate(net_names)) + ((20, "GND"),)
        segs_7 = [("F.Cu", i + 1, 0.2, 5.0, 10.0 + 5.0 * i, 55.0, 10.0 + 5.0 * i) for i in range(7)]
        with tempfile.TemporaryDirectory() as tmp:
            text_many = _pcb_text(
                layers=("F.Cu", "In1.Cu", "B.Cu"),
                nets=nets_7,
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2, 1.0],
                segments=segs_7,
                zones=[
                    ("In1.Cu", 20, "GND", [_rect(5.0, 0.0, 20.0, 60.0)]),
                    ("B.Cu", 20, "GND", [_rect(0.0, 0.0, 60.0, 60.0)]),
                ],
            )
            rep_many = find_gaps(_load_board(tmp, text_many, "many.kicad_pcb"))
        self.assertIn(
            "In1.Cu is nearer to F.Cu but has copper below less than half of the tracks of N1, N2, N3, N4, N5 and 2 more. The list uses B.Cu: look at the gaps of In1.Cu yourself.",
            rep_many.notes,
        )

        # Bare note when no layer covers half: 20 mm / 50 mm = 40 %.
        with tempfile.TemporaryDirectory() as tmp:
            text_bare = _pcb_text(
                layers=("F.Cu", "In1.Cu", "B.Cu"),
                nets=((1, "A"), (2, "GND")),
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2, 1.0],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[
                    ("In1.Cu", 2, "GND", [_rect(5.0, 25.0, 25.0, 35.0)]),
                ],
            )
            rep_bare = find_gaps(_load_board(tmp, text_bare, "bare.kicad_pcb"))
        self.assertEqual(rep_bare.bare, ["A on F.Cu"])
        self.assertIn("In1.Cu has copper below less than half of the track of A (40 %) on F.Cu. Its gaps are not listed.", rep_bare.notes)

        # One note for all tracks of a layer.
        with tempfile.TemporaryDirectory() as tmp:
            text_all = _pcb_text(
                layers=("F.Cu", "In1.Cu", "B.Cu"),
                nets=nets_7,
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2, 1.0],
                segments=segs_7,
                zones=[("In1.Cu", 20, "GND", [_rect(5.0, 0.0, 25.0, 60.0)])],
            )
            rep_all = find_gaps(_load_board(tmp, text_all, "all.kicad_pcb"))
        self.assertEqual(
            [n for n in rep_all.notes if "less than half" in n],
            ["In1.Cu has copper below less than half of the tracks of N1 (40 %), N2 (40 %), N3 (40 %), N4 (40 %), N5 (40 %) and 2 more on F.Cu. Their gaps are not listed."],
        )

    def test_narrow_split_between_two_nets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(10):
                s = round(25.0 + 0.05 * i, 3)
                with self.subTest(split_x=s):
                    text = _pcb_text(
                        nets=((1, "SIG"), (2, "GND"), (3, "+5V")),
                        edges=(0.0, 0.0, 60.0, 60.0),
                        stackup_gaps=[0.2],
                        segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                        zones=[
                            ("B.Cu", 2, "GND", [_rect(0.0, 0.0, s, 60.0)]),
                            ("B.Cu", 3, "+5V", [_rect(s + 0.05, 0.0, 60.0, 60.0)]),
                        ],
                    )
                    report = find_gaps(_load_board(tmp, text, "split_%d.kicad_pcb" % i))
                    self.assertEqual(len(report.crossings), 1)
                    c = report.crossings[0]
                    self.assertEqual(c.kind, "gap")
                    self.assertIsNone(c.detour)
                    self.assertEqual(set(c.plane_nets), {"GND", "+5V"})
                    self.assertEqual(c.path, ())
                    self.assertLessEqual(c.length, 0.25)

            # One full plane gives no crossing.
            text_full = _pcb_text(
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[("B.Cu", 2, "GND", [_rect(0.0, 0.0, 60.0, 60.0)])],
            )
            self.assertEqual(find_gaps(_load_board(tmp, text_full, "full.kicad_pcb")).crossings, [])

            # Track parallel to the split at 1 mm distance gives no crossing.
            text_par = _pcb_text(
                nets=((1, "SIG"), (2, "GND"), (3, "+5V")),
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 24.0, 5.0, 24.0, 55.0)],
                zones=[
                    ("B.Cu", 2, "GND", [_rect(0.0, 0.0, 25.0, 60.0)]),
                    ("B.Cu", 3, "+5V", [_rect(25.05, 0.0, 60.0, 60.0)]),
                ],
            )
            self.assertEqual(find_gaps(_load_board(tmp, text_par, "par.kicad_pcb")).crossings, [])

            # Overlap inside GND where +5V sorts before GND must not report a split.
            text_ov = _pcb_text(
                nets=((1, "SIG"), (2, "GND"), (3, "+5V")),
                edges=(0.0, 0.0, 60.0, 60.0),
                stackup_gaps=[0.2],
                segments=[("F.Cu", 1, 0.2, 5.0, 30.0, 55.0, 30.0)],
                zones=[
                    ("B.Cu", 2, "GND", [_rect(0.0, 0.0, 60.0, 60.0)]),
                    ("B.Cu", 3, "+5V", [_rect(29.9, 25.0, 30.1, 35.0)]),
                ],
            )
            self.assertEqual(find_gaps(_load_board(tmp, text_ov, "ov.kicad_pcb")).crossings, [])


if __name__ == "__main__":
    unittest.main()
