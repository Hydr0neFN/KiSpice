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
import socket
import socketserver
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
# The names that KiSpice writes in its cache folder C (database.py, session.py, server.py, kicad/cli.py, parts/, ltspice/,
# plugin/open_kispice.py). Nothing else in C is deleted.
CACHE_FORMS = {  # folder of C -> form of the entries in it
    "exports": r"\w{1,40}-[0-9a-f]{12}",
    "runs": r"session-[a-z0-9_]{8}",
    "open": r"[0-9a-f]{16}\.json",
    "fits": r"[0-9a-f]{64}\.json(\.\d+\.part)?",
    "empty": r"b[34][a-z0-9_]*check\.log|bsim4(v\d)?\.out",  # written by ngspice, which runs there
}
CACHE_FILE = re.compile(r"ltspice-index\.json(\.part)?|plugin\.log|problem\.html|projects\.json|\.kispice-[a-z0-9_]{8}")
CACHE_TREE = re.compile(r"ltspice-lib-([A-Za-z0-9._-]{1,32}-)?[0-9a-f]{12}|ltspice-lib\.tmp-[a-z0-9_]{8}")
TEMP_NAME = re.compile(r"kispice-(tmp|rev|remove)-[a-z0-9_]{8}")  # what tempfile.mkdtemp() makes of our prefixes
OLD_TEMP_NAME = re.compile(r"kispice-[a-z0-9_]{8}")  # versions up to 0.4.0 beta 2: a user can have such a folder too
OLD_TEMP_FILES = {"data.bin", "org.kicad.kicad"}  # all that these versions left in it: a result of ngspice, the lock folder of KiCad
SHEET_FILE = re.compile(r'\(property\s+"Sheet ?file"\s+"((?:\\.|[^"\\])*)"')
SEXPR = re.compile(r'\s+|"(?:\\.|[^"\\])*"|[()]|[^\s()"]+')
LINK_TAGS = (0xA000000C, 0xA0000003)  # Windows symbolic link and junction; other reparse points (OneDrive) are real files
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
NOTE_UNKNOWN = "Could not check whether KiCad runs. If it was open, press Uninstall in the Plugin and Content Manager again."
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


def _key(path: Any, is_win: bool) -> str:
    """Return the form in which two paths are compared."""
    key = os.path.normpath(str(path)).replace(os.sep, "/")
    return key.replace("\\", "/").lower() if is_win else key


def _unique_paths(paths: Iterable[Path], is_win: bool) -> List[Path]:
    out: Dict[str, Path] = {}
    for p in paths:
        out.setdefault(_key(p, is_win), p)
    return list(out.values())


def _is_link(path: Any) -> bool:
    """True for a symbolic link and for a Windows junction: what they point to is not ours."""
    try:
        st = os.lstat(str(path))
    except (OSError, ValueError):
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) in LINK_TAGS


def _listing(folder: Path) -> List["os.DirEntry[str]"]:
    try:
        with os.scandir(str(folder)) as it:
            return sorted(it, key=lambda e: e.name)
    except (OSError, ValueError):
        return []


def _some(names: Sequence[str], most: int = 20) -> str:
    return ", ".join(names[:most]) + (" and %d more" % (len(names) - most) if len(names) > most else "")


def _version_dirs(base: Path) -> List[Path]:
    """Return the KiCad version folders (9.0, 10.0) under base. These folders are KiCad's: a link to one counts."""
    found = {Path(os.path.realpath(e.path)) for e in _listing(Path(os.path.realpath(str(base)))) if VERSION_RE.match(e.name) and e.is_dir()}
    return sorted(found, key=lambda p: p.name)


def _is_plugin_path(path: Path) -> bool:
    """True for V/plugins/CID (kispice install, KiSpice-Setup.exe) and V/3rdparty/plugins/CID (Plugin and Content Manager)."""
    return path.parts[-2:] == ("plugins", CID)


def _default_plugin_dir() -> Optional[Path]:
    here = Path(os.path.abspath(__file__)).parent
    above = here.parent
    return above if _is_plugin_path(above) else None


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
        if len(parts) >= 5 and _is_plugin_path(plugin_dir):
            bases.insert(0, plugin_dir.parents[3 if parts[-3] == "3rdparty" else 2])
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


def is_uv_prefix(prefix: Optional[Path] = None) -> bool:
    p = _default_prefix() if prefix is None else Path(prefix)
    return (p / "uv-receipt.toml").is_file()


