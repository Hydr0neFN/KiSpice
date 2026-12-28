"""S-parameters: read a Touchstone file, fit a circuit to it, and connect it to a part.

The files are made here from circuits with known values, so ngspice can compare the model with the circuit that the file was made from.
"""
import cmath
import json
import math
import os
import random
import re
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tests import ngrun
from tests.test_own_text import part
from kispice.ltspice.symgen import add_part
from kispice.parts import attach, rational, touchstone
from kispice.parts.attach import LtspiceLibrary, bind, list_models
from kispice.parts.model import Writer
from kispice.session import _models_of

J = 2j * math.pi


def series(z):
    return lambda f: ((1, z(f)), (0, 1))


def shunt(z):
    return lambda f: ((1, 0), (1 / z(f), 1))


def chain(*parts):
    def total(f):
        (a, b), (c, d) = (1, 0), (0, 1)
        for p in parts:
            (e, g), (h, i) = p(f)
            a, b, c, d = a * e + b * h, a * g + b * i, c * e + d * h, c * g + d * i
        return (a, b), (c, d)
    return total


def s_of(matrix, z0=50.0):
    """Return S11, S21, S12, S22 of a chain matrix."""
    (a, b), (c, d) = matrix
    b, c = b / z0, c * z0
    under = a + b + c + d
    return [(a + b - c - d) / under, 2 / under, 2 * (a * d - b * c) / under, (-a + b - c + d) / under]


def steps(low, high, count):
    return [low * (high / low) ** (i / (count - 1)) for i in range(count)]


def file_text(network, frequencies, digits=6, z0=50.0):
    rows = ["! made by a test", "# MHZ S MA R %g" % z0]
    for f in frequencies:
        cells = ["%.*g %.*g" % (digits, abs(s), digits, math.degrees(cmath.phase(s))) for s in s_of(network(f), z0)]
        rows.append("%.9g %s" % (f / 1e6, " ".join(cells)))
    return "\n".join(rows) + "\n"


def s_text(values, frequencies, digits=8):
    """Return the text of a file. values gives S11, S21, S12 and S22 at a frequency."""
    return "\n".join(["# HZ S RI R 50"] + ["%.*g %s" % (max(9, digits), f, " ".join("%.*g %.*g" % (digits, s.real, digits, s.imag) for s in map(complex, values(f)))) for f in frequencies])


def bead(f):
    return 0.15 + 1 / (1 / (J * f * 1.5e-6) + 1 / 600 + J * f * 0.5e-12)


def ceramic(f):
    return 0.01 + J * f * 0.5e-9 + 1 / (J * f * 100e-9)


def coil(f):
    return 0.05 + 1 / (1 / (J * f * 10e-6) + 1 / 20e3 + J * f * 3e-12)


BEAD = ["R1 a m 0.15", "L1 m b 1.5u", "R2 m b 600", "C1 m b 0.5p"]
CERAMIC = ["R1 a m 0.01", "L1 m n 0.5n", "C1 n b 100n"]
COIL = ["R1 a m 0.05", "L1 m b 10u", "R2 m b 20k", "C1 m b 3p"]
FILTER = chain(series(lambda f: J * f * 82e-9), shunt(lambda f: 1 / (J * f * 56e-12)), series(lambda f: J * f * 82e-9 + 0.3))


class Files(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="kispice-test-"))
        self.addCleanup(shutil.rmtree, str(self.folder), True)

    def put(self, name, text):
        path = self.folder / name
        path.write_text(text, "utf-8")
        return path


