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

"""Helm template tests for BYO TLS, external validator secrets, and zero-cert-manager gating."""

import re
import unittest

from chart_test_lib import render_chart, render_template, require_helm

ESS_DEPLOYMENT = "templates/ess/deployment.yaml"
ACTUATOR_DEPLOYMENT = "templates/actuator/deployment.yaml"
GATEWAY_TEMPLATE = "templates/ess/gateway.yaml"
BOOTSTRAP_TLS_TEMPLATE = "templates/ess/bootstrap-tls.yaml"
ESS_GRPC_CERT_TEMPLATE = "templates/certs/ess-grpc-cert.yaml"
GTS_ISSUER_TEMPLATE = "templates/certs/gts-issuer.yaml"
GTS_EAB_SECRET_TEMPLATE = "templates/certs/gts-eab-secret.yaml"
LETSENCRYPT_ISSUER_TEMPLATE = "templates/certs/letsencrypt-issuer.yaml"
ISSUER_TEMPLATE = "templates/certs/issuer.yaml"
VALIDATOR_CERT_TEMPLATE = "templates/certs/validator-cert.yaml"

GATEWAY_CERT_VALIDATED_TEMPLATES: tuple[str, ...] = (
    ESS_GRPC_CERT_TEMPLATE,
    GTS_ISSUER_TEMPLATE,
    GTS_EAB_SECRET_TEMPLATE,
    LETSENCRYPT_ISSUER_TEMPLATE,
    ISSUER_TEMPLATE,
    BOOTSTRAP_TLS_TEMPLATE,
    GATEWAY_TEMPLATE,
)

CERT_MANAGER_API = "apiVersion: cert-manager.io/v1"
INVALID_CERTS_TYPE_ERROR = "invalid certs.type"
VALIDATOR_SECRET_RE = re.compile(r'secretName:[ \t]*"([^"]+)"')
CERT_REF_NAME_RE = re.compile(
    r'(?m)^[ \t]*-[ \t]+name:[ \t]*"?([^\s"]+)"?[ \t]*\r?\n[ \t]*kind:[ \t]*Secret\b'
)


def _extract_validator_secret(manifest: str, volume_name: str) -> str:
    """Returns the mounted Secret name for the given validator volume in a Deployment manifest."""
    lines = manifest.splitlines()
    for index, line in enumerate(lines):
        if line.strip() == f"- name: {volume_name}":
            snippet = "\n".join(lines[index : index + 6])
            match = VALIDATOR_SECRET_RE.search(snippet)
            if match is not None:
                return match.group(1)
    raise AssertionError(f"Volume {volume_name!r} secretName not found in manifest")


def _extract_gateway_cert_refs(gateway_manifest: str) -> list[str]:
    """Returns all Secret names listed under Gateway spec.listeners[].tls.certificateRefs."""
    return CERT_REF_NAME_RE.findall(gateway_manifest)


