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

from collections.abc import Mapping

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
