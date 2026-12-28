"""Standalone HTML heat report: structure, escaping, assumptions, states, route and CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests import ngrun
from kispice import bench as benchmod
from kispice.__main__ import main
from kispice.api import Problem, Raw
from kispice.features import heat as heat_feature
from kispice.features.heat import Heat
from kispice.features.heat_report import page

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "sensor-board"
KICAD = ngrun.installed()
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
SELF_CLOSE_SVG = {"stop", "rect", "circle", "image", "line", "path"}


class _StrictParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list = []
        self.errors: list = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in VOID_TAGS:
            return
        self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        if tag in VOID_TAGS or tag in SELF_CLOSE_SVG:
            return
        # Allow self-closed non-void tags only if parser saw explicit '/>'
        return

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS:
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append("unexpected </%s>, open: %r" % (tag, self.stack))
            return
        self.stack.pop()


def _make_board(footprints=None, stackup=None, layers=("F.Cu", "B.Cu")):
    return SimpleNamespace(
        footprints=footprints or [],
        stackup=stackup or {},
        stack=list(layers),
        layers=list(layers),
    )


def _make_project(name="test-board", values=None, board=None):
    comps = {ref: SimpleNamespace(value=val) for ref, val in (values or {}).items()}
    return SimpleNamespace(name=name, design=SimpleNamespace(components=comps), board=lambda: board)


def _sample_answer(**overrides):
    data = {
        "ready": True,
        "stale": False,
        "state": "settled",
        "ambient": 25.0,
        "window": "at the operating point",
        "notes": ["Check datasheet limits."],
        "unknown": ["U9"],
        "blind": ["Q1"],
        "runs": 2,
        "gain": 0.1,
        "parts": [
            {
                "ref": "U1",
                "power": 0.8,
                "source": "typed",
                "peak": None,
                "top": None,
                "curve": None,
                "board": 55.0,
                "low": 63.0,
                "high": 70.0,
                "how": "junction",
                "basis": "typical RthJC, DPAK: TI LM1117",
                "typical": True,
                "limit": 125.0,
                "limit_typical": True,
                "state": "ok",
                "acts": "model ignores temperature",
                "notes": [],
                "blind": False,
                "margin": 55.0,
            },
            {
                "ref": "R1",
                "power": 0.25,
                "source": "simulation",
                "peak": 0.9,
                "top": 98.4,
                "curve": None,
                "board": 40.0,
                "low": 45.0,
                "high": 45.0,
                "how": "junction",
                "basis": "RthJB typed",
                "typical": False,
                "limit": 110.0,
                "limit_typical": False,
                "state": "near limit",
                "acts": "",
                "notes": ["Peak pulse note."],
                "blind": False,
                "margin": 11.6,
            },
            {
                "ref": "Q1",
                "power": 0.4,
                "source": "simulation",
                "peak": None,
                "top": None,
                "curve": None,
                "board": 48.0,
                "low": 48.0,
                "high": 48.0,
                "how": "board",
                "basis": "board under the part",
                "typical": False,
                "limit": 150.0,
                "limit_typical": True,
                "state": "ok",
                "acts": "",
                "notes": [],
                "blind": True,
                "margin": None,
            },
            {
                "ref": "U9",
                "power": None,
                "source": "unknown",
                "peak": None,
                "top": None,
                "curve": None,
                "board": 30.0,
                "low": None,
                "high": None,
                "how": "",
                "basis": "no thermal resistance. Enter RthJA",
                "typical": False,
                "limit": 125.0,
                "limit_typical": True,
                "state": "no data",
                "acts": "the part has no model",
                "notes": ["The power is unknown. Enter it."],
                "blind": False,
                "margin": None,
            },
            {
                "ref": "J1",
                "power": None,
                "source": "none",
                "peak": None,
                "top": None,
                "curve": None,
                "board": None,
                "low": None,
                "high": None,
                "how": "",
                "basis": "",
                "typical": False,
                "limit": 125.0,
                "limit_typical": True,
                "state": "none",
                "acts": "",
                "notes": [],
                "blind": False,
                "margin": None,
            },
        ],
        "map": {
            "x": 0.0,
            "y": 0.0,
            "nx": 4,
            "ny": 3,
            "cell": 5.0,
            "low": 25.0,
            "high": 70.0,
            "layers": [
                {"name": "F.Cu", "values": [25.0, 35.0, 45.0, 55.0, 30.0, 60.0, 70.0, 40.0, 26.0, 28.0, 32.0, None]},
                {"name": "B.Cu", "values": [25.0, 30.0, 36.0, 42.0, 28.0, 48.0, 52.0, 35.0, 25.5, 27.0, 30.0, None]},
            ],
        },
        "copper": {
            "loss": 0.042,
            "state": "settled",
            "turns": 2,
            "skipped_small": 3,
            "nets": [
                {
                    "net": "+5V",
                    "loss": 0.042,
                    "drop": 0.015,
                    "density": 12.34,
                    "via_current": 0.5,
                    "tracks": [],
                    "vias": [{"x": 1.0, "y": 2.0, "drill": 0.3, "layers": ["F.Cu", "B.Cu"], "current": 0.5, "density": 12.0, "loss": 0.005}],
                    "notes": [],
                }
            ],
            "notes": [],
            "open": [{"net": "GND", "end": "PSU1-", "choices": ["J1.2", "J2.1"]}],
            "pads": [],
        },
    }
    data.update(overrides)
    return data


def _sample_bench(**heat_overrides):
    b = benchmod.empty()
    b["heat"] = {"parts": {"U1": {"power": 0.8}, "R1": {"jb": 20.0, "limit": 110.0}}}
    b["heat"].update(heat_overrides)
    return b


class HeatReportPage(unittest.TestCase):
    def _assert_valid_offline_html(self, doc: str) -> None:
        parser = _StrictParser()
        parser.feed(doc)
        parser.close()
        self.assertEqual(parser.errors, [], "HTML parse errors: %r" % parser.errors)
        self.assertEqual(parser.stack, [], "Unclosed tags: %r" % parser.stack)
        self.assertNotIn("<script", doc.lower())
        self.assertIsNone(re.search(r"""\bsrc\s*=\s*["']?https?://""", doc, re.I))
        for match in re.finditer(r"""\bhref\s*=\s*["']?(https?://[^"'\s>]+)""", doc, re.I):
            self.assertEqual(match.group(1), "https://github.com/Hydr0neFN/KiSpice/blob/main/docs/HEAT.md")
        self.assertNotIn("<link", doc.lower())
        home = str(Path.home())
        if len(home) > 3:
            self.assertNotIn(home, doc)

    def test_full_document_structure_sections_and_offline(self):
        board = _make_board(footprints=[
            {"ref": "U1", "x": 10.0, "y": 5.0, "side": "F"},
            {"ref": "R1", "x": 15.0, "y": 8.0, "side": "B"},
        ])
        project = _make_project(name="amp-board", values={"U1": "LM1117", "R1": "10k"}, board=board)
        when = datetime(2026, 12, 26, 15, 30, tzinfo=timezone.utc)
        doc = page(_sample_answer(), project, _sample_bench(), when)

        self._assert_valid_offline_html(doc)
        self.assertIn("<!doctype html>", doc.lower())
        self.assertIn("Temperature of amp-board", doc)
        self.assertIn("2026-12-26 15:30 (UTC+00:00)", doc)
        self.assertIn("An estimate, not a measurement.", doc)
        self.assertIn("docs/HEAT.md", doc)
        self.assertIn("data:image/png;base64,", doc)
        self.assertIn("@media print", doc)
        self.assertIn("max-width: 1100px", doc)
        self.assertIn("63.0 to 70.0", doc)
        self.assertIn("peak 98.4", doc)
        self.assertIn("Parts without power (1): J1", doc)
        self.assertIn("Margin (K)", re.findall(r'<th class="num">([^<]+)</th>', doc))
        self.assertIn("12.3", doc)
        self.assertIn("+5V", doc)
        self.assertIn("PSU1-", doc)
        # Order of sections
        order = [
            doc.index("<h1>Temperature of amp-board"),
            doc.index("<h2>Summary</h2>"),
            doc.index("<h2>Temperature map</h2>"),
            doc.index("<h2>Parts</h2>"),
            doc.index("<h2>Where the heat comes from</h2>"),
            doc.index("<h2>Copper</h2>"),
            doc.index("<h2>What this is based on</h2>"),
        ]
        self.assertEqual(order, sorted(order))

    def test_report_docs_describe_offline_link(self):
        doc = page(_sample_answer(), _make_project(), _sample_bench())
        self._assert_valid_offline_html(doc)
        links = re.findall(r'href="(https?://[^"]+)"', doc)
        self.assertEqual(links, ["https://github.com/Hydr0neFN/KiSpice/blob/main/docs/HEAT.md"])
        docs = (EXAMPLE.parents[1] / "docs" / "HEAT.md").read_text(encoding="utf-8")
        report = docs.split("## Report\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("loads nothing from the network (its one link goes to this page on GitHub)", report)

    def test_shares_of_the_hottest_parts(self):
        answer = _sample_answer()
        answer["parts"][0]["shares"] = [{"ref": "", "what": "self", "kelvin": 30.0}, {"ref": "R<1>", "kelvin": 9.9}, {"ref": "", "what": "copper", "kelvin": 0.1},
                                        {"ref": "", "what": "newkind", "kelvin": 0.004}, {"ref": "", "what": "rest", "kelvin": 0.0}]
        doc = page(answer, _make_project(), _sample_bench(), "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        part = doc.split("<h2>Where the heat comes from</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertIn('<td class="num">40.0 K</td>', part)
        for text in ("Self 30.0 K (75%)", "R&lt;1&gt; 9.9 K (25%)", "Copper 0.1 K (&lt;1%)", "Newkind &lt;0.01 K (&lt;1%)", "Rest 0.00 K (0%)", 'class="share-self" style="width:75.0%"'):
            self.assertIn(text, part)
        self.assertIn("other parts", part)
        self.assertEqual(part.count("<tr>"), 2)  # the parts without shares have no row

    def test_stackup_origin_matches_read_flag(self):
        when = datetime(2026, 12, 26, 15, 30, tzinfo=timezone.utc)
        project = _make_project(board=_make_board(stackup={"copper": [0.035, 0.035], "gaps": [1.53], "read": False}))
        doc = page(_sample_answer(), project, _sample_bench(), when)
        basis = doc[doc.index("<h2>What this is based on</h2>"):]
        self.assertIn("35 µm (no stackup in board file)", basis)
        self.assertIn("1.60 mm (no stackup in board file)", basis)
        self.assertNotIn(">board file<", basis)
        project_read = _make_project(board=_make_board(stackup={"copper": [0.035, 0.035], "gaps": [1.53], "read": True}))
        doc_read = page(_sample_answer(), project_read, _sample_bench(), when)
        basis_read = doc_read[doc_read.index("<h2>What this is based on</h2>"):]
        self.assertIn(">board file<", basis_read)

    def test_a_share_of_a_cold_plate_is_negative_and_has_no_percentage(self):
        answer = _sample_answer()
        answer["parts"][0]["shares"] = [{"ref": "", "what": "self", "kelvin": 30.0}, {"ref": "", "what": "plate", "kelvin": -34.0}, {"ref": "", "what": "box", "kelvin": 2.0}]
        doc = page(answer, _make_project(), _sample_bench(), "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        part = doc.split("<h2>Where the heat comes from</h2>", 1)[1].split("<h2>", 1)[0]
        self.assertIn('<td class="num">−2.0 K</td><td class="wrap">Self 30.0 K, Cold plate −34.0 K, Air in the box 2.0 K</td>', part)

    def test_without_shares_it_says_why(self):
        for state, text in (("settled", "No shares in this result."), ("runaway", "No shares: the result is runaway."), ("not settled", "No shares: the result is not settled.")):
            self.assertIn(text, page(_sample_answer(state=state), _make_project(), _sample_bench(), "2026-12-26 12:00"))

    def test_cooling_settings_with_units_and_origin(self):
        row = '<tr><td class="wrap">%s</td><td class="wrap">%s</td><td><span class="origin origin-%s">%s</span></td></tr>'
        rows = lambda **heat: page(_sample_answer(), _make_project(), _sample_bench(**heat), "2026-12-26 12:00").split("<h2>What this is based on</h2>", 1)[1]  # noqa: E731
        doc = rows(air=2, plate=40, box=0.06)
        for name, value, style, origin in (("air speed", "2 m/s", "typed", "typed"), ("cold plate", "40 °C on the bottom face", "typed", "typed"), ("gap to the cold plate", "1000 W/m²K", "typical", "assumed"),
                                           ("sealed box", "0.06 m² outside", "typed", "typed"), ("wall of the box", "5.5 W/m²K", "typical", "assumed")):
            self.assertIn(row % (name, value, style, origin), doc)
        self.assertIn("moving air", doc)
        doc = rows(h=12, air=2, plate=40, plate_side="top", plate_h=500, box=0.06, box_u=3.5)
        for name, value in (("air speed", "2 m/s (not used, the typed h wins)"), ("cold plate", "40 °C on the top face"), ("gap to the cold plate", "500 W/m²K"), ("wall of the box", "3.5 W/m²K")):
            self.assertIn(row % (name, value, "typed", "typed"), doc)
        self.assertNotIn("assumed", doc)
        doc = rows(plate_side="top", box_u=3.5)
        self.assertIn("top (not used, no cold plate)", doc)
        self.assertIn("3.5 (not used, no box)", doc)
        doc = rows()
        for name in ("air speed", "cold plate", "sealed box", "wall of the box"):
            self.assertNotIn(name, doc)

    def test_heatsink_and_air_in_the_box(self):
        bench = _sample_bench()
        bench["heat"]["parts"]["U1"].update(sink=10, rcs=0.5, jct=4)
        answer = _sample_answer(inside=41.23)
        answer["parts"][0]["sink_power"] = 0.55
        doc = page(answer, _make_project(), bench, "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        self.assertIn('<div class="metric-label">Air in the box (estimate)</div><div class="metric-value">41.2 °C</div>', doc)
        self.assertIn("junction to top: 4 K/W; case to heatsink: 0.5 K/W; heatsink to air: 10 K/W; the heatsink takes 550 mW", doc)
        self.assertNotIn("Air in the box", page(_sample_answer(), _make_project(), bench, "2026-12-26 12:00"))

    def test_escaping_and_utf8(self):
        evil_ref = "<b>x</b>"
        evil_val = '10k "quoted" & <tag>'
        answer = _sample_answer(
            notes=["Note with <script>alert(1)</script> & 溫升測試"],
            parts=[
                {
                    "ref": evil_ref,
                    "power": 0.5,
                    "source": "typed",
                    "peak": None,
                    "top": None,
                    "curve": None,
                    "board": 40.0,
                    "low": 50.0,
                    "high": 50.0,
                    "how": "junction",
                    "basis": "RthJB <typed> 溫升",
                    "typical": False,
                    "limit": 125.0,
                    "limit_typical": False,
                    "state": "ok",
                    "acts": "",
                    "notes": ["<img src=x onerror=alert(1)>"],
                    "blind": False,
                    "margin": 75.0,
                }
            ],
            unknown=[],
            blind=[],
        )
        board = _make_board(footprints=[{"ref": evil_ref, "x": 5.0, "y": 5.0, "side": "F"}])
        project = _make_project(name='Test "溫升" <proj>', values={evil_ref: evil_val}, board=board)
        doc = page(answer, project, _sample_bench(), "2026-12-26 12:00")

        self._assert_valid_offline_html(doc)
        self.assertNotIn("<b>x</b>", doc)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", doc)
        self.assertIn("10k &quot;quoted&quot; &amp; &lt;tag&gt;", doc)
        self.assertIn("溫升測試", doc)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", doc)
        # Ensure UTF-8 round-trip works
        self.assertEqual(doc.encode("utf-8").decode("utf-8"), doc)

    def test_assumptions_origins_and_unknown_keys(self):
        bench = _sample_bench(mystery_opt="abc", nested_opt={"a": 1})
        bench["heat"]["parts"]["U1"]["extra_part_key"] = 42
        project = _make_project(values={"U1": "LM1117", "R1": "10k"}, board=_make_board())
        doc = page(_sample_answer(), project, bench, "2026-12-26 12:00")

        self._assert_valid_offline_html(doc)
        basis = doc.split("<h2>What this is based on</h2>", 1)[1]
        for ref in ("U1", "R1", "Q1", "U9"):
            self.assertIn(ref, basis)
        self.assertIn("typical RthJC, DPAK: TI LM1117", basis)
        self.assertIn(">typed<", basis)
        self.assertIn(">typical<", basis)
        self.assertIn(">default<", basis)
        self.assertIn(">simulated<", basis)
        self.assertIn(">mystery_opt</td><td class=\"wrap\">abc</td>", basis)
        self.assertIn(">nested_opt</td><td class=\"wrap\">{&quot;a&quot;: 1}</td>", basis)
        self.assertIn("extra_part_key: 42", basis)

    def test_no_board_shows_sentence_instead_of_map(self):
        project = _make_project(values={"U1": "LM1117"}, board=None)
        doc = page(_sample_answer(map=None), project, _sample_bench(), "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        self.assertIn("No board file: no temperature map.", doc)
        self.assertNotIn("data:image/png;base64,", doc)

    def test_runaway_with_none_temperatures(self):
        answer = _sample_answer(
            state="runaway",
            parts=[
                {
                    "ref": "Q2",
                    "power": 2.0,
                    "source": "simulation",
                    "peak": None,
                    "top": None,
                    "curve": None,
                    "board": None,
                    "low": None,
                    "high": None,
                    "how": "",
                    "basis": "RthJA typed",
                    "typical": False,
                    "limit": 150.0,
                    "limit_typical": False,
                    "state": "runaway",
                    "acts": "",
                    "notes": [],
                    "blind": False,
                    "margin": None,
                }
            ],
            unknown=[],
            blind=[],
        )
        project = _make_project(values={"Q2": "IRLZ44N"}, board=None)
        doc = page(answer, project, _sample_bench(), "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        self.assertIn("Thermal runaway", doc)
        self.assertIn("Q2 (runaway)", doc)
        self.assertIn("no data", doc)

    def test_stale_banner_at_top(self):
        doc = page(_sample_answer(stale=True), _make_project(board=_make_board()), _sample_bench(), "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        self.assertIn("Out of date", doc)
        self.assertLess(doc.index("Out of date"), doc.index("<h2>Summary</h2>"))

    def test_empty_result(self):
        answer = {
            "ready": True,
            "stale": False,
            "state": "settled",
            "ambient": 27.0,
            "window": "",
            "notes": [],
            "unknown": [],
            "blind": [],
            "parts": [],
            "map": None,
            "copper": None,
        }
        doc = page(answer, _make_project(name="empty"), benchmod.empty(), "2026-12-26 12:00")
        self._assert_valid_offline_html(doc)
        self.assertIn("No parts with power in this result.", doc)
        self.assertIn("No board file: no temperature map.", doc)
        self.assertIn("Copper currents were not calculated.", doc)

    def test_the_scale_of_a_board_that_is_at_zero_or_colder(self):
        layer = {"name": "F.Cu", "values": [-20.0, 0.0]}
        doc = page(_sample_answer(map={"nx": 2, "ny": 1, "cell": 1.0, "x": 0.0, "y": 0.0, "low": -20.0, "high": 0.0, "layers": [layer]}), _make_project(), _sample_bench(), "2026-12-26 12:00")
        scale = doc.split('<div class="legend">', 1)[1].split("</div>", 1)[0]
        self.assertIn("<span>-20.0 °C</span>", scale)
        self.assertIn("<span>0.0 °C</span>", scale)

    def test_map_labels_only_ten_hottest_parts(self):
        parts = []
        fps = []
        for i in range(12):
            ref = "R%d" % (i + 1)
            temp = 100.0 - i * 3.0
            parts.append({
                "ref": ref, "power": 0.1, "source": "simulation", "peak": None, "top": None, "curve": None,
                "board": temp - 5, "low": temp, "high": temp, "how": "junction", "basis": "RthJB typed",
                "typical": False, "limit": 155.0, "limit_typical": True, "state": "ok", "acts": "", "notes": [],
                "blind": False, "margin": 155.0 - temp,
            })
            fps.append({"ref": ref, "x": float(i + 1), "y": 5.0, "side": "F" if i % 2 == 0 else "B"})
        doc = page(_sample_answer(parts=parts), _make_project(board=_make_board(footprints=fps)), _sample_bench(), "2026-12-26 12:00")
        map_html = doc.split("<h2>Temperature map</h2>", 1)[1].split("<h2>Parts</h2>", 1)[0]
        labels = re.findall(r'<text class="map-label"[^>]*>([^<]+)</text>', map_html)
        self.assertEqual(set(labels), {"R%d" % i for i in range(1, 11)})
        self.assertNotIn("R11", labels)
        self.assertNotIn("R12", labels)


class HeatReportRoute(unittest.TestCase):
    def test_route_404_when_no_result_and_200_when_ready(self):
        project = _make_project(name="route-board", values={"U1": "LM1117"}, board=_make_board())
        project.bench = _sample_bench()
        project.lock = threading.RLock()
        kept = {}

        class FakeSession:
            def __init__(self):
                self.project = project

            def part(self, kind):
                if kind not in kept:
                    kept[kind] = kind(self)
                return kept[kind]

        session = FakeSession()
        with self.assertRaises(Problem) as ctx:
            heat_feature._heat_report(session, None, {}, None)
        self.assertEqual(ctx.exception.status, 404)

        session.part(Heat)._last = (_sample_answer(stale=False), (1, {}, {}, ""))
        session.part(Heat).bench = _sample_bench(h=12.5)  # the bench of the study. The user typed another h after it
        session.project.bench["heat"]["h"] = 99
        with mock.patch.object(Heat, "_mark", return_value=(1, {}, {}, "")):
            resp = heat_feature._heat_report(session, None, {}, None)
        self.assertIn("12.5 W/m²K", resp.data.decode("utf-8"))
        self.assertNotIn("99 W/m²K", resp.data.decode("utf-8"))
        self.assertIsInstance(resp, Raw)
        self.assertEqual(resp.kind, "text/html; charset=utf-8")
        self.assertEqual(resp.name, "route-board-heat.html")
        text = resp.data.decode("utf-8")
        self.assertIn("Temperature of route-board", text)
        self.assertNotIn("Out of date", text)

        with mock.patch.object(Heat, "_mark", return_value=(2, {}, {}, "")):
            stale_resp = heat_feature._heat_report(session, None, {}, None)
        self.assertIn("Out of date", stale_resp.data.decode("utf-8"))


@unittest.skipUnless(KICAD, "KiCad is not installed")
class HeatReportCommand(unittest.TestCase):
    def test_cli_html_option(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "board"
            ngrun.copy_project(EXAMPLE, target)
            report_file = Path(folder) / "heat-report.html"
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["heat", str(target), "--cell", "2", "--no-traces", "--html", str(report_file)])
            self.assertIn(code, (0, 1, 3))
            self.assertTrue(report_file.exists())
            text = report_file.read_text(encoding="utf-8")
            self.assertIn("<!doctype html>", text.lower())
            self.assertIn("Temperature of sensor-board", text)
            self.assertIn("data:image/png;base64,", text)
            self.assertIn("An estimate, not a measurement.", text)
            self.assertNotIn("<script", text.lower())

    def test_cli_html_missing_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            out, err = io.StringIO(), io.StringIO()
            cwd = Path.cwd()
            try:
                os.chdir(folder)
                with mock.patch.object(heat_feature, "heat", return_value=0) as heat, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = main(["heat", str(EXAMPLE), "--html", "no/x.html"])
            finally:
                os.chdir(cwd)
            self.assertEqual(code, 2)
            self.assertEqual(err.getvalue(), "error: no does not exist\n")
            self.assertEqual(out.getvalue(), "")
            heat.assert_not_called()


if __name__ == "__main__":
    unittest.main()
