# XManager on Cloud (XMC) - Helm Chart (`deploy/helm`)

The `xmanager-cloud` Helm chart packages and deploys the core microservices of the XManager on Cloud (XMC) platform onto Kubernetes clusters (such as Google Kubernetes Engine or local KinD).

---

## Architecture Overview

The chart orchestrates the following backend and frontend microservices:

| Microservice | Role & Responsibility | Primary Dependencies |
| :--- | :--- | :--- |
| **`ess`** | Experiment State Server exposing gRPC and HTTP APIs for experiment/work unit lifecycle management. | Cloud Spanner / PostgreSQL (`experiment-db` / `ess`), Redis, Dashboard Service (optional, `dashboardServiceDeployment.enabled`, for chart artifact and `STUDY` chart provisioning) |
| **`actuator`** | Workload creation engine translating pending work units into Kubernetes `JobSet` resources. | Cloud Spanner / PostgreSQL, Kubernetes API (In-Cluster or Remote), Redis |
| **`reconciler`** | Workload status watcher observing Kubernetes `JobSet` pod events and synchronizing state back to the database. | Cloud Spanner / PostgreSQL, Kubernetes API (In-Cluster or Remote) |
| **`xid_service`** | Unique distributed identifier generator for experiments and work units. | Cloud Spanner / PostgreSQL (`xids-db` / `xid`) |
| **`ui`** | Angular-based web management console. | ESS, Dex / OAuth2 Gateway |
| **`xmc_bridge`** | Mandatory Component controller reconciling `components.xmc.dev` CRs (`xmc-profile`), probing 3P backing services, and actuating 1P component charts (e.g., `ingestion-gateway`). | ESS (Component Manager Service, CMS), Kubernetes API |
| **`dashboard_service`** | Optional dashboard & chart data service (`dashboardServiceDeployment.enabled`) resolving ClickHouse/BigQuery coordinates from `Component` CRs (falling back to static configuration). When enabled, Helm also sets `ess_dashboard_service_addr` in `ess-config`; when disabled, ESS skips `STUDY` chart auto-provisioning and marks client work-unit `ChartArtifact` payloads `FAILED`. | Cloud Spanner / PostgreSQL, XID, ClickHouse / BigQuery, Kubernetes API (`Component` CRs, Secrets), Cloud Identity |
| **`rod`** | Resource Observability Dashboard (ROD) data provider serving Kueue ClusterQueue capacity, running/pending jobs, and queue-velocity APIs (`rodDeployment.enabled`, default `true`). | Kubernetes API (Kueue `clusterqueues`/`localqueues`/`resourceflavors`/`workloads`), Cloud Spanner / PostgreSQL (`experiment-db` / `ess`) |
| **`health_service`** | Platform health diagnostics, runtime configuration inspection, and global workload scheduling pause/resume controls. | Cloud Spanner / PostgreSQL (`experiment-db` / `ess`, `xids-db` / `xid`), Redis, ESS, XID, Log Monitor, Cloud Identity |
| **`log_monitor`** | Pub/Sub subscriber turning filtered workload log entries into work unit status messages. Needs the subscription from `deploy/ctk_v2/modules/log_monitor`. | Pub/Sub, Cloud Spanner / PostgreSQL (`experiment-db` / `ess`) |

---

## Configuration Reference (`values.yaml`)

### 1. Global & Environment Settings

```yaml
projectId: ""              # Optional Google Cloud Project ID (leave empty on non-GCP clusters)
environment: "dev"         # Deployment environment tag ("dev", "staging", "prod")
domainSuffix: "example.com"
clusterName: ""            # Optional cluster name (XMC_CLUSTER_NAME for actuator/reconciler; auto-detected on GKE)
clusterLocation: ""        # Optional cluster location (XMC_CLUSTER_LOCATION for actuator/reconciler; auto-detected on GKE)

isDevEnvironment: false    # Set to true for local development / KinD clusters

featureFlags:
  pause_scheduling_enabled: true  # Enable global workload scheduling pause (XMC_PAUSE_SCHEDULING_ENABLED)
  rod_resource_availability_screen: true  # Enable ROD Resource Availability tab (XMC_ROD_RESOURCE_AVAILABILITY_SCREEN)
```

#### Non-GCE / Off-GCP Cluster Metadata & Optional `projectId`

