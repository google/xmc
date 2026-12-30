#!/usr/bin/env python3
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

"""Opt-in seeded HPO parallel-coordinates chart KinD E2E scenario (HPO-13b / S4.1)."""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import http.client
import json
import logging
import math
import os
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from test.e2e.examples.example_runner import resolve_grpc_endpoint
from test.e2e.lib.config import (
    DEFAULT_ADMIN_USER,
    DEFAULT_BASE_URL,
    DEFAULT_STUDY_CONTROLLER_USER,
    HPO_PREVIEW_PROFILE,
)
from test.e2e.lib.dev_token import fetch_dex_oidc_token
from test.e2e.lib.hpo_deployer import XMC_NAMESPACE
from test.e2e.lib.hpo_s1_3 import submit_study_config
from test.e2e.lib.jobset_verifier import DEFAULT_KUBE_CONTEXT
from test.e2e.lib.polling import TransientProbeError, poll_until

logger = logging.getLogger("xmc_hpo_chart_e2e")

DASHBOARD_DEPLOYMENT = "dashboard-service-deployment"
STUDY_CONTROLLER_DEPLOYMENT = "xmc-study-controller"
CLICKHOUSE_DEPLOYMENT = "clickhouse"
STUDY_EXPERIMENT_TYPE = 2  # Experiment.STUDY
EXPERIMENT_ACTIVE_STATE = 1  # ExperimentStatus.ACTIVE
EXPERIMENT_LAUNCHING_STATE = 1  # ExperimentStatus.LAUNCHING
OBJECTIVE_METRIC = "loss"
OBJECTIVE_GOAL = "MINIMIZE"
STUDY_MAX_TRIAL_BUDGET = 10
STUDY_MAX_PARALLEL_TRIALS = 5
STUDY_ALGORITHM = "RANDOM_SEARCH"
HTTP_TIMEOUT_SECONDS = 15.0
FLOAT_TOLERANCE = 1e-6

CLICKHOUSE_INSERT_COLUMNS: tuple[str, ...] = (
    "xid",
    "work_unit_id",
    "execution_id",
    "job_name",
    "replica_id",
    "metric_name",
    "metric_value",
    "step",
    "timestamp",
)
XMC_METRICS_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS xmc_metrics ("
    "xid Int64, work_unit_id Int64, execution_id Int64, job_name String, replica_id String, "
    "metric_name LowCardinality(String), metric_value Float64, step Int64, "
    "timestamp DateTime64(6, 'UTC'), created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')"
    ") ENGINE = MergeTree() PARTITION BY toYYYYMM(timestamp) "
    "PRIMARY KEY (xid, metric_name, timestamp) "
    "ORDER BY (xid, metric_name, timestamp, work_unit_id, execution_id, job_name, replica_id, step);"
)


@dataclasses.dataclass(frozen=True)
class SeededTrialSpec:
    """Deterministic trial specification seeded via BatchCreateWorkUnits."""

    trial_id: str
    numeric_values: Mapping[str, float]
    categorical_values: Mapping[str, str]
    expected_objective: float | None


@dataclasses.dataclass(frozen=True)
class ClickHouseMetricRow:
    """Single row matching the physical xmc_metrics table insert schema."""

    xid: int
    work_unit_id: int
    execution_id: int
    job_name: str
    replica_id: str
    metric_name: str
    metric_value: float
    step: int
    timestamp: datetime.datetime


@dataclasses.dataclass(frozen=True)
class ExpectedTrajectory:
    """Expected RunTrajectory entry returned by parallel-coordinates :getData."""

    wid: int
    trial_id: str
    numeric_values: Mapping[str, float]
    categorical_values: Mapping[str, str]
    objective_value: float | None


@dataclasses.dataclass(frozen=True)
class ExpectedStepSeries:
    """Expected SeriesData entry returned by unsaved charts:queryData."""

    wid: int
    points: tuple[tuple[int, float], ...]
    downsampled: bool = False
    mixed_executions: bool = False


def build_study_chart_name(xid: int | str) -> str:
    """Returns the canonical resource name of a study's parallel-coordinates chart."""
    return f"experiments/{xid}/charts/study-{xid}-parallel-coordinates"


def build_list_charts_url(base_url: str, xid: int | str) -> str:
    """Returns the Dashboard Service REST URL listing experiment-level charts."""
    return f"{base_url.rstrip('/')}/v1/experiments/{xid}/charts"


def build_chart_data_url(base_url: str, xid: int | str) -> str:
    """Returns the Dashboard Service REST :getData URL for a study chart."""
    return f"{base_url.rstrip('/')}/v1/{build_study_chart_name(xid)}:getData"


def build_query_chart_data_url(base_url: str, xid: int | str) -> str:
    """Returns the Dashboard Service REST :queryData URL for an experiment."""
    return f"{base_url.rstrip('/')}/v1/experiments/{xid}/charts:queryData"


def build_query_chart_data_body(
    work_units: Sequence[str], metric_name: str = OBJECTIVE_METRIC, plot_id: str = "compare"
) -> dict[str, Any]:
    """Builds the JSON request body for an unsaved multi-work-unit SCATTER query."""
    return {
        "plot": {
            "plotId": plot_id,
            "type": "SCATTER",
            "data": {"metrics": [metric_name], "workUnits": list(work_units)},
        }
    }


