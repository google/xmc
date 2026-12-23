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

package experiment_test

import (
	"context"
	"errors"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	essmsgpb "xmanager_cloud/api/protos/experiment"
	"xmanager_cloud/internal/experiment"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/storage/spanner"
	"xmanager_cloud/internal/storage/spanner/emulator"
)

func seedExperiment(ctx context.Context, t *testing.T, st *spanner.Storage, exp *essmsgpb.Experiment) {
	t.Helper()
	if err := st.RunInTransaction(ctx, func(ctx context.Context, tx *storage.Transaction) error {
		return tx.Experiments.InsertExperiment(ctx, exp)
	}); err != nil {
		t.Fatalf("InsertExperiment(%s) failed: %v", exp.GetName(), err)
	}
}

func TestCompleteStudyFinalization(t *testing.T) {
	ctx := context.Background()

	t.Run("clears_pending_and_is_idempotent", func(t *testing.T) {
		_, essClient := emulator.Setup(ctx, t)
		st, _ := spanner.NewStorage(essClient)

		now := time.Now().UTC().Truncate(time.Microsecond)
		study := &essmsgpb.Experiment{
			Name:           "experiments/101",
			Title:          "study",
			Creator:        "user@example.com",
			Urls:           []*essmsgpb.Url{},
			Tags:           []string{},
			Resources:      []*essmsgpb.ResourceSet{},
			ExperimentType: essmsgpb.Experiment_STUDY,
			TypeConfig:     &essmsgpb.Experiment_StudyConfig{StudyConfig: experimenttest.StudyConfig()},
			Status: &essmsgpb.ExperimentStatus{
				ActiveState:              essmsgpb.ExperimentStatus_INACTIVE,
				LaunchState:              essmsgpb.ExperimentStatus_COMPLETED,
				StudyFinalizationPending: true,
				UpdateTime:               timestamppb.New(now),
			},
			CreateTime:   timestamppb.New(now),
			UpdateTime:   timestamppb.New(now),
			CompleteTime: timestamppb.New(now),
		}
		seedExperiment(ctx, t, st, study)

		got, err := experiment.CompleteStudyFinalization(ctx, st, 101)
		if err != nil {
			t.Fatalf("CompleteStudyFinalization failed: %v", err)
		}
		if got.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("StudyFinalizationPending = true, want false")
		}

		fetched, err := st.FetchExperiment(ctx, 101)
		if err != nil {
			t.Fatalf("FetchExperiment failed: %v", err)
		}
		if fetched.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("persisted StudyFinalizationPending = true, want false")
		}

		// Repeat call is idempotent and does not mutate UpdateTime.
		got2, err := experiment.CompleteStudyFinalization(ctx, st, 101)
		if err != nil {
			t.Fatalf("idempotent CompleteStudyFinalization failed: %v", err)
		}
		if got2.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("idempotent StudyFinalizationPending = true, want false")
		}
		if !got2.GetUpdateTime().AsTime().Equal(got.GetUpdateTime().AsTime()) {
			t.Errorf("idempotent UpdateTime = %v, want %v", got2.GetUpdateTime().AsTime(), got.GetUpdateTime().AsTime())
		}
	})

	t.Run("not_found", func(t *testing.T) {
		_, essClient := emulator.Setup(ctx, t)
		st, _ := spanner.NewStorage(essClient)

		_, err := experiment.CompleteStudyFinalization(ctx, st, 9999)
		if status.Code(err) != codes.NotFound {
			t.Errorf("CompleteStudyFinalization(missing) code = %v, want NotFound (err=%v)", status.Code(err), err)
		}
	})

	t.Run("non_study_returns_permission_denied", func(t *testing.T) {
		_, essClient := emulator.Setup(ctx, t)
		st, _ := spanner.NewStorage(essClient)

		now := time.Now().UTC().Truncate(time.Microsecond)
		std := &essmsgpb.Experiment{
			Name:           "experiments/102",
			Title:          "std",
			Creator:        "user@example.com",
			Urls:           []*essmsgpb.Url{},
			Tags:           []string{},
			Resources:      []*essmsgpb.ResourceSet{},
			ExperimentType: essmsgpb.Experiment_STANDARD,
			Status: &essmsgpb.ExperimentStatus{
				ActiveState: essmsgpb.ExperimentStatus_INACTIVE,
				LaunchState: essmsgpb.ExperimentStatus_COMPLETED,
				UpdateTime:  timestamppb.New(now),
			},
			CreateTime:   timestamppb.New(now),
			UpdateTime:   timestamppb.New(now),
			CompleteTime: timestamppb.New(now),
		}
		seedExperiment(ctx, t, st, std)

		_, err := experiment.CompleteStudyFinalization(ctx, st, 102)
		if !errors.Is(err, experiment.ErrCompleteFinalizationNonStudy) || !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("CompleteStudyFinalization(STANDARD) error = %v, want ErrCompleteFinalizationNonStudy", err)
		}
	})

	preconditions := []struct {
		name        string
		activeState essmsgpb.ExperimentStatus_ActiveState
		launchState essmsgpb.ExperimentStatus_LaunchState
	}{
		{
			name:        "active_study",
			activeState: essmsgpb.ExperimentStatus_ACTIVE,
			launchState: essmsgpb.ExperimentStatus_COMPLETED,
		},
		{
			name:        "launching_study",
			activeState: essmsgpb.ExperimentStatus_INACTIVE,
			launchState: essmsgpb.ExperimentStatus_LAUNCHING,
		},
		{
			name:        "failed_study",
			activeState: essmsgpb.ExperimentStatus_INACTIVE,
			launchState: essmsgpb.ExperimentStatus_FAILED,
		},
	}
	for i, tc := range preconditions {
		t.Run(tc.name, func(t *testing.T) {
			_, essClient := emulator.Setup(ctx, t)
			st, _ := spanner.NewStorage(essClient)

			xid := int64(200 + i)
			now := time.Now().UTC().Truncate(time.Microsecond)
			study := &essmsgpb.Experiment{
				Name:           "experiments/" + []string{"200", "201", "202"}[i],
				Title:          tc.name,
				Creator:        "user@example.com",
				Urls:           []*essmsgpb.Url{},
				Tags:           []string{},
				Resources:      []*essmsgpb.ResourceSet{},
				ExperimentType: essmsgpb.Experiment_STUDY,
				TypeConfig:     &essmsgpb.Experiment_StudyConfig{StudyConfig: experimenttest.StudyConfig()},
				Status: &essmsgpb.ExperimentStatus{
					ActiveState:              tc.activeState,
					LaunchState:              tc.launchState,
					StudyFinalizationPending: true,
					UpdateTime:               timestamppb.New(now),
				},
				CreateTime: timestamppb.New(now),
				UpdateTime: timestamppb.New(now),
			}
			seedExperiment(ctx, t, st, study)

			_, err := experiment.CompleteStudyFinalization(ctx, st, xid)
			if !errors.Is(err, experiment.ErrCompleteFinalizationPrecondition) || !errors.Is(err, grpcerr.ErrFailedPrecondition) {
				t.Errorf("CompleteStudyFinalization(%s) error = %v, want ErrCompleteFinalizationPrecondition", tc.name, err)
			}
		})
	}
}
