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
	"time"

	lropb "cloud.google.com/go/longrunning/autogen/longrunningpb"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	msgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage"
	tq "xmanager_cloud/internal/task_queue"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

// batchActuationCleanupTimeout bounds the compensation of created work units that could not be
// scheduled, which runs even after the caller cancels the RPC.
const batchActuationCleanupTimeout = 10 * time.Second

// BatchCreateWorkUnits creates the trials of a STUDY experiment for the study controller: it
// validates every work unit against the study config, persists all of them in one transaction,
// records one creation operation per work unit, and enqueues their creation tasks in one round trip.
func (h *WorkUnitHandler) BatchCreateWorkUnits(ctx context.Context, req *msgpb.BatchCreateWorkUnitsRequest) (*msgpb.BatchCreateWorkUnitsResponse, error) {
	ctx = logging.InjectOperation(ctx, "")
	logging.Info(ctx, "Batch create work units", "parent", req.GetParent(), "count", len(req.GetRequests()))

	// 1-3. Authenticate the caller, validate the parent, and require the study controller.
	xid, email, err := h.authorizeStudyController(ctx, req.GetParent())
	if err != nil {
		return nil, err
	}
	ctx = logging.WithExperimentName(ctx, req.GetParent())

	// 4. Only STUDY experiments are supported.
	exp, err := h.fetchBatchCreateParent(ctx, xid)
	if err != nil {
		return nil, err
	}

	// 5. Validate the request.
	if _, err := validator.ValidateBatchCreateWorkUnitsRequest(req); err != nil {
		logging.Warn(ctx, "BatchCreateWorkUnits validation failed", "error", err)
		return nil, fmt.Errorf("BatchCreateWorkUnits validation failed: %w", err)
	}

	// 6. Validate the trial fields and preemption protection eligibility, and assemble each work unit.
	wus, err := h.assembleStudyTrials(ctx, xid, exp.GetStudyConfig(), req.GetRequests())
	if err != nil {
		return nil, err
	}

	// 7. Persist all work units and their creation operations in one transaction.
	created, operations, err := workunit.BatchCreateWorkUnits(ctx, h.storage, xid, email, wus)
	if err != nil {
		return nil, batchCreateError(err)
	}

	// 8. Enqueue the creation tasks for the committed work units.
	if err := h.actuateCreatedWorkUnits(ctx, xid, exp.GetPriority(), created, operations, email); err != nil {
		return nil, err
	}
	logging.Info(ctx, "Batch created work units", "count", len(created))
	return &msgpb.BatchCreateWorkUnitsResponse{WorkUnits: created}, nil
}

// authorizeStudyController authenticates the caller, validates the parent experiment name, and
// requires the caller to be the study controller. It runs before the experiment is read or the
// payload is validated, so that other callers learn nothing about either; BatchCreateWorkUnits
// repeats the authorization inside the creation transaction.
func (h *WorkUnitHandler) authorizeStudyController(ctx context.Context, parent string) (int64, string, error) {
	email, _, err := h.auth.AuthenticateUserFromContext(ctx)
	if err != nil {
		return 0, "", err
	}
	xid, err := validator.ValidateExperimentName(parent)
	if err != nil {
		logging.Warn(ctx, "Failed to validate experiment name", "error", err)
		return 0, "", fmt.Errorf("parent must be in the format experiments/{xid}: %v: %w", err, grpcerr.ErrInvalidArgument)
	}
	if err := workunit.AuthorizeStudyController(ctx, h.storage.Components(), email); err != nil {
		logging.Warn(ctx, "BatchCreateWorkUnits authorization failed", "user", email, "error", err)
		return 0, "", batchCreateError(err)
	}
	return xid, email, nil
}

// fetchBatchCreateParent reads experiment xid and requires it to be a STUDY.
func (h *WorkUnitHandler) fetchBatchCreateParent(ctx context.Context, xid int64) (*msgpb.Experiment, error) {
	exp, err := h.storage.FetchExperiment(ctx, xid)
	if status.Code(err) == codes.NotFound || (err == nil && exp == nil) {
		return nil, fmt.Errorf("experiment %d not found: %w", xid, grpcerr.ErrNotFound)
	}
	if err != nil {
		logging.Error(ctx, "Failed to fetch experiment", "error", err)
		return nil, fmt.Errorf("failed to fetch experiment: %v: %w", err, grpcerr.ErrInternal)
	}
	if exp.GetExperimentType() != msgpb.Experiment_STUDY {
		return nil, fmt.Errorf("experiment %d is %v: %w", xid, exp.GetExperimentType(), workunit.ErrBatchCreateRequiresStudy)
	}
	return exp, nil
}

