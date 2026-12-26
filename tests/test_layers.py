"""The modules import each other only in the order of docs/ARCHITECTURE.md."""

import ast
import re
import sys
import unittest
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "kispice"


def modules():
    """Return the file of each module, by its name without "kispice."."""
    out = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name.startswith("."):
            continue
        parts = path.relative_to(ROOT).with_suffix("").parts
        out[".".join(parts[1:-1] if parts[-1] == "__init__" else parts[1:]) or "kispice"] = path
    return out


def _running(tree):
    """Give each node of a tree, but not the lines below "if TYPE_CHECKING"."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            for other in node.orelse:
                yield other
                yield from _running(other)
            continue
        yield node
        yield from _running(node)


def imports(name, path, known):
    """Return the modules of KiSpice that a module imports."""
    package = [] if name == "kispice" else name.split(".")
    if path.name != "__init__.py":
        package = package[:-1]
    found = set()
    for node in _running(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            wanted = [a.name.split(".")[1:] for a in node.names if a.name.split(".")[0] == "kispice"]
            found.update(".".join(w) or "kispice" for w in wanted)
        elif isinstance(node, ast.ImportFrom):
            words = (node.module or "").split(".") if node.module else []
            if node.level:
                base = package[:len(package) - node.level + 1] + words
            elif words[:1] == ["kispice"]:
                base = words[1:]
            else:
                continue
            for alias in node.names:
                full = ".".join(base + [alias.name])
                found.add(full if full in known else ".".join(base) or "kispice")
    return found - {name}


def layers():
    """Read the table of the layers: a list of patterns for each layer, the lowest first."""
    text = (ROOT / "docs" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    table = text.split("## Layers", 1)[1].split("\n## ", 1)[0]
    return [re.findall(r"`([\w.*]+)`", line.split("|")[2]) for line in table.splitlines() if line.startswith("|")][2:]


def level(name, table):
    """Return the number of the layer. An exact name beats a pattern."""
    for i, row in enumerate(table):
        if name in row:
            return i
    return next((i for i, row in enumerate(table) if any(fnmatchcase(name, p) for p in row)), None)


class Layers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files, cls.table = modules(), layers()
        cls.uses = {name: imports(name, path, cls.files) for name, path in cls.files.items()}

    def test_each_module_has_a_layer(self):
        self.assertGreater(len(self.files), 40)
        self.assertEqual([n for n in self.files if level(n, self.table) is None], [])

    def test_table_names_only_modules_that_exist(self):
        rows = [p for row in self.table for p in row]
        self.assertEqual([p for p in rows if not any(fnmatchcase(n, p) for n in self.files)], [])

    def test_no_import_from_a_higher_layer(self):
        wrong = ["%s imports %s" % (a, b) for a, uses in self.uses.items() for b in sorted(uses) if level(b, self.table) > level(a, self.table)]
        self.assertEqual(wrong, [])

    def test_no_circle(self):
        done, way = set(), []

        def visit(name):
            if name in way:
                self.fail("circle: %s" % " -> ".join(way[way.index(name):] + [name]))
            if name in done:
                return
            way.append(name)
            for other in sorted(self.uses[name]):
                visit(other)
            way.pop()
            done.add(name)

        for name in self.uses:
            visit(name)

    def test_reader_sees_the_imports(self):
        self.assertIn("sim.heat", self.uses["features.heat"])
        self.assertIn("project", self.uses["kicad.writeback"])
        self.assertNotIn("sim.analysis", self.uses["sim.checks"])  # only for the types

    def test_emi_imports_only_stdlib(self):
        emi = [n for n in self.files if n == "emi" or n.startswith("emi.")]
        self.assertTrue(emi)
        for name in emi:
            with self.subTest(name):
                # May only import from within kispice.emi itself, never other kispice modules.
                outside = {u for u in self.uses[name] if u != "emi" and not u.startswith("emi.")}
                self.assertEqual(outside, set())
                if hasattr(sys, "stdlib_module_names"):
                    tree = ast.parse(self.files[name].read_text(encoding="utf-8"))
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Import):
                            for alias in node.names:
                                top = alias.name.split(".")[0]
                                self.assertIn(top, sys.stdlib_module_names)
                        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                            top = node.module.split(".")[0]
                            self.assertIn(top, sys.stdlib_module_names)


class Page(unittest.TestCase):
    """The scripts of the page: which names each file gives and takes."""

    SHARED = ["numbers", "api", "elements", "state", "controls"]  # core.js gives all of them; each uses only the ones before it

    def setUp(self):
        self.text = {f.stem: f.read_text(encoding="utf-8") for f in (PACKAGE / "web" / "js").glob("*.js")}
        self.gives = {n: set(re.findall(r"^export (?:async )?(?:function|const|let|class) (\w+)", t, re.M)) for n, t in self.text.items()}
        self.gives["core"] = set().union(*(self.gives[n] for n in self.SHARED))

    def test_core_gives_each_shared_file(self):
        self.assertEqual(re.findall(r"^export \* from '\./(\w+)\.js';", self.text["core"], re.M), self.SHARED)
        self.assertEqual(len(self.gives["core"]), sum(len(self.gives[n]) for n in self.SHARED))  # the same name twice would hide both

    def test_shared_files_use_only_the_ones_before(self):
        for place, name in enumerate(self.SHARED):
            with self.subTest(name):
                self.assertLessEqual(set(re.findall(r"from '\./(\w+)\.js'", self.text[name])), set(self.SHARED[:place]))

    def test_each_imported_name_exists(self):
        for name, text in self.text.items():
            for names, source in re.findall(r"^import \{([^}]*)\} from '\./(\w+)\.js';", text, re.M):
                with self.subTest(name, source=source):
                    self.assertLessEqual({n.split(" as ")[0].strip() for n in names.split(",") if n.strip()}, self.gives[source])

    def test_each_tab_has_its_file(self):
        tabs = re.findall(r"^  \['(\w+)', '\w+'\],", self.text["tabs"], re.M)
        self.assertGreater(len(tabs), 5)
        for name in tabs:
            self.assertIn("init", self.gives[name])


if __name__ == "__main__":
    unittest.main()
