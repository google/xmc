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
> `Health/Check`), connects lazily to ClickHouse via `Component/clickhouse` and `Secret/clickhouse-secret`
> (never gating startup or `/readyz`), serializes per-study execution under an advisory Redis lease
> lock, authenticates to ESS with its Workload Identity Google ID token to re-read each ticked
> experiment (`STUDY` + `ACTIVE` or `study_finalization_pending` gate), idempotently registers
> studies in OSS Vizier via `VizierService.CreateStudy`, reports newly terminal `WorkUnit`s via
> `ListTrials` + `GetTrial`-pre-checked `CompleteTrial` (reading measured highest-step objectives
> from ClickHouse after a `15s` settle window, marking permanently missing metrics `INFEASIBLE`
> after a `5m` deadline, and reporting `FAILED`/`STOPPED` trials `INFEASIBLE`), computes open trial
> slots from `ListWorkUnits` against the effective budget (counting trials awaiting objectives as
> active and including finite discrete `GRID_SEARCH` capping), polls `SuggestTrials` LROs
> deterministically, dispatches new `WorkUnit`s via `BatchCreateWorkUnits`, closes launching via
> `UpdateExperimentLaunchState(COMPLETED)` on budget or search-space exhaustion, drains active and
> awaiting trials, and durably finalizes inactive studies via `CompleteStudyFinalization`;
> early-stopping (`AddTrialMeasurement`) is not yet wired.

---

## 1. Runtime Topology

The diagram below shows every live runtime edge involved in actuating `hpo`, submitting a `STUDY`
experiment (including atomic study chart creation and post-commit reconcile enqueueing), consuming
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
    Prof -.->|"Startup: read vizier CR<br/>Lazy: read clickhouse CR + clickhouse-secret"| SC
    SC -.->|"Lazy batched QueryLatestByWorkUnit<br/>(10s timeout; re-resolve on error)"| CH

    Client -->|"CreateExperiment(STUDY)"| ESS
    ESS -->|"CreateXidEntry (root + chart artifact<br/>when Dashboard configured)"| XID
    ESS -->|"1 txn: evaluate deps, clamp budget,<br/>insert STUDY, pin snapshots,<br/>insert Charts + ChartPlots + SUCCESS ChartArtifact"| DB
    ESS -.->|"XADD StudyReconcilePayload<br/>(best-effort, 2s timeout)"| Stream
    ESS -.->|"15s studysweep: EXISTS lock,<br/>ZADD delay=0 dedup:{xid}"| Delayed
    ESS -.->|"15s studysweep: EXISTS"| Lock

    Stream -.->|"XREADGROUP / XAUTOCLAIM"| SC
    SC -.->|"ZADD 10s (30s fallback)<br/>& 1s Lua promoter -> XADD"| Delayed
    Delayed -.->|"XADD due tick"| Stream
    SC <-->|"SET NX PX 70s / Lua DEL<br/>& /readyz PING"| Lock
    SC -->|"GetExperiment, ListWorkUnits, BatchCreateWorkUnits,<br/>UpdateExperimentLaunchState, CompleteStudyFinalization,<br/>RecordStudyReconcileHeartbeat (WI GSA token)"| ESS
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
  work units, including their trial IDs and parameters) with a single batched goal-best objective
  query against the configured metrics store after the same XID ACL check as ESS; it never calls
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
    Read -->|"Other ESS error or nil exp"| Fallback["release lease (2s detached)<br/>AddDelayedMessage 30s (Postpone 75s on release err)<br/>outcome=retry_error -> XACK if scheduled & live (else re-enqueue)"]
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
    VizCreate -->|"Transient gRPC error or SIGTERM"| RetryRun["release lease -> schedule 10s (Postpone 75s on release err)<br/>outcome=retry_error -> XACK if scheduled & live<br/>(re-enqueue on schedule err or shutdown, up to 5 retries -> DLQ)"]
