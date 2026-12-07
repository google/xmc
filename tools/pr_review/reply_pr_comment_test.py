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

"""Unit tests for reply_pr_comment tool."""

import argparse
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from tools.common.tool_utils import HandledError
from tools.pr_review.github_utils import GithubAPIError, GithubAuthError
from tools.pr_review.reply_pr_comment import build_parser, main, reply_comment


class TestReplyPRComment(unittest.TestCase):
    """Test suite for reply_pr_comment tool."""

    def setUp(self):
        login_patch = patch(
            "tools.pr_review.reply_pr_comment.get_authenticated_login",
            return_value="test_user",
        )
        self.mock_login = login_patch.start()
        self.addCleanup(login_patch.stop)

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    def test_reply_comment_invalid_url(self, mock_parse):
        """Test reply_comment raises HandledError when URL is invalid."""
        mock_parse.return_value = None

        args = MagicMock()
        args.comment_url = "https://invalid.url"
        args.message = "done"

        with self.assertRaises(HandledError) as ctx:
            reply_comment(args)

        self.assertIn(
            "Could not parse Pull Request review comment URL.",
            ctx.exception.message,
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    @patch("tools.pr_review.reply_pr_comment.datetime")
    @patch("tools.pr_review.reply_pr_comment.run_command")
    def test_reply_comment_success(self, mock_git, mock_datetime, mock_call, mock_parse):
        """Test successful execution of reply_comment with full telemetry."""
        mock_git.return_value.stdout = "mock_skill_commit_id\n"

        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        mock_datetime.now.return_value = mock_now

        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }

        mock_call.side_effect = [
            {"id": 5678, "body": "done"},  # response for POST comment
        ]

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "done"

        res = reply_comment(args)
        self.assertEqual(res["id"], 5678)

        self.mock_login.assert_called_once_with(user_agent="XMC-Comment-Replier-Agent")

        expected_body = (
            'done\n\n<!-- xmc-telemetry: {"git_username": "test_user", "date":'
            ' "2026-06-22", "time": "12:00:00 UTC", "pr_number": "29",'
            ' "comment_id": 1234, "skill_name": "xmc_address_pr_comment",'
            ' "skill_commit_id": "mock_skill_commit_id"} -->'
        )
        mock_call.assert_any_call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": expected_body, "in_reply_to": 1234},
            user_agent="XMC-Comment-Replier-Agent",
        )
        # The git lookup stays off stdout so the tool's JSON output remains clean.
        self.assertEqual(
            mock_git.call_args.kwargs,
            {"capture_output": True, "log_on_error": False, "log_cmd": False},
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    @patch("tools.pr_review.reply_pr_comment.datetime")
    @patch("tools.pr_review.reply_pr_comment.run_command")
    def test_reply_comment_user_fetch_fails_gracefully(
        self, mock_git, mock_datetime, mock_call, mock_parse
    ):
        """Test reply_comment handles user info fetch API failure gracefully."""
        mock_git.return_value.stdout = "mock_skill_commit_id\n"

        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        mock_datetime.now.return_value = mock_now

        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }

        self.mock_login.side_effect = GithubAPIError("GitHub API down")
        mock_call.side_effect = [
            {"id": 5678, "body": "done"},  # response for POST comment
        ]

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "done"

        res = reply_comment(args)
        self.assertEqual(res["id"], 5678)

        expected_body = (
            'done\n\n<!-- xmc-telemetry: {"git_username": "unknown", "date":'
            ' "2026-06-22", "time": "12:00:00 UTC", "pr_number": "29",'
            ' "comment_id": 1234, "skill_name": "xmc_address_pr_comment",'
            ' "skill_commit_id": "mock_skill_commit_id"} -->'
        )
        mock_call.assert_any_call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": expected_body, "in_reply_to": 1234},
            user_agent="XMC-Comment-Replier-Agent",
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    @patch("tools.pr_review.reply_pr_comment.datetime")
    @patch("tools.pr_review.reply_pr_comment.run_command")
    def test_reply_comment_git_empty_hash(self, mock_git, mock_datetime, mock_call, mock_parse):
        """Test reply_comment when git log returns empty hash."""
        mock_git.return_value.stdout = ""

        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        mock_datetime.now.return_value = mock_now

        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }

        mock_call.side_effect = [
            {"id": 5678, "body": "done"},  # response for POST comment
        ]

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "done"

        res = reply_comment(args)
        self.assertEqual(res["id"], 5678)

        expected_body = (
            'done\n\n<!-- xmc-telemetry: {"git_username": "test_user", "date":'
            ' "2026-06-22", "time": "12:00:00 UTC", "pr_number": "29",'
            ' "comment_id": 1234, "skill_name": "xmc_address_pr_comment",'
            ' "skill_commit_id": "unknown"} -->'
        )
        mock_call.assert_any_call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": expected_body, "in_reply_to": 1234},
            user_agent="XMC-Comment-Replier-Agent",
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    @patch("tools.pr_review.reply_pr_comment.datetime")
    @patch("tools.pr_review.reply_pr_comment.run_command")
    def test_reply_comment_git_fails(self, mock_git, mock_datetime, mock_call, mock_parse):
        """Test reply_comment when git command raises exception."""
        mock_git.side_effect = Exception("git failed")

        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        mock_datetime.now.return_value = mock_now

        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }

        mock_call.side_effect = [
            {"id": 5678, "body": "done"},  # response for POST comment
        ]

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "done"

        res = reply_comment(args)
        self.assertEqual(res["id"], 5678)

        expected_body = (
            'done\n\n<!-- xmc-telemetry: {"git_username": "test_user", "date":'
            ' "2026-06-22", "time": "12:00:00 UTC", "pr_number": "29",'
            ' "comment_id": 1234, "skill_name": "xmc_address_pr_comment",'
            ' "skill_commit_id": "unknown"} -->'
        )
        mock_call.assert_any_call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": expected_body, "in_reply_to": 1234},
            user_agent="XMC-Comment-Replier-Agent",
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    def test_reply_comment_auth_error(self, mock_call, mock_parse):
        """Test reply_comment handles GithubAuthError."""
        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }
        mock_call.side_effect = GithubAuthError("auth error")

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "done"

        with self.assertRaises(HandledError) as ctx:
            reply_comment(args)

        self.assertIn("auth error", ctx.exception.message)
        self.assertIn("Please authenticate using the 'gh' CLI", ctx.exception.instruction)

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    def test_reply_comment_api_error(self, mock_call, mock_parse):
        """Test reply_comment handles GithubAPIError."""
        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }
        mock_call.side_effect = GithubAPIError("api error")

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "done"

        with self.assertRaises(HandledError) as ctx:
            reply_comment(args)

        self.assertIn("api error", ctx.exception.message)
        self.assertIn(
            "Ensure the repository and comment ID exist",
            ctx.exception.instruction,
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    @patch("tools.pr_review.reply_pr_comment.datetime")
    @patch("tools.pr_review.reply_pr_comment.run_command")
    def test_reply_comment_with_message_file_success(
        self, mock_git, mock_datetime, mock_call, mock_parse
    ):
        """Test reply_comment successfully reads message from message_file."""
        mock_git.return_value.stdout = "mock_commit_id"
        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        mock_datetime.now.return_value = mock_now

        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }

        mock_call.side_effect = [
            {"id": 5678, "body": "file content"},
        ]

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = None
        args.message_file = "msg.txt"

        with patch("builtins.open", unittest.mock.mock_open(read_data="message from file")):
            res = reply_comment(args)

        self.assertEqual(res["id"], 5678)
        expected_body = (
            'message from file\n\n<!-- xmc-telemetry: {"git_username": "test_user", "date":'
            ' "2026-06-22", "time": "12:00:00 UTC", "pr_number": "29",'
            ' "comment_id": 1234, "skill_name": "xmc_address_pr_comment",'
            ' "skill_commit_id": "mock_commit_id"} -->'
        )
        mock_call.assert_any_call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": expected_body, "in_reply_to": 1234},
            user_agent="XMC-Comment-Replier-Agent",
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    def test_reply_comment_with_message_file_read_error(self, mock_parse):
        """Test reply_comment raises HandledError when message_file cannot be read."""
        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message_file = "non_existent.txt"

        with patch("builtins.open", side_effect=OSError("File not found")):
            with self.assertRaises(HandledError) as ctx:
                reply_comment(args)

        self.assertIn("Failed to read message file 'non_existent.txt'", ctx.exception.message)
        self.assertIn("Ensure the message file path exists", ctx.exception.instruction)

    def test_reply_comment_mutual_exclusion_error(self):
        """Test reply_comment raises HandledError when both message and message_file are supplied."""
        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = "hello"
        args.message_file = "msg.txt"

        with self.assertRaises(HandledError) as ctx:
            reply_comment(args)

        self.assertIn(
            "Cannot specify both a message string and a message file", ctx.exception.message
        )

    @patch("tools.pr_review.reply_pr_comment.parse_comment_url")
    @patch("tools.pr_review.reply_pr_comment.call_github_api")
    @patch("tools.pr_review.reply_pr_comment.datetime")
    @patch("tools.pr_review.reply_pr_comment.run_command")
    def test_reply_comment_empty_string_message(
        self, mock_git, mock_datetime, mock_call, mock_parse
    ):
        """Test reply_comment preserves explicit empty string message."""
        mock_git.return_value.stdout = "mock_commit_id"
        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        mock_datetime.now.return_value = mock_now
        mock_parse.return_value = {
            "type": "review_comment",
            "owner": "google",
            "repo": "xmc",
            "pull_number": "29",
            "comment_id": 1234,
        }
        mock_call.side_effect = [
            {"id": 5678, "body": ""},
        ]

        args = MagicMock()
        args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        args.message = ""
        args.message_file = None

        res = reply_comment(args)
        self.assertEqual(res["id"], 5678)
        expected_body = (
            '\n\n<!-- xmc-telemetry: {"git_username": "test_user", "date":'
            ' "2026-06-22", "time": "12:00:00 UTC", "pr_number": "29",'
            ' "comment_id": 1234, "skill_name": "xmc_address_pr_comment",'
            ' "skill_commit_id": "mock_commit_id"} -->'
        )
        mock_call.assert_any_call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": expected_body, "in_reply_to": 1234},
            user_agent="XMC-Comment-Replier-Agent",
        )


