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

"""Provisions the CI/nightly test-only in-cluster PostgreSQL StatefulSet.

This script is strictly for CI/nightly test clusters and is never used by
production XMC deployments (which require Bring-Your-Own PostgreSQL). It
idempotently ensures the namespace, credentials Secret, StatefulSet/Service,
and both ESS and XID databases exist.
"""

from __future__ import annotations

import dataclasses
import json
import os
import pathlib
import re
import subprocess
import sys
from collections.abc import Mapping

DEFAULT_NAMESPACE = "xmc-postgres"
DEFAULT_USER = "xmc"
DEFAULT_ESS_DATABASE = "xmc_ess"
DEFAULT_XID_DATABASE = "xmc_xid"
DEFAULT_ROLLOUT_TIMEOUT = "180s"

_PG_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MANIFEST_PATH = pathlib.Path(__file__).resolve().parent / "postgres.yaml"


def _validate_pg_identifier(name: str, field_name: str) -> str:
    """Validates a PostgreSQL user or database identifier."""
    if not _PG_IDENTIFIER_RE.match(name):
        raise ValueError(
            f"Invalid PostgreSQL identifier for {field_name}: {name!r}. "
            "Expected ASCII letters, digits, or underscores starting with a letter or underscore."
        )
    return name


@dataclasses.dataclass(frozen=True)
class NightlyPostgresConfig:
    """Configuration for the nightly test-only in-cluster PostgreSQL instance."""

    user: str
    password: str
    ess_database: str
    xid_database: str
    namespace: str = DEFAULT_NAMESPACE
    rollout_timeout: str = DEFAULT_ROLLOUT_TIMEOUT

    def __post_init__(self) -> None:
        if not self.password:
            raise ValueError("POSTGRES_PASSWORD must be non-empty.")
        _validate_pg_identifier(self.user, "POSTGRES_USER")
        _validate_pg_identifier(self.ess_database, "POSTGRES_ESS_DATABASE")
        _validate_pg_identifier(self.xid_database, "POSTGRES_XID_DATABASE")

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> NightlyPostgresConfig:
        """Builds NightlyPostgresConfig from environment variables."""
        env = os.environ if environ is None else environ
        return cls(
            user=env.get("POSTGRES_USER") or DEFAULT_USER,
            password=env.get("POSTGRES_PASSWORD", ""),
            ess_database=env.get("POSTGRES_ESS_DATABASE") or DEFAULT_ESS_DATABASE,
            xid_database=env.get("POSTGRES_XID_DATABASE") or DEFAULT_XID_DATABASE,
            namespace=env.get("POSTGRES_NAMESPACE") or DEFAULT_NAMESPACE,
            rollout_timeout=env.get("POSTGRES_ROLLOUT_TIMEOUT") or DEFAULT_ROLLOUT_TIMEOUT,
        )


def _run_kubectl(
    args: list[str], *, input_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Runs kubectl with the given arguments and optional stdin payload."""
    try:
        return subprocess.run(
            ["kubectl", *args],
            input=input_text,
            text=True,
            capture_output=True,
            check=True,
        )
    except subprocess.CalledProcessError as e:
        if e.stderr:
            print(f"kubectl {' '.join(args)} failed:\n{e.stderr}", file=sys.stderr)
        raise


def _build_namespace_manifest(namespace: str) -> str:
    """Returns a Kubernetes Namespace manifest serialized as JSON."""
    return json.dumps(
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {"name": namespace},
        }
    )


def _build_secret_manifest(cfg: NightlyPostgresConfig) -> str:
    """Returns the postgres-credentials Secret manifest serialized as JSON."""
    return json.dumps(
        {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {
                "name": "postgres-credentials",
                "namespace": cfg.namespace,
            },
            "type": "Opaque",
            "stringData": {
                "POSTGRES_USER": cfg.user,
                "POSTGRES_PASSWORD": cfg.password,
                "POSTGRES_DB": cfg.ess_database,
            },
        }
    )


def _sync_user_password(cfg: NightlyPostgresConfig) -> None:
    """Syncs the PostgreSQL role password so rotated secrets take effect on existing PVCs."""
    escaped_password = cfg.password.replace("'", "''")
    _run_kubectl(
        [
            "exec",
            "-i",
            "-n",
            cfg.namespace,
            "postgres-0",
            "--",
            "psql",
            "-U",
            cfg.user,
            "-d",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
        ],
        input_text=f'ALTER USER "{cfg.user}" WITH PASSWORD \'{escaped_password}\';\n',
    )


def _ensure_database_exists(cfg: NightlyPostgresConfig, database: str) -> None:
    """Creates the target PostgreSQL database inside postgres-0 if absent."""
    check_result = _run_kubectl(
        [
            "exec",
            "-n",
            cfg.namespace,
            "postgres-0",
            "--",
            "psql",
            "-U",
            cfg.user,
            "-d",
            "postgres",
            "-tAc",
            f"SELECT 1 FROM pg_database WHERE datname = '{database}'",
        ]
    )
    if check_result.stdout.strip() == "1":
        return
    _run_kubectl(
        [
            "exec",
            "-n",
            cfg.namespace,
            "postgres-0",
            "--",
            "psql",
            "-U",
            cfg.user,
            "-d",
            "postgres",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            f'CREATE DATABASE "{database}"',
        ]
    )


def setup_nightly_postgres(
    cfg: NightlyPostgresConfig,
    manifest_path: pathlib.Path = _MANIFEST_PATH,
) -> None:
    """Provisions the test-only in-cluster PostgreSQL StatefulSet and databases."""
    print(f"--> 1. Ensuring namespace '{cfg.namespace}' exists...")
    _run_kubectl(["apply", "-f", "-"], input_text=_build_namespace_manifest(cfg.namespace))

    print(f"--> 2. Applying 'postgres-credentials' Secret in '{cfg.namespace}'...")
    _run_kubectl(["apply", "-f", "-"], input_text=_build_secret_manifest(cfg))

    print(f"--> 3. Applying nightly test-only PostgreSQL StatefulSet from {manifest_path.name}...")
    _run_kubectl(["apply", "-n", cfg.namespace, "-f", str(manifest_path)])

    print(f"--> 4. Waiting for StatefulSet rollout in '{cfg.namespace}'...")
    _run_kubectl(
        [
            "rollout",
            "status",
            "statefulset/postgres",
            "-n",
            cfg.namespace,
            f"--timeout={cfg.rollout_timeout}",
        ]
    )

    print(f"--> 5. Syncing password for PostgreSQL role '{cfg.user}'...")
    _sync_user_password(cfg)

    print(f"--> 6. Ensuring databases '{cfg.ess_database}' and '{cfg.xid_database}' exist...")
    for database in dict.fromkeys((cfg.ess_database, cfg.xid_database)):
        _ensure_database_exists(cfg, database)

    print(
        f"In-cluster nightly PostgreSQL is ready at "
        f"postgres.{cfg.namespace}.svc.cluster.local:5432."
    )


def main() -> int:
    """Entrypoint for provisioning the nightly test-only PostgreSQL instance."""
    cfg = NightlyPostgresConfig.from_env()
    setup_nightly_postgres(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
