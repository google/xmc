// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package storagetest

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"testing"

	"google.golang.org/protobuf/proto"
	dpb "xmanager_cloud/api/protos/dashboard"
	"xmanager_cloud/internal/grpcerr"
	"xmanager_cloud/internal/prototest"
	"xmanager_cloud/internal/storage"
	"xmanager_cloud/internal/validator"
)

// strictChartStore validates plots like the request boundary does, keeps charts by ID, and rejects a
// duplicate ID like the real backends do.
type strictChartStore struct {
	*storage.MockStorage
	charts           map[string]*dpb.Chart
	dashboards       map[string]*dpb.Dashboard
	creates          []string
	dashboardCreates []string
}

func (s *strictChartStore) CreateDashboard(_ context.Context, dashboard *dpb.Dashboard, charts []*dpb.Chart) error {
	s.dashboardCreates = append(s.dashboardCreates, dashboard.GetName())
	dashID, err := validator.ValidateDashboardName(dashboard.GetName())
	if err != nil {
		return grpcerr.ErrInvalidArgument
	}
	if _, ok := s.dashboards[dashID]; ok {
		return fmt.Errorf("dashboard %q: %w", dashID, grpcerr.ErrAlreadyExists)
	}
	for _, chart := range charts {
		_, _, chartID, err := validator.ValidateChartName(chart.GetName())
		if err != nil {
			return grpcerr.ErrInvalidArgument
		}
		if _, ok := s.charts[chartID]; ok {
			return fmt.Errorf("chart %q: %w", chartID, grpcerr.ErrAlreadyExists)
		}
	}
	for _, chart := range charts {
		_, _, chartID, _ := validator.ValidateChartName(chart.GetName())
		s.charts[chartID] = proto.Clone(chart).(*dpb.Chart)
	}
	s.dashboards[dashID] = proto.Clone(dashboard).(*dpb.Dashboard)
	return nil
}

func (s *strictChartStore) GetDashboard(_ context.Context, id string) (*dpb.Dashboard, error) {
	d, ok := s.dashboards[id]
	if !ok {
		return nil, grpcerr.ErrNotFound
	}
	return proto.Clone(d).(*dpb.Dashboard), nil
}

func (s *strictChartStore) CreateChart(_ context.Context, chart *dpb.Chart) error {
	s.creates = append(s.creates, chart.GetName())
	_, _, id, err := validator.ValidateChartName(chart.GetName())
	if err != nil {
		return grpcerr.ErrInvalidArgument
	}
	if err := validator.ValidateChartPlots(chart.GetPlots(), chart.GetWid() == 0); err != nil {
		return err
	}
	if _, ok := s.charts[id]; ok {
		return fmt.Errorf("chart %q: %w", id, grpcerr.ErrAlreadyExists)
	}
	s.charts[id] = proto.Clone(chart).(*dpb.Chart)
	return nil
}

func (s *strictChartStore) GetChart(_ context.Context, id string) (*dpb.Chart, error) {
	c, ok := s.charts[id]
	if !ok {
		return nil, grpcerr.ErrNotFound
	}
	return proto.Clone(c).(*dpb.Chart), nil
}

func TestAssertDuplicateChartRejected(t *testing.T) {
	workUnitChart := &dpb.Chart{
		Name: validator.ConstructWorkUnitChartName(100, 1, "dup"), Title: "Original", Xid: 100, Wid: 1,
		Plots: []*dpb.PlotSpec{{PlotId: "loss", Title: "Loss", Type: dpb.PlotType_SCATTER}},
	}
	tests := []struct {
		name     string
		base     *dpb.Chart
		xid, wid int64
		wantDup  string
	}{
		{name: "work-unit duplicate", base: workUnitChart, xid: 200, wid: 2, wantDup: "experiments/200/workUnits/2/charts/dup"},
		{name: "experiment-level duplicate of work-unit chart", base: workUnitChart, xid: 100, wantDup: "experiments/100/charts/dup"},
		{name: "experiment-level duplicate", base: ExperimentChartProto("dup", 100), xid: 100, wantDup: "experiments/100/charts/dup"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			store := &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}}
			AssertDuplicateChartRejected(t.Context(), t, store, tt.base, tt.xid, tt.wid)
			if len(store.creates) != 2 || store.creates[1] != tt.wantDup {
				t.Errorf("CreateChart names = %q, want [%q %q]", store.creates, tt.base.GetName(), tt.wantDup)
			}
		})
	}
}

type faultyDashboardStore struct {
	*strictChartStore
	createCalls        int
	getCalls           int
	failCreateErr      error
	failGetOnCall      int
	allowDupOnCall     int
	persistInlineOnDup bool
	mutateOnDup        bool
}

func (f *faultyDashboardStore) CreateDashboard(ctx context.Context, dashboard *dpb.Dashboard, charts []*dpb.Chart) error {
	f.createCalls++
	if f.failCreateErr != nil {
		return f.failCreateErr
	}
	if f.allowDupOnCall > 0 && f.createCalls == f.allowDupOnCall {
		dashID, _ := validator.ValidateDashboardName(dashboard.GetName())
		f.dashboards[dashID] = proto.Clone(dashboard).(*dpb.Dashboard)
		return nil
	}
	err := f.strictChartStore.CreateDashboard(ctx, dashboard, charts)
	if errors.Is(err, grpcerr.ErrAlreadyExists) {
		if f.persistInlineOnDup {
			for _, c := range charts {
				_, _, chartID, _ := validator.ValidateChartName(c.GetName())
				f.charts[chartID] = proto.Clone(c).(*dpb.Chart)
			}
		}
		if f.mutateOnDup {
			dashID, _ := validator.ValidateDashboardName(dashboard.GetName())
			f.dashboards[dashID] = proto.Clone(dashboard).(*dpb.Dashboard)
		}
	}
	return err
}

