// Copyright 2025 Google LLC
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
package experiment_test

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/spanner"
	"xmanager_cloud/internal/storage/spanner/emulator"
	"xmanager_cloud/internal/storage/state"
	"xmanager_cloud/internal/validator"
)

func TestUpdateExperimentLaunchState_Success(t *testing.T) {
	testCases := []struct {
		name          string
		targetState   essmsgpb.ExperimentStatus_LaunchState
		wantStateCode essmsgpb.ExperimentStatus_LaunchState
	}{
		{
			name:          "update_to_completed",
			targetState:   essmsgpb.ExperimentStatus_COMPLETED,
			wantStateCode: essmsgpb.ExperimentStatus_COMPLETED,
		},
		{
			name:          "update_to_failed",
			targetState:   essmsgpb.ExperimentStatus_FAILED,
			wantStateCode: essmsgpb.ExperimentStatus_FAILED,
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			_, essClient := emulator.Setup(ctx, t)
			storage, _ := spanner.NewStorage(essClient)

			exp := spanner.CreateBlankExperimentWithLaunchState(ctx, t, storage, 1, essmsgpb.ExperimentStatus_LAUNCHING)
			spanner.CreateBlankWorkUnit(ctx, t, storage, 1, 1)

			xid, err := validator.ValidateExperimentName(exp.GetName())
			if err != nil {
				t.Fatalf("ValidateExperimentName failed: %v", err)
			}

			updatedExp, err := experiment.UpdateExperimentLaunchState(ctx, storage, xid, tc.targetState)
			if err != nil {
				t.Fatalf("UpdateExperimentLaunchState failed: %v", err)
			}

			if updatedExp.GetStatus().GetLaunchState() != tc.wantStateCode {
				t.Errorf("UpdateExperimentLaunchState returned experiment with launch state %v, want %v", updatedExp.GetStatus().GetLaunchState(), tc.wantStateCode)
			}
			if updatedExp.GetStatus().GetStudyFinalizationPending() {
				t.Errorf("STANDARD experiment StudyFinalizationPending = true, want false")
			}

			if !updatedExp.GetStatus().GetUpdateTime().AsTime().After(exp.GetStatus().GetUpdateTime().AsTime()) {
				t.Errorf("UpdateExperimentLaunchState did not update Status.UpdateTime: got %v, want > %v", updatedExp.GetStatus().GetUpdateTime(), exp.GetStatus().GetUpdateTime())
			}

			switch tc.targetState {
			case essmsgpb.ExperimentStatus_FAILED:
				sm := updatedExp.GetStatus().GetStructuredStatusMessage()
				if sm.GetSeverity() != essmsgpb.StructuredMessage_FATAL {
					t.Errorf("UpdateExperimentLaunchState(%v, %v) status message severity is %v, want %v", xid, tc.targetState, sm.GetSeverity(), essmsgpb.StructuredMessage_FATAL)
				}
				if sm.GetUserFacingText() != "Experiment failed to launch." {
					t.Errorf("UpdateExperimentLaunchState(%v, %v) status message text is %q, want %q", xid, tc.targetState, sm.GetUserFacingText(), "Experiment failed to launch.")
				}
			case essmsgpb.ExperimentStatus_COMPLETED:
				sm := updatedExp.GetStatus().GetStructuredStatusMessage()
				if sm.GetSeverity() != essmsgpb.StructuredMessage_DEBUG {
					t.Errorf("UpdateExperimentLaunchState(%v, %v) status message severity is %v, want %v", xid, tc.targetState, sm.GetSeverity(), essmsgpb.StructuredMessage_DEBUG)
				}
				if sm.GetUserFacingText() != "Experiment launched successfully." {
					t.Errorf("UpdateExperimentLaunchState(%v, %v) status message text is %q, want %q", xid, tc.targetState, sm.GetUserFacingText(), "Experiment launched successfully.")
				}
			}

			// Verify with FetchExperiment.
			gotExp, err := storage.FetchExperiment(ctx, xid)
			if err != nil {
				t.Fatalf("FetchExperiment failed: %v", err)
			}
			if diff := cmp.Diff(updatedExp, gotExp, protocmp.Transform()); diff != "" {
				t.Errorf("FetchExperiment returned diff after update (-want +got):\n%s", diff)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_StatusMessageUpdate(t *testing.T) {
	ctx := context.Background()
	_, essClient := emulator.Setup(ctx, t)
	storage, _ := spanner.NewStorage(essClient)

	exp := &essmsgpb.Experiment{
		Name:      validator.ConstructExperimentName(999),
		Title:     "test-title",
		Creator:   "test-creator",
		Resources: []*essmsgpb.ResourceSet{},
		Urls:      []*essmsgpb.Url{},
		Tags:      []string{},
		Status: &essmsgpb.ExperimentStatus{
			LaunchState: essmsgpb.ExperimentStatus_LAUNCHING,
			StructuredStatusMessage: &essmsgpb.StructuredMessage{
				Severity:       essmsgpb.StructuredMessage_FATAL,
				UserFacingText: "Initial fatal message",
				CreateTime:     timestamppb.New(time.Now()),
				Parent:         validator.ConstructExperimentName(999),
			},
		},
	}
	_, err := experiment.CreateExperiment(ctx, storage, exp)
	if err != nil {
		t.Fatalf("CreateExperiment failed: %v", err)
	}

	// This should attempt to overwrite FATAL with INFO message for launch success,
	// but ShouldStatusMessageSupercede should prevent it because FATAL > INFO.
	_, err = experiment.UpdateExperimentLaunchState(ctx, storage, 999, essmsgpb.ExperimentStatus_COMPLETED)
	if err != nil {
		t.Fatalf("UpdateExperimentLaunchState failed: %v", err)
	}

	gotExp, err := storage.FetchExperiment(ctx, 999)
	if err != nil {
		t.Fatalf("FetchExperiment failed: %v", err)
	}

	if got, want := gotExp.GetStatus().GetStructuredStatusMessage().GetSeverity(), essmsgpb.StructuredMessage_FATAL; got != want {
		t.Errorf("UpdateExperimentLaunchState(%v, %v) status message severity is %v, want %v", 999, essmsgpb.ExperimentStatus_COMPLETED, got, want)
	}
	if got, want := gotExp.GetStatus().GetStructuredStatusMessage().GetUserFacingText(), "Initial fatal message"; got != want {
		t.Errorf("UpdateExperimentLaunchState(%v, %v) status message text is %q, want %q", 999, essmsgpb.ExperimentStatus_COMPLETED, got, want)
	}
}

func TestUpdateExperimentLaunchState_InvalidTargetState(t *testing.T) {
	ctx := context.Background()
	_, essClient := emulator.Setup(ctx, t)
	storage, _ := spanner.NewStorage(essClient)

	exp := &essmsgpb.Experiment{
		Name:      "experiments/123",
		Title:     "test-title",
		Creator:   "test-creator",
		Resources: []*essmsgpb.ResourceSet{},
		Urls:      []*essmsgpb.Url{},
		Tags:      []string{},
		Status: &essmsgpb.ExperimentStatus{
			ActiveState: essmsgpb.ExperimentStatus_ACTIVE,
			LaunchState: essmsgpb.ExperimentStatus_LAUNCHING,
		},
	}

	_, err := experiment.CreateExperiment(ctx, storage, exp)
	if err != nil {
		t.Fatalf("CreateExperiment failed: %v", err)
	}

	_, err = experiment.UpdateExperimentLaunchState(ctx, storage, 123, essmsgpb.ExperimentStatus_LAUNCHING)
	if !errors.Is(err, grpcerr.ErrInvalidArgument) {
		t.Errorf("UpdateExperimentLaunchState with invalid target state returned error %v, want %v", err, grpcerr.ErrInvalidArgument)
	}
}

func TestUpdateExperimentLaunchState_NotFound(t *testing.T) {
	ctx := context.Background()
	_, essClient := emulator.Setup(ctx, t)
	storage, _ := spanner.NewStorage(essClient)

	_, err := experiment.UpdateExperimentLaunchState(ctx, storage, 123, essmsgpb.ExperimentStatus_COMPLETED)
	if !errors.Is(err, grpcerr.ErrNotFound) {
		t.Errorf("UpdateExperimentLaunchState for non-existent XID returned error %v, want %v", err, grpcerr.ErrNotFound)
	}
}

func TestUpdateExperimentLaunchState_FailedPrecondition(t *testing.T) {
	ctx := context.Background()
	_, essClient := emulator.Setup(ctx, t)
	storage, _ := spanner.NewStorage(essClient)

	exp := &essmsgpb.Experiment{
		Name:      "experiments/123",
		Title:     "test-title",
		Creator:   "test-creator",
		Resources: []*essmsgpb.ResourceSet{},
		Urls:      []*essmsgpb.Url{},
		Tags:      []string{},
		Status: &essmsgpb.ExperimentStatus{
			ActiveState: essmsgpb.ExperimentStatus_ACTIVE,
			LaunchState: essmsgpb.ExperimentStatus_COMPLETED, // Not LAUNCHING
		},
	}

	_, err := experiment.CreateExperiment(ctx, storage, exp)
	if err != nil {
		t.Fatalf("CreateExperiment failed: %v", err)
	}

	_, err = experiment.UpdateExperimentLaunchState(ctx, storage, 123, essmsgpb.ExperimentStatus_FAILED)
	if !errors.Is(err, grpcerr.ErrFailedPrecondition) {
		t.Errorf("UpdateExperimentLaunchState with wrong initial state returned error %v, want %v", err, grpcerr.ErrFailedPrecondition)
	}
}

func TestUpdateExperimentLaunchState_SaveStatusMessageHistoryError(t *testing.T) {
	ctx := context.Background()
	boomErr := errors.New("boom")
	mockStorage := &storage.MockStorage{
		Experiment: &essmsgpb.Experiment{
			Name: "experiments/123",
			Status: &essmsgpb.ExperimentStatus{
				LaunchState: essmsgpb.ExperimentStatus_LAUNCHING,
			},
		},
		SaveStatusMessageHistoryErr: boomErr,
	}

	_, err := experiment.UpdateExperimentLaunchState(ctx, mockStorage, 123, essmsgpb.ExperimentStatus_COMPLETED)
	if !errors.Is(err, boomErr) {
		t.Fatalf("UpdateExperimentLaunchState() error = %v, want %v", err, boomErr)
	}
}

func seedLaunchingStudy(ctx context.Context, t *testing.T, st *spanner.Storage, xid int64, childCounts []*essmsgpb.ExperimentStatus_StateCount) {
	t.Helper()
	exp := spanner.BlankExperimentProto(xid)
	exp.ExperimentType = essmsgpb.Experiment_STUDY
	exp.Status.LaunchState = essmsgpb.ExperimentStatus_LAUNCHING
	exp.Status.ChildStateCounts = childCounts
	now := timestamppb.Now()
	exp.CreateTime = now
	exp.UpdateTime = now
	exp.Status.UpdateTime = now
	if err := st.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		return tx.Experiments.InsertExperiment(ctx, exp)
	}); err != nil {
		t.Fatalf("InsertExperiment(%d) failed: %v", xid, err)
	}
}

func TestUpdateExperimentLaunchStateForStudyController(t *testing.T) {
	t.Run("completes_study_with_zero_work_units_and_becomes_inactive", func(t *testing.T) {
		ctx := context.Background()
		_, essClient := emulator.Setup(ctx, t)
		st, _ := spanner.NewStorage(essClient)

		seedLaunchingStudy(ctx, t, st, 201, nil)

		got, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, st, 201, essmsgpb.ExperimentStatus_COMPLETED)
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchStateForStudyController() failed: %v", err)
		}
		if got.GetStatus().GetLaunchState() != essmsgpb.ExperimentStatus_COMPLETED {
			t.Errorf("LaunchState = %v, want COMPLETED", got.GetStatus().GetLaunchState())
		}
		if got.GetStatus().GetActiveState() != essmsgpb.ExperimentStatus_INACTIVE {
			t.Errorf("ActiveState = %v, want INACTIVE", got.GetStatus().GetActiveState())
		}
		if !got.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("StudyFinalizationPending = false, want true")
		}
		fetched, err := st.FetchExperiment(ctx, 201)
		if err != nil {
			t.Fatalf("FetchExperiment(201) failed: %v", err)
		}
		if !fetched.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("persisted StudyFinalizationPending = false, want true")
		}
	})

	t.Run("completes_study_with_non_terminal_work_unit_stays_active", func(t *testing.T) {
		ctx := context.Background()
		_, essClient := emulator.Setup(ctx, t)
		st, _ := spanner.NewStorage(essClient)

		seedLaunchingStudy(ctx, t, st, 202, []*essmsgpb.ExperimentStatus_StateCount{
			{State: essmsgpb.WorkUnitStatus_RUNNING, Count: 1},
		})

		got, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, st, 202, essmsgpb.ExperimentStatus_COMPLETED)
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchStateForStudyController() failed: %v", err)
		}
		if got.GetStatus().GetLaunchState() != essmsgpb.ExperimentStatus_COMPLETED {
			t.Errorf("LaunchState = %v, want COMPLETED", got.GetStatus().GetLaunchState())
		}
		if got.GetStatus().GetActiveState() != essmsgpb.ExperimentStatus_ACTIVE {
			t.Errorf("ActiveState = %v, want ACTIVE", got.GetStatus().GetActiveState())
		}
		if !got.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("StudyFinalizationPending = false, want true")
		}
		// Simulate WorkUnits draining to terminal: ActiveState transitions to INACTIVE while
		// StudyFinalizationPending remains true.
		got.Status.ChildStateCounts = []*essmsgpb.ExperimentStatus_StateCount{
			{State: essmsgpb.WorkUnitStatus_COMPLETED, Count: 1},
		}
		drained, err := state.UpdateExperimentActiveState(got)
		if err != nil {
			t.Fatalf("UpdateExperimentActiveState failed: %v", err)
		}
		if drained.GetStatus().GetActiveState() != essmsgpb.ExperimentStatus_INACTIVE {
			t.Errorf("drained ActiveState = %v, want INACTIVE", drained.GetStatus().GetActiveState())
		}
		if !drained.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("drained StudyFinalizationPending = false, want true")
		}
	})

	t.Run("idempotent_retry_when_already_completed_does_not_mutate_storage", func(t *testing.T) {
		ctx := context.Background()
		origTime := timestamppb.New(time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC))
		existing := &essmsgpb.Experiment{
			Name:           "experiments/203",
			Title:          "study-already-completed",
			ExperimentType: essmsgpb.Experiment_STUDY,
			UpdateTime:     origTime,
			Status: &essmsgpb.ExperimentStatus{
				ActiveState: essmsgpb.ExperimentStatus_INACTIVE,
				LaunchState: essmsgpb.ExperimentStatus_COMPLETED,
				UpdateTime:  origTime,
			},
		}
		mockSt := &storage.MockStorage{
			Experiment:                proto.Clone(existing).(*essmsgpb.Experiment),
			UpdateExperimentStatusErr: errors.New("should not mutate storage on idempotent retry"),
		}

		got, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, mockSt, 203, essmsgpb.ExperimentStatus_COMPLETED)
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchStateForStudyController() failed: %v", err)
		}
		if diff := cmp.Diff(existing, got, protocmp.Transform()); diff != "" {
			t.Errorf("idempotent retry returned diff (-want +got):\n%s", diff)
		}
	})

	t.Run("rejects_when_study_is_already_failed", func(t *testing.T) {
		ctx := context.Background()
		mockSt := &storage.MockStorage{
			Experiment: &essmsgpb.Experiment{
				Name:           "experiments/204",
				ExperimentType: essmsgpb.Experiment_STUDY,
				Status: &essmsgpb.ExperimentStatus{
					ActiveState: essmsgpb.ExperimentStatus_INACTIVE,
					LaunchState: essmsgpb.ExperimentStatus_FAILED,
				},
			},
		}

		_, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, mockSt, 204, essmsgpb.ExperimentStatus_COMPLETED)
		if !errors.Is(err, experiment.ErrStudyAlreadyFailed) || !errors.Is(err, grpcerr.ErrFailedPrecondition) {
			t.Errorf("error = %v, want wrapping ErrStudyAlreadyFailed and ErrFailedPrecondition", err)
		}
	})

	t.Run("denies_non_study_experiment", func(t *testing.T) {
		ctx := context.Background()
		mockSt := &storage.MockStorage{
			Experiment: &essmsgpb.Experiment{
				Name:           "experiments/205",
				ExperimentType: essmsgpb.Experiment_STANDARD,
				Status: &essmsgpb.ExperimentStatus{
					ActiveState: essmsgpb.ExperimentStatus_ACTIVE,
					LaunchState: essmsgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}

		_, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, mockSt, 205, essmsgpb.ExperimentStatus_COMPLETED)
		if !errors.Is(err, experiment.ErrStudyControllerNonStudyExperiment) || !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want wrapping ErrStudyControllerNonStudyExperiment and ErrPermissionDenied", err)
		}
	})

	t.Run("denies_failed_launch_state", func(t *testing.T) {
		ctx := context.Background()
		mockSt := &storage.MockStorage{}

		_, err := experiment.UpdateExperimentLaunchStateForStudyController(ctx, mockSt, 206, essmsgpb.ExperimentStatus_FAILED)
		if !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want wrapping ErrPermissionDenied", err)
		}
	})
}

