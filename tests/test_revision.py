"""Tests for safe git revision export (kispice.kicad.revision)."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kispice.kicad.revision import (
    MAX_RECORD,
    RevisionError,
    _check_path,
    _extract_blobs,
    _git_args,
    _git_env,
    _parse_tree_stream,
    export_revision,
    find_git,
    list_revisions,
    missing_files,
)

GIT = shutil.which("git")


@contextlib.contextmanager
def _tempdir():
    tmp = tempfile.mkdtemp()
    try:
        yield tmp
    finally:
        def _on_error(func, path, exc_info):
            try:
                os.chmod(path, stat.S_IWRITE)
            except OSError:
                pass
            func(path)

        deadline = time.monotonic() + 5.0
        while True:
            try:
                shutil.rmtree(tmp, onerror=_on_error)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })
    proc = subprocess.run(
        [
            GIT,
            "-c", "maintenance.auto=false",
            "-c", "gc.auto=0",
            "-c", "core.fsmonitor=false",
            *args,
        ],
        cwd=str(repo),
        env=env,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    return proc.stdout


def _write_min_project(folder: Path, stem: str, extra: str = "v1") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    pro = folder / f"{stem}.kicad_pro"
    sch = folder / f"{stem}.kicad_sch"
    pro.write_text('{"meta":{"filename":"%s.kicad_pro","version":1}}\n' % stem, encoding="utf-8")
    sch.write_text('(kicad_sch (version 20231120) (generator "test") (paper "A4") ; %s\n)\n' % extra, encoding="utf-8")
    return pro


class PathValidation(unittest.TestCase):
    def test_rejects_unsafe_paths(self) -> None:
        refused = [
            "",
            "../evil.txt",
            "a/../b.txt",
            "a/./b.txt",
            "/etc/passwd",
            "\\windows\\system32",
            "bad\x00name",
        ]
        for path in refused:
            with self.subTest(refused=path):
                with self.assertRaises(RevisionError):
                    _check_path(path)

        skipped = [
            "a\\b.txt",
            "C:/evil.txt",
            "C:evil.txt",
            "dir/CON",
            "dir/nul.txt",
            "COM1.kicad_sch",
            "lpt9",
            "trail. ",
            "a*b",
            "con.txt",
            "a<b",
            "a>b",
            'a"b',
            "a|b",
            "a?b",
            "a\x01b",
            "dot.",
        ]
        for path in skipped:
            with self.subTest(skipped=path):
                self.assertIsNone(_check_path(path))

    def test_accepts_safe_unicode_paths(self) -> None:
        self.assertEqual(_check_path("models/測試 電路.lib"), Path("models", "測試 電路.lib"))
        self.assertEqual(_check_path("board.kicad_pcb"), Path("board.kicad_pcb"))

    def test_git_env_and_args_protections(self) -> None:
        env = _git_env()
        self.assertEqual(env.get("GIT_NO_LAZY_FETCH"), "1")
        self.assertEqual(env.get("GIT_ALLOW_PROTOCOL"), "none")
        self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")
        self.assertEqual(env.get("GIT_TERMINAL_PROMPT"), "0")

        # A git hook sets these. They would point git at the repository of the hook and not at the one of the project.
        with mock.patch.dict(os.environ, {"GIT_DIR": "x", "GIT_WORK_TREE": "x", "GIT_INDEX_FILE": "x", "GIT_COMMON_DIR": "x", "GIT_OBJECT_DIRECTORY": "x"}):
            self.assertEqual([k for k, v in _git_env().items() if v == "x"], [])

        args = _git_args("git", ["status"])
        self.assertIn("core.fsmonitor=false", args)
        self.assertTrue(any(a.startswith("core.hooksPath=") for a in args))

    def test_parse_tree_stream_stops_at_max_files_and_record_bounds(self) -> None:
        class _EndlessStream:
            def __init__(self, chunk: bytes) -> None:
                self.chunk = chunk
                self.reads = 0

            def read(self, _n: int = -1) -> bytes:
                self.reads += 1
                if self.reads > 100:
                    raise AssertionError("stream was read too many times")
                return self.chunk

        one = b"100644 blob " + (b"a" * 40) + b"\tf%d.txt\x00"
        data = b"".join(one % i for i in range(10))
        stream = _EndlessStream(data)
        with mock.patch("kispice.kicad.revision.MAX_FILES", 3):
            with self.assertRaises(RevisionError) as ctx:
                _parse_tree_stream(stream, "")
        self.assertIn("more than 3 files", str(ctx.exception))
        self.assertEqual(stream.reads, 1)

        # Record exceeding MAX_RECORD is refused.
        long_stream = _EndlessStream(b"100644 blob " + (b"a" * 40) + b"\t" + (b"x" * (MAX_RECORD + 10)))
        with self.assertRaises(RevisionError):
            _parse_tree_stream(long_stream, "")

        # Total record count exceeding 4 * MAX_FILES is refused (even if skipped as trees/links).
        link_rec = b"120000 blob " + (b"a" * 40) + b"\tl\x00"
        many_links = _EndlessStream(link_rec * 20)
        with mock.patch("kispice.kicad.revision.MAX_FILES", 2):
            with self.assertRaises(RevisionError):
                _parse_tree_stream(many_links, "")


class FakeGit(unittest.TestCase):
    def test_fake_git_in_project_or_cwd_is_never_started(self) -> None:
        with _tempdir() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            marker = proj / "PWNED.txt"
            bat = proj / "git.bat"
            bat.write_text(f'@echo pwned > "{marker}"\r\n@exit /b 0\r\n', encoding="utf-8")
            exe = proj / "git.exe"
            exe.write_bytes(b"not a real exe")
            script = proj / "git"  # the name that Linux and macOS look for
            script.write_bytes(('#!/bin/sh\necho pwned > "%s"\n' % marker).encode("utf-8"))
            for fake in (bat, exe, script):
                os.chmod(str(fake), 0o755)

            old_cwd = Path.cwd()
            try:
                os.chdir(str(proj))
                with mock.patch("shutil.which", return_value=str(bat)):
                    with self.assertRaises(RevisionError):
                        find_git(proj)
                with mock.patch("shutil.which", return_value=str(exe)):
                    with self.assertRaises(RevisionError):
                        find_git(proj)
                # The real search, with the project folder first in PATH, must also refuse.
                with mock.patch.dict(os.environ, {"PATH": str(proj) + os.pathsep + os.environ.get("PATH", "")}):
                    with self.assertRaises(RevisionError):
                        find_git(proj)
            finally:
                os.chdir(str(old_cwd))

            self.assertFalse(marker.exists(), "fake git.bat must never be executed")

    def test_missing_git_gives_clear_message(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            with self.assertRaises(RevisionError) as ctx:
                find_git()
            self.assertEqual(list_revisions(Path(".")), [])
        self.assertIn("not installed", str(ctx.exception).lower())


@unittest.skipUnless(GIT, "git is not installed")
class GitRevision(unittest.TestCase):
    def _init_repo(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        _git(path, "init", "-b", "main")
        _git(path, "config", "core.autocrlf", "false")

    def test_two_revisions_and_cleanup(self) -> None:
        with _tempdir() as tmp:
            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            pro = _write_min_project(repo, "board", "rev1")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "first board")
            first = _git(repo, "rev-parse", "HEAD").decode("ascii").strip()

            _write_min_project(repo, "board", "rev2")
            (repo / "extra.lib").write_text("* new model\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "second board")

            with export_revision(pro, first) as exp:
                temp_dir = exp.folder
                self.assertTrue(temp_dir.exists())
                self.assertIn("rev1", exp.root.read_text(encoding="utf-8"))
                self.assertNotIn("extra.lib", exp.files)
                missing = missing_files(repo, exp.files, [repo / "extra.lib", Path(tmp) / "outside.lib"])
                self.assertEqual(missing, ["extra.lib"])
            self.assertFalse(temp_dir.exists())

            # Temp folder is also removed when caller raises an error.
            leaked = None
            with self.assertRaises(RuntimeError):
                with export_revision(pro, "HEAD") as exp:
                    leaked = exp.folder
                    self.assertTrue(leaked.exists())
                    raise RuntimeError("boom")
            assert leaked is not None
            self.assertFalse(leaked.exists())

            revs = list_revisions(repo)
            self.assertEqual(len(revs), 2)
            self.assertEqual(revs[0]["subject"], "second board")
            self.assertEqual(revs[1]["subject"], "first board")
            self.assertTrue(revs[0]["date"])

    def test_bad_revisions_and_no_repo(self) -> None:
        with _tempdir() as tmp:
            plain = Path(tmp) / "plain"
            pro_plain = _write_min_project(plain, "board")
            with self.assertRaises(RevisionError) as ctx:
                with export_revision(pro_plain, "HEAD"):
                    pass
            self.assertIn("not in a git repository", str(ctx.exception).lower())
            self.assertEqual(list_revisions(plain), [])

            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            pro = _write_min_project(repo, "board")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            for bad in ("--help", "nope", "", "   ", " --stat"):
                with self.subTest(rev=bad):
                    with self.assertRaises(RevisionError):
                        with export_revision(pro, bad):
                            pass

    def test_dotdot_entry_in_plumbing_tree_is_refused(self) -> None:
        with _tempdir() as tmp:
            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            pro = _write_min_project(repo, "board")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")

            blob = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"evil").decode("ascii").strip()
            inner_entry = f"100644 blob {blob}\tescape.txt\n".encode("utf-8")
            inner_tree = _git(repo, "mktree", input_bytes=inner_entry).decode("ascii").strip()
            outer_entry = f"040000 tree {inner_tree}\t..\n".encode("utf-8")
            tree_sha = _git(repo, "mktree", input_bytes=outer_entry).decode("ascii").strip()
            commit_sha = _git(repo, "commit-tree", tree_sha, "-m", "bad tree").decode("ascii").strip()

            with self.assertRaises(RevisionError):
                with export_revision(pro, commit_sha):
                    pass

    def test_symlinks_and_submodules_are_skipped(self) -> None:
        with _tempdir() as tmp:
            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            pro = _write_min_project(repo, "board")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")
            base_commit = _git(repo, "rev-parse", "HEAD").decode("ascii").strip()

            base_tree = _git(repo, "ls-tree", "HEAD")
            link_target = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"/etc/passwd").decode("ascii").strip()
            lines = (
                base_tree
                + f"120000 blob {link_target}\tsecret_link\n".encode("utf-8")
                + f"160000 commit {base_commit}\tsubmod\n".encode("utf-8")
            )
            tree_sha = _git(repo, "mktree", input_bytes=lines).decode("utf-8").strip()
            commit_sha = _git(repo, "commit-tree", tree_sha, "-m", "with link").decode("ascii").strip()

            with export_revision(pro, commit_sha) as exp:
                self.assertEqual(exp.skipped_links, 1)
                self.assertEqual(exp.skipped_submodules, 1)
                self.assertFalse((exp.folder / "secret_link").exists())
                self.assertFalse((exp.folder / "submod").exists())
                self.assertIn("board.kicad_sch", exp.files)

    def test_project_in_subfolder_with_spaces_and_zh_tw(self) -> None:
        with _tempdir() as tmp:
            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            sub = repo / "子資料夾 board"
            pro = _write_min_project(sub, "電路 板", "zh-tw-v1")
            other = repo / "other.txt"
            other.write_text("unrelated\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "加入測試電路板")

            other.write_text("changed\n", encoding="utf-8")
            _git(repo, "add", "other.txt")
            _git(repo, "commit", "-m", "unrelated change")

            revs = list_revisions(sub)
            self.assertEqual(len(revs), 1)
            self.assertEqual(revs[0]["subject"], "加入測試電路板")

            with export_revision(pro, revs[0]["hash"]) as exp:
                self.assertIn("電路 板.kicad_sch", exp.files)
                self.assertNotIn("other.txt", exp.files)
                self.assertIn("zh-tw-v1", exp.root.read_text(encoding="utf-8"))

    def test_outside_files_preserve_relative_layout(self) -> None:
        with _tempdir() as tmp:
            base = Path(tmp)
            proj = base / "proj"
            lib = base / "lib"
            lib.mkdir(parents=True)
            model = lib / "m.lib"
            model.write_text(".model DTEST D(Is=1e-14)\n", encoding="utf-8")
            self._init_repo(proj)
            pro = _write_min_project(proj, "board", "v1")
            _git(proj, "add", ".")
            _git(proj, "commit", "-m", "init")

            with export_revision(pro, "HEAD", outside=[model]) as exp:
                rel_model = exp.folder / ".." / "lib" / "m.lib"
                self.assertTrue(rel_model.is_file())
                self.assertEqual(rel_model.read_text(encoding="utf-8"), ".model DTEST D(Is=1e-14)\n")
                self.assertTrue(
                    any(n == "Files outside the project folder are the present ones: ../lib/m.lib." for n in exp.notes),
                    f"unexpected notes: {exp.notes}",
                )
                tmp_parent = exp.folder.parent
            self.assertFalse(tmp_parent.exists())

    def test_refuses_core_worktree_pointing_to_other_repo(self) -> None:
        with _tempdir() as tmp:
            repo1 = Path(tmp) / "repo1"
            repo2 = Path(tmp) / "repo2"
            self._init_repo(repo1)
            self._init_repo(repo2)
            pro1 = _write_min_project(repo1, "board", "r1")
            _git(repo1, "add", ".")
            _git(repo1, "commit", "-m", "repo1 init")
            (repo2 / "secret.txt").write_text("TOP SECRET\n", encoding="utf-8")
            _git(repo2, "add", ".")
            _git(repo2, "commit", "-m", "repo2 secret")

            _git(repo1, "config", "core.worktree", str(repo2))
            with self.assertRaises(RevisionError) as ctx:
                with export_revision(pro1, "HEAD"):
                    pass
            self.assertIn("not in its own git repository", str(ctx.exception).lower())
            self.assertEqual(list_revisions(repo1), [])

    def test_unstorable_names_and_write_oserror_are_skipped(self) -> None:
        with _tempdir() as tmp:
            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            pro = _write_min_project(repo, "board", "v1")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "base")

            base_tree = _git(repo, "ls-tree", "HEAD")
            b1 = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"star").decode("ascii").strip()
            b2 = _git(repo, "hash-object", "-w", "--stdin", input_bytes=b"con").decode("ascii").strip()
            lines = (
                base_tree
                + f"100644 blob {b1}\ta*b\n".encode("utf-8")
                + f"100644 blob {b2}\tcon.txt\n".encode("utf-8")
            )
            tree_sha = _git(repo, "mktree", input_bytes=lines).decode("ascii").strip()
            commit_sha = _git(repo, "commit-tree", tree_sha, "-m", "bad names").decode("ascii").strip()

            with export_revision(pro, commit_sha) as exp:
                self.assertIn("board.kicad_sch", exp.files)
                self.assertNotIn("a*b", exp.files)
                self.assertNotIn("con.txt", exp.files)
                self.assertTrue(
                    any("Skipped 2 files whose names this computer cannot store: a*b, con.txt." in n for n in exp.notes),
                    f"unexpected notes: {exp.notes}",
                )

            # Simulate OSError when writing one blob: it is skipped and next blob still extracts cleanly.
            dest = Path(tmp) / "extract"
            dest.mkdir()
            good_sha = _git(repo, "rev-parse", "HEAD:board.kicad_pro").decode("ascii").strip()
            entries = [
                (b1, "fail.txt", Path("fail.txt")),
                (good_sha, "board.kicad_pro", Path("board.kicad_pro")),
            ]
            real_open = Path.open

            def _flaky_open(self_path: Path, *args, **kwargs):  # type: ignore[no-untyped-def]
                if self_path.name == "fail.txt":
                    raise OSError("path too long")
                return real_open(self_path, *args, **kwargs)

            with mock.patch.object(Path, "open", _flaky_open):
                _total, written, skipped = _extract_blobs(GIT, repo, dest, dest, entries)
            self.assertEqual(skipped, ["fail.txt"])
            self.assertEqual(written, {"board.kicad_pro"})
            self.assertFalse((dest / "fail.txt").exists())
            self.assertTrue((dest / "board.kicad_pro").is_file())

    def test_git_protections_block_hooks_fsmonitor_and_promisor_ext(self) -> None:
        with _tempdir() as tmp:
            repo = Path(tmp) / "repo"
            self._init_repo(repo)
            pro = _write_min_project(repo, "board", "v1")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            marker_dir = Path(tmp) / "markers"
            marker_dir.mkdir()
            ext_marker = marker_dir / "ext_ran"
            hook_marker = marker_dir / "hook_ran"
            fsmon_marker = marker_dir / "fsmon_ran"

            ext_script = Path(tmp) / "ext_hook.sh"
            ext_script.write_text(f'#!/bin/sh\necho 1 > "{ext_marker.as_posix()}"\n', encoding="utf-8")
            os.chmod(str(ext_script), 0o755)
            hook_dir = Path(tmp) / "hooks"
            hook_dir.mkdir()
            for name in ("post-checkout", "pre-commit", "reference-transaction"):
                hook = hook_dir / name
                hook.write_text(f'#!/bin/sh\necho 1 > "{hook_marker.as_posix()}"\n', encoding="utf-8")
                os.chmod(str(hook), 0o755)
            fsmon_script = Path(tmp) / "fsmon.sh"
            fsmon_script.write_text(f'#!/bin/sh\necho 1 > "{fsmon_marker.as_posix()}"\n', encoding="utf-8")
            os.chmod(str(fsmon_script), 0o755)

            _git(repo, "config", "core.repositoryformatversion", "1")
            _git(repo, "config", "core.fsmonitor", f"sh {fsmon_script.as_posix()}")
            _git(repo, "config", "core.hooksPath", str(hook_dir))
            _git(repo, "config", "extensions.partialclone", "origin")
            _git(repo, "config", "remote.origin.promisor", "true")
            _git(repo, "config", "remote.origin.url", f"ext::sh {ext_script.as_posix()}")
            _git(repo, "config", "protocol.ext.allow", "always")

            # Delete the blob object for board.kicad_sch so git tries to lazy-fetch it.
            blob_sha = _git(repo, "rev-parse", "HEAD:board.kicad_sch").decode("ascii").strip()
            obj_path = repo / ".git" / "objects" / blob_sha[:2] / blob_sha[2:]
            self.assertTrue(obj_path.exists())
            os.chmod(str(obj_path), 0o644)
            obj_path.unlink()

            with self.assertRaises(RevisionError):
                with export_revision(pro, "HEAD"):
                    pass
            self.assertFalse(ext_marker.exists(), "ext:: promisor remote must never run")
            self.assertFalse(hook_marker.exists(), "git hook must never run")
            self.assertFalse(fsmon_marker.exists(), "fsmonitor must never run")


if __name__ == "__main__":
    unittest.main()
