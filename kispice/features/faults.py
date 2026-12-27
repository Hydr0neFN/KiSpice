"""The first power-on and the fault finder."""

from __future__ import annotations

from typing import Any, Dict, List

from ..api import Query, Route, as_object, real
from ..ngspice.engine import EngineError
from ..session import Job, Session
from ..sim.faults import FaultFinder, bring_up


class Finder:
    """Keeps the fault finder of a session, with the runs that it already has."""

    def __init__(self, session: Session):
        self.finder = FaultFinder(session.sim, session.project)


def start_find(s: Session, seconds: float = 60.0) -> Job:
    """Look for a single fault that explains the readings."""
    finder = s.part(Finder).finder
    return s.start("find", "Fault finder", lambda job: finder.search(job.cancel, job.progress, seconds))


def first_power(s: Session) -> List[Dict[str, Any]]:
    """Return the voltages to expect, in the order for a first power-up."""
    with s.project.lock:
        if s.point is None:
            raise EngineError("The list needs an operating point. %s" % s.op.get("error", ""))
    margins = s.part(Finder).finder.margins()
    with s.project.lock:
        if s.point is None:
            raise EngineError("The list needs an operating point. %s" % s.op.get("error", ""))
        return bring_up(s.project, s.point, margins)


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _find(s: Session, m: Any, q: Query, b: Any) -> Any:
    return start_find(s, real(as_object(b), "seconds") or 60.0).view()


def _bring_up(s: Session, m: Any, q: Query, b: Any) -> Any:
    return first_power(s)


ROUTES: List[Route] = [
    ("GET", r"/api/debug/bringup", _bring_up),
    ("POST", r"/api/debug/find", _find),
]
