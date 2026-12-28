"""The link to the PCB editor, with a KiCad that is only a few Python classes."""

import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as N
from unittest import mock

from kispice.kicad import link as linkmod
from kispice.kicad.link import Link, LinkError


class Pad:
    def __init__(self, name, number, net):
        self.id, self.number, self.net = N(value=name + number), number, N(name=net)


class FootprintInstance:
    def __init__(self, ref, nets):
        self.id, self.reference_field = N(value="id of " + ref), N(text=N(value=ref))
        self.definition = N(pads=[Pad(ref, str(i + 1), net) for i, net in enumerate(nets)])


class Track:
    def __init__(self, net):
        self.id, self.net = N(value="track " + net), N(name=net)


class Board:
    def __init__(self):
        self.parts, self.tracks, self.chosen = [FootprintInstance("R1", ["/IN", "/OUT"]), FootprintInstance("R2", ["/OUT", "GND"])], [Track("/IN"), Track("/OUT")], []

    def get_footprints(self):
        return self.parts

    def get_pads(self):
        return [p for f in self.parts for p in f.definition.pads]

    def get_tracks(self):
        return self.tracks

    def get_vias(self):
        return []

    def get_selection(self):
        return list(self.chosen)

    def clear_selection(self):
        self.chosen = []

    def add_to_selection(self, items):
        self.chosen += items


class LinkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kispice-test-")
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve() / "a.kicad_pcb"
        self.board, self.open, self.version, self.events = Board(), [("a.kicad_pcb", str(self.path.parent))], N(major=10, minor=0, patch=9), []
        test = self

        class KiCad:
            def __init__(self, **options):
                pass

            def get_version(self):
                if isinstance(test.version, Exception):
                    raise test.version
                return test.version

            def get_open_documents(self, kind):
                return [N(board_filename=name, project=N(path=folder)) for name, folder in test.open]

            def get_board(self):
                return test.board

        fake = {name: types.ModuleType(name) for name in ("kipy", "kipy.proto", "kipy.proto.common", "kipy.proto.common.types")}
        fake["kipy"].KiCad = KiCad
        fake["kipy.proto.common.types"].DocumentType = N(DOCTYPE_PCB=1)
        for patch in (mock.patch.dict(sys.modules, fake), mock.patch.object(linkmod, "sockets", lambda: [None]), mock.patch.object(linkmod, "PERIOD", 0.01),
                      mock.patch.object(linkmod, "RETRY", 0.05)):
            patch.start()
            self.addCleanup(patch.stop)
        self.link = Link(N(project=N(board_path=self.path), emit=lambda name, data: self.events.append((name, data)))).start()
        self.addCleanup(self.link._thread.join, 5)
        self.addCleanup(self.link.stop)

    def wait(self, check, text):
        end = time.monotonic() + 5
        while not check():
            self.assertLess(time.monotonic(), end, "%s: %s %s" % (text, self.link.view(), self.events))
            time.sleep(0.005)

    def test_the_selection_goes_both_ways(self):
        self.wait(lambda: self.link.status == "on", "no link")
        self.assertEqual(self.link.text, "Linked to a.kicad_pcb in KiCad 10.0.9.")
        for chosen, want in (([self.board.parts[0]], {"refs": ["R1"], "pads": [], "nets": []}), ([self.board.parts[1].definition.pads[1]], {"refs": [], "pads": ["R2.2"], "nets": ["GND"]}),
                             ([self.board.tracks[1]], {"refs": [], "pads": [], "nets": ["/OUT"]}), ([], {"refs": [], "pads": [], "nets": []})):
            self.board.chosen = chosen
            self.wait(lambda: self.events[-1] == ("select", want), "no event for %s" % want)
        count = len(self.events)
        self.assertEqual(self.link.select(["R2"], ["/IN"], ["R1.2"]), 4)
        self.assertEqual(sorted(i.id.value for i in self.board.chosen), ["R11", "R12", "id of R2", "track /IN"])
        time.sleep(0.1)
        self.assertEqual(len(self.events), count, "KiSpice must not hear of its own selection")

    def test_another_board_is_open(self):
        self.wait(lambda: self.link.status == "on", "no link")
        self.open = [("b.kicad_pcb", str(self.path.parent))]
        self.board.get_selection = mock.Mock(side_effect=OSError("closed"))
        self.wait(lambda: self.link.status == "other", "still linked")
        self.assertIn("shows b.kicad_pcb", self.link.text)
        with self.assertRaisesRegex(LinkError, "b.kicad_pcb"):
            self.link.select(["R1"], [], [])

    def test_a_closed_kicad_is_noticed_soon(self):
        self.wait(lambda: self.link.status == "on", "no link")
        self.version = RuntimeError("timed out")

        def slow():  # KiCad is gone: each look waits for its time limit
            time.sleep(0.2)
            raise OSError("timed out")
        self.board.get_selection = slow
        start = time.monotonic()
        self.wait(lambda: self.link.status == "off", "still linked")
        self.assertLess(time.monotonic() - start, 2.0, "a failed look must not make the pause longer")

    def test_what_the_page_says_without_a_board(self):
        self.wait(lambda: self.link.status == "on", "no link")
        for problem, status, text in (("KiCad returned error: no handler available for request of type GetVersion", "other", "Open a.kicad_pcb in the PCB editor"), ("timed out", "off", "KiCad does not answer")):
            self.version = RuntimeError(problem)
            self.link._board = None
            self.wait(lambda: self.link.status == status, problem)
            self.assertIn(text, self.link.text)


if __name__ == "__main__":
    unittest.main()
