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

package workunit_test

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/testing/protocmp"
	"google.golang.org/protobuf/types/known/fieldmaskpb"
	"google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/storage"
	storagetest "xmanager_cloud/internal/storage/testing"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
	dbstoretest "xmanager_cloud/pkg/components/store/dbstore/testing"
)

// seedStudyController writes a ready hpo component, without dependencies, whose
// studyControllerServiceAccount parameter is studyControllerGSA.
func seedStudyController(ctx context.Context, t *testing.T, st storage.Storage) {
	t.Helper()
	hpo := experimenttest.HPOCatalog(map[string]string{"studyControllerServiceAccount": studyControllerGSA})["hpo"]
	hpo.Dependencies = nil
	hpo.Spec.Dependencies = nil
	if err := storagetest.SeedComponentCatalog(ctx, st, hpo); err != nil {
		t.Fatalf("seeding the hpo component failed: %v", err)
	}
}

// createStudy creates the STUDY experiment xid with LAUNCHING launch state and optional mutations.
func createStudy(ctx context.Context, t *testing.T, st storage.Storage, xid int64, mutate ...func(*essmsgpb.Experiment)) {
	t.Helper()
	study := &essmsgpb.Experiment{
		Name: fmt.Sprintf("experiments/%d", xid), Title: "study", Creator: "test@example.com",
		Tags: []string{}, Urls: []*essmsgpb.Url{}, Resources: []*essmsgpb.ResourceSet{},
		Status: &essmsgpb.ExperimentStatus{
			ActiveState: essmsgpb.ExperimentStatus_ACTIVE,
			LaunchState: essmsgpb.ExperimentStatus_LAUNCHING,
		},
		ExperimentType: essmsgpb.Experiment_STUDY,
		TypeConfig: &essmsgpb.Experiment_StudyConfig{StudyConfig: prototest.Modify(experimenttest.StudyConfig(), func(cfg *essmsgpb.StudyConfig) {
			cfg.MaxTrialBudget = 20
			cfg.MaxParallelTrials = 20
		})},
	}
	for _, fn := range mutate {
		fn(study)
	}
	if _, err := experiment.CreateExperiment(ctx, st, study); err != nil {
		t.Fatalf("CreateExperiment(STUDY) failed: %v", err)
	}
}

