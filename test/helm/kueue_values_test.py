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

"""Hermetic unit tests for host cluster Kueue framework integration restrictions."""

import re
import unittest

from chart_test_lib import (
    BLUEPRINT_PATH,
    extract_module_block,
    find_repo_file,
)


def _read_repo_file(rel_path: str) -> str:
    with open(find_repo_file(rel_path), encoding="utf-8") as f:
        return f.read()


def _extract_frameworks(kueue_values: str) -> list[str]:
    """Extracts the list items under integrations.frameworks from kueue-values.yaml."""
    match = re.search(
        r"^    integrations:[ \t]*\n      frameworks:[ \t]*\n((?:      - [^\n]+\n)+)",
        kueue_values,
        re.MULTILINE,
    )
    if not match:
        raise AssertionError("Could not find integrations.frameworks list in kueue-values.yaml")
    items: list[str] = []
    for line in match.group(1).splitlines():
        raw = line.split("-", 1)[1].strip()
        if (raw.startswith('"') and raw.endswith('"')) or (
            raw.startswith("'") and raw.endswith("'")
        ):
            raw = raw[1:-1]
        items.append(raw)
    return items


class KueueValuesTest(unittest.TestCase):
    """Verifies install_kueue stages kueue-values.yaml with restricted frameworks."""

    def setUp(self) -> None:
        super().setUp()
        self.blueprint = _read_repo_file(BLUEPRINT_PATH)
        self.kueue_values = _read_repo_file("deploy/ctk_v2/kueue-values.yaml")

    def test_install_kueue_stages_kueue_values(self) -> None:
        """Verifies install_kueue in xmanager-cloud.yaml passes kueue-values.yaml."""
        kueue_block = extract_module_block(self.blueprint, "install_kueue")
        self.assertIn("chart_name: oci://registry.k8s.io/kueue/charts/kueue", kueue_block)
        self.assertIn("chart_version: 0.18.2", kueue_block)
        self.assertIn('$(ghpc_stage("./kueue-values.yaml"))', kueue_block)

    def test_kueue_values_restricts_frameworks_and_preserves_defaults(self) -> None:
        """Verifies integrations.frameworks is restricted while preserving Kueue defaults."""
        self.assertIn("managerConfig:\n  controllerManagerConfigYaml: |-", self.kueue_values)
        for required_section in (
            "apiVersion: config.kueue.x-k8s.io/v1beta2",
            "kind: Configuration",
            "health:",
            "metrics:",
            "webhook:",
            "leaderElection:",
            "controller:",
            "clientConnection:",
        ):
            self.assertIn(required_section, self.kueue_values)

        frameworks = _extract_frameworks(self.kueue_values)
        self.assertEqual(["batch/job", "jobset.x-k8s.io/jobset"], frameworks)


if __name__ == "__main__":
    unittest.main()
