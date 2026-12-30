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

"""Unit tests for test_hpo_chart_e2e.py deterministic helpers and orchestration."""

from __future__ import annotations

import copy
import datetime
import http.client
import json
import math
import os
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
from typing import Any
from unittest.mock import MagicMock, patch

from test.e2e import test_hpo_chart_e2e as chart_e2e
from test.e2e.lib.jobset_verifier import E2E_IMAGE

_WIDS = {"seeded-trial-1": 1, "seeded-trial-2": 2, "seeded-trial-3": 3, "seeded-trial-4": 4}


def _valid_payload(xid: int = 42, *, emit_unpopulated: bool = False) -> dict[str, Any]:
    """Builds a realistic protojson ChartData payload matching the seeded 4-trial fixture."""
    int_range: dict[str, Any] = {"maxValue": "8"}
    objective: dict[str, Any] = {"metricId": "loss", "goal": "MINIMIZE", "maxValue": 0.8}
    trajs: list[dict[str, Any]] = []
    for t in chart_e2e.build_seeded_trials():
        entry: dict[str, Any] = {
            "wid": str(_WIDS[t.trial_id]),
            "state": "RUNNING",
            "trialId": t.trial_id,
            "numericValues": dict(t.numeric_values),
            "categoricalValues": dict(t.categorical_values),
        }
        if t.expected_objective is not None:
            entry["objectiveValue"] = t.expected_objective
        trajs.append(entry)
    axes = [
        {"parameterId": "lr", "doubleRange": {"minValue": 1e-4, "maxValue": 1e-1}},
        {"parameterId": "layers", "integerRange": int_range},
        {"parameterId": "batch_size", "discreteValues": {"values": [16.0, 32.0, 64.0]}},
        {"parameterId": "optimizer", "categoricalValues": {"values": ["adam", "sgd"]}},
    ]
    pc = {"axes": axes, "objective": objective, "trajectories": trajs}
    payload: dict[str, Any] = {
        "name": f"experiments/{xid}/charts/study-{xid}-parallel-coordinates",
        "xid": str(xid),
        "plotsData": [
            {"plotId": "pc", "type": "PARALLEL_COORDINATES", "parallelCoordinatesData": pc}
        ],
    }
    if emit_unpopulated:
        payload["wid"], int_range["minValue"], objective["minValue"] = "0", "0", 0.0
    return payload


