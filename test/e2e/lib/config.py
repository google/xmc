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

"""Configuration data models and CLI parsing for E2E orchestration."""

from __future__ import annotations

import argparse
import dataclasses
import enum
import logging
import os
import shutil
import tempfile
import time
import uuid

from tools.common.tool_utils import (
    PROFILE_STATUS_PREVIEW,
    PROFILE_STATUS_STABLE,
    add_allow_preview_profile_flag,
    kube_context_for_cluster,
    read_profile_release_status,
    resolve_str_option,
)

logger = logging.getLogger("xmc_e2e_runner")

# Centralized Default Test Credentials and User Personas
DEFAULT_ADMIN_USER = "admin@xmc.local"
DEFAULT_ADMIN_PASSWORD = "password123"
DEFAULT_VIEWER_USER = "viewer@xmc.local"
DEFAULT_VIEWER_PASSWORD = "password123"
DEFAULT_UNAUTHORIZED_USER = "unauthorized@xmc.local"
DEFAULT_UNAUTHORIZED_PASSWORD = "password123"
DEFAULT_STUDY_CONTROLLER_USER = "study-controller@xmc.local"
DEFAULT_STUDY_CONTROLLER_PASSWORD = "password123"

# HPO opt-in preview profile and default test script paths
HPO_PREVIEW_PROFILE = "stable-2026b"
DEFAULT_HPO_TEST_SCRIPT_REL = os.path.join("test", "e2e", "test_hpo_e2e.py")
DEFAULT_HPO_CHART_TEST_SCRIPT_REL = os.path.join("test", "e2e", "test_hpo_chart_e2e.py")

# Developer / Admin alias
DEFAULT_DEV_EMAIL = DEFAULT_ADMIN_USER
DEFAULT_DEV_PASSWORD = DEFAULT_ADMIN_PASSWORD

# Default Endpoints and OIDC Configuration
DEFAULT_BASE_URL = os.environ.get("XMC_BASE_URL", "http://localhost:8080")
DEFAULT_DEX_URL = os.environ.get("XMC_DEX_URL", "http://localhost:5556")
DEFAULT_DEX_CLIENT_ID = "xmc-client"
DEFAULT_DEX_CLIENT_SECRET = "xmc-client-secret"


@dataclasses.dataclass(frozen=True)
class PostgresE2EConfig:
    """Connection and provisioning settings for the in-KinD PostgreSQL instance."""

    host: str = "postgres-service.xmc.svc.cluster.local"
    port: int = 5432
    user: str = "xmc"
    password: str = "e2e-postgres-password"
    ess_database: str = "xmc_ess"
    xid_database: str = "xmc_xid"
    ssl_mode: str = "disable"

    @classmethod
    def from_env(cls) -> PostgresE2EConfig:
        """Builds PostgreSQL settings from XMC_E2E_POSTGRES_* env vars with defaults."""
        defaults = cls()
        raw_port = os.environ.get("XMC_E2E_POSTGRES_PORT")
        return cls(
            host=os.environ.get("XMC_E2E_POSTGRES_HOST") or defaults.host,
            port=int(raw_port) if raw_port else defaults.port,
            user=os.environ.get("XMC_E2E_POSTGRES_USER") or defaults.user,
            password=os.environ.get("XMC_E2E_POSTGRES_PASSWORD") or defaults.password,
            ess_database=os.environ.get("XMC_E2E_POSTGRES_ESS_DATABASE") or defaults.ess_database,
            xid_database=os.environ.get("XMC_E2E_POSTGRES_XID_DATABASE") or defaults.xid_database,
            ssl_mode=os.environ.get("XMC_E2E_POSTGRES_SSL_MODE") or defaults.ssl_mode,
        )


class DatabaseBackend(str, enum.Enum):
    """Database backend used by the XMC stack under test."""

    SPANNER = "spanner"
    POSTGRES = "postgres"


