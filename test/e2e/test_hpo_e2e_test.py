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

"""Unit tests for test_hpo_e2e.py helper logic."""

from __future__ import annotations

import json
import subprocess
import sys
import types
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from test.e2e import test_hpo_e2e as hpo
from test.e2e.lib.jobset_verifier import E2E_IMAGE


def _fake_study(
    *,
    exp_type: int = 2,
    budget: int = 1000,
    has_tpl: bool = True,
    args: list[str] | None = None,
    sev: int = hpo.WARNING_SEVERITY,
    msg_text: str | None = None,
) -> types.SimpleNamespace:
    ns = types.SimpleNamespace
    job_args = ["sh", "-c", "echo lr=${trial.lr}"] if args is None else args
    spec = ns(docker_image=E2E_IMAGE, args_list=job_args)
    exe = ns(jobset=ns(jobs=[ns(spec=spec)]))
    cfg = ns(
        max_trial_budget=budget,
        trial_template=ns(executable=exe),
        HasField=lambda f: f == "trial_template" and has_tpl,
    )
    default_msg = f"{hpo.CLAMP_WARNING_SUBSTRING}; uses experimental components: hpo, vizier"
    msg = ns(severity=sev, user_facing_text=default_msg if msg_text is None else msg_text)
    return ns(experiment_type=exp_type, study_config=cfg, status=ns(structured_status_message=msg))


class TestHpoE2EHelpers(unittest.TestCase):
    """Tests for pure and mocked helper functions in test_hpo_e2e.py."""

    def test_sdk_env_conditions_and_cel_rejection(self) -> None:
        env = hpo.build_hpo_sdk_env("127.0.0.1:50051", "tok", base_env={"PATH": "/bin"})
        want = {
            "XMANAGER_ENDPOINT": "127.0.0.1:50051",
            "XMANAGER_INSECURE_GRPC": "true",
            "XMC_AUTH_TOKEN": "tok",
            "XMC_USER_EMAIL": "admin@xmc.local",
            "XMC_DOMAIN": "localhost:8080",
        }
        self.assertLessEqual(want.items(), env.items())

        conds = [
            {"type": "Ready", "status": "True"},
            {"type": "DependenciesReady", "status": "False"},
        ]
        comp = {"status": {"conditions": conds}}
        self.assertEqual(hpo.component_condition_status(comp, "Ready"), "True")
        self.assertEqual(hpo.component_condition_status(comp, "DependenciesReady"), "False")
        self.assertIsNone(hpo.component_condition_status(comp, "Missing"))

        manifest = hpo.unacknowledged_experimental_component_yaml()
        self.assertIn("stability: EXPERIMENTAL", manifest)
        self.assertNotIn("acknowledgeExperimental", manifest)

        rej = subprocess.CompletedProcess(["kubectl"], 1, "", "acknowledgeExperimental required")
        with patch.object(hpo, "_kubectl", return_value=rej) as mock_k:
            hpo.assert_cel_rejects_unacknowledged_experimental("kind-xmc-e2e")
        self.assertIn("--dry-run=server", mock_k.call_args.args)
        ok = subprocess.CompletedProcess(["kubectl"], 0, "", "")
        with patch.object(hpo, "_kubectl", return_value=ok):
            self.assertRaises(
                AssertionError, hpo.assert_cel_rejects_unacknowledged_experimental, "kind-xmc-e2e"
            )

    def test_assert_study_persisted_validates_all_invariants(self) -> None:
        hpo.assert_study_persisted(_fake_study())
        for name, bad in (
            ("type", _fake_study(exp_type=1)),
            ("budget", _fake_study(budget=5000)),
            ("template", _fake_study(has_tpl=False)),
            ("placeholder", _fake_study(args=["--lr=0.01"])),
            ("severity", _fake_study(sev=20)),
            ("clamp", _fake_study(msg_text="uses experimental components: hpo, vizier")),
            ("exp", _fake_study(msg_text=hpo.CLAMP_WARNING_SUBSTRING)),
        ):
            with self.subTest(case=name), self.assertRaises(AssertionError):
                hpo.assert_study_persisted(bad)

    def test_vizier_probe_reconcile_ticks_and_allowed_emails(self) -> None:
        raw = '[{"name": "owners/xmc/studies/study-7", "display_name": "study-7"}]\n'
        proc = subprocess.CompletedProcess(["kubectl"], 0, raw, "")
        with patch.object(hpo, "_kubectl", return_value=proc) as mock_k:
            studies = hpo.read_vizier_studies("kind-xmc-e2e")
        self.assertEqual(
            studies, [{"name": "owners/xmc/studies/study-7", "display_name": "study-7"}]
        )
        want = ("kind-xmc-e2e", "exec", "deploy/vizier", "-i", "--", "python", "-", "owners/xmc")
        self.assertEqual(mock_k.call_args.args, want)
        self.assertRaises(ValueError, hpo.parse_vizier_studies_json, '{"not": "a list"}')

        logs = (
            "INFO Registered active study in Vizier vizier_study=owners/xmc/studies/study-42\n"
            "INFO Registered active study in Vizier vizier_study=owners/xmc/studies/study-99\n"
            "INFO Registered active study in Vizier vizier_study=owners/xmc/studies/study-42\n"
        )
        self.assertEqual(hpo.count_study_reconcile_ticks(logs, 42), 2)
        self.assertEqual(hpo.count_study_reconcile_ticks(logs, 7), 0)

        env_item = {"name": "ALLOWED_EMAILS", "value": "admin@xmc.local, viewer@xmc.local"}
        deploy = {"spec": {"template": {"spec": {"containers": [{"env": [env_item]}]}}}}
        self.assertEqual(
            hpo.extract_allowed_emails_from_deployment(deploy),
            ["admin@xmc.local", "viewer@xmc.local"],
        )

    def test_submit_study_via_sdk_delegates_to_shared_helper(self) -> None:
        ns = types.SimpleNamespace
        study_pb2 = ns(
            ParameterSpec=type("ParameterSpec", (ns,), {"LOG": 2}),
            DoubleValueSpec=ns,
            MetricSpec=type("MetricSpec", (ns,), {"MINIMIZE": 2}),
            StudyConfig=ns,
        )
        modules = {
            "xm_cloud": ns(param=lambda p: f"${{trial.{p}}}"),
            "xmanager": ns(xm=ns(Job=ns)),
            "xmanager_cloud.experiment_state_server.proto": ns(study_pb2=study_pb2),
        }
        with (
            patch.dict(sys.modules, modules),
            patch.object(hpo, "submit_study_config", return_value=9) as submit,
        ):
            self.assertEqual(hpo._submit_study_via_sdk("t", 5000), 9)

        title, cfg, build_job = submit.call_args.args
        self.assertEqual((title, cfg.max_trial_budget), ("t", 5000))
        job = build_job("exe", "executor")
        self.assertEqual((job.executable, job.executor), ("exe", "executor"))
        self.assertIn("lr=${trial.lr}", job.args[2])


