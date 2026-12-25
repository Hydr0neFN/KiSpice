"""The list of the features, and the description of the HTTP API."""

import re
import unittest
from pathlib import Path

from kispice import server
from kispice.__main__ import parser
from kispice.features import FEATURES

ROOT = Path(__file__).resolve().parent.parent


class Features(unittest.TestCase):
    def test_server_has_the_routes_of_each_feature(self):
        found = [(method, pattern.pattern) for method, pattern, _ in server._COMPILED]
        self.assertEqual(len(found), len(set(found)), "two functions for one address")
        for feature in FEATURES:
            for method, pattern, _ in getattr(feature, "ROUTES", []):
                self.assertIn((method, pattern + r"\Z"), found)

    def test_command_of_a_feature(self):
        args = parser().parse_args(["heat", "x", "--power", "U1=0.8", "--tran", "1m"])
        self.assertEqual((args.work.__module__, args.power, args.tran), ("kispice.features.heat", ["U1=0.8"], "1m"))

    def test_each_module_is_in_the_list(self):
        names = {p.stem for p in (ROOT / "kispice" / "features").glob("[a-z]*.py")}
        self.assertEqual(names, {f.__name__.rsplit(".", 1)[1] for f in FEATURES})

    def test_api_document_has_each_address(self):
        text = (ROOT / "docs" / "API.md").read_text(encoding="utf-8")
        for _, pattern, _ in server._COMPILED:
            start = re.split(r"[\\(]", pattern.pattern)[0].rstrip("/")
            for path in ("/api/undo", "/api/redo") if start == "/api" else (start,):
                self.assertIn(path, text)


if __name__ == "__main__":
    unittest.main()
