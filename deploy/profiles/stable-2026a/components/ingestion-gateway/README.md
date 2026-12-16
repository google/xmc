# Ingestion Gateway 1P Native Component Blueprint (`stable-2026a`)

This Helm sub-chart (`deploy/profiles/stable-2026a/components/ingestion-gateway/`) defines the XMC 1P Native Component blueprint ([`templates/component.yaml`](templates/component.yaml)) and consolidated Kubernetes workload templates ([`templates/deployment.yaml`](templates/deployment.yaml) rendering `Deployment`, `Service`, `HorizontalPodAutoscaler`, standalone `Role`/`RoleBinding`, and `NetworkPolicy`) for the **Ingestion Gateway** metrics service.

---

## 1. Fixed Blueprint Identity & Contract Fields

The following fields are structural constants of the Ingestion Gateway blueprint defined in [`templates/component.yaml`](templates/component.yaml):

| Manifest Field | Fixed Value | Rationale |
| :--- | :--- | :--- |
| `metadata.name` | `"ingestion-gateway"` | Canonical catalog identifier managed by the XMC GitOps Bridge Controller (`xmc-bridge`). |
| `metadata.labels["xmc.dev/profile"]` | `"stable-2026a"` | Binds this component definition to the `stable-2026a` release profile. |
| `metadata.labels["xmc.dev/component-type"]` | `"custom-1p-component"` | Identifies the blueprint as an XMC first-party (1P) managed workload. |
| `metadata.labels["app.kubernetes.io/name"]` | `"ingestion-gateway"` | Standard Kubernetes application label. |
| `spec.componentType` | `COMPONENT_TYPE_CUSTOM_1P_COMPONENT` | Hardcoded as a 1P Native Component actuated via Helm by `xmc-bridge`. |
| `spec.componentClass` | `"metrics-ingestion"` | Canonical service class for the experiment metrics ingestion pipeline. |
| `spec.version` / `spec.chartVersion` | `.Chart.Version` (`"0.1.0"`) | Sourced strictly from [`Chart.yaml`](Chart.yaml) as the single source of truth. |
| `spec.dependencies` | `["redpanda", "clickhouse"]` | Declares upstream dependencies on the `redpanda` and `clickhouse` 3P Wrapper Components: the gateway publishes to Redpanda, and without ClickHouse the metrics have no store. `xmc-bridge` waits for both to be Ready before actuating, and CMS blocks disabling either while the gateway is enabled. |

---

## 2. Configuration & Parameter Mapping ([`values.yaml`](values.yaml))

All entries in `spec.parameters` are serialized as quoted strings (`| toString | quote`) to comply with the `components.xmc.dev` CRD schema (`additionalProperties: { type: string }`) and `component-linter` validation:

| Parameter | Default | Target Flag / Spec Field | Description |
| :--- | :--- | :--- | :--- |
| `enabled` | `false` | `spec.enabled` | Enables or disables the `ingestion-gateway` Component CR in the catalog. |
| `namespace` | `""` (`.Release.Namespace`, or `"xmc"` when `"default"`/`""`) | `Component.metadata.namespace`, `-components_namespace`, & `RoleBinding.subjects` | Target Kubernetes namespace for the `Component` CR and component reader RBAC subject. |
| `deployWorkload` | `false` | Template guard | Standalone template/linter guard; when `true` (or when `xmc-bridge` sets sub-chart `ingestionGatewayDeployment.enabled=true` on `xmc-cmp-ingestion-gateway`), renders Kubernetes workload resources (`Deployment`, `Service`, `HPA`, `RBAC`, `NetworkPolicy`). |
| `global.imageTag` | `""` | `spec.imageTag` & Container `image` | Overrides the container image tag across both the `Component` CR (`spec.imageTag`) and the `Deployment` container spec (`{{ repository }}:{{ global.imageTag }}`). |
| `imageTag` | `""` | `spec.imageTag` & Container `image` | Per-component fallback image tag used when `global.imageTag` is empty. |
| `parameters.port` | `8080` (`"8080"`) | `-port`, `containerPort`, `Service.spec.ports` | HTTP/gRPC port exposed by the Ingestion Gateway container and ClusterIP Service. |
| `parameters.redpandaBrokers` | `"redpanda-0.redpanda.xmc.svc.cluster.local:9092"` | `-redpanda_brokers` | Static fallback Kafka broker addresses when dynamic discovery from `Component/redpanda` is inactive. |
| `parameters.topicName` | `"xmc-metrics"` | `-topic_name` | Default Kafka topic for ingested telemetry and experiment metrics. |
| `parameters.minPartitions` | `128` (`"128"`) | `-min_partitions` | Minimum partition count when auto-creating the Kafka topic. |
| `parameters.minReplicas` | `1` (`"1"`) | `-min_replicas` | Minimum replication factor for the Kafka topic. |
| `parameters.serviceAccountName` | `"default"` | `PodSpec.serviceAccountName` & `RoleBinding.subjects` | ServiceAccount bound to the gateway pods and `ingestion-gateway-components-reader` RoleBinding. |
| `parameters.image` | `""` | Container `image` | Optional full container image override (including tag or `@sha256:...` digest). |
| `parameters.imageRepository` | `""` | Container `image` | Optional custom image repository paired with `imageTag` / `global.imageTag`. |
| `parameters.hpaEnabled` | `true` | `HorizontalPodAutoscaler` guard | Renders `ingestion-gateway-hpa` when `true`; when `false`, omits HPA and sets static `Deployment.spec.replicas`. |
| `parameters.hpaMinReplicas` / `parameters.hpaMaxReplicas` | `2` / `10` | `HPA.spec.minReplicas` / `maxReplicas` | Autoscaler replica bounds when `hpaEnabled` is `true`. |
| `parameters.replicas` | `1` | `Deployment.spec.replicas` | Static replica count used only when `hpaEnabled` is `false`. |
| `parameters.saslEnabled` / `parameters.saslMechanism` / `parameters.saslSecretName` | `false` / `"SCRAM-SHA-256"` / `""` | `-sasl_*` & `kafka-sasl-credentials` volume | Kafka SASL authentication flags and mounted credentials `Secret`. |
| `parameters.tlsEnabled` / `parameters.tlsSecretName` | `false` / `""` | `-tls_enabled` & `kafka-tls-credentials` volume | Kafka TLS flag and optional CA/mTLS `Secret` mounted at `/etc/kafka/tls`. |
| `parameters.tlsCaFile` / `parameters.tlsCertFile` / `parameters.tlsKeyFile` | `""` / `""` / `""` | `-tls_ca_file` / `-tls_cert_file` / `-tls_key_file` | Optional CA and client mTLS certificate/key file paths (for example under `/etc/kafka/tls/`). |
| `parameters.cpuRequest` / `parameters.memoryRequest` / `parameters.cpuLimit` / `parameters.memoryLimit` | `"10m"` / `"64Mi"` / `"100m"` / `"256Mi"` | `Container.resources` | Flat scalar overrides for container CPU/memory requests and limits. |