func (f *faultyDashboardStore) GetDashboard(ctx context.Context, id string) (*dpb.Dashboard, error) {
	f.getCalls++
	if f.failGetOnCall > 0 && f.getCalls == f.failGetOnCall {
		return nil, grpcerr.ErrNotFound
	}
	return f.strictChartStore.GetDashboard(ctx, id)
}

func TestAssertDuplicateDashboardRejected(t *testing.T) {
	baseDash := &dpb.Dashboard{
		Name:        "dashboards/dup-dash",
		Title:       "Original Dashboard",
		Description: "Original Description",
		Owner:       "owner@example.com",
		ChartLayout: &dpb.LayoutSpec{Type: dpb.LayoutSpec_GRID, Columns: 2},
	}
	inline := &dpb.Chart{
		Name:  validator.ConstructWorkUnitChartName(100, 1, "inline-1"),
		Title: "Inline Chart",
		Xid:   100,
		Wid:   1,
		Plots: []*dpb.PlotSpec{{PlotId: "loss", Title: "Loss", Type: dpb.PlotType_SCATTER}},
	}

	for _, owner := range []string{"owner@example.com", "attacker@example.com"} {
		t.Run("strict store/"+owner, func(t *testing.T) {
			store := &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}}
			base := prototest.Modify(baseDash, func(d *dpb.Dashboard) { d.Owner = owner })
			AssertDuplicateDashboardRejected(t.Context(), t, store, base, inline)
			if len(store.dashboardCreates) != 3 {
				t.Errorf("CreateDashboard calls = %d, want 3 (original + cross-owner + same-owner)", len(store.dashboardCreates))
			}
		})
	}

	failureCases := []struct {
		name    string
		base    *dpb.Dashboard
		inline  *dpb.Chart
		store   func() *faultyDashboardStore
		wantSub string
	}{
		{
			name:    "invalid dashboard name",
			base:    prototest.Modify(baseDash, func(d *dpb.Dashboard) { d.Name = "invalid" }),
			inline:  inline,
			store:   func() *faultyDashboardStore { return &faultyDashboardStore{strictChartStore: &strictChartStore{}} },
			wantSub: "ValidateDashboardName",
		},
		{
			name:    "invalid inline chart name",
			base:    baseDash,
			inline:  prototest.Modify(inline, func(c *dpb.Chart) { c.Name = "invalid" }),
			store:   func() *faultyDashboardStore { return &faultyDashboardStore{strictChartStore: &strictChartStore{}} },
			wantSub: "ValidateChartName",
		},
		{
			name:   "initial CreateDashboard fails",
			base:   baseDash,
			inline: inline,
			store: func() *faultyDashboardStore {
				return &faultyDashboardStore{
					strictChartStore: &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}},
					failCreateErr:    grpcerr.ErrInternal,
				}
			},
			wantSub: "CreateDashboard(original) failed",
		},
		{
			name:   "initial GetDashboard fails",
			base:   baseDash,
			inline: inline,
			store: func() *faultyDashboardStore {
				return &faultyDashboardStore{
					strictChartStore: &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}},
					failGetOnCall:    1,
				}
			},
			wantSub: "GetDashboard(original) failed",
		},
		{
			name:   "cross-owner duplicate succeeds",
			base:   baseDash,
			inline: inline,
			store: func() *faultyDashboardStore {
				return &faultyDashboardStore{
					strictChartStore: &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}},
					allowDupOnCall:   2,
				}
			},
			wantSub: "CreateDashboard(cross-owner duplicate)",
		},
		{
			name:   "GetDashboard after duplicate fails",
			base:   baseDash,
			inline: inline,
			store: func() *faultyDashboardStore {
				return &faultyDashboardStore{
					strictChartStore: &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}},
					failGetOnCall:    2,
				}
			},
			wantSub: "GetDashboard(after cross-owner duplicate) failed",
		},
		{
			name:   "duplicate mutated dashboard despite AlreadyExists",
			base:   baseDash,
			inline: inline,
			store: func() *faultyDashboardStore {
				return &faultyDashboardStore{
					strictChartStore: &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}},
					mutateOnDup:      true,
				}
			},
			wantSub: "dashboard changed after rejected cross-owner duplicate",
		},
		{
			name:   "inline chart not rolled back",
			base:   baseDash,
			inline: inline,
			store: func() *faultyDashboardStore {
				return &faultyDashboardStore{
					strictChartStore:   &strictChartStore{MockStorage: &storage.MockStorage{}, charts: map[string]*dpb.Chart{}, dashboards: map[string]*dpb.Dashboard{}},
					persistInlineOnDup: true,
				}
			},
			wantSub: "GetChart(",
		},
	}

	for _, tc := range failureCases {
		t.Run(tc.name, func(t *testing.T) {
			err := verifyDuplicateDashboardRejected(t.Context(), tc.store(), tc.base, tc.inline)
			if err == nil || !strings.Contains(err.Error(), tc.wantSub) {
				t.Fatalf("verifyDuplicateDashboardRejected() error = %v, want substring %q", err, tc.wantSub)
			}
		})
	}
}