class CertsConfigTest(unittest.TestCase):
    """Verifies Gateway TLS gating, external validator secrets, and zero-cert-manager modes."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def _assert_validator_secret_mounted(
        self, values: dict[str, str], expected_secret: str
    ) -> None:
        """Asserts both ess and actuator mount the expected validator Secret without checksums."""
        ess = render_template(ESS_DEPLOYMENT, values)
        actuator = render_template(ACTUATOR_DEPLOYMENT, values)
        self.assertEqual(
            _extract_validator_secret(ess, "validation-private-key-volume"),
            expected_secret,
        )
        self.assertEqual(
            _extract_validator_secret(actuator, "validation-public-key-volume"),
            expected_secret,
        )
        self.assertNotIn("checksum/validation", ess)
        self.assertNotIn("checksum/validation", actuator)

    def test_default_gts_mode_zero_regression(self) -> None:
        """Default values render GTS cert-manager resources, bootstrap TLS, and validator-ca."""
        manifests = render_chart({})
        self.assertIn("name: gts-prod-issuer", manifests)
        self.assertIn("name: gts-eab-secret", manifests)
        self.assertIn("name: experiment-state-server-cert", manifests)
        self.assertIn('name: "gts-prod-issuer"', manifests)
        self.assertIn("name: xmc-bootstrap-tls", manifests)
        self.assertIn("name: validator-ca", manifests)
        self.assertIn("name: self-signed-issuer", manifests)
        self.assertNotIn("name: letsencrypt-prod-issuer", manifests)

        gateway = render_template(GATEWAY_TEMPLATE, {})
        self.assertEqual(
            _extract_gateway_cert_refs(gateway),
            ["xmc-grpc-tls", "xmc-bootstrap-tls"],
        )
        self._assert_validator_secret_mounted({}, "validation-secret")

    def test_letsencrypt_and_self_signed_modes_zero_regression(self) -> None:
        """letsencrypt and self-signed modes preserve their issuers and bootstrap TLS refs."""
        le_manifests = render_chart({"certs.type": "letsencrypt"})
        self.assertIn("name: letsencrypt-prod-issuer", le_manifests)
        self.assertIn("name: experiment-state-server-cert", le_manifests)
        self.assertIn('name: "letsencrypt-prod-issuer"', le_manifests)
        self.assertIn("name: xmc-bootstrap-tls", le_manifests)
        self.assertIn("name: validator-ca", le_manifests)
        self.assertIn("name: self-signed-issuer", le_manifests)
        self.assertNotIn("name: gts-prod-issuer", le_manifests)
        self.assertNotIn("name: gts-eab-secret", le_manifests)

        ss_manifests = render_chart({"certs.type": "self-signed"})
        self.assertIn("name: experiment-state-server-cert", ss_manifests)
        self.assertIn('name: "self-signed-issuer"', ss_manifests)
        self.assertIn("name: xmc-bootstrap-tls", ss_manifests)
        self.assertIn("name: validator-ca", ss_manifests)
        self.assertIn("name: self-signed-issuer", ss_manifests)
        self.assertNotIn("name: gts-prod-issuer", ss_manifests)
        self.assertNotIn("name: gts-eab-secret", ss_manifests)
        self.assertNotIn("name: letsencrypt-prod-issuer", ss_manifests)

    def test_gateway_cert_map_suppresses_gateway_certs_and_bootstrap_tls(self) -> None:
        """Setting gateway.certMap omits all Gateway cert resources and xmc-bootstrap-tls."""
        for certs_type in ("gts", "letsencrypt", "self-signed", "existing", ""):
            with self.subTest(certs_type=certs_type):
                values = {
                    "gateway.certMap": "my-gke-cert-map",
                    "certs.type": certs_type,
                }
                manifests = render_chart(values)
                self.assertIn('networking.gke.io/certmap: "my-gke-cert-map"', manifests)
                self.assertNotIn("name: experiment-state-server-cert", manifests)
                self.assertNotIn("name: gts-prod-issuer", manifests)
                self.assertNotIn("name: gts-eab-secret", manifests)
                self.assertNotIn("name: letsencrypt-prod-issuer", manifests)
                self.assertNotIn("name: xmc-bootstrap-tls", manifests)
                self.assertIn("name: validator-ca", manifests)
                self.assertIn("name: self-signed-issuer", manifests)

    def test_zero_cert_manager_mode_a_gateway_disabled(self) -> None:
        """Mode (a): gateway.enabled=false + external validator emits zero cert-manager CRDs."""
        values = {
            "gateway.enabled": "false",
            "certs.validator.existingSecret": "my-val",
        }
        manifests = render_chart(values)
        self.assertNotIn(CERT_MANAGER_API, manifests)
        self.assertNotIn("name: gts-eab-secret", manifests)
        self.assertNotIn("name: xmc-bootstrap-tls", manifests)
        self.assertNotIn("kind: Gateway", manifests)
        self._assert_validator_secret_mounted(values, "my-val")

    def test_zero_cert_manager_mode_b_byo_existing_gateway_tls(self) -> None:
        """Mode (b): certs.type=existing + external validator emits zero cert-manager CRDs."""
        for label, extra, expected_cert_ref in (
            (
                "custom-secret-name",
                {"gateway.sslCertificateName": "byo-gateway-tls"},
                "byo-gateway-tls",
            ),
            ("default-secret-name", {}, "xmc-grpc-tls"),
        ):
            with self.subTest(case=label):
                values = {
                    "gateway.enabled": "true",
                    "certs.type": "existing",
                    "certs.validator.existingSecret": "my-val",
                    **extra,
                }
                manifests = render_chart(values)
                self.assertNotIn(CERT_MANAGER_API, manifests)
                self.assertNotIn("name: gts-eab-secret", manifests)
                self.assertNotIn("name: xmc-bootstrap-tls", manifests)

                gateway = render_template(GATEWAY_TEMPLATE, values)
                self.assertEqual(_extract_gateway_cert_refs(gateway), [expected_cert_ref])
                self._assert_validator_secret_mounted(values, "my-val")

    def test_validator_cert_template_show_only_gating(self) -> None:
        """validator-cert.yaml renders only when certs.validator.existingSecret is empty."""
        default_manifest = render_template(VALIDATOR_CERT_TEMPLATE, {})
        self.assertIn(CERT_MANAGER_API, default_manifest)
        self.assertIn("kind: Certificate", default_manifest)
        self.assertIn("name: validator-ca", default_manifest)
        self.assertIn("secretName: validation-secret", default_manifest)

        for secret_name in ("my-val", "validation-secret"):
            with self.subTest(existing_secret=secret_name):
                gated_manifest = render_template(
                    VALIDATOR_CERT_TEMPLATE,
                    {"certs.validator.existingSecret": secret_name},
                )
                self.assertNotIn(CERT_MANAGER_API, gated_manifest)
                self.assertNotIn("kind: Certificate", gated_manifest)
                self.assertNotIn("name: validator-ca", gated_manifest)

    def test_gateway_normalization_string_bool_and_whitespace(self) -> None:
        """Gateway, HTTPRoutes, and cert templates share normalized enabled/certMap/certName."""
        disabled_manifests = render_chart(
            {
                "certs.type": "invalid",
                "certs.validator.existingSecret": "my-val",
                "rodDeployment.enabled": "true",
                "dashboardServiceDeployment.enabled": "true",
                "healthServiceDeployment.enabled": "true",
            },
            string_values={"gateway.enabled": "false"},
        )
        self.assertNotIn("kind: Gateway", disabled_manifests)
        self.assertNotIn("kind: HTTPRoute", disabled_manifests)
        self.assertNotIn(CERT_MANAGER_API, disabled_manifests)
        self.assertNotIn("name: xmc-bootstrap-tls", disabled_manifests)

        ws_certmap_manifests = render_chart({}, string_values={"gateway.certMap": "   "})
        self.assertNotIn("networking.gke.io/certmap:", ws_certmap_manifests)
        self.assertIn("name: gts-prod-issuer", ws_certmap_manifests)
        self.assertIn("name: experiment-state-server-cert", ws_certmap_manifests)
        self.assertIn("name: xmc-bootstrap-tls", ws_certmap_manifests)
        ws_certmap_gw = render_template(
            GATEWAY_TEMPLATE, {}, string_values={"gateway.certMap": "   "}
        )
        self.assertNotIn("networking.gke.io/certmap:", ws_certmap_gw)
        self.assertEqual(
            _extract_gateway_cert_refs(ws_certmap_gw),
            ["xmc-grpc-tls", "xmc-bootstrap-tls"],
        )

        padded_certmap_gw = render_template(
            GATEWAY_TEMPLATE,
            {"certs.type": ""},
            string_values={"gateway.certMap": " my-gke-cert-map "},
        )
        self.assertIn('networking.gke.io/certmap: "my-gke-cert-map"', padded_certmap_gw)
        self.assertEqual(_extract_gateway_cert_refs(padded_certmap_gw), [])

        for label, raw_name, expected in (
            ("whitespace-defaults", "   ", "xmc-grpc-tls"),
            ("padded-trims", " byo-trimmed ", "byo-trimmed"),
        ):
            with self.subTest(ssl_cert_case=label):
                gw = render_template(
                    GATEWAY_TEMPLATE,
                    {"certs.type": "existing"},
                    string_values={"gateway.sslCertificateName": raw_name},
                )
                self.assertEqual(_extract_gateway_cert_refs(gw), [expected])
                cert = render_template(
                    ESS_GRPC_CERT_TEMPLATE,
                    {"certs.type": "gts"},
                    string_values={"gateway.sslCertificateName": raw_name},
                )
                self.assertIn(f'secretName: "{expected}"', cert)

    def test_external_validator_named_validation_secret_skips_cert_manager(self) -> None:
        """Setting certs.validator.existingSecret=validation-secret omits validator-ca and issuer."""
        values = {
            "certs.type": "existing",
            "certs.validator.existingSecret": "validation-secret",
        }
        manifests = render_chart(values)
        self.assertNotIn(CERT_MANAGER_API, manifests)
        self.assertNotIn("name: validator-ca", manifests)
        self.assertNotIn("name: self-signed-issuer", manifests)
        self._assert_validator_secret_mounted(values, "validation-secret")

    def test_self_signed_issuer_gating_with_external_validator(self) -> None:
        """self-signed-issuer renders only when needed by an active self-signed Gateway cert."""
        active = render_chart(
            {
                "gateway.enabled": "true",
                "certs.type": "self-signed",
                "certs.validator.existingSecret": "my-val",
            }
        )
        self.assertIn("name: self-signed-issuer", active)
        self.assertIn("name: experiment-state-server-cert", active)
        self.assertNotIn("name: validator-ca", active)

        for label, extra in (
            ("gateway-disabled", {"gateway.enabled": "false"}),
            ("certmap-set", {"gateway.certMap": "my-cert-map"}),
        ):
            with self.subTest(case=label):
                values = {
                    "certs.type": "self-signed",
                    "certs.validator.existingSecret": "my-val",
                    **extra,
                }
                manifests = render_chart(values)
                self.assertNotIn(CERT_MANAGER_API, manifests)
                self.assertNotIn("name: self-signed-issuer", manifests)

    def test_fail_closed_validation_rejects_invalid_or_empty_certs_type(self) -> None:
        """Invalid or empty certs.type fails both full renders and --show-only template renders."""
        for bad_type in ("", "   ", "typo", "custom", "GTS"):
            with self.subTest(bad_type=bad_type, scope="full"):
                with self.assertRaises(RuntimeError) as ctx:
                    render_chart({"certs.type": bad_type})
                self.assertIn(INVALID_CERTS_TYPE_ERROR, str(ctx.exception))

        for template in GATEWAY_CERT_VALIDATED_TEMPLATES:
            with self.subTest(template=template, scope="show-only"):
                with self.assertRaises(RuntimeError) as ctx:
                    render_template(template, {"certs.type": "invalid-mode"})
                self.assertIn(INVALID_CERTS_TYPE_ERROR, str(ctx.exception))

    def test_empty_certs_type_allowed_when_gateway_certs_inactive(self) -> None:
        """Clearing certs.type is allowed when gateway.enabled=false or gateway.certMap is set."""
        for label, values in (
            (
                "gateway-disabled",
                {
                    "gateway.enabled": "false",
                    "certs.type": "",
                    "certs.validator.existingSecret": "my-val",
                },
            ),
            (
                "certmap-set",
                {
                    "gateway.certMap": "my-cert-map",
                    "certs.type": "",
                    "certs.validator.existingSecret": "my-val",
                },
            ),
        ):
            with self.subTest(case=label):
                manifests = render_chart(values)
                self.assertNotIn(CERT_MANAGER_API, manifests)

    def test_nil_scalar_and_whitespace_safety(self) -> None:
        """Nil, non-map scalar, and whitespace overrides never panic and normalize cleanly."""
        for label, bad_certs in (
            ("certs-null", {"certs": "null"}),
            ("certs-bool", {"certs": "true"}),
            ("certs-string", {"certs": '"true"'}),
        ):
            with self.subTest(case=f"{label}-gateway-disabled"):
                manifests = render_chart({"gateway.enabled": "false", **bad_certs})
                self.assertIn("name: validator-ca", manifests)
                self.assertIn("name: self-signed-issuer", manifests)
                self.assertNotIn("name: gts-prod-issuer", manifests)
                self.assertNotIn("name: xmc-bootstrap-tls", manifests)
                self._assert_validator_secret_mounted(
                    {"gateway.enabled": "false", **bad_certs}, "validation-secret"
                )

            with self.subTest(case=f"{label}-gateway-enabled-fails-closed"):
                with self.assertRaises(RuntimeError) as ctx:
                    render_chart(bad_certs)
                self.assertIn(INVALID_CERTS_TYPE_ERROR, str(ctx.exception))

        for label, validator_override in (
            ("validator-null", {"certs.validator": "null"}),
            ("validator-scalar", {"certs.validator": '"true"'}),
            ("validator-whitespace", {"certs.validator.existingSecret": "   "}),
        ):
            with self.subTest(case=label):
                manifests = render_chart({"certs.type": "existing", **validator_override})
                self.assertIn("name: validator-ca", manifests)
                self.assertIn("name: self-signed-issuer", manifests)
                self._assert_validator_secret_mounted(
                    {"certs.type": "existing", **validator_override}, "validation-secret"
                )

        trimmed_values = {
            "certs.type": " existing ",
            "certs.validator.existingSecret": " my-val ",
        }
        trimmed_manifests = render_chart(trimmed_values)
        self.assertNotIn(CERT_MANAGER_API, trimmed_manifests)
        self.assertNotIn("name: xmc-bootstrap-tls", trimmed_manifests)
        self._assert_validator_secret_mounted(trimmed_values, "my-val")


if __name__ == "__main__":
    unittest.main()
