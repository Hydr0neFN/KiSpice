"""ngspice worker process.

It loads libngspice, reads one JSON command per line from stdin and writes one JSON answer per line to stdout.
This file uses no other module of the package, so each Python 3 interpreter can run it.
"""

import ctypes as C
import faulthandler
import glob
import json
import os
import queue
import re
import signal
import sys
import threading
import time


class _VecInfo(C.Structure):
    _fields_ = [
        ("name", C.c_char_p), ("type", C.c_int), ("flags", C.c_short), ("real", C.POINTER(C.c_double)), ("comp", C.c_void_p), ("length", C.c_int),
    ]


# Only these lines tell that a run failed or how it found its operating point. The log keeps them also when it is full.
_TELLS = re.compile("(?i)aborted|no such vector|transient op")
_TEXT = C.CFUNCTYPE(C.c_int, C.c_char_p, C.c_int, C.c_void_p)
_EXIT = C.CFUNCTYPE(C.c_int, C.c_int, C.c_bool, C.c_bool, C.c_int, C.c_void_p)
_DATA = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_int, C.c_int, C.c_void_p)
_INIT = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_int, C.c_void_p)
_BACK = C.CFUNCTYPE(C.c_int, C.c_bool, C.c_int, C.c_void_p)


class Ngspice(object):
    def __init__(self, library, codemodels, send):
        self.send = send
        self.log = []
        self.last_progress = 0.0
        if os.name == "nt" and os.path.isabs(library):
            os.add_dll_directory(os.path.dirname(library))
        self.lib = C.CDLL(library)
        self.callbacks = (_TEXT(self._text), _TEXT(self._status), _EXIT(self._exit), _DATA(lambda *a: 0), _INIT(lambda *a: 0), _BACK(lambda *a: 0))
        self.lib.ngSpice_Init(*(self.callbacks + (None,)))
        self.lib.ngGet_Vec_Info.restype = C.POINTER(_VecInfo)
        self.lib.ngGet_Vec_Info.argtypes = [C.c_char_p]
        self.lib.ngSpice_CurPlot.restype = C.c_char_p
        self.lib.ngSpice_AllPlots.restype = C.POINTER(C.c_char_p)
        self.lib.ngSpice_AllVecs.restype = C.POINTER(C.c_char_p)
        self.lib.ngSpice_AllVecs.argtypes = [C.c_char_p]
        self.lib.ngSpice_Command.argtypes = [C.c_char_p]
        self.models = []
        if codemodels:
            home = os.getcwd()
            for path in sorted(glob.glob(os.path.join(glob.escape(codemodels), "*.cm"))):
                name = os.path.basename(path)
                if name.startswith("._"):
                    continue
                if "'" in path:  # ngspice has no way to write this character
                    os.chdir(codemodels)
                    self.command("codemodel ./" + name)
                    os.chdir(home)
                else:
                    self.command("codemodel '%s'" % path)
                self.models.append(name)
        self.command("set ngbehavior=ltpsa")
        self.command("set noaskquit")
        self.command("set nomoremode")
        self.command("set no_auto_bridge_family")  # else a circuit can make ngspice include a file
        self.command("set num_threads=1")  # _no_programs() also stops new threads on Linux
        self.command("set no_mem_check")  # its estimate takes the first number of .tran for the step of the run, and refuses good runs on Windows
        _no_programs()

    def _text(self, text, ident, user):
        line = text.decode("utf-8", "replace") if text else ""
        if len(self.log) < 4000 or _TELLS.search(line):
            self.log.append(line)
        return 0

    def _status(self, text, ident, user):
        now = time.time()
        if now - self.last_progress > 0.15:
            self.last_progress = now
            self.send({"progress": text.decode("utf-8", "replace") if text else ""})
        return 0

    def _exit(self, status, immediate, quit_, ident, user):
        self.send({"ok": False, "fatal": True, "error": "ngspice stopped (status %d)" % status, "log": self.log[-60:]})
        os._exit(3)

    def command(self, text):
        return self.lib.ngSpice_Command(text.encode("utf-8"))

    def plot(self):
        name = self.lib.ngSpice_CurPlot()
        return name.decode("utf-8", "replace") if name else ""

    def plots(self):
        names, found = [], self.lib.ngSpice_AllPlots()
        i = 0
        while found and found[i]:
            names.append(found[i].decode("utf-8", "replace"))
            i += 1
        return names

    def vectors(self, plot):
        names, found = [], self.lib.ngSpice_AllVecs(plot.encode("utf-8"))
        i = 0
        while found and found[i]:
            names.append(found[i].decode("utf-8", "replace"))
            i += 1
        return names

    def run(self, lines, commands, path):
        """Load a circuit, run the commands and write all vectors to path. Return one entry per plot."""
        self.log = []
        self.command("destroy all")
        self.command("remcirc")
        self.log = []
        self.last_progress = 0.0
        array = (C.c_char_p * (len(lines) + 1))(*([ln.encode("utf-8") for ln in lines] + [None]))
        started = time.time()
        code = self.lib.ngSpice_Circ(array)
        loaded = time.time()
        if code != 0:
            return {"ok": False, "stage": "load", "error": "ngspice did not accept the circuit", "log": self.log, "plots": []}
        plots, ok, error = [], True, ""
        with open(path, "wb") as out:
            for text in commands:
                before_plots = set(self.plots())
                mark = len(self.log)
                code = self.command(text)
                bad = [ln for ln in self.log[mark:] if "aborted" in ln.lower() or "no such vector" in ln.lower()]
                if text.startswith(("alter ", "optran ")):
                    continue
                new_plots = [p for p in self.plots() if p not in before_plots and p != "const"]
                new_plots.reverse()  # ngSpice_AllPlots returns newest first; save in creation order (e.g. noise spectrum then total)
                if not new_plots:
                    ok, error = False, "no result from: " + text
                    break
                for name in new_plots:
                    plots.append(self._save(name, text, out))
                if code != 0 or bad or not any(p["vectors"] for p in plots[-len(new_plots):]):
                    ok, error = False, (bad[0] if bad else "failed: " + text)
                    plots[-1]["partial"] = True
                    break
        return {
            "ok": ok, "stage": "run", "error": error, "log": self.log, "plots": plots,
            "load_time": round(loaded - started, 4), "run_time": round(time.time() - loaded, 4),
        }

    def _save(self, plot, text, out):
        entry = {"command": text, "plot": plot, "vectors": {}}
        for name in self.vectors(plot):
            info = self.lib.ngGet_Vec_Info(("%s.%s" % (plot, name)).encode("utf-8"))
            if not info:
                continue
            v = info.contents
            if v.length <= 0 or not (v.real or v.comp):
                continue
            is_complex = not v.real
            size = v.length * (16 if is_complex else 8)
            offset = out.tell()
            out.write(C.string_at(v.comp if is_complex else v.real, size))
            entry["vectors"][name.lower()] = [offset, v.length, 1 if is_complex else 0]
        return entry


