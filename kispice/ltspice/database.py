"""Unpack LTspice 26.2+ SQLite model library (LTspiceLib.db) into the KiSpice cache.

LTspice 26.2 for Windows stores cmp, sub and sym inside one SQLite file instead of a lib folder.
This module opens the database read-only, unpacks the lib tree into a versioned cache folder
atomically, and lets the rest of KiSpice read it as a normal lib folder.

For rows with the same (parent_id, name), this module picks the row with the highest min_ltspice.
It does not check min_ltspice against the installed LTspice version.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from ..kicad.cli import cache_dir

DB_NAME = "LTspiceLib.db"
MARKER_NAME = ".kispice-db.json"
CACHE_PREFIX = "ltspice-lib-"
TEMP_PREFIX = "ltspice-lib.tmp-"
SCHEMA_FORMAT = 1

MAX_FILE = 64 * 1024 * 1024
MAX_TOTAL = 1024 * 1024 * 1024

_REQUIRED_NODES_COLS = frozenset(("id", "parent_id", "name", "is_directory", "size", "bin", "remove", "min_ltspice"))
_REQUIRED_META_COLS = frozenset(("key", "value"))
_RESERVED_WIN = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)
_SAFE_STAMP = re.compile(r"[^A-Za-z0-9._-]+")

_state_lock = threading.Lock()
_last_by_db: Dict[str, "DatabaseInfo"] = {}


@dataclass(frozen=True)
class DatabaseInfo:
    """Result of inspecting or unpacking one LTspiceLib.db file."""

    db: Path
    folder: Optional[Path] = None
    files: int = 0
    skipped: int = 0
    removed: int = 0
    build_stamp: str = ""
    release: str = ""
    compression: str = ""
    reason: str = ""
    cached: bool = False


def find_databases() -> List[Path]:
    """Return candidate LTspiceLib.db files on this machine, user copy first."""
    if sys.platform != "win32":
        return []
    candidates: List[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        base = Path(local)
        candidates.append(base / "LTspice" / DB_NAME)
        candidates.append(base / "Programs" / "ADI" / "LTspice" / DB_NAME)
    prog = os.environ.get("ProgramFiles")
    if prog:
        candidates.append(Path(prog) / "ADI" / "LTspice" / DB_NAME)
    return [p for p in candidates if p.is_file()]


def last_info(db: Union[str, Path]) -> Optional[DatabaseInfo]:
    """Return the last recorded unpack status for a database path."""
    key = _norm_key(Path(db))
    with _state_lock:
        return _last_by_db.get(key)


def _record(info: DatabaseInfo) -> DatabaseInfo:
    with _state_lock:
        _last_by_db[_norm_key(info.db)] = info
    return info


def _norm_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _import_sqlite() -> Any:
    try:
        import sqlite3
    except ImportError as exc:
        raise RuntimeError("This Python build has no sqlite3 module, so KiSpice cannot read %s." % DB_NAME) from exc
    return sqlite3


def _connect_readonly(sqlite3: Any, path: Path) -> Any:
    """Open path read-only using a properly escaped file URI, falling back to immutable=1."""
    uri = path.resolve().as_uri()
    first_error: Optional[Exception] = None
    for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
        conn = None
        try:
            conn = sqlite3.connect(uri + suffix, uri=True)
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if first_error is None:
                first_error = exc
        except Exception:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            raise
    assert first_error is not None
    raise first_error


def _table_columns(conn: Any, table: str) -> Optional[Set[str]]:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND lower(name)=lower(?)", (table,)).fetchone()
    if row is None:
        return None
    cols = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    return {str(c[1]).lower() for c in cols}


def _check_schema(conn: Any) -> Optional[str]:
    node_cols = _table_columns(conn, "nodes")
    if node_cols is None:
        return "Unknown schema: missing table 'nodes'."
    missing_nodes = sorted(_REQUIRED_NODES_COLS - node_cols)
    if missing_nodes:
        return "Unknown schema: table 'nodes' is missing columns: %s." % ", ".join(missing_nodes)
    meta_cols = _table_columns(conn, "meta")
    if meta_cols is None:
        return "Unknown schema: missing table 'meta'."
    missing_meta = sorted(_REQUIRED_META_COLS - meta_cols)
    if missing_meta:
        return "Unknown schema: table 'meta' is missing columns: %s." % ", ".join(missing_meta)
    return None


def _read_meta(conn: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for key, value in conn.execute("SELECT key, value FROM meta").fetchall():
        if key is not None:
            out[str(key)] = "" if value is None else str(value)
    return out


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _valid_name(name: Any) -> bool:
    """Reject path separators, colons, '..', control characters and reserved Windows names."""
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or ":" in name or ".." in name:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        return False
    if name[-1] in (" ", "."):
        return False
    if _RESERVED_WIN.match(name):
        return False
    return True


def _decompress_qcompress(blob: Any, size_col: Any, remaining: int) -> Optional[bytes]:
    """Decompress one Qt qCompress blob (4-byte big-endian length + zlib stream)."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        return None
    raw = bytes(blob)
    if len(raw) < 4:
        return None
    expected = struct.unpack(">I", raw[:4])[0]
    if size_col is not None:
        try:
            declared = int(size_col)
        except (TypeError, ValueError):
            return None
        if declared != expected:
            return None
    if expected > MAX_FILE or expected > remaining:
        return None
    cap = min(expected, MAX_FILE, remaining)
    try:
        obj = zlib.decompressobj()
        data = obj.decompress(raw[4:], cap + 1)
        if obj.unconsumed_tail or len(data) > cap:
            return None
        tail = obj.flush()
    except zlib.error:
        return None
    if len(data) + len(tail) > cap or not obj.eof:
        return None
    data += tail
    if len(data) != expected:
        return None
    return data


