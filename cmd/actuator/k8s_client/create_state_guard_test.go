// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//      http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package k8sclient

import (
	"context"
	"errors"
	"testing"

	"google.golang.org/protobuf/proto"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	dynamicfake "k8s.io/client-go/dynamic/fake"
	clientgotesting "k8s.io/client-go/testing"
	esspb "xmanager_cloud/api/protos/experiment"
	actuatortaskpb "xmanager_cloud/api/protos/task_queue"
	"xmanager_cloud/cmd/actuator/actuationerrors"
	constants "xmanager_cloud/internal/kubernetes/common/constants"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/storage"
	spanner_lib "xmanager_cloud/internal/storage/spanner"
	"xmanager_cloud/internal/storage/spanner/emulator"
	"xmanager_cloud/internal/validator"
)

type sequencedFetchStorage struct {
	*storage.MockStorage
	fetchFn func(ctx context.Context, xid, wid int64, call int) (*esspb.WorkUnitExecution, error)
	calls   int
}

func (s *sequencedFetchStorage) FetchCurrentWorkUnitExecution(ctx context.Context, xid, wid int64) (*esspb.WorkUnitExecution, error) {
	s.calls++
	return s.fetchFn(ctx, xid, wid, s.calls)
}

func wueWithState(name string, state esspb.WorkUnitStatus_WorkUnitState) *esspb.WorkUnitExecution {
	return &esspb.WorkUnitExecution{Name: name, Status: &esspb.WorkUnitStatus{State: state}, Metadata: &esspb.WorkUnitExecutionMetadata{}}
}

func newCreateGuardPayload(target, opName string) *actuatortaskpb.ActuatorPayload {
	return &actuatortaskpb.ActuatorPayload{
		Target: proto.String(target), CreateTime: timestamppb.New(testTime), WorkUnit: testWorkUnitWithJob,
		Metadata: &actuatortaskpb.Metadata{OperationName: proto.String(opName)},
		Action:   &actuatortaskpb.Action{Action: &actuatortaskpb.Action_Create{Create: &actuatortaskpb.CreateAction{}}},
	}
}

type spannerGuardFixture struct {
	ctx           context.Context
	client        *Client
	dynamicClient *dynamicfake.FakeDynamicClient
	storage       *spanner_lib.Storage
	opName        string
}

func setupSpannerGuardClient(t *testing.T, state esspb.WorkUnitStatus_WorkUnitState, execName string) spannerGuardFixture {
	t.Helper()
	ctx, client, dynamicClient := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
	_, spannerClient := emulator.Setup(ctx, t)
	st, err := spanner_lib.NewStorage(spannerClient)
	if err != nil {
		t.Fatalf("spanner_lib.NewStorage failed: %v", err)
	}
	client.storage = st
	spanner_lib.CreateAndStoreExperiment(ctx, t, st, experimentForOperationTest)
	wu := prototest.Modify(workUnitForOperationTest, func(w *esspb.WorkUnit) {
		w.CurrentWorkUnitExecution.Name = execName
		w.CurrentWorkUnitExecution.Status.State = state
	})
	spanner_lib.CreateAndStoreWorkUnit(ctx, t, st, wu)
	lro, err := st.AddWorkUnitOperation(ctx, testExperimentID, testWorkUnitID, &esspb.OperationMetadata{})
	if err != nil {
		t.Fatalf("AddWorkUnitOperation failed: %v", err)
	}
	return spannerGuardFixture{ctx: ctx, client: client, dynamicClient: dynamicClient, storage: st, opName: lro.GetName()}
}

func updateExecutionState(ctx context.Context, t *testing.T, st storage.Storage, eid int64, execName string, state esspb.WorkUnitStatus_WorkUnitState) {
	t.Helper()
	if err := st.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		return tx.WorkUnits.UpdateCurrentWorkUnitExecution(ctx, testExperimentID, testWorkUnitID, eid, wueWithState(execName, state))
	}); err != nil {
		t.Fatalf("UpdateCurrentWorkUnitExecution failed: %v", err)
	}
}