func TestBatchCreateWorkUnits_OnEveryBackend(t *testing.T) {
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			seedStudyController(ctx, t, st)
			createStudy(ctx, t, st, batchXID)

			for _, batch := range [][]string{{"t1", "t2"}, {"t3", "t4", "t5"}} {
				wus := make([]*essmsgpb.WorkUnit, len(batch))
				for i, trialID := range batch {
					wus[i] = newTrialRequest(trialID)
				}
				if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, wus); err != nil {
					t.Fatalf("BatchCreateWorkUnits(%v) failed: %v", batch, err)
				}
			}
			_, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, "alice@example.com", []*essmsgpb.WorkUnit{newTrialRequest("t6")})
			if status.Code(err) != codes.PermissionDenied {
				t.Errorf("BatchCreateWorkUnits(other caller) = %v, want PermissionDenied", err)
			}

			listed, _, err := st.ListWorkUnits(ctx, fmt.Sprintf("experiments/%d", batchXID), 10, "", "", "", 0)
			if err != nil {
				t.Fatalf("ListWorkUnits() failed: %v", err)
			}
			var got []*essmsgpb.WorkUnit
			for _, wu := range listed {
				got = append(got, &essmsgpb.WorkUnit{Name: wu.GetName(), Parameters: wu.GetParameters(), TrialId: wu.GetTrialId()})
			}
			var want []*essmsgpb.WorkUnit
			for wid := int64(1); wid <= 5; wid++ {
				want = append(want, &essmsgpb.WorkUnit{Name: fmt.Sprintf("experiments/%d/workUnits/%d", batchXID, wid), Parameters: experimenttest.TrialParameters(), TrialId: fmt.Sprintf("t%d", wid)})
			}
			if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
				t.Errorf("stored trials mismatch (-want +got):\n%s", diff)
			}
			exp, err := st.FetchExperiment(ctx, batchXID)
			if err != nil {
				t.Fatalf("FetchExperiment() failed: %v", err)
			}
			wantCounts := []*essmsgpb.ExperimentStatus_StateCount{{State: essmsgpb.WorkUnitStatus_INITIALIZING, Count: 5}}
			if diff := cmp.Diff(wantCounts, exp.GetStatus().GetChildStateCounts(), protocmp.Transform()); diff != "" {
				t.Errorf("experiment child state counts mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

// widOf returns the work unit ID of the work unit named name.
func widOf(t *testing.T, name string) int64 {
	t.Helper()
	_, wid, err := validator.ValidateWorkUnitName(name)
	if err != nil {
		t.Fatalf("ValidateWorkUnitName(%q) failed: %v", name, err)
	}
	return wid
}

func TestBatchCreateWorkUnits_ConcurrentBatchesGetDisjointContiguousIDs(t *testing.T) {
	const batches, perBatch = 4, 3
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			seedStudyController(ctx, t, st)
			createStudy(ctx, t, st, batchXID)

			created := make([][]*essmsgpb.WorkUnit, batches)
			errs := make([]error, batches)
			var wg sync.WaitGroup
			for b := range batches {
				wg.Add(1)
				go func() {
					defer wg.Done()
					wus := make([]*essmsgpb.WorkUnit, perBatch)
					for i := range wus {
						wus[i] = newTrialRequest(fmt.Sprintf("b%d-t%d", b, i))
					}
					created[b], errs[b] = workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, wus)
				}()
			}
			wg.Wait()

			var all []int64
			for b := range batches {
				if errs[b] != nil {
					t.Fatalf("batch %d failed: %v", b, errs[b])
				}
				first := widOf(t, created[b][0].GetName())
				for i, wu := range created[b] {
					wid := widOf(t, wu.GetName())
					if wid != first+int64(i) {
						t.Errorf("batch %d work unit %d has ID %d, want contiguous ID %d", b, i, wid, first+int64(i))
					}
					all = append(all, wid)
				}
			}
			slices.Sort(all)
			want := make([]int64, batches*perBatch)
			for i := range want {
				want[i] = int64(i + 1)
			}
			if diff := cmp.Diff(want, all); diff != "" {
				t.Errorf("union of work unit IDs mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestBatchCreateWorkUnits_DuplicateTrialIDAndAmbiguousRetry(t *testing.T) {
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			seedStudyController(ctx, t, st)
			createStudy(ctx, t, st, batchXID)

			initial := []*essmsgpb.WorkUnit{newTrialRequest("t1"), newTrialRequest("t2")}
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, initial); err != nil {
				t.Fatalf("initial BatchCreateWorkUnits() failed: %v", err)
			}

			// Ambiguous commit retry: replaying the exact same committed batch must fail with AlreadyExists.
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, initial); !errors.Is(err, grpcerr.ErrAlreadyExists) || status.Code(err) != codes.AlreadyExists {
				t.Errorf("ambiguous commit retry error = %v (code %v), want AlreadyExists", err, status.Code(err))
			}

			// Cross-batch partial overlap: t3 must not be persisted when t2 collides.
			overlapping := []*essmsgpb.WorkUnit{newTrialRequest("t3"), newTrialRequest("t2")}
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, overlapping); !errors.Is(err, grpcerr.ErrAlreadyExists) || status.Code(err) != codes.AlreadyExists {
				t.Errorf("overlapping cross-batch error = %v (code %v), want AlreadyExists", err, status.Code(err))
			}

			listed, _, err := st.ListWorkUnits(ctx, fmt.Sprintf("experiments/%d", batchXID), 10, "", "", "", 0)
			if err != nil {
				t.Fatalf("ListWorkUnits() failed: %v", err)
			}
			var gotTrialIDs []string
			for _, wu := range listed {
				gotTrialIDs = append(gotTrialIDs, wu.GetTrialId())
			}
			if diff := cmp.Diff([]string{"t1", "t2"}, gotTrialIDs); diff != "" {
				t.Errorf("persisted trial IDs mismatch (-want +got):\n%s", diff)
			}
			exp, err := st.FetchExperiment(ctx, batchXID)
			if err != nil {
				t.Fatalf("FetchExperiment() failed: %v", err)
			}
			wantCounts := []*essmsgpb.ExperimentStatus_StateCount{{State: essmsgpb.WorkUnitStatus_INITIALIZING, Count: 2}}
			if diff := cmp.Diff(wantCounts, exp.GetStatus().GetChildStateCounts(), protocmp.Transform()); diff != "" {
				t.Errorf("experiment child state counts mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestBatchCreateWorkUnits_ConcurrentStaleHoldersDuplicateTrialID(t *testing.T) {
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			seedStudyController(ctx, t, st)
			createStudy(ctx, t, st, batchXID)

			batches := [][]*essmsgpb.WorkUnit{
				{newTrialRequest("t1"), newTrialRequest("t2")},
				{newTrialRequest("t2"), newTrialRequest("t3")},
			}
			errs := make([]error, len(batches))
			start := make(chan struct{})
			var wg sync.WaitGroup
			for i := range batches {
				wg.Add(1)
				go func() {
					defer wg.Done()
					<-start
					_, errs[i] = workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, batches[i])
				}()
			}
			close(start)
			wg.Wait()

			var succeeded, alreadyExists int
			for i, err := range errs {
				switch {
				case err == nil:
					succeeded++
				case errors.Is(err, grpcerr.ErrAlreadyExists) && status.Code(err) == codes.AlreadyExists:
					alreadyExists++
				default:
					t.Errorf("holder %d unexpected error = %v (code %v)", i, err, status.Code(err))
				}
			}
			if succeeded != 1 || alreadyExists != 1 {
				t.Fatalf("concurrent overlapping holders: succeeded=%d, alreadyExists=%d, want 1 and 1 (errs=%v)", succeeded, alreadyExists, errs)
			}
			listed, _, err := st.ListWorkUnits(ctx, fmt.Sprintf("experiments/%d", batchXID), 10, "", "", "", 0)
			if err != nil {
				t.Fatalf("ListWorkUnits() failed: %v", err)
			}
			if len(listed) != 2 {
				t.Errorf("persisted work unit count = %d, want 2", len(listed))
			}
		})
	}
}

