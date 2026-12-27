"""Remove KiSpice completely from this computer without touching user work unless asked.

This file uses only the Python standard library and imports nothing from kispice,
so a single copy can run alone with ``python -I remove.py ...``.
"""

from __future__ import annotations

import argparse
import csv
import html
import http.client
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, urlsplit

ID = "com.github.hydr0nefn.kispice"
CID = "com_github_hydr0nefn_kispice"
GROUPS = ("bench", "backups", "models")
CACHE_EXACT = frozenset((
    "exports",
    "runs",
    "open",
    "fits",
    "empty",
    "ltspice-index.json",
    "ltspice-index.json.part",
    "plugin.log",
    "problem.html",
    "projects.json",
))
CACHE_PREFIXES = ("ltspice-lib-", "ltspice-lib.tmp-")
TEMP_NAME = re.compile(r"^kispice-(?:rev-|remove-)?[a-z0-9_]{8}$")  # what tempfile.mkdtemp() makes of our prefixes
KICAD_PROCS = frozenset(("kicad", "pcbnew", "eeschema", "kicad.exe", "pcbnew.exe", "eeschema.exe"))
VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")
ENV_KEYS = (
    "KISPICE_CACHE",
    "KICAD_CONFIG_HOME",
    "KICAD_CACHE_HOME",
    "KICAD_DOCUMENTS_HOME",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "LOCALAPPDATA",
    "APPDATA",
    "HOME",
    "USERPROFILE",
)
NOTE_SCHEMATICS = "Values that were written into schematics and reports are never touched."
NOTE_API = "The KiCad API switch stays as it is (Preferences > Plugins)."
PCM_HINT = "Press Uninstall for KiSpice in KiCad's Plugin and Content Manager."
WAIT_LIMIT = 1800.0
IDLE_LIMIT = 600.0
DONE_LINGER = 10.0


# ---- environment & paths ---------------------------------------------------------------------------------------------------------

def _is_windows(platform: Optional[str] = None) -> bool:
    return (platform or sys.platform) in ("win32", "nt")


def _is_darwin(platform: Optional[str] = None) -> bool:
    return (platform or sys.platform) == "darwin"


def _env_get(env: Mapping[str, str], key: str, platform: Optional[str] = None) -> str:
    if key in env:
        return env[key]
    if _is_windows(platform):
        low = key.lower()
        for k, v in env.items():
            if k.lower() == low:
                return v
    return ""


