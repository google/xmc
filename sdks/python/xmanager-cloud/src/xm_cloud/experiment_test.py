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

# pylint: disable=too-many-lines  # 1-to-1 test suite for oversized experiment.py; TODO: split alongside experiment.py

"""Unit tests for xm_cloud.experiment and xm_cloud public re-exports.

Bazel has no PyPI dependencies (`xmanager`, `attrs`, `termcolor`, compiled
protos), so this suite runs against the installed package in
`.github/workflows/xmanager-cloud-package.yml`.
"""

from __future__ import annotations

import asyncio
import datetime
import importlib
import importlib.util
import io
import os
import sys
import threading
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from google.longrunning import operations_pb2
from google.protobuf import struct_pb2, timestamp_pb2
from xmanager import xm
from xmanager.xm import id_predictor as xm_id_predictor
from xmanager.xm_local import executables
from xmanager_cloud.experiment_state_server import experiment_state_api
from xmanager_cloud.experiment_state_server.proto import (
    api_pb2 as experiment_state_service_pb2,
    artifact_pb2,
    experiment_pb2,
    priority_pb2,
    status_message_pb2,
    status_pb2,
    structured_message_pb2,
    study_pb2,
    url_pb2,
    work_unit_pb2,
)
from xmanager_cloud.xid_service.proto import messages_pb2 as xid_messages_pb2

import xm_cloud
from xm_cloud import _study, executor as xm_cloud_executor, experiment, snapshot_code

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
        self,
        request: experiment_state_service_pb2.UpdateWorkUnitRequest,
        *,
        timeout: float | None = None,
    ) -> work_unit_pb2.WorkUnit:
        del timeout
        for path in request.update_mask.paths:
            value = getattr(request.work_unit, path)
            self._stored[path] = list(value) if path in ("urls", "tags") else value
        return work_unit_pb2.WorkUnit(name=request.work_unit.name, **self._stored)


class _FakeUpdateExperiment:
    """In-memory AIP-134 fake for `update_experiment` preserving stored fields."""

    def __init__(self, initial: experiment_pb2.Experiment) -> None:
        self._proto = experiment_pb2.Experiment()
        self._proto.CopyFrom(initial)

    def __call__(
        self,
        request: experiment_state_service_pb2.UpdateExperimentRequest,
        *,
        timeout: float | None = None,
    ) -> experiment_pb2.Experiment:
        del timeout
        for path in request.update_mask.paths:
            if path in ("urls", "tags"):
                field = getattr(self._proto, path)
                del field[:]
                field.extend(getattr(request.experiment, path))
            elif path == "acls":
                self._proto.acls.CopyFrom(request.experiment.acls)
            else:
                setattr(self._proto, path, getattr(request.experiment, path))
        result = experiment_pb2.Experiment()
        result.CopyFrom(self._proto)
        return result


