"""Tests for cut(), find_rhythm(), and high-harmonic phasors in kispice.emi.spectrum."""

from __future__ import annotations

import math
import random
import unittest
from typing import List, Tuple

from kispice.emi import Rhythm, cut, find_other_frequencies, find_rhythm, phasors


def _sinc(x: float) -> float:
    if abs(x) < 1e-12:
        return 1.0
    return math.sin(math.pi * x) / (math.pi * x)


def _trapezoid_value(t: float, period: float, amp: float, duty: float, tr: float) -> float:
    """Periodic trapezoid: 0 -> amp in tr, flat, amp -> 0 in tr, half-height width duty * period."""
    w = duty * period
    u = t % period
    # Start rising edge at 0.
    if u < tr:
        return amp * (u / tr)
    if u < w:
        return amp
    if u < w + tr:
        return amp * (1.0 - (u - w) / tr)
    return 0.0


def _make_trapezoid(
    f0: float,
    duty: float,
    amp: float = 1.0,
    ramp_periods: int = 5,
    steady_periods: int = 12,
    tr_frac: float = 0.01,
    seed: int = 42,
    ring_amp: float = 0.0,
    ring_freq: float = 100e6,
) -> Tuple[List[float], List[float]]:
    """Generate an unevenly sampled trapezoid after a start-up amplitude ramp."""
    rng = random.Random(seed)
    period = 1.0 / f0
    tr = tr_frac * period
    w = duty * period
    total_periods = ramp_periods + steady_periods
    t_end = total_periods * period

    times_set = {0.0, t_end}
    # Add exact corner knots so the piecewise-linear waveform matches the exact trapezoid.
    for k in range(total_periods):
        base = k * period
        for dt in (0.0, tr, w, w + tr):
            if 0.0 <= base + dt <= t_end:
                times_set.add(base + dt)
    # Add seeded random interior samples (finer if ringing is present).
    n_rand = 1200 if ring_amp > 0.0 else 400
    for _ in range(n_rand):
        times_set.add(rng.random() * t_end)
    if ring_amp > 0.0:
        # Ensure fine sampling for 100 MHz ringing right after edges.
        ring_dt = 1.0 / (ring_freq * 8.0)
        for k in range(ramp_periods, total_periods):
            base = k * period
            for edge_t in (base + tr, base + w + tr):
                for m in range(1, 40):
                    ts = edge_t + m * ring_dt
                    if ts < base + period and ts < t_end:
                        times_set.add(ts)

    times = sorted(times_set)
    values: List[float] = []
    tau = 5.0 / ring_freq
    for t in times:
        scale = min(1.0, t / (ramp_periods * period)) if ramp_periods > 0 else 1.0
        val = scale * _trapezoid_value(t, period, amp, duty, tr)
        if ring_amp > 0.0:
            u = t % period
            if u >= tr:
                dt_r = u - tr
                val += scale * ring_amp * math.exp(-dt_r / tau) * math.sin(2.0 * math.pi * ring_freq * dt_r)
        values.append(val)
    return times, values


class TestCut(unittest.TestCase):
    def test_cut_interpolates_ends_exactly(self) -> None:
        times = [0.0, 1.0, 2.0, 3.0]
        values = [0.0, 2.0, 6.0, 6.0]
        tx, vy = cut(times, values, 0.5, 2.5)
        self.assertEqual(tx, [0.5, 1.0, 2.0, 2.5])
        self.assertEqual(vy, [1.0, 2.0, 6.0, 6.0])

    def test_cut_at_existing_knot_no_duplicate(self) -> None:
        times = [0.0, 1.0, 2.0, 3.0]
        values = [0.0, 2.0, 4.0, 6.0]
        tx, vy = cut(times, values, 1.0, 3.0)
        self.assertEqual(tx, [1.0, 2.0, 3.0])
        self.assertEqual(vy, [2.0, 4.0, 6.0])

    def test_cut_outside_range_empty(self) -> None:
        self.assertEqual(cut([1.0, 2.0], [3.0, 4.0], 3.0, 4.0), ([], []))
        self.assertEqual(cut([1.0, 2.0], [3.0, 4.0], 2.0, 1.0), ([], []))


