"""The temperature of the parts: the study of a session, its requests and the command "heat"."""

from __future__ import annotations

import argparse
import copy
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import kicad
from ..api import Problem, Query, Raw, Route, need
from ..bench import values as bench_values
from ..expr import number
from ..ngspice.engine import Cancelled
from ..project import Project
from ..session import Job, Session
from ..sim.analysis import Simulator
from ..sim.copper import _net_pads
from ..sim.heat import work_out
from ..terminal import FAIL, PASS, UNVERIFIED, Command, changes_in, open_project, show, table, unit_text
from ..thermal.data import foster_text, plecs
from ..thermal.picture import png
from .heat_report import page


class Heat:
    """The last heat study of a session."""

    def __init__(self, session: Session):
        self.session = session
        self._last: Optional[Tuple[Dict[str, Any], Any]] = None  # the answer and what it is based on
        self.bench: Dict[str, Any] = {}  # the bench of the answer

    def _mark(self) -> Any:
        """Return all that the heat of the board depends on."""
        p = self.session.project
        return self.session.circuit, copy.deepcopy(p.bench["heat"]), copy.deepcopy(p.bench["analysis"]), kicad.fingerprint([p.board_path]) if p.board_path.exists() else ""

    def start(self) -> Job:
        """Work out the temperature of the parts for the analysis of the bench."""
        with self.session.project.lock:
            mark, bench = self._mark(), copy.deepcopy(self.session.project.bench)

        def work(job: Job) -> Dict[str, Any]:
            def tell(text: str, share: float) -> None:
                job.text = text
                job.progress(share, 1.0)

            found = work_out(self.session.sim, self.session.project.snapshot(bench), tell, job.cancel).answer()
            with self.session.project.lock:
                if job.cancel.is_set() or mark[0] != self.session.circuit:
                    raise Cancelled("a newer bench is in use")
                self._last, self.bench = (found, mark), bench
            job.text = ""
            return {k: found[k] for k in ("state", "notes", "unknown", "blind", "runs")}

        return self.session.start("heat", "Temperature", work)

    def answer(self) -> Dict[str, Any]:
        """Return the last heat study. stale: the bench or the board changed after it."""
        with self.session.project.lock:
            if self._last is None:
                return {"ready": False}
            found, mark = self._last
            return dict(found, ready=True, stale=mark != self._mark())


def network(text: str) -> List[List[float]]:
    """Read a thermal network: pairs of K/W and seconds, or a PLECS XML file."""
    found = plecs(text) if text.lstrip("\ufeff \t\r\n").startswith("<") else foster_text(text)
    return [[r, tau] for r, tau in zip(found.r, found.tau)]


# ---- requests --------------------------------------------------------------------------------------------------------------------

