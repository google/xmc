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

"""Unit tests for PlaywrightTestExecutor."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import venv
from collections.abc import Mapping
from importlib import metadata as importlib_metadata
from pathlib import Path
from unittest.mock import MagicMock, patch

from test.e2e.lib.command import run_cmd as real_run_cmd
from test.e2e.lib.config import E2E_VENV_DEPENDENCIES, E2EConfig, E2ETier
from test.e2e.lib.test_executor import (
    PlaywrightTestExecutor,
    verify_local_xmanager_sdk,
)


class TestPlaywrightTestExecutor(unittest.TestCase):
    """Tests for PlaywrightTestExecutor."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.orig_environ = os.environ.copy()
        self.cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            temp_dir=self.tmp_dir.name,
        )
        self.executor = PlaywrightTestExecutor(self.cfg)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.orig_environ)
        self.tmp_dir.cleanup()

    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_setup_venv_creates_venv_and_installs_when_fallback_needed(self, mock_run, mock_exists):
        # Simulate browser path missing so fallback venv path is exercised
        mock_exists.side_effect = lambda p: False
        py_bin = self.executor.setup_venv()
        expected_py = os.path.join(self.executor.venv_dir, "bin", "python")
        self.assertEqual(py_bin, expected_py)

        # Check pip install call
        mock_run.assert_any_call(
            [
                os.path.join(self.executor.venv_dir, "bin", "pip"),
                "install",
                "--upgrade",
                "pip",
                *E2E_VENV_DEPENDENCIES,
            ]
        )
        # Check playwright install chromium call
        mock_run.assert_any_call(
            [
                os.path.join(self.executor.venv_dir, "bin", "playwright"),
                "install",
                "chromium",
            ]
        )

    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_setup_venv_discovers_browser_path_during_fallback(
        self, mock_run, mock_exists, mock_listdir, mock_isdir
    ):
        mock_exists.return_value = False
        mock_isdir.return_value = True
        mock_listdir.return_value = ["chromium-1234"]

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            self.executor.setup_venv()
            self.assertIn("PLAYWRIGHT_BROWSERS_PATH", os.environ)

    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.sys")
    def test_setup_venv_uses_prebaked_environment(
        self, mock_sys, mock_exists, mock_listdir, mock_isdir
    ):
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ["chromium-1234"]
        mock_sys.executable = "/usr/bin/python3"

        with (
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False),
            patch.dict("sys.modules", {"playwright": MagicMock(), "requests": MagicMock()}),
        ):
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            py_bin = self.executor.setup_venv()
            self.assertEqual(py_bin, "/usr/bin/python3")
            self.assertIn("PLAYWRIGHT_BROWSERS_PATH", os.environ)

    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.sys")
    def test_setup_venv_continues_when_first_browser_path_raises_oserror(
        self, mock_sys, mock_exists, mock_listdir, mock_isdir
    ):
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.side_effect = [PermissionError("access denied"), ["chromium-1234"]]
        mock_sys.executable = "/usr/bin/python3"

        with (
            patch.dict(os.environ, {"GITHUB_ACTIONS": "true"}, clear=False),
            patch.dict("sys.modules", {"playwright": MagicMock(), "requests": MagicMock()}),
        ):
            os.environ.pop("PLAYWRIGHT_BROWSERS_PATH", None)
            py_bin = self.executor.setup_venv()
            self.assertEqual(py_bin, "/usr/bin/python3")
            self.assertIn("PLAYWRIGHT_BROWSERS_PATH", os.environ)

    @patch("os.path.isdir")
    @patch("os.listdir")
    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.sys")
    def test_setup_venv_uses_browsers_path_env_override(
        self, mock_sys, mock_exists, mock_listdir, mock_isdir
    ):
        mock_exists.return_value = True
        mock_isdir.return_value = True
        mock_listdir.return_value = ["chromium-1234"]
        mock_sys.executable = "/usr/bin/python3"

        from unittest.mock import MagicMock

        with (
            patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "/custom/browsers"}),
            patch.dict("sys.modules", {"playwright": MagicMock(), "requests": MagicMock()}),
        ):
            py_bin = self.executor.setup_venv()
            self.assertEqual(py_bin, "/usr/bin/python3")

    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_setup_venv_skips_pip_install_when_venv_already_exists(self, mock_run, mock_exists):
        # Browser path missing (forces venv path), but venv binary already exists
        def mock_exists_fn(path):
            return path.endswith("python")

        mock_exists.side_effect = mock_exists_fn

        py_bin = self.executor.setup_venv()
        expected_py = os.path.join(self.executor.venv_dir, "bin", "python")
        self.assertEqual(py_bin, expected_py)
        mock_run.assert_not_called()

    @patch("os.listdir", side_effect=PermissionError("Permission denied"))
    @patch("os.path.exists", return_value=True)
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_setup_venv_handles_permission_error_gracefully(
        self, mock_run, mock_exists, mock_listdir
    ):
        from unittest.mock import MagicMock

        with (
            patch.dict("sys.modules", {"playwright": MagicMock(), "requests": MagicMock()}),
        ):
            py_bin = self.executor.setup_venv()
            expected_py = os.path.join(self.executor.venv_dir, "bin", "python")
            self.assertEqual(py_bin, expected_py)

    @patch("test.e2e.lib.test_executor.fetch_dex_oidc_token", return_value="mock.token")
    @patch.object(PlaywrightTestExecutor, "setup_venv", return_value="/mock/venv/bin/python")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_execute_runs_test_script(self, mock_run, mock_venv, mock_token):
        self.executor.execute()

        test_script = os.path.join("/workspace", "test", "e2e", "test_e2e_flow.py")
        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0], ["/mock/venv/bin/python", test_script])
        self.assertEqual(kwargs["env"]["XMC_SCREENSHOTS_DIR"], "/screenshots")
        self.assertEqual(kwargs["env"]["XMC_AUTH_TOKEN"], "mock.token")

    @patch("test.e2e.lib.test_executor.fetch_dex_oidc_token", return_value="mock.token")
    @patch.object(PlaywrightTestExecutor, "setup_venv", return_value="/mock/venv/bin/python")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_execute_with_custom_test_script(self, mock_run, mock_venv, mock_token):
        custom_script = "/custom/path/to/test.py"
        self.executor.execute(test_script=custom_script)

        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        self.assertEqual(args[0], ["/mock/venv/bin/python", custom_script])
        self.assertEqual(kwargs["cwd"], "/workspace")
        self.assertEqual(kwargs["env"]["XMC_AUTH_TOKEN"], "mock.token")

    @patch("test.e2e.lib.test_executor.fetch_dex_oidc_token", return_value="mock.token")
    @patch.object(PlaywrightTestExecutor, "setup_venv", return_value="/mock/venv/bin/python")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_execute_sets_bayesian_scenario_env_and_preserves_override(
        self, mock_run, _mock_venv, _mock_token
    ):
        self.cfg.hpo_bayesian = True
        with patch.dict(os.environ, {}, clear=True):
            self.executor.execute()
            self.assertEqual(mock_run.call_args.kwargs["env"]["XMC_HPO_E2E_SCENARIO"], "bayesian")
        with patch.dict(os.environ, {"XMC_HPO_E2E_SCENARIO": "all"}, clear=True):
            self.executor.execute()
            self.assertEqual(mock_run.call_args.kwargs["env"]["XMC_HPO_E2E_SCENARIO"], "all")

    @patch("os.path.exists", return_value=True)
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_ensure_xmanager_installed_runs_for_workload_tier_only(self, mock_run, mock_exists):
        # UI tier should not invoke install_xmanager.py
        self.executor._ensure_xmanager_installed("/mock/python")
        mock_run.assert_not_called()

        # WORKLOAD tier should probe local SDK and invoke install_xmanager.py on failure
        self.cfg.tier = E2ETier.WORKLOAD
        mock_run.side_effect = [
            subprocess.CalledProcessError(returncode=1, cmd=["python", "-I", "-c"]),
            None,
        ]
        self.executor._ensure_xmanager_installed("/mock/python")
        self.assertEqual(mock_run.call_count, 2)
        probe_cmd = mock_run.call_args_list[0].args[0]
        self.assertEqual(probe_cmd[:3], ["/mock/python", "-I", "-c"])
        self.assertEqual(
            probe_cmd[4],
            os.path.join("/workspace", "sdks", "python", "xmanager-cloud"),
        )
        self.assertEqual(mock_run.call_args_list[0].kwargs, {"capture_output": True})
        install_cmd = mock_run.call_args_list[1].args[0]
        self.assertEqual(
            install_cmd,
            [
                sys.executable,
                os.path.join("/workspace", "deploy", "cli", "install_xmanager.py"),
                "--venv",
                self.executor.venv_dir,
            ],
        )

    @patch("os.path.exists", return_value=False)
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_ensure_xmanager_installed_skips_when_install_script_missing(
        self, mock_run, mock_exists
    ):
        self.cfg.tier = E2ETier.WORKLOAD
        self.executor._ensure_xmanager_installed("/mock/python")
        mock_run.assert_not_called()

    @patch("os.path.exists", return_value=True)
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_ensure_xmanager_installed_skips_when_local_sdk_probe_succeeds(
        self, mock_run, mock_exists
    ):
        self.cfg.tier = E2ETier.WORKLOAD
        self.executor._ensure_xmanager_installed("/mock/python")
        mock_run.assert_called_once()

    @patch("os.path.exists", return_value=False)
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_setup_venv_falls_back_to_venv_for_workload_tier_when_deps_missing(
        self, mock_run, mock_exists
    ):
        self.cfg.tier = E2ETier.WORKLOAD
        with (
            patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "/custom/browsers"}),
            patch.dict(
                "sys.modules",
                {"playwright": MagicMock(), "requests": MagicMock(), "xmanager": None},
            ),
        ):
            py_bin = self.executor.setup_venv()
            expected_py = os.path.join(self.executor.venv_dir, "bin", "python")
            self.assertEqual(py_bin, expected_py)

    @patch("os.path.exists")
    @patch("test.e2e.lib.test_executor.run_cmd")
    def test_setup_venv_falls_back_when_prebaked_xmanager_lacks_study_or_local_sdk(
        self, mock_run, mock_exists
    ):
        self.cfg.tier = E2ETier.WORKLOAD
        install_script = os.path.join("/workspace", "deploy", "cli", "install_xmanager.py")
        mock_exists.side_effect = lambda p: p == install_script
        mock_run.side_effect = [
            None,  # python -m venv
            None,  # pip install
            None,  # playwright install chromium
            subprocess.CalledProcessError(returncode=1, cmd=["python", "-I", "-c"]),
            None,  # install_xmanager.py
        ]

        stale_xm_cloud_shim = types.SimpleNamespace()
        stale_xmanager = types.SimpleNamespace(xm_cloud=stale_xm_cloud_shim)

        with (
            patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "/custom/browsers"}),
            patch.dict(
                "sys.modules",
                {
                    "playwright": MagicMock(),
                    "requests": MagicMock(),
                    "absl": MagicMock(),
                    "dotenv": MagicMock(),
                    "google": MagicMock(),
                    "google.auth": MagicMock(),
                    "grpc": MagicMock(),
                    "xmanager": stale_xmanager,
                    "xmanager.xm_cloud": stale_xm_cloud_shim,
                    "xm_cloud": None,
                },
            ),
        ):
            py_bin = self.executor.setup_venv()

        expected_py = os.path.join(self.executor.venv_dir, "bin", "python")
        self.assertEqual(py_bin, expected_py)
        self.assertEqual(
            mock_run.call_args_list[-1].args[0],
            [sys.executable, install_script, "--venv", self.executor.venv_dir],
        )

    @patch("test.e2e.lib.test_executor.sys")
    @patch("test.e2e.lib.test_executor.importlib_metadata.distribution")
    def test_setup_venv_uses_prebaked_workload_env_when_local_sdk_verified(
        self, mock_dist, mock_sys
    ):
        self.cfg.tier = E2ETier.WORKLOAD
        workspace_root = Path(self.tmp_dir.name) / "ws"
        sdk_dir = workspace_root / "sdks" / "python" / "xmanager-cloud"
        sdk_dir.mkdir(parents=True)
        self.cfg.workspace_root = str(workspace_root)
        mock_sys.executable = "/usr/bin/python3"

        mock_dist.return_value.read_text.return_value = json.dumps(
            {"url": sdk_dir.resolve().as_uri(), "dir_info": {}}
        )
        fake_xm_cloud = _fake_xm_cloud_module(with_study_and_param=True)

        with (
            patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": "/custom/browsers"}),
            patch.dict(
                "sys.modules",
                _fake_workload_sys_modules(fake_xm_cloud),
            ),
        ):
            py_bin = self.executor.setup_venv()

        self.assertEqual(py_bin, "/usr/bin/python3")


