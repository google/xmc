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
package server

import (
	"context"
	"errors"
	"fmt"
	"testing"
	"time"

	"google.golang.org/protobuf/proto"
	fieldmaskpb "google.golang.org/protobuf/types/known/fieldmaskpb"
	timestamppb "google.golang.org/protobuf/types/known/timestamppb"
	msgpb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/auth"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/validator"
)

func TestUpdateExperimentLaunchState_HappyPath(t *testing.T) {
	ctx := context.Background()
	server, _ := createExperimentStateServer(ctx, t)

	exp := &msgpb.Experiment{
		Title: "test experiment for updateexperimentlaunchstate",
		Acls: &xidmsgpb.XidAcls{
			Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "test@example.com"}}},
		},
	}

	for _, state := range []msgpb.ExperimentStatus_LaunchState{msgpb.ExperimentStatus_COMPLETED, msgpb.ExperimentStatus_FAILED} {
		t.Run(state.String(), func(t *testing.T) {
			createdExp := mustCreateExperiment(ctx, t, server, exp)

			req := &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        createdExp.GetName(),
				LaunchState: state,
			}
			got, err := server.UpdateExperimentLaunchState(ctx, req)
			if err != nil {
				t.Fatalf("UpdateExperimentLaunchState() returned an unexpected error: %v", err)
			}

			if got.Status.GetLaunchState() != state {
				t.Errorf("UpdateExperimentLaunchState() returned experiment with launch state %v, want %v", got.GetStatus().GetLaunchState(), state)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_BadPaths(t *testing.T) {
	ctx := context.Background()
	server := newTestServer(t)

	testCases := []struct {
		name    string
		req     *msgpb.UpdateExperimentLaunchStateRequest
		wantErr error
	}{
		{
			name: "invalid_name",
			req: &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        "invalid-name",
				LaunchState: msgpb.ExperimentStatus_COMPLETED,
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
		{
			name: "invalid_launch_state",
			req: &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        "experiments/123",
				LaunchState: msgpb.ExperimentStatus_LAUNCH_STATE_UNSPECIFIED,
			},
			wantErr: grpcerr.ErrInvalidArgument,
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := server.UpdateExperimentLaunchState(ctx, tc.req)
			if !errors.Is(err, tc.wantErr) {
				t.Errorf("UpdateExperimentLaunchState() returned error %v, want %v", err, tc.wantErr)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_DependencyFailures(t *testing.T) {
	ctx := context.Background()

	goodReq := &msgpb.UpdateExperimentLaunchStateRequest{Name: "experiments/123", LaunchState: msgpb.ExperimentStatus_COMPLETED}

	testCases := []struct {
		name          string
		authenticator auth.AuthorizerInterface
		xidClient     xidmsgpb.XidServiceClient
		storage       storage.Storage
		wantErr       error
	}{
		{
			name:          "auth_fails",
			authenticator: &mockAuthenticator{err: grpcerr.ErrUnauthenticated},
			xidClient:     &mockXidClient{},
			storage:       &storage.MockStorage{},
			wantErr:       grpcerr.ErrUnauthenticated,
		},
		{
			name: "xid_get_fails",
			xidClient: &mockXidClient{
				checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
				getXidEntryErr:             fmt.Errorf("XID get failed"),
			},
			storage: &storage.MockStorage{
				Experiment: &msgpb.Experiment{
					Name: "experiments/123",
					Status: &msgpb.ExperimentStatus{
						LaunchState: msgpb.ExperimentStatus_LAUNCHING,
					},
				},
			},
			wantErr: grpcerr.ErrInternal,
		},
		{
			name: "xid_get_permission_denied",
			xidClient: &mockXidClient{
				checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(false)},
			},
			storage: &storage.MockStorage{},
			wantErr: grpcerr.ErrPermissionDenied,
		},
		{
			name: "storage_update_fails",
			xidClient: &mockXidClient{
				checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
				getXidEntryResp:            &xidmsgpb.XidEntry{Name: proto.String("xids/123")},
			},
			storage: &storage.MockStorage{
				RunInTransactionErr: fmt.Errorf("Storage update failed"),
			},
			wantErr: grpcerr.ErrInternal,
		},
		{
			name: "storage_update_not_found",
			xidClient: &mockXidClient{
				checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
				getXidEntryResp:            &xidmsgpb.XidEntry{Name: proto.String("xids/123")},
			},
			storage: &storage.MockStorage{
				FetchExperimentErr: grpcerr.ErrNotFound,
			},
			wantErr: grpcerr.ErrNotFound,
		},
	}

	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			var opts []testServerOpt
			if tc.storage != nil {
				opts = append(opts, withStorage(tc.storage))
			}
			if tc.authenticator != nil {
				opts = append(opts, withAuthorizer(tc.authenticator))
			}
			if tc.xidClient != nil {
				opts = append(opts, withXidClient(tc.xidClient))
			}
			server := newTestServer(t, opts...)
			_, err := server.UpdateExperimentLaunchState(ctx, goodReq)
			if !errors.Is(err, tc.wantErr) {
				t.Errorf("UpdateExperimentLaunchState() returned error %v, want %v", err, tc.wantErr)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_ActiveState(t *testing.T) {
	ctx := context.Background()
	server, _ := createExperimentStateServer(ctx, t)

	testCases := []struct {
		name       string
		wu1State   msgpb.WorkUnitStatus_WorkUnitState
		wu2State   msgpb.WorkUnitStatus_WorkUnitState
		wantActive msgpb.ExperimentStatus_ActiveState
	}{
		{
			name:       "pending_pending",
			wu1State:   msgpb.WorkUnitStatus_INITIALIZING,
			wu2State:   msgpb.WorkUnitStatus_SCHEDULING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "running_pending",
			wu1State:   msgpb.WorkUnitStatus_RUNNING,
			wu2State:   msgpb.WorkUnitStatus_SCHEDULING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "completed_pending",
			wu1State:   msgpb.WorkUnitStatus_COMPLETED,
			wu2State:   msgpb.WorkUnitStatus_INITIALIZING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "completed_running",
			wu1State:   msgpb.WorkUnitStatus_COMPLETED,
			wu2State:   msgpb.WorkUnitStatus_RUNNING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "completed_failed",
			wu1State:   msgpb.WorkUnitStatus_COMPLETED,
			wu2State:   msgpb.WorkUnitStatus_FAILED,
			wantActive: msgpb.ExperimentStatus_INACTIVE,
		},
		{
			name:       "stopped_failed",
			wu1State:   msgpb.WorkUnitStatus_STOPPED,
			wu2State:   msgpb.WorkUnitStatus_FAILED,
			wantActive: msgpb.ExperimentStatus_INACTIVE,
		},
		{
			name:       "running_failed",
			wu1State:   msgpb.WorkUnitStatus_RUNNING,
			wu2State:   msgpb.WorkUnitStatus_FAILED,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
	}
	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			exp := &msgpb.Experiment{
				Title: "test experiment for is_active",
				Acls: &xidmsgpb.XidAcls{
					Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "test@example.com"}}},
				},
			}
			createdExp := mustCreateExperiment(ctx, t, server, exp)
			xid, err := validator.ValidateExperimentName(createdExp.GetName())
			if err != nil {
				t.Fatalf("ValidateExperimentName() returned an unexpected error: %v", err)
			}

			// create 2 work units
			for i := 1; i <= 2; i++ {
				mustCreateWorkUnit(ctx, t, server, createdExp.GetName(), int64(i), nil)
			}

			// Initially all 2 WUs are pending -> exp should be active.
			gotExp, err := server.GetExperiment(ctx, &msgpb.GetExperimentRequest{Name: createdExp.GetName()})
			if err != nil {
				t.Fatalf("GetExperiment() returned an unexpected error: %v", err)
			}
			if gotExp.GetStatus().GetActiveState() != msgpb.ExperimentStatus_ACTIVE {
				t.Errorf("Experiment should be active when work units are pending, got inactive")
			}

			_, err = server.WorkUnitHandler.workUnitUpdater.UpdateWorkUnitExecutions(ctx, xid, []*storage.WorkUnitExecutionUpdate{
				{
					WID: 1,
					EID: 1,
					WorkUnitExecution: &msgpb.WorkUnitExecution{
						Status: &msgpb.WorkUnitStatus{State: tc.wu1State, StateUpdateTime: timestamppb.New(time.Now())},
					},
					UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{"status.state"}},
				},
				{
					WID: 2,
					EID: 1,
					WorkUnitExecution: &msgpb.WorkUnitExecution{
						Status: &msgpb.WorkUnitStatus{State: tc.wu2State, StateUpdateTime: timestamppb.New(time.Now())},
					},
					UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{"status.state"}},
				},
			})
			if err != nil {
				t.Fatalf("UpdateWorkUnitExecutions() returned an unexpected error: %v", err)
			}

			_, err = server.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        createdExp.GetName(),
				LaunchState: msgpb.ExperimentStatus_COMPLETED,
			})
			if err != nil {
				t.Fatalf("UpdateExperimentLaunchState() returned an unexpected error: %v", err)
			}

			gotExp, err = server.GetExperiment(ctx, &msgpb.GetExperimentRequest{Name: createdExp.GetName()})
			if err != nil {
				t.Fatalf("GetExperiment() returned an unexpected error: %v", err)
			}
			if gotExp.GetStatus().GetActiveState() != tc.wantActive {
				t.Errorf("IsActive() = %v, want %v for states %v, %v", gotExp.GetStatus().GetActiveState(), tc.wantActive, tc.wu1State, tc.wu2State)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_ActiveStateUpdatesPostLaunching(t *testing.T) {
	ctx := context.Background()
	server, _ := createExperimentStateServer(ctx, t)

	testCases := []struct {
		name       string
		wu1State   msgpb.WorkUnitStatus_WorkUnitState
		wu2State   msgpb.WorkUnitStatus_WorkUnitState
		wantActive msgpb.ExperimentStatus_ActiveState
	}{
		{
			name:       "pending_pending",
			wu1State:   msgpb.WorkUnitStatus_INITIALIZING,
			wu2State:   msgpb.WorkUnitStatus_SCHEDULING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "running_pending",
			wu1State:   msgpb.WorkUnitStatus_RUNNING,
			wu2State:   msgpb.WorkUnitStatus_SCHEDULING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "completed_pending",
			wu1State:   msgpb.WorkUnitStatus_COMPLETED,
			wu2State:   msgpb.WorkUnitStatus_INITIALIZING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "completed_running",
			wu1State:   msgpb.WorkUnitStatus_COMPLETED,
			wu2State:   msgpb.WorkUnitStatus_RUNNING,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
		{
			name:       "completed_failed",
			wu1State:   msgpb.WorkUnitStatus_COMPLETED,
			wu2State:   msgpb.WorkUnitStatus_FAILED,
			wantActive: msgpb.ExperimentStatus_INACTIVE,
		},
		{
			name:       "stopped_failed",
			wu1State:   msgpb.WorkUnitStatus_STOPPED,
			wu2State:   msgpb.WorkUnitStatus_FAILED,
			wantActive: msgpb.ExperimentStatus_INACTIVE,
		},
		{
			name:       "running_failed",
			wu1State:   msgpb.WorkUnitStatus_RUNNING,
			wu2State:   msgpb.WorkUnitStatus_FAILED,
			wantActive: msgpb.ExperimentStatus_ACTIVE,
		},
	}
	for _, tc := range testCases {
		t.Run(tc.name, func(t *testing.T) {
			exp := &msgpb.Experiment{
				Title: "test experiment for is_active",
				Acls: &xidmsgpb.XidAcls{
					Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "test@example.com"}}},
				},
			}
			createdExp := mustCreateExperiment(ctx, t, server, exp)
			xid, err := validator.ValidateExperimentName(createdExp.GetName())
			if err != nil {
				t.Fatalf("ValidateExperimentName() returned an unexpected error: %v", err)
			}

			// create 2 work units
			for i := 1; i <= 2; i++ {
				mustCreateWorkUnit(ctx, t, server, createdExp.GetName(), int64(i), nil)
			}

			// Initially all 2 WUs are pending -> exp should be active.
			gotExp, err := server.GetExperiment(ctx, &msgpb.GetExperimentRequest{Name: createdExp.GetName()})
			if err != nil {
				t.Fatalf("GetExperiment() returned an unexpected error: %v", err)
			}
			if gotExp.GetStatus().GetActiveState() != msgpb.ExperimentStatus_ACTIVE {
				t.Errorf("Experiment should be active when work units are pending, got inactive")
			}

			_, err = server.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        createdExp.GetName(),
				LaunchState: msgpb.ExperimentStatus_COMPLETED,
			})
			if err != nil {
				t.Fatalf("UpdateExperimentLaunchState() returned an unexpected error: %v", err)
			}

			_, err = server.WorkUnitHandler.workUnitUpdater.UpdateWorkUnitExecutions(ctx, xid, []*storage.WorkUnitExecutionUpdate{
				{
					WID: 1,
					EID: 1,
					WorkUnitExecution: &msgpb.WorkUnitExecution{
						Status: &msgpb.WorkUnitStatus{State: tc.wu1State, StateUpdateTime: timestamppb.New(time.Now())},
					},
					UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{"status.state"}},
				},
				{
					WID: 2,
					EID: 1,
					WorkUnitExecution: &msgpb.WorkUnitExecution{
						Status: &msgpb.WorkUnitStatus{State: tc.wu2State, StateUpdateTime: timestamppb.New(time.Now())},
					},
					UpdateMask: &fieldmaskpb.FieldMask{Paths: []string{"status.state"}},
				},
			})
			if err != nil {
				t.Fatalf("UpdateWorkUnitExecutions() returned an unexpected error: %v", err)
			}

			gotExp, err = server.GetExperiment(ctx, &msgpb.GetExperimentRequest{Name: createdExp.GetName()})
			if err != nil {
				t.Fatalf("GetExperiment() returned an unexpected error: %v", err)
			}
			if gotExp.GetStatus().GetActiveState() != tc.wantActive {
				t.Errorf("IsActive() = %v, want %v for states %v, %v", gotExp.GetStatus().GetActiveState(), tc.wantActive, tc.wu1State, tc.wu2State)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_InvalidTransition(t *testing.T) {
	ctx := context.Background()
	server, _ := createExperimentStateServer(ctx, t)

	exp := &msgpb.Experiment{
		Title: "test experiment for updateexperimentlaunchstate invalid transition",
		Acls: &xidmsgpb.XidAcls{
			Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "test@example.com"}}},
		},
	}
	createdExp := mustCreateExperiment(ctx, t, server, exp)

	// Transition to COMPLETED successfully.
	_, err := server.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
		Name:        createdExp.GetName(),
		LaunchState: msgpb.ExperimentStatus_COMPLETED,
	})
	if err != nil {
		t.Fatalf("UpdateExperimentLaunchState() to COMPLETED failed unexpectedly: %v", err)
	}

	// Try to transition from COMPLETED to FAILED, which should fail.
	_, err = server.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
		Name:        createdExp.GetName(),
		LaunchState: msgpb.ExperimentStatus_FAILED,
	})
	if !errors.Is(err, grpcerr.ErrInternal) {
		t.Errorf("UpdateExperimentLaunchState() from COMPLETED to FAILED returned error %v, want %v", err, grpcerr.ErrInternal)
	}
}