def is_plugin_prefix(prefix: Optional[Path] = None, plugin_dir: Optional[Path] = None) -> bool:
    p = _default_prefix() if prefix is None else Path(prefix)
    if p.parts[-2:] == ("python-environments", ID):
        return True
    pd = _default_plugin_dir() if plugin_dir is None else plugin_dir
    return pd is not None and _is_plugin_path(pd)


def setup_folder(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None) -> Optional[Path]:
    """Return the folder of KiSpice-Setup.exe (Windows), or None."""
    local = _env_get(os.environ if env is None else env, "LOCALAPPDATA", platform) if _is_windows(platform) else ""
    folder = Path(local) / "Programs" / "KiSpice"
    return folder if local and (folder / "Uninstall.exe").is_file() else None


def uninstall_command(prefix: Optional[Path] = None, plugin_dir: Optional[Path] = None) -> str:
    """Return the command that removes the program itself, or '' when KiCad or KiSpice-Setup.exe holds it."""
    if os.environ.get("KISPICE_SETUP") or is_plugin_prefix(prefix, plugin_dir):  # KISPICE_SETUP: installer/kispice_setup.py runs this
        return ""
    if is_pipx_prefix(prefix):
        return "pipx uninstall kispice"
    if is_uv_prefix(prefix):
        return "uv tool uninstall kispice"
    return "python -m pip uninstall kispice"


# ---- safety checks ---------------------------------------------------------------------------------------------------------------

def _is_cache_entry(path: Path) -> bool:
    """True when an entry directly in C has a name and a kind that KiSpice writes."""
    name = path.name
    if _is_link(path):  # only the link goes
        return name in CACHE_FORMS or bool(CACHE_FILE.fullmatch(name) or CACHE_TREE.fullmatch(name))
    return bool((CACHE_TREE if path.is_dir() else CACHE_FILE).fullmatch(name))


def _is_allowed_delete(path: Path, kind: str, cache: Path, is_win: bool) -> bool:
    name = path.name
    if not name or name in (".", ".."):
        return False
    if kind == "cache_item":
        if path.parent == cache:
            return _is_cache_entry(path)
        form = CACHE_FORMS.get(path.parent.name) if path.parent.parent == cache else None
        return bool(form and re.fullmatch(form, name))
    if kind == "cache_sub":
        return path.parent == cache and name in CACHE_FORMS
    if kind == "cache_dir":
        return name == cache.name
    if kind == "cache_parent":
        return is_win and name.lower() == "kispice" and cache.name.lower() == "cache"
    if kind == "temp":
        return bool(TEMP_NAME.fullmatch(name) or OLD_TEMP_NAME.fullmatch(name))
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
        if name == "plugins" and VERSION_RE.match(path.parent.name):
            return True
        return False
    if kind == "bench":
        return name.endswith(".kispice.json")
    if kind == "backups":
        return name == "kispice-backups"
    if kind == "models":
        return name in ("kispice-models", "kispice.kicad_sym")
    return False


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
    c_key = _key(os.path.realpath(candidate), is_win).rstrip("/")
    f_key = _key(os.path.realpath(str(folder)), is_win).rstrip("/")
    return c_key == f_key or c_key.startswith(f_key + "/")


# ---- KiCad process & running KiSpice detection -----------------------------------------------------------------------------------

def is_kicad_running(platform: Optional[str] = None) -> Optional[bool]:
    """True when kicad, pcbnew or eeschema runs, False when not, None when this could not be found out."""
    plat = sys.platform if platform is None else platform
    if _is_windows(plat) or _is_darwin(plat):
        # with the full path: Windows looks for a program in the current folder first, and that can be a project of another person
        system = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        command = [os.path.join(system, "tasklist.exe"), "/FO", "CSV", "/NH"] if _is_windows(plat) else ["ps", "-axo", "comm="]
        try:
            done = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0 or done.stdout is None:
            return None
        lines = done.stdout.splitlines()
        names = [row[0] for row in csv.reader(lines) if row] if _is_windows(plat) else [line.rsplit("/", 1)[-1] for line in lines]
        return any(name.strip().lower() in KICAD_PROCS for name in names)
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
        return None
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


