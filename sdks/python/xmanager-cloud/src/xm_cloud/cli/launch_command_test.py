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
"""Unit tests for `xm_cloud.cli.launch_command`."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from xm_cloud.cli import launch_command


class _FakeFlags:
    """Minimal stand-in for `absl.flags` so tests run without `absl-py`."""

    def __init__(self, initial: dict[str, Any] | None = None) -> None:
        self.FLAGS: dict[str, Any] = dict(initial or {})
        self.defined: list[str] = []

    def DEFINE_string(self, name: str, default: Any, help_text: str) -> None:
        del help_text
        self.FLAGS[name] = default
        self.defined.append(name)


class _TrackingStream(io.StringIO):
    """Stream that records whether `flush()` was called."""

    def __init__(self) -> None:
        super().__init__()
        self.flushed = False

    def flush(self) -> None:
        self.flushed = True
        super().flush()


class LaunchCommandTest(unittest.TestCase):
    """Unit tests for `xmc launch`."""

    def _run(
        self,
        argv: list[str],
        *,
        subprocess_run: Any = None,
        absl_loader: Any = None,
        err: io.StringIO | None = None,
    ) -> tuple[int, str, str]:
        out = io.StringIO()
        err_stream = io.StringIO() if err is None else err
        kwargs: dict[str, Any] = {"out": out, "err": err_stream}
        if subprocess_run is not None:
            kwargs["subprocess_run"] = subprocess_run
        if absl_loader is not None:
            kwargs["absl_loader"] = absl_loader
        code = launch_command.run_launch(argv, **kwargs)
        return code, out.getvalue(), err_stream.getvalue()

    def test_help_prints_usage_and_exits_0(self) -> None:
        for flag in ("-h", "--help"):
            with self.subTest(flag=flag):
                code, out, err = self._run([flag])

                self.assertEqual((code, err), (0, ""))
                self.assertTrue(out.startswith("usage: xmc launch "))

    def test_missing_target_is_a_usage_error(self) -> None:
        for argv in ([], ["--"]):
            with self.subTest(argv=argv):
                code, out, err = self._run(argv)

                self.assertEqual((code, out), (2, ""))
                self.assertIn("please specify a launch script or Bazel target", err)

    def test_unknown_leading_option_is_a_usage_error(self) -> None:
        code, out, err = self._run(["--unknown", "launch.py"])

        self.assertEqual((code, out), (2, ""))
        self.assertIn("unrecognized option '--unknown'", err)

    def test_bazel_command_flag_requires_non_empty_value(self) -> None:
        for argv in (
            ["--xm_bazel_command"],
            ["--xm_bazel_command="],
            ["--xm-bazel-command", "   "],
            ["//foo:launcher", "--xm_bazel_command="],
        ):
            with self.subTest(argv=argv):
                code, out, err = self._run(argv)

                self.assertEqual((code, out), (2, ""))
                self.assertIn("requires a value", err)

    def test_bazel_target_splits_bazel_and_script_flags_on_separator(self) -> None:
        completed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=[], returncode=42
        )
        mock_run = mock.Mock(return_value=completed)

        code, out, err = self._run(
            ["//foo/bar:launcher", "-c", "opt", "--config=cuda", "--", "--lr=0.01"],
            subprocess_run=mock_run,
        )

        self.assertEqual((code, out, err), (42, "", ""))
        mock_run.assert_called_once_with(
            [
                "bazel",
                "run",
                "-c",
                "opt",
                "--config=cuda",
                "//foo/bar:launcher",
                "--",
                "--xm_launch_script=//foo/bar:launcher",
                "--lr=0.01",
            ],
            check=False,
        )

    def test_bazel_target_respects_custom_bazel_command_before_or_after_target(self) -> None:
        cases = [
            (["--xm_bazel_command=/usr/bin/bazelisk", ":local_launcher"], "/usr/bin/bazelisk"),
            (["--xm-bazel-command", "bazelisk", ":local_launcher"], "bazelisk"),
            ([":local_launcher", "--xm_bazel_command=bazelisk", "--", "--lr=0.01"], "bazelisk"),
        ]
        for argv, expected_bin in cases:
            with self.subTest(argv=argv):
                completed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
                    args=[], returncode=0
                )
                mock_run = mock.Mock(return_value=completed)

                code, out, err = self._run(argv, subprocess_run=mock_run)

                self.assertEqual((code, out, err), (0, "", ""))
                expected_script_args = ["--lr=0.01"] if "--lr=0.01" in argv else []
                mock_run.assert_called_once_with(
                    [
                        expected_bin,
                        "run",
                        ":local_launcher",
                        "--",
                        "--xm_launch_script=:local_launcher",
                        *expected_script_args,
                    ],
                    check=False,
                )

    def test_bazel_command_flag_after_separator_is_forwarded_verbatim(self) -> None:
        completed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=[], returncode=0
        )
        mock_run = mock.Mock(return_value=completed)

        code, out, err = self._run(
            ["//foo:launcher", "--", "--xm_bazel_command=other"],
            subprocess_run=mock_run,
        )

        self.assertEqual((code, out, err), (0, "", ""))
        mock_run.assert_called_once_with(
            [
                "bazel",
                "run",
                "//foo:launcher",
                "--",
                "--xm_launch_script=//foo:launcher",
                "--xm_bazel_command=other",
            ],
            check=False,
        )

    def test_bazel_target_warns_and_flushes_err_when_flags_passed_without_separator(self) -> None:
        completed: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
            args=[], returncode=0
        )
        err_stream = _TrackingStream()
        recorded: list[tuple[list[str], bool, bool]] = []

        def fake_run(cmd: list[str], *, check: bool) -> subprocess.CompletedProcess[str]:
            recorded.append((list(cmd), check, err_stream.flushed))
            return completed

        code, out, err = self._run(
            ["//foo:launcher", "--param1=foo"],
            subprocess_run=fake_run,
            err=err_stream,
        )

        self.assertEqual((code, out), (0, ""))
        self.assertEqual(
            recorded,
            [
                (
                    [
                        "bazel",
                        "run",
                        "--param1=foo",
                        "//foo:launcher",
                        "--",
                        "--xm_launch_script=//foo:launcher",
                    ],
                    False,
                    True,
                )
            ],
        )
        self.assertIn("xmc launch //foo:launcher -- --param1=foo", err)

    def test_bazel_missing_executable_returns_127(self) -> None:
        mock_run = mock.Mock(side_effect=FileNotFoundError(2, "No such file", "bazel"))

        code, out, err = self._run(["//foo:launcher"], subprocess_run=mock_run)

        self.assertEqual((code, out), (127, ""))
        self.assertIn("Bazel executable 'bazel' is not installed or not on PATH", err)
        self.assertIn("--xm_bazel_command", err)

    def test_bazel_os_error_and_nul_value_error_return_1(self) -> None:
        for side_effect in (
            PermissionError(13, "Permission denied"),
            ValueError("embedded null byte"),
        ):
            with self.subTest(error=type(side_effect).__name__):
                mock_run = mock.Mock(side_effect=side_effect)

                code, out, err = self._run(["//foo:launcher"], subprocess_run=mock_run)

                self.assertEqual((code, out), (1, ""))
                self.assertIn("failed to run 'bazel'", err)

    def test_python_script_forwards_script_flags_and_strips_single_leading_separator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "my_launcher.py"
            script.write_text("def main(argv):\n    return argv\n", encoding="utf-8")

            cases = [
                (["--lr=0.01", "--batch_size=32"], ["--lr=0.01", "--batch_size=32"]),
                (["--", "--lr=0.01", "--batch_size=32"], ["--lr=0.01", "--batch_size=32"]),
                (["--", "--", "--lr=0.01"], ["--", "--lr=0.01"]),
            ]
            for tail_argv, expected_forwarded in cases:
                with self.subTest(tail_argv=tail_argv):
                    fake_flags = _FakeFlags()
                    mock_app_run = mock.Mock(side_effect=SystemExit(0))
                    code, out, err = self._run(
                        [str(script), *tail_argv],
                        absl_loader=lambda r=mock_app_run, f=fake_flags: (r, f),
                    )

                    self.assertEqual((code, out, err), (0, "", ""))
                    self.assertEqual(fake_flags.defined, ["xm_launch_script"])
                    mock_app_run.assert_called_once_with(
                        mock.ANY,
                        argv=[
                            str(script),
                            f"--xm_launch_script={script}",
                            *expected_forwarded,
                        ],
                    )
                    self.assertNotIn(os.path.abspath(tmp), sys.path)

    def test_leading_double_dash_preserves_trailing_bazel_command_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "-weird.py"
            script.write_text("def main(argv):\n    pass\n", encoding="utf-8")
            mock_app_run = mock.Mock()

            with contextlib.chdir(tmp):
                code, out, err = self._run(
                    ["--", "-weird.py", "--xm_bazel_command=kept"],
                    absl_loader=lambda: (mock_app_run, _FakeFlags()),
                )

            self.assertEqual((code, out, err), (0, "", ""))
            mock_app_run.assert_called_once_with(
                mock.ANY,
                argv=[
                    "-weird.py",
                    "--xm_launch_script=-weird.py",
                    "--xm_bazel_command=kept",
                ],
            )

    def test_python_script_propagates_non_zero_and_string_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "exit_launcher.py"
            script.write_text("def main(argv):\n    pass\n", encoding="utf-8")

            cases = [
                (SystemExit(3), 3, ""),
                (SystemExit("bad flag"), 1, "bad flag\n"),
                (SystemExit(None), 0, ""),
            ]
            for exc, expected_code, expected_err in cases:
                with self.subTest(code=exc.code):
                    mock_app_run = mock.Mock(side_effect=exc)
                    code, out, err = self._run(
                        [str(script)],
                        absl_loader=lambda r=mock_app_run: (r, _FakeFlags()),
                    )

                    self.assertEqual((code, out, err), (expected_code, "", expected_err))

    def test_python_script_does_not_redefine_existing_xm_launch_script_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "launcher.py"
            script.write_text("def main(argv):\n    pass\n", encoding="utf-8")
            fake_flags = _FakeFlags(initial={"xm_launch_script": None})
            mock_app_run = mock.Mock()

            code, out, err = self._run(
                [str(script)],
                absl_loader=lambda: (mock_app_run, fake_flags),
            )

            self.assertEqual((code, out, err), (0, "", ""))
            self.assertEqual(fake_flags.defined, [])

    def test_python_script_supports_eager_and_lazy_sibling_imports_and_restores_sys_path(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "eager_dep_xmc_test.py").write_text("VALUE = 7\n", encoding="utf-8")
            (Path(tmp) / "lazy_dep_xmc_test.py").write_text("VALUE = 11\n", encoding="utf-8")
            script = Path(tmp) / "launcher.py"
            script.write_text(
                "import sys\n"
                "import eager_dep_xmc_test\n"
                "sys.path.insert(0, '/xmc_prepended_marker')\n"
                "def main(argv):\n"
                "    import lazy_dep_xmc_test\n"
                "    return eager_dep_xmc_test.VALUE + lazy_dep_xmc_test.VALUE\n",
                encoding="utf-8",
            )
            captured: list[Any] = []

            def fake_app_run(main_fn: Any, argv: list[str]) -> None:
                captured.append(main_fn(argv))

            try:
                code, out, err = self._run(
                    [str(script)],
                    absl_loader=lambda: (fake_app_run, _FakeFlags()),
                )
            finally:
                sys.modules.pop("eager_dep_xmc_test", None)
                sys.modules.pop("lazy_dep_xmc_test", None)
                if "/xmc_prepended_marker" in sys.path:
                    sys.path.remove("/xmc_prepended_marker")

            self.assertEqual((code, out, err), (0, "", ""))
            self.assertEqual(captured, [18])
            self.assertNotIn(os.path.abspath(tmp), sys.path)

    def test_python_script_registers_and_cleans_sys_modules_for_future_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "sys.py"
            script.write_text(
                "from __future__ import annotations\n"
                "import dataclasses\n"
                "from typing import ClassVar, get_type_hints\n"
                "class Inner:\n"
                "    pass\n"
                "@dataclasses.dataclass\n"
                "class Config:\n"
                "    TAG: ClassVar[str] = 'v1'\n"
                "    inner: Inner | None = None\n"
                "def main(argv):\n"
                "    return (Config.TAG, 'inner' in get_type_hints(Config))\n",
                encoding="utf-8",
            )
            captured: list[Any] = []

            def fake_app_run(main_fn: Any, argv: list[str]) -> None:
                captured.append(main_fn(argv))

            code, out, err = self._run(
                [str(script)],
                absl_loader=lambda: (fake_app_run, _FakeFlags()),
            )

            self.assertEqual((code, out, err), (0, "", ""))
            self.assertEqual(captured, [("v1", True)])
            self.assertIs(sys.modules["sys"], sys)
            self.assertNotIn("_xmc_launch_sys_0", sys.modules)

    def test_script_import_errors_propagate_and_restore_sys_path_and_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "broken_import_xmc.py"
            script.write_text("import _nonexistent_xmc_dep_xyz\n", encoding="utf-8")

            with self.assertRaises(ModuleNotFoundError):
                self._run(
                    [str(script)],
                    absl_loader=lambda: (mock.Mock(), _FakeFlags()),
                )

            self.assertNotIn(os.path.abspath(tmp), sys.path)
            self.assertNotIn("broken_import_xmc", sys.modules)

    def test_default_absl_loader_imports_absl_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "launcher.py"
            script.write_text("def main(argv):\n    pass\n", encoding="utf-8")

            called: list[list[str]] = []
            fake_app = types.SimpleNamespace(run=lambda fn, argv: called.append(list(argv)))
            fake_flags = _FakeFlags()
            fake_absl = types.ModuleType("absl")
            with mock.patch.dict(
                sys.modules,
                {"absl": fake_absl, "absl.app": fake_app, "absl.flags": fake_flags},
            ):
                code, out, err = self._run([str(script)])

            self.assertEqual((code, out, err), (0, "", ""))
            self.assertEqual(called, [[str(script), f"--xm_launch_script={script}"]])

    def test_default_absl_loader_reports_missing_absl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "launcher.py"
            script.write_text("def main(argv):\n    pass\n", encoding="utf-8")

            with mock.patch.dict(sys.modules, {"absl.app": None}):
                code, out, err = self._run([str(script)])

            self.assertEqual((code, out), (1, ""))
            self.assertIn("absl-py is required", err)

    def test_python_script_missing_file_returns_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = str(Path(tmp) / "missing_launch.py")
            code, out, err = self._run([missing])

        self.assertEqual((code, out), (1, ""))
        self.assertIn("file not found", err)

    def test_python_script_invalid_path_returns_1(self) -> None:
        code, out, err = self._run(["bad\x00path.py"])

        self.assertEqual((code, out), (1, ""))
        self.assertIn("cannot access launch script", err)

    def test_python_script_directory_returns_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = self._run([tmp])

        self.assertEqual((code, out), (1, ""))
        self.assertIn("is a directory", err)

    def test_python_script_rejects_non_py_extensionless_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            non_py = Path(tmp) / "extensionless_script"
            non_py.write_text("def main(argv):\n    pass\n", encoding="utf-8")
            code, out, err = self._run(
                [str(non_py)],
                absl_loader=lambda: (mock.Mock(), _FakeFlags()),
            )
        self.assertEqual((code, out), (1, ""))
        self.assertIn("cannot load Python module", err)

    def test_python_script_rejects_fifo(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX FIFOs only")
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "pipe_launcher.py"
            os.mkfifo(fifo)
            code, out, err = self._run([str(fifo)])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("not a regular file", err)

    def test_python_script_rejects_unreadable_file(self) -> None:
        if os.name != "posix" or os.geteuid() == 0:
            self.skipTest("Requires non-root POSIX environment")
        with tempfile.TemporaryDirectory() as tmp:
            unreadable = Path(tmp) / "unreadable.py"
            unreadable.write_text("def main(argv):\n    pass\n", encoding="utf-8")
            unreadable.chmod(0)
            try:
                code, out, err = self._run([str(unreadable)])
            finally:
                unreadable.chmod(0o600)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("not readable", err)

    def test_python_script_without_main_returns_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "no_main.py"
            script.write_text("X = 1\n", encoding="utf-8")

            code, out, err = self._run(
                [str(script)],
                absl_loader=lambda: (mock.Mock(), _FakeFlags()),
            )

        self.assertEqual((code, out), (1, ""))
        self.assertIn("defines no callable `main`", err)


if __name__ == "__main__":
    unittest.main()