def _folder_name(db: Path, build_stamp: str, size: int, mtime_ns: int) -> str:
    safe = _SAFE_STAMP.sub("_", build_stamp).strip("._-")[:32]
    digest_input = "%s\0%d\0%d\0%s" % (build_stamp, size, mtime_ns, _norm_key(db))
    digest = hashlib.sha256(digest_input.encode("utf-8", "replace")).hexdigest()[:12]
    return "%s%s-%s" % (CACHE_PREFIX, safe, digest) if safe else "%s%s" % (CACHE_PREFIX, digest)


def _read_marker(folder: Path, db: Path, build_stamp: str, release: str, size: int, mtime_ns: int) -> Optional[DatabaseInfo]:
    marker = folder / MARKER_NAME
    try:
        data = json.loads(marker.read_text("utf-8"))
        if data.get("version") != SCHEMA_FORMAT:
            return None
        if data.get("size") != size or data.get("mtime_ns") != mtime_ns or data.get("build_stamp") != build_stamp:
            return None
        return DatabaseInfo(
            db=db,
            folder=folder,
            files=int(data.get("files", 0)),
            skipped=int(data.get("skipped", 0)),
            removed=int(data.get("removed", 0)),
            build_stamp=str(data.get("build_stamp", build_stamp)),
            release=str(data.get("release", release)),
            compression=str(data.get("compression", "")),
            reason=str(data.get("reason", "")),
            cached=True,
        )
    except (OSError, ValueError, TypeError):
        return None


