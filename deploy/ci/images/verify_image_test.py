# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for deploy.ci.images.verify_image."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import verify_image

_IMAGES_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _IMAGES_DIR.parents[2]
_REPO_VERSIONS_PATH = _IMAGES_DIR / "versions.json"
_REPO_BAKE_PATH = _IMAGES_DIR / "docker-bake.hcl"
_REPO_TFLINT_PATH = _REPO_ROOT / ".tflint.hcl"


def _create_executable(path: Path, mode: int = 0o755) -> Path:
    """Creates a stub binary file with the given permission mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _load_manifest() -> dict[str, Any]:
    """Loads the repository versions.json baseline fixture."""
    return dict(json.loads(_REPO_VERSIONS_PATH.read_text(encoding="utf-8")))


def _fake_runner_factory(
    overrides: dict[tuple[str, ...], subprocess.CompletedProcess[str]] | None = None,
) -> Any:
    """Creates a hermetic subprocess runner keyed on exact argv tuples."""
    manifest = _load_manifest()
    tools = manifest["tools"]
    defaults: dict[tuple[str, ...], str] = {
        ("python3", "--version"): f"Python {tools['python']['version']}",
        ("node", "--version"): f"v{tools['node']['version']}",
        ("git", "--version"): "git version 2.43.0",
        ("git", "config", "--system", "--get-all", "safe.directory"): "*",
        ("jq", "--version"): "jq-1.7",
        ("curl", "--version"): "curl 8.5.0",
        ("go", "version"): f"go version go{tools['go']['version']} linux/amd64",
        ("ruff", "--version"): f"ruff {tools['ruff']['version']}",
        ("mypy", "--version"): f"mypy {tools['mypy']['version']}",
        ("golangci-lint", "--version"): (
            f"golangci-lint has version {tools['golangci_lint']['version']} "
            f"built with go{tools['go']['version']}"
        ),
        ("actionlint", "-version"): tools["actionlint"]["version"],
        ("buildifier", "-version"): f"buildifier version: {tools['buildifier']['version']}",
        ("shellcheck", "--version"): f"version: {tools['shellcheck']['version']}",
        ("terraform", "version"): f"Terraform v{tools['terraform']['version']}",
        ("/opt/xmc-tools/bin/terraform", "version"): f"Terraform v{tools['terraform']['version']}",
        ("tflint", "--version"): f"TFLint version {tools['tflint']['version']}",
        ("helm", "version", "--short"): f"v{tools['helm']['version']}+g1234",
        ("/opt/xmc-tools/bin/helm", "version", "--short"): f"v{tools['helm']['version']}+g1234",
        ("trivy", "--version"): f"Version: {tools['trivy']['version']}",
        ("gcloud", "version"): f"Google Cloud SDK {tools['google_cloud_cli']['version']}",
        ("gke-gcloud-auth-plugin", "--version"): "Kubernetes v1.32.0",
        ("docker", "--version"): f"Docker version {tools['docker_cli']['version']}",
        ("/opt/xmc-tools/bin/gcluster", "--version"): f"gcluster {tools['hpc_toolkit']['version']}",
        ("/opt/xmc-tools/bin/kubectl", "version", "--client"): (
            f"Client Version: v{tools['kubectl']['version']}"
        ),
        ("/opt/xmc-tools/bin/kind", "--version"): f"kind v{tools['kind']['version']} go1.26",
        ("gcc", "--version"): "gcc (Ubuntu 13.3.0) 13.3.0",
        ("openssl", "version"): "OpenSSL 3.0.13",
        ("patch", "--version"): "GNU patch 2.7.6",
    }

    def _run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        key = tuple(argv)
        if overrides and key in overrides:
            return overrides[key]
        if "--dump-dom" in argv:
            return subprocess.CompletedProcess(
                argv, 0, "<html><head></head><body></body></html>", ""
            )
        return subprocess.CompletedProcess(argv, 0, defaults.get(key, ""), "")

    return _run


class _FakePlaywrightModule:
    """Minimal sync_playwright double for testing headless probe logic."""

    def __init__(self, heading: str = "smoke-ok", fail_on_set_content: bool = False) -> None:
        self._heading = heading
        self._fail_on_set_content = fail_on_set_content
        self.browser_closed = False

    def sync_playwright(self) -> Any:
        heading = self._heading
        fail_on_set_content = self._fail_on_set_content
        outer = self

        class _Page:
            def set_content(self, _html: str) -> None:
                if fail_on_set_content:
                    raise RuntimeError("page render crashed")

            def locator(self, _selector: str) -> Any:
                class _Locator:
                    def text_content(self) -> str:
                        return heading

                return _Locator()

        class _Browser:
            def __enter__(self) -> _Browser:
                return self

            def __exit__(self, *_exc: object) -> None:
                outer.browser_closed = True

            def new_page(self) -> _Page:
                return _Page()

        class _Chromium:
            def launch(self, headless: bool = True) -> _Browser:
                assert headless is True
                return _Browser()

        class _Ctx:
            chromium = _Chromium()

            def __enter__(self) -> _Ctx:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Ctx()


class RunSmokeChecksTest(unittest.TestCase):
    """Tests smoke check logic across all five image roles and failure modes."""

    def test_base_role_passes(self) -> None:
        failures = verify_image.run_smoke_checks(
            "base", _load_manifest(), env={}, runner=_fake_runner_factory()
        )
        self.assertEqual(failures, [])

    def test_lint_role_passes_with_preinstalled_plugin_and_default_env(self) -> None:
        manifest = _load_manifest()
        plugin_ver = manifest["tools"]["tflint_google_plugin"]["version"]
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            _create_executable(bin_dir / "addlicense")
            plugin_dir = Path(tmp) / "plugins"
            _create_executable(
                plugin_dir
                / "github.com"
                / "terraform-linters"
                / "tflint-ruleset-google"
                / plugin_ver
                / "tflint-ruleset-google"
            )
            env = {"PATH": str(bin_dir), "TFLINT_PLUGIN_DIR": str(plugin_dir)}
            failures = verify_image.run_smoke_checks(
                "lint", manifest, env=env, runner=_fake_runner_factory()
            )
            self.assertEqual(failures, [])
            with mock.patch.dict(os.environ, env, clear=False):
                default_env_failures = verify_image.run_smoke_checks(
                    "lint", manifest, runner=_fake_runner_factory()
                )
            self.assertEqual(default_env_failures, [])

    def test_lint_role_reports_missing_addlicense_and_invalid_plugin(self) -> None:
        manifest = _load_manifest()
        plugin_ver = manifest["tools"]["tflint_google_plugin"]["version"]
        failures = verify_image.run_smoke_checks(
            "lint", manifest, env={}, runner=_fake_runner_factory()
        )
        self.assertTrue(any("addlicense" in f for f in failures))
        self.assertTrue(any("TFLINT_PLUGIN_DIR" in f for f in failures))

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            _create_executable(bin_dir / "addlicense")
            plugin_base = (
                Path(tmp)
                / "plugins"
                / "github.com"
                / "terraform-linters"
                / "tflint-ruleset-google"
                / plugin_ver
            )
            env = {"PATH": str(bin_dir), "TFLINT_PLUGIN_DIR": str(Path(tmp) / "plugins")}
            for case, setup in (
                ("missing_dir", lambda: None),
                ("empty_dir", lambda: plugin_base.mkdir(parents=True, exist_ok=True)),
                ("non_executable", lambda: _create_executable(plugin_base / "plugin", mode=0o644)),
            ):
                with self.subTest(case=case):
                    setup()
                    errs = verify_image.run_smoke_checks(
                        "lint", manifest, env=env, runner=_fake_runner_factory()
                    )
                    self.assertTrue(any("missing executable pre-cached plugin" in f for f in errs))

    def test_lint_role_reports_golangci_lint_go_version_mismatch(self) -> None:
        manifest = _load_manifest()
        plugin_ver = manifest["tools"]["tflint_google_plugin"]["version"]
        gl_ver = manifest["tools"]["golangci_lint"]["version"]
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            _create_executable(bin_dir / "addlicense")
            plugin_dir = Path(tmp) / "plugins"
            _create_executable(
                plugin_dir
                / "github.com"
                / "terraform-linters"
                / "tflint-ruleset-google"
                / plugin_ver
                / "tflint-ruleset-google"
            )
            bad_runner = _fake_runner_factory(
                {
                    ("golangci-lint", "--version"): subprocess.CompletedProcess(
                        ["golangci-lint", "--version"],
                        0,
                        f"golangci-lint has version {gl_ver} built with go1.24.0",
                        "",
                    )
                }
            )
            failures = verify_image.run_smoke_checks(
                "lint",
                manifest,
                env={"PATH": str(bin_dir), "TFLINT_PLUGIN_DIR": str(plugin_dir)},
                runner=bad_runner,
            )
            self.assertEqual(len(failures), 1)
            self.assertIn("golangci-lint", failures[0])

    def test_playwright_role_passes_when_runtime_ready(self) -> None:
        fake_pw = _FakePlaywrightModule()
        with tempfile.TemporaryDirectory() as tmp:
            chrome = Path(tmp) / "chromium"
            chrome.write_text("#!/bin/sh\n", encoding="utf-8")
            chrome.chmod(0o755)
            orig_is_dir = Path.is_dir

            def _is_dir(path_obj: Path) -> bool:
                if str(path_obj) == "/ms-playwright":
                    return True
                return orig_is_dir(path_obj)

            with (
                mock.patch.object(Path, "is_dir", _is_dir),
                mock.patch("importlib.import_module", return_value=fake_pw),
            ):
                failures = verify_image.run_smoke_checks(
                    "playwright",
                    _load_manifest(),
                    env={
                        "PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright",
                        "XMC_USE_PREBAKED_ENV": "true",
                        "CHROME_BIN": str(chrome),
                    },
                    runner=_fake_runner_factory(),
                )
        self.assertEqual(failures, [])

    def test_playwright_role_reports_bad_heading_and_missing_env(self) -> None:
        fake_pw = _FakePlaywrightModule(heading="wrong")
        with mock.patch("importlib.import_module", return_value=fake_pw):
            failures = verify_image.run_smoke_checks(
                "playwright", _load_manifest(), env={}, runner=_fake_runner_factory()
            )
        self.assertTrue(any("PLAYWRIGHT_BROWSERS_PATH" in f for f in failures))
        self.assertTrue(any("XMC_USE_PREBAKED_ENV" in f for f in failures))
        self.assertTrue(any("CHROME_BIN" in f for f in failures))
        self.assertTrue(any("unexpected heading" in f for f in failures))

    def test_cloud_role_validates_tools_and_bazelisk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tools_dir = Path(tmp)
            bazelisk = _create_executable(tools_dir / "bazelisk")
            (tools_dir / "bazel").symlink_to(bazelisk)
            cloud_failures = verify_image.run_smoke_checks(
                "cloud",
                _load_manifest(),
                env={},
                runner=_fake_runner_factory(),
                cloud_tools_dir=tools_dir,
            )
        self.assertEqual(cloud_failures, [])

    def test_playwright_probe_handles_import_error(self) -> None:
        with mock.patch("importlib.import_module", side_effect=ImportError("no playwright")):
            err = verify_image._probe_playwright_python()
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("no playwright", err)

    def test_playwright_probe_closes_browser_on_page_error(self) -> None:
        fake_pw = _FakePlaywrightModule(fail_on_set_content=True)
        with mock.patch("importlib.import_module", return_value=fake_pw):
            err = verify_image._probe_playwright_python()
        self.assertTrue(fake_pw.browser_closed)
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("page render crashed", err)

    def test_cloud_and_e2e_roles_validate_tools_and_bazelisk(self) -> None:
        fake_pw = _FakePlaywrightModule()
        with tempfile.TemporaryDirectory() as tmp:
            chrome = Path(tmp) / "chromium"
            chrome.write_text("#!/bin/sh\n", encoding="utf-8")
            chrome.chmod(0o755)
            orig_is_dir = Path.is_dir
            orig_is_file = Path.is_file
            orig_exists = Path.exists
            orig_access = verify_image.os.access

            def _is_dir(p: Path) -> bool:
                return str(p) == "/ms-playwright" or orig_is_dir(p)

            def _is_file(p: Path) -> bool:
                return str(p) == "/opt/xmc-tools/bin/bazelisk" or orig_is_file(p)

            def _exists(p: Path) -> bool:
                return str(p) == "/opt/xmc-tools/bin/bazel" or orig_exists(p)

            def _access(path: Any, mode: int) -> bool:
                if str(path).startswith("/opt/xmc-tools/bin/bazel"):
                    return True
                return orig_access(path, mode)

            with (
                mock.patch.object(Path, "is_dir", _is_dir),
                mock.patch.object(Path, "is_file", _is_file),
                mock.patch.object(Path, "exists", _exists),
                mock.patch.object(verify_image.os, "access", _access),
                mock.patch("importlib.import_module", return_value=fake_pw),
            ):
                cloud_failures = verify_image.run_smoke_checks(
                    "cloud",
                    _load_manifest(),
                    env={},
                    runner=_fake_runner_factory(),
                )
                e2e_failures = verify_image.run_smoke_checks(
                    "e2e",
                    _load_manifest(),
                    env={
                        "PLAYWRIGHT_BROWSERS_PATH": "/ms-playwright",
                        "XMC_USE_PREBAKED_ENV": "true",
                        "CHROME_BIN": str(chrome),
                    },
                    runner=_fake_runner_factory(),
                )
        self.assertEqual(cloud_failures, [])
        self.assertEqual(e2e_failures, [])

    def test_cloud_extras_reports_missing_nonexec_and_broken_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tools_dir = Path(tmp)
            missing = verify_image._check_cloud_extras(tools_dir)
            self.assertEqual(len(missing), 2)
            self.assertTrue(any("bazelisk: missing executable" in f for f in missing))
            self.assertTrue(any("bazel: missing executable/symlink" in f for f in missing))

            _create_executable(tools_dir / "bazelisk", mode=0o644)
            (tools_dir / "bazel").symlink_to(tools_dir / "nonexistent")
            broken = verify_image._check_cloud_extras(tools_dir)
            self.assertEqual(len(broken), 2)
            self.assertTrue(any("bazelisk: missing executable" in f for f in broken))
            self.assertTrue(any("bazel: broken symlink ->" in f for f in broken))

    def test_tflint_google_plugin_version_matches_tflint_hcl(self) -> None:
        manifest = _load_manifest()
        tflint_hcl = _REPO_TFLINT_PATH.read_text(encoding="utf-8")
        match = re.search(
            r'plugin\s+"google"\s*\{[^}]*version\s*=\s*"([^"]+)"', tflint_hcl, re.DOTALL
        )
        self.assertIsNotNone(match, ".tflint.hcl must declare plugin 'google' version")
        assert match is not None
        self.assertEqual(manifest["tools"]["tflint_google_plugin"]["version"], match.group(1))

    def test_reports_nonzero_exit_and_version_mismatch(self) -> None:
        bad_runner = _fake_runner_factory(
            {
                ("python3", "--version"): subprocess.CompletedProcess(["python3"], 1, "", "boom"),
                ("node", "--version"): subprocess.CompletedProcess(["node"], 0, "v18.0.0", ""),
            }
        )
        failures = verify_image.run_smoke_checks(
            "base", _load_manifest(), env={}, runner=bad_runner
        )
        self.assertTrue(any("exited 1" in f for f in failures))
        self.assertTrue(any("expected 'v22." in f for f in failures))

    def test_rejects_prefix_version_match(self) -> None:
        runner = _fake_runner_factory(
            {
                ("python3", "--version"): subprocess.CompletedProcess(
                    ["python3"], 0, "Python 3.13.18", ""
                )
            }
        )
        err = verify_image._run_command_expectation(
            verify_image.CommandExpectation(
                "python3", ("python3", "--version"), ("Python 3.13.1",)
            ),
            runner,
        )
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("expected 'Python 3.13.1'", err)

    def test_reports_missing_or_partial_git_safe_directory(self) -> None:
        safe_argv = ("git", "config", "--system", "--get-all", "safe.directory")
        for output in ("", "/workspace/*"):
            with self.subTest(output=output):
                runner = _fake_runner_factory(
                    {safe_argv: subprocess.CompletedProcess(list(safe_argv), 0, output, "")}
                )
                failures = verify_image.run_smoke_checks("base", _load_manifest(), runner=runner)
                self.assertEqual(len(failures), 1)
                self.assertIn("git-safe-dir: expected line '*'", failures[0])

    def test_handles_oserror_empty_argv_and_none_output(self) -> None:
        def _raising_runner(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            raise FileNotFoundError(argv[0])

        with self.subTest(case="oserror"):
            err = verify_image._run_command_expectation(
                verify_image.CommandExpectation("missing", ("nope",)), _raising_runner
            )
            self.assertIsNotNone(err)
            assert err is not None
            self.assertIn("failed to execute nope", err)

        with self.subTest(case="empty_argv"):
            empty_err = verify_image._run_command_expectation(
                verify_image.CommandExpectation("empty", ()), _raising_runner
            )
            self.assertIsNotNone(empty_err)
            assert empty_err is not None
            self.assertIn("argv is empty", empty_err)

        with self.subTest(case="none_output"):
            none_runner = _fake_runner_factory(
                {("node", "--version"): subprocess.CompletedProcess(["node"], 0, None, None)}
            )
            none_err = verify_image._run_command_expectation(
                verify_image.CommandExpectation("node", ("node", "--version"), ("None",)),
                none_runner,
            )
            self.assertIsNotNone(none_err)
            assert none_err is not None
            self.assertIn("expected 'None'", none_err)

    def test_preserves_stderr_and_tail_on_long_failure_output(self) -> None:
        long_stdout = "noise\n" * 400 + "TAIL_MARKER"
        runner = _fake_runner_factory(
            {
                ("python3", "--version"): subprocess.CompletedProcess(
                    ["python3"], 1, long_stdout, "ROOT_ERR"
                )
            }
        )
        err = verify_image._run_command_expectation(
            verify_image.CommandExpectation("python3", ("python3", "--version")), runner
        )
        self.assertIsNotNone(err)
        assert err is not None
        self.assertIn("TAIL_MARKER", err)

    def test_rejects_unsupported_role_and_invalid_manifest(self) -> None:
        with self.assertRaises(ValueError):
            verify_image.run_smoke_checks("invalid", _load_manifest())
        with self.assertRaises(ValueError):
            verify_image._tool_version({}, "go")
        with self.assertRaises(ValueError):
            verify_image._tool_version({"tools": {}}, "python")
        with self.assertRaises(ValueError):
            verify_image._tool_version({"tools": {"python": {"version": "   "}}}, "python")

    def test_valid_roles_match_bake_default_group(self) -> None:
        bake_text = _REPO_BAKE_PATH.read_text(encoding="utf-8")
        match = re.search(
            r'group\s+"default"\s*\{[^}]*targets\s*=\s*\[([^\]]+)\]', bake_text, re.DOTALL
        )
        self.assertIsNotNone(match)
        assert match is not None
        targets = re.findall(r'"([^"]+)"', match.group(1))
        self.assertEqual(tuple(t.removeprefix("ci-") for t in targets), verify_image.VALID_ROLES)


class VerifyImageCliTest(unittest.TestCase):
    """Tests CLI exit codes and error reporting."""

    def test_cli_returns_zero_on_pass(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(verify_image, "run_smoke_checks", return_value=[]),
            mock.patch("sys.stdout", out),
        ):
            rc = verify_image.main(["--role", "base", "--versions", str(_REPO_VERSIONS_PATH)])
        self.assertEqual(rc, 0)
        self.assertIn("PASS:", out.getvalue())

    def test_cli_returns_one_on_failures(self) -> None:
        err = io.StringIO()
        with (
            mock.patch.object(verify_image, "run_smoke_checks", return_value=["go: bad version"]),
            mock.patch("sys.stderr", err),
        ):
            rc = verify_image.main(["--role", "lint", "--versions", str(_REPO_VERSIONS_PATH)])
        self.assertEqual(rc, 1)
        self.assertIn("FAIL: go: bad version", err.getvalue())

    def test_cli_returns_one_on_non_object_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("123", encoding="utf-8")
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                rc = verify_image.main(["--role", "base", "--versions", str(bad)])
            self.assertEqual(rc, 1)
            self.assertIn("SMOKE TEST ERROR", err.getvalue())


if __name__ == "__main__":
    unittest.main()
