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
	"errors"
	"net"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/longrunning/autogen/longrunningpb"
	"github.com/google/go-cmp/cmp"
	spbstatus "google.golang.org/genproto/googleapis/rpc/status"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"
	"google.golang.org/protobuf/types/known/anypb"
	"google.golang.org/protobuf/types/known/structpb"
	"xmanager_cloud/internal/experiment/experimenttest"
	"xmanager_cloud/pkg/study"
	"xmanager_cloud/pkg/study/vizierpb"
)

type fakeVizierServer struct {
	vizierpb.UnimplementedVizierServiceServer
	mu          sync.Mutex
	studies     map[string]*vizierpb.Study
	createReqs  []*vizierpb.CreateStudyRequest
	getReqs     []*vizierpb.GetStudyRequest
	suggestReqs []*vizierpb.SuggestTrialsRequest
	getOpReqs   []*longrunningpb.GetOperationRequest
	suggestFn   func(context.Context, *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error)
	getOpFn     func(context.Context, *longrunningpb.GetOperationRequest) (*longrunningpb.Operation, error)
	createErr   error
	getErr      error
	omitResName bool
}

func (s *fakeVizierServer) CreateStudy(_ context.Context, req *vizierpb.CreateStudyRequest) (*vizierpb.Study, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.createReqs = append(s.createReqs, proto.Clone(req).(*vizierpb.CreateStudyRequest))
	if s.createErr != nil {
		return nil, s.createErr
	}
	if s.studies == nil {
		s.studies = make(map[string]*vizierpb.Study)
	}
	for _, existing := range s.studies {
		if existing.GetDisplayName() == req.GetStudy().GetDisplayName() {
			return proto.Clone(existing).(*vizierpb.Study), nil
		}
	}
	name := req.GetParent() + "/studies/" + req.GetStudy().GetDisplayName()
	created := proto.Clone(req.GetStudy()).(*vizierpb.Study)
	if !s.omitResName {
		created.Name = name
	}
	s.studies[name] = created
	return proto.Clone(created).(*vizierpb.Study), nil
}

func (s *fakeVizierServer) GetStudy(_ context.Context, req *vizierpb.GetStudyRequest) (*vizierpb.Study, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.getReqs = append(s.getReqs, proto.Clone(req).(*vizierpb.GetStudyRequest))
	if s.getErr != nil {
		return nil, s.getErr
	}
	if existing, ok := s.studies[req.GetName()]; ok {
		return proto.Clone(existing).(*vizierpb.Study), nil
	}
	return nil, status.Error(codes.NotFound, "not found")
}

func (s *fakeVizierServer) SuggestTrials(ctx context.Context, req *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error) {
	s.mu.Lock()
	s.suggestReqs = append(s.suggestReqs, proto.Clone(req).(*vizierpb.SuggestTrialsRequest))
	fn := s.suggestFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	return nil, status.Error(codes.Unimplemented, "SuggestTrials not configured")
}

func (s *fakeVizierServer) GetOperation(ctx context.Context, req *longrunningpb.GetOperationRequest) (*longrunningpb.Operation, error) {
	s.mu.Lock()
	s.getOpReqs = append(s.getOpReqs, proto.Clone(req).(*longrunningpb.GetOperationRequest))
	fn := s.getOpFn
	s.mu.Unlock()
	if fn != nil {
		return fn(ctx, req)
	}
	return nil, status.Error(codes.Unimplemented, "GetOperation not configured")
}

func newBufconnEngine(t *testing.T, srv *fakeVizierServer) *Engine {
	t.Helper()
	c, _ := dialBufconn(t, func(gs *grpc.Server) {
		if srv != nil {
			vizierpb.RegisterVizierServiceServer(gs, srv)
		}
	})
	engine, err := NewEngine(c)
	if err != nil {
		t.Fatalf("NewEngine() error = %v", err)
	}
	return engine
}

