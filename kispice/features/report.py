"""Problem report: its HTTP routes and the command "report"."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, List, Optional

from .. import log
from ..api import Query, Raw, Route, one
from ..project import Project
from ..report import MODEL_LICENCE_NOTE, NO_SEND_NOTE, build, make_zip, try_circuit
from ..session import USER_ERRORS, Session
from ..terminal import PASS, Command, table


def _flag(query: Query, name: str) -> bool:
    return str(one(query, name, "")).lower() in ("1", "true", "yes", "on")


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _report(s: Session, m: Any, q: Query, b: Any) -> Any:
    parts = build(s.project, session=s, files=_flag(q, "files"), models=_flag(q, "models"))
    return {"files": [{"name": name, "text": text} for name, text in parts.items()]}


def _report_zip(s: Session, m: Any, q: Query, b: Any) -> Any:
    parts = build(s.project, session=s, files=_flag(q, "files"), models=_flag(q, "models"))
    return Raw(make_zip(parts), "application/zip", "kispice-report.zip")


ROUTES: List[Route] = [
    ("GET", r"/api/report", _report),
    ("GET", r"/api/report/zip", _report_zip),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def report_cmd(args: argparse.Namespace) -> int:
    path = Path(args.project)
    target = Path(args.out) if args.out else Path("kispice-report.zip")
    if not args.show and target.exists() and not args.force:
        raise ValueError("%s already exists. Use --force to overwrite it." % target)
    project: Optional[Project] = None
    error = ""
    try:
        project = Project(path)
    except USER_ERRORS as exc:
        error = str(exc)
    except Exception as exc:
        code = log.failed(exc)
        error = "%s (%s)" % (exc, code)
    if project is not None:
        try_circuit(project)
    parts = build(project, files=args.files, models=args.models, project_path=path, error=error)
    if args.show:
        for name, content in parts.items():
            print("=== %s ===" % name)
            print(content, end="" if content.endswith("\n") else "\n")
        return PASS
    target.write_bytes(make_zip(parts))
    rows = [[name, str(len(content.encode("utf-8")))] for name, content in parts.items()]
    table(["File", "Bytes"], rows)
    print()
    print("Wrote %s" % target)
    if args.models:
        print(MODEL_LICENCE_NOTE)
    print(NO_SEND_NOTE)
    return PASS


def add_commands(command: Command) -> None:
    p = command("report", report_cmd, "Make a cleaned problem report.", tune=False)
    p.add_argument("-o", "--out", dest="out", default="", metavar="FILE.zip", help="write the zip to FILE.zip (default: kispice-report.zip)")
    p.add_argument("--files", action="store_true", help="include schematic, board and project files")
    p.add_argument("--models", action="store_true", help="include third-party model text in the deck")
    p.add_argument("--show", action="store_true", help="print the report and write nothing")
    p.add_argument("--force", action="store_true", help="overwrite FILE.zip if it exists")
