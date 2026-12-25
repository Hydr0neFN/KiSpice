"""Build a cleaned problem report for KiSpice."""

from __future__ import annotations

import dataclasses
import getpass
import io
import json
import os
import platform
import re
import socket
import sys
import zipfile
from collections import OrderedDict
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

from . import __version__, kicad, log
from .ngspice.deck import Deck
from .ngspice.engine import GET_CODE_MODELS
from .project import LTSPICE, Project
from .session import USER_ERRORS, Session, _text
from .sim.analysis import Simulator, operating_point
from .values import with_unit

MODEL_LICENCE_NOTE = "Third-party model text is included. The licence of the maker may not permit publishing."
NO_SEND_NOTE = "Nothing was sent. Read the report before you publish it."


# ---- doctor ----------------------------------------------------------------------------------------------------------------------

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


def doctor_rows() -> List[Tuple[Optional[bool], str, str]]:
    """Run the installation checks and return (ok, name, text) rows."""
    from .kicad.link import NO_MODULE, installed

    rows: List[Tuple[Optional[bool], str, str]] = []
    info = kicad.find()
    new = [int(x) for x in info.version.split(".")[:1] if x.isdigit()]
    fine = bool(info.cli) and bool(new) and new[0] >= 9
    rows.append((fine, "kicad-cli", "%s (%s)" % (info.version or "no version", " ".join(info.cli)) if info.cli else "not found. Install KiCad 9 or later, or set KISPICE_KICAD_CLI."))
    rows.append((bool(info.ngspice), "ngspice library", info.ngspice or "not found. Install KiCad 9 or later, or set KISPICE_NGSPICE."))
    rows.append((True if info.codemodels else None, "ngspice code models", info.codemodels or "not found: logic gates and some other models do not work. %s" % GET_CODE_MODELS))
    try:
        volts = _trial(info)
        ok = abs(volts - 2.5) < 1e-6
        rows.append((ok, "simulation", "a divider of 5 V gives %s" % with_unit(volts, "V")))
    except USER_ERRORS as exc:
        rows.append((False, "simulation", _text(exc)))
    folder = LTSPICE.folder
    rows.append((True if folder else None, "LTspice library", str(folder) if folder else "not found (optional). Set KISPICE_LTSPICE to its lib folder."))
    rows.append((True if installed() else None, "PCB editor link", "kicad-python is installed" if installed() else NO_MODULE))
    rows.append((None, "cache", str(kicad.cache_dir())))
    return rows


# ---- cleaning --------------------------------------------------------------------------------------------------------------------

def _path_variants(raw: str) -> List[str]:
    """Return slash and URL-escaped forms of a folder path, including its resolved symlink targets."""
    bases: List[str] = []
    candidates = [raw]
    if os.path.islink(raw):
        try:
            target = os.readlink(raw)
            candidates.append(target if os.path.isabs(target) else os.path.abspath(os.path.join(os.path.dirname(raw), target)))
        except OSError:
            pass
    candidates.append(os.path.realpath(raw))
    for candidate in candidates:
        text = candidate.rstrip("/\\")
        if len(text) >= 2 and text not in bases:
            bases.append(text)
    out: List[str] = []
    for base in bases:
        fwd = base.replace("\\", "/")
        back = base.replace("/", "\\")
        dbl = back.replace("\\", "\\\\")
        forms = (
            base,
            fwd,
            back,
            dbl,
            quote(fwd, safe=""),
            quote(fwd, safe="/:"),
            quote(fwd, safe="/"),
            quote(back, safe=""),
        )
        for form in forms:
            if len(form) >= 2 and form not in out:
                out.append(form)
    return out


def _safe_home_paths() -> List[str]:
    found: List[str] = []
    for env in ("HOME", "USERPROFILE"):
        val = os.environ.get(env)
        if val and val not in found:
            found.append(val)
    try:
        home = str(Path.home())
        if home and home not in found:
            found.append(home)
    except Exception:
        pass
    return found


def _safe_users() -> List[str]:
    found: List[str] = []
    for env in ("USER", "USERNAME", "LOGNAME"):
        val = os.environ.get(env)
        if val and val not in found:
            found.append(val)
    try:
        user = getpass.getuser()
        if user and user not in found:
            found.append(user)
    except Exception:
        pass
    return [u for u in found if len(u) >= 3]


def _safe_hosts() -> List[str]:
    found: List[str] = []
    for fn in (socket.gethostname, socket.getfqdn):
        try:
            val = fn()
        except Exception:
            continue
        if val and val not in found:
            found.append(val)
        short = val.split(".")[0] if val else ""
        if short and short not in found:
            found.append(short)
    return [h for h in found if len(h) >= 3]


_WORD = r"(?<![^\W_])%s(?![^\W_])"  # a whole word. An underscore ends a word too: name_board


