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

"""Unit tests for deploy.ci.images.render_bake_vars."""

from __future__ import annotations

import copy
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import render_bake_vars

_IMAGES_DIR = Path(__file__).resolve().parent
_REPO_VERSIONS_PATH = _IMAGES_DIR / "versions.json"
_REPO_BAKE_PATH = _IMAGES_DIR / "docker-bake.hcl"
_RUNTIME_BAKE_VARS = frozenset({"REGISTRY", "TAGS", "GIT_SHA", "CACHE_MODE"})


def _load_baseline_manifest() -> dict[str, object]:
    """Loads the real repository versions.json as a test baseline fixture."""
    return dict(json.loads(_REPO_VERSIONS_PATH.read_text(encoding="utf-8")))


class BuildBakeVariablesTest(unittest.TestCase):
    """Tests manifest-to-Bake variable conversion and validation errors."""

    def test_renders_repository_manifest(self) -> None:
        manifest = _load_baseline_manifest()
        variables = render_bake_vars.build_bake_variables(manifest)["variable"]
        tools = manifest["tools"]
        assert isinstance(tools, dict)
        self.assertEqual(
            variables,
            {
                "BASE_IMAGE": {"default": manifest["base_image"]},
                "PYTHON_VERSION": {"default": tools["python"]["version"]},
                "PYTHON_RELEASE_TAG": {"default": tools["python"]["release_tag"]},
                "PYTHON_SHA256": {"default": tools["python"]["sha256"]},
                "NODE_VERSION": {"default": tools["node"]["version"]},
                "NODE_SHA256": {"default": tools["node"]["sha256"]},
                "SETUPTOOLS_VERSION": {"default": tools["setuptools"]["version"]},
                "SETUPTOOLS_SHA256": {"default": tools["setuptools"]["sha256"]},
                "GO_VERSION": {"default": tools["go"]["version"]},
                "GO_SHA256": {"default": tools["go"]["sha256"]},
                "RUFF_VERSION": {"default": tools["ruff"]["version"]},
                "MYPY_VERSION": {"default": tools["mypy"]["version"]},
                "GOLANGCI_LINT_VERSION": {"default": tools["golangci_lint"]["version"]},
                "ACTIONLINT_VERSION": {"default": tools["actionlint"]["version"]},
                "ACTIONLINT_SHA256": {"default": tools["actionlint"]["sha256"]},
                "BUILDIFIER_VERSION": {"default": tools["buildifier"]["version"]},
                "BUILDIFIER_SHA256": {"default": tools["buildifier"]["sha256"]},
                "ADDLICENSE_VERSION": {"default": tools["addlicense"]["version"]},
                "ADDLICENSE_SHA256": {"default": tools["addlicense"]["sha256"]},
                "SHELLCHECK_VERSION": {"default": tools["shellcheck"]["version"]},
                "SHELLCHECK_SHA256": {"default": tools["shellcheck"]["sha256"]},
                "TERRAFORM_VERSION": {"default": tools["terraform"]["version"]},
                "TERRAFORM_SHA256": {"default": tools["terraform"]["sha256"]},
                "TFLINT_VERSION": {"default": tools["tflint"]["version"]},
                "TFLINT_SHA256": {"default": tools["tflint"]["sha256"]},
                "HELM_VERSION": {"default": tools["helm"]["version"]},
                "HELM_SHA256": {"default": tools["helm"]["sha256"]},
                "TRIVY_VERSION": {"default": tools["trivy"]["version"]},
                "TRIVY_SHA256": {"default": tools["trivy"]["sha256"]},
                "GOOGLE_CLOUD_CLI_VERSION": {"default": tools["google_cloud_cli"]["version"]},
                "KUBECTL_VERSION": {"default": tools["kubectl"]["version"]},
                "KUBECTL_SHA256": {"default": tools["kubectl"]["sha256"]},
                "KIND_VERSION": {"default": tools["kind"]["version"]},
                "KIND_SHA256": {"default": tools["kind"]["sha256"]},
                "BAZELISK_VERSION": {"default": tools["bazelisk"]["version"]},
                "BAZELISK_SHA256": {"default": tools["bazelisk"]["sha256"]},
                "DOCKER_CLI_VERSION": {"default": tools["docker_cli"]["version"]},
                "DOCKER_CLI_SHA256": {"default": tools["docker_cli"]["sha256"]},
                "HPC_TOOLKIT_VERSION": {"default": tools["hpc_toolkit"]["version"]},
                "HPC_TOOLKIT_COMMIT": {"default": tools["hpc_toolkit"]["commit"]},
                "PLAYWRIGHT_PYTHON_VERSION": {"default": tools["playwright_python"]["version"]},
                "PLAYWRIGHT_NPM_VERSION": {"default": tools["playwright_npm"]["version"]},
            },
        )

    def test_rejects_invalid_base_image(self) -> None:
        bad_values = (
            "   ",
            "ubuntu:24.04",
            " ubuntu:24.04@sha256:" + "a" * 64,
            "ubuntu:24.04@sha256:" + "a" * 64 + "\n",
            "ubuntu:24.04\x07@sha256:" + "a" * 64,
        )
        for bad_value in bad_values:
            with self.subTest(base_image=bad_value):
                manifest = _load_baseline_manifest()
                manifest["base_image"] = bad_value
                with self.assertRaisesRegex(ValueError, "base_image"):
                    render_bake_vars.build_bake_variables(manifest)

    def test_rejects_missing_tools_object(self) -> None:
        manifest = _load_baseline_manifest()
        manifest["tools"] = []
        with self.assertRaisesRegex(ValueError, "tools"):
            render_bake_vars.build_bake_variables(manifest)

    def test_rejects_missing_tool_entry(self) -> None:
        manifest = copy.deepcopy(_load_baseline_manifest())
        assert isinstance(manifest["tools"], dict)
        del manifest["tools"]["node"]
        with self.assertRaisesRegex(ValueError, "node"):
            render_bake_vars.build_bake_variables(manifest)

    def test_rejects_invalid_tool_field_values(self) -> None:
        cases = (
            ("python", "sha256", "", "sha256"),
            ("python", "sha256", "not-a-sha256", "64 lowercase hex"),
            ("python", "sha256", "a" * 64 + "\n", "sha256"),
            ("node", "version", 22, "version"),
            ("node", "version", " 22.23.5 ", "version"),
            ("node", "version", "22.23.5\n", "version"),
            ("python", "release_tag", "2026\n1124", "release_tag"),
        )
        for tool_key, field_key, bad_value, pattern in cases:
            with self.subTest(tool=tool_key, field=field_key, value=bad_value):
                manifest = copy.deepcopy(_load_baseline_manifest())
                assert isinstance(manifest["tools"], dict)
                manifest["tools"][tool_key][field_key] = bad_value
                with self.assertRaisesRegex(ValueError, pattern):
                    render_bake_vars.build_bake_variables(manifest)


