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

package actuationsweep

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"

	lropb "cloud.google.com/go/longrunning/autogen/longrunningpb"
	"github.com/google/go-cmp/cmp"
	"github.com/prometheus/client_golang/prometheus/testutil"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/anypb"
	"google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	actuatortaskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
)

type wuKey struct{ xid, wid int64 }

type memStore struct {
	mu          sync.Mutex
	paused      bool
	pauseErr    error
	listErr     error
	listCalls   int
	exps        map[int64]*essmsgpb.Experiment
	wus         map[wuKey]*essmsgpb.WorkUnit
	ops         map[wuKey][]storage.WorkUnitOperationRecord
	pages       map[string]memPage
	onBeforeTx  func(xid, wid int64)
	nextOpSeq   int
	touchCalls  int
	insertCalls int
}

type memPage struct {
	items []storage.StaleInitializingWorkUnit
	next  string
}

func newMemStore() *memStore {
	return &memStore{
		exps:  map[int64]*essmsgpb.Experiment{},
		wus:   map[wuKey]*essmsgpb.WorkUnit{},
		ops:   map[wuKey][]storage.WorkUnitOperationRecord{},
		pages: map[string]memPage{},
	}
}

func (m *memStore) PauseState() storage.PauseStateRepository { return m }

func (m *memStore) Get(_ context.Context) (*storage.PauseSchedulingState, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.pauseErr != nil {
		return nil, m.pauseErr
	}
	return &storage.PauseSchedulingState{SchedulingPaused: m.paused}, nil
}

func (m *memStore) FetchExperiment(_ context.Context, xid int64) (*essmsgpb.Experiment, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	exp, ok := m.exps[xid]
	if !ok {
		return nil, grpcerr.ErrNotFound
	}
	return proto.Clone(exp).(*essmsgpb.Experiment), nil
}

func (m *memStore) ListStaleInitializingWorkUnits(_ context.Context, cutoff time.Time, _ int, pageToken string) ([]storage.StaleInitializingWorkUnit, string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.listCalls++
	if m.listErr != nil {
		return nil, "", m.listErr
	}
	if p, ok := m.pages[pageToken]; ok {
		return p.items, p.next, nil
	}
	var out []storage.StaleInitializingWorkUnit
	for k, wu := range m.wus {
		exec := wu.GetCurrentWorkUnitExecution()
		if exec.GetStatus().GetState() == essmsgpb.WorkUnitStatus_INITIALIZING && exec.GetCreateTime().AsTime().Before(cutoff) {
			out = append(out, storage.StaleInitializingWorkUnit{
				XID: k.xid, WID: k.wid, ExecutionID: 1, ExecutionCreateTime: exec.GetCreateTime().AsTime().UTC(),
			})
		}
	}
	return out, "", nil
}

