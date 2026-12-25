"""Unit tests for kispice.thermal.data."""

from __future__ import annotations

import math
import unittest
from typing import List, Sequence

from kispice.thermal.data import Foster, Range, _TABLE, cauer, foster_text, plecs, typical


def _solve_linear(a: List[List[float]], b: List[float]) -> List[float]:
    """Solve a small dense linear system by Gaussian elimination with partial pivoting."""
    n = len(b)
    mat = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(mat[r][col]))
        mat[col], mat[piv] = mat[piv], mat[col]
        diag = mat[col][col]
        for r in range(col + 1, n):
            factor = mat[r][col] / diag
            for k in range(col, n + 1):
                mat[r][k] -= factor * mat[col][k]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        x[r] = (mat[r][n] - sum(mat[r][k] * x[k] for k in range(r + 1, n))) / mat[r][r]
    return x


def _cauer_implicit(r: Sequence[float], c: Sequence[float], t_end: float, steps: int) -> float:
    """Integrate unit-step junction response of a Cauer ladder using backward Euler."""
    n = len(r)
    dt = t_end / steps
    g = [1.0 / rv for rv in r]
    # (C/dt + G) T_next = (C/dt) T_prev + e0
    a = [[0.0] * n for _ in range(n)]
    for i in range(n):
        diag = c[i] / dt + g[i] + (g[i - 1] if i > 0 else 0.0)
        a[i][i] = diag
        if i + 1 < n:
            a[i][i + 1] = -g[i]
            a[i + 1][i] = -g[i]
    temp = [0.0] * n
    for _ in range(steps):
        rhs = [c[i] / dt * temp[i] for i in range(n)]
        rhs[0] += 1.0
        temp = _solve_linear(a, rhs)
    return temp[0]


class TestTable(unittest.TestCase):
    """Tests for typical package thermal resistance lookup."""

    def test_known_footprints(self) -> None:
        cases = [
            ("SOT-23", "SOT-23"),
            ("SOT-23-3", "SOT-23"),
            ("SOT-23_Handsoldering", "SOT-23"),
            ("TO-236AB", "SOT-23"),
            ("SOT-223", "SOT-223"),
            ("SOT-223-3_TabPin2", "SOT-223"),
            ("SOIC-8_3.9x4.9mm_P1.27mm", "SOIC-8"),
            ("SO-8_3.9x4.9mm_P1.27mm", "SOIC-8"),
            ("TSSOP-8_4.4x3mm_P0.65mm", "TSSOP-8"),
            ("QFN-16-1EP_3x3mm_P0.5mm_EP1.7x1.7mm", "QFN-16 3x3"),
            ("VQFN-16-1EP_3x3mm_P0.5mm_EP1.68x1.68mm", "QFN-16 3x3"),
            ("TO-252-2", "DPAK"),
            ("TO-252-3_TabPin2", "DPAK"),
            ("DPAK", "DPAK"),
            ("TO-263-2", "D2PAK"),
            ("TO-263-3_TabPin2", "D2PAK"),
            ("D2PAK", "D2PAK"),
            ("TO-220-3_Vertical", "TO-220"),
            ("TO-220-3_Horizontal_TabDown", "TO-220"),
            ("TO-220-3_Horizontal_TabUp", "TO-220"),
            ("TO-220-2_Vertical", "TO-220"),
            ("TO-220AB", "TO-220"),
            ("TO-247-3_Vertical", "TO-247"),
            ("TO-247-3_Horizontal_TabDown", "TO-247"),
            ("R_0402_1005Metric", "R 0402"),
            ("R_0603_1608Metric", "R 0603"),
            ("R_0805_2012Metric", "R 0805"),
            ("R_1206_3216Metric", "R 1206"),
        ]
        for fp, expected in cases:
            with self.subTest(footprint=fp):
                got = typical(fp)
                self.assertIsNotNone(got)
                assert got is not None
                self.assertEqual(got.package, expected)
                # Library prefix must not change the result.
                prefixed = typical(f"Package_TO_SOT_SMD:{fp}")
                self.assertEqual(prefixed, got)

    def test_near_names_return_none(self) -> None:
        misses = [
            "",
            "   ",
            "SOT-23-5",
            "SOT-23-6",
            "SOT-23-8",
            "SOT-323",
            "SOIC-14_3.9x8.7mm_P1.27mm",
            "SOIC-16_3.9x9.9mm_P1.27mm",
            "SOIC-8-1EP_3.9x4.9mm_P1.27mm_EP2.29x3mm",
            "SO-8-1EP_3.9x4.9mm_P1.27mm_EP2.29x3mm",
            "TSSOP-14_4.4x5mm_P0.65mm",
            "TSSOP-20_4.4x6.5mm_P0.65mm",
            "QFN-32-1EP_5x5mm_P0.5mm",
            "QFN-16-1EP_4x4mm_P0.65mm",
            "HTSSOP-8-1EP_4.4x3mm_P0.65mm",
            "HSOP-8-1EP_3.9x4.9mm_P1.27mm",
            "TO-263-5_TabPin3",
            "TO-263-7_TabPin4",
            "TO-220F-3_Vertical",
            "TO-220-5_Vertical",
            "C_0603_1608Metric",
            "L_1206_3216Metric",
            "D_0805_2012Metric",
            "LED_0603_1608Metric",
        ]
        for fp in misses:
            with self.subTest(footprint=fp):
                self.assertIsNone(typical(fp))

    def test_all_ranges_valid(self) -> None:
        for _, entry in _TABLE:
            for field in (entry.ja, entry.jb, entry.jc):
                if field is None:
                    continue
                self.assertIsInstance(field, Range)
                self.assertGreater(field.low, 0.0)
                self.assertLessEqual(field.low, field.high)
                self.assertTrue(field.source.strip())
                if field.low == field.high:
                    self.assertIn("one source", field.note.lower())

    def test_free_air_notes(self) -> None:
        to220 = typical("TO-220-3_Vertical")
        to247 = typical("TO-247-3_Vertical")
        assert to220 is not None and to220.ja is not None
        assert to247 is not None and to247.ja is not None
        self.assertIn("free air, no heatsink", to220.ja.note)
        self.assertIn("free air, no heatsink", to247.ja.note)