class Reader(Files):
    def one(self, text, ports=2):
        net = touchstone.parse(text, ports)
        return net.s[0], net

    def near(self, got, want):
        self.assertLess(max(abs(a - b) for x, y in zip(got, want) for a, b in zip(x, y)), 1e-9, got)

    def test_the_three_forms_of_a_number(self):
        for form, a, b in (("MA", "0.5", "90"), ("DB", "%.12f" % (20 * math.log10(0.5)), "90"), ("RI", "0", "0.5")):
            with self.subTest(form):
                row = " ".join(["%s %s" % (a, b)] * 1)
                m, net = self.one("# GHz S %s R 75\n1 %s\n2 %s\n3 %s" % (form, row, row, row), 1)
                self.near(m, [[0.5j]])
                self.assertEqual((net.z0, round(net.omega[2] / 2 / math.pi)), ([75.0], 3000000000))

    def test_a_file_with_two_ports_has_s21_before_s12(self):
        text = "! a comment\n# hz s ri r 50 ! another\n" + "\n".join("%d 1 0 2 0 3 0 4 0" % f for f in (1, 2, 3)) + "\n1 0.5 0.4 30 0.2\n2 0.6 0.4 30 0.2"
        m, net = self.one(text)
        self.near(m, [[1, 3], [2, 4]])
        self.assertEqual(len(net.omega), 3)  # the noise data at the end does not count

    def test_a_file_with_three_ports_goes_on_in_the_next_line(self):
        rows = "\n".join("%d 1 0 2 0 3 0\n4 0 5 0 6 0\n7 0 8 0 9 0" % f for f in (1, 2, 3))
        self.near(self.one("# MHz S RI R 50\n" + rows, 3)[0], [[1, 2, 3], [4, 5, 6], [7, 8, 9]])

    def test_version_two(self):
        head = "[Version] 2.0\n# GHz %s RI R 50\n[Number of Ports] 2\n%s[Number of Frequencies] 3\n[Reference] 50 75\n[Begin Information]\nsome text 1 2 3\n[End Information]\n[Network Data]\n"
        rows = "\n".join("%d %%s" % f for f in (1, 2, 3)) + "\n[Noise Data]\n1 2 3 4 5\n[End]"
        full, half = "1 0 2 0 3 0 4 0", "1 0 2 0 4 0"
        for more, cells, want in (("[Two-Port Data Order] 12_21\n", full, [[1, 2], [3, 4]]), ("[Two-Port Data Order] 21_12\n", full, [[1, 3], [2, 4]]),
                                  ("[Two-Port Data Order] 21_12\n[Matrix Format] Lower\n", half, [[1, 2], [2, 4]]), ("[Two-Port Data Order] 21_12\n[Matrix Format] Upper\n", half, [[1, 2], [2, 4]])):
            with self.subTest(more):
                m, net = self.one(head % ("S", more) + rows % (cells, cells, cells), 0)
                self.near(m, want)
                self.assertEqual((net.z0, len(net.omega)), ([50.0, 75.0], 3))

    def test_other_parameters_become_s_parameters(self):
        # a pi of three resistors
        y = [[1 / 100 + 1 / 200, -1 / 200], [-1 / 200, 1 / 300 + 1 / 200]]
        det = y[0][0] * y[1][1] - y[0][1] * y[1][0]
        z = [[y[1][1] / det, -y[0][1] / det], [-y[1][0] / det, y[0][0] / det]]
        h = [[1 / y[0][0], -y[0][1] / y[0][0]], [y[1][0] / y[0][0], det / y[0][0]]]
        g = [[1 / z[0][0], -z[0][1] / z[0][0]], [z[1][0] / z[0][0], det and (z[0][0] * z[1][1] - z[0][1] * z[1][0]) / z[0][0]]]
        plus = [[1 + 50 * y[0][0], 50 * y[0][1]], [50 * y[1][0], 1 + 50 * y[1][1]]]
        under = plus[0][0] * plus[1][1] - plus[0][1] * plus[1][0]
        want = [[2 * plus[1][1] / under - 1, -2 * plus[0][1] / under], [-2 * plus[1][0] / under, 2 * plus[0][0] / under - 1]]
        size = {"Y": [[50, 50], [50, 50]], "Z": [[1 / 50] * 2] * 2, "H": [[1 / 50, 1], [1, 50]], "G": [[50, 1], [1, 1 / 50]]}
        for kind, m in (("Y", y), ("Z", z), ("H", h), ("G", g)):
            for version in (1, 2):
                with self.subTest(kind=kind, version=version):
                    scale = size[kind] if version == 1 else [[1, 1], [1, 1]]
                    cells = " ".join("%.15g 0" % (m[i][j] * scale[i][j]) for i, j in ((0, 0), (1, 0), (0, 1), (1, 1)))
                    head = "" if version == 1 else "[Version] 2.0\n[Number of Ports] 2\n[Two-Port Data Order] 21_12\n"
                    self.near(self.one(head + "# GHz %s RI R 50\n" % kind + "\n".join("%d %s" % (f, cells) for f in (1, 2, 3)))[0], want)

    def test_a_file_that_kispice_cannot_use_has_a_reason(self):
        for text, ports, reason in (("# GHz S RI R 50\n1 0 0\n2 0 x\n3 0 0", 1, "KiSpice cannot read this line of the file: 2 0 x"),
                                    ("# GHz S RI R 50\n1 0 0\n2 0 0", 1, "The file has too few frequencies: 2. KiSpice needs 3 or more."),
                                    ("", 2, "The file has too few frequencies: 0. KiSpice needs 3 or more."),
                                    ("# GHz S RI R 50\n1 0 0", 9, "The file has 9 ports. KiSpice reads files with 1 to 8 ports."),
                                    ("[Version] 2.0\n[Number of Ports] 4\n[Mixed-Mode Order] D2,3 C2,3 S1 S4", 0, "The file has mixed-mode parameters. KiSpice reads single-ended parameters.")):
            with self.subTest(reason), self.assertRaises(LookupError) as raised:
                touchstone.parse(text, ports)
            self.assertEqual(str(raised.exception), reason)

    def test_a_damaged_file_is_refused(self):
        """A model from the first half of a file looks right, and it is wrong."""
        good = ["# GHz S RI R 50"] + ["%d 0.1 0 0.9 0 0.9 0 0.1 0" % f for f in range(1, 9)]
        fit = "Line %d of the file does not fit: with 2 ports, each frequency has 9 numbers. Is the file complete?"
        up = "The frequencies of the file must go up. They do not in line %d."
        for name, line, row, reason in (("a number is missing", 5, "4 0.1 0 0.9 0 0.9 0 0.1", fit % 5), ("one number too many", 5, "4 0.1 0 0.9 0 0.9 0 0.1 0 0", fit % 5), ("the end is missing", 9, "8 0.1 0 0.9", fit % 9),
                                        ("the end looks like noise", 9, "8 0.1 0 0.9 0", fit % 9), ("the frequency goes back", 5, "2.5 0.1 0 0.9 0 0.9 0 0.1 0", up % 5), ("a negative frequency", 2, "-1 0.1 0 0.9 0 0.9 0 0.1 0", up % 2)):
            with self.subTest(name), self.assertRaises(LookupError) as raised:
                touchstone.parse("\n".join(good[:line - 1] + [row] + good[line:]), 2)
            self.assertEqual(str(raised.exception), reason)
        self.assertEqual((len(touchstone.parse("\n".join(good), 2).omega), touchstone.parse("\n".join(good), 2).notes), (8, []))
        twice = touchstone.parse("\n".join(good[:5] + ["4 0.2 0 0.8 0 0.8 0 0.2 0"] + good[5:]), 2)  # rounded frequencies can be equal
        self.assertEqual((len(twice.omega), twice.s[3][0][0], twice.notes), (8, 0.1, ["Some frequencies are in the file more than one time (1 line). KiSpice uses the first values."]))
        second = "[Version] 2.0\n# GHz S RI R 50\n[Number of Ports] 1\n[Number of Frequencies] %d\n[Network Data]\n1 0 0\n2 0 0\n3 0 0\n[End]"
        self.assertEqual(len(touchstone.parse(second % 3).omega), 3)
        for count in (2, 4):
            with self.subTest(count=count), self.assertRaisesRegex(LookupError, r"^The file says that it has %d frequencies, but it has 3\.$" % count):
                touchstone.parse(second % count)

    def test_a_number_without_a_meaning_is_refused(self):
        rows = "\n2 0.1 0\n3 0.1 0"
        read, make = "KiSpice cannot read this line of the file: %s", "KiSpice cannot make S-parameters from the numbers in line 2 of the file."
        refs = "The reference resistance of the file must be a positive number."
        for head, row, ports, reason in (("# GHz S RI R 50", "1 nan 0", 1, read % "1 nan 0"), ("# GHz S RI R 50", "1 1e400 0", 1, read % "1 1e400 0"), ("# GHz S RI R 50", "inf 0.1 0", 1, read % "inf 0.1 0"),
                                         ("# GHz S RI R 50", "1 1e300 0", 1, make), ("# GHz S DB R 50", "1 7000 0", 1, make), ("# GHz H RI R 50", "1 0 0 1 0 1 0 1 0", 2, make),
                                         ("# GHz S RI R nan", "1 0.1 0", 1, refs), ("# GHz S RI R -50", "1 0.1 0", 1, refs), ("# GHz S RI R 0", "1 0.1 0", 1, refs)):
            with self.subTest(head=head, row=row), self.assertRaises(LookupError) as raised:
                touchstone.parse(head + "\n" + row + (rows if ports == 1 else ""), ports)
            self.assertEqual(str(raised.exception), reason)

    def test_a_very_long_option_line_takes_no_time(self):
        """A stranger can write any text into a file. The time must not grow with the square of its length."""
        rows = "".join("\n%d 0.1 5 0.9 -9 0.9 -9 0.1 5" % f for f in (1, 2, 3))
        start = time.process_time()
        self.assertEqual(touchstone.parse("# HZ S MA " + "R 75 " * 100000 + rows, 2).z0[:2], [75, 75])
        self.assertLess(time.process_time() - start, 3)

    def test_no_signal_can_be_minus_infinite_decibels(self):
        """Some programs write 20*log10(0) as -inf, for example for a capacitor at 0 Hz."""
        text = "# Hz S DB R 50\n0 0 0 %s 0 %s 0 0 0" + "".join("\n%de6 -1 5 -9 80 -9 80 -1 5" % f for f in (1, 2, 3))
        self.assertEqual(touchstone.parse(text % ("-inf", "-inf"), 2).s[0], [[1, 0], [0, 1]])
        for form, row, reason in (("DB", "0 0 0 inf 0 0 0 0 0", "cannot read this line"), ("DB", "0 0 0 0 -inf 0 0 0 0", "the numbers in line 2"), ("DB", "-inf 0 0 0 0 0 0 0 0", "must go up"),
                                  ("MA", "0 0 0 -inf 0 0 0 0 0", "cannot read this line")):
            with self.subTest(form=form, row=row), self.assertRaisesRegex(LookupError, reason):
                touchstone.parse("# Hz S %s R 50\n%s" % (form, row), 2)


