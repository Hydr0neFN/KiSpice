"""The command line of KiSpice: python3 -m kispice COMMAND."""

from __future__ import annotations

import argparse
import errno
import os
import re
import signal
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from xml.sax.saxutils import escape, quoteattr

from . import __version__, log, report
from . import features as _features
from .kicad.schematic import find_root
from .ngspice.engine import EngineError
from .parts.attach import MODEL_ENDINGS
from .project import LTSPICE, Project
from .session import USER_ERRORS, Session, _text
from .sim.analysis import Simulator, operating_point, solver_messages
from .sim.checks import limits_text, preflight, stress
from .sim.heat_checks import run_all_checks
from .terminal import ERROR, FAIL, PASS, UNVERIFIED, add_analysis, analysis_in, check_file_options, open_project, show, table, unit_text, write_text_out

_ENDS = [name for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]


# ---- commands --------------------------------------------------------------------------------------------------------------------

def _end(number: int, frame: Any) -> None:
    """Treat the end of the terminal or a kill like Ctrl+C. The clean-up must not stop half-way, so more signals have no effect."""
    for name in _ENDS:
        signal.signal(getattr(signal, name), signal.SIG_IGN)
    raise KeyboardInterrupt


def open_page(args: argparse.Namespace) -> int:
    from .kicad.link import Link
    from .server import OpenProject, Server

    folder = os.environ.pop("KISPICE_CHDIR", "")  # set by the button in KiCad
    if folder:
        sys.path[0] = os.path.abspath(sys.path[0])  # a later import must not look in the project folder
        os.chdir(folder)
    place = OpenProject(find_root(Path(args.project)))
    url = place.find()
    if url:
        print("KiSpice already shows %s at %s" % (Path(place.root).stem, url), flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        return 0
    for name in _ENDS:
        if signal.getsignal(getattr(signal, name)) != signal.SIG_IGN:  # nohup ignores SIGHUP
            signal.signal(getattr(signal, name), _end)
    session = Session(Project(Path(args.project)))
    try:
        if not args.no_link:
            session.link = Link(session).start()
        unavailable = (errno.EADDRINUSE, errno.EACCES, 10048, 10013)
        for port in (args.port,) if args.port else (*range(17431, 17441), 0):
            try:
                server = Server(session, port, args.verbose, args.idle)
                break
            except OSError as exc:
                if not args.port and port and (exc.errno in unavailable or getattr(exc, "winerror", None) in unavailable):
                    continue
                raise EngineError("KiSpice cannot use port %d: %s" % (port, exc.strerror or exc)) from exc
        session.refresh()
        place.note(server.url)
        print("KiSpice shows %s at %s" % (session.project.name, server.url), flush=True)
        if not args.no_browser:
            webbrowser.open(server.url)
        try:
            server.run()
        finally:
            place.forget()
    finally:
        session.close()
    return 0


def op(args: argparse.Namespace) -> int:
    project = open_project(args)
    sim = Simulator()
    try:
        point = operating_point(sim, project, causes=True)
        warnings = preflight(project, point)
        stressed = stress(project, point.result, point.lost)
        attempt = point.result.attempt
        log = point.result.run
    finally:
        sim.close()
    code = ERROR if any(w["level"] == "error" for w in warnings) else 0
    if args.json:
        show(dict(point.answer(), warnings=warnings, stress=stressed, attempt=attempt, log=log.messages()))
        for w in warnings:
            if w["level"] == "error":
                print("error: %s" % w["text"], file=sys.stderr)
        return code
    found = point.answer()
    word = lambda v, unit: "unknown" if v is None else "0 V" if unit == "V" and abs(v) < 1e-12 else unit_text(v, unit)  # noqa: E731
    table(["Net", "Voltage"], [[net, "floating" if net in point.floating else word(v, "V") + (" (pin not connected)" if net.startswith("unconnected-(") else "")] for net, v in sorted(found["voltages"].items())])
    if found["supplies"]:
        print()
        table(["Supply", "Voltage", "Current", "Power"], [[n, word(s["volts"], "V"), word(s["amps"], "A"), word(s["watts"], "W")] for n, s in found["supplies"].items()])
    hot = sorted(((ref, w) for ref, w in found["powers"].items() if w is not None and abs(w) > 1e-9), key=lambda x: -abs(x[1]))[:15]
    if hot:
        print()
        table(["Part", "Value", "Power"], [[ref, project.design.components[ref].value, unit_text(w, "W")] for ref, w in hot])
    for w in warnings:
        print("%s: %s" % (w["level"], w["text"]), file=sys.stderr)
    for row in stressed:
        print("warning: %s" % row["text"], file=sys.stderr)
    if attempt:
        print("warning: ngspice stopped with the normal settings. It ran with %s." % attempt, file=sys.stderr)
    for message in solver_messages(log):
        print("warning: ngspice: %s" % message, file=sys.stderr)
    return code


def run(args: argparse.Namespace) -> int:
    if args.points is not None:
        if not args.ac:
            raise ValueError("--points can only be used with --ac.")
        if not 1 <= args.points <= 1000:
            raise ValueError("--points must be between 1 and 1000.")
    if args.step is not None and not args.tran:
        raise ValueError("--step can only be used with --tran.")
    project = open_project(args)
    given = analysis_in(args, project.bench["analysis"])
    if args.points is not None:
        given["points"] = args.points
    session = Session(project, watch=False)
    try:
        analysis = session.analysis_of(given)
        if analysis["type"] == "op":
            raise ValueError("The bench has no analysis with a trace. Use --tran, --ac or --dc, or the command op.")
        own = list(session.project.bench["probes"])
        names = list(args.trace or own)
        if args.csv and not names:
            raise ValueError("The bench has no probes. Use --trace EXPR.")
        session.project.bench["probes"] = list(args.measure or []) + (names if args.csv else list(args.trace or [])) or own
        job = session.start_run(analysis)
        job.finished.wait()
        if job.status != "done" or not job.result:
            print("error: %s" % job.text, file=sys.stderr)
            print("\n".join(job.log[-20:]), file=sys.stderr)
            return ERROR
        number = job.result["run"]
        rows = session.values(number, args.measure or [])
        result = session._run(number).steps[0].result
        warnings = [w for w in preflight(session.project, analysis=analysis) if w["level"] != "info"]
        deck_warnings = list(result.deck.warnings) if result else []
        attempt = result.attempt if result else ""
        messages = solver_messages(result.run) if result else []
        if args.csv:
            write_text_out(args.csv, session.csv(number, names))
        if args.json:
            show({"analysis": analysis, "error": job.result["error"],
                  "values": [{**{"expr": r["expr"], "value": r["values"][0], "unit": r["unit"], "error": r["error"]}, **({"notes": r["notes"]} if r.get("notes") else {})} for r in rows],
                  "warnings": warnings + [{"level": "warning", "text": w} for w in deck_warnings], "attempt": attempt, "log": messages})
            for r in rows:
                if r["error"]:
                    print("error: %s: %s" % (r["expr"], r["error"]), file=sys.stderr)
        else:
            out_stream = sys.stderr if args.csv == "-" else sys.stdout
            for r in rows:
                if r["error"]:
                    print("error: %s: %s" % (r["expr"], r["error"]), file=sys.stderr)
                else:
                    print("%s = %s" % (r["expr"], unit_text(r["values"][0], r["unit"] or "")), file=out_stream)
                    for note in r.get("notes") or ():
                        print("note: %s: %s" % (r["expr"], note), file=sys.stderr)
            for w in warnings:
                print("%s: %s" % (w["level"], w["text"]), file=sys.stderr)
            for w in deck_warnings:
                print("warning: %s" % w, file=sys.stderr)
            if attempt:
                print("warning: ngspice stopped with the normal settings. It ran with %s." % attempt, file=sys.stderr)
            for message in messages:
                print("warning: ngspice: %s" % message, file=sys.stderr)
        if job.result["error"]:
            print("error: %s" % job.result["error"], file=sys.stderr)
        return ERROR if job.result["error"] or any(r["error"] for r in rows) or any(w["level"] == "error" for w in warnings) else 0
    finally:
        session.close()


def parts(args: argparse.Namespace) -> int:
    project = open_project(args)
    rows = []
    for ref, comp in project.design.components.items():
        m = project.models.get(ref)
        rows.append({"ref": ref, "value": comp.value, "model": m.title if m else "", "origin": m.origin if m else "", "open": bool(m and m.is_open), "problem": m.issue if m else ""})
    if args.json:
        show(rows)
    else:
        table(["Part", "Value", "Model", "Origin", "Problem"], [[r["ref"], r["value"][:24], r["model"][:44], r["origin"], r["problem"][:70]] for r in rows])
    return 0


def check(args: argparse.Namespace) -> int:
    start = time.monotonic()
    project = open_project(args)
    if not project.bench["checks"]:
        print("error: the bench of %s has no checks. Add them in the tab Checks." % project.name, file=sys.stderr)
        return ERROR
    sim = Simulator()
    try:
        rows = run_all_checks(sim, project)
    finally:
        sim.close()
    if args.junit:
        Path(args.junit).write_text(junit(project.name, rows, time.monotonic() - start, args.allow_generic), encoding="utf-8")
    if args.json:
        show(rows)
    else:
        for r in rows:
            print(check_line(r))
    found = {r["status"] for r in rows}
    if "error" in found:
        return ERROR
    if "fail" in found:
        return FAIL
    return UNVERIFIED if "unverified" in found and not args.allow_generic else PASS


def check_line(row: Dict[str, Any]) -> str:
    """Return the result of a check as one line of text."""
    if row["value"] is None:
        text = row["text"]
    else:
        text = "%s (limit: %s)" % (unit_text(row["value"], row["unit"]), limits_text(row))
        if row["status"] == "unverified":
            text += ", " + row["text"]
        elif row.get("heat") and row["text"]:
            text += ", " + row["text"]
    return "%-10s  %s: %s" % (row["status"].upper(), row["name"], text)


def junit(name: str, rows: List[Dict[str, Any]], seconds: float, allow_generic: bool) -> str:
    """Return the rows of the checks as a JUnit report."""
    out = []
    for r in rows:
        status, text = r["status"], quoteattr(r["text"] or r["status"])
        inner = {"fail": "<failure message=%s/>" % text, "error": "<error message=%s/>" % text}.get(status, "")
        if status == "unverified" and not allow_generic:
            inner = "<skipped message=%s/>" % text
        inner += "<system-out>%s = %s %s</system-out>" % (escape(r["expr"]), "-" if r["value"] is None else "%.9g" % r["value"], escape(r["text"] or ""))
        out.append("    <testcase classname=%s name=%s>%s</testcase>" % (quoteattr("kispice.%s" % name), quoteattr(r["name"]), inner))
    count = {s: sum(r["status"] == s for r in rows) for s in ("fail", "error", "unverified")}
    head = 'tests="%d" failures="%d" errors="%d" skipped="%d" time="%.3f"' % (len(rows), count["fail"], count["error"], 0 if allow_generic else count["unverified"], seconds)
    return '<?xml version="1.0" encoding="UTF-8"?>\n<testsuites>\n  <testsuite name=%s %s>\n%s\n  </testsuite>\n</testsuites>\n' % (quoteattr(name), head, "\n".join(out))


def deck(args: argparse.Namespace) -> int:
    project = open_project(args)
    built = project.deck(analysis_in(args, project.bench["analysis"]))
    sys.stdout.write(built.text())
    for text in built.warnings:
        print("warning: %s" % text, file=sys.stderr)
    return 0


_MODEL_STATES = {
    "binary": "compiled, only for LTspice",
    "encrypted": "encrypted, only for LTspice",
    "missing": "no model file",
}


def _symbol_ref(sym_file: Path, symbol_name: str) -> str:
    """Return the Reference prefix written in sym_file for symbol_name."""
    text = sym_file.read_text(encoding="utf-8", errors="replace")
    _, _, name = symbol_name.partition(":")
    start = text.find('\t(symbol "%s"' % name)
    if start < 0:
        start = text.find("\t(symbol %s" % name)
    if start >= 0:
        found = re.search(r'\(property\s+"Reference"\s+"([^"]+)"', text[start:])
        if found:
            return found.group(1)
    return "U"


def search(args: argparse.Namespace) -> int:
    if LTSPICE.folder is None:
        raise LookupError(LTSPICE.missing())
    rows = LTSPICE.search(args.text, args.limit)
    problems = [LTSPICE.problem(r) for r in rows]
    if args.json:
        show([dict(r._asdict(), problem=text) for r, text in zip(rows, problems)])
    elif rows:
        table(["Name", "Type", "State", "Model", "Description"], [[r.name, r.mtype or r.kind, _MODEL_STATES.get(r.status, r.status) if r.status != "text" else "no translation" if text else "usable",
               ("%s %s" % (r.model, r.params)).strip()[:40] if r.params or r.model != r.name else "", r.description[:70]] for r, text in zip(rows, problems)])
    else:
        print("The LTspice library has no model with %r." % args.text)
    return 0 if rows else 1


def add(args: argparse.Namespace) -> int:
    from .ltspice.symgen import add_part

    folder = find_root(Path(args.project)).parent
    is_file = Path(args.model).suffix.lower() in MODEL_ENDINGS
    got = add_part(folder, LTSPICE, args.name if is_file else args.model, str(Path(args.model).expanduser().resolve()) if is_file else "", args.symbol, args.ref)
    print("New symbol: %s" % got["symbol"])
    print("Files: %s" % ", ".join(got["files"]))
    for note in got["notes"]:
        print("note: %s" % note)
    if not args.ref:
        prefix = _symbol_ref(folder / got["files"][1], got["symbol"])
        print("Reference prefix: %s. Use --ref LETTERS to choose another, for example --ref FB." % prefix)
    if got["new_library"]:
        print("Open the project again in KiCad, so that it reads the new symbol library.")
    print("Place %s in KiCad and check the pin order against the data sheet." % got["symbol"])
    return 0


def _ltspice_doctor_row(ok: Optional[bool], text: str):
    from .ltspice.library import database_info

    info = database_info()
    if info is not None:
        if info.folder is not None:
            detail = "%s -> %s (%d files, %d skipped)" % (info.db, info.folder, info.files, info.skipped)
            if info.reason:
                detail += " - " + info.reason
            return (True, detail)
        return (False, "%s: %s" % (info.db, info.reason or "cannot read database"))
    return (ok, text)


def doctor(args: argparse.Namespace) -> int:
    """Test everything that KiSpice needs."""
    print("KiSpice %s, Python %s on %s" % (__version__, sys.version.split()[0], sys.platform))
    rows = report.doctor_rows()
    for ok, name, text in rows:
        if name == "LTspice library":
            ok, text = _ltspice_doctor_row(ok, text)
        print("%-5s %-22s %s" % ({True: "ok", False: "FAIL", None: "-"}[ok], name, text))
    good = all(ok is not False for ok, name, _ in rows if name in ("kicad-cli", "simulation"))
    return 0 if good else ERROR


RELEASES = "https://github.com/Hydr0neFN/KiSpice/releases"


def update(args: argparse.Namespace) -> int:
    """Name the newest version and the step that installs it. Changes nothing."""
    import json
    import urllib.request

    from . import remove

    newest = ""
    try:
        with urllib.request.urlopen("https://api.github.com/repos/Hydr0neFN/KiSpice/releases/latest", timeout=10) as answer:
            tag = str(json.loads(answer.read().decode("utf-8"))["tag_name"])
        newest = tag[1:] if re.fullmatch(r"v\d+(\.\d+)+", tag) else ""
    except (OSError, ValueError, KeyError, TypeError):
        pass
    print("Installed: KiSpice %s" % __version__)
    if not newest:
        print("The newest version is unknown, because GitHub did not answer. See %s/latest" % RELEASES)
        return ERROR
    if [int(n) for n in newest.split(".")] <= [int(n) for n in __version__.split(".")]:
        print("This is the newest version.")
        return 0
    print("Newest:    KiSpice %s" % newest)
    source = "https://github.com/Hydr0neFN/KiSpice/archive/refs/tags/v%s.zip" % newest
    if remove.is_plugin_prefix():
        if os.name == "nt":
            print("Update: close KiCad, then download this file and open it: %s/latest/download/KiSpice-Setup.exe" % RELEASES)
        else:
            print("Update: close KiCad, then run: curl -LsSf %s/latest/download/install.sh | sh" % RELEASES)
    elif remove.is_pipx_prefix():
        print("Update: pipx install --force %s" % source)
    elif remove.is_uv_prefix():
        print("Update: uv tool install --force %s" % source)
    else:
        print("Update: python -m pip install --upgrade %s" % source)
    return 0


def install_button(args: argparse.Namespace) -> int:
    """Put the button of KiSpice in KiCad, or update or repair it."""
    import tempfile
    import zipfile

    from . import install

    with tempfile.TemporaryDirectory(prefix="kispice-tmp-") as folder:
        try:
            source = install.source(args.package, Path(folder))
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            print("error: no files to install: %s" % exc, file=sys.stderr)
            return ERROR
        code, lines = install.install(source, force=args.force)
    print("\n".join(lines), file=sys.stderr if code else sys.stdout)
    if not code:
        print("Start KiCad, open a schematic and click the button of KiSpice. The first start needs the internet and about a minute.")
    return code


def _remove_program(command: str) -> str:
    """Run the command that removes the program. Returns what the user must do by hand, or ''."""
    import shutil
    import subprocess

    parts = command.split()
    tool = shutil.which(parts[0]) if parts and parts[0] in ("uv", "pipx") and os.name != "nt" else None  # Windows cannot delete a program that runs
    if not tool:
        return command
    try:
        done = subprocess.run([tool] + parts[1:], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return command
    return "" if done.returncode == 0 else command


def uninstall(args: argparse.Namespace) -> int:
    """Remove KiSpice from this computer."""
    from . import remove

    p = remove.plan(delete=args.delete or ())
    print(remove.format_plan(p))
    if args.dry_run:
        return 0
    if p["kicad_running"] and p["has_plugin"]:
        print("Close KiCad first.", file=sys.stderr)
        return ERROR
    if not args.yes:
        if not sys.stdin.isatty():
            print("error: no terminal. Run with --yes to remove without a question.", file=sys.stderr)
            return ERROR
        answer = input("Remove KiSpice? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
    if p["prefix_will_go"] or p["plugin_will_go"]:  # this Python must go too: another process does it
        url = remove.start_helper(delete=args.delete or ())
        print("\nKiSpice removes itself when this command has ended. The result: %s" % url)
        return 0
    result = remove.execute(delete=args.delete or ())
    if "refused" in result:
        print(result["refused"], file=sys.stderr)
        return ERROR
    good = not result["failed"] and not result["change_failed"]
    command = str(result.get("uninstall_command") or "")
    left = _remove_program(command) if good and command else command
    if command and not left:
        result = dict(result, removed=list(result["removed"]) + ["the program (%s)" % command])
    print()
    print(remove.format_result(dict(result, uninstall_command=left, notes=[n for n in result["notes"] if n not in p["notes"]])))  # the plan above has the other notes
    return 0 if good else 1


# ---- arguments -------------------------------------------------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="kispice", description="A virtual test bench for KiCad projects.")
    top.add_argument("--version", action="version", version="KiSpice %s" % __version__)
    commands = top.add_subparsers(dest="command", metavar="COMMAND")

    def command(name: str, work: Callable[[argparse.Namespace], int], text: str, project: bool = True, tune: bool = True) -> argparse.ArgumentParser:
        p = commands.add_parser(name, help=text, description=text)
        p.set_defaults(work=work)
        if project:
            p.add_argument("project", nargs="?", default=".", help="project folder, .kicad_pro, .kicad_sch or .kicad_pcb (default: this folder)")
        if project and tune:
            p.add_argument("--set", action="append", metavar="NAME=VALUE", help="use another value, for example R1=4.7k or PSU1.volts=9 (the bench file does not change)")
        return p

    p = command("open", open_page, "Open a project in the browser.", tune=False)
    p.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (0: try 17431–17440, then a free port)")
    p.add_argument("--no-browser", action="store_true", help="print the address only")
    p.add_argument("--no-link", action="store_true", help="do not connect to the PCB editor")
    p.add_argument("--idle", type=float, default=0.0, metavar="S", help="stop S seconds after the last page closed")
    p.add_argument("--verbose", action="store_true", help="print each request")
    p = command("op", op, "Print the operating point: voltages, supply currents and power.")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p = command("run", run, "Run an analysis and print measurements.")
    add_analysis(p, step=True)
    p.add_argument("--points", type=int, default=None, metavar="N", help="points per decade for --ac (1 to 1000, default: 50)")
    p.add_argument("--measure", action="append", metavar="EXPR", help='number to print, for example "max(V(OUT))"')
    p.add_argument("--trace", action="append", metavar="EXPR", help="trace for the CSV file (default: the probes of the bench)")
    p.add_argument("--csv", metavar="FILE", help="write the traces to FILE, or - for the terminal")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p = command("check", check, "Run the checks of the bench. Exit code: 0 pass, 1 fail, 2 error, 3 in range but it depends on generic models.")
    p.add_argument("--junit", metavar="FILE", help="write a JUnit report")
    p.add_argument("--allow-generic", action="store_true", help="accept results that depend on generic models")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    for feature in _features.FEATURES:
        if hasattr(feature, "add_commands"):
            feature.add_commands(command)
    p = command("parts", parts, "List the parts and their models.")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p = command("deck", deck, "Print the circuit for ngspice.")
    add_analysis(p)
    p = command("search", search, "Search the LTspice library.", project=False)
    p.add_argument("text", help="words to search for")
    p.add_argument("--limit", type=int, default=50, help="most results to show (default: 50)")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
    p = commands.add_parser("import", help="Make a KiCad symbol from an LTspice model, a SPICE file or a Touchstone file.",
                            description="Make a KiCad symbol with a simulation model from an LTspice model, a SPICE file or a Touchstone file (.s2p).")
    p.set_defaults(work=add)
    p.add_argument("model", help="name of an LTspice model, or a model file")
    p.add_argument("project", nargs="?", default=".", help="project folder (default: this folder)")
    p.add_argument("--name", default="", help="name of the model when the file holds more than one. For a Touchstone file: series, shunt or ports")
    p.add_argument("--symbol", default="", metavar="FILE.asy", help="LTspice symbol that gives the pin names")
    p.add_argument("--ref", default="", metavar="LETTERS", help="letters of the reference, for example FB. A Touchstone file of an FB, L or R gets a model that conducts DC")
    command("doctor", doctor, "Test the installation.", project=False)
    command("update", update, "Show the newest version and how to get it. Changes nothing.", project=False)
    p = commands.add_parser("install", help="Put the button of KiSpice in KiCad, or update or repair it.", description="Put the button of KiSpice in KiCad, or update or repair it. "
                            "Exit code: 0 done, 2 error, 3 a newer version is installed, 4 KiCad is open, 5 no KiCad.")
    p.set_defaults(work=install_button)
    p.add_argument("--from", dest="package", type=Path, metavar="FILE", help="KiSpice-kicad.zip on this computer (default: the release of this version)")
    p.add_argument("--force", action="store_true", help="also replace a newer version")
    p = commands.add_parser("uninstall", aliases=["remove"], help="Remove KiSpice from this computer.", description="Remove KiSpice from this computer.")
    p.set_defaults(work=uninstall)
    p.add_argument("--dry-run", action="store_true", help="print what would change and change nothing")
    p.add_argument("--yes", action="store_true", help="remove without asking and keep user files")
    p.add_argument("--delete", action="append", choices=("bench", "backups", "models"), default=[], metavar="GROUP", help="also delete bench, backups or models (repeatable)")
    return top


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"  # Windows: never start a program from the current folder, which can be a project of another person
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    top = parser()
    args = top.parse_args(argv)
    if not args.command:
        top.print_help()
        return ERROR
    try:
        check_file_options(args)
        return int(args.work(args))
    except USER_ERRORS as exc:
        print("error: %s" % _text(exc), file=sys.stderr)
        return ERROR
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        code = log.failed(exc)
        print("error: %s" % log.fault_text(code), file=sys.stderr)
        return ERROR


if __name__ == "__main__":
    os.environ.pop("PYTHONPATH", None)
    sys.exit(main())
