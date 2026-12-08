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

"""Unit tests for setup_nightly_postgres."""

from __future__ import annotations

import io
import json
import pathlib
import subprocess
import unittest
from unittest import mock

from tools.nightly_tests.postgres import setup_nightly_postgres as mod


class NightlyPostgresConfigTest(unittest.TestCase):
    """Tests for NightlyPostgresConfig validation and env loading."""

    def test_from_env_uses_defaults(self) -> None:
        cfg = mod.NightlyPostgresConfig.from_env({"POSTGRES_PASSWORD": "secret"})

        self.assertEqual(cfg.user, mod.DEFAULT_USER)
        self.assertEqual(cfg.password, "secret")
        self.assertEqual(cfg.ess_database, mod.DEFAULT_ESS_DATABASE)
        self.assertEqual(cfg.xid_database, mod.DEFAULT_XID_DATABASE)
        self.assertEqual(cfg.namespace, mod.DEFAULT_NAMESPACE)

    def test_from_env_rejects_empty_password(self) -> None:
        with self.assertRaises(ValueError):
            mod.NightlyPostgresConfig.from_env({})

    def test_rejects_invalid_identifier(self) -> None:
        with self.assertRaises(ValueError):
            mod.NightlyPostgresConfig.from_env(
                {
                    "POSTGRES_PASSWORD": "secret",
                    "POSTGRES_XID_DATABASE": "bad; DROP DATABASE xmc_ess;",
                }
            )


class SetupNightlyPostgresTest(unittest.TestCase):
    """Tests for setup_nightly_postgres kubectl orchestration."""

    @mock.patch.object(mod, "_run_kubectl")
    def test_setup_syncs_password_and_creates_missing_databases(
        self, mock_kubectl: mock.MagicMock
    ) -> None:
        mock_kubectl.side_effect = [
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # namespace
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # secret
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # statefulset
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # rollout
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # sync password
            subprocess.CompletedProcess(["kubectl"], 0, "1\n", ""),  # ess exists
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # xid missing
            subprocess.CompletedProcess(["kubectl"], 0, "", ""),  # create xid
        ]
        cfg = mod.NightlyPostgresConfig(
            user="xmc",
            password="test'password",
            ess_database="xmc_ess",
            xid_database="xmc_xid",
        )
        manifest = pathlib.Path("/tmp/postgres.yaml")

        mod.setup_nightly_postgres(cfg, manifest_path=manifest)

        self.assertEqual(mock_kubectl.call_count, 8)

        secret_call = mock_kubectl.call_args_list[1]
        self.assertEqual(secret_call.args[0], ["apply", "-f", "-"])
        secret_doc = json.loads(secret_call.kwargs["input_text"])
        self.assertEqual(secret_doc["kind"], "Secret")
        self.assertEqual(secret_doc["metadata"]["namespace"], "xmc-postgres")
        self.assertEqual(secret_doc["stringData"]["POSTGRES_PASSWORD"], "test'password")
        self.assertEqual(secret_doc["stringData"]["POSTGRES_DB"], "xmc_ess")

        apply_manifest_call = mock_kubectl.call_args_list[2]
        self.assertEqual(
            apply_manifest_call.args[0],
            ["apply", "-n", "xmc-postgres", "-f", "/tmp/postgres.yaml"],
        )

        sync_password_call = mock_kubectl.call_args_list[4]
        self.assertEqual(
            sync_password_call.args[0],
            [
                "exec",
                "-i",
                "-n",
                "xmc-postgres",
                "postgres-0",
                "--",
                "psql",
                "-U",
                "xmc",
                "-d",
                "postgres",
                "-v",
                "ON_ERROR_STOP=1",
            ],
        )
        self.assertNotIn("test'password", " ".join(sync_password_call.args[0]))
        self.assertEqual(
            sync_password_call.kwargs["input_text"],
            "ALTER USER \"xmc\" WITH PASSWORD 'test''password';\n",
        )

        create_xid_call = mock_kubectl.call_args_list[7]
        self.assertIn('CREATE DATABASE "xmc_xid"', create_xid_call.args[0])

    @mock.patch("sys.stderr", new_callable=io.StringIO)
    @mock.patch.object(mod.subprocess, "run")
    def test_run_kubectl_logs_stderr_and_reraises_on_failure(
        self,
        mock_run: mock.MagicMock,
        mock_stderr: io.StringIO,
    ) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["kubectl", "apply", "-f", "-"],
            stderr="Error from server (Forbidden): namespaces is forbidden",
        )

        with self.assertRaises(subprocess.CalledProcessError):
            mod._run_kubectl(["apply", "-f", "-"])

        self.assertIn("kubectl apply -f - failed:", mock_stderr.getvalue())
        self.assertIn("namespaces is forbidden", mock_stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
