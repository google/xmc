# Experiment State Server (ESS)

The **Experiment State Server (ESS)** is the central control plane service in XManager on Cloud (XMC). It manages the lifecycle, execution states, structured status messages, and metadata for distributed experiments, workloads, and work units.

---

## Service Responsibilities

- **Experiment Lifecycle & State Management**: Tracks active, completed, failed, and aborted experiments (`Experiments` and `WorkUnits` tables in Cloud Spanner).
- **gRPC & HTTP APIs**: Implements AIP-compliant APIs defined in `api/protos/experiment/` (`GetExperiment`, `FetchExperimentStatus`, `ListExperiments`, `CreateExperiment`, `UpdateExperiment`).
- **Component Drift Evaluation**: Dynamically evaluates live component drift against locked snapshot generations on read endpoints, propagating warning banners to client consoles (see [Dynamic Drift Detection](#dynamic-drift-detection)).
- **Hyperparameter Optimization Studies**: Validates and persists `STUDY` experiments with their study definition, and pins the components a study requires (see [STUDY Experiments](#study-experiments)).
- **Preemption Protection Eligibility**: `CreateWorkUnit`, `BatchCreateWorkUnits` and, for the `trial_template` of a `STUDY`, `CreateExperiment` check jobs that set `preemption_protection` against the static eligibility rules in [`internal/validator/preemption_protection.go`](../../internal/validator/preemption_protection.go) before anything is persisted, returning `INVALID_ARGUMENT` for an ineligible spec and `FAILED_PRECONDITION` while `XMC_PREEMPTION_PROTECTION_ENABLED` is off (the default).
- **Paused Task Resumption (`resumption/`)**: When `XMC_PAUSE_SCHEDULING_ENABLED` is enabled, runs a background consumer on `xmc-scheduling-resume-stream` (`ess-group`) that claims resumption triggers from the Health Service, fences concurrent workers via `PauseSchedulingState.ResumptionWorkerId`, filters obsolete/terminal tasks, and replays buffered `PausedTasks` back to `xmc-tasks-stream` with backlog throttling.
- **Expired Row Sweeping (`retentionsweep/`)**: Every replica calls `storage.ExpiredRowStore.DeleteExpiredRows` at startup and then every 12 hours to delete expired status messages, status history, processed paused tasks, and CLI login codes. On PostgreSQL an advisory lock lets only one replica sweep at a time; on Cloud Spanner the call is a no-op because `ROW DELETION POLICY` deletes these rows (see [Expired Rows](../../internal/storage/README.md#expired-rows-expiredrowstore)).
- **Study Liveness Sweeping (`studysweep/`)**: Every replica runs a periodic background sweeper (default every `15s`) that queries `ListStaleStudies` for `STUDY` experiments that are `ACTIVE` or have `study_finalization_pending = true` with `COALESCE(LastReconcileTime, CreateTime) < now - 5m`, skips studies whose `xmc:study-reconcile-lock:{xid}` Redis lease is held, and enqueues a deduplicated `delay == 0` recovery tick onto the Study Controller's delayed reconcile queue (see [Study Liveness Sweeper](#study-liveness-sweeper)).
- **Actuation Sweeping (`actuationsweep/`)**: Every replica runs a periodic background sweeper (default every `1m`) that queries `ListStaleInitializingWorkUnits` via `WorkUnitsByQueueAndPosition` for `INITIALIZING` work units (both `STANDARD` and `STUDY`) whose current execution was created strictly before `now - 10m`, skips when scheduling is paused or queue backlog reaches `500`, claims each candidate transactionally with stateless exponential backoff (`5m`–`1h` cap) by touching its pending `CREATE` operation or inserting a fresh one (never overwriting a `Done` operation), and enqueues a fresh `CREATE` task.
- **Authentication & Authorization**: Integrates OAuth2/OIDC token verification and Google Cloud IAM validation (`auth_dev.go` / `auth_prod.go`).

---

## Directory Structure

```
cmd/experiment_state_server/
├── main.go                     # Service entrypoint, flag parsing, and gRPC/HTTP server bootstrap
├── actuationsweep/             # Periodic sweeper replaying missing CREATE tasks for stale INITIALIZING work units
├── auth_dev.go / auth_prod.go  # Environment-specific authentication interceptors
├── health.go                   # Health check probe handlers (liveness and readiness)
├── resumption/                 # Pause scheduling resumption stream consumer, worker, and task filter
├── retentionsweep/             # Periodic expired-row sweeper (storage.ExpiredRowStore)
├── studysweep/                 # Periodic study liveness sweeper for stale STUDY experiments
├── server/                     # gRPC API handler implementations
│   ├── getexperiment.go        # Fetch single experiment handler
│   ├── getexperimentstatus.go  # Fetch experiment status handler
│   ├── listexperiments.go      # List and filter experiments handler
│   └── ...
└── config/                     # Server configuration definitions
```

---

## Storage Layer

ESS delegates persistence to the storage subsystem defined in [`internal/storage`](../../internal/storage/README.md):
- **Interfaces**: Handlers interact with `storage.Storage` and execute multi-entity atomic mutations via `storage.TransactionRunner` using transaction-scoped repositories (`*storage.Transaction`).
- **Cloud Spanner Backend**: Persistence is implemented in `internal/storage/spanner/` (`experiment/`, `workunit/`, `statusmessage/`, `statushistory/`, `pausestate/`, `pausedtask/`).
- **Hermetic Testing**: Service handlers are unit-tested in memory without database emulators using `storage.MockStorage`.

For details on the transaction model, see [internal/storage/README.md](../../internal/storage/README.md).

---

## Dynamic Drift Detection

When components are updated or deleted in the global catalog, active running experiments may diverge from their locked snapshots. ESS detects this dynamically during read operations without background cron jobs:

1. **Hot-Path Polling Cache**: On high-frequency polling endpoints (`GetExperimentStatus`), ESS caches consistency evaluations for 30 seconds in memory to protect the database from redundant view queries.
2. **Read Path Evaluation**: On `GetExperiment` and `GetExperimentStatus` RPCs, ESS queries the `ExperimentConsistencyInfo` view using the experiment's primary key (`BitReversedXid`).
3. **Warning Propagation**: When divergence is detected, ESS constructs a `StructuredMessage` with `WARNING` severity detailing the specific component generation differences and attaches it to the response `ExperimentStatus`.
4. **Transaction Safety**: Drift checks execute in isolated read-only transactions, ensuring read-write transactions (`FetchExperimentTransaction`) remain strictly side-effect free.

For comprehensive details on the Components subsystem, see [pkg/components/README.md](../../pkg/components/README.md).

---

## Experiment Types

`Experiment.experiment_type` is set by `CreateExperiment` and cannot be changed afterwards; a missing
or `UNSPECIFIED` `experiment_type` is normalized to `STANDARD` before the experiment is stored.
Configuration that only one type uses lives in the `type_config` oneof, and `CreateExperiment`
rejects it with `INVALID_ARGUMENT` when it does not match `experiment_type`.

- `STANDARD`: a regular experiment whose work units are created by the client. It has no
  `type_config`.
- `STUDY`: a hyperparameter optimization study (see [STUDY Experiments](#study-experiments)).

### STUDY Experiments

An experiment with `experiment_type: STUDY` is a hyperparameter optimization study. Its
`study_config` ([`study.proto`](../../api/protos/experiment/study.proto)), the `type_config` member
for studies, carries the search space (`parameters`), the objective (`metrics`), the search
`algorithm`, `max_trial_budget`, `max_parallel_trials`, and the immutable `trial_template`
(`TrialTemplate`, embedding `Executable` and optional `Priority`). Like `experiment_type`,
`study_config` (including `trial_template`) is immutable: it is set only by `CreateExperiment`,
returned by `GetExperiment` and `ListExperiments`, and an `UpdateExperiment` mask that names it
fails with `INVALID_ARGUMENT`. It cannot be used in list filters.

`CreateExperiment` validates the study config before allocating an XID
([`internal/validator/study.go`](../../internal/validator/study.go),
[`internal/validator/studytemplate.go`](../../internal/validator/studytemplate.go)) and returns
`INVALID_ARGUMENT` unless:

- `study_config` is set exactly when `experiment_type` is `STUDY`.
- There is exactly one metric (a single objective) with a `MAXIMIZE` or `MINIMIZE` goal and a
  `metric_id` matching `^[a-zA-Z0-9_.\-/]{1,255}$` (1 to 255 ASCII bytes: letters, digits, `_`,
  `.`, `-`, `/`), matching metrics ingestion. Existing stored studies are not revalidated on read
  or reconcile.
- `algorithm` is `DEFAULT` (Bayesian search), `RANDOM_SEARCH`, `QUASI_RANDOM_SEARCH`, or
  `GRID_SEARCH` (`GAUSSIAN_PROCESS_BANDIT`, `ALGORITHM_UNSPECIFIED`, and empty string are
  rejected).
- There are 1 to 100 parameters with unique IDs matching `^[A-Za-z_][A-Za-z0-9_.-]*$` (at most
  128 characters).
- Double and integer bounds satisfy `min_value <= max_value` (equal bounds fix the parameter) and
  double bounds are finite. Categorical and discrete parameters have 1 to 1000 unique values.
  `LOG` and `REVERSE_LOG` scales require positive values, and categorical parameters take no scale.
- `max_trial_budget` and `max_parallel_trials` are positive.
- `trial_template` is non-nil, `trial_template.priority` is a known `Priority` enum value, and
  `trial_template.executable` passes the same `JobSetExecutable` validation as `CreateWorkUnit`
  (reported under `experiment.study_config.trial_template.executable...`).
- Placeholder and parameter-delivery merge rules hold across `trial_template.executable.jobset.jobs`:
  - **Single-job append mode (no `${trial.*}` placeholders)**: valid only when `jobset.jobs` has
    1 job; trial dispatch appends `--<parameter_id>=<value>` to the primary container's `args_list`.
  - **Placeholder substitution mode (`${trial.<parameter_id>}`)**: allowed only in container
    `args_list` entries (`spec`, `sidecars`, `init_containers`) of any job, and **required** when
    `len(jobset.jobs) > 1` (multi-job templates without placeholders are rejected; no implicit
    broadcast). Every `${trial.<id>}` must name a declared parameter, every declared parameter must
    be referenced at least once, and any referenced `CategoricalValueSpec` must restrict all values
    to `^[A-Za-z0-9_.:/=+-]+$`.
  - **Reserved / malformed placeholders**: `${input.*}` is rejected everywhere (reserved),
    unclosed `${trial.` or empty `${trial.}` is rejected in `args_list`, `${trial.` is rejected in
    `docker_image`, `command`, deprecated `args`/`env_vars` maps, and structured `env`
    (`name`/`value`), while other `${...}` expressions (e.g. `${VAR}`, `${HOME}`) pass through
    unchanged.

After authorizing the creator and still before allocating an XID, `CreateExperiment` also checks
`trial_template` against the
[preemption protection eligibility rules](../../internal/validator/preemption_protection.go) that
`BatchCreateWorkUnits` applies to every trial. The template is immutable, so a template whose trials
could never be created is rejected up front: with `FAILED_PRECONDITION` when it sets
`preemption_protection` while `XMC_PREEMPTION_PROTECTION_ENABLED` is off, and with
`INVALID_ARGUMENT` when it is not eligible (reported under `experiment.study_config.trial_template`).

When trials are dispatched from `trial_template` (both in single-job `--<parameter_id>=<value>`
append mode and `${trial.<parameter_id>}` substitution mode), parameter values follow a single
formatting contract: integral values (including integer-valued `google.protobuf.Struct` numbers)
format without `.0`, doubles format in shortest round-trip representation, and categorical values
are emitted verbatim.

A study requires the `hpo` component, which depends on `vizier` and `clickhouse`; `hpo` and `vizier`
ship, disabled by default, in the [`stable-2026b` profile](../../deploy/profiles/stable-2026b/README.md). `CreateExperiment`
checks that all three are ready before allocating an XID and again in the transaction that inserts
the experiment, then pins them as `ExperimentComponentSnapshots` at their current generation (see
[Create Experiment](../../docs/flows/experiment_lifecycle.md#1-create-experiment)). Because `hpo` and
`vizier` are `EXPERIMENTAL`, [Dynamic Drift Detection](#dynamic-drift-detection) attaches a
"uses experimental components" `WARNING` to the status returned by `GetExperiment` and
`GetExperimentStatus` while the study is `ACTIVE`; the warning is computed at read time and never stored.

The operator limits study size and concurrency with the `hpo` component parameters `maxTrialBudget`
(default `1000`) and `maxParallelTrials` (default `100`; see the
[hpo component README](../../deploy/profiles/stable-2026b/components/hpo/README.md)). In the creation
transaction, ESS caps a larger `max_trial_budget` or `max_parallel_trials` independently at its
configured limit (allowing `max_parallel_trials > max_trial_budget`), stores the effective values,
and appends a distinct warning such as `max_trial_budget 5000 exceeds the hpo component limit;
clamped to 1000` or `max_parallel_trials 250 exceeds the hpo component limit; clamped to 100`
(joined with `"; "` when both are clamped) to the initial status message, raising it to `WARNING`.
Unlike the drift and experimental components warnings, these warnings are persisted with the
experiment and in its status message history. On read, drift detection appends its warnings to the
stored message instead of replacing it, and skips a warning that is already present.

After a study is committed, `CreateExperiment` publishes one protojson `StudyReconcilePayload`
naming it to the `xmc-study-reconcile-stream` Redis stream (on `-redis_addr`), which the
[Study Controller](../../cmd/study_controller) consumes; the tick is delivered at least once. The
publish is bounded at 2s and survives a client cancelling the RPC. A failed publish does not fail
the RPC: ESS logs it and increments the `xmc_ess_study_reconcile_enqueue_failures_total` counter,
and the study stays created until the ESS `studysweep` liveness sweeper (`15s` interval / `5m`
stale threshold) recovers it (see [Study Liveness Sweeper](#study-liveness-sweeper) and
[Create Experiment](../../docs/flows/experiment_lifecycle.md#1-create-experiment)).

When `ess_dashboard_service_addr` is configured (via environment variable or the `ess-config`
ConfigMap), `CreateExperiment` allocates a child artifact XID (parent `xids/{xid}`) after the root
XID and before the creation transaction, then writes the study's experiment-level
parallel-coordinates `Chart` (deterministic `chart_id = study-{xid}-parallel-coordinates`,
reserved by [`internal/validator/studychart.go`](../../internal/validator/studychart.go) for
`experiments/{xid}`, one `PARALLEL_COORDINATES` plot with ID `parallel_coordinates`, one-column
`GRID` layout) and its `SUCCESS` `ChartArtifact` (title and display name `"Parallel Coordinates"`,
`metric_names` set to the study's objective metric ID, embedded `Chart`) in the **same storage
transaction** as the `STUDY` experiment ([`server/studychart.go`](server/studychart.go),
[`internal/experiment/studychart.go`](../../internal/experiment/studychart.go)). External
`CreateArtifact` calls continue to reject experiment-level `ChartArtifact` payloads with
`INVALID_ARGUMENT`, and `DashboardService.CreateChart` is not called for study charts. If child XID
allocation fails, ESS logs the error, increments
`xmc_ess_study_chart_provisioning_failures_total{stage="artifact"}`, and fails `CreateExperiment`
before committing anything or enqueueing a reconcile tick; any storage failure rolls back the entire
transaction. When `ess_dashboard_service_addr` is empty, ESS skips the child XID call and chart
creation without incrementing the counter (see
[Study Lifecycle §3](../../docs/flows/study_lifecycle.md#3-study-visualization-parallel-coordinates-chart)).

A study's work units are its trials, which only the study controller creates. `CreateWorkUnit` on a
`STUDY` experiment returns `FAILED_PRECONDITION` without writing anything
([`internal/workunit/createworkunit.go`](../../internal/workunit/createworkunit.go)), and rejects
`parameters` and `trial_id` with `INVALID_ARGUMENT`.

#### Completing Study Launches & Finalization: `UpdateExperimentLaunchState` and `CompleteStudyFinalization`

Only the study controller may transition a `STUDY` experiment's `launch_state` to `COMPLETED`
([`server/updateexperimentlaunchstate.go`](server/updateexperimentlaunchstate.go),
[`internal/experiment/updateexperimentlaunchstate.go`](../../internal/experiment/updateexperimentlaunchstate.go))
or clear `status.study_finalization_pending`
([`server/completestudyfinalization.go`](server/completestudyfinalization.go),
[`internal/experiment/completestudyfinalization.go`](../../internal/experiment/completestudyfinalization.go)):

- **Study controller (`parameters.studyControllerServiceAccount`)**: Bypassing XID `WRITER` ACLs and
  skipping `GetXidEntry` (returning `acls` unset, matching `GetExperiment`), the study controller may
  call `UpdateExperimentLaunchState(COMPLETED)` on `STUDY` experiments (atomically setting
  `status.study_finalization_pending = true`). Retrying `COMPLETED` on an already-`COMPLETED`
  `STUDY` returns the existing experiment idempotently without mutating storage, while calling
  `COMPLETED` on a `FAILED` `STUDY` returns `FAILED_PRECONDITION`. Calling
  `UpdateExperimentLaunchState` with `FAILED` or on a non-`STUDY` (`STANDARD`) experiment returns
  `PERMISSION_DENIED` even if the study controller also holds XID `WRITER` ACLs.
  Once `active_state == INACTIVE` and `launch_state == COMPLETED`, the study controller calls
  `CompleteStudyFinalization` to clear `status.study_finalization_pending` to `false` and atomically
  persist the optional `study_result` in the same transaction (idempotent on repeat calls without
  overwriting an already-stored result; `FAILED_PRECONDITION` while `ACTIVE` or non-`COMPLETED`;
  `INVALID_ARGUMENT` if `study_result` has an invalid outcome, non-finite objective, or a
  `best_trial.work_unit` that does not belong to the study or is not `COMPLETED`; `PERMISSION_DENIED`
  on non-`STUDY` experiments or for non-controller callers). When `BEST_TRIAL_FOUND` is supplied,
  ESS populates `best_trial.trial_id` from the stored work unit; omitting `study_result` remains
  valid for rolling-upgrade compatibility.
- **Regular `WRITER` callers**: Calling `UpdateExperimentLaunchState(COMPLETED)` on a `STUDY`
  experiment is rejected with `FAILED_PRECONDITION`. `UpdateExperimentLaunchState(FAILED)` remains
  allowed so clients can mark a study launch failed if setup exits with an error. `CreateExperiment`
  strips any caller-supplied `study_result`, and `UpdateExperiment` rejects `study_result` in the
  update mask with `INVALID_ARGUMENT`. `STANDARD` experiments are unchanged.

##### Reading `Experiment.study_result`

Readers of `Experiment.study_result` (an `OUTPUT_ONLY` field on `Experiment`) interpret its state
jointly with `Experiment.status`:

| Experiment state | `Experiment.study_result` | Meaning |
| :--- | :--- | :--- |
| `active_state == ACTIVE` or `status.study_finalization_pending == true` | Unset (`nil`) | **Pending** — trials are still running or finalization has not completed yet. |
| `active_state == INACTIVE`, `launch_state == COMPLETED`, `study_finalization_pending == false` | Set (`BEST_TRIAL_FOUND` or `NO_ELIGIBLE_TRIAL`) | **Finalized with outcome** — authoritative winning trial (read parameters from the referenced `WorkUnit.parameters`) or no eligible trial. |
| `active_state == INACTIVE`, `launch_state == COMPLETED`, `study_finalization_pending == false` | Unset (`nil`) | **Not recorded** — the study finished before `study_result` persistence was rolled out. |
| `launch_state == FAILED` (or non-`STUDY` experiment) | Unset (`nil`) | **No result** — failed studies do not run finalization and never receive a `study_result`. |

#### Reading Studies & Deployment Admission: `GetExperiment`

ESS's gRPC authorizer (`server.NewProd` / `studyControllerAdmission`) admits the active `hpo`
component's `parameters.studyControllerServiceAccount` in addition to the deployment admission
allowlist (`allowed_emails` / `authorized_iam_role`), so the dedicated study controller GSA does not
need broad deployment admission. Normal user traffic checks the deployment admission delegate first
(zero component-catalog overhead); on delegate denial or error, ESS falls back to checking the
active `hpo` component record.

In `GetExperiment` ([`server/getexperiment.go`](server/getexperiment.go)), normal user traffic
checks XID ACLs first (zero component-catalog lookups). When the XID service returns
`PERMISSION_DENIED` or `INTERNAL` (e.g. during a CRM outage), ESS checks whether the caller's
verified email matches `parameters.studyControllerServiceAccount` (ASCII case-insensitive) of an
enabled or pending-reconciliation (and experimentally acknowledged) `hpo` component; if so, it reads
the experiment from storage directly and returns it (with `acls` unset) only when
`experiment_type == STUDY`, rejecting non-`STUDY` experiments with `PERMISSION_DENIED` (`NOT_FOUND`
if the experiment does not exist). When the `hpo` component is missing, disabled, unacknowledged, or
the parameter is empty, the XID error is returned (fail closed).

#### Creating Trials: `BatchCreateWorkUnits`

The study controller creates trials with `BatchCreateWorkUnits` (AIP-233, `POST
/v1/{parent=experiments/*}/workUnits:batchCreate`). The request holds 1 to 500 `CreateWorkUnitRequest`s
whose `parent` is empty or the batch `parent` and whose `work_unit_id` is unset. The response is
synchronous: the created work units, in request order, with contiguous IDs that follow the
experiment's largest work unit ID. ESS checks, in order
([`server/batchcreateworkunits.go`](server/batchcreateworkunits.go)):

| Check | Error |
| :--- | :--- |
| The caller is authenticated. | `UNAUTHENTICATED` |
| `parent` is an experiment name. | `INVALID_ARGUMENT` |
| The caller's verified email equals the `hpo` component parameter `studyControllerServiceAccount` (ASCII case-insensitive). XID ACLs are not consulted. A missing, disabled, or unacknowledged `hpo` component or an empty parameter rejects every caller. This check runs before the experiment is read or the payload is validated. | `PERMISSION_DENIED` |
| The experiment exists. | `NOT_FOUND` |
| The experiment is a `STUDY`; other types are not supported yet. | `UNIMPLEMENTED` |
| The request holds 1 to 500 requests, each work unit is valid, as for `CreateWorkUnit`, and trial IDs are unique in the batch. | `INVALID_ARGUMENT` |
| Each work unit has a `trial_id` (at most 128 bytes, printable) and `parameters` with exactly one feasible value per `study_config` parameter: a finite number in range for `DOUBLE`, an integral one for `INTEGER`, one of the values for `DISCRETE`, and one of the category strings for `CATEGORICAL`. | `INVALID_ARGUMENT` |
| Inside the commit transaction, the study's `launch_state` is `LAUNCHING` (and `study_config` is present). | `FAILED_PRECONDITION` |
| Inside the commit transaction, `total_trials + len(requests) <= max_trial_budget` and `active_trials + len(requests) <= max_parallel_trials` (computed from the locked experiment's `child_state_counts`, excluding terminal states `STOPPED`, `COMPLETED`, `FAILED` from `active_trials`). | `RESOURCE_EXHAUSTED` |
| Every `(experiment, trial_id)` is unique across all persisted work units of the study (enforced by the `WorkUnitsByExperimentAndTrialId` unique index on both Cloud Spanner and PostgreSQL). | `ALREADY_EXISTS` |

ESS then writes all work units in one transaction
([`internal/workunit/batchcreateworkunits.go`](../../internal/workunit/batchcreateworkunits.go)): it
checks the caller against the `hpo` component again, reads and locks the experiment once, revalidates
`launch_state == LAUNCHING` and remaining `max_trial_budget` / `max_parallel_trials` capacity,
allocates the IDs with a single next-ID read, inserts the work units in one write (subject to the
unique `(experiment, trial_id)` index), and updates the experiment's denormalized status and
resources once. After the commit it records one creation operation per work unit and enqueues all
creation tasks in one pipelined Redis round trip. A work unit whose operation or task cannot be
created gets the `FATAL` status message `CreateWorkUnit` uses on enqueue failure (`CreateWorkUnit`
does not mark `FATAL` if operation creation fails); ESS writes these messages for all such work
units in one transaction. Then any already-recorded `Operation` for such a work unit is marked
`Done` with `INTERNAL`, and the RPC returns `INTERNAL` naming those work units; the other work
units are scheduled. This cleanup runs even if the caller cancels the RPC, bounded by its own
timeout. Because `(experiment, trial_id)` uniqueness is enforced at the database layer, duplicate
submissions across batches, stale concurrent holders, or ambiguous commit retries fail atomically
with `ALREADY_EXISTS` without duplicating trials or leaking budget. `parameters` and `trial_id` are
immutable and returned by `GetWorkUnit` and `ListWorkUnits`.

#### Recording Study Reconcile Heartbeats: `RecordStudyReconcileHeartbeat`

At the end of every healthy active reconcile tick, the study controller calls
`RecordStudyReconcileHeartbeat` ([`server/recordstudyreconcileheartbeat.go`](server/recordstudyreconcileheartbeat.go),
`POST /v1/{name=experiments/*}:recordStudyReconcileHeartbeat`) to record its latest healthy
reconcile timestamp in the storage-only `Experiments.LastReconcileTime` column:

- **Authorization**: Authorized exclusively via `workunit.AuthorizeStudyController` (fail closed
  with `PERMISSION_DENIED` for non-controller callers or when the `hpo` component is missing or
  disabled, regardless of XID ACLs; `INTERNAL` on component-catalog lookup errors).
- **Study validation**: Returns `NOT_FOUND` if the experiment does not exist and
  `PERMISSION_DENIED` if `experiment_type != STUDY` (matching `CompleteStudyFinalization`).
- **Monotonic storage-only write**: Advances `Experiments.LastReconcileTime` strictly monotonically
  to `time.Now().UTC()` (older timestamps never overwrite newer ones across lease loss) without
  modifying `Experiments.UpdateTime` or `ExperimentStatus.update_time`.

#### Study Liveness Sweeper

Every ESS replica runs a background study liveness sweeper ([`studysweep/sweeper.go`](studysweep/sweeper.go))
wired in [`server/prod.go`](server/prod.go) reusing `studyReconcilePublisher.Client` (no-op when the
publisher is `nil`):

- **Stale-study query**: Every `15s`, queries `ExperimentStore.ListStaleStudies` with
  `cutoff = now - 5m` (strict `<`), matching `STUDY` experiments where
  `active_state = ACTIVE OR study_finalization_pending = true` and
  `COALESCE(LastReconcileTime, CreateTime) < cutoff` in deterministic keyset-paginated batches.
- **Lock-aware skip**: Checks `EXISTS xmc:study-reconcile-lock:{xid}` before enqueueing; if held,
  records `locked` and skips enqueue so in-flight reconciles do not trigger noisy `contended`
  ticks, while pod crashes recover on the first sweep after the `70s` lease expires (once past the
  stale threshold).
- **Deduplicated delayed enqueue**: Enqueues `StudyReconcilePayload{Experiment: "experiments/{xid}"}`
  via `DelayedPublisherClient.AddDelayedMessage(..., 0, strconv.FormatInt(xid, 10))`. First-wins
  deduplication on `dedup:{xid}` preserves in-flight `75s` `PostponeDelayedMessage` retries and
  deduplicates concurrent ESS replicas without leader election; `xmc-study-controller`'s
  `DelayedPromoter` promotes the `delay == 0` entry within `1s`.
- **Prometheus metrics**: Exports `xmc_ess_study_liveness_sweeps_total{status="ok"|"error"}` and
  `xmc_ess_study_liveness_studies_total{outcome="enqueued"|"deduplicated"|"locked"|"error"}`.

#### Actuation Sweeper

Every ESS replica runs a background actuation sweeper ([`actuationsweep/sweeper.go`](actuationsweep/sweeper.go))
wired in [`server/prod.go`](server/prod.go) when `taskQueue` is non-nil:

- **Stale-`INITIALIZING` query**: Every `1m`, queries `WorkUnitStore.ListStaleInitializingWorkUnits`
  with `cutoff = now - 10m` (strict `<` on `ExecutionCreateTime`, longer than the `2m` processing
  timeout and `5m` abandoned-message reclaim), scanning active rows via `WorkUnitsByQueueAndPosition`.
- **Pause and backlog guards**: Skips the sweep when `PauseState().Get` reports scheduling is
  paused, and defers when `TaskQueue.CalculateBacklogLength` reaches `500` (using backlog only as a
  throttle).
- **Transactional claim and replay**: Locks the work unit row, confirms `INITIALIZING` on the same
  execution before `cutoff`, checks the latest `CREATE` operation against stateless exponential
  backoff (`5m` floor, `1h` cap), touches the pending operation or inserts a new one (never
  overwriting a `Done` operation), and enqueues a fresh `CREATE` task with the experiment's priority
  and original requester (or experiment creator fallback).
- **Prometheus metrics**: Exports
  `xmc_ess_actuation_sweep_work_units_total{outcome="replayed"|"skipped"|"error"}`.

#### Rejecting Manual Study Trial Restarts

`RestartWorkUnit` and `BatchRestartWorkUnits` reject `STUDY` experiments with `FAILED_PRECONDITION`
(mirroring unary `CreateWorkUnit`), enforced both early in the handler (so `BatchRestartWorkUnits`
rejects empty studies too) and inside the `restartWorkUnitExecutions` transaction. Study trials are
managed exclusively by the study controller and cannot be restarted manually; `STANDARD` experiment
restart behavior is unchanged.

##### Trust Boundary

Owning or writing to a study does not let a user create its trials. The experiment creator, like
every other user, calls with their own identity. The email comes from the Google-signed ID token
that ESS verifies (the `x-goog-user-email` header is not trusted), so it never matches the
configured study controller, and `BatchCreateWorkUnits` fails with `PERMISSION_DENIED`. XID ACLs
grant nothing there. Conversely, the configured `parameters.studyControllerServiceAccount` identity
bypasses deployment admission and XID ACLs to call `GetExperiment`, `ListWorkUnits`,
`BatchCreateWorkUnits`, `UpdateExperimentLaunchState(COMPLETED)`, `CompleteStudyFinalization`, and
`RecordStudyReconcileHeartbeat` on all `STUDY` experiments (on non-`STUDY` experiments,
`GetExperiment`, `ListWorkUnits`, `UpdateExperimentLaunchState`, `CompleteStudyFinalization`, and
`RecordStudyReconcileHeartbeat` return `PERMISSION_DENIED` and `BatchCreateWorkUnits` returns
`UNIMPLEMENTED`; on `STUDY` experiments, `UpdateExperimentLaunchState(FAILED)` also returns
`PERMISSION_DENIED`). Non-controller callers calling `CompleteStudyFinalization` or
`RecordStudyReconcileHeartbeat` always receive `PERMISSION_DENIED` regardless of XID ACLs.

The check is only as strong as control over the configured identity. These principals can pass it:

| Principal | How |
| :--- | :--- |
| Holders of `roles/iam.serviceAccountTokenCreator` on the study controller's Google service account | They can mint ID tokens for it. |
| Users who can run pods as the `xmc-study-controller` Kubernetes ServiceAccount in the release namespace | Workload Identity hands such pods that service account's tokens. |
| Users who can edit the `hpo` Component | They can point `parameters.studyControllerServiceAccount` at an identity they control. |

Grant none of these beyond the operators who run XMC. See
[Securing the Study Controller Identity](../../deploy/profiles/stable-2026b/components/hpo/README.md#securing-the-study-controller-identity).

---

## Testing & Verification

Run hermetic unit and integration tests using Bazel:

```bash
# Test ESS server handlers
bazel test //cmd/experiment_state_server/...

# Test drift evaluation (caching and warning formatting)
bazel test //internal/experiment:experiment_test

# Test Spanner storage and drift detection queries against the emulator
bazel test //internal/storage/spanner/experiment:experiment_test
```
