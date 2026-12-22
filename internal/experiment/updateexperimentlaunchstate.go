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

package experiment

import (
	"context"
	"fmt"
	"time"

	"github.com/kylelemons/godebug/diff"
	"google.golang.org/protobuf/encoding/prototext"
	"google.golang.org/protobuf/proto"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/state"
	"xmanager_cloud/internal/validator"
	"xmanager_cloud/internal/workunit"
)

var (
	// ErrStudyLaunchCompletionForbidden is returned when a non-study-controller caller
	// attempts to transition a STUDY experiment's launch state to COMPLETED.
	ErrStudyLaunchCompletionForbidden = fmt.Errorf("only the study controller may mark a study experiment launch as COMPLETED: %w", grpcerr.ErrFailedPrecondition)

	// ErrStudyControllerNonStudyExperiment is returned when the study controller attempts
	// to update the launch state of a non-STUDY experiment.
	ErrStudyControllerNonStudyExperiment = fmt.Errorf("study controller is only authorized to update launch state of STUDY experiments: %w", grpcerr.ErrPermissionDenied)

	// ErrStudyAlreadyFailed is returned when the study controller attempts to mark a
	// STUDY experiment as COMPLETED after it has already transitioned to FAILED.
	ErrStudyAlreadyFailed = fmt.Errorf("cannot mark a FAILED study experiment as COMPLETED: %w", grpcerr.ErrFailedPrecondition)
)

// UpdateExperimentLaunchState updates the launch state of an experiment.
func UpdateExperimentLaunchState(ctx context.Context, txRunner storage.TransactionRunner, xid int64, launchState essmsgpb.ExperimentStatus_LaunchState) (*essmsgpb.Experiment, error) {
	return updateExperimentLaunchState(ctx, txRunner, xid, launchState, false)
}

// UpdateExperimentLaunchStateForStudyController updates the launch state of a STUDY experiment to
// COMPLETED on behalf of the study controller, returning the existing experiment idempotently if it
// is already COMPLETED.
func UpdateExperimentLaunchStateForStudyController(ctx context.Context, txRunner storage.TransactionRunner, xid int64, launchState essmsgpb.ExperimentStatus_LaunchState) (*essmsgpb.Experiment, error) {
	if launchState != essmsgpb.ExperimentStatus_COMPLETED {
		return nil, fmt.Errorf("study controller may only set launch state to COMPLETED, got %v: %w", launchState, grpcerr.ErrPermissionDenied)
	}
	return updateExperimentLaunchState(ctx, txRunner, xid, launchState, true)
}

