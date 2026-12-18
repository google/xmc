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

"""Unit tests for xm_cloud.executor.

Bazel has no PyPI dependencies (`attrs`, `xmanager`), so this suite runs against
the installed package in `.github/workflows/xmanager-cloud-package.yml`.
"""

from __future__ import annotations

import unittest

from xmanager import xm

from xm_cloud import executor


class JobDependencyStateTest(unittest.TestCase):
    def test_enum_values(self) -> None:
        self.assertEqual(executor.JobDependencyState.READY.value, "READY")
        self.assertEqual(executor.JobDependencyState.COMPLETED.value, "COMPLETED")


class DependencyTest(unittest.TestCase):
    def test_defaults_to_ready_state(self) -> None:
        dep = executor.Dependency(job_name="server")

        self.assertEqual(dep.job_name, "server")
        self.assertEqual(dep.state, executor.JobDependencyState.READY)

    def test_accepts_explicit_completed_state(self) -> None:
        dep = executor.Dependency(
            job_name="preprocess",
            state=executor.JobDependencyState.COMPLETED,
        )

        self.assertEqual(dep.job_name, "preprocess")
        self.assertEqual(dep.state, executor.JobDependencyState.COMPLETED)


class KubernetesJobExecutorSpecTest(unittest.TestCase):
    def test_defaults_are_none(self) -> None:
        spec = executor.KubernetesJobExecutorSpec()

        self.assertIsInstance(spec, xm.ExecutorSpec)
        self.assertIsNone(spec.container_registry)
        self.assertIsNone(spec.image_name)
        self.assertIsNone(spec.image_tag)

    def test_preserves_image_fields(self) -> None:
        spec = executor.KubernetesJobExecutorSpec(
            container_registry="us-docker.pkg.dev/proj/repo",
            image_name="trainer",
            image_tag="v1",
        )

        self.assertEqual(spec.container_registry, "us-docker.pkg.dev/proj/repo")
        self.assertEqual(spec.image_name, "trainer")
        self.assertEqual(spec.image_tag, "v1")


class KubernetesJobExecutorTest(unittest.TestCase):
    def test_defaults_and_spec_alias(self) -> None:
        first = executor.KubernetesJobExecutor()
        second = executor.KubernetesJobExecutor()

        self.assertIsInstance(first, xm.Executor)
        self.assertIsInstance(first.requirements, xm.JobRequirements)
        self.assertIsNot(first.requirements, second.requirements)
        self.assertIsNone(first.replica_retry_limit)
        self.assertIsNone(first.active_deadline_seconds)
        self.assertIsNone(first.annotations)
        self.assertIsNone(first.dependency)
        self.assertIsNone(first.service_account)
        self.assertIs(executor.KubernetesJobExecutor.Spec, executor.KubernetesJobExecutorSpec)

    def test_keyword_only_attributes_are_enforced(self) -> None:
        req = xm.JobRequirements(cpu=4, ram=8 * xm.GiB)
        dep = executor.Dependency(job_name="init", state=executor.JobDependencyState.COMPLETED)

        exec_obj = executor.KubernetesJobExecutor(
            req,
            replica_retry_limit=2,
            active_deadline_seconds=3600,
            annotations={"team": "xmc"},
            dependency=dep,
            service_account="trainer-sa",
        )

        self.assertIs(exec_obj.requirements, req)
        self.assertEqual(exec_obj.replica_retry_limit, 2)
        self.assertEqual(exec_obj.active_deadline_seconds, 3600)
        self.assertEqual(exec_obj.annotations, {"team": "xmc"})
        self.assertEqual(exec_obj.dependency, dep)
        self.assertEqual(exec_obj.service_account, "trainer-sa")

        with self.assertRaises(TypeError):
            executor.KubernetesJobExecutor(req, 2)


if __name__ == "__main__":
    unittest.main()
