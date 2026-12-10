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

"""Verifies the ROD data provider probes match what cmd/rod_data_provider actually implements.

Readiness checks Kueue cache sync and database reachability / schema version under
readinessTimeout, so the probe must allow longer than that budget or a slow database check reads
as an unexplained probe timeout. Liveness stays on /healthz so a transient database or Kueue
outage removes the pod from service endpoints without triggering container restart loops.
"""

import unittest

from chart_test_lib import probe_settings, render_template, require_helm

ROD_DEPLOYMENT = "templates/rod/deployment.yaml"

# Mirrors readinessTimeout in cmd/rod_data_provider/main.go, in seconds.
READINESS_TIMEOUT_SECONDS = 5


class RodProbesTest(unittest.TestCase):
    """Asserts the ROD data provider kubelet probes agree with the handlers behind them."""

    manifest: str

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()
        cls.manifest = render_template(ROD_DEPLOYMENT, {"rodDeployment.enabled": "true"})

    def test_readiness_probe_targets_the_readiness_endpoint(self) -> None:
        self.assertEqual(probe_settings(self.manifest, "readinessProbe")["path"], "/readyz")

    def test_readiness_probe_outlasts_the_handler_budget(self) -> None:
        """A timeout below the handler budget fails the probe on latency alone."""
        timeout = int(probe_settings(self.manifest, "readinessProbe")["timeoutSeconds"])

        self.assertGreater(timeout, READINESS_TIMEOUT_SECONDS)

    def test_readiness_probe_timeout_fits_inside_its_period(self) -> None:
        """Overlapping probes would queue behind each other against a slow dependency."""
        probe = probe_settings(self.manifest, "readinessProbe")

        self.assertLess(int(probe["timeoutSeconds"]), int(probe["periodSeconds"]))

    def test_readiness_probe_tolerates_a_transient_failure(self) -> None:
        """One slow dependency check must not immediately drop the pod from the service."""
        threshold = int(probe_settings(self.manifest, "readinessProbe")["failureThreshold"])

        self.assertGreater(threshold, 1)

    def test_liveness_probe_does_not_check_dependencies(self) -> None:
        """Pointing liveness at /readyz would restart the pod during database outages."""
        self.assertEqual(probe_settings(self.manifest, "livenessProbe")["path"], "/healthz")


if __name__ == "__main__":
    unittest.main()
