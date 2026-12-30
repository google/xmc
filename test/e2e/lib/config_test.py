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

"""Unit tests for E2EConfig data models and CLI argument parsing."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from typing import Any
from unittest.mock import patch

from test.e2e.lib.config import (
    E2E_UI_VENV_DEPENDENCIES,
    E2E_WORKLOAD_VENV_DEPENDENCIES,
    DatabaseBackend,
    E2EConfig,
    E2ETier,
    PostgresE2EConfig,
    parse_args,
    profile_release_status,
    resolve_kind_binary,
    validate_preview_profile_access,
)


class TestE2EConfig(unittest.TestCase):
    """Tests for E2EConfig initialization."""

    def test_tier_venv_dependencies(self):
        ui_cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
        )
        self.assertEqual(ui_cfg.tier, E2ETier.UI)
        self.assertEqual(ui_cfg.venv_dependencies, E2E_UI_VENV_DEPENDENCIES)
        self.assertFalse(any(dep.startswith("xmanager") for dep in ui_cfg.venv_dependencies))

        workload_cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            tier=E2ETier.WORKLOAD,
        )
        self.assertEqual(workload_cfg.tier, E2ETier.WORKLOAD)
        self.assertEqual(workload_cfg.venv_dependencies, E2E_WORKLOAD_VENV_DEPENDENCIES)
        self.assertFalse(any(dep.startswith("xmanager") for dep in workload_cfg.venv_dependencies))
        for expected_dep in (
            "playwright",
            "requests",
            "grpcio",
            "protobuf",
            "absl-py",
            "python-dotenv",
            "google-auth",
        ):
            self.assertIn(expected_dep, workload_cfg.venv_dependencies)

    def test_post_init_coerces_string_tier_to_enum(self) -> None:
        kwargs: dict[str, Any] = {
            "project_id": "test-proj",
            "spanner_instance": "test-inst",
            "cluster_name": "test-cluster",
            "kind_bin": "kind",
            "workspace_root": "/workspace",
            "screenshots_dir": "/screenshots",
            "tier": "workload",
        }

        cfg = E2EConfig(**kwargs)

        self.assertIs(cfg.tier, E2ETier.WORKLOAD)

    def test_post_init_generates_unique_db_names_and_temp_dir(self):
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
        )

        self.assertTrue(cfg.ess_db.startswith("e2e-ess-"))
        self.assertTrue(cfg.xid_db.startswith("e2e-xid-"))
        # Verify 6-character suffix format (e.g. e2e-ess-<ts>-<suffix>)
        ess_parts = cfg.ess_db.split("-")
        self.assertEqual(len(ess_parts), 4)
        self.assertEqual(len(ess_parts[3]), 6)

        xid_parts = cfg.xid_db.split("-")
        self.assertEqual(len(xid_parts), 4)
        self.assertEqual(len(xid_parts[3]), 6)

        self.assertTrue(cfg.temp_dir.startswith(os.path.join(tempfile.gettempdir(), "xmc_e2e_")))

    def test_post_init_preserves_explicit_db_names(self):
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            ess_db="custom-ess",
            xid_db="custom-xid",
            temp_dir="/tmp/custom",
        )
        self.assertEqual(cfg.ess_db, "custom-ess")
        self.assertEqual(cfg.xid_db, "custom-xid")
        self.assertEqual(cfg.temp_dir, "/tmp/custom")

    @patch.dict(os.environ, {}, clear=True)
    def test_post_init_postgres_defaults_and_string_coercion(self) -> None:
        kwargs: dict[str, Any] = {
            "project_id": "test-proj",
            "spanner_instance": "test-inst",
            "cluster_name": "test-cluster",
            "kind_bin": "kind",
            "workspace_root": "/workspace",
            "screenshots_dir": "/screenshots",
            "db_backend": "postgres",
        }

        cfg = E2EConfig(**kwargs)
        defaults = PostgresE2EConfig()

        self.assertIs(cfg.db_backend, DatabaseBackend.POSTGRES)
        self.assertEqual(cfg.postgres, defaults)
        self.assertEqual(cfg.ess_db, defaults.ess_database)
        self.assertEqual(cfg.xid_db, defaults.xid_database)

    @patch.dict(
        os.environ,
        {
            "XMC_E2E_POSTGRES_HOST": "pg.custom.svc",
            "XMC_E2E_POSTGRES_PORT": "5433",
            "XMC_E2E_POSTGRES_USER": "custom_user",
            "XMC_E2E_POSTGRES_PASSWORD": "custom_password",
            "XMC_E2E_POSTGRES_ESS_DATABASE": "custom_ess",
            "XMC_E2E_POSTGRES_XID_DATABASE": "custom_xid",
            "XMC_E2E_POSTGRES_SSL_MODE": "require",
        },
        clear=True,
    )
    def test_postgres_config_from_env_overrides_defaults(self) -> None:
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            db_backend=DatabaseBackend.POSTGRES,
        )

        self.assertEqual(cfg.postgres.host, "pg.custom.svc")
        self.assertEqual(cfg.postgres.port, 5433)
        self.assertEqual(cfg.postgres.user, "custom_user")
        self.assertEqual(cfg.postgres.password, "custom_password")
        self.assertEqual(cfg.postgres.ssl_mode, "require")
        self.assertEqual(cfg.ess_db, "custom_ess")
        self.assertEqual(cfg.xid_db, "custom_xid")


class TestResolveKindBinary(unittest.TestCase):
    """Tests for resolve_kind_binary resolution hierarchy."""

    def test_explicit_bin_provided(self):
        result = resolve_kind_binary("/explicit/path/to/kind")
        self.assertEqual(result, "/explicit/path/to/kind")

    def test_explicit_bin_expands_user(self):
        result = resolve_kind_binary("~/bin/kind")
        self.assertEqual(result, os.path.expanduser("~/bin/kind"))

    @patch.dict(os.environ, {"KIND_BIN": "/env/kind"}, clear=True)
    @patch("os.path.isfile")
    def test_env_var_kind_bin_used_when_file_exists(self, mock_isfile):
        mock_isfile.side_effect = lambda p: p == "/env/kind"
        result = resolve_kind_binary()
        self.assertEqual(result, "/env/kind")

    @patch.dict(os.environ, {"KIND_BIN": "/nonexistent/kind"}, clear=True)
    @patch("os.path.isfile")
    @patch("shutil.which")
    def test_env_var_kind_bin_skipped_when_nonexistent(self, mock_which, mock_isfile):
        mock_isfile.side_effect = lambda p: p == "/path/bin/kind"
        mock_which.return_value = "/path/bin/kind"
        result = resolve_kind_binary()
        self.assertEqual(result, "/path/bin/kind")

    @patch.dict(os.environ, {}, clear=True)
    @patch("os.path.isfile")
    @patch("shutil.which")
    def test_path_which_kind_used(self, mock_which, mock_isfile):
        mock_isfile.side_effect = lambda p: p == "/usr/bin/kind"
        mock_which.return_value = "/usr/bin/kind"
        result = resolve_kind_binary()
        self.assertEqual(result, "/usr/bin/kind")

    @patch.dict(os.environ, {}, clear=True)
    @patch("shutil.which", return_value=None)
    @patch("os.path.isfile", return_value=False)
    def test_not_found_raises_file_not_found_error(self, _mock_isfile, _mock_which):
        with self.assertRaises(FileNotFoundError) as ctx:
            resolve_kind_binary()
        self.assertIn("Failed to locate 'kind' executable", str(ctx.exception))


class TestParseArgs(unittest.TestCase):
    """Tests for parse_args CLI helper."""

    def test_parse_args_with_explicit_flags(self):
        args = [
            "--project-id=my-proj",
            "--spanner-instance=my-inst",
            "--cluster-name=my-kind",
            "--kind-bin=/bin/kind",
            "--workspace-root=/my/workspace",
            "--screenshots-dir=/my/screenshots",
            "--kind-node-image=us-docker.pkg.dev/proj/xmc/kindest-node:v1.33.1",
            "--keep-cluster",
            "--skip-build",
            "--test-script=/path/to/custom_test.py",
            "--db-backend=postgres",
        ]
        cfg = parse_args(args)
        self.assertEqual(cfg.project_id, "my-proj")
        self.assertEqual(cfg.spanner_instance, "my-inst")
        self.assertEqual(cfg.cluster_name, "my-kind")
        self.assertEqual(cfg.kind_bin, "/bin/kind")
        self.assertEqual(cfg.workspace_root, "/my/workspace")
        self.assertEqual(cfg.screenshots_dir, "/my/screenshots")
        self.assertEqual(cfg.kind_node_image, "us-docker.pkg.dev/proj/xmc/kindest-node:v1.33.1")
        self.assertTrue(cfg.keep_cluster)
        self.assertTrue(cfg.skip_build)
        self.assertEqual(cfg.test_script, "/path/to/custom_test.py")
        self.assertIs(cfg.db_backend, DatabaseBackend.POSTGRES)

    @patch.dict(
        os.environ,
        {
            "GCP_PROJECT_ID": "env-proj",
            "SPANNER_INSTANCE": "env-inst",
            "KIND_CLUSTER_NAME": "env-kind",
            "KIND_BIN": "/env/kind",
            "WORKSPACE_ROOT": "/env/root",
            "XMC_SCREENSHOTS_DIR": "/env/screenshots",
            "XMC_KIND_NODE_IMAGE": "us-docker.pkg.dev/env/xmc/node:v1.33.1",
            "XMC_E2E_TEST_SCRIPT": "/env/custom_test.py",
            "XMC_E2E_DB_BACKEND": "postgres",
        },
        clear=True,
    )
    @patch("os.path.isfile")
    def test_parse_args_defaults_from_env(self, mock_isfile):
        mock_isfile.side_effect = lambda p: p == "/env/kind"
        cfg = parse_args([])
        self.assertEqual(cfg.project_id, "env-proj")
        self.assertEqual(cfg.spanner_instance, "env-inst")
        self.assertEqual(cfg.cluster_name, "env-kind")
        self.assertEqual(cfg.kind_bin, "/env/kind")
        self.assertEqual(cfg.workspace_root, "/env/root")
        self.assertEqual(cfg.screenshots_dir, "/env/screenshots")
        self.assertEqual(cfg.kind_node_image, "us-docker.pkg.dev/env/xmc/node:v1.33.1")
        self.assertFalse(cfg.keep_cluster)
        self.assertFalse(cfg.skip_build)
        self.assertEqual(cfg.test_script, "/env/custom_test.py")
        self.assertIs(cfg.db_backend, DatabaseBackend.POSTGRES)

    def test_parse_args_hpo_flags_and_preview_guard(self) -> None:
        with self.assertRaises(SystemExit) as ctx:
            parse_args(["--hpo", "--kind-bin=/bin/kind"])
        self.assertEqual(ctx.exception.code, 2)

        base = ["--hpo", "--allow-preview-profile", "--kind-bin=/bin/kind"]
        with self.assertLogs("xmc_e2e_runner", level="WARNING"):
            cfg = parse_args([*base, "--workspace-root=/my/ws"])
            custom = parse_args([*base, "--test-script=/custom/hpo.py"])
        self.assertTrue(cfg.hpo and cfg.allow_preview_profile)
        self.assertFalse(cfg.hpo_chart)
        self.assertTrue(cfg.hpo_enabled)
        self.assertIs(cfg.tier, E2ETier.WORKLOAD)
        self.assertEqual(cfg.test_script, os.path.join("/my/ws", "test", "e2e", "test_hpo_e2e.py"))
        self.assertEqual(custom.test_script, "/custom/hpo.py")

    def test_parse_args_hpo_chart_flags_and_preview_guard(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            parse_args(["--hpo-chart", "--kind-bin=/bin/kind"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("--allow-preview-profile", stderr.getvalue())
        self.assertIn("--hpo-chart", stderr.getvalue())

        base = ["--hpo-chart", "--allow-preview-profile", "--kind-bin=/bin/kind"]
        with self.assertLogs("xmc_e2e_runner", level="WARNING"):
            cfg = parse_args([*base, "--workspace-root=/my/ws"])
            custom = parse_args([*base, "--test-script=custom_ui.py"])
        self.assertTrue(cfg.hpo_chart and cfg.allow_preview_profile)
        self.assertFalse(cfg.hpo)
        self.assertTrue(cfg.hpo_enabled)
        self.assertIs(cfg.tier, E2ETier.WORKLOAD)
        self.assertEqual(
            cfg.test_script,
            os.path.join("/my/ws", "test", "e2e", "test_hpo_chart_e2e.py"),
        )
        self.assertEqual(custom.test_script, "custom_ui.py")
        self.assertTrue(custom.hpo_chart)
        self.assertIs(custom.tier, E2ETier.WORKLOAD)

    @patch.dict(os.environ, {}, clear=True)
    def test_parse_args_default_keeps_hpo_chart_disabled(self) -> None:
        cfg = parse_args(["--kind-bin=/bin/kind"])
        self.assertFalse(cfg.hpo)
        self.assertFalse(cfg.hpo_chart)
        self.assertFalse(cfg.hpo_enabled)
        self.assertIs(cfg.tier, E2ETier.UI)
        self.assertIsNone(cfg.test_script)

    def test_hpo_and_hpo_chart_are_mutually_exclusive(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
            parse_args(["--hpo", "--hpo-chart", "--allow-preview-profile", "--kind-bin=/bin/kind"])
        self.assertEqual(ctx.exception.code, 2)

        with self.assertRaisesRegex(ValueError, "--hpo and --hpo-chart"):
            E2EConfig("p", "i", "c", "kind", "/ws", "/s", hpo=True, hpo_chart=True)

    def test_parse_args_hpo_bayesian_flag_preview_guard_and_exclusivity(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            parse_args(["--hpo-bayesian", "--kind-bin=/bin/kind"])
        self.assertEqual(ctx.exception.code, 2)
        base = ["--hpo-bayesian", "--allow-preview-profile", "--kind-bin=/bin/kind"]
        with self.assertLogs("xmc_e2e_runner", level="WARNING"):
            cfg = parse_args([*base, "--workspace-root=/my/ws", "--db-backend=spanner"])
        self.assertTrue(cfg.hpo_bayesian and cfg.hpo_enabled and cfg.allow_preview_profile)
        self.assertEqual((cfg.db_backend, cfg.tier), (DatabaseBackend.SPANNER, E2ETier.WORKLOAD))
        self.assertEqual(cfg.test_script, os.path.join("/my/ws", "test", "e2e", "test_hpo_e2e.py"))
        from dataclasses import replace

        self.assertRaises(ValueError, replace, cfg, hpo=True)

    def test_validate_preview_profile_access_and_profile_release_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pdir = os.path.join(tmp, "deploy", "profiles", "stable-2026b")
            os.makedirs(pdir)
            pyaml = os.path.join(pdir, "profile.yaml")
            with open(pyaml, "w", encoding="utf-8") as f:
                f.write("name: stable-2026b\nmeta:\n  status: stable\nstatus: preview\n")
            self.assertEqual(profile_release_status(tmp, "stable-2026b"), "preview")
            blocked_hpo = E2EConfig("p", "i", "c", "kind", tmp, "/s", hpo=True)
            blocked_chart = E2EConfig("p", "i", "c", "kind", tmp, "/s", hpo_chart=True)
            with self.assertRaisesRegex(ValueError, "--allow-preview-profile.*--hpo"):
                validate_preview_profile_access(blocked_hpo)
            with self.assertRaisesRegex(ValueError, "--allow-preview-profile.*--hpo-chart"):
                validate_preview_profile_access(blocked_chart)
            allowed_chart = E2EConfig(
                "p", "i", "c", "kind", tmp, "/s", hpo_chart=True, allow_preview_profile=True
            )
            with self.assertLogs("xmc_e2e_runner", level="WARNING"):
                validate_preview_profile_access(allowed_chart)
            with open(pyaml, "w", encoding="utf-8") as f:
                f.write("name: stable-2026b\nstatus: stable\n")
            self.assertEqual(profile_release_status(tmp, "stable-2026b"), "stable")
            validate_preview_profile_access(blocked_hpo)
            validate_preview_profile_access(blocked_chart)


if __name__ == "__main__":
    unittest.main()
