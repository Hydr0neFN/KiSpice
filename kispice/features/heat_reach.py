"""How far ambient temperature or a tunable value can go before any part hits its limit."""

from __future__ import annotations

import argparse
import copy
import sys
from typing import Any, Dict, List, Optional, Tuple

from .. import kicad
from ..api import Problem, Query, Route, as_object, real
from ..expr import number
from ..ngspice.engine import Cancelled
from ..session import Job, Session
from ..sim.analysis import Simulator
from ..sim.heat_reach import _describe_target, reach
from ..terminal import FAIL, PASS, UNVERIFIED, Command, open_project, show, table
from ..values import with_unit


class HeatReach:
    """The last heat reach study of a session."""

    def __init__(self, session: Session):
        self.session = session
        self._last: Optional[Tuple[Dict[str, Any], Any]] = None

    def _mark(self) -> Any:
        """Return all that the heat reach result depends on."""
        p = self.session.project
        return self.session.circuit, copy.deepcopy(p.bench["heat"]), copy.deepcopy(p.bench["analysis"]), kicad.fingerprint([p.board_path]) if p.board_path.exists() else ""

    def start(self, what: str = "ambient", margin: float = 0.0, low: Optional[float] = None, high: Optional[float] = None) -> Job:
        """Start a background job that searches how far what can move."""
        with self.session.project.lock:
            mark, bench = self._mark(), copy.deepcopy(self.session.project.bench)
        label = "Ambient limit" if what == "ambient" else "Limit for %s" % what

        def work(job: Job) -> Dict[str, Any]:
            def tell(text: str, share: float) -> None:
                job.text = text
                job.progress(share, 1.0)

            found = reach(self.session.sim, self.session.project.snapshot(bench), what, margin=margin, low=low, high=high, progress=tell, cancel=job.cancel)
            found["summary"] = summary_line(found)
            with self.session.project.lock:
                if job.cancel.is_set() or mark[0] != self.session.circuit:
                    raise Cancelled("a newer bench is in use")
                self._last = found, mark
            job.text = ""
            return found

        return self.session.start("heat_reach", label, work)

    def answer(self) -> Dict[str, Any]:
        """Return the last heat reach study. stale: the bench or the board changed after it."""
        with self.session.project.lock:
            if self._last is None:
                return {"ready": False}
            found, mark = self._last
            return dict(found, ready=True, stale=mark != self._mark())


def _val_text(value: Optional[float], unit: str) -> str:
    if value is None:
        return "-"
    if unit == "degC":
        return "%.0f degC" % value if abs(value - round(value)) < 0.05 else "%.1f degC" % value
    return with_unit(value, unit) if unit else "%.3g" % value


