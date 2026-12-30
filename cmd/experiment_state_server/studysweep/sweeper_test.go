// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package studysweep

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"github.com/redis/go-redis/v9"
	"google.golang.org/protobuf/encoding/protojson"
	taskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/task_queue_redis/redisclient"
)

type fakeStore struct {
	mu      sync.Mutex
	pages   [][]int64
	err     error
	cutoffs []time.Time
	calls   int
}

func (f *fakeStore) ListStaleStudies(_ context.Context, cutoff time.Time, _ int, pageToken string) ([]int64, string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.calls++
	f.cutoffs = append(f.cutoffs, cutoff)
	if f.err != nil {
		return nil, "", f.err
	}
	idx := 0
	if pageToken != "" {
		for i := range f.pages {
			if pageToken == pageTokenFor(i) {
				idx = i
				break
			}
		}
	}
	if idx >= len(f.pages) {
		return nil, "", nil
	}
	var next string
	if idx+1 < len(f.pages) {
		next = pageTokenFor(idx + 1)
	}
	return f.pages[idx], next, nil
}

func pageTokenFor(i int) string {
	return string(rune('a' + i))
}

type fakeEnqueuer struct {
	mu       sync.Mutex
	enqueued []enqueuedTick
	statuses map[string]redisclient.DelayedEnqueueStatus
	errs     map[string]error
	lockKeys []string
}

type enqueuedTick struct {
	experiment string
	delay      time.Duration
	dedupKey   string
	lockKey    string
}

func (f *fakeEnqueuer) AddDelayedMessageIfIdle(_ context.Context, data string, delay time.Duration, dedupKey, lockKey string) (redisclient.DelayedEnqueueStatus, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.lockKeys = append(f.lockKeys, lockKey)
	if err := f.errs[dedupKey]; err != nil {
		return "", err
	}
	if status, ok := f.statuses[dedupKey]; ok {
		return status, nil
	}
	var payload taskpb.StudyReconcilePayload
	if err := protojson.Unmarshal([]byte(data), &payload); err != nil {
		return "", err
	}
	f.enqueued = append(f.enqueued, enqueuedTick{
		experiment: payload.GetExperiment(),
		delay:      delay,
		dedupKey:   dedupKey,
		lockKey:    lockKey,
	})
	return redisclient.DelayedEnqueueEnqueued, nil
}

func TestStartValidation(t *testing.T) {
	store := &fakeStore{}
	enq := &fakeEnqueuer{}

	tests := []struct {
		name   string
		params Params
	}{
		{name: "nil_store", params: Params{Enqueuer: enq}},
		{name: "nil_enqueuer", params: Params{Store: store}},
		{name: "negative_interval", params: Params{Store: store, Enqueuer: enq, Interval: -time.Second}},
		{name: "negative_threshold", params: Params{Store: store, Enqueuer: enq, StaleThreshold: -time.Second}},
		{name: "negative_batch_timeout", params: Params{Store: store, Enqueuer: enq, BatchTimeout: -time.Second}},
		{name: "negative_page_size", params: Params{Store: store, Enqueuer: enq, PageSize: -1}},
		{name: "negative_max_batches", params: Params{Store: store, Enqueuer: enq, MaxBatchesPerSweep: -1}},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := Start(context.Background(), tc.params); err == nil {
				t.Errorf("Start(%s) = nil error, want validation error", tc.name)
			}
		})
	}
}

func TestStartFromRedisPublisher_NilAndInvalidClient(t *testing.T) {
	s, err := StartFromRedisPublisher(context.Background(), &fakeStore{}, nil)
	if err != nil {
		t.Fatalf("StartFromRedisPublisher(nil) error = %v, want nil", err)
	}
	if s != nil {
		t.Fatalf("StartFromRedisPublisher(nil) = %v, want nil", s)
	}
	if err := s.Close(); err != nil {
		t.Errorf("nil.Close() error = %v, want nil", err)
	}

	if _, err := StartFromRedisPublisher(context.Background(), &fakeStore{}, &redisclient.PublisherClient{}); err == nil {
		t.Errorf("StartFromRedisPublisher(empty publisher) = nil error, want error")
	}
	var typedNil *redis.Client
	if !isNilScripter(typedNil) {
		t.Errorf("isNilScripter(typedNil) = false, want true")
	}
}

