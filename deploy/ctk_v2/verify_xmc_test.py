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

"""Unit tests for deploy/ctk_v2/verify_xmc.py."""

import io
import sys
import unittest
from unittest import mock

from deploy.ctk_v2 import verify_xmc


class VerifyXmcTest(unittest.TestCase):
    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_k8s_resources(self, mock_run):
        mock_run.return_value = (
            "NAME   READY   STATUS\npod-1   1/1     Running\npod-job 0/1     Completed\n"
        )
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            res = verify_xmc._check_k8s_resources()

        self.assertTrue(res)
        self.assertEqual(mock_run.call_count, 5)
        output = captured.getvalue()
        self.assertIn("--- 1. Pod Status ---", output)
        self.assertIn("--- 5. cert-manager Certificates ---", output)
        self.assertIn("pod-1   1/1     Running", output)

    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_k8s_resources_unready_pod(self, mock_run):
        mock_run.return_value = "NAME   READY   STATUS\npod-1   0/1     Running\n"
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            res = verify_xmc._check_k8s_resources()
        self.assertFalse(res)

    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_k8s_resources_crashloop_or_pending(self, mock_run):
        for bad_line in (
            "pod-1   0/1     CrashLoopBackOff",
            "pod-1   0/1     Pending",
        ):
            mock_run.return_value = f"NAME   READY   STATUS\n{bad_line}\n"
            captured = io.StringIO()
            with mock.patch.object(sys, "stdout", captured):
                self.assertFalse(verify_xmc._check_k8s_resources())

    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_k8s_resources_empty_output(self, mock_run):
        mock_run.return_value = ""
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            self.assertFalse(verify_xmc._check_k8s_resources())

    def test_are_pods_healthy_ignores_terminating_evicted_and_warnings(self):
        pods_out = (
            "NAME      READY   STATUS        RESTARTS   AGE\n"
            "Warning: some kubectl warning line\n"
            "shortline\n"
            "pod-1     1/1     Running       0          5m\n"
            "pod-old   1/1     Terminating   0          10m\n"
            "pod-ev    0/1     Evicted       0          12m\n"
            "pod-job   0/1     Succeeded     0          2m\n"
        )
        self.assertTrue(verify_xmc._are_pods_healthy(pods_out))

    def test_are_pods_healthy_only_non_pod_lines_returns_false(self):
        pods_out = "NAME      READY   STATUS\nWarning: no real pods here\nshort\n"
        self.assertFalse(verify_xmc._are_pods_healthy(pods_out))

    def test_are_pods_healthy_only_inactive_pods_returns_false(self):
        pods_out = (
            "NAME      READY   STATUS        RESTARTS   AGE\n"
            "pod-job   0/1     Completed     0          5m\n"
            "pod-old   1/1     Terminating   0          10m\n"
            "pod-ev    0/1     Evicted       0          12m\n"
        )
        self.assertFalse(verify_xmc._are_pods_healthy(pods_out))

    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_connectivity(self, mock_run):
        def run_cmd_side_effect(cmd):
            cmd_str = " ".join(cmd)
            if "gateway" in cmd_str:
                return "203.0.113.20"
            if "app=actuator" in cmd_str:
                return "actuator-pod-abc"
            return ""

        mock_run.side_effect = run_cmd_side_effect
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            res = verify_xmc._check_connectivity()

        self.assertTrue(res)
        output = captured.getvalue()
        self.assertIn("Gateway IP Address: 203.0.113.20", output)
        self.assertIn("Run: kubectl port-forward -n xmc actuator-pod-abc 8080:8080", output)

    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_connectivity_missing_ip_or_pod(self, mock_run):
        mock_run.return_value = ""
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            self.assertFalse(verify_xmc._check_connectivity())

    @mock.patch.object(verify_xmc.time, "sleep")
    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_components_zero_crs_healthy(self, mock_run, mock_sleep):
        mock_run.side_effect = [
            "customresourcedefinition.apiextensions.k8s.io/components.xmc.dev\n",
            '{"items": [{"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}]}',
            '{"items": []}',
        ]
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            res = verify_xmc._check_components(retry_interval_s=0)

        self.assertTrue(res)
        self.assertEqual(mock_run.call_count, 3)
        mock_sleep.assert_not_called()
        output = captured.getvalue()
        self.assertIn("--- 7. Component Controllers Status ---", output)
        self.assertIn(
            "No Component CRs installed yet (xmc-profile optional); xmc-bridge and CRD are healthy.",
            output,
        )

    @mock.patch.object(verify_xmc.time, "sleep")
    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_components_success_with_crs(self, mock_run, mock_sleep):
        mock_run.side_effect = [
            "customresourcedefinition.apiextensions.k8s.io/components.xmc.dev\n",
            '{"items": [{"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}]}',
            (
                '{"items": ['
                '{"metadata": {"name": "comp-a"}, "spec": {"enabled": true}, '
                '"status": {"conditions": [{"type": "Ready", "status": "True"}]}},'
                '{"metadata": {"name": "comp-b"}, "spec": {"enabled": false}, '
                '"status": {"conditions": [{"type": "Ready", "status": "False", "reason": "Disabled"}]}},'
                '{"metadata": {"name": "comp-c", "generation": 1}, "spec": {"enabled": false}, '
                '"status": {"observedGeneration": 1, "state": "COMPONENT_STATE_DISABLED", '
                '"conditions": [{"type": "Synced", "status": "True"}]}}'
                "]}"
            ),
        ]
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            res = verify_xmc._check_components(retry_interval_s=0)

        self.assertTrue(res)
        self.assertEqual(mock_run.call_count, 3)
        mock_sleep.assert_not_called()
        output = captured.getvalue()
        self.assertIn("Component CRD found", output)
        self.assertIn("xmc-bridge pod is Running and Ready", output)
        self.assertIn("All 3 Component CRs verified in expected state", output)

    @mock.patch.object(verify_xmc.time, "sleep")
    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_components_polling_recovers_on_retry_and_final_attempt(
        self, mock_run, mock_sleep
    ):
        unready_cr = '{"items": [{"metadata": {"name": "comp-a"}, "spec": {"enabled": true}, "status": {"conditions": [{"type": "Ready", "status": "False"}]}}]}'
        ready_cr = '{"items": [{"metadata": {"name": "comp-a"}, "spec": {"enabled": true}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]}'
        running_pod = '{"items": [{"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}]}'
        crd_name = "customresourcedefinition.apiextensions.k8s.io/components.xmc.dev\n"

        # Recovers on 2nd attempt (max_attempts=3 -> 1 sleep).
        mock_run.side_effect = [crd_name, running_pod, unready_cr, ready_cr]
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertTrue(verify_xmc._check_components(max_attempts=3, retry_interval_s=0))
        self.assertEqual(mock_sleep.call_count, 1)

        # Recovers on exact final attempt (max_attempts=3 -> 2 sleeps, no trailing sleep).
        mock_sleep.reset_mock()
        mock_run.side_effect = [crd_name, running_pod, unready_cr, unready_cr, ready_cr]
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertTrue(verify_xmc._check_components(max_attempts=3, retry_interval_s=0))
        self.assertEqual(mock_sleep.call_count, 2)

    @mock.patch.object(verify_xmc.time, "sleep")
    @mock.patch.object(verify_xmc, "_run_command")
    def test_check_components_failure_cases(self, mock_run, mock_sleep):
        crd_name = "customresourcedefinition.apiextensions.k8s.io/components.xmc.dev\n"
        running_pod = '{"items": [{"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}]}'
        unready_cr = '{"items": [{"metadata": {"name": "comp-a"}, "spec": {"enabled": true}, "status": {"conditions": [{"type": "Ready", "status": "False"}]}}]}'

        # 1. Missing CRD
        mock_run.return_value = ""
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertFalse(verify_xmc._check_components(max_attempts=2, retry_interval_s=0))

        # 2. Pod not ready
        mock_run.side_effect = [crd_name, '{"items": [{"status": {"phase": "Pending"}}]}']
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertFalse(verify_xmc._check_components(max_attempts=2, retry_interval_s=0))

        # 3. Polling exhaustion after max_attempts=3 sleeps max_attempts - 1 times and fails
        mock_sleep.reset_mock()
        mock_run.side_effect = [crd_name, running_pod, unready_cr, unready_cr, unready_cr]
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            self.assertFalse(verify_xmc._check_components(max_attempts=3, retry_interval_s=0))
        self.assertEqual(mock_sleep.call_count, 2)
        self.assertIn(
            "Component CRs verification failed after waiting for reconciliation.",
            captured.getvalue(),
        )

        # 4. Unreconciled disabled CR (empty status: {}), stale observedGeneration (spec updated but
        #    status still from generation 1), malformed JSON, missing items, and kubectl error ("")
        #    fail on max_attempts=1 without sleeping
        mock_sleep.reset_mock()
        for bad_payload in (
            '{"items": [{"metadata": {"name": "comp-b"}, "spec": {"enabled": false}, "status": {}}]}',
            (
                '{"items": [{"metadata": {"name": "comp-b", "generation": 1}, "spec": {"enabled": false}, '
                '"status": {"observedGeneration": 1, "state": "COMPONENT_STATE_DISABLED", '
                '"conditions": [{"type": "Reconciling", "status": "True"}]}}]}'
            ),
            (
                '{"items": [{"metadata": {"name": "comp-b", "generation": 1}, "spec": {"enabled": false}, '
                '"status": {"observedGeneration": 1, "state": "COMPONENT_STATE_PENDING_RECONCILIATION", '
                '"conditions": [{"type": "Synced", "status": "True"}]}}]}'
            ),
            (
                '{"items": [{"metadata": {"name": "comp-a", "generation": 2}, "spec": {"enabled": true}, '
                '"status": {"observedGeneration": 1, "state": "COMPONENT_STATE_ENABLED", '
                '"conditions": [{"type": "Ready", "status": "True"}]}}]}'
            ),
            "{bad",
            "{}",
            "",
        ):
            mock_run.side_effect = [crd_name, running_pod, bad_payload]
            with mock.patch.object(sys, "stdout", io.StringIO()):
                self.assertFalse(verify_xmc._check_components(max_attempts=1, retry_interval_s=0))
        mock_sleep.assert_not_called()

        # 5. Matching observedGeneration passes
        converged = (
            '{"items": [{"metadata": {"name": "comp-a", "generation": 2}, "spec": {"enabled": true}, '
            '"status": {"observedGeneration": 2, "state": "COMPONENT_STATE_ENABLED", '
            '"conditions": [{"type": "Ready", "status": "True"}]}}]}'
        )
        mock_run.side_effect = [crd_name, running_pod, converged]
        with mock.patch.object(sys, "stdout", io.StringIO()):
            self.assertTrue(verify_xmc._check_components(max_attempts=1, retry_interval_s=0))

    @mock.patch.object(verify_xmc.subprocess, "run")
    def test_wait_for_xmc_deployments(self, mock_run):
        mock_run.return_value = mock.Mock(returncode=0)
        self.assertTrue(verify_xmc._wait_for_xmc_deployments())
        mock_run.assert_called_once_with(
            ["kubectl", "rollout", "status", "deployment", "-n", "xmc", "--timeout=180s"],
            check=False,
        )

    @mock.patch.object(verify_xmc.subprocess, "run")
    def test_wait_for_xmc_deployments_fails_closed_on_rollout_error(self, mock_run):
        mock_run.return_value = mock.Mock(returncode=1)
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            self.assertFalse(verify_xmc._wait_for_xmc_deployments(timeout_s=30))
        mock_run.assert_called_once_with(
            ["kubectl", "rollout", "status", "deployment", "-n", "xmc", "--timeout=30s"],
            check=False,
        )
        self.assertIn("did not roll out within 30s", captured.getvalue())

    @mock.patch.object(verify_xmc, "_wait_for_xmc_deployments")
    @mock.patch.object(verify_xmc, "_check_components", return_value=True)
    @mock.patch.object(verify_xmc, "_check_connectivity", return_value=True)
    @mock.patch.object(verify_xmc, "_check_k8s_resources", return_value=True)
    @mock.patch.object(verify_xmc, "ensure_venv")
    def test_main(
        self,
        mock_ensure_venv,
        mock_k8s,
        mock_connectivity,
        mock_components,
        mock_wait_deployments,
    ):
        call_order: list[str] = []

        def record_true(label: str) -> bool:
            call_order.append(label)
            return True

        mock_components.side_effect = lambda: record_true("components")
        mock_wait_deployments.side_effect = lambda: record_true("wait_deployments")
        mock_k8s.side_effect = lambda: record_true("k8s")
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            exit_code = verify_xmc.main()

        self.assertEqual(exit_code, 0)
        self.assertEqual(call_order, ["components", "wait_deployments", "k8s"])
        mock_ensure_venv.assert_called_once()
        mock_k8s.assert_called_once()
        mock_connectivity.assert_called_once()
        mock_components.assert_called_once_with()
        mock_wait_deployments.assert_called_once_with()

    @mock.patch.object(verify_xmc, "_wait_for_xmc_deployments")
    @mock.patch.object(verify_xmc, "_check_components", return_value=False)
    @mock.patch.object(verify_xmc, "_check_connectivity", return_value=True)
    @mock.patch.object(verify_xmc, "_check_k8s_resources", return_value=True)
    @mock.patch.object(verify_xmc, "ensure_venv")
    def test_main_returns_1_on_check_failure(
        self,
        mock_ensure_venv,
        mock_k8s,
        mock_connectivity,
        mock_components,
        mock_wait_deployments,
    ):
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            exit_code = verify_xmc.main()
        self.assertEqual(exit_code, 1)
        mock_wait_deployments.assert_not_called()

    @mock.patch.object(verify_xmc, "_wait_for_xmc_deployments", return_value=False)
    @mock.patch.object(verify_xmc, "_check_components", return_value=True)
    @mock.patch.object(verify_xmc, "_check_connectivity", return_value=True)
    @mock.patch.object(verify_xmc, "_check_k8s_resources", return_value=True)
    @mock.patch.object(verify_xmc, "ensure_venv")
    def test_main_returns_1_when_deployments_do_not_roll_out(self, *_mocks):
        """A stalled rollout fails verification even when the existing pods look healthy."""
        captured = io.StringIO()
        with mock.patch.object(sys, "stdout", captured):
            exit_code = verify_xmc.main()
        self.assertEqual(exit_code, 1)


if __name__ == "__main__":
    unittest.main()
