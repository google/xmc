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
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	msgpb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
)

func TestCompleteStudyFinalization_Handler(t *testing.T) {
	ctx := context.Background()
	xidAcls := &xidmsgpb.XidAcls{
		Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "alice@example.com"}}},
	}

	t.Run("study_controller_clears_pending_and_clears_acls", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationErr: errors.New("should not check XID ACLs"),
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				Title:          "study",
				ExperimentType: msgpb.Experiment_STUDY,
				Acls:           xidAcls,
				Status: &msgpb.ExperimentStatus{
					ActiveState:              msgpb.ExperimentStatus_INACTIVE,
					LaunchState:              msgpb.ExperimentStatus_COMPLETED,
					StudyFinalizationPending: true,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withXidClient(xidClient),
			withStorage(st),
		)

		got, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
		if err != nil {
			t.Fatalf("CompleteStudyFinalization() returned unexpected error: %v", err)
		}
		if got.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("StudyFinalizationPending = true, want false")
		}
		if got.GetAcls() != nil {
			t.Errorf("Acls = %v, want nil", got.GetAcls())
		}
		if xidClient.getXidEntryCalls != 0 {
			t.Errorf("getXidEntryCalls = %d, want 0", xidClient.getXidEntryCalls)
		}

		// Repeat call is idempotent.
		st.Experiment = got
		got2, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
		if err != nil {
			t.Fatalf("idempotent CompleteStudyFinalization() returned unexpected error: %v", err)
		}
		if got2.GetStatus().GetStudyFinalizationPending() {
			t.Errorf("idempotent StudyFinalizationPending = true, want false")
		}
		if got2.GetAcls() != nil {
			t.Errorf("idempotent Acls = %v, want nil", got2.GetAcls())
		}
	})

	t.Run("non_controller_caller_denied", func(t *testing.T) {
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: "alice@example.com"}),
			withStorage(st),
		)
		_, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
		if !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want PermissionDenied", err)
		}
	})

	t.Run("unset_study_controller_sa_denied", func(t *testing.T) {
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(""),
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withStorage(st),
		)
		_, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
		if !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want PermissionDenied", err)
		}
	})

	t.Run("non_study_experiment_denied", func(t *testing.T) {
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STANDARD,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_INACTIVE,
					LaunchState: msgpb.ExperimentStatus_COMPLETED,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withStorage(st),
		)
		_, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
		if !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want PermissionDenied", err)
		}
	})

	t.Run("active_or_non_completed_study_failed_precondition", func(t *testing.T) {
		for _, stCase := range []*msgpb.ExperimentStatus{
			{ActiveState: msgpb.ExperimentStatus_ACTIVE, LaunchState: msgpb.ExperimentStatus_COMPLETED, StudyFinalizationPending: true},
			{ActiveState: msgpb.ExperimentStatus_INACTIVE, LaunchState: msgpb.ExperimentStatus_LAUNCHING, StudyFinalizationPending: true},
		} {
			st := &storage.MockStorage{
				ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
				Experiment: &msgpb.Experiment{
					Name:           "experiments/123",
					ExperimentType: msgpb.Experiment_STUDY,
					Status:         stCase,
				},
			}
			srv := newTestServer(t,
				withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
				withStorage(st),
			)
			_, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
			if !errors.Is(err, grpcerr.ErrFailedPrecondition) {
				t.Errorf("status %+v error = %v, want FailedPrecondition", stCase, err)
			}
		}
	})

	t.Run("missing_experiment_not_found", func(t *testing.T) {
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			FetchExperimentErr:  status.Error(codes.NotFound, "not found"),
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withStorage(st),
		)
		_, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "experiments/123"})
		if !errors.Is(err, grpcerr.ErrNotFound) {
			t.Errorf("error = %v, want NotFound", err)
		}
	})

	t.Run("invalid_name_invalid_argument", func(t *testing.T) {
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
		)
		_, err := srv.CompleteStudyFinalization(ctx, &msgpb.CompleteStudyFinalizationRequest{Name: "bad-name"})
		if !errors.Is(err, grpcerr.ErrInvalidArgument) {
			t.Errorf("error = %v, want InvalidArgument", err)
		}
	})
}
