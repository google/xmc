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

"""Parallel container image building via Bazel and Docker loading."""

from __future__ import annotations

import logging
import os
import shutil
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import ClassVar

from test.e2e.lib.command import captured_text, run_cmd
from test.e2e.lib.config import E2EConfig
from test.e2e.lib.controller_installer import CONTROLLER_RELEASES

logger = logging.getLogger("xmc_e2e_runner")

_POSTGRES_MIGRATOR_PACKAGE = "internal/storage/postgres/migrations"
_DEFAULT_E2E_SERVICES: tuple[str, ...] = (
    "experiment_state_server",
    "xid_service",
    "health_service",
    "dashboard_service",
    "rod_data_provider",
    "actuator",
    "reconciler",
    "xmc_bridge",
    "ui",
    "postgres_migrator",
)
_VIZIER_IMAGE_TAG = "xmc-vizier:0.1.24"
_VIZIER_DOCKERFILE_DIR = os.path.join("test", "e2e", "testdata", "vizier")
HPO_TRIAL_IMAGE_TAG = "xmc-hpo-trial:e2e"
_HPO_TRIAL_DOCKERFILE_REL = os.path.join("test", "e2e", "testdata", "hpo_trial", "Dockerfile")


def resolve_service_spec(service: str) -> tuple[str, str, str]:
    """Resolves a service name into ``(bazel_package, bazel_target, docker_tag)``.

    Args:
        service: Service name or alias (e.g. ``"ui"``, ``"components"``, ``"actuator"``).

    Returns:
        Tuple of ``(bazel_package, bazel_target, docker_image_tag)``.

    Raises:
        ValueError: If ``service`` is empty or contains unsafe characters.
    """
    if not service or not all(c.isalnum() or c in "_-" for c in service):
        raise ValueError(
            f"Invalid service name '{service}'. Service names must only contain "
            "alphanumeric characters, underscores, or dashes."
        )
    target_svc = "xmc_bridge" if service == "components" else service
    pkg = _POSTGRES_MIGRATOR_PACKAGE if target_svc == "postgres_migrator" else f"cmd/{target_svc}"
    # UI frontend builder tags its image as ui-image:latest (cmd/ui/build_ui_oci.py).
    tag = "ui-image:latest" if target_svc.lower() == "ui" else f"{target_svc.lower()}_image:latest"
    return (pkg, f"{target_svc}_image_tarball", tag)


def resolve_service_specs(services: Sequence[str]) -> list[tuple[str, str, str]]:
    """Resolves and deduplicates service image specs while preserving order."""
    specs: list[tuple[str, str, str]] = []
    seen_pkgs: set[str] = set()
    for service in dict.fromkeys(services):
        spec = resolve_service_spec(service)
        if spec[0] in seen_pkgs:
            continue
        seen_pkgs.add(spec[0])
        specs.append(spec)
    return specs


def resolve_bazel_bin(workspace_root: str | os.PathLike[str]) -> Path:
    """Queries Bazel for the ``bazel-bin`` output directory path.

    Raises:
        RuntimeError: If Bazel returns an empty path.
    """
    bazel_bin_res = run_cmd(
        ["bazel", "info", "bazel-bin"],
        cwd=os.fspath(workspace_root),
        capture_output=True,
    )
    raw_bazel_bin = captured_text(bazel_bin_res.stdout).strip()
    if not raw_bazel_bin:
        raise RuntimeError("Failed to resolve bazel-bin path from Bazel.")
    return Path(raw_bazel_bin)


def resolve_tarball_path(
    bazel_bin: str | os.PathLike[str],
    pkg: str,
    target: str,
    *,
    workspace_root: str | os.PathLike[str] | None = None,
) -> Path:
    """Locates a built OCI tarball under ``bazel-bin`` or ``bazel-out`` fallback.

    Raises:
        FileNotFoundError: If the tarball cannot be found in either tree.
    """
    tar_path = Path(bazel_bin) / pkg / f"{target}.tar"
    if tar_path.is_file():
        return tar_path

    # Fallback: search under bazel-out/<config>/bin to handle platform transitions.
    if workspace_root is not None:
        bazel_out = Path(workspace_root) / "bazel-out"
        if bazel_out.is_dir():
            candidates = list(bazel_out.glob(f"*/bin/{pkg}/{target}.tar"))
            if candidates:
                return candidates[0]

    raise FileNotFoundError(
        f"Could not find built image tarball for {pkg}:{target}. "
        f"Expected at {tar_path} or under bazel-out/."
    )


