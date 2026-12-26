"""Unit tests for kispice.sim.emi_compare (level and compare)."""

from __future__ import annotations

import math
import unittest

from kispice.sim.emi_compare import compare, level


def _make_answer(
    side="front",
    height=5.0,
    frequency=500e3,
    nx=2,
    ny=2,
    x0=0.0,
    y0=0.0,
    dx=1.0,
    dy=1.0,
    lines=None,
    loops=None,
    plane=None,
):
    return {
        "frequency": frequency,
        "periods": 10,
        "drift": 0.0,
        "side": side,
        "height": height,
        "cap": 3e8,
        "plane": plane,
        "grid": {"nx": nx, "ny": ny, "x0": x0, "y0": y0, "dx": dx, "dy": dy},
        "lines": lines if lines is not None else [],
        "loops": loops if loops is not None else [],
        "gaps": [],
        "bare": [],
        "open": [],
        "pads": [],
        "notes": [],
    }


class TestLevel(unittest.TestCase):
    def test_level_one_amp_per_meter(self):
        expected = 20.0 * math.log10((1.0 / math.sqrt(2.0)) / 1e-6)
        self.assertAlmostEqual(level(1.0), expected, places=9)
        self.assertAlmostEqual(level(1.0), 116.99, places=2)

    def test_level_zero_and_invalid_return_none(self):
        for bad in (0.0, -1.0, None, math.nan, math.inf, -math.inf):
            with self.subTest(bad=bad):
                self.assertIsNone(level(bad))