def build_sdk_env(
    grpc_endpoint: str,
    auth_token: str,
    user_email: str = DEFAULT_ADMIN_USER,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Builds environment variables required for local ``xm_cloud`` / gRPC calls."""
    env = dict(os.environ if base_env is None else base_env)
    env["XMANAGER_ENDPOINT"], env["XMANAGER_INSECURE_GRPC"] = grpc_endpoint, "true"
    env["XMC_AUTH_TOKEN"], env["XMC_USER_EMAIL"] = auth_token, user_email
    env["XMC_DOMAIN"] = env.get("XMC_DOMAIN", "localhost:8080")
    return env


def component_condition_status(component_obj: Mapping[str, Any], condition_type: str) -> str | None:
    """Extracts the status string of ``condition_type`` from a Component CR JSON dict."""
    for cond in component_obj.get("status", {}).get("conditions") or []:
        if isinstance(cond, Mapping) and cond.get("type") == condition_type:
            return None if cond.get("status") is None else str(cond["status"])
    return None


def deployment_desired_replicas(deployment_obj: Mapping[str, Any], default: int = 1) -> int:
    """Returns the positive desired replica count from a Deployment JSON dict."""
    raw = deployment_obj.get("spec", {}).get("replicas")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else default


def is_deployment_ready(deployment_obj: Mapping[str, Any]) -> bool:
    """Returns True when all desired replicas of a Deployment are ready and available."""
    spec, status = deployment_obj.get("spec") or {}, deployment_obj.get("status") or {}
    desired = spec.get("replicas", 1)
    if not isinstance(desired, int) or isinstance(desired, bool) or desired <= 0:
        return False
    gen = (deployment_obj.get("metadata") or {}).get("generation")
    obs = status.get("observedGeneration")
    if gen is not None and (obs is None or obs < gen):
        return False
    ready, avail = int(status.get("readyReplicas") or 0), int(status.get("availableReplicas") or 0)
    return ready >= desired and avail >= desired


def is_deployment_scaled_to_zero(deployment_obj: Mapping[str, Any]) -> bool:
    """Returns True when a Deployment is configured for and running zero replicas."""
    spec, status = deployment_obj.get("spec") or {}, deployment_obj.get("status") or {}
    keys = ("replicas", "readyReplicas", "availableReplicas")
    return spec.get("replicas") == 0 and all(int(status.get(k) or 0) == 0 for k in keys)


def parse_work_unit_wid(work_unit_name: str) -> int:
    """Parses the integer work unit ID from ``experiments/{xid}/workUnits/{wid}``."""
    parts = work_unit_name.split("/")
    if len(parts) != 4 or parts[0] != "experiments" or parts[2] != "workUnits":
        raise ValueError(f"Unexpected work unit resource name: {work_unit_name!r}")
    return int(parts[3])


def build_seeded_trials() -> tuple[SeededTrialSpec, ...]:
    """Returns the deterministic 4-trial dataset spanning all parameter types."""
    rows = (
        ("seeded-trial-1", {"lr": 0.001, "layers": 0.0, "batch_size": 32.0}, "adam", 0.0),
        ("seeded-trial-2", {"lr": 0.01, "layers": 4.0, "batch_size": 64.0}, "sgd", 0.4),
        ("seeded-trial-3", {"lr": 0.05, "layers": 8.0, "batch_size": 16.0}, "adam", 0.8),
        ("seeded-trial-4", {"lr": 0.005, "layers": 2.0, "batch_size": 32.0}, "sgd", None),
    )
    return tuple(SeededTrialSpec(tid, num, {"optimizer": opt}, obj) for tid, num, opt, obj in rows)


def build_seeded_metric_rows(
    xid: int, trial_wids: Mapping[str, int], base_ts: datetime.datetime | None = None
) -> tuple[ClickHouseMetricRow, ...]:
    """Builds ClickHouse rows exercising dedup, cross-replica avg, zero, and omission."""
    for required in ("seeded-trial-1", "seeded-trial-2", "seeded-trial-3"):
        if required not in trial_wids:
            raise ValueError(f"Missing work unit ID for {required!r} in {dict(trial_wids)!r}")
    origin = base_ts or datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.UTC)
    specs = (
        # Trial 1: real zero best value under MINIMIZE (exercises EmitUnpopulated: false).
        ("seeded-trial-1", 1, "0", OBJECTIVE_METRIC, 0.40, 1, 10),
        ("seeded-trial-1", 1, "0", OBJECTIVE_METRIC, 0.0, 2, 20),
        # Trial 2: stale exec=1 (0.05) masked by max exec=2; replica avg = (0.30 + 0.50) / 2 = 0.40.
        ("seeded-trial-2", 1, "0", OBJECTIVE_METRIC, 0.05, 10, 30),
        ("seeded-trial-2", 1, "1", OBJECTIVE_METRIC, 0.05, 10, 31),
        ("seeded-trial-2", 2, "0", OBJECTIVE_METRIC, 0.30, 10, 40),
        ("seeded-trial-2", 2, "1", OBJECTIVE_METRIC, 0.50, 10, 41),
        ("seeded-trial-2", 1, "0", OBJECTIVE_METRIC, 0.60, 20, 50),
        # Trial 3: distinct upper bound (0.80) plus unrelated metric that must be ignored.
        ("seeded-trial-3", 1, "0", OBJECTIVE_METRIC, 0.80, 5, 60),
        ("seeded-trial-3", 1, "0", "accuracy", 0.01, 5, 61),
        # Trial 4 intentionally has zero rows to assert objectiveValue omission.
    )
    return tuple(
        ClickHouseMetricRow(
            xid,
            trial_wids[tid],
            eid,
            "worker",
            rep,
            metric,
            val,
            step,
            origin + datetime.timedelta(seconds=sec),
        )
        for tid, eid, rep, metric, val, step, sec in specs
    )


def expected_trajectories_for_wids(
    trials: Sequence[SeededTrialSpec], trial_wids: Mapping[str, int]
) -> tuple[ExpectedTrajectory, ...]:
    """Pairs seeded trials with their allocated WIDs in ascending WID order."""
    items: list[ExpectedTrajectory] = []
    for t in trials:
        if t.trial_id not in trial_wids:
            raise ValueError(f"Missing work unit ID for trial {t.trial_id!r}")
        items.append(
            ExpectedTrajectory(
                trial_wids[t.trial_id],
                t.trial_id,
                t.numeric_values,
                t.categorical_values,
                t.expected_objective,
            )
        )
    return tuple(sorted(items, key=lambda item: item.wid))


def escape_clickhouse_string(value: str) -> str:
    """Returns a single-quoted ClickHouse SQL string literal with safe escaping."""
    if "\x00" in value:
        raise ValueError("ClickHouse string literal cannot contain NUL bytes")
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def format_clickhouse_timestamp(ts: datetime.datetime) -> str:
    """Formats ``ts`` in UTC for ClickHouse ``DateTime64(6, 'UTC')``."""
    utc_ts = ts.replace(tzinfo=datetime.UTC) if ts.tzinfo is None else ts.astimezone(datetime.UTC)
    return utc_ts.strftime("%Y-%m-%d %H:%M:%S.%f")


def format_clickhouse_insert_sql(rows: Sequence[ClickHouseMetricRow]) -> str:
    """Formats a ClickHouse ``INSERT INTO xmc_metrics`` statement for ``rows``."""
    if not rows:
        raise ValueError("At least one ClickHouseMetricRow is required")
    tuples: list[str] = []
    for r in rows:
        if not math.isfinite(r.metric_value):
            raise ValueError(f"Metric value must be finite, got {r.metric_value!r}")
        ts_lit = escape_clickhouse_string(format_clickhouse_timestamp(r.timestamp))
        job, rep = escape_clickhouse_string(r.job_name), escape_clickhouse_string(r.replica_id)
        metric = escape_clickhouse_string(r.metric_name)
        tuples.append(
            f"({r.xid}, {r.work_unit_id}, {r.execution_id}, {job}, {rep}, "
            f"{metric}, {r.metric_value!r}, {r.step}, {ts_lit})"
        )
    cols = ", ".join(CLICKHOUSE_INSERT_COLUMNS)
    return f"INSERT INTO xmc_metrics ({cols}) VALUES\n    " + ",\n    ".join(tuples) + ";"


def build_clickhouse_seed_script(rows: Sequence[ClickHouseMetricRow]) -> str:
    """Combines idempotent ``xmc_metrics`` DDL with the formatted ``INSERT`` statement."""
    return f"{XMC_METRICS_TABLE_DDL}\n{format_clickhouse_insert_sql(rows)}\n"


def chart_is_provisioned(payload: Mapping[str, Any], xid: int | str) -> bool:
    """Returns True when ``ListCharts`` payload contains the study's chart resource."""
    want = build_study_chart_name(xid)
    charts = payload.get("charts") or []
    return any(isinstance(c, Mapping) and c.get("name") == want for c in charts)


def _pick(mapping: Mapping[str, Any], camel: str, snake: str) -> Any:
    return mapping[camel] if camel in mapping else mapping.get(snake)


def _scalar_float(mapping: Mapping[str, Any], camel: str, snake: str) -> float:
    val = _pick(mapping, camel, snake)
    return 0.0 if val is None else float(val)


def _scalar_int(mapping: Mapping[str, Any], camel: str, snake: str) -> int:
    val = _pick(mapping, camel, snake)
    return 0 if val is None else int(val)


def extract_parallel_coordinates_data(
    payload: Mapping[str, Any], xid: int | str
) -> Mapping[str, Any]:
    """Validates top-level ``ChartData`` envelope and extracts ``parallelCoordinatesData``."""
    want_name = build_study_chart_name(xid)
    if payload.get("name") != want_name:
        raise AssertionError(f"Expected chart name {want_name!r}, got {payload.get('name')!r}")
    got_xid, got_wid = _scalar_int(payload, "xid", "xid"), _scalar_int(payload, "wid", "wid")
    if got_xid != int(xid) or got_wid != 0:
        raise AssertionError(f"Expected xid={int(xid)}, wid=0; got xid={got_xid}, wid={got_wid}")
    for plot in _pick(payload, "plotsData", "plots_data") or []:
        if isinstance(plot, Mapping) and plot.get("type") in ("PARALLEL_COORDINATES", 5):
            pc_data = _pick(plot, "parallelCoordinatesData", "parallel_coordinates_data")
            if isinstance(pc_data, Mapping):
                return pc_data
    raise AssertionError(f"Missing PARALLEL_COORDINATES plot in ChartData: {payload!r}")


def _validate_axes(pc_data: Mapping[str, Any]) -> None:
    """Validates the 4 study parameter axes, handling omitted zero bounds."""
    axes = pc_data.get("axes") or []
    got_ids = [_pick(a, "parameterId", "parameter_id") for a in axes if isinstance(a, Mapping)]
    if got_ids != ["lr", "layers", "batch_size", "optimizer"]:
        raise AssertionError(f"Unexpected axis order: {got_ids!r}")
    lr_r = _pick(axes[0], "doubleRange", "double_range") or {}
    layers_r = _pick(axes[1], "integerRange", "integer_range") or {}
    batch_v = (_pick(axes[2], "discreteValues", "discrete_values") or {}).get("values") or []
    opt_v = (_pick(axes[3], "categoricalValues", "categorical_values") or {}).get("values") or []
    lr_ok = math.isclose(
        _scalar_float(lr_r, "minValue", "min_value"), 1e-4, abs_tol=FLOAT_TOLERANCE
    ) and math.isclose(_scalar_float(lr_r, "maxValue", "max_value"), 1e-1, abs_tol=FLOAT_TOLERANCE)
    layers_ok = (
        _scalar_int(layers_r, "minValue", "min_value") == 0
        and _scalar_int(layers_r, "maxValue", "max_value") == 8
    )
    checks = (
        (lr_ok, f"Unexpected lr doubleRange: {lr_r!r}"),
        (layers_ok, f"Unexpected layers integerRange: {layers_r!r}"),
        ([float(v) for v in batch_v] == [16.0, 32.0, 64.0], f"Unexpected batch_size: {batch_v!r}"),
        (list(opt_v) == ["adam", "sgd"], f"Unexpected optimizer: {opt_v!r}"),
    )
    for ok, msg in checks:
        if not ok:
            raise AssertionError(msg)


def _validate_objective(
    pc_data: Mapping[str, Any], expected_min: float, expected_max: float
) -> None:
    """Validates objective metadata and observed bounds under EmitUnpopulated: false."""
    obj = pc_data.get("objective")
    if not isinstance(obj, Mapping):
        raise AssertionError(f"Missing objective in parallelCoordinatesData: {pc_data!r}")
    bad_meta = _pick(obj, "metricId", "metric_id") != OBJECTIVE_METRIC or obj.get("goal") not in (
        OBJECTIVE_GOAL,
        2,
    )
    if bad_meta:
        raise AssertionError(f"Unexpected objective metadata: {obj!r}")
    got_min = _scalar_float(obj, "minValue", "min_value")
    got_max = _scalar_float(obj, "maxValue", "max_value")
    if not (
        math.isclose(got_min, expected_min, abs_tol=FLOAT_TOLERANCE)
        and math.isclose(got_max, expected_max, abs_tol=FLOAT_TOLERANCE)
    ):
        raise AssertionError(
            f"Expected objective bounds [{expected_min}, {expected_max}], got [{got_min}, {got_max}]"
        )


def _validate_single_trajectory(raw: Mapping[str, Any], expected: ExpectedTrajectory) -> None:
    """Validates one RunTrajectory against its expected WID, params, and objective."""
    got_wid = _scalar_int(raw, "wid", "wid")
    got_tid = _pick(raw, "trialId", "trial_id")
    if got_wid != expected.wid or got_tid != expected.trial_id:
        raise AssertionError(
            f"Expected (wid={expected.wid}, trialId={expected.trial_id!r}), "
            f"got ({got_wid}, {got_tid!r})"
        )
    raw_num = _pick(raw, "numericValues", "numeric_values") or {}
    if not isinstance(raw_num, Mapping) or set(raw_num) != set(expected.numeric_values):
        raise AssertionError(f"Trial {expected.trial_id!r} numericValues mismatch: {raw_num!r}")
    for key, want_val in expected.numeric_values.items():
        if not math.isclose(float(raw_num[key]), want_val, abs_tol=FLOAT_TOLERANCE):
            raise AssertionError(
                f"Trial {expected.trial_id!r} numericValues[{key!r}] != {want_val}"
            )
    raw_cat = _pick(raw, "categoricalValues", "categorical_values") or {}
    if dict(raw_cat) != dict(expected.categorical_values):
        raise AssertionError(f"Trial {expected.trial_id!r} categoricalValues mismatch: {raw_cat!r}")
    obj_val = _pick(raw, "objectiveValue", "objective_value")
    if expected.objective_value is None:
        if obj_val is not None:
            raise AssertionError(
                f"Trial {expected.trial_id!r} expected omitted objectiveValue, got {obj_val!r}"
            )
        return
    if obj_val is None or not math.isclose(
        float(obj_val), expected.objective_value, abs_tol=FLOAT_TOLERANCE
    ):
        raise AssertionError(
            f"Trial {expected.trial_id!r} objectiveValue={obj_val!r}, want {expected.objective_value}"
        )


def validate_chart_data_response(
    payload: Mapping[str, Any],
    xid: int | str,
    expected_trajectories: Sequence[ExpectedTrajectory],
    expected_min: float = 0.0,
    expected_max: float = 0.8,
) -> None:
    """Validates the full parallel-coordinates ``:getData`` JSON response."""
    pc_data = extract_parallel_coordinates_data(payload, xid)
    _validate_axes(pc_data)
    _validate_objective(pc_data, expected_min=expected_min, expected_max=expected_max)
    trajs = pc_data.get("trajectories") or []
    if len(trajs) != len(expected_trajectories):
        raise AssertionError(
            f"Expected {len(expected_trajectories)} trajectories, got {len(trajs)}"
        )
    for raw_traj, expected in zip(trajs, expected_trajectories, strict=True):
        if not isinstance(raw_traj, Mapping):
            raise AssertionError(f"Trajectory entry is not a JSON object: {raw_traj!r}")
        _validate_single_trajectory(raw_traj, expected)


def expected_step_series_for_wids(
    trial_wids: Mapping[str, int],
) -> tuple[ExpectedStepSeries, ...]:
    """Builds expected multi-work-unit series in a non-ascending request order."""
    order = (
        ("seeded-trial-2", ((10, 0.40), (20, 0.60)), False, True),
        ("seeded-trial-1", ((1, 0.40), (2, 0.0)), False, False),
        ("seeded-trial-4", (), False, False),
        ("seeded-trial-3", ((5, 0.80),), False, False),
    )
    items: list[ExpectedStepSeries] = []
    for tid, pts, downsampled, mixed in order:
        if tid not in trial_wids:
            raise ValueError(f"Missing work unit ID for trial {tid!r}")
        items.append(ExpectedStepSeries(trial_wids[tid], pts, downsampled, mixed))
    return tuple(items)


def _validate_single_series(
    raw_plot: Mapping[str, Any],
    xid: int,
    expected: ExpectedStepSeries,
    metric_name: str,
) -> None:
    if raw_plot.get("type") not in ("SCATTER", 2):
        raise AssertionError(f"Expected SCATTER plot, got {raw_plot!r}")
    series = _pick(raw_plot, "scatterSeries", "scatter_series")
    if not isinstance(series, Mapping):
        raise AssertionError(f"Missing scatterSeries in plot: {raw_plot!r}")
    got_wid = str(_pick(series, "workUnitId", "work_unit_id") or "")
    got_metric = _pick(series, "metricName", "metric_name")
    if (
        got_wid != str(expected.wid)
        or got_metric != metric_name
        or _scalar_int(series, "xid", "xid") != xid
    ):
        raise AssertionError(
            f"Unexpected series identity: {series!r}, want wid={expected.wid} metric={metric_name}"
        )
    if bool(_pick(series, "downsampled", "downsampled")) != expected.downsampled:
        raise AssertionError(f"WID {expected.wid} downsampled mismatch in {series!r}")
    if bool(_pick(series, "mixedExecutions", "mixed_executions")) != expected.mixed_executions:
        raise AssertionError(f"WID {expected.wid} mixedExecutions mismatch in {series!r}")
    pts = series.get("points") or []
    if len(pts) != len(expected.points):
        raise AssertionError(
            f"WID {expected.wid} expected {len(expected.points)} points, got {pts!r}"
        )
    for raw_pt, (want_step, want_val) in zip(pts, expected.points, strict=True):
        got_step = _scalar_int(raw_pt, "step", "step")
        got_val = _scalar_float(raw_pt, "avgValue", "avg_value")
        if got_step != want_step or not math.isclose(got_val, want_val, abs_tol=FLOAT_TOLERANCE):
            raise AssertionError(
                f"WID {expected.wid} point ({got_step}, {got_val}) != ({want_step}, {want_val})"
            )


def validate_query_chart_data_response(
    payload: Mapping[str, Any],
    xid: int | str,
    expected_series: Sequence[ExpectedStepSeries],
    metric_name: str = OBJECTIVE_METRIC,
) -> None:
    """Validates the unsaved multi-work-unit ``charts:queryData`` JSON response."""
    if payload.get("name"):
        raise AssertionError(
            f"Expected empty chart name on unsaved query, got {payload.get('name')!r}"
        )
    if _scalar_int(payload, "xid", "xid") != int(xid) or _scalar_int(payload, "wid", "wid") != 0:
        raise AssertionError(f"Expected xid={int(xid)}, wid=0 in {payload!r}")
    plots = _pick(payload, "plotsData", "plots_data") or []
    if len(plots) != len(expected_series):
        raise AssertionError(f"Expected {len(expected_series)} series, got {len(plots)}")
    for raw_plot, expected in zip(plots, expected_series, strict=True):
        if not isinstance(raw_plot, Mapping):
            raise AssertionError(f"Plot entry is not a JSON object: {raw_plot!r}")
        _validate_single_series(raw_plot, int(xid), expected, metric_name)


def _kubectl(
    ctx: str, *args: str, input_text: str | None = None, check: bool = True, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    """Executes ``kubectl`` against ``XMC_NAMESPACE`` in the target KinD context."""
    cmd = ["kubectl", "--context", ctx, "-n", XMC_NAMESPACE, *args]
    return subprocess.run(
        cmd, input=input_text, capture_output=True, text=True, timeout=timeout, check=check
    )


def _kubectl_get_json(ctx: str, resource: str, name: str) -> dict[str, Any]:
    """Reads a Kubernetes resource as JSON, raising ``TransientProbeError`` on CLI error."""
    proc = _kubectl(ctx, "get", resource, name, "-o", "json", check=False)
    if proc.returncode != 0:
        raise TransientProbeError(proc.stderr.strip() or f"kubectl exited {proc.returncode}")
    return dict(json.loads(proc.stdout))


def wait_for_component(
    ctx: str, name: str, *, conditions: Mapping[str, str], timeout_seconds: float = 180.0
) -> dict[str, Any]:
    """Polls a Component CR until all requested conditions match."""

    def _probe() -> dict[str, Any] | None:
        obj = _kubectl_get_json(ctx, "component.xmc.dev", name)
        ready = all(component_condition_status(obj, k) == v for k, v in conditions.items())
        return obj if ready else None

    return poll_until(_probe, f"Component/{name}", timeout_seconds, 2.0)


def wait_for_deployment_ready(
    ctx: str, name: str, timeout_seconds: float = 180.0
) -> dict[str, Any]:
    """Polls a Deployment until all desired replicas are ready and available."""

    def _probe() -> dict[str, Any] | None:
        obj = _kubectl_get_json(ctx, "deployment", name)
        return obj if is_deployment_ready(obj) else None

    return poll_until(_probe, f"deployment/{name} ready", timeout_seconds, 2.0)


@contextlib.contextmanager
def paused_study_controller(ctx: str, timeout_seconds: float = 90.0) -> Iterator[None]:
    """Scales ``xmc-study-controller`` to 0 for deterministic seeding and restores it on exit."""
    deploy = STUDY_CONTROLLER_DEPLOYMENT
    replicas = deployment_desired_replicas(_kubectl_get_json(ctx, "deployment", deploy), default=1)
    body_failed = False
    try:
        logger.info("Scaling deployment/%s from %d to 0.", deploy, replicas)
        _kubectl(ctx, "scale", f"deployment/{deploy}", "--replicas=0")
        poll_until(
            lambda: (
                True
                if is_deployment_scaled_to_zero(_kubectl_get_json(ctx, "deployment", deploy))
                else None
            ),
            f"deployment/{deploy} scale to 0",
            timeout_seconds,
            2.0,
        )
        yield
    except BaseException:
        body_failed = True
        raise
    finally:
        logger.info("Restoring deployment/%s to %d replica(s).", deploy, replicas)
        args = ("scale", f"deployment/{deploy}", f"--replicas={replicas}")
        if body_failed:
            proc = _kubectl(ctx, *args, check=False)
            if proc.returncode != 0:
                logger.warning("Failed to restore %s replicas: %s", deploy, proc.stderr)
        else:
            _kubectl(ctx, *args)
            wait_for_deployment_ready(ctx, deploy, timeout_seconds=180.0)


def _http_get_json(
    url: str, bearer_token: str | None = None, timeout: float = HTTP_TIMEOUT_SECONDS
) -> tuple[int, Any]:
    """Performs an HTTP GET request and returns ``(status_code, decoded_body)``."""
    headers = {"Accept": "application/json"}
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def _http_post_json(
    url: str,
    body: Mapping[str, Any],
    bearer_token: str | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> tuple[int, Any]:
    """Performs an HTTP POST JSON request and returns ``(status_code, decoded_body)``."""
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace")


def wait_for_auto_provisioned_chart(
    base_url: str, xid: int, admin_token: str, timeout_seconds: float = 60.0
) -> None:
    """Polls Dashboard Service until ESS auto-provisions the study's parallel-coordinates chart."""
    list_url = build_list_charts_url(base_url, xid)

    def _probe() -> bool | None:
        try:
            code, payload = _http_get_json(list_url, bearer_token=admin_token)
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError) as exc:
            raise TransientProbeError(f"Connection error polling {list_url}: {exc}") from exc
        if code >= 500:
            raise TransientProbeError(f"HTTP {code} polling {list_url}: {payload!r}")
        if code != 200 or not isinstance(payload, Mapping):
            raise AssertionError(f"Unexpected HTTP {code} from {list_url}: {payload!r}")
        return True if chart_is_provisioned(payload, xid) else None

    poll_until(
        _probe, f"auto-provisioned chart {build_study_chart_name(xid)}", timeout_seconds, 1.0
    )


def _submit_study_via_sdk(title: str) -> int:
    """Submits a multi-parameter STUDY experiment via ``xm_cloud.study`` and returns its XID."""
    import xm_cloud
    from xmanager import xm
    from xmanager_cloud.experiment_state_server.proto import study_pb2

    ps = study_pb2.ParameterSpec
    study_proto = study_pb2.StudyConfig(
        parameters=[
            ps(
                parameter_id="lr",
                double_value_spec=study_pb2.DoubleValueSpec(min_value=1e-4, max_value=1e-1),
                scale_type=ps.LOG,
            ),
            ps(
                parameter_id="layers",
                integer_value_spec=study_pb2.IntegerValueSpec(min_value=0, max_value=8),
                scale_type=ps.LINEAR,
            ),
            ps(
                parameter_id="batch_size",
                discrete_value_spec=study_pb2.DiscreteValueSpec(values=[16.0, 32.0, 64.0]),
                scale_type=ps.LINEAR,
            ),
            ps(
                parameter_id="optimizer",
                categorical_value_spec=study_pb2.CategoricalValueSpec(values=["adam", "sgd"]),
            ),
        ],
        metrics=[
            study_pb2.MetricSpec(metric_id=OBJECTIVE_METRIC, goal=study_pb2.MetricSpec.MINIMIZE)
        ],
        max_trial_budget=STUDY_MAX_TRIAL_BUDGET,
        max_parallel_trials=STUDY_MAX_PARALLEL_TRIALS,
        algorithm=STUDY_ALGORITHM,
    )
    cmd = (
        f"echo lr={xm_cloud.param('lr')} layers={xm_cloud.param('layers')} "
        f"batch_size={xm_cloud.param('batch_size')} "
        f"optimizer={xm_cloud.param('optimizer')}; sleep 30"
    )
    return submit_study_config(
        title,
        study_proto,
        lambda exe, ex: xm.Job(executable=exe, executor=ex, args=["sh", "-c", cmd]),
    )


def assert_study_running(experiment: Any) -> None:
    """Asserts that ``experiment`` is a running STUDY (``LAUNCHING`` + ``ACTIVE``)."""
    status = experiment.status
    checks = (
        (
            experiment.experiment_type == STUDY_EXPERIMENT_TYPE,
            f"Got type {experiment.experiment_type}",
        ),
        (
            status.launch_state == EXPERIMENT_LAUNCHING_STATE,
            f"Got launch_state {status.launch_state}",
        ),
        (status.active_state == EXPERIMENT_ACTIVE_STATE, f"Got active_state {status.active_state}"),
    )
    for ok, msg in checks:
        if not ok:
            raise AssertionError(f"Expected running STUDY (LAUNCHING/ACTIVE): {msg}")


def seed_trial_work_units(
    grpc_endpoint: str,
    xid: int,
    trial_template_executable: Any,
    trials: Sequence[SeededTrialSpec],
    controller_token: str,
) -> dict[str, int]:
    """Seeds deterministic trial WorkUnits via ``BatchCreateWorkUnits`` as study-controller."""
    from google.protobuf import struct_pb2
    from xmanager_cloud.experiment_state_server import grpc_auth
    from xmanager_cloud.experiment_state_server.proto import api_pb2, api_pb2_grpc, work_unit_pb2

    parent = f"experiments/{xid}"
    requests = []
    for trial in trials:
        params = struct_pb2.Struct()
        params.update({**trial.numeric_values, **trial.categorical_values})
        exe_copy = type(trial_template_executable)()
        exe_copy.CopyFrom(trial_template_executable)
        wu = work_unit_pb2.WorkUnit(
            work_unit_type=work_unit_pb2.WorkUnit.STANDARD,
            executable=exe_copy,
            trial_id=trial.trial_id,
            parameters=params,
        )
        requests.append(api_pb2.CreateWorkUnitRequest(parent=parent, work_unit=wu))

    ctrl_env = build_sdk_env(
        grpc_endpoint, controller_token, user_email=DEFAULT_STUDY_CONTROLLER_USER
    )
    channel = grpc_auth.create_grpc_channel(grpc_endpoint, env=ctrl_env)
    try:
        stub = api_pb2_grpc.ExperimentStateServiceStub(channel)
        req = api_pb2.BatchCreateWorkUnitsRequest(parent=parent, requests=requests)
        resp = stub.BatchCreateWorkUnits(req, timeout=30.0)
    finally:
        channel.close()
    if len(resp.work_units) != len(trials):
        raise AssertionError(f"Expected {len(trials)} work units, got {len(resp.work_units)}")
    return {wu.trial_id: parse_work_unit_wid(wu.name) for wu in resp.work_units}


def seed_clickhouse_metrics(ctx: str, rows: Sequence[ClickHouseMetricRow]) -> None:
    """Seeds metric rows into ClickHouse ``xmc_metrics`` via ``kubectl exec``."""
    ch_cmd = (
        'clickhouse-client --user default --password "$CLICKHOUSE_PASSWORD" '
        "--database default --multiquery"
    )
    _kubectl(
        ctx,
        "exec",
        f"deploy/{CLICKHOUSE_DEPLOYMENT}",
        "-i",
        "--",
        "sh",
        "-c",
        ch_cmd,
        input_text=build_clickhouse_seed_script(rows),
        timeout=60.0,
    )


def assert_unauthenticated_chart_data_rejected(base_url: str, xid: int) -> None:
    """Asserts unauthenticated ``:getData`` requests are rejected with HTTP 401 or 403."""
    url = build_chart_data_url(base_url, xid)
    code, body = _http_get_json(url, bearer_token=None)
    if code not in (401, 403):
        raise AssertionError(f"Expected 401/403 from unauthenticated {url}, got {code}: {body!r}")


def fetch_authenticated_chart_data(base_url: str, xid: int, admin_token: str) -> Mapping[str, Any]:
    """Fetches ``:getData`` with an authenticated bearer token and asserts HTTP 200."""
    url = build_chart_data_url(base_url, xid)
    code, payload = _http_get_json(url, bearer_token=admin_token)
    if code != 200 or not isinstance(payload, Mapping):
        raise AssertionError(f"Expected HTTP 200 JSON object from {url}, got {code}: {payload!r}")
    return payload


def assert_unauthenticated_query_chart_data_rejected(
    base_url: str, xid: int, work_units: Sequence[str]
) -> None:
    """Asserts unauthenticated ``charts:queryData`` requests are rejected with HTTP 401 or 403."""
    url = build_query_chart_data_url(base_url, xid)
    code, body = _http_post_json(url, build_query_chart_data_body(work_units), bearer_token=None)
    if code not in (401, 403):
        raise AssertionError(f"Expected 401/403 from unauthenticated {url}, got {code}: {body!r}")


def query_authenticated_chart_data(
    base_url: str, xid: int, work_units: Sequence[str], admin_token: str
) -> Mapping[str, Any]:
    """POSTs ``charts:queryData`` with a bearer token and asserts HTTP 200."""
    url = build_query_chart_data_url(base_url, xid)
    code, payload = _http_post_json(
        url, build_query_chart_data_body(work_units), bearer_token=admin_token
    )
    if code != 200 or not isinstance(payload, Mapping):
        raise AssertionError(f"Expected HTTP 200 JSON object from {url}, got {code}: {payload!r}")
    return payload


def run_hpo_chart_e2e() -> None:
    """Executes the seeded HPO parallel-coordinates chart E2E scenario (HPO-13b / S4.1)."""
    from xmanager_cloud.experiment_state_server import experiment_state_api
    from xmanager_cloud.experiment_state_server.proto import api_pb2

    ctx = os.environ.get("KUBE_CONTEXT", DEFAULT_KUBE_CONTEXT)
    base_url = os.environ.get("XMC_BASE_URL", DEFAULT_BASE_URL)
    logger.info("=== [S4.1] Verifying HPO components and dashboard on %s ===", HPO_PREVIEW_PROFILE)
    for comp, conds in (
        ("clickhouse", {"Ready": "True"}),
        ("vizier", {"Ready": "True"}),
        ("hpo", {"Ready": "True", "DependenciesReady": "True"}),
    ):
        wait_for_component(ctx, comp, conditions=conds)
    wait_for_deployment_ready(ctx, DASHBOARD_DEPLOYMENT)

    with paused_study_controller(ctx), resolve_grpc_endpoint() as grpc_ep:
        admin_tok = os.environ.get("XMC_AUTH_TOKEN") or fetch_dex_oidc_token(
            email=DEFAULT_ADMIN_USER
        )
        os.environ.update(build_sdk_env(grpc_ep, admin_tok, user_email=DEFAULT_ADMIN_USER))
        xid = _submit_study_via_sdk("hpo-seeded-chart-s4-1")
        wait_for_auto_provisioned_chart(base_url, xid, admin_tok)

        with experiment_state_api.ExperimentStateGRpcApi(endpoint=grpc_ep) as ess:
            get_req = api_pb2.GetExperimentRequest(name=f"experiments/{xid}")
            exp = ess.get_experiment(get_req, timeout=15.0)
            assert_study_running(exp)
            trials = build_seeded_trials()
            ctrl_tok = fetch_dex_oidc_token(email=DEFAULT_STUDY_CONTROLLER_USER)
            trial_wids = seed_trial_work_units(
                grpc_ep, xid, exp.study_config.trial_template.executable, trials, ctrl_tok
            )
            assert_study_running(ess.get_experiment(get_req, timeout=15.0))

        seed_clickhouse_metrics(ctx, build_seeded_metric_rows(xid, trial_wids))
        assert_unauthenticated_chart_data_rejected(base_url, xid)
        payload = fetch_authenticated_chart_data(base_url, xid, admin_tok)
        validate_chart_data_response(
            payload, xid, expected_trajectories_for_wids(trials, trial_wids), 0.0, 0.8
        )
        expected_series = expected_step_series_for_wids(trial_wids)
        work_units = [f"experiments/{xid}/workUnits/{s.wid}" for s in expected_series]
        assert_unauthenticated_query_chart_data_rejected(base_url, xid, work_units)
        query_payload = query_authenticated_chart_data(base_url, xid, work_units, admin_tok)
        validate_query_chart_data_response(query_payload, xid, expected_series)


def main() -> int:
    """Entrypoint for the seeded HPO parallel-coordinates chart KinD E2E suite."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    run_hpo_chart_e2e()
    logger.info("Seeded HPO parallel-coordinates chart E2E suite (HPO-13b / S4.1) passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
