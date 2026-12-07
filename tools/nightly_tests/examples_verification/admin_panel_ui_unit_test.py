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

"""Unit tests for admin_panel_ui_test component validation."""

from __future__ import annotations

import unittest

from tools.nightly_tests.examples_verification import admin_panel_ui_test


class AdminPanelComponentValidationTest(unittest.TestCase):
    """Tests required health component checks across database backends."""

    def _base_statuses(self) -> dict[str, str]:
        return {
            "ESS": "Running",
            "XID": "Running",
            "Actuator": "Running",
            "Reconciler": "Running",
            "Redis": "Online",
        }

    def test_accepts_spanner_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Spanner ESS": "Online", "Spanner XID": "Online"}
        admin_panel_ui_test._validate_expected_components(statuses)

    def test_accepts_postgres_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Postgres ESS": "Online", "Postgres XID": "Online"}
        admin_panel_ui_test._validate_expected_components(statuses)

    def test_rejects_missing_core_component(self) -> None:
        statuses = {**self._base_statuses(), "Postgres ESS": "Online", "Postgres XID": "Online"}
        del statuses["Redis"]
        with self.assertRaisesRegex(admin_panel_ui_test.UIError, "Redis"):
            admin_panel_ui_test._validate_expected_components(statuses)

    def test_rejects_missing_database_pair(self) -> None:
        with self.assertRaisesRegex(admin_panel_ui_test.UIError, "database health component pair"):
            admin_panel_ui_test._validate_expected_components(self._base_statuses())

    def test_rejects_partial_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Postgres ESS": "Online"}
        with self.assertRaisesRegex(admin_panel_ui_test.UIError, "database health component pair"):
            admin_panel_ui_test._validate_expected_components(statuses)

    def test_rejects_mismatched_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Spanner ESS": "Online", "Postgres XID": "Online"}
        with self.assertRaisesRegex(admin_panel_ui_test.UIError, "database health component pair"):
            admin_panel_ui_test._validate_expected_components(statuses)


if __name__ == "__main__":
    unittest.main()