# TODO: Decouple virtualenv provisioning from test execution and make dependencies
# parametrizable (e.g., via E2EConfig, requirements files, or a dedicated
# EnvironmentProvisioner) instead of hardcoding a static global list here. Different
# E2E test tiers (e.g., Tier 1 UI vs Tier 2 example workloads) may require distinct
# dependency sets.
class E2ETier(str, enum.Enum):
    """Execution tier determining virtualenv dependency set."""

    UI = "ui"
    WORKLOAD = "workload"


E2E_UI_VENV_DEPENDENCIES: list[str] = [
    "playwright",
    "requests",
]

E2E_WORKLOAD_VENV_DEPENDENCIES: list[str] = [
    "playwright",
    "requests",
    "grpcio",
    "protobuf",
    "absl-py",
    "python-dotenv",
    "google-auth",
]

# Default Tier-1 UI dependency set
E2E_VENV_DEPENDENCIES: list[str] = E2E_UI_VENV_DEPENDENCIES


def resolve_kind_binary(explicit_bin: str | None = None) -> str:
    """Resolves kind binary from explicit arg, KIND_BIN env, or PATH."""
    if explicit_bin:
        return os.path.expanduser(explicit_bin)

    env_bin = os.environ.get("KIND_BIN")
    if env_bin and os.path.isfile(os.path.expanduser(env_bin)):
        return os.path.expanduser(env_bin)

    which_bin = shutil.which("kind")
    if which_bin and os.path.isfile(which_bin):
        return which_bin

    raise FileNotFoundError(
        "Failed to locate 'kind' executable. Please ensure kind is installed in $PATH, "
        "set $KIND_BIN, or pass --kind-bin."
    )


@dataclasses.dataclass
class E2EConfig:
    """Configuration options for the E2E test lifecycle."""

    project_id: str
    spanner_instance: str
    cluster_name: str
    kind_bin: str
    workspace_root: str
    screenshots_dir: str
    kind_node_image: str = ""
    keep_cluster: bool = False
    skip_build: bool = False
    test_script: str | None = None
    tier: E2ETier = E2ETier.UI
    db_backend: DatabaseBackend = DatabaseBackend.SPANNER
    postgres: PostgresE2EConfig = dataclasses.field(default_factory=PostgresE2EConfig.from_env)
    ess_db: str = ""
    xid_db: str = ""
    temp_dir: str = ""
    hpo: bool = False
    hpo_chart: bool = False
    hpo_bayesian: bool = False
    allow_preview_profile: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.tier, str):
            self.tier = E2ETier(self.tier)
        if isinstance(self.db_backend, str):
            self.db_backend = DatabaseBackend(self.db_backend)
        flags = [
            f
            for f, on in (
                ("--hpo", self.hpo),
                ("--hpo-chart", self.hpo_chart),
                ("--hpo-bayesian", self.hpo_bayesian),
            )
            if on
        ]
        if len(flags) > 1:
            raise ValueError(f"Cannot enable {' and '.join(flags)} simultaneously.")
        if self.hpo_enabled:
            self.tier = E2ETier.WORKLOAD
            if not self.test_script:
                default_script_rel = (
                    DEFAULT_HPO_CHART_TEST_SCRIPT_REL
                    if self.hpo_chart
                    else DEFAULT_HPO_TEST_SCRIPT_REL
                )
                self.test_script = os.path.join(self.workspace_root, default_script_rel)
        ts = int(time.time())  # noqa: TID251
        suffix = uuid.uuid4().hex[:6]
        if not self.ess_db:
            self.ess_db = (
                self.postgres.ess_database
                if self.db_backend == DatabaseBackend.POSTGRES
                else f"e2e-ess-{ts}-{suffix}"
            )
        if not self.xid_db:
            self.xid_db = (
                self.postgres.xid_database
                if self.db_backend == DatabaseBackend.POSTGRES
                else f"e2e-xid-{ts}-{suffix}"
            )
        if not self.temp_dir:
            self.temp_dir = os.path.join(tempfile.gettempdir(), f"xmc_e2e_{suffix}")

    @property
    def kube_context(self) -> str:
        return kube_context_for_cluster(self.cluster_name)

    @property
    def hpo_enabled(self) -> bool:
        """Returns whether any opt-in HPO scenario is active."""
        return self.hpo or self.hpo_chart or self.hpo_bayesian

    @property
    def venv_dependencies(self) -> list[str]:
        if self.tier == E2ETier.WORKLOAD:
            return list(E2E_WORKLOAD_VENV_DEPENDENCIES)
        return list(E2E_UI_VENV_DEPENDENCIES)