def _defaults(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> Tuple[Mapping[str, str], str, Path]:
    return (os.environ if env is None else env, sys.platform if platform is None else platform, Path.home() if home is None else Path(home))


def cache_folder(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return KiSpice's cache folder C for the given environment, platform and home."""
    env, platform, home = _defaults(env, platform, home)
    override = _env_get(env, "KISPICE_CACHE", platform)
    if override:
        return Path(override)
    if _is_darwin(platform):
        return home / "Library" / "Caches" / "kispice"
    if _is_windows(platform):
        local = _env_get(env, "LOCALAPPDATA", platform)
        return Path(local or str(home)) / "kispice" / "cache"
    xdg = _env_get(env, "XDG_CACHE_HOME", platform)
    return Path(xdg or str(home / ".cache")) / "kispice"


def config_base(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the parent folder containing KiCad version config directories (V)."""
    env, platform, home = _defaults(env, platform, home)
    override = _env_get(env, "KICAD_CONFIG_HOME", platform)
    if override:
        return Path(override)
    if _is_darwin(platform):
        return home / "Library" / "Preferences" / "kicad"
    if _is_windows(platform):
        appdata = _env_get(env, "APPDATA", platform)
        return Path(appdata or str(home)) / "kicad"
    xdg = _env_get(env, "XDG_CONFIG_HOME", platform)
    return Path(xdg or str(home / ".config")) / "kicad"


def env_base(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the parent folder containing KiCad version cache directories (V) for Python environments."""
    env, platform, home = _defaults(env, platform, home)
    override = _env_get(env, "KICAD_CACHE_HOME", platform)
    if override:
        return Path(override) / "kicad"
    if _is_darwin(platform):
        return home / "Library" / "Caches" / "kicad"
    if _is_windows(platform):
        local = _env_get(env, "LOCALAPPDATA", platform)
        return Path(local or str(home)) / "KiCad"
    xdg = _env_get(env, "XDG_CACHE_HOME", platform)
    return Path(xdg or str(home / ".cache")) / "kicad"


def _documents_of_windows(home: Path) -> Path:
    """Return the folder Documents of this user. Windows can have it in another place, for example in OneDrive."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as key:
            return Path(os.path.expandvars(winreg.QueryValueEx(key, "Personal")[0]))
    except (ImportError, OSError):
        return home / "Documents"


def documents_base(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
) -> Path:
    """Return the parent folder containing KiCad version document directories (V) for 3rdparty plugins."""
    env, platform, home = _defaults(env, platform, home)
    override = _env_get(env, "KICAD_DOCUMENTS_HOME", platform)
    if override:
        return Path(override) / "kicad"
    if _is_windows(platform) and home == Path.home():
        return _documents_of_windows(home) / "KiCad"
    if _is_darwin(platform) or _is_windows(platform):
        return home / "Documents" / "KiCad"
    xdg = _env_get(env, "XDG_DATA_HOME", platform)
    return Path(xdg or str(home / ".local" / "share")) / "kicad"


def _same_path(a: str, b: str, is_win: bool) -> bool:
    na = os.path.normpath(a)
    nb = os.path.normpath(b)
    if is_win:
        na = na.replace("\\", "/").lower()
        nb = nb.replace("\\", "/").lower()
    return na == nb


def _unique_paths(paths: Iterable[Path], is_win: bool) -> List[Path]:
    out: List[Path] = []
    seen: Set[str] = set()
    for p in paths:
        key = os.path.normpath(str(p))
        if is_win:
            key = key.replace("\\", "/").lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _version_dirs(base: Path) -> List[Path]:
    """Return existing non-symlink KiCad version directories (such as 9.0, 10.0) directly under base."""
    if not base.is_dir() or os.path.islink(str(base)):
        return []
    out: List[Path] = []
    try:
        with os.scandir(str(base)) as it:
            for entry in it:
                if VERSION_RE.match(entry.name) and entry.is_dir(follow_symlinks=False):
                    out.append(Path(entry.path))
    except OSError:
        return []
    out.sort(key=lambda p: p.name)
    return out


def _default_plugin_dir() -> Optional[Path]:
    here = Path(os.path.abspath(__file__)).parent
    above = here.parent
    if above.parts[-3:] == ("3rdparty", "plugins", CID):
        return above
    return None


def _default_prefix() -> Path:
    return Path(os.path.abspath(sys.prefix))


def _plugin_bases(
    env: Mapping[str, str],
    platform: str,
    home: Path,
    plugin_dir: Optional[Path],
) -> List[Path]:
    is_win = _is_windows(platform)
    bases: List[Path] = [documents_base(env, platform, home)]
    if plugin_dir is not None:
        parts = plugin_dir.parts
        if len(parts) >= 5 and parts[-3:] == ("3rdparty", "plugins", CID):
            bases.insert(0, plugin_dir.parents[3])
    return _unique_paths(bases, is_win)


def _env_bases(
    env: Mapping[str, str],
    platform: str,
    home: Path,
    prefix: Optional[Path],
) -> List[Path]:
    is_win = _is_windows(platform)
    bases: List[Path] = [env_base(env, platform, home)]
    if prefix is not None:
        parts = prefix.parts
        if len(parts) >= 4 and parts[-2:] == ("python-environments", ID):
            bases.insert(0, prefix.parents[2])
    return _unique_paths(bases, is_win)


def is_pipx_prefix(prefix: Optional[Path] = None) -> bool:
    p = _default_prefix() if prefix is None else Path(prefix)
    return any(part.lower() == "pipx" for part in p.parts)


def is_plugin_prefix(prefix: Optional[Path] = None, plugin_dir: Optional[Path] = None) -> bool:
    p = _default_prefix() if prefix is None else Path(prefix)
    if p.parts[-2:] == ("python-environments", ID):
        return True
    pd = _default_plugin_dir() if plugin_dir is None else plugin_dir
    if pd is not None and pd.parts[-3:] == ("3rdparty", "plugins", CID):
        return True
    return False


def uninstall_command(prefix: Optional[Path] = None, plugin_dir: Optional[Path] = None) -> str:
    """Return the command that removes the program itself, or '' when installed as a KiCad plugin."""
    if is_plugin_prefix(prefix, plugin_dir):
        return ""
    if is_pipx_prefix(prefix):
        return "pipx uninstall kispice"
    return "python -m pip uninstall kispice"


# ---- safety checks & sizes -------------------------------------------------------------------------------------------------------

def _is_cache_item_name(name: str) -> bool:
    return name in CACHE_EXACT or any(name.startswith(pref) for pref in CACHE_PREFIXES)


def _is_allowed_delete(path: Path, kind: str, cache: Path, is_win: bool) -> bool:
    name = path.name
    if not name or name in (".", ".."):
        return False
    if kind == "cache_item":
        return _is_cache_item_name(name)
    if kind == "cache_dir":
        return name == cache.name
    if kind == "cache_parent":
        return is_win and name.lower() == "kispice" and cache.name.lower() == "cache"
    if kind == "temp":
        return bool(TEMP_NAME.match(name))
    if kind == "env":
        return name == ID
    if kind == "plugin":
        return name == CID
    if kind == "resources":
        return name in (CID, ID)
    if kind == "empty_parent":
        if name == "python-environments":
            return True
        if name in ("plugins", "resources") and path.parent.name == "3rdparty":
            return True
        return False
    if kind == "bench":
        return name.endswith(".kispice.json")
    if kind == "backups":
        return name == "kispice-backups"
    if kind == "models":
        return name in ("kispice-models", "kispice.kicad_sym")
    return False


def _path_size(path: Path) -> int:
    """Return total bytes of path without following symbolic links."""
    try:
        st = os.lstat(str(path))
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    stack = [str(path)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(est.st_mode) and not stat.S_ISLNK(est.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(est.st_mode):
                        total += est.st_size
        except OSError:
            continue
    return total


def _is_owned_by_me(path: Path, is_win: bool) -> bool:
    if is_win or not hasattr(os, "getuid"):
        return True
    try:
        st = os.lstat(str(path))
        return st.st_uid == os.getuid()
    except OSError:
        return False


def _path_inside(candidate: str, folder: Path, is_win: bool) -> bool:
    if not candidate:
        return False
    c_norm = os.path.normpath(candidate)
    f_norm = os.path.normpath(str(folder))
    if is_win:
        c_norm = c_norm.replace("/", "\\").rstrip("\\").lower()
        f_norm = f_norm.replace("/", "\\").rstrip("\\").lower()
        return c_norm == f_norm or c_norm.startswith(f_norm + "\\")
    c_norm = c_norm.rstrip("/") or "/"
    f_norm = f_norm.rstrip("/") or "/"
    return c_norm == f_norm or c_norm.startswith(f_norm.rstrip("/") + "/")


# ---- KiCad process & running KiSpice detection -----------------------------------------------------------------------------------

def is_kicad_running(platform: Optional[str] = None) -> bool:
    """Return True when kicad, pcbnew or eeschema is currently running."""
    plat = sys.platform if platform is None else platform
    if _is_windows(plat):
        try:
            done = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for row in csv.reader(done.stdout.splitlines()):
                if row and row[0].strip().lower() in KICAD_PROCS:
                    return True
        except (OSError, subprocess.SubprocessError):
            return False
        return False
    if _is_darwin(plat):
        try:
            done = subprocess.run(["ps", "-axo", "comm="], capture_output=True, text=True, timeout=10)
            for line in done.stdout.splitlines():
                name = line.strip().rsplit("/", 1)[-1].lower()
                if name in KICAD_PROCS:
                    return True
        except (OSError, subprocess.SubprocessError):
            return False
        return False
    # Linux / other POSIX with /proc
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                comm = Path(entry.path, "comm").read_text(encoding="utf-8", errors="replace").strip().lower()
            except OSError:
                continue
            if comm in KICAD_PROCS:
                return True
    except OSError:
        return False
    return False


def _ping_port(port: int, timeout: float = 0.5) -> bool:
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        conn.connect()
        return True
    except OSError:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def quit_running(cache: Path, wait_seconds: float = 10.0, skip_url: str = "") -> List[str]:
    """Send POST /api/quit to every server listed in C/open/*.json and wait up to wait_seconds."""
    open_dir = cache / "open"
    if not open_dir.is_dir() or os.path.islink(str(open_dir)):
        return []
    targets: List[Tuple[int, str, Path]] = []
    skip_port = None
    if skip_url:
        try:
            skip_port = urlsplit(skip_url).port
        except ValueError:
            skip_port = None
    try:
        files = list(open_dir.glob("*.json"))
    except OSError:
        return []
    for path in files:
        if os.path.islink(str(path)):
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            url = data.get("url", "")
            parsed = urlsplit(url)
            port = parsed.port
            tokens = parse_qs(parsed.query).get("token", [])
            if not port or not tokens:
                continue
            if skip_port is not None and port == skip_port:
                continue
            targets.append((port, tokens[0], path))
        except (OSError, ValueError, TypeError):
            continue
    if not targets:
        return []
    stopped: List[str] = []
    for port, token, path in targets:
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2.0)
            conn.request(
                "POST",
                "/api/quit",
                body=b"{}",
                headers={
                    "Host": "127.0.0.1:%d" % port,
                    "X-KiSpice-Token": token,
                    "Content-Type": "application/json",
                },
            )
            resp = conn.getresponse()
            resp.read()
            stopped.append("http://127.0.0.1:%d" % port)
        except (OSError, http.client.HTTPException):
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        alive = False
        for port, _, path in targets:
            if os.path.lexists(str(path)) and _ping_port(port, timeout=0.3):
                alive = True
                break
        if not alive:
            break
        time.sleep(0.15)
    return stopped


# ---- settings files of KiCad ----------------------------------------------------------------------------------------------------

def _read_raw_text(path: Path) -> str:
    with open(str(path), "r", encoding="utf-8", newline="") as inp:
        return inp.read()


def _atomic_write_text(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".kispice-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
            out.write(text)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _inspect_installed_packages(path: Path) -> Optional[Dict[str, Any]]:
    """Inspect installed_packages.json; return a change descriptor if action or warning is needed."""
    if not os.path.lexists(str(path)):
        return None
    if os.path.islink(str(path)):
        return {"path": str(path), "kind": "installed_packages", "detail": "Skip symbolic link.", "skip_reason": "symbolic link"}
    try:
        raw = _read_raw_text(path)
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        return {"path": str(path), "kind": "installed_packages", "detail": PCM_HINT, "skip_reason": "Cannot read file: %s" % exc}
    if not (isinstance(data, dict) and set(data.keys()) == {"packages"} and isinstance(data["packages"], list)):
        return {"path": str(path), "kind": "installed_packages", "detail": PCM_HINT, "skip_reason": "Unknown file shape. " + PCM_HINT}
    matched = [
        item for item in data["packages"]
        if isinstance(item, dict) and isinstance(item.get("package"), dict) and item["package"].get("identifier") == ID
    ]
    if not matched:
        return None
    return {"path": str(path), "kind": "installed_packages", "detail": "Remove %s entry." % ID, "skip_reason": ""}


def _apply_installed_packages(path: Path) -> Tuple[bool, str]:
    """Remove ID from installed_packages.json. Return (changed_or_ok, error_or_skip_reason)."""
    if os.path.islink(str(path)):
        return False, "symbolic link"
    try:
        raw = _read_raw_text(path)
        had_newline = raw.endswith("\n")
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        return False, "Cannot read file: %s. %s" % (exc, PCM_HINT)
    if not (isinstance(data, dict) and set(data.keys()) == {"packages"} and isinstance(data["packages"], list)):
        return False, "Unknown file shape. " + PCM_HINT
    kept = [
        item for item in data["packages"]
        if not (isinstance(item, dict) and isinstance(item.get("package"), dict) and item["package"].get("identifier") == ID)
    ]
    if len(kept) == len(data["packages"]):
        return True, ""
    out = json.dumps({"packages": kept}, indent=4, sort_keys=True, ensure_ascii=False)
    if had_newline:
        out += "\n"
    try:
        _atomic_write_text(path, out)
    except OSError as exc:
        return False, str(exc)
    return True, ""


def _inspect_kicad_common(path: Path, plugin_dirs: Sequence[Path], is_win: bool) -> Optional[Dict[str, Any]]:
    """Inspect kicad_common.json for system.working_dir pointing inside one of our plugin folders."""
    if not os.path.lexists(str(path)):
        return None
    if os.path.islink(str(path)):
        return None
    try:
        raw = _read_raw_text(path)
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    system = data.get("system")
    if not isinstance(system, dict):
        return None
    wd = system.get("working_dir")
    if not isinstance(wd, str) or not wd:
        return None
    if not any(_path_inside(wd, pd, is_win) for pd in plugin_dirs):
        return None
    return {"path": str(path), "kind": "kicad_common", "detail": 'Reset system.working_dir to "".', "skip_reason": ""}


def _apply_kicad_common(path: Path, plugin_dirs: Sequence[Path], is_win: bool) -> Tuple[bool, str]:
    if os.path.islink(str(path)):
        return False, "symbolic link"
    try:
        raw = _read_raw_text(path)
        data = json.loads(raw)
    except (OSError, ValueError) as exc:
        return False, str(exc)
    system = data.get("system") if isinstance(data, dict) else None
    wd = system.get("working_dir") if isinstance(system, dict) else None
    if not isinstance(wd, str) or not wd or not any(_path_inside(wd, pd, is_win) for pd in plugin_dirs):
        return True, ""
    value = "|".join(re.escape(json.dumps(wd, ensure_ascii=plain)) for plain in (False, True))
    updated, count = re.subn(r'("working_dir"\s*:\s*)(?:%s)' % value, r'\1""', raw)  # only this text: the rest of the file stays as it is
    system["working_dir"] = ""
    if count != 1 or json.loads(updated) != data:
        return False, "Cannot find system.working_dir in the text of the file."
    try:
        _atomic_write_text(path, updated)
    except OSError as exc:
        return False, str(exc)
    return True, ""


# ---- project files ---------------------------------------------------------------------------------------------------------------

def _read_projects(cache: Path, extra: Sequence[Path], is_win: bool) -> List[Path]:
    paths: List[Path] = []
    if not os.path.islink(str(cache)):
        pfile = cache / "projects.json"
        if pfile.is_file() and not os.path.islink(str(pfile)):
            try:
                loaded = json.loads(pfile.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    paths.extend(Path(x) for x in loaded if isinstance(x, str) and x)
            except (OSError, ValueError):
                pass
    paths.extend(Path(p) for p in extra)
    return _unique_paths(paths, is_win)


def _sym_lib_table_has_kispice(line: str) -> bool:
    if not re.match(r"^\s*\(\s*lib\b", line):
        return False
    if re.search(r'\(\s*uri\s+"?\$\{KIPRJMOD\}/kispice\.kicad_sym"?\s*\)', line):
        return True
    if re.search(r'\(\s*name\s+"KiSpice\d*"\s*\)', line):
        return True
    return False


def _sym_lib_table_lines(table: Path) -> List[int]:
    """Return 0-based line indices of KiSpice entries in sym-lib-table."""
    if not table.is_file() or os.path.islink(str(table)):
        return []
    try:
        text = table.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [i for i, ln in enumerate(text.splitlines()) if _sym_lib_table_has_kispice(ln)]


def _apply_sym_lib_table(table: Path) -> Tuple[bool, str]:
    if not os.path.lexists(str(table)):
        return True, ""
    if os.path.islink(str(table)):
        return False, "symbolic link"
    try:
        raw = _read_raw_text(table)
    except OSError as exc:
        return False, str(exc)
    lines = raw.splitlines(keepends=True)
    kept = [ln for ln in lines if not _sym_lib_table_has_kispice(ln)]
    if len(kept) == len(lines):
        return True, ""
    try:
        _atomic_write_text(table, "".join(kept))
    except OSError as exc:
        return False, str(exc)
    return True, ""


def _schematics_using_kispice(folder: Path) -> List[Path]:
    """Return .kicad_sch files under folder (skipping kispice-backups and kispice-models) containing KiSpice model references."""
    hits: List[Path] = []
    if not folder.is_dir() or os.path.islink(str(folder)):
        return hits
    skip_dirs = {"kispice-backups", "kispice-models"}
    stack = [folder]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(str(current)) as it:
                for entry in it:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name not in skip_dirs:
                            stack.append(Path(entry.path))
                    elif entry.name.endswith(".kicad_sch"):
                        try:
                            text = Path(entry.path).read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            continue
                        if "KiSpice:" in text or "kispice-models" in text:
                            hits.append(Path(entry.path))
        except OSError:
            continue
    hits.sort(key=lambda p: str(p))
    return hits


def _inspect_project(entry: Path, selected_groups: Set[str]) -> Optional[Dict[str, Any]]:
    if entry.suffix in (".kicad_sch", ".kicad_pro", ".kicad_pcb"):
        folder = entry.parent
        name = entry.stem
    elif entry.is_dir():
        folder = entry
        pro = sorted(entry.glob("*.kicad_pro"))
        sch = sorted(entry.glob("*.kicad_sch"))
        name = pro[0].stem if pro else sch[0].stem if sch else entry.name
    else:
        return None
    if not folder.is_dir() or os.path.islink(str(folder)):
        return None

    groups: Dict[str, Dict[str, Any]] = {}

    # bench
    bench_file = folder / (name + ".kispice.json")
    if os.path.lexists(str(bench_file)):
        groups["bench"] = {
            "paths": [str(bench_file)],
            "bytes": _path_size(bench_file),
            "refused": False,
            "reason": "",
            "selected": "bench" in selected_groups,
            "table_line": False,
        }

    # backups
    backups_dir = folder / "kispice-backups"
    if os.path.lexists(str(backups_dir)):
        groups["backups"] = {
            "paths": [str(backups_dir)],
            "bytes": _path_size(backups_dir),
            "refused": False,
            "reason": "",
            "selected": "backups" in selected_groups,
            "table_line": False,
        }

    # models
    model_paths: List[str] = []
    model_bytes = 0
    for item_name in ("kispice-models", "kispice.kicad_sym"):
        mp = folder / item_name
        if os.path.lexists(str(mp)):
            model_paths.append(str(mp))
            model_bytes += _path_size(mp)
    table = folder / "sym-lib-table"
    has_table_line = bool(_sym_lib_table_lines(table))
    if model_paths or has_table_line:
        used_by = _schematics_using_kispice(folder)
        refused = bool(used_by)
        reason = ""
        if refused:
            shown = ", ".join(p.name for p in used_by[:3])
            if len(used_by) > 3:
                shown += ", ..."
            reason = "Refused: schematic uses KiSpice models (%s)." % shown
        groups["models"] = {
            "paths": model_paths,
            "bytes": model_bytes,
            "refused": refused,
            "reason": reason,
            "selected": ("models" in selected_groups) and not refused,
            "table_line": has_table_line,
            "table_path": str(table) if has_table_line else "",
        }

    if not groups:
        return None
    return {
        "project": str(entry),
        "folder": str(folder),
        "name": name,
        "groups": groups,
    }


# ---- planning --------------------------------------------------------------------------------------------------------------------

def plan(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
    temp_dir: Optional[Path] = None,
    delete: Iterable[str] = (),
    plugin_dir: Optional[Path] = None,
    prefix: Optional[Path] = None,
    projects: Sequence[Path] = (),
    skip_temp: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return a JSON-able plan describing what will go, what will change, and what stays."""
    env, platform, home = _defaults(env, platform, home)
    is_win = _is_windows(platform)
    selected: Set[str] = set()
    for g in delete:
        if g not in GROUPS:
            raise ValueError("Unknown group: %r (expected one of %s)" % (g, ", ".join(GROUPS)))
        selected.add(g)

    pd = _default_plugin_dir() if plugin_dir is None else plugin_dir
    px = _default_prefix() if prefix is None else Path(prefix)
    cache = cache_folder(env, platform, home)
    tdir = Path(tempfile.gettempdir()) if temp_dir is None else Path(temp_dir)
    c_base = config_base(env, platform, home)
    p_bases = _plugin_bases(env, platform, home, pd)
    e_bases = _env_bases(env, platform, home, px)

    remove: List[Dict[str, Any]] = []
    change: List[Dict[str, Any]] = []
    stays: List[Dict[str, Any]] = []
    foreign: List[str] = []
    notes: List[str] = []

    def add_remove(p: Path, kind: str, group: str = "") -> None:
        item: Dict[str, Any] = {
            "path": str(p),
            "kind": kind,
            "is_link": os.path.islink(str(p)),
            "bytes": _path_size(p),
        }
        if group:
            item["group"] = group
        remove.append(item)

    # 1. Cache C
    if os.path.lexists(str(cache)):
        if os.path.islink(str(cache)):
            add_remove(cache, "cache_dir")
        elif cache.is_dir():
            has_foreign = False
            try:
                entries = sorted(os.scandir(str(cache)), key=lambda e: e.name)
            except OSError:
                entries = []
            for entry in entries:
                ep = Path(entry.path)
                if _is_cache_item_name(entry.name):
                    add_remove(ep, "cache_item")
                else:
                    has_foreign = True
                    foreign.append(str(ep))
                    stays.append({"path": str(ep), "kind": "foreign", "reason": "Not a KiSpice file."})
            if not has_foreign:
                add_remove(cache, "cache_dir")
                if is_win and cache.name.lower() == "cache" and cache.parent.name.lower() == "kispice":
                    # Check parent only holds cache
                    try:
                        siblings = [e.name for e in os.scandir(str(cache.parent))]
                    except OSError:
                        siblings = ["other"]
                    if len(siblings) == 1 and siblings[0].lower() == "cache":
                        add_remove(cache.parent, "cache_parent")

    # 2. Temporary folders kispice-* belonging to this user
    skip_norm = os.path.normpath(str(skip_temp)) if skip_temp is not None else ""
    if tdir.is_dir() and not os.path.islink(str(tdir)):
        try:
            temp_entries = sorted(os.scandir(str(tdir)), key=lambda e: e.name)
        except OSError:
            temp_entries = []
        for entry in temp_entries:
            if not TEMP_NAME.match(entry.name):
                continue
            ep = Path(entry.path)
            if skip_norm and _same_path(str(ep), skip_norm, is_win):
                continue
            if not _is_owned_by_me(ep, is_win):
                continue
            if entry.is_symlink() or entry.is_dir(follow_symlinks=False):
                add_remove(ep, "temp")

    # 3. Python environments & plugin/resources across all V
    env_dirs: List[Path] = []
    for base in e_bases:
        for vdir in _version_dirs(base):
            target = vdir / "python-environments" / ID
            if os.path.lexists(str(target)):
                env_dirs.append(target)
    env_dirs = _unique_paths(env_dirs, is_win)
    for target in env_dirs:
        add_remove(target, "env")

    plugin_dirs: List[Path] = []
    all_plugin_candidates: List[Path] = []
    resources_dirs: List[Path] = []
    for base in p_bases:
        for vdir in _version_dirs(base):
            plug = vdir / "3rdparty" / "plugins" / CID
            all_plugin_candidates.append(plug)
            if os.path.lexists(str(plug)):
                plugin_dirs.append(plug)
            for rname in (CID, ID):
                res = vdir / "3rdparty" / "resources" / rname
                if os.path.lexists(str(res)):
                    resources_dirs.append(res)
    if pd is not None and pd.parts[-3:] == ("3rdparty", "plugins", CID):
        all_plugin_candidates.append(pd)
    all_plugin_candidates = _unique_paths(all_plugin_candidates, is_win)
    plugin_dirs = _unique_paths(plugin_dirs, is_win)
    resources_dirs = _unique_paths(resources_dirs, is_win)

    for target in plugin_dirs:
        add_remove(target, "plugin")
    for target in resources_dirs:
        add_remove(target, "resources")

    # 4. Config changes across all V
    has_installed_entry = False
    for vdir in _version_dirs(c_base):
        ip = _inspect_installed_packages(vdir / "installed_packages.json")
        if ip is not None:
            change.append(ip)
            if not ip["skip_reason"]:
                has_installed_entry = True
            else:
                notes.append("%s: %s" % (ip["path"], ip["skip_reason"]))
        kc = _inspect_kicad_common(vdir / "kicad_common.json", all_plugin_candidates, is_win)
        if kc is not None:
            change.append(kc)

    # 5. Known projects and their user files
    project_items: List[Dict[str, Any]] = []
    for proj in _read_projects(cache, projects, is_win):
        info = _inspect_project(proj, selected)
        if info is None:
            continue
        project_items.append(info)
        for gname in GROUPS:
            g = info["groups"].get(gname)
            if not g:
                continue
            if g["selected"]:
                for gp in g["paths"]:
                    add_remove(Path(gp), gname, group=gname)
                if gname == "models" and g.get("table_line"):
                    change.append({
                        "path": g["table_path"],
                        "kind": "sym_lib_table",
                        "detail": "Remove the KiSpice library entry.",
                        "skip_reason": "",
                    })
            else:
                for gp in g["paths"]:
                    stays.append({
                        "path": gp,
                        "kind": gname,
                        "project": info["name"],
                        "reason": g["reason"] if g["refused"] else "Kept by default.",
                    })
                if gname == "models" and g.get("table_line"):
                    stays.append({
                        "path": g["table_path"] + " (KiSpice entry)",
                        "kind": gname,
                        "project": info["name"],
                        "reason": g["reason"] if g["refused"] else "Kept by default.",
                    })

    notes.append(NOTE_SCHEMATICS)
    notes.append(NOTE_API)

    has_plugin = bool(plugin_dirs or resources_dirs or env_dirs or has_installed_entry)
    prefix_will_go = any(_path_inside(str(px), ed, is_win) for ed in env_dirs)
    plugin_will_go = pd is not None and any(_path_inside(str(pd), pdir, is_win) for pdir in plugin_dirs)

    return {
        "remove": remove,
        "change": change,
        "stays": stays,
        "projects": project_items,
        "foreign": foreign,
        "notes": notes,
        "kicad_running": is_kicad_running(platform),
        "has_plugin": has_plugin,
        "cache": str(cache),
        "temp_dir": str(tdir),
        "env_dirs": [str(p) for p in env_dirs],
        "plugin_dirs": [str(p) for p in all_plugin_candidates],
        "prefix_will_go": prefix_will_go,
        "plugin_will_go": plugin_will_go,
        "uninstall_command": uninstall_command(px, pd),
    }


# ---- execution -------------------------------------------------------------------------------------------------------------------

def _chmod_writable(path: Path, is_dir: bool) -> None:
    try:
        mode = os.lstat(str(path)).st_mode
        if stat.S_ISLNK(mode):
            return
        extra = (stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR) if is_dir else stat.S_IWUSR
        if (mode & extra) != extra:
            os.chmod(str(path), mode | extra)
    except OSError:
        pass


def _unlink_link(path: Path, is_win: bool) -> None:
    try:
        os.unlink(str(path))
    except PermissionError:
        if is_win:
            try:
                os.rmdir(str(path))
                return
            except OSError:
                pass
        raise


def _clear_once(path: Path, is_win: bool) -> None:
    if not os.path.lexists(str(path)):
        return
    if os.path.islink(str(path)):
        _unlink_link(path, is_win)
        return
    st = os.lstat(str(path))
    if not stat.S_ISDIR(st.st_mode):
        _chmod_writable(path, False)
        os.unlink(str(path))
        return
    _chmod_writable(path, True)
    with os.scandir(str(path)) as it:
        entries = list(it)
    for entry in entries:
        ep = Path(entry.path)
        if entry.is_symlink():
            _unlink_link(ep, is_win)
        elif entry.is_dir(follow_symlinks=False):
            _clear_once(ep, is_win)
        else:
            _chmod_writable(ep, False)
            os.unlink(str(ep))
    os.rmdir(str(path))


def _delete_with_retry(path: Path, is_win: bool, retry_seconds: float = 20.0) -> Optional[str]:
    """Delete path (never following symlinks). Return None on success, else an error message."""
    if not os.path.lexists(str(path)):
        return None
    deadline = time.monotonic() + (retry_seconds if is_win else 0.0)
    while True:
        try:
            _clear_once(path, is_win)
            return None
        except OSError as exc:
            if is_win and time.monotonic() < deadline:
                time.sleep(0.25)
                continue
            return exc.strerror or str(exc)


def _try_rmdir_empty(path: Path) -> bool:
    """Remove path only if it is a real empty directory. Return True if removed."""
    if not os.path.lexists(str(path)) or os.path.islink(str(path)):
        return False
    try:
        os.rmdir(str(path))
        return True
    except OSError:
        return False


def execute(
    env: Optional[Mapping[str, str]] = None,
    platform: Optional[str] = None,
    home: Optional[Path] = None,
    temp_dir: Optional[Path] = None,
    delete: Iterable[str] = (),
    plugin_dir: Optional[Path] = None,
    prefix: Optional[Path] = None,
    projects: Sequence[Path] = (),
    skip_temp: Optional[Path] = None,
    retry_seconds: float = 20.0,
    quit_servers: bool = True,
    skip_url: str = "",
) -> Dict[str, Any]:
    """Execute the removal plan and return a summary of removed, changed, failed and staying items."""
    env, platform, home = _defaults(env, platform, home)
    is_win = _is_windows(platform)
    p = plan(
        env=env,
        platform=platform,
        home=home,
        temp_dir=temp_dir,
        delete=delete,
        plugin_dir=plugin_dir,
        prefix=prefix,
        projects=projects,
        skip_temp=skip_temp,
    )
    cache = Path(p["cache"])
    if quit_servers:
        quit_running(cache, wait_seconds=10.0, skip_url=skip_url)

    removed: List[str] = []
    failed: List[Dict[str, str]] = []
    changed: List[str] = []
    change_failed: List[Dict[str, str]] = []

    # Re-check KiCad right before config edits.
    kicad_now = p["kicad_running"]
    plugin_dirs = [Path(x) for x in p["plugin_dirs"]]

    # Track parent folders we actually emptied.
    emptied_parents: Set[Path] = set()

    # Delete leaf items first, then cache_dir, then cache_parent.
    order = {"cache_dir": 2, "cache_parent": 3}
    items = sorted(p["remove"], key=lambda it: order.get(it["kind"], 0))

    for item in items:
        target = Path(item["path"])
        kind = item["kind"]
        if not _is_allowed_delete(target, kind, cache, is_win):
            failed.append({"path": str(target), "reason": "Refused: unexpected path name."})
            continue
        if kind in ("cache_dir", "cache_parent"):
            if os.path.islink(str(target)):
                err = _delete_with_retry(target, is_win, retry_seconds)
                if err is None:
                    removed.append(str(target))
                else:
                    failed.append({"path": str(target), "reason": err})
            elif _try_rmdir_empty(target):
                removed.append(str(target))
            continue
        err = _delete_with_retry(target, is_win, retry_seconds)
        if err is None:
            removed.append(str(target))
            if kind in ("env", "plugin", "resources"):
                emptied_parents.add(target.parent)
        else:
            failed.append({"path": str(target), "reason": err})

    # Remove empty parents python-environments, 3rdparty/plugins and 3rdparty/resources when we emptied them.
    for parent in sorted(emptied_parents, key=lambda x: str(x)):
        if _is_allowed_delete(parent, "empty_parent", cache, is_win) and _try_rmdir_empty(parent):
            removed.append(str(parent))

    # Apply file edits.
    for ch in p["change"]:
        target = Path(ch["path"])
        kind = ch["kind"]
        if ch.get("skip_reason"):
            change_failed.append({"path": str(target), "reason": ch["skip_reason"]})
            continue
        if kind == "installed_packages":
            if kicad_now:
                change_failed.append({"path": str(target), "reason": "KiCad is running."})
                continue
            ok, reason = _apply_installed_packages(target)
        elif kind == "kicad_common":
            if kicad_now:
                change_failed.append({"path": str(target), "reason": "KiCad is running."})
                continue
            ok, reason = _apply_kicad_common(target, plugin_dirs, is_win)
        elif kind == "sym_lib_table":
            ok, reason = _apply_sym_lib_table(target)
        else:
            ok, reason = False, "Unknown change kind."
        if ok:
            changed.append(str(target))
        else:
            change_failed.append({"path": str(target), "reason": reason})

    return {
        "removed": removed,
        "changed": changed,
        "failed": failed,
        "change_failed": change_failed,
        "stays": p["stays"],
        "notes": p["notes"],
        "uninstall_command": p["uninstall_command"],
    }


# ---- helper launcher & detached HTTP page ----------------------------------------------------------------------------------------

def _copy_env(env: Mapping[str, str], platform: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key in ENV_KEYS:
        val = _env_get(env, key, platform)
        if val:
            out[key] = val
    return out


def _base_python() -> str:
    return getattr(sys, "_base_executable", None) or sys.executable


def _make_job(
    delete: Sequence[str],
    projects: Sequence[Path],
    token: str = "",
    ready_file: Optional[Path] = None,
    server_url: str = "",
) -> Tuple[Path, Path]:
    """Copy remove.py and write a job JSON file into a private kispice-remove-* temp folder."""
    temp_base = Path(tempfile.gettempdir())
    work = Path(tempfile.mkdtemp(prefix="kispice-remove-", dir=str(temp_base)))
    script = work / "remove.py"
    shutil.copyfile(os.path.abspath(__file__), str(script))
    pd = _default_plugin_dir()
    job = {
        "delete": list(delete),
        "token": token,
        "env": _copy_env(os.environ, sys.platform),
        "platform": sys.platform,
        "home": str(Path.home()),
        "temp_dir": str(temp_base),
        "plugin_dir": str(pd) if pd is not None else "",
        "prefix": str(_default_prefix()),
        "projects": [str(Path(p).resolve()) for p in projects],
        "server_url": server_url,
        "ready_file": str(ready_file) if ready_file is not None else "",
        "work_dir": str(work),
    }
    job_file = work / "job.json"
    job_file.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return work, job_file


def _clean_child_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in list(env.keys()):
        if key.upper() in ("PYTHONHOME", "PYTHONPATH"):
            env.pop(key, None)
    return env


def run_detached(delete: Sequence[str] = (), projects: Sequence[Path] = ()) -> Dict[str, Any]:
    """Run removal in a separate base-Python process and return its JSON result (used when running from a folder that will go)."""
    temp_base = Path(tempfile.gettempdir())
    work, job_file = _make_job(delete, projects)
    try:
        done = subprocess.run(
            [_base_python(), "-I", str(work / "remove.py"), "--run-job", str(job_file)],
            cwd=str(temp_base),
            env=_clean_child_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if done.returncode != 0 and not done.stdout.strip():
            raise RuntimeError(done.stderr.strip() or "Helper ended with code %d." % done.returncode)
        return json.loads(done.stdout)
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


def start_helper(delete: Sequence[str] = (), projects: Sequence[Path] = (), server_url: str = "") -> str:
    """Start the detached removal HTTP helper and return its URL."""
    temp_base = Path(tempfile.gettempdir())
    token = secrets.token_urlsafe(24)
    work, job_file = _make_job(delete, projects, token=token, server_url=server_url)
    ready_file = work / "ready.txt"
    job = json.loads(job_file.read_text(encoding="utf-8"))
    job["ready_file"] = str(ready_file)
    job_file.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

    apart: Dict[str, Any] = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    log_path = work / "helper.log"
    with open(str(log_path), "w", encoding="utf-8") as log_file:
        child = subprocess.Popen(
            [_base_python(), "-I", str(work / "remove.py"), "--helper", str(job_file)],
            cwd=str(temp_base),
            env=_clean_child_env(),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            **apart,
        )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if ready_file.is_file():
            url = ready_file.read_text(encoding="utf-8").strip()
            if url:
                return url
        if child.poll() is not None:
            detail = ""
            try:
                detail = log_path.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                pass
            shutil.rmtree(str(work), ignore_errors=True)
            raise RuntimeError(detail or "Removal helper ended with code %d." % child.returncode)
        time.sleep(0.05)
    shutil.rmtree(str(work), ignore_errors=True)
    raise RuntimeError("Removal helper did not start in 10 seconds.")


def _render_status_page(title: str, message: str, refresh: bool, result: Optional[Dict[str, Any]] = None) -> bytes:
    meta = '<meta http-equiv="refresh" content="1">' if refresh else ""
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        meta,
        "<title>%s</title>" % html.escape(title),
        "<style>",
        "body{font:15px/1.5 system-ui,-apple-system,sans-serif;max-width:46em;margin:3em auto;padding:0 1.2em;color:#1f2328;background:#fff}",
        "h1{font-size:1.4em;margin:0 0 .5em}h2{font-size:1.05em;margin:1.3em 0 .4em}",
        "ul{margin:.2em 0;padding-left:1.3em}code{font-family:ui-monospace,monospace;font-size:.92em;overflow-wrap:anywhere}",
        ".muted{color:#59636e}",
        "</style></head><body>",
        "<h1>%s</h1>" % html.escape(title),
        "<p>%s</p>" % html.escape(message),
    ]
    if result is not None:
        failed = list(result.get("failed") or []) + list(result.get("change_failed") or [])
        if failed:
            parts.append("<h2>Could not remove</h2><ul>")
            for item in failed:
                parts.append("<li><code>%s</code>: %s</li>" % (html.escape(str(item.get("path", ""))), html.escape(str(item.get("reason", "")))))
            parts.append("</ul>")
        stays = list(result.get("stays") or [])
        if stays:
            parts.append("<h2>What stays</h2><ul>")
            for item in stays:
                reason = str(item.get("reason", ""))
                suffix = " (%s)" % html.escape(reason) if reason else ""
                parts.append("<li><code>%s</code>%s</li>" % (html.escape(str(item.get("path", ""))), suffix))
            parts.append("</ul>")
        notes = list(result.get("notes") or [])
        if notes:
            parts.append('<div class="muted">')
            for note in notes:
                parts.append("<p>%s</p>" % html.escape(str(note)))
            parts.append("</div>")
        cmd = str(result.get("uninstall_command") or "")
        if cmd:
            parts.append("<h2>Remove the program</h2><p><code>%s</code></p>" % html.escape(cmd))
    parts.append("</body></html>")
    return "\n".join(parts).encode("utf-8")


class _HelperServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, token: str):
        super().__init__(("127.0.0.1", 0), _HelperHandler)
        self.port = self.server_address[1]
        self.token = token
        self.lock = threading.Lock()
        self.title = "Removing KiSpice"
        self.message = "Removing..."
        self.done = False
        self.result: Optional[Dict[str, Any]] = None
        self.sent_final_at: Optional[float] = None
        self.started_at = time.monotonic()

    def set_state(self, title: str, message: str, done: bool = False, result: Optional[Dict[str, Any]] = None) -> None:
        with self.lock:
            self.title = title
            self.message = message
            self.done = done
            self.result = result

    def render(self) -> bytes:
        with self.lock:
            data = _render_status_page(self.title, self.message, refresh=not self.done, result=self.result)
            if self.done and self.sent_final_at is None:
                self.sent_final_at = time.monotonic()
            return data


class _HelperHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _HelperServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        names = {"127.0.0.1:%d" % self.server.port, "localhost:%d" % self.server.port}
        if self.headers.get("Host", "") not in names:
            self._send(403, b"wrong host", "text/plain; charset=utf-8")
            return
        path = urlsplit(self.path).path
        wanted = "/%s/" % self.server.token
        if path != wanted and path != wanted.rstrip("/"):
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        self._send(200, self.server.render(), "text/html; charset=utf-8")

    def _send(self, status: int, data: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True


def _load_job_kwargs(job: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "env": job.get("env") or {},
        "platform": job.get("platform") or sys.platform,
        "home": Path(job["home"]) if job.get("home") else None,
        "temp_dir": Path(job["temp_dir"]) if job.get("temp_dir") else None,
        "delete": job.get("delete") or (),
        "plugin_dir": Path(job["plugin_dir"]) if job.get("plugin_dir") else None,
        "prefix": Path(job["prefix"]) if job.get("prefix") else None,
        "projects": [Path(p) for p in (job.get("projects") or ())],
        "skip_temp": Path(job["work_dir"]) if job.get("work_dir") else None,
    }


def _serve_helper(job_file: Path) -> int:
    job = json.loads(job_file.read_text(encoding="utf-8"))
    work_dir = Path(job["work_dir"])
    kwargs = _load_job_kwargs(job)
    token = str(job["token"])
    ready_file = Path(job["ready_file"]) if job.get("ready_file") else None

    server = _HelperServer(token)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:%d/%s/" % (server.port, token)
        if ready_file is not None:
            _atomic_write_text(ready_file, url)

        # The server that started this helper still sends its answer to the page. It ends by itself, so only wait for it.
        caller = urlsplit(str(job.get("server_url") or "")).port
        end = time.monotonic() + 10.0
        while caller and _ping_port(caller) and time.monotonic() < end:
            time.sleep(0.1)
        quit_running(cache_folder(kwargs["env"], kwargs["platform"], kwargs["home"]), wait_seconds=10.0)

        # Wait while KiCad runs: all or nothing (nothing is deleted while KiCad is open).
        wait_start = time.monotonic()
        while True:
            p = plan(**kwargs)
            if p["kicad_running"] and p["has_plugin"]:
                if time.monotonic() - wait_start >= WAIT_LIMIT:
                    server.set_state(
                        "KiSpice was not removed",
                        "KiCad stayed open for 30 minutes. Nothing was changed.",
                        done=True,
                        result={"stays": p["stays"], "notes": p["notes"], "failed": [], "change_failed": []},
                    )
                    break
                server.set_state(
                    "Close KiCad",
                    "Save your work and close KiCad. KiSpice removes itself then. Nothing is removed before.",
                    done=False,
                )
                time.sleep(0.5)
                continue
            server.set_state("Removing KiSpice", "Removing...", done=False)
            if is_kicad_running(kwargs["platform"]) and p["has_plugin"]:
                continue
            result = execute(**kwargs, quit_servers=True)
            failed = result["failed"] or result["change_failed"]
            if failed:
                server.set_state("KiSpice is not removed completely", "Some items could not go. Delete them yourself, or start KiSpice again and repeat.", done=True, result=result)
            else:
                server.set_state("KiSpice is removed.", "You can close this page.", done=True, result=result)
            break

        # End 10 s after sending the final state, or after 10 minutes without a fetch.
        done_at = time.monotonic()
        while True:
            with server.lock:
                sent = server.sent_final_at
            now = time.monotonic()
            if sent is not None and now - sent >= DONE_LINGER:
                break
            if now - done_at >= IDLE_LIMIT:
                break
            time.sleep(0.2)
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(str(work_dir), ignore_errors=True)
    return 0


# ---- text formatting & CLI entrypoint --------------------------------------------------------------------------------------------

def format_plan(p: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("Will remove:")
    if p["remove"]:
        for item in p["remove"]:
            tag = " (link)" if item.get("is_link") else ""
            lines.append("  - %s%s" % (item["path"], tag))
    else:
        lines.append("  (nothing)")
    if p["change"]:
        lines.append("Will change:")
        for ch in p["change"]:
            extra = " (%s)" % ch["skip_reason"] if ch.get("skip_reason") else " (%s)" % ch["detail"]
            lines.append("  - %s%s" % (ch["path"], extra))
    if p["stays"]:
        lines.append("Will stay:")
        for st in p["stays"]:
            reason = " (%s)" % st["reason"] if st.get("reason") else ""
            lines.append("  - %s%s" % (st["path"], reason))
    for note in p["notes"]:
        lines.append(note)
    return "\n".join(lines)


def format_result(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    if result["removed"]:
        lines.append("Removed:")
        for p in result["removed"]:
            lines.append("  - %s" % p)
    if result["changed"]:
        lines.append("Changed:")
        for p in result["changed"]:
            lines.append("  - %s" % p)
    failed = list(result["failed"]) + list(result["change_failed"])
    if failed:
        lines.append("Could not remove:")
        for item in failed:
            lines.append("  - %s: %s" % (item["path"], item["reason"]))
    if result["stays"]:
        lines.append("Stays:")
        for st in result["stays"]:
            reason = " (%s)" % st["reason"] if st.get("reason") else ""
            lines.append("  - %s%s" % (st["path"], reason))
    if not result["removed"] and not result["changed"] and not failed:
        lines.append("Nothing of KiSpice was found.")
    for note in result["notes"]:
        lines.append(note)
    cmd = result.get("uninstall_command") or ""
    if cmd:
        lines.append("To remove the program itself: %s" % cmd)
    return "\n".join(lines)


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Remove KiSpice from this computer.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--delete", action="append", choices=GROUPS, default=[])
    parser.add_argument("--helper", default="")
    parser.add_argument("--run-job", default="")
    args = parser.parse_args(argv)
    if args.helper:
        return _serve_helper(Path(args.helper))
    if args.run_job:
        job = json.loads(Path(args.run_job).read_text(encoding="utf-8"))
        result = execute(**_load_job_kwargs(job), quit_servers=True)
        sys.stdout.write(json.dumps(result, ensure_ascii=False))
        return 0 if not result["failed"] and not result["change_failed"] else 1
    p = plan(delete=args.delete)
    print(format_plan(p))
    if args.dry_run:
        return 0
    if p["kicad_running"] and p["has_plugin"]:
        print("Close KiCad first.", file=sys.stderr)
        return 2
    if not args.yes:
        if not sys.stdin.isatty():
            return 2
        answer = input("Remove KiSpice? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("Cancelled.")
            return 1
    result = execute(delete=args.delete)
    print()
    print(format_result(dict(result, notes=[])))  # the plan above has the notes already
    return 0 if not result["failed"] and not result["change_failed"] else 1


if __name__ == "__main__":
    sys.exit(_main())
