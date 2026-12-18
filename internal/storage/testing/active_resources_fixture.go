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

package storagetest

import (
	"cmp"
	"context"
	"slices"
	"testing"

	gocmp "github.com/google/go-cmp/cmp"
	"github.com/google/go-cmp/cmp/cmpopts"
	"google.golang.org/protobuf/testing/protocmp"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/common/resourceaccumulator"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/state"
)

// ActiveResourceQueue is the queue that holds the active work units seeded by ActiveResourceSpecs.
const ActiveResourceQueue = "gpu-queue"

// ActiveResourceSpec describes the requested resources of a work unit in active resource tests.
type ActiveResourceSpec struct {
	XID         int64
	WID         int64
	Queue       string
	State       essmsgpb.WorkUnitStatus_WorkUnitState
	CPUCores    float64
	MemoryGiB   float64
	GPUType     string
	GPUCount    int64
	TPUType     string
	TPUTopology string
}

// Executable builds a JobSet executable with one CPU job and optional GPU and TPU jobs.
func (s ActiveResourceSpec) Executable() *essmsgpb.Executable {
	jobs := []*essmsgpb.KubernetesJob{resourceJob(&essmsgpb.ResourceSet{
		Resources: &essmsgpb.ResourceSet_CpuResources{CpuResources: &essmsgpb.CpuResources{
			CpuMillicores: int64(s.CPUCores * 1000),
			MemoryBytes:   int64(s.MemoryGiB * resourceaccumulator.BytesPerGiB),
		}},
	})}
	if s.GPUCount > 0 {
		jobs = append(jobs, resourceJob(&essmsgpb.ResourceSet{
			Resources: &essmsgpb.ResourceSet_GpuResources{GpuResources: &essmsgpb.GpuResources{Type: s.GPUType, Count: s.GPUCount}},
		}))
	}
	if s.TPUTopology != "" {
		jobs = append(jobs, resourceJob(&essmsgpb.ResourceSet{
			Resources: &essmsgpb.ResourceSet_TpuResources{TpuResources: &essmsgpb.TpuResources{Type: s.TPUType, Topology: s.TPUTopology}},
		}))
	}
	return &essmsgpb.Executable{
		SchedulingConstraints: &essmsgpb.SchedulingConstraints{QueueName: s.Queue},
		Type:                  &essmsgpb.Executable_Jobset{Jobset: &essmsgpb.JobSetExecutable{Jobs: jobs}},
	}
}

func resourceJob(rs *essmsgpb.ResourceSet) *essmsgpb.KubernetesJob {
	return &essmsgpb.KubernetesJob{Spec: &essmsgpb.ExecutableSpec{Resources: rs}}
}

// ActiveResourceSpecs returns seven active work units in ActiveResourceQueue (four of alice's and
// three of bob's), plus terminal and other-queue work units that storage must not return.
func ActiveResourceSpecs(aliceXID, bobXID int64) []ActiveResourceSpec {
	q := ActiveResourceQueue
	return []ActiveResourceSpec{
		{XID: aliceXID, WID: 1, Queue: q, State: essmsgpb.WorkUnitStatus_RUNNING, CPUCores: 4, MemoryGiB: 8, GPUType: "nvidia-tesla-h100", GPUCount: 4},
		{XID: aliceXID, WID: 2, Queue: q, State: essmsgpb.WorkUnitStatus_STARTING, CPUCores: 2, MemoryGiB: 4, GPUType: "nvidia-tesla-h100", GPUCount: 2},
		{XID: aliceXID, WID: 3, Queue: q, State: essmsgpb.WorkUnitStatus_SCHEDULING, CPUCores: 1, MemoryGiB: 2, GPUType: "nvidia-tesla-h100", GPUCount: 8},
		{XID: aliceXID, WID: 6, Queue: q, State: essmsgpb.WorkUnitStatus_DESCHEDULING, CPUCores: 1, MemoryGiB: 1, GPUType: "nvidia-tesla-h100", GPUCount: 1},
		{XID: bobXID, WID: 1, Queue: q, State: essmsgpb.WorkUnitStatus_RUNNING, CPUCores: 8, MemoryGiB: 16, GPUType: "H100", GPUCount: 2},
		{XID: bobXID, WID: 2, Queue: q, State: essmsgpb.WorkUnitStatus_INITIALIZING, CPUCores: 2, MemoryGiB: 0.5, TPUType: "tpu-v5-lite-podslice", TPUTopology: "2x2"},
		{XID: bobXID, WID: 3, Queue: q, State: essmsgpb.WorkUnitStatus_SCHEDULING, CPUCores: 2, MemoryGiB: 1.5, GPUType: "H100", GPUCount: 4},
		{XID: aliceXID, WID: 4, Queue: q, State: essmsgpb.WorkUnitStatus_COMPLETED, CPUCores: 32, MemoryGiB: 64, GPUType: "nvidia-tesla-h100", GPUCount: 8},
		{XID: bobXID, WID: 4, Queue: q, State: essmsgpb.WorkUnitStatus_FAILED, CPUCores: 16, MemoryGiB: 32, GPUType: "H100", GPUCount: 8},
		{XID: aliceXID, WID: 5, Queue: "other-queue", State: essmsgpb.WorkUnitStatus_RUNNING, CPUCores: 64, MemoryGiB: 128, GPUType: "nvidia-tesla-h100", GPUCount: 16},
	}
}

