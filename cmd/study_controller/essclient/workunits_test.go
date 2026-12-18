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

package essclient

import (
	"context"
	"net"
	"sync"
	"testing"

	"github.com/google/go-cmp/cmp"
	"golang.org/x/oauth2"
	"google.golang.org/api/idtoken"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	spb "xmanager_cloud/api/protos/experiment"
)

// fakeTrialESSServer serves the work unit and launch state RPCs used by the study controller.
type fakeTrialESSServer struct {
	spb.UnimplementedExperimentStateServiceServer
	mu          sync.Mutex
	pages       []*spb.ListWorkUnitsResponse
	listReqs    []*spb.ListWorkUnitsRequest
	batchReqs   []*spb.BatchCreateWorkUnitsRequest
	launchReqs  []*spb.UpdateExperimentLaunchStateRequest
	rpcErr      error
	batchResult *spb.BatchCreateWorkUnitsResponse
}

func (f *fakeTrialESSServer) ListWorkUnits(_ context.Context, req *spb.ListWorkUnitsRequest) (*spb.ListWorkUnitsResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.listReqs = append(f.listReqs, proto.Clone(req).(*spb.ListWorkUnitsRequest))
	if f.rpcErr != nil {
		return nil, f.rpcErr
	}
	return f.pages[len(f.listReqs)-1], nil
}

func (f *fakeTrialESSServer) BatchCreateWorkUnits(_ context.Context, req *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.batchReqs = append(f.batchReqs, proto.Clone(req).(*spb.BatchCreateWorkUnitsRequest))
	return f.batchResult, f.rpcErr
}

func (f *fakeTrialESSServer) UpdateExperimentLaunchState(_ context.Context, req *spb.UpdateExperimentLaunchStateRequest) (*spb.Experiment, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.launchReqs = append(f.launchReqs, proto.Clone(req).(*spb.UpdateExperimentLaunchStateRequest))
	return &spb.Experiment{}, f.rpcErr
}

// newTrialClient serves srv on a local port and returns a client for it.
func newTrialClient(t *testing.T, srv *fakeTrialESSServer) *Client {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen() error = %v", err)
	}
	grpcSrv := grpc.NewServer()
	spb.RegisterExperimentStateServiceServer(grpcSrv, srv)
	go func() { _ = grpcSrv.Serve(lis) }()
	t.Cleanup(grpcSrv.Stop)
	client, err := newWithFactory(context.Background(), lis.Addr().String(), "aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
		return stubTokenSource{tok: &oauth2.Token{AccessToken: "token"}}, nil
	})
	if err != nil {
		t.Fatalf("newWithFactory() error = %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client
}

func TestClient_ListAllWorkUnits_FollowsPages(t *testing.T) {
	t.Parallel()
	srv := &fakeTrialESSServer{pages: []*spb.ListWorkUnitsResponse{
		{WorkUnits: []*spb.WorkUnit{{Name: "experiments/1/workUnits/1"}}, NextPageToken: "t2"},
		{WorkUnits: []*spb.WorkUnit{{Name: "experiments/1/workUnits/2"}}},
	}}
	got, err := newTrialClient(t, srv).ListAllWorkUnits(context.Background(), "experiments/1")
	if err != nil {
		t.Fatalf("ListAllWorkUnits() error = %v", err)
	}
	want := []*spb.WorkUnit{{Name: "experiments/1/workUnits/1"}, {Name: "experiments/1/workUnits/2"}}
	if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
		t.Errorf("ListAllWorkUnits() mismatch (-want +got):\n%s", diff)
	}
	wantReqs := []*spb.ListWorkUnitsRequest{
		{Parent: "experiments/1", PageSize: workUnitPageSize},
		{Parent: "experiments/1", PageSize: workUnitPageSize, PageToken: "t2"},
	}
	if diff := cmp.Diff(wantReqs, srv.listReqs, protocmp.Transform()); diff != "" {
		t.Errorf("ListWorkUnits requests mismatch (-want +got):\n%s", diff)
	}
}

func TestClient_BatchCreateWorkUnits(t *testing.T) {
	t.Parallel()
	srv := &fakeTrialESSServer{}
	wus := []*spb.WorkUnit{{TrialId: "1"}, {TrialId: "2"}}
	if err := newTrialClient(t, srv).BatchCreateWorkUnits(context.Background(), "experiments/1", wus); err != nil {
		t.Fatalf("BatchCreateWorkUnits() error = %v", err)
	}
	want := []*spb.BatchCreateWorkUnitsRequest{{
		Parent: "experiments/1",
		Requests: []*spb.CreateWorkUnitRequest{
			{Parent: "experiments/1", WorkUnit: &spb.WorkUnit{TrialId: "1"}},
			{Parent: "experiments/1", WorkUnit: &spb.WorkUnit{TrialId: "2"}},
		},
	}}
	if diff := cmp.Diff(want, srv.batchReqs, protocmp.Transform()); diff != "" {
		t.Errorf("BatchCreateWorkUnits requests mismatch (-want +got):\n%s", diff)
	}
}

func TestClient_UpdateExperimentLaunchState(t *testing.T) {
	t.Parallel()
	srv := &fakeTrialESSServer{}
	if err := newTrialClient(t, srv).UpdateExperimentLaunchState(context.Background(), "experiments/1", spb.ExperimentStatus_COMPLETED); err != nil {
		t.Fatalf("UpdateExperimentLaunchState() error = %v", err)
	}
	want := []*spb.UpdateExperimentLaunchStateRequest{{Name: "experiments/1", LaunchState: spb.ExperimentStatus_COMPLETED}}
	if diff := cmp.Diff(want, srv.launchReqs, protocmp.Transform()); diff != "" {
		t.Errorf("UpdateExperimentLaunchState requests mismatch (-want +got):\n%s", diff)
	}
}

func TestClient_TrialMethodsPropagateErrors(t *testing.T) {
	t.Parallel()
	client := newTrialClient(t, &fakeTrialESSServer{rpcErr: status.Error(codes.PermissionDenied, "denied")})
	ctx := context.Background()
	if _, err := client.ListAllWorkUnits(ctx, "experiments/1"); status.Code(err) != codes.PermissionDenied {
		t.Errorf("ListAllWorkUnits() error = %v, want PermissionDenied", err)
	}
	if err := client.BatchCreateWorkUnits(ctx, "experiments/1", nil); status.Code(err) != codes.PermissionDenied {
		t.Errorf("BatchCreateWorkUnits() error = %v, want PermissionDenied", err)
	}
	if err := client.UpdateExperimentLaunchState(ctx, "experiments/1", spb.ExperimentStatus_COMPLETED); status.Code(err) != codes.PermissionDenied {
		t.Errorf("UpdateExperimentLaunchState() error = %v, want PermissionDenied", err)
	}
	var nilClient *Client
	if _, err := nilClient.ListAllWorkUnits(ctx, "experiments/1"); err == nil {
		t.Error("(*Client)(nil).ListAllWorkUnits() error = nil, want error")
	}
	if err := nilClient.BatchCreateWorkUnits(ctx, "experiments/1", nil); err == nil {
		t.Error("(*Client)(nil).BatchCreateWorkUnits() error = nil, want error")
	}
	if err := nilClient.UpdateExperimentLaunchState(ctx, "experiments/1", spb.ExperimentStatus_COMPLETED); err == nil {
		t.Error("(*Client)(nil).UpdateExperimentLaunchState() error = nil, want error")
	}
}
