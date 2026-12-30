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

package server

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	lropb "cloud.google.com/go/longrunning/autogen/longrunningpb"
	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	msgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/cmd/experiment_state_server/config"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/storage"
	tq "xmanager_cloud/internal/task_queue"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

const batchParent = "experiments/123"

// batchStorage counts transactions, records one operation per AddWorkUnitOperation call, and keeps
// the inserted work units so that status updates of created work units land. Like the real
// backends, its transactions and operation updates fail once their context is done. It also
// records, per stopped operation, whether its work unit was already marked FATAL.
type batchStorage struct {
	*storage.MockStorage
	txCalls    int
	operations []*msgpb.OperationMetadata
	// operationErrs maps a work unit name to the error of its AddWorkUnitOperation call.
	operationErrs map[string]error
	// workUnits holds the inserted work units by ID.
	workUnits map[int64]*msgpb.WorkUnit
	// fatalWhenStopped maps the ID of each work unit whose operation was updated to whether its
	// FATAL system message was already persisted at that point.
	fatalWhenStopped map[int64]bool
}

type batchOpsTx struct {
	storage.OperationTxRepository
	s *batchStorage
}

func (o *batchOpsTx) AddWorkUnitOperation(ctx context.Context, xid, wid int64, metadata *msgpb.OperationMetadata) (*lropb.Operation, error) {
	o.s.operations = append(o.s.operations, metadata)
	if err := o.s.operationErrs[metadata.GetTarget()]; err != nil {
		return nil, err
	}
	return &lropb.Operation{Name: validator.ConstructOperationName(xid, wid, fmt.Sprintf("%08d-0000-0000-0000-000000000000", wid))}, nil
}

func (o *batchOpsTx) AddWorkUnitOperations(ctx context.Context, inputs []storage.WorkUnitOperationInput) ([]*lropb.Operation, error) {
	ops := make([]*lropb.Operation, len(inputs))
	for i, input := range inputs {
		op, err := o.AddWorkUnitOperation(ctx, input.XID, input.WID, input.Metadata)
		if err != nil {
			return nil, err
		}
		ops[i] = op
	}
	return ops, nil
}

func (s *batchStorage) RunInTransaction(ctx context.Context, fn func(ctx context.Context, tx *storage.Transaction) error) error {
	s.txCalls++
	if err := ctx.Err(); err != nil {
		return err
	}
	return s.MockStorage.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		tx.WorkUnits = s
		tx.Operations = &batchOpsTx{s: s}
		return fn(ctx, tx)
	})
}

func (s *batchStorage) InsertWorkUnits(ctx context.Context, wus []*msgpb.WorkUnit) error {
	if err := s.MockStorage.InsertWorkUnits(ctx, wus); err != nil {
		return err
	}
	for _, wu := range wus {
		_, wid, err := validator.ValidateWorkUnitName(wu.GetName())
		if err != nil {
			continue // Work units with invalid names cannot be updated later.
		}
		if s.workUnits == nil {
			s.workUnits = make(map[int64]*msgpb.WorkUnit)
		}
		s.workUnits[wid] = proto.Clone(wu).(*msgpb.WorkUnit)
	}
	return nil
}

func (s *batchStorage) FetchUpdatingWorkUnits(_ context.Context, _ int64, wids []int64) (map[int64]*msgpb.WorkUnit, error) {
	res := make(map[int64]*msgpb.WorkUnit, len(wids))
	for _, wid := range wids {
		if wu, ok := s.workUnits[wid]; ok {
			res[wid] = proto.Clone(wu).(*msgpb.WorkUnit)
		}
	}
	return res, nil
}

func (s *batchStorage) UpdateWorkUnitOperation(ctx context.Context, update *storage.OperationUpdate) (*lropb.Operation, error) {
	if err := ctx.Err(); err != nil {
		return nil, err
	}
	if s.fatalWhenStopped == nil {
		s.fatalWhenStopped = make(map[int64]bool)
	}
	exec := s.UpdatedWorkUnitExecutions[update.WID]
	s.fatalWhenStopped[update.WID] = exec.GetStatus().GetSystemMessage().GetSeverity() == msgpb.StructuredMessage_FATAL
	return s.MockStorage.UpdateWorkUnitOperation(ctx, update)
}

func (s *batchStorage) AddWorkUnitOperation(ctx context.Context, xid, wid int64, metadata *msgpb.OperationMetadata) (*lropb.Operation, error) {
	return nil, errors.New("standalone post-commit AddWorkUnitOperation must not be called by BatchCreateWorkUnits")
}

