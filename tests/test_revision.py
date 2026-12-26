"""Tests for safe git revision export (kispice.kicad.revision)."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kispice.kicad.revision import (
    RevisionError,
    _check_path,
    export_revision,
    find_git,
    list_revisions,
    missing_files,
)

GIT = shutil.which("git")


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    })
    proc = subprocess.run(
        [GIT, *args],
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
        bad = [
            "",
            "../evil.txt",
            "a/../b.txt",
            "a/./b.txt",
            "/etc/passwd",
            "\\windows\\system32",
            "a\\b.txt",
            "C:/evil.txt",
            "C:evil.txt",
            "dir/CON",
            "dir/nul.txt",
            "COM1.kicad_sch",
            "lpt9",
            "bad\x00name",
            "trail. ",
        ]
        for path in bad:
            with self.subTest(path=path):
                with self.assertRaises(RevisionError):
                    _check_path(path)

    def test_accepts_safe_unicode_paths(self) -> None:
        self.assertEqual(_check_path("models/測試 電路.lib"), Path("models", "測試 電路.lib"))
        self.assertEqual(_check_path("board.kicad_pcb"), Path("board.kicad_pcb"))


class FakeGit(unittest.TestCase):
    def test_fake_git_in_project_or_cwd_is_never_started(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            marker = proj / "PWNED.txt"
            bat = proj / "git.bat"
            bat.write_text(f'@echo pwned > "{marker}"\r\n@exit /b 0\r\n', encoding="utf-8")
            exe = proj / "git.exe"
            exe.write_bytes(b"not a real exe")
            os.chmod(str(bat), 0o755)
            os.chmod(str(exe), 0o755)

            old_cwd = Path.cwd()
            try:
                os.chdir(str(proj))
                with mock.patch("shutil.which", return_value=str(bat)):
                    with self.assertRaises(RevisionError):
                        find_git(proj)
                with mock.patch("shutil.which", return_value=str(exe)):
                    with self.assertRaises(RevisionError):
                        find_git(proj)
                # Real Windows PATH prepend with project folder first must also refuse.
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
        with tempfile.TemporaryDirectory() as tmp:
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
        with tempfile.TemporaryDirectory() as tmp:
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
        with tempfile.TemporaryDirectory() as tmp:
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
        with tempfile.TemporaryDirectory() as tmp:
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
        with tempfile.TemporaryDirectory() as tmp:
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


if __name__ == "__main__":
    unittest.main()
