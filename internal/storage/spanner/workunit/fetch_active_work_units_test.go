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

package workunit_test

import (
	"context"
	"encoding/base64"
	"errors"
	"slices"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/spanner"
)

func TestFetchActiveWorkUnitsByQueues_Uninitialized(t *testing.T) {
	canceledCtx, cancel := context.WithCancel(context.Background())
	cancel()

	t.Run("canceled context error", func(t *testing.T) {
		repo := &spanner.Storage{}
		_, err := repo.FetchActiveWorkUnitsByQueues(canceledCtx, []string{"gpu-queue"}, 10, "", storage.ActiveWorkUnitQuery{})
		if err == nil {
			t.Fatalf("FetchActiveWorkUnitsByQueues() expected error for canceled context, got nil")
		}
	})

	t.Run("nil client guard returns error", func(t *testing.T) {
		repo := &spanner.Storage{}
		_, err := repo.FetchActiveWorkUnitsByQueues(context.Background(), []string{"gpu-queue"}, 10, "", storage.ActiveWorkUnitQuery{})
		if err == nil {
			t.Fatalf("FetchActiveWorkUnitsByQueues() expected error for nil spanner client, got nil")
		}
	})

	t.Run("empty queue names returns empty result", func(t *testing.T) {
		ctx := context.Background()
		store := newEmulatorStorage(ctx, t)
		res, err := store.FetchActiveWorkUnitsByQueues(ctx, []string{}, 10, "", storage.ActiveWorkUnitQuery{})
		if err != nil {
			t.Fatalf("FetchActiveWorkUnitsByQueues() unexpected error: %v", err)
		}
		if len(res.WorkUnits) != 0 {
			t.Errorf("FetchActiveWorkUnitsByQueues() count = %d, want 0", len(res.WorkUnits))
		}
	})
}

func TestFetchActiveWorkUnitsByQueues_InvalidPageToken(t *testing.T) {
	ctx := context.Background()
	store := newEmulatorStorage(ctx, t)

	invalidTokens := []string{
		"invalid-token-!!!",
		base64.URLEncoding.EncodeToString([]byte("-5")),
		base64.URLEncoding.EncodeToString([]byte("not-a-number")),
	}

	for _, token := range invalidTokens {
		t.Run("token="+token, func(t *testing.T) {
			_, err := store.FetchActiveWorkUnitsByQueues(ctx, []string{"gpu-queue"}, 10, token, storage.ActiveWorkUnitQuery{})
			if err == nil {
				t.Fatalf("FetchActiveWorkUnitsByQueues() expected error for token %q, got nil", token)
			}
			if !errors.Is(err, storage.ErrInvalidPageToken) {
				t.Errorf("FetchActiveWorkUnitsByQueues() error = %v, want errors.Is(ErrInvalidPageToken)", err)
			}
		})
	}
}

func TestFetchActiveWorkUnitsByQueues_EmulatorIntegration(t *testing.T) {
	ctx := context.Background()
	store := newEmulatorStorage(ctx, t)

	xid := int64(100)
	_ = spanner.CreateBlankExperiment(ctx, t, store, xid)
	for i := int64(1); i <= 5; i++ {
		_ = spanner.CreateBlankWorkUnit(ctx, t, store, xid, i)
	}

	type pageExpectation struct {
		wantCount     int
		wantHasNext   bool
		wantTotalSize int64
	}

	pages := []pageExpectation{
		{wantCount: 2, wantHasNext: true, wantTotalSize: 5},
		{wantCount: 2, wantHasNext: true, wantTotalSize: 5},
		{wantCount: 1, wantHasNext: false, wantTotalSize: 5},
	}

	token := ""
	for i, page := range pages {
		res, err := store.FetchActiveWorkUnitsByQueues(ctx, []string{"test-queue"}, 2, token, storage.ActiveWorkUnitQuery{})
		if err != nil {
			t.Fatalf("Page %d FetchActiveWorkUnitsByQueues failed: %v", i+1, err)
		}
		if len(res.WorkUnits) != page.wantCount {
			t.Errorf("Page %d work units count = %d, want %d", i+1, len(res.WorkUnits), page.wantCount)
		}
		if (res.NextPageToken != "") != page.wantHasNext {
			t.Errorf("Page %d NextPageToken = %q, wantHasNext = %t", i+1, res.NextPageToken, page.wantHasNext)
		}
		if res.TotalQueueSize != page.wantTotalSize {
			t.Errorf("Page %d TotalQueueSize = %d, want %d", i+1, res.TotalQueueSize, page.wantTotalSize)
		}
		token = res.NextPageToken
	}

	// Test boundary conditions for pageSize (<= 0 uses default 100, > 1000 clamped to 1000)
	pageDefault, err := store.FetchActiveWorkUnitsByQueues(ctx, []string{"test-queue"}, 0, "", storage.ActiveWorkUnitQuery{})
	if err != nil {
		t.Fatalf("FetchActiveWorkUnitsByQueues with pageSize 0 failed: %v", err)
	}
	if len(pageDefault.WorkUnits) != 5 {
		t.Errorf("pageSize 0 returned count = %d, want 5", len(pageDefault.WorkUnits))
	}
	if len(pageDefault.WorkUnits) == 0 {
		t.Fatalf("FetchActiveWorkUnitsByQueues returned empty work units, expected > 0")
	}
	if got, want := pageDefault.WorkUnits[0].Author, "test@example.com"; got != want {
		t.Errorf("pageDefault.WorkUnits[0].Author = %q, want %q", got, want)
	}
	if got, want := pageDefault.WorkUnits[0].ExperimentTitle, "test-title"; got != want {
		t.Errorf("pageDefault.WorkUnits[0].ExperimentTitle = %q, want %q", got, want)
	}
}

