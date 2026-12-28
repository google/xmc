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

"""Verifies executionEnvironment Helm rendering, nil/empty defaults, and fail-closed validation."""

import unittest

from chart_test_lib import pod_config_checksum, render_template, require_helm

ESS_CONFIGMAP = "templates/ess/configmap.yaml"
ACTUATOR_CONFIGMAP = "templates/actuator/configmap.yaml"
RECONCILER_CONFIGMAP = "templates/reconciler/configmap.yaml"

ESS_DEPLOYMENT = "templates/ess/deployment.yaml"
ACTUATOR_DEPLOYMENT = "templates/actuator/deployment.yaml"
RECONCILER_DEPLOYMENT = "templates/reconciler/deployment.yaml"

CONFIGMAP_KEYS: tuple[tuple[str, str], ...] = (
    (ESS_CONFIGMAP, "ess_default_execution_environment"),
    (ACTUATOR_CONFIGMAP, "default_execution_environment"),
    (RECONCILER_CONFIGMAP, "default_execution_environment"),
)

DEPLOYMENTS: tuple[str, ...] = (
    ESS_DEPLOYMENT,
    ACTUATOR_DEPLOYMENT,
    RECONCILER_DEPLOYMENT,
)


class ExecutionEnvironmentConfigTest(unittest.TestCase):
    """Tests executionEnvironment rendering across ESS, actuator, and reconciler."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_defaults_and_nil_empty_values_render_gke(self) -> None:
        """Default, null, empty, and whitespace executionEnvironment values resolve to gke."""
        cases: tuple[tuple[str, dict[str, str], dict[str, str] | None], ...] = (
            ("chart_default", {}, None),
            ("explicit_null", {"executionEnvironment": "null"}, None),
            ("empty_string", {}, {"executionEnvironment": ""}),
            ("whitespace_only", {}, {"executionEnvironment": "   "}),
            ("trimmed_gke", {}, {"executionEnvironment": " gke "}),
        )
        for name, values, string_values in cases:
            for template, key in CONFIGMAP_KEYS:
                with self.subTest(case=name, template=template):
                    manifest = render_template(template, values, string_values=string_values)
                    self.assertIn(f'{key}: "gke"', manifest)

    def test_kubernetes_renders_into_all_three_configmaps(self) -> None:
        """Setting executionEnvironment=kubernetes renders into ESS, actuator, and reconciler."""
        cases: tuple[tuple[str, dict[str, str]], ...] = (
            ("exact", {"executionEnvironment": "kubernetes"}),
            ("trimmed", {"executionEnvironment": "  kubernetes  "}),
        )
        for name, string_values in cases:
            for template, key in CONFIGMAP_KEYS:
                with self.subTest(case=name, template=template):
                    manifest = render_template(template, {}, string_values=string_values)
                    self.assertIn(f'{key}: "kubernetes"', manifest)

    def test_invalid_execution_environment_fails_closed(self) -> None:
        """Unsupported executionEnvironment values fail template rendering closed."""
        invalid_cases: tuple[tuple[str, dict[str, str], dict[str, str] | None], ...] = (
            ("unknown_cloud", {}, {"executionEnvironment": "eks"}),
            ("wrong_case", {}, {"executionEnvironment": "GKE"}),
            ("boolean_false", {"executionEnvironment": "false"}, None),
            ("numeric", {"executionEnvironment": "123"}, None),
        )
        for name, values, string_values in invalid_cases:
            for template, _ in CONFIGMAP_KEYS:
                with self.subTest(case=name, template=template):
                    with self.assertRaises(RuntimeError) as ctx:
                        render_template(template, values, string_values=string_values)
                    self.assertIn("invalid executionEnvironment", str(ctx.exception))

    def test_deployments_rotate_config_checksum_on_execution_environment_change(self) -> None:
        """ESS, actuator, and reconciler deployments rotate checksum/config when value changes."""
        for deployment in DEPLOYMENTS:
            with self.subTest(deployment=deployment):
                gke_checksum = pod_config_checksum(
                    render_template(deployment, {"executionEnvironment": "gke"})
                )
                k8s_checksum = pod_config_checksum(
                    render_template(deployment, {"executionEnvironment": "kubernetes"})
                )
                self.assertNotEqual(gke_checksum, k8s_checksum)


if __name__ == "__main__":
    unittest.main()