func TestNewEngine_RejectsNilClient(t *testing.T) {
	t.Parallel()
	if _, err := NewEngine(nil); err == nil {
		t.Fatal("NewEngine(nil) = nil, want error")
	}
	if _, err := NewEngine(&Client{}); err == nil {
		t.Fatal("NewEngine(empty) = nil, want error")
	}
	var nilEngine *Engine
	if _, err := nilEngine.CreateStudy(context.Background(), 1, experimenttest.StudyConfig()); err == nil {
		t.Fatal("(*Engine)(nil).CreateStudy() = nil, want error")
	}
}

func TestEngine_CreateStudy_IdempotentAndValidRequest(t *testing.T) {
	t.Parallel()
	srv := &fakeVizierServer{}
	engine := newBufconnEngine(t, srv)
	cfg := experimenttest.StudyConfig()
	wantSpec, err := ToStudySpec(cfg)
	if err != nil {
		t.Fatalf("ToStudySpec() error = %v", err)
	}

	name1, err := engine.CreateStudy(context.Background(), 42, cfg)
	if err != nil {
		t.Fatalf("first CreateStudy() error = %v", err)
	}
	name2, err := engine.CreateStudy(context.Background(), 42, cfg)
	if err != nil {
		t.Fatalf("second CreateStudy() error = %v", err)
	}
	if name1 != "owners/xmc/studies/study-42" || name2 != name1 {
		t.Errorf("study names = (%q, %q), want %q", name1, name2, "owners/xmc/studies/study-42")
	}
	if len(srv.studies) != 1 || len(srv.getReqs) != 0 {
		t.Fatalf("studies=%d getReqs=%d, want 1 study and 0 GetStudy calls", len(srv.studies), len(srv.getReqs))
	}
	req := srv.createReqs[0]
	if req.GetParent() != "owners/xmc" || req.GetStudy().GetName() != "" || req.GetStudy().GetDisplayName() != "study-42" {
		t.Errorf("CreateStudyRequest = parent:%q name:%q display:%q", req.GetParent(), req.GetStudy().GetName(), req.GetStudy().GetDisplayName())
	}
	if diff := cmp.Diff(wantSpec, req.GetStudy().GetStudySpec(), protocmp.Transform()); diff != "" {
		t.Errorf("StudySpec mismatch (-want +got):\n%s", diff)
	}
}

