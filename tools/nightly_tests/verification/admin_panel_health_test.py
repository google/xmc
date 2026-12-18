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

"""Unit tests for admin_panel_health component validation."""

from __future__ import annotations

import unittest

from tools.nightly_tests.verification import admin_panel_health


class AdminPanelHealthValidationTest(unittest.TestCase):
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
        admin_panel_health.validate_expected_components(statuses)

    def test_accepts_postgres_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Postgres ESS": "Online", "Postgres XID": "Online"}
        admin_panel_health.validate_expected_components(statuses)

    def test_rejects_missing_core_component(self) -> None:
        statuses = {**self._base_statuses(), "Postgres ESS": "Online", "Postgres XID": "Online"}
        del statuses["Redis"]
        with self.assertRaisesRegex(ValueError, "Redis"):
            admin_panel_health.validate_expected_components(statuses)

    def test_rejects_missing_database_pair(self) -> None:
        with self.assertRaisesRegex(ValueError, "database health component pair"):
            admin_panel_health.validate_expected_components(self._base_statuses())

    def test_rejects_partial_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Postgres ESS": "Online"}
        with self.assertRaisesRegex(ValueError, "database health component pair"):
            admin_panel_health.validate_expected_components(statuses)

    def test_rejects_mismatched_database_pair(self) -> None:
        statuses = {**self._base_statuses(), "Spanner ESS": "Online", "Postgres XID": "Online"}
        with self.assertRaisesRegex(ValueError, "database health component pair"):
            admin_panel_health.validate_expected_components(statuses)

    def _healthy_statuses(self) -> dict[str, str]:
        return {
            **self._base_statuses(),
            "Spanner ESS": "Online",
            "Spanner XID": "Online",
            "clickhouse": "Connected",
            "ingestion-gateway": "Running",
        }

    def test_validate_health_snapshot_accepts_healthy_components(self) -> None:
        admin_panel_health.validate_health_snapshot("HEALTHY", self._healthy_statuses())

    def test_validate_health_snapshot_rejects_degraded_overall_badge(self) -> None:
        with self.assertRaisesRegex(ValueError, "Expected overall health badge"):
            admin_panel_health.validate_health_snapshot("DEGRADED", self._healthy_statuses())

    def test_validate_health_snapshot_rejects_degraded_component_status(self) -> None:
        statuses = {**self._healthy_statuses(), "clickhouse": "Degraded"}
        with self.assertRaisesRegex(ValueError, "clickhouse.*Degraded"):
            admin_panel_health.validate_health_snapshot("HEALTHY", statuses)

    def _run_wait(
        self,
        snapshots: list[tuple[str, dict[str, str]]],
        *,
        timeout_sec: float = 60.0,
        poll_interval_sec: float = 5.0,
        start_time: float = 0.0,
    ) -> tuple[str, dict[str, str], int, list[float]]:
        now, refreshes, sleeps = start_time, 0, []

        def refresh() -> None:
            nonlocal refreshes
            refreshes += 1

        def fake_sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        badge, statuses = admin_panel_health.wait_for_healthy_snapshot(
            lambda: snapshots.pop(0) if len(snapshots) > 1 else snapshots[0],
            refresh,
            timeout_sec=timeout_sec,
            poll_interval_sec=poll_interval_sec,
            clock=lambda: now,
            sleep=fake_sleep,
        )
        return badge, statuses, refreshes, sleeps

    def test_wait_for_healthy_snapshot_refreshes_once_when_already_healthy(self) -> None:
        healthy = self._healthy_statuses()
        badge, statuses, refreshes, sleeps = self._run_wait(
            [("HEALTHY", healthy), ("HEALTHY", healthy)]
        )
        self.assertEqual((badge, statuses, refreshes, sleeps), ("HEALTHY", healthy, 1, []))

    def test_wait_for_healthy_snapshot_recovers_after_stale_cache_refresh(self) -> None:
        degraded = {**self._healthy_statuses(), "clickhouse": "Degraded"}
        healthy = self._healthy_statuses()
        badge, statuses, refreshes, sleeps = self._run_wait(
            [("DEGRADED", degraded), ("HEALTHY", healthy)]
        )
        self.assertEqual((badge, statuses, refreshes, sleeps), ("HEALTHY", healthy, 1, []))

    def test_wait_for_healthy_snapshot_retries_transient_degradation_until_healthy(self) -> None:
        degraded = {**self._healthy_statuses(), "redpanda": "Degraded"}
        healthy = self._healthy_statuses()
        badge, statuses, refreshes, sleeps = self._run_wait(
            [("DEGRADED", degraded), ("DEGRADED", degraded), ("HEALTHY", healthy)], start_time=100.0
        )
        self.assertEqual((badge, statuses, refreshes, sleeps), ("HEALTHY", healthy, 2, [5.0]))

    def test_wait_for_healthy_snapshot_times_out_when_persistently_degraded(self) -> None:
        degraded = {**self._healthy_statuses(), "ingestion-gateway": "Degraded"}
        now, refreshes, sleeps = 0.0, 0, []

        def fake_sleep(seconds: float) -> None:
            nonlocal now
            sleeps.append(seconds)
            now += seconds

        def refresh() -> None:
            nonlocal refreshes
            refreshes += 1

        with self.assertRaisesRegex(
            ValueError, "did not become healthy within 12s.*ingestion-gateway.*Degraded"
        ):
            admin_panel_health.wait_for_healthy_snapshot(
                lambda: ("DEGRADED", degraded),
                refresh,
                timeout_sec=12.0,
                poll_interval_sec=5.0,
                clock=lambda: now,
                sleep=fake_sleep,
            )
        self.assertEqual((sleeps, refreshes), ([5.0, 5.0, 2.0], 4))

    def test_wait_for_healthy_snapshot_rejects_invalid_timing_arguments(self) -> None:
        healthy = self._healthy_statuses()
        for timeout_sec, poll_interval_sec, pattern in (
            (-1.0, 5.0, "timeout_sec must be >= 0"),
            (10.0, 0.0, "poll_interval_sec must be > 0"),
            (10.0, -2.0, "poll_interval_sec must be > 0"),
        ):
            with self.subTest(timeout_sec=timeout_sec, poll_interval_sec=poll_interval_sec):
                with self.assertRaisesRegex(ValueError, pattern):
                    admin_panel_health.wait_for_healthy_snapshot(
                        lambda: ("HEALTHY", healthy),
                        lambda: None,
                        timeout_sec=timeout_sec,
                        poll_interval_sec=poll_interval_sec,
                    )


if __name__ == "__main__":
    unittest.main()
