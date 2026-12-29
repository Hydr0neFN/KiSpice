"""Keep the project of a stranger from starting a program through ngspice.

ngspice runs commands that stand in a circuit (.control, "*#", a title "*ng_script"), reads other files (.include), and has models that start a program
or load a library. So a line gets in only when KiSpice knows its form. ngspice gets the joined lines that were tested, without a comment.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Iterable, List, Sequence, Set, Tuple, Union

MAX_FILE = 64 * 1024 * 1024
TITLE = "* KiSpice"
IS_WINDOWS = os.name == "nt"

# What a model file may hold, and what a deck holds besides.
MODEL_WORDS = frozenset(".subckt .ends .model .param .params .func .ic .nodeset .global .if .elseif .else .endif".split())
DECK_WORDS = MODEL_WORDS | {".option", ".options", ".temp", ".save"}
COMMANDS = ("op", "tran", "ac", "dc", "noise", "alter", "optran")

# Options that change the numbers of a simulation. ngspice takes any other name as a variable of its command language.
OPTIONS = frozenset("""
    absdv abstol autopartial badmos3 bypass chgtol convabsstep convlimit convstep copynodesets cshunt defad defas defl defm defw epsmin gmin gminfactor
    gminsteps gshunt indverbosity interp itl1 itl2 itl3 itl4 itl5 itl6 keepopinfo klu klu_memgrow_factor maxevtiter maxopalter maxord maxwarns method
    minbreak nodedamping noinit noopac noopalter noopiter numdgt oldlimit pivrel pivtol ramptime reldv reltol rshunt savecurrents scale seed sparse
    srcsteps temp tnom trtol trytocompact vntol xmu""".split())

# The code models that use no file. After them, the devices of ngspice and the types of PSpice that ngspice converts.
CODE_MODELS = frozenset("""
    climit d_dt delay divide gain hyst ilimit int limit mult multi_input_pwl oneshot pwl pwlts s_xfer sine slew spice2poly square summer triangle
    adc_bridge bidi_bridge dac_bridge d_and d_buffer d_dff d_dlatch d_fdiv d_genlut d_inverter d_jkff d_lut d_nand d_nor d_open_c d_open_e d_or d_osc
    d_pulldown d_pullup d_pwm d_ram d_srff d_srlatch d_tff d_to_real d_tristate d_xnor d_xor real_delay real_gain real_to_v
    aswitch capacitoric cmeter core inductoric lcouple lmeter memristor potentiometer pswitch seegen sidiode zener cpline cpmlin mlin msopen tline
    """.split())
MODEL_TYPES = CODE_MODELS | frozenset("""
    r res c cap l ind d npn pnp lpnp njf pjf nmf pmf nhfet phfet nmos pmos nsoi psoi vdmos vdmosn vdmosp sw csw vswitch iswitch urc ltra txl cpl
    ugate utgate ueff ugff udly uio
    """.split())
# These code models read a file. full_paths() gives its full name, and check_file() must permit it.
FILE_TYPES = frozenset("filesource xfer d_source d_state table2d table3d".split())

# ngspice splits a name at = ( ) and a comma, and some systems see a blank in a character that is not ASCII. Such a name could hide a model type.
_NAME = r"[!#-&*+\-./0-:<>-_a-z|~]+"
_PART = re.compile(r"[a-z](?:%s)?(?=[ \t]|$)" % _NAME, re.A | re.I)
_MODEL = re.compile(r"\.model[ \t]+%s[ \t]+(?:ako:[ \t]*%s[ \t]+)?([a-z]\w*)(?=[ \t(]|$)" % (_NAME, _NAME), re.A | re.I)
_FILE = re.compile(r'(file[ \t]*=[ \t]*")([^"{}]+)"', re.I)
_OPTION = re.compile(r"(\w+)(?:=[\w.+\-*/{}]*)?", re.A)
_COMMAND = re.compile(r"(?:%s)(?: [\w .+\-=]*)?" % "|".join(c for c in COMMANDS if c != "noise"), re.A)
_NOISE_NUM = r"(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
_NOISE_COMMAND = re.compile(
    r"noise v\([a-z0-9_]+(?:,[a-z0-9_]+)?\) [vi][a-z0-9_]* (?:dec|oct|lin) [1-9]\d* %s %s(?: [1-9]\d*)?" % (_NOISE_NUM, _NOISE_NUM),
    re.A,
)


class Refused(ValueError):
    """The circuit holds something that KiSpice does not give to ngspice."""


_CHARS = {
    0xB5: "u", 0x3BC: "u", 0x3A9: "Ohm", 0x2126: "Ohm", 0xB0: "deg",
    0xA0: " ", 0x2007: " ", 0x202F: " ", 0x2009: " ", 0xFEFF: "", 0x200B: "",
    0x2013: "-", 0x2212: "-", 0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"',
}


def normalize(text: str) -> str:
    """Replace micro, ohm, degree and typographic characters by ASCII. ngspice stops at them, or it reads 1\u03bc as 1."""
    return text if text.isascii() else text.translate(_CHARS)


def join_lines(text: str) -> List[str]:
    """Return logical lines: continuation lines are joined and comments are removed."""
    out: List[str] = []
    for raw in re.split(r"\r\n|\r|\n", text):
        line = raw.split(";", 1)[0].strip()
        if not line or line[0] == "*":
            continue
        if line[0] == "+" and out:
            out[-1] += " " + line[1:].strip()
        else:
            out.append(line)
    return out


def safe_lines(text: str, more: Iterable[str] = ()) -> Tuple[List[str], List[str]]:
    """Return the lines of a model text that define a circuit, and the lines that were removed. more holds other statements to keep."""
    keep: List[str] = []
    dropped: List[str] = []
    control = False
    for line in join_lines(text):
        word = line.split(None, 1)[0].lower()
        control = control or word.startswith(".control")
        if control or not (word in MODEL_WORDS or word in more or re.match(r"[a-z]", word)):
            dropped.append(line[:80])
        else:
            keep.append(line)
        control = control and not word.startswith(".endc")
    return keep, dropped


def split_options(line: str) -> Tuple[List[str], List[str]]:
    """Return the options of a line that a deck may hold, and the others."""
    words = re.sub(r"[ \t]*=[ \t]*", "=", line).split()[1:]
    good = [w for w in words if _OPTION.fullmatch(w) and w.split("=")[0].lower() in OPTIONS]
    return good, [w for w in words if w not in good]


def fault(line: str) -> str:
    """Return why ngspice must not get this line, or "" for a good line."""
    if not line:
        return ""
    if line[-1] == "\\":
        return "a backslash at its end hides the start of the next line"
    if line[0] != ".":
        return "" if _PART.match(line) else "it does not start with the name of a part"
    word = re.split(r"[ \t]", line, maxsplit=1)[0].lower()
    if word not in DECK_WORDS:
        return "KiSpice does not know the statement %s" % word
    if word in (".option", ".options"):
        bad = split_options(line)[1]
        return "KiSpice does not know the option %s" % bad[0] if bad else ""
    if word == ".model":
        found = _MODEL.match(line)
        kind = found.group(1).lower() if found else ""
        if found and kind in FILE_TYPES:
            return _file_fault(line[found.end():])
        if kind in ("d_process", "d_cosim"):
            return "a model of the type %s can start a program" % kind
        if kind not in MODEL_TYPES:
            return "KiSpice does not know this type of model"
    return ""


_trusted: Set[str] = set()  # the file servers that the user named


def trust(path: Union[str, Path]) -> None:
    """Permit the computer in a path that the user gave, such as a project on a file server. Never call this with a name from a project."""
    host = network_host(path).lower()
    if host not in ("", "?", "."):
        _trusted.add(host)


def guarded() -> bool:
    """Return whether KiSpice refuses files on another computer. Only Windows sends a login by itself, and the user can switch the guard off."""
    return IS_WINDOWS and os.environ.get("KISPICE_NETWORK_FILES") != "1"


def network_host(path: Union[str, Path]) -> str:
    """Return the host of a Windows network path, or "". Pure string work: no file access."""
    if not IS_WINDOWS:
        return ""
    text = str(path).replace("\0", " ").strip().replace("/", "\\")
    if text.startswith("\\??\\"):  # the same as \\?\
        text = "\\\\?\\" + text[4:]
    if not text.startswith("\\\\"):
        return ""
    rest = text[2:].lstrip("\\")
    if not rest:
        return ""
    head, _, tail = rest.partition("\\")
    if head in ("?", "."):
        if tail.upper().startswith("UNC\\"):
            return tail[4:].lstrip("\\").split("\\", 1)[0] or head
        if re.match(r"^[A-Za-z]:(?:\\|$)", tail) and not re.search(r"\\\s*\.", tail):  # \\.\C:\..\UNC\server leaves the drive
            return ""
        return head
    return head


def foreign_host(path: Union[str, Path]) -> str:
    """Return the host of a path that KiSpice must not open, or ""."""
    host = network_host(path)
    return host if host and guarded() and host.lower() not in _trusted else ""


def refuse_network(path: Union[str, Path]) -> None:
    """Raise Refused when path is on another computer on Windows, and the user did not name that computer."""
    if foreign_host(path):
        raise Refused(
            "%s is on another computer. KiSpice does not open it, because Windows would send your login to that computer. "
            "Copy the file into the project, or set KISPICE_NETWORK_FILES=1 when you trust it." % path
        )


def _file_fault(text: str) -> str:
    if "file" in _FILE.sub("", text).lower():
        return "KiSpice cannot read the name of its file"
    for _, name in _FILE.findall(text):
        try:
            refuse_network(name)
        except Refused as exc:
            return str(exc).rstrip(".")
        if not os.path.isabs(name):
            return "the name of its file %s is not a full path" % name
        try:
            check_file(name)
        except OSError:
            return "its file %s cannot be read" % name
        except ValueError as exc:
            return str(exc).rstrip(".")
    return ""


def full_paths(line: str, folder: Path) -> str:
    """Give the file of a code model its full name: ngspice runs in a folder of its own."""
    found = _MODEL.match(line)
    if not found or found.group(1).lower() not in FILE_TYPES:
        return line

    def join(m: "re.Match[str]") -> str:
        name = m.group(2)
        if network_host(name):
            return m.group(0)
        return '%s%s"' % (m.group(1), (folder / name).as_posix())

    return _FILE.sub(join, line)


def first_fault(lines: Iterable[str]) -> str:
    """Return the first reason why ngspice must not get these lines, or ""."""
    return next(filter(None, map(fault, lines)), "")


def check_deck(deck: Sequence[str]) -> List[str]:
    """Return the deck that ngspice may get, or raise Refused. The first line is the title. It can hold any text, so a fixed title replaces it."""
    lines = join_lines(normalize("\n".join(deck[1:])))
    if lines and lines[-1].lower() == ".end":
        lines.pop()
    for i, line in enumerate(lines):
        problem = fault(line)
        if problem:
            raise Refused("KiSpice does not run this circuit, because of the line %r: %s." % (line[:100], problem))
        # Without a blank before "(", an old ngspice takes the type for a function that .func can change.
        lines[i] = _MODEL.sub(r"\g<0> ", line, count=1)
    return [TITLE] + lines + [".end"]


def check_commands(commands: Sequence[str]) -> List[str]:
    """Return the commands, or raise Refused."""
    for text in commands:
        if not (_NOISE_COMMAND.fullmatch(text) if text.startswith("noise") else _COMMAND.fullmatch(text)):
            raise Refused("KiSpice does not run the command %r." % text[:100])
    return list(commands)


def check_file(path: Union[str, Path]) -> os.stat_result:
    """Return the size and the time of a normal file of 64 MiB or less. The project can name a pipe or a device, and reading that has no end."""
    refuse_network(path)
    info = os.stat(str(path))
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("%s is not a file." % Path(path).name)
    if info.st_size > MAX_FILE:
        raise ValueError("%s is larger than 64 MiB." % Path(path).name)
    return info


def read_text(path: Union[str, Path], errors: str = "strict") -> str:
    """Return the text of a UTF-8 file that check_file permits."""
    check_file(path)
    return Path(path).read_text(encoding="utf-8", errors=errors)
