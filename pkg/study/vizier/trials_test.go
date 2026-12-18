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

package vizier

import (
	"context"
	"sync"
	"testing"

	"cloud.google.com/go/longrunning/autogen/longrunningpb"
	"github.com/google/go-cmp/cmp"
	rpcstatuspb "google.golang.org/genproto/googleapis/rpc/status"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	anypb "google.golang.org/protobuf/types/known/anypb"
	structpb "google.golang.org/protobuf/types/known/structpb"
	"xmanager_cloud/pkg/study"
	"xmanager_cloud/pkg/study/vizierpb"
)

// fakeTrialServer serves the Vizier trial RPCs from canned responses and records requests.
type fakeTrialServer struct {
	vizierpb.UnimplementedVizierServiceServer
	mu           sync.Mutex
	listPages    []*vizierpb.ListTrialsResponse
	listErr      error
	listReqs     []*vizierpb.ListTrialsRequest
	suggestOp    *longrunningpb.Operation
	suggestErr   error
	suggestReqs  []*vizierpb.SuggestTrialsRequest
	completeErr  error
	completeReqs []*vizierpb.CompleteTrialRequest
	setStateErr  error
	setStateReqs []*vizierpb.SetStudyStateRequest
	studyState   vizierpb.Study_State
	getStudyErr  error
	getStudyReqs []*vizierpb.GetStudyRequest
}

func (s *fakeTrialServer) ListTrials(_ context.Context, req *vizierpb.ListTrialsRequest) (*vizierpb.ListTrialsResponse, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.listReqs = append(s.listReqs, proto.Clone(req).(*vizierpb.ListTrialsRequest))
	if s.listErr != nil {
		return nil, s.listErr
	}
	return s.listPages[len(s.listReqs)-1], nil
}

func (s *fakeTrialServer) SuggestTrials(_ context.Context, req *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.suggestReqs = append(s.suggestReqs, proto.Clone(req).(*vizierpb.SuggestTrialsRequest))
	return s.suggestOp, s.suggestErr
}

func (s *fakeTrialServer) CompleteTrial(_ context.Context, req *vizierpb.CompleteTrialRequest) (*vizierpb.Trial, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.completeReqs = append(s.completeReqs, proto.Clone(req).(*vizierpb.CompleteTrialRequest))
	if s.completeErr != nil {
		return nil, s.completeErr
	}
	return &vizierpb.Trial{}, nil
}

func (s *fakeTrialServer) SetStudyState(_ context.Context, req *vizierpb.SetStudyStateRequest) (*vizierpb.Study, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.setStateReqs = append(s.setStateReqs, proto.Clone(req).(*vizierpb.SetStudyStateRequest))
	if s.setStateErr != nil {
		return nil, s.setStateErr
	}
	return &vizierpb.Study{State: req.GetState()}, nil
}

func (s *fakeTrialServer) GetStudy(_ context.Context, req *vizierpb.GetStudyRequest) (*vizierpb.Study, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.getStudyReqs = append(s.getStudyReqs, proto.Clone(req).(*vizierpb.GetStudyRequest))
	if s.getStudyErr != nil {
		return nil, s.getStudyErr
	}
	return &vizierpb.Study{Name: req.GetName(), State: s.studyState}, nil
}

func newTrialEngine(t *testing.T, srv *fakeTrialServer) *Engine {
	t.Helper()
	c, _ := dialBufconn(t, func(gs *grpc.Server) { vizierpb.RegisterVizierServiceServer(gs, srv) })
	engine, err := NewEngine(c)
	if err != nil {
		t.Fatalf("NewEngine() error = %v", err)
	}
	return engine
}

func vizierTrial(id string, state vizierpb.Trial_State, lr float64) *vizierpb.Trial {
	return &vizierpb.Trial{
		Id:    id,
		State: state,
		Parameters: []*vizierpb.Trial_Parameter{
			{ParameterId: "lr", Value: structpb.NewNumberValue(lr)},
			{ParameterId: "opt", Value: structpb.NewStringValue("adam")},
		},
	}
}