// newBatchStorage returns storage holding the LAUNCHING STUDY experiment 123, whose next work unit
// ID is 4, and an hpo component whose studyControllerServiceAccount is serviceAccount.
func newBatchStorage(serviceAccount string) *batchStorage {
	return &batchStorage{MockStorage: &storage.MockStorage{
		Experiment: &msgpb.Experiment{
			Name: batchParent, ExperimentType: msgpb.Experiment_STUDY, Priority: msgpb.Priority_HIGH,
			Status: &msgpb.ExperimentStatus{LaunchState: msgpb.ExperimentStatus_LAUNCHING},
			TypeConfig: &msgpb.Experiment_StudyConfig{StudyConfig: prototest.Modify(experimenttest.StudyConfig(), func(cfg *msgpb.StudyConfig) {
				cfg.MaxParallelTrials = 5
			})},
		},
		NextWorkUnitID:            4,
		ComponentRepository:       &storage.MockComponentRepository{Records: experimenttest.HPOCatalog(map[string]string{"studyControllerServiceAccount": serviceAccount})},
		StatusHistoryTxRepository: &storage.MockStatusHistoryTxRepository{},
	}}
}

// batchRequest returns a request for n valid trials, mutated by fn.
func batchRequest(n int, fn func(req *msgpb.BatchCreateWorkUnitsRequest)) *msgpb.BatchCreateWorkUnitsRequest {
	req := &msgpb.BatchCreateWorkUnitsRequest{Parent: batchParent}
	for i := range n {
		req.Requests = append(req.Requests, &msgpb.CreateWorkUnitRequest{WorkUnit: &msgpb.WorkUnit{
			WorkUnitType: msgpb.WorkUnit_STANDARD,
			Executable:   testExecutable,
			Parameters:   experimenttest.TrialParameters(),
			TrialId:      fmt.Sprintf("trial-%d", i+1),
		}})
	}
	return prototest.Modify(req, fn)
}

func newBatchServer(t *testing.T, st storage.Storage, actuator *tq.FakeClient, opts ...testServerOpt) *Server {
	t.Helper()
	return newTestServer(t, append([]testServerOpt{
		withConfig(&config.Config{DefaultExecutionEnvironment: "gke"}),
		withStorage(st),
		withWorkUnitActuator(actuator),
	}, opts...)...)
}

func TestBatchCreateWorkUnits_CreatesTrialsInOneTransactionAndOneEnqueue(t *testing.T) {
	// The configured principal differs in case from the authenticated test@example.com.
	st := newBatchStorage("TEST@example.com")
	actuator := &tq.FakeClient{}
	server := newBatchServer(t, st, actuator)

	resp, err := server.BatchCreateWorkUnits(context.Background(), batchRequest(3, nil))
	if err != nil {
		t.Fatalf("BatchCreateWorkUnits() failed: %v", err)
	}

	var gotNames, gotTrials []string
	for _, wu := range resp.GetWorkUnits() {
		gotNames = append(gotNames, wu.GetName())
		gotTrials = append(gotTrials, wu.GetTrialId())
	}
	wantNames := []string{"experiments/123/workUnits/4", "experiments/123/workUnits/5", "experiments/123/workUnits/6"}
	if diff := cmp.Diff(wantNames, gotNames); diff != "" {
		t.Errorf("created work unit names mismatch (-want +got):\n%s", diff)
	}
	if diff := cmp.Diff([]string{"trial-1", "trial-2", "trial-3"}, gotTrials); diff != "" {
		t.Errorf("created trial IDs mismatch (-want +got):\n%s", diff)
	}
	if st.txCalls != 1 || st.UpdatedExperiment == nil || len(st.InsertedWorkUnits) != 3 {
		t.Errorf("transactions = %d, experiment updated = %v, inserted = %d; want 1, true, 3", st.txCalls, st.UpdatedExperiment != nil, len(st.InsertedWorkUnits))
	}
	var gotOps []string
	for _, op := range st.operations {
		gotOps = append(gotOps, fmt.Sprintf("%s %v %s", op.GetTarget(), op.GetActionType(), op.GetOriginalRequester()))
	}
	wantOps := []string{
		"experiments/123/workUnits/4 CREATE test@example.com",
		"experiments/123/workUnits/5 CREATE test@example.com",
		"experiments/123/workUnits/6 CREATE test@example.com",
	}
	if diff := cmp.Diff(wantOps, gotOps); diff != "" {
		t.Errorf("operations mismatch (-want +got):\n%s", diff)
	}
	if actuator.EnqueueBatchCalls != 1 || len(actuator.EnqueuedTasks) != 3 {
		t.Fatalf("enqueue batch calls = %d, tasks = %d; want 1, 3", actuator.EnqueueBatchCalls, len(actuator.EnqueuedTasks))
	}
	for i, task := range actuator.EnqueuedTasks {
		wid := int64(4 + i)
		wantTarget := validator.ConstructWorkUnitExecutionName(123, wid, 1)
		if task.Target != wantTarget || !strings.Contains(task.OperationName, fmt.Sprintf("workUnits/%d/operations/", wid)) ||
			task.Action.GetCreate().GetExperimentPriority() != msgpb.Priority_HIGH || task.Action.GetCreate().GetAuthor() != "test@example.com" {
			t.Errorf("task %d = %+v, want target %s with its operation and a HIGH priority create action", i, task, wantTarget)
		}
	}
}

