"""Tests for kispice.emi.loops hot-loop extraction from simulated currents."""

from __future__ import annotations

import bisect
import math
import time
import unittest
from typing import Dict, List, Mapping, Sequence, Tuple
from unittest import mock

from kispice.emi import Edge, Loop, LoopReport, find_edges, find_loops
from kispice.emi import loops
from kispice.emi.loops import _RINGING_NOTE


def _smooth_step(t: float, t_center: float, edge_time: float) -> float:
    """Linear ramp from 0 to 1 centered at t_center over edge_time."""
    half = 0.5 * edge_time
    if t <= t_center - half:
        return 0.0
    if t >= t_center + half:
        return 1.0
    return (t - (t_center - half)) / edge_time


def _buck_waveforms(
    periods: int = 5,
    freq: float = 500e3,
    duty: float = 0.4,
    i_min: float = 1.5,
    i_max: float = 2.5,
    edge_time: float = 10e-9,
    samples_per_edge: int = 10,
    samples_flat: int = 40,
    cap_shares: Tuple[float, ...] = (1.0,),
    diode_spike: Tuple[float, float] = (0.0, 0.0),
    uneven: bool = False,
) -> Tuple[List[float], Dict[str, List[float]], Dict[str, str], Dict[str, str]]:
    """Build piecewise-linear buck waveforms with exact KCL at every time point.

    Returns (times, currents, nets, parts).
    If cap_shares has length > 1, creates C1, C2, ... sharing the input step.
    If diode_spike = (amp, width), adds a triangular spike on D1/Q1/C1 right after turn-off.
    """
    period = 1.0 / freq
    t_on_dur = duty * period
    t_off_dur = (1.0 - duty) * period
    i_avg = 0.5 * (i_min + i_max)
    spike_amp, spike_w = diode_spike

    # Build time grid covering all edges cleanly.
    t_set = set()
    t_end = periods * period
    t_set.add(0.0)
    t_set.add(t_end)
    for k in range(periods):
        t0 = k * period
        t_off = t0 + t_on_dur
        # Edge centers kept strictly inside (0, t_end).
        centers = [t_off]
        if k > 0:
            centers.append(t0)
        for tc in centers:
            if uneven:
                step = 1e-12
                # Include 1 ps spacing across the transition and 100 ns outside.
                n_half = int(round(0.5 * edge_time / 1e-9))
                for m in range(-n_half, n_half + 1):
                    t_base = tc + m * 1e-9
                    for p in (-step, 0.0, step):
                        val = t_base + p
                        if 0.0 <= val <= t_end:
                            t_set.add(val)
            else:
                for m in range(samples_per_edge + 1):
                    val = tc - 0.5 * edge_time + edge_time * (m / samples_per_edge)
                    if 0.0 <= val <= t_end:
                        t_set.add(val)
            if spike_amp != 0.0 and spike_w > 0.0 and tc == t_off:
                for frac in (0.0, 0.5, 1.0):
                    val = tc + 0.5 * edge_time + frac * spike_w
                    if 0.0 <= val <= t_end:
                        t_set.add(val)
        if uneven:
            t_cur = t0 + 100e-9
            while t_cur < t0 + period:
                t_set.add(t_cur)
                t_cur += 100e-9
        else:
            for m in range(samples_flat):
                t_set.add(t0 + period * (m / samples_flat))

    times = sorted(t_set)

    # Pin maps.
    nets: Dict[str, str] = {}
    parts: Dict[str, str] = {}
    currents: Dict[str, List[float]] = {}

    def add_two_pin(name: str, net1: str, net2: str) -> None:
        p1, p2 = f"{name}.1", f"{name}.2"
        nets[p1], nets[p2] = net1, net2
        parts[p1], parts[p2] = name, name
        currents[p1] = []
        currents[p2] = []

    add_two_pin("VS", "VIN_SRC", "GND")
    add_two_pin("RS", "VIN_SRC", "VIN")
    for idx in range(len(cap_shares)):
        add_two_pin(f"C{idx + 1}", "VIN", "GND")
    add_two_pin("Q1", "VIN", "SW")
    add_two_pin("D1", "GND", "SW")
    add_two_pin("L1", "SW", "VOUT")
    add_two_pin("Cout", "VOUT", "GND")
    add_two_pin("RL", "VOUT", "GND")

    for t in times:
        k = int(math.floor(t / period))
        if k >= periods:
            k = periods - 1
        tau = t - k * period

        # Inductor current: exact triangle between i_min and i_max.
        if tau <= t_on_dur:
            i_l = i_min + (i_max - i_min) * (tau / t_on_dur)
        else:
            i_l = i_max - (i_max - i_min) * ((tau - t_on_dur) / t_off_dur)

        # Switch factor s in [0, 1]: 1 when Q1 conducts, 0 when D1 conducts.
        if k == 0 and tau < 0.5 * t_on_dur:
            s = 1.0
        elif tau < 0.5 * t_on_dur:
            s = _smooth_step(tau, 0.0, edge_time)
        elif tau < t_on_dur + 0.5 * t_off_dur:
            s = 1.0 - _smooth_step(tau, t_on_dur, edge_time)
        elif k < periods - 1:
            s = _smooth_step(tau, period, edge_time)
        else:
            s = 0.0

        # Reverse recovery spike on D1/Q1 right after turn-off edge.
        i_rr = 0.0
        if spike_amp != 0.0 and spike_w > 0.0:
            t_sp0 = t_on_dur + 0.5 * edge_time
            t_sp1 = t_sp0 + spike_w
            if t_sp0 <= tau <= t_sp1:
                half_w = 0.5 * spike_w
                i_rr = spike_amp * (1.0 - abs((tau - (t_sp0 + half_w)) / half_w))

        i_q = s * i_l + i_rr
        i_d = (1.0 - s) * i_l - i_rr
        # Ideal source carries DC average current i_src = duty * i_avg.
        i_src = duty * i_avg
        i_c_total = i_q - i_src
        i_cout = i_l - i_avg

        # Positive current is INTO the part at each pin.
        currents["VS.1"].append(-i_src)
        currents["VS.2"].append(i_src)
        currents["RS.1"].append(i_src)
        currents["RS.2"].append(-i_src)
        for idx, share in enumerate(cap_shares):
            ic = share * i_c_total
            currents[f"C{idx + 1}.1"].append(-ic)
            currents[f"C{idx + 1}.2"].append(ic)
        currents["Q1.1"].append(i_q)
        currents["Q1.2"].append(-i_q)
        currents["D1.1"].append(i_d)
        currents["D1.2"].append(-i_d)
        currents["L1.1"].append(i_l)
        currents["L1.2"].append(-i_l)
        currents["Cout.1"].append(i_cout)
        currents["Cout.2"].append(-i_cout)
        currents["RL.1"].append(i_avg)
        currents["RL.2"].append(-i_avg)

    return times, currents, nets, parts


