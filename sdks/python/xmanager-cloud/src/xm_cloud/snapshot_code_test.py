# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for xm_cloud.snapshot_code."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import git
import psutil

from xm_cloud import snapshot_code

_GIT_ENV_STRIP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def _init_repo_with_commit(repo_dir: Path, remote_url: str | None = None) -> git.Repo:
    """Initializes a local git repo with one commit and local-only author config."""
    repo = git.Repo.init(repo_dir, initial_branch="main")
    with repo.config_writer() as cfg:
        cfg.set_value("user", "name", "Test User")
        cfg.set_value("user", "email", "test@example.com")
    (repo_dir / "tracked.txt").write_text("base\n", encoding="utf-8")
    repo.index.add(["tracked.txt"])
    repo.index.commit("initial commit")
    if remote_url is not None:
        repo.create_remote("origin", remote_url)
    return repo


def _make_fake_process(
    pid: int, name: str, cmdline: list[str], parent: mock.MagicMock | None = None
) -> mock.MagicMock:
    proc = mock.MagicMock(spec=psutil.Process)
    proc.pid = pid
    proc.name.return_value = name
    proc.cmdline.return_value = cmdline
    proc.parent.return_value = parent
    return proc


class OriginAndCommitUrlTest(unittest.TestCase):
    def _repo_with_origin(self, url: str) -> mock.MagicMock:
        repo = mock.MagicMock(spec=git.Repo)
        repo.remotes.origin.url = url
        return repo

    def test_origin_and_commit_url_normalization(self) -> None:
        gh = "https://github.com/g/r"
        gl = "https://gitlab.ex/t/r"
        gm = "https://github.com/o/gitlab-m"
        v6 = "https://[::1]:8443/o/r"
        cases = [
            (f"{gh}.git", f"{gh}.git", f"{gh}/commit/abc"),
            ("git@github.com:g/r.git", f"{gh}.git", f"{gh}/commit/abc"),
            ("git@gitlab.ex:t/r.git", f"{gl}.git", f"{gl}/-/commit/abc"),
            (f"{gm}.git", f"{gm}.git", f"{gm}/commit/abc"),
            ("https://u:sec@github.com/g/r.git?tok=x#f", f"{gh}.git", f"{gh}/commit/abc"),
            ("https://pat@[::1]:8443/o/r.git", f"{v6}.git", f"{v6}/commit/abc"),
            ("ssh://u:sec@github.com:22/g/r.git", "ssh://github.com:22/g/r.git", None),
            ("git+https://u:sec@github.com/g/r.git?t=1", "git+https://github.com/g/r.git", None),
            ("/tmp/local.git", "/tmp/local.git", None),
        ]
        for raw, expected_origin, expected_commit in cases:
            with self.subTest(raw=raw):
                repo = self._repo_with_origin(raw)
                self.assertEqual(snapshot_code._get_origin_url(repo), expected_origin)
                self.assertEqual(snapshot_code._get_commit_url(repo, "abc"), expected_commit)

    def test_malformed_urls_and_empty_hostname_return_none(self) -> None:
        malformed = [
            "https://user:pass@[::1/google/xmc.git",
            "https://[::1/google/xmc.git",
            "https://user:pass@github.com:notaport/google/xmc.git",
            "https://github.com:99999/google/xmc.git",
        ]
        for raw in malformed:
            with self.subTest(raw=raw):
                repo = self._repo_with_origin(raw)
                self.assertIsNone(snapshot_code._get_origin_url(repo))
                self.assertIsNone(snapshot_code._get_commit_url(repo, "abc123"))

        empty_host_repo = self._repo_with_origin("https:///org/repo.git")
        self.assertIsNone(snapshot_code._get_commit_url(empty_host_repo, "abc123"))

    def test_missing_or_unconfigured_origin_remote_returns_none(self) -> None:
        no_origin = mock.MagicMock(spec=git.Repo)
        no_origin.remotes = types.SimpleNamespace()
        self.assertIsNone(snapshot_code._get_origin_url(no_origin))
        self.assertIsNone(snapshot_code._get_commit_url(no_origin, "abc123"))

        empty_origin = mock.MagicMock(spec=git.Repo)
        type(empty_origin.remotes.origin).url = mock.PropertyMock(side_effect=StopIteration)
        self.assertIsNone(snapshot_code._get_origin_url(empty_origin))


class PushRepoStateTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        fake_home = self.root / "home"
        fake_home.mkdir()
        clean_env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_STRIP}
        clean_env.update(
            {
                "HOME": str(fake_home),
                "USERPROFILE": str(fake_home),
                "XDG_CONFIG_HOME": str(fake_home / ".config"),
                "GIT_DEFAULT_REF_FORMAT": "files",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            }
        )
        env_patch = mock.patch.dict(os.environ, clean_env, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _create_repo_and_bare_remote(self) -> tuple[Path, Path, git.Repo]:
        remote_dir = self.root / "remote.git"
        work_dir = self.root / "work"
        git.Repo.init(remote_dir, bare=True)
        work_repo = _init_repo_with_commit(work_dir, remote_url=str(remote_dir))
        self.addCleanup(work_repo.close)
        return work_dir, remote_dir, work_repo

    def test_invalid_or_empty_repos_return_empty_snapshot(self) -> None:
        plain_dir = self.root / "not_a_repo"
        plain_dir.mkdir()
        empty_dir = self.root / "empty_repo"
        git.Repo.init(empty_dir).close()

        for path in (str(plain_dir), str(self.root / "missing"), str(empty_dir), "bad\x00path"):
            with self.subTest(path=path):
                self.assertEqual(
                    snapshot_code.push_repo_state(1, path), snapshot_code.RepoStateSnapshot()
                )

    def test_clean_repo_pushes_head_without_creating_commit(self) -> None:
        work_dir, remote_dir, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha

        result = snapshot_code.push_repo_state(42, str(work_dir))

        self.assertEqual(result.commit_hash, original_sha)
        self.assertEqual(result.repo_root, str(work_dir))
        self.assertEqual(
            git.Repo(remote_dir).git.rev_parse("refs/xm-snapshots/launch-42"), original_sha
        )
        self.assertEqual(work_repo.head.commit.hexsha, original_sha)

    def test_bare_repo_pushes_head_without_calling_is_dirty(self) -> None:
        work_dir, bare_dir, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha
        work_repo.git.push("origin", "main:refs/heads/main")
        second_remote = self.root / "second_remote.git"
        git.Repo.init(second_remote, bare=True).close()
        bare_repo = git.Repo(bare_dir)
        self.addCleanup(bare_repo.close)
        bare_repo.create_remote("origin", str(second_remote))
        bare_repo.git.symbolic_ref("HEAD", "refs/heads/main")

        result = snapshot_code.push_repo_state(3, str(bare_dir))

        self.assertEqual(result.commit_hash, original_sha)
        self.assertEqual(result.repo_root, str(bare_dir))
        self.assertEqual(
            git.Repo(second_remote).git.rev_parse("refs/xm-snapshots/launch-3"), original_sha
        )

    def test_dirty_repo_pushes_snapshot_and_preserves_staged_unstaged_untracked(self) -> None:
        work_dir, remote_dir, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha
        original_branch = work_repo.active_branch.name
        (work_dir / "staged.txt").write_text("staged-content\n", encoding="utf-8")
        work_repo.index.add(["staged.txt"])
        (work_dir / "tracked.txt").write_text("unstaged-edit\n", encoding="utf-8")
        (work_dir / "untracked.txt").write_text("untracked-content\n", encoding="utf-8")

        result = snapshot_code.push_repo_state(7, str(work_dir))

        self.assertIsNotNone(result.commit_hash)
        self.assertNotEqual(result.commit_hash, original_sha)
        remote_git = git.Repo(remote_dir).git
        self.assertEqual(remote_git.rev_parse("refs/xm-snapshots/launch-7"), result.commit_hash)
        self.assertEqual(remote_git.show("refs/xm-snapshots/launch-7:staged.txt"), "staged-content")
        self.assertEqual(remote_git.show("refs/xm-snapshots/launch-7:tracked.txt"), "unstaged-edit")
        self.assertEqual(
            remote_git.show("refs/xm-snapshots/launch-7:untracked.txt"), "untracked-content"
        )
        self.assertEqual(work_repo.head.commit.hexsha, original_sha)
        self.assertFalse(work_repo.head.is_detached)
        self.assertEqual(work_repo.active_branch.name, original_branch)
        self.assertEqual([d.a_path for d in work_repo.index.diff("HEAD")], ["staged.txt"])
        self.assertEqual([d.a_path for d in work_repo.index.diff(None)], ["tracked.txt"])
        self.assertEqual(work_repo.untracked_files, ["untracked.txt"])
        self.assertIsNone(snapshot_code._stash_head(work_repo))

    def test_detached_head_dirty_repo_restores_detached_head(self) -> None:
        work_dir, remote_dir, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha
        work_repo.head.reference = work_repo.head.commit
        (work_dir / "tracked.txt").write_text("detached-edit\n", encoding="utf-8")

        result = snapshot_code.push_repo_state(9, str(work_dir))

        self.assertEqual(
            git.Repo(remote_dir).git.rev_parse("refs/xm-snapshots/launch-9"), result.commit_hash
        )
        self.assertTrue(work_repo.head.is_detached)
        self.assertEqual(work_repo.head.commit.hexsha, original_sha)
        self.assertEqual((work_dir / "tracked.txt").read_text(encoding="utf-8"), "detached-edit\n")

    def test_dirty_repo_preserves_preexisting_user_stash(self) -> None:
        work_dir, _, work_repo = self._create_repo_and_bare_remote()
        (work_dir / "tracked.txt").write_text("user-stash\n", encoding="utf-8")
        work_repo.git.stash("push", "-m", "user-work")
        user_stash_sha = snapshot_code._stash_head(work_repo)

        (work_dir / "tracked.txt").write_text("current-edit\n", encoding="utf-8")
        snapshot_code.push_repo_state(11, str(work_dir))

        self.assertEqual(snapshot_code._stash_head(work_repo), user_stash_sha)
        self.assertEqual((work_dir / "tracked.txt").read_text(encoding="utf-8"), "current-edit\n")

    def test_noop_stash_preserves_preexisting_user_stash_and_working_tree(self) -> None:
        work_dir, _, work_repo = self._create_repo_and_bare_remote()
        (work_dir / "tracked.txt").write_text("user-stash\n", encoding="utf-8")
        work_repo.git.stash("push", "-m", "user-work")
        user_stash_sha = snapshot_code._stash_head(work_repo)
        original_sha = work_repo.head.commit.hexsha
        # Force is_dirty=True on a clean tree so real `git stash push` is a no-op.
        with mock.patch.object(git.Repo, "is_dirty", return_value=True):
            result = snapshot_code.push_repo_state(14, str(work_dir))

        self.assertEqual(result.commit_hash, original_sha)
        self.assertEqual(snapshot_code._stash_head(work_repo), user_stash_sha)

    def test_post_stash_commit_failure_restores_local_changes(self) -> None:
        work_dir, _, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha
        (work_dir / "tracked.txt").write_text("must-survive-commit-fail\n", encoding="utf-8")

        with mock.patch.object(
            snapshot_code,
            "_commit_stashed_snapshot",
            side_effect=git.GitCommandError("git commit", 1),
        ):
            result = snapshot_code.push_repo_state(15, str(work_dir))

        self.assertEqual(result.commit_hash, original_sha)
        self.assertIsNone(result.commit_url)
        self.assertIsNone(snapshot_code._stash_head(work_repo))
        self.assertEqual(
            (work_dir / "tracked.txt").read_text(encoding="utf-8"),
            "must-survive-commit-fail\n",
        )

    def test_push_failure_returns_commit_hash_restores_state_and_redacts_stderr(self) -> None:
        work_dir = self.root / "bad_remote_repo"
        secret_remote = str(self.root / "SUPERSECRET_TOKEN.git")
        work_repo = _init_repo_with_commit(work_dir, remote_url=secret_remote)
        self.addCleanup(work_repo.close)
        original_sha = work_repo.head.commit.hexsha
        (work_dir / "tracked.txt").write_text("local-change\n", encoding="utf-8")

        with self.assertLogs(snapshot_code._LOGGER, level="WARNING") as logs:
            result = snapshot_code.push_repo_state(12, str(work_dir))

        self.assertIsNotNone(result.commit_hash)
        self.assertIsNone(result.commit_url)
        self.assertEqual(result.repo_root, str(work_dir))
        self.assertEqual(work_repo.head.commit.hexsha, original_sha)
        self.assertEqual((work_dir / "tracked.txt").read_text(encoding="utf-8"), "local-change\n")
        self.assertFalse(any("SUPERSECRET_TOKEN" in msg for msg in logs.output))

    def test_restore_repo_state_reattaches_branch_and_handles_errors(self) -> None:
        repo = mock.MagicMock(spec=git.Repo)
        branch = mock.MagicMock()
        repo.head.is_detached = True
        repo.git.stash.side_effect = git.GitCommandError("git stash pop", 1)

        with self.assertLogs(snapshot_code._LOGGER, level="ERROR") as logs:
            snapshot_code._restore_repo_state(repo, mock.MagicMock(), branch, 55)

        self.assertIs(repo.head.reference, branch)
        self.assertTrue(any("git stash pop" in msg for msg in logs.output))

        reset_fail_repo = mock.MagicMock(spec=git.Repo)
        reset_fail_repo.head.reset.side_effect = git.GitCommandError("git reset", 1)
        with self.assertLogs(snapshot_code._LOGGER, level="ERROR") as logs:
            snapshot_code._restore_repo_state(reset_fail_repo, mock.MagicMock(), None, 56)
        reset_fail_repo.git.stash.assert_not_called()
        self.assertTrue(any("Failed to reset HEAD" in msg for msg in logs.output))

    def test_prints_sanitized_instructions_without_credentials_or_ansi_or_surrogate_crash(
        self,
    ) -> None:
        original_sha = "a" * 40
        fake_repo = mock.MagicMock(spec=git.Repo)
        fake_repo.bare = False
        fake_repo.head.is_detached = False
        fake_repo.active_branch = mock.MagicMock()
        fake_repo.is_dirty.return_value = False
        fake_repo.working_dir = str(self.root)
        fake_repo.remotes.origin.url = "https://user:ghp_secret@github.com/google/xmc.git?tok=x"
        fake_head = mock.MagicMock(spec=git.Commit)
        fake_head.hexsha = original_sha
        stdout = io.StringIO()

        with (
            mock.patch.object(
                snapshot_code, "_open_repo_at_head", return_value=(fake_repo, fake_head)
            ),
            contextlib.redirect_stdout(stdout),
        ):
            result = snapshot_code.push_repo_state(21, str(self.root))

        output = stdout.getvalue()
        fake_repo.close.assert_called_once()
        self.assertEqual(result.commit_url, f"https://github.com/google/xmc/commit/{original_sha}")
        self.assertNotIn("ghp_secret", output)
        self.assertNotIn("user:", output)
        self.assertIn("https://github.com/google/xmc.git", output)

        # Control characters, newlines, and lone surrogates are escaped safely.
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            snapshot_code._print_snapshot_instructions(
                1, "abc", "https://ex.com/\x1b[31m\n\udcff", "/tmp/r\n\x1b[0m\udcff"
            )
        rendered = buf.getvalue()
        self.assertNotIn("\x1b", rendered)
        self.assertIn("\\x1b", rendered)
        self.assertIn("\\udcff", rendered)

    def test_missing_origin_logs_warning_for_clone_instructions(self) -> None:
        with self.assertLogs(snapshot_code._LOGGER, level="WARNING") as logs:
            snapshot_code._print_snapshot_instructions(1, "abc123", None, None)

        self.assertTrue(any("origin url" in msg for msg in logs.output))


class FindUserCommandTest(unittest.TestCase):
    def test_returns_child_of_interactive_shell_with_no_args_or_flags(self) -> None:
        for cmdline in (["bash"], ["zsh", "-i", "-l"]):
            with self.subTest(cmdline=cmdline):
                shell = _make_fake_process(100, cmdline[0], cmdline, parent=None)
                launcher = _make_fake_process(101, "python", ["xmc", "run.py"], parent=shell)
                child = _make_fake_process(102, "python", ["python", "run.py"], parent=launcher)
                with (
                    mock.patch.object(os, "getsid", return_value=50, create=True),
                    mock.patch.object(psutil, "Process", return_value=child),
                ):
                    self.assertEqual(snapshot_code.find_user_command(), ["xmc", "run.py"])

    def test_skips_non_interactive_shell_running_script(self) -> None:
        outer_shell = _make_fake_process(100, "zsh", ["zsh"], parent=None)
        wrapper = _make_fake_process(101, "bash", ["bash", "launch.sh"], parent=outer_shell)
        child = _make_fake_process(102, "python", ["python", "train.py"], parent=wrapper)
        with (
            mock.patch.object(os, "getsid", return_value=50, create=True),
            mock.patch.object(psutil, "Process", return_value=child),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["bash", "launch.sh"])

    def test_falls_back_to_session_leader_when_no_interactive_shell(self) -> None:
        leader = _make_fake_process(200, "systemd", ["systemd"], parent=None)
        launcher = _make_fake_process(201, "python", ["python", "exp.py"], parent=leader)
        child = _make_fake_process(202, "python", ["python", "worker.py"], parent=launcher)
        with (
            mock.patch.object(os, "getsid", return_value=200, create=True),
            mock.patch.object(psutil, "Process", return_value=child),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["python", "exp.py"])

    def test_handles_getsid_oserror_and_windows_missing_getsid(self) -> None:
        shell = _make_fake_process(100, "bash", ["bash"], parent=None)
        launcher = _make_fake_process(101, "python", ["xmc", "run.py"], parent=shell)
        with (
            mock.patch.object(os, "getsid", side_effect=OSError("unsupported"), create=True),
            mock.patch.object(psutil, "Process", return_value=launcher),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["xmc", "run.py"])

        with (
            mock.patch.object(os, "getsid", None, create=True),
            mock.patch.object(psutil, "Process", return_value=launcher),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["xmc", "run.py"])

    def test_falls_back_to_sys_argv_on_chain_end_or_psutil_errors(self) -> None:
        ended = _make_fake_process(300, "python", ["python", "exp.py"], parent=None)
        denied = mock.MagicMock(spec=psutil.Process)
        denied.parent.side_effect = psutil.AccessDenied(pid=1)
        for side_effect in (ended, denied, psutil.NoSuchProcess(pid=999)):
            with (
                mock.patch.object(os, "getsid", return_value=1, create=True),
                mock.patch.object(
                    psutil,
                    "Process",
                    side_effect=side_effect if isinstance(side_effect, Exception) else None,
                    return_value=None if isinstance(side_effect, Exception) else side_effect,
                ),
                mock.patch.object(sys, "argv", ["prog", "arg1"]),
            ):
                self.assertEqual(snapshot_code.find_user_command(), ["prog", "arg1"])

    def test_empty_cmdline_shell_is_not_interactive(self) -> None:
        self.assertFalse(snapshot_code._is_interactive_shell(_make_fake_process(100, "bash", [])))


class SnapshotLaunchScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_reads_launch_script_from_argv_and_encodes_commit_file_url(self) -> None:
        script = self.root / "my folder" / "launch script.py"
        script.parent.mkdir(parents=True)
        script.write_text("print('hello')\n", encoding="utf-8")
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(self.root),
        )
        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(script)]):
            result = snapshot_code.snapshot_launch_script(repo_state)

        self.assertEqual(result.launch_script_path, str(script))
        self.assertEqual(
            result.launch_script_url,
            "https://github.com/google/xmc/commit/abc123/my%20folder/launch%20script.py",
        )
        self.assertEqual(result.launch_script_content, "print('hello')\n")

    def test_falls_back_to_main_module_file_when_argv_not_python(self) -> None:
        script = self.root / "run_exp.py"
        script.write_text("x = 1\n", encoding="utf-8")
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(self.root),
        )
        with (
            mock.patch.object(sys, "argv", ["bazel_runner"]),
            mock.patch.dict(sys.modules, {"__main__": types.SimpleNamespace(__file__=str(script))}),
        ):
            result = snapshot_code.snapshot_launch_script(repo_state)

        self.assertEqual(result.launch_script_path, str(script))
        self.assertEqual(
            result.launch_script_url, "https://github.com/google/xmc/commit/abc123/run_exp.py"
        )
        self.assertEqual(result.launch_script_content, "x = 1\n")

    def test_non_python_argv_and_no_main_file_returns_empty_snapshot(self) -> None:
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(self.root),
        )
        for argv in (["xmanager"], ["xmanager", "launch", "--flag=foo"]):
            with (
                self.subTest(argv=argv),
                mock.patch.object(sys, "argv", argv),
                mock.patch.dict(sys.modules, {"__main__": types.SimpleNamespace()}),
            ):
                result = snapshot_code.snapshot_launch_script(repo_state)
                self.assertEqual(result.launch_script_path, "")
                self.assertEqual(result.launch_script_url, "")
                self.assertIsNone(result.launch_script_content)

    def test_uses_path_as_url_when_no_commit_url_or_outside_repo_or_cross_drive(self) -> None:
        repo_dir = self.root / "repo"
        repo_dir.mkdir()
        outside = self.root / "outside.py"
        outside.write_text("pass\n", encoding="utf-8")
        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(outside)]):
            no_url = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())
            outside_res = snapshot_code.snapshot_launch_script(
                snapshot_code.RepoStateSnapshot(
                    commit_hash="a",
                    commit_url="https://github.com/google/xmc/commit/a",
                    repo_root=str(repo_dir),
                )
            )
            with mock.patch.object(os.path, "relpath", side_effect=ValueError("different drives")):
                cross_drive = snapshot_code._get_file_url(
                    "https://github.com/google/xmc/commit/a", str(outside), str(repo_dir)
                )

        self.assertEqual(no_url.launch_script_url, str(outside))
        self.assertEqual(outside_res.launch_script_url, str(outside))
        self.assertEqual(cross_drive, str(outside))

    def test_size_cap_inclusive_boundary_and_oversized_preserves_metadata(self) -> None:
        exact = self.root / "exact.py"
        exact.write_bytes(b"a" * snapshot_code._MAX_LAUNCH_SCRIPT_BYTES)
        oversized = self.root / "huge.py"
        oversized.write_bytes(b"a" * (snapshot_code._MAX_LAUNCH_SCRIPT_BYTES + 1))
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc",
            commit_url="https://github.com/google/xmc/commit/abc",
            repo_root=str(self.root),
        )

        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(exact)]):
            exact_res = snapshot_code.snapshot_launch_script(repo_state)
        self.assertEqual(
            len(exact_res.launch_script_content or ""), snapshot_code._MAX_LAUNCH_SCRIPT_BYTES
        )

        with (
            mock.patch.object(sys, "argv", ["xmanager", "launch", str(oversized)]),
            self.assertLogs(snapshot_code._LOGGER, level="WARNING") as logs,
        ):
            over_res = snapshot_code.snapshot_launch_script(repo_state)
        self.assertIsNone(over_res.launch_script_content)
        self.assertEqual(over_res.launch_script_path, str(oversized))
        self.assertEqual(
            over_res.launch_script_url, "https://github.com/google/xmc/commit/abc/huge.py"
        )
        self.assertTrue(any("exceeds" in msg for msg in logs.output))

    def test_unreadable_nul_byte_post_open_oserror_and_multibyte_utf8(self) -> None:
        script = self.root / "unicode.py"
        script.write_bytes(b"# \xe2\x9c\x93 \xff\xfe\n")
        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(script)]):
            self.assertEqual(
                snapshot_code.snapshot_launch_script(
                    snapshot_code.RepoStateSnapshot()
                ).launch_script_content,
                "# \u2713 \ufffd\ufffd\n",
            )

        self.assertIsNone(snapshot_code._read_launch_script(str(self.root / "missing.py")))
        self.assertIsNone(snapshot_code._read_launch_script(f"{self.root}/bad\x00.py"))
        with mock.patch.object(os, "fstat", side_effect=OSError("io error")):
            self.assertIsNone(snapshot_code._read_launch_script(str(script)))

    def test_non_regular_file_fifo_returns_none_without_blocking(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo is not supported on this platform")
        fifo_path = self.root / "pipe.py"
        os.mkfifo(fifo_path)

        with (
            mock.patch.object(sys, "argv", ["xmanager", "launch", str(fifo_path)]),
            self.assertLogs(snapshot_code._LOGGER, level="WARNING") as logs,
        ):
            result = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())

        self.assertIsNone(result.launch_script_content)
        self.assertTrue(any("non-regular" in msg for msg in logs.output))


if __name__ == "__main__":
    unittest.main()
