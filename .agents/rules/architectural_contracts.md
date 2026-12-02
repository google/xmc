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

## 5. Components Architecture Contract (1P vs. 3P & Bridge Genericness)

Applies whenever adding or modifying a component blueprint under `deploy/profiles/`, reconciling components in `pkg/components/bridge/`, or consuming `Component` CRs from XMC services (`cmd/actuator`, `cmd/experiment_state_server`, `cmd/dashboard_service`, `cmd/study_controller`, `cmd/ingestion_gateway`).

1. **1P vs. 3P Taxonomy**:
   - **First-Party Native (`COMPONENT_TYPE_CUSTOM_1P_COMPONENT`)**: Exclusively XMC-authored services, controllers, and proxies whose Kubernetes workloads `xmc-bridge` actuates via embedded Helm releases (`xmc-cmp-<name>`, e.g., `ingestion-gateway`, `hpo`).
   - **Third-Party Wrapper (`COMPONENT_TYPE_CUSTOM_3P_WRAPPER`)**: Externally managed Bring-Your-Own (BYO) third-party software (e.g., `clickhouse`, `redpanda`, `vizier`). `xmc-bridge` never installs or upgrades the 3P workload; dev/test-only fixtures belong under `test/e2e/testdata/` or `deploy/addons/`. Never reclassify bundled third-party software as a 1P component chart.

2. **Component-Agnostic `xmc-bridge` & `status.access.envVars` Blast Radius**:
   - Adding a new 3P wrapper MUST NOT hardcode component-specific parameter keys, health URL paths, or `status.access.envVars` mappings in `pkg/components/bridge/` (`healthprobe/bridge_prober.go`, `wrapper_reconciler.go`). Use standard generic endpoint keys (`endpoint`, `healthCheckEndpoint`, `secretName`) rendered in the component's `templates/component.yaml`, and keep `bridge_prober.go` in lockstep with `pkg/components/linter/schema.go`.
   - `cmd/actuator/k8s_client/component_injection.go` injects every key in `status.access.envVars` **verbatim** into all containers and `initContainers` of snapshotted JobSets (`appendOrUpdateEnvVar`). `xmc-bridge` MUST publish only the generic coordinate keys (`ENDPOINT`, `HOST`, `PORT`, `SCHEME`, `SECRET_NAME`) in `status.access.envVars`; consumers read component-specific `spec.parameters` directly via `pkg/components/crreader` (as `pkg/clickhouse/componentconfig`, `cmd/ingestion_gateway`, and `pkg/study/vizier` do). Never dump component-specific parameter keys into `status.access.envVars` (which silently mutates every other 3P wrapper and collides across components), and project workload credentials via `SecretKeyRef` (`status.access.secretEnvVars`), never plaintext values.

3. **Decoupled 1P Proxy / Controller over Core Actuator Coupling**:
   - Prefer pairing a 3P wrapper with a dedicated 1P component (`dependencies: [<3p>]`, e.g., `ingestion-gateway` over `redpanda`/`clickhouse`, or `hpo`'s `xmc-study-controller` over `vizier`) rather than adding component-specific external clients, `secrets` `get` RBAC, or synchronous external network calls into core `cmd/actuator`.
   - If an `EXPERIMENTAL` integration intentionally uses direct pod-to-3P connections without a 1P proxy, explicitly confirm that trade-off in the PR `## Assumptions` and document that `SecretKeyRef` requires duplicating the credentials `Secret` into every workload namespace (both single-cluster multi-namespace and MultiKueue worker clusters).

4. **Blueprint Schema & README Honesty**:
   - In `deploy/profiles/<profile>/values.schema.json`, declare string-only parameters (especially URLs passed to Sprig string functions such as `trimSuffix`) as `"type": "string"` with appropriate URL/scheme constraints rather than permissive `parameterValue`, and omit optional browser-facing URLs when unset instead of defaulting them to unreachable `*.svc.cluster.local` addresses.
   - Component READMEs MUST accurately describe what the current PR ships (clearly marking unimplemented follow-up slices, matching `deploy/profiles/stable-2026b/components/hpo/README.md`) and include a rendered `Component` CR example plus the wrapper-vs-upstream versioning note from [`docs/migrations/3p_component_contract_updates.md`](../../docs/migrations/3p_component_contract_updates.md).


