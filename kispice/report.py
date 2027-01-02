"""Build a cleaned problem report for KiSpice."""

from __future__ import annotations

import copy
import dataclasses
import getpass
import hashlib
import io
import json
import os
import platform
import re
import socket
import sys
import threading
import unicodedata
import zipfile
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import quote

from . import __version__, kicad, log
from .kicad import sexpr
from .ngspice.deck import Deck
from .ngspice.engine import GET_CODE_MODELS
from .parts.attach import LTSPICE_SET_HINT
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
        result = worker.run(["* trial", "V1 a 0 5", "R1 a b 1k", "R2 b 0 1k", ".end"], ["op"], record=False)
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
    rows.append((fine, "kicad-cli", "%s (%s)" % (info.version or "no version", " ".join(info.cli)) if info.cli else "not found. Install KiCad 9.0.1 or later from kicad.org. Is it in another folder? Then set the environment variable KISPICE_KICAD_CLI to its path."))
    rows.append((bool(info.ngspice), "ngspice library", info.ngspice or "not found. Install KiCad 9.0.1 or later from kicad.org. Is it in another folder? Then set the environment variable KISPICE_NGSPICE to its path."))
    rows.append((True if info.codemodels else None, "ngspice code models", info.codemodels or "not found: logic gates and some other models do not work. %s" % GET_CODE_MODELS))
    try:
        volts = _trial(info)
        ok = abs(volts - 2.5) < 1e-6
        rows.append((ok, "simulation", "a divider of 5 V gives %s" % with_unit(volts, "V")))
    except USER_ERRORS as exc:
        rows.append((False, "simulation", _text(exc)))
    folder = LTSPICE.folder
    rows.append((True if folder else None, "LTspice library", str(folder) if folder else "not found (optional). %s" % LTSPICE_SET_HINT))
    rows.append((True if installed() else None, "PCB editor link", "kicad-python is installed" if installed() else NO_MODULE))
    rows.append((None, "cache", str(kicad.cache_dir())))
    return rows


# ---- cleaning --------------------------------------------------------------------------------------------------------------------

# Names that a report keeps, because a KiCad file does not open without these words. As a user name they tell nothing about a person.
_FORMAT_WORDS = frozenset("""kicad kispice ngspice spice user
arc attr bus circle color comment company date descr descriptor drill edge effects end exclude fields fill filled font footprint general generator grid group hide image
instances island justify junction kind label layer layers layout legacy length line locked margin mask mid mirror mixed mode model name net nets no node number offset
options output pad pads page paper passive path pin pins plot points poly polygon polyline power priority private project property radius rect rectangle reference rev rotate
route scale segment setup shape sheet sheets signal size solid stackup start status stroke style symbol symbols table text thermal thickness title tool type unit units
unspecified uuid value version via vias width wire xyz zone zones""".split())
_FQDN_TIMEOUT = 1.0
_fqdn_lock = threading.Lock()
_fqdn_cache: Dict[str, str] = {}

