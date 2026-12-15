#!/usr/bin/env python3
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

"""Unit tests for cleanup_gateway_rules.py."""

import subprocess
import unittest
from unittest.mock import MagicMock, patch

from tools.dev_env import cleanup_gateway_rules
from tools.dev_env.config import LocalDevConfig


class CleanupGatewayRulesTest(unittest.TestCase):
    """Tests for GKE Gateway orphaned forwarding rule cleanup."""

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_get_static_ip_success(self, mock_run: MagicMock) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="34.120.1.2\n", stderr=""
        )
        ip = cleanup_gateway_rules.get_static_ip("my-proj", "dev")
        self.assertEqual(ip, "34.120.1.2")
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        self.assertIn("xmc-gateway-static-ip-dev", cmd)
        self.assertIn("--project=my-proj", cmd)

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_get_static_ip_not_found_returns_none(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["gcloud"],
            stderr="ERROR: (gcloud.compute.addresses.describe) Could not fetch resource: NOT_FOUND",
        )
        self.assertIsNone(cleanup_gateway_rules.get_static_ip("my-proj", "dev"))

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_get_static_ip_auth_error_raises(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1,
            cmd=["gcloud"],
            stderr="ERROR: (gcloud.compute.addresses.describe) PERMISSION_DENIED",
        )
        with self.assertRaisesRegex(RuntimeError, "PERMISSION_DENIED"):
            cleanup_gateway_rules.get_static_ip("my-proj", "dev")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_get_static_ip_oserror_raises(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = FileNotFoundError("gcloud not found")
        with self.assertRaisesRegex(RuntimeError, "Failed to execute gcloud"):
            cleanup_gateway_rules.get_static_ip("my-proj", "dev")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_find_forwarding_rules_filters_gkegw1_and_skips_invalid(
        self, mock_run: MagicMock
    ) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='[{"name": "gkegw1-abc"}, {"name": "other-rule"}, {"name": null}, "bad", {"name": "gkegw1-xyz"}]',
            stderr="",
        )
        rules = cleanup_gateway_rules.find_forwarding_rules("my-proj", "34.120.1.2")
        self.assertEqual(rules, ["gkegw1-abc", "gkegw1-xyz"])

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_find_forwarding_rules_empty_output(self, mock_run: MagicMock) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="   \n", stderr=""
        )
        self.assertEqual(cleanup_gateway_rules.find_forwarding_rules("my-proj", "34.120.1.2"), [])

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_find_forwarding_rules_invalid_json_raises(self, mock_run: MagicMock) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="{not-json", stderr=""
        )
        with self.assertRaisesRegex(RuntimeError, "Failed to parse gcloud forwarding-rules JSON"):
            cleanup_gateway_rules.find_forwarding_rules("my-proj", "34.120.1.2")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_find_forwarding_rules_non_list_json_raises(self, mock_run: MagicMock) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout='{"name": "gkegw1-abc"}', stderr=""
        )
        with self.assertRaisesRegex(RuntimeError, "expected a JSON list"):
            cleanup_gateway_rules.find_forwarding_rules("my-proj", "34.120.1.2")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_find_forwarding_rules_gcloud_error_raises(self, mock_run: MagicMock) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1, cmd=["gcloud"], stderr="auth expired"
        )
        with self.assertRaisesRegex(RuntimeError, "auth expired"):
            cleanup_gateway_rules.find_forwarding_rules("my-proj", "34.120.1.2")

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_delete_forwarding_rule_dry_run_skips_gcloud(self, mock_run: MagicMock) -> None:
        self.assertTrue(
            cleanup_gateway_rules.delete_forwarding_rule("my-proj", "gkegw1-abc", dry_run=True)
        )
        mock_run.assert_not_called()

    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_delete_forwarding_rule_success(self, mock_run: MagicMock) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout="", stderr=""
        )
        self.assertTrue(
            cleanup_gateway_rules.delete_forwarding_rule("my-proj", "gkegw1-abc", dry_run=False)
        )
        mock_run.assert_called_once()

    @patch("tools.dev_env.cleanup_gateway_rules.log_error")
    @patch("tools.dev_env.cleanup_gateway_rules.run_command")
    def test_delete_forwarding_rule_failure_logs_and_returns_false(
        self, mock_run: MagicMock, mock_log_error: MagicMock
    ) -> None:
        mock_run.side_effect = subprocess.CalledProcessError(
            returncode=1, cmd=["gcloud"], stderr="resource in use"
        )
        self.assertFalse(
            cleanup_gateway_rules.delete_forwarding_rule("my-proj", "gkegw1-abc", dry_run=False)
        )
        mock_log_error.assert_called_once()
        self.assertIn("resource in use", mock_log_error.call_args[0][0])

    @patch("tools.dev_env.cleanup_gateway_rules.find_forwarding_rules")
    @patch("tools.dev_env.cleanup_gateway_rules.get_static_ip", return_value=None)
    def test_cleanup_returns_cleanly_when_no_static_ip(
        self, mock_get_ip: MagicMock, mock_find: MagicMock
    ) -> None:
        cleanup_gateway_rules.cleanup_gateway_forwarding_rules("my-proj", "dev")
        mock_get_ip.assert_called_once_with("my-proj", "dev")
        mock_find.assert_not_called()

    @patch("tools.dev_env.cleanup_gateway_rules.delete_forwarding_rule")
    @patch("tools.dev_env.cleanup_gateway_rules.find_forwarding_rules", return_value=[])
    @patch("tools.dev_env.cleanup_gateway_rules.get_static_ip", return_value="34.120.1.2")
    def test_cleanup_returns_cleanly_when_no_rules(
        self, mock_get_ip: MagicMock, mock_find: MagicMock, mock_delete: MagicMock
    ) -> None:
        cleanup_gateway_rules.cleanup_gateway_forwarding_rules("my-proj", "dev")
        mock_get_ip.assert_called_once_with("my-proj", "dev")
        mock_find.assert_called_once_with("my-proj", "34.120.1.2")
        mock_delete.assert_not_called()

    @patch("tools.dev_env.cleanup_gateway_rules.delete_forwarding_rule", side_effect=[False, True])
    @patch(
        "tools.dev_env.cleanup_gateway_rules.find_forwarding_rules",
        return_value=["gkegw1-a", "gkegw1-b"],
    )
    @patch("tools.dev_env.cleanup_gateway_rules.get_static_ip", return_value="34.120.1.2")
    def test_cleanup_attempts_all_rules_and_raises_on_failure(
        self, mock_get_ip: MagicMock, mock_find: MagicMock, mock_delete: MagicMock
    ) -> None:
        with self.assertRaisesRegex(RuntimeError, "gkegw1-a"):
            cleanup_gateway_rules.cleanup_gateway_forwarding_rules("my-proj", "dev", dry_run=False)
        self.assertEqual(mock_delete.call_count, 2)

    @patch("tools.dev_env.cleanup_gateway_rules.cleanup_gateway_forwarding_rules")
    @patch(
        "tools.dev_env.cleanup_gateway_rules.config.load_config",
        return_value=LocalDevConfig(project_id="my-proj", environment="staging"),
    )
    def test_main_loads_config_and_calls_cleanup(
        self, mock_load_config: MagicMock, mock_cleanup: MagicMock
    ) -> None:
        cleanup_gateway_rules.main(["-p", "my-proj", "-e", "staging", "--dry-run"])
        mock_load_config.assert_called_once()
        mock_cleanup.assert_called_once_with("my-proj", "staging", dry_run=True)


if __name__ == "__main__":
    unittest.main()
