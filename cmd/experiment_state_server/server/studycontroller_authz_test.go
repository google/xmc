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

	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	msgpb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
)

// authzACLs are the XID ACLs that the XID service returns for experiment 123.
var authzACLs = &xidmsgpb.XidAcls{
	Owners: []*xidmsgpb.XidAcls_Role{{Principal: &xidmsgpb.XidAcls_Role_User{User: "alice@example.com"}}},
}

// studyControllerAuthzCase is one caller scenario of the study controller authorization fallback.
// listErr and updateErr are the expected errors of ListWorkUnits and of UpdateExperimentLaunchState
// to COMPLETED; nil means success.
type studyControllerAuthzCase struct {
	name             string
	caller           string
	components       storage.ComponentRepository
	experimentType   msgpb.Experiment_ExperimentType
	fetchErr         error
	xidAuthorized    bool
	xidErr           error
	listErr          error
	updateErr        error
	wantCatalogCalls int
	// viaController reports whether a successful call was admitted as the study controller.
	viaController bool
}

// studyControllerAuthzCases covers users, the study controller, and fail-closed configurations.
func studyControllerAuthzCases() []studyControllerAuthzCase {
	return []studyControllerAuthzCase{
		{
			name:           "authorized_user_on_standard_skips_catalog",
			caller:         "alice@example.com",
			components:     newHPOComponentRepo(testStudyControllerSA),
			experimentType: msgpb.Experiment_STANDARD,
			xidAuthorized:  true,
		},
		{
			name:           "authorized_user_cannot_complete_study",
			caller:         "alice@example.com",
			components:     newHPOComponentRepo(testStudyControllerSA),
			experimentType: msgpb.Experiment_STUDY,
			xidAuthorized:  true,
			updateErr:      grpcerr.ErrFailedPrecondition,
		},
		{
			name:             "controller_allowed_on_study_when_xid_denies",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			wantCatalogCalls: 1,
			viaController:    true,
		},
		{
			name:             "controller_allowed_on_study_during_xid_outage",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			xidErr:           grpcerr.ErrInternal,
			wantCatalogCalls: 1,
			viaController:    true,
		},
		{
			name:             "controller_denied_on_standard_experiment",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STANDARD,
			listErr:          grpcerr.ErrPermissionDenied,
			updateErr:        grpcerr.ErrPermissionDenied,
			wantCatalogCalls: 1,
		},
		{
			name:             "controller_on_missing_experiment_gets_not_found",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			fetchErr:         status.Error(codes.NotFound, "no experiment"),
			listErr:          grpcerr.ErrNotFound,
			updateErr:        grpcerr.ErrNotFound,
			wantCatalogCalls: 1,
		},
		{
			name:             "controller_on_storage_error_gets_internal",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			fetchErr:         errors.New("db outage"),
			listErr:          grpcerr.ErrInternal,
			updateErr:        grpcerr.ErrInternal,
			wantCatalogCalls: 1,
		},
		{
			name:             "other_user_denied",
			caller:           "bob@example.com",
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			listErr:          grpcerr.ErrPermissionDenied,
			updateErr:        grpcerr.ErrPermissionDenied,
			wantCatalogCalls: 1,
		},
		{
			name:             "other_user_gets_xid_error",
			caller:           "bob@example.com",
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			xidErr:           grpcerr.ErrInternal,
			listErr:          grpcerr.ErrInternal,
			updateErr:        grpcerr.ErrInternal,
			wantCatalogCalls: 1,
		},
		{
			name:           "xid_not_found_skips_catalog",
			caller:         testStudyControllerSA,
			components:     newHPOComponentRepo(testStudyControllerSA),
			experimentType: msgpb.Experiment_STUDY,
			xidErr:         grpcerr.ErrNotFound,
			listErr:        grpcerr.ErrNotFound,
			updateErr:      grpcerr.ErrNotFound,
		},
		{
			name:             "controller_without_hpo_component_denied",
			caller:           testStudyControllerSA,
			components:       &storage.MockComponentRepository{},
			experimentType:   msgpb.Experiment_STUDY,
			listErr:          grpcerr.ErrPermissionDenied,
			updateErr:        grpcerr.ErrPermissionDenied,
			wantCatalogCalls: 1,
		},
		{
			name:             "catalog_error_returns_internal",
			caller:           testStudyControllerSA,
			components:       &storage.MockComponentRepository{GetActiveComponentErr: errors.New("db outage")},
			experimentType:   msgpb.Experiment_STUDY,
			listErr:          grpcerr.ErrInternal,
			updateErr:        grpcerr.ErrInternal,
			wantCatalogCalls: 1,
		},
	}
}

// newStudyControllerAuthzServer returns a server for tc backed by mock storage holding a LAUNCHING
// experiment 123 with one work unit.
func newStudyControllerAuthzServer(t *testing.T, tc studyControllerAuthzCase) (*Server, *countingComponentRepository, *mockXidClient) {
	t.Helper()
	counting := &countingComponentRepository{ComponentRepository: tc.components}
	mockStorage := &storage.MockStorage{
		Experiment: &msgpb.Experiment{
			Name:           "experiments/123",
			ExperimentType: tc.experimentType,
			Status:         &msgpb.ExperimentStatus{LaunchState: msgpb.ExperimentStatus_LAUNCHING},
		},
		FetchExperimentErr:  tc.fetchErr,
		ListWorkUnitsResp:   []*msgpb.WorkUnit{{Name: "experiments/123/workUnits/1"}},
		ComponentRepository: counting,
	}
	xidClient := &mockXidClient{
		checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(tc.xidAuthorized)},
		checkUserAuthorizationErr:  tc.xidErr,
		getXidEntryResp:            &xidmsgpb.XidEntry{Name: proto.String("xids/123"), Acls: authzACLs},
	}
	srv := newTestServer(t,
		withStorage(mockStorage),
		withAuthorizer(&mockAuthenticator{email: tc.caller}),
		withXidClient(xidClient),
	)
	return srv, counting, xidClient
}