class Circuits(Files):
    """The model of a file against the circuit that the file was made from."""

    def compare(self, path, circuit, deck, analysis, probe, limit):
        """Run the deck with the model and with the circuit between the nodes a and b."""
        made = touchstone.build(path)
        got = []
        for lines, call in ((made.lines, "a b" + " 0" * (len(made.pins) - 2) + " " + made.lines[0].split()[1]), ([".subckt known a b"] + circuit + [".ends"], "a b known")):
            values, log, ok = ngrun.run("\n".join(["* t"] + lines + ["X1 " + call] + deck + [analysis, ".end"]))
            self.assertTrue(ok, log)
            got.append(values)
        (model, known), worst = got, 0.0
        v, w = model[probe], known[probe]
        if "time" in known:
            t, u, k = model["time"], known["time"], 0
            for x, y in zip(t, v):
                while k < len(u) - 2 and u[k + 1] < x:
                    k += 1
                share = (x - u[k]) / ((u[k + 1] - u[k]) or 1.0)
                worst = max(worst, abs(y - (w[k] + share * (w[k + 1] - w[k]))))
            worst /= max(map(abs, w))
        elif "frequency" in known:
            worst = max(abs(complex(*a) - complex(*b)) / abs(complex(*b)) for a, b in zip(v, w))
        else:
            worst = abs(v[0] - w[0]) / abs(w[0])
        self.assertLess(worst, limit)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_a_bead(self):
        path = self.put("bead.s2p", file_text(series(bead), steps(1e6, 3e9, 201)))
        self.compare(path, BEAD, ["I1 0 a AC 1", "V2 b 0 0"], ".ac dec 20 10k 3g", "a", 2e-3)
        self.compare(path, BEAD, ["I1 0 a 1", "V2 b 0 0"], ".op", "a", 2e-3)
        self.compare(path, BEAD, ["V1 s 0 PULSE(0 1 10n 2n 2n 200n 500n)", "R1 s a 20", "R2 b 0 50", "C2 b 0 100p"], ".tran 0.5n 1u 0 0.5n", "b", 5e-3)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_a_capacitor_in_both_ways(self):
        for name, network, how in (("series", series(ceramic), "series"), ("shunt", shunt(ceramic), "shunt")):
            with self.subTest(name):
                path = self.put(name + ".s2p", file_text(network, steps(1e5, 6e9, 201), 7))
                self.assertEqual(touchstone.way(touchstone.read(path)), how)
                self.compare(path, CERAMIC, ["I1 0 a AC 1", "R1 a 0 1e9", "V2 b 0 0"], ".ac dec 20 10k 6g", "a", 2e-3)
                self.compare(path, CERAMIC, ["V1 s 0 PULSE(0 1 100n 10n 10n 5u 10u)", "R1 s a 10", "V2 b 0 0"], ".tran 10n 20u 0 10n", "a", 0.01)
                self.compare(path, CERAMIC, ["V1 s 0 5", "R1 s a 1k", "V2 b 0 0"], ".op", "a", 0.01)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_a_coil(self):
        path = self.put("coil.s2p", file_text(series(coil), steps(1e5, 1e9, 161)))
        self.compare(path, COIL, ["I1 0 a AC 1", "V2 b 0 0"], ".ac dec 20 1k 1g", "a", 5e-3)
        self.compare(path, COIL, ["V1 s 0 PULSE(0 5 1u 10n 10n 2u 5u)", "R1 s a 1", "R2 b 0 10", "C2 b 0 1u"], ".tran 5n 20u 0 5n", "b", 5e-3)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_a_filter_with_two_ports(self):
        circuit = ["L1 a m 82n", "C1 m 0 56p", "L2 m n 82n", "R2 n b 0.3"]
        path = self.put("filter.s2p", file_text(FILTER, [1e6 * i for i in range(1, 501)]))
        for deck, analysis, limit in ((["V1 s 0 AC 1", "R1 s a 50", "R2 b 0 50"], ".ac dec 20 1meg 500meg", 5e-3), (["V1 s 0 AC 1", "R1 s a 20", "R2 b 0 1k"], ".ac dec 20 1meg 300meg", 2e-2),
                                      (["V1 s 0 PULSE(0 1 5n 2n 2n 40n 100n)", "R1 s a 50", "R2 b 0 50"], ".tran 0.2n 300n 0 0.2n", 1e-2), (["V1 s 0 1", "R1 s a 50", "R2 b 0 50"], ".op", 1e-3)):
            with self.subTest(analysis):
                self.compare(path, circuit, deck, analysis, "b", limit)

    def test_a_part_with_more_than_two_terminals_is_no_coil(self):
        """At most frequencies of these files, only the part between the ports counts. At the high ones, its capacitance to ground takes the signal."""
        def ends(farad):
            return chain(shunt(lambda f: 1 / (J * f * farad)), series(lambda f: 10 + J * f * 5e-9), shunt(lambda f: 1 / (J * f * farad)))
        path = self.put("ends.s2p", file_text(ends(1.5e-12), steps(1e6, 3e9, 201)))
        self.assertEqual((touchstone.way(touchstone.read(path)), touchstone.build(path, pins=2).how), ("ports", "ports"))
        for way, text in (("series", "a part between the two ports"), ("shunt", "a part from the line to ground")):
            with self.assertRaises(LookupError) as raised:
                touchstone.build(path, way)
            self.assertEqual(str(raised.exception), "The data of the file do not have the form of %s. Use it as: all ports, and their common ground." % text)
        made = touchstone.build(self.put("small.s2p", file_text(ends(0.08e-12), steps(1e6, 3e9, 201))))
        self.assertEqual((made.how, made.problem), ("series", ""))
        self.assertRegex(" ".join(made.notes), r"The file has more than a part between the two ports\. The model leaves out up to \d+(\.\d)? % of a signal\. Use the file as: all ports, and their common ground\.")
        self.assertEqual(touchstone.build(self.put("none.s2p", file_text(ends(1e-16), steps(1e6, 3e9, 201)))).notes[:0], [])

    def test_two_lines_with_crosstalk(self):
        """Four ports in one model that never gives energy: it follows the file in the whole band."""
        def lines(f):
            x = f / 1e10
            loss, turns = math.exp(-0.25 * math.sqrt(x) - 0.35 * x), [cmath.exp(-J * f * t) for t in (0.193e-9, 0.207e-9, 0.2e-9)]
            back = [x * (1 - (t * loss) ** 2) for t in turns]
            through, far, near = [0.97 * loss * t for t in turns], [0.024j * x * loss * t for t in turns], 0.024 * back[2]
            own = [0.084 * b * cmath.exp(-0.3j * x) for b in back]
            return [own[0], near, through[0], far[1]], [near, own[1], far[0], through[1]], [through[0], far[0], own[0], near], [far[1], through[1], near, own[1]]
        rows = ["%g " % f + "\n".join(" ".join("%.6g %.6g" % (s.real, s.imag) for s in map(complex, row)) for row in lines(f)) for f in (1e10 * i / 41 for i in range(1, 42))]
        made = touchstone.build(self.put("pair.s4p", "# HZ S RI R 50\n" + "\n".join(rows)))
        self.assertEqual((made.problem, [n for n in made.notes if "follows the file" in n]), ("", []))
        self.assertLess(made.error, 0.04)
        self.assertAlmostEqual(made.top / (2e10 * math.pi), 1, delta=0.001)

    def test_a_model_gives_no_energy_between_the_points_of_the_check(self):
        """A filter with little loss. The highest value of its first model is at 2.4 times the last frequency, far from the points that KiSpice looks at first."""
        network = chain(series(lambda f: 1 + J * f * 0.87e-9), shunt(lambda f: 1 + 1 / (J * f * 8.8e-12)), series(lambda f: 0.1 + J * f * 3.5e-9),
                        shunt(lambda f: 0.1 + 1 / (J * f * 2.1e-12)), series(lambda f: 0.1 + J * f * 4e-9))
        made = touchstone.build(self.put("ladder.s2p", s_text(lambda f: s_of(network(f)), [1e9 * i / 61 for i in range(1, 62)])), "ports")
        self.assertEqual((made.problem, made.notes), ("", []))
        self.assertLess(made.error, 0.02)
        top = 0.0
        for i in range(1, 4001):
            terms = rational._terms(made.fit.poles, J * 1e9 * i / 1000)
            cells = [sum(x * y for x, y in zip(row, terms)) for row in made.fit.rows]
            top = max(top, rational.singular([[cells[0], cells[1]], [cells[-2], cells[-1]]])[0][0])
        self.assertLess(top, 1 + 1e-6)

    def highest(self, made):
        """Return the highest value of S-parameters with two ports, with many points at each pole."""
        top = 0.0
        for w in sorted({abs(abs(p.imag) + p.real * x / 8) for p in made.fit.poles for x in range(-160, 161)}):
            terms = rational._terms(made.fit.poles, 1j * w)
            cells = [sum(x * y for x, y in zip(row, terms)) for row in made.fit.rows]
            top = max(top, rational.singular([[cells[0], cells[1]], [cells[-2], cells[-1]]])[0][0])
        return top

    def test_two_sharp_resonances_without_loss_give_no_energy(self):
        """The corrections do not end for this file. Then all values get smaller until none is above 1."""
        def tank(coil):
            return shunt(lambda f: 1 / (1 / (J * f * coil) + J * f * 3.2e-12))
        gap = series(lambda f: 1 / (J * f * 1.7e-15))
        network = chain(gap, tank(9.9e-9), gap, tank(9.9e-9 * 1.0056), gap)
        made = touchstone.build(self.put("tanks.s2p", s_text(lambda f: s_of(network(f)), [1.9e9 * i / 101 for i in range(1, 102)], 12)), "ports")
        self.assertEqual(made.problem, "")
        self.assertLess(self.highest(made), 1 + 1e-6)

    def test_a_part_without_loss_keeps_its_model(self):
        """The search between the points must not bend a model that follows the file."""
        def part(f):
            return 1 / (J * f * 2e-14 + 1 / (J * f * 1.3e-8 + 1 / (J * f * 3.3e-12)))
        made = touchstone.build(self.put("part.s2p", s_text(lambda f: s_of(series(part)(f)), [1.5e9 * i / 101 for i in range(1, 102)], 12)), "series")
        self.assertEqual(made.problem, "")
        self.assertLess(made.error, 1e-3)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_a_small_gain_of_a_passive_part_goes_away(self):
        """A cable that was measured with 1.5 % too much: with this gain, each reflection makes the voltage larger."""
        def cable(f):
            through = 1.015 * cmath.exp(-J * f * 1e-9)
            return 0.02, through, through, 0.02
        made = touchstone.build(self.put("cable.s2p", s_text(cable, [1e7 * i for i in range(1, 301)])))
        self.assertIn("The file has a small gain (up to 1.03), but the part is passive. The model has no gain.", made.notes)
        values, log, ok = ngrun.run("\n".join(["* t"] + made.lines + ["V1 s 0 PULSE(0 1 1n 0.1n 0.1n 2u)", "R1 s a 0.1", "R2 b 0 1meg", "X1 a b 0 sp_cable", ".tran 0.1n 1u 0 0.1n", ".end"]))
        self.assertTrue(ok, log)
        self.assertLess(max(abs(v) for v in values["b"]), 2.6)  # the open end makes the first step two times as large
        self.assertLess(max(abs(v - 1) for t, v in zip(values["time"], values["b"]) if t > 8e-7), 0.02)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_each_direction_has_its_own_gain(self):
        """Two amplifiers, and a part that lets almost nothing through: the small signal has one direction."""
        amplifier = "The part gives more power than it takes, as an amplifier does. The model has the gain of the file at all signal levels, and no supply current."
        for name, cells, still, notes in (("amp", (0.1, 3, 0.05, 0.2), [], [amplifier]), ("blocked", (0.1, 3, 0.05, 0.2), [0], [amplifier]), ("weak", (0.99, 0.015, 0, 0.99), [], [])):
            made = touchstone.build(self.put(name + ".s2p", s_text(lambda f: cells if f else (1, 0, 0, 1), still + steps(1e3, 1e9, 61))), "ports")
            self.assertEqual((made.notes, made.problem), (notes, ""))
            for deck, probe, want in ((["V1 s 0 AC 2", "R1 s a 50", "R2 b 0 50"], "b", cells[1]), (["V1 s 0 AC 2", "R1 s b 50", "R2 a 0 50"], "a", cells[2])):
                with self.subTest(name, probe=probe):
                    values, log, ok = ngrun.run("\n".join(["* t"] + made.lines + ["X1 a b 0 sp_" + name] + deck + [".ac lin 1 10meg 10meg", ".end"]))
                    self.assertTrue(ok, log)
                    self.assertAlmostEqual(abs(complex(*values[probe][0])), want, delta=0.001)

    @unittest.skipUnless(ngrun.available(), "needs ngspice")
    def test_the_value_at_0_hz_is_the_dc_resistance(self):
        def text(z):
            return s_text(lambda f: s_of(((1, z(f)), (0, 1))), [0] + steps(1e7, 3e9, 61))
        for name, z, ohm in (("choke", lambda f: 5 + J * f * 1e-6 / (1 + J * f * 1e-6 / 600), 5), ("other", lambda f: (1 if f else 5) + J * f * 1e-6 / (1 + J * f * 1e-6 / 600), 5), ("block", lambda f: ceramic(f) if f else 1e12, None)):
            with self.subTest(name):
                made = touchstone.build(self.put(name + ".s2p", text(z)))
                self.assertEqual((made.problem, [n for n in made.notes if "guess" in n or "capacitor" in n]), ("", []))
                values, log, ok = ngrun.run("\n".join(["* t"] + made.lines + ["I1 0 a 1u", "R1 a 0 1e7", "X1 a 0 sp_" + name, ".op", ".end"]))
                self.assertTrue(ok, log)
                self.assertAlmostEqual(values["a"][0], 1e-6 * (ohm or 1e7), delta=1e-8 if ohm else 0.1)

    def test_a_file_with_noise_gives_the_part_and_not_the_noise(self):
        numbers = random.Random(5)
        rows = ["# MHZ S RI R 50"]
        for f in steps(1e5, 1e9, 161):
            cells = [s + 1e-3 * complex(numbers.gauss(0, 1), numbers.gauss(0, 1)) for s in s_of(series(coil)(f))]
            rows.append("%.9g %s" % (f / 1e6, " ".join("%.6f %.6f" % (s.real, s.imag) for s in cells)))
        made = touchstone.build(self.put("noise.s2p", "\n".join(rows)))
        self.assertLessEqual(len(made.fit.poles), 5)
        off = [abs(made.fit.value(0, 2 * math.pi * f) / coil(f) - 1) for f in steps(1e5, 1e9, 60)]
        self.assertLess(max(off), 0.15)
        self.assertLess(sorted(off)[30], 0.01)
        self.assertRegex(" ".join(made.notes), r"The impedance in the file scatters by \d+ % near .* MHz\. The model follows its trend\.")

    def test_another_version_of_kispice_makes_the_circuit_again(self):
        """KiSpice keeps the circuits on the disk, but another version of the code can make a better one."""
        path, store = self.put("bead.s2p", file_text(series(bead), steps(1e6, 1e9, 61))), self.folder / "fits"
        two = lambda: [touchstone.build(path, store=store).fit is not None for _ in "12"]  # a circuit from the disk has no fit
        self.assertEqual(two(), [True, False])
        for name in ("__version__", "VERSION"):
            with self.subTest(name=name), mock.patch.object(touchstone, name, "0"):
                self.assertEqual(two(), [True, False])
        self.assertEqual(two(), [False, False])

    def test_a_file_without_a_model_is_refused(self):
        numbers = random.Random(1)
        rows = ["# GHZ S RI R 50"] + ["%d %.4f %.4f" % (f, numbers.uniform(-0.7, 0.7), numbers.uniform(-0.7, 0.7)) for f in range(1, 80)]
        self.assertRegex(touchstone.build(self.put("chaos.s1p", "\n".join(rows))).problem, r"^KiSpice finds no good model for this file\. The best one differs from it by up to \d+ %\.$")

    def test_a_failed_fit_has_no_notes(self):
        path = self.put("failed.s1p", s_text(lambda f: [0.1], [1e6, 1e6, 2e6, 3e6]))  # the duplicate adds a note too
        store = self.folder / "fits"
        problem = "KiSpice finds no good model for this file. The best one differs from it by up to 42 %."
        note = "The DC resistance (RDC) is a guess."
        failed = touchstone.Circuit(["1", "2"], [], {"RDC": "1"}, [note], "series", 0.42, 2 * math.pi * 3e6, problem)
        with mock.patch.object(touchstone, "_choose", return_value=failed) as choose:
            with self.subTest("new fit"):
                made = touchstone.build(path, store=store)
                self.assertEqual((made.problem, made.notes), (problem, []))
            with self.subTest("saved fit"):
                kept, = store.glob("*.json")
                old = json.loads(kept.read_text("utf-8"))
                old["notes"] = [note]
                kept.write_text(json.dumps(old), "utf-8")
                made = touchstone.build(path, store=store)
                self.assertEqual((made.problem, made.notes), (problem, []))
            choose.assert_called_once()


