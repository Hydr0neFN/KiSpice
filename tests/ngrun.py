"""Run one ngspice deck in its own process: libngspice keeps state and can end the process."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kispice import kicad

KICAD = kicad.find()


def copy_project(source, target):
    """Copy the folder of a project without the lock files of KiCad: a test that runs beside this one makes and deletes them."""
    return shutil.copytree(str(source), str(target), ignore=shutil.ignore_patterns("~*.lck"))
NGLIB, CMDIR = KICAD.ngspice, KICAD.codemodels


def available():
    return bool(NGLIB and CMDIR)


def installed():
    """Return KiCad with its simulator, or None when a part of it is missing."""
    return KICAD if KICAD.cli and available() else None


def run(deck, timeout=60):
    """Return (vectors, log, ok)."""
    handle, path = tempfile.mkstemp(suffix=".cir")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(deck)
        done = subprocess.run([sys.executable, str(Path(__file__).resolve()), path], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout)
    finally:
        os.remove(path)
    text = done.stdout.decode("utf-8", "replace")
    start = text.rfind("\n@@JSON ")
    if start < 0:
        return {}, text + done.stderr.decode("utf-8", "replace"), False
    data = json.loads(text[start + 8:])
    return data["vec"], data["log"], data["ok"]


def _child(path, mode, want):
    import ctypes as C

    class Cx(C.Structure):
        _fields_ = [("r", C.c_double), ("i", C.c_double)]

    class Vec(C.Structure):
        _fields_ = [("name", C.c_char_p), ("type", C.c_int), ("flags", C.c_short), ("real", C.POINTER(C.c_double)),
                    ("comp", C.POINTER(Cx)), ("length", C.c_int)]

    from kispice.ngspice.worker import quiet_crash

    quiet_crash()
    ng = C.CDLL(NGLIB)
    out = []
    state = {"exit": False}
    SC = C.CFUNCTYPE(C.c_int, C.c_char_p, C.c_int, C.c_void_p)
    CE = C.CFUNCTYPE(C.c_int, C.c_int, C.c_bool, C.c_bool, C.c_int, C.c_void_p)
    SD = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_int, C.c_int, C.c_void_p)
    SI = C.CFUNCTYPE(C.c_int, C.c_void_p, C.c_int, C.c_void_p)
    BG = C.CFUNCTYPE(C.c_int, C.c_bool, C.c_int, C.c_void_p)

    def finish(ok, vec):
        sys.stdout.write("\n@@JSON " + json.dumps({"ok": ok, "vec": vec, "log": "\n".join(out[-400:])}))
        sys.stdout.flush()
        os._exit(0)

    def pr(s, i, u):
        out.append((s or b"").decode("latin1"))
        return 0

    def ex(st, im, q, i, u):
        out.append("EXIT %d" % st)
        finish(False, {})
        return 0

    cbs = (SC(pr), SC(lambda s, i, u: 0), CE(ex), SD(lambda a, b, c, d: 0), SI(lambda a, b, c: 0), BG(lambda a, b, c: 0))
    ng.ngSpice_Init(*cbs, None)
    ng.ngGet_Vec_Info.restype = C.POINTER(Vec)
    ng.ngGet_Vec_Info.argtypes = [C.c_char_p]
    ng.ngSpice_CurPlot.restype = C.c_char_p
    ng.ngSpice_AllVecs.restype = C.POINTER(C.c_char_p)
    cmd = lambda s: ng.ngSpice_Command(s.encode())
    cmd("set ngbehavior=" + mode)
    for f in sorted(os.listdir(CMDIR)):
        if f.endswith(".cm"):
            cmd("codemodel '%s'" % os.path.join(CMDIR, f))
    del out[:]
    lines = Path(path).read_text(encoding="utf-8").split("\n")
    arr = (C.c_char_p * (len(lines) + 1))(*[l.encode("utf-8") for l in lines], None)
    if ng.ngSpice_Circ(arr):
        finish(False, {})
    cmd("run")
    plot = ng.ngSpice_CurPlot().decode()
    names, p, i = [], ng.ngSpice_AllVecs(plot.encode()), 0
    while p and p[i]:
        names.append(p[i].decode("latin1"))
        i += 1
    keep = set(w for w in want.split(",") if w)
    vec = {}
    for n in names:
        if keep and n not in keep and n not in ("time", "frequency"):
            continue
        if not keep and ("#" in n and "." in n or n.count(".") > 1):
            continue
        v = ng.ngGet_Vec_Info(n.encode("latin1"))
        if not v:
            continue
        c = v.contents
        vec[n] = [c.real[k] for k in range(c.length)] if c.real else [[c.comp[k].r, c.comp[k].i] for k in range(c.length)]
    txt = "\n".join(out)
    ok = plot != "const" and bool(vec) and not re.search(r"(?i)simulation\(s\) aborted|run simulation.*fail|singular|doAnalyses", txt)
    finish(ok, vec)


if __name__ == "__main__":
    _child(sys.argv[1], "ltpsa", "")
