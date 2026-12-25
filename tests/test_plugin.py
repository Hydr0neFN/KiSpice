"""The button in KiCad: the packages it uses, the file it opens, and the package for the Plugin and Content Manager."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
KIPY = {
    "__init__.py": """import json, os
from types import SimpleNamespace as N


class KiCad:
    def __init__(self, **options):
        pass

    def get_open_documents(self, kind):
        return [N(board_filename=d["file"], project=N(path=d.get("path", ""))) for d in json.loads(os.environ["DOCUMENTS"])[kind]]  # an editor that is not open: KeyError
""",
    "proto/__init__.py": "",
    "proto/common/__init__.py": "",
    "proto/common/types.py": "class DocumentType:\n    DOCTYPE_PCB, DOCTYPE_SCHEMATIC = 'board', 'schematic'\n",
}
CODE = "import sys; sys.path.insert(0, %r); import open_kispice as o; o.own_packages(); print(o.open_file())" % str(PLUGIN)


class Button(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._temp.cleanup)
        cls.folder = Path(cls._temp.name).resolve()
        env = cls.folder / "env"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env)], check=True, stdout=subprocess.DEVNULL)
        cls.python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        site = subprocess.run([str(cls.python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"], check=True, stdout=subprocess.PIPE).stdout.decode().strip()
        for name, text in KIPY.items():
            file = Path(site, "kipy", name)
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(text, encoding="utf-8")
        cls.old = cls.folder / "packages of KiCad"
        (cls.old / "kipy").mkdir(parents=True)
        (cls.old / "kipy" / "__init__.py").write_text("raise ImportError('this kipy is too old')\n", encoding="utf-8")
        cls.project = cls.folder / "board"
        cls.project.mkdir()
        for name in ("a.kicad_pcb", "a.kicad_sch"):
            (cls.project / name).write_text("", encoding="utf-8")

    def ask(self, documents, **env) -> str:
        """Return what the button opens, or its error."""
        done = subprocess.run([str(self.python), "-c", CODE], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=dict({k: v for k, v in os.environ.items() if k != "KIPRJMOD"}, DOCUMENTS=json.dumps(documents), PYTHONPATH=str(self.old), **env))
        return (done.stdout or done.stderr).decode().strip().splitlines()[-1]

    def test_its_own_packages_come_before_those_of_kicad(self) -> None:
        self.assertEqual(self.ask({"board": [{"file": "a.kicad_pcb", "path": str(self.project)}]}), str(self.project / "a.kicad_pcb"))

    def test_the_schematic_editor_does_not_name_the_project(self) -> None:
        documents = {"schematic": [{"file": "a.kicad_sch"}]}
        self.assertEqual(self.ask(documents, KIPRJMOD=str(self.project)), str(self.project / "a.kicad_sch"))
        self.assertIn("Save the project first", self.ask(documents))

    def test_nothing_is_open(self) -> None:
        self.assertIn("Open its board or its schematic", self.ask({}))


class Package(unittest.TestCase):
    def build(self, folder: Path) -> Path:
        subprocess.run([sys.executable, str(PLUGIN / "build.py"), str(folder)], check=True, stdout=subprocess.DEVNULL)
        return next(folder.glob("KiSpice-*-kicad.zip"))

    def test_the_package_is_complete_and_always_the_same(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            one, two = self.build(Path(temp, "1")), self.build(Path(temp, "2"))
            self.assertEqual(one.read_bytes(), two.read_bytes())
            with zipfile.ZipFile(one) as package:
                names = set(package.namelist())
                metadata, plugin = json.loads(package.read("metadata.json")), json.loads(package.read("plugins/plugin.json"))
        self.assertEqual(metadata["identifier"], plugin["identifier"])
        self.assertIn(metadata["versions"][0]["version"], one.name)
        action = plugin["actions"][0]
        for name in [action["entrypoint"], "requirements.txt", "LICENSE", "NOTICE", "kispice/__main__.py", "kispice/ngspice/worker.py"] + action["icons-light"] + action["icons-dark"]:
            self.assertIn("plugins/" + name, names)
        code = {p.relative_to(ROOT).as_posix() for p in (ROOT / "kispice").rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store"}
        self.assertEqual({n[len("plugins/"):] for n in names if n.startswith("plugins/kispice/")}, code)


if __name__ == "__main__":
    unittest.main()
