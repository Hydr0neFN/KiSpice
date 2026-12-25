"""Thermal board data extracted from KiCad .kicad_pcb files."""

import tempfile
import unittest
from pathlib import Path

from kispice.kicad.board import Board

EXAMPLE_PCB = Path(__file__).resolve().parent.parent / "examples" / "sensor-board" / "sensor-board.kicad_pcb"

GEOMETRY_KEYS = ["file", "bbox", "layers", "nets", "tracks", "arcs", "vias", "pads", "zones", "edges", "silk", "footprints", "zones_cut"]


def _load(text: str) -> Board:
    with tempfile.TemporaryDirectory(prefix="kispice-test-") as folder:
        path = Path(folder) / "test.kicad_pcb"
        path.write_text(text, encoding="utf-8")
        return Board(path)


class BoardHeat(unittest.TestCase):
    def test_blind_via_and_physical_layer_order(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers
            (0 "F.Cu" signal)
            (2 "B.Cu" signal)
            (4 "In1.Cu" signal)
            (6 "In2.Cu" signal))
          (net 0 "") (net 1 "GND")
          (via (at 1 2) (size 0.6) (drill 0.3) (layers "F.Cu" "In1.Cu") (net 1))
          (via (at 3 4) (size 0.6) (drill 0.3) (layers "In2.Cu" "B.Cu") (net 1))
          (via (at 5 6) (size 0.6) (drill 0.3) (net 1))
          (via (at 7 8) (size 0.6) (drill 0.3) (layers "B.Cu" "In1.Cu") (net 1)))""")
        self.assertEqual(board.layers, ["F.Cu", "B.Cu", "In1.Cu", "In2.Cu"])
        self.assertEqual(board.stack, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual(len(board.vias), 4)
        self.assertEqual(board.via_layers, [(0, 1), (2, 3), (0, 3), (1, 3)])

    def test_four_layer_stackup_with_sublayers(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers
            (0 "F.Cu" signal)
            (4 "In1.Cu" signal)
            (6 "In2.Cu" signal)
            (2 "B.Cu" signal))
          (setup
            (stackup
              (layer "F.SilkS" (type "Top Silk Screen"))
              (layer "F.Paste" (type "Top Solder Paste"))
              (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
              (layer "F.Cu" (type "copper") (thickness 0.035))
              (layer "dielectric 1" (type "prepreg") (thickness 0.1) (material "FR4"))
              (layer "In1.Cu" (type "copper") (thickness 0.0152))
              (layer "dielectric 2" (type "core") (thickness 0.4) (material "FR4")
                addsublayer (thickness 0.3) (material "FR4")
                addsublayer (thickness 0.2) (material "FR4"))
              (layer "dielectric 3" (type "prepreg") (thickness 0.1) (material "FR4"))
              (layer "In2.Cu" (type "copper") (thickness 0.0152))
              (layer "dielectric 4" (type "prepreg") (thickness 0.2) (material "FR4"))
              (layer "B.Cu" (type "copper") (thickness 0.035))
              (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
              (layer "B.Paste" (type "Bottom Solder Paste"))
              (layer "B.SilkS" (type "Bottom Silk Screen")))))""")
        self.assertTrue(board.stackup["read"])
        self.assertEqual(board.stackup["copper"], [0.035, 0.0152, 0.0152, 0.035])
        self.assertEqual(board.stackup["gaps"], [0.1, 1.0, 0.2])

    def test_no_stackup_defaults(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (general (thickness 2.0))
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))""")
        self.assertFalse(board.stackup["read"])
        self.assertEqual(board.stackup["copper"], [0.035, 0.035])
        self.assertEqual(board.stackup["gaps"], [1.93])

    def test_no_stackup_default_thickness(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))""")
        self.assertFalse(board.stackup["read"])
        self.assertEqual(board.stackup["copper"], [0.035, 0.035])
        self.assertEqual(board.stackup["gaps"], [1.53])

    def test_copper_drawing_in_rotated_footprint(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
          (gr_poly (pts (xy 0 0) (xy 2 0) (xy 2 1)) (stroke (width 0.15)) (fill solid) (layer "B.Cu"))
          (footprint "R" (layer "F.Cu") (at 10 20 90)
            (property "Reference" "U1")
            (fp_line (start 0 0) (end 4 0) (stroke (width 0.2)) (layer "F.Cu"))))""")
        self.assertEqual(len(board.copper), 2)
        self.assertEqual(board.copper[0], ["B.Cu", 0.15, 1, [0.0, 0.0, 2.0, 0.0, 2.0, 1.0, 0.0, 0.0]])
        self.assertEqual(board.copper[1], ["F.Cu", 0.2, 0, [10.0, 20.0, 10.0, 16.0]])

    def test_fab_outline_rotated_back_and_missing(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
          (footprint "QFN" (layer "B.Cu") (at 10 20 90)
            (property "Reference" "U1")
            (fp_rect (start -1 -2) (end 1 2) (stroke (width 0.1)) (fill none) (layer "B.Fab"))
            (pad "1" smd rect (at 3 0) (size 1 1) (layers "B.Cu")))
          (footprint "TP" (layer "F.Cu") (at 0 0 0)
            (property "Reference" "TP1")
            (pad "1" smd circle (at 0 0) (size 1 1) (layers "F.Cu"))))""")
        u1 = board.footprints[0]
        self.assertEqual(u1["side"], "B")
        self.assertTrue(u1["fitted"])
        # Rotated 90 deg CCW in KiCad (y down): (x, y) -> (10 + y, 20 - x).
        # Rect (-1,-2)..(1,2) -> (8,19)..(12,21). Pad at (3,0) -> (10,17).
        self.assertEqual(u1["body"], [8.0, 17.0, 12.0, 21.0])
        self.assertIsNone(board.footprints[1]["body"])

    def test_dnp_footprint(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
          (footprint "R" (layer "F.Cu") (at 0 0 0)
            (attr smd dnp)
            (property "Reference" "R1"))
          (footprint "R" (layer "F.Cu") (at 5 0 0)
            (attr smd)
            (property "Reference" "R2")))""")
        self.assertFalse(board.footprints[0]["fitted"])
        self.assertTrue(board.footprints[1]["fitted"])

    def test_unfilled_zone_and_keepout(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal))
          (net 0 "") (net 1 "GND")
          (zone (net 1) (net_name "GND") (layer "F.Cu")
            (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))
          (zone (net 0) (net_name "") (layer "F.Cu")
            (keepout (tracks allowed) (vias allowed) (pads allowed) (copperpour not_allowed) (footprints allowed))
            (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5))))
          (zone (net 1) (net_name "GND") (layer "B.Cu")
            (polygon (pts (xy 0 0) (xy 5 0) (xy 5 5)))
            (filled_polygon (layer "B.Cu") (pts (xy 0 0) (xy 5 0) (xy 5 5)))))""")
        self.assertEqual(board.unfilled, 1)

    def test_pad_layers_inner_and_subset(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal))
          (footprint "U" (layer "F.Cu") (at 0 0 0)
            (property "Reference" "U1")
            (pad "1" smd rect (at 0 0) (size 1 1) (layers "In1.Cu"))
            (pad "2" thru_hole circle (at 2 0) (size 1 1) (drill 0.5) (layers "F.Cu" "In2.Cu"))
            (pad "3" thru_hole circle (at 4 0) (size 1 1) (drill 0.5) (layers "*.Cu"))
            (pad "4" np_thru_hole circle (at 6 0) (size 1 1) (drill 0.5) (layers "*.Mask"))))""")
        self.assertEqual(board.stack, ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"])
        self.assertEqual([p["num"] for p in board.pads], ["2", "3"])  # no pad that is only on an inner layer
        self.assertEqual(board.pad_layers, [[0, 2], [0, 1, 2, 3]])
        self.assertEqual([p["side"] for p in board.pads], ["F", "*"])

    def test_geometry_keys_unchanged(self):
        board = _load("""(kicad_pcb (version 20241229) (generator "pcbnew")
          (layers (0 "F.Cu" signal) (2 "B.Cu" signal)))""")
        self.assertEqual(list(board.geometry().keys()), GEOMETRY_KEYS)

    def test_example_sensor_board(self):
        board = Board(EXAMPLE_PCB)
        self.assertEqual(len(board.stack), 2)
        self.assertEqual(board.stack, ["F.Cu", "B.Cu"])
        self.assertEqual(len(board.vias), 26)
        self.assertEqual(len(board.via_layers), 26)
        self.assertEqual(len(board.pad_layers), len(board.pads))
        self.assertFalse(board.stackup["read"])
        self.assertEqual(list(board.geometry().keys()), GEOMETRY_KEYS)


if __name__ == "__main__":
    unittest.main()
