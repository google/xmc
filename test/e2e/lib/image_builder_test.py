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

"""Unit tests for ImageBuilder."""

import subprocess
import unittest
from pathlib import Path
from unittest.mock import mock_open, patch

from test.e2e.lib.config import E2EConfig
from test.e2e.lib.image_builder import (
    ImageBuilder,
    build_and_load_service_images,
    resolve_bazel_bin,
    resolve_service_spec,
    resolve_service_specs,
    resolve_tarball_path,
)


class TestImageBuilder(unittest.TestCase):
    """Tests for ImageBuilder."""

    def setUp(self) -> None:
        self.cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
        )

    def test_build_all_with_skip_build(self) -> None:
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            skip_build=True,
        )
        builder = ImageBuilder(cfg)
        images = builder.build_all()
        self.assertEqual(len(images), 10)
        self.assertIn("experiment_state_server_image:latest", images)
        self.assertIn("health_service_image:latest", images)
        self.assertIn("dashboard_service_image:latest", images)
        self.assertIn("rod_data_provider_image:latest", images)
        self.assertIn("xmc_bridge_image:latest", images)
        self.assertIn("postgres_migrator_image:latest", images)
        self.assertNotIn("study_controller_image:latest", images)
        self.assertNotIn("xmc-vizier:0.1.24", images)

    def test_build_all_with_skip_build_and_include_hpo(self) -> None:
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            skip_build=True,
        )
        builder = ImageBuilder(cfg, include_hpo=True)
        images = builder.build_all()
        self.assertEqual(len(images), 12)
        self.assertIn("health_service_image:latest", images)
        self.assertIn("dashboard_service_image:latest", images)
        self.assertIn("rod_data_provider_image:latest", images)
        self.assertIn("study_controller_image:latest", images)
        self.assertIn("xmc-vizier:0.1.24", images)

    def test_build_all_with_skip_build_and_include_hpo_bayesian(self) -> None:
        cfg = E2EConfig("p", "i", "c", "kind", "/ws", "/s", skip_build=True)
        images = ImageBuilder(cfg, include_hpo_bayesian=True).build_all()
        self.assertEqual(len(images), 13)
        for img in (
            "study_controller_image:latest",
            "ingestion_gateway_image:latest",
            "xmc-vizier:0.1.24",
        ):
            self.assertIn(img, images)

    @patch.object(Path, "is_file", return_value=True)
    @patch.object(ImageBuilder, "_maybe_precompile_ui")
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_build_all_with_include_hpo_bayesian_builds_gateway_and_trial_image(
        self, mock_run, _mock_precompile, _mock_is_file
    ) -> None:
        mock_run.return_value.stdout = "/workspace/bazel-bin"
        images = ImageBuilder(self.cfg, include_hpo_bayesian=True).build_all()
        tgt = "//cmd/ingestion_gateway:ingestion_gateway_image_tarball"
        self.assertIn(tgt, mock_run.call_args_list[0].args[0])
        tar = "/workspace/bazel-bin/cmd/ingestion_gateway/ingestion_gateway_image_tarball.tar"
        df = "/workspace/test/e2e/testdata/hpo_trial/Dockerfile"
        mock_run.assert_any_call(["docker", "load", "-i", tar])
        cmd = ["docker", "build", "-t", "xmc-hpo-trial:e2e", "-f", df, "/workspace"]
        mock_run.assert_any_call(cmd)
        self.assertIn("ingestion_gateway_image:latest", images)

    @patch.object(Path, "is_file", return_value=True)
    @patch.object(ImageBuilder, "_maybe_precompile_ui")
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_build_all_with_include_hpo_builds_study_controller_and_vizier(
        self, mock_run, mock_precompile, _mock_is_file
    ) -> None:
        mock_run.return_value.stdout = "/workspace/bazel-bin"
        builder = ImageBuilder(self.cfg, include_hpo=True)
        images = builder.build_all()

        mock_precompile.assert_called_once()
        expected_targets = [f"//{pkg}:{target}" for pkg, target, _ in ImageBuilder._SERVICES] + [
            "//cmd/study_controller:study_controller_image_tarball",
            *ImageBuilder._EXTRA_BUILD_TARGETS,
        ]
        mock_run.assert_any_call(
            ["bazel", "build", *expected_targets],
            cwd="/workspace",
        )
        mock_run.assert_any_call(
            [
                "docker",
                "load",
                "-i",
                "/workspace/bazel-bin/cmd/study_controller/study_controller_image_tarball.tar",
            ]
        )
        mock_run.assert_any_call(
            ["docker", "build", "-t", "xmc-vizier:0.1.24", "/workspace/test/e2e/testdata/vizier"]
        )
        self.assertEqual(len(images), 12)
        self.assertIn("study_controller_image:latest", images)
        self.assertIn("xmc-vizier:0.1.24", images)
        self.assertEqual(
            mock_run.call_count, 14
        )  # 1 bazel build + 1 bazel info + 11 docker load + 1 docker build

    @patch.object(Path, "is_file", return_value=True)
    @patch.object(ImageBuilder, "_maybe_precompile_ui")
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_build_all_executes_parallel_bazel_and_docker_load(
        self, mock_run, mock_precompile, _mock_is_file
    ) -> None:
        mock_run.return_value.stdout = "/workspace/bazel-bin"
        cfg = E2EConfig(
            project_id="test-proj",
            spanner_instance="test-inst",
            cluster_name="test-cluster",
            kind_bin="kind",
            workspace_root="/workspace",
            screenshots_dir="/screenshots",
            skip_build=False,
        )
        builder = ImageBuilder(cfg)
        images = builder.build_all()

        mock_precompile.assert_called_once()
        expected_targets = [
            f"//{pkg}:{target}" for pkg, target, _ in ImageBuilder._SERVICES
        ] + ImageBuilder._EXTRA_BUILD_TARGETS
        mock_run.assert_any_call(
            ["bazel", "build", *expected_targets],
            cwd="/workspace",
        )
        self.assertIn("//cmd/health_service:health_service_image_tarball", expected_targets)
        self.assertIn("//cmd/dashboard_service:dashboard_service_image_tarball", expected_targets)
        self.assertIn("//cmd/rod_data_provider:rod_data_provider_image_tarball", expected_targets)
        self.assertIn("//test/e2e/manifests:jobset_manifests", expected_targets)
        self.assertIn("//test/e2e/manifests:kueue_manifests", expected_targets)
        for svc in ("health_service", "dashboard_service", "rod_data_provider"):
            mock_run.assert_any_call(
                ["docker", "load", "-i", f"/workspace/bazel-bin/cmd/{svc}/{svc}_image_tarball.tar"]
            )
        self.assertEqual(len(images), 10)
        self.assertEqual(mock_run.call_count, 12)  # 1 bazel build + 1 bazel info + 10 docker load

    @patch("shutil.which", return_value="/usr/bin/node")
    @patch("os.path.isfile", return_value=False)
    @patch("os.makedirs")
    @patch("builtins.open", new_callable=mock_open)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_invokes_npm_when_node_present(
        self, mock_run, mock_file, mock_makedirs, mock_isfile, mock_which
    ):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_run.assert_any_call(
            ["npm", "ci", "--legacy-peer-deps"],
            cwd="/workspace/cmd/ui",
        )
        mock_run.assert_any_call(
            ["npx", "ng", "build", "--configuration", "production"],
            cwd="/workspace/cmd/ui",
        )
        mock_makedirs.assert_called_once_with("/workspace/cmd/ui/node_modules", exist_ok=True)
        mock_file.assert_called_once_with(
            "/workspace/cmd/ui/node_modules/.install-success", "w", encoding="utf-8"
        )
        mock_file().write.assert_called_once_with("ok")

    @patch("shutil.which", return_value="/usr/bin/node")
    @patch("os.path.isfile", return_value=True)
    @patch.object(ImageBuilder, "_is_ui_dist_stale", return_value=False)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_skips_when_dist_is_not_stale(
        self, mock_run, mock_stale, mock_isfile, mock_which
    ):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_run.assert_not_called()

    @patch("shutil.which", return_value="/usr/bin/node")
    @patch("os.path.isfile", return_value=True)
    @patch("os.path.getmtime")
    @patch("os.makedirs")
    @patch("builtins.open", new_callable=mock_open)
    @patch.object(ImageBuilder, "_is_ui_dist_stale", return_value=True)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_reinstalls_dependencies_when_package_lock_newer(
        self, mock_run, mock_stale, mock_file, mock_makedirs, mock_mtime, mock_isfile, mock_which
    ):
        # package-lock.json mtime (200) > .install-success mtime (100) -> reinstall needed
        mock_mtime.side_effect = lambda p: (
            200
            if p.endswith("package-lock.json")
            else (100 if p.endswith(".install-success") else 50)
        )
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_run.assert_any_call(
            ["npm", "ci", "--legacy-peer-deps"],
            cwd="/workspace/cmd/ui",
        )
        mock_run.assert_any_call(
            ["npx", "ng", "build", "--configuration", "production"],
            cwd="/workspace/cmd/ui",
        )
        mock_file.assert_called_once_with(
            "/workspace/cmd/ui/node_modules/.install-success", "w", encoding="utf-8"
        )
        mock_file().write.assert_called_once_with("ok")

    @patch("shutil.which", return_value="/usr/bin/node")
    @patch("shutil.rmtree")
    @patch("os.path.isfile", return_value=False)
    @patch("test.e2e.lib.image_builder.run_cmd", side_effect=RuntimeError("npm failed"))
    def test_maybe_precompile_ui_cleans_dist_on_failure(
        self, mock_run, mock_isfile, mock_rmtree, mock_which
    ):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_rmtree.assert_called_once_with("/workspace/cmd/ui/dist")

    @patch("os.path.getmtime")
    @patch("os.walk")
    def test_is_ui_dist_stale_ignores_python_and_bazel_files(self, mock_walk, mock_mtime):
        mock_walk.return_value = [
            ("/workspace/cmd/ui", ["app"], ["BUILD.bazel", "build_ui_oci.py", "server.py"]),
            ("/workspace/cmd/ui/app", [], ["app.component.ts"]),
        ]

        # index.html mtime = 100
        # BUILD.bazel and .py files mtime = 200 (newer, but should be ignored)
        # app.component.ts mtime = 50 (older, not stale)
        def mtime_side_effect(path):
            if path.endswith("index.html"):
                return 100
            if path.endswith((".py", "BUILD.bazel")):
                return 200
            return 50

        mock_mtime.side_effect = mtime_side_effect
        builder = ImageBuilder(self.cfg)
        is_stale = builder._is_ui_dist_stale(
            "/workspace/cmd/ui", "/workspace/cmd/ui/dist/browser/index.html"
        )
        self.assertFalse(is_stale)

    @patch("os.path.realpath")
    @patch("os.path.getmtime")
    @patch("os.walk")
    def test_is_ui_dist_stale_ignores_symlinks_pointing_to_ignored_dirs(
        self, mock_walk, mock_mtime, mock_realpath
    ):
        mock_walk.return_value = [
            ("/workspace/cmd/ui", ["custom_symlink"], ["app.component.ts"]),
        ]
        mock_realpath.side_effect = lambda p: (
            "/workspace/cmd/ui/node_modules" if "custom_symlink" in p else p
        )
        mock_mtime.return_value = 50
        builder = ImageBuilder(self.cfg)
        is_stale = builder._is_ui_dist_stale(
            "/workspace/cmd/ui", "/workspace/cmd/ui/dist/browser/index.html"
        )
        self.assertFalse(is_stale)

    @patch("shutil.which", return_value=None)
    @patch("shutil.rmtree", side_effect=OSError("locked file"))
    @patch("os.path.isfile", return_value=True)
    @patch.object(ImageBuilder, "_is_ui_dist_stale", return_value=True)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_handles_rmtree_os_error_gracefully(
        self, mock_run, mock_stale, mock_isfile, mock_rmtree, mock_which
    ):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_rmtree.assert_called_once_with("/workspace/cmd/ui/dist")

    @patch("shutil.which", return_value="/usr/bin/node")
    @patch("os.path.isfile")
    @patch("os.path.getmtime")
    @patch.object(ImageBuilder, "_is_ui_dist_stale", return_value=True)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_skips_npm_ci_when_node_modules_fresh(
        self, mock_run, mock_stale, mock_mtime, mock_isfile, mock_which
    ):
        # index.html exists, package-lock exists, .install-success exists
        mock_isfile.return_value = True
        # node_modules/.install-success mtime (200) > package-lock.json mtime (100)
        mock_mtime.side_effect = lambda p: (
            200 if p.endswith(".install-success") else (100 if "package" in p else 50)
        )
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()

        mock_run.assert_called_once_with(
            ["npx", "ng", "build", "--configuration", "production"],
            cwd="/workspace/cmd/ui",
        )

    @patch("shutil.which", return_value=None)
    @patch("shutil.rmtree")
    @patch("os.path.isfile", return_value=True)
    @patch.object(ImageBuilder, "_is_ui_dist_stale", return_value=True)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_wipes_stale_dist_when_node_missing(
        self, mock_run, mock_stale, mock_isfile, mock_rmtree, mock_which
    ):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_rmtree.assert_called_once_with("/workspace/cmd/ui/dist")
        mock_run.assert_not_called()

    @patch("shutil.which", return_value=None)
    @patch("shutil.rmtree")
    @patch("os.path.isfile", return_value=True)
    @patch.object(ImageBuilder, "_is_ui_dist_stale", return_value=False)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_preserves_fresh_dist_when_node_missing(
        self, mock_run, mock_stale, mock_isfile, mock_rmtree, mock_which
    ):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_rmtree.assert_not_called()
        mock_run.assert_not_called()

    @patch("shutil.which", return_value=None)
    @patch("os.path.isfile", return_value=False)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_skips_when_node_missing(self, mock_run, mock_isfile, mock_which):
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_run.assert_not_called()

    @patch("shutil.which")
    @patch("os.path.isfile", return_value=False)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_maybe_precompile_ui_skips_when_npx_missing(self, mock_run, mock_isfile, mock_which):
        # node and npm exist, but npx is missing
        mock_which.side_effect = lambda tool: "/usr/bin/" + tool if tool != "npx" else None
        builder = ImageBuilder(self.cfg)
        builder._maybe_precompile_ui()
        mock_run.assert_not_called()


