# MLflow 3P Wrapper Component Blueprint (`stable-2026b`)

This Helm sub-chart (`deploy/profiles/stable-2026b/components/mlflow/`) renders the XMC `Component` Custom Resource (`apiVersion: xmc.dev/v1alpha1`, `kind: Component`) for a bring-your-own **MLflow 3.x Tracking Server** (`experiment-tracker`).

Because MLflow is deployed as an external or in-cluster HTTP(S) service without a Kubernetes operator or CRD, this blueprint omits `spec.wrapperRef`. `xmc-bridge` verifies readiness by probing `parameters.healthCheckEndpoint` (defaulting to `<endpoint>/health`) and publishes generic connection metadata (`ENDPOINT`, `HOST`, `PORT`, `SCHEME`, `SECRET_NAME`) in `status.access.envVars`.

> [!NOTE]
> **Current scope (slice 1 of 5).** This component connects an MLflow tracking server and tracks its readiness in `xmc-bridge`. Automatic MLflow run creation and workload environment injection land in PR #1803, and bidirectional UI links land in PR #1804.
>
> **Bring your own MLflow.** XMC does not install, run, or upgrade MLflow in production: operators bring their own MLflow 3.x tracking server and point `parameters.endpoint` at it. A dev/test-only fixture for KinD and dev environments lives in [`test/e2e/testdata/mlflow`](../../../../../test/e2e/testdata/mlflow/README.md).

---

## 1. Fixed Blueprint Identity & Contract Fields

| Manifest Field | Fixed Value | Rationale |
| :--- | :--- | :--- |
| `metadata.name` | `"mlflow"` | Canonical catalog identifier for the MLflow tracking component. |
| `metadata.labels["xmc.dev/profile"]` | `"stable-2026b"` | Binds this component definition to the `stable-2026b` release profile. |
| `metadata.labels["app.kubernetes.io/name"]` | `"mlflow"` | Standard Kubernetes application label. |
| `spec.componentType` | `COMPONENT_TYPE_CUSTOM_3P_WRAPPER` | 3P Wrapper Component for a bring-your-own MLflow tracking server. |
| `spec.componentClass` | `"experiment-tracker"` | Canonical service class for experiment tracking. |
| `spec.version` / `spec.chartVersion` | `.Chart.Version` (`"0.1.0"`) | Sourced from [`Chart.yaml`](Chart.yaml). Versions XMC's wrapper contract, not the upstream MLflow server version (see [`3p_component_contract_updates.md`](../../../../../docs/migrations/3p_component_contract_updates.md)). |
| `spec.stability` | `"EXPERIMENTAL"` | Catalog-declared maturity stage; enabling requires `acknowledgeExperimental: true`. |

---

## 2. Admin & Chart Configuration Reference ([`values.yaml`](values.yaml))

### Top-Level Lifecycle & Catalog Settings

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `enabled` | `bool` | `false` | Enables or disables the MLflow component. Defaults to `false`. |
| `acknowledgeExperimental` | `bool` | *(omitted)* | Required (`true`) when `enabled: true` because `stability` is `EXPERIMENTAL`. |
| `namespace` | `string` | `""` (`.Release.Namespace`, or `"xmc"` when `"default"`/`""`) | Namespace where the `Component` CR is installed. |
| `deletionProtection` | `bool` | `true` | Prevents accidental deletion of the `Component` CR when enabled. |
| `deletionPolicy` | `string` | `"Delete"` | Resource cleanup behavior on deletion (`"Delete"` or `"Orphan"`). |
| `dependencies` | `list[string]` | `[]` | Optional list of prerequisite XMC Component names. |

### Connection & Authentication Parameters (`parameters`)

All values under `spec.parameters` are rendered as strings in [`templates/component.yaml`](templates/component.yaml) to satisfy the `components.xmc.dev` CRD schema.

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `parameters.endpoint` | `string` | `"http://mlflow-service.xmc.svc.cluster.local:5000"` | MLflow tracking server HTTP(S) base URL (no embedded userinfo, query, or fragment) used by XMC services and training workloads. |
| `parameters.uiBaseUrl` | `string` | `""` (omitted) | Optional browser-facing MLflow UI base URL (no embedded userinfo, query, or fragment) used for UI links. Omitted from `spec.parameters` when empty. |
| `parameters.secretName` | `string` | `""` (omitted) | Kubernetes `Secret` name holding MLflow credentials. Leave empty for an unauthenticated server. |
| `parameters.secretTokenKey` | `string` | `""` (omitted) | Key in `secretName` holding a bearer token (mutually exclusive with username/password keys). |
| `parameters.secretUsernameKey` | `string` | `""` (omitted) | Key in `secretName` holding a basic-auth username (requires `secretPasswordKey`). |
| `parameters.secretPasswordKey` | `string` | `""` (omitted) | Key in `secretName` holding a basic-auth password (requires `secretUsernameKey`). |
| `parameters.healthCheckEndpoint` | `string` | `""` (defaults to `<endpoint>/health`) | HTTP(S) endpoint (no embedded userinfo or fragment; a query is allowed) probed by `xmc-bridge` to determine component readiness. |

