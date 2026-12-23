# Study Lifecycle (HPO)

End-to-end architecture and tick-processing flow for `STUDY` experiments orchestrated by the
Hyperparameter Optimization (`hpo`) component. Read
[Experiment Lifecycle](experiment_lifecycle.md#1-create-experiment) for synchronous experiment
creation, [STUDY Experiments](../../cmd/experiment_state_server/README.md#study-experiments) for
validation and component-pinning rules in the Experiment State Server (ESS), and the
[`hpo` Component Blueprint](../../deploy/profiles/stable-2026b/components/hpo/README.md) for Helm
profile values and actuation details.

> [!NOTE]
> `hpo` and `vizier` are `EXPERIMENTAL` components shipped in the preview
> [`stable-2026b`](../../deploy/profiles/stable-2026b/README.md) profile (disabled by default;
> enabling requires `acknowledgeExperimental: true`). Today `xmc-study-controller` resolves the
> `vizier` Component CR endpoint at startup (`503` on `/readyz` until resolved and reachable via
> `Health/Check`), serializes per-study execution under an advisory Redis lease lock,
> authenticates to ESS with its Workload Identity Google ID token to re-read each ticked
> experiment (`STUDY` + `ACTIVE` or `study_finalization_pending` gate), idempotently registers
> studies in OSS Vizier via `VizierService.CreateStudy`, reports newly terminal `WorkUnit`s via
> `ListTrials` + idempotent `CompleteTrial` (using an M1 synthetic zero `FinalMeasurement` for
> `COMPLETED` trials and `INFEASIBLE` for `FAILED`/`STOPPED` trials), computes open trial slots
> from `ListWorkUnits` against the effective budget (including finite discrete `GRID_SEARCH`
> capping), polls `SuggestTrials` LROs deterministically, dispatches new `WorkUnit`s via
> `BatchCreateWorkUnits`, closes launching via `UpdateExperimentLaunchState(COMPLETED)` on budget
> or search-space exhaustion, drains active trials, and durably finalizes inactive studies via
> `CompleteStudyFinalization`; ClickHouse objective measurement reporting into Vizier and
> early-stopping are not yet wired.

---

## 1. Runtime Topology

The diagram below shows every live runtime edge involved in actuating `hpo`, submitting a `STUDY`
experiment (including post-commit reconcile enqueueing and study chart provisioning), consuming
study reconcile ticks, and reading the study's parallel-coordinates chart. Solid arrows are
synchronous requests or in-transaction writes; dashed arrows are asynchronous probes, post-commit
side effects, or Redis stream operations.

```mermaid
flowchart LR
    subgraph Admin["Profile & Component Plane"]
        Prof["xmc-profile<br/>(stable-2026b)"]
        Bridge["xmc-bridge"]
        Viz[("Vizier :7077<br/>(BYO 3P Component)")]
        CH[("ClickHouse<br/>(3P Component)")]
    end

    subgraph Control["Control Plane"]
        Client["SDK / CLI / gRPC Client"]
        ESS["Experiment State Server"]
        XID["XID Service"]
        DB[("Spanner / Postgres<br/>Experiments + Component Snapshots<br/>+ Artifacts + Charts")]
    end

    subgraph Bus["Redis"]
        Stream[("xmc-study-reconcile-stream<br/>(study-controller-group)")]
        Tasks[("xmc-tasks-stream")]
        Delayed[("delayed:xmc-study-reconcile-stream:*<br/>(10s ZSET + dedup, Lua promote)")]
        Lock[("xmc:study-reconcile-lock:{xid}<br/>(70s lease, Lua DEL)")]
        DLQ[("xmc-study-reconcile-dlq-stream")]
    end

    subgraph HPO["HPO Workload (xmc-cmp-hpo)"]
        SC["xmc-study-controller<br/>(:8080 /healthz, /readyz, /metrics)"]
    end

    DS["Dashboard Service"]

    Prof -->|"Component CRs:<br/>hpo, vizier, clickhouse"| Bridge
    Bridge -.->|"Readiness probe :7077<br/>(TCP, or gRPC health opt-in)"| Viz
    Bridge -.->|"Readiness check"| CH
    Bridge -.->|"Helm install when<br/>vizier & clickhouse Ready"| SC
    Prof -.->|"Startup: read vizier CR<br/>spec.parameters.endpoint"| SC

    Client -->|"CreateExperiment(STUDY)"| ESS
    ESS -->|"CreateXidEntry"| XID
    ESS -->|"1 txn: evaluate deps, clamp budget,<br/>insert STUDY, pin snapshots"| DB
    ESS -.->|"XADD StudyReconcilePayload<br/>(best-effort, 2s timeout)"| Stream
    ESS -.->|"Post-commit CreateXidEntry<br/>(study chart artifact, 10s bound)"| XID
    ESS -.->|"Post-commit background: insert study ChartArtifact (10s bound);<br/>async UpdateArtifact(status, chart)"| DB
    ESS -.->|"Async CreateChart / GetChart read-back<br/>(study-{xid}-parallel-coordinates)"| DS

    Stream -.->|"XREADGROUP / XAUTOCLAIM"| SC
    SC -.->|"ZADD 10s (30s fallback)<br/>& 1s Lua promoter -> XADD"| Delayed
    Delayed -.->|"XADD due tick"| Stream
    SC <-->|"SET NX PX 70s / Lua DEL<br/>& /readyz PING"| Lock
    SC -->|"GetExperiment, ListWorkUnits, BatchCreateWorkUnits,<br/>UpdateExperimentLaunchState, CompleteStudyFinalization (WI GSA token)"| ESS
    ESS -.->|"Enqueue created WorkUnits<br/>(xmc-tasks-stream)"| Tasks
    SC -->|"CreateStudy, ListTrials, CompleteTrial / GetTrial,<br/>SuggestTrials + GetOperation & /readyz Health/Check"| Viz
    SC -.->|"Invalid payload / invalid study /<br/>exhausted retries"| DLQ

    Client -->|"ListCharts / getData<br/>(experiments/{xid}/charts/...)"| DS
    DS -->|"CheckUserAuthorization"| XID
    DS -->|"insert/list Charts + read StudyConfig + WorkUnits"| DB
```

Key boundaries in this topology:

- **Profile gate (`stable-2026b` only)**: `stable-2026a` does not ship `hpo` or `vizier`, so
  `CreateExperiment(STUDY)` fails closed with `FAILED_PRECONDITION` unless `stable-2026b` is
  installed and `hpo`, `vizier`, and `clickhouse` are enabled and `Ready` at their current
  generations.
- **Dependency loss after actuation**: once `xmc-cmp-hpo` is installed, `xmc-bridge` leaves the
  running `xmc-study-controller` workload in place if `vizier` or `clickhouse` later becomes
  unready (holding only future Helm upgrades). `/readyz` on `xmc-study-controller` checks both
  Redis (`Ping`) and Vizier (`grpc.health.v1.Health/Check`) within a `2s` timeout; `/healthz`
  checks only HTTP liveness so a dependency outage marks the pod `NotReady` without restarting it.
- **Unsigned hint stream**: `xmc-study-reconcile-stream` carries an unsigned protojson
  `StudyReconcilePayload` (`{"experiment": "experiments/{xid}"}`,
  [`api/protos/task_queue/task.proto`](../../api/protos/task_queue/task.proto)) with at-least-once
  delivery; see
  [Architecture Overview §7.2](../architecture/overview.md#72-inter-service-task-authentication)
  for the trust-boundary exception.
- **Study chart reads**: the Dashboard Service serves the experiment-level parallel-coordinates
  chart by combining the experiment database it already opens (the `StudyConfig` and the study's
  work units, including their trial parameters) with a single batched goal-best objective query
  against the configured metrics store after the same XID ACL check as ESS; it never calls
  `xmc-study-controller` or Vizier (see [§3](#3-study-visualization-parallel-coordinates-chart)).

---

## 2. Per-Tick Processing & Per-Study Lease Lock

`xmc-study-controller` ([`cmd/study_controller`](../../cmd/study_controller)) shares a single
`*redis.Client` connection pool across stream consumption (`ConsumerClient`), delayed tick
scheduling/promotion (`DelayedPublisherClient`, `DelayedPromoter`), per-study lease locking
([`internal/redislock`](../../internal/redislock)), and `/readyz`. Each delivered stream entry
follows the decision path below:

```mermaid
flowchart TD
    Msg["XREADGROUP / XAUTOCLAIM entry<br/>(study-controller-group)"] --> HasData{"Entry has string<br/>'data' field?"}
    HasData -->|"No (stream consumer)"| MissingDLQ["Write to xmc-study-reconcile-dlq-stream<br/>(reason=missing_data) + XACK"]
    HasData -->|"Yes"| Parse{"Valid protojson<br/>experiments/{xid}?"}
    Parse -->|"No"| Inv["outcome=invalid_payload<br/>Warn + move to DLQ + XACK (no retry)"]
    Parse -->|"Yes"| Acq["SET xmc:study-reconcile-lock:{xid} token NX PX 70s<br/>(16-byte crypto/rand hex token)"]
    Acq -->|"NX miss (ErrNotAcquired)"| Cont["outcome=contended<br/>Log INFO + XACK (skip reconcile)"]
    Acq -->|"Redis error"| RetryAcq["outcome=retry_error<br/>Warn + re-enqueue (up to 5 retries -> DLQ)"]
    Acq -->|"Acquired"| Read["ESS GetExperiment(experiments/{xid})<br/>(60s timeout, WI GSA ID token)"]
    Read -->|"NotFound / non-STUDY /<br/>(!ACTIVE && !study_finalization_pending)"| Skip["Log INFO skip<br/>release lease (2s detached)<br/>outcome=reconciled + XACK"]
    Read -->|"Other ESS error or nil exp"| Fallback["release lease (2s detached)<br/>AddDelayedMessage 30s (Postpone 75s on release err)<br/>outcome=retry_error + re-enqueue"]
    Read -->|"STUDY & (ACTIVE or<br/>study_finalization_pending)"| Sched["AddDelayedMessage(10s, 2s detached ctx)<br/>(first-wins; error -> retry_error)"]
    Sched -->|"Scheduled or already pending"| VizCreate["VizierService.CreateStudy<br/>(owners/xmc, display_name=study-{xid})"]
    VizCreate -->|"OK & !ACTIVE<br/>(study_finalization_pending)"| Finalize["ListWorkUnits -> ListTrials + CompleteTrial<br/>-> CompleteStudyFinalization -> CancelDelayedMessage"]
    Finalize -->|"OK"| DoneFin["release lease (2s detached), nextTick=0<br/>outcome=reconciled + XACK (ticks stopped)"]
    Finalize -->|"Transient ESS / Vizier error"| RetryRun
    VizCreate -->|"OK & ACTIVE"| Report["ListWorkUnits -> ListTrials + CompleteTrial"]
    Report -->|"launch_state != LAUNCHING<br/>(COMPLETED drain or FAILED)"| Ok["release lease (2s detached)<br/>schedule 10s (Postpone 75s on release err) -> reconciled + XACK"]
    Report -->|"launch_state == LAUNCHING"| Dispatch["effectiveBudget (B1a) -> M slots<br/>SuggestTrials LRO -> dedup -> BatchCreateWorkUnits"]
    Dispatch -->|"Budget / discrete grid / raw-zero exhausted"| CloseLaunch["UpdateExperimentLaunchState(COMPLETED)"]
    CloseLaunch -->|"Returned ACTIVE (drain phase)"| Ok
    CloseLaunch -->|"Returned !ACTIVE (Scenario b guard)"| Finalize
    CloseLaunch -->|"Transient ESS error"| RetryRun
    Dispatch -->|"OK (slots left / M <= 0 / all-dup)"| Ok
    Dispatch -->|"Transient ESS / Vizier error"| RetryRun
    Report -->|"Transient ESS / Vizier error"| RetryRun
    VizCreate -->|"ErrInvalidStudyConfig (not cancelled)"| InvStudy["release lease -> cancel pending tick (2s detached)<br/>(no re-arm) -> outcome=invalid_study + move to DLQ + XACK"]
    VizCreate -->|"Transient gRPC error or SIGTERM"| RetryRun["release lease -> schedule 10s (Postpone 75s on release err)<br/>outcome=retry_error + re-enqueue (up to 5 retries -> DLQ)"]
```

### Trial Reporting, Dispatch, & Study Completion

After `CreateStudy` succeeds for an `ACTIVE` `STUDY`, `xmc-study-controller` reports terminal trial
outcomes, runs deterministic slot accounting and trial dispatch, closes launching on budget or
search-space exhaustion, and durably finalizes the study once all work units finish:

1. **Terminal trial reporting (`ListTrials` + idempotent `CompleteTrial`)**: Pages through all
   existing `WorkUnit`s for `experiments/{xid}` (`page_size = 100`, `order_by = "work_unit_id"`,
   rejecting repeating `next_page_token` cycles) and calls `VizierService.ListTrials` to discover
   trials already in a terminal Vizier state (`SUCCEEDED` or `INFEASIBLE`). For every remaining
   terminal `WorkUnit` with a non-empty `trial_id`:
   - `COMPLETED` calls `CompleteTrial` with an M1 synthetic zero `FinalMeasurement`
     (`step_count = 1`, primary objective `metric_id` with `value = 0.0`). In OSS Vizier `0.1.24`,
     `CompleteTrial` requires either `final_measurement` or `trial_infeasible = true`; real
     ClickHouse objective reporting into Vizier is wired in a subsequent milestone.
   - `FAILED` (`infeasible_reason = "work unit failed"`) and `STOPPED`
     (`infeasible_reason = "work unit stopped"`) call `CompleteTrial` with `trial_infeasible = true`.
   - On `codes.FailedPrecondition` (for example, a crash retry after an ambiguous server commit),
     the Vizier adapter calls `GetTrial` and treats the trial as converged if its Vizier state
     already matches the expected terminal state (`SUCCEEDED` vs. `INFEASIBLE`). Partial failures
     continue reporting remaining terminal trials on the same tick and return a joined retryable
     error before any `SuggestTrials` or `CompleteStudyFinalization` call.
2. **Effective budget & discrete finite-grid cap**: Starts from ESS's persisted clamped
   `study_config.max_trial_budget`. When `algorithm == "GRID_SEARCH"` and every parameter is finite
   and discrete (`CATEGORICAL`, `DISCRETE`, or `INTEGER`), `xmc-study-controller` computes the
   overflow-safe Cartesian product cardinality `grid_size` (short-circuiting at `max_trial_budget`)
   and sets `effective_budget = min(max_trial_budget, grid_size)`. This emits an exact partial
   final batch and closes launching cleanly without triggering OSS Vizier `0.1.24`'s modulo
   wrap-around on finite grids smaller than `max_trial_budget`. When `GRID_SEARCH` includes any
   `DOUBLE` parameter, `effective_budget` stays equal to `max_trial_budget` so XMC does not couple
   to OSS Vizier's internal double grid resolution.
3. **Slot accounting & deterministic `SuggestTrials` LRO polling (`launch_state == LAUNCHING`)**:
   Computes `total_trials = len(work_units)`, `active_trials` (excluding terminal states `STOPPED`,
   `COMPLETED`, `FAILED`), and `existing_trial_ids`. Open slots are
   `M = min(max_parallel_trials - active_trials, effective_budget - total_trials, 500)`. When
   `M > 0`, calls `SuggestTrials` with `client_id = "study-{xid}-trial-{total_trials}"` and polls
   `GetOperation` with bounded exponential backoff (`50ms`–`2s`). Anchoring `client_id` to
   `(xid, total_trials)` ensures crash retries before `BatchCreateWorkUnits` recover the same
   assigned `ACTIVE` trials instead of leaking orphaned Vizier trials. Response decoding handles
   both `anypb.Any` (`type_url != ""`) and OSS Vizier `0.1.24`'s raw serialized payload
   (`type_url == ""`).
4. **Defensive dedup & `BatchCreateWorkUnits` dispatch**: Filters out any `trial_id` already
   present in `existing_trial_ids` or duplicated within the batch, builds `WorkUnit_STANDARD`
   requests with `work_unit_id` unset, deep-cloned `trial_template.executable`, `priority`,
   `parameters`, and `trial_id`, and submits `BatchCreateWorkUnits` (which enqueues the created
   `WorkUnit`s onto `xmc-tasks-stream`).
5. **Strict exhaustion gate & closing study launch (`UpdateExperimentLaunchState(COMPLETED)`)**:
   The controller transitions `launch_state` to `COMPLETED` (which atomically sets
   `status.study_finalization_pending = true` in ESS) **only** when:
   - `total_trials >= effective_budget` (before calling `SuggestTrials`),
   - `M > 0` and `SuggestTrials` succeeds (`err == nil`) with `len(suggestions) == 0` (clean
     raw-zero exhaustion from a BYO Vizier engine), or
   - `BatchCreateWorkUnits` succeeds and `total_trials + len(reqs) >= effective_budget`.
   Transient RPC errors, zero parallel capacity (`M <= 0`), and non-empty suggestion responses
   filtered entirely as duplicates (`len(reqs) == 0`) never close launching.
6. **Drain phase & durable one-shot finalization (`study_finalization_pending` +
   `CompleteStudyFinalization`)**:
   - **Drain phase (`launch_state == COMPLETED, active_state == ACTIVE`)**: Skips trial dispatch
     and re-arms the `10s` tick so newly terminal trials are reported as running work units finish.
   - **Last WU finishes between drain ticks (Scenario a)**: ESS transitions the study to
     `active_state = INACTIVE` while keeping `status.study_finalization_pending = true`. The next
     tick enters the one-shot finalization path (never calling `SuggestTrials` or
     `BatchCreateWorkUnits`): pre-arm `10s`, `CreateStudy`, `ListWorkUnits`, `ListTrials` +
     idempotent `CompleteTrial`, and — only after every terminal trial is confirmed reported in
     Vizier — call `CompleteStudyFinalization` to clear `study_finalization_pending`, cancel the
     pre-armed tick, and return `nextTick = 0`. Subsequent ticks see
     `!ACTIVE && !study_finalization_pending` and exit immediately with zero ESS `ListWorkUnits` or
     Vizier RPCs and zero periodic inactive ticks.
   - **Last WU finishes before `UpdateExperimentLaunchState(COMPLETED)` commits (Scenario b)**:
     If `UpdateExperimentLaunchState(COMPLETED)` returns `active_state != ACTIVE`, the controller
     does not drop ticks early; it immediately runs the same durable finalization sequence
     (re-listing work units to catch any trial that completed after the first `ListWorkUnits`,
     reporting remaining terminal trials, calling `CompleteStudyFinalization`, and cancelling the
     pending tick).
7. **Actuator parameter injection (`args_list`)**: When `xmc-actuator` launches a study `WorkUnit`,
   it injects `work_unit.parameters` into container `args_list`: if `${trial.<id>}` placeholders are
   present, they are substituted in place; otherwise, single-job executables append
   `--<id>=<value>` flags. Integral `NumberValue`s are formatted without a trailing `.0`.

### Lease, Timeout, and Shutdown Invariants

| Parameter | Value | Role |
| :--- | :--- | :--- |
| Lock key | `xmc:study-reconcile-lock:{xid}` | Isolates locking per study (`int64` XID) so distinct studies reconcile concurrently across workers. |
| Periodic tick delay | `10s` (`30s` ESS-error fallback; `75s` postpone on lease release failure) | Pre-`CreateStudy` `10s` tick narrows the crash window for both `ACTIVE` studies and `INACTIVE` studies with `study_finalization_pending = true`; all post-reconcile scheduling (`10s` for `ACTIVE` `STUDY` or retryable finalization errors, `30s` for non-`NotFound` ESS error or nil exp, or `PostponeDelayedMessage` with `defaultLeaseTTL + 5s` = `75s` if `releaseLease` fails with a non-`ErrLeaseLost` error) runs after `releaseLease` completes on `context.WithoutCancel(ctx)` + `2s` timeout (deduped by `{xid}` with `delay + 24h` safety TTL). Ticks stop cleanly on `NotFound`, non-`STUDY`, `INACTIVE` with `study_finalization_pending = false`, or immediately after `CompleteStudyFinalization` cancels the pre-armed tick and returns `nextTick = 0`. Residual window: if both the lease release and the postpone fail during a Redis outage, the tick is retried through the stream and may be ACKed as contended. |
| Lease TTL | `70s` | Exceeds the `60s` reconcile timeout (`< 2m` `RedisProcessTimeout`) so an active reconcile never outlives its lease without needing a background renewal goroutine. |
| Reconcile timeout | `60s` | Bounds per-tick execution below `ConsumerClient`'s `2m` process timeout so the handler cancels work and releases the lock before stream timeout handling fires. |
| Release timeout | `2s` (detached) | Runs `if GET == token then DEL` on `context.WithoutCancel(ctx)` so `SIGTERM` shutdown still frees the lock in Redis rather than leaving a `70s` orphan. |
| Consumer drain | `10s` (`5s` HTTP first, promoter `Stop`+`Wait` first) | Stops and waits for `DelayedPromoter` before draining `ConsumerClient` (`2s` `XREADGROUP` block or `2s` detached lock release plus `5s` `SettleTimeout`), then closes the shared Redis client. |
| Abandoned PEL claim | `5m` (`XAUTOCLAIM`) | Reclaims unacknowledged stream entries if a controller pod crashes (`SIGKILL` / OOM) mid-reconcile after its `70s` Redis lease has expired. |

### Outcomes & Observability

`GET /metrics` pre-initializes all five `outcome` series on
`xmc_study_controller_reconcile_ticks_total` at startup:

- **`reconciled`**: lock acquired, reconcile completed (including idempotent Vizier study
  registration for active `STUDY` experiments), lock released, tick acknowledged.
- **`contended`**: another worker already holds `xmc:study-reconcile-lock:{xid}`; the duplicate
  tick is acknowledged immediately without reconciling while the active holder remains responsible
  for the study.
- **`retry_error`**: Redis lock acquisition failed, `reconcile` returned a transient error, or
  `SIGTERM` cancelled an in-flight tick; `ConsumerClient` re-adds and acknowledges the entry up to
  `RedisMaxRetries` (`5`) before moving it to `xmc-study-reconcile-dlq-stream` (ticks interrupted
  after shutdown begins are always retried rather than dead-lettered unless retries are exhausted).
- **`invalid_payload`**: `data` failed protojson decoding or did not carry a valid
  `experiments/{xid}` resource name; routed straight to `xmc-study-reconcile-dlq-stream` without
  acquiring the lock or retrying.
- **`invalid_study`**: `StudyConfig` failed forward conversion or Vizier returned
  `InvalidArgument` (while `ctx` is not cancelled); after releasing the lease, `HandleTask`
  cancels any pending delayed tick for `{xid}` on a detached `2s` context and skips re-arming so
  the study is routed straight to `xmc-study-reconcile-dlq-stream` without retrying or logging
  user payload contents. Residual window: if `CreateStudy` takes longer than `10s` before
  returning `ErrInvalidStudyConfig`, `DelayedPromoter` may have already promoted the pre-armed
  tick (`cancelled == false`), causing that promoted tick to run once more after lease release
  (contended skip or one duplicate DLQ).

---

## 3. Study Visualization (Parallel-Coordinates Chart)

When a `STUDY` experiment is created and `ess_dashboard_service_addr` is configured on `ESS` (via
environment variable or the `ess-config` ConfigMap), `ESS`
automatically provisions an experiment-level `PARALLEL_COORDINATES` chart for the study through its
artifact observer pipeline and the dashboard API
([`dashboard_service.proto`](../../api/protos/dashboard/dashboard_service.proto)).

```mermaid
sequenceDiagram
    participant Client as SDK / CLI / UI
    participant ESS as Experiment State Server
    participant XID as XID Service
    participant DB as Spanner / Postgres
    participant MS as ClickHouse / BigQuery
    participant DS as Dashboard Service

    Client->>ESS: CreateExperiment(STUDY)
    ESS->>DB: commit STUDY + pin snapshots
    ESS-->>Client: Experiment
    ESS--)XID: background CreateXidEntry(parent=xids/{xid}) (post-commit, 10s bound)
    ESS--)DB: background insert Artifacts row (parent=experiments/{xid}, ChartArtifact PROVISIONING)
    ESS--)DS: async CreateChart(parent=experiments/{xid}, chart_id=study-{xid}-parallel-coordinates)
    DS->>XID: CheckUserAuthorization(xids/{xid}, WRITER)
    DS->>DB: insert Charts row (Wid NULL)
    DS-->>ESS: Chart, or ALREADY_EXISTS / DEADLINE_EXCEEDED (ESS then GetChart charts/study-{xid}-parallel-coordinates and checks Xid, Wid==0)
    ESS->>DB: UpdateArtifact(status=SUCCESS, chart)
    Client->>DS: GET /v1/experiments/{xid}/charts
    DS->>XID: CheckUserAuthorization(xids/{xid}, READER)
    DS->>DB: list Charts rows (Xid = xid AND Wid IS NULL)
    DS-->>Client: ListChartsResponse (experiment-level charts only)
    Client->>DS: GET /v1/experiments/{xid}/charts/study-{xid}-parallel-coordinates:getData
    DS->>XID: CheckUserAuthorization(xids/{xid}, READER)
    DS->>DB: read the experiment's StudyConfig and page through all work units (with parameters)
    DS->>MS: single batched goal-best objective query across all work units (ClickHouse; BigQuery degrades with unset objectives)
    DS-->>Client: ParallelCoordinatesData (axes, objective + bounds, populated trajectories)
```

- **Post-commit auto-provisioning**: after the `STUDY` creation transaction commits (next to the
  initial reconcile tick enqueue), `ESS` creates a server-provisioned `ChartArtifact` under
  `experiments/{xid}` (`WorkUnitId` `NULL`, display name and title `"Parallel Coordinates"`,
  `metric_names` listing the study's objective metric ID, initial status `PROVISIONING`) on a
  background goroutine tracked by the server's shutdown wait group, bounded at `10s` on a
  cancellation-detached context that preserves caller auth metadata, so `CreateExperiment` returns
  right after commit and a slow XID or database call cannot make clients time out and retry a
  committed study. User
  `CreateArtifact` calls continue to reject experiment-level `ChartArtifact` payloads with
  `INVALID_ARGUMENT`. The `dashboardObserver` then asynchronously calls `DashboardService.CreateChart`
  with the creating user's forwarded credentials, `parent = experiments/{xid}`, deterministic
  `chart_id = study-{xid}-parallel-coordinates`, and a single `PARALLEL_COORDINATES` plot, writing
  `SUCCESS` and the created `Chart` (or `FAILED` and `error_message`) back to the artifact. Because the
  chart ID is deterministic, a `CreateChart` that returns `ALREADY_EXISTS` or `DEADLINE_EXCEEDED`
  (the chart may already be committed) makes the observer read
  `charts/study-{xid}-parallel-coordinates` back with `GetChart`, verify `Xid == xid` and `Wid == 0`,
  and record `SUCCESS` when it matches. Note that
  `dashboard-service` gRPC currently validates `CLIENT_ID` on forwarded tokens (full
  `IAP_EXPECTED_HTTP_AUDIENCE`, `IAP_EXPECTED_GRPC_AUDIENCE`, `IAP_EXPECTED_ISSUER`, and `JWKS`
  validator parity with `ESS` lands in a follow-up change, so IAP-fronted gRPC `CreateExperiment`
  callers such as `xm_cloud` or JWKS OIDC callers record `ChartArtifact` `FAILED` with
  `Unauthenticated` until then). When no Dashboard Service is configured (`ess_dashboard_service_addr`
  empty, the Helm default when `dashboardServiceDeployment.enabled` is `false`), `ESS` skips
  provisioning so no artifact is left stuck in `PROVISIONING`.
- **Deterministic chart ID**: the study chart's resource name is computable from the experiment XID
  as `experiments/{xid}/charts/study-{xid}-parallel-coordinates` (parent-binding reservation rules are
  listed under Experiment-level charts below).
- **UI rendering status**: `<xmc-chart-artifact-view>` is mounted only on work unit pages; on the
  experiment Artifacts tab (`experiments/{xid}`), the study's `OUTPUT` `ChartArtifact` renders as an
  `<xmc-artifact-card>` in the `Output` pipeline column displaying its `study` /
  `parallel-coordinates` tags, comma-joined `Metrics` (`accuracy`), and — once `chart` is populated on
  `SUCCESS` — a collapsible `Chart Data` JSON block until experiment-level `PARALLEL_COORDINATES` UI
  rendering support lands.
- **Experiment-level charts**: named `experiments/{xid}/charts/{chart}`, created and listed under
  the parent `experiments/{xid}` (`ListCharts` returns only that experiment's experiment-level charts
  and never its work unit charts), with `Chart.wid` 0 (stored as a `NULL` `Charts.Wid`, migration 021).
  They may only hold `PARALLEL_COORDINATES` plots, and work unit charts may not hold any
  (`INVALID_ARGUMENT`). Chart IDs matching `^study-\d+-parallel-coordinates$` (after trimming
  whitespace) are reserved: `CreateChart` accepts one only as exactly `study-{xid}-parallel-coordinates`
  under `experiments/{xid}`, and rejects any other experiment or work unit parent, a padded ID, a
  leading zero, or an overflowing number with `INVALID_ARGUMENT`. Access follows the experiment's
  XID ACL, like work unit charts.
- **Axes**: one axis per `StudyConfig` parameter (double or integer range, categorical values in
  configuration order, discrete values ascending, plus the parameter's scale), followed by the
  objective metric and its goal.
- **Trajectories**: one per work unit in ascending ID order, with the state of its current
  execution, creation and completion times (completion time unset while running), declared numeric
  and categorical parameter values from `WorkUnit.parameters`, and the goal-best objective value
  fetched via a single batched metrics-store query per study (`QueryBestByWorkUnit` on ClickHouse,
  deduplicating to the latest `execution_id` per step across jobs/replicas before averaging). Trials
  without measurements stay present with `objective_value` unset. `Objective.min_value` and
  `Objective.max_value` span all present finite objective values across all trajectories regardless
  of work unit state, falling back to `[0, 1]` when none exist (constant values report `[v, v]`).
  On BigQuery, `QueryBestByWorkUnit` returns `Unimplemented`; the Dashboard Service logs a warning
  and returns trajectories with `objective_value` unset and `[0, 1]` bounds. Because work units are
  bounded by `maxTrialBudget` and objectives are fetched in one batched query per study rather than
  per work unit, no extra trajectory cap is needed.
- **Failure modes & recovery**: provisioning failures never fail `CreateExperiment(STUDY)` — `ESS`
  logs the error and increments `xmc_ess_study_chart_provisioning_failures_total` with
  `stage="artifact"` (child XID allocation or artifact insert failure) or `stage="chart"`
  (`DashboardService.CreateChart` failure or `UpdateArtifact` status write-back failure). Failed or
  missing study charts are not automatically re-provisioned yet (deferred to future sweeper or
  controller recovery). That sweeper must reconcile both uncounted crash windows (when ESS is
  killed or rolled past its shutdown grace period before finishing) and failure states that increment
  the counter without identifying which study or artifact needs repair: a committed `STUDY` with no
  `ChartArtifact` row at all (ESS terminated or `persistArtifact` failed when a Dashboard Service is
  configured), a `ChartArtifact` left in `PROVISIONING` past the observer bound (ESS terminated
  mid-provisioning or status write-back after `CreateChart` failed), a study chart that exists while
  its artifact is `FAILED` (for example, `GetChart` read-back after `ALREADY_EXISTS` or a deadline
  also failed), and orphan child XID entries left when `persistArtifact` fails after `CreateXidEntry`.
  On the read path, `GetChartData` returns `FAILED_PRECONDITION` when the
  experiment is not a `STUDY` with a `StudyConfig`, and, like every chart, when no metrics store
  (ClickHouse or BigQuery) is configured; it also fails while a configured metrics store is
  unreachable, because the chart data engine is built on it. A missing experiment-level chart, or an
  experiment-level name that points at a work unit chart or another experiment's chart, returns
  `NOT_FOUND` (unlike work unit charts, no default chart is synthesized).
- **Other chart RPCs**: `GetChart`, `UpdateChart`, and `DeleteChart` accept only `charts/{chart}`
  names, for experiment-level and work unit charts alike.
