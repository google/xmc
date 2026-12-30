# Redis Task Queue (`internal/task_queue_redis`)

Redis Streams-backed task queue for asynchronous work delivery, consumer-group processing,
dead-letter routing, and ZSET-backed delayed scheduling.

---

## 1. Stream, Consumer, and DLQ Overview

The [`redisclient`](redisclient) package wraps `go-redis/v9` around a single target Redis Stream:

- **`Publisher` ([`publisher.go`](redisclient/publisher.go))**: Publishes messages via `XADD`
  (`MAXLEN ~ 10000`) with `data` and `failedAttempts` fields, either singly (`AddMessage`) or in a
  pipelined batch (`AddMessages`), and exposes `BacklogLength` for stream backlog inspection.
- **`Consumer` ([`consumer.go`](redisclient/consumer.go))**: Reads messages via `XREADGROUP`
  (`StartWorker`), reclaims abandoned entries via `XAUTOCLAIM` (`RunCleanup`), retries transient
  failures up to `MaxRetries` by re-adding with incremented `failedAttempts`, and routes
  permanently failing or malformed messages to `DLQStreamName`.
- **Test double ([`fake.go`](redisclient/fake.go))**: `FakeClient` implements `Publisher` and
  `Consumer` (plus `AddDelayedMessage`, `PostponeDelayedMessage`, and `CancelDelayedMessage`) for
  hermetic unit tests.

---

## 2. Delayed Scheduling (`DelayedPublisherClient` & `DelayedPromoter`)

Delayed delivery is built on top of a per-stream Redis Sorted Set (ZSET) and atomic Lua scripts:

- **`DelayedPublisherClient` ([`delayed_publisher.go`](redisclient/delayed_publisher.go))**:
  - `AddDelayedMessage(ctx, data, delay, dedupKey) (scheduled bool, err error)`: Schedules `data`
    for delivery to the target stream after `delay`, deduplicated by `dedupKey`. Ignores waiting
    markers so self-rescheduling workers are never blocked. Rejects empty `dedupKey`, negative
    `delay`, or empty `data`.
  - `AddDelayedMessageIfIdle(ctx, data, delay, dedupKey, lockKey) (status DelayedEnqueueStatus, err error)`:
    Atomically checks in one Lua script whether `lockKey` (`locked`), `dedup:<dedupKey>` (`delayed`),
    or `waiting:<dedupKey>` (`waiting`) exists, and schedules `data` after `delay` (`enqueued`) only
    when all three are absent. Used by multi-replica sweepers without leader election.
  - `ClearWaiting(ctx, dedupKey) error`: Removes `delayed:<stream>:waiting:<dedupKey>` when a worker
    takes a promoted message from the stream.
  - `PostponeDelayedMessage(ctx, data, minDelay, dedupKey) (scheduled bool, err error)`: Ensures
    a pending entry for `dedupKey` is due no earlier than `now + minDelay` (updating the ZSET
    score and refreshing payload/dedup TTLs to `minDelay + 24h` when moved later, without
    shrinking TTLs or touching entries already due at or after `now + minDelay`), or heals/inserts
    it if the ZSET member or payload key is missing. Returns `true` if the due time moved or an
    entry was inserted.
  - `CancelDelayedMessage(ctx, dedupKey) (cancelled bool, err error)`: Atomically removes any
    pending ZSET member, payload key, and dedup key for `dedupKey` (`ZREM` + `DEL` in one Lua
    script), releasing the dedup key so future scheduling succeeds. Returns `true` if any pending
    state was removed, or `false` if nothing was pending (for example, already promoted). Rejects
    empty `dedupKey`.
- **`DelayedPromoter` ([`delayed_promoter.go`](redisclient/delayed_promoter.go))**:
  - `Start(ctx)` runs a background polling loop (default `PollInterval` `1s`, default `BatchSize`
    `100`, default `WaitingTTL` `10m`) that moves due entries into the target stream and sets each
    promoted entry's waiting marker (`PX` TTL) using one atomic Lua script per promotion batch.
  - Safe to run concurrently on **every replica** without leader election: Redis executes each Lua
    script atomically, so only one promoter can promote and remove a given due entry.
  - If a promoter dies mid-run, unpromoted entries stay in the ZSET and are promoted on the next
    poll by another replica or after restart.
  - If a ZSET member's payload key has expired before promotion, the promoter removes the ZSET
    member and dedup key without `XADD`, and logs a warning with the member ID only (never the
    payload).
  - Stops cleanly when the `Start(ctx)` context is cancelled or when `Stop()` + `Wait()` are
    called.

