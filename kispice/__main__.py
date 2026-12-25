"""The command line of KiSpice: python3 -m kispice COMMAND."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from xml.sax.saxutils import escape, quoteattr

from . import __version__, bench, kicad
from .kicad.schematic import find_root
from .ngspice.engine import GET_CODE_MODELS, EngineError
from .parts.attach import MODEL_ENDINGS
from .project import LTSPICE, Project
from .session import USER_ERRORS, Session, _text
from .sim.analysis import Simulator, operating_point
from .sim.heat import work_out
from .sim.checks import limits_text, preflight, run_checks
from .values import parse_number, with_unit

PASS, FAIL, ERROR, UNVERIFIED = 0, 1, 2, 3  # exit codes of the command check
_ENDS = [name for name in ("SIGTERM", "SIGHUP") if hasattr(signal, name)]


def _changes(rows: Sequence[str]) -> Dict[str, Any]:
    """Read NAME=VALUE arguments."""
    out: Dict[str, Any] = {}
    for row in rows:
        name, sign, text = row.partition("=")
        if not sign or not name.strip():
            raise ValueError("--set needs NAME=VALUE, for example --set R1=4.7k, not %r" % row)
        try:
            out[name.strip()] = parse_number(text.strip())
        except ValueError:
            out[name.strip()] = text.strip()
    return out


def _project(args: argparse.Namespace) -> Project:
    project = Project(Path(args.project))
    changes = _changes(getattr(args, "set", None) or [])
    if changes:
        project.set_bench(bench.with_values(project.bench, changes, project.models), save=False)
    return project


def _show(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(head)]
    for row in [head, ["-" * w for w in widths]] + list(rows):
        print("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip())


def _unit(value: Optional[float], unit: str) -> str:
    return "-" if value is None else with_unit(value, unit)


# ---- commands --------------------------------------------------------------------------------------------------------------------

def _end(number: int, frame: Any) -> None:
    """Treat the end of the terminal or a kill like Ctrl+C. The clean-up must not stop half-way, so more signals have no effect."""
    for name in _ENDS:
        signal.signal(getattr(signal, name), signal.SIG_IGN)
    raise KeyboardInterrupt


def open_page(args: argparse.Namespace) -> int:
    from .kicad.link import Link
    from .server import OpenProject, Server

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
        try:
            server = Server(session, args.port, args.verbose, args.idle)
        except OSError as exc:
            raise EngineError("KiSpice cannot use port %d: %s" % (args.port, exc.strerror or exc)) from exc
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
    project = _project(args)
    sim = Simulator()
    try:
        point = operating_point(sim, project, causes=True)
        warnings = preflight(project, point)
    finally:
        sim.close()
    if args.json:
        _show(dict(point.answer(), warnings=warnings))
        return 0
    found = point.answer()
    word = lambda v, unit: "unknown" if v is None else _unit(v, unit)  # noqa: E731
    _table(["Net", "Voltage"], [[net, "floating" if net in point.floating else word(v, "V")] for net, v in sorted(found["voltages"].items())])
    if found["supplies"]:
        print()
        _table(["Supply", "Voltage", "Current", "Power"], [[n, _unit(s["volts"], "V"), word(s["amps"], "A"), word(s["watts"], "W")] for n, s in found["supplies"].items()])
    hot = sorted(((ref, w) for ref, w in found["powers"].items() if w is not None and abs(w) > 1e-9), key=lambda x: -abs(x[1]))[:15]
    if hot:
        print()
        _table(["Part", "Value", "Power"], [[ref, project.design.components[ref].value, _unit(w, "W")] for ref, w in hot])
    for w in warnings:
        print("%s: %s" % (w["level"], w["text"]), file=sys.stderr)
    return 0


def _analysis(args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    if args.tran:
        return {"type": "tran", "stop": args.tran}
    if args.ac:
        return dict({"type": "ac", "start": args.ac[0], "stop": args.ac[1]}, **({"source": args.source} if args.source else {}))
    if args.dc:
        return {"type": "dc", "source": args.dc[0], "start": args.dc[1], "stop": args.dc[2], "step": args.dc[3]}
    return None


def run(args: argparse.Namespace) -> int:
    session = Session(_project(args), watch=False)
    try:
        analysis = session._analysis(_analysis(args))
        if analysis["type"] == "op":
            raise ValueError("The bench has no analysis with a trace. Use --tran, --ac or --dc, or the command op.")
        expressions = list(args.measure or []) + list(args.trace or [])
        session.project.bench["probes"] = expressions or session.project.bench["probes"]
        job = session.start_run(analysis)
        job.finished.wait()
        if job.status != "done" or not job.result:
            print("error: %s" % job.text, file=sys.stderr)
            print("\n".join(job.log[-20:]), file=sys.stderr)
            return ERROR
        number = job.result["run"]
        rows = session.values(number, args.measure or [])
        warnings = [w for w in preflight(session.project) if w["level"] != "info"]
        if args.csv:
            names = args.trace or session.project.bench["probes"]
            text = session.csv(number, names)
            if args.csv == "-":
                sys.stdout.write(text)
            else:
                Path(args.csv).write_text(text, encoding="utf-8")
        if args.json:
            _show({"analysis": analysis, "error": job.result["error"], "values": [{"expr": r["expr"], "value": r["values"][0], "unit": r["unit"], "error": r["error"]} for r in rows], "warnings": warnings})
        else:
            for r in rows:
                print("%s = %s" % (r["expr"], r["error"] or _unit(r["values"][0], r["unit"] or "")))
            for w in warnings:
                print("%s: %s" % (w["level"], w["text"]), file=sys.stderr)
        if job.result["error"]:
            print("error: %s" % job.result["error"], file=sys.stderr)
        return ERROR if job.result["error"] or any(r["error"] for r in rows) else 0
    finally:
        session.close()


def heat(args: argparse.Namespace) -> int:
    from .thermal.picture import png

    project = _project(args)
    new = json.loads(json.dumps(project.bench))
    setting, own = new["heat"], new["heat"].setdefault("parts", {})
    for key in ("ambient", "cell"):
        if getattr(args, key) is not None:
            setting[key] = getattr(args, key)
    if args.flat:
        setting["position"] = "flat"
    for ref, watts in _changes(args.power or []).items():
        if ref not in project.design.components:
            raise ValueError("no part has the name %r" % ref)
        own.setdefault(ref, {})["power"] = watts
    new["analysis"] = _analysis(args) or new["analysis"]
    project.set_bench(new, save=False)
    sim = Simulator()
    try:
        found = work_out(sim, project)
    finally:
        sim.close()
    answer = found.answer()
    if args.png:
        if answer["map"] is None:
            raise ValueError("a picture needs a board file (.kicad_pcb)")
        m, faces = answer["map"], [face["values"] for face in answer["map"]["layers"]]
        Path(args.png).write_bytes(png([faces[0], faces[-1]] if len(faces) > 1 else faces, m["nx"], m["ny"], m["low"], m["high"], max(1, round(600 / max(m["nx"], m["ny"])))))
    if args.json:
        _show(answer)
    else:
        _heat_table(answer)
        if args.png:
            print("\n%s: %s, from %.1f degC (dark) to %.1f degC (light)" % (args.png, " and ".join(dict.fromkeys((m["layers"][0]["name"], m["layers"][-1]["name"]))), m["low"], m["high"]))
        for text in answer["notes"]:
            print("note: %s" % text, file=sys.stderr)
    if answer["state"] in ("too hot", "runaway"):
        return FAIL
    return UNVERIFIED if answer["state"] == "not settled" or answer["unknown"] or answer["blind"] else PASS


def _heat_table(answer: Dict[str, Any]) -> None:
    degrees = lambda v: "-" if v is None else "%.1f" % v  # noqa: E731
    rows = []
    for r in answer["parts"]:
        if r["source"] == "none":
            continue
        same = r["low"] is None or r["high"] is None or r["high"] - r["low"] < 0.1
        rows.append([r["ref"], "unknown" if r["power"] is None else _unit(r["power"] if r["power"] >= 1e-9 else 0.0, "W"), degrees(r["board"]), (degrees(r["high"]) if same else "%.1f to %.1f" % (r["low"], r["high"])) + (", peak %.1f" % r["top"] if r["top"] is not None else ""),
                     degrees(r["limit"]) + (" typical" if r["limit_typical"] else ""), r["state"], r["basis"]])
    print("%s at %.1f degC ambient (%s)\n" % ("Not complete" if answer["state"] == "settled" and (answer["blind"] or answer["unknown"]) else answer["state"].capitalize(), answer["ambient"], answer["window"]))
    _table(["Part", "Power", "Board", "Part degC", "Limit", "State", "Based on"], rows)


def parts(args: argparse.Namespace) -> int:
    project = _project(args)
    rows = []
    for ref, comp in project.design.components.items():
        m = project.models.get(ref)
        rows.append({"ref": ref, "value": comp.value, "model": m.title if m else "", "origin": m.origin if m else "", "open": bool(m and m.is_open), "problem": m.issue if m else ""})
    if args.json:
        _show(rows)
    else:
        _table(["Part", "Value", "Model", "Origin", "Problem"], [[r["ref"], r["value"][:24], r["model"][:44], r["origin"], r["problem"][:70]] for r in rows])
    return 0


def check(args: argparse.Namespace) -> int:
    start = time.monotonic()
    project = _project(args)
    if not project.bench["checks"]:
        print("error: the bench of %s has no checks. Add them in the tab Checks." % project.name, file=sys.stderr)
        return ERROR
    sim = Simulator()
    try:
        rows = run_checks(sim, project)
    finally:
        sim.close()
    if args.junit:
        Path(args.junit).write_text(junit(project.name, rows, time.monotonic() - start, args.allow_generic), encoding="utf-8")
    if args.json:
        _show(rows)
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
        text = "%s (limit: %s)" % (_unit(row["value"], row["unit"]), limits_text(row))
        if row["status"] == "unverified":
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
    built = _project(args).deck(_analysis(args))
    sys.stdout.write(built.text())
    for text in built.warnings:
        print("warning: %s" % text, file=sys.stderr)
    return 0


def search(args: argparse.Namespace) -> int:
    if LTSPICE.folder is None:
        raise LookupError("LTspice was not found on this computer. Set KISPICE_LTSPICE to its lib folder.")
    rows = LTSPICE.search(args.text, args.limit)
    problems = [LTSPICE.problem(r) for r in rows]
    if args.json:
        _show([dict(r._asdict(), problem=text) for r, text in zip(rows, problems)])
    elif rows:
        _table(["Name", "Type", "State", "Model", "Description"], [[r.name, r.mtype or r.kind, r.status if r.status != "text" else "no translation" if text else "usable",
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
    if got["new_library"]:
        print("Open the project again in KiCad, so that it reads the new symbol library.")
    return 0


def doctor(args: argparse.Namespace) -> int:
    """Test everything that KiSpice needs."""
    from .kicad.link import NO_MODULE, installed

    good = True

    def row(ok: Optional[bool], name: str, text: str) -> None:
        print("%-5s %-22s %s" % ({True: "ok", False: "FAIL", None: "-"}[ok], name, text))

    print("KiSpice %s, Python %s on %s" % (__version__, sys.version.split()[0], sys.platform))
    info = kicad.find()
    new = [int(x) for x in info.version.split(".")[:1] if x.isdigit()]
    fine = bool(info.cli) and bool(new) and new[0] >= 9
    good &= fine
    row(fine, "kicad-cli", "%s (%s)" % (info.version or "no version", " ".join(info.cli)) if info.cli else "not found. Install KiCad 9 or later, or set KISPICE_KICAD_CLI.")
    row(bool(info.ngspice), "ngspice library", info.ngspice or "not found. Install KiCad 9 or later, or set KISPICE_NGSPICE.")
    row(True if info.codemodels else None, "ngspice code models", info.codemodels or "not found: logic gates and some other models do not work. %s" % GET_CODE_MODELS)
    try:
        volts = _trial(info)
        fine = abs(volts - 2.5) < 1e-6
        row(fine, "simulation", "a divider of 5 V gives %s" % _unit(volts, "V"))
    except USER_ERRORS as exc:
        fine = False
        row(False, "simulation", _text(exc))
    good &= fine
    folder = LTSPICE.folder
    row(True if folder else None, "LTspice library", str(folder) if folder else "not found (optional). Set KISPICE_LTSPICE to its lib folder.")
    row(True if installed() else None, "PCB editor link", "kicad-python is installed" if installed() else NO_MODULE)
    row(None, "cache", str(kicad.cache_dir()))
    return 0 if good else ERROR


def _trial(info: kicad.KiCad) -> float:
    from .ngspice.engine import Worker

    worker = Worker(info)
    try:
        result = worker.run(["* trial", "V1 a 0 5", "R1 a b 1k", "R2 b 0 1k", ".end"], ["op"])
        try:
            return result.plots[-1].scalar("b")
        finally:
            result.close()
    finally:
        worker.stop()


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
    p.add_argument("--port", type=int, default=0, help="port on 127.0.0.1 (default: a free port)")
    p.add_argument("--no-browser", action="store_true", help="print the address only")
    p.add_argument("--no-link", action="store_true", help="do not connect to the PCB editor")
    p.add_argument("--idle", type=float, default=0.0, metavar="S", help="stop S seconds after the last page closed")
    p.add_argument("--verbose", action="store_true", help="print each request")
    p = command("op", op, "Print the operating point: voltages, supply currents and power.")
    p.add_argument("--json", action="store_true")
    p = command("run", run, "Run an analysis and print measurements.")
    _add_analysis(p)
    p.add_argument("--measure", action="append", metavar="EXPR", help='number to print, for example "max(V(OUT))"')
    p.add_argument("--trace", action="append", metavar="EXPR", help="trace for the CSV file (default: the probes of the bench)")
    p.add_argument("--csv", metavar="FILE", help="write the traces to FILE, or - for the terminal")
    p.add_argument("--json", action="store_true")
    p = command("check", check, "Run the checks of the bench. Exit code: 0 pass, 1 fail, 2 error, 3 in range but it depends on generic models.")
    p.add_argument("--junit", metavar="FILE", help="write a JUnit report")
    p.add_argument("--allow-generic", action="store_true", help="accept results that depend on generic models")
    p.add_argument("--json", action="store_true")
    p = command("heat", heat, "Work out the temperature of the parts from their power and the copper of the board. Exit code: 0 cool enough, 1 too hot or runaway, 2 error, 3 not complete.")
    _add_analysis(p)
    p.add_argument("--ambient", metavar="DEGC", help="temperature of the air (default: the bench)")
    p.add_argument("--flat", action="store_true", help="the board lies flat (default: the bench, else upright)")
    p.add_argument("--cell", type=float, metavar="MM", help="size of a cell of the board (default: 0.5, or 1 for a large board)")
    p.add_argument("--power", action="append", metavar="REF=W", help="power of a part, for example U1=0.8")
    p.add_argument("--png", metavar="FILE", help="write a picture of the top and the bottom of the board")
    p.add_argument("--json", action="store_true")
    p = command("parts", parts, "List the parts and their models.")
    p.add_argument("--json", action="store_true")
    p = command("deck", deck, "Print the circuit for ngspice.")
    _add_analysis(p)
    p = command("search", search, "Search the LTspice library.", project=False)
    p.add_argument("text")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--json", action="store_true")
    p = commands.add_parser("import", help="Make a KiCad symbol from an LTspice model, a SPICE file or a Touchstone file.",
                            description="Make a KiCad symbol with a simulation model from an LTspice model, a SPICE file or a Touchstone file (.s2p).")
    p.set_defaults(work=add)
    p.add_argument("model", help="name of an LTspice model, or a model file")
    p.add_argument("project", nargs="?", default=".", help="project folder (default: this folder)")
    p.add_argument("--name", default="", help="name of the model when the file holds more than one. For a Touchstone file: series, shunt or ports")
    p.add_argument("--symbol", default="", metavar="FILE.asy", help="LTspice symbol that gives the pin names")
    p.add_argument("--ref", default="", metavar="LETTERS", help="letters of the reference, for example FB. A Touchstone file of an FB, L or R gets a model that conducts DC")
    command("doctor", doctor, "Test the installation.", project=False)
    return top


def _add_analysis(p: argparse.ArgumentParser) -> None:
    group = p.add_mutually_exclusive_group()
    group.add_argument("--tran", metavar="STOP", help="transient analysis up to STOP, for example 10m")
    group.add_argument("--ac", nargs=2, metavar=("START", "STOP"), help="AC analysis, for example --ac 10 1M")
    group.add_argument("--dc", nargs=4, metavar=("SOURCE", "START", "STOP", "STEP"), help="DC sweep of a source of the bench")
    p.add_argument("--source", default="", help="source of the AC analysis")


def main(argv: Optional[Sequence[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    top = parser()
    args = top.parse_args(argv)
    if not args.command:
        top.print_help()
        return ERROR
    try:
        return int(args.work(args))
    except USER_ERRORS as exc:
        print("error: %s" % _text(exc), file=sys.stderr)
        return ERROR
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