func captureDeleteUID(dc *dynamicfake.FakeDynamicClient, deleteErr error) *types.UID {
	var got types.UID
	dc.PrependReactor("delete", "jobsets", func(action clientgotesting.Action) (bool, runtime.Object, error) {
		if opts := action.(clientgotesting.DeleteAction).GetDeleteOptions(); opts.Preconditions != nil && opts.Preconditions.UID != nil {
			got = *opts.Preconditions.UID
		}
		if deleteErr != nil {
			return true, nil, deleteErr
		}
		return false, nil, nil
	})
	return &got
}

func assertJobSetCount(ctx context.Context, t *testing.T, dc *dynamicfake.FakeDynamicClient, want int) {
	t.Helper()
	list, err := dc.Resource(JobSetGVR).Namespace(testNamespace).List(ctx, metav1.ListOptions{})
	if err != nil || len(list.Items) != want {
		t.Errorf("JobSet count = %d (err=%v), want %d", len(list.Items), err, want)
	}
}

func assertOperationState(ctx context.Context, t *testing.T, st storage.Storage, opName string, wantDone, wantErr bool) {
	t.Helper()
	xid, wid, oid, err := validator.ValidateOperationName(opName)
	if err != nil {
		t.Fatalf("ValidateOperationName(%q) failed: %v", opName, err)
	}
	op, err := st.FetchWorkUnitOperation(ctx, xid, wid, oid)
	if err != nil || op.GetDone() != wantDone || (op.GetError() != nil) != wantErr {
		t.Errorf("Operation = (done=%v, err=%v, fetchErr=%v), want (done=%v, wantErr=%v)", op.GetDone(), op.GetError(), err, wantDone, wantErr)
	}
}

func TestCreateWorkUnit_StateGuard_FailClosedAndValidation(t *testing.T) {
	t.Run("nil_storage_fails_closed", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = nil
		if err := client.CreateWorkUnit(ctx, createPayload); err == nil || errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit(nil storage) = %v, want non-skipped error", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
	})

	t.Run("invalid_target_not_retryable", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		err := client.CreateWorkUnit(ctx, newCreateGuardPayload("bad-target", "experiments/123/workUnits/456/operations/1"))
		if err == nil || actuationerrors.IsRetryable(err) || errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit(bad target) = %v, want permanent non-skipped error", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
	})

	t.Run("nil_jobset_and_stored_execution_edges", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		dc.PrependReactor("create", "jobsets", func(action clientgotesting.Action) (bool, runtime.Object, error) { return true, nil, nil })
		if err := client.CreateWorkUnit(ctx, createPayload); err == nil {
			t.Fatal("CreateWorkUnit succeeded with nil JobSet, want error")
		}
		client.storage = &storage.MockStorage{}
		if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Errorf("nil stored execution = %v, want ErrCreateSkipped", err)
		}
		client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState("bad-stored", esspb.WorkUnitStatus_INITIALIZING)}
		if err := client.CreateWorkUnit(ctx, createPayload); err == nil || actuationerrors.IsRetryable(err) {
			t.Errorf("malformed stored name = %v, want non-retryable error", err)
		}
		if err := client.deleteJobSetByUID(ctx, testNamespace, testJobSetName, "missing-uid"); err != nil {
			t.Errorf("deleteJobSetByUID(NotFound) = %v, want nil", err)
		}
	})
}

