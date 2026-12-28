"""Tests for kispice.sim.spectrum and kispice.features.spectrum."""

from __future__ import annotations

import math
import unittest

from kispice.__main__ import parser
from kispice.expr import ExprError, Wave
from kispice.sim.spectrum import WINDOWS, _WINDOW_COEFFS, _estimate_shift, fft, spectrum, spectrum_csv


def _uneven_times(duration: float, base_n: int) -> list:
    """Return strictly increasing uneven time points covering [0, duration]."""
    out = [0.0]
    for i in range(1, base_n):
        u = i / base_n
        # Deterministic smooth jitter (never crosses neighbors).
        jitter = 0.25 * math.sin(13.7 * i) / base_n
        t = (u + jitter) * duration
        if t <= out[-1]:
            t = out[-1] + 0.1 * duration / base_n
        if t < duration:
            out.append(t)
    out.append(duration)
    return out


class SpectrumTest(unittest.TestCase):
    def test_fft_matches_dft_on_small_input(self) -> None:
        xs = [1.0, 2.0, -1.0, 0.5, 3.0, -2.0, 0.25, 1.5]
        got = fft(xs)
        n = len(xs)
        for k in range(n):
            exp = sum(xs[m] * complex(math.cos(-2 * math.pi * k * m / n), math.sin(-2 * math.pi * k * m / n)) for m in range(n))
            self.assertAlmostEqual(got[k].real, exp.real, places=10)
            self.assertAlmostEqual(got[k].imag, exp.imag, places=10)

    def test_two_tones_uneven_steps_and_flattop(self) -> None:
        duration = 0.02  # 20 cycles of 1 kHz, 60 cycles of 3 kHz
        times = _uneven_times(duration, 4800)
        ys = [1.0 * math.sin(2.0 * math.pi * 1000.0 * t) + 0.1 * math.sin(2.0 * math.pi * 3000.0 * t) for t in times]
        wave = Wave(times, ys, "time")
        for win, tol in (("hann", 0.01), ("blackman", 0.01), ("rect", 0.01), ("flattop", 0.002)):
            with self.subTest(window=win):
                res = spectrum(wave, window=win, points=4096)
                by_f = {round(p["f"], -1): p["value"] for p in res.peaks}
                self.assertIn(1000.0, by_f)
                self.assertIn(3000.0, by_f)
                self.assertAlmostEqual(by_f[1000.0], 1.0, delta=tol)
                self.assertAlmostEqual(by_f[3000.0], 0.1, delta=0.1 * tol)

    def test_flattop_off_bin_accuracy(self) -> None:
        duration = 0.02037  # non-integer number of cycles
        times = _uneven_times(duration, 2500)
        ys = [1.0 * math.sin(2.0 * math.pi * 1000.0 * t) for t in times]
        res = spectrum(Wave(times, ys, "time"), window="flattop", points=4096)
        self.assertAlmostEqual(res.peaks[0]["f"], 1000.0, delta=5.0)
        self.assertAlmostEqual(res.peaks[0]["value"], 1.0, delta=0.002)

    def test_square_wave_harmonics(self) -> None:
        f0 = 1000.0
        duration = 0.01  # 10 full periods
        times = [i * duration / 4096 for i in range(4097)]
        ys = [1.0 if math.sin(2.0 * math.pi * f0 * t) >= 0 else -1.0 for t in times]
        res = spectrum(Wave(times, ys, "time"), window="hann", points=4096)
        for k in (1, 3, 5):
            expected = 4.0 / (math.pi * k)
            match = min(res.peaks, key=lambda p: abs(p["f"] - k * f0))
            self.assertAlmostEqual(match["f"], k * f0, delta=5.0)
            self.assertLess(abs(match["value"] - expected) / expected, 0.02, "harmonic %d" % k)

    def test_dc_value_not_doubled_and_does_not_leak(self) -> None:
        duration = 0.01
        times = _uneven_times(duration, 1000)
        ys = [2.0 + 1.0 * math.sin(2.0 * math.pi * 1000.0 * t) for t in times]
        res = spectrum(Wave(times, ys, "time"), window="hann", points=2048)
        self.assertAlmostEqual(res.amplitudes[0].real, 2.0, delta=0.01)
        self.assertAlmostEqual(res.amplitudes[0].imag, 0.0, delta=1e-9)
        self.assertAlmostEqual(res.magnitudes[1], 0.0, delta=0.01)
        self.assertAlmostEqual(res.peaks[0]["f"], 1000.0, delta=2.0)
        self.assertAlmostEqual(res.peaks[0]["value"], 1.0, delta=0.01)

    def test_pure_dc(self) -> None:
        times = [i * 1e-4 for i in range(100)]
        ys = [2.0] * 100
        res = spectrum(Wave(times, ys, "time"), window="hann")
        self.assertAlmostEqual(res.amplitudes[0].real, 2.0, places=10)
        self.assertLess(max(res.magnitudes[1:]), 1e-12)

    def test_coarse_steps_note(self) -> None:
        # Put a strong signal near Nyquist (top tenth of band).
        n = 1024
        duration = 1.0
        times = [i * duration / n for i in range(n + 1)]
        ys = [math.sin(2.0 * math.pi * 490.0 * t) for t in times]
        res = spectrum(Wave(times, ys, "time"), window="hann", points=1024)
        self.assertTrue(any("1 %" in note or "coarse" in note for note in res.notes))

    def test_more_time_steps_than_points_note(self) -> None:
        times = [i * 1e-3 / 4096 for i in range(4097)]
        wave = Wave(times, [math.sin(2.0 * math.pi * 1.9e6 * t) for t in times], "time")
        notes = spectrum(wave, points=1024).notes
        self.assertEqual(len(notes), 1)
        self.assertIn("false peaks", notes[0])
        self.assertFalse(any("false peaks" in n for n in spectrum(wave).notes))
        fine = [i * 1e-9 for i in range(3000)]  # many short steps at one edge: the trace still has less steps than points
        times = fine + [fine[-1] + (i + 1) * 1e-6 for i in range(200)]
        notes = spectrum(Wave(times, [math.sin(2.0 * math.pi * 2e4 * t) for t in times], "time"), points=4096).notes
        self.assertFalse(any("false peaks" in n for n in notes))

    def test_errors(self) -> None:
        short = Wave([i * 1e-3 for i in range(10)], [0.0] * 10, "time")
        with self.assertRaises(ExprError):
            spectrum(short)
        ac = Wave([10.0 * (1.2 ** i) for i in range(30)], [1.0 + 0j] * 30, "frequency")
        with self.assertRaises(ExprError):
            spectrum(ac)
        good = Wave([i * 1e-4 for i in range(100)], [math.sin(2.0 * math.pi * 100.0 * i * 1e-4) for i in range(100)], "time")
        with self.assertRaises(ExprError):
            spectrum(good, low=-1.0, high=0.005)
        with self.assertRaises(ExprError):
            spectrum(good, low=0.0, high=1.0)
        with self.assertRaises(ExprError):
            spectrum(good, window="kaiser")
        with self.assertRaises(ExprError):
            spectrum(good, points=1000)

    def test_auto_points_and_csv_and_cli(self) -> None:
        times = [i * 1e-4 for i in range(200)]
        ys = [math.sin(2.0 * math.pi * 200.0 * t) for t in times]
        res = spectrum(Wave(times, ys, "time"), window="hann", points=0)
        self.assertEqual(len(res.frequencies), 513)  # 1024 / 2 + 1
        self.assertAlmostEqual(res.top, 0.5 / ((times[-1] - times[0]) / 1024), delta=1e-6)
        text = spectrum_csv([{"label": "V(out)", "x": res.frequencies[:4], "y": res.magnitudes[:4]}])
        self.assertIn("frequency,V(out)", text)
        self.assertNotIn("\r", text)
        self.assertEqual(WINDOWS, ("rect", "hann", "blackman", "flattop"))
        args = parser().parse_args(["spectrum", "proj", "V(/OUT)", "--tran", "10m", "--from", "1m", "--to", "9m", "--window", "flattop", "--csv", "out.csv", "--json"])
        self.assertEqual((args.work.__module__, args.expr, args.tran, args.low, args.high, args.window, args.csv, args.json),
                         ("kispice.features.spectrum", "V(/OUT)", "10m", "1m", "9m", "flattop", "out.csv", True))

    def test_exact_main_lobe_off_bin_peaks(self) -> None:
        n = 4096
        duration = 1.0
        times = [i * duration / n for i in range(n + 1)]
        for win, cycles_list, amp_tol in (
            ("hann", (10.0, 10.25, 10.5), 0.005),
            ("blackman", (10.0, 10.25, 10.5), 0.005),
            ("rect", (10.0, 10.25, 10.5), 0.02),
            ("rect", (50.0, 50.25, 50.5), 0.005),
        ):
            for cycles in cycles_list:
                with self.subTest(window=win, cycles=cycles):
                    ys = [math.sin(2.0 * math.pi * cycles * t) for t in times]
                    res = spectrum(Wave(times, ys, "time"), window=win, points=n)
                    peak = res.peaks[0]
                    tol = 0.005 if cycles == 10.0 else amp_tol
                    self.assertLess(abs(peak["value"] - 1.0), tol)
                    self.assertLess(abs(peak["f"] - cycles) / res.resolution, 0.05)

        # 10.5 periods of +-1 V square wave with Hann: fundamental is 4/pi = 1.273 V (not 1.321 V)
        sq = [1.0 if math.sin(2.0 * math.pi * 10.5 * t) >= 0 else -1.0 for t in times]
        res = spectrum(Wave(times, sq, "time"), window="hann", points=n)
        self.assertAlmostEqual(res.peaks[0]["value"], 4.0 / math.pi, delta=0.005)
        self.assertLess(abs(res.peaks[0]["f"] - 10.5) / res.resolution, 0.05)

        # Two lines of 1 V, 2 points apart: the peak between them is no line of 1.18 V.
        two = [math.sin(2.0 * math.pi * 10 * t) + math.sin(2.0 * math.pi * 12 * t) for t in times]
        res = spectrum(Wave(times, two, "time"), window="hann", points=n)
        self.assertLess(max(p["value"] for p in res.peaks), 1.01)

        # Out-of-range ratios clamp to 0 and 0.5
        self.assertEqual(_estimate_shift(_WINDOW_COEFFS["hann"], 0.1), 0.0)
        self.assertEqual(_estimate_shift(_WINDOW_COEFFS["hann"], 1.5), 0.5)

    def test_few_samples_per_cycle_note(self) -> None:
        duration = 0.05
        f0 = 1000.0
        # 16 samples/cycle (auto pacing): warns
        dt_auto = 1.0 / (16.0 * f0)
        times_auto = [i * dt_auto for i in range(int(round(duration / dt_auto)) + 1)]
        ys_auto = [math.sin(2.0 * math.pi * f0 * t) for t in times_auto]
        notes_auto = spectrum(Wave(times_auto, ys_auto, "time"), window="hann").notes
        self.assertTrue(
            any("Fewer than 32 transient samples per cycle of the strongest peak." in n for n in notes_auto),
            "expected <32 samples/cycle note, got %r" % (notes_auto,),
        )
        # 1 us step (1000 samples/cycle): stays silent
        dt_fine = 1e-6
        times_fine = [i * dt_fine for i in range(int(round(duration / dt_fine)) + 1)]
        ys_fine = [math.sin(2.0 * math.pi * f0 * t) for t in times_fine]
        notes_fine = spectrum(Wave(times_fine, ys_fine, "time"), window="hann").notes
        self.assertEqual(notes_fine, [])
        # 64 samples/cycle: stays silent
        dt_64 = 1.0 / (64.0 * f0)
        times_64 = [i * dt_64 for i in range(int(round(duration / dt_64)) + 1)]
        ys_64 = [math.sin(2.0 * math.pi * f0 * t) for t in times_64]
        notes_64 = spectrum(Wave(times_64, ys_64, "time"), window="hann").notes
        self.assertEqual(notes_64, [])


    def test_spectrum_cmd_requests_64_steps_per_period(self) -> None:
        import argparse
        import io
        from contextlib import redirect_stdout
        from unittest.mock import MagicMock, patch
        from kispice.features import spectrum as spec_feat

        captured = {}
        duration = 0.05
        f0 = 1000.0
        dt = 1.0 / (64.0 * f0)
        times = [i * dt for i in range(int(round(duration / dt)) + 1)]
        wave = Wave(times, [math.sin(2.0 * math.pi * f0 * t) for t in times], "time")
        fake_result = MagicMock(ok=True)
        fake_result.trace.return_value = wave
        fake_sim = MagicMock()

        def fake_run(project, analysis, exprs):
            captured["analysis"] = dict(analysis)
            return fake_result

        fake_sim.run.side_effect = fake_run
        args = argparse.Namespace(project="proj", expr="V(/OUT)", tran="50m", low=None, high=None, window="hann", csv="", json=True)
        with patch.object(spec_feat, "open_project", return_value=MagicMock()), patch.object(spec_feat, "Simulator", return_value=fake_sim):
            with redirect_stdout(io.StringIO()):
                spec_feat.spectrum_cmd(args)
        self.assertEqual(captured["analysis"].get("sine_steps"), 64)

        from kispice.ngspice.deck import Builder
        from kispice.bench import empty, normalize
        from kispice.kicad.design import Design
        design = Design(name="test", components={}, nets={"IN": [], "GND": []}, ground="GND", nodes={"IN": "in", "GND": "0"})
        bench = empty()
        bench["sources"] = [{"id": "SIG1", "type": "generator", "plus": "IN", "minus": "", "on": True,
                             "shape": "sine", "offset": 0, "amplitude": 1, "frequency": 1000, "delay": 0, "phase": 0}]
        bench = normalize(bench)
        deck_default = Builder(design, {}, bench).build({"type": "tran", "stop": 0.05, "start": 0.0, "step": None, "max_step": None, "uic": False})
        deck_64 = Builder(design, {}, bench).build({"type": "tran", "stop": 0.05, "start": 0.0, "step": None, "max_step": None, "uic": False, "sine_steps": 64})
        self.assertIn("6.25e-05", deck_default.commands[0])
        self.assertIn("1.5625e-05", deck_64.commands[0])


if __name__ == "__main__":
    unittest.main()
