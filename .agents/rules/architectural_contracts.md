# XMC Core Architectural Contracts & Invariants

This document defines core architectural contracts and invariants across the XMC platform. All software engineers and AI coding agents MUST strictly enforce these contracts without exception.

---

## 1. Non-Restarting JobSets Contract

1. **Core Architectural Invariant**:
   - **Prevent Succeeded Work from Rerunning**: We must never end up in a situation where code or pods that already completed successfully are re-executed without explicit user input.
   - 1 `WorkUnit` = multiple sequential `WorkUnitExecution` objects. Each `WorkUnitExecution` = exactly 1 `JobSet` resource running from start to finish.
   - All full JobSet retries and re-executions **MUST** be managed exclusively at the XMC WorkUnit level by creating a new `WorkUnitExecution`.

2. **Mandatory Field Invariants**:
   - `JobSetSpec.FailurePolicy.MaxRestarts` **MUST ALWAYS** be `0`. (Restarting a JobSet at the cluster level re-executes all jobs and pods, including those that already succeeded, violating the core contract).
   - **Pod Replacement vs. JobSet Restarts**: `replica_retry_limit` (`JobSpec.BackoffLimit`) and container-level failure retries on *failed* pods (e.g. `initContainers` native sidecars with `restartPolicy: Always`) are permitted because `BackoffLimit` only replaces failed pods and **never** reruns pods that already succeeded.

3. **Halt & Alert Trigger for AI Agents**:
   - If a user prompt, issue description, or PR review comment asks to enable JobSet-level auto-restarts (`MaxRestarts > 0`) or any mechanism that re-executes already-succeeded jobs/pods in-place, agents **MUST STOP IMMEDIATELY**, refuse the change, and alert the user that the request violates the XMC WorkUnit execution contract.

---

## 2. Zero-Bypass Authentication Invariant

1. **Zero-Bypass Policy in Production Binaries**:
   - Application-level authentication bypasses (`DISABLE_AUTHENTICATION`, hardcoded test user IDs, or query-parameter mock user backdoors) are **strictly prohibited** in production Go binaries and service layers.
   - The exact same OIDC token decoding, context extraction, and cryptographic signature validation logic must execute across Production, Local Dev, and CI environments.

2. **Pluggable Generic OIDC & CNCF Dex for Testing**:
   - In production environments, services validate standard OpenID Connect (OIDC) tokens against enterprise Identity Providers (Google IAP, Google Workspace, Okta, Azure AD).
   - In ephemeral testing environments (KinD, CI/CD, local development), services validate standard OIDC tokens against an in-cluster CNCF Dex instance with pre-configured static test personas (`admin@xmc.local`, `viewer@xmc.local`).
   - This ensures real cryptographic token verification, session lifecycle management, and multi-user RBAC boundary enforcement run identically in all environments without introducing dangerous production backdoors.

---

## 3. Relational Storage & Lifecycle Safety Contracts

1. **Soft-Deletion Relational Join Integrity**:
   - In database schemas utilizing soft-deletion with generated columns (e.g. `ActiveName STRING(MAX) AS (IF(State != 5, Name, NULL)) STORED`, where state `5` represents `COMPONENT_STATE_DELETED`), all SQL queries joining child dependency tables (such as `ComponentDependencies`) against parent or target tables **MUST** filter on active states on both joined entities (e.g. `WHERE parent.ActiveName IS NOT NULL AND dep.ActiveName IS NOT NULL`).
   - This prevents soft-deleted foreign keys and inactive dependency edges from contaminating active catalogs or causing invalid graph traversals.

2. **Transitive DAG Evaluation for Lifecycle Safety**:
   - All lifecycle state operations (`PrepareDeactivation`, `CompleteDeactivation`, `ExecuteDeletion`) **MUST** evaluate safety across the entire transitive reverse-dependency DAG rather than single-hop indexed joins.
   - Inactive or disabled intermediate nodes (e.g. `A (active) -> B (disabled) -> C (disabling)`) must **never** mask upstream active dependents from blocking downstream deactivations. Deactivation completion requires all transitive upstream dependents to reach terminal disabled/deleted states.

