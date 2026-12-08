# Nightly Test-Only In-Cluster PostgreSQL

This package provides a **CI/nightly test-only** in-cluster PostgreSQL 16 fallback (`postgres:16-alpine`) used by [`.github/workflows/deploy-gke.yml`](../../../.github/workflows/deploy-gke.yml) and [`.github/workflows/nightly-build.yml`](../../../.github/workflows/nightly-build.yml) when deploying the PostgreSQL nightly environment without an external managed PostgreSQL instance.

> [!IMPORTANT]
> Production and user-managed XMC deployments (`deploy/helm/`, `deploy/ctk_v2/`, `deploy/addons/`, `tools/dev_env/`, and [`INSTALL.md`](../../../INSTALL.md)) strictly require Bring-Your-Own (BYO) PostgreSQL. This package is isolated under `tools/nightly_tests/` and is never bundled into product deployment charts or blueprints.

## Files

- [`postgres.yaml`](postgres.yaml): Single-replica PVC-backed (`20Gi`) `postgres:16-alpine` `StatefulSet` and `ClusterIP` `Service` (`postgres.<namespace>.svc.cluster.local:5432`) reading credentials from `Secret/postgres-credentials`.
- [`setup_nightly_postgres.py`](setup_nightly_postgres.py): Pure-stdlib idempotent setup script that ensures the target namespace, `postgres-credentials` Secret (applied via stdin), `StatefulSet`/`Service`, role password synchronization on existing PVCs, and both ESS and XID databases exist.
- [`setup_nightly_postgres_test.py`](setup_nightly_postgres_test.py): Hermetic Bazel unit tests (`bazel test //tools/nightly_tests/postgres/...`).

## Environment Variables

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `POSTGRES_PASSWORD` | Yes | — | Password written to `Secret/postgres-credentials` and synced via `ALTER USER` on `postgres-0`. |
| `POSTGRES_USER` | No | `xmc` | PostgreSQL role name (must match `^[A-Za-z_][A-Za-z0-9_]*$`). |
| `POSTGRES_ESS_DATABASE` | No | `xmc_ess` | Experiment State Server database name. |
| `POSTGRES_XID_DATABASE` | No | `xmc_xid` | XID service database name. |
| `POSTGRES_NAMESPACE` | No | `xmc-postgres` | Kubernetes namespace where the Secret, Service, and StatefulSet are applied. |
| `POSTGRES_ROLLOUT_TIMEOUT` | No | `180s` | Timeout passed to `kubectl rollout status statefulset/postgres`. |

## Interaction with `deploy-gke.yml`

- Controlled by the opt-in `enable_in_cluster_postgres` workflow input (default `false`; enabled only on `deploy-nightly-postgres` in [`nightly-build.yml`](../../../.github/workflows/nightly-build.yml)).
- Activates **only** when `database_backend == 'postgres'`, `enable_in_cluster_postgres == true`, and `GCP_POSTGRES_HOST` is unset. Providing an external `GCP_POSTGRES_HOST` (or `postgres_host` input) always takes precedence.
- Because `postgres:16-alpine` is deployed without TLS, the in-cluster fallback unconditionally sets `postgres_ssl_mode: "disable"`.
- On existing clusters, `setup_nightly_postgres.py` runs before `gke-deploy`. On first-time cluster creation, `deploy-gke.yml` runs `gke-deploy --stop-after prereqs`, provisions in-cluster PostgreSQL, and then runs `gke-deploy --start-from app` (with `--skip-verification`).