func TestCreateWorkUnit_StateGuard_SpannerSkippedCases(t *testing.T) {
	tests := []struct {
		name, execName, target string
		state                  esspb.WorkUnitStatus_WorkUnitState
	}{
		{"STOPPING", testTarget, testTarget, esspb.WorkUnitStatus_STOPPING},
		{"STOPPED", testTarget, testTarget, esspb.WorkUnitStatus_STOPPED},
		{"COMPLETED", testTarget, testTarget, esspb.WorkUnitStatus_COMPLETED},
		{"FAILED", testTarget, testTarget, esspb.WorkUnitStatus_FAILED},
		{"execution_mismatch", "experiments/123/workUnits/456/executions/2", testTarget, esspb.WorkUnitStatus_INITIALIZING},
		{"missing_work_unit", testTarget, "experiments/123/workUnits/999/executions/1", esspb.WorkUnitStatus_INITIALIZING},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			f := setupSpannerGuardClient(t, tc.state, tc.execName)
			if err := f.client.CreateWorkUnit(f.ctx, newCreateGuardPayload(tc.target, f.opName)); !errors.Is(err, actuationerrors.ErrCreateSkipped) || actuationerrors.IsRetryable(err) {
				t.Fatalf("CreateWorkUnit() = %v, want non-retryable ErrCreateSkipped", err)
			}
			assertJobSetCount(f.ctx, t, f.dynamicClient, 0)
			assertOperationState(f.ctx, t, f.storage, f.opName, true, true)
		})
	}
}

func TestCreateWorkUnit_StateGuard_ReadErrorsAreRetryable(t *testing.T) {
	for _, tc := range []struct {
		name                    string
		failOnCall, wantJobSets int
	}{{"first_read_error", 1, 0}, {"second_read_error", 2, 1}} {
		t.Run(tc.name, func(t *testing.T) {
			ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
			mockSt := &storage.MockStorage{}
			client.storage = &sequencedFetchStorage{
				MockStorage: mockSt,
				fetchFn: func(ctx context.Context, xid, wid int64, call int) (*esspb.WorkUnitExecution, error) {
					if call == tc.failOnCall {
						return nil, errors.New("transient read failure")
					}
					return wueWithState(testTarget, esspb.WorkUnitStatus_INITIALIZING), nil
				},
			}
			if err := client.CreateWorkUnit(ctx, createPayload); err == nil || !actuationerrors.IsRetryable(err) {
				t.Fatalf("CreateWorkUnit() = %v, want retryable error", err)
			}
			if mockSt.UpdateWorkUnitOperationCalls != 0 {
				t.Errorf("UpdateWorkUnitOperationCalls = %d, want 0", mockSt.UpdateWorkUnitOperationCalls)
			}
			assertJobSetCount(ctx, t, dc, tc.wantJobSets)
		})
	}
}

func TestCreateWorkUnit_StateGuard_PostCreateRaceDeletesByUID(t *testing.T) {
	conflictErr := apierrors.NewConflict(schema.GroupResource{Group: "jobset.x-k8s.io", Resource: "jobsets"}, testJobSetName, errors.New("uid mismatch"))
	tests := []struct {
		name, newExec                string
		newEID                       int64
		newState                     esspb.WorkUnitStatus_WorkUnitState
		deleteErr                    error
		wantSkip, wantRetry, wantOpD bool
	}{
		{"stop_between_create_and_recheck", testTarget, testExecutionID, esspb.WorkUnitStatus_STOPPED, nil, true, false, true},
		{"superseded_between_create_and_recheck", "experiments/123/workUnits/456/executions/2", 2, esspb.WorkUnitStatus_INITIALIZING, nil, true, false, true},
		{"cleanup_conflict_treated_as_replaced", testTarget, testExecutionID, esspb.WorkUnitStatus_STOPPING, conflictErr, true, false, true},
		{"cleanup_delete_error_is_retryable", testTarget, testExecutionID, esspb.WorkUnitStatus_STOPPED, errors.New("apiserver error"), false, true, false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			f := setupSpannerGuardClient(t, esspb.WorkUnitStatus_INITIALIZING, testTarget)
			const wantUID types.UID = "race-jobset-uid-42"
			f.dynamicClient.PrependReactor("create", "jobsets", func(action clientgotesting.Action) (bool, runtime.Object, error) {
				action.(clientgotesting.CreateAction).GetObject().(*unstructured.Unstructured).SetUID(wantUID)
				updateExecutionState(f.ctx, t, f.storage, tc.newEID, tc.newExec, tc.newState)
				return false, nil, nil
			})
			gotDeleteUID := captureDeleteUID(f.dynamicClient, tc.deleteErr)

			err := f.client.CreateWorkUnit(f.ctx, newCreateGuardPayload(testTarget, f.opName))
			if *gotDeleteUID != wantUID {
				t.Errorf("delete Preconditions.UID = %q, want %q", *gotDeleteUID, wantUID)
			}
			if errors.Is(err, actuationerrors.ErrCreateSkipped) != tc.wantSkip || actuationerrors.IsRetryable(err) != tc.wantRetry {
				t.Errorf("CreateWorkUnit() = %v, want skip=%v retry=%v", err, tc.wantSkip, tc.wantRetry)
			}
			if tc.deleteErr == nil {
				assertJobSetCount(f.ctx, t, f.dynamicClient, 0)
			}
			assertOperationState(f.ctx, t, f.storage, f.opName, tc.wantOpD, tc.wantOpD)
		})
	}
}

