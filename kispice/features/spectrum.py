"""Spectrum of a transient trace: HTTP routes and the command "spectrum"."""

from __future__ import annotations

import argparse
import sys
from typing import Any, Dict, List, Optional

from ..api import Query, Raw, Route, as_object, integer, need, real
from ..expr import ExprError, number, unit_of
from ..session import Session
from ..sim.analysis import Simulator, failure
from ..sim.spectrum import WINDOWS, spectrum, spectrum_csv
from ..terminal import PASS, Command, add_analysis, analysis_in, open_project, show, table, unit_text, write_text_out


def _compute(s: Session, run_id: int, expr: str, low: Optional[float], high: Optional[float],
             window: str, points: int) -> Dict[str, Any]:
    run, rows = s.waves(run_id, expr)
    if run.analysis["type"] != "tran":
        raise ExprError("Spectrum needs a transient run.")
    traces: List[Dict[str, Any]] = []
    peaks: List[Dict[str, float]] = []
    notes: List[str] = []
    resolution = 0.0
    top = 0.0
    first_err: Optional[ExprError] = None
    for label, wave, error in rows:
        if wave is None:
            traces.append({"label": label, "x": [], "y": [], "error": error})
            continue
        try:
            res = spectrum(wave, low, high, window, points)
        except ExprError as exc:
            first_err = first_err or exc
            traces.append({"label": label, "x": [], "y": [], "error": str(exc)})
            continue
        if not peaks:
            peaks = res.peaks
            resolution = res.resolution
            top = res.top
        for note in res.notes:
            if note not in notes:
                notes.append(note)
        traces.append({"label": label, "x": res.frequencies, "y": res.magnitudes})
    if not any(t["x"] for t in traces):
        raise first_err or ExprError("No trace has a spectrum.")
    return {
        "unit": unit_of(expr, False),
        "resolution": resolution,
        "top": top,
        "notes": notes,
        "peaks": peaks,
        "traces": traces,
    }


def _params(body: Any) -> Dict[str, Any]:
    b = as_object(body)
    (expr,) = need(b, "expr")
    window = str(b.get("window") or "hann")
    points = integer(b, "points", 0)
    return {
        "expr": str(expr),
        "low": real(b, "low"),
        "high": real(b, "high"),
        "window": window,
        "points": points,
    }


def _spectrum(s: Session, m: Any, q: Query, b: Any) -> Any:
    run_id = int(m.group(1))
    p = _params(b)
    return _compute(s, run_id, p["expr"], p["low"], p["high"], p["window"], p["points"])


def _spectrum_csv(s: Session, m: Any, q: Query, b: Any) -> Any:
    run_id = int(m.group(1))
    p = _params(b)
    out = _compute(s, run_id, p["expr"], p["low"], p["high"], p["window"], p["points"])
    traces = out["traces"]
    line_end = "\n"
    if any(not t["label"] for t in traces):
        label = p["expr"]
        if label.startswith(("\t", "\r", "\n")) or label.lstrip().startswith(("=", "+", "-", "@")):
            label = "'" + label
            if "\r" in label:
                line_end = "\r\n"  # also quote carriage returns on older Python
        traces = [dict(t, label=t["label"] or label) for t in traces]
    return Raw(spectrum_csv(traces, line_end=line_end).encode("utf-8"), "text/csv; charset=utf-8",
               "%s-run%d-spectrum.csv" % (s.project.name, run_id))


ROUTES: List[Route] = [
    ("POST", r"/api/runs/(\d+)/spectrum", _spectrum),
    ("POST", r"/api/runs/(\d+)/spectrum/csv", _spectrum_csv),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def spectrum_cmd(args: argparse.Namespace) -> int:
    if args.ac or args.dc:
        raise ValueError("spectrum needs --tran STOP")
    if args.step is not None and not args.tran:
        raise ValueError("--step can only be used with --tran.")
    project = open_project(args)
    saved = project.bench["analysis"]
    analysis = analysis_in(args, saved)
    if analysis is None:
        if saved.get("type") != "tran":
            raise ValueError("spectrum needs --tran STOP")
        analysis = dict(saved)
    low = number(args.low) if args.low is not None else None
    high = number(args.high) if args.high is not None else None
    sim = Simulator()
    try:
        result = sim.run(project, dict(analysis, sine_steps=64), [args.expr])
        try:
            if not result.ok:
                raise failure("ngspice stopped before the end", project, result.deck, result.run)
            wave = result.trace(args.expr)
        finally:
            result.run.delete()
    finally:
        sim.close()
    res = spectrum(wave, low, high, args.window)
    unit = unit_of(args.expr, False)
    out = {
        "unit": unit,
        "resolution": res.resolution,
        "top": res.top,
        "notes": res.notes,
        "peaks": res.peaks,
    }
    if args.csv:
        write_text_out(args.csv, spectrum_csv([{"label": args.expr, "x": res.frequencies, "y": res.magnitudes}]))
    if args.json:
        show(out)
    elif args.csv == "-":
        for note in res.notes:
            print("note: %s" % note, file=sys.stderr)
    else:
        print("Spectrum of %s (%s window, bin %s, top %s)\n" % (args.expr, res.window, unit_text(res.resolution, "Hz"), unit_text(res.top, "Hz")))
        table(["Frequency", "Amplitude (peak)"], [[unit_text(p["f"], "Hz"), unit_text(p["value"], unit)] for p in res.peaks])
        for note in res.notes:
            print("note: %s" % note, file=sys.stderr)
    return PASS


def add_commands(command: Command) -> None:
    p = command("spectrum", spectrum_cmd, "Compute the FFT spectrum of a transient trace and print its peaks.")
    p.add_argument("expr", metavar="EXPR", help="trace expression, for example V(/OUT)")
    add_analysis(p, step=True)
    p.add_argument("--from", dest="low", default=None, metavar="T", help="start of the time window")
    p.add_argument("--to", dest="high", default=None, metavar="T", help="end of the time window")
    p.add_argument("--window", default="hann", choices=WINDOWS, help="window function (default: hann)")
    p.add_argument("--csv", default="", metavar="FILE", help="write the spectrum to a CSV file, or - for the terminal")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