_UNIX_ROOTS = r"(?-i:[Uu]sers|USERS|home|root|[Vv]olumes|mnt|media|private|tmp|var|srv|run/media|System/Volumes)"  # /Media/OUT is a net
_MORE_ROOTS = r"(?:data|run|net|nas|export|share|shares|storage|work|opt|cygdrive)"  # also the names of sheets: a path only with a file ending
_SEP = r"(?:\\/|\\\\|\\|/)"
_WIN_PROGRAM = re.compile(r"^[A-Za-z]:(?:\\\\|\\|/)Program Files(?: \(x86\))?(?:\\\\|\\|/|$)", re.IGNORECASE)
_AFTER_ESCAPE = r"(?<=(?<!\\)\\[nrt])"  # the n of an escaped line end is no part of the next word
_REST = r"(?:[^\"'<>\|\r\n\\]|\\\\|\\(?!\")|(?<=\w)'(?=\w))*"  # an apostrophe in a word does not end a path, an escaped quote does
_OTHER_PATH = re.compile(
    r"(?P<file>file://(?:localhost)?(?:"
    r"(?:/+" + _UNIX_ROOTS + r"/)"
    r"|(?:/+[A-Za-z]:" + _SEP + r")"
    r"|(?:[A-Za-z]:" + _SEP + r")"
    r"|(?:[^/<>\s\"'|]+/)"
    r")" + _REST + r")"
    r"|(?P<share>(?<![A-Za-z0-9])(?:smb|cifs|afp|nfs|sftp|ssh|ftp)://" + _REST + r")"
    r"|(?P<coded>(?:(?<![A-Za-z0-9])[A-Za-z](?:%3A|:))?%(?:25)*(?:2F|5C)" + _UNIX_ROOTS + r"%(?:25)*(?:2F|5C)[^\s\"'<>|]*)"
    r"|(?P<unix>(?:(?<![A-Za-z0-9/])|(?<=(?<!\w)-[A-Za-z])|" + _AFTER_ESCAPE + r")(?:\\/|/)" + _UNIX_ROOTS + r"(?:\\/|/)" + _REST + r")"
    r"|(?P<more>(?:(?<![A-Za-z0-9/])|" + _AFTER_ESCAPE + r")(?:\\/|/)" + _MORE_ROOTS + r"(?:\\/|/)[^\"'<>|\r\n:]{0,4096}\.[A-Za-z][A-Za-z0-9_]{1,11}(?![A-Za-z0-9_]))"
    r"|(?P<drive>(?:(?<![A-Za-z0-9])|" + _AFTER_ESCAPE + r")[A-Za-z]:(?:\\\\|\\|/)" + _REST + r")"
    r"|(?P<unc>(?<![A-Za-z0-9\\])(?:\\\\\\\\|\\\\)[^\\/\s\"'<>|]+(?:\\\\|\\)[^\\/\"'<>|\r\n]+(?:\\\\|\\)" + _REST + r")"
    r"|(?P<slashes>(?<![A-Za-z0-9:/\\+=])//[^\\/\s\"'<>|]+/[^\"'<>|\r\n:]{0,4096}\.[A-Za-z][A-Za-z0-9_]{1,11}(?![A-Za-z0-9_]))",  # base64 text has // too, but no dot
    re.IGNORECASE,
)
_ABSOLUTE = re.compile(r"^(?:[\\/]{1,2}[^\\/]|~[\\/]|[A-Za-z]:[\\/]|[A-Za-z]+://)")  # a whole text that is a path
_HOME_ONLY = re.compile(r"^/*(?:[A-Za-z]:)?[\\/]+(?:Users|home)[\\/]+[^\\/]*$", re.IGNORECASE)  # the last name is a user name
_LAST_SEP = re.compile(r"\\/|\\\\|\\|/|%(?:25)*(?:2F|5C)", re.IGNORECASE)


def _strip_win_prefix(path: str) -> Optional[str]:
    """Return path without Windows extended-length prefix \\\\?\\ if present."""
    if path.startswith("\\\\?\\UNC\\") or path.startswith("//?/UNC/"):
        return "\\\\" + path[8:]
    if path.startswith("\\\\?\\") or path.startswith("//?/"):
        return path[4:]
    return None


def _win_path_forms(path: str) -> List[str]:
    """Return Windows 8.3 short and long path forms via ctypes. Ignored on other platforms or on error."""
    if sys.platform != "win32":
        return []
    out: List[str] = []
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        for fn in (kernel32.GetShortPathNameW, kernel32.GetLongPathNameW):
            try:
                size = fn(path, None, 0)
                if size <= 0:
                    continue
                buf = ctypes.create_unicode_buffer(size)
                written = fn(path, buf, size)
                if written > 0 and buf.value and buf.value not in out:
                    out.append(buf.value)
            except Exception:
                continue
    except Exception:
        pass
    return out


