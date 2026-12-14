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
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import render_bake_vars

VALID_ROLES: tuple[str, ...] = ("base",)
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


def run_smoke_checks(
    role: str,
    manifest: Mapping[str, Any],
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[str]:
    """Executes all smoke assertions for ``role`` and returns any failure messages."""
    if role not in VALID_ROLES:
        raise ValueError(f"Unsupported role '{role}'. Expected one of: {', '.join(VALID_ROLES)}")

    failures: list[str] = []
    for spec in _base_expectations(manifest):
        err = _run_command_expectation(spec, runner)
        if err:
            failures.append(err)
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