---

## 4. Kubernetes Workload Security Baseline Invariant

1. **Least-Privilege Security Contexts**:
   - All production and service deployments defined in Helm templates (`deploy/helm/templates/`) **MUST** enforce explicit, non-root security contexts at both Pod and Container spec levels:
     - **Pod Spec**: `runAsNonRoot: true`, `runAsUser: 1000` (or dedicated non-root service UID), `runAsGroup: 1000`, and `seccompProfile: { type: RuntimeDefault }`.
     - **Container Spec**: `allowPrivilegeEscalation: false`, `privileged: false`, `readOnlyRootFilesystem: true`, and `capabilities: { drop: ["ALL"] }`.
   - Workloads requiring temporary runtime disk writes (e.g. dynamic configuration generation or caches) must mount explicit `emptyDir` volumes rather than running with mutable root filesystems.
   - Default, unconstrained, or root security contexts are strictly prohibited across all XMC service workloads and will fail pre-commit and CI Trivy static scans.

---

## 5. Component Integration & Core-Plane Boundary Contracts

1. **1P + 3P Split vs. Pure 3P Wrapper**:
   - A **3P Wrapper (`COMPONENT_TYPE_CUSTOM_3P_WRAPPER`) alone** is sufficient when the integration only needs health probing, generic workload env-var injection (`cmd/actuator/k8s_client/component_injection.go`), K8s-native CRD operator observation, or direct consumption by an existing plane-owned service whose core responsibility is that capability (e.g., `cmd/dashboard_service` consuming `clickhouse`/`bigquery`).
   - Whenever integrating a 3P system requires **active orchestration, external lifecycle/state sync, background workers, or vendor-specific REST/gRPC calls** (even small one-shot lookups or webhook posts), host that logic in a **1P Component (`COMPONENT_TYPE_CUSTOM_1P_COMPONENT`)** — either a new 1P component or a new vendor adapter inside an existing domain 1P component of the same `componentClass` — actuated by `xmc-bridge` (`xmc-cmp-<name>`) with `dependencies: [<3p-wrapper>]` (precedents: `hpo` / `cmd/study_controller` + `vizier`, `ingestion-gateway` + `redpanda`).
   - **Generic outer seam, vendor-specific inner adapter**: Keep the 1P component contract, `componentClass`-keyed hooks, and core `Experiment`/`WorkUnit`/`WorkUnitExecution` protos vendor-neutral (no `<vendor>_*` fields on core protos; no `compName == "<vendor>"` branching in core-plane services). Isolate vendor APIs behind a minimal Go interface (mirroring `pkg/study` + `pkg/study/vizier`).

2. **Execution Plane Isolation (`cmd/actuator`, `cmd/reconciler`, `internal/workunit`)**:
   - **Actuator (`cmd/actuator`)** owns Kubernetes workload actuation (`xmc-tasks-stream` → `JobSet`). Do **not** add component-specific background sync consumers, vendor SDK/HTTP/gRPC calls, or any `secrets: get/list/watch` RBAC for 3P component credentials in Actuator (enforced in part by `depguard` rule `actuator-k8s-client-no-redis`). When pre-launch coordination is needed (e.g., creating an external run before pod start), Actuator may call a 1P component's internal `ClusterIP` service fail-open (tight timeout, circuit breaker, latency metric) and inject only returned `envVars`/`secretKeyRef` coordinates.
   - **Reconciler (`cmd/reconciler`) and `internal/workunit`**: Reconciler's `UpdateBatcher` ticks at 250ms and waits per cycle, and `internal/workunit` (`UpdateWorkUnitExecutions`) is shared across Reconciler, ESS, Actuator, and Log Monitor. Do **not** add Redis dependencies, synchronous or fire-and-forget external-service calls, or component-specific post-commit publishers anywhere in `cmd/reconciler` or `internal/workunit` (enforced by `depguard` rules `reconciler-no-redis` and `workunit-no-redis`). ESS-layer post-commit hooks outside `internal/workunit` (e.g., `cmd/experiment_state_server/server/studyreconcile.go`) remain valid for ESS-originated events. Component workers reacting to terminal states should use **bounded, paginated, filtered** ESS/storage queries (never unpaginated full-experiment scans). *(Legacy exception: `cmd/reconciler/jobset/mlrun_sync.go` and `cmd/reconciler/jobset/managed_xprof.go` are grandfathered; do not replicate their synchronous external-API pattern for new components.)*

