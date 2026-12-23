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

	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/validator"
)

var (
	// ErrCompleteFinalizationNonStudy is returned when CompleteStudyFinalization is called on a
	// non-STUDY experiment.
	ErrCompleteFinalizationNonStudy = fmt.Errorf("CompleteStudyFinalization is only supported on STUDY experiments: %w", grpcerr.ErrPermissionDenied)

	// ErrCompleteFinalizationPrecondition is returned when CompleteStudyFinalization is called
	// before the study is INACTIVE with launch_state COMPLETED.
	ErrCompleteFinalizationPrecondition = fmt.Errorf("study must be INACTIVE with launch_state COMPLETED before completing finalization: %w", grpcerr.ErrFailedPrecondition)
)

// CompleteStudyFinalization clears study_finalization_pending for a STUDY experiment whose launch
// has completed and whose child work units are all terminal (INACTIVE). It is idempotent when
// study_finalization_pending is already false.
func CompleteStudyFinalization(ctx context.Context, txRunner storage.TransactionRunner, xid int64) (*essmsgpb.Experiment, error) {
	ctx = logging.WithExperimentName(ctx, validator.ConstructExperimentName(xid))
	logging.Info(ctx, "Completing study finalization")

	var updatedExp *essmsgpb.Experiment
	var idempotent bool
	err := txRunner.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		var err error
		updatedExp, err = tx.Experiments.FetchExperiment(ctx, xid)
		if err != nil {
			return err
		}
		if err := validateCompleteStudyFinalization(xid, updatedExp); err != nil {
			return err
		}
		if !updatedExp.GetStatus().GetStudyFinalizationPending() {
			idempotent = true
			return nil
		}
		now := timestamppb.New(time.Now())
		updatedExp.Status.StudyFinalizationPending = false
		updatedExp.Status.UpdateTime = now
		updatedExp.UpdateTime = now
		return tx.Experiments.UpdateExperimentStatus(ctx, updatedExp)
	})
	if err != nil {
		logging.Error(ctx, "Failed to complete study finalization", "error", err)
		return nil, err
	}
	if idempotent {
		logging.Info(ctx, "Study finalization already completed; returning idempotently")
		return updatedExp, nil
	}
	logging.Info(ctx, "Completed study finalization", "updatedExperiment", updatedExp)
	return updatedExp, nil
}

func validateCompleteStudyFinalization(xid int64, exp *essmsgpb.Experiment) error {
	if exp.GetExperimentType() != essmsgpb.Experiment_STUDY {
		return fmt.Errorf("experiment %d has type %v: %w", xid, exp.GetExperimentType(), ErrCompleteFinalizationNonStudy)
	}
	st := exp.GetStatus()
	if st.GetActiveState() != essmsgpb.ExperimentStatus_INACTIVE || st.GetLaunchState() != essmsgpb.ExperimentStatus_COMPLETED {
		return fmt.Errorf("experiment %d has active_state=%v, launch_state=%v: %w", xid, st.GetActiveState(), st.GetLaunchState(), ErrCompleteFinalizationPrecondition)
	}
	return nil
}
