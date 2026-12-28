"""Power balance: HTTP route and the command "power"."""

from __future__ import annotations

import argparse
import sys
from typing import Any, List, Optional

from ..api import Query, Route, one
from ..bench import values as bench_values
from ..expr import ExprError, number
from ..session import Session
from ..sim.analysis import Simulator, failure, operating_point
from ..sim.balance import power_balance
from ..terminal import PASS, Command, analysis_in, open_project, show, table, unit_text


def _time(s: Session, q: Query, name: str) -> Optional[float]:
    text = one(q, name)
    if text in (None, ""):
        return None
    with s.project.lock:
        return number(text, bench_values(s.project.bench))


def _balance(s: Session, m: Any, q: Query, b: Any) -> Any:
    run_id = int(m.group(1))
    run = s._run(run_id)
    if not run.steps or run.steps[0].result is None:
        raise ExprError("The run has no result.")
    low, high = _time(s, q, "from"), _time(s, q, "to")
    loads_raw = str(one(q, "loads", "") or "")
    loads = [x.strip() for x in loads_raw.split(",") if x.strip()]
    return power_balance(run.steps[0].result, loads, low, high).answer()


ROUTES: List[Route] = [
    ("GET", r"/api/runs/(\d+)/balance", _balance),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def power_cmd(args: argparse.Namespace) -> int:
    if not args.tran and (args.low is not None or args.high is not None):
        raise ValueError("--from and --to need --tran STOP; they have no effect on the DC operating point.")
    project = open_project(args)
    known = bench_values(project.bench)
    low = number(args.low, known) if args.low is not None else None
    high = number(args.high, known) if args.high is not None else None
    sim = Simulator()
    try:
        analysis = analysis_in(args, project.bench["analysis"])
        if analysis is not None:
            result = sim.run(project, analysis, None)
            try:
                if not result.ok:
                    raise failure("ngspice stopped before the end", project, result.deck, result.run)
                answer = power_balance(result, args.load or [], low, high).answer()
            finally:
                result.run.delete()
        else:
            point = operating_point(sim, project)
            answer = power_balance(point.result, args.load or [], low, high).answer()
            if project.bench["analysis"]["type"] == "tran":
                answer["notes"].append("The bench is a transient analysis; this is the power at the DC operating point. Use --tran STOP for the switching result.")
    finally:
        sim.close()
    if args.json:
        show(answer)
    else:
        print("Input:      %s" % unit_text(answer["input"], "W"))
        print("Loads:      %s" % unit_text(answer["loads"], "W"))
        print("Losses:     %s" % unit_text(answer["losses"], "W"))
        print("Efficiency: %s" % ("-" if answer["efficiency"] is None else "%.1f%%" % (100.0 * answer["efficiency"])))
        print("Error:      %s\n" % unit_text(answer["error"], "W"))
        rows = [[r["ref"], unit_text(r["watts"], "W"), "load" if r["load"] else ""] for r in answer["parts"]]
        if rows:
            table(["Part", "Power", "Role"], rows)
        if answer["unknown"]:
            print("\nUnknown: %s" % ", ".join(answer["unknown"]))
        for note in answer["notes"]:
            print("note: %s" % note, file=sys.stderr)
    return PASS


def add_commands(command: Command) -> None:
    p = command("power", power_cmd, "Show the power balance, losses and efficiency.")
    p.description = "Show the power balance, losses and efficiency. Error is unaccounted power. It can include 1 TΩ solver shunts that give nodes a DC path."
    p.add_argument("--tran", default="", metavar="STOP", help="transient analysis up to STOP, for example 10m")
    p.add_argument("--from", dest="low", default=None, metavar="T", help="start of the averaging window")
    p.add_argument("--to", dest="high", default=None, metavar="T", help="end of the averaging window")
    p.add_argument("--load", action="append", metavar="REF", help="part to count as a load (repeatable)")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