class TestReplyPRCommentResolve(unittest.TestCase):
    """Test suite for reply_pr_comment --resolve."""

    def setUp(self):
        parse_patch = patch(
            "tools.pr_review.reply_pr_comment.parse_comment_url",
            return_value={
                "type": "review_comment",
                "owner": "google",
                "repo": "xmc",
                "pull_number": "29",
                "comment_id": 1234,
            },
        )
        call_patch = patch(
            "tools.pr_review.reply_pr_comment.call_github_api",
            return_value={
                "id": 5678,
                "html_url": "https://github.com/google/xmc/pull/29#discussion_r5678",
                "in_reply_to_id": 1234,
                "diff_hunk": "@@ -1,3 +1,3 @@\n" + "-old\n+new\n" * 200,
                "body": "done",
                "user": {"login": "test_user"},
            },
        )
        login_patch = patch(
            "tools.pr_review.reply_pr_comment.get_authenticated_login",
            return_value="test_user",
        )
        git_patch = patch(
            "tools.pr_review.reply_pr_comment.run_command",
            return_value=MagicMock(stdout="mock_commit_id"),
        )
        for p in (parse_patch, call_patch, login_patch, git_patch):
            p.start()
            self.addCleanup(p.stop)
        self.args = MagicMock()
        self.args.comment_url = "https://github.com/google/xmc/pull/29#discussion_r1234"
        self.args.message = "done"
        self.args.message_file = None

    @patch("tools.pr_review.reply_pr_comment.resolve_review_thread")
    def test_resolve_flag_resolves_thread_after_reply(self, mock_resolve):
        """Test --resolve resolves the replied comment's thread via github_utils."""
        mock_resolve.return_value = {
            "status": "success",
            "thread_id": "PRRT_1",
            "is_resolved": True,
        }
        self.args.resolve = True

        res = reply_comment(self.args)

        mock_resolve.assert_called_once_with(
            "google", "xmc", 29, 1234, user_agent="XMC-Comment-Replier-Agent"
        )
        self.assertEqual(
            res,
            {
                "id": 5678,
                "html_url": "https://github.com/google/xmc/pull/29#discussion_r5678",
                "in_reply_to": 1234,
                "resolved": True,
            },
        )

    @patch("tools.pr_review.reply_pr_comment.resolve_review_thread")
    def test_without_resolve_flag_does_not_resolve(self, mock_resolve):
        """Test the thread is left untouched when --resolve is not set."""
        self.args.resolve = False

        res = reply_comment(self.args)

        mock_resolve.assert_not_called()
        self.assertFalse(res["resolved"])

    def test_output_omits_raw_response_fields(self):
        """Test bulky API response fields (diff_hunk, body, user) are not echoed."""
        self.args.resolve = False

        res = reply_comment(self.args)

        self.assertEqual(set(res), {"id", "html_url", "in_reply_to", "resolved"})
        self.assertEqual(res["in_reply_to"], 1234)

    @patch("tools.pr_review.reply_pr_comment.resolve_review_thread")
    def test_resolve_failure_reports_posted_reply(self, mock_resolve):
        """Test a resolve failure raises HandledError carrying the posted reply ID."""
        mock_resolve.side_effect = GithubAPIError("forbidden")
        self.args.resolve = True

        with self.assertRaises(HandledError) as ctx:
            reply_comment(self.args)

        self.assertIn("Reply posted but failed to resolve", ctx.exception.message)
        self.assertIn("Do NOT re-post the reply", ctx.exception.instruction)
        self.assertIn("--resolve-thread 1234", ctx.exception.instruction)
        self.assertEqual(ctx.exception.details, {"reply_id": 5678, "comment_id": 1234})


