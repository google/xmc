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

"""Helm template tests for GKE CRD removal and HealthCheckPolicy/VPA gating."""

import re
import unittest

from chart_test_lib import render_chart, render_template, require_helm

HEALTHCHECK_POLICY_TEMPLATE = "templates/ess/grpc-healthcheck-policy.yaml"
ACTUATOR_VPA_TEMPLATE = "templates/actuator/vpa.yaml"
RECONCILER_VPA_TEMPLATE = "templates/reconciler/vpa.yaml"
HTTPROUTE_TEMPLATES: tuple[tuple[str, dict[str, str]], ...] = (
    ("templates/ess/httproute.yaml", {}),
    ("templates/rod/httproute.yaml", {"rodDeployment.enabled": "true"}),
    ("templates/health-service/httproute.yaml", {"healthServiceDeployment.enabled": "true"}),
    ("templates/dashboard-service/httproute.yaml", {"dashboardServiceDeployment.enabled": "true"}),
)

_API_VERSION_RE = re.compile(r"^apiVersion:\s*(\S+)", re.MULTILINE)
_FORBIDDEN_NON_GKE_API_PREFIXES = (
    "cloud.google.com/",
    "networking.gke.io/",
    "autoscaling.k8s.io/",
)


class GkeCrdGatingTest(unittest.TestCase):
    """Verifies dead GKE Ingress CRD removal and VPA/HealthCheckPolicy gating."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_defaults_render_healthcheck_policy_and_vpas_without_legacy_ingress_crds(
        self,
    ) -> None:
        """Default render preserves HealthCheckPolicy and VPAs and omits deleted legacy CRDs."""
        manifests = render_chart({})
        api_versions = set(_API_VERSION_RE.findall(manifests))
        self.assertIn("networking.gke.io/v1", api_versions)
        self.assertIn("autoscaling.k8s.io/v1", api_versions)
        self.assertIn("kind: HealthCheckPolicy", manifests)
        self.assertIn("name: grpc-service-hc-policy", manifests)
        self.assertIn("kind: VerticalPodAutoscaler", manifests)
        self.assertIn("name: actuator-vpa", manifests)
        self.assertIn("name: reconciler-vpa", manifests)
        self.assertNotIn("kind: BackendConfig", manifests)
        self.assertNotIn("kind: ManagedCertificate", manifests)
        self.assertEqual(
            [api_ver for api_ver in api_versions if api_ver.startswith("cloud.google.com/")],
            [],
        )

    def test_vpa_disabled_by_boolean_or_string_false_omits_both_vpas(self) -> None:
        """Setting vpa.enabled to boolean or string false omits actuator and reconciler VPAs."""
        cases: tuple[tuple[str, dict[str, str], dict[str, str] | None], ...] = (
            ("bool false", {"vpa.enabled": "false"}, None),
            ("string false", {}, {"vpa.enabled": "false"}),
            ("string 0", {}, {"vpa.enabled": "0"}),
            ("string no", {}, {"vpa.enabled": "no"}),
        )
        for label, values, string_values in cases:
            for template in (ACTUATOR_VPA_TEMPLATE, RECONCILER_VPA_TEMPLATE):
                with self.subTest(case=label, template=template):
                    manifest = render_template(template, values, string_values=string_values)
                    self.assertNotIn("kind: VerticalPodAutoscaler", manifest)

    def test_vpa_null_or_scalar_override_falls_back_safely_to_enabled(self) -> None:
        """Omitted, null, or scalar vpa values default to rendering both VPAs without panicking."""
        cases: tuple[tuple[str, dict[str, str]], ...] = (
            ("vpa null", {"vpa": "null"}),
            ("vpa scalar", {"vpa": "invalid-scalar"}),
            ("vpa.enabled null", {"vpa.enabled": "null"}),
            ("vpa empty map", {"vpa": "{}"}),
        )
        for label, values in cases:
            for template, expected_name in (
                (ACTUATOR_VPA_TEMPLATE, "actuator-vpa"),
                (RECONCILER_VPA_TEMPLATE, "reconciler-vpa"),
            ):
                with self.subTest(case=label, template=template):
                    manifest = render_template(template, values)
                    self.assertIn("kind: VerticalPodAutoscaler", manifest)
                    self.assertIn(f"name: {expected_name}", manifest)

    def test_healthcheck_policy_omitted_when_gateway_or_gke_disabled(self) -> None:
        """Disabling gateway.gke.enabled or gateway.enabled omits HealthCheckPolicy."""
        cases: tuple[tuple[str, dict[str, str], dict[str, str] | None], ...] = (
            ("gateway.gke.enabled bool false", {"gateway.gke.enabled": "false"}, None),
            ("gateway.gke.enabled string false", {}, {"gateway.gke.enabled": "false"}),
            ("gateway.gke.enabled string no", {}, {"gateway.gke.enabled": "no"}),
            ("gateway.enabled bool false", {"gateway.enabled": "false"}, None),
            ("gateway.enabled string false", {}, {"gateway.enabled": "false"}),
            (
                "gateway.enabled false overrides gateway.gke.enabled true",
                {"gateway.enabled": "false", "gateway.gke.enabled": "true"},
                None,
            ),
        )
        for label, values, string_values in cases:
            with self.subTest(case=label):
                manifest = render_template(
                    HEALTHCHECK_POLICY_TEMPLATE, values, string_values=string_values
                )
                self.assertNotIn("kind: HealthCheckPolicy", manifest)

    def test_healthcheck_policy_null_or_scalar_gateway_overrides_fall_back_safely(self) -> None:
        """Null, empty, or scalar gateway.gke overrides render safely without panicking."""
        cases: tuple[tuple[str, dict[str, str]], ...] = (
            ("gateway.gke null", {"gateway.gke": "null"}),
            ("gateway.gke scalar", {"gateway.gke": "invalid-scalar"}),
            ("gateway.gke.enabled null", {"gateway.gke.enabled": "null"}),
            ("gateway.gke empty map", {"gateway.gke": "{}"}),
            ("gateway.enabled null", {"gateway.enabled": "null"}),
        )
        for label, values in cases:
            with self.subTest(case=label):
                manifest = render_template(HEALTHCHECK_POLICY_TEMPLATE, values)
                self.assertIn("kind: HealthCheckPolicy", manifest)
                self.assertIn("name: grpc-service-hc-policy", manifest)

    def _assert_no_gke_or_vpa_crds(self, manifests: str) -> None:
        """Asserts rendered manifests contain no GKE or VPA CRD apiVersions."""
        api_versions = set(_API_VERSION_RE.findall(manifests))
        offending = sorted(
            api_ver
            for api_ver in api_versions
            if api_ver.startswith(_FORBIDDEN_NON_GKE_API_PREFIXES)
        )
        self.assertEqual(offending, [])

    def test_httproutes_respect_gateway_enabled_helper(self) -> None:
        """All HTTPRoute templates honor xmanager-cloud.gatewayEnabled for string false and null."""
        for template, base_values in HTTPROUTE_TEMPLATES:
            for label, values, string_values in (
                ("bool false", {**base_values, "gateway.enabled": "false"}, None),
                ("string false", base_values, {"gateway.enabled": "false"}),
            ):
                with self.subTest(template=template, case=label):
                    manifest = render_template(template, values, string_values=string_values)
                    self.assertNotIn("kind: HTTPRoute", manifest)
            with self.subTest(template=template, case="gateway.enabled null"):
                manifest = render_template(template, {**base_values, "gateway.enabled": "null"})
                self.assertIn("kind: HTTPRoute", manifest)

    def test_non_gke_flags_emit_no_gke_or_vpa_crds(self) -> None:
        """Full chart render with gateway.enabled=false and vpa.enabled=false emits no GKE/VPA CRDs."""
        manifests = render_chart({"gateway.enabled": "false", "vpa.enabled": "false"})
        self._assert_no_gke_or_vpa_crds(manifests)

    def test_non_gke_gateway_api_mode_emits_no_gke_or_vpa_crds_and_keeps_gateway(self) -> None:
        """Full chart render in non-GKE Gateway API mode omits GKE/VPA CRDs and NamedAddress."""
        manifests = render_chart(
            {
                "gateway.enabled": "true",
                "gateway.gke.enabled": "false",
                "vpa.enabled": "false",
                "gateway.staticIp": "",
            }
        )
        self._assert_no_gke_or_vpa_crds(manifests)
        gateway_docs = [
            doc
            for doc in manifests.split("\n---")
            if re.search(r"^kind:\s*Gateway\s*$", doc, re.MULTILINE)
        ]
        self.assertEqual(len(gateway_docs), 1)
        self.assertNotIn("NamedAddress", gateway_docs[0])
        self.assertIn("kind: HTTPRoute", manifests)


if __name__ == "__main__":
    unittest.main()