// checkAuthzResult compares err and the catalog lookup count with the expectation.
func checkAuthzResult(t *testing.T, wantErr error, wantCatalogCalls int, counting *countingComponentRepository, err error) {
	t.Helper()
	if counting.calls != wantCatalogCalls {
		t.Errorf("catalog lookups = %d, want %d", counting.calls, wantCatalogCalls)
	}
	if wantErr == nil && err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if wantErr != nil && !errors.Is(err, wantErr) {
		t.Errorf("error = %v, want %v", err, wantErr)
	}
}

// checkAuthorizationRequest requires exactly one XID check of role for caller on xids/123.
func checkAuthorizationRequest(t *testing.T, xidClient *mockXidClient, caller string, role xidmsgpb.XidAcls_RoleType) {
	t.Helper()
	want := []*xidmsgpb.CheckUserAuthorizationRequest{{Name: proto.String("xids/123"), User: proto.String(caller), RoleType: role.Enum()}}
	if diff := cmp.Diff(want, xidClient.checkUserAuthorizationReqs, protocmp.Transform()); diff != "" {
		t.Errorf("CheckUserAuthorization requests mismatch (-want +got):\n%s", diff)
	}
}

func TestListWorkUnits_StudyControllerAuthz(t *testing.T) {
	for _, tc := range studyControllerAuthzCases() {
		t.Run(tc.name, func(t *testing.T) {
			srv, counting, xidClient := newStudyControllerAuthzServer(t, tc)
			got, err := srv.ListWorkUnits(context.Background(), &msgpb.ListWorkUnitsRequest{Parent: "experiments/123", PageSize: 10})
			checkAuthzResult(t, tc.listErr, tc.wantCatalogCalls, counting, err)
			checkAuthorizationRequest(t, xidClient, tc.caller, xidmsgpb.XidAcls_READER)
			if err == nil && len(got.GetWorkUnits()) != 1 {
				t.Errorf("ListWorkUnits() returned %d work units, want 1", len(got.GetWorkUnits()))
			}
		})
	}
}

func TestSearchWorkUnits_DeniesStudyController(t *testing.T) {
	tc := studyControllerAuthzCase{
		caller:         testStudyControllerSA,
		components:     newHPOComponentRepo(testStudyControllerSA),
		experimentType: msgpb.Experiment_STUDY,
	}
	srv, counting, xidClient := newStudyControllerAuthzServer(t, tc)
	_, err := srv.SearchWorkUnits(context.Background(), &msgpb.ListWorkUnitsRequest{Parent: "experiments/123", PageSize: 10})
	checkAuthzResult(t, grpcerr.ErrPermissionDenied, 0, counting, err)
	checkAuthorizationRequest(t, xidClient, testStudyControllerSA, xidmsgpb.XidAcls_READER)
}

func TestUpdateExperimentLaunchState_StudyControllerAuthz(t *testing.T) {
	for _, tc := range studyControllerAuthzCases() {
		t.Run(tc.name, func(t *testing.T) {
			srv, counting, xidClient := newStudyControllerAuthzServer(t, tc)
			got, err := srv.UpdateExperimentLaunchState(context.Background(), &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        "experiments/123",
				LaunchState: msgpb.ExperimentStatus_COMPLETED,
			})
			checkAuthzResult(t, tc.updateErr, tc.wantCatalogCalls, counting, err)
			checkAuthorizationRequest(t, xidClient, tc.caller, xidmsgpb.XidAcls_WRITER)
			if err != nil {
				return
			}
			if got.GetStatus().GetLaunchState() != msgpb.ExperimentStatus_COMPLETED {
				t.Errorf("UpdateExperimentLaunchState() launch state = %v, want COMPLETED", got.GetStatus().GetLaunchState())
			}
			// The study controller holds no XID role, so it gets no ACLs; users get the XID ACLs.
			wantACLs := authzACLs
			if tc.viaController {
				wantACLs = nil
			}
			if diff := cmp.Diff(wantACLs, got.GetAcls(), protocmp.Transform()); diff != "" {
				t.Errorf("UpdateExperimentLaunchState() ACLs mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestUpdateExperimentLaunchState_UserMayFailStudy(t *testing.T) {
	tc := studyControllerAuthzCase{
		caller:         "alice@example.com",
		components:     newHPOComponentRepo(testStudyControllerSA),
		experimentType: msgpb.Experiment_STUDY,
		xidAuthorized:  true,
	}
	srv, _, _ := newStudyControllerAuthzServer(t, tc)
	got, err := srv.UpdateExperimentLaunchState(context.Background(), &msgpb.UpdateExperimentLaunchStateRequest{
		Name:        "experiments/123",
		LaunchState: msgpb.ExperimentStatus_FAILED,
	})
	if err != nil {
		t.Fatalf("UpdateExperimentLaunchState(FAILED) unexpected error: %v", err)
	}
	if got.GetStatus().GetLaunchState() != msgpb.ExperimentStatus_FAILED {
		t.Errorf("UpdateExperimentLaunchState() launch state = %v, want FAILED", got.GetStatus().GetLaunchState())
	}
}