def quit_running(cache: Path, wait_seconds: float = 10.0) -> List[str]:
    """Ask each KiSpice server of C/open to end. Return the addresses of those that did not end."""
    open_dir = cache / "open"
    if _is_link(cache) or _is_link(open_dir):
        return []
    targets: List[Tuple[int, str]] = []
    for entry in _listing(open_dir):
        if _is_link(entry.path) or not re.fullmatch(CACHE_FORMS["open"], entry.name):
            continue
        try:
            data = json.loads(Path(entry.path).read_text(encoding="utf-8"))
            parsed = urlsplit(data["url"])
            port = parsed.port
            tokens = parse_qs(parsed.query).get("token", [])
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
        if port and tokens:
            targets.append((port, tokens[0]))
    asked: List[int] = []
    for port, token in targets:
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
            if resp.status == 200:  # another answer: another program has this port now
                asked.append(port)
        except socket.timeout:
            asked.append(port)  # still there if it takes a connection after the wait
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            if conn is not None:
                conn.close()
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline and any(_ping_port(port, timeout=0.3) for port in asked):
        time.sleep(0.15)
    return ["http://127.0.0.1:%d" % port for port in asked if _ping_port(port, timeout=0.3)]


def _helper_is_alive(folder: Path) -> bool:
    """True when the removal helper that owns this folder still listens."""
    try:
        port = urlsplit((folder / "ready.txt").read_text(encoding="utf-8").strip()).port
    except (OSError, ValueError):
        return False
    return bool(port) and _ping_port(port)


# ---- settings files of KiCad ----------------------------------------------------------------------------------------------------

def _atomic_write_text(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".kispice-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape", newline="") as out:
            out.write(text)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _edit_installed_packages(raw: str) -> Optional[str]:
    data = json.loads(raw)
    if not (isinstance(data, dict) and set(data.keys()) == {"packages"} and isinstance(data["packages"], list)):
        raise ValueError("Unknown file shape.")
    kept = [
        item for item in data["packages"]
        if not (isinstance(item, dict) and isinstance(item.get("package"), dict) and item["package"].get("identifier") == ID)
    ]
    if len(kept) == len(data["packages"]):
        return None
    out = json.dumps({"packages": kept}, indent=4, sort_keys=True, ensure_ascii=False)
    return out + "\n" if raw.endswith("\n") else out


def _edit_kicad_common(raw: str, plugin_dirs: Sequence[Path], is_win: bool) -> Optional[str]:
    data = json.loads(raw)
    system = data.get("system") if isinstance(data, dict) else None
    wd = system.get("working_dir") if isinstance(system, dict) else None
    if not isinstance(wd, str) or not wd or not any(_path_inside(wd, pd, is_win) for pd in plugin_dirs):
        return None
    value = "|".join(re.escape(json.dumps(wd, ensure_ascii=plain)) for plain in (False, True))
    updated, count = re.subn(r'("working_dir"\s*:\s*)(?:%s)' % value, r'\1""', raw)  # only this text: the rest of the file stays as it is
    system["working_dir"] = ""
    if count != 1 or json.loads(updated) != data:
        raise ValueError("Cannot find system.working_dir in the text of the file.")
    return updated


def _edit_sym_lib_table(raw: str) -> Optional[str]:
    """Cut the (lib ...) entries whose uri is our library file. ValueError when the table cannot be parsed."""
    if "kispice.kicad_sym" not in raw:
        return None
    stack: List[List[Any]] = []  # [start, words, has our uri] of each open list
    cuts: List[Tuple[int, int]] = []
    pos = 1 if raw.startswith("\ufeff") else 0
    roots = 0
    for found in SEXPR.finditer(raw, pos):
        token = found.group()
        if found.start() != pos:
            break
        pos = found.end()
        if token.isspace():
            continue
        if token == "(":
            stack.append([found.start(), [], False])
        elif not stack:
            raise ValueError("The table has text outside of its brackets.")
        elif token != ")":
            stack[-1][1].append(token[1:-1] if token.startswith('"') else token)
        else:
            start, words, ours = stack.pop()
            if words == ["uri", "${KIPRJMOD}/kispice.kicad_sym"] and stack:
                stack[-1][2] = True
            elif ours and words[:1] == ["lib"] and len(stack) == 1:
                cuts.append((start, pos))
            elif not stack:
                roots += 1 if words[:1] == ["sym_lib_table"] else 2
    if stack or pos != len(raw) or roots != 1:
        raise ValueError("The brackets or quotes of the table do not match.")
    if not cuts:
        return None
    for start, end in reversed(cuts):
        first = raw.rfind("\n", 0, start) + 1
        last = raw.find("\n", end) + 1 or len(raw)
        if not raw[first:start].strip() and not raw[end:last].strip():  # alone on its lines
            start, end = first, last
        raw = raw[:start] + raw[end:]
    return raw