func engineTrial(id string, state vizierpb.Trial_State, lr float64) study.Trial {
	return study.Trial{
		ID:         id,
		Completed:  state == vizierpb.Trial_SUCCEEDED || state == vizierpb.Trial_INFEASIBLE,
		Active:     state == vizierpb.Trial_ACTIVE,
		Parameters: &structpb.Struct{Fields: map[string]*structpb.Value{"lr": structpb.NewNumberValue(lr), "opt": structpb.NewStringValue("adam")}},
	}
}

// suggestOperation returns a done operation holding resp serialized without a type URL, as OSS
// Vizier returns it.
func suggestOperation(t *testing.T, resp *vizierpb.SuggestTrialsResponse) *longrunningpb.Operation {
	t.Helper()
	b, err := proto.Marshal(resp)
	if err != nil {
		t.Fatalf("proto.Marshal() error = %v", err)
	}
	return &longrunningpb.Operation{Name: "op", Done: true, Result: &longrunningpb.Operation_Response{Response: &anypb.Any{Value: b}}}
}

func TestEngine_ListTrials_Paginates(t *testing.T) {
	t.Parallel()
	srv := &fakeTrialServer{listPages: []*vizierpb.ListTrialsResponse{
		{Trials: []*vizierpb.Trial{vizierTrial("1", vizierpb.Trial_SUCCEEDED, 0.1)}, NextPageToken: "p2"},
		{Trials: []*vizierpb.Trial{vizierTrial("2", vizierpb.Trial_ACTIVE, 0.2), vizierTrial("3", vizierpb.Trial_INFEASIBLE, 0.3)}},
	}}
	got, err := newTrialEngine(t, srv).ListTrials(context.Background(), 42)
	if err != nil {
		t.Fatalf("ListTrials() error = %v", err)
	}
	want := []study.Trial{engineTrial("1", vizierpb.Trial_SUCCEEDED, 0.1), engineTrial("2", vizierpb.Trial_ACTIVE, 0.2), engineTrial("3", vizierpb.Trial_INFEASIBLE, 0.3)}
	if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
		t.Errorf("ListTrials() mismatch (-want +got):\n%s", diff)
	}
	wantReqs := []*vizierpb.ListTrialsRequest{
		{Parent: "owners/xmc/studies/study-42"},
		{Parent: "owners/xmc/studies/study-42", PageToken: "p2"},
	}
	if diff := cmp.Diff(wantReqs, srv.listReqs, protocmp.Transform()); diff != "" {
		t.Errorf("ListTrials requests mismatch (-want +got):\n%s", diff)
	}
}

func TestEngine_ListTrials_PropagatesError(t *testing.T) {
	t.Parallel()
	srv := &fakeTrialServer{listErr: status.Error(codes.Unavailable, "down")}
	_, err := newTrialEngine(t, srv).ListTrials(context.Background(), 42)
	if status.Code(err) != codes.Unavailable {
		t.Errorf("ListTrials() error = %v, want code Unavailable", err)
	}
}