class Parts(Files):
    """A file at a part of the schematic."""

    def setUp(self):
        super().setUp()
        self.library = LtspiceLibrary()
        self.library._folders = []  # not the LTspice of this computer
        self.put("bead.s2p", file_text(series(bead), steps(1e6, 3e9, 61)))
        self.put("filter.s2p", file_text(FILTER, [1e6 * i for i in range(1, 501, 5)]))
        self.put("line.s2p", file_text(shunt(ceramic), steps(1e5, 6e9, 61)))
        self.put("three.s3p", "# GHz S RI R 50\n" + "\n".join("%g -0.333 0 0.666 0 0.666 0\n0.666 0 -0.333 0 0.666 0\n0.666 0 0.666 0 -0.333 0" % f for f in (0, 1, 2, 3)))

    def model(self, comp, path, **more):
        return bind(comp, dict(more, type="file", path=path), self.folder, self.library)

    def lines(self, comp, model):
        out = []
        model.write(Writer(comp.ref, comp.ref, lambda n: comp.pins[n].net or "nc" + n, out, lambda block: block.name), model)
        return out

    def test_the_ways_to_use_a_file(self):
        rows = lambda name: [(m["name"], m["pins"], m["best"]) for m in list_models(self.folder / name)]
        two, all_ = ["1", "2"], ["1", "2", "GND"]
        self.assertEqual(rows("bead.s2p"), [("series", two, True), ("shunt", two, False), ("ports", all_, False)])
        self.assertEqual(rows("filter.s2p"), [("ports", all_, True), ("series", two, False), ("shunt", two, False)])
        self.assertEqual(rows("three.s3p"), [("ports", ["1", "2", "3", "GND"], True)])

    def test_a_part_with_two_pins(self):
        comp = part(["", ""])
        model = self.model(comp, "bead.s2p")
        self.assertEqual((model.issue, model.mapping["pins"], model.mapping["rows"], model.two_pin), ("", ["1", "2"], [["1", "2"]], True))
        self.assertEqual((list(model.params), model.params["RDC"].unit), (["RDC"], "ohm"))
        self.assertAlmostEqual(model.params["RDC"].value, 0.15, delta=0.01)
        self.assertIn("the DC resistance (RDC) is a guess", " ".join(model.notes))
        self.assertEqual(self.lines(comp, model), ["X_X1 n0 n1 sp_bead"])
        model.params["RDC"].value = 0.2
        self.assertEqual(self.lines(comp, model), ["X_X1 n0 n1 sp_bead rdc=0.2"])

    def test_the_pins_of_a_part_with_ports(self):
        check = "The model has pin numbers without names. Check the pin table."
        for names, types, row, issue in ((["", ""], (), ["1", "2", ""], ""), (["IN", "GND", "OUT"], (), ["1", "3", "2"], ""), (["OUT", "GND", "VDD", "RFIN"], (), ["4", "1", "2"], ""),
                                         (["B", "E", "C"], (), ["1", "3", "2"], ""), (["", "GND", "", "GND"], (), ["1", "3", "2"], ""), (["", "", ""], (), ["1", "2", "3"], check),
                                         (["RF1", "GND", "NC", "RF2"], ("passive", "passive", "no_connect", "passive"), ["1", "4", "2"], "")):
            with self.subTest(names=names):
                comp = part(names, types)
                model = self.model(comp, "filter.s2p", name="ports")
                self.assertEqual((model.mapping["rows"], model.mapping["guess"], model.issue), ([row], True, issue))
                nodes = " ".join(comp.pins[n].net if n else "0" for n in row)
                self.assertEqual(self.lines(comp, model), ["X_X1 %s sp_filter" % nodes])
        mine = self.model(part(["", "", ""]), "filter.s2p", name="ports", pins=[["2", "3", ""]])
        self.assertEqual((mine.issue, mine.mapping["guess"]), ("", False))

    def test_a_part_with_two_pins_has_no_wrong_way_round(self):
        for names, file, name, guess in ((["", ""], "bead.s2p", "", False), (["A", "K"], "line.s2p", "shunt", False), (["", "", "", ""], "bead.s2p", "series", True), (["", ""], "bead.s2p", "ports", True)):
            with self.subTest(names=names, name=name):
                self.assertEqual(self.model(part(names), file, name=name).mapping["guess"], guess)

    def test_a_coil_whose_file_starts_like_a_capacitor(self):
        coil_ = lambda f: 0.02 + 1 / (1 / (J * f * 150e-9) + 1 / 36) + 1 / (J * f * 48e-9)
        self.put("odd.s2p", file_text(series(coil_), steps(1e6, 3e9, 201), 8))
        for ref, params, note in (("FB1", ["RDC"], "The file has a capacitor of 48 nF in series with the part. The model leaves it out, because the part conducts DC."),
                                  ("X1", [], "At its lowest frequency, 1 MHz, the file has the impedance of a capacitor, so the model blocks DC. For a part that conducts DC, use the reference FB, L or R."), ("C1", [], "")):
            with self.subTest(ref):
                comp = part(["", ""])
                comp.ref = ref
                model = self.model(comp, "odd.s2p")
                self.assertEqual((model.issue, list(model.params), [n for n in model.notes if "capacitor" in n]), ("", params, [note] if note else []))
                if params:
                    self.assertLess(model.params["RDC"].value, 0.06)  # at 1 MHz the coil has 0.045 ohm
                for given in (ref, ref[:-1].lower()):  # the symbol for KiCad has the same model
                    made = add_part(self.folder, self.library, "", "odd.s2p", ref=given)
                    self.assertEqual([n for n in made["notes"] if "capacitor" in n], [note] if note else [])
                    self.assertEqual("RDC=" in (self.folder / made["files"][0]).read_text("utf-8"), bool(params))
                    self.assertIn('(property "Reference" "%s"' % ref[:-1], (self.folder / made["files"][1]).read_text("utf-8"))

    def test_a_symbol_for_kicad(self):
        for file, name, pins, lines in (("bead.s2p", "", ["1", "2"], ["V1 a 0 1", "X1 a b bead RDC=1", "R1 b 0 1"]), ("bead.s2p", "ports", ["1", "2", "GND"], []),
                                        ("filter.s2p", "", ["1", "2", "GND"], ["V1 a 0 1", "X1 a b 0 filter", "R1 b 0 0.3"])):
            with self.subTest(file=file, name=name):
                made = add_part(self.folder, self.library, name, file)
                self.assertEqual([p["name"] for p in made["pins"]], pins)
                if lines and ngrun.available():
                    model = (self.folder / made["files"][0]).read_text("utf-8").splitlines()
                    got, log, ok = ngrun.run("\n".join(["* t"] + model + lines + [".op", ".end"]))
                    self.assertTrue(ok, log)
                    self.assertAlmostEqual(got["b"][0], 0.5, delta=0.02)

    @unittest.skipIf(os.name == "nt", "no file of Windows has such a name")
    def test_a_line_break_in_the_name_of_a_file_starts_no_command(self):
        name = "x\n.control\nshell echo\n.endc\n*.s2p"
        self.put(name, (self.folder / "bead.s2p").read_text("utf-8"))
        made = add_part(self.folder, self.library, "", name, ref="FB")
        text = (self.folder / made["files"][0]).read_text("utf-8")
        head = text[:text.index(".subckt")].splitlines()
        self.assertEqual((len(head), [line for line in head if line[0] != "*"], "\n.control" in text), (len(made["notes"]) + 2, [], False))

    def test_the_file_dialog_of_the_page_has_the_same_endings(self):
        text = (Path(attach.__file__).resolve().parents[1] / "web" / "js" / "parts.js").read_text("utf-8")
        found = re.search(r"const MODEL_ENDINGS = '([^']*)'", text)
        self.assertEqual(found and found.group(1).split(","), list(attach.MODEL_ENDINGS))

    def test_each_problem_has_a_name(self):
        self.put("bad.s2p", "# GHz S RI R 50\n1 0 0 0 0")
        self.put("short.s2p", "# GHz S RI R 50\n1 0 0 0 0 0 0 0 0\n2 0 0 0 0 0 0 0 0")
        self.put("zero.s2p", "# GHz H RI R 50\n1 0 0 1 0 1 0 1 0")
        self.put("exact.s2p", "# GHz S RI R 50\n" + "\n".join("%d 0.5 0 0.5 0 0.5 0 0.5 0" % f for f in (1, 2, 3, 4)))  # 100 ohm in the line: as a part to ground it has no value
        wrong = "The data of the file do not have the form of a part from the line to ground. Use it as: a part between the two ports."
        bad = {"bad.s2p": "Line 2 of the file does not fit: with 2 ports, each frequency has 9 numbers. Is the file complete?", "short.s2p": "The file has too few frequencies: 2. KiSpice needs 3 or more.",
               "zero.s2p": "KiSpice cannot make S-parameters from the numbers in line 2 of the file."}
        self.assertEqual({file: _models_of(self.folder / file)["error"] for file in bad}, bad)  # the page shows the list of all files, with the reason at a bad one
        for comp, path, name, issue in (*((part(["", ""]), file, "", reason) for file, reason in bad.items()), (part(["", ""]), "bead.s2p", "shunt", wrong), (part(["", ""]), "exact.s2p", "shunt", wrong),
                                        (part(["", ""]), "three.s3p", "series", "The file three.s3p cannot be used as 'series'. Use it as: ports."),
                                        (part(["", ""]), "exact.s2p", "all", "The file exact.s2p cannot be used as 'all'. Use it as: series, shunt, ports."),
                                        (part(["", ""]), "three.s3p", "", "These pins of the model have no pin of the part: 3. Set them in the pin table."),
                                        (part(["", ""]), "none.s2p", "", "KiSpice cannot read this model: none.s2p: ")):
            with self.subTest(path=path, name=name):
                model = self.model(comp, path, name=name)
                self.assertTrue(model.issue.startswith(issue), model.issue)
                self.assertNotIn(str(self.folder), model.issue)


if __name__ == "__main__":
    unittest.main()