func TestBatchCreateWorkUnits_Rejections(t *testing.T) {
	tests := []struct {
		name       string
		storage    func() *batchStorage
		req        *msgpb.BatchCreateWorkUnitsRequest
		opts       []testServerOpt
		wantCode   codes.Code
		wantErrSub string
	}{
		{name: "unauthenticated", opts: []testServerOpt{withAuthorizer(&mockAuthenticator{err: grpcerr.ErrUnauthenticated})}, wantCode: codes.Unauthenticated},
		{name: "invalid parent", req: batchRequest(1, func(r *msgpb.BatchCreateWorkUnitsRequest) { r.Parent = "experiments/x" }), wantCode: codes.InvalidArgument},
		{name: "no requests", req: batchRequest(0, nil), wantCode: codes.InvalidArgument},
		{name: "experiment not found", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.FetchExperimentErr = status.Error(codes.NotFound, "missing")
			return st
		}, wantCode: codes.NotFound},
		{name: "experiment absent", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.Experiment = nil
			return st
		}, wantCode: codes.NotFound},
		{name: "experiment read failure", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.FetchExperimentErr = errors.New("spanner down")
			return st
		}, wantCode: codes.Internal},
		{name: "standard experiment", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.Experiment.ExperimentType = msgpb.Experiment_STANDARD
			return st
		}, wantCode: codes.Unimplemented},
		{name: "caller is not the study controller", storage: func() *batchStorage { return newBatchStorage("controller@p.iam.gserviceaccount.com") }, wantCode: codes.PermissionDenied},
		{name: "other caller with an invalid payload", storage: func() *batchStorage { return newBatchStorage("controller@p.iam.gserviceaccount.com") }, req: batchRequest(0, nil), wantCode: codes.PermissionDenied},
		{name: "other caller with a missing experiment", storage: func() *batchStorage {
			st := newBatchStorage("controller@p.iam.gserviceaccount.com")
			st.Experiment = nil
			return st
		}, wantCode: codes.PermissionDenied},
		{name: "other caller with a standard experiment", storage: func() *batchStorage {
			st := newBatchStorage("controller@p.iam.gserviceaccount.com")
			st.Experiment.ExperimentType = msgpb.Experiment_STANDARD
			return st
		}, wantCode: codes.PermissionDenied},
		{name: "no study controller configured", storage: func() *batchStorage { return newBatchStorage("") }, wantCode: codes.PermissionDenied},
		{name: "hpo component absent", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.ComponentRepository = &storage.MockComponentRepository{}
			return st
		}, wantCode: codes.PermissionDenied},
		{name: "component catalog failure", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.ComponentRepository = &storage.MockComponentRepository{GetActiveComponentErr: errors.New("catalog down")}
			return st
		}, wantCode: codes.Internal},
		{name: "parameters do not match the study", req: batchRequest(2, func(r *msgpb.BatchCreateWorkUnitsRequest) {
			r.Requests[1].WorkUnit.Parameters.Fields["momentum"] = r.Requests[1].WorkUnit.Parameters.Fields["dropout"]
		}), wantCode: codes.InvalidArgument, wantErrSub: "requests[1]"},
		{name: "missing trial ID", req: batchRequest(1, func(r *msgpb.BatchCreateWorkUnitsRequest) { r.Requests[0].WorkUnit.TrialId = "" }), wantCode: codes.InvalidArgument},
		{name: "unknown execution environment", opts: []testServerOpt{withConfig(&config.Config{DefaultExecutionEnvironment: "unknown"})}, wantCode: codes.Internal, wantErrSub: "requests[0]"},
		{name: "preemption protection while the flag is off", req: batchRequest(2, func(r *msgpb.BatchCreateWorkUnitsRequest) {
			r.Requests[1].WorkUnit.Executable = protectedExecutable(1)
		}), wantCode: codes.FailedPrecondition, wantErrSub: "requests[1]: preemption_protection is disabled on this cluster"},
		{name: "preemption protection on an ineligible spec", opts: []testServerOpt{withConfig(preemptionProtectionConfig(true))}, req: batchRequest(2, func(r *msgpb.BatchCreateWorkUnitsRequest) {
			r.Requests[1].WorkUnit.Executable = protectedExecutable(0)
		}), wantCode: codes.InvalidArgument, wantErrSub: "requests[1]: preemption_protection cannot be enabled"},
		{name: "storage failure", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.InsertWorkUnitsErr = errors.New("insert failed")
			return st
		}, wantCode: codes.Internal},
		{name: "duplicate trial ID preserved as AlreadyExists", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.InsertWorkUnitsErr = fmt.Errorf("duplicate trial_id: %w", grpcerr.ErrAlreadyExists)
			return st
		}, wantCode: codes.AlreadyExists},
		{name: "non-LAUNCHING study preserved as FailedPrecondition", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.Experiment.Status.LaunchState = msgpb.ExperimentStatus_COMPLETED
			return st
		}, wantCode: codes.FailedPrecondition},
		{name: "budget overshoot preserved as ResourceExhausted", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.Experiment.GetStudyConfig().MaxTrialBudget = 1
			st.Experiment.Status.ChildStateCounts = []*msgpb.ExperimentStatus_StateCount{
				{State: msgpb.WorkUnitStatus_COMPLETED, Count: 1},
			}
			return st
		}, wantCode: codes.ResourceExhausted},
		{name: "parallel cap overshoot preserved as ResourceExhausted", storage: func() *batchStorage {
			st := newBatchStorage("test@example.com")
			st.Experiment.GetStudyConfig().MaxParallelTrials = 1
			st.Experiment.Status.ChildStateCounts = []*msgpb.ExperimentStatus_StateCount{
				{State: msgpb.WorkUnitStatus_RUNNING, Count: 1},
			}
			return st
		}, wantCode: codes.ResourceExhausted},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			st := newBatchStorage("test@example.com")
			if tt.storage != nil {
				st = tt.storage()
			}
			actuator := &tq.FakeClient{}
			server := newBatchServer(t, st, actuator, tt.opts...)
			req := tt.req
			if req == nil {
				req = batchRequest(1, nil)
			}

			resp, err := server.BatchCreateWorkUnits(context.Background(), req)

			if status.Code(err) != tt.wantCode || resp != nil {
				t.Fatalf("BatchCreateWorkUnits() = (%v, %v), want code %v", resp, err, tt.wantCode)
			}
			if !strings.Contains(err.Error(), tt.wantErrSub) {
				t.Errorf("BatchCreateWorkUnits() = %v, want it to contain %q", err, tt.wantErrSub)
			}
			if len(st.InsertedWorkUnits) != 0 || actuator.EnqueueBatchCalls != 0 {
				t.Errorf("rejected request inserted %d work units and made %d enqueue calls, want none", len(st.InsertedWorkUnits), actuator.EnqueueBatchCalls)
			}
		})
	}
}

