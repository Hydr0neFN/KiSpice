"""Noise analysis using ngspice's .noise command."""

from __future__ import annotations

import csv
import io
import math
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..expr import ExprError, number
from ..ngspice.deck import Deck, DeckError
from ..project import Project
from ..safety import join_lines
from .analysis import Simulator, small_signal

_NOISY_DEVICES = frozenset("rdqmj")
_PASSIVE_KINDS = frozenset(("R", "C", "L", "bead", "fuse", "nettie", "short", "jumper", "switch", "thermistor", "battery", "open", "wire"))
_JUNCTIONS = frozenset(("diode", "led", "zener", "schottky", "tvs", "bjt", "mosfet", "jfet", "bridge", "thermistor"))  # ngspice knows the noise of these devices
_PREFIX = "onoise_total"


@dataclass
class NoiseResult:
    """Result of a noise analysis."""

    output: str
    source: str
    input_unit: str
    frequency: List[float]
    onoise: List[float]
    inoise: List[float]
    onoise_total: float
    inoise_total: float
    parts: List[Dict[str, Any]] = field(default_factory=list)
    silent: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def answer(self) -> Dict[str, Any]:
        return {
            "output": self.output,
            "source": self.source,
            "output_unit": "V/sqrt(Hz)",
            "input_unit": self.input_unit,
            "output_total_unit": "V",
            "input_total_unit": "A" if self.input_unit.startswith("A") else "V",
            "frequency": self.frequency,
            "onoise": self.onoise,
            "inoise": self.inoise,
            "onoise_total": self.onoise_total,
            "inoise_total": self.inoise_total,
            "parts": self.parts,
            "silent": self.silent,
            "notes": self.notes,
        }


def _collect_subckts(lines: Iterable[str]) -> Dict[str, List[str]]:
    """Collect subcircuit bodies by lowercase subcircuit name."""
    out: Dict[str, List[str]] = {}
    stack: List[Tuple[str, List[str]]] = []
    for line in join_lines("\n".join(lines)):
        low = line.lower()
        if low.startswith(".subckt "):
            parts = line.split()
            name = parts[1].lower() if len(parts) > 1 else ""
            if stack:
                stack[-1][1].append(line)
            stack.append((name, []))
        elif low.startswith(".ends"):
            if stack:
                name, body = stack.pop()
                if name:
                    out[name] = body
                if stack:
                    stack[-1][1].append(line)
        elif stack:
            stack[-1][1].append(line)
    return out


def _subckt_name(line: str) -> str:
    """Return the subcircuit name called by an X element line."""
    words = line.split()
    end = len(words)
    for i, word in enumerate(words[1:], 1):
        if "=" in word or word.lower() == "params:":
            end = i
            break
    return words[end - 1].lower() if end > 2 else ""


def _has_noise_device(lines: Sequence[str], subckts: Dict[str, List[str]], seen: Optional[Set[str]] = None) -> bool:
    """Return True when the lines (or a subcircuit they call) contain an R, D, Q, M or J device."""
    visited = set() if seen is None else seen
    depth = 0
    for raw in lines:
        line = raw.strip()
        if not line or line[0] in ("*", ";"):
            continue
        low = line.lower()
        if low.startswith(".subckt "):
            depth += 1
            continue
        if low.startswith(".ends"):
            if depth > 0:
                depth -= 1
            continue
        if depth > 0 or line[0] == ".":
            continue
        head = low[0]
        if head in _NOISY_DEVICES:
            return True
        if head == "x":
            name = _subckt_name(line)
            if name and name not in visited and name in subckts:
                visited.add(name)
                if _has_noise_device(subckts[name], subckts, visited):
                    return True
    return False


def _silent_parts(project: Project, deck: Deck) -> List[str]:
    """Return the active parts whose model has no noise of its own: a generic IC, or lines without an R, D, Q, M or J device."""
    subckts = _collect_subckts(deck.lines)
    silent: List[str] = []
    for ref, comp in project.design.components.items():
        model = project.models.get(ref)
        if model is None or model.write is None:
            continue
        active = model.element not in ("V", "I") and (
            len(comp.pins) > 2 or model.kind not in _PASSIVE_KINDS)  # a source is ideal
        if not active:
            continue
        lines = deck.part_lines.get(ref, ())
        generic = model.origin in ("generic", "stub") and model.element not in ("D", "Q", "M", "J") and model.kind not in _JUNCTIONS
        if generic or not _has_noise_device(lines, subckts):
            silent.append(ref)
    return sorted(silent)