class TestImageBuilderFunctions(unittest.TestCase):
    """Tests for shared module-level OCI image builder functions."""

    def test_resolve_service_spec_mappings(self) -> None:
        self.assertEqual(
            resolve_service_spec("ui"),
            ("cmd/ui", "ui_image_tarball", "ui-image:latest"),
        )
        self.assertEqual(
            resolve_service_spec("components"),
            ("cmd/xmc_bridge", "xmc_bridge_image_tarball", "xmc_bridge_image:latest"),
        )
        self.assertEqual(
            resolve_service_spec("postgres_migrator"),
            (
                "internal/storage/postgres/migrations",
                "postgres_migrator_image_tarball",
                "postgres_migrator_image:latest",
            ),
        )
        self.assertEqual(
            resolve_service_spec("MixedCaseSvc"),
            ("cmd/MixedCaseSvc", "MixedCaseSvc_image_tarball", "mixedcasesvc_image:latest"),
        )

    def test_resolve_service_spec_invalid_raises(self) -> None:
        with self.assertRaises(ValueError):
            resolve_service_spec("../escape")
        with self.assertRaises(ValueError):
            resolve_service_spec("")

    def test_resolve_service_specs_deduplicates_preserving_order(self) -> None:
        specs = resolve_service_specs(["ui", "components", "xmc_bridge", "ui", "actuator"])
        self.assertEqual(
            specs,
            [
                ("cmd/ui", "ui_image_tarball", "ui-image:latest"),
                ("cmd/xmc_bridge", "xmc_bridge_image_tarball", "xmc_bridge_image:latest"),
                ("cmd/actuator", "actuator_image_tarball", "actuator_image:latest"),
            ],
        )

    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_resolve_bazel_bin_handles_str_bytes_and_empty(
        self, mock_run: unittest.mock.MagicMock
    ) -> None:
        mock_run.return_value = subprocess.CompletedProcess(
            args=["bazel", "info", "bazel-bin"],
            returncode=0,
            stdout="/repo/bazel-bin\n",
        )
        self.assertEqual(resolve_bazel_bin("/repo"), Path("/repo/bazel-bin"))

        mock_run.return_value = subprocess.CompletedProcess(
            args=["bazel", "info", "bazel-bin"],
            returncode=0,
            stdout=b"/repo/bazel-bin\n",
        )
        self.assertEqual(resolve_bazel_bin("/repo"), Path("/repo/bazel-bin"))

        mock_run.return_value = subprocess.CompletedProcess(
            args=["bazel", "info", "bazel-bin"],
            returncode=0,
            stdout="",
        )
        with self.assertRaises(RuntimeError):
            resolve_bazel_bin("/repo")

    def test_resolve_tarball_path_direct_fallback_and_missing(self) -> None:
        with patch.object(Path, "is_file", return_value=True):
            self.assertEqual(
                resolve_tarball_path("/fake/bazel-bin", "cmd/ui", "ui_image_tarball"),
                Path("/fake/bazel-bin/cmd/ui/ui_image_tarball.tar"),
            )

        fallback_path = Path("/repo/bazel-out/k8-opt/bin/cmd/ui/ui_image_tarball.tar")
        with (
            patch.object(Path, "is_file", return_value=False),
            patch.object(Path, "is_dir", return_value=True),
            patch.object(Path, "glob", return_value=[fallback_path]) as mock_glob,
        ):
            self.assertEqual(
                resolve_tarball_path(
                    "/fake/bazel-bin",
                    "cmd/ui",
                    "ui_image_tarball",
                    workspace_root="/repo",
                ),
                fallback_path,
            )
            mock_glob.assert_called_once_with("*/bin/cmd/ui/ui_image_tarball.tar")

        with (
            patch.object(Path, "is_file", return_value=False),
            patch.object(Path, "is_dir", return_value=False),
        ):
            with self.assertRaises(FileNotFoundError):
                resolve_tarball_path(
                    "/fake/bazel-bin",
                    "cmd/ui",
                    "ui_image_tarball",
                    workspace_root="/repo",
                )

    @patch.object(Path, "is_file", return_value=True)
    @patch("test.e2e.lib.image_builder.run_cmd")
    def test_build_and_load_service_images_parallel_and_empty(
        self, mock_run: unittest.mock.MagicMock, _mock_is_file: unittest.mock.MagicMock
    ) -> None:
        self.assertEqual(build_and_load_service_images([], "/repo"), [])
        mock_run.assert_not_called()

        mock_run.side_effect = [
            subprocess.CompletedProcess(args=["bazel", "build"], returncode=0, stdout=""),
            subprocess.CompletedProcess(
                args=["bazel", "info", "bazel-bin"],
                returncode=0,
                stdout="/repo/bazel-bin\n",
            ),
            subprocess.CompletedProcess(args=["docker", "load"], returncode=0, stdout=""),
            subprocess.CompletedProcess(args=["docker", "load"], returncode=0, stdout=""),
        ]
        specs = resolve_service_specs(["ui", "actuator"])
        tags = build_and_load_service_images(specs, "/repo", parallel_load=True)
        self.assertEqual(tags, ["ui-image:latest", "actuator_image:latest"])
        mock_run.assert_any_call(
            [
                "bazel",
                "build",
                "//cmd/ui:ui_image_tarball",
                "//cmd/actuator:actuator_image_tarball",
            ],
            cwd="/repo",
        )
        mock_run.assert_any_call(
            ["docker", "load", "-i", "/repo/bazel-bin/cmd/ui/ui_image_tarball.tar"]
        )
        mock_run.assert_any_call(
            ["docker", "load", "-i", "/repo/bazel-bin/cmd/actuator/actuator_image_tarball.tar"]
        )


if __name__ == "__main__":
    unittest.main()
