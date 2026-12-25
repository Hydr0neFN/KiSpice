"""Unpack a KiSpice problem report zip into tests/reports/NAME/.

Usage:
    python3 tests/from_report.py REPORT.zip NAME
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import List, Tuple

ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = Path(__file__).resolve().parent / "reports"
MAX_UNPACKED = 20 * 1024 * 1024  # 20 MB
_CHUNK = 64 * 1024
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ReportError(ValueError):
    """Raised when a report archive is refused."""


def _validate_name(name: str) -> str:
    if not name or name in (".", "..") or ".." in name or not _NAME_RE.fullmatch(name):
        raise ReportError("Invalid report name: %r. Use letters, digits, dots, dashes or underscores." % (name,))
    return name


def _validate_entry_path(raw: str) -> str:
    if not raw or "\x00" in raw:
        raise ReportError("Refused empty or invalid path in zip: %r" % (raw,))
    if raw.startswith("/") or raw.startswith("\\") or _DRIVE_RE.match(raw):
        raise ReportError("Refused absolute path in zip: %s" % raw)
    if PurePosixPath(raw).is_absolute() or PureWindowsPath(raw).is_absolute():
        raise ReportError("Refused absolute path in zip: %s" % raw)
    parts = raw.replace("\\", "/").split("/")
    if any(part == ".." for part in parts):
        raise ReportError("Refused parent path ('..') in zip: %s" % raw)
    return "/".join(part for part in parts if part and part != ".")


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


def _inspect_zip(zf: zipfile.ZipFile) -> Tuple[List[Tuple[zipfile.ZipInfo, str]], List[str]]:
    entries: List[Tuple[zipfile.ZipInfo, str]] = []
    total_header = 0
    deck_info: zipfile.ZipInfo | None = None

    for info in zf.infolist():
        if _is_link(info):
            raise ReportError("Refused link in zip: %s" % info.filename)
        if _is_special(info):
            raise ReportError("Refused special file in zip: %s" % info.filename)
        rel = _validate_entry_path(info.filename)
        if info.is_dir():
            continue
        if not rel:
            raise ReportError("Refused empty file path in zip: %r" % (info.filename,))
        if info.file_size < 0 or info.file_size > MAX_UNPACKED:
            raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
        total_header += info.file_size
        if total_header > MAX_UNPACKED:
            raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
        entries.append((info, rel))
        if rel.lower() == "deck.cir":
            deck_info = info

    omitted: List[str] = []
    if deck_info is not None:
        raw_parts: List[bytes] = []
        size = 0
        with zf.open(deck_info, "r") as stream:
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UNPACKED:
                    raise ReportError("Refused zip: unpacked size exceeds 20 MB limit.")
                raw_parts.append(chunk)
        omitted = find_omitted_models(b"".join(raw_parts).decode("utf-8", "replace"))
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
