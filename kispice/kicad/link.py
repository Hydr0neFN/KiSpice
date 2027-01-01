"""The connection to the PCB editor of a running KiCad (IPC API, Python module kipy).

A thread reads the selection of the PCB editor. When the selection changes, the session gets the event "select", so a click on a pad or
a track in KiCad shows its values in KiSpice. The connection is optional: without kipy or without KiCad, the rest of KiSpice works.
"""

from __future__ import annotations

import glob
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from .. import __version__

PERIOD = 0.4  # seconds between two looks at the selection
RETRY = 3.0  # seconds between two attempts to connect
MISSES = 3  # failed looks in a row before the connection counts as lost
COPPER = ("Track", "ArcTrack", "Via", "Zone")

NO_MODULE = "The PCB editor link needs the Python module kicad-python. Only the link needs it. Install it: uv tool install --with kicad-python --force https://github.com/Hydr0neFN/KiSpice/archive/refs/tags/v%s.zip (pipx: pipx inject kispice kicad-python, pip: pip install kicad-python)" % __version__
NO_ANSWER = "KiCad does not answer. Start KiCad and turn on Preferences > Plugins > Enable KiCad API."


class LinkError(Exception):
    """KiSpice cannot use the PCB editor. The text is for the user."""


def installed() -> bool:
    """Return True when the module kipy is here."""
    try:
        import kipy  # noqa: F401
    except Exception:
        return False
    return True


def sockets() -> List[Optional[str]]:
    """Return the addresses where a KiCad can listen. None is the default of kipy (it reads KICAD_API_SOCKET)."""
    found: List[Optional[str]] = [None]
    if os.name != "nt":
        for folder in {"/tmp/kicad", os.path.join(tempfile.gettempdir(), "kicad")}:
            found += ["ipc://" + p for p in sorted(glob.glob(os.path.join(folder, "api*.sock")))]
    return found


def _same_folder(a: str, b: Path) -> bool:
    try:
        return os.path.samefile(a, str(b))
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(str(b)))


