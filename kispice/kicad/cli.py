"""Find KiCad and run its command line tool."""

from __future__ import annotations

import ctypes.util
import glob
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .. import safety
from . import network


class KiCadError(RuntimeError):
    """KiCad is missing or a kicad-cli command failed."""


# On Linux, kicad-cli has a lock file in the temporary folder: org.kicad.kicad/instances/kicad-cli-10.0. When it cannot read this file (a second kicad-cli
# starts at the same moment, or the file is damaged), it gives a warning and then writes none of its errors. In another temporary folder it writes them.
_BAD_LOCK = re.compile(rb"[/\\]instances[/\\]kicad-cli-")


def cache_dir() -> Path:
    """Return the cache folder of KiSpice."""
    env = os.environ.get("KISPICE_CACHE")
    if env:
        base = Path(env)
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches" / "kispice"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "kispice" / "cache"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "kispice"
    base.mkdir(parents=True, exist_ok=True)
    return base


def _version_key(path: str) -> List[int]:
    return [int(n) for n in re.findall(r"\d+", path)] or [0]


def _on_path(name: str) -> Optional[str]:
    """Return the program from PATH. On Windows, shutil.which() looks in the current folder first, and that can be a project of another person."""
    if os.name != "nt":
        return shutil.which(name)
    folders = [folder.strip('"') for folder in os.environ.get("PATH", "").split(os.pathsep)]
    files = (os.path.join(folder, name + ending) for folder in folders if os.path.isabs(folder) for ending in (".exe", ".bat", ".cmd"))
    return next((file for file in files if os.path.isfile(file)), None)


def _find_cli() -> Optional[List[str]]:
    env = os.environ.get("KISPICE_KICAD_CLI")
    if env:
        if not os.path.exists(env):
            return shlex.split(env)
        return [os.path.abspath(env) if os.path.dirname(env) else env]  # a run can have another working folder
    if sys.platform == "darwin":
        apps = glob.glob("/Applications/KiCad*/KiCad.app") + glob.glob("/Applications/KiCad.app")
        apps += glob.glob(str(Path.home() / "Applications" / "KiCad*" / "KiCad.app"))
        for app in sorted(apps, key=_version_key, reverse=True):
            cli = os.path.join(app, "Contents", "MacOS", "kicad-cli")
            if os.path.exists(cli):
                return [cli]
    if os.name == "nt":
        roots = [os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("LOCALAPPDATA", "") + r"\Programs"]
        found = [p for r in roots for p in glob.glob(os.path.join(r, "KiCad", "*", "bin", "kicad-cli.exe"))]
        if found:
            return [max(found, key=_version_key)]
    path = _on_path("kicad-cli")
    if path:
        return [path]
    flatpak = None if os.name == "nt" else shutil.which("flatpak")
    if flatpak:
        probe = subprocess.run([flatpak, "info", "org.kicad.KiCad"], capture_output=True)
        if probe.returncode == 0:
            return [flatpak, "run", "--command=kicad-cli", "org.kicad.KiCad"]
    return None


def _find_ngspice(cli: Optional[Sequence[str]]) -> Optional[str]:
    env = os.environ.get("KISPICE_NGSPICE")
    if env:
        return os.path.abspath(env) if os.path.exists(env) else env  # the worker has a folder of its own
    if cli and len(cli) == 1:
        bin_dir = Path(cli[0]).resolve().parent
        for pattern in ("../PlugIns/sim/libngspice*.dylib", "ngspice.dll", "libngspice-0.dll", "../lib/libngspice.so*"):
            found = sorted(glob.glob(str(bin_dir / pattern)))
            if found:
                return os.path.normpath(found[0])
    for folder in ("/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/usr/lib64", "/usr/lib", "/usr/local/lib", "/opt/homebrew/lib"):
        found = sorted(glob.glob(os.path.join(folder, "libngspice.so*")) + glob.glob(os.path.join(folder, "libngspice*.dylib")))
        if found:
            return found[0]
    return ctypes.util.find_library("ngspice")


def _find_codemodels(ngspice: Optional[str]) -> Optional[str]:
    env = os.environ.get("KISPICE_CODEMODELS")
    places: List[Path] = []
    if env:
        places = [Path(os.path.abspath(env))]
    elif ngspice and os.path.isabs(ngspice):
        folder = Path(ngspice).resolve().parent
        places = [folder / "ngspice", folder.parent / "lib" / "ngspice", folder.parent / "ngspice"]
    return next((str(p) for p in places if any(p.glob("*.cm"))), None)


