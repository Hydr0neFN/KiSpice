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
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .kicad import cache_dir, writeback
from .session import USER_ERRORS, Conflict, Session, _text, to_json
from .sim.analysis import NotMeasured, title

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
        value = float(text)
    except ValueError:
        raise Problem(400, "%s must be a number" % name) from None
    if not math.isfinite(value):
        raise Problem(400, "%s must be a finite number" % name)
    return value


def _need(body: Any, *names: str) -> List[Any]:
    """Return the named fields of a request. Raise a clear error when one is missing."""
    if not isinstance(body, dict):
        raise Problem(400, "the request needs a JSON object")
    missing = [n for n in names if n not in body]
    if missing:
        raise Problem(400, "the request has no %s" % ", ".join(missing))
    return [body[n] for n in names]


def _dict_arg(body: Any) -> Dict[str, Any]:
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise Problem(400, "the request needs a JSON object")
    return body


def _list_arg(value: Any, name: str) -> List[Any]:
    if not isinstance(value, list):
        raise Problem(400, "%s must be a list" % name)
    return value


def _analysis_arg(body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    value = body.get("analysis")
    if value is not None and not isinstance(value, dict):
        raise Problem(400, "analysis must be an object")
    return value


def _int(body: Dict[str, Any], name: str, default: int) -> int:
    value = body.get(name)
    if value in (None, ""):
        return default
    try:
        if isinstance(value, bool):
            raise ValueError()
        return int(value)
    except (ValueError, TypeError, OverflowError):
        raise Problem(400, "%s must be an integer" % name) from None


def _reject_constant(text: str) -> Any:
    raise ValueError("%s is not allowed in JSON" % text)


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
    if not isinstance(changes, dict):
        raise Problem(400, "changes must be an object")
    s.set_part(str(ref), changes, bool(b.get("everywhere")))
    return s.state()


def _undo(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"done": s.undo(m.group(1) == "redo"), "rev": s.rev}


def _supplies(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"added": s.add_supplies(), "rev": s.rev}


def _run(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = _dict_arg(b)
    return s.start_run(_analysis_arg(b), bool(b.get("live"))).view()


def _sweep(s: Session, m: Any, q: Query, b: Any) -> Any:
    (path,) = _need(b, "path")
    analysis = _analysis_arg(b)
    if b.get("values") is not None:
        from .expr import number

        values = _list_arg(b["values"], "values")
        if values:
            steps = [number(v) for v in values]
            return s.start_sweep(str(path), 0.0, 0.0, values=steps, analysis=analysis).view()
    low, high = _need(b, "low", "high")
    return s.start_sweep(str(path), _float(b, "low") or 0.0, _float(b, "high") or 0.0, _int(b, "count", 10), bool(b.get("log")), str(b.get("series") or ""), (), analysis).view()


def _monte_carlo(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = _dict_arg(b)
    exprs = [] if b.get("exprs") is None else _list_arg(b["exprs"], "exprs")
    return s.start_monte_carlo([str(e) for e in exprs], _int(b, "count", 100), _int(b, "seed", 1), bool(b.get("gauss")), _analysis_arg(b)).view()


def _sensitivity(s: Session, m: Any, q: Query, b: Any) -> Any:
    (expr,) = _need(b, "expr")
    return s.start_sensitivity(str(expr), _analysis_arg(b)).view()


def _solve(s: Session, m: Any, q: Query, b: Any) -> Any:
    path, expr, _ = _need(b, "path", "expr", "target")
    target = _float(b, "target")
    if target is None:
        raise Problem(400, "the target is empty")
    return s.start_solve(str(path), str(expr), target, _float(b, "low"), _float(b, "high"), _analysis_arg(b)).view()


def _checks(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.start_checks().view()


def _get_checks(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.check_rows()


def _find(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.start_find(_float(_dict_arg(b), "seconds") or 60.0).view()


def _heat(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.start_heat().view()


def _get_heat(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.heat()


def _network(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"pairs": s.network(str(_need(b, "text")[0]))}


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
    if not s.stop(m.group(1)):
        raise Problem(404, "the job does not exist any more")
    return {"ok": True}


def _get_runs(s: Session, m: Any, q: Query, b: Any) -> Any:
    return [r.view() for r in list(s.runs.values())]


def _delete_run(s: Session, m: Any, q: Query, b: Any) -> Any:
    s.delete_run(int(m.group(1)))
    return {"ok": True}


def _pin_run(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = _dict_arg(b)
    s.pin_run(int(m.group(1)), bool(b.get("pinned", True)), str(b.get("title") or ""))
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
    if not all(math.isfinite(x) for x in places):
        raise Problem(400, "x must be a finite number")
    return s.at(run, q["expr"], places)


def _values(s: Session, m: Any, q: Query, b: Any) -> Any:
    run, exprs = _need(b, "run", "exprs")
    exprs = _list_arg(exprs, "exprs")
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
    return s.explain(_one(q, "expr", ""))


def _search(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.search_models(_one(q, "q", ""))


def _files(s: Session, m: Any, q: Query, b: Any) -> Any:
    return s.model_files(str(_one(q, "ref", "")))


def _upload(s: Session, m: Any, q: Query, b: Any) -> Any:
    name, data = _need(b, "name", "data")
    if not isinstance(data, str):
        raise Problem(400, "data must be base64 text")
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, TypeError):
        raise Problem(400, "data must be base64 text") from None
    return s.upload(str(name), raw)


def _symbol(s: Session, m: Any, q: Query, b: Any) -> Any:
    b = _dict_arg(b)
    return s.make_symbol(*(str(b.get(key) or "") for key in ("name", "file", "ref")))


def _plan(s: Session, m: Any, q: Query, b: Any) -> Any:
    return {"changes": writeback.plan(s.project), "locks": [p.name for p in writeback.locks(s.project)]}


def _write_back(s: Session, m: Any, q: Query, b: Any) -> Any:
    (refs,) = _need(b, "refs")
    refs = _list_arg(refs, "refs")
    return s.write_back([str(r) for r in refs])


def _select(s: Session, m: Any, q: Query, b: Any) -> Any:
    if s.link is None:
        raise Problem(422, "KiSpice has no connection to the KiCad PCB editor.")
    b = _dict_arg(b)
    refs = [] if b.get("refs") is None else _list_arg(b["refs"], "refs")
    nets = [] if b.get("nets") is None else _list_arg(b["nets"], "nets")
    pads = [] if b.get("pads") is None else _list_arg(b["pads"], "pads")
    return {"count": s.link.select([str(x) for x in refs], [str(x) for x in nets], [str(x) for x in pads])}


def _info(s: Session, m: Any, q: Query, b: Any) -> Any:
    from . import bench as benchmod
    from .expr import FUNCTIONS

    return {"version": __version__, "root": str(s.project.root), "sources": benchmod.SOURCES, "loads": benchmod.LOADS, "instruments": {k: v[0] for k, v in benchmod.INSTRUMENTS.items()}, "shapes": benchmod.SHAPES,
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
    ("GET", r"/api/heat", _get_heat),
    ("POST", r"/api/heat", _heat),
    ("POST", r"/api/heat/network", _network),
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
            return json.loads(data.decode("utf-8"), parse_constant=_reject_constant)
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