def _map_device(dev: str, by_tag: Dict[str, str]) -> str:
    """Map an ngspice noise device name back to a KiCad reference."""
    low = dev.lower()
    # Inside a subcircuit: e.g. r.x_u1.r.x_in.r_sub or q.x_u1.q1
    for part in low.split("."):
        if part.startswith("x_"):
            tail = part[2:]
            while tail:
                if tail in by_tag:
                    return by_tag[tail]
                tail = tail.rpartition("_")[0]
    # Top-level element: e.g. r_r1, r_c1_esr, q_q1, d_d1, m_m1, r_psu1
    stripped = re.sub(r"^[a-z]_", "", low)
    tail = stripped
    while tail:
        if tail in by_tag:
            return by_tag[tail]
        tail = tail.rpartition("_")[0]
    # Handle bench-added or unmapped elements cleanly.
    return dev


def _reals(plot: Any, name: str) -> List[float]:
    return [float(v.real if isinstance(v, complex) else v) for v in plot.read(name)]


def _whole_devices(names: Sequence[str], mark: str) -> List[str]:
    """Leave out the noise sources inside a device: d_d1_id is one source of d_d1, and its noise is already in d_d1.

    A device has names of sources below it, a source has none. A switch (S, W) has no sources.
    Never count a source on its own: for one that the model does not have (sidewall of a diode), ngspice gives any number."""
    known = set(names)
    above = {name: [name[:i] for i, char in enumerate(name) if char == mark] for name in names}
    devices = {head for heads in above.values() for head in heads}
    return [name for name in names if name in devices or name[:1] in ("s", "w") or not known.intersection(above[name])]


def _device_totals(plot: Any, deck: Deck, spectra: Any, powers: List[float], onoise: List[float], total: float) -> List[Dict[str, Any]]:
    """Give the RMS output noise of each part without double-counting sub-components.

    It uses the spectrum of each device. The totals of ngspice are wrong at a sharp resonance, and missing or 0 with the version of KiCad 9."""
    by_tag = {tag.lower(): ref for ref, tag in deck.tags.items()}
    by_ref: Dict[str, float] = {}
    for mark in "_.":  # onoise_total_m_q1, but onoise_total.m_q1 for BSIM3 and BSIM4
        start = _PREFIX + mark
        for dev in _whole_devices([name[len(start):] for name in plot.names if name.startswith(start)], mark):
            if dev.startswith("r__"):  # r__N: the resistor of 1 Tohm that KiSpice puts at each net
                continue
            density = "onoise" + mark + dev
            if powers and density in spectra:
                val = math.sqrt(_part_of(powers, onoise, _reals(spectra, density)))
            else:
                val = float(plot.read(start + dev)[0])
            if not (math.isfinite(val) and val > 0.0):
                continue
            ref = _map_device(dev, by_tag)
            by_ref[ref] = math.hypot(by_ref.get(ref, 0.0), val)

    rows = [{"ref": ref, "rms": rms, "share": (rms / total) ** 2 if math.isfinite(total) and total > 0.0 else 0.0} for ref, rms in by_ref.items()]
    rows.sort(key=lambda r: -r["rms"])
    return rows


def _powers(freq: List[float], density: List[float]) -> List[float]:
    """Integrate the square of a noise density between each two points, with a power law."""
    out = [0.0] * max(len(freq) - 1, 0)
    for i in range(len(out)):
        f0, f1 = freq[i], freq[i + 1]
        if not (f0 > 0.0 and f1 > f0):
            continue
        s0, s1 = density[i] ** 2, density[i + 1] ** 2
        if not (math.isfinite(s0) and math.isfinite(s1)):
            continue
        if s0 > 0.0 and s1 > 0.0:
            x0, x1 = s0 * f0, s1 * f1
            ratio = math.log(f1 / f0)
            u = math.log(x1 / x0)
            if abs(u) < 1e-4:
                seg = x0 * ratio * (1.0 + u * (0.5 + u * (1.0 / 6.0 + u / 24.0)))
            else:
                seg = (x1 - x0) * (ratio / u)
        else:
            seg = 0.5 * (s0 + s1) * (f1 - f0)
        out[i] = seg
    return out


