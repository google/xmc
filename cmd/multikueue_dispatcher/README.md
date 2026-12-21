# External MultiKueue Dispatcher (`cmd/multikueue_dispatcher`)

`multikueue_dispatcher` is a standalone, Kueue-native External MultiKueue Dispatcher daemon for multi-region Kubernetes fleets. It resolves cross-region GPU/CPU bin-packing and region-stockout recovery gaps tracked in [google/xmc#1635](https://github.com/google/xmc/issues/1635) and [google/xmc#1636](https://github.com/google/xmc/issues/1636).

---

## Purpose & Isolation Boundary

The dispatcher runs on a MultiKueue management cluster alongside stock Kueue (`v0.18.2` through `v0.21.x`, via `multiKueue.dispatcherName`) and intentionally carries **zero coupling** to XMC internal services (`xmanager_cloud/cmd/...`, `xmanager_cloud/internal/...`), XMC CRDs, Spanner/PostgreSQL, Redis, Workload Identity bindings, or `sigs.k8s.io/kueue/pkg/workload`.

Keeping the package boundary strictly limited to Kubernetes/Kueue public APIs (`sigs.k8s.io/kueue/apis/kueue/v1beta2`, `k8s.io/api`, `k8s.io/apimachinery`, `k8s.io/client-go`, `sigs.k8s.io/controller-runtime`) and the Go standard library allows the binary to:

- Deploy independently on any XMC or plain Kubernetes MultiKueue fleet without XMC control-plane dependencies.
- Build both via Bazel OCI packaging (`//cmd/multikueue_dispatcher:multikueue_dispatcher_image_tarball`) and via plain `go build` for non-Bazel users.
- Graduate cleanly into an upstream or shared Kueue external dispatcher library in the future.

---

## Kueue MultiKueue Integration & Phased Rollout

When Kueue's MultiKueue controller is configured with an external dispatcher name matching `--dispatcher-name`, Kueue defers cluster nomination for pending `kueue.x-k8s.io/v1beta2` `Workload` objects until the external dispatcher nominates one or more eligible `MultiKueueCluster` targets.

The implementation rolls out incrementally across a vertical PR stack:

| Slice | Scope | Status in Tree |
| :--- | :--- | :--- |
| **PR 1a** | Standalone entrypoint (`cmd/multikueue_dispatcher`), Bazel binary & OCI image target, 18 CLI flags & validation, and Tier 2 `Runtime` composition root (`pkg/multikueue_dispatcher/config.go`). | Landed ([PR #1901](https://github.com/google/xmc/pull/1901)) |
| **PR 1b-1** | Core Tier 1 base `Workload` reconciler (Guards 1–4 & 6, `CacheStale`, `RequeueAfter`, secondary informer pre-registration, `MaxConcurrentReconciles: 1`, request-scoped logging, stepping-stone selector) and Tier 2 `NewReconcilerSetup` fail-closed fallbacks (`setup.go`) wired into `cmd/multikueue_dispatcher/main.go`. | **Current PR** |
| **PR 1b-2** | Guard 5 upstream Kueue v0.18.2 parity (`WorkloadOwnerUIDIndex`, active sibling filtering, `job-owner-gvk`, `component-workload-index`, `workload-slice-replacement-for`), Guard 7 worker LQ/CQ `StopPolicy`-before-`Active` + `QueueHeld`, and `Workload` event predicates (`predicate.go`). | Follow-up |
| **PR 1b-3** | Per-pod & workload resource extractor (`resources.go`: `UseLimitsAsMissingRequests`, KEP-753 native sidecars, KEP-2837 `PodSpec.Resources`, `PodSpec.Overhead`, GCS FUSE sidecar dedup, `Count <= 0` filtering, deterministic multi-PodSet `AcceleratorKey`) wired into `Reconcile`. | Follow-up |
| **PR 1c** | Virtual gang node-fit simulator, 4-level placement scorer (`pack-first` / `tier-first`), Prometheus metrics, and 9-region synthetic test suite. | Follow-up |
| **PR 2** | Unstructured `kueue-admission` Server-Side Apply patcher, `<prefix>/state` JSON codec with eviction dedup, monotonic widening, and in-flight reservation ledger. | Follow-up |
| **PR 3** | Dynamic read-only worker informer pool (`cache.Transform`, Secret loading, `ResourceFlavor` matching, `403` degradation, unscheduled stockout watcher) and multi-cluster `envtest` suite. | Follow-up |
| **PR 4** | Deployment manifests under `deploy/addons/multikueue-dispatcher/` (`replicas: 2`, PDB, `NetworkPolicy`), manager & worker RBAC, Kueue Helm values, and install/rollback runbook. | Follow-up |

---

## Build, Test & Run

### Bazel (OCI Tarball & Unit Tests)

```bash
# Run unit tests (including OCI dev-binary guard test)
bazel test //cmd/multikueue_dispatcher/... //pkg/multikueue_dispatcher/...

# Build standalone OCI image tarball (auto-discovered by tools/dev_env/image_builder.py)
bazel build //cmd/multikueue_dispatcher:multikueue_dispatcher_image_tarball
```

### Standard Go Tooling (Non-Bazel Users)

```bash
# Build static-friendly standalone binary
go build ./cmd/multikueue_dispatcher

# Run unit tests with race detector
go test -race ./cmd/multikueue_dispatcher/... ./pkg/multikueue_dispatcher/...

# Inspect CLI flags
./multikueue_dispatcher --help
```

### Local Invocation Example

```bash
./multikueue_dispatcher \
  --kueue-namespace=kueue-system \
  --ordering-mode=pack-first \
  --leader-elect=false
```

---

## CLI Flags & Validation Invariants

All string flags trim leading and trailing whitespace during `ParseFlags`, and unexpected positional arguments are rejected.

| Flag | Type | Default | Validation Invariant & Description |
| :--- | :--- | :--- | :--- |
| `--dispatcher-name` | `string` | `multikueue-dispatcher.xmc.google.com/dispatcher` | Required (non-empty). External MultiKueue dispatcher name configured in Kueue. |
| `--annotation-prefix` | `string` | `multikueue-dispatcher.xmc.google.com` | Required (non-empty), must not end with `/`. Prefix for dispatcher annotations and cluster labels. |
| `--ordering-mode` | `string` | `pack-first` | Must be `pack-first` or `tier-first`. Selects healthy cluster sorting order. |
| `--kueue-namespace` | `string` | `kueue-system` | Required (non-empty). Namespace holding Kueue kubeconfig secrets and the leader election `Lease`. |
| `--warm-widen-timeout` | `duration` | `30s` | Must be `> 0`. Timeout before widening a warm placement nomination. |
| `--cold-widen-timeout` | `duration` | `5m` | Must be `> 0`. Timeout before widening a cold scale-up placement nomination. |
| `--workload-failure-ttl` | `duration` | `2h` | Must be `> 0`. Per-workload exclusion/demotion TTL after a cluster placement failure. |
| `--workload-retry-delay` | `duration` | `60s` | Must be `> 0` and `<= --workload-failure-ttl`. Minimum delay before retrying a failed cluster for the same workload. |
| `--fleet-cooldown-ttl` | `duration` | `15m` | Must be `> 0`. Fleet-wide stockout cooldown TTL applied to cold placements. |
| `--unscheduled-threshold` | `duration` | `8m` | Must be `> 0`. Duration a worker pod may remain `Unschedulable` before triggering stockout recovery. |
| `--max-cross-region-evictions` | `int` | `9` | Must be `>= 0`. Maximum cross-region evictions allowed per workload. |
| `--gcsfuse-cpu-overhead` | `quantity` | `250m` | Valid non-negative Kubernetes quantity. Per-pod CPU overhead added for pending pods with GKE GCS FUSE enabled. |
| `--gcsfuse-memory-overhead` | `quantity` | `256Mi` | Valid non-negative Kubernetes quantity. Per-pod memory overhead added for pending pods with GKE GCS FUSE enabled. |
| `--gcsfuse-ephemeral-storage-overhead` | `quantity` | `5Gi` | Valid non-negative Kubernetes quantity. Per-pod ephemeral-storage overhead added for pending pods with GKE GCS FUSE enabled. |
| `--leader-elect` | `bool` | `true` | Enables Kubernetes `Lease` leader election in `--kueue-namespace` (with `LeaderElectionReleaseOnCancel: true`). |
| `--leader-election-id` | `string` | `multikueue-dispatcher` | Required (non-empty) when `--leader-elect=true`. Name of the leader election `Lease`. |
| `--metrics-bind-address` | `string` | `127.0.0.1:8080` | Required (non-empty); set to `"0"` to explicitly disable metrics. Defaults to loopback so unauthenticated metrics are not exposed on all interfaces. |
| `--health-probe-bind-address` | `string` | `:8081` | Required listen address (`""` and `"0"` are rejected). Serves `/healthz` and `/readyz`. |

---

## Exit Codes

The entrypoint delegates execution to `runWith(...)` so deferred `Runtime.Close()` cleanups always execute before exiting:

| Exit Code | Meaning |
| :---: | :--- |
| `0` | Clean shutdown on `SIGINT`/`SIGTERM` (context cancellation) or `--help` flag output. |
| `1` | Runtime error: Kubernetes REST config load failure, `Runtime` initialization failure, or controller manager exit error. |
| `2` | Invalid CLI flags, unexpected positional arguments, or configuration validation failure. |

---

## Probes & Metrics Endpoints

- **`/healthz` (`:8081` by default)**: Liveness probe registered under `"ping"` using `healthz.Ping`.
- **`/readyz` (`:8081` by default)**: Readiness probe registered under `"cache-sync"`. `NewRuntime` fails closed if the controller manager or its informer cache is `nil`, pre-registers the `kueue.x-k8s.io/v1beta2` `Workload` informer with `cache.BlockUntilSynced(false)` (so follower replicas also sync the cache while waiting for the leader `Lease`), and returns `200 OK` once `WaitForCacheSync` succeeds (bounded by a 1s per-request timeout).
- **`/metrics` (`127.0.0.1:8080` by default)**: Prometheus metrics server bound to loopback by default; pass `--metrics-bind-address=0` to disable it explicitly. Empty `""` is rejected to prevent `controller-runtime` from silently defaulting to `0.0.0.0:8080`.