def _in_series(currents: Dict[str, List[float]], nets: Dict[str, str], parts: Dict[str, str], pin: str, name: str) -> None:
    """Put the part `name` between a pin and its net."""
    net, nets[pin] = nets[pin], name + "_N"
    nets.update({name + ".1": net, name + ".2": nets[pin]})
    parts.update({name + ".1": name, name + ".2": name})
    currents.update({name + ".1": list(currents[pin]), name + ".2": [-v for v in currents[pin]]})


def _sum_loop_pin_flows(loops: Sequence[Loop], active_pins: Sequence[str]) -> Dict[str, float]:
    """Reconstruct net pin step currents from a single edge's decomposed loops."""
    out = {p: 0.0 for p in active_pins}
    for lp in loops:
        for pin_in, pin_out in lp.pins:
            out[pin_in] += lp.step
            out[pin_out] -= lp.step
    return out


def _value(times: Sequence[float], vals: Sequence[float], t: float) -> float:
    j = min(max(bisect.bisect_right(times, t) - 1, 0), len(times) - 2)
    return vals[j] + (vals[j + 1] - vals[j]) * (t - times[j]) / (times[j + 1] - times[j])


def _pulses(shape: Sequence[Tuple[float, float]], periods: int, period: float = 1e-6, between: int = 4) -> Tuple[List[float], Dict[str, List[float]], Dict[str, str], Dict[str, str]]:
    """Return a current through the parts A and B, from the corners (time, value) of one period."""
    times: List[float] = []
    vals: List[float] = []
    for k in range(periods):
        for (t0, v0), (t1, v1) in zip(shape, list(shape[1:]) + [(period, shape[0][1])]):
            for j in range(between):
                times.append(k * period + t0 + (t1 - t0) * j / between)
                vals.append(v0 + (v1 - v0) * j / between)
    times.append(periods * period)
    vals.append(shape[0][1])
    back = [-v for v in vals]
    return times, {"A.1": vals, "A.2": back, "B.1": list(back), "B.2": list(vals)}, {"A.1": "x", "B.1": "x", "A.2": "y", "B.2": "y"}, {"A.1": "A", "A.2": "A", "B.1": "B", "B.2": "B"}


def _sampled(times: Sequence[float], vals: Sequence[float], at: Sequence[float]) -> List[float]:
    """Return a piecewise-linear waveform at other times."""
    out: List[float] = []
    for t in at:
        k = min(max(bisect.bisect_right(times, t) - 1, 0), len(times) - 2)
        out.append(vals[k] + (vals[k + 1] - vals[k]) * min((t - times[k]) / (times[k + 1] - times[k]), 1.0))
    return out


def _corners(switch: Sequence[Tuple[float, float]], diode: Sequence[Tuple[float, float]], period: float, periods: int, wiring: bool = False) -> Tuple[List[float], Dict[str, List[float]], Dict[str, str], Dict[str, str]]:
    """Return the waves of a buck converter from the corners (time, value) of its switch and its diode. wiring: the switch has the inductor LW in series."""
    spots = sorted({a + (b - a) * j / 8 for wave in (switch, diode) for (a, _), (b, _) in zip(wave, wave[1:]) for j in range(8)})
    times = [k * period + t for k in range(periods) for t in spots] + [periods * period]

    def wave(corners: Sequence[Tuple[float, float]]) -> List[float]:
        once = [_value([t for t, _ in corners], [v for _, v in corners], t) for t in spots]
        return once * periods + [corners[-1][1]]

    i_q, i_d = wave(switch), wave(diode)
    i_l = [a + b for a, b in zip(i_q, i_d)]
    mean = sum(0.5 * (i_l[i] + i_l[i + 1]) * (times[i + 1] - times[i]) for i in range(len(times) - 1)) / times[-1]
    currents: Dict[str, List[float]] = {}
    nets: Dict[str, str] = {}
    for name, net1, net2, vals in (
        ("C1", "GND", "VIN", i_q), ("Q1", "DRAIN" if wiring else "VIN", "SW", i_q), ("D1", "GND", "SW", i_d), ("L1", "SW", "VOUT", i_l),
        ("Cout", "VOUT", "GND", [v - mean for v in i_l]), ("RL", "VOUT", "GND", [mean] * len(times)),
    ) + ((("LW", "VIN", "DRAIN", i_q),) if wiring else ()):
        nets[name + ".1"], nets[name + ".2"] = net1, net2
        currents[name + ".1"], currents[name + ".2"] = list(vals), [-v for v in vals]
    return times, currents, nets, {pin: pin.split(".")[0] for pin in nets}


