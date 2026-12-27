"""The web server of KiSpice. It listens on 127.0.0.1 only and needs a token."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.client
import json
import math
import mimetypes
import os
import queue
import re
import secrets
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__, log
from . import features as _features
from .api import Problem, Query, Raw, Route, analysis_in, as_list, as_object, need, number_of, one
from .kicad import cache_dir, writeback
from .remove import LocalServer
from .session import USER_ERRORS, Conflict, Session, _text, to_json
from .sim.analysis import NotMeasured, title

WEB = Path(__file__).resolve().parent / "web"
LARGEST = 64 * 1024 * 1024  # bytes in a request
POLICY = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'"



def _reject_constant(text: str) -> Any:
    raise ValueError("%s is not allowed in JSON" % text)


def _finite(text: str) -> float:
    """Read a number of JSON. 1e309 is correct JSON, but it becomes infinity."""
    value = float(text)
    return value if math.isfinite(value) else _reject_constant(text)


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
    bench, rev = need(b, "bench", "rev")
    s.set_bench(bench, rev)
    return s.state()


def _set(s: Session, m: Any, q: Query, b: Any) -> Any:
    (changes,) = need(b, "changes")
    if not isinstance(changes, dict):
        raise Problem(400, "changes must be an object")
    s.set_values(changes)
    return {"rev": s.rev, "circuit": s.circuit}


def _part(s: Session, m: Any, q: Query, b: Any) -> Any:
    ref, changes = need(b, "ref", "changes")
    if not isinstance(changes, dict):
        raise Problem(400, "changes must be an object")
    s.set_part(str(ref), changes, bool(b.get("everywhere")))
    return s.state()


def _undo(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"done": s.undo(m.group(1) == "redo"), "rev": s.rev}


def _supplies(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"added": s.add_supplies(), "rev": s.rev}


def _run(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = as_object(b)
    return s.start_run(analysis_in(b), bool(b.get("live")), bool(b.get("currents"))).view()


def _checks(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.start_checks().view()


def _get_checks(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.check_rows()


def _refresh(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.refresh().view()


def _get_job(s: Session, m: Any, q: Query, b: Any) -> Any:
    job = s.jobs.get(m.group(1))
    if job is None:
        raise Problem(404, "the job does not exist any more")
    return job.view(full=True)


def _stop_job(s: Session, m: Any, q: Query, b: Any) -> Any:
    if not s.stop(m.group(1)):
        raise Problem(404, "the job does not exist any more")
    return {"ok": True}


def _get_runs(s: Session, m: Any, q: Query, b: Any) -> Any:
    return [r.view() for r in list(s.runs.values())]


def _delete_run(s: Session, m: Any, q: Query, b: Any) -> Any:
    s.delete_run(int(m.group(1)))
    return {"ok": True}


def _pin_run(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = as_object(b)
    s.pin_run(int(m.group(1)), bool(b.get("pinned", True)), str(b.get("title") or ""))
    return {"ok": True}


def _expression(q: Query) -> Tuple[int, str]:
    run, expr = one(q, "run"), one(q, "expr")
    if not run or not run.isdigit() or not expr:
        raise Problem(400, "give run and expr")
    return int(run), expr


def _trace(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, expr = _expression(q)
    return s.trace(run, expr, number_of(q, "from"), number_of(q, "to"), int(number_of(q, "n") or 1200))


def _measure(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, expr = _expression(q)
    return s.measure(run, expr, number_of(q, "from"), number_of(q, "to"))


def _at(s: Session, m: Any, q: Query, b: Any) -> Any:
    run = _expression(q)[0]
    try:
        places = [float(x) for x in q.get("x", [])]
    except ValueError:
        raise Problem(400, "x must be a number") from None
    if not all(math.isfinite(x) for x in places):
        raise Problem(400, "x must be a finite number")
    return s.at(run, q["expr"], places)


def _values(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, exprs = need(b, "run", "exprs")
    exprs = as_list(exprs, "exprs")
    try:
        if isinstance(run, bool):
            raise ValueError()
        run_id = int(run)
    except (ValueError, TypeError, OverflowError):
        raise Problem(400, "run must be an integer") from None
    return s.values(run_id, [str(e) for e in exprs])


def _csv(s: Session, m: Any, q: Query, b: Any) -> Any:
    run = _expression(q)[0]
    return Raw(s.csv(run, q["expr"]).encode("utf-8"), "text/csv; charset=utf-8", "%s-run%d.csv" % (s.project.name, run))


def _deck(s: Session, m: Any, q: Query, b: Any) -> Any:
    return Raw(s.project.deck().text().encode("utf-8"), "text/plain; charset=utf-8", "%s.cir" % s.project.name)


def _explain(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.explain(one(q, "expr", ""))


def _search(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.search_models(one(q, "q", ""))


def _files(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.model_files(str(one(q, "ref", "")))


def _upload(s: Session, m: Any, q: Query, b: Any) -> Any:
    name, data = need(b, "name", "data")
    if not isinstance(data, str):
        raise Problem(400, "data must be base64 text")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        raise Problem(400, "data must be base64 text") from None
    return s.upload(str(name), raw)


def _symbol(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = as_object(b)
    return s.make_symbol(*(str(b.get(key) or "") for key in ("name", "file", "ref")))


def _plan(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"changes": writeback.plan(s.project), "locks": [p.name for p in writeback.locks(s.project)]}


def _write_back(s: Session, m: Any, q: Query, b: Any) -> Any:
    (refs,) = need(b, "refs")
    refs = as_list(refs, "refs")
    return s.write_back([str(r) for r in refs])


def _select(s: Session, m: Any, q: Query, b: Any) -> Any:
    if s.link is None:
        raise Problem(422, "KiSpice has no connection to the KiCad PCB editor.")
    b = as_object(b)
    refs = [] if b.get("refs") is None else as_list(b["refs"], "refs")
    nets = [] if b.get("nets") is None else as_list(b["nets"], "nets")
    pads = [] if b.get("pads") is None else as_list(b["pads"], "pads")
    return {"count": s.link.select([str(x) for x in refs], [str(x) for x in nets], [str(x) for x in pads])}


def _get_remove(s: Session, m: Any, q: Query, b: Any) -> Any:
    from . import remove

    return remove.plan(projects=[s.project.root])


def _info(s: Session, m: Any, q: Query, b: Any) -> Any:
    from . import bench as benchmod
    from .expr import FUNCTIONS

    return {"version": __version__, "root": str(s.project.root), "sources": benchmod.SOURCES, "loads": benchmod.LOADS, "instruments": {k: v[0] for k, v in benchmod.INSTRUMENTS.items()}, "shapes": benchmod.SHAPES,
            "analyses": benchmod.ANALYSES, "presets": benchmod.PRESETS, "functions": sorted(FUNCTIONS), "analysis_title": title(s.project.bench["analysis"])}


ROUTES: List[Route] = [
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
    ("GET", r"/api/checks", _get_checks),
    ("POST", r"/api/checks", _checks),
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
    ("GET", r"/api/remove", _get_remove),
    ("POST", r"/api/kicad/select", _select),
]
_REQUEST_QUERY = re.compile(r"([A-Z]+\s+[^\s?#]*)[?#][^\s]*")


def _clean_log(text: str, token: str) -> str:
    """Remove query text, fragments and the server token from a request log line."""
    out = _REQUEST_QUERY.sub(r"\1", text)
    return out.replace(token, "<token>") if token else out


def _compile_routes() -> List[Tuple[str, "re.Pattern[str]", Any]]:
    return [(method, re.compile(pattern + r"\Z"), route) for method, pattern, route in ROUTES + [r for f in _features.FEATURES for r in getattr(f, "ROUTES", [])]]


_COMPILED = _compile_routes()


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
        text = _clean_log(format % args, self.server.token)
        log.note(text)
        if self.server.verbose:
            sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), text))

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
        # An answer before the body was read ends the connection. The server would take the body for the next request.
        last, self.close_connection = self.close_connection, True
        try:
            url = urlsplit(self.path)
            path, query = unquote(url.path), parse_qs(url.query, keep_blank_values=True)
            self._allowed(method)
            body = self._body(method)
            self.close_connection = last
            if method == "GET" and path == "/" and query.get("token"):
                return self._enter(query["token"][0])
            if not self._known():
                raise Problem(401, "Open KiSpice from KiCad or from the terminal. This page has no access.")
            if method != "GET" and not self.headers.get("X-KiSpice-Token"):
                if self.headers.get("X-KiSpice-Instance") != self.server.instance:
                    raise Problem(403, "This page is no longer connected to its project. Open KiSpice again.")
            if method == "GET" and path == "/api/events":
                return self._events()
            if method == "POST" and path == "/api/quit":
                self._send(200, to_json({"ok": True}), "application/json")
                self.server.quit()
                return
            if method == "POST" and path == "/api/remove":
                from . import remove

                obj = as_object(body)
                groups = [] if obj.get("delete") is None else as_list(obj["delete"], "delete")
                if not all(isinstance(g, str) and g in remove.GROUPS for g in groups):
                    raise Problem(400, "delete must be a list of bench, backups or models")
                url_text = remove.start_helper(delete=groups, projects=[self.server.session.project.root], server_url=self.server.url)
                self._send(200, to_json({"url": url_text}), "application/json")
                self.server.quit()
                return
            for wanted, pattern, route in self.server.routes:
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
            code = log.failed(exc)
            self._fail(500, log.fault_text(code), code=code)

    def _body(self, method: str) -> Any:
        length = self.headers.get("Content-Length") or "0"
        if self.headers.get("Transfer-Encoding") or not re.fullmatch(r"[0-9]{1,12}", length):
            raise Problem(400, "the request needs a Content-Length")
        if int(length) > LARGEST:
            raise Problem(413, "the file is too large")
        data = self.rfile.read(int(length)) if int(length) else b""
        if method not in ("POST", "PUT") or not data:
            return None
        # A form of another page cannot send this type without asking the server first.
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise Problem(415, "the request must be JSON")
        try:
            return json.loads(data.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite)
        except (ValueError, RecursionError):
            raise Problem(400, "the request is not correct JSON") from None

    def _head(self, status: int, kind: str, length: Optional[int]) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        if length is not None:
            self.send_header("Content-Length", str(length))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", POLICY)

    def _send(self, status: int, data: bytes, kind: str, name: str = "") -> None:
        self._head(status, kind, len(data))
        if name:
            clean = re.sub(r"[^\w.+-]+", "_", name)
            text = 'attachment; filename="%s"' % re.sub(r"[^\w.+-]+", "_", name, flags=re.ASCII)
            self.send_header("Content-Disposition", text if clean.isascii() else text + "; filename*=UTF-8''" + quote(clean))  # a header holds only latin-1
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
        data = target.read_bytes()
        if target == WEB / "index.html":
            data = data.replace(b"__KISPICE_INSTANCE__", self.server.instance.encode("ascii"))
        self._send(200, data, kind or mimetypes.guess_type(target.name)[0] or "application/octet-stream")

    def _events(self) -> None:
        """Send the events of the session until the page closes."""
        session = self.server.session
        events = session.listen()
        self.close_connection = True
        try:
            self._head(200, "text/event-stream", None)
            self.end_headers()
            self.wfile.write(b"retry: 1000\n\nevent: hello\ndata: %s\n\n" % to_json({"rev": session.rev, "version": __version__, "instance": self.server.instance}))
            self.wfile.flush()
            while True:
                try:
                    name, data = events.get(timeout=10.0)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if name == "lost":  # the page connects again and reads everything
                    return
                self.wfile.write(b"event: %s\ndata: %s\n\n" % (name.encode("ascii"), to_json(data)))
                self.wfile.flush()
                if name == "closed":
                    return
        except OSError:
            pass
        finally:
            self.server.touched = time.monotonic()
            session.forget(events)


class OpenProject:
    """The note that tells where a project is open. A second start then shows the same page, and two servers do not write one bench file."""

    def __init__(self, root: Path):
        self.root = str(Path(root).resolve())
        self.file = cache_dir() / "open" / (hashlib.sha256(self.root.encode("utf-8", "surrogatepass")).hexdigest()[:16] + ".json")

    def find(self) -> str:
        """Return the address of a server that answers, or an empty text."""
        try:
            url = json.loads(self.file.read_text(encoding="utf-8"))["url"]
            place = urlsplit(url)
            conn = http.client.HTTPConnection("127.0.0.1", place.port or 0, timeout=3)
            try:
                conn.request("GET", "/api/info", headers={"X-KiSpice-Token": parse_qs(place.query)["token"][0]})
                answer = conn.getresponse()
                return url if answer.status == 200 and json.loads(answer.read())["root"] == self.root else ""
            finally:
                conn.close()
        except (OSError, ValueError, LookupError, TypeError, http.client.HTTPException):
            return ""

    def note(self, url: str) -> None:
        """Write the address. Only this user can read it, because it holds the token."""
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.forget()
        with os.fdopen(os.open(str(self.file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
            json.dump({"url": url, "root": self.root}, out)

    def forget(self) -> None:
        with contextlib.suppress(OSError):
            self.file.unlink()


class Server(LocalServer):
    """Serves one session."""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, session: Session, port: int = 0, verbose: bool = False, idle: float = 0.0):
        super().__init__(("127.0.0.1", port), Handler)
        self.session, self.verbose, self.idle = session, verbose, idle
        self.port: int = self.server_address[1]
        self.token = secrets.token_urlsafe(24)
        self.instance = secrets.token_urlsafe(16)
        log.hide(self.token)
        self.routes = _compile_routes()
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
            log.unhide(self.token)
            self.session.close()
            self.server_close()
