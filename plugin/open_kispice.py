"""The button of KiSpice in KiCad.

KiCad starts this file with its own Python. It asks KiCad which project is open, starts KiSpice for it and ends. KiCad does not show what a plugin prints,
so a problem opens as a page in the browser.
"""

import html
import os
import subprocess
import sys
import sysconfig
import time
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
WAIT = 120.0  # seconds. The first start reads the schematic with kicad-cli


def own_packages() -> None:
    """Put the packages of this plugin before all others.

    On Linux and macOS KiCad gives a plugin the PYTHONPATH of its own scripts. An old package there hides the package that KiCad installed for this plugin.
    """
    os.environ.pop("PYTHONPATH", None)  # also for the process that start() makes
    sys.path[:0] = [str(HERE), sysconfig.get_path("purelib"), sysconfig.get_path("platlib")]


def open_file() -> Path:
    """Return the board or the schematic that is open in KiCad."""
    from kipy import KiCad
    from kipy.proto.common.types import DocumentType

    kicad = KiCad(client_name="kispice-button-%d" % os.getpid())
    unsaved = False
    for kind in (DocumentType.DOCTYPE_PCB, DocumentType.DOCTYPE_SCHEMATIC):
        try:
            documents = list(kicad.get_open_documents(kind))
        except Exception:  # this editor is not open, or this KiCad has no API for it
            continue
        for doc in documents:
            folder = doc.project.path or os.environ.get("KIPRJMOD", "")  # the schematic editor does not name its project
            path = Path(folder, doc.board_filename)
            if folder and path.is_file():
                return path
            unsaved = True
    raise RuntimeError("Save the project first." if unsaved else "KiCad does not tell which project is open. Open its board or its schematic, then try again.")


def start(path: Path, log: Path) -> None:
    """Start KiSpice in its own process, and wait until its page is open."""
    path = Path(path).resolve()
    apart = {"creationflags": 0x08000000 | 0x00000200} if os.name == "nt" else {"start_new_session": True}
    # Start in the folder of the plugin, so that no code of the project folder can load. KiSpice goes to the project folder after its imports.
    env = dict(os.environ, PYTHONPATH=str(HERE), KISPICE_CHDIR=str(path.parent))
    with open(log, "w", encoding="utf-8") as out:
        child = subprocess.Popen([sys.executable, "-m", "kispice", "open", str(path), "--idle", "60"], cwd=str(HERE), env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **apart)
    end = time.monotonic() + WAIT
    while time.monotonic() < end:
        text = log.read_text(encoding="utf-8", errors="replace")
        if "http://127.0.0.1:" in text:
            return
        if child.poll() is not None:
            raise RuntimeError(text.strip() or "KiSpice ended with status %d." % child.returncode)
        time.sleep(0.1)
    raise RuntimeError("KiSpice did not start in %d seconds." % WAIT)


def show(problem: BaseException, folder: Path) -> None:
    """Show a problem in the browser."""
    page = folder / "problem.html"
    text = str(problem) or type(problem).__name__
    page.write_text("<!doctype html><meta charset=utf-8><title>KiSpice did not start</title><body style='font: 16px/1.5 sans-serif; max-width: 45em; margin: 4em auto; padding: 0 1em'>"
                    "<h1 style='font-size: 1.4em'>KiSpice did not start</h1><pre style='white-space: pre-wrap'>%s</pre>"
                    "<p>Python: %s</p>" % (html.escape(text), html.escape(sys.version)), encoding="utf-8")
    webbrowser.open(page.as_uri())


def main() -> int:
    own_packages()
    from kispice.kicad import cache_dir

    folder = cache_dir()
    try:
        start(open_file(), folder / "plugin.log")
    except Exception as exc:
        show(exc, folder)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
