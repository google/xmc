#!/usr/bin/env python3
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

"""In-container smoke verifier for XMC GHCR CI runner images."""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import render_bake_vars

VALID_ROLES: tuple[str, ...] = ("base", "lint", "playwright", "cloud", "e2e")
_CMD_TIMEOUT_SECONDS = 60
_MAX_OUTPUT_CHARS = 1000


@dataclass(frozen=True)
class CommandExpectation:
    """Declarative command assertion against combined stderr/stdout."""

    name: str
    argv: tuple[str, ...]
    expected_substrings: tuple[str, ...] = ()
    expected_lines: tuple[str, ...] = ()


def _tool_version(manifest: Mapping[str, Any], tool_key: str) -> str:
    """Returns a validated non-empty tool version from ``manifest``."""
    return render_bake_vars.required_tool_field(manifest, tool_key, "version")


def _token_matches(expected: str, text: str) -> bool:
    """Matches ``expected`` in ``text`` while guarding numeric version boundaries."""
    if not expected:
        return False
    prefix = r"(?<![0-9.])" if expected[0].isdigit() else ""
    suffix = r"(?![0-9.])" if expected[-1].isdigit() else ""
    return re.search(f"{prefix}{re.escape(expected)}{suffix}", text) is not None


def _run_command_expectation(
    spec: CommandExpectation,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str | None:
    """Runs one command assertion and returns an error string on failure."""
    if not spec.argv:
        return f"{spec.name}: failed to execute: argv is empty"
    try:
        proc = runner(
            list(spec.argv),
            capture_output=True,
            text=True,
            timeout=_CMD_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"{spec.name}: failed to execute {spec.argv[0]}: {exc}"

    stderr = proc.stderr or ""
    stdout = proc.stdout or ""
    combined = f"{stderr}\n{stdout}".strip()
    snippet = combined[-_MAX_OUTPUT_CHARS:]
    if proc.returncode != 0:
        return f"{spec.name}: exited {proc.returncode}: {snippet}"
    for expected in spec.expected_substrings:
        if not _token_matches(expected, combined):
            return f"{spec.name}: expected '{expected}' in output: {snippet}"
    lines = set(combined.splitlines())
    for expected_line in spec.expected_lines:
        if expected_line not in lines:
            return f"{spec.name}: expected line '{expected_line}' in output: {snippet}"
    return None


def _base_expectations(manifest: Mapping[str, Any]) -> tuple[CommandExpectation, ...]:
    """Builds command expectations common to all CI runner images."""
    py_ver = _tool_version(manifest, "python")
    node_ver = _tool_version(manifest, "node")
    return (
        CommandExpectation("python3", ("python3", "--version"), (f"Python {py_ver}",)),
        CommandExpectation("node", ("node", "--version"), (f"v{node_ver}",)),
        CommandExpectation("git", ("git", "--version"), ("git version",)),
        CommandExpectation(
            "git-safe-dir",
            ("git", "config", "--system", "--get-all", "safe.directory"),
            expected_lines=("*",),
        ),
        CommandExpectation("jq", ("jq", "--version"), ("jq-",)),
        CommandExpectation("curl", ("curl", "--version"), ("curl ",)),
    )


def _lint_expectations(manifest: Mapping[str, Any]) -> tuple[CommandExpectation, ...]:
    """Builds command expectations specific to the ci-lint image."""
    go_ver = _tool_version(manifest, "go")
    gl_ver = _tool_version(manifest, "golangci_lint")
    return (
        CommandExpectation("go", ("go", "version"), (f"go{go_ver}",)),
        CommandExpectation("ruff", ("ruff", "--version"), (_tool_version(manifest, "ruff"),)),
        CommandExpectation("mypy", ("mypy", "--version"), (_tool_version(manifest, "mypy"),)),
        CommandExpectation(
            "golangci-lint", ("golangci-lint", "--version"), (gl_ver, f"go{go_ver}")
        ),
        CommandExpectation(
            "actionlint", ("actionlint", "-version"), (_tool_version(manifest, "actionlint"),)
        ),
        CommandExpectation(
            "buildifier", ("buildifier", "-version"), (_tool_version(manifest, "buildifier"),)
        ),
        CommandExpectation(
            "shellcheck", ("shellcheck", "--version"), (_tool_version(manifest, "shellcheck"),)
        ),
        CommandExpectation(
            "terraform", ("terraform", "version"), (f"v{_tool_version(manifest, 'terraform')}",)
        ),
        CommandExpectation("tflint", ("tflint", "--version"), (_tool_version(manifest, "tflint"),)),
        CommandExpectation(
            "helm", ("helm", "version", "--short"), (f"v{_tool_version(manifest, 'helm')}",)
        ),
        CommandExpectation("trivy", ("trivy", "--version"), (_tool_version(manifest, "trivy"),)),
    )


def _check_lint_extras(manifest: Mapping[str, Any], env: Mapping[str, str]) -> list[str]:
    """Verifies addlicense binary presence and pre-initialized TFLint Google plugin."""
    failures: list[str] = []
    if shutil.which("addlicense", path=env.get("PATH", "")) is None:
        failures.append("addlicense: binary not found on PATH")

    plugin_dir = env.get("TFLINT_PLUGIN_DIR", "")
    if not plugin_dir:
        failures.append(
            "tflint-google-plugin: TFLINT_PLUGIN_DIR environment variable is not set or empty"
        )
        return failures

    plugin_ver = _tool_version(manifest, "tflint_google_plugin")
    expected_plugin = (
        Path(plugin_dir) / "github.com" / "terraform-linters" / "tflint-ruleset-google" / plugin_ver
    )
    has_executable = expected_plugin.is_dir() and any(
        p.is_file() and os.access(p, os.X_OK) for p in expected_plugin.iterdir()
    )
    if not has_executable:
        failures.append(
            f"tflint-google-plugin: missing executable pre-cached plugin at {expected_plugin}"
        )
    return failures


_CLOUD_TOOLS_DIR = Path("/opt/xmc-tools/bin")


def _cloud_expectations(manifest: Mapping[str, Any]) -> tuple[CommandExpectation, ...]:
    """Builds command expectations specific to the ci-cloud image."""
    gcloud_ver = _tool_version(manifest, "google_cloud_cli")
    hpc_ver = _tool_version(manifest, "hpc_toolkit")
    tf_ver = _tool_version(manifest, "terraform")
    kubectl_ver = _tool_version(manifest, "kubectl")
    helm_ver = _tool_version(manifest, "helm")
    kind_ver = _tool_version(manifest, "kind")
    docker_ver = _tool_version(manifest, "docker_cli")
    return (
        CommandExpectation("gcloud", ("gcloud", "version"), (f"Google Cloud SDK {gcloud_ver}",)),
        # gke-gcloud-auth-plugin reports its own component version distinct from google-cloud-cli.
        CommandExpectation("gke-gcloud-auth-plugin", ("gke-gcloud-auth-plugin", "--version"), ()),
        CommandExpectation("docker-cli", ("docker", "--version"), (docker_ver,)),
        CommandExpectation("gcluster", ("/opt/xmc-tools/bin/gcluster", "--version"), (hpc_ver,)),
        CommandExpectation(
            "terraform", ("/opt/xmc-tools/bin/terraform", "version"), (f"v{tf_ver}",)
        ),
        CommandExpectation(
            "kubectl", ("/opt/xmc-tools/bin/kubectl", "version", "--client"), (f"v{kubectl_ver}",)
        ),
        CommandExpectation(
            "helm", ("/opt/xmc-tools/bin/helm", "version", "--short"), (f"v{helm_ver}",)
        ),
        CommandExpectation("kind", ("/opt/xmc-tools/bin/kind", "--version"), (kind_ver,)),
    )


def _check_cloud_extras(tools_dir: Path = _CLOUD_TOOLS_DIR) -> list[str]:
    """Verifies bazelisk executable and bazel symlink under ``tools_dir``."""
    failures: list[str] = []
    bazelisk = tools_dir / "bazelisk"
    bazel = tools_dir / "bazel"
    if not bazelisk.is_file() or not os.access(bazelisk, os.X_OK):
        failures.append(f"bazelisk: missing executable at {bazelisk}")
    if bazel.is_symlink() and not bazel.exists():
        failures.append(f"bazel: broken symlink -> {os.readlink(bazel)} at {bazel}")
    elif not bazel.exists() or not os.access(bazel, os.X_OK):
        failures.append(f"bazel: missing executable/symlink at {bazel}")
    return failures


def _probe_playwright_python(expected_version: str) -> str | None:
    """Verifies pinned Playwright Python version, imports, and headless Chromium launch."""
    try:
        installed = importlib.metadata.version("playwright")
        if installed != expected_version:
            return f"playwright-python: expected version '{expected_version}', got '{installed}'"
        for mod_name in ("absl", "requests"):
            importlib.import_module(mod_name)
        sync_api = importlib.import_module("playwright.sync_api")
        with sync_api.sync_playwright() as pw:
            with pw.chromium.launch(headless=True) as browser:
                page = browser.new_page()
                page.set_content("<h1>smoke-ok</h1>")
                heading = page.locator("h1").text_content()
        if heading != "smoke-ok":
            return f"playwright-python: unexpected heading text '{heading}'"
    except Exception as exc:
        return f"playwright-python: headless Chromium launch failed: {exc}"
    return None


def _probe_karma_chromium(
    chrome_bin: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str | None:
    """Verifies CHROME_BIN points to an executable Chromium binary passing --dump-dom."""
    if not chrome_bin or not Path(chrome_bin).is_file() or not os.access(chrome_bin, os.X_OK):
        return f"CHROME_BIN must point to an executable Chromium binary (got '{chrome_bin}')"
    karma_argv = (
        chrome_bin,
        "--headless",
        "--no-sandbox",
        "--disable-gpu",
        "--disable-dev-shm-usage",
        "--dump-dom",
        "about:blank",
    )
    return _run_command_expectation(
        CommandExpectation("karma-chromium", karma_argv, ("<html",)),
        runner,
    )


def _check_playwright_runtime(
    manifest: Mapping[str, Any],
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    """Verifies pre-baked Playwright environment, Karma Chromium binary, and headless launch."""
    pw_py_ver = _tool_version(manifest, "playwright_python")
    _tool_version(manifest, "playwright_npm")
    failures: list[str] = []
    browsers_path = env.get("PLAYWRIGHT_BROWSERS_PATH", "")
    if browsers_path != "/ms-playwright" or not Path(browsers_path).is_dir():
        failures.append(
            f"PLAYWRIGHT_BROWSERS_PATH must point to /ms-playwright (got '{browsers_path}')"
        )
    if env.get("XMC_USE_PREBAKED_ENV") != "true":
        failures.append("XMC_USE_PREBAKED_ENV must be 'true'")
    karma_err = _probe_karma_chromium(env.get("CHROME_BIN", ""), runner)
    if karma_err:
        failures.append(karma_err)
    pw_err = _probe_playwright_python(pw_py_ver)
    if pw_err:
        failures.append(pw_err)
    return failures


def run_smoke_checks(
    role: str,
    manifest: Mapping[str, Any],
    env: Mapping[str, str] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    cloud_tools_dir: Path = _CLOUD_TOOLS_DIR,
) -> list[str]:
    """Executes all smoke assertions for ``role`` and returns any failure messages."""
    if role not in VALID_ROLES:
        raise ValueError(f"Unsupported role '{role}'. Expected one of: {', '.join(VALID_ROLES)}")

    active_env = os.environ if env is None else env
    specs: list[CommandExpectation] = list(_base_expectations(manifest))
    failures: list[str] = []

    if role == "lint":
        specs.extend(_lint_expectations(manifest))
        failures.extend(_check_lint_extras(manifest, active_env))
    if role in ("cloud", "e2e"):
        specs.extend(_cloud_expectations(manifest))
        failures.extend(_check_cloud_extras(cloud_tools_dir))
    if role == "e2e":
        specs.extend(
            (
                CommandExpectation("gcc", ("gcc", "--version"), ("gcc",)),
                CommandExpectation("openssl", ("openssl", "version"), ("OpenSSL",)),
                CommandExpectation("patch", ("patch", "--version"), ("patch",)),
            )
        )

    for spec in specs:
        err = _run_command_expectation(spec, runner)
        if err:
            failures.append(err)

    if role in ("playwright", "e2e"):
        failures.extend(_check_playwright_runtime(manifest, active_env, runner))
    return failures


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parses CLI arguments for container smoke verification."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=VALID_ROLES, required=True, help="Image role to verify.")
    parser.add_argument("--versions", type=Path, required=True, help="Path to versions.json.")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for in-container image smoke verification."""
    args = parse_args(argv)
    try:
        manifest = render_bake_vars.load_manifest(args.versions)
        failures = run_smoke_checks(args.role, manifest)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"SMOKE TEST ERROR: {exc}", file=sys.stderr)
        return 1

    if failures:
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
        return 1
    print(f"PASS: all '{args.role}' image smoke checks succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