class Link:
    """Follows the selection of the PCB editor that shows the board of the project."""

    def __init__(self, session: Any):
        self.session = session
        self.status, self.text = "off", "KiSpice looks for KiCad."
        self._api = threading.Lock()  # kipy uses one socket: only one request at a time
        self._stop = threading.Event()
        self._board: Any = None
        self._refs: Dict[str, str] = {}  # id of a footprint -> reference
        self._pads: Dict[str, str] = {}  # id of a pad -> REF.NUM
        self._last: Optional[Tuple[Tuple[str, ...], ...]] = None
        self._thread: Optional[threading.Thread] = None

    # ---- for the session -----------------------------------------------------------------------------------------------------

    def start(self) -> "Link":
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def view(self) -> Dict[str, str]:
        """Return the state of the connection: status is off, missing, other (another board is open) or on."""
        return {"status": self.status, "text": self.text}

    def select(self, refs: Sequence[str], nets: Sequence[str], pads: Sequence[str]) -> int:
        """Select parts, copper of nets and pads (REF.NUM) in the PCB editor. Return the number of items."""
        wanted_refs, wanted_nets, wanted_pads = set(refs), set(nets), set(pads)
        with self._api:
            board = self._board
            if board is None:
                raise LinkError(self.text)
            try:
                items = self._find(board, wanted_refs, wanted_nets, wanted_pads)
                board.clear_selection()
                if items:
                    board.add_to_selection(items)
                self._last = self._read(board)[0]
            except Exception as exc:
                raise LinkError("KiCad did not select the items: %s" % exc) from None
        return len(items)

    # ---- work ----------------------------------------------------------------------------------------------------------------

    def _set(self, status: str, text: str) -> None:
        if (status, text) != (self.status, self.text):
            self.status, self.text = status, text
            self.session.emit("link", self.view())

    def _run(self) -> None:
        if not installed():
            self._set("missing", NO_MODULE)
            return
        misses, pause = 0, 0.0
        while not self._stop.wait(pause):
            if self._board is None:
                pause = PERIOD if self._connect() else RETRY
                misses = 0
                continue
            start = time.monotonic()
            try:
                with self._api:
                    mark, data = self._read(self._board)
                    changed, self._last = mark != self._last, mark
                misses = 0
                if changed:
                    self.session.emit("select", data)
            except Exception:
                misses += 1
                if misses >= MISSES:
                    self._board = None
            pause = PERIOD if misses else max(PERIOD, 5 * (time.monotonic() - start))  # a large selection must not keep KiCad busy

    def _connect(self) -> bool:
        """Look for the PCB editor that shows the board of the project."""
        from kipy import KiCad
        from kipy.proto.common.types import DocumentType

        path: Path = self.session.project.board_path
        others: List[str] = []
        alive = False
        for address in sockets():
            for token in (None, "") if os.environ.get("KICAD_API_TOKEN") else (None,):  # the token of an earlier KiCad is not valid
                try:
                    kicad = KiCad(socket_path=address, client_name="kispice-%d" % os.getpid(), kicad_token=token, timeout_ms=1500)
                    version = kicad.get_version()
                except Exception as exc:
                    alive = alive or "no handler" in str(exc)  # the answer of a schematic editor without a PCB editor
                    continue
                alive = True
                try:
                    documents = list(kicad.get_open_documents(DocumentType.DOCTYPE_PCB))
                except Exception:  # KiCad runs, but no PCB editor is open
                    break
                for doc in documents:
                    folder = doc.project.path
                    if os.path.basename(doc.board_filename) == path.name and (not folder or _same_folder(folder, path.parent)):
                        with self._api:
                            self._board = kicad.get_board()
                            self._refs, self._pads, self._last = {}, {}, None
                        self._set("on", "Linked to %s in KiCad %s.%s.%s." % (path.name, version.major, version.minor, version.patch))
                        return True
                    others.append(os.path.basename(doc.board_filename))
                break
        if others:
            self._set("other", "The PCB editor shows %s. Open %s to link it." % (others[0] or "an empty board", path.name))
        elif alive:
            self._set("other", "KiCad is open. Open %s in the PCB editor to link it." % path.name)
        else:
            self._set("off", NO_ANSWER)
        return False

    def _learn(self, board: Any) -> None:
        """Read the names of all footprints and pads."""
        self._refs, self._pads = {}, {}
        for fp in board.get_footprints():
            ref = fp.reference_field.text.value
            self._refs[fp.id.value] = ref
            for pad in fp.definition.pads:
                self._pads[pad.id.value] = "%s.%s" % (ref, pad.number)

    def _read(self, board: Any) -> Tuple[Tuple[Tuple[str, ...], ...], Dict[str, List[str]]]:
        """Return the selection: a mark to compare, and {refs, pads, nets}."""
        refs: Set[str] = set()
        pads: Set[str] = set()
        nets: Set[str] = set()
        learned = False
        for item in board.get_selection():
            kind = type(item).__name__
            if kind == "FootprintInstance":
                refs.add(item.reference_field.text.value)
            elif kind == "Pad":
                key = item.id.value
                if key not in self._pads and not learned:
                    self._learn(board)
                    learned = True
                if key in self._pads:
                    pads.add(self._pads[key])
                nets.add(item.net.name)
            elif kind in COPPER and item.net is not None:
                nets.add(item.net.name)
        data = {"refs": sorted(refs - {""}), "pads": sorted(pads), "nets": sorted(nets - {""})}
        return tuple(tuple(v) for v in data.values()), data

    def _find(self, board: Any, refs: Set[str], nets: Set[str], pads: Set[str]) -> List[Any]:
        items: List[Any] = []
        if refs or pads:
            for fp in board.get_footprints():
                ref = fp.reference_field.text.value
                if ref in refs:
                    items.append(fp)
                    continue
                items += [pad for pad in fp.definition.pads if "%s.%s" % (ref, pad.number) in pads]
        if nets:
            seen = {item.id.value for item in items}
            for item in list(board.get_pads()) + list(board.get_tracks()) + list(board.get_vias()):
                if item.net is not None and item.net.name in nets and item.id.value not in seen:
                    items.append(item)
        return items
