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

"""Unit tests for xm_cloud.experiment and xm_cloud public re-exports.

Bazel has no PyPI dependencies (`xmanager`, `attrs`, `termcolor`, `absl-py`,
compiled protos), so this suite runs against the installed package in
`.github/workflows/xmanager-cloud-package.yml`.
"""

from __future__ import annotations

import asyncio
import datetime
import importlib
import os
import types
from typing import Any
from unittest import mock

from absl.testing import absltest, parameterized
from google.longrunning import operations_pb2
from xmanager import xm
from xmanager.xm import id_predictor as xm_id_predictor
from xmanager.xm_local import executables
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    experiment_pb2,
    status_pb2,
    structured_message_pb2,
    url_pb2,
    work_unit_pb2,
)

import xm_cloud
from xm_cloud import _study, executor as xm_cloud_executor, experiment

# Suppress git executable warning/errors in sandboxed test environments.
os.environ["GIT_PYTHON_REFRESH"] = "quiet"

_EXPERIMENT_NAME = "experiments/123"
_URL_A = url_pb2.Url(url="https://a.example.com", display_name="A")
_URL_B = url_pb2.Url(url="https://b.example.com", display_name="B")
_URL_C = url_pb2.Url(url="https://c.example.com", display_name="C")


class _FakeUpdateWorkUnit:
    """Fakes UpdateWorkUnit following AIP-134, like the real ESS server."""

    def __init__(self, settings: experiment.WorkUnitSettings) -> None:
        self._stored: dict[str, Any] = {
            "priority": settings.priority,
            "urls": list(settings.urls or []),
            "tags": list(settings.tags or []),
            "notes": settings.notes or "",
        }

    def __call__(
        self, request: experiment_state_service_pb2.UpdateWorkUnitRequest
    ) -> work_unit_pb2.WorkUnit:
        for path in request.update_mask.paths:
            value = getattr(request.work_unit, path)
            self._stored[path] = list(value) if path in ("urls", "tags") else value
        return work_unit_pb2.WorkUnit(name=request.work_unit.name, **self._stored)


def _create_stub(
    settings: experiment.WorkUnitSettings | None = None,
) -> mock.MagicMock:
    """Returns a fake ESS stub whose stored work unit is seeded from settings."""
    stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
    stub.update_work_unit.side_effect = _FakeUpdateWorkUnit(
        settings or experiment.WorkUnitSettings()
    )
    return stub


def _create_experiment(
    stub: mock.MagicMock,
) -> experiment.XManagerCloudExperiment:
    """Returns an experiment `experiments/123` backed by the given stub."""
    return experiment.XManagerCloudExperiment(
        experiment_state_stub=stub,
        experiment_proto=experiment_pb2.Experiment(name=_EXPERIMENT_NAME),
        id_predictor=xm_id_predictor.Predictor(1),
    )


def _create_work_unit(
    stub: mock.MagicMock,
    settings: experiment.WorkUnitSettings,
) -> experiment.XManagerCloudWorkUnit:
    """Returns a not yet updated work unit created with the given settings."""
    exp = _create_experiment(stub)
    return experiment.XManagerCloudWorkUnit(
        experiment=exp,
        create_task=mock.MagicMock(),
        experiment_state_stub=stub,
        settings=settings,
        work_unit_id_predictor=xm_id_predictor.Predictor(1),
    )


def _create_job() -> xm.Job:
    """Returns a minimal XMC job."""
    return xm.Job(
        name="job",
        executable=executables.GoogleContainerRegistryImage(
            name="image",
            image_path="gcr.io/project/image:latest",
        ),
        executor=xm_cloud_executor.KubernetesJobExecutor(
            requirements=xm.JobRequirements(
                resources={
                    xm.ResourceType.CPU: 1,
                    xm.ResourceType.MEMORY: xm.GiB,
                },
            ),
        ),
    )


def _sent_work_unit(stub: mock.MagicMock) -> work_unit_pb2.WorkUnit:
    """Returns the work unit sent in the last UpdateWorkUnit request."""
    (request,), _ = stub.update_work_unit.call_args
    return request.work_unit


