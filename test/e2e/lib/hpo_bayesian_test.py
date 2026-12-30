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

"""Unit tests for the M2 / HPO-11 measured Bayesian HPO KinD E2E scenario."""

from __future__ import annotations

import json
import sys
import types
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from test.e2e.lib import hpo_bayesian as hb, hpo_deployer as hd, hpo_s1_3 as hs
from test.e2e.testdata.hpo_trial import trial_worker as tw

_NS = types.SimpleNamespace


def _wu(w: int, t: str, x: float, y: float) -> _NS:
    n = f"experiments/7/workUnits/{w}"
    ex = _NS(execution_id=1, name=f"{n}/executions/1", status=_NS(state=10))
    return _NS(name=n, trial_id=t, parameters={"x": x, "y": y}, current_work_unit_execution=ex)


def _tr(t: str, loss: float, gp: bool = False, step: int = 2) -> dict[str, Any]:
    d = {"id": t, "state": "SUCCEEDED", "step_count": step, "metrics": {"loss": loss}}
    return {**d, "metadata_namespaces": [hb.GP_METADATA_NAMESPACE] if gp else []}


def _rows(wus: list[_NS], xid: int = 7) -> list[dict[str, Any]]:
    b = {"xid": xid, "execution_id": 1, "job_name": "trainer", "metric_name": "loss"}
    return [
        {**b, "work_unit_id": w.trial_id, "replica_id": r, "metric_value": v, "step": s}
        for w in wus
        for r in ("0", "1")
        for s, v in tw.replica_step_values(w.parameters["x"], w.parameters["y"], r)
    ]


class _MS(_NS):
    MINIMIZE = 1


def _sdk_mods(api: Any = None) -> dict[str, Any]:
    ctx = MagicMock()
    ctx.__enter__.return_value, ctx.__exit__.return_value = MagicMock(), False
    sp = _NS(DoubleValueSpec=_NS, ParameterSpec=_NS, MetricSpec=_MS, StudyConfig=_NS)
    ess = _NS(get_experiment_state_api=lambda: api, ExperimentStateGRpcApi=lambda **_kw: ctx)
    xmc = _NS(
        get_experiment=MagicMock(return_value=_NS(study_result="ok")),
        StudyResultStatus=_NS(BEST_TRIAL_FOUND="BEST"),
    )
    return {
        "xm_cloud": xmc,
        "xmanager": _NS(xm=_NS(Job=_NS)),
        "xmanager_cloud.experiment_state_server": _NS(experiment_state_api=ess),
        "xmanager_cloud.experiment_state_server.proto": _NS(study_pb2=sp),
    }


class TestHpoBayesianValidators(unittest.TestCase):
    """Tests for pure ClickHouse, Vizier, and SDK winner validators."""

    def test_clickhouse_and_vizier_validators(self) -> None:
        wus = [_wu(1, "1", 0.3, -0.5), _wu(2, "2", 1.0, 0.5)]
        parsed = hb.parse_clickhouse_jsonl("\n".join(json.dumps(r) for r in _rows(wus)) + "\n")
        hb.assert_clickhouse_trial_rows(parsed, 7, wus)
        self.assertRaises(ValueError, hb.parse_clickhouse_jsonl, "[1]\n")
        self.assertRaises(AssertionError, hb.assert_clickhouse_trial_rows, parsed[:-1], 7, wus)
        bad = [{**parsed[0], "metric_value": 99.0}, *parsed[1:]]
        self.assertRaises(AssertionError, hb.assert_clickhouse_trial_rows, bad, 7, wus)

        o1, o2 = tw.compute_objective(0.3, -0.5), tw.compute_objective(1.0, 0.5)
        vp = hs.parse_vizier_trials_json(json.dumps([_tr("1", o1), _tr("2", o2, gp=True)]))
        hb.assert_bayesian_vizier_trials(vp, wus)
        for bv in (
            [_tr("1", o1), _tr("2", o2)],
            [_tr("1", 9.9), _tr("2", o2, True)],
            [_tr("1", o1, step=1), _tr("2", o2, True)],
        ):
            self.assertRaises(AssertionError, hb.assert_bayesian_vizier_trials, bv, wus)

    def test_winner_fresh_client_and_scenario(self) -> None:
        wus3 = [_wu(5, "5", 0.3, -0.5), _wu(1, "1", 0.3, -0.5), _wu(3, "3", 1.5, 1.5)]
        w, fn = hb.compute_expected_winner(wus3), hb.assert_persisted_winner
        self.assertEqual((w.work_unit_id, w.trial_id, w.step), (1, "1", tw.FINAL_STEP))
        p = {"x": 0.3, "y": -0.5}
        best = _NS(work_unit_id=1, trial_id="1", objective_value=0.2, step=2, parameters=p)
        fn(_NS(status="BEST", best_trial=best), w, "BEST")
        self.assertRaises(AssertionError, fn, _NS(status="PENDING", best_trial=None), w, "BEST")

        api = MagicMock()
        with patch.dict(sys.modules, _sdk_mods(api)):
            self.assertEqual(hb.read_study_result_fresh_client(42), ("ok", "BEST"))
        api.close.assert_called_once_with()

        wus = [_wu(i, str(i), 0.3, -0.5) for i in range(1, 8)]
        exp = _NS(status=_NS(launch_state=2, active_state=2, study_finalization_pending=False))
        ch_out = "\n".join(json.dumps(r) for r in _rows(wus, 9))
        vz = [_tr(str(i), 0.2, gp=(i == 7)) for i in range(1, 8)]
        m_sub, jsets = (
            MagicMock(return_value=9),
            [{"metadata": {"name": f"j{i}"}} for i in range(7)],
        )
        m_k = MagicMock(side_effect=[_NS(stdout=ch_out), _NS(stdout=""), _NS(stdout="")])
        res = (_NS(status="BEST", best_trial=best), "BEST")
        with (
            patch.dict(sys.modules, _sdk_mods()),
            patch.multiple(
                hs,
                submit_study_config=m_sub,
                wait_finalized=lambda *_a, **_kw: (exp, wus),
                list_study_jobsets=lambda *_a: jsets,
                assert_no_pending_redis_tick=MagicMock(),
                read_vizier_trials=lambda *_a: vz,
                kubectl=m_k,
            ),
            patch.object(hb, "read_study_result_fresh_client", return_value=res),
        ):
            hb.run_bayesian_measured_scenario("kind-c", "127.0.0.1:50051")
        cfg, bj = m_sub.call_args.args[1], m_sub.call_args.args[2]
        got = (cfg.algorithm, cfg.max_trial_budget, cfg.max_parallel_trials)
        self.assertEqual(got, ("DEFAULT", 7, 1))
        self.assertEqual(m_sub.call_args.kwargs["replicas"], 2)
        self.assertEqual(bj("e", "x").env_vars, {"XMC_GATEWAY_URL": hd.INGESTION_GATEWAY_URL})
        self.assertEqual(m_k.call_args_list[-1].kwargs, {"timeout": 190.0})


if __name__ == "__main__":
    unittest.main()