- **Automatic GCE detection**: On GKE / GCE clusters, leave `clusterName` and `clusterLocation` empty so `actuator` and `reconciler` auto-detect cluster metadata from the GCE metadata server. On non-GCE Kubernetes clusters (for example EKS, AKS, bare-metal, or on-prem clusters with `isDevEnvironment: false`), `actuator` and `reconciler` detect that they are not running on GCE via a bounded metadata probe, log a warning, and start cleanly without crashing.
- **Explicit cluster identity (`clusterName`, `clusterLocation`)**: Set top-level `clusterName` and `clusterLocation` to inject `XMC_CLUSTER_NAME` and `XMC_CLUSTER_LOCATION` into `actuator-config` and `reconciler-config` (even when `isDevEnvironment: false`). Both Deployments carry a `checksum/config` pod annotation so updates trigger automatic rollouts. In non-dev mode (`isDevEnvironment: false`), `XMC_PROJECT_ID` is emitted into `actuator-config` and `reconciler-config` only when `projectId` is a non-placeholder value **and both** `clusterName` and `clusterLocation` are set (setting `projectId` alone or with only one cluster field omits `XMC_PROJECT_ID` to preserve GKE / CTK v2 GCE metadata auto-detection). Note that top-level `clusterName` is distinct from `componentsDeployment.clusterName` (the CMS ownership fence label used by `xmc-bridge`).
- **Optional `projectId`**: `actuator`, `reconciler`, and `experiment-state-server` config validation accept an empty `projectId: ""`. When `projectId` is empty or the default placeholder `"YOUR_GCP_PROJECT_ID"`, `reconciler` automatically disables the Hypercompute MLRun client with an `INFO` log instead of attempting GCP ADC / service-account impersonation, and Helm never injects the placeholder `XMC_PROJECT_ID` into non-dev ConfigMaps. On non-GCP clusters, explicitly set `projectId: ""` rather than leaving `"YOUR_GCP_PROJECT_ID"` (which is still rendered into other chart fields such as `GCP_PROJECT_ID`, `ess-config`, `reconciler-config` `quota_project_id`, and `xid-config`, and triggers `GetIamPolicy("projects/YOUR_GCP_PROJECT_ID")` when allowlists are empty), and configure `auth.allowedEmails` or `auth.allowedDomains` since OAuth2 authorization fails closed when both allowlists and `GCP_PROJECT_ID` are empty.

### 2. Microservice Deployment Settings

Each microservice is toggled by a `*Deployment` key (for example `essDeployment`, `healthServiceDeployment`, `logMonitorDeployment`, `dashboardServiceDeployment`, `rodDeployment`), tuned through a matching runtime block (for example `healthService`, `logMonitor`, `dashboardService`, `reconciler`), and assigned its container image through a top-level `*_custom_image` key; `componentsDeployment` holds the mandatory `xmc_bridge` runtime settings and has no `enabled` toggle:

<!-- TODO: replace pre-existing actuator YAML example below with actual deploy/helm/values.yaml keys. -->
```yaml
actuator:
  enabled: true
  replicas: 1
  image:
    repository: "us-docker.pkg.dev/my-project/xmc/actuator"
    tag: "latest"
    pullPolicy: "IfNotPresent"
  resources:
    limits:
      cpu: "1000m"
      memory: "1Gi"
    requests:
      cpu: "250m"
      memory: "256Mi"

healthService:
  cacheTTL: "15s"
  forceRefreshMaxRequests: 5
  forceRefreshWindow: "5s"
  # Paused task resumption tuning (when featureFlags.pause_scheduling_enabled is true)
  schedulingResumeBatchSize: 100
  schedulingResumeMaxBacklog: 500
```

---

## Login session lifetime

`auth.sessionTtl` sets the absolute lifetime of both the signed session token and
its browser cookie. The chart passes it to the backend as `SESSION_TTL`. Use Go
duration syntax, for example `168h` for a week or `720h` for thirty days. The
value must be at least `1s`; an invalid value prevents the backend from starting.
The default is defined in `values.yaml` and `defaultSessionTTL` in
`pkg/auth/oauth2/config.go`.

```yaml
auth:
  sessionTtl: "168h"
```

Activity does not extend the lifetime. The setting applies to sessions issued
after the backend restarts; existing tokens retain their signed expiry. Longer
lifetimes also extend the period in which a copied token can be used. Logout
clears the browser cookie without revoking the token, and disabling a Google
account does not invalidate an existing session admitted by the domain allowlist.

---

## Sign-in identity checks

Sign-in requires the identity provider to report a verified email
(`email_verified`).

Emails are trimmed and lowercased before admission and in issued session tokens.
Per-experiment ACL matching is still case-sensitive, so list ACL users in
lowercase.

---

## CLI login