### Key Layout (Namespaced by Stream)

For a target stream `<stream>`:

| Key | Type | Purpose |
| :--- | :--- | :--- |
| `delayed:<stream>:zset` | ZSET | Pending `dedupKey` members scored by due timestamp in Unix milliseconds (`nowMs + delayMs`). |
| `delayed:<stream>:payload:<dedupKey>` | String | Message `data` payload to `XADD` upon promotion (with `delay + 24h` safety TTL). |
| `delayed:<stream>:dedup:<dedupKey>` | String | Marker (`"1"`) enforcing first-wins deduplication while `dedupKey` is pending (with `delay + 24h` safety TTL). |
| `delayed:<stream>:waiting:<dedupKey>` | String | Marker (`"1"`) set atomically on promotion with `WaitingTTL` (`10m` default, `PX`) indicating a tick is waiting in `<stream>`; cleared by workers when they start the tick. |

### Server-Clock, First-Wins, TTL, and Script-Cache Semantics

- **Server clock (`TIME`)**: Both `AddDelayedMessage` and `DelayedPromoter` compute timestamps from
  `redis.call('TIME')` (`sec * 1000 + floor(usec / 1000)` ms), never the client clock, avoiding
  clock-skew issues across replicas.
- **First-wins deduplication**: If `delayed:<stream>:dedup:<dedupKey>` already exists when
  `AddDelayedMessage` runs, it returns `scheduled = false, err = nil` and leaves the existing
  scheduled payload and due timestamp untouched. Promotion atomically deletes the dedup key so the
  next tick can be scheduled.
- **Safety TTL (`delay + 24h`)**: `AddDelayedMessage` sets an `EX` expiration of
  `ceil(delaySeconds) + 86400` on both the dedup key and payload key so an out-of-sync or cleared
  ZSET cannot permanently block future scheduling.
- **Script-cache resilience**: All Lua scripts use `go-redis` `redis.NewScript` (`Script.Run`),
  which executes `EVALSHA` and automatically falls back to `EVAL` if Redis's script cache is
  flushed.

### Requirements

- **Non-cluster Redis >= 6.2**: The package requires non-cluster Redis >= 6.2 (the stream consumer
  uses `XAUTOCLAIM`, and the promoter Lua script accesses per-member payload and dedup keys not
  declared in `KEYS` without Redis Cluster hash-slot tags).

---

## 3. Periodic-Tick Pattern

Callers implementing self-rescheduling periodic ticks (such as
[`cmd/study_controller/worker/reconcile.go`](../../cmd/study_controller/worker/reconcile.go))
should follow this pattern:

1. **Verify the target is live**: Read authoritative state first; if the target is missing
   (`NotFound`), inactive, or in a terminal state, return `0` (`nil`) without scheduling a new
   tick.
2. **Schedule the next tick before doing the work**: Call `AddDelayedMessage` on a detached `2s`
   context with a deterministic `dedupKey` (e.g., decimal entity ID) before executing the main side
   effect so the next tick survives a worker crash or pod restart.
3. **Treat a schedule error as retryable and `scheduled == false` as success**: If
   `AddDelayedMessage` returns an error, return it so the stream consumer retries before executing
   the work; if `scheduled == false`, another tick is already pending (first-wins), so continue
   normally.
4. **Perform all post-reconcile scheduling after releasing the per-entity lock**: Both the
   post-work `10s` re-arm (on success and error for a verified live target) and any `30s` fallback
   tick on transient read errors (including `nil` records) must be scheduled **after** `releaseLease`
   completes, on a detached `2s` context (joining any schedule error with `errors.Join`). After a
   failed lock release (anything other than `ErrLeaseLost`), postpone the pending tick past lock
   expiry (`>= lease TTL`, e.g., `defaultLeaseTTL + 5s`) with `PostponeDelayedMessage` so a
   shorter pending tick is moved later instead of being dropped by first-wins dedup.
5. **Cancel on permanent failure**: When a verified live target fails permanently (such as
   `ErrInvalidStudyConfig` while `ctx.Err() == nil`), call `CancelDelayedMessage` on a detached
   `2s` context and skip re-arming so the pending pre-armed tick is removed and no new tick is
   scheduled. Log any cancellation failure without payload or config contents, and still return the
   original permanent error. If the pre-armed tick was already promoted before failure
   (`cancelled == false`), that promoted entry will execute once more before stopping.
