"""Loop gain analysis (Tian): HTTP job route and the command "loop"."""

from __future__ import annotations

import argparse
import sys
from typing import Any, List

from ..api import Query, Route, integer, need, real
from ..session import Job, Session
from ..sim.analysis import Simulator
from ..sim.loop import loop_csv, loop_gain
from ..terminal import PASS, Command, open_project, show, unit_text, write_text_out


def start_loop(s: Session, pin: str, start: float, stop: float, points: int = 40) -> Job:
    """Start a background loop gain job."""
    text = "Loop gain at %s" % pin

    def work(job: Job) -> dict:
        return loop_gain(s.sim, s.project, pin, start, stop, points, job.cancel).answer()

    return s.start("loop", text, work)


def _loop(s: Session, m: Any, q: Query, b: Any) -> Any:
    pin, _, _ = need(b, "pin", "start", "stop")
    start = real(b, "start")
    stop = real(b, "stop")
    if start is None or stop is None:
        raise ValueError("loop needs start and stop frequencies")
    points = integer(b, "points", 40)
    return start_loop(s, str(pin), start, stop, points).view()


ROUTES: List[Route] = [
    ("POST", r"/api/loop", _loop),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def loop_cmd(args: argparse.Namespace) -> int:
    project = open_project(args)
    sim = Simulator()
    try:
        answer = loop_gain(sim, project, args.pin, args.band[0], args.band[1], args.points).answer()
    finally:
        sim.close()
    if args.csv:
        write_text_out(args.csv, loop_csv(answer))
    if args.json:
        show(answer)
    elif args.csv == "-":
        for note in answer["notes"]:
            print("note: %s" % note, file=sys.stderr)
    else:
        print("Loop gain at %s (%s to %s)" % (answer["pin"], args.band[0], args.band[1]))
        print("Crossover:    %s" % unit_text(answer["crossover"], "Hz"))
        print("Phase margin: %s" % ("-" if answer["phase_margin"] is None else "%.1f deg" % answer["phase_margin"]))
        print("Gain margin:  %s" % ("-" if answer["gain_margin"] is None else "%.1f dB" % answer["gain_margin"]))
        for note in answer["notes"]:
            print("note: %s" % note, file=sys.stderr)
    return PASS


def add_commands(command: Command) -> None:
    p = command("loop", loop_cmd, "Measure the loop gain and stability margins at a pin using Tian's method.")
    p.add_argument("pin", metavar="PIN", help="pin where the loop is broken for AC, e.g. U1.6 or R1.1")
    p.add_argument("--band", required=True, nargs=2, metavar=("START", "STOP"), help="frequency band, e.g. --band 10 10M")
    p.add_argument("--points", type=int, default=40, metavar="N", help="points per decade (default: 40)")
    p.add_argument("--csv", default="", metavar="FILE", help="write magnitude and phase to a CSV file, or - for the terminal")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