class TestFoster(unittest.TestCase):
    """Tests for Foster impedance and transient response."""

    def test_zth_single_term(self) -> None:
        net = Foster((2.5,), (0.1,))
        self.assertEqual(net.zth(0.0), 0.0)
        self.assertEqual(net.zth(-1.0), 0.0)
        self.assertAlmostEqual(net.zth(0.1), 2.5 * (1.0 - 1.0 / math.e), places=12)
        self.assertAlmostEqual(net.zth(1e9), net.total(), places=12)

    def test_rise_constant_power_uneven_steps(self) -> None:
        net = Foster((1.2, 3.8, 0.5), (1e-3, 0.05, 1.5))
        power = 2.7
        times = [0.0, 1e-5, 2e-4, 2e-4, 1e-3, 0.01, 0.07, 0.5, 5.0]
        powers = [power] * len(times)
        risen = net.rise(times, powers)
        for t, y in zip(times, risen):
            self.assertAlmostEqual(y, power * net.zth(t), places=10)

    def test_rise_ramp_matches_fine_integration(self) -> None:
        net = Foster((0.8, 2.2), (0.01, 0.2))
        times = [0.0, 0.05, 0.15, 0.4]
        powers = [0.0, 3.0, 1.0, 4.0]
        got = net.rise(times, powers)

        # Fine midpoint numerical integration.
        sub = 500
        state = [0.0, 0.0]
        ref = [0.0]
        for i in range(1, len(times)):
            t0, t1 = times[i - 1], times[i]
            p0, p1 = powers[i - 1], powers[i]
            dt = (t1 - t0) / sub
            for s in range(sub):
                p_mid = p0 + (p1 - p0) * (s + 0.5) / sub
                for k in range(len(net.r)):
                    # Exact step for constant midpoint power.
                    state[k] = state[k] * math.exp(-dt / net.tau[k]) + net.r[k] * p_mid * (1.0 - math.exp(-dt / net.tau[k]))
            ref.append(sum(state))

        for g, r in zip(got[1:], ref[1:]):
            self.assertAlmostEqual(g, r, delta=0.001 * abs(r))

    def test_rise_splitting_segment_preserves_result(self) -> None:
        net = Foster((1.0, 2.5), (0.005, 0.1))
        t_coarse = [0.0, 0.02, 0.1]
        p_coarse = [0.0, 5.0, 2.0]
        t_split = [0.0, 0.005, 0.01, 0.02, 0.05, 0.075, 0.1]
        p_split = [0.0, 1.25, 2.5, 5.0, 3.875, 2.9375, 2.0]
        y_coarse = net.rise(t_coarse, p_coarse)
        y_split = net.rise(t_split, p_split)
        self.assertAlmostEqual(y_coarse[1], y_split[3], places=12)
        self.assertAlmostEqual(y_coarse[2], y_split[6], places=12)