class TestRhythm(unittest.TestCase):
    def test_r1_trapezoid_duties_seeded_uneven(self) -> None:
        # R1: 500 kHz, duty 0.05, 0.5, 0.95, 12 steady periods after 5-period ramp; f0 within 0.01 %.
        f_true = 500e3
        for duty, seed in ((0.05, 11), (0.5, 22), (0.95, 33)):
            times, vals = _make_trapezoid(f_true, duty, ramp_periods=5, steady_periods=12, seed=seed)
            r = find_rhythm(times, {"Q1.1": vals})
            self.assertIsInstance(r, Rhythm)
            err = abs(r.f0 - f_true) / f_true
            with self.subTest(duty=duty):
                self.assertLess(err, 1e-4, f"f0={r.f0}, err={err:.3e}")
                self.assertEqual(r.pin, "Q1.1")
                self.assertGreaterEqual(r.periods, 10)
                self.assertLess(r.drift, 0.01)
                self.assertEqual(r.others, ())

    def test_r2_ringing_strong_pin_clean_second_pin(self) -> None:
        # R2: 100 MHz ringing on strong pin and clean second pin; f0 within 0.1 %.
        f_true = 500e3
        times, clean = _make_trapezoid(f_true, 0.5, amp=0.5, ramp_periods=5, steady_periods=12, seed=7)
        ringing: List[float] = []
        period = 1.0 / f_true
        tr = 0.01 * period
        ring_freq = 100e6
        tau = 5.0 / ring_freq
        for t, v in zip(times, clean):
            u = t % period
            rv = 0.0
            if u >= tr:
                dt = u - tr
                rv = 1.2 * math.exp(-dt / tau) * math.sin(2.0 * math.pi * ring_freq * dt)
            ringing.append(4.0 * v + rv)
        r = find_rhythm(times, {"SW.1": ringing, "DRV.1": clean})
        err = abs(r.f0 - f_true) / f_true
        self.assertLess(err, 1e-3, f"f0={r.f0}, err={err:.3e}")

    def test_r3_interleaved_two_phases_picks_lower_frequency(self) -> None:
        # R3: two phases each 250 kHz, input pin 500 kHz and strongest -> f0 = 250 kHz.
        f_phase = 250e3
        period = 1.0 / f_phase
        n_periods = 10
        t_end = n_periods * period
        times_set = {0.0, t_end}
        pts_per_period = 80
        for i in range(n_periods * pts_per_period):
            times_set.add(i * t_end / (n_periods * pts_per_period))
        times = sorted(times_set)

        p1 = [1.0 if (t % period) < 0.4 * period else 0.0 for t in times]
        p2 = [1.0 if ((t + 0.5 * period) % period) < 0.4 * period else 0.0 for t in times]
        pin_in = [3.0 * (a + b) for a, b in zip(p1, p2)]  # 500 kHz and strongest

        r = find_rhythm(times, {"IN.1": pin_in, "L1.1": p1, "L2.1": p2})
        self.assertAlmostEqual(r.f0, f_phase, delta=0.005 * f_phase)
        self.assertEqual(r.others, ())

    def test_r4_no_steady_period_raises_exact_message(self) -> None:
        # R4: noise only, a single step, a DC current -> ValueError with exact text.
        msg = (
            "KiSpice finds no steady switching period in the currents. "
            "Give the switching frequency, or simulate longer."
        )
        rng = random.Random(123)
        t = [i * 1e-7 for i in range(400)]
        noise = [rng.gauss(0.0, 1.0) for _ in t]
        step = [0.0 if i < 200 else 1.0 for i in range(len(t))]
        dc = [2.5] * len(t)

        for name, cur in (("noise", {"A.1": noise}), ("step", {"A.1": step}), ("dc", {"A.1": dc}), ("short", {"A.1": [1.0]}), ("empty", {})):
            with self.subTest(name=name):
                ts = [0.0] if name == "short" else t
                with self.assertRaises(ValueError) as ctx:
                    find_rhythm(ts, cur)
                self.assertEqual(str(ctx.exception), msg)

    def test_r5_harmonic_60_matches_trapezoid_formula(self) -> None:
        # R5: harmonic 60 of R1 trapezoid with found f0 vs formula: within 1 %.
        f_true = 500e3
        duty = 0.23  # chosen so h=60 sits away from a sinc zero
        amp = 2.0
        tr_frac = 0.005
        h = 60
        times, vals = _make_trapezoid(f_true, duty, amp=amp, ramp_periods=5, steady_periods=12, tr_frac=tr_frac, seed=99)
        r = find_rhythm(times, {"Q1.1": vals})
        period = 1.0 / r.f0
        tw, vw = cut(times, vals, times[-1] - 10 * period, times[-1])
        got = abs(phasors(tw, vw, r.f0, [h]).amplitudes[h])
        # Exact formula: |I_h| = 2 * A * duty * |sinc(h * duty)| * |sinc(h * tr_frac)|.
        expected = 2.0 * amp * duty * abs(_sinc(h * duty)) * abs(_sinc(h * tr_frac))
        rel_err = abs(got - expected) / expected
        self.assertLess(rel_err, 0.01, f"got={got:.6g}, expected={expected:.6g}, err={rel_err:.4%}")

    def test_others_and_drift_reported(self) -> None:
        f1 = 500e3
        f2 = 330e3  # not a multiple or part of 500 kHz
        t_end = 20.0 / f1
        n = 1000
        times = [i * t_end / n for i in range(n + 1)]
        w1 = [math.sin(2.0 * math.pi * f1 * t) for t in times]
        w2 = [0.5 * math.sin(2.0 * math.pi * f2 * t) for t in times]
        # Ramp amplitude slightly to test drift.
        w1_ramp = [(0.8 + 0.2 * t / t_end) * v for t, v in zip(times, w1)]
        r = find_rhythm(times, {"A.1": w1_ramp, "B.1": w2})
        self.assertAlmostEqual(r.f0, f1, delta=0.01 * f1)
        self.assertEqual(len(r.others), 1)
        self.assertEqual(r.others[0][0], "B.1")
        self.assertAlmostEqual(r.others[0][1], f2, delta=0.02 * f2)
        self.assertGreater(r.drift, 0.005)

    def test_b1_burst_pause_trailing_and_internal(self) -> None:
        f_true = 500e3
        period = 1.0 / f_true
        pts_per_period = 40
        # Trailing pause: switches 10 cycles (0..20 us), then flat until 50 us.
        ts = [i * period / pts_per_period for i in range(pts_per_period * 25 + 1)]
        vals_end = [
            1.0 if (i <= pts_per_period * 10 and (i % pts_per_period) < pts_per_period // 2) else 0.0
            for i in range(len(ts))
        ]
        r_end = find_rhythm(ts, {"Q1.1": vals_end})
        self.assertAlmostEqual(r_end.f0, f_true, delta=0.01 * f_true)
        self.assertTrue(r_end.pause)
        self.assertLess(abs(r_end.end - 10.0 * period), period)
        self.assertLess(r_end.end, ts[-1] - 1.5 * period)

        # Internal pause: switches 0..6T, pauses 6T..14T, switches 14T..25T.
        vals_mid = [
            1.0 if ((i <= pts_per_period * 6 or i >= pts_per_period * 14) and (i % pts_per_period) < pts_per_period // 2) else 0.0
            for i in range(len(ts))
        ]
        r_mid = find_rhythm(ts, {"Q1.1": vals_mid})
        self.assertAlmostEqual(r_mid.f0, f_true, delta=0.01 * f_true)
        self.assertTrue(r_mid.pause)
        self.assertGreater(r_mid.end, 20.0 * period)

        # One pulse is missing (pulse skipping): the shortest pause.
        vals_skip = [0.0 if i // pts_per_period == 12 else (1.0 if (i % pts_per_period) < pts_per_period // 2 else 0.0) for i in range(len(ts))]
        self.assertTrue(find_rhythm(ts, {"Q1.1": vals_skip}).pause)

        # A converter that starts, stops from 3T to 9T and then runs is no burst.
        vals_start = [0.0 if 3 <= i // pts_per_period < 9 else (1.0 if (i % pts_per_period) < pts_per_period // 2 else 0.0) for i in range(len(ts))]
        self.assertIsNone(find_rhythm(ts, {"Q1.1": vals_start}).pause)

        # The current switches at 20 % of its level from 2T to 14T, below the thresholds: this is no pause.
        vals_low = [
            (0.2 if 2 <= i // pts_per_period < 14 else 1.0) if (i % pts_per_period) < pts_per_period // 2 else 0.0
            for i in range(len(ts))
        ]
        r_low = find_rhythm(ts, {"Q1.1": vals_low})
        self.assertAlmostEqual(r_low.f0, f_true, delta=0.01 * f_true)
        self.assertIsNone(r_low.pause)

    def test_a_long_pause_with_samples_only_at_the_edges(self) -> None:
        # ngspice takes long steps in a pause. No sample then shows that the current stays flat between two of them.
        period, size = 2e-6, {}
        for k in range(50):
            for part in (0.0, 0.01, 0.3, 0.31):  # 35 pulses of 1 A, 5 periods without a pulse, 10 pulses of 0.3 A
                size[(k + part) * period] = (1.0 if k < 35 else 0.0 if k < 40 else 0.3) if part in (0.01, 0.3) else 0.0
        for k in range(35, 40):
            for part in (0.0, 0.01, 0.3, 0.31):
                del size[(k + part) * period]
        size[100e-6] = 0.0
        ts = sorted(size)
        found = find_rhythm(ts, {"Q1.1": [size[t] for t in ts]})
        self.assertAlmostEqual(found.pause[0], 68e-6, delta=0.1e-6)
        self.assertAlmostEqual(found.pause[1], 80e-6, delta=0.1e-6)
        self.assertGreater(found.before, 3)

    def test_a_steady_burst_can_end_soon_after_a_pause(self) -> None:
        period = 2e-6
        for more in range(8):  # periods with switching after the last pause: 8 on, 4 off
            count = 12 * 4 + more
            ts = [i * period / 40 for i in range(40 * count + 1)]
            vs = [1.0 if (i // 40) % 12 < 8 and i % 40 < 12 else 0.0 for i in range(len(ts))]
            with self.subTest(more=more):
                found = find_rhythm(ts, {"Q1.1": vs})
                self.assertAlmostEqual(found.f0, 500e3, delta=1.0)
                self.assertIsNotNone(found.pause)
                self.assertGreaterEqual(found.periods, 3)

    def test_a_burst_with_another_first_period_can_be_cut_too(self) -> None:
        period = 2e-6
        for first in (1.08, 1.0, 0.9):  # length of the first period of each burst
            for more in range(1, 9):  # pulses after the last pause: 8 on, 4 off
                edges = [(12 * n + (k + first - 1.0 if k else 0.0)) * period for n in range(5) for k in range(8)][:32 + more]
                ts, vs = [], []
                for edge in edges:
                    ts += [edge, edge + 0.02e-6, edge + 0.6e-6, edge + 0.62e-6]
                    vs += [0.0, 1.0, 1.0, 0.0]
                with self.subTest(first=first, more=more):
                    found = find_rhythm(ts, {"Q1.1": vs})
                    self.assertAlmostEqual(found.f0, 500e3, delta=500.0)
                    self.assertIsNotNone(found.pause)

    def test_a_burst_with_another_current_gives_no_older_state(self) -> None:
        period = 2e-6
        for load, same in ((1.0, True), (1.02, True), (1.08, True), (0.92, True), (1.3, False), (0.7, False)):  # current of the last burst
            edges = [(12 * n + (k + 0.08 if k else 0.0)) * period for n in range(5) for k in range(8)][:36]  # 4 pulses after the last pause
            ts, vs = [], []
            for n, edge in enumerate(edges):
                high = load if n >= 32 else 1.0
                ts += [edge, edge + 0.02e-6, edge + 0.6e-6, edge + 0.62e-6]
                vs += [0.0, high, high, 0.0]
            with self.subTest(load=load):
                if same:
                    self.assertAlmostEqual(find_rhythm(ts, {"Q1.1": vs}).f0, 500e3, delta=500.0)
                else:
                    self.assertRaisesRegex(ValueError, "no steady switching period", find_rhythm, ts, {"Q1.1": vs})

    def test_an_unsteady_end_after_a_pause_gives_no_older_state(self) -> None:
        period = 2e-6
        shake = random.Random(1)
        shifts = [shake.random() - 0.5 for _ in range(60)]
        for name, wait in (
            ("steady", lambda i: period / 0.6),
            ("not regular", lambda i: period * (1.0 + 0.12 * shifts[i])),
            ("starts at half of the frequency", lambda i: period * (1.0 + math.exp(-i / 8.0))),
            ("slows down", lambda i: 2.5e-6 * (1.0 + 0.03 * i)),
        ):
            edges, t = [k * period for k in range(30)], 70e-6  # 500 kHz until 60 us, then a pause
            while t < 100e-6:
                edges.append(t)
                t += wait(len(edges) - 30)
            ts, vs = [], []
            for edge in edges:
                ts += [edge, edge + 0.02e-6, edge + 0.6e-6, edge + 0.62e-6]
                vs += [0.0, 1.0, 1.0, 0.0]
            with self.subTest(name):
                if name == "steady":
                    self.assertAlmostEqual(find_rhythm(ts, {"Q1.1": vs}).f0, 300e3, delta=300.0)
                else:
                    self.assertRaisesRegex(ValueError, "no steady switching period", find_rhythm, ts, {"Q1.1": vs})

    def test_b3_more_than_12_pins_and_longer_period_does_not_fit(self) -> None:
        f0 = 500e3
        t_end = 20.0 / f0
        n = 800
        times = [i * t_end / n for i in range(n + 1)]
        cur = {f"U{i}.1": [math.sin(2.0 * math.pi * f0 * t) for t in times] for i in range(1, 13)}
        # 13th pin at 330 kHz (10 % of strongest) and 14th pin at 250 kHz (longer period).
        cur["U13.1"] = [0.1 * math.sin(2.0 * math.pi * 330e3 * t) for t in times]
        cur["U14.1"] = [0.1 * math.sin(2.0 * math.pi * 250e3 * t) for t in times]
        r = find_rhythm(times, cur)
        self.assertAlmostEqual(r.f0, f0, delta=0.01 * f0)
        by_pin = dict(r.others)
        self.assertIn("U13.1", by_pin)
        self.assertIn("U14.1", by_pin)
        self.assertAlmostEqual(by_pin["U13.1"], 330e3, delta=0.02 * 330e3)
        self.assertAlmostEqual(by_pin["U14.1"], 250e3, delta=0.02 * 250e3)

    def test_b3_find_other_frequencies_exact_rule(self) -> None:
        f0 = 500e3
        t_end = 20.0 / f0
        n = 1200
        times = [i * t_end / n for i in range(n + 1)]
        cur = {f"U{i}.1": [math.sin(2.0 * math.pi * f0 * t) for t in times] for i in range(1, 13)}
        cur["H2.1"] = [0.05 * math.sin(2.0 * math.pi * 1000e3 * t) for t in times]  # k=2, fits
        cur["OFF.1"] = [0.05 * math.sin(2.0 * math.pi * 1015e3 * t) for t in times]  # |2.03 - 2| = 0.03 > 0.02
        cur["SUB.1"] = [0.05 * math.sin(2.0 * math.pi * 250e3 * t) for t in times]   # longer period: does not fit
        others = dict(find_other_frequencies(times, cur, f0))
        self.assertNotIn("H2.1", others)
        self.assertIn("OFF.1", others)
        self.assertIn("SUB.1", others)


if __name__ == "__main__":
    unittest.main()