def summary_line(answer: Dict[str, Any]) -> str:
    """Return one plain sentence summarizing a reach() result."""
    what = answer["what"]
    unit = answer.get("unit") or ""
    target = "ambient" if what == "ambient" else "for %s" % what
    val = answer.get("value")
    first_bad = answer.get("first_bad")
    lim = answer.get("limits_by")
    good = answer.get("good", True)

    incomplete = "" if answer.get("complete", True) else "Not complete: "
    prefix = "" if good else "The bench as it is now is not good. "
    stopped = bool(answer.get("stopped"))
    n_trials = len(answer.get("trials") or ())
    if val is None and first_bad is None:
        if stopped:
            head = "Stopped after %d trials. No limit was found %s." % (n_trials, target)
        else:
            head = "All parts stay below their limits across the whole range %s." % target
    elif answer.get("end") == "all_good":
        head = "All parts stay below their limits up to %s %s, the end of the range. No limit was found." % (_val_text(val, unit), target)
    elif val is None:
        head = ("Stopped after %d trials. " % n_trials if stopped else "") + ("No good value was found %s." % target)
    elif first_bad is not None:
        direction = "up to" if first_bad > val else "down to"
        stop_text = "Stopped after %d trials. " % n_trials if stopped else ""
        head = "%sAll parts stay below their limits %s %s %s." % (stop_text, direction, _val_text(val, unit), target)
    elif stopped:
        direction = "down to" if (answer.get("start") is not None and val < answer["start"]) else "up to"
        head = "Stopped after %d trials. All parts stay below their limits %s %s %s." % (n_trials, direction, _val_text(val, unit), target)
    elif answer["start"] is not None and val < answer["start"]:
        head = "All parts stay below their limits down to %s %s." % (_val_text(val, unit), target)
    else:
        head = "All parts stay below their limits up to %s %s." % (_val_text(val, unit), target)

    tail = ""
    if lim and lim.get("ref"):
        lim_text = _val_text(lim.get("limit"), "degC") if lim.get("limit") is not None else "unknown limit"
        typ = " typical" if lim.get("typical") else ""
        verb = "is above" if val is None else "is the first at"
        tail = " %s %s its limit (%s%s)." % (lim["ref"], verb, lim_text, typ)
    return incomplete + prefix + head + tail


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _post_reach(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = as_object(b)
    what = str(b.get("what") or "ambient").strip()
    if not what:
        raise Problem(400, "what must be 'ambient' or a tunable name")
    margin = real(b, "margin", 0.0)
    if margin is None:
        margin = 0.0
    low = real(b, "low")
    high = real(b, "high")
    with s.project.lock:
        bench, models = copy.deepcopy(s.project.bench), s.project.models
    try:
        _describe_target(bench, models, what, low, high)
    except ValueError as exc:
        raise Problem(400, str(exc)) from None
    return s.part(HeatReach).start(what, margin=margin, low=low, high=high).view()


def _get_reach(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.part(HeatReach).answer()


ROUTES: List[Route] = [
    ("GET", r"/api/heat/reach", _get_reach),
    ("POST", r"/api/heat/reach", _post_reach),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def _opt_number(text: Optional[str]) -> Optional[float]:
    return None if text in (None, "") else float(number(text))


def heat_reach(args: argparse.Namespace) -> int:
    project = open_project(args)
    margin = _opt_number(args.margin)
    if margin is None:
        margin = 0.0
    low = _opt_number(args.low)
    high = _opt_number(args.high)
    sim = Simulator()
    try:
        answer = reach(sim, project, args.what, margin=margin, low=low, high=high)
    finally:
        sim.close()

    answer["summary"] = summary_line(answer)
    if args.json:
        show(answer)
    else:
        print(answer["summary"])
        unit = answer.get("unit") or ""
        rows = [
            [
                _val_text(t["value"], unit),
                t["state"],
                t["worst"] or "-",
                "-" if t["temperature"] is None else "%.1f degC" % t["temperature"],
                "-" if t["limit"] is None else "%.1f degC" % t["limit"],
            ]
            for t in answer["trials"]
        ]
        if rows:
            print()
            table(["Value", "State", "Worst", "Temp", "Limit"], rows)
        for text in answer["notes"]:
            print("note: %s" % text, file=sys.stderr)

    if not answer["good"]:
        return FAIL
    typical = bool((answer.get("limits_by") or {}).get("typical")) or any(t.get("typical") for t in answer.get("trials") or ())
    if not answer["complete"] or typical:
        return UNVERIFIED
    return PASS


def add_commands(command: Command) -> None:
    p = command("heat-reach", heat_reach, "Find the highest ambient temperature or furthest tunable value before any part hits its limit. Exit code: 0 good and complete, 1 bench not good, 2 error, 3 incomplete or typical limit.")
    p.add_argument("--what", default="ambient", metavar="NAME", help="ambient (default), or a tunable name such as LOAD1.ohms or RLOAD")
    p.add_argument("--margin", default="0", metavar="K", help="keep this margin below each limit in K (default: 0)")
    p.add_argument("--low", default=None, metavar="X", help="lowest value to search")
    p.add_argument("--high", default=None, metavar="Y", help="highest value to search")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