func TestEngine_CreateStudy_FallbacksAndErrors(t *testing.T) {
	t.Parallel()

	t.Run("AlreadyExists falls back to GetStudy", func(t *testing.T) {
		t.Parallel()
		srv := &fakeVizierServer{
			createErr: status.Error(codes.AlreadyExists, "exists"),
			studies:   map[string]*vizierpb.Study{"owners/xmc/studies/study-7": {Name: "owners/xmc/studies/study-7", DisplayName: "study-7"}},
		}
		name, err := newBufconnEngine(t, srv).CreateStudy(context.Background(), 7, experimenttest.StudyConfig())
		if err != nil || name != "owners/xmc/studies/study-7" || len(srv.getReqs) != 1 {
			t.Fatalf("got name=%q err=%v getReqs=%v", name, err, srv.getReqs)
		}
	})

	t.Run("AlreadyExists GetStudy InvalidArgument stays retryable", func(t *testing.T) {
		t.Parallel()
		srv := &fakeVizierServer{
			createErr: status.Error(codes.AlreadyExists, "exists"),
			getErr:    status.Error(codes.InvalidArgument, "bad get"),
		}
		_, err := newBufconnEngine(t, srv).CreateStudy(context.Background(), 7, experimenttest.StudyConfig())
		if err == nil || errors.Is(err, study.ErrInvalidStudyConfig) {
			t.Fatalf("CreateStudy() error = %v, want retryable non-ErrInvalidStudyConfig", err)
		}
	})

	t.Run("empty Study.Name response falls back to constructed name", func(t *testing.T) {
		t.Parallel()
		name, err := newBufconnEngine(t, &fakeVizierServer{omitResName: true}).CreateStudy(context.Background(), 9, experimenttest.StudyConfig())
		if err != nil || name != "owners/xmc/studies/study-9" {
			t.Fatalf("got name=%q err=%v, want owners/xmc/studies/study-9", name, err)
		}
	})

	t.Run("Unavailable returns retryable error", func(t *testing.T) {
		t.Parallel()
		_, err := newBufconnEngine(t, &fakeVizierServer{createErr: status.Error(codes.Unavailable, "restarting")}).CreateStudy(context.Background(), 7, experimenttest.StudyConfig())
		if err == nil || errors.Is(err, study.ErrInvalidStudyConfig) {
			t.Fatalf("CreateStudy() error = %v, want retryable non-ErrInvalidStudyConfig", err)
		}
	})

	t.Run("InvalidArgument wraps ErrInvalidStudyConfig without server payload", func(t *testing.T) {
		t.Parallel()
		const secretMsg = "SECRET_SERVER_DETAIL"
		_, err := newBufconnEngine(t, &fakeVizierServer{createErr: status.Error(codes.InvalidArgument, secretMsg)}).CreateStudy(context.Background(), 7, experimenttest.StudyConfig())
		if !errors.Is(err, study.ErrInvalidStudyConfig) || strings.Contains(err.Error(), secretMsg) {
			t.Fatalf("CreateStudy() error = %v, want ErrInvalidStudyConfig without %q", err, secretMsg)
		}
	})

	t.Run("invalid xid or StudyConfig short-circuits before RPC", func(t *testing.T) {
		t.Parallel()
		srv := &fakeVizierServer{}
		engine := newBufconnEngine(t, srv)
		if _, err := engine.CreateStudy(context.Background(), 0, experimenttest.StudyConfig()); !errors.Is(err, study.ErrInvalidStudyConfig) {
			t.Fatalf("CreateStudy(0) error = %v, want ErrInvalidStudyConfig", err)
		}
		if _, err := engine.CreateStudy(context.Background(), 5, nil); !errors.Is(err, study.ErrInvalidStudyConfig) {
			t.Fatalf("CreateStudy(nil) error = %v, want ErrInvalidStudyConfig", err)
		}
		if len(srv.createReqs) != 0 {
			t.Fatalf("CreateStudy RPC calls = %d, want 0", len(srv.createReqs))
		}
	})

	t.Run("WaitForReady buffers until server becomes reachable", func(t *testing.T) {
		t.Parallel()
		lis := bufconn.Listen(1 << 20)
		gsrv := grpc.NewServer()
		vizierpb.RegisterVizierServiceServer(gsrv, &fakeVizierServer{})
		go func() { _ = gsrv.Serve(lis) }()
		t.Cleanup(func() { gsrv.Stop(); _ = lis.Close() })

		var attempts atomic.Int32
		client, err := dial("127.0.0.1:7077", grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			if attempts.Add(1) == 1 {
				return nil, errors.New("server not ready yet")
			}
			return lis.DialContext(ctx)
		}))
		if err != nil {
			t.Fatalf("dial() = %v", err)
		}
		t.Cleanup(func() { _ = client.Close() })

		engine, err := NewEngine(client)
		if err != nil {
			t.Fatalf("NewEngine() = %v", err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if name, err := engine.CreateStudy(ctx, 11, experimenttest.StudyConfig()); err != nil || name != "owners/xmc/studies/study-11" || attempts.Load() < 2 {
			t.Fatalf("CreateStudy() = (%q, %v), attempts=%d", name, err, attempts.Load())
		}
	})

	t.Run("WaitForReady returns DeadlineExceeded when context expires", func(t *testing.T) {
		t.Parallel()
		client, err := dial("127.0.0.1:7077", grpc.WithContextDialer(func(context.Context, string) (net.Conn, error) {
			return nil, errors.New("unreachable")
		}))
		if err != nil {
			t.Fatalf("dial() = %v", err)
		}
		t.Cleanup(func() { _ = client.Close() })

		engine, err := NewEngine(client)
		if err != nil {
			t.Fatalf("NewEngine() = %v", err)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
		defer cancel()
		if _, err = engine.CreateStudy(ctx, 12, experimenttest.StudyConfig()); status.Code(err) != codes.DeadlineExceeded && !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("CreateStudy() = %v (code=%s), want DeadlineExceeded", err, status.Code(err))
		}
	})
}

