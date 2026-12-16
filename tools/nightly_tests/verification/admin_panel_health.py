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

"""Pure health-component validation logic for Admin Panel UI verification."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping

EXPECTED_CORE_COMPONENTS: tuple[str, ...] = (
    "ESS",
    "XID",
    "Actuator",
    "Reconciler",
    "Redis",
)
EXPECTED_DB_COMPONENT_PAIRS: tuple[tuple[str, str], ...] = (
    ("Spanner ESS", "Spanner XID"),
    ("Postgres ESS", "Postgres XID"),
)
VALID_OVERALL_BADGES: tuple[str, ...] = ("HEALTHY",)
VALID_COMPONENT_STATUSES: tuple[str, ...] = ("Running", "Online", "Connected")
DEFAULT_HEALTH_RETRY_TIMEOUT_SEC: float = 60.0
DEFAULT_HEALTH_RETRY_INTERVAL_SEC: float = 5.0


def validate_expected_components(statuses: Mapping[str, str]) -> None:
    """Validates required core and database-backend health components are present.

    Args:
        statuses: Mapping of rendered Admin Panel component name to status label.

    Raises:
        ValueError: If any core component is missing or no complete database
            backend pair (Spanner or Postgres) is present.
    """
    if missing_core := [c for c in EXPECTED_CORE_COMPONENTS if c not in statuses]:
        raise ValueError(f"Missing expected health components {missing_core} in {dict(statuses)}")
    if not any(all(c in statuses for c in pair) for pair in EXPECTED_DB_COMPONENT_PAIRS):
        raise ValueError(
            "Missing expected database health component pair "
            f"(one of {EXPECTED_DB_COMPONENT_PAIRS}) in {dict(statuses)}"
        )


def validate_health_snapshot(overall_badge: str, statuses: Mapping[str, str]) -> None:
    """Validates overall badge, required components, and every rendered component status.

    Args:
        overall_badge: Overall health badge text (must be ``HEALTHY``).
        statuses: Mapping of rendered Admin Panel component name to status label.

    Raises:
        ValueError: If required components are missing, any component status is not
            healthy, or the overall badge is not in ``VALID_OVERALL_BADGES``.
    """
    validate_expected_components(statuses)
    if bad := {k: v for k, v in statuses.items() if v not in VALID_COMPONENT_STATUSES}:
        raise ValueError(f"Unexpected component health status labels: {bad}")
    if overall_badge not in VALID_OVERALL_BADGES:
        raise ValueError(
            f"Expected overall health badge in {VALID_OVERALL_BADGES}, got '{overall_badge}'."
        )


def wait_for_healthy_snapshot(
    read_snapshot: Callable[[], tuple[str, dict[str, str]]],
    refresh: Callable[[], None],
    *,
    timeout_sec: float = DEFAULT_HEALTH_RETRY_TIMEOUT_SEC,
    poll_interval_sec: float = DEFAULT_HEALTH_RETRY_INTERVAL_SEC,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, dict[str, str]]:
    """Polls and refreshes Admin Panel health until healthy or timeout_sec elapses.

    Always invokes ``refresh`` at least once so the Refresh button flow is exercised even when
    the initial snapshot is already healthy. Retries transient non-healthy snapshots (such as
    stale health caches or brief pod restarts) by clicking Refresh until ``timeout_sec`` elapses.

    Args:
        read_snapshot: Returns ``(overall_badge, component_statuses)`` from the current page.
        refresh: Triggers a health refresh and waits for the refreshed view to settle.
        timeout_sec: Maximum seconds to wait for a healthy snapshot before failing.
        poll_interval_sec: Delay between consecutive retry refreshes after the first refresh.
        clock: Monotonic clock callable for deadline tracking.
        sleep: Sleep callable used between retry attempts.

    Returns:
        A validated ``(overall_badge, component_statuses)`` tuple after at least one refresh.

    Raises:
        ValueError: If ``timeout_sec < 0``, ``poll_interval_sec <= 0``, or health
            validation still fails once ``timeout_sec`` has elapsed.
    """
    if timeout_sec < 0:
        raise ValueError(f"timeout_sec must be >= 0, got {timeout_sec}")
    if poll_interval_sec <= 0:
        raise ValueError(f"poll_interval_sec must be > 0, got {poll_interval_sec}")
    deadline = clock() + timeout_sec
    refreshed = False
    while True:
        badge, statuses = read_snapshot()
        try:
            validate_health_snapshot(badge, statuses)
        except ValueError as exc:
            remaining = deadline - clock()
            if refreshed and remaining <= 0:
                raise ValueError(
                    f"Admin Panel Services Health did not become healthy within "
                    f"{timeout_sec:.0f}s: {exc}"
                ) from exc
            if refreshed:
                sleep(min(poll_interval_sec, remaining))
            refresh()
            refreshed = True
            continue

        if refreshed:
            return badge, statuses
        refresh()
        refreshed = True