def _no_programs():
    """Keep this process from starting a program. This is the second wall: safety.py keeps such lines out of the circuit."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    except (ImportError, AttributeError, OSError, ValueError):
        pass  # Windows


def quiet_crash():
    """End this process without the crash window of the system when ngspice crashes. The engine tells the user that the process stopped."""
    try:
        if os.name == "nt":
            C.windll.kernel32.SetErrorMode(3)  # SEM_FAILCRITICALERRORS and SEM_NOGPFAULTERRORBOX
            return
        libc = C.CDLL(None)
        libc.signal.argtypes, libc.signal.restype = [C.c_int, C.c_void_p], C.c_void_p
        for name in ("SIGSEGV", "SIGBUS", "SIGILL", "SIGFPE", "SIGABRT", "SIGTRAP"):
            libc.signal(int(getattr(signal, name)), C.cast(libc._exit, C.c_void_p))
        # This handler runs before the one above and has its own stack, because some crashes of ngspice use up the normal stack.
        faulthandler.enable(open(os.devnull, "w"), all_threads=False)
    except (AttributeError, OSError, RuntimeError, ValueError):
        pass


def main():
    quiet_crash()
    out = os.fdopen(os.dup(1), "w", encoding="utf-8", newline="\n")
    os.dup2(2, 1)

    def send(message):
        out.write(json.dumps(message) + "\n")
        out.flush()

    commands = queue.Queue()

    def read_stdin():
        try:
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                commands.put(line)
        finally:
            os._exit(0)

    threading.Thread(target=read_stdin, daemon=True).start()
    spice = None
    while True:
        line = commands.get()
        request = json.loads(line)
        try:
            if request["do"] == "init":
                spice = Ngspice(request["library"], request.get("codemodels"), send)
                send({"ok": True, "models": spice.models, "log": spice.log})
            elif request["do"] == "run":
                send(spice.run(request["deck"], request["commands"], request["path"]))
        except Exception as exc:
            send({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc), "log": spice.log[-60:] if spice else [], "plots": []})
    os._exit(0)


if __name__ == "__main__":
    main()
