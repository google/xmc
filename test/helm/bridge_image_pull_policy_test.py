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

"""Checks DEFAULT_IMAGE_PULL_POLICY rendering in xmc-bridge-config."""

import unittest

from chart_test_lib import pod_config_checksum, render_template, require_helm

_CONFIGMAP = "templates/components/configmap.yaml"
_DEPLOYMENT = "templates/components/deployment.yaml"


class BridgeImagePullPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_default_omits_override(self) -> None:
        manifest = render_template(_CONFIGMAP, {})
        self.assertIn('DEFAULT_IMAGE_PULL_POLICY: ""', manifest)

    def test_explicit_override_renders_policy(self) -> None:
        manifest = render_template(
            _CONFIGMAP,
            {"componentsDeployment.defaultImagePullPolicy": "IfNotPresent"},
        )
        self.assertIn('DEFAULT_IMAGE_PULL_POLICY: "IfNotPresent"', manifest)

    def test_default_image_pull_policy_rotates_pod_checksum(self) -> None:
        baseline = pod_config_checksum(render_template(_DEPLOYMENT, {}))
        mutated = pod_config_checksum(
            render_template(
                _DEPLOYMENT,
                {"componentsDeployment.defaultImagePullPolicy": "IfNotPresent"},
            )
        )
        self.assertNotEqual(baseline, mutated)


if __name__ == "__main__":
    unittest.main()