func TestCreateWorkUnit_StateGuard_Phase1CleanupOnRetry(t *testing.T) {
	t.Run("retry_after_phase2_read_failure_cleans_up_orphan_by_uid", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		const wantUID types.UID = "orphan-uid-1"
		mockSt := &storage.MockStorage{}
		client.storage = &sequencedFetchStorage{
			MockStorage: mockSt,
			fetchFn: func(ctx context.Context, xid, wid int64, call int) (*esspb.WorkUnitExecution, error) {
				switch call {
				case 1:
					return wueWithState(testTarget, esspb.WorkUnitStatus_INITIALIZING), nil
				case 2:
					return nil, errors.New("phase2 read blip")
				default:
					return wueWithState(testTarget, esspb.WorkUnitStatus_STOPPED), nil
				}
			},
		}
		dc.PrependReactor("create", "jobsets", func(action clientgotesting.Action) (bool, runtime.Object, error) {
			action.(clientgotesting.CreateAction).GetObject().(*unstructured.Unstructured).SetUID(wantUID)
			return false, nil, nil
		})
		gotDeleteUID := captureDeleteUID(dc, nil)

		if err := client.CreateWorkUnit(ctx, createPayload); !actuationerrors.IsRetryable(err) {
			t.Fatalf("attempt 1 = %v, want retryable", err)
		}
		assertJobSetCount(ctx, t, dc, 1)
		if mockSt.UpdateWorkUnitOperationCalls != 0 {
			t.Fatalf("attempt 1 closed operation unexpectedly")
		}
		if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("attempt 2 = %v, want ErrCreateSkipped", err)
		}
		if *gotDeleteUID != wantUID {
			t.Errorf("cleanup Preconditions.UID = %q, want %q", *gotDeleteUID, wantUID)
		}
		assertJobSetCount(ctx, t, dc, 0)
		if mockSt.UpdateWorkUnitOperationCalls != 1 {
			t.Errorf("UpdateWorkUnitOperationCalls = %d, want 1", mockSt.UpdateWorkUnitOperationCalls)
		}
	})

	t.Run("stale_create_protects_newer_eid_and_handles_fallback_and_delete_error", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		// Newer EID 2 JobSet must not be deleted by stale EID 1 CREATE.
		createTestJobSet(ctx, t, client, testNamespace, "experiments/123/workUnits/456/executions/2", map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "2",
		})
		client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState("experiments/123/workUnits/456/executions/2", esspb.WorkUnitStatus_RUNNING)}
		if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("stale EID 1 CREATE = %v, want ErrCreateSkipped", err)
		}
		assertJobSetCount(ctx, t, dc, 1)

		// Fallback list path (empty QueueName) cleans up matching EID 1 JobSet.
		ctx2, client2, dc2 := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client2.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, esspb.WorkUnitStatus_STOPPED)}
		createTestJobSet(ctx2, t, client2, testNamespace, testTarget, map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
		})
		noQueue := proto.Clone(createPayload).(*actuatortaskpb.ActuatorPayload)
		noQueue.WorkUnit = &esspb.WorkUnit{Name: "work-unit-1"}
		if err := client2.CreateWorkUnit(ctx2, noQueue); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("fallback cleanup = %v, want ErrCreateSkipped", err)
		}
		assertJobSetCount(ctx2, t, dc2, 0)

		// Cleanup delete error is retryable and does not return ErrCreateSkipped.
		createTestJobSet(ctx2, t, client2, testNamespace, testTarget, map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
		})
		_ = captureDeleteUID(dc2, errors.New("delete failed"))
		if err := client2.CreateWorkUnit(ctx2, createPayload); !actuationerrors.IsRetryable(err) || errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("cleanup delete failure = %v, want retryable non-skipped error", err)
		}
	})
}

