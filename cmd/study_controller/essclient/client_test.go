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
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/google/go-cmp/cmp"
	"golang.org/x/oauth2"
	"google.golang.org/api/idtoken"
	"google.golang.org/grpc"
	"google.golang.org/grpc/metadata"
	"google.golang.org/protobuf/testing/protocmp"
	spb "xmanager_cloud/api/protos/experiment"
	xmcoauth "xmanager_cloud/pkg/auth/oauth2"
)

type stubTokenSource struct {
	tok *oauth2.Token
	err error
}

func (s stubTokenSource) Token() (*oauth2.Token, error) { return s.tok, s.err }

type fakeESSServer struct {
	spb.UnimplementedExperimentStateServiceServer
	gotAuth       string
	gotName       string
	resp          *spb.Experiment
	err           error
	listReqs      []*spb.ListWorkUnitsRequest
	listFn        func(context.Context, *spb.ListWorkUnitsRequest) (*spb.ListWorkUnitsResponse, error)
	batchCreateFn func(context.Context, *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error)
}

func (f *fakeESSServer) GetExperiment(ctx context.Context, req *spb.GetExperimentRequest) (*spb.Experiment, error) {
	if md, ok := metadata.FromIncomingContext(ctx); ok {
		if vals := md.Get("authorization"); len(vals) > 0 {
			f.gotAuth = vals[0]
		}
	}
	f.gotName = req.GetName()
	if f.err != nil {
		return nil, f.err
	}
	return f.resp, nil
}

func (f *fakeESSServer) ListWorkUnits(ctx context.Context, req *spb.ListWorkUnitsRequest) (*spb.ListWorkUnitsResponse, error) {
	f.listReqs = append(f.listReqs, req)
	if f.listFn != nil {
		return f.listFn(ctx, req)
	}
	return &spb.ListWorkUnitsResponse{}, nil
}

func (f *fakeESSServer) BatchCreateWorkUnits(ctx context.Context, req *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error) {
	if f.batchCreateFn != nil {
		return f.batchCreateFn(ctx, req)
	}
	return &spb.BatchCreateWorkUnitsResponse{}, nil
}

