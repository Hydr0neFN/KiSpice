"""Tests for kispice.remove, kispice uninstall, projects.json and helper isolation."""

from __future__ import annotations

import contextlib
import http.client
import io
import itertools
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from kispice import __main__ as cli
from kispice import kicad, remove
from kispice.kicad import cli as kicad_cli
from kispice.server import Server
from kispice.session import _remember_project

OTHER_ID = "com.example.other"
OTHER_CID = "com_example_other"


def _snapshot(root: Path) -> dict:
    """Return {posix_relpath: bytes or 'DIR' or ('LINK', target)} for everything under root."""
    out = {}
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        dirnames.sort()
        filenames.sort()
        base = Path(dirpath)
        for name in dirnames:
            p = base / name
            rel = p.relative_to(root).as_posix()
            if os.path.islink(str(p)):
                out[rel] = ("LINK", os.readlink(str(p)))
            else:
                out[rel] = "DIR"
        for name in filenames:
            p = base / name
            rel = p.relative_to(root).as_posix()
            if os.path.islink(str(p)):
                out[rel] = ("LINK", os.readlink(str(p)))
            else:
                out[rel] = p.read_bytes()
    return out


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        with open(str(path), "w", encoding="utf-8", newline="") as out:
            out.write(data)
    return path


def _make_install(base: Path, platform: str, *, trailing_nl: bool = True, proj_name: str = "My Board 中文", use_models: bool = False) -> dict:
    """Build a full mock KiSpice + other-plugin installation for platform inside base."""
    home = base / "home"
    temp_dir = base / "tmp"
    home.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)
    env: dict = {}
    if platform == "win32":
        env["LOCALAPPDATA"] = str(base / "localappdata")
        env["APPDATA"] = str(base / "appdata")
    elif platform == "linux":
        env["XDG_CACHE_HOME"] = str(home / ".cache")
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["XDG_DATA_HOME"] = str(home / ".local" / "share")

    cache = remove.cache_folder(env, platform, home)
    c_base = remove.config_base(env, platform, home)
    e_base = remove.env_base(env, platform, home)
    d_base = remove.documents_base(env, platform, home)

    # Known cache entries + foreign file
    for d in ("exports/My_Board-0123456789ab/netlist", "runs/session-abc1_234/op.raw", "open/0123456789abcdef.json", "fits/" + "a" * 64 + ".json",
              "empty/b3v33check.log", "empty/b3v3_1check.log", "empty/bsim4v5.out", "ltspice-lib-0123456789ab/item.txt", "ltspice-lib.tmp-abcd_123/item.txt"):
        _write(cache / d, b"kispice")
    for f in ("ltspice-index.json", "ltspice-index.json.part", "plugin.log", "problem.html"):
        _write(cache / f, b"kispice")
    foreign = _write(cache / "my notes.txt", b"keep me")

    # Temp dirs: ours and unrelated
    our_temp = temp_dir / "kispice-abc12345"
    _write(our_temp / "data.bin", b"temp")
    other_temp = temp_dir / "other-tool-123"
    _write(other_temp / "y.txt", b"keep")

    # Two KiCad versions: 9.0 and 10.0
    for ver in ("9.0", "10.0"):
        _write(e_base / ver / "python-environments" / remove.ID / "pyvenv.cfg", b"home = /usr/bin\n")
        _write(e_base / ver / "python-environments" / OTHER_ID / "pyvenv.cfg", b"other")
        plug_dir = d_base / ver / "3rdparty" / "plugins" / remove.CID
        _write(plug_dir / "open_kispice.py", b"# plugin")
        _write(d_base / ver / "3rdparty" / "plugins" / OTHER_CID / "other.py", b"# other")
        _write(d_base / ver / "3rdparty" / "resources" / remove.CID / "icon.png", b"png")
        _write(d_base / ver / "3rdparty" / "resources" / remove.ID / "icon2.png", b"png2")
        _write(d_base / ver / "3rdparty" / "resources" / OTHER_CID / "other.png", b"other")

        ip_data = {
            "packages": [
                {"package": {"identifier": OTHER_ID, "name": "Other"}},
                {"package": {"identifier": remove.ID, "name": "KiSpice", "title": "中文"}},
            ]
        }
        ip_text = json.dumps(ip_data, indent=4, sort_keys=True, ensure_ascii=False) + ("\n" if trailing_nl else "")
        _write(c_base / ver / "installed_packages.json", ip_text)

        kc_raw = (
            '{\r\n'
            '  "other":  [1,  2, 3],\r\n'
            '  "system": {\r\n'
            '    "working_dir": ' + json.dumps(str(plug_dir)) + ',\r\n'
            '    "language": "zh_TW"\r\n'
            '  },\r\n'
            '  "tail": "\\u4e2d"\r\n'
            '}'
        )
        _write(c_base / ver / "kicad_common.json", kc_raw)

    # Project with spaces & unicode
    proj_dir = home / "Projects" / proj_name
    sch = proj_dir / (proj_name + ".kicad_sch")
    sch_text = '(kicad_sch (symbol (lib_id "KiSpice:OPAMP")))\n' if use_models else '(kicad_sch (symbol (lib_id "Device:R")))\n'
    _write(sch, sch_text)
    _write(proj_dir / (proj_name + ".kicad_pro"), "{}\n")
    bench = _write(proj_dir / (proj_name + ".kispice.json"), '{"bench": 1}\n')
    backups = _write(proj_dir / "kispice-backups" / "20261227" / "old.kicad_sch", b"bak")
    models = _write(proj_dir / "kispice-models" / "part.lib", b".model X D\n")
    sym = _write(proj_dir / "kispice.kicad_sym", b"(kicad_symbol_lib)\n")
    table = _write(
        proj_dir / "sym-lib-table",
        '(sym_lib_table\n'
        '  (version 7)\n'
        '  (lib (name "UserLib")(type "KiCad")(uri "${KIPRJMOD}/user.kicad_sym")(options "")(descr ""))\n'
        '  (lib (name "KiSpice")(type "KiCad")(uri "${KIPRJMOD}/kispice.kicad_sym")(options "")(descr "Parts with simulation models, made by KiSpice"))\n'
        ')\n',
    )
    _write(cache / "projects.json", json.dumps([str(sch)], ensure_ascii=False))

    return {
        "base": base,
        "env": env,
        "platform": platform,
        "home": home,
        "temp_dir": temp_dir,
        "cache": cache,
        "c_base": c_base,
        "e_base": e_base,
        "d_base": d_base,
        "foreign": foreign,
        "our_temp": our_temp,
        "other_temp": other_temp,
        "proj_dir": proj_dir,
        "sch": sch,
        "bench": bench,
        "backups": backups,
        "models": models,
        "sym": sym,
        "table": table,
    }


class RemoveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kispice-rmtest-")).resolve()  # CI on Windows and macOS has a short name or a link in it
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def test_full_install_each_platform_keeps_user_and_foreign_files(self) -> None:
        for plat in ("linux", "darwin", "win32"):
            with self.subTest(platform=plat):
                info = _make_install(self.tmp / plat, plat, trailing_nl=(plat != "darwin"))
                before = _snapshot(info["base"])
                p = remove.plan(env=info["env"], platform=plat, home=info["home"], temp_dir=info["temp_dir"])
                self.assertTrue(p["has_plugin"])
                planned_remove = {Path(it["path"]).relative_to(info["base"]).as_posix() for it in p["remove"]}

                with mock.patch.object(remove, "is_kicad_running", return_value=False):
                    res = remove.execute(
                        env=info["env"],
                        platform=plat,
                        home=info["home"],
                        temp_dir=info["temp_dir"],
                        quit_servers=False,
                    )
                self.assertEqual(res["failed"], [])
                self.assertEqual(res["change_failed"], [])

                after = _snapshot(info["base"])
                gone = set(before.keys()) - set(after.keys())
                # Every deleted path must be either in planned_remove or inside a planned_remove dir.
                for g in gone:
                    self.assertTrue(
                        any(g == pr or g.startswith(pr + "/") for pr in planned_remove),
                        "Unexpected deletion on %s: %s" % (plat, g),
                    )
                # Nothing unexpected added.
                self.assertEqual(set(after.keys()) - set(before.keys()), set())

                # Changed files: installed_packages.json and kicad_common.json
                for ver in ("9.0", "10.0"):
                    ip_path = info["c_base"] / ver / "installed_packages.json"
                    expected_ip = (
                        json.dumps({"packages": [{"package": {"identifier": OTHER_ID, "name": "Other"}}]}, indent=4, sort_keys=True, ensure_ascii=False)
                        + ("\n" if plat != "darwin" else "")
                    ).encode("utf-8")
                    self.assertEqual(ip_path.read_bytes(), expected_ip)

                    kc_rel = (info["c_base"] / ver / "kicad_common.json").relative_to(info["base"]).as_posix()
                    plug_str = json.dumps(str(info["d_base"] / ver / "3rdparty" / "plugins" / remove.CID)).encode("utf-8")
                    self.assertEqual(after[kc_rel], before[kc_rel].replace(plug_str, b'""'))

                # Foreign cache file, other plugin, other temp, and all project files stay intact.
                for keep in (info["foreign"], info["other_temp"] / "y.txt", info["bench"], info["backups"], info["models"], info["sym"], info["table"]):
                    rel = keep.relative_to(info["base"]).as_posix()
                    self.assertEqual(after[rel], before[rel])

                # Second run finds nothing and exits cleanly.
                with mock.patch.object(remove, "is_kicad_running", return_value=False):
                    p2 = remove.plan(env=info["env"], platform=plat, home=info["home"], temp_dir=info["temp_dir"])
                self.assertEqual(p2["change"], [])
                self.assertEqual(p2["remove"], [])
                self.assertFalse(p2["has_plugin"])
                res2 = remove.execute(env=info["env"], platform=plat, home=info["home"], temp_dir=info["temp_dir"], quit_servers=False)
                self.assertEqual((res2["failed"], res2["change_failed"]), ([], []))

    def test_delete_groups_individually(self) -> None:
        info = _make_install(self.tmp / "groups", "linux", use_models=False)
        # First delete bench only
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], delete=["bench"], projects=[info["sch"]], quit_servers=False)
        self.assertEqual((res["failed"], res["change_failed"]), ([], []))
        self.assertFalse(info["bench"].exists())
        self.assertTrue(info["backups"].exists())
        self.assertTrue(info["models"].exists())
        self.assertTrue(info["sym"].exists())

        # Then delete backups only
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], delete=["backups"], projects=[info["sch"]], quit_servers=False)
        self.assertEqual((res["failed"], res["change_failed"]), ([], []))
        self.assertFalse(info["backups"].parent.parent.exists())
        self.assertTrue(info["models"].exists())

        # Then delete models (unused by schematic)
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], delete=["models"], projects=[info["sch"]], quit_servers=False)
        self.assertEqual((res["failed"], res["change_failed"]), ([], []))
        self.assertFalse(info["models"].parent.exists())
        self.assertFalse(info["sym"].exists())
        table_text = info["table"].read_text(encoding="utf-8")
        self.assertIn("UserLib", table_text)
        self.assertNotIn("KiSpice", table_text)

    def test_models_refused_when_schematic_uses_them(self) -> None:
        info = _make_install(self.tmp / "refuse", "linux", use_models=True)
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            p = remove.plan(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], delete=["models"])
            self.assertTrue(p["projects"][0]["groups"]["models"]["refused"])
            self.assertFalse(p["projects"][0]["groups"]["models"]["selected"])
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], delete=["models"], quit_servers=False)
        self.assertEqual((res["failed"], res["change_failed"]), ([], []))
        self.assertTrue(info["models"].exists())
        self.assertTrue(info["sym"].exists())
        self.assertIn("KiSpice", info["table"].read_text(encoding="utf-8"))

    def test_symlinks_are_unlinked_without_touching_target(self) -> None:
        base = self.tmp / "links"
        home = base / "home"
        temp_dir = base / "tmp"
        target_dir = base / "real_target"
        target_file = _write(target_dir / "precious.txt", b"do not delete")
        env = {"XDG_CACHE_HOME": str(home / ".cache"), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".local" / "share")}
        cache = remove.cache_folder(env, "linux", home)
        cache.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)
        link_path = cache / "exports"
        try:
            os.symlink(str(target_dir), str(link_path), target_is_directory=True)
        except OSError:
            self.skipTest("creating symbolic links is not permitted here")
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            res = remove.execute(env=env, platform="linux", home=home, temp_dir=temp_dir, quit_servers=False)
        self.assertEqual(res["failed"], [])
        self.assertFalse(os.path.lexists(str(link_path)))
        self.assertTrue(target_file.exists())
        self.assertEqual(target_file.read_bytes(), b"do not delete")

    def test_unknown_installed_packages_shape_is_not_modified(self) -> None:
        info = _make_install(self.tmp / "shape", "linux")
        ip_path = info["c_base"] / "10.0" / "installed_packages.json"
        weird = b'{"packages": [], "extra": 1}\n'
        ip_path.write_bytes(weird)
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            p = remove.plan(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"])
            self.assertTrue(any("Plugin and Content Manager" in n for n in p["notes"]))
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], quit_servers=False)
        self.assertEqual(ip_path.read_bytes(), weird)
        self.assertTrue(any(str(ip_path) == it["path"] for it in res["change_failed"]))

    def test_dry_run_changes_nothing(self) -> None:
        info = _make_install(self.tmp / "dry", "linux")
        before = _snapshot(info["base"])
        out = io.StringIO()
        with (
            mock.patch.object(remove, "plan", return_value=remove.plan(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"])),
            contextlib.redirect_stdout(out),
        ):
            code = cli.main(["uninstall", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertIn("Will remove:", out.getvalue())
        self.assertEqual(_snapshot(info["base"]), before)

    def test_read_only_files_are_removed(self) -> None:
        base = self.tmp / "ro"
        home = base / "home"
        temp_dir = base / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        env = {"KISPICE_CACHE": str(base / "cache")}
        ro_file = _write(base / "cache" / "exports" / "Board-0123456789ab" / "locked.txt", b"ro")
        os.chmod(str(ro_file), stat.S_IREAD)
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            res = remove.execute(env=env, platform="linux", home=home, temp_dir=temp_dir, quit_servers=False)
        self.assertEqual(res["failed"], [])
        self.assertFalse(ro_file.exists())

    def test_kicad_running_returns_code_2_and_changes_nothing(self) -> None:
        info = _make_install(self.tmp / "kicad_run", "linux")
        before = _snapshot(info["base"])
        err = io.StringIO()
        with (
            mock.patch.object(remove, "is_kicad_running", return_value=True),
            mock.patch.object(remove, "plan", return_value=remove.plan(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"])),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            code = cli.main(["uninstall", "--yes"])
        self.assertEqual(code, 2)
        self.assertIn("Close KiCad first.", err.getvalue())
        self.assertEqual(_snapshot(info["base"]), before)

    def test_single_file_runs_alone_with_python_isolated(self) -> None:
        work = self.tmp / "alone"
        work.mkdir(parents=True)
        copied = work / "remove.py"
        shutil.copyfile(str(Path(remove.__file__).resolve()), str(copied))
        empty_cache = work / "empty-cache"
        env = dict(os.environ, KISPICE_CACHE=str(empty_cache), KICAD_CONFIG_HOME=str(work / "cfg"), KICAD_CACHE_HOME=str(work / "kcache"), KICAD_DOCUMENTS_HOME=str(work / "docs"))
        done = subprocess.run([sys.executable, "-I", str(copied), "--dry-run"], cwd=str(work), env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Will remove:", done.stdout)

    def test_projects_json_order_dedupe_limit_and_damaged_file(self) -> None:
        cache = self.tmp / "proj_cache"
        cache.mkdir(parents=True)
        with mock.patch.object(kicad, "cache_dir", return_value=cache):
            pfile = cache / "projects.json"
            pfile.write_text("{damaged json", encoding="utf-8")
            p1 = self.tmp / "one.kicad_sch"
            p2 = self.tmp / "two 中文.kicad_sch"
            _remember_project(p1)
            _remember_project(p2)
            _remember_project(p1)
            saved = json.loads(pfile.read_text(encoding="utf-8"))
            self.assertEqual(saved, [str(p1.resolve()), str(p2.resolve())])

            for i in range(210):
                _remember_project(self.tmp / ("p%d.kicad_sch" % i))
            saved = json.loads(pfile.read_text(encoding="utf-8"))
            self.assertEqual(len(saved), 200)
            self.assertEqual(saved[0], str((self.tmp / "p209.kicad_sch").resolve()))

    def test_kicad_cli_passes_cwd(self) -> None:
        k = kicad_cli.KiCad(cli=["kicad-cli"])
        proj = self.tmp / "schdir"
        proj.mkdir()
        root = _write(proj / "a.kicad_sch", "(kicad_sch)\n")
        seen = {}

        def fake_run(cmd, capture_output=True, timeout=120.0, env=None, cwd=None):
            if Path(cmd[0]).name == "locale":
                return subprocess.CompletedProcess(cmd, 0, b"UTF-8\n", b"")
            seen["cmd"] = cmd
            seen["cwd"] = cwd
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text("ok", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with (
            mock.patch.object(kicad, "cache_dir", return_value=self.tmp / "cc"),
            mock.patch.object(kicad_cli, "cache_dir", return_value=self.tmp / "cc"),
            mock.patch.object(kicad_cli.subprocess, "run", side_effect=fake_run),
        ):
            kicad_cli.Exports(root, [root], kicad=k).netlist()
        self.assertEqual(Path(seen["cwd"]), proj.resolve())
        out_arg = seen["cmd"][seen["cmd"].index("-o") + 1]
        self.assertTrue(os.path.isabs(out_arg))
        self.assertTrue(os.path.isabs(seen["cmd"][-1]))

    def test_helper_server_host_check_and_no_script(self) -> None:
        server = remove._HelperServer("tok123")
        server.set_state("Close KiCad", "Save your work and close KiCad. KiSpice removes itself then. Nothing is removed before.", done=False)
        import threading

        t = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
            try:
                conn.request("GET", "/tok123/", headers={"Host": "evil.example"})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 403)

                conn.request("GET", "/tok123/", headers={"Host": "127.0.0.1:%d" % server.port})
                resp = conn.getresponse()
                body = resp.read().decode("utf-8")
                self.assertEqual(resp.status, 200)
                self.assertIn('http-equiv="refresh"', body)
                self.assertNotIn("<script", body.lower())
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()


REPO = Path(__file__).resolve().parents[1]
ENTRY = '(lib (name "KiSpice")(type "KiCad")(uri "${KIPRJMOD}/kispice.kicad_sym")(options "")(descr ""))'
USER = '(lib (name "KiSpice")(type "KiCad")(uri "${KIPRJMOD}/user.kicad_sym")(options "")(descr ""))'


def _link_dir(target: Path, link: Path) -> None:
    """A junction on Windows (no right is needed for it), else a symbolic link."""
    link.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(str(target), str(link), target_is_directory=True)


def _dirs(base: Path) -> dict:
    return {"KISPICE_CACHE": str(base / "cache"), "KICAD_CONFIG_HOME": str(base / "cfg"), "KICAD_CACHE_HOME": str(base / "kcache"), "KICAD_DOCUMENTS_HOME": str(base / "docs")}


def _execute(base: Path, **kwargs) -> dict:
    """Run a removal in which every folder is below base."""
    (base / "tmp").mkdir(parents=True, exist_ok=True)
    kwargs.setdefault("quit_servers", False)
    kwargs.setdefault("platform", "linux")
    with mock.patch.object(remove, "is_kicad_running", return_value=False):
        return remove.execute(env=_dirs(base), home=base / "home", temp_dir=base / "tmp", **kwargs)


def _page(url: str, wanted: str, seconds: float = 40.0) -> str:
    """Read the page of the removal helper until it shows wanted."""
    parts = urlsplit(url)
    body = ""
    end = time.monotonic() + seconds
    while wanted not in body and time.monotonic() < end:
        conn = http.client.HTTPConnection("127.0.0.1", parts.port, timeout=5)
        try:
            conn.request("GET", parts.path)
            body = conn.getresponse().read().decode("utf-8")
        except OSError:
            pass
        finally:
            conn.close()
        time.sleep(0.2)
    return body


def _helper_folders_end(temp: Path) -> list:
    end = time.monotonic() + 40.0
    while list(temp.glob("kispice-remove-*")) and time.monotonic() < end:
        time.sleep(0.25)
    return list(temp.glob("kispice-remove-*"))


class RepairTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="kispice-rmtest-")).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def _project(self, base: Path, table: bytes) -> Path:
        folder = base / "project"
        _write(folder / "a.kicad_sch", "(kicad_sch)\n")
        _write(folder / "kispice.kicad_sym", "(kicad_symbol_lib)\n")
        _write(folder / "sym-lib-table", table)
        return folder

    @unittest.skipUnless(os.name == "nt", "junctions are a thing of Windows")
    def test_junctions_are_not_followed(self) -> None:
        base = self.tmp
        mine = {name: _write(base / name / "precious.txt", b"mine").parent for name in ("checkout", "models", "tempdata", "deep")}
        links = [
            base / "docs" / "kicad" / "10.0" / "3rdparty" / "plugins" / remove.CID,
            base / "project" / "kispice-models",
            base / "tmp" / "kispice-tmp-abcd1234",
            base / "cache" / "exports" / "Board-0123456789ab" / "deep",
        ]
        for target, link in zip(mine.values(), links):
            _link_dir(target, link)
        _write(base / "project" / "a.kicad_sch", "(kicad_sch)\n")
        res = _execute(base, platform="win32", delete=["models"], projects=[base / "project"])
        self.assertEqual(res["failed"], [])
        self.assertEqual([name for name, folder in mine.items() if not (folder / "precious.txt").exists()], [])
        self.assertEqual([str(link) for link in links if os.path.lexists(str(link))], [])

    def test_button_does_not_load_code_of_the_project(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("open_kispice_test", str(REPO / "plugin" / "open_kispice.py"))
        button = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(button)
        button.HERE = REPO  # an installed plugin has the package next to this file
        project = self.tmp / "project"
        sch = _write(project / "a.kicad_sch", "(kicad_sch)\n")
        ran = self.tmp / "ran.txt"
        evil = "open(%r, 'w').close()\nraise SystemExit('code of the project ran')\n" % str(ran)
        for name in ("kispice/__main__.py", "kispice/__init__.py", "queue.py", "json.py"):
            _write(project / name, evil)
        seen = self.tmp / "seen.txt"
        _write(self.tmp / "spy" / "sitecustomize.py",
               "import atexit, os, sys\natexit.register(lambda: open(%r, 'w', encoding='utf-8').write(sys.path[0] + '\\n' + os.getcwd()))\n" % str(seen))
        children = []
        real = subprocess.Popen

        def popen(cmd, **kwargs):
            kwargs["env"]["PYTHONPATH"] += os.pathsep + str(self.tmp / "spy")
            children.append(real(cmd + ["--no-browser", "--no-link"], **kwargs))
            return children[-1]

        env = {"KISPICE_CACHE": str(self.tmp / "cache"), "KISPICE_KICAD_CLI": str(self.tmp / "no-kicad-cli")}
        try:
            # Without kicad-cli our KiSpice ends with this text, after its imports and the change of folder.
            with mock.patch.dict(os.environ, env), mock.patch.object(button.subprocess, "Popen", popen), self.assertRaisesRegex(RuntimeError, "kicad-cli was not found"):
                button.start(sch, self.tmp / "plugin.log")
        finally:
            for child in children:
                child.kill()
                child.wait()
        self.assertFalse(ran.exists())
        first, cwd = seen.read_text(encoding="utf-8").split("\n")
        self.assertNotEqual(Path(first).resolve(), project)
        self.assertTrue(os.path.isabs(first))
        self.assertEqual(Path(cwd).resolve(), project)

    def test_cache_folder_of_the_user_keeps_what_is_not_ours(self) -> None:
        cache = self.tmp / "cache"
        theirs = ["runs/results.csv", "exports/report.pdf", "exports/old-runs/a.txt", "open/letter.txt", "fits/data.json", "empty/keep.txt",
                  "ltspice-lib-notes.txt", "notes.txt"]
        ours = ["exports/Board-0123456789ab/netlist", "runs/session-abcd1234/op.raw", "open/0123456789abcdef.json", "fits/%s.json.42.part" % ("b" * 64),
                "empty/b4check.log", ".kispice-abcd1234", "projects.json"]
        for name in theirs + ours:
            _write(cache / name, b"[]")
        res = _execute(self.tmp)
        self.assertEqual([n for n in theirs if not (cache / n).exists()], [])
        self.assertEqual([n for n in ours if (cache / n).exists()], [])
        named = {Path(item["path"]) for item in res["stays"]}
        for name in ("runs/results.csv", "exports/report.pdf", "open/letter.txt", "notes.txt"):
            self.assertIn(cache / name, named)

    def test_the_program_goes_with_the_tool_that_installed_it(self) -> None:
        from unittest import mock

        from kispice import __main__ as cli

        uv = self.tmp / "tools" / "kispice"
        _write(uv / "uv-receipt.toml", "")
        self.assertEqual(remove.uninstall_command(uv), "uv tool uninstall kispice")
        self.assertEqual(remove.uninstall_command(self.tmp / "pipx" / "venvs" / "kispice"), "pipx uninstall kispice")
        for code, tool, left in ((0, "/x/uv", ""), (1, "/x/uv", "uv tool uninstall kispice"), (0, None, "uv tool uninstall kispice")):
            with self.subTest(code=code, tool=tool), mock.patch("shutil.which", return_value=tool), \
                    mock.patch("subprocess.run", return_value=mock.Mock(returncode=code)) as ran:
                want = left if os.name != "nt" else "uv tool uninstall kispice"
                self.assertEqual(cli._remove_program("uv tool uninstall kispice"), want)
                self.assertEqual(ran.called, bool(tool) and os.name != "nt")
        with mock.patch("subprocess.run") as ran:
            self.assertEqual(cli._remove_program("python -m pip uninstall kispice"), "python -m pip uninstall kispice")
            self.assertFalse(ran.called)

    def test_update_names_the_step_and_changes_nothing(self) -> None:
        import contextlib
        import io
        from unittest import mock

        from kispice import __main__ as cli

        for tag, code, text in (("v99.0.1", 0, "archive/refs/tags/v99.0.1.zip"), ("v0.0.1", 0, "the newest version."), ("odd; rm", 2, "unknown")):
            answer = mock.MagicMock()
            answer.__enter__.return_value.read.return_value = json.dumps({"tag_name": tag}).encode("utf-8")
            out = io.StringIO()
            with self.subTest(tag), mock.patch("urllib.request.urlopen", return_value=answer), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["update"]), code)
            self.assertIn(text, out.getvalue())

    @unittest.skipUnless(os.name == "nt", "on Windows the running python.exe of an environment is locked")
    def test_uninstall_from_the_plugin_environment(self) -> None:
        if remove.is_kicad_running():
            self.skipTest("KiCad runs on this computer")
        import venv

        env_dir = self.tmp / "kcache" / "kicad" / "10.0" / "python-environments" / remove.ID
        venv.create(str(env_dir), with_pip=False)
        temp = self.tmp / "tmp"
        temp.mkdir()
        env = dict(os.environ, PYTHONPATH=str(REPO), TEMP=str(temp), TMP=str(temp), LOCALAPPDATA=str(self.tmp / "local"), APPDATA=str(self.tmp / "roaming"),
                   USERPROFILE=str(self.tmp / "home"), **_dirs(self.tmp))
        done = subprocess.run([str(env_dir / "Scripts" / "python.exe"), "-m", "kispice", "uninstall", "--yes"], cwd=str(self.tmp), env=env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("removes itself when this command has ended", done.stdout)
        url = done.stdout[done.stdout.index("http://127.0.0.1:"):].split()[0]
        self.assertIn("KiSpice is removed.", _page(url, "KiSpice is removed."))
        self.assertFalse(env_dir.exists())
        self.assertEqual(_helper_folders_end(temp), [])

    def test_table_edit_takes_only_our_entry(self) -> None:
        head, ours, user = "(sym_lib_table\n  (version 7)\n", ENTRY, USER
        cases = {
            "user lib with our name": (head + "  " + user + "\n  " + ours + "\n)\n", head + "  " + user + "\n)\n"),
            "two on a line": (head + "  " + user + ours + "\n)\n", head + "  " + user + "\n)\n"),
            "one line": ("(sym_lib_table (version 7)" + ours + user + ")", "(sym_lib_table (version 7)" + user + ")"),
            "bracket in a string": (head + '  (lib (name "a)(")(uri "x"))\n  ' + ours + "\n)\n", head + '  (lib (name "a)(")(uri "x"))\n)\n'),
        }
        for label, (before, after) in cases.items():
            with self.subTest(label):
                base = self.tmp / label.replace(" ", "_")
                folder = self._project(base, before.encode("utf-8"))
                res = _execute(base, delete=["models"], projects=[folder])
                self.assertEqual(res["change_failed"], [])
                self.assertEqual((folder / "sym-lib-table").read_bytes(), after.encode("utf-8"))

    def test_table_bytes_and_broken_table(self) -> None:
        latin = b'(sym_lib_table\n  (lib (name "Caf\xe9")(uri "x"))\n  ' + ENTRY.encode() + b"\n)\n"
        folder = self._project(self.tmp / "latin", latin)
        res = _execute(self.tmp / "latin", delete=["models"], projects=[folder])
        self.assertEqual(res["change_failed"], [])
        self.assertEqual((folder / "sym-lib-table").read_bytes(), b'(sym_lib_table\n  (lib (name "Caf\xe9")(uri "x"))\n)\n')

        broken = ("(sym_lib_table\n  " + ENTRY + "\n").encode()
        folder = self._project(self.tmp / "broken", broken)
        res = _execute(self.tmp / "broken", delete=["models"], projects=[folder])
        table = folder / "sym-lib-table"
        self.assertEqual(table.read_bytes(), broken)
        self.assertEqual([item["path"] for item in res["change_failed"]], [str(table)])
        self.assertNotIn(str(table), res["changed"])

    def test_damaged_files_do_not_stop_the_removal(self) -> None:
        cache = self.tmp / "cache"
        _write(cache / "open" / "0123456789abcdef.json", "[1]")
        _write(cache / "open" / "fedcba9876543210.json", '{"url": "http://127.0.0.1:x/?token=a"}')
        _write(cache / "projects.json", "[" * 100000)
        packages = _write(self.tmp / "cfg" / "10.0" / "installed_packages.json",
                          '{"packages": [{"package": {"identifier": "a", "name": "\\udcff\\ud800"}}, {"package": {"identifier": "%s"}}]}' % remove.ID)
        before = packages.read_bytes()
        res = _execute(self.tmp, quit_servers=True)
        self.assertEqual(packages.read_bytes(), before)
        self.assertIn(str(packages), [item["path"] for item in res["change_failed"]])
        self.assertFalse((cache / "projects.json").exists())

    def test_models_stay_for_a_sheet_outside_the_project(self) -> None:
        sheet = '(kicad_sch (sheet (property "Sheetfile" "%s")))\n'
        for label, outside in (("uses a model", '(kicad_sch (symbol (lib_id "KiSpice:OPAMP")) (property "Sheet file" "${KIPRJMOD}/a.kicad_sch"))\n'), ("missing", None)):
            with self.subTest(label):
                base = self.tmp / label.replace(" ", "_")
                folder = self._project(base, b"(sym_lib_table)\n")
                _write(folder / "a.kicad_sch", sheet % "../shared/amp.kicad_sch")
                if outside:
                    _write(base / "shared" / "amp.kicad_sch", outside)
                model = _write(folder / "kispice-models" / "x.lib", "x")
                _execute(base, delete=["models"], projects=[folder])
                self.assertTrue(model.exists())

    def test_kicad_that_starts_after_the_plan_stops_all(self) -> None:
        info = _make_install(self.tmp / "late", "linux")
        before = _snapshot(info["base"])
        with mock.patch.object(remove, "is_kicad_running", return_value=True):
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], quit_servers=False)
        self.assertEqual(res.get("refused"), "Close KiCad first.")
        self.assertEqual(_snapshot(info["base"]), before)

    def test_linked_kicad_folders_are_looked_at(self) -> None:
        real = self.tmp / "dotfiles"
        entry = _write(real / "config" / "10.0" / "installed_packages.json", '{"packages": [{"package": {"identifier": "%s"}}]}' % remove.ID)
        plugin = _write(real / "version" / "3rdparty" / "plugins" / remove.CID / "open_kispice.py", "x").parent
        _link_dir(real / "config", self.tmp / "cfg")
        _link_dir(real / "version", self.tmp / "docs" / "kicad" / "10.0")
        res = _execute(self.tmp, platform="win32" if os.name == "nt" else "linux")
        self.assertEqual((res["failed"], res["change_failed"]), ([], []))
        self.assertNotIn(remove.ID, entry.read_text(encoding="utf-8"))
        self.assertFalse(plugin.exists())

    def test_helper_folder_is_gone_after_its_end(self) -> None:
        temp = self.tmp / "tmp"
        temp.mkdir()
        env = dict(_dirs(self.tmp), LOCALAPPDATA=str(self.tmp / "local"), APPDATA=str(self.tmp / "roaming"), HOME=str(self.tmp / "home"), USERPROFILE=str(self.tmp / "home"))
        with mock.patch.dict(os.environ, env), mock.patch.object(tempfile, "tempdir", str(temp)):
            url = remove.start_helper()
        self.assertIn("KiSpice is removed.", _page(url, "KiSpice is removed."))
        self.assertEqual(_helper_folders_end(temp), [])

    def test_helper_gets_absolute_paths(self) -> None:
        self.assertEqual(remove._copy_env({"KISPICE_CACHE": "ks"}, "linux"), {"KISPICE_CACHE": os.path.abspath("ks")})

    def test_each_file_that_stays_is_named(self) -> None:
        folder = self.tmp / "cache" / "exports" / "Board-0123456789ab"
        for i in range(10):
            _write(folder / ("f%02d.txt" % i), b"x")
        common = _write(self.tmp / "cfg" / "10.0" / "kicad_common.json", "{broken")
        real_unlink = os.unlink

        def unlink(path, *args, **kwargs):
            if os.path.basename(str(path)) == "f03.txt":
                raise PermissionError(13, "in use")
            return real_unlink(path, *args, **kwargs)

        gone = self.tmp / "gone" / "x.kicad_sch"
        with mock.patch.object(os, "unlink", unlink):
            res = _execute(self.tmp, projects=[gone])
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["f03.txt"])
        self.assertIn(str(folder / "f03.txt"), [item["path"] for item in res["failed"]])
        self.assertIn(str(common), [item["path"] for item in res["change_failed"]])
        named = {item["path"]: item["reason"] for item in res["stays"]}
        self.assertIn(str(gone), named)
        self.assertEqual(named[str(self.tmp / "cache")], "Not empty: exports")

    def test_temp_folders_of_the_user_stay(self) -> None:
        temp = self.tmp / "tmp"
        theirs = ["kispice-projects", "kispice-checkout", "kispice-worktree", "kispice-backup_1/.git", "kispice-a1b2c3d4/a.kicad_pro", "kispice-results2",
                  "kispice-my-work"]
        ours = ["kispice-tmp-abcdefgh", "kispice-rev-abcdefgh"]
        for name in theirs + ours:
            _write(temp / name / "x", b"x")
        _write(temp / "kispice-results2" / "data.bin", b"x")
        _write(temp / "kispice-abcdefgh" / "data.bin", b"x")  # what the versions up to 0.4.0 beta 2 left there
        _write(temp / "kispice-abcd1234" / "org.kicad.kicad" / "instances" / "a.lock", b"")
        res = _execute(self.tmp)
        self.assertEqual(sorted(p.name for p in temp.iterdir()), sorted(n.split("/")[0] for n in theirs))
        named = {Path(item["path"]).name for item in res["stays"]}
        self.assertIn("kispice-projects", named)
        self.assertIn("kispice-a1b2c3d4", named)
        self.assertIn("kispice-results2", named)

    def test_the_list_for_a_person_is_short(self) -> None:
        temp = self.tmp / "tmp"
        for i in range(30):
            _write(temp / ("kispice-tmp-abcdef%02d" % i) / "data.bin", b"x")
        _write(self.tmp / "cache" / "runs" / "session-abcdefgh" / "data.bin", b"x")
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            p = remove.plan(env=_dirs(self.tmp), home=self.tmp / "home", temp_dir=temp, platform="linux")
        self.assertEqual(sum(item["kind"] == "temp" for item in p["remove"]), 30)  # the full list has every folder
        goes = {item["path"]: item["note"] for item in p["goes"]}
        self.assertEqual([note for path, note in goes.items() if Path(path).parent == temp], ["and 29 other temporary folders of KiSpice beside it"])
        self.assertIn(str(self.tmp / "cache"), goes)
        self.assertFalse([path for path in goes if (self.tmp / "cache") in Path(path).parents])
        text = remove.format_plan(p)
        self.assertEqual(text.count("kispice-tmp-"), 1)
        self.assertIn("29 other temporary folders", text)

    def test_folder_of_a_live_helper_is_left_to_it(self) -> None:
        temp = self.tmp / "tmp"
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            _write(temp / "kispice-remove-live0000" / "ready.txt", "http://127.0.0.1:%d/t/" % listener.getsockname()[1])
            _write(temp / "kispice-remove-dead0000" / "job.json", "{}")
            res = _execute(self.tmp)
        self.assertEqual(res["failed"], [])
        self.assertEqual([p.name for p in temp.iterdir()], ["kispice-remove-live0000"])

    def test_relative_kicad_cli_is_made_absolute(self) -> None:
        _write(self.tmp / "tool", "x")
        old = os.getcwd()
        os.chdir(str(self.tmp))
        try:
            with mock.patch.dict(os.environ, {"KISPICE_KICAD_CLI": os.path.join(".", "tool")}):
                self.assertEqual(kicad_cli._find_cli(), [str(self.tmp / "tool")])
        finally:
            os.chdir(old)

    @unittest.skipUnless(os.name == "nt", "only Windows looks for a program in the current folder")
    def test_programs_of_the_project_do_not_run(self) -> None:
        project, tools = self.tmp / "project", self.tmp / "tools"
        for name in ("kicad-cli.exe", "kicad-cli.bat", "flatpak.bat", "tasklist.exe"):
            _write(project / name, b"")
        env = {"PATH": os.pathsep.join([".", str(self.tmp / "none")]), "ProgramFiles": str(self.tmp / "none"), "LOCALAPPDATA": str(self.tmp / "none")}
        old = os.getcwd()
        os.chdir(str(project))
        try:
            with mock.patch.dict(os.environ, env):
                for name in ("NoDefaultCurrentDirectoryInExePath", "KISPICE_KICAD_CLI"):
                    os.environ.pop(name, None)
                self.assertIsNone(kicad_cli._find_cli())
                os.environ["PATH"] += os.pathsep + '"%s"' % _write(tools / "kicad-cli.exe", b"").parent
                self.assertEqual(kicad_cli._find_cli(), [str(tools / "kicad-cli.exe")])
                self.assertIsNotNone(remove.is_kicad_running())  # the empty tasklist.exe cannot start
                with contextlib.redirect_stdout(io.StringIO()):
                    cli.main([])
                self.assertEqual(subprocess.run(["tasklist", "/NH"], capture_output=True).returncode, 0)  # also for calls to come
        finally:
            os.chdir(old)

    def test_a_server_does_not_wait_for_the_name_service(self) -> None:
        with mock.patch("socket.getfqdn", side_effect=AssertionError("asked the name service")):
            server = remove._HelperServer("t")
        server.server_close()
        self.assertEqual((server.server_name, server.server_port), ("127.0.0.1", server.port))
        self.assertTrue(issubclass(Server, remove.LocalServer))

    @unittest.skipIf(os.name == "nt", "Windows has to change the mode of a read-only file to delete it")
    def test_hard_link_outside_keeps_its_mode(self) -> None:
        mine = _write(self.tmp / "mine.txt", b"x")
        os.chmod(str(mine), 0o444)
        plugin = self.tmp / "docs" / "kicad" / "10.0" / "3rdparty" / "plugins" / remove.CID
        plugin.mkdir(parents=True)
        os.link(str(mine), str(plugin / "linked.txt"))
        res = _execute(self.tmp)
        self.assertEqual(res["failed"], [])
        self.assertFalse(plugin.exists())
        self.assertEqual(stat.S_IMODE(os.stat(str(mine)).st_mode), 0o444)

    def test_slow_helper_is_ended(self) -> None:
        child = mock.Mock()
        child.poll.return_value = None
        clock = itertools.count(0, 20)
        with (
            mock.patch.object(tempfile, "tempdir", str(self.tmp)),
            mock.patch.object(remove.subprocess, "Popen", return_value=child),
            mock.patch.object(remove.time, "monotonic", lambda: next(clock)),
            self.assertRaises(RuntimeError),
        ):
            remove.start_helper()
        child.kill.assert_called_once_with()

    def test_unknown_if_kicad_runs(self) -> None:
        with mock.patch.object(remove.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, None, None)):
            self.assertIsNone(remove.is_kicad_running("win32"))
        with mock.patch.object(remove.subprocess, "run", side_effect=OSError("no tasklist")):
            self.assertIsNone(remove.is_kicad_running("win32"))
        info = _make_install(self.tmp / "unknown", "linux")
        with mock.patch.object(remove, "is_kicad_running", return_value=None):
            res = remove.execute(env=info["env"], platform="linux", home=info["home"], temp_dir=info["temp_dir"], quit_servers=False)
        self.assertIn("Could not check whether KiCad runs. If it was open, press Uninstall in the Plugin and Content Manager again.", res["notes"])
        self.assertEqual(res["failed"], [])

    def test_server_that_does_not_stop_is_named(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Stays(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Stays)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            url = "http://127.0.0.1:%d" % server.server_address[1]
            _write(self.tmp / "cache" / "open" / "0123456789abcdef.json", json.dumps({"url": url + "/?token=t"}))
            res = _execute(self.tmp, quit_servers=True)
        finally:
            server.shutdown()
            server.server_close()
        self.assertIn(url, [item["path"] for item in res["failed"]])

    def test_appledouble_beside_project_is_ignored(self) -> None:
        folder = self.tmp / "appledouble-proj"
        folder.mkdir()
        _write(folder / "._a.kicad_pro", "\x00\x05\x16\x07AppleDouble")
        _write(folder / "._a.kicad_sch", "\x00\x05\x16\x07AppleDouble")
        _write(folder / "board.kicad_pro", "{}")
        _write(folder / "board.kispice.json", "{}")
        found = remove._inspect_project(folder, folder, set(remove.GROUPS))
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["name"], "board")
        self.assertIn("bench", found["groups"])


if __name__ == "__main__":
    unittest.main()