func TestBatchCreateWorkUnits_AcceptsEligiblePreemptionProtection(t *testing.T) {
	st := newBatchStorage("test@example.com")
	server := newBatchServer(t, st, &tq.FakeClient{}, withConfig(preemptionProtectionConfig(true)))
	req := batchRequest(2, func(r *msgpb.BatchCreateWorkUnitsRequest) {
		r.Requests[1].WorkUnit.Executable = protectedExecutable(1)
	})

	if _, err := server.BatchCreateWorkUnits(context.Background(), req); err != nil {
		t.Fatalf("BatchCreateWorkUnits() failed: %v", err)
	}

	var got []bool
	for _, wu := range st.InsertedWorkUnits {
		got = append(got, wu.GetExecutable().GetJobset().GetJobs()[0].GetPreemptionProtection())
	}
	if diff := cmp.Diff([]bool{false, true}, got); diff != "" {
		t.Errorf("inserted preemption_protection values mismatch (-want +got):\n%s", diff)
	}
}

func TestBatchCreateWorkUnits_ErrorsHideAuthorizationDetails(t *testing.T) {
	detailed := fmt.Errorf("component \"hpo\" has no valid studyControllerServiceAccount parameter: %w", workunit.ErrNotStudyController)
	if err := batchCreateError(detailed); err != workunit.ErrNotStudyController {
		t.Errorf("batchCreateError(%v) = %v, want exactly ErrNotStudyController", detailed, err)
	}
	unsupported := fmt.Errorf("experiment 123: %w", workunit.ErrBatchCreateRequiresStudy)
	if err := batchCreateError(unsupported); status.Code(err) != codes.Unimplemented {
		t.Errorf("batchCreateError(%v) code = %v, want Unimplemented", unsupported, status.Code(err))
	}
}

