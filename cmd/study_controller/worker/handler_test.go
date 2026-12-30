// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//	http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package worker

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/redis/go-redis/v9"
	"xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/redislock"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
	"xmanager_cloud/pkg/study"
)

type fakeLease struct {
	mu                 sync.Mutex
	releaseFn          func(ctx context.Context) error
	releaseCalls       int
	releaseCtxErr      error
	releaseHasDeadline bool
}

func (l *fakeLease) Release(ctx context.Context) error {
	l.mu.Lock()
	l.releaseCalls++
	l.releaseCtxErr = ctx.Err()
	_, l.releaseHasDeadline = ctx.Deadline()
	fn := l.releaseFn
	l.mu.Unlock()
	if fn != nil {
		return fn(ctx)
	}
	return nil
}

type fakeLocker struct {
	mu      sync.Mutex
	lease   Lease
	err     error
	lastKey string
	calls   int
}

func (f *fakeLocker) Acquire(_ context.Context, key string) (Lease, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls++
	f.lastKey = key
	if f.err != nil {
		return nil, f.err
	}
	return f.lease, nil
}

type stubLockClient struct {
	redisclient.Client
	redis.Scripter
	setErr      error
	gotTTL      time.Duration
	deletedKeys []string
}

func (s *stubLockClient) Del(_ context.Context, keys ...string) *redis.IntCmd {
	s.deletedKeys = append(s.deletedKeys, keys...)
	return redis.NewIntResult(int64(len(keys)), nil)
}

func (s *stubLockClient) SetArgs(_ context.Context, _ string, _ any, a redis.SetArgs) *redis.StatusCmd {
	s.gotTTL = a.TTL
	if s.setErr != nil {
		return redis.NewStatusResult("", s.setErr)
	}
	return redis.NewStatusResult("OK", nil)
}

func (s *stubLockClient) EvalSha(_ context.Context, _ string, _ []string, _ ...any) *redis.Cmd {
	cmd := redis.NewCmd(context.Background())
	cmd.SetVal(int64(1))
	return cmd
}

func snapshotOutcomes() map[string]float64 {
	outcomes := []string{outcomeReconciled, outcomeContended, outcomeRetryError, outcomeInvalidPayload, outcomeInvalidStudy}
	snap := make(map[string]float64, len(outcomes))
	for _, o := range outcomes {
		snap[o] = testutil.ToFloat64(reconcileTicksTotal.WithLabelValues(o))
	}
	return snap
}

func diffOutcomes(before map[string]float64) map[string]float64 {
	deltas := make(map[string]float64)
	for k, v := range snapshotOutcomes() {
		if delta := v - before[k]; delta != 0 {
			deltas[k] = delta
		}
	}
	return deltas
}

func newLogContext(buf *bytes.Buffer) context.Context {
	return logging.WithLogger(context.Background(), slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelDebug})))
}

