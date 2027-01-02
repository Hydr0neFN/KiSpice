"""Put the button of KiSpice in KiCad without the windows of KiCad: the work behind "kispice install" and KiSpice-Setup.exe.

KiCad reads a plugin from DOCUMENTS/<version>/plugins/<folder>. KiSpice uses its own folder there, so the list of the Plugin and Content Manager and the
plugins of other people stay as they are. A KiSpice from the Plugin and Content Manager goes, because KiCad must not find two plugins with one identifier.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import __version__, remove

NEEDED = ("plugin.json", "open_kispice.py", "requirements.txt", "kispice/__init__.py", "kispice/__main__.py")
OLDEST = (9, 0)
NEWER, KICAD_OPEN, NO_KICAD, FAILED = 3, 4, 5, 2  # exit codes, also for KiSpice-Setup.exe
ZIP = "https://github.com/Hydr0neFN/KiSpice/releases/download/v%s/KiSpice-kicad.zip" % __version__


def _numbers(version: str) -> Tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def _is_ours(folder: Path) -> bool:
    """True when KiSpice made this folder, also when a part of it is missing."""
    try:
        return json.loads((folder / "plugin.json").read_text(encoding="utf-8")).get("identifier") == remove.ID
    except (OSError, ValueError, AttributeError):
        return (folder / "open_kispice.py").is_file() or (folder / "kispice").is_dir() or not remove._listing(folder)


def version_in(folder: Path) -> str:
    try:
        found = re.search(r'__version__ = "([^"]+)"', (folder / "kispice" / "__init__.py").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return found.group(1) if found else ""


def works(folder: Path) -> bool:
    """True when all files are there and the program starts."""
    if not all((folder / name).is_file() for name in NEEDED):
        return False
    code = "import sys; sys.dont_write_bytecode = True; sys.path.insert(0, sys.argv.pop(1)); from kispice.__main__ import main; main(['--version'])"
    try:
        done = subprocess.run([sys.executable, "-c", code, str(folder)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=60, creationflags=0x08000000 if os.name == "nt" else 0)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _kicad_version() -> str:
    from .kicad import cli

    path = re.search(r"KiCad[\\/](\d+\.\d+)[\\/]bin[\\/]", " ".join(cli._find_cli() or []), re.I)  # Windows. To start kicad-cli can write the settings of KiCad again
    return path.group(1) if path else cli.find().version


def targets(env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None, home: Optional[Path] = None,
            kicad_version: Callable[[], str] = _kicad_version) -> List[Dict[str, Any]]:
    """Return one row for each KiCad version of this user: its folders, and the KiSpice that is in them."""
    env, platform, home = remove._defaults(env, platform, home)
    config = remove.config_base(env, platform, home)
    names = {p.name for p in remove._version_dirs(config)}
    now = _numbers(kicad_version() or "")
    if now:
        names.add("%d.%d" % now[:2])
    rows = []
    for name in sorted((n for n in names if _numbers(n) >= OLDEST), key=_numbers):
        base = remove.documents_base(env, platform, home) / name
        row = {"kicad": name, "folder": base / "plugins" / remove.CID, "pcm": base / "3rdparty" / "plugins" / remove.CID,
               "resources": [base / "3rdparty" / "resources" / n for n in (remove.CID, remove.ID)],
               "packages": config / name / "installed_packages.json", "common": config / name / "kicad_common.json"}
        row["installed"] = [{"path": p, "version": version_in(p)} for p in (row["folder"], row["pcm"]) if p.is_dir()]
        rows.append(row)
    return rows


def _edit_api(raw: str) -> Optional[str]:
    """Switch on the KiCad API. Only this text changes: the rest of the file stays as it is."""
    data = json.loads(raw)
    api = data.setdefault("api", {})
    if api.get("enable_server") is True:
        return None
    for pattern, new in ((r'("enable_server"\s*:\s*)false', r"\g<1>true"), (r'("api"\s*:\s*\{)(?=\s*\})', r'\g<1>"enable_server": true'),
                         (r'("api"\s*:\s*\{)', r'\g<1>"enable_server": true,'), (r"\A(\ufeff?\s*\{)(?=\s*\})", r'\g<1>"api": {"enable_server": true}'),
                         (r"\A(\ufeff?\s*\{)", r'\g<1>\n  "api": {"enable_server": true},')):
        text, count = re.subn(pattern, new, raw)
        try:
            same = count == 1 and json.loads(text) == dict(data, api=dict(api, enable_server=True))
        except ValueError:
            same = False
        if same:
            return text
    raise ValueError("Cannot find the switch of the KiCad API in the text of the file.")


def _own_source() -> Optional[Path]:
    here = Path(os.path.abspath(__file__)).parent.parent
    return here if all((here / name).is_file() for name in NEEDED) else None


def _unpack(data: bytes, folder: Path) -> Path:
    """Unpack the plugin of KiSpice-kicad.zip."""
    with zipfile.ZipFile(io.BytesIO(data)) as inp:
        for name in inp.namelist():
            parts = name.split("/")
            if parts[0] != "plugins" or name.endswith("/"):
                continue
            if ".." in parts or "\\" in name or ":" in name:
                raise ValueError("The package has a wrong file name: %s" % name)
            target = folder.joinpath(*parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(inp.read(name))
    if not all((folder / name).is_file() for name in NEEDED):
        raise ValueError("The package is not complete.")
    return folder


def source(package: Optional[Path], folder: Path) -> Path:
    """Return a folder with the files of the plugin: the package, this program itself, or the release of this version."""
    if package:
        return package if package.is_dir() else _unpack(package.read_bytes(), folder)
    own = _own_source()
    if own:
        return own
    with urllib.request.urlopen(ZIP, timeout=60) as answer:
        return _unpack(answer.read(), folder)


def _move(old: Path, new: Path, wait: float = 10.0) -> None:
    """Rename a folder. Windows refuses it for a moment while a program that just ended, or a virus scanner, holds it."""
    end = time.monotonic() + (wait if os.name == "nt" else 0.0)
    while True:
        try:
            return os.rename(str(old), str(new))
        except OSError:
            if time.monotonic() > end:
                raise
            time.sleep(0.3)


def _swap(source_dir: Path, target: Path) -> None:
    """Put a copy of source_dir at target. When something fails, the old folder is there again."""
    new, old = target.with_name(target.name + ".new"), target.with_name(target.name + ".old")
    for left in (new, old):
        if os.path.lexists(str(left)):
            shutil.rmtree(str(left))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(str(source_dir), str(new), ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        if target.is_dir():
            _move(target, old)
        try:
            _move(new, target)
        except OSError:
            if old.is_dir():
                _move(old, target)
            raise
    finally:
        shutil.rmtree(str(new), ignore_errors=True)
        if target.is_dir():
            shutil.rmtree(str(old), ignore_errors=True)


def _clear_old(env: Mapping[str, str], platform: str, home: Path, temp_dir: Optional[Path]) -> int:
    """Delete what an older version left: its cache, and temporary folders that nobody used for a day. Returns how many things went.

    KiSpice makes the cache again when it needs it. The list of the projects stays, because "Remove KiSpice" uses it.
    """
    p = remove.plan(env=env, platform=platform, home=home, temp_dir=temp_dir)
    cache, count = Path(p["cache"]), 0
    for item in p["remove"]:
        path = Path(item["path"])
        if item["kind"] not in ("cache_item", "temp") or path.name == "projects.json":
            continue
        try:
            fresh = item["kind"] == "temp" and time.time() - os.lstat(str(path)).st_mtime < 86400
        except OSError:
            continue
        if not fresh and remove._is_allowed_delete(path, item["kind"], cache, remove._is_windows(platform)):
            count += not remove._delete_with_retry(path, 0.0)
    return count


def _say(version: str, good: bool) -> str:
    if not version:
        return "repaired"
    if _numbers(version) == _numbers(__version__):
        return "installed again" if good else "repaired"
    return "updated from %s" % version if _numbers(version) < _numbers(__version__) else "replaced the newer %s" % version


def install(source_dir: Path, force: bool = False, env: Optional[Mapping[str, str]] = None, platform: Optional[str] = None, home: Optional[Path] = None,
            kicad_version: Callable[[], str] = _kicad_version, running: Callable[[Optional[str]], Optional[bool]] = remove.is_kicad_running,
            temp_dir: Optional[Path] = None) -> Tuple[int, List[str]]:
    """Install, update or repair the button for each KiCad version. Returns the exit code and the lines to show."""
    rows = targets(env, platform, home, kicad_version)
    if not rows:
        return NO_KICAD, ["KiCad 9.0.1 or later was not found. Install KiCad from https://www.kicad.org/download/ and start it once. Then do this step again."]
    newer = sorted({i["version"] for r in rows for i in r["installed"] if i["version"] and _numbers(i["version"]) > _numbers(__version__)}, key=_numbers)
    if newer and not force:
        return NEWER, ["KiSpice %s is installed. It is newer than this version %s. Nothing changed. To replace it: --force" % (newer[-1], __version__)]
    if running(platform):  # KiCad writes its settings when it ends, and it holds files of the plugin
        return KICAD_OPEN, ["Close KiCad first."]

    # Look at everything before the first change.
    for row in rows:
        for folder in (row["folder"], row["pcm"]):
            if remove._is_link(folder) or (folder.is_dir() and not _is_ours(folder)):
                return FAILED, ["%s is not a folder of KiSpice. Nothing changed." % folder]
        why = remove._edit_file(row["packages"], remove._edit_installed_packages)
        if why:
            return FAILED, ["%s: %s %s" % (row["packages"], why, remove.PCM_HINT)]

    # A page of KiSpice that is still open runs from the folder of the button.
    open_pages = remove.quit_running(remove.cache_folder(env, platform, home))
    if open_pages:
        return FAILED, ["KiSpice is still open and does not end. Close its page, then try again. Nothing changed."]

    lines, code = [], 0
    other = any(i["version"] != __version__ for r in rows for i in r["installed"])
    for row in rows:
        before = row["installed"][0] if row["installed"] else None
        what = _say(before["version"], works(before["path"])) if before else "installed"
        try:
            _swap(source_dir, row["folder"])
        except OSError as exc:
            code = FAILED
            lines.append("KiCad %s: KiSpice could not be installed: %s" % (row["kicad"], exc))
            continue
        for left in [row["pcm"]] + row["resources"]:
            if left.is_dir() and not remove._is_link(left):
                shutil.rmtree(str(left), ignore_errors=True)
                remove._try_rmdir_empty(left.parent)
        remove._edit_file(row["packages"], remove._edit_installed_packages, write=True)
        lines.append("KiCad %s: KiSpice %s %s." % (row["kicad"], __version__, what))
        why = remove._edit_file(row["common"], _edit_api, write=True)
        if why:
            lines.append("KiCad %s: switch on Preferences > Plugins > Enable KiCad API yourself. %s" % (row["kicad"], why))
        elif why == "":
            lines.append("KiCad %s: the KiCad API is on now. KiSpice needs it." % row["kicad"])
        elif not row["common"].is_file():
            lines.append("KiCad %s was never started. Start it, and switch on Preferences > Plugins > Enable KiCad API." % row["kicad"])
    if other and not code:
        env, platform, home = remove._defaults(env, platform, home)
        if _clear_old(env, platform, home, temp_dir):
            lines.append("The cache and the temporary files of the older version are gone. Your projects and bench files stay.")
    return code, lines