func TestBatchCreateWorkUnits_ExtraActuatorResultsIgnored(t *testing.T) {
	actuator := &tq.FakeClient{EnqueueBatchFunc: func(_ context.Context, tasks []tq.WorkUnitTask) []error {
		return append(make([]error, len(tasks)), errors.New("result for no task"))
	}}
	server := newBatchServer(t, newBatchStorage("test@example.com"), actuator)

	if _, err := server.BatchCreateWorkUnits(context.Background(), batchRequest(3, nil)); err != nil {
		t.Errorf("BatchCreateWorkUnits() = %v, want nil", err)
	}
}

// unschedulableMessage is the FATAL system message of a created STUDY trial that could not be
// scheduled, without its creation time. It intentionally omits any restart suggestion.
var unschedulableMessage = &msgpb.StructuredMessage{
	UserFacingText: studyUnschedulableText,
	Severity:       msgpb.StructuredMessage_FATAL,
	Source:         msgpb.StructuredMessage_XMANAGER_BACKEND,
}

// recordedSystemMessages returns the system messages of the work unit executions updated in st, by
// work unit ID.
func recordedSystemMessages(st *batchStorage) map[int64]*msgpb.StructuredMessage {
	got := make(map[int64]*msgpb.StructuredMessage, len(st.UpdatedWorkUnitExecutions))
	for wid, exec := range st.UpdatedWorkUnitExecutions {
		got[wid] = exec.GetStatus().GetSystemMessage()
	}
	return got
}

// checkCompensation checks that exactly the work units wantFATAL got the STUDY unschedulable
// message (without suggesting a restart), before any of their operations was stopped; that work
// units in wantFailed transitioned to FAILED with a complete_time while the rest stayed
// INITIALIZING without a complete_time; and that the last stopped operation, if wantStoppedWID is
// not 0, belongs to that work unit, is done and carries an Internal error.
func checkCompensation(t *testing.T, st *batchStorage, wantFATAL, wantFailed []int64, wantStopped int, wantStoppedWID int64) {
	t.Helper()
	if strings.Contains(strings.ToLower(unschedulableMessage.GetUserFacingText()), "restart") {
		t.Fatalf("STUDY unschedulable message %q must not suggest restarting", unschedulableMessage.GetUserFacingText())
	}
	want := make(map[int64]*msgpb.StructuredMessage, len(wantFATAL))
	failedSet := make(map[int64]bool, len(wantFailed))
	for _, wid := range wantFailed {
		failedSet[wid] = true
	}
	for _, wid := range wantFATAL {
		want[wid] = proto.Clone(unschedulableMessage).(*msgpb.StructuredMessage)
		want[wid].Parent = validator.ConstructWorkUnitName(123, wid)
	}
	ignoreTime := protocmp.IgnoreFields(&msgpb.StructuredMessage{}, "create_time")
	if diff := cmp.Diff(want, recordedSystemMessages(st), protocmp.Transform(), ignoreTime); diff != "" {
		t.Errorf("recorded system messages mismatch (-want +got):\n%s", diff)
	}
	for _, wid := range wantFATAL {
		exec := st.UpdatedWorkUnitExecutions[wid]
		wantState := msgpb.WorkUnitStatus_INITIALIZING
		wantComplete := false
		if failedSet[wid] {
			wantState = msgpb.WorkUnitStatus_FAILED
			wantComplete = true
		}
		if got := exec.GetStatus().GetState(); got != wantState {
			t.Errorf("work unit %d state = %v, want %v", wid, got, wantState)
		}
		if got := exec.GetCompleteTime() != nil; got != wantComplete {
			t.Errorf("work unit %d complete_time set = %t, want %t", wid, got, wantComplete)
		}
	}
	if st.UpdateWorkUnitOperationCalls != wantStopped {
		t.Errorf("stopped operations = %d, want %d", st.UpdateWorkUnitOperationCalls, wantStopped)
	}
	for _, wid := range wantFATAL {
		if fatal, stopped := st.fatalWhenStopped[wid]; stopped && !fatal {
			t.Errorf("operation of work unit %d was stopped before its FATAL message was persisted", wid)
		}
	}
	if wantStoppedWID == 0 {
		return
	}
	got := st.GotOperationUpdate
	if got == nil || got.WID != wantStoppedWID || !got.Operation.GetDone() || got.Operation.GetError().GetCode() != int32(codes.Internal) {
		t.Errorf("last operation update = %+v, want WID %d done with an Internal error", got, wantStoppedWID)
	}
}

