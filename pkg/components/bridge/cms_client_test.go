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

package bridge

import (
	"context"
	"testing"

	componentspb "xmanager_cloud/api/protos/components/v1alpha1"
)

type dummyServer struct {
	componentspb.UnimplementedComponentManagerServiceServer
}

func (d *dummyServer) SetComponentIntent(context.Context, *componentspb.SetComponentIntentRequest) (*componentspb.SetComponentIntentResponse, error) {
	return &componentspb.SetComponentIntentResponse{}, nil
}

func (d *dummyServer) UpdateObservedGeneration(context.Context, *componentspb.UpdateObservedGenerationRequest) (*componentspb.UpdateObservedGenerationResponse, error) {
	return &componentspb.UpdateObservedGenerationResponse{}, nil
}

func (d *dummyServer) ExecuteDeletion(context.Context, *componentspb.ExecuteDeletionRequest) (*componentspb.ExecuteDeletionResponse, error) {
	return &componentspb.ExecuteDeletionResponse{}, nil
}

func TestCMSClientAdapter(t *testing.T) {
	a := NewCMSClientAdapter(&dummyServer{})
	ctx := context.Background()
	if _, err := a.SetComponentIntent(ctx, nil); err != nil {
		t.Error(err)
	}
	if _, err := a.UpdateObservedGeneration(ctx, nil); err != nil {
		t.Error(err)
	}
	if _, err := a.ExecuteDeletion(ctx, nil); err != nil {
		t.Error(err)
	}
}

func TestReconcileComponent_PropagatesReadyToCMS(t *testing.T) {
	tests := []struct {
		name         string
		enabled      bool
		probeHealthy bool
		wantState    componentspb.ComponentState
		wantMsg      string
		wantReady    bool
	}{
		{name: "healthy enabled", enabled: true, probeHealthy: true, wantState: componentspb.ComponentState_COMPONENT_STATE_ENABLED, wantMsg: "Ready=True", wantReady: true},
		{name: "unhealthy enabled", enabled: true, probeHealthy: false, wantState: componentspb.ComponentState_COMPONENT_STATE_PENDING_RECONCILIATION, wantMsg: "Ready=False", wantReady: false},
		{name: "disabled", enabled: false, wantState: componentspb.ComponentState_COMPONENT_STATE_DISABLED, wantMsg: "Ready=False", wantReady: false},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			cms := &mockCMS{}
			r, err := NewReconciler(cms, &mockProber{healthy: tc.probeHealthy}, nil)
			if err != nil {
				t.Fatalf("NewReconciler() error = %v", err)
			}
			if _, err := r.ReconcileComponent(context.Background(), ReconcileComponentInput{
				Namespace: "xmc", Name: "clickhouse", Generation: 1, Enabled: tc.enabled,
				Spec: &componentspb.ComponentSpec{Type: componentspb.ComponentType_COMPONENT_TYPE_CUSTOM_1P_COMPONENT, Version: "1.0.0"},
			}); err != nil {
				t.Fatalf("ReconcileComponent() error = %v", err)
			}
			req := cms.lastObsReq
			if req == nil || req.Ready == nil {
				t.Fatalf("lastObsReq = %v, want non-nil request with explicit Ready", req)
			}
			if req.GetReady() != tc.wantReady || req.GetState() != tc.wantState || req.GetStatusMessage() != tc.wantMsg {
				t.Errorf("obs req = (ready=%v, state=%v, msg=%q), want (%v, %v, %q)", req.GetReady(), req.GetState(), req.GetStatusMessage(), tc.wantReady, tc.wantState, tc.wantMsg)
			}
		})
	}
}

func TestSyncObservedToCMS_ReadyFlag(t *testing.T) {
	tests := []struct {
		readyStatus string
		wantReady   bool
	}{
		{readyStatus: ConditionStatusTrue, wantReady: true},
		{readyStatus: ConditionStatusFalse, wantReady: false},
		{readyStatus: ConditionStatusUnknown, wantReady: false},
	}

	for _, tc := range tests {
		t.Run("Ready="+tc.readyStatus, func(t *testing.T) {
			cms := &mockCMS{}
			r, err := NewReconciler(cms, nil, &mockHelm{})
			if err != nil {
				t.Fatalf("NewReconciler() error = %v", err)
			}
			res := &ReconcileResult{ComponentGeneration: 2, State: componentspb.ComponentState_COMPONENT_STATE_ENABLED}
			if err := r.syncObservedToCMS(context.Background(), ReconcileComponentInput{Namespace: "xmc", Name: "redpanda", Generation: 2}, "redpanda", res, tc.readyStatus, false); err != nil {
				t.Fatalf("syncObservedToCMS() error = %v", err)
			}
			req := cms.lastObsReq
			if req == nil || req.Ready == nil || req.GetReady() != tc.wantReady || req.GetStatusMessage() != "Ready="+tc.readyStatus {
				t.Errorf("obs req = %v, want Ready=%v StatusMessage=Ready=%s", req, tc.wantReady, tc.readyStatus)
			}
		})
	}
}