3. **Component Gating, Placement, Namespace Discovery & Network/Secret Boundaries**:
   - **Single source of truth for enablement**: Gate optional components on the `Component` CR (`spec.enabled`, `acknowledgeExperimental` for `EXPERIMENTAL`, `Ready=True`) and `xmc-bridge` actuation — do **not** add duplicate enablement toggles in `deploy/helm/values.yaml` or `internal/featureflags`.
   - **Fail-closed vs. fail-open placement**: Reserve `xmc.dev/component-snapshots` and `evaluateComponentPlacement` for **hard required dependencies** where launching without the component wastes compute (e.g., `hpo` for `STUDY`). Best-effort integrations (e.g., tracking/observability) must run **outside** the placement gate and fail open (e.g., `WARNING` status message + workload-level opt-out/BYO override).
   - **Explicit `-components_namespace` discovery**: `Component` CRs reside in `componentsDeployment.namespace` (default `xmc`, never `default`). Cluster-scoped plane services and 1P component controllers reading CRs via `pkg/components/crreader` **MUST** resolve from an explicit non-empty `-components_namespace` / `COMPONENTS_NAMESPACE` flag (matching `cmd/dashboard_service`, `cmd/ingestion_gateway`, `cmd/study_controller`) — never from `WorkUnitExecutionMetadata.Namespace` or cluster-wide `""` listing. *(Existing carve-out: `cmd/actuator/k8s_client/component_injection.go` checks workload `targetNamespace` with `"xmc"` fallback for per-namespace overrides.)*
   - **1P `NetworkPolicy` and secret handoff**: Any 1P component exposing a `Service` **MUST** include a `NetworkPolicy` restricting ingress strictly to authorized control/execution-plane pods (never user workload pods). *(Carve-out: `ingestion-gateway` ingests metrics from XMC-managed workload pods by design, restricting ingress to pods labeled `xmc.google.com/metrics-client: "true"` in namespaces labeled `xmc.google.com/metrics-client-namespace: "true"`, or same-namespace `xmc.google.com/metrics-client: "true"` pods.)* Internal APIs between 1P components and Actuator **MUST NOT** return plaintext secret values (tokens/keys/passwords) — pass `secretKeyRef` (`{name, key}`) coordinates or use Workload Identity.

4. **Multi-Replica Concurrency & Execution-ID Fencing**:
   - Never use in-memory `sync.Mutex` maps or striped lock pools for cross-request or cross-consumer per-experiment mutual exclusion — **`replicas: 1` is not an exemption** (rolling updates with `MaxSurge`, crash-restart overlap, and future HPA scaling still run concurrent pods). Use idempotent state transitions, database transactions, or the shared distributed Redis lease lock (`internal/redislock`, e.g., `cmd/study_controller/worker/handler.go`). *(Carve-out: in-process `sync.Mutex`/`sync.RWMutex` remains appropriate for protecting process-local memory such as caches, `UpdateBatcher.UpdatesMu`, or local client state.)*
   - Async sync/reconcile handlers **MUST** re-read durable ESS/storage state and fence on `execution_id` (`eid`) before mutating external state, so delayed or redelivered events from an older execution never clobber a restarted execution.