func TestBatchCreateWorkUnits_LaunchStateAndCapacityLimits(t *testing.T) {
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			seedStudyController(ctx, t, st)

			// 1. Non-LAUNCHING study is rejected with FailedPrecondition.
			const completedXID = batchXID + 1
			createStudy(ctx, t, st, completedXID, func(exp *essmsgpb.Experiment) {
				exp.Status.LaunchState = essmsgpb.ExperimentStatus_COMPLETED
			})
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, completedXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t1")}); !errors.Is(err, workunit.ErrStudyNotLaunching) || status.Code(err) != codes.FailedPrecondition {
				t.Errorf("non-LAUNCHING study error = %v (code %v), want ErrStudyNotLaunching (FailedPrecondition)", err, status.Code(err))
			}

			// 2. Budget, parallel cap, and exact-fit capacity checks on a LAUNCHING study.
			createStudy(ctx, t, st, batchXID, func(exp *essmsgpb.Experiment) {
				exp.GetStudyConfig().MaxTrialBudget = 4
				exp.GetStudyConfig().MaxParallelTrials = 2
			})

			// Exceeding max_parallel_trials (3 > 2) is rejected.
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t1"), newTrialRequest("t2"), newTrialRequest("t3")}); !errors.Is(err, workunit.ErrStudyParallelTrialsExceeded) || status.Code(err) != codes.ResourceExhausted {
				t.Errorf("parallel overshoot error = %v (code %v), want ErrStudyParallelTrialsExceeded (ResourceExhausted)", err, status.Code(err))
			}

			// Exact-fit batch of 2 is accepted.
			created, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t1"), newTrialRequest("t2")})
			if err != nil {
				t.Fatalf("exact-fit initial batch failed: %v", err)
			}

			// Next batch of 1 exceeds max_parallel_trials (2 + 1 > 2) while both are active.
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t3")}); !errors.Is(err, workunit.ErrStudyParallelTrialsExceeded) || status.Code(err) != codes.ResourceExhausted {
				t.Errorf("active parallel cap error = %v (code %v), want ErrStudyParallelTrialsExceeded (ResourceExhausted)", err, status.Code(err))
			}

			// Mark both work units terminal (COMPLETED and FAILED) to free parallel slots.
			terminalTime := timestamppb.New(time.Now().Add(time.Second))
			updates := []*storage.WorkUnitExecutionUpdate{
				{
					WID: widOf(t, created[0].GetName()),
					EID: 1,
					WorkUnitExecution: &essmsgpb.WorkUnitExecution{
						Name: created[0].GetCurrentWorkUnitExecution().GetName(),
						Status: &essmsgpb.WorkUnitStatus{
							State:           essmsgpb.WorkUnitStatus_COMPLETED,
							StateUpdateTime: terminalTime,
						},
					},
					UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{"status.state"}},
				},
				{
					WID: widOf(t, created[1].GetName()),
					EID: 1,
					WorkUnitExecution: &essmsgpb.WorkUnitExecution{
						Name: created[1].GetCurrentWorkUnitExecution().GetName(),
						Status: &essmsgpb.WorkUnitStatus{
							State:           essmsgpb.WorkUnitStatus_FAILED,
							StateUpdateTime: terminalTime,
						},
					},
					UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{"status.state"}},
				},
			}
			if _, err := workunit.NewUpdater(st).UpdateWorkUnitExecutions(ctx, batchXID, updates); err != nil {
				t.Fatalf("UpdateWorkUnitExecutions(terminal) failed: %v", err)
			}

			// Batch of 3 exceeds remaining max_trial_budget (2 + 3 > 4).
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t3"), newTrialRequest("t4"), newTrialRequest("t5")}); !errors.Is(err, workunit.ErrStudyTrialBudgetExceeded) || status.Code(err) != codes.ResourceExhausted {
				t.Errorf("budget overshoot error = %v (code %v), want ErrStudyTrialBudgetExceeded (ResourceExhausted)", err, status.Code(err))
			}

			// Exact-fit batch of 2 (total 2+2 == 4, active 0+2 == 2) is accepted.
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t3"), newTrialRequest("t4")}); err != nil {
				t.Fatalf("exact-fit final batch failed: %v", err)
			}

			// Budget is now exhausted (4 + 1 > 4).
			if _, err := workunit.BatchCreateWorkUnits(ctx, st, batchXID, studyControllerGSA, []*essmsgpb.WorkUnit{newTrialRequest("t5")}); !errors.Is(err, workunit.ErrStudyTrialBudgetExceeded) || status.Code(err) != codes.ResourceExhausted {
				t.Errorf("exhausted budget error = %v (code %v), want ErrStudyTrialBudgetExceeded (ResourceExhausted)", err, status.Code(err))
			}
		})
	}
}

