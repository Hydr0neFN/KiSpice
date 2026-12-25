"""The modules import each other only in the order of docs/ARCHITECTURE.md."""

import ast
import re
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


if __name__ == "__main__":
    unittest.main()