Custom CA certificates and private TLS bundles are out of scope for this `EXPERIMENTAL` wrapper.

#### Health Probing, Redirects, and MLflow Host Allowlisting

- `xmc-bridge` probes `parameters.healthCheckEndpoint` **without credentials** using an unauthenticated HTTP(S) `GET` with redirects disabled. Only HTTP `2xx` responses mark the component `Ready`; `3xx`, `4xx`, `5xx`, and network errors mark it not `Ready`.
- If your MLflow server protects `/health` behind authentication, set `parameters.healthCheckEndpoint` to an unauthenticated health path on your server or ingress proxy.
- MLflow `>= 3.5` validates the HTTP `Host` header against `--allowed-hosts` / `MLFLOW_SERVER_ALLOWED_HOSTS` (DNS rebinding protection). When XMC or training pods reach MLflow via Kubernetes Service DNS or a custom hostname, ensure that hostname is included in the server's allowed hosts.
- If you restrict network egress or ingress with `NetworkPolicy`, allow `app: xmc-bridge` pods (and XMC control-plane/training pods) to reach the MLflow server port.

#### Credentials Secret Format & Placement

Leave `secretName` empty for an unauthenticated MLflow server. When authentication is enabled, the schema enforces one complete auth mode:

- **Bearer token authentication**: set `secretName` and `secretTokenKey` (e.g., key `token`).
- **Basic authentication**: set `secretName`, `secretUsernameKey`, and `secretPasswordKey` (e.g., keys `username` and `password`).

`xmc-bridge` publishes only generic `status.access.envVars` (`ENDPOINT`, `HOST`, `PORT`, `SCHEME`, `SECRET_NAME`); Secret values are never read, logged, or published.

The credentials `Secret` (`parameters.secretName`) must exist in:
- The XMC control-plane namespace (for XMC services).
- Every workload/queue namespace on the same cluster and every MultiKueue worker cluster/namespace where training pods run. XMC does not replicate Secrets across namespaces or clusters.
- For MultiKueue, `parameters.endpoint` must also be network-reachable from all worker clusters.

#### Configuration & Secret Reload Semantics

- **Parameter changes.** `xmc-bridge` reconciles `Component/mlflow` when its `spec` changes and re-probes `parameters.healthCheckEndpoint` periodically, so the `Ready` condition and `status.access.envVars` follow updated `spec.parameters`.
- **Secret rotation.** `xmc-bridge` does not watch or read the credentials `Secret`; it only passes on the Secret's name. Rotating the Secret's contents therefore does not trigger a bridge reconciliation and does not change the component's status.
- **Running work units.** Work-unit pods that are already running do not hot-reload a rotated `Secret` or updated `spec.parameters`; only work units launched afterwards pick them up (workload environment injection itself lands in PR #1803).

---

## 3. Configuration & Rendered Manifest Examples

> [!NOTE]
> Admins enable MLflow through the [`stable-2026b` profile](../../README.md) by setting `components.mlflow.enabled=true` and `components.mlflow.acknowledgeExperimental=true`.

### Example 1: Minimum Valid User Configuration

```yaml
components:
  mlflow:
    enabled: true
    acknowledgeExperimental: true
```

### Example 2: Authenticated MLflow Server with Separate UI URL

```yaml
components:
  mlflow:
    enabled: true
    acknowledgeExperimental: true
    parameters:
      endpoint: "https://mlflow.internal.example.com"
      uiBaseUrl: "https://mlflow.example.com"
      secretName: "mlflow-credentials"
      secretTokenKey: "token"
      healthCheckEndpoint: "https://mlflow.internal.example.com/healthz"
```

### Example 3: Standalone Helm Preview & Rendered `Component` Manifest

```bash
helm template mlflow deploy/profiles/stable-2026b/components/mlflow \
  --set enabled=true \
  --set acknowledgeExperimental=true
```

```yaml
apiVersion: xmc.dev/v1alpha1
kind: Component
metadata:
  name: "mlflow"
  namespace: "xmc"
  labels:
    xmc.dev/profile: "stable-2026b"
    app.kubernetes.io/name: "mlflow"
    app.kubernetes.io/managed-by: "Helm"
  annotations:
    argocd.argoproj.io/sync-options: SkipDryRunOnMissingResource=true
spec:
  enabled: true
  componentType: COMPONENT_TYPE_CUSTOM_3P_WRAPPER
  componentClass: "experiment-tracker"
  version: "0.1.0"
  chartVersion: "0.1.0"
  stability: "EXPERIMENTAL"
  acknowledgeExperimental: true
  deletionProtection: true
  deletionPolicy: "Delete"
  parameters:
    endpoint: "http://mlflow-service.xmc.svc.cluster.local:5000"
    healthCheckEndpoint: "http://mlflow-service.xmc.svc.cluster.local:5000/health"
```
