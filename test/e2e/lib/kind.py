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

"""KinD cluster bootstrap, certificates, secrets, and lifecycle management."""

from __future__ import annotations

import logging
import os
import string

from test.e2e.lib.command import TEARDOWN_TIMEOUT_SECONDS, run_cmd
from test.e2e.lib.config import DatabaseBackend, E2EConfig

logger = logging.getLogger("xmc_e2e_runner")


class KindClusterManager:
    """Manages ephemeral Kubernetes in Docker (KinD) cluster."""

    def __init__(self, config: E2EConfig) -> None:
        self.cfg = config

    def exists(self) -> bool:
        """Checks if the configured KinD cluster exists."""
        res = run_cmd(
            [self.cfg.kind_bin, "get", "clusters"],
            capture_output=True,
            check=False,
        )
        return self.cfg.cluster_name in res.stdout.splitlines()

    def setup(self) -> None:
        """Creates KinD cluster and applies manifests.

        Raises:
            FileNotFoundError: If GOOGLE_APPLICATION_CREDENTIALS or default ADC file is missing.
        """
        logger.info("=== [KinD] Provisioning cluster %s ===", self.cfg.cluster_name)
        if self.exists():
            logger.info(
                "Cluster %s already exists, deleting first...",
                self.cfg.cluster_name,
            )
            run_cmd(
                [
                    self.cfg.kind_bin,
                    "delete",
                    "cluster",
                    "--name",
                    self.cfg.cluster_name,
                ],
                check=False,
            )

        self._create_cluster()
        os.makedirs(self.cfg.temp_dir, exist_ok=True)
        adc_file = self._resolve_adc_file()
        self._create_secrets(adc_file)
        self._generate_tls_secret()
        self._apply_manifests()

    def _create_cluster(self) -> None:
        """Provisions KinD cluster and configures kubectl context."""
        manifests_dir = os.path.join(self.cfg.workspace_root, "test", "e2e", "manifests")
        kind_config = os.path.join(manifests_dir, "kind_config.yaml")
        base_cmd = [
            self.cfg.kind_bin,
            "create",
            "cluster",
            "--name",
            self.cfg.cluster_name,
            f"--config={kind_config}",
        ]
        if self.cfg.kind_node_image:
            logger.info(
                "Attempting cluster creation with custom KinD node image: %s",
                self.cfg.kind_node_image,
            )
            try:
                run_cmd(base_cmd + [f"--image={self.cfg.kind_node_image}"])
            except Exception as e:
                logger.warning(
                    "Custom KinD node image %s failed to load (%s). Cleaning up stale cluster state and falling back to upstream default...",
                    self.cfg.kind_node_image,
                    e,
                )
                run_cmd(
                    [
                        self.cfg.kind_bin,
                        "delete",
                        "cluster",
                        "--name",
                        self.cfg.cluster_name,
                    ],
                    check=False,
                )
                run_cmd(base_cmd)
        else:
            run_cmd(base_cmd)

        run_cmd(["kubectl", "config", "use-context", f"kind-{self.cfg.cluster_name}"])
        logger.info("Creating namespace 'xmc'...")
        run_cmd(["kubectl", "create", "namespace", "xmc"])

    def _resolve_adc_file(self) -> str:
        """Resolves and validates GCP application default credentials path."""
        adc_file = os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS",
            os.path.expanduser("~/.config/gcloud/application_default_credentials.json"),
        )
        if not os.path.isfile(adc_file):
            if (
                "SPANNER_EMULATOR_HOST" in os.environ
                or self.cfg.db_backend == DatabaseBackend.POSTGRES
            ):
                os.makedirs(self.cfg.temp_dir, exist_ok=True)
                dummy_path = os.path.join(self.cfg.temp_dir, "dummy-credentials.json")
                if not os.path.exists(dummy_path):
                    with open(dummy_path, "w", encoding="utf-8") as f:
                        f.write('{"type": "service_account", "project_id": "dummy"}')
                return dummy_path
            raise FileNotFoundError(
                f"GCP credentials file not found at '{adc_file}'. "
                "A valid credentials file is required to create the 'gcp-sa-key' secret "
                "for Spanner access in the KinD cluster."
            )
        return adc_file

    def _create_secrets(self, adc_file: str) -> None:
        """Creates GCP service account and backend OAuth secrets in Kubernetes."""
        logger.info("Creating GCP service account and backend secrets...")
        run_cmd(
            [
                "kubectl",
                "create",
                "secret",
                "generic",
                "gcp-sa-key",
                "-n",
                "xmc",
                f"--from-file=key.json={adc_file}",
            ]
        )
        run_cmd(
            [
                "kubectl",
                "create",
                "secret",
                "generic",
                "backend-oauth-secrets",
                "-n",
                "xmc",
                "--from-literal=jwt-secret=e2e-development-secret-must-be-at-least-32-chars-long",
                "--from-literal=client-secret=xmc-client-secret",
                f"--from-file=key.json={adc_file}",
            ]
        )

    def _generate_tls_secret(self) -> None:
        """Generates self-signed TLS certificates and creates validation-secret."""
        os.makedirs(self.cfg.temp_dir, exist_ok=True)
        tls_key_path = os.path.join(self.cfg.temp_dir, "e2e-validation.key")
        tls_crt_path = os.path.join(self.cfg.temp_dir, "e2e-validation.crt")
        if not os.path.exists(tls_key_path):
            run_cmd(
                [
                    "openssl",
                    "genpkey",
                    "-algorithm",
                    "RSA",
                    "-out",
                    tls_key_path,
                    "-pkeyopt",
                    "rsa_keygen_bits:2048",
                ]
            )
            run_cmd(
                [
                    "openssl",
                    "req",
                    "-new",
                    "-x509",
                    "-key",
                    tls_key_path,
                    "-out",
                    tls_crt_path,
                    "-days",
                    "365",
                    "-subj",
                    "/CN=xmc-e2e-signer",
                ]
            )
        run_cmd(
            [
                "kubectl",
                "create",
                "secret",
                "generic",
                "validation-secret",
                "-n",
                "xmc",
                f"--from-file=tls.key={tls_key_path}",
                f"--from-file=tls.crt={tls_crt_path}",
            ]
        )

    def _render_postgres_manifest(self, manifests_dir: str) -> str:
        """Renders postgres.yaml with the configured PostgreSQL settings into temp_dir."""
        template_path = os.path.join(manifests_dir, "postgres.yaml")
        with open(template_path, encoding="utf-8") as f:
            rendered = string.Template(f.read()).substitute(
                POSTGRES_PORT=str(self.cfg.postgres.port),
                POSTGRES_USER=self.cfg.postgres.user,
                POSTGRES_PASSWORD=self.cfg.postgres.password,
                POSTGRES_ESS_DATABASE=self.cfg.ess_db,
                POSTGRES_XID_DATABASE=self.cfg.xid_db,
            )
        os.makedirs(self.cfg.temp_dir, exist_ok=True)
        output_path = os.path.join(self.cfg.temp_dir, "postgres.yaml")
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(rendered)
        return output_path

    def _apply_manifests(self) -> None:
        """Applies Redis, Dex OIDC, Gateway Proxy, and optional Postgres manifests."""
        manifests_dir = os.path.join(self.cfg.workspace_root, "test", "e2e", "manifests")
        manifest_paths = [
            os.path.join(manifests_dir, name)
            for name in ("redis.yaml", "dex.yaml", "gateway_proxy.yaml")
        ]
        if self.cfg.db_backend == DatabaseBackend.POSTGRES:
            manifest_paths.append(self._render_postgres_manifest(manifests_dir))
        logger.info(
            "Applying manifests: %s...", ", ".join(os.path.basename(p) for p in manifest_paths)
        )
        cmd = ["kubectl", "apply"]
        for path in manifest_paths:
            cmd.extend(["-f", path])
        run_cmd(cmd)

    def wait_for_postgres(self) -> None:
        """Waits for the in-KinD PostgreSQL deployment to finish rolling out."""
        logger.info("=== [Postgres] Waiting for in-KinD PostgreSQL to become Ready ===")
        run_cmd(
            [
                "kubectl",
                "--context",
                self.cfg.kube_context,
                "rollout",
                "status",
                "deployment/postgres",
                "-n",
                "xmc",
                "--timeout=180s",
            ]
        )

    def load_images(self, images: list[str]) -> None:
        """Loads Docker images into KinD nodes in a single batch."""
        if not images:
            return
        logger.info(
            "=== [KinD] Loading %d container images into cluster in a single batch ===",
            len(images),
        )
        run_cmd(
            [
                self.cfg.kind_bin,
                "load",
                "docker-image",
                *images,
                "--name",
                self.cfg.cluster_name,
            ],
            timeout=300.0,
        )

    def teardown(self) -> None:
        """Deletes the KinD cluster and the temporary directory, best effort.

        The delete runs without first checking whether the cluster exists: ``kind delete
        cluster`` succeeds for a missing cluster, whereas a check that flakes or times out
        would skip the cleanup.
        """
        if self.cfg.keep_cluster:
            return
        try:
            logger.info(
                "=== [KinD] Deleting cluster %s ===",
                self.cfg.cluster_name,
            )
            run_cmd(
                [
                    self.cfg.kind_bin,
                    "delete",
                    "cluster",
                    "--name",
                    self.cfg.cluster_name,
                ],
                check=False,
                timeout=TEARDOWN_TIMEOUT_SECONDS,
                stoppable=False,
            )
        except Exception as e:
            logger.warning("Failed to safely teardown KinD cluster: %s", e)
        finally:
            import shutil

            shutil.rmtree(self.cfg.temp_dir, ignore_errors=True)
