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

"""Unit tests for xm_cloud.packaging.router.

Bazel has no PyPI dependencies (`xmanager`, `attrs`), so this suite runs against
the installed package in `.github/workflows/xmanager-cloud-package.yml`.
"""

from __future__ import annotations

import datetime
import types
import unittest
from unittest import mock

from xmanager import xm
from xmanager.bazel import client as bazel_client
from xmanager.xm_local import executors as local_executors

from xm_cloud import executor
from xm_cloud.packaging import router


class GetPushImageTagTest(unittest.TestCase):
    def test_returns_none_for_non_kubernetes_spec(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=local_executors.KubernetesSpec(),
        )

        self.assertIsNone(router._get_push_image_tag(packageable))

    def test_returns_none_without_container_registry(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=executor.KubernetesJobExecutorSpec(),
        )

        self.assertIsNone(router._get_push_image_tag(packageable))

    def test_uses_explicit_image_name_and_tag(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=executor.KubernetesJobExecutorSpec(
                container_registry="us-docker.pkg.dev/proj/repo",
                image_name="trainer",
                image_tag="sha-123",
            ),
        )

        self.assertEqual(
            router._get_push_image_tag(packageable),
            "us-docker.pkg.dev/proj/repo/trainer:sha-123",
        )

    def test_accepts_registry_with_valid_port(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=executor.KubernetesJobExecutorSpec(
                container_registry="localhost:5000/proj/repo/",
                image_name="trainer",
                image_tag="v1",
            ),
        )

        self.assertEqual(
            router._get_push_image_tag(packageable),
            "localhost:5000/proj/repo/trainer:v1",
        )

    def test_defaults_image_name_and_tag(self) -> None:
        fixed_now = datetime.datetime(2026, 12, 14, 9, 30, 0, tzinfo=datetime.UTC)
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=executor.KubernetesJobExecutorSpec(
                container_registry="us-docker.pkg.dev/proj/repo",
            ),
        )

        with (
            mock.patch.object(router.datetime, "datetime") as mock_dt,
            mock.patch.dict(router.os.environ, {"USER": "alice"}, clear=False),
        ):
            mock_dt.now.return_value = fixed_now
            tag = router._get_push_image_tag(packageable)

        mock_dt.now.assert_called_once_with(datetime.UTC)
        self.assertEqual(
            tag,
            f"us-docker.pkg.dev/proj/repo/{packageable.executable_spec.name}:20261214-093000-alice",
        )

    def test_sanitizes_unset_empty_and_hostile_user_env(self) -> None:
        fixed_now = datetime.datetime(2026, 12, 14, 9, 30, 0, tzinfo=datetime.UTC)
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=executor.KubernetesJobExecutorSpec(
                container_registry="us-docker.pkg.dev/proj/repo/",
                image_name="trainer",
            ),
        )
        cases = (
            (None, "us-docker.pkg.dev/proj/repo/trainer:20261214-093000"),
            ("", "us-docker.pkg.dev/proj/repo/trainer:20261214-093000"),
            ("alice:evil", "us-docker.pkg.dev/proj/repo/trainer:20261214-093000-alice-evil"),
            ("...", "us-docker.pkg.dev/proj/repo/trainer:20261214-093000"),
        )
        for user_val, expected in cases:
            with self.subTest(user_val=user_val):
                env = {} if user_val is None else {"USER": user_val}
                with (
                    mock.patch.object(router.datetime, "datetime") as mock_dt,
                    mock.patch.dict(router.os.environ, env, clear=True),
                ):
                    mock_dt.now.return_value = fixed_now
                    self.assertEqual(router._get_push_image_tag(packageable), expected)

    def test_rejects_malformed_registry_image_name_or_tag(self) -> None:
        invalid_cases = (
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="///",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="user:secret_tok@us-docker.pkg.dev/proj/repo",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="--privileged",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="https://us-docker.pkg.dev/proj/repo",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev:99999999/proj/repo",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/../other",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/repo\nX",
                    image_name="trainer",
                    image_tag="v1",
                ),
                "Invalid container_registry",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/repo",
                    image_name="trainer:bad_secret_tok",
                    image_tag="v1",
                ),
                "Invalid image_name",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/repo",
                    image_name="trainer/../other",
                    image_tag="v1",
                ),
                "Invalid image_name",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/repo",
                    image_name="trainer\x9b31m",
                    image_tag="v1",
                ),
                "Invalid image_name",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/repo",
                    image_name="trainer",
                    image_tag="v1\n",
                ),
                "Invalid image_tag",
            ),
            (
                executor.KubernetesJobExecutorSpec(
                    container_registry="us-docker.pkg.dev/proj/repo",
                    image_name="trainer",
                    image_tag="bad tag:secret_tok",
                ),
                "Invalid image_tag",
            ),
        )
        for spec, expected_prefix in invalid_cases:
            with self.subTest(spec=spec):
                packageable = xm.Packageable(
                    executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
                    executor_spec=spec,
                )
                with self.assertRaisesRegex(ValueError, expected_prefix) as ctx:
                    router._get_push_image_tag(packageable)
                self.assertNotIn("secret_tok", str(ctx.exception))

        with self.assertRaisesRegex(ValueError, "Invalid image_name"):
            router._validate_image_name("")


