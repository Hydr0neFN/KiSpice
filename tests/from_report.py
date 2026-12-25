"""Unpack a KiSpice problem report zip into tests/reports/NAME/.

Usage:
    python3 tests/from_report.py REPORT.zip NAME
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, List, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = Path(__file__).resolve().parent / "reports"
MAX_UNPACKED = 20 * 1024 * 1024  # 20 MB
MAX_ENTRIES = 500
_CHUNK = 64 * 1024
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_ALLOWED_FILES = frozenset({"report.txt", "log.txt", "deck.cir", "ngspice.txt", "bench.json", "files/error.txt"})
_ALLOWED_SUFFIXES = (".kicad_sch", ".kicad_pcb", ".kicad_pro")
_WIN_DEVICES = frozenset(
    {"NUL", "CON", "AUX", "PRN", "CONIN$", "CONOUT$"}
    | {"COM%d" % i for i in range(1, 10)}
    | {"LPT%d" % i for i in range(1, 10)}
)


class ReportError(ValueError):
    """Raised when a report archive is refused."""


def _validate_name(name: str) -> str:
    if not name or name in (".", "..") or ".." in name or not _NAME_RE.fullmatch(name):
        raise ReportError("Invalid report name: %r. Use letters, digits, dots, dashes or underscores." % (name,))
    return name


def _has_control(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _is_win_device(part: str) -> bool:
    stem = part.split(".", 1)[0].rstrip(" ").upper()
    return stem in _WIN_DEVICES


def _validate_entry_path(raw: str) -> str:
    if not raw or "\x00" in raw or _has_control(raw):
        raise ReportError("Refused invalid path in zip: %r" % (raw,))
    if raw.startswith("/") or raw.startswith("\\") or _DRIVE_RE.match(raw):
        raise ReportError("Refused absolute path in zip: %s" % raw)
    if PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute():
        raise ReportError("Refused absolute path in zip: %s" % raw)
    parts = raw.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        raise ReportError("Refused parent path ('..') in zip: %s" % raw)
    clean_parts = [part for part in parts if part and part != "."]
    for part in clean_parts:
        if part.startswith("."):
            raise ReportError("Refused hidden path component in zip: %s" % raw)
        if ":" in part:
            raise ReportError("Refused colon in zip path: %s" % raw)
        if any(ch in part for ch in '<>"|?*'):
            raise ReportError("Refused character that Windows does not permit in zip path: %s" % raw)
        if part.endswith((" ", ".")):
            raise ReportError("Refused trailing space or dot in zip path: %s" % raw)
        if _is_win_device(part):
            raise ReportError("Refused Windows device name in zip: %s" % raw)
    return "/".join(clean_parts)


def _is_allowed_file(rel: str) -> bool:
    if rel in _ALLOWED_FILES:
        return True
    parts = rel.split("/")
    if parts[0] == "files" and len(parts) >= 2:
        return parts[-1].lower().endswith(_ALLOWED_SUFFIXES)
    return False


def _is_allowed_dir(rel: str) -> bool:
    if not rel:
        return False
    return rel == "files" or rel.startswith("files/")


def _is_link(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def _is_special(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    kind = stat.S_IFMT(mode)
    return bool(kind and kind not in (stat.S_IFREG, stat.S_IFDIR))


def find_omitted_models(deck_text: str) -> List[str]:
    """Return the '* omitted model ...' lines found in deck.cir."""
    out: List[str] = []
    for line in deck_text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("* omitted model"):
            out.append(stripped)
    return out


def find_omitted_bench_models(bench_text: str) -> List[str]:
    """Return descriptions of omitted model entries found in bench.json."""
    try:
        data = json.loads(bench_text)
    except (ValueError, RecursionError):
        raise ReportError("Refused zip: cannot read bench.json.") from None
    out: List[str] = []

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "omitted" in obj and "sha256" in obj and isinstance(obj["omitted"], str):
                out.append("bench.json omitted model %s (sha256: %s)" % (obj["omitted"], obj["sha256"]))
                return
            for value in obj.values():
                _walk(value)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    _walk(data)
    return out


def _read_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    raw_parts: List[bytes] = []
    size = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(_CHUNK)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_UNPACKED:
                raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
            raw_parts.append(chunk)
    return b"".join(raw_parts).decode("utf-8", "replace")


def _inspect_zip(zf: zipfile.ZipFile) -> Tuple[List[Tuple[zipfile.ZipInfo, str]], List[str]]:
    infos = zf.infolist()
    if len(infos) > MAX_ENTRIES:
        raise ReportError("Refused zip: more than %d entries." % MAX_ENTRIES)

    entries: List[Tuple[zipfile.ZipInfo, str]] = []
    seen_lower: Set[str] = set()
    file_lowers: Set[str] = set()
    dir_lowers: Set[str] = set()
    total_header = 0
    deck_info: zipfile.ZipInfo | None = None
    bench_info: zipfile.ZipInfo | None = None

    for info in infos:
        if _is_link(info):
            raise ReportError("Refused link in zip: %s" % info.filename)
        if _is_special(info):
            raise ReportError("Refused special file in zip: %s" % info.filename)
        rel = _validate_entry_path(info.filename)
        if info.is_dir():
            if rel and not _is_allowed_dir(rel):
                raise ReportError("Refused unexpected folder in zip: %s" % info.filename)
            if rel:
                dir_lowers.add(rel.lower())
            continue
        if not rel:
            raise ReportError("Refused empty file path in zip: %r" % (info.filename,))
        if info.file_size < 0 or info.file_size > MAX_UNPACKED:
            raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
        total_header += info.file_size
        if total_header > MAX_UNPACKED:
            raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
        if not _is_allowed_file(rel):
            raise ReportError("Refused unexpected file in zip: %s" % info.filename)
        low = rel.lower()
        if low in seen_lower:
            raise ReportError("Refused duplicate entry in zip: %s" % rel)
        seen_lower.add(low)
        file_lowers.add(low)
        parts = low.split("/")
        for i in range(1, len(parts)):
            dir_lowers.add("/".join(parts[:i]))
        entries.append((info, rel))
        if low == "deck.cir":
            deck_info = info
        elif low == "bench.json":
            bench_info = info

    overlap = file_lowers & dir_lowers
    if overlap:
        raise ReportError("Refused conflicting file and folder name in zip: %s" % sorted(overlap)[0])

    omitted: List[str] = []
    if deck_info is not None:
        omitted.extend(find_omitted_models(_read_entry(zf, deck_info)))
    if bench_info is not None:
        omitted.extend(find_omitted_bench_models(_read_entry(zf, bench_info)))
    return entries, omitted


def import_report(zip_path: Path, name: str, dest_root: Path = REPORTS_DIR) -> Path:
    """Validate and extract REPORT.zip into dest_root/NAME/.

    Refuses absolute paths, '..', links, archives over 20 MB unpacked,
    and reports whose deck.cir omits models.
    """
    safe_name = _validate_name(name)
    target = Path(dest_root) / safe_name
    if target.exists():
        raise ReportError("Target already exists: %s" % target)

    with zipfile.ZipFile(zip_path, "r") as zf:
        if any(info.flag_bits & 0x1 for info in zf.infolist()):
            raise ReportError("Refused encrypted zip.")
        if any(info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for info in zf.infolist()):
            raise ReportError("Refused zip: unknown compression method.")
        entries, omitted = _inspect_zip(zf)
        if omitted:
            lines = ["Report cannot run without the missing model text:"]
            lines.extend("  " + line for line in omitted)
            lines.append("Ask for a report with --files or --models. No test was added.")
            raise ReportError("\n".join(lines))

        dest_root = Path(dest_root)
        dest_root.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix=".report-", dir=str(dest_root)))
        try:
            tmp_resolved = tmp_dir.resolve()
            total = 0
            for info, rel in entries:
                out_path = (tmp_dir / rel).resolve()
                try:
                    out_path.relative_to(tmp_resolved)
                except ValueError:
                    raise ReportError("Refused path outside target folder: %s" % info.filename)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(out_path, "wb") as dst:
                    while True:
                        chunk = src.read(_CHUNK)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_UNPACKED:
                            raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
                        dst.write(chunk)
            os.replace(tmp_dir, target)
        except Exception:
            shutil.rmtree(tmp_dir, ignore_errors=True)
            raise
    return target


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unpack a problem report zip into tests/reports/NAME/.")
    parser.add_argument("report", metavar="REPORT.zip", help="Path to the report zip file.")
    parser.add_argument("name", metavar="NAME", help="Folder name under tests/reports/.")
    args = parser.parse_args(argv)
    try:
        target = import_report(Path(args.report), args.name)
    except (ReportError, zipfile.BadZipFile, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print("Added report test in %s" % target)
    return 0


if __name__ == "__main__":
    sys.exit(main())