func TestSweepOnce_OutcomesAndMetrics(t *testing.T) {
	now := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	store := &fakeStore{
		pages: [][]int64{
			{10, 20, 30},
			{40, 50, 60},
		},
	}
	enq := &fakeEnqueuer{
		statuses: map[string]redisclient.DelayedEnqueueStatus{
			"20": redisclient.DelayedEnqueueLocked,
			"30": redisclient.DelayedEnqueueAlreadyDelayed,
			"40": redisclient.DelayedEnqueueAlreadyWaiting,
			"60": redisclient.DelayedEnqueueStatus("unexpected"),
		},
		errs: map[string]error{
			"50": errors.New("redis script error"),
		},
	}

	cfg, err := normalizeParams(Params{
		Store:    store,
		Enqueuer: enq,
		Now:      func() time.Time { return now },
	})
	if err != nil {
		t.Fatalf("normalizeParams() failed: %v", err)
	}
	s := &Sweeper{cfg: cfg}

	beforeOK := testutil.ToFloat64(sweepsTotal.WithLabelValues(sweepStatusOK))
	beforeEnq := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued))
	beforeDedup := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeDeduplicated))
	beforeWaiting := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeWaiting))
	beforeLocked := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeLocked))
	beforeErr := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeError))

	if err := s.sweepOnce(context.Background()); err != nil {
		t.Fatalf("sweepOnce() failed: %v", err)
	}

	if DefaultStaleThreshold != 2*time.Minute {
		t.Fatalf("DefaultStaleThreshold = %v, want 2m", DefaultStaleThreshold)
	}
	wantCutoff := now.Add(-2 * time.Minute)
	if len(store.cutoffs) != 2 || !store.cutoffs[0].Equal(wantCutoff) || !store.cutoffs[1].Equal(wantCutoff) {
		t.Errorf("store cutoffs = %v, want two calls at %v", store.cutoffs, wantCutoff)
	}
	wantEnqueued := []enqueuedTick{{
		experiment: "experiments/10",
		delay:      0,
		dedupKey:   "10",
		lockKey:    constants.StudyReconcileLockKeyPrefix + "10",
	}}
	if diff := cmp.Diff(wantEnqueued, enq.enqueued, cmp.AllowUnexported(enqueuedTick{})); diff != "" {
		t.Errorf("enqueued mismatch (-want +got):\n%s", diff)
	}

	if got := testutil.ToFloat64(sweepsTotal.WithLabelValues(sweepStatusOK)) - beforeOK; got != 1 {
		t.Errorf("sweeps_total{ok} delta = %v, want 1", got)
	}
	if got := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeEnqueued)) - beforeEnq; got != 1 {
		t.Errorf("studies_total{enqueued} delta = %v, want 1", got)
	}
	if got := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeDeduplicated)) - beforeDedup; got != 1 {
		t.Errorf("studies_total{deduplicated} delta = %v, want 1", got)
	}
	if got := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeWaiting)) - beforeWaiting; got != 1 {
		t.Errorf("studies_total{waiting} delta = %v, want 1", got)
	}
	if got := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeLocked)) - beforeLocked; got != 1 {
		t.Errorf("studies_total{locked} delta = %v, want 1", got)
	}
	if got := testutil.ToFloat64(studiesTotal.WithLabelValues(outcomeError)) - beforeErr; got != 2 {
		t.Errorf("studies_total{error} delta = %v, want 2", got)
	}
}

func TestSweepOnce_StoreErrorAndBatchLimit(t *testing.T) {
	t.Run("store_error_increments_error_sweep_metric", func(t *testing.T) {
		store := &fakeStore{err: errors.New("db unavailable")}
		cfg, err := normalizeParams(Params{
			Store:    store,
			Enqueuer: &fakeEnqueuer{},
		})
		if err != nil {
			t.Fatalf("normalizeParams() failed: %v", err)
		}
		s := &Sweeper{cfg: cfg}
		beforeErr := testutil.ToFloat64(sweepsTotal.WithLabelValues(sweepStatusError))
		if err := s.sweepOnce(context.Background()); err == nil {
			t.Fatalf("sweepOnce() = nil, want error")
		}
		if got := testutil.ToFloat64(sweepsTotal.WithLabelValues(sweepStatusError)) - beforeErr; got != 1 {
			t.Errorf("sweeps_total{error} delta = %v, want 1", got)
		}
	})

	t.Run("max_batches_per_sweep_caps_pagination", func(t *testing.T) {
		store := &fakeStore{pages: [][]int64{{1}, {2}, {3}}}
		enq := &fakeEnqueuer{}
		cfg, err := normalizeParams(Params{
			Store:              store,
			Enqueuer:           enq,
			MaxBatchesPerSweep: 2,
		})
		if err != nil {
			t.Fatalf("normalizeParams() failed: %v", err)
		}
		s := &Sweeper{cfg: cfg}
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce() failed: %v", err)
		}
		if store.calls != 2 {
			t.Errorf("store.calls = %d, want 2", store.calls)
		}
		if len(enq.enqueued) != 2 {
			t.Errorf("enqueued len = %d, want 2", len(enq.enqueued))
		}
	})
}

func TestStartAndClose_Lifecycle(t *testing.T) {
	var calls atomic.Int32
	swept := make(chan struct{}, 4)
	store := &countingStore{
		onList: func() {
			if calls.Add(1) <= 2 {
				swept <- struct{}{}
			}
		},
	}

	s, err := Start(context.Background(), Params{
		Store:    store,
		Enqueuer: &fakeEnqueuer{},
		Interval: 20 * time.Millisecond,
	})
	if err != nil {
		t.Fatalf("Start() failed: %v", err)
	}

	for range 2 {
		select {
		case <-swept:
		case <-time.After(2 * time.Second):
			t.Fatal("timed out waiting for periodic sweeps")
		}
	}

	if err := s.Close(); err != nil {
		t.Errorf("Close() first call error = %v, want nil", err)
	}
	if err := s.Close(); err != nil {
		t.Errorf("Close() second call error = %v, want nil", err)
	}
}

type countingStore struct {
	onList func()
}

func (c *countingStore) ListStaleStudies(_ context.Context, _ time.Time, _ int, _ string) ([]int64, string, error) {
	if c.onList != nil {
		c.onList()
	}
	return nil, "", nil
}
