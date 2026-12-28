"""What the commands share: arguments, tables and exit codes."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, Callable, Collection, Dict, Optional, Sequence

from . import bench
from .expr import ExprError, number
from .project import Project
from .values import normalize, parse_number, with_unit

PASS, FAIL, ERROR, UNVERIFIED = 0, 1, 2, 3  # exit codes of a command
Command = Callable[..., argparse.ArgumentParser]  # command(name, work, text) adds a command, see parser() in __main__.py
_RATING_IN_VALUE = re.compile(
    r"\+-|\+/-"
    r"|/\s*(?:\d+(?:\.\d*)?|\.\d+)\s*(?:[kmM]?[Vv]|[mM]?[Ww]|[mM]?[Aa])(?:[dDaA][cC])?(?![A-Za-z0-9])"
    r"|/\s*\d+\s*/\s*\d+\s*[Ww](?![A-Za-z0-9])"
    r"|[+-]\s*(?:\d+(?:\.\d*)?|\.\d+)\s*%"
)


def changes_in(rows: Sequence[str], option: str = "--set", example: str = "NAME=VALUE, for example --set R1=4.7k",
               read: Callable[[str], Any] = parse_number, words: Collection[str] = ()) -> Dict[str, Any]:
    """Read NAME=VALUE arguments. A name in words takes a text, such as SIG1.shape=square."""
    out: Dict[str, Any] = {}
    for row in rows:
        name, sign, text = row.partition("=")
        if not sign or not name.strip():
            raise ValueError("%s needs %s, not %r" % (option, example, row))
        name, text = name.strip(), text.strip()
        if text.startswith("{") or name in words:
            out[name] = text
            continue
        try:
            out[name] = read(text)
        except ValueError:
            raise ValueError("%s=%r is not a number. Examples: 4.7k, 100n, 1M." % (name, text)) from None
    return out


def open_project(args: argparse.Namespace) -> Project:
    project = Project(Path(args.project))
    rows = getattr(args, "set", None)
    if rows:
        known = bench.values(project.bench)

        def as_written(text: str) -> str:  # with its unit letter, which set_value checks
            if _RATING_IN_VALUE.search(normalize(text)):
                raise ValueError("rating or tolerance in %r" % text)
            number(text, known)
            return text

        changes = changes_in(rows, read=as_written, words=bench.word_values(project.bench))
        project.set_bench(bench.with_values(project.bench, changes, project.models), save=False)
    return project


def show(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def write_text_out(path: str, text: str) -> None:
    """Write text to a file, or to stdout when path is '-'."""
    if path == "-":
        sys.stdout.write(text)
        return
    target = Path(path)
    if target.exists() and not target.is_file():
        target.write_text(text, encoding="utf-8")
        return
    fd, tmp_name = tempfile.mkstemp(prefix=".kispice-", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if target.exists():
            shutil.copymode(str(target), str(tmp))
        else:
            os.chmod(str(tmp), 0o644)
        os.replace(str(tmp), str(target))
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def check_file_options(args: argparse.Namespace) -> None:
    """Check output options before running a command."""
    if getattr(args, "csv", None) == "-" and getattr(args, "json", False):
        raise ValueError("--csv - and --json both write to the terminal. Give --csv a file name.")
    for name in ("junit", "png", "html", "out"):
        if getattr(args, name, None) == "-":
            raise ValueError("--%s needs a file name, not -" % name)
    for name in ("junit", "png", "html", "csv", "out"):
        if name == "out" and args.command == "report" and args.show:
            continue
        value = getattr(args, name, None)
        if value and value != "-":
            parent = Path(value).parent
            if not parent.is_dir():
                raise ValueError("%s does not exist" % parent)


def _cell_width(text: str) -> int:
    total = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _cell_width(text))


def table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    widths = [max([_cell_width(h)] + [_cell_width(r[i]) for r in rows]) for i, h in enumerate(head)]
    for row in [head, ["-" * w for w in widths]] + list(rows):
        print("  ".join(_pad(c, w) for c, w in zip(row, widths)).rstrip())


def unit_text(value: Optional[float], unit: str) -> str:
    return "-" if value is None else with_unit(value, unit)


def analysis_in(args: argparse.Namespace, saved: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    step = getattr(args, "step", None)
    if step is not None and not args.tran:
        raise ValueError("--step can only be used with --tran.")
    if args.tran:
        if saved and saved.get("type") == "tran":
            out = dict(saved)
            out["stop"] = args.tran
            try:
                if number(out.get("start") or 0) >= number(args.tran):  # the saved start belongs to a longer run
                    out.pop("start", None)
            except ExprError:
                pass
        else:
            out = {"type": "tran", "stop": args.tran}
        if step is not None:
            try:
                max_step = number(step)
            except ExprError:
                raise ValueError("--step must be a positive finite time, for example 1u.") from None
            if not math.isfinite(max_step) or max_step <= 0.0:
                raise ValueError("--step must be a positive finite time, for example 1u.")
            out["max_step"] = max_step
        return out
    if getattr(args, "ac", None):
        return dict({"type": "ac", "start": args.ac[0], "stop": args.ac[1]}, **({"source": args.source} if args.source else {}))
    if getattr(args, "dc", None):
        return {"type": "dc", "source": args.dc[0], "start": args.dc[1], "stop": args.dc[2], "step": args.dc[3]}
    return None


def add_analysis(p: argparse.ArgumentParser, step: bool = False) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument("--tran", metavar="STOP", help="transient analysis up to STOP, for example 10m")
    group.add_argument("--ac", nargs=2, metavar=("START", "STOP"), help="AC analysis, for example --ac 10 1M")
    group.add_argument("--dc", nargs=4, metavar=("SOURCE", "START", "STOP", "STEP"), help="DC sweep of a source of the bench")
    p.add_argument("--source", default="", help="source of the AC analysis")
    if step:
        p.add_argument("--step", default=None, metavar="T", help="Longest time step for --tran, for example 1u.")