class TestLoops(unittest.TestCase):
    def test_ideal_buck(self) -> None:
        times, currents, nets, parts = _buck_waveforms(
            periods=5,
            freq=500e3,
            duty=0.4,
            i_min=1.5,
            i_max=2.5,
            edge_time=10e-9,
        )
        report = find_loops(times, currents, nets, parts)
        self.assertGreaterEqual(len(report.loops), 1)
        first = report.loops[0]
        # At turn-off (2.5 A > 1.5 A) step current flows C1 -> D1 -> Q1 via GND, SW, VIN.
        self.assertEqual(set(first.parts), {"C1", "Q1", "D1"})
        self.assertEqual(set(first.nets), {"VIN", "SW", "GND"})
        self.assertEqual(first.parts[0], "C1")

        # Hand calculation: step at turn-on = 1.5 A, turn-off = 2.5 A -> max = 2.5 A.
        expected_step = 2.5
        self.assertAlmostEqual(first.step, expected_step, delta=0.02 * expected_step)

        # Hand calculation: linear 10 ns edge -> 10% to 90% rise = 0.8 * 10 ns = 8 ns.
        expected_rise = 0.8 * 10e-9
        self.assertAlmostEqual(first.rise, expected_rise, delta=0.20 * expected_rise)
        self.assertAlmostEqual(first.share, 1.0, delta=0.02)

        # L1, Cout, RL must appear in no loop above 10%.
        for lp in report.loops:
            for quiet in ("L1", "Cout", "RL"):
                self.assertNotIn(quiet, lp.parts)

        # Verify nets[i] joins parts[i] and parts[i + 1] via the recorded pins.
        for i, p_name in enumerate(first.parts):
            pin_in, pin_out = first.pins[i]
            self.assertEqual(parts[pin_in], p_name)
            self.assertEqual(parts[pin_out], p_name)
            self.assertEqual(nets[pin_out], first.nets[i])
            next_pin_in = first.pins[(i + 1) % len(first.parts)][0]
            self.assertEqual(nets[next_pin_in], first.nets[i])

    def test_boost_and_half_bridge(self) -> None:
        # Boost: L1(VIN, SW), Q1(SW, GND), D1(SW, VOUT), Cout(VOUT, GND), RL(VOUT, GND).
        period = 2e-6
        duty = 0.5
        edge = 10e-9
        i_avg = 2.0
        periods = 4
        times: List[float] = []
        for k in range(periods):
            t0 = k * period
            for m in range(25):
                times.append(t0 + period * m / 25)
            for tc in (t0 + duty * period, t0 + period):
                if tc < periods * period:
                    for m in range(11):
                        times.append(tc - 0.5 * edge + edge * m / 10)
        times = sorted(set(t for t in times if 0.0 <= t <= periods * period))

        nets = {
            "L1.1": "VIN", "L1.2": "SW",
            "Q1.1": "SW", "Q1.2": "GND",
            "D1.1": "SW", "D1.2": "VOUT",
            "Cout.1": "VOUT", "Cout.2": "GND",
            "RL.1": "VOUT", "RL.2": "GND",
            "VS.1": "VIN", "VS.2": "GND",
        }
        parts = {p: p.split(".")[0] for p in nets}
        cur: Dict[str, List[float]] = {p: [] for p in nets}
        i_load = (1.0 - duty) * i_avg
        for t in times:
            k = min(int(t // period), periods - 1)
            tau = t - k * period
            s = 1.0 - _smooth_step(tau, duty * period, edge)
            if k < periods - 1 and tau > period - edge:
                s = _smooth_step(tau, period, edge)
            i_q = s * i_avg
            i_d = (1.0 - s) * i_avg
            i_c = i_d - i_load
            cur["L1.1"].append(i_avg); cur["L1.2"].append(-i_avg)
            cur["VS.1"].append(-i_avg); cur["VS.2"].append(i_avg)
            cur["Q1.1"].append(i_q); cur["Q1.2"].append(-i_q)
            cur["D1.1"].append(i_d); cur["D1.2"].append(-i_d)
            cur["Cout.1"].append(i_c); cur["Cout.2"].append(-i_c)
            cur["RL.1"].append(i_load); cur["RL.2"].append(-i_load)

        rep = find_loops(times, cur, nets, parts)
        self.assertGreaterEqual(len(rep.loops), 1)
        self.assertEqual(set(rep.loops[0].parts), {"Q1", "D1", "Cout"})
        self.assertAlmostEqual(rep.loops[0].step, i_avg, delta=0.05 * i_avg)

        # Half bridge: Q1(VBUS, SW), Q2(SW, GND), Cbus(VBUS, GND), L1(SW, VOUT), RL(VOUT, GND).
        hb_nets = {
            "Cbus.1": "VBUS", "Cbus.2": "GND",
            "Q1.1": "VBUS", "Q1.2": "SW",
            "Q2.1": "SW", "Q2.2": "GND",
            "L1.1": "SW", "L1.2": "VOUT",
            "RL.1": "VOUT", "RL.2": "GND",
        }
        hb_parts = {p: p.split(".")[0] for p in hb_nets}
        hb_cur: Dict[str, List[float]] = {p: [] for p in hb_nets}
        i_out = 3.0
        for t in times:
            k = min(int(t // period), periods - 1)
            tau = t - k * period
            s = 1.0 - _smooth_step(tau, duty * period, edge)
            if k < periods - 1 and tau > period - edge:
                s = _smooth_step(tau, period, edge)
            i_q1 = s * i_out
            i_q2 = (1.0 - s) * i_out
            hb_cur["Cbus.1"].append(-i_q1); hb_cur["Cbus.2"].append(i_q1)
            hb_cur["Q1.1"].append(i_q1); hb_cur["Q1.2"].append(-i_q1)
            hb_cur["Q2.1"].append(-i_q2); hb_cur["Q2.2"].append(i_q2)
            hb_cur["L1.1"].append(i_out); hb_cur["L1.2"].append(-i_out)
            hb_cur["RL.1"].append(i_out); hb_cur["RL.2"].append(-i_out)

        hb_rep = find_loops(times, hb_cur, hb_nets, hb_parts)
        self.assertGreaterEqual(len(hb_rep.loops), 1)
        self.assertEqual(set(hb_rep.loops[0].parts), {"Cbus", "Q1", "Q2"})
        self.assertAlmostEqual(hb_rep.loops[0].step, i_out, delta=0.05 * i_out)

    def test_parallel_input_caps_80_20(self) -> None:
        times, currents, nets, parts = _buck_waveforms(cap_shares=(0.8, 0.2))
        rep = find_loops(times, currents, nets, parts)
        self.assertEqual(len(rep.loops), 2)
        by_cap = {("C1" if "C1" in lp.parts else "C2"): lp for lp in rep.loops}
        self.assertEqual(set(by_cap), {"C1", "C2"})
        # Hand calculation: 0.8 * 2.5 = 2.0 A, 0.2 * 2.5 = 0.5 A.
        self.assertAlmostEqual(by_cap["C1"].share, 0.8, delta=0.02)
        self.assertAlmostEqual(by_cap["C2"].share, 0.2, delta=0.02)
        self.assertAlmostEqual(by_cap["C1"].step, 2.0, delta=0.05)
        self.assertAlmostEqual(by_cap["C2"].step, 0.5, delta=0.05)

    def test_four_switch_buck_boost_two_phases(self) -> None:
        period = 4e-6
        edge = 10e-9
        periods = 4
        times: List[float] = []
        for k in range(periods):
            t0 = k * period
            for m in range(40):
                times.append(t0 + period * m / 40)
            for tc in (t0 + 0.5e-6, t0 + 1.5e-6, t0 + 2.5e-6, t0 + 3.5e-6):
                for m in range(11):
                    times.append(tc - 0.5 * edge + edge * m / 10)
        times = sorted(set(t for t in times if 0.0 <= t <= periods * period))

        nets = {
            "Cin.1": "VIN", "Cin.2": "GND",
            "Q1.1": "VIN", "Q1.2": "SW1",
            "Q2.1": "SW1", "Q2.2": "GND",
            "L1.1": "SW1", "L1.2": "SW2",
            "Q3.1": "SW2", "Q3.2": "GND",
            "Q4.1": "SW2", "Q4.2": "VOUT",
            "Cout.1": "VOUT", "Cout.2": "GND",
        }
        parts = {p: p.split(".")[0] for p in nets}
        cur: Dict[str, List[float]] = {p: [] for p in nets}
        i_in_l = 2.0
        i_out_l = 2.0
        for t in times:
            k = min(int(t // period), periods - 1)
            tau = t - k * period
            # Phase A (input half-bridge) switches at 0.5 us and 1.5 us.
            sa = _smooth_step(tau, 0.5e-6, edge) * (1.0 - _smooth_step(tau, 1.5e-6, edge))
            # Phase B (output half-bridge) switches at 2.5 us and 3.5 us.
            sb = _smooth_step(tau, 2.5e-6, edge) * (1.0 - _smooth_step(tau, 3.5e-6, edge))
            i_q1 = sa * i_in_l
            i_q2 = (1.0 - sa) * i_in_l
            i_q3 = sb * i_out_l
            i_q4 = (1.0 - sb) * i_out_l
            cur["Cin.1"].append(-i_q1); cur["Cin.2"].append(i_q1)
            cur["Q1.1"].append(i_q1); cur["Q1.2"].append(-i_q1)
            cur["Q2.1"].append(-i_q2); cur["Q2.2"].append(i_q2)
            cur["L1.1"].append(i_in_l); cur["L1.2"].append(-i_out_l)
            cur["Q3.1"].append(i_q3); cur["Q3.2"].append(-i_q3)
            cur["Q4.1"].append(i_q4); cur["Q4.2"].append(-i_q4)
            cur["Cout.1"].append(i_q4); cur["Cout.2"].append(-i_q4)

        rep = find_loops(times, cur, nets, parts)
        self.assertEqual(len(rep.loops), 2)
        loop_sets = {frozenset(lp.parts) for lp in rep.loops}
        self.assertEqual(loop_sets, {frozenset({"Cin", "Q1", "Q2"}), frozenset({"Cout", "Q3", "Q4"})})

    def test_sine_wave_has_no_edges_or_loops(self) -> None:
        freq = 1e3
        n = 1000
        times = [4.0 / freq * i / (n - 1) for i in range(n)]
        vals = [2.0 * math.sin(2.0 * math.pi * freq * t) for t in times]
        currents = {
            "V1.1": [-v for v in vals], "V1.2": list(vals),
            "R1.1": list(vals), "R1.2": [-v for v in vals],
        }
        nets = {"V1.1": "A", "V1.2": "GND", "R1.1": "A", "R1.2": "GND"}
        parts = {"V1.1": "V1", "V1.2": "V1", "R1.1": "R1", "R1.2": "R1"}
        rep = find_loops(times, currents, nets, parts)
        self.assertEqual(rep.edges, [])
        self.assertEqual(rep.loops, [])
        self.assertTrue(len(rep.notes) > 0)

    def test_diode_reverse_recovery_spike(self) -> None:
        times, currents, nets, parts = _buck_waveforms(
            periods=5,
            freq=500e3,
            duty=0.4,
            i_min=1.5,
            i_max=2.5,
            edge_time=10e-9,
            diode_spike=(5.0, 5e-9),
        )
        rep = find_loops(times, currents, nets, parts)
        self.assertGreaterEqual(len(rep.loops), 1)
        # Hand calculation: true step stays 2.5 A despite 5 A, 5 ns reverse recovery spike.
        self.assertEqual(set(rep.loops[0].parts), {"C1", "Q1", "D1"})
        self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.05 * 2.5)

    def test_a_diode_that_snaps_off(self) -> None:
        """As in a run of ngspice: 4.5 A of reverse recovery in 5 ns, then 3 A come back in 50 ps. The step is 1 A. The 50 ps are no edge."""
        rep = find_loops(*_pulses([(0.0, 0.0), (5e-9, 4.5), (5.05e-9, 1.5), (8e-9, 1.0), (0.4e-6, 1.0), (0.41e-6, 0.0)], 20))
        self.assertEqual([lp.parts for lp in rep.loops], [("A", "B")])
        self.assertEqual(len(rep.edges), 39)
        self.assertAlmostEqual(rep.loops[0].step, 1.0, delta=0.05)
        self.assertGreater(min(e.rise for e in rep.edges), 0.5e-9)

    def test_ringing_current_keeps_the_sum_and_the_loop(self) -> None:
        """A ringing after each edge, up to 4 A. The steps are 1.5 A and 2.5 A."""
        for amps, ring_freq, decay, count in ((1.0, 30e6, 60e-9, 9), (4.0, 30e6, 60e-9, 9), (1.0, 60e6, 60e-9, 9), (4.0, 60e6, 60e-9, 0), (4.0, 100e6, 40e-9, 9), (4.0, 250e6, 20e-9, 9)):
            with self.subTest(amps=amps, ring_freq=ring_freq):
                period = 1.0 / 2e6
                times, currents, nets, parts = _buck_waveforms(periods=5, freq=2e6, edge_time=2e-9, samples_flat=800, cap_shares=(0.8, 0.2))
                for i, t in enumerate(times):
                    if t < 0.4 * period:
                        continue
                    tau = t % period
                    since = tau - 0.4 * period if tau > 0.4 * period else tau
                    ring = amps * math.exp(-since / decay) * math.sin(2.0 * math.pi * ring_freq * since)
                    for part, share, first in (("C1", -0.8, 1), ("C2", -0.2, 1), ("Q1", 1.0, 1), ("D1", 1.0, 2)):
                        currents["%s.%d" % (part, first)][i] += share * ring
                        currents["%s.%d" % (part, 3 - first)][i] -= share * ring
                rep = find_loops(times, currents, nets, parts)
                self.assertEqual(rep.notes, [_RINGING_NOTE] if amps > 1.0 else rep.notes)
                if count:  # a strong ringing with a slow decay counts as some edges more
                    self.assertEqual(len(rep.edges), count)
                for edge in rep.edges:
                    for net in set(nets.values()):
                        self.assertAlmostEqual(sum(edge.steps[p] for p in nets if nets[p] == net), 0.0, delta=1e-6)
                    self.assertGreater(edge.rise, 0.0)
                    self.assertAlmostEqual(edge.steps["C1.1"] / edge.steps["C2.1"], 4.0, delta=0.01)
                self.assertEqual([set(lp.parts) for lp in rep.loops], [{"C1", "Q1", "D1"}, {"C2", "Q1", "D1"}])
                self.assertAlmostEqual(rep.loops[0].step / rep.loops[1].step, 4.0, delta=0.8)  # the step of the inductor current goes through one of them
                if amps == 1.0:
                    self.assertAlmostEqual(rep.loops[0].step, 2.0, delta=0.1)
                    self.assertAlmostEqual(rep.loops[0].rise, 1.6e-9, delta=0.3e-9)

    def test_a_slow_edge_keeps_its_step_and_rise_time(self) -> None:
        for edge_time in (10e-9, 50e-9, 100e-9):
            with self.subTest(edge_time=edge_time):
                loop = find_loops(*_buck_waveforms(periods=5, edge_time=edge_time)).loops[0]
                self.assertEqual(set(loop.parts), {"C1", "Q1", "D1"})
                self.assertAlmostEqual(loop.step, 2.5, delta=0.25)
                self.assertAlmostEqual(loop.rise, 0.8 * edge_time, delta=0.1 * edge_time)

    def test_long_runs_keep_the_step(self) -> None:
        for periods in (100, 200, 1000):
            with self.subTest(periods=periods):
                rep = find_loops(*_buck_waveforms(periods=periods))
                self.assertEqual([set(lp.parts) for lp in rep.loops], [{"C1", "Q1", "D1"}])
                self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.05)
                self.assertAlmostEqual(rep.loops[0].rise, 8e-9, delta=0.4e-9)
                self.assertEqual(rep.loops[0].count, 40)

    def test_short_pulses_and_slow_edges(self) -> None:
        """A 1 A trapezoid, period 1 us: the edges take up to a tenth of the period, and the pulse is short in long runs."""
        for edge, on, periods in ((5e-9, 0.1e-6, 20), (5e-9, 0.1e-6, 1000), (5e-9, 0.1e-6, 3000), (50e-9, 0.5e-6, 4), (80e-9, 0.5e-6, 4), (100e-9, 0.5e-6, 20)):
            with self.subTest(edge=edge, periods=periods):
                rep = find_loops(*_pulses([(0.0, 0.0), (edge, 1.0), (on, 1.0), (on + edge, 0.0)], periods))
                self.assertEqual([lp.parts for lp in rep.loops], [("A", "B")])
                self.assertAlmostEqual(rep.loops[0].step, 1.0, delta=0.02)
                self.assertAlmostEqual(rep.loops[0].rise, 0.8 * edge, delta=0.08 * edge)
                self.assertTrue(all(e.clear for e in rep.edges))

    def test_a_current_without_edges_gives_no_step(self) -> None:
        shapes = {
            "edges of 0.2 periods": [(0.0, 0.0), (0.2e-6, 1.0), (0.5e-6, 1.0), (0.7e-6, 0.0)],
            "edges of 0.3 periods": [(0.0, 0.0), (0.3e-6, 1.0), (0.5e-6, 1.0), (0.8e-6, 0.0)],
            "triangle": [(0.0, 0.0), (0.5e-6, 1.0)],
            "rectified sine": [(i * 5e-9, max(0.0, math.sin(2.0 * math.pi * i / 200))) for i in range(200)],
        }
        for name, shape in shapes.items():
            for periods in (4, 50):
                with self.subTest(name=name, periods=periods):
                    rep = find_loops(*_pulses(shape, periods))
                    self.assertEqual((rep.loops, rep.edges, rep.notes), ([], [], ["No switching edges found."]))

    def test_short_and_long_duty_cycles(self) -> None:
        """The pulse (or the pause) is 3 edges long or a thirtieth of the period. Before, one long window for all edges hid this pulse, and the loop of the inductor came first."""
        for duty, edge_time, periods in ((0.03, 20e-9, 20), (0.97, 20e-9, 20), (0.97, 20e-9, 300), (0.015, 10e-9, 50)):
            with self.subTest(duty=duty, edge_time=edge_time, periods=periods):
                rep = find_loops(*_buck_waveforms(periods=periods, duty=duty, edge_time=edge_time))
                self.assertEqual(set(rep.loops[0].parts), {"C1", "Q1", "D1"})
                self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.2)
                self.assertAlmostEqual(rep.loops[0].rise, 0.8 * edge_time, delta=0.1 * edge_time)
                self.assertTrue(all(e.clear for e in rep.edges))

    def test_a_short_pulse_with_a_large_ripple(self) -> None:
        """The ramp of the inductor is nearly as steep as the edge. Before, it was the edge, and the loop of the inductor came first."""
        for duty, edges in ((0.03, 3), (0.03, 5), (0.1, 4), (0.9, 3)):
            for i_min in (1.2, 0.3, 0.0, -0.8):
                with self.subTest(duty=duty, edges=edges, i_min=i_min):
                    rep = find_loops(*_buck_waveforms(periods=20, duty=duty, edge_time=min(duty, 1.0 - duty) * 2e-6 / edges, i_min=i_min), chokes={"L1"})
                    self.assertEqual({lp.parts for lp in rep.loops}, {("C1", "D1", "Q1")})
                    self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.25)

    def test_a_converter_whose_inductor_gets_empty(self) -> None:
        """The switch starts at 0 A, so it has one edge in a period, and the diode current ends in a ramp. Before, both ramps could be edges."""
        period = 2e-6
        for on, edges, empty in ((0.2e-6, 3.0, 0.7e-6), (0.2e-6, 3.5, 0.3e-6), (0.2e-6, 10.0, 0.7e-6), (0.05e-6, 3.0, 0.9e-6), (0.8e-6, 20.0, 0.2e-6)):
            for wiring in (False, True):
                with self.subTest(on=on, edges=edges, empty=empty, wiring=wiring):
                    off = on + on / edges
                    rep = find_loops(*_corners(
                        [(0.0, 0.0), (on, 2.5), (off, 0.0), (period, 0.0)],
                        [(0.0, 0.0), (on, 0.0), (off, 2.5), (off + empty, 0.0), (period, 0.0)], period, 20, wiring), chokes={"L1", "LW"})
                    self.assertEqual([set(lp.parts) for lp in rep.loops], [{"C1", "Q1", "D1"} | ({"LW"} if wiring else set())])
                    self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.25)
                    self.assertEqual(rep.loops[0].count, 20)
                    self.assertEqual(any("LW changes nearly as fast" in note for note in rep.notes), wiring)

    def test_an_inductor_that_is_as_fast_as_the_edges_gets_a_note(self) -> None:
        rep = find_loops(*_corners(
            [(0.0, 0.0), (0.7e-6, 2.5), (0.8e-6, 0.0), (2e-6, 0.0)],
            [(0.0, 0.0), (0.7e-6, 0.0), (0.8e-6, 2.5), (0.9e-6, 0.0), (2e-6, 0.0)], 2e-6, 20), chokes={"L1"})
        self.assertTrue(any(note.startswith("The current of L1 changes nearly as fast as the edges") for note in rep.notes))

    def test_a_resistor_beside_the_inductor_belongs_to_it(self) -> None:
        """The resistance of the winding, a sense resistor or a probe, on each side. A probe at the net between them takes a small current."""
        for part, pin in ((("L1", "L1.1")), (("L1", "L1.2"))):
            for duty, edges in ((0.03, 5), (0.1, 4), (0.1, 5), (0.1, 8), (0.9, 5)):
                for i_min in (1.2, 0.3, 0.0, -0.8):
                    with self.subTest(pin=pin, duty=duty, edges=edges, i_min=i_min):
                        times, currents, nets, parts = _buck_waveforms(periods=20, duty=duty, edge_time=min(duty, 1.0 - duty) * 2e-6 / edges, i_min=i_min)
                        _in_series(currents, nets, parts, pin, "RDCR")
                        small = [2e-3 * math.sin(3e7 * t) for t in times]
                        nets.update({"RP.1": nets[pin], "RP.2": "GND"})
                        parts.update({"RP.1": "RP", "RP.2": "RP"})
                        currents.update({"RP.1": small, "RP.2": [-v for v in small]})
                        for name, sign in (("RDCR.1", 1.0), ("RDCR.2", -1.0)):  # the supply side of the resistor carries both
                            currents[name] = [v + sign * s for v, s in zip(currents[name], small)]
                        rep = find_loops(times, currents, nets, parts, chokes={part})
                        self.assertEqual(set(rep.loops[0].parts), {"C1", "Q1", "D1"})
                        if edges >= 5:
                            self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.25)

    def test_an_inductor_current_that_changes_its_direction(self) -> None:
        for duty, edge, most in ((0.4, 160e-9, -2.25), (0.4, 130e-9, -2.5), (0.25, 100e-9, -2.5), (0.5, 40e-9, -2.5)):
            for i_min in (-0.8, -1.0, -1.5, -2.0, most):
                with self.subTest(duty=duty, i_min=i_min):
                    rep = find_loops(*_buck_waveforms(periods=20, duty=duty, edge_time=edge, i_min=i_min), chokes={"L1"})
                    self.assertEqual(set(rep.loops[0].parts), {"C1", "Q1", "D1"})
                    self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.25)
                    self.assertFalse(any("too near" in note for note in rep.notes))

    def test_a_very_small_current_beside_the_wiring(self) -> None:
        """LW is wiring, given as an inductor. A part at its net has only numerical noise."""
        times, currents, nets, parts = _buck_waveforms(periods=20, duty=0.3, edge_time=75e-9)
        _in_series(currents, nets, parts, "Q1.1", "LW")
        noise = [1e-12 * math.sin(7919.0 * k * k) for k in range(len(times))]
        nets.update({"CX.1": "VIN", "CX.2": "GND"})
        parts.update({"CX.1": "CX", "CX.2": "CX"})
        currents.update({"CX.1": noise, "CX.2": [-v for v in noise]})
        rep = find_loops(times, currents, nets, parts, chokes={"L1", "LW"})
        self.assertEqual(set(rep.loops[0].parts), {"C1", "LW", "Q1", "D1"})
        self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.25)
        self.assertEqual([note[:21] for note in rep.notes if "wiring" in note], ["The current of LW cha"])  # and not L1

    def test_a_pulse_that_is_too_short_gets_a_note(self) -> None:
        rep = find_loops(*_buck_waveforms(periods=20, duty=0.1, edge_time=0.2e-6 / 1.5))
        self.assertTrue(any("too near to the next edge" in note for note in rep.notes))

    def test_edges_of_a_tenth_of_the_period(self) -> None:
        for duty, edge_time in ((0.3, 0.2e-6), (0.5, 0.2e-6), (0.8, 0.16e-6)):
            with self.subTest(duty=duty):
                rep = find_loops(*_buck_waveforms(periods=20, duty=duty, edge_time=edge_time))
                self.assertEqual(set(rep.loops[0].parts), {"C1", "Q1", "D1"})
                self.assertAlmostEqual(rep.loops[0].step, 2.5, delta=0.25)

    def test_a_few_pulses_and_a_long_pause(self) -> None:
        """5 pulses, then 1000 periods without a pulse. A run that is cut at the start says so, also when nothing is left."""
        times, currents, nets, parts = _pulses([(0.0, 0.0), (5e-9, 1.0), (0.4e-6, 1.0), (0.405e-6, 0.0)], 5)
        rest = [times[-1] + 1e-6 * k for k in range(1, 1001)]
        still = {pin: list(vals) + [vals[-1]] * len(rest) for pin, vals in currents.items()}
        rep = find_loops(times + rest, still, nets, parts)
        self.assertEqual([lp.parts for lp in rep.loops], [("A", "B")])
        self.assertAlmostEqual(rep.loops[0].step, 1.0, delta=0.02)
        with mock.patch.object(loops, "_MOST_SAMPLES", 500):
            rep = find_loops(times + rest, still, nets, parts)
        self.assertEqual(rep.loops, [])
        self.assertTrue(any("only the part after" in note for note in rep.notes))

    def test_two_converters_with_different_edges(self) -> None:
        """2.5 A in 10 ns each 2 us, and 7.5 A in 200 ns each 13 us. Each has its own loop and its own rise time."""
        a = _buck_waveforms(periods=60, edge_time=10e-9)
        b = _buck_waveforms(periods=10, freq=1.0 / 13e-6, edge_time=200e-9, i_min=4.5, i_max=7.5)
        times = sorted(set(a[0]) | {t for t in b[0] if t <= a[0][-1]})
        currents: Dict[str, List[float]] = {}
        nets: Dict[str, str] = {}
        parts: Dict[str, str] = {}
        for sfx, (ts, cur, nts, _) in (("a", a), ("b", b)):
            for pin, vals in cur.items():
                name = pin.replace(".", sfx + ".")
                currents[name] = _sampled(ts, vals, times)
                nets[name] = nts[pin] if nts[pin] == "GND" else nts[pin] + sfx
                parts[name] = name.split(".")[0]
        rep = find_loops(times, currents, nets, parts)
        found = {frozenset(lp.parts): lp for lp in rep.loops}
        fast, slow = found[frozenset({"C1a", "Q1a", "D1a"})], found[frozenset({"C1b", "Q1b", "D1b"})]
        self.assertAlmostEqual(fast.step, 2.5, delta=0.1)
        self.assertAlmostEqual(fast.rise, 8e-9, delta=1e-9)
        self.assertAlmostEqual(slow.step, 7.5, delta=0.3)
        self.assertAlmostEqual(slow.rise, 160e-9, delta=16e-9)

    def test_an_inrush_does_not_hide_the_edges(self) -> None:
        """40 A at the start that decay in 1 us, then edges of 1 A for 200 us."""
        times, currents, nets, parts = _pulses([(0.0, 0.0), (5e-9, 1.0), (0.4e-6, 1.0), (0.405e-6, 0.0)], 200)
        rush = [40.0 * math.exp(-t / 1e-6) for t in times]
        for pin, sign in (("A.1", 1.0), ("A.2", -1.0), ("B.1", -1.0), ("B.2", 1.0)):
            currents[pin] = [v + sign * r for v, r in zip(currents[pin], rush)]
        rep = find_loops(times, currents, nets, parts)
        self.assertAlmostEqual(rep.loops[0].step, 1.0, delta=0.02)
        self.assertEqual(rep.loops[0].count, 40)

    def test_a_strong_ringing_near_the_next_edge(self) -> None:
        """Ringing of 30 MHz. The step of 2.5 A is wrong by less than 40 %, and a note says so. Before, a long window had the pulse of 0.16 us in its gap, and a short one took a part of the ringing for the edge."""
        for duty, amps, periods in ((0.08, 1.0, 5), (0.08, 2.0, 5), (0.08, 2.0, 200), (0.4, 2.0, 5)):
            with self.subTest(duty=duty, amps=amps, periods=periods):
                times, currents, nets, parts = _buck_waveforms(periods=periods, duty=duty, samples_flat=300)
                on = duty * 2e-6
                for i, t in enumerate(times):
                    tau = t % 2e-6
                    since = tau - on if tau >= on else tau
                    ring = amps * math.exp(-since / 60e-9) * math.sin(2.0 * math.pi * 30e6 * since) if t >= on else 0.0
                    for part, share, first in (("C1", -1.0, 1), ("Q1", 1.0, 1), ("D1", 1.0, 2)):
                        currents["%s.%d" % (part, first)][i] += share * ring
                        currents["%s.%d" % (part, 3 - first)][i] -= share * ring
                rep = find_loops(times, currents, nets, parts)
                self.assertIn(_RINGING_NOTE, rep.notes)
                steps = [lp.step for lp in rep.loops if set(lp.parts) == {"C1", "Q1", "D1"}]
                self.assertEqual(len(steps), 1)
                self.assertAlmostEqual(steps[0], 2.5, delta=0.4 * 2.5)

    def test_equal_times_and_wrong_numbers(self) -> None:
        times, currents, nets, parts = _buck_waveforms()
        whole = find_loops(times, currents, nets, parts)
        first = find_loops([times[0]] + times, {p: [v[0]] + v for p, v in currents.items()}, nets, parts)
        last = find_loops(times + [times[-1]], {p: v + [v[-1]] for p, v in currents.items()}, nets, parts)
        self.assertEqual((first, last), (whole, whole))
        with self.assertRaisesRegex(ValueError, "time"):
            find_loops(times[:-1] + [math.inf], currents, nets, parts)
        with self.assertRaisesRegex(ValueError, "C1.1"):
            find_loops(times, dict(currents, **{"C1.1": [math.nan] + currents["C1.1"][1:]}), nets, parts)

    def test_two_currents_with_some_equal_samples_are_both_used(self) -> None:
        """Two independent loops. All samples at a distance of a hundredth of the run are equal."""
        times, one, _nets, _parts = _pulses([(0.0, 0.0), (0.1e-6, 0.0), (0.105e-6, 1.0), (0.4e-6, 1.0), (0.405e-6, 0.0)], 97)
        _t, two, _nets, _parts = _pulses([(0.0, 0.0), (0.6e-6, 0.0), (0.605e-6, 1.0), (0.8e-6, 1.0), (0.805e-6, 0.0)], 97)
        grid = [k * 1e-9 for k in range(97001)]

        def at(vals: Sequence[float]) -> List[float]:
            return [vals[-1] if t >= times[-1] else _value(times, vals, t) for t in grid]

        currents = {"A.1": at(one["A.1"]), "A.2": at(one["A.2"]), "B.1": at(one["B.1"]), "B.2": at(one["B.2"])}
        currents.update({"C.1": [_value(_t, two["A.1"], t) for t in grid]})
        currents.update({"C.2": [-v for v in currents["C.1"]], "D.1": [-v for v in currents["C.1"]], "D.2": currents["C.1"]})
        nets = {p: ("x" if p[0] in "AB" else "y") + p[2] for p in currents}
        rep = find_loops(grid, currents, nets, {p: p[0] for p in currents})
        self.assertEqual({lp.parts: lp.count for lp in rep.loops}, {("A", "B"): 20, ("C", "D"): 20})

    def test_missing_current_and_empty_input(self) -> None:
        empty = find_loops([], {}, {}, {})
        self.assertEqual(empty.loops, [])
        self.assertEqual(empty.edges, [])

        times, currents, nets, parts = _buck_waveforms(periods=3)
        del currents["RL.2"]
        rep = find_loops(times, currents, nets, parts)
        self.assertTrue(any("RL" in note and "current" in note for note in rep.notes))
        self.assertEqual(set(rep.loops[0].parts), {"C1", "Q1", "D1"})

        # Missing pin in hot loop triggers the KCL mismatch note.
        times2, currents2, nets2, parts2 = _buck_waveforms(periods=3)
        del currents2["Q1.2"]
        rep2 = find_loops(times2, currents2, nets2, parts2)
        self.assertTrue(any("Q1" in note and "current" in note for note in rep2.notes))

        # Omitted pin from maps altogether leaves KCL broken -> note about sums not adding up.
        times3, currents3, nets3, parts3 = _buck_waveforms(periods=3)
        currents3["D1.1"] = [0.0] * len(times3)
        rep3 = find_loops(times3, currents3, nets3, parts3)
        self.assertTrue(any("do not add up" in note for note in rep3.notes))

        # Single-pin part is left out with a note.
        nets4 = dict(nets, TP1="VIN")
        parts4 = dict(parts, TP1="TP1")
        currents4 = dict(currents)
        currents4["TP1"] = [0.0] * len(times)
        rep4 = find_loops(times, currents4, nets4, parts4)
        self.assertTrue(any("TP1" in note for note in rep4.notes))

    def test_uneven_times_match_even(self) -> None:
        t_even, c_even, nets, parts = _buck_waveforms(periods=4, uneven=False)
        t_unev, c_unev, _, _ = _buck_waveforms(periods=4, uneven=True)
        rep_even = find_loops(t_even, c_even, nets, parts)
        rep_unev = find_loops(t_unev, c_unev, nets, parts)
        self.assertEqual(set(rep_unev.loops[0].parts), set(rep_even.loops[0].parts))
        self.assertAlmostEqual(rep_unev.loops[0].step, rep_even.loops[0].step, delta=0.02 * rep_even.loops[0].step)

    def test_split_and_rejoin_reconstructs_pin_steps(self) -> None:
        # Two circles share Q1 and D1 while splitting across C1 (0.6 A) and C2 (0.4 A).
        times, currents, nets, parts = _buck_waveforms(
            periods=4,
            i_min=1.0,
            i_max=1.0,
            cap_shares=(0.6, 0.4),
        )
        edges = find_edges(times, currents)
        self.assertGreater(len(edges), 0)
        edge = edges[-1]
        rep = find_loops(times, currents, nets, parts, least=0.05)
        self.assertEqual(len(rep.loops), 2)

        # Sum of loop flows must equal each pin's step at the edge within 1%.
        # Re-run on a single-edge slice around the last edge so loop.step matches edge.steps directly.
        t_c = edge.time
        half_span = 200e-9
        idxs = [i for i, t in enumerate(times) if t_c - half_span <= t <= t_c + half_span]
        sub_t = [times[i] for i in idxs]
        sub_c = {p: [v[i] for i in idxs] for p, v in currents.items()}
        sub_rep = find_loops(sub_t, sub_c, nets, parts, least=0.05)
        sub_edge = sub_rep.edges[0]
        recon = _sum_loop_pin_flows(sub_rep.loops, list(sub_edge.steps))
        for pin, expected in sub_edge.steps.items():
            self.assertAlmostEqual(recon[pin], expected, delta=0.01 * max(1.0, abs(expected)))

    def test_edge_limit_keeps_last_edges(self) -> None:
        times, currents, nets, parts = _buck_waveforms(periods=25)
        edges = find_edges(times, currents, limit=10)
        self.assertEqual(len(edges), 10)
        self.assertGreater(edges[0].time, 0.5 * times[-1])
        rep = find_loops(times, currents, nets, parts)
        self.assertTrue(any("limit 40" in note for note in rep.notes))

    def test_speed_40_pins_20000_points(self) -> None:
        n_pts = 20000
        n_pins = 40
        period = 2e-6
        duration = 5 * period
        times = [duration * i / (n_pts - 1) for i in range(n_pts)]
        currents: Dict[str, List[float]] = {}
        for p in range(n_pins):
            sign = 1.0 if p % 2 == 0 else -1.0
            scale = 1.0 + 0.01 * (p // 2)
            vals = []
            for t in times:
                tau = t % period
                if tau < 0.4 * period:
                    vals.append(sign * scale)
                else:
                    vals.append(0.0)
            currents[f"P{p}.1"] = vals

        t0 = time.process_time()
        edges = find_edges(times, currents)
        elapsed = time.process_time() - t0
        self.assertGreater(len(edges), 0)
        self.assertLess(elapsed, 15.0, f"find_edges took {elapsed:.2f}s (> 15s)")


if __name__ == "__main__":
    unittest.main()
