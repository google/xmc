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

"""Covers the plumbing every chart suite depends on to report honest results."""

import os
import tempfile
import unittest
from unittest import mock

from chart_test_lib import (
    _resolve_chart_dir,
    find_chart_dir,
    find_repo_file,
    probe_settings,
    render_chart,
    render_template,
    require_helm,
    skip_unless_required,
)


class SkipUnlessRequiredTest(unittest.TestCase):
    """Covers the guard that stops a missing helm binary from silently greening a CI run."""

    def test_skips_when_prerequisites_are_optional(self) -> None:
        with mock.patch.dict(os.environ):
            os.environ.pop("XMC_REQUIRE_HELM", None)

            with self.assertRaises(unittest.SkipTest):
                skip_unless_required("helm binary not available")

    def test_raises_when_prerequisites_are_required(self) -> None:
        # A workflow may spell the flag as a YAML boolean, which reaches the process as "true", so
        # every common truthy spelling has to arm the guard rather than silently skip the suite.
        for value in ("1", "true", "TRUE", "yes", " True "):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"XMC_REQUIRE_HELM": value}):
                    with self.assertRaises(RuntimeError):
                        skip_unless_required("helm binary not available")

    def test_skips_when_the_flag_is_not_truthy(self) -> None:
        for value in ("", "0", "false", "no"):
            with self.subTest(value=value):
                with mock.patch.dict(os.environ, {"XMC_REQUIRE_HELM": value}):
                    with self.assertRaises(unittest.SkipTest):
                        skip_unless_required("helm binary not available")


class RenderTemplateTest(unittest.TestCase):
    """Covers chart discovery and the rendering wrapper the assertions are written against."""

    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_chart_dir_is_discoverable(self) -> None:
        self.assertTrue(os.path.isfile(os.path.join(find_chart_dir(), "Chart.yaml")))

    def test_repo_file_is_discoverable(self) -> None:
        """Suites that compare the chart against another file need to find that file too."""
        located = find_repo_file(os.path.join("deploy", "helm", "values.yaml"))

        self.assertTrue(os.path.isfile(located))

    def test_missing_repo_file_does_not_pass_silently(self) -> None:
        """A packaging error must fail whether or not the caller declared helm is required."""
        with self.assertRaises(FileNotFoundError):
            find_repo_file(os.path.join("deploy", "does-not-exist.yaml"))

    def test_render_returns_the_requested_manifest(self) -> None:
        manifest = render_template(
            "templates/dashboard-service/deployment.yaml",
            {"dashboardServiceDeployment.enabled": "true"},
        )

        self.assertIn("kind: Deployment", manifest)

    def test_render_passes_release_namespace_when_requested(self) -> None:
        manifest = render_template(
            "templates/components/rbac.yaml",
            {},
            namespace="custom-ns",
        )

        self.assertIn("xmc-bridge-cluster-identity-custom-ns", manifest)

    def test_render_chart_returns_every_manifest(self) -> None:
        """Suites whose subject is the set of rendered resources render without --show-only."""
        manifests = render_chart({"dashboardServiceDeployment.enabled": "true"})

        self.assertIn("templates/dashboard-service/deployment.yaml", manifests)
        self.assertIn("templates/ess/deployment.yaml", manifests)

    def test_render_chart_passes_release_namespace_when_requested(self) -> None:
        """render_chart forwards --namespace so multi-resource suites can test custom namespaces."""
        manifests = render_chart({}, namespace="custom-ns")

        self.assertIn("xmc-bridge-cluster-identity-custom-ns", manifests)

    def test_resolve_chart_dir_handles_default_relative_absolute_and_missing(self) -> None:
        """_resolve_chart_dir defaults to deploy/helm, preserves abs paths, and resolves relative."""
        default_dir = find_chart_dir()
        abs_dir = os.path.abspath(default_dir)
        self.assertEqual(_resolve_chart_dir(None), default_dir)
        self.assertEqual(_resolve_chart_dir(""), default_dir)
        self.assertEqual(_resolve_chart_dir(os.path.join("deploy", "helm")), default_dir)
        self.assertEqual(_resolve_chart_dir(abs_dir), abs_dir)
        with self.assertRaises(FileNotFoundError):
            _resolve_chart_dir(os.path.join("deploy", "does-not-exist"))

    def test_render_chart_supports_custom_chart_dir_and_release_name(self) -> None:
        """render_chart forwards custom chart_dir (relative or absolute) and release_name."""
        for chart_dir in (os.path.join("deploy", "helm"), os.path.abspath(find_chart_dir())):
            with self.subTest(chart_dir=chart_dir):
                manifests = render_chart(
                    {},
                    chart_dir=chart_dir,
                    release_name="custom-release",
                )
                self.assertIn("app.kubernetes.io/instance: custom-release", manifests)

    def test_render_chart_renders_a_non_default_chart_dir(self) -> None:
        """render_chart renders the chart at chart_dir rather than falling back to deploy/helm."""
        with tempfile.TemporaryDirectory() as chart_dir:
            with open(os.path.join(chart_dir, "Chart.yaml"), "w", encoding="utf-8") as chart:
                chart.write("apiVersion: v2\nname: probe\nversion: 0.0.1\n")
            os.mkdir(os.path.join(chart_dir, "templates"))
            template = os.path.join(chart_dir, "templates", "probe.yaml")
            with open(template, "w", encoding="utf-8") as probe:
                probe.write(
                    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n"
                    "  name: probe-{{ .Release.Name }}\n"
                )

            manifests = render_chart({}, chart_dir=chart_dir, release_name="custom-release")

        self.assertIn("name: probe-custom-release", manifests)
        self.assertNotIn("templates/ess/deployment.yaml", manifests)

    def test_render_surfaces_the_template_error(self) -> None:
        """A bare CalledProcessError hides the helm output that says what went wrong."""
        with self.assertRaises(RuntimeError) as raised:
            render_template("templates/does-not-exist.yaml", {})

        self.assertIn("templates/does-not-exist.yaml", str(raised.exception))

    def test_render_chart_forwards_string_values_as_strings(self) -> None:
        """string_values uses --set-string so boolean-like text stays a string type."""
        with tempfile.TemporaryDirectory() as chart_dir:
            with open(os.path.join(chart_dir, "Chart.yaml"), "w", encoding="utf-8") as chart:
                chart.write("apiVersion: v2\nname: probe-string\nversion: 0.1.0\n")
            template = os.path.join(chart_dir, "templates", "probe.yaml")
            os.makedirs(os.path.dirname(template))
            with open(template, "w", encoding="utf-8") as probe:
                probe.write(
                    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
                    "  kind: {{ kindOf .Values.flag }}\n  val: {{ .Values.flag | quote }}\n"
                )

            manifests = render_chart({}, chart_dir=chart_dir, string_values={"flag": "false"})

        self.assertIn("kind: string", manifests)
        self.assertIn('val: "false"', manifests)

    def test_render_chart_forwards_json_values_and_values_files(self) -> None:
        """json_values uses --set-json and values_files passes -f in order."""
        with tempfile.TemporaryDirectory() as chart_dir:
            with open(os.path.join(chart_dir, "Chart.yaml"), "w", encoding="utf-8") as chart:
                chart.write("apiVersion: v2\nname: probe-json\nversion: 0.1.0\n")
            template = os.path.join(chart_dir, "templates", "probe.yaml")
            os.makedirs(os.path.dirname(template))
            with open(template, "w", encoding="utf-8") as probe:
                probe.write(
                    "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: probe\ndata:\n"
                    "  fromFile: {{ .Values.fromFile | quote }}\n"
                    "  itemsKind: {{ kindOf .Values.items }}\n"
                    "  itemsLen: {{ len .Values.items | quote }}\n"
                )
            overlay_path = os.path.join(chart_dir, "overlay.yaml")
            with open(overlay_path, "w", encoding="utf-8") as overlay:
                overlay.write('fromFile: "overlay-val"\n')

            manifests = render_chart(
                {},
                chart_dir=chart_dir,
                json_values={"items": '[{"name":"a"}]'},
                values_files=(overlay_path,),
            )

        self.assertIn('fromFile: "overlay-val"', manifests)
        self.assertIn("itemsKind: slice", manifests)
        self.assertIn('itemsLen: "1"', manifests)