func (m *memStore) RunInTransaction(ctx context.Context, fn func(ctx context.Context, tx *storage.Transaction) error) error {
	m.mu.Lock()
	hook := m.onBeforeTx
	m.mu.Unlock()
	if hook != nil {
		hook(0, 0)
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	return fn(ctx, &storage.Transaction{WorkUnits: &memWorkUnitTx{m: m}, Operations: &memOpTx{m: m}})
}

func (m *memStore) RunInSerializableTransaction(ctx context.Context, fn func(ctx context.Context, tx *storage.Transaction) error) (time.Time, error) {
	return time.Now().UTC(), m.RunInTransaction(ctx, fn)
}

type memWorkUnitTx struct {
	storage.WorkUnitTxRepository
	m *memStore
}

func (r *memWorkUnitTx) FetchWorkUnit(_ context.Context, xid, wid int64) (*essmsgpb.WorkUnit, error) {
	wu, ok := r.m.wus[wuKey{xid, wid}]
	if !ok {
		return nil, grpcerr.ErrNotFound
	}
	return proto.Clone(wu).(*essmsgpb.WorkUnit), nil
}

type memOpTx struct {
	storage.OperationTxRepository
	m *memStore
}

func (r *memOpTx) ListWorkUnitOperations(_ context.Context, xid, wid int64) ([]storage.WorkUnitOperationRecord, error) {
	src := r.m.ops[wuKey{xid, wid}]
	out := make([]storage.WorkUnitOperationRecord, len(src))
	for i, rec := range src {
		out[i] = storage.WorkUnitOperationRecord{
			Operation:  proto.Clone(rec.Operation).(*lropb.Operation),
			CreateTime: rec.CreateTime,
			UpdateTime: rec.UpdateTime,
		}
	}
	return out, nil
}

func (r *memOpTx) TouchWorkUnitOperation(_ context.Context, xid, wid int64, oid string, updateTime time.Time) error {
	k := wuKey{xid, wid}
	name := fmt.Sprintf("experiments/%d/workUnits/%d/operations/%s", xid, wid, oid)
	for i := range r.m.ops[k] {
		if r.m.ops[k][i].Operation.GetName() == name {
			if r.m.ops[k][i].Operation.GetDone() {
				return grpcerr.ErrNotFound
			}
			r.m.ops[k][i].UpdateTime = updateTime.UTC()
			r.m.touchCalls++
			return nil
		}
	}
	return grpcerr.ErrNotFound
}

func (r *memOpTx) AddWorkUnitOperation(_ context.Context, xid, wid int64, meta *essmsgpb.OperationMetadata) (*lropb.Operation, error) {
	r.m.nextOpSeq++
	anyMeta, err := anypb.New(meta)
	if err != nil {
		return nil, err
	}
	op := &lropb.Operation{
		Name:     fmt.Sprintf("experiments/%d/workUnits/%d/operations/op-%d", xid, wid, r.m.nextOpSeq),
		Metadata: anyMeta,
	}
	now := time.Now().UTC()
	r.m.ops[wuKey{xid, wid}] = append(r.m.ops[wuKey{xid, wid}], storage.WorkUnitOperationRecord{
		Operation: op, CreateTime: now, UpdateTime: now,
	})
	r.m.insertCalls++
	return proto.Clone(op).(*lropb.Operation), nil
}

type enqueuedTask struct {
	target   string
	opName   string
	author   string
	priority essmsgpb.Priority
}

type fakeTaskQueue struct {
	mu         sync.Mutex
	backlog    int64
	backlogErr error
	enqueueErr error
	tasks      []enqueuedTask
}

func (q *fakeTaskQueue) CalculateBacklogLength(_ context.Context, _ string, _ int) (int64, error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	return q.backlog, q.backlogErr
}

func (q *fakeTaskQueue) EnqueueWorkUnitTask(_ context.Context, target string, _ *essmsgpb.WorkUnit, action *actuatortaskpb.Action, operationName string) error {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.enqueueErr != nil {
		return q.enqueueErr
	}
	q.tasks = append(q.tasks, enqueuedTask{
		target:   target,
		opName:   operationName,
		author:   action.GetCreate().GetAuthor(),
		priority: action.GetCreate().GetExperimentPriority(),
	})
	return nil
}

func makeWU(xid, wid int64, state essmsgpb.WorkUnitStatus_WorkUnitState, createTime time.Time) *essmsgpb.WorkUnit {
	return &essmsgpb.WorkUnit{
		Name: fmt.Sprintf("experiments/%d/workUnits/%d", xid, wid),
		CurrentWorkUnitExecution: &essmsgpb.WorkUnitExecution{
			Name:       fmt.Sprintf("experiments/%d/workUnits/%d/executions/1", xid, wid),
			CreateTime: timestamppb.New(createTime),
			Status:     &essmsgpb.WorkUnitStatus{State: state},
		},
	}
}

func makeCreateOp(t *testing.T, xid, wid int64, oid, requester string, done bool, ts time.Time) storage.WorkUnitOperationRecord {
	t.Helper()
	anyMeta, err := anypb.New(&essmsgpb.OperationMetadata{
		Target:            fmt.Sprintf("experiments/%d/workUnits/%d", xid, wid),
		ActionType:        essmsgpb.OperationMetadata_CREATE,
		OriginalRequester: requester,
	})
	if err != nil {
		t.Fatalf("anypb.New failed: %v", err)
	}
	return storage.WorkUnitOperationRecord{
		Operation: &lropb.Operation{
			Name:     fmt.Sprintf("experiments/%d/workUnits/%d/operations/%s", xid, wid, oid),
			Done:     done,
			Metadata: anyMeta,
		},
		CreateTime: ts,
		UpdateTime: ts,
	}
}

func newTestSweeper(t *testing.T, store Store, tq TaskQueue, nowFn func() time.Time) *Sweeper {
	t.Helper()
	cfg, err := normalizeParams(Params{Store: store, TaskQueue: tq, Now: nowFn})
	if err != nil {
		t.Fatalf("normalizeParams() error = %v", err)
	}
	return &Sweeper{cfg: cfg}
}

func TestNormalizeParamsAndLifecycle(t *testing.T) {
	if _, err := Start(context.Background(), Params{}); err == nil {
		t.Error("Start(empty) succeeded, want error")
	}
	if _, err := Start(context.Background(), Params{Store: newMemStore()}); err == nil {
		t.Error("Start(nil TaskQueue) succeeded, want error")
	}
	if _, err := normalizeParams(Params{Store: newMemStore(), TaskQueue: &fakeTaskQueue{}, InitialBackoff: time.Hour, MaxBackoff: time.Minute}); err == nil {
		t.Error("normalizeParams(max < initial) succeeded, want error")
	}
	if _, err := normalizeParams(Params{Store: newMemStore(), TaskQueue: &fakeTaskQueue{}, PageSize: -1}); err == nil {
		t.Error("normalizeParams(negative pageSize) succeeded, want error")
	}
	var nilSweeper *Sweeper
	if err := nilSweeper.Close(); err != nil {
		t.Errorf("nil Close() = %v", err)
	}
	s, err := Start(context.Background(), Params{Store: newMemStore(), TaskQueue: &fakeTaskQueue{}, Interval: 10 * time.Millisecond})
	if err != nil {
		t.Fatalf("Start() error = %v", err)
	}
	if err := s.Close(); err != nil {
		t.Errorf("Close() = %v", err)
	}
}

func TestCrashWindows_StandardAndStudy(t *testing.T) {
	baseNow := time.Now().UTC().Truncate(time.Second)
	oldTS := baseNow.Add(-15 * time.Minute)
	cases := []struct {
		name        string
		expType     essmsgpb.Experiment_ExperimentType
		priority    essmsgpb.Priority
		creator     string
		existingOp  *storage.WorkUnitOperationRecord
		wantAuthor  string
		wantTouched int
		wantInsert  int
		wantOpName  string
	}{
		{
			name:       "crash window 1: no operation (STANDARD, creator fallback)",
			expType:    essmsgpb.Experiment_STANDARD,
			priority:   essmsgpb.Priority_HIGH,
			creator:    "alice@example.com",
			wantAuthor: "alice@example.com",
			wantInsert: 1,
			wantOpName: "experiments/10/workUnits/1/operations/op-1",
		},
		{
			name:        "crash window 2: pending operation, no task (STUDY, preserves original requester)",
			expType:     essmsgpb.Experiment_STUDY,
			priority:    essmsgpb.Priority_NORMAL,
			creator:     "alice@example.com",
			existingOp:  ptr(makeCreateOp(t, 10, 1, "orig-op", "study-controller@svc", false, oldTS)),
			wantAuthor:  "study-controller@svc",
			wantTouched: 1,
			wantOpName:  "experiments/10/workUnits/1/operations/orig-op",
		},
		{
			name:       "crash window 3: partial enqueue with done operation (never overwrites done op)",
			expType:    essmsgpb.Experiment_STUDY,
			priority:   essmsgpb.Priority_LOW,
			creator:    "alice@example.com",
			existingOp: ptr(makeCreateOp(t, 10, 1, "done-op", "study-controller@svc", true, oldTS)),
			wantAuthor: "study-controller@svc",
			wantInsert: 1,
			wantOpName: "experiments/10/workUnits/1/operations/op-1",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			st := newMemStore()
			st.exps[10] = &essmsgpb.Experiment{Name: "experiments/10", Creator: tc.creator, Priority: tc.priority, ExperimentType: tc.expType}
			st.wus[wuKey{10, 1}] = makeWU(10, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
			if tc.existingOp != nil {
				st.ops[wuKey{10, 1}] = []storage.WorkUnitOperationRecord{*tc.existingOp}
			}
			q := &fakeTaskQueue{}
			beforeReplayed := testutil.ToFloat64(workUnitsTotal.WithLabelValues(outcomeReplayed))
			s := newTestSweeper(t, st, q, func() time.Time { return baseNow })
			if err := s.sweepOnce(context.Background()); err != nil {
				t.Fatalf("sweepOnce() error = %v", err)
			}
			want := []enqueuedTask{{target: "experiments/10/workUnits/1/executions/1", opName: tc.wantOpName, author: tc.wantAuthor, priority: tc.priority}}
			if diff := cmp.Diff(want, q.tasks, cmp.AllowUnexported(enqueuedTask{})); diff != "" {
				t.Errorf("enqueued tasks mismatch (-want +got):\n%s", diff)
			}
			if st.touchCalls != tc.wantTouched || st.insertCalls != tc.wantInsert {
				t.Errorf("touchCalls=%d insertCalls=%d, want %d %d", st.touchCalls, st.insertCalls, tc.wantTouched, tc.wantInsert)
			}
			if tc.existingOp != nil && tc.existingOp.Operation.GetDone() && !st.ops[wuKey{10, 1}][0].Operation.GetDone() {
				t.Error("completed operation was overwritten")
			}
			if got := testutil.ToFloat64(workUnitsTotal.WithLabelValues(outcomeReplayed)); got != beforeReplayed+1 {
				t.Errorf("replayed counter = %v, want %v", got, beforeReplayed+1)
			}
		})
	}
}

func TestExactCutoffAndExponentialBackoffWithCap(t *testing.T) {
	t0 := time.Date(2026, 5, 1, 12, 0, 0, 0, time.UTC)
	now := t0.Add(10 * time.Minute)
	st := newMemStore()
	st.exps[20] = &essmsgpb.Experiment{Name: "experiments/20", Creator: "u@example.com", Priority: essmsgpb.Priority_NORMAL}
	st.wus[wuKey{20, 1}] = makeWU(20, 1, essmsgpb.WorkUnitStatus_INITIALIZING, t0)
	st.ops[wuKey{20, 1}] = []storage.WorkUnitOperationRecord{makeCreateOp(t, 20, 1, "op-a", "u@example.com", false, t0)}
	q := &fakeTaskQueue{}
	s := newTestSweeper(t, st, q, func() time.Time { return now })

	if err := s.sweepOnce(context.Background()); err != nil {
		t.Fatalf("sweepOnce(exact cutoff) error = %v", err)
	}
	if len(q.tasks) != 0 {
		t.Fatalf("exact cutoff replayed %d tasks, want 0", len(q.tasks))
	}

	steps := []struct {
		at        time.Duration
		wantCount int
	}{
		{10*time.Minute + time.Second, 1},
		{19 * time.Minute, 1},
		{20*time.Minute + 2*time.Second, 2},
		{39 * time.Minute, 2},
		{40*time.Minute + 4*time.Second, 3},
		{80*time.Minute + 8*time.Second, 4},
		{139 * time.Minute, 4},
		{140*time.Minute + 8*time.Second, 5},
	}
	for _, step := range steps {
		now = t0.Add(step.at)
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce(+%v) error = %v", step.at, err)
		}
		if len(q.tasks) != step.wantCount {
			t.Fatalf("at +%v: replayed %d tasks, want %d", step.at, len(q.tasks), step.wantCount)
		}
	}
}

