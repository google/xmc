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

"""Helm template tests for umbrella-chart imagePullSecrets and imagePullPolicy."""

import os
import re
import unittest

from chart_test_lib import (
    POSTGRES_REQUIRED_VALUES,
    find_repo_file,
    render_chart,
    render_template,
    require_helm,
)

ALL_WORKLOAD_CONTAINER_COUNTS: dict[str, int] = {
    "templates/actuator/deployment.yaml": 1,
    "templates/components/deployment.yaml": 1,
    "templates/dashboard-service/deployment.yaml": 1,
    "templates/ess/deployment.yaml": 1,
    "templates/ess/ui-deployment.yaml": 1,
    "templates/health-service/deployment.yaml": 1,
    "templates/log-monitor/deployment.yaml": 1,
    "templates/postgres/migrations-job.yaml": 2,
    "templates/reconciler/deployment.yaml": 1,
    "templates/rod/deployment.yaml": 1,
    "templates/xid/deployment.yaml": 1,
}

ALL_WORKLOADS_ENABLED_VALUES: dict[str, str] = {
    **POSTGRES_REQUIRED_VALUES,
    "dashboardServiceDeployment.enabled": "true",
}

POD_CREATING_KINDS = frozenset({"Deployment", "Job", "StatefulSet", "DaemonSet", "CronJob", "Pod"})
SOURCE_HEADER_RE = re.compile(r"^# Source: xmanager-cloud/(.+)$", re.MULTILINE)
KIND_LINE_RE = re.compile(r"^kind:\s*(\S+)\s*$", re.MULTILINE)
SANITIZER_PULL_POLICY_RE = re.compile(r'^imagePullPolicy:\s*["\']?Always["\']?\s*$', re.MULTILINE)
PULL_POLICY_LINE_RE = re.compile(r"^\s+imagePullPolicy:\s*(\S+)\s*$", re.MULTILINE)


def _split_workload_documents(manifests: str) -> dict[str, str]:
    """Extracts Pod-creating Kubernetes manifests keyed by chart-relative template path."""
    workloads: dict[str, str] = {}
    for doc in manifests.split("\n---\n"):
        source_match = SOURCE_HEADER_RE.search(doc)
        kind_match = KIND_LINE_RE.search(doc)
        if source_match is None or kind_match is None:
            continue
        if kind_match.group(1) in POD_CREATING_KINDS:
            workloads[source_match.group(1)] = doc
    return workloads


def _expected_pull_secrets_block(secret_names: tuple[str, ...]) -> str:
    """Formats the expected 6-space PodSpec imagePullSecrets YAML block."""
    items = "\n".join(f"      - name: {name}" for name in secret_names)
    return f"      imagePullSecrets:\n{items}"