class TestHpoChartUrlAndProbes(unittest.TestCase):
    """Tests URL builders, SDK env setup, WID parsing, and readiness probes."""

    def test_chart_urls_env_and_wid_parsing(self) -> None:
        self.assertEqual(
            chart_e2e.build_study_chart_name(42),
            "experiments/42/charts/study-42-parallel-coordinates",
        )
        self.assertEqual(
            chart_e2e.build_list_charts_url("http://localhost:8080/", 42),
            "http://localhost:8080/v1/experiments/42/charts",
        )
        self.assertEqual(
            chart_e2e.build_chart_data_url("http://localhost:8080/", 42),
            "http://localhost:8080/v1/experiments/42/charts/study-42-parallel-coordinates:getData",
        )
        env = chart_e2e.build_sdk_env(
            "127.0.0.1:50051",
            "tok",
            user_email="study-controller@xmc.local",
            base_env={"PATH": "/bin"},
        )
        self.assertEqual(env["XMC_AUTH_TOKEN"], "tok")
        self.assertEqual(env["XMC_USER_EMAIL"], "study-controller@xmc.local")
        self.assertEqual(env["XMANAGER_INSECURE_GRPC"], "true")

        self.assertEqual(chart_e2e.parse_work_unit_wid("experiments/12/workUnits/7"), 7)
        for bad in ("experiments/12", "experiments/12/trials/7", "experiments/12/workUnits/abc"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                chart_e2e.parse_work_unit_wid(bad)

    def test_component_and_deployment_probes(self) -> None:
        comp = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        self.assertEqual(chart_e2e.component_condition_status(comp, "Ready"), "True")
        self.assertIsNone(chart_e2e.component_condition_status(comp, "Missing"))

        ready = {
            "metadata": {"generation": 2},
            "spec": {"replicas": 1},
            "status": {"observedGeneration": 2, "readyReplicas": 1, "availableReplicas": 1},
        }
        self.assertTrue(chart_e2e.is_deployment_ready(ready))
        self.assertEqual(chart_e2e.deployment_desired_replicas(ready), 1)
        self.assertFalse(chart_e2e.is_deployment_scaled_to_zero(ready))

        stale = copy.deepcopy(ready)
        stale["status"]["observedGeneration"] = 1
        self.assertFalse(chart_e2e.is_deployment_ready(stale))

        zero = {"spec": {"replicas": 0}, "status": {"replicas": 0}}
        self.assertFalse(chart_e2e.is_deployment_ready(zero))
        self.assertTrue(chart_e2e.is_deployment_scaled_to_zero(zero))
        self.assertEqual(chart_e2e.deployment_desired_replicas(zero, default=2), 2)
        draining = {"spec": {"replicas": 0}, "status": {"replicas": 1}}
        self.assertFalse(chart_e2e.is_deployment_scaled_to_zero(draining))


class TestClickHouseSqlSeedGeneration(unittest.TestCase):
    """Tests ClickHouse seed dataset invariants and SQL statement formatting."""

    def test_escape_string_and_utc_timestamp(self) -> None:
        self.assertEqual(chart_e2e.escape_clickhouse_string("a'b\\c"), "'a\\'b\\\\c'")
        self.assertRaises(ValueError, chart_e2e.escape_clickhouse_string, "bad\x00val")
        tz2 = datetime.timezone(datetime.timedelta(hours=2))
        aware = datetime.datetime(2026, 6, 15, 14, 0, 5, 123456, tzinfo=tz2)
        self.assertEqual(chart_e2e.format_clickhouse_timestamp(aware), "2026-06-15 12:00:05.123456")
        naive = datetime.datetime(2026, 6, 15, 12, 0, 5, 0)
        self.assertEqual(chart_e2e.format_clickhouse_timestamp(naive), "2026-06-15 12:00:05.000000")

    def test_seeded_rows_cover_dedup_replica_avg_zero_and_unmeasured_trial(self) -> None:
        rows = chart_e2e.build_seeded_metric_rows(42, _WIDS)
        self.assertNotIn(4, {r.work_unit_id for r in rows})
        t2_s10 = [r for r in rows if r.work_unit_id == 2 and r.step == 10]
        self.assertEqual({r.execution_id for r in t2_s10}, {1, 2})
        latest = [r for r in t2_s10 if r.execution_id == 2]
        self.assertEqual({r.replica_id for r in latest}, {"0", "1"})
        self.assertAlmostEqual(sum(r.metric_value for r in latest) / len(latest), 0.4)
        self.assertIn(0.0, [r.metric_value for r in rows if r.work_unit_id == 1])

        sql = chart_e2e.format_clickhouse_insert_sql(rows)
        header = (
            "INSERT INTO xmc_metrics (xid, work_unit_id, execution_id, job_name, "
            "replica_id, metric_name, metric_value, step, timestamp) VALUES"
        )
        self.assertTrue(sql.startswith(header) and sql.endswith(";"))
        self.assertIn(
            "(42, 2, 2, 'worker', '0', 'loss', 0.3, 10, '2026-06-15 12:00:40.000000')", sql
        )
        self.assertIn(
            "(42, 2, 2, 'worker', '1', 'loss', 0.5, 10, '2026-06-15 12:00:41.000000')", sql
        )
        script = chart_e2e.build_clickhouse_seed_script(rows)
        self.assertIn("CREATE TABLE IF NOT EXISTS xmc_metrics", script)
        self.assertIn(header, script)

    def test_sql_validation_rejects_empty_and_non_finite_values(self) -> None:
        self.assertRaises(ValueError, chart_e2e.format_clickhouse_insert_sql, [])
        self.assertRaises(ValueError, chart_e2e.build_seeded_metric_rows, 42, {"seeded-trial-1": 1})
        ts = datetime.datetime(2026, 6, 15, 12, 0, 0, tzinfo=datetime.UTC)
        for bad_val in (math.nan, math.inf, -math.inf):
            row = chart_e2e.ClickHouseMetricRow(1, 1, 1, "worker", "0", "loss", bad_val, 1, ts)
            with self.subTest(bad_val=bad_val), self.assertRaises(ValueError):
                chart_e2e.format_clickhouse_insert_sql([row])


class TestChartDataPayloadValidation(unittest.TestCase):
    """Tests chart provisioning detection and :getData payload verification."""

    def test_chart_is_provisioned(self) -> None:
        want = "experiments/42/charts/study-42-parallel-coordinates"
        self.assertTrue(chart_e2e.chart_is_provisioned({"charts": [{"name": want}]}, 42))
        self.assertFalse(chart_e2e.chart_is_provisioned({"charts": []}, 42))
        self.assertFalse(chart_e2e.chart_is_provisioned({"charts": [{"name": "other"}]}, 42))

    def test_validate_chart_data_handles_emit_unpopulated_false_and_true(self) -> None:
        trials = chart_e2e.build_seeded_trials()
        unsorted = {
            "seeded-trial-4": 4,
            "seeded-trial-2": 2,
            "seeded-trial-1": 1,
            "seeded-trial-3": 3,
        }
        expected = chart_e2e.expected_trajectories_for_wids(trials, unsorted)
        self.assertEqual([t.wid for t in expected], [1, 2, 3, 4])

        omitted = _valid_payload(42, emit_unpopulated=False)
        self.assertNotIn("wid", omitted)
        pc = omitted["plotsData"][0]["parallelCoordinatesData"]
        self.assertNotIn("minValue", pc["axes"][1]["integerRange"])
        self.assertNotIn("minValue", pc["objective"])
        self.assertNotIn("objectiveValue", pc["trajectories"][3])
        chart_e2e.validate_chart_data_response(omitted, 42, expected)
        chart_e2e.validate_chart_data_response(
            _valid_payload(42, emit_unpopulated=True), 42, expected
        )

    def test_validate_chart_data_rejects_mismatches(self) -> None:
        expected = chart_e2e.expected_trajectories_for_wids(chart_e2e.build_seeded_trials(), _WIDS)

        def _mut(fn: Any) -> dict[str, Any]:
            p = _valid_payload(42)
            fn(p)
            return p

        def _pc(p: dict[str, Any]) -> dict[str, Any]:
            return p["plotsData"][0]["parallelCoordinatesData"]

        cases = (
            ("wrong_name", _mut(lambda p: p.__setitem__("name", "experiments/42/charts/wrong"))),
            ("nonzero_wid", _mut(lambda p: p.__setitem__("wid", "7"))),
            ("missing_plot", _mut(lambda p: p.__setitem__("plotsData", []))),
            ("wrong_axis", _mut(lambda p: _pc(p)["axes"].reverse())),
            ("wrong_max", _mut(lambda p: _pc(p)["objective"].__setitem__("maxValue", 0.9))),
            ("wrong_min", _mut(lambda p: _pc(p)["objective"].__setitem__("minValue", 0.1))),
            (
                "stale_exec",
                _mut(lambda p: _pc(p)["trajectories"][1].__setitem__("objectiveValue", 0.05)),
            ),
            ("missing_zero_obj", _mut(lambda p: _pc(p)["trajectories"][0].pop("objectiveValue"))),
            (
                "unmeasured_has_obj",
                _mut(lambda p: _pc(p)["trajectories"][3].__setitem__("objectiveValue", 0.0)),
            ),
            (
                "missing_zero_param",
                _mut(lambda p: _pc(p)["trajectories"][0]["numericValues"].pop("layers")),
            ),
            (
                "wrong_trial_id",
                _mut(lambda p: _pc(p)["trajectories"][2].__setitem__("trialId", "bad")),
            ),
            (
                "wrong_cat",
                _mut(
                    lambda p: _pc(p)["trajectories"][1]["categoricalValues"].__setitem__(
                        "optimizer", "adam"
                    )
                ),
            ),
            ("missing_traj", _mut(lambda p: _pc(p)["trajectories"].pop())),
        )
        for name, bad_payload in cases:
            with self.subTest(case=name), self.assertRaises(AssertionError):
                chart_e2e.validate_chart_data_response(bad_payload, 42, expected)


class TestMockedClusterOperations(unittest.TestCase):
    """Tests mocked HTTP auth checks, study state checks, and controller pause/restore."""

    def test_auth_boundary_and_chart_fetch(self) -> None:
        base = "http://localhost:8080"
        for code in (401, 403):
            with patch.object(chart_e2e, "_http_get_json", return_value=(code, "denied")):
                chart_e2e.assert_unauthenticated_chart_data_rejected(base, 42)
        with patch.object(chart_e2e, "_http_get_json", return_value=(200, {})):
            self.assertRaises(
                AssertionError, chart_e2e.assert_unauthenticated_chart_data_rejected, base, 42
            )
        with patch.object(chart_e2e, "_http_get_json", return_value=(200, {"ok": 1})) as m_get:
            self.assertEqual(chart_e2e.fetch_authenticated_chart_data(base, 42, "adm"), {"ok": 1})
        self.assertEqual(m_get.call_args.kwargs["bearer_token"], "adm")
        with patch.object(chart_e2e, "_http_get_json", return_value=(403, "denied")):
            self.assertRaises(
                AssertionError, chart_e2e.fetch_authenticated_chart_data, base, 42, "adm"
            )

    def test_wait_for_auto_provisioned_chart_retries_until_present(self) -> None:
        responses: list[Any] = [
            urllib.error.URLError("refused"),
            http.client.RemoteDisconnected("reset"),
            TimeoutError("read timed out"),
            (503, "starting"),
            (200, {"charts": []}),
            (200, {"charts": [{"name": "experiments/42/charts/study-42-parallel-coordinates"}]}),
        ]
        with (
            patch.object(chart_e2e, "_http_get_json", side_effect=responses) as mock_get,
            patch("test.e2e.lib.polling.time.sleep", return_value=None),
        ):
            chart_e2e.wait_for_auto_provisioned_chart("http://localhost:8080", 42, "tok", 10.0)
        self.assertEqual(mock_get.call_count, 6)

    def test_assert_study_running(self) -> None:
        def _exp(exp_type: int = 2, launch: int = 1, active: int = 1) -> types.SimpleNamespace:
            return types.SimpleNamespace(
                experiment_type=exp_type,
                status=types.SimpleNamespace(launch_state=launch, active_state=active),
            )

        chart_e2e.assert_study_running(_exp())
        for bad in (_exp(exp_type=1), _exp(launch=2), _exp(active=2)):
            with self.assertRaises(AssertionError):
                chart_e2e.assert_study_running(bad)

    def test_paused_study_controller_restores_on_success_and_error(self) -> None:
        initial = json.dumps({"spec": {"replicas": 2}})
        scaled = json.dumps({"spec": {"replicas": 0}, "status": {"replicas": 0}})
        ok = subprocess.CompletedProcess(["kubectl"], 0, "", "")
        side_effects = [
            subprocess.CompletedProcess(["kubectl"], 0, initial, ""),
            ok,
            subprocess.CompletedProcess(["kubectl"], 0, scaled, ""),
            ok,
        ]
        with (
            patch.object(chart_e2e, "_kubectl", side_effect=side_effects) as mock_k,
            patch.object(chart_e2e, "wait_for_deployment_ready") as mock_wait,
        ):
            with chart_e2e.paused_study_controller("kind-xmc-e2e"):
                pass
        self.assertIn("--replicas=0", mock_k.call_args_list[1].args)
        self.assertIn("--replicas=2", mock_k.call_args_list[3].args)
        mock_wait.assert_called_once_with(
            "kind-xmc-e2e", chart_e2e.STUDY_CONTROLLER_DEPLOYMENT, timeout_seconds=180.0
        )

        err_effects = [
            subprocess.CompletedProcess(["kubectl"], 0, initial, ""),
            ok,
            subprocess.CompletedProcess(["kubectl"], 0, scaled, ""),
            subprocess.CompletedProcess(["kubectl"], 1, "", "restore error"),
        ]
        with (
            patch.object(chart_e2e, "_kubectl", side_effect=err_effects) as mock_k2,
            self.assertRaisesRegex(RuntimeError, "boom"),
        ):
            with chart_e2e.paused_study_controller("kind-xmc-e2e"):
                raise RuntimeError("boom")
        self.assertIn("--replicas=2", mock_k2.call_args_list[3].args)
        self.assertFalse(mock_k2.call_args_list[3].kwargs["check"])

        scale_fail_effects = [
            subprocess.CompletedProcess(["kubectl"], 0, initial, ""),
            ok,
            ok,
        ]
        with (
            patch.object(chart_e2e, "_kubectl", side_effect=scale_fail_effects) as mock_k3,
            patch.object(chart_e2e, "poll_until", side_effect=TimeoutError("scale poll failed")),
            self.assertRaisesRegex(TimeoutError, "scale poll failed"),
        ):
            with chart_e2e.paused_study_controller("kind-xmc-e2e"):
                raise AssertionError("body should not run")
        self.assertIn("--replicas=2", mock_k3.call_args_list[2].args)
        self.assertFalse(mock_k3.call_args_list[2].kwargs["check"])

    def test_seed_clickhouse_metrics_pipes_sql_to_clickhouse_pod(self) -> None:
        rows = chart_e2e.build_seeded_metric_rows(42, _WIDS)
        ok = subprocess.CompletedProcess(["kubectl"], 0, "", "")
        with patch.object(chart_e2e, "_kubectl", return_value=ok) as mock_k:
            chart_e2e.seed_clickhouse_metrics("kind-xmc-e2e", rows)
        self.assertEqual(
            mock_k.call_args.args[:4], ("kind-xmc-e2e", "exec", "deploy/clickhouse", "-i")
        )
        self.assertIn("INSERT INTO xmc_metrics", mock_k.call_args.kwargs["input_text"])

    def test_submit_study_via_sdk_uses_submit_study_config_outside_git_repo(self) -> None:
        # Strict spec ensures accessing experiment.experiment_id or experiment.package raises AttributeError.
        experiment = MagicMock(spec=["id", "add_and_wait"])
        experiment.id = 42
        push_dirs: list[str] = []
        experiment.add_and_wait.side_effect = lambda _: push_dirs.append(os.getcwd())

        xm_cloud_mod: Any = types.ModuleType("xm_cloud")
        xm_cloud_mod.create_experiment = MagicMock(
            return_value=MagicMock(__enter__=lambda _: experiment, __exit__=lambda *_: False)
        )
        xm_cloud_mod.param = lambda name: f"${{trial.{name}}}"
        xm_cloud_mod.KubernetesJobExecutor = lambda **kw: types.SimpleNamespace(**kw)
        xm_cloud_mod.WorkUnitSettings = lambda **kw: types.SimpleNamespace(**kw)
        xm_cloud_mod.SchedulingConstraints = lambda **kw: types.SimpleNamespace(**kw)
        xm_cloud_mod.study = lambda **kw: types.SimpleNamespace(**kw)

        xm_mod: Any = types.ModuleType("xmanager.xm")
        xm_mod.MiB = 1024 * 1024
        xm_mod.JobRequirements = lambda **kw: types.SimpleNamespace(**kw)
        xm_mod.Job = lambda **kw: types.SimpleNamespace(**kw)
        executables_mod: Any = types.ModuleType("xmanager.xm_local.executables")
        executables_mod.GoogleContainerRegistryImage = MagicMock(
            side_effect=lambda **kw: types.SimpleNamespace(**kw)
        )
        study_pb2_mod: Any = types.ModuleType(
            "xmanager_cloud.experiment_state_server.proto.study_pb2"
        )
        study_pb2_mod.ParameterSpec = type(
            "ParameterSpec", (types.SimpleNamespace,), {"LOG": 2, "LINEAR": 1}
        )
        study_pb2_mod.MetricSpec = type("MetricSpec", (types.SimpleNamespace,), {"MINIMIZE": 2})
        for cls_name in (
            "StudyConfig",
            "DoubleValueSpec",
            "IntegerValueSpec",
            "DiscreteValueSpec",
            "CategoricalValueSpec",
        ):
            setattr(study_pb2_mod, cls_name, types.SimpleNamespace)

        modules = {
            "xm_cloud": xm_cloud_mod,
            "xmanager": types.ModuleType("xmanager"),
            "xmanager.xm": xm_mod,
            "xmanager.xm_local": types.ModuleType("xmanager.xm_local"),
            "xmanager.xm_local.executables": executables_mod,
            "xmanager_cloud": types.ModuleType("xmanager_cloud"),
            "xmanager_cloud.experiment_state_server": types.ModuleType(
                "xmanager_cloud.experiment_state_server"
            ),
            "xmanager_cloud.experiment_state_server.proto": types.ModuleType(
                "xmanager_cloud.experiment_state_server.proto"
            ),
            "xmanager_cloud.experiment_state_server.proto.study_pb2": study_pb2_mod,
        }
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp_path = os.path.realpath(tmp.name)
        cwd = os.getcwd()
        with (
            patch.dict(
                os.environ,
                {"PATH": os.environ["PATH"], "GIT_CEILING_DIRECTORIES": tmp_path},
                clear=True,
            ),
            patch.object(tempfile, "tempdir", tmp_path),
            patch.dict(sys.modules, modules),
        ):
            xid = chart_e2e._submit_study_via_sdk("hpo-seeded-chart-s4-1")

        self.assertEqual(xid, 42)
        executables_mod.GoogleContainerRegistryImage.assert_called_once_with(
            name="busybox", image_path=E2E_IMAGE
        )
        self.assertEqual(len(push_dirs), 1)
        self.assertNotEqual(push_dirs[0], cwd)
        self.assertEqual(os.getcwd(), cwd)


class QueryChartDataE2EHelpersTest(unittest.TestCase):
    """Tests multi-work-unit charts:queryData helpers in test_hpo_chart_e2e."""

    def test_url_and_body_builders(self) -> None:
        self.assertEqual(
            chart_e2e.build_query_chart_data_url("https://xmc.local/", 42),
            "https://xmc.local/v1/experiments/42/charts:queryData",
        )
        body = chart_e2e.build_query_chart_data_body(
            ["experiments/42/workUnits/2", "experiments/42/workUnits/1"]
        )
        self.assertEqual(
            body,
            {
                "plot": {
                    "plotId": "compare",
                    "type": "SCATTER",
                    "data": {
                        "metrics": ["loss"],
                        "workUnits": ["experiments/42/workUnits/2", "experiments/42/workUnits/1"],
                    },
                }
            },
        )

    def test_validate_query_chart_data_response_accepts_seeded_series(self) -> None:
        wids = {"seeded-trial-1": 1, "seeded-trial-2": 2, "seeded-trial-3": 3, "seeded-trial-4": 4}
        expected = chart_e2e.expected_step_series_for_wids(wids)
        payload = {
            "xid": "42",
            "plotsData": [
                {
                    "plotId": "compare",
                    "type": "SCATTER",
                    "scatterSeries": {
                        "metricName": "loss",
                        "workUnitId": "2",
                        "xid": "42",
                        "mixedExecutions": True,
                        "points": [
                            {"step": "10", "avgValue": 0.4},
                            {"step": "20", "avgValue": 0.6},
                        ],
                    },
                },
                {
                    "plotId": "compare",
                    "type": "SCATTER",
                    "scatterSeries": {
                        "metricName": "loss",
                        "workUnitId": "1",
                        "xid": "42",
                        "points": [
                            {"step": "1", "avgValue": 0.4},
                            {"step": "2"},
                        ],
                    },
                },
                {
                    "plotId": "compare",
                    "type": "SCATTER",
                    "scatterSeries": {"metricName": "loss", "workUnitId": "4", "xid": "42"},
                },
                {
                    "plotId": "compare",
                    "type": "SCATTER",
                    "scatterSeries": {
                        "metricName": "loss",
                        "workUnitId": "3",
                        "xid": "42",
                        "points": [{"step": "5", "avgValue": 0.8}],
                    },
                },
            ],
        }
        chart_e2e.validate_query_chart_data_response(payload, 42, expected)

    def test_validate_query_chart_data_response_rejects_mismatches(self) -> None:
        expected = (chart_e2e.ExpectedStepSeries(2, ((10, 0.4),), False, True),)
        bad_payloads: list[dict[str, Any]] = [
            {"name": "charts/saved", "xid": "42", "plotsData": []},
            {"xid": "99", "plotsData": []},
            {"xid": "42", "plotsData": []},
            {
                "xid": "42",
                "plotsData": [
                    {
                        "type": "SCATTER",
                        "scatterSeries": {
                            "metricName": "loss",
                            "workUnitId": "2",
                            "xid": "42",
                            "points": [{"step": "10", "avgValue": 0.4}],
                        },
                    }
                ],
            },
        ]
        for bad in bad_payloads:
            with self.assertRaises(AssertionError):
                chart_e2e.validate_query_chart_data_response(bad, 42, expected)

    def test_http_query_wrappers(self) -> None:
        wus = ["experiments/42/workUnits/2"]
        for code in (401, 403):
            with patch.object(chart_e2e, "_http_post_json", return_value=(code, "denied")):
                chart_e2e.assert_unauthenticated_query_chart_data_rejected("http://xmc", 42, wus)
        with patch.object(chart_e2e, "_http_post_json", return_value=(200, {})):
            with self.assertRaises(AssertionError):
                chart_e2e.assert_unauthenticated_query_chart_data_rejected("http://xmc", 42, wus)
        with patch.object(
            chart_e2e, "_http_post_json", return_value=(200, {"xid": "42"})
        ) as mock_post:
            got = chart_e2e.query_authenticated_chart_data("http://xmc", 42, wus, "tok")
            self.assertEqual(got, {"xid": "42"})
            mock_post.assert_called_once()
        with patch.object(chart_e2e, "_http_post_json", return_value=(500, "err")):
            with self.assertRaises(AssertionError):
                chart_e2e.query_authenticated_chart_data("http://xmc", 42, wus, "tok")


if __name__ == "__main__":
    unittest.main()