func TestUpdateExperimentLaunchState_RegularCallerOnStudy(t *testing.T) {
	t.Run("rejects_completed_on_study_with_failed_precondition", func(t *testing.T) {
		ctx := context.Background()
		mockSt := &storage.MockStorage{
			Experiment: &essmsgpb.Experiment{
				Name:           "experiments/207",
				ExperimentType: essmsgpb.Experiment_STUDY,
				Status: &essmsgpb.ExperimentStatus{
					ActiveState: essmsgpb.ExperimentStatus_ACTIVE,
					LaunchState: essmsgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}

		_, err := experiment.UpdateExperimentLaunchState(ctx, mockSt, 207, essmsgpb.ExperimentStatus_COMPLETED)
		if !errors.Is(err, experiment.ErrStudyLaunchCompletionForbidden) || !errors.Is(err, grpcerr.ErrFailedPrecondition) {
			t.Errorf("error = %v, want wrapping ErrStudyLaunchCompletionForbidden and ErrFailedPrecondition", err)
		}
	})

	t.Run("allows_failed_on_study", func(t *testing.T) {
		ctx := context.Background()
		_, essClient := emulator.Setup(ctx, t)
		st, _ := spanner.NewStorage(essClient)

		seedLaunchingStudy(ctx, t, st, 208, nil)

		got, err := experiment.UpdateExperimentLaunchState(ctx, st, 208, essmsgpb.ExperimentStatus_FAILED)
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchState(FAILED) failed: %v", err)
		}
		if got.GetStatus().GetLaunchState() != essmsgpb.ExperimentStatus_FAILED {
			t.Errorf("LaunchState = %v, want FAILED", got.GetStatus().GetLaunchState())
		}
		if got.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("FAILED study StudyFinalizationPending = true, want false")
		}
	})
}