func TestRaces_TwoSweepers_LateOriginal_AndStop(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	oldTS := now.Add(-15 * time.Minute)

	t.Run("two sweepers racing", func(t *testing.T) {
		st := newMemStore()
		st.exps[30] = &essmsgpb.Experiment{Name: "experiments/30", Creator: "u@example.com"}
		st.wus[wuKey{30, 1}] = makeWU(30, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		st.ops[wuKey{30, 1}] = []storage.WorkUnitOperationRecord{makeCreateOp(t, 30, 1, "op-r", "u@example.com", false, oldTS)}
		q := &fakeTaskQueue{}
		s1 := newTestSweeper(t, st, q, func() time.Time { return now })
		s2 := newTestSweeper(t, st, q, func() time.Time { return now })
		var wg sync.WaitGroup
		wg.Add(2)
		go func() { defer wg.Done(); _ = s1.sweepOnce(context.Background()) }()
		go func() { defer wg.Done(); _ = s2.sweepOnce(context.Background()) }()
		wg.Wait()
		if len(q.tasks) != 1 {
			t.Errorf("two racing sweepers enqueued %d tasks, want 1", len(q.tasks))
		}
	})

	t.Run("stop racing claim", func(t *testing.T) {
		st := newMemStore()
		st.exps[31] = &essmsgpb.Experiment{Name: "experiments/31", Creator: "u@example.com"}
		st.wus[wuKey{31, 1}] = makeWU(31, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		st.ops[wuKey{31, 1}] = []storage.WorkUnitOperationRecord{makeCreateOp(t, 31, 1, "op-s", "u@example.com", false, oldTS)}
		st.onBeforeTx = func(_, _ int64) {
			st.mu.Lock()
			st.wus[wuKey{31, 1}].CurrentWorkUnitExecution.Status.State = essmsgpb.WorkUnitStatus_STOPPING
			st.mu.Unlock()
		}
		q := &fakeTaskQueue{}
		beforeSkipped := testutil.ToFloat64(workUnitsTotal.WithLabelValues(outcomeSkipped))
		s := newTestSweeper(t, st, q, func() time.Time { return now })
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce() error = %v", err)
		}
		if len(q.tasks) != 0 || st.touchCalls != 0 || st.insertCalls != 0 {
			t.Errorf("stop race mutated/enqueued: tasks=%d touch=%d insert=%d, want 0", len(q.tasks), st.touchCalls, st.insertCalls)
		}
		if got := testutil.ToFloat64(workUnitsTotal.WithLabelValues(outcomeSkipped)); got != beforeSkipped+1 {
			t.Errorf("skipped counter = %v, want %v", got, beforeSkipped+1)
		}
	})

	t.Run("replay plus late original advancing state", func(t *testing.T) {
		st := newMemStore()
		st.exps[32] = &essmsgpb.Experiment{Name: "experiments/32", Creator: "u@example.com"}
		st.wus[wuKey{32, 1}] = makeWU(32, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		st.ops[wuKey{32, 1}] = []storage.WorkUnitOperationRecord{makeCreateOp(t, 32, 1, "op-l", "u@example.com", false, oldTS)}
		q := &fakeTaskQueue{}
		s := newTestSweeper(t, st, q, func() time.Time { return now })
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("first sweepOnce() error = %v", err)
		}
		st.wus[wuKey{32, 1}].CurrentWorkUnitExecution.Status.State = essmsgpb.WorkUnitStatus_SCHEDULING
		st.ops[wuKey{32, 1}][0].Operation.Done = true
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("second sweepOnce() error = %v", err)
		}
		if len(q.tasks) != 1 {
			t.Errorf("enqueued tasks = %d, want 1", len(q.tasks))
		}
	})
}