def _fake_xm_cloud_module(*, with_study_and_param: bool) -> types.SimpleNamespace:
    """Builds a synthetic xm_cloud namespace without dynamic-attribute type ignores."""
    if with_study_and_param:
        return types.SimpleNamespace(
            study=lambda *a, **k: None,
            param=lambda *a, **k: None,
        )
    return types.SimpleNamespace()


def _fake_workload_sys_modules(
    xm_cloud_mod: types.SimpleNamespace,
) -> dict[str, MagicMock | types.SimpleNamespace]:
    """Builds sys.modules entries for in-process workload SDK verification tests."""
    return {
        "playwright": MagicMock(),
        "requests": MagicMock(),
        "absl": MagicMock(),
        "dotenv": MagicMock(),
        "google": MagicMock(),
        "google.auth": MagicMock(),
        "grpc": MagicMock(),
        "xm_cloud": xm_cloud_mod,
        "xmanager": MagicMock(),
        "xmanager.xm_cloud": MagicMock(),
        "xmanager_cloud": MagicMock(),
        "xmanager_cloud.experiment_state_server": MagicMock(),
        "xmanager_cloud.experiment_state_server.proto": MagicMock(),
        "xmanager_cloud.experiment_state_server.proto.api_pb2": MagicMock(),
        "xmanager_cloud.experiment_state_server.proto.study_pb2": MagicMock(),
    }


