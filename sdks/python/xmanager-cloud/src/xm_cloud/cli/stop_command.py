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
"""`xmc stop` subcommand implementation."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TextIO

from xm_cloud.cli import experiment_client


def run_stop(
    argv: Sequence[str],
    out: TextIO | None = None,
    err: TextIO | None = None,
    *,
    api_factory: Callable[[], Any] = experiment_client.load_experiment_state_api,
    pb2_factory: Callable[[], Any] = experiment_client.load_experiment_api_pb2,
) -> int:
    """Stops all work units of an XManager on Cloud experiment.

    Args:
        argv: Arguments after `stop`.
        out: Standard output stream. Defaults to `sys.stdout`.
        err: Standard error stream. Defaults to `sys.stderr`.
        api_factory: Callable returning an ``ExperimentStateGRpcApi`` client.
        pb2_factory: Callable returning the compiled ``api_pb2`` module.

    Returns:
        0 on success, 2 on usage error, or 1 on client/RPC failure.
    """
    return experiment_client.run_batch_work_unit_action(
        prog="xmc stop",
        description="Stop all work units of an XManager on Cloud experiment.",
        verb_present="Stopping",
        rpc_method_name="batch_stop_work_units",
        request_type_name="BatchStopWorkUnitsRequest",
        argv=argv,
        out=out,
        err=err,
        api_factory=api_factory,
        pb2_factory=pb2_factory,
    )