func TestFetchActiveWorkUnitsByQueues_CrossExperimentXidTieBreaker(t *testing.T) {
	ctx := t.Context()
	store := newEmulatorStorage(ctx, t)

	// ReverseBits orders [101, 104, 102], whereas logical Xid ASC orders [101, 102, 104].
	seedTiedActiveWorkUnits(ctx, t, store, []int64{104, 102, 101}, "tie-queue")

	var gotNames []string
	token := ""
	for i := range 3 {
		res, err := store.FetchActiveWorkUnitsByQueues(ctx, []string{"tie-queue"}, 1, token, storage.ActiveWorkUnitQuery{})
		if err != nil {
			t.Fatalf("page %d FetchActiveWorkUnitsByQueues failed: %v", i+1, err)
		}
		for _, item := range res.WorkUnits {
			gotNames = append(gotNames, item.WorkUnit.GetName())
		}
		token = res.NextPageToken
	}
	wantNames := []string{"experiments/101/workUnits/1", "experiments/102/workUnits/1", "experiments/104/workUnits/1"}
	if diff := cmp.Diff(wantNames, gotNames); diff != "" {
		t.Errorf("cross-experiment Xid tie-breaker mismatch (-want +got):\n%s", diff)
	}
}

func seedTiedActiveWorkUnits(ctx context.Context, t *testing.T, store *spanner.Storage, xids []int64, queueName string) {
	t.Helper()
	wus := make([]*essmsgpb.WorkUnit, 0, len(xids))
	for _, xid := range xids {
		_ = spanner.CreateBlankExperiment(ctx, t, store, xid)
		wu := spanner.BlankWorkUnitProto(xid, 1)
		wu.Executable.SchedulingConstraints.QueueName = queueName
		wu.CurrentWorkUnitExecution.Status.State = essmsgpb.WorkUnitStatus_RUNNING
		wus = append(wus, wu)
	}
	insertWorkUnitsAt(ctx, t, store, time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC), wus)
}

// insertWorkUnitsAt inserts wus in one transaction with every create and update time set to ts.
func insertWorkUnitsAt(ctx context.Context, t *testing.T, store *spanner.Storage, ts time.Time, wus []*essmsgpb.WorkUnit) {
	t.Helper()
	fixedTS := timestamppb.New(ts)
	err := store.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		for _, wu := range wus {
			wu.CreateTime, wu.UpdateTime = fixedTS, fixedTS
			wu.CurrentWorkUnitExecution.CreateTime, wu.CurrentWorkUnitExecution.UpdateTime = fixedTS, fixedTS
			if err := tx.WorkUnits.InsertWorkUnit(ctx, wu); err != nil {
				return err
			}
		}
		return nil
	})
	if err != nil {
		t.Fatalf("insertWorkUnitsAt RunInTransaction failed: %v", err)
	}
}

