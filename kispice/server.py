"""The web server of KiSpice. It listens on 127.0.0.1 only and needs a token."""

from __future__ import annotations

import base64
import hmac
import json
import mimetypes
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, writeback
from .analysis import NotMeasured, title
from .session import USER_ERRORS, Conflict, Session, _text, to_json

WEB = Path(__file__).resolve().parent / "web"
LARGEST = 64 * 1024 * 1024  # bytes in a request
POLICY = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"

Query = Dict[str, List[str]]
Route = Callable[[Session, "re.Match[str]", Query, Any], Any]


class Problem(Exception):
    """An answer with an error status."""

    def __init__(self, status: int, text: str, **more: Any):
        super().__init__(text)
        self.status, self.more = status, more


class Raw:
    """An answer that is not JSON."""

    def __init__(self, data: bytes, kind: str, name: str = ""):
        self.data, self.kind, self.name = data, kind, name


def _one(query: Query, name: str, default: Any = None) -> Any:
    return query[name][0] if query.get(name) else default


def _number(query: Query, name: str) -> Optional[float]:
    text = _one(query, name)
    if text in (None, ""):
        return None
    try:
        return float(text)
    except ValueError:
        raise Problem(400, "%s must be a number" % name) from None


def _need(body: Any, *names: str) -> List[Any]:
    """Return the named fields of a request. Raise a clear error when one is missing."""
    if not isinstance(body, dict):
        raise Problem(400, "the request needs a JSON object")
    missing = [n for n in names if n not in body]
    if missing:
        raise Problem(400, "the request has no %s" % ", ".join(missing))
    return [body[n] for n in names]


def _float(body: Dict[str, Any], name: str, default: Optional[float] = None) -> Optional[float]:
    from .expr import number

    value = body.get(name)
    return default if value in (None, "") else number(value)


# ---- answers ---------------------------------------------------------------------------------------------------------------------