def _create_stub(
    settings: experiment.WorkUnitSettings | None = None,
) -> mock.MagicMock:
    """Returns a fake ESS stub whose stored work unit is seeded from settings."""
    stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
    stub.update_work_unit.side_effect = _FakeUpdateWorkUnit(
        settings or experiment.WorkUnitSettings()
    )
    stub.create_artifact.return_value = artifact_pb2.Artifact(name="experiments/123/artifacts/1")
    stub.search_artifacts.return_value = experiment_state_service_pb2.ListArtifactsResponse(
        artifacts=[], next_page_token=""
    )
    stub.list_artifacts.return_value = experiment_state_service_pb2.ListArtifactsResponse(
        artifacts=[], next_page_token=""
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


class _IsolatedEnvTestCase(unittest.TestCase):
    """Base TestCase that isolates env vars read by xm_cloud.experiment."""

    def setUp(self) -> None:
        super().setUp()
        env_patch = mock.patch.dict(
            os.environ,
            {"GIT_PYTHON_REFRESH": "quiet"},
            clear=True,
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)


class PublicExportsAndShimTest(_IsolatedEnvTestCase):
    """Verifies real unpatched xm_cloud exports, __dir__, and xmanager.xm_cloud shim."""

    def test_reexports_all_public_symbols_on_xm_cloud_and_compat_shim(self) -> None:
        self.assertIs(xm_cloud.Study, _study.Study)
        self.assertIs(xm_cloud.StudyResult, experiment.StudyResult)
        self.assertIs(xm_cloud.StudyResultStatus, experiment.StudyResultStatus)
        self.assertIs(xm_cloud.BestTrial, experiment.BestTrial)
        self.assertIs(xm_cloud.param, _study.param)
        self.assertIs(xm_cloud.study, _study.study)
        self.assertIs(xm_cloud.StructuredMessage, structured_message_pb2.StructuredMessage)
        from xmanager import xm_cloud as legacy_xm_cloud

        for symbol in xm_cloud.__all__:
            with self.subTest(symbol=symbol):
                value = getattr(xm_cloud, symbol)
                self.assertIsNotNone(value)
                self.assertIs(getattr(legacy_xm_cloud, symbol), value)

    def test_dir_lists_public_exports_and_unknown_attr_raises(self) -> None:
        names = dir(xm_cloud)
        for symbol in xm_cloud.__all__:
            self.assertIn(symbol, names)
        with self.assertRaisesRegex(AttributeError, "no attribute 'does_not_exist'"):
            _ = xm_cloud.does_not_exist


class EnvAndResourceConversionTest(_IsolatedEnvTestCase):
    """Covers TPU mapping, resource conversion, job conversion, and env validation."""

    def test_tpu_type_to_gke_accelerator_mappings_and_v3_boundary(self) -> None:
        cases = (
            (xm.ResourceType.TPU_V4, xm.Topology("2x2x1"), "tpu-v4-podslice"),
            (xm.ResourceType.TPU_V5E, xm.Topology("2x4"), "tpu-v5-lite-podslice"),
            (xm.ResourceType.TPU_V5P, xm.Topology("2x2x1"), "tpu-v5p-slice"),
            (xm.ResourceType.TPU_V6E, xm.Topology("2x4"), "tpu-v6e-slice"),
            (xm.ResourceType.TPU_V7X, xm.Topology("2x2x1"), "tpu7x-standard-4t"),
            (xm.ResourceType.TPU_V3, xm.Topology("2x2"), "tpu-v3-device"),
            (xm.ResourceType.TPU_V3, xm.Topology("4x4"), "tpu-v3-slice"),
        )
        for resource_type, topology, expected in cases:
            with self.subTest(resource_type=resource_type, topology=topology.name):
                self.assertEqual(
                    experiment._tpu_type_to_gke_accelerator(resource_type, topology),
                    expected,
                )

        with self.assertRaisesRegex(ValueError, "Unsupported TPU type"):
            experiment._tpu_type_to_gke_accelerator(xm.ResourceType.CPU, xm.Topology("2x2"))

    def test_kueue_queue_name_validation_and_work_unit_settings_isolation(self) -> None:
        first = experiment.WorkUnitSettings()
        second = experiment.WorkUnitSettings()
        self.assertIsNot(first.scheduling_constraints, second.scheduling_constraints)
        self.assertEqual(first.scheduling_constraints.queue_name, "cpu-queue")

        with mock.patch.dict(os.environ, {"XMANAGER_CPU_QUEUE_NAME": "custom-q"}, clear=True):
            self.assertEqual(
                experiment.WorkUnitSettings().scheduling_constraints.queue_name, "custom-q"
            )

        with mock.patch.dict(os.environ, {"XMANAGER_CPU_QUEUE_NAME": "   "}, clear=True):
            self.assertEqual(experiment._get_kueue_queue_name(), "cpu-queue")

        for bad_queue in ("BAD_UPPER", "q\nnext", "q\x1b[31m", "bad\udcff"):
            with self.subTest(bad_queue=bad_queue):
                with mock.patch.dict(
                    os.environ, {"XMANAGER_CPU_QUEUE_NAME": bad_queue}, clear=True
                ):
                    with self.assertRaisesRegex(ValueError, "Invalid XMANAGER_CPU_QUEUE_NAME"):
                        experiment._get_kueue_queue_name()

    def test_convert_requirements_cpu_gpu_tpu_and_errors(self) -> None:
        cpu_exec = xm_cloud_executor.KubernetesJobExecutor(
            xm.JobRequirements(cpu=2.5, ram=4 * xm.GiB)
        )
        cpu_res = experiment._convert_requirements_to_resource_set(cpu_exec)
        self.assertEqual(cpu_res.cpu_resources.cpu_millicores, 2500)
        self.assertEqual(cpu_res.cpu_resources.memory_bytes, 4 * xm.GiB)

        gpu_exec = xm_cloud_executor.KubernetesJobExecutor(xm.JobRequirements(v100=2))
        gpu_res = experiment._convert_requirements_to_resource_set(gpu_exec)
        self.assertEqual(gpu_res.gpu_resources.count, 2)

        tpu_exec = xm_cloud_executor.KubernetesJobExecutor(xm.JobRequirements(tpu_v5e="2x4"))
        tpu_res = experiment._convert_requirements_to_resource_set(tpu_exec)
        self.assertEqual(tpu_res.tpu_resources.type, "tpu-v5-lite-podslice")
        self.assertEqual(tpu_res.tpu_resources.topology, "2x4")

        # Empty requirements fails cleanly with domain ValueError (not unpacking error).
        with self.assertRaisesRegex(ValueError, "Exactly one of"):
            experiment._convert_requirements_to_resource_set(
                xm_cloud_executor.KubernetesJobExecutor()
            )

        # Negative / zero / (0, 1) fractional / bool / non-numeric / NaN / Inf / overflow
        # quantities and invalid requirement combinations all fail cleanly with ValueError.
        bad_reqs: tuple[dict[Any, Any], ...] = (
            {xm.ResourceType.CPU: -1, xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: 0.0005, xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: 1, xm.ResourceType.MEMORY: 0.5},
            {xm.ResourceType.CPU: True, xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: "2", xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: 1, xm.ResourceType.MEMORY: False},
            {xm.ResourceType.CPU: float("inf"), xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: float("nan"), xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: 3_000_000, xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: 10**400, xm.ResourceType.MEMORY: xm.GiB},
            {xm.ResourceType.CPU: 1, xm.ResourceType.MEMORY: 10**30},
            {xm.ResourceType.CPU: 1, xm.ResourceType.MEMORY: 10**400},
            {xm.ResourceType.CPU: 1},
            {xm.ResourceType.V100: 0},
            {xm.ResourceType.V100: -1},
            {xm.ResourceType.V100: 0.5},
            {xm.ResourceType.V100: True},
            {xm.ResourceType.V100: 10**20},
            {xm.ResourceType.CPU: 1, xm.ResourceType.V100: 1},
            {xm.ResourceType.CPU: 1, xm.ResourceType.MEMORY: xm.GiB, xm.ResourceType.V100: 1},
        )
        for bad_req in bad_reqs:
            with self.subTest(bad_req=bad_req):
                bad_exec = xm_cloud_executor.KubernetesJobExecutor()
                bad_exec.requirements.task_requirements = bad_req
                with self.assertRaises(ValueError):
                    experiment._convert_requirements_to_resource_set(bad_exec)

        # TPU without topology raises ValueError.
        tpu_no_topo = xm_cloud_executor.KubernetesJobExecutor()
        tpu_no_topo.requirements.task_requirements = {xm.ResourceType.TPU_V5E: 1}
        tpu_no_topo.requirements.topology = None
        with self.assertRaisesRegex(ValueError, "requires a topology"):
            experiment._convert_requirements_to_resource_set(tpu_no_topo)

    def test_convert_xm_job_to_ess_job_and_job_group(self) -> None:
        executable = executables.GoogleContainerRegistryImage(
            name="my_img",
            image_path="gcr.io/project/img:v1",
            args=xm.SequentialArgs.from_collection(["python3", "train.py"]),
            env_vars={"BASE_ENV": "base", "ENV": "overridden"},
        )
        executable.args_list = ["--pre=1"]
        job = xm.Job(
            name="worker",
            executable=executable,
            executor=xm_cloud_executor.KubernetesJobExecutor(
                requirements=xm.JobRequirements(cpu=2, ram=2 * xm.GiB, replicas=3),
                replica_retry_limit=1,
                active_deadline_seconds=600,
                annotations={"k": "v"},
                service_account="trainer-ksa",
                dependency=xm_cloud_executor.Dependency(
                    job_name="server",
                    state=xm_cloud_executor.JobDependencyState.COMPLETED,
                ),
            ),
            args={"lr": "0.01"},
            env_vars={"ENV": "prod"},
        )
        ess_jobs = experiment._convert_job_group_to_ess_job_set(
            xm.JobGroup(worker=job),
            {"worker": {"batch": "32"}},
        )
        self.assertEqual(len(ess_jobs), 1)
        ess_job = ess_jobs[0]
        self.assertEqual(ess_job.name, "worker")
        self.assertEqual(ess_job.spec.name, "")
        self.assertEqual(ess_job.service_account, "trainer-ksa")
        self.assertEqual(ess_job.replicas, 3)
        self.assertEqual(ess_job.retry_limit, 1)
        self.assertEqual(ess_job.active_deadline_seconds, 600)
        self.assertEqual(dict(ess_job.annotations), {"k": "v"})
        self.assertEqual(ess_job.dependency_order.job_name, "server")
        self.assertEqual(ess_job.spec.docker_image, "gcr.io/project/img:v1")
        self.assertEqual(dict(ess_job.spec.args), {})
        self.assertEqual(
            list(ess_job.spec.args_list),
            ["--pre=1", "python3", "train.py", "--lr=0.01", "--batch=32"],
        )
        self.assertEqual(dict(ess_job.spec.env_vars), {"BASE_ENV": "base", "ENV": "prod"})

        # Nested {"args": ...} shape from ExperimentUnit._work_unit_arguments works cleanly.
        ess_jobs_nested = experiment._convert_job_group_to_ess_job_set(
            xm.JobGroup(worker=job),
            {"worker": {"args": {"epochs": 10}}},
        )
        self.assertEqual(
            list(ess_jobs_nested[0].spec.args_list),
            ["--pre=1", "python3", "train.py", "--lr=0.01", "--epochs=10"],
        )

        # Explicit None or empty-collection args_view entries work, while falsy invalid types fail.
        ess_jobs_none = experiment._convert_job_group_to_ess_job_set(
            xm.JobGroup(worker=job),
            {"worker": None},
        )
        self.assertEqual(
            list(ess_jobs_none[0].spec.args_list),
            ["--pre=1", "python3", "train.py", "--lr=0.01"],
        )
        ess_jobs_empty = experiment._convert_job_group_to_ess_job_set(
            xm.JobGroup(worker=job),
            {"worker": {}},
        )
        self.assertEqual(
            list(ess_jobs_empty[0].spec.args_list),
            ["--pre=1", "python3", "train.py", "--lr=0.01"],
        )
        with self.assertRaisesRegex(ValueError, "SequentialArgs from string"):
            experiment._convert_job_group_to_ess_job_set(
                xm.JobGroup(worker=job),
                {"worker": ""},
            )

        # Unsupported executable type fails cleanly.
        bad_exec_job = xm.Job(
            name="bad",
            executable=mock.MagicMock(),
            executor=xm_cloud_executor.KubernetesJobExecutor(xm.JobRequirements(cpu=1, ram=xm.GiB)),
        )
        with self.assertRaisesRegex(ValueError, "Only GoogleContainerRegistryImage"):
            experiment._convert_xm_job_to_ess_job(bad_exec_job, {})

        # Unsupported executor type fails cleanly.
        bad_executor_job = xm.Job(
            name="bad",
            executable=executables.GoogleContainerRegistryImage(
                name="img", image_path="gcr.io/p/i:1"
            ),
            executor=mock.MagicMock(),
        )
        with self.assertRaisesRegex(ValueError, "Only KubernetesJobExecutor"):
            experiment._convert_xm_job_to_ess_job(bad_executor_job, {})


class WorkUnitTagsAndUrlsTest(_IsolatedEnvTestCase):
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

    def test_remove_urls(self) -> None:
        for name, initial_urls, expected in (
            ("no_initial_urls", None, []),
            ("initial_urls", [_URL_A, _URL_B], [_URL_B]),
        ):
            with self.subTest(name=name):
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

    def test_add_tags(self) -> None:
        for name, initial_tags, expected in (
            ("no_initial_tags", None, ["b"]),
            ("initial_tags", ["a"], ["a", "b"]),
        ):
            with self.subTest(name=name):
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

    def test_remove_tags(self) -> None:
        for name, initial_tags, expected in (
            ("no_initial_tags", None, []),
            ("initial_tags", ["a", "b"], ["b"]),
        ):
            with self.subTest(name=name):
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

    def test_uncreated_work_unit_raises_on_id_name_and_update(self) -> None:
        stub = _create_stub()
        exp = _create_experiment(stub)
        wu = experiment.XManagerCloudWorkUnit(
            experiment=exp,
            create_task=mock.MagicMock(),
            experiment_state_stub=stub,
            settings=experiment.WorkUnitSettings(),
            work_unit_id_predictor=None,
        )
        with self.assertRaisesRegex(RuntimeError, "work unit ID is not known"):
            _ = wu.work_unit_id
        with self.assertRaisesRegex(RuntimeError, "resource name is not yet known"):
            _ = wu.experiment_unit_name
        with self.assertRaisesRegex(RuntimeError, "resource name is not yet known"):
            wu.set_notes("note")


class AddAndWaitTest(_IsolatedEnvTestCase):
    def test_returns_launched_work_unit_with_real_job_conversion(self) -> None:
        settings = experiment.WorkUnitSettings(urls=[_URL_A])
        stub = _create_stub(settings)
        stub.create_work_unit.return_value = operations_pb2.Operation(
            name=f"{_EXPERIMENT_NAME}/workUnits/7/operations/op"
        )
        exp = _create_experiment(stub)

        with exp:
            work_unit = exp.add_and_wait(_create_job(), settings=settings)
            work_unit.add_urls([_URL_B])

        self.assertIsInstance(work_unit, experiment.XManagerCloudWorkUnit)
        self.assertEqual(work_unit.work_unit_id, 7)
        self.assertEqual(work_unit.experiment_unit_name, f"{_EXPERIMENT_NAME}/workUnits/7")
        stub.create_work_unit.assert_called_once()
        req = stub.create_work_unit.call_args.args[0]
        self.assertEqual(len(req.work_unit.executable.jobset.jobs), 1)
        self.assertEqual(req.work_unit.executable.jobset.jobs[0].name, "job")
        self.assertSequenceEqual(_sent_work_unit(stub).urls, [_URL_A, _URL_B])

    def test_defaults_settings_when_omitted(self) -> None:
        stub = _create_stub()
        stub.create_work_unit.return_value = operations_pb2.Operation(
            name=f"{_EXPERIMENT_NAME}/workUnits/1/operations/op"
        )
        exp = _create_experiment(stub)

        with exp:
            work_unit = exp.add_and_wait(_create_job())

        self.assertEqual(work_unit.work_unit_id, 1)
        stub.create_work_unit.assert_called_once()
        req = stub.create_work_unit.call_args.args[0]
        self.assertEqual(req.work_unit.executable.scheduling_constraints.queue_name, "cpu-queue")
        self.assertEqual(
            req.work_unit.work_unit_type,
            work_unit_pb2.WorkUnit.WorkUnitType.STANDARD,
        )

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

        work_unit = asyncio.run(_add_and_wait_in_worker_thread())

        self.assertEqual(work_unit.work_unit_id, 3)

    def test_raises_runtime_error_on_experiment_event_loop(self) -> None:
        exp = _create_experiment(_create_stub())

        async def _add_and_wait_in_async_context() -> None:
            async with exp:
                exp.add_and_wait(_create_job(), settings=experiment.WorkUnitSettings())

        with self.assertRaisesRegex(RuntimeError, r"await experiment\.add"):
            asyncio.run(_add_and_wait_in_async_context())


def _load_pyvizier_fakes() -> Any:
    """Loads sibling `_pyvizier_fakes_test.py` even under `python -I`."""
    fakes_path = Path(__file__).with_name("_pyvizier_fakes_test.py")
    spec = importlib.util.spec_from_file_location("_xm_cloud_exp_pyvizier_fakes_test", fakes_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load {fakes_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_vz = _load_pyvizier_fakes()


def _study_spec() -> _study.Study:
    return _study.Study(
        study_pb2.StudyConfig(
            max_trial_budget=10,
            max_parallel_trials=1,
            algorithm="GRID_SEARCH",
        )
    )


def _created_experiment(
    *,
    severity: int = structured_message_pb2.StructuredMessage.SEVERITY_UNSPECIFIED,
    user_facing_text: str = "max_trial_budget clamped to 5",
    experiment_type: int = experiment_pb2.Experiment.STANDARD,
) -> experiment_pb2.Experiment:
    """Returns a real compiled Experiment proto with status message."""
    ts = timestamp_pb2.Timestamp()
    ts.FromDatetime(datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC))
    return experiment_pb2.Experiment(
        name=_EXPERIMENT_NAME,
        title="title",
        creator="alice@example.com",
        create_time=ts,
        priority=priority_pb2.Priority.NORMAL,
        tags=["initial"],
        urls=[_URL_A],
        experiment_type=experiment_type,
        status=status_pb2.ExperimentStatus(
            structured_status_message=structured_message_pb2.StructuredMessage(
                severity=severity,
                user_facing_text=user_facing_text,
            )
        ),
    )


class LazyExperimentAndStudyTest(_IsolatedEnvTestCase):
    """Tests lazy CreateExperiment materialization and study submission against real protos."""

    def setUp(self) -> None:
        super().setUp()
        self.stub = mock.create_autospec(experiment_state_api.ExperimentStateGRpcApi, instance=True)
        self.stub.create_experiment.return_value = _created_experiment()
        self.stub.update_experiment.return_value = _created_experiment()
        self.stub.search_work_units.return_value = (
            experiment_state_service_pb2.ListWorkUnitsResponse(work_units=[], next_page_token="")
        )
        self.stub.create_artifact.return_value = artifact_pb2.Artifact(
            name="experiments/123/artifacts/1"
        )
        self.stub.search_status_messages.return_value = (
            experiment_state_service_pb2.ListStatusMessagesResponse(
                status_messages=[], next_page_token=""
            )
        )
        self.push_repo_state = self.enterContext(
            mock.patch.object(experiment.XManagerCloudExperiment, "_push_repo_state")
        )
        self.enterContext(
            mock.patch.object(
                experiment_state_api,
                "get_experiment_state_api",
                return_value=self.stub,
            )
        )

    def _sent_experiment(self) -> experiment_pb2.Experiment:
        return self.stub.create_experiment.call_args.kwargs["request"].experiment

    def _sent_launch_states(self) -> list[int]:
        return [
            call.args[0].launch_state
            for call in self.stub.update_experiment_launch_state.call_args_list
        ]

    def test_standard_request_is_unchanged(self) -> None:
        request = experiment._generate_create_experiment_request(
            "title",
            acls=None,
            priority=priority_pb2.Priority.HIGH,
            urls=None,
            tags=["t"],
            notes="n",
        )

        self.assertEqual(request.experiment.title, "title")
        self.assertEqual(request.experiment.priority, priority_pb2.Priority.HIGH)
        self.assertEqual(list(request.experiment.tags), ["t"])
        self.assertEqual(request.experiment.notes, "n")
        self.assertEqual(
            request.experiment.experiment_type,
            experiment_pb2.Experiment.EXPERIMENT_TYPE_UNSPECIFIED,
        )

    def test_study_request_sets_type_and_config(self) -> None:
        request = experiment._generate_create_experiment_request(
            "title", study_config=_study_spec()
        )

        self.assertEqual(request.experiment.title, "title")
        self.assertEqual(request.experiment.experiment_type, experiment_pb2.Experiment.STUDY)
        self.assertEqual(request.experiment.study_config.max_trial_budget, 10)

    def test_init_requires_exactly_one_of_proto_or_pending_request(self) -> None:
        with self.assertRaisesRegex(ValueError, "Exactly one"):
            experiment.XManagerCloudExperiment(self.stub)
        with self.assertRaisesRegex(ValueError, "Exactly one"):
            experiment.XManagerCloudExperiment(
                self.stub,
                experiment_pb2.Experiment(name=_EXPERIMENT_NAME),
                _pending_request=experiment._PendingExperimentRequest(),
            )

    def test_init_with_experiment_proto_detects_study_type(self) -> None:
        study_exp = experiment.XManagerCloudExperiment(
            self.stub,
            _created_experiment(experiment_type=experiment_pb2.Experiment.STUDY),
        )
        std_exp = experiment.XManagerCloudExperiment(
            self.stub,
            _created_experiment(experiment_type=experiment_pb2.Experiment.STANDARD),
        )

        self.assertTrue(study_exp._is_study)
        self.assertFalse(std_exp._is_study)
        with self.assertNoLogs(level="WARNING"):
            with study_exp:
                with self.assertRaisesRegex(RuntimeError, r"additional experiment\.add\(\) calls"):
                    study_exp.add(_create_job())
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_first_access_materializes_pending_experiment(self) -> None:
        accessors = (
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
            (
                "create_artifact",
                lambda exp: exp.create_artifact(
                    url=url_pb2.Url(url="https://art.example.com", display_name="art")
                ),
            ),
            ("list_status_messages", lambda exp: exp.list_status_messages()),
            ("create_dashboard", lambda exp: exp.create_dashboard("dash")),
        )
        for name, access_fn in accessors:
            with self.subTest(accessor=name):
                self.stub.create_experiment.reset_mock()
                self.stub.create_artifact.reset_mock()
                self.push_repo_state.reset_mock()
                with (
                    mock.patch.object(experiment.dashboard, "create_plot"),
                    mock.patch.object(experiment.dashboard, "create_chart") as mock_chart,
                    mock.patch.object(
                        experiment.dashboard, "create_dashboard", return_value="dash"
                    ),
                ):
                    exp = xm_cloud.create_experiment("title", tags=["t"])
                    self.stub.create_experiment.assert_not_called()
                    self.push_repo_state.assert_not_called()

                    result = access_fn(exp)

                    if name == "id":
                        self.assertEqual(result, 123)
                    elif name == "resource_name":
                        self.assertEqual(result, _EXPERIMENT_NAME)
                    elif name == "title":
                        self.assertEqual(result, "title")
                    elif name == "author":
                        self.assertEqual(result, "alice@example.com")
                    elif name == "creation_time":
                        self.assertEqual(result, datetime.datetime(2026, 1, 2, 0, 0))
                    elif name == "priority":
                        self.assertEqual(result, priority_pb2.Priority.NORMAL)
                    elif name == "status":
                        self.assertEqual(result, _created_experiment().status)
                    elif name == "work_units":
                        self.assertEqual(result, {})
                    elif name == "create_dashboard":
                        self.assertEqual(mock_chart.call_args.kwargs["wid"], 1)
                    elif name == "create_artifact":
                        self.stub.create_artifact.assert_called_once()
                        self.assertEqual(
                            self.stub.create_artifact.call_args.kwargs["timeout"],
                            experiment._DEFAULT_RPC_TIMEOUT_SECONDS,
                        )

                self.stub.create_experiment.assert_called_once()
                self.push_repo_state.assert_called_once()
                self.assertEqual(
                    self._sent_experiment().experiment_type,
                    experiment_pb2.Experiment.EXPERIMENT_TYPE_UNSPECIFIED,
                )
                self.assertFalse(self._sent_experiment().HasField("study_config"))

    def test_empty_with_block_materializes_standard_experiment_on_exit(self) -> None:
        with self.assertLogs(level="WARNING") as logs:
            with xm_cloud.create_experiment("title"):
                self.stub.create_experiment.assert_not_called()

        self.stub.create_experiment.assert_called_once()
        self.assertEqual(
            self._sent_experiment().experiment_type,
            experiment_pb2.Experiment.EXPERIMENT_TYPE_UNSPECIFIED,
        )
        self.assertFalse(self._sent_experiment().HasField("study_config"))
        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.COMPLETED],
        )
        self.assertTrue(any("No work units were added" in line for line in logs.output))

    def test_empty_async_with_block_materializes_standard_experiment_on_exit(self) -> None:
        async def _run() -> None:
            async with xm_cloud.create_experiment("title"):
                self.stub.create_experiment.assert_not_called()

        with self.assertLogs(level="WARNING") as logs:
            asyncio.run(_run())

        self.stub.create_experiment.assert_called_once()
        self.assertEqual(
            self._sent_experiment().experiment_type,
            experiment_pb2.Experiment.EXPERIMENT_TYPE_UNSPECIFIED,
        )
        self.assertFalse(self._sent_experiment().HasField("study_config"))
        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.COMPLETED],
        )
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

        with xm_cloud.create_experiment("title") as exp:
            exp.add(_create_job())

        self.assertEqual(call_order, ["create_work_unit", "update_launch_state"])
        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.COMPLETED],
        )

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

        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.FAILED],
        )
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

        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.FAILED],
        )
        self.assertIsNone(xm.core._current_experiment.get(None))

    def test_invalid_add_arguments_do_not_materialize_experiment(self) -> None:
        cases = (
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
        for name, job_or_factory, settings, exc_cls, error_regex in cases:
            with self.subTest(case=name):
                self.stub.create_experiment.reset_mock()
                self.stub.update_experiment_launch_state.reset_mock()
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

        with xm_cloud.create_experiment("title") as exp:
            work_unit = exp.add_and_wait(_create_job())

        self.assertEqual(work_unit.work_unit_id, 1)
        self.stub.create_experiment.assert_called_once()
        self.assertEqual(
            self._sent_experiment().experiment_type,
            experiment_pb2.Experiment.EXPERIMENT_TYPE_UNSPECIFIED,
        )
        self.assertFalse(self._sent_experiment().HasField("study_config"))
        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.COMPLETED],
        )

    def test_push_repo_state_failure_logs_warning_without_deadlock(self) -> None:
        self.push_repo_state.side_effect = OSError("git error")

        with self.assertLogs(level="WARNING") as logs:
            exp = xm_cloud.create_experiment("title")
            self.assertEqual(exp.id, 123)

        self.assertTrue(any("Failed to push repo state" in line for line in logs.output))

    def test_push_repo_state_runs_outside_creation_lock(self) -> None:
        lock_held_in_other_thread: list[bool] = []

        def _probe_lock() -> None:
            acquired = exp._creation_lock.acquire(blocking=False)
            if acquired:
                exp._creation_lock.release()
            lock_held_in_other_thread.append(not acquired)

        def _push_repo_probe() -> None:
            t = threading.Thread(target=_probe_lock)
            t.start()
            t.join(timeout=5)

        self.push_repo_state.side_effect = _push_repo_probe
        exp = xm_cloud.create_experiment("title")
        self.assertEqual(exp.id, 123)
        self.assertEqual(lock_held_in_other_thread, [False])

    def test_finalize_error_does_not_mask_active_exception(self) -> None:
        self.stub.update_experiment_launch_state.side_effect = RuntimeError("rpc unavailable")

        with self.assertLogs(level="ERROR") as logs:
            with self.assertRaisesRegex(ValueError, "original user failure"):
                with xm_cloud.create_experiment("title") as exp:
                    _ = exp.id
                    raise ValueError("original user failure")

        self.assertTrue(any("Failed to finalize experiment launch" in line for line in logs.output))

    def test_add_study_creates_study_and_leaves_launch_state_launching(self) -> None:
        with self.assertNoLogs(level="WARNING"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))
                self.stub.create_experiment.assert_called_once()
                self.assertEqual(exp.id, 123)
                self.assertEqual(exp.resource_name, _EXPERIMENT_NAME)

        self.assertEqual(self._sent_experiment().experiment_type, experiment_pb2.Experiment.STUDY)
        self.assertEqual(self._sent_experiment().study_config.max_trial_budget, 10)
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_async_add_study_resolves_none_and_leaves_launch_state_launching(self) -> None:
        async def _run() -> Any:
            async with xm_cloud.create_experiment(experiment_title="my study") as exp:
                return await exp.add(xm_cloud.study(_study_spec()))

        with self.assertNoLogs(level="WARNING"):
            result = asyncio.run(_run())

        self.assertIsNone(result)
        self.assertEqual(self._sent_experiment().experiment_type, experiment_pb2.Experiment.STUDY)
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_add_and_wait_study_returns_none_and_leaves_launch_state_launching(self) -> None:
        with self.assertNoLogs(level="WARNING"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                result = exp.add_and_wait(xm_cloud.study(_study_spec()))

        self.assertIsNone(result)
        self.assertEqual(self._sent_experiment().experiment_type, experiment_pb2.Experiment.STUDY)
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_study_exit_with_exception_marks_launch_state_failed(self) -> None:
        def _run() -> None:
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))
                raise RuntimeError("post-add failure")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "post-add failure"):
                _run()

        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.FAILED],
        )

    def test_async_study_exit_with_exception_marks_launch_state_failed(self) -> None:
        async def _run() -> None:
            async with xm_cloud.create_experiment(experiment_title="my study") as exp:
                await exp.add(xm_cloud.study(_study_spec()))
                raise RuntimeError("post-add failure")

        with self.assertNoLogs(level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "post-add failure"):
                asyncio.run(_run())

        self.assertEqual(
            self._sent_launch_states(),
            [status_pb2.ExperimentStatus.LaunchState.FAILED],
        )

    def test_add_study_rpc_failure_raises_immediately_without_orphan_cleanup(self) -> None:
        self.stub.create_experiment.side_effect = RuntimeError("hpo disabled")

        with self.assertRaisesRegex(RuntimeError, "hpo disabled"):
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))

        self.stub.create_experiment.assert_called_once()
        self.stub.update_experiment_launch_state.assert_not_called()

    def test_add_study_logs_escaped_server_status_warning(self) -> None:
        self.stub.create_experiment.return_value = _created_experiment(
            severity=structured_message_pb2.StructuredMessage.WARNING,
            user_facing_text="max_trial_budget clamped\n\x1b[31mFAKE",
        )

        with self.assertLogs(level="WARNING") as logs:
            with xm_cloud.create_experiment(experiment_title="my study") as exp:
                exp.add(xm_cloud.study(_study_spec()))

        self.assertEqual(len(logs.output), 1)
        self.assertIn("max_trial_budget clamped\\n", logs.output[0])
        self.assertNotIn("\x1b", logs.output[0])
        self.assertIn(_EXPERIMENT_NAME, logs.output[0])

    def test_add_study_ignores_non_warning_severities(self) -> None:
        self.stub.create_experiment.return_value = _created_experiment(
            severity=structured_message_pb2.StructuredMessage.INFO
        )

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

    def test_rejects_work_unit_kwargs_when_adding_study(self) -> None:
        for name, extra_kwargs in (
            ("args", {"args": {"lr": 0.1}}),
            ("settings", {"settings": experiment.WorkUnitSettings()}),
            ("identity", {"identity": "wu-1"}),
        ):
            with self.subTest(kwarg=name):
                self.stub.create_experiment.reset_mock()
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

    def test_study_with_single_unnamed_job_populates_trial_template_without_mutating_job(
        self,
    ) -> None:
        job = xm.Job(
            executable=executables.GoogleContainerRegistryImage(
                name="My_Trainer.v1",
                image_path="gcr.io/project/trainer:v1",
            ),
            executor=xm_cloud.KubernetesJobExecutor(xm.JobRequirements(cpu=2, ram=4 * xm.GiB)),
            args={"epochs": 10},
        )
        problem = _vz.ProblemStatement(
            _vz.SearchSpace([_vz.double("lr", 1e-4, 1e-1, _vz.ScaleType.LOG)]),
            [_vz.objective("accuracy")],
        )

        with xm_cloud.create_experiment(experiment_title="single-job study") as exp:
            exp.add(
                xm_cloud.study(
                    job,
                    problem,
                    max_trial_budget=20,
                    num_parallel_work_units=4,
                    algorithm="RANDOM_SEARCH",
                )
            )

        self.assertEqual(job.name, "")
        sent_cfg = self._sent_experiment().study_config
        self.assertEqual(sent_cfg.max_trial_budget, 20)
        self.assertEqual(sent_cfg.max_parallel_trials, 4)
        self.assertTrue(sent_cfg.HasField("trial_template"))
        tmpl = sent_cfg.trial_template
        self.assertEqual(tmpl.priority, priority_pb2.Priority.PRIORITY_UNSPECIFIED)
        self.assertEqual(tmpl.executable.scheduling_constraints.queue_name, "cpu-queue")
        self.assertEqual(len(tmpl.executable.jobset.jobs), 1)
        ess_job = tmpl.executable.jobset.jobs[0]
        self.assertEqual(ess_job.name, "my-trainer-v1")
        self.assertEqual(ess_job.spec.docker_image, "gcr.io/project/trainer:v1")
        self.assertEqual(ess_job.spec.resources.cpu_resources.cpu_millicores, 2000)
        self.assertEqual(dict(ess_job.spec.args), {})
        self.assertEqual(list(ess_job.spec.args_list), ["--epochs=10"])

    def test_study_with_multi_job_group_placeholders_and_settings_populates_trial_template(
        self,
    ) -> None:
        trainer_job = xm.Job(
            executable=executables.GoogleContainerRegistryImage(
                name="trainer-img",
                image_path="gcr.io/project/trainer:v2",
            ),
            executor=xm_cloud.KubernetesJobExecutor(
                requirements=xm.JobRequirements(cpu=4, ram=8 * xm.GiB, replicas=2),
                service_account="study-ksa",
            ),
            args={"learning_rate": xm_cloud.param("lr"), "opt": xm_cloud.param("opt")},
        )
        eval_job = xm.Job(
            executable=executables.GoogleContainerRegistryImage(
                name="eval-img",
                image_path="gcr.io/project/eval:v2",
            ),
            executor=xm_cloud.KubernetesJobExecutor(
                requirements=xm.JobRequirements(cpu=1, ram=2 * xm.GiB),
                dependency=xm_cloud_executor.Dependency(
                    job_name="trainer",
                    state=xm_cloud_executor.JobDependencyState.COMPLETED,
                ),
            ),
            args=[f"--batch_size={xm_cloud.param('batch')}"],
        )
        job_group = xm.JobGroup(trainer=trainer_job, nested=xm.JobGroup(eval_worker=eval_job))
        problem = _vz.ProblemStatement(
            _vz.SearchSpace(
                [
                    _vz.double("lr", 1e-4, 1e-1),
                    _vz.categorical("opt", ["adam", "sgd"]),
                    _vz.integer("batch", 16, 64),
                ]
            ),
            [_vz.objective("loss", _vz.ObjectiveMetricGoal.MINIMIZE)],
        )
        settings = xm_cloud.WorkUnitSettings(
            scheduling_constraints=xm_cloud.SchedulingConstraints(queue_name="gpu-queue"),
            priority=xm_cloud.Priority.HIGH,
        )

        with xm_cloud.create_experiment(experiment_title="multi-job study") as exp:
            exp.add(
                xm_cloud.study(
                    job_group,
                    problem,
                    max_trial_budget=12,
                    num_parallel_work_units=3,
                    algorithm="QUASI_RANDOM_SEARCH",
                    settings=settings,
                )
            )

        self.assertEqual(trainer_job.name, "")
        self.assertEqual(eval_job.name, "")
        tmpl = self._sent_experiment().study_config.trial_template
        self.assertEqual(tmpl.priority, priority_pb2.Priority.HIGH)
        self.assertEqual(tmpl.executable.scheduling_constraints.queue_name, "gpu-queue")
        jobs = tmpl.executable.jobset.jobs
        self.assertEqual([j.name for j in jobs], ["trainer", "nested-eval-worker"])
        self.assertEqual(jobs[0].replicas, 2)
        self.assertEqual(jobs[0].service_account, "study-ksa")
        self.assertEqual(
            list(jobs[0].spec.args_list),
            ["--learning_rate=${trial.lr}", "--opt=${trial.opt}"],
        )
        self.assertEqual(jobs[1].dependency_order.job_name, "trainer")
        self.assertEqual(list(jobs[1].spec.args_list), ["--batch_size=${trial.batch}"])

    def test_study_attaches_job_to_proto_or_study_and_rejects_conflicting_trial_template(
        self,
    ) -> None:
        raw_proto = study_pb2.StudyConfig(
            parameters=[
                study_pb2.ParameterSpec(
                    parameter_id="lr",
                    double_value_spec=study_pb2.DoubleValueSpec(min_value=0.01, max_value=0.1),
                )
            ],
            metrics=[
                study_pb2.MetricSpec(metric_id="acc", goal=study_pb2.MetricSpec.MAXIMIZE),
            ],
            max_trial_budget=8,
            max_parallel_trials=2,
            algorithm="RANDOM_SEARCH",
        )
        job = _create_job()

        from_proto = xm_cloud.study(job, raw_proto, max_trial_budget=8)
        self.assertFalse(raw_proto.HasField("trial_template"))
        self.assertTrue(from_proto.to_proto().HasField("trial_template"))
        self.assertEqual(from_proto.to_proto().trial_template.executable.jobset.jobs[0].name, "job")

        partial_study = xm_cloud.study(raw_proto)
        from_study = xm_cloud.study(job, partial_study)
        self.assertFalse(raw_proto.HasField("trial_template"))
        self.assertTrue(from_study.to_proto().HasField("trial_template"))

        with self.assertRaisesRegex(ValueError, "already sets trial_template"):
            xm_cloud.study(job, from_proto.to_proto())
        with self.assertRaisesRegex(ValueError, "already sets trial_template"):
            xm_cloud.study(job, from_proto)

    def test_study_rejects_invalid_job_and_settings_inputs(self) -> None:
        async def _job_gen(work_unit: xm.WorkUnit) -> None:
            del work_unit

        problem = _vz.ProblemStatement(
            _vz.SearchSpace([_vz.integer("p", 0, 1)]),
            [_vz.objective("accuracy")],
        )
        aux_job = xm.AuxiliaryUnitJob(_create_job(), termination_delay_secs=10)
        with self.assertRaisesRegex(ValueError, "AuxiliaryUnitJob is not supported"):
            xm_cloud.study(aux_job, problem, max_trial_budget=5, algorithm="RANDOM_SEARCH")

        non_dns_exec_job = xm.Job(
            executable=executables.GoogleContainerRegistryImage(
                name="___",
                image_path="gcr.io/project/trainer:v1",
            ),
            executor=xm_cloud.KubernetesJobExecutor(xm.JobRequirements(cpu=1, ram=xm.GiB)),
        )
        with self.assertRaisesRegex(ValueError, "RFC 1123 DNS label"):
            xm_cloud.study(non_dns_exec_job, problem, max_trial_budget=5, algorithm="RANDOM_SEARCH")

        long_name_job = xm.Job(
            executable=executables.GoogleContainerRegistryImage(
                name="a" * 62 + "_b",
                image_path="gcr.io/project/trainer:v1",
            ),
            executor=xm_cloud.KubernetesJobExecutor(xm.JobRequirements(cpu=1, ram=xm.GiB)),
        )
        long_tmpl = experiment.build_trial_template(long_name_job)
        self.assertEqual(long_tmpl.executable.jobset.jobs[0].name, "a" * 62)

        for bad_job in ("not_a_job", 123, _job_gen, xm.JobGroup(bad=_job_gen)):
            with self.subTest(bad_job=bad_job):
                with self.assertRaises(TypeError):
                    xm_cloud.study(bad_job, problem, max_trial_budget=5, algorithm="RANDOM_SEARCH")

        # Empty default metadata collections/strings (e.g. proto3 defaults) are accepted.
        empty_meta_study = xm_cloud.study(
            _create_job(),
            problem,
            max_trial_budget=5,
            algorithm="RANDOM_SEARCH",
            settings=experiment.WorkUnitSettings(tags=[], notes="", urls=[]),
        )
        self.assertTrue(empty_meta_study.to_proto().HasField("trial_template"))

        bad_settings_cases: tuple[tuple[str, Any, str], ...] = (
            ("wrong_type", "not_settings", 'Only WorkUnitSettings values for "settings"'),
            (
                "auxiliary_type",
                experiment.WorkUnitSettings(
                    work_unit_type=work_unit_pb2.WorkUnit.WorkUnitType.AUXILIARY
                ),
                "only support STANDARD work_unit_type",
            ),
            ("tags", experiment.WorkUnitSettings(tags=["t1"]), "tags, notes, and urls"),
            ("notes", experiment.WorkUnitSettings(notes="note"), "tags, notes, and urls"),
            ("urls", experiment.WorkUnitSettings(urls=[_URL_A]), "tags, notes, and urls"),
        )
        for label, bad_settings, expected_err in bad_settings_cases:
            with self.subTest(label=label):
                with self.assertRaisesRegex(ValueError, expected_err):
                    xm_cloud.study(
                        _create_job(),
                        problem,
                        max_trial_budget=5,
                        algorithm="RANDOM_SEARCH",
                        settings=bad_settings,
                    )


