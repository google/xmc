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

"""Shared plumbing for the suites that assert on rendered Helm manifests.

Every chart suite needs the same three things: a chart directory that resolves from both bazel
runfiles and the repository root, a rendered template, and a skip that turns into a failure when
CI declared the prerequisites are supposed to be present.
"""

import os
import re
import shutil
import subprocess
import unittest
from typing import NoReturn

BLUEPRINT_PATH = os.path.join("deploy", "ctk_v2", "xmanager-cloud.yaml")

# Shared PostgreSQL Helm test fixtures and custom CA assertions used across chart suites.
POSTGRES_REQUIRED_VALUES: dict[str, str] = {
    "database.backend": "postgres",
    "database.postgres.host": "pg.internal",
    "database.postgres.user": "xmc_user",
    "database.postgres.essDatabase": "ess_db",
    "database.postgres.xidDatabase": "xid_db",
}
POSTGRES_CA_VALUES: dict[str, str] = {
    **POSTGRES_REQUIRED_VALUES,
    "database.postgres.caCertConfigMap": "postgres-ca",
}
PGSSLROOTCERT_LINE = 'PGSSLROOTCERT: "/etc/postgres-ca/ca.crt"'
CA_KEY_REQUIRED_ERROR = "caCertKey must be non-empty"
CA_SSL_MODE_ERROR = '"verify-full" or "verify-ca"'
REJECTED_CA_SSL_MODES: tuple[str, ...] = (
    "disable",
    "DISABLE",
    " disable ",
    "allow",
    "prefer",
    "require",
    "invalid-mode",
)
POSTGRES_CA_MOUNT_RE = re.compile(
    r"(?m)^(?P<indent>[ \t]+)- name: postgres-ca\n"
    r"(?P=indent)  mountPath: /etc/postgres-ca\n"
    r"(?P=indent)  readOnly: true$",
)
POD_CONFIG_CHECKSUM_PATTERN = re.compile(
    r"template:\s*\n\s*metadata:\s*\n\s*annotations:(?:\s*\n\s*\S+:.*)*?\n\s*checksum/config:\s*([0-9a-f]{64})\b"
)
_MODULE_HEADER = re.compile(r"^\s*-\s+id:\s*([^\s#]+)", re.MULTILINE)
_GROUP_HEADER = re.compile(r"^-\s+group:\s*([^\s#]+)", re.MULTILINE)
_SET_VALUE_PAIR = re.compile(
    r"^\s*-\s+name:\s*([^\s#]+)\s*\n(?:\s*#.*\n)*\s+value:\s*(.+)",
    re.MULTILINE,
)


def skip_unless_required(reason: str) -> NoReturn:
    """Skips the suite, unless the caller declared the prerequisites are supposed to be present.

    A developer without helm installed should not be blocked, but CI installs it deliberately.
    Skipping there would report a green run for tests that never executed, which is exactly the
    silent gap these suites exist to close, so XMC_REQUIRE_HELM turns the skip into a failure.
    """
    if os.environ.get("XMC_REQUIRE_HELM", "").strip().lower() in ("1", "true", "yes"):
        raise RuntimeError(f"XMC_REQUIRE_HELM is set but {reason}")
    raise unittest.SkipTest(reason)


def require_helm() -> None:
    """Skips or fails the calling suite when the host has no helm binary to render with."""
    if shutil.which("helm") is None:
        skip_unless_required("helm binary not available")


def find_repo_file(relative_path: str) -> str:
    """Resolves a repository-relative path from bazel runfiles or from the repository root.

    A missing file here is a packaging error -- a typo in the path, or a data dependency left
    out of the BUILD target -- not an optional prerequisite like the helm binary. Skipping would
    green the run on every machine that has not set XMC_REQUIRE_HELM, which is the developer
    default, so this raises instead.
    """
    for base in (os.curdir, *(os.path.join(*([os.pardir] * depth)) for depth in range(1, 4))):
        candidate = os.path.join(base, relative_path)
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"{relative_path} not found relative to working directory")


def find_chart_dir() -> str:
    """Locates deploy/helm from the working directory, supporting bazel runfiles and repo root."""
    return os.path.dirname(find_repo_file(os.path.join("deploy", "helm", "Chart.yaml")))


def extract_module_block(blueprint: str, module_id: str) -> str:
    """Returns the raw YAML slice for the given blueprint module id."""
    for match in _MODULE_HEADER.finditer(blueprint):
        if match.group(1).strip("\"'") != module_id:
            continue
        start = match.end()
        next_mod = _MODULE_HEADER.search(blueprint, start)
        next_grp = _GROUP_HEADER.search(blueprint, start)
        candidates = [m.start() for m in (next_mod, next_grp) if m is not None]
        end = min(candidates) if candidates else len(blueprint)
        return blueprint[match.start() : end]
    raise AssertionError(f"module {module_id!r} not found in {BLUEPRINT_PATH}")