def _child_locale(env: Dict[str, str]) -> Dict[str, str]:
    """Give KiCad a working UTF-8 locale when it needs one, without changing our own."""
    if os.name != "posix":
        return env
    locale = shutil.which("locale", path=os.defpath)
    if not locale:
        return env
    # Let locale apply LC_ALL, LC_CTYPE and LANG. Even a UTF-8 map can come with a warning about an invalid locale.
    for child in (env, dict(env, LC_ALL="C.UTF-8"), dict(env, LC_ALL="C.utf8")):
        try:
            probe = subprocess.run([locale, "charmap"], capture_output=True, env=child, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0 and not probe.stderr.strip() and probe.stdout.strip().lower() in (b"utf-8", b"utf8"):
            return child
    return env


def _run_error(args: Sequence[str], *, timeout: float = 0, exit_code: Optional[int] = None, diagnostic: str = "") -> str:
    if len(args) >= 6 and args[1] == "export" and args[-3] == "-o":
        command = "kicad-cli " + " ".join(args[:-3])
        if exit_code is None:
            return "KiCad could not export %s in %g s: %s" % (args[-1], timeout, command)
        return "KiCad could not export %s (exit %d): %s [%s]" % (args[-1], exit_code, diagnostic, command)
    command = " ".join(args[:4])
    if exit_code is None:
        return "kicad-cli did not finish in %g s: %s" % (timeout, command)
    return "kicad-cli %s failed (exit %d): %s" % (command, exit_code, diagnostic)


@dataclass
class KiCad:
    """The KiCad installation that KiSpice uses."""

    cli: List[str] = field(default_factory=list)
    version: str = ""
    ngspice: Optional[str] = None
    codemodels: Optional[str] = None

    def run(self, *args: str, timeout: float = 120.0, cache: Optional[Path] = None, cwd: Optional[Path] = None) -> None:
        """Run kicad-cli and raise KiCadError when it fails. cache is a folder that KiCad uses in place of its own cache."""
        if not self.cli:
            raise KiCadError("kicad-cli was not found. Install KiCad 9.0.1 or later from kicad.org. Is it in another folder? Then set the environment variable KISPICE_KICAD_CLI to its path.")
        env = dict(os.environ, KICAD_CACHE_HOME=str(cache)) if cache else dict(os.environ)
        env = _child_locale(env)
        done = self._start(args, timeout, env, cwd)
        if done.returncode != 0 and _BAD_LOCK.search(done.stderr):
            own = tempfile.mkdtemp(prefix="kispice-tmp-")
            try:
                done = self._start(args, timeout, dict(env, TMPDIR=own), cwd)
            finally:
                shutil.rmtree(own, ignore_errors=True)
        if done.returncode != 0:
            told = [[ln.strip() for ln in out.decode("utf-8", "replace").splitlines() if ln.strip()] for out in (done.stderr, done.stdout)]
            found = [[ln for ln in lines if "ontconfig" not in ln] for lines in told]
            lines = list(dict.fromkeys(found[0] or found[1] or told[0] + told[1]))
            if len(lines) > 6:  # the first lines tell the reason, the last ones what came of it
                lines[4:-2] = ["..."]
            raise KiCadError(_run_error(args, exit_code=done.returncode, diagnostic=" | ".join(lines)))

    def _start(self, args: Sequence[str], timeout: float, env: Dict[str, str], cwd: Optional[Path] = None) -> "subprocess.CompletedProcess[bytes]":
        try:
            return subprocess.run(self.cli + list(args), capture_output=True, timeout=timeout, env=env, cwd=str(cwd) if cwd is not None else None)
        except subprocess.TimeoutExpired as exc:
            raise KiCadError(_run_error(args, timeout=timeout)) from exc
        except OSError as exc:
            raise KiCadError("kicad-cli did not start: %s" % exc) from exc


_found: Dict[str, KiCad] = {}


def find() -> KiCad:
    """Return the KiCad installation (searched once per process)."""
    if "kicad" not in _found:
        cli = _find_cli()
        ngspice = _find_ngspice(cli)
        info = KiCad(cli or [], "", ngspice, _find_codemodels(ngspice))
        if cli:
            try:
                out = subprocess.run(cli + ["version"], capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
                match = re.search(r"\d+\.\d+\.\d+\S*", out)
                info.version = match.group() if match else ""
            except (OSError, subprocess.TimeoutExpired):
                info.cli = []
        _found["kicad"] = info
    return _found["kicad"]


def file_stat(path: Path) -> Optional[Tuple[int, int]]:
    """Return (size, mtime_ns) of a file, or None when it cannot be read."""
    try:
        safety.refuse_network(path)
        st = os.stat(str(path))
        return (st.st_size, st.st_mtime_ns)
    except (OSError, safety.Refused):
        return None


def fingerprint(files: Sequence[Path], extra: str = "", marks: Optional[Dict[Path, Optional[Tuple[int, int]]]] = None) -> str:
    """Return a hash of the paths, sizes and times of files. marks supplies stats taken before the files were read."""
    h = hashlib.sha256(extra.encode())
    for p in sorted(files, key=str):
        st = marks[p] if marks is not None and p in marks else file_stat(p)
        if st is not None:
            h.update(("%s|%d|%d;" % (p, st[0], st[1])).encode())
        else:
            h.update((str(p) + "|missing;").encode())
    return h.hexdigest()[:20]


def _take_includes(netlist: Path, folder: Path) -> None:
    """Replace each .include of a file in this folder by the text of the file."""
    inside = folder.resolve()

    def text_of(line: "re.Match[str]") -> str:
        try:
            safety.refuse_network(line.group(1))
        except safety.Refused:
            return line.group()  # schematic_models() gives the reason
        path = Path(line.group(1)).resolve()
        return path.read_text(encoding="utf-8", errors="replace").strip() if inside in path.parents and path.is_file() else line.group()

    old = netlist.read_text(encoding="utf-8", errors="replace")
    new = re.sub(r'^\.include "([^"\n]+)"[ \t]*$', text_of, old, flags=re.M)
    if new != old:
        netlist.write_text(new, encoding="utf-8")


class Exports:
    """Netlists and pictures of one schematic, made by kicad-cli and cached on disk."""

    def __init__(self, root: Path, files: Sequence[Path], kicad: Optional[KiCad] = None, marks: Optional[Dict[Path, Optional[Tuple[int, int]]]] = None, settings: str = "",
                 trees: Optional[Sequence[List[Any]]] = None):
        self.kicad = kicad or find()
        self.root = Path(root).resolve()
        self.files = list(files)
        self.trees = trees  # what is in the files, when the caller read them already
        self._tested = False
        self.prune = True
        project = hashlib.sha256(str(self.root).encode()).hexdigest()[:12]
        self.base = cache_dir() / "exports" / ("%s-%s" % (re.sub(r"\W+", "_", self.root.stem)[:40], project))
        self.dir = self.base / fingerprint(files, self.kicad.version + settings, marks)

    def _make(self, name: str, args: Sequence[str], is_dir: bool = False, own_cache: bool = False, prune: bool = True) -> Path:
        self._test_names()
        target = self.dir / name
        if target.exists():
            return target
        if prune and self.prune:
            self._drop_old()
        self.dir.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="new-", dir=str(self.dir)))
        try:
            made = work / name
            if is_dir:
                made.mkdir()
            self.kicad.run(*args, "-o", os.path.abspath(str(made)), os.path.abspath(str(self.root)), cache=Path(os.path.abspath(str(work))) if own_cache else None, cwd=self.root.parent)
            if not made.exists():
                raise KiCadError("kicad-cli wrote no %s for %s" % (name, self.root.name))
            if own_cache:
                _take_includes(made, work)
            for attempt in range(6):
                try:
                    os.rename(str(made), str(target))
                    break
                except PermissionError:
                    if target.exists():
                        break
                    if attempt == 5:
                        raise
                    time.sleep(0.1)
                except FileExistsError:
                    break
        except OSError:
            if not target.exists():
                raise
        finally:
            shutil.rmtree(str(work), ignore_errors=True)
        return target

    def _test_names(self) -> None:
        """Refuse a schematic that leads kicad-cli to another computer. Do this before each kind of export."""
        if not self._tested and safety.guarded():
            trees = self.trees if self.trees is not None else [network.read_tree(path) for path in self.files]
            network.check(self.root, trees, Path(self.kicad.cli[0]).resolve().parent if self.kicad.cli else None)
        self._tested = True

    def _drop_old(self) -> None:
        if self.base.is_dir():
            for old in self.base.iterdir():
                if old != self.dir:
                    shutil.rmtree(str(old), ignore_errors=True)

    @property
    def netlist_path(self) -> Path:
        return self.dir / "netlist.xml"

    def netlist(self, prune: bool = True) -> Path:
        """Return the XML netlist."""
        return self._make(self.netlist_path.name, ["sch", "export", "netlist", "--format", "kicadxml"], prune=prune)

    def replace_netlist(self, parse: Callable[[Path], Any]) -> Any:
        """Export a fresh XML netlist without pruning or unlinking, validate it with parse, and atomically replace netlist.xml."""
        self._test_names()
        self.prune = False
        self.dir.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix="new-", dir=str(self.dir)))
        try:
            made = work / self.netlist_path.name
            self.kicad.run("sch", "export", "netlist", "--format", "kicadxml", "-o", os.path.abspath(str(made)), os.path.abspath(str(self.root)), cwd=self.root.parent)
            if not made.exists():
                raise KiCadError("kicad-cli wrote no %s for %s" % (self.netlist_path.name, self.root.name))
            result = parse(made)
            for attempt in range(6):
                try:
                    os.replace(str(made), str(self.netlist_path))
                    break
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.1)
            return result
        finally:
            shutil.rmtree(str(work), ignore_errors=True)

    def spice(self, libraries: Sequence[Path] = ()) -> Path:
        """Return the SPICE netlist that KiCad writes for its own simulator. KiCad reads the model files of the schematic for it.

        KiCad writes the model that it makes from an IBIS file into its cache, for example to ibis/U1.cache, and all projects share this folder.
        So this export gets a cache of its own, and the netlist gets the text of these files.
        """
        return self._make("spice-%s.cir" % fingerprint(libraries), ["sch", "export", "netlist", "--format", "spice"], own_cache=True)

    def svg_dir(self) -> Path:
        """Return the folder with one SVG per sheet."""
        return self._make("svg", ["sch", "export", "svg", "--no-background-color"], is_dir=True)