func TestBatchCreateWorkUnits_PartialSchedulingFailure(t *testing.T) {
	definiteErr := fmt.Errorf("%w: signing failed", tq.ErrNotEnqueued)
	tests := []struct {
		name           string
		mutate         func(st *batchStorage, actuator *tq.FakeClient)
		wantTasks      int
		wantFailed     string
		wantFATAL      []int64
		wantStateFail  []int64
		wantStopped    int
		wantStoppedWID int64
	}{
		{
			name: "ambiguous redis error keeps state INITIALIZING",
			mutate: func(_ *batchStorage, actuator *tq.FakeClient) {
				actuator.EnqueueBatchErrs = []error{nil, errors.New("redis down"), nil}
			},
			wantTasks:  3,
			wantFailed: "1 of 3 work units were created but could not be scheduled: experiments/123/workUnits/5:",
			wantFATAL:  []int64{5}, wantStopped: 1, wantStoppedWID: 5,
		},
		{
			name: "definite enqueue error transitions work unit to FAILED",
			mutate: func(_ *batchStorage, actuator *tq.FakeClient) {
				actuator.EnqueueBatchErrs = []error{nil, definiteErr, nil}
			},
			wantTasks:     3,
			wantFailed:    "1 of 3 work units were created but could not be scheduled: experiments/123/workUnits/5:",
			wantFATAL:     []int64{5},
			wantStateFail: []int64{5},
			wantStopped:   1, wantStoppedWID: 5,
		},
		{
			name: "mixed definite and ambiguous errors only fail the definite work unit",
			mutate: func(_ *batchStorage, actuator *tq.FakeClient) {
				actuator.EnqueueBatchErrs = []error{definiteErr, errors.New("redis down"), nil}
			},
			wantTasks:     3,
			wantFailed:    "2 of 3 work units were created but could not be scheduled: experiments/123/workUnits/4, experiments/123/workUnits/5:",
			wantFATAL:     []int64{4, 5},
			wantStateFail: []int64{4},
			wantStopped:   2, wantStoppedWID: 5,
		},
		{
			name: "actuator answers fewer tasks than it was given",
			mutate: func(_ *batchStorage, actuator *tq.FakeClient) {
				actuator.EnqueueBatchFunc = func(context.Context, []tq.WorkUnitTask) []error { return []error{nil} }
			},
			wantTasks:  3,
			wantFailed: "2 of 3 work units were created but could not be scheduled: experiments/123/workUnits/5, experiments/123/workUnits/6:",
			wantFATAL:  []int64{5, 6}, wantStopped: 2, wantStoppedWID: 6,
		},
		{
			name: "created work unit name cannot be parsed",
			mutate: func(st *batchStorage, _ *tq.FakeClient) {
				st.NextWorkUnitID = -5
			},
			wantTasks:  0,
			wantFailed: "3 of 3 work units were created but could not be scheduled: experiments/123/workUnits/-5, experiments/123/workUnits/-4, experiments/123/workUnits/-3:",
			wantFATAL:  nil, wantStopped: 0,
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			st := newBatchStorage("test@example.com")
			actuator := &tq.FakeClient{}
			tt.mutate(st, actuator)
			server := newBatchServer(t, st, actuator)

			_, err := server.BatchCreateWorkUnits(context.Background(), batchRequest(3, nil))

			if !errors.Is(err, grpcerr.ErrInternal) || !strings.Contains(err.Error(), tt.wantFailed) {
				t.Errorf("BatchCreateWorkUnits() = %v, want Internal containing %q", err, tt.wantFailed)
			}
			if actuator.EnqueueBatchCalls != 1 || len(actuator.EnqueuedTasks) != tt.wantTasks {
				t.Errorf("enqueue batch calls = %d, tasks = %d; want 1, %d", actuator.EnqueueBatchCalls, len(actuator.EnqueuedTasks), tt.wantTasks)
			}
			checkCompensation(t, st, tt.wantFATAL, tt.wantStateFail, tt.wantStopped, tt.wantStoppedWID)
		})
	}
}