func TestNewHandler_ValidationAndRedisWiring(t *testing.T) {
	valid := &fakeLocker{lease: &fakeLease{}}
	tests := []struct {
		name    string
		params  HandlerParams
		wantErr bool
	}{
		{name: "nil locker", params: HandlerParams{}, wantErr: true},
		{name: "negative reconcile timeout", params: HandlerParams{Locker: valid, ReconcileTimeout: -time.Second}, wantErr: true},
		{name: "negative release timeout", params: HandlerParams{Locker: valid, ReleaseTimeout: -time.Second}, wantErr: true},
		{name: "reconcile timeout at process timeout", params: HandlerParams{Locker: valid, ReconcileTimeout: constants.RedisProcessTimeout}, wantErr: true},
		{name: "valid defaults", params: HandlerParams{Locker: valid}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			got, err := NewHandler(tc.params)
			if (err != nil) != tc.wantErr || (!tc.wantErr && got == nil) {
				t.Fatalf("NewHandler(%+v) = (%v, %v), wantErr %v", tc.params, got, err, tc.wantErr)
			}
		})
	}

	var nonLockConsumer redisclient.ConsumerClient
	typedNilConsumer := NewRedisConsumer("127.0.0.1:6379")
	_ = typedNilConsumer.Close(context.Background())
	typedNilConsumer.Client = (*redis.Client)(nil)
	for _, bad := range []*redisclient.ConsumerClient{nil, &nonLockConsumer, typedNilConsumer} {
		if _, err := NewRedisHandler(bad, nil); err == nil {
			t.Fatalf("NewRedisHandler(%+v) error = nil, want error", bad)
		}
	}

	okConsumer := NewRedisConsumer("127.0.0.1:6379")
	_ = okConsumer.Close(context.Background())
	okClient := &stubLockClient{}
	okConsumer.Client = okClient
	h, err := NewRedisHandler(okConsumer, nil)
	if err != nil || !h.HandleTask(context.Background(), "w", `{"experiment":"experiments/55"}`).WasRunSuccessful {
		t.Fatalf("NewRedisHandler(ok) err = %v or HandleTask failed", err)
	}
	if okClient.gotTTL <= h.reconcileTimeout || okClient.gotTTL != defaultLeaseTTL {
		t.Fatalf("lease TTL = %v, want %v (> reconcileTimeout %v)", okClient.gotTTL, defaultLeaseTTL, h.reconcileTimeout)
	}
	okConsumer.Client = &stubLockClient{setErr: redis.Nil}
	hContended, err := NewRedisHandler(okConsumer, nil)
	if err != nil || !hContended.HandleTask(context.Background(), "w", `{"experiment":"experiments/55"}`).WasRunSuccessful {
		t.Fatalf("NewRedisHandler(contended) err = %v or HandleTask failed", err)
	}
}