def _heat(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.part(Heat).start().view()


def _get_heat(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.part(Heat).answer()


def _heat_report(s: Session, m: Any, q: Query, b: Any) -> Any:
    heat = s.part(Heat)
    with s.project.lock:
        answer, bench = heat.answer(), heat.bench  # the bench of the study, not the one of now
    if not answer["ready"]:
        raise Problem(404, "No heat result yet. Work out the temperatures first.")
    doc = page(answer, s.project, bench, datetime.now().astimezone())
    return Raw(doc.encode("utf-8"), "text/html; charset=utf-8", "%s-heat.html" % s.project.name)


def _network(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"pairs": network(str(need(b, "text")[0]))}


ROUTES: List[Route] = [
    ("GET", r"/api/heat", _get_heat),
    ("POST", r"/api/heat", _heat),
    ("GET", r"/api/heat/report", _heat_report),
    ("POST", r"/api/heat/network", _network),
]


# ---- command ---------------------------------------------------------------------------------------------------------------------

def _pads_in(rows: List[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for row in rows:
        end, sign, pad = row.rpartition("=")  # a net name can have "="
        end, pad = end.strip(), pad.strip()
        if not sign or not end or not pad:
            raise ValueError("--pad needs END=PAD, for example --pad PSU1+=J1.1, not %r" % row)
        out[end] = pad
    return out


def _check_pads(project: Any, named: Dict[str, str]) -> Dict[str, str]:
    """Refuse an unknown name or pad. Return the net of each bench terminal."""
    terminals: Dict[str, str] = {}
    for item in list(project.bench.get("sources") or []) + list(project.bench.get("loads") or []):
        name = item.get("id")
        if not name or not item.get("on", True):
            continue
        try:
            plus = project.design.resolve_net(item["plus"])
            minus = project.design.resolve_net(item["minus"]) if item.get("minus") else (project.design.ground or "")
        except KeyError:
            continue
        terminals[name + "+"] = plus
        if minus:
            terminals[name + "-"] = minus
    nets, board = project.design.nets, project.board()
    for end, pad in named.items():
        if end in terminals:
            net = terminals[end]
        elif end in nets:
            net = end
        else:
            known = sorted(terminals)
            hint = ", ".join(known[:12]) if known else "none"
            raise ValueError("no bench terminal or net has the name %r (terminals: %s)" % (end, hint))
        if board is not None:
            choices = _net_pads(net, project.design, board)[0]
            if pad not in choices:
                hint = ", ".join(choices[:12]) if choices else "none"
                raise ValueError("pad %r for %s is not on net %s (choices: %s)" % (pad, end, net, hint))
    return terminals


def add_heat_options(p: argparse.ArgumentParser) -> None:
    """The options for the power and the cooling of a board. "heat" and "heat-compare" share them."""
    p.add_argument("--tran", metavar="STOP", help="transient analysis up to STOP, for example 10m")
    p.add_argument("--ambient", metavar="DEGC", help="temperature of the air (default: the bench)")
    p.add_argument("--flat", action="store_true", help="the board lies flat (default: the bench, else upright)")
    p.add_argument("--cell", type=float, metavar="MM", help="size of a cell of the board (default: 0.5, or 1 for a large board)")
    p.add_argument("--power", action="append", metavar="REF=W", help="power of a part, for example U1=0.8")
    p.add_argument("--air", metavar="M/S", help="speed of moving air, 0.1 to 20 (default: the bench, else still air)")
    p.add_argument("--box", metavar="M2", help="outer surface of a sealed box around the board (default: the bench, else no box)")
    p.add_argument("--plate", metavar="DEGC", help="temperature of a cold plate on one face of the board (default: the bench, else none)")
    p.add_argument("--plate-side", choices=("bottom", "top"), help="face that the cold plate touches (default: the bench, else bottom)")
    p.add_argument("--sink", action="append", metavar="REF=K/W", help="heatsink on a part, from the heatsink to the air, for example U1=10")
    p.add_argument("--no-traces", action="store_true", help="do not work out currents and loss in the copper")
    p.add_argument("--pad", action="append", metavar="END=PAD", help="pad where a bench terminal or net enters the copper, for example PSU1+=J1.1")


def use_heat_options(project: Project, args: argparse.Namespace) -> None:
    """Put the options of add_heat_options into the bench of this run. The bench file does not change."""
    new = json.loads(json.dumps(project.bench))
    setting, own = new["heat"], new["heat"].setdefault("parts", {})
    for key in ("ambient", "cell", "air", "box", "plate", "plate_side"):
        if getattr(args, key) is not None:
            setting[key] = getattr(args, key)
    if args.flat:
        setting["position"] = "flat"
    if args.no_traces:
        setting["traces"] = False
    if args.pad:
        cli_pads = _pads_in(args.pad)
        terminals = _check_pads(project, cli_pads)
        saved = setting.get("pads") or {}
        # A pad for a net on the command line also replaces the saved pads of the terminals on that net.
        setting["pads"] = {**{end: pad for end, pad in saved.items() if terminals.get(end) not in cli_pads}, **cli_pads}
    for key, rows, example in (("power", args.power, "REF=W, for example --power U1=0.8"), ("sink", args.sink, "REF=K/W, for example --sink U1=10")):
        for ref, value in changes_in(rows or [], "--" + key, example).items():
            if ref not in project.design.components:
                raise ValueError("no part has the name %r" % ref)
            if key == "power" and isinstance(value, str):
                try:
                    number(value, bench_values(new))
                except ValueError:
                    raise ValueError("%r is not a valid power in W" % value) from None
            own.setdefault(ref, {})[key] = value
    if getattr(args, "tran", None):
        new["analysis"] = {"type": "tran", "stop": args.tran}
    project.set_bench(new, save=False)


def heat(args: argparse.Namespace) -> int:
    project = open_project(args)
    use_heat_options(project, args)
    sim = Simulator()
    try:
        found = work_out(sim, project, shares=bool(args.shares or args.html))
    finally:
        sim.close()
    answer = found.answer()
    if args.png:
        if answer["map"] is None:
            raise ValueError("a picture needs a board file (.kicad_pcb)")
        m, faces = answer["map"], [face["values"] for face in answer["map"]["layers"]]
        Path(args.png).write_bytes(png([faces[0], faces[-1]] if len(faces) > 1 else faces, m["nx"], m["ny"], m["low"], m["high"], max(1, round(600 / max(m["nx"], m["ny"])))))
    if args.html:
        Path(args.html).write_text(page(answer, project, project.bench, datetime.now().astimezone()), encoding="utf-8")
    if args.json:
        show(answer)
    else:
        _heat_table(answer, shares=args.shares)
        if args.png:
            print("\n%s: %s, from %.1f degC (dark) to %.1f degC (light)" % (args.png, " and ".join(dict.fromkeys((m["layers"][0]["name"], m["layers"][-1]["name"]))), m["low"], m["high"]))
        if args.html:
            print("\n%s: heat report" % args.html)
        for text in answer["notes"]:
            print("note: %s" % text, file=sys.stderr)
    if answer["state"] in ("too hot", "runaway"):
        return FAIL
    return UNVERIFIED if answer["state"] == "not settled" or answer["unknown"] or answer["blind"] or answer["doubts"] else PASS


def _heat_table(answer: Dict[str, Any], shares: bool = False) -> None:
    degrees = lambda v: "-" if v is None else "%.1f" % v  # noqa: E731
    rows = []
    for r in answer["parts"]:
        if r["source"] == "none":
            continue
        same = r["low"] is None or r["high"] is None or r["high"] - r["low"] < 0.1
        rows.append([r["ref"], "unknown" if r["power"] is None else unit_text(r["power"] if r["power"] >= 1e-9 else 0.0, "W"), degrees(r["board"]), (degrees(r["high"]) if same else "%.1f to %.1f" % (r["low"], r["high"])) + (", peak %.1f" % r["top"] if r["top"] is not None else ""),
                     degrees(r["limit"]) + (" typical" if r["limit_typical"] else ""), r["state"],
                     r["basis"] + ("" if r.get("sink_power") is None else " takes %s" % unit_text(r["sink_power"] if abs(r["sink_power"]) >= 1e-9 else 0.0, "W"))])
    print("%s at %.1f degC ambient (%s)\n" % ("Not complete" if answer["state"] == "settled" and (answer["blind"] or answer["unknown"] or answer["doubts"]) else answer["state"].capitalize(), answer["ambient"], answer["window"]))
    if answer.get("inside") is not None:
        print("Air in the box: %.1f degC (estimate)\n" % answer["inside"])
    table(["Part", "Power", "Board", "Part degC", "Limit", "State", "Based on"], rows)
    for r in answer["parts"]:
        seen = set()
        for text in r.get("notes") or ():
            if text not in seen:
                seen.add(text)
                print("note: %s: %s" % (r["ref"], text))
    copper = answer.get("copper")
    if copper is not None:
        _copper_table(copper)
    if shares:
        _shares_table(answer)


def _shares_table(answer: Dict[str, Any]) -> None:
    kelvin = lambda v: "<0.01 K" if 0 < abs(v) < 0.005 else ("%.1f K" if abs(v) >= 0.1 else "%.2f K") % v  # noqa: E731
    parts = [r for r in answer["parts"] if r.get("shares")]
    if not parts:
        state = answer.get("state", "")
        reason = " (%s)" % state if state in ("runaway", "not settled") else ""
        print("\nWhere the heat comes from: none%s." % reason)
        return
    print("\nWhere the heat comes from:\n")
    rows = []
    for r in parts:
        rise = sum(s["kelvin"] for s in r["shares"])
        text = ", ".join("%s %s" % (s.get("ref") or s.get("what", ""), kelvin(s["kelvin"])) for s in r["shares"])
        rows.append([r["ref"], kelvin(rise), text])
    table(["Part", "Rise", "Shares"], rows)


def _copper_table(copper: Dict[str, Any]) -> None:
    state = copper.get("state", "settled")
    extra = "" if state == "settled" else " (%s)" % state
    print("\nCopper: %s%s\n" % (unit_text(copper["loss"] if copper["loss"] >= 1e-9 else 0.0, "W"), extra))
    if copper.get("nets"):
        rows = [
            [
                n["net"],
                unit_text(n["loss"] if n["loss"] >= 1e-9 else 0.0, "W"),
                unit_text(n["drop"] if n["drop"] >= 1e-9 else 0.0, "V"),
                "%.1f" % n["density"],
                unit_text(n["via_current"] if n["via_current"] >= 1e-9 else 0.0, "A") if n.get("vias") else "-",
            ]
            for n in copper["nets"]
        ]
        table(["Net", "Loss", "Drop", "Hottest A/mm2", "Via A"], rows)
    if copper.get("open"):
        print("\nChoose a pad for these bench terminals with --pad END=PAD:")
        for entry in copper["open"]:
            print("  %s (%s): %s" % (entry["end"], entry["net"], ", ".join(entry["choices"]) or "no pads"))


def add_commands(command: Command) -> None:
    p = command("heat", heat, "Work out the temperature of the parts from their power and the copper of the board. Exit code: 0 cool enough, 1 too hot or runaway, 2 error, 3 not complete.")
    add_heat_options(p)
    p.add_argument("--shares", action="store_true", help="show which parts and copper loss heat the hottest parts")
    p.add_argument("--png", metavar="FILE", help="write a picture of the top and the bottom of the board")
    p.add_argument("--html", metavar="FILE", help="write a heat report as one HTML file")
    p.add_argument("--json", action="store_true", help="print the result as JSON")
