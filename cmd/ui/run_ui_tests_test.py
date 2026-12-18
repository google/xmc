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
"""Tests for the Angular UI unit test runner."""

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_DIR = os.path.dirname(os.path.abspath(__file__))
if _DIR not in sys.path:
    sys.path.insert(0, _DIR)

import run_ui_tests  # noqa: E402


class MissingDependenciesErrorTest(unittest.TestCase):
    """Tests for run_ui_tests.missing_dependencies_error."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ui_dir = tmp.name

    def test_returns_none_when_angular_cli_is_installed(self):
        bin_dir = Path(self.ui_dir, "node_modules", ".bin")
        bin_dir.mkdir(parents=True)
        (bin_dir / "ng").touch()

        self.assertIsNone(run_ui_tests.missing_dependencies_error(self.ui_dir))

    def test_names_npm_ci_when_node_modules_is_missing(self):
        error = run_ui_tests.missing_dependencies_error(self.ui_dir)

        self.assertEqual(
            error,
            f"The UI dependencies are not installed: {self.ui_dir}/node_modules/.bin/ng is "
            f"missing. Run `cd {self.ui_dir} && npm ci --prefer-offline --no-audit && "
            "npx playwright install chromium`, then re-run the UI tests.",
        )

    def test_reports_partial_install_without_angular_cli(self):
        Path(self.ui_dir, "node_modules").mkdir()

        self.assertIsNotNone(run_ui_tests.missing_dependencies_error(self.ui_dir))


class MainTest(unittest.TestCase):
    """Tests for run_ui_tests.main."""

    @mock.patch.object(run_ui_tests.subprocess, "run")
    @mock.patch.object(run_ui_tests, "missing_dependencies_error", return_value="install deps")
    def test_exits_before_running_tests_when_dependencies_are_missing(self, _, mock_run):
        stderr = io.StringIO()
        with mock.patch.object(sys, "stderr", stderr), self.assertRaises(SystemExit) as cm:
            run_ui_tests.main()

        self.assertEqual(cm.exception.code, 1)
        self.assertEqual(stderr.getvalue(), "install deps\n")
        mock_run.assert_not_called()

    @mock.patch.object(run_ui_tests.subprocess, "run")
    @mock.patch.object(run_ui_tests, "missing_dependencies_error", return_value=None)
    def test_exits_with_ng_test_return_code_when_dependencies_are_installed(self, _, mock_run):
        cases = [
            (
                "nvm_sh_present",
                True,
                ["bash", "-c", "source /fake/home/.nvm/nvm.sh && npx ng test --watch=false"],
            ),
            (
                "nvm_sh_absent",
                False,
                ["npx", "ng", "test", "--watch=false"],
            ),
        ]
        for label, nvm_exists, expected_cmd in cases:
            with self.subTest(case=label):
                mock_run.reset_mock()
                mock_run.return_value.returncode = 3
                with (
                    mock.patch.object(
                        run_ui_tests, "_resolve_user_home", return_value="/fake/home"
                    ),
                    mock.patch.object(
                        run_ui_tests.os.path, "exists", return_value=nvm_exists
                    ) as mock_exists,
                    mock.patch.object(sys, "stdout", io.StringIO()),
                    self.assertRaises(SystemExit) as cm,
                ):
                    run_ui_tests.main()

                self.assertEqual(cm.exception.code, 3)
                mock_exists.assert_called_once_with("/fake/home/.nvm/nvm.sh")
                mock_run.assert_called_once()
                cmd_args = mock_run.call_args.args[0]
                self.assertIsInstance(cmd_args, list)
                self.assertEqual(cmd_args, expected_cmd)
                self.assertFalse(mock_run.call_args.kwargs.get("shell", False))

    def test_default_playwright_browsers_path_by_platform(self):
        self.assertEqual(
            run_ui_tests.default_playwright_browsers_path("/fake/home", platform="linux"),
            "/fake/home/.cache/ms-playwright",
        )
        self.assertEqual(
            run_ui_tests.default_playwright_browsers_path("/Users/dev", platform="darwin"),
            "/Users/dev/Library/Caches/ms-playwright",
        )
        with mock.patch.dict(run_ui_tests.os.environ, {}, clear=True):
            self.assertEqual(
                run_ui_tests.default_playwright_browsers_path("/Users/dev", platform="win32"),
                "/Users/dev/AppData/Local/ms-playwright",
            )
        with mock.patch.dict(
            run_ui_tests.os.environ, {"LOCALAPPDATA": "/custom/localappdata"}, clear=True
        ):
            self.assertEqual(
                run_ui_tests.default_playwright_browsers_path("/Users/dev", platform="win32"),
                "/custom/localappdata/ms-playwright",
            )

    @mock.patch.object(run_ui_tests.subprocess, "run")
    @mock.patch.object(run_ui_tests, "missing_dependencies_error", return_value=None)
    def test_propagates_playwright_browsers_path_without_overriding_explicit_env(self, _, mock_run):
        mock_run.return_value.returncode = 0
        cases = [
            ("default_from_user_home_linux", {}, "linux", "/fake/home/.cache/ms-playwright"),
            (
                "default_from_user_home_darwin",
                {},
                "darwin",
                "/fake/home/Library/Caches/ms-playwright",
            ),
            (
                "empty_env_falls_back_to_user_home",
                {"PLAYWRIGHT_BROWSERS_PATH": ""},
                "linux",
                "/fake/home/.cache/ms-playwright",
            ),
            (
                "preserves_explicit_env",
                {"PLAYWRIGHT_BROWSERS_PATH": "/custom/pw"},
                "linux",
                "/custom/pw",
            ),
        ]
        for label, base_env, platform_name, expected_pw_path in cases:
            with self.subTest(case=label):
                mock_run.reset_mock()
                with (
                    mock.patch.dict(run_ui_tests.os.environ, base_env, clear=True),
                    mock.patch.object(
                        run_ui_tests, "_resolve_user_home", return_value="/fake/home"
                    ),
                    mock.patch.object(run_ui_tests.os.path, "exists", return_value=False),
                    mock.patch.object(run_ui_tests.sys, "platform", platform_name),
                    mock.patch.object(sys, "stdout", io.StringIO()),
                    self.assertRaises(SystemExit) as cm,
                ):
                    run_ui_tests.main()

                self.assertEqual(cm.exception.code, 0)
                passed_env = mock_run.call_args.kwargs["env"]
                self.assertEqual(passed_env["PLAYWRIGHT_BROWSERS_PATH"], expected_pw_path)

    def test_resolve_user_home_uses_pwd_when_available_and_falls_back_when_none(self):
        fake_pwd = mock.Mock()
        fake_pwd.getpwuid.return_value = mock.Mock(pw_dir="/passwd/home")
        with (
            mock.patch.object(run_ui_tests, "pwd", fake_pwd),
            mock.patch.object(run_ui_tests.os, "getuid", return_value=1000, create=True),
        ):
            self.assertEqual(run_ui_tests._resolve_user_home(), "/passwd/home")

        for exc in (KeyError(1000), OSError("passwd unavailable")):
            with self.subTest(exc=type(exc).__name__):
                fake_pwd.getpwuid.side_effect = exc
                with (
                    mock.patch.object(run_ui_tests, "pwd", fake_pwd),
                    mock.patch.object(run_ui_tests.os, "getuid", return_value=1000, create=True),
                    mock.patch.object(
                        run_ui_tests.os.path, "expanduser", return_value="/fallback/home"
                    ),
                ):
                    self.assertEqual(run_ui_tests._resolve_user_home(), "/fallback/home")

        with (
            mock.patch.object(run_ui_tests, "pwd", None),
            mock.patch.object(run_ui_tests.os.path, "expanduser", return_value="/Users/dev"),
        ):
            self.assertEqual(run_ui_tests._resolve_user_home(), "/Users/dev")

        fake_pwd.getpwuid.side_effect = None
        fake_pwd.getpwuid.return_value = mock.Mock(pw_dir="")
        with (
            mock.patch.object(run_ui_tests, "pwd", fake_pwd),
            mock.patch.object(run_ui_tests.os, "getuid", return_value=1000, create=True),
            mock.patch.object(run_ui_tests.os.path, "expanduser", return_value="~"),
        ):
            self.assertIsNone(run_ui_tests._resolve_user_home())

    @mock.patch.object(run_ui_tests.subprocess, "run")
    @mock.patch.object(run_ui_tests, "missing_dependencies_error", return_value=None)
    def test_skips_relative_home_paths_when_user_home_unavailable(self, _, mock_run):
        mock_run.return_value.returncode = 0
        with (
            mock.patch.dict(run_ui_tests.os.environ, {"PATH": "/usr/bin"}, clear=True),
            mock.patch.object(run_ui_tests, "_resolve_user_home", return_value=None),
            mock.patch.object(run_ui_tests.os.path, "exists") as mock_exists,
            mock.patch.object(sys, "stdout", io.StringIO()),
            self.assertRaises(SystemExit) as cm,
        ):
            run_ui_tests.main()

        self.assertEqual(cm.exception.code, 0)
        mock_exists.assert_not_called()
        passed_env = mock_run.call_args.kwargs["env"]
        self.assertEqual(passed_env["PATH"], "/usr/bin")
        self.assertNotIn("PLAYWRIGHT_BROWSERS_PATH", passed_env)

    @mock.patch.object(
        run_ui_tests.subprocess, "run", side_effect=FileNotFoundError("No such file: 'npx'")
    )
    @mock.patch.object(run_ui_tests, "missing_dependencies_error", return_value=None)
    def test_exits_with_error_when_subprocess_raises_os_error(self, _, _mock_run):
        stderr = io.StringIO()
        with (
            mock.patch.object(run_ui_tests, "_resolve_user_home", return_value="/fake/home"),
            mock.patch.object(run_ui_tests.os.path, "exists", return_value=False),
            mock.patch.object(sys, "stdout", io.StringIO()),
            mock.patch.object(sys, "stderr", stderr),
            self.assertRaises(SystemExit) as cm,
        ):
            run_ui_tests.main()

        self.assertEqual(cm.exception.code, 1)
        self.assertIn("Failed to execute 'npx'", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
