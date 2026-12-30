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

"""Measured HPO KinD E2E trial worker emitting deterministic objectives via the ``xmc`` SDK."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

OBJECTIVE_METRIC_NAME, FINAL_STEP, INTERMEDIATE_OFFSET = "loss", 2, 1.0
REPLICA_STEP_OFFSETS: dict[str, float] = {"0": -0.05, "1": 0.05}


def compute_objective(x: float, y: float) -> float:
    """Computes the deterministic, strictly positive objective fixture for ``(x, y)``."""
    return round((x - 0.3) ** 2 + (y + 0.5) ** 2 + 0.2, 6)


def replica_step_values(x: float, y: float, replica_id: str) -> list[tuple[int, float]]:
    """Returns ``(step, loss)`` pairs logged by ``replica_id`` for trial ``(x, y)``."""
    obj, delta = compute_objective(x, y), REPLICA_STEP_OFFSETS.get(replica_id, 0.0)
    return [(1, round(obj + INTERMEDIATE_OFFSET, 6)), (2, round(obj + delta, 6))]


def run_trial(x: float, y: float) -> None:
    """Logs fixture metrics through the real ``xmc`` SDK with ``log_all_replicas=True``."""
    import xmc

    client = xmc.Client(log_all_replicas=True)
    if client.disabled or client.is_silenced:
        gw = os.environ.get("XMC_GATEWAY_URL")
        raise RuntimeError(f"xmc SDK silenced/disabled (xid={client.xid!r}, gw={gw!r})")
    xmc.init(log_all_replicas=True)
    try:
        for step, value in replica_step_values(x, y, client.replica_id):
            xmc.log_metric(OBJECTIVE_METRIC_NAME, value, step=step)
    finally:
        xmc.shutdown()


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the measured HPO E2E trial worker."""
    p = argparse.ArgumentParser()
    p.add_argument("--x", type=float, required=True)
    p.add_argument("--y", type=float, required=True)
    args = p.parse_args(argv)
    run_trial(args.x, args.y)
    return 0


if __name__ == "__main__":
    sys.exit(main())