class Cleaner:
    """Replace personal paths, names, host names and tokens in report texts and file names."""

    def __init__(self, project_folder: Optional[Path] = None, tokens: Sequence[str] = ()):
        self._tokens = sorted({t for t in list(tokens) + log.secrets() if t}, key=len, reverse=True)
        items: List[Tuple[int, str, str]] = []  # (raw length, regex piece, replacement)
        if project_folder is not None:
            for form in _path_variants(str(project_folder)):
                items.append((len(form), re.escape(form), "<project>"))
        for home in _safe_home_paths():
            for form in _path_variants(home):
                items.append((len(form), re.escape(form), "<home>"))
        for user in _safe_users():
            items.append((len(user), _WORD % re.escape(user), "<user>"))
        for host in _safe_hosts():
            items.append((len(host), _WORD % re.escape(host), "<host>"))
        # Longest first so a project folder below home becomes <project>, and a path becomes <home> before <user>.
        items.sort(key=lambda row: -row[0])
        if items:
            parts = ["(?P<g%d>%s)" % (i, piece) for i, (_, piece, _) in enumerate(items)]
            self._repls = [row[2] for row in items]
            self._pattern: Optional[re.Pattern[str]] = re.compile("|".join(parts), re.IGNORECASE)
        else:
            self._repls = []
            self._pattern = None

    def clean(self, text: str) -> str:
        """Return text with tokens, paths, user name and host name replaced."""
        out = text
        for token in self._tokens:
            out = out.replace(token, "<token>")
        if self._pattern is None:
            return out

        def swap(match: "re.Match[str]") -> str:
            name = match.lastgroup
            return self._repls[int(name[1:])] if name else match.group(0)

        return self._pattern.sub(swap, out)


# ---- deck ------------------------------------------------------------------------------------------------------------------------

def redact_deck(deck: Deck, include_models: bool = False) -> str:
    """Return the text of a deck with third-party model text omitted unless requested."""
    raw = deck.text()
    if not deck.external:
        return raw
    if include_models:
        return "* %s\n%s" % (MODEL_LICENCE_NOTE, raw)
    out: List[str] = []
    depth = 0
    skipping = False
    dropped = False  # the last line went, so its continuation lines go too
    for line in raw.splitlines():
        stripped = line.strip()
        low = stripped.lower()
        if dropped and stripped.startswith("+"):
            continue
        dropped = False
        if skipping:
            if low.startswith(".subckt "):
                depth += 1
            elif low.startswith(".ends"):
                depth -= 1
                if depth <= 0:
                    skipping = False
            continue
        if low.startswith(".subckt "):
            parts = stripped.split()
            key = parts[1].lower() if len(parts) > 1 else ""
            if key in deck.external:
                orig, file_name, digest = deck.external[key]
                out.append(_omitted_line(orig, file_name, digest))
                skipping, depth = True, 1
                continue
        elif low.startswith(".model "):
            parts = stripped.split()
            key = parts[1].split("(")[0].lower() if len(parts) > 1 else ""
            if key in deck.external:
                orig, file_name, digest = deck.external[key]
                out.append(_omitted_line(orig, file_name, digest))
                dropped = True
                continue
        out.append(line)
    return "\n".join(out) + "\n"


def _omitted_line(name: str, file_name: str, digest: str) -> str:
    if file_name:
        return "* omitted model %s from %s (sha256: %s)" % (name, file_name, digest)
    return "* omitted model %s (sha256: %s)" % (name, digest)


def _safe_deck(project: Project) -> Tuple[Optional[Deck], List[str]]:
    """Build the deck of a project. A part that fails becomes one comment line."""
    try:
        with project.lock:
            return project.deck(), []
    except Exception as exc:
        bad: List[str] = []
        with project.lock:
            guarded = {}
            for ref, model in project.models.items():
                if model.write is None:
                    guarded[ref] = model
                    continue
                orig = model.write

                def _make_write(part_ref: str = ref, fn=orig):
                    def _write(w, mm) -> None:
                        try:
                            fn(w, mm)
                        except Exception as part_exc:
                            bad.append("* part %s failed to build: %s: %s" % (part_ref, type(part_exc).__name__, part_exc))
                    return _write

                guarded[ref] = dataclasses.replace(model, write=_make_write())
            try:
                deck = project.deck(models=guarded)
                return deck, bad
            except Exception:
                return None, ["* deck failed to build: %s: %s" % (type(exc).__name__, exc)] + bad


# ---- report builder --------------------------------------------------------------------------------------------------------------

def _report_txt(project: Optional[Project], files: bool, models: bool, error: str) -> str:
    lines = [
        "KiSpice %s" % __version__,
        "Python %s" % sys.version.split()[0],
        "System %s (%s)" % (platform.platform(), platform.machine()),
    ]
    if models:
        lines.append("")
        lines.append(MODEL_LICENCE_NOTE)
    lines.append("")
    lines.append("Options: files=%s, models=%s" % ("yes" if files else "no", "yes" if models else "no"))
    if project is not None:
        lines.append("Project: %s" % project.root)
    elif error:
        lines.append("Project could not open: %s" % error)
    else:
        lines.append("Project: none")
    lines.append("")
    lines.append("Doctor:")
    try:
        for ok, name, text in doctor_rows():
            mark = {True: "ok", False: "FAIL", None: "-"}[ok]
            lines.append("  %-5s %-22s %s" % (mark, name, text))
    except Exception as exc:
        lines.append("  doctor failed: %s: %s" % (type(exc).__name__, exc))
    recorded = log.codes()
    lines.append("")
    lines.append("Error codes:")
    if recorded:
        for stamp, code, kind in recorded:
            lines.append("  %s %s (%s)" % (stamp, code, kind))
    else:
        lines.append("  none")
    return "\n".join(lines) + "\n"


