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
MAX_FILE_ROWS = 200_000
MAX_DIR_ROWS = 50_000
MAX_META_VALUE = 1000
CACHE_MAX_AGE = 14 * 86400
TEMP_MAX_AGE = 86400
BUSY_TIMEOUT_MS = 3000

_REQUIRED_NODES_COLS = frozenset(("id", "parent_id", "name", "is_directory", "size", "bin", "remove", "min_ltspice"))
_REQUIRED_META_COLS = frozenset(("key", "value"))
_META_KEYS = ("schema_version", "compression", "build_stamp", "release")
_RESERVED_WIN = re.compile(r"^(?:con|prn|aux|nul|com[0-9]|lpt[0-9]) *(?:\.|$)", re.IGNORECASE)
_BAD_WIN_CHARS = set('<>:"/\\|?*')
_SAFE_STAMP = re.compile(r"[^A-Za-z0-9._-]+")

_state_lock = threading.Lock()
_last_by_db: Dict[str, "DatabaseInfo"] = {}
_active_folders: Set[str] = set()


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


def _has_sidecar_with_content(path: Path) -> bool:
    """Return True if a non-empty SQLite rollback journal or WAL file sits next to path."""
    for suffix in ("-journal", "-wal"):
        side = Path(str(path) + suffix)
        try:
            if side.is_file() and side.stat().st_size > 0:
                return True
        except OSError:
            pass
    return False


def _connect_readonly(sqlite3: Any, path: Path) -> Any:
    """Open path read-only with a 3 s busy timeout; use immutable=1 only if not locked and no journal/WAL exists."""
    uri = path.resolve().as_uri()
    first_error: Optional[Exception] = None
    for idx, suffix in enumerate(("?mode=ro", "?mode=ro&immutable=1")):
        conn = None
        try:
            conn = sqlite3.connect(uri + suffix, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0)
            conn.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
            conn.text_factory = lambda raw: raw.decode("utf-8", "replace")  # one damaged name must not stop the other rows
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
            return conn
        except sqlite3.OperationalError as exc:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            if idx == 0:
                msg = str(exc).lower()
                if "locked" in msg or "busy" in msg or _has_sidecar_with_content(path):
                    raise RuntimeError("LTspice is writing its library, try again later.") from exc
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
    placeholders = ",".join("?" for _ in _META_KEYS)
    sql = "SELECT key, value FROM meta WHERE key IN (%s) AND (value IS NULL OR length(value) < ?)" % placeholders
    for key, value in conn.execute(sql, (*_META_KEYS, MAX_META_VALUE)).fetchall():
        if key is not None:
            out[str(key)] = "" if value is None else str(value)
    return out


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        out = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return out if -2 ** 63 <= out < 2 ** 63 else default  # SQLite takes no other number in a query


def _valid_name(name: Any) -> bool:
    """Reject path separators, invalid Windows chars, '..', marker name, control chars and reserved Windows names."""
    if not isinstance(name, str) or not name or len(name) > 255 or name in (".", ".."):
        return False
    if ".." in name or name.lower() == MARKER_NAME.lower():
        return False
    if any(ch in _BAD_WIN_CHARS or ord(ch) < 32 or ord(ch) == 127 for ch in name):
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
        except (TypeError, ValueError, OverflowError):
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


def _touch_marker(folder: Path) -> None:
    try:
        os.utime(folder / MARKER_NAME, None)
    except OSError:
        pass


def _register_active(folder: Path) -> None:
    with _state_lock:
        _active_folders.add(_norm_key(folder))


def _cleanup_old_folders(cache_root: Path, keep_name: str) -> None:
    """Delete ltspice-lib-* untouched for 14 days and ltspice-lib.tmp-* older than 1 day."""
    try:
        entries = list(cache_root.iterdir())
    except OSError:
        return
    now = time.time()
    with _state_lock:
        active = set(_active_folders)
    for entry in entries:
        if entry.name == keep_name or not entry.is_dir() or entry.is_symlink():
            continue
        if _norm_key(entry) in active:
            continue
        if entry.name.startswith(TEMP_PREFIX):
            try:
                if now - entry.stat().st_mtime >= TEMP_MAX_AGE:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass
        elif entry.name.startswith(CACHE_PREFIX):
            marker = entry / MARKER_NAME
            try:
                if marker.is_file() and now - marker.stat().st_mtime >= CACHE_MAX_AGE:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass


