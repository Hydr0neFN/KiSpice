"""In-memory log, error codes and recent ngspice output. Imports nothing of KiSpice."""

from __future__ import annotations

import collections
import hashlib
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Deque, List, Optional, Sequence, Tuple

LIMIT = 200
NGSPICE_RUNS = 5
NGSPICE_LINES = 200
_PACKAGE = Path(__file__).resolve().parent

_lock = threading.Lock()
_lines: Deque[str] = collections.deque(maxlen=LIMIT)
_codes: Deque[Tuple[str, str, str]] = collections.deque(maxlen=50)  # (time, code, exception type)
_secrets: Deque[str] = collections.deque(maxlen=16)
_runs: Deque[Tuple[str, bool, str, str, List[str]]] = collections.deque(maxlen=NGSPICE_RUNS)  # (time, ok, stage, error, lines)


def note(text: str) -> None:
    """Keep the last LIMIT lines in memory."""
    stamp = time.strftime("%H:%M:%S")
    parts = text.splitlines() or [""]
    with _lock:
        for line in parts:
            _lines.append("%s %s" % (stamp, line))


def lines() -> List[str]:
    """Return a copy of the kept log lines."""
    with _lock:
        return list(_lines)


def text() -> str:
    """Return the kept log lines as one text."""
    kept = lines()
    return "\n".join(kept) + ("\n" if kept else "")


def codes() -> List[Tuple[str, str, str]]:
    """Return the recorded error codes as (time, code, exception type)."""
    with _lock:
        return list(_codes)


def hide(secret: str) -> None:
    """Remember a secret (such as a server token) so reports can remove it."""
    if not secret:
        return
    with _lock:
        if secret not in _secrets:
            _secrets.append(secret)


def unhide(secret: str) -> None:
    """Forget a secret after its server stops."""
    with _lock:
        try:
            _secrets.remove(secret)
        except ValueError:
            pass


def secrets() -> List[str]:
    """Return the active secrets to remove from reports."""
    with _lock:
        return list(_secrets)


def ngspice(output: Sequence[str], error: str = "", ok: bool = True, stage: str = "") -> None:
    """Keep the messages of the last ngspice runs, including failed ones."""
    stamp = time.strftime("%H:%M:%S")
    kept = list(output)[-NGSPICE_LINES:]
    with _lock:
        _runs.append((stamp, bool(ok), stage, error, kept))


def ngspice_runs() -> List[Tuple[str, bool, str, str, List[str]]]:
    """Return a copy of the kept ngspice runs as (time, ok, stage, error, lines)."""
    with _lock:
        return [(stamp, ok, stage, error, list(kept)) for stamp, ok, stage, error, kept in _runs]


def ngspice_text() -> str:
    """Return the messages of the last ngspice runs as one text."""
    with _lock:
        runs = list(_runs)
    out: List[str] = []
    for stamp, ok, stage, error, kept in runs:
        head = "--- %s %s" % (stamp, "ok" if ok else "failed")
        if stage:
            head += " (%s)" % stage
        if error:
            head += ": %s" % error
        out.append(head)
        out.extend(kept)
    return "\n".join(out) + ("\n" if out else "")


def _module_name(filename: str) -> Optional[str]:
    """Return the dotted KiSpice module name for a source file, or None outside KiSpice."""
    try:
        rel = Path(filename).resolve().relative_to(_PACKAGE)
    except (OSError, ValueError):
        return None
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(["kispice"] + parts)


def error_code(exc: BaseException) -> str:
    """Return a stable code such as E-3fa91c for an unexpected exception.

    Only the exception type and the (module, function) pairs of KiSpice frames
    enter the hash: no line numbers, no paths and no message.
    """
    frames: List[str] = []
    tb = exc.__traceback__
    while tb is not None:
        mod = _module_name(tb.tb_frame.f_code.co_filename)
        if mod is not None:
            frames.append("%s:%s" % (mod, tb.tb_frame.f_code.co_name))
        tb = tb.tb_next
    payload = "%s.%s\n%s" % (type(exc).__module__, type(exc).__qualname__, "\n".join(frames))
    return "E-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:6]


def failed(exc: BaseException) -> str:
    """Print the traceback to stderr, keep it in the log, and return its error code."""
    code = error_code(exc)
    traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
    formatted = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
    with _lock:
        _codes.append((time.strftime("%H:%M:%S"), code, type(exc).__name__))
    note("[%s] %s" % (code, formatted))
    return code


def fault_text(code: str, what: str = "KiSpice has a fault") -> str:
    """Return the user message for an unexpected fault with its error code."""
    return '%s (%s). Make a report with "kispice report" or Help on the page.' % (what, code)


def clear() -> None:
    """Clear all in-memory records. Used by tests."""
    with _lock:
        _lines.clear()
        _codes.clear()
        _runs.clear()
        _secrets.clear()