def _win_short_path(path: str) -> Optional[str]:
    """Return Windows 8.3 short path form if available on win32."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        size = kernel32.GetShortPathNameW(path, None, 0)
        if size <= 0:
            return None
        buf = ctypes.create_unicode_buffer(size)
        written = kernel32.GetShortPathNameW(path, buf, size)
        return buf.value if written > 0 and buf.value else None
    except Exception:
        return None


def _unicode_forms(values: Iterable[str]) -> List[str]:
    """Return deduplicated NFC and NFD forms of each value."""
    out: List[str] = []
    for val in values:
        if not val:
            continue
        for form in (val, unicodedata.normalize("NFC", val), unicodedata.normalize("NFD", val)):
            if form and form not in out:
                out.append(form)
    return out


def _path_variants(raw: str) -> List[str]:
    """Return slash, Unicode (NFC/NFD), Windows and URL-escaped forms of a folder path, including symlink targets."""
    bases: List[str] = []
    candidates = [raw]
    if os.path.islink(raw):
        try:
            target = os.readlink(raw)
            candidates.append(target if os.path.isabs(target) else os.path.abspath(os.path.join(os.path.dirname(raw), target)))
        except OSError:
            pass
    candidates.append(os.path.realpath(raw))
    expanded: List[str] = []
    for candidate in candidates:
        expanded.append(candidate)
        stripped = _strip_win_prefix(candidate)
        if stripped:
            expanded.append(stripped)
        for win_form in _win_path_forms(candidate):
            expanded.append(win_form)
            win_stripped = _strip_win_prefix(win_form)
            if win_stripped:
                expanded.append(win_stripped)
            elif re.match(r"^[A-Za-z]:\\", win_form):
                expanded.append("\\\\?\\" + win_form)
    for candidate in expanded:
        text = candidate.rstrip("/\\")
        if len(text) >= 2:
            for norm in _unicode_forms([text]):
                if len(norm) >= 2 and norm not in bases:
                    bases.append(norm)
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


def _short_home_users() -> List[str]:
    """Return the last folder name of any short Windows home path (for example RUNNER~1)."""
    out: List[str] = []
    skip = {"users", "home", "root", "desktop", "documents"}
    for home in _safe_home_paths():
        candidates: List[str] = []
        short = _win_short_path(home)
        if short:
            candidates.append(short)
        if "~" in home:
            candidates.append(home)
        for cand in candidates:
            base = re.split(r"[/\\]+", cand.rstrip("/\\"))[-1]
            if len(base) >= 3 and base.lower() not in skip and base not in out:
                out.append(base)
    return out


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
    for short_name in _short_home_users():
        if short_name not in found:
            found.append(short_name)
    return [u for u in found if len(u) >= 3]


def _cached_fqdn(hostname: str) -> str:
    """Return socket.getfqdn() with a 1 s daemon-thread timeout, cached per gethostname() value."""
    with _fqdn_lock:
        if hostname in _fqdn_cache:
            return _fqdn_cache[hostname]
    box: List[str] = []

    def _lookup() -> None:
        try:
            box.append(socket.getfqdn())
        except Exception:
            pass

    thread = threading.Thread(target=_lookup, daemon=True)
    thread.start()
    thread.join(_FQDN_TIMEOUT)
    result = box[0] if box else ""
    with _fqdn_lock:
        _fqdn_cache[hostname] = result
    return result


def _safe_hosts() -> List[str]:
    found: List[str] = []
    hostname = ""
    try:
        hostname = socket.gethostname()
    except Exception:
        pass
    vals: List[str] = []
    if hostname:
        vals.append(hostname)
    fqdn = _cached_fqdn(hostname)
    if fqdn:
        vals.append(fqdn)
    for val in vals:
        if val and val not in found:
            found.append(val)
        short = val.split(".")[0] if val else ""
        if short and short not in found:
            found.append(short)
    return [h for h in found if len(h) >= 3]


def _name_variants(names: Iterable[str]) -> List[str]:
    """Return NFC, NFD and URL-encoded forms of user/host names, skipping format words."""
    out: List[str] = []
    for name in names:
        if len(name) < 3 or name.lower() in _FORMAT_WORDS:
            continue
        for norm in _unicode_forms([name]):
            if len(norm) < 3 or norm.lower() in _FORMAT_WORDS:
                continue
            for form in (norm, quote(norm, safe="")):
                if len(form) >= 3 and form not in out:
                    out.append(form)
    return out


def _reduce_other_paths(text: str) -> str:
    """Replace remaining absolute paths under known roots, drive letters, UNC and file:// with <path>/NAME."""
    def _cut(raw: str) -> str:
        last = None
        for m in _LAST_SEP.finditer(raw):
            last = m
        if last is None or _HOME_ONLY.search(raw):
            return "<path>"
        return "<path>/" + raw[last.end():]

    def _swap(match: "re.Match[str]") -> str:
        whole = match.group(0)
        if match.group("file") is not None:
            body = whole[len("file://"):]
            if body.lower().startswith("localhost/"):
                body = body[len("localhost"):]
            check = body.lstrip("/")
            if _WIN_PROGRAM.match(check):
                return whole
            return "file://" + _cut(body)
        if match.group("drive") is not None and _WIN_PROGRAM.match(whole):
            return whole
        return _cut(whole)

    return _OTHER_PATH.sub(_swap, text)


_WORD = r"(?:(?<![^\W_])|(?<=%%[0-9A-Fa-f]{2})|(?<=(?<!\\)\\[nrt]))%s(?![^\W_])"  # a whole word; an underscore, a URL escape or an escaped line end borders it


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
        for user in _name_variants(_safe_users()):
            items.append((len(user), _WORD % re.escape(user), "<user>"))
        for host in _name_variants(_safe_hosts()):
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
        if self._pattern is not None:
            def swap(match: "re.Match[str]") -> str:
                name = match.lastgroup
                return self._repls[int(name[1:])] if name else match.group(0)

            out = self._pattern.sub(swap, out)
        return _reduce_other_paths(out)


# ---- model text redaction --------------------------------------------------------------------------------------------------------

