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

"""Verifies Helm templates honor .Release.Namespace with zero hardcoded xmc leaks."""

import re
import unittest

from chart_test_lib import POSTGRES_REQUIRED_VALUES, render_chart, render_template, require_helm

CUSTOM_NAMESPACE = "custom-xmc-ns"
DEFAULT_XMC_NAMESPACE = "xmc"

NAMESPACE_SCOPED_TEMPLATES: tuple[str, ...] = (
    "templates/actuator/clusterrolebinding.yaml",
    "templates/actuator/jobset-clusterrolebinding.yaml",
    "templates/actuator/namespace-clusterrolebinding.yaml",
    "templates/actuator/service.yaml",
    "templates/reconciler/clusterrolebinding.yaml",
    "templates/certs/issuer.yaml",
    "templates/certs/validator-cert.yaml",
)

ENABLE_ALL_VALUES: dict[str, str] = {
    "dashboardServiceDeployment.enabled": "true",
    "rodDeployment.enabled": "true",
    "healthServiceDeployment.enabled": "true",
    "logMonitorDeployment.enabled": "true",
}

CONDITIONAL_RENDER_MATRIX: tuple[tuple[str, dict[str, str]], ...] = (
    (
        "self-signed-with-optional-deployments",
        {
            **ENABLE_ALL_VALUES,
            "certs.type": "self-signed",
            "reconciler.monitoring.enabled": "true",
            "remoteK8s.enabled": "true",
        },
    ),
    (
        "letsencrypt-certs",
        {
            **ENABLE_ALL_VALUES,
            "certs.type": "letsencrypt",
            "certs.email": "admin@example.com",
        },
    ),
    (
        "gts-certs",
        {
            **ENABLE_ALL_VALUES,
            "certs.type": "gts",
            "certs.email": "admin@example.com",
            "certs.gts.keyId": "test-key-id",
            "certs.gts.hmacKey": "test-hmac-key",
        },
    ),
    (
        "secrets-csi-enabled",
        {
            **ENABLE_ALL_VALUES,
            "secrets.csi.enabled": "true",
        },
    ),
    (
        "postgres-backend",
        {
            **ENABLE_ALL_VALUES,
            **POSTGRES_REQUIRED_VALUES,
            "database.postgres.password": "test-password",
        },
    ),
)

HARDCODED_XMC_NAMESPACE_RE = re.compile(r"""(?m)^\s*namespace:\s*["']?xmc["']?\s*$""")
HARDCODED_XMC_DNS_RE = re.compile(r"\.xmc\.svc\b")


class ReleaseNamespaceTest(unittest.TestCase):
    """Asserts all Helm templates render with .Release.Namespace and preserve xmc defaults."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_custom_namespace_templates_render_release_namespace(self) -> None:
        """ClusterRoleBindings, actuator Service, and cert-manager resources use Release.Namespace."""
        for template in NAMESPACE_SCOPED_TEMPLATES:
            with self.subTest(template=template):
                manifest = render_template(template, {}, namespace=CUSTOM_NAMESPACE)
                self.assertIn(f"namespace: {CUSTOM_NAMESPACE}", manifest)
                self.assertIsNone(
                    HARDCODED_XMC_NAMESPACE_RE.search(manifest),
                    f"{template} leaked hardcoded namespace: xmc",
                )

    def test_custom_namespace_service_addresses_and_components_namespace(self) -> None:
        """ess-config, actuator-config, and dashboard-config reflect the custom Release.Namespace."""
        ess_cm = render_template(
            "templates/ess/configmap.yaml",
            {"dashboardServiceDeployment.enabled": "true"},
            namespace=CUSTOM_NAMESPACE,
        )
        self.assertIn(
            f'ess_xid_service_addr: "xid-svc.{CUSTOM_NAMESPACE}.svc.cluster.local:50051"',
            ess_cm,
        )
        self.assertIn(
            "ess_dashboard_service_addr: "
            f'"dashboard-service.{CUSTOM_NAMESPACE}.svc.cluster.local:50051"',
            ess_cm,
        )
        self.assertIsNone(HARDCODED_XMC_DNS_RE.search(ess_cm))

        actuator_cm = render_template(
            "templates/actuator/configmap.yaml",
            {},
            namespace=CUSTOM_NAMESPACE,
        )
        self.assertIn(f'components_namespace: "{CUSTOM_NAMESPACE}"', actuator_cm)

        dashboard_cm = render_template(
            "templates/dashboard-service/configmap.yaml",
            {"dashboardServiceDeployment.enabled": "true"},
            namespace=CUSTOM_NAMESPACE,
        )
        self.assertIn(f'components_namespace: "{CUSTOM_NAMESPACE}"', dashboard_cm)

    def test_full_chart_render_custom_namespace_has_no_hardcoded_xmc_leaks(self) -> None:
        """Rendering all conditional chart branches in a custom namespace leaks zero xmc refs."""
        for scenario, values in CONDITIONAL_RENDER_MATRIX:
            with self.subTest(scenario=scenario):
                manifests = render_chart(values, namespace=CUSTOM_NAMESPACE)
                self.assertIsNone(
                    HARDCODED_XMC_NAMESPACE_RE.search(manifests),
                    f"Scenario {scenario!r} leaked hardcoded `namespace: xmc`",
                )
                self.assertIsNone(
                    HARDCODED_XMC_DNS_RE.search(manifests),
                    f"Scenario {scenario!r} leaked hardcoded `.xmc.svc` DNS reference",
                )

    def test_xmc_namespace_backward_compatibility(self) -> None:
        """Rendering with --namespace xmc keeps identical xmc namespaces and service DNS names."""
        for template in NAMESPACE_SCOPED_TEMPLATES:
            with self.subTest(template=template):
                manifest = render_template(template, {}, namespace=DEFAULT_XMC_NAMESPACE)
                self.assertIn(f"namespace: {DEFAULT_XMC_NAMESPACE}", manifest)

        ess_cm = render_template(
            "templates/ess/configmap.yaml",
            {"dashboardServiceDeployment.enabled": "true"},
            namespace=DEFAULT_XMC_NAMESPACE,
        )
        self.assertIn('ess_xid_service_addr: "xid-svc.xmc.svc.cluster.local:50051"', ess_cm)
        self.assertIn(
            'ess_dashboard_service_addr: "dashboard-service.xmc.svc.cluster.local:50051"',
            ess_cm,
        )

        actuator_cm = render_template(
            "templates/actuator/configmap.yaml",
            {},
            namespace=DEFAULT_XMC_NAMESPACE,
        )
        self.assertIn('components_namespace: "xmc"', actuator_cm)


if __name__ == "__main__":
    unittest.main()
