"""Run decks in ngspice worker processes and read the results."""

from __future__ import annotations

import array
import atexit
import json
import mmap
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set

from .. import kicad, log, safety

GET_CODE_MODELS = "On Ubuntu and Debian they are in the package ngspice: sudo apt install ngspice."
_NO_MEMORY = re.compile("can't allocate|memory required")


class EngineError(RuntimeError):
    """ngspice is missing, stopped or refused the circuit."""

    def __init__(self, message: str, log: Optional[List[str]] = None):
        super().__init__(message)
        self.log = log or []
        self.parts: List[str] = []


class Cancelled(EngineError):
    """The user stopped the run."""


class Plot:
    """The vectors of one analysis. The data stays on disk until it is read."""

    def __init__(self, path: Path, entry: Dict[str, Any]):
        self.path = path
        self.command: str = entry["command"]
        self.partial: bool = bool(entry.get("partial"))
        self._vectors: Dict[str, List[int]] = entry["vectors"]
        self._cache: Dict[str, Any] = {}

    @property
    def names(self) -> List[str]:
        return list(self._vectors)

    def __contains__(self, name: str) -> bool:
        return name.lower() in self._vectors

    def read(self, name: str) -> Any:
        """Return a vector: array of float, or list of complex."""
        key = name.lower()
        if key not in self._cache:
            offset, length, is_complex = self._vectors[key]
            data = array.array("d")
            with open(str(self.path), "rb") as f:
                f.seek(offset)
                data.fromfile(f, length * (2 if is_complex else 1))
            self._cache[key] = [complex(data[i], data[i + 1]) for i in range(0, len(data), 2)] if is_complex else data
        return self._cache[key]

    def sample(self, names: Iterable[str], most: int) -> Dict[str, List[Any]]:
        """Return each vector with `most` to twice as many of its values, at equal distances. The rest of the data stays on the disk."""
        out: Dict[str, List[Any]] = {}
        entries = {name: self._vectors[name.lower()] for name in names}
        if not entries:
            return out
        with open(str(self.path), "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m, memoryview(m) as raw, raw.cast("d") as data:
            for name, (offset, length, is_complex) in entries.items():
                first, width = offset // 8, 2 if is_complex else 1
                parts = [data[first + i:first + width * length:width * max(1, length // most)].tolist() for i in range(width)]
                out[name] = [complex(a, b) for a, b in zip(*parts)] if is_complex else parts[0]
        return out

    def scalar(self, name: str) -> float:
        """Return the first value of a vector."""
        v = self.read(name)[0]
        return v.real if isinstance(v, complex) else v


class Run:
    """The result of one deck."""

    def __init__(self, folder: Path, answer: Dict[str, Any], temporary: bool = False):
        self.folder = folder
        self.ok: bool = bool(answer.get("ok"))
        self.error: str = answer.get("error") or ""
        self.log: List[str] = answer.get("log") or []
        self.load_time: float = answer.get("load_time") or 0.0
        self.run_time: float = answer.get("run_time") or 0.0
        self.plots: List[Plot] = [Plot(folder / "data.bin", e) for e in answer.get("plots") or []]
        self._temporary = temporary
        self._reason = ""

    def refuse(self, reason: str) -> None:
        """Make a run that ngspice reports as good a failed one."""
        self.ok, self.error, self._reason = False, reason, reason

    def close(self) -> None:
        """Delete the files of a temporary run."""
        if self._temporary:
            self.delete()

    def delete(self) -> None:
        """Delete the files of the run."""
        shutil.rmtree(str(self.folder), ignore_errors=True)
        self._temporary = False

    def __enter__(self) -> "Run":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def messages(self) -> List[str]:
        """Return the reason of refuse(), and the errors and warnings of ngspice without the usual noise."""
        out: List[str] = [self._reason] if self._reason else []
        for line in self.log:
            text = line.split(" ", 1)[1].strip() if line.startswith(("stdout ", "stderr ")) and " " in line else line.strip()
            low = text.lower()
            if any(w in low for w in ("error", "warning", "singular", "aborted", "timestep", "unknown", "fatal", "can't", "cannot", "undefined", "failed", "no such")):
                if not any(w in low for w in ("compatibility", "rshunt", "no graphics", "singular matrix:  check node", "note:")) and text not in out:
                    out.append(text)
        return out[:40]


class Worker:
    """One ngspice process."""

    def __init__(self, info: Optional[kicad.KiCad] = None):
        self.info = info or kicad.find()
        self.runs = 0
        self._proc: Optional[subprocess.Popen] = None
        self._queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue()
        self._errors: List[str] = []
        self._lock = threading.Lock()
        self._stopping = threading.Lock()
        self._closed = False

    def _start(self) -> None:
        if self._closed:
            raise EngineError("KiSpice is closing")
        if not self.info.ngspice:
            raise EngineError("libngspice was not found. Install KiCad 9.0.1 or later from kicad.org. Is it in another folder? Then set the environment variable KISPICE_NGSPICE to its path.")
        problems = []
        for python in _interpreters(self.info):
            try:
                self._spawn(python)
                answer = self._ask({"do": "init", "library": self.info.ngspice, "codemodels": self.info.codemodels}, 60.0, None, None)
            except EngineError as exc:
                if self._closed:
                    self.stop()
                    raise EngineError("KiSpice is closing") from exc
                problems.append("%s: %s" % (python, exc))
                self.stop()
                continue
            if answer.get("ok"):
                return
            problems.append("%s: %s" % (python, answer.get("error")))
            self.stop()
        raise EngineError("libngspice did not load. " + " | ".join(problems))

    def _spawn(self, python: str) -> None:
        flags = {"creationflags": 0x08000000} if os.name == "nt" else {}
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        env.pop("PYTHONHOME", None)
        empty = kicad.cache_dir() / "empty"  # ngspice runs a .spiceinit, spice.rc or spinit of its folder, and models look there for files
        empty.mkdir(exist_ok=True)
        with self._lock:
            if self._closed:
                raise EngineError("KiSpice is closing")
            self._queue = queue.Queue()
            self._errors = []
            proc = subprocess.Popen(
                [python, "-I", str(Path(__file__).resolve().with_name("worker.py"))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=str(empty), **flags)
            self._proc = proc
            q, errors = self._queue, self._errors
        threading.Thread(target=_pump, args=(proc.stdout, q), daemon=True).start()
        threading.Thread(target=_drain, args=(proc.stderr, errors), daemon=True).start()
        self.runs = 0

    def close(self) -> None:
        """Stop the process and keep it from starting again."""
        with self._lock:
            self._closed = True
        self.stop()

    def stop(self) -> None:
        """Kill the process. It has ended on return, also when another thread stops it: Windows cannot delete the files of a live process."""
        with self._stopping:
            with self._lock:
                proc, self._proc = self._proc, None
            if proc is None:
                return
            try:
                proc.kill()
                proc.wait(5)
            except (OSError, subprocess.TimeoutExpired):
                pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream:
                        stream.close()
                except (OSError, ValueError):
                    pass

    def _ask(self, request: Dict[str, Any], timeout: float, progress: Optional[Callable[[str], None]], cancel: Optional[threading.Event], record: bool = True) -> Dict[str, Any]:
        with self._lock:
            proc = self._proc
            q = self._queue
            errors = self._errors
        if proc is None or proc.stdin is None:
            raise EngineError("the ngspice process stopped")
        try:
            proc.stdin.write((json.dumps(request) + "\n").encode("utf-8"))
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise EngineError("the ngspice process stopped: %s" % " ".join(errors[-3:])) from exc
        end = time.monotonic() + timeout
        while True:
            if cancel is not None and cancel.is_set():
                self.stop()
                raise Cancelled("the run was stopped")
            left = end - time.monotonic()
            if left <= 0:
                self.stop()
                raise EngineError("the run took more than %g s and was stopped" % timeout)
            try:
                message = q.get(timeout=min(left, 0.1))
            except queue.Empty:
                continue
            if message is None:
                self.stop()
                if record:
                    log.ngspice(errors[-20:], error="ngspice crashed during the run", ok=False, stage="crash")
                raise EngineError("ngspice crashed during the run. The next run starts it again." + "".join(" " + e for e in errors[-3:]))
            if "progress" in message:
                if progress:
                    progress(message["progress"])
                continue
            return message

    def run(self, deck: Sequence[str], commands: Sequence[str], folder: Optional[Path] = None, timeout: float = 60.0,
            progress: Optional[Callable[[str], None]] = None, cancel: Optional[threading.Event] = None, record: bool = True) -> Run:
        """Load the deck, run the commands and return the result. No other way leads to ngspice, so the deck is tested here."""
        try:
            request = {"do": "run", "deck": safety.check_deck(deck), "commands": safety.check_commands(commands)}
        except safety.Refused as exc:
            raise EngineError(str(exc)) from exc
        proc = self._proc
        if proc is None or proc.poll() is not None or self.runs >= 200:
            self.stop()
            self._start()
        temporary = folder is None
        where = Path(tempfile.mkdtemp(prefix="kispice-tmp-")) if folder is None else Path(folder).resolve()
        where.mkdir(parents=True, exist_ok=True)
        self.runs += 1
        try:
            answer = self._ask(dict(request, path=str(where / "data.bin")), timeout, progress, cancel, record=record)
        except EngineError:
            if temporary:
                shutil.rmtree(str(where), ignore_errors=True)
            raise
        if answer.get("fatal"):
            self.stop()
        elif not answer.get("ok"):
            self.runs += 1000
        run = Run(where, answer, temporary)
        if record:
            log.ngspice(run.log, error=run.error, ok=run.ok, stage=str(answer.get("stage") or ""))
        if answer.get("fatal") and any(_NO_MEMORY.search(line) for line in run.log):
            run.close()
            raise EngineError("The run needs more memory than this computer has free. Make the run shorter or its longest step larger.")
        if not run.ok and not self.info.codemodels and any("MIF-ERROR" in line for line in run.log):
            run.close()
            raise EngineError("This circuit needs the code models of ngspice, for example for a logic gate or a POLY source. KiSpice did not find them. %s "
                              "Then start KiSpice again." % GET_CODE_MODELS)
        return run


def _pump(stream: Any, out: "queue.Queue[Optional[Dict[str, Any]]]") -> None:
    try:
        for line in iter(stream.readline, b""):
            try:
                out.put(json.loads(line.decode("utf-8", "replace")))
            except ValueError:
                pass
    except (OSError, ValueError):
        pass
    out.put(None)


def _drain(stream: Any, out: List[str]) -> None:
    try:
        for line in iter(stream.readline, b""):
            out.append(line.decode("utf-8", "replace").rstrip())
            del out[:-50]
    except (OSError, ValueError):
        pass


def _interpreters(info: kicad.KiCad) -> List[str]:
    """Return the Python programs that can load libngspice: this one, then the one of KiCad."""
    out = [sys.executable] if sys.executable else []
    if len(info.cli) == 1:
        folder = Path(info.cli[0]).resolve().parent
        for rel in ("../Frameworks/Python.framework/Versions/Current/bin/python3", "python.exe"):
            candidate = folder / rel
            if candidate.exists():
                out.append(os.path.normpath(str(candidate)))
    return out


class Pool:
    """Up to size workers for sweeps, Monte Carlo runs and fault search."""

    def __init__(self, size: int = 0, info: Optional[kicad.KiCad] = None):
        self.size = size or max(1, min(3, (os.cpu_count() or 2) - 1))
        self.info = info or kicad.find()
        self._idle: List[Worker] = []
        self._all: Set[Worker] = set()
        self._closed = False
        self._lock = threading.Lock()
        atexit.register(self.close)

    def close(self) -> None:
        """Stop all workers and close the pool."""
        with self._lock:
            self._closed = True
            workers = list(self._all)
            self._all.clear()
            self._idle.clear()
        for w in workers:
            w.close()

    def take(self) -> Worker:
        """Return a free worker. Give it back with give()."""
        with self._lock:
            if self._closed:
                raise EngineError("KiSpice is closing")
            worker = self._idle.pop() if self._idle else Worker(self.info)
            self._all.add(worker)
            return worker

    def give(self, worker: Worker) -> None:
        """Return a worker to the pool."""
        with self._lock:
            if not self._closed and len(self._idle) < self.size:
                self._idle.append(worker)
                return
            self._all.discard(worker)
        worker.stop()

    def run(self, deck: Sequence[str], commands: Sequence[str], **options: Any) -> Run:
        """Run one deck on a free worker."""
        worker = self.take()
        try:
            return worker.run(deck, commands, **options)
        finally:
            self.give(worker)

    def map(self, jobs: Sequence[Any], work: Callable[[Worker, Any], Any], cancel: Optional[threading.Event] = None,
            progress: Optional[Callable[[int, int], None]] = None) -> List[Any]:
        """Call work(worker, job) for each job, in parallel. An exception becomes the result of its job."""
        results: List[Any] = [None] * len(jobs)
        position = iter(range(len(jobs)))
        done = [0]

        def loop() -> None:
            try:
                worker = self.take()
            except EngineError:  # the pool closed
                return
            try:
                while not (cancel is not None and cancel.is_set()):
                    with self._lock:
                        i = next(position, None)
                    if i is None:
                        return
                    try:
                        results[i] = work(worker, jobs[i])
                    except Exception as exc:
                        results[i] = exc
                    with self._lock:
                        done[0] += 1
                        count = done[0]
                    if progress:
                        progress(count, len(jobs))
            finally:
                self.give(worker)

        threads = [threading.Thread(target=loop, daemon=True) for _ in range(min(self.size, len(jobs)))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if cancel is not None and cancel.is_set():
            raise Cancelled("the run was stopped")
        if self._closed:
            raise EngineError("KiSpice is closing")
        return results