def _cleanup_old_folders(cache_root: Path, keep_name: str) -> None:
    try:
        entries = list(cache_root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name == keep_name or not entry.name.startswith(CACHE_PREFIX):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def _select_children(conn: Any) -> Dict[Optional[int], List[Tuple[int, str, bool, Any, bool, int]]]:
    """Load node metadata and keep only the highest min_ltspice row per (parent_id, lower(name))."""
    chosen: Dict[Tuple[Optional[int], str], Tuple[int, str, bool, Any, bool, int]] = {}
    sql = "SELECT id, parent_id, name, is_directory, size, Remove, min_ltspice FROM nodes"
    for row_id, parent_id, name, is_dir, size, remove, min_lt in conn.execute(sql).fetchall():
        rid = _as_int(row_id, -1)
        pid = None if parent_id is None else _as_int(parent_id, -1)
        min_ver = _as_int(min_lt, 0)
        name_text = name if isinstance(name, str) else ""
        key = (pid, name_text.lower())
        candidate = (rid, name_text, bool(_as_int(is_dir, 0)), size, bool(_as_int(remove, 0)), min_ver)
        old = chosen.get(key)
        if old is None or (min_ver, rid) > (old[5], old[0]):
            chosen[key] = candidate
    by_parent: Dict[Optional[int], List[Tuple[int, str, bool, Any, bool, int]]] = {}
    for (pid, _), item in chosen.items():
        by_parent.setdefault(pid, []).append(item)
    return by_parent


def _extract_tree(conn: Any, target_root: Path, compression: str) -> Tuple[int, int, int]:
    """Write the tree under the 'lib' root node into target_root. Return (files, skipped, removed)."""
    by_parent = _select_children(conn)
    lib_row = next((item for item in by_parent.get(None, []) if item[1].lower() == "lib"), None)
    if lib_row is None or lib_row[4] or not lib_row[2]:
        raise LookupError("Unknown schema: database has no 'lib' root folder.")

    root_resolved = target_root.resolve()
    known_compression = compression in ("", "qCompress")
    files = 0
    skipped = 0
    removed = 0
    total_bytes = 0
    visited: Set[int] = {lib_row[0]}
    stack: List[Tuple[int, Path]] = [(lib_row[0], target_root)]

    while stack:
        parent_id, folder = stack.pop()
        for rid, name, is_dir, size, is_removed, _ in by_parent.get(parent_id, []):
            if is_removed:
                removed += 1
                continue
            if not _valid_name(name):
                skipped += 1
                continue
            dest = folder / name
            try:
                dest_resolved = dest.resolve()
                if not dest_resolved.is_relative_to(root_resolved):
                    skipped += 1
                    continue
            except OSError:
                skipped += 1
                continue
            if is_dir:
                if rid in visited:
                    skipped += 1
                    continue
                visited.add(rid)
                dest.mkdir(parents=True, exist_ok=True)
                stack.append((rid, dest))
                continue
            if not known_compression:
                skipped += 1
                continue
            blob_row = conn.execute("SELECT bin FROM nodes WHERE id = ?", (rid,)).fetchone()
            blob = blob_row[0] if blob_row is not None else None
            data = _decompress_qcompress(blob, size, MAX_TOTAL - total_bytes)
            if data is None:
                skipped += 1
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            files += 1
            total_bytes += len(data)

    return files, skipped, removed


def unpack_info(db: Union[str, Path], cache_root: Optional[Union[str, Path]] = None) -> DatabaseInfo:
    """Unpack the 'lib' tree of LTspiceLib.db into cache_root and return full status info."""
    db_path = Path(db)
    root = Path(cache_root) if cache_root is not None else cache_dir()
    try:
        stat = db_path.stat()
    except OSError as exc:
        return _record(DatabaseInfo(db=db_path, reason="Cannot read %s: %s" % (db_path, exc.strerror or exc)))
    if not db_path.is_file():
        return _record(DatabaseInfo(db=db_path, reason="%s is not a file." % db_path))

    try:
        sqlite3 = _import_sqlite()
    except RuntimeError as exc:
        return _record(DatabaseInfo(db=db_path, reason=str(exc)))

    conn = None
    try:
        try:
            conn = _connect_readonly(sqlite3, db_path)
        except sqlite3.Error as exc:
            return _record(DatabaseInfo(db=db_path, reason="Cannot open database: %s" % exc))
        schema_error = _check_schema(conn)
        if schema_error:
            return _record(DatabaseInfo(db=db_path, reason=schema_error))
        meta = _read_meta(conn)
        build_stamp = meta.get("build_stamp", "")
        release = meta.get("release", "")
        compression = meta.get("compression", "qCompress")
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _record(DatabaseInfo(db=db_path, build_stamp=build_stamp, release=release, compression=compression,
                                        reason="Cannot create cache folder %s: %s" % (root, exc.strerror or exc)))

        target = root / _folder_name(db_path, build_stamp, stat.st_size, stat.st_mtime_ns)
        if target.is_dir():
            cached = _read_marker(target, db_path, build_stamp, release, stat.st_size, stat.st_mtime_ns)
            if cached is not None:
                return _record(cached)

        tmp = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=str(root)))
        try:
            try:
                files, skipped, removed = _extract_tree(conn, tmp, compression)
            except LookupError as exc:
                return _record(DatabaseInfo(db=db_path, build_stamp=build_stamp, release=release,
                                            compression=compression, reason=str(exc)))
            except sqlite3.Error as exc:
                return _record(DatabaseInfo(db=db_path, build_stamp=build_stamp, release=release,
                                            compression=compression, reason="Cannot read database: %s" % exc))
            reason = "" if compression in ("", "qCompress") else "Unknown compression %r; skipped %d files." % (compression, skipped)
            marker_data = {
                "version": SCHEMA_FORMAT,
                "db": _norm_key(db_path),
                "build_stamp": build_stamp,
                "release": release,
                "compression": compression,
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "files": files,
                "skipped": skipped,
                "removed": removed,
                "reason": reason,
            }
            (tmp / MARKER_NAME).write_text(json.dumps(marker_data), "utf-8")
            for wait in (0.1, 0.3, 1.0, None):
                try:
                    os.rename(tmp, target)
                    break
                except OSError:
                    if target.is_dir():
                        cached = _read_marker(target, db_path, build_stamp, release, stat.st_size, stat.st_mtime_ns)
                        if cached is not None:  # another process was faster
                            return _record(cached)
                        shutil.rmtree(target, ignore_errors=True)  # its marker is missing, damaged or of another version
                    if wait is None:
                        raise
                    time.sleep(wait)  # a virus scanner can hold new files for a moment
            _cleanup_old_folders(root, target.name)
            return _record(DatabaseInfo(
                db=db_path,
                folder=target,
                files=files,
                skipped=skipped,
                removed=removed,
                build_stamp=build_stamp,
                release=release,
                compression=compression,
                reason=reason,
                cached=False,
            ))
        except OSError as exc:
            return _record(DatabaseInfo(db=db_path, build_stamp=build_stamp, release=release,
                                        compression=compression, reason="Cannot unpack database: %s" % (exc.strerror or exc)))
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def unpack(db: Union[str, Path], cache_root: Optional[Union[str, Path]] = None) -> Optional[Path]:
    """Unpack the 'lib' tree of LTspiceLib.db into cache_root and return its path, or None on error."""
    return unpack_info(db, cache_root).folder
