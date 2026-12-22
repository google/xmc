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
"""Shared Experiment State Server client helpers for `xmc` CLI subcommands."""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Callable, Sequence
from typing import Any, TextIO

from xm_cloud.cli import arg_parsing, terminal_text

_MAX_INT64 = (1 << 63) - 1
_MAX_INT64_DIGITS = len(str(_MAX_INT64))
_MAX_TIMEOUT_SECONDS = 86_400.0


def validate_experiment_id(raw: str) -> str:
    """Validates a canonical positive ASCII int64 experiment ID.

    Args:
        raw: Raw experiment ID argument from the command line.

    Returns:
        The validated experiment ID string.

    Raises:
        argparse.ArgumentTypeError: If ``raw`` is empty, non-numeric, has
            leading zeros, or exceeds signed int64 bounds.
    """
    if (
        not raw
        or len(raw) > _MAX_INT64_DIGITS
        or not raw.isascii()
        or not raw.isdigit()
        or raw.startswith("0")
    ):
        raise argparse.ArgumentTypeError(f"experiment_id must be a positive integer (got {raw!r}).")
    if int(raw) > _MAX_INT64:
        raise argparse.ArgumentTypeError(f"experiment_id must be <= {_MAX_INT64} (got {raw!r}).")
    return raw


def validate_timeout(raw: str) -> float:
    """Validates a finite positive RPC timeout in seconds (up to 24 hours).

    Args:
        raw: Raw ``--timeout`` argument value.

    Returns:
        Parsed timeout in seconds.

    Raises:
        argparse.ArgumentTypeError: If ``raw`` is not a finite positive float
            within ``(0, 86400]``.
    """
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"--timeout must be a finite positive number (got {raw!r})."
        ) from exc
    if not math.isfinite(value) or value <= 0 or value > _MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(
            f"--timeout must be between 0 and {_MAX_TIMEOUT_SECONDS:g} seconds (got {raw!r})."
        )
    return value


def load_experiment_state_api() -> Any:
    """Lazily loads and returns the process-cached Experiment State Server client.

    Returns:
        The process-cached ``ExperimentStateGRpcApi`` instance.
    """
    from xmanager_cloud.experiment_state_server import experiment_state_api

    return experiment_state_api.get_experiment_state_api()


def load_experiment_api_pb2() -> Any:
    """Lazily imports and returns the compiled experiment ``api_pb2`` module.

    Returns:
        The ``xmanager_cloud.experiment_state_server.proto.api_pb2`` module.
    """
    from xmanager_cloud.experiment_state_server.proto import api_pb2

    return api_pb2


def is_grpc_error(exc: BaseException) -> bool:
    """Reports whether ``exc`` is a gRPC RPC or timeout error without eager grpc import.

    Args:
        exc: Exception instance to inspect.

    Returns:
        ``True`` if ``exc`` is a ``grpc.RpcError``, ``grpc.FutureTimeoutError``,
        or an object exposing callable ``code()`` and ``details()`` methods.
    """
    grpc_module = sys.modules.get("grpc")
    if grpc_module is not None:
        for attr in ("RpcError", "FutureTimeoutError"):
            err_type = getattr(grpc_module, attr, None)
            if isinstance(err_type, type) and isinstance(exc, err_type):
                return True
    return callable(getattr(exc, "code", None)) and callable(getattr(exc, "details", None))


def _sanitize_single_line(text: str) -> str:
    """Escapes non-printable characters and newlines into a single safe line."""
    escaped = terminal_text.escape_nonprintable(text)
    return escaped.replace("\n", "\\n")


def format_cli_error(exc: BaseException) -> str:
    """Formats an exception or gRPC error into a single-line safe CLI message.

    Args:
        exc: Exception raised by client setup or an RPC call.

    Returns:
        Single-line sanitized error text suitable for stderr.
    """
    code_fn = getattr(exc, "code", None)
    details_fn = getattr(exc, "details", None)
    if callable(code_fn) and callable(details_fn):
        try:
            code_obj = code_fn()
            code_name = getattr(code_obj, "name", str(code_obj))
            details = details_fn()
            if details:
                return _sanitize_single_line(f"{code_name}: {details}")
            return _sanitize_single_line(str(code_name))
        except Exception:
            return _sanitize_single_line(str(exc) or type(exc).__name__)
    return _sanitize_single_line(str(exc) or type(exc).__name__)


def run_batch_work_unit_action(
    *,
    prog: str,
    description: str,
    verb_present: str,
    rpc_method_name: str,
    request_type_name: str,
    argv: Sequence[str],
    out: TextIO | None = None,
    err: TextIO | None = None,
    api_factory: Callable[[], Any] = load_experiment_state_api,
    pb2_factory: Callable[[], Any] = load_experiment_api_pb2,
) -> int:
    """Runs a single-experiment batch work-unit action (`stop` or `restart`).

    Args:
        prog: Program name for usage text (e.g. ``"xmc stop"``).
        description: One-line parser description.
        verb_present: Present-participle verb for progress output (e.g. ``"Stopping"``).
        rpc_method_name: Method name on ``ExperimentStateGRpcApi``.
        request_type_name: Protobuf request class name on ``api_pb2``.
        argv: Arguments after the subcommand name.
        out: Standard output stream. Defaults to ``sys.stdout``.
        err: Standard error stream. Defaults to ``sys.stderr``.
        api_factory: Callable returning an ``ExperimentStateGRpcApi`` client.
        pb2_factory: Callable returning the compiled ``api_pb2`` module.

    Returns:
        0 on success, 2 on usage error, or 1 on client/RPC failure.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = argparse.ArgumentParser(prog=prog, description=description)
    parser.add_argument(
        "experiment_id",
        type=validate_experiment_id,
        help="positive integer ID of the experiment",
    )
    parser.add_argument(
        "--timeout",
        type=validate_timeout,
        default=None,
        help="optional gRPC deadline in seconds (up to 86400)",
    )
    args = arg_parsing.parse_args(parser, argv, out, err)
    if isinstance(args, int):
        return args
    terminal_text.write(out, f"{verb_present} experiment {args.experiment_id}.\n")
    out.flush()
    try:
        api = api_factory()
        request_cls = getattr(pb2_factory(), request_type_name)
        request = request_cls(parent=f"experiments/{args.experiment_id}")
        getattr(api, rpc_method_name)(request, timeout=args.timeout)
    except Exception as exc:
        if not (
            is_grpc_error(exc) or isinstance(exc, (ImportError, ValueError, RuntimeError, OSError))
        ):
            raise
        terminal_text.write(err, f"{prog}: error: {format_cli_error(exc)}\n")
        return 1
    return 0