func TestWorkUnitsUniqueTrialIDIndex_AllowsMultipleNullTrialIDsOnStandard(t *testing.T) {
	for _, backend := range dbstoretest.Backends() {
		t.Run(backend.Name, func(t *testing.T) {
			ctx := t.Context()
			st, _ := backend.Open(ctx, t)
			const stdXID = batchXID + 10
			stdExp := &essmsgpb.Experiment{
				Name: fmt.Sprintf("experiments/%d", stdXID), Title: "standard", Creator: "test@example.com",
				Tags: []string{}, Urls: []*essmsgpb.Url{}, Resources: []*essmsgpb.ResourceSet{},
				Status:         &essmsgpb.ExperimentStatus{ActiveState: essmsgpb.ExperimentStatus_ACTIVE, LaunchState: essmsgpb.ExperimentStatus_LAUNCHING},
				ExperimentType: essmsgpb.Experiment_STANDARD,
			}
			if _, err := experiment.CreateExperiment(ctx, st, stdExp); err != nil {
				t.Fatalf("CreateExperiment(STANDARD) failed: %v", err)
			}
			for wid := int64(1); wid <= 2; wid++ {
				wu := &essmsgpb.WorkUnit{
					Name:         fmt.Sprintf("experiments/%d/workUnits/%d", stdXID, wid),
					WorkUnitType: essmsgpb.WorkUnit_STANDARD,
					Tags:         []string{},
					Urls:         []*essmsgpb.Url{},
					Executable:   experimenttest.StudyConfig().GetTrialTemplate().GetExecutable(),
					CurrentWorkUnitExecution: &essmsgpb.WorkUnitExecution{
						Name:     fmt.Sprintf("experiments/%d/workUnits/%d/executions/1", stdXID, wid),
						Metadata: &essmsgpb.WorkUnitExecutionMetadata{},
						Status:   &essmsgpb.WorkUnitStatus{State: essmsgpb.WorkUnitStatus_INITIALIZING},
					},
				}
				if _, err := workunit.CreateWorkUnit(ctx, st, wu); err != nil {
					t.Fatalf("CreateWorkUnit(wid=%d, empty TrialId) failed: %v", wid, err)
				}
			}
		})
	}
}