func TestIDTokenCredentials(t *testing.T) {
	t.Parallel()

	factoryErr := errors.New("metadata server unavailable")
	tokenErr := errors.New("token mint failed")

	t.Run("rejects empty audience or nil factory", func(t *testing.T) {
		t.Parallel()
		if _, err := newIDTokenCredentials(context.Background(), "  ", idtoken.NewTokenSource); err == nil {
			t.Fatal("newIDTokenCredentials(empty audience) error = nil, want error")
		}
		if _, err := newIDTokenCredentials(context.Background(), "aud", nil); err == nil {
			t.Fatal("newIDTokenCredentials(nil factory) error = nil, want error")
		}
	})

	t.Run("does not require transport security", func(t *testing.T) {
		t.Parallel()
		creds, err := newIDTokenCredentials(context.Background(), "aud", idtoken.NewTokenSource)
		if err != nil {
			t.Fatalf("newIDTokenCredentials() error = %v", err)
		}
		if creds.RequireTransportSecurity() {
			t.Error("RequireTransportSecurity() = true, want false for in-cluster h2c")
		}
	})

	t.Run("lazy init, caches token source, and attaches bearer header", func(t *testing.T) {
		t.Parallel()
		var calls atomic.Int32
		var gotAud string
		creds, err := newIDTokenCredentials(context.Background(), " my-aud ", func(_ context.Context, aud string, _ ...idtoken.ClientOption) (oauth2.TokenSource, error) {
			calls.Add(1)
			gotAud = aud
			return stubTokenSource{tok: &oauth2.Token{AccessToken: "id-tok-123"}}, nil
		})
		if err != nil {
			t.Fatalf("newIDTokenCredentials() error = %v", err)
		}
		if calls.Load() != 0 {
			t.Fatalf("factory calls before RPC = %d, want 0 (lazy init)", calls.Load())
		}
		want := map[string]string{"authorization": "Bearer id-tok-123"}
		for i := range 2 {
			got, err := creds.GetRequestMetadata(context.Background())
			if err != nil {
				t.Fatalf("GetRequestMetadata() call %d error = %v", i, err)
			}
			if diff := cmp.Diff(want, got); diff != "" {
				t.Errorf("GetRequestMetadata() call %d mismatch (-want +got):\n%s", i, diff)
			}
		}
		if calls.Load() != 1 || gotAud != "my-aud" {
			t.Errorf("factory calls=%d aud=%q, want 1, %q", calls.Load(), gotAud, "my-aud")
		}
	})

	t.Run("retries factory after transient failure and propagates token errors", func(t *testing.T) {
		t.Parallel()
		var calls atomic.Int32
		creds, err := newIDTokenCredentials(context.Background(), "aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
			if calls.Add(1) == 1 {
				return nil, factoryErr
			}
			return stubTokenSource{err: tokenErr}, nil
		})
		if err != nil {
			t.Fatalf("newIDTokenCredentials() error = %v", err)
		}
		if _, err := creds.GetRequestMetadata(context.Background()); !errors.Is(err, factoryErr) {
			t.Fatalf("first GetRequestMetadata() error = %v, want %v", err, factoryErr)
		}
		if _, err := creds.GetRequestMetadata(context.Background()); !errors.Is(err, tokenErr) {
			t.Fatalf("second GetRequestMetadata() error = %v, want %v", err, tokenErr)
		}
		if calls.Load() != 2 {
			t.Errorf("factory calls = %d, want 2", calls.Load())
		}
	})

	t.Run("rejects nil token source or empty/nil access token", func(t *testing.T) {
		t.Parallel()
		for _, ts := range []oauth2.TokenSource{nil, stubTokenSource{tok: nil}, stubTokenSource{tok: &oauth2.Token{AccessToken: ""}}} {
			creds, err := newIDTokenCredentials(context.Background(), "aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
				return ts, nil
			})
			if err != nil {
				t.Fatalf("newIDTokenCredentials() error = %v", err)
			}
			if _, err := creds.GetRequestMetadata(context.Background()); err == nil {
				t.Fatalf("GetRequestMetadata() with ts=%#v error = nil, want error", ts)
			}
		}
	})
}

func TestClient_NewValidationAndGetExperiment(t *testing.T) {
	t.Parallel()

	if _, err := New(context.Background(), "", "aud"); err == nil {
		t.Fatal("New(empty addr) error = nil, want error")
	}
	if _, err := New(context.Background(), "127.0.0.1:50051", ""); err == nil {
		t.Fatal("New(empty audience) error = nil, want error")
	}
	if err := (*Client)(nil).Close(); err != nil {
		t.Fatalf("(*Client)(nil).Close() error = %v, want nil", err)
	}
	if _, err := (*Client)(nil).GetExperiment(context.Background(), "experiments/1"); err == nil {
		t.Fatal("(*Client)(nil).GetExperiment() error = nil, want error")
	}

	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen() error = %v", err)
	}
	wantExp := &spb.Experiment{
		Name:           "experiments/42",
		ExperimentType: spb.Experiment_STUDY,
	}
	fakeSrv := &fakeESSServer{resp: wantExp}
	grpcSrv := grpc.NewServer()
	spb.RegisterExperimentStateServiceServer(grpcSrv, fakeSrv)
	go func() { _ = grpcSrv.Serve(lis) }()
	t.Cleanup(grpcSrv.Stop)

	client, err := newWithFactory(context.Background(), lis.Addr().String(), "test-aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
		return stubTokenSource{tok: &oauth2.Token{AccessToken: "live-token"}}, nil
	})
	if err != nil {
		t.Fatalf("newWithFactory() error = %v", err)
	}
	defer func() {
		if err := client.Close(); err != nil {
			t.Errorf("client.Close() error = %v", err)
		}
	}()

	got, err := client.GetExperiment(context.Background(), "experiments/42")
	if err != nil {
		t.Fatalf("GetExperiment() error = %v", err)
	}
	if diff := cmp.Diff(wantExp, got, protocmp.Transform()); diff != "" {
		t.Errorf("GetExperiment() mismatch (-want +got):\n%s", diff)
	}
	if fakeSrv.gotAuth != "Bearer live-token" || fakeSrv.gotName != "experiments/42" {
		t.Errorf("server received auth=%q name=%q, want %q, %q", fakeSrv.gotAuth, fakeSrv.gotName, "Bearer live-token", "experiments/42")
	}
}

