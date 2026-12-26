"""Export a KiCad project folder from a git revision using safe plumbing only."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple

from .schematic import find_root

MAX_FILES = 5000
MAX_BYTES = 500 * 1024 * 1024
MAX_RECORD = 64 * 1024
MAX_RECORDS = 4 * MAX_FILES
TIMEOUT = 30.0
BATCH_TIMEOUT = 120.0
CHUNK = 65536
_BAD_CHARS = frozenset('<>:"|?*\\')
_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + ["COM%d" % i for i in range(1, 10)]
    + ["LPT%d" % i for i in range(1, 10)]
)
_AUTHOR_RE = re.compile(r"^author .+? (\d+) ([+-]\d{4})$", re.M)
_COMMITTER_RE = re.compile(r"^committer .+? (\d+) ([+-]\d{4})$", re.M)


class RevisionError(ValueError):
    """A git revision could not be read or exported safely."""


@dataclass
class ExportedRevision:
    """A project folder exported from one git commit into a temporary directory."""

    folder: Path
    root: Path
    commit: str
    rev: str
    files: Set[str] = field(default_factory=set)
    skipped_links: int = 0
    skipped_submodules: int = 0
    notes: List[str] = field(default_factory=list)


def _is_within(path: str, base: str) -> bool:
    p = os.path.normcase(path)
    b = os.path.normcase(base)
    try:
        return os.path.commonpath([p, b]) == b
    except ValueError:
        return False


def _git_env() -> Dict[str, str]:
    env = dict(os.environ)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        env.pop(name, None)  # a git hook sets them, and they would point git at another repository
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = "none"
    return env


def _git_args(git: str, args: Sequence[str]) -> List[str]:
    return [
        git,
        "-c", "core.fsmonitor=false",
        "-c", "core.hooksPath=%s" % os.devnull,
        "-c", "core.quotepath=false",
        *args,
    ]


def find_git(project_folder: Optional[Path] = None) -> str:
    """Find git on PATH, refusing any executable inside the project folder or current folder."""
    found = shutil.which("git")
    if not found:
        raise RevisionError("Git is not installed.")
    abs_found = os.path.abspath(found)
    real_found = os.path.realpath(abs_found)
    forbidden = [Path.cwd()]
    if project_folder is not None:
        forbidden.append(Path(project_folder))
    for folder in forbidden:
        abs_dir = os.path.abspath(str(folder))
        real_dir = os.path.realpath(str(folder))
        if _is_within(abs_found, abs_dir) or _is_within(real_found, real_dir):
            raise RevisionError("Refused git executable inside the project or current folder.")
    return abs_found


def _run_git(
    git: str,
    args: Sequence[str],
    cwd: Path,
    input_bytes: Optional[bytes] = None,
    timeout: float = TIMEOUT,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            _git_args(git, args),
            cwd=str(cwd),
            env=_git_env(),
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        raise RevisionError("Git took too long to answer.") from None
    except OSError as exc:
        raise RevisionError("Could not start git: %s." % exc) from None


def _check_rev(rev: str) -> str:
    text = (rev or "").strip()
    if not text:
        raise RevisionError("Git revision must not be empty.")
    if text.startswith("-"):
        raise RevisionError("Git revision must not start with '-'.")
    if any(ch in text for ch in ("\x00", "\r", "\n")):
        raise RevisionError("Invalid git revision.")
    return text


def _check_path(rel: str) -> Optional[Path]:
    """Validate one POSIX path relative to the exported folder.

    Raises RevisionError for traversal or empty paths. Returns None for names
    that Windows cannot store, so the caller can skip them with a note.
    """
    if not rel or "\x00" in rel:
        raise RevisionError("Unsafe path in git tree: %r." % rel)
    if rel.startswith("/") or rel.startswith("\\"):
        raise RevisionError("Absolute path in git tree is not allowed: %r." % rel)
    parts = rel.split("/")
    for part in parts:
        if not part or part in (".", ".."):
            raise RevisionError("Unsafe path in git tree: %r." % rel)
    for ch in rel:
        if ord(ch) < 32 or ch in _BAD_CHARS:
            return None
    for part in parts:
        if part.endswith((" ", ".")):
            return None
        stem = part.split(".", 1)[0].rstrip(" ").upper()
        if stem in _RESERVED:
            return None
    return Path(*parts)


def _repo_info(git: str, folder: Path) -> Tuple[Path, str]:
    top = _run_git(git, ["rev-parse", "--show-toplevel"], cwd=folder)
    if top.returncode != 0:
        raise RevisionError("This folder is not in a git repository.")
    repo_root = Path(top.stdout.decode("utf-8", "replace").rstrip("\r\n")).resolve()
    if not _is_within(os.path.realpath(str(folder)), os.path.realpath(str(repo_root))):
        raise RevisionError("This folder is not in its own git repository.")
    pref = _run_git(git, ["rev-parse", "--show-prefix"], cwd=folder)
    if pref.returncode != 0:
        raise RevisionError("This folder is not in a git repository.")
    prefix = pref.stdout.decode("utf-8", "replace").rstrip("\r\n")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return repo_root, prefix


def _verify_commit(git: str, cwd: Path, rev: str) -> str:
    clean = _check_rev(rev)
    proc = _run_git(git, ["rev-parse", "--verify", "--end-of-options", "%s^{commit}" % clean], cwd=cwd)
    if proc.returncode != 0:
        raise RevisionError("Unknown git revision: %s." % clean)
    return proc.stdout.decode("ascii", "replace").strip()


def _rmtree(path: Path) -> None:
    def _on_error(func, target, exc_info):  # type: ignore[no-untyped-def]
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            pass

    if path.exists():
        shutil.rmtree(str(path), onerror=_on_error)


def _iter_nul_records(stream: object) -> Iterator[bytes]:
    """Yield NUL-terminated records from a binary stream with bounded record size and count."""
    buf = bytearray()
    count = 0
    max_records = 4 * MAX_FILES
    while True:
        chunk = stream.read(CHUNK)  # type: ignore[attr-defined]
        if not chunk:
            break
        start = 0
        while True:
            idx = chunk.find(b"\x00", start)
            if idx < 0:
                if len(buf) + len(chunk) - start > MAX_RECORD:
                    raise RevisionError("Git tree record exceeds %d bytes." % MAX_RECORD)
                buf.extend(chunk[start:])
                break
            if len(buf) + idx - start > MAX_RECORD:
                raise RevisionError("Git tree record exceeds %d bytes." % MAX_RECORD)
            buf.extend(chunk[start:idx])
            if buf:
                count += 1
                if count > max_records:
                    raise RevisionError("Revision has too many git tree entries.")
                yield bytes(buf)
                buf.clear()
            start = idx + 1
    if buf:
        count += 1
        if count > max_records:
            raise RevisionError("Revision has too many git tree entries.")
        yield bytes(buf)


def _parse_tree_stream(stream: object, prefix: str) -> Tuple[List[Tuple[str, str, Path]], int, int, List[str]]:
    entries: List[Tuple[str, str, Path]] = []
    skipped_links = 0
    skipped_submodules = 0
    skipped_names: List[str] = []
    for rec in _iter_nul_records(stream):
        meta_b, sep, path_b = rec.partition(b"\t")
        if not sep:
            continue
        meta = meta_b.decode("ascii", "replace").split(" ")
        if len(meta) != 3:
            continue
        mode, obj_type, sha = meta
        full = path_b.decode("utf-8", "replace")
        if prefix:
            if not full.startswith(prefix):
                continue
            rel = full[len(prefix):]
        else:
            rel = full
        if mode == "120000":
            skipped_links += 1
            continue
        if mode == "160000":
            skipped_submodules += 1
            continue
        if obj_type != "blob":
            continue
        rel_path = _check_path(rel)
        if rel_path is None:
            skipped_names.append(rel)
            continue
        if len(entries) >= MAX_FILES:
            raise RevisionError("Revision has more than %d files." % MAX_FILES)
        entries.append((sha, rel, rel_path))
    return entries, skipped_links, skipped_submodules, skipped_names


def _read_tree(
    git: str,
    cwd: Path,
    commit: str,
    prefix: str,
    clean_rev: str,
) -> Tuple[List[Tuple[str, str, Path]], int, int, List[str]]:
    ls_args = ["ls-tree", "--full-tree", "-r", "-z", commit]
    if prefix:
        ls_args += ["--", prefix.rstrip("/")]
    timed_out = threading.Event()
    try:
        proc = subprocess.Popen(
            _git_args(git, ls_args),
            cwd=str(cwd),
            env=_git_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
    except OSError as exc:
        raise RevisionError("Could not start git: %s." % exc) from None

    def _kill() -> None:
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(TIMEOUT, _kill)
    timer.daemon = True
    timer.start()
    try:
        assert proc.stdout is not None
        result = _parse_tree_stream(proc.stdout, prefix)
        code = proc.wait(timeout=max(1.0, TIMEOUT))
        if timed_out.is_set():
            raise RevisionError("Git took too long to answer.")
        if code != 0:
            raise RevisionError("Could not read files of git revision %s." % clean_rev)
        return result
    except subprocess.TimeoutExpired:
        _kill()
        proc.wait()
        raise RevisionError("Git took too long to answer.") from None
    finally:
        timer.cancel()
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except OSError:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass


def _drain(stream: object, remaining: int, rel: str) -> None:
    while remaining > 0:
        chunk = stream.read(min(CHUNK, remaining))  # type: ignore[attr-defined]
        if not chunk:
            raise RevisionError("Git stopped while reading %s." % rel)
        remaining -= len(chunk)


def _extract_blobs(
    git: str,
    cwd: Path,
    dest: Path,
    tmp_root: Path,
    entries: Sequence[Tuple[str, str, Path]],
) -> Tuple[int, Set[str], List[str]]:
    if not entries:
        return 0, set(), []
    tmp_real = os.path.realpath(str(tmp_root))
    timed_out = threading.Event()
    try:
        proc = subprocess.Popen(
            _git_args(git, ["cat-file", "--batch"]),
            cwd=str(cwd),
            env=_git_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            shell=False,
        )
    except OSError as exc:
        raise RevisionError("Could not start git: %s." % exc) from None

    def _kill() -> None:
        timed_out.set()
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(BATCH_TIMEOUT, _kill)
    timer.daemon = True
    timer.start()
    total = 0
    written: Set[str] = set()
    skipped: List[str] = []
    try:
        assert proc.stdin is not None and proc.stdout is not None
        for sha, rel, rel_path in entries:
            if timed_out.is_set():
                raise RevisionError("Git took too long to export files.")
            proc.stdin.write((sha + "\n").encode("ascii"))
            proc.stdin.flush()
            header = proc.stdout.readline()
            if not header:
                if timed_out.is_set():
                    raise RevisionError("Git took too long to export files.")
                raise RevisionError("Git stopped before returning %s." % rel)
            parts = header.decode("ascii", "replace").strip().split(" ")
            if len(parts) != 3 or parts[1] != "blob":
                raise RevisionError("Git object %s is not a readable file." % sha[:12])
            size = int(parts[2])
            if size < 0 or total + size > MAX_BYTES:
                raise RevisionError("Revision exceeds the limit of %d MB." % (MAX_BYTES // (1024 * 1024)))
            target = dest / rel_path
            target_real = os.path.realpath(str(target))
            if not _is_within(target_real, tmp_real) or target_real == tmp_real:
                raise RevisionError("Refused path outside the temporary folder: %r." % rel)
            remaining = size
            failed = False
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("wb") as out:
                    while remaining > 0:
                        chunk = proc.stdout.read(min(CHUNK, remaining))
                        if not chunk:
                            raise RevisionError("Git stopped while reading %s." % rel)
                        out.write(chunk)
                        remaining -= len(chunk)
            except OSError:
                failed = True
                _drain(proc.stdout, remaining, rel)
                try:
                    if target.exists():
                        target.unlink()
                except OSError:
                    pass
            trail = proc.stdout.read(1)
            if trail != b"\n":
                raise RevisionError("Unexpected git output after %s." % rel)
            if failed:
                skipped.append(rel)
            else:
                written.add(rel)
                total += size
        proc.stdin.close()
        err = proc.stderr.read() if proc.stderr is not None else b""
        remaining_time = max(1.0, TIMEOUT)
        code = proc.wait(timeout=remaining_time)
        if timed_out.is_set():
            raise RevisionError("Git took too long to export files.")
        if code != 0:
            text = err.decode("utf-8", "replace").strip()
            raise RevisionError("Git failed to export files: %s" % (text or "unknown error"))
        return total, written, skipped
    except subprocess.TimeoutExpired:
        _kill()
        proc.wait()
        raise RevisionError("Git took too long to export files.") from None
    finally:
        timer.cancel()
        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except OSError:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass


def _collect_outside(folder: Path, outside: Sequence[Path]) -> List[Tuple[str, str]]:
    """Return (real_path, rel_to_folder_posix) for regular files outside folder on the same drive."""
    folder_real = os.path.realpath(str(folder))
    out: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    for path in outside:
        real = os.path.realpath(str(path))
        key = os.path.normcase(real)
        if key in seen:
            continue
        if _is_within(real, folder_real):
            continue
        try:
            os.path.commonpath([os.path.normcase(folder_real), key])
        except ValueError:
            continue
        try:
            st = os.lstat(real)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        seen.add(key)
        rel_label = os.path.relpath(real, folder_real).replace("\\", "/")
        out.append((real, rel_label))
    return out


def _copy_outside(items: Sequence[Tuple[str, str]], ancestor: str, tmp_root: Path, used_bytes: int) -> List[str]:
    """Copy outside files into tmp_root relative to ancestor within the MAX_BYTES budget."""
    tmp_real = os.path.realpath(str(tmp_root))
    total = used_bytes
    copied: List[str] = []
    for real, label in items:
        rel_to_a = os.path.relpath(real, ancestor)
        target = tmp_root / rel_to_a
        target_real = os.path.realpath(str(target))
        if not _is_within(target_real, tmp_real) or target_real == tmp_real:
            raise RevisionError("Refused path outside the temporary folder: %r." % label)
        size = os.path.getsize(real)
        if total + size > MAX_BYTES:
            raise RevisionError("Revision exceeds the limit of %d MB." % (MAX_BYTES // (1024 * 1024)))
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(real, "rb") as src, target.open("wb") as dst:
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_BYTES:
                    raise RevisionError("Revision exceeds the limit of %d MB." % (MAX_BYTES // (1024 * 1024)))
                dst.write(chunk)
        copied.append(label)
    return copied


def _format_list(items: Sequence[str], limit: int = 8) -> str:
    shown = ", ".join(items[:limit])
    if len(items) > limit:
        return "%s and %d more" % (shown, len(items) - limit)
    return shown


def missing_files(folder: Path, exported_files: Iterable[str], expected_files: Iterable[Path]) -> List[str]:
    """Return project-local files from expected_files that are absent in exported_files."""
    base = os.path.realpath(str(folder))
    have = set(exported_files)
    missing: List[str] = []
    seen: Set[str] = set()
    for path in expected_files:
        real = os.path.realpath(str(path))
        if not _is_within(real, base) or not os.path.isfile(real):
            continue
        rel = os.path.relpath(real, base).replace("\\", "/")
        if rel not in have and rel not in seen:
            seen.add(rel)
            missing.append(rel)
    return sorted(missing)


@contextmanager
def export_revision(project_path: Path, rev: str, outside: Sequence[Path] = ()) -> Iterator[ExportedRevision]:
    """Export the project folder at git revision rev into a temporary directory and remove it afterwards."""
    clean_rev = _check_rev(rev)
    root = find_root(Path(project_path))
    folder = root.parent
    git = find_git(folder)
    _repo_root, prefix = _repo_info(git, folder)
    commit = _verify_commit(git, folder, clean_rev)
    entries, skipped_links, skipped_submodules, skipped_names = _read_tree(git, folder, commit, prefix, clean_rev)
    notes: List[str] = []
    if skipped_links:
        notes.append("Skipped %d symbolic link%s in revision %s." % (skipped_links, "" if skipped_links == 1 else "s", clean_rev))
    if skipped_submodules:
        notes.append("Skipped %d submodule%s in revision %s." % (skipped_submodules, "" if skipped_submodules == 1 else "s", clean_rev))

    outside_items = _collect_outside(folder, outside)
    tmp = Path(tempfile.mkdtemp(prefix="kispice-rev-"))
    try:
        if outside_items:
            folder_real = os.path.realpath(str(folder))
            ancestor = os.path.commonpath([folder_real] + [real for real, _ in outside_items])
            proj_dest = tmp / os.path.relpath(folder_real, ancestor)
            proj_dest.mkdir(parents=True, exist_ok=True)
        else:
            ancestor = ""
            proj_dest = tmp

        used_bytes, written, write_skipped = _extract_blobs(git, folder, proj_dest, tmp, entries)
        all_skipped = skipped_names + write_skipped
        if all_skipped:
            n = len(all_skipped)
            notes.append(
                "Skipped %d %s whose %s this computer cannot store: %s."
                % (n, "file" if n == 1 else "files", "name" if n == 1 else "names", _format_list(all_skipped))
            )
        if outside_items:
            copied = _copy_outside(outside_items, ancestor, tmp, used_bytes)
            if copied:
                notes.append("Files outside the project folder are the present ones: %s." % _format_list(copied))

        target = proj_dest / root.name
        if not target.exists():
            # Fall back to finding a project in the exported folder when names differ.
            target = find_root(proj_dest)
        yield ExportedRevision(
            folder=proj_dest,
            root=target,
            commit=commit,
            rev=clean_rev,
            files=written,
            skipped_links=skipped_links,
            skipped_submodules=skipped_submodules,
            notes=notes,
        )
    finally:
        _rmtree(tmp)


def _format_git_date(stamp: str, offset: str) -> str:
    sign = 1 if offset.startswith("+") else -1
    hours = int(offset[1:3])
    mins = int(offset[3:5])
    tz = timezone(timedelta(hours=sign * hours, minutes=sign * mins))
    return datetime.fromtimestamp(int(stamp), tz=tz).isoformat(timespec="seconds")


def list_revisions(folder: Path, limit: int = 30) -> List[Dict[str, str]]:
    """Return the last commits that touched folder as {hash, date, subject}, or [] without git."""
    try:
        git = find_git(folder)
        _repo_info(git, folder)
    except RevisionError:
        return []
    args = ["rev-list", "--max-count=%d" % max(1, int(limit)), "HEAD", "--", "."]
    proc = _run_git(git, args, cwd=folder)
    if proc.returncode != 0:
        return []
    shas = [line.strip() for line in proc.stdout.decode("ascii", "replace").splitlines() if line.strip()]
    if not shas:
        return []
    batch = _run_git(git, ["cat-file", "--batch"], cwd=folder, input_bytes=("\n".join(shas) + "\n").encode("ascii"))
    if batch.returncode != 0:
        return []
    raw = batch.stdout
    pos = 0
    out: List[Dict[str, str]] = []
    while pos < len(raw):
        nl = raw.find(b"\n", pos)
        if nl < 0:
            break
        parts = raw[pos:nl].decode("ascii", "replace").split(" ")
        pos = nl + 1
        if len(parts) != 3 or parts[1] != "commit":
            break
        sha = parts[0]
        size = int(parts[2])
        body = raw[pos:pos + size].decode("utf-8", "replace")
        pos += size + 1
        header, _, message = body.partition("\n\n")
        match = _AUTHOR_RE.search(header) or _COMMITTER_RE.search(header)
        date = _format_git_date(match.group(1), match.group(2)) if match else ""
        subject = next((line.strip() for line in message.splitlines() if line.strip()), "")
        out.append({"hash": sha, "date": date, "subject": subject})
    return out