func TestCreateWorkUnit_StateGuard_CreateBehindDeleteAndDuplicateCreate(t *testing.T) {
	t.Run("create_retried_behind_delete", func(t *testing.T) {
		f := setupSpannerGuardClient(t, esspb.WorkUnitStatus_INITIALIZING, testTarget)
		updateExecutionState(f.ctx, t, f.storage, testExecutionID, testTarget, esspb.WorkUnitStatus_STOPPING)
		delPayload := proto.Clone(deletePayload).(*actuatortaskpb.ActuatorPayload)
		delPayload.Metadata = &actuatortaskpb.Metadata{OperationName: proto.String(f.opName)}
		if err := f.client.DeleteWorkUnit(f.ctx, delPayload); err != nil {
			t.Fatalf("DeleteWorkUnit() failed: %v", err)
		}
		createOp, err := f.storage.AddWorkUnitOperation(f.ctx, testExperimentID, testWorkUnitID, &esspb.OperationMetadata{})
		if err != nil {
			t.Fatalf("AddWorkUnitOperation failed: %v", err)
		}
		if err := f.client.CreateWorkUnit(f.ctx, newCreateGuardPayload(testTarget, createOp.GetName())); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit() behind DELETE = %v, want ErrCreateSkipped", err)
		}
		assertJobSetCount(f.ctx, t, f.dynamicClient, 0)
		assertOperationState(f.ctx, t, f.storage, createOp.GetName(), true, true)
	})

	t.Run("duplicate_create_still_succeeds", func(t *testing.T) {
		f := setupSpannerGuardClient(t, esspb.WorkUnitStatus_INITIALIZING, testTarget)
		payload := newCreateGuardPayload(testTarget, f.opName)
		if err := f.client.CreateWorkUnit(f.ctx, payload); err != nil {
			t.Fatalf("first CreateWorkUnit() failed: %v", err)
		}
		if err := f.client.CreateWorkUnit(f.ctx, payload); err != nil {
			t.Fatalf("duplicate CreateWorkUnit() failed: %v", err)
		}
		assertJobSetCount(f.ctx, t, f.dynamicClient, 1)
		assertOperationState(f.ctx, t, f.storage, f.opName, true, false)
	})
}

