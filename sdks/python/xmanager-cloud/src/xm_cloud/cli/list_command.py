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
"""`xmc list` subcommand implementation."""

from __future__ import annotations

import argparse
import datetime
import sys
from collections.abc import Callable, Sequence
from typing import Any, TextIO

from xm_cloud.cli import arg_parsing, experiment_client, terminal_text

_DEFAULT_PAGE_SIZE = 100
_MAX_INT32 = (1 << 31) - 1
_MAX_INT32_DIGITS = len(str(_MAX_INT32))
_MAX_LIST_PAGES = 1000
_DEFAULT_FAILED_WORK_UNIT_STATE = 11
_DEFAULT_ACTIVE_STATE_NAMES: dict[int, str] = {
    0: "ACTIVE_STATE_UNSPECIFIED",
    1: "ACTIVE",
    2: "INACTIVE",
}
_HEADERS = ("XID", "Title", "Author", "Creation Time", "Status", "Failed Work Units")


def _validate_page_size(raw: str) -> int:
    """Validates a positive int32 ``--page-size`` value."""
    if (
        not raw
        or len(raw) > _MAX_INT32_DIGITS
        or not raw.isascii()
        or not raw.isdigit()
        or raw.startswith("0")
    ):
        raise argparse.ArgumentTypeError(f"--page-size must be a positive integer (got {raw!r}).")
    value = int(raw)
    if value > _MAX_INT32:
        raise argparse.ArgumentTypeError(f"--page-size must be <= {_MAX_INT32} (got {raw!r}).")
    return value


def _validate_filter_query(raw: str) -> str:
    """Validates that ``--filter-query`` is valid UTF-8."""
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise argparse.ArgumentTypeError("--filter-query must be valid UTF-8.") from exc
    return raw


def _build_parser() -> argparse.ArgumentParser:
    """Returns the `xmc list` argument parser."""
    parser = argparse.ArgumentParser(
        prog="xmc list",
        description="List experiments from the configured XManager on Cloud deployment.",
    )
    parser.add_argument(
        "--strongly-consistent",
        "--strongly_consistent",
        action="store_true",
        help=(
            "use strongly consistent reads (higher latency) instead of eventually"
            " consistent search reads"
        ),
    )
    parser.add_argument(
        "--filter-query",
        "--filter_query",
        type=_validate_filter_query,
        default=None,
        help="AIP-160 filter expression to constrain listed experiments",
    )
    parser.add_argument(
        "--page-size",
        type=_validate_page_size,
        default=_DEFAULT_PAGE_SIZE,
        help=f"maximum number of experiments requested per RPC page (default {_DEFAULT_PAGE_SIZE})",
    )
    parser.add_argument(
        "--timeout",
        type=experiment_client.validate_timeout,
        default=None,
        help="optional per-page gRPC deadline in seconds",
    )
    return parser


def _load_status_pb2() -> Any:
    """Lazily imports ``status_pb2`` if compiled protos are installed, else ``None``."""
    try:
        from xmanager_cloud.experiment_state_server.proto import status_pb2
    except ImportError:
        return None
    return status_pb2


def _extract_xid(name: str) -> str:
    """Extracts the XID segment from ``experiments/{xid}`` (falling back to ``name``)."""
    prefix = "experiments/"
    if name.startswith(prefix) and len(name) > len(prefix) and "/" not in name[len(prefix) :]:
        return name[len(prefix) :]
    return name


def _format_creation_time(create_time: Any) -> str:
    """Formats a protobuf ``Timestamp`` (or datetime) in UTC, or ``""`` when unset."""
    if create_time is None:
        return ""
    if isinstance(create_time, datetime.datetime):
        try:
            dt = (
                create_time.astimezone(datetime.UTC)
                if create_time.tzinfo is not None
                else create_time.replace(tzinfo=datetime.UTC)
            )
        except (OverflowError, OSError, ValueError):
            return ""
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    seconds = getattr(create_time, "seconds", 0)
    nanos = getattr(create_time, "nanos", 0)
    if not seconds and not nanos:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(seconds, tz=datetime.UTC)
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def _format_active_state(active_state: int, status_pb2: Any) -> str:
    """Returns the enum name for ``ExperimentStatus.ActiveState``."""
    if status_pb2 is not None:
        try:
            return str(status_pb2.ExperimentStatus.ActiveState.Name(active_state))
        except ValueError:
            return f"UNKNOWN({active_state})"
    return _DEFAULT_ACTIVE_STATE_NAMES.get(active_state, f"UNKNOWN({active_state})")


def _failed_work_units_count(experiment: Any, failed_state: int) -> int:
    """Sums the FAILED work-unit count from ``experiment.status.child_state_counts``."""
    status = getattr(experiment, "status", None)
    if status is None:
        return 0
    return sum(
        int(state_count.count)
        for state_count in getattr(status, "child_state_counts", ())
        if state_count.state == failed_state
    )