func mustMarshalSuggestResp(t *testing.T, resp *vizierpb.SuggestTrialsResponse, packed bool) *anypb.Any {
	t.Helper()
	if packed {
		a, err := anypb.New(resp)
		if err != nil {
			t.Fatalf("anypb.New() = %v", err)
		}
		return a
	}
	raw, err := proto.Marshal(resp)
	if err != nil {
		t.Fatalf("proto.Marshal() = %v", err)
	}
	return &anypb.Any{Value: raw}
}

func TestEngine_SuggestTrials(t *testing.T) {
	t.Parallel()

	t.Run("validation rejects nil engine and invalid inputs without ErrInvalidStudyConfig", func(t *testing.T) {
		t.Parallel()
		var nilEngine *Engine
		if _, err := nilEngine.SuggestTrials(context.Background(), "owners/xmc/studies/s1", 1, "c1"); err == nil {
			t.Fatal("(*Engine)(nil).SuggestTrials() = nil, want error")
		}
		engine := newBufconnEngine(t, &fakeVizierServer{})
		for _, tc := range []struct {
			study string
			count int32
			cid   string
		}{
			{"", 1, "c1"},
			{"owners/xmc/studies/s1", 0, "c1"},
			{"owners/xmc/studies/s1", -2, "c1"},
			{"owners/xmc/studies/s1", 1, ""},
		} {
			_, err := engine.SuggestTrials(context.Background(), tc.study, tc.count, tc.cid)
			if err == nil || errors.Is(err, study.ErrInvalidStudyConfig) {
				t.Fatalf("SuggestTrials(%q, %d, %q) = %v, want non-ErrInvalidStudyConfig error", tc.study, tc.count, tc.cid, err)
			}
		}
	})

	sampleResp := &vizierpb.SuggestTrialsResponse{
		Trials: []*vizierpb.Trial{{
			Id:         "t-1",
			Parameters: []*vizierpb.Trial_Parameter{{ParameterId: "lr", Value: structpb.NewNumberValue(0.05)}},
		}},
	}
	wantTrials := []study.TrialSuggestion{{
		TrialID:    "t-1",
		Parameters: &structpb.Struct{Fields: map[string]*structpb.Value{"lr": structpb.NewNumberValue(0.05)}},
	}}

	t.Run("immediate done supports both empty type_url and packed Any", func(t *testing.T) {
		t.Parallel()
		for _, packed := range []bool{false, true} {
			srv := &fakeVizierServer{
				suggestFn: func(_ context.Context, _ *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error) {
					return &longrunningpb.Operation{
						Name:   "op-1",
						Done:   true,
						Result: &longrunningpb.Operation_Response{Response: mustMarshalSuggestResp(t, sampleResp, packed)},
					}, nil
				},
			}
			engine := newBufconnEngine(t, srv)
			got, err := engine.SuggestTrials(context.Background(), "owners/xmc/studies/s1", 2, "cid-1")
			if err != nil {
				t.Fatalf("SuggestTrials(packed=%v) error = %v", packed, err)
			}
			if diff := cmp.Diff(wantTrials, got, protocmp.Transform()); diff != "" {
				t.Fatalf("SuggestTrials(packed=%v) mismatch (-want +got):\n%s", packed, diff)
			}
			if len(srv.getOpReqs) != 0 {
				t.Fatalf("GetOperation calls = %d, want 0 for immediate done", len(srv.getOpReqs))
			}
		}
	})

	t.Run("multi-poll LRO transitions and zero trials no-op", func(t *testing.T) {
		t.Parallel()
		var polls atomic.Int32
		srv := &fakeVizierServer{
			suggestFn: func(_ context.Context, _ *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error) {
				return &longrunningpb.Operation{Name: "op-poll", Done: false}, nil
			},
			getOpFn: func(_ context.Context, _ *longrunningpb.GetOperationRequest) (*longrunningpb.Operation, error) {
				if polls.Add(1) < 3 {
					return &longrunningpb.Operation{Name: "op-poll", Done: false}, nil
				}
				return &longrunningpb.Operation{
					Name:   "op-poll",
					Done:   true,
					Result: &longrunningpb.Operation_Response{Response: mustMarshalSuggestResp(t, &vizierpb.SuggestTrialsResponse{}, false)},
				}, nil
			},
		}
		engine := newBufconnEngine(t, srv)
		engine.suggestPollInitial = 1 * time.Millisecond
		engine.suggestPollMax = 4 * time.Millisecond
		got, err := engine.SuggestTrials(context.Background(), "owners/xmc/studies/s1", 1, "cid-poll")
		if err != nil || len(got) != 0 || polls.Load() != 3 {
			t.Fatalf("got=(%v, %v) polls=%d, want empty, nil, 3", got, err, polls.Load())
		}
	})

	t.Run("operation error maps gRPC status code and nil response fails", func(t *testing.T) {
		t.Parallel()
		for _, tc := range []struct {
			name     string
			op       *longrunningpb.Operation
			wantCode codes.Code
		}{
			{name: "permission denied", op: &longrunningpb.Operation{Name: "op-err", Done: true, Result: &longrunningpb.Operation_Error{Error: &spbstatus.Status{Code: int32(codes.ResourceExhausted), Message: "quota"}}}, wantCode: codes.ResourceExhausted},
			{name: "OK error code normalizes to Internal", op: &longrunningpb.Operation{Name: "op-ok", Done: true, Result: &longrunningpb.Operation_Error{Error: &spbstatus.Status{Code: int32(codes.OK), Message: "boom"}}}, wantCode: codes.Internal},
			{name: "incomplete without name", op: &longrunningpb.Operation{Done: false}, wantCode: codes.Unknown},
			{name: "done with nil response", op: &longrunningpb.Operation{Name: "op-nil", Done: true}, wantCode: codes.Unknown},
		} {
			srv := &fakeVizierServer{
				suggestFn: func(_ context.Context, _ *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error) {
					return tc.op, nil
				},
			}
			_, err := newBufconnEngine(t, srv).SuggestTrials(context.Background(), "owners/xmc/studies/s1", 1, "cid")
			if err == nil || errors.Is(err, study.ErrInvalidStudyConfig) {
				t.Fatalf("%s: err = %v, want non-ErrInvalidStudyConfig error", tc.name, err)
			}
			if tc.wantCode != codes.Unknown && status.Code(err) != tc.wantCode {
				t.Fatalf("%s: code = %s, want %s", tc.name, status.Code(err), tc.wantCode)
			}
		}
	})

	t.Run("context deadline and cancellation during polling", func(t *testing.T) {
		t.Parallel()
		srv := &fakeVizierServer{
			suggestFn: func(_ context.Context, _ *vizierpb.SuggestTrialsRequest) (*longrunningpb.Operation, error) {
				return &longrunningpb.Operation{Name: "op-wait", Done: false}, nil
			},
			getOpFn: func(_ context.Context, _ *longrunningpb.GetOperationRequest) (*longrunningpb.Operation, error) {
				return &longrunningpb.Operation{Name: "op-wait", Done: false}, nil
			},
		}
		engine := newBufconnEngine(t, srv)
		engine.suggestPollInitial = 100 * time.Millisecond
		engine.suggestPollMax = 200 * time.Millisecond

		ctx, cancel := context.WithTimeout(context.Background(), 40*time.Millisecond)
		defer cancel()
		if _, err := engine.SuggestTrials(ctx, "owners/xmc/studies/s1", 1, "cid"); status.Code(err) != codes.DeadlineExceeded && !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("SuggestTrials() on deadline = %v (code=%s), want DeadlineExceeded", err, status.Code(err))
		}

		expiredCtx, cancelExpired := context.WithDeadline(context.Background(), time.Now().Add(-time.Millisecond))
		defer cancelExpired()
		if err := waitPollDelay(expiredCtx, time.Millisecond); !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("waitPollDelay(expired) = %v, want DeadlineExceeded", err)
		}
	})
}
