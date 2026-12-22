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

"""Verifies optional clusterName/clusterLocation injection and GKE parity in actuator/reconciler."""

import re
import unittest

from chart_test_lib import render_template, require_helm

ACTUATOR_CONFIGMAP = "templates/actuator/configmap.yaml"
RECONCILER_CONFIGMAP = "templates/reconciler/configmap.yaml"
RECONCILER_DEPLOYMENT = "templates/reconciler/deployment.yaml"
CONFIGMAPS: tuple[str, ...] = (ACTUATOR_CONFIGMAP, RECONCILER_CONFIGMAP)

CHECKSUM_CONFIG_RE = re.compile(r"checksum/config:\s*([0-9a-f]{64})\b")


def extract_checksum(manifest: str) -> str:
    """Extracts the checksum/config SHA-256 digest from a rendered Deployment manifest."""
    match = CHECKSUM_CONFIG_RE.search(manifest)
    if match is None:
        raise AssertionError("checksum/config annotation not found in manifest")
    return match.group(1)


class ClusterMetadataConfigTest(unittest.TestCase):
    """Tests XMC_CLUSTER_NAME, XMC_CLUSTER_LOCATION, and XMC_PROJECT_ID rendering semantics."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_default_gke_values_omit_cluster_metadata_env_vars(self) -> None:
        """Default non-dev renders omit XMC_* keys so GCE metadata auto-detection is not shadowed."""
        cases: tuple[tuple[str, dict[str, str]], ...] = (
            ("chart_defaults", {}),
            ("gke_with_real_project_id", {"projectId": "real-gcp-project"}),
            ("non_dev_with_empty_project_id", {"projectId": ""}),
        )
        for name, values in cases:
            for template in CONFIGMAPS:
                with self.subTest(case=name, template=template):
                    manifest = render_template(template, values)
                    self.assertNotIn("XMC_PROJECT_ID:", manifest)
                    self.assertNotIn("XMC_CLUSTER_NAME:", manifest)
                    self.assertNotIn("XMC_CLUSTER_LOCATION:", manifest)

    def test_non_dev_injects_cluster_metadata_without_placeholder_project_id(self) -> None:
        """Off-GCE non-dev renders inject cluster identity while omitting empty/placeholder projectId."""
        cases: tuple[tuple[str, dict[str, str]], ...] = (
            (
                "empty_project_id",
                {
                    "isDevEnvironment": "false",
                    "projectId": "",
                    "clusterName": "onprem-cluster",
                    "clusterLocation": "dc-east-1",
                },
            ),
            (
                "placeholder_project_id",
                {
                    "isDevEnvironment": "false",
                    "projectId": "YOUR_GCP_PROJECT_ID",
                    "clusterName": "onprem-cluster",
                    "clusterLocation": "dc-east-1",
                },
            ),
        )
        for name, values in cases:
            for template in CONFIGMAPS:
                with self.subTest(case=name, template=template):
                    manifest = render_template(template, values)
                    self.assertNotIn("XMC_PROJECT_ID:", manifest)
                    self.assertIn('XMC_CLUSTER_NAME: "onprem-cluster"', manifest)
                    self.assertIn('XMC_CLUSTER_LOCATION: "dc-east-1"', manifest)

    def test_non_dev_partial_cluster_metadata_emits_only_set_field(self) -> None:
        """Setting only clusterName or clusterLocation emits that field and omits XMC_PROJECT_ID."""
        cases: tuple[tuple[str, dict[str, str], str, str], ...] = (
            (
                "cluster_name_only",
                {"projectId": "real-gcp-project", "clusterName": "onprem-a"},
                'XMC_CLUSTER_NAME: "onprem-a"',
                "XMC_CLUSTER_LOCATION:",
            ),
            (
                "cluster_location_only",
                {"projectId": "real-gcp-project", "clusterLocation": "eu-west"},
                'XMC_CLUSTER_LOCATION: "eu-west"',
                "XMC_CLUSTER_NAME:",
            ),
        )
        for name, values, want_line, absent_key in cases:
            for template in CONFIGMAPS:
                with self.subTest(case=name, template=template):
                    manifest = render_template(template, values)
                    self.assertIn(want_line, manifest)
                    self.assertNotIn(absent_key, manifest)
                    self.assertNotIn("XMC_PROJECT_ID:", manifest)

    def test_non_dev_hybrid_emits_project_id_when_real_project_and_both_cluster_fields_set(
        self,
    ) -> None:
        """Non-dev hybrid deployments with real projectId + clusterName + clusterLocation emit all three."""
        values = {
            "isDevEnvironment": "false",
            "projectId": "hybrid-gcp-proj",
            "clusterName": "eks-west-1",
            "clusterLocation": "us-west-2",
        }
        for template in CONFIGMAPS:
            with self.subTest(template=template):
                manifest = render_template(template, values)
                self.assertIn('XMC_PROJECT_ID: "hybrid-gcp-proj"', manifest)
                self.assertIn('XMC_CLUSTER_NAME: "eks-west-1"', manifest)
                self.assertIn('XMC_CLUSTER_LOCATION: "us-west-2"', manifest)

    def test_dev_environment_preserves_defaults_and_overrides(self) -> None:
        """isDevEnvironment=true retains default xmc-<env>/local fallbacks and allows explicit overrides."""
        for template in CONFIGMAPS:
            with self.subTest(case="dev_defaults", template=template):
                manifest = render_template(
                    template,
                    {
                        "isDevEnvironment": "true",
                        "environment": "dev",
                        "projectId": "dev-proj",
                    },
                )
                self.assertIn('XMC_PROJECT_ID: "dev-proj"', manifest)
                self.assertIn('XMC_CLUSTER_NAME: "xmc-dev"', manifest)
                self.assertIn('XMC_CLUSTER_LOCATION: "local"', manifest)

            with self.subTest(case="dev_overrides", template=template):
                manifest = render_template(
                    template,
                    {
                        "isDevEnvironment": "true",
                        "environment": "dev",
                        "projectId": "dev-proj",
                        "clusterName": "kind-custom",
                        "clusterLocation": "local-zone",
                    },
                )
                self.assertIn('XMC_PROJECT_ID: "dev-proj"', manifest)
                self.assertIn('XMC_CLUSTER_NAME: "kind-custom"', manifest)
                self.assertIn('XMC_CLUSTER_LOCATION: "local-zone"', manifest)

    def test_null_whitespace_and_scalar_values_render_safely(self) -> None:
        """Null, whitespace, and numeric scalar overrides render safely (including reconciler=null)."""
        for template in CONFIGMAPS:
            with self.subTest(case="null_and_whitespace", template=template):
                manifest = render_template(
                    template,
                    {
                        "clusterName": "null",
                        "clusterLocation": "   ",
                        "projectId": "null",
                        "reconciler": "null",
                    },
                )
                self.assertNotIn("XMC_PROJECT_ID:", manifest)
                self.assertNotIn("XMC_CLUSTER_NAME:", manifest)
                self.assertNotIn("XMC_CLUSTER_LOCATION:", manifest)

            with self.subTest(case="numeric_scalar", template=template):
                manifest = render_template(
                    template,
                    {
                        "clusterName": "12345",
                        "clusterLocation": "67890",
                    },
                )
                self.assertIn('XMC_CLUSTER_NAME: "12345"', manifest)
                self.assertIn('XMC_CLUSTER_LOCATION: "67890"', manifest)

    def test_reconciler_deployment_checksum_rotates_on_configmap_changes(self) -> None:
        """reconciler-deployment carries checksum/config that rotates on reconciler-config changes."""
        baseline = extract_checksum(render_template(RECONCILER_DEPLOYMENT, {}))
        mutated_cluster = extract_checksum(
            render_template(RECONCILER_DEPLOYMENT, {"clusterName": "onprem-1"})
        )
        mutated_port = extract_checksum(
            render_template(RECONCILER_DEPLOYMENT, {"reconciler.monitoring.port": "9090"})
        )
        null_reconciler = extract_checksum(
            render_template(RECONCILER_DEPLOYMENT, {"reconciler": "null"})
        )

        self.assertEqual(baseline, null_reconciler)
        self.assertNotEqual(baseline, mutated_cluster)
        self.assertNotEqual(baseline, mutated_port)


if __name__ == "__main__":
    unittest.main()