def _populate_synthetic_sdk_site_packages(
    site_packages: Path,
    *,
    include_top_level_xm_cloud: bool = True,
    include_study_and_param: bool = True,
    direct_url_payload: Mapping[str, object] | None = None,
) -> None:
    """Writes synthetic xmanager / xmanager-cloud modules and .dist-info into site-packages."""
    xmanager_dir = site_packages / "xmanager"
    xmanager_dir.mkdir(parents=True, exist_ok=True)
    (xmanager_dir / "__init__.py").write_text("", encoding="utf-8")
    (xmanager_dir / "xm_cloud.py").write_text("LEGACY = True\n", encoding="utf-8")

    if include_top_level_xm_cloud:
        xm_cloud_dir = site_packages / "xm_cloud"
        xm_cloud_dir.mkdir(parents=True, exist_ok=True)
        body = (
            "def study(*args, **kwargs):\n    return None\n"
            "def param(*args, **kwargs):\n    return None\n"
            if include_study_and_param
            else "LEGACY_ONLY = True\n"
        )
        (xm_cloud_dir / "__init__.py").write_text(body, encoding="utf-8")

    proto_dir = site_packages / "xmanager_cloud" / "experiment_state_server" / "proto"
    proto_dir.mkdir(parents=True, exist_ok=True)
    (site_packages / "xmanager_cloud" / "__init__.py").write_text("", encoding="utf-8")
    (site_packages / "xmanager_cloud" / "experiment_state_server" / "__init__.py").write_text(
        "", encoding="utf-8"
    )
    (proto_dir / "__init__.py").write_text("", encoding="utf-8")
    (proto_dir / "api_pb2.py").write_text("", encoding="utf-8")
    (proto_dir / "study_pb2.py").write_text("", encoding="utf-8")

    dist_info = site_packages / "xmanager_cloud-0.1.0.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: xmanager-cloud\nVersion: 0.1.0\n",
        encoding="utf-8",
    )
    if direct_url_payload is not None:
        (dist_info / "direct_url.json").write_text(
            json.dumps(direct_url_payload),
            encoding="utf-8",
        )