func TestRestartWorkUnit_StateGuard(t *testing.T) {
	const newExec = "experiments/123/workUnits/456/executions/2"

	t.Run("stopped_or_superseded_new_execution_is_skipped", func(t *testing.T) {
		for _, tc := range []struct {
			name, execName string
			state          esspb.WorkUnitStatus_WorkUnitState
		}{
			{"stopping", newExec, esspb.WorkUnitStatus_STOPPING},
			{"stopped", newExec, esspb.WorkUnitStatus_STOPPED},
			{"completed", newExec, esspb.WorkUnitStatus_COMPLETED},
			{"failed", newExec, esspb.WorkUnitStatus_FAILED},
			{"superseded_by_eid3", "experiments/123/workUnits/456/executions/3", esspb.WorkUnitStatus_RUNNING},
			{"restart_never_recorded", testTarget, esspb.WorkUnitStatus_RUNNING},
		} {
			t.Run(tc.name, func(t *testing.T) {
				ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
				client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(tc.execName, tc.state)}
				err := client.RestartWorkUnit(ctx, restartPayload)
				if !errors.Is(err, actuationerrors.ErrCreateSkipped) || actuationerrors.IsRetryable(err) {
					t.Fatalf("RestartWorkUnit() = %v, want non-retryable ErrCreateSkipped", err)
				}
				assertJobSetCount(ctx, t, dc, 0)
			})
		}
	})

	t.Run("restarting_creates_and_duplicate_delivery_succeeds", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		setRestartStorage(client)
		if err := client.RestartWorkUnit(ctx, restartPayload); err != nil {
			t.Fatalf("first RestartWorkUnit() failed: %v", err)
		}
		if err := client.RestartWorkUnit(ctx, restartPayload); err != nil {
			t.Fatalf("duplicate RestartWorkUnit() failed: %v", err)
		}
		assertJobSetCount(ctx, t, dc, 1)
	})

	t.Run("stop_between_create_and_recheck_deletes_new_jobset", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = &sequencedFetchStorage{
			MockStorage: &storage.MockStorage{},
			fetchFn: func(ctx context.Context, xid, wid int64, call int) (*esspb.WorkUnitExecution, error) {
				if call == 1 {
					return wueWithState(newExec, esspb.WorkUnitStatus_RESTARTING), nil
				}
				return wueWithState(newExec, esspb.WorkUnitStatus_STOPPED), nil
			},
		}
		if err := client.RestartWorkUnit(ctx, restartPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("RestartWorkUnit() = %v, want ErrCreateSkipped", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
	})

	t.Run("storage_read_error_is_retryable_and_creates_nothing", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = &sequencedFetchStorage{
			MockStorage: &storage.MockStorage{},
			fetchFn: func(ctx context.Context, xid, wid int64, call int) (*esspb.WorkUnitExecution, error) {
				return nil, errors.New("transient read failure")
			},
		}
		if err := client.RestartWorkUnit(ctx, restartPayload); err == nil || !actuationerrors.IsRetryable(err) {
			t.Fatalf("RestartWorkUnit() = %v, want retryable error", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
	})
}

func TestCreateWorkUnit_StateGuard_CleanupSafety(t *testing.T) {
	t.Run("duplicate_create_after_completion_keeps_finished_jobset", func(t *testing.T) {
		for _, state := range []esspb.WorkUnitStatus_WorkUnitState{esspb.WorkUnitStatus_COMPLETED, esspb.WorkUnitStatus_FAILED} {
			ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
			createTestJobSet(ctx, t, client, testNamespace, testTarget, map[string]string{
				constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
			})
			client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, state)}
			if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
				t.Fatalf("state %v: CreateWorkUnit() = %v, want ErrCreateSkipped", state, err)
			}
			// The finished JobSet stays for its TTL; it is not an orphan.
			assertJobSetCount(ctx, t, dc, 1)
		}
	})

	t.Run("stopped_orphan_is_still_cleaned_up", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		createTestJobSet(ctx, t, client, testNamespace, testTarget, map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
		})
		client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, esspb.WorkUnitStatus_STOPPED)}
		if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit() = %v, want ErrCreateSkipped", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
	})

	t.Run("same_name_in_other_namespace_does_not_block_or_get_deleted", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, esspb.WorkUnitStatus_STOPPED)}
		createTestJobSet(ctx, t, client, testNamespace, testTarget, map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
		})
		// Same JobSet name, different experiment/work unit labels.
		createTestJobSet(ctx, t, client, "other-ns", testTarget, map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
			constants.ExperimentIDLabel: "999", constants.WorkUnitIDLabel: "999",
		})
		noQueue := proto.Clone(createPayload).(*actuatortaskpb.ActuatorPayload)
		noQueue.WorkUnit = &esspb.WorkUnit{Name: "work-unit-1"}
		if err := client.CreateWorkUnit(ctx, noQueue); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit() = %v, want ErrCreateSkipped (not a retryable cleanup error)", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
		other, err := dc.Resource(JobSetGVR).Namespace("other-ns").List(ctx, metav1.ListOptions{})
		if err != nil || len(other.Items) != 1 {
			t.Errorf("other-namespace JobSets = %d (err=%v), want the unrelated one kept", len(other.Items), err)
		}
	})

	t.Run("mismatched_identity_labels_are_never_deleted", func(t *testing.T) {
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, esspb.WorkUnitStatus_STOPPED)}
		createTestJobSet(ctx, t, client, "other-ns", testTarget, map[string]string{
			constants.ManagedByLabel: constants.XmcLabelValue, constants.ExecutionIDLabel: "1",
			constants.ExperimentIDLabel: "999", constants.WorkUnitIDLabel: "999",
		})
		noQueue := proto.Clone(createPayload).(*actuatortaskpb.ActuatorPayload)
		noQueue.WorkUnit = &esspb.WorkUnit{Name: "work-unit-1"}
		if err := client.CreateWorkUnit(ctx, noQueue); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Fatalf("CreateWorkUnit() = %v, want ErrCreateSkipped", err)
		}
		other, err := dc.Resource(JobSetGVR).Namespace("other-ns").List(ctx, metav1.ListOptions{})
		if err != nil || len(other.Items) != 1 {
			t.Errorf("other-namespace JobSets = %d (err=%v), want 1 kept", len(other.Items), err)
		}
	})
}