def _select_children(conn: Any) -> Tuple[Dict[Optional[int], List[Tuple[int, str, bool, Any, bool, int]]], int]:
    """Load node metadata and keep only the highest min_ltspice row per (parent_id, lower(name)).

    Returns (by_parent, skipped_over_limit).
    """
    chosen: Dict[Tuple[Optional[int], str], Tuple[int, str, bool, Any, bool, int]] = {}
    file_rows = 0
    dir_rows = 0
    skipped = 0
    sql = "SELECT id, parent_id, name, is_directory, size, Remove, min_ltspice FROM nodes"
    for row_id, parent_id, name, is_dir, size, remove, min_lt in conn.execute(sql):
        is_dir_bool = bool(_as_int(is_dir, 0))
        if is_dir_bool:
            if dir_rows >= MAX_DIR_ROWS:
                skipped += 1
                continue
            dir_rows += 1
        else:
            if file_rows >= MAX_FILE_ROWS:
                skipped += 1
                continue
            file_rows += 1
        rid = _as_int(row_id, -1)
        pid = None if parent_id is None else _as_int(parent_id, -1)
        min_ver = _as_int(min_lt, 0)
        name_text = name if isinstance(name, str) else ""
        key = (pid, name_text.lower())
        candidate = (rid, name_text, is_dir_bool, size, bool(_as_int(remove, 0)), min_ver)
        old = chosen.get(key)
        if old is None or (min_ver, rid) > (old[5], old[0]):
            chosen[key] = candidate
    by_parent: Dict[Optional[int], List[Tuple[int, str, bool, Any, bool, int]]] = {}
    for (pid, _), item in chosen.items():
        by_parent.setdefault(pid, []).append(item)
    return by_parent, skipped


def _blob_size_ok(blob_len: Any, size_col: Any, remaining: int) -> bool:
    if not isinstance(blob_len, int) or blob_len < 4:
        return False
    if size_col is not None:
        try:
            declared = int(size_col)
        except (TypeError, ValueError, OverflowError):
            return False
        if declared < 0 or declared > MAX_FILE or declared > remaining:
            return False
        max_blob = declared + (declared // 50) + 1024
    else:
        max_blob = MAX_FILE + (MAX_FILE // 50) + 1024
    return blob_len <= max_blob


def _extract_tree(conn: Any, target_root: Path, compression: str) -> Tuple[int, int, int]:
    """Write the tree under the 'lib' root node into target_root. Return (files, skipped, removed)."""
    by_parent, skipped = _select_children(conn)
    lib_row = next((item for item in by_parent.get(None, []) if item[1].lower() == "lib"), None)
    if lib_row is None or lib_row[4] or not lib_row[2]:
        raise LookupError("Unknown schema: database has no 'lib' root folder.")

    root_resolved = target_root.resolve()
    known_compression = compression in ("", "qCompress")
    files = 0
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
            except (OSError, ValueError):  # ValueError: the path is too long for Windows
                skipped += 1
                continue
            if is_dir:
                if rid in visited:
                    skipped += 1
                    continue
                visited.add(rid)
                try:
                    dest.mkdir(parents=True, exist_ok=True)
                except OSError:
                    skipped += 1
                    continue
                stack.append((rid, dest))
                continue
            if not known_compression:
                skipped += 1
                continue
            len_row = conn.execute("SELECT length(bin) FROM nodes WHERE id = ?", (rid,)).fetchone()
            blob_len = len_row[0] if len_row is not None else None
            if not _blob_size_ok(blob_len, size, MAX_TOTAL - total_bytes):
                skipped += 1
                continue
            blob_row = conn.execute("SELECT bin FROM nodes WHERE id = ?", (rid,)).fetchone()
            blob = blob_row[0] if blob_row is not None else None
            data = _decompress_qcompress(blob, size, MAX_TOTAL - total_bytes)
            if data is None:
                skipped += 1
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            except OSError:
                skipped += 1
                continue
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
    damage = (sqlite3.Error, UnicodeDecodeError)  # sqlite3 cannot always decode the names of a damaged file

    conn = None
    try:
        try:
            conn = _connect_readonly(sqlite3, db_path)
        except RuntimeError as exc:
            return _record(DatabaseInfo(db=db_path, reason=str(exc)))
        except damage as exc:
            return _record(DatabaseInfo(db=db_path, reason="Cannot open database: %s" % exc))
        try:
            schema_error = _check_schema(conn)
            if schema_error:
                return _record(DatabaseInfo(db=db_path, reason=schema_error))
            meta = _read_meta(conn)
        except damage as exc:
            return _record(DatabaseInfo(db=db_path, reason="Cannot read database: %s" % exc))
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
                _touch_marker(target)
                _register_active(target)
                return _record(cached)

        tmp = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=str(root)))
        try:
            try:
                files, skipped, removed = _extract_tree(conn, tmp, compression)
            except LookupError as exc:
                return _record(DatabaseInfo(db=db_path, build_stamp=build_stamp, release=release,
                                            compression=compression, reason=str(exc)))
            except damage as exc:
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
                            _touch_marker(target)
                            _register_active(target)
                            return _record(cached)
                        shutil.rmtree(target, ignore_errors=True)  # its marker is missing, damaged or of another version
                    if wait is None:
                        raise
                    time.sleep(wait)  # a virus scanner can hold new files for a moment
            _register_active(target)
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