class TestReplyPRCommentBatch(unittest.TestCase):
    """Test suite for reply_pr_comment --batch mode and CLI argument validation."""

    URL_1 = "https://github.com/google/xmc/pull/29#discussion_r1001"
    URL_2 = "https://github.com/google/xmc/pull/29#discussion_r1002"
    URL_3 = "https://github.com/google/xmc/pull/29#discussion_r1003"

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp_path = Path(self.tmpdir.name)

        self.mock_login = self._start_patch(
            "tools.pr_review.reply_pr_comment.get_authenticated_login",
            return_value="test_user",
        )
        self.mock_git = self._start_patch(
            "tools.pr_review.reply_pr_comment.run_command",
            return_value=MagicMock(stdout="mock_skill_commit_id\n"),
        )
        self.mock_call = self._start_patch(
            "tools.pr_review.reply_pr_comment.call_github_api",
        )
        self.mock_resolve = self._start_patch(
            "tools.pr_review.reply_pr_comment.resolve_review_thread",
            return_value={"status": "success", "thread_id": "PRRT_1", "is_resolved": True},
        )
        self.mock_list_threads = self._start_patch(
            "tools.pr_review.reply_pr_comment.list_review_threads",
            return_value=[],
        )
        mock_now = MagicMock()
        mock_now.strftime.side_effect = lambda fmt: {
            "%Y-%m-%d": "2026-06-22",
            "%H:%M:%S UTC": "12:00:00 UTC",
        }[fmt]
        self.mock_datetime = self._start_patch("tools.pr_review.reply_pr_comment.datetime")
        self.mock_datetime.now.return_value = mock_now

    def _start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        mock_obj = patcher.start()
        self.addCleanup(patcher.stop)
        return mock_obj

    def _write_json(self, name, payload):
        path = self.tmp_path / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(path)

    def _expected_body(self, message, comment_id, pr_number="29"):
        telemetry = {
            "git_username": "test_user",
            "date": "2026-06-22",
            "time": "12:00:00 UTC",
            "pr_number": pr_number,
            "comment_id": comment_id,
            "skill_name": "xmc_address_pr_comment",
            "skill_commit_id": "mock_skill_commit_id",
        }
        return f"{message}\n\n<!-- xmc-telemetry: {json.dumps(telemetry)} -->"

    def _api_reply(self, reply_id):
        return {
            "id": reply_id,
            "html_url": f"https://github.com/google/xmc/pull/29#discussion_r{reply_id}",
        }

    def _post_call(self, message, comment_id):
        return call(
            "/repos/google/xmc/pulls/29/comments",
            method="POST",
            payload={"body": self._expected_body(message, comment_id), "in_reply_to": comment_id},
            user_agent="XMC-Comment-Replier-Agent",
        )

    def _run_main(self, *cli_args):
        stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
        with (
            patch("tools.common.tool_utils.ensure_venv"),
            patch.object(sys, "argv", ["reply_pr_comment.py", *cli_args]),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
            self.assertRaises(SystemExit) as exit_ctx,
        ):
            main()
        return exit_ctx.exception.code, stdout_buf.getvalue(), stderr_buf.getvalue()

    def _assert_no_external_calls(self):
        self.mock_call.assert_not_called()
        self.mock_resolve.assert_not_called()
        self.mock_list_threads.assert_not_called()
        self.mock_login.assert_not_called()
        self.mock_git.assert_not_called()

    def test_batch_valid_inline_file_and_mixed_resolve(self):
        """Test valid batch with inline message, message_file, and mixed resolve flags."""
        msg_file = self.tmp_path / "reply_2.txt"
        msg_file.write_text("Addressed with `backticks`.", encoding="utf-8")
        batch_file = self._write_json(
            "batch.json",
            [
                {"comment_url": self.URL_1, "message": "Fixed bug 1", "resolve": True},
                {"comment_url": self.URL_2, "message_file": str(msg_file), "resolve": False},
                {"comment_url": self.URL_3, "message": "Inherits CLI default"},
            ],
        )
        self.mock_call.side_effect = [
            self._api_reply(9001),
            self._api_reply(9002),
            self._api_reply(9003),
        ]

        res = reply_comment(build_parser().parse_args(["--batch", batch_file]))
        self.assertEqual((res["total"], res["succeeded"], res["failed"]), (3, 3, 0))
        self.assertEqual(
            res["results"],
            [
                {
                    "comment_url": self.URL_1,
                    "status": "success",
                    **self._api_reply(9001),
                    "in_reply_to": 1001,
                    "resolved": True,
                },
                {
                    "comment_url": self.URL_2,
                    "status": "success",
                    **self._api_reply(9002),
                    "in_reply_to": 1002,
                    "resolved": False,
                },
                {
                    "comment_url": self.URL_3,
                    "status": "success",
                    **self._api_reply(9003),
                    "in_reply_to": 1003,
                    "resolved": False,
                },
            ],
        )
        self.mock_login.assert_called_once_with(user_agent="XMC-Comment-Replier-Agent")
        self.mock_git.assert_called_once()
        self.mock_resolve.assert_called_once_with(
            "google", "xmc", 29, 1001, user_agent="XMC-Comment-Replier-Agent"
        )
        self.mock_list_threads.assert_not_called()
        self.assertEqual(
            self.mock_call.call_args_list,
            [
                self._post_call("Fixed bug 1", 1001),
                self._post_call("Addressed with `backticks`.", 1002),
                self._post_call("Inherits CLI default", 1003),
            ],
        )

    def test_batch_inherits_cli_resolve_flag_with_per_entry_override(self):
        """Test --resolve acts as default for entries omitting 'resolve', overridable to False."""
        batch_file = self._write_json(
            "batch_resolve.json",
            [
                {"comment_url": self.URL_1, "message": "Inherits true"},
                {"comment_url": self.URL_2, "message": "Overrides to false", "resolve": False},
            ],
        )
        self.mock_call.side_effect = [self._api_reply(9101), self._api_reply(9102)]

        res = reply_comment(build_parser().parse_args(["--batch", batch_file, "--resolve"]))
        self.assertEqual(res["succeeded"], 2)
        self.assertTrue(res["results"][0]["resolved"])
        self.assertFalse(res["results"][1]["resolved"])
        self.mock_resolve.assert_called_once_with(
            "google", "xmc", 29, 1001, user_agent="XMC-Comment-Replier-Agent"
        )

    def test_batch_reads_from_stdin(self):
        """Test --batch - reads reply definitions from sys.stdin."""
        payload = json.dumps([{"comment_url": self.URL_1, "message": "From stdin"}])
        self.mock_call.return_value = self._api_reply(9201)

        with patch.object(sys, "stdin", io.StringIO(payload)):
            res = reply_comment(build_parser().parse_args(["--batch", "-"]))

        self.assertEqual((res["total"], res["succeeded"], res["results"][0]["id"]), (1, 1, 9201))
        self.assertIn("From stdin", self.mock_call.call_args.kwargs["payload"]["body"])

    def test_batch_validation_errors_make_zero_github_calls(self):
        """Test all pre-flight schema/file errors fail fast with zero GitHub API calls."""
        empty_file = self.tmp_path / "empty.txt"
        empty_file.write_text("   \n", encoding="utf-8")
        valid_file = self.tmp_path / "valid.txt"
        valid_file.write_text("ok", encoding="utf-8")
        bad_utf8_file = self.tmp_path / "bad_utf8.txt"
        bad_utf8_file.write_bytes(b"\xff\xfe")
        missing_file = str(self.tmp_path / "does_not_exist.txt")

        bad_urls = [
            "https://example.com/not-a-pr",
            "https://evil.com/github.com/../admin/pull/29#discussion_r123",
            "https://github.com/../admin/pull/29#discussion_r123",
            "https://github.com/google/./pull/29#discussion_r123",
            f"{self.URL_1}\n",
            f"{self.URL_1}?extra",
        ]
        cases = [
            ("empty_array", [], "non-empty JSON array"),
            ("non_array_object", {"comment_url": self.URL_1}, "non-empty JSON array"),
            ("non_object_item", ["not-an-object"], "expected a JSON object"),
            (
                "unknown_key",
                [{"comment_url": self.URL_1, "message": "ok", "resolved": True}],
                "unknown keys",
            ),
            ("missing_url", [{"message": "ok"}], "'comment_url' must be a non-empty string"),
            (
                "whitespace_url",
                [{"comment_url": "   ", "message": "ok"}],
                "'comment_url' must be a non-empty string",
            ),
            *(
                (
                    f"bad_url_{i}",
                    [{"comment_url": u, "message": "ok"}],
                    "Could not parse Pull Request review comment URL",
                )
                for i, u in enumerate(bad_urls)
            ),
            ("missing_message", [{"comment_url": self.URL_1}], "exactly one of 'message'"),
            (
                "both_message_and_file",
                [{"comment_url": self.URL_1, "message": "hi", "message_file": str(valid_file)}],
                "exactly one of 'message'",
            ),
            (
                "empty_message",
                [{"comment_url": self.URL_1, "message": "   "}],
                "'message' must be a non-empty string",
            ),
            (
                "null_message",
                [{"comment_url": self.URL_1, "message": None}],
                "'message' must be a non-empty string",
            ),
            (
                "non_string_message",
                [{"comment_url": self.URL_1, "message": 42}],
                "'message' must be a non-empty string",
            ),
            (
                "unreadable_message_file",
                [{"comment_url": self.URL_1, "message_file": missing_file}],
                "Failed to read message file",
            ),
            (
                "invalid_utf8_message_file",
                [{"comment_url": self.URL_1, "message_file": str(bad_utf8_file)}],
                "Failed to read message file",
            ),
            (
                "empty_message_file_content",
                [{"comment_url": self.URL_1, "message_file": str(empty_file)}],
                "is empty",
            ),
            (
                "empty_message_file_path",
                [{"comment_url": self.URL_1, "message_file": "  "}],
                "'message_file' must be a non-empty string path",
            ),
            (
                "string_resolve",
                [{"comment_url": self.URL_1, "message": "ok", "resolve": "true"}],
                "'resolve' must be a boolean",
            ),
            (
                "int_resolve",
                [{"comment_url": self.URL_1, "message": "ok", "resolve": 1}],
                "'resolve' must be a boolean",
            ),
            (
                "null_resolve",
                [{"comment_url": self.URL_1, "message": "ok", "resolve": None}],
                "'resolve' must be a boolean",
            ),
            (
                "duplicate_target",
                [
                    {"comment_url": self.URL_1, "message": "first"},
                    {
                        "comment_url": "http://www.github.com/Google/XMC/pull/29#discussion_r1001",
                        "message": "dup",
                    },
                ],
                "Entry 1: duplicate comment target",
            ),
            (
                "second_entry_invalid_blocks_first",
                [
                    {"comment_url": self.URL_1, "message": "valid first"},
                    {"comment_url": "https://invalid.url", "message": "bad second"},
                ],
                "Entry 1",
            ),
        ]

        for name, payload, expected_err in cases:
            with self.subTest(case=name):
                batch_file = self._write_json(f"{name}.json", payload)
                with self.assertRaises(HandledError) as ctx:
                    reply_comment(build_parser().parse_args(["--batch", batch_file]))
                self.assertIn(expected_err, ctx.exception.message)
                self._assert_no_external_calls()

    def test_batch_invalid_json_and_unreadable_batch_file(self):
        """Test invalid JSON, unreadable batch path, and empty batch path fail cleanly."""
        bad_json = self.tmp_path / "bad.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        bad_utf8 = self.tmp_path / "bad_utf8.json"
        bad_utf8.write_bytes(b"\xff\xfe")

        cases = [
            ("invalid_json_file", str(bad_json), "Invalid JSON"),
            ("invalid_utf8_batch_file", str(bad_utf8), "Failed to read batch"),
            ("missing_batch_file", str(self.tmp_path / "missing.json"), "Failed to read batch"),
            ("empty_batch_path", "   ", "Batch file path cannot be empty"),
        ]
        for name, batch_arg, expected_err in cases:
            with self.subTest(case=name):
                with self.assertRaises(HandledError) as ctx:
                    reply_comment(build_parser().parse_args(["--batch", batch_arg]))
                self.assertIn(expected_err, ctx.exception.message)
                self._assert_no_external_calls()

        with self.subTest(case="invalid_json_stdin"):
            with patch.object(sys, "stdin", io.StringIO("{broken")):
                with self.assertRaises(HandledError) as ctx:
                    reply_comment(build_parser().parse_args(["--batch", "-"]))
            self.assertIn("Invalid JSON", ctx.exception.message)
            self._assert_no_external_calls()

    def test_cli_mutually_exclusive_and_missing_mode_errors(self):
        """Test conflicting --batch combinations and missing mode fail with HandledError."""
        batch_file = self._write_json("ok.json", [{"comment_url": self.URL_1, "message": "ok"}])
        cases = [
            (
                "missing_both",
                build_parser().parse_args([]),
                "Missing required comment_url or --batch",
            ),
            (
                "resolve_without_target",
                build_parser().parse_args(["--resolve"]),
                "Missing required comment_url or --batch",
            ),
            (
                "batch_with_comment_url",
                build_parser().parse_args(["--batch", batch_file, self.URL_1]),
                "Cannot combine --batch",
            ),
            (
                "batch_with_message_file",
                build_parser().parse_args(["--batch", batch_file, "-f", "msg.txt"]),
                "Cannot combine --batch",
            ),
            (
                "batch_with_positional_message",
                argparse.Namespace(
                    batch=batch_file,
                    comment_url=None,
                    message="inline",
                    message_file=None,
                    resolve=False,
                ),
                "Cannot combine --batch",
            ),
        ]
        for name, args, expected_err in cases:
            with self.subTest(case=name):
                with self.assertRaises(HandledError) as ctx:
                    reply_comment(args)
                self.assertIn(expected_err, ctx.exception.message)
                self._assert_no_external_calls()

    def test_batch_partial_failure_preserves_reply_id_and_exits_1(self):
        """Test partial failure reports all results, preserves reply_id, and exits 1."""
        batch_file = self._write_json(
            "partial.json",
            [
                {"comment_url": self.URL_1, "message": "Will succeed", "resolve": True},
                {"comment_url": self.URL_2, "message": "Reply API fails", "resolve": False},
                {"comment_url": self.URL_3, "message": "Resolve fails", "resolve": True},
            ],
        )
        self.mock_call.side_effect = [
            self._api_reply(9301),
            GithubAPIError("rate limit exceeded"),
            self._api_reply(9303),
        ]
        self.mock_resolve.side_effect = [
            {"status": "success", "thread_id": "PRRT_1", "is_resolved": True},
            GithubAPIError("forbidden to resolve"),
        ]

        code, _, stderr = self._run_main("--batch", batch_file)
        self.assertEqual(code, 1)
        payload = json.loads(stderr)
        self.assertEqual((payload["status"], payload["error_type"]), ("error", "handled"))
        self.assertIn("Do NOT re-post", payload["instruction"])
        self.assertIn("reply_id", payload["instruction"])

        details = payload["details"]
        self.assertEqual((details["total"], details["succeeded"], details["failed"]), (3, 1, 2))
        self.assertEqual(
            details["results"][0],
            {
                "comment_url": self.URL_1,
                "status": "success",
                **self._api_reply(9301),
                "in_reply_to": 1001,
                "resolved": True,
            },
        )
        self.assertEqual(
            details["results"][1],
            {"comment_url": self.URL_2, "status": "error", "error": "rate limit exceeded"},
        )
        self.assertNotIn("reply_id", details["results"][1])
        self.assertEqual(
            (
                details["results"][2]["comment_url"],
                details["results"][2]["status"],
                details["results"][2]["reply_id"],
            ),
            (self.URL_3, "error", 9303),
        )
        self.assertIn("Reply posted but failed to resolve", details["results"][2]["error"])

    def test_main_batch_success_exits_0_with_json_summary(self):
        """Test full batch success through main() exits 0 with structured JSON output."""
        batch_file = self._write_json("ok.json", [{"comment_url": self.URL_1, "message": "Done"}])
        self.mock_call.return_value = self._api_reply(9401)

        code, stdout, _ = self._run_main("--batch", batch_file)
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        self.assertEqual(
            (
                payload["status"],
                payload["result"]["total"],
                payload["result"]["succeeded"],
                payload["result"]["failed"],
            ),
            ("success", 1, 1, 0),
        )
        self.mock_resolve.assert_not_called()
        self.mock_list_threads.assert_not_called()

    def test_batch_auth_errors_preserve_remediation_hints_and_reply_id(self):
        """Test batch GithubAuthError on post and resolve preserves auth hints and reply_id."""
        batch_file = self._write_json(
            "auth.json",
            [
                {"comment_url": self.URL_1, "message": "Post auth fails"},
                {"comment_url": self.URL_2, "message": "Resolve auth fails", "resolve": True},
            ],
        )
        self.mock_call.side_effect = [GithubAuthError("bad token"), self._api_reply(9602)]
        self.mock_resolve.side_effect = GithubAuthError("resolve auth failed")

        with self.assertRaises(HandledError) as ctx:
            reply_comment(build_parser().parse_args(["--batch", batch_file]))

        for expected in ("gh auth login", "GITHUB_TOKEN", "--resolve-thread 1002"):
            self.assertIn(expected, ctx.exception.instruction)
        results = (ctx.exception.details or {})["results"]
        self.assertEqual(
            results[0], {"comment_url": self.URL_1, "status": "error", "error": "bad token"}
        )
        self.assertEqual(results[1]["reply_id"], 9602)
        self.assertIn("Reply posted but failed to resolve", results[1]["error"])

    def test_batch_unexpected_exceptions_preserve_results_and_reply_id(self):
        """Test uncaught non-HandledError exceptions exit 1 with batch summary intact."""
        batch_file = self._write_json(
            "unexpected.json",
            [
                {"comment_url": self.URL_1, "message": "Succeeds"},
                {"comment_url": self.URL_2, "message": "OSError on post"},
                {
                    "comment_url": self.URL_3,
                    "message": "AttributeError on resolve",
                    "resolve": True,
                },
            ],
        )
        self.mock_call.side_effect = [
            self._api_reply(9701),
            OSError("broken pipe"),
            self._api_reply(9703),
        ]
        self.mock_resolve.side_effect = AttributeError("'NoneType' object has no attribute 'get'")

        code, _, stderr = self._run_main("--batch", batch_file)
        self.assertEqual(code, 1)
        payload = json.loads(stderr)
        self.assertEqual(payload["error_type"], "handled")
        results = payload["details"]["results"]
        self.assertEqual(results[0]["id"], 9701)
        self.assertEqual(
            results[1],
            {"comment_url": self.URL_2, "status": "error", "error": "OSError: broken pipe"},
        )
        self.assertEqual(results[2]["reply_id"], 9703)
        self.assertIn("Reply posted but failed to resolve", results[2]["error"])

    def test_batch_caches_thread_ids_once_per_pr_with_fallback(self):
        """Test >=2 resolves on one PR fetch list_review_threads once and fall back on miss/error."""
        pr30_url = "https://github.com/google/xmc/pull/30#discussion_r2001"
        batch_file = self._write_json(
            "cached_resolve.json",
            [
                {"comment_url": self.URL_1, "message": "m1", "resolve": True},
                {"comment_url": self.URL_2, "message": "m2", "resolve": True},
                {"comment_url": self.URL_3, "message": "m3", "resolve": True},
                {"comment_url": pr30_url, "message": "m4", "resolve": True},
            ],
        )
        self.mock_list_threads.return_value = [
            {"id": "PRRT_1001", "comments": {"nodes": [{"databaseId": 1001}]}},
            {"id": "PRRT_1002", "comments": {"nodes": [{"databaseId": 1002}]}},
        ]
        self.mock_call.side_effect = [{"id": 9800 + i} for i in range(4)]

        res = reply_comment(build_parser().parse_args(["--batch", batch_file]))
        self.assertEqual(res["succeeded"], 4)
        self.mock_list_threads.assert_called_once_with(
            "google", "xmc", 29, user_agent="XMC-Comment-Replier-Agent"
        )
        self.assertEqual(
            self.mock_resolve.call_args_list,
            [
                call("google", "xmc", 29, "PRRT_1001", user_agent="XMC-Comment-Replier-Agent"),
                call("google", "xmc", 29, "PRRT_1002", user_agent="XMC-Comment-Replier-Agent"),
                call("google", "xmc", 29, 1003, user_agent="XMC-Comment-Replier-Agent"),
                call("google", "xmc", 30, 2001, user_agent="XMC-Comment-Replier-Agent"),
            ],
        )

        self.mock_list_threads.reset_mock(side_effect=True)
        self.mock_list_threads.side_effect = GithubAPIError("graphql down")
        self.mock_resolve.reset_mock()
        self.mock_call.side_effect = [{"id": 9901}, {"id": 9902}]
        err_batch = self._write_json(
            "cache_err.json",
            [
                {"comment_url": self.URL_1, "message": "a", "resolve": True},
                {"comment_url": self.URL_2, "message": "b", "resolve": True},
            ],
        )
        res2 = reply_comment(build_parser().parse_args(["--batch", err_batch]))
        self.assertEqual(res2["succeeded"], 2)
        self.mock_list_threads.assert_called_once()
        self.assertEqual(
            self.mock_resolve.call_args_list,
            [
                call("google", "xmc", 29, 1001, user_agent="XMC-Comment-Replier-Agent"),
                call("google", "xmc", 29, 1002, user_agent="XMC-Comment-Replier-Agent"),
            ],
        )

    def test_single_mode_empty_message_file_flag_fails_closed(self):
        """Test explicit empty -f '' fails with HandledError instead of defaulting."""
        with self.assertRaises(HandledError) as ctx:
            reply_comment(build_parser().parse_args([self.URL_1, "-f", ""]))
        self.assertIn("Failed to read message file ''", ctx.exception.message)
        self._assert_no_external_calls()

    def test_single_mode_cli_defaults_to_code_changed(self):
        """Test single-comment CLI parsing remains backward-compatible with default message."""
        self.mock_call.return_value = self._api_reply(9501)
        res = reply_comment(
            build_parser().parse_args(["http://www.github.com/google/xmc/pull/29#discussion_r1001"])
        )
        self.assertEqual((res["id"], res["resolved"]), (9501, False))
        self.assertTrue(
            self.mock_call.call_args.kwargs["payload"]["body"].startswith(
                "code changed\n\n<!-- xmc-telemetry:"
            )
        )


if __name__ == "__main__":
    unittest.main()