class TestCompare(unittest.TestCase):
    def test_factor_two_and_half(self):
        # 20 * log10(2) = 6.0205999... -> 6.02 dB
        # 20 * log10(0.5) = -6.0205999... -> -6.02 dB
        before = _make_answer(
            lines=[
                {
                    "harmonic": 1,
                    "freq": 500e3,
                    "refused": "",
                    "peak": 1.0,
                    "h": [[1.0, 2.0], [1.0, 1.0]],
                }
            ]
        )
        now = _make_answer(
            lines=[
                {
                    "harmonic": 1,
                    "freq": 500e3,
                    "refused": "",
                    "peak": 2.0,
                    "h": [[2.0, 1.0], [1000.0, 0.001]],
                }
            ]
        )
        out = compare(before, now)
        self.assertEqual(len(out["lines"]), 1)
        ln = out["lines"][0]
        self.assertEqual(ln["harmonic"], 1)
        self.assertEqual(ln["before"], 1.0)
        self.assertEqual(ln["now"], 2.0)
        self.assertEqual(ln["change"], round(20.0 * math.log10(2.0), 2))
        self.assertEqual(ln["change"], 6.02)
        self.assertEqual(ln["map"][0][0], 6.02)
        self.assertEqual(ln["map"][0][1], round(20.0 * math.log10(0.5), 2))
        self.assertEqual(ln["map"][0][1], -6.02)
        # Clipped to +-40 dB
        self.assertEqual(ln["map"][1][0], 40.0)
        self.assertEqual(ln["map"][1][1], -40.0)

    def test_both_below_minus_40db_are_null(self):
        # Peak = 10.0 -> 40 dB below peak is 10 * 10^(-40/20) = 0.1
        before = _make_answer(
            lines=[
                {
                    "harmonic": 1,
                    "freq": 500e3,
                    "refused": "",
                    "peak": 10.0,
                    "h": [[10.0, 0.05], [0.05, 0.2]],
                }
            ]
        )
        now = _make_answer(
            lines=[
                {
                    "harmonic": 1,
                    "freq": 500e3,
                    "refused": "",
                    "peak": 10.0,
                    "h": [[10.0, 0.09], [0.2, 0.05]],
                }
            ]
        )
        out = compare(before, now)
        m = out["lines"][0]["map"]
        self.assertEqual(m[0][0], 0.0)
        # Both < 0.1 -> None
        self.assertIsNone(m[0][1])
        # One >= 0.1 -> finite clipped change
        self.assertEqual(m[1][0], round(20.0 * math.log10(0.2 / 0.05), 2))
        self.assertEqual(m[1][1], round(20.0 * math.log10(0.05 / 0.2), 2))

    def test_mismatched_grid_side_height_frequency_raise(self):
        base = _make_answer()
        cases = [
            ("side", _make_answer(side="back")),
            ("height", _make_answer(height=6.0)),
            ("nx", _make_answer(nx=3)),
            ("ny", _make_answer(ny=3)),
            ("dx", _make_answer(dx=1.01)),
            ("dy", _make_answer(dy=1.01)),
            ("x0", _make_answer(x0=0.1)),
            ("y0", _make_answer(y0=0.1)),
            ("frequency > 2%", _make_answer(frequency=500e3 * 1.03)),
        ]
        for label, other in cases:
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    compare(base, other)

    def test_grid_within_tolerance_and_frequency_within_2pct_ok(self):
        base = _make_answer(frequency=500e3, x0=1.0, dx=0.5)
        other = _make_answer(frequency=500e3 * 1.01, x0=1.0 + 5e-7, dx=0.5 - 5e-7)
        out = compare(base, other)
        self.assertEqual(out["lines"], [])
        self.assertEqual(out["loops"], [])
        self.assertEqual(out["left"], [])

    def test_loops_matched_by_part_set_and_one_sided(self):
        before = _make_answer(
            loops=[
                {"parts": ["C1", "Q1", "D1"], "peak": 2.0, "area": 20.0},
                {"parts": ["C2", "Q2"], "peak": 1.0, "area": 10.0},
            ]
        )
        now = _make_answer(
            loops=[
                {"parts": ["Q1", "D1", "C1"], "peak": 1.0, "area": 10.0},
                {"parts": ["C3", "Q3"], "peak": 0.5, "area": 5.0},
            ]
        )
        out = compare(before, now)
        by_parts = {frozenset(lp["parts"]): lp for lp in out["loops"]}
        self.assertEqual(len(by_parts), 3)

        shared = by_parts[frozenset(["C1", "Q1", "D1"])]
        self.assertEqual(shared["before"], 2.0)
        self.assertEqual(shared["now"], 1.0)
        self.assertEqual(shared["change"], round(20.0 * math.log10(0.5), 2))
        self.assertEqual(shared["area_before"], 20.0)
        self.assertEqual(shared["area_now"], 10.0)

        only_now = by_parts[frozenset(["C3", "Q3"])]
        self.assertIsNone(only_now["before"])
        self.assertEqual(only_now["now"], 0.5)
        self.assertIsNone(only_now["change"])
        self.assertIsNone(only_now["area_before"])
        self.assertEqual(only_now["area_now"], 5.0)

        only_before = by_parts[frozenset(["C2", "Q2"])]
        self.assertEqual(only_before["before"], 1.0)
        self.assertIsNone(only_before["now"])
        self.assertIsNone(only_before["change"])
        self.assertEqual(only_before["area_before"], 10.0)
        self.assertIsNone(only_before["area_now"])

    def test_left_harmonics_and_refused_lines(self):
        before = _make_answer(
            lines=[
                {"harmonic": 1, "freq": 500e3, "refused": "", "peak": 1.0, "h": [[1.0, 1.0], [1.0, 1.0]]},
                {"harmonic": 2, "freq": 1e6, "refused": "", "peak": 1.0, "h": [[1.0, 1.0], [1.0, 1.0]]},
                {"harmonic": 3, "freq": 1.5e6, "refused": "too high", "peak": None, "h": None},
            ]
        )
        now = _make_answer(
            lines=[
                {"harmonic": 1, "freq": 500e3, "refused": "", "peak": 1.0, "h": [[1.0, 1.0], [1.0, 1.0]]},
                {"harmonic": 3, "freq": 1.5e6, "refused": "", "peak": 1.0, "h": [[1.0, 1.0], [1.0, 1.0]]},
                {"harmonic": 4, "freq": 2e6, "refused": "", "peak": 1.0, "h": [[1.0, 1.0], [1.0, 1.0]]},
            ]
        )
        out = compare(before, now)
        self.assertEqual([ln["harmonic"] for ln in out["lines"]], [1])
        left = {entry["harmonic"]: entry for entry in out["left"]}
        self.assertEqual(set(left), {2, 3, 4})
        self.assertEqual(left[2]["side"], "before")
        self.assertIn("before", left[2]["reason"])
        self.assertEqual(left[3]["side"], "before")
        self.assertIn("too high", left[3]["reason"])
        self.assertEqual(left[4]["side"], "now")
        self.assertIn("present", left[4]["reason"])


if __name__ == "__main__":
    unittest.main()