class BakeAndDockerfileParityTest(unittest.TestCase):
    """Verifies cross-file parity across versions.json, docker-bake.hcl, and Dockerfiles."""

    def test_bake_variables_match_rendered_manifest(self) -> None:
        bake_text = _REPO_BAKE_PATH.read_text(encoding="utf-8")
        declared = set(re.findall(r'^variable\s+"([^"]+)"', bake_text, re.MULTILINE))
        manifest_vars = set(
            render_bake_vars.build_bake_variables(_load_baseline_manifest())["variable"]
        )
        self.assertEqual(declared - _RUNTIME_BAKE_VARS, manifest_vars)

    def test_bake_target_args_exist_in_dockerfiles(self) -> None:
        bake_text = _REPO_BAKE_PATH.read_text(encoding="utf-8")
        target_pattern = re.compile(r'target\s+"([^"]+)"\s*\{(.*?)\n\}', re.DOTALL)
        checked_targets: set[str] = set()
        for target_name, body in target_pattern.findall(bake_text):
            df_match = re.search(r'dockerfile\s*=\s*"([^"]+)"', body)
            if not df_match:
                continue
            checked_targets.add(target_name)
            df_path = _IMAGES_DIR / Path(df_match.group(1)).name
            df_args = set(
                re.findall(
                    r"^ARG\s+([A-Z0-9_]+)", df_path.read_text(encoding="utf-8"), re.MULTILINE
                )
            )
            args_block = re.search(r"args\s*=\s*\{([^}]*)\}", body, re.DOTALL)
            bake_args = (
                set(re.findall(r"([A-Z0-9_]+)\s*=", args_block.group(1))) if args_block else set()
            )
            with self.subTest(target=target_name):
                self.assertEqual(
                    bake_args,
                    df_args,
                    f"{target_name}: Bake args mismatch against {df_path.name}",
                )
        self.assertIn("ci-base", checked_targets)

    def test_base_dockerfile_fallback_digest_matches_manifest(self) -> None:
        manifest = _load_baseline_manifest()
        df_text = (_IMAGES_DIR / "Dockerfile.base").read_text(encoding="utf-8")
        match = re.search(r"^ARG\s+BASE_IMAGE=(\S+)$", df_text, re.MULTILINE)
        self.assertIsNotNone(match, "Dockerfile.base must declare ARG BASE_IMAGE=<digest>")
        assert match is not None
        self.assertEqual(match.group(1), manifest["base_image"])