class _FakeRpcError(Exception):
    """Stands in for ``grpc.RpcError`` with a fixed status code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self._code = code

    def code(self) -> str:
        return self._code


class TestControllerIdentityBoundaries(unittest.TestCase):
    """Tests for assert_controller_identity_boundaries."""

    def setUp(self) -> None:
        self.ess = MagicMock()
        self.ess.get_experiment.return_value = _fake_study()
        self.ess.create_work_unit.side_effect = _FakeRpcError("FAILED_PRECONDITION")
        self.ess.update_experiment_launch_state.side_effect = _FakeRpcError("FAILED_PRECONDITION")
        self.stub = MagicMock()
        self.stub.BatchCreateWorkUnits.side_effect = _FakeRpcError("PERMISSION_DENIED")

    def _run(self, allowed_emails: str = "admin@xmc.local") -> None:
        ns = types.SimpleNamespace
        api = MagicMock()
        api.ExperimentStateGRpcApi.return_value.__enter__.return_value = self.ess
        api.ExperimentStateGRpcApi.return_value.__exit__.return_value = False
        codes = ns(FAILED_PRECONDITION="FAILED_PRECONDITION", PERMISSION_DENIED="PERMISSION_DENIED")
        proto = ns(
            api_pb2=ns(
                GetExperimentRequest=ns,
                CreateWorkUnitRequest=ns,
                UpdateExperimentLaunchStateRequest=ns,
                BatchCreateWorkUnitsRequest=ns,
            ),
            api_pb2_grpc=ns(ExperimentStateServiceStub=lambda _: self.stub),
            status_pb2=ns(ExperimentStatus=ns(COMPLETED=2)),
            work_unit_pb2=ns(WorkUnit=type("WorkUnit", (ns,), {"STANDARD": 1})),
        )
        modules: dict[str, Any] = {
            "grpc": ns(RpcError=_FakeRpcError, StatusCode=codes),
            "google.protobuf": ns(struct_pb2=MagicMock()),
            "xmanager_cloud.experiment_state_server": ns(
                experiment_state_api=api, grpc_auth=MagicMock()
            ),
            "xmanager_cloud.experiment_state_server.proto": proto,
        }
        env = [{"name": "ALLOWED_EMAILS", "value": allowed_emails}]
        deploy = {"spec": {"template": {"spec": {"containers": [{"env": env}]}}}}
        proc = subprocess.CompletedProcess(["kubectl"], 0, json.dumps(deploy), "")
        with patch.dict(sys.modules, modules), patch.object(hpo, "_kubectl", return_value=proc):
            hpo.assert_controller_identity_boundaries("ctx", "127.0.0.1:50051", 7)

    def test_sends_complete_work_unit_to_reach_study_rule(self) -> None:
        self._run()

        self.assertEqual(self.ess.get_experiment.call_args.args[0].name, "experiments/7")
        req = self.ess.create_work_unit.call_args.args[0]
        want = self.ess.get_experiment.return_value.study_config.trial_template.executable
        self.assertEqual(req.parent, "experiments/7")
        self.assertIs(req.work_unit.executable, want)
        self.assertEqual(req.work_unit.work_unit_type, 1)

        launch = self.ess.update_experiment_launch_state.call_args.args[0]
        self.assertEqual((launch.name, launch.launch_state), ("experiments/7", 2))

        self.stub.BatchCreateWorkUnits.assert_called_once()
        batch = self.stub.BatchCreateWorkUnits.call_args.args[0]
        self.assertEqual(batch.parent, "experiments/7")
        self.assertEqual(
            [(r.parent, r.work_unit.trial_id) for r in batch.requests],
            [("experiments/7", "unauthorized-trial-1")],
        )

    def test_rejects_controller_in_allowed_emails(self) -> None:
        with self.assertRaisesRegex(AssertionError, "must be omitted"):
            self._run(f"admin@xmc.local,{hpo.DEFAULT_STUDY_CONTROLLER_USER}")

    def test_rejects_unexpected_status_code(self) -> None:
        self.ess.create_work_unit.side_effect = _FakeRpcError("INVALID_ARGUMENT")
        with self.assertRaisesRegex(AssertionError, "got INVALID_ARGUMENT"):
            self._run()

    def test_rejects_unexpected_success(self) -> None:
        self.stub.BatchCreateWorkUnits.side_effect = None
        with self.assertRaisesRegex(AssertionError, "but call succeeded"):
            self._run()


class TestHpoScenarioSelection(unittest.TestCase):
    """Tests for --scenario CLI parsing and bayesian scenario dispatch."""

    def test_parse_scenario_and_bayesian_dispatch(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(hpo.parse_scenario([]), hpo.SCENARIO_WALKING_SKELETON)
        with patch.dict("os.environ", {"XMC_HPO_E2E_SCENARIO": "bayesian"}, clear=True):
            self.assertEqual(hpo.parse_scenario([]), hpo.SCENARIO_BAYESIAN)
            self.assertEqual(hpo.parse_scenario(["--scenario", "all"]), hpo.SCENARIO_ALL)
        ep, ns = MagicMock(), types.SimpleNamespace
        m_cel, m_s13, m_bay, m_neg = (MagicMock() for _ in range(4))
        ep.__enter__.return_value, ep.__exit__.return_value = "127.0.0.1:50051", False
        mods = {
            "xmanager_cloud.experiment_state_server": ns(
                experiment_state_api=ns(ExperimentStateGRpcApi=MagicMock())
            ),
            "xmanager_cloud.experiment_state_server.proto": ns(api_pb2=ns()),
        }
        kw = {
            "wait_for_component": MagicMock(),
            "resolve_grpc_endpoint": MagicMock(return_value=ep),
            "assert_cel_rejects_unacknowledged_experimental": m_cel,
            "run_s1_3_scenarios": m_s13,
            "run_bayesian_measured_scenario": m_bay,
            "verify_s1_1_negative_gates": m_neg,
        }
        with patch.dict(sys.modules, mods), patch.dict("os.environ", {"XMC_AUTH_TOKEN": "t"}):
            with patch.multiple(hpo, **kw):
                hpo.run_hpo_e2e(scenario=hpo.SCENARIO_BAYESIAN)
        self.assertFalse(any(m.called for m in (m_cel, m_s13, m_neg)))
        m_bay.assert_called_once_with(hpo.DEFAULT_KUBE_CONTEXT, "127.0.0.1:50051")


if __name__ == "__main__":
    unittest.main()