def _part_of(powers: List[float], whole: List[float], density: List[float]) -> float:
    """Give the power of one device: its share at both ends of each step. All devices together give exactly the total."""
    shares = [(d / w) ** 2 if w > 0.0 and math.isfinite(d) else 0.0 for d, w in zip(density, whole)]
    return sum(p * 0.5 * (shares[i] + shares[i + 1]) for i, p in enumerate(powers))


def _input_noise_is_out_of_band(freq: List[float], onoise: List[float], inoise: List[float]) -> bool:
    """Tell if more than half of the input noise is at frequencies with less than a tenth of the largest gain."""
    gain = [o / i if i > 0.0 and math.isfinite(i) else 0.0 for o, i in zip(onoise, inoise)]
    powers = _powers(freq, inoise)
    weak = max(gain, default=0.0) / 10.0
    outside = sum(p for p, g0, g1 in zip(powers, gain, gain[1:]) if max(g0, g1) < weak)
    return outside > 0.5 * sum(powers) > 0.0


def noise(sim: Simulator, project: Project, output: str, source: str, start: Any, stop: Any,
          points: int = 200, cancel: Optional[threading.Event] = None) -> NoiseResult:
    """Run ngspice noise analysis and return densities, totals, per-part shares and silent parts."""
    def _freq(value: Any, name: str) -> float:
        if isinstance(value, (int, float)):
            return float(value)
        try:
            return number(value)
        except ExprError as exc:
            raise DeckError("noise %s frequency %r: %s" % (name, value, exc)) from None

    f_start = _freq(start, "start")
    f_stop = _freq(stop, "stop")
    pts = int(points)
    if not 0 < f_start < f_stop or pts < 1:
        raise DeckError("Noise analysis needs 0 < start < stop and 1 point or more per decade.")
    analysis = {
        "type": "noise",
        "output": str(output),
        "source": str(source),
        "start": f_start,
        "stop": f_stop,
        "points": pts,
    }
    worker = sim.pool.take()
    try:
        deck, run = small_signal(worker, project, analysis, cancel)
        try:
            spec_plot, tot_plot = run.plots[0], run.plots[1]
            freq = _reals(spec_plot, "frequency")
            onoise = _reals(spec_plot, "onoise_spectrum")
            inoise = _reals(spec_plot, "inoise_spectrum")
            powers = _powers(freq, onoise)
            if powers:
                onoise_total = math.sqrt(sum(powers))
                inoise_total = math.sqrt(sum(_powers(freq, inoise)))
            else:
                onoise_total = float(tot_plot.read("onoise_total")[0])
                inoise_total = float(tot_plot.read("inoise_total")[0])
            parts = _device_totals(tot_plot, deck, spec_plot, powers, onoise, onoise_total)
        finally:
            run.close()
        src_token = deck.commands[0].split()[2].lower()
        input_unit = "A/sqrt(Hz)" if src_token.startswith("i") else "V/sqrt(Hz)"
        silent = _silent_parts(project, deck)
        notes: List[str] = list(deck.warnings)
        if _input_noise_is_out_of_band(freq, onoise, inoise):
            notes.append("Most of the input noise comes from frequencies where the circuit passes little of the signal: there, a small output noise is divided by a gain near zero. For a useful input noise, use a band that the circuit passes.")
        if silent:
            notes.append("The model of %s does not have the noise of the real part, so the real noise is higher." % ", ".join(silent))
        return NoiseResult(
            output=str(output),
            source=str(source),
            input_unit=input_unit,
            frequency=freq,
            onoise=onoise,
            inoise=inoise,
            onoise_total=onoise_total,
            inoise_total=inoise_total,
            parts=parts,
            silent=silent,
            notes=notes,
        )
    finally:
        sim.pool.give(worker)


def noise_csv(result: Dict[str, Any]) -> str:
    """Format noise spectral densities as CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["frequency", "onoise_" + result["output_unit"], "inoise_" + result["input_unit"]])
    for f, o, i in zip(result["frequency"], result["onoise"], result["inoise"]):
        writer.writerow(["%.12g" % f, "%.12g" % o, "%.12g" % i])
    return buf.getvalue()