func TestActiveQueueOrderingAcrossPages(t *testing.T) {
	ctx := context.Background()
	repo := newEmulatorStorage(ctx, t)
	for _, xid := range []int64{100, 200} {
		exp := spanner.BlankExperimentProto(xid)
		exp.Creator = "alice@example.com"
		if xid == 200 {
			exp.Creator = "Bob@example.com"
		}
		spanner.CreateAndStoreExperiment(ctx, t, repo, exp)
		for i, state := range []essmsgpb.WorkUnitStatus_WorkUnitState{essmsgpb.WorkUnitStatus_SCHEDULING, essmsgpb.WorkUnitStatus_RUNNING, essmsgpb.WorkUnitStatus_INITIALIZING} {
			wu := spanner.BlankWorkUnitProto(xid, int64(i+1))
			wu.Priority = essmsgpb.Priority(i + 1)
			wu.CurrentWorkUnitExecution.Status.State = state
			spanner.CreateAndStoreWorkUnit(ctx, t, repo, wu)
		}
	}

	cases := []struct {
		name  string
		query storage.ActiveWorkUnitQuery
		want  []string
	}{
		{"author asc", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortAuthor}, []string{"experiments/200/workUnits/1", "experiments/200/workUnits/2", "experiments/200/workUnits/3", "experiments/100/workUnits/1", "experiments/100/workUnits/2", "experiments/100/workUnits/3"}},
		{"author desc", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortAuthor, Descending: true}, []string{"experiments/100/workUnits/1", "experiments/100/workUnits/2", "experiments/100/workUnits/3", "experiments/200/workUnits/1", "experiments/200/workUnits/2", "experiments/200/workUnits/3"}},
		{"priority asc", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortPriority}, []string{"experiments/100/workUnits/1", "experiments/200/workUnits/1", "experiments/100/workUnits/2", "experiments/200/workUnits/2", "experiments/100/workUnits/3", "experiments/200/workUnits/3"}},
		{"priority desc", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortPriority, Descending: true}, []string{"experiments/100/workUnits/3", "experiments/200/workUnits/3", "experiments/100/workUnits/2", "experiments/200/workUnits/2", "experiments/100/workUnits/1", "experiments/200/workUnits/1"}},
		{"status asc", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortStatus}, []string{"experiments/100/workUnits/2", "experiments/200/workUnits/2", "experiments/100/workUnits/3", "experiments/200/workUnits/3", "experiments/100/workUnits/1", "experiments/200/workUnits/1"}},
		{"status desc", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortStatus, Descending: true}, []string{"experiments/100/workUnits/1", "experiments/200/workUnits/1", "experiments/100/workUnits/3", "experiments/200/workUnits/3", "experiments/100/workUnits/2", "experiments/200/workUnits/2"}},
	}
	for _, tt := range cases {
		t.Run(tt.name, func(t *testing.T) {
			var names []string
			token := ""
			for page := 0; page < 3; page++ {
				result, err := repo.FetchActiveWorkUnitsByQueues(ctx, []string{"test-queue"}, 2, token, tt.query)
				if err != nil {
					t.Fatal(err)
				}
				if result.TotalQueueSize != 6 {
					t.Fatalf("total = %d, want 6", result.TotalQueueSize)
				}
				for _, item := range result.WorkUnits {
					names = append(names, item.WorkUnit.GetName())
				}
				token = result.NextPageToken
				if page < 2 && token == "" {
					t.Fatal("missing next page")
				}
			}
			if token != "" {
				t.Fatal("unexpected final page token")
			}
			if !slices.Equal(names, tt.want) {
				t.Errorf("order = %v, want %v", names, tt.want)
			}
		})
	}
}

func TestActiveQueueFilteringAcrossPages(t *testing.T) {
	ctx := context.Background()
	repo := newEmulatorStorage(ctx, t)
	for _, xid := range []int64{100, 200} {
		exp := spanner.BlankExperimentProto(xid)
		exp.Creator = "alice@example.com"
		if xid == 200 {
			exp.Creator = "Bob@example.com"
		}
		spanner.CreateAndStoreExperiment(ctx, t, repo, exp)
		for i, state := range []essmsgpb.WorkUnitStatus_WorkUnitState{essmsgpb.WorkUnitStatus_SCHEDULING, essmsgpb.WorkUnitStatus_RUNNING, essmsgpb.WorkUnitStatus_INITIALIZING} {
			wu := spanner.BlankWorkUnitProto(xid, int64(i+1))
			wu.Priority = essmsgpb.Priority(i + 1)
			wu.CurrentWorkUnitExecution.Status.State = state
			spanner.CreateAndStoreWorkUnit(ctx, t, repo, wu)
		}
	}

	cases := []struct {
		name  string
		query storage.ActiveWorkUnitQuery
		want  []string
	}{
		{"author substring case-insensitive", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortPriority, Filter: storage.ActiveWorkUnitFilter{AuthorSubstring: "ALICE", HasAuthor: true}}, []string{"experiments/100/workUnits/1", "experiments/100/workUnits/2", "experiments/100/workUnits/3"}},
		{"status running", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortPriority, Filter: storage.ActiveWorkUnitFilter{Status: essmsgpb.WorkUnitStatus_RUNNING}}, []string{"experiments/100/workUnits/2", "experiments/200/workUnits/2"}},
		{"author substring and status", storage.ActiveWorkUnitQuery{Filter: storage.ActiveWorkUnitFilter{AuthorSubstring: "bob", HasAuthor: true, Status: essmsgpb.WorkUnitStatus_INITIALIZING}}, []string{"experiments/200/workUnits/3"}},
	}
	for _, tt := range cases {
		t.Run(tt.name, func(t *testing.T) {
			var names []string
			token := ""
			for {
				result, err := repo.FetchActiveWorkUnitsByQueues(ctx, []string{"test-queue"}, 2, token, tt.query)
				if err != nil {
					t.Fatal(err)
				}
				if result.TotalQueueSize != int64(len(tt.want)) {
					t.Fatalf("total = %d, want %d", result.TotalQueueSize, len(tt.want))
				}
				for _, item := range result.WorkUnits {
					names = append(names, item.WorkUnit.GetName())
				}
				token = result.NextPageToken
				if token == "" {
					break
				}
			}
			if !slices.Equal(names, tt.want) {
				t.Errorf("filtered = %v, want %v", names, tt.want)
			}
		})
	}
}