class ConvertToLocalExecutorSpecTest(unittest.TestCase):
    def test_leaves_other_executor_specs_untouched(self) -> None:
        original = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=local_executors.KubernetesSpec(push_image_tag="existing:1"),
        )

        converted = router._convert_to_local_executor_spec(original)

        self.assertIs(converted, original)

    def test_converts_kubernetes_job_spec_without_mutating_caller(self) -> None:
        spec = executor.KubernetesJobExecutorSpec(
            container_registry="us-docker.pkg.dev/proj/repo",
            image_name="trainer",
            image_tag="v1",
        )
        original = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=spec,
        )

        converted = router._convert_to_local_executor_spec(original)

        self.assertIsNot(converted, original)
        self.assertIs(original.executor_spec, spec)
        self.assertIsInstance(converted.executor_spec, local_executors.KubernetesSpec)
        assert isinstance(converted.executor_spec, local_executors.KubernetesSpec)
        self.assertEqual(
            converted.executor_spec.push_image_tag,
            "us-docker.pkg.dev/proj/repo/trainer:v1",
        )


class PackagingRouterTest(unittest.TestCase):
    def test_routes_supported_executable_specs_to_cloud_packaging(self) -> None:
        supported_specs: tuple[xm.ExecutableSpec, ...] = (
            xm.Container(image_path="gcr.io/proj/img:latest"),
            xm.Dockerfile(path="/tmp"),
            xm.BazelContainer(label="//app:image"),
            xm.PythonContainer(path="/tmp", entrypoint=xm.ModuleName("train")),
        )
        built_targets = {bazel_client.BazelTarget(label="//app:image", bazel_args=()): "out"}
        for exec_spec in supported_specs:
            with self.subTest(spec_type=type(exec_spec).__name__):
                packageable = xm.Packageable(
                    executable_spec=exec_spec,
                    executor_spec=executor.KubernetesJobExecutorSpec(
                        container_registry="us-docker.pkg.dev/proj/repo",
                        image_name="img",
                        image_tag="v1",
                    ),
                )
                sentinel = mock.MagicMock()
                with mock.patch.object(
                    router.cloud_packaging,
                    "package_cloud_executable",
                    return_value=sentinel,
                ) as pack_mock:
                    result = router._packaging_router(built_targets, packageable)

                self.assertIs(result, sentinel)
                pack_mock.assert_called_once()
                self.assertIs(pack_mock.call_args.args[0], built_targets)
                passed_packageable = pack_mock.call_args.args[1]
                self.assertIsInstance(
                    passed_packageable.executor_spec,
                    local_executors.KubernetesSpec,
                )
                self.assertEqual(
                    passed_packageable.executor_spec.push_image_tag,
                    "us-docker.pkg.dev/proj/repo/img:v1",
                )
                self.assertIs(pack_mock.call_args.args[2], exec_spec)

    def test_rejects_unsupported_executor_spec_without_leaking_secrets(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=local_executors.KubernetesSpec(),
            env_vars={"XMC_AUTH_TOKEN": "SUPER_SECRET_ENV"},
            args={"api_key": "SUPER_SECRET_ARG"},
        )

        with self.assertRaisesRegex(TypeError, "Unsupported executor specification") as ctx:
            router._packaging_router({}, packageable)

        self.assertNotIn("SUPER_SECRET_ENV", str(ctx.exception))
        self.assertNotIn("SUPER_SECRET_ARG", str(ctx.exception))

    def test_rejects_unsupported_executable_spec(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Binary(path="/bin/true"),
            executor_spec=executor.KubernetesJobExecutorSpec(),
        )

        with self.assertRaisesRegex(TypeError, "Unsupported packageable type"):
            router._packaging_router({}, packageable)