def _editor(kind: str, plugin_dirs: Sequence[Path], is_win: bool) -> Callable[[str], Optional[str]]:
    if kind == "kicad_common":
        return lambda raw: _edit_kicad_common(raw, plugin_dirs, is_win)
    return _edit_installed_packages if kind == "installed_packages" else _edit_sym_lib_table


def _edit_file(path: Path, edit: Callable[[str], Optional[str]], write: bool = False) -> Optional[str]:
    """Run edit on the text of path. None: nothing to do. "": done, or possible when not write. Else: why not."""
    if not os.path.lexists(str(path)):
        return None
    try:
        # surrogateescape: bytes that are not UTF-8 go back to the file as they were
        with open(str(path), "r", encoding="utf-8", errors="surrogateescape", newline="") as inp:
            text = edit(inp.read())
        if text is None:
            return None
        if _is_link(path):
            return "It is a link. KiSpice does not change the file behind it."
        text.encode("utf-8", "surrogateescape")
        if write:
            _atomic_write_text(path, text)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError) as exc:
        return "KiSpice cannot change this file: %s" % exc
    return ""


# ---- project files ---------------------------------------------------------------------------------------------------------------

def _read_projects(cache: Path, extra: Sequence[Path], is_win: bool) -> List[Path]:
    paths: List[Path] = []
    pfile = cache / "projects.json"
    if not _is_link(cache) and pfile.is_file() and not _is_link(pfile):
        try:
            loaded = json.loads(pfile.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                paths.extend(Path(x) for x in loaded if isinstance(x, str) and x)
        except (OSError, ValueError, RecursionError):
            pass
    paths.extend(Path(p) for p in extra)
    return _unique_paths(paths, is_win)


def _why_models_stay(folder: Path) -> str:
    """Return why the model files of this project must stay, or ''. Looks at each sheet, also outside the folder."""
    todo: List[Path] = []
    stack = [folder]
    while stack:
        for entry in _listing(stack.pop()):
            if entry.name.endswith(".kicad_sch"):
                todo.append(Path(entry.path))
            elif entry.name not in ("kispice-backups", "kispice-models") and entry.is_dir(follow_symlinks=False) and not _is_link(entry.path):
                stack.append(Path(entry.path))
    users: List[str] = []
    unread: List[str] = []
    seen: Set[str] = set()
    while todo:
        sheet = todo.pop()
        try:
            key = os.path.normcase(os.path.realpath(str(sheet)))
            if key in seen:  # one time for each sheet: a cycle ends
                continue
            seen.add(key)
            if _is_link(sheet):
                raise OSError("a link")
            text = sheet.read_text(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            unread.append(sheet.name)
            continue
        if "KiSpice:" in text or "kispice-models" in text:
            users.append(sheet.name)
        for value in SHEET_FILE.findall(text):
            ref = re.sub(r"\\(.)", r"\1", value)
            if ref.replace("\\", "/").startswith("//"):  # do not open a network address that a file names
                unread.append(ref)
            else:
                todo.append(sheet.parent / os.path.expandvars(ref.replace("${KIPRJMOD}", str(folder)).replace("\\", "/")))
    if users:
        return "Refused: schematic uses KiSpice models (%s)." % _some(sorted(users), 3)
    if unread:
        return "Refused: KiSpice cannot read a sheet (%s)." % _some(sorted(unread), 3)
    return ""


def _inspect_project(entry: Path, folder: Path, selected_groups: Set[str]) -> Optional[Dict[str, Any]]:
    if folder != entry:
        name = entry.stem
    else:
        known = sorted(p for p in folder.glob("*.kicad_pro") if not p.name.startswith("._")) or sorted(
            p for p in folder.glob("*.kicad_sch") if not p.name.startswith("._")
        )
        name = known[0].stem if known else folder.name
    table = folder / "sym-lib-table"
    table_why = _edit_file(table, _edit_sym_lib_table)
    groups: Dict[str, Dict[str, Any]] = {}
    for group, files in zip(GROUPS, ((name + ".kispice.json",), ("kispice-backups",), ("kispice-models", "kispice.kicad_sym"))):
        paths = [str(folder / f) for f in files if os.path.lexists(str(folder / f))]
        in_table = group == "models" and table_why is not None
        if not paths and not in_table:
            continue
        reason = _why_models_stay(folder) if group == "models" else ""
        groups[group] = {
            "paths": paths,
            "refused": bool(reason),
            "reason": reason,
            "selected": group in selected_groups and not reason,
            "table_line": in_table,
            "table_path": str(table) if in_table else "",
            "table_why": table_why or "",
        }
    if not groups:
        return None
    return {"project": str(entry), "folder": str(folder), "name": name, "groups": groups}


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
    notes: List[str] = []

    def add_remove(p: Path, kind: str, group: str = "") -> None:
        item: Dict[str, Any] = {"path": str(p), "kind": kind, "is_link": _is_link(p)}
        if group:
            item["group"] = group
        remove.append(item)

    def not_ours(p: str) -> None:
        stays.append({"path": p, "kind": "foreign", "reason": "Not a KiSpice file."})

    # 1. Cache C: only what KiSpice writes there
    if _is_link(cache):
        add_remove(cache, "cache_dir")
    elif cache.is_dir():
        all_ours = True
        for entry in _listing(cache):
            ep = Path(entry.path)
            if entry.name in CACHE_FORMS and not _is_link(ep) and ep.is_dir():
                sub_ours = True
                for item in _listing(ep):
                    if re.fullmatch(CACHE_FORMS[entry.name], item.name):
                        add_remove(Path(item.path), "cache_item")
                    else:
                        sub_ours = all_ours = False
                        not_ours(item.path)
                if sub_ours:
                    add_remove(ep, "cache_sub")
            elif _is_cache_entry(ep):
                add_remove(ep, "cache_item")
            else:
                all_ours = False
                not_ours(entry.path)
        if all_ours:
            add_remove(cache, "cache_dir")
            if is_win and cache.name.lower() == "cache" and cache.parent.name.lower() == "kispice":
                if [e.name.lower() for e in _listing(cache.parent)] == ["cache"]:
                    add_remove(cache.parent, "cache_parent")

    # 2. Temporary folders of KiSpice that belong to this user
    for entry in _listing(tdir):
        ep = Path(entry.path)
        old = OLD_TEMP_NAME.fullmatch(entry.name)
        if not (old or TEMP_NAME.fullmatch(entry.name)) or not _is_owned_by_me(ep, is_win):
            continue
        if not (entry.is_dir(follow_symlinks=False) or _is_link(ep)):
            continue
        if old and (_is_link(ep) or not {e.name for e in _listing(ep)} <= OLD_TEMP_FILES):
            stays.append({"path": str(ep), "kind": "temp", "reason": "Not sure that KiSpice made this folder."})
        elif not (entry.name.startswith("kispice-remove-") and _helper_is_alive(ep)):  # a live helper removes its own folder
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
            for plug in (vdir / "3rdparty" / "plugins" / CID, vdir / "plugins" / CID):
                all_plugin_candidates.append(plug)
                if os.path.lexists(str(plug)):
                    plugin_dirs.append(plug)
            for rname in (CID, ID):
                res = vdir / "3rdparty" / "resources" / rname
                if os.path.lexists(str(res)):
                    resources_dirs.append(res)
    if pd is not None and _is_plugin_path(pd):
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
        for kind, detail in (("installed_packages", "Remove %s entry." % ID), ("kicad_common", 'Reset system.working_dir to "".')):
            path = vdir / (kind + ".json")
            why = _edit_file(path, _editor(kind, all_plugin_candidates, is_win))
            if why is None:
                continue
            if kind == "installed_packages" and why:
                why += " " + PCM_HINT
                notes.append("%s: %s" % (path, why))
            elif kind == "installed_packages":
                has_installed_entry = True
            change.append({"path": str(path), "kind": kind, "detail": detail, "skip_reason": why})

    # 5. Known projects and their user files
    project_items: List[Dict[str, Any]] = []
    for proj in _read_projects(cache, projects, is_win):
        folder = proj.parent if proj.suffix in (".kicad_sch", ".kicad_pro", ".kicad_pcb") else proj
        if _is_link(folder) or not folder.is_dir():
            stays.append({"path": str(proj), "kind": "project", "reason": "Not looked at: the folder is not there, or it is a link."})
            continue
        info = _inspect_project(proj, folder, selected)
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
                if g["table_line"]:
                    change.append({"path": g["table_path"], "kind": "sym_lib_table", "detail": "Remove the KiSpice library entry.", "skip_reason": g["table_why"]})
            else:
                for gp in g["paths"] + ([g["table_path"] + " (KiSpice entry)"] if g["table_line"] else []):
                    stays.append({"path": gp, "kind": gname, "project": info["name"], "reason": g["reason"] if g["refused"] else "Kept by default."})

    notes.append(NOTE_SCHEMATICS)
    notes.append(NOTE_API)

    has_plugin = bool(plugin_dirs or resources_dirs or env_dirs or has_installed_entry)
    prefix_will_go = any(_path_inside(str(px), ed, is_win) for ed in env_dirs)
    plugin_will_go = pd is not None and any(_path_inside(str(pd), pdir, is_win) for pdir in plugin_dirs)

    return {
        "remove": remove,
        "goes": _short(remove),
        "change": change,
        "stays": stays,
        "projects": project_items,
        "notes": notes,
        "kicad_running": is_kicad_running(platform),
        "has_plugin": has_plugin,
        "cache": str(cache),
        "plugin_dirs": [str(p) for p in all_plugin_candidates],
        "prefix_will_go": prefix_will_go,
        "plugin_will_go": plugin_will_go,
        "uninstall_command": uninstall_command(px, pd),
    }


# ---- execution -------------------------------------------------------------------------------------------------------------------

def _chmod_writable(path: Path, is_dir: bool) -> None:
    if not is_dir and os.name != "nt":  # POSIX needs only a writable folder; a hard link would get the new mode too
        return
    try:
        mode = os.lstat(str(path)).st_mode
        extra = (stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR) if is_dir else stat.S_IWUSR
        if (mode & extra) != extra:
            os.chmod(str(path), mode | extra)
    except OSError:
        pass


def _unlink_link(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        if os.name != "nt":
            raise
        os.rmdir(str(path))  # a junction, or a link to a folder


def _clear_once(path: Path, errors: List[Tuple[str, str]]) -> None:
    """Delete path and all below it, never through a link. Note each failure and go on with the rest."""
    try:
        if _is_link(path):
            _unlink_link(path)
        elif stat.S_ISDIR(os.lstat(str(path)).st_mode):
            _chmod_writable(path, True)
            before = len(errors)
            with os.scandir(str(path)) as it:
                entries = [Path(e.path) for e in it]
            for entry in entries:
                _clear_once(entry, errors)
            if len(errors) == before:
                os.rmdir(str(path))
        else:
            _chmod_writable(path, False)
            os.unlink(str(path))
    except FileNotFoundError:
        pass
    except OSError as exc:
        errors.append((str(path), exc.strerror or str(exc)))


def _delete_with_retry(path: Path, deadline: float) -> List[Tuple[str, str]]:
    """Delete path; try again until deadline. Return (path, reason) for what stays."""
    while True:
        errors: List[Tuple[str, str]] = []
        _clear_once(path, errors)
        if not errors or time.monotonic() >= deadline:
            return errors
        time.sleep(0.25)


def _try_rmdir_empty(path: Path) -> bool:
    """Remove path only if it is a real empty directory. Return True if removed."""
    if not os.path.lexists(str(path)) or _is_link(path):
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
    retry_seconds: float = 20.0,
    quit_servers: bool = True,
) -> Dict[str, Any]:
    """Execute the removal plan and return a summary of removed, changed, failed and staying items."""
    env, platform, home = _defaults(env, platform, home)
    is_win = _is_windows(platform)
    p = plan(env=env, platform=platform, home=home, temp_dir=temp_dir, delete=delete, plugin_dir=plugin_dir, prefix=prefix, projects=projects)
    cache = Path(p["cache"])
    alive = quit_running(cache) if quit_servers else []

    removed: List[str] = []
    failed: List[Dict[str, str]] = []
    changed: List[str] = []
    change_failed: List[Dict[str, str]] = []
    result: Dict[str, Any] = {
        "removed": removed,
        "changed": changed,
        "failed": failed,
        "change_failed": change_failed,
        "stays": list(p["stays"]),
        "notes": list(p["notes"]),
        "uninstall_command": p["uninstall_command"],
    }
    # Look again right before the first deletion: all or nothing.
    running = is_kicad_running(platform) if p["has_plugin"] else False
    if running:
        return dict(result, refused="Close KiCad first.")
    if running is None:
        result["notes"].append(NOTE_UNKNOWN)
    failed.extend({"path": url, "reason": "This KiSpice did not stop. Close it yourself."} for url in alive)

    # Track parent folders we actually emptied.
    emptied_parents: Set[Path] = set()

    # Delete leaf items first, then the folders of C that must be empty, then C and its parent.
    order = {"cache_sub": 1, "cache_dir": 2, "cache_parent": 3}
    deadline = time.monotonic() + (retry_seconds if is_win else 0.0)
    for item in sorted(p["remove"], key=lambda it: order.get(it["kind"], 0)):
        target = Path(item["path"])
        kind = item["kind"]
        if not os.path.lexists(str(target)):
            continue
        if not _is_allowed_delete(target, kind, cache, is_win):
            failed.append({"path": str(target), "reason": "Refused: unexpected path name."})
            continue
        if kind in order and not _is_link(target):
            if _try_rmdir_empty(target):
                removed.append(str(target))
            continue
        errors = _delete_with_retry(target, deadline)
        if not errors:
            removed.append(str(target))
            if kind in ("env", "plugin", "resources"):
                emptied_parents.add(target.parent)
        failed.extend({"path": path, "reason": why} for path, why in errors[:20])
        if len(errors) > 20:
            failed.append({"path": str(target), "reason": "and %d more" % (len(errors) - 20)})

    # Remove empty parents python-environments, 3rdparty/plugins and 3rdparty/resources when we emptied them.
    for parent in sorted(emptied_parents, key=lambda x: str(x)):
        if _is_allowed_delete(parent, "empty_parent", cache, is_win) and _try_rmdir_empty(parent):
            removed.append(str(parent))

    # Apply file edits.
    plugin_dirs = [Path(x) for x in p["plugin_dirs"]]
    for ch in p["change"]:
        why = ch["skip_reason"] or _edit_file(Path(ch["path"]), _editor(ch["kind"], plugin_dirs, is_win), write=True)
        if why:
            change_failed.append({"path": ch["path"], "reason": why})
        elif why is not None:
            changed.append(ch["path"])

    # Windows lists KiSpice in Settings > Apps: this entry goes too. Uninstall.exe itself runs this code with KISPICE_SETUP.
    folder = None if os.environ.get("KISPICE_SETUP") else setup_folder(env, platform)
    if folder is not None and os.name == "nt" and not failed and not change_failed:
        try:
            subprocess.Popen([str(folder / "Uninstall.exe"), "/S"], cwd=str(Path(os.environ.get("SystemRoot", r"C:\Windows"))), close_fds=True)
            removed.append(str(folder))
        except OSError as exc:
            failed.append({"path": str(folder), "reason": str(exc)})

    left = [] if _is_link(cache) else [e.name for e in _listing(cache)]
    if left:
        result["stays"].append({"path": str(cache), "kind": "cache_dir", "reason": "Not empty: %s" % _some(left)})
    return result


# ---- helper launcher & detached HTTP page ----------------------------------------------------------------------------------------

def _copy_env(env: Mapping[str, str], platform: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key in ENV_KEYS:
        val = _env_get(env, key, platform)
        if val:
            out[key] = os.path.abspath(val)  # the helper runs in another folder
    return out


def _base_python() -> str:
    return getattr(sys, "_base_executable", None) or sys.executable


def _make_job(delete: Sequence[str], projects: Sequence[Path], token: str, server_url: str) -> Path:
    """Copy remove.py and write job.json into a private kispice-remove-* temp folder. Return the folder."""
    temp_base = Path(tempfile.gettempdir())
    work = Path(tempfile.mkdtemp(prefix="kispice-remove-", dir=str(temp_base)))
    shutil.copyfile(os.path.abspath(__file__), str(work / "remove.py"))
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
    }
    (work / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return work


def _clean_child_env() -> Dict[str, str]:
    env = dict(os.environ)
    for key in list(env.keys()):
        if key.upper() in ("PYTHONHOME", "PYTHONPATH"):
            env.pop(key, None)
    return env


def start_helper(delete: Sequence[str] = (), projects: Sequence[Path] = (), server_url: str = "") -> str:
    """Start the detached removal HTTP helper and return its URL."""
    work = _make_job(delete, projects, secrets.token_urlsafe(24), server_url)
    ready_file = work / "ready.txt"

    apart: Dict[str, Any] = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    log_path = work / "helper.log"
    with open(str(log_path), "w", encoding="utf-8") as log_file:
        child = subprocess.Popen(
            [_base_python(), "-I", str(work / "remove.py"), "--helper", str(work / "job.json")],
            cwd=str(work.parent),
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
    child.kill()  # a slow helper must not delete later, after the user read that it did not start
    child.wait()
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
    return "\n".join(parts).encode("utf-8", "replace")


class LocalServer(ThreadingHTTPServer):
    """A server on 127.0.0.1. HTTPServer asks the name service for the name of this address: 35 s on some Macs."""

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class _HelperServer(LocalServer):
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
    }


def _remove_for_page(server: _HelperServer, job: Dict[str, Any]) -> None:
    kwargs = _load_job_kwargs(job)
    # The server that started this helper still sends its answer to the page. It ends by itself, so only wait for it.
    caller = urlsplit(str(job.get("server_url") or "")).port
    end = time.monotonic() + 10.0
    while caller and _ping_port(caller) and time.monotonic() < end:
        time.sleep(0.1)
    quit_running(cache_folder(kwargs["env"], kwargs["platform"], kwargs["home"]))

    # Wait while KiCad runs: all or nothing (nothing is deleted while KiCad is open).
    wait_start = time.monotonic()
    while True:
        p = plan(**kwargs)
        if not (p["kicad_running"] and p["has_plugin"]):
            server.set_state("Removing KiSpice", "Removing...", done=False)
            result = execute(**kwargs)
            if "refused" not in result:
                break
        if time.monotonic() - wait_start >= WAIT_LIMIT:
            server.set_state(
                "KiSpice was not removed",
                "KiCad stayed open for 30 minutes. Nothing was changed.",
                done=True,
                result={"stays": p["stays"], "notes": p["notes"]},
            )
            return
        server.set_state("Close KiCad", "Save your work and close KiCad. KiSpice removes itself then. Nothing is removed before.", done=False)
        time.sleep(0.5)
    if result["failed"] or result["change_failed"]:
        server.set_state("KiSpice is not removed completely", "Some items could not go. Delete them yourself, or start KiSpice again and repeat.", done=True, result=result)
    else:
        server.set_state("KiSpice is removed.", "You can close this page.", done=True, result=result)


def _serve_helper(job_file: Path) -> None:
    job = json.loads(job_file.read_text(encoding="utf-8"))
    server = _HelperServer(str(job["token"]))
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    try:
        _atomic_write_text(job_file.parent / "ready.txt", "http://127.0.0.1:%d/%s/" % (server.port, server.token))
        try:
            _remove_for_page(server, job)
        except Exception as exc:  # the page must say that the removal stopped; a dead page says nothing
            server.set_state("KiSpice is not removed completely", "The removal stopped: %s: %s" % (type(exc).__name__, exc), done=True)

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


# ---- text formatting & CLI entrypoint --------------------------------------------------------------------------------------------

def _short(items: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """The list that a person reads: a folder without the KiSpice files in it, and one line for many temporary folders. The files of a project keep their lines."""
    folders = {item["path"] for item in items if not item["is_link"]}
    temp = [item for item in items if item["kind"] == "temp"]
    many = len(temp) > 3
    out: List[Dict[str, str]] = []
    for item in items:
        if many and any(item is other for other in temp[1:]):
            continue
        if not item.get("group") and any(str(parent) in folders for parent in Path(item["path"]).parents):
            continue
        notes = ["symbolic link"] if item["is_link"] else []
        if many and item is temp[0]:
            notes.append("and %d other temporary folders of KiSpice beside it" % (len(temp) - 1))
        out.append({"path": item["path"], "note": ", ".join(notes)})
    return out


def format_plan(p: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("Will remove:")
    if p["goes"]:
        for item in p["goes"]:
            lines.append("  - %s%s" % (item["path"], " (%s)" % item["note"] if item["note"] else ""))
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
    args = parser.parse_args(argv)
    if args.helper:
        job_file = Path(args.helper)
        _serve_helper(job_file)
        null = os.open(os.devnull, os.O_WRONLY)  # helper.log is our stdout: Windows cannot delete an open file
        os.dup2(null, 1)
        os.dup2(null, 2)
        if TEMP_NAME.fullmatch(job_file.parent.name):
            _delete_with_retry(job_file.parent, time.monotonic() + 5.0)
        return 0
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
    if "refused" in result:
        print(result["refused"], file=sys.stderr)
        return 2
    print()
    print(format_result(dict(result, notes=[n for n in result["notes"] if n not in p["notes"]])))  # the plan above has the other notes
    return 0 if not result["failed"] and not result["change_failed"] else 1


if __name__ == "__main__":
    sys.exit(_main())
