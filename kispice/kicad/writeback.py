"""Write tuned values into the schematic. Only the Value text of the chosen parts changes, and the old files go into a backup folder."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..project import Project
from ..values import format_eng, parse_part_value, restyle
from .sexpr import Atom, parse_spans, quote

BACKUPS = "kispice-backups"


class WriteBackError(Exception):
    """KiSpice does not write, because the result would not be safe or not correct."""


@dataclass
class Change:
    """One new Value text."""

    ref: str
    kind: str
    number: float
    old: str
    new: str
    file: str
    uuids: List[str] = field(default_factory=list)
    also: List[str] = field(default_factory=list)
    problem: str = ""


def _items(node: List[Any], key: str) -> List[List[Any]]:
    return [c for c in node if type(c) is list and c and type(c[0]) is Atom and c[0].value == key]


def _values(text: str) -> Dict[str, Atom]:
    """Return the Value text of each symbol in a schematic file, keyed by the uuid of the symbol."""
    tree = parse_spans(text)
    if not tree or not isinstance(tree[0], Atom) or tree[0].value != "kicad_sch":
        raise WriteBackError("The file is not a KiCad schematic.")
    if _items(tree, "symbol_instances"):
        raise WriteBackError("This schematic has the file format of KiCad 6. Open it in KiCad and save it once.")
    out = {}
    for symbol in _items(tree, "symbol"):
        uuid = next((u[1].value for u in _items(symbol, "uuid") if len(u) > 1), "")
        for p in _items(symbol, "property"):
            if len(p) > 2 and p[1].value == "Value" and isinstance(p[2], Atom):
                out[uuid] = p[2]
    return out


def _has_legacy_table(files: Sequence[Path]) -> bool:
    for f in files:
        try:
            tree = parse_spans(_read(f))
        except (OSError, ValueError):
            continue
        if tree and isinstance(tree[0], Atom) and tree[0].value == "kicad_sch" and _items(tree, "symbol_instances"):
            return True
    return False


def _read(path: Path) -> str:
    with open(str(path), "r", encoding="utf-8", newline="") as f:
        return f.read()


def plan(project: Project, refs: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """Return the new Value text for each resistor, capacitor and inductor that has another value on the bench than in the schematic."""
    texts: Dict[Path, Dict[str, Atom]] = {}
    legacy: Optional[bool] = None
    out: List[Change] = []
    for ref, entry in sorted(project.bench["parts"].items()):
        model = project.models.get(ref)
        if refs is not None and ref not in refs or model is None or model.kind not in ("R", "C", "L") or model.kind not in (entry.get("params") or {}):
            continue
        number, kind = model.p(model.kind), model.kind
        placed = [(page.file, s.uuid) for page in project.schematic.pages for s in page.symbols if s.ref == ref]
        change = Change(ref, kind, number, project.design.components[ref].value, "", str(placed[0][0]) if placed else "")
        out.append(change)
        if not placed or len({f for f, _ in placed}) != 1:
            change.problem = "KiSpice cannot find the symbol in one schematic file"
            continue
        file = placed[0][0]
        change.uuids = sorted({u for _, u in placed})
        change.also = sorted({s.ref for page in project.schematic.pages for s in page.symbols if page.file == file and s.uuid in change.uuids and s.ref != ref})
        if legacy is None:
            legacy = _has_legacy_table(project.schematic.files)
        if legacy:
            change.problem = "This schematic has the file format of KiCad 6. Open it in KiCad and save it once."
            continue
        try:
            if file not in texts:
                texts[file] = _values(_read(file))
            raw = {texts[file][u].value for u in change.uuids}
        except (WriteBackError, OSError, KeyError, ValueError) as exc:
            change.problem = str(exc) or "KiSpice cannot read the Value of this symbol"
            continue
        if len(raw) != 1:
            change.problem = "the units of the part have different Value texts"
            continue
        change.old = raw.pop()
        if "${" in change.old:
            change.problem = "the Value uses the text variable %s" % change.old
            continue
        change.new = restyle(kind, change.old, number)
        back = parse_part_value(kind, change.new).value
        if back is None or abs(back - number) > 6e-4 * abs(number):
            change.problem = "the Value text %r cannot hold %s" % (change.new, format_eng(number))
        elif change.new == change.old:
            out.pop()
    return [asdict(c) for c in out]


def locks(project: Project) -> List[Path]:
    """Return the lock files that KiCad makes for the project while a schematic is open."""
    names = [project.root.with_suffix(".kicad_pro")] + list(project.schematic.files)
    return [p for p in (f.with_name("~%s.lck" % f.name) for f in names) if p.exists()]


def _join_names(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else "%s and %s" % (", ".join(names[:-1]), names[-1])


def apply(project: Project, refs: Sequence[str]) -> Dict[str, Any]:
    """Write the new values of the given parts. Return the changes and the backup folder. The project reads the schematic again."""
    with project.lock:
        found = locks(project)
        if found:
            raise WriteBackError("KiCad has the schematic open (lock file %s). Close the schematic editor, then try again. When KiCad crashed, delete the lock file." % found[0].name)
        if project.changed():
            raise WriteBackError("The schematic changed after KiSpice read it. Reload the project, then try again.")
        changes = plan(project, refs)
        missing = set(refs) - {c["ref"] for c in changes}
        if missing:
            raise WriteBackError("No new value for %s." % ", ".join(sorted(missing)))
        for c in changes:
            if c["problem"]:
                raise WriteBackError("%s: %s." % (c["ref"], c["problem"]))
        by_symbol: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for c in changes:
            for u in c["uuids"]:
                by_symbol.setdefault((c["file"], u), []).append(c)
        for (file, _), group in by_symbol.items():
            if len({c["new"] for c in group}) > 1:
                names = sorted({c["ref"] for c in group})
                target = "both" if len(names) == 2 else "them"
                raise WriteBackError("%s share a symbol in %s. Select one value to write, or give %s the same value." % (_join_names(names), Path(file).name, target))
        files: Dict[Path, Dict[str, str]] = {}
        for (file, u), group in by_symbol.items():
            files.setdefault(Path(file), {})[u] = group[0]["new"]
        texts = {path: _patch(path, new) for path, new in files.items()}
        backup, saved = _backup(project, list(files))
        temps: List[Tuple[Path, str]] = []
        replaced: List[Path] = []
        try:
            for path, text in texts.items():
                temps.append((path, _write_temp(path, text)))
            for path, temp in temps:
                os.replace(temp, str(path))
                replaced.append(path)
        except OSError as exc:
            problems: List[str] = []
            for path in reversed(replaced):
                try:
                    shutil.copy2(str(saved[path]), str(path))
                except OSError as undo:
                    problems.append("%s: %s" % (path.name, undo))
            for _, temp in temps:
                try:
                    if os.path.exists(temp):
                        os.unlink(temp)
                except OSError:
                    pass
            if problems:
                raise WriteBackError("Writing the schematic failed (%s). KiSpice could not restore %s from %s." % (exc, "; ".join(problems), backup)) from exc
            raise WriteBackError("Writing the schematic failed (%s). Nothing changed; the backup is in %s." % (exc, backup)) from exc
        bench = dict(project.bench, parts={ref: dict(entry) for ref, entry in project.bench["parts"].items()})
        for c in changes:
            entry = bench["parts"][c["ref"]]
            entry["params"] = {k: v for k, v in entry["params"].items() if k != c["kind"]}
            if not entry["params"]:
                del entry["params"]
            if not entry:
                del bench["parts"][c["ref"]]
        project.reload()
        project.set_bench(bench, save=not project.bench_is_new)
        return {"changes": changes, "backup": str(backup), "files": [str(f) for f in files]}


def _patch(path: Path, new: Dict[str, str]) -> str:
    """Return the text of a schematic with new Value texts for the symbols in new. Read it again to prove that nothing else changed."""
    text = _read(path)
    before = _values(text)
    out = text
    for uuid, atom in sorted(((u, before[u]) for u in new), key=lambda x: -x[1].start):
        out = out[: atom.start] + quote(new[uuid]) + out[atom.end:]
    after = _values(out)
    if set(before) != set(after) or any(after[u].value != new.get(u, before[u].value) for u in before):
        raise WriteBackError("The check of the new file %s failed. Nothing was written." % path.name)
    return out


def _backup(project: Project, files: Sequence[Path]) -> Tuple[Path, Dict[Path, Path]]:
    folder = project.folder / BACKUPS / time.strftime("%Y%m%d-%H%M%S")
    number = 1
    while folder.exists():
        number += 1
        folder = folder.with_name("%s-%d" % (time.strftime("%Y%m%d-%H%M%S"), number))
    saved: Dict[Path, Path] = {}
    root = project.folder.resolve()
    for f in files:
        resolved = f.resolve()
        try:
            target = folder / resolved.relative_to(root)
        except ValueError:
            # Files outside the project may share a name, so keep them under a hash of their path.
            digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:12]
            target = folder / "_outside" / ("%s-%s" % (digest, f.name))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(str(f), str(target))
        saved[f] = target
    return folder, saved


def write_file(path: Path, text: str) -> None:
    """Replace a file in one step. A crash cannot leave half a file."""
    name = _write_temp(path, text)
    try:
        os.replace(name, str(path))
    except OSError:
        os.unlink(name)
        raise


def _write_temp(path: Path, text: str) -> str:
    """Write text to a temporary file next to path, fsync it and copy the mode of path."""
    handle, name = tempfile.mkstemp(prefix=".kispice-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(str(path), name)
        else:
            os.chmod(name, 0o644)
        return name
    except BaseException:
        try:
            if os.path.exists(name):
                os.unlink(name)
        except OSError:
            pass
        raise