def build_and_load_service_images(
    specs: Sequence[tuple[str, str, str]],
    workspace_root: str | os.PathLike[str],
    *,
    extra_targets: Sequence[str] = (),
    parallel_load: bool = False,
) -> list[str]:
    """Builds Bazel OCI image tarballs and loads them into the local Docker daemon."""
    if not specs and not extra_targets:
        return []
    root = os.fspath(workspace_root)
    bazel_targets = [f"//{pkg}:{target}" for pkg, target, _ in specs] + list(extra_targets)
    run_cmd(["bazel", "build", *bazel_targets], cwd=root)
    if not specs:
        return []

    bazel_bin = resolve_bazel_bin(root)

    def _load_one(spec: tuple[str, str, str]) -> None:
        pkg, target, _ = spec
        tar_path = resolve_tarball_path(bazel_bin, pkg, target, workspace_root=root)
        run_cmd(["docker", "load", "-i", str(tar_path)])

    if parallel_load:
        with ThreadPoolExecutor() as executor:
            list(executor.map(_load_one, specs))
    else:
        for spec in specs:
            _load_one(spec)

    return [tag for _, _, tag in specs]


_HPO_SERVICE_SPEC: tuple[str, str, str] = resolve_service_spec("study_controller")
_INGESTION_GATEWAY_SERVICE_SPEC: tuple[str, str, str] = resolve_service_spec("ingestion_gateway")


def _get_service_specs() -> list[tuple[str, str, str]]:
    """Generates Bazel package, target, and image tag specifications."""
    return resolve_service_specs(_DEFAULT_E2E_SERVICES)