class PackageTest(unittest.TestCase):
    def test_packages_without_bazel_targets(self) -> None:
        packageable = xm.Packageable(
            executable_spec=xm.Container(image_path="gcr.io/proj/img:latest"),
            executor_spec=executor.KubernetesJobExecutorSpec(),
        )
        sentinel = mock.MagicMock()
        with (
            mock.patch.object(router.bazel_tools, "collect_bazel_targets", return_value=[]),
            mock.patch.object(router.bazel_tools, "local_bazel_service") as bazel_service_mock,
            mock.patch.object(
                router.cloud_packaging,
                "package_cloud_executable",
                return_value=sentinel,
            ) as pack_mock,
        ):
            results = router.package([packageable])

        self.assertEqual(results, [sentinel])
        bazel_service_mock.assert_not_called()
        self.assertEqual(pack_mock.call_args.args[0], {})

    def test_groups_and_builds_bazel_targets_by_args(self) -> None:
        target_a = bazel_client.BazelTarget(label="//a:img", bazel_args=("--opt",))
        target_b = bazel_client.BazelTarget(label="//b:img", bazel_args=("--opt",))
        target_c = bazel_client.BazelTarget(label="//c:img", bazel_args=("--dbg",))
        packageable = xm.Packageable(
            executable_spec=xm.BazelContainer(label="//a:img"),
            executor_spec=executor.KubernetesJobExecutorSpec(),
        )
        fake_service = mock.MagicMock()
        fake_service.build_targets.side_effect = [
            types.SimpleNamespace(resources=["out-a", "out-b"]),
            types.SimpleNamespace(resources=["out-c"]),
        ]
        sentinel = mock.MagicMock()

        with (
            mock.patch.object(
                router.bazel_tools,
                "collect_bazel_targets",
                return_value=[target_a, target_b, target_c],
            ),
            mock.patch.object(
                router.bazel_tools,
                "local_bazel_service",
                return_value=fake_service,
            ),
            mock.patch.object(
                router.cloud_packaging,
                "package_cloud_executable",
                return_value=sentinel,
            ) as pack_mock,
        ):
            results = router.package([packageable])

        self.assertEqual(results, [sentinel])
        self.assertEqual(
            fake_service.build_targets.call_args_list,
            [
                mock.call(labels=("//a:img", "//b:img"), bazel_args=("--opt",)),
                mock.call(labels=("//c:img",), bazel_args=("--dbg",)),
            ],
        )
        self.assertEqual(
            pack_mock.call_args.args[0],
            {target_a: "out-a", target_b: "out-b", target_c: "out-c"},
        )

    def test_raises_on_bazel_output_count_mismatch(self) -> None:
        target_a = bazel_client.BazelTarget(label="//a:img", bazel_args=("--opt",))
        target_b = bazel_client.BazelTarget(label="//b:img", bazel_args=("--opt",))
        packageable = xm.Packageable(
            executable_spec=xm.BazelContainer(label="//a:img"),
            executor_spec=executor.KubernetesJobExecutorSpec(),
        )
        fake_service = mock.MagicMock()
        fake_service.build_targets.return_value = types.SimpleNamespace(resources=["out-a"])

        with (
            mock.patch.object(
                router.bazel_tools,
                "collect_bazel_targets",
                return_value=[target_a, target_b],
            ),
            mock.patch.object(
                router.bazel_tools,
                "local_bazel_service",
                return_value=fake_service,
            ),
        ):
            with self.assertRaises(ValueError):
                router.package([packageable])


if __name__ == "__main__":
    unittest.main()