class WorkUnitTagsAndUrlsTest(parameterized.TestCase):
    def test_add_urls_without_initial_urls(self) -> None:
        stub = _create_stub()
        work_unit = _create_work_unit(stub, experiment.WorkUnitSettings())

        work_unit.add_urls([_URL_A])

        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_A])

    def test_add_urls_appends_to_initial_settings_urls(self) -> None:
        settings = experiment.WorkUnitSettings(urls=[_URL_A])
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.add_urls([_URL_B])

        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_A, _URL_B])

    def test_add_urls_twice_keeps_previously_added_urls(self) -> None:
        settings = experiment.WorkUnitSettings(urls=[_URL_A])
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.add_urls([_URL_B])
        work_unit.add_urls([_URL_C])

        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_A, _URL_B, _URL_C])

    def test_add_urls_after_other_update_keeps_initial_urls(self) -> None:
        settings = experiment.WorkUnitSettings(urls=[_URL_A])
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.set_notes("x")
        work_unit.add_urls([_URL_B])

        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_A, _URL_B])

    @parameterized.named_parameters(
        {"testcase_name": "no_initial_urls", "initial_urls": None, "expected": []},
        {"testcase_name": "initial_urls", "initial_urls": [_URL_A, _URL_B], "expected": [_URL_B]},
    )
    def test_remove_urls(
        self,
        initial_urls: list[url_pb2.Url] | None,
        expected: list[url_pb2.Url],
    ) -> None:
        settings = experiment.WorkUnitSettings(urls=initial_urls)
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.remove_urls([_URL_A])

        self.assertSequenceEqual(_sent_work_unit(stub).urls, expected)

    def test_remove_urls_after_add_urls(self) -> None:
        stub = _create_stub()
        work_unit = _create_work_unit(stub, experiment.WorkUnitSettings())

        work_unit.add_urls([_URL_A, _URL_B])
        work_unit.remove_urls([_URL_A])

        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_B])

    @parameterized.named_parameters(
        {"testcase_name": "no_initial_tags", "initial_tags": None, "expected": ["b"]},
        {"testcase_name": "initial_tags", "initial_tags": ["a"], "expected": ["a", "b"]},
    )
    def test_add_tags(self, initial_tags: list[str] | None, expected: list[str]) -> None:
        settings = experiment.WorkUnitSettings(tags=initial_tags)
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.add_tags(["b"])

        self.assertSequenceEqual(_sent_work_unit(stub).tags, expected)

    def test_add_tags_twice_keeps_previously_added_tags(self) -> None:
        stub = _create_stub()
        work_unit = _create_work_unit(stub, experiment.WorkUnitSettings())

        work_unit.add_tags(["a"])
        work_unit.add_tags(["b"])

        self.assertSequenceEqual(_sent_work_unit(stub).tags, ["a", "b"])

    def test_add_tags_after_other_update_keeps_initial_tags(self) -> None:
        settings = experiment.WorkUnitSettings(tags=["a"])
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.set_notes("x")
        work_unit.add_tags(["b"])

        self.assertSequenceEqual(_sent_work_unit(stub).tags, ["a", "b"])

    @parameterized.named_parameters(
        {"testcase_name": "no_initial_tags", "initial_tags": None, "expected": []},
        {"testcase_name": "initial_tags", "initial_tags": ["a", "b"], "expected": ["b"]},
    )
    def test_remove_tags(self, initial_tags: list[str] | None, expected: list[str]) -> None:
        settings = experiment.WorkUnitSettings(tags=initial_tags)
        stub = _create_stub(settings)
        work_unit = _create_work_unit(stub, settings)

        work_unit.remove_tags(["a"])

        self.assertSequenceEqual(_sent_work_unit(stub).tags, expected)

    def test_remove_tags_after_add_tags(self) -> None:
        stub = _create_stub()
        work_unit = _create_work_unit(stub, experiment.WorkUnitSettings())

        work_unit.add_tags(["a", "b"])
        work_unit.remove_tags(["a"])

        self.assertSequenceEqual(_sent_work_unit(stub).tags, ["b"])


