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
	"bytes"
	"context"
	"errors"
	"fmt"
	"log/slog"
	"strings"
	"testing"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/testing/protocmp"

	dpb "xmanager_cloud/api/protos/dashboard"
	xidapipb "xmanager_cloud/api/protos/xid"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/logging"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/validator"
)

func TestQueryChartData(t *testing.T) {
	baseReq := &dpb.QueryChartDataRequest{
		Parent: "experiments/1001",
		Plot: &dpb.PlotSpec{
			PlotId: "cmp",
			Type:   dpb.PlotType_SCATTER,
			Data: &dpb.DataSpec{
				Metrics:   []string{"val/loss"},
				WorkUnits: []string{"experiments/1001/workUnits/3", "experiments/1001/workUnits/1"},
			},
		},
	}

	t.Run("authorized request forwards to engine and returns ChartData", func(t *testing.T) {
		want := &dpb.ChartData{
			Xid: 1001,
			PlotsData: []*dpb.ChartData_PlotData{
				{PlotId: "cmp", Type: dpb.PlotType_SCATTER, Content: &dpb.ChartData_PlotData_ScatterSeries{
					ScatterSeries: &dpb.ChartData_SeriesData{MetricName: "val/loss", WorkUnitId: "3", Xid: 1001},
				}},
				{PlotId: "cmp", Type: dpb.PlotType_SCATTER, Content: &dpb.ChartData_PlotData_ScatterSeries{
					ScatterSeries: &dpb.ChartData_SeriesData{MetricName: "val/loss", WorkUnitId: "1", Xid: 1001},
				}},
			},
		}
		var checkedRole xidapipb.XidAcls_RoleType
		var checkedName string
		xidMock := &mockXidClient{
			checkUserAuthorizationFn: func(_ context.Context, in *xidapipb.CheckUserAuthorizationRequest, _ ...grpc.CallOption) (*xidapipb.CheckUserAuthorizationResponse, error) {
				checkedName = in.GetName()
				checkedRole = in.GetRoleType()
				return &xidapipb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)}, nil
			},
		}
		engineMock := &mockChartDataEngine{
			queryChartDataFn: func(_ context.Context, req *dpb.QueryChartDataRequest) (*dpb.ChartData, error) {
				if diff := cmp.Diff(baseReq, req, protocmp.Transform()); diff != "" {
					t.Errorf("QueryChartData() forwarded request diff (-want +got):\n%s", diff)
				}
				return want, nil
			},
		}
		s := NewServer(&Config{}, &mockRepository{}, &mockAuthorizer{}, xidMock, engineMock)
		got, err := s.QueryChartData(context.Background(), baseReq)
		if err != nil {
			t.Fatalf("QueryChartData() error = %v", err)
		}
		if checkedName != "xids/1001" || checkedRole != xidapipb.XidAcls_READER {
			t.Errorf("XID auth check = (%q, %v), want (xids/1001, READER)", checkedName, checkedRole)
		}
		if diff := cmp.Diff(want, got, protocmp.Transform()); diff != "" {
			t.Errorf("QueryChartData() response mismatch (-want +got):\n%s", diff)
		}
	})

	t.Run("validation runs before authentication", func(t *testing.T) {
		authCalled := false
		authMock := &mockAuthorizer{authenticateFn: func(context.Context) (string, string, error) {
			authCalled = true
			return "", "", errors.New("no token")
		}}
		s := NewServer(&Config{}, &mockRepository{}, authMock, &mockXidClient{}, &mockChartDataEngine{})
		badReqs := []*dpb.QueryChartDataRequest{
			nil,
			prototest.Modify(baseReq, func(r *dpb.QueryChartDataRequest) { r.Plot.Data.WorkUnits = []string{"experiments/2002/workUnits/1"} }),
			prototest.Modify(baseReq, func(r *dpb.QueryChartDataRequest) {
				r.Plot.Data.WorkUnits = []string{"experiments/1001/workUnits/1", "experiments/1001/workUnits/1"}
			}),
			prototest.Modify(baseReq, func(r *dpb.QueryChartDataRequest) {
				wus := make([]string, validator.MaxQueryWorkUnits+1)
				for i := range wus {
					wus[i] = fmt.Sprintf("experiments/1001/workUnits/%d", i+1)
				}
				r.Plot.Data.WorkUnits = wus
			}),
		}
		for _, req := range badReqs {
			if _, err := s.QueryChartData(context.Background(), req); status.Code(err) != codes.InvalidArgument {
				t.Errorf("QueryChartData() code = %v, want InvalidArgument", status.Code(err))
			}
		}
		if authCalled {
			t.Error("authenticator was called before request validation")
		}
	})

	t.Run("unauthenticated rejected before dependency check authz or engine", func(t *testing.T) {
		xidCalled, engineCalled := false, false
		authMock := &mockAuthorizer{authenticateFn: func(context.Context) (string, string, error) {
			return "", "", errors.New("missing bearer token")
		}}
		xidMock := &mockXidClient{checkUserAuthorizationFn: func(context.Context, *xidapipb.CheckUserAuthorizationRequest, ...grpc.CallOption) (*xidapipb.CheckUserAuthorizationResponse, error) {
			xidCalled = true
			return nil, nil
		}}
		engineMock := &mockChartDataEngine{queryChartDataFn: func(context.Context, *dpb.QueryChartDataRequest) (*dpb.ChartData, error) {
			engineCalled = true
			return nil, nil
		}}
		s := NewServer(&Config{}, &mockRepository{}, authMock, xidMock, engineMock)
		if _, err := s.QueryChartData(context.Background(), baseReq); status.Code(err) != codes.Unauthenticated {
			t.Fatalf("QueryChartData() code = %v, want Unauthenticated", status.Code(err))
		}
		if xidCalled || engineCalled {
			t.Errorf("unexpected downstream calls: xidCalled=%v engineCalled=%v", xidCalled, engineCalled)
		}
	})

	t.Run("missing dependencies return FailedPrecondition before authz", func(t *testing.T) {
		xidCalled := false
		xidMock := &mockXidClient{checkUserAuthorizationFn: func(context.Context, *xidapipb.CheckUserAuthorizationRequest, ...grpc.CallOption) (*xidapipb.CheckUserAuthorizationResponse, error) {
			xidCalled = true
			return &xidapipb.CheckUserAuthorizationResponse{Authorized: proto.Bool(true)}, nil
		}}
		sNoEngine := NewServer(&Config{}, &mockRepository{}, &mockAuthorizer{}, xidMock, nil)
		if _, err := sNoEngine.QueryChartData(context.Background(), baseReq); status.Code(err) != codes.FailedPrecondition {
			t.Errorf("nil dataEngine code = %v, want FailedPrecondition", status.Code(err))
		}
		if xidCalled {
			t.Error("XID client was called when dataEngine is nil")
		}
		sNoXID := &Server{auth: &mockAuthorizer{}, dataEngine: &mockChartDataEngine{}}
		if _, err := sNoXID.QueryChartData(context.Background(), baseReq); status.Code(err) != codes.FailedPrecondition {
			t.Errorf("nil xidClient code = %v, want FailedPrecondition", status.Code(err))
		}
	})

	t.Run("permission denied reads neither storage nor metrics", func(t *testing.T) {
		repoCalled, engineCalled := false, false
		repoMock := &mockRepository{getChartFn: func(context.Context, string) (*dpb.Chart, error) {
			repoCalled = true
			return nil, nil
		}}
		xidMock := &mockXidClient{checkUserAuthorizationFn: func(context.Context, *xidapipb.CheckUserAuthorizationRequest, ...grpc.CallOption) (*xidapipb.CheckUserAuthorizationResponse, error) {
			return &xidapipb.CheckUserAuthorizationResponse{Authorized: proto.Bool(false)}, nil
		}}
		engineMock := &mockChartDataEngine{queryChartDataFn: func(context.Context, *dpb.QueryChartDataRequest) (*dpb.ChartData, error) {
			engineCalled = true
			return nil, nil
		}}
		s := NewServer(&Config{}, repoMock, &mockAuthorizer{}, xidMock, engineMock)
		if _, err := s.QueryChartData(context.Background(), baseReq); status.Code(err) != codes.PermissionDenied {
			t.Fatalf("QueryChartData() code = %v, want PermissionDenied", status.Code(err))
		}
		if repoCalled || engineCalled {
			t.Errorf("denied caller touched backend: repoCalled=%v engineCalled=%v", repoCalled, engineCalled)
		}
	})

	t.Run("engine errors are sanitized and codes preserved", func(t *testing.T) {
		rawErr := errors.New("dial tcp clickhouse-0.xmc.svc:9000: SELECT work_unit_id FROM xmc_metrics")
		cases := []struct {
			name       string
			engineErr  error
			wantCode   codes.Code
			wantSubstr string
		}{
			{name: "raw clickhouse driver error redacted", engineErr: rawErr, wantCode: codes.Internal, wantSubstr: "failed to query chart data"},
			{name: "wrapped grpcerr Unavailable keeps code", engineErr: fmt.Errorf("clickhouse-0.xmc.svc: %w", grpcerr.ErrUnavailable), wantCode: codes.Unavailable},
			{name: "NotFound keeps work unit name", engineErr: status.Errorf(codes.NotFound, "work unit %q not found", "experiments/1001/workUnits/9"), wantCode: codes.NotFound, wantSubstr: "experiments/1001/workUnits/9"},
			{name: "BigQuery Unimplemented preserved", engineErr: status.Error(codes.Unimplemented, "not supported on BigQuery"), wantCode: codes.Unimplemented, wantSubstr: "BigQuery"},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				var logBuf bytes.Buffer
				ctx := logging.WithLogger(context.Background(), slog.New(slog.NewTextHandler(&logBuf, nil)))
				engineMock := &mockChartDataEngine{queryChartDataFn: func(context.Context, *dpb.QueryChartDataRequest) (*dpb.ChartData, error) {
					return nil, tc.engineErr
				}}
				s := NewServer(&Config{}, &mockRepository{}, &mockAuthorizer{}, &mockXidClient{}, engineMock)
				_, err := s.QueryChartData(ctx, baseReq)
				if status.Code(err) != tc.wantCode {
					t.Fatalf("QueryChartData() code = %v, want %v (err=%v)", status.Code(err), tc.wantCode, err)
				}
				if tc.wantSubstr != "" && !strings.Contains(err.Error(), tc.wantSubstr) {
					t.Errorf("QueryChartData() error = %q, want substring %q", err.Error(), tc.wantSubstr)
				}
				for _, leak := range []string{"SELECT", "xmc_metrics", "clickhouse-0.xmc.svc"} {
					if strings.Contains(err.Error(), leak) {
						t.Errorf("QueryChartData() error %q leaked %q", err.Error(), leak)
					}
				}
				if tc.engineErr == rawErr && !strings.Contains(logBuf.String(), "clickhouse-0.xmc.svc") {
					t.Errorf("expected raw driver error logged on server, got %q", logBuf.String())
				}
			})
		}
	})
}
