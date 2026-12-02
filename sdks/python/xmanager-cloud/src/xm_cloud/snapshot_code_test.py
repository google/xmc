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


def _init_repo_with_commit(repo_dir: Path, remote_url: str | None = None) -> git.Repo:
    """Initializes a local git repo with one commit and local-only author config."""
    repo = git.Repo.init(repo_dir, initial_branch="main")
    with repo.config_writer() as cfg:
        cfg.set_value("user", "name", "Test User")
        cfg.set_value("user", "email", "test@example.com")
    tracked = repo_dir / "tracked.txt"
    tracked.write_text("base\n", encoding="utf-8")
    repo.index.add(["tracked.txt"])
    repo.index.commit("initial commit")
    if remote_url is not None:
        repo.create_remote("origin", remote_url)
    return repo


def _make_fake_process(
    pid: int,
    name: str,
    cmdline: list[str],
    parent: mock.MagicMock | None = None,
) -> mock.MagicMock:
    """Builds a mock psutil.Process with the given metadata and parent link."""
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

    def test_github_https_origin_builds_commit_url(self) -> None:
        repo = self._repo_with_origin("https://github.com/google/xmc.git")

        self.assertEqual(
            snapshot_code._get_commit_url(repo, "abc123"),
            "https://github.com/google/xmc/commit/abc123",
        )

    def test_github_ssh_origin_converts_to_https_commit_url(self) -> None:
        repo = self._repo_with_origin("git@github.com:google/xmc.git")

        self.assertEqual(
            snapshot_code._get_commit_url(repo, "abc123"),
            "https://github.com/google/xmc/commit/abc123",
        )

    def test_gitlab_origin_uses_dash_commit_url(self) -> None:
        repo = self._repo_with_origin("git@gitlab.example.com:team/repo.git")

        self.assertEqual(
            snapshot_code._get_commit_url(repo, "deadbeef"),
            "https://gitlab.example.com/team/repo/-/commit/deadbeef",
        )

    def test_github_repo_named_gitlab_uses_github_commit_url(self) -> None:
        repo = self._repo_with_origin("https://github.com/org/gitlab-mirror.git")

        self.assertEqual(
            snapshot_code._get_commit_url(repo, "deadbeef"),
            "https://github.com/org/gitlab-mirror/commit/deadbeef",
        )

    def test_strips_embedded_credentials_from_https_origin(self) -> None:
        repo = self._repo_with_origin("https://user:ghp_secret@github.com/google/xmc.git")

        self.assertEqual(
            snapshot_code._get_origin_url(repo),
            "https://github.com/google/xmc.git",
        )
        self.assertEqual(
            snapshot_code._get_commit_url(repo, "abc123"),
            "https://github.com/google/xmc/commit/abc123",
        )

    def test_malformed_port_in_credentialed_origin_returns_none(self) -> None:
        repo = self._repo_with_origin("https://user:pass@github.com:notaport/google/xmc.git")

        self.assertIsNone(snapshot_code._get_origin_url(repo))
        self.assertIsNone(snapshot_code._get_commit_url(repo, "abc123"))

    def test_missing_origin_remote_returns_none(self) -> None:
        repo = mock.MagicMock(spec=git.Repo)
        repo.remotes = types.SimpleNamespace()

        self.assertIsNone(snapshot_code._get_origin_url(repo))
        self.assertIsNone(snapshot_code._get_commit_url(repo, "abc123"))

    def test_non_https_origin_returns_none_commit_url(self) -> None:
        repo = self._repo_with_origin("/tmp/local-bare-repo.git")

        self.assertEqual(snapshot_code._get_origin_url(repo), "/tmp/local-bare-repo.git")
        self.assertIsNone(snapshot_code._get_commit_url(repo, "abc123"))


class PushRepoStateTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        # Isolate temp repos from host/user gitconfig (e.g. gpg signing,
        # safe.bareRepository=explicit, or reftable default ref format).
        env_patch = mock.patch.dict(
            os.environ,
            {
                "GIT_DEFAULT_REF_FORMAT": "files",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _create_repo_and_bare_remote(self) -> tuple[Path, Path, git.Repo]:
        remote_dir = self.root / "remote.git"
        work_dir = self.root / "work"
        git.Repo.init(remote_dir, bare=True)
        work_repo = _init_repo_with_commit(work_dir, remote_url=str(remote_dir))
        return work_dir, remote_dir, work_repo

    def test_non_git_directory_returns_empty_snapshot(self) -> None:
        plain_dir = self.root / "not_a_repo"
        plain_dir.mkdir()

        result = snapshot_code.push_repo_state(1, str(plain_dir))

        self.assertEqual(result, snapshot_code.RepoStateSnapshot())

    def test_nonexistent_path_returns_empty_snapshot(self) -> None:
        result = snapshot_code.push_repo_state(1, str(self.root / "missing"))

        self.assertEqual(result, snapshot_code.RepoStateSnapshot())

    def test_empty_repo_without_commits_returns_empty_snapshot(self) -> None:
        empty_dir = self.root / "empty_repo"
        git.Repo.init(empty_dir)

        result = snapshot_code.push_repo_state(1, str(empty_dir))

        self.assertEqual(result, snapshot_code.RepoStateSnapshot())

    def test_clean_repo_pushes_head_without_creating_commit(self) -> None:
        work_dir, remote_dir, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha

        result = snapshot_code.push_repo_state(42, str(work_dir))

        self.assertEqual(result.commit_hash, original_sha)
        self.assertEqual(result.repo_root, str(work_dir))
        self.assertEqual(
            git.Repo(remote_dir).git.rev_parse("refs/xm-snapshots/launch-42"),
            original_sha,
        )
        self.assertEqual(work_repo.head.commit.hexsha, original_sha)

    def test_dirty_repo_pushes_snapshot_and_preserves_staged_unstaged_untracked(self) -> None:
        work_dir, remote_dir, work_repo = self._create_repo_and_bare_remote()
        original_sha = work_repo.head.commit.hexsha
        original_branch = work_repo.active_branch.name

        # Create staged, unstaged, and untracked changes.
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
        # Local repository state is restored faithfully.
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
        self.assertTrue(work_repo.head.is_detached)
        (work_dir / "tracked.txt").write_text("detached-edit\n", encoding="utf-8")

        result = snapshot_code.push_repo_state(9, str(work_dir))

        self.assertEqual(
            git.Repo(remote_dir).git.rev_parse("refs/xm-snapshots/launch-9"),
            result.commit_hash,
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

    def test_push_failure_returns_commit_hash_and_restores_local_state(self) -> None:
        work_dir = self.root / "bad_remote_repo"
        work_repo = _init_repo_with_commit(work_dir, remote_url=str(self.root / "missing.git"))
        original_sha = work_repo.head.commit.hexsha
        (work_dir / "tracked.txt").write_text("local-change\n", encoding="utf-8")

        result = snapshot_code.push_repo_state(12, str(work_dir))

        self.assertIsNotNone(result.commit_hash)
        self.assertIsNone(result.commit_url)
        self.assertEqual(result.repo_root, str(work_dir))
        self.assertEqual(work_repo.head.commit.hexsha, original_sha)
        self.assertEqual((work_dir / "tracked.txt").read_text(encoding="utf-8"), "local-change\n")

    def test_stash_push_failure_does_not_reset_dirty_working_tree(self) -> None:
        work_dir, _, work_repo = self._create_repo_and_bare_remote()
        (work_dir / "tracked.txt").write_text("must-not-be-lost\n", encoding="utf-8")

        with mock.patch.object(
            snapshot_code,
            "_stash_working_tree",
            side_effect=git.GitCommandError("git stash", 1),
        ):
            result = snapshot_code.push_repo_state(13, str(work_dir))

        self.assertEqual(result.commit_hash, work_repo.head.commit.hexsha)
        self.assertIsNone(result.commit_url)
        self.assertEqual(
            (work_dir / "tracked.txt").read_text(encoding="utf-8"),
            "must-not-be-lost\n",
        )

    def test_stash_pop_failure_logs_recovery_error(self) -> None:
        repo = mock.MagicMock(spec=git.Repo)
        repo.head.is_detached = False
        repo.git.stash.side_effect = git.GitCommandError("git stash pop", 1)

        with self.assertLogs(snapshot_code._LOGGER, level="ERROR") as logs:
            snapshot_code._restore_repo_state(repo, mock.MagicMock(), None, 55)

        self.assertTrue(any("git stash pop" in msg for msg in logs.output))

    def test_prints_clone_and_checkout_instructions_without_leaking_credentials(self) -> None:
        original_sha = "a" * 40
        fake_repo = mock.MagicMock(spec=git.Repo)
        fake_repo.head.is_detached = False
        fake_repo.active_branch = mock.MagicMock()
        fake_repo.is_dirty.return_value = False
        fake_repo.working_dir = str(self.root)
        fake_repo.remotes.origin.url = "https://user:ghp_secret@github.com/google/xmc.git"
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
        self.assertEqual(
            result.commit_url,
            f"https://github.com/google/xmc/commit/{original_sha}",
        )
        self.assertNotIn("ghp_secret", output)
        self.assertIn(f"https://github.com/google/xmc/commit/{original_sha}", output)
        self.assertIn(f"git clone --revision={original_sha} --depth=1", output)

    def test_missing_origin_logs_warning_for_clone_instructions(self) -> None:
        with self.assertLogs(snapshot_code._LOGGER, level="WARNING") as logs:
            snapshot_code._print_snapshot_instructions(1, "abc123", None, None)

        self.assertTrue(any("origin url" in msg for msg in logs.output))


class FindUserCommandTest(unittest.TestCase):
    def test_returns_child_of_interactive_shell_with_no_args(self) -> None:
        shell = _make_fake_process(100, "bash", ["bash"], parent=None)
        launcher = _make_fake_process(101, "python", ["xmanager", "launch", "run.py"], parent=shell)
        child = _make_fake_process(102, "python", ["python", "run.py"], parent=launcher)

        with (
            mock.patch.object(os, "getsid", return_value=50),
            mock.patch.object(psutil, "Process", return_value=child),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["xmanager", "launch", "run.py"])

    def test_returns_child_of_interactive_shell_with_flags_only(self) -> None:
        shell = _make_fake_process(100, "zsh", ["zsh", "-i", "-l"], parent=None)
        launcher = _make_fake_process(101, "python", ["xmc", "run.py"], parent=shell)

        with (
            mock.patch.object(os, "getsid", return_value=50),
            mock.patch.object(psutil, "Process", return_value=launcher),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["xmc", "run.py"])

    def test_skips_non_interactive_shell_running_script(self) -> None:
        outer_shell = _make_fake_process(100, "zsh", ["zsh"], parent=None)
        wrapper = _make_fake_process(101, "bash", ["bash", "launch.sh"], parent=outer_shell)
        child = _make_fake_process(102, "python", ["python", "train.py"], parent=wrapper)

        with (
            mock.patch.object(os, "getsid", return_value=50),
            mock.patch.object(psutil, "Process", return_value=child),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["bash", "launch.sh"])

    def test_falls_back_to_session_leader_when_no_interactive_shell(self) -> None:
        leader = _make_fake_process(200, "systemd", ["systemd"], parent=None)
        launcher = _make_fake_process(201, "python", ["python", "exp.py"], parent=leader)
        child = _make_fake_process(202, "python", ["python", "worker.py"], parent=launcher)

        with (
            mock.patch.object(os, "getsid", return_value=200),
            mock.patch.object(psutil, "Process", return_value=child),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["python", "exp.py"])

    def test_falls_back_to_sys_argv_when_parent_chain_ends(self) -> None:
        proc = _make_fake_process(300, "python", ["python", "exp.py"], parent=None)

        with (
            mock.patch.object(os, "getsid", return_value=1),
            mock.patch.object(psutil, "Process", return_value=proc),
            mock.patch.object(sys, "argv", ["prog", "arg1"]),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["prog", "arg1"])

    def test_falls_back_to_sys_argv_on_psutil_access_denied(self) -> None:
        proc = mock.MagicMock(spec=psutil.Process)
        proc.parent.side_effect = psutil.AccessDenied(pid=1)

        with (
            mock.patch.object(os, "getsid", return_value=1),
            mock.patch.object(psutil, "Process", return_value=proc),
            mock.patch.object(sys, "argv", ["prog", "arg1"]),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["prog", "arg1"])

    def test_falls_back_to_sys_argv_on_psutil_no_such_process(self) -> None:
        with (
            mock.patch.object(os, "getsid", return_value=1),
            mock.patch.object(psutil, "Process", side_effect=psutil.NoSuchProcess(pid=999)),
            mock.patch.object(sys, "argv", ["prog", "fallback"]),
        ):
            self.assertEqual(snapshot_code.find_user_command(), ["prog", "fallback"])

    def test_empty_cmdline_shell_is_not_interactive(self) -> None:
        proc = _make_fake_process(100, "bash", [])

        self.assertFalse(snapshot_code._is_interactive_shell(proc))


class SnapshotLaunchScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_reads_launch_script_from_argv_and_builds_commit_file_url(self) -> None:
        script = self.root / "examples" / "train.py"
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
            "https://github.com/google/xmc/commit/abc123/examples/train.py",
        )
        self.assertEqual(result.launch_script_content, "print('hello')\n")

    def test_falls_back_to_main_module_file_when_argv_not_python(self) -> None:
        script = self.root / "run_exp.py"
        script.write_text("x = 1\n", encoding="utf-8")
        fake_main = types.SimpleNamespace(__file__=str(script))
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(self.root),
        )

        with (
            mock.patch.object(sys, "argv", ["bazel_runner"]),
            mock.patch.dict(sys.modules, {"__main__": fake_main}),
        ):
            result = snapshot_code.snapshot_launch_script(repo_state)

        self.assertEqual(result.launch_script_path, str(script))
        self.assertEqual(
            result.launch_script_url,
            "https://github.com/google/xmc/commit/abc123/run_exp.py",
        )
        self.assertEqual(result.launch_script_content, "x = 1\n")

    def test_uses_path_as_url_when_repo_state_has_no_commit_url(self) -> None:
        script = self.root / "local.py"
        script.write_text("pass\n", encoding="utf-8")

        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(script)]):
            result = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())

        self.assertEqual(result.launch_script_path, str(script))
        self.assertEqual(result.launch_script_url, str(script))
        self.assertEqual(result.launch_script_content, "pass\n")

    def test_uses_path_as_url_when_script_is_outside_repo_root(self) -> None:
        repo_dir = self.root / "repo"
        repo_dir.mkdir()
        outside_script = self.root / "outside.py"
        outside_script.write_text("pass\n", encoding="utf-8")
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(repo_dir),
        )

        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(outside_script)]):
            result = snapshot_code.snapshot_launch_script(repo_state)

        self.assertEqual(result.launch_script_url, str(outside_script))

    def test_empty_launch_script_path_returns_empty_url_even_with_commit_url(self) -> None:
        fake_main = types.SimpleNamespace()
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(self.root),
        )

        with (
            mock.patch.object(sys, "argv", ["xmanager"]),
            mock.patch.dict(sys.modules, {"__main__": fake_main}),
        ):
            result = snapshot_code.snapshot_launch_script(repo_state)

        self.assertEqual(result.launch_script_path, "")
        self.assertEqual(result.launch_script_url, "")
        self.assertIsNone(result.launch_script_content)

    def test_missing_launch_script_returns_none_content(self) -> None:
        missing = self.root / "does_not_exist.py"

        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(missing)]):
            result = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())

        self.assertEqual(result.launch_script_path, str(missing))
        self.assertIsNone(result.launch_script_content)

    def test_multibyte_utf8_and_invalid_bytes_decoded_with_replacement(self) -> None:
        script = self.root / "unicode.py"
        script.write_bytes(b"# \xe2\x9c\x93 \xff\xfe\n")

        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(script)]):
            result = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())

        self.assertEqual(result.launch_script_content, "# \u2713 \ufffd\ufffd\n")

    def test_oversized_launch_script_returns_none_content(self) -> None:
        script = self.root / "huge.py"
        script.write_bytes(b"a" * (snapshot_code._MAX_LAUNCH_SCRIPT_BYTES + 1))

        with (
            mock.patch.object(sys, "argv", ["xmanager", "launch", str(script)]),
            self.assertLogs(snapshot_code._LOGGER, level="WARNING"),
        ):
            result = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())

        self.assertIsNone(result.launch_script_content)

    def test_non_regular_file_fifo_returns_none_without_blocking(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo is not supported on this platform")
        fifo_path = self.root / "pipe.py"
        os.mkfifo(fifo_path)

        with (
            mock.patch.object(sys, "argv", ["xmanager", "launch", str(fifo_path)]),
            self.assertLogs(snapshot_code._LOGGER, level="WARNING"),
        ):
            result = snapshot_code.snapshot_launch_script(snapshot_code.RepoStateSnapshot())

        self.assertIsNone(result.launch_script_content)

    def test_url_encodes_spaces_in_relative_script_path(self) -> None:
        script = self.root / "my folder" / "launch script.py"
        script.parent.mkdir(parents=True)
        script.write_text("pass\n", encoding="utf-8")
        repo_state = snapshot_code.RepoStateSnapshot(
            commit_hash="abc123",
            commit_url="https://github.com/google/xmc/commit/abc123",
            repo_root=str(self.root),
        )

        with mock.patch.object(sys, "argv", ["xmanager", "launch", str(script)]):
            result = snapshot_code.snapshot_launch_script(repo_state)

        self.assertEqual(
            result.launch_script_url,
            "https://github.com/google/xmc/commit/abc123/my%20folder/launch%20script.py",
        )


if __name__ == "__main__":
    unittest.main()
