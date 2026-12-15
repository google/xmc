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

	"google.golang.org/protobuf/proto"
	msgpb "xmanager_cloud/api/protos/experiment"
	xidmsgpb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/storage"
)

// studyControllerAuthzCase is one caller scenario of the study controller authorization fallback.
type studyControllerAuthzCase struct {
	name             string
	caller           string
	components       storage.ComponentRepository
	experimentType   msgpb.Experiment_ExperimentType
	xidAuthorized    bool
	xidErr           error
	wantErr          error
	wantCatalogCalls int
}

// studyControllerAuthzCases covers users, the study controller, and fail-closed configurations.
func studyControllerAuthzCases() []studyControllerAuthzCase {
	return []studyControllerAuthzCase{
		{
			name:           "authorized_user_skips_catalog",
			caller:         "alice@example.com",
			components:     newHPOComponentRepo(testStudyControllerSA),
			experimentType: msgpb.Experiment_STUDY,
			xidAuthorized:  true,
		},
		{
			name:             "controller_allowed_on_study_when_xid_denies",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			wantCatalogCalls: 1,
		},
		{
			name:             "controller_allowed_on_study_during_xid_outage",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			xidErr:           grpcerr.ErrInternal,
			wantCatalogCalls: 1,
		},
		{
			name:             "controller_denied_on_standard_experiment",
			caller:           testStudyControllerSA,
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STANDARD,
			wantErr:          grpcerr.ErrPermissionDenied,
			wantCatalogCalls: 1,
		},
		{
			name:             "other_user_denied",
			caller:           "bob@example.com",
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			wantErr:          grpcerr.ErrPermissionDenied,
			wantCatalogCalls: 1,
		},
		{
			name:             "other_user_gets_xid_error",
			caller:           "bob@example.com",
			components:       newHPOComponentRepo(testStudyControllerSA),
			experimentType:   msgpb.Experiment_STUDY,
			xidErr:           grpcerr.ErrInternal,
			wantErr:          grpcerr.ErrInternal,
			wantCatalogCalls: 1,
		},
		{
			name:           "xid_not_found_skips_catalog",
			caller:         testStudyControllerSA,
			components:     newHPOComponentRepo(testStudyControllerSA),
			experimentType: msgpb.Experiment_STUDY,
			xidErr:         grpcerr.ErrNotFound,
			wantErr:        grpcerr.ErrNotFound,
		},
		{
			name:             "controller_without_hpo_component_denied",
			caller:           testStudyControllerSA,
			components:       &storage.MockComponentRepository{},
			experimentType:   msgpb.Experiment_STUDY,
			wantErr:          grpcerr.ErrPermissionDenied,
			wantCatalogCalls: 1,
		},
		{
			name:             "catalog_error_returns_internal",
			caller:           testStudyControllerSA,
			components:       &storage.MockComponentRepository{GetActiveComponentErr: errors.New("db outage")},
			experimentType:   msgpb.Experiment_STUDY,
			wantErr:          grpcerr.ErrInternal,
			wantCatalogCalls: 1,
		},
	}
}

// newStudyControllerAuthzServer returns a server for tc backed by mock storage holding a LAUNCHING
// experiment 123 and one work unit.
func newStudyControllerAuthzServer(t *testing.T, tc studyControllerAuthzCase) (*Server, *countingComponentRepository, *mockXidClient) {
	t.Helper()
	counting := &countingComponentRepository{ComponentRepository: tc.components}
	mockStorage := &storage.MockStorage{
		Experiment: &msgpb.Experiment{
			Name:           "experiments/123",
			ExperimentType: tc.experimentType,
			Status:         &msgpb.ExperimentStatus{LaunchState: msgpb.ExperimentStatus_LAUNCHING},
		},
		ListWorkUnitsResp:   []*msgpb.WorkUnit{{Name: "experiments/123/workUnits/1"}},
		ComponentRepository: counting,
	}
	xidClient := &mockXidClient{
		checkUserAuthorizationResp: &xidmsgpb.CheckUserAuthorizationResponse{Authorized: proto.Bool(tc.xidAuthorized)},
		checkUserAuthorizationErr:  tc.xidErr,
		getXidEntryResp:            &xidmsgpb.XidEntry{Name: proto.String("xids/123")},
	}
	srv := newTestServer(t,
		withStorage(mockStorage),
		withAuthorizer(&mockAuthenticator{email: tc.caller}),
		withXidClient(xidClient),
	)
	return srv, counting, xidClient
}

// checkAuthzResult compares err and the catalog lookup count with tc.
func checkAuthzResult(t *testing.T, tc studyControllerAuthzCase, counting *countingComponentRepository, err error) {
	t.Helper()
	if counting.calls != tc.wantCatalogCalls {
		t.Errorf("catalog lookups = %d, want %d", counting.calls, tc.wantCatalogCalls)
	}
	if tc.wantErr == nil && err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if tc.wantErr != nil && !errors.Is(err, tc.wantErr) {
		t.Errorf("error = %v, want %v", err, tc.wantErr)
	}
}

func TestListWorkUnits_StudyControllerAuthz(t *testing.T) {
	for _, tc := range studyControllerAuthzCases() {
		t.Run(tc.name, func(t *testing.T) {
			srv, counting, _ := newStudyControllerAuthzServer(t, tc)
			got, err := srv.ListWorkUnits(context.Background(), &msgpb.ListWorkUnitsRequest{Parent: "experiments/123", PageSize: 10})
			checkAuthzResult(t, tc, counting, err)
			if err == nil && len(got.GetWorkUnits()) != 1 {
				t.Errorf("ListWorkUnits() returned %d work units, want 1", len(got.GetWorkUnits()))
			}
		})
	}
}

func TestUpdateExperimentLaunchState_StudyControllerAuthz(t *testing.T) {
	for _, tc := range studyControllerAuthzCases() {
		t.Run(tc.name, func(t *testing.T) {
			srv, counting, xidClient := newStudyControllerAuthzServer(t, tc)
			got, err := srv.UpdateExperimentLaunchState(context.Background(), &msgpb.UpdateExperimentLaunchStateRequest{
				Name:        "experiments/123",
				LaunchState: msgpb.ExperimentStatus_COMPLETED,
			})
			checkAuthzResult(t, tc, counting, err)
			if err != nil {
				return
			}
			if got.GetStatus().GetLaunchState() != msgpb.ExperimentStatus_COMPLETED {
				t.Errorf("UpdateExperimentLaunchState() launch state = %v, want COMPLETED", got.GetStatus().GetLaunchState())
			}
			// The study controller holds no XID role, so the ACL lookup is skipped for it.
			wantXidCalls := 1
			if tc.wantCatalogCalls > 0 {
				wantXidCalls = 0
			}
			if xidClient.getXidEntryCalls != wantXidCalls {
				t.Errorf("GetXidEntry calls = %d, want %d", xidClient.getXidEntryCalls, wantXidCalls)
			}
		})
	}
}
