#!/usr/bin/env python3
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

"""Installation script for XManager Cloud (`xmanager-cloud`) and local SDKs via pip.

Creates or reuses a virtual environment, installs optional example requirements
files, installs `xmanager` and the local `sdks/python/xmanager-cloud` package
(which compiles fresh local `api/protos` via `setup.py`), and installs local
`sdks/python/xdash` and `sdks/python/xmc` in editable mode.
"""

import argparse
import io
import os
import shutil
import subprocess
import sys
import venv
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import MappingProxyType

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_XMANAGER_SPEC = "xmanager>=0.9.0rc1"
XMANAGER_CLOUD_SDK_DIR = Path("sdks") / "python" / "xmanager-cloud"

# Upper bounds keep proto descriptor registration and protobuf runtime compatible:
# - googleapis-common-protos<1.75.4 avoids the 1.75.4 operations_proto.proto /
#   operations_proto_pb2 DescriptorPool registration conflict when importing
#   modules compiled against google/longrunning/operations.proto (see 941b7b7325).
# - protobuf<7.0.0 keeps the environment on protobuf 6.x (matching xmanager)
#   and ensures compatibility with xmc-metrics (sdks/python/xmc), whose
#   generated metrics_pb2 requires protobuf>=5.29.6.
RUNTIME_DEPENDENCIES = (
    "absl-py>=2.1.0",
    "google-auth>=2.28.0",
    "googleapis-common-protos>=1.63.0,<1.75.4",
    "grpcio>=1.70.0",
    "protobuf>=5.29.6,<7.0.0",
    "python-dotenv>=1.0.0",
    "requests>=2.32.0",
)

VERIFIED_MODULES = (
    "xmanager",
    "xm_cloud",
    "xm_cloud.experiment",
    "xm_cloud.executor",
    "xm_cloud.packaging.router",
    "xmanager.xm_cloud",
    "xmanager_cloud",
    "xmanager_cloud.experiment_state_server.experiment_state_api",
    "xmanager_cloud.experiment_state_server.proto.api_pb2",
    "xmanager_cloud.xid_service.proto.api_pb2",
    "xmanager_cloud.dashboard_service.proto.dashboard_service_pb2",
    "xmanager_cloud.dashboard_service.proto.messages_pb2",
    "xdash",
    "xdash.auth",
)

# Local repository SDKs installed in editable mode, keyed by top-level import name.
# Each must resolve from its repository directory, never from a same-named copy
# bundled by another distribution (see verify_sdk_provenance). Today only `xdash` is
# actually shadowed (by the xmanager wheel) and imported on the launcher side; `xmc` is
# guarded for future-proofing. It is provenance-checked but not import-verified,
# because no launcher-side code imports it (its editable install compiles its own
# `xmc._protos.metrics_pb2`, see sdks/python/xmc/setup.py).
LOCAL_SDKS: Mapping[str, Path] = MappingProxyType(
    {
        "xdash": Path("sdks") / "python" / "xdash",
        "xmc": Path("sdks") / "python" / "xmc",
    }
)

# Defensive: marks the origin line so any stdout noise at interpreter startup (e.g. from a
# site-wide `sitecustomize`, which `-I` does not disable) cannot be mistaken for it.
_MODULE_ORIGIN_MARKER = "XMC_MODULE_ORIGIN="
# Prints the marked origin file of the module named in argv[1] (empty if absent).
_MODULE_ORIGIN_SNIPPET = (
    "import importlib.util, sys; "
    "spec = importlib.util.find_spec(sys.argv[1]); "
    f"print('{_MODULE_ORIGIN_MARKER}' + (spec.origin if spec and spec.origin else ''))"
)


class SdkShadowedError(RuntimeError):
    """Raised when a local SDK resolves outside its repository directory."""