def profile_release_status(workspace_root: str, profile: str = HPO_PREVIEW_PROFILE) -> str:
    """Reads the release ``status`` from ``deploy/profiles/<profile>/profile.yaml``."""
    profile_yaml = os.path.join(workspace_root, "deploy", "profiles", profile, "profile.yaml")
    if not os.path.isfile(profile_yaml):
        return PROFILE_STATUS_PREVIEW if profile == HPO_PREVIEW_PROFILE else PROFILE_STATUS_STABLE
    return read_profile_release_status(profile_yaml)


def check_preview_profile_opt_in(
    *,
    hpo: bool = False,
    hpo_chart: bool = False,
    hpo_bayesian: bool = False,
    allow_preview_profile: bool,
    workspace_root: str,
) -> None:
    """Refuses preview profile ``stable-2026b`` without ``--allow-preview-profile``."""
    status = profile_release_status(workspace_root, HPO_PREVIEW_PROFILE)
    if not (hpo or hpo_chart or hpo_bayesian) or status != PROFILE_STATUS_PREVIEW:
        return
    caveat = "it is not released and may change incompatibly before release"
    if not allow_preview_profile:
        flag = "--hpo-chart" if hpo_chart else ("--hpo-bayesian" if hpo_bayesian else "--hpo")
        raise ValueError(
            f"Refusing to deploy preview profile {HPO_PREVIEW_PROFILE}: {caveat}. "
            f"Pass --allow-preview-profile with {flag} to proceed."
        )
    logger.warning("Deploying preview profile (%s); %s.", HPO_PREVIEW_PROFILE, caveat)


def validate_preview_profile_access(config: E2EConfig) -> None:
    """Validates preview profile opt-in for an ``E2EConfig`` instance."""
    check_preview_profile_opt_in(
        hpo=config.hpo,
        hpo_chart=config.hpo_chart,
        hpo_bayesian=config.hpo_bayesian,
        allow_preview_profile=config.allow_preview_profile,
        workspace_root=config.workspace_root,
    )