---

## 3. Actuation Lifecycle

1. **Declare intent**: install the [`stable-2026a` profile](../../README.md) with `components.ingestion-gateway.enabled=true`. The profile renders only the `Component/ingestion-gateway` CR from [`templates/component.yaml`](templates/component.yaml); this chart's workload templates are never rendered by the profile.
2. **Actuate**: `xmc-bridge` reconciles the CR and installs the `xmc-cmp-ingestion-gateway` release from this chart (setting sub-chart `ingestionGatewayDeployment.enabled=true`). The release renders the `Deployment`, `Service`, `HPA`, the `ingestion-gateway-components-reader` `Role`/`RoleBinding`, and the `ingestion-gateway-network-policy` `NetworkPolicy`.
3. **Deactivate**: setting `enabled=false` makes `xmc-bridge` uninstall `xmc-cmp-ingestion-gateway`. This removes the workload together with its RBAC and NetworkPolicy.

The `xmc-cmp-ingestion-gateway` release self-provisions its reader RBAC so that the `RoleBinding` subject always matches the `Deployment` `serviceAccountName`. [`templates/component.yaml`](templates/component.yaml) is skipped for `xmc-cmp-*` releases because the `Component` CR is owned by the user's release, not by `xmc-bridge`.

---

## 4. Relationship to the Umbrella Chart (`deploy/helm/`)

In XMC `1.0.0+`, the umbrella chart (`deploy/helm/`) renders no `ingestion-gateway` `Deployment`, `Service`, `HPA`, `Role`/`RoleBinding`, or `NetworkPolicy`. Instead, the gateway is an optional catalog component owned exclusively by this chart: `xmc-bridge` installs and manages the `xmc-cmp-ingestion-gateway` release (including `ingestion-gateway-network-policy`) once the [`stable-2026a` profile](../../README.md) is installed with `components.ingestion-gateway.enabled=true` and `redpanda` and `clickhouse` report `Ready`. For migrating pre-`1.0.0` legacy umbrella deployments without downtime, see [`docs/migrations/components.md`](../../../../../docs/migrations/components.md).

---

## 5. `NetworkPolicy` & Queue Namespace Labeling

When actuated, [`templates/deployment.yaml`](templates/deployment.yaml) renders `NetworkPolicy` `ingestion-gateway-network-policy` selecting pods with `app: ingestion-gateway`:

- **Ingress (`TCP` on `parameters.port`, default `8080`)**:
  - **Cross-namespace queue workloads**: admits pods carrying `xmc.google.com/metrics-client: "true"` running in namespaces carrying `xmc.google.com/metrics-client-namespace: "true"` (evaluated as a logical **AND** within a single `NetworkPolicyPeer`).
  - **Same-namespace clients**: admits pods carrying `xmc.google.com/metrics-client: "true"` in the gateway's own namespace.
- **Egress**: restricts outbound connections to DNS (`UDP`/`TCP` `53`), HTTPS (`TCP` `443`, e.g., Cloud Pub/Sub), and Kafka/Redpanda (`TCP` `9092`, `9094`, `9644`).

### Required Labels & Upgrade Note for Pre-Existing / BYO Queue Namespaces

- **Workload pods**: XMC Actuator automatically stamps the reserved label `xmc.google.com/metrics-client: "true"` onto managed `JobSet` pod templates (which user-supplied `job.labels` cannot override).
- **Queue namespaces**: Managed queue namespace manifests (`cpu-queue`, `gpu-queue`, `tpu-queue`, `multikueue-cpu-queue`) and namespaces newly auto-created by Actuator carry `xmc.google.com/metrics-client-namespace: "true"`.
- **Upgrading existing clusters or BYO namespaces**: Actuator does **not** mutate pre-existing namespaces at runtime. On clusters enforcing `NetworkPolicy` (such as GKE Dataplane V2), label any pre-existing or bring-your-own (BYO) queue namespaces so workload pods in those namespaces can reach `ingestion-gateway`:

  ```bash
  kubectl label namespace <ns> xmc.google.com/metrics-client-namespace=true
  ```