// WantActiveWorkUnitResources returns what storage must return for ActiveResourceQueue after
// seeding specs, with creators keyed by experiment XID: every non-terminal spec in that queue.
// Compare with ActiveWorkUnitResourcesOrder and protocmp.Transform().
func WantActiveWorkUnitResources(specs []ActiveResourceSpec, creators map[int64]string) []storage.ActiveWorkUnitResources {
	var want []storage.ActiveWorkUnitResources
	for _, s := range specs {
		if s.Queue != ActiveResourceQueue || slices.Contains(state.WorkUnitTerminalStates, s.State) {
			continue
		}
		want = append(want, storage.ActiveWorkUnitResources{Creator: creators[s.XID], Executable: s.Executable(), ExecutionState: s.State})
	}
	return want
}

// ActiveWorkUnitResourcesOrder makes cmp.Diff ignore the order of ActiveWorkUnitResources rows,
// which are unique per (Creator, ExecutionState) in ActiveResourceSpecs.
var ActiveWorkUnitResourcesOrder = cmpopts.SortSlices(func(a, b storage.ActiveWorkUnitResources) bool {
	return cmp.Or(cmp.Compare(a.Creator, b.Creator), cmp.Compare(a.ExecutionState, b.ExecutionState)) < 0
})

// WorkUnitSnapshotter opens read-only work unit snapshots (implemented by the Spanner and
// Postgres work unit stores).
type WorkUnitSnapshotter interface {
	WithReadOnlyWorkUnitSnapshot(ctx context.Context, fn func(ctx context.Context, repo storage.WorkUnitSnapshotRepository) error) error
}

// readActiveResourcesSnapshot reads the first jobs page of pageSize and the active work unit
// resources of queues from one snapshot.
func readActiveResourcesSnapshot(ctx context.Context, s WorkUnitSnapshotter, queues []string, pageSize int32) (*storage.ActiveWorkUnitsResult, []storage.ActiveWorkUnitResources, error) {
	var page *storage.ActiveWorkUnitsResult
	var resources []storage.ActiveWorkUnitResources
	err := s.WithReadOnlyWorkUnitSnapshot(ctx, func(txCtx context.Context, repo storage.WorkUnitSnapshotRepository) error {
		var err error
		if page, err = repo.FetchActiveWorkUnitsByQueues(txCtx, queues, pageSize, "", storage.ActiveWorkUnitQuery{}); err != nil {
			return err
		}
		resources, err = repo.FetchActiveWorkUnitResources(txCtx, queues)
		return err
	})
	return page, resources, err
}

// VerifyActiveResourcesSnapshot checks that one snapshot of ActiveResourceQueue returns a two-job
// first page of all len(want) active jobs and exactly the want resources.
func VerifyActiveResourcesSnapshot(ctx context.Context, t testing.TB, s WorkUnitSnapshotter, want []storage.ActiveWorkUnitResources) {
	t.Helper()
	page, resources, err := readActiveResourcesSnapshot(ctx, s, []string{ActiveResourceQueue}, 2)
	if err != nil {
		t.Fatalf("readActiveResourcesSnapshot failed: %v", err)
	}
	if len(page.WorkUnits) != 2 || page.TotalQueueSize != int64(len(want)) || page.NextPageToken == "" {
		t.Fatalf("page = (len=%d, total=%d, next=%q), want (2, %d, non-empty)", len(page.WorkUnits), page.TotalQueueSize, page.NextPageToken, len(want))
	}
	if diff := gocmp.Diff(want, resources, ActiveWorkUnitResourcesOrder, protocmp.Transform()); diff != "" {
		t.Errorf("FetchActiveWorkUnitResources() mismatch (-want +got):\n%s", diff)
	}
}