func updateExperimentLaunchState(ctx context.Context, txRunner storage.TransactionRunner, xid int64, launchState essmsgpb.ExperimentStatus_LaunchState, isStudyController bool) (*essmsgpb.Experiment, error) {
	ctx = logging.WithExperimentName(ctx, validator.ConstructExperimentName(xid))
	logging.Info(ctx, "Update experiment launch state", "launchState", launchState)

	if launchState != essmsgpb.ExperimentStatus_COMPLETED && launchState != essmsgpb.ExperimentStatus_FAILED {
		return nil, fmt.Errorf("invalid target launch state %v, must be COMPLETED or FAILED: %w", launchState, grpcerr.ErrInvalidArgument)
	}

	var currentExp *essmsgpb.Experiment
	var updatedExp *essmsgpb.Experiment
	var idempotent bool
	err := txRunner.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		var err error

		// 1. Read the existing ExperimentStatus from storage.
		updatedExp, err = tx.Experiments.FetchExperiment(ctx, xid)
		if err != nil {
			return err
		}

		currentExp = proto.Clone(updatedExp).(*essmsgpb.Experiment)

		if isStudyController {
			if updatedExp.GetExperimentType() != essmsgpb.Experiment_STUDY {
				return fmt.Errorf("experiment %d has type %v: %w", xid, updatedExp.GetExperimentType(), ErrStudyControllerNonStudyExperiment)
			}
			switch updatedExp.GetStatus().GetLaunchState() {
			case essmsgpb.ExperimentStatus_COMPLETED:
				idempotent = true
				return nil
			case essmsgpb.ExperimentStatus_FAILED:
				return fmt.Errorf("experiment %d is already FAILED: %w", xid, ErrStudyAlreadyFailed)
			case essmsgpb.ExperimentStatus_LAUNCHING:
			default:
				return fmt.Errorf("experiment launch state is %v, want LAUNCHING: %w", updatedExp.GetStatus().GetLaunchState(), grpcerr.ErrFailedPrecondition)
			}
		} else {
			if updatedExp.GetExperimentType() == essmsgpb.Experiment_STUDY && launchState == essmsgpb.ExperimentStatus_COMPLETED {
				return fmt.Errorf("experiment %d is a study: %w", xid, ErrStudyLaunchCompletionForbidden)
			}
			if updatedExp.GetStatus().GetLaunchState() != essmsgpb.ExperimentStatus_LAUNCHING {
				return fmt.Errorf("experiment launch state is %v, want LAUNCHING: %w", updatedExp.GetStatus().GetLaunchState(), grpcerr.ErrFailedPrecondition)
			}
		}

		// 2. Update the experiment status and timestamps.
		updatedExp.Status.LaunchState = launchState
		updatedExp.Status.UpdateTime = timestamppb.New(time.Now())
		updatedExp.UpdateTime = updatedExp.Status.UpdateTime

		// 3. Figure out what the new ACTIVE state should be.
		updatedExp, err = state.UpdateExperimentActiveState(updatedExp)
		if err != nil {
			logging.Error(ctx, "Failed to update experiment active state", "error", err)
			return err
		}

		// 4. Add a status message based on the launch state.
		var newStructuredMessage *essmsgpb.StructuredMessage
		if updatedExp.GetStatus().GetLaunchState() == essmsgpb.ExperimentStatus_FAILED {
			newStructuredMessage = experimentMessageOnLaunchFailure(updatedExp)
		} else {
			newStructuredMessage = experimentMessageOnLaunchSuccess(updatedExp)
		}

		if state.ShouldStatusMessageSupercede(ctx, updatedExp.Status.StructuredStatusMessage, newStructuredMessage) {
			updatedExp.Status.StructuredStatusMessage = newStructuredMessage
		}

		if err := workunit.RecordStatusMessageHistory(ctx, tx.StatusMessages, xid, nil, nil, currentExp.GetStatus().GetStructuredStatusMessage(), updatedExp.GetStatus().GetStructuredStatusMessage()); err != nil {
			return fmt.Errorf("failed to save status message history: %w", err)
		}

		// 5. Buffer a write mutation for the experiment row.
		return tx.Experiments.UpdateExperimentStatus(ctx, updatedExp)
	})
	if err != nil {
		logging.Error(ctx, "Failed to update experiment launch state", "error", err)
		return nil, err
	}
	if idempotent {
		logging.Info(ctx, "Study experiment launch state already COMPLETED; returning idempotently", "experiment", updatedExp)
		return updatedExp, nil
	}

	protoDiff := diff.Diff(prototext.Format(currentExp), prototext.Format(updatedExp))
	logging.Info(ctx, fmt.Sprintf("Updated Experiment launch state: %s", protoDiff), "updatedExperiment", updatedExp)

	return updatedExp, nil
}

func experimentMessageOnLaunchFailure(exp *essmsgpb.Experiment) *essmsgpb.StructuredMessage {
	return &essmsgpb.StructuredMessage{
		Parent:         exp.GetName(),
		Severity:       essmsgpb.StructuredMessage_FATAL,
		Source:         essmsgpb.StructuredMessage_XMANAGER_CLIENT,
		UserFacingText: "Experiment failed to launch.",
		CreateTime:     exp.Status.UpdateTime,
	}
}

func experimentMessageOnLaunchSuccess(exp *essmsgpb.Experiment) *essmsgpb.StructuredMessage {
	return &essmsgpb.StructuredMessage{
		Parent:         exp.GetName(),
		Severity:       essmsgpb.StructuredMessage_DEBUG,
		Source:         essmsgpb.StructuredMessage_XMANAGER_CLIENT,
		UserFacingText: "Experiment launched successfully.",
		CreateTime:     exp.Status.UpdateTime,
	}
}