```

### Trial Reporting, Dispatch, & Study Completion

After `CreateStudy` succeeds for an `ACTIVE` `STUDY`, `xmc-study-controller` reports terminal trial
outcomes, runs deterministic slot accounting and trial dispatch, closes launching on budget or
search-space exhaustion, and durably finalizes the study once all work units finish:

1. **Terminal trial reporting (`ListTrials` + ClickHouse objective lookup + `GetTrial`-pre-checked
   `CompleteTrial`)**: Pages through all existing `WorkUnit`s for `experiments/{xid}`
   (`page_size = 100`, `order_by = "work_unit_id"`, rejecting repeating `next_page_token` cycles)
   and calls `VizierService.ListTrials` to discover trials already in a terminal Vizier state
   (`SUCCEEDED` or `INFEASIBLE`). At most **one** batched ClickHouse query
   (`metricsquery.QueryLatestByWorkUnit`, bounded by a `10s` per-query timeout) runs per tick, and
   only when at least one unreported `COMPLETED` trial is past its `15s` settle window (measured
   from `current_work_unit_execution.complete_time`, falling back to `status.state_update_time` if
   `complete_time` is absent). The query reuses `dedupedStepMetricsCTE` (maximum `execution_id` per
   `(work_unit_id, metric_name, step)` across jobs and replicas, finite average per step, highest
   step with latest timestamp on a tie; BigQuery returns `Unimplemented`). For every remaining
   terminal `WorkUnit` with a non-empty `trial_id`:
   - `COMPLETED` before the `15s` settle window stays **awaiting its objective** (occupies a
     parallel slot; ClickHouse is not queried for it yet). Once settled, if the batched query
     returns a finite value (including a real `0.0`), the controller calls `CompleteTrial` with
     `FinalMeasurement{step_count = max(step, 0), metrics = [{metric_id, value}]}`. If a
     **successful** query returns no value and `5m` have elapsed since completion, it reports the
     trial `INFEASIBLE` with `infeasible_reason = "objective metric not reported"`; before `5m`,
     the trial remains awaiting.
   - **ClickHouse outage**: A failed query never marks any trial infeasible. The controller logs a
     warning, increments `xmc_study_controller_objective_query_errors_total`, invalidates its lazy
     ClickHouse connection so the next tick re-resolves `Component/clickhouse` and
     `Secret/clickhouse-secret`, still reports `FAILED` and `STOPPED` trials, skips trial dispatch
     (and study finalization) for that tick, and retries cleanly on the next `10s` tick. `/readyz`
     does not depend on ClickHouse.
   - `FAILED` (`infeasible_reason = "work unit failed"`) and `STOPPED`
     (`infeasible_reason = "work unit stopped"`) call `CompleteTrial` with `trial_infeasible = true`.
   - Before calling `CompleteTrial`, the Vizier adapter validates finite objective values and
     non-empty `infeasible_reason` and calls `GetTrial`: if the trial is already in the expected
     terminal state (`SUCCEEDED` vs. `INFEASIBLE`), it returns `nil` without calling
     `CompleteTrial` (preventing OSS Vizier `0.1.24` from overwriting terminal trials even when
     returning `FAILED_PRECONDITION`). Partial failures continue reporting remaining terminal
     trials on the same tick and return a joined retryable error before any `SuggestTrials` or
     `CompleteStudyFinalization` call.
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
   Computes `total_trials = len(work_units)`, `active_trials` (non-terminal work units plus
   `COMPLETED` trials still awaiting their objectives), and `existing_trial_ids`. Open slots are
   `M = min(max_parallel_trials - active_trials, effective_budget - total_trials, max_batch)`, where
   `max_batch` is `1` when `algorithm == "DEFAULT"` and `500` for `RANDOM_SEARCH`,
   `QUASI_RANDOM_SEARCH`, and `GRID_SEARCH`. Capping `DEFAULT` to at most one suggestion per tick
   keeps each Bayesian suggestion within the `60s` reconcile timeout and `70s` lease, so filling
   many parallel slots on `DEFAULT` is slow by design (one new trial per `10s` tick). When `M > 0`,
   calls `SuggestTrials` with `client_id = "study-{xid}-trial-{total_trials}"` and polls
   `GetOperation` with bounded exponential backoff (`50ms`–`2s`). Anchoring `client_id` to
   `(xid, total_trials)` ensures crash retries before `BatchCreateWorkUnits` recover the same
   assigned `ACTIVE` trials instead of leaking orphaned Vizier trials. Response decoding handles
   both `anypb.Any` (`type_url != ""`) and OSS Vizier `0.1.24`'s raw serialized payload
   (`type_url == ""`).
   - **BYO Vizier requirements & upstream `0.1.24` limitation for `DEFAULT`**: A user-provided
     Vizier server running `DEFAULT` (Bayesian search) must install the same extra Python packages
     as the [dev/test Vizier fixture](../../test/e2e/testdata/vizier/requirements.txt)
     (`tensorflow-probability==0.25.0`, `jaxopt==0.8.5`, and `typeguard==2.13.3`), clear JAX caches
     after each suggestion (to avoid ~100 MB/suggestion growth), and run with enough memory
     (at least `2Gi`) without a tight CPU limit. In upstream OSS Vizier `0.1.24`, if the designer
     raises an exception or the Vizier server process is killed mid-suggestion, the persisted
     suggestion operation stays `done = false` and retrying with the deterministic `client_id`
     continues returning that unfinished operation; XMC intentionally keeps the deterministic
     `client_id` to preserve duplicate-free crash recovery.
4. **Defensive dedup & `BatchCreateWorkUnits` dispatch**: Filters out any `trial_id` already
   present in `existing_trial_ids` or duplicated within the batch, builds `WorkUnit_STANDARD`
   requests with `work_unit_id` unset, deep-cloned `trial_template.executable`, `priority`,
   `parameters`, and `trial_id`, and submits `BatchCreateWorkUnits` (which enqueues the created
   `WorkUnit`s onto `xmc-tasks-stream`).
5. **ESS commit-time safety & restart guard**: Inside the `BatchCreateWorkUnits` commit transaction
   on the locked/serializable `Experiments` row, ESS revalidates that `launch_state == LAUNCHING`
   (`FAILED_PRECONDITION`) and that `total_trials + len(requests) <= max_trial_budget` and
   `active_trials + len(requests) <= max_parallel_trials` (`RESOURCE_EXHAUSTED`), while the
   `WorkUnitsByExperimentAndTrialId` unique index (Spanner `NULL_FILTERED` interleaved index;
   PostgreSQL partial unique index `WHERE TrialId IS NOT NULL`) rejects duplicate
   `(experiment, trial_id)` commits from stale concurrent holders or ambiguous retries with
   `ALREADY_EXISTS`. Manual work unit restarts (`RestartWorkUnit` and `BatchRestartWorkUnits`) on
   `STUDY` experiments are rejected with `FAILED_PRECONDITION` so trial accounting cannot drift.
6. **Strict exhaustion gate & closing study launch (`UpdateExperimentLaunchState(COMPLETED)`)**:
   The controller transitions `launch_state` to `COMPLETED` (which atomically sets
   `status.study_finalization_pending = true` in ESS) **only** when:
   - `total_trials >= effective_budget` (before calling `SuggestTrials`),
   - `M > 0` and `SuggestTrials` succeeds (`err == nil`) with `len(suggestions) == 0` (clean
     raw-zero exhaustion from a BYO Vizier engine), or
   - `BatchCreateWorkUnits` succeeds and `total_trials + len(reqs) >= effective_budget`.
   Transient RPC errors, zero parallel capacity (`M <= 0`), and non-empty suggestion responses
   filtered entirely as duplicates (`len(reqs) == 0`) never close launching.
7. **Drain phase & durable one-shot finalization (`study_finalization_pending` +
   `CompleteStudyFinalization`)**:
   - **Drain phase (`launch_state == COMPLETED, active_state == ACTIVE`)**: Skips trial dispatch
     and re-arms the `10s` tick so newly terminal trials are reported as running work units finish.
   - **Last WU finishes between drain ticks (Scenario a)**: ESS transitions the study to
     `active_state = INACTIVE` while keeping `status.study_finalization_pending = true`. The next
     tick enters the finalization path (never calling `SuggestTrials` or `BatchCreateWorkUnits`):
     pre-arm `10s`, `CreateStudy`, `ListWorkUnits`, `ListTrials` + ClickHouse objective lookup +
     `GetTrial`-pre-checked `CompleteTrial`. While any `COMPLETED` trial is still awaiting its
     objective (within the `15s` settle window, waiting up to `5m` for late metrics, or blocked on
     a ClickHouse outage), `finalize` keeps ticking every `10s` without calling
     `CompleteStudyFinalization`. Only after every terminal trial is confirmed reported in Vizier
     does it call `CompleteStudyFinalization` to clear `study_finalization_pending`, cancel the
     pre-armed tick, and return `nextTick = 0`. Subsequent ticks see
     `!ACTIVE && !study_finalization_pending` and exit immediately with zero ESS `ListWorkUnits` or
     Vizier RPCs and zero periodic inactive ticks.
   - **Last WU finishes before `UpdateExperimentLaunchState(COMPLETED)` commits (Scenario b)**:
     If `UpdateExperimentLaunchState(COMPLETED)` returns `active_state != ACTIVE`, the controller
     does not drop ticks early; if no trials are awaiting objectives, it immediately runs the same
     durable finalization sequence (re-listing work units to catch any trial that completed after
     the first `ListWorkUnits`, reporting remaining terminal trials, calling
     `CompleteStudyFinalization`, and cancelling the pending tick); if any trial is already
     awaiting, it returns `10s` so `finalize` runs on the next tick without running a second
     ClickHouse query in the same tick.
8. **Last-reconcile heartbeat (`RecordStudyReconcileHeartbeat`)**: At the end of every healthy
   active reconcile tick (`nextTick > 0`, including trial dispatch, full-parallelism `M <= 0`
   no-op ticks, deduplicated `len(reqs) == 0` ticks, and `ACTIVE` drain ticks), the controller
   calls ESS `RecordStudyReconcileHeartbeat` with a bounded `5s` timeout derived from the reconcile
   context to advance the storage-only `Experiments.LastReconcileTime` column monotonically without
   modifying `UpdateTime` or `Status.update_time`. Heartbeats are skipped on failed ticks,
   `ErrInvalidStudyConfig`, `NotFound`, non-`STUDY` experiments, and terminal/finalized studies
   (`nextTick == 0`). If the heartbeat RPC fails after successful reconciliation, the controller
   logs a `WARN` and still returns the scheduled `nextTick` so an already-completed dispatch is not
   retried as failed.
9. **Actuator parameter injection (`args_list`)**: When `xmc-actuator` launches a study `WorkUnit`,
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
| ESS liveness sweep | `15s` interval / `5m` stale threshold | Every ESS replica scans `ListStaleStudies` (`ACTIVE` or `study_finalization_pending = true`, `COALESCE(LastReconcileTime, CreateTime) < now - 5m`), skips studies holding `xmc:study-reconcile-lock:{xid}` (`locked`), and enqueues a `delay == 0` tick via `AddDelayedMessage` (first-wins `dedup:{xid}` preserves `75s` postponed retries and deduplicates concurrent ESS replicas). Exported metrics: `xmc_ess_study_liveness_sweeps_total` and `xmc_ess_study_liveness_studies_total`. |

### Outcomes & Observability

`GET /metrics` pre-initializes all five `outcome` series on
`xmc_study_controller_reconcile_ticks_total` at startup:

- **`reconciled`**: lock acquired, reconcile completed (including idempotent Vizier study
  registration for active `STUDY` experiments), lock released, tick acknowledged.
- **`contended`**: another worker already holds `xmc:study-reconcile-lock:{xid}`; the duplicate
  tick is acknowledged immediately without reconciling while the active holder remains responsible
  for the study.
- **`retry_error`**: Redis lock acquisition failed, `reconcile` returned a transient error (including
  the `60s` reconcile timeout), delayed-tick scheduling failed, or `SIGTERM` cancelled an in-flight
  tick. When `reconcile` fails on a live worker (`ctx.Err() == nil`) and the next delayed tick is
  already scheduled after lease release, `HandleTask` acknowledges the stream entry instead of
  requeuing it so the scheduled tick serves as the next attempt without growing the stream backlog
  or dead-lettering the study. When lock acquisition fails, post-lease scheduling fails, or shutdown
  (`ctx.Err() != nil`) interrupts the tick, `ConsumerClient` re-adds and acknowledges the entry up
  to `RedisMaxRetries` (`5`) before moving it to `xmc-study-reconcile-dlq-stream`.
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
environment variable or the `ess-config` ConfigMap), `ESS` creates the study's experiment-level
`PARALLEL_COORDINATES` chart and its `ChartArtifact` atomically in the same storage transaction as
the `STUDY` experiment. `ESS` and the Dashboard Service open the same ESS database, so `ESS` writes
the `Charts`, `ChartPlots`, and `Artifacts` rows directly without calling
`DashboardService.CreateChart`.

```mermaid
sequenceDiagram
    participant Client as SDK / CLI / UI
    participant ESS as Experiment State Server
    participant XID as XID Service
    participant DB as Spanner / Postgres
    participant MS as ClickHouse / BigQuery
    participant DS as Dashboard Service

    Client->>ESS: CreateExperiment(STUDY)
    ESS->>XID: CreateXidEntry (root experiment XID)
    opt Dashboard configured
        ESS->>XID: CreateXidEntry(parent=xids/{xid}) (child artifact XID, pre-commit)
    end
    ESS->>DB: 1 txn: insert STUDY + pin snapshots + insert Charts/ChartPlots (study-{xid}-parallel-coordinates, Wid NULL) + insert Artifacts (ChartArtifact SUCCESS)
    ESS-->>Client: Experiment
    Client->>DS: GET /v1/experiments/{xid}/charts
    DS->>XID: CheckUserAuthorization(xids/{xid}, READER)
    DS->>DB: list Charts rows (Xid = xid AND Wid IS NULL)
    DS-->>Client: ListChartsResponse (experiment-level charts only)
    Client->>DS: GET /v1/experiments/{xid}/charts/study-{xid}-parallel-coordinates:getData
    DS->>XID: CheckUserAuthorization(xids/{xid}, READER)
    DS->>DB: read the experiment's StudyConfig and page through all work units (with trial IDs and parameters)
    DS->>MS: single batched goal-best objective query across all work units (ClickHouse; BigQuery degrades with unset objectives)
    DS-->>Client: ParallelCoordinatesData (axes, objective + bounds, populated trajectories)