class PaginationStubAndTopLevelApisTest(_IsolatedEnvTestCase):
    """Tests pagination, stub isolation, repo snapshot guards, UI link safety, and module APIs."""

    def test_list_all_work_units_handles_empty_string_token_and_detects_cycles(self) -> None:
        stub = _create_stub()
        stub.search_work_units.side_effect = [
            experiment_state_service_pb2.ListWorkUnitsResponse(
                work_units=[work_unit_pb2.WorkUnit(name="experiments/123/workUnits/1")],
                next_page_token="page-2",
            ),
            experiment_state_service_pb2.ListWorkUnitsResponse(
                work_units=[work_unit_pb2.WorkUnit(name="experiments/123/workUnits/2")],
                next_page_token="",
            ),
        ]
        exp = _create_experiment(stub)

        units = exp.list_all_work_units()
        self.assertEqual(sorted(units.keys()), [1, 2])
        self.assertEqual(stub.search_work_units.call_count, 2)

        # Repeated token fails closed with RuntimeError.
        stub.search_work_units.side_effect = [
            experiment_state_service_pb2.ListWorkUnitsResponse(
                work_units=[], next_page_token="loop"
            ),
            experiment_state_service_pb2.ListWorkUnitsResponse(
                work_units=[], next_page_token="loop"
            ),
        ]
        with self.assertRaisesRegex(RuntimeError, "repeated next_page_token"):
            exp.get_work_unit_count()

        # Exceeding _MAX_LIST_PAGES fails closed with RuntimeError.
        stub.search_work_units.side_effect = [
            experiment_state_service_pb2.ListWorkUnitsResponse(work_units=[], next_page_token="p1"),
            experiment_state_service_pb2.ListWorkUnitsResponse(work_units=[], next_page_token="p2"),
        ]
        with mock.patch.object(experiment, "_MAX_LIST_PAGES", 2):
            with self.assertRaisesRegex(RuntimeError, "exceeded maximum page limit"):
                exp.list_all_work_units()

    def test_update_experiment_uses_injected_stub_not_global_singleton(self) -> None:
        injected_stub = _create_stub()
        injected_stub.update_experiment.return_value = _created_experiment()
        singleton_stub = _create_stub()
        exp = _create_experiment(injected_stub)

        with mock.patch.object(
            experiment_state_api, "get_experiment_state_api", return_value=singleton_stub
        ):
            exp.set_title("updated")

        injected_stub.update_experiment.assert_called_once()
        singleton_stub.update_experiment.assert_not_called()

    def test_push_repo_state_exercises_real_artifact_path_across_branches(self) -> None:
        # 1) commit_url present, empty command, launch_script_content=None -> 1 artifact, no additional_info.
        stub = _create_stub()
        exp = _create_experiment(stub)
        with (
            mock.patch.object(
                snapshot_code,
                "push_repo_state",
                return_value=types.SimpleNamespace(commit_url="https://git.example.com/c/1"),
            ),
            mock.patch.object(snapshot_code, "find_user_command", return_value=[]),
            mock.patch.object(
                snapshot_code,
                "snapshot_launch_script",
                return_value=types.SimpleNamespace(
                    launch_script_url=None,
                    launch_script_path="launch.py",
                    launch_script_content=None,
                ),
            ),
        ):
            exp._push_repo_state()

        stub.create_artifact.assert_called_once()
        req = stub.create_artifact.call_args.args[0]
        self.assertEqual(req.artifact.url.url, "https://git.example.com/c/1")
        self.assertFalse(req.artifact.HasField("additional_info"))
        self.assertEqual(
            stub.create_artifact.call_args.kwargs["timeout"],
            experiment._DEFAULT_RPC_TIMEOUT_SECONDS,
        )

        # 2) commit_url + non-empty command + launch script content -> 2 artifacts with code blocks.
        stub.create_artifact.reset_mock()
        with (
            mock.patch.object(
                snapshot_code,
                "push_repo_state",
                return_value=types.SimpleNamespace(commit_url="https://git.example.com/c/2"),
            ),
            mock.patch.object(
                snapshot_code, "find_user_command", return_value=["python", "run.py"]
            ),
            mock.patch.object(
                snapshot_code,
                "snapshot_launch_script",
                return_value=types.SimpleNamespace(
                    launch_script_url="https://git.example.com/blob/run.py",
                    launch_script_path="run.py",
                    launch_script_content="print('hi')",
                ),
            ),
        ):
            exp._push_repo_state()

        self.assertEqual(stub.create_artifact.call_count, 2)
        first_req = stub.create_artifact.call_args_list[0].args[0]
        second_req = stub.create_artifact.call_args_list[1].args[0]
        self.assertEqual(first_req.artifact.additional_info.code_block, "python run.py")
        self.assertEqual(second_req.artifact.additional_info.code_block, "print('hi')")

        # 3) commit_url=None and launch_script_content=None -> 0 artifacts.
        stub.create_artifact.reset_mock()
        with (
            mock.patch.object(
                snapshot_code,
                "push_repo_state",
                return_value=types.SimpleNamespace(commit_url=None),
            ),
            mock.patch.object(snapshot_code, "find_user_command", return_value=[]),
            mock.patch.object(
                snapshot_code,
                "snapshot_launch_script",
                return_value=types.SimpleNamespace(
                    launch_script_url=None,
                    launch_script_path="run.py",
                    launch_script_content="",
                ),
            ),
        ):
            exp._push_repo_state()

        stub.create_artifact.assert_not_called()

    def test_print_experiment_link_handles_invalid_and_valid_ui_url_with_escaping(self) -> None:
        stub = _create_stub()
        exp = experiment.XManagerCloudExperiment(
            experiment_state_stub=stub,
            experiment_proto=experiment_pb2.Experiment(name=_EXPERIMENT_NAME, title="run\x1b[31m"),
            id_predictor=xm_id_predictor.Predictor(1),
        )
        buf = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"XMANAGER_UI_URL": "https://user:SECRET_PASS@xmc.example.com"},
                clear=True,
            ),
            mock.patch("sys.stdout", buf),
            self.assertLogs(level="WARNING") as logs,
        ):
            with exp:
                pass

        self.assertIn("Launched experiment 123", buf.getvalue())
        self.assertNotIn("\x1b", buf.getvalue())
        self.assertNotIn("XManager UI:", buf.getvalue())
        self.assertNotIn("SECRET_PASS", buf.getvalue())
        self.assertTrue(any("Skipping XManager UI link" in line for line in logs.output))
        self.assertNotIn("SECRET_PASS", "\n".join(logs.output))
        stub.update_experiment_launch_state.assert_called_once()
        self.assertEqual(
            stub.update_experiment_launch_state.call_args.args[0].launch_state,
            status_pb2.ExperimentStatus.LaunchState.COMPLETED,
        )

        # Valid XMANAGER_UI_URL prints sanitized link.
        buf_valid = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"XMANAGER_UI_URL": "https://xmc.example.com/"},
                clear=True,
            ),
            mock.patch("sys.stdout", buf_valid),
        ):
            exp._print_experiment_link()

        self.assertIn("XManager UI: https://xmc.example.com/experiments/123", buf_valid.getvalue())
        self.assertNotIn("\x1b", buf_valid.getvalue())

    def test_get_and_list_module_apis_and_id_validation(self) -> None:
        stub = _create_stub()
        stub.get_experiment.return_value = _created_experiment()
        stub.get_work_unit.return_value = work_unit_pb2.WorkUnit(name="experiments/123/workUnits/4")
        stub.list_experiments.return_value = experiment_state_service_pb2.ListExperimentsResponse(
            experiments=[_created_experiment()], next_page_token=""
        )
        stub.search_experiments.return_value = experiment_state_service_pb2.ListExperimentsResponse(
            experiments=[_created_experiment()], next_page_token="next"
        )

        with mock.patch.object(experiment_state_api, "get_experiment_state_api", return_value=stub):
            exp = experiment.get_experiment(123)
            self.assertEqual(exp.id, 123)
            wu = experiment.get_work_unit(123, 4)
            self.assertEqual(wu.work_unit_id, 4)

            bad_ids: tuple[Any, ...] = (0, -5, True, "../admin")
            for bad_id in bad_ids:
                with self.subTest(bad_id=bad_id):
                    with self.assertRaises(ValueError):
                        experiment.get_experiment(bad_id)

        exps_strong, tok_strong = experiment.list_experiments(stub, strongly_consistent=True)
        self.assertEqual([e.id for e in exps_strong], [123])
        self.assertEqual(tok_strong, "")
        exps_search, tok_search = experiment.list_experiments(stub, strongly_consistent=False)
        self.assertEqual([e.id for e in exps_search], [123])
        self.assertEqual(tok_search, "next")

        # page_size and UTF-8 surrogate validation on list APIs.
        for bad_size, exc_cls in ((-1, ValueError), (2**31, ValueError), (True, TypeError)):
            with self.subTest(bad_size=bad_size):
                with self.assertRaises(exc_cls):
                    experiment.list_experiments(stub, page_size=bad_size)
                with self.assertRaises(exc_cls):
                    exp.list_status_messages(page_size=bad_size)
        with self.assertRaisesRegex(ValueError, "valid UTF-8"):
            experiment.list_experiments(stub, filter_query="\ud800")
        with self.assertRaisesRegex(ValueError, "valid UTF-8"):
            exp.list_status_messages(page_token="\ud800")

    def test_get_current_experiment_and_work_unit_errors_and_happy_path(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "No current experiment found"):
            experiment.get_current_experiment()
        with self.assertRaisesRegex(RuntimeError, "No current work unit found"):
            experiment.get_current_work_unit()

        token_exp = xm.core._current_experiment.set("not-an-experiment")
        try:
            with self.assertRaisesRegex(RuntimeError, "not an XManagerCloudExperiment"):
                experiment.get_current_experiment()
        finally:
            xm.core._current_experiment.reset(token_exp)

        token_wu = xm.core._current_experiment_unit.set("not-a-wu")
        try:
            with self.assertRaisesRegex(RuntimeError, "not an XManagerCloudWorkUnit"):
                experiment.get_current_work_unit()
        finally:
            xm.core._current_experiment_unit.reset(token_wu)

        stub = _create_stub()
        stub.get_experiment.return_value = _created_experiment()
        stub.get_work_unit.return_value = work_unit_pb2.WorkUnit(name="experiments/123/workUnits/1")
        exp = _create_experiment(stub)
        wu = _create_work_unit(stub, experiment.WorkUnitSettings())
        t1 = xm.core._current_experiment.set(exp)
        t2 = xm.core._current_experiment_unit.set(wu)
        try:
            with mock.patch.object(
                experiment_state_api, "get_experiment_state_api", return_value=stub
            ):
                self.assertEqual(experiment.get_current_experiment().id, 123)
                self.assertEqual(experiment.get_current_work_unit().work_unit_id, 1)
        finally:
            xm.core._current_experiment.reset(t1)
            xm.core._current_experiment_unit.reset(t2)

    def test_parse_resource_and_operation_names_reject_malformed_inputs(self) -> None:
        huge_digits = "9" * 5000
        for bad_exp in (
            "",
            "experiments/0",
            "experiments/-1",
            "experiments/1_0",
            "other/1",
            f"experiments/{huge_digits}",
            f"experiments/{(1 << 63)}",
        ):
            with self.subTest(bad_exp=bad_exp):
                with self.assertRaisesRegex(ValueError, "Invalid experiment"):
                    experiment._parse_experiment_id(bad_exp)

        for bad_wu in (
            "",
            "experiments/1/workUnits/0",
            f"experiments/{(1 << 63)}/workUnits/1",
            f"experiments/1/workUnits/{(1 << 63)}",
            "experiments/1/jobs/2",
        ):
            with self.subTest(bad_wu=bad_wu):
                with self.assertRaises(ValueError):
                    experiment._parse_work_unit_id(bad_wu)

        for bad_op in (
            "",
            "operations/1",
            "experiments/1/workUnits/2/operations_fake/3",
            f"experiments/{(1 << 63)}/workUnits/2/operations/op",
            "experiments/1/workUnits/2/operations/op\x1b",
            "experiments/1/workUnits/2/operations/op\x00",
        ):
            with self.subTest(bad_op=bad_op):
                with self.assertRaises(ValueError):
                    experiment._parse_work_unit_name_from_operation(
                        operations_pb2.Operation(name=bad_op)
                    )

    def test_create_dashboard_explicit_work_unit_id_charts_and_validation(self) -> None:
        stub = _create_stub()
        exp = _create_experiment(stub)
        with (
            mock.patch.object(experiment.dashboard, "create_plot", return_value="plot"),
            mock.patch.object(
                experiment.dashboard, "create_chart", return_value="chart"
            ) as m_chart,
            mock.patch.object(
                experiment.dashboard, "create_dashboard", return_value="dash"
            ) as m_dash,
        ):
            exp.create_dashboard("custom", work_unit_id=7)
            self.assertEqual(m_chart.call_args.kwargs["wid"], 7)

            m_chart.reset_mock()
            exp.create_dashboard("explicit", charts=["my-chart"])
            m_chart.assert_not_called()
            self.assertEqual(m_dash.call_args.kwargs["charts"], ["my-chart"])

            bad_wids: tuple[Any, ...] = (0, -1, True)
            for bad_wid in bad_wids:
                with self.subTest(bad_wid=bad_wid):
                    with self.assertRaises(ValueError):
                        exp.create_dashboard("bad", work_unit_id=bad_wid)

    def test_artifact_wrappers_forward_default_rpc_timeout(self) -> None:
        stub = _create_stub()
        exp = _create_experiment(stub)
        wu = _create_work_unit(stub, experiment.WorkUnitSettings())
        art_url = url_pb2.Url(url="https://art.example.com", display_name="art")

        exp.create_artifact(url=art_url)
        exp.list_artifacts()
        wu.create_artifact(url=art_url)
        wu.list_artifacts(strongly_consistent=True)

        self.assertEqual(stub.create_artifact.call_count, 2)
        for call in stub.create_artifact.call_args_list:
            self.assertEqual(call.kwargs["timeout"], experiment._DEFAULT_RPC_TIMEOUT_SECONDS)
        self.assertEqual(
            stub.search_artifacts.call_args.kwargs["timeout"],
            experiment._DEFAULT_RPC_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            stub.list_artifacts.call_args.kwargs["timeout"],
            experiment._DEFAULT_RPC_TIMEOUT_SECONDS,
        )

    def test_experiment_mutators_send_expected_protos_and_field_masks(self) -> None:
        stub = _create_stub()
        initial_exp = _created_experiment()
        stub.update_experiment.side_effect = _FakeUpdateExperiment(initial_exp)
        exp = experiment.XManagerCloudExperiment(
            experiment_state_stub=stub,
            experiment_proto=initial_exp,
            id_predictor=xm_id_predictor.Predictor(1),
        )

        exp.set_title("new-title")
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["title"])
        self.assertEqual(req.experiment.title, "new-title")
        self.assertEqual(exp.title, "new-title")

        exp.set_priority(priority_pb2.Priority.HIGH)
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["priority"])
        self.assertEqual(req.experiment.priority, priority_pb2.Priority.HIGH)
        self.assertEqual(exp.priority, priority_pb2.Priority.HIGH)

        exp.set_notes("experiment notes")
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["notes"])
        self.assertEqual(req.experiment.notes, "experiment notes")

        acls = xid_messages_pb2.XidAcls(
            owners=[xid_messages_pb2.XidAcls.Role(user="alice@example.com")]
        )
        exp.set_acls(acls)
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["acls"])
        self.assertEqual([r.user for r in req.experiment.acls.owners], ["alice@example.com"])

    def test_experiment_tag_url_and_work_unit_mutators_send_field_masks(self) -> None:
        stub = _create_stub()
        initial_exp = _created_experiment()
        stub.update_experiment.side_effect = _FakeUpdateExperiment(initial_exp)
        exp = experiment.XManagerCloudExperiment(
            experiment_state_stub=stub,
            experiment_proto=initial_exp,
            id_predictor=xm_id_predictor.Predictor(1),
        )

        exp.add_tags(["extra"])
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["tags"])
        self.assertEqual(sorted(req.experiment.tags), ["extra", "initial"])

        exp.remove_tags(["initial"])
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["tags"])
        self.assertEqual(list(req.experiment.tags), ["extra"])

        exp.set_tags(["replaced"])
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["tags"])
        self.assertEqual(list(req.experiment.tags), ["replaced"])

        exp.add_urls([_URL_B])
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["urls"])
        self.assertEqual(list(req.experiment.urls), [_URL_A, _URL_B])

        exp.remove_urls([_URL_A])
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["urls"])
        self.assertEqual(list(req.experiment.urls), [_URL_B])

        exp.set_urls([_URL_C])
        req = stub.update_experiment.call_args.args[0]
        self.assertEqual(list(req.update_mask.paths), ["urls"])
        self.assertEqual(list(req.experiment.urls), [_URL_C])

        wu = _create_work_unit(stub, experiment.WorkUnitSettings(tags=["t0"], urls=[_URL_A]))
        wu.set_priority(priority_pb2.Priority.LOW)
        wu_req = stub.update_work_unit.call_args.args[0]
        self.assertEqual(list(wu_req.update_mask.paths), ["priority"])
        self.assertEqual(wu_req.work_unit.priority, priority_pb2.Priority.LOW)

        wu.set_notes("wu notes")
        wu_req = stub.update_work_unit.call_args.args[0]
        self.assertEqual(list(wu_req.update_mask.paths), ["notes"])
        self.assertEqual(wu_req.work_unit.notes, "wu notes")

        wu.set_tags(["t1", "t2"])
        wu_req = stub.update_work_unit.call_args.args[0]
        self.assertEqual(list(wu_req.update_mask.paths), ["tags"])
        self.assertEqual(list(wu_req.work_unit.tags), ["t1", "t2"])

        wu.set_urls([_URL_B])
        wu_req = stub.update_work_unit.call_args.args[0]
        self.assertEqual(list(wu_req.update_mask.paths), ["urls"])
        self.assertEqual(list(wu_req.work_unit.urls), [_URL_B])

    def test_list_status_messages_supports_strongly_consistent(self) -> None:
        stub = _create_stub()
        msg = status_message_pb2.StatusMessage(
            name="experiments/1/workUnits/1/statusMessages/1",
            content=structured_message_pb2.StructuredMessage(user_facing_text="ok"),
        )
        stub.list_status_messages.return_value = (
            experiment_state_service_pb2.ListStatusMessagesResponse(
                status_messages=[msg], next_page_token=""
            )
        )
        wu = _create_work_unit(stub, experiment.WorkUnitSettings())
        msgs, token = wu.list_status_messages(strongly_consistent=True)
        self.assertEqual(list(msgs), [msg])
        self.assertEqual(token, "")

    def test_list_dashboards_forwards_filter_query_without_materializing(self) -> None:
        stub = _create_stub()
        with (
            mock.patch.object(experiment_state_api, "get_experiment_state_api", return_value=stub),
            mock.patch.object(
                experiment.dashboard, "list_dashboards", return_value=["d1"]
            ) as mock_list,
        ):
            exp = xm_cloud.create_experiment("title")
            result = exp.list_dashboards(filter_query='title="foo"')

        self.assertEqual(result, ["d1"])
        mock_list.assert_called_once_with(filter_query='title="foo"')
        stub.create_experiment.assert_not_called()