class TestLocalXmanagerSdkVerification(unittest.TestCase):
    """Tests for verify_local_xmanager_sdk and real isolated venv probing."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.workspace_root = Path(self.tmp_dir.name) / "workspace"
        self.sdk_dir = self.workspace_root / "sdks" / "python" / "xmanager-cloud"
        self.sdk_dir.mkdir(parents=True)
        install_script = self.workspace_root / "deploy" / "cli" / "install_xmanager.py"
        install_script.parent.mkdir(parents=True)
        install_script.write_text("# stub\n", encoding="utf-8")

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _create_isolated_venv(self) -> tuple[Path, Path]:
        venv_dir = Path(self.tmp_dir.name) / "probe_venv"
        venv.create(venv_dir, with_pip=False)
        venv_python = venv_dir / "bin" / "python"
        out = subprocess.check_output(
            [
                str(venv_python),
                "-I",
                "-c",
                "import sysconfig; print(sysconfig.get_paths()['purelib'])",
            ],
            text=True,
        ).strip()
        return venv_python, Path(out)

    def test_verify_local_xmanager_sdk_rejection_cases(self):
        valid_xm_cloud = _fake_xm_cloud_module(with_study_and_param=True)
        missing_study_xm_cloud = _fake_xm_cloud_module(with_study_and_param=False)

        with patch.dict("sys.modules", _fake_workload_sys_modules(missing_study_xm_cloud)):
            with self.assertRaisesRegex(ImportError, "missing callable study or param"):
                verify_local_xmanager_sdk(self.sdk_dir)

        with (
            patch.dict("sys.modules", _fake_workload_sys_modules(valid_xm_cloud)),
            patch(
                "test.e2e.lib.test_executor.importlib_metadata.distribution",
                side_effect=importlib_metadata.PackageNotFoundError("xmanager-cloud"),
            ),
        ):
            with self.assertRaisesRegex(ImportError, "not installed"):
                verify_local_xmanager_sdk(self.sdk_dir)

        for label, direct_url_raw, pattern in (
            ("pypi_no_direct_url", None, "lacks PEP 610 direct_url.json"),
            ("invalid_json", "{not-valid-json", "direct_url.json is not valid JSON"),
            ("non_object_json", "[]", "payload is not a JSON object"),
            (
                "wheel_archive_not_dir",
                json.dumps({"url": self.sdk_dir.resolve().as_uri(), "archive_info": {}}),
                "not installed from a local directory",
            ),
            (
                "other_workspace_dir",
                json.dumps(
                    {
                        "url": (Path(self.tmp_dir.name) / "other").resolve().as_uri(),
                        "dir_info": {},
                    }
                ),
                "source .* !=",
            ),
        ):
            with self.subTest(case=label):
                mock_dist = MagicMock()
                mock_dist.read_text.return_value = direct_url_raw
                with (
                    patch.dict("sys.modules", _fake_workload_sys_modules(valid_xm_cloud)),
                    patch(
                        "test.e2e.lib.test_executor.importlib_metadata.distribution",
                        return_value=mock_dist,
                    ),
                ):
                    with self.assertRaisesRegex(ImportError, pattern):
                        verify_local_xmanager_sdk(self.sdk_dir)

    def _run_ensure_with_real_probe(
        self,
        executor: PlaywrightTestExecutor,
        venv_python: Path,
        install_script: str,
    ) -> list[list[str]]:
        install_calls: list[list[str]] = []

        def run_probe_or_record_install(cmd: list[str], **kwargs):
            if install_script in cmd:
                install_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run_cmd(cmd, **kwargs)

        with patch(
            "test.e2e.lib.test_executor.run_cmd",
            side_effect=run_probe_or_record_install,
        ):
            executor._ensure_xmanager_installed(str(venv_python))
        return install_calls

    def test_ensure_xmanager_installed_real_venv_probe_matrix(self):
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root=str(self.workspace_root),
            screenshots_dir="/screenshots",
            temp_dir=self.tmp_dir.name,
            tier=E2ETier.WORKLOAD,
        )
        executor = PlaywrightTestExecutor(cfg)
        install_script = str(self.workspace_root / "deploy" / "cli" / "install_xmanager.py")

        cases = (
            ("stale_xmanager_only", False, False, None, True),
            (
                "xm_cloud_without_study",
                True,
                False,
                {"url": self.sdk_dir.resolve().as_uri(), "dir_info": {}},
                True,
            ),
            ("pypi_xmanager_cloud_no_direct_url", True, True, None, True),
            (
                "other_checkout_xmanager_cloud",
                True,
                True,
                {"url": (Path(self.tmp_dir.name) / "other").resolve().as_uri(), "dir_info": {}},
                True,
            ),
            (
                "valid_local_xmanager_cloud",
                True,
                True,
                {"url": self.sdk_dir.resolve().as_uri(), "dir_info": {}},
                False,
            ),
        )

        for (
            name,
            include_xm_cloud,
            include_study,
            direct_url,
            expect_install,
        ) in cases:
            with self.subTest(case=name):
                venv_python, site_packages = self._create_isolated_venv()
                self.addCleanup(shutil.rmtree, venv_python.parent.parent, ignore_errors=True)
                _populate_synthetic_sdk_site_packages(
                    site_packages,
                    include_top_level_xm_cloud=include_xm_cloud,
                    include_study_and_param=include_study,
                    direct_url_payload=direct_url,
                )
                install_calls = self._run_ensure_with_real_probe(
                    executor, venv_python, install_script
                )

                if expect_install:
                    self.assertEqual(
                        install_calls,
                        [[sys.executable, install_script, "--venv", executor.venv_dir]],
                    )
                else:
                    self.assertEqual(install_calls, [])
                shutil.rmtree(venv_python.parent.parent)


if __name__ == "__main__":
    unittest.main()