class RenderBakeVarsCliTest(unittest.TestCase):
    """Tests CLI stdout, file output, and error exit codes."""

    def test_default_versions_path_renders_to_stdout(self) -> None:
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            exit_code = render_bake_vars.main([])
        self.assertEqual(exit_code, 0)
        parsed = json.loads(buf.getvalue())
        self.assertIn("BASE_IMAGE", parsed["variable"])

    def test_writes_output_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "nested" / "bake-vars.json"
            exit_code = render_bake_vars.main(
                ["--versions", str(_REPO_VERSIONS_PATH), "--output", str(out_path)]
            )
            self.assertEqual(exit_code, 0)
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertIn("BASE_IMAGE", parsed["variable"])

    def test_fails_on_malformed_json_and_non_object_root(self) -> None:
        for raw, expected in (("{", "error:"), ("[]", "JSON object")):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as tmp:
                bad_file = Path(tmp) / "bad.json"
                bad_file.write_text(raw, encoding="utf-8")
                err = io.StringIO()
                with mock.patch("sys.stderr", err):
                    exit_code = render_bake_vars.main(["--versions", str(bad_file)])
                self.assertEqual(exit_code, 1)
                self.assertIn(expected, err.getvalue())

    def test_fails_on_missing_file(self) -> None:
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            exit_code = render_bake_vars.main(["--versions", "/nonexistent/versions.json"])
        self.assertEqual(exit_code, 1)
        self.assertIn("error:", err.getvalue())

    def test_fails_cleanly_on_output_write_oserror(self) -> None:
        err = io.StringIO()
        with (
            mock.patch.object(Path, "write_text", side_effect=OSError("disk full")),
            mock.patch("sys.stderr", err),
            tempfile.TemporaryDirectory() as tmp,
        ):
            exit_code = render_bake_vars.main(
                ["--versions", str(_REPO_VERSIONS_PATH), "--output", str(Path(tmp) / "out.json")]
            )
        self.assertEqual(exit_code, 1)
        self.assertIn("disk full", err.getvalue())

    def test_fails_cleanly_on_stdout_broken_pipe(self) -> None:
        fake_stdout = mock.Mock()
        fake_stdout.fileno.return_value = 99
        fake_stdout.flush.side_effect = BrokenPipeError("broken pipe")
        err = io.StringIO()
        with (
            mock.patch("sys.stdout", fake_stdout),
            mock.patch("sys.stderr", err),
            mock.patch("os.open", return_value=77) as mock_open,
            mock.patch("os.dup2") as mock_dup2,
            mock.patch("os.close") as mock_close,
        ):
            exit_code = render_bake_vars.main(["--versions", str(_REPO_VERSIONS_PATH)])
        self.assertEqual(exit_code, 1)
        fake_stdout.write.assert_called_once()
        fake_stdout.flush.assert_called_once()
        mock_open.assert_called_once_with(os.devnull, os.O_WRONLY)
        mock_dup2.assert_called_once_with(77, 99)
        mock_close.assert_called_once_with(77)
        self.assertIn("broken pipe", err.getvalue())


if __name__ == "__main__":
    unittest.main()