func TestCreateWorkUnit_StateGuard_FailClosedStates(t *testing.T) {
	t.Run("unknown_and_terminal_states_are_skipped", func(t *testing.T) {
		for _, state := range []esspb.WorkUnitStatus_WorkUnitState{
			esspb.WorkUnitStatus_WORK_UNIT_STATE_UNSPECIFIED,
			esspb.WorkUnitStatus_WorkUnitState(99),
			esspb.WorkUnitStatus_PARTIALLY_FAILED,
			esspb.WorkUnitStatus_DESCHEDULING,
			esspb.WorkUnitStatus_SCHEDULING_PAUSED,
		} {
			ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
			client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, state)}
			if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
				t.Errorf("state %v: CreateWorkUnit() = %v, want ErrCreateSkipped", state, err)
			}
			assertJobSetCount(ctx, t, dc, 0)
		}
		// Missing status reads as UNSPECIFIED and is skipped too.
		ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = &storage.MockStorage{WorkUnitExecution: &esspb.WorkUnitExecution{Name: testTarget}}
		if err := client.CreateWorkUnit(ctx, createPayload); !errors.Is(err, actuationerrors.ErrCreateSkipped) {
			t.Errorf("nil status: CreateWorkUnit() = %v, want ErrCreateSkipped", err)
		}
		assertJobSetCount(ctx, t, dc, 0)
	})

	t.Run("active_states_still_create", func(t *testing.T) {
		for _, state := range []esspb.WorkUnitStatus_WorkUnitState{
			esspb.WorkUnitStatus_INITIALIZING,
			esspb.WorkUnitStatus_SCHEDULING,
			esspb.WorkUnitStatus_STARTING,
			esspb.WorkUnitStatus_RUNNING,
			esspb.WorkUnitStatus_RESTARTING,
		} {
			ctx, client, dc := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
			client.storage = &storage.MockStorage{WorkUnitExecution: wueWithState(testTarget, state)}
			if err := client.CreateWorkUnit(ctx, createPayload); err != nil {
				t.Errorf("state %v: CreateWorkUnit() = %v, want success", state, err)
			}
			assertJobSetCount(ctx, t, dc, 1)
		}
	})

	t.Run("operation_update_failure_does_not_mask_skipped", func(t *testing.T) {
		ctx, client, _ := setupTestClient(true, &alwaysPassingPreconditionsValidator{})
		client.storage = &storage.MockStorage{
			WorkUnitExecution:          wueWithState(testTarget, esspb.WorkUnitStatus_STOPPED),
			UpdateWorkUnitOperationErr: errors.New("operation store blip"),
		}
		err := client.CreateWorkUnit(ctx, createPayload)
		if !errors.Is(err, actuationerrors.ErrCreateSkipped) || actuationerrors.IsRetryable(err) {
			t.Fatalf("CreateWorkUnit() = %v, want non-retryable ErrCreateSkipped so the task is acked", err)
		}
	})
}