// assembleStudyTrials validates the trial fields of each requested work unit against cfg and its
// preemption protection eligibility, and returns copies assembled for creation in experiment xid.
func (h *WorkUnitHandler) assembleStudyTrials(ctx context.Context, xid int64, cfg *msgpb.StudyConfig, reqs []*msgpb.CreateWorkUnitRequest) ([]*msgpb.WorkUnit, error) {
	wus := make([]*msgpb.WorkUnit, len(reqs))
	for i, req := range reqs {
		if err := validator.ValidateWorkUnitTrialFields(req.GetWorkUnit(), cfg); err != nil {
			logging.Warn(ctx, "BatchCreateWorkUnits validation failed", "index", i, "error", err)
			return nil, fmt.Errorf("BatchCreateWorkUnits validation failed: requests[%d]: %w", i, err)
		}
		if err := validator.ValidatePreemptionProtection(req.GetWorkUnit().GetExecutable().GetJobset(), h.cfg.FeatureFlags.PreemptionProtectionEnabled); err != nil {
			logging.Warn(ctx, "BatchCreateWorkUnits validation failed", "index", i, "error", err)
			return nil, fmt.Errorf("BatchCreateWorkUnits validation failed: requests[%d]: %w", i, err)
		}
		wu, err := h.assembleNewWorkUnit(ctx, xid, 0, proto.Clone(req.GetWorkUnit()).(*msgpb.WorkUnit))
		if err != nil {
			return nil, fmt.Errorf("requests[%d]: %w", i, err)
		}
		wus[i] = wu
	}
	return wus, nil
}

// batchCreateError reports err to the client: an authorization failure without the configuration
// details it was logged with, unsupported experiment type and commit-safety rejections
// (AlreadyExists, FailedPrecondition, ResourceExhausted) as is, and every other failure as
// Internal.
func batchCreateError(err error) error {
	if errors.Is(err, workunit.ErrNotStudyController) {
		return workunit.ErrNotStudyController
	}
	if errors.Is(err, workunit.ErrBatchCreateRequiresStudy) ||
		errors.Is(err, grpcerr.ErrAlreadyExists) ||
		errors.Is(err, grpcerr.ErrFailedPrecondition) ||
		errors.Is(err, grpcerr.ErrResourceExhausted) {
		return fmt.Errorf("BatchCreateWorkUnits rejected: %w", err)
	}
	return fmt.Errorf("failed to batch create work units: %v: %w", err, grpcerr.ErrInternal)
}

// actuateCreatedWorkUnits enqueues the creation tasks of created work units (whose operations were
// already committed in the creation transaction) in one round trip. Work units whose task cannot be
// enqueued are compensated (see compensateFailedWorkUnits) and named in the returned Internal error.
func (h *WorkUnitHandler) actuateCreatedWorkUnits(ctx context.Context, xid int64, priority msgpb.Priority, created []*msgpb.WorkUnit, operations []*lropb.Operation, email string) error {
	if len(operations) != len(created) {
		mismatchErr := fmt.Errorf("mismatch between created work units (%d) and operations (%d): %w", len(created), len(operations), grpcerr.ErrInternal)
		h.compensateMismatchedOperations(ctx, xid, created, operations, mismatchErr)
		return mismatchErr
	}
	var failed []failedWorkUnit
	var queued []createdWorkUnit
	for i, wu := range created {
		cwu := createdWorkUnit{wu: wu, operation: operations[i]}
		_, wid, err := validator.ValidateWorkUnitName(wu.GetName())
		if err != nil {
			failed = append(failed, failedWorkUnit{createdWorkUnit: cwu, cause: fmt.Errorf("failed to validate work unit name: %w", err), definite: true})
			continue
		}
		cwu.wid = wid
		if cwu.operation == nil {
			failed = append(failed, failedWorkUnit{createdWorkUnit: cwu, cause: errors.New("creation operation was not recorded"), definite: true})
			continue
		}
		queued = append(queued, cwu)
	}
	tasks := make([]tq.WorkUnitTask, len(queued))
	for i, cwu := range queued {
		tasks[i] = tq.WorkUnitTask{Target: cwu.wu.GetCurrentWorkUnitExecution().GetName(), WorkUnit: cwu.wu, Action: tq.CreateAction(priority, email), OperationName: cwu.operation.GetName()}
	}
	results := h.actuator.EnqueueWorkUnitTasks(ctx, tasks)
	for i, cwu := range queued {
		if err := enqueueResult(results, i); err != nil {
			failed = append(failed, failedWorkUnit{createdWorkUnit: cwu, cause: err, definite: errors.Is(err, tq.ErrNotEnqueued)})
		}
	}
	if len(failed) == 0 {
		return nil
	}
	names := h.compensateFailedWorkUnits(ctx, xid, failed)
	return fmt.Errorf("%d of %d work units were created but could not be scheduled: %s: %w", len(failed), len(created), strings.Join(names, ", "), grpcerr.ErrInternal)
}

