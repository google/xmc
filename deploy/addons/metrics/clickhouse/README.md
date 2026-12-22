# ClickHouse Addon Deployment Guide for GKE

This directory contains the documentation and example Helm configuration (`values.yaml`) for deploying **ClickHouse** onto a Google Kubernetes Engine (GKE) cluster.

ClickHouse serves as the high-performance analytical database backend for XManager on Cloud (XMC) metrics system testing and Flatboard-like visualization in Grafana.

---

## Prerequisites

1. **Google Cloud CLI (`gcloud`)**: Installed and authenticated (`gcloud auth login`).
2. **Kubernetes CLI (`kubectl`)**: Installed and configured to access your target GKE cluster.
3. **Helm 3 (`helm`)**: Installed on your workstation.
4. **Target GKE Cluster**: An active GKE cluster with a nodepool named `main-pool` (or modify `nodeSelector` in `values.yaml` to match your target nodepool).

---

## Deployment Instructions

### Automated GKE Metrics Addons Setup (Recommended for Dev / CI)

To provision the lightweight in-cluster ClickHouse and Redpanda metrics stack, create the `clickhouse-format-schemas` ConfigMap from [`api/protos/metrics/metrics.proto`](../../../../api/protos/metrics/metrics.proto) and the `clickhouse-init-scripts` ConfigMap from [`deploy/clickhouse/schema.sql`](../../../clickhouse/schema.sql), initialize the `xmc-metrics` topic, and apply the ClickHouse schema in a single command, run [`deploy/addons/metrics/setup_metrics_addons.sh`](../setup_metrics_addons.sh):

```bash
./deploy/addons/metrics/setup_metrics_addons.sh
```

> [!NOTE]
> The lightweight StatefulSets in [`deploy/addons/metrics/manifests/metrics-addons.yaml`](../manifests/metrics-addons.yaml) are configured for self-healing across pod rescheduling onto new nodes: `clickhouse` mounts `clickhouse-init-scripts` into `/docker-entrypoint-initdb.d` with `CLICKHOUSE_ALWAYS_RUN_INITDB_SCRIPTS=1`, and `redpanda` ensures the `xmc-metrics` topic exists via a container `postStart` lifecycle hook.

### 1. Connect to the Target GKE Cluster

Authenticate and configure `kubectl` to point to your target GKE cluster:

```bash
gcloud container clusters get-credentials [CLUSTER_NAME] \
    --zone [ZONE] \
    --project [PROJECT_ID]
```


### 2. Create the Dedicated Namespace

We recommend deploying ClickHouse into a dedicated namespace (e.g., `xmc-metrics`):

```bash
kubectl create namespace xmc-metrics --dry-run=client -o yaml | kubectl apply -f -
kubectl config set-context --current --namespace=xmc-metrics
```

### 3. Setup Helm Repositories

#### Option A: Public Helm Repositories (Requires Direct Internet Access)

Add the official ClickStack Helm repository:

```bash
helm repo add clickstack https://clickhouse.github.io/ClickStack-helm-charts
helm repo update
```

#### Option B: Mirror Charts to an OCI Registry (For Restricted Networks)

> [!CAUTION]
> Machines on restricted networks or private cloud environments may block access to external Helm repositories (`dial tcp: lookup... no such host`). If you cannot access external Helm repositories directly, mirror the chart to an OCI-compatible container registry (such as Google Cloud Artifact Registry, AWS ECR, Azure ACR, Harbor, or GHCR) from an internet-enabled environment.

To pull and mirror the chart to an OCI registry (shown with Google Cloud Artifact Registry; substitute `helm registry login <REGISTRY_HOST>` and `oci://<REGISTRY_HOST>/<NAMESPACE>` for other registries):

```bash
# 1. Authenticate Helm with your OCI registry (e.g., Google Cloud Artifact Registry)
gcloud auth configure-docker us-central1-docker.pkg.dev
# Or for a generic OCI registry (ECR, ACR, Harbor, GHCR):
# helm registry login <REGISTRY_HOST>

# 2. Pull chart and push to OCI registry
helm pull clickhouse/clickhouse --version 3.4.0
helm push clickhouse-3.4.0.tgz oci://us-central1-docker.pkg.dev/[PROJECT_ID]/[REPO_NAME]
```

### 4. Customize Configuration (`values.yaml`)