def _get_state(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.state()


def _get_op(s: Session, m: Any, q: Query, b: Any) -> Any:
    running = any(j.kind == "op" and j.status == "running" for j in list(s.jobs.values()))
    return dict(s.op, running=running)


def _get_svg(s: Session, m: Any, q: Query, b: Any) -> Any:
    return Raw(s.sheet_svg(int(m.group(1))).read_bytes(), "image/svg+xml")


def _get_sheet(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.sheet(int(m.group(1)))


def _get_board(s: Session, m: Any, q: Query, b: Any) -> Any:
    return Raw(s.board(), "application/json")


def _put_bench(s: Session, m: Any, q: Query, b: Any) -> Any:
    bench, rev = _need(b, "bench", "rev")
    s.set_bench(bench, rev)
    return s.state()


def _set(s: Session, m: Any, q: Query, b: Any) -> Any:
    (changes,) = _need(b, "changes")
    if not isinstance(changes, dict):
        raise Problem(400, "changes must be an object")
    s.set_values(changes)
    return {"rev": s.rev, "circuit": s.circuit}


def _part(s: Session, m: Any, q: Query, b: Any) -> Any:
    ref, changes = _need(b, "ref", "changes")
    s.set_part(str(ref), changes, bool(b.get("everywhere")))
    return s.state()


def _undo(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"done": s.undo(m.group(1) == "redo"), "rev": s.rev}


def _supplies(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"added": s.add_supplies(), "rev": s.rev}


def _run(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = b or {}
    return s.start_run(b.get("analysis"), bool(b.get("live"))).view()


def _sweep(s: Session, m: Any, q: Query, b: Any) -> Any:
    (path,) = _need(b, "path")
    if b.get("values"):
        from .expr import number

        steps = [number(v) for v in b["values"]]
        return s.start_sweep(str(path), 0.0, 0.0, values=steps, analysis=b.get("analysis")).view()
    low, high = _need(b, "low", "high")
    return s.start_sweep(str(path), _float(b, "low") or 0.0, _float(b, "high") or 0.0, int(b.get("count") or 10), bool(b.get("log")), str(b.get("series") or ""), (), b.get("analysis")).view()


def _monte_carlo(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = b or {}
    return s.start_monte_carlo([str(e) for e in b.get("exprs") or []], int(b.get("count") or 100), int(b.get("seed") or 1), bool(b.get("gauss")), b.get("analysis")).view()


def _sensitivity(s: Session, m: Any, q: Query, b: Any) -> Any:
    (expr,) = _need(b, "expr")
    return s.start_sensitivity(str(expr), b.get("analysis")).view()


def _solve(s: Session, m: Any, q: Query, b: Any) -> Any:
    path, expr, _ = _need(b, "path", "expr", "target")
    target = _float(b, "target")
    if target is None:
        raise Problem(400, "the target is empty")
    return s.start_solve(str(path), str(expr), target, _float(b, "low"), _float(b, "high"), b.get("analysis")).view()


def _checks(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.start_checks().view()


def _get_checks(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.check_rows()


def _find(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.start_find(float((b or {}).get("seconds") or 60.0)).view()


def _bring_up(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.bring_up()


def _refresh(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.refresh().view()


def _get_job(s: Session, m: Any, q: Query, b: Any) -> Any:
    job = s.jobs.get(m.group(1))
    if job is None:
        raise Problem(404, "the job does not exist any more")
    return job.view(full=True)


def _stop_job(s: Session, m: Any, q: Query, b: Any) -> Any:
    if m.group(1) not in s.jobs:
        raise Problem(404, "the job does not exist any more")
    s.stop(m.group(1))
    return {"ok": True}


def _get_runs(s: Session, m: Any, q: Query, b: Any) -> Any:
    return [r.view() for r in list(s.runs.values())]


def _delete_run(s: Session, m: Any, q: Query, b: Any) -> Any:
    s.delete_run(int(m.group(1)))
    return {"ok": True}


def _pin_run(s: Session, m: Any, q: Query, b: Any) -> Any:
    s.pin_run(int(m.group(1)), bool((b or {}).get("pinned", True)), str((b or {}).get("title") or ""))
    return {"ok": True}


def _expression(q: Query) -> Tuple[int, str]:
    run, expr = _one(q, "run"), _one(q, "expr")
    if not run or not run.isdigit() or not expr:
        raise Problem(400, "give run and expr")
    return int(run), expr


def _trace(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, expr = _expression(q)
    return s.trace(run, expr, _number(q, "from"), _number(q, "to"), int(_number(q, "n") or 1200))


def _measure(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, expr = _expression(q)
    return s.measure(run, expr, _number(q, "from"), _number(q, "to"))


def _at(s: Session, m: Any, q: Query, b: Any) -> Any:
    run = _expression(q)[0]
    try:
        places = [float(x) for x in q.get("x", [])]
    except ValueError:
        raise Problem(400, "x must be a number") from None
    return s.at(run, q["expr"], places)


def _values(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, exprs = _need(b, "run", "exprs")
    return s.values(int(run), [str(e) for e in exprs])


def _csv(s: Session, m: Any, q: Query, b: Any) -> Any:
    run = _expression(q)[0]
    return Raw(s.csv(run, q["expr"]).encode("utf-8"), "text/csv; charset=utf-8", "%s-run%d.csv" % (s.project.name, run))


def _deck(s: Session, m: Any, q: Query, b: Any) -> Any:
    return Raw(s.project.deck().text().encode("utf-8"), "text/plain; charset=utf-8", "%s.cir" % s.project.name)


def _explain(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.explain(_one(q, "expr", ""))


def _search(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.search_models(_one(q, "q", ""))


def _files(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.model_files()


def _upload(s: Session, m: Any, q: Query, b: Any) -> Any:
    name, data = _need(b, "name", "data")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        raise Problem(400, "data must be base64 text") from None
    return s.upload(str(name), raw)


def _symbol(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = b or {}
    return s.make_symbol(str(b.get("name") or ""), str(b.get("file") or ""))


def _plan(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"changes": writeback.plan(s.project), "locks": [p.name for p in writeback.locks(s.project)]}


def _write_back(s: Session, m: Any, q: Query, b: Any) -> Any:
    (refs,) = _need(b, "refs")
    return s.write_back([str(r) for r in refs])


def _select(s: Session, m: Any, q: Query, b: Any) -> Any:
    if s.link is None:
        raise Problem(422, "KiSpice has no connection to the KiCad PCB editor.")
    return {"count": s.link.select([str(x) for x in (b or {}).get("refs") or []], [str(x) for x in (b or {}).get("nets") or []], [str(x) for x in (b or {}).get("pads") or []])}


def _info(s: Session, m: Any, q: Query, b: Any) -> Any:
    from . import bench as benchmod
    from .expr import FUNCTIONS

    return {"version": __version__, "sources": benchmod.SOURCES, "loads": benchmod.LOADS, "instruments": {k: v[0] for k, v in benchmod.INSTRUMENTS.items()}, "shapes": benchmod.SHAPES,
            "analyses": benchmod.ANALYSES, "presets": benchmod.PRESETS, "functions": sorted(FUNCTIONS), "analysis_title": title(s.project.bench["analysis"])}


ROUTES: List[Tuple[str, str, Route]] = [
    ("GET", r"/api/info", _info),
    ("GET", r"/api/state", _get_state),
    ("GET", r"/api/op", _get_op),
    ("POST", r"/api/op", _refresh),
    ("GET", r"/api/sheet/(\d+)/svg", _get_svg),
    ("GET", r"/api/sheet/(\d+)", _get_sheet),
    ("GET", r"/api/board", _get_board),
    ("PUT", r"/api/bench", _put_bench),
    ("POST", r"/api/set", _set),
    ("POST", r"/api/part", _part),
    ("POST", r"/api/(undo|redo)", _undo),
    ("POST", r"/api/supplies", _supplies),
    ("POST", r"/api/run", _run),
    ("POST", r"/api/sweep", _sweep),
    ("POST", r"/api/montecarlo", _monte_carlo),
    ("POST", r"/api/sensitivity", _sensitivity),
    ("POST", r"/api/solve", _solve),
    ("GET", r"/api/checks", _get_checks),
    ("POST", r"/api/checks", _checks),
    ("GET", r"/api/debug/bringup", _bring_up),
    ("POST", r"/api/debug/find", _find),
    ("GET", r"/api/jobs/(\w+)", _get_job),
    ("DELETE", r"/api/jobs/(\w+)", _stop_job),
    ("GET", r"/api/runs", _get_runs),
    ("DELETE", r"/api/runs/(\d+)", _delete_run),
    ("POST", r"/api/runs/(\d+)", _pin_run),
    ("GET", r"/api/trace", _trace),
    ("GET", r"/api/measure", _measure),
    ("GET", r"/api/at", _at),
    ("POST", r"/api/values", _values),
    ("GET", r"/api/csv", _csv),
    ("GET", r"/api/deck", _deck),
    ("GET", r"/api/explain", _explain),
    ("GET", r"/api/models/search", _search),
    ("GET", r"/api/models/files", _files),
    ("POST", r"/api/models/symbol", _symbol),
    ("POST", r"/api/upload", _upload),
    ("GET", r"/api/writeback", _plan),
    ("POST", r"/api/writeback", _write_back),
    ("POST", r"/api/kicad/select", _select),
]
_COMPILED = [(method, re.compile(pattern + r"\Z"), route) for method, pattern, route in ROUTES]


class Handler(BaseHTTPRequestHandler):
    """Answers the requests of one connection."""

    protocol_version = "HTTP/1.1"
    server_version = "KiSpice"
    sys_version = ""
    server: "Server"

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def log_message(self, format: str, *args: Any) -> None:
        if self.server.verbose:
            super().log_message(format, *args)

    # ---- access --------------------------------------------------------------------------------------------------------------

    def _allowed(self, method: str) -> None:
        """Refuse other hosts and pages. A page on the internet then cannot use the server, also not with a changed DNS name."""
        names = {"127.0.0.1:%d" % self.server.port, "localhost:%d" % self.server.port}
        if self.headers.get("Host", "") not in names:
            raise Problem(403, "wrong host")
        origin = self.headers.get("Origin")
        if origin is not None and origin not in {"http://" + n for n in names}:
            raise Problem(403, "wrong origin")
        if method != "GET" and origin is None and self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            raise Problem(403, "wrong origin")

    def _known(self) -> bool:
        given = self.headers.get("X-KiSpice-Token") or ""
        for item in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = item.strip().partition("=")
            if name == self.server.cookie:
                given = given or value
        return hmac.compare_digest(given.encode("utf-8"), self.server.token.encode("utf-8"))

    # ---- requests ------------------------------------------------------------------------------------------------------------

    def _handle(self, method: str) -> None:
        self.server.touched = time.monotonic()
        try:
            url = urlsplit(self.path)
            path, query = unquote(url.path), parse_qs(url.query, keep_blank_values=True)
            self._allowed(method)
            body = self._body(method)
            if method == "GET" and path == "/" and query.get("token"):
                return self._enter(query["token"][0])
            if not self._known():
                raise Problem(401, "Open KiSpice from KiCad or from the terminal. This page has no access.")
            if method == "GET" and path == "/api/events":
                return self._events()
            if method == "POST" and path == "/api/quit":
                self._send(200, to_json({"ok": True}), "application/json")
                self.server.quit()
                return
            for wanted, pattern, route in _COMPILED:
                found = pattern.match(path) if wanted == method else None
                if found:
                    answer = route(self.server.session, found, query, body)
                    if isinstance(answer, Raw):
                        return self._send(200, answer.data, answer.kind, answer.name)
                    return self._send(200, to_json(answer), "application/json")
            if method == "GET" and not path.startswith("/api/"):
                return self._static(path)
            raise Problem(404, "not found")
        except Problem as exc:
            self._fail(exc.status, str(exc), **exc.more)
        except Conflict as exc:
            self._fail(409, str(exc), rev=self.server.session.rev)
        except USER_ERRORS as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout)):
                self.close_connection = True
                return
            self._fail(422, _text(exc), parts=list(getattr(exc, "parts", [])), **({"rerun": True} if isinstance(exc, NotMeasured) else {}))
        except Exception as exc:
            traceback.print_exc()
            self._fail(500, "KiSpice has a fault (%s: %s). The terminal shows the details." % (type(exc).__name__, exc))

    def _body(self, method: str) -> Any:
        length = self.headers.get("Content-Length") or "0"
        if self.headers.get("Transfer-Encoding") or not length.isdigit():
            self.close_connection = True
            raise Problem(400, "the request needs a Content-Length")
        if int(length) > LARGEST:
            self.close_connection = True
            raise Problem(413, "the file is too large")
        data = self.rfile.read(int(length)) if int(length) else b""
        if method not in ("POST", "PUT") or not data:
            return None
        # A form of another page cannot send this type without asking the server first.
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise Problem(415, "the request must be JSON")
        try:
            return json.loads(data.decode("utf-8"))
        except ValueError:
            raise Problem(400, "the request is not correct JSON") from None

    def _head(self, status: int, kind: str, length: Optional[int]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if length is not None:
            self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", POLICY)

    def _send(self, status: int, data: bytes, kind: str, name: str = "") -> None:
        self._head(status, kind, len(data))
        if name:
            self.send_header("Content-Disposition", 'attachment; filename="%s"' % re.sub(r"[^\w.+-]+", "_", name))
        self.end_headers()
        self.wfile.write(data)

    def _fail(self, status: int, text: str, **more: Any) -> None:
        try:
            self._send(status, to_json(dict(more, error=text)), "application/json")
        except OSError:
            self.close_connection = True

    def _enter(self, token: str) -> None:
        """Change the token of the start address into a cookie, so that the address bar does not show it."""
        if not hmac.compare_digest(token.encode("utf-8"), self.server.token.encode("utf-8")):
            raise Problem(401, "This address is not valid any more. Open KiSpice again.")
        self.send_response(303)
        self.send_header("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Strict" % (self.server.cookie, self.server.token))
        self.send_header("Location", "/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _static(self, path: str) -> None:
        name = "index.html" if path == "/" else path.lstrip("/")
        target = (WEB / name).resolve()
        if WEB not in target.parents or not target.is_file():
            raise Problem(404, "not found")
        kind = {".js": "text/javascript; charset=utf-8", ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}.get(target.suffix)
        self._send(200, target.read_bytes(), kind or mimetypes.guess_type(target.name)[0] or "application/octet-stream")

    def _events(self) -> None:
        """Send the events of the session until the page closes."""
        session = self.server.session
        events = session.listen()
        self.close_connection = True
        try:
            self._head(200, "text/event-stream", None)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"retry: 1000\n\nevent: hello\ndata: %s\n\n" % to_json({"rev": session.rev, "version": __version__}))
            self.wfile.flush()
            while True:
                try:
                    name, data = events.get(timeout=10.0)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                self.wfile.write(b"event: %s\ndata: %s\n\n" % (name.encode("ascii"), to_json(data)))
                self.wfile.flush()
                if name == "closed":
                    return
        except OSError:
            pass
        finally:
            session.forget(events)
            self.server.touched = time.monotonic()


class Server(ThreadingHTTPServer):
    """Serves one session."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, session: Session, port: int = 0, verbose: bool = False, idle: float = 0.0):
        super().__init__(("127.0.0.1", port), Handler)
        self.session, self.verbose, self.idle = session, verbose, idle
        self.port: int = self.server_address[1]
        self.token = secrets.token_urlsafe(24)
        self.cookie = "kispice_%d" % self.port
        self.touched = time.monotonic()
        self._ending = threading.Event()

    @property
    def url(self) -> str:
        """Return the address that opens the page."""
        return "http://127.0.0.1:%d/?token=%s" % (self.port, self.token)

    def handle_error(self, request: Any, client_address: Any) -> None:
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout)):
            return
        super().handle_error(request, client_address)

    def quit(self) -> None:
        """Stop the server and the session."""
        if not self._ending.is_set():
            self._ending.set()
            threading.Thread(target=self.shutdown, daemon=True).start()

    def _wait_for_idle(self) -> None:
        while not self._ending.wait(5.0):
            if self.session.listeners == 0 and time.monotonic() - self.touched > self.idle:
                self.quit()

    def run(self) -> None:
        """Serve until quit() or Ctrl+C."""
        if self.idle:
            threading.Thread(target=self._wait_for_idle, daemon=True).start()
        try:
            self.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            self._ending.set()
            self.session.close()
            self.server_close()