class ProbeSettingsTest(unittest.TestCase):
    """Covers the probe block parser shared by deployment probe suites."""

    def test_extracts_nested_and_flat_probe_settings(self) -> None:
        manifest = "\n".join(
            [
                "        readinessProbe:",
                "          httpGet:",
                "            path: /readyz",
                "            port: 8080",
                "          timeoutSeconds: 6",
                "          periodSeconds: 10",
                "        livenessProbe:",
                "          httpGet:",
                "            path: /healthz",
                "            port: 8080",
            ]
        )

        self.assertEqual(
            probe_settings(manifest, "readinessProbe"),
            {
                "path": "/readyz",
                "port": "8080",
                "timeoutSeconds": "6",
                "periodSeconds": "10",
            },
        )
        self.assertEqual(
            probe_settings(manifest, "livenessProbe"),
            {
                "path": "/healthz",
                "port": "8080",
            },
        )

    def test_ignores_blank_and_comment_lines_inside_probe_block(self) -> None:
        manifest = "\n".join(
            [
                "        readinessProbe:",
                "          httpGet:",
                "",
                "            path: /readyz",
                "    ",
                "            # Port comment at deeper indent",
                "            port: 8080",
                "# Unindented comment inside probe block",
                "          timeoutSeconds: 6",
                "        # Comment at sibling indent before next probe",
                "        livenessProbe:",
                "          httpGet:",
                "            path: /healthz",
                "            port: 8080",
            ]
        )

        self.assertEqual(
            probe_settings(manifest, "readinessProbe"),
            {
                "path": "/readyz",
                "port": "8080",
                "timeoutSeconds": "6",
            },
        )

    def test_raises_when_probe_is_missing(self) -> None:
        with self.assertRaises(AssertionError):
            probe_settings("kind: Deployment\n", "readinessProbe")


if __name__ == "__main__":
    unittest.main()
