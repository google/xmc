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

"""Opt-in HPO KinD provisioning: ClickHouse, Redpanda, gateway, Vizier, and stable-2026b."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Any

from test.e2e.lib.command import run_cmd
from test.e2e.lib.config import (
    DEFAULT_STUDY_CONTROLLER_PASSWORD,
    DEFAULT_STUDY_CONTROLLER_USER,
    HPO_PREVIEW_PROFILE,
    E2EConfig,
)
from test.e2e.lib.image_builder import HPO_TRIAL_IMAGE_TAG
from test.e2e.lib.polling import poll_until

XMC_NAMESPACE = "xmc"
PROFILE_RELEASE_NAME = "xmc-profile"
CLICKHOUSE_IMAGE = "clickhouse/clickhouse-server:24.3-alpine"
CLICKHOUSE_SECRET_NAME = "clickhouse-secret"
CLICKHOUSE_SECRET_PASSWORD_KEY = "clickhouse-password"
CLICKHOUSE_PASSWORD = "xmc-clickhouse-e2e-pass"
CLICKHOUSE_SERVICE_HOST = "clickhouse.xmc.svc.cluster.local"
CLICKHOUSE_FORMAT_SCHEMAS_CM = "clickhouse-format-schemas"
CLICKHOUSE_SCHEMA_REL = os.path.join("deploy", "clickhouse", "schema.sql")
METRICS_PROTO_REL = os.path.join("api", "protos", "metrics", "metrics.proto")
CLICKHOUSE_SCHEMA_TIMEOUT_SECONDS = 60.0
REDPANDA_IMAGE = "docker.redpanda.com/redpandadata/redpanda:v24.1.1"
REDPANDA_BROKER_ADDR = "redpanda-0.redpanda.xmc.svc.cluster.local:9092"
METRICS_TOPIC_NAME = "xmc-metrics"
INGESTION_GATEWAY_IMAGE = "ingestion_gateway_image:latest"
INGESTION_GATEWAY_URL = "http://ingestion-gateway-service.xmc.svc.cluster.local:8080/api/v1/metrics"
TRIAL_REGISTRY_IMAGE = "registry:2.8.3"
TRIAL_REGISTRY_NODE_PORT = 30500
TRIAL_CLUSTER_IMAGE = f"localhost:{TRIAL_REGISTRY_NODE_PORT}/{HPO_TRIAL_IMAGE_TAG}"
STUDY_CONTROLLER_OIDC_SECRET = "study-controller-oidc"
VIZIER_MANIFEST_REL = os.path.join("test", "e2e", "testdata", "vizier", "vizier.yaml")


def render_clickhouse_format_schema_configmap(
    metrics_proto: str, namespace: str = XMC_NAMESPACE
) -> str:
    """Renders the ``clickhouse-format-schemas`` ConfigMap YAML holding ``metrics.proto``."""
    return f"apiVersion: v1\nkind: ConfigMap\nmetadata: {{name: {CLICKHOUSE_FORMAT_SCHEMAS_CM}, namespace: {namespace}}}\ndata: {json.dumps({'metrics.proto': metrics_proto})}\n"


def render_clickhouse_manifest(
    password: str = CLICKHOUSE_PASSWORD,
    namespace: str = XMC_NAMESPACE,
    *,
    mount_format_schema: bool = False,
) -> str:
    """Renders the lightweight in-KinD ClickHouse Secret, Deployment, and Service YAML."""
    pw_ref = f"{{name: {CLICKHOUSE_SECRET_NAME}, key: {CLICKHOUSE_SECRET_PASSWORD_KEY}}}"
    ports = "[{name: http, containerPort: 8123}, {name: tcp, containerPort: 9000}]"
    svc = "[{name: http, port: 8123, targetPort: 8123}, {name: tcp, port: 9000, targetPort: 9000}]"
    probe = "{httpGet: {path: /ping, port: 8123}, initialDelaySeconds: 1, periodSeconds: 2}"
    m = "          volumeMounts: [{name: format-schemas, mountPath: /var/lib/clickhouse/format_schemas/metrics.proto, subPath: metrics.proto}]\n"
    v = f"      volumes: [{{name: format-schemas, configMap: {{name: {CLICKHOUSE_FORMAT_SCHEMAS_CM}}}}}]\n"
    schema_mount = f"{m}{v}" if mount_format_schema else ""
    return (
        f"apiVersion: v1\nkind: Secret\n"
        f"metadata: {{name: {CLICKHOUSE_SECRET_NAME}, namespace: {namespace}}}\n"
        f"type: Opaque\nstringData: {json.dumps({CLICKHOUSE_SECRET_PASSWORD_KEY: password})}\n---\n"
        f"apiVersion: apps/v1\nkind: Deployment\n"
        f"metadata: {{name: clickhouse, namespace: {namespace}, labels: {{app: clickhouse}}}}\n"
        f"spec:\n  replicas: 1\n  selector: {{matchLabels: {{app: clickhouse}}}}\n"
        f"  template:\n    metadata: {{labels: {{app: clickhouse}}}}\n"
        f"    spec:\n      containers:\n        - name: clickhouse\n"
        f"          image: {CLICKHOUSE_IMAGE}\n          imagePullPolicy: IfNotPresent\n"
        f"          env: [{{name: CLICKHOUSE_PASSWORD, valueFrom: {{secretKeyRef: {pw_ref}}}}}]\n"
        f"          ports: {ports}\n          readinessProbe: {probe}\n{schema_mount}---\n"
        f"apiVersion: v1\nkind: Service\nmetadata: {{name: clickhouse, namespace: {namespace}}}\n"
        f"spec:\n  selector: {{app: clickhouse}}\n  ports: {svc}\n"
    )


def render_redpanda_manifest(namespace: str = XMC_NAMESPACE) -> str:
    """Renders a single-node in-KinD Redpanda headless Service and StatefulSet YAML."""
    ports = "[{name: kafka, containerPort: 9092}, {name: admin, containerPort: 9644}]"
    svc = (
        "[{name: kafka, port: 9092, targetPort: 9092}, {name: admin, port: 9644, targetPort: 9644}]"
    )
    cmd = f"redpanda start --mode dev-container --smp 1 --memory 512M --reserve-memory 0M --overprovisioned --node-id 0 --check=false --kafka-addr 0.0.0.0:9092 --advertise-kafka-addr {REDPANDA_BROKER_ADDR}"
    args = json.dumps(cmd.split())
    probe = "{tcpSocket: {port: 9092}, initialDelaySeconds: 2, periodSeconds: 2}"
    return (
        f"apiVersion: v1\nkind: Service\nmetadata: {{name: redpanda, namespace: {namespace}}}\nspec: {{clusterIP: None, publishNotReadyAddresses: true, selector: {{app: redpanda}}, ports: {svc}}}\n---\n"
        f"apiVersion: apps/v1\nkind: StatefulSet\nmetadata: {{name: redpanda, namespace: {namespace}}}\nspec:\n  serviceName: redpanda\n  replicas: 1\n  selector: {{matchLabels: {{app: redpanda}}}}\n  template:\n    metadata: {{labels: {{app: redpanda}}}}\n    spec:\n      containers:\n        - {{name: redpanda, image: {REDPANDA_IMAGE}, imagePullPolicy: IfNotPresent, args: {args}, ports: {ports}, readinessProbe: {probe}}}\n"
    )


def render_ingestion_gateway_manifest(
    image: str = INGESTION_GATEWAY_IMAGE,
    broker_addr: str = REDPANDA_BROKER_ADDR,
    topic: str = METRICS_TOPIC_NAME,
    namespace: str = XMC_NAMESPACE,
) -> str:
    """Renders the in-KinD Ingestion Gateway Deployment and Service YAML."""
    args = json.dumps(
        f"-port=8080 -redpanda_brokers={broker_addr} -topic_name={topic} -min_partitions=1 -min_replicas=1".split()
    )
    probe = "{httpGet: {path: /readyz, port: 8080}, initialDelaySeconds: 2, periodSeconds: 2}"
    return (
        f"apiVersion: apps/v1\nkind: Deployment\nmetadata: {{name: ingestion-gateway, namespace: {namespace}}}\nspec:\n  replicas: 1\n  selector: {{matchLabels: {{app: ingestion-gateway}}}}\n  template:\n    metadata: {{labels: {{app: ingestion-gateway}}}}\n    spec:\n      containers:\n        - {{name: ingestion-gateway, image: {json.dumps(image)}, imagePullPolicy: IfNotPresent, args: {args}, ports: [{{name: http-port, containerPort: 8080}}], readinessProbe: {probe}}}\n---\n"
        f"apiVersion: v1\nkind: Service\nmetadata: {{name: ingestion-gateway-service, namespace: {namespace}}}\nspec: {{selector: {{app: ingestion-gateway}}, ports: [{{name: http-port, port: 8080, targetPort: http-port}}]}}\n"
    )


def render_trial_registry_manifest(
    node_port: int = TRIAL_REGISTRY_NODE_PORT, namespace: str = XMC_NAMESPACE
) -> str:
    """Renders a pinned in-KinD OCI registry Deployment and NodePort Service for trial pulls."""
    probe = "{httpGet: {path: /v2/, port: 5000}, initialDelaySeconds: 1, periodSeconds: 2}"
    return (
        f"apiVersion: apps/v1\nkind: Deployment\nmetadata: {{name: e2e-registry, namespace: {namespace}}}\nspec:\n  replicas: 1\n  selector: {{matchLabels: {{app: e2e-registry}}}}\n  template:\n    metadata: {{labels: {{app: e2e-registry}}}}\n    spec:\n      containers:\n        - {{name: registry, image: {TRIAL_REGISTRY_IMAGE}, imagePullPolicy: IfNotPresent, ports: [{{name: http, containerPort: 5000}}], readinessProbe: {probe}}}\n---\n"
        f"apiVersion: v1\nkind: Service\nmetadata: {{name: e2e-registry, namespace: {namespace}}}\nspec: {{type: NodePort, selector: {{app: e2e-registry}}, ports: [{{name: http, port: 5000, targetPort: 5000, nodePort: {node_port}}}]}}\n"
    )


def render_study_controller_oidc_secret(
    username: str = DEFAULT_STUDY_CONTROLLER_USER,
    password: str = DEFAULT_STUDY_CONTROLLER_PASSWORD,
    namespace: str = XMC_NAMESPACE,
) -> str:
    """Renders the dedicated study-controller-oidc Secret YAML for non-prod Dex auth."""
    return (
        f"apiVersion: v1\nkind: Secret\n"
        f"metadata: {{name: {STUDY_CONTROLLER_OIDC_SECRET}, namespace: {namespace}}}\n"
        f"type: Opaque\nstringData: {json.dumps({'username': username, 'password': password})}\n"
    )


def render_hpo_profile_values(
    clickhouse_host: str = CLICKHOUSE_SERVICE_HOST,
    study_controller_sa: str = DEFAULT_STUDY_CONTROLLER_USER,
) -> str:
    """Renders Helm values enabling ClickHouse, Vizier, and HPO on stable-2026b."""
    return (
        f'components:\n  clickhouse: {{enabled: true, parameters: {{host: "{clickhouse_host}"}}}}\n'
        f"  vizier: {{enabled: true, acknowledgeExperimental: true}}\n"
        f'  hpo: {{enabled: true, acknowledgeExperimental: true, parameters: {{studyControllerServiceAccount: "{study_controller_sa}"}}}}\n'
    )


def _pick_free_local_port() -> int:
    """Reserves and releases an ephemeral loopback TCP port for transient port-forwarding."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_tcp_port(
    port: int, proc: subprocess.Popen[Any] | None = None, timeout_seconds: float = 30.0
) -> None:
    """Polls ``127.0.0.1:<port>`` until a TCP connection succeeds."""

    def _probe() -> bool | None:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"Port-forward process exited prematurely with code {proc.poll()}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return True
        except OSError:
            return None

    poll_until(_probe, f"local registry port-forward 127.0.0.1:{port}", timeout_seconds, 0.5)


