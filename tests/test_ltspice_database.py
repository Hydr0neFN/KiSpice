"""Tests of kispice.ltspice.database with synthetic SQLite databases in a temporary folder."""

from __future__ import annotations

import os
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from typing import Optional
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kispice import __main__ as cli_main
from kispice.ltspice import database, library
from kispice.parts.attach import LtspiceLibrary

SCHEMA = """
CREATE TABLE nodes (
    id INTEGER PRIMARY KEY,
    parent_id INTEGER,
    name TEXT COLLATE NOCASE,
    is_directory INTEGER,
    size INTEGER,
    crc INTEGER,
    created_at TEXT,
    bin BLOB,
    Remove INTEGER,
    min_ltspice INTEGER,
    UNIQUE(parent_id, name, min_ltspice)
);
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

AMP_TEXT = "* test amp\n.subckt testamp in+ in- out\nR1 in+ in- 10k\nE1 out 0 in+ in- 1\n.ends testamp\n"
AMP_ASY = (
    "Version 4\nSymbolType CELL\nSYMATTR Prefix X\nSYMATTR Value TESTAMP\n"
    "SYMATTR ModelFile testamp.lib\nSYMATTR Description Synthetic test amp\n"
    "PIN 0 0 LEFT 8\nPINATTR PinName IN+\nPINATTR SpiceOrder 1\n"
    "PIN 0 32 LEFT 8\nPINATTR PinName IN-\nPINATTR SpiceOrder 2\n"
    "PIN 64 16 RIGHT 8\nPINATTR PinName OUT\nPINATTR SpiceOrder 3\n"
)


def qcompress(data: bytes, length: Optional[int] = None) -> bytes:
    """Encode bytes as Qt qCompress (4-byte big-endian length + zlib stream)."""
    declared = len(data) if length is None else length
    return struct.pack(">I", declared) + zlib.compress(data)


def make_db(path: Path, build_stamp: str = "2026-04-01", compression: str = "qCompress", extra_rows=(), schema: str = SCHEMA) -> Path:
    """Build a small synthetic LTspiceLib.db file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(schema)
        if "meta" in schema:
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", "6"),
                    ("compression", compression),
                    ("build_stamp", build_stamp),
                    ("release", "LTspice 26.2.1"),
                ],
            )
        base_nodes = [
            (1, None, "lib", 1, 0, 0, "", None, 0, 0),
            (2, None, "examples", 1, 0, 0, "", None, 0, 0),
            (3, None, "reference", 1, 0, 0, "", None, 0, 0),
            (4, None, "ChangeLog.txt", 0, 5, 0, "", qcompress(b"notes"), 0, 0),
            (5, 2, "demo.asc", 0, 4, 0, "", qcompress(b"demo"), 0, 0),
            (6, 3, "ref.txt", 0, 3, 0, "", qcompress(b"ref"), 0, 0),
            (10, 1, "cmp", 1, 0, 0, "", None, 0, 0),
            (11, 1, "sub", 1, 0, 0, "", None, 0, 0),
            (12, 1, "sym", 1, 0, 0, "", None, 0, 0),
            (13, 12, "PowerProducts", 1, 0, 0, "", None, 0, 0),
            (14, 11, "Contrib", 1, 0, 0, "", None, 0, 0),
            (20, 10, "standard.dio", 0, len(b".model DD D(Is=1e-14)\n"), 0, "", qcompress(b".model DD D(Is=1e-14)\n"), 0, 0),
            (21, 11, "testamp.lib", 0, len(AMP_TEXT.encode()), 0, "", qcompress(AMP_TEXT.encode()), 0, 0),
            (22, 12, "TESTAMP.asy", 0, len(AMP_ASY.encode()), 0, "", qcompress(AMP_ASY.encode()), 0, 0),
            (23, 13, "pwr.asy", 0, 3, 0, "", qcompress(b"pwr"), 0, 0),
            (24, 14, "contrib.lib", 0, 4, 0, "", qcompress(b"cont"), 0, 0),
        ]
        conn.executemany(
            "INSERT INTO nodes (id, parent_id, name, is_directory, size, crc, created_at, bin, Remove, min_ltspice) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            base_nodes + list(extra_rows),
        )
        conn.commit()
    finally:
        conn.close()
    return path


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = self.root / "cache"

    def test_normal_tree_skips_examples_and_reference(self):
        db = make_db(self.root / database.DB_NAME)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped, info.removed, info.reason, info.cached), (5, 0, 0, "", False))
        out = info.folder
        self.assertTrue((out / "cmp" / "standard.dio").is_file())
        self.assertEqual((out / "sub" / "testamp.lib").read_text("utf-8"), AMP_TEXT)
        self.assertEqual((out / "sym" / "TESTAMP.asy").read_text("utf-8"), AMP_ASY)
        self.assertTrue((out / "sym" / "PowerProducts" / "pwr.asy").is_file())
        self.assertTrue((out / "sub" / "Contrib" / "contrib.lib").is_file())
        self.assertFalse((out / "examples").exists())
        self.assertFalse((out / "reference").exists())
        self.assertFalse((out / "ChangeLog.txt").exists())

    def test_removed_and_min_ltspice(self):
        old_data = b"old version"
        new_data = b"new version 26.2.1"
        extra = [
            (30, 11, "gone.lib", 0, 0, 0, "", None, 1, 0),
            (31, 11, "ver.lib", 0, len(old_data), 0, "", qcompress(old_data), 0, 0),
            (32, 11, "VER.lib", 0, len(new_data), 0, "", qcompress(new_data), 0, 26002001),
            (33, 11, "dropped.lib", 0, 4, 0, "", qcompress(b"drop"), 0, 0),
            (34, 11, "dropped.lib", 0, 0, 0, "", None, 1, 26002001),
            (35, 11, "reborn.lib", 0, 0, 0, "", None, 1, 0),
            (36, 11, "reborn.lib", 0, 6, 0, "", qcompress(b"reborn"), 0, 26002001),
        ]
        db = make_db(self.root / database.DB_NAME, extra_rows=extra)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        out = info.folder
        self.assertEqual((info.skipped, info.removed), (0, 2))
        self.assertFalse((out / "sub" / "gone.lib").exists())
        self.assertFalse((out / "sub" / "dropped.lib").exists())
        self.assertEqual((out / "sub" / "VER.lib").read_bytes(), new_data)
        self.assertEqual((out / "sub" / "reborn.lib").read_bytes(), b"reborn")

    def test_bad_names_skipped_and_counted(self):
        bad_names = [
            "a/b.lib",
            "a\\b.lib",
            "c:evil.lib",
            "..secret.lib",
            "bad\x01name.lib",
            "CON",
            "nul.lib",
            "COM1.asy",
            "lpt9.sub",
            "trailing.",
            "space ",
        ]
        extra = [(100 + i, 11, name, 0, 2, 0, "", qcompress(b"ok"), 0, 0) for i, name in enumerate(bad_names)]
        db = make_db(self.root / database.DB_NAME, extra_rows=extra)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped), (5, len(bad_names)))
        self.assertFalse((self.cache / "evil.lib").exists())

    def test_bad_blobs_wrong_length_zip_bomb_and_corrupt_zlib(self):
        bomb_stream = struct.pack(">I", 10) + zlib.compress(b"A" * 200)
        extra = [
            (40, 11, "hdr_wrong.lib", 0, 5, 0, "", qcompress(b"hello", length=99), 0, 0),
            (41, 11, "col_wrong.lib", 0, 99, 0, "", qcompress(b"hello"), 0, 0),
            (42, 11, "bomb_hdr.lib", 0, database.MAX_FILE + 1, 0, "", struct.pack(">I", database.MAX_FILE + 1) + zlib.compress(b"x"), 0, 0),
            (43, 11, "bomb_stream.lib", 0, 10, 0, "", bomb_stream, 0, 0),
            (44, 11, "corrupt.lib", 0, 5, 0, "", struct.pack(">I", 5) + b"not-valid-zlib-data", 0, 0),
            (45, 11, "short_blob.lib", 0, 0, 0, "", b"\x00\x01", 0, 0),
            (46, 11, "null_blob.lib", 0, 0, 0, "", None, 0, 0),
        ]
        db = make_db(self.root / database.DB_NAME, extra_rows=extra)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped), (5, len(extra)))
        for _, _, name, *_ in extra:
            self.assertFalse((info.folder / "sub" / name).exists())

    def test_unknown_compression_skips_files_without_crash(self):
        db = make_db(self.root / database.DB_NAME, compression="lz4")
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped), (0, 5))
        self.assertIn("lz4", info.reason)

    def test_missing_table_or_column_returns_none(self):
        empty_db = self.root / "empty.db"
        conn = sqlite3.connect(str(empty_db))
        conn.execute("CREATE TABLE other (x INTEGER)")
        conn.commit()
        conn.close()
        self.assertIsNone(database.unpack(empty_db, self.cache))
        info = database.last_info(empty_db)
        self.assertIsNotNone(info)
        self.assertIn("nodes", info.reason)

        bad_col_db = self.root / "badcol.db"
        conn = sqlite3.connect(str(bad_col_db))
        conn.executescript("CREATE TABLE nodes (id INTEGER PRIMARY KEY, name TEXT); CREATE TABLE meta (key TEXT, value TEXT);")
        conn.commit()
        conn.close()
        self.assertIsNone(database.unpack(bad_col_db, self.cache))
        self.assertIn("missing columns", database.last_info(bad_col_db).reason)

    def test_cycle_in_parent_id_does_not_hang(self):
        db = self.root / "cycle.db"
        # Omit PRIMARY KEY so a synthetic cycle referencing an existing node id can be stored.
        cycle_schema = """
        CREATE TABLE nodes (
            id INTEGER,
            parent_id INTEGER,
            name TEXT COLLATE NOCASE,
            is_directory INTEGER,
            size INTEGER,
            crc INTEGER,
            created_at TEXT,
            bin BLOB,
            Remove INTEGER,
            min_ltspice INTEGER
        );
        CREATE TABLE meta (key TEXT, value TEXT);
        """
        extra = [
            (1, 10, "loop_self", 1, 0, 0, "", None, 0, 0),
            (12, 13, "loop_back", 1, 0, 0, "", None, 0, 0),
        ]
        make_db(db, extra_rows=extra, schema=cycle_schema)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertGreaterEqual(info.skipped, 1)

    def test_special_path_characters_and_zh_tw(self):
        name = "測試 資料夾 #1 %20" if os.name == "nt" else "測試 資料夾 #1 %20 ?x"
        folder = self.root / name
        db = make_db(folder / database.DB_NAME)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped), (5, 0))
        self.assertTrue((info.folder / "sub" / "testamp.lib").is_file())
        # Verify URI quoting of '?' explicitly even on Windows where '?' is forbidden in file names.
        uri = Path("/tmp/測試 #1 %20 ?x/LTspiceLib.db").as_uri() if os.name != "nt" else (self.root / "測試 #1 %20 ?x" / database.DB_NAME).resolve().as_uri()
        self.assertIn("%23", uri)
        self.assertIn("%25", uri)
        self.assertIn("%3F", uri)
        self.assertIn("%20", uri)

    def test_second_call_reuses_cache_and_change_makes_new_folder(self):
        db = make_db(self.root / database.DB_NAME, build_stamp="2026-04-01")
        first = database.unpack_info(db, self.cache)
        second = database.unpack_info(db, self.cache)
        self.assertEqual(first.folder, second.folder)
        self.assertFalse(first.cached)
        self.assertTrue(second.cached)
        self.assertEqual(second.files, 5)

        time.sleep(0.02)
        make_db(db, build_stamp="2026-05-01", extra_rows=[(50, 11, "extra.lib", 0, 3, 0, "", qcompress(b"new"), 0, 0)])
        third = database.unpack_info(db, self.cache)
        self.assertIsNotNone(third.folder)
        self.assertNotEqual(first.folder, third.folder)
        self.assertTrue(first.folder.exists())
        self.assertTrue(third.folder.exists())
        self.assertEqual(third.files, 6)

    def test_folder_without_a_good_marker_is_made_again(self):
        db = make_db(self.root / database.DB_NAME)
        first = database.unpack_info(db, self.cache)
        (first.folder / database.MARKER_NAME).write_text("{", encoding="utf-8")
        (first.folder / "sub" / "testamp.lib").unlink()
        again = database.unpack_info(db, self.cache)
        self.assertEqual((again.folder, again.cached, again.files, again.reason), (first.folder, False, 5, ""))
        self.assertTrue((again.folder / "sub" / "testamp.lib").is_file())
        self.assertEqual([p.name for p in self.cache.iterdir()], [first.folder.name])

    def test_two_threads_at_once(self):
        db = make_db(self.root / database.DB_NAME)
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def worker():
            try:
                barrier.wait(timeout=5)
                results.append(database.unpack_info(db, self.cache))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertIsNotNone(results[0].folder)
        self.assertEqual(results[0].folder, results[1].folder)
        self.assertEqual(results[0].files, 5)
        self.assertEqual(results[1].files, 5)

    def test_find_ltspice_with_env_and_extract_model(self):
        db = make_db(self.root / database.DB_NAME)
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(db), "KISPICE_CACHE": str(self.cache)}):
            folders = library.find_ltspice()
            self.assertEqual(len(folders), 1)
            info = library.database_info()
            self.assertIsNotNone(info)
            self.assertEqual(info.folder, folders[0])
            self.assertEqual(info.files, 5)

            lt = LtspiceLibrary()
            found = lt.find("TESTAMP")
            self.assertEqual((found.name, found.pins, found.problem), ("TESTAMP", ["IN+", "IN-", "OUT"], ""))
            lib_file = library.load(folders[0] / "sub" / "testamp.lib")
            extracted = library.extract("testamp", [lib_file], [folders[0] / "sub"])
            self.assertEqual([d.name.lower() for d in extracted.defs], ["testamp"])
            self.assertEqual(extracted.missing, [])

        # Also accept a folder that contains LTspiceLib.db
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(self.root), "KISPICE_CACHE": str(self.cache)}):
            folders = library.find_ltspice()
            self.assertEqual(len(folders), 1)
            self.assertTrue((folders[0] / "sub" / "testamp.lib").is_file())

    def test_missing_sqlite3_and_doctor_row(self):
        db = make_db(self.root / database.DB_NAME)
        with mock.patch.object(database, "_import_sqlite", side_effect=RuntimeError("This Python build has no sqlite3 module")):
            info = database.unpack_info(db, self.cache)
            self.assertIsNone(info.folder)
            self.assertIn("sqlite3", info.reason)

        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(db), "KISPICE_CACHE": str(self.cache)}):
            library.find_ltspice()
            ok, text = cli_main._ltspice_doctor_row(True, str(self.cache))
            self.assertTrue(ok)
            self.assertIn(str(db), text)
            self.assertIn("5 files, 0 skipped", text)

        bad_db = self.root / "bad.db"
        bad_db.write_text("not a sqlite db", encoding="utf-8")
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(bad_db), "KISPICE_CACHE": str(self.cache)}):
            self.assertEqual(library.find_ltspice(), [])
            ok, text = cli_main._ltspice_doctor_row(None, "not found (optional). Set KISPICE_LTSPICE to its lib folder.")
            self.assertFalse(ok)
            self.assertIn(str(bad_db), text)

        with mock.patch.object(library, "_last_database", None):
            ok, text = cli_main._ltspice_doctor_row(None, "not found (optional). Set KISPICE_LTSPICE to its lib folder or LTspiceLib.db.")
            self.assertIsNone(ok)
            self.assertIn("LTspiceLib.db", text)

    def test_readonly_falls_back_to_immutable(self):
        db = make_db(self.root / database.DB_NAME)
        calls = []
        real_connect = sqlite3.connect

        def fake_connect(target, *args, **kwargs):
            calls.append(target)
            if "immutable=1" not in str(target):
                raise sqlite3.OperationalError("attempt to write a readonly database")
            return real_connect(target, *args, **kwargs)

        with mock.patch("sqlite3.connect", side_effect=fake_connect):
            info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual(info.files, 5)
        self.assertTrue(any("mode=ro" in c and "immutable=1" not in c for c in calls))
        self.assertTrue(any("immutable=1" in c for c in calls))

    def test_windows_database_order(self):
        local = self.root / "local"
        prog = self.root / "prog"
        user_db = make_db(local / "LTspice" / database.DB_NAME)
        inst_db = make_db(local / "Programs" / "ADI" / "LTspice" / database.DB_NAME)
        pf_db = make_db(prog / "ADI" / "LTspice" / database.DB_NAME)
        with mock.patch.object(sys, "platform", "win32"), mock.patch.dict(
            os.environ, {"LOCALAPPDATA": str(local), "ProgramFiles": str(prog)}, clear=False
        ):
            self.assertEqual(database.find_databases(), [user_db, inst_db, pf_db])

    def test_f1_locked_db_does_not_use_immutable(self):
        db = make_db(self.root / database.DB_NAME)
        writer = sqlite3.connect(str(db), isolation_level=None)
        try:
            writer.execute("PRAGMA cache_size = 1")
            writer.execute("BEGIN EXCLUSIVE")
            writer.execute("UPDATE nodes SET name = 'dirty.lib' WHERE id = 21")
            info = database.unpack_info(db, self.cache)
            self.assertIsNone(info.folder)
            self.assertIn("writing its library", info.reason)
            writer.execute("ROLLBACK")
        finally:
            writer.close()

        # Non-empty -journal file blocks immutable=1 even if mode=ro fails with readonly error.
        journal = Path(str(db) + "-journal")
        journal.write_bytes(b"journal-data")
        try:
            with mock.patch("sqlite3.connect", side_effect=sqlite3.OperationalError("attempt to write a readonly database")) as conn_mock:
                info = database.unpack_info(db, self.cache)
            self.assertIsNone(info.folder)
            self.assertIn("writing its library", info.reason)
            self.assertEqual(conn_mock.call_count, 1)
        finally:
            journal.unlink()

    def test_f2_cleanup_keeps_other_and_recent_deletes_14d_and_reunpacks(self):
        import shutil

        db_a = make_db(self.root / "a.db", build_stamp="stamp-a")
        db_b = make_db(self.root / "b.db", build_stamp="stamp-b")
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": os.pathsep.join([str(db_a), str(db_b)]), "KISPICE_CACHE": str(self.cache)}):
            folders = library.find_ltspice()
            self.assertEqual(len(folders), 2)
            self.assertTrue(folders[0].is_dir())
            self.assertTrue(folders[1].is_dir())

        # Create a stale folder not in _active_folders whose marker is 15 days old.
        stale = self.cache / "ltspice-lib-stale-000000000000"
        stale.mkdir(parents=True)
        marker = stale / database.MARKER_NAME
        marker.write_text("{}", encoding="utf-8")
        old_time = time.time() - (15 * 86400)
        os.utime(marker, (old_time, old_time))

        db_c = make_db(self.root / "c.db", build_stamp="stamp-c")
        database.unpack_info(db_c, self.cache)
        self.assertFalse(stale.exists())
        self.assertTrue(folders[0].is_dir())
        self.assertTrue(folders[1].is_dir())

        # Deleting a held folder causes LtspiceLibrary.find() to unpack it again.
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(db_a), "KISPICE_CACHE": str(self.cache)}):
            lt = LtspiceLibrary()
            first_folder = lt.folder
            self.assertIsNotNone(first_folder)
            shutil.rmtree(first_folder)
            self.assertFalse(first_folder.exists())
            found = lt.find("TESTAMP")
            self.assertEqual(found.name, "TESTAMP")
            self.assertTrue(first_folder.is_dir())

    def test_f3_bad_win_chars_and_marker_name_skipped(self):
        extra = [
            (100, 11, "a?.lib", 0, 2, 0, "", qcompress(b"ok"), 0, 0),
            (101, 11, "a*.lib", 0, 2, 0, "", qcompress(b"ok"), 0, 0),
            (102, 11, "a<.lib", 0, 2, 0, "", qcompress(b"ok"), 0, 0),
            (103, 1, database.MARKER_NAME, 1, 0, 0, "", None, 0, 0),
        ]
        db = make_db(self.root / database.DB_NAME, extra_rows=extra)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped), (5, 4))

        real_write_bytes = Path.write_bytes

        def flaky_write(self_path, data):
            if self_path.name == "contrib.lib":
                raise OSError(22, "Invalid argument")
            return real_write_bytes(self_path, data)

        db2 = make_db(self.root / "flaky.db", build_stamp="flaky")
        with mock.patch.object(Path, "write_bytes", flaky_write):
            info2 = database.unpack_info(db2, self.cache)
        self.assertIsNotNone(info2.folder)
        self.assertEqual((info2.files, info2.skipped), (4, 1))

    def test_f3_name_that_is_not_utf8_does_not_stop_the_others(self):
        db = make_db(self.root / database.DB_NAME, extra_rows=[(100, 11, "bad.lib", 0, 2, 0, "", qcompress(b"ok"), 0, 0)])
        conn = sqlite3.connect(str(db))
        conn.execute("UPDATE nodes SET name = CAST(x'ff80' AS TEXT) WHERE id = 100")
        conn.commit()
        conn.close()
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual((info.files, info.skipped), (6, 0))

    def test_f4_damaged_values_do_not_raise(self):
        extra = [
            (200, 11, "inf_ver.lib", 0, 2, 0, "", qcompress(b"ok"), 0, 9e999),
            (201, 11, "inf_size.lib", 0, 9e999, 0, "", qcompress(b"ok"), 0, 0),
        ]
        db = make_db(self.root / database.DB_NAME, extra_rows=extra)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual(info.files, 6)  # inf_ver.lib unpacked, inf_size.lib skipped
        self.assertEqual(info.skipped, 1)

        with mock.patch.object(database, "_read_meta", side_effect=sqlite3.OperationalError("Could not decode to UTF-8")):
            info_err = database.unpack_info(db, self.cache)
        self.assertIsNone(info_err.folder)
        self.assertIn("Cannot read database", info_err.reason)

    def test_a_name_that_sqlite_cannot_decode_gives_a_reason(self):
        db = make_db(self.root / database.DB_NAME)
        raw = db.read_bytes()
        at = raw.index(b"min_ltspice")  # the name of a column in the schema
        db.write_bytes(raw[:at] + b"\x93" + raw[at + 1:])
        info = database.unpack_info(db, self.cache)
        self.assertIsNone(info.folder)
        self.assertRegex(info.reason, "Cannot (read|open) database")
        fault = UnicodeDecodeError("utf-8", b"\x93", 0, 1, "invalid start byte")
        db = make_db(self.root / "good.db")
        for name in ("_connect_readonly", "_check_schema", "_extract_tree"):
            with self.subTest(name), mock.patch.object(database, name, side_effect=fault):
                self.assertRegex(database.unpack_info(db, self.cache).reason, "Cannot (read|open) database")

    def test_a_huge_number_or_a_long_name_does_not_stop_the_start(self):
        extra = [
            ("9" * 50, 11, "huge_id.lib", 0, 2, 0, "", qcompress(b"ok"), 0, 0),
            (301, 11, "n" * 100000, 0, 2, 0, "", qcompress(b"ok"), 0, 0),
            (302, 11, "CON .lib", 0, 2, 0, "", qcompress(b"ok"), 0, 0),
        ]
        schema = SCHEMA.replace("id INTEGER PRIMARY KEY", "id")  # this column takes the text of the first row
        info = database.unpack_info(make_db(self.root / database.DB_NAME, extra_rows=extra, schema=schema), self.cache)
        self.assertIsNotNone(info.folder, info.reason)
        self.assertEqual((info.files, info.skipped), (5, 3))
        self.assertTrue((info.folder / "sub" / "testamp.lib").is_file())

    def test_f5_cleanup_deletes_stale_tmp_folders(self):
        old_tmp = self.cache / (database.TEMP_PREFIX + "old")
        new_tmp = self.cache / (database.TEMP_PREFIX + "new")
        old_tmp.mkdir(parents=True)
        new_tmp.mkdir(parents=True)
        old_time = time.time() - (2 * 86400)
        os.utime(old_tmp, (old_time, old_time))

        db = make_db(self.root / database.DB_NAME)
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertFalse(old_tmp.exists())
        self.assertTrue(new_tmp.exists())

    def test_f6_meta_length_and_row_limits(self):
        db = make_db(self.root / database.DB_NAME)
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("UPDATE meta SET value = ? WHERE key = 'release'", ("x" * 2000,))
            conn.commit()
        finally:
            conn.close()
        info = database.unpack_info(db, self.cache)
        self.assertIsNotNone(info.folder)
        self.assertEqual(info.release, "")

        # Oversized blob with size=0 is rejected before reading bin.
        db_big = make_db(self.root / "big.db", build_stamp="big", extra_rows=[(300, 11, "huge.lib", 0, 0, 0, "", b"\x00" * 4096, 0, 0)])
        info_big = database.unpack_info(db_big, self.cache)
        self.assertIsNotNone(info_big.folder)
        self.assertEqual((info_big.files, info_big.skipped), (5, 1))

        # Row limits cap files and folders.
        with mock.patch.object(database, "MAX_FILE_ROWS", 2):
            db_lim = make_db(self.root / "lim.db", build_stamp="lim")
            info_lim = database.unpack_info(db_lim, self.cache)
        self.assertIsNotNone(info_lim.folder)
        self.assertGreater(info_lim.skipped, 0)

    def test_a1_path_does_not_unpack_and_folder_lock(self):
        db = make_db(self.root / database.DB_NAME)
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(db), "KISPICE_CACHE": str(self.cache)}):
            lt = LtspiceLibrary()
            with mock.patch.object(database, "unpack_info") as unpack_mock:
                self.assertEqual(lt.path, db)
                unpack_mock.assert_not_called()

            calls = []
            real_find = library.find_ltspice

            def slow_find():
                calls.append(1)
                time.sleep(0.05)
                return real_find()

            with mock.patch.object(library, "find_ltspice", side_effect=slow_find):
                barrier = threading.Barrier(2)
                out = []

                def work():
                    barrier.wait(timeout=5)
                    out.append(lt.folder)

                t1 = threading.Thread(target=work)
                t2 = threading.Thread(target=work)
                t1.start()
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(out), 2)
            self.assertEqual(out[0], out[1])

    def test_a2_zero_files_tries_next_database(self):
        bad_db = make_db(self.root / "zstd.db", build_stamp="zstd", compression="zstd")
        good_db = make_db(self.root / "good.db", build_stamp="good")
        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(bad_db), "KISPICE_CACHE": str(self.cache)}):
            self.assertEqual(library.find_ltspice(), [])
            info = library.database_info()
            self.assertIsNotNone(info)
            self.assertIsNone(info.folder)
            self.assertIn("zstd", info.reason)

        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": os.pathsep.join([str(bad_db), str(good_db)]), "KISPICE_CACHE": str(self.cache)}):
            folders = library.find_ltspice()
            self.assertEqual(len(folders), 1)
            self.assertEqual(library.database_info().files, 5)

    def test_a3_single_not_found_constant(self):
        from kispice.parts.attach import LTSPICE_NOT_FOUND

        self.assertIn("LTspiceLib.db", LTSPICE_NOT_FOUND)
        lt = LtspiceLibrary()
        with mock.patch.object(library, "find_ltspice", return_value=[]), mock.patch.object(library, "_last_database", None):
            with self.assertRaises(LookupError) as ctx:
                lt.find("ANY")
        self.assertEqual(str(ctx.exception), LTSPICE_NOT_FOUND)

    def test_a_database_that_was_busy_is_read_again(self):
        """LTspice writes its library during the first search. A later search finds it, and the message tells why the first one did not."""
        db = make_db(self.root / database.DB_NAME)
        busy = database.DatabaseInfo(db=db, reason="LTspice is writing its library. Try again later.")
        real, answers = database.unpack_info, [busy]

        def unpack(*args, **kwargs):
            return answers.pop() if answers else real(*args, **kwargs)

        with mock.patch.dict(os.environ, {"KISPICE_LTSPICE": str(db), "KISPICE_CACHE": str(self.cache)}), \
                mock.patch.object(database, "unpack_info", side_effect=unpack) as calls:
            lt = LtspiceLibrary()
            self.assertIsNone(lt.symbol("any"))
            with self.assertRaises(LookupError) as ctx:
                lt.find("ANY")
            self.assertIn("cannot read the LTspice library. LTspice is writing its library", str(ctx.exception))
            self.assertEqual(calls.call_count, 1)  # not once for each part of a board
            lt._retry_at = 0.0  # the wait is over
            self.assertIsNotNone(lt.folder)
            self.assertIsNotNone(lt.index())
            self.assertIsNone(lt.symbol("no such symbol"))
            self.assertTrue(lt._symbols)  # the empty answer of the first search did not stay

    def test_the_path_does_not_wait_for_an_unpack(self):
        """state() of a session reads the path while it holds the lock of the project."""
        lt = LtspiceLibrary()
        started, done = threading.Event(), threading.Event()

        def slow():
            started.set()
            done.wait(10)
            return []

        with mock.patch.object(library, "find_ltspice", side_effect=slow), mock.patch.object(library, "find_ltspice_path", return_value=self.root):
            unpack = threading.Thread(target=lambda: lt.folder)
            unpack.start()
            self.assertTrue(started.wait(5))
            got = []
            reader = threading.Thread(target=lambda: got.append(lt.path))
            reader.start()
            reader.join(5)
            alive = reader.is_alive()
            done.set()
            unpack.join(5)
            reader.join(5)
        self.assertFalse(alive, "path waited for the unpack")
        self.assertEqual(got, [self.root])


if __name__ == "__main__":
    unittest.main()
