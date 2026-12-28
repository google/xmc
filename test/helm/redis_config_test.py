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

"""Helm template tests for Redis existingSecret, ACL username, and TLS/CA wiring."""

import re
import unittest

from chart_test_lib import render_chart, render_template, require_helm

REDIS_SECRET_TEMPLATE = "templates/ess/redis.yaml"
REDIS_DEPLOYMENTS: tuple[str, ...] = (
    "templates/ess/deployment.yaml",
    "templates/actuator/deployment.yaml",
    "templates/health-service/deployment.yaml",
)
REDIS_CA_MOUNT_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]+)- name: redis-ca\n"
    r"(?P=indent)  mountPath: /etc/redis-ca\n"
    r"(?P=indent)  readOnly: true$"
)
REDIS_CHECKSUM_RE = re.compile(r"^\s*checksum/redis-secret:\s*([0-9a-f]{64})$", re.MULTILINE)


def _redis_secret_checksum(manifest: str) -> str:
    """Extracts the checksum/redis-secret pod annotation SHA-256 digest."""
    match = REDIS_CHECKSUM_RE.search(manifest)
    if match is None:
        raise AssertionError("checksum/redis-secret annotation not found in rendered Deployment")
    return match.group(1)


class RedisConfigChartTest(unittest.TestCase):
    """Verifies Redis Secret and TLS configuration across core umbrella workloads."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_default_plaintext_parity_and_secret_checksum(self) -> None:
        """Defaults render Secret/redis-secret and wire plaintext REDIS_PASSWORD with checksum."""
        secret_manifest = render_template(REDIS_SECRET_TEMPLATE, {})
        self.assertIn("kind: Secret", secret_manifest)
        self.assertIn("name: redis-secret", secret_manifest)
        self.assertIn('redis-password: "YOUR_REDIS_PASSWORD"', secret_manifest)

        for template in REDIS_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, {})
                self.assertIn("name: REDIS_PASSWORD", manifest)
                self.assertIn('name: "redis-secret"', manifest)
                self.assertIn('key: "redis-password"', manifest)
                checksum_default = _redis_secret_checksum(manifest)

                rotated = render_template(template, {"redisPassword": "rotated-password"})
                self.assertNotEqual(checksum_default, _redis_secret_checksum(rotated))

                for omitted in (
                    "REDIS_USERNAME",
                    "REDIS_TLS_ENABLED",
                    "REDIS_TLS_CA_CERT_FILE",
                    "REDIS_TLS_SERVER_NAME",
                    "name: redis-ca",
                ):
                    self.assertNotIn(omitted, manifest)

    def test_existing_secret_skips_chart_secret_and_wires_workloads(self) -> None:
        """Setting redis.existingSecret skips ess/redis.yaml and omits checksum/redis-secret."""
        values = {
            "redis.existingSecret": "external-redis-creds",
            "redis.existingSecretPasswordKey": "auth-token",
            "redis.existingSecretUsernameKey": "acl-user",
        }
        full_chart = render_chart(values)
        self.assertNotIn("name: redis-secret", full_chart)

        for template in REDIS_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, values)
                self.assertIn('name: "external-redis-creds"', manifest)
                self.assertIn('key: "auth-token"', manifest)
                self.assertIn("name: REDIS_USERNAME", manifest)
                self.assertIn('key: "acl-user"', manifest)
                self.assertNotIn("checksum/redis-secret", manifest)

    def test_existing_secret_accepts_empty_redis_password_and_inline_username(self) -> None:
        """Explicitly clearing redisPassword and setting redis.username renders cleanly."""
        values = {
            "redisPassword": "",
            "redis.existingSecret": "eso-redis-secret",
            "redis.username": "xmc-service",
        }
        for template in REDIS_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, values)
                self.assertIn('name: "eso-redis-secret"', manifest)
                self.assertIn('key: "redis-password"', manifest)
                self.assertIn("name: REDIS_USERNAME", manifest)
                self.assertIn('value: "xmc-service"', manifest)
                self.assertNotIn("checksum/redis-secret", manifest)

    def test_tls_enabled_with_system_cas(self) -> None:
        """Enabling redis.tls emits REDIS_TLS_ENABLED without mounting a custom CA ConfigMap."""
        values = {"redis.tls.enabled": "true"}
        for template in REDIS_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, values)
                self.assertIn("name: REDIS_TLS_ENABLED", manifest)
                self.assertIn('value: "true"', manifest)
                self.assertNotIn("REDIS_TLS_CA_CERT_FILE", manifest)
                self.assertNotIn("REDIS_TLS_SERVER_NAME", manifest)
                self.assertNotIn("name: redis-ca", manifest)

    def test_tls_enabled_with_custom_ca_and_server_name(self) -> None:
        """Configuring caCertConfigMap and serverName wires env vars, volume, and mount."""
        values = {
            "redis.tls.enabled": "true",
            "redis.tls.caCertConfigMap": "memorystore-ca",
            "redis.tls.caCertKey": "server-ca.pem",
            "redis.tls.serverName": "redis.internal",
        }
        for template in REDIS_DEPLOYMENTS:
            with self.subTest(template=template):
                manifest = render_template(template, values)
                self.assertIn("name: REDIS_TLS_ENABLED", manifest)
                self.assertIn("name: REDIS_TLS_CA_CERT_FILE", manifest)
                self.assertIn('value: "/etc/redis-ca/ca.crt"', manifest)
                self.assertIn("name: REDIS_TLS_SERVER_NAME", manifest)
                self.assertIn('value: "redis.internal"', manifest)
                self.assertIn('name: "memorystore-ca"', manifest)
                self.assertIn('key: "server-ca.pem"', manifest)
                self.assertIn("path: ca.crt", manifest)
                self.assertRegex(manifest, REDIS_CA_MOUNT_RE)

    def test_nil_and_empty_values_are_safe(self) -> None:
        """Setting redis=null or redis.tls=null renders default plaintext manifests safely."""
        for values in ({"redis": "null"}, {"redis.tls": "null"}):
            with self.subTest(values=values):
                secret = render_template(REDIS_SECRET_TEMPLATE, values)
                self.assertIn("name: redis-secret", secret)
                for template in REDIS_DEPLOYMENTS:
                    manifest = render_template(template, values)
                    self.assertIn('name: "redis-secret"', manifest)
                    self.assertNotIn("REDIS_TLS_ENABLED", manifest)

    def test_fail_closed_validation(self) -> None:
        """Invalid Secret and TLS combinations fail Helm template rendering."""
        cases: tuple[tuple[str, dict[str, str], dict[str, str] | None, str], ...] = (
            (
                "existingSecret + password",
                {"redis.existingSecret": "s", "redisPassword": "pw"},
                None,
                "mutually exclusive",
            ),
            (
                "existingSecret + space password",
                {"redis.existingSecret": "s"},
                {"redisPassword": " "},
                "mutually exclusive",
            ),
            (
                "empty password key",
                {"redis.existingSecret": "s", "redis.existingSecretPasswordKey": ""},
                None,
                "existingSecretPasswordKey must be non-empty",
            ),
            (
                "usernameKey without existingSecret",
                {"redis.existingSecretUsernameKey": "u"},
                None,
                "existingSecretUsernameKey requires redis.existingSecret",
            ),
            (
                "usernameKey + redis.username",
                {
                    "redis.existingSecret": "s",
                    "redis.existingSecretUsernameKey": "u",
                    "redis.username": "a",
                },
                None,
                "existingSecretUsernameKey and redis.username are mutually exclusive",
            ),
            (
                "invalid tls.enabled string",
                {},
                {"redis.tls.enabled": "yes"},
                "invalid redis.tls.enabled",
            ),
            (
                "invalid tls.enabled int",
                {"redis.tls.enabled": "1"},
                None,
                "invalid redis.tls.enabled",
            ),
            (
                "caCertConfigMap when TLS off",
                {"redis.tls.caCertConfigMap": "ca"},
                None,
                "caCertConfigMap requires redis.tls.enabled to be true",
            ),
            (
                "serverName when TLS off",
                {"redis.tls.serverName": "redis.internal"},
                None,
                "serverName requires redis.tls.enabled to be true",
            ),
            (
                "empty caCertKey with caCertConfigMap",
                {
                    "redis.tls.enabled": "true",
                    "redis.tls.caCertConfigMap": "ca",
                    "redis.tls.caCertKey": "",
                },
                None,
                "caCertKey must be non-empty",
            ),
            (
                "non-map redis scalar",
                {"redis": "my-secret"},
                None,
                "invalid redis value: must be a map",
            ),
            (
                "non-map redis.tls bool",
                {"redis.tls": "true"},
                None,
                "invalid redis.tls value: must be a map",
            ),
            (
                "redisAddr URL with embedded credentials",
                {"redisAddr": "rediss://acluser:topsecret@redis.example.com:6380"},
                None,
                "invalid redisAddr: must be host:port",
            ),
        )

        for label, values, string_values, want_err in cases:
            for template in (REDIS_SECRET_TEMPLATE, *REDIS_DEPLOYMENTS):
                with self.subTest(case=label, template=template):
                    with self.assertRaises(RuntimeError) as ctx:
                        render_template(template, values, string_values=string_values)
                    err_msg = str(ctx.exception)
                    self.assertIn(want_err, err_msg)
                    self.assertNotIn("topsecret", err_msg.split("stderr:", 1)[-1])


if __name__ == "__main__":
    unittest.main()