```

- **Atomic in-transaction creation**: when `ess_dashboard_service_addr` is configured, `ESS`
  allocates the child artifact XID (`parent = xids/{xid}`) after the root experiment XID and before
  the creation transaction, forwarding the caller's credentials. Inside the same serializable
  storage transaction that inserts the `STUDY` and pins its component snapshots, `ESS` inserts:
  1. the experiment-level `Chart` (`name = experiments/{xid}/charts/study-{xid}-parallel-coordinates`,
     `title = "Parallel Coordinates"`, `wid = 0` / `NULL`, one `PARALLEL_COORDINATES` plot with ID
     `parallel_coordinates`, one-column `GRID` layout), and
  2. the experiment-level `ChartArtifact` under `experiments/{xid}` (`WorkUnitId` `NULL`, display
     name and title `"Parallel Coordinates"`, `url = /v1/experiments/{xid}/charts/study-{xid}-parallel-coordinates`,
     tags `["study", "parallel-coordinates"]`, lifecycle phase `OUTPUT`, `metric_names` listing the
     study's objective metric ID, status `SUCCESS`, and the embedded `Chart`).
  Because both rows are written directly to the shared ESS database in the creation transaction,
  `ESS` never calls `DashboardService.CreateChart` for study charts, and a crash or Dashboard
  Service outage cannot leave a new study with a missing, `FAILED`, or stuck-`PROVISIONING` chart.
  (Work-unit `ChartArtifact` provisioning still calls `DashboardService.CreateChart` asynchronously
  with forwarded caller credentials: `dashboard-service` gRPC validates `CLIENT_ID` on forwarded
  tokens and supports `IAP_EXPECTED_ISSUER` and JWKS validator parity with `ESS`, while full
  `IAP_EXPECTED_HTTP_AUDIENCE` and `IAP_EXPECTED_GRPC_AUDIENCE` parity lands in a follow-up change,
  so IAP-fronted gRPC callers creating work-unit `ChartArtifact`s record `FAILED` with
  `Unauthenticated` until then; study charts are unaffected.)
  User `CreateArtifact` calls continue to reject experiment-level `ChartArtifact` payloads with
  `INVALID_ARGUMENT`. When no Dashboard Service is configured (`ess_dashboard_service_addr` empty,
  the Helm default when `dashboardServiceDeployment.enabled` is `false`), `ESS` skips the child XID
  call and commits the study without a chart or artifact.
- **Deterministic chart ID**: the study chart's resource name is computable from the experiment XID
  as `experiments/{xid}/charts/study-{xid}-parallel-coordinates` (parent-binding reservation rules are
  listed under Experiment-level charts below).
- **UI rendering status**:
  - **Experiment Work Units tab (`experiments/{xid}`)**: `STUDY` experiments mount
    `<xmc-parallel-coordinates-dashboard>` on the Work Units tab, issuing a single
    `GetChartData` request for `experiments/{xid}/charts/study-{xid}-parallel-coordinates` to render
    the interactive ECharts parallel-coordinates plot (multi-axis brushing with active filter chips,
    goal-best Viridis objective color gradient, and hover/pin synchronization) alongside a
    single-RPC trajectories table (default goal-best objective sort, client-side pagination,
    keyboard/mouse pin selection, and WID drill-down links). When performance dashboards are
    disabled (`isPerformanceDashboardEnabled === false`), `GetChartData` is skipped and the tab
    displays a notice above `<xmc-work-units-table>`; similarly, `404` / RPC errors or unavailable
    parallel-coordinates payloads fall back to an error banner with retry and
    `<xmc-work-units-table>`. `STANDARD` experiments continue to mount `<xmc-work-units-table>`
    directly.
  - **Artifacts tab**: `<xmc-chart-artifact-view>` (mounted on work unit pages) guards against
    `PARALLEL_COORDINATES` plots by skipping `GetChartData` and `<xmc-plot-card>`, surfacing
    provisioning status or `error_message` alongside a **View in Work Units** link to
    `/experiments/{xid}?tab=work-units`. On the experiment Artifacts tab, the study's `OUTPUT`
    `ChartArtifact` renders in `<xmc-artifact-card>` inside the `Output` pipeline column with its
    `study` / `parallel-coordinates` tags, provisioning status badge (`PROVISIONING`, `SUCCESS`, or
    `FAILED` with `error_message`), **View in Work Units** navigation action (switching directly to
    the experiment's `Work Units` tab), comma-joined `Metrics`, and collapsible `Chart Data` JSON.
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
- **Trajectories**: one per work unit in ascending ID order, with its opaque optimizer trial ID
  from `WorkUnit.trial_id` (empty when absent), the state of its current execution, creation and
  completion times (completion time unset while running), declared numeric and categorical
  parameter values from `WorkUnit.parameters`, and the goal-best objective value fetched via a
  single batched metrics-store query per study (`QueryBestByWorkUnit` on ClickHouse,
  deduplicating to the latest `execution_id` per step across jobs/replicas before averaging). Trials
  without measurements stay present with `objective_value` unset. `Objective.min_value` and
  `Objective.max_value` span all present finite objective values across all trajectories regardless
  of work unit state, falling back to `[0, 1]` when none exist (constant values report `[v, v]`).
  On BigQuery, `QueryBestByWorkUnit` returns `Unimplemented`; the Dashboard Service logs a warning
  and returns trajectories with `objective_value` unset and `[0, 1]` bounds. Because work units are
  bounded by `maxTrialBudget` and objectives are fetched in one batched query per study rather than
  per work unit, no extra trajectory cap is needed.
- **Failure modes & recovery**:
  - **Fail before commit**: if the child artifact XID cannot be allocated (or fails validation),
    `CreateExperiment(STUDY)` logs the error, increments
    `xmc_ess_study_chart_provisioning_failures_total{stage="artifact"}`, commits nothing, enqueues no
    reconcile tick, and returns the error (preserving gRPC status codes from the XID service, or
    `INTERNAL` otherwise). If the storage transaction itself fails (for example, a chart-ID or
    artifact-ID collision), the entire transaction rolls back so no experiment, chart, plot, or
    artifact row is left behind. Pre-commit or transaction failures can leave unused XID entries, as
    root XID allocation already can.
  - **No retroactive repair**: existing studies with missing or broken charts (including studies
    created by older pods during a rollout, or while the Dashboard Service was disabled) are not
    automatically repaired, and deliberately deleting a study's chart or artifact leaves it deleted.
  - **Read path**: `GetChartData` returns `FAILED_PRECONDITION` when the experiment is not a `STUDY`
    with a `StudyConfig`, and, like every chart, when no metrics store (ClickHouse or BigQuery) is
    configured; it also fails while a configured metrics store is unreachable, because the chart data
    engine is built on it. A missing experiment-level chart, or an experiment-level name that points
    at a work unit chart or another experiment's chart, returns `NOT_FOUND` (unlike work unit charts,
    no default chart is synthesized).
- **Other chart RPCs**: `GetChart`, `UpdateChart`, and `DeleteChart` accept only `charts/{chart}`
  names, for experiment-level and work unit charts alike.
- **Unsaved multi-work-unit plot queries (`QueryChartData`)**: `POST /v1/experiments/{xid}/charts:queryData`
  evaluates an unsaved `SCATTER` `PlotSpec` listing 1–20 work units (`experiments/{xid}/workUnits/{wid}`)
  of one experiment for a single metric without persisting anything, returning one `SeriesData` per
  requested work unit in request order (including empty series for work units without samples yet).
  The handler validates the request, authenticates the caller, checks dependencies, and authorizes
  experiment `READER` via the XID service before verifying work unit existence or querying ClickHouse
  (BigQuery returns `UNIMPLEMENTED`). Persisted chart creation and updates reject `DataSpec.work_units`.
  Each step is deduplicated via `dedupedStepMetricsCTE` (highest `execution_id` across jobs and
  replicas, averaging finite values); series exceeding 1,000 steps are downsampled in SQL while
  preserving the work unit's real last step and exact final value so trial curves match scored values,
  setting `SeriesData.downsampled` and pre-downsampling `SeriesData.mixed_executions`.