func TestHandleTask_OutcomesAndLockAcquisition(t *testing.T) {
	acquireErr, reconcileErr := errors.New("redis connection refused"), errors.New("vizier unavailable")
	const validTick = `{"experiment":"experiments/123"}`
	const wantKey = "xmc:study-reconcile-lock:123"

	tests := []struct {
		name                            string
		data                            string
		acquireErr, recErr, releaseErr  error
		wantSuccess, wantRetry, wantRec bool
		wantErrIs                       error
		wantAcquireCalls                int
		wantKey                         string
		wantMetrics                     map[string]float64
		wantLogs                        []string
	}{
		{name: "fast reconcile", data: validTick, wantSuccess: true, wantAcquireCalls: 1, wantKey: wantKey, wantRec: true,
			wantMetrics: map[string]float64{outcomeReconciled: 1}, wantLogs: []string{"Processed study reconcile tick", "worker_id=worker-1", "xid=123"}},
		{name: "contended tick acked", data: validTick, acquireErr: redislock.ErrNotAcquired, wantSuccess: true, wantAcquireCalls: 1, wantKey: wantKey,
			wantMetrics: map[string]float64{outcomeContended: 1}, wantLogs: []string{"Skipped contended study reconcile tick", "xid=123"}},
		{name: "acquire error retried", data: validTick, acquireErr: acquireErr, wantRetry: true, wantErrIs: acquireErr, wantAcquireCalls: 1, wantKey: wantKey,
			wantMetrics: map[string]float64{outcomeRetryError: 1}, wantLogs: []string{"Failed to acquire study reconcile lock", "xid=123"}},
		{name: "reconcile error retried", data: validTick, recErr: reconcileErr, wantRetry: true, wantErrIs: reconcileErr, wantAcquireCalls: 1, wantKey: wantKey, wantRec: true,
			wantMetrics: map[string]float64{outcomeRetryError: 1}, wantLogs: []string{"Failed to process study reconcile tick", "xid=123"}},
		{name: "invalid study config dead-lettered without retry", data: validTick, recErr: fmt.Errorf("%w: SECRET_PAYLOAD", study.ErrInvalidStudyConfig), wantRetry: false, wantErrIs: study.ErrInvalidStudyConfig, wantAcquireCalls: 1, wantKey: wantKey, wantRec: true,
			wantMetrics: map[string]float64{outcomeInvalidStudy: 1}, wantLogs: []string{"Dropping invalid study config tick", "xid=123"}},
		{name: "release lost lease logs warn", data: validTick, releaseErr: redislock.ErrLeaseLost, wantSuccess: true, wantAcquireCalls: 1, wantKey: wantKey, wantRec: true,
			wantMetrics: map[string]float64{outcomeReconciled: 1}, wantLogs: []string{"Study reconcile lock lease was already lost before release"}},
		{name: "release transport error logs warn", data: validTick, releaseErr: acquireErr, wantSuccess: true, wantAcquireCalls: 1, wantKey: wantKey, wantRec: true,
			wantMetrics: map[string]float64{outcomeReconciled: 1}, wantLogs: []string{"Failed to release study reconcile lock"}},
		{name: "empty payload", data: "", wantMetrics: map[string]float64{outcomeInvalidPayload: 1}, wantLogs: []string{"Dropping invalid study reconcile tick", "payload_bytes=0"}},
		{name: "malformed json", data: "not json", wantMetrics: map[string]float64{outcomeInvalidPayload: 1}, wantLogs: []string{"Dropping invalid study reconcile tick", "payload_bytes=8"}},
		{name: "multibyte invalid xid", data: `{"experiment":"experiments/１２３"}`, wantMetrics: map[string]float64{outcomeInvalidPayload: 1}, wantLogs: []string{"Dropping invalid study reconcile tick"}},
		{name: "wrong resource", data: `{"experiment":"xids/123"}`, wantMetrics: map[string]float64{outcomeInvalidPayload: 1}, wantLogs: []string{"Dropping invalid study reconcile tick"}},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			lease := &fakeLease{releaseFn: func(context.Context) error { return tc.releaseErr }}
			locker := &fakeLocker{lease: lease, err: tc.acquireErr}
			var reconciled bool
			h, _ := NewHandler(HandlerParams{
				Locker: locker,
				Reconcile: func(_ context.Context, xid int64) (time.Duration, error) {
					reconciled = xid == 123
					return 0, tc.recErr
				},
			})

			var logs bytes.Buffer
			before := snapshotOutcomes()
			got := h.HandleTask(newLogContext(&logs), "worker-1", tc.data)

			if got.WasRunSuccessful != tc.wantSuccess || got.ShouldBeRetried != tc.wantRetry {
				t.Errorf("HandleTask() = %+v, want success=%v retry=%v", got, tc.wantSuccess, tc.wantRetry)
			}
			if tc.wantErrIs != nil && !errors.Is(got.Error, tc.wantErrIs) {
				t.Errorf("error = %v, want %v", got.Error, tc.wantErrIs)
			}
			if locker.calls != tc.wantAcquireCalls || locker.lastKey != tc.wantKey || reconciled != tc.wantRec {
				t.Errorf("calls=%d key=%q rec=%v, want %d %q %v", locker.calls, locker.lastKey, reconciled, tc.wantAcquireCalls, tc.wantKey, tc.wantRec)
			}
			if tc.wantRec && (lease.releaseCalls != 1 || !lease.releaseHasDeadline) {
				t.Errorf("releaseCalls=%d hasDeadline=%v, want 1 bounded Release", lease.releaseCalls, lease.releaseHasDeadline)
			}
			if diff := cmp.Diff(tc.wantMetrics, diffOutcomes(before)); diff != "" {
				t.Errorf("metric deltas mismatch (-want +got):\n%s", diff)
			}
			for _, wantLog := range tc.wantLogs {
				if !strings.Contains(logs.String(), wantLog) {
					t.Errorf("logs = %q, want %q", logs.String(), wantLog)
				}
			}
			if strings.Contains(logs.String(), "SECRET_PAYLOAD") {
				t.Errorf("logs leaked user payload: %q", logs.String())
			}
		})
	}
}