func TestBatchCreateWorkUnits_OperationInsertFailureAbortsBeforeEnqueue(t *testing.T) {
	st := newBatchStorage("test@example.com")
	st.operationErrs = map[string]error{"experiments/123/workUnits/6": errors.New("operation write failed")}
	actuator := &tq.FakeClient{}
	resp, err := newBatchServer(t, st, actuator).BatchCreateWorkUnits(context.Background(), batchRequest(3, nil))
	if resp != nil || status.Code(err) != codes.Internal || actuator.EnqueueBatchCalls != 0 || st.UpdateWorkUnitOperationCalls != 0 {
		t.Fatalf("got (%v, %v, enqueues=%d, stopped=%d), want Internal with 0 enqueues and 0 stops", resp, err, actuator.EnqueueBatchCalls, st.UpdateWorkUnitOperationCalls)
	}

	t.Run("mismatched operations slice fails created work units and closes recorded ops", func(t *testing.T) {
		st := newBatchStorage("test@example.com")
		wu1 := &msgpb.WorkUnit{
			Name: validator.ConstructWorkUnitName(123, 4),
			CurrentWorkUnitExecution: &msgpb.WorkUnitExecution{
				Name:   validator.ConstructWorkUnitExecutionName(123, 4, 1),
				Status: &msgpb.WorkUnitStatus{State: msgpb.WorkUnitStatus_INITIALIZING},
			},
		}
		wu2 := &msgpb.WorkUnit{
			Name: validator.ConstructWorkUnitName(123, 5),
			CurrentWorkUnitExecution: &msgpb.WorkUnitExecution{
				Name:   validator.ConstructWorkUnitExecutionName(123, 5, 1),
				Status: &msgpb.WorkUnitStatus{State: msgpb.WorkUnitStatus_INITIALIZING},
			},
		}
		st.workUnits = map[int64]*msgpb.WorkUnit{4: wu1, 5: wu2}
		op1 := &lropb.Operation{Name: validator.ConstructOperationName(123, 4, "00000004-0000-0000-0000-000000000000")}
		act := &tq.FakeClient{}

		err := newBatchServer(t, st, act).WorkUnitHandler.actuateCreatedWorkUnits(
			context.Background(), 123, msgpb.Priority_HIGH, []*msgpb.WorkUnit{wu1, wu2}, []*lropb.Operation{op1}, "test@example.com",
		)
		if !errors.Is(err, grpcerr.ErrInternal) {
			t.Errorf("actuateCreatedWorkUnits(mismatched ops) = %v, want %v", err, grpcerr.ErrInternal)
		}
		if act.EnqueueBatchCalls != 0 {
			t.Errorf("enqueue batch calls = %d, want 0", act.EnqueueBatchCalls)
		}
		checkCompensation(t, st, []int64{4, 5}, []int64{4, 5}, 1, 4)
	})

	t.Run("extra operations beyond created work units are also closed", func(t *testing.T) {
		st := newBatchStorage("test@example.com")
		wu1 := &msgpb.WorkUnit{
			Name: validator.ConstructWorkUnitName(123, 4),
			CurrentWorkUnitExecution: &msgpb.WorkUnitExecution{
				Name:   validator.ConstructWorkUnitExecutionName(123, 4, 1),
				Status: &msgpb.WorkUnitStatus{State: msgpb.WorkUnitStatus_INITIALIZING},
			},
		}
		st.workUnits = map[int64]*msgpb.WorkUnit{4: wu1}
		op1 := &lropb.Operation{Name: validator.ConstructOperationName(123, 4, "00000004-0000-0000-0000-000000000000")}
		op2 := &lropb.Operation{Name: validator.ConstructOperationName(123, 5, "00000005-0000-0000-0000-000000000000")}
		act := &tq.FakeClient{}

		err := newBatchServer(t, st, act).WorkUnitHandler.actuateCreatedWorkUnits(
			context.Background(), 123, msgpb.Priority_HIGH, []*msgpb.WorkUnit{wu1}, []*lropb.Operation{op1, op2}, "test@example.com",
		)
		if !errors.Is(err, grpcerr.ErrInternal) {
			t.Errorf("actuateCreatedWorkUnits(extra ops) = %v, want %v", err, grpcerr.ErrInternal)
		}
		checkCompensation(t, st, []int64{4}, []int64{4}, 2, 5)
	})

	t.Run("nil operation entry fails that work unit and enqueues remaining work units", func(t *testing.T) {
		st := newBatchStorage("test@example.com")
		wu1 := &msgpb.WorkUnit{
			Name: validator.ConstructWorkUnitName(123, 4),
			CurrentWorkUnitExecution: &msgpb.WorkUnitExecution{
				Name:   validator.ConstructWorkUnitExecutionName(123, 4, 1),
				Status: &msgpb.WorkUnitStatus{State: msgpb.WorkUnitStatus_INITIALIZING},
			},
		}
		wu2 := &msgpb.WorkUnit{
			Name: validator.ConstructWorkUnitName(123, 5),
			CurrentWorkUnitExecution: &msgpb.WorkUnitExecution{
				Name:   validator.ConstructWorkUnitExecutionName(123, 5, 1),
				Status: &msgpb.WorkUnitStatus{State: msgpb.WorkUnitStatus_INITIALIZING},
			},
		}
		st.workUnits = map[int64]*msgpb.WorkUnit{4: wu1, 5: wu2}
		op2 := &lropb.Operation{Name: validator.ConstructOperationName(123, 5, "00000005-0000-0000-0000-000000000000")}
		act := &tq.FakeClient{}

		err := newBatchServer(t, st, act).WorkUnitHandler.actuateCreatedWorkUnits(
			context.Background(), 123, msgpb.Priority_HIGH, []*msgpb.WorkUnit{wu1, wu2}, []*lropb.Operation{nil, op2}, "test@example.com",
		)
		if !errors.Is(err, grpcerr.ErrInternal) {
			t.Errorf("actuateCreatedWorkUnits(nil op) = %v, want %v", err, grpcerr.ErrInternal)
		}
		if act.EnqueueBatchCalls != 1 || len(act.EnqueuedTasks) != 1 || act.EnqueuedTasks[0].OperationName != op2.GetName() {
			t.Errorf("enqueued tasks = %+v, want only work unit 5", act.EnqueuedTasks)
		}
		checkCompensation(t, st, []int64{4}, []int64{4}, 0, 0)
	})
}

