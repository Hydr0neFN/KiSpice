"""Noise analysis: HTTP job route and the command "noise"."""

from __future__ import annotations

import argparse
import sys
from typing import Any, List

from ..api import Query, Route, integer, need, real
from ..session import Job, Session
from ..sim.analysis import Simulator
from ..sim.noise import noise, noise_csv
from ..terminal import PASS, Command, open_project, show, table, unit_text, write_text_out


def start_noise(s: Session, output: str, source: str, start: float, stop: float, points: int = 200) -> Job:
    """Start a background noise analysis job."""
    text = "Noise of %s" % output

    def work(job: Job) -> dict:
        return noise(s.sim, s.project, output, source, start, stop, points, job.cancel).answer()

    return s.start("noise", text, work)


def _noise(s: Session, m: Any, q: Query, b: Any) -> Any:
    output, source, _, _ = need(b, "output", "source", "start", "stop")
    start = real(b, "start")
    stop = real(b, "stop")
    if start is None or stop is None:
        raise ValueError("noise needs start and stop frequencies")
    points = integer(b, "points", 200)
    return start_noise(s, str(output), str(source), start, stop, points).view()


ROUTES: List[Route] = [
    ("POST", r"/api/noise", _noise),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def noise_cmd(args: argparse.Namespace) -> int:
    project = open_project(args)
    sim = Simulator()
    try:
        answer = noise(sim, project, args.output, args.source, args.band[0], args.band[1], args.points).answer()
    finally:
        sim.close()
    if args.csv:
        write_text_out(args.csv, noise_csv(answer))
    if args.json:
        show(answer)
    elif args.csv == "-":
        for note in answer["notes"]:
            print("note: %s" % note, file=sys.stderr)
    else:
        print("Noise at %s (input source %s, %s to %s)" % (answer["output"], answer["source"], args.band[0], args.band[1]))
        print("Output RMS: %s" % unit_text(answer["onoise_total"], answer["output_total_unit"]))
        print("Input RMS:  %s\n" % unit_text(answer["inoise_total"], answer["input_total_unit"]))
        rows = [[r["ref"], unit_text(r["rms"], answer["output_total_unit"]), "%.1f%%" % (100.0 * r["share"])] for r in answer["parts"][:20]]
        if rows:
            table(["Part", "Output RMS", "Share"], rows)
        for note in answer["notes"]:
            print("note: %s" % note, file=sys.stderr)
    return PASS


def add_commands(command: Command) -> None:
    p = command("noise", noise_cmd, "Run a noise analysis and show the RMS noise and top contributors.")
    p.add_argument("output", metavar="OUTPUT", help="net, pin or pair of nets (e.g. /OUT or OUT,REF)")
    p.add_argument("--source", required=True, metavar="ID", help="bench source or schematic voltage/current source")
    p.add_argument("--band", required=True, nargs=2, metavar=("START", "STOP"), help="frequency band, e.g. --band 10 100k")
    p.add_argument("--points", type=int, default=200, metavar="N", help="points per decade (default: 200)")
    p.add_argument("--csv", default="", metavar="FILE", help="write the spectral density to a CSV file, or - for the terminal")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