func TestEngine_SuggestTrials(t *testing.T) {
	t.Parallel()
	okResp := &vizierpb.SuggestTrialsResponse{Trials: []*vizierpb.Trial{vizierTrial("7", vizierpb.Trial_ACTIVE, 0.01)}}
	tests := []struct {
		name    string
		count   int
		op      func(t *testing.T) *longrunningpb.Operation
		rpcErr  error
		want    []study.Trial
		wantErr bool
		wantRPC bool
		// wantCode is the expected gRPC code of an RPC error, when set.
		wantCode codes.Code
	}{
		{
			name:    "decodes untyped response",
			count:   2,
			op:      func(t *testing.T) *longrunningpb.Operation { return suggestOperation(t, okResp) },
			want:    []study.Trial{engineTrial("7", vizierpb.Trial_ACTIVE, 0.01)},
			wantRPC: true,
		},
		{name: "zero count skips rpc", count: 0},
		{
			name:  "operation error",
			count: 1,
			op: func(*testing.T) *longrunningpb.Operation {
				return &longrunningpb.Operation{Done: true, Result: &longrunningpb.Operation_Error{Error: &rpcstatuspb.Status{Code: 13, Message: "pythia failed"}}}
			},
			wantErr: true,
			wantRPC: true,
		},
		{
			name:    "operation not done",
			count:   1,
			op:      func(*testing.T) *longrunningpb.Operation { return &longrunningpb.Operation{Name: "op"} },
			wantErr: true,
			wantRPC: true,
		},
		{
			name:  "undecodable response",
			count: 1,
			op: func(*testing.T) *longrunningpb.Operation {
				return &longrunningpb.Operation{Done: true, Result: &longrunningpb.Operation_Response{Response: &anypb.Any{Value: []byte{0xff}}}}
			},
			wantErr: true,
			wantRPC: true,
		},
		{name: "rpc error", count: 1, rpcErr: status.Error(codes.Unavailable, "down"), wantErr: true, wantRPC: true, wantCode: codes.Unavailable},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			srv := &fakeTrialServer{suggestErr: tt.rpcErr}
			if tt.op != nil {
				srv.suggestOp = tt.op(t)
			}
			got, err := newTrialEngine(t, srv).SuggestTrials(context.Background(), 42, tt.count, "study-42")
			if (err != nil) != tt.wantErr {
				t.Fatalf("SuggestTrials() error = %v, wantErr %v", err, tt.wantErr)
			}
			if tt.wantCode != codes.OK && status.Code(err) != tt.wantCode {
				t.Errorf("SuggestTrials() error code = %v, want %v", status.Code(err), tt.wantCode)
			}
			if diff := cmp.Diff(tt.want, got, protocmp.Transform()); diff != "" {
				t.Errorf("SuggestTrials() mismatch (-want +got):\n%s", diff)
			}
			if gotRPC := len(srv.suggestReqs) == 1; gotRPC != tt.wantRPC {
				t.Fatalf("SuggestTrials RPC sent = %v, want %v", gotRPC, tt.wantRPC)
			}
			if !tt.wantRPC {
				return
			}
			wantReq := &vizierpb.SuggestTrialsRequest{Parent: "owners/xmc/studies/study-42", SuggestionCount: int32(tt.count), ClientId: "study-42"}
			if diff := cmp.Diff(wantReq, srv.suggestReqs[0], protocmp.Transform()); diff != "" {
				t.Errorf("SuggestTrials request mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestEngine_CompleteTrial(t *testing.T) {
	t.Parallel()
	feasibleReq := &vizierpb.CompleteTrialRequest{
		Name:             "owners/xmc/studies/study-42/trials/3",
		FinalMeasurement: &vizierpb.Measurement{Metrics: []*vizierpb.Measurement_Metric{{MetricId: "accuracy", Value: 0.875}}},
	}
	infeasibleReq := &vizierpb.CompleteTrialRequest{
		Name:             "owners/xmc/studies/study-42/trials/3",
		TrialInfeasible:  true,
		InfeasibleReason: "work unit FAILED",
	}
	feasible := study.TrialOutcome{ObjectiveMetricID: "accuracy", ObjectiveValue: 0.875}
	infeasible := study.TrialOutcome{Infeasible: true, InfeasibleReason: "work unit FAILED", ObjectiveMetricID: "accuracy", ObjectiveValue: 1}
	tests := []struct {
		name    string
		outcome study.TrialOutcome
		rpcErr  error
		wantReq *vizierpb.CompleteTrialRequest
		wantErr bool
	}{
		{name: "feasible reports the objective value", outcome: feasible, wantReq: feasibleReq},
		{name: "infeasible ignores the objective", outcome: infeasible, wantReq: infeasibleReq},
		{name: "already completed", outcome: feasible, rpcErr: status.Error(codes.FailedPrecondition, "completed"), wantReq: feasibleReq},
		{name: "already exists", outcome: infeasible, rpcErr: status.Error(codes.AlreadyExists, "completed"), wantReq: infeasibleReq},
		{name: "rpc error", outcome: feasible, rpcErr: status.Error(codes.Unavailable, "down"), wantReq: feasibleReq, wantErr: true},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			srv := &fakeTrialServer{completeErr: tt.rpcErr}
			err := newTrialEngine(t, srv).CompleteTrial(context.Background(), 42, "3", tt.outcome)
			if (err != nil) != tt.wantErr {
				t.Fatalf("CompleteTrial() error = %v, wantErr %v", err, tt.wantErr)
			}
			if tt.wantErr && status.Code(err) != codes.Unavailable {
				t.Errorf("CompleteTrial() error code = %v, want Unavailable", status.Code(err))
			}
			if diff := cmp.Diff([]*vizierpb.CompleteTrialRequest{tt.wantReq}, srv.completeReqs, protocmp.Transform()); diff != "" {
				t.Errorf("CompleteTrial requests mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestEngine_TrialMethodsRejectNilEngine(t *testing.T) {
	t.Parallel()
	var e *Engine
	ctx := context.Background()
	if _, err := e.ListTrials(ctx, 1); err == nil {
		t.Error("(*Engine)(nil).ListTrials() = nil, want error")
	}
	if _, err := e.SuggestTrials(ctx, 1, 1, "c"); err == nil {
		t.Error("(*Engine)(nil).SuggestTrials() = nil, want error")
	}
	if err := e.CompleteTrial(ctx, 1, "1", study.TrialOutcome{}); err == nil {
		t.Error("(*Engine)(nil).CompleteTrial() = nil, want error")
	}
	if err := e.CompleteStudy(ctx, 1); err == nil {
		t.Error("(*Engine)(nil).CompleteStudy() = nil, want error")
	}
	if _, err := e.IsStudyCompleted(ctx, 1); err == nil {
		t.Error("(*Engine)(nil).IsStudyCompleted() = nil, want error")
	}
}

func TestEngine_IsStudyCompleted(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name     string
		state    vizierpb.Study_State
		rpcErr   error
		want     bool
		wantCode codes.Code
	}{
		{name: "active", state: vizierpb.Study_ACTIVE},
		{name: "completed", state: vizierpb.Study_COMPLETED, want: true},
		{name: "rpc error", rpcErr: status.Error(codes.Unavailable, "down"), wantCode: codes.Unavailable},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			srv := &fakeTrialServer{studyState: tt.state, getStudyErr: tt.rpcErr}
			got, err := newTrialEngine(t, srv).IsStudyCompleted(context.Background(), 42)
			if status.Code(err) != tt.wantCode {
				t.Fatalf("IsStudyCompleted() error = %v, want code %v", err, tt.wantCode)
			}
			if got != tt.want {
				t.Errorf("IsStudyCompleted() = %v, want %v", got, tt.want)
			}
			want := []*vizierpb.GetStudyRequest{{Name: "owners/xmc/studies/study-42"}}
			if diff := cmp.Diff(want, srv.getStudyReqs, protocmp.Transform()); diff != "" {
				t.Errorf("GetStudy requests mismatch (-want +got):\n%s", diff)
			}
		})
	}
}

func TestEngine_CompleteStudy(t *testing.T) {
	t.Parallel()
	tests := []struct {
		name     string
		rpcErr   error
		wantCode codes.Code
	}{
		{name: "sets COMPLETED", wantCode: codes.OK},
		{name: "rpc error", rpcErr: status.Error(codes.Unavailable, "down"), wantCode: codes.Unavailable},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Parallel()
			srv := &fakeTrialServer{setStateErr: tt.rpcErr}
			err := newTrialEngine(t, srv).CompleteStudy(context.Background(), 42)
			if status.Code(err) != tt.wantCode {
				t.Fatalf("CompleteStudy() error = %v, want code %v", err, tt.wantCode)
			}
			want := []*vizierpb.SetStudyStateRequest{{Parent: "owners/xmc/studies/study-42", State: vizierpb.Study_COMPLETED}}
			if diff := cmp.Diff(want, srv.setStateReqs, protocmp.Transform()); diff != "" {
				t.Errorf("SetStudyState requests mismatch (-want +got):\n%s", diff)
			}
		})
	}
}