class AddAndWaitTest(absltest.TestCase):
    def test_returns_launched_work_unit(self) -> None:
        settings = experiment.WorkUnitSettings(urls=[_URL_A])
        stub = _create_stub(settings)
        stub.create_work_unit.return_value = operations_pb2.Operation(
            name=f"{_EXPERIMENT_NAME}/workUnits/7/operations/op"
        )
        exp = _create_experiment(stub)

        with mock.patch.object(experiment, "_convert_job_group_to_ess_job_set", return_value=[]):
            with exp:
                work_unit = exp.add_and_wait(_create_job(), settings=settings)
                work_unit.add_urls([_URL_B])

        self.assertIsInstance(work_unit, experiment.XManagerCloudWorkUnit)
        self.assertEqual(work_unit.work_unit_id, 7)
        self.assertEqual(work_unit.experiment_unit_name, f"{_EXPERIMENT_NAME}/workUnits/7")
        stub.create_work_unit.assert_called_once()
        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_A, _URL_B])

    def test_defaults_settings_when_omitted(self) -> None:
        stub = _create_stub()
        stub.create_work_unit.return_value = operations_pb2.Operation(
            name=f"{_EXPERIMENT_NAME}/workUnits/1/operations/op"
        )
        exp = _create_experiment(stub)

        with mock.patch.object(experiment, "_convert_job_group_to_ess_job_set", return_value=[]):
            with exp:
                work_unit = exp.add_and_wait(_create_job())

        self.assertEqual(work_unit.work_unit_id, 1)
        stub.create_work_unit.assert_called_once()

    def test_propagates_launch_exception(self) -> None:
        async def _failing_launch(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            raise ValueError("launch failed")

        exp = _create_experiment(_create_stub())
        add_and_wait_error: ValueError | None = None

        with mock.patch.object(
            experiment.XManagerCloudWorkUnit, "_launch_job_group", _failing_launch
        ):
            with self.assertRaisesRegex(ValueError, "launch failed"):
                with exp:
                    try:
                        exp.add_and_wait(_create_job(), settings=experiment.WorkUnitSettings())
                    except ValueError as e:
                        add_and_wait_error = e

        self.assertIsInstance(add_and_wait_error, ValueError)
        self.assertEqual(str(add_and_wait_error), "launch failed")

    def test_raises_timeout_error(self) -> None:
        launch_released = asyncio.Event()

        async def _blocked_launch(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            await launch_released.wait()

        exp = _create_experiment(_create_stub())

        with mock.patch.object(
            experiment.XManagerCloudWorkUnit, "_launch_job_group", _blocked_launch
        ):
            with exp:
                try:
                    with self.assertRaises(TimeoutError):
                        exp.add_and_wait(
                            _create_job(),
                            settings=experiment.WorkUnitSettings(),
                            timeout=0.1,
                        )
                finally:
                    exp._event_loop.call_soon_threadsafe(launch_released.set)

    def test_raises_runtime_error_outside_experiment_context(self) -> None:
        exp = _create_experiment(_create_stub())

        with self.assertRaisesRegex(RuntimeError, "with experiment:"):
            exp.add_and_wait(_create_job(), settings=experiment.WorkUnitSettings())

    def test_succeeds_from_worker_thread_in_async_context(self) -> None:
        stub = _create_stub()
        stub.create_work_unit.return_value = operations_pb2.Operation(
            name=f"{_EXPERIMENT_NAME}/workUnits/3/operations/op"
        )
        exp = _create_experiment(stub)

        async def _add_and_wait_in_worker_thread() -> experiment.XManagerCloudWorkUnit:
            async with exp:
                return await asyncio.to_thread(exp.add_and_wait, _create_job())

        with mock.patch.object(experiment, "_convert_job_group_to_ess_job_set", return_value=[]):
            work_unit = asyncio.run(_add_and_wait_in_worker_thread())

        self.assertEqual(work_unit.work_unit_id, 3)

    def test_raises_runtime_error_on_experiment_event_loop(self) -> None:
        exp = _create_experiment(_create_stub())

        async def _add_and_wait_in_async_context() -> None:
            async with exp:
                exp.add_and_wait(_create_job(), settings=experiment.WorkUnitSettings())

        with self.assertRaisesRegex(RuntimeError, r"await experiment\.add"):
            asyncio.run(_add_and_wait_in_async_context())


class _FakeExperimentProto(types.SimpleNamespace):
    """Records the fields of an Experiment proto; STANDARD/STUDY are sentinels."""

    STANDARD = "STANDARD"
    STUDY = "STUDY"


def _study_spec() -> _study.Study:
    return _study.Study(
        types.SimpleNamespace(
            max_trial_budget=10,
            max_parallel_trials=1,
            algorithm="GRID_SEARCH",
        )
    )


def _created_experiment(severity: int = 0) -> types.SimpleNamespace:
    """Returns a created experiment proto with a status message of severity."""
    message = types.SimpleNamespace(
        severity=severity, user_facing_text="max_trial_budget clamped to 5"
    )
    create_time = mock.MagicMock()
    create_time.ToDatetime.return_value = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
    return types.SimpleNamespace(
        name=_EXPERIMENT_NAME,
        title="title",
        creator="alice@example.com",
        create_time=create_time,
        priority="NORMAL",
        tags=["initial"],
        urls=[_URL_A],
        status=types.SimpleNamespace(structured_status_message=message),
    )


class LazyExperimentAndStudyTest(parameterized.TestCase):
    """Tests lazy CreateExperiment materialization and study submission."""

    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        self.stub.create_experiment.return_value = _created_experiment(0)
        self.stub.update_experiment.return_value = _created_experiment(0)
        self.stub.search_work_units.return_value = types.SimpleNamespace(
            work_units=[], next_page_token=None
        )
        self.stub.search_status_messages.return_value = types.SimpleNamespace(
            status_messages=[], next_page_token=None
        )
        self.push_repo_state = self.enterContext(
            mock.patch.object(experiment.XManagerCloudExperiment, "_push_repo_state")
        )
        for patcher in (
            mock.patch.object(experiment_pb2, "Experiment", _FakeExperimentProto),
            mock.patch.object(
                experiment_state_service_pb2,
                "CreateExperimentRequest",
                types.SimpleNamespace,
            ),
            mock.patch.object(
                experiment_state_service_pb2,
                "UpdateExperimentRequest",
                types.SimpleNamespace,
            ),
            mock.patch.object(
                experiment_state_service_pb2,
                "ListWorkUnitsRequest",
                types.SimpleNamespace,
            ),
            mock.patch.object(
                experiment_state_service_pb2,
                "ListStatusMessagesRequest",
                types.SimpleNamespace,
            ),
            mock.patch.object(
                experiment_state_service_pb2,
                "UpdateExperimentLaunchStateRequest",
                types.SimpleNamespace,
            ),
            mock.patch.object(
                status_pb2,
                "ExperimentStatus",
                types.SimpleNamespace(
                    LaunchState=types.SimpleNamespace(COMPLETED="COMPLETED", FAILED="FAILED")
                ),
            ),
            mock.patch.object(
                structured_message_pb2,
                "StructuredMessage",
                types.SimpleNamespace(INFO=20, WARNING=30),
            ),
            mock.patch.object(_study.Study, "to_proto", return_value="study-config"),
            mock.patch.object(
                experiment_state_api,
                "get_experiment_state_api",
                return_value=self.stub,
            ),
        ):
            self.enterContext(patcher)

    def _sent_experiment(self) -> _FakeExperimentProto:
        return self.stub.create_experiment.call_args.kwargs["request"].experiment

    def _sent_launch_states(self) -> list[str]:
        return [
            call.kwargs["args"][0].launch_state
            if "args" in call.kwargs
            else call.args[0].launch_state
            for call in self.stub.update_experiment_launch_state.call_args_list
        ]

    def test_standard_request_is_unchanged(self) -> None:
        request = experiment._generate_create_experiment_request(
            "title", acls=None, priority="HIGH", urls=None, tags=["t"], notes="n"
        )

        self.assertEqual(
            vars(request.experiment),
            {
                "title": "title",
                "acls": None,
                "priority": "HIGH",
                "urls": None,
                "tags": ["t"],
                "notes": "n",
            },
        )

    def test_study_request_sets_type_and_config(self) -> None:
        request = experiment._generate_create_experiment_request(
            "title", study_config=_study_spec()
        )

        self.assertEqual(request.experiment.title, "title")
        self.assertEqual(request.experiment.experiment_type, "STUDY")
        self.assertEqual(request.experiment.study_config, "study-config")

    def test_init_requires_exactly_one_of_proto_or_pending_request(self) -> None:
        with self.assertRaisesRegex(ValueError, "Exactly one"):
            experiment.XManagerCloudExperiment(self.stub)
        with self.assertRaisesRegex(ValueError, "Exactly one"):
            experiment.XManagerCloudExperiment(
                self.stub,
                _FakeExperimentProto(name=_EXPERIMENT_NAME),
                _pending_request=experiment._PendingExperimentRequest(),
            )

    def test_init_with_experiment_proto_detects_study_type(self) -> None:
        study_exp = experiment.XManagerCloudExperiment(
            self.stub,
            _FakeExperimentProto(
                name=_EXPERIMENT_NAME,
                title="study",
                experiment_type=_FakeExperimentProto.STUDY,
            ),
        )
        std_exp = experiment.XManagerCloudExperiment(
            self.stub,
            _FakeExperimentProto(
                name=_EXPERIMENT_NAME,
                title="standard",
                experiment_type=_FakeExperimentProto.STANDARD,
            ),
        )

        self.assertTrue(study_exp._is_study)
        self.assertFalse(std_exp._is_study)
        with self.assertNoLogs(level="WARNING"):
            with study_exp:
                with self.assertRaisesRegex(RuntimeError, r"additional experiment\.add\(\) calls"):
                    study_exp.add(_create_job())
        self.stub.update_experiment_launch_state.assert_not_called()

    @parameterized.named_parameters(
        ("id", lambda exp: exp.id),
        ("resource_name", lambda exp: exp.resource_name),
        ("title", lambda exp: exp.title),
        ("author", lambda exp: exp.author),
        ("creation_time", lambda exp: exp.creation_time),
        ("priority", lambda exp: exp.priority),
        ("status", lambda exp: exp.status),
        ("work_units", lambda exp: exp.work_units),
        ("add_tags", lambda exp: exp.add_tags(["extra"])),
        ("remove_tags", lambda exp: exp.remove_tags(["initial"])),
        ("add_urls", lambda exp: exp.add_urls([_URL_B])),
        ("remove_urls", lambda exp: exp.remove_urls([_URL_A])),
        ("set_notes", lambda exp: exp.set_notes("notes")),
        ("create_artifact", lambda exp: exp.create_artifact(title="artifact")),
        ("list_status_messages", lambda exp: exp.list_status_messages()),
        ("create_dashboard", lambda exp: exp.create_dashboard("dash")),
        ("list_dashboards", lambda exp: exp.list_dashboards()),
    )
    def test_first_access_materializes_pending_experiment(self, access_fn) -> None:
        with (
            mock.patch.object(experiment, "_create_artifact", return_value="art"),
            mock.patch.object(experiment.dashboard, "create_plot"),
            mock.patch.object(experiment.dashboard, "create_chart"),
            mock.patch.object(experiment.dashboard, "create_dashboard", return_value="dash"),
            mock.patch.object(experiment.dashboard, "list_dashboards", return_value=[]),
        ):
            exp = xm_cloud.create_experiment("title", tags=["t"])
            self.stub.create_experiment.assert_not_called()
            self.push_repo_state.assert_not_called()

            access_fn(exp)

        self.stub.create_experiment.assert_called_once()
        self.push_repo_state.assert_called_once()
        self.assertNotIn("experiment_type", vars(self._sent_experiment()))
        self.assertNotIn("study_config", vars(self._sent_experiment()))

    def test_empty_with_block_materializes_standard_experiment_on_exit(self) -> None:
        with self.assertLogs(level="WARNING") as logs:
            with xm_cloud.create_experiment("title"):
                self.stub.create_experiment.assert_not_called()

        self.stub.create_experiment.assert_called_once()
        self.assertNotIn("experiment_type", vars(self._sent_experiment()))
        self.assertEqual(self._sent_launch_states(), ["COMPLETED"])
        self.assertTrue(any("No work units were added" in line for line in logs.output))

    def test_empty_async_with_block_materializes_standard_experiment_on_exit(self) -> None:
        async def _run() -> None:
            async with xm_cloud.create_experiment("title"):
                self.stub.create_experiment.assert_not_called()

        with self.assertLogs(level="WARNING") as logs:
            asyncio.run(_run())

        self.stub.create_experiment.assert_called_once()
        self.assertNotIn("experiment_type", vars(self._sent_experiment()))
        self.assertEqual(self._sent_launch_states(), ["COMPLETED"])
        self.assertTrue(any("No work units were added" in line for line in logs.output))

    def test_empty_with_exit_rpc_failure_cleans_up_context_and_event_loop(self) -> None:
        self.stub.create_experiment.side_effect = RuntimeError("rpc down")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "rpc down"):
                with xm_cloud.create_experiment("title") as exp:
                    pass

        self.assertIsNone(xm.core._current_experiment.get(None))
        self.assertFalse(exp._event_loop.is_running())
        self.assertFalse(exp._event_loop_thread.is_alive())

    def test_empty_async_with_exit_rpc_failure_cleans_up_context(self) -> None:
        self.stub.create_experiment.side_effect = RuntimeError("rpc down")

        async def _run() -> None:
            async with xm_cloud.create_experiment("title"):
                pass

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "rpc down"):
                asyncio.run(_run())

        self.assertIsNone(xm.core._current_experiment.get(None))

    def test_exception_before_materialization_does_not_create_orphan_experiment(self) -> None:
        def _run() -> None:
            with xm_cloud.create_experiment("title"):
                raise RuntimeError("packaging failed")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "packaging failed"):
                _run()

        self.stub.create_experiment.assert_not_called()
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_async_exception_before_materialization_does_not_create_orphan(self) -> None:
        async def _run() -> None:
            async with xm_cloud.create_experiment("title"):
                raise RuntimeError("packaging failed")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "packaging failed"):
                asyncio.run(_run())

        self.stub.create_experiment.assert_not_called()
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_background_add_work_unit_drains_before_marking_completed(self) -> None:
        call_order: list[str] = []

        def _create_wu(*args: Any, **kwargs: Any) -> operations_pb2.Operation:
            del args, kwargs
            call_order.append("create_work_unit")
            return operations_pb2.Operation(name=f"{_EXPERIMENT_NAME}/workUnits/1/operations/op")

        def _update_state(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            call_order.append("update_launch_state")

        self.stub.create_work_unit.side_effect = _create_wu
        self.stub.update_experiment_launch_state.side_effect = _update_state

        with mock.patch.object(experiment, "_convert_job_group_to_ess_job_set", return_value=[]):
            with xm_cloud.create_experiment("title") as exp:
                exp.add(_create_job())

        self.assertEqual(call_order, ["create_work_unit", "update_launch_state"])
        self.assertEqual(self._sent_launch_states(), ["COMPLETED"])

    def test_background_add_work_unit_failure_marks_launch_state_failed(self) -> None:
        async def _failing_launch(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            raise ValueError("background launch failed")

        with mock.patch.object(
            experiment.XManagerCloudWorkUnit, "_launch_job_group", _failing_launch
        ):
            with self.assertRaisesRegex(ValueError, "background launch failed"):
                with xm_cloud.create_experiment("title") as exp:
                    exp.add(_create_job())

        self.assertEqual(self._sent_launch_states(), ["FAILED"])
        self.assertIsNone(xm.core._current_experiment.get(None))
        self.assertFalse(exp._event_loop.is_running())
        self.assertFalse(exp._event_loop_thread.is_alive())

    def test_async_background_add_work_unit_failure_marks_launch_state_failed(self) -> None:
        async def _failing_launch(*args: Any, **kwargs: Any) -> None:
            del args, kwargs
            raise ValueError("background launch failed")

        async def _run() -> None:
            async with xm_cloud.create_experiment("title") as exp:
                exp.add(_create_job())

        with mock.patch.object(
            experiment.XManagerCloudWorkUnit, "_launch_job_group", _failing_launch
        ):
            with self.assertRaisesRegex(ValueError, "background launch failed"):
                asyncio.run(_run())

        self.assertEqual(self._sent_launch_states(), ["FAILED"])
        self.assertIsNone(xm.core._current_experiment.get(None))

    @parameterized.named_parameters(
        (
            "unwrapped_study_object",
            types.SimpleNamespace(search_space="s", metric_information=[]),
            None,
            TypeError,
            r"xm_cloud\.study",
        ),
        (
            "auxiliary_unit_job",
            lambda: xm.AuxiliaryUnitJob(_create_job(), termination_delay_secs=10),
            None,
            ValueError,
            "AuxiliaryUnitJob",
        ),
        (
            "invalid_settings",
            _create_job,
            xm.WorkUnitRole(),
            ValueError,
            "WorkUnitSettings",
        ),
    )
    def test_invalid_add_arguments_do_not_materialize_experiment(
        self, job_or_factory, settings, exc_cls, error_regex
    ) -> None:
        job = (
            job_or_factory()
            if callable(job_or_factory) and not isinstance(job_or_factory, xm.Job)
            else job_or_factory
        )
        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(exc_cls, error_regex):
                with xm_cloud.create_experiment("title") as exp:
                    exp.add(job, settings=settings)

        self.stub.create_experiment.assert_not_called()
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_add_work_unit_materializes_standard_and_completes_on_exit(self) -> None:
        self.stub.create_work_unit.return_value = operations_pb2.Operation(
            name=f"{_EXPERIMENT_NAME}/workUnits/1/operations/op"
        )

        with mock.patch.object(experiment, "_convert_job_group_to_ess_job_set", return_value=[]):
            with xm_cloud.create_experiment("title") as exp:
                work_unit = exp.add_and_wait(_create_job())

        self.assertEqual(work_unit.work_unit_id, 1)
        self.stub.create_experiment.assert_called_once()
        self.assertNotIn("experiment_type", vars(self._sent_experiment()))
        self.assertEqual(self._sent_launch_states(), ["COMPLETED"])

    def test_push_repo_state_failure_logs_warning_without_deadlock(self) -> None:
        self.push_repo_state.side_effect = OSError("git error")

        with self.assertLogs(level="WARNING") as logs:
            exp = xm_cloud.create_experiment("title")
            self.assertEqual(exp.id, 123)

        self.assertTrue(any("Failed to push repo state" in line for line in logs.output))

    def test_add_study_creates_study_and_leaves_launch_state_launching(self) -> None:
        with self.assertNoLogs(level="WARNING"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))
                self.stub.create_experiment.assert_called_once()
                self.assertEqual(exp.id, 123)
                self.assertEqual(exp.resource_name, _EXPERIMENT_NAME)

        self.assertEqual(self._sent_experiment().experiment_type, "STUDY")
        self.assertEqual(self._sent_experiment().study_config, "study-config")
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_async_add_study_resolves_none_and_leaves_launch_state_launching(self) -> None:
        async def _run() -> Any:
            async with xm_cloud.create_experiment(experiment_title="my study") as exp:
                return await exp.add(xm_cloud.study(_study_spec()))

        with self.assertNoLogs(level="WARNING"):
            result = asyncio.run(_run())

        self.assertIsNone(result)
        self.assertEqual(self._sent_experiment().experiment_type, "STUDY")
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_add_and_wait_study_returns_none_and_leaves_launch_state_launching(self) -> None:
        with self.assertNoLogs(level="WARNING"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                result = exp.add_and_wait(xm_cloud.study(_study_spec()))

        self.assertIsNone(result)
        self.assertEqual(self._sent_experiment().experiment_type, "STUDY")
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_study_exit_with_exception_marks_launch_state_failed(self) -> None:
        def _run() -> None:
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))
                raise RuntimeError("post-add failure")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "post-add failure"):
                _run()

        self.assertEqual(self._sent_launch_states(), ["FAILED"])

    def test_async_study_exit_with_exception_marks_launch_state_failed(self) -> None:
        async def _run() -> None:
            async with xm_cloud.create_experiment(experiment_title="my study") as exp:
                await exp.add(xm_cloud.study(_study_spec()))
                raise RuntimeError("post-add failure")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "post-add failure"):
                asyncio.run(_run())

        self.assertEqual(self._sent_launch_states(), ["FAILED"])

    def test_add_study_rpc_failure_raises_immediately_without_orphan_cleanup(self) -> None:
        self.stub.create_experiment.side_effect = RuntimeError("hpo disabled")

        with self.assertRaisesRegex(RuntimeError, "hpo disabled"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))

        self.stub.create_experiment.assert_called_once()
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_add_study_logs_server_status_warning(self) -> None:
        self.stub.create_experiment.return_value = _created_experiment(30)

        with self.assertLogs(level="WARNING") as logs:
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))

        self.assertLen(logs.output, 1)
        self.assertIn("max_trial_budget clamped to 5", logs.output[0])
        self.assertIn(_EXPERIMENT_NAME, logs.output[0])

    def test_add_study_ignores_non_warning_severities(self) -> None:
        self.stub.create_experiment.return_value = _created_experiment(20)

        with self.assertNoLogs(level="WARNING"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))

    def test_rejects_adding_study_after_experiment_materialized(self) -> None:
        with xm_cloud.create_experiment(experiment_title="my study") as exp:
            _ = exp.id
            with self.assertRaisesRegex(RuntimeError, "already been created on the server"):
                exp.add(xm_cloud.study(_study_spec()))

        self.stub.create_experiment.assert_called_once()

    def test_rejects_adding_work_unit_to_study_experiment(self) -> None:
        with xm_cloud.create_experiment(experiment_title="my study") as exp:
            exp.add(xm_cloud.study(_study_spec()))
            with self.assertRaisesRegex(RuntimeError, r"additional experiment\.add\(\) calls"):
                exp.add(_create_job())

    def test_rejects_adding_second_study_to_study_experiment(self) -> None:
        with xm_cloud.create_experiment(experiment_title="my study") as exp:
            exp.add(xm_cloud.study(_study_spec()))
            with self.assertRaisesRegex(RuntimeError, r"additional experiment\.add\(\) calls"):
                exp.add(xm_cloud.study(_study_spec()))

    @parameterized.named_parameters(
        ("args", {"args": {"lr": 0.1}}),
        ("settings", {"settings": experiment.WorkUnitSettings()}),
        ("identity", {"identity": "wu-1"}),
    )
    def test_rejects_work_unit_kwargs_when_adding_study(self, extra_kwargs) -> None:
        with self.assertRaisesRegex(ValueError, "does not accept args, settings"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(_study_spec(), **extra_kwargs)

        self.stub.create_experiment.assert_not_called()

    def test_rejects_work_unit_kwargs_in_add_and_wait_for_study(self) -> None:
        extra_kwargs: dict[str, Any] = {"identity": "wu-1"}
        with self.assertRaisesRegex(ValueError, "does not accept args, settings"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add_and_wait(_study_spec(), **extra_kwargs)

        self.stub.create_experiment.assert_not_called()

    def test_rejects_add_study_outside_experiment_context(self) -> None:
        exp = xm_cloud.create_experiment(experiment_title="my study")

        with self.assertRaisesRegex(RuntimeError, "Event loop is not running"):
            exp.add(xm_cloud.study(_study_spec()))

        self.stub.create_experiment.assert_not_called()

    def test_rejects_add_work_unit_outside_experiment_context(self) -> None:
        exp = xm_cloud.create_experiment(experiment_title="title")

        with self.assertRaisesRegex(RuntimeError, "Event loop is not running"):
            exp.add(_create_job())

        self.stub.create_experiment.assert_not_called()

    def test_importing_private_study_module_does_not_shadow_xm_cloud_study(self) -> None:
        importlib.import_module("xm_cloud._study")
        self.assertTrue(callable(xm_cloud.study))
        cfg = _study_spec()
        self.assertIs(xm_cloud.study(cfg), cfg)

    def test_reexports_all_public_symbols_on_xm_cloud_and_compat_shim(self) -> None:
        self.assertIs(xm_cloud.Study, _study.Study)
        self.assertIs(xm_cloud.study, _study.study)
        from xmanager import xm_cloud as legacy_xm_cloud

        for symbol in xm_cloud.__all__:
            with self.subTest(symbol=symbol):
                value = getattr(xm_cloud, symbol)
                self.assertIsNotNone(value)
                self.assertIs(getattr(legacy_xm_cloud, symbol), value)


class DummyProtoEnumAliasingTest(absltest.TestCase):
    """Tests unpatched proto enum checks against real compiled protos."""

    def test_standard_experiment_proto_is_not_marked_as_study(self) -> None:
        stub = _create_stub()
        exp = experiment.XManagerCloudExperiment(
            stub,
            experiment_pb2.Experiment(
                name=_EXPERIMENT_NAME,
                experiment_type=experiment_pb2.Experiment.STANDARD,
            ),
        )

        self.assertFalse(exp._is_study)
        with self.assertNoLogs(level="WARNING"):
            experiment._log_status_warning(experiment_pb2.Experiment(name=_EXPERIMENT_NAME))


if __name__ == "__main__":
    absltest.main()