def parse_args(args: list[str] | None = None) -> E2EConfig:
    """Parses command-line arguments and environment variables into E2EConfig."""
    parser = argparse.ArgumentParser(
        description="Non-Agentic Headless KinD E2E Runner for XMC",
    )
    parser.add_argument(
        "--project-id",
        default=resolve_str_option(
            os.environ.get("GCP_E2E_PROJECT_ID"),
            os.environ.get("GCP_PROJECT_ID"),
            default="xmc-project",
        ),
        help="GCP Project ID hosting Spanner instance (default: $GCP_E2E_PROJECT_ID or xmc-project)",
    )
    parser.add_argument(
        "--spanner-instance",
        default=resolve_str_option(
            os.environ.get("GCP_E2E_SPANNER_INSTANCE"),
            os.environ.get("SPANNER_INSTANCE"),
            default="xmc-e2e",
        ),
        help="Spanner instance name (default: $GCP_E2E_SPANNER_INSTANCE or xmc-e2e)",
    )
    parser.add_argument(
        "--cluster-name",
        default=os.environ.get("KIND_CLUSTER_NAME", "xmc-e2e"),
        help="KinD cluster name (default: $KIND_CLUSTER_NAME or xmc-e2e)",
    )
    parser.add_argument(
        "--kind-bin",
        default=None,
        help="Path to kind executable (default: resolved from KIND_BIN, PATH, or candidate locations)",
    )
    parser.add_argument(
        "--workspace-root",
        default=os.environ.get(
            "WORKSPACE_ROOT",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")),
        ),
        help="Workspace root directory path",
    )
    parser.add_argument(
        "--screenshots-dir",
        default=os.environ.get(
            "XMC_SCREENSHOTS_DIR",
            os.path.abspath("e2e-screenshots"),
        ),
        help="Directory to save Playwright test screenshot artifacts",
    )
    parser.add_argument(
        "--kind-node-image",
        default=os.environ.get("XMC_KIND_NODE_IMAGE", ""),
        help="Custom KinD node container image (default: $XMC_KIND_NODE_IMAGE or upstream default)",
    )
    parser.add_argument(
        "--keep-cluster",
        action="store_true",
        help="Keep KinD cluster and Spanner DB intact on exit for debugging",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="Skip container image building (assumes images loaded or available)",
    )
    parser.add_argument(
        "--test-script",
        default=os.environ.get("XMC_E2E_TEST_SCRIPT"),
        help="Path to custom test script to execute inside the virtualenv (default: test/e2e/test_e2e_flow.py)",
    )
    parser.add_argument(
        "--tier",
        choices=[t.value for t in E2ETier],
        default=os.environ.get("XMC_E2E_TIER", E2ETier.UI.value),
        help="E2E test tier determining dependency set ('ui' or 'workload', default: ui)",
    )
    parser.add_argument(
        "--db-backend",
        choices=[b.value for b in DatabaseBackend],
        default=os.environ.get("XMC_E2E_DB_BACKEND", DatabaseBackend.SPANNER.value),
        help="Database backend for the XMC stack ('spanner' or 'postgres', default: spanner)",
    )
    hpo_group = parser.add_mutually_exclusive_group()
    hpo_group.add_argument(
        "--hpo",
        action="store_true",
        help=(
            "Enable opt-in HPO KinD scenario mode (deploys stable-2026b, Vizier fixture, "
            "ClickHouse, and study-controller; selects workload tier and test_hpo_e2e.py)"
        ),
    )
    hpo_group.add_argument(
        "--hpo-chart",
        action="store_true",
        help=(
            "Enable opt-in seeded HPO parallel-coordinates chart KinD scenario mode "
            "(deploys stable-2026b with ClickHouse; selects workload tier and "
            "test_hpo_chart_e2e.py unless --test-script is set)"
        ),
    )
    hpo_group.add_argument(
        "--hpo-bayesian",
        action="store_true",
        help="Enable opt-in measured Bayesian HPO KinD scenario mode.",
    )
    add_allow_preview_profile_flag(parser)

    parsed = parser.parse_args(args)
    try:
        check_preview_profile_opt_in(
            hpo=parsed.hpo,
            hpo_chart=parsed.hpo_chart,
            hpo_bayesian=parsed.hpo_bayesian,
            allow_preview_profile=parsed.allow_preview_profile,
            workspace_root=parsed.workspace_root,
        )
    except ValueError as exc:
        parser.error(str(exc))
    return E2EConfig(
        project_id=parsed.project_id,
        spanner_instance=parsed.spanner_instance,
        cluster_name=parsed.cluster_name,
        kind_bin=resolve_kind_binary(parsed.kind_bin),
        workspace_root=parsed.workspace_root,
        screenshots_dir=parsed.screenshots_dir,
        kind_node_image=parsed.kind_node_image,
        keep_cluster=parsed.keep_cluster,
        skip_build=parsed.skip_build,
        test_script=parsed.test_script,
        tier=E2ETier(parsed.tier),
        db_backend=DatabaseBackend(parsed.db_backend),
        hpo=parsed.hpo,
        hpo_chart=parsed.hpo_chart,
        hpo_bayesian=parsed.hpo_bayesian,
        allow_preview_profile=parsed.allow_preview_profile,
    )