func TestBatchCreateWorkUnits_CompensatesAfterCallerCancels(t *testing.T) {
	tests := []struct {
		name          string
		enqueueErr    func(ctx context.Context) error
		wantStateFail []int64
	}{
		{
			name:       "ambiguous cancellation keeps INITIALIZING",
			enqueueErr: func(ctx context.Context) error { return ctx.Err() },
		},
		{
			name:          "definite cancellation transitions to FAILED",
			enqueueErr:    func(ctx context.Context) error { return fmt.Errorf("%w: %w", tq.ErrNotEnqueued, ctx.Err()) },
			wantStateFail: []int64{4, 5, 6},
		},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			st := newBatchStorage("test@example.com")
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			// The caller cancels the RPC during the enqueue, after the work units were committed: none of
			// them can be enqueued, and all of them must still be compensated.
			actuator := &tq.FakeClient{EnqueueBatchFunc: func(ctx context.Context, tasks []tq.WorkUnitTask) []error {
				cancel()
				errs := make([]error, len(tasks))
				for i := range errs {
					errs[i] = tt.enqueueErr(ctx)
				}
				return errs
			}}
			server := newBatchServer(t, st, actuator)

			_, err := server.BatchCreateWorkUnits(ctx, batchRequest(3, nil))

			wantFailed := "3 of 3 work units were created but could not be scheduled: experiments/123/workUnits/4, experiments/123/workUnits/5, experiments/123/workUnits/6:"
			if !errors.Is(err, grpcerr.ErrInternal) || !strings.Contains(err.Error(), wantFailed) {
				t.Errorf("BatchCreateWorkUnits() = %v, want Internal containing %q", err, wantFailed)
			}
			checkCompensation(t, st, []int64{4, 5, 6}, tt.wantStateFail, 3, 6)
		})
	}
}

func TestCompensateFailedWorkUnits_UnknownIDSkipsStatusUpdate(t *testing.T) {
	tests := []struct {
		name           string
		operation      *lropb.Operation
		wantStopped    int
		wantStoppedWID int64
	}{
		{name: "without operation", wantStopped: 0},
		{name: "with operation", operation: &lropb.Operation{Name: validator.ConstructOperationName(123, 4, "00000004-0000-0000-0000-000000000000")}, wantStopped: 1, wantStoppedWID: 4},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			st := newBatchStorage("test@example.com")
			server := newBatchServer(t, st, &tq.FakeClient{})
			// The execution name parses, so only the unknown ID (0) prevents a status update.
			failed := failedWorkUnit{
				createdWorkUnit: createdWorkUnit{
					wu: &msgpb.WorkUnit{
						Name:                     "experiments/123/workUnits/invalid",
						CurrentWorkUnitExecution: &msgpb.WorkUnitExecution{Name: validator.ConstructWorkUnitExecutionName(123, 4, 1)},
					},
					operation: tt.operation,
				},
				cause: errors.New("name does not parse"),
			}

			got := server.WorkUnitHandler.compensateFailedWorkUnits(context.Background(), 123, []failedWorkUnit{failed})

			if diff := cmp.Diff([]string{"experiments/123/workUnits/invalid"}, got); diff != "" {
				t.Errorf("compensateFailedWorkUnits() names mismatch (-want +got):\n%s", diff)
			}
			if st.txCalls != 0 {
				t.Errorf("status update transactions = %d, want 0 for a work unit without an ID", st.txCalls)
			}
			checkCompensation(t, st, nil, nil, tt.wantStopped, tt.wantStoppedWID)
		})
	}
}