`xmanager login` signs the user in through the browser and stores an XMC session token
for the CLI ([google/xmc#1309](https://github.com/google/xmc/issues/1309)). The
experiment state server starts the flow on `/api/cli/login` and finishes it on the
existing `/api/callback`, reusing the Dashboard OAuth client and its redirect URI,
so no OAuth client changes are needed. The callback applies the
[sign-in identity checks](#sign-in-identity-checks) and
[deployment admission](#deployment-admission), then hands the CLI a one-time code
through its `127.0.0.1` listener. Codes live in the `CliLoginCodes` table
(Cloud Spanner / PostgreSQL, migration 016) for at most 60 seconds (120 seconds in manual mode).

`/api/cli/login` rejects cross-site web navigations and embedded frames: browsers that
report fetch metadata must send `Sec-Fetch-Site: none` and `Sec-Fetch-Dest: document`
(note that links opened from desktop apps or pasted URLs also send `Sec-Fetch-Site: none`,
and browsers that omit these headers or use plain-HTTP non-localhost origins are not
covered by fetch metadata).

Over SSH, or on a machine without a display, `xmanager login --no-browser` (also chosen
automatically) uses manual mode: the CLI prints a `/api/cli/login?mode=manual` URL
for the user to open in a browser on any device. After sign-in and admission, the
callback shows a confirmation page that names the account and warns the user to
continue only if they started `xmanager login --no-browser` themselves. Only when the
user selects **Continue** (a same-origin `POST /api/cli/code`, with admission
checked again) does the server mint a code, valid for 120 seconds and shown only
in the page body, never in a URL. The user pastes it into the terminal. Each
confirmation page works once (**Cancel** uses it up too) and for at most 5
minutes. A user can still be tricked into opening an attacker's link, confirming,
and handing over the code (consent phishing). This residual risk is the same as
for `gcloud auth login --no-browser`; the confirmation page and the code page warn
against it. The confirmation is also not bound to the browser: for its 5 minutes,
anyone who obtains the page's form value can mint the code once, which helps only
an attacker who also holds the PKCE verifier, that is, one who started the login.

The CLI then exchanges the code and its PKCE verifier on `/api/cli/token` for a
CLI session token, and sends the browser to `/api/cli/success` so the code leaves
the address bar. `auth.cliSessionTtl` sets the token's lifetime; the chart passes
it to the backend as `CLI_SESSION_TTL`. It accepts Go duration syntax from `1m` to
`720h`; any other value prevents the backend from starting. CLI tokens cannot be
refreshed: the user runs `xmanager login` again when the token expires.

```yaml
auth:
  cliSessionTtl: "12h"
```

The CLI token is accepted only as a bearer token, never as the Dashboard cookie,
and every request re-runs [deployment admission](#deployment-admission). An issued
CLI token cannot be revoked yet: it stays valid until it expires or the user is no
longer admitted.

The CLI login endpoints are not served with `auth.mockAuth` or
`auth.disableAuthentication`, or when the server has no CLI login code store.

---

## Deployment admission

Every authenticated caller must be admitted to the deployment before any per-experiment ACL is
checked. This applies to browser and HTTP API requests, to gRPC calls to the experiment state
server (exposed through the gateway), and to the in-cluster gRPC APIs of the XID, dashboard and
health services. The rod-data-provider gRPC port is in-cluster only, is not part of its Service,
and performs no authentication. A caller is admitted when it matches, in order:

1. `auth.allowedEmails` (`ALLOWED_EMAILS`),
2. `auth.allowedDomains` (`ALLOWED_DOMAINS`), or
3. a direct binding of `auth.authorizedIamRole` (`AUTHORIZED_IAM_ROLE`) on `projectId` for the
   `user:`, `serviceAccount:` or `domain:` principal. Owner, editor and group bindings do not count.

Human users and service accounts that call gRPC directly, such as CI runners or workloads using
their own ID token, need one of these entries. The Component Manager Service additionally admits
`gcpServiceAccount`, the account `xmc-bridge` runs as; no other service admits it by identity.
`auth.disableAuthentication: true` skips admission on both HTTP and gRPC; it works only in
binaries built with `gotags = ["mockauth"]` on local development clusters (see
[Disabling authentication](#disabling-authentication)).

---

## Disabling authentication

`auth.disableAuthentication: true` (`DISABLE_AUTHENTICATION`) turns off authorization checks such
as CMS authorization and admin checks. The chart refuses to render it unless `isDevEnvironment`
is true.

Like mock authentication, disabling authentication is compiled only into Go binaries built with
`gotags = ["mockauth"]`. Published images refuse to start when `DISABLE_AUTHENTICATION` is true.

---

## Mock authentication

`auth.mockAuth` replaces sign-in with a fixed test identity and is meant for local
development only. The chart refuses to render it unless `isDevEnvironment` is
true.

Mock authentication is compiled only into Go binaries built with
`gotags = ["mockauth"]` (for example `//cmd/experiment_state_server:experiment_state_server_dev`).
Published images are always built from untagged binaries, so every service in them refuses to
start when `MOCK_AUTH` is true instead of silently ignoring it. Use Dex for authentication on
development clusters.

---

## Out-of-Cluster & Remote Kubernetes Configuration (`k8s.remote`)

By default, the `actuator` and `reconciler` controllers manage `JobSet` and `Workload` resources on the Kubernetes cluster where they are deployed (using standard in-cluster service account tokens via `rest.InClusterConfig()`).

For hybrid topologies—such as running the control plane locally inside a lightweight KinD cluster while executing real workloads on a remote Google Kubernetes Engine (GKE) cluster—the chart supports mounting an external static kubeconfig.

### Configuration

Set the `k8s.remote` values in your Helm overrides:

```yaml
k8s:
  remote:
    enabled: true                     # Enable out-of-cluster Kubernetes client routing
    secretName: "remote-k8s-config"   # Name of the Kubernetes Secret containing the kubeconfig
    kubeconfigKey: "kubeconfig"       # Key in the Secret holding the raw kubeconfig YAML
```

### How It Works

1. **Volume Mount**: When `k8s.remote.enabled` is `true`, the chart creates a Secret volume mount in both the `actuator` and `reconciler` Deployments:
   - Mount Path: `/etc/remote-k8s`
   - File Path: `/etc/remote-k8s/kubeconfig` (or the key configured in `kubeconfigKey`)
2. **Environment Variable Injection**: Injects `KUBECONFIG=/etc/remote-k8s/kubeconfig` into the controller containers.
3. **Client Initialization**:
   - The Go Kubernetes client loading rules (`cmd/actuator/k8s_client/client.go`) inspect `KUBECONFIG` and fall back to `/etc/remote-k8s/kubeconfig` if present.
   - If `k8s.remote.enabled` is `false`, the controllers communicate strictly with the in-cluster API server via in-cluster service account tokens.
4. **Token Authentication Parity**: Because the target kubeconfig uses a static ServiceAccount bearer token minted on the remote cluster (e.g. via `kubectl create token actuator-service-account`), no Google Cloud SDK or `gcloud` binaries are required inside the controller images.

### Creating the Remote Kubeconfig Secret Manually

If you are deploying Helm manually rather than using `tools/dev_env/dev_env.py up --remote-k8s`, provision the Secret before installing the chart:

```bash
kubectl create secret generic remote-k8s-config \
  --namespace xmc \
  --from-file=kubeconfig=/path/to/target/cluster/kubeconfig
```

---

## Deployment Modes

### Local KinD Deployment

When deploying locally with KinD, use the local development values profile:

```bash
helm upgrade --install xmc deploy/helm \
  -n xmc \
  --create-namespace \
  -f deploy/helm/values.yaml \
  -f deploy/helm/values-local.yaml
```

### Production GKE Deployment

Production installations typically deploy via HPC Cluster Toolkit blueprints (`deploy/ctk_v2/`) which render values dynamically from `xmanager-cloud-deployment.yaml`.

### Non-GKE Kubernetes Deployments (EKS, AKS, Vanilla K8s, KinD)

GKE-specific networking (`networking.gke.io/v1 HealthCheckPolicy`) and `VerticalPodAutoscaler` (`autoscaling.k8s.io/v1`) resources are enabled by default for backward compatibility with GKE deployments and can be disabled via Helm values on clusters that do not install those CRDs:

```yaml
vpa:
  enabled: false        # Omit actuator-vpa and reconciler-vpa (autoscaling.k8s.io/v1)

gateway:
  enabled: true         # Set to false to omit Gateway, HTTPRoutes, and HealthCheckPolicy altogether
  gke:
    enabled: false      # Omit GKE-only networking.gke.io/v1 HealthCheckPolicy
  staticIp: ""          # Clear staticIp when using a non-GKE Gateway API implementation
```

- Set `gateway.enabled: false` and `vpa.enabled: false` when managing ingress externally (for example, via an existing `Ingress` controller or port-forwarding) so the chart emits no `cloud.google.com/*`, `networking.gke.io/*`, or `autoscaling.k8s.io/*` CRDs.
- When keeping Kubernetes Gateway API enabled (`gateway.enabled: true`) on a non-GKE cluster, set `gateway.gke.enabled: false`, override `gateway.className` for your controller, and set `gateway.staticIp: ""` to avoid rendering a GKE `NamedAddress` entry.

### PostgreSQL Credentials, Rollouts & Pool Sizing

When `database.backend: "postgres"` is set:

- **Secret management (`existingSecret` & `existingSecretPasswordKey`)**:
  - By default (`database.postgres.existingSecret: ""`), the chart renders `Secret/postgres-secret` from `database.postgres.password` (`key: postgres-password`) and wires `POSTGRES_PASSWORD` into all 8 DB-backed Deployments and the migration Job (`postgres-migrations-r<revision>`).
  - For externally managed credentials (External Secrets Operator, Vault, Sealed Secrets, or `kubectl create secret`), set `database.postgres.existingSecret` to the Secret name in the release namespace and leave `database.postgres.password: ""`. Setting both `existingSecret` and a non-empty `password` fails template rendering to prevent silent misconfiguration. Use `database.postgres.existingSecretPasswordKey` (default: `"postgres-password"`, must be non-empty when `existingSecret` is set) to select the password key inside `existingSecret`; when `existingSecret` is set, the chart skips rendering `postgres-secret.yaml`.
- **Password rotation rollouts (`checksum/postgres-secret`)**:
  - When `database.backend: "postgres"` and `database.postgres.existingSecret` is empty (chart-managed `postgres-secret`), all 8 DB-backed Deployments carry a `checksum/postgres-secret` pod annotation derived from `templates/postgres-secret.yaml`, so rotating `database.postgres.password` in Helm triggers a rolling restart across all services. The annotation is omitted for Spanner and `existingSecret` deployments.
  - When using `database.postgres.existingSecret`, in-place out-of-band Secret rotations do not change Helm-rendered manifests and require an operator rollout (`kubectl rollout restart`) or a controller such as Reloader.
- **Connection pool limit (`database.postgres.maxConns`)**:
  - Set `database.postgres.maxConns` to a positive integer (`1..2147483647`) to render `POSTGRES_MAX_CONNS` into `db-config` (triggering a rollout via `checksum/db-config`). Leaving it at `0` (default) omits `POSTGRES_MAX_CONNS` so `pgxpool` uses its default of `max(4, runtime.NumCPU())` per pool.
  - **Sizing guidance**: With default HPAs (`ess` 3–10 replicas, `xid` 3–10 replicas) plus the single-replica DB-backed services (`actuator`, `reconciler`, `rod`, `log-monitor`, and `health-service`, which opens 2 pools for ESS and XID), default deployments run **12–26 connection pools** concurrently across 7 active DB-backed Deployments (`dashboardServiceDeployment.enabled` defaults to `false`), or **13–27 connection pools** once `dashboard-service` is enabled. Size `maxConns` so `max_pools * maxConns` stays safely below your PostgreSQL instance's `max_connections` (leaving headroom for admin and migration connections; for example, `maxConns: 5` keeps 26–27 pools at `<= 130–135` connections).
- **Custom PostgreSQL CA bundle (`caCertConfigMap` & `caCertKey`)**:
  - For PostgreSQL instances whose server certificate is signed by a CA outside the container's default trust store (such as Cloud SQL direct private-IP TLS, AWS RDS/Aurora, AlloyDB, or an internal enterprise CA), create (or update idempotently) a ConfigMap in the release namespace **before** running `helm upgrade`:
    ```bash
    kubectl create configmap postgres-ca --from-file=ca.crt=server-ca.pem -n xmc --dry-run=client -o yaml | kubectl apply -f -
    ```
  - Set `database.postgres.caCertConfigMap: "postgres-ca"` (and optionally `database.postgres.caCertKey`, default `"ca.crt"`). The chart mounts the projected `ca.crt` read-only at `/etc/postgres-ca` on all 8 DB-backed Deployments and both containers of `postgres-migrations-r<revision>`, and renders `PGSSLROOTCERT: "/etc/postgres-ca/ca.crt"` into `db-config`.
  - Using `PGSSLROOTCERT` (rather than `SSL_CERT_FILE`) scopes the custom CA exclusively to PostgreSQL connections (`pgx/v5` and `lib/pq`) so outbound HTTPS calls to Google APIs and OAuth2 continue using `/etc/ssl/certs/ca-certificates.crt`. Note that `PGSSLROOTCERT` **replaces** (does not append to) the container's system root CAs for PostgreSQL connections, so include both old and new CAs in the PEM bundle during rotation.
  - **`sslMode` requirements**: Setting `caCertConfigMap` requires `database.postgres.sslMode` to be `"verify-full"` (default) or `"verify-ca"` and a non-empty `caCertKey` (other `sslMode` values fail Helm rendering). Use `sslMode: "verify-ca"` when connecting by raw private IP to a server whose certificate lacks IP SANs (such as Cloud SQL's default `GOOGLE_MANAGED_INTERNAL_CA` or AlloyDB raw private IP); use `sslMode: "verify-full"` when connecting via a hostname present in the certificate's SAN (such as Cloud SQL managed DNS or an AWS RDS endpoint).
  - Because `pgxpool` reads `PGSSLROOTCERT` once at startup, in-place updates to the ConfigMap's PEM data require an operator rollout (`kubectl rollout restart` across the DB-backed Deployments, or `python3 tools/dev_env/dev_env.py gke-upgrade --only restart --config <path>`) or a controller such as Reloader.

### PostgreSQL Schema Migrations (`database.postgres.runMigrations`)

When `database.backend: "postgres"` is set, the chart renders a regular `batch/v1` `Job` (`templates/postgres/migrations-job.yaml`, named `postgres-migrations-r<revision>`, without a `helm.sh/hook` annotation) by default (`database.postgres.runMigrations: true`). The Job sequentially runs `--command=up --connect_timeout=90s` for `xid` (via `initContainers`) and `ess` (via `containers`) concurrently with Deployment rollouts using the `db-config` ConfigMap and the configured PostgreSQL password Secret (`database.postgres.existingSecret` or `postgres-secret`). Direct Helm installs must override `postgres_migrator_custom_image` in `values.yaml` (Cluster Toolkit auto-wires it from `image_registry`). When running `helm upgrade --install` manually against PostgreSQL, pass `--wait --wait-for-jobs --timeout 10m` so Helm blocks until both the migration Job and the rolling Deployments complete (matching Cluster Toolkit's `wait: true`, `wait_for_jobs: true`, and `timeout: 600`). Set `database.postgres.runMigrations: false` to skip the Job when managing PostgreSQL DDL out-of-band.

### ClickHouse Credentials (`metrics.clickhouse.existingSecret`)

When ClickHouse CSI mode is inactive (`secrets.csi.enabled: false` or `secrets.csi.clickhousePasswordSecretName: ""`), `dashboard-service` reads the ClickHouse password from a release-namespace Kubernetes `Secret` configured under `metrics.clickhouse`:

- **Chart-managed Secret (default)**: Leave `metrics.clickhouse.existingSecret: ""` to let Helm render `templates/metrics/clickhouse-secret.yaml` using `metrics.clickhouse.secretName` (default: `"clickhouse-secret"`) and `metrics.clickhouse.password` (stored under key `clickhouse-password`).
- **Externally managed Secret (`metrics.clickhouse.existingSecret`)**: For credentials synced by External Secrets Operator, Vault, AWS Secrets Manager, Azure Key Vault, Sealed Secrets, or `kubectl create secret`, set `metrics.clickhouse.existingSecret` to the pre-existing Secret name in the release namespace and leave `metrics.clickhouse.password: ""`:
  - The chart skips rendering `templates/metrics/clickhouse-secret.yaml` so Helm never overwrites or conflicts with the externally managed Secret.
  - `metrics.clickhouse.existingSecret` takes precedence over `metrics.clickhouse.secretName` when granting `get` permission in the `dashboard-service-components-reader` Role.
  - Setting both `metrics.clickhouse.existingSecret` and a non-empty `metrics.clickhouse.password` fails template rendering when ClickHouse CSI mode is inactive.
  - Configure `components.clickhouse.parameters.secretName` in `xmc-profile` to match `metrics.clickhouse.existingSecret` (and `components.clickhouse.parameters.secretPasswordKey` if the Secret key differs from `"clickhouse-password"`).
  - **Migrating an existing release in place**: `templates/metrics/clickhouse-secret.yaml` does not carry `helm.sh/resource-policy: keep`, so switching an existing release from chart-managed `clickhouse-secret` to `metrics.clickhouse.existingSecret` using the same Secret name causes `helm upgrade` to prune the previously chart-managed Secret (running `dashboard-service` pods keep serving via `pingActive` fallback, but new or restarted pods fail `/readyz` until the Secret exists again). Either point `metrics.clickhouse.existingSecret` (and `components.clickhouse.parameters.secretName` in `xmc-profile`) at a **new** Secret name, or ensure an external reconciler (such as ESO or Vault) recreates and re-syncs the Secret immediately after `helm upgrade`.
- **Zero-restart credential rotation**: Unlike PostgreSQL (`secretKeyRef` environment variables), `dashboard-service` reads the ClickHouse Secret dynamically via the Kubernetes API on its `/readyz` probe (`OptionsFingerprint`) and hot-swaps connections with fail-safe fallback. ClickHouse Secret rotations—both chart-managed and `existingSecret`—are picked up automatically without pod restarts.
- **GCP Secret Manager CSI**: When both `secrets.csi.enabled: true` and `secrets.csi.clickhousePasswordSecretName` are set, the password is mounted via CSI (`/etc/gcp-secrets/clickhouse-password`) and both `metrics.clickhouse.existingSecret` and `metrics.clickhouse.password` are ignored.

### Redis Credentials & TLS (`redis.existingSecret`, `redis.tls.*`)

XMC requires a **non-cluster Redis >= 6.2** instance (standalone or managed Redis with **Cluster Mode Disabled**, such as Memorystore for Redis, AWS ElastiCache with Cluster Mode Disabled, or Azure Cache for Redis). Redis Cluster Mode Enabled is not supported because XMC's delayed task queue relies on multi-key Lua scripts.

Keep `redisAddr` strictly in `host:port` form (never embed URL schemes or credentials such as `rediss://user:pass@host:port`, which `redisclient` rejects fail-closed and ConfigMaps such as `health-config` expose via `ListConfigs`).

- **Chart-managed Secret (default)**: Leave `redis.existingSecret: ""` to let Helm render [`templates/ess/redis.yaml`](templates/ess/redis.yaml) (`Secret/redis-secret` with key `redis-password` populated from `redisPassword`). All three core Redis workloads (`ess`, `actuator`, `health-service`) carry a `checksum/redis-secret` pod annotation derived from `templates/ess/redis.yaml`, so rotating `redisPassword` in Helm triggers a rolling restart automatically.
- **Externally managed Secret (`redis.existingSecret`)**: For credentials synced by External Secrets Operator, AWS Secrets Manager, Azure Key Vault, Vault, Sealed Secrets, or `kubectl create secret`, set `redis.existingSecret` to the pre-existing Secret name in the release namespace and leave `redisPassword` unset (`""`) or at its default placeholder (`"YOUR_REDIS_PASSWORD"`):
  - The chart skips rendering `templates/ess/redis.yaml` and omits `checksum/redis-secret` (out-of-band Secret rotations require `kubectl rollout restart` or a controller such as Reloader).
  - Setting `redis.existingSecret` alongside a non-empty, non-placeholder `redisPassword` fails template rendering.
  - Customize the password key with `redis.existingSecretPasswordKey` (default `"redis-password"`, must be non-empty when `existingSecret` is set).
  - For Redis 6+ ACL users (for example AWS ElastiCache RBAC or Memorystore ACLs), set either `redis.existingSecretUsernameKey` (reading `REDIS_USERNAME` from the same `existingSecret`) or `redis.username` (mutually exclusive).
  - **Migrating an existing release in place**: `templates/ess/redis.yaml` does not carry `helm.sh/resource-policy: keep`, so switching an existing release from chart-managed `redis-secret` to `redis.existingSecret: "redis-secret"` causes `helm upgrade` to prune the old `redis-secret` Secret. Create a differently named Secret first (recommended) or annotate the existing Secret with `helm.sh/resource-policy: keep` before running `helm upgrade`.
- **TLS 1.2+ & Custom CA Bundle (`redis.tls.*`)**:
  - Set `redis.tls.enabled: true` to inject `REDIS_TLS_ENABLED="true"` and enforce TLS 1.2+ using system root CAs (suitable for Azure Cache for Redis on port `6380` or AWS ElastiCache with in-transit encryption).
  - For private/custom CAs (such as Memorystore `SERVER_AUTHENTICATION`), create a ConfigMap holding the PEM CA bundle in the release namespace before `helm upgrade`, and set `redis.tls.caCertConfigMap` (and optionally `redis.tls.caCertKey`, default `"ca.crt"`). The chart mounts the projected `ca.crt` read-only at `/etc/redis-ca` and sets `REDIS_TLS_CA_CERT_FILE="/etc/redis-ca/ca.crt"`.
  - For IP-addressed TLS endpoints whose server certificate uses a DNS SAN, set `redis.tls.serverName` to inject `REDIS_TLS_SERVER_NAME`.
  - Setting `redis.tls.caCertConfigMap` or `redis.tls.serverName` while `redis.tls.enabled` is `false`, or leaving `redis.tls.caCertKey` empty when `caCertConfigMap` is set, fails Helm rendering.
- **Scope note**: These `redis.*` settings apply to the core umbrella workloads (`ess`, `actuator`, `health-service`). Propagating Redis `existingSecret` and TLS configuration through `xmc-bridge` into the opt-in preview `stable-2026b/hpo` profile is tracked separately.

```yaml
redisAddr: "my-redis.example.com:6380"
redisPassword: ""
redis:
  existingSecret: "my-redis-credentials"
  existingSecretPasswordKey: "redis-password"
  existingSecretUsernameKey: "redis-username" # optional Redis 6+ ACL user
  tls:
    enabled: true
    caCertConfigMap: "redis-ca"               # optional custom PEM CA bundle
    caCertKey: "ca.crt"
    serverName: ""                            # optional SNI override for IP endpoints
```

---

## Certificates, BYO TLS & Zero-`cert-manager` Deployments

By default, the chart uses `cert-manager` (`certs.type: "gts"` and `certs.validator.existingSecret: ""`) to provision Gateway TLS certificates and the internal `validation-secret` RSA key pair. Clusters without `cert-manager` CRDs — or environments managing TLS certificates externally (for example via Vault, External Secrets Operator, or an upstream ingress/LB) — can disable all `cert-manager.io/v1` resources using the two settings below.

### Gateway TLS (`certs.type`)

When `gateway.enabled: true` and `gateway.certMap: ""`, `certs.type` must be one of:

- `"gts"` (default): Google Trust Services ACME via `cert-manager` (renders `gts-prod-issuer`, `gts-eab-secret`, `experiment-state-server-cert`, and `xmc-bootstrap-tls`).
- `"letsencrypt"`: Let's Encrypt ACME via `cert-manager` (renders `letsencrypt-prod-issuer`, `experiment-state-server-cert`, and `xmc-bootstrap-tls`).
- `"self-signed"`: Self-signed certificate via `cert-manager` (renders `self-signed-issuer`, `experiment-state-server-cert`, and `xmc-bootstrap-tls`).
- `"existing"`: Bring-your-own TLS Secret. Expects a pre-existing `kubernetes.io/tls` Secret named by `gateway.sslCertificateName` (default `"xmc-grpc-tls"`) in the release namespace **before** running `helm upgrade --install`. Skips all `cert-manager` Gateway templates and `xmc-bootstrap-tls`, attaching only `gateway.sslCertificateName` as the Gateway's single `certificateRef`.
  - **Required SANs**: The certificate in `gateway.sslCertificateName` must cover all three configured hostnames — `uiHostname`, `apiHostname`, and `grpcHostname` (matching [`templates/certs/ess-grpc-cert.yaml`](templates/certs/ess-grpc-cert.yaml)) — or a matching wildcard; otherwise API/gRPC traffic through the Gateway fails TLS verification.
  - **Migrating an existing release off `cert-manager`**: Switching an existing release to `certs.type: "existing"` (reusing `xmc-grpc-tls`) or `certs.validator.existingSecret: "validation-secret"` deletes `Certificate/experiment-state-server-cert` and `Certificate/validator-ca`. On clusters running `cert-manager` with `--enable-certificate-owner-ref=true`, Kubernetes garbage-collects the backing `Secret` when the `Certificate` is deleted. Use a distinct Secret name or strip `metadata.ownerReferences` from the Secret before upgrading.
  - **Orphaned `xmc-bootstrap-tls`**: Because [`templates/ess/bootstrap-tls.yaml`](templates/ess/bootstrap-tls.yaml) carries `"helm.sh/resource-policy": keep`, migrating an existing release to `certs.type: "existing"` detaches `xmc-bootstrap-tls` from the `Gateway` while leaving the old Secret (and its self-signed private key) in the namespace until deleted manually (for example, `kubectl delete secret xmc-bootstrap-tls -n xmc`).

When `gateway.enabled: false` or `gateway.certMap` is non-empty, all Gateway certificate templates (and `xmc-bootstrap-tls`) are omitted and `certs.type` validation is inactive.

> **GKE HTTP-01 caveat:** The `gts` and `letsencrypt` ACME issuers use `http01.gatewayHTTPRoute` solvers attached to the XMC `Gateway` and rely on `xmc-bootstrap-tls` so GKE Gateway listeners come up before ACME issuance completes. Under `certs.type: "existing"`, `xmc-bootstrap-tls` is omitted because your pre-existing `gateway.sslCertificateName` Secret must already be valid and present in the release namespace.

### External Task Signing / Verification Secret (`certs.validator.existingSecret`)

`ess` signs work-unit payloads using `/etc/signing-key/tls.key` and `actuator` verifies them using `/etc/verification-key/tls.crt`. To supply this key pair externally without `cert-manager`:

1. Generate an **RSA PKCS#8** private key (`>= 2048`-bit, `-----BEGIN PRIVATE KEY-----`) and matching X.509 certificate, create a `kubernetes.io/tls` Secret in the release namespace, and remove the local key material from disk:

   ```bash
   (
     umask 077
     openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out tls.key
     openssl req -new -x509 -key tls.key -out tls.crt -days 365 -subj "/CN=validator-ca"
     kubectl create secret tls my-validation-secret \
       --cert=tls.crt \
       --key=tls.key \
       -n xmc
     rm -f tls.key tls.crt
   )
   ```

   > **Important:** `tls.key` **must** be an RSA key of **at least 2048 bits** (enforced by Tink RS256) in PKCS#8 PEM encoding (`openssl genpkey`, producing `-----BEGIN PRIVATE KEY-----`), not legacy PKCS#1 (`-----BEGIN RSA PRIVATE KEY-----`), because [`internal/security/keyreloader/key_reloader.go`](../../internal/security/keyreloader/key_reloader.go) parses keys strictly with `x509.ParsePKCS8PrivateKey`. `tls.crt` must be a valid, currently active X.509 certificate matching that RSA key. Both `ess` and `actuator` load keys eagerly at startup (a missing or invalid Secret fails pod startup) and hot-reload rotated Secret files natively without pod restarts.
   >
   > **Rotation skew & restart caveat:** Because `ess` and `actuator` mount the same Secret, kubelet propagates Secret volume updates asynchronously across pods (~60–120s skew), and `VerifierReloader.recentKeys` in [`internal/security/keyreloader/key_reloader.go`](../../internal/security/keyreloader/key_reloader.go) is in-memory only and dropped on pod restart. Updating `tls.key` and `tls.crt` simultaneously in-place can therefore cause transient verification failures if `ess` reloads before `actuator` or if an `actuator` pod restarts during the propagation window.

2. Configure Helm to mount the pre-existing Secret (this omits `validator-cert.yaml` and omits `issuer.yaml` unless `certs.type: "self-signed"` is active on the Gateway):

   ```yaml
   # Option A: External ingress/proxy (gateway disabled, zero cert-manager CRDs)
   gateway:
     enabled: false
   certs:
     validator:
       existingSecret: "my-validation-secret"
   ```

   ```yaml
   # Option B: Gateway enabled with BYO TLS Secret (zero cert-manager CRDs)
   gateway:
     enabled: true
     sslCertificateName: "my-gateway-tls"
   certs:
     type: "existing"
     validator:
       existingSecret: "my-validation-secret"
   ```