class ImagePullConfigTest(unittest.TestCase):
    """Verifies imagePullSecrets and imagePullPolicy across all 11 umbrella-chart workloads."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def _assert_all_workloads(
        self,
        manifests: str,
        *,
        expected_policy: str,
        expected_secrets: tuple[str, ...] = (),
    ) -> None:
        """Asserts every Pod-creating workload has the expected pull policy and pull secrets."""
        workloads = _split_workload_documents(manifests)
        self.assertEqual(set(workloads), set(ALL_WORKLOAD_CONTAINER_COUNTS))

        secrets_block = _expected_pull_secrets_block(expected_secrets) if expected_secrets else ""
        for template_path, expected_containers in ALL_WORKLOAD_CONTAINER_COUNTS.items():
            doc = workloads[template_path]
            with self.subTest(template=template_path):
                policies = PULL_POLICY_LINE_RE.findall(doc)
                self.assertEqual(policies, [expected_policy] * expected_containers)
                self.assertNotIn(f'imagePullPolicy: "{expected_policy}"', doc)
                if expected_secrets:
                    self.assertIn(secrets_block, doc)
                else:
                    self.assertNotIn("imagePullSecrets", doc)

    def test_default_values_render_always_unquoted_and_omit_pull_secrets(self) -> None:
        """Default rendering uses unquoted imagePullPolicy: Always and omits imagePullSecrets."""
        manifests = render_chart(ALL_WORKLOADS_ENABLED_VALUES)
        self._assert_all_workloads(manifests, expected_policy="Always")

    def test_values_yaml_keeps_literal_top_level_always_for_sanitizers(self) -> None:
        """values.yaml retains literal imagePullPolicy: Always for ChartSanitizer and CI E2E."""
        values_path = find_repo_file(os.path.join("deploy", "helm", "values.yaml"))
        with open(values_path, encoding="utf-8") as handle:
            content = handle.read()
        self.assertRegex(content, SANITIZER_PULL_POLICY_RE)

    def test_single_and_multiple_image_pull_secrets_render_on_all_workloads(self) -> None:
        """Setting imagePullSecrets renders on all 11 PodSpecs, including postgres migrations."""
        cases = (
            ("single", '[{"name":"regcred"}]', ("regcred",)),
            ("multiple", '[{"name":"regcred"},{"name":"ghcr-creds"}]', ("regcred", "ghcr-creds")),
            ("trimmed", '[{"name":"  regcred  "}]', ("regcred",)),
        )
        for label, raw_json, expected in cases:
            with self.subTest(case=label):
                manifests = render_chart(
                    ALL_WORKLOADS_ENABLED_VALUES,
                    json_values={"imagePullSecrets": raw_json},
                )
                self._assert_all_workloads(
                    manifests,
                    expected_policy="Always",
                    expected_secrets=expected,
                )

    def test_image_pull_policy_overrides_update_all_containers(self) -> None:
        """Valid imagePullPolicy values (and trimmed variants) update all 12 containers."""
        cases = (
            ("IfNotPresent", "IfNotPresent"),
            ("Never", "Never"),
            ("  IfNotPresent  ", "IfNotPresent"),
        )
        for raw_policy, expected in cases:
            with self.subTest(policy=raw_policy):
                manifests = render_chart(
                    ALL_WORKLOADS_ENABLED_VALUES,
                    string_values={"imagePullPolicy": raw_policy},
                )
                self._assert_all_workloads(manifests, expected_policy=expected)

    def test_values_local_overlay_renders_if_not_present_directly(self) -> None:
        """Direct helm template with values-local.yaml renders IfNotPresent without sanitizer."""
        values_yaml = find_repo_file(os.path.join("deploy", "helm", "values.yaml"))
        values_local_yaml = find_repo_file(os.path.join("deploy", "helm", "values-local.yaml"))
        manifests = render_chart(
            {**ALL_WORKLOADS_ENABLED_VALUES, "logMonitorDeployment.enabled": "true"},
            values_files=(values_yaml, values_local_yaml),
        )
        self._assert_all_workloads(manifests, expected_policy="IfNotPresent")

    def test_nil_and_empty_values_fall_back_safely(self) -> None:
        """null/empty imagePullSecrets omit the key; null/empty imagePullPolicy defaults Always."""
        cases = (
            ("null-secrets", {"imagePullSecrets": "null"}),
            ("empty-secrets", {"imagePullSecrets": "[]"}),
            ("null-policy", {"imagePullPolicy": "null"}),
            ("empty-policy", {"imagePullPolicy": '""'}),
            ("whitespace-policy", {"imagePullPolicy": '"   "'}),
        )
        for label, json_overrides in cases:
            with self.subTest(case=label):
                manifests = render_chart(
                    ALL_WORKLOADS_ENABLED_VALUES,
                    json_values=json_overrides,
                )
                self._assert_all_workloads(manifests, expected_policy="Always")

    def test_invalid_image_pull_policy_fails_closed(self) -> None:
        """Non-enum or non-string imagePullPolicy values fail helm template rendering."""
        cases = (
            ("lowercase-always", '"always"'),
            ("lowercase-ifnotpresent", '"ifnotpresent"'),
            ("unknown-value", '"Invalid"'),
            ("integer", "123"),
            ("boolean", "true"),
            ("list", "[]"),
            ("map", "{}"),
        )
        for label, raw_json in cases:
            with self.subTest(case=label):
                with self.assertRaises(RuntimeError) as raised:
                    render_template(
                        "templates/actuator/deployment.yaml",
                        {},
                        json_values={"imagePullPolicy": raw_json},
                    )
                self.assertIn("invalid imagePullPolicy", str(raised.exception))

    def test_malformed_image_pull_secrets_fails_closed(self) -> None:
        """Non-list imagePullSecrets or malformed entries fail helm template rendering."""
        cases = (
            ("scalar-string", '"regcred"'),
            ("object-instead-of-list", '{"name":"regcred"}'),
            ("string-list-typo", '["regcred"]'),
            ("null-entry", "[null]"),
            ("empty-object", "[{}]"),
            ("wrong-key", '[{"secretName":"regcred"}]'),
            ("null-name", '[{"name":null}]'),
            ("non-string-name", '[{"name":123}]'),
            ("empty-name", '[{"name":""}]'),
            ("whitespace-name", '[{"name":"   "}]'),
            ("unsupported-extra-key", '[{"name":"regcred","namespace":"other"}]'),
        )
        for label, raw_json in cases:
            with self.subTest(case=label):
                with self.assertRaises(RuntimeError) as raised:
                    render_template(
                        "templates/postgres/migrations-job.yaml",
                        POSTGRES_REQUIRED_VALUES,
                        json_values={"imagePullSecrets": raw_json},
                    )
                self.assertIn("invalid imagePullSecrets", str(raised.exception))

    def test_bridge_default_image_pull_policy_alignment(self) -> None:
        """DEFAULT_IMAGE_PULL_POLICY forwards non-default imagePullPolicy unless explicitly overridden."""
        bridge_configmap = "templates/components/configmap.yaml"
        cases: tuple[tuple[str, dict[str, str], dict[str, str] | None, str], ...] = (
            ("default-always-emits-empty", {}, None, 'DEFAULT_IMAGE_PULL_POLICY: ""'),
            (
                "if-not-present-forwards-when-override-empty",
                {"imagePullPolicy": "IfNotPresent"},
                None,
                'DEFAULT_IMAGE_PULL_POLICY: "IfNotPresent"',
            ),
            (
                "never-forwards-when-override-empty",
                {"imagePullPolicy": "Never"},
                None,
                'DEFAULT_IMAGE_PULL_POLICY: "Never"',
            ),
            (
                "if-not-present-forwards-when-override-null",
                {"imagePullPolicy": "IfNotPresent"},
                {"componentsDeployment.defaultImagePullPolicy": "null"},
                'DEFAULT_IMAGE_PULL_POLICY: "IfNotPresent"',
            ),
            (
                "explicit-always-override-wins-over-top-level-if-not-present",
                {
                    "imagePullPolicy": "IfNotPresent",
                    "componentsDeployment.defaultImagePullPolicy": "Always",
                },
                None,
                'DEFAULT_IMAGE_PULL_POLICY: "Always"',
            ),
            (
                "explicit-never-override-wins-over-top-level-if-not-present",
                {
                    "imagePullPolicy": "IfNotPresent",
                    "componentsDeployment.defaultImagePullPolicy": "Never",
                },
                None,
                'DEFAULT_IMAGE_PULL_POLICY: "Never"',
            ),
        )
        for label, values, json_overrides, expected_line in cases:
            with self.subTest(case=label):
                manifest = render_template(bridge_configmap, values, json_values=json_overrides)
                self.assertIn(expected_line, manifest)

        values_yaml = find_repo_file(os.path.join("deploy", "helm", "values.yaml"))
        values_local_yaml = find_repo_file(os.path.join("deploy", "helm", "values-local.yaml"))
        local_manifest = render_template(
            bridge_configmap,
            {},
            values_files=(values_yaml, values_local_yaml),
        )
        self.assertIn('DEFAULT_IMAGE_PULL_POLICY: "IfNotPresent"', local_manifest)


if __name__ == "__main__":
    unittest.main()
