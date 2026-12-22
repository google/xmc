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

"""Hermetic unit tests for metrics addon Helm values files (ClickHouse & Redpanda)."""

import unittest
from pathlib import Path

from chart_test_lib import find_repo_file

ADDON_VALUES_CONTRACTS: tuple[tuple[str, str, str], ...] = (
    (
        "clickhouse",
        "deploy/addons/metrics/clickhouse/values.yaml",
        r"(?m)^persistence:\s*\n(?:[ \t]+[^\n]+\n)*?[ \t]+enabled:\s*true\s*$",
    ),
    (
        "redpanda",
        "deploy/addons/metrics/redpanda/values.yaml",
        r"(?m)^storage:\s*\n[ \t]+persistentVolume:\s*\n(?:[ \t]+[^\n]+\n)*?[ \t]+enabled:\s*true\s*$",
    ),
)


def _strip_yaml_comments(raw_text: str) -> str:
    """Returns non-empty YAML lines with inline '#' comments removed."""
    return "\n".join(
        line.split("#", 1)[0] for line in raw_text.splitlines() if line.split("#", 1)[0].strip()
    )


class MetricsAddonValuesTest(unittest.TestCase):
    """Verifies ClickHouse and Redpanda addon values remain portable across Kubernetes clusters."""

    def test_metrics_addon_values_do_not_hardcode_gke_storage_class(self) -> None:
        """Metrics addon values rely on the cluster default StorageClass and keep persistence enabled."""
        for name, rel_path, persistence_enabled_pattern in ADDON_VALUES_CONTRACTS:
            with self.subTest(name):
                raw_text = Path(find_repo_file(rel_path)).read_text(encoding="utf-8")
                active_lines = _strip_yaml_comments(raw_text)

                self.assertNotIn("standard-rwo", active_lines)
                self.assertNotRegex(active_lines, r"\bstorageClass(?:Name)?\s*:")
                self.assertRegex(active_lines, persistence_enabled_pattern)


if __name__ == "__main__":
    unittest.main()