func TestPauseBacklogThrottleMultiPageAndErrors(t *testing.T) {
	now := time.Now().UTC().Truncate(time.Second)
	oldTS := now.Add(-15 * time.Minute)

	t.Run("paused scheduling skips sweep", func(t *testing.T) {
		st := newMemStore()
		st.paused = true
		st.exps[40] = &essmsgpb.Experiment{Name: "experiments/40", Creator: "u@example.com"}
		st.wus[wuKey{40, 1}] = makeWU(40, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		q := &fakeTaskQueue{}
		s := newTestSweeper(t, st, q, func() time.Time { return now })
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce(paused) error = %v", err)
		}
		if st.listCalls != 0 || len(q.tasks) != 0 {
			t.Errorf("paused sweep called list=%d enqueued=%d, want 0", st.listCalls, len(q.tasks))
		}
	})

	t.Run("backlog throttle defers at threshold but still replays below threshold", func(t *testing.T) {
		st := newMemStore()
		st.exps[41] = &essmsgpb.Experiment{Name: "experiments/41", Creator: "u@example.com"}
		st.wus[wuKey{41, 1}] = makeWU(41, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		q := &fakeTaskQueue{backlog: DefaultMaxBacklogThreshold}
		s := newTestSweeper(t, st, q, func() time.Time { return now })
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce(high backlog) error = %v", err)
		}
		if st.listCalls != 0 || len(q.tasks) != 0 {
			t.Fatalf("high backlog called list=%d enqueued=%d, want 0", st.listCalls, len(q.tasks))
		}
		q.backlog = 10
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce(low backlog) error = %v", err)
		}
		if len(q.tasks) != 1 {
			t.Errorf("low backlog enqueued %d tasks, want 1", len(q.tasks))
		}
	})

	t.Run("multi-page results and enqueue error counter", func(t *testing.T) {
		st := newMemStore()
		st.exps[42] = &essmsgpb.Experiment{Name: "experiments/42", Creator: "u@example.com"}
		st.wus[wuKey{42, 1}] = makeWU(42, 1, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		st.wus[wuKey{42, 2}] = makeWU(42, 2, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		st.pages[""] = memPage{items: []storage.StaleInitializingWorkUnit{{XID: 42, WID: 1, ExecutionID: 1, ExecutionCreateTime: oldTS}}, next: "p2"}
		st.pages["p2"] = memPage{items: []storage.StaleInitializingWorkUnit{{XID: 42, WID: 2, ExecutionID: 1, ExecutionCreateTime: oldTS}}}
		q := &fakeTaskQueue{}
		s := newTestSweeper(t, st, q, func() time.Time { return now })
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce(multi-page) error = %v", err)
		}
		if st.listCalls != 2 || len(q.tasks) != 2 {
			t.Errorf("multi-page listCalls=%d tasks=%d, want 2, 2", st.listCalls, len(q.tasks))
		}

		st.wus[wuKey{42, 3}] = makeWU(42, 3, essmsgpb.WorkUnitStatus_INITIALIZING, oldTS)
		st.pages = map[string]memPage{}
		q.enqueueErr = errors.New("redis down")
		beforeErr := testutil.ToFloat64(workUnitsTotal.WithLabelValues(outcomeError))
		if err := s.sweepOnce(context.Background()); err != nil {
			t.Fatalf("sweepOnce(enqueueErr) error = %v", err)
		}
		if got := testutil.ToFloat64(workUnitsTotal.WithLabelValues(outcomeError)); got != beforeErr+1 {
			t.Errorf("error counter = %v, want %v", got, beforeErr+1)
		}
	})
}

func ptr[T any](v T) *T { return &v }
