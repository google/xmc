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

"""Checks IS_NON_PROD_AUTH rendering in xmc-bridge-config."""

import unittest

from chart_test_lib import render_template, require_helm

_CONFIGMAP = "templates/components/configmap.yaml"


class BridgeNonProdOidcTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        require_helm()

    def test_production_omits_is_non_prod_auth(self) -> None:
        manifest = render_template(_CONFIGMAP, {})
        self.assertNotIn("IS_NON_PROD_AUTH", manifest)

    def test_is_non_prod_auth_without_dev_environment_omits_flag(self) -> None:
        manifest = render_template(
            _CONFIGMAP,
            {
                "isDevEnvironment": "false",
                "auth.isNonProdAuth": "true",
            },
        )
        self.assertNotIn("IS_NON_PROD_AUTH", manifest)

    def test_dev_environment_with_is_non_prod_auth_emits_flag(self) -> None:
        manifest = render_template(
            _CONFIGMAP,
            {
                "isDevEnvironment": "true",
                "auth.isNonProdAuth": "true",
            },
        )
        self.assertIn('IS_NON_PROD_AUTH: "true"', manifest)


if __name__ == "__main__":
    unittest.main()