// compensateMismatchedOperations compensates all created work units as definitely unschedulable
// when the committed operations slice does not match created, and closes any recorded operations
// under a shared bounded cleanup context.
func (h *WorkUnitHandler) compensateMismatchedOperations(ctx context.Context, xid int64, created []*msgpb.WorkUnit, operations []*lropb.Operation, cause error) {
	cleanupCtx, cancel := boundedCompensationContext(ctx, batchActuationCleanupTimeout)
	defer cancel()
	failed := make([]failedWorkUnit, len(created))
	for i, wu := range created {
		var op *lropb.Operation
		if i < len(operations) {
			op = operations[i]
		}
		_, wid, _ := validator.ValidateWorkUnitName(wu.GetName())
		failed[i] = failedWorkUnit{
			createdWorkUnit: createdWorkUnit{wu: wu, wid: wid, operation: op},
			cause:           cause,
			definite:        true,
		}
	}
	h.compensateFailedWorkUnits(cleanupCtx, xid, failed)
	for i := len(created); i < len(operations); i++ {
		if operations[i] != nil {
			h.stopOperationOnError(cleanupCtx, operations[i], cause)
		}
	}
}

// enqueueResult returns the enqueue error of task i from results. A task without a result fails
// rather than being assumed enqueued; results beyond the tasks are ignored by the caller.
func enqueueResult(results []error, i int) error {
	if i >= len(results) {
		return errors.New("no response from actuator")
	}
	return results[i]
}

// createdWorkUnit is a created work unit with its ID and creation operation, if any.
type createdWorkUnit struct {
	wu        *msgpb.WorkUnit
	wid       int64
	operation *lropb.Operation
}

// failedWorkUnit is a created work unit that could not be scheduled because of cause. When
// definite is true, scheduling failed before reaching the task queue, so compensation transitions
// the execution to FAILED; when false, the enqueue outcome is ambiguous and only the FATAL system
// message is recorded.
type failedWorkUnit struct {
	createdWorkUnit
	cause    error
	definite bool
}

// compensateFailedWorkUnits records a FATAL system message (and transitions definitely unscheduled
// work units to FAILED) on every failed work unit whose ID and execution name are known, in a
// single write, and then stops the operation of every failed work unit that has one. It runs under
// a cleanup context detached from ctx, so that a cancelled RPC still compensates the work units it
// already committed. The status write goes first, so that slow per-work-unit operation stops cannot
// use up the cleanup budget before it. It returns the names of the failed work units.
func (h *WorkUnitHandler) compensateFailedWorkUnits(ctx context.Context, xid int64, failed []failedWorkUnit) []string {
	cleanupCtx, cancel := boundedCompensationContext(ctx, batchActuationCleanupTimeout)
	defer cancel()
	names := make([]string, len(failed))
	var updates []*storage.WorkUnitExecutionUpdate
	for i, f := range failed {
		names[i] = f.wu.GetName()
		logging.Error(ctx, "Failed to schedule created work unit", "name", names[i], "error", f.cause)
		if update := unschedulableUpdateOf(ctx, f); update != nil {
			updates = append(updates, update)
		}
	}
	if len(updates) > 0 {
		if _, err := h.workUnitUpdater.UpdateWorkUnitExecutions(cleanupCtx, xid, updates); err != nil {
			logging.Error(ctx, "Failed to mark work units unschedulable", "count", len(updates), "error", err)
		}
	}
	for _, f := range failed {
		if f.operation != nil {
			h.stopOperationOnError(cleanupCtx, f.operation, fmt.Errorf("failed to enqueue work unit for scheduling: %v: %w", f.cause, grpcerr.ErrInternal))
		}
	}
	return names
}

// unschedulableUpdateOf returns the FATAL status update of f (with a transition to FAILED when
// f.definite is true), or nil when its ID is unknown or its execution name is invalid, which is
// logged.
func unschedulableUpdateOf(ctx context.Context, f failedWorkUnit) *storage.WorkUnitExecutionUpdate {
	if f.wid == 0 {
		return nil
	}
	update, err := newUnschedulableUpdate(f.wid, f.wu, studyUnschedulableText, f.definite)
	if err != nil {
		logging.Error(ctx, "Failed to mark work unit unschedulable", "name", f.wu.GetName(), "error", err)
		return nil
	}
	return update
}