func TestClient_ListAndBatchCreateWorkUnits(t *testing.T) {
	t.Parallel()

	if _, err := (*Client)(nil).ListWorkUnits(context.Background(), "experiments/1"); err == nil {
		t.Fatal("(*Client)(nil).ListWorkUnits() error = nil, want error")
	}
	if _, err := (*Client)(nil).BatchCreateWorkUnits(context.Background(), &spb.BatchCreateWorkUnitsRequest{}); err == nil {
		t.Fatal("(*Client)(nil).BatchCreateWorkUnits() error = nil, want error")
	}

	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("net.Listen() error = %v", err)
	}
	fakeSrv := &fakeESSServer{}
	grpcSrv := grpc.NewServer()
	spb.RegisterExperimentStateServiceServer(grpcSrv, fakeSrv)
	go func() { _ = grpcSrv.Serve(lis) }()
	t.Cleanup(grpcSrv.Stop)

	client, err := newWithFactory(context.Background(), lis.Addr().String(), "test-aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
		return stubTokenSource{tok: &oauth2.Token{AccessToken: "tok"}}, nil
	})
	if err != nil {
		t.Fatalf("newWithFactory() error = %v", err)
	}
	t.Cleanup(func() { _ = client.Close() })

	if _, err := client.BatchCreateWorkUnits(context.Background(), nil); err == nil {
		t.Fatal("BatchCreateWorkUnits(nil) error = nil, want error")
	}

	t.Run("multi-page ListWorkUnits with page_size=100 and order_by=work_unit_id", func(t *testing.T) {
		fakeSrv.listReqs = nil
		fakeSrv.listFn = func(_ context.Context, req *spb.ListWorkUnitsRequest) (*spb.ListWorkUnitsResponse, error) {
			switch req.GetPageToken() {
			case "":
				return &spb.ListWorkUnitsResponse{WorkUnits: []*spb.WorkUnit{{TrialId: "1"}}, NextPageToken: "p2"}, nil
			case "p2":
				return &spb.ListWorkUnitsResponse{WorkUnits: []*spb.WorkUnit{{TrialId: "2"}}, NextPageToken: "p3"}, nil
			default:
				return &spb.ListWorkUnitsResponse{WorkUnits: []*spb.WorkUnit{{TrialId: "3"}}}, nil
			}
		}
		got, err := client.ListWorkUnits(context.Background(), "experiments/42")
		if err != nil {
			t.Fatalf("ListWorkUnits() error = %v", err)
		}
		want := []*spb.WorkUnit{{TrialId: "1"}, {TrialId: "2"}, {TrialId: "3"}}
		if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
			t.Fatalf("ListWorkUnits() mismatch (-want +got):\n%s", diff)
		}
		for i, req := range fakeSrv.listReqs {
			if req.GetParent() != "experiments/42" || req.GetPageSize() != 100 || req.GetOrderBy() != "work_unit_id" {
				t.Errorf("req[%d] = %+v, want parent=experiments/42 page_size=100 order_by=work_unit_id", i, req)
			}
		}
	})

	t.Run("ListWorkUnits rejects repeating next_page_token cycle", func(t *testing.T) {
		fakeSrv.listFn = func(_ context.Context, req *spb.ListWorkUnitsRequest) (*spb.ListWorkUnitsResponse, error) {
			if req.GetPageToken() == "" {
				return &spb.ListWorkUnitsResponse{NextPageToken: "p1"}, nil
			}
			return &spb.ListWorkUnitsResponse{NextPageToken: "p1"}, nil
		}
		if _, err := client.ListWorkUnits(context.Background(), "experiments/42"); err == nil {
			t.Fatal("ListWorkUnits(repeating token) error = nil, want error")
		}
	})

	t.Run("ListWorkUnits and BatchCreateWorkUnits propagate RPC errors and responses", func(t *testing.T) {
		fakeSrv.listFn = func(context.Context, *spb.ListWorkUnitsRequest) (*spb.ListWorkUnitsResponse, error) {
			return nil, errors.New("rpc list failed")
		}
		if _, err := client.ListWorkUnits(context.Background(), "experiments/42"); err == nil {
			t.Fatal("ListWorkUnits(rpc err) error = nil, want error")
		}

		wantResp := &spb.BatchCreateWorkUnitsResponse{WorkUnits: []*spb.WorkUnit{{TrialId: "t-1"}}}
		fakeSrv.batchCreateFn = func(_ context.Context, req *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error) {
			if req.GetParent() != "experiments/42" || len(req.GetRequests()) != 1 {
				return nil, errors.New("unexpected batch request")
			}
			return wantResp, nil
		}
		gotResp, err := client.BatchCreateWorkUnits(context.Background(), &spb.BatchCreateWorkUnitsRequest{
			Parent:   "experiments/42",
			Requests: []*spb.CreateWorkUnitRequest{{Parent: "experiments/42"}},
		})
		if err != nil {
			t.Fatalf("BatchCreateWorkUnits() error = %v", err)
		}
		if diff := cmp.Diff(wantResp, gotResp, protocmp.Transform()); diff != "" {
			t.Fatalf("BatchCreateWorkUnits() mismatch (-want +got):\n%s", diff)
		}

		fakeSrv.batchCreateFn = func(context.Context, *spb.BatchCreateWorkUnitsRequest) (*spb.BatchCreateWorkUnitsResponse, error) {
			return nil, errors.New("rpc batch failed")
		}
		if _, err := client.BatchCreateWorkUnits(context.Background(), &spb.BatchCreateWorkUnitsRequest{Parent: "experiments/42"}); err == nil {
			t.Fatal("BatchCreateWorkUnits(rpc err) error = nil, want error")
		}
	})
}