def parse_set_values(module_block: str) -> dict[str, str]:
    """Extracts name/value pairs from a direct-helm-install module's set_values block."""
    res: dict[str, str] = {}
    for name, value in _SET_VALUE_PAIR.findall(module_block):
        value = value.strip()
        if (value.startswith('"') and value.count('"') >= 2) or (
            value.startswith("'") and value.count("'") >= 2
        ):
            quote_char = value[0]
            end_quote_idx = value.find(quote_char, 1)
            val = value[1:end_quote_idx] if end_quote_idx != -1 else value.strip("\"'")
        else:
            val = value.split("#")[0].strip()
        res[name.strip("\"'")] = val
    return res


def pod_config_checksum(manifest: str) -> str:
    """Extracts the pod template metadata.annotations['checksum/config'] SHA-256 digest."""
    match = POD_CONFIG_CHECKSUM_PATTERN.search(manifest)
    if match is None:
        raise AssertionError(
            "pod template metadata.annotations['checksum/config'] SHA-256 digest not found"
        )
    return match.group(1)


def probe_settings(manifest: str, probe_name: str) -> dict[str, str]:
    """Returns the settings under one probe block of a rendered deployment.

    Nested keys are flattened, so httpGet.path arrives as "path". The manifests are small and
    uniformly indented, which makes reading the block line by line cheaper than teaching the CI
    runner about a YAML parser it needs for nothing else.
    """
    lines = manifest.splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip() == f"{probe_name}:"]
    if not starts:
        raise AssertionError(f"{probe_name} is missing from the rendered deployment")

    settings: dict[str, str] = {}
    indent = len(lines[starts[0]]) - len(lines[starts[0]].lstrip())
    for line in lines[starts[0] + 1 :]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if len(line) - len(line.lstrip()) <= indent:
            break
        key, _, value = stripped.partition(": ")
        if value:
            settings[key] = value
    return settings


def render_template(
    show_only: str,
    values: dict[str, str],
    *,
    namespace: str | None = None,
    string_values: dict[str, str] | None = None,
    json_values: dict[str, str] | None = None,
    values_files: tuple[str, ...] = (),
) -> str:
    """Renders a single chart template and returns the raw manifest text."""
    extra = ("--namespace", namespace) if namespace else ()
    return _render(
        values,
        "--show-only",
        show_only,
        *extra,
        string_values=string_values,
        json_values=json_values,
        values_files=values_files,
    )


def render_chart(
    values: dict[str, str],
    *,
    chart_dir: str | None = None,
    release_name: str = "xmc",
    namespace: str | None = None,
    string_values: dict[str, str] | None = None,
    json_values: dict[str, str] | None = None,
    values_files: tuple[str, ...] = (),
) -> str:
    """Renders every enabled template and returns the concatenated manifest text.

    Suites asserting on one resource should use render_template. This is for the ones whose
    subject is the set of resources the chart produces rather than any single one of them.

    Args:
        values: Helm `--set` overrides keyed by dotted value path.
        chart_dir: Optional chart directory (absolute path or repo-relative path containing
            `Chart.yaml`). Defaults to `deploy/helm`.
        release_name: Helm release name passed to `helm template`. Defaults to `"xmc"`.
        namespace: Optional Helm `--namespace` release namespace override.
        string_values: Optional Helm `--set-string` overrides keyed by dotted value path.
        json_values: Optional Helm `--set-json` overrides keyed by dotted value path.
        values_files: Optional values file paths passed via `-f` in order.
    """
    extra = ("--namespace", namespace) if namespace else ()
    return _render(
        values,
        *extra,
        chart_dir=chart_dir,
        release_name=release_name,
        string_values=string_values,
        json_values=json_values,
        values_files=values_files,
    )


def _resolve_chart_dir(chart_dir: str | None) -> str:
    """Resolves a chart directory path: defaults to deploy/helm, resolves repo-relative paths."""
    if not chart_dir:
        return find_chart_dir()
    if os.path.isabs(chart_dir):
        return chart_dir
    return os.path.dirname(find_repo_file(os.path.join(chart_dir, "Chart.yaml")))


def _render(
    values: dict[str, str],
    *args: str,
    chart_dir: str | None = None,
    release_name: str = "xmc",
    string_values: dict[str, str] | None = None,
    json_values: dict[str, str] | None = None,
    values_files: tuple[str, ...] = (),
) -> str:
    """Shells out to helm and returns what it rendered."""
    overrides = [arg for path in values_files for arg in ("-f", path)]
    overrides.extend(arg for key, value in values.items() for arg in ("--set", f"{key}={value}"))
    if string_values:
        overrides.extend(
            arg
            for key, value in string_values.items()
            for arg in ("--set-string", f"{key}={value}")
        )
    if json_values:
        overrides.extend(
            arg for key, value in json_values.items() for arg in ("--set-json", f"{key}={value}")
        )
    command = [
        "helm",
        "template",
        release_name,
        _resolve_chart_dir(chart_dir),
        *args,
        *overrides,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as error:
        # CalledProcessError omits captured output, which hides the template error that
        # explains the failure.
        raise RuntimeError(
            f"`{' '.join(command)}` failed:\nstdout: {error.stdout}\nstderr: {error.stderr}"
        ) from error
    return result.stdout