Review and adjust `deploy/addons/metrics/clickhouse/values.yaml` as needed for your cluster:
- **`replicaCount`**: Default is `1` for testing and benchmarking.
- **`service.ports`**: Exposes HTTP (`8123`) and native TCP (`9000`) ports.
- **`persistence`**: Requests a `10Gi` PersistentVolumeClaim using the cluster's default `StorageClass` (`standard-rwo` on GKE, `gp3`/`gp2` on EKS, `managed-csi` on AKS). Uncomment `persistence.storageClassName` in `values.yaml` to pin a specific `StorageClass`. Existing GKE installs originally deployed with `standard-rwo` must keep `storageClassName: standard-rwo` uncommented during in-place `helm upgrade` because `StatefulSet.spec.volumeClaimTemplates` is immutable; clusters without a default `StorageClass` will leave PVCs `Pending` until `storageClassName` is set explicitly.
- **`resources`**: Configured with `2` CPU / `4Gi` memory limit and `100m` CPU / `512Mi` memory request.
- **`nodeSelector`**: Targets `cloud.google.com/gke-nodepool: main-pool`. Comment this out if your cluster does not use a `main-pool` nodepool.

### 5. Deploy ClickHouse

Deploy ClickHouse using Helm with the provided `values.yaml`:

```bash
# get chart
helm repo add clickstack https://clickhouse.github.io/ClickStack-helm-charts
helm repo update

# install operators
helm install clickstack-operators clickstack/clickstack-operators --namespace xmc-metrics --create-namespace -f values.yaml 

# install clickhouse
helm install my-clickstack clickstack/clickstack
```

### 6. Initialize Metrics Schema

Initialize the physical metrics tables, Kafka queue consumer table, and materialized view using the schema definition in [`deploy/clickhouse/schema.sql`](../../../clickhouse/schema.sql):

```bash
kubectl exec -i -n xmc-metrics statefulset/my-clickstack-clickhouse-clickhouse-0-0 -- clickhouse-client < deploy/clickhouse/schema.sql
```

---

## Verification & Connection Testing

### 1. Verify Pod and Service Status

Ensure the ClickHouse pod transitions to `Running` and the ClusterIP service is available:

```bash
kubectl get pods -n xmc-metrics -l app.kubernetes.io/name=clickhouse
kubectl get svc -n xmc-metrics
```

### 2. Test Connection via Port-Forwarding

Forward HTTP (`8123`) and TCP (`9000`) ports to your local workstation:

```bash
kubectl port-forward -n xmc-metrics svc/clickhouse 8123:8123 9000:9000
```

Verify server health using `curl`:

```bash
curl http://localhost:8123/ping
# Output should be: Ok

curl "http://localhost:8123/?query=SELECT%20version()"
```

### 3. Connect from XMC Backend

In-cluster `dashboard-service` resolves ClickHouse connection settings dynamically from `Component/clickhouse` ([pkg/clickhouse/componentconfig](../../../../pkg/clickhouse/componentconfig/resolver.go)), while local CLI tools and port-forwarded sessions connect via [pkg/clickhouse](../../../../pkg/clickhouse/clickhouse.go) environment variables.

#### In-Cluster Deployments (`Component/clickhouse` & Helm Credentials)

When the [`clickhouse` `Component` CR](../../../profiles/stable-2026a/components/clickhouse/README.md) in the `stable-2026a` profile (`xmc-profile`) is enabled (`components.clickhouse.enabled=true`) at pod startup, `dashboard-service` dynamically resolves ClickHouse connection coordinates (`host`, `nativePort`, `defaultDatabase`, `user`) and its password Secret reference (`secretName`) directly from `Component/clickhouse`, hot-swapping on subsequent CR or Secret changes without pod restarts. If you enable `Component/clickhouse` for the first time after `dashboard-service` is already running, wait for `xmc-bridge` to reconcile it (a CR still in `COMPONENT_STATE_DISABLED` counts as disabled at startup) and then restart the deployment once so it initializes the dynamic chart data engine:

```bash
kubectl wait component.xmc.dev/clickhouse -n xmc --for=condition=Ready --timeout=120s
kubectl rollout restart deployment/dashboard-service-deployment -n xmc
```

Configure `metrics.clickhouse` in [`deploy/helm/values.yaml`](../../../helm/values.yaml) to populate the release-namespace `clickhouse-secret` `Secret` when ClickHouse CSI mode is inactive (`secrets.csi.enabled` is `false` or `secrets.csi.clickhousePasswordSecretName` is empty):

```yaml
metrics:
  clickhouse:
    secretName: "clickhouse-secret" # Chart-managed Secret name when existingSecret is empty and CSI is inactive
    existingSecret: "" # Pre-existing Secret in the release namespace (skips Secret creation; takes precedence over secretName)
    password: "" # Rendered into the chart-managed Secret; mutually exclusive with existingSecret when CSI is inactive
```