// VerifyEmptyActiveResourcesSnapshot checks that a snapshot read without queues returns no rows.
func VerifyEmptyActiveResourcesSnapshot(ctx context.Context, t testing.TB, s WorkUnitSnapshotter) {
	t.Helper()
	page, resources, err := readActiveResourcesSnapshot(ctx, s, nil, 10)
	if err != nil || len(page.WorkUnits) != 0 || len(resources) != 0 {
		t.Errorf("readActiveResourcesSnapshot(nil queues) = (%v, %v, %v), want empty", page, resources, err)
	}
}

// activeQueueStates returns the states of the work units that ActiveResourceQueue lists for query,
// in order, and the queue size that the query reports.
func activeQueueStates(ctx context.Context, t testing.TB, s WorkUnitSnapshotter, query storage.ActiveWorkUnitQuery) ([]essmsgpb.WorkUnitStatus_WorkUnitState, int64) {
	t.Helper()
	var page *storage.ActiveWorkUnitsResult
	err := s.WithReadOnlyWorkUnitSnapshot(ctx, func(txCtx context.Context, repo storage.WorkUnitSnapshotRepository) error {
		var err error
		page, err = repo.FetchActiveWorkUnitsByQueues(txCtx, []string{ActiveResourceQueue}, 10, "", query)
		return err
	})
	if err != nil {
		t.Fatalf("FetchActiveWorkUnitsByQueues(%+v) failed: %v", query, err)
	}
	states := make([]essmsgpb.WorkUnitStatus_WorkUnitState, 0, len(page.WorkUnits))
	for _, item := range page.WorkUnits {
		states = append(states, item.WorkUnit.GetCurrentWorkUnitExecution().GetStatus().GetState())
	}
	return states, page.TotalQueueSize
}

// VerifyActiveQueueStatusOrder checks where ActiveResourceQueue, seeded with ActiveResourceSpecs,
// lists its DESCHEDULING work unit: between RUNNING and STARTING when sorted by status, alone under
// a DESCHEDULING status filter, and ahead of every SCHEDULING work unit in the default order.
func VerifyActiveQueueStatusOrder(ctx context.Context, t testing.TB, s WorkUnitSnapshotter) {
	t.Helper()
	const (
		running      = essmsgpb.WorkUnitStatus_RUNNING
		descheduling = essmsgpb.WorkUnitStatus_DESCHEDULING
		starting     = essmsgpb.WorkUnitStatus_STARTING
		initializing = essmsgpb.WorkUnitStatus_INITIALIZING
		scheduling   = essmsgpb.WorkUnitStatus_SCHEDULING
	)
	tests := []struct {
		name  string
		query storage.ActiveWorkUnitQuery
		want  []essmsgpb.WorkUnitStatus_WorkUnitState
	}{
		{"status ascending", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortStatus}, []essmsgpb.WorkUnitStatus_WorkUnitState{running, running, descheduling, starting, initializing, scheduling, scheduling}},
		{"status descending", storage.ActiveWorkUnitQuery{SortField: storage.ActiveWorkUnitSortStatus, Descending: true}, []essmsgpb.WorkUnitStatus_WorkUnitState{scheduling, scheduling, initializing, starting, descheduling, running, running}},
		{"descheduling filter", storage.ActiveWorkUnitQuery{Filter: storage.ActiveWorkUnitFilter{Status: descheduling}}, []essmsgpb.WorkUnitStatus_WorkUnitState{descheduling}},
	}
	for _, tt := range tests {
		got, total := activeQueueStates(ctx, t, s, tt.query)
		if diff := gocmp.Diff(tt.want, got); diff != "" || total != int64(len(tt.want)) {
			t.Errorf("%s: total = %d, want %d; states mismatch (-want +got):\n%s", tt.name, total, len(tt.want), diff)
		}
	}
	states, _ := activeQueueStates(ctx, t, s, storage.ActiveWorkUnitQuery{})
	if at := slices.Index(states, descheduling); at < 0 || at > slices.Index(states, scheduling) {
		t.Errorf("default order = %v, want DESCHEDULING ahead of every SCHEDULING work unit", states)
	}
}