func TestClientAuthModes(t *testing.T) {
	t.Run("fails closed with ErrDevAuthNotCompiledIn when MOCK_AUTH or DISABLE_AUTHENTICATION is set", func(t *testing.T) {
		for _, envKey := range []string{"MOCK_AUTH", "DISABLE_AUTHENTICATION"} {
			t.Run(envKey, func(t *testing.T) {
				t.Setenv("MOCK_AUTH", "")
				t.Setenv("DISABLE_AUTHENTICATION", "")
				t.Setenv("IS_NON_PROD_AUTH", "")
				t.Setenv(envKey, "true")

				_, err := newWithFactory(context.Background(), "localhost:50051", "aud", idtoken.NewTokenSource)
				if !errors.Is(err, xmcoauth.ErrDevAuthNotCompiledIn) {
					t.Fatalf("newWithFactory() error = %v, want %v", err, xmcoauth.ErrDevAuthNotCompiledIn)
				}
			})
		}
	})

	t.Run("uses Google ID token fallback in production without JWT_SECRET", func(t *testing.T) {
		t.Setenv("MOCK_AUTH", "false")
		t.Setenv("DISABLE_AUTHENTICATION", "false")
		t.Setenv("IS_NON_PROD_AUTH", "false")
		t.Setenv("JWT_SECRET", "")

		fakeSrv := &fakeESSServer{resp: &spb.Experiment{Name: "experiments/1"}}
		lis, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("net.Listen() error = %v", err)
		}
		grpcSrv := grpc.NewServer()
		spb.RegisterExperimentStateServiceServer(grpcSrv, fakeSrv)
		go func() { _ = grpcSrv.Serve(lis) }()
		t.Cleanup(grpcSrv.Stop)

		client, err := newWithFactory(context.Background(), lis.Addr().String(), "prod-aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
			return stubTokenSource{tok: &oauth2.Token{AccessToken: "prod-id-token"}}, nil
		})
		if err != nil {
			t.Fatalf("newWithFactory() error = %v", err)
		}
		t.Cleanup(func() { _ = client.Close() })

		if _, err := client.GetExperiment(context.Background(), "experiments/1"); err != nil {
			t.Fatalf("GetExperiment() error = %v", err)
		}
		if fakeSrv.gotAuth != "Bearer prod-id-token" {
			t.Errorf("Authorization header = %q, want %q", fakeSrv.gotAuth, "Bearer prod-id-token")
		}
	})

	t.Run("uses OidcTokenProvider when IS_NON_PROD_AUTH=true without JWT_SECRET", func(t *testing.T) {
		var gotUser, gotPass, gotGrant string
		tokenSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			_ = r.ParseForm()
			gotGrant = r.FormValue("grant_type")
			gotUser = r.FormValue("username")
			gotPass = r.FormValue("password")
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id_token":"dex-oidc-token","expires_in":300}`))
		}))
		defer tokenSrv.Close()

		t.Setenv("MOCK_AUTH", "false")
		t.Setenv("DISABLE_AUTHENTICATION", "false")
		t.Setenv("IS_NON_PROD_AUTH", "true")
		t.Setenv("JWT_SECRET", "")
		t.Setenv("TOKEN_URL", tokenSrv.URL)
		t.Setenv("CLIENT_ID", "xmc-client")
		t.Setenv("CLIENT_SECRET", "xmc-client-secret")
		t.Setenv("OIDC_USERNAME", "study-controller@xmc.local")
		t.Setenv("OIDC_PASSWORD", "password123")

		fakeSrv := &fakeESSServer{resp: &spb.Experiment{Name: "experiments/2"}}
		lis, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatalf("net.Listen() error = %v", err)
		}
		grpcSrv := grpc.NewServer()
		spb.RegisterExperimentStateServiceServer(grpcSrv, fakeSrv)
		go func() { _ = grpcSrv.Serve(lis) }()
		t.Cleanup(grpcSrv.Stop)

		client, err := newWithFactory(context.Background(), lis.Addr().String(), "unused-prod-aud", func(context.Context, string, ...idtoken.ClientOption) (oauth2.TokenSource, error) {
			t.Fatal("idtoken factory must not be called when IS_NON_PROD_AUTH=true")
			return nil, nil
		})
		if err != nil {
			t.Fatalf("newWithFactory() error = %v", err)
		}
		t.Cleanup(func() { _ = client.Close() })

		if _, err := client.GetExperiment(context.Background(), "experiments/2"); err != nil {
			t.Fatalf("GetExperiment() error = %v", err)
		}
		if fakeSrv.gotAuth != "Bearer dex-oidc-token" {
			t.Errorf("Authorization header = %q, want %q", fakeSrv.gotAuth, "Bearer dex-oidc-token")
		}
		if gotGrant != "password" || gotUser != "study-controller@xmc.local" || gotPass != "password123" {
			t.Errorf("token request = (%q, %q, %q), want (password, study-controller@xmc.local, password123)", gotGrant, gotUser, gotPass)
		}
	})

	t.Run("fails when IS_NON_PROD_AUTH=true and required OIDC env vars are missing", func(t *testing.T) {
		t.Setenv("MOCK_AUTH", "false")
		t.Setenv("DISABLE_AUTHENTICATION", "false")
		t.Setenv("IS_NON_PROD_AUTH", "true")
		t.Setenv("TOKEN_URL", "http://dex/token")
		t.Setenv("CLIENT_ID", "xmc-client")
		t.Setenv("CLIENT_SECRET", "xmc-secret")
		t.Setenv("OIDC_USERNAME", "study-controller@xmc.local")
		t.Setenv("OIDC_PASSWORD", "")

		if _, err := newWithFactory(context.Background(), "localhost:50051", "aud", idtoken.NewTokenSource); err == nil {
			t.Fatal("newWithFactory() error = nil, want error for missing OIDC_PASSWORD")
		}
	})
}
