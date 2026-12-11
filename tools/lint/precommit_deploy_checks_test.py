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

"""Unit tests for precommit_deploy_checks."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.lint import (  # noqa: E402
    precommit_deploy_checks as deploy_checks,
    precommit_gates as gates,
)


class DeployChecksTest(unittest.TestCase):
    def test_check_terraform_runs_fmt_and_skips_when_empty_or_missing(self):
        ctx_empty = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "collect_target_files", return_value=[]),
            mock.patch.object(gates, "run_mode_command") as run_empty,
        ):
            deploy_checks.check_terraform(ctx_empty)
        run_empty.assert_not_called()

        ctx_missing = gates.RunContext(mode="fix")
        with (
            mock.patch.object(gates, "collect_target_files", return_value=["deploy/main.tf"]),
            mock.patch.object(gates, "resolve_local_or_docker", return_value=None),
            mock.patch.object(gates, "run_mode_command") as run_missing,
        ):
            deploy_checks.check_terraform(ctx_missing)
        run_missing.assert_not_called()

        ctx = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "collect_target_files", return_value=["deploy/main.tf"]),
            mock.patch.object(
                gates, "resolve_local_or_docker", return_value=(["terraform"], False)
            ),
            mock.patch.object(gates, "run_mode_command") as run_mode,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform(ctx)
        run_mode.assert_called_once()
        self.assertTrue(run_mode.call_args.kwargs["ignore_fix_error"])
        self.assertEqual(
            run_mode.call_args.kwargs["check_args"], ["fmt", "-check", "deploy/main.tf"]
        )
        self.assertEqual(run_mode.call_args.kwargs["fix_args"], ["fmt", "deploy/main.tf"])
        self.assertEqual(run_mode.call_args.kwargs["cwd"], gates.REPO_ROOT)

    def test_discover_and_check_terraform_test(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            self.assertEqual(deploy_checks._discover_terraform_test_modules(root), [])
            tftest_dir = root / "deploy" / "ctk_v2" / "modules" / "foo" / "tests"
            tftest_dir.mkdir(parents=True)
            (tftest_dir / "main.tftest.hcl").write_text("", encoding="utf-8")
            self.assertEqual(
                deploy_checks._discover_terraform_test_modules(root),
                ["deploy/ctk_v2/modules/foo"],
            )

        ctx_skip = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=False),
            mock.patch.object(deploy_checks, "_discover_terraform_test_modules") as disc_mock,
        ):
            deploy_checks.check_terraform_test(ctx_skip)
        disc_mock.assert_not_called()

        ctx_no_modules = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(deploy_checks, "_discover_terraform_test_modules", return_value=[]),
            mock.patch.object(gates, "resolve_local_or_docker") as resolve_no_mod,
        ):
            deploy_checks.check_terraform_test(ctx_no_modules)
        resolve_no_mod.assert_not_called()

        module_rel = "deploy/ctk_v2/modules/artifact-registry-iam"
        ctx_missing_fix = gates.RunContext(mode="fix")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                deploy_checks, "_discover_terraform_test_modules", return_value=[module_rel]
            ),
            mock.patch.object(gates, "resolve_binary", return_value=None),
            mock.patch.object(gates.shutil, "which", return_value=None),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform_test(ctx_missing_fix)
        self.assertFalse(ctx_missing_fix.failed)

        ctx_missing_check = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                deploy_checks, "_discover_terraform_test_modules", return_value=[module_rel]
            ),
            mock.patch.object(gates, "resolve_binary", return_value=None),
            mock.patch.object(gates.shutil, "which", return_value=None),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform_test(ctx_missing_check)
        self.assertTrue(ctx_missing_check.failed)

        ctx_pass = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                deploy_checks, "_discover_terraform_test_modules", return_value=[module_rel]
            ),
            mock.patch.object(
                gates, "resolve_local_or_docker", return_value=(["/usr/bin/terraform"], False)
            ) as resolve_pass,
            mock.patch.object(deploy_checks.shutil, "copytree") as copy_pass,
            mock.patch.object(
                gates,
                "exec_cmd",
                side_effect=[
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ],
            ) as exec_pass,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform_test(ctx_pass)
        self.assertFalse(ctx_pass.failed)
        self.assertEqual(
            resolve_pass.call_args.kwargs["docker_image"], "hashicorp/terraform:1.12.2"
        )
        copy_pass.assert_called_once()
        src_arg, dst_arg = copy_pass.call_args.args
        self.assertEqual(src_arg, gates.REPO_ROOT / module_rel)
        self.assertFalse(Path(dst_arg).is_relative_to(gates.REPO_ROOT))
        self.assertEqual(exec_pass.call_count, 2)
        for call in exec_pass.call_args_list:
            chdir_args = [a for a in call.args[0] if a.startswith("-chdir=")]
            self.assertEqual(chdir_args, [f"-chdir={dst_arg}"])

        ctx_init_fail = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                deploy_checks, "_discover_terraform_test_modules", return_value=[module_rel]
            ),
            mock.patch.object(
                gates, "resolve_local_or_docker", return_value=(["/usr/bin/terraform"], False)
            ),
            mock.patch.object(deploy_checks.shutil, "copytree"),
            mock.patch.object(
                gates,
                "exec_cmd",
                return_value=subprocess.CompletedProcess([], 1, "", ""),
            ) as exec_init_fail,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform_test(ctx_init_fail)
        self.assertTrue(ctx_init_fail.failed)
        exec_init_fail.assert_called_once()

    def test_check_terraform_test_docker_fallback(self):
        module_rel = "deploy/ctk_v2/modules/artifact-registry-iam"
        ctx_docker_fail = gates.RunContext(mode="check")
        docker_base = gates.docker_prefix("hashicorp/terraform:1.12.2", "/workspace")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                deploy_checks, "_discover_terraform_test_modules", return_value=[module_rel]
            ),
            mock.patch.object(gates, "resolve_local_or_docker", return_value=(docker_base, True)),
            mock.patch.object(deploy_checks.shutil, "copytree") as copy_docker,
            mock.patch.object(
                gates,
                "exec_cmd",
                side_effect=[
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 1, "", ""),
                ],
            ) as exec_docker,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform_test(ctx_docker_fail)
        self.assertTrue(ctx_docker_fail.failed)
        docker_dst = copy_docker.call_args.args[1]
        self.assertEqual(exec_docker.call_count, 2)
        for call in exec_docker.call_args_list:
            self.assertIn(f"{docker_dst}:{docker_dst}", call.args[0])
            self.assertIn(f"-chdir={docker_dst}", call.args[0])
            self.assertNotIn(f"{gates.REPO_ROOT}:/workspace", call.args[0])

        ctx_docker_custom = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                deploy_checks, "_discover_terraform_test_modules", return_value=[module_rel]
            ),
            mock.patch.object(
                gates,
                "resolve_local_or_docker",
                return_value=(["docker", "run", "hashicorp/terraform:1.12.2"], True),
            ),
            mock.patch.object(deploy_checks.shutil, "copytree") as copy_custom,
            mock.patch.object(
                gates,
                "exec_cmd",
                side_effect=[
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ],
            ) as exec_custom,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_terraform_test(ctx_docker_custom)
        self.assertFalse(ctx_docker_custom.failed)
        custom_dst = copy_custom.call_args.args[1]
        self.assertIn(f"{custom_dst}:{custom_dst}", exec_custom.call_args_list[0].args[0])

    def test_check_tflint_local_docker_and_skip_paths(self):
        ctx_skip = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=False),
            mock.patch.object(gates, "resolve_local_or_docker") as resolve_mock,
        ):
            deploy_checks.check_tflint(ctx_skip)
        resolve_mock.assert_not_called()

        ctx_missing = gates.RunContext(mode="fix")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(gates, "resolve_local_or_docker", return_value=None),
            mock.patch.object(gates, "exec_cmd") as exec_missing,
        ):
            deploy_checks.check_tflint(ctx_missing)
        exec_missing.assert_not_called()

        ctx_local = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(gates, "resolve_local_or_docker", return_value=(["tflint"], False)),
            mock.patch.object(
                gates,
                "exec_cmd",
                side_effect=[
                    subprocess.CompletedProcess([], 0, "", ""),  # --init
                    subprocess.CompletedProcess([], 0, "", ""),  # --recursive
                ],
            ) as exec_mock,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_tflint(ctx_local)
        self.assertFalse(ctx_local.failed)
        self.assertEqual(exec_mock.call_count, 2)
        self.assertEqual(exec_mock.call_args_list[1].args[0], ["tflint", "--recursive"])
        self.assertTrue(
            all(call.kwargs["cwd"] == gates.REPO_ROOT for call in exec_mock.call_args_list)
        )

        ctx_docker = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(
                gates, "resolve_local_or_docker", return_value=(["docker", "run", "tflint"], True)
            ),
            mock.patch.object(
                gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 1, "", "")
            ) as docker_exec,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_tflint(ctx_docker)
        self.assertTrue(ctx_docker.failed)
        self.assertEqual(
            docker_exec.call_args.args[0][-1], "tflint --init >/dev/null && tflint --recursive"
        )

    def test_check_helm_lint_pythonpath_and_failures(self):
        ctx_skip = gates.RunContext(mode="fix")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=False) as scope_mock,
            mock.patch.object(gates, "exec_cmd") as skip_exec,
        ):
            deploy_checks.check_helm(ctx_skip)
        skip_exec.assert_not_called()
        fix_pattern = scope_mock.call_args.kwargs["fix_pattern"]
        self.assertRegex("deploy/ctk_v2/xmc-deployment-template.yaml", fix_pattern)
        self.assertNotRegex("deploy/ctk_v2/modules/artifact-registry-iam/main.tf", fix_pattern)

        test_helm_dir = str(gates.REPO_ROOT / "test" / "helm")
        ctx_helm = gates.RunContext(mode="fix")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(gates, "staged_paths_match", return_value=False),
            mock.patch.dict(os.environ, {"PYTHONPATH": "existing/path"}, clear=False),
            mock.patch.object(
                gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 1, "", "")
            ) as exec_mock,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_helm(ctx_helm)
        self.assertTrue(ctx_helm.failed)
        exec_mock.assert_called_once()
        self.assertEqual(exec_mock.call_args.kwargs["cwd"], gates.REPO_ROOT)
        self.assertEqual(
            exec_mock.call_args.kwargs["env"]["PYTHONPATH"],
            f"{test_helm_dir}{os.pathsep}existing/path",
        )

        ctx_fix_no_helm = gates.RunContext(mode="fix")
        env_without_py = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(gates, "staged_paths_match", return_value=True),
            mock.patch.object(deploy_checks.shutil, "which", return_value=None),
            mock.patch.dict(os.environ, env_without_py, clear=True),
            mock.patch.object(
                gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
            ) as unset_exec,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_helm(ctx_fix_no_helm)
        self.assertFalse(ctx_fix_no_helm.failed)
        self.assertEqual(unset_exec.call_args.kwargs["env"]["PYTHONPATH"], test_helm_dir)

        ctx_check_lint_fail = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(deploy_checks.shutil, "which", return_value="/usr/bin/helm"),
            mock.patch.object(
                gates,
                "exec_cmd",
                side_effect=[
                    subprocess.CompletedProcess([], 1, "", ""),
                    subprocess.CompletedProcess([], 0, "", ""),
                ],
            ) as check_exec,
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_helm(ctx_check_lint_fail)
        self.assertTrue(ctx_check_lint_fail.failed)
        self.assertEqual(check_exec.call_count, 2)
        self.assertEqual(
            check_exec.call_args_list[0].args[0], ["/usr/bin/helm", "lint", "deploy/helm"]
        )

        ctx_no_helm = gates.RunContext(mode="check")
        with (
            mock.patch.object(gates, "should_run_scope", return_value=True),
            mock.patch.object(deploy_checks.shutil, "which", return_value=None),
            mock.patch.object(
                gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
            ),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            deploy_checks.check_helm(ctx_no_helm)
        self.assertTrue(ctx_no_helm.failed)

    def test_check_helm_scope_includes_hpo_chart(self):
        with mock.patch.object(gates, "should_run_scope", return_value=False) as scope_mock:
            deploy_checks.check_helm(gates.RunContext(mode="fix"))
        kwargs = scope_mock.call_args.kwargs
        self.assertIn("deploy/profiles/stable-2026b/components/hpo", kwargs["roots"])
        for path in (
            "deploy/helm/values.yaml",
            "deploy/profiles/stable-2026b/components/hpo/templates/serviceaccount.yaml",
            "deploy/ctk_v2/xmanager-cloud.yaml",
            "test/helm/workload_identity_binding_test.py",
        ):
            self.assertRegex(path, kwargs["fix_pattern"])
        for path in (
            "deploy/profiles/stable-2026b/components/ess/values.yaml",
            "deploy/ctk_v2/verify_xmc.py",
        ):
            self.assertNotRegex(path, kwargs["fix_pattern"])

    def test_should_run_security_fix_mode_matches_deploy_dockerfiles_and_trivyignore(self):
        for path in (
            "deploy/ci/nested/Dockerfile.base",
            "deploy/foo/Dockerfile",
            "deploy/Dockerfile",
            ".trivyignore",
            "deploy/ctk_v2/modules/artifact-registry-iam/main.tf",
            "deploy/addons/metrics/manifests/metrics-addons.yaml",
            "deploy/helm/templates/_helpers.tpl",
        ):
            with (
                self.subTest(positive_path=path),
                mock.patch.object(gates, "git_staged_paths", return_value=[path]),
            ):
                self.assertTrue(deploy_checks._should_run_security("fix", Path("/unused")))

        for path in (
            "examples/sidecar/Dockerfile",
            "test/e2e/testdata/vizier/Dockerfile",
            "deploy/ci/README.md",
            "deploy/bigquery/schema.json",
            "deploy/foo/notDockerfile",
            "deploy/foo/Dockerfile/notes.txt",
            "sub/.trivyignore",
        ):
            with (
                self.subTest(negative_path=path),
                mock.patch.object(gates, "git_staged_paths", return_value=[path]),
            ):
                self.assertFalse(deploy_checks._should_run_security("fix", Path("/unused")))

    def test_should_run_security_check_mode_scans_deploy_dockerfiles_and_trivyignore(self):
        for rel_path in (
            "deploy/ci/nested/Dockerfile.base",
            "deploy/foo/Dockerfile",
            ".trivyignore",
        ):
            with (
                self.subTest(positive_rel_path=rel_path),
                tempfile.TemporaryDirectory() as tmp_root,
            ):
                root = Path(tmp_root)
                target = root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("", encoding="utf-8")
                self.assertTrue(deploy_checks._should_run_security("check", root))

        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            for rel_path in (
                "examples/sidecar/Dockerfile",
                "test/e2e/testdata/vizier/Dockerfile",
                "deploy/ci/README.md",
            ):
                target = root / rel_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("", encoding="utf-8")
            self.assertFalse(deploy_checks._should_run_security("check", root))

    def test_check_security_skips_when_out_of_scope_or_tool_missing(self):
        ctx_skip = gates.RunContext(mode="check")
        with (
            mock.patch.object(deploy_checks, "_should_run_security", return_value=False),
            mock.patch.object(gates, "resolve_local_or_docker") as resolve_skip,
            mock.patch.object(gates, "exec_cmd") as exec_skip,
        ):
            deploy_checks.check_security(ctx_skip)
        resolve_skip.assert_not_called()
        exec_skip.assert_not_called()

        ctx_missing = gates.RunContext(mode="fix")
        with (
            mock.patch.object(deploy_checks, "_should_run_security", return_value=True),
            mock.patch.object(gates, "resolve_local_or_docker", return_value=None) as resolve_mock,
            mock.patch.object(gates, "exec_cmd") as exec_missing,
        ):
            deploy_checks.check_security(ctx_missing)
        resolve_mock.assert_called_once_with(
            ctx_missing,
            "trivy",
            docker_image="aquasec/trivy:latest",
            mount="/src",
            missing_label="Security check skipped.",
        )
        exec_missing.assert_not_called()

    def test_check_security_check_mode_without_trivyignore(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            dockerfile = root / "deploy" / "ci" / "Dockerfile"
            dockerfile.parent.mkdir(parents=True)
            dockerfile.write_text("FROM scratch\n", encoding="utf-8")
            ctx = gates.RunContext(mode="check")
            with (
                mock.patch.object(gates, "REPO_ROOT", root),
                mock.patch.object(
                    gates, "resolve_local_or_docker", return_value=(["trivy"], False)
                ) as resolve_mock,
                mock.patch.object(
                    gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
                ) as ok_exec,
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                deploy_checks.check_security(ctx)
        self.assertFalse(ctx.failed)
        resolve_mock.assert_called_once_with(
            ctx,
            "trivy",
            docker_image="aquasec/trivy:latest",
            mount="/src",
            missing_label="Security check skipped.",
        )
        self.assertEqual(
            ok_exec.call_args.args[0],
            [
                "trivy",
                "config",
                "--skip-check-update",
                "--exit-code",
                "1",
                "--severity",
                "HIGH,CRITICAL",
                "deploy/",
            ],
        )
        self.assertEqual(ok_exec.call_args.kwargs["cwd"], root)

    def test_check_security_fix_mode_with_trivyignore_and_docker_fallback(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            (root / ".trivyignore").write_text("KSV-0014\n", encoding="utf-8")
            ctx = gates.RunContext(mode="fix")
            docker_prefix = ["docker", "run", "--rm", "aquasec/trivy:latest"]
            with (
                mock.patch.object(gates, "REPO_ROOT", root),
                mock.patch.object(
                    gates, "git_staged_paths", return_value=["deploy/ci/Dockerfile"]
                ) as staged_mock,
                mock.patch.object(
                    gates, "resolve_local_or_docker", return_value=(docker_prefix, True)
                ) as resolve_mock,
                mock.patch.object(
                    gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
                ) as ignore_exec,
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                deploy_checks.check_security(ctx)
        self.assertFalse(ctx.failed)
        staged_mock.assert_called_once_with("AMD", no_renames=True)
        resolve_mock.assert_called_once_with(
            ctx,
            "trivy",
            docker_image="aquasec/trivy:latest",
            mount="/src",
            missing_label="Security check skipped.",
        )
        self.assertEqual(
            ignore_exec.call_args.args[0],
            [
                *docker_prefix,
                "config",
                "--skip-check-update",
                "--exit-code",
                "1",
                "--severity",
                "HIGH,CRITICAL",
                "--ignorefile",
                ".trivyignore",
                "deploy/",
            ],
        )

    def test_check_security_fix_mode_deleted_trivyignore_omits_ignorefile_flag(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            ctx = gates.RunContext(mode="fix")
            with (
                mock.patch.object(gates, "REPO_ROOT", root),
                mock.patch.object(
                    gates, "git_staged_paths", return_value=[".trivyignore"]
                ) as staged_mock,
                mock.patch.object(
                    gates, "resolve_local_or_docker", return_value=(["trivy"], False)
                ),
                mock.patch.object(
                    gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")
                ) as exec_mock,
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                deploy_checks.check_security(ctx)
        self.assertFalse(ctx.failed)
        staged_mock.assert_called_once_with("AMD", no_renames=True)
        self.assertNotIn("--ignorefile", exec_mock.call_args.args[0])
        self.assertEqual(
            exec_mock.call_args.args[0],
            [
                "trivy",
                "config",
                "--skip-check-update",
                "--exit-code",
                "1",
                "--severity",
                "HIGH,CRITICAL",
                "deploy/",
            ],
        )

    def test_check_security_propagates_nonzero_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp_root:
            root = Path(tmp_root)
            dockerfile = root / "deploy" / "ci" / "Dockerfile"
            dockerfile.parent.mkdir(parents=True)
            dockerfile.write_text("FROM scratch\n", encoding="utf-8")
            ctx = gates.RunContext(mode="check")
            with (
                mock.patch.object(gates, "REPO_ROOT", root),
                mock.patch.object(
                    gates, "resolve_local_or_docker", return_value=(["trivy"], False)
                ),
                mock.patch.object(
                    gates, "exec_cmd", return_value=subprocess.CompletedProcess([], 1, "", "")
                ) as fail_exec,
                mock.patch("sys.stdout", new_callable=io.StringIO),
            ):
                deploy_checks.check_security(ctx)
        self.assertTrue(ctx.failed)
        cmd = fail_exec.call_args.args[0]
        self.assertIn("--exit-code", cmd)
        self.assertEqual(cmd[cmd.index("--exit-code") + 1], "1")

    def test_check_deploy_runs_all_subgates(self):
        ctx = gates.RunContext(mode="check")
        with (
            mock.patch.object(deploy_checks, "check_terraform") as tf_mock,
            mock.patch.object(deploy_checks, "check_terraform_test") as tftest_mock,
            mock.patch.object(deploy_checks, "check_tflint") as tfl_mock,
            mock.patch.object(deploy_checks, "check_helm") as helm_mock,
            mock.patch.object(deploy_checks, "check_security") as sec_mock,
        ):
            deploy_checks.check_deploy(ctx)
        tf_mock.assert_called_once_with(ctx)
        tftest_mock.assert_called_once_with(ctx)
        tfl_mock.assert_called_once_with(ctx)
        helm_mock.assert_called_once_with(ctx)
        sec_mock.assert_called_once_with(ctx)

    def test_main_runs_check_deploy_and_propagates_failure(self):
        with mock.patch.object(deploy_checks, "check_deploy") as check_mock:
            self.assertEqual(deploy_checks.main(["--mode", "check"]), 0)
        check_mock.assert_called_once()

        def _fail(ctx: gates.RunContext) -> None:
            ctx.fail("deploy check failed")

        with (
            mock.patch.object(deploy_checks, "check_deploy", side_effect=_fail),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(deploy_checks.main(["--mode", "fix"]), 1)


if __name__ == "__main__":
    unittest.main()