_MODEL_TEXT_KEYS = frozenset({"text", "spice", "ibis", "touchstone", "content", "body", "data", "raw", "netlist", "lines"})
_MODEL_TEXT_RE = re.compile(
    r"^\s*(?:"
    r"\.(?:subckt|ends|model|param|params|func|lib|include|incl|inc|global|option|options)\b"
    r"|\[\s*(?:ibis\s+ver|component|pin|model|model\s+selector|package|pulldown|pullup|gnd\s+clamp|power\s+clamp|ramp|rising\s+waveform|falling\s+waveform)\s*\]"
    r"|#\s*(?:g|m|k)?hz\s+[szygh]\s+(?:ma|db|ri)\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)
_IBIS_TEXT_RE = re.compile(
    r"^[^\S\n]*(?:\[\s*(?:ibis\s+ver|component|pin|model|model\s+selector|package|pulldown|pullup|gnd\s+clamp|power\s+clamp|ramp|rising\s+waveform|falling\s+waveform)\s*\]"
    r"|#\s*(?:g|m|k)?hz\s+[szygh]\s+(?:ma|db|ri)\b)",
    re.IGNORECASE | re.MULTILINE,
)
_MODEL_NAME_RE = re.compile(
    r"^\s*(?:\.(?:subckt|model)\s+(\S+)|\[\s*(?:component|model)\s*\]\s+(\S+))",
    re.IGNORECASE | re.MULTILINE,
)

_OMITTED_MSG_RE = re.compile(r"^Error on line \d+(?: or its substitute)?:?", re.IGNORECASE)
_STREAM_PREFIX_RE = re.compile(r"^((?:stdout|stderr)\s+)(.*)$")
_NGSPICE_KEEP = tuple(
    re.compile(pat, re.IGNORECASE)
    for pat in (
        r"^Note:",
        r"^Warning:\s*(?:singular matrix|.*matrix\b|Dynamic gmin|source stepping|no DC path|check node|convergence|re-?trying|unable to|missing|limiting)",
        r"^(?:doAnalyses:\s*)?(?:[A-Z]+:\s*)?Timestep too small\b",
        r"^doAnalyses:\s*",
        r"^No\.\s*of\s*Data\s*Rows\s*:\s*\d+",
        r"^Trying gmin\s*=",
        r"^Gmin\s*=",
        r"^(?:Starting\s+|Dynamic\s+|Classic\s+)?gmin stepping\b",
        r"^(?:Starting\s+)?source stepping\b",
        r"^Supplies reduced to\b",
        r"^Error:\s*circuit not parsed\.?\s*$",
        r"^Error:\s*Transient op failed,\s*timestep too small\.?\s*$",
        r"^Error:\s*The operating point could not be simulated successfully\.?\s*$",
        r"^Error:\s*(?:OP|TRAN|AC|DC|run)\s+simulation\(s\)\s+(?:aborted|not found)\b",
        r"^Error:\s*(?:incomplete or empty netlist|no analysis|no such vector|internal error)\b",
        r"^Fatal error:\s*[^:]+:\s*coupling to non-existent inductor\b",
        r"^Fatal error:\s*(?:out of memory|no more memory)\b",
        r"^Simulation interrupted\b",
        r"^Reference value\s*:\s*[\d.eE+-]+",
        r"^Total (?:analysis|elapsed) time\b",
        r"^Direct Newton iteration failed\b",
        r"^Pseudo-?transient\b",
        r"^True transient\b",
        r"^Matrix is singular\b",
        r"^Reducing trtol\b",
        r"^Using SPARSE\b",
        r"^ngspice crashed during the run\b",
        r"^(?:OP|TRAN|AC|DC) simulation\(s\) aborted\b",
    )
)
_TROUBLE_RE = re.compile(r"\btrouble with .*", re.IGNORECASE)
_SUBCKT_COLON_RE = re.compile(r"(?<!\w)(?!https?:|file:)[A-Za-z_][A-Za-z0-9_#]*:[A-Za-z0-9_.:#-]+", re.IGNORECASE)
_DOTTED_NAME_RE = re.compile(r"(?<!\w)[A-Za-z_][A-Za-z0-9_#]*(?:\.[A-Za-z0-9_#-]+)+")


def _omitted_note(count: int) -> str:
    return "(%d lines left out: they can quote a model)" % count


def _model_name_from_text(text: str, fallback: str = "model") -> str:
    found = _MODEL_NAME_RE.search(text)
    if found:
        raw = found.group(1) or found.group(2) or ""
        if raw:
            return raw.split("(")[0]
    return fallback or "model"


def _omitted_model_entry(text: str, name: str) -> Dict[str, str]:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {"omitted": name, "sha256": digest}


def _redact_bench_obj(obj: Any, in_model: bool = False) -> Any:
    if isinstance(obj, dict):
        fallback = obj.get("name") if isinstance(obj.get("name"), str) and obj.get("name").strip() else ""
        if not fallback and isinstance(obj.get("type"), str) and obj.get("type").strip():
            fallback = obj["type"]
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            if in_model and k in _MODEL_TEXT_KEYS:
                if isinstance(v, str) and v.strip():
                    out[k] = _omitted_model_entry(v, _model_name_from_text(v, fallback))
                    continue
                if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
                    joined = "\n".join(v)
                    if joined.strip():
                        out[k] = _omitted_model_entry(joined, _model_name_from_text(joined, fallback))
                        continue
            out[k] = _redact_bench_obj(v, in_model=(k == "model"))
        return out
    if isinstance(obj, list):
        return [_redact_bench_obj(item, in_model=False) for item in obj]
    if isinstance(obj, str) and _MODEL_TEXT_RE.search(obj):
        return _omitted_model_entry(obj, _model_name_from_text(obj))
    return obj


def _collect_bench_model_lines(obj: Any, out: List[str], in_model: bool = False) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if in_model and k in _MODEL_TEXT_KEYS:
                if isinstance(v, str):
                    out.extend(v.splitlines())
                    continue
                if isinstance(v, list) and all(isinstance(x, str) for x in v):
                    out.extend(v)
                    continue
            _collect_bench_model_lines(v, out, in_model=(k == "model"))
    elif isinstance(obj, list):
        for item in obj:
            _collect_bench_model_lines(item, out, in_model=False)
    elif isinstance(obj, str) and _MODEL_TEXT_RE.search(obj):
        out.extend(obj.splitlines())


def _mask_subcircuit_names(text: str) -> str:
    text = _TROUBLE_RE.sub("trouble with <inside a model>", text)
    text = _SUBCKT_COLON_RE.sub("<inside a model>", text)
    text = _DOTTED_NAME_RE.sub("<inside a model>", text)
    return text


def _filter_ngspice_line(raw: str) -> Optional[str]:
    """Return a cleaned ngspice message line if it matches a known safe form, else None."""
    stripped = raw.strip()
    if not stripped:
        return None
    prefix = ""
    body = stripped
    pref = _STREAM_PREFIX_RE.match(stripped)
    if pref:
        prefix, body = pref.group(1), pref.group(2).strip()
    err_line = _OMITTED_MSG_RE.match(body)
    if err_line:
        return prefix + err_line.group(0)
    for pat in _NGSPICE_KEEP:
        if pat.search(body):
            return prefix + _mask_subcircuit_names(body)
    return None


def _filter_ngspice_lines(lines: Sequence[str]) -> List[str]:
    out: List[str] = []
    dropped = 0
    for line in lines:
        kept = _filter_ngspice_line(str(line))
        if kept is None:
            dropped += 1
        else:
            if dropped:
                out.append(_omitted_note(dropped))
                dropped = 0
            out.append(kept)
    if dropped:
        out.append(_omitted_note(dropped))
    return out


def _external_model_lines(project: Optional[Project], deck: Optional[Deck]) -> List[str]:
    """Return normalized (>= 12 chars) lines from external model text for filtering log.txt."""
    raw_lines: List[str] = []
    if project is not None:
        raw_lines.extend(getattr(project, "library", ()) or ())
        with project.lock:
            _collect_bench_model_lines(project.bench, raw_lines)
    if deck is not None:
        raw_lines.extend(getattr(deck, "external_lines", ()) or ())
        if deck.external:
            depth = 0
            skipping = False
            dropped = False
            for line in deck.lines:
                stripped = line.strip()
                low = stripped.lower()
                if dropped and stripped.startswith("+"):
                    raw_lines.append(stripped)
                    continue
                dropped = False
                if skipping:
                    raw_lines.append(stripped)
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
                        raw_lines.append(stripped)
                        skipping, depth = True, 1
                elif low.startswith(".model "):
                    parts = stripped.split()
                    key = parts[1].split("(")[0].lower() if len(parts) > 1 else ""
                    if key in deck.external:
                        raw_lines.append(stripped)
                        dropped = True
    seen: Set[str] = set()
    out: List[str] = []
    for line in raw_lines:
        norm = " ".join(line.lower().split())
        if len(norm) >= 12 and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return out


def _filter_log_txt(text: str, forbidden: Sequence[str]) -> str:
    if not text or not forbidden:
        return text
    out: List[str] = []
    dropped = 0
    for line in text.splitlines():
        norm = " ".join(line.lower().split())
        if any(model_line in norm for model_line in forbidden):
            dropped += 1
        else:
            if dropped:
                out.append(_omitted_note(dropped))
                dropped = 0
            out.append(line)
    if dropped:
        out.append(_omitted_note(dropped))
    return ("\n".join(out) + "\n") if out else ""


def _embedded_spans(text: str) -> List[Tuple[int, int]]:
    """Return (start, end) character spans of every (embedded_files ...) list in an S-expression."""
    spans: List[Tuple[int, int]] = []
    stack: List[Tuple[int, bool, bool]] = []  # (open_pos, awaiting_head, is_embedded)
    for match in sexpr._TOKEN.finditer(text):
        tok = match.group()
        if tok == "(":
            if stack and stack[-1][1]:
                stack[-1] = (stack[-1][0], False, False)
            stack.append((match.start(), True, False))
        elif tok == ")":
            if stack:
                open_pos, _, is_emb = stack.pop()
                if is_emb:
                    spans.append((open_pos, match.end()))
        else:
            if stack and stack[-1][1]:
                stack[-1] = (stack[-1][0], False, tok == "embedded_files")
    return spans


_FILE_MODEL_RE = re.compile(r"(?<!\w)\.(?:model|subckt)\s+\S|^(?:[^\S\n]|[*;!])*\.(?:model|subckt|ends|param|params|func|lib|include|incl|inc)\b|^(?:[^\S\n]|[*;!])*model\s+\S+\s+\w+\s*\(|^[^\S\n]*\+\s*[A-Za-z_]\w*\s*=", re.IGNORECASE | re.MULTILINE)
_PLAIN_DEVICES = frozenset({"r", "c", "l", "k", "v", "i", "tline", "subckt", "ibis"})  # Sim.Params of these are values of the user, not of a part maker
_OLD_PARAMS = re.compile(r'\s*type\s*=\s*"(\w+)"\s+model\s*=\s*"([^"]*)"\s+lib\s*=\s*"[^"]*"\s*', re.IGNORECASE)  # what KiCad makes of a legacy field


def _user_params(device: str, params: str) -> bool:
    """Tell whether Sim.Params hold values of the user only. The parameters of a built-in diode or transistor can be a copy of a model."""
    if _holds_model(params):
        return False
    old = _OLD_PARAMS.fullmatch(params)
    if old:
        return "=" not in old.group(2) and (old.group(1).lower() in ("r", "c", "l", "v", "i") or "(" not in old.group(2))
    return (device in _PLAIN_DEVICES or device.startswith("kibis")) and not re.search(r"\bmodel\s*=", params, re.IGNORECASE)


def _holds_model(text: str) -> bool:
    return bool(_FILE_MODEL_RE.search(text) or _IBIS_TEXT_RE.search(text))


def _redact_kicad_json(text: str) -> str:
    """Blank each string of a .kicad_pro file that holds model text."""
    def _swap(match: "re.Match[str]") -> str:
        try:
            value = json.loads(match.group(0), strict=False)
        except ValueError:
            value = match.group(0)[1:-1].replace("\\n", "\n")
        return '"omitted model text"' if _holds_model(value) else match.group(0)

    return re.sub(r'"(?:[^"\\]|\\.)*"', _swap, text, flags=re.DOTALL)


def _redact_kicad_sexp(text: str) -> str:
    """Remove (embedded_files ...) and blank each string of a schematic or a board that holds model text."""
    text = "(%s)" % text  # so that text after the first expression counts too
    try:
        tree = sexpr.parse_spans(text)
        if any(type(item) is not list for item in tree) or len(tree) != 1:
            raise ValueError("not one S-expression")
    except (ValueError, RecursionError) as exc:
        return "KiSpice cannot read this file, so it cannot remove model text from it: %s. A report with model text has the file.\n" % type(exc).__name__
    edits: List[Tuple[int, int, str]] = [(s, e, "") for s, e in _embedded_spans(text)]
    replacement = sexpr.quote("omitted model text")

    def _fields(node: List[Any]) -> List[Tuple[str, "sexpr.Atom"]]:
        out = []
        for c in node:
            if type(c) is list and len(c) >= 3 and type(c[0]) is not list and c[0].value == "property":
                at = 2 if type(c[1]) is not list and text[c[1].start:c[1].end] == "private" else 1  # (property private "NAME" "VALUE")
                if len(c) > at + 1 and type(c[at]) is not list and type(c[at + 1]) is not list:
                    out.append((c[at].value.lower(), c[at + 1]))
        return out

    todo: List[Any] = [tree]
    while todo:
        node = todo.pop()
        fields = _fields(node)
        devices = [v.value.strip().lower() for k, v in fields if k == "sim.device"] or [""]
        for name, field in fields:
            if name == "sim.params" and field.value.strip() and not all(_user_params(d, field.value) for d in devices):
                edits.append((field.start, field.end, '""'))
            elif name == "spice_model" and re.search(r"\w\s*=", field.value):
                edits.append((field.start, field.end, replacement))
        for child in node:
            if type(child) is list:
                todo.append(child)
            elif _holds_model(child.value):
                edits.append((child.start, child.end, replacement))

    if not edits:
        return text[1:-1]
    # Drop nested/overlapping edits (keep outermost spans).
    edits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    pieces: List[str] = []
    at = 0
    for start, end, repl in edits:
        if start >= at:
            pieces += [text[at:start], repl]
            at = end
    return "".join(pieces + [text[at:]])[1:-1]


# ---- deck ------------------------------------------------------------------------------------------------------------------------

# An element line whose value holds a model, such as "R1 a b 1k .model X D(...)" or "Q1 c b e NPN(Is=...)". The function of a source has no "=" in its parentheses.
_VALUE_MODEL_RE = re.compile(r"^([RCLVIQDMJZ]\S*[ \t]+\S+[ \t]+[^\s{(]+(?:[ \t]+[^\s{(.][^\s{(]*)*?)[ \t]+(?:\.[a-z]|[a-z_]\w*[ \t]*\([^)\n]*=)[^\n]*(?:\n\+[^\n]*)*", re.IGNORECASE | re.MULTILINE)


def redact_deck(deck: Deck, include_models: bool = False) -> str:
    """Return the text of a deck with third-party model text omitted unless requested."""
    raw = deck.text()
    if not include_models:
        raw = _VALUE_MODEL_RE.sub(r"* omitted model in the value of a part\n\1 (left out: it can hold a model)", raw)
    if not deck.external and not getattr(deck, "external_lines", None):
        return raw
    if include_models:
        return "* %s\n%s" % (MODEL_LICENCE_NOTE, raw)
    ext_counts: Counter[str] = Counter(getattr(deck, "external_lines", ()))
    out: List[str] = []
    depth = 0
    skipping = False
    dropped = False  # the last line went, so its continuation lines go too
    ext_run = 0

    def _flush_ext() -> None:
        nonlocal ext_run
        if ext_run:
            out.append("* omitted %d lines of model files" % ext_run)
            ext_run = 0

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
                _flush_ext()
                orig, file_name, digest = deck.external[key]
                out.append(_omitted_line(orig, file_name, digest))
                skipping, depth = True, 1
                continue
        elif low.startswith(".model "):
            parts = stripped.split()
            key = parts[1].split("(")[0].lower() if len(parts) > 1 else ""
            if key in deck.external:
                _flush_ext()
                orig, file_name, digest = deck.external[key]
                out.append(_omitted_line(orig, file_name, digest))
                dropped = True
                continue
        norm = " ".join(stripped.lower().split())
        if ext_counts.get(norm, 0) > 0:
            ext_counts[norm] -= 1
            ext_run += 1
            dropped = True
            continue
        _flush_ext()
        out.append(line)
    _flush_ext()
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


def _deck_txt(project: Optional[Project], models: bool, error: str, built: Optional[Tuple[Optional[Deck], List[str]]] = None) -> str:
    if project is None:
        return "* no project open: %s\n" % (error or "no project given")
    deck, notes = built if built is not None else _safe_deck(project)
    if not models:  # the message of a fault can quote a line of a model
        notes = [re.sub(r"(failed to build: \w+): .*", r"\1 (message left out: it can quote a model)", n, flags=re.DOTALL) for n in notes]
    if deck is None:
        return "\n".join(notes) + "\n"
    text = redact_deck(deck, include_models=models)
    if notes:
        return "\n".join(notes) + "\n" + text
    return text


def _ngspice_txt(session: Optional[Session], models: bool = False) -> str:
    parts: List[str] = []
    recorded_raw = log.ngspice_text()
    if models:
        if recorded_raw:
            parts.append(recorded_raw.rstrip("\n"))
    else:
        for stamp, ok, stage, error, kept in log.ngspice_runs():
            head = "--- %s %s" % (stamp, "ok" if ok else "failed")
            if stage:
                head += " (%s)" % stage
            if error:
                filtered_err = _filter_ngspice_line(error)
                head += ": %s" % (filtered_err if filtered_err is not None else "(error left out: it can quote a model)")
            body = _filter_ngspice_lines(kept)
            parts.append("\n".join([head] + body))
    if session is not None:
        op_log = session.op.get("log") or []
        if op_log:
            block = "\n".join(str(line) for line in op_log)
            if block not in recorded_raw:
                body = [str(line) for line in op_log] if models else _filter_ngspice_lines(op_log)
                parts.append("\n".join(["--- operating point"] + body))
        for job in list(session.jobs.values()):
            if job.log and job.status == "failed":
                block = "\n".join(str(line) for line in job.log)
                if block not in recorded_raw:
                    body = [str(line) for line in job.log] if models else _filter_ngspice_lines(job.log)
                    parts.append("\n".join(["--- job %s (%s)" % (job.id, job.title)] + body))
    return ("\n\n".join(parts) + "\n") if parts else "(no ngspice output recorded)\n"


def _short_paths(obj: Any, cleaner: "Cleaner") -> Any:
    """Reduce each absolute path of a bench to its file name, also a path that the patterns of the cleaner do not know."""
    if isinstance(obj, list):
        return [_short_paths(item, cleaner) for item in obj]
    if not isinstance(obj, dict):
        return obj
    out: Dict[str, Any] = {}
    for key, value in obj.items():
        if key in ("path", "file") and isinstance(value, str) and _ABSOLUTE.match(value):
            cleaned = cleaner.clean(value)
            out[key] = cleaned if re.match(r"<(?:home|project)>", cleaned) else "<path>/" + re.split(r"[\\/]", value)[-1]
        else:
            out[key] = _short_paths(value, cleaner)
    return out


def _bench_txt(project: Optional[Project], error: str, models: bool, cleaner: "Cleaner") -> str:
    if project is None:
        return json.dumps({"error": error or "no project open"}, indent=2, ensure_ascii=False) + "\n"
    with project.lock:
        data = project.bench if models else _redact_bench_obj(copy.deepcopy(project.bench))
        return json.dumps(_short_paths(data, cleaner), indent=2, ensure_ascii=False) + "\n"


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


_NAME_MARK = re.compile(r"<(user|host|token)>")
_FILE_REF = re.compile(r'"[^"\n]*\.kicad_(?:sch|pcb|pro)"', re.IGNORECASE)


def _file_marks(text: str) -> str:
    """Write <user> as _user_: Windows permits no angle brackets in a file name."""
    return _NAME_MARK.sub(r"_\1_", text)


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
    built: Optional[Tuple[Optional[Deck], List[str]]] = _safe_deck(project) if project is not None else None
    deck_obj = built[0] if built is not None else None
    raw: "OrderedDict[str, str]" = OrderedDict()
    raw["report.txt"] = _guard("report.txt", lambda: _report_txt(project, files, models, error))

    def _build_log() -> str:
        content = log.text() or "(log is empty)\n"
        if models:
            return content
        forbidden = _external_model_lines(project, deck_obj)
        return _filter_log_txt(content, forbidden) or "(log is empty)\n"

    raw["log.txt"] = _guard("log.txt", _build_log)
    raw["deck.cir"] = _guard("deck.cir", lambda: _deck_txt(project, models, error, built=built))
    raw["ngspice.txt"] = _guard("ngspice.txt", lambda: _ngspice_txt(session, models=models))
    raw["bench.json"] = _guard("bench.json", lambda: _bench_txt(project, error, models, cleaner))
    if files and project is not None:
        try:
            items = list(_project_files(project))
        except Exception as exc:
            raw["files/error.txt"] = "Could not list project files: %s: %s\n" % (type(exc).__name__, exc)
            items = []
        for rel, path in items:
            def _read_project_file(p: Path = path) -> str:
                text = p.read_bytes().decode("utf-8", "replace")
                if not models:
                    low = p.name.lower()
                    if low.endswith(".kicad_sch"):
                        return _redact_kicad_sexp(text)
                    if low.endswith(".kicad_pcb"):
                        return _redact_kicad_sexp(text)
                    if low.endswith(".kicad_pro"):
                        return _redact_kicad_json(text)
                return text

            raw[rel] = _guard(rel, _read_project_file)
    cleaned: "OrderedDict[str, str]" = OrderedDict()
    for name, content in raw.items():
        clean_name = _file_marks(cleaner.clean(name))
        if clean_name in cleaned:
            stem, dot, ext = clean_name.rpartition(".")
            n = 2
            while True:
                candidate = "%s-%d%s%s" % (stem or clean_name, n, dot if stem else "", ext if stem else "")
                if candidate not in cleaned:
                    clean_name = candidate
                    break
                n += 1
        text = cleaner.clean(content)
        if name.startswith("files/"):  # a sheet must still find the file of its child sheet
            text = _FILE_REF.sub(lambda ref: _file_marks(ref.group(0)), text)
        cleaned[clean_name] = text
    return cleaned


def try_circuit(project: Project) -> None:
    """Work out the operating point, so that the report has the messages of ngspice. A failure goes into the log."""
    sim = Simulator()
    try:
        operating_point(sim, project)
    except USER_ERRORS as exc:
        raw = _text(exc)
        _, sep, tail = raw.partition("ngspice says:")
        source = tail if sep else raw
        kept: List[str] = []
        for line in source.splitlines():
            filtered = _filter_ngspice_line(line)
            if filtered is not None:
                kept.append(filtered)
        msg = "operating point failed, see ngspice.txt"
        if kept:
            msg += "\n" + "\n".join(kept)
        log.note(msg)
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
