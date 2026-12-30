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

"""Unit tests for S1.3 walking-skeleton HPO KinD E2E validators and probes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

from test.e2e.lib import hpo_s1_3 as s13


def _fake_wu(
    wid: int,
    trial_id: str,
    state: int = 10,
    params: dict[str, Any] | None = None,
    xid: int = 7,
) -> types.SimpleNamespace:
    ns = types.SimpleNamespace
    return ns(
        name=f"experiments/{xid}/workUnits/{wid}",
        trial_id=trial_id,
        parameters=params or {},
        current_work_unit_execution=ns(status=ns(state=state)),
    )


def _fake_exp(
    *,
    launch: int = s13.LAUNCH_STATE_COMPLETED,
    active: int = s13.ACTIVE_STATE_INACTIVE,
    pending: bool = False,
) -> types.SimpleNamespace:
    ns = types.SimpleNamespace
    return ns(
        status=ns(launch_state=launch, active_state=active, study_finalization_pending=pending)
    )


def _fake_jobset(
    name: str,
    replicated_jobs: list[dict[str, Any]],
    wid: str = "1",
) -> dict[str, Any]:
    return {
        "metadata": {"name": name, "labels": {"xmc.google.com/work-unit-id": wid}},
        "spec": {
            "replicatedJobs": [
                {"template": {"spec": {"template": {"spec": pod_spec}}}}
                for pod_spec in replicated_jobs
            ]
        },
    }


class TestHpoS13Validators(unittest.TestCase):
    """Tests for pure S1.3 assertion and parsing helpers."""

    def test_format_trial_param_value_and_extract_params(self) -> None:
        self.assertEqual(s13.format_trial_param_value(16.0), "16")
        self.assertEqual(s13.format_trial_param_value(-0.0), "0")
        self.assertEqual(s13.format_trial_param_value(32), "32")
        self.assertEqual(s13.format_trial_param_value(0.01), "0.01")
        self.assertEqual(s13.format_trial_param_value(0.012345678901234567), "0.012345678901234567")
        self.assertEqual(s13.format_trial_param_value(1000000.5), "1.0000005e+06")
        self.assertEqual(s13.format_trial_param_value(-1000000.5), "-1.0000005e+06")
        self.assertEqual(s13.format_trial_param_value(1e-5), "1e-05")
        self.assertEqual(s13.format_trial_param_value("adam"), "adam")
        for bad in (True, None, float("nan"), float("inf")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                s13.format_trial_param_value(bad)

        wu = _fake_wu(1, "1", params={"bs": 16.0, "opt": "adam"})
        self.assertEqual(s13.extract_work_unit_params(wu), {"bs": "16", "opt": "adam"})

        # Protobuf-like Struct.fields extraction.
        ns = types.SimpleNamespace
        num_val = ns(WhichOneof=lambda _: "number_value", number_value=32.0)
        str_val = ns(WhichOneof=lambda _: "string_value", string_value="sgd")
        proto_wu = ns(parameters=ns(fields={"bs": num_val, "opt": str_val}))
        self.assertEqual(s13.extract_work_unit_params(proto_wu), {"bs": "32", "opt": "sgd"})

    def test_concurrency_bound_pass_and_fail(self) -> None:
        two_active = [
            _fake_wu(1, "1", state=4),  # RUNNING
            _fake_wu(2, "2", state=2),  # SCHEDULING
            _fake_wu(3, "3", state=10),  # COMPLETED
            _fake_wu(4, "4", state=11),  # FAILED
            _fake_wu(5, "5", state=8),  # STOPPED
        ]
        self.assertEqual(s13.count_active_work_units(two_active), 2)
        s13.assert_trial_concurrency_bound(two_active, max_parallel=2)

        three_active = [*two_active, _fake_wu(6, "6", state=1)]  # INITIALIZING
        self.assertEqual(s13.count_active_work_units(three_active), 3)
        with self.assertRaises(AssertionError):
            s13.assert_trial_concurrency_bound(three_active, max_parallel=2)

    def test_distinct_trials_and_jobsets(self) -> None:
        wus = [_fake_wu(i, str(i)) for i in range(1, 6)]
        jss = [_fake_jobset(f"js-{i}", [{"containers": []}], str(i)) for i in range(1, 6)]
        s13.assert_distinct_trials_and_jobsets(wus, jss, expected_count=5)

        dup_trial = [*wus[:4], _fake_wu(5, "1")]
        with self.assertRaises(AssertionError):
            s13.assert_distinct_trials_and_jobsets(dup_trial, jss, expected_count=5)

        dup_wu = [*wus[:4], _fake_wu(1, "5")]
        with self.assertRaises(AssertionError):
            s13.assert_distinct_trials_and_jobsets(dup_wu, jss, expected_count=5)

        dup_js = [*jss[:4], _fake_jobset("js-1", [{"containers": []}], "5")]
        with self.assertRaises(AssertionError):
            s13.assert_distinct_trials_and_jobsets(wus, dup_js, expected_count=5)

        with self.assertRaises(ValueError):
            s13.work_unit_id_from_name("invalid/name")

    def test_study_finalization_state_helpers(self) -> None:
        finalized = _fake_exp(
            launch=s13.LAUNCH_STATE_COMPLETED, active=s13.ACTIVE_STATE_INACTIVE, pending=False
        )
        self.assertTrue(s13.is_study_finalized(finalized))
        self.assertFalse(s13.is_study_inactive_pending_finalization(finalized))
        s13.assert_study_finalized(finalized)

        pending = _fake_exp(
            launch=s13.LAUNCH_STATE_COMPLETED, active=s13.ACTIVE_STATE_INACTIVE, pending=True
        )
        self.assertFalse(s13.is_study_finalized(pending))
        self.assertTrue(s13.is_study_inactive_pending_finalization(pending))
        with self.assertRaises(AssertionError):
            s13.assert_study_finalized(pending)

        active = _fake_exp(
            launch=s13.LAUNCH_STATE_LAUNCHING, active=s13.ACTIVE_STATE_ACTIVE, pending=False
        )
        self.assertFalse(s13.is_study_finalized(active))
        self.assertFalse(s13.is_study_inactive_pending_finalization(active))

    def test_vizier_trials_parser_and_assertions(self) -> None:
        raw = json.dumps(
            [
                {
                    "id": "1",
                    "state": "SUCCEEDED",
                    "infeasible_reason": "",
                    "metrics": {"loss": 0.0},
                },
                {
                    "id": "2",
                    "state": "COMPLETED",
                    "infeasible_reason": "",
                    "metrics": {"loss": 0.0},
                },
                {
                    "id": "3",
                    "state": "INFEASIBLE",
                    "infeasible_reason": "work unit failed",
                    "metrics": {},
                },
            ]
        )
        trials = s13.parse_vizier_trials_json(raw)
        with self.assertRaises(AssertionError):
            s13.assert_vizier_trials_reported(trials, expected_count=3, metric_id="loss")
        s13.assert_vizier_trials_reported(
            trials, expected_count=3, metric_id="loss", allow_infeasible=True
        )
        s13.assert_vizier_trials_reported(trials[:2], expected_count=2, metric_id="loss")
        s13.assert_all_work_units_completed([_fake_wu(1, "1", state=10)])
        with self.assertRaises(AssertionError):
            s13.assert_all_work_units_completed([_fake_wu(1, "1", state=11)])

        with self.assertRaises(ValueError):
            s13.parse_vizier_trials_json('{"not": "list"}')
        with self.assertRaises(AssertionError):
            s13.assert_vizier_trials_reported(
                trials, expected_count=5, metric_id="loss", allow_infeasible=True
            )
        with self.assertRaises(AssertionError):
            s13.assert_vizier_trials_reported(
                trials, expected_count=3, metric_id="accuracy", allow_infeasible=True
            )
        measured = [{"id": "1", "state": "SUCCEEDED", "metrics": {"loss": s13.TRIAL_LOSS}}]
        s13.assert_vizier_trials_reported(measured, 1, "loss", expected_value=s13.TRIAL_LOSS)
        with self.assertRaisesRegex(AssertionError, "reported loss=0.0, expected 0.25"):
            s13.assert_vizier_trials_reported(trials[:1], 1, "loss", expected_value=s13.TRIAL_LOSS)
        active_trial = [{"id": "1", "state": "ACTIVE", "infeasible_reason": "", "metrics": {}}]
        with self.assertRaises(AssertionError):
            s13.assert_vizier_trials_reported(active_trial, expected_count=1, metric_id="loss")

    def test_log_loss_command_expands_ids_and_propagates_failure(self) -> None:
        env = {"XMC_XID": "7", "XMC_WORK_UNIT_ID": "2", "XMC_EXECUTION_ID": "3"}
        stub = 'wget() { for a in "$@"; do echo "$a"; done; return 1; }; '
        proc = subprocess.run(
            ["/bin/sh", "-c", stub + s13.log_loss_command()],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        args = proc.stdout.splitlines()
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(args[-1], f"http://{s13.CLICKHOUSE_SERVICE_HOST}:8123/")
        sql = args[args.index("--post-data") + 1]
        self.assertTrue(sql.startswith("INSERT INTO xmc_metrics (xid, work_unit_id,"), sql)
        self.assertIn("VALUES (7, 2, 3, 'worker', '0', 'loss', 0.25, 1, now64(6))", sql)
        self.assertEqual(args[args.index("-T") + 1], "15")

    def test_placeholder_mode_injection_and_no_implicit_env(self) -> None:
        params = {"lr": "0.01", "bs": "16"}
        good_js = _fake_jobset(
            "js-1",
            [
                {
                    "containers": [
                        {
                            "name": "worker",
                            "args": ["sh", "-c", "echo lr=0.01 bs=16 keep=${KEEP_ME}"],
                            "env": [{"name": "XMC_EXPERIMENT_ID", "value": "7"}],
                        }
                    ]
                },
                {
                    "containers": [
                        {"name": "eval", "args": ["sh", "-c", "echo eval_bs=16"], "env": []}
                    ]
                },
            ],
        )
        s13.assert_jobset_placeholder_injection(good_js, params, "${KEEP_ME}")
        with self.assertRaises(ValueError):
            s13.assert_jobset_placeholder_injection(good_js, {}, "${KEEP_ME}")

        for label, bad_pod in (
            ("unresolved", [{"containers": [{"name": "w", "args": ["${trial.lr} ${KEEP_ME}"]}]}]),
            ("missing_keep", [{"containers": [{"name": "w", "args": ["lr=0.01 bs=16"]}]}]),
            (
                "appended_flag",
                [{"containers": [{"name": "w", "args": ["${KEEP_ME}", "--bs=16", "0.01"]}]}],
            ),
            (
                "env_leak",
                [
                    {
                        "containers": [
                            {
                                "name": "w",
                                "args": ["0.01", "16", "${KEEP_ME}"],
                                "env": [{"name": "lr", "value": "0.01"}],
                            }
                        ]
                    }
                ],
            ),
        ):
            with self.subTest(case=label), self.assertRaises(AssertionError):
                s13.assert_jobset_placeholder_injection(
                    _fake_jobset("js", bad_pod), params, "${KEEP_ME}"
                )

    def test_append_mode_sorted_args_and_no_secondary_or_env_leak(self) -> None:
        params = {"zebra": "adam", "alpha": "16"}
        good_js = _fake_jobset(
            "js-append",
            [
                {
                    "containers": [
                        {
                            "name": "worker",
                            "args": ["sh", "-c", 'echo "$@"', "--", "--alpha=16", "--zebra=adam"],
                            "env": [{"name": "XMC_WORK_UNIT_ID", "value": "1"}],
                        },
                        {"name": "sidecar", "args": ["--port=8080"], "env": []},
                    ],
                    "initContainers": [{"name": "init", "args": ["echo", "init"], "env": []}],
                }
            ],
        )
        s13.assert_jobset_append_injection(good_js, params)
        with self.assertRaises(ValueError):
            s13.assert_jobset_append_injection(good_js, {})

        unsorted = _fake_jobset(
            "js-unsorted",
            [{"containers": [{"name": "w", "args": ["--", "--zebra=adam", "--alpha=16"]}]}],
        )
        with self.assertRaises(AssertionError):
            s13.assert_jobset_append_injection(unsorted, params)

        sidecar_leak = _fake_jobset(
            "js-sidecar",
            [
                {
                    "containers": [
                        {"name": "w", "args": ["--", "--alpha=16", "--zebra=adam"]},
                        {"name": "sidecar", "args": ["--alpha=16"]},
                    ]
                }
            ],
        )
        with self.assertRaises(AssertionError):
            s13.assert_jobset_append_injection(sidecar_leak, params)

        env_leak = _fake_jobset(
            "js-env",
            [
                {
                    "containers": [
                        {
                            "name": "w",
                            "args": ["--", "--alpha=16", "--zebra=adam"],
                            "env": [{"name": "alpha", "value": "16"}],
                        }
                    ]
                }
            ],
        )
        with self.assertRaises(AssertionError):
            s13.assert_jobset_append_injection(env_leak, params)

    def test_reconcile_activity_and_kubectl_probes(self) -> None:
        logs = (
            "INFO Registered active study in Vizier vizier_study=owners/xmc/studies/study-12\n"
            "INFO Registered active study in Vizier vizier_study=owners/xmc/studies/study-99\n"
            "INFO Finalizing inactive study in Vizier vizier_study=owners/xmc/studies/study-12\n"
        )
        self.assertEqual(s13.count_study_reconcile_activity(logs, 12), 2)
        self.assertEqual(s13.count_study_reconcile_activity(logs, 1), 0)
        self.assertEqual(s13.count_study_reconcile_activity(logs, 7), 0)

        ok_redis = subprocess.CompletedProcess(["kubectl"], 0, "\n", "")
        with patch.object(s13, "_kubectl", return_value=ok_redis):
            s13.assert_no_pending_redis_tick("kind-xmc-e2e", 12)

        pending_redis = subprocess.CompletedProcess(["kubectl"], 0, "1735390000000\n", "")
        with patch.object(s13, "_kubectl", return_value=pending_redis):
            with self.assertRaises(AssertionError):
                s13.assert_no_pending_redis_tick("kind-xmc-e2e", 12)

        viz_raw = json.dumps([{"id": "1", "state": "SUCCEEDED", "metrics": {"loss": 0.0}}])
        with patch.object(
            s13, "_kubectl", return_value=subprocess.CompletedProcess(["kubectl"], 0, viz_raw, "")
        ):
            self.assertEqual(len(s13.read_vizier_trials("kind-xmc-e2e", 12)), 1)


def _fake_sdk_modules(ess: Any) -> dict[str, Any]:
    ns = types.SimpleNamespace
    api_pb2 = ns(
        GetExperimentRequest=lambda **kw: ns(**kw),
        ListWorkUnitsRequest=lambda **kw: ns(**kw),
        UpdateExperimentLaunchStateRequest=lambda **kw: ns(**kw),
    )
    status_pb2 = ns(ExperimentStatus=ns(FAILED=3))
    study_pb2 = ns(
        ParameterSpec=type("ParameterSpec", (), {"LOG": 2, "__init__": lambda self, **kw: None}),
        DoubleValueSpec=lambda **kw: ns(**kw),
        DiscreteValueSpec=lambda **kw: ns(**kw),
        CategoricalValueSpec=lambda **kw: ns(**kw),
        MetricSpec=type("MetricSpec", (), {"MINIMIZE": 2, "__init__": lambda self, **kw: None}),
        StudyConfig=lambda **kw: ns(**kw),
    )
    ess_ctx = MagicMock()
    ess_ctx.__enter__.return_value = ess
    ess_api = ns(ExperimentStateGRpcApi=lambda endpoint: ess_ctx)
    proto_pkg = ns(api_pb2=api_pb2, status_pb2=status_pb2, study_pb2=study_pb2)
    xm_cloud = ns(param=lambda p: f"${{trial.{p}}}")
    xm = ns(Job=lambda **kw: ns(**kw), JobGroup=lambda **kw: ns(**kw))
    return {
        "xm_cloud": xm_cloud,
        "xmanager": ns(xm=xm),
        "xmanager_cloud": ns(),
        "xmanager_cloud.experiment_state_server": ns(experiment_state_api=ess_api),
        "xmanager_cloud.experiment_state_server.experiment_state_api": ess_api,
        "xmanager_cloud.experiment_state_server.proto": proto_pkg,
        "xmanager_cloud.experiment_state_server.proto.api_pb2": api_pb2,
        "xmanager_cloud.experiment_state_server.proto.status_pb2": status_pb2,
        "xmanager_cloud.experiment_state_server.proto.study_pb2": study_pb2,
    }


class TestHpoS13Orchestration(unittest.TestCase):
    """Hermetic unit tests for S1.3 pagination, polling, quiet window, and race recovery."""

    def test_stop_study_launch_and_list_jobsets(self) -> None:
        ess = MagicMock()
        with patch.dict(sys.modules, _fake_sdk_modules(ess)):
            s13.stop_study_launch("127.0.0.1:50051", 42)
        ess.update_experiment_launch_state.assert_called_once()
        req = ess.update_experiment_launch_state.call_args.args[0]
        self.assertEqual((req.name, req.launch_state), ("experiments/42", 3))

        raw = json.dumps({"items": [{"metadata": {"name": "js-1"}}]})
        proc = subprocess.CompletedProcess(["kubectl"], 0, raw, "")
        with patch.object(s13, "_kubectl", return_value=proc):
            self.assertEqual(
                s13.list_study_jobsets("kind-xmc-e2e", 42), [{"metadata": {"name": "js-1"}}]
            )

    def _submit_with_fake_sdk(
        self, experiment: MagicMock, **submit_kw: Any
    ) -> tuple[int, MagicMock]:
        """Submits a study through a fake SDK and returns the XID and create_experiment mock."""
        ns = types.SimpleNamespace
        create = MagicMock()
        create.return_value.__enter__.return_value = experiment
        create.return_value.__exit__.return_value = False
        xm_cloud = ns(
            KubernetesJobExecutor=lambda **kw: ns(**kw),
            WorkUnitSettings=lambda **kw: ns(**kw),
            SchedulingConstraints=lambda **kw: ns(**kw),
            study=lambda **kw: ns(**kw),
            create_experiment=create,
        )
        executables = ns(GoogleContainerRegistryImage=lambda **kw: ns(**kw))
        modules = {
            "xm_cloud": xm_cloud,
            "xmanager": ns(xm=ns(JobRequirements=lambda **kw: ns(**kw), MiB=1)),
            "xmanager.xm_local": ns(executables=executables),
        }
        with patch.dict(sys.modules, modules):
            return s13.submit_study_config(
                "t", "cfg", lambda exe, ex: (exe, ex), **submit_kw
            ), create

    def _isolated_tmp_dir(self, **env: str) -> str:
        """Makes a fresh TMPDIR and drops all ambient environment, such as ``GIT_*``."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.realpath(tmp.name)
        for patcher in (
            patch.dict(os.environ, {"PATH": os.environ["PATH"], **env}, clear=True),
            patch.object(tempfile, "tempdir", path),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        return path

    def test_submit_study_config_uses_public_image_outside_git_checkout(self) -> None:
        # Without a spec entry, reading experiment_id or package raises AttributeError.
        experiment = MagicMock(spec=["id", "add_and_wait"])
        experiment.id = 42
        # The SDK creates the experiment and pushes its snapshot lazily, inside add_and_wait.
        push_dirs: list[str] = []
        experiment.add_and_wait.side_effect = lambda _: push_dirs.append(os.getcwd())
        cwd = os.getcwd()
        # The ceiling keeps git from searching above TMPDIR, wherever the test itself runs.
        os.environ["GIT_CEILING_DIRECTORIES"] = self._isolated_tmp_dir()

        xid, create = self._submit_with_fake_sdk(experiment)

        self.assertEqual(xid, 42)
        create.assert_called_once_with(experiment_title="t")
        study = experiment.add_and_wait.call_args.args[0]
        self.assertEqual((study.job[0].image_path, study.study_config), (s13.E2E_IMAGE, "cfg"))
        queue = study.settings.scheduling_constraints.queue_name
        self.assertEqual(queue, s13.DEFAULT_QUEUE_NAME)
        self.assertEqual(len(push_dirs), 1)
        self.assertNotEqual(push_dirs, [cwd])
        self.assertEqual(os.getcwd(), cwd)

        xid2, _ = self._submit_with_fake_sdk(
            experiment, image_path="localhost:30500/img", executable_name="hpo-trial", replicas=2
        )
        exe2, ex2 = experiment.add_and_wait.call_args.args[0].job
        got = (xid2, exe2.name, exe2.image_path, ex2.requirements.replicas)
        self.assertEqual(got, (42, "hpo-trial", "localhost:30500/img", 2))

    def test_submit_study_config_refuses_when_git_still_finds_a_repo(self) -> None:
        experiment = MagicMock(spec=["id", "add_and_wait"])
        tmp = self._isolated_tmp_dir()
        repo = os.path.join(tmp, "repo")
        subprocess.run(["git", "init", "-q", repo], check=True)
        ceiling = {"GIT_CEILING_DIRECTORIES": tmp}
        for label, env, tmpdir in (
            ("GIT_DIR", {**ceiling, "GIT_DIR": os.path.join(repo, ".git")}, tmp),
            ("TMPDIR inside a checkout", ceiling, repo),
        ):
            with (
                self.subTest(label),
                patch.dict(os.environ, env),
                patch.object(tempfile, "tempdir", tmpdir),
                self.assertRaisesRegex(RuntimeError, "Refusing to submit"),
            ):
                self._submit_with_fake_sdk(experiment)
        experiment.add_and_wait.assert_not_called()

    def test_every_s1_3_study_logs_its_loss_last(self) -> None:
        jobs: list[Any] = []

        def _capture(title: str, cfg: Any, build_job: Any) -> int:
            del title
            self.assertEqual([m.metric_id for m in cfg.metrics], ["loss"])
            jobs.append(build_job("exe", "executor"))
            raise InterruptedError  # Stops the scenario right after submission.

        modules = _fake_sdk_modules(MagicMock())
        study_pb2 = modules["xmanager_cloud.experiment_state_server.proto.study_pb2"]
        study_pb2.MetricSpec = type("MetricSpec", (types.SimpleNamespace,), {"MINIMIZE": 2})
        with (
            patch.dict(sys.modules, modules),
            patch.object(s13, "submit_study_config", side_effect=_capture),
        ):
            for verify in (
                s13.verify_s1_3_budget_parallel_and_placeholders,
                s13.verify_s1_3_append_mode,
                s13.verify_s1_3_last_child_race,
            ):
                with self.assertRaises(InterruptedError):
                    verify("kind-xmc-e2e", "127.0.0.1:50051")

        self.assertEqual(len(jobs), 3)
        for job in jobs:
            command = getattr(job, "worker", job).args[2]
            self.assertTrue(command.endswith(f"; {s13.log_loss_command()}"), command)
        self.assertNotIn("xmc_metrics", jobs[0].eval.args[2])

    def test_list_all_work_units_paginates_and_wait_finalized_checks_concurrency(self) -> None:
        ns = types.SimpleNamespace
        ess = MagicMock()
        ess.list_work_units.side_effect = [
            ns(work_units=[_fake_wu(1, "1")], next_page_token="p2"),
            ns(work_units=[_fake_wu(2, "2")], next_page_token=""),
        ]
        with patch.dict(sys.modules, _fake_sdk_modules(ess)):
            wus = s13._list_all_work_units(ess, 7)
        self.assertEqual([w.trial_id for w in wus], ["1", "2"])
        self.assertEqual(ess.list_work_units.call_args_list[1].args[0].page_token, "p2")

        ess_poll = MagicMock()
        ess_poll.get_experiment.side_effect = [
            _fake_exp(launch=s13.LAUNCH_STATE_LAUNCHING, active=s13.ACTIVE_STATE_ACTIVE),
            _fake_exp(),
        ]
        ess_poll.list_work_units.side_effect = [
            ns(work_units=[_fake_wu(1, "1", state=4)], next_page_token=""),
            ns(work_units=[_fake_wu(1, "1", state=10)], next_page_token=""),
        ]
        with (
            patch.dict(sys.modules, _fake_sdk_modules(ess_poll)),
            patch("test.e2e.lib.polling.time.sleep"),
        ):
            exp, final_wus = s13._wait_finalized(ess_poll, 7, max_parallel=1, timeout=10.0)
        self.assertTrue(s13.is_study_finalized(exp))
        self.assertEqual(len(final_wus), 1)

        ess_over = MagicMock()
        ess_over.get_experiment.return_value = _fake_exp(
            launch=s13.LAUNCH_STATE_LAUNCHING, active=s13.ACTIVE_STATE_ACTIVE
        )
        ess_over.list_work_units.return_value = ns(
            work_units=[_fake_wu(1, "1", state=4), _fake_wu(2, "2", state=4)], next_page_token=""
        )
        with patch.dict(sys.modules, _fake_sdk_modules(ess_over)):
            with self.assertRaises(AssertionError):
                s13._wait_finalized(ess_over, 7, max_parallel=1, timeout=10.0)

    def test_verify_budget_parallel_quiet_window_failures_and_append_mode(self) -> None:
        wus5 = [_fake_wu(i, str(i), state=10, params={"lr": 0.01, "bs": 16.0}) for i in range(1, 6)]
        jss5 = [
            _fake_jobset(
                f"js-{i}",
                [{"containers": [{"name": "w", "args": ["0.01", "16", "${KEEP_ME}"], "env": []}]}],
                wid=str(i),
            )
            for i in range(1, 6)
        ]
        trials5 = [
            {"id": str(i), "state": "SUCCEEDED", "metrics": {"loss": s13.TRIAL_LOSS}}
            for i in range(1, 6)
        ]
        ess = MagicMock()
        ess.list_work_units.return_value = types.SimpleNamespace(
            work_units=wus5, next_page_token=""
        )

        # Tick leak (after > before) raises AssertionError.
        log1 = subprocess.CompletedProcess(
            ["kubectl"], 0, "Registered active study in Vizier study-7\n", ""
        )
        log2 = subprocess.CompletedProcess(
            ["kubectl"], 0, "Registered active study in Vizier study-7\n" * 2, ""
        )
        with (
            patch.dict(sys.modules, _fake_sdk_modules(ess)),
            patch.object(s13, "_submit_study", return_value=7),
            patch.object(s13, "_wait_finalized", return_value=(_fake_exp(), wus5)),
            patch.object(s13, "list_study_jobsets", return_value=jss5),
            patch.object(s13, "read_vizier_trials", return_value=trials5),
            patch.object(s13, "_kubectl", side_effect=[log1, log2]),
            patch.object(s13.time, "sleep"),
        ):
            with self.assertRaisesRegex(AssertionError, "kept ticking"):
                s13.verify_s1_3_budget_parallel_and_placeholders("kind-xmc-e2e", "127.0.0.1:50051")

        # Post-window Vizier trial count mismatch raises AssertionError.
        with (
            patch.dict(sys.modules, _fake_sdk_modules(ess)),
            patch.object(s13, "_submit_study", return_value=7),
            patch.object(s13, "_wait_finalized", return_value=(_fake_exp(), wus5)),
            patch.object(s13, "list_study_jobsets", return_value=jss5),
            patch.object(s13, "read_vizier_trials", side_effect=[trials5, trials5[:4]]),
            patch.object(s13, "_kubectl", return_value=log1),
            patch.object(s13.time, "sleep"),
        ):
            with self.assertRaisesRegex(AssertionError, "Expected 5 Vizier trials"):
                s13.verify_s1_3_budget_parallel_and_placeholders("kind-xmc-e2e", "127.0.0.1:50051")

        # Append mode happy path.
        wu1 = [_fake_wu(1, "1", state=10, params={"zebra": "adam", "alpha": 16.0})]
        js1 = [
            _fake_jobset(
                "js-1",
                [{"containers": [{"name": "w", "args": ["--", "--alpha=16", "--zebra=adam"]}]}],
            )
        ]
        with (
            patch.dict(sys.modules, _fake_sdk_modules(ess)),
            patch.object(s13, "_submit_study", return_value=8),
            patch.object(s13, "_wait_finalized", return_value=(_fake_exp(), wu1)),
            patch.object(s13, "list_study_jobsets", return_value=js1),
            patch.object(s13, "read_vizier_trials", return_value=trials5[:1]),
        ):
            s13.verify_s1_3_append_mode("kind-xmc-e2e", "127.0.0.1:50051")

    def test_verify_last_child_race_premature_finalization_and_finally_restore(self) -> None:
        ess = MagicMock()
        ess.get_experiment.return_value = _fake_exp()  # Already finalized before scale-down.
        with (
            patch.dict(sys.modules, _fake_sdk_modules(ess)),
            patch.object(s13, "_submit_study", return_value=9),
        ):
            with self.assertRaisesRegex(AssertionError, "finalized before controller scale-down"):
                s13.verify_s1_3_last_child_race("kind-xmc-e2e", "127.0.0.1:50051")

        # Polling failure inside try still restores controller to --replicas=1 in finally.
        ess_race = MagicMock()
        ess_race.get_experiment.side_effect = [
            _fake_exp(
                launch=s13.LAUNCH_STATE_COMPLETED, active=s13.ACTIVE_STATE_ACTIVE, pending=True
            ),
            RuntimeError("boom"),
        ]
        ok = subprocess.CompletedProcess(["kubectl"], 0, "", "")
        with (
            patch.dict(sys.modules, _fake_sdk_modules(ess_race)),
            patch.object(s13, "_submit_study", return_value=9),
            patch.object(s13, "_kubectl", return_value=ok) as mock_k,
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                s13.verify_s1_3_last_child_race("kind-xmc-e2e", "127.0.0.1:50051")
        scale_cmds = [c.args for c in mock_k.call_args_list if "scale" in c.args]
        self.assertIn(
            ("kind-xmc-e2e", "scale", "deployment/xmc-study-controller", "--replicas=1"), scale_cmds
        )

        with (
            patch.object(s13, "verify_s1_3_budget_parallel_and_placeholders") as m1,
            patch.object(s13, "verify_s1_3_append_mode") as m2,
            patch.object(s13, "verify_s1_3_last_child_race") as m3,
        ):
            s13.run_s1_3_scenarios("kind-xmc-e2e", "127.0.0.1:50051")
        m1.assert_called_once()
        m2.assert_called_once()
        m3.assert_called_once()


if __name__ == "__main__":
    unittest.main()
