"""What the commands share: arguments, tables and exit codes."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence

from . import bench
from .project import Project
from .values import parse_number, with_unit

PASS, FAIL, ERROR, UNVERIFIED = 0, 1, 2, 3  # exit codes of a command
Command = Callable[..., argparse.ArgumentParser]  # command(name, work, text) adds a command, see parser() in __main__.py


def changes_in(rows: Sequence[str], option: str = "--set", example: str = "NAME=VALUE, for example --set R1=4.7k") -> Dict[str, Any]:
    """Read NAME=VALUE arguments."""
    out: Dict[str, Any] = {}
    for row in rows:
        name, sign, text = row.partition("=")
        if not sign or not name.strip():
            raise ValueError("%s needs %s, not %r" % (option, example, row))
        try:
            out[name.strip()] = parse_number(text.strip())
        except ValueError:
            out[name.strip()] = text.strip()
    return out


def open_project(args: argparse.Namespace) -> Project:
    project = Project(Path(args.project))
    changes = changes_in(getattr(args, "set", None) or [])
    if changes:
        project.set_bench(bench.with_values(project.bench, changes, project.models), save=False)
    return project


def show(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(head)]
    for row in [head, ["-" * w for w in widths]] + list(rows):
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def unit_text(value: Optional[float], unit: str) -> str:
    return "-" if value is None else with_unit(value, unit)


def analysis_in(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    if args.tran:
        return {"type": "tran", "stop": args.tran}
    if args.ac:
        return dict({"type": "ac", "start": args.ac[0], "stop": args.ac[1]}, **({"source": args.source} if args.source else {}))
    if args.dc:
        return {"type": "dc", "source": args.dc[0], "start": args.dc[1], "stop": args.dc[2], "step": args.dc[3]}
    return None


def add_analysis(p: argparse.ArgumentParser) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument("--tran", metavar="STOP", help="transient analysis up to STOP, for example 10m")
    group.add_argument("--ac", nargs=2, metavar=("START", "STOP"), help="AC analysis, for example --ac 10 1M")
    group.add_argument("--dc", nargs=4, metavar=("SOURCE", "START", "STOP", "STEP"), help="DC sweep of a source of the bench")
    p.add_argument("--source", default="", help="source of the AC analysis")