def _deck_txt(project: Optional[Project], models: bool, error: str) -> str:
    if project is None:
        return "* no project open: %s\n" % (error or "no project given")
    deck, notes = _safe_deck(project)
    if deck is None:
        return "\n".join(notes) + "\n"
    text = redact_deck(deck, include_models=models)
    if notes:
        return "\n".join(notes) + "\n" + text
    return text


def _ngspice_txt(session: Optional[Session]) -> str:
    parts: List[str] = []
    recorded = log.ngspice_text()
    if recorded:
        parts.append(recorded.rstrip("\n"))
    if session is not None:
        op_log = session.op.get("log") or []
        if op_log:
            block = "\n".join(str(line) for line in op_log)
            if block not in recorded:
                parts.append("--- operating point\n" + block)
        for job in list(session.jobs.values()):
            if job.log and job.status == "failed":
                block = "\n".join(str(line) for line in job.log)
                if block not in recorded:
                    parts.append("--- job %s (%s)\n%s" % (job.id, job.title, block))
    return ("\n\n".join(parts) + "\n") if parts else "(no ngspice output recorded)\n"


def _bench_txt(project: Optional[Project], error: str) -> str:
    if project is None:
        return json.dumps({"error": error or "no project open"}, indent=2, ensure_ascii=False) + "\n"
    with project.lock:
        return json.dumps(project.bench, indent=2, ensure_ascii=False) + "\n"


def _project_files(project: Project) -> Iterable[Tuple[str, Path]]:
    seen = set()
    candidates: List[Path] = []
    try:
        candidates.extend(project.schematic.files)
    except Exception:
        candidates.append(project.root)
    candidates.append(project.board_path)
    candidates.append(project.root.with_suffix(".kicad_pro"))
    for path in candidates:
        if path.name.startswith("._") or not path.is_file():
            continue
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        try:
            rel = path.resolve().relative_to(project.folder.resolve()).as_posix()
        except ValueError:
            rel = path.name
        yield "files/" + rel, path


def _guard(name: str, make) -> str:
    try:
        return make()
    except Exception as exc:
        return "%s failed: %s: %s\n" % (name, type(exc).__name__, exc)


def build(project: Optional[Project] = None, *, session: Optional[Session] = None, files: bool = False, models: bool = False,
          project_path: Optional[Path] = None, error: str = "", tokens: Sequence[str] = ()) -> Dict[str, str]:
    """Return an ordered mapping of cleaned file name to cleaned text."""
    folder: Optional[Path] = None
    if project is not None:
        folder = project.folder
    elif project_path is not None:
        p = Path(project_path)
        folder = p if p.is_dir() else p.parent
    cleaner = Cleaner(project_folder=folder, tokens=tokens)
    raw: "OrderedDict[str, str]" = OrderedDict()
    raw["report.txt"] = _guard("report.txt", lambda: _report_txt(project, files, models, error))
    raw["log.txt"] = _guard("log.txt", lambda: log.text() or "(log is empty)\n")
    raw["deck.cir"] = _guard("deck.cir", lambda: _deck_txt(project, models, error))
    raw["ngspice.txt"] = _guard("ngspice.txt", lambda: _ngspice_txt(session))
    raw["bench.json"] = _guard("bench.json", lambda: _bench_txt(project, error))
    if files and project is not None:
        try:
            items = list(_project_files(project))
        except Exception as exc:
            raw["files/error.txt"] = "Could not list project files: %s: %s\n" % (type(exc).__name__, exc)
            items = []
        for rel, path in items:
            raw[rel] = _guard(rel, lambda p=path: p.read_bytes().decode("utf-8", "replace"))
    cleaned: "OrderedDict[str, str]" = OrderedDict()
    for name, content in raw.items():
        clean_name = cleaner.clean(name)
        if clean_name in cleaned:
            stem, dot, ext = clean_name.rpartition(".")
            n = 2
            while True:
                candidate = "%s-%d%s%s" % (stem or clean_name, n, dot if stem else "", ext if stem else "")
                if candidate not in cleaned:
                    clean_name = candidate
                    break
                n += 1
        cleaned[clean_name] = cleaner.clean(content)
    return cleaned


def try_circuit(project: Project) -> None:
    """Work out the operating point, so that the report has the messages of ngspice. A failure goes into the log."""
    sim = Simulator()
    try:
        operating_point(sim, project)
    except USER_ERRORS as exc:
        log.note("operating point: %s" % _text(exc))
    except Exception as exc:
        log.failed(exc)
    finally:
        sim.close()


def make_zip(parts: Mapping[str, str]) -> bytes:
    """Pack a report mapping into a deflated zip archive."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in parts.items():
            zf.writestr(name, content.encode("utf-8"))
    return buf.getvalue()