def _sanitize_cell(value: str) -> str:
    """Escapes non-printable characters and newlines for single-line table cells."""
    return terminal_text.escape_nonprintable(value).replace("\n", "\\n")


def _format_table(experiments: Sequence[Any], status_pb2: Any) -> str:
    """Renders ``experiments`` as a sanitized, column-aligned plain-text table."""
    failed_state = (
        int(status_pb2.WorkUnitStatus.WorkUnitState.FAILED)
        if status_pb2 is not None
        else _DEFAULT_FAILED_WORK_UNIT_STATE
    )
    rows: list[tuple[str, ...]] = []
    for exp in experiments:
        status = getattr(exp, "status", None)
        active_state = int(getattr(status, "active_state", 0)) if status is not None else 0
        rows.append(
            (
                _sanitize_cell(_extract_xid(str(getattr(exp, "name", "")))),
                _sanitize_cell(str(getattr(exp, "title", ""))),
                _sanitize_cell(str(getattr(exp, "creator", ""))),
                _format_creation_time(getattr(exp, "create_time", None)),
                _format_active_state(active_state, status_pb2),
                str(_failed_work_units_count(exp, failed_state)),
            )
        )
    widths = [max(len(h), *(len(row[i]) for row in rows)) for i, h in enumerate(_HEADERS)]
    lines = [
        "  ".join(h.ljust(widths[i]) for i, h in enumerate(_HEADERS)).rstrip(),
        "  ".join("-" * w for w in widths),
        *(
            "  ".join(row[i].ljust(widths[i]) for i in range(len(_HEADERS))).rstrip()
            for row in rows
        ),
    ]
    return "\n".join(lines) + "\n"


def _fetch_all_experiments(
    *,
    api: Any,
    pb2_module: Any,
    strongly_consistent: bool,
    filter_query: str | None,
    page_size: int | None,
    timeout: float | None,
) -> list[Any]:
    """Fetches all pages of experiments up to ``_MAX_LIST_PAGES``."""
    rpc = api.list_experiments if strongly_consistent else api.search_experiments
    experiments: list[Any] = []
    page_token = ""
    seen_tokens: set[str] = set()
    for _ in range(_MAX_LIST_PAGES):
        req_kwargs: dict[str, Any] = {}
        if filter_query is not None:
            req_kwargs["filter"] = filter_query
        if page_size is not None:
            req_kwargs["page_size"] = page_size
        if page_token:
            req_kwargs["page_token"] = page_token
        response = rpc(pb2_module.ListExperimentsRequest(**req_kwargs), timeout=timeout)
        experiments.extend(response.experiments)
        next_token = response.next_page_token or ""
        if not next_token:
            return experiments
        if next_token in seen_tokens:
            raise RuntimeError("Server returned a repeated next_page_token during pagination.")
        seen_tokens.add(next_token)
        page_token = next_token
    raise RuntimeError(f"Pagination exceeded the {_MAX_LIST_PAGES}-page safety limit.")


def run_list(
    argv: Sequence[str],
    out: TextIO | None = None,
    err: TextIO | None = None,
    *,
    api_factory: Callable[[], Any] = experiment_client.load_experiment_state_api,
    pb2_factory: Callable[[], Any] = experiment_client.load_experiment_api_pb2,
    status_pb2_factory: Callable[[], Any] = _load_status_pb2,
) -> int:
    """Parses `xmc list` flags, lists experiments, and returns an exit code.

    Args:
        argv: Arguments after `list`.
        out: Standard output stream. Defaults to `sys.stdout`.
        err: Standard error stream. Defaults to `sys.stderr`.
        api_factory: Callable returning an ``ExperimentStateGRpcApi`` client.
        pb2_factory: Callable returning the compiled ``api_pb2`` module.
        status_pb2_factory: Callable returning the compiled ``status_pb2`` module.

    Returns:
        0 on success, 2 on usage error, or 1 on client/RPC failure.

    Raises:
        OSError: If writing to ``out`` or ``err`` fails.
    """
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    args = arg_parsing.parse_args(_build_parser(), argv, out, err)
    if isinstance(args, int):
        return args
    try:
        experiments = _fetch_all_experiments(
            api=api_factory(),
            pb2_module=pb2_factory(),
            strongly_consistent=args.strongly_consistent,
            filter_query=args.filter_query,
            page_size=args.page_size,
            timeout=args.timeout,
        )
    except Exception as exc:
        if not (
            experiment_client.is_grpc_error(exc)
            or isinstance(exc, (ImportError, ValueError, RuntimeError, OSError))
        ):
            raise
        terminal_text.write(err, f"xmc list: error: {experiment_client.format_cli_error(exc)}\n")
        return 1
    if not experiments:
        terminal_text.write(out, "No experiments found.\n")
        return 0
    terminal_text.write(out, _format_table(experiments, status_pb2_factory()))
    return 0