def _study_experiment_proto(
    *,
    active_state: status_pb2.ExperimentStatus.ActiveState = (status_pb2.ExperimentStatus.INACTIVE),
    launch_state: status_pb2.ExperimentStatus.LaunchState = (status_pb2.ExperimentStatus.COMPLETED),
    study_finalization_pending: bool = False,
    study_result: study_pb2.StudyResult | None = None,
    parameters: list[study_pb2.ParameterSpec] | None = None,
) -> experiment_pb2.Experiment:
    """Builds a STUDY Experiment proto for study_result tests."""
    kwargs: dict[str, Any] = {
        "name": _EXPERIMENT_NAME,
        "experiment_type": experiment_pb2.Experiment.STUDY,
        "status": status_pb2.ExperimentStatus(
            active_state=active_state,
            launch_state=launch_state,
            study_finalization_pending=study_finalization_pending,
        ),
    }
    if parameters is not None:
        kwargs["study_config"] = study_pb2.StudyConfig(parameters=parameters)
    if study_result is not None:
        kwargs["study_result"] = study_result
    return experiment_pb2.Experiment(**kwargs)


class StudyResultTest(_IsolatedEnvTestCase):
    """Unit tests for XManagerCloudExperiment.study_result."""

    def test_non_study_experiment_returns_none_without_fetching_work_unit(self) -> None:
        for exp_type in (
            experiment_pb2.Experiment.STANDARD,
            experiment_pb2.Experiment.EXPERIMENT_TYPE_UNSPECIFIED,
        ):
            with self.subTest(experiment_type=exp_type):
                stub = _create_stub()
                stub.get_experiment.return_value = experiment_pb2.Experiment(
                    name=_EXPERIMENT_NAME,
                    experiment_type=exp_type,
                    status=status_pb2.ExperimentStatus(
                        active_state=status_pb2.ExperimentStatus.INACTIVE,
                        launch_state=status_pb2.ExperimentStatus.COMPLETED,
                    ),
                )
                exp = _create_experiment(stub)

                self.assertIsNone(exp.study_result)
                stub.get_experiment.assert_called_once_with(
                    experiment_state_service_pb2.GetExperimentRequest(name=_EXPERIMENT_NAME),
                    timeout=experiment._DEFAULT_RPC_TIMEOUT_SECONDS,
                )
                stub.get_work_unit.assert_not_called()

    def test_pending_states_return_pending_without_fetching_work_unit(self) -> None:
        cases = (
            (
                "active_launching",
                status_pb2.ExperimentStatus.ACTIVE,
                status_pb2.ExperimentStatus.LAUNCHING,
                False,
            ),
            (
                "active_completed_pending_finalization",
                status_pb2.ExperimentStatus.ACTIVE,
                status_pb2.ExperimentStatus.COMPLETED,
                True,
            ),
            (
                "inactive_finalization_pending",
                status_pb2.ExperimentStatus.INACTIVE,
                status_pb2.ExperimentStatus.COMPLETED,
                True,
            ),
            (
                "inactive_launching",
                status_pb2.ExperimentStatus.INACTIVE,
                status_pb2.ExperimentStatus.LAUNCHING,
                False,
            ),
        )
        for label, active_state, launch_state, pending in cases:
            with self.subTest(case=label):
                stub = _create_stub()
                stub.get_experiment.return_value = _study_experiment_proto(
                    active_state=active_state,
                    launch_state=launch_state,
                    study_finalization_pending=pending,
                )
                exp = _create_experiment(stub)

                result = exp.study_result
                self.assertEqual(
                    result,
                    experiment.StudyResult(status=experiment.StudyResultStatus.PENDING),
                )
                assert result is not None
                self.assertIsNone(result.best_trial)
                stub.get_work_unit.assert_not_called()

    def test_no_eligible_trial_returns_outcome_without_fetching_work_unit(self) -> None:
        stub = _create_stub()
        stub.get_experiment.return_value = _study_experiment_proto(
            study_result=study_pb2.StudyResult(
                outcome=study_pb2.StudyResult.NO_ELIGIBLE_TRIAL,
            ),
        )
        exp = _create_experiment(stub)

        result = exp.study_result
        self.assertEqual(
            result,
            experiment.StudyResult(status=experiment.StudyResultStatus.NO_ELIGIBLE_TRIAL),
        )
        assert result is not None
        self.assertIsNone(result.best_trial)
        stub.get_work_unit.assert_not_called()

    def test_not_recorded_states_return_not_recorded_without_fetching_work_unit(self) -> None:
        cases = (
            (
                "finalized_without_study_result",
                status_pb2.ExperimentStatus.COMPLETED,
                None,
            ),
            (
                "failed_study",
                status_pb2.ExperimentStatus.FAILED,
                None,
            ),
            (
                "unspecified_outcome",
                status_pb2.ExperimentStatus.COMPLETED,
                study_pb2.StudyResult(outcome=study_pb2.StudyResult.OUTCOME_UNSPECIFIED),
            ),
        )
        for label, launch_state, proto_result in cases:
            with self.subTest(case=label):
                stub = _create_stub()
                stub.get_experiment.return_value = _study_experiment_proto(
                    launch_state=launch_state,
                    study_result=proto_result,
                )
                exp = _create_experiment(stub)

                result = exp.study_result
                self.assertEqual(
                    result,
                    experiment.StudyResult(status=experiment.StudyResultStatus.NOT_RECORDED),
                )
                assert result is not None
                self.assertIsNone(result.best_trial)
                stub.get_work_unit.assert_not_called()

    def test_best_trial_found_fetches_work_unit_and_restores_parameter_types(self) -> None:
        stub = _create_stub()
        specs = [
            study_pb2.ParameterSpec(
                parameter_id="epochs",
                integer_value_spec=study_pb2.IntegerValueSpec(min_value=1, max_value=100),
            ),
            study_pb2.ParameterSpec(
                parameter_id="warmup",
                integer_value_spec=study_pb2.IntegerValueSpec(min_value=0, max_value=10),
            ),
            study_pb2.ParameterSpec(
                parameter_id="batch_size",
                discrete_value_spec=study_pb2.DiscreteValueSpec(values=[16.0, 32.0, 64.0]),
            ),
            study_pb2.ParameterSpec(
                parameter_id="alpha",
                discrete_value_spec=study_pb2.DiscreteValueSpec(values=[0.5, 1.0, 2.0]),
            ),
            study_pb2.ParameterSpec(
                parameter_id="lr",
                double_value_spec=study_pb2.DoubleValueSpec(min_value=1e-4, max_value=1.0),
            ),
            study_pb2.ParameterSpec(
                parameter_id="weight_scale",
                double_value_spec=study_pb2.DoubleValueSpec(min_value=0.0, max_value=2.0),
            ),
            study_pb2.ParameterSpec(
                parameter_id="dropout",
                double_value_spec=study_pb2.DoubleValueSpec(min_value=0.0, max_value=0.5),
            ),
            study_pb2.ParameterSpec(
                parameter_id="optimizer",
                categorical_value_spec=study_pb2.CategoricalValueSpec(values=["adam", "sgd"]),
            ),
        ]
        stub.get_experiment.return_value = _study_experiment_proto(
            parameters=specs,
            study_result=study_pb2.StudyResult(
                outcome=study_pb2.StudyResult.BEST_TRIAL_FOUND,
                best_trial=study_pb2.StudyResult.BestTrial(
                    work_unit="experiments/123/workUnits/7",
                    trial_id="trial-7",
                    objective_value=0.94,
                    step=20,
                ),
            ),
        )
        wu_params = struct_pb2.Struct()
        wu_params.update(
            {
                "epochs": 16,
                "warmup": 0,
                "batch_size": 32,
                "alpha": 1.0,
                "lr": 0.001,
                "weight_scale": 1.0,
                "dropout": 0.0,
                "optimizer": "adam",
            }
        )
        stub.get_work_unit.return_value = work_unit_pb2.WorkUnit(
            name="experiments/123/workUnits/7",
            trial_id="trial-7",
            parameters=wu_params,
        )
        exp = _create_experiment(stub)

        result = exp.study_result
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.status, experiment.StudyResultStatus.BEST_TRIAL_FOUND)
        best = result.best_trial
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.work_unit_id, 7)
        self.assertEqual(best.trial_id, "trial-7")
        self.assertIs(type(best.trial_id), str)
        self.assertEqual(best.objective_value, 0.94)
        self.assertEqual(best.step, 20)

        expected_typed: list[tuple[str, Any, type[Any]]] = [
            ("epochs", 16, int),
            ("warmup", 0, int),
            ("batch_size", 32, int),
            ("alpha", 1.0, float),
            ("lr", 0.001, float),
            ("weight_scale", 1.0, float),
            ("dropout", 0.0, float),
            ("optimizer", "adam", str),
        ]
        for key, expected_val, expected_type in expected_typed:
            with self.subTest(param=key):
                self.assertEqual(best.parameters[key], expected_val)
                self.assertIs(type(best.parameters[key]), expected_type)

        self.assertIsInstance(best.parameters, types.MappingProxyType)
        params_view: Any = best.parameters
        with self.assertRaises(TypeError):
            params_view["epochs"] = 99

        stub.get_work_unit.assert_called_once_with(
            experiment_state_service_pb2.GetWorkUnitRequest(name="experiments/123/workUnits/7"),
            timeout=experiment._DEFAULT_RPC_TIMEOUT_SECONDS,
        )

    def test_best_trial_preserves_zero_objective_value_and_step_zero(self) -> None:
        stub = _create_stub()
        stub.get_experiment.return_value = _study_experiment_proto(
            study_result=study_pb2.StudyResult(
                outcome=study_pb2.StudyResult.BEST_TRIAL_FOUND,
                best_trial=study_pb2.StudyResult.BestTrial(
                    work_unit="experiments/123/workUnits/1",
                    trial_id="1",
                    objective_value=0.0,
                    step=0,
                ),
            ),
        )
        stub.get_work_unit.return_value = work_unit_pb2.WorkUnit(
            name="experiments/123/workUnits/1",
            trial_id="1",
        )
        exp = _create_experiment(stub)

        result = exp.study_result
        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result.status, experiment.StudyResultStatus.BEST_TRIAL_FOUND)
        best = result.best_trial
        self.assertIsNotNone(best)
        assert best is not None
        self.assertEqual(best.objective_value, 0.0)
        self.assertIs(type(best.objective_value), float)
        self.assertEqual(best.step, 0)
        self.assertIs(type(best.step), int)
        self.assertEqual(best.parameters, {})

    def test_study_result_rereads_experiment_from_ess_on_every_access(self) -> None:
        stub = _create_stub()
        stub.get_experiment.side_effect = [
            _study_experiment_proto(
                active_state=status_pb2.ExperimentStatus.ACTIVE,
                launch_state=status_pb2.ExperimentStatus.LAUNCHING,
            ),
            _study_experiment_proto(
                study_result=study_pb2.StudyResult(
                    outcome=study_pb2.StudyResult.NO_ELIGIBLE_TRIAL,
                ),
            ),
        ]
        exp = _create_experiment(stub)

        first = exp.study_result
        second = exp.study_result

        self.assertEqual(
            first,
            experiment.StudyResult(status=experiment.StudyResultStatus.PENDING),
        )
        self.assertEqual(
            second,
            experiment.StudyResult(status=experiment.StudyResultStatus.NO_ELIGIBLE_TRIAL),
        )
        self.assertEqual(stub.get_experiment.call_count, 2)
        self.assertEqual(exp.status.active_state, status_pb2.ExperimentStatus.INACTIVE)

    def test_malformed_study_result_raises_value_error(self) -> None:
        cases = (
            (
                "missing_best_trial",
                study_pb2.StudyResult(outcome=study_pb2.StudyResult.BEST_TRIAL_FOUND),
                "missing best_trial",
            ),
            (
                "invalid_work_unit_name",
                study_pb2.StudyResult(
                    outcome=study_pb2.StudyResult.BEST_TRIAL_FOUND,
                    best_trial=study_pb2.StudyResult.BestTrial(work_unit="bad/name"),
                ),
                "Invalid best_trial.work_unit",
            ),
            (
                "cross_experiment_work_unit",
                study_pb2.StudyResult(
                    outcome=study_pb2.StudyResult.BEST_TRIAL_FOUND,
                    best_trial=study_pb2.StudyResult.BestTrial(
                        work_unit="experiments/999/workUnits/1"
                    ),
                ),
                "does not belong to experiments/123",
            ),
            (
                "unsupported_outcome",
                study_pb2.StudyResult(outcome=99),
                "Unsupported StudyResult outcome",
            ),
        )
        for label, proto_result, pattern in cases:
            with self.subTest(case=label):
                stub = _create_stub()
                stub.get_experiment.return_value = _study_experiment_proto(
                    study_result=proto_result,
                )
                exp = _create_experiment(stub)

                with self.assertRaisesRegex(ValueError, pattern):
                    _ = exp.study_result
                stub.get_work_unit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