func TestUpdateExperimentLaunchState_StudyControllerAuthz(t *testing.T) {
	ctx := context.Background()
	xidAcls := &xidmsgpb.XidAcls{
		Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "alice@example.com"}}},
	}

	t.Run("study_controller_completes_study_skips_xid_and_clears_acls", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationErr: errors.New("should not check XID WRITER for study controller"),
			getXidEntryResp:           &xidmsgpb.XidEntry{Name: proto.String("xids/123"), Acls: xidAcls},
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				Title:          "study",
				ExperimentType: msgpb.Experiment_STUDY,
				Acls:           xidAcls,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_ACTIVE,
					LaunchState: msgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withXidClient(xidClient),
			withStorage(st),
		)

		got, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchState() returned unexpected error: %v", err)
		}
		if got.GetStatus().GetLaunchState() != msgpb.ExperimentStatus_COMPLETED {
			t.Errorf("LaunchState = %v, want COMPLETED", got.GetStatus().GetLaunchState())
		}
		if got.GetStatus().GetActiveState() != msgpb.ExperimentStatus_INACTIVE {
			t.Errorf("ActiveState = %v, want INACTIVE", got.GetStatus().GetActiveState())
		}
		if got.GetAcls() != nil {
			t.Errorf("Acls = %v, want nil", got.GetAcls())
		}
		if xidClient.getXidEntryCalls != 0 {
			t.Errorf("getXidEntryCalls = %d, want 0", xidClient.getXidEntryCalls)
		}
	})

	t.Run("study_controller_completes_study_with_active_wu_stays_active", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationErr: errors.New("should not check XID WRITER"),
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				Title:          "study",
				ExperimentType: msgpb.Experiment_STUDY,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_ACTIVE,
					LaunchState: msgpb.ExperimentStatus_LAUNCHING,
					ChildStateCounts: []*msgpb.ExperimentStatus_StateCount{
						{State: msgpb.WorkUnitStatus_RUNNING, Count: 1},
					},
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withXidClient(xidClient),
			withStorage(st),
		)

		got, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchState() returned unexpected error: %v", err)
		}
		if got.GetStatus().GetActiveState() != msgpb.ExperimentStatus_ACTIVE {
			t.Errorf("ActiveState = %v, want ACTIVE", got.GetStatus().GetActiveState())
		}
		if got.GetAcls() != nil {
			t.Errorf("Acls = %v, want nil", got.GetAcls())
		}
	})

	t.Run("study_controller_idempotent_retry_on_completed_study", func(t *testing.T) {
		xidClient := &mockXidClient{}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STUDY,
				Acls:           xidAcls,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_INACTIVE,
					LaunchState: msgpb.ExperimentStatus_COMPLETED,
				},
			},
			UpdateExperimentStatusErr: errors.New("should not mutate storage on idempotent retry"),
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withXidClient(xidClient),
			withStorage(st),
		)

		got, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchState() returned unexpected error: %v", err)
		}
		if got.GetStatus().GetLaunchState() != msgpb.ExperimentStatus_COMPLETED {
			t.Errorf("LaunchState = %v, want COMPLETED", got.GetStatus().GetLaunchState())
		}
		if got.GetAcls() != nil {
			t.Errorf("Acls = %v, want nil", got.GetAcls())
		}
		if xidClient.getXidEntryCalls != 0 {
			t.Errorf("getXidEntryCalls = %d, want 0", xidClient.getXidEntryCalls)
		}
	})

	t.Run("study_controller_rejected_when_study_is_failed", func(t *testing.T) {
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STUDY,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_INACTIVE,
					LaunchState: msgpb.ExperimentStatus_FAILED,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withStorage(st),
		)

		_, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if !errors.Is(err, grpcerr.ErrFailedPrecondition) {
			t.Errorf("error = %v, want ErrFailedPrecondition", err)
		}
	})

	t.Run("study_controller_denied_on_standard_even_with_writer_acl", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STANDARD,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_ACTIVE,
					LaunchState: msgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withXidClient(xidClient),
			withStorage(st),
		)

		_, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want ErrPermissionDenied", err)
		}
	})

	t.Run("study_controller_denied_on_failed_even_with_writer_acl", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STUDY,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_ACTIVE,
					LaunchState: msgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withXidClient(xidClient),
			withStorage(st),
		)

		_, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_FAILED,
		})
		if !errors.Is(err, grpcerr.ErrPermissionDenied) {
			t.Errorf("error = %v, want ErrPermissionDenied", err)
		}
	})

	t.Run("empty_or_mismatched_sa_fails_closed_when_lacking_writer_acl", func(t *testing.T) {
		for _, tc := range []struct {
			name string
			sa   string
		}{
			{name: "empty_sa", sa: ""},
			{name: "mismatched_sa", sa: "other-sa@example.iam.gserviceaccount.com"},
		} {
			t.Run(tc.name, func(t *testing.T) {
				xidClient := &mockXidClient{
					checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(false)},
				}
				st := &storage.MockStorage{
					ComponentRepository: newHPOComponentRepo(tc.sa),
					Experiment: &msgpb.Experiment{
						Name:           "experiments/123",
						ExperimentType: msgpb.Experiment_STUDY,
						Status: &msgpb.ExperimentStatus{
							ActiveState: msgpb.ExperimentStatus_ACTIVE,
							LaunchState: msgpb.ExperimentStatus_LAUNCHING,
						},
					},
				}
				srv := newTestServer(t,
					withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
					withXidClient(xidClient),
					withStorage(st),
				)

				_, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
					Name:        "experiments/123",
					LaunchState: msgpb.ExperimentStatus_COMPLETED,
				})
				if !errors.Is(err, grpcerr.ErrPermissionDenied) {
					t.Errorf("error = %v, want ErrPermissionDenied", err)
				}
			})
		}
	})

	t.Run("catalog_lookup_error_fails_closed_with_internal", func(t *testing.T) {
		st := &storage.MockStorage{
			ComponentRepository: &storage.MockComponentRepository{GetActiveComponentErr: errors.New("spanner unavailable")},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: testStudyControllerSA}),
			withStorage(st),
		)

		_, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if !errors.Is(err, grpcerr.ErrInternal) {
			t.Errorf("error = %v, want ErrInternal", err)
		}
	})

	t.Run("regular_writer_rejected_with_failed_precondition_for_completed_on_study", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STUDY,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_ACTIVE,
					LaunchState: msgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: "alice@example.com"}),
			withXidClient(xidClient),
			withStorage(st),
		)

		_, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_COMPLETED,
		})
		if !errors.Is(err, grpcerr.ErrFailedPrecondition) {
			t.Errorf("error = %v, want ErrFailedPrecondition", err)
		}
	})

	t.Run("regular_writer_allowed_for_failed_on_study", func(t *testing.T) {
		xidClient := &mockXidClient{
			checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)},
			getXidEntryResp:            &xidmsgpb.XidEntry{Name: proto.String("xids/123"), Acls: xidAcls},
		}
		st := &storage.MockStorage{
			ComponentRepository: newHPOComponentRepo(testStudyControllerSA),
			Experiment: &msgpb.Experiment{
				Name:           "experiments/123",
				ExperimentType: msgpb.Experiment_STUDY,
				Status: &msgpb.ExperimentStatus{
					ActiveState: msgpb.ExperimentStatus_ACTIVE,
					LaunchState: msgpb.ExperimentStatus_LAUNCHING,
				},
			},
		}
		srv := newTestServer(t,
			withAuthorizer(&mockAuthenticator{email: "alice@example.com"}),
			withXidClient(xidClient),
			withStorage(st),
		)

		got, err := srv.UpdateExperimentLaunchState(ctx, &msgpb.UpdateExperimentLaunchStateRequest{
			Name:        "experiments/123",
			LaunchState: msgpb.ExperimentStatus_FAILED,
		})
		if err != nil {
			t.Fatalf("UpdateExperimentLaunchState(FAILED) returned unexpected error: %v", err)
		}
		if got.GetStatus().GetLaunchState() != msgpb.ExperimentStatus_FAILED {
			t.Errorf("LaunchState = %v, want FAILED", got.GetStatus().GetLaunchState())
		}
		if !proto.Equal(got.GetAcls(), xidAcls) {
			t.Errorf("Acls = %v, want %v", got.GetAcls(), xidAcls)
		}
		if xidClient.getXidEntryCalls != 1 {
			t.Errorf("getXidEntryCalls = %d, want 1", xidClient.getXidEntryCalls)
		}
	})
}