class TestCauer(unittest.TestCase):
    """Tests for Cauer-to-Foster conversion."""

    def test_single_stage(self) -> None:
        net = cauer([4.0], [0.25])
        self.assertEqual(len(net.r), 1)
        self.assertAlmostEqual(net.r[0], 4.0, places=12)
        self.assertAlmostEqual(net.tau[0], 1.0, places=12)

    def test_four_stages_total_and_implicit_euler(self) -> None:
        r = [0.5, 1.2, 2.5, 4.0]
        c = [1e-4, 1e-3, 1e-2, 1e-1]
        net = cauer(r, c)
        self.assertEqual(len(net.r), 4)
        self.assertAlmostEqual(net.total(), sum(r), places=9)

        test_times = [2e-4, 2e-3, 2e-2, 2e-1, 1.0]
        for t in test_times:
            exact = net.zth(t)
            num = _cauer_implicit(r, c, t, steps=2000)
            self.assertAlmostEqual(exact, num, delta=0.005 * exact)

    def test_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            cauer([], [])
        with self.assertRaises(ValueError):
            cauer([1.0], [1.0, 2.0])
        with self.assertRaises(ValueError):
            cauer([1.0] * 21, [1.0] * 21)
        with self.assertRaises(ValueError):
            cauer([0.0], [1.0])
        with self.assertRaises(ValueError):
            cauer([1.0], [-1.0])
        with self.assertRaises(ValueError):
            cauer([float("nan")], [1.0])


class TestFosterText(unittest.TestCase):
    """Tests for parsing Foster text."""

    def test_good_inputs(self) -> None:
        text = """
        0.5 1m
        0.2, 100u
        1.5/10ms
        0.1 K/W, 50 µs; 2k 1k
        3.0 5n; 4.0 2p; 5.0 9f
        """
        net = foster_text(text)
        self.assertEqual(len(net.r), 8)
        self.assertAlmostEqual(net.r[0], 0.5)
        self.assertAlmostEqual(net.tau[0], 1e-3)
        self.assertAlmostEqual(net.r[1], 0.2)
        self.assertAlmostEqual(net.tau[1], 100e-6)
        self.assertAlmostEqual(net.r[2], 1.5)
        self.assertAlmostEqual(net.tau[2], 10e-3)
        self.assertAlmostEqual(net.r[3], 0.1)
        self.assertAlmostEqual(net.tau[3], 50e-6)
        self.assertAlmostEqual(net.r[4], 2000.0)
        self.assertAlmostEqual(net.tau[4], 1000.0)
        self.assertAlmostEqual(net.tau[5], 5e-9)
        self.assertAlmostEqual(net.tau[6], 2e-12)
        self.assertAlmostEqual(net.tau[7], 9e-15)

    def test_errors_include_line_number(self) -> None:
        with self.assertRaisesRegex(ValueError, "line 2"):
            foster_text("1.0 1.0\nbad line")
        with self.assertRaisesRegex(ValueError, "line 1"):
            foster_text("0 1.0")
        with self.assertRaisesRegex(ValueError, "line 1"):
            foster_text("-1.0 1.0")
        with self.assertRaisesRegex(ValueError, "line 1"):
            foster_text("inf 1.0")
        with self.assertRaisesRegex(ValueError, "line 1"):
            foster_text("nan 1.0")
        with self.assertRaisesRegex(ValueError, "line 1"):
            foster_text("1e400 1.0")
        with self.assertRaises(ValueError):
            foster_text("  \n  ;  \n")
        with self.assertRaises(ValueError):
            foster_text("\n".join("1.0 1.0" for _ in range(21)))