func TestListStaleInitializingWorkUnits(t *testing.T) {
	ctx := context.Background()
	cutoff := time.Date(2026, 4, 1, 12, 0, 0, 0, time.UTC)

	if _, _, err := (&spanner.Storage{}).ListStaleInitializingWorkUnits(ctx, cutoff, 10, ""); !errors.Is(err, grpcerr.ErrFailedPrecondition) {
		t.Errorf("nil client error = %v, want ErrFailedPrecondition", err)
	}
	store := newEmulatorStorage(ctx, t)
	if _, _, err := store.ListStaleInitializingWorkUnits(ctx, time.Time{}, 10, ""); !errors.Is(err, grpcerr.ErrInvalidArgument) {
		t.Errorf("zero cutoff error = %v, want ErrInvalidArgument", err)
	}
	if _, _, err := store.ListStaleInitializingWorkUnits(ctx, cutoff, 0, ""); !errors.Is(err, grpcerr.ErrInvalidArgument) {
		t.Errorf("non-positive pageSize error = %v, want ErrInvalidArgument", err)
	}
	if _, _, err := store.ListStaleInitializingWorkUnits(ctx, cutoff, 10, "bad-token"); !errors.Is(err, storage.ErrInvalidPageToken) {
		t.Errorf("bad token error = %v, want ErrInvalidPageToken", err)
	}

	for _, xid := range []int64{301, 302} {
		spanner.CreateBlankExperiment(ctx, t, store, xid)
	}
	seed := []struct {
		xid, wid int64
		queue    string
		state    essmsgpb.WorkUnitStatus_WorkUnitState
		ts       time.Time
	}{
		{301, 1, "q-a", essmsgpb.WorkUnitStatus_INITIALIZING, cutoff.Add(-15 * time.Minute)},
		{302, 1, "q-a", essmsgpb.WorkUnitStatus_INITIALIZING, cutoff.Add(-15 * time.Minute)},
		{301, 2, "q-b", essmsgpb.WorkUnitStatus_INITIALIZING, cutoff.Add(-time.Second)},
		{301, 3, "q-b", essmsgpb.WorkUnitStatus_INITIALIZING, cutoff},
		{301, 4, "q-b", essmsgpb.WorkUnitStatus_INITIALIZING, cutoff.Add(time.Minute)},
		{301, 5, "q-a", essmsgpb.WorkUnitStatus_RUNNING, cutoff.Add(-20 * time.Minute)},
		{301, 6, "q-a", essmsgpb.WorkUnitStatus_COMPLETED, cutoff.Add(-20 * time.Minute)},
	}
	for _, s := range seed {
		wu := spanner.BlankWorkUnitProto(s.xid, s.wid)
		wu.Executable.SchedulingConstraints.QueueName = s.queue
		wu.CurrentWorkUnitExecution.Status.State = s.state
		insertWorkUnitsAt(ctx, t, store, s.ts, []*essmsgpb.WorkUnit{wu})
	}

	var got []storage.StaleInitializingWorkUnit
	var token string
	pages := 0
	for {
		page, next, err := store.ListStaleInitializingWorkUnits(ctx, cutoff, 2, token)
		if err != nil {
			t.Fatalf("ListStaleInitializingWorkUnits(page %d) error = %v", pages, err)
		}
		got = append(got, page...)
		pages++
		if next == "" {
			break
		}
		token = next
	}
	want := []storage.StaleInitializingWorkUnit{
		{XID: 301, WID: 1, ExecutionID: 1, ExecutionCreateTime: cutoff.Add(-15 * time.Minute)},
		{XID: 302, WID: 1, ExecutionID: 1, ExecutionCreateTime: cutoff.Add(-15 * time.Minute)},
		{XID: 301, WID: 2, ExecutionID: 1, ExecutionCreateTime: cutoff.Add(-time.Second)},
	}
	if pages != 2 {
		t.Errorf("pages = %d, want 2", pages)
	}
	if diff := cmp.Diff(want, got); diff != "" {
		t.Errorf("ListStaleInitializingWorkUnits() mismatch (-want +got):\n%s", diff)
	}
}