class HpoDeployer:
    """Provisions opt-in HPO dependencies, metrics stack, and ``stable-2026b`` in KinD."""

    def __init__(self, config: E2EConfig) -> None:
        self.cfg = config

    def _write_temp_file(self, filename: str, content: str) -> str:
        os.makedirs(self.cfg.temp_dir, exist_ok=True)
        path = os.path.join(self.cfg.temp_dir, filename)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        return path

    def _kcmd(self) -> list[str]:
        return ["kubectl", "--context", self.cfg.kube_context, "-n", XMC_NAMESPACE]

    def _kubectl(self, *args: str) -> None:
        run_cmd([*self._kcmd(), *args])

    def _apply_and_wait(self, filename: str, content: str, resource: str | None = None) -> None:
        path = self._write_temp_file(filename, content)
        self._kubectl("apply", "-f", path)
        if resource:
            self._kubectl("rollout", "status", resource, "--timeout=180s")

    def deploy_clickhouse(self, *, mount_format_schema: bool = False) -> None:
        """Deploys the lightweight in-KinD ClickHouse instance and waits for readiness."""
        manifest = render_clickhouse_manifest(mount_format_schema=mount_format_schema)
        self._apply_and_wait("clickhouse.yaml", manifest, "deployment/clickhouse")

    def apply_clickhouse_schema(self) -> None:
        """Applies ``deploy/clickhouse/schema.sql`` so ``xmc_metrics`` exists for objective queries."""
        schema = Path(self.cfg.workspace_root, CLICKHOUSE_SCHEMA_REL).read_text(encoding="utf-8")
        ch = 'clickhouse-client --password "$CLICKHOUSE_PASSWORD" --multiquery'
        cmd = [*self._kcmd(), "exec", "-i", "deployment/clickhouse", "--", "sh", "-c", ch]
        run_cmd(cmd, timeout=CLICKHOUSE_SCHEMA_TIMEOUT_SECONDS, input_text=schema)

    def deploy_redpanda(self) -> None:
        """Deploys single-node Redpanda in KinD and creates the ``xmc-metrics`` topic."""
        self._apply_and_wait("redpanda.yaml", render_redpanda_manifest(), "statefulset/redpanda")
        t = METRICS_TOPIC_NAME
        c = f"rpk topic describe {t} >/dev/null 2>&1 || rpk topic create {t} --partitions 1 --replicas 1"
        self._kubectl("exec", "redpanda-0", "--", "sh", "-c", c)

    def deploy_trial_registry_and_push(self, local_image: str = HPO_TRIAL_IMAGE_TAG) -> str:
        """Deploys the in-KinD OCI registry, pushes ``local_image``, and returns its pull ref."""
        m = render_trial_registry_manifest()
        self._apply_and_wait("e2e_registry.yaml", m, "deployment/e2e-registry")
        port = _pick_free_local_port()
        pf_cmd = [*self._kcmd(), "port-forward", "svc/e2e-registry", f"{port}:5000"]
        pf = subprocess.Popen(pf_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        push_ref = f"127.0.0.1:{port}/{local_image}"
        try:
            _wait_tcp_port(port, pf)
            run_cmd(["docker", "tag", local_image, push_ref])
            run_cmd(["docker", "push", push_ref])
        finally:
            run_cmd(["docker", "rmi", push_ref], check=False)
            pf.terminate()
            try:
                pf.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pf.kill()
                pf.wait(timeout=5)
        return f"localhost:{TRIAL_REGISTRY_NODE_PORT}/{local_image}"

    def deploy_vizier_fixture(self) -> None:
        """Deploys the dev-only Vizier fixture in namespace ``xmc`` and waits for rollout."""
        self._kubectl("apply", "-f", os.path.join(self.cfg.workspace_root, VIZIER_MANIFEST_REL))
        self._kubectl("rollout", "status", "deployment/vizier", "--timeout=180s")

    def create_study_controller_oidc_secret(self) -> None:
        """Creates the dedicated study-controller-oidc Secret in namespace ``xmc``."""
        self._apply_and_wait(
            "study_controller_oidc_secret.yaml", render_study_controller_oidc_secret()
        )

    def install_profile(self, values_yaml: str | None = None) -> None:
        """Installs the ``xmc-profile`` Helm release from ``deploy/profiles/stable-2026b``."""
        vals = self._write_temp_file(
            "xmc_profile_values.yaml",
            render_hpo_profile_values() if values_yaml is None else values_yaml,
        )
        chart = os.path.join(self.cfg.workspace_root, "deploy", "profiles", HPO_PREVIEW_PROFILE)
        ctx_args = ["--kube-context", self.cfg.kube_context, "-n", XMC_NAMESPACE, "-f", vals]
        run_cmd(["helm", "upgrade", "--install", PROFILE_RELEASE_NAME, chart, *ctx_args])

    def deploy(self, *, include_metrics_pipeline: bool | None = None) -> None:
        """Provisions HPO dependencies, optional metrics ingestion stack, and ``stable-2026b``."""
        m = self.cfg.hpo_bayesian if include_metrics_pipeline is None else include_metrics_pipeline
        if m:
            proto = Path(self.cfg.workspace_root, METRICS_PROTO_REL).read_text(encoding="utf-8")
            self._apply_and_wait(
                "clickhouse_format_schemas.yaml", render_clickhouse_format_schema_configmap(proto)
            )
        self.deploy_clickhouse(mount_format_schema=m)
        if m:
            self.deploy_redpanda()
        self.apply_clickhouse_schema()
        if m:
            gw = render_ingestion_gateway_manifest()
            self._apply_and_wait("ingestion_gateway.yaml", gw, "deployment/ingestion-gateway")
            self.deploy_trial_registry_and_push()
        self.deploy_vizier_fixture()
        self.create_study_controller_oidc_secret()
        self.install_profile()