class TestPlecs(unittest.TestCase):
    """Tests for PLECS XML thermal branch parsing."""

    def test_foster_with_namespace(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <SemiconductorLibrary xmlns="http://www.plexim.com/xml/semiconductors/" version="1.4">
          <Package class="MOSFET" vendor="X" partnumber="Y">
            <ThermalModel>
              <Branch type="Foster">
                <RTauElement R="0.1" Tau="1e-3"/>
                <RTauElement R="0.4" Tau="2e-2"/>
              </Branch>
            </ThermalModel>
            <ThermalModel>
              <Branch type="Foster">
                <RTauElement R="9.9" Tau="1.0"/>
              </Branch>
            </ThermalModel>
          </Package>
        </SemiconductorLibrary>"""
        net = plecs(xml)
        self.assertEqual(net.r, (0.1, 0.4))
        self.assertEqual(net.tau, (1e-3, 2e-2))

    def test_foster_without_namespace(self) -> None:
        xml = """<SemiconductorLibrary><Package><ThermalModel>
        <Branch type="Foster"><RTauElement R="0.2" Tau="5e-4"/></Branch>
        </ThermalModel></Package></SemiconductorLibrary>"""
        net = plecs(xml)
        self.assertEqual(net.r, (0.2,))
        self.assertEqual(net.tau, (5e-4,))

    def test_cauer_any_element_and_case(self) -> None:
        xml = """<SemiconductorLibrary><Package><ThermalModel>
        <Branch type="Cauer">
          <RCElement r="0.5" c="1e-3"/>
          <Stage R="1.5" C="1e-2"/>
        </Branch>
        </ThermalModel></Package></SemiconductorLibrary>"""
        net = plecs(xml)
        self.assertAlmostEqual(net.total(), 2.0, places=9)
        self.assertEqual(len(net.r), 2)

    def test_untrusted_and_error_cases(self) -> None:
        # DOCTYPE refused before parsing.
        doctype_xml = '<!DOCTYPE foo [<!ENTITY xxe "bad">]><ThermalModel><Branch type="Foster"><RTauElement R="1" Tau="1"/></Branch></ThermalModel>'
        with self.assertRaises(ValueError):
            plecs(doctype_xml)
        # ENTITY refused before parsing.
        entity_xml = '<!ENTITY x "1"><ThermalModel/>'
        with self.assertRaises(ValueError):
            plecs(entity_xml)
        # Over 5 MB refused.
        huge = "<ThermalModel>" + (" " * (5 * 1024 * 1024 + 10)) + "</ThermalModel>"
        with self.assertRaises(ValueError):
            plecs(huge)
        # No thermal branch.
        with self.assertRaises(ValueError):
            plecs("<SemiconductorLibrary><Package><ThermalModel/></Package></SemiconductorLibrary>")
        # No elements.
        with self.assertRaises(ValueError):
            plecs('<ThermalModel><Branch type="Foster"/></ThermalModel>')
        # Unknown type.
        with self.assertRaises(ValueError):
            plecs('<ThermalModel><Branch type="Magic"><E R="1" Tau="1"/></Branch></ThermalModel>')
        # Bad number.
        with self.assertRaises(ValueError):
            plecs('<ThermalModel><Branch type="Foster"><E R="abc" Tau="1"/></Branch></ThermalModel>')
        # Bad XML.
        with self.assertRaises(ValueError):
            plecs("<ThermalModel><unclosed>")


if __name__ == "__main__":
    unittest.main()