def error_exit(msg: str) -> None:
    """Print error message to stderr and exit.

    Args:
        msg: Error message to display.

    Raises:
        SystemExit: Always raised with status 1.
    """
    sys.stderr.write(f"Error: {msg}\n")
    sys.exit(1)


def resolve_xmanager_spec(version: str) -> str:
    """Resolve the pip package requirement specifier for xmanager.

    Args:
        version: Optional version tag, version specifier (e.g. '>=0.8.5.post1,<0.9'),
            or full PEP 508 requirement string.

    Returns:
        A pip requirement string such as 'xmanager==0.8.5.post1' or
        'xmanager>=0.8.5.post1,<0.9.0'.
    """
    cleaned = version.strip()
    if not cleaned:
        return DEFAULT_XMANAGER_SPEC
    if cleaned.lower().startswith("xmanager"):
        return cleaned
    if cleaned.startswith(("==", ">=", "<=", "~=", "!=", ">", "<")):
        return f"xmanager{cleaned}"
    return f"xmanager=={cleaned}"


def parse_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments.

    Args:
        args: Optional raw argument list.

    Returns:
        Parsed arguments Namespace.
    """
    default_venv = os.environ.get("VENV_DIR", "./venv")
    default_version = os.environ.get("XMANAGER_VERSION", "")

    parser = argparse.ArgumentParser(
        description=(
            "Install XManager CLI from PyPI and compile local XMC API protos "
            "into the virtual environment."
        )
    )
    parser.add_argument(
        "--venv",
        default=default_venv,
        help="Virtual environment target directory (default: ./venv)",
    )
    parser.add_argument(
        "--xmanager-version",
        default=default_version,
        help=(
            "Optional xmanager version (e.g. 0.8.5.post1), specifier (e.g. '>=0.8.5.post1,<0.9'), "
            "or full requirement (e.g. 'xmanager @ git+https://github.com/google-deepmind/xmanager@main'). "
            f"Defaults to XMANAGER_VERSION env var or '{DEFAULT_XMANAGER_SPEC}'."
        ),
    )
    parser.add_argument(
        "-r",
        "--requirements",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "Optional requirements file to install before applying xmanager and "
            "runtime dependency pins (repeatable)."
        ),
    )
    return parser.parse_args(args)


def setup_virtualenv(venv_dir: Path) -> Path:
    """Create virtual environment if it does not exist.

    Args:
        venv_dir: Path to virtual environment directory.

    Returns:
        Path to python executable inside virtual environment.
    """
    venv_python = venv_dir / "bin" / "python3"
    if not venv_python.exists() and not (venv_dir / "bin" / "python").exists():
        sys.stdout.write(f"Creating virtual environment at {venv_dir}...\n")
        venv.create(venv_dir, with_pip=True)

    if not venv_python.exists():
        venv_python = venv_dir / "bin" / "python"
    return venv_python


def install_xmanager_package(
    venv_python: Path,
    xmanager_spec: str,
    requirements: Sequence[str | Path] = (),
    repo_root: Path = REPO_ROOT,
) -> None:
    """Upgrade pip, install optional requirements, xmanager, and local xmanager-cloud.

    Args:
        venv_python: Path to virtualenv python executable.
        xmanager_spec: Pip package requirement specifier for xmanager.
        requirements: Optional sequence of requirements.txt paths to install first.
        repo_root: Root directory of the XMC repository containing sdks/.
    """
    sys.stdout.write("Upgrading pip...\n")
    subprocess.run(
        [str(venv_python), "-m", "pip", "install", "--upgrade", "pip"],
        check=True,
    )
    for req_path in requirements:
        sys.stdout.write(f"Installing requirements from {req_path}...\n")
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "-r", str(req_path)],
            check=True,
        )
    packages: list[str] = [xmanager_spec, *RUNTIME_DEPENDENCIES]
    xmanager_cloud_dir = repo_root / XMANAGER_CLOUD_SDK_DIR
    if not xmanager_cloud_dir.is_dir():
        error_exit(f"Local xmanager-cloud directory not found: {xmanager_cloud_dir}")
    packages.append(str(xmanager_cloud_dir))
    sys.stdout.write(
        f"Installing {xmanager_spec}, local xmanager-cloud, and runtime dependencies via pip...\n"
    )
    subprocess.run(
        [
            str(venv_python),
            "-m",
            "pip",
            "install",
            *packages,
        ],
        check=True,
    )


def resolve_venv_site_packages(venv_python: Path) -> Path:
    """Resolve the purelib site-packages directory in the virtualenv.

    Args:
        venv_python: Path to virtualenv python executable.

    Returns:
        Path to the virtualenv's purelib site-packages directory.
    """
    res = subprocess.run(
        [
            str(venv_python),
            "-I",
            "-c",
            "import sysconfig; print(sysconfig.get_paths()['purelib'])",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    lines = res.stdout.strip().splitlines()
    if not lines or not lines[-1].strip():
        error_exit(f"Could not resolve site-packages directory for {venv_python}.")
    return Path(lines[-1].strip())


def cleanup_stale_bundled_packages(site_packages: Path, repo_root: Path = REPO_ROOT) -> None:
    """Remove non-editable `xdash` directory so editable `sdks/python/xdash` resolves first.

    Installing `xmanager-cloud` stages a copy of `xdash` into `site-packages/xdash`.
    Removing that copy before editable-installing `LOCAL_SDKS` ensures local edits
    under `sdks/python/xdash` take effect immediately and pass provenance checks.
    """
    stale_xdash = site_packages / "xdash"
    local_xdash = repo_root / LOCAL_SDKS["xdash"]
    if local_xdash.is_dir() and stale_xdash.is_dir() and not stale_xdash.is_symlink():
        sys.stdout.write(f"Removing bundled xdash copy from {stale_xdash}...\n")
        shutil.rmtree(stale_xdash)


def install_local_sdks(venv_python: Path, repo_root: Path = REPO_ROOT) -> None:
    """Install local repository SDKs into the virtualenv in editable mode.

    Installs every `LOCAL_SDKS` directory present under repo_root with --no-deps in
    editable mode so the SDKs are available to users and callers of
    install_xmanager.py.

    Args:
        venv_python: Path to virtualenv python executable.
        repo_root: Root directory of the XMC repository containing sdks/.
    """
    for package, rel_dir in LOCAL_SDKS.items():
        sdk_dir = repo_root / rel_dir
        if not sdk_dir.is_dir():
            continue
        sys.stdout.write(f"Installing local {package} SDK from {sdk_dir} into virtualenv...\n")
        subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--no-deps", "-e", str(sdk_dir)],
            check=True,
        )


def resolve_module_origin(venv_python: Path, module: str) -> Path | None:
    """Resolve the file a module would be loaded from inside the virtualenv.

    Runs in isolated mode (-I, implying -E -s -P) so that a caller's PYTHONPATH or
    working directory (e.g. running from `sdks/python`) cannot mask what the
    virtualenv itself resolves; `.pth` / editable finders still load. Only the
    marker-prefixed stdout line is parsed, defensively ignoring any startup noise.

    Args:
        venv_python: Path to virtualenv python executable.
        module: Importable module name (e.g. "xdash").

    Returns:
        The resolved module origin path, or None if the module cannot be found.
    """
    result = subprocess.run(
        [str(venv_python), "-I", "-c", _MODULE_ORIGIN_SNIPPET, module],
        check=True,
        capture_output=True,
        text=True,
    )
    marked = [
        line.removeprefix(_MODULE_ORIGIN_MARKER).strip()
        for line in result.stdout.splitlines()
        if line.startswith(_MODULE_ORIGIN_MARKER)
    ]
    origin = marked[-1] if marked else ""
    return Path(origin) if origin else None


def check_sdk_provenance(module: str, origin: Path | None, expected_dir: Path) -> None:
    """Ensure a module resolves from within its expected local SDK directory.

    Args:
        module: Importable module name.
        origin: Resolved module origin, or None if the module was not found.
        expected_dir: Directory the module must be loaded from.

    Raises:
        SdkShadowedError: If the module is missing or resolves outside expected_dir.
    """
    if origin is None:
        raise SdkShadowedError(f"{module} is not importable; expected it under {expected_dir}")
    if not origin.resolve().is_relative_to(expected_dir.resolve()):
        raise SdkShadowedError(
            f"{module} resolved to {origin}, expected under {expected_dir} "
            "(stale copy bundled by another distribution?)"
        )


def verify_sdk_provenance(venv_python: Path, repo_root: Path = REPO_ROOT) -> None:
    """Verify every installed local SDK is loaded from the repository checkout.

    Guards against another distribution (e.g. the xmanager wheel) shipping a
    same-named top-level package that silently shadows the editable install.

    Args:
        venv_python: Path to virtualenv python executable.
        repo_root: Root directory of the XMC repository containing sdks/.

    Raises:
        SdkShadowedError: If any present local SDK resolves outside repo_root.
    """
    sys.stdout.write("Verifying local SDK provenance...\n")
    for package, rel_dir in LOCAL_SDKS.items():
        expected_dir = repo_root / rel_dir
        if not expected_dir.is_dir():
            continue
        check_sdk_provenance(package, resolve_module_origin(venv_python, package), expected_dir)


def verify_imports(venv_python: Path) -> None:
    """Verify that xmanager and compiled xmanager_cloud modules import cleanly.

    Args:
        venv_python: Path to virtualenv python executable.
    """
    sys.stdout.write("Verifying imports...\n")
    for mod in VERIFIED_MODULES:
        subprocess.run(
            [str(venv_python), "-c", f"import {mod}"],
            check=True,
        )


def main(raw_args: list[str] | None = None) -> None:
    """Main execution function for install_xmanager script.

    Args:
        raw_args: Optional CLI arguments list for parameter overrides.
    """
    args = parse_args(raw_args)
    venv_dir = Path(args.venv).resolve()
    xmanager_spec = resolve_xmanager_spec(args.xmanager_version)

    sys.stdout.write("=== Configuration ===\n")
    sys.stdout.write(f"XManager Package: {xmanager_spec}\n")
    sys.stdout.write(f"Local SDK:        {REPO_ROOT / XMANAGER_CLOUD_SDK_DIR}\n")
    sys.stdout.write(f"Venv Target:      {venv_dir}\n")
    sys.stdout.write("=====================\n")

    venv_python = setup_virtualenv(venv_dir)
    install_xmanager_package(venv_python, xmanager_spec, args.requirements, REPO_ROOT)
    cleanup_stale_bundled_packages(resolve_venv_site_packages(venv_python), REPO_ROOT)
    install_local_sdks(venv_python, REPO_ROOT)
    # Provenance runs first: a shadowed SDK would otherwise fail verify_imports with a
    # bare CalledProcessError instead of the actionable SdkShadowedError message.
    try:
        verify_sdk_provenance(venv_python, REPO_ROOT)
    except SdkShadowedError as err:
        error_exit(str(err))
    verify_imports(venv_python)

    sys.stdout.write("==================================================\n")
    sys.stdout.write("Installation complete!\n")
    sys.stdout.write("To activate the virtual environment, run:\n")
    sys.stdout.write(f"  source {venv_dir}/bin/activate\n")
    sys.stdout.write("Then sign in to your XMC deployment as yourself:\n")
    sys.stdout.write("  xmanager login\n")
    sys.stdout.write("==================================================\n")


if __name__ == "__main__":
    # Line-buffer progress output so it interleaves with pip subprocess output in CI logs
    # (stdout is block-buffered when piped, which reorders the log).
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    main()
