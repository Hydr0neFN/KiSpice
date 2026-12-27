"""Tests for kispice.remove, kispice uninstall, projects.json and helper isolation."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import shutil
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
    for d in ("exports", "runs", "open", "fits", "empty", "ltspice-lib-abc123", "ltspice-lib.tmp-xyz"):
        _write(cache / d / "item.txt", b"kispice")
    for f in ("ltspice-index.json", "ltspice-index.json.part", "plugin.log", "problem.html"):
        _write(cache / f, b"kispice")
    foreign = _write(cache / "my notes.txt", b"keep me")

    # Temp dirs: ours and unrelated
    our_temp = temp_dir / "kispice-abc12345"
    _write(our_temp / "x.txt", b"temp")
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
        self.tmp = Path(tempfile.mkdtemp(prefix="kispice-rmtest-"))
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
        ro_file = _write(base / "cache" / "exports" / "locked.txt", b"ro")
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


if __name__ == "__main__":
    unittest.main()