class ImageBuilder:
    """Builds and tags OCI container images via Bazel and Docker."""

    _SERVICES: ClassVar[list[tuple[str, str, str]]] = _get_service_specs()
    _EXTRA_BUILD_TARGETS: ClassVar[list[str]] = [
        "//api/protos/experiment:experiment_messages_descriptor",
        "//api/protos/xid:xid_messages_descriptor",
        "//internal/storage/spanner/migrations:migrations",
        *(f"//test/e2e/manifests:{release.manifest_target}" for release in CONTROLLER_RELEASES),
    ]

    def __init__(
        self,
        config: E2EConfig,
        include_hpo: bool = False,
        include_hpo_bayesian: bool = False,
    ) -> None:
        self.cfg = config
        self.include_hpo = include_hpo or include_hpo_bayesian
        self.include_hpo_bayesian = include_hpo_bayesian

    def _active_services(self) -> list[tuple[str, str, str]]:
        """Returns the Bazel service image specs enabled for this build."""
        services = list(self._SERVICES)
        if self.include_hpo:
            services.append(_HPO_SERVICE_SPEC)
        if self.include_hpo_bayesian:
            services.append(_INGESTION_GATEWAY_SERVICE_SPEC)
        return services

    def _expected_image_tags(self) -> list[str]:
        """Returns all image tags expected by KinD for this build configuration."""
        tags = [tag for _, _, tag in self._active_services()]
        if self.include_hpo:
            tags.append(_VIZIER_IMAGE_TAG)
        return tags

    def _is_ui_dist_stale(self, ui_dir: str, index_html: str) -> bool:
        """Determines whether the pre-compiled UI bundle is stale compared to source files.

        Compares the modification time (`mtime`) of `dist/browser/index.html` against
        all frontend source files (`.ts`, `.html`, `.scss`, etc.) in `ui_dir`.

        Exclusions & Guards:
          - Ignores Bazel metadata (`BUILD.bazel`), Python helper scripts, and artifact
            directories (`node_modules`, `dist`, `.angular`, `.git`, `build_tmp`).
          - Tracks visited directories via `os.path.realpath` to safely handle circular
            symlinks without infinite recursion.
          - Returns True (stale) if `index.html` is missing, unreadable, or if any source
            file is newer than `index.html`.
        """
        try:
            dist_mtime = os.path.getmtime(index_html)
        except OSError:
            return True

        ignored_dirs = {"node_modules", ".angular", "dist", ".git", "build_tmp", "__pycache__"}
        ignored_files = {"BUILD.bazel", "BUILD"}
        visited = set()
        for root, dirs, files in os.walk(ui_dir, followlinks=True):
            # Guard against circular symlink loops.
            real_root = os.path.realpath(root)
            if real_root in visited:
                dirs[:] = []
                continue
            visited.add(real_root)
            filtered_dirs = []
            for d in dirs:
                if d in ignored_dirs:
                    continue
                real_dir_path = os.path.realpath(os.path.join(root, d))
                if any(ignored in real_dir_path.split(os.sep) for ignored in ignored_dirs):
                    continue
                filtered_dirs.append(d)
            dirs[:] = filtered_dirs
            for file in files:
                if file.endswith(".py") or file in ignored_files:
                    continue
                file_path = os.path.join(root, file)
                try:
                    if os.path.getmtime(file_path) > dist_mtime:
                        return True
                except OSError:
                    continue
        return False

    def _needs_npm_install(self, install_sentinel: str, ui_dir: str) -> bool:
        """Checks whether UI npm dependencies are missing or older than package manifests."""
        if not os.path.isfile(install_sentinel):
            return True
        try:
            installed_time = os.path.getmtime(install_sentinel)
            return any(
                os.path.isfile(p) and os.path.getmtime(p) > installed_time
                for p in (
                    os.path.join(ui_dir, "package-lock.json"),
                    os.path.join(ui_dir, "package.json"),
                )
            )
        except OSError:
            return True

    def _run_host_ui_build(self, ui_dir: str, node_modules_dir: str, install_sentinel: str) -> None:
        """Installs UI dependencies if stale and compiles the production Angular bundle."""
        if self._needs_npm_install(install_sentinel, ui_dir):
            logger.info("=== [UI] Installing npm dependencies... ===")
            run_cmd(["npm", "ci", "--legacy-peer-deps"], cwd=ui_dir)
            try:
                os.makedirs(node_modules_dir, exist_ok=True)
                with open(install_sentinel, "w", encoding="utf-8") as f:
                    f.write("ok")
            except OSError as e:
                logger.warning(
                    "[UI] Failed to write npm install sentinel %s: %s", install_sentinel, e
                )

        run_cmd(["npx", "ng", "build", "--configuration", "production"], cwd=ui_dir)
        logger.info("=== [UI] Successfully pre-compiled Angular UI on host ===")

    def _maybe_precompile_ui(self) -> None:
        """Pre-compiles the Angular UI on the host machine to accelerate OCI packaging."""
        ui_dir = os.path.join(self.cfg.workspace_root, "cmd", "ui")
        index_html = os.path.join(ui_dir, "dist", "browser", "index.html")

        # 1. Check if existing pre-compiled bundle exists and verify freshness.
        if os.path.isfile(index_html):
            if not self._is_ui_dist_stale(ui_dir, index_html):
                logger.info(
                    "=== [UI] Pre-compiled Angular UI bundle already exists and is up-to-date ==="
                )
                return
            logger.info("=== [UI] UI source files modified since last build. Recompiling... ===")
            try:
                shutil.rmtree(os.path.join(ui_dir, "dist"))
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("[UI] Failed to remove stale dist directory: %s", e)

        # 2. Skip host compilation if Node.js toolchain is not available on host.
        if not (shutil.which("node") and shutil.which("npm") and shutil.which("npx")):
            logger.info(
                "=== [UI] Node.js toolchain not found on host. Falling back to containerized"
                " build ==="
            )
            return

        logger.info("=== [UI] Compiling Angular UI on host with local node/npm ===")
        node_modules_dir = os.path.join(ui_dir, "node_modules")
        install_sentinel = os.path.join(node_modules_dir, ".install-success")
        try:
            self._run_host_ui_build(ui_dir, node_modules_dir, install_sentinel)
        except Exception as e:
            # 5. Clean up failed dist directory to force clean containerized Docker fallback.
            logger.warning(
                "[UI] Host compilation failed (%s). Falling back to containerized build...", e
            )
            try:
                shutil.rmtree(os.path.join(ui_dir, "dist"))
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.warning("[UI] Failed to clean up failed dist directory: %s", e)

    def build_all(self) -> list[str]:
        """Builds all backend and frontend images and loads them into Docker.

        Execution flow:
          1. Host Pre-compilation: Triggers `_maybe_precompile_ui()` to build the
             Angular bundle on the host if Node.js is present.
          2. Parallel Bazel Build: Invokes `bazel build` on all backend service
             targets and `//cmd/ui:ui_image_tarball` concurrently. If the UI was
             pre-compiled, `ui_image_tarball` builds as a fast 2-second Nginx image.
          3. Docker Ingestion: Queries `bazel-bin` and loads all generated OCI tarballs
             into the local Docker daemon via `docker load`.
        """
        if self.cfg.skip_build:
            logger.info("=== [Bazel] Skipping image builds (--skip-build set) ===")
            return self._expected_image_tags()

        # Step 1: Pre-compile Angular UI bundle on the host (if Node.js is present).
        self._maybe_precompile_ui()

        # Step 2 & 3: Build OCI images and prerequisites in parallel, then load tarballs into Docker.
        services = self._active_services()
        logger.info("=== [Bazel] Building OCI images and test prerequisites in parallel ===")
        images = build_and_load_service_images(
            services,
            self.cfg.workspace_root,
            extra_targets=self._EXTRA_BUILD_TARGETS,
        )

        # Step 4: Build dev-only Vizier fixture via Docker when HPO is enabled.
        if self.include_hpo:
            vizier_dir = os.path.join(self.cfg.workspace_root, _VIZIER_DOCKERFILE_DIR)
            run_cmd(["docker", "build", "-t", _VIZIER_IMAGE_TAG, vizier_dir])
            images.append(_VIZIER_IMAGE_TAG)

        # Step 5: Build measured HPO trial SDK image (pushed to in-KinD registry by HpoDeployer).
        if self.include_hpo_bayesian:
            trial_df = os.path.join(self.cfg.workspace_root, _HPO_TRIAL_DOCKERFILE_REL)
            run_cmd(
                [
                    "docker",
                    "build",
                    "-t",
                    HPO_TRIAL_IMAGE_TAG,
                    "-f",
                    trial_df,
                    self.cfg.workspace_root,
                ]
            )

        return images
