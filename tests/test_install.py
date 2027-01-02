"""kispice install: the button goes into the plugin folder of KiCad, and nothing of other people changes."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kispice import __version__, install, remove  # noqa: E402

OTHER = {"package": {"identifier": "com.example.other", "name": "Other"}}
COMMON = '{\n  "api": {\n    "enable_server": false,\n    "interpreter_path": ""\n  },\n  "appearance": {"zoom": 1.50}\n}\n'


def package(folder: Path) -> Path:
    spec = importlib.util.spec_from_file_location("kispice_build", str(ROOT / "plugin" / "build.py"))
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    for name, body in build.files()[1].items():
        if name.startswith("plugins/"):
            target = folder / name[len("plugins/"):]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
    return folder


def snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


class Install(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.made = tempfile.mkdtemp()
        cls.source = package(Path(cls.made) / "package")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.made)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.env = {"KICAD_CONFIG_HOME": str(self.tmp / "config"), "KICAD_DOCUMENTS_HOME": str(self.tmp / "docs"), "KICAD_CACHE_HOME": str(self.tmp / "cache"),
                    "KISPICE_CACHE": str(self.tmp / "kispice-cache")}
        for version in ("8.0", "9.0", "10.0"):
            self.put("config/%s/kicad_common.json" % version, COMMON)
            self.put("config/%s/installed_packages.json" % version, json.dumps({"packages": [OTHER]}, indent=4, sort_keys=True))
            self.put("docs/kicad/%s/plugins/other/plugin.json" % version, '{"identifier": "com.example.hand"}')
            self.put("docs/kicad/%s/3rdparty/plugins/com_example_other/plugin.json" % version, '{"identifier": "com.example.other"}')

    def put(self, name: str, text: str) -> Path:
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))  # Windows: no other line ends
        return path

    def button(self, version="10.0") -> Path:
        return self.tmp / "docs" / "kicad" / version / "plugins" / remove.CID

    def go(self, force=False, running=False, version="10.0.1"):
        return install.install(self.source, force, self.env, "linux", self.tmp, lambda: version, lambda platform: running, self.tmp / "temp")

    def take_out(self):
        with mock.patch.object(remove, "is_kicad_running", return_value=False):
            return remove.execute(self.env, "linux", self.tmp, self.tmp / "temp", prefix=self.tmp / "python", quit_servers=False)

    def test_install_and_remove_leave_all_else_as_it_was(self):
        before = snapshot(self.tmp)
        code, lines = self.go()
        self.assertEqual(code, 0, lines)
        for version in ("9.0", "10.0"):
            self.assertTrue(install.works(self.button(version)))
        self.assertFalse(self.button("8.0").exists())
        # what comes after KiSpice: another plugin, an entry and a setting
        later = self.put("docs/kicad/10.0/plugins/later/plugin.json", '{"identifier": "com.example.later"}')
        entry = self.put("config/10.0/installed_packages.json", json.dumps({"packages": [OTHER, {"package": {"identifier": "com.example.later"}}]}))
        kept = entry.read_bytes()
        self.assertEqual(self.go()[0], 0)
        result = self.take_out()
        self.assertEqual((result["failed"], result["change_failed"]), ([], []))
        self.assertEqual(entry.read_bytes(), kept)
        shutil.rmtree(str(later.parent))
        after = snapshot(self.tmp)
        switch = {"config/%s/kicad_common.json" % v: COMMON.replace("false", "true").encode() for v in ("9.0", "10.0")}
        self.assertEqual(after, dict(before, **switch, **{"config/10.0/installed_packages.json": kept}))

    def test_update_repair_same_and_newer(self):
        self.go()
        init = self.button() / "kispice" / "__init__.py"
        good = init.read_text(encoding="utf-8")
        init.write_text(good.replace(__version__, "0.3.0"), encoding="utf-8")
        self.assertIn("updated from 0.3.0", " ".join(self.go()[1]))
        self.assertIn("installed again", " ".join(self.go()[1]))
        (self.button() / "kispice" / "__main__.py").unlink()
        self.assertIn("repaired", " ".join(self.go()[1]))
        self.assertTrue(install.works(self.button()))
        init.write_text(good.replace(__version__, "99.0.0"), encoding="utf-8")
        self.assertEqual(self.go()[0], install.NEWER)
        self.assertEqual(install.version_in(self.button()), "99.0.0")
        self.assertEqual(self.go(force=True)[0], 0)
        self.assertEqual(install.version_in(self.button()), __version__)

    def test_an_update_clears_what_the_old_version_left(self):
        self.go()
        cache = self.tmp / "kispice-cache"
        ours = [self.put("kispice-cache/" + name, "x") for name in ("ltspice-index.json", "ltspice-lib-26.1-0123456789ab/a.lib", "exports/board-0123456789ab/n.xml", "plugin.log")]
        kept = [self.put("kispice-cache/projects.json", "[]"), self.put("kispice-cache/mine.txt", "x")]
        old, fresh, other = (self.put("temp/%s/data.bin" % n, "x").parent for n in ("kispice-tmp-aaaaaaaa", "kispice-tmp-bbbbbbbb", "other-tmp-cccccccc"))
        for folder in (old, other):
            os.utime(str(folder), (1, 1))
        self.go()  # the same version: the cache is good
        self.assertTrue(all(p.exists() for p in ours))
        init = self.button() / "kispice" / "__init__.py"
        init.write_text(init.read_text(encoding="utf-8").replace(__version__, "0.3.0"), encoding="utf-8")
        self.assertIn("of the older version are gone", " ".join(self.go()[1]))
        self.assertEqual([p.name for p in ours if p.exists()], [])
        self.assertTrue(all(p.exists() for p in kept + [fresh, other]))
        self.assertFalse(old.exists())
        self.assertTrue(cache.is_dir())

    def test_takes_over_from_the_plugin_and_content_manager(self):
        old = self.tmp / "docs" / "kicad" / "10.0" / "3rdparty" / "plugins" / remove.CID
        shutil.copytree(str(self.source), str(old))
        self.put("docs/kicad/10.0/3rdparty/resources/%s/icon.png" % remove.ID, "x")
        self.put("config/10.0/installed_packages.json", json.dumps({"packages": [OTHER, {"package": {"identifier": remove.ID}}]}))
        self.assertEqual(self.go()[0], 0)
        self.assertFalse(old.exists())
        self.assertFalse((self.tmp / "docs/kicad/10.0/3rdparty/resources").exists())
        self.assertTrue((self.tmp / "docs/kicad/10.0/3rdparty/plugins/com_example_other/plugin.json").is_file())
        self.assertEqual(json.loads((self.tmp / "config/10.0/installed_packages.json").read_text(encoding="utf-8")), {"packages": [OTHER]})

    def test_nothing_changes_when_it_cannot_install(self):
        before = snapshot(self.tmp)
        self.assertEqual(self.go(running=True)[0], install.KICAD_OPEN)
        self.assertEqual(snapshot(self.tmp), before)
        self.put("docs/kicad/10.0/plugins/%s/mine.txt" % remove.CID, "a file of the user")
        self.assertEqual(self.go()[0], install.FAILED)
        self.assertFalse(self.button("9.0").exists())
        shutil.rmtree(str(self.button()))
        self.put("config/10.0/installed_packages.json", "broken")
        self.assertEqual(self.go()[0], install.FAILED)
        self.assertFalse(self.button("9.0").exists())
        shutil.rmtree(str(self.tmp / "config"))
        self.assertEqual(self.go(version="")[0], install.NO_KICAD)

    def test_a_failed_copy_keeps_the_old_button(self):
        self.go()
        before = snapshot(self.button())
        with mock.patch.object(shutil, "copytree", side_effect=OSError("disk full")):
            code, lines = self.go()
        self.assertEqual(code, install.FAILED)
        self.assertIn("disk full", " ".join(lines))
        self.assertEqual(snapshot(self.button()), before)
        self.assertEqual([p.name for p in self.button().parent.iterdir() if p.name.startswith("com_")], [remove.CID])

    def test_api_switch_changes_only_its_own_text(self):
        for raw in (COMMON, "{}", '{"a": 1.0}', '{"api": {}}', '{"api": {"interpreter_path": "x"}, "b": [1]}', '{"other": {"enable_server": false}, "api": {"enable_server": false}}'):
            try:
                text = install._edit_api(raw)
            except ValueError:
                self.assertIn('"other"', raw)  # two switches with one name: the user does it
                continue
            want = json.loads(raw)
            want.setdefault("api", {})["enable_server"] = True
            self.assertEqual(json.loads(text), want)
        self.assertIn("1.50", install._edit_api(COMMON))
        self.assertIsNone(install._edit_api('{"api": {"enable_server": true}}'))

    def test_package_with_a_bad_name_is_refused(self):
        bad = self.tmp / "bad.zip"
        with zipfile.ZipFile(str(bad), "w") as out:
            out.writestr("plugins/../../evil.py", "x")
        with self.assertRaises(ValueError):
            install.source(bad, self.tmp / "out")

    @unittest.skipIf(os.name == "nt", "a shell script")
    def test_shell_script_installs_and_removes(self):
        subprocess.run([sys.executable, str(ROOT / "plugin" / "build.py"), str(self.tmp / "dist")], check=True, stdout=subprocess.DEVNULL)
        made = next((self.tmp / "dist").glob("*.zip"))
        env = dict(os.environ, HOME=str(self.tmp / "home"), KISPICE_ZIP=str(made), TMPDIR=str(self.tmp / "temp"), **self.env)  # TMPDIR: the removal empties it, and other tests run now
        env.pop("KISPICE_SETUP", None)
        (self.tmp / "home").mkdir()
        (self.tmp / "temp").mkdir()
        mine = Path(tempfile.mkdtemp(prefix="kispice-tmp-"))  # as of a test that runs at the same time
        self.addCleanup(shutil.rmtree, str(mine), True)
        before = snapshot(self.tmp / "docs")
        if sys.platform == "darwin" and not Path("/Applications/KiCad/KiCad.app").exists():
            self.skipTest("no KiCad")
        if remove.is_kicad_running():
            self.skipTest("KiCad is open")
        done = subprocess.run(["sh", str(ROOT / "installer" / "install.sh")], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertTrue(install.works(self.button()), done.stdout)
        done = subprocess.run(["sh", str(ROOT / "installer" / "install.sh"), "uninstall"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn("pip uninstall", done.stdout)
        self.assertTrue(mine.is_dir())
        after = {name: body for name, body in snapshot(self.tmp / "docs").items() if body is not None}  # kicad-cli makes empty folders
        self.assertEqual(after, {name: body for name, body in before.items() if body is not None})


if __name__ == "__main__":
    unittest.main()