`metrics.clickhouse.existingSecret` (or `metrics.clickhouse.secretName` when `existingSecret` is empty) must match `components.clickhouse.parameters.secretName` in `xmc-profile` (both default to `clickhouse-secret`): the `dashboard-service` Role only grants `get` on the umbrella-configured name. When using an externally managed Secret (for example via External Secrets Operator, Vault, AWS Secrets Manager, Azure Key Vault, or `kubectl create secret`), set `metrics.clickhouse.existingSecret`, leave `metrics.clickhouse.password: ""`, and set `components.clickhouse.parameters.secretPasswordKey` in `xmc-profile` if the Secret key differs from `clickhouse-password`.

Because `dashboard-service` reads the ClickHouse Secret dynamically via Kubernetes API calls on `/readyz` (`OptionsFingerprint`), ClickHouse Secret rotations (both chart-managed and `existingSecret`) are picked up automatically without pod restarts.

Read the addon-generated password to populate `metrics.clickhouse.password` (or your external secret store):

```bash
kubectl get secret clickhouse -n xmc-metrics -o jsonpath="{.data.clickhouse-password}" | base64 --decode
```

##### Sourcing the password from Secret Manager

`metrics.clickhouse.password` puts the credential in the release itself, where it is readable by anyone who can run `helm get values`. Releases with `secrets.csi.enabled` set to `true` should instead store it in Secret Manager and set `secrets.csi.clickhousePasswordSecretName`:

```bash
printf '%s' "$CLICKHOUSE_PASSWORD" | gcloud secrets create clickhouse-password --data-file=-
```

```yaml
secrets:
  csi:
    enabled: true
    projectNumber: "123456789"
    clickhousePasswordSecretName: "clickhouse-password"
```

The Secret Manager entry named there must exist when `clickhousePasswordSecretName` is non-empty, because the CSI mount fails for every service sharing the provider class when one of its secrets is missing (leave `clickhousePasswordSecretName: ""` on releases without ClickHouse). The chart then mounts the password at `/etc/gcp-secrets/clickhouse-password` and passes its path as `CLICKHOUSE_PASSWORD_FILE`, the same way the JWT and OAuth client secrets are handled; the `clickhouse-secret` Secret is not rendered at all.

Cluster Toolkit deployments configure the release-namespace password Secret via `clickhouse_password` (documented in the [CTK v2 Guide](../../../ctk_v2/README.md#clickhouse-connection--credentials-metrics-pipeline)) and ClickHouse endpoints via `xmc-profile`.

> [!IMPORTANT]
> Enabling `Component/clickhouse` in `xmc-profile` declares that ClickHouse is expected to be reachable, and once `dashboard-service` starts with `Component/clickhouse` enabled, its readiness probe enforces it: while the chart data engine cannot be built, `/readyz` fails and the pod leaves the `dashboard-service` endpoints, which stops dashboard CRUD too and not only chart data. The engine is rebuilt on demand, so pods recover on their own once ClickHouse returns, but a rollout started during a ClickHouse outage will not complete. Keep `components.clickhouse.enabled: false` in `xmc-profile` on releases that have no ClickHouse; those pods start without a data engine and answer `GetChartData` with `FailedPrecondition: data engine is not configured` (wait for `Component/clickhouse` to become `Ready` as shown above, then run `kubectl rollout restart deployment/dashboard-service-deployment -n xmc` once after first enabling it).

#### Local Tooling & Port-Forwarded Sessions

For local CLI use (for example [`tools/xmc-diag`](../../../../tools/xmc-diag)) against a port-forwarded instance, export the variables directly:

```bash
export CLICKHOUSE_HOST="127.0.0.1"
export CLICKHOUSE_PORT="9000"
export CLICKHOUSE_DATABASE="default"
export CLICKHOUSE_USER="default"
export CLICKHOUSE_PASSWORD=$(kubectl get secret clickhouse -n xmc-metrics -o jsonpath="{.data.clickhouse-password}" | base64 --decode)
```

Or connect via DSN, which takes precedence over the individual variables:

```bash
export CLICKHOUSE_DSN="clickhouse://default:@clickhouse.xmc-metrics.svc.cluster.local:9000/default"
```

---

## Cleanup & Uninstallation

To remove the ClickHouse release and delete persistent volumes:

```bash
# Uninstall Helm release
helm uninstall clickhouse -n xmc-metrics

# Remove PersistentVolumeClaims
kubectl delete pvc -l app.kubernetes.io/instance=clickhouse -n xmc-metrics
```
