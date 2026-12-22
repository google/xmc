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

"""Import-checks an installed xmanager-cloud distribution.

Run it with the interpreter of a clean virtualenv that has the wheel or sdist
installed (together with its `xmanager>=0.9.0rc1` dependency):

    <venv>/bin/python sdks/python/xmanager-cloud/install_smoke_check.py

It imports every generated proto module, the `xmanager_cloud.experiment_state_server`
client/auth modules, the bundled xdash SDK, the xm_cloud modules (including
`xm_cloud._study`, `xm_cloud.artifact`, `xm_cloud.dashboard`, `xm_cloud.executor`,
`xm_cloud.experiment`, `xm_cloud.packaging.router`, `xm_cloud.snapshot_code`, and the CLI),
and the xdash and xmc console scripts, requires each to load from the virtualenv
rather than the repository, and checks that no `*_test.py` module was packaged.
Prints a JSON summary and exits 0 on success, 1 when a check fails, and 2 when
the repository's proto or xdash sources cannot be found.
"""

from __future__ import annotations

import importlib
import json
import sys
import sysconfig
from collections.abc import Sequence
from importlib import metadata
from pathlib import Path

import build_staging

_PROJECT_DIR = Path(__file__).resolve().parent
_DISTRIBUTION = "xmanager-cloud"
# Importing xmanager_cloud runs the legacy xmanager guard.
_SDK_MODULES = (
    "xmanager_cloud",
    "xmanager_cloud.experiment_state_server",
    "xmanager_cloud.experiment_state_server.experiment_state_api",
    "xmanager_cloud.experiment_state_server.grpc_auth",
    "xdash",
    "xdash.auth",
    "xdash.cli",
    "xdash.client",
    "xm_cloud",
    "xm_cloud._study",
    "xm_cloud.artifact",
    "xm_cloud.dashboard",
    "xm_cloud.executor",
    "xm_cloud.experiment",
    "xm_cloud.packaging",
    "xm_cloud.packaging.router",
    "xm_cloud.snapshot_code",
    "xm_cloud.cli",
    "xm_cloud.cli.arg_parsing",
    "xm_cloud.cli.credentials",
    "xm_cloud.cli.experiment_client",
    "xm_cloud.cli.launch_command",
    "xm_cloud.cli.list_command",
    "xm_cloud.cli.login_command",
    "xm_cloud.cli.logout_command",
    "xm_cloud.cli.loopback_callback",
    "xm_cloud.cli.main",
    "xm_cloud.cli.restart_command",
    "xm_cloud.cli.stop_command",
    "xm_cloud.cli.terminal_text",
)
_CONSOLE_SCRIPTS = ("xdash", "xmc")


def modules_to_check(layout: build_staging.SourceLayout) -> list[str]:
    """Lists the SDK modules plus every generated proto module.

    Args:
        layout: Repository source layout that locates the proto sources.

    Returns:
        Fully qualified names of the modules to import.
    """
    return [*_SDK_MODULES, *build_staging.expected_proto_modules(layout)]


def import_failures(modules: Sequence[str], installed_root: Path) -> dict[str, str]:
    """Imports each module and reports the ones that fail or load from elsewhere.

    Args:
        modules: Fully qualified module names.
        installed_root: The virtualenv's site-packages directory.

    Returns:
        A mapping of module name to failure reason; empty when all pass.
    """
    failures: dict[str, str] = {}
    for name in modules:
        try:
            module = importlib.import_module(name)
        except Exception as err:
            failures[name] = f"{type(err).__name__}: {err}"
            continue
        module_file = getattr(module, "__file__", None)
        if module_file is None:
            failures[name] = "has no __file__ (namespace package?)"
            continue
        origin = Path(module_file).resolve()
        if not origin.is_relative_to(installed_root):
            failures[name] = f"loaded from {origin}, outside {installed_root}"
    return failures


def environment_failures() -> dict[str, str]:
    """Checks that xmanager is installed and every console script loads.

    Compatibility with the minimum `xmanager` version floor (`>=0.9.0rc1`) is
    enforced by `xmanager_cloud._version_guard` when `import_failures()` imports
    `xmanager_cloud`.

    Returns:
        A mapping of check name to failure reason; empty when all pass.
    """
    failures: dict[str, str] = {}
    try:
        installed = metadata.version("xmanager")
    except metadata.PackageNotFoundError:
        failures["xmanager"] = "must be installed (>=0.9.0rc1), but is missing"
    except KeyError:
        failures["xmanager"] = "installed distribution has no Version metadata"
    else:
        if not installed:
            failures["xmanager"] = "installed distribution has empty Version metadata"
    for name in _CONSOLE_SCRIPTS:
        failures.update(console_script_failures(name))
    return failures


def console_script_failures(name: str) -> dict[str, str]:
    """Checks that the console script `name` is registered and its target loads.

    Args:
        name: Console script name, such as `xmc`.

    Returns:
        `{"<name> console script": reason}` on failure; empty when it loads.
    """
    label = f"{name} console script"
    scripts = metadata.entry_points(group="console_scripts", name=name)
    if not scripts:
        return {label: "not registered"}
    try:
        next(iter(scripts)).load()
    except Exception as err:
        return {label: f"{type(err).__name__}: {err}"}
    return {}


def packaging_failures() -> dict[str, str]:
    """Checks that the installed distribution ships no unit test modules.

    Returns:
        `{"packaged tests": reason}` on failure; empty when no test module ships.
    """
    try:
        files = metadata.files(_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return {"packaged tests": f"{_DISTRIBUTION} is not installed"}
    if files is None:
        return {"packaged tests": f"{_DISTRIBUTION} has no RECORD file list"}
    shipped = sorted(
        str(path)
        for path in files
        if path.suffix == ".py" and build_staging.is_test_module(path.stem)
    )
    return {"packaged tests": ", ".join(shipped)} if shipped else {}


def version_failures() -> dict[str, str]:
    """Checks that ``xmanager_cloud.__version__`` matches installed metadata.

    Returns:
        ``{"xmanager_cloud.__version__": reason}`` on mismatch or missing
        export; empty when it matches ``importlib.metadata.version``.
    """
    label = "xmanager_cloud.__version__"
    try:
        expected = metadata.version(_DISTRIBUTION)
    except metadata.PackageNotFoundError:
        return {label: f"{_DISTRIBUTION} is not installed"}
    except KeyError:
        return {label: f"{_DISTRIBUTION} has no Version metadata"}
    if not expected:
        return {label: f"{_DISTRIBUTION} has empty Version metadata"}
    try:
        module = importlib.import_module("xmanager_cloud")
    except Exception as err:
        return {label: f"{type(err).__name__}: {err}"}
    actual = getattr(module, "__version__", None)
    if actual != expected:
        return {label: f"expected {expected!r}, got {actual!r}"}
    return {}


def main() -> int:
    """Runs the smoke check and prints a JSON summary.

    Returns:
        0 on success, 1 when a check fails, or 2 when the repository's proto or
        xdash sources cannot be found.
    """
    try:
        modules = modules_to_check(build_staging.resolve_source_layout(_PROJECT_DIR))
    except FileNotFoundError as err:
        print(json.dumps({"status": "error", "error": str(err)}, indent=2))
        return 2
    installed_root = Path(sysconfig.get_paths()["purelib"]).resolve()
    failures = {
        **import_failures(modules, installed_root),
        **environment_failures(),
        **packaging_failures(),
        **version_failures(),
    }
    summary = {"status": "failure" if failures else "success", "checked": len(modules)}
    print(json.dumps({**summary, "failures": failures}, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