func TestHandleTask_DeadlineAndShutdownTransitions(t *testing.T) {
	tests := []struct {
		name             string
		reconcileTimeout time.Duration
		ignoreCancel     bool
		cancelParent     bool
		wantErrIs        error
	}{
		{name: "reconcile timeout deadline", reconcileTimeout: 15 * time.Millisecond, wantErrIs: context.DeadlineExceeded},
		{name: "reconcile timeout exact boundary when reconcile returns nil", reconcileTimeout: 15 * time.Millisecond,
			ignoreCancel: true, wantErrIs: context.DeadlineExceeded},
		{name: "parent shutdown cancels reconcile and releases on detached ctx", cancelParent: true, wantErrIs: context.Canceled},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			parentCtx, cancelParent := context.WithCancel(context.Background())
			defer cancelParent()
			started := make(chan struct{})
			if tc.cancelParent {
				go func() { <-started; cancelParent() }()
			}
			lease := &fakeLease{}
			h, _ := NewHandler(HandlerParams{
				Locker:           &fakeLocker{lease: lease},
				ReconcileTimeout: tc.reconcileTimeout,
				Reconcile: func(ctx context.Context, _ int64) (time.Duration, error) {
					close(started)
					<-ctx.Done()
					if tc.ignoreCancel {
						return 0, nil
					}
					return 0, ctx.Err()
				},
			})

			before := snapshotOutcomes()
			got := h.HandleTask(parentCtx, "worker-1", `{"experiment":"experiments/14"}`)

			if got.WasRunSuccessful || !got.ShouldBeRetried || !errors.Is(got.Error, tc.wantErrIs) {
				t.Fatalf("got = %+v, want retryable %v", got, tc.wantErrIs)
			}
			if lease.releaseCalls != 1 || lease.releaseCtxErr != nil || !lease.releaseHasDeadline {
				t.Errorf("releaseCalls=%d ctxErr=%v hasDeadline=%v", lease.releaseCalls, lease.releaseCtxErr, lease.releaseHasDeadline)
			}
			if diff := cmp.Diff(map[string]float64{outcomeRetryError: 1}, diffOutcomes(before)); diff != "" {
				t.Errorf("metric deltas mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestHandleTask_CancelledInvalidStudyRetriesWithoutLeakingPayload(t *testing.T) {
	parentCtx, cancel := context.WithCancel(context.Background())
	cancel()
	var logs bytes.Buffer
	h, _ := NewHandler(HandlerParams{
		Locker: &fakeLocker{lease: &fakeLease{}},
		Reconcile: func(context.Context, int64) (time.Duration, error) {
			return 0, fmt.Errorf("%w: SECRET_PAYLOAD", study.ErrInvalidStudyConfig)
		},
	})
	before := snapshotOutcomes()
	res := h.HandleTask(logging.WithLogger(parentCtx, slog.New(slog.NewTextHandler(&logs, nil))), "w", `{"experiment":"experiments/123"}`)
	if !res.ShouldBeRetried || res.WasRunSuccessful || !errors.Is(res.Error, study.ErrInvalidStudyConfig) {
		t.Errorf("HandleTask() = %+v, want retry=true with ErrInvalidStudyConfig", res)
	}
	if diff := cmp.Diff(map[string]float64{outcomeRetryError: 1}, diffOutcomes(before)); diff != "" {
		t.Errorf("metric deltas mismatch (-want +got):\n%s", diff)
	}
	if strings.Contains(logs.String(), "SECRET_PAYLOAD") {
		t.Errorf("logs leaked user payload on shutdown: %q", logs.String())
	}
	for _, want := range []string{"Failed to process study reconcile tick", "xid=123", context.Canceled.Error()} {
		if !strings.Contains(logs.String(), want) {
			t.Errorf("logs = %q, want %q", logs.String(), want)
		}
	}
}

func TestHandleTask_ScheduledRetryAcknowledgesInsteadOfRequeuing(t *testing.T) {
	vizierErr := errors.New("vizier unavailable")
	releaseErr := errors.New("redis release reset")
	schedErr := errors.New("redis schedule unavailable")

	tests := []struct {
		name             string
		nextTick         time.Duration
		recErr           error
		releaseErr       error
		schedErr         error
		reconcileTimeout time.Duration
		blockUntilDone   bool
		cancelParent     bool
		wantSuccess      bool
		wantRetry        bool
		wantErrs         []error
		wantDelay        time.Duration
	}{
		{
			name:        "reconcile error with scheduled tick acknowledges and counts retry_error",
			nextTick:    10 * time.Second,
			recErr:      vizierErr,
			wantSuccess: true,
			wantErrs:    []error{vizierErr},
			wantDelay:   10 * time.Second,
		},
		{
			name:             "reconcile timeout with live parent ctx acknowledges and counts retry_error",
			nextTick:         10 * time.Second,
			reconcileTimeout: 15 * time.Millisecond,
			blockUntilDone:   true,
			wantSuccess:      true,
			wantErrs:         []error{context.DeadlineExceeded},
			wantDelay:        10 * time.Second,
		},
		{
			name:        "reconcile error with lease release error and postpone acknowledges",
			nextTick:    10 * time.Second,
			recErr:      vizierErr,
			releaseErr:  releaseErr,
			wantSuccess: true,
			wantErrs:    []error{vizierErr},
			wantDelay:   releaseFailureTickDelay,
		},
		{
			name:      "reconcile error with scheduling failure requeues",
			nextTick:  10 * time.Second,
			recErr:    vizierErr,
			schedErr:  schedErr,
			wantRetry: true,
			wantErrs:  []error{vizierErr, schedErr},
		},
		{
			name:       "reconcile error with postpone failure requeues",
			nextTick:   10 * time.Second,
			recErr:     vizierErr,
			releaseErr: releaseErr,
			schedErr:   schedErr,
			wantRetry:  true,
			wantErrs:   []error{vizierErr, schedErr},
		},
		{
			name:      "reconcile success with scheduling failure requeues",
			nextTick:  10 * time.Second,
			schedErr:  schedErr,
			wantRetry: true,
			wantErrs:  []error{schedErr},
		},
		{
			name:           "parent shutdown requeues even when detached scheduling succeeds",
			nextTick:       10 * time.Second,
			blockUntilDone: true,
			cancelParent:   true,
			wantRetry:      true,
			wantErrs:       []error{context.Canceled},
			wantDelay:      10 * time.Second,
		},
		{
			name:      "reconcile error with zero nextTick requeues",
			nextTick:  0,
			recErr:    vizierErr,
			wantRetry: true,
			wantErrs:  []error{vizierErr},
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			parentCtx, cancelParent := context.WithCancel(context.Background())
			defer cancelParent()
			started := make(chan struct{})
			if tc.cancelParent {
				go func() { <-started; cancelParent() }()
			}
			sched := redisclient.NewFakeClient()
			sched.AddDelayedMessageError = tc.schedErr
			lease := &fakeLease{releaseFn: func(context.Context) error { return tc.releaseErr }}
			h, err := NewHandler(HandlerParams{
				Locker:           &fakeLocker{lease: lease},
				Scheduler:        sched,
				ReconcileTimeout: tc.reconcileTimeout,
				Reconcile: func(ctx context.Context, _ int64) (time.Duration, error) {
					if tc.blockUntilDone {
						close(started)
						<-ctx.Done()
						return tc.nextTick, ctx.Err()
					}
					return tc.nextTick, tc.recErr
				},
			})
			if err != nil {
				t.Fatalf("NewHandler() error = %v", err)
			}

			var logs bytes.Buffer
			before := snapshotOutcomes()
			got := h.HandleTask(logging.WithLogger(parentCtx, slog.New(slog.NewTextHandler(&logs, nil))), "worker-1", `{"experiment":"experiments/123"}`)

			if got.WasRunSuccessful != tc.wantSuccess || got.ShouldBeRetried != tc.wantRetry {
				t.Errorf("HandleTask() = %+v, want success=%v retry=%v", got, tc.wantSuccess, tc.wantRetry)
			}
			for _, wantErr := range tc.wantErrs {
				if !errors.Is(got.Error, wantErr) {
					t.Errorf("HandleTask() error = %v, want errors.Is(%v)", got.Error, wantErr)
				}
			}
			if diff := cmp.Diff(map[string]float64{outcomeRetryError: 1}, diffOutcomes(before)); diff != "" {
				t.Errorf("metric deltas mismatch (-want +got):\n%s", diff)
			}
			if !strings.Contains(logs.String(), "Failed to process study reconcile tick") {
				t.Errorf("logs = %q, want warning about failed reconcile tick", logs.String())
			}
			if tc.wantDelay > 0 {
				if stored, ok := sched.DelayedMessages["123"]; !ok || stored.Delay != tc.wantDelay {
					t.Errorf("DelayedMessages[123] = (%+v, ok=%v), want delay %v", stored, ok, tc.wantDelay)
				}
			}
		})
	}
}

type fakeWaitingClearer struct {
	mu      sync.Mutex
	cleared []string
	err     error
}

func (f *fakeWaitingClearer) ClearWaiting(_ context.Context, dedupKey string) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.cleared = append(f.cleared, dedupKey)
	return f.err
}

func TestHandleTask_WaitingMarkerClearing(t *testing.T) {
	tests := []struct {
		name        string
		lockErr     error
		clearErr    error
		wantSuccess bool
		wantRetry   bool
		wantCleared []string
		wantWarnLog string
	}{
		{name: "clears on lock acquire", wantSuccess: true, wantCleared: []string{"123"}},
		{name: "clears on contended tick", lockErr: redislock.ErrNotAcquired, wantSuccess: true, wantCleared: []string{"123"}},
		{name: "preserves on transient lock error", lockErr: errors.New("redis refused"), wantRetry: true},
		{name: "clear error warns without failing", clearErr: errors.New("del timeout"), wantSuccess: true, wantCleared: []string{"123"}, wantWarnLog: "Failed to clear study reconcile waiting marker"},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			clearer := &fakeWaitingClearer{err: tc.clearErr}
			h, err := NewHandler(HandlerParams{
				Locker:         &fakeLocker{lease: &fakeLease{}, err: tc.lockErr},
				WaitingClearer: clearer,
				Reconcile:      func(context.Context, int64) (time.Duration, error) { return 0, nil },
			})
			if err != nil {
				t.Fatalf("NewHandler() error = %v", err)
			}
			var logs bytes.Buffer
			got := h.HandleTask(newLogContext(&logs), "worker-1", `{"experiment":"experiments/123"}`)
			if got.WasRunSuccessful != tc.wantSuccess || got.ShouldBeRetried != tc.wantRetry {
				t.Errorf("HandleTask() = %+v, want success=%v retry=%v", got, tc.wantSuccess, tc.wantRetry)
			}
			if diff := cmp.Diff(tc.wantCleared, clearer.cleared); diff != "" {
				t.Errorf("cleared waiting keys mismatch (-want +got):\n%s", diff)
			}
			if tc.wantWarnLog != "" && !strings.Contains(logs.String(), tc.wantWarnLog) {
				t.Errorf("logs = %q, want substring %q", logs.String(), tc.wantWarnLog)
			}
		})
	}
}
